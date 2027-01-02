"""The link-preview card, and the home-screen icons drawn off the same mark.

The card previews the game, because `/` is the game and a shared link lands
there. It used to carry live corpus figures and pipeline health — Hi-Rez quota,
tracker.gg stand-downs — which is telemetry for the operator and means nothing
to someone deciding whether to click a puzzle link. What it says now is true on
every day it is fetched, so it is drawn once per process and cached.

Drawn rather than checked in so the mark stays one polygon shared with the
icons. Pillow rather than an SVG rasteriser because Pillow is already a
dependency and DejaVu is already in the base image — a preview card is not
worth adding a rendering stack for. The cost is that this draws with rectangles
and text instead of paths, so the bolt is a polygon literal rather than SVG `d`
data.
"""

from __future__ import annotations

import io
import os

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 1200, 630

# The site's dark palette. A preview is a small bright rectangle in somebody's
# chat client, and the dark theme holds together at thumbnail size where the
# paper one turns into a grey smear.
INK = (20, 23, 26)
TEXT = (228, 231, 226)
TEXT_2 = (180, 186, 180)
DIM = (126, 133, 126)
RULE = (42, 47, 51)
SMITE1 = (74, 154, 216)
SMITE2 = (208, 106, 170)
WHITE = (255, 255, 255)

FONT_DIR = "/usr/share/fonts/truetype/dejavu"


def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(os.path.join(FONT_DIR, name), size)


def _bolt(
    draw: ImageDraw.ImageDraw, x: float, y: float, scale: float, radius: int = 0
) -> None:
    """The mark, as a polygon.

    The same outline as `icon.svg`, transcribed — if that file changes, this has
    to change with it, which is the price of not shipping a rasteriser.

    `radius` draws the dark tile behind it, which the standalone icon needs and
    the card does not: the card already has a dark ground.
    """
    if radius:
        draw.rounded_rectangle(
            [x, y, x + 64 * scale, y + 64 * scale], radius=radius, fill=INK + (255,)
        )

    points = [(37, 7), (21, 34), (31, 34), (27, 57), (47, 26), (34, 26)]
    draw.polygon([(x + px * scale, y + py * scale) for px, py in points], fill=WHITE)

    # Motion lines: blue trailing, magenta thrown ahead, fading outward.
    streaks = (
        ((9, 20, 20, 20), SMITE1, 255),
        ((6, 30, 16, 30), SMITE1, 180),
        ((11, 40, 18, 40), SMITE1, 115),
        ((46, 26, 55, 26), SMITE2, 115),
        ((48, 36, 58, 36), SMITE2, 180),
        ((44, 46, 55, 46), SMITE2, 255),
    )
    for (x1, y1, x2, y2), colour, alpha in streaks:
        draw.line(
            [
                (x + x1 * scale, y + y1 * scale),
                (x + x2 * scale, y + y2 * scale),
            ],
            fill=colour + (alpha,),
            width=max(int(3.5 * scale), 1),
        )


def icon(size: int = 180, *, maskable: bool = False) -> bytes:
    """The mark alone, as a square PNG. For the platforms that will not take SVG.

    Drawn from the same polygon as the card rather than checked in as a binary,
    so there is one shape to change instead of three — and a rasteriser stays
    out of the build. `icon.svg` is still a separate transcription, because a
    favicon wants real vector crispness at 16px.

    `maskable` is Android's home-screen form, and it is a genuinely different
    drawing rather than the same one resized. Android crops an installed icon
    to a circle at 80% of the width, which does two things to this mark: the
    outermost motion lines — they run to within 6 of a 64-unit edge — get
    sliced clean off, and a tile with its own rounded corners gets rounded a
    second time, leaving four pale nicks inside the crop. So the maskable
    variant bleeds the tile to the corners and pulls the artwork into the safe
    circle, while the standard one keeps its own radius and stays full-bleed
    the way it looks right in an app switcher, where nothing is cropped.

    Drawn at 4x and downsampled. Pillow does not antialias polygons or wide
    lines, and this mark is four diagonals — at 512 the staircase on the bolt's
    edge is plainly visible, and it was visible at 180 too.
    """
    ss = 4
    span = 0.70 if maskable else 1.0
    side = size * ss

    tile = Image.new("RGBA", (side, side), INK + (255,))
    draw = ImageDraw.Draw(tile)

    scale = side * span / 64
    offset = side * (1 - span) / 2
    # radius=0 for the maskable one: no corners of our own, Android supplies
    # the mask. The standard one keeps the tile it has always had.
    _bolt(draw, offset, offset, scale, radius=0 if maskable else int(12 * scale))

    # Image.Resampling, not the Image.LANCZOS alias: the alias is deprecated in
    # the Pillow 9.5 this pins to, and it warns on every icon render.
    tile = tile.resize((size, size), Image.Resampling.LANCZOS)

    buffer = io.BytesIO()
    tile.convert("RGB").save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def render() -> bytes:
    """A 1200×630 PNG previewing the game."""
    image = Image.new("RGB", (WIDTH, HEIGHT), INK)
    overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # The masthead rule, split at the middle — the same device the site uses to
    # say "two games, one timeline".
    draw.rectangle([0, 0, WIDTH // 2, 6], fill=SMITE1 + (255,))
    draw.rectangle([WIDTH // 2, 0, WIDTH, 6], fill=SMITE2 + (255,))

    _bolt(draw, 84, 72, 2.4)

    title = _font("DejaVuSans-Bold.ttf", 70)
    mono = _font("DejaVuSansMono.ttf", 27)
    small = _font("DejaVuSansMono.ttf", 23)

    draw.text((84, 286), "smite", font=title, fill=TEXT + (255,))
    width = draw.textlength("smite", font=title)
    draw.text((84 + width, 286), ".diemer.codes", font=title, fill=SMITE1 + (255,))

    draw.text(
        (84, 372),
        "Smite-le · guess the daily Smite god in six clues",
        font=mono,
        fill=TEXT_2 + (255,),
    )

    draw.text(
        (84, 478), "a new god every day at midnight UTC", font=small, fill=DIM + (255,)
    )

    draw.rectangle([84, 574, WIDTH - 84, 576], fill=RULE + (255,))

    image = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
