"""Telegram flow for external artist recommendations (/discover)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from flows import common, downloads
import providers
import recommendations
import reporting
import store

logger = logging.getLogger(__name__)

_PAGE_SIZE = 5

# Per-chat cached session: chat_id -> (list[Recommendation], source_label, back_cb)
_rec_sessions: dict[int, tuple[list[recommendations.Recommendation], str, str]] = {}


def _short_label(text: str, max_len: int = 32) -> str:
    return text if len(text) <= max_len else text[: max_len - 1] + "…"


def render_recommendations(
    items: list[recommendations.Recommendation],
    *,
    source_label: str = "",
    page: int = 0,
    back_cb: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """Render a paginated recommendations message and inline keyboard."""
    total_pages = max(1, math.ceil(len(items) / _PAGE_SIZE)) if items else 1
    clamped = max(0, min(page, total_pages - 1))
    start = clamped * _PAGE_SIZE
    page_items = items[start: start + _PAGE_SIZE]

    lines = ["<b>Discover</b>"]
    if source_label and source_label != "none":
        lines[0] += f" · based on {reporting.esc(source_label)}"

    rows: list[list[InlineKeyboardButton]] = []
    can_download = providers.configured()

    if not page_items:
        lines.append("")
        lines.append("No new artist recommendations found right now.")
    else:
        lines.append("")
        for offset, rec in enumerate(page_items):
            abs_idx = start + offset
            album_part = ""
            if rec.top_album_title:
                yr = f" ({rec.top_album_year})" if rec.top_album_year else ""
                album_part = f" — <i>{reporting.esc(rec.top_album_title)}</i>{yr}"
            seeds_str = ", ".join(reporting.esc(s) for s in rec.based_on[:2])
            lines.append(
                f"<b>{reporting.esc(rec.artist_name)}</b>{album_part}\n"
                f"  <i>Similar to {seeds_str}</i>"
            )

            btn_row: list[InlineKeyboardButton] = []
            if can_download and rec.top_album_id:
                lbl = _short_label(f"{rec.artist_name} - {rec.top_album_title or 'Album'}", 30)
                btn_row.append(
                    InlineKeyboardButton(
                        f"Download: {lbl}",
                        callback_data=f"rec:dl:{rec.top_album_id}",
                    )
                )
            else:
                btn_row.append(
                    InlineKeyboardButton(
                        f"Deezer: {_short_label(rec.artist_name, 26)}",
                        url=rec.deezer_album_url,
                    )
                )
            btn_row.append(
                InlineKeyboardButton("Dismiss", callback_data=f"rec:dismiss:{abs_idx}:{clamped}")
            )
            rows.append(btn_row)

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if clamped > 0:
            nav.append(InlineKeyboardButton("Prev", callback_data=f"rec:page:{clamped - 1}"))
        nav.append(InlineKeyboardButton(f"{clamped + 1}/{total_pages}", callback_data="rec:noop"))
        if clamped + 1 < total_pages:
            nav.append(InlineKeyboardButton("Next", callback_data=f"rec:page:{clamped + 1}"))
        rows.append(nav)

    footer: list[InlineKeyboardButton] = []
    if back_cb:
        footer.append(InlineKeyboardButton("Back", callback_data=back_cb))
    footer.append(InlineKeyboardButton("Refresh", callback_data="rec:refresh"))
    rows.append(footer)

    return "\n".join(lines), InlineKeyboardMarkup(rows)


@common.authorized
async def cmd_discover(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    back_cb: str = "",
) -> None:
    chat_id = update.effective_chat.id
    if update.callback_query and update.callback_query.message:
        msg = update.callback_query.message
        with contextlib.suppress(TelegramError):
            await update.callback_query.edit_message_text("Finding recommendations...")
    else:
        msg = await update.message.reply_text("Finding recommendations...")

    try:
        items, source_label = await recommendations.build_recommendations()
    except Exception as exc:
        logger.exception("Recommendations lookup failed")
        await common.safe_edit(
            msg, f"✖ Failed to load recommendations: {common._short(exc)}", final=True
        )
        return

    _rec_sessions[chat_id] = (items, source_label, back_cb)
    text, markup = render_recommendations(
        items, source_label=source_label, page=0, back_cb=back_cb
    )
    with contextlib.suppress(TelegramError):
        await msg.edit_text(
            text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=markup,
        )


@common.authorized
async def handle_rec_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":")
    if len(parts) < 2 or parts[0] != "rec":
        await query.answer()
        return

    action = parts[1]
    chat_id = update.effective_chat.id

    if action == "noop":
        await query.answer()
        return

    if action == "refresh":
        await query.answer("Refreshing...")
        _, _, back_cb = _rec_sessions.get(chat_id, ([], "", ""))
        await cmd_discover(update, context, back_cb=back_cb)
        return

    if action == "page" and len(parts) >= 3:
        await query.answer()
        items, source_label, back_cb = _rec_sessions.get(chat_id, ([], "", ""))
        try:
            page = int(parts[2])
        except ValueError:
            page = 0
        text, markup = render_recommendations(
            items, source_label=source_label, page=page, back_cb=back_cb
        )
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=markup,
            )
        return

    if action == "dismiss" and len(parts) >= 4:
        items, source_label, back_cb = _rec_sessions.get(chat_id, ([], "", ""))
        try:
            idx = int(parts[2])
            page = int(parts[3])
        except ValueError:
            await query.answer()
            return
        if 0 <= idx < len(items):
            removed = items.pop(idx)
            await asyncio.to_thread(
                store.dismiss_rec_artist, removed.artist_key, removed.artist_name
            )
            _rec_sessions[chat_id] = (items, source_label, back_cb)
            await query.answer(f"Dismissed {removed.artist_name}")
        else:
            await query.answer("Already dismissed.")
        text, markup = render_recommendations(
            items, source_label=source_label, page=page, back_cb=back_cb
        )
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=markup,
            )
        return

    if action == "dl" and len(parts) >= 3:
        album_id = parts[2]
        await query.answer("Starting download...")
        url = f"https://www.deezer.com/album/{album_id}"
        await downloads._resolve_and_download(update, url, force=False)
        return

    await query.answer()
