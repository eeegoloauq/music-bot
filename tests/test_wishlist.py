"""Tests for explicit Soulseek miss 2x2 action grid and SQLite Wishlist."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from flows import downloads, library_actions, wishlist
import metadata
import providers
import store


def _setup_env(monkeypatch, tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    db = str(tmp_path / "state" / "musicbot.db")
    monkeypatch.setattr(config, "MUSIC_DIR", str(music))
    monkeypatch.setattr(config, "STATE_DB_PATH", db)
    monkeypatch.setattr(config, "ALLOWED_USERS", [1001])
    monkeypatch.setattr(config, "WISHLIST_RETRY_DAYS", 3)
    wishlist._pending_misses.clear()
    store.init_db()
    return music


@pytest.mark.asyncio
async def test_offer_miss_actions_renders_2x2_grid(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    status_msg = SimpleNamespace(chat_id=1001, message_id=55, edit_text=AsyncMock())

    offered = await wishlist.offer_miss_actions(
        status_msg,
        kind="track",
        release_id="12345",
        artist="Aphex Twin",
        title="Avril 14th",
        track={"id": "12345", "artist": "Aphex Twin", "title": "Avril 14th"},
        album_ctx={"id": "99", "artist": "Aphex Twin", "title": "Drukqs"},
    )
    assert offered is True
    status_msg.edit_text.assert_awaited_once()
    markup = status_msg.edit_text.call_args.kwargs["reply_markup"]
    # Exact 2x2 action grid
    assert len(markup.inline_keyboard) == 2
    assert len(markup.inline_keyboard[0]) == 2
    assert len(markup.inline_keyboard[1]) == 2
    labels = [[b.text for b in row] for row in markup.inline_keyboard]
    assert labels == [
        ["Search peers", "Manual import"],
        ["Retry in 3 days", "Cancel"],
    ]


@pytest.mark.asyncio
async def test_miss_callback_wish_import_cancel_and_peers(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)

    async def _make_miss(kind="track"):
        status_msg = SimpleNamespace(chat_id=1001, message_id=55, edit_text=AsyncMock())
        await wishlist.offer_miss_actions(
            status_msg,
            kind=kind,
            release_id="555",
            artist="Boards of Canada",
            title="Roygbiv",
            track={"id": "555", "artist": "Boards of Canada", "title": "Roygbiv"} if kind == "track" else None,
            album_ctx={"id": "77", "artist": "Boards of Canada", "title": "MHTRTC"} if kind == "track" else None,
        )
        markup = status_msg.edit_text.call_args.kwargs["reply_markup"]
        return markup.inline_keyboard[0][0].callback_data.split(":")[2]

    def _cb_update(data: str):
        query = SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=1001),
            message=SimpleNamespace(chat_id=1001, message_id=55),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        return SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=1001),
            effective_chat=SimpleNamespace(id=1001),
        ), query

    # 1. Retry in 3 days -> persists to SQLite wishlist
    cid1 = await _make_miss()
    upd1, q1 = _cb_update(f"miss:wish:{cid1}")
    await wishlist.handle_miss_callback(upd1, SimpleNamespace(bot=SimpleNamespace()))
    items = store.list_wishlist(chat_id=1001)
    assert len(items) == 1
    assert items[0]["release_id"] == "555"
    assert "Added to wishlist" in q1.edit_message_text.call_args.args[0]

    # 2. Manual import -> shows import guidance
    cid2 = await _make_miss()
    upd2, q2 = _cb_update(f"miss:import:{cid2}")
    await wishlist.handle_miss_callback(upd2, SimpleNamespace(bot=SimpleNamespace()))
    assert "Manual import" in q2.edit_message_text.call_args.args[0]

    # 3. Cancel -> cleanly cancels
    cid3 = await _make_miss()
    upd3, q3 = _cb_update(f"miss:cancel:{cid3}")
    await wishlist.handle_miss_callback(upd3, SimpleNamespace(bot=SimpleNamespace()))
    assert "Cancelled" in q3.edit_message_text.call_args.args[0]

    # 4. Search peers on track -> invokes explicit _offer_mp3_fallback (not automatic!)
    offer_mock = AsyncMock(return_value="prompt")
    monkeypatch.setattr(downloads, "_offer_mp3_fallback", offer_mock)
    cid4 = await _make_miss("track")
    upd4, q4 = _cb_update(f"miss:peers:{cid4}")
    await wishlist._search_track_peers(q4, wishlist._pending_misses.pop(cid4))
    offer_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_due_wishlist_outcomes(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    bot = SimpleNamespace(send_message=AsyncMock())

    # Add two due items (retry_days=0 -> due immediately)
    item_ok = store.add_wishlist_item(
        kind="album", release_id="1001", artist="Artist A", title="Found Album",
        chat_id=1001, retry_days=0,
    )
    item_miss = store.add_wishlist_item(
        kind="track", release_id="2002", artist="Artist B", title="Still Missing",
        chat_id=1001, retry_days=0,
    )

    # Case 1: Provider unavailable -> defers without touching retry_count
    monkeypatch.setattr(
        providers, "check",
        AsyncMock(return_value=providers.ProviderStatus("unavailable", "offline")),
    )
    res_deferred = await wishlist.process_due_wishlist(bot)
    assert res_deferred == {"checked": 0, "fulfilled": 0, "rescheduled": 0}
    assert store.get_wishlist_item(item_ok["id"])["retry_count"] == 0

    # Case 2: Provider ready -> album succeeds, track still misses (rescheduled)
    monkeypatch.setattr(
        providers, "check",
        AsyncMock(return_value=providers.ProviderStatus("ready", "ok")),
    )
    monkeypatch.setattr(
        metadata, "fetch_album",
        AsyncMock(return_value={"id": "1001", "artist": "Artist A", "title": "Found Album", "tracks": [{"id": "t1", "title": "T1"}]}),
    )
    monkeypatch.setattr(
        metadata, "fetch_single_track",
        AsyncMock(return_value=(
            {"id": "2002", "artist": "Artist B", "title": "Still Missing"},
            {"id": "99", "artist": "Artist B", "title": "Some LP"},
        )),
    )
    monkeypatch.setattr(metadata, "enrich_genres", AsyncMock())
    monkeypatch.setattr(
        providers, "download_album",
        AsyncMock(return_value={"downloaded": 1, "failed": [], "album_dir": "/tmp"}),
    )
    monkeypatch.setattr(
        providers, "download_single_track",
        AsyncMock(side_effect=RuntimeError("No FLAC found on Soulseek")),
    )
    monkeypatch.setattr(library_actions, "_trigger_scan", AsyncMock(return_value="Navidrome scan started"))

    res = await wishlist.process_due_wishlist(bot)
    assert res == {"checked": 2, "fulfilled": 1, "rescheduled": 1}
    assert store.get_wishlist_item(item_ok["id"])["status"] == "fulfilled"
    miss_after = store.get_wishlist_item(item_miss["id"])
    assert miss_after["status"] == "pending"
    assert miss_after["retry_count"] == 1
    assert "No FLAC found" in miss_after["last_error"]
    bot.send_message.assert_awaited_once()
