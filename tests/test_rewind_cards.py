"""Tests for pure-Pillow 9:16 Rewind PNG card renderer (rewind_cards.py)."""

import io

from PIL import Image

import analytics
import config
import rewind_cards


def _sample_report(period_key: str = "year:2026") -> analytics.ListeningReport:
    return analytics.ListeningReport(
        period_key=period_key,
        period_label="Rewind '26" if period_key.startswith("year:") else f"{period_key.title()} · Last 7d",
        short_year="2026",
        total_plays=1240,
        total_duration_secs=1240 * 240,
        unique_artists=84,
        unique_albums=156,
        unique_tracks=512,
        streamed_bytes=42 * (1024 ** 3),
        lossless_plays=1190,
        longest_streak_days=27,
        top_artists=[
            analytics.ArtistStat("Кино", 240, 240 * 250, "alb1", "Kino/Blood/01.flac"),
            analytics.ArtistStat("Boards of Canada", 180, 180 * 230, "alb2", ""),
            analytics.ArtistStat("Burial", 130, 130 * 260, "alb3", ""),
            analytics.ArtistStat("Radiohead", 95, 95 * 240, "alb4", ""),
            analytics.ArtistStat("Björk", 80, 80 * 250, "alb5", ""),
        ],
        top_albums=[
            analytics.AlbumStat("alb1", "Группа крови", "Кино", 180, 180 * 250, "Kino/Blood/01.flac"),
            analytics.AlbumStat("alb2", "Geogaddi", "Boards of Canada", 120, 120 * 220, ""),
            analytics.AlbumStat("alb3", "Untrue", "Burial", 95, 95 * 260, ""),
            analytics.AlbumStat("alb4", "In Rainbows", "Radiohead", 75, 75 * 240, ""),
            analytics.AlbumStat("alb5", "Homogenic", "Björk", 60, 60 * 250, ""),
        ],
        top_tracks=[
            analytics.TrackStat("s1", "Группа крови", "Кино", "Группа крови", "alb1", 72, 72 * 285, "Kino/Blood/01.flac"),
            analytics.TrackStat("s2", "Roygbiv", "Boards of Canada", "MHTRTC", "alb2", 55, 55 * 151, ""),
            analytics.TrackStat("s3", "Archangel", "Burial", "Untrue", "alb3", 48, 48 * 238, ""),
            analytics.TrackStat("s4", "Weird Fishes", "Radiohead", "In Rainbows", "alb4", 41, 41 * 318, ""),
            analytics.TrackStat("s5", "Jóga", "Björk", "Homogenic", "alb5", 36, 36 * 305, ""),
        ],
        top_genres=[
            analytics.GenreStat("Post-Punk", 320, "alb1", "Kino/Blood/01.flac"),
            analytics.GenreStat("IDM", 250, "alb2", ""),
            analytics.GenreStat("Electronic", 190, "alb3", ""),
            analytics.GenreStat("Alternative Rock", 140, "alb4", ""),
            analytics.GenreStat("Art Pop", 110, "alb5", ""),
        ],
        monthly_top_artists=[
            analytics.MonthTopArtist(m, lbl, "Кино" if m % 2 else "Boards of Canada", 40, "alb1", "Kino/Blood/01.flac")
            for m, lbl in enumerate(
                ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
                start=1,
            )
        ],
        playlist_song_ids=["s1", "s2", "s3"],
    )


def _assert_valid_9_16_png(png_bytes: bytes) -> None:
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    with Image.open(io.BytesIO(png_bytes)) as im:
        assert im.size == (1080, 1920)
        assert im.mode == "RGB"


def test_dissolve_alpha_ramp_is_smooth_and_monotonic():
    vals = [rewind_cards._interp_dissolve_alpha(i / 100.0) for i in range(101)]
    assert vals[0] == 0
    assert vals[-1] == 255
    assert all(vals[i] <= vals[i + 1] for i in range(100))
    # No sudden jump > 10 alpha units between adjacent 1% steps
    assert max(vals[i + 1] - vals[i] for i in range(100)) <= 10


async def test_render_week_month_and_year_cards_offline(tmp_path, monkeypatch):
    music = tmp_path / "music"
    album_dir = music / "Kino" / "Blood"
    album_dir.mkdir(parents=True)
    # Create a real local cover image so photo dissolve path is exercised
    Image.new("RGB", (600, 600), (140, 70, 95)).save(album_dir / "cover.jpg")

    monkeypatch.setattr(config, "MUSIC_DIR", str(music))
    monkeypatch.setattr(config, "PORTRAIT_CACHE_DIR", str(tmp_path / "portraits"))
    monkeypatch.setattr(config, "REWIND_BRAND", "eeegoloauq/music-bot")

    week_cards = await rewind_cards.render_rewind_cards(
        _sample_report("week"), allow_network=False
    )
    assert len(week_cards) == 1
    _assert_valid_9_16_png(week_cards[0][1])

    month_cards = await rewind_cards.render_rewind_cards(
        _sample_report("month"), allow_network=False
    )
    assert len(month_cards) == 3
    for _, png in month_cards:
        _assert_valid_9_16_png(png)

    year_cards = await rewind_cards.render_rewind_cards(
        _sample_report("year:2026"), allow_network=False
    )
    assert len(year_cards) == 8
    for _, png in year_cards:
        _assert_valid_9_16_png(png)

    # Empty REWIND_BRAND renders cleanly too
    monkeypatch.setattr(config, "REWIND_BRAND", "")
    single = await rewind_cards.render_rewind_cards(
        _sample_report("week"), allow_network=False
    )
    _assert_valid_9_16_png(single[0][1])
