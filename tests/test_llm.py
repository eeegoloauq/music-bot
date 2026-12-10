"""Tests for optional BYOK LLM assistant (llm.py & flows/assistant.py)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import config
from flows import assistant as assistant_flow
import llm
import navidrome


def test_llm_inactive_when_unconfigured(monkeypatch):
    monkeypatch.setattr(config, "LLM_BASE_URL", "")
    monkeypatch.setattr(config, "LLM_API_KEY", "")
    monkeypatch.setattr(config, "LLM_MODEL", "")
    assert llm.is_configured() is False


async def test_llm_tool_calling_proposes_playlist_without_mutating(monkeypatch):
    monkeypatch.setattr(config, "LLM_BASE_URL", "https://llm.invalid/v1")
    monkeypatch.setattr(config, "LLM_API_KEY", "sk-test")
    monkeypatch.setattr(config, "LLM_MODEL", "gpt-test")

    create_spy = AsyncMock()
    monkeypatch.setattr(navidrome, "create_or_replace_playlist", create_spy)

    # Round 1: model calls propose_playlist; Round 2: model returns final text
    rounds = iter([
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "propose_playlist",
                            "arguments": json.dumps({
                                "name": "Late Night Ambient",
                                "description": "Warm analog textures",
                                "tracks": [
                                    {"song_id": "s1", "artist": "Boards of Canada", "title": "Roygbiv"},
                                    {"song_id": "s2", "artist": "Burial", "title": "Archangel"},
                                ],
                            }),
                        },
                    }],
                }
            }]
        },
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "Here is a 2-track ambient playlist preview.",
                }
            }]
        },
    ])

    async def fake_completion(messages):
        return next(rounds)

    monkeypatch.setattr(llm, "_chat_completion", fake_completion)

    result = await llm.ask("make a late night ambient playlist")
    assert "ambient" in result.answer.lower()
    assert len(result.proposals) == 1
    assert result.proposals[0].name == "Late Night Ambient"
    assert len(result.proposals[0].tracks) == 2
    # Must NOT mutate Navidrome during tool execution
    create_spy.assert_not_called()


async def test_llm_playlist_confirm_creates_undo_snapshot_and_playlist(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_USERS", [1, 2])
    monkeypatch.setattr(config, "NAVI_LOGIN", "u")
    monkeypatch.setattr(config, "NAVI_PASS", "p")
    monkeypatch.setattr(config, "UNDO_DIR", str(tmp_path / "undo"))

    monkeypatch.setattr(navidrome, "get_playlists", AsyncMock(return_value=[]))
    create_mock = AsyncMock(return_value={
        "id": "pl1", "name": "Late Night Ambient", "created": True, "song_count": 2
    })
    monkeypatch.setattr(navidrome, "create_or_replace_playlist", create_mock)

    proposal = llm.PlaylistProposal(
        proposal_id="abc123def456",
        name="Late Night Ambient",
        description="Warm",
        tracks=[
            llm.PlaylistTrack("s1", "Boards of Canada", "Roygbiv"),
            llm.PlaylistTrack("s2", "Burial", "Archangel"),
        ],
    )
    assistant_flow._pending_proposals[proposal.proposal_id] = (1, 100, proposal)

    # Non-owner user cannot confirm
    bad_q = SimpleNamespace(
        data=f"llm:pl_yes:{proposal.proposal_id}",
        from_user=SimpleNamespace(id=2),
        message=SimpleNamespace(chat_id=100),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await assistant_flow.handle_llm_callback(
        SimpleNamespace(effective_user=SimpleNamespace(id=2), callback_query=bad_q),
        None,
    )
    create_mock.assert_not_called()
    assert proposal.proposal_id in assistant_flow._pending_proposals

    # Owner confirms
    ok_q = SimpleNamespace(
        data=f"llm:pl_yes:{proposal.proposal_id}",
        from_user=SimpleNamespace(id=1),
        message=SimpleNamespace(chat_id=100),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await assistant_flow.handle_llm_callback(
        SimpleNamespace(effective_user=SimpleNamespace(id=1), callback_query=ok_q),
        None,
    )
    create_mock.assert_awaited_once_with("Late Night Ambient", ["s1", "s2"])
    # Undo snapshot was written before mutation
    snaps = list((tmp_path / "undo").glob("playlist-*.json"))
    assert len(snaps) == 1
    assert "Created" in ok_q.edit_message_text.call_args.args[0]
