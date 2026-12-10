"""Tests for /api/rewind JSON endpoints and Rewind card RGBA opacity cascade."""

import io
import sqlite3
from datetime import datetime, timezone

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
import pytest

import analytics
import config
import rewind_cards
import upload_web


def _seed_navidrome_db(path):
    con = sqlite3.connect(str(path))
    con.executescript("""
        CREATE TABLE media_file (
            id TEXT PRIMARY KEY, path TEXT, title TEXT, album TEXT,
            artist TEXT, album_artist TEXT, album_id TEXT,
            duration REAL, size INTEGER, suffix TEXT, year INTEGER, original_year INTEGER
        );
        CREATE TABLE scrobbles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_file_id TEXT, user_id TEXT, submission_time INTEGER
        );
        CREATE TABLE tag (id TEXT PRIMARY KEY, tag_name TEXT, tag_value TEXT);
        CREATE TABLE media_file_tags (media_file_id TEXT, tag_id TEXT);
    """)
    ts = int(datetime(2026, 5, 10, 14, 0, tzinfo=timezone.utc).timestamp())
    con.execute(
        "INSERT INTO media_file VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("m1", "C418/Alpha/01.flac", "Key", "Alpha", "C418", "C418", "al1", 180.0, 20_000_000, "flac", 2011, 2011),
    )
    for _ in range(3):
        con.execute("INSERT INTO scrobbles (media_file_id, user_id, submission_time) VALUES (?,?,?)", ("m1", "u1", ts))
    con.execute("INSERT INTO tag VALUES ('t1', 'genre', 'Ambient')")
    con.execute("INSERT INTO media_file_tags VALUES ('m1', 't1')")
    con.commit()
    con.close()


@pytest.mark.asyncio
async def test_api_rewind_and_years_with_caching(monkeypatch, tmp_path):
    db = tmp_path / "navidrome.db"
    _seed_navidrome_db(db)
    monkeypatch.setattr(config, "NAVIDROME_DB_PATH", str(db))
    monkeypatch.setattr(config, "REWIND_API_TOKEN", "rewind-secret")
    monkeypatch.setattr(upload_web, "UPLOAD_HTTP_TOKEN", "upload-secret")
    monkeypatch.setattr(upload_web, "UPLOAD_DIR", str(tmp_path / "uploads"))
    upload_web._rewind_cache.clear()

    app = upload_web.make_app()
    async with TestClient(TestServer(app)) as client:
        # Unauthorized fails
        r0 = await client.get("/api/rewind?period=2026")
        assert r0.status == 401

        # Separate REWIND_API_TOKEN works for /api/rewind*
        hdr = {"Authorization": "Bearer rewind-secret"}
        ry = await client.get("/api/rewind/years", headers=hdr)
        assert ry.status == 200
        assert (await ry.json()) == {"version": 1, "years": [2026]}

        rr = await client.get("/api/rewind?period=2026", headers=hdr)
        assert rr.status == 200
        data = await rr.json()
        assert data["version"] == 1
        assert data["period"] == "year:2026"
        assert data["summary"]["total_plays"] == 3
        assert data["top_artists"][0]["name"] == "C418"
        assert data["top_genres"][0]["name"] == "Ambient"

        # REWIND_API_TOKEN must NOT grant access to /upload
        ru = await client.post("/upload", headers=hdr)
        assert ru.status == 401


def test_card_7_genre_opacity_cascade_actually_blends():
    report = analytics.ListeningReport(
        period_key="year:2026",
        period_label="Rewind '26",
        short_year="2026",
        total_plays=100,
        total_duration_secs=18000.0,
        unique_artists=10,
        unique_albums=10,
        unique_tracks=20,
        streamed_bytes=12_300_000_000,
        lossless_plays=98,
        longest_streak_days=14,
        top_genres=[
            analytics.GenreStat(name="Alternative", plays=50),
            analytics.GenreStat(name="Ambient", plays=40),
            analytics.GenreStat(name="Rap", plays=30),
            analytics.GenreStat(name="Electro", plays=20),
            analytics.GenreStat(name="Hip Hop", plays=10),
        ],
    )
    png = rewind_cards._render_card_7_genres_selfhost(report)
    img = Image.open(io.BytesIO(png)).convert("RGB")
    # Top genre ("Alternative") should have brighter max pixel than 5th genre ("Hip Hop")
    top_band = img.crop((76, 296, 520, 390))
    fifth_band = img.crop((76, 296 + 4 * 106, 520, 390 + 4 * 106))
    top_max = max(sum(p) for p in top_band.getdata())
    fifth_max = max(sum(p) for p in fifth_band.getdata())
    assert top_max > fifth_max + 150


@pytest.mark.asyncio
async def test_december_auto_rewind_fires_once(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    import store
    from flows import stats as stats_flow

    db = tmp_path / "navidrome.db"
    _seed_navidrome_db(db)
    monkeypatch.setattr(config, "NAVIDROME_DB_PATH", str(db))
    monkeypatch.setattr(config, "STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setattr(config, "ALLOWED_USERS", [42])
    monkeypatch.setattr(config, "REWIND_AUTO_ENABLED", True)
    monkeypatch.setattr(config, "REWIND_AUTO_MIN_PLAYS", 2)
    store.init_db()

    fake_bot = SimpleNamespace(send_media_group=AsyncMock())
    monkeypatch.setattr(
        rewind_cards, "render_rewind_cards",
        AsyncMock(return_value=[("c1.png", b"PNG")]),
    )

    # April: must not send
    assert await stats_flow.maybe_send_yearly_rewind(fake_bot, now=datetime(2026, 4, 15, tzinfo=timezone.utc)) is False
    assert fake_bot.send_media_group.call_count == 0

    # December with enough plays: sends once
    assert await stats_flow.maybe_send_yearly_rewind(fake_bot, now=datetime(2026, 12, 10, tzinfo=timezone.utc)) is True
    assert fake_bot.send_media_group.call_count == 1

    # Second December check: already delivered, must not resend
    assert await stats_flow.maybe_send_yearly_rewind(fake_bot, now=datetime(2026, 12, 11, tzinfo=timezone.utc)) is False
    assert fake_bot.send_media_group.call_count == 1
