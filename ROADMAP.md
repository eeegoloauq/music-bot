# Roadmap

Larger work that shouldn't be done in passing. Remove an item when it ships.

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
