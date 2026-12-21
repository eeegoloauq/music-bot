"""Shared SQLite state store for Release Radar, Wishlist, and Library Hygiene.

Uses Python's built-in ``sqlite3`` in WAL mode with short-lived per-operation
connections so it is safe across worker threads, async tasks, and test
monkeypatching of ``config.STATE_DB_PATH``.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
import sqlite3
from typing import Iterator

import config

SCHEMA_VERSION = 3

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS radar_artists (
    artist_key TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    deezer_artist_id TEXT,
    deezer_artist_name TEXT,
    verified INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0,
    resolved_at TEXT,
    last_checked_at TEXT
);

CREATE TABLE IF NOT EXISTS radar_releases (
    album_id TEXT PRIMARY KEY,
    deezer_artist_id TEXT NOT NULL,
    artist_name TEXT NOT NULL,
    title TEXT NOT NULL,
    record_type TEXT NOT NULL DEFAULT 'album',
    release_date TEXT NOT NULL DEFAULT '',
    cover_url TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0,
    dismissed INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_radar_releases_date
    ON radar_releases (release_date DESC, record_type);

CREATE TABLE IF NOT EXISTS wishlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    release_id TEXT NOT NULL,
    artist TEXT NOT NULL,
    title TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    added_at TEXT NOT NULL,
    next_retry_at TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    UNIQUE(kind, release_id, chat_id)
);

CREATE INDEX IF NOT EXISTS idx_wishlist_due
    ON wishlist (status, next_retry_at);

CREATE TABLE IF NOT EXISTS hygiene_ignores (
    issue_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    ignored_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rec_dismissed (
    artist_key TEXT PRIMARY KEY,
    artist_name TEXT NOT NULL,
    dismissed_at TEXT NOT NULL
);
"""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _utcnow()).isoformat()


def _db_path() -> str:
    return config.STATE_DB_PATH


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = _db_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        _ensure_schema(conn)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    row = conn.execute("PRAGMA user_version").fetchone()
    version = int(row[0]) if row else 0
    if version < SCHEMA_VERSION:
        conn.executescript(_SCHEMA_SQL)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def init_db() -> None:
    """Explicitly initialize the database file and schema."""
    with _connect():
        pass


# --- Release Radar: artist bindings ----------------------------------------

def normalize_artist_key(name: str) -> str:
    return " ".join((name or "").split()).casefold()


def get_radar_artist(name: str) -> dict | None:
    key = normalize_artist_key(name)
    if not key:
        return None
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM radar_artists WHERE artist_key = ?", (key,)
        ).fetchone()
    return dict(row) if row else None


def upsert_radar_artist(
    display_name: str,
    *,
    deezer_artist_id: str | None,
    deezer_artist_name: str | None = None,
    verified: bool = True,
) -> dict:
    key = normalize_artist_key(display_name)
    now = _iso()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO radar_artists
                (artist_key, display_name, deezer_artist_id, deezer_artist_name,
                 verified, muted, resolved_at)
            VALUES (?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(artist_key) DO UPDATE SET
                display_name = excluded.display_name,
                deezer_artist_id = COALESCE(excluded.deezer_artist_id, radar_artists.deezer_artist_id),
                deezer_artist_name = COALESCE(excluded.deezer_artist_name, radar_artists.deezer_artist_name),
                verified = CASE WHEN excluded.verified = 1 THEN 1 ELSE radar_artists.verified END,
                resolved_at = excluded.resolved_at
            """,
            (key, display_name.strip(), deezer_artist_id, deezer_artist_name, int(verified), now),
        )
        row = conn.execute(
            "SELECT * FROM radar_artists WHERE artist_key = ?", (key,)
        ).fetchone()
    return dict(row)


def list_radar_artists(*, include_muted: bool = True, verified_only: bool = False) -> list[dict]:
    clauses = []
    if not include_muted:
        clauses.append("muted = 0")
    if verified_only:
        clauses.append("verified = 1 AND deezer_artist_id IS NOT NULL")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM radar_artists {where} ORDER BY display_name COLLATE NOCASE"
        ).fetchall()
    return [dict(r) for r in rows]


def set_artist_muted(artist_key_or_name: str, muted: bool) -> bool:
    key = normalize_artist_key(artist_key_or_name)
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE radar_artists SET muted = ? WHERE artist_key = ?",
            (int(muted), key),
        )
    return cur.rowcount > 0


def toggle_artist_muted(artist_key_or_name: str) -> bool | None:
    """Toggle mute state for an artist. Returns the new muted boolean, or None if not found."""
    key = normalize_artist_key(artist_key_or_name)
    with _connect() as conn:
        row = conn.execute(
            "SELECT muted FROM radar_artists WHERE artist_key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        new_muted = 0 if row["muted"] else 1
        conn.execute(
            "UPDATE radar_artists SET muted = ? WHERE artist_key = ?",
            (new_muted, key),
        )
    return bool(new_muted)


def mark_artist_checked(artist_key: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE radar_artists SET last_checked_at = ? WHERE artist_key = ?",
            (_iso(), artist_key),
        )


# --- Release Radar: releases -----------------------------------------------

def upsert_radar_release(
    *,
    album_id: str,
    deezer_artist_id: str,
    artist_name: str,
    title: str,
    record_type: str,
    release_date: str,
    cover_url: str = "",
) -> bool:
    """Insert or update a release. Returns True if newly inserted."""
    now = _iso()
    rtype = (record_type or "album").strip().lower()
    with _connect() as conn:
        existing = conn.execute(
            "SELECT 1 FROM radar_releases WHERE album_id = ?", (str(album_id),)
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE radar_releases
                SET artist_name = ?, title = ?, record_type = ?,
                    release_date = ?, cover_url = ?
                WHERE album_id = ?
                """,
                (artist_name, title, rtype, release_date, cover_url, str(album_id)),
            )
            return False
        conn.execute(
            """
            INSERT INTO radar_releases
                (album_id, deezer_artist_id, artist_name, title, record_type,
                 release_date, cover_url, first_seen_at, delivered, dismissed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
            """,
            (str(album_id), str(deezer_artist_id), artist_name, title, rtype,
             release_date, cover_url, now),
        )
    return True


def list_radar_releases(
    *,
    since_date: str | None = None,
    include_muted: bool = False,
    undelivered_only: bool = False,
    include_dismissed: bool = False,
) -> list[dict]:
    """Return tracked releases ordered newest first (albums/EPs before singles)."""
    clauses = []
    params: list = []
    if since_date:
        clauses.append("r.release_date >= ?")
        params.append(since_date)
    if undelivered_only:
        clauses.append("r.delivered = 0")
    if not include_dismissed:
        clauses.append("r.dismissed = 0")
    if not include_muted:
        clauses.append(
            "NOT EXISTS ("
            "  SELECT 1 FROM radar_artists a "
            "  WHERE a.deezer_artist_id = r.deezer_artist_id AND a.muted = 1"
            ")"
        )
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT r.*
        FROM radar_releases r
        {where}
        ORDER BY
            CASE WHEN r.record_type IN ('album', 'ep') THEN 0 ELSE 1 END,
            r.release_date DESC,
            r.artist_name COLLATE NOCASE,
            r.title COLLATE NOCASE
    """
    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def mark_releases_delivered(album_ids: list[str]) -> None:
    if not album_ids:
        return
    with _connect() as conn:
        conn.executemany(
            "UPDATE radar_releases SET delivered = 1 WHERE album_id = ?",
            [(str(aid),) for aid in album_ids],
        )


def dismiss_radar_release(album_id: str) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE radar_releases SET dismissed = 1 WHERE album_id = ?",
            (str(album_id),),
        )
    return cur.rowcount > 0


# --- Wishlist ---------------------------------------------------------------

def add_wishlist_item(
    *,
    kind: str,
    release_id: str,
    artist: str,
    title: str,
    chat_id: int,
    retry_days: int | None = None,
) -> dict:
    """Add or re-activate a wishlist item scheduled for retry after ``retry_days``."""
    days = config.WISHLIST_RETRY_DAYS if retry_days is None else retry_days
    now = _utcnow()
    next_retry = now + timedelta(days=max(days, 0))
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO wishlist
                (kind, release_id, artist, title, chat_id, added_at,
                 next_retry_at, retry_count, last_error, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', 'pending')
            ON CONFLICT(kind, release_id, chat_id) DO UPDATE SET
                artist = excluded.artist,
                title = excluded.title,
                next_retry_at = excluded.next_retry_at,
                status = 'pending',
                last_error = ''
            """,
            (kind, str(release_id), artist, title, int(chat_id),
             _iso(now), _iso(next_retry)),
        )
        row = conn.execute(
            "SELECT * FROM wishlist WHERE kind = ? AND release_id = ? AND chat_id = ?",
            (kind, str(release_id), int(chat_id)),
        ).fetchone()
    return dict(row)


def get_wishlist_item(item_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM wishlist WHERE id = ?", (int(item_id),)).fetchone()
    return dict(row) if row else None


def list_wishlist(*, chat_id: int | None = None, status: str = "pending") -> list[dict]:
    clauses = ["status = ?"]
    params: list = [status]
    if chat_id is not None:
        clauses.append("chat_id = ?")
        params.append(int(chat_id))
    sql = f"SELECT * FROM wishlist WHERE {' AND '.join(clauses)} ORDER BY next_retry_at ASC, id ASC"
    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def list_due_wishlist(now: datetime | None = None) -> list[dict]:
    cutoff = _iso(now)
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM wishlist
            WHERE status = 'pending' AND next_retry_at <= ?
            ORDER BY next_retry_at ASC, id ASC
            """,
            (cutoff,),
        ).fetchall()
    return [dict(r) for r in rows]


def reschedule_wishlist_item(
    item_id: int,
    *,
    retry_days: int | None = None,
    last_error: str = "",
) -> dict | None:
    days = config.WISHLIST_RETRY_DAYS if retry_days is None else retry_days
    next_retry = _iso(_utcnow() + timedelta(days=max(days, 1)))
    with _connect() as conn:
        conn.execute(
            """
            UPDATE wishlist
            SET retry_count = retry_count + 1,
                next_retry_at = ?,
                last_error = ?
            WHERE id = ?
            """,
            (next_retry, last_error[:300], int(item_id)),
        )
        row = conn.execute("SELECT * FROM wishlist WHERE id = ?", (int(item_id),)).fetchone()
    return dict(row) if row else None


def set_wishlist_status(item_id: int, status: str, *, last_error: str = "") -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE wishlist SET status = ?, last_error = ? WHERE id = ?",
            (status, last_error[:300], int(item_id)),
        )
    return cur.rowcount > 0


def remove_wishlist_item(item_id: int) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM wishlist WHERE id = ?", (int(item_id),))
    return cur.rowcount > 0


# --- Library Hygiene: ignore whitelist -------------------------------------

def add_hygiene_ignore(issue_key: str, *, kind: str, label: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO hygiene_ignores (issue_key, kind, label, ignored_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(issue_key) DO UPDATE SET
                kind = excluded.kind,
                label = excluded.label,
                ignored_at = excluded.ignored_at
            """,
            (issue_key, kind, label, _iso()),
        )


def remove_hygiene_ignore(issue_key: str) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM hygiene_ignores WHERE issue_key = ?", (issue_key,))
    return cur.rowcount > 0


def list_hygiene_ignores() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM hygiene_ignores ORDER BY ignored_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def is_hygiene_ignored(issue_key: str) -> bool:
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM hygiene_ignores WHERE issue_key = ?", (issue_key,)
        ).fetchone()
    return row is not None


# --- External Recommendations: dismissed artists ----------------------------

def dismiss_rec_artist(artist_key: str, artist_name: str) -> None:
    key = (artist_key or "").strip().casefold()
    if not key:
        return
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO rec_dismissed (artist_key, artist_name, dismissed_at)
            VALUES (?, ?, ?)
            ON CONFLICT(artist_key) DO UPDATE SET
                artist_name = excluded.artist_name,
                dismissed_at = excluded.dismissed_at
            """,
            (key, (artist_name or "").strip(), _iso()),
        )


def list_dismissed_rec_artists() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM rec_dismissed ORDER BY dismissed_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def is_rec_artist_dismissed(artist_key: str) -> bool:
    key = (artist_key or "").strip().casefold()
    if not key:
        return False
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM rec_dismissed WHERE artist_key = ?", (key,)
        ).fetchone()
    return row is not None


def clear_dismissed_rec_artists() -> int:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM rec_dismissed")
    return cur.rowcount


def get_kv(key: str) -> str | None:
    with _connect() as conn:
        row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_kv(key: str, value: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO kv_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, _iso()),
        )
        conn.commit()
