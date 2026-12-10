# Music Bot

A Telegram bot for managing your [Navidrome](https://www.navidrome.org/) music library.

[![Release](https://img.shields.io/github/v/release/eeegoloauq/music-bot?label=release)](https://github.com/eeegoloauq/music-bot/releases/latest)
[![Tests](https://github.com/eeegoloauq/music-bot/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/eeegoloauq/music-bot/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

![Rewind 2026 cards](docs/assets/rewind-showcase.png)

- **Listening stats & Rewind cards** — read-only `navidrome.db` reports (`/stats`), 9:16 Pillow Rewind PNG cards, 1-tap `Rewind YYYY` Navidrome playlists, and a read-only `/api/rewind` JSON endpoint.
- **Inline sharing** — send playing tracks as audio, lyrics, or Navidrome links from any chat.
- **Release Radar, Discover & Wishlist** — weekly Deezer release digests (`/releases`), related-artist discovery (`/discover`), and background retry wishlist (`/wishlist`).
- **Library hygiene & safe retagging** — dry-run audit (`/hygiene`), scoped field updates (`/maintain`), full retag (`/retag`) with undo snapshots, and catalog backup/import (JSON/CSV/M3U).
- **Local uploads & optional downloads** — browser drop page, watched folder intake, optional Soulseek via [slskd](docs/providers/soulseek.md), and optional BYOK OpenAI-compatible assistant (`/ask`).

[Full feature & command reference →](docs/usage.md)

## Setup

1. Save [compose.yaml](compose.yaml) and [.env.example](.env.example) in one directory and rename `.env.example` to `.env`.
2. Follow the [setup guide](docs/setup.md) to configure credentials, library mounts, and permissions.
3. Run `docker compose up -d`, then send `/start` to your bot.

## Quick start

Enable inline mode in [BotFather](https://t.me/BotFather), then type `@yourbot` in any chat:

| Query | Action |
|---|---|
| *(empty)* | Playing track as audio, share link & lyrics |
| `np` | Playing track as audio |
| `s` | Share link for playing track |
| `l` | Lyrics for playing track |
| `lib name` | Search library & share on tap |
| `audio name` | Search library & send audio |
| `del name` | Delete track or album |

Main menu commands: `/library`, `/releases`, `/stats`, `/upload`, `/settings` (plus `/discover`, `/wishlist`, `/hygiene`, `/ask`, `/backup`).

[Usage & specs](docs/usage.md) · [Providers](docs/providers) · [Configuration](.env.example) · [Roadmap](ROADMAP.md)

## Companion Player — [Legato](https://github.com/eeegoloauq/legato)

Built to pair with **[Legato](https://github.com/eeegoloauq/legato)**, a fast native Qt/QML desktop client for Navidrome. Playlists created by Music Bot (`Rewind YYYY`, AI vibe playlists) appear natively in Legato, and `/api/rewind` exposes the same listening analytics for future Replay views.

## Development

Python 3.12+, [uv](https://docs.astral.sh/uv/):

```sh
uv sync --frozen --extra soulseek
uv run --no-sync pytest
```

Tests run offline against stubbed services. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
