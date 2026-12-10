# Music Bot

A Telegram bot for managing your [Navidrome](https://www.navidrome.org/) music library. Pairs with [Legato](https://github.com/eeegoloauq/legato).

[![Release](https://img.shields.io/github/v/release/eeegoloauq/music-bot?label=release)](https://github.com/eeegoloauq/music-bot/releases/latest)
[![Tests](https://img.shields.io/github/actions/workflow/status/eeegoloauq/music-bot/tests.yml?branch=main&label=tests)](https://github.com/eeegoloauq/music-bot/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

![Rewind 2026 cards](docs/assets/rewind-showcase.png)

- Share playing tracks, lyrics, and Navidrome links inline.
- Generate 9:16 Rewind cards, listening reports, and yearly playlists from `navidrome.db`.
- Track new releases, discover related artists, and retry misses via wishlist.
- Audit library hygiene, update tags/artwork/lyrics with undo, and back up catalogs.
- Import ZIPs and audio via browser upload or watched folder.
- Optional Soulseek downloads via [slskd](docs/providers/soulseek.md) and BYOK AI assistant.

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
