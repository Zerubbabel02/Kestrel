"""Paper broker tests.

Bitunix is played by FakeBitunix and the clock is moved by hand, so each
test decides exactly what the market does and when.

Most tests trade ETH at 2000 with the placeholder settings: 5 USDT at 5x
buys 0.012 ETH (a 24 USDT position, 4.8 USDT of margin), the entry fee is
0.0144 USDT, and liquidation is estimated near 1604.8.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from kestrel.brokers.base import BrokerError
from kestrel.brokers.paper import PaperBroker
from kestrel.market import Market
from kestrel.models import (
    Book,
    Direction,
    EntryKind,
    ExitReason,
    Signal,
    TradeStatus,
)
from kestrel.parser import parse_post
from kestrel.risk import assess, load_account
from kestrel.store import Store

from conftest import SAMPLES, Clock

LONG, SHORT = Direction.LONG, Direction.SHORT
START = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)

ETH_LONG = Signal("ETHUSDT", LONG, take_profits=(D("2100"),), stop_loss=D("1900"), leverage=5)
ETH_SHORT = Signal("ETHUSDT", SHORT, take_profits=(D("1900"),), stop_loss=D("2100"), leverage=5)


@asynccontextmanager
async def paper(tmp_path, bitunix, eth="2000", **settings):
    """A store, a market and a paper broker wired together, with ETH at a round price."""
    bitunix.prices["ETHUSDT"] = eth
    async with await Store.open(tmp_path / "paper.db") as store:
        for key, value in settings.items():
            await store.set_setting(key, str(value))
        async with Market(bitunix.client()) as market:
            clock = Clock(START)
            broker = PaperBroker(store, market, clock)
            yield SimpleNamespace(store=store, market=market, broker=broker, clock=clock, bitunix=bitunix)


async def plan_for(env, signal, **options):
    """Build the plan the way the bot will: fetch, plan, run the guards."""
    account = await load_account(env.broker, env.store, now=env.clock())
    result = await assess(signal, settings=env.store.settings, market=env.market, account=account, **options)
    assert result.blocking() == [], result.blocking()
    return result.plan


async def open_trade(env, signal=ETH_LONG, **options):
    return await env.broker.open(await plan_for(env, signal), **options)


def move(env, price, pair="ETHUSDT", **time_passed):
    env.bitunix.prices[pair] = str(price)
    env.clock.advance(**(time_passed or {"seconds": 3}))


# --------------------------------------------------------------------------
# Opening
# --------------------------------------------------------------------------

async def test_a_market_order_fills_at_the_live_price(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        trade = await open_trade(env, signal_id=None)
        assert trade.id == 1
        assert trade.status is TradeStatus.OPEN and trade.mode == "paper" and trade.book is Book.OWNER
        assert trade.fill_price == D("2000") and trade.opened_at == START
        assert trade.quantity == D("0.012")
        assert trade.margin == D("4.8")
        assert trade.entry_fee == D("0.0144")                 # 24 USDT x 0.06%
        assert (trade.take_profit, trade.stop_loss) == (D("2100"), D("1900"))
        assert trade.liquidation_price.quantize(D("0.1")) == D("1604.8")
        assert trade.plan["pair"] == "ETHUSDT" and trade.plan["sources"]["sl"] == "signal"
        assert await env.store.get_trade(1) == trade          # saved exactly as returned


async def test_opening_ties_up_the_margin_and_the_fee(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        assert await env.broker.balance() == D("100")
        await open_trade(env)
        assert await env.broker.balance() == D("95.1856")     # 100 - 4.8 - 0.0144
        assert [trade.pair for trade in await env.broker.positions()] == ["ETHUSDT"]


async def test_opening_is_written_to_the_event_log(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        signal_id = await env.store.add_signal(ETH_LONG, source="manual", raw_text="x", posted_at=START)
        await open_trade(env, signal_id=signal_id)
        event = (await env.store.recent_events(1))[0]
        assert event["kind"] == "trade_opened" and event["signal_id"] == signal_id
        assert "ETHUSDT LONG 0.012 at 2000" in event["message"]


async def test_an_order_is_refused_if_the_price_ran_past_the_stop_meanwhile(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        plan = await plan_for(env, ETH_LONG)
        move(env, 1890)                                       # below the stop loss before the order goes in
        with pytest.raises(BrokerError, match="no longer between"):
            await env.broker.open(plan)
        assert await env.broker.positions() == []


async def test_a_trade_can_be_opened_as_of_an_earlier_moment(tmp_path, bitunix):
    async with paper(tmp_path, bitunix, eth="1950") as env:
        posted = START - timedelta(hours=2)
        plan = await plan_for(env, ETH_LONG, price=D("2000"))
        trade = await env.broker.open(plan, book=Book.BASELINE, at=posted, price=D("2000"))
        assert (trade.status, trade.fill_price, trade.opened_at) == (TradeStatus.OPEN, D("2000"), posted)
        assert trade.created_at == trade.checked_at == posted
        assert bitunix.count("/api/v1/futures/market/tickers") == 0   # the live price (1950) was never used


async def test_a_trade_opened_as_of_earlier_has_the_time_since_replayed(tmp_path, bitunix):
    async with paper(tmp_path, bitunix, eth="1950") as env:
        posted = START - timedelta(hours=2)
        trade = await env.broker.open(await plan_for(env, ETH_LONG, price=D("2000")),
                                      book=Book.BASELINE, at=posted, price=D("2000"))
        bitunix.add_candle("ETHUSDT", posted + 30 * MINUTE, low=1880, high=1990)   # through the stop, then back
        await env.broker.check()
        closed = await env.store.get_trade(trade.id)
        assert (closed.exit_reason, closed.closed_at) == (ExitReason.SL, posted + 31 * MINUTE)


async def test_an_earlier_moment_needs_its_price_and_the_other_way_round(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        plan = await plan_for(env, ETH_LONG)
        with pytest.raises(ValueError):
            await env.broker.open(plan, at=START)
        with pytest.raises(ValueError):
            await env.broker.open(plan, price=D("2000"))


async def test_a_zero_quantity_is_refused(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        plan = replace(await plan_for(env, ETH_LONG), quantity=D("0"))
        with pytest.raises(BrokerError, match="zero"):
            await env.broker.open(plan)


# --------------------------------------------------------------------------
# Closing at TP, SL, liquidation, timeout
# --------------------------------------------------------------------------

async def test_nothing_happens_while_the_price_stays_between_sl_and_tp(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        for price in (2050, 1950, 2099.99, 1900.01):
            move(env, price)
            assert await env.broker.check() == []
        trade = (await env.broker.positions())[0]
        assert trade.status is TradeStatus.OPEN
        assert trade.checked_at == env.clock()                # the watcher has covered up to now


async def test_take_profit(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        move(env, 2105)
        [trade] = await env.broker.check()
        assert trade.status is TradeStatus.CLOSED and trade.exit_reason is ExitReason.TP
        assert trade.exit_price == D("2100")                  # at the TP price, not the price seen
        assert trade.exit_fee == D("0.01512")                 # 0.012 x 2100 x 0.06%
        assert trade.pnl == D("1.17048")                      # 1.2 - 0.0144 - 0.01512
        assert trade.closed_at == env.clock()
        assert await env.broker.positions() == []
        assert await env.broker.balance() == D("101.17048")


async def test_stop_loss(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        move(env, 1900)                                       # touching the stop is enough
        [trade] = await env.broker.check()
        assert trade.exit_reason is ExitReason.SL and trade.exit_price == D("1900")
        assert trade.pnl == D("-1.22808")                     # -1.2 - 0.0144 - 0.01368
        assert await env.broker.balance() == D("98.77192")


async def test_a_short_is_the_mirror_image(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env, ETH_SHORT)
        move(env, 1895)
        [won] = await env.broker.check()
        assert won.exit_reason is ExitReason.TP and won.pnl == D("1.17192")   # 1.2 - 0.0144 - 0.01368

        move(env, 2000)
        await open_trade(env, ETH_SHORT)
        move(env, 2100)
        [lost] = await env.broker.check()
        assert lost.exit_reason is ExitReason.SL and lost.pnl == D("-1.22952")


async def test_liquidation_comes_first_when_the_stop_is_beyond_it(tmp_path, bitunix):
    # The risk engine never makes such a plan; this one is bent by hand to test the broker.
    async with paper(tmp_path, bitunix) as env:
        plan = replace(await plan_for(env, ETH_LONG), stop_loss=D("1500"))
        await env.broker.open(plan)
        move(env, 1550)
        [trade] = await env.broker.check()
        assert trade.exit_reason is ExitReason.LIQUIDATION
        assert trade.exit_price.quantize(D("0.1")) == D("1604.8")
        assert trade.pnl == D("-4.8144")                      # the whole margin and the entry fee
        assert trade.exit_fee == 0


async def test_max_hold_hours_closes_at_the_market_price(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        move(env, 2040, hours=71, minutes=59)
        assert await env.broker.check() == []
        move(env, 2040, minutes=1)
        [trade] = await env.broker.check()
        assert trade.exit_reason is ExitReason.TIMEOUT and trade.exit_price == D("2040")
        assert trade.pnl == D("0.450912")                     # 0.48 - 0.0144 - 0.014688


# --------------------------------------------------------------------------
# Limit orders
# --------------------------------------------------------------------------

# A buy limit at 1950. These tests start ETH at 1980: within SLIPPAGE_LIMIT_PCT of the
# limit price, so the plan goes through without the second tap the guard would ask for.
LIMIT_LONG = Signal("ETHUSDT", LONG, entry_kind=EntryKind.PRICE, entry_price=D("1950"),
                    take_profits=(D("2050"),), stop_loss=D("1900"), leverage=5)


async def test_a_limit_order_waits_for_its_price(tmp_path, bitunix):
    async with paper(tmp_path, bitunix, eth="1980") as env:
        trade = await open_trade(env, LIMIT_LONG)
        assert trade.status is TradeStatus.PENDING and trade.limit_price == D("1950")
        assert trade.fill_price is None and trade.expires_at == START + timedelta(minutes=30)
        assert await env.broker.balance() == D("100") - trade.margin   # the margin is set aside

        move(env, 1960)
        assert await env.broker.check() == []

        move(env, 1949)
        [filled] = await env.broker.check()
        assert filled.status is TradeStatus.OPEN
        assert filled.fill_price == D("1950")                 # at the limit price
        assert filled.opened_at == env.clock() and filled.expires_at is None

        move(env, 2050)
        [closed] = await env.broker.check()
        assert closed.exit_reason is ExitReason.TP


async def test_a_limit_order_that_never_fills_is_cancelled(tmp_path, bitunix):
    async with paper(tmp_path, bitunix, eth="1980") as env:
        await open_trade(env, LIMIT_LONG)
        move(env, 1990, minutes=29)
        assert await env.broker.check() == []
        move(env, 1990, minutes=1)
        [trade] = await env.broker.check()
        assert trade.status is TradeStatus.CANCELLED and trade.pnl is None
        assert await env.broker.balance() == D("100")
        assert (await env.store.recent_events(1))[0]["kind"] == "order_cancelled"


async def test_a_limit_order_already_in_the_money_fills_at_the_better_live_price(tmp_path, bitunix):
    async with paper(tmp_path, bitunix, eth="1940") as env:
        trade = await open_trade(env, LIMIT_LONG)             # buy limit 1950 with the market at 1940
        assert trade.status is TradeStatus.OPEN and trade.fill_price == D("1940")


# --------------------------------------------------------------------------
# Closing by hand
# --------------------------------------------------------------------------

async def test_close_by_hand_at_the_live_price(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        move(env, 2030)
        trade = await env.broker.close("ETHUSDT")
        assert trade.exit_reason is ExitReason.MANUAL and trade.exit_price == D("2030")
        assert trade.pnl == D("0.330984")                     # 0.36 - 0.0144 - 0.014616
        assert await env.broker.close("ETHUSDT") is None      # nothing left to close


async def test_closing_a_waiting_order_cancels_it(tmp_path, bitunix):
    async with paper(tmp_path, bitunix, eth="1980") as env:
        await open_trade(env, LIMIT_LONG)
        trade = await env.broker.close("ETHUSDT")
        assert trade.status is TradeStatus.CANCELLED


# --------------------------------------------------------------------------
# The two books
# --------------------------------------------------------------------------

async def test_the_baseline_book_is_kept_apart_from_the_owner(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        plan = await plan_for(env, ETH_LONG)
        mine = await env.broker.open(plan)
        baseline = await env.broker.open(plan, book=Book.BASELINE)
        again = await env.broker.open(plan, book=Book.BASELINE)   # the ledger may hold a pair twice
        assert [t.id for t in await env.broker.positions()] == [mine.id]
        assert [t.id for t in await env.broker.positions(Book.BASELINE)] == [baseline.id, again.id]
        assert await env.broker.balance() == D("95.1856")     # only the owner's trade ties up balance

        move(env, 2100)
        assert len(await env.broker.check()) == 3             # one look at the price serves both books
        assert await env.store.realised_pnl(Book.OWNER) == D("1.17048")
        assert await env.store.realised_pnl(Book.BASELINE) == D("2.34096")
        assert await env.broker.balance() == D("101.17048")


# --------------------------------------------------------------------------
# Catching up after a gap
# --------------------------------------------------------------------------

async def test_a_stop_hit_while_the_bot_was_away_is_found_in_the_candles(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        # The laptop sleeps for three hours. Meanwhile the price dips through the stop and recovers.
        bitunix.add_candle("ETHUSDT", START + 30 * MINUTE, low=1980, high=2010)
        bitunix.add_candle("ETHUSDT", START + 31 * MINUTE, low=1890, high=1985)
        bitunix.add_candle("ETHUSDT", START + 32 * MINUTE, low=1950, high=2020)
        move(env, 2020, hours=3)
        [trade] = await env.broker.check()
        assert trade.exit_reason is ExitReason.SL and trade.exit_price == D("1900")
        assert trade.closed_at == START + 32 * MINUTE         # the end of the minute it happened in


async def test_a_take_profit_hit_while_away_is_found_too(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        bitunix.add_candle("ETHUSDT", START + 10 * MINUTE, low=1990, high=2101)
        move(env, 2000, hours=1)
        [trade] = await env.broker.check()
        assert trade.exit_reason is ExitReason.TP and trade.closed_at == START + 11 * MINUTE


async def test_a_candle_that_touched_both_counts_as_the_stop(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        bitunix.add_candle("ETHUSDT", START + 10 * MINUTE, low=1890, high=2110)
        move(env, 2000, hours=1)
        [trade] = await env.broker.check()
        assert trade.exit_reason is ExitReason.SL


async def test_prices_from_before_the_trade_are_not_held_against_it(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        bitunix.add_candle("ETHUSDT", START - 5 * MINUTE, low=1500, high=2500)   # wild, but before the entry
        await open_trade(env)
        move(env, 2000, hours=1)
        assert await env.broker.check() == []


async def test_a_limit_order_can_fill_and_stop_out_inside_one_gap(tmp_path, bitunix):
    async with paper(tmp_path, bitunix, eth="1980", LIMIT_TTL_MIN=600) as env:
        await open_trade(env, LIMIT_LONG)
        bitunix.add_candle("ETHUSDT", START + 5 * MINUTE, low=1945, high=1990)    # fills at 1950
        bitunix.add_candle("ETHUSDT", START + 90 * MINUTE, low=1895, high=1960)   # stopped at 1900
        move(env, 1990, hours=4)
        [trade] = await env.broker.check()
        assert trade.fill_price == D("1950") and trade.opened_at == START + 6 * MINUTE
        assert trade.exit_reason is ExitReason.SL and trade.closed_at == START + 91 * MINUTE


async def test_max_hold_is_applied_at_the_right_moment_after_a_long_gap(tmp_path, bitunix):
    async with paper(tmp_path, bitunix, MAX_HOLD_HOURS=2) as env:
        await open_trade(env)
        for minute in range(1, 300):                          # a quiet market for five hours
            bitunix.add_candle("ETHUSDT", START + minute * MINUTE, low=2010, high=2020, close=2015)
        move(env, 2090, hours=5)
        [trade] = await env.broker.check()
        assert trade.exit_reason is ExitReason.TIMEOUT
        assert trade.closed_at == START + timedelta(hours=2)  # not five hours later
        assert trade.exit_price == D("2015")                  # the price then, not the price now


async def test_a_restart_carries_on_from_the_database(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
    # The program stops. Two hours later it starts again with a new broker on the same file.
    bitunix.add_candle("ETHUSDT", START + 45 * MINUTE, low=1995, high=2104)
    async with await Store.open(tmp_path / "paper.db") as store:
        async with Market(bitunix.client()) as market:
            broker = PaperBroker(store, market, Clock(START + timedelta(hours=2)))
            assert len(await broker.positions()) == 1
            [trade] = await broker.check()
            assert trade.exit_reason is ExitReason.TP and trade.closed_at == START + 46 * MINUTE


# --------------------------------------------------------------------------
# Trouble
# --------------------------------------------------------------------------

async def test_a_pair_without_a_price_is_skipped_and_the_rest_still_checked(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        await open_trade(env, Signal("TAUSDT", LONG, leverage=5))
        del bitunix.prices["TAUSDT"]                          # Bitunix stops quoting it
        move(env, 2100)
        [trade] = await env.broker.check()
        assert trade.pair == "ETHUSDT" and trade.exit_reason is ExitReason.TP
        assert [t.pair for t in await env.broker.positions()] == ["TAUSDT"]   # still open, not lost


async def test_a_failing_listener_does_not_break_the_broker(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        heard = []

        async def broken(trade):
            raise RuntimeError("the bot is down")

        async def working(trade):
            heard.append((trade.status, trade.exit_reason))

        env.broker.listeners += [broken, working]
        await open_trade(env)
        move(env, 2100)
        await env.broker.check()
        assert heard == [(TradeStatus.OPEN, None), (TradeStatus.CLOSED, ExitReason.TP)]


async def test_the_background_loop_checks_prices_and_stops_cleanly(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        move(env, 2100)
        env.broker.start()
        for _ in range(100):                                  # give the loop a moment to run once
            await asyncio.sleep(0.01)
            if not await env.broker.positions():
                break
        await env.broker.stop()
        assert (await env.store.get_trade(1)).exit_reason is ExitReason.TP


# --------------------------------------------------------------------------
# The account as the guards see it
# --------------------------------------------------------------------------

async def test_load_account_reads_the_paper_account(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        account = await load_account(env.broker, env.store, now=env.clock())
        assert account.free_balance == D("100") and account.open_pairs == frozenset()
        assert account.paused is False and account.loss_today == 0

        await open_trade(env)
        await env.store.set_paused(True)
        account = await load_account(env.broker, env.store, now=env.clock(), auto_trades_tonight=1)
        assert account.open_pairs == {"ETHUSDT"} and account.free_balance == D("95.1856")
        assert account.paused is True and account.auto_trades_tonight == 1


async def test_todays_loss_counts_from_midnight_in_the_owners_timezone(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:           # noon UTC is 13:00 in Lagos
        await open_trade(env)
        move(env, 1900)
        await env.broker.check()                          # lost 1.22808 today
        account = await load_account(env.broker, env.store, now=env.clock())
        assert account.loss_today == D("1.22808")

        tomorrow = env.clock() + timedelta(hours=11)      # 23:00 UTC is already 00:00 the next day in Lagos
        account = await load_account(env.broker, env.store, now=tomorrow)
        assert account.loss_today == 0


async def test_an_open_pair_blocks_a_second_trade_on_it(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        await open_trade(env)
        account = await load_account(env.broker, env.store, now=env.clock())
        result = await assess(ETH_LONG, settings=env.store.settings, market=env.market, account=account)
        assert [f.code for f in result.blocking()] == ["pair_open"]


# --------------------------------------------------------------------------
# A real post, from text to result
# --------------------------------------------------------------------------

async def test_a_real_post_from_text_to_paper_result(tmp_path, bitunix):
    async with paper(tmp_path, bitunix) as env:
        text = (SAMPLES / "real" / "signal_ta.txt").read_text(encoding="utf-8")
        signal = parse_post(text, env.market.symbols).signal
        signal_id = await env.store.add_signal(signal, source="channel", raw_text=text, posted_at=START,
                                               channel_id=-100123, message_id=7)
        plan = await plan_for(env, signal, reference=D("0.11577"))
        trade = await env.broker.open(plan, signal_id)
        # 5 USDT at 5x (cut from 6x) buys 215 TA at 0.11577. The post's SL and TP were both replaced.
        assert (trade.quantity, trade.fill_price, trade.leverage) == (D("215"), D("0.11577"), 5)
        assert (trade.stop_loss, trade.take_profit) == (D("0.11114"), D("0.12503"))

        move(env, "0.1251", pair="TAUSDT", minutes=1)
        [closed] = await env.broker.check()
        assert closed.exit_reason is ExitReason.TP and closed.signal_id == signal_id
        assert closed.pnl == D("1.959837")                # the gain the plan promised at its TP
        assert closed.pnl == plan.gain_at_tp
