"""Album-level 1-to-1 matching of staged upload audio files to release tracks.

Library deduplication (``library.files._find_existing_track``) intentionally
stays strict so distinct recordings are not silently dropped as duplicates.
Staged local uploads are different: the release has already been identified,
and untagged or third-party rips frequently omit streaming-service suffixes
such as ``(Remastered 2001)``, ``(Remix/Remastered 2003)``, or ``(Mono)``.

Matching runs in three 1-to-1 passes (each staged file can bind to at most
one track):
  1. Exact / ISRC match via ``exact_finder`` (default ``_find_existing_track``).
  2. Edition-stripped base title match (preserving distinct recording types
     like Live/Demo/Acoustic/Instrumental), tie-broken by track/disc number
     and audio duration.
  3. Fuzzy base-title + track-number / duration match with safety guards
     against cross-edition misfiling.
"""

import os
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.mp4 import MP4, MP4FreeForm

from library.files import (
    AUDIO_EXTS,
    _find_existing_track,
    _guess_from_filename,
    _normalize_title,
)

# Parenthetical/dash edition markers safe to strip when comparing against a
# known release's tracklist. Keeps distinct recording markers separate below.
_EDITION_TOKEN_RE = re.compile(
    r"\b(?:"
    r"remaster(?:ed)?|remix|rmx|mono|stereo|mix|edit|version|ver|"
    r"single|album|bonus|deluxe|explicit|clean|reissue|anniversary|"
    r"expanded|special|original|lp|cd|digital|master(?:ed)?|"
    r"us|uk|eu|jp|radio|extended|19\d\d|20\d\d"
    r")\b",
    re.IGNORECASE,
)

# Distinct recording variants that should not cross-match with studio versions
# in the base-title or fuzzy passes.
_DISTINCT_VARIANT_RE = re.compile(
    r"\b(?:"
    r"live|demo|acoustic|unplugged|instrumental|karaoke|"
    r"a\s*cappella|acapella|commentary|spoken|interview"
    r")\b",
    re.IGNORECASE,
)

_TRAILING_PARENS_RE = re.compile(r"\s*\(([^()]*)\)\s*$")
_TRAILING_DASH_RE = re.compile(r"\s+-\s+([^-]+)$")
_DISC_DIR_RE = re.compile(r"^(?:disc|disk|cd)\s*0*(\d+)$", re.IGNORECASE)
_DISC_FNAME_RE = re.compile(r"^(\d+)-\d{1,3}(?:[\s._-]|$)")


def _ascii_fold(text: str) -> str:
    nf = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nf if not unicodedata.combining(c))


def _variant_tags(title: str) -> frozenset[str]:
    norm = _ascii_fold(_normalize_title(title))
    found = set()
    for m in _DISTINCT_VARIANT_RE.finditer(norm):
        tok = re.sub(r"\s+", "", m.group(0).lower())
        if tok == "unplugged":
            tok = "acoustic"
        found.add(tok)
    return frozenset(found)


def _strip_edition_suffixes(title: str) -> str:
    """Strip trailing edition/remaster qualifiers from a normalized title."""
    t = _normalize_title(title)
    while True:
        m = _TRAILING_PARENS_RE.search(t)
        if m:
            inner = m.group(1)
            if _EDITION_TOKEN_RE.search(inner) and not _DISTINCT_VARIANT_RE.search(inner):
                candidate = t[: m.start()].strip()
                if candidate:
                    t = candidate
                    continue
        m = _TRAILING_DASH_RE.search(t)
        if m:
            tail = m.group(1)
            if _EDITION_TOKEN_RE.search(tail) and not _DISTINCT_VARIANT_RE.search(tail):
                candidate = t[: m.start()].strip()
                if candidate:
                    t = candidate
                    continue
        break
    return t


def _canonical_key(title: str) -> str:
    """Edition-stripped, punctuation-insensitive key for track comparison."""
    t = _ascii_fold(_strip_edition_suffixes(title)).lower()
    t = t.replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    t = re.sub(r"(?<=[a-z])\.(?=[a-z])", "", t)
    t = t.replace("'", "")
    t = re.sub(r"&", " and ", t)
    t = re.sub(r"[^a-z0-9\u0400-\u04ff\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _parse_int(val: str) -> int:
    m = re.match(r"0*(\d+)", (val or "").strip())
    return int(m.group(1)) if m else 0


def _guess_disc_from_path(path: str) -> int:
    fname = os.path.basename(path)
    m = _DISC_FNAME_RE.match(fname)
    if m:
        return int(m.group(1))
    parent = os.path.basename(os.path.dirname(path))
    m = _DISC_DIR_RE.match(parent)
    if m:
        return int(m.group(1))
    return 0


@dataclass(frozen=True)
class StagedFile:
    path: str
    isrc: str
    disc_num: int
    track_num: int
    duration: float | None
    base_keys: frozenset[str]
    variants: frozenset[str]


def _inspect_staged_file(path: str) -> StagedFile:
    fname = os.path.basename(path)
    ext = os.path.splitext(fname)[1].lower()
    file_isrc = ""
    disc_num = 0
    track_num = 0
    raw_title = ""
    duration: float | None = None

    try:
        if ext == ".flac":
            af = FLAC(path)
            file_isrc = next(iter(af.get("isrc") or []), "").upper()
            track_num = _parse_int(next(iter(af.get("tracknumber") or [""]), ""))
            disc_num = _parse_int(next(iter(af.get("discnumber") or [""]), ""))
            raw_title = next(iter(af.get("title") or [""]), "").strip()
            duration = getattr(getattr(af, "info", None), "length", None)
        elif ext == ".m4a":
            af = MP4(path)
            raw_isrc = af.get("----:com.apple.iTunes:ISRC", [b""])
            if raw_isrc:
                v = raw_isrc[0]
                file_isrc = (
                    v.decode("utf-8", errors="ignore")
                    if isinstance(v, (bytes, MP4FreeForm))
                    else str(v)
                ).upper()
            trkn = af.get("trkn", [(0, 0)])
            track_num = int(trkn[0][0]) if trkn else 0
            disk = af.get("disk", [(0, 0)])
            disc_num = int(disk[0][0]) if disk else 0
            nam = af.get("\xa9nam", [""])
            raw_title = (nam[0] if nam else "").strip()
            duration = getattr(getattr(af, "info", None), "length", None)
        else:
            af = MutagenFile(path, easy=True)
            if af is not None:
                file_isrc = next(iter(af.get("isrc") or []), "").upper()
                track_num = _parse_int(next(iter(af.get("tracknumber") or [""]), ""))
                disc_num = _parse_int(next(iter(af.get("discnumber") or [""]), ""))
                raw_title = next(iter(af.get("title") or [""]), "").strip()
                duration = getattr(getattr(af, "info", None), "length", None)
    except Exception:
        pass

    fname_num_str, fname_titles = _guess_from_filename(fname)
    if not track_num:
        track_num = _parse_int(fname_num_str)
    if not disc_num:
        disc_num = _guess_disc_from_path(path)

    raw_candidates = [raw_title] if raw_title else list(fname_titles)
    base_keys = frozenset(k for c in raw_candidates if (k := _canonical_key(c)))
    variants = _variant_tags(raw_title) if raw_title else _variant_tags(os.path.splitext(fname)[0])

    return StagedFile(
        path=path,
        isrc=file_isrc,
        disc_num=disc_num,
        track_num=track_num,
        duration=float(duration) if duration and duration > 0 else None,
        base_keys=base_keys,
        variants=variants,
    )


def _list_staged_audio(staging_dir: str) -> list[str]:
    return sorted(
        os.path.join(root, f)
        for root, _dirs, files in os.walk(staging_dir)
        for f in files
        if os.path.splitext(f)[1].lower() in AUDIO_EXTS
    )


def _title_similarity(track_key: str, file_keys: frozenset[str]) -> float:
    if not track_key or not file_keys:
        return 0.0
    best = 0.0
    for fk in file_keys:
        if fk == track_key:
            return 1.0
        ratio = SequenceMatcher(None, track_key, fk).ratio()
        shorter, longer = (track_key, fk) if len(track_key) <= len(fk) else (fk, track_key)
        if len(shorter) >= 4 and (longer.startswith(shorter + " ") or longer.endswith(" " + shorter)):
            ratio = max(ratio, 0.86)
        if ratio > best:
            best = ratio
    return best


def _duration_score(sf_dur: float | None, track_dur: int) -> tuple[float | None, float]:
    if sf_dur is None or track_dur <= 0:
        return None, 0.0
    diff = abs(sf_dur - track_dur)
    if diff <= 3.0:
        return diff, 30.0
    if diff <= 8.0:
        return diff, 15.0
    if diff <= 15.0:
        return diff, 5.0
    return diff, -25.0


def _assign_greedy(
    scored_pairs: list[tuple[float, int, str]],
    matched: dict[int, str],
    used_files: set[str],
) -> None:
    # Deterministic tie-break on (track index, path) after descending score.
    scored_pairs.sort(key=lambda item: (-item[0], item[1], item[2]))
    for _score, idx, path in scored_pairs:
        if idx in matched or path in used_files:
            continue
        matched[idx] = path
        used_files.add(path)


def match_staged_tracks(
    staging_dir: str,
    tracks: list[dict],
    *,
    exact_finder=_find_existing_track,
) -> dict[int, str]:
    """Return ``{track_index: staged_file_path}`` with 1-to-1 assignments."""
    matched: dict[int, str] = {}
    used_files: set[str] = set()

    if not tracks or not os.path.isdir(staging_dir):
        return matched

    subdirs = [root for root, _dirs, files in os.walk(staging_dir) if files]

    # Pass 1: exact / ISRC match (preserves _find_existing_track behavior).
    for idx, track in enumerate(tracks):
        for root in subdirs:
            hit = exact_finder(root, track)
            if hit and hit not in used_files:
                matched[idx] = hit
                used_files.add(hit)
                break

    if len(matched) == len(tracks):
        return matched

    all_staged = _list_staged_audio(staging_dir)
    remaining_paths = [p for p in all_staged if p not in used_files]
    if not remaining_paths:
        return matched

    staged = [_inspect_staged_file(p) for p in remaining_paths]
    multi_disc = any(int(t.get("discNumber", 1) or 1) > 1 for t in tracks)
    same_count = len(all_staged) == len(tracks)

    track_info = []
    for idx, track in enumerate(tracks):
        if idx in matched:
            continue
        title = track.get("title", "")
        track_info.append((
            idx,
            int(track.get("discNumber", 1) or 1),
            int(track.get("trackNumber", 0) or 0),
            int(track.get("duration", 0) or 0),
            _canonical_key(title),
            _variant_tags(title),
        ))

    # Pass 2: exact edition-stripped base title match (same variant class).
    pass2_pairs: list[tuple[float, int, str]] = []
    for idx, disc, num, dur, tkey, tvariants in track_info:
        if not tkey:
            continue
        for sf in staged:
            if tkey not in sf.base_keys:
                continue
            if tvariants != sf.variants:
                continue
            score = 100.0
            disc_ok = (not multi_disc) or sf.disc_num in (0, disc)
            if sf.track_num and sf.track_num == num and disc_ok:
                score += 40.0
            if multi_disc and sf.disc_num == disc:
                score += 10.0
            _diff, dscore = _duration_score(sf.duration, dur)
            score += dscore
            pass2_pairs.append((score, idx, sf.path))

    _assign_greedy(pass2_pairs, matched, used_files)

    if len(matched) == len(tracks) or len(used_files) == len(all_staged):
        return matched

    # Pass 3: fuzzy base title + track number / duration fallback.
    pass3_pairs: list[tuple[float, int, str]] = []
    for idx, disc, num, dur, tkey, tvariants in track_info:
        if idx in matched:
            continue
        for sf in staged:
            if sf.path in used_files:
                continue
            sim = _title_similarity(tkey, sf.base_keys)
            disc_ok = (not multi_disc) or sf.disc_num in (0, disc)
            num_match = bool(num and sf.track_num == num and disc_ok)
            dur_diff, dscore = _duration_score(sf.duration, dur)
            variants_ok = tvariants == sf.variants

            eligible = False
            if variants_ok and sim >= 0.85 and (dur_diff is None or dur_diff <= 15.0):
                eligible = True
            elif num_match and variants_ok and sim >= 0.60 and (dur_diff is None or dur_diff <= 15.0):
                eligible = True
            elif num_match and same_count and dur_diff is not None and dur_diff <= 3.0:
                eligible = True

            if eligible:
                score = sim * 50.0 + (30.0 if num_match else 0.0) + max(dscore, 0.0)
                pass3_pairs.append((score, idx, sf.path))

    _assign_greedy(pass3_pairs, matched, used_files)
    return matched
