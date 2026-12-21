"""Telegram input parsing, commands, and flow dispatch."""

import asyncio
import contextlib
import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from flows import (
    backup,
    catalog,
    common,
    downloads,
    hygiene as hygiene_flow,
    library_actions,
    radar as radar_flow,
    recommendations as rec_flow,
    retag,
    soulseek_chat,
    stats as stats_flow,
    uploads as upload_flow,
    wishlist,
)
from inline import _DELETE_PREFIX
import config
import navidrome
import providers

logger = logging.getLogger(__name__)


_FORCE_RE = re.compile(r"\b(re|force|redownload)\b", re.IGNORECASE)


_MUSIC_LINK_RE = re.compile(
    r"https?://(?:"
    r"(?:listen\.|www\.)?tidal\.com"
    r"|open\.spotify\.com|spotify\.link"
    r"|music\.apple\.com"
    r"|(?:www\.)?deezer\.com"
    r"|(?:music\.|www\.|m\.)?youtube\.com|youtu\.be"
    r"|(?:www\.)?song\.link|(?:www\.)?odesli\.co|(?:www\.)?album\.link"
    r"|soundcloud\.com"
    r"|music\.amazon\.com"
    r"|(?:www\.)?shazam\.com"
    r")/\S+",
    re.IGNORECASE,
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else None
    if user_id not in config.ALLOWED_USERS:
        await update.message.reply_text(
            "This is a private bot for managing a Navidrome music library.\n\n"
            f"Your user ID: <code>{user_id}</code>\n\n"
            "If you're the server admin, add this ID to <b>ALLOWED_USERS</b> "
            "in your bot configuration.\n\n"
            '<a href="https://github.com/eeegoloauq/music-bot">GitHub</a>',
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        logger.info("Unauthorized /start from user %s", user_id)
        return
    # Deep-link from inline help button: /start help
    if context.args and context.args[0] == "help":
        return await cmd_help(update, context)
    bot_me = await context.bot.get_me()
    msg = await update.message.reply_text(
        "Paste a music link to download (add <b>re</b> to force).\n"
        f"Type <code>@{bot_me.username}</code> in any chat for inline mode, or /help.",
        parse_mode="HTML",
        reply_markup=_chat_shortcuts(update),
    )
    # Pinned, the shortcut buttons stay one tap away at the top of the chat.
    # Only once: every pin also posts a "pinned" service line.
    with contextlib.suppress(TelegramError):
        pinned = (await context.bot.get_chat(msg.chat_id)).pinned_message
        if not (pinned and pinned.from_user and pinned.from_user.id == context.bot.id):
            await msg.pin(disable_notification=True)


def _inline_shortcuts() -> InlineKeyboardMarkup:
    """Compact inline mode shortcuts — one clean row of three."""
    b = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [b("Search", switch_inline_query_current_chat=""),
         b("Share audio", switch_inline_query=""),
         b("Delete", switch_inline_query_current_chat="del ")],
    ])


def _chat_shortcuts(update: Update) -> InlineKeyboardMarkup:
    rows = list(_inline_shortcuts().inline_keyboard)
    extra = []
    if config.UPLOAD_WEB_URL:
        extra.append(common._import_button())
    if extra:
        rows.append(extra)
    return InlineKeyboardMarkup(rows)


def _help_text(bot_username: str) -> str:
    return (
        "<b>Links</b>\n"
        "Paste any music URL (add <code>re</code> to force).\n\n"
        f"<b>Inline</b> (<code>@{bot_username} …</code>)\n"
        "<code>(empty)</code>: now playing: audio, share, lyrics\n"
        "<code>s …</code>: share audio or link from library\n"
        "<code>del …</code>: delete track or album\n"
        "<code>query</code>: search Deezer to download\n\n"
        "<b>Menu</b>\n"
        "/tools: library tools (discover, hygiene, retag, backup)\n"
        "/stats: listening stats &amp; Rewind\n"
        "/releases: new releases\n"
        "/settings: providers &amp; status\n"
        "/help: commands &amp; inline guide\n\n"
        "<b>Shortcuts</b>\n"
        "/discover · /ask · /status · /scan · /cleanup · /retag · /maintain · /backup · /provider"
    )


@common.authorized
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_me = await context.bot.get_me()
    await update.message.reply_text(_help_text(bot_me.username), parse_mode="HTML")


async def _status_summary_html() -> str:
    runs = list(common._active_runs.values())
    if runs:
        kinds = ", ".join(r.kind for r in runs)
        runs_line = f"{len(runs)} active ({kinds})"
    else:
        runs_line = "idle"

    prov = await providers.check()
    cooldown = providers.search_cooldown_remaining()
    prov_line = prov.state
    if cooldown >= 1:
        prov_line += f" (search cooldown {int(cooldown)}s)"

    if not config.NAVI_LOGIN or not config.NAVI_PASS:
        navi_line = "not configured"
    else:
        try:
            scan = await navidrome.get_scan_status()
            if scan.get("scanning"):
                cnt = scan.get("count")
                navi_line = f"scanning ({cnt} tracks)" if isinstance(cnt, int) else "scanning"
            else:
                navi_line = "ok"
        except navidrome.NavidromeAuthError:
            navi_line = "auth error"
        except Exception:
            navi_line = "unreachable"

    return "\n".join([
        f"<b>Downloads:</b> {runs_line}",
        f"<b>Tasks:</b> {common.format_background_jobs_summary()}",
        f"<b>Soulseek:</b> {prov_line}",
        f"<b>Navidrome:</b> {navi_line}",
    ])


def _format_provider_details(info: providers.ProviderDetails) -> tuple[str, InlineKeyboardMarkup]:
    lines = [
        f"<b>Providers</b> · {info.status.state}",
        f"<b>Backend:</b> {info.provider_name}",
        f"<b>Fallback:</b> {info.fallback_mode}",
    ]
    if info.status.ready:
        if info.shared_files is not None:
            dirs_part = f" across {info.shared_dirs} folders" if info.shared_dirs is not None else ""
            lines.append(f"<b>Shares:</b> {info.shared_files} files{dirs_part}")
        else:
            lines.append(f"<b>Share rescan:</b> {'enabled' if info.sharing_enabled else 'disabled'}")
        if info.active_downloads is not None or info.active_uploads is not None:
            dl = info.active_downloads if info.active_downloads is not None else "?"
            ul = info.active_uploads if info.active_uploads is not None else "?"
            lines.append(f"<b>Active transfers:</b> {dl} down · {ul} up")
        if info.search_cooldown_secs >= 1:
            lines.append(f"<b>Search cooldown:</b> {int(info.search_cooldown_secs)}s")
    else:
        lines.append("")
        lines.append(info.status.message)
        if info.status.state == "disabled":
            lines.append(
                "Music Bot works standalone with local uploads. To enable Soulseek downloads, "
                f'follow the <a href="{common._PROVIDER_GUIDE}">provider setup guide</a>.'
            )
        elif info.status.state == "misconfigured":
            lines.append(
                f'Check your provider configuration in the <a href="{common._PROVIDER_GUIDE}">setup guide</a>.'
            )

    rows = []
    if info.status.ready:
        if providers.configured():
            rows.append([InlineKeyboardButton("Soulseek PMs", callback_data="settings:chat")])
        if info.sharing_enabled:
            rows.append([InlineKeyboardButton("Rescan shares", callback_data="settings:sharescan")])
    else:
        rows.append([
            common._import_button(),
            InlineKeyboardButton("Setup docs", url=common._PROVIDER_GUIDE),
        ])
    rows.append([
        InlineKeyboardButton("Back", callback_data="settings:home"),
        InlineKeyboardButton("Refresh", callback_data="settings:providers"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _settings_home_markup() -> InlineKeyboardMarkup:
    b = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [b("Providers", callback_data="settings:providers")],
        [b("Library tools", callback_data="settings:library")],
        [b("Help", callback_data="settings:help")],
    ])


def _settings_library_menu() -> tuple[str, InlineKeyboardMarkup]:
    b = InlineKeyboardButton
    text = "<b>Library tools</b>"
    markup = InlineKeyboardMarkup([
        [b("Rescan Navidrome", callback_data="settings:scan"),
         b("Cleanup empty", callback_data="settings:cleanup")],
        [b("Full retag", callback_data="settings:retag"),
         b("Update fields", callback_data="settings:maintain")],
        [b("Hygiene audit", callback_data="settings:hygiene"),
         b("Wishlist", callback_data="settings:wishlist")],
        [b("Discover", callback_data="settings:discover"),
         b("Stats & Rewind", callback_data="settings:stats")],
        [b("Export backup", callback_data="settings:backup"),
         b("Import / Restore", callback_data="settings:import")],
        [b("Back", callback_data="settings:home")],
    ])
    return text, markup


@common.authorized
async def cmd_tools(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = _settings_library_menu()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


@common.authorized
async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    summary = await _status_summary_html()
    await update.message.reply_text(
        f"<b>Settings</b>\n\n{summary}",
        parse_mode="HTML",
        reply_markup=_settings_home_markup(),
    )


@common.authorized
async def cmd_releases(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await radar_flow.cmd_releases(update, context)


@common.authorized
async def _handle_settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    action = query.data.split(":", 1)[1] if ":" in query.data else ""
    await query.answer()

    if action == "home":
        summary = await _status_summary_html()
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                f"<b>Settings</b>\n\n{summary}",
                parse_mode="HTML",
                reply_markup=_settings_home_markup(),
            )
        return
    if action == "providers":
        info = await providers.details()
        text, markup = _format_provider_details(info)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=markup,
            )
        return
    if action == "library":
        text, markup = _settings_library_menu()
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                text,
                parse_mode="HTML",
                reply_markup=markup,
            )
        return
    if action == "status":
        summary = await _status_summary_html()
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                f"<b>Status</b>\n\n{summary}",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Back", callback_data="settings:home"),
                    InlineKeyboardButton("Refresh", callback_data="settings:status"),
                ]]),
            )
        return
    if action == "help":
        bot_me = await context.bot.get_me()
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                _help_text(bot_me.username),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Back", callback_data="settings:home"),
                ]]),
            )
        return
    if action == "scan":
        await _run_scan(query.message)
        return
    if action == "sharescan":
        note = await library_actions._trigger_scan(slskd_mode="immediate")
        await query.message.reply_text(note)
        return
    if action == "cleanup":
        await library_actions.cmd_cleanup(update, context, back_cb="settings:library")
        return
    if action == "retag":
        await retag._retag_command(update, [])
        return
    if action == "maintain":
        await retag._show_maintenance_picker(update, context, back_cb="settings:library")
        return
    if action == "hygiene":
        await hygiene_flow.cmd_hygiene(update, context, back_cb="settings:library")
        return
    if action == "wishlist":
        text, markup = wishlist.render_wishlist(update.effective_chat.id, back_cb="settings:library")
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return
    if action == "backup":
        await backup.cmd_backup(update, context)
        return
    if action == "import":
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(
                "<b>Import / Restore</b>\n\n"
                "Send a <code>library.json</code>, <code>.csv</code> (Exportify / Soundiiz / TuneMyMusic), "
                "or <code>.m3u</code> / <code>.m3u8</code> file directly in this chat.\n\n"
                "The bot will deduplicate it against your library and show a preview before queuing anything.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Back", callback_data="settings:library"),
                ]]),
            )
        return
    if action == "chat":
        await soulseek_chat.cmd_chat(update, context, back_cb="settings:providers")
        return
    if action == "stats":
        await stats_flow.cmd_stats(update, context, from_settings=True)
        return
    if action == "discover":
        await rec_flow.cmd_discover(update, context, back_cb="settings:library")
        return


async def _run_scan(message):
    if not config.NAVI_LOGIN or not config.NAVI_PASS:
        await message.reply_text("Navidrome scan not configured (NAVIDROME_USER/NAVIDROME_PASS not set).")
        return
    try:
        await navidrome.start_scan()
    except navidrome.NavidromeAuthError:
        await message.reply_text("✖ Navidrome scan failed: wrong credentials.")
        return
    except Exception as e:
        await message.reply_text(f"✖ Navidrome scan failed: {common._short(e)}")
        return

    status_msg = await message.reply_text("Navidrome scan requested…")

    async def _track():
        try:
            done, info = await navidrome.wait_for_scan()
        except Exception as e:
            await common.safe_edit(
                status_msg,
                f"✖ Navidrome scan status failed: {common._short(e)}",
                final=True,
            )
            return
        count = info.get("count")
        count_str = f" ({count} tracks)" if isinstance(count, int) else ""
        if done:
            await common.safe_edit(
                status_msg,
                f"✓ Navidrome scan complete{count_str}.",
                final=True,
            )
        else:
            await common.safe_edit(
                status_msg,
                f"Navidrome scan still running{count_str}.",
                final=True,
            )

    common._spawn_background(_track())


@common.authorized
async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _run_scan(update.message)


@common.authorized
async def cmd_share_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    note = await library_actions._trigger_scan(slskd_mode="immediate")
    await update.message.reply_text(note)


@common.authorized
async def cmd_provider(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status = await providers.check()
    await update.message.reply_text(status.message, reply_markup=common._provider_actions())


@common.authorized
async def _handle_import_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await common._send_import_help(update.callback_query.message)


@common.authorized
async def cmd_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await common._send_import_help(update.message)
    if upload_flow._upload_choices._owner(update):
        io = common.ChatIO.from_update(update)
        await upload_flow._upload_choices.restore(io)


@common.authorized
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(await _status_summary_html(), parse_mode="HTML")


@common.authorized
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await stats_flow.cmd_stats(update, context)


@common.authorized
async def cmd_maintain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await retag._show_maintenance_picker(update, context)


@common.authorized
async def cmd_retag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await retag._retag_command(update, context.args or [])


@common.authorized
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await soulseek_chat.handle_reply(update, context):
        return

    text = update.message.text or ""

    if text.startswith(_DELETE_PREFIX):
        rel_path = text[len(_DELETE_PREFIX):].strip()
        if rel_path:
            await library_actions._handle_delete(update, rel_path)
        return

    # Match force words against the text with URLs removed — album/track slugs
    # like ".../album/re-animator" contain hyphen-delimited "re" that would
    # otherwise silently trigger a destructive re-download.
    force = bool(_FORCE_RE.search(_MUSIC_LINK_RE.sub(" ", text)))

    music_matches = _MUSIC_LINK_RE.findall(text)
    if music_matches:
        for url in music_matches:
            if await backup.handle_playlist_url(update, url):
                continue
            await downloads._resolve_and_download(update, url, force=force)


async def _handle_lossy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await downloads._handle_lossy_callback(update, context)


async def _handle_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await common._handle_cancel_callback(update, context)


async def _handle_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await library_actions._handle_delete_callback(update, context)


async def _handle_album_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await catalog._handle_album_callback(update, context)


async def _handle_maintenance_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await retag._handle_maintenance_callback(update, context)


async def _handle_retag_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await retag._handle_retag_callback(update, context)


async def cmd_library(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await catalog.cmd_library(update, context)
