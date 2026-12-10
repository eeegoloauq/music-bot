"""Tests for catalog backup export (JSON + MD) and universal import/restore."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mutagen.flac import FLAC

import catalog_backup
import config
from flows import backup as backup_flow
import navidrome
import providers


def _minimal_flac_bytes() -> bytes:
    return (
        b"fLaC"
        b"\x80\x00\x00\x22"
        b"\x10\x00\x10\x00"
        b"\x00\x00\x00\x00\x00\x00"
        b"\x0a\xc4\x42\xf0\x00\x00\x00\x01"
        + bytes(16)
    )


def _write_flac(path, *, artist, album, title, tracknumber="1", isrc="", comment="", releasedate="2000-10-02"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_minimal_flac_bytes())
    audio = FLAC(str(path))
    audio["artist"] = [artist]
    audio["albumartist"] = [artist]
    audio["album"] = [album]
    audio["title"] = [title]
    audio["tracknumber"] = [tracknumber]
    if isrc:
        audio["isrc"] = [isrc]
    if comment:
        audio["comment"] = [comment]
    if releasedate:
        audio["releasedate"] = [releasedate]
    audio.save()


async def test_build_backup_includes_library_playlists_and_starred(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MUSIC_DIR", str(tmp_path))
    monkeypatch.setattr(config, "NAVI_LOGIN", "u")
    monkeypatch.setattr(config, "NAVI_PASS", "p")

    _write_flac(
        tmp_path / "Radiohead" / "Kid A" / "01 Everything.flac",
        artist="Radiohead",
        album="Kid A",
        title="Everything In Its Right Place",
        isrc="GBAYE0000101",
        comment="https://www.deezer.com/album/302127",
    )

    monkeypatch.setattr(navidrome, "get_playlists", AsyncMock(return_value=[{"id": "pl1", "name": "Late Night"}]))
    monkeypatch.setattr(navidrome, "get_playlist", AsyncMock(return_value={
        "name": "Late Night",
        "entry": [{"artist": "Radiohead", "album": "Kid A", "title": "Everything In Its Right Place"}],
    }))
    monkeypatch.setattr(navidrome, "get_starred", AsyncMock(return_value={
        "artists": [{"name": "Radiohead"}],
        "albums": [{"artist": "Radiohead", "name": "Kid A"}],
        "songs": [{"artist": "Radiohead", "album": "Kid A", "title": "Everything In Its Right Place"}],
    }))

    data = await catalog_backup.build_backup()
    assert data["schema_version"] == 1
    assert data["stats"] == {"artists": 1, "albums": 1, "tracks": 1, "playlists": 1}
    assert data["albums"][0]["deezer_album_id"] == "302127"
    assert data["playlists"][0]["name"] == "Late Night"
    assert data["starred"]["artists"] == ["Radiohead"]

    md = catalog_backup.render_markdown(data)
    assert "# Music Library Catalog" in md
    assert "### Radiohead" in md
    assert "**Kid A** (2000)" in md
    assert "## Playlists" in md
    assert "## Starred" in md

    # Roundtrip JSON parse
    parsed = catalog_backup.parse_import("library.json", catalog_backup.render_json(data))
    assert len(parsed) == 1
    assert parsed[0].deezer_album_id == "302127"


def test_parse_csv_and_m3u_and_dedup_against_library(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MUSIC_DIR", str(tmp_path))
    _write_flac(
        tmp_path / "Radiohead" / "Kid A" / "01 Everything.flac",
        artist="Radiohead",
        album="Kid A",
        title="Everything In Its Right Place",
        isrc="GBAYE0000101",
    )

    csv_bytes = (
        "\ufeffTrack Name,Artist Name(s),Album Name,ISRC\n"
        "Everything In Its Right Place,Radiohead,Kid A,GBAYE0000101\n"
        "Idioteque,Radiohead;Thom Yorke,Kid A,GBAYE0000108\n"
        "Idioteque,Radiohead,Kid A,GBAYE0000108\n"
    ).encode("utf-8")
    csv_items = catalog_backup.parse_import("exportify.csv", csv_bytes)
    assert len(csv_items) == 2  # internal duplicate removed by ISRC

    diff = catalog_backup.diff_against_library(csv_items)
    assert diff.total == 2
    assert len(diff.present) == 1
    assert len(diff.missing) == 1
    assert diff.missing[0].title == "Idioteque"

    m3u_bytes = (
        "#EXTM3U\n"
        "#EXTINF:251,Radiohead - Everything In Its Right Place\n"
        "/music/Radiohead/Kid A/01 Everything.flac\n"
        "#EXTINF:309,Boards of Canada - Roygbiv\n"
        "/music/BoC/06 Roygbiv.flac\n"
    ).encode("utf-8")
    m3u_items = catalog_backup.parse_import("favorites.m3u8", m3u_bytes)
    m3u_diff = catalog_backup.diff_against_library(m3u_items)
    assert len(m3u_diff.present) == 1
    assert len(m3u_diff.missing) == 1
    assert m3u_diff.missing[0].artist == "Boards of Canada"
    assert m3u_diff.missing[0].title == "Roygbiv"


async def test_send_backup_delivers_json_and_md_documents(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MUSIC_DIR", str(tmp_path))
    monkeypatch.setattr(config, "NAVI_LOGIN", "")
    monkeypatch.setattr(config, "NAVI_PASS", "")

    fake_bot = SimpleNamespace(send_media_group=AsyncMock())
    await backup_flow.send_backup(fake_bot, 123)
    fake_bot.send_media_group.assert_awaited_once()
    media = fake_bot.send_media_group.call_args.kwargs["media"]
    assert len(media) == 2
    assert [m.media.filename for m in media] == ["library.json", "library.md"]
    assert "Library backup" in media[1].caption


async def test_handle_import_document_preview_and_cancel(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MUSIC_DIR", str(tmp_path))
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    backup_flow._pending_imports.clear()

    payload = json.dumps({
        "schema_version": 1,
        "albums": [
            {"artist": "Aphex Twin", "album": "Selected Ambient Works 85-92", "deezer_album_id": "999"},
        ],
    }).encode("utf-8")

    fake_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(payload)))
    status_msg = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
    msg = SimpleNamespace(
        document=SimpleNamespace(file_name="library.json", file_size=len(payload), get_file=AsyncMock(return_value=fake_file)),
        reply_text=AsyncMock(return_value=status_msg),
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=1),
        message=msg,
    )
    await backup_flow.handle_import_document(update, None)

    preview_text = status_msg.edit_text.call_args.args[0]
    assert "<b>1</b> missing" in preview_text
    assert "Selected Ambient Works 85-92" in preview_text
    buttons = status_msg.edit_text.call_args.kwargs["reply_markup"].inline_keyboard[0]
    cancel_cb = buttons[1].callback_data
    assert cancel_cb.startswith("backup:cancel:")

    # Cancel clears pending import
    cancel_msg = SimpleNamespace(edit_text=AsyncMock())
    q = SimpleNamespace(data=cancel_cb, answer=AsyncMock(), message=cancel_msg)
    await backup_flow.handle_backup_callback(
        SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=1), callback_query=q),
        None,
    )
    assert "cancelled" in cancel_msg.edit_text.call_args.args[0].lower()
    assert not backup_flow._pending_imports
