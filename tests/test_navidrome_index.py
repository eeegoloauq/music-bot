"""Tests for read-only navidrome.db index and callers (src/navidrome_index.py)."""

import json
import os
import sqlite3
from unittest.mock import AsyncMock

import pytest

import catalog_backup
import config
from flows import backup as backup_flow
import hygiene
import inline
import navidrome
import navidrome_index
import radar
import retagger
import store


def _seed_db(db_path, music_dir) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY,
            path TEXT,
            title TEXT,
            album TEXT,
            artist TEXT,
            album_artist TEXT,
            album_id TEXT,
            track_number INTEGER,
            release_date TEXT,
            date TEXT,
            year INTEGER,
            comment TEXT,
            tags TEXT,
            duration REAL,
            size INTEGER,
            suffix TEXT,
            has_cover_art INTEGER,
            missing INTEGER DEFAULT 0
        );
        CREATE TABLE playlist (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            comment TEXT
        );
        CREATE TABLE playlist_tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            playlist_id TEXT NOT NULL,
            media_file_id TEXT NOT NULL
        );
    """)
    rows = [
        (
            "s1",
            "Daft Punk/Discovery/01 One More Time.flac",
            "One More Time",
            "Discovery",
            "Daft Punk",
            "Daft Punk",
            "alb1",
            1,
            "2001-03-12",
            "2001",
            2001,
            "https://www.deezer.com/album/302127 · music-bot",
            json.dumps({"isrc": [{"id": "4EW6ZORoE5C1tvxhpF8qyP", "value": "gbduw0000053"}]}),
            320.4,
            30_000_000,
            "flac",
            1,
            0,
        ),
        (
            "s2",
            "Daft Punk/Discovery/02 Aerodynamic.flac",
            "Aerodynamic",
            "Discovery",
            "Daft Punk",
            "Daft Punk",
            "alb1",
            2,
            "2001-03-12",
            "2001",
            2001,
            "https://www.deezer.com/album/302127 · music-bot",
            json.dumps({"isrc": [{"id": "5DCF1EQONAVELS4INHN9FU", "value": "GBDUW0000054"}]}),
            207.2,
            22_000_000,
            "flac",
            1,
            0,
        ),
        (
            "s3",
            "daft punk/Alive/01 Robot.flac",
            "Robot",
            "Alive",
            "daft punk",
            "daft punk",
            "alb2",
            1,
            "",
            "",
            2007,
            "",
            "{}",
            250.0,
            25_000_000,
            "flac",
            0,
            0,
        ),
        (
            "s4",
            "Solo/Collab EP/01 Track.flac",
            "Track",
            "Collab EP",
            "Solo",
            "Solo feat. Guest",
            "alb3",
            1,
            "",
            "2020",
            2020,
            "",
            "{}",
            180.0,
            18_000_000,
            "flac",
            1,
            0,
        ),
        # Deleted / missing track — MUST be ignored by every query.
        (
            "s_gone",
            "Ghost/Deleted/01 Gone.flac",
            "Gone",
            "Deleted",
            "Ghost",
            "Ghost",
            "alb_gone",
            1,
            "2022-01-01",
            "2022",
            2022,
            "https://www.deezer.com/album/999999",
            json.dumps({"isrc": ["XXGONE000001"]}),
            120.0,
            10_000_000,
            "flac",
            0,
            1,
        ),
    ]
    conn.executemany(
        "INSERT INTO media_file VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.execute("INSERT INTO playlist VALUES ('pl1', 'Night Drive', 'synth')")
    conn.executemany(
        "INSERT INTO playlist_tracks (playlist_id, media_file_id) VALUES (?, ?)",
        [("pl1", "s2"), ("pl1", "s1"), ("pl1", "s_gone")],
    )
    conn.commit()
    conn.close()

    # Create matching album dirs for hygiene's directory-only orphan check.
    for rel in (
        "Daft Punk/Discovery",
        "daft punk/Alive",
        "Solo/Collab EP",
    ):
        (music_dir / rel).mkdir(parents=True, exist_ok=True)
        (music_dir / rel / "placeholder.flac").write_bytes(b"")
    (music_dir / "Empty Orphan").mkdir(parents=True, exist_ok=True)


def _setup(monkeypatch, tmp_path):
    music_dir = tmp_path / "music"
    music_dir.mkdir()
    db_path = tmp_path / "navidrome.db"
    _seed_db(db_path, music_dir)
    monkeypatch.setattr(config, "MUSIC_DIR", str(music_dir))
    monkeypatch.setattr(config, "NAVIDROME_DB_PATH", str(db_path))
    monkeypatch.setattr(inline, "MUSIC_DIR", str(music_dir))
    monkeypatch.setattr(config, "STATE_DB_PATH", str(tmp_path / "musicbot.db"))
    store.init_db()
    return music_dir, db_path


def test_missing_rows_excluded_and_music_dir_mismatch_falls_back(monkeypatch, tmp_path):
    music_dir, _ = _setup(monkeypatch, tmp_path)

    rows = navidrome_index.list_media_files()
    assert rows is not None
    assert {r["id"] for r in rows} == {"s1", "s2", "s3", "s4"}

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    assert navidrome_index.use_for_music_dir(str(other_dir)) is False
    assert navidrome_index.list_media_files(music_dir=str(other_dir)) is None

    # Path traversal normalized away.
    assert navidrome_index._normalize_rel_path("../secret.flac", str(music_dir)) == ""
    assert navidrome_index._normalize_rel_path("/Daft Punk/Discovery/01.flac", str(music_dir)) == os.path.join(
        "Daft Punk", "Discovery", "01.flac"
    )


def test_extract_isrc_handles_navidrome_object_and_legacy_shapes():
    assert navidrome_index._extract_isrc({
        "isrc": [{"id": "4EW6ZORoE5C1tvxhpF8qyP", "value": "delj81932941"}],
    }) == "DELJ81932941"
    assert navidrome_index._extract_isrc({
        "isrc": {"id": "abc", "value": "qt3f42665716"},
    }) == "QT3F42665716"
    assert navidrome_index._extract_isrc({"isrc": ["us1234567890"]}) == "US1234567890"
    assert navidrome_index._extract_isrc({"isrc": "us1234567890"}) == "US1234567890"
    assert navidrome_index._extract_isrc({"isrc": [{"id": "empty", "value": ""}]}) == ""


async def test_catalog_backup_and_playlists_use_navidrome_db(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "NAVI_LOGIN", "u")
    monkeypatch.setattr(config, "NAVI_PASS", "p")
    monkeypatch.setattr(retagger, "_read_file_summary", lambda _p: (_ for _ in ()).throw(AssertionError("disk read")))
    monkeypatch.setattr(navidrome, "get_playlists", AsyncMock(side_effect=AssertionError("http playlists")))
    monkeypatch.setattr(navidrome, "get_playlist", AsyncMock(side_effect=AssertionError("http playlist")))
    monkeypatch.setattr(navidrome, "get_starred", AsyncMock(return_value={"artists": [], "albums": [], "songs": []}))

    backup = await catalog_backup.build_backup()
    assert backup["stats"]["albums"] == 3
    assert backup["stats"]["tracks"] == 4
    assert backup["stats"]["playlists"] == 1

    discovery = next(a for a in backup["albums"] if a["album"] == "Discovery")
    assert discovery["deezer_album_id"] == "302127"
    assert discovery["year"] == "2001"
    assert [t["isrc"] for t in discovery["tracks"]] == ["GBDUW0000053", "GBDUW0000054"]

    # Playlist preserves track order and excludes missing=1 rows.
    pl = backup["playlists"][0]
    assert pl["name"] == "Night Drive"
    assert [t["title"] for t in pl["tracks"]] == ["Aerodynamic", "One More Time"]

    # diff_against_library also skips disk Mutagen scan.
    items = [
        catalog_backup.ImportItem(kind="track", artist="Daft Punk", title="Wrong Title", isrc="GBDUW0000053"),
        catalog_backup.ImportItem(kind="track", artist="Ghost", title="Gone", isrc="XXGONE000001"),
    ]
    diff = catalog_backup.diff_against_library(items)
    assert [i.title for i in diff.present] == ["Wrong Title"]
    assert [i.title for i in diff.missing] == ["Gone"]


async def test_resolve_song_ids_uses_navidrome_db(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(navidrome, "search", AsyncMock(side_effect=AssertionError("http search")))

    items = [
        catalog_backup.ImportItem(kind="track", artist="Other", title="Other", isrc="GBDUW0000054"),
        catalog_backup.ImportItem(kind="track", artist="Daft Punk", title="One More Time"),
        catalog_backup.ImportItem(kind="track", artist="Daft Punk", title="One More Time"),  # dedup
        catalog_backup.ImportItem(kind="track", artist="Ghost", title="Gone", isrc="XXGONE000001"),
    ]
    song_ids, unmatched = await backup_flow._resolve_song_ids_in_navidrome(items)
    assert song_ids == ["s2", "s1"]
    assert unmatched == 1


def test_hygiene_and_radar_use_navidrome_db(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(hygiene, "_read_album_tags", lambda _p: (_ for _ in ()).throw(AssertionError("disk read")))
    monkeypatch.setattr(radar, "_extract_file_meta", lambda _p: (_ for _ in ()).throw(AssertionError("disk read")))

    issues = hygiene.scan_library_hygiene()
    by_kind = {i.kind: i for i in issues}
    assert set(by_kind) == {"artist_split", "albumartist_sep", "missing_art", "orphan_dir"}
    assert by_kind["missing_art"].key == f"missing_art:{os.path.join('daft punk', 'Alive')}"
    assert by_kind["orphan_dir"].key == "orphan_dir:Empty Orphan"

    scan = radar.discover_library_artists()
    assert "302127" in scan.existing_album_ids
    assert "999999" not in scan.existing_album_ids
    assert "daft punk" in scan.artists


def test_inline_local_search_and_album_id_use_navidrome_db(monkeypatch, tmp_path):
    music_dir, _ = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(inline.mutagen, "File", lambda _p: (_ for _ in ()).throw(AssertionError("disk read")))
    monkeypatch.setattr(inline, "FLAC", lambda _p: (_ for _ in ()).throw(AssertionError("disk read")))

    albums = inline._search_local_albums("discovery")
    assert len(albums) == 1
    assert os.path.relpath(albums[0]["path"], str(music_dir)) == os.path.join("Daft Punk", "Discovery")
    assert albums[0]["tracks"] == 2
    assert albums[0]["album_pid"] == "302127"

    tracks = inline._search_local_tracks("aerodynamic")
    assert len(tracks) == 1
    assert os.path.relpath(tracks[0]["path"], str(music_dir)) == os.path.join(
        "Daft Punk", "Discovery", "02 Aerodynamic.flac"
    )
    assert tracks[0]["duration"] == 207
    assert tracks[0]["album_pid"] == "302127"

    assert inline._search_local_tracks("gone") == []
    assert inline._find_album_id_in_dir(str(music_dir / "Daft Punk" / "Discovery")) == "302127"
    assert inline._find_album_id_in_dir(str(music_dir / "daft punk" / "Alive")) == ""


def test_hygiene_read_album_tags_opens_flac_once(monkeypatch, tmp_path):
    from test_hygiene import _make_flac

    fp = tmp_path / "Artist" / "Album" / "01.flac"
    _make_flac(fp, albumartist="Artist", album="Album", comment="https://www.deezer.com/album/42", cover=b"\xff\xd8\xff")
    monkeypatch.setattr(
        hygiene, "inspect_selected_tags",
        lambda _p: (_ for _ in ()).throw(AssertionError("double open")),
    )
    artist, album, dz_id, has_art = hygiene._read_album_tags(str(fp))
    assert (artist, album, dz_id, has_art) == ("Artist", "Album", "42", True)


async def test_retagger_run_dry_run_skips_duplicate_extract_album_id(monkeypatch, tmp_path):
    album_dir = tmp_path / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    fp = album_dir / "01.flac"
    fp.write_bytes(b"")

    calls = 0

    def fake_extract(_path):
        nonlocal calls
        calls += 1
        return ("deezer", "123")

    monkeypatch.setattr(retagger, "_extract_album_id", fake_extract)
    monkeypatch.setattr(retagger.metadata, "fetch_album", AsyncMock(return_value={
        "title": "Album", "artist": "Artist", "genres": [], "tracks": [],
    }))
    monkeypatch.setattr(retagger.metadata, "enrich_genres", AsyncMock())
    monkeypatch.setattr(retagger, "_compute_changes", lambda *_a: ([], None, None))

    plans, summary = await retagger.run_dry_run(str(tmp_path))
    assert len(plans) == 1
    assert summary.by_comment_id == 1
    assert calls == 1
