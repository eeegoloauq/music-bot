"""Telegram flow for the optional BYOK LLM assistant (/ask)."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import json
import logging
import os

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
from flows import common
import llm
import navidrome
import reporting

logger = logging.getLogger(__name__)

# proposal_id -> (owner_user_id, chat_id, PlaylistProposal)
_pending_proposals: dict[str, tuple[int, int, llm.PlaylistProposal]] = {}


def _format_proposal_html(proposal: llm.PlaylistProposal) -> str:
    lines = [f"<b>Playlist preview:</b> {reporting.esc(proposal.name)}"]
    if proposal.description:
        lines.append(f"<i>{reporting.esc(proposal.description)}</i>")
    lines.append(f"{len(proposal.tracks)} tracks:")
    lines.append("")
    shown = proposal.tracks[:20]
    for idx, tr in enumerate(shown, start=1):
        lines.append(
            f"{idx}. {reporting.esc(tr.artist)} — {reporting.esc(tr.title)}"
        )
    if len(proposal.tracks) > len(shown):
        lines.append(f"<i>+ {len(proposal.tracks) - len(shown)} more tracks</i>")
    return "\n".join(lines)


def _save_playlist_undo_snapshot(
    playlist_name: str,
    existing_playlist_id: str | None,
    previous_song_ids: list[str],
) -> str | None:
    """Write a rollback snapshot to UNDO_DIR before mutating a Navidrome playlist."""
    try:
        os.makedirs(config.UNDO_DIR, exist_ok=True)
        snap_id = f"playlist-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
        path = os.path.join(config.UNDO_DIR, f"{snap_id}.json")
        payload = {
            "kind": "playlist",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "playlist_name": playlist_name,
            "existing_playlist_id": existing_playlist_id,
            "previous_song_ids": previous_song_ids,
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        return snap_id
    except OSError as exc:
        logger.warning("Could not write playlist undo snapshot: %s", exc)
        return None


@common.authorized
async def cmd_ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not llm.is_configured():
        await update.message.reply_text(
            "LLM assistant is not configured.\n"
            "Set <code>LLM_BASE_URL</code>, <code>LLM_API_KEY</code>, and "
            "<code>LLM_MODEL</code> in your environment to enable /ask.",
            parse_mode="HTML",
        )
        return

    question = " ".join(context.args or []).strip()
    if not question:
        await update.message.reply_text(
            "<b>Assistant</b>\n\n"
            "Usage: <code>/ask your question</code>\n\n"
            "Examples:\n"
            "• <code>/ask make a late-night ambient playlist from my library</code>\n"
            "• <code>/ask what did I listen to most this month?</code>\n"
            "• <code>/ask why did my recent downloads fail?</code>\n"
            "• <code>/ask summarize my library hygiene issues</code>",
            parse_mode="HTML",
        )
        return

    status_msg = await update.message.reply_text("Thinking...")
    try:
        result = await llm.ask(question)
    except llm.LLMError as exc:
        await common.safe_edit(
            status_msg, f"✖ Assistant error: {common._short(exc)}", final=True
        )
        return
    except Exception as exc:
        logger.exception("Unexpected error in /ask")
        await common.safe_edit(
            status_msg, f"✖ Assistant error: {common._short(exc)}", final=True
        )
        return

    answer_text = reporting.esc(result.answer)
    if len(answer_text) > 3900:
        answer_text = answer_text[:3900] + "..."
    await common.safe_edit(status_msg, answer_text, parse_mode="HTML", final=True)

    user_id = update.effective_user.id if update.effective_user else 0
    chat_id = update.effective_chat.id if update.effective_chat else 0
    for proposal in result.proposals:
        _pending_proposals[proposal.proposal_id] = (user_id, chat_id, proposal)
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "Create playlist",
                callback_data=f"llm:pl_yes:{proposal.proposal_id}",
            ),
            InlineKeyboardButton(
                "Cancel",
                callback_data=f"llm:pl_no:{proposal.proposal_id}",
            ),
        ]])
        await update.message.reply_text(
            _format_proposal_html(proposal),
            parse_mode="HTML",
            reply_markup=markup,
        )


@common.authorized
async def handle_llm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":", 2)
    if len(parts) != 3 or parts[0] != "llm":
        await query.answer()
        return

    action, pid = parts[1], parts[2]
    entry = _pending_proposals.get(pid)
    if entry is None:
        await query.answer("Proposal expired.", show_alert=False)
        with contextlib.suppress(TelegramError):
            await query.edit_message_reply_markup(reply_markup=None)
        return

    owner_id, chat_id, proposal = entry
    user_id = query.from_user.id if query.from_user else 0
    cur_chat_id = query.message.chat_id if query.message else 0
    if user_id != owner_id or cur_chat_id != chat_id:
        await query.answer("Only the user who requested this can confirm.", show_alert=True)
        return

    _pending_proposals.pop(pid, None)
    await query.answer()

    if action == "pl_no":
        with contextlib.suppress(TelegramError):
            await query.edit_message_text("Cancelled playlist creation.")
        return

    if action == "pl_yes":
        if not config.NAVI_LOGIN or not config.NAVI_PASS:
            with contextlib.suppress(TelegramError):
                await query.edit_message_text(
                    "✖ Navidrome credentials not configured."
                )
            return

        try:
            # Capture existing playlist state in an undo snapshot before mutating
            existing_id: str | None = None
            prev_ids: list[str] = []
            for pl in await navidrome.get_playlists():
                if (pl.get("name") or "").strip() == proposal.name.strip():
                    existing_id = str(pl.get("id") or "")
                    detail = await navidrome.get_playlist(existing_id)
                    entries = detail.get("entry") or []
                    if isinstance(entries, dict):
                        entries = [entries]
                    prev_ids = [str(e.get("id") or "") for e in entries if e.get("id")]
                    break

            await asyncio.to_thread(
                _save_playlist_undo_snapshot, proposal.name, existing_id, prev_ids
            )

            song_ids = [t.song_id for t in proposal.tracks]
            res = await navidrome.create_or_replace_playlist(proposal.name, song_ids)
            verb = "Created" if res["created"] else "Updated"
            with contextlib.suppress(TelegramError):
                await query.edit_message_text(
                    f"✓ {verb} Navidrome playlist <b>{reporting.esc(proposal.name)}</b> "
                    f"({res['song_count']} tracks).",
                    parse_mode="HTML",
                )
        except Exception as exc:
            logger.exception("Failed to create LLM-proposed playlist")
            with contextlib.suppress(TelegramError):
                await query.edit_message_text(
                    f"✖ Failed to create playlist: {common._short(exc)}"
                )
        return
