"""Read-only Navidrome scrobble analytics (``navidrome.db``).

Queries Navidrome 0.65+ SQLite tables (``scrobbles``, ``media_file``,
``media_file_tags``, ``tag``) without ever modifying the database.
Degrades cleanly when ``NAVIDROME_DB_PATH`` is unset or unreadable.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import logging
import os
import sqlite3
from typing import Iterator
from urllib.parse import quote

import config

logger = logging.getLogger(__name__)

LOSSLESS_SUFFIXES = frozenset({"flac", "alac", "wav", "aiff", "dsf", "wv"})

_MONTH_NAMES = (
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


def is_configured() -> bool:
    """True when ``NAVIDROME_DB_PATH`` is set and points to an existing file."""
    path = config.NAVIDROME_DB_PATH
    return bool(path and os.path.isfile(path))


@contextmanager
def _connect_readonly(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Open ``navidrome.db`` read-only, falling back to ``immutable=1`` if WAL fails."""
    path = db_path or config.NAVIDROME_DB_PATH
    if not path or not os.path.isfile(path):
        raise FileNotFoundError(f"Navidrome database not found: {path!r}")

    quoted = quote(path, safe="/:")
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        # Probe read to surface WAL -shm permission errors on :ro mounts.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        if conn is not None:
            conn.close()
            conn = None
        conn = sqlite3.connect(
            f"file:{quoted}?mode=ro&immutable=1", uri=True, timeout=5.0
        )
        conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        if conn is not None:
            conn.close()


@dataclass
class ArtistStat:
    name: str
    plays: int
    duration_secs: float
    top_album_id: str = ""
    top_album_path: str = ""

    @property
    def minutes(self) -> int:
        return int(round(self.duration_secs / 60.0))


@dataclass
class AlbumStat:
    album_id: str
    title: str
    artist: str
    plays: int
    duration_secs: float
    sample_path: str = ""

    @property
    def minutes(self) -> int:
        return int(round(self.duration_secs / 60.0))


@dataclass
class TrackStat:
    song_id: str
    title: str
    artist: str
    album: str
    album_id: str
    plays: int
    duration_secs: float
    sample_path: str = ""

    @property
    def minutes(self) -> int:
        return int(round(self.duration_secs / 60.0))


@dataclass
class GenreStat:
    name: str
    plays: int
    top_album_id: str = ""
    sample_path: str = ""


@dataclass
class MonthTopArtist:
    month: int  # 1..12
    month_label: str
    artist: str
    plays: int
    top_album_id: str = ""
    sample_path: str = ""


@dataclass
class ListeningReport:
    period_key: str         # "week", "month", "year:2026", "all"
    period_label: str       # "Week · Last 7d", "Month · Last 30d", "Rewind '26", "All Time"
    short_year: str         # "2026" or "ALL"
    total_plays: int = 0
    total_duration_secs: float = 0.0
    unique_artists: int = 0
    unique_albums: int = 0
    unique_tracks: int = 0
    streamed_bytes: int = 0
    lossless_plays: int = 0
    longest_streak_days: int = 0
    top_artists: list[ArtistStat] = field(default_factory=list)
    top_albums: list[AlbumStat] = field(default_factory=list)
    top_tracks: list[TrackStat] = field(default_factory=list)
    top_genres: list[GenreStat] = field(default_factory=list)
    monthly_top_artists: list[MonthTopArtist] = field(default_factory=list)
    playlist_song_ids: list[str] = field(default_factory=list)

    @property
    def total_minutes(self) -> int:
        return int(round(self.total_duration_secs / 60.0))

    @property
    def total_hours(self) -> int:
        return int(round(self.total_duration_secs / 3600.0))

    @property
    def total_days(self) -> float:
        return round(self.total_duration_secs / 86400.0, 1)

    @property
    def streamed_gb(self) -> float:
        return self.streamed_bytes / (1024 ** 3)

    @property
    def lossless_pct(self) -> int:
        if self.total_plays <= 0:
            return 0
        return int(round((self.lossless_plays / self.total_plays) * 100))


def _resolve_window(period_key: str, now: datetime | None = None) -> tuple[int | None, int | None, str, str]:
    """Return ``(start_ts, end_ts, period_label, short_year)`` for a period key."""
    local_now = (now or datetime.now().astimezone())
    if local_now.tzinfo is None:
        local_now = local_now.astimezone()

    if period_key == "week":
        start = local_now - timedelta(days=7)
        label = f"Week · {start.strftime('%b %d')} - {local_now.strftime('%b %d')}"
        return int(start.timestamp()), int(local_now.timestamp()) + 1, label, str(local_now.year)

    if period_key == "month":
        start = local_now - timedelta(days=30)
        label = f"Month · {start.strftime('%b %d')} - {local_now.strftime('%b %d')}"
        return int(start.timestamp()), int(local_now.timestamp()) + 1, label, str(local_now.year)

    if period_key.startswith("year:"):
        year = int(period_key.split(":", 1)[1])
        tz = local_now.tzinfo
        start = datetime(year, 1, 1, 0, 0, 0, tzinfo=tz)
        end = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=tz)
        return int(start.timestamp()), int(end.timestamp()), f"Rewind '{year % 100:02d}", str(year)

    return None, None, "All Time", "ALL"


def _compute_longest_streak(timestamps: list[int]) -> int:
    """Longest consecutive local-calendar day run in ``timestamps``."""
    if not timestamps:
        return 0
    days: set[date] = set()
    for ts in timestamps:
        try:
            days.add(datetime.fromtimestamp(int(ts)).astimezone().date())
        except (OSError, ValueError, OverflowError):
            continue
    if not days:
        return 0
    ordered = sorted(days)
    best = 1
    current = 1
    for i in range(1, len(ordered)):
        if (ordered[i] - ordered[i - 1]).days == 1:
            current += 1
            if current > best:
                best = current
        else:
            current = 1
    return best


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


def available_years(db_path: str | None = None) -> list[int]:
    """Return sorted descending years that have at least one scrobble."""
    with _connect_readonly(db_path) as conn:
        if not _has_table(conn, "scrobbles"):
            return []
        rows = conn.execute("SELECT submission_time FROM scrobbles").fetchall()
    years: set[int] = set()
    for row in rows:
        ts = row["submission_time"]
        if ts is None:
            continue
        try:
            years.add(datetime.fromtimestamp(int(ts)).astimezone().year)
        except (OSError, ValueError, OverflowError):
            continue
    return sorted(years, reverse=True)


def build_report(
    period_key: str = "year",
    *,
    db_path: str | None = None,
    now: datetime | None = None,
    playlist_limit: int = 75,
) -> ListeningReport:
    """Build a complete listening report for ``period_key``.

    ``period_key`` may be ``"week"``, ``"month"``, ``"year:YYYY"``,
    ``"year"`` (defaults to current year), or ``"all"``.
    """
    local_now = now or datetime.now().astimezone()
    if period_key == "year":
        period_key = f"year:{local_now.year}"

    start_ts, end_ts, period_label, short_year = _resolve_window(period_key, now=local_now)
    report = ListeningReport(
        period_key=period_key,
        period_label=period_label,
        short_year=short_year,
    )

    where_clauses = []
    params: list = []
    if start_ts is not None:
        where_clauses.append("s.submission_time >= ?")
        params.append(start_ts)
    if end_ts is not None:
        where_clauses.append("s.submission_time < ?")
        params.append(end_ts)
    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    artist_expr = "COALESCE(NULLIF(TRIM(m.album_artist), ''), NULLIF(TRIM(m.artist), ''), 'Unknown Artist')"

    with _connect_readonly(db_path) as conn:
        if not _has_table(conn, "scrobbles") or not _has_table(conn, "media_file"):
            return report

        # 1. Core aggregates
        summary = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_plays,
                COALESCE(SUM(m.duration), 0) AS total_duration,
                COUNT(DISTINCT {artist_expr}) AS unique_artists,
                COUNT(DISTINCT m.album_id) AS unique_albums,
                COUNT(DISTINCT s.media_file_id) AS unique_tracks,
                COALESCE(SUM(m.size), 0) AS streamed_bytes,
                SUM(CASE WHEN lower(COALESCE(m.suffix, '')) IN ('flac','alac','wav','aiff','dsf','wv')
                         THEN 1 ELSE 0 END) AS lossless_plays
            FROM scrobbles s
            JOIN media_file m ON m.id = s.media_file_id
            {where_sql}
            """,
            params,
        ).fetchone()

        if not summary or not summary["total_plays"]:
            return report

        report.total_plays = int(summary["total_plays"])
        report.total_duration_secs = float(summary["total_duration"] or 0.0)
        report.unique_artists = int(summary["unique_artists"] or 0)
        report.unique_albums = int(summary["unique_albums"] or 0)
        report.unique_tracks = int(summary["unique_tracks"] or 0)
        report.streamed_bytes = int(summary["streamed_bytes"] or 0)
        report.lossless_plays = int(summary["lossless_plays"] or 0)

        # 2. Streak + monthly top artists (computed in local TZ from raw rows)
        ts_rows = conn.execute(
            f"""
            SELECT s.submission_time,
                   {artist_expr} AS artist_name,
                   m.album_id,
                   m.path,
                   COALESCE(m.duration, 0) AS duration
            FROM scrobbles s
            JOIN media_file m ON m.id = s.media_file_id
            {where_sql}
            """,
            params,
        ).fetchall()

        timestamps: list[int] = []
        month_artist_counts: dict[int, dict[str, list]] = {}
        for r in ts_rows:
            ts = r["submission_time"]
            if ts is None:
                continue
            timestamps.append(int(ts))
            try:
                dt = datetime.fromtimestamp(int(ts)).astimezone()
            except (OSError, ValueError, OverflowError):
                continue
            m_bucket = month_artist_counts.setdefault(dt.month, {})
            aname = str(r["artist_name"])
            entry = m_bucket.get(aname)
            if entry is None:
                m_bucket[aname] = [1, float(r["duration"] or 0.0), str(r["album_id"] or ""), str(r["path"] or "")]
            else:
                entry[0] += 1
                entry[1] += float(r["duration"] or 0.0)

        report.longest_streak_days = _compute_longest_streak(timestamps)

        for month_num in sorted(month_artist_counts):
            best_artist, stats = max(
                month_artist_counts[month_num].items(),
                key=lambda kv: (kv[1][0], kv[1][1]),
            )
            report.monthly_top_artists.append(
                MonthTopArtist(
                    month=month_num,
                    month_label=_MONTH_NAMES[month_num],
                    artist=best_artist,
                    plays=stats[0],
                    top_album_id=stats[2],
                    sample_path=stats[3],
                )
            )

        # 3. Top artists
        artist_rows = conn.execute(
            f"""
            SELECT
                {artist_expr} AS artist_name,
                COUNT(*) AS plays,
                COALESCE(SUM(m.duration), 0) AS duration
            FROM scrobbles s
            JOIN media_file m ON m.id = s.media_file_id
            {where_sql}
            GROUP BY artist_name
            ORDER BY plays DESC, duration DESC
            LIMIT 10
            """,
            params,
        ).fetchall()

        for r in artist_rows:
            aname = str(r["artist_name"])
            top_alb = conn.execute(
                f"""
                SELECT m.album_id, m.path, COUNT(*) AS c
                FROM scrobbles s
                JOIN media_file m ON m.id = s.media_file_id
                {where_sql} {"AND" if where_sql else "WHERE"} {artist_expr} = ?
                GROUP BY m.album_id
                ORDER BY c DESC
                LIMIT 1
                """,
                [*params, aname],
            ).fetchone()
            report.top_artists.append(
                ArtistStat(
                    name=aname,
                    plays=int(r["plays"]),
                    duration_secs=float(r["duration"] or 0.0),
                    top_album_id=str(top_alb["album_id"] or "") if top_alb else "",
                    top_album_path=str(top_alb["path"] or "") if top_alb else "",
                )
            )

        # 4. Top albums
        album_rows = conn.execute(
            f"""
            SELECT
                m.album_id,
                COALESCE(NULLIF(TRIM(m.album), ''), 'Unknown Album') AS album_title,
                {artist_expr} AS artist_name,
                COUNT(*) AS plays,
                COALESCE(SUM(m.duration), 0) AS duration,
                MIN(m.path) AS sample_path
            FROM scrobbles s
            JOIN media_file m ON m.id = s.media_file_id
            {where_sql}
            GROUP BY m.album_id
            ORDER BY plays DESC, duration DESC
            LIMIT 10
            """,
            params,
        ).fetchall()

        for r in album_rows:
            report.top_albums.append(
                AlbumStat(
                    album_id=str(r["album_id"] or ""),
                    title=str(r["album_title"]),
                    artist=str(r["artist_name"]),
                    plays=int(r["plays"]),
                    duration_secs=float(r["duration"] or 0.0),
                    sample_path=str(r["sample_path"] or ""),
                )
            )

        # 5. Top tracks (fetch up to max(10, playlist_limit) in one query)
        track_limit = max(10, int(playlist_limit))
        track_rows = conn.execute(
            f"""
            SELECT
                s.media_file_id AS song_id,
                COALESCE(NULLIF(TRIM(m.title), ''), 'Unknown Track') AS title,
                COALESCE(NULLIF(TRIM(m.artist), ''), {artist_expr}) AS artist_name,
                COALESCE(NULLIF(TRIM(m.album), ''), '') AS album_title,
                COALESCE(m.album_id, '') AS album_id,
                COUNT(*) AS plays,
                COALESCE(SUM(m.duration), 0) AS duration,
                MIN(m.path) AS sample_path
            FROM scrobbles s
            JOIN media_file m ON m.id = s.media_file_id
            {where_sql}
            GROUP BY s.media_file_id
            ORDER BY plays DESC, duration DESC
            LIMIT ?
            """,
            [*params, track_limit],
        ).fetchall()

        for idx, r in enumerate(track_rows):
            sid = str(r["song_id"] or "")
            if sid and len(report.playlist_song_ids) < playlist_limit:
                report.playlist_song_ids.append(sid)
            if idx < 10:
                report.top_tracks.append(
                    TrackStat(
                        song_id=sid,
                        title=str(r["title"]),
                        artist=str(r["artist_name"]),
                        album=str(r["album_title"]),
                        album_id=str(r["album_id"]),
                        plays=int(r["plays"]),
                        duration_secs=float(r["duration"] or 0.0),
                        sample_path=str(r["sample_path"] or ""),
                    )
                )

        # 6. Top genres via media_file_tags + tag (Navidrome 0.65+)
        if _has_table(conn, "media_file_tags") and _has_table(conn, "tag"):
            tag_cols = _table_columns(conn, "tag")
            val_col = "tag_value" if "tag_value" in tag_cols else "value"
            genre_rows = conn.execute(
                f"""
                SELECT
                    TRIM(t.{val_col}) AS genre_name,
                    COUNT(*) AS plays
                FROM scrobbles s
                JOIN media_file_tags mft ON mft.media_file_id = s.media_file_id
                JOIN tag t ON t.id = mft.tag_id
                {where_sql} {"AND" if where_sql else "WHERE"} t.tag_name = 'genre'
                  AND TRIM(COALESCE(t.{val_col}, '')) != ''
                GROUP BY lower(TRIM(t.{val_col}))
                ORDER BY plays DESC
                LIMIT 10
                """,
                params,
            ).fetchall()

            for r in genre_rows:
                gname = str(r["genre_name"])
                rep_alb = conn.execute(
                    f"""
                    SELECT m.album_id, m.path, COUNT(*) AS c
                    FROM scrobbles s
                    JOIN media_file m ON m.id = s.media_file_id
                    JOIN media_file_tags mft ON mft.media_file_id = s.media_file_id
                    JOIN tag t ON t.id = mft.tag_id
                    {where_sql} {"AND" if where_sql else "WHERE"} t.tag_name = 'genre'
                      AND lower(TRIM(t.{val_col})) = lower(?)
                    GROUP BY m.album_id
                    ORDER BY c DESC
                    LIMIT 1
                    """,
                    [*params, gname],
                ).fetchone()
                report.top_genres.append(
                    GenreStat(
                        name=gname,
                        plays=int(r["plays"]),
                        top_album_id=str(rep_alb["album_id"] or "") if rep_alb else "",
                        sample_path=str(rep_alb["path"] or "") if rep_alb else "",
                    )
                )

    return report


def get_recent_top_artists(
    *,
    days: int = 90,
    limit: int = 12,
    db_path: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Return top scrobbled artist names over the last ``days`` days."""
    if not db_path and not is_configured():
        return []
    local_now = now or datetime.now().astimezone()
    cutoff_ts = int((local_now - timedelta(days=max(days, 1))).timestamp())
    artist_expr = "COALESCE(NULLIF(TRIM(m.album_artist), ''), NULLIF(TRIM(m.artist), ''))"
    try:
        with _connect_readonly(db_path) as conn:
            if not _has_table(conn, "scrobbles") or not _has_table(conn, "media_file"):
                return []
            rows = conn.execute(
                f"""
                SELECT {artist_expr} AS artist_name, COUNT(*) AS plays
                FROM scrobbles s
                JOIN media_file m ON m.id = s.media_file_id
                WHERE s.submission_time >= ?
                  AND {artist_expr} IS NOT NULL
                GROUP BY artist_name
                ORDER BY plays DESC
                LIMIT ?
                """,
                (cutoff_ts, int(limit)),
            ).fetchall()
            if not rows:
                # Fall back to all-time scrobbles if recent window is empty
                rows = conn.execute(
                    f"""
                    SELECT {artist_expr} AS artist_name, COUNT(*) AS plays
                    FROM scrobbles s
                    JOIN media_file m ON m.id = s.media_file_id
                    WHERE {artist_expr} IS NOT NULL
                    GROUP BY artist_name
                    ORDER BY plays DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
        return [str(r["artist_name"]) for r in rows if r["artist_name"]]
    except Exception as exc:
        logger.warning("Failed to query recent top artists from navidrome.db: %s", exc)
        return []


def search_media_files(
    *,
    artist: str = "",
    genre: str = "",
    query: str = "",
    limit: int = 40,
    db_path: str | None = None,
) -> list[dict]:
    """Read-only search of Navidrome's ``media_file`` table (used by LLM assistant)."""
    if not db_path and not is_configured():
        return []
    clauses: list[str] = []
    params: list = []
    joins = ""
    if genre:
        joins = (
            "JOIN media_file_tags mft ON mft.media_file_id = m.id "
            "JOIN tag t ON t.id = mft.tag_id "
        )
        clauses.append("t.tag_name = 'genre' AND lower(t.tag_value) LIKE ?")
        params.append(f"%{genre.strip().lower()}%")
    if artist:
        clauses.append("(lower(m.artist) LIKE ? OR lower(m.album_artist) LIKE ?)")
        pat = f"%{artist.strip().lower()}%"
        params.extend([pat, pat])
    if query:
        clauses.append(
            "(lower(m.title) LIKE ? OR lower(m.album) LIKE ? OR lower(m.artist) LIKE ?)"
        )
        pat = f"%{query.strip().lower()}%"
        params.extend([pat, pat, pat])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    try:
        with _connect_readonly(db_path) as conn:
            if not _has_table(conn, "media_file"):
                return []
            if genre and not (_has_table(conn, "media_file_tags") and _has_table(conn, "tag")):
                return []
            rows = conn.execute(
                f"""
                SELECT DISTINCT
                    m.id, m.title, m.artist, m.album_artist, m.album,
                    m.year, m.duration, m.suffix
                FROM media_file m
                {joins}
                {where_sql}
                ORDER BY m.artist COLLATE NOCASE, m.album COLLATE NOCASE, m.title COLLATE NOCASE
                LIMIT ?
                """,
                [*params, int(limit)],
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        logger.warning("media_file search failed: %s", exc)
        return []


def latest_scrobble_id(db_path: str | None = None) -> int:
    """Return ``MAX(id)`` from ``scrobbles`` (or 0) for fast cache validation."""
    with _connect_readonly(db_path) as conn:
        if not _has_table(conn, "scrobbles"):
            return 0
        row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM scrobbles").fetchone()
        return int(row[0]) if row else 0


def report_to_dict(report: ListeningReport) -> dict:
    """Serialize a ``ListeningReport`` into the versioned Rewind JSON contract."""
    return {
        "version": 1,
        "period": report.period_key,
        "period_label": report.period_label,
        "short_year": report.short_year,
        "summary": {
            "total_plays": report.total_plays,
            "total_minutes": report.total_minutes,
            "total_hours": report.total_hours,
            "total_days": report.total_days,
            "unique_artists": report.unique_artists,
            "unique_albums": report.unique_albums,
            "unique_tracks": report.unique_tracks,
            "streamed_gb": round(report.streamed_gb, 2),
            "lossless_pct": report.lossless_pct,
            "longest_streak_days": report.longest_streak_days,
        },
        "top_artists": [
            {"name": a.name, "plays": a.plays, "minutes": a.minutes, "hours": round(a.minutes / 60.0, 1)}
            for a in report.top_artists
        ],
        "top_albums": [
            {"album_id": al.album_id, "title": al.title, "artist": al.artist, "plays": al.plays, "minutes": al.minutes}
            for al in report.top_albums
        ],
        "top_tracks": [
            {"song_id": t.song_id, "title": t.title, "artist": t.artist, "album": t.album, "plays": t.plays}
            for t in report.top_tracks
        ],
        "top_genres": [
            {"name": g.name, "plays": g.plays}
            for g in report.top_genres
        ],
        "monthly_top_artists": [
            {"month": m.month, "month_label": m.month_label, "artist": m.artist, "plays": m.plays}
            for m in report.monthly_top_artists
        ],
    }
