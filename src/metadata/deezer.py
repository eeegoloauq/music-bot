"""Deezer open API client. No auth required.

Rate limit: 50 requests / 5 seconds per IP. The rolling-window limiter below
keeps any caller (notably the re-tagger, which bursts albums × tracks back to
back) under the cap even when individual call sites use ``asyncio.gather``.
"""

import asyncio
import logging
import time

import aiohttp

from metadata.client import DEEZER_API, _get_session

logger = logging.getLogger(__name__)


class DeezerError(Exception):
    pass


class _RateLimiter:
    """Async rolling-window limiter: at most ``max_per_window`` requests
    inside any ``window_secs`` interval. Pending callers FIFO-block on the
    lock until the oldest tracked timestamp falls out of the window.
    """

    def __init__(self, max_per_window: int, window_secs: float):
        self._max = max_per_window
        self._window = window_secs
        self._timestamps: list[float] = []
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            cutoff = now - self._window
            self._timestamps = [t for t in self._timestamps if t > cutoff]
            if len(self._timestamps) >= self._max:
                wait = self._timestamps[0] + self._window - now
                if wait > 0:
                    await asyncio.sleep(wait)
                now = time.monotonic()
                cutoff = now - self._window
                self._timestamps = [t for t in self._timestamps if t > cutoff]
            self._timestamps.append(now)


# 40 / 5s leaves 20% headroom under Deezer's documented 50 / 5s cap, so
# bursts inside fetch_album (1 + N parallel track requests) coexist with
# ongoing re-tagger work without tripping the "Quota limit exceeded" guard.
_rate_limiter = _RateLimiter(max_per_window=40, window_secs=5.0)


async def _get(path: str, params: dict | None = None, timeout: float = 8.0) -> dict:
    await _rate_limiter.acquire()
    session = await _get_session()
    url = f"{DEEZER_API}{path}"
    # Force English genre/category names — without this header Deezer returns
    # localised strings based on the requesting IP, which varies by deploy host.
    headers = {"Accept-Language": "en-US,en;q=0.9"}
    async with session.get(
        url,
        params=params,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=timeout),
    ) as resp:
        if resp.status != 200:
            raise DeezerError(f"HTTP {resp.status} from {url}")
        data = await resp.json(content_type=None)
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        raise DeezerError(f"Deezer API error: {err.get('message', err)}")
    return data


# --- albums ---------------------------------------------------------------

async def get_album(album_id: str) -> dict:
    """Full album metadata + summary track list."""
    return await _get(f"/album/{album_id}")


async def get_album_tracks(album_id: str, expected: int) -> list[dict]:
    """Fetch the complete, ordered track list and verify its size."""
    tracks = []
    seen = set()
    # The embedded list is capped at 25 and may omit a pagination link.
    while True:
        page = await _get(f"/album/{album_id}/tracks",
                          params={"index": len(tracks), "limit": 100})
        batch = page.get("data", [])
        for track in batch:
            if track["id"] in seen:
                raise DeezerError(f"Duplicate track in album {album_id}")
            seen.add(track["id"])
        tracks.extend(batch)
        if len(tracks) > expected or (page.get("next") and not batch):
            raise DeezerError(f"Inconsistent track list for album {album_id}")
        if not page.get("next"):
            break
    if len(tracks) != expected:
        raise DeezerError(
            f"Incomplete track list for album {album_id}: "
            f"expected {expected}, received {len(tracks)}"
        )
    return tracks


async def get_track(track_id: str) -> dict:
    """Full track metadata including ISRC, disk_number, track_position."""
    return await _get(f"/track/{track_id}")


async def get_track_by_isrc(isrc: str) -> dict:
    """Direct track lookup by ISRC (used by the local-upload identify ladder)."""
    return await _get(f"/track/isrc:{isrc}")


async def get_album_by_upc(upc: str) -> dict:
    """Direct album lookup by UPC/barcode."""
    return await _get(f"/album/upc:{upc}")


async def get_playlist(playlist_id: str, max_tracks: int = 500) -> dict:
    """Fetch a public Deezer playlist title and ordered track list."""
    data = await _get(f"/playlist/{playlist_id}")
    title = str(data.get("title") or f"Playlist {playlist_id}").strip()
    embedded = (data.get("tracks") or {}).get("data") or []
    tracks_raw = list(embedded)
    expected = int(data.get("nb_tracks") or len(tracks_raw))
    has_more = bool((data.get("tracks") or {}).get("next")) or len(tracks_raw) < expected

    while has_more and len(tracks_raw) < max_tracks:
        page = await _get(
            f"/playlist/{playlist_id}/tracks",
            params={"index": len(tracks_raw), "limit": 100},
        )
        batch = page.get("data") or []
        if not batch:
            break
        tracks_raw.extend(batch)
        has_more = bool(page.get("next"))

    tracks = []
    seen: set[str] = set()
    for t in tracks_raw[:max_tracks]:
        tid = str(t.get("id") or "").strip()
        name = str(t.get("title") or "").strip()
        if not name or (tid and tid in seen):
            continue
        if tid:
            seen.add(tid)
        artist = str((t.get("artist") or {}).get("name") or "").strip()
        album = str((t.get("album") or {}).get("title") or "").strip()
        isrc = str(t.get("isrc") or "").strip().upper()
        tracks.append({
            "id": tid,
            "artist": artist,
            "title": name,
            "album": album,
            "isrc": isrc,
        })
    return {"id": str(playlist_id), "title": title, "tracks": tracks}


# --- search ---------------------------------------------------------------

async def search_albums(query: str, limit: int = 5) -> list[dict]:
    """Search albums by free-text query, returns top ``limit`` hits."""
    if not query:
        return []
    data = await _get("/search/album", params={"q": query, "limit": limit})
    return data.get("data", [])


async def search_tracks(query: str, limit: int = 5) -> list[dict]:
    """Search tracks by free-text query."""
    if not query:
        return []
    data = await _get("/search/track", params={"q": query, "limit": limit})
    return data.get("data", [])


async def search_artists(query: str, limit: int = 5) -> list[dict]:
    """Search artists by name."""
    if not query:
        return []
    data = await _get("/search/artist", params={"q": query, "limit": limit})
    return data.get("data", [])


async def get_artist_albums(artist_id: str, limit: int = 50) -> list[dict]:
    """Fetch an artist's releases (albums, EPs, singles) from Deezer."""
    if not artist_id:
        return []
    data = await _get(f"/artist/{artist_id}/albums", params={"limit": limit})
    return data.get("data", [])


async def get_artist_related(artist_id: str, limit: int = 20) -> list[dict]:
    """Fetch related artists for ``artist_id`` from Deezer."""
    if not artist_id:
        return []
    data = await _get(f"/artist/{artist_id}/related", params={"limit": limit})
    return data.get("data", [])


async def get_artist_portrait_url(artist_name: str) -> str | None:
    """Return Deezer ``picture_xl`` URL for ``artist_name``, or None."""
    if not artist_name or not artist_name.strip():
        return None
    hits = await search_artists(artist_name.strip(), limit=5)
    if not hits:
        return None
    target = artist_name.strip().casefold()
    chosen = None
    for h in hits:
        if (h.get("name") or "").strip().casefold() == target:
            chosen = h
            break
    if chosen is None:
        for h in hits:
            if _artist_word_overlap(artist_name, h.get("name") or ""):
                chosen = h
                break
    if chosen is None:
        return None
    for key in ("picture_xl", "picture_big", "picture_medium"):
        url = chosen.get(key) or ""
        # Skip Deezer's generic placeholder silhouette (empty hash segment)
        if url and "/artist//1000x1000" not in url and "/artist//500x500" not in url:
            return url
    return None


import re as _re
import unicodedata as _ud


def _norm_words(s: str) -> set[str]:
    s = _ud.normalize("NFKD", s or "")
    s = "".join(c for c in s if not _ud.combining(c))
    return set(_re.findall(r"\w+", s.lower()))


def _artist_word_overlap(want: str, got: str) -> bool:
    """True iff at least one ≥3-char word from `want` appears in `got`."""
    want_words = {w for w in _norm_words(want) if len(w) >= 3}
    if not want_words:
        return True
    return bool(want_words & _norm_words(got))


# Decorations that platforms add to titles which Deezer doesn't echo back —
# e.g. "BULLY [Explicit]" on Tidal is just "BULLY" on Deezer. Strip them
# before search or the strict format finds zero results.
_TITLE_DECOR_RE = _re.compile(
    r"\s*[\(\[][^)\]]*?\b(?:explicit|clean|deluxe|expanded|anniversary|"
    r"special|bonus[^)\]]*|remaster(?:ed)?|version|edition|mix)[^)\]]*[\)\]]",
    _re.IGNORECASE,
)
# A trailing release year — "I Hate Rap (2026)" on a zip or folder name —
# is never part of Deezer's title; left in, the strict query finds nothing.
_TRAILING_YEAR_RE = _re.compile(r"\s*[\(\[](?:19|20)\d{2}[\)\]]\s*$")
_FEAT_RE = _re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.+$", _re.IGNORECASE)
_AMP_COARTIST_RE = _re.compile(r"\s+&\s+.+$")  # only "& X" (preserve "Tyler, The Creator")


def _clean_artist(s: str) -> str:
    s = _FEAT_RE.sub("", s or "")
    s = _AMP_COARTIST_RE.sub("", s)
    return s.strip()


def _clean_title(s: str) -> str:
    s = _TITLE_DECOR_RE.sub("", s or "")
    s = _TRAILING_YEAR_RE.sub("", s)
    s = _FEAT_RE.sub("", s)
    return s.strip()


async def _find_id(artist: str, title: str, search_fn, key: str,
                   title_only_fallback: bool) -> str | None:
    """Search Deezer for an ``artist``/``title`` match, returning its id.

    Strips title decorations (``[Explicit]``, ``(Deluxe)``) and co-artist
    suffixes (``& Ye``, ``feat. X``) to match Deezer's plainer canonical, then
    tries progressively looser queries. Prefers an exact artist-name match,
    falling back to word-overlap. ``key`` is ``album``/``track`` (the Deezer
    advanced-search field); ``title_only_fallback`` adds a bare-title query —
    fine for albums (distinctive) but too noisy for tracks."""
    a = _clean_artist(artist)
    t = _clean_title(title)
    queries = [f'artist:"{a}" {key}:"{t}"', f"{a} {t}"]
    if title_only_fallback:
        queries.append(t)
    artist_lower = (a or "").lower()
    for q in queries:
        try:
            hits = await search_fn(q, limit=5)
        except DeezerError:
            continue
        if not hits:
            continue
        for h in hits:
            if h.get("artist", {}).get("name", "").lower() == artist_lower:
                return str(h["id"])
        for h in hits:
            if _artist_word_overlap(a, h.get("artist", {}).get("name", "")):
                return str(h["id"])
    return None


async def find_album_id(artist: str, title: str) -> str | None:
    return await _find_id(artist, title, search_albums, "album", True)


async def find_track_id(artist: str, title: str) -> str | None:
    return await _find_id(artist, title, search_tracks, "track", False)
