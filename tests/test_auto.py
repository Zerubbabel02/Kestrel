"""Night auto mode tests (Milestone 5).

Channel posts go through the pipeline into the control bot, as in
test_pipeline.py, with the clock set to 01:30 on the owner's clock, inside
the placeholder window 00:00 to 07:00 (Africa/Lagos). ETH trades at 2000.

The countdown is driven by hand: the test moves the clock past the card's
time and calls `fire_due`, which is what the timer calls when it wakes up.
"""

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal as D

from kestrel import auto as auto_module
from kestrel.auto import Timers, hold_reasons, in_window, window_opened
from kestrel.bot import WHY_STOPPED
from kestrel.config import default_settings
from kestrel.models import Book, CardStatus, Direction, Signal, SignalRecord, TradeStatus
from kestrel.parser import parse_post
from kestrel.risk import WRONG_SIDE, check_settings
from kestrel.store import MIGRATIONS, Store

from test_bot import move
from test_pipeline import CHANNEL_ID, ETH_POST, channel, post, started

UTC = timezone.utc
NIGHT = datetime(2026, 11, 15, 0, 30, tzinfo=UTC)   # 01:30 in Lagos
DAY = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)     # 13:00 in Lagos
BTC_POST = "Btc/usdt\nLong position\nEntry cmp\nLeverage 5x"
COUNTDOWN = ("🌙 <b>Auto-executes at 01:31:00</b> unless you tap a button. A tap stops the countdown, "
             "and the card then waits for your answer until 02:00.")


def settings_at(start: str, end: str, **changes):
    settings = default_settings()
    settings["AUTO_WINDOW_START"] = time.fromisoformat(start)
    settings["AUTO_WINDOW_END"] = time.fromisoformat(end)
    settings.update(changes)
    return settings


def lagos(hour: int, minute: int = 0) -> datetime:
    """That time on 15 Nov in Lagos (UTC+1), as the UTC moment the server sees."""
    return datetime(2026, 11, 15, hour, minute, tzinfo=UTC) - timedelta(hours=1)


@asynccontextmanager
async def night(tmp_path, bitunix, at=NIGHT, **settings):
    """The whole bot at night, with auto mode on. NIGHT_AMOUNT_USDT is 8, so it shows apart from the 5 by day."""
    settings = {"AUTO_ENABLED": "true", "NIGHT_AMOUNT_USDT": "8", **settings}
    async with channel(tmp_path, bitunix, **settings) as env:
        env.clock.now = at
        await started(env)
        env.posts = 100
        yield env


async def signal_post(env, text=ETH_POST, *, age=timedelta(0)):
    """A new channel post, `age` old when it reaches the bot."""
    env.posts += 1
    return await env.pipeline.new_post(post(text, env.posts, posted_at=env.clock() - age))


async def card(env, card_id=1):
    return await env.store.get_card(card_id)


async def owner_trades(env):
    return [trade for trade in await env.store.all_trades() if trade.book is Book.OWNER]


async def run_out(env, seconds=60):
    """Let the countdown run out, and fire what is due, as the timer would."""
    env.clock.advance(seconds=seconds)
    return await env.control.fire_due()


# --------------------------------------------------------------------------
# The window
# --------------------------------------------------------------------------

def test_the_window_is_judged_on_the_owners_clock_not_the_servers():
    settings = settings_at("00:00", "07:00")
    assert not in_window(lagos(23, 59), settings)
    assert in_window(lagos(0, 0), settings)                  # the start belongs to the window
    assert in_window(lagos(6, 59), settings)
    assert not in_window(lagos(7, 0), settings)              # the end does not
    # 23:30 on the server's UTC clock is already 00:30 in Lagos.
    assert in_window(datetime(2026, 11, 14, 23, 30, tzinfo=UTC), settings)


def test_a_window_may_cross_midnight():
    settings = settings_at("22:00", "06:00")
    assert in_window(lagos(23), settings)
    assert in_window(lagos(5, 59), settings)
    assert not in_window(lagos(6), settings)
    assert not in_window(lagos(12), settings)
    # After midnight, "tonight" began at 22:00 the evening before.
    assert window_opened(lagos(3), settings) == lagos(22) - timedelta(days=1)
    assert window_opened(lagos(23), settings) == lagos(22)


def test_a_window_that_starts_when_it_ends_is_empty_and_the_settings_check_says_so():
    settings = settings_at("03:00", "03:00")
    assert not any(in_window(lagos(hour), settings) for hour in range(24))
    assert any("the night window is empty" in problem for problem in check_settings(settings))
    assert not any("night window" in problem for problem in check_settings(default_settings()))


def test_a_countdown_longer_than_the_card_lives_is_a_clash():
    settings = settings_at("00:00", "07:00", AUTO_TIMEOUT_SEC=1800, CARD_TTL_MIN=30)
    assert any("expires before it can auto-execute" in problem for problem in check_settings(settings))


# --------------------------------------------------------------------------
# The two owner's rules: what the parser and the risk engine mark
# --------------------------------------------------------------------------

def test_a_bare_sell_may_mean_close_but_a_short_or_a_sell_with_levels_does_not():
    sell = parse_post("Eth/usdt\nSell").signal
    assert (sell.direction, sell.direction_from_sell, sell.may_mean_close) == (Direction.SHORT, True, True)
    with_tp = parse_post("Eth/usdt\nSell\nTp 1900").signal
    assert (with_tp.direction_from_sell, with_tp.may_mean_close) == (True, False)
    with_sl = parse_post("Eth/usdt\nSell\nSl 2100").signal
    assert with_sl.may_mean_close is False
    short = parse_post("Eth/usdt\nShort").signal
    assert (short.direction_from_sell, short.may_mean_close) == (False, False)


def test_hold_reasons_list_everything_that_keeps_a_card_from_auto_executing():
    def record(signal, **values):
        base = dict(id=1, source="channel", channel_id=CHANNEL_ID, message_id=1, posted_at=NIGHT,
                    detected_at=NIGHT, edited_at=None, is_late=False, raw_text="", signal=signal)
        return SignalRecord(**{**base, **values})

    plain_long = Signal("ETHUSDT", Direction.LONG)
    assert hold_reasons(record(plain_long)) == []
    assert hold_reasons(record(plain_long, source="manual")) == ["it is a manual trade"]
    assert hold_reasons(record(plain_long, is_late=True)) == ["the post was found late"]
    assert hold_reasons(record(Signal("ETHUSDT", Direction.LONG, direction_inferred=True, pair_inferred=True))) == [
        "the direction was inferred from the TP and SL", "the pair was inferred"]
    [reason] = hold_reasons(record(Signal("ETHUSDT", Direction.SHORT, direction_from_sell=True)))
    assert reason.startswith('the direction comes from the word "sell" and the post has no TP and no SL')


# --------------------------------------------------------------------------
# A night card counts down and executes by itself
# --------------------------------------------------------------------------

async def test_a_night_card_counts_down_and_then_executes_with_the_night_amount(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        lines = env.phone.lines()
        assert lines[-1] == COUNTDOWN
        assert env.phone.row("Size").startswith("8 USDT · ")   # NIGHT_AMOUNT_USDT, not DEFAULT_AMOUNT_USDT
        assert env.pictures[0].art == "night"                  # the night watch picture
        assert 1 in env.control._timers                        # the timer that wakes the bot at 01:31

        assert await run_out(env, seconds=59) == 0             # not yet
        assert (await card(env)).status is CardStatus.WAITING
        assert await run_out(env, seconds=1) == 1

        [trade] = await owner_trades(env)
        assert (trade.pair, trade.quantity, trade.margin, trade.status) == ("ETHUSDT", D("0.02"), D("8"), TradeStatus.OPEN)
        done = await card(env)
        assert (done.status, done.auto_executed, done.trade_id, done.approved_at) == (
            CardStatus.EXECUTED, True, trade.id, None)
        assert env.phone.lines()[2] == "📈 <b>Open</b> since 01:31 · 0.0 s"   # the card became the trade
        assert env.phone.buttons() == [["🔄 Refresh", "✋ Close now"]]
        assert "Placed by night auto mode" in env.phone.text()
        assert "card sent 0.0 s → placed by night auto 1 min (total 1 min)" in env.phone.text()
        assert env.telegram.last == ("🌙 <b>Night auto mode placed this trade.</b> Nobody tapped the card within "
                                     "60 s. The card above shows it.")
        assert env.telegram.messages[env.telegram.sent[-1]]["reply_to"] == env.phone.card
        assert 1 not in env.control._timers
        assert await env.control.fire_due() == 0               # it fires once only


async def test_by_day_or_with_auto_mode_off_a_card_just_waits(tmp_path, bitunix):
    async with night(tmp_path, bitunix, at=DAY) as env:
        await signal_post(env)
        assert env.phone.lines()[-1] == "⏳ Edit anything below, then Approve. Open until 13:30."
        assert env.phone.row("Size").startswith("5 USDT · ")
        assert env.pictures[0].art.startswith("alert_")         # by day, the new-signal picture
        assert (await card(env)).auto_at is None
    (tmp_path / "off").mkdir()
    async with night(tmp_path / "off", bitunix, AUTO_ENABLED="false") as env:
        await signal_post(env)
        assert env.phone.lines()[-1] == "⏳ Edit anything below, then Approve. Open until 02:00."
        assert await run_out(env) == 0
        assert await owner_trades(env) == []


async def test_a_manual_trade_at_night_waits_for_approve(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await env.phone.send("/trade ETH long entry cmp tp 2100 sl 1900 lev 5")
        assert env.phone.lines()[-1] == "⏳ Edit anything below, then Approve. Open until 02:00."
        assert await run_out(env) == 0


# --------------------------------------------------------------------------
# Cards that wait for Approve, even at night
# --------------------------------------------------------------------------

async def held(env, text, **options):
    """Post this signal at night and return the card's last two lines."""
    await signal_post(env, text, **options)
    assert await run_out(env) == 0
    assert await owner_trades(env) == []
    current = (await env.store.waiting_cards())[-1]
    assert current.auto_at is None
    return env.phone.lines()[-2:]


async def test_a_late_card_waits_for_approve(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        note, last = await held(env, ETH_POST, age=timedelta(minutes=5))
        assert note == "🌙 Night window, but this card waits for Approve: the post was found late."
        assert last == "⏳ Edit anything below, then Approve. Open until 02:00."
        assert env.phone.row("Size").startswith("5 USDT · ")     # a waiting card plans like a daytime card
        assert env.pictures[-1].art == "night"                   # it still came in at night


async def test_an_inferred_card_waits_for_approve(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        note, _ = await held(env, "Eth/usdt\nMorning food\nEntry Cmp\nTp 2100\nSl 1900\nLeverage 5")
        assert note == ("🌙 Night window, but this card waits for Approve: "
                        "the direction was inferred from the TP and SL.")


async def test_a_bare_sell_waits_for_approve(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        note, _ = await held(env, "Eth/usdt\nSell now")
        assert note == ('🌙 Night window, but this card waits for Approve: the direction comes from the word '
                        '"sell" and the post has no TP and no SL, so it may mean "close the trade".')


async def test_a_sell_with_a_take_profit_and_a_plain_short_still_count_down(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env, "Eth/usdt\nSell\nTp 1900")
        assert env.phone.lines()[-1] == COUNTDOWN
    (tmp_path / "short").mkdir()
    async with night(tmp_path / "short", bitunix) as env:
        await signal_post(env, "Eth/usdt\nShort")
        assert env.phone.lines()[-1] == COUNTDOWN


async def test_a_signal_sl_on_the_wrong_side_of_the_entry_waits_for_approve(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        note, _ = await held(env, "Eth/usdt\nLong position\nEntry cmp\nTp 2100\nSl 2050\nLeverage 5x")
        assert note == ("🌙 Night window, but this card waits for Approve: the signal's SL (2050) was on the "
                        "wrong side of the entry, so the post may be wrong or a number misread.")
        assert env.phone.row("SL").endswith(" <i>(post 2050)</i> ✱")
        assert env.phone.row("Size").startswith("5 USDT · ")


async def test_a_signal_sl_beyond_liquidation_is_replaced_but_still_counts_down(tmp_path, bitunix):
    # The owner's choice: only the wrong-side case waits. At 5x, liquidation is near 1604.
    async with night(tmp_path, bitunix) as env:
        await signal_post(env, "Eth/usdt\nLong position\nEntry cmp\nTp 2100\nSl 1500\nLeverage 5x")
        lines = env.phone.lines()
        assert env.phone.row("SL").endswith(" <i>(post 1500)</i> ✱")
        assert lines[-1] == COUNTDOWN
        assert await run_out(env) == 1


async def test_the_wrong_side_change_carries_its_code(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env, "Eth/usdt\nLong position\nEntry cmp\nTp 1990\nSl 2050\nLeverage 5x")
        look = await env.control._look(await card(env))
        assert {change.field: change.code for change in look.result.plan.changes} == {
            "sl": WRONG_SIDE, "tp": WRONG_SIDE}


async def test_a_pair_bitunix_does_not_list_never_counts_down(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env, "Zzz/usdt\nLong position\nEntry cmp")
        assert (await card(env)).auto_at is None
        assert env.phone.buttons() == [["❌ Reject"]]


# --------------------------------------------------------------------------
# What stops a countdown
# --------------------------------------------------------------------------

async def test_tapping_edit_stops_the_countdown_and_the_card_keeps_the_night_amount(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        await env.phone.tap("TP")
        lines = env.phone.lines()                                # redrawn at once, before the new value comes
        assert lines[-2] == "🌙 You tapped this card, so it will not auto-execute. It waits for your answer."
        assert lines[-1] == "⏳ Edit anything below, then Approve. Open until 02:00."
        assert 1 not in env.control._timers
        await env.phone.send("2150")
        assert env.phone.row("Size").startswith("8 USDT · ")     # the owner's accepted default
        assert await run_out(env) == 0
        assert await owner_trades(env) == []
        await env.phone.tap("Approve")
        [trade] = await owner_trades(env)
        assert (trade.margin, trade.take_profit) == (D("8"), D("2150"))
        assert (await card(env)).auto_executed is False


async def test_why_stops_the_countdown_and_the_pop_up_says_so(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env, "Eth/usdt\nLong position\nEntry cmp\nTp 2100\nSl 1500\nLeverage 5x")
        assert env.phone.lines()[-1] == COUNTDOWN
        await env.phone.tap("Why")
        assert env.telegram.alerts[-1].startswith("SL 1500 → ")
        assert env.telegram.alerts[-1].endswith(f"\n\n{WHY_STOPPED}")
        assert WHY_STOPPED == "🌙 The timer stopped. This card now waits for your Approve."
        assert env.phone.lines()[-2] == "🌙 You tapped this card, so it will not auto-execute. It waits for your answer."
        assert (await card(env)).auto_at is None and 1 not in env.control._timers
        assert await run_out(env) == 0                          # it never fires now
        assert await owner_trades(env) == []
        assert env.phone.row("Size").startswith("8 USDT · ")    # it keeps the night amount, like after any tap
        await env.phone.tap("Approve")
        [trade] = await owner_trades(env)
        assert trade.margin == D("8") and (await card(env)).auto_executed is False


async def test_a_long_why_at_night_says_in_the_pop_up_that_the_timer_stopped(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env, "Eth/usdt\nLong position\nEntry cmp\nTp 9000000\nSl 1000\nLeverage 20x")
        assert env.phone.lines()[-1] == COUNTDOWN
        await env.phone.tap("Why")
        assert env.telegram.alerts[-1] == f"{WHY_STOPPED} The reasons are in the reply under the card."
        assert env.telegram.last.startswith("❔ <b>Why ✱</b>\nLev 20x → 5x: MAX_LEVERAGE is 5")
        assert env.telegram.last.endswith(WHY_STOPPED)
        assert await run_out(env) == 0


async def test_approve_during_the_countdown_places_the_trade_as_an_approval(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        await env.phone.tap("Approve")
        done = await card(env)
        assert (done.status, done.auto_executed) == (CardStatus.EXECUTED, False)
        assert env.phone.lines()[2].startswith("📈 <b>Open</b> since 01:30")
        assert "Placed by night auto mode" not in env.phone.text()
        assert await run_out(env) == 0
        assert len(await owner_trades(env)) == 1


async def test_reject_during_the_countdown_closes_the_card(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        await env.phone.tap("Reject")
        assert (await card(env)).status is CardStatus.REJECTED
        assert await run_out(env) == 0
        assert await owner_trades(env) == []


async def test_auto_off_stops_every_countdown(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        countdown = env.phone.card
        await env.phone.send("/auto off")
        assert env.telegram.last == "Auto mode is switched off. Every card waits for Approve. 1 card(s) stopped counting down."
        assert env.phone.lines(countdown)[-2] == ("🌙 Auto mode was switched off, so this card will not "
                                                  "auto-execute. It waits for your answer.")
        assert await run_out(env) == 0
        assert await owner_trades(env) == []


async def test_set_auto_enabled_false_stops_every_countdown_too(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        await env.phone.send("/set AUTO_ENABLED false")
        assert "1 card(s) stopped counting down." in env.telegram.last
        assert (await card(env)).auto_at is None


async def test_pause_does_not_stop_the_countdown_but_the_guard_refuses_the_trade(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        await env.phone.send("/pause")
        assert await run_out(env) == 0
        assert env.phone.lines()[-2] == ("🌙 Auto mode did not place this trade: Trading is paused. Send /resume "
                                         "to start again. The card waits for your answer.")
        assert (await card(env)).status is CardStatus.WAITING


async def test_a_channel_edit_stops_the_countdown(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        countdown = env.phone.card
        edited = ETH_POST.replace("Tp 2100", "Tp 2150")
        await env.pipeline.edited_post(post(edited, env.posts, posted_at=NIGHT, edited_at=NIGHT))
        assert env.phone.lines(countdown)[-2] == ("🌙 The channel edited this post, so the card will not "
                                                  "auto-execute. It waits for your answer.")
        assert env.phone.row("TP", countdown) == "2150"
        assert await run_out(env) == 0


async def test_an_edit_that_withdraws_the_signal_stops_the_countdown(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        countdown = env.phone.card
        await env.pipeline.edited_post(post("Deleted, sorry", env.posts, posted_at=NIGHT, edited_at=NIGHT))
        assert (await card(env)).auto_at is None
        assert "The channel edited this post" in env.phone.lines(countdown)[-2]
        assert await run_out(env) == 0


async def test_a_restart_never_resumes_a_countdown(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        countdown = env.phone.card
        env.clock.advance(seconds=20)
        await env.control.start()
        try:
            assert env.phone.lines(countdown)[-2] == (
                "🌙 The bot restarted while this card was counting down, so it will not auto-execute. "
                "It waits for your answer.")
            hello = env.telegram.last.splitlines()
            assert ("🌙 1 night card(s) were counting down when the bot stopped. They will not auto-execute; "
                    "they wait for Approve.") in hello
            assert "<code>└ Night    </code>auto on, 00:00 to 07:00 (Africa/Lagos)" in hello
            assert await run_out(env) == 0
        finally:
            await env.control.stop()


# --------------------------------------------------------------------------
# Guards at the moment the countdown runs out
# --------------------------------------------------------------------------

async def test_a_price_that_has_run_makes_auto_mode_skip_and_the_card_waits(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        move(env, 2050, seconds=60)                          # 2.5% in the long's favour; the limit is 2%
        assert await env.control.fire_due() == 0
        note = env.phone.lines()[-2]
        assert note.startswith("🌙 Auto mode did not place this trade: The price has already run 2.5% past the post")
        assert (await card(env)).status is CardStatus.WAITING
        assert await owner_trades(env) == []
        # The owner can still take it, with the usual second tap.
        await env.phone.tap("Approve")
        await env.phone.tap("Approve anyway")
        assert len(await owner_trades(env)) == 1


async def test_max_auto_trades_per_night_is_counted_since_the_window_opened(tmp_path, bitunix):
    async with night(tmp_path, bitunix, MAX_AUTO_TRADES_PER_NIGHT="1") as env:
        await signal_post(env)
        assert await run_out(env) == 1
        await env.phone.send("/close eth")
        await signal_post(env)
        assert await run_out(env) == 0
        assert env.phone.lines()[-2] == ("🌙 Auto mode did not place this trade: Auto mode has placed 1 trades "
                                         "tonight; MAX_AUTO_TRADES_PER_NIGHT is 1. The card waits for your answer.")
        await env.phone.send("/status")
        assert ("<code>├ Auto     </code>on, window 00:00 to 07:00 (Africa/Lagos), inside it now. Auto trades "
                "tonight: 1 of 1. Cards counting down: 0") in env.telegram.last.splitlines()


async def test_reaching_the_daily_loss_limit_switches_auto_mode_off(tmp_path, bitunix):
    async with night(tmp_path, bitunix, DAILY_LOSS_LIMIT_USDT="2") as env:
        await signal_post(env)
        assert await run_out(env) == 1
        await signal_post(env, BTC_POST)                     # a second card is counting down
        waiting = env.phone.card
        move(env, 1890, seconds=10)                          # the ETH trade hits its stop loss
        await env.broker.check()
        assert env.store.settings["AUTO_ENABLED"] is False
        assert env.telegram.last.splitlines()[:2] == [
            "🌙 <b>Auto mode switched itself off.</b> Today's loss is 2.05 USDT, and DAILY_LOSS_LIMIT_USDT is 2 USDT.",
            "Every card now waits for Approve. Send /auto on to turn auto mode back on.",
        ]
        assert env.phone.lines(waiting)[-2].startswith("🌙 Auto mode switched itself off (DAILY_LOSS_LIMIT_USDT)")
        assert await run_out(env) == 0
        # /auto on is allowed, and says plainly that today's loss still refuses auto trades.
        await env.phone.send("/auto on")
        assert "⚠️ Today's loss (2.05 USDT) has already reached the limit" in env.telegram.last


async def test_a_countdown_that_meets_the_daily_loss_limit_switches_auto_mode_off(tmp_path, bitunix):
    async with night(tmp_path, bitunix, DAILY_LOSS_LIMIT_USDT="2", AUTO_ENABLED="false") as env:
        await env.phone.send("/trade ETH long entry cmp tp 2100 sl 1900 lev 5 amt 8")
        await env.phone.tap("Approve")
        move(env, 1890, seconds=10)
        await env.broker.check()                             # a 2.05 USDT loss while auto mode was off
        await env.phone.send("/auto on")
        move(env, 2000, seconds=10)
        await signal_post(env)
        assert await run_out(env) == 0
        assert "Today's loss is 2.0468 USDT; DAILY_LOSS_LIMIT_USDT is 2." in env.phone.lines()[-2]
        assert env.store.settings["AUTO_ENABLED"] is False
        assert "Auto mode switched itself off" in env.telegram.last


# --------------------------------------------------------------------------
# What the owner can read
# --------------------------------------------------------------------------

async def test_auto_on_lists_the_settings_it_will_use(tmp_path, bitunix):
    async with night(tmp_path, bitunix, AUTO_ENABLED="false") as env:
        await env.phone.send("/auto on")
        assert env.telegram.last.splitlines() == [
            "🌙 <b>Auto mode is switched on.</b>",
            "<code>├ Window     </code>00:00 to 07:00 (Africa/Lagos), inside it now",
            "<code>├ Wait       </code>60 s without a tap, then it places the trade",
            "<code>├ Amount     </code>8 USDT (NIGHT_AMOUNT_USDT)",
            "<code>├ Per night  </code>at most 2 trades (MAX_AUTO_TRADES_PER_NIGHT)",
            "<code>└ Stops      </code>when today's loss reaches 10 USDT (DAILY_LOSS_LIMIT_USDT)",
            "Only a channel card that arrives in the window counts down, and only if every guard passes. "
            "Any tap stops the countdown.",
            "Never auto-executed: manual cards, LATE cards, an inferred pair or direction, a signal whose own SL "
            'was on the wrong side of the entry, and a "sell" with no TP and no SL.',
            "/settings shows every setting. /auto off switches it off.",
        ]
        assert env.telegram.messages[env.telegram.sent[-1]]["photo"] is not None   # with the night picture
        assert env.pictures[-1].art == "night"


async def test_the_export_marks_the_trades_auto_mode_placed(tmp_path, bitunix):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)
        await run_out(env)
        await env.phone.send("/export")
        (_, signals), (_, trades) = env.telegram.documents
        header, row = trades.splitlines()[:2]
        assert header.startswith("trade_id,signal_id,book,auto,")
        owner = next(line for line in trades.splitlines() if ",owner," in line)
        assert ",owner,yes," in owner
        assert ",baseline,no," in trades


# --------------------------------------------------------------------------
# The timers and the database
# --------------------------------------------------------------------------

async def test_the_timer_of_a_card_wakes_the_bot_when_the_countdown_ends(tmp_path, bitunix):
    class Recorded(Timers):
        """Keeps what the bot asked for, instead of sleeping for real."""
        def start(self, card_id, seconds, fire):
            self.asked, self.fire = (card_id, seconds), fire

    async with night(tmp_path, bitunix) as env:
        env.control._timers = Recorded()
        await signal_post(env)
        assert env.control._timers.asked == (1, 60.0)
        await env.control._timers.fire()            # woken too early: nothing happens
        assert await owner_trades(env) == []
        env.clock.advance(seconds=60)
        await env.control._timers.fire()
        assert len(await owner_trades(env)) == 1


async def test_a_failure_while_auto_executing_is_told_to_the_owner(tmp_path, bitunix, monkeypatch):
    async with night(tmp_path, bitunix) as env:
        await signal_post(env)

        async def broken():
            raise RuntimeError("a bug")
        monkeypatch.setattr(env.control, "fire_due", broken)
        await env.control._timer_ran_out()
        assert env.telegram.last.startswith("⚠️ Auto-executing a night card failed.")


async def test_a_timer_fires_once_and_a_cancelled_one_never_does(monkeypatch):
    monkeypatch.setattr(auto_module, "WAKE_LATE_SEC", 0)
    fired = []
    timers = Timers()

    async def fire():
        fired.append("fired")
        timers.cancel(1)   # what closing the card does from inside the firing: must not break it
        fired.append("finished")

    timers.start(1, 0.01, fire)
    timers.start(2, 0.01, fire)
    timers.cancel(2)
    assert 1 in timers and 2 not in timers
    await asyncio.sleep(0.05)
    assert fired == ["fired", "finished"]
    assert 1 not in timers
    timers.start(3, 60, fire)
    await timers.cancel_all()
    assert 3 not in timers


async def test_a_version_5_database_keeps_its_cards_and_signals(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)   # the database as Milestone 4 left it
    old.executescript("".join(MIGRATIONS[:5]) + "PRAGMA user_version = 5;")
    old.execute(
        "INSERT INTO signals (source, posted_at, detected_at, raw_text, pair, direction) "
        "VALUES ('channel', '2026-11-14T09:30:00+00:00', '2026-11-14T09:30:01+00:00', 'x', 'ETHUSDT', 'SHORT')"
    )
    old.execute(
        "INSERT INTO cards (signal_id, status, created_at, expires_at) "
        "VALUES (1, 'waiting', '2026-11-14T09:30:01+00:00', '2026-11-14T10:00:01+00:00')"
    )
    old.commit()
    old.close()

    async with await Store.open(path) as store:
        assert await store.schema_version() == len(MIGRATIONS)
        assert (await store.get_signal(1)).signal == Signal("ETHUSDT", Direction.SHORT)
        [kept] = await store.waiting_cards()
        assert (kept.night, kept.auto_at, kept.auto_note, kept.auto_executed, kept.photo) == (
            False, None, "", False, False)
        assert await store.count_auto_executed(NIGHT - timedelta(days=1)) == 0
