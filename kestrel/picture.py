"""The pictures on the bot's photo messages: signal cards, results, status and the welcome banner.

Every picture is 1200×675. The left part is dark and holds the text; a
cartoon of the kestrel covers the right part and fades into the dark.
The layout follows the approved design (advisor/design/UI_SPEC.md).

Nothing here talks to Telegram, and nothing here decides what a picture
says. `cards.py` works out the words and numbers and puts them in one of the
picture shapes below (`SignalPicture`, `ResultPicture` and the rest); this
file only draws them. `render` turns a picture into JPEG bytes for Telegram.
It is slow work for a small server (a few hundred milliseconds), so the bot
calls it in a thread, never on the event loop.

Never put the channel's name on a picture: pictures get shared.
"""

from __future__ import annotations

import io
import math
import random
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

ASSETS = Path(__file__).parent / "assets"
ART = ASSETS / "art"
FONTS = ASSETS / "fonts"

WIDTH, HEIGHT = 1200, 675
PAD_X, PAD_Y = 56, 52      # the text panel's padding on the left, and at the top and bottom
ART_WIDTH = 780            # the cartoon covers this much of the right side
FADE_X, FADE_WIDTH = 420, 260

GROTESK, INTER = "grotesk", "inter"

BACKGROUND = "#0B121B"
TEXT = "#F3F5F7"
SOFT = "#DCE3EA"
MUTED = "#A9B6C3"
LABEL_GREY = "#8C9AA8"
PILL_BORDER = "#3A4B5C"
PILL_TEXT = "#C9D3DC"
SAFFRON = "#F4B942"
CORAL_LABEL = "#FF9F92"
GREEN = "#46E3A0"
CORAL = "#FF8A7A"
GREEN_LIGHT = "#CFF7E3"
CORAL_LIGHT = "#FFD6CF"
LONG_CHIP = ((70, 227, 160, 41), "#7CF0BF")      # background rgba(70,227,160,.16), text
SHORT_CHIP = ((255, 138, 122, 41), "#FF9F92")
GLASS = (255, 255, 255, 20)                      # rgba(255,255,255,.08)

WELCOME_TEXT = "Trade the signals from channels you follow, inside your own safety limits."
WELCOME_PILLS = ("Paper mode first", "You approve every trade", "Night watch")


# --------------------------------------------------------------------------
# What a picture shows. cards.py fills these in.
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class SignalPicture:
    """A new signal: the pair, the side and the kind of entry."""

    pair: str                  # "JCT/USDT"
    long: bool
    entry: str                 # "Market entry" or "Limit entry"
    when: str                  # "15 Nov 2026 · 13:43"
    pills: tuple[str, ...]     # ("PAPER",) or ("PAPER", "MANUAL")


@dataclass(frozen=True)
class ResultPicture:
    """A closed trade: how it ended and the result on the margin."""

    label: str                 # "TAKE PROFIT HIT"
    label_color: str
    pair: str                  # "JCT/USDT"
    side: str                  # "LONG 5x"
    long: bool
    big: str                   # "+39.31%", with a real minus sign for a loss
    good: bool                 # green when True, coral when False
    amount: str | None         # "+1.97 USDT"; None on an only-% share card
    note: str                  # "on the 5 USDT margin"; "Return on the margin" on an only-% card
    stats: tuple[tuple[str, str], ...]   # (("ENTRY", "0.002091"), ("EXIT", ...), ("HELD", "17 min"))
    date: str                  # "15 Nov 2026"
    pills: tuple[str, ...]


@dataclass(frozen=True)
class StatusPicture:
    """The account at a glance, for /status."""

    label: str                 # "PAPER BALANCE"
    balance: str               # "101.00"
    change: str                # "+1.00 USDT · +1.00% all time"
    good: bool
    stats: tuple[tuple[str, str], ...]   # TRADES, WON, LOST, OPEN
    night: str | None          # "00:00 to 07:00" while night auto mode is on
    date: str
    pills: tuple[str, ...]


@dataclass(frozen=True)
class WelcomePicture:
    """The banner on /start. It always says the same."""


@dataclass(frozen=True)
class NightPicture:
    """The answer to /auto on: the night window."""

    window: str                # "00:00 to 07:00"
    detail: str                # "8 USDT a trade · at most 2 a night"
    date: str                  # "Africa/Lagos · 16 Nov 2026"
    pills: tuple[str, ...]


Picture = SignalPicture | ResultPicture | StatusPicture | WelcomePicture | NightPicture


# --------------------------------------------------------------------------
# The art
# --------------------------------------------------------------------------

class Gallery:
    """Picks the cartoon for a picture.

    Each event (alert, night, win, bigwin, loss, status, banner) has one or
    more pictures, `alert_1.jpg` to `alert_4.jpg` or a single `night.jpg`.
    The pick is random, but never the same picture as last time for that
    event. What was used last is kept in memory only, so after a restart the
    first pick may repeat.
    """

    def __init__(self, folder: Path = ART, rng: random.Random | None = None) -> None:
        self._folder = folder
        self._rng = rng or random.Random()
        self._last: dict[str, Path] = {}

    def files(self, event: str) -> list[Path]:
        return sorted(self._folder.glob(f"{event}_*.jpg")) or [self._folder / f"{event}.jpg"]

    def pick(self, event: str) -> Path:
        files = self.files(event)
        choices = [path for path in files if path != self._last.get(event)] or files
        choice = self._rng.choice(choices)
        self._last[event] = choice
        return choice


# --------------------------------------------------------------------------
# Drawing
# --------------------------------------------------------------------------

_LOCK = threading.Lock()   # one picture at a time: font objects are shared and not made for threads
SUPER = 4                  # shapes are drawn this many times larger, then scaled down, for smooth edges


def render(picture: Picture, art: Path) -> bytes:
    """The picture as JPEG bytes, ready to send. Telegram turns every photo into a JPEG anyway."""
    with _LOCK:
        image = draw(picture, art)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=90, subsampling=0)   # no colour subsampling: text stays sharp
    return out.getvalue()


def png(picture: Picture, art: Path) -> bytes:
    """The picture as PNG bytes. For previews."""
    with _LOCK:
        image = draw(picture, art)
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


def draw(picture: Picture, art: Path) -> Image.Image:
    """The picture as a 1200×675 RGB image."""
    builders = {
        SignalPicture: _signal, ResultPicture: _result, StatusPicture: _status,
        WelcomePicture: _welcome, NightPicture: _night,
    }
    canvas = _canvas(art)
    _place(canvas, builders[type(picture)](picture))
    return canvas.convert("RGB")


def _rgb(colour: str) -> tuple[int, int, int]:
    colour = colour.lstrip("#")
    return int(colour[0:2], 16), int(colour[2:4], 16), int(colour[4:6], 16)


@lru_cache(maxsize=64)
def _font(family: str, weight: int, size: int) -> ImageFont.FreeTypeFont:
    """A font at one weight and size. Both families are variable fonts: one file holds every weight."""
    if family == GROTESK:
        font = ImageFont.truetype(str(FONTS / "SpaceGrotesk-Variable.ttf"), size)
        font.set_variation_by_axes([weight])
    else:
        font = ImageFont.truetype(str(FONTS / "Inter-Variable.ttf"), size)
        font.set_variation_by_axes([min(max(size, 14), 32), weight])   # optical size, then weight
    return font


@lru_cache(maxsize=1)
def _fade() -> Image.Image:
    """The band that fades the cartoon's left edge into the background."""
    row = Image.new("L", (FADE_WIDTH, 1))
    row.putdata([round(255 * (1 - x / (FADE_WIDTH - 1))) for x in range(FADE_WIDTH)])
    band = Image.new("RGBA", (FADE_WIDTH, HEIGHT), _rgb(BACKGROUND) + (255,))
    band.putalpha(row.resize((FADE_WIDTH, HEIGHT)))
    return band


@lru_cache(maxsize=1)
def _avatar() -> Image.Image:
    """The kestrel's face in a 44 px circle."""
    size = 44
    with Image.open(ART / "avatar.jpg") as source:
        face = source.convert("RGB").resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size * SUPER, size * SUPER), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * SUPER - 1, size * SUPER - 1), fill=255)
    circle = face.convert("RGBA")
    circle.putalpha(mask.resize((size, size), Image.LANCZOS))
    return circle


def _canvas(art: Path) -> Image.Image:
    """The background, the cartoon on the right (cover, anchored right) and the fade over its edge."""
    canvas = Image.new("RGBA", (WIDTH, HEIGHT), _rgb(BACKGROUND) + (255,))
    with Image.open(art) as source:
        cover = ImageOps.fit(source.convert("RGB"), (ART_WIDTH, HEIGHT), Image.LANCZOS, centering=(1.0, 0.5))
    canvas.paste(cover, (WIDTH - ART_WIDTH, 0))
    canvas.alpha_composite(_fade(), (FADE_X, 0))
    return canvas


def _shape(width: float, height: float, paint) -> Image.Image:
    """A small anti-aliased RGBA image: `paint(draw, scale)` draws it large, and it is scaled down."""
    w, h = max(math.ceil(width), 1), max(math.ceil(height), 1)
    big = Image.new("RGBA", (w * SUPER, h * SUPER), (0, 0, 0, 0))
    paint(ImageDraw.Draw(big), SUPER)
    return big.resize((w, h), Image.LANCZOS)


# Layout pieces. Each has a width and a height and draws itself with its top
# left corner at (x, y), like a box in the design's flex layout. A text piece
# also knows how far down its baseline sits, so rows can line text up.

class _Text:
    def __init__(self, text: str, family: str, weight: int, size: int, colour: str, *,
                 spacing: float = 0.0, line: float | None = None) -> None:
        self.text, self.colour = text, colour
        self.font = _font(family, weight, size)
        self.spacing = spacing * size                  # letter-spacing in em, as in the design
        ascent, descent = self.font.getmetrics()
        self.height = size * line if line else ascent + descent
        self.baseline = (self.height - ascent - descent) / 2 + ascent
        if self.spacing:
            self.width = sum(self.font.getlength(char) for char in text) + self.spacing * len(text)
        else:
            self.width = self.font.getlength(text)

    def draw(self, canvas: Image.Image, x: float, y: float) -> None:
        pen = ImageDraw.Draw(canvas)
        baseline = y + self.baseline
        if not self.spacing:
            pen.text((x, baseline), self.text, font=self.font, fill=self.colour, anchor="ls")
            return
        for char in self.text:   # letter by letter, to space the letters out
            pen.text((x, baseline), char, font=self.font, fill=self.colour, anchor="ls")
            x += self.font.getlength(char) + self.spacing


def _fit(text: str, family: str, weight: int, size: int, colour: str, max_width: float, *,
         spacing: float = 0.0, line: float | None = None, smallest: int = 28) -> _Text:
    """Text at `size`, or smaller until it fits `max_width`. Long pair names must not run into the art."""
    piece = _Text(text, family, weight, size, colour, spacing=spacing, line=line)
    while piece.width > max_width and size > smallest:
        size -= 2
        piece = _Text(text, family, weight, size, colour, spacing=spacing, line=line)
    return piece


class _Paragraph:
    """Text that wraps onto several lines at `max_width`."""

    def __init__(self, text: str, family: str, weight: int, size: int, colour: str, *,
                 line: float, max_width: float) -> None:
        lines, current = [], ""
        font = _font(family, weight, size)
        for word in text.split():
            trial = f"{current} {word}".strip()
            if current and font.getlength(trial) > max_width:
                lines.append(current)
                current = word
            else:
                current = trial
        lines.append(current)
        self.lines = [_Text(part, family, weight, size, colour, line=line) for part in lines]
        self.width = max(piece.width for piece in self.lines)
        self.height = sum(piece.height for piece in self.lines)

    def draw(self, canvas, x, y) -> None:
        for piece in self.lines:
            piece.draw(canvas, x, y)
            y += piece.height


class _Row:
    """Pieces side by side. `align` is "center", "top" or "baseline", as in the design."""

    def __init__(self, items: list, gap: float, align: str = "center") -> None:
        self.items, self.gap, self.align = items, gap, align
        self.width = sum(item.width for item in items) + gap * (len(items) - 1)
        if align == "baseline":
            self.baseline = max(getattr(item, "baseline", item.height) for item in items)
            below = max(item.height - getattr(item, "baseline", item.height) for item in items)
            self.height = self.baseline + below
        else:
            self.height = max(item.height for item in items)

    def draw(self, canvas, x, y) -> None:
        for item in self.items:
            if self.align == "baseline":
                top = y + self.baseline - getattr(item, "baseline", item.height)
            elif self.align == "top":
                top = y
            else:
                top = y + (self.height - item.height) / 2
            item.draw(canvas, x, top)
            x += item.width + self.gap


class _Stack:
    """Pieces one under the other."""

    def __init__(self, items: list, gap: float) -> None:
        self.items, self.gap = items, gap
        self.width = max(item.width for item in items)
        self.height = sum(item.height for item in items) + gap * (len(items) - 1)

    def draw(self, canvas, x, y) -> None:
        for item in self.items:
            item.draw(canvas, x, y)
            y += item.height + self.gap


class _Box:
    """A piece inside a rounded box: an outline (a pill), a tinted fill (a chip), or both."""

    def __init__(self, inner, *, pad: tuple[float, float, float, float], radius: float | None = None,
                 fill: tuple[int, int, int, int] | None = None, border: str | None = None,
                 border_width: float = 0.0) -> None:
        self.inner, self.pad, self.fill, self.border, self.border_width = inner, pad, fill, border, border_width
        top, right, bottom, left = pad
        self.width = inner.width + left + right + 2 * border_width
        self.height = inner.height + top + bottom + 2 * border_width
        self.radius = self.height / 2 if radius is None else radius
        if hasattr(inner, "baseline"):
            self.baseline = border_width + top + inner.baseline

    def draw(self, canvas, x, y) -> None:
        def paint(pen, scale):
            box = (0, 0, self.width * scale - 1, self.height * scale - 1)
            outline = (_rgb(self.border) + (255,)) if self.border else None
            pen.rounded_rectangle(box, radius=self.radius * scale, fill=self.fill, outline=outline,
                                  width=round(self.border_width * scale))
        canvas.alpha_composite(_shape(self.width, self.height, paint), (round(x), round(y)))
        top, _, _, left = self.pad
        self.inner.draw(canvas, x + self.border_width + left, y + self.border_width + top)


class _Icon:
    """A small drawn icon: the teardrop mark, the clock or the moon."""

    def __init__(self, width: float, height: float, paint) -> None:
        self.width, self.height, self._paint = width, height, paint

    def draw(self, canvas, x, y) -> None:
        canvas.alpha_composite(_shape(self.width, self.height, self._paint), (round(x), round(y)))


class _Avatar:
    width = height = 44

    def draw(self, canvas, x, y) -> None:
        canvas.alpha_composite(_avatar(), (round(x), round(y)))


def _bezier(p0, p1, p2, p3, steps: int = 16) -> list[tuple[float, float]]:
    points = []
    for step in range(1, steps + 1):
        t = step / steps
        u = 1 - t
        points.append((
            u ** 3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t ** 3 * p3[0],
            u ** 3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t ** 3 * p3[1],
        ))
    return points


def _drop() -> _Icon:
    """The saffron teardrop: the marking on a kestrel's face. The design's 12×18 path, point up."""
    outline = [(6, 1), *_bezier((6, 1), (9, 6), (11, 9), (11, 12))]
    outline += [(6 + 5 * math.cos(math.pi * step / 16), 12 + 5 * math.sin(math.pi * step / 16))
                for step in range(1, 16)]
    outline += _bezier((1, 12), (1, 9), (3, 6), (6, 1))

    def paint(pen, scale):
        pen.polygon([(px * scale, py * scale) for px, py in outline], fill=_rgb(SAFFRON) + (255,))
    return _Icon(12, 18, paint)


def _clock(colour: str = MUTED) -> _Icon:
    def paint(pen, scale):
        unit = 18 / 24 * scale                       # the design draws it in a 24 box, shown at 18 px
        line = round(2 * unit)
        rgba = _rgb(colour) + (255,)
        pen.ellipse(((12 - 9) * unit, (12 - 9) * unit, (12 + 9) * unit, (12 + 9) * unit), outline=rgba, width=line)
        pen.line([(12 * unit, 7 * unit), (12 * unit, 12 * unit), (15 * unit, 14 * unit)], fill=rgba, width=line,
                 joint="curve")
    return _Icon(18, 18, paint)


def _moon() -> _Icon:
    """A crescent moon, saffron: what was cut away from the full circle is left clear."""
    def paint(pen, scale):
        unit = 18 / 24 * scale
        pen.ellipse((3 * unit, 3.5 * unit, 20 * unit, 20.5 * unit), fill=_rgb(SAFFRON) + (255,))
        pen.ellipse((8.5 * unit, 0 * unit, 23.5 * unit, 15 * unit), fill=(0, 0, 0, 0))
    return _Icon(18, 18, paint)


# --------------------------------------------------------------------------
# The parts the pictures share
# --------------------------------------------------------------------------

def _pill(text: str) -> _Box:
    label = _Text(text, INTER, 600, 13, PILL_TEXT, spacing=0.08)
    return _Box(label, pad=(4, 12, 4, 12), border=PILL_BORDER, border_width=1.5)


def _top(pills: tuple[str, ...]) -> _Row:
    """The avatar, the name and the pills: PAPER or LIVE, and MANUAL."""
    items = [_Avatar(), _Text("KESTREL", GROTESK, 700, 18, TEXT, spacing=0.16)]
    return _Row(items + [_pill(text) for text in pills], gap=12)


def _label(text: str, colour: str = SAFFRON) -> _Row:
    return _Row([_drop(), _Text(text, INTER, 600, 14, colour, spacing=0.14)], gap=10)


def _side(text: str, long: bool, *, size: int = 18, pad: tuple[float, float] = (5, 12)) -> _Box:
    background, colour = LONG_CHIP if long else SHORT_CHIP
    inner = _Text(text, INTER, 700, size, colour, spacing=0.04)
    return _Box(inner, pad=(pad[0], pad[1], pad[0], pad[1]), radius=10, fill=background)


def _date(text: str, size: int = 16) -> _Row:
    return _Row([_clock(), _Text(text, INTER, 400, size, MUTED)], gap=10)


def _stats(stats: tuple[tuple[str, str], ...], gap: float) -> _Row:
    columns = [_Stack([_Text(label, INTER, 600, 13, LABEL_GREY, spacing=0.12),
                       _Text(value, GROTESK, 500, 24, TEXT)], gap=4)
               for label, value in stats]
    return _Row(columns, gap=gap, align="top")


def _place(canvas: Image.Image, blocks: tuple) -> None:
    """The three blocks of the text panel: one at the top, one at the bottom, one spaced between."""
    top, middle, bottom = blocks
    free = HEIGHT - 2 * PAD_Y - top.height - middle.height - bottom.height
    top.draw(canvas, PAD_X, PAD_Y)
    middle.draw(canvas, PAD_X, PAD_Y + top.height + max(free, 0) / 2)
    bottom.draw(canvas, PAD_X, HEIGHT - PAD_Y - bottom.height)


# --------------------------------------------------------------------------
# The pictures
# --------------------------------------------------------------------------

def _signal(picture: SignalPicture):
    room = 560 - PAD_X
    middle = _Stack([
        _label("NEW SIGNAL"),
        _fit(picture.pair, GROTESK, 700, 88, TEXT, room, line=1),
        _Row([_side("LONG" if picture.long else "SHORT", picture.long, size=22, pad=(6, 16)),
              _Text(picture.entry, INTER, 400, 20, SOFT)], gap=12),
    ], gap=18)
    return _top(picture.pills), middle, _date(picture.when, 17)


def _result(picture: ResultPicture):
    room = 560 - PAD_X
    chip = _side(picture.side, picture.long)
    pair = _fit(picture.pair, GROTESK, 700, 44, TEXT, room - chip.width - 14, line=1.1)
    only_pct = picture.amount is None
    big = _fit(picture.big, GROTESK, 700, 128 if only_pct else 112, GREEN if picture.good else CORAL, room,
               spacing=-0.02, line=1)
    if only_pct:
        under = _Text(picture.note, INTER, 400, 16, MUTED)
    else:
        under = _Row([_Text(picture.amount, GROTESK, 600, 30, GREEN_LIGHT if picture.good else CORAL_LIGHT),
                      _Text(picture.note, INTER, 400, 15, MUTED)], gap=12, align="baseline")
    middle = _Stack([_label(picture.label, picture.label_color), _Row([pair, chip], gap=14), big, under],
                    gap=12 if only_pct else 10)
    bottom = _Stack([_stats(picture.stats, gap=40), _date(picture.date)], gap=18)
    return _top(picture.pills), middle, bottom


def _status(picture: StatusPicture):
    room = 580 - PAD_X
    unit = _Text("USDT", GROTESK, 600, 34, PILL_TEXT)
    balance = _fit(picture.balance, GROTESK, 700, 112, TEXT, room - unit.width - 14, spacing=-0.02, line=1)
    middle = _Stack([
        _label(picture.label),
        _Row([balance, unit], gap=14, align="baseline"),
        _fit(picture.change, GROTESK, 600, 26, GREEN if picture.good else CORAL, room),
    ], gap=10)
    if picture.night:
        moon = _Row([_moon(), _Text("Night auto on", INTER, 600, 16, TEXT),
                     _Text(picture.night, INTER, 400, 16, MUTED)], gap=10)
        last = _Row([_Box(moon, pad=(8, 16, 8, 12), radius=12, fill=GLASS),
                     _Text(picture.date, INTER, 400, 16, MUTED)], gap=16)
    else:
        last = _date(picture.date)
    bottom = _Stack([_stats(picture.stats, gap=36), last], gap=18)
    return _top(picture.pills), middle, bottom


def _welcome(picture: WelcomePicture):
    room = 600 - PAD_X
    top = _Row([_Avatar(), _Text("KESTREL", GROTESK, 700, 18, TEXT, spacing=0.16)], gap=12)
    middle = _Stack([
        _label("SIGNAL TRADING BOT"),
        _Text("KESTREL", GROTESK, 700, 96, TEXT, spacing=0.02, line=1),
        _Text("Signals in. You decide.", GROTESK, 500, 32, SOFT),
        _Paragraph(WELCOME_TEXT, INTER, 400, 18, MUTED, line=1.5, max_width=min(440, room)),
    ], gap=16)
    pills = [_Box(_Text(text, INTER, 600, 15, SOFT), pad=(8, 16, 8, 16), fill=GLASS) for text in WELCOME_PILLS]
    return top, middle, _Row(pills, gap=10)


def _night(picture: NightPicture):
    room = 560 - PAD_X
    middle = _Stack([
        _label("NIGHT AUTO ON"),
        _fit(picture.window, GROTESK, 700, 72, TEXT, room, line=1),
        _fit(picture.detail, INTER, 400, 22, SOFT, room),
    ], gap=16)
    return _top(picture.pills), middle, _date(picture.date)
