"""Market tests. Bitunix is played by FakeBitunix (see conftest.py), from recorded answers."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import httpx
import pytest

from kestrel import market as market_module
from kestrel.market import (
    KLINE_PATH,
    PAIRS_PATH,
    TICKERS_PATH,
    TIERS_PATH,
    UNKNOWN_SYMBOL,
    Market,
    MarketError,
)
from kestrel.models import PairRules

from conftest import recorded

NOON = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)


# --------------------------------------------------------------------------
# Trading pairs
# --------------------------------------------------------------------------

async def test_trading_pairs_become_rules(bitunix):
    async with Market(bitunix.client()) as market:
        assert await market.rules("ETHUSDT") == PairRules(
            symbol="ETHUSDT", base="ETH",
            min_qty=D("0.003"), qty_step=D("0.001"), price_step=D("0.01"),
            max_leverage=200, min_leverage=1,
            max_market_qty=D("10000"), max_limit_qty=D("100000"),
            status="OPEN", api_supported=True,
        )
        ake = await market.rules("AKEUSDT")
        assert (ake.min_qty, ake.qty_step, ake.price_step, ake.max_leverage) == (D("1"), D("1"), D("0.000001"), 50)
        assert ake.tradable


async def test_every_pair_in_the_real_posts_is_listed_and_tradable(bitunix):
    async with Market(bitunix.client()) as market:
        for symbol in ("AKEUSDT", "HOMEUSDT", "ETHUSDT", "TAUSDT", "AINUSDT"):
            assert symbol in market.symbols
            assert (await market.rules(symbol)).tradable


async def test_pairs_are_fetched_once_and_then_answered_from_memory(bitunix):
    async with Market(bitunix.client()) as market:
        for _ in range(5):
            await market.rules("ETHUSDT")
            await market.rules("AKEUSDT")
        assert bitunix.count(PAIRS_PATH) == 1


async def test_unknown_pair_gives_none_without_asking_again_at_once(bitunix):
    async with Market(bitunix.client()) as market:
        assert await market.rules("NOPEUSDT") is None
        assert await market.rules("NOPEUSDT") is None
        assert bitunix.count(PAIRS_PATH) == 1


async def test_a_new_listing_is_found_once_the_list_is_a_few_minutes_old(bitunix, monkeypatch):
    async with Market(bitunix.client()) as market:
        assert await market.rules("NEWUSDT") is None
        bitunix.pairs.append({**bitunix.pairs[0], "symbol": "NEWUSDT", "base": "NEW"})
        monkeypatch.setattr(market_module, "PAIRS_RECHECK_SEC", 0)   # "a few minutes have passed"
        assert (await market.rules("NEWUSDT")).base == "NEW"
        assert "NEWUSDT" in market.symbols


async def test_the_list_is_refreshed_when_old_and_kept_if_the_refresh_fails(bitunix, monkeypatch):
    async with Market(bitunix.client()) as market:
        monkeypatch.setattr(market_module, "PAIRS_MAX_AGE_SEC", 0)
        await market.rules("ETHUSDT")
        assert bitunix.count(PAIRS_PATH) == 2

        bitunix.failures = [503, 503, 503]
        assert (await market.rules("ETHUSDT")).symbol == "ETHUSDT"   # the older list still answers


async def test_startup_fails_clearly_when_bitunix_cannot_be_reached(bitunix):
    bitunix.failures = [httpx.ConnectError("getaddrinfo failed")] * 3
    with pytest.raises(MarketError, match="Could not reach Bitunix"):
        await Market(bitunix.client()).start()


async def test_an_oddly_described_pair_is_skipped_not_fatal(bitunix):
    bitunix.pairs.append({"symbol": "ODDUSDT", "base": "ODD", "minTradeVolume": None})
    async with Market(bitunix.client()) as market:
        assert await market.rules("ODDUSDT") is None
        assert await market.rules("ETHUSDT") is not None


async def test_preview_and_api_blocked_pairs_are_not_tradable(bitunix):
    bitunix.pairs.append({**bitunix.pairs[0], "symbol": "SOONUSDT", "symbolStatus": "PREVIEW"})
    bitunix.pairs.append({**bitunix.pairs[0], "symbol": "APPONLYUSDT", "isApiSupported": False})
    async with Market(bitunix.client()) as market:
        assert not (await market.rules("SOONUSDT")).tradable
        assert not (await market.rules("APPONLYUSDT")).tradable


# --------------------------------------------------------------------------
# Prices
# --------------------------------------------------------------------------

async def test_prices_come_in_one_request(bitunix):
    async with Market(bitunix.client()) as market:
        prices = await market.prices(["ETHUSDT", "AKEUSDT", "ETHUSDT"])
        assert prices == {"ETHUSDT": D("1929.2"), "AKEUSDT": D("0.012937")}
        assert bitunix.count(TICKERS_PATH) == 1
        assert await market.price("HOMEUSDT") == D("0.005078")
        assert await market.prices([]) == {}


async def test_one_unlisted_pair_does_not_lose_the_other_prices(bitunix):
    async with Market(bitunix.client()) as market:
        prices = await market.prices(["ETHUSDT", "NOPEUSDT", "TAUSDT"])
        assert prices == {"ETHUSDT": D("1929.2"), "TAUSDT": D("0.11577")}


async def test_price_of_an_unlisted_pair_is_an_error(bitunix):
    async with Market(bitunix.client()) as market:
        with pytest.raises(MarketError) as error:
            await market.price("NOPEUSDT")
        assert error.value.code == UNKNOWN_SYMBOL


# --------------------------------------------------------------------------
# Position tiers
# --------------------------------------------------------------------------

async def test_tiers_are_sorted_and_kept_in_memory(bitunix):
    async with Market(bitunix.client()) as market:
        eth = await market.tiers("ETHUSDT")
        assert (eth[0].start, eth[0].end, eth[0].leverage, eth[0].mmr) == (D("0"), D("100000"), 200, D("0.003"))
        assert [tier.start for tier in eth] == sorted(tier.start for tier in eth)
        assert (await market.tiers("AKEUSDT"))[0].mmr == D("0.015")
        await market.tiers("ETHUSDT")
        assert bitunix.count(TIERS_PATH) == 2   # one per pair, not one per call


async def test_tiers_of_an_unlisted_pair_are_an_error_and_not_retried(bitunix):
    async with Market(bitunix.client()) as market:
        with pytest.raises(MarketError) as error:
            await market.tiers("NOPEUSDT")
        assert error.value.code == UNKNOWN_SYMBOL
        assert bitunix.count(TIERS_PATH) == 1   # Bitunix said no; asking again would not help


# --------------------------------------------------------------------------
# Candles
# --------------------------------------------------------------------------

def fill_minutes(bitunix, symbol, first, count):
    for number in range(count):
        bitunix.add_candle(symbol, first + number * MINUTE, low=100 + number, high=101 + number)


async def test_the_recorded_candles_parse(bitunix):
    bitunix.candles["ETHUSDT"] = recorded("kline_ETHUSDT_1m.json")
    async with Market(bitunix.client()) as market:
        candles = await market.candles("ETHUSDT", NOON - timedelta(days=1))
        assert len(candles) == 5
        assert candles == sorted(candles, key=lambda candle: candle.time)
        assert all(candle.low <= candle.open <= candle.high and candle.low <= candle.close for candle in candles)
        assert candles[0].time.tzinfo is not None


async def test_candles_are_read_page_by_page_back_to_the_start(bitunix):
    fill_minutes(bitunix, "ETHUSDT", NOON, 450)
    async with Market(bitunix.client()) as market:
        candles = await market.candles("ETHUSDT", NOON + 20 * MINUTE)
        assert len(candles) == 430
        assert candles[0].time == NOON + 20 * MINUTE              # nothing from before the start
        assert candles[-1].time == NOON + 449 * MINUTE
        times = [candle.time for candle in candles]
        assert times == sorted(set(times))                        # in order, no repeats
        assert bitunix.count(KLINE_PATH) == 3                     # 200 + 200 + 50


async def test_candles_stop_before_the_end_time(bitunix):
    fill_minutes(bitunix, "ETHUSDT", NOON, 30)
    async with Market(bitunix.client()) as market:
        candles = await market.candles("ETHUSDT", NOON + 5 * MINUTE, NOON + 10 * MINUTE)
        assert [candle.time for candle in candles] == [NOON + n * MINUTE for n in range(5, 10)]


async def test_no_candles_is_an_empty_list(bitunix):
    async with Market(bitunix.client()) as market:
        assert await market.candles("ETHUSDT", NOON) == []


async def test_price_at_a_past_moment(bitunix):
    bitunix.add_candle("ETHUSDT", NOON, low=1990, high=2010, open=2000, close=2005)
    async with Market(bitunix.client()) as market:
        assert await market.price_at("ETHUSDT", NOON + timedelta(seconds=10)) == D("2000")   # early: the open
        assert await market.price_at("ETHUSDT", NOON + timedelta(seconds=50)) == D("2005")   # late: the close
        # The next minute has no closed candle yet, so there is nothing to give.
        assert await market.price_at("ETHUSDT", NOON + timedelta(seconds=70)) is None


async def test_the_price_when_a_post_went_out(bitunix):
    bitunix.add_candle("ETHUSDT", NOON, low=1990, high=2010, open=2000, close=2005)
    async with Market(bitunix.client()) as market:
        assert await market.price_when_posted("ETHUSDT", NOON, late=False) == D("1929.2")   # just in: live
        assert await market.price_when_posted("ETHUSDT", NOON, late=True) == D("2000")      # late: its minute


# --------------------------------------------------------------------------
# Best and worst price over a stretch of time
# --------------------------------------------------------------------------

async def test_one_hour_candles_are_made_of_the_minutes_inside_them(bitunix):
    bitunix.add_candle("ETHUSDT", NOON, low=1990, high=2000, open=1995, close=1999)
    bitunix.add_candle("ETHUSDT", NOON + 59 * MINUTE, low=1980, high=2020, open=1999, close=2010)
    bitunix.add_candle("ETHUSDT", NOON + 60 * MINUTE, low=2010, high=2011)
    async with Market(bitunix.client()) as market:
        first, second = await market.candles("ETHUSDT", NOON, interval="1h")
        assert (first.time, first.open, first.high, first.low, first.close) == (
            NOON, D("1995"), D("2020"), D("1980"), D("2010"))
        assert second.time == NOON + timedelta(hours=1)
        assert bitunix.kline_intervals() == ["1h"]


async def test_an_unknown_candle_interval_is_refused(bitunix):
    async with Market(bitunix.client()) as market:
        with pytest.raises(ValueError):
            await market.candles("ETHUSDT", NOON, interval="1H")   # Bitunix would answer it with nothing


async def test_a_price_range_uses_hours_in_the_middle_and_minutes_at_the_ends(bitunix):
    posted = NOON + timedelta(minutes=12, seconds=30)
    bitunix.add_candle("ETHUSDT", NOON + 12 * MINUTE, low=1500, high=2500)   # the post's own minute: left out
    bitunix.add_candle("ETHUSDT", NOON + 13 * MINUTE, low=1995, high=2001)
    bitunix.add_candle("ETHUSDT", NOON + timedelta(hours=5, minutes=3), low=1950, high=2040)
    bitunix.add_candle("ETHUSDT", NOON + timedelta(hours=24, minutes=12), low=1990, high=2090)   # last minute
    bitunix.add_candle("ETHUSDT", NOON + timedelta(hours=24, minutes=13), low=100, high=9000)    # after the end
    async with Market(bitunix.client()) as market:
        found = await market.price_range("ETHUSDT", posted, posted + timedelta(hours=24))
    assert found == (D("2090"), D("1950"))
    assert bitunix.kline_intervals() == ["1m", "1h", "1m"]     # 3 requests for a whole day


async def test_a_short_price_range_uses_minutes_only(bitunix):
    bitunix.add_candle("ETHUSDT", NOON + 10 * MINUTE, low=1995, high=2001)
    async with Market(bitunix.client()) as market:
        found = await market.price_range("ETHUSDT", NOON + 5 * MINUTE, NOON + 40 * MINUTE)
    assert found == (D("2001"), D("1995"))
    assert bitunix.kline_intervals() == ["1m"]


async def test_a_price_range_without_candles_is_none(bitunix):
    async with Market(bitunix.client()) as market:
        assert await market.price_range("ETHUSDT", NOON, NOON + timedelta(hours=72)) is None


# --------------------------------------------------------------------------
# Trouble on the line
# --------------------------------------------------------------------------

async def test_a_dropped_connection_and_a_server_error_are_tried_again(bitunix):
    async with Market(bitunix.client()) as market:
        bitunix.failures = [httpx.ConnectError("connection reset"), 502]
        assert await market.price("ETHUSDT") == D("1929.2")
        assert bitunix.count(TICKERS_PATH) == 3


async def test_it_gives_up_after_three_tries(bitunix):
    async with Market(bitunix.client()) as market:
        bitunix.failures = [503, 503, 503, 503]
        with pytest.raises(MarketError, match="after 3 tries"):
            await market.price("ETHUSDT")
        assert bitunix.count(TICKERS_PATH) == 3


async def test_an_answer_that_is_not_bitunix_json_is_an_error(bitunix, monkeypatch):
    async with Market(bitunix.client()) as market:
        monkeypatch.setattr(bitunix, "_ok", lambda data: httpx.Response(200, text="<html>blocked</html>"))
        with pytest.raises(MarketError, match="unreadable answer"):
            await market.price("ETHUSDT")


async def test_a_client_error_is_not_retried(bitunix):
    async with Market(bitunix.client()) as market:
        bitunix.failures = [403]
        with pytest.raises(MarketError, match="HTTP 403"):
            await market.price("ETHUSDT")
        assert bitunix.count(TICKERS_PATH) == 1
