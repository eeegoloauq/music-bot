# Roadmap

Larger work that shouldn't be done in passing. Remove an item when it ships.

## Phase 3 — Scrobble Analytics, Rewind, Recommendations & Optional AI

Detailed visual and technical specification: `docs/phase3-spec.md`.

- **Listening stats, Rewind cards & Year playlist.** Read-only `navidrome.db` (`scrobbles`, `media_file`, `media_file_tags` + `tag`) for weekly, monthly, yearly, and all-time reports in `/stats`, pure-Pillow 9:16 editorial Rewind PNG cards (with Deezer artist portraits and seamless alpha-feathered photo dissolves), and 1-tap `Rewind YYYY` playlist creation via Navidrome `createPlaylist`.
- **External recommendations.** Surface new artists via Deezer `related` based on recent top scrobbles, filtered to exclude artists already in the library, with 1-tap album download.
- **Optional LLM assistant (BYOK).** OpenAI-compatible (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`) tool-calling integration that leaves the bot fully functional when unconfigured. Supports mood/vibe playlist creation in Navidrome (`createPlaylist`), library/history Q&A, download failure diagnosis from `journal`/logs, and hygiene disambiguation. Destructive actions always require explicit Telegram confirmation + undo snapshot.

## Backlog

- **Optional Telegram Mini App.** Deferred (interactive Replay + Milestones UI is planned for Legato instead). If `MINIAPP_URL` (HTTPS) is later configured, expose an optional visual layer while keeping full feature parity in chat.
- **Animated album artwork downloads.** Optionally fetch matching animated covers and save one video per album alongside the audio. Keep static artwork for tags and fallback, select a suitable resolution within a configurable size limit, and let imports finish when artwork is unavailable. Evaluate source access and reuse terms before choosing a provider.
