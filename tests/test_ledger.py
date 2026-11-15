"""Signal ledger tests: the baseline book, and the best and worst price after each signal.

Bitunix is played by FakeBitunix and the clock is moved by hand. As in the
paper broker tests, ETH trades at a round price: 5 USDT at 5x buys 0.012 ETH.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

from kestrel import ledger as ledger_module
from kestrel.brokers.paper import PaperBroker
from kestrel.ledger import Ledger
from kestrel.market import Market
from kestrel.models import BASELINE_OPENED, Book, Direction, ExitReason, PriceRange, Signal, TradeStatus
from kestrel.parser import parse_post
from kestrel.risk import assess, load_account
from kestrel.store import Store

from conftest import SAMPLES, Clock

START = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)
ETH_LONG = Signal("ETHUSDT", Direction.LONG, take_profits=(D("2100"),), stop_loss=D("1900"), leverage=5)


@asynccontextmanager
async def ledger(tmp_path, bitunix, eth="2000", **settings):
    bitunix.prices["ETHUSDT"] = eth
    async with await Store.open(tmp_path / "ledger.db") as store:
        for key, value in settings.items():
            await store.set_setting(key, str(value))
        async with Market(bitunix.client()) as market:
            clock = Clock(START)
            broker = PaperBroker(store, market, clock)
            yield SimpleNamespace(store=store, market=market, broker=broker, clock=clock, bitunix=bitunix,
                                  ledger=Ledger(store, market, broker, clock))


async def channel_signal(env, signal=ETH_LONG, *, message_id=1, age=timedelta(0), post_price=D("2000"),
                         text="x"):
    """A channel signal as the pipeline saves it, `age` old when it was found."""
    signal_id = await env.store.add_signal(
        signal, source="channel", raw_text=text, posted_at=env.clock() - age, detected_at=env.clock(),
        channel_id=-100123, message_id=message_id, is_late=age > timedelta(seconds=60),
    )
    await env.store.set_post_price(signal_id, post_price)
    return await env.store.get_signal(signal_id)


async def baseline_trades(env):
    return [trade for trade in await env.store.all_trades() if trade.book is Book.BASELINE]


# --------------------------------------------------------------------------
# The baseline book
# --------------------------------------------------------------------------

async def test_a_signal_is_traded_in_the_baseline_book_at_the_price_of_the_post(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix, eth="2010") as env:
        record = await channel_signal(env)
        assert await env.ledger.open_baseline(record) == BASELINE_OPENED

        [trade] = await baseline_trades(env)
        assert (trade.status, trade.fill_price, trade.opened_at) == (TradeStatus.OPEN, D("2000"), START)
        assert (trade.quantity, trade.take_profit, trade.stop_loss) == (D("0.012"), D("2100"), D("1900"))
        assert trade.signal_id == record.id and trade.mode == "paper"
        assert (await env.store.get_signal(record.id)).baseline == BASELINE_OPENED
        assert (await env.store.recent_events(1))[0]["message"] == "Baseline book: opened"


async def test_a_signal_already_dealt_with_is_not_traded_again(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix) as env:
        record = await channel_signal(env)
        await env.ledger.open_baseline(record)
        await env.ledger.open_baseline(await env.store.get_signal(record.id))
        await env.ledger.catch_up()
        assert len(await baseline_trades(env)) == 1


async def test_the_pipeline_and_the_background_round_reaching_one_signal_trade_it_once(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix) as env:
        record = await channel_signal(env)
        # Hold the first call inside its request for the position tiers, so the
        # background round starts on the same signal while the first is busy.
        gate, real_tiers, calls = asyncio.Event(), env.market.tiers, []

        async def slow_tiers(pair):
            calls.append(pair)
            if len(calls) == 1:
                await gate.wait()
            return await real_tiers(pair)

        env.market.tiers = slow_tiers
        first = asyncio.create_task(env.ledger.open_baseline(record))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(env.ledger.catch_up())
        await asyncio.sleep(0.05)
        gate.set()
        assert (await first) == BASELINE_OPENED
        await second
        assert (await env.store.get_signal(record.id)).baseline == BASELINE_OPENED   # not "skipped: ... running"
        assert len(await baseline_trades(env)) == 1


async def test_the_baseline_book_ignores_the_owners_account(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix, PAPER_BALANCE_USDT="1", MAX_OPEN_POSITIONS="1") as env:
        await env.store.set_paused(True)
        account = await load_account(env.broker, env.store, now=env.clock())
        owner = await assess(ETH_LONG, settings=env.store.settings, market=env.market, account=account)
        await env.broker.open(owner.plan)                        # the owner holds ETH already, 1 USDT balance
        assert await env.ledger.open_baseline(await channel_signal(env)) == BASELINE_OPENED


async def test_the_baseline_book_uses_the_default_settings_on_a_real_post(tmp_path, bitunix):
    bitunix.prices["AKEUSDT"] = "0.0027"
    async with ledger(tmp_path, bitunix) as env:
        text = (SAMPLES / "real" / "signal_ake.txt").read_text(encoding="utf-8")
        signal = parse_post(text, env.market.symbols).signal
        await env.ledger.open_baseline(await channel_signal(env, signal, post_price=D("0.00263"), text=text))
        [trade] = await baseline_trades(env)
        # As in README.md: the post's TP (0.4) and SL (0.002) are replaced by the defaults.
        assert (trade.fill_price, trade.take_profit, trade.stop_loss) == (D("0.00263"), D("0.00284"), D("0.002525"))
        assert trade.quantity == D("9505")


async def test_an_inferred_signal_is_traded_like_any_other(tmp_path, bitunix):
    bitunix.prices["AINUSDT"] = "0.1"
    async with ledger(tmp_path, bitunix) as env:
        text = (SAMPLES / "real" / "signal_ain_no_direction.txt").read_text(encoding="utf-8")
        signal = parse_post(text, env.market.symbols).signal
        assert signal.direction_inferred
        record = await channel_signal(env, signal, post_price=D("0.1"), text=text)
        assert await env.ledger.open_baseline(record) == BASELINE_OPENED


async def test_a_late_post_enters_at_the_price_of_its_minute_and_the_time_since_is_replayed(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix, eth="1950") as env:
        posted = START - timedelta(hours=3)
        bitunix.add_candle("ETHUSDT", posted, low=1999, high=2001, open=2000, close=2001)
        bitunix.add_candle("ETHUSDT", posted + 40 * MINUTE, low=1890, high=1990)     # through the stop
        record = await channel_signal(env, age=timedelta(hours=3), post_price=None)
        assert await env.ledger.open_baseline(record) == BASELINE_OPENED

        [trade] = await baseline_trades(env)
        assert (trade.fill_price, trade.opened_at) == (D("2000"), posted)
        await env.broker.check()
        [trade] = await baseline_trades(env)
        assert (trade.exit_reason, trade.closed_at) == (ExitReason.SL, posted + 41 * MINUTE)


async def test_a_late_post_waits_for_the_price_of_its_minute_then_takes_the_live_price(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix, eth="2050") as env:
        record = await channel_signal(env, age=timedelta(minutes=2), post_price=None)
        assert await env.ledger.open_baseline(record) is None           # no candle for its minute yet
        assert (await env.store.get_signal(record.id)).baseline is None

        env.clock.advance(minutes=10)
        await env.ledger.catch_up()
        [trade] = await baseline_trades(env)
        assert (trade.fill_price, trade.opened_at) == (D("2050"), env.clock())


async def test_a_pair_bitunix_does_not_list_is_recorded_but_not_traded(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix) as env:
        record = await channel_signal(env, Signal("NOPEUSDT", Direction.LONG))
        outcome = await env.ledger.open_baseline(record)
        assert outcome == "skipped: NOPEUSDT is not listed on Bitunix"
        assert (await env.store.get_signal(record.id)).baseline == outcome
        assert await baseline_trades(env) == []


async def test_one_baseline_trade_per_pair_at_a_time(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix) as env:
        first = await channel_signal(env, message_id=1)
        await env.ledger.open_baseline(first)
        second = await channel_signal(env, message_id=2)
        outcome = await env.ledger.open_baseline(second)
        assert outcome == f"skipped: the baseline trade on ETHUSDT from signal {first.id} is still running"
        assert len(await baseline_trades(env)) == 1

        bitunix.prices["ETHUSDT"] = "2100"            # the first one closes at its TP
        env.clock.advance(seconds=3)
        await env.broker.check()
        third = await channel_signal(env, message_id=3)
        assert await env.ledger.open_baseline(third) == BASELINE_OPENED


async def test_a_trade_the_exchange_would_refuse_is_skipped_with_the_reason(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix, DEFAULT_AMOUNT_USDT="0.5") as env:
        record = await channel_signal(env, Signal("ETHUSDT", Direction.LONG, leverage=1))
        outcome = await env.ledger.open_baseline(record)
        assert outcome.startswith("skipped: 0.5 USDT at 1x buys 0 ETH, below Bitunix's minimum of 0.003.")
        assert await baseline_trades(env) == []


async def test_nothing_is_decided_while_bitunix_cannot_be_reached(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix) as env:
        record = await channel_signal(env)
        bitunix.failures = [503] * 3                  # the request for the pair's position tiers fails
        assert await env.ledger.open_baseline(record) is None
        assert (await env.store.get_signal(record.id)).baseline is None

        await env.ledger.catch_up()                   # the next round: Bitunix is back
        assert (await env.store.get_signal(record.id)).baseline == BASELINE_OPENED


# --------------------------------------------------------------------------
# Best and worst price after each signal
# --------------------------------------------------------------------------

async def test_the_price_range_is_saved_once_24_and_72_hours_have_passed(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix) as env:
        record = await channel_signal(env)
        bitunix.add_candle("ETHUSDT", START + 5 * MINUTE, low=1950, high=2020)
        bitunix.add_candle("ETHUSDT", START + timedelta(hours=30), low=1800, high=2300)

        env.clock.advance(hours=23)
        assert await env.ledger.measure() == 0
        env.clock.advance(hours=1)
        assert await env.ledger.measure() == 1
        env.clock.advance(hours=48)
        assert await env.ledger.measure() == 1
        assert await env.ledger.measure() == 0        # each range is measured once
        assert await env.store.price_ranges() == {
            (record.id, 24): PriceRange(record.id, 24, D("2020"), D("1950")),
            (record.id, 72): PriceRange(record.id, 72, D("2300"), D("1800")),
        }


async def test_a_pair_bitunix_does_not_list_gets_an_empty_range(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix) as env:
        record = await channel_signal(env, Signal("NOPEUSDT", Direction.LONG))
        env.clock.advance(hours=24)
        await env.ledger.measure()
        assert await env.store.price_ranges() == {(record.id, 24): PriceRange(record.id, 24, None, None)}


async def test_a_range_is_measured_later_when_bitunix_cannot_be_reached(tmp_path, bitunix):
    async with ledger(tmp_path, bitunix) as env:
        await channel_signal(env)
        env.clock.advance(hours=24)
        bitunix.failures = [503] * 3
        assert await env.ledger.measure() == 0
        assert await env.ledger.measure() == 1


async def test_the_ledger_runs_in_the_background_and_stops_cleanly(tmp_path, bitunix, monkeypatch):
    monkeypatch.setattr(ledger_module, "LEDGER_SEC", 0.01)
    async with ledger(tmp_path, bitunix) as env:
        record = await channel_signal(env)
        env.ledger.start()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if (await env.store.get_signal(record.id)).baseline:
                break
        await env.ledger.stop()
        assert (await env.store.get_signal(record.id)).baseline == BASELINE_OPENED
