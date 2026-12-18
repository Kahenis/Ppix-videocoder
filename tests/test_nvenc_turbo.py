"""Mode rapide NVIDIA (conversions locales / ISO uniquement) :
image gardée sur la carte de bout en bout + 2 encodeurs NVENC sur un même fichier H.265 4K.

Pas de carte NVIDIA ici : on vérifie les commandes FFmpeg et l'enchaînement des essais.
"""
import os

from app.encoder import EncodeJob, Encoder, gpu_frames_possible, split_encode_wanted

V_4K_HEVC10 = {"index": 0, "codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160,
               "pix_fmt": "yuv420p10le", "color_primaries": "bt2020", "color_transfer": "smpte2084",
               "color_space": "bt2020nc", "bit_rate": "40000000", "avg_frame_rate": "24000/1001"}
V_4K_HEVC8 = dict(V_4K_HEVC10, pix_fmt="yuv420p", color_primaries="bt709", color_transfer="bt709",
                  color_space="bt709")
V_1080_H264 = {"index": 0, "codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
               "pix_fmt": "yuv420p", "bit_rate": "12000000", "avg_frame_rate": "25/1"}
V_DVD = {"index": 0, "codec_type": "video", "codec_name": "mpeg2video", "width": 720, "height": 576,
         "pix_fmt": "yuv420p", "field_order": "tt", "sample_aspect_ratio": "64:45", "avg_frame_rate": "25/1"}
AUDIO = {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2}


def _cmd(v, codec="hevc", local=True, turbo=True, **kw):
    job = EncodeJob("in.mkv", output_path="o.mkv", container="mkv", codec=codec, local=local,
                    hardware="nvenc", hw_decode=True, nvenc_turbo=turbo, **kw)
    return Encoder().build_command(job, {"streams": [v, AUDIO], "format": {"duration": "60"}}), job


def _vf(cmd):
    return cmd[cmd.index("-vf") + 1] if "-vf" in cmd else ""


def test_4k_hevc_to_hevc_full_turbo():
    """Le cas de Jeff : 4K H.265 → H.265 en local."""
    cmd, job = _cmd(V_4K_HEVC10)
    i = cmd.index("-i")
    assert cmd[cmd.index("-hwaccel") + 1] == "cuda" and cmd.index("-hwaccel") < i
    assert cmd[cmd.index("-hwaccel_output_format") + 1] == "cuda"
    assert "-pix_fmt" not in cmd                       # NVENC reçoit directement le p010 de la carte
    assert cmd[cmd.index("-c:v") + 1] == "hevc_nvenc"
    assert cmd[cmd.index("-split_encode_mode") + 1] == "2"
    assert cmd[cmd.index("-preset") + 1] == "p5" and "-cq" in cmd          # qualité inchangée
    assert cmd[cmd.index("-profile:v") + 1] == "main10"
    assert job.gpu_frames_used and job.split_used
    assert any("2 encodeurs NVENC" in p for p in job.plan)
    assert any("gardée sur la carte" in p for p in job.plan)


def test_plex_and_cpu_unchanged():
    """Conversion Plex, ou essai sans mode rapide : commande d'avant."""
    for local, turbo in ((False, True), (True, False)):
        cmd, job = _cmd(V_4K_HEVC10, local=local, turbo=turbo)
        assert "-hwaccel_output_format" not in cmd and "-split_encode_mode" not in cmd
        assert cmd[cmd.index("-pix_fmt") + 1] == "p010le"
        assert not job.gpu_frames_used and not job.split_used
    job = EncodeJob("in.mkv", output_path="o.mkv", local=True, hardware="none", nvenc_turbo=True, codec="hevc")
    cmd = Encoder().build_command(job, {"streams": [V_4K_HEVC10, AUDIO]})
    assert "-hwaccel" not in cmd and "-split_encode_mode" not in cmd


def test_h264_10bit_stays_on_cpu_path():
    """H.265 10 bits → H.264 : le 10 → 8 bits reste sur le processeur (dégradés adoucis), pas de
    découpage (option propre au H.265)."""
    cmd, job = _cmd(V_4K_HEVC10, codec="h264")
    assert "-hwaccel_output_format" not in cmd and "-split_encode_mode" not in cmd
    assert cmd[cmd.index("-pix_fmt") + 1] == "nv12" and "tonemap" in _vf(cmd)
    cmd, job = _cmd(V_4K_HEVC8, codec="h264", max_height=1080)
    assert cmd[cmd.index("-hwaccel_output_format") + 1] == "cuda"            # 8 bits : sur la carte
    assert "scale_cuda=1920:1080:interp_algo=lanczos,setsar=1" in _vf(cmd)
    assert "-split_encode_mode" not in cmd and "-pix_fmt" not in cmd


def test_dvd_deinterlace_on_gpu_no_split():
    cmd, job = _cmd(V_DVD, codec="h264")
    assert _vf(cmd).startswith("bwdif_cuda=mode=send_frame:deint=interlaced")
    assert "-split_encode_mode" not in cmd and job.gpu_frames_used and not job.split_used


def test_split_threshold_and_formats():
    j = EncodeJob("a", local=True, codec="hevc", nvenc_turbo=True, hardware="nvenc")
    assert split_encode_wanted(j, {"width": 3840, "height": 1600})            # 4K Cinémascope
    assert split_encode_wanted(j, {"width": 2560, "height": 1440})
    assert not split_encode_wanted(j, V_1080_H264)
    j.codec = "h264"
    assert not split_encode_wanted(j, V_4K_HEVC8)
    j.codec = "hevc"
    assert gpu_frames_possible(j, V_1080_H264, "cuda")
    assert not gpu_frames_possible(j, V_1080_H264, "")                        # pas de décodage carte
    assert not gpu_frames_possible(j, dict(V_1080_H264, pix_fmt="yuv422p"), "cuda")


def test_fallback_without_turbo(tmp_path, monkeypatch):
    """Pilote qui refuse le mode rapide : nouvel essai NVIDIA classique, puis la suite habituelle."""
    src = tmp_path / "Film 4K.mkv"
    src.write_bytes(b"\0" * 10000)
    enc = Encoder()
    info = {"streams": [V_4K_HEVC10, AUDIO], "format": {"duration": "60"}}
    monkeypatch.setattr(enc, "probe", lambda p: info)
    monkeypatch.setattr(enc, "_check_space", lambda job: True)
    cmds = []

    def run(job, cmd, duration, cb):
        cmds.append(cmd)
        if "-split_encode_mode" in cmd:
            job.message = "split encoding not supported"
            return False
        return False if len(cmds) < 2 else True
    monkeypatch.setattr(enc, "_run_ffmpeg", run)
    monkeypatch.setattr(enc, "_validate_output", lambda *a: "stop")   # on s'arrête après l'encodage
    job = EncodeJob(str(src), output_path=str(tmp_path / "out.mkv"), container="mkv", codec="hevc",
                    local=True, hardware="nvenc", hw_decode=True)
    enc._encode_inner(job, None)
    assert len(cmds) == 2
    assert "-split_encode_mode" in cmds[0] and "-hwaccel_output_format" in cmds[0]
    assert "-split_encode_mode" not in cmds[1] and "-hwaccel_output_format" not in cmds[1]
    assert cmds[1][cmds[1].index("-c:v") + 1] == "hevc_nvenc" and "-hwaccel" in cmds[1]  # toujours NVIDIA
    assert not job.split_used and not job.gpu_frames_used


def test_no_useless_retry_when_turbo_does_nothing(tmp_path, monkeypatch):
    """Source sans décodage carte possible (Xvid) en 1080p : le mode rapide ne change rien,
    pas de second essai identique."""
    src = tmp_path / "Vieux.avi"
    src.write_bytes(b"\0" * 10000)
    enc = Encoder()
    v = dict(V_1080_H264, codec_name="mpeg4")
    monkeypatch.setattr(enc, "probe", lambda p: {"streams": [v, AUDIO], "format": {"duration": "60"}})
    monkeypatch.setattr(enc, "_check_space", lambda job: True)
    cmds = []
    monkeypatch.setattr(enc, "_run_ffmpeg", lambda job, cmd, d, cb: cmds.append(cmd) or False)
    job = EncodeJob(str(src), output_path=str(tmp_path / "out.mkv"), container="mkv", codec="hevc",
                    local=True, hardware="nvenc", hw_decode=True, hw_fallback=True)
    enc._encode_inner(job, None)
    hw = [c[c.index("-c:v") + 1] for c in cmds]
    assert hw == ["hevc_nvenc", "libx265"], hw                 # NVIDIA puis processeur, sans doublon
    assert os.path.exists(src)
