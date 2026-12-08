# Music Bot

A Telegram bot for managing your [Navidrome](https://www.navidrome.org/) music library.

[![Release](https://img.shields.io/github/v/release/eeegoloauq/music-bot?label=release)](https://github.com/eeegoloauq/music-bot/releases/latest)
[![Tests](https://github.com/eeegoloauq/music-bot/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/eeegoloauq/music-bot/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

- Share playing tracks, lyrics, and Navidrome links inline.
- Import ZIPs and audio via browser upload or watched folder.
- Preview & update tags, genres, artwork, and synced lyrics.
- Delete tracks/albums, clean up empty folders, and track scans.
- Optional Soulseek downloads & PMs via [slskd](docs/providers/soulseek.md).

[Full feature & command reference →](docs/usage.md)

## Setup

1. Save [compose.yaml](compose.yaml) and [.env.example](.env.example) in one directory and rename `.env.example` to `.env`.
2. Follow the [setup guide](docs/setup.md) to configure credentials, library mounts, and permissions.
3. Run `docker compose up -d`, then send `/start` to your bot.

## Quick start

Enable inline mode in [BotFather](https://t.me/BotFather), then type `@yourbot` in any chat:

| Query | Action |
|---|---|
| `np` | Playing track as audio |
| `s` | Share link for playing track |
| `l` | Lyrics for playing track |
| `lib name` | Search library & share on tap |
| `audio name` | Search library & send audio |
| `del name` | Delete track or album |

Main commands: `/status`, `/scan`, `/stats`, `/library`, `/maintain`, `/retag`, `/cleanup`, `/upload`, `/chat`.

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
