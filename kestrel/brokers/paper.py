"""The paper broker: simulated trades at live Bitunix prices.

Nothing here sends an order anywhere. A paper trade is a row in the database
that this broker moves along by watching the real price:

* A market order fills at once, at the live last price.
* A limit order waits until the price reaches it, and is cancelled after
  LIMIT_TTL_MIN if it never does.
* An open position closes at its TP, its SL or its estimated liquidation
  price, whichever the price meets first, and at the market price once
  MAX_HOLD_HOURS have passed.
* A taker fee is charged on the way in and on the way out.

Simplifications, so the numbers are read for what they are:

* An exit fills exactly at the TP or SL price. A real stop slips a little.
* Prices are sampled every PAPER_POLL_SEC seconds, so a spike that comes and
  goes between two looks is missed.
* After a gap (the bot was off, or the laptop slept) the missed time is
  replayed from one-minute candles. If one candle touched both the SL and
  the TP, the SL is taken: the cautious reading.

It needs no API key and no funds. Public market data is enough.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

from ..market import MINUTE, MarketError
from ..models import (
    Book,
    EntryKind,
    ExitReason,
    Trade,
    TradePlan,
    TradeStatus,
    plain,
    plan_record,
)
from ..risk import liquidation_price, money, side
from ..store import utcnow
from .base import BrokerError

log = logging.getLogger(__name__)

# A trade not looked at for longer than this was not being watched, so the
# time in between is filled in from candles.
REPLAY_AFTER = timedelta(seconds=90)


@dataclass(frozen=True)
class _Step:
    """The prices seen over one stretch of time: one live look, or one candle."""

    low: Decimal
    high: Decimal
    last: Decimal     # the price at the end of the stretch
    time: datetime    # when the stretch ended


class PaperBroker:
    mode = "paper"

    def __init__(self, store, market, clock: Callable[[], datetime] = utcnow) -> None:
        self._store = store
        self._market = market
        self._now = clock                  # tests pass in a clock they can move
        self._lock = asyncio.Lock()        # one thing at a time touches the trades
        self._task: asyncio.Task | None = None
        self._unpriced: set[int] = set()   # trades already warned about, to keep the log quiet
        # Called with a trade each time one fills, closes or is cancelled.
        # The control bot hooks in here to report results to the owner.
        self.listeners: list[Callable[[Trade], Awaitable[None]]] = []

    # ----------------------------------------------------------------------
    # The broker interface
    # ----------------------------------------------------------------------

    async def balance(self) -> Decimal:
        """Free paper balance: the starting balance, plus results so far, minus what is tied up."""
        free = self._store.settings["PAPER_BALANCE_USDT"]
        free += await self._store.realised_pnl(Book.OWNER, mode=self.mode)
        for trade in await self._store.active_trades(mode=self.mode, book=Book.OWNER):
            free -= trade.margin + (trade.entry_fee or 0)
        return free

    async def positions(self, book: Book = Book.OWNER) -> list[Trade]:
        return await self._store.active_trades(mode=self.mode, book=book)

    async def open(self, plan: TradePlan, signal_id: int | None = None, *, book: Book = Book.OWNER,
                   at: datetime | None = None, price: Decimal | None = None) -> Trade:
        """Open a paper trade for this plan, at the live price.

        `book` is the owner's own book by default. The baseline ledger, which
        paper-trades every signal to measure the provider, uses Book.BASELINE.

        `at` and `price` open the trade as of an earlier moment, at the price
        of that moment. The baseline book uses this to enter a post found late
        at the price when it went out. The price watcher then replays the time
        since from candles, as it does after any gap.
        """
        if plan.quantity <= 0:
            raise BrokerError(f"The quantity for {plan.pair} is zero.")
        if (at is None) != (price is None):
            raise ValueError("give both `at` and `price`, or neither")
        async with self._lock:
            if price is None:
                try:
                    price = await self._market.price(plan.pair)
                except MarketError as error:
                    raise BrokerError(f"No price for {plan.pair}: {error}") from error
            now = at or self._now()
            sign = side(plan.direction)
            is_limit = plan.entry_kind is EntryKind.PRICE
            trade = Trade(
                id=0,
                signal_id=signal_id,
                book=book,
                mode=self.mode,
                status=TradeStatus.PENDING,
                pair=plan.pair,
                direction=plan.direction,
                leverage=plan.leverage,
                quantity=plan.quantity,
                entry_kind=plan.entry_kind,
                limit_price=plan.entry_price if is_limit else None,
                take_profit=plan.take_profit,
                stop_loss=plan.stop_loss,
                mmr=plan.mmr,
                margin=plan.margin,
                created_at=now,
                checked_at=now,
                plan=plan_record(plan),
            )
            # A limit order whose price is already there fills at once, at the
            # better live price, just as it would on the exchange.
            if not is_limit or (price - plan.entry_price) * sign <= 0:
                if not (plan.stop_loss - price) * sign < 0 < (plan.take_profit - price) * sign:
                    raise BrokerError(
                        f"The price of {plan.pair} ({plain(price)}) is no longer between the stop loss "
                        f"({plain(plan.stop_loss)}) and the take profit ({plain(plan.take_profit)})."
                    )
                trade = self._fill(trade, price, now)
            else:
                minutes = self._store.settings["LIMIT_TTL_MIN"]
                trade = replace(trade, expires_at=now + timedelta(minutes=minutes))
            trade = await self._store.add_trade(trade)
            await self._record(trade)
        await self._tell(trade)
        return trade

    async def close(self, pair: str, *, book: Book = Book.OWNER) -> Trade | None:
        """Close the position on this pair at the live price, or cancel its waiting order."""
        async with self._lock:
            trades = [trade for trade in await self.positions(book) if trade.pair == pair]
            if not trades:
                return None
            trade, now = trades[0], self._now()
            if trade.status is TradeStatus.PENDING:
                done = replace(trade, status=TradeStatus.CANCELLED, closed_at=now)
            else:
                try:
                    price = await self._market.price(pair)
                except MarketError as error:
                    raise BrokerError(f"No price for {pair}: {error}") from error
                done = self._close(trade, price, ExitReason.MANUAL, now)
            done = replace(done, checked_at=now)
            await self._store.save_trade(done)
            await self._record(done)
        await self._tell(done)
        return done

    # ----------------------------------------------------------------------
    # Watching the price
    # ----------------------------------------------------------------------

    def start(self) -> None:
        """Start checking prices in the background, every PAPER_POLL_SEC seconds."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="paper-broker")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await self.check()
            except MarketError as error:
                log.warning("Paper price check failed, trying again: %s", error)
            except Exception:
                log.exception("Paper price check crashed, trying again")
            await asyncio.sleep(self._store.settings["PAPER_POLL_SEC"])

    async def check(self) -> list[Trade]:
        """Look at the prices once and move every running paper trade forward.

        Returns the trades whose status changed (filled, closed or cancelled).
        Trades of both books are checked in the same pass, with one price request.
        """
        changed: list[Trade] = []
        async with self._lock:
            trades = await self._store.active_trades(mode=self.mode)
            if not trades:
                return []
            prices = await self._market.prices(trade.pair for trade in trades)
            now = self._now()
            for trade in trades:
                price = prices.get(trade.pair)
                if price is None:
                    if trade.id not in self._unpriced:
                        self._unpriced.add(trade.id)
                        log.warning("Bitunix gives no price for %s; trade %d cannot be checked",
                                    trade.pair, trade.id)
                    continue
                try:
                    steps = await self._steps(trade, price, now)
                except MarketError as error:
                    log.warning("Could not catch up on %s (trade %d): %s", trade.pair, trade.id, error)
                    continue
                current = trade
                for step in steps:
                    current = self._advance(current, step)
                    if not current.is_active:
                        break
                current = replace(current, checked_at=now)
                await self._store.save_trade(current)
                if current.status is not trade.status:
                    changed.append(current)
                    await self._record(current)
        for trade in changed:
            await self._tell(trade)
        return changed

    async def _steps(self, trade: Trade, price: Decimal, now: datetime) -> list[_Step]:
        """The prices this trade has to be walked through: missed candles first, then the live price."""
        steps: list[_Step] = []
        if now - trade.checked_at > REPLAY_AFTER:
            end = now
            if trade.opened_at is not None:   # no need to read past the latest moment it may stay open
                hold = timedelta(hours=self._store.settings["MAX_HOLD_HOURS"])
                end = min(now, trade.opened_at + hold + MINUTE)
            for candle in await self._market.candles(trade.pair, trade.checked_at, end):
                steps.append(_Step(candle.low, candle.high, candle.close, candle.time + MINUTE))
        steps.append(_Step(price, price, price, now))
        return steps

    def _advance(self, trade: Trade, step: _Step) -> Trade:
        """Move one trade forward over one stretch of prices."""
        sign = side(trade.direction)
        # Seen from the trade: the worst and the best price of the stretch.
        worst, best = (step.low, step.high) if sign > 0 else (step.high, step.low)

        if trade.status is TradeStatus.PENDING:
            if (worst - trade.limit_price) * sign <= 0:     # the price came to the limit order
                return self._fill(trade, trade.limit_price, step.time)
            if step.time >= trade.expires_at:
                return replace(trade, status=TradeStatus.CANCELLED, closed_at=step.time)
            return trade

        hit_stop = (worst - trade.stop_loss) * sign <= 0
        hit_liquidation = (worst - trade.liquidation_price) * sign <= 0
        if hit_stop or hit_liquidation:
            # Moving against the trade, the price meets whichever of the two is nearer the entry first.
            if (trade.stop_loss - trade.liquidation_price) * sign >= 0:
                return self._close(trade, trade.stop_loss, ExitReason.SL, step.time)
            return self._close(trade, trade.liquidation_price, ExitReason.LIQUIDATION, step.time)
        if (best - trade.take_profit) * sign >= 0:
            return self._close(trade, trade.take_profit, ExitReason.TP, step.time)
        if step.time >= trade.opened_at + timedelta(hours=self._store.settings["MAX_HOLD_HOURS"]):
            return self._close(trade, step.last, ExitReason.TIMEOUT, step.time)
        return trade

    # ----------------------------------------------------------------------
    # Fills and closes
    # ----------------------------------------------------------------------

    def _fill(self, trade: Trade, price: Decimal, when: datetime) -> Trade:
        notional = trade.quantity * price
        return replace(
            trade,
            status=TradeStatus.OPEN,
            opened_at=when,
            expires_at=None,
            fill_price=price,
            margin=money(notional / trade.leverage),
            entry_fee=money(notional * self._store.settings["PAPER_TAKER_FEE"]),
            liquidation_price=liquidation_price(price, trade.leverage, trade.mmr, trade.direction),
        )

    def _close(self, trade: Trade, price: Decimal, reason: ExitReason, when: datetime) -> Trade:
        if reason is ExitReason.LIQUIDATION:
            # The exchange keeps the whole margin. Nothing is left to charge an exit fee on.
            exit_fee = Decimal(0)
            pnl = -(trade.margin + trade.entry_fee)
        else:
            exit_fee = money(trade.quantity * price * self._store.settings["PAPER_TAKER_FEE"])
            moved = (price - trade.fill_price) * side(trade.direction)
            pnl = moved * trade.quantity - trade.entry_fee - exit_fee
        return replace(
            trade,
            status=TradeStatus.CLOSED,
            closed_at=when,
            exit_price=price,
            exit_fee=exit_fee,
            exit_reason=reason,
            pnl=money(pnl),
        )

    async def _record(self, trade: Trade) -> None:
        """Write what just happened to a trade into the event log."""
        what = f"{trade.pair} {trade.direction.value} {plain(trade.quantity)}"
        if trade.status is TradeStatus.PENDING:
            kind, message = "order_placed", f"Paper limit order: {what} at {plain(trade.limit_price)}"
        elif trade.status is TradeStatus.OPEN:
            kind, message = "trade_opened", f"Paper trade opened: {what} at {plain(trade.fill_price)}"
        elif trade.status is TradeStatus.CANCELLED:
            kind, message = "order_cancelled", f"Paper limit order cancelled: {what}"
        else:
            kind = "trade_closed"
            message = (f"Paper trade closed: {what} at {plain(trade.exit_price)} "
                       f"({trade.exit_reason.value}), result {plain(trade.pnl)} USDT")
        log.info("%s [%s book, trade %d]", message, trade.book.value, trade.id)
        await self._store.log_event(kind, message, signal_id=trade.signal_id,
                                    data={"trade_id": trade.id, "book": trade.book.value})

    async def _tell(self, trade: Trade) -> None:
        for listener in self.listeners:
            try:
                await listener(trade)
            except Exception:
                log.exception("A listener failed on trade %d", trade.id)
