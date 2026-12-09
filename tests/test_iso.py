"""« Conv ISO » : film principal d'une image disque DVD / Blu-ray.

Le montage Windows (Mount-DiskImage) est simulé : la « racine du disque monté » est un dossier
contenant une vraie structure VIDEO_TS ou BDMV (VOB / m2ts encodés par FFmpeg, IFO / MPLS
construits octet par octet).
"""
import os
import struct
import subprocess
from pathlib import Path

import pytest

from app import iso
from app.config import DEFAULT_SETTINGS
from app.encoder import EncodeJob, Encoder
from app.jobs import finalize_job_settings, make_iso_job
from tests.conftest import HAS_FFMPEG, probe

needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe absent")
WHITE = (235, 128, 128)   # Y, Cr, Cb
BLACK = (16, 128, 128)


# ---------------------------------------------------------------- disques de test
def _bcd(n):
    return ((n // 10) << 4) | (n % 10)


def build_vts_ifo(durations, colors=(WHITE, BLACK)):
    """VTS_xx_0.IFO minimal : une table PGC (une entrée par durée) et la palette des sous-titres."""
    data = bytearray(4 * 2048)
    data[0:12] = b"DVDVIDEO-VTS"
    struct.pack_into(">I", data, 0xCC, 1)              # table PGC au secteur 1
    base = 2048
    struct.pack_into(">H", data, base, len(durations))
    pgc_size = 0xA4 + 64 + 16
    for i, d in enumerate(durations):
        off = 8 + len(durations) * 8 + i * pgc_size
        struct.pack_into(">II", data, base + 8 + i * 8, 0x81000000, off)
        pgc = base + off
        h, m, sec = int(d // 3600), int(d % 3600 // 60), int(d % 60)
        data[pgc + 4:pgc + 8] = bytes([_bcd(h), _bcd(m), _bcd(sec), 0x40])   # 25 i/s
        for k, (y, cr, cb) in enumerate(colors):
            data[pgc + 0xA4 + k * 4:pgc + 0xA4 + k * 4 + 4] = bytes([0, y, cr, cb])
    return bytes(data)


def build_mpls(items):
    """Liste de lecture Blu-ray : items = [(« 00001 », secondes), …]."""
    pl = 40
    head = bytearray(pl)
    head[0:8] = b"MPLS0200"
    struct.pack_into(">I", head, 8, pl)
    body = bytearray()
    for name, secs in items:
        item = name.encode("ascii") + b"M2TS" + b"\x00\x01" + b"\x00" + struct.pack(">II", 0, int(secs * 45000))
        item += b"\x00" * 10
        body += struct.pack(">H", len(item)) + item
    playlist = struct.pack(">IHHH", 6 + len(body), 0, len(items), 0) + body
    return bytes(head) + playlist


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def _pts(pts):
    return bytes([0x21 | (((pts >> 30) & 7) << 1), (pts >> 22) & 0xFF, (((pts >> 15) & 0x7F) << 1) | 1,
                  (pts >> 7) & 0xFF, ((pts & 0x7F) << 1) | 1])


def _pack_header(scr):
    return (b"\x00\x00\x01\xBA" + bytes([0x44 | (((scr >> 30) & 7) << 3) | ((scr >> 28) & 3), (scr >> 20) & 0xFF,
                                       ((scr >> 12) & 0xF8) | 0x04 | ((scr >> 13) & 3), (scr >> 5) & 0xFF,
                                       ((scr & 0x1F) << 3) | 0x04, 0x01, 0x01, 0x89, 0xC3, 0xF8]))


def build_dvd_subtitles(times=(0.5, 2.0)):
    """Flux MPEG-PS avec un vrai sous-titre DVD (SPU : bande 16x2 couleur 1) à chaque instant."""
    x, y, w, h = 100, 400, 16, 2
    line = bytes([0x04, 0x10])                            # RLE : 16 pixels de couleur 1
    rle = line * h
    dc1 = 4 + len(rle)
    dc2 = dc1 + 24
    c1 = struct.pack(">HH", 0, dc2) + b"\x01\x03\x01\x20\x04\xff\xf0\x05" + bytes(
        [x >> 4, ((x & 15) << 4) | ((x + w - 1) >> 8), (x + w - 1) & 255,
         y >> 4, ((y & 15) << 4) | ((y + h - 1) >> 8), (y + h - 1) & 255]) + b"\x06" + struct.pack(">HH", 4, 6) + b"\xff"
    spu_body = rle + c1 + struct.pack(">HH", 90, dc2) + b"\x02\xff"
    spu = struct.pack(">HH", 4 + len(spu_body), dc1) + spu_body
    out = bytearray()
    for t in times:
        pts = int(t * 90000)
        hdr = b"\x81\x80\x05" + _pts(pts)
        data = b"\x20" + spu
        out += _pack_header(pts) + b"\x00\x00\x01\xBD" + struct.pack(">H", len(hdr) + len(data)) + hdr + data
    return bytes(out + b"\x00\x00\x01\xB9")


def make_dvd(root, dur=4):
    """VIDEO_TS : film VTS_01 (2 VOB, MPEG-2 + AC3 5.1) et bonus VTS_02 plus court."""
    vts = root / "VIDEO_TS"
    vts.mkdir(parents=True)
    whole, subs = root / "film.vob", root / "subs.vob"
    subs.write_bytes(build_dvd_subtitles())
    _ffmpeg("-f", "lavfi", "-i", f"testsrc=d={dur}:s=720x576:r=25", "-f", "lavfi", "-i", f"sine=d={dur}",
            "-i", str(subs), "-map", "0", "-map", "1", "-map", "2",
            "-c:v", "mpeg2video", "-b:v", "3M", "-c:a", "ac3", "-ac", "6", "-c:s", "copy", "-f", "vob", str(whole))
    raw = whole.read_bytes()
    whole.unlink()
    subs.unlink()
    cut = (len(raw) // 2 // 2048) * 2048                 # coupure sur un pack de 2048 octets
    (vts / "VTS_01_1.VOB").write_bytes(raw[:cut])
    (vts / "VTS_01_2.VOB").write_bytes(raw[cut:])
    (vts / "VTS_01_0.IFO").write_bytes(build_vts_ifo([1, dur]))
    _ffmpeg("-f", "lavfi", "-i", "testsrc=d=1:s=720x576:r=25", "-c:v", "mpeg2video", "-f", "vob",
            str(vts / "VTS_02_1.VOB"))
    (vts / "VTS_02_0.IFO").write_bytes(build_vts_ifo([1]))
    (vts / "VIDEO_TS.IFO").write_bytes(b"DVDVIDEO-VMG")
    return root


def make_bluray(root):
    """BDMV : film = 00000.mpls (clips 00001 + 00002, 2 s chacun), bonus 00003, liste leurre."""
    stream = root / "BDMV" / "STREAM"
    playlist = root / "BDMV" / "PLAYLIST"
    stream.mkdir(parents=True)
    playlist.mkdir(parents=True)
    for name, dur, offset in (("00001", 2, 0), ("00002", 2, 2), ("00003", 1, 0)):
        _ffmpeg("-f", "lavfi", "-i", f"testsrc=d={dur}:s=1280x720:r=24", "-f", "lavfi", "-i", f"sine=d={dur}",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", "-ac", "6", "-output_ts_offset", str(offset),
                "-mpegts_m2ts_mode", "1", "-f", "mpegts", str(stream / f"{name}.m2ts"))
    (playlist / "00000.mpls").write_bytes(build_mpls([("00001", 2), ("00002", 2)]))
    (playlist / "00001.mpls").write_bytes(build_mpls([("00003", 1)]))
    (playlist / "00002.mpls").write_bytes(build_mpls([("00003", 3), ("00003", 3)]))   # leurre
    return root


@pytest.fixture
def fake_mount(monkeypatch):
    """Montage simulé : ISO → dossier « disque » ; enregistre montages et démontages."""
    disks, calls = {}, {"mount": 0, "unmount": []}

    def mount(path):
        calls["mount"] += 1
        key = os.path.normcase(os.path.abspath(path))
        if key not in disks:
            raise iso.IsoError("Montage de l'ISO impossible (fichier ISO valide ?)")
        return disks[key], True

    monkeypatch.setattr(iso, "_mount_backend", mount)
    monkeypatch.setattr(iso, "_unmount_backend", lambda p: calls["unmount"].append(p))
    monkeypatch.setattr(iso, "_mounts", {})

    def register(iso_file, disk_dir):
        size = sum(f.stat().st_size for f in Path(disk_dir).rglob("*") if f.is_file())
        with open(iso_file, "wb") as f:                   # taille d'une vraie ISO : tout le disque
            f.truncate(size + 2048 * 100)
        disks[os.path.normcase(os.path.abspath(str(iso_file)))] = str(disk_dir)
        return str(iso_file)
    return register, calls


# ---------------------------------------------------------------- lecture du disque
def test_parse_vts_ifo_duration_and_palette(tmp_path):
    p = tmp_path / "VTS_01_0.IFO"
    p.write_bytes(build_vts_ifo([65, 6702]))              # bonus 1 min 05, film 1 h 51 min 42
    dur, pal, total = iso.parse_vts_ifo(str(p))
    assert dur == 6702 and total == 6702 + 65
    assert pal[0] == "ffffff" and pal[1] == "000000" and len(pal) == 16
    p.write_bytes(b"pas un IFO")
    assert iso.parse_vts_ifo(str(p)) == (0.0, [], 0.0)


def test_parse_mpls(tmp_path):
    p = tmp_path / "00800.mpls"
    p.write_bytes(build_mpls([("00055", 3600.5), ("00056", 1800)]))
    dur, clips = iso.parse_mpls(str(p))
    assert clips == ["00055", "00056"] and abs(dur - 5400.5) < 0.01


def test_dvd_main_title(tmp_path):
    vts = tmp_path / "video_ts"                           # casse indifférente
    vts.mkdir()
    for n, parts, durs in ((1, 1, [120]), (2, 3, [5400, 60]), (3, 1, [30])):
        for k in range(1, parts + 1):
            (vts / f"VTS_{n:02d}_{k}.VOB").write_bytes(b"\0" * 4096)
        (vts / f"VTS_{n:02d}_0.IFO").write_bytes(build_vts_ifo(durs))
    t = iso.find_main_title(str(tmp_path))
    assert t.kind == "dvd" and t.duration == 5400 and t.max_duration == 5460 and t.kind_label == "DVD"
    assert [os.path.basename(c) for c in t.clips] == ["VTS_02_1.VOB", "VTS_02_2.VOB", "VTS_02_3.VOB"]
    assert t.label == "VTS_02 · 3 fichiers VOB" and t.size == 3 * 4096 and t.palette[0] == "ffffff"
    url = iso.input_url("E:\\", t.clips)
    assert url.startswith("concat:E:\\") and url.count("|") == 2


def test_bluray_main_title_skips_decoy(tmp_path):
    stream = tmp_path / "BDMV" / "STREAM"
    playlist = tmp_path / "BDMV" / "PLAYLIST"
    stream.mkdir(parents=True)
    playlist.mkdir(parents=True)
    for c in ("00001", "00002", "00003"):
        (stream / f"{c}.m2ts").write_bytes(b"\0" * 1000)
    (playlist / "00000.mpls").write_bytes(build_mpls([("00001", 5000), ("00002", 1500)]))
    (playlist / "00001.mpls").write_bytes(build_mpls([("00003", 60)]))
    (playlist / "00002.mpls").write_bytes(build_mpls([("00003", 9000), ("00003", 9000)]))   # leurre
    (playlist / "00003.mpls").write_bytes(build_mpls([("00009", 9999)]))                    # clip absent
    t = iso.find_main_title(str(tmp_path))
    assert t.kind == "bluray" and t.duration == 6500 and t.label == "00000.mpls · 2 clips"
    assert [os.path.basename(c) for c in t.clips] == ["00001.m2ts", "00002.m2ts"]
    # sans liste de lecture : le plus gros clip
    for f in playlist.iterdir():
        f.unlink()
    (stream / "00002.m2ts").write_bytes(b"\0" * 5000)
    t = iso.find_main_title(str(tmp_path))
    assert [os.path.basename(c) for c in t.clips] == ["00002.m2ts"] and t.duration == 0


def test_not_a_disc(tmp_path):
    with pytest.raises(iso.IsoError):
        iso.find_main_title(str(tmp_path))


def test_mount_refcount_and_already_mounted(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(iso, "_mounts", {})
    monkeypatch.setattr(iso, "_mount_backend", lambda p: (calls.append("m") or "E:\\", True))
    monkeypatch.setattr(iso, "_unmount_backend", lambda p: calls.append("u"))
    with iso.mounted(str(tmp_path / "a.iso")) as root:
        assert root == "E:\\"
        with iso.mounted(str(tmp_path / "a.iso")):        # analyse + encodage en même temps
            pass
        assert calls == ["m"]
    assert calls == ["m", "u"]
    # déjà montée par l'utilisateur (double-clic) : réutilisée, jamais démontée par l'appli
    calls.clear()
    monkeypatch.setattr(iso, "_mount_backend", lambda p: (calls.append("m") or "F:\\", False))
    with iso.mounted(str(tmp_path / "b.iso")):
        pass
    assert calls == ["m"]
    # fermeture de l'appli : ce que l'appli a monté est démonté
    monkeypatch.setattr(iso, "_mount_backend", lambda p: ("G:\\", True))
    iso.mount_iso(str(tmp_path / "c.iso"))
    iso.unmount_all()
    assert calls == ["m", "u"] and iso._mounts == {}


@pytest.mark.skipif(os.name == "nt", reason="hors Windows uniquement")
def test_mount_outside_windows_is_clear_error(tmp_path):
    with pytest.raises(iso.IsoError, match="Windows"):
        iso._mount_backend(str(tmp_path / "a.iso"))


# ---------------------------------------------------------------- commandes FFmpeg
DVD_INFO = {"streams": [
    {"index": 0, "codec_type": "video", "codec_name": "mpeg2video", "width": 720, "height": 576,
     "pix_fmt": "yuv420p", "sample_aspect_ratio": "64:45", "field_order": "tt"},
    {"index": 1, "codec_type": "audio", "codec_name": "ac3", "channels": 6},
    {"index": 2, "codec_type": "subtitle", "codec_name": "dvd_subtitle"}]}
PAL = ["ffffff", "000000"] + ["808080"] * 14


def _dvd_job(**kw):
    base = dict(output_path="o.mkv", container="mkv", codec="h264", local=True, iso_path="D:\\a.iso",
                iso_kind="dvd", iso_palette=PAL)
    base.update(kw)
    return EncodeJob("concat:E:\\VIDEO_TS\\VTS_01_1.VOB|E:\\VIDEO_TS\\VTS_01_2.VOB", **base)


def test_dvd_command_palette_and_genpts():
    cmd = Encoder().build_command(_dvd_job(), DVD_INFO)
    i = cmd.index("-i")
    assert cmd[cmd.index("-fflags") + 1] == "+genpts" and cmd.index("-fflags") < i
    pal = ",".join(PAL)
    pos = [k for k, a in enumerate(cmd) if a == "-palette:s"]
    assert len(pos) == 2 and pos[0] < i < pos[1] and cmd[pos[0] + 1] == cmd[pos[1] + 1] == pal
    assert cmd[cmd.index("-c:s:0") + 1] == "dvdsub"
    assert "bwdif" in cmd[cmd.index("-vf") + 1]            # DVD entrelacé
    # repli : sous-titres copiés tels quels
    cmd = Encoder().build_command(_dvd_job(dvdsub_copy=True), DVD_INFO)
    assert "-palette:s" not in cmd and cmd[cmd.index("-c:s:0") + 1] == "copy"
    # MP4 : sous-titres DVD impossibles, pas de palette
    cmd = Encoder().build_command(_dvd_job(output_path="o.mp4", container="mp4"), DVD_INFO)
    assert "-palette:s" not in cmd and "-c:s:0" not in cmd
    # fichier local ordinaire : inchangé
    cmd = Encoder().build_command(EncodeJob("a.mkv", output_path="o.mkv", container="mkv", local=True), DVD_INFO)
    assert "-fflags" not in cmd and "-palette:s" not in cmd


# ---------------------------------------------------------------- vérification de la durée
def _validate(monkeypatch, tmp_path, out_seconds, src_probe_seconds=161.0, lo=7100.0, hi=7230.0):
    """Vérification d'un encodage ISO : ffprobe se trompe sur la source (VOB enchaînés)."""
    out = tmp_path / "out.mkv"
    out.write_bytes(b"\0" * 4096)
    enc = Encoder()
    monkeypatch.setattr(enc, "probe", lambda p: {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}],
                                                 "format": {"duration": str(out_seconds)}})
    monkeypatch.setattr(enc, "keyframe_max_gap", lambda p, d: 2.0)
    monkeypatch.setattr(enc, "black_output_check", lambda s, o, d: "")
    job = _dvd_job(output_path=str(out), expected_duration=lo, expected_max_duration=hi)
    src = {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}], "format": {"duration": str(src_probe_seconds)}}
    return enc._validate_output(job, src, src_probe_seconds)


def test_iso_duration_uses_disc_not_ffprobe(monkeypatch, tmp_path):
    """Cas réel (Omar et Fred, le spectacle) : 7104 s encodées, ffprobe annonçait 161 s → refusé à tort."""
    assert _validate(monkeypatch, tmp_path, 7104) == ""
    assert _validate(monkeypatch, tmp_path, 7220) == ""                       # bonus du même jeu inclus
    assert "tronqué" in _validate(monkeypatch, tmp_path, 3000)                # encodage interrompu
    assert "au plus" in _validate(monkeypatch, tmp_path, 9000)
    assert _validate(monkeypatch, tmp_path, 7104, lo=0, hi=0) == ""           # IFO sans durée : pas de contrôle


# ---------------------------------------------------------------- encodages réels
def _run(job):
    finalize_job_settings(job, dict(DEFAULT_SETTINGS, hardware_accel="none", preset="ultrafast"), "none")
    Encoder().encode(job)
    return job


def _probe_title(iso_file):
    with iso.mounted(iso_file) as root:
        disc = iso.find_main_title(root)
        return disc, Encoder().probe(iso.input_url(root, disc.clips))


@needs_ffmpeg
def test_real_dvd_iso_to_h264_and_delete_iso(tmp_path, fake_mount):
    register, calls = fake_mount
    iso_file = register(tmp_path / "Mariage.iso", make_dvd(tmp_path / "disque"))
    disc, info = _probe_title(iso_file)
    assert disc.kind == "dvd" and len(disc.clips) == 2
    assert sorted(s["codec_name"] for s in info["streams"]) == ["ac3", "dvd_subtitle", "mpeg2video"]
    dest = tmp_path / "Mariage.mkv"
    job = make_iso_job(iso_file, disc, "h264", "copy", "keep", str(dest), delete_original=True, info=info)
    assert job.video_path == iso_file
    assert job.expected_duration == 4 and job.expected_max_duration == 5    # IFO : film 4 s + bonus 1 s
    _run(job)
    assert job.status == "done", job.message
    assert job.video_path == iso_file                     # l'original est l'ISO, pas le lecteur monté
    assert iso._mounts == {} and len(calls["unmount"]) == 2   # analyse + encodage : démontée à chaque fois
    assert Encoder.save_local(job), job.message
    assert job.status == "replaced" and dest.exists() and not os.path.exists(iso_file)
    st = probe(dest)["streams"]
    assert [s["codec_name"] for s in st] == ["h264", "ac3", "dvd_subtitle"]
    assert st[1]["channels"] == 6
    assert any("palette du disque" in p for p in job.plan), job.plan
    # le MKV porte la palette de l'IFO : les lecteurs affichent les sous-titres avec les bonnes couleurs
    extradata = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s:0", "-show_entries",
                                "stream=extradata", "-show_data", "-of", "compact", str(dest)],
                               capture_output=True, text=True).stdout
    assert "palette: ffffff," in extradata and " 000000," in extradata, extradata


@needs_ffmpeg
def test_real_bluray_iso_to_hevc_keeps_iso(tmp_path, fake_mount):
    register, calls = fake_mount
    iso_file = register(tmp_path / "Concert.iso", make_bluray(tmp_path / "bd"))
    disc, info = _probe_title(iso_file)
    assert disc.kind == "bluray" and disc.duration == 4 and len(disc.clips) == 2
    dest = tmp_path / "Concert.mkv"
    job = make_iso_job(iso_file, disc, "hevc", "aac", "stereo", str(dest), info=info)
    assert job.expected_duration == job.expected_max_duration == 4
    _run(job)
    assert job.status == "done", job.message
    assert Encoder.save_local(job), job.message
    assert job.status == "saved" and os.path.exists(iso_file)
    st = probe(dest)["streams"]
    assert [s["codec_name"] for s in st] == ["hevc", "aac"] and st[1]["channels"] == 2
    assert abs(float(probe(dest)["format"]["duration"]) - 4) < 0.5   # les 2 clips enchaînés


@needs_ffmpeg
def test_iso_mount_failure_is_reported(tmp_path, fake_mount):
    register, _calls = fake_mount
    bad = tmp_path / "Abime.iso"
    bad.write_bytes(b"x")                                 # non enregistré : montage refusé
    job = make_iso_job(str(bad), iso.DiscTitle("dvd", ["VIDEO_TS/VTS_01_1.VOB"]), "hevc", "copy", "keep",
                       str(tmp_path / "Abime.mkv"))
    _run(job)
    assert job.status == "error" and "Montage" in job.message and bad.exists()


# ---------------------------------------------------------------- assistant (Xvfb)
try:
    import tkinter  # noqa: F401
    _tk = True
except Exception:
    _tk = False


@pytest.mark.skipif(not HAS_FFMPEG or not _tk or not os.environ.get("DISPLAY"),
                    reason="pas d'affichage (lancer avec xvfb-run)")
def test_conv_iso_button_and_wizard(tmp_path, monkeypatch, fake_mount):
    from app import local_convert
    from app.gui import App
    from tests.test_gui_workflow import pump

    register, calls = fake_mount
    iso_file = register(tmp_path / "Vacances 2003.iso", make_dvd(tmp_path / "disque"))
    app = App()
    try:
        app.encoder.detect_hardware = lambda: "none"
        app.settings.update(hardware_accel="none", preferred_codec="hevc", preset="ultrafast")
        app._show_page("scan")
        assert app.btn_conv_iso.cget("text") == "Conv ISO"
        monkeypatch.setattr(local_convert.filedialog, "askopenfilename", lambda **k: iso_file)
        app.btn_conv_iso.invoke()
        dlg = app._local_dialog
        assert dlg.iso and "image disque" in dlg.win.title()
        assert pump(app, lambda: str(dlg.btn_next.cget("state")) == "normal", 30), dlg.lbl_info.cget("text")
        info = dlg.lbl_info.cget("text")
        assert info.startswith("DVD · film principal VTS_01 · 2 fichiers VOB") and "mpeg2video 720x576" in info
        # H.265 / H.264 proposés ; DVD 720x576 : rien à réduire
        dlg.video_buttons["h264"].invoke()
        assert dlg.resolution_buttons == {}
        dlg.next()
        dlg.next()
        assert dlg.dest_entry.get() == str(tmp_path / "Vacances 2003.mkv")
        assert dlg.del_var.get() is False                 # case proposée, pas cochée
        assert "l’ISO « Vacances 2003.iso »" in dlg.del_box.cget("text")
        dlg.del_box.toggle()                              # l'utilisateur la coche
        dlg.next()
        job = app.queue.snapshot()[0]
        assert job.iso_path == iso_file and job.iso_kind == "dvd" and job.delete_original
        assert app._codec_labels(job)[0] == "ISO DVD · mpeg2video"
        assert pump(app, lambda: job.status in ("replaced", "saved", "error", "discarded")
                    and not app.queue_running, 180), job.message
        assert job.status == "replaced", job.message
        assert not os.path.exists(iso_file) and (tmp_path / "Vacances 2003.mkv").exists()
        assert iso._mounts == {}
    finally:
        app._close()
