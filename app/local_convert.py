"""« Parcourir local… » : conversion d'un fichier choisi sur le disque, hors Plex.

Assistant en 3 étapes dans une seule fenêtre :
  1. Vidéo : H.265 ou H.264 (y compris H.265 → H.264) ; en H.264, résolution
     conservée ou réduite (1080p / 720p), 10 bits → 8 bits et HDR → SDR automatiques
  2. Audio : format (conserver, AAC, AC3, E-AC3, MP3) et canaux (conserver, 5.1, stéréo)
  3. Destination : par défaut le fichier d'origine (remplacement sécurisé)
puis le fichier entre dans la file et la conversion démarre.

« Conv ISO » : même assistant pour le film principal d'une image disque DVD / Blu-ray
(ISO montée par Windows le temps de l'analyse, puis de l'encodage — voir app/iso.py).
"""
from __future__ import annotations

import os
import threading
from pathlib import PurePath
from tkinter import filedialog
from typing import Any, Dict, Optional

import customtkinter as ctk

from .config import is_light_hevc
from .encoder import (LOCAL_AUDIO_BITRATES, is_hdr_stream, local_resolution_choices, local_video_cap,
                      scaled_size, source_video_kbps, video_bitrate_cap)
from .jobs import container_for_path, default_local_destination, make_iso_job, make_local_job
from .logger import log
from .theme import ACCENT, ACCENT_HOVER, BG, CARD, MUTED, PANEL, TEXT, WARN

VIDEO_TYPES = [
    ("Vidéos", "*.mkv *.mp4 *.m4v *.avi *.mov *.wmv *.asf *.mpg *.mpeg *.vob *.ts *.m2ts *.mts "
               "*.flv *.webm *.divx *.3gp *.ogm *.rm *.rmvb"),
    ("Tous les fichiers", "*.*"),
]
AUDIO_CHOICES = [
    ("copy", "Conserver tel quel"),
    ("aac", "AAC (le plus compatible)"),
    ("ac3", "AC3 — Dolby Digital"),
    ("eac3", "E-AC3 — Dolby Digital Plus"),
    ("mp3", "MP3"),
]
ISO_TYPES = [("Images disque DVD / Blu-ray", "*.iso *.ISO"), ("Tous les fichiers", "*.*")]
LAYOUT_CHOICES = [("keep", "Conserver les canaux"), ("5.1", "5.1"), ("stereo", "Stéréo")]


def _fmt_size(n: float) -> str:
    n = float(n or 0)
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} Go"
    return f"{n / 1024 ** 2:.0f} Mo"


def _fmt_dur(s: float) -> str:
    s = int(s or 0)
    h, r = divmod(s, 3600)
    m, sec = divmod(r, 60)
    return f"{h}h{m:02d}" if h else f"{m} min {sec:02d} s"


def describe_source(info: Dict[str, Any], path: str, encoder, size: Optional[int] = None,
                    duration: Optional[float] = None) -> str:
    streams = info.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), {})
    parts = []
    if v:
        hdr = " HDR" if is_hdr_stream(v) else ""
        parts.append(f"{v.get('codec_name', '?')} {v.get('width', '?')}x{v.get('height', '?')}{hdr}")
    for a in (s for s in streams if s.get("codec_type") == "audio"):
        lang = (a.get("tags") or {}).get("language", "")
        ch = a.get("channels") or "?"
        layout = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}.get(ch, f"{ch}ch")
        parts.append(f"audio {a.get('codec_name', '?')} {layout}" + (f" ({lang})" if lang else ""))
    n_subs = sum(1 for s in streams if s.get("codec_type") == "subtitle")
    if n_subs:
        parts.append(f"{n_subs} sous-titre(s)")
    if size is None:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
    parts.append(_fmt_size(size))
    parts.append(_fmt_dur(duration or encoder.probe_duration(info)))
    return " · ".join(parts)


def ask_local_file(app) -> None:
    """Ouvre la fenêtre Windows de sélection, puis l'assistant."""
    initial = app.settings.get("last_local_dir") or os.path.expanduser("~")
    path = filedialog.askopenfilename(parent=app, title="Choisir une vidéo à convertir",
                                      initialdir=initial, filetypes=VIDEO_TYPES)
    if not path:
        return
    path = os.path.normpath(path)
    app.settings["last_local_dir"] = os.path.dirname(path)
    LocalConvertDialog(app, path)


def ask_iso_file(app) -> None:
    """« Conv ISO » : choix de l'image disque, puis le même assistant."""
    initial = app.settings.get("last_iso_dir") or app.settings.get("last_local_dir") or os.path.expanduser("~")
    path = filedialog.askopenfilename(parent=app, title="Choisir une image disque (ISO) à convertir",
                                      initialdir=initial, filetypes=ISO_TYPES)
    if not path:
        return
    path = os.path.normpath(path)
    app.settings["last_iso_dir"] = os.path.dirname(path)
    LocalConvertDialog(app, path, iso=True)


class LocalConvertDialog:
    def __init__(self, app, path: str, iso: bool = False):
        self.app = app
        self.path = path
        self.iso = iso                 # « Conv ISO » : path = l'image disque
        self.disc = None               # iso.DiscTitle du film principal
        self.info: Dict[str, Any] = {}
        self.codec = app.settings.get("preferred_codec", "hevc")
        self.resolution = 0            # H.264 : 0 = conserver, 1080 / 720 = réduction
        self.audio_target = "copy"
        self.audio_layout = "keep"
        self.dest = default_local_destination(path)
        self.delete_original = False if iso else self._same_stem_same_folder(self.dest)
        self.step = 0
        self.hdr = False
        self.src_hevc = False          # source déjà en H.265 → question « optimiser ? »
        self.src_video: Dict[str, Any] = {}
        w = self.win = ctk.CTkToplevel(app)
        w.title("Convertir une image disque (ISO)" if iso else "Convertir un fichier local")
        w.geometry("660x640")
        w.minsize(620, 600)
        w.configure(fg_color=BG)
        w.transient(app)
        w.after(150, w.lift)
        ctk.CTkLabel(w, text=PurePath(path.replace("\\", "/")).name, font=ctk.CTkFont(size=16, weight="bold"),
                     text_color=ACCENT, wraplength=600, justify="left").pack(anchor="w", padx=16, pady=(14, 2))
        self.lbl_info = ctk.CTkLabel(w, text="Montage et analyse de l'image disque…" if iso else "Analyse du fichier…",
                                     text_color=MUTED, wraplength=600,
                                     justify="left")
        self.lbl_info.pack(anchor="w", padx=16)
        self.lbl_step = ctk.CTkLabel(w, text="", text_color=MUTED)
        self.lbl_step.pack(anchor="w", padx=16, pady=(10, 0))
        self.body = ctk.CTkFrame(w, fg_color=PANEL, corner_radius=10)
        self.body.pack(fill="both", expand=True, padx=12, pady=8)
        nav = ctk.CTkFrame(w, fg_color=BG)
        nav.pack(fill="x", padx=12, pady=(0, 12))
        self.btn_back = ctk.CTkButton(nav, text="← Retour", width=100, fg_color="#333", command=self.back)
        self.btn_back.pack(side="left")
        ctk.CTkButton(nav, text="Annuler", width=100, fg_color="#333", command=self.close).pack(side="left", padx=8)
        self.btn_next = ctk.CTkButton(nav, text="Suivant →", width=180, fg_color=ACCENT, text_color="#111",
                                      hover_color=ACCENT_HOVER, command=self.next, state="disabled")
        self.btn_next.pack(side="right")
        w.protocol("WM_DELETE_WINDOW", self.close)
        app._local_dialog = self
        threading.Thread(target=self._probe, daemon=True).start()
        self.show_step(0)

    # ------------------------------------------------------------------
    def _probe(self):
        disc, err, info = None, "", {}
        if self.iso:
            from . import iso
            try:
                with iso.mounted(self.path) as root:
                    disc = iso.find_main_title(root)
                    info = self.app.encoder.probe(iso.input_url(root, disc.clips))
            except iso.IsoError as e:
                err = str(e)
            except Exception as e:
                err = f"Analyse de l'image disque impossible : {e}"
                log(err, level="WARN")
        else:
            info = self.app.encoder.probe(self.path)

        def apply():
            if not self.win.winfo_exists():
                return
            self.info = info
            self.disc = disc
            if err:
                self.lbl_info.configure(text=err, text_color=WARN)
                return
            if not info or not any(s.get("codec_type") == "video" for s in info.get("streams") or []):
                self.lbl_info.configure(
                    text=("Vidéo du disque illisible (disque protégé contre la copie ?)." if self.iso
                          else "Ce fichier n'est pas une vidéo lisible par FFmpeg."), text_color=WARN)
                return
            v = next(s for s in info["streams"] if s.get("codec_type") == "video")
            self.hdr = is_hdr_stream(v)
            self.src_hevc = (v.get("codec_name") or "").lower() == "hevc"
            self.src_video = v
            if self.hdr or self.src_hevc:
                self.codec = "hevc"
            desc = describe_source(info, self.path, self.app.encoder, size=self._src_size(),
                                   duration=self._src_duration())
            if disc:
                desc = f"{disc.kind_label} · film principal {disc.label} · {desc}"
            self.lbl_info.configure(text=desc, text_color=TEXT)
            self.btn_next.configure(state="normal")
            self.show_step(self.step)
        self.app._ui(apply)

    def _src_size(self) -> int:
        """Taille de la source : les fichiers du film pour une ISO (pas les bonus ni les menus)."""
        if self.disc is not None:
            return int(self.disc.size)
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def _src_duration(self) -> float:
        if self.disc is not None and self.disc.duration:
            return float(self.disc.duration)
        return self.app.encoder.probe_duration(self.info)

    def _same_stem_same_folder(self, dest: str) -> bool:
        a, b = PurePath(self.path.replace("\\", "/")), PurePath(dest.replace("\\", "/"))
        return (a != b and os.path.normcase(str(a.parent)) == os.path.normcase(str(b.parent))
                and a.stem.lower() == b.stem.lower())

    def _is_same_file(self, dest: str) -> bool:
        return os.path.normcase(os.path.abspath(dest)) == os.path.normcase(os.path.abspath(self.path))

    # ------------------------------------------------------------------
    def show_step(self, step: int):
        self.step = step
        for c in self.body.winfo_children():
            c.destroy()
        self.lbl_step.configure(text=f"Étape {step + 1} / 3")
        self.btn_back.configure(state="normal" if step > 0 else "disabled")
        self.btn_next.configure(text="Lancer la conversion" if step == 2
                                else "Optimiser →" if step == 0 and self.src_hevc and self.codec == "hevc"
                                else "Suivant →")
        [self._step_video, self._step_audio, self._step_dest][step]()

    def _choice_buttons(self, parent, choices, current, on_pick, width=260):
        btns = {}

        def paint():
            for k, b in btns.items():
                if not b.winfo_exists():
                    return          # étape redessinée par on_pick (changement de codec)
                sel = k == current["v"]
                b.configure(fg_color=ACCENT if sel else "#333", text_color="#111" if sel else TEXT)

        for key, label in choices:
            def pick(k=key):
                current["v"] = k
                on_pick(k)
                paint()
            b = ctk.CTkButton(parent, text=label, width=width, height=34, command=pick)
            b.pack(anchor="w", padx=16, pady=3)
            btns[key] = b
        paint()
        return btns

    def _step_video(self):
        ctk.CTkLabel(self.body, text="Convertir la vidéo en :", text_color=TEXT,
                     font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=16, pady=(12, 6))
        cur = {"v": self.codec}
        self.video_buttons = self._choice_buttons(
            self.body, [("hevc", "H.265 (HEVC) — fichier plus léger, recommandé"),
                        ("h264", "H.264 (AVC) — compatible avec tout")],
            cur, self._pick_codec, width=420)
        self.resolution_buttons = {}
        self.lbl_estimate = None
        if self.codec == "h264":
            self._step_video_h264()
        elif self.src_hevc:
            q, color = self.optimize_question()
            self.lbl_optimize = ctk.CTkLabel(self.body, text=q, text_color=color, wraplength=580, justify="left",
                                             font=ctk.CTkFont(weight="bold"))
            self.lbl_optimize.pack(anchor="w", padx=16, pady=(10, 4))
        elif self.hdr:
            ctk.CTkLabel(self.body, text="Source HDR : conservée en H.265 10 bits.",
                         text_color=MUTED, wraplength=560, justify="left").pack(anchor="w", padx=16, pady=6)

    def _pick_codec(self, codec: str):
        if codec != self.codec:
            self.codec = codec
            self.show_step(0)      # options propres au codec (résolution, optimisation H.265)

    def resolution_options(self):
        """[(0, « Conserver (3840x2160) »), (1080, « 1080p — 1920x1080 »), …] selon la source."""
        v = self.src_video
        w, h = int(v.get("width") or 0), int(v.get("height") or 0)
        opts = [(0, f"Conserver ({w}x{h})" if w and h else "Conserver")]
        for hgt in local_resolution_choices(v):
            ow, oh = scaled_size(v, hgt)
            opts.append((hgt, f"{hgt}p — {ow}x{oh}"))
        return opts

    def _step_video_h264(self):
        opts = self.resolution_options()
        if self.resolution not in dict(opts):
            self.resolution = 0
        if len(opts) > 1:
            ctk.CTkLabel(self.body, text="Résolution :", text_color=TEXT,
                         font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=16, pady=(12, 4))
            row = ctk.CTkFrame(self.body, fg_color=PANEL)
            row.pack(anchor="w")

            def pick(k):
                self.resolution = k
                self._refresh_estimate()
            self.resolution_buttons = self._choice_buttons(row, opts, {"v": self.resolution}, pick, width=260)
        notes = []
        if self.src_hevc:
            notes.append("Passage H.265 → H.264 : le H.264 compresse moins bien ; à résolution égale, "
                         "le fichier sera plus gros.")
        pix = (self.src_video.get("pix_fmt") or "").lower()
        if self.hdr:
            notes.append("Source HDR : convertie en SDR 8 bits (couleurs adaptées aux écrans non HDR).")
        elif any(t in pix for t in ("10le", "10be", "12le", "12be", "p010")):
            notes.append("Source 10 bits : convertie en 8 bits.")
        if notes:
            ctk.CTkLabel(self.body, text="\n".join(notes), text_color=MUTED, wraplength=580,
                         justify="left").pack(anchor="w", padx=16, pady=(8, 0))
        self.lbl_estimate = ctk.CTkLabel(self.body, text="", text_color=TEXT, wraplength=580, justify="left",
                                         font=ctk.CTkFont(weight="bold"))
        self.lbl_estimate.pack(anchor="w", padx=16, pady=(8, 4))
        self._refresh_estimate()

    def estimate_text(self):
        """Taille maximale estimée pour le codec et la résolution choisis : (texte, couleur)."""
        v = self.src_video
        cap = local_video_cap(self.info, v, self.codec, self.resolution if self.codec == "h264" else 0)
        dur = self._src_duration()
        size = self._src_size()
        if not (cap and dur and size):
            return "", TEXT
        src_k = source_video_kbps(self.info, v)
        other = max(0.0, size - src_k * 1000 / 8 * dur)        # audio, sous-titres
        est = cap * 1000 / 8 * dur + other
        txt = f"Taille estimée : au plus ≈ {_fmt_size(est)} (source : {_fmt_size(size)})"
        if est > size:
            return txt + "\n⚠ Plus gros que l'original : réduisez la résolution pour gagner de la place.", WARN
        return txt, TEXT

    def _refresh_estimate(self):
        if self.lbl_estimate is not None and self.lbl_estimate.winfo_exists():
            txt, color = self.estimate_text()
            self.lbl_estimate.configure(text=txt, text_color=color)

    def optimize_question(self):
        """« Ce fichier est déjà en H.265 (12,4 Mb/s · 8,6 Go). Voulez-vous l'optimiser ? »"""
        v = self.src_video
        kbps = source_video_kbps(self.info, v)
        size = self._src_size()
        dur = self._src_duration()
        cap = video_bitrate_cap(self.info, v, "hevc", optimize_hevc=True)
        est = size - max(0, (kbps - cap)) * 1000 / 8 * dur if (kbps and dur) else 0
        rate = f"{kbps / 1000:.1f} Mb/s · " if kbps else ""
        txt = (f"Ce fichier est déjà en H.265 ({rate}{_fmt_size(size)}). Voulez-vous l'optimiser ?"
               + (f"\nTaille estimée après optimisation : ≈ {_fmt_size(est)}" if est else ""))
        if is_light_hevc(kbps, int(v.get("width") or 0), int(v.get("height") or 0)):
            txt += ("\n⚠ Déjà très compressé : peu de place à gagner, et chaque réencodage "
                    "fait perdre un peu de qualité.")
            return txt, WARN
        return txt, TEXT

    def _step_audio(self):
        ctk.CTkLabel(self.body, text="Son (appliqué à chaque piste audio) :", text_color=TEXT,
                     font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=16, pady=(12, 6))
        row = ctk.CTkFrame(self.body, fg_color=PANEL)
        row.pack(fill="x")
        left = ctk.CTkFrame(row, fg_color=PANEL)
        left.pack(side="left", anchor="n")
        right = ctk.CTkFrame(row, fg_color=PANEL)
        right.pack(side="left", anchor="n", padx=(12, 0))
        ctk.CTkLabel(left, text="Format", text_color=MUTED).pack(anchor="w", padx=16)
        ctk.CTkLabel(right, text="Canaux", text_color=MUTED).pack(anchor="w", padx=16)
        cur_lay = {"v": self.audio_layout}
        self.rate_label = ctk.CTkLabel(self.body, text="", text_color=MUTED, wraplength=580, justify="left")

        def refresh():
            copy = self.audio_target == "copy"
            for k, b in self.layout_buttons.items():
                b.configure(state="disabled" if copy and k != "keep" else "normal")
            if copy and self.audio_layout != "keep":
                self.audio_layout = cur_lay["v"] = "keep"
                for k, b in self.layout_buttons.items():
                    b.configure(fg_color=ACCENT if k == "keep" else "#333",
                                text_color="#111" if k == "keep" else TEXT)
            if self.audio_target == "mp3":
                self.layout_buttons["5.1"].configure(state="disabled")
                if self.audio_layout == "5.1":
                    self.audio_layout = cur_lay["v"] = "stereo"
                    for k, b in self.layout_buttons.items():
                        b.configure(fg_color=ACCENT if k == "stereo" else "#333",
                                    text_color="#111" if k == "stereo" else TEXT)
            self.rate_label.configure(text=self._audio_summary())

        def pick_fmt(k):
            self.audio_target = k
            refresh()

        def pick_lay(k):
            self.audio_layout = k
            refresh()

        self.audio_buttons = self._choice_buttons(left, AUDIO_CHOICES, {"v": self.audio_target}, pick_fmt)
        self.layout_buttons = self._choice_buttons(right, LAYOUT_CHOICES, cur_lay, pick_lay, width=200)
        self.rate_label.pack(anchor="w", padx=16, pady=(10, 6))
        refresh()

    def _audio_summary(self) -> str:
        t = self.audio_target
        if t == "copy":
            return ("Pistes audio copiées sans perte. En MP4, une piste DTS/TrueHD/PCM sera convertie en AAC "
                    "(format non accepté par le MP4).")
        st, s51 = LOCAL_AUDIO_BITRATES[t]
        name = dict(AUDIO_CHOICES)[t].split(" ")[0]
        if t == "mp3":
            return f"{name} : {st} kb/s, stéréo au maximum."
        txt = f"{name} : {st} kb/s en stéréo, {s51} kb/s en 5.1."
        if t in ("ac3", "eac3"):
            txt += " Un 7.1 est réduit en 5.1."
        if self.audio_layout == "5.1":
            txt += " Une source stéréo reste stéréo (pas de faux 5.1)."
        return txt

    def _step_dest(self):
        ctk.CTkLabel(self.body, text="Enregistrer sous :", text_color=TEXT,
                     font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=16, pady=(12, 6))
        row = ctk.CTkFrame(self.body, fg_color=PANEL)
        row.pack(fill="x", padx=16)
        self.dest_entry = ctk.CTkEntry(row, width=440, fg_color=CARD)
        self.dest_entry.pack(side="left")
        self.dest_entry.insert(0, self.dest)
        self.dest_entry.bind("<KeyRelease>", lambda _e: self._dest_changed(self.dest_entry.get()))
        ctk.CTkButton(row, text="Parcourir…", width=110, fg_color="#333", command=self._browse_dest).pack(
            side="left", padx=8)
        self.del_var = ctk.BooleanVar(master=self.win, value=self.delete_original)
        self.del_box = ctk.CTkCheckBox(self.body, text="", variable=self.del_var, fg_color=ACCENT,
                                       command=lambda: setattr(self, "delete_original", bool(self.del_var.get())))
        self.dest_note = ctk.CTkLabel(self.body, text="", text_color=MUTED, wraplength=580, justify="left")
        self.dest_note.pack(anchor="w", padx=16, pady=(10, 2))
        self._dest_changed(self.dest)

    def _browse_dest(self):
        cur = self.dest_entry.get().strip() or self.dest
        cont = container_for_path(cur)
        path = filedialog.asksaveasfilename(
            parent=self.win, title="Destination du fichier converti",
            initialdir=os.path.dirname(cur), initialfile=os.path.basename(cur),
            defaultextension=f".{cont}",
            filetypes=[("Matroska (MKV)", "*.mkv"), ("MP4", "*.mp4")] if cont == "mkv"
            else [("MP4", "*.mp4"), ("Matroska (MKV)", "*.mkv")])
        if path:
            path = os.path.normpath(path)
            self.dest_entry.delete(0, "end")
            self.dest_entry.insert(0, path)
            self._dest_changed(path)

    def _normalize_dest(self, dest: str) -> str:
        dest = os.path.normpath(dest.strip()) if dest.strip() else ""
        ext = PurePath(dest.replace("\\", "/")).suffix.lower()
        if dest and ext not in (".mkv", ".mp4", ".m4v"):
            dest += ".mkv"   # seuls MKV et MP4 sont produits
        return dest

    def _dest_changed(self, raw: str):
        dest = self._normalize_dest(raw)
        changed = dest != getattr(self, "_last_dest", None)
        self._last_dest = dest
        self.dest = dest
        if not hasattr(self, "dest_note") or not self.dest_note.winfo_exists():
            return
        self.del_box.pack_forget()
        if not dest:
            self.dest_note.configure(text="Indiquez une destination.", text_color=WARN)
            return
        cont = container_for_path(dest).upper()
        if self._is_same_file(dest):
            self.delete_original = False
            self.dest_note.configure(
                text=f"Le fichier d'origine sera remplacé ({cont}), uniquement après vérification du résultat. "
                     "En cas d'erreur, l'original est conservé.", text_color=TEXT)
            return
        same_stem = self._same_stem_same_folder(dest)
        name = PurePath(self.path.replace("\\", "/")).name
        self.del_box.configure(text=f"Supprimer {'l’ISO' if self.iso else 'l’original'} « {name} » après vérification")
        self.del_box.pack(anchor="w", padx=16, pady=4)
        if changed:   # nouvelle destination : même nom dans le même dossier → l'original est remplacé
            self.del_var.set(same_stem and not self.iso)   # ISO : case proposée, jamais cochée d'office
        self.delete_original = bool(self.del_var.get())
        exists = os.path.exists(dest)
        txt = f"Nouveau fichier {cont}" + (" — un fichier existant de ce nom sera écrasé." if exists else ".")
        self.dest_note.configure(text=txt, text_color=WARN if exists else TEXT)

    # ------------------------------------------------------------------
    def back(self):
        if self.step > 0:
            self.show_step(self.step - 1)

    def next(self):
        if self.step < 2:
            self.show_step(self.step + 1)
            return
        self.launch()

    def launch(self) -> bool:
        if hasattr(self, "dest_entry") and self.dest_entry.winfo_exists():
            self._dest_changed(self.dest_entry.get())
        if not self.dest:
            return False
        parent = os.path.dirname(self.dest)
        if parent and not os.path.isdir(parent):
            self.dest_note.configure(text=f"Dossier introuvable : {parent}", text_color=WARN)
            return False
        delete = self.delete_original and not self._is_same_file(self.dest)
        max_h = self.resolution if self.codec == "h264" else 0
        if self.iso:
            job = make_iso_job(self.path, self.disc, self.codec, self.audio_target, self.audio_layout,
                               self.dest, delete_original=delete, info=self.info, max_height=max_h)
        else:
            job = make_local_job(self.path, self.codec, self.audio_target, self.audio_layout, self.dest,
                                 delete_original=delete, info=self.info, max_height=max_h)
        job.optimize_hevc = self.src_hevc and self.codec == "hevc"   # confirmé par « Optimiser → »
        if not self.app.queue.add(job):
            self.lbl_info.configure(text="Ce fichier est déjà dans la file d'encodage.", text_color=WARN)
            return False
        res = f" {job.max_height}p" if job.max_height else ""
        log(f"Conversion {'ISO' if self.iso else 'locale'} : {self.path} → {self.dest} ({self.codec}{res}, audio {self.audio_target}/"
            f"{self.audio_layout}, supprimer l'original={job.delete_original})")
        self.app._log(f"Conversion locale ajoutée : {PurePath(self.path.replace(chr(92), '/')).name}")
        self.close()
        self.app._show_page("queue")
        if not self.app.queue_running:
            self.app._start_queue()
        return True

    def close(self):
        try:
            self.win.destroy()
        except Exception:
            pass
        if getattr(self.app, "_local_dialog", None) is self:
            self.app._local_dialog = None

