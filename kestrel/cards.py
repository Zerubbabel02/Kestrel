"""What the owner reads in Telegram: the signal card and the trade reports.

Nothing here talks to Telegram or to Bitunix. Every function takes values that
are already worked out and returns text (or the buttons to show), so each line
of a card can be tested with fixed numbers.

The text is Telegram HTML, which knows only a few tags: <b>, <i>, <code> and
<blockquote>. Anything that comes from outside (the post, a channel name, a
reason) goes through `escape` first, so a stray "<" cannot break a message.

A card message is made of two parts:

* the body (`card_body`): the signal, the plan and what stands in its way.
  The bot saves it with the card.
* the last line (`card_message`): "waiting until 15:02", "auto-executes at
  01:23:45", "Approved", "Rejected" or "Expired", with the night auto note
  above it. A card that is closed gets its last line changed and its buttons
  removed, with no need to fetch prices again.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from html import escape
from zoneinfo import ZoneInfo

from .models import (
    Card,
    CardStatus,
    Direction,
    EntryKind,
    ExitReason,
    Severity,
    Signal,
    SignalRecord,
    Trade,
    TradeStatus,
    plain,
    signed,
    usdt,
)
from .risk import Assessment, side

POST_LIMIT = 600   # characters of the original post shown on a card

# The edit buttons: the name used in the button's data, and its label.
FIELDS = {"amount": "Amount", "leverage": "Leverage", "entry": "Entry", "tp": "TP", "sl": "SL"}


@dataclass(frozen=True)
class Button:
    text: str
    data: str   # what Telegram sends back when the button is tapped: "action:card id" or "edit:card id:field"


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def span(length: timedelta) -> str:
    """A length of time in a few words: '0.8 s', '14 s', '4 min', '3 h 12 min', '2 d 5 h'."""
    seconds = max(length.total_seconds(), 0)
    if seconds < 10:
        return f"{seconds:.1f} s"
    if seconds < 60:
        return f"{int(seconds)} s"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def local(moment: datetime, timezone_name: str, layout: str = "%H:%M") -> str:
    """A moment on the owner's clock. The server's clock is UTC; the owner's is TIMEZONE."""
    return moment.astimezone(ZoneInfo(timezone_name)).strftime(layout)


def _fee(value: Decimal) -> str:
    """A fee is often less than a cent, so it gets four decimal places."""
    return plain(value.quantize(Decimal("0.0001"))) + " USDT"


def _percent(value: Decimal) -> str:
    return plain(value.quantize(Decimal("0.01")))


def _about(value: Decimal) -> str:
    """An estimate such as a liquidation price, cut to six significant digits: 1604.81, 0.0105071."""
    return plain(value.quantize(Decimal(1).scaleb(value.adjusted() - 5)))


# --------------------------------------------------------------------------
# The card
# --------------------------------------------------------------------------

def _badges(record: SignalRecord, mode: str) -> str:
    badges = [mode.upper()]
    if record.source == "manual":
        badges.append("MANUAL")
    if record.is_late:
        badges.append("LATE")
    if record.signal.direction_inferred:
        badges.append("DIRECTION INFERRED")
    if record.signal.pair_inferred:
        badges.append("PAIR INFERRED")
    return "<b>" + " · ".join(badges) + "</b>"


def _origin(record: SignalRecord, channel: str, timezone_name: str) -> str:
    """Where the signal came from and when it was posted, on the owner's clock."""
    who = "Manual trade" if record.source == "manual" else escape(channel or "Signal channel")
    text = f"{who} · posted {local(record.posted_at, timezone_name, '%d %b %H:%M')}"
    if record.is_late:
        text += f" · {span(record.detected_at - record.posted_at)} old when found"
    return text


def _quote(raw_text: str) -> str:
    text = raw_text.strip()
    if len(text) > POST_LIMIT:
        text = text[:POST_LIMIT].rstrip() + " …"
    return f"<blockquote>{escape(text)}</blockquote>"


def _pair_and_direction(signal: Signal) -> list[str]:
    """The pair line and the direction line, each with where it came from."""
    pair_source = "inferred: it is the only pair the post names" if signal.pair_inferred else "signal"
    direction_source = "signal"
    if signal.direction_inferred:
        where = "above" if signal.direction is Direction.LONG else "below"
        direction_source = f"inferred: the TP is {where} the SL"
    return [
        f"Pair: {signal.pair} ({pair_source})",
        f"Direction: {signal.direction.value} ({direction_source})",
    ]


def _stated(signal: Signal) -> list[str]:
    """The values as the post wrote them. Used when there is no plan to show."""
    if signal.entry_kind is EntryKind.MARKET:
        entry = "market"
    elif signal.entry_kind is EntryKind.RANGE:
        entry = f"{plain(signal.entry_low)} to {plain(signal.entry_high)}"
    elif signal.entry_price is not None:
        entry = plain(signal.entry_price)
    else:
        entry = "not stated"
    return [
        f"Entry: {entry}",
        "TP: " + (", ".join(plain(tp) for tp in signal.take_profits) or "not stated"),
        "SL: " + (plain(signal.stop_loss) if signal.stop_loss is not None else "not stated"),
        "Leverage: " + (f"{signal.leverage}x" if signal.leverage else "not stated"),
    ]


def _planned(signal: Signal, result: Assessment, base: str, now: datetime, timezone_name: str) -> list[str]:
    """The plan: each value with where it came from, then the calculated lines."""
    plan = result.plan
    was = {change.field: change for change in plan.changes}

    def row(label: str, value: str, field: str) -> str:
        text = f"{label}: {value} ({plan.sources[field].value})"
        if field in was:
            original = plain(Decimal(was[field].original)) + ("x" if field == "leverage" else "")
            text += f"\n    was {original}: {escape(was[field].reason)}"
        return text

    if plan.entry_kind is EntryKind.MARKET:
        entry = f"market, about {plain(plan.entry_price)}"
    else:
        entry = f"limit order at {plain(plan.entry_price)}"
    lines = [
        row("Entry", entry, "entry"),
        row("TP", plain(plan.take_profit), "tp"),
        row("SL", plain(plan.stop_loss), "sl"),
        row("Leverage", f"{plan.leverage}x", "leverage"),
        row("Amount", usdt(plan.amount), "amount"),
    ]
    if len(signal.take_profits) > 1:
        lines.insert(2, "    the post lists " + ", ".join(plain(tp) for tp in signal.take_profits))

    quantity = f"{plain(plan.quantity)} {escape(base)}".strip()
    lines += [
        "",
        f"Position: {usdt(plan.notional)} ({quantity})",
        f"Liquidation: about {plain(plan.liquidation_price)}",
        f"Loss at SL: {usdt(plan.loss_at_sl)}",
        f"Gain at TP: {usdt(plan.gain_at_tp)}",
        f"Price now: {plain(result.price)} at {local(now, timezone_name, '%H:%M:%S')}",
    ]
    since = "from the entry price" if plan.entry_kind is EntryKind.PRICE else "since the post"
    if result.moved_pct is None:
        lines.append("Moved since the post: not known (no price for the time of the post)")
    else:
        moved = result.moved_pct.quantize(Decimal("0.01"))
        how = "in the trade's direction" if moved > 0 else "against the trade"
        lines.append(f"Moved: {_percent(abs(moved))}% {how} {since}" if moved else f"Moved: 0% {since}")
    return lines


def _findings(result: Assessment) -> list[str]:
    groups = [
        (Severity.REFUSE, "⛔ <b>Cannot be placed</b>"),
        (Severity.CONFIRM, "⚠️ <b>Needs a second tap on Approve</b>"),
        (Severity.NOTE, "ℹ️ <b>Notes</b>"),
    ]
    lines: list[str] = []
    for severity, heading in groups:
        found = [finding.message for finding in result.findings if finding.severity is severity]
        if found:
            lines += ["", heading] + [f"• {escape(message)}" for message in found]
    return lines


def card_body(
    record: SignalRecord,
    result: Assessment | None,
    *,
    mode: str,
    timezone_name: str,
    now: datetime,
    base: str = "",
    channel: str = "",
    problem: str = "",
) -> str:
    """The card, without its last line.

    `result` is the signal as assessed just now. It is None when Bitunix
    could not be reached; `problem` then says so, and the card shows the
    values as the post stated them.
    """
    signal = record.signal
    lines = [
        _badges(record, mode),
        f"<b>{signal.pair} {signal.direction.value}</b>",
        _origin(record, channel, timezone_name),
        _quote(record.raw_text),
        *_pair_and_direction(signal),
    ]
    if result is not None and result.plan is not None:
        lines += _planned(signal, result, base, now, timezone_name)
    else:
        lines += _stated(signal)
    if result is not None:
        lines += _findings(result)
    if problem:
        lines += ["", f"⚠️ {escape(problem)}"]
    return "\n".join(lines)


def card_message(card: Card, timezone_name: str) -> str:
    """The whole card message: the saved body, the night auto note if there is one, and a last
    line saying where the card stands."""
    when = local(card.closed_at or card.expires_at, timezone_name, "%H:%M:%S")
    until = local(card.expires_at, timezone_name)
    if card.status is CardStatus.WAITING and card.auto_at is not None:
        last = (f"🌙 <b>Auto-executes at {local(card.auto_at, timezone_name, '%H:%M:%S')}</b> unless you tap "
                f"a button. A tap stops the countdown, and the card then waits for your answer until {until}.")
    elif card.status is CardStatus.WAITING:
        last = f"Waiting for your answer until {until}."
    elif card.status is CardStatus.EXECUTED and card.auto_executed:
        last = f"🌙 ✅ <b>Auto-executed</b> at {when}. The order was placed."
    elif card.status is CardStatus.EXECUTED:
        last = f"✅ <b>Approved</b> at {when}. The order was placed."
    elif card.status is CardStatus.REJECTED:
        last = f"❌ <b>Rejected</b> at {when}."
    else:
        last = f"⌛ <b>Expired</b> at {when}. It was not answered in time and can no longer be approved."
    # Why a night card waits, or what auto mode did. It stops mattering once the owner has answered.
    note = ""
    if card.auto_note and card.status in (CardStatus.WAITING, CardStatus.EXPIRED):
        note = escape(card.auto_note, quote=False) + "\n"
    return f"{card.text}\n\n{note}{last}"


def card_buttons(card: Card, result: Assessment | None, *, warned: bool = False) -> list[list[Button]]:
    """The rows of buttons under a card. A closed card has none.

    A pair that cannot be traded on Bitunix gets no Approve button and no
    edit buttons: nothing typed on the card could make it tradable.
    `warned` is True after a first tap on Approve was answered with a
    warning: the button then says what a second tap will do.
    """
    if card.status is not CardStatus.WAITING:
        return []
    reject = Button("❌ Reject", f"reject:{card.id}")
    if result is not None and any(finding.code == "not_tradable" for finding in result.findings):
        return [[reject]]

    def edit(field: str) -> Button:
        return Button(FIELDS[field], f"edit:{card.id}:{field}")

    approve = Button("⚠️ Approve anyway" if warned else "✅ Approve", f"approve:{card.id}")
    return [
        [edit("amount"), edit("leverage")],
        [edit("entry"), edit("tp"), edit("sl")],
        [approve, reject],
    ]


# --------------------------------------------------------------------------
# Trade reports
# --------------------------------------------------------------------------

def timing_line(stages: Sequence[tuple[str, datetime | None]]) -> str:
    """How long each stage took: 'posted → detected 0.8 s → card sent 0.4 s → ...'.

    `stages` are (name, time) pairs in order. A stage with no time is left out.
    """
    known = [(name, moment) for name, moment in stages if moment is not None]
    if len(known) < 2:
        return ""
    parts = [known[0][0]]
    for (_, before), (name, moment) in zip(known, known[1:]):
        parts.append(f"{name} {span(moment - before)}")
    return "Timing: " + " → ".join(parts) + f" (total {span(known[-1][1] - known[0][1])})"


def _title(trade: Trade, what: str) -> str:
    return f"<b>{trade.mode.capitalize()} {what}: {trade.pair} {trade.direction.value} {trade.leverage}x</b>"


def opened_text(
    trade: Trade,
    base: str,
    timezone_name: str,
    stages: Sequence[tuple[str, datetime | None]] = (),
) -> str:
    """The report after an order was placed: a filled position, or a limit order that waits."""
    amount = f"{plain(trade.quantity)} {escape(base)}".strip()
    if trade.status is TradeStatus.PENDING:
        lines = [
            "🕓 " + _title(trade, "limit order placed"),
            f"Limit price: {plain(trade.limit_price)}",
            f"Quantity: {amount}",
            f"It fills when the price reaches {plain(trade.limit_price)}. If it has not filled by "
            f"{local(trade.expires_at, timezone_name)}, it is cancelled.",
            f"TP {plain(trade.take_profit)} and SL {plain(trade.stop_loss)} start when it fills.",
        ]
    else:
        filled_later = trade.opened_at != trade.created_at
        notional = trade.quantity * trade.fill_price
        lines = [
            "✅ " + _title(trade, "limit order filled" if filled_later else "trade opened"),
            f"Fill price: {plain(trade.fill_price)}",
            f"Quantity: {amount} ({usdt(notional)} position, {usdt(trade.margin)} margin)",
            f"Fee: {_fee(trade.entry_fee)}",
            f"TP {plain(trade.take_profit)} and SL {plain(trade.stop_loss)} are in place.",
            f"Liquidation: about {_about(trade.liquidation_price)}",
        ]
    if timing := timing_line(stages):
        lines += ["", timing]
    return "\n".join(lines)


_EXITS = {
    ExitReason.TP: "at the take profit",
    ExitReason.SL: "at the stop loss",
    ExitReason.LIQUIDATION: "by liquidation",
    ExitReason.TIMEOUT: "at the market price, after MAX_HOLD_HOURS",
    ExitReason.MANUAL: "by you, at the market price",
}


def closed_text(trade: Trade) -> str:
    """The report when a position closes: how it ended and the result after fees."""
    icon = "🟢" if trade.pnl > 0 else "🔴"
    of_margin = trade.pnl / trade.margin * 100 if trade.margin else Decimal(0)
    exit_price = plain(trade.exit_price)
    if trade.exit_reason is ExitReason.LIQUIDATION:   # an estimate with many decimals, not a traded price
        exit_price = "about " + _about(trade.exit_price)
    return "\n".join([
        f"{icon} " + _title(trade, f"trade closed {_EXITS[trade.exit_reason]}"),
        f"Entry {plain(trade.fill_price)} → exit {exit_price}",
        f"Result: {signed(trade.pnl)} after fees ({_percent(of_margin)}% of the {usdt(trade.margin)} margin)",
        f"Fees: {_fee(trade.entry_fee + trade.exit_fee)}",
        f"Held for {span(trade.closed_at - trade.opened_at)}",
    ])


def cancelled_text(trade: Trade) -> str:
    """The report when a limit order ends without filling."""
    ran_out = trade.expires_at is not None and trade.closed_at >= trade.expires_at
    why = (f"The price did not reach {plain(trade.limit_price)} within LIMIT_TTL_MIN."
           if ran_out else "You cancelled it before it filled.")
    return "⚪ " + _title(trade, "limit order cancelled") + "\n" + why + " Nothing was traded."


# --------------------------------------------------------------------------
# Channel posts that are not signals
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class OpenTrade:
    """An open trade that an update post seems to be about, and why the bot thinks so."""

    pair: str
    direction: Direction
    books: tuple[str, ...]   # "your trade", "baseline book"
    why: str                 # "it names AKE", "it repeats the TP 0.5 and the SL 0.092"


def update_text(text: str, *, channel: str, posted_at: datetime, timezone_name: str,
                about: Sequence[OpenTrade]) -> str:
    """An update post about an open trade, passed on as information. Nothing is acted on."""
    lines = [
        f"ℹ️ <b>Update from {escape(channel or 'the signal channel')}</b> · posted "
        f"{local(posted_at, timezone_name, '%d %b %H:%M')}",
        _quote(text),
        "It looks like it is about:" if len(about) == 1 else "It could be about any of these:",
    ]
    for trade in about:
        lines.append(f"• {trade.pair} {trade.direction.value} ({', '.join(trade.books)}): {escape(trade.why)}")
    lines.append("Information only. Nothing was changed.")
    return "\n".join(lines)


def edited_after_trade_text(text: str, pair: str, direction: Direction) -> str:
    """The post behind a trade that was already placed has been edited."""
    return "\n".join([
        f"✏️ The channel edited the post behind your {pair} {direction.value} trade, after the order was placed.",
        _quote(text),
        "The trade was not changed. Check its TP and SL with /positions if the new text matters.",
    ])


def no_longer_a_signal_text(reason: str) -> str:
    return (f"✏️ The channel edited this post, and it no longer reads as a signal ({escape(reason)}). "
            "The card is unchanged. Reject it if the call was withdrawn.")


def positions_text(
    trades: Sequence[Trade], prices: Mapping[str, Decimal], now: datetime, timezone_name: str
) -> str:
    """The /positions message: every open position and every limit order that waits."""
    if not trades:
        return "No open positions and no waiting orders."
    blocks = []
    for trade in trades:
        price = prices.get(trade.pair)
        now_text = f"now {plain(price)}" if price is not None else "no price right now"
        head = f"<b>{trade.pair} {trade.direction.value} {trade.leverage}x</b> ({trade.mode})"
        if trade.status is TradeStatus.PENDING:
            lines = [
                head + " · limit order waiting",
                f"Limit {plain(trade.limit_price)} · {now_text}",
                f"Cancelled at {local(trade.expires_at, timezone_name)} if not filled",
            ]
        else:
            lines = [
                head + f" · open for {span(now - trade.opened_at)}",
                f"Entry {plain(trade.fill_price)} · {now_text}",
                f"TP {plain(trade.take_profit)} · SL {plain(trade.stop_loss)}",
            ]
            if price is not None:
                so_far = (price - trade.fill_price) * side(trade.direction) * trade.quantity - trade.entry_fee
                lines.append(f"Result so far: {signed(so_far)} (before the exit fee)")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
