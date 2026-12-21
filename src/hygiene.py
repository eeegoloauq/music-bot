"""Semi-automatic library hygiene audit (read-only scan + explicit safe fixes).

Detects:
  1. ``artist_split`` — case/whitespace splits in ``albumartist`` across albums.
  2. ``albumartist_sep`` — broken ``albumartist`` separators (``feat.``, `` / ``, messy ``;``).
  3. ``missing_art`` — album folders with neither sidecar nor embedded artwork.
  4. ``orphan_dir`` — empty or audioless folders under ``MUSIC_DIR``.

All tag and artwork fixes follow ``docs/volume-permissions.md`` (content-only
temporary copies via ``library.writing``, write-access/ACL/hard-link checks,
atomic ``os.replace``, exclusive ``new_library_file`` for new ``cover.jpg``,
and undo snapshots via ``undo.py``).
"""

import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import logging
import os
import re
import shutil
from types import SimpleNamespace

import aiohttp
from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4

import config
from library.files import AUDIO_EXTS, TAGGED_AUDIO_EXTS, _DEEZER_ID_RE, _cover_url, list_audio_files
from library.tagger import inspect_selected_tags, write_selected_tags
from library.writing import library_temporary, new_library_file
import metadata
from metadata import deezer
import navidrome_index
import store
import undo

logger = logging.getLogger(__name__)

_ARTWORK_NAMES = frozenset({
    "cover.jpg", "cover.jpeg", "cover.png",
    "folder.jpg", "folder.jpeg", "folder.png",
    "front.jpg", "front.jpeg", "front.png",
})

# Only known album sidecars (not playlists or arbitrary user files) are safe to
# remove along with an audioless release folder.
_SAFE_ORPHAN_LEFTOVER_EXTS = frozenset({
    ".jpg", ".jpeg", ".png", ".webp", ".lrc", ".txt", ".nfo", ".cue", ".log",
    ".db", ".ini", ".url",
})


def _is_safe_orphan_dir(folder: str, root_dir: str) -> bool:
    """Return True only when folder has no audio, no files sitting directly
    in a top-level MUSIC_DIR folder (e.g. _Playlists or screenshots),
    and no non-sidecar files anywhere inside."""
    if list_audio_files(folder):
        return False
    root = os.path.realpath(root_dir)
    for cur, _dirs, files in os.walk(folder):
        if not files:
            continue
        rel = os.path.relpath(os.path.realpath(cur), root)
        if os.sep not in rel:
            return False
        for name in files:
            if os.path.splitext(name)[1].lower() not in _SAFE_ORPHAN_LEFTOVER_EXTS:
                return False
    return True

_FEAT_SEP_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.+$", re.IGNORECASE)
_SLASH_SEP_RE = re.compile(r"\s+/\s+")
_MESSY_SEMI_RE = re.compile(r"(?:\s+;\s*|;(?!\s))")


@dataclass
class HygieneIssue:
    key: str
    kind: str  # artist_split | albumartist_sep | missing_art | orphan_dir
    title: str
    detail: str
    folders: list[str] = field(default_factory=list)
    target_value: str = ""
    artist: str = ""
    album: str = ""
    deezer_album_id: str | None = None


@dataclass
class HygieneFixResult:
    ok: bool
    summary: str
    files_changed: int = 0
    folders_removed: int = 0
    snapshot_id: str | None = None
    failed: list[tuple[str, str]] = field(default_factory=list)


def _safe_under_music_dir(path: str, root_dir: str) -> bool:
    if not path or not root_dir:
        return False
    root = os.path.realpath(root_dir)
    cand = os.path.realpath(path)
    try:
        return os.path.commonpath([root, cand]) == root and cand != root
    except ValueError:
        return False


def _read_album_tags(filepath: str) -> tuple[str, str, str | None, bool]:
    """Return ``(albumartist, album, deezer_album_id, has_embedded_art)`` in a single open."""
    ext = os.path.splitext(filepath)[1].lower()
    albumartist = ""
    album = ""
    comment = ""
    has_art = False
    try:
        if ext == ".mp3":
            id3 = ID3(filepath)
            tpe2 = id3.get("TPE2")
            talb = id3.get("TALB")
            albumartist = str(tpe2.text[0]) if tpe2 and tpe2.text else ""
            album = str(talb.text[0]) if talb and talb.text else ""
            for frame in id3.getall("COMM"):
                if frame.text:
                    comment += " " + " ".join(str(x) for x in frame.text)
            has_art = bool(id3.getall("APIC"))
        elif ext == ".m4a":
            mp4 = MP4(filepath)
            tags = mp4.tags or {}
            albumartist = next(iter(tags.get("aART") or []), "")
            album = next(iter(tags.get("\xa9alb") or []), "")
            comment = " ".join(str(x) for x in (tags.get("\xa9cmt") or []))
            has_art = bool(tags.get("covr"))
        else:
            audio = MutagenFile(filepath)
            tags = getattr(audio, "tags", None) or {}
            albumartist = next(iter(tags.get("albumartist") or []), "")
            album = next(iter(tags.get("album") or []), "")
            comment = " ".join(str(x) for x in (tags.get("comment") or []))
            if isinstance(audio, FLAC):
                has_art = bool(audio.pictures)
            elif ext in TAGGED_AUDIO_EXTS:
                info = inspect_selected_tags(filepath)
                has_art = bool(info.get("artwork"))
    except Exception:
        pass
    m = _DEEZER_ID_RE.search(comment)
    return albumartist.strip(), album.strip(), (m.group(1) if m else None), has_art


def clean_albumartist_separator(value: str) -> str | None:
    """Return a cleaned ``albumartist`` if ``value`` has a broken separator, else None."""
    if not value:
        return None
    cleaned = value.strip()
    if _FEAT_SEP_RE.search(cleaned):
        cleaned = _FEAT_SEP_RE.sub("", cleaned).strip()
    if _SLASH_SEP_RE.search(cleaned):
        cleaned = _SLASH_SEP_RE.sub("; ", cleaned).strip()
    if _MESSY_SEMI_RE.search(cleaned):
        parts = [p.strip() for p in cleaned.split(";") if p.strip()]
        cleaned = "; ".join(parts)
    if cleaned and cleaned != value.strip():
        return cleaned
    return None


def _pick_canonical_spelling(counts: Counter[str]) -> str:
    """Choose the best canonical spelling among case/spacing variants."""
    def _rank(item: tuple[str, int]):
        name, cnt = item
        # Prefer higher album count; tie-break toward mixed case (not all lower / all upper).
        is_mixed = not name.islower() and not name.isupper()
        return (cnt, 1 if is_mixed else 0, name)

    return max(counts.items(), key=_rank)[0]


def _record_album_hygiene(
    *,
    rel_folder: str,
    folder: str,
    albumartist: str,
    album: str,
    dz_id: str | None,
    has_art: bool,
    file_count: int,
    artist_variants: dict[str, dict[str, list[str]]],
    issues: list[HygieneIssue],
) -> None:
    if albumartist:
        norm_key = store.normalize_artist_key(albumartist)
        if norm_key:
            artist_variants[norm_key][albumartist].append(folder)

        cleaned_sep = clean_albumartist_separator(albumartist)
        if cleaned_sep:
            issues.append(HygieneIssue(
                key=f"albumartist_sep:{rel_folder}",
                kind="albumartist_sep",
                title=f"Broken separator: {rel_folder}",
                detail=f"albumartist: '{albumartist}' -> '{cleaned_sep}' ({file_count} files)",
                folders=[folder],
                target_value=cleaned_sep,
                artist=albumartist,
                album=album,
            ))

    if not has_art:
        issues.append(HygieneIssue(
            key=f"missing_art:{rel_folder}",
            kind="missing_art",
            title=f"Missing artwork: {rel_folder}",
            detail=f"No cover file or embedded art ({file_count} files)",
            folders=[folder],
            artist=albumartist or rel_folder.split(os.sep)[0],
            album=album or os.path.basename(folder),
            deezer_album_id=dz_id,
        ))


def scan_library_hygiene(
    music_dir: str | None = None,
    *,
    include_ignored: bool = False,
) -> list[HygieneIssue]:
    """Run a strictly read-only hygiene audit over ``music_dir``.

    Uses read-only ``navidrome.db`` for tag/artwork checks when available and
    aligned with ``music_dir``, plus a lightweight directory walk for orphan
    folder detection. Falls back to reading audio tags from disk otherwise.
    """
    root_dir = music_dir or config.MUSIC_DIR
    if not root_dir or not os.path.isdir(root_dir):
        return []

    issues: list[HygieneIssue] = []

    # Track albumartist spellings across album folders:
    # norm_key -> {raw_spelling: [album_folder, ...]}
    artist_variants: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))

    # Track directories and whether their subtree contains any audio files.
    dirs_with_audio: set[str] = set()
    all_dirs: list[str] = []

    indexed_albums = navidrome_index.list_album_summaries(music_dir=root_dir)
    if indexed_albums is not None:
        for entry in indexed_albums:
            rel_folder = entry["rel_folder"]
            folder = os.path.join(root_dir, rel_folder)
            if not _safe_under_music_dir(folder, root_dir) or not os.path.isdir(folder):
                continue
            _record_album_hygiene(
                rel_folder=rel_folder,
                folder=folder,
                albumartist=entry["albumartist"],
                album=entry["album"],
                dz_id=entry["deezer_album_id"],
                has_art=entry["has_cover_art"],
                file_count=entry["track_count"],
                artist_variants=artist_variants,
                issues=issues,
            )

    for current, dirs, files in os.walk(root_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        if current != root_dir:
            all_dirs.append(current)

        audio_files = sorted(
            os.path.join(current, f)
            for f in files
            if os.path.splitext(f)[1].lower() in AUDIO_EXTS
            and not os.path.islink(os.path.join(current, f))
        )
        if not audio_files:
            continue

        # Mark this folder and all its ancestors under root_dir as having audio.
        anc = current
        while anc and anc != root_dir:
            dirs_with_audio.add(anc)
            parent = os.path.dirname(anc)
            if parent == anc:
                break
            anc = parent

        if indexed_albums is not None:
            continue

        rel_folder = os.path.relpath(current, root_dir)
        albumartist, album, dz_id, has_embedded_art = _read_album_tags(audio_files[0])
        has_sidecar_art = any(f.lower() in _ARTWORK_NAMES for f in files)
        _record_album_hygiene(
            rel_folder=rel_folder,
            folder=current,
            albumartist=albumartist,
            album=album,
            dz_id=dz_id,
            has_art=has_sidecar_art or has_embedded_art,
            file_count=len(audio_files),
            artist_variants=artist_variants,
            issues=issues,
        )

    # 1. Artist case/name splits
    for norm_key, variants in sorted(artist_variants.items()):
        if len(variants) <= 1:
            continue
        counts = Counter({name: len(folders) for name, folders in variants.items()})
        canonical = _pick_canonical_spelling(counts)
        non_canonical_folders = [
            folder
            for name, folders in variants.items()
            if name != canonical
            for folder in folders
        ]
        others_desc = ", ".join(f"'{n}'" for n in sorted(variants) if n != canonical)
        issues.append(HygieneIssue(
            key=f"artist_split:{norm_key}",
            kind="artist_split",
            title=f"Artist split: {canonical}",
            detail=f"Merge {others_desc} -> '{canonical}' ({len(non_canonical_folders)} album folder(s))",
            folders=sorted(non_canonical_folders),
            target_value=canonical,
            artist=canonical,
        ))

    # 4. Empty / orphan directories (report top-most safe audioless directories only).
    orphan_roots: list[str] = []
    for d in sorted(all_dirs):
        if d in dirs_with_audio:
            continue
        # Skip if an ancestor is already in orphan_roots.
        if any(os.path.commonpath([parent, d]) == parent for parent in orphan_roots):
            continue
        if not _is_safe_orphan_dir(d, root_dir):
            continue
        orphan_roots.append(d)

    for d in orphan_roots:
        rel = os.path.relpath(d, root_dir)
        issues.append(HygieneIssue(
            key=f"orphan_dir:{rel}",
            kind="orphan_dir",
            title=f"Empty/orphan folder: {rel}",
            detail="Contains no audio files; remove folder",
            folders=[d],
        ))

    if not include_ignored:
        issues = [i for i in issues if not store.is_hygiene_ignored(i.key)]

    return issues


def _rewrite_file_tag_atomically(filepath: str, updates: dict) -> None:
    """Content-only atomic tag update respecting docs/volume-permissions.md."""
    ext = os.path.splitext(filepath)[1].lower()
    if ext not in TAGGED_AUDIO_EXTS:
        raise ValueError(f"unsupported audio format for tagging: {ext}")
    undo._check_replaceable(filepath)
    with library_temporary(filepath) as (tmp_path, dst):
        with open(filepath, "rb") as src:
            shutil.copyfileobj(src, dst)
        dst.close()
        write_selected_tags(tmp_path, updates, audio_format=ext)
        undo._check_replaceable(filepath)
        os.replace(tmp_path, filepath)


def _apply_albumartist_fix(
    issue: HygieneIssue,
    *,
    owner: int,
    chat: int,
    music_dir: str,
) -> HygieneFixResult:
    """Rewrite ``albumartist`` across ``issue.folders`` with an undo snapshot."""
    valid_folders = [
        f for f in issue.folders
        if _safe_under_music_dir(f, music_dir) and os.path.isdir(f)
    ]
    if not valid_folders:
        return HygieneFixResult(ok=False, summary="Target folder(s) no longer exist.")

    plans = [SimpleNamespace(folder=f, needs_apply=True) for f in valid_folders]
    snapshot = undo.capture_plans(plans, kind="hygiene", owner=owner, chat=chat)

    changed = 0
    failed: list[tuple[str, str]] = []
    for folder in valid_folders:
        for fp in list_audio_files(folder, extensions=frozenset(TAGGED_AUDIO_EXTS)):
            try:
                _rewrite_file_tag_atomically(fp, {"albumartist": issue.target_value})
                changed += 1
            except Exception as exc:
                failed.append((fp, str(exc)))

    snapshot_id = undo.save_snapshot(snapshot) if changed > 0 else None
    if changed == 0 and failed:
        return HygieneFixResult(
            ok=False,
            summary=f"Could not update tags ({len(failed)} file error(s)).",
            failed=failed,
        )
    msg = f"Updated albumartist to '{issue.target_value}' on {changed} file(s)."
    if failed:
        msg += f" ({len(failed)} failed)"
    return HygieneFixResult(
        ok=True,
        summary=msg,
        files_changed=changed,
        snapshot_id=snapshot_id,
        failed=failed,
    )


async def _fetch_cover_bytes(issue: HygieneIssue) -> bytes | None:
    """Fetch JPEG cover art from Deezer for ``issue``."""
    cover_url = ""
    if issue.deezer_album_id:
        try:
            alb = await deezer.get_album(issue.deezer_album_id)
            cover_url = _cover_url(alb.get("cover_xl") or alb.get("cover_big") or "")
        except Exception:
            cover_url = ""
    if not cover_url and (issue.artist or issue.album):
        query = f"{issue.artist} {issue.album}".strip()
        try:
            hits = await deezer.search_albums(query, limit=3)
            if hits:
                cover_url = _cover_url(hits[0].get("cover_xl") or hits[0].get("cover_big") or "")
        except Exception:
            cover_url = ""
    if not cover_url:
        return None

    async with aiohttp.ClientSession(
        trust_env=True, timeout=aiohttp.ClientTimeout(total=15),
    ) as session:
        async with session.get(cover_url) as resp:
            if resp.status != 200:
                return None
            data = await resp.read()
            return data if data else None


def _apply_artwork_bytes(
    folder: str,
    cover_bytes: bytes,
    *,
    owner: int,
    chat: int,
    music_dir: str,
) -> HygieneFixResult:
    if not _safe_under_music_dir(folder, music_dir) or not os.path.isdir(folder):
        return HygieneFixResult(ok=False, summary="Album folder no longer exists.")

    plans = [SimpleNamespace(folder=folder, needs_apply=True)]
    snapshot = undo.capture_plans(plans, kind="hygiene", owner=owner, chat=chat)

    changed = 0
    failed: list[tuple[str, str]] = []
    for fp in list_audio_files(folder, extensions=frozenset(TAGGED_AUDIO_EXTS)):
        try:
            _rewrite_file_tag_atomically(fp, {"artwork": cover_bytes})
            changed += 1
        except Exception as exc:
            failed.append((fp, str(exc)))

    cover_path = os.path.join(folder, "cover.jpg")
    if not os.path.exists(cover_path):
        try:
            with new_library_file(cover_path) as dst:
                dst.write(cover_bytes)
        except FileExistsError:
            pass
        except OSError as exc:
            failed.append((cover_path, str(exc)))

    snapshot_id = undo.save_snapshot(snapshot) if changed > 0 else None
    return HygieneFixResult(
        ok=changed > 0 or os.path.isfile(cover_path),
        summary=f"Applied artwork to {changed} file(s) and cover.jpg.",
        files_changed=changed,
        snapshot_id=snapshot_id,
        failed=failed,
    )


def _apply_orphan_removal(issue: HygieneIssue, *, music_dir: str) -> HygieneFixResult:
    removed = 0
    failed: list[tuple[str, str]] = []
    for folder in issue.folders:
        if not _safe_under_music_dir(folder, music_dir) or not os.path.isdir(folder):
            continue
        # Re-verify right before deletion: never delete audio or non-sidecar user files.
        if not _is_safe_orphan_dir(folder, music_dir):
            failed.append((folder, "folder contains audio or non-sidecar files"))
            continue
        try:
            shutil.rmtree(folder)
            removed += 1
        except OSError as exc:
            failed.append((folder, str(exc)))

    if removed == 0 and failed:
        return HygieneFixResult(ok=False, summary=f"Refused to remove folder: {failed[0][1]}", failed=failed)
    return HygieneFixResult(
        ok=True,
        summary=f"Removed {removed} empty/orphan folder(s).",
        folders_removed=removed,
        failed=failed,
    )


async def apply_fix(
    issue: HygieneIssue,
    *,
    owner: int,
    chat: int,
    music_dir: str | None = None,
) -> HygieneFixResult:
    """Apply an explicit user-confirmed fix for ``issue``."""
    root_dir = music_dir or config.MUSIC_DIR

    if issue.kind in ("artist_split", "albumartist_sep"):
        return await asyncio.to_thread(
            _apply_albumartist_fix, issue, owner=owner, chat=chat, music_dir=root_dir,
        )

    if issue.kind == "missing_art":
        cover_bytes = await _fetch_cover_bytes(issue)
        if not cover_bytes:
            return HygieneFixResult(ok=False, summary="Could not find cover artwork on Deezer.")
        return await asyncio.to_thread(
            _apply_artwork_bytes, issue.folders[0], cover_bytes,
            owner=owner, chat=chat, music_dir=root_dir,
        )

    if issue.kind == "orphan_dir":
        return await asyncio.to_thread(_apply_orphan_removal, issue, music_dir=root_dir)

    return HygieneFixResult(ok=False, summary=f"Unknown hygiene issue kind: {issue.kind}")
