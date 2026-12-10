"""External artist recommendations via Deezer ``/artist/{id}/related``.

Seeds come from recent top scrobbles in ``navidrome.db`` with a clean fallback
to Navidrome Subsonic ``getAlbumList2`` (frequent/recent) and local library
folders. Artists already in the local library or dismissed in ``store.py`` are
excluded.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import os
import re
import unicodedata

import analytics
import config
from metadata import deezer
import navidrome
import store

logger = logging.getLogger(__name__)

_NON_ALNUM_RE = re.compile(r"[^\w\s]+", re.UNICODE)


def normalize_artist_name(name: str) -> str:
    """Case-, diacritic-, and punctuation-normalized artist comparison key."""
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = _NON_ALNUM_RE.sub(" ", s)
    return " ".join(s.split()).casefold()


def local_library_artist_keys(music_dir: str | None = None) -> set[str]:
    """Return normalized names of all artist folders currently in ``MUSIC_DIR``."""
    root = music_dir or config.MUSIC_DIR
    keys: set[str] = set()
    if not root or not os.path.isdir(root):
        return keys
    try:
        for entry in os.scandir(root):
            if not entry.is_dir() or entry.name.startswith((".", "lost")):
                continue
            k = normalize_artist_name(entry.name)
            if k:
                keys.add(k)
    except OSError:
        pass
    return keys


@dataclass
class Recommendation:
    artist_key: str
    artist_name: str
    deezer_artist_id: str
    based_on: list[str] = field(default_factory=list)
    fans: int = 0
    top_album_id: str = ""
    top_album_title: str = ""
    top_album_year: str = ""

    @property
    def deezer_artist_url(self) -> str:
        return f"https://www.deezer.com/artist/{self.deezer_artist_id}"

    @property
    def deezer_album_url(self) -> str:
        if self.top_album_id:
            return f"https://www.deezer.com/album/{self.top_album_id}"
        return self.deezer_artist_url


async def get_seed_artists(limit: int = 8) -> tuple[list[str], str]:
    """Return ``(seed_artist_names, source_label)``."""
    if analytics.is_configured():
        seeds = await asyncio.to_thread(analytics.get_recent_top_artists, days=90, limit=limit)
        if seeds:
            return seeds, "recent scrobbles"

    if config.NAVI_LOGIN and config.NAVI_PASS:
        seen: set[str] = set()
        seeds: list[str] = []
        for list_type in ("frequent", "recent"):
            try:
                albums = await navidrome.get_album_list2(list_type, size=20)
            except Exception as exc:
                logger.debug("Subsonic getAlbumList2(%s) failed: %s", list_type, exc)
                continue
            for alb in albums:
                name = (alb.get("artist") or "").strip()
                key = normalize_artist_name(name)
                if key and key not in seen:
                    seen.add(key)
                    seeds.append(name)
                    if len(seeds) >= limit:
                        return seeds, "Navidrome listening"
        if seeds:
            return seeds, "Navidrome listening"

    # Last resort: local artist folders
    root = config.MUSIC_DIR
    if root and os.path.isdir(root):
        names = [
            e.name for e in sorted(os.scandir(root), key=lambda x: x.name.casefold())
            if e.is_dir() and not e.name.startswith((".", "lost"))
        ][:limit]
        if names:
            return names, "local library"

    return [], "none"


async def _resolve_deezer_artist_id(artist_name: str) -> str | None:
    cached = await asyncio.to_thread(store.get_radar_artist, artist_name)
    if cached and cached.get("deezer_artist_id"):
        return str(cached["deezer_artist_id"])
    try:
        hits = await deezer.search_artists(artist_name, limit=5)
    except Exception:
        return None
    if not hits:
        return None
    target = normalize_artist_name(artist_name)
    for h in hits:
        if normalize_artist_name(h.get("name") or "") == target:
            return str(h["id"])
    return str(hits[0]["id"]) if hits[0].get("id") else None


def _pick_top_album(albums: list[dict]) -> dict | None:
    if not albums:
        return None
    full_albums = [a for a in albums if (a.get("record_type") or "").lower() == "album"]
    pool = full_albums or [a for a in albums if (a.get("record_type") or "").lower() == "ep"] or albums
    pool.sort(key=lambda a: (int(a.get("fans") or 0), str(a.get("release_date") or "")), reverse=True)
    return pool[0]


async def build_recommendations(
    *,
    seed_limit: int = 8,
    max_results: int = 20,
) -> tuple[list[Recommendation], str]:
    """Fetch, filter, rank, and enrich external artist recommendations.

    Returns ``(recommendations, source_label)``.
    """
    seeds, source_label = await get_seed_artists(limit=seed_limit)
    if not seeds:
        return [], source_label

    owned_keys = await asyncio.to_thread(local_library_artist_keys)
    dismissed_rows = await asyncio.to_thread(store.list_dismissed_rec_artists)
    dismissed_keys = {r["artist_key"] for r in dismissed_rows}
    seed_keys = {normalize_artist_name(s) for s in seeds}

    # Resolve seed IDs
    seed_ids = await asyncio.gather(*(_resolve_deezer_artist_id(s) for s in seeds))

    # Fetch related artists for each resolved seed
    async def _fetch_related(seed_name: str, deezer_id: str | None) -> tuple[str, list[dict]]:
        if not deezer_id:
            return seed_name, []
        try:
            rel = await deezer.get_artist_related(deezer_id, limit=15)
            return seed_name, rel
        except Exception as exc:
            logger.debug("Deezer related failed for %s (%s): %s", seed_name, deezer_id, exc)
            return seed_name, []

    related_batches = await asyncio.gather(*(
        _fetch_related(sname, sid) for sname, sid in zip(seeds, seed_ids)
    ))

    candidates: dict[str, Recommendation] = {}
    for seed_name, rel_list in related_batches:
        for item in rel_list:
            name = (item.get("name") or "").strip()
            aid = str(item.get("id") or "")
            if not name or not aid:
                continue
            key = normalize_artist_name(name)
            if not key or key in owned_keys or key in dismissed_keys or key in seed_keys:
                continue
            rec = candidates.get(key)
            if rec is None:
                rec = Recommendation(
                    artist_key=key,
                    artist_name=name,
                    deezer_artist_id=aid,
                    based_on=[seed_name],
                    fans=int(item.get("nb_fan") or 0),
                )
                candidates[key] = rec
            else:
                if seed_name not in rec.based_on:
                    rec.based_on.append(seed_name)
                rec.fans = max(rec.fans, int(item.get("nb_fan") or 0))

    ranked = sorted(
        candidates.values(),
        key=lambda r: (len(r.based_on), r.fans),
        reverse=True,
    )[:max_results]

    # Enrich each recommendation with its top album
    async def _attach_top_album(rec: Recommendation) -> None:
        try:
            albums = await deezer.get_artist_albums(rec.deezer_artist_id, limit=15)
        except Exception:
            return
        best = _pick_top_album(albums)
        if best:
            rec.top_album_id = str(best.get("id") or "")
            rec.top_album_title = str(best.get("title") or "").strip()
            rdate = str(best.get("release_date") or "")
            rec.top_album_year = rdate[:4] if len(rdate) >= 4 else ""

    await asyncio.gather(*(_attach_top_album(r) for r in ranked))
    return ranked, source_label
