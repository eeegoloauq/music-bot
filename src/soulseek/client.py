"""slskd-api wrapper: search, parse results, enqueue download, monitor.

Search behavior worth knowing:
  1. All searches are globally serialized and paced — the Soulseek server
     silently drops search floods (and hands out 30-minute bans for sustained
     abuse), which reads back as "0 files / 0 peers" for queries that would
     otherwise hit. See ``search`` for the full contract.
  2. A search that *couldn't run* raises ``SearchError`` /
     ``SearchThrottledError``; an empty return always means the search ran
     and genuinely found nothing.
  3. ``state(includeResponses=True)`` sometimes returns an empty list even
     when ``responseCount > 0``, so we read ``search_responses(id)`` after
     forcing a flush via ``searches.stop()``.
All sync slskd-api calls go through ``asyncio.to_thread`` to keep the event loop free.
"""

import asyncio
import contextlib
import logging
import os
import re
import time
from dataclasses import dataclass, field

import requests
import slskd_api

from config import MAX_FILE_BYTES, SLSKD_HOST, SLSKD_API_KEY
from providers import SearchError, SearchThrottledError

logger = logging.getLogger(__name__)


# LOSSLESS_EXTS is FLAC-only because the tagger has no native WAV/AIFF writer
# — accepting them would put WAV bytes inside .flac-named files. ALAC ships in
# .m4a so it's handled through the M4A path.
LOSSLESS_EXTS = {"flac"}
LOSSY_EXTS = {"mp3", "aac", "m4a", "ogg", "opus", "wma", "alac", "wav", "aiff"}
AUDIO_EXTS = LOSSLESS_EXTS | LOSSY_EXTS

IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}

# Username is dropped into ``<download_dir>/<username>/...`` paths, so anything
# outside this character set could escape the download root or waste a fs walk.
_SAFE_USERNAME_RE = re.compile(r"[^A-Za-z0-9._-]")


@dataclass
class SearchResult:
    """A single file from a slskd peer response."""

    username: str
    filename: str            # full remote path; slskd uses backslashes
    size: int
    bit_rate: int | None = None
    bit_depth: int | None = None
    sample_rate: int | None = None
    length: int | None = None  # duration in seconds
    has_free_slot: bool = False
    upload_speed: int = 0
    queue_length: int = 0
    score: float = 0.0       # filled in by scorer

    @property
    def basename(self) -> str:
        if "\\" in self.filename:
            return self.filename.rsplit("\\", 1)[-1]
        return self.filename.rsplit("/", 1)[-1]

    @property
    def directory(self) -> str:
        if "\\" in self.filename:
            return self.filename.rsplit("\\", 1)[0]
        return self.filename.rsplit("/", 1)[0] if "/" in self.filename else ""

    @property
    def extension(self) -> str:
        b = self.basename
        return b.rsplit(".", 1)[-1].lower() if "." in b else ""

    @property
    def is_lossless(self) -> bool:
        return self.extension in LOSSLESS_EXTS


@dataclass
class PeerFolder:
    """A directory on one peer holding a group of audio files (album folder candidate)."""

    username: str
    directory: str
    files: list[SearchResult] = field(default_factory=list)
    has_free_slot: bool = False
    upload_speed: int = 0
    queue_length: int = 0
    score: float = 0.0

    @property
    def lossless_count(self) -> int:
        return sum(1 for f in self.files if f.is_lossless)

    @property
    def total_size(self) -> int:
        return sum(f.size for f in self.files)


_client: slskd_api.SlskdClient | None = None


def _get_client() -> slskd_api.SlskdClient:
    global _client
    if _client is None:
        host = SLSKD_HOST
        if not host:
            raise SearchError("SLSKD_HOST is not configured")
        # When slskd has SLSKD_NO_AUTH=true it ignores the X-API-Key header,
        # but slskd-api's constructor requires *some* non-empty value to pick
        # an auth path. Any string works — slskd lets the request through.
        api_key = SLSKD_API_KEY or "anonymous"
        # Without a timeout, slskd-api's requests session waits forever — if
        # slskd restarts or a connection dies silently, the to_thread worker
        # running the call blocks permanently, and enough of those exhaust the
        # default thread pool and wedge every other to_thread caller.
        timeout = float(os.environ.get("SLSKD_API_TIMEOUT_SECS", "30"))
        _client = slskd_api.SlskdClient(host, api_key, timeout=timeout)
        logger.info("slskd client initialized (host=%s, timeout=%ss)", host, timeout)
    return _client


async def close():
    """Reset the cached client. slskd-api uses requests under the hood — no async to close."""
    global _client, _scheduled_rescan_task
    if _scheduled_rescan_task and not _scheduled_rescan_task.done():
        _scheduled_rescan_task.cancel()
    _scheduled_rescan_task = None
    _client = None


# --- shares ------------------------------------------------------------------

_RESCAN_DELAY_SECS = int(os.environ.get("SLSKD_RESCAN_DELAY_SECS", "600"))
_scheduled_rescan_task: asyncio.Task | None = None


async def rescan_shares() -> bool:
    """Kick an immediate full slskd share rescan.

    slskd exposes only a full scan endpoint for shares. Use this for manual
    scans; normal post-download updates should go through
    ``schedule_rescan_shares`` so batches of albums produce one scan instead
    of one expensive full-library scan each.
    """
    client = _get_client()
    try:
        await asyncio.to_thread(client.shares.start_scan)
        logger.info("slskd share rescan triggered")
        return True
    except Exception as e:
        # 409 (scan already running) is success-equivalent for us. Any other
        # error we log and move on — Navidrome's scan still runs independently.
        msg = str(e)
        if "409" in msg or "already" in msg.lower():
            return True
        logger.warning("slskd share rescan failed: %s", msg)
        return False


def schedule_rescan_shares(delay_secs: int | None = None) -> int:
    """Schedule a delayed full share rescan, coalescing repeated changes.

    Downloads, deletes, and retags mutate many files in bursts. A full slskd
    scan currently takes about 90-105s on this library, so rescanning after
    every album is wasteful. Each call resets the quiet timer; the scan runs
    once after the last change has been idle for ``delay_secs``.
    """
    global _scheduled_rescan_task
    delay = _RESCAN_DELAY_SECS if delay_secs is None else max(0, delay_secs)
    if _scheduled_rescan_task and not _scheduled_rescan_task.done():
        _scheduled_rescan_task.cancel()
    _scheduled_rescan_task = asyncio.create_task(_delayed_rescan_shares(delay))
    logger.info("slskd share rescan scheduled in %ds", delay)
    return delay


async def _delayed_rescan_shares(delay_secs: int) -> None:
    global _scheduled_rescan_task
    try:
        await asyncio.sleep(delay_secs)
    except asyncio.CancelledError:
        return
    task = asyncio.current_task()
    if task is _scheduled_rescan_task:
        _scheduled_rescan_task = None
    await rescan_shares()


# --- staging cleanup ---------------------------------------------------------

# Files newer than this are kept regardless of slskd state — we may not yet
# see them in the transfers API on a freshly-started slskd, and clobbering an
# in-flight write breaks the download.
_ORPHAN_GRACE_SECS = 60


async def cleanup_orphan_staging(download_dir: str | None = None) -> int:
    """Remove leftover files in the slskd staging dir that aren't tied to an
    active transfer. Called once at bot startup to reclaim space from prior
    failed sessions; safe to skip if the slskd API is unreachable.

    Skips slskd's own ``.incomplete/`` tree (slskd manages its own scratch),
    files with a basename matching an active (non-Completed) transfer, and
    anything modified within the last 60s.
    """
    if download_dir is None:
        download_dir = os.environ.get("SLSKD_DOWNLOAD_DIR", "/music/.slskd-downloads")
    if not os.path.isdir(download_dir):
        return 0

    client = _get_client()
    active_basenames: set[str] = set()
    try:
        users = await asyncio.to_thread(client.transfers.get_all_downloads)
        for u in users:
            for d in u.get("directories", []):
                for f in d.get("files", []):
                    state = f.get("state", "")
                    if "Completed" in state:
                        continue
                    fname = f.get("filename", "")
                    bn = fname.rsplit("\\", 1)[-1] if "\\" in fname \
                        else fname.rsplit("/", 1)[-1]
                    if bn:
                        active_basenames.add(bn)
    except Exception as e:
        logger.warning("Orphan sweep skipped — couldn't query slskd transfers: %s", e)
        return 0

    cutoff = time.time() - _ORPHAN_GRACE_SECS
    removed = 0
    for entry in os.scandir(download_dir):
        if entry.name == ".incomplete":
            continue
        if entry.is_dir(follow_symlinks=False):
            for root, _, files in os.walk(entry.path, topdown=False):
                for fname in files:
                    if fname in active_basenames:
                        continue
                    fp = os.path.join(root, fname)
                    try:
                        if os.path.getmtime(fp) >= cutoff:
                            continue
                        os.remove(fp)
                        removed += 1
                    except OSError:
                        pass
                with contextlib.suppress(OSError):
                    os.rmdir(root)
        else:
            if entry.name in active_basenames:
                continue
            try:
                if entry.stat().st_mtime >= cutoff:
                    continue
                os.remove(entry.path)
                removed += 1
            except OSError:
                pass

    if removed:
        logger.info("Orphan staging sweep: removed %d file(s)", removed)
    return removed


# --- search ------------------------------------------------------------------

# The Soulseek server silently drops search floods and bans repeat offenders
# for 30 minutes. slsk-batchdl — the reference batch downloader — caps itself
# at 34 searches per 220s (~1 per 6.5s) for exactly this reason. One search
# per 10s stays under that ceiling with headroom for manual searches from the
# slskd web UI, which share the same server connection but bypass this pacer.
SEARCH_MIN_INTERVAL_SECS = float(os.environ.get("SLSKD_SEARCH_MIN_INTERVAL_SECS", "10"))

# 429 from slskd's own API means search starts piled up locally. The observed
# server-side drop window after a flood is ~90s, so back off in growing steps
# before declaring the search impossible.
_HTTP_429_BACKOFFS_SECS = (30.0, 60.0, 90.0)

# N consecutive all-empty searches are treated as suspected server-side
# throttling (the server drops flooded searches silently instead of erroring):
# cool down once, re-run the query, and only believe the emptiness if the
# re-check is empty too — then trust further empties for the verified window
# instead of cooling down over and over.
_ZERO_BURST_THRESHOLD = 3
_ZERO_BURST_COOLDOWN_SECS = 90.0
_ZERO_VERIFIED_WINDOW_SECS = 300.0

_search_lock = asyncio.Lock()
_next_search_start = 0.0    # monotonic; no search may start before this
_zero_streak = 0            # consecutive searches that returned no responses
_zero_verified_until = 0.0  # monotonic; while in the window, empties are trusted


def _defer_search(delay_secs: float) -> None:
    """Push the earliest allowed start of the next search further out."""
    global _next_search_start
    _next_search_start = max(_next_search_start, time.monotonic() + delay_secs)


async def _start_search(client, query: str, timeout_secs: int,
                        response_limit: int, on_wait=None) -> dict:
    """Start a search on slskd, retrying 429s through the backoff ladder.
    Must be called with ``_search_lock`` held.

    ``on_wait`` (optional async ``cb(secs)``) fires before any noticeable
    pacing/backoff sleep so a UI can explain the silence to the user.
    """
    for attempt, next_backoff in enumerate((*_HTTP_429_BACKOFFS_SECS, None)):
        wait = _next_search_start - time.monotonic()
        if wait > 0:
            if on_wait is not None and wait > 2:
                with contextlib.suppress(Exception):
                    await on_wait(wait)
            await asyncio.sleep(wait)
        try:
            state = await asyncio.to_thread(
                client.searches.search_text,
                searchText=query,
                searchTimeout=timeout_secs * 1000,
                responseLimit=response_limit,
            )
        except requests.HTTPError as e:
            status = getattr(e.response, "status_code", None)
            if status != 429:
                raise SearchError(f"slskd search API error: {e}") from e
            if next_backoff is None:
                raise SearchThrottledError(
                    "slskd kept rate-limiting searches (429) through "
                    f"{len(_HTTP_429_BACKOFFS_SECS)} backoff retries"
                ) from e
            logger.warning("slskd returned 429 for search %r (attempt %d) — "
                           "backing off %.0fs", query, attempt + 1, next_backoff)
            _defer_search(next_backoff)
            continue
        except Exception as e:
            raise SearchError(f"failed to start slskd search: {e}") from e
        _defer_search(SEARCH_MIN_INTERVAL_SECS)
        return state
    raise AssertionError("unreachable")  # loop always returns or raises


async def search(query: str, timeout_secs: int = 20, response_limit: int = 200,
                 _throttle_probe: bool = False, on_wait=None) -> list[dict]:
    """Run a slskd search and return the raw peer responses.

    Contract: an empty list means the search *ran* and nobody had a match.
    A search that couldn't run raises ``SearchError`` (``SearchThrottledError``
    when rate-limiting persisted through backoff). When a burst of consecutive
    searches comes back empty, the Soulseek server is probably silently
    dropping our queries — cool down and re-run the query once before
    believing the emptiness (``_throttle_probe`` marks that internal retry).

    ``on_wait`` (optional async ``cb(secs)``) reports pacing/backoff sleeps.
    """
    global _zero_streak, _zero_verified_until

    responses = await _search_once(query, timeout_secs, response_limit, on_wait)
    if responses:
        _zero_streak = 0
        return responses

    _zero_streak += 1
    if _throttle_probe or _zero_streak < _ZERO_BURST_THRESHOLD \
            or time.monotonic() < _zero_verified_until:
        return responses

    logger.warning(
        "%d consecutive empty searches — suspecting server-side search "
        "throttling; cooling down %.0fs before re-checking %r",
        _zero_streak, _ZERO_BURST_COOLDOWN_SECS, query,
    )
    _defer_search(_ZERO_BURST_COOLDOWN_SECS)
    retry = await search(query, timeout_secs, response_limit,
                         _throttle_probe=True, on_wait=on_wait)
    if retry:
        logger.warning("Throttling confirmed: %r found %d peer(s) after the "
                       "cooldown", query, len(retry))
    else:
        _zero_verified_until = time.monotonic() + _ZERO_VERIFIED_WINDOW_SECS
        logger.info("Re-check still empty — trusting empty results for the "
                    "next %.0fs", _ZERO_VERIFIED_WINDOW_SECS)
    return retry


async def _search_once(query: str, timeout_secs: int, response_limit: int,
                       on_wait=None) -> list[dict]:
    """One serialized, paced search. Holds the global search lock from the
    pacing wait through the response read, so searches never overlap and
    never start closer than ``SEARCH_MIN_INTERVAL_SECS`` apart.

    Lifecycle (empirically verified against the slskd/slskd:latest image):

    * Mid-search neither ``state(includeResponses=True)`` nor ``/responses``
      returns the accumulated peer responses — slskd holds them in memory
      until something forces a flush to the response collection.
    * Calling ``searches.stop(id=...)`` is the one path that triggers that
      flush: within ~200ms the search transitions to ``isComplete=True`` and
      ``/responses`` returns the full set. The ``Cancelled`` flag the slskd
      source sets in that path is cosmetic — responses are preserved.
    * We exit the polling loop as soon as the file count plateaus for 6s
      (peers stopped reporting) or slskd marks the search complete on its
      own, then call stop() to force the flush, then read ``/responses``.
    * **No global stale-search cleanup.** A previous version of this code
      called ``_cleanup_stale_searches`` at the start of each new search,
      which deleted other in-flight searches' completed siblings — racing
      with the search that just finished and getting it 404'd before the
      caller could read its responses. Each search now only deletes itself.
    """
    client = _get_client()

    async with _search_lock:
        state = await _start_search(client, query, timeout_secs, response_limit,
                                    on_wait=on_wait)

        search_id = state["id"]
        logger.info("Search started: id=%s query=%r", search_id, query)

        # Poll for stability or natural completion.
        start = time.monotonic()
        last_count = -1
        stable_since: float | None = None
        file_count = 0
        while time.monotonic() - start < timeout_secs:
            await asyncio.sleep(0.5)
            try:
                state = await asyncio.to_thread(client.searches.state, id=search_id)
            except Exception:
                continue
            file_count = state.get("fileCount", 0)
            if state.get("isComplete"):
                break
            if file_count != last_count:
                last_count = file_count
                stable_since = time.monotonic()
            elif stable_since and (time.monotonic() - stable_since) > 6 and file_count > 0:
                break

        # Force a flush so /responses populates. stop() is the only API that
        # does this for our slskd version.
        with contextlib.suppress(Exception):
            await asyncio.to_thread(client.searches.stop, id=search_id)
        # Brief wait for slskd to mark complete and persist responses.
        for _ in range(8):
            await asyncio.sleep(0.25)
            try:
                state = await asyncio.to_thread(client.searches.state, id=search_id)
            except Exception:
                break
            if state.get("isComplete"):
                break

        responses: list[dict] = []
        with contextlib.suppress(Exception):
            responses = await asyncio.to_thread(
                client.searches.search_responses, id=search_id
            ) or []

        logger.info("Search done: %d files / %d peers", file_count, len(responses))

        with contextlib.suppress(Exception):
            await asyncio.to_thread(client.searches.delete, id=search_id)

        return responses


# --- parse -------------------------------------------------------------------

def _flatten(responses: list[dict], lossless_only: bool = True) -> list[SearchResult]:
    """Convert slskd peer responses into flat SearchResult list, audio-extensions only."""
    allowed = LOSSLESS_EXTS if lossless_only else AUDIO_EXTS
    out: list[SearchResult] = []
    for resp in responses:
        username = resp.get("username", "")
        free = bool(resp.get("hasFreeUploadSlot", False))
        speed = int(resp.get("uploadSpeed", 0) or 0)
        queue = int(resp.get("queueLength", 0) or 0)
        for f in resp.get("files", []):
            fname: str = f.get("filename", "") or ""
            if not fname:
                continue
            ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
            if ext not in allowed:
                continue
            size = int(f.get("size", 0) or 0)
            if MAX_FILE_BYTES and size > MAX_FILE_BYTES:
                continue
            out.append(SearchResult(
                username=username,
                filename=fname,
                size=size,
                bit_rate=f.get("bitRate"),
                bit_depth=f.get("bitDepth"),
                sample_rate=f.get("sampleRate"),
                length=f.get("length"),
                has_free_slot=free,
                upload_speed=speed,
                queue_length=queue,
            ))
    return out


def parse_files(responses: list[dict], lossless_only: bool = True) -> list[SearchResult]:
    """Public: flatten search responses to SearchResult list with audio-ext filter."""
    return _flatten(responses, lossless_only=lossless_only)


def group_by_folder(results: list[SearchResult]) -> list[PeerFolder]:
    """Group results into per-(user, directory) folders for album-level matching."""
    bucket: dict[tuple[str, str], PeerFolder] = {}
    for r in results:
        key = (r.username, r.directory)
        if key not in bucket:
            bucket[key] = PeerFolder(
                username=r.username,
                directory=r.directory,
                has_free_slot=r.has_free_slot,
                upload_speed=r.upload_speed,
                queue_length=r.queue_length,
            )
        bucket[key].files.append(r)
    return list(bucket.values())


# --- enqueue + monitor ------------------------------------------------------

async def enqueue(username: str, files: list[SearchResult]) -> bool:
    """Queue files for download from a single peer. Returns True on success."""
    client = _get_client()
    payload = [{"filename": f.filename, "size": f.size} for f in files]
    try:
        await asyncio.to_thread(client.transfers.enqueue, username=username, files=payload)
        logger.debug("Enqueued %d file(s) from %s", len(files), username)
        return True
    except Exception as e:
        logger.warning("Failed to enqueue from %s: %s", username, e)
        return False


def _flatten_downloads(raw: list[dict]) -> list[dict]:
    """slskd returns nested [{username, directories: [{directory, files: [...]}]}].
    Flatten to a list of file dicts each with username injected."""
    out = []
    for entry in raw or []:
        u = entry.get("username", "")
        for d in entry.get("directories", []) or []:
            for fe in d.get("files", []) or []:
                fe = dict(fe)
                fe["username"] = u
                out.append(fe)
    return out


async def get_downloads(username: str | None = None) -> list[dict]:
    client = _get_client()
    try:
        if username:
            raw = await asyncio.to_thread(client.transfers.get_downloads, username=username)
            # single-user response is also nested under directories
            raw = [raw] if raw else []
        else:
            raw = await asyncio.to_thread(client.transfers.get_all_downloads)
    except Exception as e:
        logger.debug("get_downloads failed: %s", e)
        return []
    return _flatten_downloads(raw)


def _state_is_complete(state: str) -> bool:
    s = (state or "").lower()
    return "completed" in s and "succeeded" in s


def _state_is_failed(state: str) -> bool:
    s = (state or "").lower()
    if not s:
        return False
    if "completed" in s and "succeeded" in s:
        return False
    return any(k in s for k in ("errored", "rejected", "timedout", "cancelled", "failed"))


def _state_is_terminal(state: str) -> bool:
    return _state_is_complete(state) or _state_is_failed(state)


async def get_active_download_state(username: str, filename: str) -> str | None:
    """State of a live (queued or in-progress) download of this exact remote
    file, or None. Lets callers attach to transfers that survived a bot
    restart instead of re-enqueueing them — slskd rejects duplicate enqueues
    of an active transfer. Terminal history rows are ignored.
    """
    for row in await get_downloads(username):
        state = row.get("state", "") or ""
        if row.get("filename") == filename and not _state_is_terminal(state):
            return state or "Queued"
    return None


_QUEUE_POSITION_INTERVAL_SECS = 30.0
_QUEUE_HEARTBEAT_SECS = 5.0
# A transfer that has left the queue but moved no bytes for this long is
# given up on, so the caller moves to the next peer instead of holding the
# slot until the per-attempt timeout (15 min by default). 0 disables it.
# Waiting in a peer's queue never counts — that stays with the timeout.
TRANSFER_STALL_SECS = int(os.environ.get("SLSKD_STALL_SECS", "120"))
STALLED_STATE = "Stalled, ClientSide"


async def _get_queue_position(username: str, transfer_id: str) -> int | None:
    """Best-effort remote queue position; never part of transfer correctness.

    The SDK client owns the bounded HTTP timeout.  Keep this coroutine alive
    until that call actually returns so one slow lookup cannot be abandoned
    and replaced by another while its worker thread is still occupied.
    """
    client = _get_client()
    try:
        value = await asyncio.to_thread(
            client.transfers.get_queue_position,
            username=username,
            id=transfer_id,
        )
        position = int(value)
        return position if position > 0 else None
    except Exception:
        return None


async def wait_for_files(
    username: str,
    target_filenames: list[str],
    timeout_secs: int = 600,
    poll_interval: float = 2.0,
    progress_cb=None,
    state_cb=None,
    stall_secs: int | None = None,
) -> dict[str, str]:
    """Poll slskd until each target filename reports completed or failed.

    ``progress_cb`` is called as ``await cb(filename, pct, state, speed_bps,
    bytes_transferred, size)`` whenever any of the visible fields change.
    ``state_cb`` is called as ``await cb(filename, state, queue_position,
    queued_seconds)`` on state changes and while remotely queued.

    Returns ``{filename: state}`` for every requested file. ``state`` is
    "Completed, Succeeded" on success or whatever slskd reports otherwise —
    or ``STALLED_STATE`` when a started transfer moved no bytes for
    ``stall_secs`` (default ``TRANSFER_STALL_SECS``; 0 disables the check).
    """
    if stall_secs is None:
        stall_secs = TRANSFER_STALL_SECS
    pending = set(target_filenames)
    states: dict[str, str] = {}
    start = time.monotonic()
    last_progress: dict[str, tuple] = {}
    last_state: dict[str, str] = {}
    last_state_notice: dict[str, float] = {}
    queue_since: dict[str, float] = {}
    queue_positions: dict[str, int | None] = {}
    last_lookup: dict[str, float] = {}
    position_tasks: dict[str, asyncio.Task] = {}
    best_bytes: dict[str, int] = {}
    last_gain: dict[str, float] = {}

    try:
        while pending and (time.monotonic() - start) < timeout_secs:
            rows = await get_downloads(username)
            for row in rows:
                fname = row.get("filename", "")
                if fname not in pending:
                    continue
                now = time.monotonic()
                state = row.get("state", "") or ""
                pct = float(row.get("percentComplete", 0) or 0)
                speed = int(row.get("averageSpeed", 0) or 0)
                bytes_done = int(row.get("bytesTransferred", 0) or 0)
                size = int(row.get("size", 0) or 0)
                visible = (pct, state, speed, bytes_done, size)
                if progress_cb and visible != last_progress.get(fname):
                    last_progress[fname] = visible
                    with contextlib.suppress(Exception):
                        await progress_cb(fname, pct, state, speed, bytes_done, size)

                old_state = last_state.get(fname)
                state_changed = state != old_state
                if state_changed:
                    logger.info("Transfer state changed for %s from %s: %s -> %s",
                                fname, username, old_state or "unseen", state or "unknown")
                    last_state[fname] = state

                remotely_queued = "queued" in state.lower() and "remotely" in state.lower()
                position_changed = False
                task = position_tasks.get(fname)
                if task is not None and task.done():
                    position_tasks.pop(fname, None)
                    position = task.result()
                    if position != queue_positions.get(fname):
                        queue_positions[fname] = position
                        position_changed = True
                        if position is not None:
                            logger.info("Remote queue position for %s from %s: %d",
                                        fname, username, position)

                if remotely_queued:
                    queue_since.setdefault(fname, now)
                    transfer_id = row.get("id")
                    if (transfer_id and fname not in position_tasks and
                            now - last_lookup.get(fname, float("-inf")) >=
                            _QUEUE_POSITION_INTERVAL_SECS):
                        last_lookup[fname] = now
                        position_tasks[fname] = asyncio.create_task(
                            _get_queue_position(username, transfer_id))
                    heartbeat = now - last_state_notice.get(fname, float("-inf")) >= \
                        _QUEUE_HEARTBEAT_SECS
                    if state_cb and (state_changed or position_changed or heartbeat):
                        last_state_notice[fname] = now
                        with contextlib.suppress(Exception):
                            await state_cb(fname, state, queue_positions.get(fname),
                                           now - queue_since[fname])
                else:
                    queue_since.pop(fname, None)
                    queue_positions.pop(fname, None)
                    if state_cb and state_changed:
                        last_state_notice[fname] = now
                        with contextlib.suppress(Exception):
                            await state_cb(fname, state, None, 0.0)

                if _state_is_complete(state) or _state_is_failed(state):
                    states[fname] = state
                    pending.discard(fname)
                    continue

                # Stall guard: only once the peer has started sending. The
                # clock restarts whenever the byte count grows, so a slow but
                # moving transfer is never cut off.
                if not stall_secs or "queued" in state.lower():
                    last_gain.pop(fname, None)
                elif fname not in last_gain or bytes_done > best_bytes[fname]:
                    best_bytes[fname] = bytes_done
                    last_gain[fname] = now
                elif now - last_gain[fname] >= stall_secs:
                    logger.info("Transfer of %s from %s stalled: no bytes for %ds "
                                "at %.0f%% — giving up on this peer",
                                fname, username, stall_secs, pct)
                    states[fname] = STALLED_STATE
                    pending.discard(fname)
            await asyncio.sleep(poll_interval)
    finally:
        # A queue-position request may still be inside the SDK's bounded HTTP
        # call.  Do not cancel/replace it: let the task retain the worker until
        # the real request finishes, consuming its result best-effort.
        for task in position_tasks.values():
            if task.done():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    task.result()
            else:
                task.add_done_callback(
                    lambda done: done.exception() if not done.cancelled() else None)

    # Anything still pending at timeout is reported as TimedOut.
    for fname in pending:
        state = last_state.get(fname, "")
        if "queued" in state.lower() and "remotely" in state.lower():
            states[fname] = "TimedOut, ClientSide, QueuedRemotely"
        else:
            states[fname] = "TimedOut, ClientSide, Transfer"
    return states


async def cancel_download(username: str, filename: str, remove: bool = True) -> None:
    """Cancel a queued/in-progress download and optionally remove it from history.

    slskd's cancel endpoint keys on the transfer GUID, not the filename (the id
    is interpolated straight into the path). Passing the filename always 404s,
    which used to be swallowed silently — so stalled transfers were never
    actually cancelled and kept eating bandwidth + staging disk. Resolve the
    live transfer's id first, and surface a real failure.
    """
    client = _get_client()
    transfer_id = None
    for row in await get_downloads(username):
        if row.get("filename") == filename:
            transfer_id = row.get("id")
            break
    if not transfer_id:
        logger.debug("cancel_download: no live transfer for %s / %s", username, filename)
        return
    try:
        await asyncio.to_thread(
            client.transfers.cancel_download,
            username=username, id=transfer_id, remove=remove,
        )
    except Exception as e:
        logger.warning("cancel_download failed for %s (%s): %s", filename, transfer_id, e)


async def remove_completed_downloads() -> None:
    """Prune terminal rows from slskd's download history. Left unchecked they
    accumulate forever and can shadow a re-enqueue of the same filename in
    wait_for_files (a stale 'Completed, Errored' row resolves the new wait
    instantly and wrongly). Call after each album."""
    client = _get_client()
    try:
        await asyncio.to_thread(client.transfers.remove_completed_downloads)
    except Exception as e:
        logger.debug("remove_completed_downloads failed: %s", e)


# --- private messages -------------------------------------------------------

async def get_conversations(*, include_inactive: bool = False) -> list[dict]:
    """Return active Soulseek private conversations from slskd, with messages.

    slskd's ``GET /conversations`` returns conversation summaries without
    embedded ``messages`` (confirmed on slskd 0.26.2). For any summary lacking
    messages, fetch the per-conversation payload via
    ``conversations.get(username, includeMessages=True)``.
    """
    client = _get_client()
    raw = await asyncio.to_thread(
        client.conversations.get_all,
        includeInactive=include_inactive,
    )
    enriched: list[dict] = []
    for conv in raw or []:
        if not isinstance(conv, dict):
            continue
        username = str(conv.get("username") or "").strip()
        if username and not conv.get("messages"):
            try:
                detail = await asyncio.to_thread(
                    client.conversations.get,
                    username,
                    includeMessages=True,
                )
                if isinstance(detail, dict):
                    detail = dict(detail)
                    detail.setdefault("username", username)
                    enriched.append(detail)
                    continue
            except Exception as e:
                logger.warning("Failed to fetch conversation messages for %s: %s", username, e)
        enriched.append(conv)
    return enriched


async def send_private_message(username: str, message: str) -> bool:
    """Send a Soulseek private message to ``username`` via slskd."""
    client = _get_client()
    result = await asyncio.to_thread(client.conversations.send, username, message)
    return bool(result)


async def acknowledge_message(username: str, message_id) -> bool:
    """Best-effort mark an incoming Soulseek PM as acknowledged."""
    client = _get_client()
    try:
        return bool(await asyncio.to_thread(client.conversations.acknowledge, username, message_id))
    except Exception as e:
        logger.debug("acknowledge_message failed for %s/%s: %s", username, message_id, e)
        return False


def search_cooldown_remaining() -> float:
    """Seconds left until the next Soulseek search may start, or 0.0 when clear."""
    return max(0.0, _next_search_start - time.monotonic())


# --- file location -----------------------------------------------------------

def _safe_username(username: str) -> str:
    """Constrain a peer-supplied username to chars safe for path joins.
    Stripping path separators alone isn't enough — a literal ``..`` survives
    the char filter and still resolves to the parent dir on join.
    """
    cleaned = _SAFE_USERNAME_RE.sub("_", username)[:128]
    cleaned = cleaned.lstrip(".")
    return cleaned or "_unknown"


def find_local_file(download_dir: str, username: str, remote_filename: str) -> str | None:
    """Locate the on-disk file slskd wrote for a completed transfer.

    slskd typically writes to ``<download_dir>/<username>/<remote_dir>/<basename>``,
    but it occasionally rewrites the directory part. We do a focused walk under
    the user dir first, then a broader scan as a last resort.
    """
    basename = remote_filename.rsplit("\\", 1)[-1] if "\\" in remote_filename \
               else remote_filename.rsplit("/", 1)[-1]

    user_dir = os.path.join(download_dir, _safe_username(username))
    if os.path.isdir(user_dir):
        for root, _, files in os.walk(user_dir):
            if basename in files:
                return os.path.join(root, basename)

    if os.path.isdir(download_dir):
        for root, _, files in os.walk(download_dir):
            if basename in files:
                return os.path.join(root, basename)

    return None
