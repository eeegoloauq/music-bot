# music-bot

Telegram bot for managing a Navidrome music library (import, release identification, tag previews,
browsing, sharing, deletion). Downloads are optional via configured providers. Python 3.12+, `uv`,
`python-telegram-bot`, `aiohttp`, `mutagen`.

Guides: `docs/setup.md`, `docs/usage.md`, `docs/local-upload-plan.md`, `docs/providers/`,
`docs/source-selection.md`. Larger unfinished work: `ROADMAP.md`.

## Commands and deploy

- Tests: `uv sync --frozen --extra soulseek`, then `uv run --no-sync pytest` (offline, stubbed).
  Base runtime uses `uv sync --frozen`. No linter configured.
- Base `compose.yaml` runs Music Bot only; optional Soulseek uses `compose.soulseek.yaml` and
  `.env.soulseek.example` (`-soulseek` image). Compose pulls `MUSICBOT_IMAGE`/`MUSICBOT_TAG` —
  build locally before using a local tag.
- Push to `main` or `dev` runs Forgejo CI and publishes base and `-soulseek` images; production
  pulls and rolls back outside this repo. Tag `vX.Y.Z` on `main` triggers GitHub multi-arch GHCR
  build and Release (`pyproject` version is a placeholder; the tag is the version).

## Architecture invariants

- Base library workflows must run without Soulseek, `slskd`, or the optional provider package.
  Keep backend imports behind `providers.py`; resolve music links and check local files before
  provider readiness so rejected downloads never queue.
- Source contract is `download_album` / `download_single_track`; metadata and library flows stay
  source-agnostic (music-service links supply metadata, not streaming extraction).
- **Read-only `navidrome.db` first:** before adding or changing any library-wide scan, search,
  diff, or metadata lookup, check whether `/navidrome-data/navidrome.db` (via `navidrome_index.py`
  / `analytics._connect_readonly()`) already has the data and use it first, filtering
  `COALESCE(missing, 0) = 0`. Fall back to disk/Mutagen only when `navidrome.db` is unconfigured,
  does not match the requested `music_dir`, or lacks the required tag (e.g. `artists` or write/retag
  verification in `retagger.py`).
- **Filesystem permissions (mandatory):** read [docs/volume-permissions.md](docs/volume-permissions.md)
  before changing library, upload, or maintenance writes. Use ordinary file creation, startup umask,
  and content-only copies; never runtime `chmod`/`chown`, mode-copying, or umask changes inside
  tasks/threads. Atomic replacement must respect target write access and inode/ACL/link semantics.

## Gotchas

- **slskd search lifecycle** (`soulseek/client.py`): responses stay in memory until `Completed`
  (reading `/responses` mid-search returns empty). `search()` polls for stability, calls
  `searches.stop()`, then reads. Never run global stale-search cleanup before new queries (404s
  concurrent siblings).
- **Search pacing:** Soulseek silently drops floods and bans for 30 min. Searches serialize via
  `SLSKD_SEARCH_MIN_INTERVAL_SECS` (default 10s) with 90s empty-burst cooldown. Failed runs raise
  `SearchError`/`SearchThrottledError`; `[]` always means "ran, nothing found" — never swallow
  errors into `[]`.
- **Album dedup** (`library/files.py::_locate_existing_album`): keyed by `comment` tag (Deezer
  album URL) + `album` tag, not folder name.
- **Tags and import modes:** keeping originals skips metadata lookup and preserves bytes/tags/art/
  lyrics. Low-level force-mode taggers wipe tags except `composer`, `lyricist`, `performer`;
  `library/importing.py::write_import_tags` restores supplied artwork/lyrics. New scoped writes
  belong in `library/tagger.py`.
- **Write serialization and previews:** imports, downloads, retags, and `/maintain` share one
  write semaphore, session ownership, and snapshot verification. Maintenance previews must not
  write; confirmation applies exact previewed values without network lookups, staging temp files
  with `.tmp` suffix.
- **Upload web server:** `UPLOAD_HTTP_PORT` requires `UPLOAD_HTTP_TOKEN` (Bearer auth on all
  non-static routes; never put the token in URLs or browser storage). `UPLOAD_WEB_URL` is the
  separate user-reachable URL for Telegram buttons; never infer it from container host/port.
- **Quirks:** `cover_uuid` holds a full Deezer CDN URL (historical name). Every `aiohttp` session
  needs `trust_env=True` (`NO_PROXY` for throttled upstreams). `MAX_BIT_DEPTH` /
  `MAX_SAMPLE_RATE_HZ` default to 24/96000. Do not clean `/data/pending-downloads.json` (resume
  journal). Local `slskd` web UI is loopback-only without auth; downloads stage in
  `.slskd-downloads/`.
- **Non-blocking Telegram handlers:** keep `.concurrent_updates(True)` on `Application`; offload
  blocking CPU/disk work to `asyncio.to_thread` or `common._spawn_background`. Every button press
  or slow command must show immediate status/progress and update on completion/error; keep
  `@common.authorized` forwarding `*args, **kwargs`.
