# music-bot

Telegram bot for Navidrome (Python 3.12+, `uv`, `python-telegram-bot`, `aiohttp`, `mutagen`). Optional download providers.

## Docs (read relevant sections on demand)

`docs/setup.md`, `docs/usage.md`, `docs/volume-permissions.md`, `docs/local-upload-plan.md`, `docs/providers/`, `docs/source-selection.md`, `ROADMAP.md`.

## Commands & Deploy

- `uv sync --frozen --extra soulseek && uv run --no-sync pytest` (offline). Base: `uv sync --frozen`. No linter.
- `compose.yaml` + `compose.soulseek.yaml`/`.env.soulseek.example` (`-soulseek`). Build locally for local `MUSICBOT_IMAGE`/`MUSICBOT_TAG`.
- Push `dev`/`main`: Forgejo publishes base + `-soulseek` images. Tag `vX.Y.Z` on `main`: GitHub GHCR + Release (tag = version).

## Gotchas & Invariants

- Base flows work without Soulseek/`slskd`; keep backend imports in `providers.py`; check links/files before provider readiness.
- Read-only `navidrome.db` first (`COALESCE(missing, 0) = 0`); disk/Mutagen fallback only if missing/mismatched/tag absent.
- Permissions (`docs/volume-permissions.md`): ordinary writes, startup umask, content-only copies. No runtime `chmod`/`chown`/mode-copy/thread umask.
- `slskd` search: poll, stop, read after `Completed`. No global stale-search cleanup. Floods ban 30m; raise `SearchError`/`SearchThrottledError` (`[]` = empty).
- Album dedup keys on `comment` (Deezer URL) + `album` tags, not folder name.
- Tags: force-mode keeps only `composer`/`lyricist`/`performer`; `write_import_tags` restores art/lyrics. Scoped writes: `library/tagger.py`.
- Shared write semaphore; previews never write; confirm uses `.tmp` staging.
- `UPLOAD_HTTP_PORT` requires Bearer `UPLOAD_HTTP_TOKEN` (not in URL/storage). `UPLOAD_WEB_URL` is explicit.
- Keep `.concurrent_updates(True)`; offload blocking work; `@common.authorized` forwards `*args, **kwargs`.
- Quirks: `cover_uuid` = Deezer CDN URL; `aiohttp` `trust_env=True`; keep `/data/pending-downloads.json`.
