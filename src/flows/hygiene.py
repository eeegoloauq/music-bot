"""Telegram dry-run preview, per-item Fix/Ignore actions, and weekly hygiene scheduler."""

import asyncio
from collections import OrderedDict
import contextlib
import hashlib
import logging
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
from flows import common, library_actions, state
import hygiene
import radar
import reporting
import store

logger = logging.getLogger(__name__)

_MAX_SESSIONS = 20
_PAGE_SIZE = 5
_WL_PAGE_SIZE = 8

# token -> {"owner": int, "chat": int, "issues": list[HygieneIssue], "statuses": dict[int, str], "page": int}
_sessions: OrderedDict[str, dict] = OrderedDict()


def _store_session(
    owner: int,
    chat: int,
    issues: list[hygiene.HygieneIssue],
    *,
    back_cb: str | None = None,
) -> str:
    token = uuid.uuid4().hex[:12]
    _sessions[token] = {
        "owner": int(owner),
        "chat": int(chat),
        "issues": list(issues),
        "statuses": {},
        "page": 0,
    }
    _sessions.move_to_end(token)
    while len(_sessions) > _MAX_SESSIONS:
        _sessions.popitem(last=False)
    return token


def _key_hash(issue_key: str) -> str:
    return hashlib.sha1(issue_key.encode("utf-8")).hexdigest()[:12]


def _kind_label(kind: str) -> str:
    return {
        "artist_split": "Artist split",
        "albumartist_sep": "Album artist",
        "missing_art": "Artwork",
        "orphan_dir": "Orphan folder",
    }.get(kind, kind)


def render_audit_page(
    token: str,
    session: dict,
    *,
    page: int | None = None,
    header_note: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    issues: list[hygiene.HygieneIssue] = session["issues"]
    statuses: dict[int, str] = session["statuses"]
    cur_page = session["page"] if page is None else page

    indexed = list(enumerate(issues))
    page_items, clamped_page, total_pages = radar.paginate(indexed, cur_page, _PAGE_SIZE)
    session["page"] = clamped_page

    open_count = sum(1 for i in range(len(issues)) if statuses.get(i, "open") == "open")
    ignored_total = len(store.list_hygiene_ignores())

    lines = ["<b>Library Hygiene Audit</b> (dry-run preview)"]
    if header_note:
        lines.append(reporting.esc(header_note))

    rows: list[list[InlineKeyboardButton]] = []
    if not issues:
        lines.append("")
        lines.append("No hygiene issues detected. Library looks clean.")
    else:
        lines.append(f"{open_count} open · {len(issues)} found · nothing changed until you tap Fix")
        lines.append("")
        for idx, issue in page_items:
            num = idx + 1
            st = statuses.get(idx, "open")
            badge = ""
            if st == "fixed":
                badge = " · <i>Fixed</i>"
            elif st == "ignored":
                badge = " · <i>Ignored</i>"
            elif st.startswith("failed:"):
                badge = f" · <i>{reporting.esc(st)}</i>"
            lines.append(
                f"{num}. <b>[{_kind_label(issue.kind)}]</b> {reporting.esc(issue.title)}{badge}\n"
                f"   <code>{reporting.esc(issue.detail)}</code>"
            )
            if st == "open":
                rows.append([
                    InlineKeyboardButton(f"Fix #{num}", callback_data=f"hyg:fix:{token}:{idx}"),
                    InlineKeyboardButton(f"Ignore #{num}", callback_data=f"hyg:ign:{token}:{idx}"),
                ])

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if clamped_page > 0:
            nav.append(InlineKeyboardButton("Prev", callback_data=f"hyg:page:{token}:{clamped_page - 1}"))
        nav.append(InlineKeyboardButton(f"{clamped_page + 1}/{total_pages}", callback_data="hyg:noop"))
        if clamped_page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Next", callback_data=f"hyg:page:{token}:{clamped_page + 1}"))
        rows.append(nav)

    footer: list[InlineKeyboardButton] = []
    back_cb = session.get("back_cb")
    if back_cb:
        footer.append(InlineKeyboardButton("Back", callback_data=back_cb))
    footer.append(InlineKeyboardButton("Rescan", callback_data="hyg:rescan"))
    if ignored_total:
        footer.append(InlineKeyboardButton(f"Ignored ({ignored_total})", callback_data=f"hyg:wl:0:{token}"))
    rows.append(footer)
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_whitelist_page(page: int = 0, *, token: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    ignores = store.list_hygiene_ignores()
    page_items, clamped_page, total_pages = radar.paginate(ignores, page, _WL_PAGE_SIZE)

    lines = ["<b>Hygiene Whitelist</b>", f"{len(ignores)} ignored item{'s' if len(ignores) != 1 else ''}"]
    rows: list[list[InlineKeyboardButton]] = []
    if not page_items:
        lines.append("")
        lines.append("No ignored hygiene items.")
    else:
        lines.append("")
        lines.append("Tap an item to remove it from the whitelist.")
        for entry in page_items:
            label = entry["label"]
            short = label if len(label) <= 34 else label[:33] + "…"
            rows.append([
                InlineKeyboardButton(
                    f"Unignore: {short}",
                    callback_data=f"hyg:unign:{clamped_page}:{_key_hash(entry['issue_key'])}",
                ),
            ])

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        suffix = f":{token}" if token else ""
        if clamped_page > 0:
            nav.append(InlineKeyboardButton("Prev", callback_data=f"hyg:wl:{clamped_page - 1}{suffix}"))
        nav.append(InlineKeyboardButton(f"{clamped_page + 1}/{total_pages}", callback_data="hyg:noop"))
        if clamped_page + 1 < total_pages:
            nav.append(InlineKeyboardButton("Next", callback_data=f"hyg:wl:{clamped_page + 1}{suffix}"))
        rows.append(nav)

    back_target = f"hyg:page:{token}:0" if token and token in _sessions else "hyg:rescan"
    rows.append([
        InlineKeyboardButton("Back", callback_data=back_target),
        InlineKeyboardButton("Rescan", callback_data="hyg:rescan"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _extract_back_cb(message) -> str | None:
    markup = getattr(message, "reply_markup", None)
    for row in getattr(markup, "inline_keyboard", ()) or ():
        for btn in row:
            cb = getattr(btn, "callback_data", None) or ""
            if cb.startswith("settings:"):
                return cb
    return None


@common.authorized
async def cmd_hygiene(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    back_cb: str | None = None,
):
    """Run a read-only hygiene audit and show the dry-run preview."""
    query = getattr(update, "callback_query", None)
    msg = getattr(update, "effective_message", None) or update.message
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    if query and back_cb:
        with contextlib.suppress(TelegramError):
            await query.edit_message_text("Running read-only library hygiene audit…")
        status_msg = query.message
    else:
        status_msg = await common.safe_send(msg, "Running read-only library hygiene audit…")
    try:
        issues = await asyncio.to_thread(hygiene.scan_library_hygiene)
    except Exception as exc:
        logger.exception("Hygiene audit failed")
        await common.safe_edit(status_msg, f"Hygiene audit failed: {common._short(exc)}", final=True)
        return

    token = _store_session(user_id, chat_id, issues, back_cb=back_cb)
    text, markup = render_audit_page(token, _sessions[token])
    await common.safe_edit(status_msg, text, final=True, parse_mode="HTML", reply_markup=markup)


@common.authorized
async def handle_hygiene_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":")
    if len(parts) < 2 or parts[0] != "hyg":
        return
    action = parts[1]
    user_id = update.effective_user.id
    chat_id = query.message.chat_id if query.message else update.effective_chat.id

    if action == "noop":
        await query.answer()
        return

    if action == "rescan":
        await query.answer("Scanning…")
        back_cb = _extract_back_cb(query.message)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text("Running read-only library hygiene audit…")
        issues = await asyncio.to_thread(hygiene.scan_library_hygiene)
        token = _store_session(user_id, chat_id, issues, back_cb=back_cb)
        text, markup = render_audit_page(token, _sessions[token])
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action == "wl" and len(parts) in (3, 4):
        await query.answer()
        page = int(parts[2]) if parts[2].isdigit() else 0
        token = parts[3] if len(parts) == 4 else None
        text, markup = render_whitelist_page(page, token=token)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action == "unign" and len(parts) == 4:
        page = int(parts[2]) if parts[2].isdigit() else 0
        target_hash = parts[3]
        matched = next(
            (e for e in store.list_hygiene_ignores() if _key_hash(e["issue_key"]) == target_hash),
            None,
        )
        if matched is None:
            await query.answer("Item not found.", show_alert=False)
            return
        store.remove_hygiene_ignore(matched["issue_key"])
        await query.answer("Removed from whitelist")
        text, markup = render_whitelist_page(page)
        with contextlib.suppress(TelegramError):
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        return

    if action in ("page", "fix", "ign") and len(parts) == 4:
        token = parts[2]
        if not parts[3].isdigit():
            await query.answer()
            return
        arg = int(parts[3])
        session = _sessions.get(token)
        if session is None:
            await query.answer("Audit expired. Tap Rescan.", show_alert=False)
            return
        if session["owner"] != user_id or session["chat"] != chat_id:
            await query.answer("This audit belongs to another session.", show_alert=False)
            return

        if action == "page":
            await query.answer()
            text, markup = render_audit_page(token, session, page=arg)
            with contextlib.suppress(TelegramError):
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
            return

        issues = session["issues"]
        if arg < 0 or arg >= len(issues):
            await query.answer("Invalid item.", show_alert=False)
            return
        issue = issues[arg]

        if action == "ign":
            store.add_hygiene_ignore(issue.key, kind=issue.kind, label=issue.title)
            session["statuses"][arg] = "ignored"
            await query.answer("Added to whitelist")
            text, markup = render_audit_page(token, session)
            with contextlib.suppress(TelegramError):
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "fix":
            if session["statuses"].get(arg, "open") != "open":
                await query.answer("Already handled.", show_alert=False)
                return
            await query.answer("Applying fix…")
            async with state._download_semaphore:
                res = await hygiene.apply_fix(issue, owner=user_id, chat=chat_id)
            if res.ok:
                session["statuses"][arg] = "fixed"
                state._invalidate_retag_session("hygiene fix applied")
                scan_note = await library_actions._trigger_scan()
                if res.snapshot_id:
                    with contextlib.suppress(TelegramError):
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=(
                                f"<b>Hygiene fix applied</b>\n"
                                f"{reporting.esc(res.summary)}"
                                + (f"\n{reporting.esc(scan_note)}" if scan_note else "")
                            ),
                            parse_mode="HTML",
                            reply_markup=InlineKeyboardMarkup([[
                                InlineKeyboardButton("Undo", callback_data=f"undo:{res.snapshot_id}"),
                            ]]),
                        )
            else:
                session["statuses"][arg] = f"failed: {res.summary[:60]}"
            text, markup = render_audit_page(token, session, header_note=res.summary)
            with contextlib.suppress(TelegramError):
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
            return


async def run_weekly_audit_notification(bot, owner_id: int) -> int:
    """Run a read-only audit and send dry-run preview if issues exist."""
    issues = await asyncio.to_thread(hygiene.scan_library_hygiene)
    if not issues:
        return 0
    token = _store_session(owner_id, owner_id, issues)
    text, markup = render_audit_page(
        token,
        _sessions[token],
        header_note="Weekly read-only library audit",
    )
    await bot.send_message(chat_id=owner_id, text=text, parse_mode="HTML", reply_markup=markup)
    return len(issues)


async def scheduled_hygiene_loop(bot) -> None:
    """Weekly read-only hygiene audit loop (never mutates without user approval)."""
    interval_secs = max(int(config.HYGIENE_INTERVAL_DAYS), 1) * 86400
    while True:
        await asyncio.sleep(interval_secs)
        if not config.ALLOWED_USERS or config.HYGIENE_INTERVAL_DAYS <= 0:
            continue
        try:
            async with common.track_background_job("hygiene"):
                await run_weekly_audit_notification(bot, config.ALLOWED_USERS[0])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Scheduled library hygiene audit failed")
            with contextlib.suppress(TelegramError):
                await bot.send_message(
                    chat_id=config.ALLOWED_USERS[0],
                    text=f"Scheduled hygiene audit failed: {common._short(exc)}",
                )
