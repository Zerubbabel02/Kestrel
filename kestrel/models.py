"""The data shapes shared by the whole program.

Prices and amounts are `Decimal`, never `float`. A float cannot hold a value
like 0.1 exactly, and that matters when rounding a quantity down to an
exchange step size.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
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


# --------------------------------------------------------------------------
# Market data (what Bitunix says about a pair)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class PairRules:
    """The trading rules of one pair, from Bitunix's trading-pairs list."""

    symbol: str                # "AKEUSDT"
    base: str                  # "AKE"
    min_qty: Decimal           # smallest order, in the base coin
    qty_step: Decimal          # quantities are multiples of this
    price_step: Decimal        # prices are multiples of this
    max_leverage: int
    min_leverage: int
    max_market_qty: Decimal    # largest market order
    max_limit_qty: Decimal     # largest limit order
    status: str                # "OPEN" when trading is on
    api_supported: bool        # False: listed, but cannot be traded through the API

    @property
    def tradable(self) -> bool:
        return self.status == "OPEN" and self.api_supported


@dataclass(frozen=True)
class Tier:
    """One row of a pair's position tiers: bigger positions need more margin."""

    start: Decimal    # position value in USDT where this tier begins
    end: Decimal      # ... and where it ends
    leverage: int     # highest leverage allowed in this tier
    mmr: Decimal      # maintenance margin rate, e.g. 0.015 for 1.5%


@dataclass(frozen=True)
class Candle:
    """One closed one-minute candle. `time` is when the minute started (UTC)."""

    time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


# --------------------------------------------------------------------------
# The trade plan (what the risk engine makes of a signal)
# --------------------------------------------------------------------------

class Source(StrEnum):
    """Where a value on the card came from."""

    SIGNAL = "signal"     # written in the post
    DEFAULT = "default"   # filled in from the settings
    EDITED = "edited"     # typed by the owner on the card
    CAPPED = "capped"     # asked for more than a limit allows, and cut down to it


class Severity(StrEnum):
    NOTE = "note"         # shown on the card, stops nothing
    CONFIRM = "confirm"   # Approve needs a second tap; auto mode skips the trade
    REFUSE = "refuse"     # the trade cannot be placed


@dataclass(frozen=True)
class Finding:
    """One thing the owner should know about a plan: a note, a warning or a refusal."""

    code: str             # short fixed name, e.g. "slippage"; code checks this, not the message
    severity: Severity
    message: str          # plain sentence for the card


@dataclass(frozen=True)
class Change:
    """A value that was given (by the post or the owner) and not used as it stood."""

    field: str                       # "leverage", "sl" or "tp"
    original: Decimal | int
    used: Decimal | int
    reason: str


@dataclass(frozen=True)
class Edits:
    """What the owner changed on a card. None means "left alone"."""

    amount: Decimal | None = None
    leverage: int | None = None
    entry: Decimal | EntryKind | None = None   # a price, or EntryKind.MARKET
    take_profit: Decimal | None = None
    stop_loss: Decimal | None = None


@dataclass(frozen=True)
class TradePlan:
    """Everything needed to place one trade, plus how each number was arrived at.

    Made by `risk.build_plan`. It is a snapshot at one market price: values
    that come from percentages (the default SL and TP) move with the price,
    so the plan is built again when the card is refreshed and once more at
    the moment of execution.
    """

    pair: str
    direction: Direction
    entry_kind: EntryKind          # MARKET, or PRICE for a limit order
    entry_price: Decimal           # the limit price, or the market price the numbers are worked out from
    leverage: int
    amount: Decimal                # margin the owner is willing to put in, USDT
    quantity: Decimal              # base coin, rounded down to the pair's step
    take_profit: Decimal
    stop_loss: Decimal
    liquidation_price: Decimal     # an estimate; the stop loss always sits before it
    mmr: Decimal                   # maintenance margin rate the estimate used
    margin: Decimal                # what the quantity really ties up (never more than amount)
    notional: Decimal              # position size in USDT
    fees: Decimal                  # estimated entry + exit fee
    loss_at_sl: Decimal            # USDT lost if the SL is hit, fees included
    gain_at_tp: Decimal            # USDT won if the TP is hit, fees taken off
    sources: Mapping[str, Source]  # for "entry", "tp", "sl", "leverage", "amount"
    changes: tuple[Change, ...] = ()
    findings: tuple[Finding, ...] = ()


# --------------------------------------------------------------------------
# Trades (what a broker did with a plan)
# --------------------------------------------------------------------------

class Book(StrEnum):
    """Whose trade it is. The two are kept apart in every statistic."""

    OWNER = "owner"         # trades the owner approved, or auto mode placed
    BASELINE = "baseline"   # every signal traded on paper with default settings, to measure the provider


class TradeStatus(StrEnum):
    PENDING = "pending"       # a limit order waiting for its price
    OPEN = "open"             # a position
    CLOSED = "closed"
    CANCELLED = "cancelled"   # a limit order that never filled


class ExitReason(StrEnum):
    TP = "tp"
    SL = "sl"
    LIQUIDATION = "liquidation"
    TIMEOUT = "timeout"       # MAX_HOLD_HOURS passed
    MANUAL = "manual"         # the owner closed it


@dataclass(frozen=True)
class Trade:
    """One order and the position it became, as saved in the database."""

    id: int                              # 0 until the store has saved it
    signal_id: int | None
    book: Book
    mode: str                            # "paper" or "live"
    status: TradeStatus
    pair: str
    direction: Direction
    leverage: int
    quantity: Decimal
    entry_kind: EntryKind
    limit_price: Decimal | None          # only for a limit order
    take_profit: Decimal
    stop_loss: Decimal
    mmr: Decimal
    margin: Decimal                      # planned while pending, actual once filled
    created_at: datetime
    checked_at: datetime                 # the price watcher has seen every price up to here
    expires_at: datetime | None = None   # a pending limit order is cancelled at this time
    opened_at: datetime | None = None
    fill_price: Decimal | None = None
    entry_fee: Decimal | None = None
    liquidation_price: Decimal | None = None
    closed_at: datetime | None = None
    exit_price: Decimal | None = None
    exit_fee: Decimal | None = None
    exit_reason: ExitReason | None = None
    pnl: Decimal | None = None           # after both fees; negative for a loss
    plan: Mapping = field(default_factory=dict)   # the plan it was opened from, for the record

    @property
    def is_active(self) -> bool:
        return self.status in (TradeStatus.PENDING, TradeStatus.OPEN)


def plan_record(plan: TradePlan) -> dict:
    """A plan as plain text and numbers, to keep with the trade it was opened from."""
    return json.loads(json.dumps(asdict(plan), default=str))


def plain(value: Decimal) -> str:
    """A Decimal as ordinary text: no exponent, no trailing zeros (0.00200 -> '0.002')."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text
