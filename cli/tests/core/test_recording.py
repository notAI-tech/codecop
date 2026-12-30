import base64
import shutil
import struct
import subprocess

import pytest

from codecop_core.recording import convert

# Two 64x64 red and blue frames encoded with Playwright's bundled VP8 encoder.
WEBM = base64.b64decode(
    "GkXfo59ChoEBQveBAULygQRC84EIQoKEd2VibUKHgQJChYECGFOAZwH/////////EU2bdKtNu4tTq4QVSalmU6yBoU27i1OrhBZU"
    "rmtTrIHLTbuMU6uEElTDZ1OsggEc7AEAAAAAAABoAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAVSalmpSrXsYMPQkBNgIxM"
    "YXZmNjEuMS4xMDBXQYxMYXZmNjEuMS4xMDAWVK5rzK4BAAAAAAAAQ9eBAXPFiE4l0ofnDvzVnIEAIrWcg3VuZIiBAIaFVl9WUDiD"
    "gQEj44OEHc1lAOCUsIFAuoFAmoECVbCIVbeBAlW4gQISVMNn1nNzn2PAgGfImUWjh0VOQ09ERVJEh4xMYXZmNjEuMS4xMDBzc7Fj"
    "wItjxYhOJdKH5w781WfIoEWjh0VOQ09ERVJEh5NMYXZjNjEuMy4xMDAgbGlidnB4H0O2df7ngQCjxIEAAIDQAwCdASpAAEAAAEcI"
    "hYWIhYSIAgICdaoD+AP6AgcaRkYBcMdIS8QA/v1u8//jmTcwxP+Obf/xYTwOKMj/8VEAo7OBAfQAcQIABRCsABgMUUqS25RwACre"
    "PVHIAP7yZq//W/kv7fyX9wH8y31MD8PD8PgKoAA="
)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="conversion needs FFmpeg")
def test_browser_clip_becomes_a_looping_gif(tmp_path):
    source, destination = tmp_path / "screen recording.webm", tmp_path / "demo.gif"
    source.write_bytes(WEBM)
    convert(source, destination)
    gif = destination.read_bytes()
    assert gif.startswith(b"GIF89a") and gif.endswith(b";")
    assert struct.unpack_from("<HH", gif, 6) == (64, 64)
    assert b"NETSCAPE2.0" in gif and gif.count(b"\x21\xf9\x04") > 1
    assert source.read_bytes() == WEBM


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="conversion needs FFmpeg")
def test_long_interaction_is_rejected_instead_of_truncated(tmp_path):
    short, long, destination = tmp_path / "short.webm", tmp_path / "long.webm", tmp_path / "demo.gif"
    short.write_bytes(WEBM)
    subprocess.run(["ffmpeg", "-v", "error", "-stream_loop", "17", "-i", short, "-c", "copy", long],
                   check=True, timeout=10)
    with pytest.raises(ValueError):
        convert(long, destination)
    assert not destination.exists()


def test_missing_encoder_and_invalid_recordings_leave_no_gif(tmp_path, monkeypatch):
    source, destination = tmp_path / "clip.webm", tmp_path / "demo.gif"
    source.write_text("#EXTM3U\nhttps://example.invalid/media\n")
    with pytest.raises(ValueError):
        convert(source, destination)
    source.write_bytes(WEBM)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ValueError):
        convert(source, destination)
    assert not destination.exists()
