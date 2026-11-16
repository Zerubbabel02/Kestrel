"""Statistics and export: the numbers behind /stats and the files behind /export.

Plain arithmetic on what the database already holds. No network.

Only closed trades are counted, and the owner's trades are never mixed with
the baseline book (every signal traded on paper with default settings).
"""

from __future__ import annotations

import csv
import io
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from .cards import money, tree
from .ledger import RANGE_HOURS
from .models import Direction, PriceRange, SignalRecord, Trade, TradeStatus, plain

# With fewer closed trades than this, /stats says that the sample is small.
# It is a rule of thumb, not a setting from the brief.
SMALL_SAMPLE = 30

HUNDRED = Decimal(100)
EXIT_NAMES = {"tp": "TP", "sl": "SL", "liquidation": "liquidated", "timeout": "timed out", "manual": "closed by you"}


@dataclass(frozen=True)
class Summary:
    """The results of one book's closed trades."""

    closed: int = 0
    wins: int = 0                         # trades that ended above zero after fees
    losses: int = 0                       # trades that ended below zero after fees
    total: Decimal = Decimal(0)           # profit minus loss, after fees
    average_win: Decimal | None = None
    average_loss: Decimal | None = None   # a negative number
    exits: dict[str, int] = field(default_factory=dict)   # how the trades ended: {"tp": 3, "sl": 4}

    @property
    def win_rate(self) -> Decimal | None:
        """Wins as a percentage of closed trades."""
        return self.wins * HUNDRED / self.closed if self.closed else None

    @property
    def expectancy(self) -> Decimal | None:
        """The average result of one trade: what the next trade is worth if nothing changes."""
        return self.total / self.closed if self.closed else None


def summarise(trades: Iterable[Trade]) -> Summary:
    """Add up the closed trades among `trades`. Open and cancelled ones are left out."""
    closed = [trade for trade in trades if trade.status is TradeStatus.CLOSED and trade.pnl is not None]
    if not closed:
        return Summary()
    wins = [trade.pnl for trade in closed if trade.pnl > 0]
    losses = [trade.pnl for trade in closed if trade.pnl < 0]
    return Summary(
        closed=len(closed),
        wins=len(wins),
        losses=len(losses),
        total=sum((trade.pnl for trade in closed), Decimal(0)),
        average_win=sum(wins, Decimal(0)) / len(wins) if wins else None,
        average_loss=sum(losses, Decimal(0)) / len(losses) if losses else None,
        exits=dict(Counter(trade.exit_reason.value for trade in closed if trade.exit_reason)),
    )


def _book_lines(title: str, note: str, summary: Summary, still_open: int) -> list[str]:
    """One book: its number of closed trades in the heading, then its results as a tree."""
    count = "1 closed trade" if summary.closed == 1 else f"{summary.closed} closed trades"
    lines = [f"<b>{title}: {count}</b>"]
    if note:
        lines.append(f"<i>{note}</i>")
    rows = []
    if summary.closed:
        even = summary.closed - summary.wins - summary.losses
        record = f"{summary.wins} won, {summary.losses} lost"
        if even:
            record += f", {even} broke even"
        rows += [
            ("Record", f"{record} (win rate {plain(summary.win_rate.quantize(Decimal(1)))}%)"),
            ("Avg win", money(summary.average_win) if summary.average_win is not None else "none yet"),
            ("Avg loss", money(summary.average_loss) if summary.average_loss is not None else "none yet"),
            ("Total", f"{money(summary.total)} after fees"),
            ("Expectancy", f"{money(summary.expectancy)} per trade"),
            ("Ended", ", ".join(f"{number} {EXIT_NAMES.get(reason, reason)}"
                                for reason, number in sorted(summary.exits.items()))),
        ]
    if still_open:
        rows.append(("Still open", str(still_open)))
    return lines + (tree(rows) if rows else [])


def stats_text(
    *,
    mode: str,
    channel_signals: int,
    manual_signals: int,
    owner: Summary,
    baseline: Summary,
    owner_open: int = 0,
    baseline_open: int = 0,
) -> str:
    """The /stats message. The number of closed trades leads each book, because a small number says little."""
    lines = [
        f"📈 <b>Statistics</b> · <code>{mode.upper()}</code>",
        f"Signals: {channel_signals} from the channel, {manual_signals} manual",
        "",
        *_book_lines("Your trades", "", owner, owner_open),
        "",
        *_book_lines("Baseline", "Every channel signal, traded with the default settings.", baseline, baseline_open),
    ]
    most = max(owner.closed, baseline.closed)
    if most < SMALL_SAMPLE:
        lines += ["", f"⚠️ Fewer than {SMALL_SAMPLE} closed trades is a small sample. "
                      "These numbers say little yet."]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------

def _cell(value) -> str:
    """One CSV cell: numbers without exponents, times in UTC, nothing for None."""
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return plain(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _csv(header: Sequence[str], rows: Iterable[Sequence]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow([_cell(value) for value in row])
    return out.getvalue()


def best_and_worst(record: SignalRecord, price_range: PriceRange | None) -> list:
    """The best and the worst price after a signal, seen from its direction, and each as a move from the post price.

    For a long the best price is the highest; for a short, the lowest. A move
    is in percent of the post price, positive in the trade's favour.
    """
    if price_range is None or price_range.high is None:
        return [None, None, None, None]
    sign = 1 if record.signal.direction is Direction.LONG else -1
    best, worst = (price_range.high, price_range.low) if sign > 0 else (price_range.low, price_range.high)
    moves = [None, None]
    if record.post_price:
        moves = [((price - record.post_price) / record.post_price * HUNDRED * sign).quantize(Decimal("0.01"))
                 for price in (best, worst)]
    return [best, worst, *moves]


def signals_csv(records: Iterable[SignalRecord],
                ranges: Mapping[tuple[int, int], PriceRange] | None = None) -> str:
    """Every signal as CSV text, one row each. Times are UTC.

    `ranges` holds the best and worst prices after each channel signal, by
    (signal ID, hours). The columns stay empty until those hours have passed.
    """
    ranges = ranges or {}
    header = [
        "signal_id", "source", "channel_id", "message_id", "posted_at_utc", "detected_at_utc", "late",
        "pair", "direction", "pair_inferred", "direction_inferred", "direction_from_sell", "entry_kind",
        "entry_price",
        "entry_low", "entry_high", "take_profits", "stop_loss", "leverage", "amount", "post_price",
        "baseline",
    ]
    for hours in RANGE_HOURS:
        header += [f"best_{hours}h", f"worst_{hours}h", f"best_{hours}h_pct", f"worst_{hours}h_pct"]
    header.append("text")
    rows = []
    for record in records:
        row = [
            record.id, record.source, record.channel_id, record.message_id, record.posted_at,
            record.detected_at, record.is_late, record.signal.pair, record.signal.direction.value,
            record.signal.pair_inferred, record.signal.direction_inferred, record.signal.direction_from_sell,
            record.signal.entry_kind.value if record.signal.entry_kind else None,
            record.signal.entry_price, record.signal.entry_low, record.signal.entry_high,
            " ".join(plain(tp) for tp in record.signal.take_profits),
            record.signal.stop_loss, record.signal.leverage, record.signal.amount, record.post_price,
            record.baseline,
        ]
        for hours in RANGE_HOURS:
            row += best_and_worst(record, ranges.get((record.id, hours)))
        rows.append([*row, record.raw_text])
    return _csv(header, rows)


def trades_csv(trades: Iterable[Trade], auto_ids: Collection[int] = ()) -> str:
    """Every trade of both books as CSV text, one row each. `signal_id` links to the signals file.

    `auto_ids` are the trades night auto mode placed: their `auto` column is True.
    """
    header = [
        "trade_id", "signal_id", "book", "auto", "mode", "status", "pair", "direction", "leverage", "quantity",
        "entry_kind", "limit_price", "take_profit", "stop_loss", "margin", "created_at_utc",
        "opened_at_utc", "fill_price", "entry_fee", "liquidation_price", "closed_at_utc", "exit_price",
        "exit_fee", "exit_reason", "pnl",
    ]
    rows = (
        [
            trade.id, trade.signal_id, trade.book.value, trade.id in auto_ids, trade.mode, trade.status.value,
            trade.pair,
            trade.direction.value, trade.leverage, trade.quantity, trade.entry_kind.value,
            trade.limit_price, trade.take_profit, trade.stop_loss, trade.margin, trade.created_at,
            trade.opened_at, trade.fill_price, trade.entry_fee, trade.liquidation_price,
            trade.closed_at, trade.exit_price, trade.exit_fee,
            trade.exit_reason.value if trade.exit_reason else None, trade.pnl,
        ]
        for trade in trades
    )
    return _csv(header, rows)
