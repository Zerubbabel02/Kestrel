"""The signal ledger: every channel signal, measured the same way.

Brief, section 8. This is kept apart from the owner's own decisions, so the
signal provider can be judged fairly, also on the calls the owner skipped
or slept through. Two things are recorded for every channel signal:

1. The baseline book. Each signal is paper-traded with the default settings,
   whether or not the owner approved it. /stats shows this book apart from
   the owner's trades.
2. The best and the worst price in the 24 and the 72 hours after the post,
   for /export.

Rules of the baseline book:

* It enters at the price when the post went out, as of the time of the post.
  A post found late (the bot was off) is entered at the price of its own
  minute, and the paper broker replays the time since from candles. So a
  late post is measured as if it had been seen at once.
* It ignores the account guards: /pause, the balance, MAX_OPEN_POSITIONS
  and the owner's own positions. It measures the provider, not the account.
* It keeps the refusals that make a trade impossible: a pair Bitunix does
  not list or does not trade, a quantity below the pair's minimum, a
  leverage the position tier does not allow.
* One baseline trade per pair at a time. A second signal on a pair whose
  baseline trade is still running is recorded, but not traded.
* It trades the post as it was first seen. An edit of the post later does
  not change the baseline trade.

When Bitunix cannot be reached, nothing is decided: the signal is tried again
on the next round, every LEDGER_SEC seconds.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal

from .brokers.base import BrokerError
from .brokers.paper import PaperBroker
from .market import UNKNOWN_SYMBOL, MarketError
from .models import BASELINE_OPENED, LATE_AFTER, Book, PriceRange, Severity, SignalRecord
from .risk import build_plan
from .store import Store, utcnow

log = logging.getLogger(__name__)

LEDGER_SEC = 60            # how often the ledger looks for work
RANGE_HOURS = (24, 72)     # the stretches after each post whose best and worst price are recorded
# A late post's own minute normally has a candle. If Bitunix has none for this
# long after the post, the baseline trade enters at the live price instead.
PRICE_WAIT = timedelta(minutes=10)


class Ledger:
    def __init__(self, store: Store, market, broker: PaperBroker, clock: Callable[[], datetime] = utcnow) -> None:
        self._store = store
        self._market = market
        self._broker = broker          # always the paper broker: the baseline book never trades for real
        self._now = clock
        # One signal at a time. The pipeline hands over each new signal, and the
        # background round picks up any left undone; both may reach the same one.
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    # ----------------------------------------------------------------------
    # The baseline book
    # ----------------------------------------------------------------------

    async def open_baseline(self, record: SignalRecord) -> str | None:
        """Paper-trade one channel signal in the baseline book.

        Returns what was decided ('opened' or 'skipped: <why>'), which is also
        saved with the signal. Returns None when Bitunix could not be reached:
        nothing is saved, and the next round tries again.
        """
        async with self._lock:
            record = await self._store.get_signal(record.id)   # as saved now, in case it was dealt with meanwhile
            if record.baseline is not None:
                return record.baseline
            try:
                outcome = await self._decide(record)
            except MarketError as error:
                log.warning("Baseline trade for signal %d postponed: %s", record.id, error)
                return None
            if outcome is None:
                return None
            await self._store.set_baseline(record.id, outcome)
        await self._store.log_event("baseline", f"Baseline book: {outcome}", signal_id=record.id)
        log.info("Baseline book, signal %d (%s): %s", record.id, record.signal.pair, outcome)
        return outcome

    async def _decide(self, record: SignalRecord) -> str | None:
        signal = record.signal
        rules = await self._market.rules(signal.pair)
        if rules is None:
            return f"skipped: {signal.pair} is not listed on Bitunix"

        running = [trade for trade in await self._store.active_trades(mode="paper", book=Book.BASELINE)
                   if trade.pair == signal.pair]
        if running:
            return f"skipped: the baseline trade on {signal.pair} from signal {running[0].signal_id} is still running"

        entry = await self._entry(record)
        if entry is None:
            return None   # the price of the post's minute is not out yet
        at, price = entry

        tiers = await self._market.tiers(signal.pair)
        plan = build_plan(signal, self._store.settings, rules, tiers, price, reference=price)
        refusals = [finding for finding in plan.findings if finding.severity is Severity.REFUSE]
        if refusals:
            return f"skipped: {refusals[0].message}"
        try:
            await self._broker.open(plan, record.id, book=Book.BASELINE, at=at, price=price if at else None)
        except BrokerError as error:
            return f"skipped: {error}"
        return BASELINE_OPENED

    async def _entry(self, record: SignalRecord) -> tuple[datetime | None, Decimal] | None:
        """When and at what price the baseline trade enters.

        (time of the post, price then) when that price is known. (None, live
        price) when it cannot be had. None to wait for it a little longer.
        """
        if record.post_price is not None:
            return record.posted_at, record.post_price
        now = self._now()
        price = None
        if now - record.posted_at > LATE_AFTER:
            price = await self._market.price_at(record.signal.pair, record.posted_at)
        if price is not None:
            return record.posted_at, price
        if now - record.posted_at <= LATE_AFTER or now - record.posted_at > PRICE_WAIT:
            return None, await self._market.price(record.signal.pair)
        return None

    # ----------------------------------------------------------------------
    # Best and worst price after each signal
    # ----------------------------------------------------------------------

    async def measure(self) -> int:
        """Save the price range of every signal whose 24 or 72 hours have passed. Returns how many."""
        count = 0
        now = self._now()
        for hours in RANGE_HOURS:
            for record in await self._store.signals_to_measure(hours, now):
                pair = record.signal.pair
                try:
                    found = None
                    if await self._market.rules(pair) is not None:
                        end = record.posted_at + timedelta(hours=hours)
                        found = await self._market.price_range(pair, record.posted_at, end)
                except MarketError as error:
                    if error.code != UNKNOWN_SYMBOL:
                        log.warning("Price range of signal %d postponed: %s", record.id, error)
                        continue
                    found = None
                high, low = found or (None, None)
                await self._store.save_range(PriceRange(record.id, hours, high, low))
                count += 1
        return count

    # ----------------------------------------------------------------------
    # Running in the background
    # ----------------------------------------------------------------------

    async def catch_up(self) -> None:
        """One round: baseline trades still to open, then price ranges now due."""
        for record in await self._store.signals_without_baseline():
            await self.open_baseline(record)
        await self.measure()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="signal-ledger")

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
                await self.catch_up()
            except MarketError as error:
                log.warning("Signal ledger round failed, trying again: %s", error)
            except Exception:
                log.exception("Signal ledger round crashed, trying again")
            await asyncio.sleep(LEDGER_SEC)
