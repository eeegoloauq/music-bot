import os
from urllib.parse import urlsplit
from dotenv import load_dotenv

# Read mounted .env directly — bypasses Docker's $ interpolation
_config_file = os.getenv("CONFIG_FILE", "/data/bot.env")
if os.path.isfile(_config_file):
    load_dotenv(_config_file, interpolate=False, override=True)
else:
    load_dotenv(interpolate=False)

TG_TOKEN = os.getenv("TG_TOKEN", "")
NAVI_LOGIN = os.getenv("NAVIDROME_USER", "")
NAVI_PASS = os.getenv("NAVIDROME_PASS", "")
NAVI_URL = os.getenv("NAVIDROME_URL", "http://localhost:4533/").rstrip("/")
try:
    ALLOWED_USERS = [
        int(uid) for uid in os.getenv("ALLOWED_USERS", "").split(",") if uid.strip()
    ]
except ValueError as exc:
    raise ValueError("ALLOWED_USERS must contain comma-separated numeric Telegram user IDs") from exc
MUSIC_DIR = os.getenv("MUSIC_DIR", "/music")
STREAM_BITRATE = os.getenv("STREAM_BITRATE", "320")
NAVI_PUBLIC_URL = os.getenv("NAVIDROME_PUBLIC_URL", "").rstrip("/") or ""
# Dedicated private channel/chat ID for uploading inline audio to obtain
# Telegram file_ids without touching a user's DM. Background now-playing
# precaching only runs when this is set.
_inline_cache_chat_raw = os.getenv("INLINE_CACHE_CHAT_ID", "").strip()
try:
    INLINE_CACHE_CHAT_ID = int(_inline_cache_chat_raw) if _inline_cache_chat_raw else None
except ValueError as exc:
    raise ValueError("INLINE_CACHE_CHAT_ID must be a numeric Telegram chat ID") from exc

# Downloads and Soulseek library sharing are separate opt-ins.
DOWNLOAD_PROVIDER = os.getenv("DOWNLOAD_PROVIDER", "none").strip().lower()
if DOWNLOAD_PROVIDER not in {"none", "soulseek"}:
    raise ValueError("DOWNLOAD_PROVIDER must be 'none' or 'soulseek'")
SLSKD_HOST = os.getenv("SLSKD_HOST", "").rstrip("/")
SLSKD_API_KEY = os.getenv("SLSKD_API_KEY", "")
SOULSEEK_SHARE_SCAN_ENABLED = os.getenv(
    "SOULSEEK_SHARE_SCAN_ENABLED", "false").strip().lower() in {"1", "true", "yes"}

# Soulseek peer quality cap — files above either limit are excluded from
# scoring. Defaults cover all reasonable hi-res masters; set 16 / 44100 for
# redbook-only. 0 disables the cap on that dimension.
MAX_BIT_DEPTH = int(os.getenv("MAX_BIT_DEPTH", "24"))
MAX_SAMPLE_RATE_HZ = int(os.getenv("MAX_SAMPLE_RATE_HZ", "96000"))

# Slow-source recovery (docs/slow-source-recovery.md): a folder peer whose
# completed tracks keep averaging below this floor (MB/s, enqueue-to-done)
# gets switched away from mid-album — when an earned same-quality
# replacement exists in the folder chain. 0 disables the mechanism.
SLOW_SOURCE_MIN_MBPS = float(os.getenv("SLOW_SOURCE_MIN_MBPS", "0.5"))

# Hard upper bound on a single peer file (bytes). Keeps a misconfigured /
# malicious peer from offering a 50 GB "track". 0 disables the cap.
MAX_FILE_BYTES = int(os.getenv("MAX_FILE_BYTES", str(2 * 1024 * 1024 * 1024)))

# Local-upload intake (docs/local-upload-plan.md). The watched folder is
# always on (it costs one stat loop); the total-bytes cap bounds a single
# dropped zip/folder after extraction. Per-file cap reuses MAX_FILE_BYTES.
UPLOAD_DIR = os.getenv("UPLOAD_DIR", "/data/uploads")
UPLOAD_MAX_TOTAL_BYTES = int(os.getenv("UPLOAD_MAX_TOTAL_BYTES", str(10 * 1024**3)))
# Port for the one-page upload site (upload_web.py). Unset/0 = server off.
UPLOAD_HTTP_PORT = int(os.getenv("UPLOAD_HTTP_PORT", "0"))
# Shared secret required when the upload page is enabled. Send as a Bearer token.
UPLOAD_HTTP_TOKEN = os.getenv("UPLOAD_HTTP_TOKEN", "").strip()
# User-reachable page address for Telegram buttons; may be a LAN or proxy URL.
# This advertises the page independently of the server's internal listen port.
UPLOAD_WEB_URL = os.getenv("UPLOAD_WEB_URL", "").strip().rstrip("/")
if UPLOAD_WEB_URL:
    _upload_url = urlsplit(UPLOAD_WEB_URL)
    if (_upload_url.scheme not in {"http", "https"} or not _upload_url.hostname
            or _upload_url.username is not None or _upload_url.password is not None):
        raise ValueError("UPLOAD_WEB_URL must be an HTTP(S) URL without credentials")

# Soulseek private messages forwarding (opt-in per user via /chat).
SLSKD_CHAT_POLL_SECS = int(os.getenv("SLSKD_CHAT_POLL_SECS", "15"))
SLSK_CHAT_STATE_PATH = os.getenv("SLSK_CHAT_STATE_PATH", "/data/slsk-chat.json")

# Undo rollback snapshots written before retag/maintain mutations.
UNDO_DIR = os.getenv("UNDO_DIR", "/data/undo")

# Scheduled catalog backup (days between exports; default weekly, 0 = disabled).
BACKUP_INTERVAL_DAYS = int(os.getenv("BACKUP_INTERVAL_DAYS", "7"))

# Shared SQLite state database (Release Friday radar, wishlist, hygiene whitelist).
STATE_DB_PATH = os.getenv("STATE_DB_PATH", "/data/musicbot.db")

# Release Friday radar (weekly check + on-demand /releases).
RADAR_ENABLED = os.getenv("RADAR_ENABLED", "true").strip().lower() in {"1", "true", "yes"}
RADAR_CHECK_HOUR_UTC = int(os.getenv("RADAR_CHECK_HOUR_UTC", "9"))
RADAR_LOOKBACK_DAYS = int(os.getenv("RADAR_LOOKBACK_DAYS", "14"))

# Soulseek miss wishlist background re-check cadence.
WISHLIST_RETRY_DAYS = int(os.getenv("WISHLIST_RETRY_DAYS", "3"))
WISHLIST_POLL_SECS = int(os.getenv("WISHLIST_POLL_SECS", "3600"))

# Weekly read-only library hygiene audit (0 disables scheduled run).
HYGIENE_INTERVAL_DAYS = int(os.getenv("HYGIENE_INTERVAL_DAYS", "7"))

# Read-only Navidrome SQLite database for scrobble analytics, Rewind cards,
# and scrobble-based recommendations (unset = library-only / Subsonic fallback).
NAVIDROME_DB_PATH = os.getenv("NAVIDROME_DB_PATH", "").strip()

# Top-right brand label on Rewind PNG cards (set to "" to omit).
REWIND_API_TOKEN = os.getenv("REWIND_API_TOKEN", "").strip()
REWIND_AUTO_ENABLED = os.getenv("REWIND_AUTO_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}
REWIND_AUTO_MIN_PLAYS = max(1, int(os.getenv("REWIND_AUTO_MIN_PLAYS", "50") or "50"))
REWIND_BRAND = os.getenv("REWIND_BRAND", "eeegoloauq/music-bot").strip()

# On-disk cache for Deezer artist portraits used on Rewind cards.
PORTRAIT_CACHE_DIR = os.getenv("PORTRAIT_CACHE_DIR", "/data/cache/portraits").strip()

# Optional BYOK OpenAI-compatible LLM assistant (inactive when any is unset).
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "").strip()
