"""Tests for Release Friday radar (src/radar.py and src/flows/radar.py)."""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from flows import radar as radar_flow
from metadata import deezer
import providers
import radar
import store


def _make_fake_flac(path, *, artist="", album="", comment=""):
    """Create a minimal valid FLAC file with Vorbis comments for scanning tests."""
    import struct
    from mutagen.flac import FLAC

    # Minimal valid 0-sample FLAC stream: fLaC + STREAMINFO (last block, 34 bytes).
    streaminfo = bytearray(34)
    struct.pack_into(">HH", streaminfo, 0, 4096, 4096)  # min/max block size
    # sample rate 44100 (20 bits), 2 channels (3 bits: 1), 16 bps (5 bits: 15), 0 samples
    val = (44100 << 44) | (1 << 41) | (15 << 36)
    streaminfo[10:18] = val.to_bytes(8, "big")
    header = b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(streaminfo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header)
    audio = FLAC(str(path))
    if artist:
        audio["albumartist"] = [artist]
    if album:
        audio["album"] = [album]
    if comment:
        audio["comment"] = [comment]
    audio.save()


def _setup_env(monkeypatch, tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    db = str(tmp_path / "state" / "musicbot.db")
    monkeypatch.setattr(config, "MUSIC_DIR", str(music))
    monkeypatch.setattr(config, "STATE_DB_PATH", db)
    monkeypatch.setattr(config, "ALLOWED_USERS", [1001])
    store.init_db()
    return music


@pytest.mark.asyncio
async def test_radar_binding_via_deezer_comment_and_search(monkeypatch, tmp_path):
    music = _setup_env(monkeypatch, tmp_path)

    # Artist 1 has a Deezer album URL in comment -> verified via get_album.
    _make_fake_flac(
        music / "Daft Punk" / "Discovery" / "01 One More Time.flac",
        artist="Daft Punk",
        album="Discovery",
        comment="https://www.deezer.com/album/302127 · Downloaded with music-bot",
    )
    # Artist 2 has no comment -> verified via search_artists exact match.
    _make_fake_flac(
        music / "Burial" / "Untrue" / "01 Archangel.flac",
        artist="Burial",
        album="Untrue",
    )
    # Various Artists should be skipped.
    _make_fake_flac(
        music / "Various Artists" / "Comp" / "01 Track.flac",
        artist="Various Artists",
        album="Comp",
    )
    # Hidden directory should be ignored.
    _make_fake_flac(
        music / ".slskd-downloads" / "Temp" / "01 Temp.flac",
        artist="Hidden Artist",
        album="Temp",
    )

    get_album_mock = AsyncMock(return_value={
        "id": 302127,
        "artist": {"id": 27, "name": "Daft Punk"},
    })
    search_artists_mock = AsyncMock(return_value=[
        {"id": 9999, "name": "Burial Ground"},
        {"id": 12345, "name": "Burial"},
    ])
    get_artist_albums_mock = AsyncMock(side_effect=lambda aid, limit=50: {
        "27": [
            # Already in library by ID -> excluded
            {"id": 302127, "title": "Discovery", "record_type": "album", "release_date": "2026-12-09"},
            # New album -> included
            {"id": 500001, "title": "New LP", "record_type": "album", "release_date": "2026-12-08"},
            # New single -> included
            {"id": 500002, "title": "Lead Single", "record_type": "single", "release_date": "2026-12-10"},
            # Too old -> excluded
            {"id": 500003, "title": "Old LP", "record_type": "album", "release_date": "2020-01-01"},
        ],
        "12345": [
            # Already in library by (artist, title) -> excluded
            {"id": 600001, "title": "Untrue", "record_type": "album", "release_date": "2026-12-09"},
            # New EP -> included
            {"id": 600002, "title": "Antidawn EP", "record_type": "ep", "release_date": "2026-12-09"},
        ],
    }[aid])

    monkeypatch.setattr(deezer, "get_album", get_album_mock)
    monkeypatch.setattr(deezer, "search_artists", search_artists_mock)
    monkeypatch.setattr(deezer, "get_artist_albums", get_artist_albums_mock)

    res = await radar.check_new_releases(today=date(2026, 12, 10), lookback_days=14)
    assert res.artists_discovered == 2
    assert res.newly_bound == 2
    assert res.artists_checked == 2
    assert len(res.new_releases) == 3

    # Verify one-time binding: running again does NOT re-query get_album or search_artists.
    get_album_mock.reset_mock()
    search_artists_mock.reset_mock()
    res2 = await radar.check_new_releases(today=date(2026, 12, 10), lookback_days=14)
    assert res2.newly_bound == 0
    assert res2.new_releases == []
    get_album_mock.assert_not_called()
    search_artists_mock.assert_not_called()


def test_digest_pagination_and_singles_collapse(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    releases = [
        {"album_id": str(i), "artist_name": f"Artist {i}", "title": f"Album {i}",
         "record_type": "album", "release_date": f"2026-12-0{min(i, 9)}"}
        for i in range(1, 8)  # 7 albums -> 2 pages (5 + 2)
    ] + [
        {"album_id": "101", "artist_name": "Solo", "title": "Single A",
         "record_type": "single", "release_date": "2026-12-10"},
        {"album_id": "102", "artist_name": "Solo", "title": "Single B",
         "record_type": "single", "release_date": "2026-12-09"},
    ]

    text_p0, kb_p0 = radar_flow.render_digest(releases, show_singles=False, page=0)
    assert "Albums &amp; EPs" in text_p0
    assert "7 album/EPs · 2 singles" in text_p0
    assert "Album 1" in text_p0
    assert "Album 5" in text_p0
    assert "Album 6" not in text_p0
    assert "Single A" not in text_p0
    callbacks = [btn.callback_data for row in kb_p0.inline_keyboard for btn in row]
    assert "radar:page:s:0" in callbacks  # Singles collapsed button
    assert "radar:page:a:1" in callbacks  # Next page
    assert "radar:dl:1" in callbacks

    # Page 2 of albums
    text_p1, kb_p1 = radar_flow.render_digest(releases, show_singles=False, page=1)
    assert "Album 6" in text_p1
    assert "Album 7" in text_p1
    callbacks_p1 = [btn.callback_data for row in kb_p1.inline_keyboard for btn in row]
    assert "radar:page:a:0" in callbacks_p1  # Prev page

    # Singles view
    text_s, kb_s = radar_flow.render_digest(releases, show_singles=True, page=0)
    assert "Singles" in text_s
    assert "Single A" in text_s
    assert "Single B" in text_s
    callbacks_s = [btn.callback_data for row in kb_s.inline_keyboard for btn in row]
    assert "radar:page:a:0" in callbacks_s  # Back to Albums & EPs


def test_seconds_until_next_friday():
    # Thursday 2026-12-10 09:00 UTC -> Friday 2026-12-11 09:00 UTC = 24h
    thu = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)
    assert radar.seconds_until_next_friday(thu, hour_utc=9) == 86400.0

    # Friday 09:00 UTC exact -> next Friday (7 days)
    fri = datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc)
    assert radar.seconds_until_next_friday(fri, hour_utc=9) == 7 * 86400.0

    # Friday 08:00 UTC -> 1 hour
    fri_early = datetime(2026, 12, 11, 8, 0, 0, tzinfo=timezone.utc)
    assert radar.seconds_until_next_friday(fri_early, hour_utc=9) == 3600.0


@pytest.mark.asyncio
async def test_deliver_weekly_digest_marks_delivered_and_respects_mute(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    store.upsert_radar_artist("Artist A", deezer_artist_id="10", verified=True)
    store.upsert_radar_release(
        album_id="777", deezer_artist_id="10", artist_name="Artist A",
        title="Friday LP", record_type="album",
        release_date=datetime.now(timezone.utc).date().isoformat(),
    )
    monkeypatch.setattr(radar, "check_new_releases", AsyncMock(return_value=radar.RadarCheckResult()))

    bot = SimpleNamespace(send_message=AsyncMock())
    count = await radar_flow.deliver_weekly_digest(bot, 1001)
    assert count == 1
    bot.send_message.assert_awaited_once()

    # Second run delivers 0 because album 777 is already marked delivered.
    bot.send_message.reset_mock()
    count2 = await radar_flow.deliver_weekly_digest(bot, 1001)
    assert count2 == 0
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_radar_download_callback_when_provider_not_ready(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        providers, "check",
        AsyncMock(return_value=providers.ProviderStatus("disabled", "No download provider is configured.")),
    )

    bot = SimpleNamespace(send_message=AsyncMock())
    query = SimpleNamespace(
        data="radar:dl:500001",
        from_user=SimpleNamespace(id=1001),
        message=SimpleNamespace(chat_id=1001),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=1001),
        effective_chat=SimpleNamespace(id=1001),
    )
    context = SimpleNamespace(bot=bot)

    await radar_flow.handle_radar_callback(update, context)
    bot.send_message.assert_awaited_once()
    sent_text = bot.send_message.call_args.args[1] if len(bot.send_message.call_args.args) > 1 else bot.send_message.call_args.kwargs.get("text", "")
    assert "No download provider is configured" in sent_text
