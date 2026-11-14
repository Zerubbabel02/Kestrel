"""Shared test setup."""

import asyncio
import inspect
import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from kestrel import market as market_module
from kestrel.config import default_settings

SAMPLES = Path(__file__).parent / "samples"
FIXTURES = Path(__file__).parent / "fixtures" / "bitunix"


def pytest_pyfunc_call(pyfuncitem):
    """Let a test be written as `async def test_...`: run it inside an event loop.

    This is the small part of the pytest-asyncio plugin that these tests need,
    which saves installing the plugin.
    """
    if not inspect.iscoroutinefunction(pyfuncitem.obj):
        return None
    arguments = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
    asyncio.run(pyfuncitem.obj(**arguments))
    return True


@pytest.fixture
def sample():
    """Load a real channel post from tests/samples/ by file name."""
    def load(name: str) -> str:
        return (SAMPLES / name).read_text(encoding="utf-8")
    return load


def recorded(name: str):
    """The `data` part of a Bitunix answer recorded in tests/fixtures/bitunix/."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


def settings_with(**changes):
    """The default settings, with some of them changed."""
    settings = default_settings()
    for key, value in changes.items():
        assert key in settings, key
        settings[key] = value
    return settings


class Clock:
    """A clock the test moves by hand."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **amount) -> None:
        self.now += timedelta(**amount)


class FakeBitunix:
    """Stands in for fapi.bitunix.com, so no test touches the network.

    It starts out answering with the real responses recorded on 2026-11-14 in
    tests/fixtures/bitunix/, and it behaves like the real API where that
    matters: candles come newest first and at most 200 at a time, and one
    unknown pair makes a whole price request fail.

    Tests move the market by changing `prices` and `candles`, and read
    `requests` to see what was asked for.
    """

    def __init__(self) -> None:
        self.pairs: list[dict] = recorded("trading_pairs.json")
        self.prices: dict[str, str] = {row["symbol"]: row["lastPrice"] for row in recorded("tickers.json")}
        self.tiers: dict[str, list[dict]] = {
            path.stem.removeprefix("tiers_"): recorded(path.name) for path in FIXTURES.glob("tiers_*.json")
        }
        self.candles: dict[str, list[dict]] = {}
        self.requests: list[tuple[str, dict]] = []
        self.failures: list = []   # each request takes the next one: an HTTP status, or an exception to raise

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._answer), base_url=market_module.BASE_URL)

    def count(self, path: str) -> int:
        return sum(1 for asked, _ in self.requests if asked == path)

    def add_candle(self, symbol: str, start: datetime, low, high, open=None, close=None) -> None:
        """Add a one-minute candle beginning at `start`."""
        self.candles.setdefault(symbol, []).append({
            "time": str(int(start.timestamp() * 1000)),
            "open": str(open if open is not None else low),
            "high": str(high),
            "low": str(low),
            "close": str(close if close is not None else high),
        })

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        self.requests.append((path, params))
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, text="trouble")

        if path == market_module.PAIRS_PATH:
            return self._ok(self.pairs)
        if path == market_module.TICKERS_PATH:
            wanted = params["symbols"].split(",") if params.get("symbols") else list(self.prices)
            if any(symbol not in self.prices for symbol in wanted):
                return self._unknown_pair()
            return self._ok([
                {"symbol": symbol, "lastPrice": str(self.prices[symbol]), "markPrice": str(self.prices[symbol])}
                for symbol in wanted
            ])
        if path == market_module.TIERS_PATH:
            if params.get("symbol") not in self.tiers:
                return self._unknown_pair()
            return self._ok(self.tiers[params["symbol"]])
        if path == market_module.KLINE_PATH:
            rows = self.candles.get(params["symbol"], [])
            if "endTime" in params:
                rows = [row for row in rows if int(row["time"]) < int(params["endTime"])]
            rows = sorted(rows, key=lambda row: int(row["time"]), reverse=True)
            return self._ok(rows[:int(params.get("limit", 100))])
        return httpx.Response(404, text="no such path")

    @staticmethod
    def _ok(data) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": data, "msg": "Success"})

    @staticmethod
    def _unknown_pair() -> httpx.Response:
        return httpx.Response(200, json={
            "code": market_module.UNKNOWN_SYMBOL, "data": None, "msg": "this Futures is not allowed to trade.",
        })


@pytest.fixture
def bitunix():
    return FakeBitunix()


@pytest.fixture(autouse=True)
def no_waiting_between_retries(monkeypatch):
    monkeypatch.setattr(market_module, "RETRY_WAIT_SEC", 0)
