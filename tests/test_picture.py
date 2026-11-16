"""Picture tests: every kind of picture draws at 1200×675 without errors, and the art is picked fairly.

These draw real pictures with the bundled art and fonts, so they also check
that every file the renderer needs is in the package.
"""

import io
import random

import pytest
from PIL import Image

from kestrel import picture
from kestrel.picture import (
    ART,
    CORAL_LABEL,
    FONTS,
    SAFFRON,
    Gallery,
    NightPicture,
    ResultPicture,
    SignalPicture,
    StatusPicture,
    WelcomePicture,
    draw,
    png,
    render,
)

EVENTS = {"alert": 4, "win": 4, "bigwin": 4, "loss": 4, "status": 4, "banner": 1, "night": 1}
STATS = (("ENTRY", "0.002091"), ("EXIT", "0.002258"), ("HELD", "17 min"))

PICTURES = {
    "signal": SignalPicture("JCT/USDT", True, "Market entry", "15 Nov 2026 · 13:43", ("PAPER",)),
    "night signal": SignalPicture("ETH/USDT", False, "Limit entry", "16 Nov 2026 · 01:30", ("PAPER", "MANUAL")),
    "win": ResultPicture("TAKE PROFIT HIT", SAFFRON, "JCT/USDT", "LONG 5x", True, "+39.31%", True,
                         "+1.97 USDT", "on the 5 USDT margin", STATS, "15 Nov 2026", ("PAPER",)),
    "loss": ResultPicture("STOP LOSS HIT", CORAL_LABEL, "ETH/USDT", "SHORT 5x", False, "−20.31%", False,
                          "−0.96 USDT", "on the 4.75 USDT margin", STATS, "14 Nov 2026", ("PAPER", "MANUAL")),
    "only %": ResultPicture("TAKE PROFIT HIT", SAFFRON, "JCT/USDT", "LONG 5x", True, "+139.31%", True,
                            None, "Return on the margin", STATS, "15 Nov 2026", ("LIVE",)),
    "status": StatusPicture("PAPER BALANCE", "101.00", "+1.00 USDT · +1.00% all time", True,
                            (("TRADES", "2"), ("WON", "1"), ("LOST", "1"), ("OPEN", "0")), "00:00 to 07:00",
                            "16 Nov 2026", ("PAPER",)),
    "status, auto off": StatusPicture("PAPER BALANCE", "97.50", "−2.50 USDT · −2.50% all time", False,
                                      (("TRADES", "3"), ("WON", "1"), ("LOST", "2"), ("OPEN", "1")), None,
                                      "16 Nov 2026", ("PAPER",)),
    "welcome": WelcomePicture(),
    "night auto": NightPicture("00:00 to 07:00", "8 USDT a trade · at most 2 a night", "Africa/Lagos · 16 Nov 2026",
                               ("PAPER",)),
}
ART_FOR = {"signal": "alert_1", "night signal": "night", "win": "win_2", "loss": "loss_3", "only %": "bigwin_4",
           "status": "status_1", "status, auto off": "status_2", "welcome": "banner", "night auto": "night"}


@pytest.mark.parametrize("name", PICTURES)
def test_every_picture_draws_at_1200_by_675(name):
    image = draw(PICTURES[name], ART / f"{ART_FOR[name]}.jpg")
    assert (image.mode, image.size) == ("RGB", (1200, 675))
    # The left side is the dark background where the text goes; the right side is the cartoon.
    assert image.getpixel((5, 5)) == (11, 18, 27)
    assert image.getpixel((1150, 300)) != (11, 18, 27)


def test_render_gives_a_jpeg_and_png_gives_a_png():
    jpeg = Image.open(io.BytesIO(render(PICTURES["win"], ART / "win_1.jpg")))
    assert (jpeg.format, jpeg.size) == ("JPEG", (1200, 675))
    still = Image.open(io.BytesIO(png(PICTURES["status"], ART / "status_1.jpg")))
    assert (still.format, still.size) == ("PNG", (1200, 675))


def test_a_long_pair_name_and_a_huge_result_are_shrunk_to_fit():
    long = SignalPicture("1000000MOGCOIN/USDT", True, "Market entry", "15 Nov 2026 · 13:43", ("PAPER",))
    huge = ResultPicture("TAKE PROFIT HIT", SAFFRON, "1000000MOGCOIN/USDT", "LONG 50x", True, "+12345.67%", True,
                         "+123456.78 USDT", "on the 1000 USDT margin", STATS, "15 Nov 2026", ("PAPER",))
    for shape, art in ((long, "alert_2"), (huge, "bigwin_1")):
        assert draw(shape, ART / f"{art}.jpg").size == (1200, 675)
    piece = picture._fit("1000000MOGCOIN/USDT", picture.GROTESK, 700, 88, picture.TEXT, 504, line=1)
    assert piece.width <= 504


def test_every_event_has_its_art_and_the_old_drafts_are_left_out():
    gallery = Gallery()
    for event, count in EVENTS.items():
        files = gallery.files(event)
        assert len(files) == count and all(path.exists() for path in files), event
    assert (ART / "avatar.jpg").exists()
    assert not (ART / "old").exists()
    assert sorted(path.suffix for path in ART.iterdir()) == [".jpg"] * 23   # 22 cartoons and the avatar


def test_the_art_is_random_but_never_the_same_twice_in_a_row():
    gallery = Gallery(rng=random.Random(7))
    picks = [gallery.pick("win") for _ in range(40)]
    assert all(first != second for first, second in zip(picks, picks[1:]))
    assert len(set(picks)) == 4                          # every win picture comes up
    assert {gallery.pick("night") for _ in range(3)} == {ART / "night.jpg"}   # one picture: it repeats
    assert gallery.pick("loss") != gallery.pick("loss")  # each event keeps its own last pick


def test_the_fonts_and_their_licences_are_bundled():
    names = sorted(path.name for path in FONTS.iterdir())
    assert names == ["Inter-OFL.txt", "Inter-Variable.ttf", "SpaceGrotesk-OFL.txt", "SpaceGrotesk-Variable.ttf"]
    for licence in ("Inter-OFL.txt", "SpaceGrotesk-OFL.txt"):
        assert "SIL Open Font License, Version 1.1" in (FONTS / licence).read_text(encoding="utf-8")
    # Both are variable fonts: the weights the design asks for are set on them.
    bold, medium = picture._font(picture.GROTESK, 700, 40), picture._font(picture.GROTESK, 500, 40)
    assert bold is not medium and bold.getlength("−") > bold.getlength("-")   # it has a real minus sign
