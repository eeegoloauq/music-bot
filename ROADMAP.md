# Roadmap

Larger work that shouldn't be done in passing. Remove an item when it ships.

## Phase 1 — UX Simplification, Safety & Catalog Backups

- **Catalog backup & universal import/restore.** Export versioned `library.json` (artists, albums,
  tracks, IDs/ISRCs, plus Navidrome playlists and starred items) and human-readable `library.md`
  to Telegram on demand or on a schedule. Support diff-based restore from `library.json` as well
  as universal playlist/library import from `.csv` (Exportify/Soundiiz/TuneMyMusic) and `.m3u` /
  `.m3u8` files through a single deduplicating pipeline against Navidrome.

## Phase 2 — Release Radar, Wishlist & Library Hygiene

- **Release Friday radar.** Track new releases via Deezer Public API using one-time verified
  `deezer_artist_id` bindings per library artist (with per-artist mute/subscriptions). Deliver a
  paginated digest (5 items per page) with albums/EPs shown first, singles collapsed behind a
  button, and a direct `Download` button with provider selection.
- **Explicit Soulseek miss flow & Wishlist.** Replace automatic peer fallback on Soulseek misses
  with a 2x2 action grid: `Search peers`, `Manual import` (or external source), `Retry in 3 days`
  (adds to SQLite wishlist for periodic background re-checks), and `Cancel`.
- **Semi-automatic library hygiene audit.** Weekly read-only scan detecting case/name artist
  splits, broken `albumartist` separators, missing artwork, and empty/orphan folders. Sends a
  dry-run preview with per-item `Fix` and `Ignore` (whitelist) buttons — never mutates silently.

## Phase 3 — Scrobble Analytics, Wrapped, Recommendations & Optional AI

- **Listening stats & Wrapped cards.** Mount `navidrome.db` read-only (`scrobbles` table) to build
  weekly, monthly, seasonal, and yearly listening reports without Last.fm, plus Pillow-generated
  shareable Wrapped PNG cards with top album artwork.
- **External recommendations.** Surface new artists via Deezer `related` based on recent top
  scrobbles, filtered to exclude artists already in the library, with 1-tap album download.
- **Optional LLM assistant (BYOK).** OpenAI-compatible (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`)
  tool-calling integration that leaves the bot fully functional when unconfigured. Supports
  mood/vibe playlist creation in Navidrome (`createPlaylist`), library/history Q&A, download
  failure diagnosis from `journal`/logs, and hygiene disambiguation. Destructive actions always
  require explicit Telegram confirmation + undo snapshot.
- **Optional Telegram Mini App.** If `MINIAPP_URL` (HTTPS) is configured, expose an optional
  visual layer for Release Friday batch selection, Wrapped charts, and hygiene diffs; keep full
  feature parity in chat for LAN-only setups.

## Backlog

- **Animated album artwork downloads.** Optionally fetch matching animated covers and save one
  video per album alongside the audio. Keep static artwork for tags and fallback, select a
  suitable resolution within a configurable size limit, and let imports finish when artwork
  is unavailable. Evaluate source access and reuse terms before choosing a provider.
