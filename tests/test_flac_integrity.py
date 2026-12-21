"""Tests for FLAC integrity verification (flac -t) before filing Soulseek downloads."""

import shutil
import subprocess
import types
import wave

import pytest

from library.flac_info import verify_flac_integrity
from soulseek import downloader
from soulseek.downloader import PeerTransferError


def _make_valid_flac(tmp_path):
    wav_path = tmp_path / "tone.wav"
    flac_path = tmp_path / "tone.flac"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(b"\x00\x00" * 4410)
    subprocess.run(
        ["flac", "--silent", "-f", "-o", str(flac_path), str(wav_path)],
        check=True,
    )
    return flac_path


@pytest.mark.skipif(shutil.which("flac") is None, reason="flac CLI not installed")
def test_verify_flac_integrity_accepts_valid_and_rejects_corrupt(tmp_path):
    valid = _make_valid_flac(tmp_path)
    ok, err = verify_flac_integrity(str(valid))
    assert ok is True
    assert err == ""

    corrupt = tmp_path / "corrupt.flac"
    data = bytearray(valid.read_bytes())
    corrupt.write_bytes(bytes(data[: max(len(data) // 2, 16)]))
    ok_bad, err_bad = verify_flac_integrity(str(corrupt))
    assert ok_bad is False
    assert err_bad


def test_verify_flac_integrity_skips_when_binary_missing(monkeypatch, tmp_path):
    fake_file = tmp_path / "a.flac"
    fake_file.write_bytes(b"fLaC")

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("flac")

    monkeypatch.setattr(subprocess, "run", missing)
    ok, err = verify_flac_integrity(str(fake_file))
    assert ok is True
    assert err == ""


@pytest.mark.asyncio
async def test_download_chosen_rejects_corrupt_flac_for_peer_fallback(monkeypatch, tmp_path):
    src = tmp_path / "bad.flac"
    src.write_bytes(b"not a valid flac")
    cancelled, removed = [], []

    async def fake_enqueue(_chosen):
        pass

    async def fake_await(_u, _f, on_progress=None, on_state=None):
        return "Completed, Succeeded"

    async def fake_cancel(username, filename, remove=False):
        cancelled.append((username, filename, remove))

    monkeypatch.setattr(downloader, "_ensure_enqueued", fake_enqueue)
    monkeypatch.setattr(downloader, "_await_one_file", fake_await)
    monkeypatch.setattr(downloader.slskd, "cancel_download", fake_cancel)
    monkeypatch.setattr(downloader.slskd, "find_local_file", lambda *_a: str(src))
    monkeypatch.setattr(downloader, "_remove_staging_traces",
                        lambda u, f: removed.append((u, f)))
    monkeypatch.setattr(downloader, "verify_flac_integrity", lambda _p: (False, "ERROR, MD5 mismatch"))

    chosen = types.SimpleNamespace(
        username="peer1", filename="d\\01.flac", basename="01.flac", extension="flac",
    )
    with pytest.raises(PeerTransferError, match="corrupt FLAC"):
        await downloader._download_chosen(
            chosen, {"title": "Song", "artist": "Art"}, {}, str(tmp_path / "out"), None, None,
        )
    assert cancelled == [("peer1", "d\\01.flac", True)]
    assert removed == [("peer1", "d\\01.flac")]
