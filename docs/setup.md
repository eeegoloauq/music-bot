# Setup

Run Music Bot alongside an existing Navidrome server with Docker Compose. The base installation
supports local imports, tagging, metadata lookup and library actions without a download provider.

## Requirements

- A Telegram bot token from [BotFather](https://t.me/BotFather) and your numeric Telegram user ID.
- A Navidrome account and write access to the music library on the Docker host.

Navidrome runs separately. [compose.yaml](../compose.yaml) starts Music Bot.

## Configure and start

1. Save [compose.yaml](../compose.yaml) and [.env.example](../.env.example) in one directory.
   Rename `.env.example` to `.env`.
2. Fill in these values in `.env`:

   | Setting | Value |
   |---|---|
   | `TG_TOKEN` | Token from BotFather |
   | `ALLOWED_USERS` | Comma-separated Telegram user IDs allowed to use the bot |
   | `NAVIDROME_URL` | Navidrome address reachable from the bot container |
   | `NAVIDROME_USER`, `NAVIDROME_PASS` | Navidrome credentials |
   | `MUSIC_LIBRARY_DIR` | Absolute host path to the music library |
   | `MUSICBOT_UID`, `MUSICBOT_GID` | Bot state owner and music library group, as numeric IDs |

   Keep `DOWNLOAD_PROVIDER=none` for local library management.
   For Navidrome on the Docker host, use `http://host.docker.internal:4533`. For containers on a
   shared Docker network, use the Navidrome service name. `localhost` points to the bot container.
3. Create `bot-data` with the selected owner and group. Ensure the library is writable by that
   user or group. Follow [volume permissions](volume-permissions.md), including migration
   instructions for existing installs.
4. Start and check the bot:

   ```sh
   docker compose up -d
   docker compose ps
   docker compose logs --tail=50 music-bot
   ```

   Send `/start`, `/stats` and `/provider`. The provider status should say that none is configured;
   local imports and library actions remain available.

All base options and defaults are in [.env.example](../.env.example). Keep `.env` private.

## Local imports

The optional browser page accepts ZIP archives and individual audio files, including MP3, M4A
and FLAC. It feeds the same importer and reports results in Telegram. It runs inside Music Bot
and needs no separate download provider or container.

For browser uploads, set `UPLOAD_HTTP_PORT` and `UPLOAD_HTTP_TOKEN` in `.env`, enable the
commented port mapping under `music-bot` in [compose.yaml](../compose.yaml), and set
`UPLOAD_WEB_URL` to the address users can open from their devices. Generate a token with
`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`. For example:

```dotenv
UPLOAD_HTTP_PORT=8080
UPLOAD_HTTP_TOKEN=replace-with-your-generated-token
UPLOAD_WEB_URL=https://music.example.com
```

Replace the example address with your HTTPS reverse proxy URL, then recreate the service.
Compose leaves the port unpublished until enabled; its commented mapping binds the host port
to loopback. Configure your proxy to reach that host port. HTTPS protects the token and audio
in transit. **Upload page** appears in `/start`, `/help`, `/upload` and import suggestions.
`UPLOAD_WEB_URL` controls the Telegram link; `UPLOAD_HTTP_PORT` starts the server. The bot cannot
infer a user-reachable address from the listen port.

The server refuses to start without `UPLOAD_HTTP_TOKEN`. Enter the token on the upload page;
the browser sends it in the `Authorization` header and keeps it only in the open page. The
static entry page is public, while uploads require the token before the server parses the body
or creates files. Do not include the token in `UPLOAD_WEB_URL`. The bot's upload size limits
apply; Telegram's cloud file-download limit does not apply to this page.

Alternatively, copy an album ZIP, a folder of tracks or an individual audio file into
`bot-data/uploads/`. The bot creates this folder; Samba and SFTP work too. Without a page URL,
`/upload` and **Import files** open short instructions and a setup link.

After upload, choose **Keep original files** or **Identify release** in Telegram. Keeping originals
requires no metadata lookup; release identification applies matching Deezer metadata.
See [import choices](usage.md#importing-your-own-files).

## Inline mode and share links

Enable inline mode with `/setinline` in BotFather. Type `@yourbot` in any chat or use the
shortcut buttons in `/start`.

For Navidrome share links, set `NAVIDROME_PUBLIC_URL` and enable sharing in Navidrome
(`ND_ENABLESHARING=true`). The Navidrome account also needs permission to share.

To enable background precaching of the now-playing track without posting temporary audio messages
to your private chat, create a private channel, add the bot as admin, and set
`INLINE_CACHE_CHAT_ID` to its numeric ID (e.g. `-1001234567890`).

## Optional features

Listening stats and Rewind cards (`NAVIDROME_DB_PATH`, `REWIND_*`), Release Friday radar
(`RADAR_*`), wishlist retries (`WISHLIST_RETRY_DAYS`), hygiene schedule (`HYGIENE_INTERVAL_DAYS`),
and the optional BYOK LLM assistant (`LLM_*`) are documented in [.env.example](../.env.example).

## Optional downloads

Choose a [download provider](providers) and follow its setup guide.
Download providers and library sharing are explicitly configured separately.
A link with no available provider still identifies the release and checks the library, then offers
import and setup instructions. It does not queue a future download.

## Without Docker

From a checkout, with Python 3.12+ and uv. Install the `flac` command to repair missing
FLAC sample counts during matched imports. The Docker image includes it.

```sh
uv sync --frozen
cp .env.example .env
# Fill in .env, including the direct-run paths described below.
uv run --frozen python src/bot.py
```

Set `MUSIC_DIR` to your library, `UPLOAD_DIR` and `JOURNAL_PATH` to writable intake/state paths.
`MUSIC_LIBRARY_DIR` is the host mount setting used by Compose. The base Python installation
omits the Soulseek API package. See [provider setup](providers/soulseek.md#without-docker)
when you need it.

## Upgrading and rollback

Save the previous image tag, Compose files and private configuration before upgrading. Existing
slskd installations need the [optional provider configuration](providers/soulseek.md).
If switching to the base-only stack, explicitly stop the old slskd service; removing it from
a Compose file does not stop an existing container. Keep its configuration and download staging.
Preserve music and `bot-data`, including unfinished-download journals.

After upgrading, check the service health, `/start`, `/stats` and a local import. If those fail,
restore the previous image and Compose files, recreate the service, and repeat the checks.
