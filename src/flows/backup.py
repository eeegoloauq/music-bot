"""Telegram handlers for catalog backup export, scheduled backups, and universal import."""

import asyncio
from collections import OrderedDict
import contextlib
from io import BytesIO
import logging
import os
import re
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import catalog_backup
import config
from flows import common, downloads
import metadata
from metadata import deezer, resolver
import navidrome
import navidrome_index
import providers
import reporting

logger = logging.getLogger(__name__)

_MAX_IMPORT_BYTES = 10 * 1024 * 1024  # 10 MB
_MAX_PENDING_IMPORTS = 50
_DEEZER_PLAYLIST_URL_RE = re.compile(
    r"https?://(?:www\.)?deezer\.com/(?:[a-z]{2}/)?playlist/(\d+)",
    re.IGNORECASE,
)


def parse_deezer_playlist_id(url: str) -> str | None:
    m = _DEEZER_PLAYLIST_URL_RE.search(url or "")
    return m.group(1) if m else None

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
            downloads._run_album(io, release_id, force=False)
            if kind == "album"
            else downloads._run_track(io, release_id, force=False)
        )
        common._spawn_run(coro, io, f"import {kind} {release_id}")
        queued += 1

    lines = [
        f"<b>Import queued</b> · {reporting.esc(filename)}",
        f"<b>{queued}</b> queued · <b>{skipped}</b> skipped · <b>{not_found}</b> not found",
    ]
    await common.safe_edit(status_msg, "\n".join(lines), final=True, parse_mode="HTML")


def _match_song_ids_from_index(
    items: list[catalog_backup.ImportItem],
    rows: list[dict],
) -> tuple[list[str], int]:
    """Match ImportItems against rows loaded from ``navidrome.db``."""
    by_isrc: dict[str, str] = {}
    by_artist_title: dict[tuple[str, str], str] = {}
    by_title: dict[str, str] = {}

    for row in rows:
        sid = row.get("id") or ""
        if not sid:
            continue
        isrc = (row.get("isrc") or "").upper()
        if isrc and isrc not in by_isrc:
            by_isrc[isrc] = sid
        norm_title = catalog_backup._norm(row.get("title") or "")
        if not norm_title:
            continue
        if norm_title not in by_title:
            by_title[norm_title] = sid
        for artist_field in (row.get("artist") or "", row.get("album_artist") or ""):
            norm_artist = catalog_backup._norm(artist_field)
            if norm_artist:
                key = (norm_artist, norm_title)
                if key not in by_artist_title:
                    by_artist_title[key] = sid

    song_ids: list[str] = []
    seen: set[str] = set()
    unmatched = 0
    for item in items:
        sid = ""
        if item.isrc:
            sid = by_isrc.get(item.isrc.upper(), "")
        if not sid:
            want_title = catalog_backup._norm(item.title)
            want_artist = catalog_backup._norm(item.artist)
            if want_title and want_artist:
                sid = by_artist_title.get((want_artist, want_title), "")
            if not sid and want_title:
                sid = by_title.get(want_title, "")
        if not sid:
            unmatched += 1
            continue
        if sid not in seen:
            seen.add(sid)
            song_ids.append(sid)
    return song_ids, unmatched


async def _resolve_song_ids_in_navidrome(
    items: list[catalog_backup.ImportItem],
) -> tuple[list[str], int]:
    """Match playlist ImportItems to Navidrome song IDs, preserving order."""
    indexed = await asyncio.to_thread(navidrome_index.list_media_files)
    if indexed is not None:
        return _match_song_ids_from_index(items, indexed)

    song_ids: list[str] = []
    seen: set[str] = set()
    unmatched = 0
    for item in items:
        query = f"{item.artist} {item.title}".strip()
        if not query:
            unmatched += 1
            continue
        try:
            res = await navidrome.search(query, album_count=0, song_count=5)
        except Exception:
            unmatched += 1
            continue
        songs = res.get("song") or []
        if isinstance(songs, dict):
            songs = [songs]
        want_artist = catalog_backup._norm(item.artist)
        want_title = catalog_backup._norm(item.title)
        match = None
        for song in songs:
            s_title = catalog_backup._norm(song.get("title") or "")
            s_artist = catalog_backup._norm(song.get("artist") or "")
            if s_title == want_title and (not want_artist or s_artist == want_artist):
                match = song
                break
        if match is None and songs:
            for song in songs:
                if catalog_backup._norm(song.get("title") or "") == want_title:
                    match = song
                    break
        sid = str(match.get("id") or "") if match else ""
        if not sid:
            unmatched += 1
            continue
        if sid not in seen:
            seen.add(sid)
            song_ids.append(sid)
    return song_ids, unmatched


async def _create_playlist_from_items(
    status_msg,
    name: str,
    items: list[catalog_backup.ImportItem],
    *,
    header: str = "",
) -> None:
    if not (config.NAVI_LOGIN and config.NAVI_PASS):
        await common.safe_edit(
            status_msg,
            f"{header}\nNavidrome is not configured — skipping playlist creation.".strip(),
            final=True,
            parse_mode="HTML",
        )
        return
    await common.safe_edit(
        status_msg,
        f"Matching {len(items)} tracks in Navidrome for <b>{reporting.esc(name)}</b>…",
        final=False,
        parse_mode="HTML",
    )
    song_ids, unmatched = await _resolve_song_ids_in_navidrome(items)
    if not song_ids:
        await common.safe_edit(
            status_msg,
            f"No tracks from <b>{reporting.esc(name)}</b> were found in Navidrome.",
            final=True,
            parse_mode="HTML",
        )
        return
    try:
        await navidrome.create_or_replace_playlist(name, song_ids)
    except Exception as exc:
        logger.exception("Failed to create playlist %s", name)
        await common.safe_edit(
            status_msg,
            f"Could not save playlist <b>{reporting.esc(name)}</b>: {reporting.esc(common._short(exc))}",
            final=True,
            parse_mode="HTML",
        )
        return
    lines = []
    if header:
        lines.append(header)
    lines.append(
        f"Playlist <b>{reporting.esc(name)}</b> saved: "
        f"<b>{len(song_ids)}</b>/{len(items)} tracks matched"
        + (f" ({unmatched} unmatched)" if unmatched else "")
    )
    await common.safe_edit(status_msg, "\n".join(lines), final=True, parse_mode="HTML")


async def _run_playlist_import_and_create(
    io: common.ChatIO,
    status_msg,
    name: str,
    items: list[catalog_backup.ImportItem],
    missing: list[catalog_backup.ImportItem],
) -> None:
    done = 0
    failed = 0
    not_found = 0
    async with common.track_background_job("playlist"):
        for idx, item in enumerate(missing, start=1):
            track_id = item.deezer_track_id
            if not track_id:
                resolved = await _resolve_item_to_deezer(item)
                track_id = resolved[1] if resolved and resolved[0] == "track" else ""
            if not track_id:
                not_found += 1
                continue
            await common.safe_edit(
                status_msg,
                f"<b>{reporting.esc(name)}</b>\n"
                f"Downloading track {idx}/{len(missing)}: {reporting.esc(item.label[:70])}",
                final=False,
                parse_mode="HTML",
            )
            try:
                await downloads._run_track(io, track_id, force=False)
                done += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Playlist track failed (%s): %s", item.label, exc)
                failed += 1

        if config.NAVI_LOGIN and config.NAVI_PASS and done > 0:
            await common.safe_edit(
                status_msg,
                f"Scanning Navidrome for <b>{reporting.esc(name)}</b>…",
                final=False,
                parse_mode="HTML",
            )
            with contextlib.suppress(Exception):
                await navidrome.start_scan()
                await navidrome.wait_for_scan()

        header = (
            f"Downloaded <b>{done}</b>/{len(missing)} missing tracks"
            + (f" · {failed} failed" if failed else "")
            + (f" · {not_found} not found" if not_found else "")
        )
        await _create_playlist_from_items(status_msg, name, items, header=header)


async def handle_playlist_url(update: Update, url: str) -> bool:
    """Handle a pasted Deezer or Spotify playlist URL. Returns True if it matched."""
    deezer_pid = parse_deezer_playlist_id(url)
    spotify_pid = None if deezer_pid else resolver.parse_spotify_playlist_id(url)
    if not deezer_pid and not spotify_pid:
        return False
    msg = update.message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return True

    status_msg = await common.safe_send(msg, "Fetching playlist…")
    try:
        if deezer_pid:
            pl = await deezer.get_playlist(deezer_pid)
        else:
            pl = await resolver.fetch_spotify_playlist(url)
            if pl is None:
                raise RuntimeError("Playlist not found")
    except Exception as exc:
        await common.safe_edit(
            status_msg,
            f"Could not fetch playlist: {common._short(exc)}",
            final=True,
        )
        return True

    name = pl["title"]
    items = [
        catalog_backup.ImportItem(
            kind="track",
            artist=t["artist"],
            title=t["title"],
            album=t["album"],
            isrc=t["isrc"],
            deezer_track_id=t["id"],
        )
        for t in pl["tracks"]
    ]
    if not items:
        await common.safe_edit(status_msg, f"Playlist <b>{reporting.esc(name)}</b> is empty.",
                               final=True, parse_mode="HTML")
        return True

    diff = await asyncio.to_thread(catalog_backup.diff_against_library, items)
    token = uuid.uuid4().hex[:12]
    _store_pending(token, {
        "owner": user.id,
        "chat": chat.id,
        "filename": name,
        "playlist_name": name,
        "items": items,
        "missing": diff.missing,
    })

    lines = [
        f"<b>Playlist</b> · {reporting.esc(name)}",
        f"<b>{diff.total}</b> tracks · <b>{len(diff.present)}</b> in library · <b>{len(diff.missing)}</b> missing",
    ]
    if pl.get("truncated"):
        lines.append("<i>Spotify embed returns up to 100 tracks; export CSV for larger playlists.</i>")
    if diff.missing:
        lines.append("")
        for item in diff.missing[:10]:
            lines.append(f"  {reporting.esc(item.label[:80])}")
        if len(diff.missing) > 10:
            lines.append(f"  +{len(diff.missing) - 10} more")

    rows: list[list[InlineKeyboardButton]] = []
    if diff.missing:
        rows.append([InlineKeyboardButton(
            f"Download & create playlist ({len(diff.missing)})",
            callback_data=f"backup:pldl:{token}",
        )])
    if diff.present and config.NAVI_LOGIN and config.NAVI_PASS:
        label = (
            "Create playlist in Navidrome"
            if not diff.missing
            else f"Create from existing ({len(diff.present)})"
        )
        rows.append([InlineKeyboardButton(label, callback_data=f"backup:plonly:{token}")])
    rows.append([InlineKeyboardButton("Cancel", callback_data=f"backup:cancel:{token}")])

    await common.safe_edit(
        status_msg,
        "\n".join(lines),
        final=True,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(rows),
    )
    return True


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

    if action == "plonly":
        await common.safe_edit(query.message, "Preparing playlist…", final=False)
        common._spawn_background(
            _create_playlist_from_items(
                query.message, pending["playlist_name"], pending["items"],
            )
        )
        return

    if action == "pldl":
        status = await providers.check()
        if not status.ready:
            await common.safe_edit(
                query.message,
                f"{status.message}\nConfigure a download provider to fetch missing tracks.",
                final=True,
                reply_markup=common._provider_actions(),
            )
            return
        await common.safe_edit(
            query.message,
            f"Starting playlist import for <b>{reporting.esc(pending['playlist_name'])}</b>…",
            final=False,
            parse_mode="HTML",
        )
        io = common.ChatIO(context.bot, update.effective_chat.id)
        common._spawn_background(
            _run_playlist_import_and_create(
                io,
                query.message,
                pending["playlist_name"],
                pending["items"],
                pending["missing"],
            )
        )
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
