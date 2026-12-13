"""/start and /help shortcut buttons open inline modes the handler knows."""

import types
from unittest.mock import AsyncMock

import pytest
import config

from flows import common, handlers
import inline


def _buttons():
    return [btn for row in handlers._inline_shortcuts().inline_keyboard for btn in row]


def test_every_button_prefills_an_inline_query():
    for btn in _buttons():
        data = btn.to_dict()
        assert "switch_inline_query_current_chat" in data or "switch_inline_query" in data, btn.text


@pytest.mark.parametrize("query,handler", [
    ("", "_inline_now_playing_menu"),
    ("s radiohead", "_inline_lib_search"),
    ("del ", "_inline_delete"),
])
async def test_button_query_reaches_its_mode(monkeypatch, query, handler):
    called = AsyncMock()
    monkeypatch.setattr(inline, handler, called)
    monkeypatch.setattr(inline, "ALLOWED_USERS", [1])
    update = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=1),
                                   inline_query=types.SimpleNamespace(query=query))
    await inline.handle_inline_query(update, None)
    called.assert_awaited_once()


def test_inline_shortcuts_stay_compact():
    rows = handlers._inline_shortcuts().inline_keyboard
    assert len(rows) == 1
    assert len(_buttons()) == 3
    assert [(b.switch_inline_query_current_chat, b.switch_inline_query) for b in _buttons()] == [("", None), (None, ""), ("del ", None)]


async def test_empty_query_surfaces_now_playing_actions(monkeypatch):
    monkeypatch.setattr(inline, "ALLOWED_USERS", [1])
    monkeypatch.setattr(inline, "NAVI_PUBLIC_URL", "https://music.example.com")
    inline._file_id_cache.clear()
    inline._share_url_cache.clear()
    inline._file_id_cache["song-1"] = "cached-file-id-1"
    monkeypatch.setattr(inline, "_get_now_playing_cached", AsyncMock(return_value=[{
        "songId": "song-1",
        "title": "Everything In Its Right Place",
        "artist": "Radiohead",
        "album": "Kid A",
        "duration": 251,
        "path": "",
    }]))
    monkeypatch.setattr(inline, "_get_share_url", AsyncMock(return_value="https://music.example.com/share/1"))
    monkeypatch.setattr(inline.metadata, "fetch_lyrics", AsyncMock(return_value={
        "plainLyrics": "Yesterday I woke up sucking a lemon",
    }))

    iq = types.SimpleNamespace(query="", answer=AsyncMock())
    update = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=1), inline_query=iq)
    await inline.handle_inline_query(update, None)

    results = iq.answer.call_args.args[0]
    assert len(results) == 3
    assert results[0].audio_file_id == "cached-file-id-1"
    assert results[1].title == "Navidrome link"
    assert "https://music.example.com/share/1" in results[1].input_message_content.message_text
    assert results[2].title == "Lyrics"
    assert "sucking a lemon" in results[2].input_message_content.message_text
    assert "button" not in iq.answer.call_args.kwargs


async def test_empty_query_shows_hint_when_nothing_playing(monkeypatch):
    monkeypatch.setattr(inline, "ALLOWED_USERS", [1])
    monkeypatch.setattr(inline, "_get_now_playing_cached", AsyncMock(return_value=[]))
    iq = types.SimpleNamespace(query="", answer=AsyncMock())
    update = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=1), inline_query=iq)
    await inline.handle_inline_query(update, None)
    assert iq.answer.call_args.args[0] == []
    assert iq.answer.call_args.kwargs["button"] is not None


async def test_removed_lib_and_audio_prefixes_route_to_deezer_search(monkeypatch):
    called = AsyncMock()
    monkeypatch.setattr(inline, "_inline_search", called)
    monkeypatch.setattr(inline, "ALLOWED_USERS", [1])
    for q in ("lib radiohead", "audio radiohead"):
        called.reset_mock()
        update = types.SimpleNamespace(effective_user=types.SimpleNamespace(id=1),
                                       inline_query=types.SimpleNamespace(query=q))
        await inline.handle_inline_query(update, None)
        called.assert_awaited_once_with(update, q)


async def test_precache_now_playing_once_caches_active_track_and_skips_repeat(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [100])
    monkeypatch.setattr(config, "NAVI_LOGIN", "u")
    monkeypatch.setattr(config, "NAVI_PASS", "p")
    monkeypatch.setattr(config, "INLINE_CACHE_CHAT_ID", -100123456)
    inline._file_id_cache.clear()
    inline._upload_failed.clear()
    inline._upload_events.clear()
    monkeypatch.setattr(inline, "_precache_seen_song_id", None)
    monkeypatch.setattr(inline, "_precache_seen_ticks", 0)

    entry = {"songId": "s42", "title": "Song", "artist": "Artist", "album": "Album"}
    monkeypatch.setattr(inline.navidrome, "get_now_playing", AsyncMock(return_value=[entry]))

    async def fake_ensure(_bot, uid, ent):
        assert uid == -100123456
        inline._file_id_cache[ent["songId"]] = "fid-42"
        return "fid-42"

    ensure = AsyncMock(side_effect=fake_ensure)
    monkeypatch.setattr(inline, "_ensure_cached", ensure)

    # First tick: debounced (protects against rapid track skipping)
    assert await inline.precache_now_playing_once(object()) is False
    ensure.assert_not_awaited()

    # Second consecutive tick on same track: caches audio
    assert await inline.precache_now_playing_once(object()) is True
    assert inline._file_id_cache["s42"] == "fid-42"
    ensure.assert_awaited_once()

    # Third tick: already cached -> no-op
    assert await inline.precache_now_playing_once(object()) is False
    ensure.assert_awaited_once()


async def test_precache_now_playing_once_disabled_without_cache_chat(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [100])
    monkeypatch.setattr(config, "NAVI_LOGIN", "u")
    monkeypatch.setattr(config, "NAVI_PASS", "p")
    monkeypatch.setattr(config, "INLINE_CACHE_CHAT_ID", None)
    get_np = AsyncMock()
    monkeypatch.setattr(inline.navidrome, "get_now_playing", get_np)
    assert await inline.precache_now_playing_once(object()) is False
    get_np.assert_not_awaited()


async def test_ensure_cached_uses_cache_chat_without_touching_dm(monkeypatch):
    monkeypatch.setattr(config, "INLINE_CACHE_CHAT_ID", -100999)
    inline._file_id_cache.clear()
    inline._upload_failed.clear()
    inline._upload_events.clear()
    monkeypatch.setattr(inline.navidrome, "stream_song", AsyncMock(return_value=(b"mp3data", "song.mp3")))

    sent_msg = types.SimpleNamespace(
        audio=types.SimpleNamespace(file_id="fid-cache-1"),
        delete=AsyncMock(),
    )
    fake_bot = types.SimpleNamespace(send_audio=AsyncMock(return_value=sent_msg))
    entry = {"songId": "s99", "title": "Song", "artist": "Artist"}

    fid = await inline._ensure_cached(fake_bot, 100, entry)
    assert fid == "fid-cache-1"
    assert fake_bot.send_audio.call_args.kwargs["chat_id"] == -100999
    sent_msg.delete.assert_not_awaited()


async def test_ensure_cached_dm_fallback_retries_delete_and_preserves_file_id(monkeypatch):
    from telegram.error import TelegramError

    monkeypatch.setattr(config, "INLINE_CACHE_CHAT_ID", None)
    monkeypatch.setattr(inline, "_DELETE_RETRY_DELAYS", (0, 0))
    inline._file_id_cache.clear()
    inline._upload_failed.clear()
    inline._upload_events.clear()
    monkeypatch.setattr(inline.navidrome, "stream_song", AsyncMock(return_value=(b"mp3data", "song.mp3")))

    delete_mock = AsyncMock(side_effect=[TelegramError("timeout"), None])
    sent_msg = types.SimpleNamespace(
        audio=types.SimpleNamespace(file_id="fid-dm-1"),
        delete=delete_mock,
    )
    fake_bot = types.SimpleNamespace(send_audio=AsyncMock(return_value=sent_msg))
    entry = {"songId": "s100", "title": "Song", "artist": "Artist"}

    fid = await inline._ensure_cached(fake_bot, 100, entry)
    assert fid == "fid-dm-1"
    assert fake_bot.send_audio.call_args.kwargs["chat_id"] == 100
    assert delete_mock.await_count == 2
    assert "s100" not in inline._upload_failed


@pytest.mark.parametrize("pinned_by,pins", [(None, 1), (42, 0), (7, 1)])
async def test_start_pins_the_shortcuts_only_once(monkeypatch, pinned_by, pins):
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    msg = types.SimpleNamespace(chat_id=1, pin=AsyncMock())
    pinned = (types.SimpleNamespace(from_user=types.SimpleNamespace(id=pinned_by))
              if pinned_by else None)
    fake_bot = types.SimpleNamespace(
        id=42, get_me=AsyncMock(return_value=types.SimpleNamespace(username="b")),
        get_chat=AsyncMock(return_value=types.SimpleNamespace(pinned_message=pinned)))
    update = types.SimpleNamespace(
        effective_user=types.SimpleNamespace(id=1),
        message=types.SimpleNamespace(reply_text=AsyncMock(return_value=msg)))
    await handlers.cmd_start(update, types.SimpleNamespace(bot=fake_bot, args=[]))
    assert msg.pin.await_count == pins
