# Music Bot

A Telegram bot for managing your [Navidrome](https://www.navidrome.org/) music library.

[![Release](https://img.shields.io/github/v/release/eeegoloauq/music-bot?label=release)](https://github.com/eeegoloauq/music-bot/releases/latest)
[![Tests](https://img.shields.io/github/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/eeegoloauq/music-bot/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

- **Inline sharing & playback** — send the playing track as audio, its lyrics, or an on-demand Navidrome share link to any chat.
- **Local imports** — drop album ZIPs or audio files via the [upload page](docs/setup.md#local-imports) or watched folder; keep originals or identify & tag from [Deezer](https://www.deezer.com/).
- **Tag & media maintenance** — preview album or library tag refreshes (Deezer + [Last.fm](https://www.last.fm/api) genres), fill or replace artwork and synced lyrics ([LRCLIB](https://lrclib.net/)).
- **Library cleanup & control** — remote track/album delete with confirmation, audio-less release folder cleanup (`/cleanup`), tracked Navidrome rescans (`/scan`), and live service status (`/status`).
- **Optional downloads** — paste a music link to download through a configured [provider](docs/providers) (Soulseek via `slskd`, including opt-in PM forwarding via `/chat`).

## Setup

1. Save [compose.yaml](compose.yaml) and [.env.example](.env.example) in one directory and rename `.env.example` to `.env`.
2. Follow the [setup guide](docs/setup.md) to configure credentials, library mounts, and permissions.
3. Run `docker compose up -d`, then send `/start` to your bot.

## Usage

Enable inline mode in [BotFather](https://t.me/BotFather), then type `@yourbot` in any chat:

| Query | Action |
|---|---|
| `np` | Send the playing track as audio |
| `s` | Share a Navidrome link to the playing track |
| `l` | Send lyrics for the playing track |
| `lib name` | Search library (read-only; tap **Share link** to create a public share) |
| `audio name` | Pick a library track and send it as audio |
| `del name` | Delete a track or album (with confirmation) |

**Commands:** `/status` (downloads & services), `/scan` (rescan Navidrome with completion feedback), `/stats` (library size), `/library` (browse & edit an album), `/maintain` (update selected fields), `/retag` (preview & apply full tag refresh), `/cleanup` (preview & remove audio-less folders), `/upload` (upload link & pending imports), `/chat` (opt-in Soulseek PMs).

[Full usage guide](docs/usage.md) · [Providers](docs/providers) · [Configuration](.env.example) · [Roadmap](ROADMAP.md)

## Development

Python 3.12+, [uv](https://docs.astral.sh/uv/):

```sh
uv sync --frozen --extra soulseek
uv run --no-sync pytest
```

Tests run offline against stubbed services. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
