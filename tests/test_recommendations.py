"""Tests for external recommendations (recommendations.py & flows/recommendations.py)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import analytics
import config
from flows import recommendations as rec_flow
from metadata import deezer
import providers
import recommendations
import store


def test_normalize_artist_name_strips_case_accents_and_punctuation():
    assert recommendations.normalize_artist_name("Björk!") == "bjork"
    assert recommendations.normalize_artist_name("  Sigur   Rós ") == "sigur ros"
    assert recommendations.normalize_artist_name("AC/DC") == "ac dc"


async def test_build_recommendations_filters_owned_and_dismissed(tmp_path, monkeypatch):
    music = tmp_path / "music"
    (music / "Boards of Canada").mkdir(parents=True)
    (music / "Aphex Twin").mkdir(parents=True)  # already owned -> must be filtered

    monkeypatch.setattr(config, "MUSIC_DIR", str(music))
    monkeypatch.setattr(config, "STATE_DB_PATH", str(tmp_path / "state.db"))
    store.init_db()
    store.dismiss_rec_artist(
        recommendations.normalize_artist_name("Autechre"), "Autechre"
    )

    monkeypatch.setattr(analytics, "is_configured", lambda: True)
    monkeypatch.setattr(analytics, "get_recent_top_artists", lambda **kw: ["Boards of Canada"])

    async def fake_search_artists(name, limit=5):
        return [{"id": 100, "name": name}]

    async def fake_related(aid, limit=15):
        assert aid == "100"
        return [
            {"id": 201, "name": "Aphex Twin", "nb_fan": 500000},   # owned -> skip
            {"id": 202, "name": "Autechre", "nb_fan": 200000},     # dismissed -> skip
            {"id": 203, "name": "Tycho", "nb_fan": 300000},        # keep
            {"id": 204, "name": "Casino Versus Japan", "nb_fan": 50000},  # keep
        ]

    async def fake_albums(aid, limit=15):
        if aid == "203":
            return [{"id": 9001, "title": "Dive", "record_type": "album", "release_date": "2011-11-08", "fans": 12000}]
        return [{"id": 9002, "title": "Go Hawaii", "record_type": "album", "release_date": "2000-01-01", "fans": 3000}]

    monkeypatch.setattr(deezer, "search_artists", fake_search_artists)
    monkeypatch.setattr(deezer, "get_artist_related", fake_related)
    monkeypatch.setattr(deezer, "get_artist_albums", fake_albums)

    recs, source = await recommendations.build_recommendations()
    assert source == "recent scrobbles"
    assert [r.artist_name for r in recs] == ["Tycho", "Casino Versus Japan"]
    assert recs[0].top_album_id == "9001"
    assert recs[0].top_album_title == "Dive"
    assert recs[0].top_album_year == "2011"


def test_render_recommendations_respects_provider_availability(monkeypatch):
    items = [
        recommendations.Recommendation(
            artist_key="tycho",
            artist_name="Tycho",
            deezer_artist_id="203",
            based_on=["Boards of Canada"],
            top_album_id="9001",
            top_album_title="Dive",
            top_album_year="2011",
        )
    ]

    monkeypatch.setattr(providers, "configured", lambda: True)
    text, markup = rec_flow.render_recommendations(items, source_label="recent scrobbles")
    assert "Tycho" in text
    assert "Dive" in text
    btn0 = markup.inline_keyboard[0][0]
    assert btn0.callback_data == "rec:dl:9001"

    monkeypatch.setattr(providers, "configured", lambda: False)
    _, markup_no_dl = rec_flow.render_recommendations(items, source_label="recent scrobbles")
    btn0_url = markup_no_dl.inline_keyboard[0][0]
    assert btn0_url.url == "https://www.deezer.com/album/9001"


async def test_rec_dismiss_callback_persists(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [1])
    monkeypatch.setattr(config, "STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setattr(providers, "configured", lambda: False)
    store.init_db()

    rec_flow._rec_sessions[42] = (
        [
            recommendations.Recommendation(
                artist_key="tycho",
                artist_name="Tycho",
                deezer_artist_id="203",
                based_on=["Boards of Canada"],
                top_album_id="9001",
                top_album_title="Dive",
            )
        ],
        "recent scrobbles",
        "",
    )
    query = SimpleNamespace(
        data="rec:dismiss:0:0",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(chat_id=42),
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=42),
        callback_query=query,
    )
    await rec_flow.handle_rec_callback(update, None)
    assert store.is_rec_artist_dismissed("tycho") is True
    assert rec_flow._rec_sessions[42][0] == []
