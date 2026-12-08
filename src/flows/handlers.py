"""Telegram input parsing, commands, and flow dispatch."""

import asyncio
import contextlib
import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from flows import common, library_actions, retag, downloads, catalog, soulseek_chat, uploads as upload_flow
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
    """Compact inline mode shortcuts — two clean rows of three."""
    b = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [b("🔎 Search", switch_inline_query_current_chat=""),
         b("📚 Library", switch_inline_query_current_chat="lib "),
         b("🗑 Delete", switch_inline_query_current_chat="del ")],
        [b("▶️ Playing", switch_inline_query_current_chat="np"),
         b("📝 Lyrics", switch_inline_query_current_chat="l"),
         b("🔗 Share", switch_inline_query_current_chat="s")],
    ])


def _chat_shortcuts(update: Update) -> InlineKeyboardMarkup:
    rows = list(_inline_shortcuts().inline_keyboard)
    extra = []
    if config.UPLOAD_WEB_URL:
        extra.append(common._import_button())
    if extra:
        rows.append(extra)
    return InlineKeyboardMarkup(rows)


@common.authorized
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_me = await context.bot.get_me()
    await update.message.reply_text(
        "<b>Links</b>\n"
        "Paste any music URL (add <code>re</code> to force).\n\n"
        f"<b>Inline</b> (<code>@{bot_me.username} …</code>)\n"
        "<code>query</code> — search Deezer\n"
        "<code>lib …</code> — library\n"
        "<code>audio …</code> — send library audio\n"
        "<code>del …</code> — delete track or album\n"
        "<code>np</code> — now playing\n"
        "<code>l</code> — lyrics\n"
        "<code>s</code> — share link\n\n"
        "<b>Commands</b>\n"
        "/status — downloads &amp; services\n"
        "/scan — rescan Navidrome\n"
        "/stats — library size\n"
        "/library — browse &amp; edit albums\n"
        "/cleanup — remove empty folders\n"
        "/chat — Soulseek PMs\n"
        "/upload — upload &amp; pending imports\n"
        "/retag — refresh all tags",
        parse_mode="HTML",
    )


@common.authorized
async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not config.NAVI_LOGIN or not config.NAVI_PASS:
        await update.message.reply_text("Navidrome scan not configured (NAVIDROME_USER/NAVIDROME_PASS not set).")
        return
    try:
        await navidrome.start_scan()
    except navidrome.NavidromeAuthError:
        await update.message.reply_text("✖ Navidrome scan failed: wrong credentials.")
        return
    except Exception as e:
        await update.message.reply_text(f"✖ Navidrome scan failed: {common._short(e)}")
        return

    status_msg = await update.message.reply_text("Navidrome scan requested…")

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

    lines = [
        f"<b>Downloads:</b> {runs_line}",
        f"<b>Soulseek:</b> {prov_line}",
        f"<b>Navidrome:</b> {navi_line}",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


@common.authorized
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    stats = await asyncio.to_thread(library_actions._collect_stats)
    size_gb = stats["bytes"] / (1024 ** 3)
    await update.message.reply_text(
        f"Artists: {stats['artists']}\n"
        f"Albums: {stats['albums']}\n"
        f"Tracks: {stats['tracks']}\n"
        f"Size: {size_gb:.1f} GB",
    )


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
