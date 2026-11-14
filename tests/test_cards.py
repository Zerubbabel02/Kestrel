"""Card and report text tests.

Everything in cards.py is a plain function: values in, text out. Like the
risk tests, these use a made-up pair priced at exactly 1 USDT, so the numbers
on a card can be checked in the head: at 5x, 5 USDT buys 25 coins.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from kestrel.cards import (
    POST_LIMIT,
    Button,
    cancelled_text,
    card_body,
    card_buttons,
    card_message,
    closed_text,
    opened_text,
    positions_text,
    span,
    timing_line,
)
from kestrel.models import (
    LATE_AFTER,
    Book,
    Card,
    CardStatus,
    Direction,
    Edits,
    EntryKind,
    ExitReason,
    Finding,
    PairRules,
    Severity,
    Signal,
    SignalRecord,
    Tier,
    Trade,
    TradeStatus,
)
from kestrel.risk import Account, Assessment, build_plan, check_guards, moved_pct

from conftest import settings_with

LONG, SHORT = Direction.LONG, Direction.SHORT
POSTED = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)    # 13:00 on the owner's clock
NOW = POSTED + timedelta(seconds=5)
LAGOS = "Africa/Lagos"

RULES = PairRules(
    symbol="TESTUSDT", base="TEST",
    min_qty=D("1"), qty_step=D("1"), price_step=D("0.0001"),
    max_leverage=50, min_leverage=1,
    max_market_qty=D("1000000"), max_limit_qty=D("5000000"),
    status="OPEN", api_supported=True,
)
TIERS = (Tier(start=D("0"), end=D("10000"), leverage=50, mmr=D("0.015")),)


def signal(direction=LONG, **values) -> Signal:
    return Signal("TESTUSDT", direction, **values)


def record(sig=None, *, source="channel", age=timedelta(0), text="Test/usdt long") -> SignalRecord:
    """A saved signal that was `age` old when the bot first saw it.

    The post is one line long, so on every card of these tests the quote is
    line 3, the pair and direction are lines 4 and 5, and the values start at line 6.
    """
    return SignalRecord(
        id=1, source=source, channel_id=None if source == "manual" else -100123,
        message_id=None if source == "manual" else 7, posted_at=POSTED - age, detected_at=POSTED,
        edited_at=None, is_late=age > LATE_AFTER, raw_text=text, signal=sig or signal(),
    )


def assessed(sig=None, price="1", reference=None, edits=Edits(), account=Account(D("1000")), **settings):
    """The signal as the risk engine sees it at this price: its plan and the guards."""
    values = settings_with(**settings)
    reference = None if reference is None else D(reference)
    plan = build_plan(sig or signal(), values, RULES, TIERS, D(price), edits=edits, reference=reference)
    guards = check_guards(plan, values, account, D(price), reference=reference)
    if plan.entry_kind is EntryKind.PRICE:
        reference = plan.entry_price
    moved = moved_pct(plan.direction, reference, D(price)) if reference else None
    return Assessment(plan, plan.findings + tuple(guards), D(price), moved)


def body(rec=None, result=None, **options) -> list[str]:
    options = {"mode": "paper", "timezone_name": LAGOS, "now": NOW, "base": "TEST", **options}
    return card_body(rec or record(), result, **options).splitlines()


def a_card(**changes) -> Card:
    values = dict(id=7, signal_id=1, status=CardStatus.WAITING, created_at=POSTED,
                  expires_at=POSTED + timedelta(minutes=30), text="the card")
    values.update(changes)
    return Card(**values)


def a_trade(**changes) -> Trade:
    """An open paper long: 25 TEST at 1 USDT with 5x, 5 USDT of margin."""
    values = dict(
        id=3, signal_id=1, book=Book.OWNER, mode="paper", status=TradeStatus.OPEN,
        pair="TESTUSDT", direction=LONG, leverage=5, quantity=D("25"),
        entry_kind=EntryKind.MARKET, limit_price=None,
        take_profit=D("1.08"), stop_loss=D("0.96"), mmr=D("0.015"), margin=D("5"),
        created_at=POSTED, checked_at=POSTED, opened_at=POSTED,
        fill_price=D("1"), entry_fee=D("0.015"), liquidation_price=D("0.812182741116751269"),
    )
    values.update(changes)
    return Trade(**values)


# --------------------------------------------------------------------------
# The top of the card
# --------------------------------------------------------------------------

def test_the_badges_say_what_kind_of_card_it_is():
    assert body()[0] == "<b>PAPER</b>"
    assert body(mode="live")[0] == "<b>LIVE</b>"
    assert body(record(source="manual"))[0] == "<b>PAPER · MANUAL</b>"
    assert body(record(age=timedelta(minutes=4)))[0] == "<b>PAPER · LATE</b>"
    assert body(record(signal(direction_inferred=True)))[0] == "<b>PAPER · DIRECTION INFERRED</b>"
    both = record(signal(pair_inferred=True), source="manual", age=timedelta(hours=1))
    assert body(both)[0] == "<b>PAPER · MANUAL · LATE · PAIR INFERRED</b>"


def test_a_post_of_exactly_sixty_seconds_is_not_late():
    assert "LATE" not in body(record(age=timedelta(seconds=60)))[0]
    assert "LATE" in body(record(age=timedelta(seconds=61)))[0]


def test_the_second_and_third_lines_name_the_trade_and_where_it_came_from():
    lines = body(record(signal(SHORT)), channel="WILSON SPACE")
    assert lines[1] == "<b>TESTUSDT SHORT</b>"
    assert lines[2] == "WILSON SPACE · posted 14 Nov 13:00"            # the owner's clock, not UTC
    assert body()[2] == "Signal channel · posted 14 Nov 13:00"         # until the listener names the channel
    assert body(record(source="manual"))[2] == "Manual trade · posted 14 Nov 13:00"
    late = body(record(age=timedelta(minutes=4, seconds=30)), timezone_name="UTC")
    assert late[2] == "Signal channel · posted 14 Nov 11:55 · 4 min old when found"


def test_the_post_is_quoted_safely_and_cut_when_it_is_long():
    tricky = record(text="  Buy <b>now</b> & hold\nTest/usdt long  ")
    assert "<blockquote>Buy &lt;b&gt;now&lt;/b&gt; &amp; hold" in body(tricky)
    assert body(channel="A<B")[2].startswith("A&lt;B · posted")

    long_post = record(text="x" * (POST_LIMIT + 50))
    [quote] = [line for line in body(long_post) if line.startswith("<blockquote>")]
    assert quote == "<blockquote>" + "x" * POST_LIMIT + " …</blockquote>"


def test_the_pair_and_direction_lines_say_when_a_value_was_inferred():
    assert body()[4:6] == ["Pair: TESTUSDT (signal)", "Direction: LONG (signal)"]
    inferred_long = body(record(signal(LONG, direction_inferred=True)))
    assert inferred_long[5] == "Direction: LONG (inferred: the TP is above the SL)"
    inferred_short = body(record(signal(SHORT, direction_inferred=True)))
    assert inferred_short[5] == "Direction: SHORT (inferred: the TP is below the SL)"
    assert body(record(signal(pair_inferred=True)))[4] == (
        "Pair: TESTUSDT (inferred: it is the only pair the post names)")


# --------------------------------------------------------------------------
# The plan on the card
# --------------------------------------------------------------------------

def test_each_value_is_shown_with_where_it_came_from():
    sig = signal(entry_kind=EntryKind.MARKET, take_profits=(D("1.1"),), stop_loss=D("0.95"), leverage=5)
    lines = body(record(sig), assessed(sig, reference="1"))
    assert lines[6:] == [
        "Entry: market, about 1 (signal)",
        "TP: 1.1 (signal)",
        "SL: 0.95 (signal)",
        "Leverage: 5x (signal)",
        "Amount: 5 USDT (default)",
        "",
        "Position: 25 USDT (25 TEST)",
        "Liquidation: about 0.8122",
        "Loss at SL: 1.28 USDT",
        "Gain at TP: 2.47 USDT",
        "Price now: 1 at 13:00:05",
        "Moved: 0% since the post",
    ]


def test_a_value_that_was_given_and_not_used_shows_what_it_was_and_why():
    sig = signal(take_profits=(D("5"),), stop_loss=D("0.5"), leverage=20)
    text = "\n".join(body(record(sig), assessed(sig)))
    assert ("TP: 1.08 (default)\n"
            "    was 5: reaching it would be a 2000% gain on the amount, and MAX_TP_PCT allows 300%") in text
    assert ("SL: 0.96 (default)\n"
            "    was 0.5: it is at or beyond the estimated liquidation price (0.8122)") in text
    assert "Leverage: 5x (capped)\n    was 20x: MAX_LEVERAGE is 5" in text


def test_edited_values_and_defaults_are_told_apart():
    edits = Edits(amount=D("12"), take_profit=D("1.2"))
    lines = body(result=assessed(edits=edits))
    assert "TP: 1.2 (edited)" in lines and "Amount: 12 USDT (edited)" in lines
    assert "SL: 0.96 (default)" in lines and "Leverage: 5x (default)" in lines
    assert "Entry: market, about 1 (default)" in lines


def test_a_post_with_several_take_profits_lists_them_under_the_one_in_use():
    sig = signal(take_profits=(D("1.1"), D("1.2"), D("1.3")), leverage=5)
    lines = body(record(sig), assessed(sig))
    assert lines[7:9] == ["TP: 1.1 (signal)", "    the post lists 1.1, 1.2, 1.3"]
    assert body(record(sig), assessed(sig, TP_PICK="last"))[7] == "TP: 1.3 (signal)"


def test_a_stated_entry_price_is_shown_as_a_limit_order():
    sig = signal(entry_kind=EntryKind.PRICE, entry_price=D("0.99"), leverage=5)
    lines = body(record(sig), assessed(sig, price="1"))
    assert "Entry: limit order at 0.99 (signal)" in lines
    assert "Moved: 1.01% in the trade's direction from the entry price" in lines


@pytest.mark.parametrize("direction, price, reference, expected", [
    (LONG, "1.015", "1", "Moved: 1.5% in the trade's direction since the post"),
    (LONG, "0.99", "1", "Moved: 1% against the trade since the post"),
    (SHORT, "0.98", "1", "Moved: 2% in the trade's direction since the post"),
    (SHORT, "1", "1", "Moved: 0% since the post"),
    (LONG, "1", None, "Moved since the post: not known (no price for the time of the post)"),
])
def test_the_card_says_how_far_the_price_has_moved_since_the_post(direction, price, reference, expected):
    sig = signal(direction)
    assert body(record(sig), assessed(sig, price=price, reference=reference))[-1] == expected


def test_what_stands_in_the_way_is_listed_by_how_serious_it_is():
    sig = signal(entry_kind=EntryKind.RANGE, entry_price=D("1"), entry_low=D("0.99"), entry_high=D("1.01"))
    result = assessed(sig, price="1.03", account=Account(D("1000"), paused=True))
    lines = body(record(sig), result)
    tail = lines[lines.index("⛔ <b>Cannot be placed</b>") - 1:]
    assert tail == [
        "",
        "⛔ <b>Cannot be placed</b>",
        "• Trading is paused. Send /resume to start again.",
        "",
        "⚠️ <b>Needs a second tap on Approve</b>",
        "• The price has already run 3% past the entry price; SLIPPAGE_LIMIT_PCT is 2%.",
        "",
        "ℹ️ <b>Notes</b>",
        "• Entry zone 0.99 to 1.01: a limit order at its midpoint.",
    ]


def test_a_reason_cannot_break_the_message():
    odd = Assessment(None, (Finding("x", Severity.REFUSE, "a < b & c"),))
    assert "• a &lt; b &amp; c" in body(result=odd)


# --------------------------------------------------------------------------
# A card with no plan
# --------------------------------------------------------------------------

def test_a_pair_that_is_not_listed_shows_the_values_as_the_post_stated_them():
    sig = signal(entry_kind=EntryKind.RANGE, entry_price=D("1"), entry_low=D("0.9"), entry_high=D("1.1"),
                 take_profits=(D("1.2"), D("1.3")), stop_loss=D("0.8"), leverage=10)
    unlisted = Assessment(None, (Finding(
        "not_tradable", Severity.REFUSE, "TESTUSDT is not tradable on Bitunix: it is not listed there."),))
    assert body(record(sig), unlisted)[6:] == [
        "Entry: 0.9 to 1.1",
        "TP: 1.2, 1.3",
        "SL: 0.8",
        "Leverage: 10x",
        "",
        "⛔ <b>Cannot be placed</b>",
        "• TESTUSDT is not tradable on Bitunix: it is not listed there.",
    ]


def test_a_card_drawn_without_bitunix_says_so():
    lines = body(record(signal(entry_kind=EntryKind.MARKET)), None, problem="Bitunix could not be reached <now>.")
    assert lines[6:] == [
        "Entry: market", "TP: not stated", "SL: not stated", "Leverage: not stated",
        "", "⚠️ Bitunix could not be reached &lt;now&gt;.",
    ]
    assert body(record(signal(entry_kind=EntryKind.PRICE, entry_price=D("0.5"))), None)[6] == "Entry: 0.5"


# --------------------------------------------------------------------------
# The last line and the buttons
# --------------------------------------------------------------------------

def test_the_last_line_says_where_the_card_stands():
    done = POSTED + timedelta(seconds=42)
    assert card_message(a_card(), LAGOS) == "the card\n\nWaiting for your answer until 13:30."
    executed = a_card(status=CardStatus.EXECUTED, closed_at=done)
    assert card_message(executed, LAGOS).endswith("✅ <b>Approved</b> at 13:00:42. The order was placed.")
    rejected = a_card(status=CardStatus.REJECTED, closed_at=done)
    assert card_message(rejected, "UTC").endswith("❌ <b>Rejected</b> at 12:00:42.")
    expired = a_card(status=CardStatus.EXPIRED, closed_at=POSTED + timedelta(minutes=30))
    assert card_message(expired, LAGOS).endswith(
        "⌛ <b>Expired</b> at 13:30:00. It was not answered in time and can no longer be approved.")


def test_a_waiting_card_has_the_buttons_of_the_brief():
    rows = card_buttons(a_card(), assessed())
    assert rows == [
        [Button("Amount", "edit:7:amount"), Button("Leverage", "edit:7:leverage")],
        [Button("Entry", "edit:7:entry"), Button("TP", "edit:7:tp"), Button("SL", "edit:7:sl")],
        [Button("✅ Approve", "approve:7"), Button("❌ Reject", "reject:7")],
    ]
    assert card_buttons(a_card(), None) == rows                  # Bitunix was unreachable: a tap tries again
    warned = card_buttons(a_card(), assessed(), warned=True)
    assert warned[-1][0] == Button("⚠️ Approve anyway", "approve:7")


def test_a_refused_card_keeps_its_buttons_unless_the_pair_cannot_be_traded():
    paused = assessed(account=Account(D("1000"), paused=True))
    assert len(card_buttons(a_card(), paused)) == 3              # /resume or an edit can still fix it

    closed_pair = replace(RULES, status="CLOSED")
    plan = build_plan(signal(), settings_with(), closed_pair, TIERS, D("1"))
    not_open = Assessment(plan, plan.findings, D("1"))
    assert card_buttons(a_card(), not_open) == [[Button("❌ Reject", "reject:7")]]


@pytest.mark.parametrize("status", [CardStatus.EXECUTED, CardStatus.REJECTED, CardStatus.EXPIRED])
def test_a_closed_card_has_no_buttons(status):
    assert card_buttons(a_card(status=status, closed_at=POSTED), assessed()) == []


# --------------------------------------------------------------------------
# Times
# --------------------------------------------------------------------------

@pytest.mark.parametrize("length, expected", [
    (timedelta(milliseconds=840), "0.8 s"),
    (timedelta(seconds=9.96), "10.0 s"),
    (timedelta(seconds=14.7), "14 s"),
    (timedelta(seconds=59.9), "59 s"),
    (timedelta(minutes=4, seconds=59), "4 min"),
    (timedelta(hours=3), "3 h"),
    (timedelta(hours=3, minutes=12), "3 h 12 min"),
    (timedelta(days=2, hours=5, minutes=30), "2 d 5 h"),
    (timedelta(days=3), "3 d"),
    (timedelta(seconds=-2), "0.0 s"),          # a clock that is a little off never shows a negative time
])
def test_a_length_of_time_in_words(length, expected):
    assert span(length) == expected


def test_the_timing_line_gives_the_time_each_stage_took():
    at = lambda seconds: POSTED + timedelta(seconds=seconds)   # noqa: E731
    stages = [("posted", at(0)), ("detected", at(0.8)), ("card sent", at(1.2)),
              ("approved", at(15.4)), ("order confirmed", at(15.7))]
    assert timing_line(stages) == ("Timing: posted → detected 0.8 s → card sent 0.4 s → approved 14 s → "
                                   "order confirmed 0.3 s (total 15 s)")
    # A stage that never happened is left out, and the next one is measured from the last known time.
    assert timing_line([("posted", at(0)), ("card sent", None), ("approved", at(30))]) == (
        "Timing: posted → approved 30 s (total 30 s)")
    assert timing_line([("posted", at(0))]) == "" and timing_line([]) == ""


# --------------------------------------------------------------------------
# Trade reports
# --------------------------------------------------------------------------

def test_the_report_of_a_new_position():
    assert opened_text(a_trade(), "TEST", LAGOS).splitlines() == [
        "✅ <b>Paper trade opened: TESTUSDT LONG 5x</b>",
        "Fill price: 1",
        "Quantity: 25 TEST (25 USDT position, 5 USDT margin)",
        "Fee: 0.015 USDT",
        "TP 1.08 and SL 0.96 are in place.",
        "Liquidation: about 0.812183",
    ]
    live = opened_text(a_trade(mode="live", direction=SHORT), "", LAGOS)
    assert live.startswith("✅ <b>Live trade opened: TESTUSDT SHORT 5x</b>\nFill price: 1\nQuantity: 25 (")


@pytest.mark.parametrize("reason, exit_price, pnl, headline, exit_line", [
    (ExitReason.TP, "1.08", "1.9688", "🟢 <b>Paper trade closed at the take profit: TESTUSDT LONG 5x</b>",
     "Entry 1 → exit 1.08"),
    (ExitReason.SL, "0.96", "-1.0294", "🔴 <b>Paper trade closed at the stop loss: TESTUSDT LONG 5x</b>",
     "Entry 1 → exit 0.96"),
    (ExitReason.LIQUIDATION, "0.812182741116751269", "-5.015",
     "🔴 <b>Paper trade closed by liquidation: TESTUSDT LONG 5x</b>", "Entry 1 → exit about 0.812183"),
    (ExitReason.TIMEOUT, "1.004", "0.07",
     "🟢 <b>Paper trade closed at the market price, after MAX_HOLD_HOURS: TESTUSDT LONG 5x</b>",
     "Entry 1 → exit 1.004"),
    (ExitReason.MANUAL, "1", "-0.03",
     "🔴 <b>Paper trade closed by you, at the market price: TESTUSDT LONG 5x</b>", "Entry 1 → exit 1"),
])
def test_the_report_of_a_closed_position(reason, exit_price, pnl, headline, exit_line):
    trade = a_trade(status=TradeStatus.CLOSED, closed_at=POSTED + timedelta(hours=26), exit_reason=reason,
                    exit_price=D(exit_price), exit_fee=D("0.0162"), pnl=D(pnl))
    lines = closed_text(trade).splitlines()
    assert lines[:2] == [headline, exit_line]
    assert lines[3:] == ["Fees: 0.0312 USDT", "Held for 1 d 2 h"]


def test_the_result_is_given_in_usdt_and_as_a_share_of_the_margin():
    trade = a_trade(status=TradeStatus.CLOSED, closed_at=POSTED + timedelta(minutes=1),
                    exit_reason=ExitReason.LIQUIDATION, exit_price=D("0.8122"), exit_fee=D("0"), pnl=D("-5.015"))
    assert closed_text(trade).splitlines()[2] == "Result: -5.02 USDT after fees (-100.3% of the 5 USDT margin)"


def test_the_report_of_a_limit_order_that_ended_without_filling():
    order = a_trade(status=TradeStatus.CANCELLED, entry_kind=EntryKind.PRICE, limit_price=D("0.98"),
                    opened_at=None, fill_price=None, entry_fee=None, liquidation_price=None,
                    expires_at=POSTED + timedelta(minutes=30))
    ran_out = cancelled_text(replace(order, closed_at=POSTED + timedelta(minutes=30, seconds=3)))
    assert ran_out.endswith("The price did not reach 0.98 within LIMIT_TTL_MIN. Nothing was traded.")
    by_owner = cancelled_text(replace(order, closed_at=POSTED + timedelta(minutes=5)))
    assert by_owner.endswith("You cancelled it before it filled. Nothing was traded.")


def test_positions_without_a_price_still_list_the_trade():
    text = positions_text([a_trade()], {}, POSTED + timedelta(minutes=10), LAGOS)
    assert text.splitlines() == [
        "<b>TESTUSDT LONG 5x</b> (paper) · open for 10 min",
        "Entry 1 · no price right now",
        "TP 1.08 · SL 0.96",
    ]
    short = a_trade(direction=SHORT, take_profit=D("0.92"), stop_loss=D("1.04"))
    with_price = positions_text([short], {"TESTUSDT": D("0.98")}, POSTED, LAGOS)
    # A short gains as the price falls.
    assert with_price.splitlines()[-1] == "Result so far: +0.48 USDT (before the exit fee)"
