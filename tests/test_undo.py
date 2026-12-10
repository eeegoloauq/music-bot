"""Tests for undo snapshots and one-tap rollback after retag/maintain."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, TIT2, TPE1, TCON

import config
from flows import library_actions, retag, state
import undo


def _minimal_flac_bytes() -> bytes:
    # fLaC magic + last-metadata STREAMINFO (34 bytes: 44100 Hz, 2ch, 16-bit, 1 sample)
    return (
        b"fLaC"
        b"\x80\x00\x00\x22"
        b"\x10\x00\x10\x00"
        b"\x00\x00\x00\x00\x00\x00"
        b"\x0a\xc4\x42\xf0\x00\x00\x00\x01"
        + bytes(16)
    )


def _make_flac(path, title="Old Title", artist="Old Artist", genres=("Rock",)):
    path.write_bytes(_minimal_flac_bytes())
    audio = FLAC(str(path))
    audio["title"] = [title]
    audio["artist"] = [artist]
    audio["genre"] = list(genres)
    pic = Picture()
    pic.type = 3
    pic.mime = "image/jpeg"
    pic.data = b"\xff\xd8\xff\xe0fakejpeg"
    audio.add_picture(pic)
    audio.save()


def _make_mp3(path, title="Old MP3", artist="MP3 Artist"):
    # Minimal valid MPEG1 Layer3 frame so ID3 attaches cleanly
    path.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 413)
    id3 = ID3()
    id3.add(TIT2(encoding=3, text=[title]))
    id3.add(TPE1(encoding=3, text=[artist]))
    id3.add(TCON(encoding=3, text=["Indie"]))
    id3.save(str(path), v2_version=3)


def test_flac_tags_and_folder_rename_roundtrip(tmp_path, monkeypatch):
    music_dir = tmp_path / "music"
    undo_dir = tmp_path / "undo"
    monkeypatch.setattr(config, "MUSIC_DIR", str(music_dir))
    monkeypatch.setattr(config, "UNDO_DIR", str(undo_dir))

    orig_album = music_dir / "old artist" / "old album"
    orig_album.mkdir(parents=True)
    track = orig_album / "01 Song.flac"
    _make_flac(track, title="Original Title", artist="old artist", genres=("Ambient",))

    plan = SimpleNamespace(folder=str(orig_album), needs_apply=True)
    snap = undo.capture_plans([plan], kind="retag", owner=1, chat=1)

    # Simulate retag: rename folder and overwrite tags
    new_album = music_dir / "Old Artist" / "Old Album"
    new_album.parent.mkdir(parents=True, exist_ok=True)
    os.rename(orig_album, new_album)
    os.rmdir(orig_album.parent)
    plan.applied_folder = str(new_album)

    moved_track = new_album / "01 Song.flac"
    audio = FLAC(str(moved_track))
    audio["title"] = ["Canonical Title"]
    audio["artist"] = ["Old Artist"]
    audio["genre"] = ["Electronic"]
    audio.save()

    snap_id = undo.save_snapshot(snap, [plan])
    assert snap_id is not None

    # Restore via undo
    res = undo.restore_snapshot(snap_id)
    assert res["files_restored"] == 1
    assert res["folders_restored"] == 1
    assert res["failed"] == []

    # Original folder and tags restored; embedded cover art preserved
    assert orig_album.is_dir()
    assert not new_album.exists()
    restored = FLAC(str(orig_album / "01 Song.flac"))
    assert restored["title"] == ["Original Title"]
    assert restored["artist"] == ["old artist"]
    assert restored["genre"] == ["Ambient"]
    assert len(restored.pictures) == 1
    assert restored.pictures[0].data == b"\xff\xd8\xff\xe0fakejpeg"


def test_mp3_tags_restore_roundtrip(tmp_path, monkeypatch):
    music_dir = tmp_path / "music"
    undo_dir = tmp_path / "undo"
    monkeypatch.setattr(config, "MUSIC_DIR", str(music_dir))
    monkeypatch.setattr(config, "UNDO_DIR", str(undo_dir))

    album = music_dir / "Artist" / "Album"
    album.mkdir(parents=True)
    track = album / "01 Track.mp3"
    _make_mp3(track, title="Before", artist="Artist Before")

    plan = SimpleNamespace(folder=str(album), needs_apply=True)
    snap = undo.capture_plans([plan], kind="maintain", owner=1, chat=1)

    id3 = ID3(str(track))
    id3.delall("TIT2")
    id3.add(TIT2(encoding=3, text=["After"]))
    id3.save(str(track), v2_version=3)

    snap_id = undo.save_snapshot(snap, [plan])
    res = undo.restore_snapshot(snap_id)
    assert res["files_restored"] == 1
    assert res["failed"] == []

    restored = ID3(str(track))
    assert restored["TIT2"].text == ["Before"]
    assert restored["TPE1"].text == ["Artist Before"]
    assert restored["TCON"].text == ["Indie"]


def test_snapshot_pruning_respects_max(tmp_path, monkeypatch):
    undo_dir = tmp_path / "undo"
    monkeypatch.setattr(config, "UNDO_DIR", str(undo_dir))
    monkeypatch.setattr(undo, "MAX_SNAPSHOTS", 3)

    for i in range(5):
        undo._write_snapshot({
            "id": f"{i:012x}",
            "kind": "retag",
            "owner": 1,
            "chat": 1,
            "undone": False,
            "albums": [],
        })
    remaining = [f for f in os.listdir(undo_dir) if f.endswith(".json")]
    assert len(remaining) == 3


async def test_undo_callback_enforces_ownership_and_restores(tmp_path, monkeypatch):
    music_dir = tmp_path / "music"
    undo_dir = tmp_path / "undo"
    monkeypatch.setattr(config, "MUSIC_DIR", str(music_dir))
    monkeypatch.setattr(config, "UNDO_DIR", str(undo_dir))
    monkeypatch.setattr(config, "ALLOWED_USERS", [1, 2])
    monkeypatch.setattr(state, "_retag_in_progress", False)
    scan_mock = AsyncMock(return_value="Library scan requested.")
    monkeypatch.setattr(library_actions, "_trigger_scan", scan_mock)

    album = music_dir / "Artist" / "Album"
    album.mkdir(parents=True)
    track = album / "01 Song.flac"
    _make_flac(track, title="Initial")

    plan = SimpleNamespace(folder=str(album), needs_apply=True)
    snap = undo.capture_plans([plan], kind="retag", owner=1, chat=10)
    audio = FLAC(str(track))
    audio["title"] = ["Changed"]
    audio.save()
    snap_id = undo.save_snapshot(snap, [plan])

    # Other user rejected
    wrong_q = SimpleNamespace(data=f"undo:{snap_id}", answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
    await retag._handle_undo_callback(
        SimpleNamespace(
            callback_query=wrong_q,
            effective_user=SimpleNamespace(id=2),
            effective_chat=SimpleNamespace(id=10),
        ),
        None,
    )
    assert "another user" in wrong_q.answer.call_args.args[0]
    assert FLAC(str(track))["title"] == ["Changed"]

    # Owner succeeds
    msg = SimpleNamespace(edit_text=AsyncMock())
    owner_q = SimpleNamespace(data=f"undo:{snap_id}", answer=AsyncMock(), message=msg)
    await retag._handle_undo_callback(
        SimpleNamespace(
            callback_query=owner_q,
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=10),
        ),
        None,
    )
    assert FLAC(str(track))["title"] == ["Initial"]
    assert "Undo complete" in msg.edit_text.call_args.args[0]
    scan_mock.assert_awaited_once_with(slskd_mode="scheduled")

    # Second tap reports already undone
    owner_q2 = SimpleNamespace(data=f"undo:{snap_id}", answer=AsyncMock(), message=msg)
    await retag._handle_undo_callback(
        SimpleNamespace(
            callback_query=owner_q2,
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=10),
        ),
        None,
    )
    assert "Already undone" in owner_q2.answer.call_args.args[0]
