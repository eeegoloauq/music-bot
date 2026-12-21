"""Unit tests for the shared SQLite state store (src/store.py)."""

from datetime import datetime, timedelta, timezone
import sqlite3

import config
import store


def _use_tmp_db(monkeypatch, tmp_path):
    db = str(tmp_path / "state" / "musicbot.db")
    monkeypatch.setattr(config, "STATE_DB_PATH", db)
    store.init_db()
    return db


def test_radar_artists_and_mute_toggle(monkeypatch, tmp_path):
    _use_tmp_db(monkeypatch, tmp_path)

    a = store.upsert_radar_artist(
        "Daft Punk",
        deezer_artist_id="27",
        deezer_artist_name="Daft Punk",
        verified=True,
    )
    assert a["artist_key"] == "daft punk"
    assert a["deezer_artist_id"] == "27"
    assert a["verified"] == 1
    assert a["muted"] == 0

    # Updating display name preserves verified and deezer_artist_id when omitted.
    b = store.upsert_radar_artist("Daft  Punk", deezer_artist_id=None, verified=False)
    assert b["deezer_artist_id"] == "27"
    assert b["verified"] == 1

    assert store.toggle_artist_muted("daft punk") is True
    assert store.list_radar_artists(include_muted=False) == []
    assert len(store.list_radar_artists(include_muted=True)) == 1
    assert store.toggle_artist_muted("daft punk") is False
    assert store.toggle_artist_muted("missing artist") is None


def test_radar_releases_ordering_and_filtering(monkeypatch, tmp_path):
    _use_tmp_db(monkeypatch, tmp_path)

    store.upsert_radar_artist("Artist A", deezer_artist_id="100", verified=True)
    store.upsert_radar_artist("Artist B", deezer_artist_id="200", verified=True)

    assert store.upsert_radar_release(
        album_id="1", deezer_artist_id="100", artist_name="Artist A",
        title="Fresh Single", record_type="single", release_date="2026-12-10",
    ) is True
    # Re-upserting same album_id returns False (not new).
    assert store.upsert_radar_release(
        album_id="1", deezer_artist_id="100", artist_name="Artist A",
        title="Fresh Single", record_type="single", release_date="2026-12-10",
    ) is False
    store.upsert_radar_release(
        album_id="2", deezer_artist_id="100", artist_name="Artist A",
        title="New Album", record_type="album", release_date="2026-12-08",
    )
    store.upsert_radar_release(
        album_id="3", deezer_artist_id="200", artist_name="Artist B",
        title="Cool EP", record_type="ep", release_date="2026-12-09",
    )

    rels = store.list_radar_releases(since_date="2026-12-01")
    # Albums/EPs come before singles, newest first within each group.
    assert [r["album_id"] for r in rels] == ["3", "2", "1"]

    # Muting Artist B hides its releases.
    store.set_artist_muted("Artist B", True)
    rels_unmuted = store.list_radar_releases(since_date="2026-12-01")
    assert [r["album_id"] for r in rels_unmuted] == ["2", "1"]

    # Marking delivered filters undelivered_only.
    store.mark_releases_delivered(["2"])
    undelivered = store.list_radar_releases(since_date="2026-12-01", undelivered_only=True)
    assert [r["album_id"] for r in undelivered] == ["1"]

    # Dismissing hides from default listing.
    assert store.dismiss_radar_release("1") is True
    assert store.list_radar_releases(since_date="2026-12-01", undelivered_only=True) == []


def test_wishlist_lifecycle(monkeypatch, tmp_path):
    _use_tmp_db(monkeypatch, tmp_path)

    item = store.add_wishlist_item(
        kind="album", release_id="999", artist="Boards of Canada",
        title="Geogaddi", chat_id=42, retry_days=3,
    )
    assert item["status"] == "pending"
    assert item["retry_count"] == 0

    # Not due right now, due in 4 days.
    now = datetime.now(timezone.utc)
    assert store.list_due_wishlist(now=now) == []
    due = store.list_due_wishlist(now=now + timedelta(days=4))
    assert len(due) == 1
    assert due[0]["release_id"] == "999"

    # Reschedule increments retry_count and stores last_error.
    updated = store.reschedule_wishlist_item(item["id"], retry_days=3, last_error="no peers")
    assert updated["retry_count"] == 1
    assert updated["last_error"] == "no peers"

    # Fulfill removes from pending list.
    assert store.set_wishlist_status(item["id"], "fulfilled") is True
    assert store.list_wishlist(chat_id=42) == []

    # Re-adding reactivates the unique (kind, release_id, chat_id) row.
    reactivated = store.add_wishlist_item(
        kind="album", release_id="999", artist="Boards of Canada",
        title="Geogaddi", chat_id=42, retry_days=0,
    )
    assert reactivated["status"] == "pending"
    assert len(store.list_due_wishlist()) == 1

    assert store.remove_wishlist_item(reactivated["id"]) is True
    assert store.get_wishlist_item(reactivated["id"]) is None


def test_hygiene_ignores(monkeypatch, tmp_path):
    _use_tmp_db(monkeypatch, tmp_path)

    assert store.is_hygiene_ignored("missing_art:A/B") is False
    store.add_hygiene_ignore("missing_art:A/B", kind="missing_art", label="A / B")
    assert store.is_hygiene_ignored("missing_art:A/B") is True
    assert len(store.list_hygiene_ignores()) == 1
    assert store.remove_hygiene_ignore("missing_art:A/B") is True
    assert store.is_hygiene_ignored("missing_art:A/B") is False


def test_migrates_v2_db_missing_kv_state(monkeypatch, tmp_path):
    db = tmp_path / "state" / "musicbot.db"
    db.parent.mkdir(parents=True)
    # Simulate an existing deployed DB at SCHEMA_VERSION 2 before kv_state existed.
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE radar_artists (artist_key TEXT PRIMARY KEY, display_name TEXT NOT NULL);
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(config, "STATE_DB_PATH", str(db))
    assert store.get_kv("rewind_sent:2026") is None
    store.set_kv("rewind_sent:2026", "1")
    assert store.get_kv("rewind_sent:2026") == "1"

    conn = sqlite3.connect(db)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert version == store.SCHEMA_VERSION == 3
    assert "kv_state" in tables

