"""Optional BYOK OpenAI-compatible LLM assistant with read-only & previewed tools.

Completely inactive (zero network calls, zero background tasks) unless
``LLM_BASE_URL``, ``LLM_API_KEY``, and ``LLM_MODEL`` are all set.
Mutating actions (such as creating a Navidrome playlist) are never executed
directly by tool calls; instead they return a preview proposal that requires
explicit Telegram button confirmation.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import json
import logging
import os
import uuid

import aiohttp

import analytics
import config
from flows import library_actions
import hygiene
import journal
import log_util
import navidrome
import providers
import store

logger = logging.getLogger(__name__)

_LLM_TIMEOUT = aiohttp.ClientTimeout(total=60)
_MAX_TOOL_ROUNDS = 10
_session: aiohttp.ClientSession | None = None


class LLMError(Exception):
    """Error communicating with the configured LLM endpoint."""


# --- In-memory recent log ring buffer for download diagnosis ----------------

class RecentLogHandler(logging.Handler):
    """Captures recent WARNING/ERROR log records in memory for diagnosis."""

    def __init__(self, maxlen: int = 120):
        super().__init__(level=logging.WARNING)
        self._entries: deque[str] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        self._entries.append(log_util.redact_secrets(msg)[:300])

    def recent(self, limit: int = 25) -> list[str]:
        items = list(self._entries)
        return items[-limit:]


_log_handler = RecentLogHandler()


def install_log_buffer() -> None:
    """Attach the ring buffer handler once to the root logger."""
    root = logging.getLogger()
    if _log_handler not in root.handlers:
        _log_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        root.addHandler(_log_handler)


def is_configured() -> bool:
    """True only when all three BYOK LLM env vars are set."""
    return bool(config.LLM_BASE_URL and config.LLM_API_KEY and config.LLM_MODEL)


async def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(trust_env=True)
    return _session


async def close() -> None:
    global _session
    if _session and not _session.closed:
        await _session.close()
        _session = None


# --- Data structures --------------------------------------------------------

@dataclass
class PlaylistTrack:
    song_id: str
    artist: str
    title: str


@dataclass
class PlaylistProposal:
    proposal_id: str
    name: str
    description: str
    tracks: list[PlaylistTrack] = field(default_factory=list)


@dataclass
class AssistantResult:
    answer: str
    proposals: list[PlaylistProposal] = field(default_factory=list)


# --- Tool definitions -------------------------------------------------------

_SYSTEM_PROMPT = (
    "You are a concise, accurate music library assistant for a self-hosted Navidrome "
    "library managed via Telegram. Use the provided tools to inspect the library, "
    "listening history, download status, and hygiene issues before answering. "
    "When the user asks to create a mood/vibe playlist, FIRST call get_library_summary to see "
    "the full list of artists and genres in the library, pick artists that genuinely fit the "
    "requested vibe using your music knowledge, call search_library for those artists (you can "
    "emit multiple search_library calls in parallel), and then call propose_playlist with valid "
    "song_ids — never invent song_ids. "
    "Keep replies brief and plain text (no **bold** markdown or fake links - Telegram "
    "automatically attaches the Confirm button below your message when you call propose_playlist)."
)

_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_library_summary",
            "description": "Get total counts of artists, albums, tracks, disk size, and sample artist names.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_library",
            "description": (
                "Search tracks in the Navidrome library by artist, genre, or free-text query. "
                "Returns track objects including song_id, title, artist, album, year."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "artist": {"type": "string", "description": "Optional artist filter"},
                    "genre": {"type": "string", "description": "Optional genre filter"},
                    "query": {"type": "string", "description": "Optional free-text query"},
                    "limit": {"type": "integer", "description": "Max tracks to return (default 25, max 50)"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_listening_stats",
            "description": (
                "Get scrobble analytics from navidrome.db for a period: "
                "'week', 'month', 'year', 'year:YYYY', or 'all'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "period": {
                        "type": "string",
                        "description": "Period key: week, month, year, year:2026, or all",
                    },
                },
                "required": ["period"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "diagnose_downloads",
            "description": (
                "Inspect pending-downloads.json journal, wishlist misses, download provider "
                "readiness, and recent warning/error logs to diagnose download failures."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_hygiene",
            "description": (
                "Run a read-only library hygiene audit to list issues such as missing tags, "
                "duplicates, orphan directories, or inconsistent metadata for disambiguation."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_playlist",
            "description": (
                "Propose a new or updated Navidrome playlist for user confirmation in Telegram. "
                "Does NOT write to Navidrome until the user clicks Confirm."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Playlist name"},
                    "description": {"type": "string", "description": "Short vibe/mood description"},
                    "tracks": {
                        "type": "array",
                        "description": "Ordered list of tracks from search_library",
                        "items": {
                            "type": "object",
                            "properties": {
                                "song_id": {"type": "string"},
                                "artist": {"type": "string"},
                                "title": {"type": "string"},
                            },
                            "required": ["song_id", "artist", "title"],
                        },
                    },
                },
                "required": ["name", "tracks"],
            },
        },
    },
]


# --- Tool executors ---------------------------------------------------------

async def _exec_get_library_summary() -> dict:
    stats = await asyncio.to_thread(library_actions._collect_stats)
    all_artists: list[str] = []
    if config.MUSIC_DIR and os.path.isdir(config.MUSIC_DIR):
        all_artists = [
            e.name for e in sorted(os.scandir(config.MUSIC_DIR), key=lambda x: x.name.casefold())
            if e.is_dir() and not e.name.startswith((".", "lost"))
        ][:300]
    genres: list[str] = []
    if analytics.is_configured():
        try:
            rep = await asyncio.to_thread(analytics.build_report, "all")
            genres = [g.name for g in rep.top_genres[:20]]
        except Exception:
            pass
    return {
        "artists": stats["artists"],
        "albums": stats["albums"],
        "tracks": stats["tracks"],
        "size_gb": round(stats["bytes"] / (1024 ** 3), 2),
        "all_artists": all_artists,
        "top_genres": genres,
    }


async def _exec_search_library(args: dict) -> dict:
    artist = str(args.get("artist") or "").strip()
    genre = str(args.get("genre") or "").strip()
    query = str(args.get("query") or "").strip()
    limit = max(1, min(int(args.get("limit") or 25), 50))

    if analytics.is_configured():
        rows = await asyncio.to_thread(
            analytics.search_media_files,
            artist=artist,
            genre=genre,
            query=query,
            limit=limit,
        )
        return {
            "source": "navidrome.db",
            "tracks": [
                {
                    "song_id": str(r.get("id") or ""),
                    "title": r.get("title") or "",
                    "artist": r.get("artist") or r.get("album_artist") or "",
                    "album": r.get("album") or "",
                    "year": r.get("year") or "",
                }
                for r in rows
            ],
        }

    if config.NAVI_LOGIN and config.NAVI_PASS:
        q = " ".join(part for part in (artist, genre, query) if part).strip() or "a"
        try:
            res = await navidrome.search(q, album_count=0, song_count=limit)
            songs = res.get("song", [])
            if isinstance(songs, dict):
                songs = [songs]
            return {
                "source": "subsonic",
                "tracks": [
                    {
                        "song_id": str(s.get("id") or ""),
                        "title": s.get("title") or "",
                        "artist": s.get("artist") or "",
                        "album": s.get("album") or "",
                        "year": s.get("year") or "",
                    }
                    for s in songs[:limit]
                ],
            }
        except Exception as exc:
            return {"error": str(exc), "tracks": []}

    return {"error": "Neither navidrome.db nor Navidrome API is configured.", "tracks": []}


async def _exec_get_listening_stats(args: dict) -> dict:
    if not analytics.is_configured():
        return {"error": "NAVIDROME_DB_PATH is not configured."}
    period = str(args.get("period") or "year").strip()
    report = await asyncio.to_thread(analytics.build_report, period)
    return {
        "period": report.period_label,
        "total_plays": report.total_plays,
        "total_minutes": report.total_minutes,
        "total_hours": report.total_hours,
        "unique_artists": report.unique_artists,
        "unique_albums": report.unique_albums,
        "unique_tracks": report.unique_tracks,
        "streamed_gb": round(report.streamed_gb, 2),
        "lossless_pct": report.lossless_pct,
        "longest_streak_days": report.longest_streak_days,
        "top_artists": [
            {"name": a.name, "minutes": a.minutes, "plays": a.plays}
            for a in report.top_artists[:8]
        ],
        "top_albums": [
            {"title": al.title, "artist": al.artist, "plays": al.plays}
            for al in report.top_albums[:8]
        ],
        "top_tracks": [
            {"title": t.title, "artist": t.artist, "plays": t.plays}
            for t in report.top_tracks[:8]
        ],
        "top_genres": [
            {"name": g.name, "plays": g.plays}
            for g in report.top_genres[:8]
        ],
    }


async def _exec_diagnose_downloads() -> dict:
    status = await providers.check()
    pending = await asyncio.to_thread(journal.load)
    wish = await asyncio.to_thread(store.list_wishlist, status="pending")
    return {
        "provider_state": status.state,
        "provider_message": status.message,
        "search_cooldown_secs": round(providers.search_cooldown_remaining(), 1),
        "pending_journal_entries": pending[:15],
        "wishlist_pending": [
            {
                "artist": w.get("artist"),
                "title": w.get("title"),
                "retry_count": w.get("retry_count"),
                "last_error": w.get("last_error"),
            }
            for w in wish[:15]
        ],
        "recent_warning_logs": _log_handler.recent(20),
    }


async def _exec_inspect_hygiene() -> dict:
    report = await asyncio.to_thread(hygiene.scan_library)
    issues = [
        {
            "kind": iss.kind,
            "label": iss.label,
            "detail": iss.detail,
            "path": iss.path,
        }
        for iss in report.issues[:25]
    ]
    return {
        "total_issues": len(report.issues),
        "issues_sample": issues,
    }


def _exec_propose_playlist(args: dict, proposals: list[PlaylistProposal]) -> dict:
    name = str(args.get("name") or "").strip() or "Assistant Mix"
    description = str(args.get("description") or "").strip()
    raw_tracks = args.get("tracks") or []
    tracks: list[PlaylistTrack] = []
    seen: set[str] = set()
    for item in raw_tracks:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("song_id") or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        tracks.append(
            PlaylistTrack(
                song_id=sid,
                artist=str(item.get("artist") or "Unknown").strip(),
                title=str(item.get("title") or "Unknown").strip(),
            )
        )
    if not tracks:
        return {"ok": False, "error": "No valid tracks with song_ids were provided."}
    proposal = PlaylistProposal(
        proposal_id=uuid.uuid4().hex[:12],
        name=name,
        description=description,
        tracks=tracks[:80],
    )
    proposals.append(proposal)
    return {
        "ok": True,
        "status": "pending_user_confirmation",
        "proposal_id": proposal.proposal_id,
        "name": proposal.name,
        "track_count": len(proposal.tracks),
    }


async def _dispatch_tool(
    name: str,
    arguments_json: str,
    proposals: list[PlaylistProposal],
) -> str:
    try:
        args = json.loads(arguments_json) if arguments_json else {}
        if not isinstance(args, dict):
            args = {}
    except json.JSONDecodeError:
        args = {}

    try:
        if name == "get_library_summary":
            res = await _exec_get_library_summary()
        elif name == "search_library":
            res = await _exec_search_library(args)
        elif name == "get_listening_stats":
            res = await _exec_get_listening_stats(args)
        elif name == "diagnose_downloads":
            res = await _exec_diagnose_downloads()
        elif name == "inspect_hygiene":
            res = await _exec_inspect_hygiene()
        elif name == "propose_playlist":
            res = _exec_propose_playlist(args, proposals)
        else:
            res = {"error": f"Unknown tool: {name}"}
    except Exception as exc:
        logger.warning("LLM tool %s failed: %s", name, exc)
        res = {"error": str(exc)}
    return json.dumps(res, ensure_ascii=False)


# --- Chat completions loop --------------------------------------------------

async def _chat_completion(messages: list[dict], *, use_tools: bool = True) -> dict:
    url = f"{config.LLM_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.LLM_API_KEY}",
        "Content-Type": "application/json",
    }
    payload: dict = {
        "model": config.LLM_MODEL,
        "messages": messages,
    }
    if use_tools:
        payload["tools"] = _TOOLS
        payload["tool_choice"] = "auto"
    session = await _get_session()
    try:
        async with session.post(url, json=payload, headers=headers, timeout=_LLM_TIMEOUT) as resp:
            body = await resp.text()
            if resp.status >= 400:
                raise LLMError(f"HTTP {resp.status}: {body[:200]}")
            return json.loads(body)
    except LLMError:
        raise
    except Exception as exc:
        raise LLMError(str(exc)) from exc


async def ask(question: str) -> AssistantResult:
    """Run a bounded tool-calling conversation for ``question``."""
    if not is_configured():
        raise LLMError("LLM assistant is not configured.")

    messages: list[dict] = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": question.strip()},
    ]
    proposals: list[PlaylistProposal] = []

    for _ in range(_MAX_TOOL_ROUNDS):
        data = await _chat_completion(messages)
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("Empty response from LLM.")
        msg = choices[0].get("message") or {}
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            content = (msg.get("content") or "").strip()
            return AssistantResult(
                answer=content or "Done.",
                proposals=proposals,
            )

        messages.append(msg)
        for tc in tool_calls:
            fn = tc.get("function") or {}
            tname = str(fn.get("name") or "")
            targs = str(fn.get("arguments") or "{}")
            result_str = await _dispatch_tool(tname, targs, proposals)
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id", ""),
                "content": result_str,
            })

    # Final pass without tools so the model always answers with what it gathered.
    try:
        final_data = await _chat_completion(messages, use_tools=False)
        final_msg = (final_data.get("choices") or [{}])[0].get("message") or {}
        final_text = (final_msg.get("content") or "").strip()
        if final_text:
            return AssistantResult(answer=final_text, proposals=proposals)
    except Exception:
        pass
    return AssistantResult(
        answer="Here is what I found." if proposals else "Reached maximum tool steps. Please narrow your question.",
        proposals=proposals,
    )
