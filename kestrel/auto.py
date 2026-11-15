"""Night auto mode: the window, which cards may execute by themselves, and their timers.

When AUTO_ENABLED is on and a channel signal arrives inside the night window
(AUTO_WINDOW_START to AUTO_WINDOW_END, on the owner's clock in TIMEZONE), its
card counts down AUTO_TIMEOUT_SEC. If the owner does nothing in that time,
the control bot places the trade with NIGHT_AMOUNT_USDT, after running every
guard again, with the two auto-only guards on top: MAX_AUTO_TRADES_PER_NIGHT
and DAILY_LOSS_LIMIT_USDT. A warning that would need a second tap on Approve
(the price has run, or has reached the signal's TP) makes auto mode skip the
trade. Whatever stops it, the card says why and then waits for Approve like a
daytime card.

Any tap on the card (an edit, Approve, Reject) stops the countdown. So does a
channel edit of the post, /auto off, and a restart of the bot. A stopped
countdown never starts again.

Some cards never count down, even inside the window. They wait for Approve:

* manual cards and LATE cards (brief, section 7);
* signals whose pair or direction was inferred (brief, sections 3 and 7);
* a signal whose own stop loss was replaced because it sat on the wrong side
  of the entry: the post is probably bad, or a number was misread;
* a signal whose direction comes from the word "sell" and that has no TP and
  no SL: it may mean "close the trade", not "open a short".

The last two are the owner's rules, added for Milestone 5. A stop loss
replaced for being at or beyond liquidation does not hold a card back.

This file holds the rules and the timers. Placing the order is done by the
control bot (`ControlBot.fire_due` in bot.py), because it is one more way a
card's life ends, next to Approve, Reject and expiry.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .models import Change, Edits, SignalRecord, plain
from .risk import WRONG_SIDE, Assessment

log = logging.getLogger(__name__)

WAKE_LATE_SEC = 0.5   # a timer wakes this long after the card's time, never before it


# --------------------------------------------------------------------------
# The window
# --------------------------------------------------------------------------

def in_window(now: datetime, settings: Mapping[str, Any]) -> bool:
    """True when `now` is inside the night window, on the owner's clock.

    The window may cross midnight (23:00 to 07:00). It includes its start and
    excludes its end. A start equal to the end makes an empty window.
    """
    start, end = settings["AUTO_WINDOW_START"], settings["AUTO_WINDOW_END"]
    clock = now.astimezone(ZoneInfo(settings["TIMEZONE"])).time()
    if start < end:
        return start <= clock < end
    if start > end:   # it crosses midnight
        return clock >= start or clock < end
    return False


def window_opened(now: datetime, settings: Mapping[str, Any]) -> datetime:
    """When the latest night window opened, at or before `now`.

    Inside a window this is the start of that window, so it is where
    "tonight" begins for MAX_AUTO_TRADES_PER_NIGHT.
    """
    local = now.astimezone(ZoneInfo(settings["TIMEZONE"]))
    start = settings["AUTO_WINDOW_START"]
    opened = local.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
    if opened > local:
        opened -= timedelta(days=1)
    return opened


def window_text(settings: Mapping[str, Any]) -> str:
    """'00:00 to 07:00 (Africa/Lagos)'."""
    return (f"{settings['AUTO_WINDOW_START']:%H:%M} to {settings['AUTO_WINDOW_END']:%H:%M} "
            f"({settings['TIMEZONE']})")


# --------------------------------------------------------------------------
# Which cards may count down
# --------------------------------------------------------------------------

def wrong_side_sl(result: Assessment | None, edits: Edits = Edits()) -> Change | None:
    """The signal's own stop loss, when the plan replaced it for sitting on the wrong side of the entry.

    A stop loss the owner typed does not count: it is the owner's call, and
    one on the wrong side is not even saved.
    """
    if result is None or result.plan is None or edits.stop_loss is not None:
        return None
    return next((change for change in result.plan.changes
                 if change.field == "sl" and change.code == WRONG_SIDE), None)


def hold_reasons(record: SignalRecord, result: Assessment | None = None, edits: Edits = Edits()) -> list[str]:
    """Why this card must wait for Approve and never auto-execute. Empty when nothing holds it back.

    `result` is the card's plan as assessed just now. Without it, the rule
    about a stop loss on the wrong side cannot be judged yet.
    """
    signal = record.signal
    reasons = []
    if record.source == "manual":
        reasons.append("it is a manual trade")
    if record.is_late:
        reasons.append("the post was found late")
    if signal.direction_inferred:
        reasons.append("the direction was inferred from the TP and SL")
    if signal.pair_inferred:
        reasons.append("the pair was inferred")
    if signal.may_mean_close:
        reasons.append('the direction comes from the word "sell" and the post has no TP and no SL, '
                       'so it may mean "close the trade"')
    if change := wrong_side_sl(result, edits):
        reasons.append(f"the signal's SL ({plain(change.original)}) was on the wrong side of the entry, "
                       "so the post may be wrong or a number misread")
    return reasons


def held_note(reasons: list[str]) -> str:
    """The line on a night card that will not auto-execute."""
    return "🌙 Night window, but this card waits for Approve: " + "; ".join(reasons) + "."


# --------------------------------------------------------------------------
# The timers
# --------------------------------------------------------------------------

class Timers:
    """One countdown per night card. When it runs out, it calls `fire`.

    The card's database row holds the time it fires (`Card.auto_at`); the
    task here only wakes the bot up at that time. Stopping a countdown means
    clearing `auto_at` and cancelling the task.
    """

    def __init__(self) -> None:
        self._tasks: dict[int, asyncio.Task] = {}

    def start(self, card_id: int, seconds: float, fire: Callable[[], Awaitable[Any]]) -> None:
        self.cancel(card_id)
        self._tasks[card_id] = asyncio.create_task(self._run(card_id, seconds, fire), name=f"auto-card-{card_id}")

    async def _run(self, card_id: int, seconds: float, fire: Callable[[], Awaitable[Any]]) -> None:
        try:
            # A little past the card's time: asyncio may wake a few milliseconds early,
            # and a card woken before its time is not fired, and would never be.
            await asyncio.sleep(max(seconds, 0) + WAKE_LATE_SEC)
            await fire()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("The auto-execute timer of card %d failed", card_id)
        finally:
            if self._tasks.get(card_id) is asyncio.current_task():
                del self._tasks[card_id]

    def cancel(self, card_id: int) -> None:
        """Stop the countdown of this card, if one runs. Safe to call from inside the firing itself."""
        task = self._tasks.get(card_id)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            del self._tasks[card_id]

    async def cancel_all(self) -> None:
        tasks = [task for task in self._tasks.values() if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def __contains__(self, card_id: int) -> bool:
        return card_id in self._tasks
