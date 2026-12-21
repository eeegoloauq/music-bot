# Roadmap

Larger work that shouldn't be done in passing. Remove an item when it ships.

## Backlog

- **Optional Telegram Mini App.** Deferred (interactive Replay + Milestones UI is planned for Legato instead). If `MINIAPP_URL` (HTTPS) is later configured, expose an optional visual layer while keeping full feature parity in chat.
- **Animated album artwork downloads.** Optionally fetch matching animated covers and save one video per album alongside the audio. Keep static artwork for tags and fallback, select a suitable resolution within a configurable size limit, and let imports finish when artwork is unavailable. Evaluate source access and reuse terms before choosing a provider.
- **Lossy -> lossless upgrade queue.** Filter library albums that exist only in lossy formats (MP3/AAC/M4A) and queue selected releases into `/wishlist` for lossless replacement (reusing the existing backup-until-replaced flow).
- **Playlist import by URL (Apple Music / YouTube).** Deezer and Spotify (embed, up to 100 tracks) playlist URLs are supported. Extend to Apple Music and YouTube links if reliable public metadata extraction is available.
