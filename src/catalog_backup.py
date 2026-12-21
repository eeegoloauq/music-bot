"""Catalog backup export (library.json + library.md) and universal import/restore.

Supports diff-based restore from versioned ``library.json`` as well as
``.csv`` (Exportify / Soundiiz / TuneMyMusic) and ``.m3u`` / ``.m3u8`` files
through a single deduplicating pipeline.
"""

import asyncio
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
import logging
import os
import re

import config
from library.files import list_audio_files, _title_from_filename
import navidrome
import navidrome_index
import retagger

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

_DEEZER_ALBUM_RE = re.compile(r"deezer\.com/album/(\d+)", re.IGNORECASE)
_EXTINF_RE = re.compile(r"^#EXTINF:[^,]*,(.*)$", re.IGNORECASE)
_NORM_RE = re.compile(r"[^a-z0-9]+")


def _norm(text: str) -> str:
    return _NORM_RE.sub(" ", (text or "").casefold()).strip()


def _extract_deezer_id(comment: str) -> str:
    m = _DEEZER_ALBUM_RE.search(comment or "")
    return m.group(1) if m else ""


# --- export -----------------------------------------------------------------

def scan_library_catalog(music_dir: str) -> list[dict]:
    """Scan local music library into structured album/track dicts.

    Uses read-only ``navidrome.db`` when available and aligned with
    ``music_dir``; falls back to Mutagen disk scan otherwise.
    """
    indexed = navidrome_index.list_catalog_albums(music_dir=music_dir)
    if indexed is not None:
        return indexed

    albums = []
    for folder, artist_dir, album_dir in retagger.scan_albums(music_dir):
        files = list_audio_files(folder)
        if not files:
            continue
        tracks = []
        deezer_id = ""
        year = ""
        album_artist = artist_dir
        album_title = album_dir
        for fp in files:
            summary = retagger._read_file_summary(fp)
            if not deezer_id and summary["comment"]:
                deezer_id = _extract_deezer_id(summary["comment"])
            if not year and summary["releasedate"]:
                year = summary["releasedate"][:4]
            if summary["albumartist"]:
                album_artist = summary["albumartist"]
            if summary["album"]:
                album_title = summary["album"]
            tracks.append({
                "title": summary["title"] or _title_from_filename(os.path.basename(fp)),
                "artist": summary["artist"] or album_artist,
                "tracknumber": summary["tracknumber"],
                "isrc": summary["isrc"],
            })
        tracks.sort(key=lambda t: (t["tracknumber"] or 9999, t["title"].casefold()))
        albums.append({
            "artist": album_artist,
            "album": album_title,
            "year": year,
            "deezer_album_id": deezer_id,
            "tracks": tracks,
        })
    albums.sort(key=lambda a: (a["artist"].casefold(), a["year"], a["album"].casefold()))
    return albums


async def _fetch_navidrome_extras() -> tuple[list[dict], dict]:
    """Best-effort fetch of Navidrome playlists and starred items."""
    playlists_out: list[dict] = []
    starred_out: dict = {"artists": [], "albums": [], "songs": []}
    if not config.NAVI_LOGIN or not config.NAVI_PASS:
        return playlists_out, starred_out

    indexed_playlists = await asyncio.to_thread(navidrome_index.list_playlists)
    if indexed_playlists is not None:
        playlists_out = indexed_playlists
    else:
        try:
            playlists = await navidrome.get_playlists()
            for pl in playlists:
                pid = pl.get("id")
                if not pid:
                    continue
                try:
                    full = await navidrome.get_playlist(str(pid))
                except Exception:
                    continue
                entries = full.get("entry") or []
                if isinstance(entries, dict):
                    entries = [entries]
                tracks = [
                    {
                        "artist": e.get("artist", ""),
                        "album": e.get("album", ""),
                        "title": e.get("title", ""),
                    }
                    for e in entries if isinstance(e, dict)
                ]
                playlists_out.append({
                    "name": full.get("name") or pl.get("name", "Untitled"),
                    "comment": full.get("comment") or "",
                    "tracks": tracks,
                })
        except Exception as exc:
            logger.debug("Backup: skipped Navidrome playlists (%s)", exc)

    try:
        starred = await navidrome.get_starred()
        starred_out = {
            "artists": [a.get("name", "") for a in starred.get("artists", []) if a.get("name")],
            "albums": [
                {"artist": a.get("artist", ""), "album": a.get("name", "")}
                for a in starred.get("albums", []) if a.get("name")
            ],
            "songs": [
                {
                    "artist": s.get("artist", ""),
                    "album": s.get("album", ""),
                    "title": s.get("title", ""),
                }
                for s in starred.get("songs", []) if s.get("title")
            ],
        }
    except Exception as exc:
        logger.debug("Backup: skipped Navidrome starred (%s)", exc)

    return playlists_out, starred_out


async def build_backup(music_dir: str | None = None) -> dict:
    """Build a versioned catalog backup dict from local library + Navidrome."""
    root = music_dir or config.MUSIC_DIR
    albums, (playlists, starred) = await asyncio.gather(
        asyncio.to_thread(scan_library_catalog, root),
        _fetch_navidrome_extras(),
    )
    artists = sorted({a["artist"] for a in albums if a["artist"]}, key=str.casefold)
    track_count = sum(len(a["tracks"]) for a in albums)
    return {
        "schema_version": SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "stats": {
            "artists": len(artists),
            "albums": len(albums),
            "tracks": track_count,
            "playlists": len(playlists),
        },
        "albums": albums,
        "playlists": playlists,
        "starred": starred,
    }


def render_json(backup: dict) -> bytes:
    return json.dumps(backup, indent=2, ensure_ascii=False).encode("utf-8")


def render_markdown(backup: dict) -> str:
    stats = backup.get("stats") or {}
    lines = [
        "# Music Library Catalog",
        "",
        f"Exported: {backup.get('exported_at', '')}",
        "",
        f"- **Artists:** {stats.get('artists', 0)}",
        f"- **Albums:** {stats.get('albums', 0)}",
        f"- **Tracks:** {stats.get('tracks', 0)}",
        f"- **Playlists:** {stats.get('playlists', 0)}",
        "",
        "## Albums",
        "",
    ]

    current_artist = None
    for alb in backup.get("albums") or []:
        artist = alb.get("artist") or "Unknown Artist"
        if artist != current_artist:
            if current_artist is not None:
                lines.append("")
            lines.append(f"### {artist}")
            current_artist = artist
        year = f" ({alb['year']})" if alb.get("year") else ""
        count = len(alb.get("tracks") or [])
        dz = f" · [Deezer](https://www.deezer.com/album/{alb['deezer_album_id']})" if alb.get("deezer_album_id") else ""
        lines.append(f"- **{alb.get('album', 'Unknown')}**{year} — {count} tracks{dz}")

    playlists = backup.get("playlists") or []
    if playlists:
        lines.extend(["", "## Playlists", ""])
        for pl in playlists:
            lines.append(f"### {pl.get('name', 'Untitled')} ({len(pl.get('tracks') or [])} tracks)")
            for t in pl.get("tracks") or []:
                lines.append(f"- {t.get('artist', '')} — {t.get('title', '')}")
            lines.append("")

    starred = backup.get("starred") or {}
    if any(starred.get(k) for k in ("artists", "albums", "songs")):
        lines.extend(["", "## Starred", ""])
        if starred.get("artists"):
            lines.append("### Artists")
            for a in starred["artists"]:
                lines.append(f"- {a}")
            lines.append("")
        if starred.get("albums"):
            lines.append("### Albums")
            for a in starred["albums"]:
                lines.append(f"- {a.get('artist', '')} — {a.get('album', '')}")
            lines.append("")
        if starred.get("songs"):
            lines.append("### Tracks")
            for s in starred["songs"]:
                lines.append(f"- {s.get('artist', '')} — {s.get('title', '')}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# --- universal import / restore ---------------------------------------------

@dataclass(frozen=True)
class ImportItem:
    kind: str  # "album" or "track"
    artist: str
    title: str  # album title when kind=="album", track title when kind=="track"
    album: str = ""
    isrc: str = ""
    deezer_album_id: str = ""
    deezer_track_id: str = ""

    @property
    def label(self) -> str:
        return f"{self.artist} — {self.title}" if self.artist else self.title


@dataclass(frozen=True)
class ImportDiff:
    total: int
    present: list[ImportItem]
    missing: list[ImportItem]


def _dedup_items(items: list[ImportItem]) -> list[ImportItem]:
    seen: set[tuple] = set()
    out: list[ImportItem] = []
    for item in items:
        if item.kind == "album" and item.deezer_album_id:
            key = ("album_id", item.deezer_album_id)
        elif item.isrc:
            key = ("isrc", item.isrc.upper())
        else:
            key = (item.kind, _norm(item.artist), _norm(item.title))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def parse_library_json(raw: bytes) -> list[ImportItem]:
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("albums"), list):
        raise ValueError("Not a valid library.json backup (missing 'albums' list).")
    items = []
    for alb in data["albums"]:
        if not isinstance(alb, dict):
            continue
        artist = str(alb.get("artist") or "").strip()
        title = str(alb.get("album") or "").strip()
        dz_id = str(alb.get("deezer_album_id") or "").strip()
        if not (title or dz_id):
            continue
        items.append(ImportItem(
            kind="album",
            artist=artist,
            title=title,
            album=title,
            deezer_album_id=dz_id,
        ))
    return _dedup_items(items)


def parse_csv(raw: bytes) -> list[ImportItem]:
    text = raw.decode("utf-8-sig", errors="replace")
    sample = text[:4096]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        raise ValueError("CSV file has no header row.")

    def _pick(row: dict, candidates: tuple[str, ...]) -> str:
        lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        for name in candidates:
            if lowered.get(name):
                return lowered[name]
        return ""

    items = []
    for row in reader:
        title = _pick(row, ("track name", "title", "track", "song", "name"))
        artist = _pick(row, ("artist name(s)", "artist name", "artist", "artists"))
        album = _pick(row, ("album name", "album"))
        isrc = _pick(row, ("isrc",)).upper()
        # Exportify joins multiple artists with ";" or ","
        if ";" in artist:
            artist = artist.split(";", 1)[0].strip()
        if not title:
            continue
        items.append(ImportItem(
            kind="track",
            artist=artist,
            title=title,
            album=album,
            isrc=isrc,
        ))
    return _dedup_items(items)


def parse_m3u(raw: bytes) -> list[ImportItem]:
    text = raw.decode("utf-8-sig", errors="replace")
    items = []
    pending_extinf: tuple[str, str] | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _EXTINF_RE.match(line)
        if m:
            label = m.group(1).strip()
            artist, title = "", label
            for sep in (" - ", " — ", " – "):
                if sep in label:
                    artist, title = label.split(sep, 1)
                    break
            pending_extinf = (artist.strip(), title.strip())
            continue
        if line.startswith("#"):
            continue
        if pending_extinf:
            artist, title = pending_extinf
            pending_extinf = None
        else:
            stem = _title_from_filename(os.path.basename(line))
            artist, title = "", stem
            for sep in (" - ", " — ", " – "):
                if sep in stem:
                    artist, title = stem.split(sep, 1)
                    break
        if title:
            items.append(ImportItem(kind="track", artist=artist.strip(), title=title.strip()))

    if pending_extinf and pending_extinf[1]:
        items.append(ImportItem(kind="track", artist=pending_extinf[0], title=pending_extinf[1]))
    return _dedup_items(items)


SUPPORTED_IMPORT_EXTS = {".json", ".csv", ".m3u", ".m3u8"}


def parse_import(filename: str, raw: bytes) -> list[ImportItem]:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".json":
        return parse_library_json(raw)
    if ext == ".csv":
        return parse_csv(raw)
    if ext in {".m3u", ".m3u8"}:
        return parse_m3u(raw)
    raise ValueError(f"Unsupported import format: {ext or 'unknown'}")


def diff_against_library(items: list[ImportItem], music_dir: str | None = None) -> ImportDiff:
    """Deduplicate parsed import items against the local Navidrome library."""
    catalog = scan_library_catalog(music_dir or config.MUSIC_DIR)

    existing_dz: set[str] = set()
    existing_isrcs: set[str] = set()
    existing_albums: set[tuple[str, str]] = set()
    existing_tracks: set[tuple[str, str]] = set()

    for alb in catalog:
        if alb["deezer_album_id"]:
            existing_dz.add(alb["deezer_album_id"])
        existing_albums.add((_norm(alb["artist"]), _norm(alb["album"])))
        for t in alb["tracks"]:
            if t["isrc"]:
                existing_isrcs.add(t["isrc"].upper())
            existing_tracks.add((_norm(t["artist"]), _norm(t["title"])))
            if alb["artist"]:
                existing_tracks.add((_norm(alb["artist"]), _norm(t["title"])))

    present: list[ImportItem] = []
    missing: list[ImportItem] = []
    for item in items:
        found = False
        if item.kind == "album":
            if item.deezer_album_id and item.deezer_album_id in existing_dz:
                found = True
            elif (_norm(item.artist), _norm(item.title)) in existing_albums:
                found = True
        else:
            if item.isrc and item.isrc.upper() in existing_isrcs:
                found = True
            elif (_norm(item.artist), _norm(item.title)) in existing_tracks:
                found = True
        if found:
            present.append(item)
        else:
            missing.append(item)

    return ImportDiff(total=len(items), present=present, missing=missing)
