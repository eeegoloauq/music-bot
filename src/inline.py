import asyncio
import logging
import os
import re
import time
from collections import OrderedDict
from io import BytesIO
from uuid import uuid4

from telegram import (
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InlineQueryResultsButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputTextMessageContent,
    Update,
)
from telegram.error import RetryAfter, TelegramError
from telegram.ext import ContextTypes
import mutagen
from mutagen.flac import FLAC
from mutagen.mp4 import MP4

import config
from config import ALLOWED_USERS, MUSIC_DIR, NAVI_PUBLIC_URL
from library.files import AUDIO_EXTS as _AUDIO_EXTS, _title_from_filename
import metadata
import navidrome
import navidrome_index

logger = logging.getLogger(__name__)

# Bounded caches — evict oldest when full
_CACHE_MAX = 2000

# song_id -> telegram file_id
_file_id_cache: OrderedDict[str, str] = OrderedDict()
# song_id -> asyncio.Event (signals upload completion)
_upload_events: dict[str, asyncio.Event] = {}
# songs that failed upload — skip retries for 1 hour
_upload_failed: dict[str, float] = {}  # song_id -> monotonic timestamp
_UPLOAD_FAILED_TTL = 3600  # seconds

_TG_MAX_AUDIO_BYTES = 50 * 1024 * 1024  # Telegram bot upload limit
# entry_id -> share URL
_share_url_cache: OrderedDict[str, str] = OrderedDict()
# Selection tokens hold only metadata; searching never uploads audio or creates shares.
_audio_choices: OrderedDict[str, tuple[int, dict]] = OrderedDict()
_share_choices: OrderedDict[str, tuple[int, str, str]] = OrderedDict()


def _cache_set(cache: OrderedDict, key: str, value) -> None:
    """Set a value in a bounded OrderedDict cache."""
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _CACHE_MAX:
        cache.popitem(last=False)


_DELETE_PREFIX = "delete:"

_ALBUM_URL_RE = re.compile(
    r"(?:tidal\.com|(?:www\.)?deezer\.com)/album/(\d+)",
    re.IGNORECASE,
)

# Cache now-playing to avoid repeated Navidrome calls during rapid inline re-queries
_np_cache: list[dict] = []
_np_cache_time: float = 0
_NP_CACHE_TTL = 2  # seconds



def _find_album_id_in_dir(album_dir: str) -> str:
    """Find the album ID stored in any audio file's comment tag.
    Matches both Deezer (current) and Tidal (legacy) URL patterns.
    """
    indexed = navidrome_index.find_album_id_for_dir(album_dir, MUSIC_DIR)
    if indexed is not None:
        return indexed
    if not os.path.isdir(album_dir):
        return ""
    try:
        for f in os.scandir(album_dir):
            if not f.is_file():
                continue
            ext = os.path.splitext(f.name)[1].lower()
            try:
                if ext == ".flac":
                    comment = next(iter(FLAC(f.path).get("comment") or []), "")
                elif ext == ".m4a":
                    comment = next(iter(MP4(f.path).get("\xa9cmt") or []), "")
                else:
                    continue
                m = _ALBUM_URL_RE.search(comment)
                if m:
                    return m.group(1)
            except Exception:
                continue
    except OSError:
        pass
    return ""


def _read_lyrics_from_file(filepath: str) -> str | None:
    """Read plain or synced lyrics from a FLAC/M4A file."""
    try:
        ext = os.path.splitext(filepath)[1].lower()
        if ext == ".flac":
            tags = FLAC(filepath)
            for key in ("lyrics", "unsyncedlyrics"):
                val = tags.get(key)
                if val:
                    return val[0]
        elif ext == ".m4a":
            tags = MP4(filepath)
            val = tags.get("\xa9lyr")
            if val:
                return val[0]
    except Exception:
        pass
    return None


async def _get_now_playing_cached() -> list[dict] | None:
    """Get now-playing from cache or Navidrome. Returns list or None on error."""
    global _np_cache, _np_cache_time
    if _np_cache and (time.monotonic() - _np_cache_time) < _NP_CACHE_TTL:
        return _np_cache
    try:
        playing = await navidrome.get_now_playing()
        _np_cache = playing
        _np_cache_time = time.monotonic()
        return playing
    except Exception:
        return None


def _album_pid(path: str, ext: str) -> str:
    """Deezer/Tidal album ID from the file's comment tag, or ``""``."""
    try:
        if ext == ".flac":
            comment = next(iter(FLAC(path).get("comment") or []), "")
        elif ext == ".m4a":
            comment = next(iter(MP4(path).get("\xa9cmt") or []), "")
        else:
            comment = ""
        m = _ALBUM_URL_RE.search(comment)
        return m.group(1) if m else ""
    except Exception:
        return ""


def _search_local_albums(query: str, limit: int = 5) -> list[dict]:
    """Search local music library for albums matching query.

    Returns list of {artist, album, path, tracks, album_pid}.
    """
    indexed = navidrome_index.search_local_albums(query, MUSIC_DIR, limit=limit)
    if indexed is not None:
        return indexed
    query_lower = query.lower()
    results = []
    try:
        for artist_entry in os.scandir(MUSIC_DIR):
            if not artist_entry.is_dir() or artist_entry.name.startswith((".", "lost")):
                continue
            for album_entry in os.scandir(artist_entry.path):
                if not album_entry.is_dir():
                    continue
                combined = f"{artist_entry.name} {album_entry.name}".lower()
                if query_lower in combined:
                    track_count = 0
                    album_pid = ""
                    for f in os.scandir(album_entry.path):
                        if not f.is_file():
                            continue
                        ext = os.path.splitext(f.name)[1].lower()
                        if ext in _AUDIO_EXTS:
                            track_count += 1
                            if not album_pid:
                                album_pid = _album_pid(f.path, ext)
                    results.append({
                        "artist": artist_entry.name,
                        "album": album_entry.name,
                        "path": album_entry.path,
                        "tracks": track_count,
                        "album_pid": album_pid,
                    })
                    if len(results) >= limit:
                        return results
    except OSError:
        pass
    return results


def _search_local_tracks(query: str, limit: int = 10) -> list[dict]:
    """Search local music library for single tracks matching query — against
    "artist title", so both "song" and "artist song" find it.

    Returns list of {artist, album, title, path, duration, album_pid}.
    """
    indexed = navidrome_index.search_local_tracks(query, MUSIC_DIR, limit=limit)
    if indexed is not None:
        return indexed
    query_lower = query.lower()
    results = []
    try:
        for artist_entry in os.scandir(MUSIC_DIR):
            if not artist_entry.is_dir() or artist_entry.name.startswith((".", "lost")):
                continue
            for album_entry in os.scandir(artist_entry.path):
                if not album_entry.is_dir():
                    continue
                for f in os.scandir(album_entry.path):
                    ext = os.path.splitext(f.name)[1].lower()
                    if not f.is_file() or ext not in _AUDIO_EXTS:
                        continue
                    title = _title_from_filename(f.name)
                    if query_lower not in f"{artist_entry.name} {title}".lower():
                        continue
                    try:
                        audio = mutagen.File(f.path)
                        duration = int(audio.info.length) if audio else 0
                    except Exception:
                        duration = 0
                    results.append({
                        "artist": artist_entry.name,
                        "album": album_entry.name,
                        "title": title,
                        "path": f.path,
                        "duration": duration,
                        "album_pid": _album_pid(f.path, ext),
                    })
                    if len(results) >= limit:
                        return results
    except OSError:
        pass
    return results


async def _get_share_url(entry_id: str, description: str) -> str | None:
    """Get or create a share URL for an entry, with caching."""
    if entry_id in _share_url_cache:
        return _share_url_cache[entry_id]
    try:
        url = await navidrome.create_share(entry_id, description)
        if url:
            _cache_set(_share_url_cache, entry_id, url)
        return url
    except navidrome.NavidromeAuthError:
        logger.warning("Navidrome share: wrong credentials")
        return None
    except Exception as e:
        logger.warning("Failed to create share link for %s: %s", entry_id, e)
        return None



_DELETE_RETRY_DELAYS = (0.5, 1.5)


async def _delete_temp_message(msg) -> None:
    """Delete a temporary DM upload message, retrying transient Telegram errors."""
    for attempt in range(len(_DELETE_RETRY_DELAYS) + 1):
        try:
            await msg.delete()
            return
        except RetryAfter as e:
            if attempt >= len(_DELETE_RETRY_DELAYS):
                logger.warning("Failed to delete temporary inline audio message: %s", e)
                return
            ra = e.retry_after
            delay = ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)
            await asyncio.sleep(min(max(delay, 0.0), 5.0))
        except TelegramError as e:
            if attempt >= len(_DELETE_RETRY_DELAYS):
                logger.warning("Failed to delete temporary inline audio message: %s", e)
                return
            await asyncio.sleep(_DELETE_RETRY_DELAYS[attempt])
        except Exception as e:
            logger.warning("Failed to delete temporary inline audio message: %s", e)
            return


async def _ensure_cached(bot, user_id: int, entry: dict) -> str | None:
    """Make sure a song is uploaded to Telegram. Returns file_id or None."""
    song_id = entry["songId"]

    if song_id in _file_id_cache:
        _file_id_cache.move_to_end(song_id)
        logger.info("Inline: %s — %s (cached)", entry["artist"], entry["title"])
        return _file_id_cache[song_id]

    now = time.monotonic()
    if song_id in _upload_failed:
        if (now - _upload_failed[song_id]) < _UPLOAD_FAILED_TTL:
            return None
        del _upload_failed[song_id]
    # Prune expired entries periodically (keep dict bounded)
    if len(_upload_failed) > 200:
        expired = [k for k, t in _upload_failed.items() if (now - t) >= _UPLOAD_FAILED_TTL]
        for k in expired:
            del _upload_failed[k]

    # another query already uploading this song — wait for it
    if song_id in _upload_events:
        try:
            await asyncio.wait_for(_upload_events[song_id].wait(), timeout=25)
        except asyncio.TimeoutError:
            return None
        return _file_id_cache.get(song_id)

    # we're the first — do the upload
    event = asyncio.Event()
    try:
        _upload_events[song_id] = event
        t0 = time.monotonic()
        suffix = entry.get("suffix", "")
        local_path = os.path.join(MUSIC_DIR, entry.get("path", "")) if entry.get("path") else ""
        cover_coro = navidrome.get_cover_art(entry["coverArtId"]) if entry.get("coverArtId") else asyncio.sleep(0)

        if suffix in ("m4a", "mp3") and local_path and os.path.exists(local_path):
            audio_coro = navidrome.download_song(song_id, suffix)
        else:
            audio_coro = navidrome.stream_song(song_id)

        audio_result, cover_result = await asyncio.gather(
            audio_coro, cover_coro, return_exceptions=True,
        )
        if isinstance(audio_result, BaseException):
            raise audio_result
        audio_data, filename = audio_result
        t1 = time.monotonic()
        size_mb = len(audio_data) / (1024 * 1024)
        dl_speed = size_mb / (t1 - t0) if (t1 - t0) > 0 else 0
        logger.info("Inline: %s — %s | stream %.1fMB in %.1fs (%.1f MB/s)",
                     entry["artist"], entry["title"], size_mb, t1 - t0, dl_speed)

        if len(audio_data) > _TG_MAX_AUDIO_BYTES:
            logger.warning("Inline: %s — %s | too large for Telegram (%dMB), skipping",
                           entry["artist"], entry["title"], len(audio_data) // (1024 * 1024))
            _upload_failed[song_id] = time.monotonic()
            return None

        audio_io = BytesIO(audio_data)
        audio_io.name = filename
        thumb_io = None
        if isinstance(cover_result, bytes) and cover_result:
            thumb_io = BytesIO(cover_result)
            thumb_io.name = "cover.jpg"

        cache_chat_id = config.INLINE_CACHE_CHAT_ID
        upload_chat_id = cache_chat_id if cache_chat_id is not None else user_id
        using_user_dm = cache_chat_id is None

        msg = await bot.send_audio(
            chat_id=upload_chat_id,
            audio=audio_io,
            title=entry["title"],
            performer=entry["artist"],
            thumbnail=thumb_io,
            duration=entry.get("duration") or None,
            disable_notification=True,
        )
        try:
            if msg.audio:
                _cache_set(_file_id_cache, song_id, msg.audio.file_id)
            else:
                logger.error("Upload resulted in non-Audio type for %s — %s (id=%s)",
                             entry["artist"], entry["title"], song_id)
                return None
        finally:
            if using_user_dm or not msg.audio:
                await asyncio.shield(_delete_temp_message(msg))
        t2 = time.monotonic()
        up_speed = size_mb / (t2 - t1) if (t2 - t1) > 0 else 0
        logger.info("Inline: %s — %s | upload %.1fs (%.1f MB/s) | total %.1fs",
                     entry["artist"], entry["title"], t2 - t1, up_speed, t2 - t0)
        return _file_id_cache[song_id]
    except Exception as e:
        logger.warning("Upload failed for %s — %s (id=%s): %s",
                       entry["artist"], entry["title"], song_id, e)
        _upload_failed[song_id] = time.monotonic()
        return None
    finally:
        event.set()
        _upload_events.pop(song_id, None)


_HINT_BUTTON_TEXT = "Inline help"
_INLINE_AUDIO_WAIT_SECS = 20.0
PRECACHE_POLL_SECS = 5
PRECACHE_MIN_TICKS = 2

_precache_seen_song_id: str | None = None
_precache_seen_ticks: int = 0


def _hint_button() -> InlineQueryResultsButton:
    return InlineQueryResultsButton(
        text=_HINT_BUTTON_TEXT,
        start_parameter="help",
    )


async def _inline_hint(update: Update):
    """Show help button above empty results for empty/short queries."""
    await update.inline_query.answer(
        [],
        cache_time=30,
        is_personal=True,
        button=_hint_button(),
    )


async def _fetch_album_covers(cover_album_ids: list[tuple[str, str]]) -> dict[str, str]:
    """Batch-fetch album cover URLs from Deezer. Input: ``[(key, album_id), ...]``."""
    if not cover_album_ids:
        return {}
    covers = await asyncio.gather(*[
        metadata.fetch_cover_url(aid) for _, aid in cover_album_ids
    ], return_exceptions=True)
    result = {}
    for (key, _), url in zip(cover_album_ids, covers):
        if isinstance(url, str) and url:
            result[key] = url
    return result


def _album_result(title: str, artist: str, tracks: int,
                  cover_url: str | None, message: str,
                  reply_markup=None) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=str(uuid4()),
        title=f"{title} ({tracks} tracks)",
        description=artist,
        thumbnail_url=cover_url or None,
        input_message_content=InputTextMessageContent(message),
        reply_markup=reply_markup,
    )


def _track_result(title: str, artist: str, album: str, duration: int,
                  cover_url: str | None, message: str,
                  reply_markup=None) -> InlineQueryResultArticle:
    mins, secs = divmod(duration, 60)
    return InlineQueryResultArticle(
        id=str(uuid4()),
        title=title,
        description=f"{artist} — {album} · {mins}:{secs:02d}",
        thumbnail_url=cover_url or None,
        input_message_content=InputTextMessageContent(message),
        reply_markup=reply_markup,
    )


async def _inline_delete(update: Update, del_query: str):
    """Search local library and show albums, then single tracks, for deletion.
    Picking either sends the same ``delete:<path>`` message."""
    if len(del_query) < 2:
        await update.inline_query.answer([], cache_time=5, is_personal=True)
        return
    albums, tracks = await asyncio.gather(
        asyncio.to_thread(_search_local_albums, del_query),
        asyncio.to_thread(_search_local_tracks, del_query),
    )
    if not albums and not tracks:
        await update.inline_query.answer([], cache_time=5, is_personal=True)
        return

    # One cover per album, shared by its tracks.
    pids = list(dict.fromkeys(i["album_pid"] for i in (*albums, *tracks) if i["album_pid"]))
    cover_urls = await _fetch_album_covers([(pid, pid) for pid in pids])

    results = []
    for item in albums:
        rel_path = os.path.relpath(item["path"], MUSIC_DIR)
        results.append(_album_result(
            item["album"], item["artist"], item["tracks"],
            cover_urls.get(item["album_pid"]),
            f"{_DELETE_PREFIX}{rel_path}",
        ))
    for item in tracks:
        rel_path = os.path.relpath(item["path"], MUSIC_DIR)
        results.append(_track_result(
            item["title"], item["artist"], item["album"], item["duration"],
            cover_urls.get(item["album_pid"]),
            f"{_DELETE_PREFIX}{rel_path}",
        ))
    await update.inline_query.answer(results, cache_time=5, is_personal=True)


async def _inline_search(update: Update, query: str):
    """Search Deezer for albums and tracks with pagination."""
    try:
        offset = int(update.inline_query.offset or "0")
    except ValueError:
        offset = 0
    page_albums = 3
    page_tracks = 5
    page_size = page_albums + page_tracks

    try:
        search_data = await metadata.search(
            query,
            album_limit=page_albums + offset,
            track_limit=page_tracks + offset,
        )
    except Exception as e:
        logger.warning("Deezer search failed in inline: %s", e)
        search_data = {"albums": [], "tracks": []}

    all_albums = search_data["albums"]
    all_tracks = search_data["tracks"]
    albums = all_albums[offset:offset + page_albums]
    tracks = all_tracks[offset:offset + page_tracks]

    results = []
    for a in albums:
        results.append(_album_result(
            a["title"], a["artist"], a["tracks"],
            a["cover_url"], f"https://www.deezer.com/album/{a['id']}",
        ))
    for t in tracks:
        results.append(_track_result(
            t["title"], t["artist"], t["album"], t["duration"],
            t["cover_url"], f"https://www.deezer.com/track/{t['id']}",
        ))

    # Signal more results available if we got a full page
    next_offset = ""
    if len(albums) >= page_albums and len(tracks) >= page_tracks:
        next_offset = str(offset + page_size)

    await update.inline_query.answer(
        results, cache_time=30, next_offset=next_offset, is_personal=True,
    )


async def _build_lyrics_result(entry: dict) -> InlineQueryResultArticle | None:
    """Build a 1-tap lyrics inline result for a track, or None if unavailable."""
    lyrics_text = None

    # Try reading from local file first
    if entry.get("path"):
        local_path = os.path.join(MUSIC_DIR, entry["path"])
        if os.path.exists(local_path):
            lyrics_text = await asyncio.to_thread(_read_lyrics_from_file, local_path)

    # Fallback to lrclib
    if not lyrics_text:
        try:
            data = await metadata.fetch_lyrics(
                entry["title"], entry["artist"], entry.get("album", ""), entry.get("duration", 0),
            )
            if data:
                lyrics_text = data.get("plainLyrics") or data.get("syncedLyrics")
        except Exception:
            pass

    if not lyrics_text:
        return None

    # Strip LRC timestamps for display
    plain = re.sub(r"^\[\d+:\d+\.\d+\]\s*", "", lyrics_text, flags=re.MULTILINE).strip()
    # Telegram inline message content limit is 4096 chars
    if len(plain) > 4000:
        plain = plain[:4000] + "\n..."
    return InlineQueryResultArticle(
        id=str(uuid4()),
        title="Lyrics",
        description=f"{entry['title']} — {plain[:100]}",
        input_message_content=InputTextMessageContent(
            f"{entry['artist']} — {entry['title']}\n\n{plain}",
        ),
    )


async def _build_share_result(entry: dict) -> InlineQueryResultArticle | None:
    """Build a 1-tap share link inline result for the currently playing track."""
    if not NAVI_PUBLIC_URL:
        return None
    desc = f"{entry['artist']} — {entry['title']}"
    share_url = await _get_share_url(entry["songId"], desc)
    if not share_url:
        return None

    # Cover URL: read any audio file in the album dir, parse album ID from comment tag
    cover_url = None
    if entry.get("path"):
        album_dir = os.path.join(MUSIC_DIR, os.path.dirname(entry["path"]))
        album_id = await asyncio.to_thread(_find_album_id_in_dir, album_dir)
        if album_id:
            try:
                cover_url = await metadata.fetch_cover_url(album_id) or None
            except Exception:
                pass

    return InlineQueryResultArticle(
        id=str(uuid4()),
        title="Navidrome link",
        description=f"{entry['title']} — {entry['artist']}",
        thumbnail_url=cover_url,
        thumbnail_width=320,
        thumbnail_height=320,
        input_message_content=InputTextMessageContent(
            f"{entry['artist']} — {entry['title']}\n{share_url}",
        ),
    )


def _audio_fallback_result(user_id: int, entry: dict) -> InlineQueryResultArticle:
    """Fallback article when audio is still transcoding/uploading in the background."""
    token = uuid4().hex[:16]
    _cache_set(_audio_choices, token, (user_id, entry))
    return InlineQueryResultArticle(
        id=token,
        title=entry["title"],
        description=f"{entry['artist']} — {entry.get('album', '')} · tap to send audio",
        input_message_content=InputTextMessageContent(
            f"{entry['artist']} — {entry['title']}",
        ),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "Send audio",
                switch_inline_query_current_chat=f"send {token}",
            ),
        ]]),
    )


async def _inline_now_playing_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Empty `@bot ` query: surface 1-tap audio, share link, and lyrics for now-playing."""
    playing = await _get_now_playing_cached()
    if not playing:
        return await _inline_hint(update)

    entry = playing[0]
    user_id = update.effective_user.id
    song_id = entry["songId"]

    async def _get_audio() -> str | None:
        if song_id in _file_id_cache:
            _file_id_cache.move_to_end(song_id)
            return _file_id_cache[song_id]
        if context is None or not getattr(context, "bot", None):
            return None
        task = asyncio.create_task(_ensure_cached(context.bot, user_id, entry))
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=_INLINE_AUDIO_WAIT_SECS)
        except asyncio.TimeoutError:
            return None

    audio_res, share_res, lyrics_res = await asyncio.gather(
        _get_audio(),
        _build_share_result(entry),
        _build_lyrics_result(entry),
        return_exceptions=True,
    )

    results = []
    if isinstance(audio_res, str) and audio_res:
        results.append(InlineQueryResultCachedAudio(
            id=str(uuid4()),
            audio_file_id=audio_res,
        ))
    else:
        results.append(_audio_fallback_result(user_id, entry))

    if isinstance(share_res, InlineQueryResultArticle):
        results.append(share_res)
    if isinstance(lyrics_res, InlineQueryResultArticle):
        results.append(lyrics_res)

    await update.inline_query.answer(
        results,
        cache_time=3,
        is_personal=True,
    )


def _share_button(user_id: int, entry_id: str, label: str) -> InlineKeyboardMarkup | None:
    """Attach an on-demand share button without creating a Navidrome share during search."""
    if not entry_id or not NAVI_PUBLIC_URL:
        return None
    token = uuid4().hex[:16]
    _cache_set(_share_choices, token, (user_id, entry_id, label))
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Share link", callback_data=f"share:{token}"),
    ]])


def _song_action_buttons(user_id: int, song: dict, label: str) -> InlineKeyboardMarkup | None:
    """Attach on-demand share and send-audio buttons for a library track."""
    song_id = song.get("id", "")
    if not song_id:
        return None
    row = []
    if NAVI_PUBLIC_URL:
        share_token = uuid4().hex[:16]
        _cache_set(_share_choices, share_token, (user_id, song_id, label))
        row.append(InlineKeyboardButton("Share link", callback_data=f"share:{share_token}"))
    audio_token = uuid4().hex[:16]
    entry = dict(song, songId=song_id, coverArtId=song.get("coverArt", ""))
    _cache_set(_audio_choices, audio_token, (user_id, entry))
    row.append(InlineKeyboardButton(
        "Send audio",
        switch_inline_query_current_chat=f"send {audio_token}",
    ))
    return InlineKeyboardMarkup([row]) if row else None


async def handle_share_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Create a public Navidrome share only when the user explicitly clicks Share."""
    query = update.callback_query
    if not query or not query.data:
        return
    user_id = query.from_user.id if query.from_user else None
    if user_id not in ALLOWED_USERS:
        await query.answer("Not allowed.", show_alert=False)
        return
    token = query.data.split(":", 1)[1] if ":" in query.data else ""
    choice = _share_choices.get(token)
    if choice is None:
        await query.answer("Expired — search again.", show_alert=False)
        return
    owner_id, entry_id, label = choice
    if user_id != owner_id:
        await query.answer("Only the requester can share this.", show_alert=False)
        return
    share_url = await _get_share_url(entry_id, label)
    if not share_url:
        await query.answer("Could not create share link.", show_alert=True)
        return
    await query.answer()
    await query.edit_message_text(f"{label}\n{share_url}", reply_markup=None)


async def _inline_lib_search(update: Update, query: str):
    """Search Navidrome library read-only; share links and audio uploads happen on demand."""
    try:
        search_result = await navidrome.search(query)
    except Exception as e:
        logger.warning("Navidrome library search failed: %s", e)
        await update.inline_query.answer([], cache_time=5, is_personal=True)
        return

    albums = [a for a in (search_result.get("album") or []) if isinstance(a, dict)]
    songs = [s for s in (search_result.get("song") or []) if isinstance(s, dict)]

    # Extract album IDs from song comments for cover-art batch fetch
    cover_album_ids: dict[str, str] = {}  # navidrome albumId -> album ID parsed from comment tag
    for song in songs:
        album_id = song.get("albumId", "")
        if album_id and album_id not in cover_album_ids:
            comment = song.get("comment", "")
            m = _ALBUM_URL_RE.search(comment) if comment else None
            if m:
                cover_album_ids[album_id] = m.group(1)

    cover_urls = await _fetch_album_covers(list(cover_album_ids.items()))
    user_id = update.effective_user.id

    results = []
    for album in albums:
        nd_id = album.get("id", "")
        label = f"{album.get('artist', '')} — {album.get('name', '')}"
        results.append(_album_result(
            album.get("name", "Unknown"), album.get("artist", ""),
            album.get("songCount", 0), cover_urls.get(nd_id),
            label,
            reply_markup=_share_button(user_id, nd_id, label),
        ))

    for song in songs:
        label = f"{song.get('artist', '')} — {song.get('title', '')}"
        results.append(_track_result(
            song.get("title", "Unknown"), song.get("artist", ""),
            song.get("album", ""), song.get("duration", 0),
            cover_urls.get(song.get("albumId", "")), label,
            reply_markup=_song_action_buttons(user_id, song, label),
        ))

    await update.inline_query.answer(results, cache_time=15, is_personal=True)


async def _inline_now_playing(update: Update, context: ContextTypes.DEFAULT_TYPE,
                               playing: list[dict]):
    """Stream and send a track as cached audio."""
    user_id = update.effective_user.id
    entry = playing[0]
    song_id = entry["songId"]

    # Already cached — return instantly
    if song_id in _file_id_cache:
        await update.inline_query.answer([
            InlineQueryResultCachedAudio(
                id=str(uuid4()),
                audio_file_id=_file_id_cache[song_id],
            )
        ], cache_time=5, is_personal=True)
        return

    # Upload synchronously — Telegram allows ~30s, upload takes 3-5s
    file_id = await _ensure_cached(context.bot, user_id, entry)
    if file_id:
        await update.inline_query.answer([
            InlineQueryResultCachedAudio(
                id=str(uuid4()),
                audio_file_id=file_id,
            )
        ], cache_time=5, is_personal=True)
    else:
        await update.inline_query.answer([], cache_time=5, is_personal=True)


async def _inline_selected_audio(update: Update, context, token: str):
    choice = _audio_choices.get(token)
    if choice is None or choice[0] != update.effective_user.id:
        return await update.inline_query.answer([], cache_time=0, is_personal=True)
    await _inline_now_playing(update, context, [choice[1]])


async def precache_now_playing_once(bot) -> bool:
    """Warm `_file_id_cache` for the currently playing Navidrome track.

    Requires the same track to remain playing for `PRECACHE_MIN_TICKS` consecutive
    polls before transcoding/uploading so rapid track skips are never cached.
    Returns True if a new file_id was cached on this tick.
    """
    global _precache_seen_song_id, _precache_seen_ticks
    if (not config.INLINE_CACHE_CHAT_ID or not config.ALLOWED_USERS
            or not config.NAVI_LOGIN or not config.NAVI_PASS):
        return False
    try:
        playing = await navidrome.get_now_playing()
    except Exception:
        return False
    if not playing:
        _precache_seen_song_id = None
        _precache_seen_ticks = 0
        return False
    entry = playing[0]
    song_id = entry.get("songId")
    if not song_id:
        return False
    if song_id == _precache_seen_song_id:
        _precache_seen_ticks += 1
    else:
        _precache_seen_song_id = song_id
        _precache_seen_ticks = 1
    if _precache_seen_ticks < PRECACHE_MIN_TICKS:
        return False
    if song_id in _file_id_cache or song_id in _upload_events:
        return False
    now = time.monotonic()
    if song_id in _upload_failed and (now - _upload_failed[song_id]) < _UPLOAD_FAILED_TTL:
        return False
    file_id = await _ensure_cached(bot, config.INLINE_CACHE_CHAT_ID, entry)
    return bool(file_id)


async def precache_now_playing_loop(bot, interval: float = PRECACHE_POLL_SECS) -> None:
    """Background poller that pre-caches Telegram file_id for the active track."""
    while True:
        await asyncio.sleep(interval)
        try:
            await precache_now_playing_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Now-playing precache tick failed", exc_info=True)


async def handle_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id if update.effective_user else None
    if user_id not in ALLOWED_USERS:
        return

    query = (update.inline_query.query or "").strip()
    query_lower = query.lower()

    if query_lower.startswith("send "):
        return await _inline_selected_audio(update, context, query[5:].strip())

    # Prefix modes (space-delimited, checked first)
    if query_lower == "del" or query_lower.startswith("del "):
        return await _inline_delete(update, query[3:].strip())

    if query_lower.startswith("s "):
        lib_query = query[2:].strip()
        if len(lib_query) >= 2:
            return await _inline_lib_search(update, lib_query)
        return await update.inline_query.answer([], cache_time=3, is_personal=True)

    # Empty query: 1-tap actions for currently playing Navidrome track (or hint)
    if not query:
        return await _inline_now_playing_menu(update, context)

    # 3+ chars = full Deezer search
    if len(query) >= 3:
        return await _inline_search(update, query)

    # 1-2 chars with no prefix match = hint
    return await _inline_hint(update)
