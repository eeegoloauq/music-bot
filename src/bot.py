"""Application composition and process lifecycle."""

import asyncio
import contextlib
import errno
import logging
import os
import time

from telegram import BotCommand, Update
from telegram.error import NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    InlineQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)
from telegram.request import HTTPXRequest

from flows import (
    assistant as assistant_flow,
    backup,
    common,
    downloads,
    handlers,
    hygiene as hygiene_flow,
    library_actions,
    radar as radar_flow,
    recommendations as rec_flow,
    retag,
    soulseek_chat,
    stats as stats_flow,
    wishlist,
)
from flows import uploads as upload_flow
import inline
from inline import handle_inline_query, handle_share_callback
import analytics
import config
import journal
import llm
import metadata
import navidrome
import providers
import upload_web
import uploads

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


_RESTART_DELAY = 30  # seconds between automatic restarts after a crash


async def _reset_bot_pools(app: Application) -> None:
    """Drop pooled HTTPX connections so a dead TCP tunnel isn't reused after the link recovers."""
    for req in app.bot._request:
        try:
            await req.shutdown()
            await req.initialize()
        except Exception:
            pass


async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, NetworkError):
        logger.warning("Network error (will retry): %s", context.error)
        await _reset_bot_pools(context.application)
        return
    logger.exception("Unhandled exception", exc_info=context.error)


_ORPHAN_SWEEP_INTERVAL_SECS = 6 * 3600


async def _periodic_orphan_cleanup() -> None:
    while True:
        await asyncio.sleep(_ORPHAN_SWEEP_INTERVAL_SECS)
        try:
            await providers.cleanup_orphan_staging()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Periodic orphan staging sweep failed")


async def _post_init(app: Application) -> None:
    commands = [
        BotCommand("tools", "Library tools: discover, hygiene, retag, backup"),
        BotCommand("stats", "Listening stats & Rewind"),
        BotCommand("releases", "New releases from your artists"),
        BotCommand("settings", "Providers and status"),
        BotCommand("help", "Commands and inline guide"),
    ]
    await app.bot.set_my_commands(commands)
    if llm.is_configured():
        llm.install_log_buffer()
    # Reclaim space from prior failed sessions — partial files left in
    # the slskd staging dir would otherwise pile up forever. Async so the
    # bot is responsive even on a slow fs scan.
    status = await providers.check()
    logger.info("Download provider: %s", status.state)
    if status.ready:
        common._spawn_background(providers.cleanup_orphan_staging())
        # Pick up downloads a restart orphaned. Unavailable providers leave
        # the journal untouched, including its resume-attempt counters.
        common._spawn_background(downloads._resume_pending(app))
    if providers.configured():
        common._spawn_background(_periodic_orphan_cleanup())
        common._spawn_background(wishlist.wishlist_poll_loop(app.bot))
        if config.SLSKD_CHAT_POLL_SECS > 0:
            common._spawn_background(soulseek_chat.poll_loop(app.bot))
    # Local-upload intake: watch /data/uploads for dropped zips/folders,
    # then identify/tag/file each one like a normal download, reporting to
    # the owner (first ALLOWED_USERS id).
    if config.ALLOWED_USERS:
        owner_io = common.ChatIO(app.bot, config.ALLOWED_USERS[0])

        async def _on_upload(report: uploads.IntakeReport) -> None:
            with contextlib.suppress(TelegramError):
                await upload_flow._upload_choices.offer(owner_io, report)

        async def _watch_uploads() -> None:
            # Pending uploads stay in staging and can be reopened from the start menu.
            await uploads.watch_loop(_on_upload)

        common._spawn_background(_watch_uploads())
    if (config.INLINE_CACHE_CHAT_ID and config.ALLOWED_USERS
            and config.NAVI_LOGIN and config.NAVI_PASS):
        common._spawn_background(inline.precache_now_playing_loop(app.bot))
    if config.ALLOWED_USERS and config.BACKUP_INTERVAL_DAYS > 0:
        common._spawn_background(backup.scheduled_backup_loop(app.bot))
    if config.ALLOWED_USERS and config.RADAR_ENABLED:
        common._spawn_background(radar_flow.scheduled_radar_loop(app.bot))
    if config.ALLOWED_USERS and config.HYGIENE_INTERVAL_DAYS > 0:
        common._spawn_background(hygiene_flow.scheduled_hygiene_loop(app.bot))
    if config.ALLOWED_USERS and config.REWIND_AUTO_ENABLED and analytics.is_configured():
        common._spawn_background(stats_flow.scheduled_rewind_loop(app.bot))
    # One-page upload site feeding the same watched folder (off unless
    # UPLOAD_HTTP_PORT is set).
    if config.UPLOAD_HTTP_PORT:
        await upload_web.start(config.UPLOAD_HTTP_PORT)


async def _shutdown(app: Application) -> None:
    await metadata.close()
    await providers.close()
    await navidrome.close()
    await llm.close()
    await upload_web.stop()


def _build_app() -> Application:
    app = (
        Application.builder()
        .token(config.TG_TOKEN)
        .concurrent_updates(True)
        .get_updates_request(HTTPXRequest(
            connect_timeout=10.0,
            read_timeout=20.0,
            write_timeout=10.0,
            pool_timeout=5.0,
        ))
        .post_init(_post_init)
        .post_shutdown(_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", handlers.cmd_start))
    app.add_handler(CommandHandler("help", handlers.cmd_help))
    app.add_handler(CommandHandler("status", handlers.cmd_status))
    app.add_handler(CommandHandler("provider", handlers.cmd_provider))
    app.add_handler(CommandHandler("upload", handlers.cmd_upload))
    app.add_handler(CommandHandler("scan", handlers.cmd_scan))
    app.add_handler(CommandHandler("sharescan", handlers.cmd_share_scan))
    app.add_handler(CommandHandler("stats", handlers.cmd_stats))
    app.add_handler(CommandHandler("cleanup", library_actions.cmd_cleanup))
    app.add_handler(CommandHandler("chat", soulseek_chat.cmd_chat))
    app.add_handler(CommandHandler("retag", handlers.cmd_retag))
    app.add_handler(CommandHandler("backup", backup.cmd_backup))
    app.add_handler(CommandHandler("library", handlers.cmd_library))
    app.add_handler(CommandHandler("releases", handlers.cmd_releases))
    app.add_handler(CommandHandler("tools", handlers.cmd_tools))
    app.add_handler(CommandHandler("settings", handlers.cmd_settings))
    app.add_handler(CommandHandler("maintain", handlers.cmd_maintain))
    app.add_handler(CommandHandler("wishlist", wishlist.cmd_wishlist))
    app.add_handler(CommandHandler("hygiene", hygiene_flow.cmd_hygiene))
    app.add_handler(CommandHandler("discover", rec_flow.cmd_discover))
    app.add_handler(CommandHandler("ask", assistant_flow.cmd_ask))
    app.add_handler(CallbackQueryHandler(handlers._handle_settings_callback, pattern=r"^settings:"))
    app.add_handler(CallbackQueryHandler(stats_flow.handle_stats_callback, pattern=r"^stats:"))
    app.add_handler(CallbackQueryHandler(rec_flow.handle_rec_callback, pattern=r"^rec:"))
    app.add_handler(CallbackQueryHandler(assistant_flow.handle_llm_callback, pattern=r"^llm:"))
    app.add_handler(CallbackQueryHandler(handlers._handle_maintenance_callback,
                                        pattern=r"^maintain:(titles|genres|lyrics|artwork|preview|close):[a-f0-9]{12}$"))
    app.add_handler(CallbackQueryHandler(handlers._handle_album_callback, pattern=r"^album:(open|preview|maintain):"))
    app.add_handler(CallbackQueryHandler(handlers._handle_retag_callback, pattern=r"^retag:(confirm|stop):"))
    app.add_handler(CallbackQueryHandler(retag._handle_undo_callback, pattern=r"^undo:[a-f0-9]{12}$"))
    app.add_handler(CallbackQueryHandler(backup.handle_backup_callback, pattern=r"^backup:(import|cancel):[a-f0-9]{12}$"))
    app.add_handler(CallbackQueryHandler(radar_flow.handle_radar_callback, pattern=r"^radar:"))
    app.add_handler(CallbackQueryHandler(upload_flow._upload_choices.list_pending, pattern=r"^uploads:pending$"))
    app.add_handler(CommandHandler("import", upload_flow._upload_choices.manual))
    app.add_handler(CallbackQueryHandler(upload_flow._upload_choices.callback, pattern=r"^import:(original|match):[a-f0-9]{12}$"))
    app.add_handler(MessageHandler(filters.Document.ALL, backup.handle_import_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.handle_message))
    app.add_handler(InlineQueryHandler(handle_inline_query))
    app.add_handler(CallbackQueryHandler(handle_share_callback, pattern=r"^share:"))
    app.add_handler(CallbackQueryHandler(soulseek_chat.handle_chat_callback, pattern=r"^slskchat:(on|off)$"))
    app.add_handler(CallbackQueryHandler(library_actions._handle_cleanup_callback, pattern=r"^cleanup:(yes|no):"))
    app.add_handler(CallbackQueryHandler(handlers._handle_lossy_callback, pattern=r"^lossy:"))
    app.add_handler(CallbackQueryHandler(wishlist.handle_miss_callback, pattern=r"^miss:(peers|import|wish|cancel):"))
    app.add_handler(CallbackQueryHandler(wishlist.handle_wishlist_callback, pattern=r"^wish:"))
    app.add_handler(CallbackQueryHandler(hygiene_flow.handle_hygiene_callback, pattern=r"^hyg:"))
    app.add_handler(CallbackQueryHandler(handlers._handle_import_help, pattern=r"^import:help$"))
    app.add_handler(CallbackQueryHandler(handlers._handle_cancel_callback, pattern=r"^cancel:"))
    app.add_handler(CallbackQueryHandler(handlers._handle_delete_callback, pattern=r"^rm:(yes|no):"))
    app.add_error_handler(_error_handler)
    return app


def _require_writable_volumes() -> None:
    """Stop with an instruction if the volumes still belong to someone else.

    The containers no longer run as root, so an install that predates that
    change has root-owned volumes. Without this the bot would start, log
    nothing unusual, and silently drop every download and journal write.
    A probe file is used rather than os.access, which answers about the uid
    and not about the mount.
    """
    for label, path in (("state", os.path.dirname(journal.JOURNAL_PATH) or "/data"),
                        ("library", config.MUSIC_DIR)):
        probe = os.path.join(path, f".write-check-{os.getpid()}")
        try:
            with open(probe, "w"):
                pass
        except OSError as exc:
            logger.error("Cannot write to the %s directory %s as uid=%d gid=%d: %s",
                         label, path, os.geteuid(), os.getegid(), exc)
            # A full disk is not a permission problem, and pointing at the
            # migration script would send the reader down the wrong path.
            if exc.errno in (errno.EACCES, errno.EPERM):
                logger.error("On the host, stop the stack and run "
                             "scripts/migrate-permissions.sh from the directory "
                             "holding compose.yaml, then start it again.")
            raise SystemExit(1)
        finally:
            try:
                os.remove(probe)
            except OSError:
                pass


def main():
    # The library is shared: the bot, slskd and Samba all write to it and
    # Navidrome reads it. Group write has to be there the moment a file is
    # created rather than patched in afterwards — a non-root process cannot
    # chmod a path another writer owns, so any such chmod would only ever be
    # papering over a mode that was already wrong. slskd gets the same value
    # through SLSKD_UMASK in compose.
    os.umask(0o002)
    _require_writable_volumes()

    if not config.NAVI_LOGIN or not config.NAVI_PASS:
        logger.warning(
            "NAVIDROME_USER/NAVIDROME_PASS not set — scan, inline audio, and share will not work"
        )
    if not config.NAVI_PUBLIC_URL:
        logger.info("NAVIDROME_PUBLIC_URL not set — share links disabled")

    logger.info("Bot starting...")
    while True:
        try:
            _build_app().run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1)
            break  # clean shutdown (SIGTERM / SIGINT)
        except (KeyboardInterrupt, SystemExit):
            break
        except Exception as e:
            logger.error("Bot crashed: %s — restarting in %ds", e, _RESTART_DELAY)
            time.sleep(_RESTART_DELAY)
            logger.info("Bot restarting...")


if __name__ == "__main__":
    main()
