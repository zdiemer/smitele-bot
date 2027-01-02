"""The link preview previews the game, and is drawn rather than checked in."""

from __future__ import annotations

import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src", "web"))

pytest.importorskip("PIL")
og = pytest.importorskip("og")

from PIL import Image  # noqa: E402
import io  # noqa: E402


def open_png(payload: bytes) -> Image.Image:
    return Image.open(io.BytesIO(payload))


class TestItRenders:
    def test_the_card_is_the_size_crawlers_expect(self):
        image = open_png(og.render())

        # 1200×630 is the size Open Graph consumers crop against; anything else
        # gets letterboxed or refused.
        assert image.size == (og.WIDTH, og.HEIGHT) == (1200, 630)
        assert image.format == "PNG"

    def test_it_is_not_a_blank_rectangle(self):
        image = open_png(og.render()).convert("RGB")

        # Cheap proof that something was actually drawn: a blank card would have
        # exactly one colour.
        assert len(image.getcolors(maxcolors=100000) or []) > 20
