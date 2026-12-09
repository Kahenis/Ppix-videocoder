"""« Parcourir local… » : H.265 → H.264, réduction de résolution, 10 bits → 8 bits, HDR → SDR.

Ces possibilités sont réservées à la conversion locale : la conversion Plex garde ses règles
(source H.265 ou HDR → H.265 imposé).
"""
import os

import pytest

from app.config import DEFAULT_SETTINGS
from app.encoder import (EncodeJob, Encoder, is_hdr_stream, local_resolution_choices, local_video_cap, scaled_size,
                         video_bitrate_cap)
from app.jobs import finalize_job_settings, make_local_job
from tests.conftest import HAS_FFMPEG, make_video, probe

HDR_4K = {"index": 0, "codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160,
          "pix_fmt": "yuv420p10le", "color_primaries": "bt2020", "color_transfer": "smpte2084",
          "color_space": "bt2020nc", "bit_rate": "20000000", "avg_frame_rate": "24000/1001"}
INFO_HDR_4K = {"streams": [HDR_4K, {"index": 1, "codec_type": "audio", "codec_name": "eac3", "channels": 6}],
               "format": {"duration": "60"}}


def vf(cmd):
    return cmd[cmd.index("-vf") + 1] if "-vf" in cmd else ""


# ---------------------------------------------------------------- calculs
def test_scaled_size_keeps_aspect():
    assert scaled_size({"width": 3840, "height": 2160}, 1080) == (1920, 1080)
    assert scaled_size({"width": 3840, "height": 2160}, 720) == (1280, 720)
    assert scaled_size({"width": 3840, "height": 1600}, 1080) == (1920, 800)      # Cinémascope
    assert scaled_size({"width": 1920, "height": 1080}, 1080) is None              # déjà en 1080p
    assert scaled_size({"width": 1920, "height": 1080}, 0) is None                 # « Conserver »
    # DVD anamorphique 16/9 : pixels non carrés → 1024x576 affichés, déjà sous 720p
    assert scaled_size({"width": 720, "height": 576, "sample_aspect_ratio": "64:45"}, 720) is None
    assert local_resolution_choices({"width": 3840, "height": 2160}) == [1080, 720]
    assert local_resolution_choices({"width": 1920, "height": 1080}) == [720]
    assert local_resolution_choices({"width": 1280, "height": 720}) == []


def test_local_cap_follows_codec_and_resolution():
    # H.265 → H.264 : le plafond monte à 1,5× (sinon qualité dégradée), Plex reste à 1×
    assert local_video_cap(INFO_HDR_4K, HDR_4K, "h264") == 30000
    assert video_bitrate_cap(INFO_HDR_4K, HDR_4K, "h264") == 20000
    # 4K → 1080p : 4× moins de pixels → plafond × 0,25^0,75
    assert local_video_cap(INFO_HDR_4K, HDR_4K, "h264", 1080) == int(30000 * 0.25 ** 0.75)
    assert local_video_cap(INFO_HDR_4K, HDR_4K, "h264", 720) < local_video_cap(INFO_HDR_4K, HDR_4K, "h264", 1080)
    # rester en H.265 : pas de réduction de résolution
    assert local_video_cap(INFO_HDR_4K, HDR_4K, "hevc", 720) == video_bitrate_cap(INFO_HDR_4K, HDR_4K, "hevc")


# ---------------------------------------------------------------- commandes
def test_local_hevc_hdr_to_h264_720p_command():
    j = EncodeJob("in.mkv", output_path="o.mkv", container="mkv", codec="h264", local=True, max_height=720)
    cmd = Encoder().build_command(j, INFO_HDR_4K)
    assert j.codec == "h264"
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    f = vf(cmd)
    assert "scale=1280:720" in f and "tonemap=tonemap=hable" in f
    assert f.index("scale=1280:720") < f.index("zscale")             # réduction avant le tone mapping
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"                # 8 bits
    assert cmd[cmd.index("-color_trc") + 1] == "bt709"
    assert cmd[cmd.index("-color_primaries") + 1] == "bt709"
    assert cmd[cmd.index("-colorspace") + 1] == "bt709"
    cap = local_video_cap(INFO_HDR_4K, HDR_4K, "h264", 720)
    assert cmd[cmd.index("-maxrate") + 1] == f"{cap}k"
    assert any("HDR → SDR" in p for p in j.plan) and any("1280x720" in p for p in j.plan)


def test_local_h264_keep_resolution_hardware():
    j = EncodeJob("in.mkv", output_path="o.mkv", container="mkv", codec="h264", local=True,
                  hardware="nvenc", hw_decode=True)
    cmd = Encoder().build_command(j, INFO_HDR_4K)
    assert cmd[cmd.index("-c:v") + 1] == "h264_nvenc"
    assert cmd[cmd.index("-pix_fmt") + 1] == "nv12"
    assert "scale=" not in vf(cmd).replace("zscale=", "") and "tonemap" in vf(cmd)


def test_local_stays_hevc_untouched():
    """Rester en H.265 : HDR, 10 bits et résolution conservés, même si une réduction traîne."""
    j = EncodeJob("in.mkv", output_path="o.mkv", container="mkv", codec="hevc", local=True, max_height=720)
    cmd = Encoder().build_command(j, INFO_HDR_4K)
    assert cmd[cmd.index("-c:v") + 1] == "libx265"
    assert vf(cmd) == "" and cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"
    assert cmd[cmd.index("-color_trc") + 1] == "smpte2084"


def test_plex_rules_unchanged():
    """Conversion Plex : une source H.265 / HDR reste en H.265, sans réduction ni tone mapping."""
    j = EncodeJob("in.mkv", output_path="o.mkv", container="mkv", codec="h264", max_height=720)
    cmd = Encoder().build_command(j, INFO_HDR_4K)
    assert j.codec == "hevc" and cmd[cmd.index("-c:v") + 1] == "libx265"
    assert vf(cmd) == "" and cmd[cmd.index("-pix_fmt") + 1] == "yuv420p10le"
    hdr_h264 = dict(HDR_4K, codec_name="h264")
    j2 = EncodeJob("in.mkv", output_path="o.mkv", container="mkv", codec="h264")
    Encoder().build_command(j2, {"streams": [hdr_h264]})
    assert j2.codec == "hevc"


def test_make_local_job_resolution_only_for_h264():
    assert make_local_job("/x/a.mkv", "h264", "copy", "keep", "/x/a.mkv", max_height=720).max_height == 720
    assert make_local_job("/x/a.mkv", "hevc", "copy", "keep", "/x/a.mkv", max_height=720).max_height == 0


# ---------------------------------------------------------------- encodages réels
def _encode(src, dest, codec, max_height=0):
    info = Encoder().probe(str(src))
    job = make_local_job(str(src), codec, "copy", "keep", str(dest), info=info, max_height=max_height)
    finalize_job_settings(job, dict(DEFAULT_SETTINGS, hardware_accel="none"), "none")
    Encoder().encode(job)
    assert job.status == "done", job.message
    assert Encoder.save_local(job), job.message
    return job


def _hevc_source(path, size, hdr, kbps=0):
    x265 = "log-level=error" + (f":bitrate={kbps}" if kbps else "")
    if hdr:   # VUI écrite dans le flux H.265 lui-même (indépendant de la version de FFmpeg)
        x265 += ":colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"
    extra = ["-preset", "ultrafast", "-x265-params", x265]
    if kbps:   # image bruitée : le débit demandé est réellement atteint
        extra += ["-vf", "noise=alls=30:allf=t"]
    if hdr:
        extra += ["-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc"]
    return make_video(path, vcodec="libx265", size=size, dur=2, audio=(("aac", 2, "fre"),),
                      pix_fmt="yuv420p10le" if hdr else "yuv420p", extra=extra)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe absent")
def test_real_hevc_hdr_10bit_to_h264_720p(tmp_path):
    src = _hevc_source(tmp_path / "Film HDR.mkv", "1600x900", hdr=True)
    v_src = [s for s in probe(src)["streams"] if s["codec_type"] == "video"][0]
    assert v_src["codec_name"] == "hevc" and v_src["pix_fmt"] == "yuv420p10le"
    assert is_hdr_stream(v_src), v_src                                # source bien vue comme HDR
    out = tmp_path / "out"
    out.mkdir()
    dest = out / "Film HDR.mkv"
    job = _encode(src, dest, "h264", 720)
    assert job.status == "saved" and src.exists()
    v = [s for s in probe(dest)["streams"] if s["codec_type"] == "video"][0]
    assert v["codec_name"] == "h264"
    assert (v["width"], v["height"]) == (1280, 720)
    assert v["pix_fmt"] == "yuv420p"
    assert any("HDR → SDR" in p for p in job.plan), job.plan
    assert v.get("color_transfer") == "bt709", v


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe absent")
def test_real_hevc_to_h264_same_file(tmp_path):
    src = _hevc_source(tmp_path / "Vacances.mkv", "640x360", hdr=False)
    job = _encode(src, src, "h264")
    assert job.status == "replaced"
    v = [s for s in probe(src)["streams"] if s["codec_type"] == "video"][0]
    assert v["codec_name"] == "h264" and (v["width"], v["height"]) == (640, 360)


# ---------------------------------------------------------------- assistant (Xvfb)
try:
    import tkinter  # noqa: F401
    _tk = True
except Exception:
    _tk = False


@pytest.mark.skipif(not HAS_FFMPEG or not _tk or not os.environ.get("DISPLAY"),
                    reason="pas d'affichage (lancer avec xvfb-run)")
def test_wizard_hevc_to_h264_resolution(tmp_path, monkeypatch):
    from app import local_convert
    from app.gui import App
    from tests.test_gui_workflow import pump

    src = _hevc_source(tmp_path / "Concert.mkv", "1600x900", hdr=True, kbps=4000)
    app = App()
    try:
        app.encoder.detect_hardware = lambda: "none"
        app.settings.update(hardware_accel="none", preferred_codec="hevc")
        monkeypatch.setattr(local_convert.filedialog, "askopenfilename", lambda **k: str(src))
        local_convert.ask_local_file(app)
        dlg = app._local_dialog
        assert pump(app, lambda: str(dlg.btn_next.cget("state")) == "normal", 30)
        # source H.265 : H.265 par défaut avec la question « optimiser ? », pas de choix de résolution
        assert dlg.codec == "hevc" and dlg.btn_next.cget("text") == "Optimiser →"
        assert dlg.resolution_buttons == {}
        # H.264 désormais possible, avec la résolution
        assert str(dlg.video_buttons["h264"].cget("state")) == "normal"
        dlg.video_buttons["h264"].invoke()
        assert dlg.codec == "h264" and dlg.btn_next.cget("text") == "Suivant →"
        assert sorted(dlg.resolution_buttons) == [0, 720]              # 1600x900 : 1080p non proposé
        assert "1280x720" in dlg.resolution_buttons[720].cget("text")
        assert "Taille estimée" in dlg.lbl_estimate.cget("text")
        cap_keep = local_video_cap(dlg.info, dlg.src_video, "h264", dlg.resolution)
        dlg.resolution_buttons[720].invoke()
        assert dlg.resolution == 720
        assert local_video_cap(dlg.info, dlg.src_video, "h264", dlg.resolution) < cap_keep
        # retour en H.265 puis H.264 : le choix de résolution est conservé
        dlg.video_buttons["hevc"].invoke()
        assert dlg.resolution_buttons == {}
        dlg.video_buttons["h264"].invoke()
        assert dlg.resolution == 720
        dlg.next()
        dlg.next()
        dest = tmp_path / "Concert 720p.mkv"
        dlg.dest_entry.delete(0, "end")
        dlg.dest_entry.insert(0, str(dest))
        dlg.next()
        job = app.queue.snapshot()[0]
        assert job.local and job.codec == "h264" and job.max_height == 720 and not job.optimize_hevc
        assert not app._needs_hevc_confirm(job)                         # pas de question « optimiser ? »
        assert pump(app, lambda: job.status in ("saved", "error", "discarded") and not app.queue_running, 180), \
            job.message
        assert job.status == "saved", job.message
        v = [s for s in probe(dest)["streams"] if s["codec_type"] == "video"][0]
        assert v["codec_name"] == "h264" and (v["width"], v["height"]) == (1280, 720)
        # un H.264 plus gros que l'original H.265 n'est pas écarté (demande explicite)
        job.output_size, job.original_size = 2000, 1000
        assert app._is_bigger(job) is False
    finally:
        app._close()
