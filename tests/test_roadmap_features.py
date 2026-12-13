"""Tests for Soulseek PM forwarding, audio-less folder cleanup, on-demand shares,
Navidrome scan completion feedback, and /status."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from flows import common, handlers, library_actions, soulseek_chat
import inline
from library import importing
import navidrome
import providers


# --- Soulseek messages in Telegram -------------------------------------------

async def test_soulseek_chat_opt_in_forward_dedup_and_reply(tmp_path, monkeypatch):
    state_file = tmp_path / "slsk-chat.json"
    monkeypatch.setattr(config, "SLSK_CHAT_STATE_PATH", str(state_file))
    monkeypatch.setattr(config, "ALLOWED_USERS", [100, 200])
    monkeypatch.setattr(providers, "configured", lambda: True)

    # Seed existing conversation before opting in
    existing = [
        {"username": "oldpeer", "messages": [
            {"id": 1, "direction": "Incoming", "message": "old hello"},
        ]}
    ]
    monkeypatch.setattr(providers, "get_conversations", AsyncMock(return_value=existing))

    # User 100 opts in via /chat on
    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        effective_chat=SimpleNamespace(id=100),
        message=msg,
    )
    await soulseek_chat.cmd_chat(update, SimpleNamespace(args=["on"]))
    assert "on" in msg.reply_text.call_args.args[0]

    # Polling with only old messages forwards nothing
    fake_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=777))
    )
    assert await soulseek_chat.poll_once(fake_bot) == 0
    fake_bot.send_message.assert_not_awaited()

    # New incoming + outgoing messages arrive
    convs = [
        {"username": "oldpeer", "messages": [
            {"id": 1, "direction": "Incoming", "message": "old hello"},
            {"id": 2, "direction": "Outgoing", "message": "my reply"},
            {"id": 3, "direction": "Incoming", "message": "thanks for sharing!"},
        ]}
    ]
    monkeypatch.setattr(providers, "get_conversations", AsyncMock(return_value=convs))
    assert await soulseek_chat.poll_once(fake_bot) == 1
    fake_bot.send_message.assert_awaited_once()
    uid, text = fake_bot.send_message.call_args.args[:2]
    assert uid == 100
    assert "oldpeer" in text
    assert "thanks for sharing!" in text

    # Second poll (simulating restart: reloads from state_file) deduplicates
    assert await soulseek_chat.poll_once(fake_bot) == 0

    # Replying to the forwarded Telegram message sends PM to oldpeer
    send_pm = AsyncMock(return_value=True)
    monkeypatch.setattr(providers, "send_private_message", send_pm)
    reply_msg = SimpleNamespace(
        text="you're welcome!",
        reply_to_message=SimpleNamespace(message_id=777),
        reply_text=AsyncMock(),
    )
    reply_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=100),
        effective_chat=SimpleNamespace(id=100),
        message=reply_msg,
    )
    assert await soulseek_chat.handle_reply(reply_update, None) is True
    send_pm.assert_awaited_once_with("oldpeer", "you're welcome!")
    assert "✓ Sent to oldpeer" in reply_msg.reply_text.call_args.args[0]

    # Failed send reports error
    monkeypatch.setattr(providers, "send_private_message", AsyncMock(side_effect=RuntimeError("offline")))
    reply_msg.reply_text.reset_mock()
    assert await soulseek_chat.handle_reply(reply_update, None) is True
    assert "✖ Failed to send to oldpeer" in reply_msg.reply_text.call_args.args[0]


async def test_soulseek_chat_summary_only_conversations_history_suppression_and_retry(tmp_path, monkeypatch):
    """slskd 0.26.2 get_all() returns summary-only conversations without messages.
    Verify per-conversation fetch, legacy empty-seen_ids history suppression,
    retry after failed Telegram delivery, single delivery across repeated polls,
    and no forwarding of outgoing messages.
    """
    import json
    from telegram.error import TelegramError
    from soulseek import client as slsk_client

    state_file = tmp_path / "slsk-chat.json"
    # Existing subscription created before fix: empty seen_ids, no "seeded" key
    state_file.write_text(json.dumps({
        "subscribers": [100],
        "seen_ids": [],
        "reply_map": {},
    }), encoding="utf-8")

    monkeypatch.setattr(config, "SLSK_CHAT_STATE_PATH", str(state_file))
    monkeypatch.setattr(config, "ALLOWED_USERS", [100])
    monkeypatch.setattr(providers, "configured", lambda: True)

    messages_by_user = {
        "example": [
            {"id": 10, "direction": "Incoming", "message": "historical pm"},
            {"id": 11, "direction": "Outgoing", "message": "my old reply"},
        ],
    }

    class FakeConversationsApi:
        def get_all(self, includeInactive=False):
            return [{"username": "example", "unAcknowledgedMessageCount": 1}]

        def get(self, username, includeMessages=True):
            assert includeMessages is True
            return {
                "username": username,
                "unAcknowledgedMessageCount": 1,
                "messages": list(messages_by_user[username]),
            }

    fake_slskd = SimpleNamespace(conversations=FakeConversationsApi())
    monkeypatch.setattr(slsk_client, "_get_client", lambda: fake_slskd)
    monkeypatch.setattr(providers, "get_conversations", slsk_client.get_conversations)

    # 1. First poll after upgrade: seeds historical PM without flooding Telegram
    fake_bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=501))
    )
    assert await soulseek_chat.poll_once(fake_bot) == 0
    fake_bot.send_message.assert_not_awaited()
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["seeded"] is True
    assert "example:10" in saved["seen_ids"]

    # 2. One new incoming PM and one new outgoing PM arrive; first delivery fails
    messages_by_user["example"].extend([
        {"id": 12, "direction": "Incoming", "message": "new incoming pm"},
        {"id": 13, "direction": "Outgoing", "message": "new outgoing pm"},
    ])
    fake_bot.send_message = AsyncMock(side_effect=TelegramError("temporary failure"))
    assert await soulseek_chat.poll_once(fake_bot) == 0
    fake_bot.send_message.assert_awaited_once()

    # 3. Retry succeeds: delivers only the new incoming PM, never outgoing
    fake_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=502))
    assert await soulseek_chat.poll_once(fake_bot) == 1
    fake_bot.send_message.assert_awaited_once()
    uid, text = fake_bot.send_message.call_args.args[:2]
    assert uid == 100
    assert "new incoming pm" in text
    assert "historical pm" not in text
    assert "outgoing" not in text

    # 4. Repeated polls do not re-deliver
    assert await soulseek_chat.poll_once(fake_bot) == 0
    assert await soulseek_chat.poll_once(fake_bot) == 0
    fake_bot.send_message.assert_awaited_once()


# --- Release folders without audio -------------------------------------------

async def test_delete_last_track_in_disc_subfolder_removes_release_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MUSIC_DIR", str(tmp_path))
    monkeypatch.setattr(library_actions, "_trigger_scan", AsyncMock(return_value="Library scan requested."))

    album_dir = tmp_path / "Artist" / "Double Album"
    disc1 = album_dir / "Disc 1"
    disc1.mkdir(parents=True)
    track = disc1 / "01 Song.flac"
    track.write_bytes(b"audio")
    (album_dir / "cover.jpg").write_bytes(b"jpg")
    (disc1 / "01 Song.lrc").write_text("[00:01.00] hi")

    result = await library_actions._delete_track(str(track))
    assert "Deleted:" in result
    assert not album_dir.exists()
    assert not (tmp_path / "Artist").exists()


async def test_delete_track_preserves_release_when_other_disc_has_audio(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MUSIC_DIR", str(tmp_path))
    monkeypatch.setattr(library_actions, "_trigger_scan", AsyncMock(return_value="Library scan requested."))

    album_dir = tmp_path / "Artist" / "Double Album"
    disc1 = album_dir / "Disc 1"
    disc2 = album_dir / "Disc 2"
    disc1.mkdir(parents=True)
    disc2.mkdir(parents=True)
    t1 = disc1 / "01 A.flac"
    t2 = disc2 / "01 B.flac"
    t1.write_bytes(b"a")
    t2.write_bytes(b"b")
    (album_dir / "cover.jpg").write_bytes(b"jpg")

    await library_actions._delete_track(str(t1))
    assert not t1.exists()
    assert not disc1.exists()  # emptied disc subfolder removed
    assert album_dir.exists()
    assert t2.exists()
    assert (album_dir / "cover.jpg").exists()


async def test_cleanup_command_preview_and_confirm(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MUSIC_DIR", str(tmp_path))
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    trigger = AsyncMock(return_value="Library scan requested.")
    monkeypatch.setattr(library_actions, "_trigger_scan", trigger)

    # One cover-only folder, one real album, one folder with unknown file
    cover_only = tmp_path / "Ghost" / "Empty EP"
    cover_only.mkdir(parents=True)
    (cover_only / "cover.jpg").write_bytes(b"jpg")

    real_album = tmp_path / "Real" / "Album"
    real_album.mkdir(parents=True)
    (real_album / "01.flac").write_bytes(b"audio")
    (real_album / "cover.jpg").write_bytes(b"jpg")

    unknown_dir = tmp_path / "Keep" / "Misc"
    unknown_dir.mkdir(parents=True)
    (unknown_dir / "notes.pdf").write_bytes(b"pdf")

    found = library_actions.find_audioless_releases(str(tmp_path))
    assert found == [str(cover_only)]

    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=1),
        message=msg,
    )
    await library_actions.cmd_cleanup(update, None)
    assert "Ghost/Empty EP" in msg.reply_text.call_args.args[0]
    confirm_cb = msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    # Still exists before confirmation
    assert cover_only.exists()

    query = SimpleNamespace(
        data=confirm_cb,
        from_user=SimpleNamespace(id=1),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    cb_update = SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=1),
    )
    await library_actions._handle_cleanup_callback(cb_update, None)
    assert not cover_only.exists()
    assert real_album.exists()
    assert unknown_dir.exists()
    trigger.assert_awaited_once_with(slskd_mode="scheduled")


def test_save_cover_only_writes_when_explicitly_called(tmp_path):
    album_dir = tmp_path / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    assert importing.save_cover(str(album_dir), b"jpeg-bytes") is True
    assert (album_dir / "cover.jpg").read_bytes() == b"jpeg-bytes"
    # Does not overwrite existing cover
    assert importing.save_cover(str(album_dir), b"other") is False
    assert (album_dir / "cover.jpg").read_bytes() == b"jpeg-bytes"


# --- Share links on request --------------------------------------------------

async def test_inline_lib_search_is_read_only_and_shares_on_click(monkeypatch):
    monkeypatch.setattr(inline, "ALLOWED_USERS", [1])
    monkeypatch.setattr(inline, "NAVI_PUBLIC_URL", "https://music.example.com")
    inline._share_url_cache.clear()
    inline._share_choices.clear()

    create_share = AsyncMock(return_value="https://music.example.com/share/abc")
    monkeypatch.setattr(navidrome, "create_share", create_share)
    monkeypatch.setattr(navidrome, "search", AsyncMock(return_value={
        "album": [{"id": "alb1", "name": "Kid A", "artist": "Radiohead", "songCount": 10}],
        "song": [],
    }))

    iq = SimpleNamespace(query="s radiohead", answer=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), inline_query=iq)
    await inline.handle_inline_query(update, None)

    # Read-only search: create_share MUST NOT be called!
    create_share.assert_not_awaited()
    results = iq.answer.call_args.args[0]
    assert len(results) == 1
    cb_data = results[0].reply_markup.inline_keyboard[0][0].callback_data
    assert cb_data.startswith("share:")

    # Clicking the share button creates the share on demand
    query = SimpleNamespace(
        data=cb_data,
        from_user=SimpleNamespace(id=1),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await inline.handle_share_callback(SimpleNamespace(callback_query=query), None)
    create_share.assert_awaited_once_with("alb1", "Radiohead — Kid A")
    assert "https://music.example.com/share/abc" in query.edit_message_text.call_args.args[0]


# --- Scan completion feedback ------------------------------------------------

async def test_cmd_scan_reports_completion(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    monkeypatch.setattr(config, "NAVI_LOGIN", "u")
    monkeypatch.setattr(config, "NAVI_PASS", "p")
    monkeypatch.setattr(navidrome, "start_scan", AsyncMock(return_value={"scanning": True}))
    monkeypatch.setattr(
        navidrome, "get_scan_status",
        AsyncMock(side_effect=[{"scanning": True, "count": 50}, {"scanning": False, "count": 120}]),
    )

    status_msg = SimpleNamespace(edit_text=AsyncMock())
    msg = SimpleNamespace(reply_text=AsyncMock(return_value=status_msg))
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=msg)

    tasks = []
    monkeypatch.setattr(common, "_spawn_background", lambda c: tasks.append(asyncio.create_task(c)))
    # Speed up polling in test
    orig_wait = navidrome.wait_for_scan
    monkeypatch.setattr(navidrome, "wait_for_scan", lambda: orig_wait(timeout_secs=5, poll_interval=0.01))

    await handlers.cmd_scan(update, None)
    assert "requested" in msg.reply_text.call_args.args[0].lower()
    await asyncio.gather(*tasks)
    assert "complete (120 tracks)" in status_msg.edit_text.call_args.args[0]


# --- /status command ---------------------------------------------------------

async def test_cmd_status_reports_services_and_cooldown(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    monkeypatch.setattr(config, "NAVI_LOGIN", "u")
    monkeypatch.setattr(config, "NAVI_PASS", "p")
    monkeypatch.setattr(providers, "check", AsyncMock(return_value=providers.ProviderStatus("ready", "ok")))
    monkeypatch.setattr(providers, "search_cooldown_remaining", lambda: 42.5)
    monkeypatch.setattr(navidrome, "get_scan_status", AsyncMock(return_value={"scanning": False}))

    msg = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=msg)
    await handlers.cmd_status(update, None)
    text = msg.reply_text.call_args.args[0]
    assert "idle" in text
    assert "ready (search cooldown 42s)" in text
    assert "Navidrome:</b> ok" in text
