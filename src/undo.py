"""Lightweight JSON undo snapshots for retag, maintenance, and hygiene mutations.

All library file restorations use content-only temporary copies through
``library.writing.library_temporary`` and verify target write access before
atomic ``os.replace`` (see docs/volume-permissions.md).
"""

import base64
import contextlib
from datetime import datetime, timezone
import json
import logging
import os
import shutil
import tempfile
import uuid

from mutagen.flac import FLAC
from mutagen.id3 import COMM, ID3, ID3NoHeaderError, SYLT, TXXX, USLT, Frames
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

import config
from library.files import list_audio_files
from library.writing import library_temporary

logger = logging.getLogger(__name__)

MAX_SNAPSHOTS = 10

_VORBIS_EXTS = {
    ".flac": ("flac", FLAC),
    ".ogg": ("ogg", OggVorbis),
    ".opus": ("opus", OggOpus),
}

_MP3_TEXT_FRAMES = (
    "TIT2", "TPE1", "TPE2", "TALB", "TCON", "TDRC", "TDRL",
    "TSRC", "TRCK", "TPOS", "TCOM", "TEXT", "TIPL", "TMCL", "TPUB",
)


def _undo_dir() -> str:
    return config.UNDO_DIR


def _snapshot_path(snapshot_id: str) -> str:
    return os.path.join(_undo_dir(), f"{snapshot_id}.json")


def _safe_under_music_dir(path: str) -> bool:
    if not path:
        return False
    root = os.path.realpath(config.MUSIC_DIR)
    candidate = os.path.realpath(path)
    try:
        return os.path.commonpath([root, candidate]) == root and candidate != root
    except ValueError:
        return False


def _has_posix_access_acl(path: str) -> bool:
    if not hasattr(os, "listxattr"):
        return False
    try:
        return "system.posix_acl_access" in os.listxattr(path)
    except OSError:
        return False


def _check_replaceable(path: str) -> None:
    """Refuse non-writable, multi-linked, or ACL-protected library files."""
    st = os.lstat(path)
    if os.path.islink(path) or not os.path.isfile(path):
        raise OSError("target is not an ordinary file")
    if st.st_nlink != 1:
        raise OSError("refusing to replace hard-linked file")
    if _has_posix_access_acl(path):
        raise OSError("refusing to discard POSIX access ACL")
    # Open for writing without truncation to verify effective file write permission.
    fd = os.open(path, os.O_RDWR)
    os.close(fd)


# --- tag capture ------------------------------------------------------------

def _capture_file_tags(filepath: str) -> tuple[str, dict] | None:
    """Capture tags for a single audio file into a JSON-serializable dict."""
    ext = os.path.splitext(filepath)[1].lower()
    try:
        if ext in _VORBIS_EXTS:
            fmt, cls = _VORBIS_EXTS[ext]
            audio = cls(filepath)
            tags = {str(k): [str(x) for x in v] for k, v in (audio.tags or {}).items()}
            return fmt, tags

        if ext == ".m4a":
            audio = MP4(filepath)
            tags = {}
            for k, val in (audio.tags or {}).items():
                if k == "covr":
                    continue
                if k in ("trkn", "disk"):
                    tags[k] = {"t": "pair", "v": [[int(a), int(b)] for a, b in val]}
                elif val and all(isinstance(x, (bytes, MP4FreeForm)) for x in val):
                    tags[k] = {
                        "t": "ff",
                        "v": [base64.b64encode(bytes(x)).decode("ascii") for x in val],
                        "df": [int(getattr(x, "dataformat", 1)) for x in val],
                    }
                elif val and all(isinstance(x, int) and not isinstance(x, bool) for x in val):
                    tags[k] = {"t": "int", "v": [int(x) for x in val]}
                elif isinstance(val, bool):
                    tags[k] = {"t": "bool", "v": bool(val)}
                else:
                    tags[k] = {"t": "str", "v": [str(x) for x in val]}
            return "m4a", tags

        if ext == ".mp3":
            try:
                id3 = ID3(filepath)
            except ID3NoHeaderError:
                return "mp3", {"text": {}, "txxx": [], "comm": [], "uslt": [], "sylt": []}
            text_frames = {}
            for fid in _MP3_TEXT_FRAMES:
                frame = id3.get(fid)
                if frame is not None and getattr(frame, "text", None):
                    text_frames[fid] = [str(x) for x in frame.text]
            txxx = [
                {"desc": f.desc, "text": [str(x) for x in f.text]}
                for f in id3.getall("TXXX")
            ]
            comm = [
                {"desc": f.desc, "lang": f.lang, "text": [str(x) for x in f.text]}
                for f in id3.getall("COMM")
            ]
            uslt = [
                {"desc": f.desc, "lang": f.lang, "text": str(f.text)}
                for f in id3.getall("USLT")
            ]
            sylt = [
                {
                    "desc": f.desc,
                    "lang": f.lang,
                    "format": int(f.format),
                    "type": int(f.type),
                    "text": [[str(line), int(ts)] for line, ts in (f.text or [])],
                }
                for f in id3.getall("SYLT")
            ]
            return "mp3", {
                "text": text_frames,
                "txxx": txxx,
                "comm": comm,
                "uslt": uslt,
                "sylt": sylt,
            }
    except Exception:
        logger.debug("Undo snapshot skipped unreadable file %s", filepath, exc_info=True)
    return None


# --- tag restoration --------------------------------------------------------

def _apply_tags_to_copy(tmp_path: str, fmt: str, tags: dict) -> None:
    """Restore captured tags onto a temporary copy of the target file."""
    if fmt in ("flac", "ogg", "opus"):
        cls = {"flac": FLAC, "ogg": OggVorbis, "opus": OggOpus}[fmt]
        audio = cls(tmp_path)
        audio.clear()
        for k, v in tags.items():
            audio[k] = v
        audio.save()
        return

    if fmt == "m4a":
        audio = MP4(tmp_path)
        if audio.tags is None:
            audio.add_tags()
        for k in list(audio.tags.keys()):
            if k != "covr":
                del audio.tags[k]
        for k, entry in tags.items():
            kind = entry.get("t")
            val = entry.get("v")
            if kind == "pair":
                audio.tags[k] = [(int(a), int(b)) for a, b in val]
            elif kind == "ff":
                dfs = entry.get("df") or [1] * len(val)
                audio.tags[k] = [
                    MP4FreeForm(base64.b64decode(raw), dataformat=df)
                    for raw, df in zip(val, dfs)
                ]
            elif kind == "int":
                audio.tags[k] = [int(x) for x in val]
            elif kind == "bool":
                audio.tags[k] = bool(val)
            else:
                audio.tags[k] = [str(x) for x in val]
        audio.save()
        return

    if fmt == "mp3":
        try:
            id3 = ID3(tmp_path)
        except ID3NoHeaderError:
            id3 = ID3()
        for fid in (*_MP3_TEXT_FRAMES, "TXXX", "COMM", "USLT", "SYLT"):
            id3.delall(fid)
        for fid, vals in (tags.get("text") or {}).items():
            cls = Frames.get(fid)
            if cls is not None:
                id3.add(cls(encoding=3, text=vals))
        for item in tags.get("txxx") or []:
            id3.add(TXXX(encoding=3, desc=item["desc"], text=item["text"]))
        for item in tags.get("comm") or []:
            id3.add(COMM(encoding=3, lang=item.get("lang", "eng"),
                         desc=item.get("desc", ""), text=item["text"]))
        for item in tags.get("uslt") or []:
            id3.add(USLT(encoding=3, lang=item.get("lang", "eng"),
                         desc=item.get("desc", ""), text=item["text"]))
        for item in tags.get("sylt") or []:
            id3.add(SYLT(
                encoding=3,
                lang=item.get("lang", "eng"),
                format=item.get("format", 2),
                type=item.get("type", 1),
                desc=item.get("desc", ""),
                text=[(line, ts) for line, ts in item.get("text") or []],
            ))
        id3.save(tmp_path, v2_version=3)
        return

    raise ValueError(f"unsupported undo format: {fmt}")


def _restore_file_atomically(filepath: str, fmt: str, tags: dict) -> None:
    """Content-only atomic replacement restoring captured tags."""
    _check_replaceable(filepath)
    with library_temporary(filepath) as (tmp_path, dst):
        with open(filepath, "rb") as src:
            shutil.copyfileobj(src, dst)
        dst.close()
        _apply_tags_to_copy(tmp_path, fmt, tags)
        _check_replaceable(filepath)
        os.replace(tmp_path, filepath)


# --- persistence ------------------------------------------------------------

def _write_snapshot(payload: dict) -> str:
    directory = _undo_dir()
    os.makedirs(directory, exist_ok=True)
    path = _snapshot_path(payload["id"])
    fd, tmp = tempfile.mkstemp(prefix=".undo-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _prune_old_snapshots(directory)
    return payload["id"]


def _prune_old_snapshots(directory: str) -> None:
    try:
        files = [
            os.path.join(directory, name)
            for name in os.listdir(directory)
            if name.endswith(".json")
        ]
    except OSError:
        return
    if len(files) <= MAX_SNAPSHOTS:
        return
    files.sort(key=lambda p: os.path.getmtime(p))
    for stale in files[:-MAX_SNAPSHOTS]:
        with contextlib.suppress(OSError):
            os.unlink(stale)


def load_snapshot(snapshot_id: str) -> dict | None:
    if not snapshot_id or not all(c in "0123456789abcdef" for c in snapshot_id):
        return None
    path = _snapshot_path(snapshot_id)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def capture_plans(
    plans: list,
    *,
    kind: str,
    owner: int,
    chat: int,
) -> dict:
    """Capture original folders and audio tags for all plans about to mutate."""
    albums = []
    for plan in plans:
        if not getattr(plan, "needs_apply", False):
            continue
        folder = plan.folder
        if not folder or not os.path.isdir(folder):
            continue
        captured_files = []
        for fp in list_audio_files(folder):
            captured = _capture_file_tags(fp)
            if captured is None:
                continue
            fmt, tags = captured
            captured_files.append({
                "rel_path": os.path.relpath(fp, folder),
                "format": fmt,
                "tags": tags,
            })
        if captured_files:
            albums.append({
                "original_folder": folder,
                "current_folder": folder,
                "files": captured_files,
            })
    return {
        "id": uuid.uuid4().hex[:12],
        "kind": kind,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "owner": int(owner),
        "chat": int(chat),
        "undone": False,
        "albums": albums,
    }


def save_snapshot(snapshot: dict, plans: list | None = None) -> str | None:
    """Update post-apply folder locations and persist the snapshot to disk.

    Returns the snapshot ID, or None if there was nothing to record.
    """
    if not snapshot.get("albums"):
        return None
    if plans:
        by_original = {
            p.folder: getattr(p, "applied_folder", None) or p.folder
            for p in plans
        }
        for album in snapshot["albums"]:
            orig = album["original_folder"]
            if orig in by_original:
                album["current_folder"] = by_original[orig]
    return _write_snapshot(snapshot)


def restore_snapshot(snapshot_id: str) -> dict:
    """Roll back folder renames and tags recorded in ``snapshot_id``.

    Returns ``{"files_restored": int, "folders_restored": int, "failed": list[(path, err)]}``.
    """
    snapshot = load_snapshot(snapshot_id)
    if snapshot is None:
        raise FileNotFoundError(f"snapshot {snapshot_id} not found")
    if snapshot.get("undone"):
        raise ValueError("snapshot already undone")

    files_restored = 0
    folders_restored = 0
    failed: list[tuple[str, str]] = []

    for album in snapshot.get("albums") or []:
        orig_folder = album.get("original_folder", "")
        cur_folder = album.get("current_folder", orig_folder)

        # Roll back folder rename first if it moved.
        active_folder = cur_folder
        if (cur_folder != orig_folder
                and _safe_under_music_dir(cur_folder)
                and _safe_under_music_dir(orig_folder)
                and os.path.isdir(cur_folder)
                and not os.path.exists(orig_folder)):
            try:
                old_parent = os.path.dirname(cur_folder)
                os.makedirs(os.path.dirname(orig_folder), exist_ok=True)
                os.rename(cur_folder, orig_folder)
                active_folder = orig_folder
                folders_restored += 1
                if _safe_under_music_dir(old_parent):
                    with contextlib.suppress(OSError):
                        os.rmdir(old_parent)
            except OSError as exc:
                failed.append((cur_folder, f"folder restore failed: {exc}"))

        if not _safe_under_music_dir(active_folder) or not os.path.isdir(active_folder):
            failed.append((active_folder, "album folder unavailable"))
            continue

        for entry in album.get("files") or []:
            rel = entry.get("rel_path", "")
            fp = os.path.join(active_folder, rel)
            if not _safe_under_music_dir(fp) or not os.path.isfile(fp):
                failed.append((fp, "file not found"))
                continue
            try:
                _restore_file_atomically(fp, entry["format"], entry["tags"])
                files_restored += 1
            except Exception as exc:
                failed.append((fp, str(exc)))

    snapshot["undone"] = True
    _write_snapshot(snapshot)
    return {
        "files_restored": files_restored,
        "folders_restored": folders_restored,
        "failed": failed,
    }
