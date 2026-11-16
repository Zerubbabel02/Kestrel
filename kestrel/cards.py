"""What the owner reads in Telegram: the captions, the buttons, and what goes on the pictures.

Nothing here talks to Telegram or to Bitunix. Every function takes values that
are already worked out and returns text (or buttons, or a picture to draw), so
each line can be tested with fixed numbers. The design is in
advisor/design/UI_SPEC.md.

The text is Telegram HTML, which knows only a few tags: <b>, <i>, <code>,
<a href="...">, <blockquote> and <blockquote expandable>. Anything that comes
from outside (the post, a channel name, a reason) goes through `escape`
first, so a stray "<" cannot break a message.

Most messages use the "tree" layout: a heading, then rows whose label sits in
<code>, padded to one width, with ├ before every row and └ before the last.

A signal card is one message through the whole life of its trade. Its
caption is edited in place:

* while it waits: the plan, the risk and what stands in the way
  (`card_body`, saved with the card, plus a last line from `card_message`);
* once the order is placed: the open position or the waiting limit order;
* once it ends: how it closed and the result (`trade_caption` for those).

A photo caption may be 1024 characters at most. `fit_caption` makes sure
of that by shortening the quoted post first.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from html import escape as _escape_html
from html import unescape
from zoneinfo import ZoneInfo

from .models import (
    Card,
    CardStatus,
    Direction,
    Edits,
    EntryKind,
    ExitReason,
    Severity,
    Signal,
    SignalRecord,
    Source,
    Trade,
    TradeStatus,
    plain,
    usdt,
)
from .picture import CORAL_LABEL, SAFFRON, NightPicture, ResultPicture, SignalPicture, StatusPicture
from .risk import Assessment, distance_to_pct, side

POST_LIMIT = 300        # characters of the original post quoted on a card
UPDATE_POST_LIMIT = 600 # characters of a post quoted in a text message (an update, an edit)
CAPTION_LIMIT = 1024    # Telegram's limit for a photo caption
FINDING_LIMIT = 120     # characters of one finding on a card: one line each
MINUS = "−"        # a real minus sign, not a hyphen

# The edit buttons: the name used in the button's data, and its label.
FIELDS = {"amount": "💵 Amount", "leverage": "⚡ Leverage", "entry": "📍 Entry", "tp": "🎯 TP", "sl": "🛡️ SL"}
FIELD_NAMES = {"amount": "Amount", "leverage": "Leverage", "entry": "Entry", "tp": "TP", "sl": "SL"}

# What a value's source is called in an edit prompt and its answer.
SOURCE_WORDS = {Source.SIGNAL: "from the post", Source.DEFAULT: "Kestrel default", Source.EDITED: "yours",
                Source.CAPPED: "capped by your limits"}

# The command list on /start, one row per command.
COMMANDS = [
    ("/status", "mode, balance and open trades"),
    ("/positions", "open trades and waiting orders"),
    ("/close JCT", "stop a trade now, at the market price"),
    ("/trade", "make a trade card yourself"),
    ("/stats", "your results so far"),
    ("/card JCT", "a picture of a trade to share"),
    ("/auto on · /auto off", "night auto mode"),
    ("/pause", "kill switch, nothing executes"),
    ("/resume", "allow trades again"),
    ("/settings", "see every setting"),
    ("/set KEY value", "change a setting"),
    ("/paper · /live", "switch mode (live asks to confirm)"),
    ("/export", "your signals and trades as files"),
    ("/cancel", "drop the question the bot asked"),
    ("/start", "this screen"),
]

SHARE_CAPTION = "Ready to share. Hold the picture to forward or save it."


def escape(text: str) -> str:
    """Text from outside, made safe for Telegram HTML. Quotes need no escaping outside a tag."""
    return _escape_html(text, quote=False)


@dataclass(frozen=True)
class Button:
    text: str
    data: str   # what Telegram sends back when the button is tapped, e.g. "approve:7" or "edit:7:tp"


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


def day(moment: datetime, timezone_name: str, *, year: bool = True) -> str:
    """The date on the owner's clock: '15 Nov 2026', or '15 Nov' without the year."""
    there = moment.astimezone(ZoneInfo(timezone_name))
    return f"{there.day} {there:%b %Y}" if year else f"{there.day} {there:%b}"


def moment_text(moment: datetime, timezone_name: str, reference: datetime) -> str:
    """'13:43' when it is the same day as `reference`, else '14 Nov 13:43'."""
    zone = ZoneInfo(timezone_name)
    if moment.astimezone(zone).date() == reference.astimezone(zone).date():
        return local(moment, timezone_name)
    return f"{day(moment, timezone_name, year=False)} {local(moment, timezone_name)}"


def pair_name(pair: str) -> str:
    """'JCTUSDT' as people write it: 'JCT/USDT'."""
    return f"{pair[:-4]}/USDT" if pair.endswith("USDT") and len(pair) > 4 else pair


def money(value: Decimal) -> str:
    """A result in USDT with its sign and two decimals: '+1.97 USDT', '−1.02 USDT', '+3,431.20 USDT'."""
    cents = value.quantize(Decimal("0.01"))
    if cents == 0:
        return "0.00 USDT"
    return ("+" if cents > 0 else MINUS) + format(abs(cents), ",.2f") + " USDT"


def share(value: Decimal) -> str:
    """A result as a share of the margin, as short as reads well: '+171,566%', '−20%', '+3.89%', '0%'.

    Whole numbers from 100% up; below that, up to two decimals.
    """
    rounded = value.quantize(Decimal(1) if abs(value) >= 100 else Decimal("0.01"))
    if rounded == 0:
        return "0%"
    digits = format(abs(rounded), ",") if abs(rounded) >= 100 else plain(abs(rounded))
    return ("+" if rounded > 0 else MINUS) + digits + "%"


def of_margin(value: Decimal, margin: Decimal) -> str:
    """' (+24.4%)': a USDT result as a share of the margin, for beside the USDT figure. '' without a margin."""
    return f" ({share(value / margin * 100)})" if margin else ""


def percent(value: Decimal) -> str:
    """A share with its sign and two decimals: '+39.31%', '−20.31%', '0.00%'."""
    hundredths = value.quantize(Decimal("0.01"))
    if hundredths == 0:
        return "0.00%"
    return ("+" if hundredths > 0 else MINUS) + format(abs(hundredths), ".2f") + "%"


def balance_text(value: Decimal) -> str:
    """A balance with two decimals and no sign: '101.00'."""
    return format(value.quantize(Decimal("0.01")), ".2f")


def _fee(value: Decimal) -> str:
    """A fee is often less than a cent, so it gets four decimal places."""
    return plain(value.quantize(Decimal("0.0001"))) + " USDT"


def _about(value: Decimal) -> str:
    """An estimate such as a liquidation price, cut to six significant digits: 1604.81, 0.0105071."""
    return plain(value.quantize(Decimal(1).scaleb(value.adjusted() - 5)))


def _two_digits(value: Decimal) -> str:
    """A round example of a price: 0.002258 -> 0.0023, 2278.8 -> 2300."""
    return plain(value.quantize(Decimal(1).scaleb(value.adjusted() - 1)))


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def return_pct(trade: Trade) -> Decimal:
    """The result as a share of the margin: pnl ÷ margin × 100."""
    return trade.pnl / trade.margin * 100 if trade.margin else Decimal(0)


def so_far(trade: Trade, price: Decimal, fee_rate: Decimal) -> Decimal:
    """What an open position would bring if it closed at `price` now, after both fees."""
    moved = (price - trade.fill_price) * side(trade.direction) * trade.quantity
    return moved - trade.entry_fee - trade.quantity * price * fee_rate


def tree(rows: Sequence[tuple[str, str]]) -> list[str]:
    """Rows of a tree: the label in <code>, padded to one width, then the value. The last row uses └.

    The values must already be Telegram HTML (escaped where they come from outside).
    """
    width = max(len(label) for label, _ in rows) + 2
    return [f"<code>{'└' if number == len(rows) - 1 else '├'} {label.ljust(width)}</code>{value}"
            for number, (label, value) in enumerate(rows)]


def _quote(raw_text: str, limit: int = POST_LIMIT) -> str:
    text = raw_text.strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + " …"
    return f"<blockquote expandable>{escape(text)}</blockquote>"


# --------------------------------------------------------------------------
# Keeping a caption under 1024 characters
# --------------------------------------------------------------------------

_TAG = re.compile(r"<[^>]+>")
_POST_QUOTE = re.compile(r"<blockquote expandable>([^<]*)</blockquote>\n?")


def visible_length(text: str) -> int:
    """How long Telegram counts a message: the text without its tags, in UTF-16 units (an emoji is 2)."""
    return len(unescape(_TAG.sub("", text)).encode("utf-16-le")) // 2


def fit_caption(text: str, limit: int = CAPTION_LIMIT) -> str:
    """The caption, shortened until Telegram takes it. Usually it is returned as it is.

    In order, until it fits: shorten the quoted post, leave the quote out,
    leave out the notes (ℹ️), leave out the italic legend, and last of all cut
    lines from the end, keeping the very last line (where the card stands).
    Each line of a card is complete HTML on its own, so no tag is ever cut in half.
    """
    if visible_length(text) <= limit:
        return text
    match = _POST_QUOTE.search(text)
    if match:
        inner = unescape(match.group(1))
        keep = len(inner) - (visible_length(text) - limit) - 2
        if keep >= 40:
            shorter = f"<blockquote expandable>{escape(inner[:keep].rstrip())} …</blockquote>"
            text = text.replace(match.group(0), shorter + ("\n" if match.group(0).endswith("\n") else ""), 1)
        if visible_length(text) > limit:
            text = _POST_QUOTE.sub("", text, count=1)
        if visible_length(text) <= limit:
            return text
    lines = text.split("\n")
    for unwanted in ("ℹ️", "<i>"):
        lines = [line for line in lines[:-1] if not line.startswith(unwanted)] + lines[-1:]
        if visible_length("\n".join(lines)) <= limit:
            return "\n".join(lines)
    while len(lines) > 2 and visible_length("\n".join(lines[:-2] + ["…", lines[-1]])) > limit:
        lines.pop(-2)
    return "\n".join(lines[:-2] + ["…", lines[-1]])


# --------------------------------------------------------------------------
# The first two lines of every card
# --------------------------------------------------------------------------

def post_link(record: SignalRecord, username: str = "") -> str | None:
    """The link to the channel post: t.me/<username>/<id>, or t.me/c/<id>/<id> for a private channel."""
    if record.source != "channel" or record.message_id is None:
        return None
    if username:
        return f"https://t.me/{username}/{record.message_id}"
    if record.channel_id is None:
        return None
    digits = str(abs(record.channel_id))
    return f"https://t.me/c/{digits.removeprefix('100')}/{record.message_id}"


def _badges(record: SignalRecord | None, mode: str) -> list[str]:
    badges = [mode.upper()]
    if record is None:
        return badges
    if record.source == "manual":
        badges.append("MANUAL")
    if record.is_late:
        badges.append("LATE")
    if record.signal.direction_inferred:
        badges.append("DIRECTION INFERRED")
    if record.signal.pair_inferred:
        badges.append("PAIR INFERRED")
    return badges


def _header(record: SignalRecord | None, pair: str, direction: Direction, leverage: int | None, *,
            mode: str, channel: str, username: str, timezone_name: str, now: datetime) -> list[str]:
    """🟢 JCT/USDT · LONG · 5x, then the badges, where the signal came from, and when."""
    dot = "🟢" if direction is Direction.LONG else "🔴"
    title = f"{pair_name(pair)} · {direction.value}" + (f" · {leverage}x" if leverage else "")
    second = " ".join(f"<code>{badge}</code>" for badge in _badges(record, mode))
    if record is not None:
        if record.source == "manual":
            second += " · your trade"
        else:
            name = escape(channel or "the signal channel")
            link = post_link(record, username)
            second += f' · from <a href="{_escape_html(link)}">{name}</a>' if link else f" · from {name}"
        second += f" · {moment_text(record.posted_at, timezone_name, now)}"
        if record.is_late:
            second += f" · {span(record.detected_at - record.posted_at)} old when found"
    return [f"{dot} <b>{title}</b>", second]


# --------------------------------------------------------------------------
# The card while it waits
# --------------------------------------------------------------------------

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
    return ["🎯 <b>From the post</b>", *tree([
        ("Entry", entry),
        ("TP", ", ".join(plain(tp) for tp in signal.take_profits) or "not stated"),
        ("SL", plain(signal.stop_loss) if signal.stop_loss is not None else "not stated"),
        ("Lev", f"{signal.leverage}x" if signal.leverage else "not stated"),
    ])]


def _edited(edits: Edits, field: str) -> bool:
    if field == "tp" and edits.tp_pct is not None:
        return True
    return getattr(edits, {"amount": "amount", "leverage": "leverage", "entry": "entry",
                           "tp": "take_profit", "sl": "stop_loss"}[field]) is not None


def _planned(signal: Signal, result: Assessment, edits: Edits) -> list[str]:
    """The plan and the risk, each value marked when it is not what the post said."""
    plan = result.plan
    was = {change.field: change for change in plan.changes}

    def mark(field: str, value: str) -> str:
        source = plan.sources[field]
        if field in was:
            unit = "x" if field == "leverage" else ""
            who = "yours" if _edited(edits, field) else "post"
            return f"{value} <i>({who} {plain(Decimal(was[field].original))}{unit})</i> ✱"
        if source is Source.EDITED and field == "tp" and edits.tp_pct is not None:
            return f"<b>{value}</b> <i>(yours: {share(edits.tp_pct)})</i> ✎"   # the % the owner typed
        if source is Source.EDITED:
            return f"<b>{value}</b> <i>(yours)</i> ✎"
        if source is Source.DEFAULT and field in ("tp", "sl", "leverage"):
            return f"{value} <i>(default)</i>"
        return value

    if plan.entry_kind is EntryKind.MARKET:
        entry = f"market ≈ {plain(plan.entry_price)}"
    else:
        entry = f"limit {plain(plan.entry_price)}"
    take_profit = mark("tp", plain(plan.take_profit))
    if len(signal.take_profits) > 1 and "tp" not in was and plan.sources["tp"] is Source.SIGNAL:
        take_profit += " <i>(post lists " + ", ".join(plain(tp) for tp in signal.take_profits) + ")</i>"
    lines = ["🎯 <b>Plan</b>", *tree([
        ("Entry", mark("entry", entry)),
        ("TP", take_profit),
        ("SL", mark("sl", plain(plan.stop_loss))),
        ("Lev", mark("leverage", f"{plan.leverage}x")),
        ("Size", f"{mark('amount', usdt(plan.amount))} · {usdt(plan.notional)} position"),
    ])]
    lines += ["⚖️ <b>Risk</b>", *tree([
        ("At SL", money(-plan.loss_at_sl) + of_margin(-plan.loss_at_sl, plan.margin)),
        ("At TP", money(plan.gain_at_tp) + of_margin(plan.gain_at_tp, plan.margin)),
        ("Liq", f"≈ {plain(plan.liquidation_price)}"),
    ])]
    legend = []
    if plan.changes:
        legend.append("✱ changed by your limits")
    if any(source is Source.EDITED for source in plan.sources.values()):
        legend.append("✎ your edit")
    legend.append(_moved(result))
    return lines + ["<i>" + " · ".join(legend) + "</i>"]


def _moved(result: Assessment) -> str:
    """'now 0.002091, up 1.95% since the post'. For a limit order, how far the price is from the entry."""
    plan = result.plan
    now = f"now {plain(result.price)}"
    if result.moved_pct is None:
        return f"{now}, no price for the time of the post"
    moved = result.moved_pct.quantize(Decimal("0.01"))
    # moved_pct is positive when the price has run in the trade's direction: up for a long.
    up = (moved > 0) == (plan.direction is Direction.LONG)
    size = plain(abs(moved))
    if plan.entry_kind is EntryKind.PRICE:
        return f"{now}, at the entry price" if moved == 0 else f"{now}, {size}% {'above' if up else 'below'} the entry"
    return f"{now}, unchanged since the post" if moved == 0 else f"{now}, {'up' if up else 'down'} {size}% since the post"


def _inferred(signal: Signal) -> list[str]:
    lines = []
    if signal.direction_inferred:
        where = "above" if signal.direction is Direction.LONG else "below"
        lines.append(f"ℹ️ <b>Direction inferred</b>: the TP is {where} the SL.")
    if signal.pair_inferred and signal.direction_inferred:   # the parser's coin-name rule
        coin = escape(signal.pair.removesuffix("USDT"))
        lines.append(f"ℹ️ <b>Pair inferred</b>: a line of the post starts with the coin name {coin}.")
    elif signal.pair_inferred:
        lines.append("ℹ️ <b>Pair inferred</b>: it is the only pair the post names.")
    return lines


def _findings(result: Assessment) -> list[str]:
    heads = [
        (Severity.REFUSE, "⛔ <b>Cannot be placed</b>: "),
        (Severity.CONFIRM, "⚠️ <b>Needs a second tap</b>: "),
        (Severity.NOTE, "ℹ️ "),
    ]
    return [head + escape(_clip(finding.message, FINDING_LIMIT))
            for severity, head in heads for finding in result.findings if finding.severity is severity]


def card_body(
    record: SignalRecord,
    result: Assessment | None,
    *,
    mode: str,
    timezone_name: str,
    now: datetime,
    edits: Edits = Edits(),
    channel: str = "",
    username: str = "",
    problem: str = "",
) -> str:
    """The card while it waits, without its last line. The bot saves it with the card.

    `result` is the signal as assessed just now. It is None when Bitunix
    could not be reached; `problem` then says so, and the card shows the
    values as the post stated them.
    """
    signal = record.signal
    plan = result.plan if result is not None else None
    leverage = plan.leverage if plan is not None else signal.leverage
    lines = _header(record, signal.pair, signal.direction, leverage, mode=mode, channel=channel,
                    username=username, timezone_name=timezone_name, now=now)
    lines.append(_quote(record.raw_text))
    lines += _planned(signal, result, edits) if plan is not None else _stated(signal)
    lines += _inferred(signal)
    if result is not None:
        lines += _findings(result)
    if problem:
        lines.append(f"⚠️ {escape(problem)}")
    return "\n".join(lines)


def card_message(card: Card, timezone_name: str, *, tradable: bool = True) -> str:
    """The whole caption of a card that has not become a trade: the saved body, the night auto
    note if there is one, and a last line saying where the card stands."""
    when = local(card.closed_at or card.expires_at, timezone_name, "%H:%M:%S")
    until = local(card.expires_at, timezone_name)
    if card.status is CardStatus.WAITING and card.auto_at is not None:
        last = (f"🌙 <b>Auto-executes at {local(card.auto_at, timezone_name, '%H:%M:%S')}</b> unless you tap "
                f"a button. A tap stops the countdown, and the card then waits for your answer until {until}.")
    elif card.status is CardStatus.WAITING:
        last = (f"⏳ Edit anything below, then Approve. Open until {until}." if tradable
                else f"⏳ Only Reject is left. Open until {until}.")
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
        note = escape(card.auto_note) + "\n"
    return fit_caption(f"{card.text}\n{note}{last}")


def untradable(result: Assessment | None) -> bool:
    """True when Bitunix will not trade the pair: nothing typed on the card could change that."""
    return result is not None and any(finding.code == "not_tradable" for finding in result.findings)


def has_changes(card: Card, result: Assessment | None) -> bool:
    """True when the bot's limits changed a value of the signal, so there is something for Why ✱ to explain.

    Without a fresh assessment, the saved card says it: its legend carries ✱.
    """
    if result is not None and result.plan is not None:
        return bool(result.plan.changes)
    return "✱" in card.text


def card_buttons(card: Card, result: Assessment | None, *, warned: bool = False) -> list[list[Button]]:
    """The rows of buttons under a waiting card. A closed card has none.

    A pair that cannot be traded on Bitunix gets only Reject. `warned` is
    True after a first tap on Approve was answered with a warning: the button
    then says what a second tap will do.
    """
    if card.status is not CardStatus.WAITING:
        return []
    reject = Button("❌ Reject", f"reject:{card.id}")
    if untradable(result):
        return [[reject]]

    def edit(field: str) -> Button:
        return Button(FIELDS[field], f"edit:{card.id}:{field}")

    second = [edit("tp"), edit("sl")]
    if has_changes(card, result):
        second.append(Button("❔ Why ✱", f"why:{card.id}"))
    approve = Button("⚠️ Approve anyway" if warned else "✅ Approve", f"approve:{card.id}")
    return [[edit("amount"), edit("leverage"), edit("entry")], second, [approve, reject]]


def why_text(result: Assessment) -> str:
    """Why ✱: each value the limits changed, what it was, and why. Plain text, for a pop-up."""
    names = {"tp": "TP", "sl": "SL", "leverage": "Lev"}
    lines = []
    for change in result.plan.changes:
        unit = "x" if change.field == "leverage" else ""
        lines.append(f"{names.get(change.field, change.field)} {plain(Decimal(change.original))}{unit} → "
                     f"{plain(Decimal(change.used))}{unit}: {change.reason}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Editing a value
# --------------------------------------------------------------------------

_EDIT_TITLES = {"amount": "💵 <b>New amount</b>", "leverage": "⚡ <b>New leverage</b>",
                "entry": "📍 <b>New entry</b>", "tp": "🎯 <b>New take profit</b>", "sl": "🛡️ <b>New stop loss</b>"}


def _value(field: str, plan) -> str:
    """A field's value in the plan, as the owner reads it."""
    if field == "amount":
        return usdt(plan.amount)
    if field == "leverage":
        return f"{plan.leverage}x"
    if field == "entry":
        return f"market ≈ {plain(plan.entry_price)}" if plan.entry_kind is EntryKind.MARKET \
            else f"limit {plain(plan.entry_price)}"
    return plain(plan.take_profit if field == "tp" else plan.stop_loss)


def _tp_share(plan, take_profit: Decimal, basis: str) -> str:
    """' (+600%)': what a take profit makes, as the % the TP edit takes (of the margin, or of the price)."""
    distance = (take_profit - plan.entry_price) * side(plan.direction) / plan.entry_price
    return f" ({share(distance_to_pct(distance, plan.leverage, basis))})"


def edit_prompt(field: str, record: SignalRecord, result: Assessment | None, edits: Edits,
                settings: Mapping | None = None) -> tuple[str, str]:
    """The question under the card after an edit button, and the label of its Keep button."""
    signal = record.signal
    basis = settings["PCT_BASIS"] if settings else "margin"
    lines = [f"{_EDIT_TITLES[field]} · {pair_name(signal.pair)} {signal.direction.value}"]
    plan = result.plan if result is not None else None
    rows, keep = [], "↩️ Keep it as it is"
    if plan is not None:
        current = _value(field, plan)
        source = SOURCE_WORDS[plan.sources[field]]
        if record.source == "manual" and plan.sources[field] is Source.SIGNAL:
            source = "from your trade"
        extra = _tp_share(plan, plan.take_profit, basis) if field == "tp" else ""
        rows.append(("Now", f"{escape(current)}{extra} <i>({source})</i>"))
        keep = "↩️ Keep " + ("market" if current.startswith("market") else current)
        if field == "tp" and signal.take_profits:
            pick = settings["TP_PICK"] if settings else "first"
            posted = signal.take_profits[0 if pick == "first" else -1]
            whose = "Yours" if record.source == "manual" else "Post"
            rows.append((whose, plain(posted) + _tp_share(plan, posted, basis)))
    if result is not None and result.price is not None:
        rows.append(("Price", plain(result.price)))
    if rows:
        lines += tree(rows)
    if field == "amount":
        lines.append("Send the new amount in USDT, for example 10")
    elif field == "leverage":
        lines.append("Send the new leverage, for example 5")
    elif field == "entry":
        lines.append("Send a price for a limit order, or <code>market</code>")
    else:
        example = None
        if plan is not None:
            example = plan.take_profit if field == "tp" else plan.stop_loss
        elif result is not None:
            example = result.price
        if field == "tp":
            share_of = "of the margin" if basis == "margin" else "of the price"
            price = _two_digits(example) if example else "0.0023"
            lines.append(f"Send a price ({price}) or a profit % {share_of} (600%)")
        else:
            lines.append("Send the new price" + (f", for example {_two_digits(example)}" if example else ""))
    if _edited(edits, field):
        lines.append("Send <code>reset</code> to undo your edit.")
    return "\n".join(lines), keep


def edit_done(field: str, result: Assessment | None, *, reset: bool = False, edits: Edits = Edits()) -> str:
    """The answer once a new value is taken: what it is now, and what it does to the trade."""
    name = FIELD_NAMES[field]
    if result is None or result.plan is None:
        return f"✅ <b>{name} changed.</b>\nThe card above is updated ↑"
    plan = result.plan
    source = plan.sources[field]
    how = "(your edit)" if source is Source.EDITED else f"({SOURCE_WORDS[source]})"
    if field == "tp" and source is Source.EDITED and edits.tp_pct is not None:
        how = f"(your edit: {share(edits.tp_pct)})"
    head = f"✅ <b>{name} {'back to' if reset else 'set to'} {escape(_value(field, plan))}</b> {how}"
    row = {
        "tp": ("At TP", money(plan.gain_at_tp) + of_margin(plan.gain_at_tp, plan.margin)),
        "sl": ("At SL", money(-plan.loss_at_sl) + of_margin(-plan.loss_at_sl, plan.margin)),
        "amount": ("Size", f"{usdt(plan.notional)} position"),
        "leverage": ("Liq", f"≈ {plain(plan.liquidation_price)}"),
        "entry": ("Price", f"now {plain(result.price)}"),
    }[field]
    return "\n".join([head, *tree([row]), "The card above is updated ↑"])


# --------------------------------------------------------------------------
# The card once it is a trade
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


def _details(trade: Trade, base: str, stages: Sequence[tuple[str, datetime | None]], auto: bool) -> str:
    """The fill report the brief asks for, folded away: fill price, quantity, fee, and the time of each stage."""
    amount = f"{plain(trade.quantity)} {base}".strip()
    if trade.fill_price is not None:
        rows = [
            f"Fill {plain(trade.fill_price)} · {amount}",
            f"{usdt(trade.quantity * trade.fill_price)} position · {usdt(trade.margin)} margin",
            f"Fee {_fee(trade.entry_fee)} · liquidation ≈ {_about(trade.liquidation_price)}",
        ]
        title = "🧾 Fill details"
    else:
        limit = plain(trade.limit_price) if trade.limit_price is not None else "market"
        rows = [f"Limit {limit} · {amount}", f"{usdt(trade.margin)} margin"]
        title = "🧾 Order details"
    if auto:
        rows.append("Placed by night auto mode")
    if timing := timing_line(stages):
        rows.append(timing)
    return f"<blockquote expandable>{title}\n" + escape("\n".join(rows)) + "</blockquote>"


_EXIT_HEADINGS = {
    ExitReason.TP: "✅ <b>Closed at take profit</b>",
    ExitReason.SL: "🛑 <b>Closed at stop loss</b>",
    ExitReason.MANUAL: "✋ <b>Closed by you</b>",
    ExitReason.TIMEOUT: "⏱ <b>Closed at the time limit</b>",
    ExitReason.LIQUIDATION: "💥 <b>Liquidated</b>",
}


def _exit_price(trade: Trade) -> str:
    if trade.exit_reason is ExitReason.LIQUIDATION:   # an estimate with many decimals, not a traded price
        return "≈ " + _about(trade.exit_price)
    return plain(trade.exit_price)


def trade_caption(
    record: SignalRecord | None,
    trade: Trade,
    *,
    timezone_name: str,
    now: datetime,
    channel: str = "",
    username: str = "",
    price: Decimal | None = None,
    base: str = "",
    stages: Sequence[tuple[str, datetime | None]] = (),
    auto: bool = False,
    fee_rate: Decimal = Decimal("0.0006"),
) -> str:
    """The card's caption once its order was placed: open, waiting to fill, closed or cancelled.

    `price` is the live price, for an open position or a waiting order; the
    result so far is worked out from it after both fees.
    """
    lines = _header(record, trade.pair, trade.direction, trade.leverage, mode=trade.mode, channel=channel,
                    username=username, timezone_name=timezone_name, now=now)
    if trade.status is TradeStatus.OPEN:
        lines.append(f"📈 <b>Open</b> since {moment_text(trade.opened_at, timezone_name, now)} · "
                     f"{span(now - trade.opened_at)}")
        rows = [("Entry", plain(trade.fill_price))]
        if price is not None:
            result = so_far(trade, price, fee_rate)
            rows += [("Now", plain(price)),
                     ("So far", f"<b>≈ {money(result)}</b> ({percent(result / trade.margin * 100)})")]
        rows += [("TP", plain(trade.take_profit)), ("SL", plain(trade.stop_loss))]
        lines += tree(rows)
        lines.append("<i>After fees. Tap 🔄 to update.</i>" if price is not None
                     else "<i>No price right now. Tap 🔄 to try again.</i>")
        lines.append(_details(trade, base, stages, auto))
    elif trade.status is TradeStatus.PENDING:
        lines.append(f"🕓 <b>Waiting to fill</b> at {plain(trade.limit_price)}" if trade.limit_price is not None
                     else "🕓 <b>Waiting for Bitunix to confirm the fill</b> (market order)")
        rows = [("Now", plain(price))] if price is not None else []
        rows += [("TP", plain(trade.take_profit)), ("SL", plain(trade.stop_loss)),
                 ("Cancel", f"at {local(trade.expires_at, timezone_name)} if not filled")]
        lines += tree(rows)
        lines.append("<i>The TP and SL start when it fills.</i>")
        lines.append(_details(trade, base, stages, auto))
    elif trade.status is TradeStatus.CLOSED:
        lines.append(_EXIT_HEADINGS[trade.exit_reason])
        lines += tree([
            ("Opened", f"{moment_text(trade.opened_at, timezone_name, trade.closed_at)} at {plain(trade.fill_price)}"),
            ("Closed", f"{moment_text(trade.closed_at, timezone_name, now)} at {_exit_price(trade)}"),
            ("Result", f"<b>{money(trade.pnl)}</b> ({percent(return_pct(trade))})"),
            ("Held", span(trade.closed_at - trade.opened_at)),
        ])
        lines.append(f"<i>After both fees ({_fee(trade.entry_fee + trade.exit_fee)}).</i>")
    else:
        ran_out = trade.expires_at is not None and trade.closed_at >= trade.expires_at
        why = "the price did not reach it in time" if ran_out else "cancelled by you"
        if trade.limit_price is None:
            why = "it did not fill"
        lines.append("⚪ <b>Order cancelled</b>")
        lines += tree([("Limit", plain(trade.limit_price) if trade.limit_price is not None else "market"),
                       ("Ended", f"{moment_text(trade.closed_at, timezone_name, now)}, {why}")])
        lines.append("Nothing was traded.")
    return fit_caption("\n".join(lines))


def trade_buttons(trade: Trade) -> list[list[Button]]:
    if trade.status is TradeStatus.OPEN:
        return [[Button("🔄 Refresh", f"refresh:{trade.id}"), Button("✋ Close now", f"close:{trade.id}")]]
    if trade.status is TradeStatus.PENDING:
        return [[Button("✋ Cancel order", f"close:{trade.id}")]]
    return []


def close_question(trade: Trade, price: Decimal | None, fee_rate: Decimal) -> str:
    """✋ Close now asks first: what it would do, at what price, and the result it would give."""
    name = f"{pair_name(trade.pair)} {trade.direction.value}"
    if trade.status is TradeStatus.PENDING:
        limit = plain(trade.limit_price) if trade.limit_price is not None else "market"
        rows = [("Limit", limit)] + ([("Now", plain(price))] if price is not None else [])
        note = ("If part of it has filled already, that part stays open with its TP and SL."
                if trade.mode == "live" else "Nothing has been traded yet.")
        return "\n".join([f"✋ <b>Cancel the {name} order?</b>", *tree(rows), note])
    rows = [("Price", plain(price) if price is not None else "not known right now")]
    if price is not None:
        result = so_far(trade, price, fee_rate)
        rows.append(("Result", f"≈ {money(result)} ({percent(result / trade.margin * 100)})"))
    rows.append(("How", "at the market price, win or lose"))
    return "\n".join([f"✋ <b>Close {name} now?</b>", *tree(rows), "The TP and SL are cancelled with it."])


def close_buttons(trade: Trade) -> list[list[Button]]:
    if trade.status is TradeStatus.PENDING:
        return [[Button("✅ Yes, cancel it", f"closeyes:{trade.id}"), Button("↩️ Keep it", "closeno")]]
    return [[Button("✅ Yes, close it", f"closeyes:{trade.id}"), Button("↩️ Keep it open", "closeno")]]


# --------------------------------------------------------------------------
# Results and share cards
# --------------------------------------------------------------------------

_EXIT_WORDS = {ExitReason.TP: "closed at take profit", ExitReason.SL: "closed at stop loss",
               ExitReason.MANUAL: "closed by you", ExitReason.TIMEOUT: "closed at the time limit",
               ExitReason.LIQUIDATION: "liquidated"}
_EXIT_SHORT = {ExitReason.TP: "at take profit", ExitReason.SL: "at stop loss", ExitReason.MANUAL: "by you",
               ExitReason.TIMEOUT: "at the time limit", ExitReason.LIQUIDATION: "by liquidation"}
_PICTURE_LABELS = {ExitReason.TP: "TAKE PROFIT HIT", ExitReason.SL: "STOP LOSS HIT", ExitReason.MANUAL: "CLOSED BY YOU",
                   ExitReason.TIMEOUT: "TIME LIMIT", ExitReason.LIQUIDATION: "LIQUIDATED"}


def result_event(trade: Trade) -> str:
    """Which art a closed trade gets: loss (pnl ≤ 0), bigwin (+100% of the margin or more) or win."""
    if trade.pnl <= 0:
        return "loss"
    return "bigwin" if return_pct(trade) >= 100 else "win"


def result_caption(trade: Trade) -> str:
    dot = "🟢" if trade.pnl > 0 else "🔴"
    return (f"{dot} {pair_name(trade.pair)} {trade.direction.value} {_EXIT_WORDS[trade.exit_reason]} · "
            f"<b>{money(trade.pnl)}</b>")


def result_buttons(trade: Trade) -> list[list[Button]]:
    return [[Button("🖼️ Share", f"share:{trade.id}"), Button("📈 Stats", "stats"), Button("🗑️ Delete", "delete")]]


def result_picture(trade: Trade, timezone_name: str, *, manual: bool, only_pct: bool = False) -> ResultPicture:
    """What the picture of a closed trade shows. `only_pct` leaves the USDT amount out, for sharing."""
    reason = trade.exit_reason
    if reason is ExitReason.TP:
        colour = SAFFRON
    elif reason in (ExitReason.SL, ExitReason.LIQUIDATION):
        colour = CORAL_LABEL
    else:
        colour = SAFFRON if trade.pnl > 0 else CORAL_LABEL
    return ResultPicture(
        label=_PICTURE_LABELS[reason],
        label_color=colour,
        pair=pair_name(trade.pair),
        side=f"{trade.direction.value} {trade.leverage}x",
        long=trade.direction is Direction.LONG,
        big=percent(return_pct(trade)),
        good=trade.pnl > 0,
        amount=None if only_pct else money(trade.pnl),
        note="Return on the margin" if only_pct else f"on the {usdt(trade.margin)} margin",
        stats=(("ENTRY", plain(trade.fill_price)), ("EXIT", _exit_price(trade)),
               ("HELD", span(trade.closed_at - trade.opened_at))),
        date=day(trade.closed_at, timezone_name),
        pills=(trade.mode.upper(),) + (("MANUAL",) if manual else ()),
    )


def share_question(trade: Trade, timezone_name: str) -> str:
    return "\n".join([
        f"🖼️ <b>Share card</b> · {pair_name(trade.pair)} {trade.direction.value}",
        *tree([("Result", f"{percent(return_pct(trade))} · {money(trade.pnl)}"),
               ("Closed", f"{day(trade.closed_at, timezone_name, year=False)}, {_EXIT_SHORT[trade.exit_reason]}")]),
        "Show the USDT amount on the picture?",
    ])


def share_buttons(trade: Trade) -> list[list[Button]]:
    return [[Button("💵 % and USDT", f"pic:{trade.id}:u"), Button("🙈 Only %", f"pic:{trade.id}:p")]]


def share_picture_buttons(trade: Trade, only_pct: bool) -> list[list[Button]]:
    return [[Button("🎲 Another picture", f"again:{trade.id}:{'p' if only_pct else 'u'}"),
             Button("🗑️ Delete", "delete")]]


# --------------------------------------------------------------------------
# A new signal's picture
# --------------------------------------------------------------------------

def signal_picture(record: SignalRecord, result: Assessment | None, *, mode: str,
                   timezone_name: str) -> SignalPicture:
    signal = record.signal
    kind = result.plan.entry_kind if result is not None and result.plan is not None else signal.entry_kind
    return SignalPicture(
        pair=pair_name(signal.pair),
        long=signal.direction is Direction.LONG,
        entry="Limit entry" if kind in (EntryKind.PRICE, EntryKind.RANGE) else "Market entry",
        when=f"{day(record.posted_at, timezone_name)} · {local(record.posted_at, timezone_name)}",
        pills=(mode.upper(),) + (("MANUAL",) if record.source == "manual" else ()),
    )


# --------------------------------------------------------------------------
# /status and /start
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Desk:
    """The account at a glance, for /status and /start. The bot gathers it; the functions below word it."""

    mode: str                  # "paper" or "live"
    paused: bool
    start_balance: Decimal     # PAPER_BALANCE_USDT
    realised: Decimal          # the result of every closed trade of the owner's in this mode, after fees
    free: Decimal | None       # free balance: what a new trade may use. None: Bitunix did not say (live)
    today: Decimal             # the result of the trades closed today
    closed: int
    won: int
    lost: int
    open: int                  # open positions and waiting orders
    max_open: int
    open_pairs: tuple[str, ...]
    waiting: int               # cards waiting for an answer
    auto: bool                 # night auto mode is on
    auto_state: str            # one line: "off", or the window and tonight's count
    window: str                # "00:00 to 07:00"
    channel: str               # "WILSON SPACE, watching"; "" when the listener is off
    wallet: Decimal | None = None   # live: the Bitunix futures balance; None when Bitunix did not answer
    in_use: Decimal | None = None   # live: what positions and waiting orders hold of it
    live_open: int = 0              # paper mode: live trades still running on Bitunix

    @property
    def balance(self) -> Decimal | None:
        """Paper: the starting balance plus every result. Live: what Bitunix says the account holds."""
        if self.mode == "live":
            return self.wallet
        return self.start_balance + self.realised

    @property
    def balance_shown(self) -> str:
        return "unknown" if self.balance is None else f"{balance_text(self.balance)} USDT"


def window_hours(settings: Mapping) -> str:
    """The night window without the timezone: '00:00 to 07:00'."""
    return f"{settings['AUTO_WINDOW_START']:%H:%M} to {settings['AUTO_WINDOW_END']:%H:%M}"


def status_caption(desk: Desk) -> str:
    """The caption of /status: one line, and the details folded away under it."""
    opened = "nothing open" if desk.open == 0 else f"{desk.open} open"
    where = " on Bitunix" if desk.mode == "live" else ""
    first = f"📊 {desk.mode.capitalize()} balance{where} <b>{desk.balance_shown}</b> · {opened}"
    if desk.paused:
        first += " · ⏸️ <b>paused</b>"
    rows = [
        ("Trading", "<b>PAUSED</b>, nothing executes until /resume" if desk.paused else "on"),
        ("Auto", escape(desk.auto_state)),
        ("Channel", escape(desk.channel) if desk.channel else "not watched (the listener is off)"),
        ("Open", f"{desk.open} of {desk.max_open}" + (f" ({', '.join(desk.open_pairs)})" if desk.open_pairs else "")),
        ("Waiting", f"{desk.waiting} card" + ("" if desk.waiting == 1 else "s")),
        ("Free", usdt(desk.free) if desk.free is not None else "unknown: Bitunix did not answer"),
    ]
    if desk.mode == "live" and desk.in_use is not None:
        rows.append(("In use", usdt(desk.in_use) + " in positions and orders"))
    rows.append(("Today", money(desk.today)))
    if desk.live_open:
        rows.append(("Live", f"{desk.live_open} trade(s) still running on Bitunix: /positions"))
    return first + "\n<blockquote expandable>⚙️ <b>Details</b>\n" + "\n".join(tree(rows)) + "</blockquote>"


def status_buttons() -> list[list[Button]]:
    return [[Button("🔄 Refresh", "status:refresh"), Button("📂 Positions", "go:positions")]]


def status_picture(desk: Desk, timezone_name: str, now: datetime) -> StatusPicture:
    if desk.mode == "live":
        # Bitunix's own balance. Kestrel did not start it, so the change is only that of its own live trades.
        balance = "—" if desk.balance is None else balance_text(desk.balance)
        change = f"{money(desk.realised)} from Kestrel's live trades"
    else:
        pct = desk.realised / desk.start_balance * 100 if desk.start_balance else Decimal(0)
        balance = balance_text(desk.balance)
        change = f"{money(desk.realised)} · {percent(pct)} all time"
    return StatusPicture(
        label=f"{desk.mode.upper()} BALANCE",
        balance=balance,
        change=change,
        good=desk.realised >= 0,
        stats=(("TRADES", str(desk.closed)), ("WON", str(desk.won)), ("LOST", str(desk.lost)),
               ("OPEN", str(desk.open))),
        night=desk.window if desk.auto else None,
        date=day(now, timezone_name),
        pills=(desk.mode.upper(),),
    )


def start_caption(desk: Desk) -> str:
    """The caption of /start: a welcome, your desk, and the commands folded away."""
    if desk.paused:
        mode = f"{desk.mode.upper()} · <b>paused</b>, nothing executes"
    else:
        mode = f"{desk.mode.upper()} · " + ("no real orders" if desk.mode == "paper" else "<b>real orders</b>")
    rows = tree([
        ("Mode", mode),
        ("Balance", desk.balance_shown + (" on Bitunix" if desk.mode == "live" else "")),
        ("Open", f"{desk.open} of {desk.max_open}"),
        ("Channel", escape(desk.channel) if desk.channel else "not watched"),
        ("Night", f"auto on, {desk.window}" if desk.auto else "auto off"),
    ])
    commands = [f"{command}: {text}" for command, text in COMMANDS]
    return "\n".join([
        "👋 <b>Welcome back to Kestrel</b>",
        "Signals in. You decide.",
        "<blockquote>📊 <b>Your desk</b>\n" + "\n".join(rows) + "</blockquote>",
        "<blockquote expandable>📖 <b>Commands</b>\n" + "\n".join(commands) + "</blockquote>",
    ])


def start_buttons(paused: bool) -> list[list[Button]]:
    switch = Button("▶️ Resume", "go:resume") if paused else Button("⏸️ Pause", "go:pause")
    return [
        [Button("📊 Status", "go:status"), Button("📂 Positions", "go:positions"), Button("📈 Stats", "go:stats")],
        [Button("⚙️ Settings", "go:settings"), Button("🌙 Night auto", "go:auto"), switch],
    ]


def night_picture(settings: Mapping, mode: str, now: datetime) -> NightPicture:
    """The picture on the answer to /auto on."""
    return NightPicture(
        window=window_hours(settings),
        detail=f"{plain(settings['NIGHT_AMOUNT_USDT'])} USDT a trade · "
               f"at most {settings['MAX_AUTO_TRADES_PER_NIGHT']} a night",
        date=f"{settings['TIMEZONE']} · {day(now, settings['TIMEZONE'])}",
        pills=(mode.upper(),),
    )


# --------------------------------------------------------------------------
# /positions
# --------------------------------------------------------------------------

def positions_text(trades: Sequence[Trade], prices: Mapping[str, Decimal], now: datetime, timezone_name: str,
                   fee_rate: Decimal = Decimal("0.0006")) -> str:
    """The /positions message: every open position and every limit order that waits."""
    if not trades:
        return "📂 No open trades and no waiting orders."
    blocks = [f"📂 <b>Open trades</b> · {len(trades)}"]
    for trade in trades:
        price = prices.get(trade.pair)
        now_text = plain(price) if price is not None else "no price right now"
        dot = "🟢" if trade.direction is Direction.LONG else "🔴"
        title = f"{dot} <b>{pair_name(trade.pair)} · {trade.direction.value} · {trade.leverage}x</b>"
        if trade.mode == "live":
            title += " · <code>LIVE</code>"
        if trade.status is TradeStatus.PENDING:
            lines = [title + " · waiting to fill", *tree([
                ("Limit", plain(trade.limit_price) if trade.limit_price is not None else "market"),
                ("Now", now_text),
                ("Cancel", f"at {local(trade.expires_at, timezone_name)} if not filled"),
            ])]
        else:
            rows = [("Entry", plain(trade.fill_price)), ("Now", now_text)]
            if price is not None:
                result = so_far(trade, price, fee_rate)
                rows.append(("So far", f"≈ {money(result)} ({percent(result / trade.margin * 100)})"))
            rows += [("TP", plain(trade.take_profit)), ("SL", plain(trade.stop_loss))]
            lines = [title + f" · open {span(now - trade.opened_at)}", *tree(rows)]
        blocks.append("\n".join(lines))
    if any(trade.status is TradeStatus.OPEN for trade in trades):
        blocks.append("<i>Results so far are after both fees.</i>")
    return "\n\n".join(blocks)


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
    trade_id: int | None = None   # the owner's own trade among them, if there is one


def update_text(text: str, *, channel: str, posted_at: datetime, timezone_name: str,
                about: Sequence[OpenTrade]) -> str:
    """An update post about an open trade, passed on as information. Nothing is acted on."""
    lines = [
        f"ℹ️ <b>Update from {escape(channel or 'the signal channel')}</b> · posted "
        f"{local(posted_at, timezone_name, '%d %b %H:%M')}",
        _quote(text, UPDATE_POST_LIMIT),
        "It looks like it is about:" if len(about) == 1 else "It could be about any of these:",
    ]
    for trade in about:
        lines.append(f"• {trade.pair} {trade.direction.value} ({', '.join(trade.books)}): {escape(trade.why)}")
    lines.append("<i>Information only. Nothing was changed.</i>")
    return "\n".join(lines)


def update_results(trades: Sequence[Trade], prices: Mapping[str, Decimal], fee_rate: Decimal) -> list[str]:
    """Under an update post: where each of the owner's own trades it is about stands now."""
    lines = []
    for trade in trades:
        name = f"Your {escape(trade.pair.removesuffix('USDT'))} trade"
        if trade.mode == "live":
            name += " (<code>LIVE</code>)"
        price = prices.get(trade.pair)
        if trade.status is TradeStatus.OPEN and price is None:
            lines.append(f"📈 <b>{name}</b>: no price right now. Tap 🔄 to try again.")
        elif trade.status is TradeStatus.OPEN:
            result = so_far(trade, price, fee_rate)
            lines.append(f"📈 <b>{name}</b>: now {share(result / trade.margin * 100)} · {money(result)}")
        elif trade.status is TradeStatus.PENDING:
            limit = plain(trade.limit_price) if trade.limit_price is not None else "market"
            lines.append(f"🕓 <b>{name}</b>: the order waits to fill at {limit}.")
        elif trade.status is TradeStatus.CLOSED:
            lines.append(f"🏁 <b>{name}</b> has ended: {money(trade.pnl)}{of_margin(trade.pnl, trade.margin)}.")
        else:
            lines.append(f"⚪ <b>{name}</b>: the order was cancelled. Nothing was traded.")
    return lines


def with_results(text: str, results: Sequence[str]) -> str:
    """An update message with the owner's results put in above its last line ("Information only")."""
    if not results:
        return text
    head, _, last = text.rpartition("\n")
    return "\n".join([head, *results, last])


def update_buttons(trades: Sequence[Trade]) -> list[list[Button]]:
    """🔄 Refresh and ✋ Close now under an update post. Close now asks first, as it does on the card."""
    active = [trade for trade in trades if trade.is_active]
    if not active:
        return []

    def close(trade: Trade, many: bool) -> Button:
        coin = trade.pair.removesuffix("USDT")
        if trade.status is TradeStatus.PENDING:
            return Button(f"✋ Cancel {coin}" if many else "✋ Cancel order", f"close:{trade.id}")
        return Button(f"✋ Close {coin}" if many else "✋ Close now", f"close:{trade.id}")

    if len(active) == 1:
        return [[Button("🔄 Refresh", "upd"), close(active[0], False)]]
    return [[Button("🔄 Refresh", "upd")]] + [[close(trade, True)] for trade in active]


def edited_after_trade_text(text: str, pair: str, direction: Direction) -> str:
    """The post behind a trade that was already placed has been edited."""
    return "\n".join([
        f"✏️ The channel edited the post behind your {pair} {direction.value} trade, after the order was placed.",
        _quote(text, UPDATE_POST_LIMIT),
        "The trade was not changed. Check its TP and SL with /positions if the new text matters.",
    ])


def no_longer_a_signal_text(reason: str) -> str:
    return (f"✏️ The channel edited this post, and it no longer reads as a signal ({escape(reason)}). "
            "The card is unchanged. Reject it if the call was withdrawn.")
