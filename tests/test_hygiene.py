"""Tests for semi-automatic library hygiene audit and fixes (src/hygiene.py, src/flows/hygiene.py)."""

import os
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mutagen.flac import FLAC
import pytest

import config
from flows import hygiene as hygiene_flow, library_actions
import hygiene
import store
import undo


def _make_flac(path, *, albumartist="", album="", comment="", cover: bytes | None = None):
    from mutagen.flac import Picture

    streaminfo = bytearray(34)
    struct.pack_into(">HH", streaminfo, 0, 4096, 4096)
    val = (44100 << 44) | (1 << 41) | (15 << 36)
    streaminfo[10:18] = val.to_bytes(8, "big")
    header = b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(streaminfo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header)

    audio = FLAC(str(path))
    if albumartist:
        audio["albumartist"] = [albumartist]
    if album:
        audio["album"] = [album]
    if comment:
        audio["comment"] = [comment]
    if cover:
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/jpeg", cover
        audio.add_picture(pic)
    audio.save()


def _setup_env(monkeypatch, tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    db = str(tmp_path / "state" / "musicbot.db")
    undo_dir = str(tmp_path / "undo")
    monkeypatch.setattr(config, "MUSIC_DIR", str(music))
    monkeypatch.setattr(config, "STATE_DB_PATH", db)
    monkeypatch.setattr(config, "UNDO_DIR", undo_dir)
    monkeypatch.setattr(config, "ALLOWED_USERS", [1001])
    hygiene_flow._sessions.clear()
    store.init_db()
    return music


def test_clean_albumartist_separator_rules():
    assert hygiene.clean_albumartist_separator("AC/DC") is None
    assert hygiene.clean_albumartist_separator("Tyler, The Creator") is None
    assert hygiene.clean_albumartist_separator("Artist A; Artist B") is None
    assert hygiene.clean_albumartist_separator("Artist A feat. Guest") == "Artist A"
    assert hygiene.clean_albumartist_separator("Artist A ft. Guest") == "Artist A"
    assert hygiene.clean_albumartist_separator("Artist A / Artist B") == "Artist A; Artist B"
    assert hygiene.clean_albumartist_separator("Artist A;Artist B") == "Artist A; Artist B"


def test_scan_detects_all_four_issue_types_read_only(monkeypatch, tmp_path):
    music = _setup_env(monkeypatch, tmp_path)

    # 1. Artist case split: "Daft Punk" (2 albums) vs "daft punk" (1 album)
    _make_flac(music / "Daft Punk" / "Homework" / "01.flac", albumartist="Daft Punk", album="Homework", cover=b"\xff\xd8\xff")
    _make_flac(music / "Daft Punk" / "Discovery" / "01.flac", albumartist="Daft Punk", album="Discovery", cover=b"\xff\xd8\xff")
    _make_flac(music / "daft punk" / "Alive" / "01.flac", albumartist="daft punk", album="Alive", cover=b"\xff\xd8\xff")

    # 2. Broken albumartist separator + 3. Missing artwork
    _make_flac(music / "Solo" / "Collab EP" / "01.flac", albumartist="Solo feat. Friend", album="Collab EP")

    # 4. Empty / orphan folder (contains only a stray txt file, no audio)
    orphan = music / "Old Artist" / "Leftover"
    orphan.mkdir(parents=True)
    (orphan / "notes.txt").write_text("leftover")

    # Hidden dir should be ignored
    (music / ".slskd-downloads" / "empty").mkdir(parents=True)

    issues = hygiene.scan_library_hygiene()
    kinds = {i.kind for i in issues}
    assert kinds == {"artist_split", "albumartist_sep", "missing_art", "orphan_dir"}

    split = next(i for i in issues if i.kind == "artist_split")
    assert split.target_value == "Daft Punk"
    assert len(split.folders) == 1

    sep = next(i for i in issues if i.kind == "albumartist_sep")
    assert sep.target_value == "Solo"

    # Scan is strictly read-only: orphan folder and tags are untouched.
    assert orphan.is_dir()
    assert FLAC(str(music / "daft punk" / "Alive" / "01.flac"))["albumartist"] == ["daft punk"]


@pytest.mark.asyncio
async def test_apply_fixes_with_undo_and_orphan_guard(monkeypatch, tmp_path):
    music = _setup_env(monkeypatch, tmp_path)

    # Artist split + undo verification
    _make_flac(music / "Daft Punk" / "Discovery" / "01.flac", albumartist="Daft Punk", album="Discovery", cover=b"\xff\xd8\xff")
    lower_track = music / "daft punk" / "Alive" / "01.flac"
    _make_flac(lower_track, albumartist="daft punk", album="Alive", cover=b"\xff\xd8\xff")

    issues = hygiene.scan_library_hygiene()
    split = next(i for i in issues if i.kind == "artist_split")
    res = await hygiene.apply_fix(split, owner=1001, chat=1001)
    assert res.ok is True
    assert res.files_changed == 1
    assert res.snapshot_id is not None
    assert FLAC(str(lower_track))["albumartist"] == ["Daft Punk"]

    # Undo restores original albumartist tag cleanly.
    restored = undo.restore_snapshot(res.snapshot_id)
    assert restored["files_restored"] == 1
    assert FLAC(str(lower_track))["albumartist"] == ["daft punk"]

    # Missing artwork fix writes both embedded art and cover.jpg
    no_art_track = music / "Burial" / "Untrue" / "01.flac"
    _make_flac(no_art_track, albumartist="Burial", album="Untrue")
    monkeypatch.setattr(hygiene, "_fetch_cover_bytes", AsyncMock(return_value=b"\xff\xd8\xffFAKEJPEG"))
    art_issue = next(i for i in hygiene.scan_library_hygiene() if i.kind == "missing_art")
    art_res = await hygiene.apply_fix(art_issue, owner=1001, chat=1001)
    assert art_res.ok is True
    assert (music / "Burial" / "Untrue" / "cover.jpg").read_bytes() == b"\xff\xd8\xffFAKEJPEG"
    assert len(FLAC(str(no_art_track)).pictures) == 1

    # Orphan removal refuses if an audio file appeared after the scan!
    orphan = music / "Empty Dir"
    orphan.mkdir()
    orphan_issue = next(i for i in hygiene.scan_library_hygiene() if i.kind == "orphan_dir")
    _make_flac(orphan / "sudden.flac", albumartist="X", album="Y")
    refused = await hygiene.apply_fix(orphan_issue, owner=1001, chat=1001)
    assert refused.ok is False
    assert orphan.is_dir()

    # Clean empty orphan is removed cleanly.
    orphan2 = music / "Truly Empty"
    orphan2.mkdir()
    orphan_issue2 = next(i for i in hygiene.scan_library_hygiene() if i.kind == "orphan_dir")
    removed = await hygiene.apply_fix(orphan_issue2, owner=1001, chat=1001)
    assert removed.ok is True
    assert removed.folders_removed == 1
    assert not orphan2.exists()


@pytest.mark.asyncio
async def test_hygiene_refuses_hardlinked_file(monkeypatch, tmp_path):
    music = _setup_env(monkeypatch, tmp_path)
    track = music / "Solo" / "EP" / "01.flac"
    _make_flac(track, albumartist="Solo feat. Guest", album="EP", cover=b"\xff\xd8\xff")
    hardlink = tmp_path / "other-link.flac"
    os.link(track, hardlink)

    sep_issue = next(i for i in hygiene.scan_library_hygiene() if i.kind == "albumartist_sep")
    res = await hygiene.apply_fix(sep_issue, owner=1001, chat=1001)
    assert res.ok is False
    assert len(res.failed) == 1
    assert FLAC(str(track))["albumartist"] == ["Solo feat. Guest"]


@pytest.mark.asyncio
async def test_hygiene_flow_ignore_whitelist_and_fix_callback(monkeypatch, tmp_path):
    music = _setup_env(monkeypatch, tmp_path)
    orphan = music / "Ghost Folder"
    orphan.mkdir()

    bot = SimpleNamespace(send_message=AsyncMock())
    count = await hygiene_flow.run_weekly_audit_notification(bot, 1001)
    assert count == 1
    bot.send_message.assert_awaited_once()
    markup = bot.send_message.call_args.kwargs["reply_markup"]
    # Per-item Fix and Ignore buttons present
    callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
    ign_cb = next(c for c in callbacks if c.startswith("hyg:ign:"))

    # Tap Ignore -> adds to SQLite whitelist so subsequent scans skip it
    query = SimpleNamespace(
        data=ign_cb,
        from_user=SimpleNamespace(id=1001),
        message=SimpleNamespace(chat_id=1001),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    upd = SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=1001),
        effective_chat=SimpleNamespace(id=1001),
    )
    await hygiene_flow.handle_hygiene_callback(upd, SimpleNamespace(bot=bot))
    assert hygiene.scan_library_hygiene() == []
    assert len(store.list_hygiene_ignores()) == 1

    # Weekly notification sends nothing when all issues are ignored
    bot.send_message.reset_mock()
    assert await hygiene_flow.run_weekly_audit_notification(bot, 1001) == 0
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_orphan_dir_skips_playlists_and_top_level_user_files(monkeypatch, tmp_path):
    music = _setup_env(monkeypatch, tmp_path)

    # Top-level non-music folders with user files must never be flagged.
    playlists = music / "_Playlists"
    playlists.mkdir()
    (playlists / "chill.m3u").write_text("#EXTM3U\n")

    shots = music / "screenshots"
    shots.mkdir()
    (shots / "IMG_4336.PNG").write_bytes(b"\x89PNG")

    # Nested folder with a playlist or unknown user file must also be skipped.
    nested_pl = music / "Some Artist" / "PlaylistDir"
    nested_pl.mkdir(parents=True)
    (nested_pl / "mix.m3u").write_text("#EXTM3U\n")

    nested_zip = music / "Some Artist" / "Archive"
    nested_zip.mkdir(parents=True)
    (nested_zip / "backup.zip").write_bytes(b"PK")

    # Truly empty top-level folder IS safe to flag.
    empty_top = music / "2hollis"
    empty_top.mkdir()

    issues = hygiene.scan_library_hygiene()
    orphan_keys = {i.key for i in issues if i.kind == "orphan_dir"}
    assert orphan_keys == {"orphan_dir:2hollis"}

    # Defense in depth: if a user file appears before Fix runs, deletion is refused.
    (empty_top / "keep.png").write_bytes(b"\x89PNG")
    issue = next(i for i in issues if i.key == "orphan_dir:2hollis")
    res = await hygiene.apply_fix(issue, owner=1001, chat=1001)
    assert res.ok is False
    assert empty_top.is_dir()
