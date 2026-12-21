"""Telegram flow and weekly scheduler for Release Friday radar (/releases)."""

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
from flows import common, downloads
import providers
import radar
import reporting
import store

logger = logging.getLogger(__name__)

_ARTISTS_PAGE_SIZE = 8


def _artist_hash(artist_key: str) -> str:
    return hashlib.sha1(artist_key.encode("utf-8")).hexdigest()[:12]


def _cutoff_date_str() -> str:
    days = max(int(config.RADAR_LOOKBACK_DAYS), 1)
    return (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()


def _record_badge(record_type: str) -> str:
    rt = (record_type or "album").lower()
    if rt == "ep":
        return "EP"
    if rt == "single":
        return "Single"
    if rt == "compile":
        return "Compilation"
    return "Album"


def _short_label(artist: str, title: str, max_len: int = 34) -> str:
    full = f"{artist} — {title}"
    return full if len(full) <= max_len else full[: max_len - 1] + "…"


def render_digest(
    releases: list[dict],
    *,
    show_singles: bool = False,
    page: int = 0,
    header_note: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """Render a paginated Release Radar digest (5 items per page).

    Albums and EPs are shown first; singles are collapsed behind a toggle button.
    """
    primary, singles = radar.partition_releases(releases)
    active_list = singles if show_singles else primary
    page_items, clamped_page, total_pages = radar.paginate(
        active_list, page, radar.DIGEST_PAGE_SIZE
    )

    section_name = "Singles" if show_singles else "Albums &amp; EPs"
    lines = [f"<b>Release Radar</b> · {section_name}"]
    if header_note:
        lines.append(reporting.esc(header_note))
    lines.append(
        f"{len(primary)} album/EP{'s' if len(primary) != 1 else ''} · "
        f"{len(singles)} single{'s' if len(singles) != 1 else ''}"
    )

    rows: list[list[InlineKeyboardButton]] = []
    if not page_items:
        lines.append("")
        if show_singles:
            lines.append("No recent singles from followed artists.")
        elif singles:
            lines.append("No recent albums or EPs. Check singles below.")
        else:
            lines.append("No recent releases found for your library artists.")
    else:
        lines.append("")
        start_num = clamped_page * radar.DIGEST_PAGE_SIZE + 1
        for idx, rel in enumerate(page_items, start=start_num):
            badge = _record_badge(rel.get("record_type", "album"))
            rel_date = rel.get("release_date", "")
            lines.append(
                f"{idx}. <b>{reporting.esc(rel['artist_name'])}</b> — "
                f"{reporting.esc(rel['title'])} "
                f"<i>[{badge}]</i>"
                + (f" · {reporting.esc(rel_date)}" if rel_date else "")
            )
            btn_text = f"Download: {_short_label(rel['artist_name'], rel['title'])}"
            rows.append([
                InlineKeyboardButton(btn_text, callback_data=f"radar:dl:{rel['album_id']}"),
            ])

    # Toggle between Albums/EPs and Singles.
    mode_flag = "s" if show_singles else "a"
    if not show_singles and singles:
        rows.append([
            InlineKeyboardButton(f"Singles ({len(singles)})", callback_data="radar:page:s:0"),
        ])
    elif show_singles:
        rows.append([
            InlineKeyboardButton(f"Albums & EPs ({len(primary)})", callback_data="radar:page:a:0"),
        ])

    # Pagination controls when more than 1 page.
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if clamped_page > 0:
            nav.append(InlineKeyboardButton("Prev", callback_data=f"radar:page:{mode_flag}:{clamped_page - 1}"))
        nav.append(InlineKeyboardButton(f"{clamped_page + 1}/{total_pages}", callback_data="radar:noop"))
        if clamped_page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Next", callback_data=f"radar:page:{mode_flag}:{clamped_page + 1}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton("Refresh", callback_data="radar:refresh"),
        InlineKeyboardButton("Artists", callback_data="radar:artists:0"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_artists_menu(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    """Render paginated artist subscription/mute list."""
    artists = store.list_radar_artists(include_muted=True, verified_only=True)
    page_items, clamped_page, total_pages = radar.paginate(artists, page, _ARTISTS_PAGE_SIZE)

    muted_count = sum(1 for a in artists if a["muted"])
    lines = [
        "<b>Release Radar · Artists</b>",
        f"{len(artists)} tracked · {muted_count} muted",
        "",
        "Tap an artist to mute or unmute release alerts.",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    for a in page_items:
        state = "Muted" if a["muted"] else "Active"
        label = a["deezer_artist_name"] or a["display_name"]
        short = label if len(label) <= 28 else label[:27] + "…"
        h = _artist_hash(a["artist_key"])
        rows.append([
            InlineKeyboardButton(
                f"{short} · {state}",
                callback_data=f"radar:mute:{clamped_page}:{h}",
            ),
        ])

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if clamped_page > 0:
            nav.append(InlineKeyboardButton("Prev", callback_data=f"radar:artists:{clamped_page - 1}"))
        nav.append(InlineKeyboardButton(f"{clamped_page + 1}/{total_pages}", callback_data="radar:noop"))
        if clamped_page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Next", callback_data=f"radar:artists:{clamped_page + 1}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton("Back to releases", callback_data="radar:page:a:0"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _make_progress_cb(status_msg):
    last_edit = 0.0

    async def _cb(stage: str, done: int, total: int) -> None:
        nonlocal last_edit
        now = time.monotonic()
        if done < total and (now - last_edit) < 3.0:
            return
        last_edit = now
        label = "Binding library artists" if stage == "bind" else "Checking Deezer releases"
        await common.safe_edit(status_msg, f"{label}: {done}/{total}…")

    return _cb


@common.authorized
async def cmd_releases(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the Release Friday radar digest (auto-syncing on first use)."""
    msg = getattr(update, "effective_message", None) or update.message
    if not store.list_radar_artists():
        status_msg = await common.safe_send(msg, "Scanning library artists and checking Deezer…")
        try:
            check = await radar.check_new_releases(on_progress=_make_progress_cb(status_msg))
        except Exception as exc:
            logger.exception("Initial radar check failed")
            await common.safe_edit(status_msg, f"Release check failed: {common._short(exc)}", final=True)
            return
        releases = store.list_radar_releases(since_date=_cutoff_date_str())
        note = f"Synced {check.artists_checked} artists."
        text, markup = render_digest(releases, show_singles=False, page=0, header_note=note)
        await common.safe_edit(status_msg, text, final=True, parse_mode="HTML", reply_markup=markup)
        return

    releases = store.list_radar_releases(since_date=_cutoff_date_str())
    text, markup = render_digest(releases, show_singles=False, page=0)
    await msg.reply_text(text, parse_mode="HTML", reply_markup=markup)


@common.authorized
async def handle_radar_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":")
    if len(parts) < 2 or parts[0] != "radar":
        return
    action = parts[1]

    if action == "noop":
        await query.answer()
        return

    if action == "page" and len(parts) == 4:
        await query.answer()
        show_singles = parts[2] == "s"
        page = int(parts[3]) if parts[3].isdigit() else 0
        releases = store.list_radar_releases(since_date=_cutoff_date_str())
        text, markup = render_digest(releases, show_singles=show_singles, page=page)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action == "refresh":
        await query.answer("Refreshing…")
        with contextlib.suppress(TelegramError):
            await query.edit_message_text("Checking Deezer for new releases…")
        try:
            check = await radar.check_new_releases(retry_unverified=True, on_progress=_make_progress_cb(query.message))
        except Exception as exc:
            logger.exception("Manual radar refresh failed")
            with contextlib.suppress(TelegramError):
                await query.edit_message_text(f"Release check failed: {common._short(exc)}")
            return
        releases = store.list_radar_releases(since_date=_cutoff_date_str())
        note = f"Checked {check.artists_checked} artists · {len(check.new_releases)} new."
        text, markup = render_digest(releases, show_singles=False, page=0, header_note=note)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action == "artists" and len(parts) == 3:
        await query.answer()
        page = int(parts[2]) if parts[2].isdigit() else 0
        text, markup = render_artists_menu(page)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action == "mute" and len(parts) == 4:
        page = int(parts[2]) if parts[2].isdigit() else 0
        target_hash = parts[3]
        matched = next(
            (a for a in store.list_radar_artists(include_muted=True, verified_only=True)
             if _artist_hash(a["artist_key"]) == target_hash),
            None,
        )
        if matched is None:
            await query.answer("Artist not found.", show_alert=False)
            return
        new_muted = store.toggle_artist_muted(matched["artist_key"])
        await query.answer("Muted" if new_muted else "Unmuted")
        text, markup = render_artists_menu(page)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action == "dl" and len(parts) == 3:
        album_id = parts[2]
        await query.answer()
        status = await providers.check()
        chat_id = query.message.chat_id if query.message else update.effective_chat.id
        io = common.ChatIO(context.bot, chat_id)
        if not status.ready:
            await io.reply_text(
                f"{status.message}\n"
                "Choose a download provider or import files manually.",
                reply_markup=common._provider_actions(),
            )
            return
        if not await downloads._prepare_download(io, "album", album_id):
            return
        common._spawn_run(
            downloads._run_album(io, album_id),
            io,
            f"radar album {album_id}",
        )
        return


async def deliver_weekly_digest(bot, chat_id: int) -> int:
    """Run a radar check and deliver undelivered releases to ``chat_id``.

    Returns the number of releases delivered.
    """
    await radar.check_new_releases()
    undelivered = store.list_radar_releases(
        since_date=_cutoff_date_str(),
        include_muted=False,
        undelivered_only=True,
    )
    if not undelivered:
        return 0
    text, markup = render_digest(
        undelivered,
        show_singles=False,
        page=0,
        header_note="Weekly Release Friday digest",
    )
    await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup)
    store.mark_releases_delivered([r["album_id"] for r in undelivered])
    return len(undelivered)


async def scheduled_radar_loop(bot) -> None:
    """Run Release Friday checks every Friday at RADAR_CHECK_HOUR_UTC."""
    while True:
        wait_secs = radar.seconds_until_next_friday()
        await asyncio.sleep(wait_secs)
        if not config.ALLOWED_USERS or not config.RADAR_ENABLED:
            continue
        try:
            async with common.track_background_job("radar"):
                await deliver_weekly_digest(bot, config.ALLOWED_USERS[0])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Scheduled Release Friday radar check failed")
            with contextlib.suppress(TelegramError):
                await bot.send_message(
                    chat_id=config.ALLOWED_USERS[0],
                    text=f"Scheduled release check failed: {common._short(exc)}",
                )
