"""Tests for /stats Telegram flow (flows/stats.py)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import analytics
import config
from flows import library_actions, stats as stats_flow
import navidrome
import rewind_cards


async def test_cmd_stats_degrades_cleanly_without_navidrome_db(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    monkeypatch.setattr(config, "NAVIDROME_DB_PATH", "")
    monkeypatch.setattr(
        library_actions,
        "_collect_stats",
        lambda: {"artists": 10, "albums": 25, "tracks": 250, "bytes": 5 * (1024 ** 3)},
    )

    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        message=msg,
        callback_query=None,
    )
    await stats_flow.cmd_stats(update, None)

    text = msg.reply_text.call_args.args[0]
    assert "10 artists" in text
    assert "25 albums" in text
    assert "NAVIDROME_DB_PATH" in text


async def test_stats_callbacks_render_cards_and_create_playlist(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    monkeypatch.setattr(config, "NAVI_LOGIN", "u")
    monkeypatch.setattr(config, "NAVI_PASS", "p")
    monkeypatch.setattr(analytics, "is_configured", lambda: True)

    sample = analytics.ListeningReport(
        period_key="year:2026",
        period_label="Rewind '26",
        short_year="2026",
        total_plays=12,
        total_duration_secs=3600,
        playlist_song_ids=["s1", "s2", "s3"],
    )
    monkeypatch.setattr(analytics, "build_report", lambda period: sample)
    monkeypatch.setattr(
        rewind_cards,
        "render_rewind_cards",
        AsyncMock(return_value=[("c1.png", b"PNG1"), ("c2.png", b"PNG2")]),
    )

    status_msg = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    fake_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=status_msg),
        send_media_group=AsyncMock(),
    )
    q_cards = SimpleNamespace(
        data="stats:cards:year:2026",
        answer=AsyncMock(),
        message=SimpleNamespace(chat_id=99, reply_text=AsyncMock()),
    )
    await stats_flow.handle_stats_callback(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=99),
            callback_query=q_cards,
        ),
        SimpleNamespace(bot=fake_bot),
    )
    fake_bot.send_media_group.assert_awaited_once()
    assert len(fake_bot.send_media_group.call_args.kwargs["media"]) == 2

    # Create Rewind 2026 playlist callback
    create_pl = AsyncMock(return_value={
        "id": "p1", "name": "Rewind 2026", "created": True, "song_count": 3
    })
    monkeypatch.setattr(navidrome, "create_or_replace_playlist", create_pl)
    q_pl = SimpleNamespace(
        data="stats:pl:year:2026",
        answer=AsyncMock(),
        message=SimpleNamespace(chat_id=99, reply_text=AsyncMock()),
    )
    await stats_flow.handle_stats_callback(
        SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=99),
            callback_query=q_pl,
        ),
        SimpleNamespace(bot=fake_bot),
    )
    create_pl.assert_awaited_once_with("Rewind 2026", ["s1", "s2", "s3"])
    assert "Rewind 2026" in q_pl.message.reply_text.call_args.args[0]
