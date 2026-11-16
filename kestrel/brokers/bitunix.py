"""The live broker: real orders on Bitunix USDT perpetual futures.

Every order this file sends is real money. Bitunix has no testnet. The bot
only uses this broker for new trades once both switches are on:
LIVE_ENABLED=true in `.env`, and /live confirm in the bot (BUILD_BRIEF.md,
section 9). A restart always comes back in paper mode, but this broker goes
on watching the live trades that are still open.

How a trade is placed (`open`):

1. Bitunix must not already hold a position on the pair. One that Kestrel
   did not open would be mixed into this one.
2. The pair is set to isolated margin and to the plan's leverage, when it is
   not set so already.
3. The position mode (one-way or hedge) decides whether `tradeSide` is sent.
4. The trade is saved *before* the order goes out, with a clientId made from
   the signal ID and the trade ID. The order carries its TP and SL: a market
   order for a market entry, a limit order for a price the owner typed.
5. If the answer is lost (a timeout), Bitunix is asked for the order by that
   clientId. The order is never sent a second time.
6. As soon as anything has filled, the TP and SL on Bitunix are checked. A
   missing stop loss is placed on the position. If that fails too, the owner
   is alerted and the position is closed at market (SL_FAIL_ACTION=close):
   a live position must never exist without a stop loss on the exchange.

The watcher (`check`, every POLL_SEC seconds while a live trade is active)
follows each trade:

* A limit order that fills, fills in part, or runs out of time
  (LIMIT_TTL_MIN). When it runs out it is cancelled, and a part that filled
  stays open with a stop loss for exactly that part.
* A position that closed on Bitunix (TP, SL, liquidation, or by hand in the
  app). Its result comes from Bitunix's position history: the fill and exit
  prices, the fees and the funding are Bitunix's own numbers.
* After a restart, its first pass checks every live trade against Bitunix,
  the stop loss included, and tells the owner what it found.

The endpoints are described at https://www.bitunix.com/api-docs/futures/ and
were read for this file in November 2026.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape as _escape
from typing import Any

import httpx

from ..market import BASE_URL, MarketError
from ..models import (
    Book,
    Direction,
    EntryKind,
    ExitReason,
    Trade,
    TradePlan,
    TradeStatus,
    plain,
    plan_record,
    signed,
)
from ..risk import liquidation_price, money, side
from ..store import utcnow
from .base import BrokerError

log = logging.getLogger(__name__)

# Signed endpoints. GET reads, POST changes something.
ACCOUNT_PATH = "/api/v1/futures/account"                                  # GET
POSITION_MODE_PATH = "/api/v1/futures/account/position_mode"              # GET
LEVERAGE_MODE_PATH = "/api/v1/futures/account/get_leverage_margin_mode"   # GET
CHANGE_MARGIN_MODE_PATH = "/api/v1/futures/account/change_margin_mode"    # POST
CHANGE_LEVERAGE_PATH = "/api/v1/futures/account/change_leverage"          # POST
POSITIONS_PATH = "/api/v1/futures/position/get_pending_positions"         # GET
HISTORY_PATH = "/api/v1/futures/position/get_history_positions"           # GET
PLACE_ORDER_PATH = "/api/v1/futures/trade/place_order"                    # POST
ORDER_DETAIL_PATH = "/api/v1/futures/trade/get_order_detail"              # GET
CANCEL_ORDERS_PATH = "/api/v1/futures/trade/cancel_orders"                # POST
FLASH_CLOSE_PATH = "/api/v1/futures/trade/flash_close_position"           # POST
TPSL_PENDING_PATH = "/api/v1/futures/tpsl/get_pending_orders"             # GET
POSITION_TPSL_PATH = "/api/v1/futures/tpsl/position/place_order"          # POST
TPSL_PATH = "/api/v1/futures/tpsl/place_order"                            # POST

MARGIN_COIN = "USDT"
POLL_SEC = 5              # seconds between two looks at the live trades
FILL_TRIES = 6            # looks at a fresh market order before the watcher takes over
FILL_WAIT_SEC = 1.0
FIND_TRIES = 3            # looks for an order whose answer was lost, by its clientId
FIND_WAIT_SEC = 2.0
ATTEMPTS = 3              # tries for a read before giving up
RETRY_WAIT_SEC = 0.5
MARKET_PATIENCE = timedelta(minutes=1)    # a market order not filled by then is cancelled
UNSENT_PATIENCE = timedelta(minutes=1)    # a saved order Bitunix has never heard of by then was never sent
HISTORY_PATIENCE = timedelta(minutes=3)   # a closed position missing from the history this long is reported
NEAR = Decimal("0.9")     # a close at least this far toward the TP (or the SL) counts as the TP (or the SL)
SL_STOP_TYPE = "MARK_PRICE"   # the stop loss follows the mark price, as Bitunix's liquidation does
TP_STOP_TYPE = "LAST_PRICE"   # the take profit follows the last price, as the chart and the signal do

WORKING = ("INIT", "NEW", "PART_FILLED")   # an order that may still fill

# Bitunix error codes worth a plain explanation. The full list:
# https://www.bitunix.com/api-docs/futures/ErrorCode/error_code.html
ORDER_NOT_FOUND = 20007
POSITION_GONE = 30004
EXPLAIN = {
    403: "the API key does not allow this; it needs the Trade permission",
    10003: "BITUNIX_API_KEY is empty",
    10004: "this server's IP address is not on the API key's IP list on Bitunix",
    10005: "too many requests for a moment",
    10006: "too many requests for a moment",
    10007: "the signature was refused: check BITUNIX_API_KEY and BITUNIX_SECRET_KEY in .env",
    10011: "the server's clock is more than a minute off",
    20003: "the futures account does not have enough free USDT",
    20011: "this account is not allowed to trade",
    30040: "futures trading is blocked on this account",
}


def escape(text: str) -> str:
    """Text made safe for a Telegram HTML message. Quotes may stay as they are there."""
    return _escape(text, quote=False)


class BitunixError(MarketError):
    """Bitunix refused a signed request, or could not be reached. The message is fit to show the owner."""


class Unanswered(BitunixError):
    """A request that changes something went out, but no answer came back.

    It may or may not have reached Bitunix, so it is never simply sent again.
    """


# --------------------------------------------------------------------------
# Signing (api-docs: common/sign)
# --------------------------------------------------------------------------

def sign(nonce: str, timestamp: str, api_key: str, query: str, body: str, secret_key: str) -> str:
    """Bitunix's signature: SHA-256 twice, written as lowercase hex.

        digest = SHA256(nonce + timestamp + apiKey + queryParams + body)
        sign   = SHA256(digest + secretKey)
    """
    digest = hashlib.sha256((nonce + timestamp + api_key + query + body).encode()).hexdigest()
    return hashlib.sha256((digest + secret_key).encode()).hexdigest()


def query_text(params: Mapping[str, str]) -> str:
    """The query as Bitunix signs it: sorted by key, each key followed by its value, no separators."""
    return "".join(f"{key}{params[key]}" for key in sorted(params))


def body_text(payload: Mapping[str, Any]) -> str:
    """The JSON body exactly as it is sent and signed: compact, without spaces."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def explain(code: Any, message: Any) -> str:
    """Bitunix's refusal in words, with its own message and code."""
    text = f"Bitunix said: {message} (code {code})"
    try:
        why = EXPLAIN.get(int(code))
    except (TypeError, ValueError):
        why = None
    return f"{text}: {why}" if why else text


class BitunixClient:
    """Signed requests to Bitunix futures. One is opened at startup and kept open.

    The keys are never logged or shown. A read (GET) is tried again after a
    failed connection; a request that changes something (POST) never is,
    because it may have arrived: `Unanswered` says so, and the caller looks
    the result up instead.
    """

    def __init__(self, api_key: str, secret_key: str, client: httpx.AsyncClient | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        if not api_key or not secret_key:
            raise ValueError("both Bitunix keys are needed")
        self._key = api_key
        self._secret = secret_key
        self._clock = clock   # seconds since 1970; tests pass in their own
        self._client = client or httpx.AsyncClient(
            base_url=BASE_URL, timeout=httpx.Timeout(10, connect=5), headers={"User-Agent": "kestrel"})

    def __repr__(self) -> str:
        return "BitunixClient(keys hidden)"

    async def close(self) -> None:
        await self._client.aclose()

    def _headers(self, query: str, body: str) -> dict[str, str]:
        nonce = secrets.token_hex(16)                       # 32 characters; Bitunix wants fewer than 64
        timestamp = str(int(self._clock() * 1000))          # milliseconds, as the header description says
        return {
            "api-key": self._key,
            "nonce": nonce,
            "timestamp": timestamp,
            "sign": sign(nonce, timestamp, self._key, query, body, self._secret),
            "language": "en-US",
            "Content-Type": "application/json",
        }

    async def get(self, path: str, **params: Any) -> Any:
        """A signed read. Returns the `data` part of the answer."""
        values = {key: str(value) for key, value in sorted(params.items()) if value is not None}
        problem = ""
        for attempt in range(ATTEMPTS):
            if attempt:
                await asyncio.sleep(RETRY_WAIT_SEC)
            try:
                response = await self._client.get(path, params=values, headers=self._headers(query_text(values), ""))
            except httpx.TransportError as error:
                problem = f"{type(error).__name__}: {error}"
                continue
            if response.status_code >= 500:
                problem = f"HTTP {response.status_code}"
                continue
            return self._data(path, response)
        raise BitunixError(f"Bitunix could not be reached after {ATTEMPTS} tries ({problem})")

    async def post(self, path: str, payload: Mapping[str, Any]) -> Any:
        """A signed change, sent once. Returns the `data` part of the answer."""
        body = body_text(payload)
        try:
            response = await self._client.post(path, content=body.encode(), headers=self._headers("", body))
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
            # No connection was made, so the request never left: nothing happened on Bitunix.
            raise BitunixError(f"Bitunix could not be reached ({type(error).__name__}: {error})") from None
        except httpx.TransportError as error:
            raise Unanswered(f"Bitunix did not answer ({type(error).__name__}: {error})") from None
        if response.status_code >= 500:
            raise Unanswered(f"Bitunix answered HTTP {response.status_code}")
        return self._data(path, response)

    @staticmethod
    def _data(path: str, response: httpx.Response) -> Any:
        if response.status_code != 200:
            raise BitunixError(f"Bitunix answered HTTP {response.status_code} for {path}")
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise BitunixError(f"Bitunix sent an unreadable answer for {path}")
        code = payload.get("code")
        if code != 0:
            try:
                number = int(code)
            except (TypeError, ValueError):
                number = None
            raise BitunixError(explain(code, payload.get("msg")), code=number)
        return payload.get("data")


# --------------------------------------------------------------------------
# What Bitunix says, read into plain values
# --------------------------------------------------------------------------

def _dec(value: Any, default: Decimal = Decimal(0)) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return default
    return number if number.is_finite() else default


def _time(value: Any) -> datetime | None:
    """A Bitunix time (milliseconds since 1970) as a UTC datetime."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


@dataclass(frozen=True)
class Wallet:
    """The futures account, as Bitunix reports it, in USDT."""

    available: Decimal     # free: what a new trade may use
    frozen: Decimal        # held by orders that wait
    margin: Decimal        # held by open positions
    unrealized: Decimal    # the open positions' result so far
    position_mode: str     # ONE_WAY or HEDGE

    @property
    def total(self) -> Decimal:
        """Everything in the futures account, not counting the open positions' result so far."""
        return self.available + self.frozen + self.margin


@dataclass(frozen=True)
class Position:
    """One open position on Bitunix."""

    id: str
    symbol: str
    side: str                       # LONG or SHORT, whichever way Bitunix wrote it (side_name)
    qty: Decimal
    entry: Decimal                  # average open price
    margin: Decimal
    liquidation: Decimal | None     # None when Bitunix gives none (it says 0 when the risk is low)
    opened_at: datetime | None


# The docs write a position's side as LONG or SHORT, but the real API answers BUY
# or SELL (seen on the first live test, 16 Nov 2026, in hedge mode). Both are
# read the same way, for positions and for the position history alike.
_SIDE_NAMES = {"LONG": "LONG", "BUY": "LONG", "SHORT": "SHORT", "SELL": "SHORT"}


def side_name(value: Any) -> str:
    """A side as Bitunix wrote it on a position or a history row, read as LONG or SHORT."""
    text = str(value or "").strip().upper()
    return _SIDE_NAMES.get(text, text)


def _position(row: Mapping[str, Any]) -> Position:
    liquidation = _dec(row.get("liqPrice"))
    return Position(
        id=str(row.get("positionId") or ""),
        symbol=str(row.get("symbol") or ""),
        side=side_name(row.get("side")),
        qty=_dec(row.get("qty")),
        entry=_dec(row.get("avgOpenPrice")),
        margin=_dec(row.get("margin")),
        liquidation=liquidation if liquidation > 0 else None,
        opened_at=_time(row.get("ctime")),
    )


def _side(direction: Direction) -> str:
    return "LONG" if direction is Direction.LONG else "SHORT"


def covers(orders: Iterable[Mapping[str, Any]], kind: str, qty: Decimal) -> bool:
    """Whether Bitunix's TP/SL orders hold a stop loss (`kind` "sl") or take profit ("tp") for all of `qty`.

    An order without a quantity for it is a position TP/SL order, which
    closes whatever the position holds when it triggers: it covers it all.
    """
    total = Decimal(0)
    for order in orders:
        if _dec(order.get(f"{kind}Price")) <= 0:
            continue
        amount = _dec(order.get(f"{kind}Qty"))
        if amount <= 0:
            return True
        total += amount
    return total >= qty


def _working(order: Mapping[str, Any]) -> bool:
    """Whether an order may still fill. One that has filled its whole quantity is done, whatever its status says."""
    qty, filled = _dec(order.get("qty")), _dec(order.get("tradeQty"))
    return str(order.get("status") or "").upper() in WORKING and not (qty > 0 and filled >= qty)


def _rows(data: Any, key: str) -> list[dict]:
    """The list in an answer: `data` itself, or `data[key]`."""
    if isinstance(data, Mapping):
        data = data.get(key)
    return [row for row in data or [] if isinstance(row, Mapping)]


# --------------------------------------------------------------------------
# The broker
# --------------------------------------------------------------------------

class LiveBroker:
    mode = "live"

    def __init__(self, store, market, client: BitunixClient, clock: Callable[[], datetime] = utcnow) -> None:
        self._store = store
        self._market = market
        self._client = client
        self._now = clock
        self._lock = asyncio.Lock()          # one thing at a time touches the live trades
        self._task: asyncio.Task | None = None
        # Kept in memory, so a restart checks everything again:
        self._secured: dict[int, Decimal] = {}    # trade ID -> the quantity whose stop loss was seen on Bitunix
        self._closing: set[int] = set()           # trades Kestrel itself closed: they ended "by you"
        self._cancelling: set[int] = set()        # orders the owner cancelled that Bitunix has not confirmed yet
        self._strangers: set[str] = set()         # Bitunix positions Kestrel did not open, already reported
        self._missing: dict[int, datetime] = {}   # closed positions not in Bitunix's history yet, since when
        self._alerted: set[tuple[str, int]] = set()   # (what, trade ID) the owner was already told about
        # Called with a trade each time one fills, closes or is cancelled, like the paper broker's.
        self.listeners: list[Callable[[Trade], Awaitable[None]]] = []
        # Called with a message for the owner when something needs their eyes now (HTML).
        self.alerts: list[Callable[[str], Awaitable[None]]] = []

    # ----------------------------------------------------------------------
    # The broker interface
    # ----------------------------------------------------------------------

    async def wallet(self) -> Wallet:
        """The futures account. Raises BitunixError if Bitunix does not answer or refuses the key."""
        data = await self._client.get(ACCOUNT_PATH, marginCoin=MARGIN_COIN)
        row = data[0] if isinstance(data, list) and data else data
        if not isinstance(row, Mapping):
            raise BitunixError("Bitunix sent no futures account")
        mode = str(row.get("positionMode") or "") or await self.position_mode()
        return Wallet(available=_dec(row.get("available")), frozen=_dec(row.get("frozen")),
                      margin=_dec(row.get("margin")),
                      unrealized=_dec(row.get("isolationUnrealizedPNL")) + _dec(row.get("crossUnrealizedPNL")),
                      position_mode=mode.upper())

    async def balance(self) -> Decimal:
        """Free USDT in the futures account. Raises BitunixError (a MarketError) when it cannot be read."""
        return (await self.wallet()).available

    async def position_mode(self) -> str:
        data = await self._client.get(POSITION_MODE_PATH)
        return str((data or {}).get("positionMode") or "").upper()

    async def bitunix_positions(self, symbol: str | None = None) -> list[Position]:
        """Every open position on Bitunix, or those on one pair, Kestrel's or not."""
        return [_position(row) for row in _rows(await self._client.get(POSITIONS_PATH, symbol=symbol), "positionList")]

    async def positions(self, book: Book = Book.OWNER) -> list[Trade]:
        """The owner's live trades that are still running, as Kestrel keeps them."""
        return await self._store.active_trades(mode=self.mode, book=book)

    async def open(self, plan: TradePlan, signal_id: int | None = None) -> Trade:
        """Place a real order for this plan, with its TP and SL attached.

        Raises BrokerError when nothing was placed. Once Bitunix has the
        order, this never raises: a trade that is still waiting to fill comes
        back pending, and the watcher follows it.
        """
        if plan.quantity <= 0:
            raise BrokerError(f"The quantity for {plan.pair} is zero.")
        async with self._lock:
            try:
                return await self._open(plan, signal_id)
            except BitunixError as error:   # raised before the order went out: nothing was placed
                raise BrokerError(str(error)) from None

    async def close(self, pair: str) -> Trade | None:
        """Close the live position on this pair at market, or cancel its waiting order.

        Returns the trade as it stands afterwards: closed or cancelled, or
        still open while Bitunix has not confirmed the close yet (the watcher
        reports it then). A limit order that had filled in part stays open
        for that part, with its stop loss. None if nothing is running there.
        """
        async with self._lock:
            trades = [trade for trade in await self.positions() if trade.pair == pair]
            if not trades:
                return None
            trade = before = trades[0]
            try:
                if trade.status is TradeStatus.PENDING:
                    self._cancelling.add(trade.id)   # kept until Bitunix confirms, so the watcher tries again
                    trade = await self._follow_order(trade)
                else:
                    position = await self._find_position(trade)
                    if position is not None:
                        await self._flash_close(trade, position.id)
                    for attempt in range(FILL_TRIES):   # Bitunix's history can lag a moment
                        trade = await self._follow_position(trade)
                        if trade.status is not TradeStatus.OPEN:
                            break
                        await asyncio.sleep(FILL_WAIT_SEC)
            except BitunixError as error:
                raise BrokerError(str(error)) from None
            if trade.status is not before.status:
                await self._record(trade)
        if trade.status is not before.status:
            await self._tell(trade)
        return trade

    # ----------------------------------------------------------------------
    # Placing an order
    # ----------------------------------------------------------------------

    async def _open(self, plan: TradePlan, signal_id: int | None) -> Trade:
        pair = plan.pair
        if [position for position in await self.bitunix_positions(pair) if position.qty > 0]:
            raise BrokerError(f"Bitunix already holds a position on {pair} that Kestrel did not open. "
                              "Close it in the Bitunix app first, or leave this trade.")
        await self._prepare(pair, plan.leverage)
        hedge = await self.position_mode() == "HEDGE"

        now = self._now()
        is_limit = plan.entry_kind is EntryKind.PRICE
        patience = timedelta(minutes=self._store.settings["LIMIT_TTL_MIN"]) if is_limit else MARKET_PATIENCE
        trade = await self._store.add_trade(Trade(
            id=0, signal_id=signal_id, book=Book.OWNER, mode=self.mode, status=TradeStatus.PENDING,
            pair=pair, direction=plan.direction, leverage=plan.leverage, quantity=plan.quantity,
            entry_kind=plan.entry_kind, limit_price=plan.entry_price if is_limit else None,
            take_profit=plan.take_profit, stop_loss=plan.stop_loss, mmr=plan.mmr, margin=plan.margin,
            created_at=now, checked_at=now, expires_at=now + patience, plan=plan_record(plan),
        ))
        # Saved before it is sent: if the answer is lost, or the bot stops right
        # now, the order can still be found by this name.
        trade = replace(trade, client_id=f"k{signal_id or 0}t{trade.id}")
        await self._store.save_trade(trade)

        try:
            answer = await self._client.post(PLACE_ORDER_PATH, self._order(plan, trade.client_id, hedge))
            order_id = str((answer or {}).get("orderId") or "")
        except Unanswered as error:
            log.warning("No answer to the %s order (trade %d): %s. Looking it up by its clientId.",
                        pair, trade.id, error)
            order = await self._find(trade.client_id)
            if order is None:
                await self._forget(trade, f"Bitunix did not answer ({error}) and shows no such order")
                raise BrokerError("Bitunix did not answer, and it shows no order for this trade, so nothing "
                                  "was placed. Check the Bitunix app to be sure, then try again.") from None
            order_id = str(order.get("orderId") or "")
        except BitunixError as error:
            await self._forget(trade, str(error))
            raise BrokerError(f"Bitunix refused the order. {error}") from None

        trade = replace(trade, order_id=order_id or None)
        await self._store.save_trade(trade)
        log.info("Live order sent: %s %s %s (trade %d, clientId %s, orderId %s)", pair,
                 plan.direction.value, plain(plan.quantity), trade.id, trade.client_id, order_id or "?")
        await self._store.log_event("order_sent", f"Live order sent: {pair} {plan.direction.value} "
                                    f"{plain(plan.quantity)}", signal_id=signal_id,
                                    data={"trade_id": trade.id, "client_id": trade.client_id, "order_id": order_id})

        # From here on Bitunix has the order. A failure now never means "not placed".
        for attempt in range(1 if is_limit else FILL_TRIES):
            if attempt:
                await asyncio.sleep(FILL_WAIT_SEC)
            try:
                trade = await self._follow_order(trade)
            except BitunixError as error:
                log.warning("Could not follow the new %s order yet (trade %d): %s", pair, trade.id, error)
                break
            if trade.status is not TradeStatus.PENDING:
                break
        if trade.status is not TradeStatus.PENDING:
            await self._record(trade)
        if trade.status is TradeStatus.CANCELLED:
            raise BrokerError("Bitunix cancelled the order without filling any of it. Nothing was traded.")
        return trade

    async def _prepare(self, pair: str, leverage: int) -> None:
        """Isolated margin and the plan's leverage on this pair, changed only when they differ."""
        data = await self._client.get(LEVERAGE_MODE_PATH, symbol=pair, marginCoin=MARGIN_COIN) or {}
        if str(data.get("marginMode") or "").upper() != "ISOLATION":
            await self._client.post(CHANGE_MARGIN_MODE_PATH,
                                    {"marginMode": "ISOLATION", "symbol": pair, "marginCoin": MARGIN_COIN})
            log.info("Set %s to isolated margin", pair)
        if _dec(data.get("leverage")) != leverage:
            await self._client.post(CHANGE_LEVERAGE_PATH,
                                    {"symbol": pair, "leverage": leverage, "marginCoin": MARGIN_COIN})
            log.info("Set %s leverage to %dx", pair, leverage)

    @staticmethod
    def _order(plan: TradePlan, client_id: str, hedge: bool) -> dict[str, Any]:
        """The place_order body: the order with its TP and SL attached."""
        order: dict[str, Any] = {
            "symbol": plan.pair,
            "qty": plain(plan.quantity),
            "side": "BUY" if plan.direction is Direction.LONG else "SELL",
        }
        if hedge:
            order["tradeSide"] = "OPEN"   # only sent in hedge mode, as the docs say
        if plan.entry_kind is EntryKind.PRICE:
            order |= {"orderType": "LIMIT", "price": plain(plan.entry_price), "effect": "GTC"}
        else:
            order["orderType"] = "MARKET"
        return order | {
            "clientId": client_id,
            "tpPrice": plain(plan.take_profit), "tpStopType": TP_STOP_TYPE, "tpOrderType": "MARKET",
            "slPrice": plain(plan.stop_loss), "slStopType": SL_STOP_TYPE, "slOrderType": "MARKET",
        }

    async def _find(self, client_id: str) -> dict | None:
        """An order whose answer was lost, looked up by its clientId. None when Bitunix has never heard of it."""
        for attempt in range(FIND_TRIES):
            if attempt:
                await asyncio.sleep(FIND_WAIT_SEC)
            try:
                order = await self._client.get(ORDER_DETAIL_PATH, clientId=client_id)
            except BitunixError as error:
                if error.code != ORDER_NOT_FOUND:
                    log.warning("Could not look up order %s: %s", client_id, error)
                continue
            if isinstance(order, Mapping) and order:
                return dict(order)
        return None

    async def _forget(self, trade: Trade, why: str) -> None:
        """An order that never reached Bitunix: the trade is removed, and the event log keeps why."""
        await self._store.delete_trade(trade.id)
        log.warning("Live order not placed: %s %s (trade %d): %s", trade.pair, trade.direction.value, trade.id, why)
        await self._store.log_event("order_refused", f"Live order not placed: {trade.pair} "
                                    f"{trade.direction.value}: {why}", signal_id=trade.signal_id,
                                    data={"client_id": trade.client_id})

    # ----------------------------------------------------------------------
    # Following an order and a position
    # ----------------------------------------------------------------------

    async def _order_detail(self, trade: Trade) -> dict | None:
        params = {"orderId": trade.order_id} if trade.order_id else {"clientId": trade.client_id}
        try:
            order = await self._client.get(ORDER_DETAIL_PATH, **params)
        except BitunixError as error:
            if error.code == ORDER_NOT_FOUND:
                return None
            raise
        return dict(order) if isinstance(order, Mapping) and order else None

    async def _follow_order(self, trade: Trade, positions: list[Position] | None = None) -> Trade:
        """A trade whose order may still be working: read the order and move the trade on.

        A part that has filled gets its stop loss checked at once, even while
        the rest of the order still waits. When the order's time is up it is
        cancelled, and what filled stays open.
        """
        now = self._now()
        order = await self._order_detail(trade)
        if order is None:
            if trade.order_id is None and now - trade.created_at >= UNSENT_PATIENCE:
                # Saved, but the bot stopped before the order went out (or Bitunix never got it).
                return await self._save(replace(trade, status=TradeStatus.CANCELLED, closed_at=now, checked_at=now))
            return await self._save(replace(trade, checked_at=now))
        if trade.order_id is None and order.get("orderId"):
            trade = replace(trade, order_id=str(order["orderId"]))
        working = _working(order)
        due = trade.id in self._cancelling or (trade.expires_at is not None and now >= trade.expires_at)
        if working and due:
            await self._cancel_order(trade)
            order = await self._order_detail(trade) or order
            working = _working(order)
            if working:   # Bitunix has not finished cancelling: the next look tries again
                log.info("The %s order (trade %d) is not cancelled yet", trade.pair, trade.id)
        if not working:
            self._cancelling.discard(trade.id)

        filled = _dec(order.get("tradeQty"))
        if filled <= 0:
            if working:
                return await self._save(replace(trade, checked_at=now))
            return await self._save(replace(trade, status=TradeStatus.CANCELLED, closed_at=now, checked_at=now))

        position = await self._find_position(trade, positions)
        if position is None:   # Bitunix has not shown the position yet: look again next time
            log.info("The %s order (trade %d) has filled %s, but Bitunix shows no position yet",
                     trade.pair, trade.id, plain(filled))
            return await self._save(replace(trade, checked_at=now))
        trade = replace(trade, position_id=position.id)
        if not working:   # done filling: the trade is the position now
            trade = replace(
                trade, status=TradeStatus.OPEN, quantity=position.qty, expires_at=None, fill_price=position.entry,
                opened_at=position.opened_at or now, margin=money(position.margin) if position.margin else trade.margin,
                entry_fee=money(abs(_dec(order.get("fee")))),
                liquidation_price=position.liquidation or liquidation_price(
                    position.entry, trade.leverage, trade.mmr, trade.direction),
            )
        trade = await self._save(replace(trade, checked_at=now))
        return await self._secure(trade, position)

    async def _follow_position(self, trade: Trade, positions: list[Position] | None = None) -> Trade:
        """An open trade: still open on Bitunix (its stop loss checked), or closed there (its result read)."""
        now = self._now()
        position = await self._find_position(trade, positions)
        if position is not None:
            if trade.position_id is None:
                trade = replace(trade, position_id=position.id)
            trade = await self._save(replace(trade, checked_at=now))
            return await self._secure(trade, position)
        return await self._finish(trade)

    async def _find_position(self, trade: Trade, positions: list[Position] | None = None) -> Position | None:
        """This trade's position on Bitunix: by its ID once known, before that by pair and side."""
        rows = positions if positions is not None else await self.bitunix_positions(trade.pair)
        for position in rows:
            if trade.position_id and position.id == trade.position_id and position.qty > 0:
                return position
        if trade.position_id:
            return None
        for position in rows:
            if position.symbol == trade.pair and position.side == _side(trade.direction) and position.qty > 0:
                return position
        return None

    async def _finish(self, trade: Trade) -> Trade:
        """The position is no longer open on Bitunix: read how it ended from Bitunix's history."""
        now = self._now()
        row = await self._history(trade)
        if row is None:
            since = self._missing.setdefault(trade.id, now)
            if now - since >= HISTORY_PATIENCE:
                await self._alert_once("history", trade, (
                    f"⚠️ {trade.pair} {trade.direction.value} is no longer open on Bitunix, but Bitunix's history "
                    "does not show its result yet. Kestrel keeps asking."))
            return await self._save(replace(trade, checked_at=now))
        self._missing.pop(trade.id, None)
        total_fee = abs(_dec(row.get("fee")))
        entry_fee = trade.entry_fee if trade.entry_fee is not None else Decimal(0)
        exit_price = _dec(row.get("closePrice")) or None
        # Bitunix's own figures, kept in the log: they show whether its realised PnL holds the funding too.
        log.info("Bitunix's result for %s (trade %d): realizedPNL %s, fee %s, funding %s", trade.pair, trade.id,
                 row.get("realizedPNL"), row.get("fee"), row.get("funding"))
        done = replace(
            trade, status=TradeStatus.CLOSED, checked_at=now,
            closed_at=_time(row.get("mtime")) or now,
            fill_price=trade.fill_price or _dec(row.get("entryPrice")) or None,
            exit_price=exit_price, entry_fee=money(entry_fee),
            exit_fee=money(max(Decimal(0), total_fee - entry_fee)),
            exit_reason=self._exit_reason(trade, row, exit_price),
            # The result is Bitunix's realised PnL as it stands: its own Position PnL, with both fees already
            # in it, although the docs say it leaves them out. Trade 5 of the first live test showed it
            # (16 Nov 2026): -0.037486 = (0.9437 - 0.9613) x 2 minus both fees. Nothing is taken off again.
            # The funding is taken to be in it as well; trade 5 had none, so that is not proven yet.
            pnl=money(_dec(row.get("realizedPNL"))),
        )
        if done.opened_at is None:
            done = replace(done, opened_at=_time(row.get("ctime")) or trade.created_at)
        self._closing.discard(trade.id)
        self._secured.pop(trade.id, None)
        return await self._save(done)

    async def _history(self, trade: Trade) -> dict | None:
        """Bitunix's record of this trade's closed position, or None if it is not there (yet)."""
        start = _ms(trade.created_at - timedelta(minutes=1))
        if trade.position_id:
            data = await self._client.get(HISTORY_PATH, symbol=trade.pair, positionId=trade.position_id)
        else:
            data = await self._client.get(HISTORY_PATH, symbol=trade.pair, startTime=start)
        rows = _rows(data, "positionList")
        if trade.position_id:
            rows = [row for row in rows if str(row.get("positionId")) == trade.position_id]
        else:
            rows = [row for row in rows if side_name(row.get("side")) == _side(trade.direction)
                    and int(_dec(row.get("ctime"))) >= start]
        return max(rows, key=lambda row: int(_dec(row.get("mtime")))) if rows else None

    def _exit_reason(self, trade: Trade, row: Mapping, exit_price: Decimal | None) -> ExitReason:
        """How the position ended. Bitunix does not say, so it is read from the close price."""
        if _dec(row.get("liqQty")) > 0:
            return ExitReason.LIQUIDATION
        if trade.id in self._closing or exit_price is None or not trade.fill_price:
            return ExitReason.MANUAL
        sign = side(trade.direction)
        moved = (exit_price - trade.fill_price) * sign
        to_tp = (trade.take_profit - trade.fill_price) * sign
        to_sl = (trade.fill_price - trade.stop_loss) * sign
        if to_tp > 0 and moved >= to_tp * NEAR:
            return ExitReason.TP
        if to_sl > 0 and -moved >= to_sl * NEAR:
            return ExitReason.SL
        return ExitReason.MANUAL   # closed in the Bitunix app, somewhere between the two

    # ----------------------------------------------------------------------
    # The stop loss on Bitunix
    # ----------------------------------------------------------------------

    async def _secure(self, trade: Trade, position: Position) -> Trade:
        """Make sure Bitunix holds a stop loss for the whole position. The core safety rule.

        Checked once per position size in each run of the bot: after a fill,
        after more of a limit order fills, and on the first look after a
        restart. A missing one is placed. If it cannot be, the position is
        closed at market and the owner is alerted (SL_FAIL_ACTION=close).
        """
        if self._secured.get(trade.id, Decimal(-1)) >= position.qty:
            return trade
        name = f"{trade.pair} {trade.direction.value}"
        orders = await self._tpsl_orders(trade.pair, position.id)
        has_sl, has_tp = covers(orders, "sl", position.qty), covers(orders, "tp", position.qty)
        problem = ""
        if not (has_sl and has_tp):
            try:
                await self._place_tpsl(trade, position, sl=not has_sl, tp=not has_tp)
            except BitunixError as error:
                problem = str(error)
            orders = await self._tpsl_orders(trade.pair, position.id)
            if not has_sl and covers(orders, "sl", position.qty):
                log.warning("The stop loss of %s (trade %d) was missing on Bitunix and has been placed",
                            name, trade.id)
                await self._store.log_event("sl_placed", f"Missing stop loss placed: {name} at "
                                            f"{plain(trade.stop_loss)}", signal_id=trade.signal_id,
                                            data={"trade_id": trade.id})
        if covers(orders, "sl", position.qty):
            self._secured[trade.id] = position.qty
            if not covers(orders, "tp", position.qty):
                await self._alert_once("tp", trade, (
                    f"⚠️ <b>{name}: the take profit is not on Bitunix</b> and could not be placed "
                    f"({escape(problem or 'Bitunix still shows none')}). The stop loss is in place. Set a TP in "
                    "the Bitunix app if you want one."))
            return trade

        # No stop loss on Bitunix, and none could be placed: SL_FAIL_ACTION=close.
        log.error("No stop loss on Bitunix for %s (trade %d): %s. Closing it.", name, trade.id, problem)
        await self._store.log_event("sl_failed", f"No stop loss for {name}; closing it: {problem}",
                                    signal_id=trade.signal_id, data={"trade_id": trade.id})
        await self._alert_once("sl", trade, (
            f"🚨 <b>{name} has no stop loss on Bitunix</b>, and Kestrel could not place one "
            f"({escape(problem or 'Bitunix still shows none')}). Kestrel is closing the position at market now "
            "(SL_FAIL_ACTION=close)."))
        try:
            await self._flash_close(trade, position.id)
        except BitunixError as error:
            await self._alert_once("close", trade, (
                f"🚨🚨 <b>Closing {name} failed too</b> ({escape(str(error))}). Close it in the Bitunix app "
                f"<b>now</b>. Kestrel keeps trying every {POLL_SEC} seconds."))
        return trade

    async def _tpsl_orders(self, pair: str, position_id: str) -> list[dict]:
        """The TP/SL orders Bitunix holds for this position.

        Asked for by pair and sorted out here, so that an order Bitunix lists
        without its position ID still counts: a stop loss that is there must
        never be taken for a missing one, or the position would be closed for it.
        """
        rows = _rows(await self._client.get(TPSL_PENDING_PATH, symbol=pair, limit=100), "orderList")
        return [row for row in rows if str(row.get("positionId") or "") in ("", position_id)]

    async def _place_tpsl(self, trade: Trade, position: Position, *, sl: bool, tp: bool) -> None:
        """Put the plan's stop loss and/or take profit on the position.

        First as a position TP/SL order, which closes whatever the position
        holds when it triggers. A position can hold only one of those, so if
        Bitunix refuses it, an ordinary TP/SL order for the position's
        quantity is tried instead.
        """
        whole: dict[str, Any] = {"symbol": trade.pair, "positionId": position.id}
        sized: dict[str, Any] = dict(whole)
        if sl:
            whole |= {"slPrice": plain(trade.stop_loss), "slStopType": SL_STOP_TYPE}
            sized |= {"slPrice": plain(trade.stop_loss), "slStopType": SL_STOP_TYPE, "slOrderType": "MARKET",
                      "slQty": plain(position.qty)}
        if tp:
            whole |= {"tpPrice": plain(trade.take_profit), "tpStopType": TP_STOP_TYPE}
            sized |= {"tpPrice": plain(trade.take_profit), "tpStopType": TP_STOP_TYPE, "tpOrderType": "MARKET",
                      "tpQty": plain(position.qty)}
        try:
            await self._client.post(POSITION_TPSL_PATH, whole)
        except BitunixError as error:
            log.warning("Position TP/SL for %s refused (%s); trying a TP/SL order for %s", trade.pair, error,
                        plain(position.qty))
            await self._client.post(TPSL_PATH, sized)

    # ----------------------------------------------------------------------
    # Cancelling and closing
    # ----------------------------------------------------------------------

    async def _cancel_order(self, trade: Trade) -> None:
        """Ask Bitunix to cancel the trade's order. Whether it did is read from the order afterwards."""
        which = {"orderId": trade.order_id} if trade.order_id else {"clientId": trade.client_id}
        try:
            await self._client.post(CANCEL_ORDERS_PATH, {"symbol": trade.pair, "orderList": [which]})
        except BitunixError as error:
            log.warning("Cancelling the %s order (trade %d) failed: %s", trade.pair, trade.id, error)

    async def _flash_close(self, trade: Trade, position_id: str) -> None:
        """Close the position at market. Bitunix's answer that it is already gone counts as closed."""
        self._closing.add(trade.id)
        try:
            await self._client.post(FLASH_CLOSE_PATH, {"positionId": position_id})
        except Unanswered as error:
            log.warning("No answer to closing %s (trade %d): %s. The next look shows whether it closed.",
                        trade.pair, trade.id, error)
        except BitunixError as error:
            if error.code != POSITION_GONE:
                self._closing.discard(trade.id)
                raise
        log.info("Asked Bitunix to close %s (trade %d)", trade.pair, trade.id)

    # ----------------------------------------------------------------------
    # The watcher
    # ----------------------------------------------------------------------

    def start(self) -> None:
        """Start following the live trades in the background. The first pass checks them all against Bitunix."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="live-broker")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        first, told = True, False
        while True:
            try:
                await self.check(startup=first)
                first = False
            except BitunixError as error:
                log.warning("Live trade check failed, trying again: %s", error)
                if first and not told:
                    told = True
                    await self._alert(f"⚠️ Kestrel could not check the live trades against Bitunix "
                                      f"({escape(str(error))}). It keeps trying every {POLL_SEC} seconds.")
            except Exception:
                log.exception("Live trade check crashed, trying again")
            await asyncio.sleep(POLL_SEC)

    async def check(self, *, startup: bool = False) -> list[Trade]:
        """Look at every running live trade once, on Bitunix, and move it on.

        Returns the trades whose status changed. With `startup` (the first
        look after a restart) the owner also gets a short report of what was
        found. Nothing is asked of Bitunix while no live trade is running.
        """
        changed: list[Trade] = []
        notes: list[str] = []
        async with self._lock:
            trades = await self.positions()
            if not trades:
                return []
            positions = await self.bitunix_positions()
            for trade in trades:
                try:
                    if trade.status is TradeStatus.PENDING:
                        current = await self._follow_order(trade, positions)
                    else:
                        current = await self._follow_position(trade, positions)
                except BitunixError as error:
                    log.warning("Could not check live trade %d (%s) on Bitunix: %s", trade.id, trade.pair, error)
                    notes.append(f"• {trade.pair} {trade.direction.value}: could not be checked "
                                 f"({escape(str(error))}). Kestrel tries again.")
                    continue
                if current.status is not trade.status:
                    changed.append(current)
                    await self._record(current)
                if startup:
                    notes.append(self._note(current))
            strangers = [position for position in positions if not self._ours(position, trades)]
            new = [position for position in strangers if position.id not in self._strangers]
            self._strangers |= {position.id for position in strangers}
        for trade in changed:
            await self._tell(trade)
        if startup and notes:
            await self._alert("🔎 <b>Live trades checked against Bitunix</b>\n" + "\n".join(notes))
        if new:
            listed = ", ".join(f"{position.symbol} {position.side} {plain(position.qty)}" for position in new)
            await self._alert(f"ℹ️ Bitunix holds a position Kestrel did not open: {listed}. Kestrel leaves it "
                              "alone. Make sure it has a stop loss in the Bitunix app.")
        return changed

    @staticmethod
    def _ours(position: Position, trades: list[Trade]) -> bool:
        for trade in trades:
            if trade.position_id == position.id:
                return True
            if trade.position_id is None and trade.pair == position.symbol and _side(trade.direction) == position.side:
                return True
        return False

    def _note(self, trade: Trade) -> str:
        """One line of the startup report."""
        name = f"{trade.pair} {trade.direction.value}"
        if trade.status is TradeStatus.OPEN:
            if trade.id in self._secured:
                return f"• {name}: open on Bitunix, its stop loss is in place."
            return f"• {name}: open on Bitunix. <b>Its stop loss is not confirmed</b>: see the message above."
        if trade.status is TradeStatus.PENDING:
            return f"• {name}: the order still waits on Bitunix."
        if trade.status is TradeStatus.CLOSED:
            return f"• {name}: closed on Bitunix while Kestrel was off, {signed(trade.pnl)}."
        return f"• {name}: the order was cancelled; nothing was traded."

    # ----------------------------------------------------------------------
    # Small helpers
    # ----------------------------------------------------------------------

    async def _save(self, trade: Trade) -> Trade:
        await self._store.save_trade(trade)
        return trade

    async def _record(self, trade: Trade) -> None:
        """Write what just happened to a live trade into the event log."""
        what = f"{trade.pair} {trade.direction.value} {plain(trade.quantity)}"
        if trade.status is TradeStatus.OPEN:
            kind, message = "trade_opened", f"Live trade opened: {what} at {plain(trade.fill_price)}"
        elif trade.status is TradeStatus.CANCELLED:
            kind, message = "order_cancelled", f"Live order cancelled: {what}"
        elif trade.status is TradeStatus.CLOSED:
            kind = "trade_closed"
            message = (f"Live trade closed: {what} at {plain(trade.exit_price) if trade.exit_price else '?'} "
                       f"({trade.exit_reason.value}), result {plain(trade.pnl)} USDT")
        else:
            return
        log.info("%s [trade %d]", message, trade.id)
        await self._store.log_event(kind, message, signal_id=trade.signal_id,
                                    data={"trade_id": trade.id, "book": trade.book.value, "mode": self.mode})

    async def _tell(self, trade: Trade) -> None:
        for listener in self.listeners:
            try:
                await listener(trade)
            except Exception:
                log.exception("A listener failed on trade %d", trade.id)

    async def _alert(self, text: str) -> None:
        for alert in self.alerts:
            try:
                await alert(text)
            except Exception:
                log.exception("Could not pass an alert on to the owner")

    async def _alert_once(self, what: str, trade: Trade, text: str) -> None:
        """An alert about one trade, sent once per run of the bot, however often the cause is seen."""
        if (what, trade.id) not in self._alerted:
            self._alerted.add((what, trade.id))
            await self._alert(text)
