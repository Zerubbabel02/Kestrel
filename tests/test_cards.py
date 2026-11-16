"""Caption, button and picture-content tests.

Everything in cards.py is a plain function: values in, text out. Most tests
here use the real JCT trade of the approved design (advisor/design/UI_SPEC.md):
JCT/USDT long at 0.002091, 5x, a 5 USDT margin. The plan is written out by
hand, so the numbers on the card are exactly the design's numbers.

A few tests use a made-up pair priced at exactly 1 USDT and the real risk
engine, like the risk tests, so the numbers can be checked in the head: at
5x, 5 USDT buys 25 coins.
"""

from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal as D

import pytest

from kestrel.cards import (
    CAPTION_LIMIT,
    COMMANDS,
    POST_LIMIT,
    Button,
    Desk,
    card_body,
    card_buttons,
    card_message,
    close_buttons,
    close_question,
    edit_done,
    edit_prompt,
    fit_caption,
    money,
    moment_text,
    night_picture,
    pair_name,
    percent,
    positions_text,
    post_link,
    result_caption,
    result_event,
    result_picture,
    share_buttons,
    share_question,
    signal_picture,
    span,
    start_buttons,
    start_caption,
    status_caption,
    status_picture,
    timing_line,
    trade_buttons,
    trade_caption,
    visible_length,
    why_text,
)
from kestrel.models import (
    LATE_AFTER,
    Book,
    Card,
    CardStatus,
    Change,
    Direction,
    Edits,
    EntryKind,
    ExitReason,
    Finding,
    PairRules,
    Severity,
    Signal,
    SignalRecord,
    Source,
    Tier,
    Trade,
    TradePlan,
    TradeStatus,
)
from kestrel.picture import CORAL_LABEL, SAFFRON, NightPicture, ResultPicture, SignalPicture, StatusPicture
from kestrel.risk import Account, Assessment, build_plan, check_guards, moved_pct

from conftest import settings_with, shown_length

LONG, SHORT = Direction.LONG, Direction.SHORT
LAGOS = "Africa/Lagos"
POSTED = datetime(2026, 11, 15, 12, 43, tzinfo=timezone.utc)   # 13:43 on the owner's clock
NOW = POSTED + timedelta(seconds=5)
OPENED = POSTED + timedelta(minutes=19)                         # 14:02
JCT_POST = "Jct/usdt\nLong position\nEntry cmp\nTp 0.6\nSl 0.00172\nLeverage 6x"

TP_REASON = "reaching it would be a 28000% gain on the amount, and MAX_TP_PCT allows 300%"
SL_REASON = "it is at or beyond the estimated liquidation price (0.001707)"


def jct_signal(**values) -> Signal:
    return Signal("JCTUSDT", LONG, entry_kind=EntryKind.MARKET, take_profits=(D("0.6"),),
                  stop_loss=D("0.00172"), leverage=6, **values)


def jct_record(sig=None, *, source="channel", age=timedelta(0), text=JCT_POST) -> SignalRecord:
    return SignalRecord(
        id=1, source=source, channel_id=None if source == "manual" else -1001234567890,
        message_id=None if source == "manual" else 12335, posted_at=POSTED - age, detected_at=POSTED,
        edited_at=None, is_late=age > LATE_AFTER, raw_text=text, signal=sig or jct_signal(),
    )


def jct_plan(**changes) -> TradePlan:
    """The design's JCT plan: the TP, the SL and the leverage were all changed by the limits."""
    values = dict(
        pair="JCTUSDT", direction=LONG, entry_kind=EntryKind.MARKET, entry_price=D("0.002091"), leverage=5,
        amount=D("5"), quantity=D("11956"), take_profit=D("0.002258"), stop_loss=D("0.002008"),
        liquidation_price=D("0.001707"), mmr=D("0.015"), margin=D("5"), notional=D("25"), fees=D("0.03"),
        loss_at_sl=D("1.02"), gain_at_tp=D("1.97"),
        sources={"entry": Source.SIGNAL, "tp": Source.DEFAULT, "sl": Source.DEFAULT,
                 "leverage": Source.CAPPED, "amount": Source.DEFAULT},
        changes=(Change("tp", D("0.6"), D("0.002258"), TP_REASON),
                 Change("sl", D("0.00172"), D("0.002008"), SL_REASON),
                 Change("leverage", 6, 5, "MAX_LEVERAGE is 5")),
    )
    values.update(changes)
    return TradePlan(**values)


def jct_result(plan=None, findings=(), price="0.002091", moved="1.95") -> Assessment:
    plan = plan or jct_plan()
    return Assessment(plan, plan.findings + tuple(findings), D(price), None if moved is None else D(moved))


JCT = object()   # body()'s default: the design's JCT assessment


def body(record=None, result=JCT, **options) -> str:
    options = {"mode": "paper", "timezone_name": LAGOS, "now": NOW, "channel": "WILSON SPACE", **options}
    return card_body(record or jct_record(), jct_result() if result is JCT else result, **options)


def a_card(text="the card", **changes) -> Card:
    values = dict(id=7, signal_id=1, status=CardStatus.WAITING, created_at=POSTED,
                  expires_at=POSTED + timedelta(minutes=30), text=text)
    values.update(changes)
    return Card(**values)


def jct_trade(**changes) -> Trade:
    """The design's JCT position, opened at 14:02: 11956 JCT at 0.002091 with 5x, 5 USDT of margin."""
    values = dict(
        id=3, signal_id=1, book=Book.OWNER, mode="paper", status=TradeStatus.OPEN,
        pair="JCTUSDT", direction=LONG, leverage=5, quantity=D("11956"),
        entry_kind=EntryKind.MARKET, limit_price=None,
        take_profit=D("0.002258"), stop_loss=D("0.002008"), mmr=D("0.015"), margin=D("5"),
        created_at=OPENED, checked_at=OPENED, opened_at=OPENED,
        fill_price=D("0.002091"), entry_fee=D("0.015"), liquidation_price=D("0.0017071"),
    )
    values.update(changes)
    return Trade(**values)


def closed_jct(**changes) -> Trade:
    """The JCT trade, closed at its take profit at 14:19: +1.97 USDT, +39.31% of the margin."""
    values = dict(status=TradeStatus.CLOSED, closed_at=OPENED + timedelta(minutes=17), exit_price=D("0.002258"),
                  exit_fee=D("0.0162"), exit_reason=ExitReason.TP, pnl=D("1.9655"))
    values.update(changes)
    return jct_trade(**values)


def caption(trade, **options) -> list[str]:
    options = {"timezone_name": LAGOS, "now": OPENED + timedelta(minutes=8), "channel": "WILSON SPACE",
               "base": "JCT", **options}
    return trade_caption(jct_record(), trade, **options).splitlines()


# --------------------------------------------------------------------------
# The signal card, as the design draws it
# --------------------------------------------------------------------------

def test_the_jct_card_is_the_design_line_for_line():
    text = card_message(a_card(body()), LAGOS)
    assert text.splitlines() == [
        "🟢 <b>JCT/USDT · LONG · 5x</b>",
        '<code>PAPER</code> · from <a href="https://t.me/c/1234567890/12335">WILSON SPACE</a> · 13:43',
        "<blockquote expandable>Jct/usdt",
        "Long position",
        "Entry cmp",
        "Tp 0.6",
        "Sl 0.00172",
        "Leverage 6x</blockquote>",
        "🎯 <b>Plan</b>",
        "<code>├ Entry  </code>market ≈ 0.002091",
        "<code>├ TP     </code>0.002258 <i>(post 0.6)</i> ✱",
        "<code>├ SL     </code>0.002008 <i>(post 0.00172)</i> ✱",
        "<code>├ Lev    </code>5x <i>(post 6x)</i> ✱",
        "<code>└ Size   </code>5 USDT · 25 USDT position",
        "⚖️ <b>Risk</b>",
        "<code>├ At SL  </code>−1.02 USDT (−20.4%)",
        "<code>├ At TP  </code>+1.97 USDT (+39.4%)",
        "<code>└ Liq    </code>≈ 0.001707",
        "<i>✱ changed by your limits · now 0.002091, up 1.95% since the post</i>",
        "⏳ Edit anything below, then Approve. Open until 14:13.",
    ]


def test_the_post_link_works_for_public_and_private_channels():
    assert post_link(jct_record(), "wilson_space") == "https://t.me/wilson_space/12335"
    assert post_link(jct_record()) == "https://t.me/c/1234567890/12335"
    assert post_link(jct_record(source="manual"), "wilson_space") is None
    assert 'from <a href="https://t.me/wilson_space/12335">WILSON SPACE</a>' in body(username="wilson_space")


def test_the_second_line_carries_the_badges():
    second = lambda record: body(record).splitlines()[1]   # noqa: E731
    assert second(jct_record(source="manual")) == "<code>PAPER</code> <code>MANUAL</code> · your trade · 13:43"
    assert body(mode="live").splitlines()[1].startswith("<code>LIVE</code> · from ")
    late = second(jct_record(age=timedelta(minutes=4, seconds=30)))
    assert late.startswith("<code>PAPER</code> <code>LATE</code> · from ")
    assert late.endswith(" · 13:38 · 4 min old when found")
    both = second(jct_record(jct_signal(direction_inferred=True, pair_inferred=True)))
    assert both.startswith("<code>PAPER</code> <code>DIRECTION INFERRED</code> <code>PAIR INFERRED</code> · ")
    yesterday = second(jct_record(age=timedelta(days=1)))
    assert yesterday.endswith(" · 14 Nov 13:43 · 1 d old when found")   # another day: the date too


def test_a_post_of_exactly_sixty_seconds_is_not_late():
    assert "LATE" not in body(jct_record(age=timedelta(seconds=60)))
    assert "LATE" in body(jct_record(age=timedelta(seconds=61)))


def test_the_post_is_quoted_safely_and_cut_at_about_300_characters():
    tricky = body(jct_record(text="  Buy <b>now</b> & hold\nJct/usdt long  "), channel="A<B")
    assert "<blockquote expandable>Buy &lt;b&gt;now&lt;/b&gt; &amp; hold\nJct/usdt long</blockquote>" in tricky
    assert ">A&lt;B</a>" in tricky
    long_post = body(jct_record(text="x" * 700))
    assert "<blockquote expandable>" + "x" * POST_LIMIT + " …</blockquote>" in long_post


def test_values_the_owner_edited_are_bold_and_marked():
    plan = jct_plan(take_profit=D("0.0023"), gain_at_tp=D("2.47"), amount=D("10"), notional=D("50"),
                    sources={**jct_plan().sources, "tp": Source.EDITED, "amount": Source.EDITED},
                    changes=jct_plan().changes[1:])
    text = body(result=jct_result(plan), edits=Edits(take_profit=D("0.0023"), amount=D("10")))
    assert "<code>├ TP     </code><b>0.0023</b> <i>(yours)</i> ✎" in text
    assert "<code>└ Size   </code><b>10 USDT</b> <i>(yours)</i> ✎ · 50 USDT position" in text
    assert "<i>✱ changed by your limits · ✎ your edit · now 0.002091, up 1.95% since the post</i>" in text


def test_a_value_the_owner_typed_and_the_limits_cut_says_it_was_yours():
    text = body(edits=Edits(leverage=6))
    assert "<code>├ Lev    </code>5x <i>(yours 6x)</i> ✱" in text


def test_defaults_for_values_the_post_did_not_give_are_marked():
    plan = jct_plan(changes=(), sources={"entry": Source.DEFAULT, "tp": Source.DEFAULT, "sl": Source.DEFAULT,
                                         "leverage": Source.DEFAULT, "amount": Source.DEFAULT})
    rows = [line for line in body(result=jct_result(plan)).splitlines() if line.startswith(("<code>├", "<code>└"))]
    assert rows[:5] == [
        "<code>├ Entry  </code>market ≈ 0.002091",          # market is the normal entry: no mark
        "<code>├ TP     </code>0.002258 <i>(default)</i>",
        "<code>├ SL     </code>0.002008 <i>(default)</i>",
        "<code>├ Lev    </code>5x <i>(default)</i>",
        "<code>└ Size   </code>5 USDT · 25 USDT position",
    ]
    assert "<i>now 0.002091, up 1.95% since the post</i>" in body(result=jct_result(plan))


# A made-up pair priced at 1, for the tests that use the real risk engine.
RULES = PairRules(symbol="TESTUSDT", base="TEST", min_qty=D("1"), qty_step=D("1"), price_step=D("0.0001"),
                  max_leverage=50, min_leverage=1, max_market_qty=D("1000000"), max_limit_qty=D("5000000"),
                  status="OPEN", api_supported=True)
TIERS = (Tier(start=D("0"), end=D("10000"), leverage=50, mmr=D("0.015")),)


def pair_record(sig) -> SignalRecord:
    return replace(jct_record(sig, text="Test/usdt long"), signal=sig)


def assessed(sig, price="1", reference=None, account=Account(D("1000")), **settings) -> Assessment:
    values = settings_with(**settings)
    reference = None if reference is None else D(reference)
    plan = build_plan(sig, values, RULES, TIERS, D(price), reference=reference)
    guards = check_guards(plan, values, account, D(price), reference=reference)
    if plan.entry_kind is EntryKind.PRICE:
        reference = plan.entry_price
    moved = moved_pct(plan.direction, reference, D(price)) if reference else None
    return Assessment(plan, plan.findings + tuple(guards), D(price), moved)


def test_a_post_with_several_take_profits_lists_them_beside_the_one_in_use():
    sig = Signal("TESTUSDT", LONG, take_profits=(D("1.1"), D("1.2"), D("1.3")), leverage=5)
    assert "<code>├ TP     </code>1.1 <i>(post lists 1.1, 1.2, 1.3)</i>" in body(pair_record(sig), assessed(sig))


def test_a_stated_entry_price_is_a_limit_order_and_the_card_says_how_far_the_price_is():
    sig = Signal("TESTUSDT", LONG, entry_kind=EntryKind.PRICE, entry_price=D("0.99"), leverage=5)
    text = body(pair_record(sig), assessed(sig, price="1"))
    assert "<code>├ Entry  </code>limit 0.99" in text
    assert "now 1, 1.01% above the entry</i>" in text


@pytest.mark.parametrize("direction, price, reference, expected", [
    (LONG, "1.015", "1", "now 1.015, up 1.5% since the post"),
    (LONG, "0.99", "1", "now 0.99, down 1% since the post"),
    (SHORT, "0.98", "1", "now 0.98, down 2% since the post"),
    (SHORT, "1", "1", "now 1, unchanged since the post"),
    (LONG, "1", None, "now 1, no price for the time of the post"),
])
def test_the_card_says_how_far_the_price_has_moved_since_the_post(direction, price, reference, expected):
    sig = Signal("TESTUSDT", direction)
    assert f"<i>{expected}</i>" in body(pair_record(sig), assessed(sig, price=price, reference=reference))


def test_what_stands_in_the_way_gets_one_line_each_by_how_serious_it_is():
    sig = Signal("TESTUSDT", LONG, entry_kind=EntryKind.RANGE, entry_price=D("1"), entry_low=D("0.99"),
                 entry_high=D("1.01"))
    lines = body(pair_record(sig), assessed(sig, price="1.03", account=Account(D("1000"), paused=True))).splitlines()
    assert lines[-3:] == [
        "⛔ <b>Cannot be placed</b>: Trading is paused. Send /resume to start again.",
        "⚠️ <b>Needs a second tap</b>: The price has already run 3% past the entry price; SLIPPAGE_LIMIT_PCT is 2%.",
        "ℹ️ Entry zone 0.99 to 1.01: a limit order at its midpoint.",
    ]


def test_a_long_reason_is_cut_to_one_line_and_cannot_break_the_message():
    odd = Assessment(None, (Finding("x", Severity.REFUSE, "a < b & c " + "very long " * 20),))
    [line] = [line for line in body(result=odd).splitlines() if line.startswith("⛔")]
    assert line.startswith("⛔ <b>Cannot be placed</b>: a &lt; b &amp; c very long")
    assert line.endswith("…") and len(line) < 160


def test_an_inferred_pair_or_direction_is_explained():
    text = body(jct_record(jct_signal(direction_inferred=True, pair_inferred=True)))
    assert "ℹ️ <b>Direction inferred</b>: the TP is above the SL." in text
    assert "ℹ️ <b>Pair inferred</b>: a line of the post starts with the coin name JCT." in text
    pair_only = body(jct_record(jct_signal(pair_inferred=True)))
    assert "ℹ️ <b>Pair inferred</b>: it is the only pair the post names." in pair_only
    short = body(jct_record(Signal("JCTUSDT", SHORT, direction_inferred=True)))
    assert "ℹ️ <b>Direction inferred</b>: the TP is below the SL." in short


def test_a_card_with_no_plan_shows_the_post_and_what_went_wrong():
    sig = Signal("JCTUSDT", LONG, entry_kind=EntryKind.RANGE, entry_price=D("1"), entry_low=D("0.9"),
                 entry_high=D("1.1"), take_profits=(D("1.2"), D("1.3")), stop_loss=D("0.8"), leverage=10)
    lines = body(jct_record(sig), None, problem="Bitunix could not be reached <now>.").splitlines()
    assert lines[0] == "🟢 <b>JCT/USDT · LONG · 10x</b>"
    assert lines[-6:] == [
        "🎯 <b>From the post</b>",
        "<code>├ Entry  </code>0.9 to 1.1",
        "<code>├ TP     </code>1.2, 1.3",
        "<code>├ SL     </code>0.8",
        "<code>└ Lev    </code>10x",
        "⚠️ Bitunix could not be reached &lt;now&gt;.",
    ]
    bare = body(jct_record(Signal("JCTUSDT", LONG)), None).splitlines()
    assert bare[0] == "🟢 <b>JCT/USDT · LONG</b>"                 # no leverage known, none shown
    assert "<code>├ Entry  </code>not stated" in bare


# --------------------------------------------------------------------------
# The last line, the caption limit and the buttons
# --------------------------------------------------------------------------

def test_the_last_line_says_where_the_card_stands():
    done = POSTED + timedelta(seconds=42)
    assert card_message(a_card(), LAGOS) == "the card\n⏳ Edit anything below, then Approve. Open until 14:13."
    assert card_message(a_card(), LAGOS, tradable=False) == "the card\n⏳ Only Reject is left. Open until 14:13."
    counting = a_card(auto_at=POSTED + timedelta(seconds=60))
    assert card_message(counting, LAGOS).endswith(
        "🌙 <b>Auto-executes at 13:44:00</b> unless you tap a button. A tap stops the countdown, "
        "and the card then waits for your answer until 14:13.")
    rejected = a_card(status=CardStatus.REJECTED, closed_at=done)
    assert card_message(rejected, "UTC").endswith("❌ <b>Rejected</b> at 12:43:42.")
    expired = a_card(status=CardStatus.EXPIRED, closed_at=POSTED + timedelta(minutes=30), auto_note="🌙 It waits <now>.")
    assert card_message(expired, LAGOS).splitlines()[-2:] == [
        "🌙 It waits &lt;now&gt;.",
        "⌛ <b>Expired</b> at 14:13:00. It was not answered in time and can no longer be approved."]


def test_every_caption_stays_under_1024_characters_even_with_a_600_character_post():
    long_post = "🔥 Jct/usdt long, entry cmp, tp 0.6 & sl 0.00172 " * 13          # about 650 characters
    assert len(long_post) >= 600
    findings = [Finding(f"r{n}", Severity.REFUSE, f"Refusal number {n} " + "with a long reason " * 6)
                for n in range(4)]
    findings += [Finding("c", Severity.CONFIRM, "A warning " * 12), Finding("n", Severity.NOTE, "A note " * 15)]
    record = jct_record(jct_signal(direction_inferred=True, pair_inferred=True), age=timedelta(minutes=9),
                        text=long_post)
    worst = a_card(body(record, jct_result(findings=findings)),
                   auto_note="🌙 Auto mode did not place this trade: " + "a reason that goes on " * 6)
    text = card_message(worst, LAGOS)
    assert shown_length(text) <= CAPTION_LIMIT and visible_length(text) <= CAPTION_LIMIT
    assert text.splitlines()[0] == "🟢 <b>JCT/USDT · LONG · 5x</b>"
    assert text.endswith("Open until 14:13.")                         # where the card stands is never cut
    assert "⛔ <b>Cannot be placed</b>: Refusal number 0" in text      # the refusals come first

    # An ordinary card with a 600-character post keeps a shortened quote.
    ordinary = card_message(a_card(body(jct_record(text=long_post))), LAGOS)
    assert shown_length(ordinary) <= CAPTION_LIMIT
    assert "<blockquote expandable>🔥 Jct/usdt long" in ordinary and " …</blockquote>" in ordinary


def test_fitting_a_caption_shortens_the_quote_first_then_drops_it():
    quote = "<blockquote expandable>" + "y" * 400 + "</blockquote>"
    text = "\n".join(["head", quote, "x" * 700, "last"])
    shorter = fit_caption(text)
    assert visible_length(shorter) <= CAPTION_LIMIT and shorter.endswith("last")
    assert "<blockquote expandable>yyy" in shorter and " …</blockquote>" in shorter
    no_room = fit_caption("\n".join(["head", quote, "x" * 1000, "last"]))
    assert "blockquote" not in no_room and no_room.endswith("last")
    assert fit_caption("short") == "short"


def test_a_waiting_card_has_the_buttons_of_the_design():
    rows = card_buttons(a_card(), jct_result())
    assert rows == [
        [Button("💵 Amount", "edit:7:amount"), Button("⚡ Leverage", "edit:7:leverage"),
         Button("📍 Entry", "edit:7:entry")],
        [Button("🎯 TP", "edit:7:tp"), Button("🛡️ SL", "edit:7:sl"), Button("❔ Why ✱", "why:7")],
        [Button("✅ Approve", "approve:7"), Button("❌ Reject", "reject:7")],
    ]
    unchanged = jct_result(jct_plan(changes=()))
    assert card_buttons(a_card(), unchanged)[1] == [Button("🎯 TP", "edit:7:tp"), Button("🛡️ SL", "edit:7:sl")]
    assert card_buttons(a_card(), jct_result(), warned=True)[-1][0] == Button("⚠️ Approve anyway", "approve:7")
    # Without a fresh assessment, the saved card says whether there is anything to explain.
    assert len(card_buttons(a_card("… ✱ changed by your limits"), None)[1]) == 3
    assert len(card_buttons(a_card("nothing changed"), None)[1]) == 2


def test_a_pair_that_cannot_be_traded_gets_only_reject_and_a_closed_card_nothing():
    unlisted = Assessment(None, (Finding("not_tradable", Severity.REFUSE, "not listed"),))
    assert card_buttons(a_card(), unlisted) == [[Button("❌ Reject", "reject:7")]]
    for status in (CardStatus.EXECUTED, CardStatus.REJECTED, CardStatus.EXPIRED):
        assert card_buttons(a_card(status=status, closed_at=POSTED), jct_result()) == []


def test_why_lists_each_change_and_its_reason():
    assert why_text(jct_result()).splitlines() == [
        f"TP 0.6 → 0.002258: {TP_REASON}",
        f"SL 0.00172 → 0.002008: {SL_REASON}",
        "Lev 6x → 5x: MAX_LEVERAGE is 5",
    ]


# --------------------------------------------------------------------------
# Editing a value
# --------------------------------------------------------------------------

def test_the_edit_prompt_is_the_design():
    text, keep = edit_prompt("tp", jct_record(), jct_result(), Edits())
    assert text.splitlines() == [
        "🎯 <b>New take profit</b> · JCT/USDT LONG",
        "<code>├ Now    </code>0.002258 (+39.93%) <i>(Kestrel default)</i>",   # % of the 5 USDT margin, at 5x
        "<code>├ Post   </code>0.6 (+142,972%)",                               # the post's own TP, and its %
        "<code>└ Price  </code>0.002091",
        "Send a price (0.0023) or a profit % of the margin (600%)",
    ]
    assert keep == "↩️ Keep 0.002258"


def test_the_edit_prompt_for_each_field():
    prompts = {field: edit_prompt(field, jct_record(), jct_result(), Edits()) for field in
               ("amount", "leverage", "entry", "sl")}
    assert prompts["amount"][0].splitlines()[-1] == "Send the new amount in USDT, for example 10"
    assert prompts["amount"][1] == "↩️ Keep 5 USDT"
    assert prompts["leverage"][0].splitlines()[1] == "<code>├ Now    </code>5x <i>(capped by your limits)</i>"
    assert prompts["entry"][0].splitlines()[-1] == "Send a price for a limit order, or <code>market</code>"
    assert prompts["entry"][1] == "↩️ Keep market"
    assert prompts["sl"][0].splitlines()[-1] == "Send the new price, for example 0.002"
    edited, _ = edit_prompt("tp", jct_record(), jct_result(), Edits(take_profit=D("0.0023")))
    assert edited.splitlines()[-1] == "Send <code>reset</code> to undo your edit."
    blind, keep = edit_prompt("tp", jct_record(), None, Edits())     # Bitunix could not be reached
    assert blind.splitlines() == ["🎯 <b>New take profit</b> · JCT/USDT LONG",
                                  "Send a price (0.0023) or a profit % of the margin (600%)"]
    assert keep == "↩️ Keep it as it is"


def test_the_answer_to_an_edit_is_the_design():
    plan = jct_plan(take_profit=D("0.0023"), gain_at_tp=D("2.47"),
                    sources={**jct_plan().sources, "tp": Source.EDITED})
    assert edit_done("tp", jct_result(plan)).splitlines() == [
        "✅ <b>TP set to 0.0023</b> (your edit)",
        "<code>└ At TP  </code>+2.47 USDT (+49.4%)",
        "The card above is updated ↑",
    ]
    assert edit_done("sl", jct_result(), reset=True).splitlines()[:2] == [
        "✅ <b>SL back to 0.002008</b> (Kestrel default)", "<code>└ At SL  </code>−1.02 USDT (−20.4%)"]
    assert edit_done("tp", None) == "✅ <b>TP changed.</b>\nThe card above is updated ↑"


# --------------------------------------------------------------------------
# The card once it is a trade
# --------------------------------------------------------------------------

def test_an_open_trade_shows_the_result_so_far_after_both_fees():
    lines = caption(jct_trade(), price=D("0.002150"),
                    stages=[("posted", POSTED), ("detected", POSTED), ("approved", OPENED)])
    assert lines[:8] == [
        "🟢 <b>JCT/USDT · LONG · 5x</b>",
        '<code>PAPER</code> · from <a href="https://t.me/c/1234567890/12335">WILSON SPACE</a> · 13:43',
        "📈 <b>Open</b> since 14:02 · 8 min",
        "<code>├ Entry   </code>0.002091",
        "<code>├ Now     </code>0.00215",
        "<code>├ So far  </code><b>≈ +0.67 USDT</b> (+13.50%)",
        "<code>├ TP      </code>0.002258",
        "<code>└ SL      </code>0.002008",
    ]
    assert lines[8] == "<i>After fees. Tap 🔄 to update.</i>"
    assert lines[9:] == [
        "<blockquote expandable>🧾 Fill details",
        "Fill 0.002091 · 11956 JCT",
        "25 USDT position · 5 USDT margin",
        "Fee 0.015 USDT · liquidation ≈ 0.0017071",
        "Timing: posted → detected 0.0 s → approved 19 min (total 19 min)</blockquote>",
    ]
    assert trade_buttons(jct_trade()) == [[Button("🔄 Refresh", "refresh:3"), Button("✋ Close now", "close:3")]]
    no_price = caption(jct_trade())
    assert "<i>No price right now. Tap 🔄 to try again.</i>" in no_price
    assert "Placed by night auto mode" in "\n".join(caption(jct_trade(), auto=True))


def test_a_limit_order_waiting_to_fill():
    order = jct_trade(status=TradeStatus.PENDING, entry_kind=EntryKind.PRICE, limit_price=D("0.00205"),
                      opened_at=None, fill_price=None, entry_fee=None, liquidation_price=None,
                      expires_at=OPENED + timedelta(minutes=30))
    lines = caption(order, price=D("0.002091"))
    assert lines[2:8] == [
        "🕓 <b>Waiting to fill</b> at 0.00205",
        "<code>├ Now     </code>0.002091",
        "<code>├ TP      </code>0.002258",
        "<code>├ SL      </code>0.002008",
        "<code>└ Cancel  </code>at 14:32 if not filled",
        "<i>The TP and SL start when it fills.</i>",
    ]
    assert lines[8:10] == ["<blockquote expandable>🧾 Order details", "Limit 0.00205 · 11956 JCT"]
    assert trade_buttons(order) == [[Button("✋ Cancel order", "close:3")]]


def test_a_closed_trade_is_the_design():
    lines = caption(closed_jct(), now=OPENED + timedelta(hours=1))
    assert lines[2:] == [
        "✅ <b>Closed at take profit</b>",
        "<code>├ Opened  </code>14:02 at 0.002091",
        "<code>├ Closed  </code>14:19 at 0.002258",
        "<code>├ Result  </code><b>+1.97 USDT</b> (+39.31%)",
        "<code>└ Held    </code>17 min",
        "<i>After both fees (0.0312 USDT).</i>",
    ]
    assert trade_buttons(closed_jct()) == []


@pytest.mark.parametrize("reason, heading", [
    (ExitReason.SL, "🛑 <b>Closed at stop loss</b>"),
    (ExitReason.MANUAL, "✋ <b>Closed by you</b>"),
    (ExitReason.TIMEOUT, "⏱ <b>Closed at the time limit</b>"),
    (ExitReason.LIQUIDATION, "💥 <b>Liquidated</b>"),
])
def test_each_way_a_trade_ends_has_its_heading(reason, heading):
    assert caption(closed_jct(exit_reason=reason, pnl=D("-1")))[2] == heading


def test_a_liquidation_price_is_shown_as_an_estimate_and_a_result_as_a_loss():
    gone = closed_jct(exit_reason=ExitReason.LIQUIDATION, exit_price=D("0.0017071066"), exit_fee=D("0"),
                      pnl=D("-5.015"))
    rows = caption(gone)
    assert "<code>├ Closed  </code>14:19 at ≈ 0.00170711" in rows
    assert "<code>├ Result  </code><b>−5.02 USDT</b> (−100.30%)" in rows


def test_a_cancelled_order_says_why():
    order = jct_trade(status=TradeStatus.CANCELLED, entry_kind=EntryKind.PRICE, limit_price=D("0.00205"),
                      opened_at=None, fill_price=None, entry_fee=None, liquidation_price=None,
                      expires_at=OPENED + timedelta(minutes=30))
    ran_out = caption(replace(order, closed_at=OPENED + timedelta(minutes=30, seconds=3)))
    assert ran_out[2:] == ["⚪ <b>Order cancelled</b>", "<code>├ Limit  </code>0.00205",
                           "<code>└ Ended  </code>14:32, the price did not reach it in time", "Nothing was traded."]
    by_owner = caption(replace(order, closed_at=OPENED + timedelta(minutes=5)))
    assert by_owner[4] == "<code>└ Ended  </code>14:07, cancelled by you"


def test_close_now_asks_the_design_question():
    assert close_question(jct_trade(), D("0.002150"), D("0.0006")).splitlines() == [
        "✋ <b>Close JCT/USDT LONG now?</b>",
        "<code>├ Price   </code>0.00215",
        "<code>├ Result  </code>≈ +0.67 USDT (+13.50%)",
        "<code>└ How     </code>at the market price, win or lose",
        "The TP and SL are cancelled with it.",
    ]
    assert close_buttons(jct_trade()) == [[Button("✅ Yes, close it", "closeyes:3"),
                                           Button("↩️ Keep it open", "closeno")]]
    blind = close_question(jct_trade(), None, D("0.0006")).splitlines()
    assert blind[1] == "<code>├ Price  </code>not known right now" and len(blind) == 4
    order = jct_trade(status=TradeStatus.PENDING, limit_price=D("0.00205"), fill_price=None)
    assert close_question(order, D("0.002091"), D("0.0006")).splitlines()[0] == "✋ <b>Cancel the JCT/USDT LONG order?</b>"
    assert close_buttons(order)[0][0] == Button("✅ Yes, cancel it", "closeyes:3")


# --------------------------------------------------------------------------
# Results and share cards
# --------------------------------------------------------------------------

def test_the_result_message_and_its_picture():
    trade = closed_jct()
    assert result_caption(trade) == "🟢 JCT/USDT LONG closed at take profit · <b>+1.97 USDT</b>"
    assert result_picture(trade, LAGOS, manual=False) == ResultPicture(
        label="TAKE PROFIT HIT", label_color=SAFFRON, pair="JCT/USDT", side="LONG 5x", long=True, big="+39.31%",
        good=True, amount="+1.97 USDT", note="on the 5 USDT margin",
        stats=(("ENTRY", "0.002091"), ("EXIT", "0.002258"), ("HELD", "17 min")), date="15 Nov 2026",
        pills=("PAPER",))
    only = result_picture(trade, LAGOS, manual=True, only_pct=True)
    assert (only.amount, only.note, only.pills) == (None, "Return on the margin", ("PAPER", "MANUAL"))
    loss = closed_jct(exit_reason=ExitReason.SL, exit_price=D("0.002008"), pnl=D("-1.0155"))
    assert result_caption(loss) == "🔴 JCT/USDT LONG closed at stop loss · <b>−1.02 USDT</b>"
    drawn = result_picture(loss, LAGOS, manual=False)
    assert (drawn.label, drawn.label_color, drawn.big, drawn.good) == ("STOP LOSS HIT", CORAL_LABEL, "−20.31%", False)
    by_hand = result_picture(closed_jct(exit_reason=ExitReason.MANUAL, pnl=D("0.5")), LAGOS, manual=False)
    assert (by_hand.label, by_hand.label_color) == ("CLOSED BY YOU", SAFFRON)


@pytest.mark.parametrize("pnl, event", [("4.99", "win"), ("5", "bigwin"), ("12", "bigwin"), ("0", "loss"),
                                        ("-1", "loss")])
def test_a_win_of_the_whole_margin_or_more_is_a_big_win(pnl, event):
    assert result_event(closed_jct(pnl=D(pnl))) == event


def test_the_share_question_is_the_design():
    assert share_question(closed_jct(), LAGOS).splitlines() == [
        "🖼️ <b>Share card</b> · JCT/USDT LONG",
        "<code>├ Result  </code>+39.31% · +1.97 USDT",
        "<code>└ Closed  </code>15 Nov, at take profit",
        "Show the USDT amount on the picture?",
    ]
    assert share_buttons(closed_jct()) == [[Button("💵 % and USDT", "pic:3:u"), Button("🙈 Only %", "pic:3:p")]]


def test_the_signal_picture_never_names_the_channel():
    drawn = signal_picture(jct_record(), jct_result(), mode="paper", timezone_name=LAGOS)
    assert drawn == SignalPicture("JCT/USDT", True, "Market entry", "15 Nov 2026 · 13:43", ("PAPER",))
    limit = signal_picture(jct_record(source="manual"), jct_result(jct_plan(entry_kind=EntryKind.PRICE)),
                           mode="paper", timezone_name=LAGOS)
    assert (limit.entry, limit.pills) == ("Limit entry", ("PAPER", "MANUAL"))
    assert signal_picture(jct_record(), None, mode="live", timezone_name=LAGOS).pills == ("LIVE",)


# --------------------------------------------------------------------------
# /status, /start and /auto on
# --------------------------------------------------------------------------

def a_desk(**changes) -> Desk:
    values = dict(mode="paper", paused=False, start_balance=D("100"), realised=D("1"), free=D("101"),
                  today=D("0"), closed=2, won=1, lost=1, open=0, max_open=3, open_pairs=(), waiting=0,
                  auto=True, auto_state="on, window 00:00 to 07:00 (Africa/Lagos), outside it now",
                  window="00:00 to 07:00", channel="WILSON SPACE, watching")
    values.update(changes)
    return Desk(**values)


def test_the_status_caption_and_picture_are_the_design():
    text = status_caption(a_desk())
    assert text.splitlines()[0] == "📊 Paper balance <b>101.00 USDT</b> · nothing open"
    assert "<code>├ Channel  </code>WILSON SPACE, watching" in text
    assert status_caption(a_desk(open=2, open_pairs=("ETHUSDT", "JCTUSDT"))).splitlines()[0].endswith("· 2 open")
    assert status_caption(a_desk(paused=True)).splitlines()[0].endswith("· ⏸️ <b>paused</b>")
    drawn = status_picture(a_desk(), LAGOS, datetime(2026, 11, 16, 7, 30, tzinfo=timezone.utc))
    assert drawn == StatusPicture(
        label="PAPER BALANCE", balance="101.00", change="+1.00 USDT · +1.00% all time", good=True,
        stats=(("TRADES", "2"), ("WON", "1"), ("LOST", "1"), ("OPEN", "0")), night="00:00 to 07:00",
        date="16 Nov 2026", pills=("PAPER",))
    down = status_picture(a_desk(realised=D("-2.5"), auto=False), LAGOS, NOW)
    assert (down.balance, down.change, down.good, down.night) == ("97.50", "−2.50 USDT · −2.50% all time", False, None)


def test_the_start_caption_has_the_desk_and_every_command():
    text = start_caption(a_desk())
    assert shown_length(text) <= CAPTION_LIMIT
    assert text.splitlines()[:8] == [
        "👋 <b>Welcome back to Kestrel</b>",
        "Signals in. You decide.",
        "<blockquote>📊 <b>Your desk</b>",
        "<code>├ Mode     </code>PAPER · no real orders",
        "<code>├ Balance  </code>101.00 USDT",
        "<code>├ Open     </code>0 of 3",
        "<code>├ Channel  </code>WILSON SPACE, watching",
        "<code>└ Night    </code>auto on, 00:00 to 07:00</blockquote>",
    ]
    assert text.splitlines()[8] == "<blockquote expandable>📖 <b>Commands</b>"
    assert len(COMMANDS) == 15 and text.endswith("/start: this screen</blockquote>")
    assert "<code>├ Mode     </code>PAPER · <b>paused</b>, nothing executes" in start_caption(a_desk(paused=True))
    assert start_buttons(False)[1][2] == Button("⏸️ Pause", "go:pause")
    assert start_buttons(True)[1][2] == Button("▶️ Resume", "go:resume")


def test_the_night_picture_shows_the_window_and_the_night_limits():
    settings = settings_with(AUTO_WINDOW_START=time(0, 0), AUTO_WINDOW_END=time(7, 0), NIGHT_AMOUNT_USDT=D("8"))
    assert night_picture(settings, "paper", NOW) == NightPicture(
        "00:00 to 07:00", "8 USDT a trade · at most 2 a night", "Africa/Lagos · 15 Nov 2026", ("PAPER",))


# --------------------------------------------------------------------------
# /positions and the small helpers
# --------------------------------------------------------------------------

def test_positions_without_a_price_still_list_the_trade():
    text = positions_text([jct_trade()], {}, OPENED + timedelta(minutes=10), LAGOS)
    assert text.split("\n\n") == [
        "📂 <b>Open trades</b> · 1",
        "🟢 <b>JCT/USDT · LONG · 5x</b> · open 10 min\n"
        "<code>├ Entry  </code>0.002091\n<code>├ Now    </code>no price right now\n"
        "<code>├ TP     </code>0.002258\n<code>└ SL     </code>0.002008",
        "<i>Results so far are after both fees.</i>",
    ]
    short = jct_trade(direction=SHORT, take_profit=D("0.0019"), stop_loss=D("0.0022"))
    with_price = positions_text([short], {"JCTUSDT": D("0.002")}, OPENED, LAGOS)
    assert "🔴 <b>JCT/USDT · SHORT · 5x</b>" in with_price
    assert "<code>├ So far  </code>≈ +1.06 USDT (+21.17%)" in with_price      # a short gains as the price falls


@pytest.mark.parametrize("value, signed_usdt, share", [
    ("1.9655", "+1.97 USDT", "+1.97%"), ("-1.0155", "−1.02 USDT", "−1.02%"), ("0", "0.00 USDT", "0.00%"),
    ("-0.001", "0.00 USDT", "0.00%"), ("39.3100", "+39.31 USDT", "+39.31%"),
])
def test_money_and_shares_use_a_real_minus_sign(value, signed_usdt, share):
    assert money(D(value)) == signed_usdt and percent(D(value)) == share


def test_pair_names_and_moments():
    assert pair_name("JCTUSDT") == "JCT/USDT" and pair_name("1000PEPEUSDT") == "1000PEPE/USDT"
    assert pair_name("USDT") == "USDT"
    assert moment_text(POSTED, LAGOS, NOW) == "13:43"
    assert moment_text(POSTED, LAGOS, NOW + timedelta(days=1)) == "15 Nov 13:43"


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
