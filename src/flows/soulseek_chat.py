"""Opt-in forwarding of slskd private messages to Telegram, with reply support."""

import asyncio
import contextlib
import json
import logging
import os
import tempfile

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from flows import common
import config
import providers
import reporting

logger = logging.getLogger(__name__)

_MAX_SEEN = 2000
_MAX_REPLIES = 1000


def _state_path() -> str:
    return config.SLSK_CHAT_STATE_PATH


def _default_state() -> dict:
    return {"subscribers": [], "seen_ids": [], "reply_map": {}, "seeded": False}


def _load_state() -> dict:
    path = _state_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _default_state()
        seen_ids = [str(i) for i in data.get("seen_ids", [])][-_MAX_SEEN:]
        # Legacy state files lack "seeded": treat empty seen_ids as unseeded so
        # existing subscriptions created while get_all() returned summary-only
        # conversations do not flood historical PMs after upgrade.
        seeded = bool(data["seeded"]) if "seeded" in data else bool(seen_ids)
        return {
            "subscribers": [int(u) for u in data.get("subscribers", []) if isinstance(u, int)],
            "seen_ids": seen_ids,
            "reply_map": {
                str(k): str(v)
                for k, v in (data.get("reply_map") or {}).items()
                if isinstance(k, str) and isinstance(v, str)
            },
            "seeded": seeded,
        }
    except FileNotFoundError:
        return _default_state()
    except Exception as e:
        logger.warning("Could not load Soulseek chat state from %s: %s", path, e)
        return _default_state()


def _save_state(state: dict) -> None:
    path = _state_path()
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    # Trim bounded structures before writing
    seen = list(dict.fromkeys(state.get("seen_ids") or []))[-_MAX_SEEN:]
    reply_items = list((state.get("reply_map") or {}).items())[-_MAX_REPLIES:]
    payload = {
        "subscribers": sorted(set(int(u) for u in (state.get("subscribers") or []))),
        "seen_ids": seen,
        "reply_map": dict(reply_items),
        "seeded": bool(state.get("seeded", False)),
    }
    fd, tmp = tempfile.mkstemp(prefix=".slsk-chat-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _message_key(username: str, msg: dict) -> str:
    mid = msg.get("id")
    if mid is not None and str(mid):
        return f"{username}:{mid}"
    ts = msg.get("timestamp", "")
    text = msg.get("message", "")
    return f"{username}:{ts}:{text}"


def _is_incoming(msg: dict) -> bool:
    direction = str(msg.get("direction", "")).strip().lower()
    return direction == "incoming"


def _iter_incoming(conversations: list[dict]):
    """Yield ``(key, username, text)`` for every incoming message."""
    for conv in conversations or []:
        username = str(conv.get("username") or "").strip()
        if not username:
            continue
        for msg in conv.get("messages") or []:
            if not _is_incoming(msg):
                continue
            text = str(msg.get("message") or "").strip()
            if not text:
                continue
            yield _message_key(username, msg), username, text


def _extract_back_cb(message) -> str | None:
    markup = getattr(message, "reply_markup", None)
    for row in getattr(markup, "inline_keyboard", ()) or ():
        for btn in row:
            cb = getattr(btn, "callback_data", None) or ""
            if cb.startswith("settings:"):
                return cb
    return None


def _toggle_markup(enabled: bool, *, back_cb: str | None = None) -> InlineKeyboardMarkup:
    action = "off" if enabled else "on"
    label = "Turn off" if enabled else "Turn on"
    rows = [[InlineKeyboardButton(label, callback_data=f"slskchat:{action}")]]
    if back_cb:
        rows.append([InlineKeyboardButton("Back", callback_data=back_cb)])
    return InlineKeyboardMarkup(rows)


async def _seed_seen(state: dict) -> None:
    """Record existing incoming messages so enabling forwarding never floods old history."""
    if state.get("seeded"):
        return
    try:
        convs = await providers.get_conversations()
    except Exception as e:
        logger.debug("Soulseek chat seed skipped: %s", e)
        return
    for key, _, _ in _iter_incoming(convs):
        if key not in state["seen_ids"]:
            state["seen_ids"].append(key)
    state["seeded"] = True


@common.authorized
async def cmd_chat(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    back_cb: str | None = None,
):
    msg = getattr(update, "effective_message", None) or update.message
    if not providers.configured():
        await msg.reply_text("Soulseek provider is not configured.")
        return
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or chat.id != user.id:
        await msg.reply_text("Use /chat in a private chat with the bot.")
        return

    args = [a.lower() for a in (getattr(context, "args", None) or [])]
    state = _load_state()
    subscribed = user.id in state["subscribers"]

    if args and args[0] in {"on", "off"}:
        want = args[0] == "on"
        if want and not subscribed:
            await _seed_seen(state)
            state["subscribers"].append(user.id)
            _save_state(state)
            subscribed = True
        elif not want and subscribed:
            state["subscribers"] = [u for u in state["subscribers"] if u != user.id]
            _save_state(state)
            subscribed = False

    status = "on" if subscribed else "off"
    hint = "\nReply to a forwarded message to send a Soulseek PM." if subscribed else ""
    text = f"Soulseek PM forwarding: <b>{status}</b>{hint}"
    markup = _toggle_markup(subscribed, back_cb=back_cb)
    query = getattr(update, "callback_query", None)
    if query and back_cb:
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await msg.reply_text(text, parse_mode="HTML", reply_markup=markup)


@common.authorized
async def handle_chat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or chat.id != user.id:
        await query.answer("Use private chat.", show_alert=False)
        return
    action = query.data.split(":", 1)[1]
    if action not in {"on", "off"}:
        await query.answer()
        return

    state = _load_state()
    want = action == "on"
    if want and user.id not in state["subscribers"]:
        await _seed_seen(state)
        state["subscribers"].append(user.id)
        _save_state(state)
    elif not want and user.id in state["subscribers"]:
        state["subscribers"] = [u for u in state["subscribers"] if u != user.id]
        _save_state(state)

    await query.answer("Forwarding enabled." if want else "Forwarding disabled.")
    status = "on" if want else "off"
    hint = "\nReply to a forwarded message to send a Soulseek PM." if want else ""
    back_cb = _extract_back_cb(query.message)
    with contextlib.suppress(TelegramError):
        await query.edit_message_text(
            f"Soulseek PM forwarding: <b>{status}</b>{hint}",
            parse_mode="HTML",
            reply_markup=_toggle_markup(want, back_cb=back_cb),
        )


async def handle_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """If ``update`` is a reply to a forwarded Soulseek PM, send the reply
    back to the matching Soulseek conversation. Returns True when handled."""
    msg = update.message
    if not msg or not msg.reply_to_message:
        return False
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or chat.id != user.id:
        return False

    key = f"{chat.id}:{msg.reply_to_message.message_id}"
    state = _load_state()
    username = state["reply_map"].get(key)
    if not username:
        return False

    text = (msg.text or "").strip()
    if not text:
        await msg.reply_text("Send text to reply.")
        return True

    if not providers.configured():
        await msg.reply_text("✖ Soulseek provider is not configured.")
        return True

    try:
        ok = await providers.send_private_message(username, text)
    except Exception as e:
        logger.warning("Soulseek PM send to %s failed: %s", username, e)
        await msg.reply_text(f"✖ Failed to send to {username}: {common._short(e)}")
        return True

    if ok:
        await msg.reply_text(f"✓ Sent to {username}.")
    else:
        await msg.reply_text(f"✖ Failed to send to {username}.")
    return True


async def poll_once(bot) -> int:
    """Check slskd conversations once and forward unseen incoming PMs to opted-in
    authorized users. Returns the number of newly forwarded messages."""
    if not providers.configured():
        return 0
    state = _load_state()
    recipients = [uid for uid in state["subscribers"] if uid in config.ALLOWED_USERS]
    if not recipients:
        return 0

    try:
        conversations = await providers.get_conversations()
    except Exception as e:
        logger.debug("Soulseek PM poll failed: %s", e)
        return 0

    if not state.get("seeded"):
        for key, _, _ in _iter_incoming(conversations):
            if key not in state["seen_ids"]:
                state["seen_ids"].append(key)
        state["seeded"] = True
        _save_state(state)
        return 0

    seen_set = set(state["seen_ids"])
    forwarded = 0
    dirty = False

    for key, username, text in _iter_incoming(conversations):
        if key in seen_set:
            continue
        html = f"💬 <b>{reporting.esc(username)}</b>\n{reporting.esc(text)}"
        delivered_any = False
        for uid in recipients:
            try:
                sent = await bot.send_message(uid, html, parse_mode="HTML")
                state["reply_map"][f"{uid}:{sent.message_id}"] = username
                delivered_any = True
            except TelegramError as e:
                logger.warning("Failed to forward Soulseek PM from %s to %s: %s",
                               username, uid, e)
        if delivered_any:
            state["seen_ids"].append(key)
            seen_set.add(key)
            forwarded += 1
            dirty = True

    if dirty:
        _save_state(state)
    return forwarded


async def poll_loop(bot) -> None:
    """Background polling loop for Soulseek private messages."""
    interval = max(5, config.SLSKD_CHAT_POLL_SECS)
    while True:
        try:
            await poll_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Soulseek PM poll loop error")
        await asyncio.sleep(interval)
