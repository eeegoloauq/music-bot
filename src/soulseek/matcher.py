"""High-level matching: turn a Deezer album/track into the best slskd choice.

Two-stage strategy for albums:

  1. Album-folder search (``"Artist Album"``) — find a single peer who owns the
     whole album. One peer beats stitched-from-many: single connection, single
     queue position, consistent metadata.

  2. Per-track fallback — when no peer has the full album, iterate per track
     and pick the best match each time.

Single-track downloads skip stage 1 entirely.
"""

import logging
import re
import unicodedata

from soulseek import client as slskd
from soulseek.client import SearchResult
from soulseek.scorer import (
    ScoredTrack,
    ScoredFolder,
    score_track_results,
    score_folder_results,
)
from soulseek.selection import MATCH_FLOOR, is_acceptable_lossy, search_satisfied

logger = logging.getLogger(__name__)


def _make_emit(on_event):
    """Wrap an optional async event callback so UI failures can never break
    a search/match flow. See reporting.py for the event vocabulary."""
    async def _emit(**ev):
        if on_event is None:
            return
        try:
            await on_event(ev)
        except Exception:
            logger.debug("progress event dropped", exc_info=True)
    return _emit


def _ascii_fold(s: str) -> str:
    """Strip combining marks. Used to build fallback queries for peers who
    name files without diacritics. Slskd's text search is *case-insensitive
    but accent-sensitive* — so "racine carree" won't match "Racine carrée"
    in peer file indexes. We send the original first and the folded form as
    a fallback."""
    nf = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in nf if not unicodedata.combining(c))


_PARENS_VERSION = re.compile(
    r"\s*[\(\[](?:explicit|clean|deluxe|remaster(?:ed)?|expanded|anniversary|"
    r"special|bonus[^)\]]*|.*\bversion\b[^)\]]*)[\)\]]",
    re.IGNORECASE,
)


def _clean_query(text: str) -> str:
    """Strip noise that wouldn't help a Soulseek text search. Keeps diacritics —
    they're load-bearing for slskd's accent-sensitive index."""
    text = _PARENS_VERSION.sub("", text or "")
    # Drop punctuation slskd treats poorly; keep $ for stylized names like A$AP.
    text = re.sub(r"[\\/:*?\"<>|\[\]\(\)]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


_JUNK_RE = re.compile(r"[^\w\s'-]", re.UNICODE)


def _has_diacritics(s: str) -> bool:
    nf = unicodedata.normalize("NFKD", s or "")
    return any(unicodedata.combining(c) for c in nf)


def _junk_ratio(s: str) -> float:
    """Detect titles that are mostly emoji/symbol soup. Counts both punctuation
    junk (●▓⊠®©) AND characters outside the Latin/Cyrillic/CJK alphabets we
    expect from real album metadata. A ratio above 0.2 means the title is
    likely not what peers indexed it under — fall back to artist-only."""
    if not s:
        return 0.0
    bad = 0
    for c in s:
        if c.isspace() or c in "'-":
            continue
        if _JUNK_RE.match(c):
            bad += 1
            continue
        # Word char but in some random script (Telugu ఠ, Kannada ಠ, etc.)?
        # `\w` is too permissive; restrict to scripts that actual album
        # metadata uses.
        cat = unicodedata.name(c, "")
        if not any(s in cat for s in ("LATIN", "CYRILLIC", "DIGIT", "CJK", "HIRAGANA", "KATAKANA", "HANGUL", "GREEK", "ARABIC", "HEBREW")):
            bad += 1
    return bad / max(len(s), 1)


def _token_rescue(s: str) -> str:
    """Pull only the longer ASCII alphanumeric tokens out of a noisy title.
    For input like ``ఠ:g()((⊠tt●)..E.leC(t)®▓N⑄iఠ..mಠUS1`` returns
    ``leC mUS1`` — fragments that may overlap with how peers tagged the
    canonical name."""
    return " ".join(re.findall(r"[A-Za-z0-9]{3,}", s or ""))


def _build_album_queries(artist: str, album: str) -> tuple[str | None, list[str]]:
    """Returns (primary, fallbacks). The primary query is the cleaned
    ``"Artist Title"``; the fallbacks list only fires when the primary
    underperforms (see ``find_album`` escalation gate). Each fallback
    targets a specific failure mode rather than blanket-doubling load."""
    a = _clean_query(artist)
    b = _clean_query(album)

    if a and b:
        primary = f"{a} {b}"
    elif b:
        primary = b
    elif a:
        primary = a
    else:
        return None, []

    fallbacks: list[str] = []
    # Title-only — catches OSTs / compilations where the peer tagged a
    # different artist than Deezer.
    if a and b and a.lower() != b.lower():
        fallbacks.append(b)
    # ASCII-fold — for peers whose filenames lack diacritics.
    if _has_diacritics(primary):
        fallbacks.append(_ascii_fold(primary))
        if a and b and a.lower() != b.lower():
            fallbacks.append(_ascii_fold(b))
    # Garbage-symbol rescue — title is mostly noise, keep just the
    # longest ASCII fragments + artist alone as a last-resort sweep.
    if b and _junk_ratio(b) > 0.2:
        rescued = _token_rescue(b)
        if a and rescued:
            fallbacks.append(f"{a} {rescued}")
        if a:
            fallbacks.append(a)

    return primary, _dedup_lower([primary] + fallbacks)[1:]


def _build_track_queries(artist: str, title: str) -> tuple[str | None, list[str]]:
    a = _clean_query(artist)
    t = _clean_query(title)

    if a and t:
        primary = f"{a} {t}"
    elif t:
        primary = t
    elif a:
        primary = a
    else:
        return None, []

    fallbacks: list[str] = []
    if a and t:
        fallbacks.append(t)
    if _has_diacritics(primary):
        fallbacks.append(_ascii_fold(primary))
        if a and t:
            fallbacks.append(_ascii_fold(t))

    return primary, _dedup_lower([primary] + fallbacks)[1:]


def _dedup_lower(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for q in items:
        ql = q.lower()
        if not q or ql in seen:
            continue
        seen.add(ql)
        out.append(q)
    return out


# --- album matching ---------------------------------------------------------

def _merge_folder(known: slskd.PeerFolder, new: slskd.PeerFolder) -> None:
    """Union two sightings of the same peer folder.

    Soulseek matches search terms against *full paths*, so different queries
    legitimately surface different subsets of one folder (a title-only
    fallback can match files whose basenames lack the artist). The first
    sighting is rarely the complete one — union the file lists, and let the
    newer response's queue/slot stats win (they're fresher).
    """
    seen = {f.filename.lower() for f in known.files}
    known.files.extend(f for f in new.files if f.filename.lower() not in seen)
    known.has_free_slot = new.has_free_slot
    known.upload_speed = new.upload_speed
    known.queue_length = new.queue_length


async def find_album(
    album_meta: dict,
    duration_tolerance: int = 5,
    on_event=None,
) -> tuple[ScoredFolder | None, list[ScoredFolder], list[SearchResult]]:
    """Search for a peer-folder that holds the whole album. Returns
    ``(best, alternatives, pool)`` — best is the highest-scored folder
    regardless of coverage; the downloader applies its own coverage threshold
    to decide whether to use it whole, partial, or fall back to per-track.
    ``pool`` is every lossless file the album queries surfaced — the
    downloader reuses it to match leftover tracks without new searches."""
    artist = album_meta.get("artist", "")
    title = album_meta.get("title", "")
    tracks = album_meta.get("tracks", [])
    track_durations = [int(t.get("duration", 0) or 0) for t in tracks]
    track_titles = [t.get("title", "") for t in tracks]

    primary, fallbacks = _build_album_queries(artist, title)
    if not primary:
        return None, [], []

    emit = _make_emit(on_event)

    async def _on_wait(secs: float) -> None:
        await emit(t="search_wait", secs=secs)

    all_folders: dict[tuple[str, str], slskd.PeerFolder] = {}

    async def _run_query(q: str) -> None:
        await emit(t="search", query=q)
        responses = await slskd.search(q, timeout_secs=20, response_limit=200,
                                       on_wait=_on_wait)
        results = slskd.parse_files(responses, lossless_only=True)
        await emit(t="search_done", query=q, files=len(results),
                   peers=len(responses))
        for f in slskd.group_by_folder(results):
            known = all_folders.get((f.username, f.directory))
            if known is None:
                all_folders[(f.username, f.directory)] = f
            else:
                _merge_folder(known, f)

    def _rescore() -> list[ScoredFolder]:
        if not all_folders:
            return []
        return score_folder_results(
            list(all_folders.values()),
            track_durations=track_durations,
            track_titles=track_titles,
            album_artist=artist,
            album_title=title,
            duration_tolerance=duration_tolerance,
        )

    # One query at a time (the client serializes + paces searches globally),
    # stopping at the first complete-coverage folder — most popular albums
    # resolve on the primary alone and never burn a fallback search. The
    # fallbacks target specific failure modes (title-only / ASCII-fold /
    # junk-symbol rescue).
    scored: list[ScoredFolder] = []
    for q in (primary, *fallbacks):
        try:
            await _run_query(q)
        except slskd.SearchError as e:
            # With nothing gathered there's no honest "no match" to report —
            # surface the real reason. With partial results, matching on what
            # we have beats hammering a throttled server with more queries.
            if not all_folders:
                raise
            logger.warning("Album query %r failed (%s) — matching with "
                           "results gathered so far", q, e)
            break
        scored = _rescore()
        if scored and scored[0].missing_count == 0:
            break

    pool = [f for folder in all_folders.values() for f in folder.files]
    if not scored:
        return None, [], pool

    # Always return the best folder candidate. The downloader's coverage
    # threshold decides whether to use it whole, partial+gap-fill, or skip
    # it entirely — keeping that policy in one place.
    return scored[0], scored[1:6], pool


# --- per-track matching ----------------------------------------------------

async def find_track(
    track_meta: dict,
    album_artist: str | None = None,
    duration_tolerance: int = 5,
    accept_lossy: bool = False,
    preseed: list[SearchResult] | None = None,
    allow_search: bool = True,
    exclude: set[tuple[str, str]] | None = None,
    on_event=None,
    diag: dict | None = None,
) -> tuple[ScoredTrack | None, list[ScoredTrack]]:
    """Search and score for a single track. Returns ``(auto_pick, alternatives)``.

    ``auto_pick`` is filled in when the top candidate satisfies the search
    (see ``selection.search_satisfied``); otherwise the caller can use the
    ``alternatives`` list (already filtered to the identity floor & sorted).

    ``accept_lossy`` (mp3-fallback path): instead of FLAC-only, search for
    mp3≥256kbps + m4a, score them with a flat 5pt quality reward. Used after
    a FLAC search came up empty and the user has explicitly opted in.

    ``preseed``: results already fetched by earlier searches (the album-query
    pool). Scored before any new search — a confident hit there costs zero
    searches, and the rest still enriches the candidate list for peer retries.

    ``allow_search=False`` matches against ``preseed`` only — used once
    searching has proven throttled/broken, so remaining tracks can still be
    filled from the pool without touching the network.

    ``exclude``: ``(username, filename)`` pairs that already failed a transfer.
    They are dropped before scoring, so a pool hit on a peer that just
    rejected us can't count as a confident pick and skip the fresh search.

    ``diag`` (optional caller-owned dict) collects what the searches actually
    surfaced — ``files_seen`` / ``usable_seen`` / ``lossy_dropped`` /
    ``best_lossy_label`` — so an empty return can be reported honestly
    ("only lossy copies found (mp3 320 kbps)") instead of a blanket
    "no match".
    """
    artist = track_meta.get("artist", "") or album_artist or ""
    title = track_meta.get("title", "")
    duration = int(track_meta.get("duration", 0) or 0)

    primary, fallbacks = _build_track_queries(artist, title)
    if not primary:
        return None, []

    emit = _make_emit(on_event)

    async def _on_wait(secs: float) -> None:
        await emit(t="search_wait", secs=secs)

    if diag is None:
        diag = {}
    diag.setdefault("files_seen", 0)
    diag.setdefault("usable_seen", 0)
    diag.setdefault("lossy_dropped", 0)
    diag.setdefault("_best_lossy_kbps", 0)
    diag.setdefault("best_lossy_label", None)

    def _note_dropped_lossy(r: SearchResult) -> None:
        diag["lossy_dropped"] += 1
        if r.extension == "mp3":
            kbps = r.bit_rate or 0
            if kbps >= diag["_best_lossy_kbps"]:
                diag["_best_lossy_kbps"] = kbps
                diag["best_lossy_label"] = f"mp3 {kbps} kbps" if kbps else "mp3"
        elif not diag["best_lossy_label"]:
            diag["best_lossy_label"] = r.extension

    seen_files: set[tuple[str, str]] = set()
    pooled: list[SearchResult] = []

    def _absorb(results: list[SearchResult]) -> None:
        for r in results:
            diag["files_seen"] += 1
            usable = is_acceptable_lossy(r) if accept_lossy else r.is_lossless
            if not usable:
                if not r.is_lossless:
                    _note_dropped_lossy(r)
                continue
            if exclude and (r.username, r.filename) in exclude:
                continue
            key = (r.username, r.filename.lower())
            if key in seen_files:
                continue
            seen_files.add(key)
            pooled.append(r)
            diag["usable_seen"] += 1

    async def _run(q: str) -> None:
        await emit(t="search", query=q)
        responses = await slskd.search(q, timeout_secs=18, response_limit=180,
                                       on_wait=_on_wait)
        files = slskd.parse_files(responses, lossless_only=False)
        await emit(t="search_done", query=q, files=len(files),
                   peers=len(responses))
        _absorb(files)

    def _scored() -> list[ScoredTrack]:
        return score_track_results(
            pooled,
            track_artist=artist,
            track_title=title,
            track_duration=duration,
            duration_tolerance=duration_tolerance,
        )

    # Tier 0 — reuse what earlier searches already fetched. A confident pick
    # here means this track never touches the network again.
    if preseed:
        _absorb(preseed)
        scored = _scored()
        if scored and search_satisfied(scored[0]):
            return scored[0], scored[1:5]

    if allow_search:
        # Tier 1 — primary alone. Stop here if we already have a confident pick.
        try:
            await _run(primary)
        except slskd.SearchError:
            if not pooled:
                raise  # nothing to fall back on — let the caller see the reason
            fallbacks = []  # don't hammer a struggling server with more queries
        scored = _scored()
        if scored and search_satisfied(scored[0]):
            return scored[0], scored[1:5]

        # Tier 2 — fallbacks (title-only, ASCII-fold) sequentially with early exit.
        for q in fallbacks:
            try:
                await _run(q)
            except slskd.SearchError:
                break  # score whatever we've gathered
            if len(pooled) >= 60:
                break  # diminishing returns
            scored = _scored()
            if scored and search_satisfied(scored[0]):
                break

    scored = _scored()
    if not scored:
        return None, []

    best = scored[0]
    if search_satisfied(best):
        return best, scored[1:5]
    if best.match_score >= MATCH_FLOOR:
        return None, scored[:5]
    return None, []
