"""Shared test setup."""

import asyncio
import html
import inspect
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageCaption,
    EditMessageMedia,
    EditMessageReplyMarkup,
    EditMessageText,
    GetMe,
    SendDocument,
    SendMessage,
    SendPhoto,
)
from aiogram.types import Chat, Message, User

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
            if params.get("interval") == "1h":
                rows = self._hours(rows)
            elif params.get("interval") != "1m":
                rows = []   # like the real API: an interval it does not know gets an empty answer
            if "endTime" in params:
                rows = [row for row in rows if int(row["time"]) < int(params["endTime"])]
            rows = sorted(rows, key=lambda row: int(row["time"]), reverse=True)
            return self._ok(rows[:int(params.get("limit", 100))])
        return httpx.Response(404, text="no such path")

    @staticmethod
    def _hours(minutes: list[dict]) -> list[dict]:
        """One-hour candles made from the one-minute ones, as Bitunix would serve them."""
        hours: dict[int, list[dict]] = {}
        for row in sorted(minutes, key=lambda row: int(row["time"])):
            hours.setdefault(int(row["time"]) // 3_600_000 * 3_600_000, []).append(row)
        return [
            {"time": str(start), "open": rows[0]["open"], "close": rows[-1]["close"],
             "high": str(max(D(row["high"]) for row in rows)), "low": str(min(D(row["low"]) for row in rows))}
            for start, rows in hours.items()
        ]

    def kline_intervals(self) -> list[str]:
        """The interval of every candle request so far, in order."""
        return [params.get("interval") for path, params in self.requests if path == market_module.KLINE_PATH]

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


class FakeExchange:
    """Stands in for the signed half of fapi.bitunix.com: one futures account.

    It holds orders, positions, TP/SL orders and the position history, and
    answers the endpoints the live broker uses. Its answers are shaped like the
    real ones seen on the first live test (16 Nov 2026,
    tests/fixtures/bitunix/live_first_test.json) where those differ from the
    docs: a position's side is BUY or SELL, times are text, fees on positions
    are negative, the TP and the SL sent with an order come back as two
    separate TP/SL rows, each with the other price empty, and a closed
    position's realizedPNL is its whole Position PnL, both fees in it (the
    Close now test of trade 5, 16 Nov 2026). The funding is put in it too. Like Bitunix, it refuses a request whose signature is
    wrong, whose timestamp is more than a minute off, or whose JSON body has
    spaces in it. The signature is checked here from the docs' recipe, not with
    Kestrel's own `sign`, so a mistake there cannot hide.

    Its last prices are FakeBitunix's. Tests choose how orders fill, and what
    goes wrong:

    * `fill`: "full" (at once), "none" (the order waits), or a Decimal: that much fills at once.
    * `attach`: whether the TP and SL sent with an order end up on Bitunix.
    * `refuse[path] = (code, msg)`: the next request to that path is refused.
    * `drop` / `lose`: the next POST to that path times out after it was carried out / before it arrived.
    """

    API_KEY, SECRET = "test-api-key", "test-secret-key"
    FEE = D("0.0006")

    def __init__(self, market: FakeBitunix) -> None:
        self.market = market
        self.available = D("50")
        self.position_mode = "ONE_WAY"
        self.margin_modes: dict[str, str] = {}      # symbol -> CROSS or ISOLATION (CROSS when not set)
        self.leverages: dict[str, int] = {}         # symbol -> leverage (10 when not set)
        self.orders: dict[str, dict] = {}           # orderId -> order
        self.positions: dict[str, dict] = {}        # positionId -> position
        self.tpsl: dict[str, dict] = {}             # id -> pending TP/SL order
        self.history: list[dict] = []               # closed positions
        self.requests: list[tuple[str, str, dict]] = []   # (method, path, params or body), in order
        self.fill: str | D = "full"
        self.attach = True
        self.refuse: dict[str, tuple[int, str]] = {}
        self.drop: set[str] = set()
        self.lose: set[str] = set()
        self.unreachable = False                    # every request fails to connect
        self.clock = None                           # a Clock: the times Bitunix writes on positions
        self._next = 5000

    def _ms(self) -> int:
        moment = self.clock() if self.clock else datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
        return int(moment.timestamp() * 1000)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._answer), base_url=market_module.BASE_URL)

    def sent(self, path: str) -> list[dict]:
        """The params or bodies of every request made to this path."""
        return [data for _, asked, data in self.requests if asked == path]

    def _id(self) -> str:
        self._next += 1
        return str(self._next)

    def price(self, symbol: str) -> D:
        return D(self.market.prices[symbol])

    # ----- the requests --------------------------------------------------

    def _answer(self, request: httpx.Request) -> httpx.Response:
        import hashlib
        import time as clock
        from kestrel.brokers import bitunix as live

        if self.unreachable:
            raise httpx.ConnectError("unreachable", request=request)
        path = request.url.path
        params = dict(request.url.params)
        body = request.content.decode()
        self.requests.append((request.method, path, json.loads(body) if body else params))

        headers = request.headers
        if headers.get("api-key") != self.API_KEY:
            return self._error(10003, "api-key can't be empty")
        nonce, timestamp = headers.get("nonce", ""), headers.get("timestamp", "")
        if not nonce or len(nonce) >= 64:
            return self._error(10010, "Nonce's length must be less than 64")
        if not timestamp.isdigit() or abs(int(timestamp) - clock.time() * 1000) > 60_000:
            return self._error(10011, "The request timestamp must be within 60,000 ms of the server time.")
        query = "".join(f"{key}{params[key]}" for key in sorted(params))
        digest = hashlib.sha256((nonce + timestamp + self.API_KEY + query + body).encode()).hexdigest()
        if headers.get("sign") != hashlib.sha256((digest + self.SECRET).encode()).hexdigest():
            return self._error(10007, "Sign signature error")
        if body and body != json.dumps(json.loads(body), separators=(",", ":"), ensure_ascii=False):
            return self._error(10007, "Sign signature error")   # the body must be sent exactly as it was signed

        if path in self.refuse:
            return self._error(*self.refuse.pop(path))
        if path in self.lose:
            self.lose.discard(path)
            raise httpx.ReadTimeout("timed out", request=request)
        data = json.loads(body) if body else {}
        handlers = {
            live.ACCOUNT_PATH: self._account, live.POSITION_MODE_PATH: self._position_mode,
            live.LEVERAGE_MODE_PATH: self._leverage_mode, live.CHANGE_MARGIN_MODE_PATH: self._change_margin_mode,
            live.CHANGE_LEVERAGE_PATH: self._change_leverage, live.POSITIONS_PATH: self._pending_positions,
            live.HISTORY_PATH: self._history, live.PLACE_ORDER_PATH: self._place_order,
            live.ORDER_DETAIL_PATH: self._order_detail, live.CANCEL_ORDERS_PATH: self._cancel_orders,
            live.FLASH_CLOSE_PATH: self._flash_close, live.TPSL_PENDING_PATH: self._pending_tpsl,
            live.POSITION_TPSL_PATH: self._position_tpsl, live.TPSL_PATH: self._place_tpsl,
        }
        if path not in handlers:
            return httpx.Response(404, text="no such path")
        response = handlers[path](params if request.method == "GET" else data)
        if path in self.drop:
            self.drop.discard(path)
            raise httpx.ReadTimeout("timed out", request=request)   # it was carried out, but the answer is lost
        return response

    @staticmethod
    def _ok(data) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": data, "msg": "Success"})

    @staticmethod
    def _error(code: int, message: str) -> httpx.Response:
        return httpx.Response(200, json={"code": code, "data": None, "msg": message})

    def _account(self, params):
        margin = sum((D(position["margin"]) for position in self.positions.values()), D(0))
        return self._ok([{"marginCoin": "USDT", "available": str(self.available), "frozen": "0",
                          "margin": str(margin), "transfer": str(self.available), "positionMode": self.position_mode,
                          "crossUnrealizedPNL": "0", "isolationUnrealizedPNL": "0", "bonus": "0"}])

    def _position_mode(self, params):
        return self._ok({"positionMode": self.position_mode})

    def _leverage_mode(self, params):
        symbol = params["symbol"]
        return self._ok({"symbol": symbol, "marginCoin": "USDT", "leverage": self.leverages.get(symbol, 10),
                         "marginMode": self.margin_modes.get(symbol, "CROSS")})

    def _change_margin_mode(self, data):
        self.margin_modes[data["symbol"]] = data["marginMode"]
        return self._ok(data)

    def _change_leverage(self, data):
        self.leverages[data["symbol"]] = int(data["leverage"])
        return self._ok([data])

    def _pending_positions(self, params):
        rows = [position for position in self.positions.values()
                if params.get("symbol") in (None, position["symbol"])
                and params.get("positionId") in (None, position["positionId"])]
        return self._ok(rows)

    def _history(self, params):
        rows = [row for row in self.history
                if params.get("symbol") in (None, row["symbol"])
                and params.get("positionId") in (None, row["positionId"])
                and int(params.get("startTime", 0)) <= int(row["ctime"])]
        return self._ok({"positionList": rows, "total": len(rows)})

    def _place_order(self, data):
        if any(order["clientId"] == data.get("clientId") for order in self.orders.values()):
            return self._error(30042, "Client ID duplicate")
        if self.position_mode == "HEDGE" and data.get("tradeSide") != "OPEN":
            return self._error(10002, "Parameter Error")
        for field in ("symbol", "qty", "side", "orderType"):
            if field not in data:
                return self._error(10002, "Parameter Error")
        order = {
            "orderId": self._id(), "clientId": data.get("clientId"), "symbol": data["symbol"],
            "qty": data["qty"], "tradeQty": "0", "price": data.get("price"), "side": data["side"],
            "orderType": data["orderType"], "status": "NEW", "fee": "0", "leverage": self.leverages.get(data["symbol"], 10),
            "tpPrice": data.get("tpPrice"), "tpStopType": data.get("tpStopType"),
            "slPrice": data.get("slPrice"), "slStopType": data.get("slStopType"), "ctime": self._ms(),
            "mtime": self._ms(),
        }
        self.orders[order["orderId"]] = order
        if self.fill == "full":
            self.fill_order(order["orderId"])
        elif self.fill != "none":
            self.fill_order(order["orderId"], self.fill)
        return self._ok({"orderId": order["orderId"], "clientId": order["clientId"]})

    def _order_detail(self, params):
        for order in self.orders.values():
            if order["orderId"] == params.get("orderId") or (
                    "orderId" not in params and order["clientId"] == params.get("clientId")):
                return self._ok(dict(order))
        return self._error(20007, "Order not found, please try it later")

    def _cancel_orders(self, data):
        done = []
        for which in data["orderList"]:
            for order in self.orders.values():
                if order["orderId"] == which.get("orderId") or order["clientId"] == which.get("clientId"):
                    if order["status"] in ("NEW", "PART_FILLED"):
                        order["status"] = "CANCELED"
                        done.append({"orderId": order["orderId"], "clientId": order["clientId"]})
        return self._ok({"successList": done, "failureList": []})

    def _flash_close(self, data):
        if data["positionId"] not in self.positions:
            return self._error(30004, "Position not exist")
        position = self.positions[data["positionId"]]
        self.close_position(position["positionId"], self.price(position["symbol"]))
        return self._ok({"positionId": data["positionId"]})

    def _pending_tpsl(self, params):
        rows = [order for order in self.tpsl.values()
                if params.get("symbol") in (None, order["symbol"])
                and params.get("positionId") in (None, order["positionId"])]
        return self._ok(rows)

    def _position_tpsl(self, data):
        if data["positionId"] not in self.positions:
            return self._error(30004, "Position not exist")
        if any(order["positionId"] == data["positionId"] and order.get("whole") for order in self.tpsl.values()):
            return self._error(10002, "Parameter Error")   # a position has one position TP/SL order at most
        self._add_tpsl(data["symbol"], data["positionId"], data.get("tpPrice"), data.get("slPrice"), None, whole=True)
        return self._ok({"orderId": self._next})

    def _place_tpsl(self, data):
        if data["positionId"] not in self.positions:
            return self._error(30004, "Position not exist")
        self._add_tpsl(data["symbol"], data["positionId"], data.get("tpPrice"), data.get("slPrice"),
                       data.get("slQty") or data.get("tpQty"), whole=False)
        return self._ok({"orderId": self._next})

    # ----- what happens on the exchange, moved by the tests ---------------

    def _add_tpsl(self, symbol, position_id, tp, sl, qty, *, whole: bool) -> None:
        """A TP/SL order. One with both prices and no quantity is a position TP/SL (`whole`)."""
        order_id = self._id()
        self.tpsl[order_id] = {
            "id": order_id, "positionId": position_id, "symbol": symbol, "base": symbol.removesuffix("USDT"),
            "quote": "USDT", "tpPrice": tp, "tpStopType": "LAST_PRICE", "slPrice": sl, "slStopType": "MARK_PRICE",
            "tpOrderType": "MARKET" if tp else None, "tpOrderPrice": None,
            "slOrderType": "MARKET" if sl else None, "slOrderPrice": None,
            "tpQty": None if whole or tp is None else qty, "slQty": None if whole or sl is None else qty,
            "whole": whole,
        }

    def _attach(self, symbol, position_id, tp, sl, qty) -> None:
        """The TP and SL sent with an order, as Bitunix keeps them: two rows, one for each."""
        if tp:
            self._add_tpsl(symbol, position_id, tp, None, qty, whole=False)
        if sl:
            self._add_tpsl(symbol, position_id, None, sl, qty, whole=False)

    def fill_order(self, order_id: str, qty: D | None = None) -> None:
        """Fill a waiting order, all of what is left or `qty` of it, at its limit price (or the last price)."""
        order = self.orders[order_id]
        left = D(order["qty"]) - D(order["tradeQty"])
        qty = left if qty is None else min(D(qty), left)
        price = D(order["price"]) if order["price"] else self.price(order["symbol"])
        side = order["side"]                        # BUY or SELL, as the real API writes a position's side
        leverage = self.leverages.get(order["symbol"], 10)
        fee = qty * price * self.FEE
        order["tradeQty"] = str(D(order["tradeQty"]) + qty)
        order["fee"] = str(D(order["fee"]) - fee)   # written as a cost, like the position's fee
        order["status"] = "FILLED" if D(order["tradeQty"]) >= D(order["qty"]) else "PART_FILLED"
        position = next((p for p in self.positions.values() if p["symbol"] == order["symbol"] and p["side"] == side),
                        None)
        if position is None:
            position = {"positionId": self._id(), "symbol": order["symbol"], "qty": "0", "entryValue": "0",
                        "side": side, "positionMode": self.position_mode, "marginMode": "ISOLATION",
                        "leverage": leverage, "fee": "0", "funding": "0", "realizedPNL": "0", "margin": "0",
                        "unrealizedPNL": "0", "liqPrice": "0", "marginRate": "0", "avgOpenPrice": "0",
                        "ctime": str(self._ms()), "mtime": str(self._ms()), "subAccountId": "1"}
            self.positions[position["positionId"]] = position
        value = D(position["entryValue"]) + qty * price
        total = D(position["qty"]) + qty
        paid = D(position["fee"]) - fee             # negative: what the position has paid in fees so far
        position.update(qty=str(total), entryValue=str(value), avgOpenPrice=str(value / total),
                        margin=str(value / leverage), fee=str(paid), realizedPNL=str(paid),
                        liqPrice=str((value / total) * (1 - D(1) / leverage) if side == "BUY"
                                     else (value / total) * (1 + D(1) / leverage)))
        self.available -= qty * price / leverage + fee
        if self.attach:
            self._attach(order["symbol"], position["positionId"], order["tpPrice"], order["slPrice"], str(qty))

    def close_position(self, position_id: str, price: D, *, liquidated: bool = False, funding: D = D(0)) -> None:
        """The position closes at `price` (a TP or SL that triggered, a flash close, a liquidation)."""
        position = self.positions.pop(position_id)
        qty, entry = D(position["qty"]), D(position["avgOpenPrice"])
        sign = 1 if position["side"] == "BUY" else -1
        exit_fee = D(0) if liquidated else qty * price * self.FEE
        moved = -D(position["margin"]) if liquidated else (price - entry) * qty * sign
        paid = D(position["fee"]) - exit_fee        # negative: both fees
        realized = moved + paid + funding           # Bitunix's Position PnL
        self.history.append({
            "positionId": position_id, "symbol": position["symbol"], "maxQty": str(qty), "entryPrice": str(entry),
            "closePrice": str(price), "liqQty": str(qty) if liquidated else "0", "side": position["side"],
            "marginMode": "ISOLATION", "positionMode": position["positionMode"], "leverage": position["leverage"],
            "fee": str(paid), "funding": str(funding), "realizedPNL": str(realized),
            "liqPrice": position["liqPrice"], "ctime": position["ctime"], "mtime": str(self._ms()),
        })
        self.available += D(position["margin"]) + moved - exit_fee + funding
        self.tpsl = {key: order for key, order in self.tpsl.items() if order["positionId"] != position_id}

    def trigger(self, position_id: str, kind: str) -> None:
        """The position's TP or SL triggers, at its own price."""
        order = next(order for order in self.tpsl.values()
                     if order["positionId"] == position_id and order[f"{kind}Price"])
        self.close_position(position_id, D(order[f"{kind}Price"]))

    def position(self, symbol: str) -> dict:
        return next(position for position in self.positions.values() if position["symbol"] == symbol)

    def stop_losses(self, position_id: str) -> list[dict]:
        return [order for order in self.tpsl.values() if order["positionId"] == position_id and order["slPrice"]]


@pytest.fixture
def exchange(bitunix):
    return FakeExchange(bitunix)


_TELEGRAM_TAGS = {"b", "i", "u", "s", "code", "pre", "blockquote", "a"}
_TAG = re.compile(r'<(/?)([a-z-]+)((?: [a-z-]+(?:="[^"<>]*")?)*)>')
_ENTITY = re.compile(r"&(?:lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);")
_ANY_TAG = re.compile(r"<[^>]+>")


def check_telegram_html(text: str) -> None:
    """Fail the way Telegram would on text it cannot parse ("can't parse entities").

    Telegram's HTML is strict: only a few tags, each one closed in order, and
    every other "<" or "&" written as an entity. A link needs its href, and a
    quote may be "expandable"; no other tag takes anything. The real Telegram
    refuses a message that breaks this, so the fake one must not let it through.
    """
    open_tags = []
    for closing, name, attributes in _TAG.findall(text):
        assert name in _TELEGRAM_TAGS, f"Telegram does not know <{name}>: {text!r}"
        if not closing:
            if name == "a":
                assert attributes.startswith(' href="'), f"a link without its href: {text!r}"
            elif name == "blockquote":
                assert attributes in ("", " expandable"), f"<blockquote{attributes}>: {text!r}"
            else:
                assert attributes == "", f"<{name}{attributes}> takes nothing: {text!r}"
            open_tags.append(name)
        else:
            assert open_tags and open_tags.pop() == name, f"</{name}> closes nothing: {text!r}"
    assert not open_tags, f"<{open_tags[-1]}> is never closed: {text!r}"
    rest = _ENTITY.sub("", _TAG.sub("", text))
    assert "<" not in rest and "&" not in rest, f"a bare < or & in: {text!r}"


def shown_length(text: str) -> int:
    """How long Telegram counts a text: without its tags, entities read, in UTF-16 units."""
    return len(html.unescape(_ANY_TAG.sub("", text)).encode("utf-16-le")) // 2


class FakeTelegram(BaseSession):
    """Stands in for Telegram, so no test needs a bot token or the network.

    The control bot is given this instead of a real connection. It records
    every call the bot makes and keeps each message as the owner would see it
    now: its latest text (or caption), its buttons, and its picture if it is a
    photo. Like Telegram, it refuses text that is not valid Telegram HTML, a
    caption over 1024 characters, a text over 4096, and button data longer
    than 64 bytes. With `refuse_photos` set it refuses every photo, the way a
    failed upload would.
    """

    def __init__(self) -> None:
        super().__init__()
        self.calls: list = []                 # every Telegram method the bot called, in order
        self.messages: dict[int, dict] = {}   # message ID -> {"text", "buttons", "reply_to", "photo"}
        self.sent: list[int] = []             # IDs of the messages the bot sent and has not deleted, oldest first
        self.failures: list[Exception] = []   # each call raises the next one, until the list is empty
        self.refuse_photos = False
        self._next_id = 1000

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if self.failures:
            raise self.failures.pop(0)
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="Kestrel", username="kestrel_test_bot")
        if isinstance(method, (SendPhoto, EditMessageMedia)) and self.refuse_photos:
            raise TelegramBadRequest(method=method, message="Bad Request: IMAGE_PROCESS_FAILED")
        text, limit = self._text(method)
        if text is not None:
            check_telegram_html(text)
            assert shown_length(text) <= limit, f"too long for Telegram ({shown_length(text)} > {limit})"
        markup = getattr(method, "reply_markup", None)
        for row in self._buttons(markup):
            assert all(len(data.encode()) <= 64 for _, data in row), "button data over 64 bytes"
        if isinstance(method, AnswerCallbackQuery):
            assert len(method.text or "") <= 200, "a pop-up may be 200 characters at most"
        if isinstance(method, (SendMessage, SendDocument, SendPhoto)):
            self._next_id += 1
            reply = method.reply_parameters
            self.messages[self._next_id] = {
                "text": text or "",
                "buttons": self._buttons(markup),
                "reply_to": reply.message_id if reply else None,
                "photo": method.photo.data if isinstance(method, SendPhoto) else None,
            }
            self.sent.append(self._next_id)
            return self._message(self._next_id, method.chat_id)
        if isinstance(method, (EditMessageText, EditMessageCaption, EditMessageMedia, EditMessageReplyMarkup)):
            shown = self._shown(method)
            changed = {"buttons": self._buttons(markup)}
            if not isinstance(method, EditMessageReplyMarkup):
                changed["text"] = text
            if isinstance(method, EditMessageMedia):
                changed["photo"] = method.media.media.data
            elif isinstance(method, (EditMessageText, EditMessageCaption)):
                kind = "text" if isinstance(method, EditMessageText) else "caption"
                assert (shown["photo"] is None) == (kind == "text"), f"edited the {kind} of the wrong kind of message"
            if all(shown.get(key) == value for key, value in changed.items()):
                raise TelegramBadRequest(method=method, message="Bad Request: message is not modified")
            shown.update(changed)
            return self._message(method.message_id, method.chat_id)
        if isinstance(method, DeleteMessage):
            self._shown(method)
            del self.messages[method.message_id]
            self.sent.remove(method.message_id)
            return True
        return True

    @staticmethod
    def _text(method) -> tuple[str | None, int]:
        """The text a method sends or sets, and Telegram's limit for it."""
        if isinstance(method, (SendMessage, EditMessageText)):
            return method.text, 4096
        if isinstance(method, (SendPhoto, SendDocument, EditMessageCaption)):
            return method.caption or "", 1024
        if isinstance(method, EditMessageMedia):
            return method.media.caption or "", 1024
        return None, 0

    def _shown(self, method) -> dict:
        if method.message_id not in self.messages:
            raise TelegramBadRequest(method=method, message="Bad Request: message to edit not found")
        return self.messages[method.message_id]

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def close(self) -> None:
        pass

    @staticmethod
    def _message(message_id: int, chat_id: int) -> Message:
        return Message(message_id=message_id, date=datetime.now(timezone.utc),
                       chat=Chat(id=chat_id, type="private"))

    @staticmethod
    def _buttons(markup) -> list[list[tuple[str, str]]]:
        """The rows of buttons as (label, data) pairs. No markup means no buttons."""
        if markup is None:
            return []
        return [[(button.text, button.callback_data) for button in row] for row in markup.inline_keyboard]

    # What the tests ask about.

    def count(self, kind) -> int:
        return sum(1 for call in self.calls if isinstance(call, kind))

    @property
    def texts(self) -> list[str]:
        """The current text of every message the bot sent, oldest first."""
        return [self.messages[message_id]["text"] for message_id in self.sent]

    @property
    def last(self) -> str:
        return self.texts[-1]

    def labels(self, message_id: int) -> list[list[str]]:
        return [[label for label, _ in row] for row in self.messages[message_id]["buttons"]]

    def data(self, message_id: int, label: str) -> str:
        """What tapping the button with this label sends back to the bot."""
        for row in self.messages[message_id]["buttons"]:
            for text, data in row:
                if label in text:
                    return data
        raise AssertionError(f"no button {label!r} on message {message_id}: {self.labels(message_id)}")

    @property
    def alerts(self) -> list[str]:
        """The text of every answer to a button tap, pop-ups and quiet ones alike."""
        return [call.text or "" for call in self.calls if isinstance(call, AnswerCallbackQuery)]

    @property
    def documents(self) -> list[tuple[str, str]]:
        """Each file the bot sent, as (file name, contents)."""
        return [(call.document.filename, call.document.data.decode("utf-8-sig"))
                for call in self.calls if isinstance(call, SendDocument)]


@pytest.fixture(autouse=True)
def no_waiting_between_retries(monkeypatch):
    from kestrel.brokers import bitunix as live

    monkeypatch.setattr(market_module, "RETRY_WAIT_SEC", 0)
    for name in ("RETRY_WAIT_SEC", "FILL_WAIT_SEC", "FIND_WAIT_SEC"):
        monkeypatch.setattr(live, name, 0)
