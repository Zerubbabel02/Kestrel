"""Bitunix public market data: trading pairs, prices, position tiers, candles.

None of this needs an API key. One HTTP client is opened at startup and kept
open, so a request does not pay for a new connection each time, and the list
of trading pairs is fetched once and kept in memory.

Endpoints used (all GET, all public, 10 requests a second per IP):

    /api/v1/futures/market/trading_pairs          the rules of every pair
    /api/v1/futures/market/tickers                last prices
    /api/v1/futures/market/kline                  past prices, as candles
    /api/v1/futures/position/get_position_tiers   maintenance margin rates
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from .models import Candle, PairRules, Tier

log = logging.getLogger(__name__)

BASE_URL = "https://fapi.bitunix.com"
PAIRS_PATH = "/api/v1/futures/market/trading_pairs"
TICKERS_PATH = "/api/v1/futures/market/tickers"
KLINE_PATH = "/api/v1/futures/market/kline"
TIERS_PATH = "/api/v1/futures/position/get_position_tiers"

UNKNOWN_SYMBOL = 20015         # Bitunix's error code for a pair it does not list
ATTEMPTS = 3                   # tries per request before giving up
RETRY_WAIT_SEC = 0.5
PAIRS_MAX_AGE_SEC = 6 * 3600   # a pair's rules change now and then, so re-read them a few times a day
PAIRS_RECHECK_SEC = 300        # an unknown pair may be a new listing: look again, but not on every post
TIERS_MAX_AGE_SEC = 6 * 3600
CANDLES_PER_REQUEST = 200      # Bitunix's maximum
MAX_CANDLE_REQUESTS = 500      # safety stop, about 69 days of minutes
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
INTERVALS = ("1m", "1h")       # the candle lengths this bot asks for


class MarketError(Exception):
    """Bitunix could not be reached, or answered with an error."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code   # Bitunix's own error code, when it gave one


def _ms(moment: datetime) -> int:
    """A time as Bitunix writes it: milliseconds since 1970."""
    return int(moment.timestamp() * 1000)


def _minute_floor(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _minute_ceil(moment: datetime) -> datetime:
    floor = _minute_floor(moment)
    return floor if floor == moment else floor + MINUTE


def _hour_floor(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


def _hour_ceil(moment: datetime) -> datetime:
    floor = _hour_floor(moment)
    return floor if floor == moment else floor + HOUR


def _rules(row: dict) -> PairRules:
    return PairRules(
        symbol=row["symbol"],
        base=row["base"],
        min_qty=Decimal(row["minTradeVolume"]),
        qty_step=Decimal(10) ** -int(row["basePrecision"]),    # precision 3 -> step 0.001
        price_step=Decimal(10) ** -int(row["quotePrecision"]),
        max_leverage=int(row["maxLeverage"]),
        min_leverage=int(row["minLeverage"]),
        max_market_qty=Decimal(row["maxMarketOrderVolume"]),
        max_limit_qty=Decimal(row["maxLimitOrderVolume"]),
        status=row["symbolStatus"],
        api_supported=bool(row["isApiSupported"]),
    )


def _candle(row: dict) -> Candle:
    return Candle(
        time=datetime.fromtimestamp(int(row["time"]) / 1000, timezone.utc),
        open=Decimal(row["open"]),
        high=Decimal(row["high"]),
        low=Decimal(row["low"]),
        close=Decimal(row["close"]),
    )


class Market:
    """The bot's view of Bitunix's public data. Open one at startup and share it."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        # Tests pass in a client that answers from recorded files.
        self._client = client or httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=httpx.Timeout(10, connect=5),
            headers={"User-Agent": "kestrel"},
        )
        self._pairs: dict[str, PairRules] = {}
        self._pairs_loaded: float | None = None                    # on the monotonic clock
        self._tiers: dict[str, tuple[float, tuple[Tier, ...]]] = {}

    async def start(self) -> None:
        """Fetch the trading-pairs list. Call once at startup."""
        await self.load_pairs()

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Market:
        await self.start()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    async def _get(self, path: str, **params: Any) -> Any:
        """One GET request. Returns the `data` part of Bitunix's answer.

        A failed connection or a server error is tried again, because a read
        can be repeated safely. An answer that says "no" (an unknown pair, a
        bad parameter) is not: asking again would get the same answer.
        """
        problem = ""
        for attempt in range(ATTEMPTS):
            if attempt:
                await asyncio.sleep(RETRY_WAIT_SEC)
            try:
                response = await self._client.get(path, params=params)
            except httpx.TransportError as error:   # no connection, name not found, timeout
                problem = f"{type(error).__name__}: {error}"
                continue
            if response.status_code >= 500:
                problem = f"HTTP {response.status_code}"
                continue
            if response.status_code != 200:
                raise MarketError(f"Bitunix answered HTTP {response.status_code} for {path}")
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                raise MarketError(f"Bitunix sent an unreadable answer for {path}")
            if payload.get("code") != 0:
                raise MarketError(
                    f"Bitunix said: {payload.get('msg')} (code {payload.get('code')})",
                    code=payload.get("code"),
                )
            return payload.get("data")
        raise MarketError(f"Could not reach Bitunix after {ATTEMPTS} tries ({problem})")

    # ----------------------------------------------------------------------
    # Trading pairs
    # ----------------------------------------------------------------------

    async def load_pairs(self) -> None:
        rows = await self._get(PAIRS_PATH)
        pairs = {}
        for row in rows or []:
            try:
                pairs[row["symbol"]] = _rules(row)
            except (KeyError, TypeError, ValueError, InvalidOperation):
                log.warning("Skipping a trading pair Bitunix described oddly: %s", row.get("symbol"))
        self._pairs = pairs
        self._pairs_loaded = time.monotonic()
        log.info("Loaded %d trading pairs from Bitunix", len(pairs))

    @property
    def symbols(self) -> frozenset[str]:
        """Every pair Bitunix lists, e.g. {"AKEUSDT", ...}. Give this to the parser."""
        return frozenset(self._pairs)

    async def rules(self, symbol: str) -> PairRules | None:
        """The trading rules of a pair, or None if Bitunix does not list it.

        Answered from memory. The list is fetched again when it is hours old,
        or when a pair is missing from it and it has not been checked in the
        last few minutes: the channel likes newly listed coins.
        """
        age = None if self._pairs_loaded is None else time.monotonic() - self._pairs_loaded
        old = age is None or age > PAIRS_MAX_AGE_SEC
        maybe_new = symbol not in self._pairs and (age is None or age > PAIRS_RECHECK_SEC)
        if old or maybe_new:
            try:
                await self.load_pairs()
            except MarketError as error:
                if not self._pairs:
                    raise
                log.warning("Keeping the older trading-pairs list: %s", error)
        return self._pairs.get(symbol)

    # ----------------------------------------------------------------------
    # Prices
    # ----------------------------------------------------------------------

    async def prices(self, symbols: Iterable[str]) -> dict[str, Decimal]:
        """The last traded price of each pair, in one request.

        A pair Bitunix does not list is simply left out of the result.
        """
        wanted = sorted(set(symbols))
        if not wanted:
            return {}
        try:
            rows = await self._get(TICKERS_PATH, symbols=",".join(wanted))
        except MarketError as error:
            if error.code != UNKNOWN_SYMBOL:
                raise
            if len(wanted) == 1:
                return {}
            # One unlisted pair makes Bitunix refuse the whole list, so ask one at a time.
            found: dict[str, Decimal] = {}
            for symbol in wanted:
                found.update(await self.prices([symbol]))
            return found
        return {row["symbol"]: Decimal(row["lastPrice"]) for row in rows or [] if row.get("lastPrice")}

    async def price(self, symbol: str) -> Decimal:
        """The last traded price of one pair."""
        found = await self.prices([symbol])
        if symbol not in found:
            raise MarketError(f"Bitunix has no price for {symbol}", code=UNKNOWN_SYMBOL)
        return found[symbol]

    async def candles(self, symbol: str, start: datetime, end: datetime | None = None,
                      interval: str = "1m") -> list[Candle]:
        """Closed candles that began at or after `start`, oldest first.

        With `end`, only candles that began before it. Bitunix hands candles
        out backwards from an end time, 200 at a time, and leaves out the
        candle still in progress, so this walks back page by page until it
        reaches `start`.

        `interval` is "1m" (one minute) or "1h" (one hour). Bitunix wants
        these exact spellings: "1H" gets an empty answer, not an error.
        """
        if interval not in INTERVALS:
            raise ValueError(f"unknown candle interval {interval!r}")
        params: dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": CANDLES_PER_REQUEST}
        if end is not None:
            params["endTime"] = _ms(_minute_ceil(end))
        found: list[Candle] = []
        for _ in range(MAX_CANDLE_REQUESTS):
            rows = await self._get(KLINE_PATH, **params)
            page = sorted((_candle(row) for row in rows or []), key=lambda candle: candle.time)
            found = [candle for candle in page if candle.time >= start] + found
            if len(page) < CANDLES_PER_REQUEST or page[0].time <= start:
                break
            params["endTime"] = _ms(page[0].time)   # the end is exclusive: the next page stops just before
        else:
            log.warning("Stopped reading %s candles after %d requests", symbol, MAX_CANDLE_REQUESTS)
        return found

    async def price_range(self, symbol: str, start: datetime, end: datetime) -> tuple[Decimal, Decimal] | None:
        """The highest and the lowest price from `start` to `end`, or None if Bitunix has no candles for it.

        One-hour candles cover the whole hours in between, and one-minute
        candles the ragged ends. So 72 hours take three requests instead of
        twenty-two, and nothing from before `start` slips in.
        """
        first_hour = _hour_ceil(start)
        last_hour = _hour_floor(end)
        if first_hour >= last_hour:
            candles = await self.candles(symbol, _minute_ceil(start), end)
        else:
            candles = (await self.candles(symbol, _minute_ceil(start), first_hour)
                       + await self.candles(symbol, first_hour, last_hour, interval="1h")
                       + await self.candles(symbol, last_hour, end))
        if not candles:
            return None
        return max(candle.high for candle in candles), min(candle.low for candle in candles)

    async def price_when_posted(self, symbol: str, posted_at: datetime, *, late: bool) -> Decimal | None:
        """The price when a post went out: the live price for a post that has just
        arrived, the price of that minute for one found late. None when not known."""
        if late:
            return await self.price_at(symbol, posted_at)
        return await self.price(symbol)

    async def price_at(self, symbol: str, moment: datetime) -> Decimal | None:
        """The price at a past moment, to the nearest minute.

        Returns None when Bitunix has no closed candle for that minute, which
        is the case for the minute still in progress. Use the live price then.
        """
        minute = _minute_floor(moment)
        rows = await self._get(
            KLINE_PATH, symbol=symbol, interval="1m", limit=1, endTime=_ms(minute + MINUTE)
        )
        for row in rows or []:
            candle = _candle(row)
            if candle.time == minute:
                late_in_the_minute = moment - minute >= timedelta(seconds=30)
                return candle.close if late_in_the_minute else candle.open
        return None

    # ----------------------------------------------------------------------
    # Position tiers
    # ----------------------------------------------------------------------

    async def tiers(self, symbol: str) -> tuple[Tier, ...]:
        """The pair's position tiers, smallest positions first. Kept in memory for a few hours."""
        cached = self._tiers.get(symbol)
        if cached and time.monotonic() - cached[0] < TIERS_MAX_AGE_SEC:
            return cached[1]
        rows = await self._get(TIERS_PATH, symbol=symbol)
        tiers = tuple(sorted(
            (
                Tier(
                    start=Decimal(row["startValue"]),
                    end=Decimal(row["endValue"]),
                    leverage=int(row["leverage"]),
                    mmr=Decimal(row["maintenanceMarginRate"]),
                )
                for row in rows or []
            ),
            key=lambda tier: tier.start,
        ))
        if not tiers:
            raise MarketError(f"Bitunix gave no position tiers for {symbol}")
        self._tiers[symbol] = (time.monotonic(), tiers)
        return tiers
