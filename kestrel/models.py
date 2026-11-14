"""The data shapes shared by the whole program.

Prices and amounts are `Decimal`, never `float`. A float cannot hold a value
like 0.1 exactly, and that matters when rounding a quantity down to an
exchange step size.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum


class Direction(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"


class EntryKind(StrEnum):
    MARKET = "market"  # "cmp", "market", "now"
    PRICE = "price"    # one stated price
    RANGE = "range"    # a low-high zone; entry_price holds the midpoint


@dataclass(frozen=True)
class Signal:
    """What the parser read out of one post.

    Only `pair` and `direction` are always present. Every other field is None
    (or empty) when the post did not state it, so later stages can tell
    "the signal said so" apart from "we filled in a default".

    The two `..._inferred` flags mark a pair or direction that the post did
    not state plainly and the parser worked out. Such a signal is flagged on
    its card and must never auto-execute; it always waits for Approve.
    """

    pair: str                                # normalised, e.g. "AKEUSDT"
    direction: Direction
    entry_kind: EntryKind | None = None
    entry_price: Decimal | None = None       # the price, or the midpoint of a range
    entry_low: Decimal | None = None         # only for a range
    entry_high: Decimal | None = None        # only for a range
    take_profits: tuple[Decimal, ...] = ()   # every TP in the post, in order
    stop_loss: Decimal | None = None
    leverage: int | None = None
    amount: Decimal | None = None            # "amt 10" in a manual trade caption
    direction_inferred: bool = False         # no long/short word; read from TP being above or below SL
    pair_inferred: bool = False              # no pair beside the direction; the only pair the post names

    @property
    def is_inferred(self) -> bool:
        """True when the pair or the direction was worked out, not stated. Never auto-execute these."""
        return self.direction_inferred or self.pair_inferred


@dataclass(frozen=True)
class SignalRecord:
    """A signal as saved in the database: the parsed values plus where it came from."""

    id: int
    source: str                  # "channel" or "manual"
    channel_id: int | None       # None for manual trades
    message_id: int | None       # None for manual trades
    posted_at: datetime          # when the post was published (UTC)
    detected_at: datetime        # when the bot saw it (UTC)
    edited_at: datetime | None   # when an edit of the post was last re-parsed
    is_late: bool
    raw_text: str
    signal: Signal


def plain(value: Decimal) -> str:
    """A Decimal as ordinary text: no exponent, no trailing zeros (0.00200 -> '0.002')."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text
