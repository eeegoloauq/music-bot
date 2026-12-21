"""Telegram handlers for catalog backup export, scheduled backups, and universal import."""

import asyncio
from collections import OrderedDict
import contextlib
from io import BytesIO
import logging
import os
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import catalog_backup
import config
from flows import common, downloads
import metadata
import providers
import reporting

logger = logging.getLogger(__name__)

_MAX_IMPORT_BYTES = 10 * 1024 * 1024  # 10 MB
_MAX_PENDING_IMPORTS = 50

# token -> {"owner": int, "chat": int, "filename": str, "missing": list[ImportItem]}
_pending_imports: OrderedDict[str, dict] = OrderedDict()


def _store_pending(token: str, payload: dict) -> None:
    _pending_imports[token] = payload
    _pending_imports.move_to_end(token)
    while len(_pending_imports) > _MAX_PENDING_IMPORTS:
        _pending_imports.popitem(last=False)


async def send_backup(bot, chat_id: int) -> dict:
    """Build and send library.json and library.md to ``chat_id``."""
    backup = await catalog_backup.build_backup()
    stats = backup["stats"]
    caption = (
        f"Library backup · {stats['artists']} artists · "
        f"{stats['albums']} albums · {stats['tracks']} tracks"
        + (f" · {stats['playlists']} playlists" if stats["playlists"] else "")
    )

    json_io = BytesIO(catalog_backup.render_json(backup))
    json_io.name = "library.json"
    md_io = BytesIO(catalog_backup.render_markdown(backup).encode("utf-8"))
    md_io.name = "library.md"
    await bot.send_media_group(
        chat_id=chat_id,
        media=[
            InputMediaDocument(media=json_io),
            InputMediaDocument(media=md_io, caption=caption),
        ],
    )
    return backup


async def _run_export(bot, chat_id: int, message) -> None:
    status_msg = await common.safe_send(message, "Building catalog backup…")
    try:
        async with common.track_background_job("backup"):
            await send_backup(bot, chat_id)
    except Exception as exc:
        logger.exception("Catalog backup export failed")
        await common.safe_edit(status_msg, f"Backup failed: {common._short(exc)}", final=True)
        return
    with contextlib.suppress(TelegramError):
        await status_msg.delete()


@common.authorized
async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = getattr(update, "effective_message", None) or update.message
    await _run_export(context.bot, update.effective_chat.id, msg)


async def _run_scheduled_backup_once(bot, chat_id: int) -> None:
    status_msg = None
    with contextlib.suppress(TelegramError):
        status_msg = await bot.send_message(
            chat_id=chat_id,
            text="Building scheduled catalog backup…",
            disable_notification=True,
        )
    try:
        async with common.track_background_job("backup"):
            await send_backup(bot, chat_id)
    except asyncio.CancelledError:
        if status_msg is not None:
            with contextlib.suppress(TelegramError):
                await status_msg.delete()
        raise
    except Exception as exc:
        logger.exception("Scheduled catalog backup failed")
        err_text = f"Scheduled backup failed: {common._short(exc)}"
        if status_msg is not None:
            await common.safe_edit(status_msg, err_text, final=True)
        else:
            with contextlib.suppress(TelegramError):
                await bot.send_message(chat_id=chat_id, text=err_text)
        return
    if status_msg is not None:
        with contextlib.suppress(TelegramError):
            await status_msg.delete()


async def scheduled_backup_loop(bot) -> None:
    """Periodically send catalog backups to the owner when BACKUP_INTERVAL_DAYS > 0."""
    interval_secs = max(int(config.BACKUP_INTERVAL_DAYS), 1) * 86400
    while True:
        await asyncio.sleep(interval_secs)
        if not config.ALLOWED_USERS:
            continue
        await _run_scheduled_backup_once(bot, config.ALLOWED_USERS[0])


@common.authorized
async def handle_import_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle uploaded library.json, .csv, .m3u, or .m3u8 files for diff-based import."""
    msg = update.message
    if not msg or not msg.document:
        return
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or chat.id != user.id:
        return

    doc = msg.document
    filename = doc.file_name or ""
    ext = os.path.splitext(filename)[1].lower()
    if ext not in catalog_backup.SUPPORTED_IMPORT_EXTS:
        return

    if doc.file_size and doc.file_size > _MAX_IMPORT_BYTES:
        await msg.reply_text("File is too large (max 10 MB).")
        return

    status_msg = await common.safe_send(msg, f"Analyzing {filename}…")
    try:
        tg_file = await doc.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
        items = catalog_backup.parse_import(filename, raw)
        diff = await asyncio.to_thread(catalog_backup.diff_against_library, items)
    except Exception as exc:
        await common.safe_edit(status_msg, f"Could not parse {filename}: {common._short(exc)}", final=True)
        return

    if diff.total == 0:
        await common.safe_edit(status_msg, f"No tracks or albums found in {filename}.", final=True)
        return

    lines = [
        f"<b>Import preview</b> · {reporting.esc(filename)}",
        "",
        f"<b>{diff.total}</b> total · <b>{len(diff.present)}</b> already in library · <b>{len(diff.missing)}</b> missing",
    ]
    if not diff.missing:
        lines.append("")
        lines.append("Everything is already in your library.")
        await common.safe_edit(status_msg, "\n".join(lines), final=True, parse_mode="HTML")
        return

    lines.append("")
    for item in diff.missing[:10]:
        lines.append(f"  {reporting.esc(item.label[:80])}")
    if len(diff.missing) > 10:
        lines.append(f"  +{len(diff.missing) - 10} more")

    token = uuid.uuid4().hex[:12]
    _store_pending(token, {
        "owner": user.id,
        "chat": chat.id,
        "filename": filename,
        "missing": diff.missing,
    })
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(f"Download missing ({len(diff.missing)})", callback_data=f"backup:import:{token}"),
        InlineKeyboardButton("Cancel", callback_data=f"backup:cancel:{token}"),
    ]])
    await common.safe_edit(status_msg, "\n".join(lines), final=True, parse_mode="HTML", reply_markup=markup)


async def _resolve_item_to_deezer(item: catalog_backup.ImportItem) -> tuple[str, str] | None:
    """Return ``(kind, deezer_id)`` for a missing ImportItem, or None if not found."""
    if item.kind == "album" and item.deezer_album_id:
        return ("album", item.deezer_album_id)
    query = f"{item.artist} {item.title}".strip()
    if not query:
        return None
    try:
        res = await metadata.search(query, album_limit=3, track_limit=3)
    except Exception:
        return None
    if item.kind == "album":
        albums = res.get("albums") or []
        return ("album", str(albums[0]["id"])) if albums else None
    tracks = res.get("tracks") or []
    return ("track", str(tracks[0]["id"])) if tracks else None


async def _run_import_queue(io: common.ChatIO, status_msg, filename: str, missing: list[catalog_backup.ImportItem]) -> None:
    queued = 0
    not_found = 0
    skipped = 0
    for item in missing:
        resolved = await _resolve_item_to_deezer(item)
        if resolved is None:
            not_found += 1
            continue
        kind, release_id = resolved
        ok = await downloads._prepare_download(io, kind, release_id, force=False)
        if not ok:
            skipped += 1
            continue
        coro = (
            downloads._download_album(io, release_id, force=False)
            if kind == "album"
            else downloads._download_track(io, release_id, force=False)
        )
        common._spawn_run(coro, io, f"import {kind} {release_id}")
        queued += 1

    lines = [
        f"<b>Import queued</b> · {reporting.esc(filename)}",
        f"<b>{queued}</b> queued · <b>{skipped}</b> skipped · <b>{not_found}</b> not found",
    ]
    await common.safe_edit(status_msg, "\n".join(lines), final=True, parse_mode="HTML")


@common.authorized
async def handle_backup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":", 2)
    if len(parts) != 3:
        return
    _prefix, action, token = parts
    pending = _pending_imports.get(token)
    if pending is None:
        await query.answer("Import preview expired.", show_alert=True)
        return
    if pending["owner"] != update.effective_user.id or pending["chat"] != update.effective_chat.id:
        await query.answer("Only the uploader can confirm this.", show_alert=True)
        return

    _pending_imports.pop(token, None)
    await query.answer()

    if action == "cancel":
        await common.safe_edit(query.message, "Import cancelled.", final=True)
        return

    if action == "import":
        status = await providers.check()
        if not status.ready:
            await common.safe_edit(
                query.message,
                f"{status.message}\nConfigure a download provider, then upload the file again.",
                final=True,
                reply_markup=common._provider_actions(),
            )
            return
        await common.safe_edit(
            query.message,
            f"Resolving {len(pending['missing'])} missing items…",
            final=False,
        )
        io = common.ChatIO(context.bot, update.effective_chat.id)
        common._spawn_background(
            _run_import_queue(io, query.message, pending["filename"], pending["missing"])
        )
