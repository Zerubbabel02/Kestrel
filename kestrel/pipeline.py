"""What happens to a channel post, from the moment the listener hands it over.

No Telegram user client in here: the listener turns each channel message into
a `Post` and passes it in. That keeps every rule testable with plain text.

A new post is one of three things:

* A signal (it has a pair and a direction). It is saved, the owner gets a
  card, and the baseline book trades it (see `ledger.py`). A post older than
  60 seconds when the bot first sees it is LATE.
* An update about an open trade. It is passed on to the owner as information
  and nothing is acted on. It counts as an update when it names the pair of
  an open trade ("Ake 🔥 Tp 0.6"), or, when it names no pair at all, when it
  repeats the exact TP or SL of an open trade ("Check out your profit / Tp 0.5
  / Sl 0.09200"). With the levels, the trades that match the most of them win.
* Anything else (adverts, chat, a picture with no text). It is ignored.

Each post is handled once. Posts are handled in the order of their message
ID, one at a time, and the store remembers the newest ID handled. A post at or
below that ID has been dealt with already. Catching up after a restart or a
lost connection holds the same lock, so a post that arrives meanwhile simply
waits its turn.

An edited post:

* Its card is still waiting: the post is read again and the card redrawn
  with the new values. The owner's own edits on the card stay. A night card
  that was counting down to auto-execute stops counting and waits for
  Approve, because the owner has not seen the new values.
* Its card is closed (approved, rejected or expired): nothing changes. If the
  trade was placed, the owner is told about the edit.
* It was not a signal before and is one now: it is handled as a new signal,
  posted at the time of the edit, because that is when it became readable.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from aiogram.exceptions import AiogramError

from .cards import OpenTrade, edited_after_trade_text, no_longer_a_signal_text, update_text
from .ledger import Ledger
from .market import MarketError
from .models import LATE_AFTER, Book, CardStatus, Signal, Trade, plain
from .parser import mentioned_pairs, names_a_pair, parse_post, stated_levels
from .store import Store, utcnow

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Post:
    """One channel message, as the listener hands it over."""

    channel_id: int
    message_id: int
    posted_at: datetime                # when the channel published it (UTC)
    text: str                          # the text, or a picture's caption; '' when there is none
    edited_at: datetime | None = None  # when it was last edited, if it was


class Channel(Protocol):
    """What the pipeline needs from the listener to catch up on missed posts."""

    async def posts_after(self, message_id: int) -> list[Post]:
        """Every post newer than this message ID, oldest first."""
        ...

    async def newest_id(self) -> int | None:
        """The ID of the newest post in the channel, or None if it is empty."""
        ...


# What `new_post` and `edited_post` did with a post. Tests and logs read these.
SIGNAL, UPDATE, IGNORED, SEEN, FAILED = "signal", "update", "ignored", "seen", "failed"
REFRESHED, UNCHANGED, TOO_LATE, NO_LONGER_A_SIGNAL, UNSEEN = (
    "refreshed", "unchanged", "too late", "no longer a signal", "unseen")


def _group(trades: list[Trade], why: dict[int, str]) -> list[OpenTrade]:
    """One line per signal: the owner's trade and the baseline trade of one signal are one call."""
    groups: dict[tuple, list[Trade]] = {}
    for trade in trades:
        key = ("signal", trade.signal_id) if trade.signal_id else ("trade", trade.id)
        groups.setdefault(key, []).append(trade)
    found = []
    for members in groups.values():
        books = sorted({trade.book for trade in members}, key=lambda book: book is not Book.OWNER)
        found.append(OpenTrade(
            pair=members[0].pair, direction=members[0].direction,
            books=tuple("your trade" if book is Book.OWNER else "baseline book" for book in books),
            why=why[members[0].id],
            trade_id=next((trade.id for trade in members if trade.book is Book.OWNER), None),
        ))
    return found


class Pipeline:
    def __init__(self, *, store: Store, market, control, ledger: Ledger,
                 clock: Callable[[], datetime] = utcnow) -> None:
        self._store = store
        self._market = market
        self._control = control      # the control bot: cards and messages to the owner
        self._ledger = ledger
        self._now = clock
        self._lock = asyncio.Lock()  # one post at a time, in order

    # ----------------------------------------------------------------------
    # New posts
    # ----------------------------------------------------------------------

    async def new_post(self, post: Post) -> str:
        """Handle a post that has just arrived."""
        async with self._lock:
            return await self._new(post)

    async def catch_up(self, channel: Channel, channel_id: int) -> list[str]:
        """Handle every post newer than the last one handled. Returns what was done with each.

        On the very first run there is no last post. The bot then starts from
        the newest post and does not work through the channel's history.
        """
        async with self._lock:
            last = await self._store.last_message_id(channel_id)
            if last == 0:
                newest = await channel.newest_id()
                if newest:
                    await self._store.mark_processed(channel_id, newest)
                    log.info("First run: starting after post %d; older posts are left alone", newest)
                return []
            posts = sorted(await channel.posts_after(last), key=lambda post: post.message_id)
            if posts:
                log.info("Catching up on %d posts after post %d", len(posts), last)
            return [await self._new(post) for post in posts]

    async def _new(self, post: Post) -> str:
        if post.message_id <= await self._store.last_message_id(post.channel_id):
            return SEEN
        try:
            outcome = await self._handle(post)
        except Exception:
            # A bug must not stop the channel: log it, tell the owner, and move on.
            log.exception("Channel post %d could not be handled", post.message_id)
            await self._tell(f"A channel post (message {post.message_id}) could not be handled. "
                             "The details are in logs/kestrel.log.")
            outcome = FAILED
        await self._store.mark_processed(post.channel_id, post.message_id)
        return outcome

    async def _handle(self, post: Post) -> str:
        if not post.text.strip():
            log.info("Post %d has no text (a picture or a service message): ignored", post.message_id)
            return IGNORED
        result = parse_post(post.text, self._market.symbols or None)
        if result.signal is not None and not await self._repeats_an_open_trade(result.signal):
            return await self._signal(post, result.signal, post.posted_at)

        about = await self._open_trades_about(post.text)
        if about:
            text = update_text(post.text, channel=self._control.channel_name, posted_at=post.posted_at,
                               timezone_name=self._store.settings["TIMEZONE"], about=about)
            try:
                # The owner's own trades get their result so far, with 🔄 Refresh and ✋ Close now.
                await self._control.forward_update(text, [trade.trade_id for trade in about if trade.trade_id])
            except AiogramError as error:
                log.warning("Could not message the owner: %s", error)
            await self._store.log_event("update_forwarded", "Update post passed on to the owner",
                                        data={"message_id": post.message_id,
                                              "about": [trade.pair for trade in about]})
            log.info("Post %d is an update about %s: passed on", post.message_id,
                     ", ".join(trade.pair for trade in about))
            return UPDATE
        log.info("Post %d is not a signal (%s): ignored", post.message_id, result.reason)
        return IGNORED

    async def _signal(self, post: Post, signal: Signal, posted_at: datetime) -> str:
        """Save a signal, send its card, and trade it in the baseline book."""
        now = self._now()
        late = now - posted_at > LATE_AFTER
        signal_id = await self._store.add_signal(
            signal, source="channel", raw_text=post.text, posted_at=posted_at, detected_at=now,
            channel_id=post.channel_id, message_id=post.message_id, is_late=late,
        )
        if signal_id is None:
            return SEEN   # this message is a signal already
        record = await self._store.get_signal(signal_id)
        log.info("Post %d is a signal: %s %s%s", post.message_id, signal.pair, signal.direction.value,
                 " (late)" if late else "")

        reference = await self._price_when_posted(signal.pair, posted_at, late)
        try:
            card = await self._control.open_card(record, reference=reference,
                                                 price=None if late else reference)
            reference = card.reference
        except AiogramError as error:
            log.error("The card for signal %d could not be sent: %s", signal_id, error)
            await self._store.log_event("card_not_sent", f"Card could not be sent: {error}", signal_id=signal_id)
        await self._store.set_post_price(signal_id, reference)
        await self._ledger.open_baseline(record)   # it reads the post price just saved
        return SIGNAL

    async def _price_when_posted(self, pair: str, posted_at: datetime, late: bool) -> Decimal | None:
        try:
            return await self._market.price_when_posted(pair, posted_at, late=late)
        except MarketError as error:
            log.warning("No price for %s at the time of the post: %s", pair, error)
            return None

    # ----------------------------------------------------------------------
    # Updates about open trades
    # ----------------------------------------------------------------------

    async def _open_trades_about(self, text: str) -> list[OpenTrade]:
        """The open trades this post seems to be about. Empty when it is about none of them."""
        trades = await self._store.active_trades()
        if not trades:
            return []

        named = mentioned_pairs(text, {trade.pair for trade in trades})
        if named:
            chosen = [trade for trade in trades if trade.pair in named]
            return _group(chosen, {trade.id: f"it names {trade.pair.removesuffix('USDT')}" for trade in chosen})
        if names_a_pair(text):
            return []   # it is about a pair with no open trade

        take_profits, stop_loss = stated_levels(text)
        if not take_profits and stop_loss is None:
            return []
        hits: dict[int, list[str]] = {}
        for trade in trades:
            their_tps, their_sls = await self._levels_of(trade)
            found = [f"the TP {plain(tp)}" for tp in take_profits if tp in their_tps]
            if stop_loss is not None and stop_loss in their_sls:
                found.append(f"the SL {plain(stop_loss)}")
            if found:
                hits[trade.id] = found
        if not hits:
            return []
        most = max(len(found) for found in hits.values())
        chosen = [trade for trade in trades if len(hits.get(trade.id, ())) == most]
        return _group(chosen, {trade.id: "it repeats " + " and ".join(hits[trade.id])
                               for trade in chosen})

    async def _levels_of(self, trade: Trade) -> tuple[set[Decimal | None], set[Decimal | None]]:
        """The TPs and the SLs of a trade: the ones its signal wrote, and the ones it really has
        (a default may have replaced them)."""
        record = await self._store.get_signal(trade.signal_id) if trade.signal_id else None
        tps = {trade.take_profit, *(record.signal.take_profits if record else ())}
        sls = {trade.stop_loss}
        if record and record.signal.stop_loss is not None:
            sls.add(record.signal.stop_loss)
        return tps, sls

    async def _repeats_an_open_trade(self, signal: Signal) -> bool:
        """True for a signal read from a bare coin name ("Jct ... Tp 0.6 Sl 0.00172") that repeats the
        TP and the SL of an open trade of that pair: a post about that trade, not a new call."""
        if not (signal.pair_inferred and signal.direction_inferred):   # only the coin-name rule sets both
            return False
        for trade in await self._store.active_trades():
            if trade.pair == signal.pair:
                tps, sls = await self._levels_of(trade)
                if signal.stop_loss in sls and any(tp in tps for tp in signal.take_profits):
                    return True
        return False

    # ----------------------------------------------------------------------
    # Edited posts
    # ----------------------------------------------------------------------

    async def edited_post(self, post: Post) -> str:
        """Handle the new version of a post the channel has edited."""
        async with self._lock:
            if post.message_id > await self._store.last_message_id(post.channel_id):
                return UNSEEN   # not handled yet: it will be, as a new post, in its turn
            try:
                return await self._edited(post)
            except Exception:
                log.exception("The edit of channel post %d could not be handled", post.message_id)
                await self._tell(f"An edit of a channel post (message {post.message_id}) could not be handled. "
                                 "The details are in logs/kestrel.log.")
                return FAILED

    async def _edited(self, post: Post) -> str:
        record = await self._store.find_signal(post.channel_id, post.message_id)
        result = parse_post(post.text, self._market.symbols or None)
        if record is None:
            if result.signal is None or await self._repeats_an_open_trade(result.signal):
                return IGNORED
            log.info("Post %d became a signal through an edit", post.message_id)
            return await self._signal(post, result.signal, post.edited_at or self._now())

        if post.text == record.raw_text:
            return UNCHANGED   # Telegram also reports edits that leave the text alone
        cards = await self._store.cards_for_signal(record.id)
        now = self._now()
        waiting = [card for card in cards if card.status is CardStatus.WAITING and now < card.expires_at]
        await self._store.log_event("post_edited", "The channel edited the post of a signal",
                                    signal_id=record.id, data={"text": post.text})
        if not waiting:
            if any(card.status is CardStatus.EXECUTED for card in cards):
                await self._tell(edited_after_trade_text(post.text, record.signal.pair, record.signal.direction))
            log.info("Post %d was edited after its card closed: nothing changed", post.message_id)
            return TOO_LATE

        if result.signal is None:
            await self._control.stop_countdown(record.id)   # a night card must not auto-execute a withdrawn call
            for card in waiting:
                await self._control.reply_to_card(card, no_longer_a_signal_text(result.reason))
            return NO_LONGER_A_SIGNAL

        new_pair = result.signal.pair != record.signal.pair
        reference = None
        if new_pair:
            late = record.is_late or self._now() - record.posted_at > LATE_AFTER
            reference = await self._price_when_posted(result.signal.pair, record.posted_at, late)
            await self._store.set_post_price(record.id, reference)
        await self._store.update_signal(record.id, result.signal, post.text)
        await self._control.signal_edited(record.id, reference=reference, new_reference=new_pair)
        log.info("Post %d was edited: its card was redrawn", post.message_id)
        return REFRESHED

    async def _tell(self, text: str) -> None:
        try:
            await self._control.say(text)
        except AiogramError as error:
            log.warning("Could not message the owner: %s", error)
