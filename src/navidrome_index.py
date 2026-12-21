"""Read-only library index backed by Navidrome's SQLite database (``navidrome.db``).

Reuses :func:`analytics._connect_readonly` so every library-wide read (backup
export, playlist diff/matching, hygiene audit, Release Friday radar, inline
queries) avoids full HDD Mutagen scans when ``NAVIDROME_DB_PATH`` is mounted.

Every query:
- filters ``COALESCE(missing, 0) = 0`` when the ``missing`` column exists so
  deleted/missing files are never treated as live;
- returns ``None`` when the database is unconfigured, missing expected tables,
  or raises an error, allowing callers to fall back cleanly to disk scans.
"""

from __future__ import annotations

import json
import logging
import os
import re

import analytics
import config
from library.files import _DEEZER_ID_RE, _title_from_filename

logger = logging.getLogger(__name__)

_ALBUM_URL_RE = re.compile(
    r"(?:tidal\.com|(?:www\.)?deezer\.com)/album/(\d+)",
    re.IGNORECASE,
)


def use_for_music_dir(music_dir: str | None = None, *, db_path: str | None = None) -> bool:
    """True when ``navidrome.db`` is available and matches ``music_dir``."""
    available = bool(db_path and os.path.isfile(db_path)) if db_path else analytics.is_configured()
    if not available:
        return False
    if music_dir is None or not config.MUSIC_DIR:
        return True
    return os.path.realpath(music_dir) == os.path.realpath(config.MUSIC_DIR)


def _normalize_rel_path(raw_path: str, music_dir: str = "") -> str:
    """Normalize ``media_file.path`` to a safe path relative to ``music_dir``."""
    text = (raw_path or "").strip()
    if not text:
        return ""
    if music_dir:
        root = os.path.normpath(music_dir)
        cand = os.path.normpath(text)
        if cand == root:
            return ""
        if cand.startswith(root + os.sep):
            text = cand[len(root) + len(os.sep):]
    text = text.replace("\\", "/").lstrip("/")
    norm = os.path.normpath(text)
    if norm in ("", ".") or norm == ".." or norm.startswith(".." + os.sep):
        return ""
    return norm


def _parse_tags_json(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, (str, bytes, bytearray)):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _extract_isrc(tags: dict) -> str:
    if not tags:
        return ""
    for key in ("isrc", "ISRC"):
        val = tags.get(key)
        candidates = val if isinstance(val, list) else ([val] if val is not None else [])
        for item in candidates:
            if isinstance(item, dict):
                item = item.get("value") if "value" in item else item.get("VALUE")
            text = str(item or "").strip().upper()
            if text:
                return text
    return ""


def _extract_deezer_id(comment: str) -> str:
    m = _DEEZER_ID_RE.search(comment or "")
    return m.group(1) if m else ""


def _extract_album_url_id(comment: str) -> str:
    m = _ALBUM_URL_RE.search(comment or "")
    return m.group(1) if m else ""


def _year_from_row(release_date: str, date_val: str, year_val: object) -> str:
    for candidate in (release_date, date_val):
        text = str(candidate or "").strip()
        if len(text) >= 4 and text[:4].isdigit():
            return text[:4]
    if year_val is not None:
        try:
            y = int(year_val)
            if y > 0:
                return str(y)
        except (TypeError, ValueError):
            pass
    return ""


def _select_col(cols: set[str], name: str, fallback: str, alias: str = "m") -> str:
    prefix = f"{alias}." if alias else ""
    if name in cols:
        return f"{prefix}{name} AS {name}"
    return f"{fallback} AS {name}"


def _missing_where(cols: set[str], alias: str = "m") -> str:
    if "missing" not in cols:
        return ""
    prefix = f"{alias}." if alias else ""
    return f"COALESCE({prefix}missing, 0) = 0"


def list_media_files(
    *,
    music_dir: str | None = None,
    db_path: str | None = None,
) -> list[dict] | None:
    """Return normalized live rows from ``media_file`` (or ``None`` if unavailable)."""
    root = music_dir if music_dir is not None else config.MUSIC_DIR
    if not use_for_music_dir(music_dir, db_path=db_path):
        return None
    try:
        with analytics._connect_readonly(db_path) as conn:
            if not analytics._has_table(conn, "media_file"):
                return None
            cols = analytics._table_columns(conn, "media_file")
            select_exprs = [
                _select_col(cols, "id", "''"),
                _select_col(cols, "path", "''"),
                _select_col(cols, "title", "''"),
                _select_col(cols, "album", "''"),
                _select_col(cols, "artist", "''"),
                _select_col(cols, "album_artist", "''"),
                _select_col(cols, "album_id", "''"),
                _select_col(cols, "track_number", "0"),
                _select_col(cols, "release_date", "''"),
                _select_col(cols, "date", "''"),
                _select_col(cols, "year", "0"),
                _select_col(cols, "comment", "''"),
                _select_col(cols, "tags", "'{}'"),
                _select_col(cols, "duration", "0"),
                _select_col(cols, "size", "0"),
                _select_col(cols, "suffix", "''"),
                _select_col(cols, "has_cover_art", "0"),
            ]
            where_sql = _missing_where(cols)
            sql = f"SELECT {', '.join(select_exprs)} FROM media_file m"
            if where_sql:
                sql += f" WHERE {where_sql}"
            rows = conn.execute(sql).fetchall()
    except Exception as exc:
        logger.warning("Failed to read media_file index from navidrome.db: %s", exc)
        return None

    out: list[dict] = []
    for r in rows:
        rel_path = _normalize_rel_path(str(r["path"] or ""), root)
        comment = str(r["comment"] or "")
        tags = _parse_tags_json(r["tags"])
        try:
            track_number = int(r["track_number"] or 0)
        except (TypeError, ValueError):
            track_number = 0
        try:
            duration = float(r["duration"] or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        try:
            size = int(r["size"] or 0)
        except (TypeError, ValueError):
            size = 0
        release_date = str(r["release_date"] or "").strip()
        date_val = str(r["date"] or "").strip()
        out.append({
            "id": str(r["id"] or "").strip(),
            "path": rel_path,
            "title": str(r["title"] or "").strip(),
            "album": str(r["album"] or "").strip(),
            "artist": str(r["artist"] or "").strip(),
            "album_artist": str(r["album_artist"] or "").strip(),
            "album_id": str(r["album_id"] or "").strip(),
            "track_number": track_number,
            "release_date": release_date,
            "date": date_val,
            "year": _year_from_row(release_date, date_val, r["year"]),
            "comment": comment,
            "isrc": _extract_isrc(tags),
            "deezer_album_id": _extract_deezer_id(comment),
            "album_url_id": _extract_album_url_id(comment),
            "duration": duration,
            "size": size,
            "suffix": str(r["suffix"] or "").strip().lower(),
            "has_cover_art": bool(r["has_cover_art"]),
        })
    return out


def list_catalog_albums(
    *,
    music_dir: str | None = None,
    db_path: str | None = None,
) -> list[dict] | None:
    """Return catalog backup album dicts grouped from ``navidrome.db``."""
    files = list_media_files(music_dir=music_dir, db_path=db_path)
    if files is None:
        return None

    groups: dict[str, dict] = {}
    for row in files:
        rel_path = row["path"]
        folder_rel = os.path.dirname(rel_path) if rel_path else ""
        parts = [p for p in folder_rel.split(os.sep) if p and p != "."]
        fallback_artist = parts[0] if parts else ""
        fallback_album = parts[-1] if len(parts) >= 2 else (parts[0] if parts else "")

        group_key = row["album_id"] or folder_rel or f"{row['album_artist']}|{row['album']}"
        entry = groups.get(group_key)
        if entry is None:
            entry = {
                "artist": row["album_artist"] or row["artist"] or fallback_artist,
                "album": row["album"] or fallback_album,
                "year": row["year"],
                "deezer_album_id": row["deezer_album_id"],
                "tracks": [],
            }
            groups[group_key] = entry
        else:
            if not entry["deezer_album_id"] and row["deezer_album_id"]:
                entry["deezer_album_id"] = row["deezer_album_id"]
            if not entry["year"] and row["year"]:
                entry["year"] = row["year"]
            if not entry["artist"] and (row["album_artist"] or row["artist"]):
                entry["artist"] = row["album_artist"] or row["artist"]
            if not entry["album"] and row["album"]:
                entry["album"] = row["album"]

        title = row["title"] or (_title_from_filename(os.path.basename(rel_path)) if rel_path else "")
        entry["tracks"].append({
            "title": title,
            "artist": row["artist"] or entry["artist"],
            "tracknumber": row["track_number"],
            "isrc": row["isrc"],
        })

    albums = list(groups.values())
    for alb in albums:
        alb["tracks"].sort(key=lambda t: (t["tracknumber"] or 9999, t["title"].casefold()))
    albums.sort(key=lambda a: (a["artist"].casefold(), a["year"], a["album"].casefold()))
    return albums


def list_album_summaries(
    *,
    music_dir: str | None = None,
    db_path: str | None = None,
) -> list[dict] | None:
    """Return one summary dict per album directory from ``navidrome.db``."""
    files = list_media_files(music_dir=music_dir, db_path=db_path)
    if files is None:
        return None

    groups: dict[str, dict] = {}
    for row in files:
        rel_path = row["path"]
        if not rel_path:
            continue
        folder_rel = os.path.dirname(rel_path)
        if not folder_rel or folder_rel == ".":
            continue
        parts = [p for p in folder_rel.split(os.sep) if p and p != "."]
        entry = groups.get(folder_rel)
        if entry is None:
            entry = {
                "rel_folder": folder_rel,
                "albumartist": row["album_artist"],
                "artist": row["album_artist"] or row["artist"] or (parts[0] if parts else ""),
                "album": row["album"] or (parts[-1] if len(parts) >= 2 else ""),
                "deezer_album_id": row["deezer_album_id"] or None,
                "has_cover_art": row["has_cover_art"],
                "track_count": 1,
            }
            groups[folder_rel] = entry
        else:
            entry["track_count"] += 1
            if not entry["albumartist"] and row["album_artist"]:
                entry["albumartist"] = row["album_artist"]
            if not entry["artist"] and (row["album_artist"] or row["artist"]):
                entry["artist"] = row["album_artist"] or row["artist"]
            if not entry["album"] and row["album"]:
                entry["album"] = row["album"]
            if not entry["deezer_album_id"] and row["deezer_album_id"]:
                entry["deezer_album_id"] = row["deezer_album_id"]
            if row["has_cover_art"]:
                entry["has_cover_art"] = True

    return sorted(groups.values(), key=lambda g: g["rel_folder"])


def list_playlists(*, db_path: str | None = None) -> list[dict] | None:
    """Return Navidrome playlists with tracks in one read-only SQLite session."""
    if not (bool(db_path and os.path.isfile(db_path)) if db_path else analytics.is_configured()):
        return None
    try:
        with analytics._connect_readonly(db_path) as conn:
            if not (
                analytics._has_table(conn, "playlist")
                and analytics._has_table(conn, "playlist_tracks")
                and analytics._has_table(conn, "media_file")
            ):
                return None
            pl_cols = analytics._table_columns(conn, "playlist")
            pt_cols = analytics._table_columns(conn, "playlist_tracks")
            mf_cols = analytics._table_columns(conn, "media_file")

            pl_comment = "p.comment AS comment" if "comment" in pl_cols else "'' AS comment"
            pl_rows = conn.execute(
                f"SELECT p.id AS id, p.name AS name, {pl_comment} FROM playlist p ORDER BY p.name COLLATE NOCASE"
            ).fetchall()

            order_col = "pt.id" if "id" in pt_cols else "pt.rowid"
            where_sql = _missing_where(mf_cols, alias="m")
            join_sql = (
                "SELECT pt.playlist_id AS playlist_id, "
                "COALESCE(m.artist, '') AS artist, "
                "COALESCE(m.album, '') AS album, "
                "COALESCE(m.title, '') AS title "
                "FROM playlist_tracks pt "
                "JOIN media_file m ON m.id = pt.media_file_id"
            )
            if where_sql:
                join_sql += f" WHERE {where_sql}"
            join_sql += f" ORDER BY pt.playlist_id, {order_col}"
            track_rows = conn.execute(join_sql).fetchall()
    except Exception as exc:
        logger.warning("Failed to read playlists from navidrome.db: %s", exc)
        return None

    tracks_by_pid: dict[str, list[dict]] = {}
    for r in track_rows:
        pid = str(r["playlist_id"] or "")
        tracks_by_pid.setdefault(pid, []).append({
            "artist": str(r["artist"] or ""),
            "album": str(r["album"] or ""),
            "title": str(r["title"] or ""),
        })

    return [
        {
            "name": str(pl["name"] or "Untitled"),
            "comment": str(pl["comment"] or ""),
            "tracks": tracks_by_pid.get(str(pl["id"] or ""), []),
        }
        for pl in pl_rows
    ]


def search_local_albums(
    query: str,
    music_dir: str,
    limit: int = 5,
    *,
    db_path: str | None = None,
) -> list[dict] | None:
    """Search album folders in ``navidrome.db`` matching ``query``."""
    files = list_media_files(music_dir=music_dir, db_path=db_path)
    if files is None:
        return None

    query_lower = (query or "").lower()
    groups: dict[str, dict] = {}
    for row in files:
        rel_path = row["path"]
        if not rel_path:
            continue
        folder_rel = os.path.dirname(rel_path)
        if not folder_rel or folder_rel == ".":
            continue
        parts = [p for p in folder_rel.split(os.sep) if p and p != "."]
        if len(parts) < 2:
            continue
        entry = groups.get(folder_rel)
        if entry is None:
            groups[folder_rel] = {
                "artist": parts[0],
                "album": parts[-1],
                "path": os.path.join(music_dir, folder_rel),
                "tracks": 1,
                "album_pid": row["album_url_id"],
            }
        else:
            entry["tracks"] += 1
            if not entry["album_pid"] and row["album_url_id"]:
                entry["album_pid"] = row["album_url_id"]

    results: list[dict] = []
    for entry in groups.values():
        if query_lower in f"{entry['artist']} {entry['album']}".lower():
            results.append(entry)
            if len(results) >= limit:
                break
    return results


def search_local_tracks(
    query: str,
    music_dir: str,
    limit: int = 10,
    *,
    db_path: str | None = None,
) -> list[dict] | None:
    """Search tracks in ``navidrome.db`` matching ``query``."""
    files = list_media_files(music_dir=music_dir, db_path=db_path)
    if files is None:
        return None

    query_lower = (query or "").lower()
    results: list[dict] = []
    for row in files:
        rel_path = row["path"]
        if not rel_path:
            continue
        folder_rel = os.path.dirname(rel_path)
        parts = [p for p in folder_rel.split(os.sep) if p and p != "."]
        if len(parts) < 2:
            continue
        artist = parts[0]
        album = parts[-1]
        filename_title = _title_from_filename(os.path.basename(rel_path))
        haystack = f"{artist} {filename_title} {row['artist']} {row['title']}".lower()
        if query_lower not in haystack:
            continue
        results.append({
            "artist": artist,
            "album": album,
            "title": filename_title,
            "path": os.path.join(music_dir, rel_path),
            "duration": int(row["duration"]),
            "album_pid": row["album_url_id"],
        })
        if len(results) >= limit:
            break
    return results


def find_album_id_for_dir(
    album_dir: str,
    music_dir: str,
    *,
    db_path: str | None = None,
) -> str | None:
    """Return Deezer/Tidal album ID from ``navidrome.db`` for ``album_dir``.

    Returns ``None`` when the DB is unavailable so callers can fall back to disk;
    returns ``""`` when the folder is indexed without an album URL comment.
    """
    if not use_for_music_dir(music_dir, db_path=db_path):
        return None
    rel_dir = _normalize_rel_path(album_dir, music_dir)
    if not rel_dir:
        return None
    rel_posix = rel_dir.replace(os.sep, "/")
    try:
        with analytics._connect_readonly(db_path) as conn:
            if not analytics._has_table(conn, "media_file"):
                return None
            cols = analytics._table_columns(conn, "media_file")
            if "comment" not in cols:
                return None
            where_parts = ["(path LIKE ? OR path LIKE ?)"]
            params = [f"{rel_posix}/%", f"{rel_posix.replace('/', os.sep)}%"]
            missing_sql = _missing_where(cols, alias="")
            if missing_sql:
                where_parts.append(missing_sql)
            rows = conn.execute(
                f"SELECT path, comment FROM media_file WHERE {' AND '.join(where_parts)}",
                params,
            ).fetchall()
    except Exception as exc:
        logger.warning("Failed to query album comment from navidrome.db: %s", exc)
        return None

    matched_any = False
    for r in rows:
        row_rel = _normalize_rel_path(str(r["path"] or ""), music_dir)
        if os.path.dirname(row_rel).replace(os.sep, "/") != rel_posix:
            continue
        matched_any = True
        aid = _extract_album_url_id(str(r["comment"] or ""))
        if aid:
            return aid
    return "" if matched_any else None
