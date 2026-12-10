# Phase 3 Implementation Spec (Rewind, Recommendations & Optional LLM)

Scope: implement Phase 3 items **1 (Listening Stats & Rewind)**, **2 (External Recommendations)**, and **3 (Optional BYOK LLM Assistant)**.
**Out of scope / deferred:** Telegram Mini App / widgets (interactive Replay + Milestones UI will live in Legato instead).

---

## 1. Listening Stats, Rewind Cards & Year Playlist

### Data source (`navidrome.db` read-only)
- Mount the Navidrome data directory read-only (e.g. `NAVIDROME_DB_PATH=/navidrome-data/navidrome.db`, mounting the directory `:ro` so SQLite WAL `-wal`/`-shm` files are readable; gracefully fall back to `immutable=1` if readonly WAL cannot open, and degrade cleanly to Subsonic API / library-only stats when unconfigured).
- Verified Navidrome 0.65+ schema:
  - `scrobbles(id, media_file_id, user_id, submission_time)` — `submission_time` is Unix epoch seconds. Skips are not recorded (Subsonic/Last.fm rule: >=50% or >=4 min), so listening time is `SUM(media_file.duration)` across scrobbles.
  - `media_file(id, path, title, album, artist, album_artist, album_id, duration, size, suffix, year, original_year, created_at, ...)`
  - **Genres live in `media_file_tags` + `tag`**, NOT the legacy `media_file.genre` column:
    `JOIN media_file_tags mft ON mft.media_file_id = s.media_file_id JOIN tag t ON t.id = mft.tag_id WHERE t.tag_name = 'genre'`.
  - **Streamed volume & Lossless %:** `SUM(media_file.size)` across scrobbles (in GB) and lossless ratio where `lower(suffix) IN ('flac','alac','wav','aiff','dsf','wv')`.
  - **Listening streak:** longest consecutive active-day run in the selected window (respecting `TZ` / local offset).

### Bot UX (`/stats`)
- Inline period selector: `Week`, `Month`, selectable `Year` (e.g. `2026`), `All Time`.
- Fast text summary in-place (`edit_message_text`) with consistent bottom footer (`Back` left when opened from `/settings`).
- Action buttons:
  - **Generate Rewind cards (PNG)** — sends media group scaled to period:
    - **Week:** 1 compact summary card.
    - **Month:** 2–3 cards (Summary, Top Artists/Albums, Top Songs).
    - **Year / All Time:** full 8-card editorial album (`send_media_group`).
  - **Create `Rewind YYYY` playlist** — creates/updates a Navidrome playlist (`createPlaylist` / `updatePlaylist` via Subsonic API) with the top 50–100 tracks of the period so it immediately appears in Navidrome & Legato.

### Approved Visual Spec for Rewind PNG Cards (`Pillow`)
- **Renderer:** pure `Pillow` + 1 bundled clean sans-serif font with Cyrillic + Latin support (e.g. `Inter`). No Playwright, Chromium, Cairo, or WeasyPrint.
- **Format:** strictly **9:16 (`1080×1920`)**, English copy.
- **Editorial style (no clutter):**
  - **NO glassmorphism boxes, NO borders, NO bottom footers, NO em-dashes, NO slop commentary, NO rank numbers (`1–5`) in lists.**
  - Top bar (`~4.5%` from top): period label on left (`Rewind '26`, `Week · ...`, `Month · ...`), brand on right from `REWIND_BRAND` env var (default `eeegoloauq/music-bot`, can be cleared).
  - Content sits strictly in the **upper `~12%–68%`** in a narrow left-aligned editorial column.
  - **Seamless photo dissolve (critical — zero hard horizontal seam):**
    1. Fill canvas with a muted dominant color sampled from the hero photo + soft full-bleed blurred ambient wash (`GaussianBlur`, low opacity).
    2. Anchor the **crisp, unblurred** hero photo at the bottom (`~54%–66%` height) and composite it using a **long, smooth multi-stop vertical alpha gradient** on its top edge (0% -> 3% -> 18% -> 52% -> 86% -> 100%) so the photo melts seamlessly into the top atmosphere behind the text.
  - **Real artist portraits:** fetch `picture_xl` from Deezer Public API (`/search/artist`) with local on-disk caching (fallback to artist's top album cover only if unavailable). Use circular crops for artists and rounded-square crops for albums/tracks.
- **8-card Year / All Time set:**
  1. **Your YYYY** (solid luminous teal gradient): total minutes (largest) -> hours (medium) -> days (smaller); `#1 artist` with inline circular portrait + artist/album/play counts; top-3 genres each with an inline square album cover.
  2. **Top Artist** (artist portrait dissolve): `#1 artist` inline avatar, `rose to #1 out of N artists`, minutes, plays.
  3. **Top Artists** (portrait dissolve): vertical list of 5 artists (circular portraits + name + minutes & plays, no rank numbers).
  4. **Top Artist by Month** (portrait dissolve): compact vertical `Jan..Dec` list (short month + tiny circular portrait + artist name).
  5. **Top Albums** (#1 album cover dissolve): vertical list of 5 albums (square covers + title + artist & plays, no rank numbers).
  6. **Top Songs** (#1 track cover dissolve): vertical list of 5 tracks (square covers + title + artist & plays, no rank numbers).
  7. **Top Genres & Self-Host** (deep blue/indigo gradient): top-5 genres cascading in opacity (`1.0 -> 0.82 -> 0.64 -> 0.46 -> 0.30`), followed vertically below by `XXX GB streamed`, `XX% Lossless`, `N-day listening streak`.
  8. **Summary** (artist portrait dissolve): top-left vertical stack of circular Top Artist + square Top Album + square Top Song, with large bold `YYYY` stamp at bottom-left over the crisp portrait.

---

## 2. External Recommendations
- Use recent top scrobbled artists from `navidrome.db` (or Subsonic `getAlbumList2?type=frequent/recent` fallback) -> query Deezer `/artist/{id}/related`.
- Filter out artists already present in the local library (case/punctuation-normalized) and previously dismissed artists (persisted in `store.py`).
- Present paginated recommendations with top album preview and 1-tap `Download` (or Deezer link / preview only when no download provider is configured).

---

## 3. Optional LLM Assistant (BYOK)
- Configured via `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` (OpenAI-compatible `/chat/completions` with tool calling). Completely inactive and zero overhead when unset.
- Start with safe tools:
  - Read-only Q&A over library catalog and `navidrome.db` listening history.
  - Vibe/mood playlist builder -> creates a playlist in Navidrome via `createPlaylist` (preview tracklist + confirm button before creating).
  - Download failure diagnosis from `pending-downloads.json` / recent logs.
  - Hygiene disambiguation help.
- Any destructive/mutating tool action must always require explicit Telegram button confirmation and create an undo snapshot first.
