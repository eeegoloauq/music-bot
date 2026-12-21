"""Release Friday radar: verified Deezer artist bindings and new release detection."""

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import logging
import os
import re
import unicodedata

from mutagen import File as MutagenFile
from mutagen.id3 import ID3
from mutagen.mp4 import MP4

import config
from library.files import AUDIO_EXTS, _DEEZER_ID_RE
from metadata import deezer
import navidrome_index
import store

logger = logging.getLogger(__name__)

_SKIP_ARTISTS = frozenset({
    "", "various artists", "various", "va", "unknown artist", "unknown",
})

PRIMARY_RECORD_TYPES = frozenset({"album", "ep"})
DIGEST_PAGE_SIZE = 5


@dataclass
class LibraryScan:
    """Artists and existing releases discovered from the local music library."""
    # artist_key -> (display_name, list of deezer album IDs seen for this artist)
    artists: dict[str, tuple[str, list[str]]] = field(default_factory=dict)
    existing_album_ids: set[str] = field(default_factory=set)
    existing_album_keys: set[tuple[str, str]] = field(default_factory=set)


@dataclass
class RadarCheckResult:
    artists_discovered: int = 0
    newly_bound: int = 0
    artists_checked: int = 0
    new_releases: list[dict] = field(default_factory=list)
    errors: int = 0


def _norm_name(name: str) -> str:
    """Accent-folded, punctuation-stripped lowercase comparison key."""
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^\w\s]", "", s.casefold())
    return " ".join(s.split())


def _extract_file_meta(filepath: str) -> tuple[str, str, str | None]:
    """Return ``(artist, album, deezer_album_id)`` from a single audio file."""
    ext = os.path.splitext(filepath)[1].lower()
    artist = ""
    album = ""
    comment = ""
    try:
        if ext == ".mp3":
            id3 = ID3(filepath)
            tpe2 = id3.get("TPE2")
            tpe1 = id3.get("TPE1")
            talb = id3.get("TALB")
            artist = (str(tpe2.text[0]) if tpe2 and tpe2.text
                      else (str(tpe1.text[0]) if tpe1 and tpe1.text else ""))
            album = str(talb.text[0]) if talb and talb.text else ""
            for frame in id3.getall("COMM"):
                if frame.text:
                    comment += " " + " ".join(str(x) for x in frame.text)
        elif ext == ".m4a":
            mp4 = MP4(filepath)
            tags = mp4.tags or {}
            artist = next(iter(tags.get("aART") or tags.get("\xa9ART") or []), "")
            album = next(iter(tags.get("\xa9alb") or []), "")
            comment = " ".join(str(x) for x in (tags.get("\xa9cmt") or []))
        else:
            audio = MutagenFile(filepath)
            tags = getattr(audio, "tags", None) or {}
            artist = next(iter(tags.get("albumartist") or tags.get("artist") or []), "")
            album = next(iter(tags.get("album") or []), "")
            comment = " ".join(str(x) for x in (tags.get("comment") or []))
    except Exception:
        pass

    dz_match = _DEEZER_ID_RE.search(comment)
    dz_id = dz_match.group(1) if dz_match else None
    return artist.strip(), album.strip(), dz_id


def discover_library_artists(music_dir: str | None = None) -> LibraryScan:
    """Discover library artists and albums via ``navidrome.db`` (fallback: disk scan)."""
    root_dir = music_dir or config.MUSIC_DIR
    scan = LibraryScan()
    if not root_dir or not os.path.isdir(root_dir):
        return scan

    def _record(artist: str, album: str, dz_id: str | None) -> None:
        if dz_id:
            scan.existing_album_ids.add(dz_id)
        if artist and album:
            scan.existing_album_keys.add((_norm_name(artist), _norm_name(album)))

        key = store.normalize_artist_key(artist)
        if not key or key in _SKIP_ARTISTS:
            return
        display, ids = scan.artists.get(key, (artist, []))
        if dz_id and dz_id not in ids:
            ids.append(dz_id)
        scan.artists[key] = (display, ids)

    indexed_albums = navidrome_index.list_album_summaries(music_dir=root_dir)
    if indexed_albums is not None:
        for entry in indexed_albums:
            _record(entry["artist"], entry["album"], entry["deezer_album_id"])
        return scan

    for current, dirs, files in os.walk(root_dir):
        # Skip hidden staging/backup directories.
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        audio_files = sorted(
            f for f in files
            if os.path.splitext(f)[1].lower() in AUDIO_EXTS
            and not os.path.islink(os.path.join(current, f))
        )
        if not audio_files:
            continue

        sample = os.path.join(current, audio_files[0])
        artist, album, dz_id = _extract_file_meta(sample)

        # Fallback to folder structure (<Artist>/<Album>) when tags are absent.
        rel = os.path.relpath(current, root_dir)
        parts = [p for p in rel.split(os.sep) if p and p != "."]
        if not artist and parts:
            artist = parts[0]
        if not album and len(parts) >= 2:
            album = parts[-1]

        _record(artist, album, dz_id)

    return scan


async def resolve_artist_binding(
    display_name: str,
    known_album_ids: list[str] | None = None,
) -> tuple[str | None, str | None, bool]:
    """Resolve and verify a library artist's ``deezer_artist_id``.

    Returns ``(deezer_artist_id, deezer_artist_name, verified)``.
    """
    want_norm = _norm_name(display_name)
    if not want_norm:
        return None, None, False

    # 1. Exact verification via an already-tagged Deezer album ID.
    for aid in (known_album_ids or [])[:3]:
        try:
            data = await deezer.get_album(aid)
        except Exception as exc:
            logger.debug("Radar album lookup failed for %s: %s", aid, exc)
            continue
        art = data.get("artist") or {}
        dz_id = str(art.get("id") or "").strip()
        dz_name = str(art.get("name") or "").strip()
        if dz_id and dz_name and _norm_name(dz_name) == want_norm:
            return dz_id, dz_name, True

    # 2. Fallback: Deezer artist search with exact normalized name match.
    try:
        hits = await deezer.search_artists(display_name, limit=5)
    except Exception as exc:
        logger.debug("Radar artist search failed for %s: %s", display_name, exc)
        return None, None, False

    for hit in hits:
        dz_id = str(hit.get("id") or "").strip()
        dz_name = str(hit.get("name") or "").strip()
        if dz_id and dz_name and _norm_name(dz_name) == want_norm:
            return dz_id, dz_name, True

    return None, None, False


async def sync_artist_bindings(
    scan: LibraryScan,
    *,
    retry_unverified: bool = False,
    on_progress=None,
) -> int:
    """Bind newly discovered library artists one-time to verified Deezer IDs.

    Returns the count of newly verified bindings.
    """
    newly_bound = 0
    total = len(scan.artists)
    for idx, (key, (display_name, album_ids)) in enumerate(scan.artists.items(), start=1):
        existing = store.get_radar_artist(key)
        if existing:
            if existing["verified"] and existing["deezer_artist_id"]:
                continue
            if not retry_unverified and existing["resolved_at"]:
                continue
        dz_id, dz_name, verified = await resolve_artist_binding(display_name, album_ids)
        store.upsert_radar_artist(
            display_name,
            deezer_artist_id=dz_id,
            deezer_artist_name=dz_name,
            verified=verified,
        )
        if verified and dz_id:
            newly_bound += 1
        if on_progress is not None:
            await on_progress("bind", idx, total)
    return newly_bound


async def check_new_releases(
    music_dir: str | None = None,
    *,
    lookback_days: int | None = None,
    today: date | None = None,
    retry_unverified: bool = False,
    on_progress=None,
) -> RadarCheckResult:
    """Sync library artists and poll Deezer for recent releases."""
    scan = await asyncio.to_thread(discover_library_artists, music_dir)
    result = RadarCheckResult(artists_discovered=len(scan.artists))
    result.newly_bound = await sync_artist_bindings(
        scan, retry_unverified=retry_unverified, on_progress=on_progress
    )

    ref_date = today or datetime.now(timezone.utc).date()
    days = config.RADAR_LOOKBACK_DAYS if lookback_days is None else lookback_days
    cutoff_str = (ref_date - timedelta(days=max(days, 1))).isoformat()

    artists = store.list_radar_artists(include_muted=False, verified_only=True)
    seen_dz_ids: set[str] = set()

    total_artists = len(artists)
    for idx, artist in enumerate(artists, start=1):
        dz_artist_id = artist["deezer_artist_id"]
        if not dz_artist_id or dz_artist_id in seen_dz_ids:
            continue
        seen_dz_ids.add(dz_artist_id)
        try:
            albums = await deezer.get_artist_albums(dz_artist_id, limit=50)
        except Exception as exc:
            logger.warning("Radar fetch failed for %s (%s): %s",
                           artist["display_name"], dz_artist_id, exc)
            result.errors += 1
            continue

        result.artists_checked += 1
        store.mark_artist_checked(artist["artist_key"])
        if on_progress is not None:
            await on_progress("check", idx, total_artists)

        for alb in albums:
            aid = str(alb.get("id") or "").strip()
            title = str(alb.get("title") or "").strip()
            rel_date = str(alb.get("release_date") or "").strip()
            rtype = str(alb.get("record_type") or "album").strip().lower()
            cover = str(alb.get("cover_xl") or alb.get("cover_big") or "")
            if not aid or not title or not rel_date or rel_date < cutoff_str:
                continue
            # Exclude releases already present in the library.
            artist_name = artist["deezer_artist_name"] or artist["display_name"]
            if aid in scan.existing_album_ids:
                continue
            if (_norm_name(artist_name), _norm_name(title)) in scan.existing_album_keys:
                continue

            inserted = store.upsert_radar_release(
                album_id=aid,
                deezer_artist_id=dz_artist_id,
                artist_name=artist_name,
                title=title,
                record_type=rtype,
                release_date=rel_date,
                cover_url=cover,
            )
            if inserted:
                result.new_releases.append({
                    "album_id": aid,
                    "deezer_artist_id": dz_artist_id,
                    "artist_name": artist_name,
                    "title": title,
                    "record_type": rtype,
                    "release_date": rel_date,
                    "cover_url": cover,
                })

    return result


def partition_releases(releases: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split releases into ``(albums_and_eps, singles_and_others)``."""
    primary = [r for r in releases if (r.get("record_type") or "album").lower() in PRIMARY_RECORD_TYPES]
    singles = [r for r in releases if (r.get("record_type") or "album").lower() not in PRIMARY_RECORD_TYPES]
    return primary, singles


def paginate(items: list, page: int, page_size: int = DIGEST_PAGE_SIZE) -> tuple[list, int, int]:
    """Return ``(slice, clamped_page, total_pages)``."""
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    clamped = max(0, min(page, total_pages - 1))
    start = clamped * page_size
    return items[start:start + page_size], clamped, total_pages


def seconds_until_next_friday(
    now: datetime | None = None,
    hour_utc: int | None = None,
) -> float:
    """Compute seconds until the next Friday at ``hour_utc:00 UTC``."""
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    target_hour = config.RADAR_CHECK_HOUR_UTC if hour_utc is None else hour_utc
    target_hour = max(0, min(23, int(target_hour)))
    # Friday is weekday() == 4.
    days_ahead = (4 - ref.weekday()) % 7
    target = ref.replace(hour=target_hour, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
    if target <= ref:
        target += timedelta(days=7)
    return (target - ref).total_seconds()
