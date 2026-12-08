# Usage

Only users listed in `ALLOWED_USERS` can use the bot. Local imports and library management work without a download provider.

## Inline mode

Enable inline mode in [BotFather](https://t.me/BotFather), then type `@yourbot` in any chat:

| Query | Action |
|---|---|
| `np` | Send the playing track as audio |
| `s` | Share a Navidrome link to the playing track |
| `l` | Send lyrics for the playing track |
| `lib name` | Search library (read-only; tap **Share link** to create a public share) |
| `audio name` | Pick a library track, then tap **Send audio here** to upload & send it |
| `del name` | Delete an album or single track (with confirmation) |
| `song name` | Search Deezer and check the local library |

Start the bot privately once so it can cache audio uploads. Configure [Navidrome sharing](setup.md#inline-mode-and-share-links) for public share links.

## Commands

| Command | Action |
|---|---|
| `/start` | Pin compact inline shortcut buttons |
| `/help` | Quick command & inline reference |
| `/status` | Active downloads, Soulseek state / search cooldown, and Navidrome status |
| `/scan` | Request a Navidrome rescan and report when it finishes |
| `/stats` | Artist, album, track counts and total size |
| `/library [name]` | Browse albums, preview tags, or edit selected fields |
| `/maintain` | Update selected fields (titles, genres, lyrics, artwork) across the library |
| `/retag` | Preview library-wide tag refresh from Deezer + Last.fm (`/retag confirm` / `/retag stop`) |
| `/cleanup` | Preview and remove release folders with no audio left (with confirmation) |
| `/upload` | Open upload page link (if configured) and show pending uploads |
| `/import ID release` | Manually match a staged upload to an album URL or Deezer album ID |
| `/chat [on\|off]` | Opt-in forwarding of Soulseek PMs to your private bot chat (reply to respond) |
| `/provider` | Check optional download provider status |
| `/sharescan` | Trigger an immediate Soulseek share rescan (when enabled) |

## Tagging & selected maintenance

- **`/retag`** refreshes tags from [Deezer](https://www.deezer.com/) and adds [Last.fm](https://www.last.fm/api) genres while preserving audio, existing lyrics, and embedded cover art.
- **`/maintain`** (or **Edit fields** inside `/library`) lets you toggle **Titles**, **Genres**, **Lyrics** (synced via [LRCLIB](https://lrclib.net/), preserving plain text), and **Artwork** (embedded + `cover.jpg`). Tap Lyrics or Artwork twice to switch from **fill** to **replace**.
- Previews are scoped to the initiating user/chat, expire after 2 hours, and refuse to apply if files changed on disk. Confirmation applies the exact previewed values and triggers a Navidrome scan.
- Selected maintenance requires write access and refuses hard-linked files or access ACLs ([details](volume-permissions.md#maintenance-replacement-semantics)).

## Importing your own files

Drop an album ZIP, folder, or individual audio files (`FLAC`, `MP3`, `M4A`, etc.) via:
- The [browser upload page](setup.md#local-imports) (`/upload` or **Upload page** in `/start`, authenticated with `UPLOAD_HTTP_TOKEN`).
- The watched server folder (`bot-data/uploads/`).

Files sent directly as Telegram attachments are not imported (Telegram's Bot API caps downloads at 20 MB).

When files arrive, the owner picks how to import them:
- **Keep original** — preserves bytes, tags, artwork, lyrics, filenames, and folder layout without metadata lookups.
- **Identify** — matches the release on Deezer, writes canonical tags (preserving supplied artwork/lyrics), and fetches missing lyrics/genres.
- `/import <id> <url or Deezer ID>` — manual release override.

Unfinished uploads stay in staging across restarts without startup spam; run `/upload` to reopen their choices. Supported sidecars (artwork, booklets, CUE/LOG, LRC, playlists) move with the album once audio is filed.

## Deleting & cleanup

- Deleting the last audio track of a release (including inside disc subfolders) removes the release folder and any emptied artist folder when only known sidecars remain.
- Run `/cleanup` to preview and remove any existing audio-less release folders, then refresh Navidrome and shares.

## Optional downloads

Enable Soulseek via `slskd` ([provider guide](providers/soulseek.md)), then paste any Tidal, Spotify, Apple Music, Deezer, Shazam, or YouTube link:
- Checks the local library first; queues multiple links in order.
- Add `re` after a link to force a re-download (keeps a backup until the replacement succeeds).
- Prefers lossless with optional lossy fallback; tap **✖ Cancel** at any stage (already-saved tracks stay).
- Cover art is written only after audio lands in the library, so failed or cancelled runs leave no cover-only folders.

Selection policy: [source selection](source-selection.md).
