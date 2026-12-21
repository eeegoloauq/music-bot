# Usage

Only users listed in `ALLOWED_USERS` can use the bot. Local imports and library management work without a download provider.

## Inline mode

Enable inline mode in [BotFather](https://t.me/BotFather), then type `@yourbot` in any chat:

| Query | Action |
|---|---|
| *(empty)* | Now playing (send audio, share link, lyrics) |
| `s <query>` | Search library to share audio or a public link |
| `del <query>` | Delete an album or single track (with confirmation) |
| `<query>` | Search Deezer (3+ characters) and check the local library |

Start the bot privately once so it can cache audio uploads. Set `INLINE_CACHE_CHAT_ID` for silent background precaching, and configure [Navidrome sharing](setup.md#inline-mode-and-share-links) for public share links.

## Commands

Menu commands:

| Command | Action |
|---|---|
| `/tools` | Library tools menu (rescan, cleanup, retag, maintain, hygiene, wishlist, discover, stats, backup, import) |
| `/stats` | Listening stats, Rewind cards, and yearly playlists |
| `/releases` | Release Friday radar digest (new releases from library artists) |
| `/settings` | Providers, download/Navidrome status, library tools, and help |
| `/help` | Quick command and inline reference |

Additional shortcuts:

| Command | Action |
|---|---|
| `/start` | Pin compact inline shortcut buttons |
| `/status` | Active downloads, Soulseek state / search cooldown, and Navidrome status |
| `/scan` | Request a Navidrome rescan and report when it finishes |
| `/library [name]` | Browse albums, preview tags, or edit selected fields |
| `/discover` | Artist and album recommendations based on listening history |
| `/wishlist` | Manage releases queued for periodic retry |
| `/hygiene` | Dry-run library audit (artist splits, separators, missing art, orphan folders) |
| `/cleanup` | Preview and remove release folders with no audio left (with confirmation) |
| `/maintain` | Update selected fields (titles, genres, lyrics, artwork) across the library |
| `/retag` | Preview library-wide tag refresh from Deezer + Last.fm (`/retag confirm` / `/retag stop`) |
| `/backup` | Export a catalog backup (`library.json` and `library.md`) |
| `/upload` | Open upload page link (if configured) and show pending uploads |
| `/import ID release` | Manually match a staged upload to an album URL or Deezer album ID |
| `/ask <question>` | Ask the optional BYOK LLM assistant about your library, logs, or playlists |
| `/provider` | Check optional download provider status |
| `/chat [on\|off]` | Opt-in forwarding of Soulseek PMs to your private bot chat (reply to respond) |
| `/sharescan` | Trigger an immediate Soulseek share rescan (when enabled) |

## Stats, discovery & radar

- **`/stats`** reads Navidrome's SQLite DB when `NAVIDROME_DB_PATH` is mounted read-only (see [.env.example](../.env.example)), generates shareable Rewind PNG cards, and can create or update yearly Navidrome playlists. With `REWIND_AUTO_ENABLED=true`, the yearly Rewind album is delivered once in December.
- **`/releases`** checks Deezer for new releases from library artists (syncs automatically on first run and on the configured schedule).
- **`/discover`** suggests artists and albums based on your library and play history.
- **`/ask`** is inactive unless `LLM_BASE_URL`, `LLM_API_KEY`, and `LLM_MODEL` are configured. Playlist proposals always show a preview before saving and keep an undo snapshot.

## Tagging, hygiene & backups

- **`/hygiene`** runs a read-only audit and offers per-item **Fix** or **Ignore** actions.
- **`/retag`** refreshes tags from [Deezer](https://www.deezer.com/) and adds [Last.fm](https://www.last.fm/api) genres while preserving audio, existing lyrics, and embedded cover art, saving an undo snapshot.
- **`/maintain`** (or **Edit fields** inside `/library`) lets you toggle **Titles**, **Genres**, **Lyrics** (synced via [LRCLIB](https://lrclib.net/), preserving plain text), and **Artwork** (embedded + `cover.jpg`). Tap Lyrics or Artwork twice to switch from **fill** to **replace**.
- Previews are scoped to the initiating user/chat, expire after 2 hours, and refuse to apply if files changed on disk. Confirmation applies the exact previewed values and triggers a Navidrome scan.
- Selected maintenance requires write access and refuses hard-linked files or access ACLs ([details](volume-permissions.md#maintenance-replacement-semantics)).
- **`/backup`** sends `library.json` and `library.md` (and runs on a schedule when enabled). Sending a `.json`, `.csv`, `.m3u`, or `.m3u8` file to the bot diffs it against the library and offers to queue missing tracks. Pasting a public Deezer (`deezer.com/playlist/<id>`) or Spotify (`open.spotify.com/playlist/<id>`, up to 100 tracks via embed) playlist URL does the same and can create or update the Navidrome playlist after downloading.

## Importing your own files

Drop an album ZIP, folder, or individual audio files (`FLAC`, `MP3`, `M4A`, etc.) via:
- The [browser upload page](setup.md#local-imports) (`/upload` or **Upload page** in `/start`, authenticated with `UPLOAD_HTTP_TOKEN`).
- The watched server folder (`bot-data/uploads/`).

Files sent directly as Telegram attachments are not imported (Telegram's Bot API caps downloads at 20 MB).

When files arrive, the owner picks how to import them:
- **Keep original**: preserves bytes, tags, artwork, lyrics, filenames, and folder layout without metadata lookups.
- **Identify**: matches the release on Deezer, writes canonical tags (preserving supplied artwork/lyrics), and fetches missing lyrics/genres.
- `/import <id> <url or Deezer ID>`: manual release override.

Unfinished uploads stay in staging across restarts without startup spam; run `/upload` to reopen their choices. Supported sidecars (artwork, booklets, CUE/LOG, LRC, playlists) move with the album once audio is filed.

## Deleting & cleanup

- Deleting the last audio track of a release (including inside disc subfolders) removes the release folder and any emptied artist folder when only known sidecars remain.
- Run `/cleanup` to preview and remove any existing audio-less release folders, then refresh Navidrome and shares.

## Optional downloads

Enable Soulseek via `slskd` ([provider guide](providers/soulseek.md)), then paste any Tidal, Spotify, Apple Music, Deezer, Shazam, or YouTube link:
- Checks the local library first; queues multiple links in order.
- Add `re` after a link to force a re-download (keeps a backup until the replacement succeeds).
- Prefers lossless with optional lossy fallback; verifies downloaded FLACs with `flac -t` before filing (falling back to another peer on corruption); tap **Cancel** at any stage (already-saved tracks stay).
- On a miss, choose **Search peers**, **Manual import**, **Retry in N days** (`/wishlist`), or **Cancel**.
- Cover art is written only after audio lands in the library, so failed or cancelled runs leave no cover-only folders.

Selection policy: [source selection](source-selection.md).
