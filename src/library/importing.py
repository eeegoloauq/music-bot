"""Import helpers shared by local uploads and optional download providers."""

import asyncio
import contextlib
import errno
import logging
import os
import shutil

import aiohttp

from metadata.client import _get_session
from library.files import _cover_url
from library.tagger import write_tags, write_import_tags
from library.writing import new_library_file

logger = logging.getLogger(__name__)


async def run_to_completion(coro):
    """Await ``coro`` in its own task, so a ``Task.cancel()`` aimed at the
    caller lets it finish before the CancelledError continues.

    For steps that must not be left half-done when the user taps ✖ Cancel
    (docs/cancel.md): an enqueue whose HTTP request is already on the wire —
    abandoning the await would leave slskd downloading a file nobody will
    collect — or a move + tag write running in a worker thread. The thread
    would run to the end anyway; waiting for it keeps the caller's
    bookkeeping (saved counts, the cleanup that follows) in step with disk.
    """
    fut = asyncio.ensure_future(coro)
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        with contextlib.suppress(BaseException):
            await asyncio.shield(fut)
        raise


def save_cover(album_dir: str, cover_data: bytes | None) -> bool:
    """Write ``cover.jpg`` into ``album_dir`` if it does not already exist."""
    if not cover_data:
        return False
    cover_path = os.path.join(album_dir, "cover.jpg")
    if os.path.exists(cover_path):
        return False
    try:
        with new_library_file(cover_path) as f:
            f.write(cover_data)
        return True
    except FileExistsError:
        return False
    except OSError:
        logger.warning("Failed to save cover art to %s", cover_path)
        return False


def cleanup_empty_release_dir(album_dir: str, dest_dir: str) -> None:
    """Remove ``album_dir`` and its parent artist dir if they are empty."""
    with contextlib.suppress(OSError):
        if os.path.isdir(album_dir) and not os.listdir(album_dir):
            os.rmdir(album_dir)
            artist_dir = os.path.dirname(album_dir)
            if (os.path.realpath(artist_dir) != os.path.realpath(dest_dir)
                    and os.path.isdir(artist_dir) and not os.listdir(artist_dir)):
                os.rmdir(artist_dir)


async def _download_cover(cover_uuid: str, album_dir: str) -> bytes | None:
    """Fetch cover art bytes (from an existing ``cover.jpg`` or Deezer CDN)
    without creating ``cover.jpg`` on disk. Call ``save_cover()`` only after
    audio has landed in ``album_dir``."""
    if not cover_uuid:
        return None
    cover_path = os.path.join(album_dir, "cover.jpg")
    if os.path.exists(cover_path):
        with open(cover_path, "rb") as f:
            return f.read()
    cover_url = _cover_url(cover_uuid)
    session = await _get_session()
    try:
        async with session.get(cover_url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status == 200:
                return await resp.read()
    except Exception:
        logger.warning("Failed to download cover art")
    return None


def _relocate(src: str, dst: str) -> None:
    """Move ``src`` to ``dst``, renaming when they share a filesystem.

    A rename is a metadata op, not a multi-MB byte copy — slskd's staging dir
    and the library both live under the /media/music mount, so that is the
    normal path. For a download staged on another filesystem, the copy
    is written through ``open`` rather than ``shutil.copy2``: copy2 would carry
    over the mode of whoever produced the source — a Samba client's 0644 — and
    the track would land in the shared library without group write. Creating
    the file ourselves gives it this process's umask instead.
    """
    try:
        os.rename(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        shutil.copyfileobj(fsrc, fdst)
    os.unlink(src)


def _move_into_library(src: str, dest: str) -> None:
    """Move a staged audio file into the library album
    dir. Lands on ``dest + .importing`` first so Navidrome's scanner never sees
    a partial file, then renames into place.
    """
    tmp = dest + ".importing"
    relocated = False
    try:
        _relocate(src, tmp)
        relocated = True
        os.replace(tmp, dest)
    except BaseException:
        if os.path.exists(tmp):
            if relocated:
                # A failed final rename must not discard the user's only copy.
                try:
                    if not os.path.exists(src):
                        _relocate(tmp, src)
                except OSError:
                    logger.exception("Could not restore staged file; retained at %s", tmp)
            else:
                with contextlib.suppress(OSError):
                    os.remove(tmp)
        raise


def _write_tags_force(filepath: str, track: dict, album: dict,
                      cover_data: bytes | None, lyrics: dict | None,
                      ext: str):
    """Write canonical metadata when importing an audio file.
    """
    return write_tags(filepath, track, album, cover_data=cover_data, lyrics=lyrics,
                      mode="replace", audio_format=ext)


def _result_dict(album_dir, downloaded, skipped, failed, total, fmt, with_lyrics,
                 elapsed_secs: float = 0.0,
                 source_counts: dict[str, int] | None = None) -> dict:
    return {
        "album_dir": album_dir,
        "downloaded": downloaded,
        "skipped": skipped,
        "failed": failed,
        "total": total,
        "format": fmt,
        "with_lyrics": with_lyrics,
        "elapsed_secs": elapsed_secs,
        "source_counts": source_counts or {},
    }
