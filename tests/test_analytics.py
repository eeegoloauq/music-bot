"""Tests for read-only Navidrome scrobble analytics (analytics.py)."""

from datetime import datetime, timedelta, timezone
import sqlite3

import analytics
import config


def _create_navidrome_db(path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY,
            path TEXT,
            title TEXT,
            album TEXT,
            artist TEXT,
            album_artist TEXT,
            album_id TEXT,
            duration REAL,
            size INTEGER,
            suffix TEXT,
            year INTEGER,
            original_year INTEGER,
            created_at TEXT
        );
        CREATE TABLE scrobbles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_file_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            submission_time INTEGER NOT NULL
        );
        CREATE TABLE tag (
            id TEXT PRIMARY KEY,
            tag_name TEXT NOT NULL,
            tag_value TEXT NOT NULL
        );
        CREATE TABLE media_file_tags (
            media_file_id TEXT NOT NULL,
            tag_id TEXT NOT NULL
        );
    """)
    return conn


def _seed_sample_db(db_path):
    conn = _create_navidrome_db(db_path)
    tracks = [
        ("s1", "Kino/Blood Type/01.flac", "Группа крови", "Группа крови", "Кино", "Кино", "alb1", 285.0, 30 * 1024**2, "flac", 1988),
        ("s2", "Kino/Blood Type/02.flac", "Закрой за мной дверь", "Группа крови", "Кино", "Кино", "alb1", 255.0, 28 * 1024**2, "flac", 1988),
        ("s3", "Boards/Music/01.alac", "Roygbiv", "Music Has the Right to Children", "Boards of Canada", "Boards of Canada", "alb2", 151.0, 18 * 1024**2, "alac", 1998),
        ("s4", "Burial/Untrue/01.mp3", "Archangel", "Untrue", "Burial", "Burial", "alb3", 238.0, 8 * 1024**2, "mp3", 2007),
    ]
    conn.executemany(
        "INSERT INTO media_file (id, path, title, album, artist, album_artist, album_id, duration, size, suffix, year) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        tracks,
    )
    conn.executemany(
        "INSERT INTO tag (id, tag_name, tag_value) VALUES (?, ?, ?)",
        [
            ("t1", "genre", "Post-Punk"),
            ("t2", "genre", "IDM"),
            ("t3", "genre", "Dubstep"),
            ("t4", "mood", "melancholic"),  # non-genre tag must be ignored
        ],
    )
    conn.executemany(
        "INSERT INTO media_file_tags (media_file_id, tag_id) VALUES (?, ?)",
        [
            ("s1", "t1"), ("s2", "t1"), ("s1", "t4"),
            ("s3", "t2"), ("s4", "t3"),
        ],
    )

    tz = datetime.now().astimezone().tzinfo
    # 4 consecutive days in Feb 2026 + 1 play in Jan 2026 + 1 play in Dec 2025
    feb_days = [
        datetime(2026, 2, 10, 12, 0, tzinfo=tz),
        datetime(2026, 2, 11, 14, 0, tzinfo=tz),
        datetime(2026, 2, 12, 18, 0, tzinfo=tz),
        datetime(2026, 2, 13, 20, 0, tzinfo=tz),
    ]
    scrobbles = [
        ("s1", "u1", int(feb_days[0].timestamp())),
        ("s1", "u1", int(feb_days[0].timestamp()) + 300),
        ("s2", "u1", int(feb_days[1].timestamp())),
        ("s3", "u1", int(feb_days[2].timestamp())),
        ("s4", "u1", int(feb_days[3].timestamp())),
        ("s3", "u1", int(datetime(2026, 1, 5, 10, 0, tzinfo=tz).timestamp())),
        ("s4", "u1", int(datetime(2025, 12, 20, 10, 0, tzinfo=tz).timestamp())),
    ]
    conn.executemany(
        "INSERT INTO scrobbles (media_file_id, user_id, submission_time) VALUES (?, ?, ?)",
        scrobbles,
    )
    conn.commit()
    conn.close()


def test_build_year_report_aggregates_genres_lossless_and_streak(tmp_path, monkeypatch):
    db = tmp_path / "navidrome.db"
    _seed_sample_db(db)
    monkeypatch.setattr(config, "NAVIDROME_DB_PATH", str(db))

    assert analytics.is_configured() is True
    assert analytics.available_years() == [2026, 2025]

    report = analytics.build_report("year:2026")
    assert report.period_label == "Rewind '26"
    assert report.short_year == "2026"
    assert report.total_plays == 6
    assert report.unique_artists == 3
    assert report.unique_albums == 3
    assert report.unique_tracks == 4
    # 5 of 6 plays in 2026 are flac/alac -> 83%
    assert report.lossless_pct == 83
    assert report.streamed_bytes > 0
    assert report.longest_streak_days == 4

    assert report.top_artists[0].name == "Кино"
    assert report.top_artists[0].plays == 3
    assert report.top_albums[0].title == "Группа крови"
    assert report.top_tracks[0].song_id == "s1"
    assert report.playlist_song_ids[0] == "s1"

    # Genres come strictly from media_file_tags + tag where tag_name='genre'
    genre_names = [g.name for g in report.top_genres]
    assert genre_names == ["Post-Punk", "IDM", "Dubstep"]
    assert "melancholic" not in genre_names

    # Monthly top artists: Jan = Boards of Canada, Feb = Кино
    monthly = {m.month_label: m.artist for m in report.monthly_top_artists}
    assert monthly["Jan"] == "Boards of Canada"
    assert monthly["Feb"] == "Кино"


def test_week_month_and_recent_artists(tmp_path, monkeypatch):
    db = tmp_path / "navidrome.db"
    _seed_sample_db(db)
    monkeypatch.setattr(config, "NAVIDROME_DB_PATH", str(db))

    now = datetime(2026, 2, 14, 12, 0, tzinfo=datetime.now().astimezone().tzinfo)
    week = analytics.build_report("week", now=now)
    assert week.total_plays == 5
    assert week.period_label.startswith("Week ·")

    recent = analytics.get_recent_top_artists(days=10, limit=5, now=now)
    assert recent[0] == "Кино"
    assert set(recent) == {"Кино", "Boards of Canada", "Burial"}

    found = analytics.search_media_files(genre="post-punk")
    assert len(found) == 2
    assert all(r["artist"] == "Кино" for r in found)


def test_unconfigured_db_returns_false(monkeypatch):
    monkeypatch.setattr(config, "NAVIDROME_DB_PATH", "")
    assert analytics.is_configured() is False
    assert analytics.get_recent_top_artists() == []
    assert analytics.search_media_files(query="anything") == []
