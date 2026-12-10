import asyncio
import hashlib
import logging
import secrets
from urllib.parse import urljoin

import aiohttp

from config import NAVI_LOGIN, NAVI_PASS, NAVI_URL, NAVI_PUBLIC_URL, STREAM_BITRATE

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=15)
_STREAM_TIMEOUT = aiohttp.ClientTimeout(total=120)
_MAX_AUDIO_BYTES = 100 * 1024 * 1024  # 100MB hard cap for audio responses

_session: aiohttp.ClientSession | None = None


class NavidromeAuthError(Exception):
    """Wrong or missing Navidrome credentials (Subsonic error 40/50)."""


class NavidromeError(Exception):
    """Navidrome returned an API-level error."""


async def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(trust_env=True)
    return _session


async def close():
    global _session
    if _session and not _session.closed:
        await _session.close()
        _session = None


def _auth_params() -> dict[str, str]:
    salt = secrets.token_hex(8)
    token = hashlib.md5((NAVI_PASS + salt).encode(), usedforsecurity=False).hexdigest()
    return {
        "u": NAVI_LOGIN,
        "t": token,
        "s": salt,
        "v": "1.16.1",
        "c": "music-bot",
        "f": "json",
    }


async def _api_json(
    path: str,
    extra_params: dict | list[tuple[str, str]] | None = None,
) -> dict:
    """Call a Subsonic JSON endpoint. Returns the subsonic-response dict.

    Raises:
        NavidromeAuthError: wrong/missing credentials (error code 40, 41, 50).
        NavidromeError: other Subsonic API errors.
        aiohttp.ClientError: network / connection failures.
    """
    url = urljoin(NAVI_URL + "/", path)
    auth = _auth_params()
    if isinstance(extra_params, list):
        params: dict | list[tuple[str, str]] = list(auth.items()) + extra_params
    else:
        params = auth
        if extra_params:
            params.update(extra_params)
    session = await _get_session()
    async with session.get(url, params=params, timeout=_DEFAULT_TIMEOUT) as resp:
        data = await resp.json(content_type=None)
    if data is None:
        logger.warning("Navidrome returned null for %s (HTTP %s)", path, resp.status)
        return {}
    root = data.get("subsonic-response", {})
    if root.get("status") == "failed":
        err = root.get("error", {})
        code = err.get("code")
        message = err.get("message", "unknown error")
        if code in (40, 41, 50):
            raise NavidromeAuthError(message)
        raise NavidromeError(f"[{code}] {message}")
    return root


async def get_now_playing() -> list[dict]:
    root = await _api_json("rest/getNowPlaying")
    entries = root.get("nowPlaying", {}).get("entry", [])
    if isinstance(entries, dict):
        entries = [entries]
    return [
        {
            "title": e.get("title", "Unknown"),
            "artist": e.get("artist", "Unknown"),
            "album": e.get("album", ""),
            "songId": e.get("id", ""),
            "albumId": e.get("albumId", ""),
            "coverArtId": e.get("coverArt", ""),
            "duration": e.get("duration", 0),
            "suffix": e.get("suffix", "").lower(),
            "path": e.get("path", ""),
        }
        for e in entries
    ]


async def stream_song(song_id: str) -> tuple[bytes, str]:
    """Stream a song from Navidrome with MP3 transcoding at inline bitrate."""
    url = urljoin(NAVI_URL + "/", "rest/stream")
    params = _auth_params()
    params["id"] = song_id
    params["format"] = "mp3"
    params["maxBitRate"] = STREAM_BITRATE
    session = await _get_session()
    async with session.get(url, params=params, timeout=_STREAM_TIMEOUT) as resp:
        resp.raise_for_status()
        if resp.content_length and resp.content_length > _MAX_AUDIO_BYTES:
            raise RuntimeError(f"Audio too large: {resp.content_length // (1024*1024)}MB")
        content = await resp.read()
        disp = resp.headers.get("Content-Disposition", "")
        filename = "track.mp3"
        if "filename=" in disp:
            filename = disp.split("filename=")[-1].strip('" ')
            base = filename.rsplit(".", 1)[0]
            filename = f"{base}.mp3"
        return content, filename


async def download_song(song_id: str, suffix: str) -> tuple[bytes, str]:
    """Download original file from Navidrome without transcoding."""
    url = urljoin(NAVI_URL + "/", "rest/download")
    params = _auth_params()
    params["id"] = song_id
    session = await _get_session()
    async with session.get(url, params=params, timeout=_STREAM_TIMEOUT) as resp:
        resp.raise_for_status()
        if resp.content_length and resp.content_length > _MAX_AUDIO_BYTES:
            raise RuntimeError(f"Audio too large: {resp.content_length // (1024*1024)}MB")
        content = await resp.read()
        disp = resp.headers.get("Content-Disposition", "")
        filename = f"track.{suffix}"
        if "filename=" in disp:
            filename = disp.split("filename=")[-1].strip('" ')
        return content, filename


async def get_cover_art(cover_id: str, size: int = 300) -> bytes:
    url = urljoin(NAVI_URL + "/", "rest/getCoverArt")
    params = _auth_params()
    params["id"] = cover_id
    params["size"] = str(size)
    session = await _get_session()
    async with session.get(url, params=params, timeout=_DEFAULT_TIMEOUT) as resp:
        resp.raise_for_status()
        return await resp.read()


async def get_playlists() -> list[dict]:
    """Return summary list of Navidrome playlists."""
    root = await _api_json("rest/getPlaylists")
    items = root.get("playlists", {}).get("playlist", [])
    if isinstance(items, dict):
        items = [items]
    return [p for p in items if isinstance(p, dict)]


async def get_playlist(playlist_id: str) -> dict:
    """Return a single Navidrome playlist with its track entries."""
    root = await _api_json("rest/getPlaylist", {"id": playlist_id})
    pl = root.get("playlist") or {}
    return pl if isinstance(pl, dict) else {}


async def create_playlist(name: str, song_ids: list[str] | None = None) -> dict:
    """Create a Navidrome playlist via Subsonic ``createPlaylist``."""
    params: list[tuple[str, str]] = [("name", name)]
    for sid in (song_ids or []):
        params.append(("songId", str(sid)))
    root = await _api_json("rest/createPlaylist", params)
    pl = root.get("playlist") or {}
    return pl if isinstance(pl, dict) else {}


async def update_playlist(
    playlist_id: str,
    *,
    name: str | None = None,
    song_ids_to_add: list[str] | None = None,
    song_indices_to_remove: list[int] | None = None,
) -> None:
    """Update a Navidrome playlist via Subsonic ``updatePlaylist``."""
    params: list[tuple[str, str]] = [("playlistId", str(playlist_id))]
    if name is not None:
        params.append(("name", name))
    for idx in (song_indices_to_remove or []):
        params.append(("songIndexToRemove", str(idx)))
    for sid in (song_ids_to_add or []):
        params.append(("songIdToAdd", str(sid)))
    await _api_json("rest/updatePlaylist", params)


async def create_or_replace_playlist(name: str, song_ids: list[str]) -> dict:
    """Create a playlist or replace its tracks if a playlist with ``name`` exists.

    Batches ``songId`` additions in chunks of 40 so query strings stay compact.
    Returns ``{"id": ..., "name": ..., "created": bool, "song_count": int}``.
    """
    clean_ids = [str(s) for s in song_ids if s]
    chunk_size = 40
    existing_id: str | None = None
    for pl in await get_playlists():
        if (pl.get("name") or "").strip() == name.strip():
            existing_id = str(pl.get("id") or "")
            break

    if existing_id:
        detail = await get_playlist(existing_id)
        entries = detail.get("entry") or []
        if isinstance(entries, dict):
            entries = [entries]
        if entries:
            await update_playlist(
                existing_id,
                song_indices_to_remove=list(range(len(entries))),
            )
        for i in range(0, len(clean_ids), chunk_size):
            await update_playlist(existing_id, song_ids_to_add=clean_ids[i:i + chunk_size])
        return {"id": existing_id, "name": name, "created": False, "song_count": len(clean_ids)}

    first_batch = clean_ids[:chunk_size]
    created = await create_playlist(name, first_batch)
    pid = str(created.get("id") or "")
    if pid and len(clean_ids) > chunk_size:
        for i in range(chunk_size, len(clean_ids), chunk_size):
            await update_playlist(pid, song_ids_to_add=clean_ids[i:i + chunk_size])
    return {"id": pid, "name": name, "created": True, "song_count": len(clean_ids)}


async def get_album_list2(list_type: str = "frequent", size: int = 20) -> list[dict]:
    """Return albums from Subsonic ``getAlbumList2`` (e.g. frequent, recent, newest)."""
    root = await _api_json("rest/getAlbumList2", {"type": list_type, "size": str(size)})
    albums = root.get("albumList2", {}).get("album", [])
    if isinstance(albums, dict):
        albums = [albums]
    return [a for a in albums if isinstance(a, dict)]


async def get_starred() -> dict:
    """Return Navidrome starred artists, albums, and songs."""
    root = await _api_json("rest/getStarred2")
    starred = root.get("starred2") or {}
    if not isinstance(starred, dict):
        return {"artists": [], "albums": [], "songs": []}

    def _as_list(val) -> list[dict]:
        if isinstance(val, dict):
            return [val]
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
        return []

    return {
        "artists": _as_list(starred.get("artist")),
        "albums": _as_list(starred.get("album")),
        "songs": _as_list(starred.get("song")),
    }


async def ping() -> bool:
    """Check Navidrome reachability and credentials."""
    await _api_json("rest/ping")
    return True


async def start_scan() -> dict:
    root = await _api_json("rest/startScan")
    return root.get("scanStatus") or {}


async def get_scan_status() -> dict:
    root = await _api_json("rest/getScanStatus")
    return root.get("scanStatus") or {}


async def wait_for_scan(*, timeout_secs: float = 120.0,
                        poll_interval: float = 2.0) -> tuple[bool, dict]:
    """Poll ``getScanStatus`` until scanning finishes or timeout elapses.

    Returns ``(completed, last_status_dict)``.
    """
    deadline = asyncio.get_running_loop().time() + timeout_secs
    last: dict = {}
    while True:
        last = await get_scan_status()
        if not last.get("scanning", False):
            return True, last
        if asyncio.get_running_loop().time() >= deadline:
            return False, last
        await asyncio.sleep(poll_interval)


async def create_share(entry_id: str, description: str = "") -> str | None:
    """Create a Navidrome share link. Returns public URL or None."""
    if not NAVI_PUBLIC_URL:
        return None
    root = await _api_json("rest/createShare", {"id": entry_id, "description": description})
    shares = root.get("shares", {}).get("share", [])
    if isinstance(shares, dict):
        shares = [shares]
    if not shares:
        return None
    share_url = shares[0].get("url", "")
    if not share_url:
        return None
    if share_url.startswith(NAVI_URL):
        share_url = NAVI_PUBLIC_URL + share_url[len(NAVI_URL):]
    return share_url


async def search(query: str, album_count: int = 5, song_count: int = 5) -> dict:
    """Search Navidrome library. Returns searchResult3 dict."""
    root = await _api_json("rest/search3", {
        "query": query,
        "albumCount": str(album_count),
        "songCount": str(song_count),
        "artistCount": "0",
    })
    return root.get("searchResult3", {})


async def search_album(artist: str, title: str) -> str | None:
    """Search for an album in Navidrome. Returns album ID or None."""
    root = await _api_json("rest/search3", {
        "query": f"{artist} {title}",
        "albumCount": "5",
        "songCount": "0",
        "artistCount": "0",
    })
    albums = root.get("searchResult3", {}).get("album", [])
    if isinstance(albums, dict):
        albums = [albums]
    artist_lower = artist.lower()
    title_lower = title.lower()
    for album in albums:
        if (album.get("artist", "").lower() == artist_lower
                and album.get("name", "").lower() == title_lower):
            return album.get("id")
    if albums:
        return albums[0].get("id")
    return None
