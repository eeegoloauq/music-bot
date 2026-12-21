"""Tests for Deezer playlist URL parsing, diff preview, and Navidrome playlist creation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import catalog_backup
import config
from flows import backup, common, downloads
from metadata import deezer
import navidrome


def test_parse_deezer_playlist_id():
    assert backup.parse_deezer_playlist_id("https://www.deezer.com/playlist/123456789") == "123456789"
    assert backup.parse_deezer_playlist_id("https://deezer.com/en/playlist/98765?utm_source=x") == "98765"
    assert backup.parse_deezer_playlist_id("https://www.deezer.com/ru/playlist/555") == "555"
    assert backup.parse_deezer_playlist_id("https://www.deezer.com/album/12345") is None
    assert backup.parse_deezer_playlist_id("https://open.spotify.com/playlist/abc") is None


@pytest.mark.asyncio
async def test_deezer_get_playlist_paginates(monkeypatch):
    calls = []

    async def fake_get(path, params=None, timeout=8.0):
        calls.append((path, params))
        if path == "/playlist/42":
            return {
                "id": 42,
                "title": "Night Drive",
                "nb_tracks": 2,
                "tracks": {
                    "data": [
                        {"id": 1, "title": "Track One", "artist": {"name": "A"}, "album": {"title": "Alb"}, "isrc": "us123"},
                    ],
                    "next": "https://api.deezer.com/playlist/42/tracks?index=1",
                },
            }
        return {
            "data": [
                {"id": 1, "title": "Track One", "artist": {"name": "A"}, "album": {"title": "Alb"}},
                {"id": 2, "title": "Track Two", "artist": {"name": "B"}, "album": {"title": "Alb2"}},
            ],
        }

    monkeypatch.setattr(deezer, "_get", fake_get)
    pl = await deezer.get_playlist("42")
    assert pl["id"] == "42"
    assert pl["title"] == "Night Drive"
    assert [t["id"] for t in pl["tracks"]] == ["1", "2"]
    assert pl["tracks"][0]["isrc"] == "US123"
    assert calls[1][0] == "/playlist/42/tracks"


@pytest.mark.asyncio
async def test_handle_playlist_url_shows_diff_and_buttons(monkeypatch):
    backup._pending_imports.clear()
    monkeypatch.setattr(config, "NAVI_LOGIN", "user")
    monkeypatch.setattr(config, "NAVI_PASS", "pass")

    async def fake_pl(pid):
        assert pid == "42"
        return {
            "id": "42",
            "title": "Chill Mix",
            "tracks": [
                {"id": "10", "artist": "Art1", "title": "Have It", "album": "A1", "isrc": ""},
                {"id": "20", "artist": "Art2", "title": "Need It", "album": "A2", "isrc": ""},
            ],
        }

    monkeypatch.setattr(deezer, "get_playlist", fake_pl)
    monkeypatch.setattr(
        catalog_backup,
        "diff_against_library",
        lambda items: catalog_backup.ImportDiff(total=2, present=[items[0]], missing=[items[1]]),
    )

    edited = []

    class FakeStatus:
        async def edit_text(self, text, **kwargs):
            edited.append((text, kwargs.get("reply_markup")))
            return self

    class FakeMsg:
        async def reply_text(self, *_a, **_kw):
            return FakeStatus()

    update = SimpleNamespace(
        message=FakeMsg(),
        effective_chat=SimpleNamespace(id=1),
        effective_user=SimpleNamespace(id=1),
    )
    matched = await backup.handle_playlist_url(update, "https://www.deezer.com/playlist/42")
    assert matched is True
    assert edited
    text, markup = edited[-1]
    assert "Chill Mix" in text
    assert "<b>1</b> in library · <b>1</b> missing" in text
    labels = [btn.text for row in markup.inline_keyboard for btn in row]
    assert "Download & create playlist (1)" in labels
    assert "Create from existing (1)" in labels
    assert "Cancel" in labels


@pytest.mark.asyncio
async def test_run_playlist_import_and_create_downloads_then_saves(monkeypatch):
    monkeypatch.setattr(config, "NAVI_LOGIN", "user")
    monkeypatch.setattr(config, "NAVI_PASS", "pass")

    downloaded = []
    created = []
    scanned = []

    async def fake_run_track(_io, track_id, force=False):
        assert force is False
        downloaded.append(track_id)

    async def fake_scan():
        scanned.append("start")

    async def fake_wait():
        scanned.append("wait")
        return True, {}

    async def fake_search(query, album_count=0, song_count=5):
        if "Have It" in query:
            return {"song": [{"id": "s1", "artist": "Art1", "title": "Have It"}]}
        if "Need It" in query:
            return {"song": [{"id": "s2", "artist": "Art2", "title": "Need It"}]}
        return {"song": []}

    async def fake_create(name, song_ids):
        created.append((name, list(song_ids)))

    monkeypatch.setattr(downloads, "_run_track", fake_run_track)
    monkeypatch.setattr(navidrome, "start_scan", fake_scan)
    monkeypatch.setattr(navidrome, "wait_for_scan", fake_wait)
    monkeypatch.setattr(navidrome, "search", fake_search)
    monkeypatch.setattr(navidrome, "create_or_replace_playlist", fake_create)

    items = [
        catalog_backup.ImportItem(kind="track", artist="Art1", title="Have It", deezer_track_id="10"),
        catalog_backup.ImportItem(kind="track", artist="Art2", title="Need It", deezer_track_id="20"),
    ]
    missing = [items[1]]

    final_texts = []

    class FakeStatus:
        async def edit_text(self, text, **kwargs):
            final_texts.append(text)
            return self

    await backup._run_playlist_import_and_create(
        common.ChatIO(SimpleNamespace(), 1), FakeStatus(), "Chill Mix", items, missing,
    )
    assert downloaded == ["20"]
    assert scanned == ["start", "wait"]
    assert created == [("Chill Mix", ["s1", "s2"])]
    assert "<b>2</b>/2 tracks matched" in final_texts[-1]


def test_music_link_regex_matches_supported_hosts_only():
    from flows import handlers

    assert handlers._MUSIC_LINK_RE.search("https://open.spotify.com/track/abc")
    assert handlers._MUSIC_LINK_RE.search("https://www.deezer.com/playlist/42")
    assert handlers._MUSIC_LINK_RE.search("https://music.apple.com/us/album/foo/123")
    assert handlers._MUSIC_LINK_RE.search("https://youtu.be/dQw4w9WgXcQ")
    assert handlers._MUSIC_LINK_RE.search("https://listen.tidal.com/album/123")
    assert handlers._MUSIC_LINK_RE.search("https://www.shazam.com/song/123")

    for dead in (
        "https://odesli.co/abc",
        "https://song.link/s/abc",
        "https://album.link/i/123",
        "https://spotify.link/xyz",
        "https://soundcloud.com/a/b",
        "https://music.amazon.com/albums/B001",
    ):
        assert handlers._MUSIC_LINK_RE.search(dead) is None, dead


@pytest.mark.asyncio
async def test_run_import_queue_uses_run_album_and_run_track(monkeypatch):
    import providers

    called = []
    monkeypatch.setattr(downloads, "_prepare_download", AsyncMock(return_value=True))
    monkeypatch.setattr(
        downloads, "_run_album",
        lambda io, rid, force=False: called.append(("album", isinstance(io, common.ChatIO), rid, force)),
    )
    monkeypatch.setattr(
        downloads, "_run_track",
        lambda io, rid, force=False: called.append(("track", isinstance(io, common.ChatIO), rid, force)),
    )
    monkeypatch.setattr(common, "_spawn_run", lambda coro, _io, _what: coro)

    items = [
        catalog_backup.ImportItem(kind="album", artist="A", title="Alb", deezer_album_id="100"),
        catalog_backup.ImportItem(kind="track", artist="B", title="Trk"),
    ]
    monkeypatch.setattr(
        backup, "_resolve_item_to_deezer",
        AsyncMock(side_effect=[("album", "100"), ("track", "200")]),
    )
    status = SimpleNamespace(edit_text=AsyncMock(return_value=None))
    await backup._run_import_queue(common.ChatIO(SimpleNamespace(), 1), status, "list.json", items)
    assert called == [("album", True, "100", False), ("track", True, "200", False)]


def test_parse_spotify_playlist_embed_json():
    import json
    from metadata import resolver

    assert resolver.parse_spotify_playlist_id("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=x") == "37i9dQZF1DXcBWIGoYBM5M"
    assert resolver.parse_spotify_playlist_id("https://open.spotify.com/intl-ru/playlist/abc123") == "abc123"
    assert resolver.parse_spotify_playlist_id("https://open.spotify.com/album/abc123") is None

    payload = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "name": "Late Night",
                            "trackList": [
                                {"title": "Intro\xa0Song", "subtitle": "Artist\xa0One, Guest"},
                                {"title": "Second", "subtitle": "Artist Two"},
                            ],
                        }
                    }
                }
            }
        }
    }
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
    pl = resolver._parse_spotify_embed_playlist(html, "abc123")
    assert pl["title"] == "Late Night"
    assert pl["truncated"] is False
    assert [(t["artist"], t["title"]) for t in pl["tracks"]] == [
        ("Artist One", "Intro Song"),
        ("Artist Two", "Second"),
    ]
    assert resolver._parse_spotify_embed_playlist("<html>no data</html>", "abc123") is None


@pytest.mark.asyncio
async def test_handle_spotify_playlist_url_shows_truncation_note(monkeypatch):
    from metadata import resolver

    backup._pending_imports.clear()
    monkeypatch.setattr(config, "NAVI_LOGIN", "user")
    monkeypatch.setattr(config, "NAVI_PASS", "pass")

    async def fake_sp(_url):
        return {
            "id": "sp1",
            "title": "Big Mix",
            "truncated": True,
            "tracks": [{"id": "", "artist": "Art", "title": "Song", "album": "", "isrc": ""}],
        }

    monkeypatch.setattr(resolver, "fetch_spotify_playlist", fake_sp)
    monkeypatch.setattr(
        catalog_backup,
        "diff_against_library",
        lambda items: catalog_backup.ImportDiff(total=1, present=[], missing=list(items)),
    )

    edited = []

    class FakeStatus:
        async def edit_text(self, text, **kwargs):
            edited.append(text)
            return self

    class FakeMsg:
        async def reply_text(self, *_a, **_kw):
            return FakeStatus()

    update = SimpleNamespace(
        message=FakeMsg(),
        effective_chat=SimpleNamespace(id=1),
        effective_user=SimpleNamespace(id=1),
    )
    matched = await backup.handle_playlist_url(update, "https://open.spotify.com/playlist/sp1")
    assert matched is True
    assert "Big Mix" in edited[-1]
    assert "up to 100 tracks" in edited[-1]


