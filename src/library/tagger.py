import logging
import os
import re
from copy import deepcopy
from typing import Literal

from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.mp3 import MP3
from mutagen.id3 import (
    APIC, COMM, TALB, TBPM, TCON, TCOP, TCOM, TDOR, TDRC, TDRL,
    TEXT, TIT2, TPE1, TPE2, TPOS, TPUB, TRCK, TSRC, TXXX, USLT,
)

from library.files import _comment_value
from metadata import fetch_lyrics

logger = logging.getLogger(__name__)

_AUDIO_READERS = {"flac": FLAC, "m4a": MP4, "mp3": MP3}


def _audio_reader(audio_format: str):
    reader = _AUDIO_READERS.get(audio_format.lower().lstrip("."))
    if reader is None:
        raise ValueError(f"Unsupported audio format: {audio_format}")
    return reader


def inspect_selected_tags(filepath: str) -> dict:
    """Read the values used by field maintenance; invalid files fail closed."""
    ext = os.path.splitext(filepath)[1].lower()
    audio = _audio_reader(ext)(filepath)
    tags = audio.tags or {}
    synced, plain, artwork = "", "", []
    has_synced = False
    if ext == ".flac":
        title = next(iter(tags.get("title") or []), "")
        genres = list(tags.get("genre") or [])
        synced = next(iter(tags.get("syncedlyrics") or []), "")
        lyrics = next(iter(tags.get("lyrics") or []), "")
        plain = next(iter(tags.get("unsyncedlyrics") or []), "")
        if re.search(r"\[\d{1,3}:\d{2}(?:[.:]\d+)?\]", lyrics):
            synced = synced or lyrics
        else:
            plain = plain or lyrics
        artwork = [p.data for p in audio.pictures]
    elif ext == ".m4a":
        title = next(iter(tags.get("©nam") or []), "")
        genres = [g.strip() for value in tags.get("©gen", [])
                  for g in value.split(";") if g.strip()]
        synced = next(iter(tags.get("----:com.apple.iTunes:SYNCEDLYRICS") or []), b"")
        synced = bytes(synced).decode("utf-8", "replace") if synced else ""
        plain = next(iter(tags.get("©lyr") or []), "")
        artwork = [bytes(p) for p in tags.get("covr", [])]
    elif ext == ".mp3":
        title = str(tags["TIT2"].text[0]) if "TIT2" in tags else ""
        genres = list(tags["TCON"].text) if "TCON" in tags else []
        if audio.tags is not None:
            synced = next((str(f.text[0]) for f in tags.getall("TXXX")
                           if f.desc.casefold() == "syncedlyrics" and f.text), "")
            plain = next((f.text for f in tags.getall("USLT") if f.text), "")
            has_synced = bool(tags.getall("SYLT"))
            artwork = [p.data for p in tags.getall("APIC")]
    has_synced = has_synced or bool(re.search(r"\[\d{1,3}:\d{2}(?:[.:]\d+)?\]", plain))
    return {"title": title, "genres": genres, "synced": synced, "plain": plain,
            "has_synced": bool(synced) or has_synced, "artwork": artwork}


def write_selected_tags(filepath: str, updates: dict, *, audio_format: str) -> None:
    """Write previewed fields to a staged copy using the original format."""
    audio = _audio_reader(audio_format)(filepath)
    if audio.tags is None:
        audio.add_tags()
    if isinstance(audio, FLAC):
        for key in ("title", "genres"):
            if key in updates:
                audio["genre" if key == "genres" else key] = updates[key]
        if "albumartist" in updates:
            val = updates["albumartist"]
            audio["albumartist"] = val if isinstance(val, list) else [val]
        if "artwork" in updates:
            others = [p for p in audio.pictures if p.type != 3]
            audio.clear_pictures()
            for picture in others:
                audio.add_picture(picture)
            picture = Picture()
            picture.type, picture.mime, picture.data = 3, "image/jpeg", updates["artwork"]
            audio.add_picture(picture)
        if "lyrics" in updates:
            lyrics = updates["lyrics"]
            if lyrics.get("replaceExisting"):
                for key in ("lyrics", "syncedlyrics", "unsyncedlyrics"):
                    audio.pop(key, None)
            elif "unsyncedlyrics" not in audio and "lyrics" in audio:
                audio["unsyncedlyrics"] = list(audio["lyrics"])
            audio["lyrics"] = audio["syncedlyrics"] = lyrics["syncedLyrics"]
            if lyrics.get("plainLyrics") and "unsyncedlyrics" not in audio:
                audio["unsyncedlyrics"] = lyrics["plainLyrics"]
    elif isinstance(audio, MP4):
        if "title" in updates:
            audio["©nam"] = [updates["title"]]
        if "genres" in updates:
            audio["©gen"] = ["; ".join(updates["genres"])]
        if "albumartist" in updates:
            val = updates["albumartist"]
            audio["aART"] = val if isinstance(val, list) else [val]
        if "artwork" in updates:
            audio["covr"] = [MP4Cover(updates["artwork"], imageformat=MP4Cover.FORMAT_JPEG)]
        if "lyrics" in updates:
            lyrics = updates["lyrics"]
            if lyrics.get("replaceExisting"):
                audio.pop("©lyr", None)
            if lyrics.get("plainLyrics") and "©lyr" not in audio:
                audio["©lyr"] = [lyrics["plainLyrics"]]
            audio["----:com.apple.iTunes:SYNCEDLYRICS"] = [
                MP4FreeForm(lyrics["syncedLyrics"].encode("utf-8"))]
    elif isinstance(audio, MP3):
        tags = audio.tags
        if "title" in updates:
            tags.add(TIT2(encoding=3, text=updates["title"]))
        if "genres" in updates:
            tags.add(TCON(encoding=3, text=updates["genres"]))
        if "albumartist" in updates:
            tags.add(TPE2(encoding=3, text=updates["albumartist"]))
        if "artwork" in updates:
            for picture in list(tags.getall("APIC")):
                if picture.type == 3:
                    tags.delall(picture.HashKey)
            descriptions = {p.desc for p in tags.getall("APIC")}
            description = "Cover"
            while description in descriptions:
                description += " (front)"
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc=description, data=updates["artwork"]))
        if "lyrics" in updates:
            lyrics = updates["lyrics"]
            if lyrics.get("replaceExisting"):
                tags.delall("USLT")
                tags.delall("SYLT")
            for frame in list(tags.getall("TXXX")):
                if frame.desc.casefold() == "syncedlyrics":
                    tags.delall(frame.HashKey)
            tags.add(TXXX(encoding=3, desc="SYNCEDLYRICS", text=lyrics["syncedLyrics"]))
            if lyrics.get("plainLyrics") and not tags.getall("USLT"):
                tags.add(USLT(encoding=3, lang="eng", desc="", text=lyrics["plainLyrics"]))
    audio.save()


def _id3_get_text(audio, frame_id: str) -> str:
    f = audio.get(frame_id)
    if f and f.text:
        return f.text[0] if isinstance(f.text, list) else str(f.text)
    return ""


def _id3_get_txxx(audio, desc: str) -> str:
    for f in audio.getall("TXXX"):
        if f.desc == desc:
            return f.text[0] if f.text else ""
    return ""


def _format_artist(track: dict, album: dict) -> str:
    """Build a display artist string with co-artists and featured artists."""
    artists = _artist_names(track, album)
    main_count = 1 + len(_dedupe_names(track.get("coArtists") or [], artists[:1]))
    main = artists[:main_count]
    if len(main) == 1:
        artist_str = main[0]
    else:
        artist_str = ", ".join(main[:-1]) + " & " + main[-1]
    feat = artists[main_count:]
    if feat:
        artist_str += " feat. " + ", ".join(feat)
    return artist_str


def _dedupe_names(names, initial=()) -> list[str]:
    result: list[str] = []
    seen = {str(name).casefold() for name in initial if name}
    for name in names:
        clean = str(name or "").strip()
        key = clean.casefold()
        if clean and key not in seen:
            result.append(clean)
            seen.add(key)
    return result


def _artist_names(track: dict, album: dict) -> list[str]:
    """Return canonical ARTISTS values: primary, other Main, then Featured."""
    primary = str(track.get("artist") or album.get("artist") or "Unknown").strip()
    names = [primary]
    names.extend(_dedupe_names(track.get("coArtists") or [], names))
    names.extend(_dedupe_names(track.get("featuredArtists") or [], names))
    return names


def _format_title(track: dict) -> str:
    """Deezer's ``title`` already carries the version suffix ("Pilé (Gospel)")."""
    return track["title"]


def _first(values) -> str:
    return str(values[0]) if values else ""


def _merge_genres(existing, fresh) -> list[str]:
    return list(existing) + _dedupe_names(fresh, existing)


def _canonical_comment(album_id, existing: str, preserve: bool) -> str:
    marker = _comment_value(album_id)
    if not preserve:
        return marker
    if "music-bot" in existing.lower():
        # Accept both the current URL-first marker and the legacy prefix.
        url = r"https?://(?:www\.)?(?:deezer|tidal)\.com/album/\d+"
        existing = re.sub(
            rf"^(?:{url}\s*·\s*Downloaded with github\.com/eeegoloauq/music-bot"
            rf"|music-bot\s*·\s*{url})(?:\s*·\s*)?",
            "", existing, flags=re.IGNORECASE,
        ).strip()
    note = existing.strip()
    return f"{marker} · {note}" if note else marker


def write_tags(filepath: str, track: dict, album: dict,
               stream_meta: dict | None = None, cover_data: bytes | None = None,
               lyrics: dict | None = None, *,
               mode: Literal["fill", "replace", "retag"] = "fill",
               audio_format: str | None = None,
               raise_on_error: bool = False) -> bool:
    """Write supported audio tags through one format dispatch.

    ``fill`` adds missing values. ``replace`` wipes tags except curated credits.
    ``retag`` updates managed values, merges genres, and preserves artwork,
    lyrics, peer notes and unmanaged tags. Retag writes only when tags change;
    its errors propagate so callers can report failed files. Callers preparing
    a staged copy can request the same error handling in other modes.
    """
    if mode not in {"fill", "replace", "retag"}:
        raise ValueError(f"Unknown tag writing mode: {mode}")
    writer = {
        ".flac": _write_tags,
        ".m4a": _write_m4a_tags,
        ".mp3": _write_mp3_tags,
    }.get("." + audio_format.lower().lstrip(".") if audio_format
          else os.path.splitext(filepath)[1].lower())
    if writer is None:
        return False
    if mode == "retag":
        cover_data = lyrics = None
    return writer(filepath, track, album, stream_meta, cover_data, lyrics,
                  force=mode == "replace", surgical=mode == "retag",
                  raise_on_error=raise_on_error)


def _write_tags(filepath: str, track: dict, album: dict,
                stream_meta: dict | None, cover_data: bytes | None,
                lyrics: dict | None = None, force: bool = False,
                surgical: bool = False, *, raise_on_error: bool = False) -> bool:
    """Write Vorbis Comment tags to a FLAC file.

    force=False: only fills in missing tags (preserves anything already there).
    force=True : wipes existing tags first, then writes a clean canonical set
                  derived from album/track metadata (Soulseek path, where the
                  peer's tagging is unreliable and inconsistent across formats).
    """
    try:
        audio = FLAC(filepath)
        before = dict(audio)
        overwrite = force or surgical
        # Capture a small allow-list of peer tags before the wipe — these are
        # things uploaders sometimes hand-curate that no streaming-service API
        # provides (composer/lyricist/performer credits, free-form comments).
        peer_keep: dict[str, str] = {}
        if force:
            for k in ("composer", "lyricist", "performer"):
                v = audio.get(k)
                if v:
                    peer_keep[k] = v[0]
            for k in list(audio.keys()):
                del audio[k]
            audio.clear_pictures()
        artist_str = _format_artist(track, album)
        title_str = _format_title(track)

        disc = track.get("discNumber", 1)
        num = track.get("trackNumber", 0)

        release_date = album.get("releaseDate", "")
        release_year = release_date.split("-")[0] if release_date else ""
        tags = {
            "artist": artist_str,
            "albumartist": album.get("artist", track.get("artist", "Unknown")),
            "album": album.get("title", "Singles"),
            "title": title_str,
            "tracknumber": str(num),
            "discnumber": str(disc),
            "totaltracks": str(album.get("numberOfTracks", 0)),
            "totaldiscs": str(album.get("numberOfVolumes", 1)),
            # Navidrome's album persistent-ID hashes both `date` and
            # `releasedate`. If the field is missing on FLAC but present on
            # M4A (Navidrome derives release_date from ©day on M4A), the same
            # album splits in two. Writing both keeps FLAC and M4A grouped.
            "date": release_year,
            "year": release_year,
            "originaldate": release_date,
            "releasedate": release_date,
            "copyright": track.get("copyright") or album.get("copyright", ""),
            "isrc": track.get("isrc", ""),
            "barcode": album.get("upc", ""),
        }
        # Genres (multi-value Vorbis comment)
        genres = album.get("genres") or []
        if genres and (overwrite or "genre" not in audio):
            audio["genre"] = _merge_genres(audio.get("genre") or [], genres) if surgical else genres
        artist_names = _artist_names(track, album)
        if artist_names and (force or "artists" not in audio):
            audio["artists"] = artist_names
        if album.get("label"):
            tags["publisher"] = album["label"]

        album_id = album.get("id", "")
        if album_id:
            tags["comment"] = _canonical_comment(album_id, _first(audio.get("comment")), surgical)

        if album.get("type"):
            tags["releasetype"] = album["type"].lower()
        if track.get("bpm"):
            tags["bpm"] = str(track["bpm"])
        if track.get("explicit"):
            tags["itunesadvisory"] = "1"

        # ReplayGain from Deezer's gain field. Peak is missing from the API —
        # players that need it will compute on first play. RG2 reference.
        tg = track.get("track_gain")
        if tg is not None:
            tags["replaygain_track_gain"] = f"{tg:+.2f} dB"
        ag = album.get("album_gain")
        if ag is not None:
            tags["replaygain_album_gain"] = f"{ag:+.2f} dB"
        if tg is not None or ag is not None:
            tags["replaygain_reference_loudness"] = "89.0 dB"

        rg = stream_meta or {}
        if rg.get("trackReplayGain") is not None:
            tags["replaygain_track_gain"] = f"{rg['trackReplayGain']:.2f} dB"
        if rg.get("trackPeak") is not None:
            tags["replaygain_track_peak"] = f"{rg['trackPeak']:.6f}"
        if rg.get("albumReplayGain") is not None:
            tags["replaygain_album_gain"] = f"{rg['albumReplayGain']:.2f} dB"
        if rg.get("albumPeak") is not None:
            tags["replaygain_album_peak"] = f"{rg['albumPeak']:.6f}"

        for key, val in tags.items():
            if not val:
                continue
            if overwrite or key == "comment" or key not in audio:
                audio[key] = val

        if cover_data:
            if force and audio.pictures:
                audio.clear_pictures()
            if not audio.pictures:
                pic = Picture()
                pic.type = 3
                pic.mime = "image/jpeg"
                pic.data = cover_data
                audio.add_picture(pic)

        # Restore peer-curated credits the streaming API never provides.
        for k in ("composer", "lyricist", "performer"):
            val = peer_keep.get(k, "").strip()
            if val:
                audio[k] = val

        if lyrics:
            synced = lyrics.get("syncedLyrics")
            plain = lyrics.get("plainLyrics")
            if synced:
                # lyrics = LRC so Navidrome detects timestamps → serves as synced via API
                if overwrite or "lyrics" not in audio:
                    audio["lyrics"] = synced
                if overwrite or "syncedlyrics" not in audio:
                    audio["syncedlyrics"] = synced  # for foobar2000, Poweramp, etc.
                if plain and (overwrite or "unsyncedlyrics" not in audio):
                    audio["unsyncedlyrics"] = plain  # fallback for plain-only players
            elif plain:
                if overwrite or "lyrics" not in audio:
                    audio["lyrics"] = plain
        elif not surgical and "lrclibchecked" not in audio:
            audio["lrclibchecked"] = "1"

        changed = dict(audio) != before or bool(cover_data and force)
        if not surgical or changed:
            audio.save()
        return changed
    except Exception:
        if surgical or raise_on_error:
            raise
        logger.warning("Could not write tags to %s", filepath, exc_info=True)
        return False


def _write_m4a_tags(filepath: str, track: dict, album: dict,
                    stream_meta: dict | None, cover_data: bytes | None,
                    lyrics: dict | None = None, force: bool = False,
                    surgical: bool = False, *, raise_on_error: bool = False) -> bool:
    """Write iTunes-style tags to an M4A file.

    force=False: only fills in missing tags.
    force=True : wipes existing tags first, then writes a clean canonical set.
    """
    try:
        audio = MP4(filepath)
        before = dict(audio)
        overwrite = force or surgical
        peer_keep: dict[str, str] = {}
        if force:
            # Capture peer-curated credits before the wipe — same reason as FLAC.
            def _decode(v):
                if not v: return ""
                v0 = v[0]
                if isinstance(v0, MP4FreeForm):
                    return bytes(v0).decode("utf-8", errors="ignore")
                return str(v0)
            peer_keep["composer"] = _decode(audio.get("\xa9wrt"))
            peer_keep["lyricist"] = _decode(audio.get("----:com.apple.iTunes:LYRICIST"))
            peer_keep["performer"] = _decode(audio.get("----:com.apple.iTunes:PERFORMER"))
            for k in list(audio.keys()):
                del audio[k]

        artist_str = _format_artist(track, album)
        title_str = _format_title(track)

        disc = track.get("discNumber", 1)
        num = track.get("trackNumber", 0)
        total_tracks = album.get("numberOfTracks", 0)
        total_discs = album.get("numberOfVolumes", 1)

        release_date = album.get("releaseDate", "")
        # Standard iTunes string tags
        str_tags = {
            "\xa9nam": title_str,
            "\xa9ART": artist_str,
            "aART": album.get("artist", track.get("artist", "Unknown")),
            "\xa9alb": album.get("title", "Singles"),
            "\xa9day": release_date,
            "cprt": track.get("copyright") or album.get("copyright", ""),
        }
        album_id = album.get("id", "")
        if album_id:
            str_tags["\xa9cmt"] = _canonical_comment(album_id, _first(audio.get("\xa9cmt")), surgical)

        for key, val in str_tags.items():
            if not val:
                continue
            if overwrite or key == "\xa9cmt" or key not in audio:
                audio[key] = [val]

        if overwrite or "trkn" not in audio:
            audio["trkn"] = [(num, total_tracks)]
        if overwrite or "disk" not in audio:
            audio["disk"] = [(disc, total_discs)]
        if track.get("explicit") and (overwrite or "rtng" not in audio):
            audio["rtng"] = [1]

        # Free-form tags (----:com.apple.iTunes:NAME)
        def _ff(name: str, value: str):
            key = f"----:com.apple.iTunes:{name}"
            if overwrite or key not in audio:
                audio[key] = [MP4FreeForm(value.encode("utf-8"))]

        if track.get("isrc"):
            _ff("ISRC", track["isrc"])
        artists_key = "----:com.apple.iTunes:ARTISTS"
        artist_names = _artist_names(track, album)
        if artist_names and (force or artists_key not in audio):
            audio[artists_key] = [MP4FreeForm(name.encode("utf-8")) for name in artist_names]
        if album.get("upc"):
            _ff("BARCODE", album["upc"])
        if album.get("type"):
            _ff("RELEASETYPE", album["type"].lower())
        if track.get("bpm"):
            _ff("BPM", str(track["bpm"]))
        if album.get("label"):
            _ff("LABEL", album["label"])
        # Genre — iTunes ©gen takes a single string; join Deezer's list.
        genres = album.get("genres") or []
        if genres and (overwrite or "\xa9gen" not in audio):
            existing = [g.strip() for g in _first(audio.get("\xa9gen")).split(";") if g.strip()]
            audio["\xa9gen"] = ["; ".join(_merge_genres(existing, genres) if surgical else genres)]

        # ReplayGain from Deezer (track) + computed album-mean.
        tg = track.get("track_gain")
        if tg is not None:
            _ff("REPLAYGAIN_TRACK_GAIN", f"{tg:+.2f} dB")
        ag = album.get("album_gain")
        if ag is not None:
            _ff("REPLAYGAIN_ALBUM_GAIN", f"{ag:+.2f} dB")
        if tg is not None or ag is not None:
            _ff("REPLAYGAIN_REFERENCE_LOUDNESS", "89.0 dB")

        # Cover art
        if cover_data and (overwrite or "covr" not in audio):
            audio["covr"] = [MP4Cover(cover_data, imageformat=MP4Cover.FORMAT_JPEG)]

        # Lyrics
        if lyrics:
            if lyrics.get("plainLyrics") and (overwrite or "\xa9lyr" not in audio):
                audio["\xa9lyr"] = [lyrics["plainLyrics"]]
            if lyrics.get("syncedLyrics"):
                _ff("SYNCEDLYRICS", lyrics["syncedLyrics"])
        elif not surgical and "----:com.apple.iTunes:LRCLIBCHECKED" not in audio:
            _ff("LRCLIBCHECKED", "1")

        # Restore peer-curated credits.
        if peer_keep.get("composer"):
            audio["\xa9wrt"] = [peer_keep["composer"]]
        if peer_keep.get("lyricist"):
            _ff("LYRICIST", peer_keep["lyricist"])
        if peer_keep.get("performer"):
            _ff("PERFORMER", peer_keep["performer"])

        changed = dict(audio) != before or bool(cover_data and force)
        if not surgical or changed:
            audio.save()
        return changed
    except Exception:
        if surgical or raise_on_error:
            raise
        logger.warning("Could not write M4A tags to %s", filepath, exc_info=True)
        return False


def _write_mp3_tags(filepath: str, track: dict, album: dict,
                    stream_meta: dict | None, cover_data: bytes | None,
                    lyrics: dict | None = None, force: bool = False,
                    surgical: bool = False, *, raise_on_error: bool = False) -> bool:
    """Write ID3v2.4 tags to an mp3 file.

    Used by the mp3 lossy-fallback path. Same force-mode contract as the FLAC /
    M4A writers: capture peer-curated credits before wiping, write canonical
    Deezer-derived set, then restore the allow-list.
    """
    try:
        mp3 = MP3(filepath)
        if mp3.tags is None:
            mp3.add_tags()
        audio = mp3.tags
        before = dict(audio)
        overwrite = force or surgical

        peer_keep: dict[str, str] = {}
        if force:
            peer_keep["composer"] = _id3_get_text(audio, "TCOM")
            peer_keep["lyricist"] = _id3_get_text(audio, "TEXT") or _id3_get_txxx(audio, "LYRICIST")
            peer_keep["performer"] = _id3_get_txxx(audio, "PERFORMER")
            audio.clear()

        def add(frame):
            # ID3 HashKey distinguishes custom frames such as TXXX:ARTISTS.
            if overwrite or frame.HashKey not in audio:
                audio.add(frame)

        artist_str = _format_artist(track, album)
        title_str = _format_title(track)

        disc = track.get("discNumber", 1)
        num = track.get("trackNumber", 0)
        total_tracks = album.get("numberOfTracks", 0)
        total_discs = album.get("numberOfVolumes", 1)

        release_date = album.get("releaseDate", "")

        add(TIT2(encoding=3, text=title_str))
        add(TPE1(encoding=3, text=artist_str))
        add(TPE2(encoding=3, text=album.get("artist", track.get("artist", "Unknown"))))
        add(TALB(encoding=3, text=album.get("title", "Singles")))
        add(TRCK(encoding=3, text=f"{num}/{total_tracks}" if total_tracks else str(num)))
        add(TPOS(encoding=3, text=f"{disc}/{total_discs}" if total_discs else str(disc)))
        if release_date:
            # ID3v2.4: TDRC supersedes TYER. TDOR + TDRL track original /
            # release dates the same way FLAC's ORIGINALDATE / RELEASEDATE do.
            add(TDRC(encoding=3, text=release_date))
            add(TDOR(encoding=3, text=release_date))
            add(TDRL(encoding=3, text=release_date))

        cprt = track.get("copyright") or album.get("copyright", "")
        if cprt:
            add(TCOP(encoding=3, text=cprt))
        if track.get("isrc"):
            add(TSRC(encoding=3, text=track["isrc"]))
        if album.get("label"):
            add(TPUB(encoding=3, text=album["label"]))
        if track.get("bpm"):
            add(TBPM(encoding=3, text=str(track["bpm"])))
        genres = album.get("genres") or []
        if genres:
            # mutagen accepts a list; stored as null-separated in v2.4.
            current = audio.get("TCON")
            existing = [str(g) for g in current.text] if current else []
            add(TCON(encoding=3, text=_merge_genres(existing, genres) if surgical else genres))

        if album.get("upc"):
            add(TXXX(encoding=3, desc="BARCODE", text=album["upc"]))
        artist_names = _artist_names(track, album)
        if artist_names and (force or "TXXX:ARTISTS" not in audio):
            add(TXXX(encoding=3, desc="ARTISTS", text=artist_names))
        if album.get("type"):
            add(TXXX(encoding=3, desc="RELEASETYPE", text=album["type"].lower()))
        if track.get("explicit"):
            add(TXXX(encoding=3, desc="ITUNESADVISORY", text="1"))

        # ReplayGain via TXXX (foobar2000 / Mp3gain / RG-aware players).
        tg = track.get("track_gain")
        ag = album.get("album_gain")
        if tg is not None:
            add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text=f"{tg:+.2f} dB"))
        if ag is not None:
            add(TXXX(encoding=3, desc="REPLAYGAIN_ALBUM_GAIN", text=f"{ag:+.2f} dB"))
        if tg is not None or ag is not None:
            add(TXXX(encoding=3, desc="REPLAYGAIN_REFERENCE_LOUDNESS", text="89.0 dB"))

        album_id = album.get("id", "")
        if album_id:
            existing_comments = audio.getall("COMM")
            existing_comment = _first(existing_comments[0].text) if existing_comments else ""
            comment = _canonical_comment(album_id, existing_comment, surgical)
            if surgical and existing_comment != comment:
                audio.delall("COMM")
            # The canonical source marker always replaces its matching frame.
            audio.add(COMM(encoding=3, lang="eng", desc="", text=comment))

        if cover_data:
            add(APIC(
                encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover_data,
            ))

        if peer_keep.get("composer"):
            add(TCOM(encoding=3, text=peer_keep["composer"]))
        if peer_keep.get("lyricist"):
            add(TEXT(encoding=3, text=peer_keep["lyricist"]))
        if peer_keep.get("performer"):
            add(TXXX(encoding=3, desc="PERFORMER", text=peer_keep["performer"]))

        if lyrics:
            synced = lyrics.get("syncedLyrics")
            plain = lyrics.get("plainLyrics")
            if synced:
                add(USLT(encoding=3, lang="eng", desc="", text=plain or synced))
                add(TXXX(encoding=3, desc="SYNCEDLYRICS", text=synced))
            elif plain:
                add(USLT(encoding=3, lang="eng", desc="", text=plain))
        elif not surgical:
            already = any(f.desc == "LRCLIBCHECKED" for f in audio.getall("TXXX"))
            if not already:
                add(TXXX(encoding=3, desc="LRCLIBCHECKED", text="1"))

        changed = dict(audio) != before
        if not surgical or changed:
            mp3.save(v2_version=4)
        return changed
    except Exception:
        if surgical or raise_on_error:
            raise
        logger.warning("Could not write MP3 tags to %s", filepath, exc_info=True)
        return False


async def _patch_missing_tags(filepath: str, track: dict, album: dict) -> list[str]:
    """Add missing comment and lyrics to an existing file. Returns list of added tag names.

    Skips lrclib if lyrics already present or ``lrclibchecked`` marker is set.
    """
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".flac":
        return await _patch_flac_tags(filepath, track, album)
    elif ext == ".m4a":
        return await _patch_m4a_tags(filepath, track, album)
    elif ext == ".mp3":
        return await _patch_mp3_tags(filepath, track, album)
    return []


async def _patch_flac_tags(filepath: str, track: dict, album: dict) -> list[str]:
    added = []
    try:
        audio = FLAC(filepath)

        album_id = album.get("id", "")
        if album_id:
            new_comment = _comment_value(album_id)
            if audio.get("comment") != [new_comment]:
                audio["comment"] = new_comment
                added.append("comment")

        # Normalize album/albumartist/artist casing+spelling against current
        # metadata. Otherwise old "MIRY" tagged files coexist with new "Miry"
        # ones and Navidrome treats them as separate albums.
        canonical = {
            "album": album.get("title"),
            "albumartist": album.get("artist"),
            "artist": _format_artist(track, album),
        }
        for k, want in canonical.items():
            if not want:
                continue
            if audio.get(k) != [want]:
                audio[k] = want
                added.append(k)

        artist_names = _artist_names(track, album)
        if artist_names and "artists" not in audio:
            audio["artists"] = artist_names
            added.append("artists")

        # Migrate existing files: if lyrics=plain but syncedlyrics=LRC,
        # promote LRC to lyrics so Navidrome serves it as synced via API.
        synced_val = next(iter(audio.get("syncedlyrics") or []), "")
        lyrics_val = next(iter(audio.get("lyrics") or []), "")
        if synced_val and lyrics_val and not lyrics_val.lstrip().startswith("["):
            # lyrics is plain text, syncedlyrics is LRC → fix layout
            if "unsyncedlyrics" not in audio:
                audio["unsyncedlyrics"] = lyrics_val
            audio["lyrics"] = synced_val
            added.append("lyrics→lrc")

        elif "lyrics" not in audio and "syncedlyrics" not in audio and "lrclibchecked" not in audio:
            lyrics = await fetch_lyrics(
                track["title"], track["artist"], album["title"], track["duration"],
            )
            if lyrics:
                synced = lyrics.get("syncedLyrics")
                plain = lyrics.get("plainLyrics")
                if synced:
                    audio["lyrics"] = synced
                    audio["syncedlyrics"] = synced
                    added.append("syncedlyrics")
                    if plain:
                        audio["unsyncedlyrics"] = plain
                        added.append("unsyncedlyrics")
                elif plain:
                    audio["lyrics"] = plain
                    added.append("lyrics")
            else:
                audio["lrclibchecked"] = "1"

        if added:
            audio.save()
    except Exception as e:
        logger.warning("Could not patch FLAC tags for %s: %s", filepath, e)
    return added


async def _patch_m4a_tags(filepath: str, track: dict, album: dict) -> list[str]:
    added = []
    try:
        audio = MP4(filepath)

        album_id = album.get("id", "")
        if album_id:
            new_comment = _comment_value(album_id)
            if audio.get("\xa9cmt") != [new_comment]:
                audio["\xa9cmt"] = [new_comment]
                added.append("comment")

        # Normalize album/albumartist/artist casing — same reason as FLAC patch.
        canonical = {
            "\xa9alb": album.get("title"),
            "aART": album.get("artist"),
            "\xa9ART": _format_artist(track, album),
        }
        for k, want in canonical.items():
            if not want:
                continue
            if audio.get(k) != [want]:
                audio[k] = [want]
                added.append({"\xa9alb": "album", "aART": "albumartist",
                              "\xa9ART": "artist"}.get(k, k))

        artists_key = "----:com.apple.iTunes:ARTISTS"
        artist_names = _artist_names(track, album)
        if artist_names and artists_key not in audio:
            audio[artists_key] = [MP4FreeForm(name.encode("utf-8")) for name in artist_names]
            added.append("artists")

        lrclib_key = "----:com.apple.iTunes:LRCLIBCHECKED"
        has_lyrics = "\xa9lyr" in audio
        has_checked = lrclib_key in audio

        if not has_lyrics and not has_checked:
            lyrics = await fetch_lyrics(
                track["title"], track["artist"], album["title"], track["duration"],
            )
            if lyrics:
                if lyrics.get("plainLyrics"):
                    audio["\xa9lyr"] = [lyrics["plainLyrics"]]
                    added.append("lyrics")
                if lyrics.get("syncedLyrics"):
                    audio["----:com.apple.iTunes:SYNCEDLYRICS"] = [
                        MP4FreeForm(lyrics["syncedLyrics"].encode("utf-8"))
                    ]
                    added.append("syncedlyrics")
            else:
                audio[lrclib_key] = [MP4FreeForm(b"1")]

        if added:
            audio.save()
    except Exception as e:
        logger.warning("Could not patch M4A tags for %s: %s", filepath, e)
    return added


async def _patch_mp3_tags(filepath: str, track: dict, album: dict) -> list[str]:
    added = []
    try:
        mp3 = MP3(filepath)
        if mp3.tags is None:
            mp3.add_tags()
        audio = mp3.tags

        album_id = album.get("id", "")
        if album_id:
            new_comment = _comment_value(album_id)
            existing_comm = audio.getall("COMM")
            existing_text = (existing_comm[0].text[0]
                             if existing_comm and existing_comm[0].text else "")
            if existing_text != new_comment:
                # Wipe stale COMM frames; add canonical one
                for f in list(existing_comm):
                    audio.delall(f.HashKey)
                audio.add(COMM(encoding=3, lang="eng", desc="", text=new_comment))
                added.append("comment")

        canonical = {
            "TALB": (TALB, album.get("title")),
            "TPE2": (TPE2, album.get("artist")),
            "TPE1": (TPE1, _format_artist(track, album)),
        }
        for fid, (cls, want) in canonical.items():
            if not want:
                continue
            current = _id3_get_text(audio, fid)
            if current != want:
                audio.add(cls(encoding=3, text=want))
                added.append({"TALB": "album", "TPE2": "albumartist",
                              "TPE1": "artist"}[fid])

        artist_names = _artist_names(track, album)
        has_artists = any(f.desc == "ARTISTS" for f in audio.getall("TXXX"))
        if artist_names and not has_artists:
            audio.add(TXXX(encoding=3, desc="ARTISTS", text=artist_names))
            added.append("artists")

        has_lyrics = bool(audio.getall("USLT"))
        has_checked = any(f.desc == "LRCLIBCHECKED" for f in audio.getall("TXXX"))

        if not has_lyrics and not has_checked:
            lyrics = await fetch_lyrics(
                track["title"], track["artist"], album["title"], track["duration"],
            )
            if lyrics:
                synced = lyrics.get("syncedLyrics")
                plain = lyrics.get("plainLyrics")
                if synced:
                    audio.add(USLT(encoding=3, lang="eng", desc="", text=plain or synced))
                    audio.add(TXXX(encoding=3, desc="SYNCEDLYRICS", text=synced))
                    added.append("syncedlyrics")
                elif plain:
                    audio.add(USLT(encoding=3, lang="eng", desc="", text=plain))
                    added.append("lyrics")
            else:
                audio.add(TXXX(encoding=3, desc="LRCLIBCHECKED", text="1"))

        if added:
            mp3.save(v2_version=4)
    except Exception as e:
        logger.warning("Could not patch MP3 tags for %s: %s", filepath, e)
    return added


def append_genres(filepath: str, new_genres: list[str]) -> bool:
    """Add ``new_genres`` to a file's GENRE / TCON / ©gen tag in place,
    leaving everything else alone. Returns True when something changed.
    Used by the Last.fm-only branch — the file isn't on Deezer, so we
    can't safely rewrite the canonical fields, but adding fine-grained
    genre tags on top of whatever's already there is safe.
    """
    ext = os.path.splitext(filepath)[1].lower()
    try:
        if ext == ".flac":
            audio = FLAC(filepath)
            current = list(audio.get("genre") or [])
            added = _dedupe_names(new_genres, current)
            if not added:
                return False
            audio["genre"] = current + added
            audio.save()
            return True
        if ext == ".m4a":
            audio = MP4(filepath)
            current = list(audio.get("\xa9gen") or [])
            current_str = current[0] if current else ""
            existing_set = {g.strip().lower() for g in current_str.split(";") if g.strip()}
            added = _dedupe_names(new_genres, existing_set)
            if not added:
                return False
            merged = "; ".join(([current_str] if current_str else []) + added)
            audio["\xa9gen"] = [merged]
            audio.save()
            return True
        if ext == ".mp3":
            from mutagen.id3 import TCON
            try:
                tags = ID3(filepath)
            except ID3NoHeaderError:
                tags = ID3()
            tcon = tags.get("TCON")
            current = list(tcon.text) if tcon else []
            added = _dedupe_names(new_genres, current)
            if not added:
                return False
            tags.add(TCON(encoding=3, text=current + added))
            tags.save(filepath, v2_version=4)
            return True
    except Exception:
        logger.warning("Genre-only append failed: %s", filepath, exc_info=True)
    return False


def write_import_tags(filepath: str, track: dict, album: dict,
                      cover_data: bytes | None, lyrics: dict | None, ext: str):
    """Apply release tags while retaining supplied artwork and lyric fields."""
    def is_media(key):
        key = str(key).casefold()
        return (key in {"covr", "©lyr", "lyrics", "syncedlyrics", "unsyncedlyrics"}
                or key.startswith(("apic", "uslt", "sylt"))
                or "syncedlyrics" in key)

    # The caller supplies the staged source format because the copy ends in .tmp.
    reader = _audio_reader(ext)
    original = reader(filepath)
    saved = {key: deepcopy(value) for key, value in (original.tags or {}).items()
             if is_media(key)}
    pictures = deepcopy(getattr(original, "pictures", []))
    has_art = pictures or any(str(key).casefold() == "covr" or str(key).casefold().startswith("apic")
                              for key in saved)
    has_lyrics = any(str(key).casefold() != "covr" and not str(key).casefold().startswith("apic")
                     for key in saved)
    write_tags(filepath, track, album,
               cover_data=None if has_art else cover_data,
               lyrics=None if has_lyrics else lyrics,
               mode="replace", audio_format=ext, raise_on_error=True)
    if not saved and not pictures:
        return
    updated = reader(filepath)
    if updated.tags is None:
        updated.add_tags()
    for key, value in saved.items():
        updated.tags[key] = value
    if pictures:
        updated.clear_pictures()
        for picture in pictures:
            updated.add_picture(picture)
    updated.save()
