"""« Conv ISO » : film principal d'une image disque DVD ou Blu-ray.

Le FFmpeg embarqué ne lit pas les ISO (pas de libdvdread / libbluray dans la build
« essentials »). L'ISO est donc montée par Windows (comme un double-clic, en lecture seule),
puis le film principal est lu directement sur le lecteur virtuel :

- DVD : VIDEO_TS/VTS_xx_1..9.VOB du jeu de titres le plus long (durée lue dans VTS_xx_0.IFO),
  enchaînés avec le protocole « concat: » ; la palette des sous-titres vient aussi de l'IFO.
- Blu-ray : liste de lecture BDMV/PLAYLIST/*.mpls la plus longue, ses clips
  BDMV/STREAM/*.m2ts enchaînés dans l'ordre.

Les disques protégés contre la copie (CSS, AACS) ne sont pas lisibles.
"""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .logger import log

_WIN = sys.platform == "win32"
_NO_WINDOW = 0x08000000
SECTOR = 2048


class IsoError(Exception):
    """Erreur lisible par l'utilisateur (montage, disque non reconnu…)."""


@dataclass
class DiscTitle:
    kind: str                         # "dvd" / "bluray"
    clips: List[str]                  # chemins relatifs à la racine du disque, dans l'ordre
    duration: float = 0.0             # secondes (0 = inconnue) : titre le plus long / liste de lecture
    label: str = ""                   # « VTS_01 · 3 fichiers VOB », « 00800.mpls · 2 clips »
    size: int = 0                     # octets des fichiers du film
    palette: List[str] = field(default_factory=list)   # DVD : 16 couleurs RRGGBB (sous-titres)
    max_duration: float = 0.0         # DVD : somme des titres du jeu (bonus inclus) — borne haute

    @property
    def kind_label(self) -> str:
        return {"dvd": "DVD", "bluray": "Blu-ray"}.get(self.kind, self.kind)


# ----------------------------------------------------------------------------
# Accès aux fichiers (insensible à la casse : VIDEO_TS / video_ts)
# ----------------------------------------------------------------------------
def _child(parent: str, name: str) -> Optional[str]:
    try:
        entries = os.listdir(parent)
    except OSError:
        return None
    low = name.lower()
    for e in entries:
        if e.lower() == low:
            return os.path.join(parent, e)
    return None


def _rel(root: str, path: str) -> str:
    return os.path.relpath(path, root)


# ----------------------------------------------------------------------------
# DVD
# ----------------------------------------------------------------------------
def _bcd(b: int) -> int:
    return (b >> 4) * 10 + (b & 0x0F)


def _pgc_seconds(t: bytes) -> float:
    """Durée PGC : hh mm ss ff en BCD ; 2 bits forts de ff = cadence (01 : 25, 11 : 29,97)."""
    hh, mm, ss, ff = t[0], t[1], t[2], t[3]
    fps = {1: 25.0, 3: 29.97}.get(ff >> 6, 25.0)
    return _bcd(hh) * 3600 + _bcd(mm) * 60 + _bcd(ss) + _bcd(ff & 0x3F) / fps


def _ycrcb_to_rgb(y: int, cr: int, cb: int) -> str:
    y = 1.164 * (y - 16)
    r = y + 1.596 * (cr - 128)
    g = y - 0.813 * (cr - 128) - 0.391 * (cb - 128)
    b = y + 2.018 * (cb - 128)
    return "".join(f"{max(0, min(255, int(round(c)))):02x}" for c in (r, g, b))


def parse_vts_ifo(path: str) -> Tuple[float, List[str], float]:
    """(durée du PGC le plus long, palette 16 couleurs RRGGBB, somme des PGC) d'un VTS_xx_0.IFO.

    Ces durées servent de référence : ffprobe estime très mal la durée de VOB enchaînés
    (horodatages qui repartent à zéro d'une cellule à l'autre).
    """
    try:
        with open(path, "rb") as f:
            data = f.read(4 * 1024 * 1024)
    except OSError:
        return 0.0, [], 0.0
    if not data.startswith(b"DVDVIDEO-VTS") or len(data) < 0xD0:
        return 0.0, [], 0.0
    pgcit = struct.unpack(">I", data[0xCC:0xD0])[0] * SECTOR
    if pgcit + 8 > len(data):
        return 0.0, [], 0.0
    n = struct.unpack(">H", data[pgcit:pgcit + 2])[0]
    best, palette, total = 0.0, [], 0.0
    for i in range(min(n, 999)):
        srp = pgcit + 8 + i * 8
        if srp + 8 > len(data):
            break
        pgc = pgcit + struct.unpack(">I", data[srp + 4:srp + 8])[0]
        if pgc + 0xA4 + 64 > len(data):
            continue
        dur = _pgc_seconds(data[pgc + 4:pgc + 8])
        total += dur
        if dur > best:
            best = dur
            lut = data[pgc + 0xA4:pgc + 0xA4 + 64]
            palette = [_ycrcb_to_rgb(lut[k + 1], lut[k + 2], lut[k + 3]) for k in range(0, 64, 4)]
    return best, palette, total


def dvd_main_title(root: str) -> Optional[DiscTitle]:
    vts = _child(root, "VIDEO_TS")
    if not vts:
        return None
    best: Optional[DiscTitle] = None
    for n in range(1, 100):
        vobs = []
        for part in range(1, 10):
            p = _child(vts, f"VTS_{n:02d}_{part}.VOB")
            if p:
                vobs.append(p)
        if not vobs:
            continue
        size = sum(os.path.getsize(p) for p in vobs)
        ifo = _child(vts, f"VTS_{n:02d}_0.IFO")
        dur, palette, total = parse_vts_ifo(ifo) if ifo else (0.0, [], 0.0)
        t = DiscTitle("dvd", [_rel(root, p) for p in vobs], dur,
                      f"VTS_{n:02d} · {len(vobs)} fichier{'s' if len(vobs) > 1 else ''} VOB", size, palette,
                      max_duration=max(total, dur))
        if best is None or (t.duration, t.size) > (best.duration, best.size):
            best = t
    return best


# ----------------------------------------------------------------------------
# Blu-ray
# ----------------------------------------------------------------------------
def parse_mpls(path: str) -> Tuple[float, List[str]]:
    """(durée en s, noms des clips « 00001 » dans l'ordre) d'une liste de lecture .mpls."""
    try:
        with open(path, "rb") as f:
            data = f.read(1024 * 1024)
    except OSError:
        return 0.0, []
    if len(data) < 20 or data[:4] != b"MPLS":
        return 0.0, []
    pl = struct.unpack(">I", data[8:12])[0]
    if pl + 10 > len(data):
        return 0.0, []
    n_items = struct.unpack(">H", data[pl + 6:pl + 8])[0]
    pos = pl + 10
    ticks, clips = 0, []
    for _ in range(n_items):
        if pos + 22 > len(data):
            break
        length = struct.unpack(">H", data[pos:pos + 2])[0]
        name = data[pos + 2:pos + 7].decode("ascii", "replace")
        t_in, t_out = struct.unpack(">II", data[pos + 14:pos + 22])
        if t_out > t_in:
            ticks += t_out - t_in
        clips.append(name)
        pos += 2 + length
    return ticks / 45000.0, clips


def bluray_main_title(root: str) -> Optional[DiscTitle]:
    bdmv = _child(root, "BDMV")
    stream = _child(bdmv, "STREAM") if bdmv else None
    if not stream:
        return None
    best: Optional[DiscTitle] = None
    playlist = _child(bdmv, "PLAYLIST")
    for name in sorted(os.listdir(playlist)) if playlist else []:
        if not name.lower().endswith(".mpls"):
            continue
        dur, names = parse_mpls(os.path.join(playlist, name))
        if not names or len(set(names)) != len(names):   # clip répété : liste de lecture leurre
            continue
        files = [_child(stream, f"{c}.m2ts") or _child(stream, f"{c}.mts") for c in names]
        if not all(files):
            continue
        size = sum(os.path.getsize(p) for p in files)
        t = DiscTitle("bluray", [_rel(root, p) for p in files], dur,
                      f"{name} · {len(files)} clip{'s' if len(files) > 1 else ''}", size)
        if best is None or (round(t.duration), t.size) > (round(best.duration), best.size):
            best = t
    if best is None:   # pas de liste de lecture lisible : le plus gros clip
        m2ts = [os.path.join(stream, e) for e in os.listdir(stream) if e.lower().endswith((".m2ts", ".mts"))]
        if m2ts:
            big = max(m2ts, key=os.path.getsize)
            best = DiscTitle("bluray", [_rel(root, big)], 0.0, os.path.basename(big), os.path.getsize(big))
    return best


def find_main_title(root: str) -> DiscTitle:
    title = bluray_main_title(root) or dvd_main_title(root)
    if not title:
        raise IsoError("Ni DVD (dossier VIDEO_TS) ni Blu-ray (dossier BDMV) dans cette image disque.")
    return title


def input_url(root: str, clips: List[str]) -> str:
    """Entrée FFmpeg : le fichier seul, ou « concat:A|B|C » pour enchaîner les morceaux."""
    paths = [os.path.join(root, c) for c in clips]
    return paths[0] if len(paths) == 1 else "concat:" + "|".join(paths)


# ----------------------------------------------------------------------------
# Montage Windows (Mount-DiskImage), avec compteur : analyse + encodages parallèles
# ----------------------------------------------------------------------------
def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _powershell(script: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-Command", script], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, creationflags=_NO_WINDOW if _WIN else 0)


def _mount_backend(iso_path: str) -> Tuple[str, bool]:
    """Monte l'ISO → (racine « E:\\ », montée par nous ?). Déjà montée par l'utilisateur : réutilisée."""
    if not _WIN:
        raise IsoError("Le montage des images ISO n'est disponible que sous Windows.")
    p = _ps_quote(iso_path)
    script = (
        "$ErrorActionPreference='Stop';"
        f"$img=Get-DiskImage -ImagePath {p};"
        "$ours=$false;"
        "if(-not $img.Attached){"
        f"$img=Mount-DiskImage -ImagePath {p} -Access ReadOnly -PassThru;$ours=$true}};"
        "$d=$null;"
        "for($i=0;$i -lt 40 -and -not $d;$i++){"
        "$d=($img|Get-Volume -ErrorAction SilentlyContinue).DriveLetter;"
        f"if(-not $d){{Start-Sleep -Milliseconds 250;$img=Get-DiskImage -ImagePath {p}}}}};"
        "Write-Output \"$d|$ours\""
    )
    try:
        proc = _powershell(script)
    except Exception as e:
        raise IsoError(f"Montage de l'ISO impossible : {e}") from e
    out = (proc.stdout or "").strip().splitlines()
    letter, _, ours = (out[-1] if out else "").partition("|")
    letter = letter.strip()
    if proc.returncode != 0 or len(letter) != 1:
        err = (proc.stderr or "").strip().splitlines()
        raise IsoError("Montage de l'ISO impossible" + (f" : {err[0][:200]}" if err else "")
                       + " (fichier ISO valide ?)")
    return f"{letter}:\\", ours.strip().lower() == "true"


def _unmount_backend(iso_path: str) -> None:
    if not _WIN:
        return
    try:
        _powershell(f"Dismount-DiskImage -ImagePath {_ps_quote(iso_path)} | Out-Null")
    except Exception as e:
        log(f"Démontage de l'ISO {iso_path} : {e}", level="WARN")


_lock = threading.Lock()
_mounts: Dict[str, List] = {}     # clé → [racine, montée par nous, compteur, chemin de l'ISO]


def _key(iso_path: str) -> str:
    return os.path.normcase(os.path.abspath(iso_path))


def mount_iso(iso_path: str) -> str:
    with _lock:
        m = _mounts.get(_key(iso_path))
        if m:
            m[2] += 1
            return m[0]
        root, ours = _mount_backend(iso_path)
        _mounts[_key(iso_path)] = [root, ours, 1, iso_path]
        log(f"ISO montée : {iso_path} → {root}" + ("" if ours else " (déjà montée)"))
        return root


def unmount_iso(iso_path: str) -> None:
    with _lock:
        m = _mounts.get(_key(iso_path))
        if not m:
            return
        m[2] -= 1
        if m[2] > 0:
            return
        del _mounts[_key(iso_path)]
    if m[1]:
        _unmount_backend(iso_path)
        log(f"ISO démontée : {iso_path}")


def unmount_all() -> None:
    """Fermeture de l'application : démonte les ISO encore montées par nous."""
    with _lock:
        items = list(_mounts.values())
        _mounts.clear()
    for _root, ours, _n, path in items:
        if ours:
            _unmount_backend(path)


@contextmanager
def mounted(iso_path: str):
    """Racine du disque monté ; démonté à la sortie (si personne d'autre ne l'utilise)."""
    root = mount_iso(iso_path)
    try:
        yield root
    finally:
        unmount_iso(iso_path)
