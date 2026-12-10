# Music Bot

A Telegram bot for managing your [Navidrome](https://www.navidrome.org/) music library. Pairs with [Legato](https://github.com/eeegoloauq/legato).

[![Release](https://img.shields.io/github/v/release/eeegoloauq/music-bot?label=release)](https://github.com/eeegoloauq/music-bot/releases/latest)
[![Tests](https://img.shields.io/github/actions/workflow/status/eeegoloauq/music-bot/tests.yml?branch=main&label=tests)](https://github.com/eeegoloauq/music-bot/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

![Rewind 2026 cards](docs/assets/rewind-showcase.png)

- Share playing tracks and lyrics from any chat.
- Listening stats, Rewind cards, and yearly playlists.
- Release radar, artist discovery, and retry wishlist.
- Library hygiene audit, empty-folder cleanup, and safe tag/cover/lyrics updates with undo.
- Scheduled catalog backups (JSON/Markdown) and playlist/export import (JSON, CSV, M3U).
- Add music via browser upload, watched folder, or [Soulseek](docs/providers/soulseek.md).
- Optional LLM assistant for playlists and library Q&A.

[Full feature & command reference ->](docs/usage.md)

## Setup

1. Save [compose.yaml](compose.yaml) and [.env.example](.env.example) in one directory and rename `.env.example` to `.env`.
2. Follow the [setup guide](docs/setup.md) to configure credentials, library mounts, and permissions.
3. Run `docker compose up -d`, then send `/start` to your bot.

## Quick start

Enable inline mode in [BotFather](https://t.me/BotFather), then type `@yourbot` in any chat:

| Query | Action |
|---|---|
| *(empty)* | Now playing (audio, share link, lyrics) |
| `s <query>` | Share audio or link from library |
| `del <query>` | Delete track or album |
| `<query>` | Search Deezer to download |

Main commands: `/library`, `/releases`, `/stats`, `/upload`, `/settings`.

[Usage & specs](docs/usage.md) · [Providers](docs/providers) · [Configuration](.env.example) · [Roadmap](ROADMAP.md)

## Development

Python 3.12+, [uv](https://docs.astral.sh/uv/):

```sh
uv sync --frozen --extra soulseek
uv run --no-sync pytest
```

Tests run offline against stubbed services. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
