"""Small logging helpers: per-request correlation context and secret redaction."""

from contextvars import ContextVar, Token
import logging

import config

_log_ctx: ContextVar[str] = ContextVar("musicbot_log_ctx", default="")

_SECRET_ATTRS = (
    "TG_TOKEN",
    "NAVI_PASS",
    "SLSKD_API_KEY",
    "UPLOAD_HTTP_TOKEN",
    "REWIND_API_TOKEN",
    "LLM_API_KEY",
)


def set_log_context(user_id: int | None = None, action: str | None = None) -> Token:
    parts = []
    if user_id is not None:
        parts.append(f"u={user_id}")
    if action:
        parts.append(f"act={action}")
    return _log_ctx.set(" ".join(parts))


def reset_log_context(token: Token) -> None:
    _log_ctx.reset(token)


class LogContextFilter(logging.Filter):
    """Attach ``record.ctx`` for concise per-handler log correlation."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = _log_ctx.get()
        record.ctx = f" [{ctx}]" if ctx else ""
        return True


def redact_secrets(text: str) -> str:
    """Mask configured credential values inside logs or admin error alerts."""
    if not text:
        return text
    out = str(text)
    for attr in _SECRET_ATTRS:
        val = getattr(config, attr, "") or ""
        if len(val) >= 4 and val in out:
            out = out.replace(val, "***")
    return out
