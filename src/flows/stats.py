"""Telegram flow for /stats, Rewind PNG cards, and Rewind playlist creation."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import io
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import analytics
import config
from flows import common, library_actions
import navidrome
import reporting
import rewind_cards
import store

logger = logging.getLogger(__name__)


def _playlist_name_for_report(report: analytics.ListeningReport) -> str:
    if report.period_key.startswith("year:"):
        return f"Rewind {report.short_year}"
    if report.period_key == "week":
        return "Rewind Week"
    if report.period_key == "month":
        return "Rewind Month"
    return "Rewind All Time"


def format_stats_html(
    lib_stats: dict,
    report: analytics.ListeningReport | None,
    *,
    db_configured: bool,
) -> str:
    """Format combined library + listening stats summary as Telegram HTML."""
    size_gb = lib_stats["bytes"] / (1024 ** 3)
    lib_line = (
        f"<b>Library</b> · {lib_stats['artists']} artists · "
        f"{lib_stats['albums']} albums · {lib_stats['tracks']} tracks · {size_gb:.1f} GB"
    )

    if not db_configured:
        return (
            f"{lib_line}\n\n"
            "<i>Listening stats &amp; Rewind cards require mounting "
            "<code>NAVIDROME_DB_PATH</code> read-only.</i>"
        )

    if report is None or report.total_plays == 0:
        label = reporting.esc(report.period_label if report else "Listening")
        return f"{lib_line}\n\n<b>{label}</b>\nNo scrobbles recorded in this period."

    gb_str = f"{report.streamed_gb:.1f}" if report.streamed_gb < 100 else f"{report.streamed_gb:.0f}"
    lines = [
        f"<b>{reporting.esc(report.period_label)}</b>",
        (
            f"{report.total_minutes:,} min ({report.total_hours:,} h) · "
            f"{report.total_plays:,} plays"
        ),
        (
            f"{report.unique_artists:,} artists · {report.unique_albums:,} albums · "
            f"{report.unique_tracks:,} tracks"
        ),
        (
            f"{gb_str} GB streamed · {report.lossless_pct}% Lossless · "
            f"{report.longest_streak_days}-day streak"
        ),
    ]

    if report.top_artists:
        lines.append("")
        lines.append("<b>Top Artists</b>")
        for a in report.top_artists[:5]:
            lines.append(
                f"• {reporting.esc(a.name)}: {a.minutes:,} min ({a.plays:,} plays)"
            )

    if report.top_albums:
        lines.append("")
        lines.append("<b>Top Albums</b>")
        for al in report.top_albums[:3]:
            lines.append(
                f"• {reporting.esc(al.title)} · {reporting.esc(al.artist)} ({al.plays:,})"
            )

    if report.top_tracks:
        lines.append("")
        lines.append("<b>Top Songs</b>")
        for tr in report.top_tracks[:3]:
            lines.append(
                f"• {reporting.esc(tr.title)} · {reporting.esc(tr.artist)} ({tr.plays:,})"
            )

    if report.top_genres:
        genres_str = ", ".join(reporting.esc(g.name) for g in report.top_genres[:5])
        lines.append("")
        lines.append(f"<b>Genres:</b> {genres_str}")

    lines.append("")
    lines.append(lib_line)
    return "\n".join(lines)


def _stats_markup(
    period_key: str,
    years: list[int],
    *,
    has_plays: bool,
    has_playlist_tracks: bool,
    from_settings: bool = False,
) -> InlineKeyboardMarkup:
    b = InlineKeyboardButton
    origin = "s" if from_settings else "c"
    cur_year = years[0] if years else datetime.now().year
    active_year = (
        int(period_key.split(":", 1)[1])
        if period_key.startswith("year:")
        else cur_year
    )

    def _lbl(text: str, active: bool) -> str:
        return f"• {text}" if active else text

    rows: list[list[InlineKeyboardButton]] = []
    if analytics.is_configured():
        rows.append([
            b(_lbl("Week", period_key == "week"), callback_data=f"stats:p:week:{origin}"),
            b(_lbl("Month", period_key == "month"), callback_data=f"stats:p:month:{origin}"),
            b(
                _lbl(str(active_year), period_key.startswith("year:")),
                callback_data=f"stats:p:year:{active_year}:{origin}",
            ),
            b(_lbl("All Time", period_key == "all"), callback_data=f"stats:p:all:{origin}"),
        ])
        if len(years) > 1:
            year_row = [
                b(
                    _lbl(str(y), period_key == f"year:{y}"),
                    callback_data=f"stats:p:year:{y}:{origin}",
                )
                for y in years[:5]
            ]
            rows.append(year_row)

        if has_plays:
            action_row = [
                b("Generate Rewind cards", callback_data=f"stats:cards:{period_key}"),
            ]
            if has_playlist_tracks and config.NAVI_LOGIN and config.NAVI_PASS:
                pl_label = (
                    f"Create Rewind {active_year} playlist"
                    if period_key.startswith("year:")
                    else "Create Rewind playlist"
                )
                action_row.append(
                    b(pl_label, callback_data=f"stats:pl:{period_key}")
                )
            rows.append(action_row)

    footer: list[InlineKeyboardButton] = []
    if from_settings:
        footer.append(b("Back", callback_data="settings:library"))
    if analytics.is_configured():
        footer.append(b("Refresh", callback_data=f"stats:p:{period_key}:{origin}"))
    if footer:
        rows.append(footer)

    return InlineKeyboardMarkup(rows)


async def _load_stats_view(
    period_key: str,
    *,
    from_settings: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    lib_stats = await asyncio.to_thread(library_actions._collect_stats)
    db_ok = analytics.is_configured()
    years: list[int] = []
    report: analytics.ListeningReport | None = None
    effective_period = period_key

    if db_ok:
        try:
            years = await asyncio.to_thread(analytics.available_years)
            if effective_period == "year":
                target_year = years[0] if years else datetime.now().year
                effective_period = f"year:{target_year}"
            report = await asyncio.to_thread(analytics.build_report, effective_period)
        except Exception as exc:
            logger.warning("Failed to build listening report: %s", exc)
            db_ok = False

    text = format_stats_html(lib_stats, report, db_configured=db_ok)
    markup = _stats_markup(
        effective_period,
        years,
        has_plays=bool(report and report.total_plays > 0),
        has_playlist_tracks=bool(report and report.playlist_song_ids),
        from_settings=from_settings,
    )
    return text, markup


@common.authorized
async def cmd_stats(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    from_settings: bool = False,
) -> None:
    text, markup = await _load_stats_view("year", from_settings=from_settings)
    if update.callback_query and update.callback_query.message:
        with contextlib.suppress(TelegramError):
            await update.callback_query.edit_message_text(
                text, parse_mode="HTML", reply_markup=markup
            )
    elif update.message:
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


@common.authorized
async def handle_stats_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":")
    if len(parts) < 3 or parts[0] != "stats":
        await query.answer()
        return

    action = parts[1]

    # stats:p:<period>[:<year>]:<origin>
    if action == "p":
        origin = parts[-1]
        from_settings = origin == "s"
        period_key = ":".join(parts[2:-1])
        await query.answer()
        text, markup = await _load_stats_view(period_key, from_settings=from_settings)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    # stats:cards:<period>[:<year>]
    if action == "cards":
        period_key = ":".join(parts[2:])
        if not analytics.is_configured():
            await query.answer("NAVIDROME_DB_PATH is not configured.", show_alert=True)
            return
        await query.answer("Rendering Rewind cards...")
        chat_id = query.message.chat_id if query.message else update.effective_chat.id
        status_msg = await context.bot.send_message(
            chat_id, "Rendering Rewind cards..."
        )
        try:
            report = await asyncio.to_thread(analytics.build_report, period_key)
            if report.total_plays == 0:
                await common.safe_edit(status_msg, "No scrobbles found for this period.", final=True)
                return
            cards = await rewind_cards.render_rewind_cards(report)
            if len(cards) == 1:
                fname, png = cards[0]
                bio = io.BytesIO(png)
                bio.name = fname
                await context.bot.send_photo(
                    chat_id,
                    photo=bio,
                    caption=report.period_label,
                )
            else:
                media = []
                for idx, (fname, png) in enumerate(cards):
                    bio = io.BytesIO(png)
                    bio.name = fname
                    media.append(
                        InputMediaPhoto(
                            media=bio,
                            caption=report.period_label if idx == 0 else None,
                        )
                    )
                await context.bot.send_media_group(chat_id, media=media)
            with contextlib.suppress(TelegramError):
                await status_msg.delete()
        except Exception as exc:
            logger.exception("Rewind card rendering failed")
            await common.safe_edit(
                status_msg,
                f"✖ Failed to render Rewind cards: {common._short(exc)}",
                final=True,
            )
        return

    # stats:pl:<period>[:<year>]
    if action == "pl":
        period_key = ":".join(parts[2:])
        if not analytics.is_configured():
            await query.answer("NAVIDROME_DB_PATH is not configured.", show_alert=True)
            return
        if not config.NAVI_LOGIN or not config.NAVI_PASS:
            await query.answer("Navidrome credentials not configured.", show_alert=True)
            return
        await query.answer("Building playlist...")
        try:
            report = await asyncio.to_thread(analytics.build_report, period_key)
            if not report.playlist_song_ids:
                await query.message.reply_text("No tracks found for this period.")
                return
            name = _playlist_name_for_report(report)
            res = await navidrome.create_or_replace_playlist(name, report.playlist_song_ids)
            verb = "Created" if res["created"] else "Updated"
            await query.message.reply_text(
                f"✓ {verb} Navidrome playlist <b>{reporting.esc(name)}</b> "
                f"({res['song_count']} tracks).",
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.exception("Rewind playlist creation failed")
            await query.message.reply_text(
                f"✖ Playlist creation failed: {common._short(exc)}"
            )
        return

    await query.answer()


async def maybe_send_yearly_rewind(bot, *, now: datetime | None = None) -> bool:
    """Deliver the current year'''s Rewind album once in December when enough plays exist."""
    if not config.REWIND_AUTO_ENABLED or not config.ALLOWED_USERS or not analytics.is_configured():
        return False
    cur = now or datetime.now(timezone.utc)
    if cur.month != 12:
        return False
    year_str = str(cur.year)
    if store.get_kv("last_auto_rewind_year") == year_str:
        return False
    report = await asyncio.to_thread(analytics.build_report, f"year:{cur.year}")
    if report.total_plays < config.REWIND_AUTO_MIN_PLAYS:
        return False
    cards = await rewind_cards.render_rewind_cards(report)
    if not cards:
        return False
    chat_id = config.ALLOWED_USERS[0]
    media = [
        InputMediaPhoto(media=data, caption=f"{report.period_label} is ready!" if idx == 0 else None)
        for idx, (_fname, data) in enumerate(cards)
    ]
    await bot.send_media_group(chat_id=chat_id, media=media)
    store.set_kv("last_auto_rewind_year", year_str)
    return True


async def scheduled_rewind_loop(bot) -> None:
    """Check periodically in December whether the yearly Rewind should be delivered."""
    await asyncio.sleep(60)
    while True:
        try:
            async with common.track_background_job("rewind"):
                await maybe_send_yearly_rewind(bot)
        except Exception as exc:
            logger.exception("Scheduled yearly Rewind check failed")
            if config.ALLOWED_USERS:
                with contextlib.suppress(TelegramError):
                    await bot.send_message(
                        chat_id=config.ALLOWED_USERS[0],
                        text=f"Scheduled Rewind check failed: {common._short(exc)}",
                    )
        await asyncio.sleep(6 * 3600)
