"""Explicit Soulseek miss 2x2 action flow and SQLite-backed Wishlist."""

import asyncio
import contextlib
import logging
import time
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
from flows import common, library_actions, state
from library.files import _find_existing_track, _locate_existing_album
import metadata
import providers
import reporting
import store

logger = logging.getLogger(__name__)

_MISS_PROMPT_TTL = 900  # 15 minutes
_pending_misses: dict[str, dict] = {}


def _purge_stale_misses() -> None:
    now = time.monotonic()
    for cid in [k for k, v in _pending_misses.items() if v["expire_at"] <= now]:
        entry = _pending_misses.pop(cid, None)
        if entry and entry.get("run_id"):
            common._active_runs.pop(entry["run_id"], None)


def _miss_grid_markup(cid: str) -> InlineKeyboardMarkup:
    days = max(int(config.WISHLIST_RETRY_DAYS), 1)
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Search peers", callback_data=f"miss:peers:{cid}"),
            InlineKeyboardButton("Manual import", callback_data=f"miss:import:{cid}"),
        ],
        [
            InlineKeyboardButton(f"Retry in {days} days", callback_data=f"miss:wish:{cid}"),
            InlineKeyboardButton("Cancel", callback_data=f"miss:cancel:{cid}"),
        ],
    ])


async def offer_miss_actions(
    status_msg,
    *,
    kind: str,
    release_id: str,
    artist: str,
    title: str,
    track: dict | None = None,
    album_ctx: dict | None = None,
    summary_text: str | None = None,
) -> bool:
    """Replace automatic peer fallback with an explicit 2x2 miss action grid."""
    _purge_stale_misses()
    cid = uuid.uuid4().hex[:12]

    old_run: common.ActiveRun | None = getattr(status_msg, "run", None)
    if old_run is not None:
        old_run.close()

    chat_id = getattr(status_msg, "chat_id", None)
    message_id = getattr(status_msg, "message_id", None)
    prompt_run = common.ActiveRun(chat_id, "prompt")

    async def _cancel_prompt() -> None:
        _pending_misses.pop(cid, None)
        prompt_run.close()
        await common.safe_edit(
            status_msg,
            f"Cancelled — {artist} — {title}",
            final=True,
        )

    prompt_run.on_prompt_cancel = _cancel_prompt
    _pending_misses[cid] = {
        "kind": kind,
        "release_id": str(release_id),
        "artist": artist,
        "title": title,
        "track": track,
        "album_ctx": album_ctx,
        "chat_id": chat_id,
        "message_id": message_id,
        "expire_at": time.monotonic() + _MISS_PROMPT_TTL,
        "run_id": prompt_run.id,
    }

    text = summary_text or (
        f"<b>{reporting.esc(artist)} — {reporting.esc(title)}</b>\n"
        f"No lossless Soulseek match found.\n\n"
        f"Choose how to proceed:"
    )
    try:
        await status_msg.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=_miss_grid_markup(cid),
        )
    except TelegramError as exc:
        logger.warning("Failed to send miss action grid: %s", exc)
        _pending_misses.pop(cid, None)
        prompt_run.close()
        return False
    return True


@common.authorized
async def handle_miss_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from flows import downloads  # local import avoids circular dependency

    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":", 2)
    if len(parts) != 3 or parts[0] != "miss":
        return
    action, cid = parts[1], parts[2]

    _purge_stale_misses()
    entry = _pending_misses.pop(cid, None)
    if entry is None:
        await query.answer("Prompt expired.", show_alert=False)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text("This prompt has expired. Send the link again to retry.")
        return
    common._active_runs.pop(entry.get("run_id", ""), None)
    await query.answer()

    artist = entry["artist"]
    title = entry["title"]
    kind = entry["kind"]
    release_id = entry["release_id"]
    chat_id = entry.get("chat_id") or update.effective_chat.id

    if action == "cancel":
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(f"Cancelled — {artist} — {title}")
        return

    if action == "import":
        buttons = [[common._import_button()]]
        if config.UPLOAD_WEB_URL:
            guide = "Upload your files via the web page or drop them into the watched upload folder."
        else:
            guide = "Drop your audio folder or ZIP into the configured upload directory, or run /upload for setup details."
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                f"<b>Manual import</b> · {reporting.esc(artist)} — {reporting.esc(title)}\n\n"
                f"{guide}",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(buttons),
            )
        return

    if action == "wish":
        days = max(int(config.WISHLIST_RETRY_DAYS), 1)
        item = store.add_wishlist_item(
            kind=kind,
            release_id=release_id,
            artist=artist,
            title=title,
            chat_id=chat_id,
            retry_days=days,
        )
        next_date = item["next_retry_at"][:10]
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                f"<b>Added to wishlist</b>\n"
                f"{reporting.esc(artist)} — {reporting.esc(title)}\n\n"
                f"Will automatically re-check on {reporting.esc(next_date)} (every {days} days).",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("View wishlist", callback_data="wish:list"),
                ]]),
            )
        return

    if action == "peers":
        if kind == "track" and entry.get("track") and entry.get("album_ctx"):
            common._spawn_background(_search_track_peers(query, entry))
        else:
            io = common.ChatIO(context.bot, chat_id)
            with contextlib.suppress(TelegramError):
                await query.edit_message_text(
                    f"Searching peers for {artist} — {title}…"
                )
            common._spawn_run(
                downloads._run_album(io, release_id),
                io,
                f"miss peer retry album {release_id}",
            )


async def _search_track_peers(query, entry: dict) -> None:
    """Explicitly search Soulseek peers for lossy/alternative track candidates."""
    from flows import downloads

    track = entry["track"]
    album_ctx = entry["album_ctx"]
    release_id = entry["release_id"]
    qmsg = common._QueryMessage(query)

    with contextlib.suppress(TelegramError):
        await query.edit_message_text(
            f"Searching peers for {track['artist']} — {track['title']}…"
        )
    outcome = await downloads._offer_mp3_fallback(qmsg, release_id, track, album_ctx)
    if outcome in ("prompt", "reported"):
        return
    # Still nothing found — offer wishlist / manual import so the user has next steps.
    days = max(int(config.WISHLIST_RETRY_DAYS), 1)
    cid = uuid.uuid4().hex[:12]
    _pending_misses[cid] = {
        **entry,
        "expire_at": time.monotonic() + _MISS_PROMPT_TTL,
        "run_id": "",
    }
    with contextlib.suppress(TelegramError):
        await query.edit_message_text(
            f"<b>{reporting.esc(track['artist'])} — {reporting.esc(track['title'])}</b>\n"
            f"No acceptable Soulseek peers found.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(f"Retry in {days} days", callback_data=f"miss:wish:{cid}"),
                    InlineKeyboardButton("Manual import", callback_data=f"miss:import:{cid}"),
                ],
                [InlineKeyboardButton("Cancel", callback_data=f"miss:cancel:{cid}")],
            ]),
        )


# --- Wishlist management UI -------------------------------------------------

def _extract_back_cb(message) -> str | None:
    markup = getattr(message, "reply_markup", None)
    for row in getattr(markup, "inline_keyboard", ()) or ():
        for btn in row:
            cb = getattr(btn, "callback_data", None) or ""
            if cb.startswith("settings:"):
                return cb
    return None


def render_wishlist(chat_id: int, *, back_cb: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    items = store.list_wishlist(chat_id=chat_id, status="pending")
    lines = ["<b>Wishlist</b>"]
    rows: list[list[InlineKeyboardButton]] = []
    if not items:
        lines.append("")
        lines.append("No pending items. Missed downloads added via \"Retry in 3 days\" appear here.")
    else:
        lines.append(f"{len(items)} pending item{'s' if len(items) != 1 else ''}")
        lines.append("")
        for idx, item in enumerate(items[:10], start=1):
            next_date = (item.get("next_retry_at") or "")[:10]
            retries = item.get("retry_count", 0)
            tag = "Album" if item["kind"] == "album" else "Track"
            retry_note = f" · retries: {retries}" if retries else ""
            lines.append(
                f"{idx}. <b>{reporting.esc(item['artist'])}</b> — "
                f"{reporting.esc(item['title'])} <i>[{tag}]</i> · next {reporting.esc(next_date)}{retry_note}"
            )
            short = f"{item['artist']} — {item['title']}"
            if len(short) > 22:
                short = short[:21] + "…"
            rows.append([
                InlineKeyboardButton(f"Retry: {short}", callback_data=f"wish:retry:{item['id']}"),
                InlineKeyboardButton("Remove", callback_data=f"wish:rm:{item['id']}"),
            ])
        if len(items) > 10:
            lines.append(f"+{len(items) - 10} more")

    footer: list[InlineKeyboardButton] = []
    if back_cb:
        footer.append(InlineKeyboardButton("Back", callback_data=back_cb))
    footer.append(InlineKeyboardButton("Refresh", callback_data="wish:list"))
    rows.append(footer)
    return "\n".join(lines), InlineKeyboardMarkup(rows)


@common.authorized
async def cmd_wishlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = getattr(update, "effective_message", None) or update.message
    chat_id = update.effective_chat.id
    text, markup = render_wishlist(chat_id)
    await msg.reply_text(text, parse_mode="HTML", reply_markup=markup)


@common.authorized
async def handle_wishlist_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from flows import downloads

    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":")
    if len(parts) < 2 or parts[0] != "wish":
        return
    action = parts[1]
    chat_id = query.message.chat_id if query.message else update.effective_chat.id

    if action == "list":
        await query.answer()
        back_cb = _extract_back_cb(query.message)
        text, markup = render_wishlist(chat_id, back_cb=back_cb)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action == "rm" and len(parts) == 3 and parts[2].isdigit():
        item_id = int(parts[2])
        item = store.get_wishlist_item(item_id)
        if item is None or item["chat_id"] != chat_id:
            await query.answer("Item not found.", show_alert=False)
            return
        store.remove_wishlist_item(item_id)
        await query.answer("Removed from wishlist")
        back_cb = _extract_back_cb(query.message)
        text, markup = render_wishlist(chat_id, back_cb=back_cb)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action == "retry" and len(parts) == 3 and parts[2].isdigit():
        item_id = int(parts[2])
        item = store.get_wishlist_item(item_id)
        if item is None or item["chat_id"] != chat_id:
            await query.answer("Item not found.", show_alert=False)
            return
        await query.answer("Starting retry…")
        io = common.ChatIO(context.bot, chat_id)
        if not await downloads._prepare_download(io, item["kind"], item["release_id"]):
            return
        store.remove_wishlist_item(item_id)
        if item["kind"] == "album":
            common._spawn_run(
                downloads._run_album(io, item["release_id"]),
                io,
                f"wishlist album {item['release_id']}",
            )
        else:
            common._spawn_run(
                downloads._run_track(io, item["release_id"]),
                io,
                f"wishlist track {item['release_id']}",
            )
        return


# --- Background periodic re-checker -----------------------------------------

async def _already_in_library(kind: str, release_id: str) -> tuple[bool, dict | None, dict | None]:
    """Return ``(present, track_or_none, album_dict)``."""
    if kind == "album":
        album = await metadata.fetch_album(release_id)
        tracks = album.get("tracks", [])

        def _check():
            album_dir = _locate_existing_album(config.MUSIC_DIR, album or {}, canonicalize=False)
            if not album_dir or not tracks:
                return False
            return all(_find_existing_track(album_dir, t) for t in tracks)

        return await asyncio.to_thread(_check), None, album

    track, album = await metadata.fetch_single_track(release_id)

    def _check_track():
        album_dir = _locate_existing_album(config.MUSIC_DIR, album or {}, canonicalize=False)
        return bool(album_dir and _find_existing_track(album_dir, track))

    return await asyncio.to_thread(_check_track), track, album


async def process_due_wishlist(bot) -> dict:
    """Attempt all due wishlist items when the download provider is ready.

    Returns ``{"checked": int, "fulfilled": int, "rescheduled": int}``.
    """
    summary = {"checked": 0, "fulfilled": 0, "rescheduled": 0}
    due = store.list_due_wishlist()
    if not due:
        return summary

    status = await providers.check()
    if not status.ready:
        logger.debug("Wishlist check deferred: provider %s", status.state)
        return summary

    for item in due:
        summary["checked"] += 1
        item_id = item["id"]
        kind = item["kind"]
        release_id = item["release_id"]
        chat_id = item["chat_id"]
        label = f"{item['artist']} — {item['title']}"

        try:
            present, track, album = await _already_in_library(kind, release_id)
            if present:
                store.set_wishlist_status(item_id, "fulfilled")
                summary["fulfilled"] += 1
                with contextlib.suppress(TelegramError):
                    await bot.send_message(
                        chat_id=chat_id,
                        text=f"<b>Wishlist fulfilled</b>\n{reporting.esc(label)} is already in your library.",
                        parse_mode="HTML",
                    )
                continue

            async with state._download_semaphore:
                if kind == "album":
                    await metadata.enrich_genres(album)
                    result = await providers.download_album(release_id, config.MUSIC_DIR, album=album)
                    succeeded = result.get("downloaded", 0) > 0 and not result.get("failed")
                    err_note = f"{len(result.get('failed') or [])} track(s) unavailable" if not succeeded else ""
                else:
                    if album:
                        await metadata.enrich_genres(album)
                    _path, was_downloaded, _fmt = await providers.download_single_track(
                        track, album, config.MUSIC_DIR,
                    )
                    succeeded = bool(was_downloaded)
                    err_note = "" if succeeded else "not downloaded"

            if succeeded:
                store.set_wishlist_status(item_id, "fulfilled")
                state._invalidate_retag_session("wishlist item downloaded")
                scan_note = await library_actions._trigger_scan()
                summary["fulfilled"] += 1
                with contextlib.suppress(TelegramError):
                    await bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"<b>Wishlist downloaded</b>\n"
                            f"{reporting.esc(label)}"
                            + (f"\n{reporting.esc(scan_note)}" if scan_note else "")
                        ),
                        parse_mode="HTML",
                    )
            else:
                store.reschedule_wishlist_item(item_id, last_error=err_note or "not available")
                summary["rescheduled"] += 1
        except Exception as exc:
            logger.info("Wishlist retry failed for %s: %s", label, exc)
            store.reschedule_wishlist_item(item_id, last_error=str(exc))
            summary["rescheduled"] += 1

    return summary


async def wishlist_poll_loop(bot) -> None:
    """Periodically re-check due wishlist items."""
    interval = max(int(config.WISHLIST_POLL_SECS), 60)
    while True:
        await asyncio.sleep(interval)
        try:
            await process_due_wishlist(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Wishlist background poll failed")
