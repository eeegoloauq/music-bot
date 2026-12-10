"""Unit and integration tests for album-level upload track matching."""

import struct

from mutagen.flac import FLAC

import upload_import
from upload_matcher import _canonical_key, _strip_edition_suffixes, match_staged_tracks


def _make_flac(path, *, duration_secs: float = 180.0, title: str = "",
               tracknumber: str = "", discnumber: str = "", isrc: str = ""):
    """Write a minimal valid FLAC header with exact sample count (duration) and optional tags."""
    sample_rate = 44100
    total_samples = int(round(sample_rate * duration_secs))
    streaminfo = bytearray(34)
    struct.pack_into(">HH", streaminfo, 0, 4096, 4096)
    val = (sample_rate << 44) | (1 << 41) | (15 << 36) | (total_samples & ((1 << 36) - 1))
    streaminfo[10:18] = val.to_bytes(8, "big")
    header = b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(streaminfo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header)

    if any((title, tracknumber, discnumber, isrc)):
        af = FLAC(str(path))
        if title:
            af["title"] = [title]
        if tracknumber:
            af["tracknumber"] = [tracknumber]
        if discnumber:
            af["discnumber"] = [discnumber]
        if isrc:
            af["isrc"] = [isrc]
        af.save()


def test_strip_edition_suffixes_and_canonical_key():
    assert _canonical_key("California Girls (Remix/Remastered 2003)") == "california girls"
    assert _canonical_key("I Get Around (Remastered 2001)") == "i get around"
    assert _canonical_key("Surfin' Safari (Mono/Remastered 2001)") == "surfin safari"
    assert _canonical_key("Surfin' Safari (Mono)") == "surfin safari"
    assert _canonical_key("Surfin' U.S.A. (Remastered 2001)") == "surfin usa"
    assert _canonical_key("Surfin' U.S.A.") == "surfin usa"
    assert _canonical_key("When I Grow Up (To Be A Man) (Mono/Remastered 2001)") == "when i grow up to be a man"
    assert _canonical_key("When I Grow Up (To Be A Man)") == "when i grow up to be a man"
    assert _canonical_key("Do You Wanna Dance? (US)") == "do you wanna dance"
    assert _canonical_key("Rock & Roll Music") == _canonical_key("Rock And Roll Music")
    assert _canonical_key("Song - 2012 Remaster") == "song"
    assert _canonical_key("Racine carrée") == "racine carree"
    # Bare year title is preserved rather than stripped to empty
    assert _strip_edition_suffixes("(2001)") == "(2001)"


def test_beach_boys_untagged_remaster_album_matches_all_tracks(tmp_path):
    """Real-world case: untagged FLACs with clean filenames vs Deezer remaster titles."""
    tracks = [
        {"title": "California Girls (Remix/Remastered 2003)", "trackNumber": 1, "discNumber": 1, "duration": 164},
        {"title": "I Get Around (Remastered 2001)", "trackNumber": 2, "discNumber": 1, "duration": 134},
        {"title": "Surfin' Safari (Mono/Remastered 2001)", "trackNumber": 3, "discNumber": 1, "duration": 126},
        {"title": "Surfin' U.S.A. (Remastered 2001)", "trackNumber": 4, "discNumber": 1, "duration": 149},
        {"title": "When I Grow Up (To Be A Man) (Mono/Remastered 2001)", "trackNumber": 12, "discNumber": 1, "duration": 122},
        {"title": "Dance, Dance, Dance (2003 Stereo Mix)", "trackNumber": 20, "discNumber": 1, "duration": 122},
        {"title": "Do You Wanna Dance? (Remastered 2001)", "trackNumber": 22, "discNumber": 1, "duration": 141},
    ]
    files = [
        ("01. The Beach Boys - California Girls.flac", 164.0),
        ("02. The Beach Boys - I Get Around.flac", 134.0),
        ("03. The Beach Boys - Surfin' Safari (Mono).flac", 126.0),
        ("04. The Beach Boys - Surfin' U.S.A..flac", 149.0),
        ("12. The Beach Boys - When I Grow Up (To Be A Man).flac", 122.0),
        ("20. The Beach Boys - Dance, Dance, Dance (2003 Stereo Mix).flac", 122.0),
        ("22. The Beach Boys - Do You Wanna Dance? (US).flac", 141.0),
    ]
    for fname, dur in files:
        _make_flac(tmp_path / fname, duration_secs=dur)

    matched = match_staged_tracks(str(tmp_path), tracks)
    assert len(matched) == len(tracks)
    for idx, (fname, _) in enumerate(files):
        assert matched[idx].endswith(fname)


def test_distinct_variants_do_not_cross_match_studio_tracks(tmp_path):
    tracks = [
        {"title": "Heroes", "trackNumber": 1, "discNumber": 1, "duration": 215},
        {"title": "Heroes (Live)", "trackNumber": 2, "discNumber": 1, "duration": 290},
    ]
    _make_flac(tmp_path / "02. Artist - Heroes (Live).flac", duration_secs=290.0)
    _make_flac(tmp_path / "03. Artist - Heroes (Demo).flac", duration_secs=210.0)

    matched = match_staged_tracks(str(tmp_path), tracks)
    assert 0 not in matched  # Demo must not hijack studio track
    assert matched[1].endswith("02. Artist - Heroes (Live).flac")


def test_duplicate_base_titles_resolved_by_track_number_and_duration(tmp_path):
    tracks = [
        {"title": "Intro (2001 Remaster)", "trackNumber": 1, "discNumber": 1, "duration": 90},
        {"title": "Intro (Extended Mix)", "trackNumber": 5, "discNumber": 1, "duration": 240},
    ]
    _make_flac(tmp_path / "01. Artist - Intro.flac", duration_secs=90.0)
    _make_flac(tmp_path / "05. Artist - Intro.flac", duration_secs=240.0)

    matched = match_staged_tracks(str(tmp_path), tracks)
    assert matched[0].endswith("01. Artist - Intro.flac")
    assert matched[1].endswith("05. Artist - Intro.flac")


def test_fuzzy_title_and_transliteration_duration_fallback(tmp_path):
    tracks = [
        {"title": "Привет", "trackNumber": 1, "discNumber": 1, "duration": 214},
        {"title": "Don't Worry Baby", "trackNumber": 2, "discNumber": 1, "duration": 168},
    ]
    # Track 1: transliterated filename, exact track number + tight duration on matching count
    _make_flac(tmp_path / "01. Artist - Privet.flac", duration_secs=214.5)
    # Track 2: minor typo in filename
    _make_flac(tmp_path / "02. Artist - Dont Wory Baby.flac", duration_secs=168.0)

    matched = match_staged_tracks(str(tmp_path), tracks)
    assert matched[0].endswith("01. Artist - Privet.flac")
    assert matched[1].endswith("02. Artist - Dont Wory Baby.flac")


def test_partial_upload_unrelated_file_not_misfiled_by_track_number(tmp_path):
    tracks = [
        {"title": "Opening", "trackNumber": 1, "discNumber": 1, "duration": 180},
        {"title": "Missing Song", "trackNumber": 2, "discNumber": 1, "duration": 180},
        {"title": "Finale", "trackNumber": 3, "discNumber": 1, "duration": 180},
    ]
    # Partial upload (2 files for 3 tracks): track 2 is an unrelated song with same duration
    _make_flac(tmp_path / "01. Artist - Opening.flac", duration_secs=180.0)
    _make_flac(tmp_path / "02. Artist - Completely Unrelated Bonus.flac", duration_secs=180.0)

    matched = match_staged_tracks(str(tmp_path), tracks)
    assert matched == {0: str(tmp_path / "01. Artist - Opening.flac")}


def test_multidisc_directories_resolve_same_track_numbers(tmp_path):
    tracks = [
        {"title": "Theme (Remastered)", "trackNumber": 1, "discNumber": 1, "duration": 120},
        {"title": "Theme (Remastered)", "trackNumber": 1, "discNumber": 2, "duration": 125},
    ]
    _make_flac(tmp_path / "Disc 1" / "01. Artist - Theme.flac", duration_secs=120.0)
    _make_flac(tmp_path / "Disc 2" / "01. Artist - Theme.flac", duration_secs=125.0)

    matched = match_staged_tracks(str(tmp_path), tracks)
    assert matched[0].endswith("Disc 1/01. Artist - Theme.flac")
    assert matched[1].endswith("Disc 2/01. Artist - Theme.flac")


async def test_import_staged_album_files_untagged_remaster_tracks(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    music = tmp_path / "music"
    music.mkdir()
    _make_flac(staging / "01. The Beach Boys - California Girls.flac", duration_secs=164.0)
    _make_flac(staging / "02. The Beach Boys - I Get Around.flac", duration_secs=134.0)

    album = {
        "id": "299377",
        "artist": "The Beach Boys",
        "title": "Sounds Of Summer",
        "cover_uuid": "",
        "numberOfVolumes": 1,
        "tracks": [
            {"id": "1", "title": "California Girls (Remix/Remastered 2003)",
             "artist": "The Beach Boys", "trackNumber": 1, "discNumber": 1, "duration": 164},
            {"id": "2", "title": "I Get Around (Remastered 2001)",
             "artist": "The Beach Boys", "trackNumber": 2, "discNumber": 1, "duration": 134},
        ],
    }

    async def no_cover(_uuid, _dir):
        return None

    async def no_lyrics(*a, **k):
        return None

    monkeypatch.setattr(upload_import, "_download_cover", no_cover)
    monkeypatch.setattr(upload_import.metadata, "fetch_lyrics", no_lyrics)
    monkeypatch.setattr(upload_import, "write_import_tags", lambda *a, **k: None)
    monkeypatch.setattr(upload_import, "restore_sample_count", lambda _path: 0)

    result = await upload_import.import_staged_album(album, str(staging), str(music))
    assert result["downloaded"] == 2
    assert result["failed"] == []
    assert result["leftover_files"] == []
    assert not staging.exists()
