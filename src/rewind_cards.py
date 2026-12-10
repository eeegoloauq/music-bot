"""Pure-Pillow 9:16 (1080x1920) editorial Rewind PNG card renderer.

Follows the visual specification in ``docs/phase3-spec.md``:
- Single bundled sans-serif font (``Inter.ttf``) with Latin + Cyrillic support.
- Editorial layout in the upper ~12%-68% with zero boxes, borders, footers,
  em-dashes, or rank numbers.
- Seamless multi-stop vertical photo dissolve at the bottom of photo cards.
- Deezer artist portraits (``picture_xl``) with local disk cache and album-art
  fallback.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
from pathlib import Path
from typing import Iterable

import aiohttp
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

import analytics
import config
from metadata import client as meta_client
from metadata import deezer
import navidrome

logger = logging.getLogger(__name__)

WIDTH = 1080
HEIGHT = 1920
LEFT_PAD = 76
RIGHT_PAD = 76
TOP_BAR_Y = 86

_FONT_PATH = Path(__file__).resolve().parent / "assets" / "fonts" / "Inter.ttf"
_COVER_CANDIDATES = ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "folder.png")
_IMAGE_TIMEOUT = aiohttp.ClientTimeout(total=12)

# Multi-stop vertical alpha ramp for seamless top-edge photo dissolve:
# (progress 0.0..1.0 along the fade band -> alpha 0.0..1.0)
_DISSOLVE_STOPS: tuple[tuple[float, float], ...] = (
    (0.00, 0.00),
    (0.20, 0.03),
    (0.40, 0.18),
    (0.62, 0.52),
    (0.84, 0.86),
    (1.00, 1.00),
)


# --- Font helpers -----------------------------------------------------------

def _font(size: int, weight: int = 400) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load bundled Inter variable font at ``size`` and ``weight`` (100..900)."""
    if _FONT_PATH.is_file():
        f = ImageFont.truetype(str(_FONT_PATH), size=size)
        try:
            opsz = max(14, min(32, size))
            f.set_variation_by_axes([opsz, max(100, min(900, weight))])
        except Exception:
            pass
        return f
    return ImageFont.load_default()


def _truncate_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> str:
    """Trim ``text`` with an ellipsis so it fits within ``max_width`` px."""
    s = (text or "").strip()
    if not s:
        return ""
    if draw.textlength(s, font=font) <= max_width:
        return s
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(s[:mid].rstrip() + "...", font=font) <= max_width:
            lo = mid
        else:
            hi = mid - 1
    return s[:lo].rstrip() + "..." if lo > 0 else "..."


def _fmt_int(n: int) -> str:
    return f"{int(n):,}"


# --- Color & image composition primitives ----------------------------------

def _sample_muted_dominant(img: Image.Image) -> tuple[int, int, int]:
    """Extract a dark, muted dominant RGB tone from ``img`` for readable text."""
    small = img.convert("RGB").resize((48, 48), Image.Resampling.BILINEAR)
    # Sample upper-middle region so top atmosphere echoes the subject
    crop = small.crop((0, 0, 48, 36))
    pixels = list(crop.get_flattened_data() if hasattr(crop, "get_flattened_data") else crop.getdata())
    if not pixels:
        return (26, 30, 38)
    r = sum(p[0] for p in pixels) / len(pixels)
    g = sum(p[1] for p in pixels) / len(pixels)
    b = sum(p[2] for p in pixels) / len(pixels)
    # Desaturate slightly toward luminance and darken to keep white copy crisp
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    r = r * 0.72 + lum * 0.28
    g = g * 0.72 + lum * 0.28
    b = b * 0.72 + lum * 0.28
    scale = 0.34 if lum > 110 else 0.48
    return (
        max(14, min(72, int(r * scale))),
        max(16, min(76, int(g * scale))),
        max(20, min(84, int(b * scale))),
    )


def _vertical_gradient(
    width: int,
    height: int,
    top_rgb: tuple[int, int, int],
    bottom_rgb: tuple[int, int, int],
) -> Image.Image:
    """Create a smooth vertical RGB gradient canvas."""
    strip = Image.new("RGB", (1, height))
    px = strip.load()
    denom = max(height - 1, 1)
    for y in range(height):
        t = y / denom
        # Ease slightly for smoother midtone transition
        t = t * t * (3.0 - 2.0 * t)
        px[0, y] = (
            int(top_rgb[0] + (bottom_rgb[0] - top_rgb[0]) * t),
            int(top_rgb[1] + (bottom_rgb[1] - top_rgb[1]) * t),
            int(top_rgb[2] + (bottom_rgb[2] - top_rgb[2]) * t),
        )
    return strip.resize((width, height), Image.Resampling.BILINEAR)


def _interp_dissolve_alpha(t: float) -> int:
    """Evaluate multi-stop alpha ramp at normalized position ``t`` in [0, 1]."""
    if t <= 0.0:
        return 0
    if t >= 1.0:
        return 255
    for i in range(len(_DISSOLVE_STOPS) - 1):
        t0, a0 = _DISSOLVE_STOPS[i]
        t1, a1 = _DISSOLVE_STOPS[i + 1]
        if t0 <= t <= t1:
            local = (t - t0) / max(t1 - t0, 1e-6)
            # Smoothstep between stops to avoid any Mach banding
            local = local * local * (3.0 - 2.0 * local)
            alpha = a0 + (a1 - a0) * local
            return max(0, min(255, int(round(alpha * 255))))
    return 255


def _build_photo_dissolve_canvas(
    hero: Image.Image | None,
    *,
    hero_height_ratio: float = 0.60,
    fade_band_ratio: float = 0.62,
    fallback_top: tuple[int, int, int] = (24, 30, 42),
    fallback_bottom: tuple[int, int, int] = (14, 18, 26),
) -> Image.Image:
    """Build a 1080x1920 RGBA canvas with seamless bottom-anchored hero dissolve."""
    if hero is None:
        return _vertical_gradient(WIDTH, HEIGHT, fallback_top, fallback_bottom).convert("RGBA")

    dom = _sample_muted_dominant(hero)
    top_tone = (max(10, dom[0] - 8), max(12, dom[1] - 8), max(16, dom[2] - 6))
    bot_tone = (min(96, dom[0] + 12), min(96, dom[1] + 12), min(104, dom[2] + 14))
    base = _vertical_gradient(WIDTH, HEIGHT, top_tone, bot_tone).convert("RGBA")

    # Soft full-bleed blurred ambient wash at low opacity
    ambient = ImageOps.fit(
        hero.convert("RGB"), (WIDTH, HEIGHT),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.35),
    ).filter(ImageFilter.GaussianBlur(radius=72)).convert("RGBA")
    ambient.putalpha(82)
    base = Image.alpha_composite(base, ambient)

    # Crisp unblurred hero anchored at the bottom
    hero_h = max(600, min(int(HEIGHT * hero_height_ratio), HEIGHT - 200))
    crisp = ImageOps.fit(
        hero.convert("RGB"), (WIDTH, hero_h),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.28),
    ).convert("RGBA")

    fade_h = max(120, int(hero_h * fade_band_ratio))
    mask_strip = Image.new("L", (1, hero_h), 255)
    mpx = mask_strip.load()
    for y in range(fade_h):
        mpx[0, y] = _interp_dissolve_alpha(y / max(fade_h - 1, 1))
    mask = mask_strip.resize((WIDTH, hero_h), Image.Resampling.BILINEAR)
    crisp.putalpha(mask)

    layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    layer.paste(crisp, (0, HEIGHT - hero_h))
    return Image.alpha_composite(base, layer)


def _circle_crop(img: Image.Image | None, size: int) -> Image.Image:
    """Return a ``size x size`` RGBA circular avatar with antialiasing."""
    if img is None:
        out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(out)
        d.ellipse((0, 0, size - 1, size - 1), fill=(255, 255, 255, 42))
        return out
    fitted = ImageOps.fit(
        img.convert("RGB"), (size, size),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.25),
    ).convert("RGBA")
    # Supersampled 2x mask for smooth edges
    mask = Image.new("L", (size * 2, size * 2), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 2 - 1, size * 2 - 1), fill=255)
    mask = mask.resize((size, size), Image.Resampling.LANCZOS)
    fitted.putalpha(mask)
    return fitted


def _rounded_crop(img: Image.Image | None, size: int, radius: int = 16) -> Image.Image:
    """Return a ``size x size`` RGBA rounded-square album/track cover."""
    if img is None:
        out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(out)
        d.rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=(255, 255, 255, 42))
        return out
    fitted = ImageOps.fit(
        img.convert("RGB"), (size, size),
        method=Image.Resampling.LANCZOS,
    ).convert("RGBA")
    mask = Image.new("L", (size * 2, size * 2), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, size * 2 - 1, size * 2 - 1), radius=radius * 2, fill=255
    )
    mask = mask.resize((size, size), Image.Resampling.LANCZOS)
    fitted.putalpha(mask)
    return fitted




class _AlphaDraw:
    """Alpha-compositing text drawer for RGBA canvases (Pillow's Draw(RGBA) overwrites alpha)."""

    def __init__(self, canvas: Image.Image):
        self._canvas = canvas
        self._measure = ImageDraw.Draw(canvas)

    def textlength(self, text: str, font=None) -> float:
        return self._measure.textlength(text, font=font)

    def text(self, xy, text: str, *, font=None, fill=(255, 255, 255, 255), **kwargs) -> None:
        if not text:
            return
        layer = Image.new("RGBA", self._canvas.size, (0, 0, 0, 0))
        ImageDraw.Draw(layer).text(xy, text, font=font, fill=fill, **kwargs)
        self._canvas.alpha_composite(layer)


def _paste_with_shadow(
    canvas: Image.Image,
    item: Image.Image,
    xy: tuple[int, int],
    *,
    blur: int = 16,
    offset: tuple[int, int] = (0, 8),
    opacity: int = 90,
) -> None:
    """Composite an RGBA avatar/cover onto ``canvas`` with a soft drop shadow."""
    alpha = item.getchannel("A")
    shadow_alpha = alpha.point(lambda a: (a * opacity) // 255)
    pad = blur * 2
    sw, sh = item.width + pad * 2, item.height + pad * 2
    shadow = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    solid = Image.new("RGBA", item.size, (0, 0, 0, 255))
    solid.putalpha(shadow_alpha)
    shadow.paste(solid, (pad, pad))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=blur))
    sx = xy[0] - pad + offset[0]
    sy = xy[1] - pad + offset[1]
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer.paste(shadow, (sx, sy))
    blended = Image.alpha_composite(canvas, layer)
    canvas.paste(blended)
    canvas.alpha_composite(item, xy)


def _draw_top_bar(canvas: Image.Image, period_label: str) -> None:
    """Render top-left period label and optional top-right brand."""
    draw = _AlphaDraw(canvas)
    f_left = _font(32, weight=600)
    f_right = _font(28, weight=500)
    draw.text((LEFT_PAD, TOP_BAR_Y), period_label, font=f_left, fill=(255, 255, 255, 215))
    brand = (config.REWIND_BRAND or "").strip()
    if brand:
        bw = draw.textlength(brand, font=f_right)
        draw.text(
            (WIDTH - RIGHT_PAD - bw, TOP_BAR_Y + 3),
            brand,
            font=f_right,
            fill=(255, 255, 255, 145),
        )


def _to_png_bytes(canvas: Image.Image) -> bytes:
    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


# --- Artwork & portrait fetching with local cache --------------------------

def _load_image_bytes(data: bytes | None) -> Image.Image | None:
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as im:
            return im.convert("RGB")
    except Exception:
        return None


def _local_cover_from_path(sample_path: str) -> Image.Image | None:
    if not sample_path:
        return None
    candidates = [sample_path]
    if not os.path.isabs(sample_path):
        candidates.append(os.path.join(config.MUSIC_DIR, sample_path))
    for p in candidates:
        folder = os.path.dirname(p)
        if not folder or not os.path.isdir(folder):
            continue
        for cname in _COVER_CANDIDATES:
            cpath = os.path.join(folder, cname)
            if os.path.isfile(cpath):
                try:
                    with Image.open(cpath) as im:
                        return im.convert("RGB")
                except Exception:
                    continue
    return None


async def _download_bytes(url: str) -> bytes | None:
    if not url:
        return None
    try:
        session = await meta_client._get_session()
        async with session.get(url, timeout=_IMAGE_TIMEOUT) as resp:
            if resp.status == 200:
                return await resp.read()
    except Exception as exc:
        logger.debug("Image fetch failed for %s: %s", url, exc)
    return None


class _AssetResolver:
    """Per-render cache for album covers and Deezer artist portraits."""

    def __init__(self, *, allow_network: bool = True):
        self.allow_network = allow_network
        self._covers: dict[str, Image.Image | None] = {}
        self._portraits: dict[str, Image.Image | None] = {}

    async def album_cover(self, album_id: str, sample_path: str = "") -> Image.Image | None:
        key = album_id or sample_path
        if not key:
            return None
        if key in self._covers:
            return self._covers[key]

        img = await asyncio.to_thread(_local_cover_from_path, sample_path)
        if img is None and self.allow_network and album_id and config.NAVI_LOGIN and config.NAVI_PASS:
            for cid in (f"al-{album_id}", album_id):
                try:
                    raw = await navidrome.get_cover_art(cid, size=800)
                    img = _load_image_bytes(raw)
                    if img is not None:
                        break
                except Exception:
                    continue
        self._covers[key] = img
        return img

    async def artist_portrait(
        self,
        artist_name: str,
        *,
        fallback_album_id: str = "",
        fallback_path: str = "",
    ) -> Image.Image | None:
        norm = " ".join((artist_name or "").split()).casefold()
        if not norm:
            return await self.album_cover(fallback_album_id, fallback_path)
        if norm in self._portraits:
            return self._portraits[norm]

        cache_dir = config.PORTRAIT_CACHE_DIR
        digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:20]
        cache_path = os.path.join(cache_dir, f"{digest}.jpg") if cache_dir else ""

        img: Image.Image | None = None
        if cache_path and os.path.isfile(cache_path):
            try:
                with Image.open(cache_path) as cached:
                    img = cached.convert("RGB")
            except Exception:
                img = None

        if img is None and self.allow_network:
            try:
                url = await deezer.get_artist_portrait_url(artist_name)
                if url:
                    raw = await _download_bytes(url)
                    img = _load_image_bytes(raw)
                    if img is not None and cache_path:
                        try:
                            os.makedirs(cache_dir, exist_ok=True)
                            img.save(cache_path, format="JPEG", quality=90)
                        except OSError:
                            pass
            except Exception as exc:
                logger.debug("Deezer portrait lookup failed for %s: %s", artist_name, exc)

        if img is None:
            img = await self.album_cover(fallback_album_id, fallback_path)

        self._portraits[norm] = img
        return img


# --- Individual card renderers ---------------------------------------------

def _render_card_1_your_year(
    report: analytics.ListeningReport,
    top_artist_img: Image.Image | None,
    genre_covers: list[Image.Image | None],
) -> bytes:
    """Card 1: Your YYYY (solid luminous teal gradient)."""
    canvas = _vertical_gradient(
        WIDTH, HEIGHT,
        top_rgb=(92, 174, 198),
        bottom_rgb=(32, 92, 114),
    ).convert("RGBA")
    _draw_top_bar(canvas, report.period_label)
    draw = _AlphaDraw(canvas)

    title_text = (
        f"Your {report.short_year}"
        if report.period_key.startswith("year:")
        else "Your Listening"
    )
    draw.text((LEFT_PAD, 226), title_text, font=_font(44, 600), fill=(255, 255, 255, 195))

    # Minutes (largest) -> hours (medium) -> days (smaller)
    y = 304
    draw.text((LEFT_PAD, y), f"{_fmt_int(report.total_minutes)} min", font=_font(132, 800), fill=(255, 255, 255, 255))
    y += 154
    draw.text((LEFT_PAD, y), f"{_fmt_int(report.total_hours)} hours", font=_font(72, 700), fill=(255, 255, 255, 225))
    y += 106
    draw.text((LEFT_PAD, y), f"{report.total_days:g} days", font=_font(46, 500), fill=(255, 255, 255, 185))
    y += 68
    counts_line = (
        f"{_fmt_int(report.unique_artists)} artists · "
        f"{_fmt_int(report.unique_albums)} albums · "
        f"{_fmt_int(report.total_plays)} plays"
    )
    draw.text(
        (LEFT_PAD, y),
        _truncate_text(draw, counts_line, _font(28, 500), WIDTH - LEFT_PAD - RIGHT_PAD),
        font=_font(28, 500),
        fill=(255, 255, 255, 165),
    )

    # #1 artist with inline circular portrait + that artist'''s own stats
    y = 752
    if report.top_artists:
        top = report.top_artists[0]
        draw.text((LEFT_PAD, y), "Top Artist", font=_font(30, 500), fill=(255, 255, 255, 165))
        y += 46
        avatar = _circle_crop(top_artist_img, 112)
        _paste_with_shadow(canvas, avatar, (LEFT_PAD, y))
        name_x = LEFT_PAD + 138
        max_w = WIDTH - name_x - RIGHT_PAD
        draw.text(
            (name_x, y + 10),
            _truncate_text(draw, top.name, _font(52, 700), max_w),
            font=_font(52, 700),
            fill=(255, 255, 255, 255),
        )
        artist_stats = f"{_fmt_int(top.minutes)} min · {_fmt_int(top.plays)} plays"
        draw.text(
            (name_x, y + 74),
            _truncate_text(draw, artist_stats, _font(28, 500), max_w),
            font=_font(28, 500),
            fill=(255, 255, 255, 190),
        )

    # Top-3 genres each with inline square album cover
    y = 995
    if report.top_genres:
        draw.text((LEFT_PAD, y), "Top Genres", font=_font(30, 500), fill=(255, 255, 255, 165))
        y += 50
        for idx, g in enumerate(report.top_genres[:3]):
            cov_img = genre_covers[idx] if idx < len(genre_covers) else None
            tile = _rounded_crop(cov_img, 76, radius=14)
            _paste_with_shadow(canvas, tile, (LEFT_PAD, y))
            gx = LEFT_PAD + 102
            draw.text(
                (gx, y + 14),
                _truncate_text(draw, g.name, _font(42, 600), WIDTH - gx - RIGHT_PAD),
                font=_font(42, 600),
                fill=(255, 255, 255, 240),
            )
            y += 98

    return _to_png_bytes(canvas)


def _render_card_2_top_artist(
    report: analytics.ListeningReport,
    hero_img: Image.Image | None,
) -> bytes:
    """Card 2: Top Artist (artist portrait dissolve)."""
    canvas = _build_photo_dissolve_canvas(hero_img, hero_height_ratio=0.62)
    _draw_top_bar(canvas, report.period_label)
    draw = _AlphaDraw(canvas)

    if not report.top_artists:
        return _to_png_bytes(canvas)
    top = report.top_artists[0]

    draw.text((LEFT_PAD, 232), "Top Artist", font=_font(36, 600), fill=(255, 255, 255, 185))

    avatar = _circle_crop(hero_img, 108)
    canvas.alpha_composite(avatar, (LEFT_PAD, 298))
    nx = LEFT_PAD + 132
    max_w = WIDTH - nx - RIGHT_PAD
    draw.text(
        (nx, 316),
        _truncate_text(draw, top.name, _font(64, 800), max_w),
        font=_font(64, 800),
        fill=(255, 255, 255, 255),
    )

    subtitle = f"rose to #1 out of {_fmt_int(report.unique_artists)} artists"
    draw.text(
        (LEFT_PAD, 444),
        _truncate_text(draw, subtitle, _font(36, 500), WIDTH - LEFT_PAD - RIGHT_PAD),
        font=_font(36, 500),
        fill=(255, 255, 255, 205),
    )

    draw.text(
        (LEFT_PAD, 536),
        f"{_fmt_int(top.minutes)} minutes",
        font=_font(76, 800),
        fill=(255, 255, 255, 255),
    )
    draw.text(
        (LEFT_PAD, 634),
        f"{_fmt_int(top.plays)} plays",
        font=_font(44, 600),
        fill=(255, 255, 255, 205),
    )
    return _to_png_bytes(canvas)


def _render_card_3_top_artists(
    report: analytics.ListeningReport,
    portraits: list[Image.Image | None],
) -> bytes:
    """Card 3: Top Artists (portrait dissolve, 5 artists, no rank numbers)."""
    hero = portraits[0] if portraits else None
    canvas = _build_photo_dissolve_canvas(hero, hero_height_ratio=0.56)
    _draw_top_bar(canvas, report.period_label)
    draw = _AlphaDraw(canvas)

    draw.text((LEFT_PAD, 224), "Top Artists", font=_font(58, 800), fill=(255, 255, 255, 255))

    y = 328
    for idx, artist in enumerate(report.top_artists[:5]):
        av = _circle_crop(portraits[idx] if idx < len(portraits) else None, 108)
        _paste_with_shadow(canvas, av, (LEFT_PAD, y))
        tx = LEFT_PAD + 136
        max_w = WIDTH - tx - RIGHT_PAD
        draw.text(
            (tx, y + 10),
            _truncate_text(draw, artist.name, _font(42, 700), max_w),
            font=_font(42, 700),
            fill=(255, 255, 255, 255),
        )
        meta = f"{_fmt_int(artist.minutes)} min · {_fmt_int(artist.plays)} plays"
        draw.text(
            (tx, y + 64),
            _truncate_text(draw, meta, _font(28, 500), max_w),
            font=_font(28, 500),
            fill=(255, 255, 255, 185),
        )
        y += 140
    return _to_png_bytes(canvas)


def _render_card_4_monthly(
    report: analytics.ListeningReport,
    hero_img: Image.Image | None,
    month_portraits: dict[int, Image.Image | None],
) -> bytes:
    """Card 4: Top Artist by Month (compact Jan..Dec vertical list)."""
    canvas = _build_photo_dissolve_canvas(hero_img, hero_height_ratio=0.54)
    _draw_top_bar(canvas, report.period_label)
    draw = _AlphaDraw(canvas)

    draw.text((LEFT_PAD, 220), "Top Artist by Month", font=_font(52, 800), fill=(255, 255, 255, 255))

    y = 310
    row_step = 76
    f_month = _font(28, 600)
    f_name = _font(32, 600)
    for item in report.monthly_top_artists[:12]:
        draw.text((LEFT_PAD, y + 14), item.month_label, font=f_month, fill=(255, 255, 255, 175))
        av = _circle_crop(month_portraits.get(item.month), 54)
        canvas.alpha_composite(av, (LEFT_PAD + 92, y + 4))
        nx = LEFT_PAD + 168
        draw.text(
            (nx, y + 12),
            _truncate_text(draw, item.artist, f_name, WIDTH - nx - RIGHT_PAD),
            font=f_name,
            fill=(255, 255, 255, 245),
        )
        y += row_step
    return _to_png_bytes(canvas)


def _render_card_5_top_albums(
    report: analytics.ListeningReport,
    covers: list[Image.Image | None],
) -> bytes:
    """Card 5: Top Albums (#1 album cover dissolve, 5 albums, no rank numbers)."""
    hero = covers[0] if covers else None
    canvas = _build_photo_dissolve_canvas(hero, hero_height_ratio=0.56)
    _draw_top_bar(canvas, report.period_label)
    draw = _AlphaDraw(canvas)

    draw.text((LEFT_PAD, 224), "Top Albums", font=_font(58, 800), fill=(255, 255, 255, 255))

    y = 328
    for idx, alb in enumerate(report.top_albums[:5]):
        tile = _rounded_crop(covers[idx] if idx < len(covers) else None, 108, radius=16)
        _paste_with_shadow(canvas, tile, (LEFT_PAD, y))
        tx = LEFT_PAD + 136
        max_w = WIDTH - tx - RIGHT_PAD
        draw.text(
            (tx, y + 10),
            _truncate_text(draw, alb.title, _font(40, 700), max_w),
            font=_font(40, 700),
            fill=(255, 255, 255, 255),
        )
        sub = f"{alb.artist} · {_fmt_int(alb.plays)} plays"
        draw.text(
            (tx, y + 62),
            _truncate_text(draw, sub, _font(28, 500), max_w),
            font=_font(28, 500),
            fill=(255, 255, 255, 185),
        )
        y += 140
    return _to_png_bytes(canvas)


def _render_card_6_top_songs(
    report: analytics.ListeningReport,
    covers: list[Image.Image | None],
) -> bytes:
    """Card 6: Top Songs (#1 track cover dissolve, 5 tracks, no rank numbers)."""
    hero = covers[0] if covers else None
    canvas = _build_photo_dissolve_canvas(hero, hero_height_ratio=0.56)
    _draw_top_bar(canvas, report.period_label)
    draw = _AlphaDraw(canvas)

    draw.text((LEFT_PAD, 224), "Top Songs", font=_font(58, 800), fill=(255, 255, 255, 255))

    y = 328
    for idx, trk in enumerate(report.top_tracks[:5]):
        tile = _rounded_crop(covers[idx] if idx < len(covers) else None, 108, radius=16)
        _paste_with_shadow(canvas, tile, (LEFT_PAD, y))
        tx = LEFT_PAD + 136
        max_w = WIDTH - tx - RIGHT_PAD
        draw.text(
            (tx, y + 10),
            _truncate_text(draw, trk.title, _font(40, 700), max_w),
            font=_font(40, 700),
            fill=(255, 255, 255, 255),
        )
        sub = f"{trk.artist} · {_fmt_int(trk.plays)} plays"
        draw.text(
            (tx, y + 62),
            _truncate_text(draw, sub, _font(28, 500), max_w),
            font=_font(28, 500),
            fill=(255, 255, 255, 185),
        )
        y += 140
    return _to_png_bytes(canvas)


def _render_card_7_genres_selfhost(report: analytics.ListeningReport) -> bytes:
    """Card 7: Top Genres & Self-Host (deep blue/indigo gradient)."""
    canvas = _vertical_gradient(
        WIDTH, HEIGHT,
        top_rgb=(36, 118, 218),
        bottom_rgb=(12, 44, 96),
    ).convert("RGBA")
    _draw_top_bar(canvas, report.period_label)
    draw = _AlphaDraw(canvas)

    draw.text((LEFT_PAD, 226), "Top Genres", font=_font(36, 600), fill=(255, 255, 255, 175))

    opacities = (1.00, 0.82, 0.64, 0.46, 0.30)
    y = 296
    max_w = WIDTH - LEFT_PAD - RIGHT_PAD
    if report.top_genres:
        for idx, genre in enumerate(report.top_genres[:5]):
            alpha = int(round(opacities[idx] * 255))
            draw.text(
                (LEFT_PAD, y),
                _truncate_text(draw, genre.name, _font(72, 800), max_w),
                font=_font(86, 800),
                fill=(255, 255, 255, alpha),
            )
            y += 106
    else:
        draw.text((LEFT_PAD, y), "Untagged", font=_font(64, 700), fill=(255, 255, 255, 160))
        y += 106

    # Self-host stats stacked vertically below genres
    y = max(y + 110, 940)
    gb_str = f"{report.streamed_gb:.1f}" if report.streamed_gb < 100 else f"{report.streamed_gb:.0f}"
    f_gb = _font(92, 800)
    f_gb_sub = _font(42, 600)
    gb_text = f"{gb_str} GB"
    draw.text((LEFT_PAD, y), gb_text, font=f_gb, fill=(255, 255, 255, 255))
    gb_w = draw.textlength(gb_text, font=f_gb)
    draw.text((LEFT_PAD + gb_w + 18, y + 40), "streamed", font=f_gb_sub, fill=(255, 255, 255, 190))
    y += 126
    draw.text((LEFT_PAD, y), f"{report.lossless_pct}% Lossless", font=_font(46, 700), fill=(255, 255, 255, 225))
    y += 72
    streak = report.longest_streak_days
    draw.text((LEFT_PAD, y), f"{streak}-day listening streak", font=_font(38, 500), fill=(255, 255, 255, 175))

    return _to_png_bytes(canvas)


def _render_card_8_summary(
    report: analytics.ListeningReport,
    top_artist_img: Image.Image | None,
    top_album_img: Image.Image | None,
    top_song_img: Image.Image | None,
) -> bytes:
    """Card 8: Summary (artist portrait dissolve + large bold YYYY stamp bottom-left)."""
    canvas = _build_photo_dissolve_canvas(top_artist_img, hero_height_ratio=0.64)
    _draw_top_bar(canvas, report.period_label)
    draw = _AlphaDraw(canvas)

    y = 236
    # Circular Top Artist
    if report.top_artists:
        top_a = report.top_artists[0]
        canvas.alpha_composite(_circle_crop(top_artist_img, 108), (LEFT_PAD, y))
        tx = LEFT_PAD + 136
        max_w = WIDTH - tx - RIGHT_PAD
        draw.text((tx, y + 4), "Top Artist", font=_font(26, 500), fill=(255, 255, 255, 175))
        draw.text(
            (tx, y + 38),
            _truncate_text(draw, top_a.name, _font(44, 700), max_w),
            font=_font(44, 700),
            fill=(255, 255, 255, 255),
        )
        y += 144

    # Rounded-square Top Album
    if report.top_albums:
        top_al = report.top_albums[0]
        canvas.alpha_composite(_rounded_crop(top_album_img, 108, radius=16), (LEFT_PAD, y))
        tx = LEFT_PAD + 136
        max_w = WIDTH - tx - RIGHT_PAD
        draw.text((tx, y + 4), "Top Album", font=_font(26, 500), fill=(255, 255, 255, 175))
        draw.text(
            (tx, y + 38),
            _truncate_text(draw, top_al.title, _font(40, 700), max_w),
            font=_font(40, 700),
            fill=(255, 255, 255, 255),
        )
        y += 144

    # Rounded-square Top Song
    if report.top_tracks:
        top_tr = report.top_tracks[0]
        canvas.alpha_composite(_rounded_crop(top_song_img, 108, radius=16), (LEFT_PAD, y))
        tx = LEFT_PAD + 136
        max_w = WIDTH - tx - RIGHT_PAD
        draw.text((tx, y + 4), "Top Song", font=_font(26, 500), fill=(255, 255, 255, 175))
        draw.text(
            (tx, y + 38),
            _truncate_text(draw, top_tr.title, _font(40, 700), max_w),
            font=_font(40, 700),
            fill=(255, 255, 255, 255),
        )
        y += 144

    # Compact minutes line under stack
    draw.text(
        (LEFT_PAD, y + 18),
        f"{_fmt_int(report.total_minutes)} min · {_fmt_int(report.total_plays)} plays",
        font=_font(32, 600),
        fill=(255, 255, 255, 210),
    )

    # Large bold YYYY stamp at bottom-left over the crisp portrait
    stamp = report.short_year
    draw.text(
        (LEFT_PAD, HEIGHT - 290),
        stamp,
        font=_font(184, 900),
        fill=(255, 255, 255, 240),
    )
    return _to_png_bytes(canvas)


def _render_compact_week(
    report: analytics.ListeningReport,
    top_artist_img: Image.Image | None,
    top_album_img: Image.Image | None,
    top_song_img: Image.Image | None,
) -> bytes:
    """Single compact editorial summary card for Week."""
    canvas = _build_photo_dissolve_canvas(top_artist_img, hero_height_ratio=0.58)
    _draw_top_bar(canvas, report.period_label)
    draw = _AlphaDraw(canvas)

    draw.text((LEFT_PAD, 224), f"{_fmt_int(report.total_minutes)} min", font=_font(118, 800), fill=(255, 255, 255, 255))
    draw.text(
        (LEFT_PAD, 360),
        f"{_fmt_int(report.total_plays)} plays · {report.lossless_pct}% Lossless · {report.longest_streak_days}-day streak",
        font=_font(30, 500),
        fill=(255, 255, 255, 200),
    )

    y = 468
    if report.top_artists:
        a = report.top_artists[0]
        canvas.alpha_composite(_circle_crop(top_artist_img, 100), (LEFT_PAD, y))
        tx = LEFT_PAD + 128
        max_w = WIDTH - tx - RIGHT_PAD
        draw.text((tx, y + 4), "Top Artist", font=_font(24, 500), fill=(255, 255, 255, 175))
        draw.text((tx, y + 36), _truncate_text(draw, a.name, _font(42, 700), max_w), font=_font(42, 700), fill=(255, 255, 255, 255))
        y += 136

    if report.top_albums:
        al = report.top_albums[0]
        canvas.alpha_composite(_rounded_crop(top_album_img, 100, radius=16), (LEFT_PAD, y))
        tx = LEFT_PAD + 128
        max_w = WIDTH - tx - RIGHT_PAD
        draw.text((tx, y + 4), "Top Album", font=_font(24, 500), fill=(255, 255, 255, 175))
        draw.text((tx, y + 36), _truncate_text(draw, al.title, _font(38, 700), max_w), font=_font(38, 700), fill=(255, 255, 255, 255))
        y += 136

    if report.top_tracks:
        tr = report.top_tracks[0]
        canvas.alpha_composite(_rounded_crop(top_song_img, 100, radius=16), (LEFT_PAD, y))
        tx = LEFT_PAD + 128
        max_w = WIDTH - tx - RIGHT_PAD
        draw.text((tx, y + 4), "Top Song", font=_font(24, 500), fill=(255, 255, 255, 175))
        draw.text((tx, y + 36), _truncate_text(draw, tr.title, _font(38, 700), max_w), font=_font(38, 700), fill=(255, 255, 255, 255))

    return _to_png_bytes(canvas)


# --- Public entry point -----------------------------------------------------

_CARDS_CACHE: dict[tuple, list[tuple[str, bytes]]] = {}
_CARDS_CACHE_MAX = 8


def _cache_put(key: tuple, value: list[tuple[str, bytes]]) -> None:
    if len(_CARDS_CACHE) >= _CARDS_CACHE_MAX:
        _CARDS_CACHE.pop(next(iter(_CARDS_CACHE)))
    _CARDS_CACHE[key] = value


async def render_rewind_cards(
    report: analytics.ListeningReport,
    *,
    allow_network: bool = True,
) -> list[tuple[str, bytes]]:
    """Render PNG cards scaled to ``report.period_key``.

    Returns a list of ``(filename, png_bytes)`` tuples:
    - ``week``: 1 compact summary card
    - ``month``: 3 cards (Summary, Top Artists, Top Songs)
    - ``year:*`` / ``all``: full 8-card editorial album
    """
    cache_key = (
        report.period_key,
        report.total_plays,
        int(report.total_duration_secs),
        config.REWIND_BRAND,
        allow_network,
    )
    cached = _CARDS_CACHE.get(cache_key)
    if cached is not None:
        return cached
    assets = _AssetResolver(allow_network=allow_network)

    # Pre-fetch needed portraits and covers concurrently
    artist_portraits = await asyncio.gather(*(
        assets.artist_portrait(
            a.name, fallback_album_id=a.top_album_id, fallback_path=a.top_album_path
        )
        for a in report.top_artists[:5]
    )) if report.top_artists else []

    album_covers = await asyncio.gather(*(
        assets.album_cover(al.album_id, al.sample_path)
        for al in report.top_albums[:5]
    )) if report.top_albums else []

    track_covers = await asyncio.gather(*(
        assets.album_cover(tr.album_id, tr.sample_path)
        for tr in report.top_tracks[:5]
    )) if report.top_tracks else []

    top_artist_img = artist_portraits[0] if artist_portraits else None
    top_album_img = album_covers[0] if album_covers else None
    top_song_img = track_covers[0] if track_covers else None

    if report.period_key == "week":
        png = await asyncio.to_thread(
            _render_compact_week, report, top_artist_img, top_album_img, top_song_img
        )
        res = [("rewind-week.png", png)]
        _cache_put(cache_key, res)
        return res

    if report.period_key == "month":
        c1, c2, c3 = await asyncio.gather(
            asyncio.to_thread(_render_compact_week, report, top_artist_img, top_album_img, top_song_img),
            asyncio.to_thread(_render_card_3_top_artists, report, list(artist_portraits)),
            asyncio.to_thread(_render_card_6_top_songs, report, list(track_covers)),
        )
        res = [
            ("rewind-month-1-summary.png", c1),
            ("rewind-month-2-artists.png", c2),
            ("rewind-month-3-songs.png", c3),
        ]
        _cache_put(cache_key, res)
        return res

    # Year / All Time: full 8-card editorial album
    genre_covers = await asyncio.gather(*(
        assets.album_cover(g.top_album_id, g.sample_path)
        for g in report.top_genres[:3]
    )) if report.top_genres else []

    month_portraits: dict[int, Image.Image | None] = {}
    if report.monthly_top_artists:
        m_imgs = await asyncio.gather(*(
            assets.artist_portrait(
                m.artist, fallback_album_id=m.top_album_id, fallback_path=m.sample_path
            )
            for m in report.monthly_top_artists[:12]
        ))
        for m, im in zip(report.monthly_top_artists[:12], m_imgs):
            month_portraits[m.month] = im

    # Pillow releases the GIL during C-level blur/resize/PNG compression, so
    # rendering all 8 cards concurrently utilizes all CPU cores.
    pngs = await asyncio.gather(
        asyncio.to_thread(_render_card_1_your_year, report, top_artist_img, list(genre_covers)),
        asyncio.to_thread(_render_card_2_top_artist, report, top_artist_img),
        asyncio.to_thread(_render_card_3_top_artists, report, list(artist_portraits)),
        asyncio.to_thread(_render_card_4_monthly, report, top_artist_img, month_portraits),
        asyncio.to_thread(_render_card_5_top_albums, report, list(album_covers)),
        asyncio.to_thread(_render_card_6_top_songs, report, list(track_covers)),
        asyncio.to_thread(_render_card_7_genres_selfhost, report),
        asyncio.to_thread(_render_card_8_summary, report, top_artist_img, top_album_img, top_song_img),
    )
    names = (
        "rewind-01-year.png",
        "rewind-02-top-artist.png",
        "rewind-03-top-artists.png",
        "rewind-04-monthly.png",
        "rewind-05-top-albums.png",
        "rewind-06-top-songs.png",
        "rewind-07-genres.png",
        "rewind-08-summary.png",
    )
    result = list(zip(names, pngs))
    _cache_put(cache_key, result)
    return result
