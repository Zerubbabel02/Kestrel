"""The control bot: the owner's remote control, in a private Telegram chat.

It sends a card for every signal, takes the owner's edits, and places the
trade when the owner taps Approve. It also answers the commands (/status,
/set, /stats and the rest). It talks to one person only: the Telegram user
whose ID is OWNER_ID. Everyone else is ignored without a reply.

The life of a card:

    open_card   the card is saved and sent, with its buttons
    edit        a button asks for a value; the owner's next message is the answer
    approve     the guards run again at that moment, then the broker opens the trade
    reject      the card is closed
    expire      a card not answered within CARD_TTL_MIN is closed and can never execute
    auto        a night card that nobody touched for AUTO_TIMEOUT_SEC is placed
                by night auto mode, if every guard passes (see `auto.py`)

Nothing in this file decides whether a trade is sound. `risk.assess` does
that, each time a card is drawn and once more at the moment of Approve or of
an auto-execution. Which cards may auto-execute is decided in `auto.py`.
The words and the layout of a card are in `cards.py`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import AiogramError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
)

from .auto import Timers, held_note, hold_reasons, in_window, window_opened, window_text
from .brokers.base import Broker, BrokerError
from .cards import (
    FIELDS,
    Button,
    cancelled_text,
    card_body,
    card_buttons,
    card_message,
    closed_text,
    opened_text,
    positions_text,
)
from .config import SETTINGS, setting_text
from .market import MarketError
from .models import (
    LATE_AFTER,
    Book,
    Card,
    CardStatus,
    Direction,
    Edits,
    EntryKind,
    Severity,
    SignalRecord,
    Trade,
    TradeStatus,
    plain,
    signed,
    usdt,
)
from .parser import normalize_pair, parse_post, stated_parts
from .risk import Assessment, assess, check_settings, day_start, load_account
from .stats import signals_csv, stats_text, summarise, trades_csv
from .store import Store, utcnow

log = logging.getLogger(__name__)

# After Approve was answered with a warning, a second tap counts for this
# long. Later than that the price has had time to move on, so the bot warns
# again with fresh numbers.
CONFIRM_WINDOW = timedelta(minutes=2)
SWEEP_SEC = 15      # how often waiting cards are checked for expiry
ALERT_LIMIT = 200   # Telegram's limit for the text of a pop-up

TRADE_EXAMPLE = "AKE long entry cmp tp 0.4 sl 0.002 lev 5 amt 10"

# What a night card says when its countdown was stopped.
STOPPED_BY_TAP = "🌙 You tapped this card, so it will not auto-execute. It waits for your answer."
STOPPED_BY_EDIT = "🌙 The channel edited this post, so the card will not auto-execute. It waits for your answer."
STOPPED_BY_RESTART = ("🌙 The bot restarted while this card was counting down, so it will not auto-execute. "
                      "It waits for your answer.")
STOPPED_BY_SWITCH = "🌙 Auto mode was switched off, so this card will not auto-execute. It waits for your answer."
STOPPED_BY_LOSS = ("🌙 Auto mode switched itself off (DAILY_LOSS_LIMIT_USDT), so this card will not "
                   "auto-execute. It waits for your answer.")

# The command menu Telegram shows when the owner types "/".
MENU = [
    ("status", "Mode, balance and open positions"),
    ("positions", "Open positions and waiting orders"),
    ("trade", "Make a trade card yourself"),
    ("close", "Close a position: /close AKE"),
    ("stats", "Results so far"),
    ("export", "CSV files of all signals and trades"),
    ("settings", "Show every setting"),
    ("set", "Change a setting: /set KEY value"),
    ("pause", "Kill switch: nothing executes"),
    ("resume", "Allow executions again"),
    ("auto", "Night auto mode: /auto on or /auto off"),
    ("paper", "Switch to paper mode"),
    ("live", "Switch to live mode: /live confirm"),
    ("cancel", "Drop the question the bot is asking"),
    ("start", "What this bot does"),
]

_EDIT_PROMPTS = {
    "amount": "Send the new amount in USDT, for example 10.",
    "leverage": "Send the new leverage, for example 5.",
    "entry": "Send the new entry price, or <code>market</code>.",
    "tp": "Send the new take profit price.",
    "sl": "Send the new stop loss price.",
}
_EDIT_NAMES = {"amount": "amount", "leverage": "leverage", "entry": "entry",
               "tp": "take_profit", "sl": "stop_loss"}   # button name -> field of Edits
_DIRECTION_ANSWERS = {"long": Direction.LONG, "buy": Direction.LONG,
                      "short": Direction.SHORT, "sell": Direction.SHORT}


# --------------------------------------------------------------------------
# Reading what the owner typed
# --------------------------------------------------------------------------

def apply_edit(edits: Edits, field: str, text: str) -> Edits:
    """The card's edits with one value changed to what the owner typed.

    `field` is the button's name: amount, leverage, entry, tp or sl.
    `reset` takes the owner's edit away again, so the card goes back to the
    signal's own value or the default. Raises ValueError, with a sentence fit
    to show the owner, when the text is not a usable value.
    """
    name = _EDIT_NAMES[field]
    text = text.strip().lower()
    if text == "reset":
        return replace(edits, **{name: None})
    if field == "entry" and text in ("market", "cmp", "now", "mkt"):
        return replace(edits, entry=EntryKind.MARKET)
    if field == "leverage":
        number = text.removesuffix("x").removeprefix("x").strip()
        if not (number.isascii() and number.isdigit()) or int(number) < 1:
            raise ValueError("Leverage must be a whole number, 1 or more.")
        return replace(edits, leverage=int(number))

    number = text.removeprefix("$").removesuffix("usdt").strip()
    try:
        value = Decimal(number)
    except InvalidOperation:
        value = None
    if value is None or not value.is_finite() or value <= 0:
        wanted = "a number above zero, or market" if field == "entry" else "a number above zero"
        raise ValueError(f"That is not {wanted}.")
    return replace(edits, **{name: value})


@dataclass(frozen=True)
class _EditQuestion:
    """The bot has asked for a new value for one field of one card."""

    card_id: int
    field: str


@dataclass(frozen=True)
class _Draft:
    """A manual trade whose text does not say everything yet. The bot is asking for the rest."""

    text: str
    posted_at: datetime
    reply_to: int | None              # the owner's photo, so the card can hang under it
    asking: str = ""                  # "pair" or "direction"
    pair: str | None = None
    direction: Direction | None = None


@dataclass(frozen=True)
class _Look:
    """A card as it stands at this moment: assessed and drawn."""

    card: Card                    # with `text` holding the freshly drawn body
    record: SignalRecord
    result: Assessment | None     # None when Bitunix could not be reached
    base: str                     # the coin, "AKE"


def _clip(text: str, limit: int = ALERT_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------
# The bot
# --------------------------------------------------------------------------

class ControlBot:
    def __init__(
        self,
        *,
        token: str,
        owner_id: int,
        store: Store,
        market,
        broker: Broker,
        session: BaseSession | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        # `session` is how the bot reaches Telegram. Tests pass in a fake one.
        self.bot = Bot(token, session=session,
                       default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True))
        self.dispatcher = Dispatcher()
        self.store = store
        self.market = market
        self.broker = broker
        self.channel_name = ""             # shown on channel cards; the listener fills it in
        self.channel_status = ""           # for /status, e.g. "watching"; the listener keeps it up to date
        self.started = asyncio.Event()     # set once the bot is ready; the listener waits for it
        self._owner = owner_id
        self._now = clock                  # tests pass in a clock they can move
        self._lock = asyncio.Lock()        # one thing at a time changes a card
        self._question: _EditQuestion | _Draft | None = None
        # card ID -> the warnings the owner was shown on the first tap of Approve, and when.
        self._warned: dict[int, tuple[frozenset[str], datetime]] = {}
        self._sweeper: asyncio.Task | None = None
        self._timers = Timers()            # the countdowns of night cards
        broker.listeners.append(self.on_trade)
        self._register()

    def _register(self) -> None:
        """Say which method handles which message. Only the owner's private chat gets through."""
        router = Router(name="owner")
        router.message.filter(F.from_user.id == self._owner, F.chat.type == "private")
        router.callback_query.filter(F.from_user.id == self._owner)
        commands = {
            "start": self._cmd_start, "help": self._cmd_start, "status": self._cmd_status,
            "settings": self._cmd_settings, "set": self._cmd_set, "auto": self._cmd_auto,
            "pause": self._cmd_pause, "resume": self._cmd_resume, "positions": self._cmd_positions,
            "close": self._cmd_close, "stats": self._cmd_stats, "export": self._cmd_export,
            "trade": self._cmd_trade, "live": self._cmd_live, "paper": self._cmd_paper,
            "cancel": self._cmd_cancel,
        }
        for name, handler in commands.items():
            router.message.register(handler, Command(name))
        router.message.register(self._on_photo, F.photo)
        router.message.register(self._on_text, F.text)
        router.callback_query.register(self._on_button)
        self.dispatcher.include_router(router)
        self.dispatcher.errors.register(self._on_error)

    # ----------------------------------------------------------------------
    # Starting and stopping
    # ----------------------------------------------------------------------

    async def run(self) -> None:
        """Serve the owner until the program is stopped."""
        try:
            await self.start()
            polling = asyncio.create_task(
                self.dispatcher.start_polling(
                    self.bot, allowed_updates=["message", "callback_query"], close_bot_session=False),
                name="telegram-polling",
            )
            try:
                # Shielded: stopping this method must not tear the polling down half-way.
                await asyncio.shield(polling)
            except asyncio.CancelledError:
                # Ctrl+C on Windows arrives here. (On Linux aiogram catches the signal
                # itself and the polling simply ends.) Let it finish in good order
                # first, so nothing is still reading Telegram while the rest closes.
                if not polling.done():
                    try:
                        await self.dispatcher.stop_polling()
                    except RuntimeError:   # it had not got as far as starting
                        polling.cancel()
                await asyncio.gather(polling, return_exceptions=True)
                raise
        finally:
            await self.stop()

    async def start(self) -> None:
        """Get ready: tidy up the cards left from the last run and say hello."""
        # Taps and commands sent while the bot was off are dropped, not acted on late.
        await self.bot.delete_webhook(drop_pending_updates=True)
        await self.bot.set_my_commands([BotCommand(command=name, description=text) for name, text in MENU])
        await self.expire_cards()
        # A countdown is never resumed after a restart: the card waits for Approve.
        async with self._lock:
            stopped = await self._stop_countdowns(STOPPED_BY_RESTART)
        self._sweeper = asyncio.create_task(self._sweep(), name="card-expiry")

        positions = await self.broker.positions()
        waiting = await self.store.waiting_cards()
        lines = [
            f"<b>Kestrel started in {self.broker.mode.upper()} mode.</b>",
            f"Open positions and orders: {len(positions)}. Cards waiting: {len(waiting)}.",
            "Anything you sent while it was off was not acted on.",
        ]
        if stopped:
            lines.append(f"{stopped} night card(s) were counting down when the bot stopped. "
                         "They will not auto-execute; they wait for Approve.")
        if await self.store.is_paused():
            lines.append("Trading is paused. Send /resume to allow executions.")
        settings = self.store.settings
        if settings["AUTO_ENABLED"]:
            lines.append(f"🌙 Night auto mode is on: {window_text(settings)}.")
        try:
            await self.say("\n".join(lines))
        except AiogramError as error:
            log.warning("Could not message the owner (%s). Open the bot in Telegram and press Start.", error)
        self.started.set()

    async def stop(self) -> None:
        await self._timers.cancel_all()
        if self._sweeper is not None:
            self._sweeper.cancel()
            try:
                await self._sweeper
            except asyncio.CancelledError:
                pass
            self._sweeper = None
        await self.bot.session.close()

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_SEC)
            try:
                await self.expire_cards()
            except Exception:
                log.exception("Checking the cards for expiry failed, trying again")

    async def _on_error(self, event: ErrorEvent) -> bool:
        """A handler crashed. Log it and tell the owner, so a failure is never silent."""
        log.error("Handling a Telegram update failed", exc_info=event.exception)
        try:
            await self.say("Something went wrong while handling that. The details are in "
                           "logs/kestrel.log. Check /positions before you try again.")
        except AiogramError:
            pass
        return True

    # ----------------------------------------------------------------------
    # Talking to the owner
    # ----------------------------------------------------------------------

    async def say(self, text: str, **options) -> Message:
        """Send the owner a message. The bot never writes to anyone else."""
        return await self.bot.send_message(self._owner, text, **options)

    async def _answer(self, query: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
        """Answer a button tap. With `alert` the text is a pop-up the owner has to close."""
        try:
            await self.bot.answer_callback_query(
                query.id, text=_clip(text) if text else None, show_alert=alert or None)
        except TelegramBadRequest:
            pass   # the tap is too old for Telegram to take an answer; the card itself still shows the result

    @property
    def _timezone(self) -> str:
        return self.store.settings["TIMEZONE"]

    async def _base(self, pair: str) -> str:
        """The coin of a pair, 'AKE' for AKEUSDT, as Bitunix names it."""
        try:
            rules = await self.market.rules(pair)
        except MarketError:
            rules = None
        return rules.base if rules else pair.removesuffix("USDT")

    # ----------------------------------------------------------------------
    # Cards: drawing them
    # ----------------------------------------------------------------------

    async def open_card(
        self, record: SignalRecord, *, reference: Decimal | None = None, price: Decimal | None = None,
        reply_to: int | None = None,
    ) -> Card:
        """Save and send the card for a signal that was just detected.

        `reference` is the market price when the post went out. When it is not
        given it is looked up: the live price for a post that has just
        arrived, the price of that minute for a late one. `price` is the live
        price, when the caller has just fetched it.
        """
        now = self._now()
        if reference is None:
            try:
                reference = await self.market.price_when_posted(
                    record.signal.pair, record.posted_at, late=record.is_late)
                if not record.is_late:
                    price = reference   # it is the live price: no need to ask Bitunix twice
            except MarketError:
                pass   # not listed, or Bitunix is unreachable: the card will say so
        settings = self.store.settings
        ttl = timedelta(minutes=settings["CARD_TTL_MIN"])
        # Night auto mode: a channel card inside the window counts down, unless something holds it back.
        night = record.source == "channel" and settings["AUTO_ENABLED"] and in_window(now, settings)
        held = hold_reasons(record) if night else []
        card = await self.store.add_card(Card(
            id=0, signal_id=record.id, status=CardStatus.WAITING,
            created_at=now, expires_at=now + ttl, reference=reference,
            night=night and not held, auto_note=held_note(held) if held else "",
        ))
        look = await self._look(card, record, price=price)
        if card.night:
            look = await self._night_look(look)
        card = await self._show(look, reply_to=reply_to)
        if card.auto_at is not None:
            self._timers.start(card.id, (card.auto_at - self._now()).total_seconds(), self._timer_ran_out)
            log.info("Card %d counts down to auto-execute at %s", card.id, card.auto_at.isoformat())
        return card

    async def _night_look(self, look: _Look) -> _Look:
        """A night card, just assessed: start its countdown, or say why it waits for Approve."""
        card, result = look.card, look.result
        if result is not None and any(finding.code == "not_tradable" for finding in result.findings):
            return look   # it can never be placed; the card already says why
        held = hold_reasons(look.record, result, card.edits)
        if held:
            # It waits like a daytime card, so it plans with the daytime amount. Drawn again for that.
            card = replace(card, night=False, auto_note=held_note(held))
            return await self._look(card, look.record, price=result.price if result else None)
        seconds = self.store.settings["AUTO_TIMEOUT_SEC"]
        return replace(look, card=replace(card, auto_at=self._now() + timedelta(seconds=seconds)))

    async def _look(self, card: Card, record: SignalRecord | None = None, *,
                    price: Decimal | None = None, auto: bool = False) -> _Look:
        """Assess a card's signal as things stand right now, and draw the card's body.

        `auto` adds the guards that only bind auto mode, for an auto-execution.
        """
        record = record or await self.store.get_signal(card.signal_id)
        settings = self.store.settings
        result, base, problem = None, "", ""
        try:
            now = self._now()
            tonight = await self.store.count_auto_executed(window_opened(now, settings)) if auto else 0
            account = await load_account(self.broker, self.store, auto_trades_tonight=tonight, now=now)
            result = await assess(
                record.signal, settings=settings, market=self.market, account=account,
                edits=card.edits, reference=card.reference, price=price,
                manual=record.source == "manual", night=card.night, auto=auto,
            )
            base = await self._base(record.signal.pair)
        except MarketError as error:
            problem = (f"Bitunix could not be reached, so the plan could not be worked out ({error}). "
                       "Tap a button to try again.")
        body = card_body(record, result, mode=self.broker.mode, timezone_name=self._timezone,
                         now=self._now(), base=base, channel=self.channel_name, problem=problem)
        return _Look(replace(card, text=body), record, result, base)

    async def _show(self, look: _Look, reply_to: int | None = None) -> Card:
        """Send the card, or redraw it in place when it is already in the chat. Saves it either way."""
        card = look.card
        buttons = card_buttons(card, look.result, warned=card.id in self._warned)
        if card.message_id is None:
            reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
            sent = await self.say(card_message(card, self._timezone),
                                  reply_markup=self._markup(buttons), reply_parameters=reply)
            card = replace(card, chat_id=sent.chat.id, message_id=sent.message_id, sent_at=self._now())
            await self.store.save_card(card)
            signal = look.record.signal
            log.info("Card %d sent: %s %s (signal %d, %s)", card.id, signal.pair, signal.direction.value,
                     look.record.id, look.record.source)
        else:
            await self.store.save_card(card)   # saved first: the database must be right even if Telegram fails
            await self._redraw(card, buttons)
        return card

    async def _redraw(self, card: Card, buttons: list[list[Button]]) -> None:
        """Replace the card's message in the chat with its current text and buttons."""
        try:
            await self.bot.edit_message_text(
                text=card_message(card, self._timezone), chat_id=card.chat_id,
                message_id=card.message_id, reply_markup=self._markup(buttons))
        except AiogramError as error:
            # The card is already saved, so a redraw that fails is not worth stopping
            # for: the owner deleted the message, or Telegram is out of reach for a
            # moment. "message is not modified" only means it already looks like this.
            if "not modified" not in str(error):
                log.warning("Could not redraw card %d: %s", card.id, error)

    @staticmethod
    def _markup(buttons: list[list[Button]]) -> InlineKeyboardMarkup | None:
        if not buttons:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=button.text, callback_data=button.data) for button in row]
            for row in buttons
        ])

    # ----------------------------------------------------------------------
    # Cards: closing them
    # ----------------------------------------------------------------------

    async def _close(self, card: Card, status: CardStatus, when: datetime, **changes) -> Card:
        """Mark a card executed, rejected or expired, and take its buttons away."""
        card = replace(card, status=status, closed_at=when, auto_at=None, **changes)
        self._timers.cancel(card.id)
        await self.store.save_card(card)
        log.info("Card %d is now %s", card.id, status.value)
        self._warned.pop(card.id, None)
        if isinstance(self._question, _EditQuestion) and self._question.card_id == card.id:
            self._question = None
        if card.message_id is not None:
            await self._redraw(card, [])
        return card

    async def expire_cards(self) -> int:
        """Close every waiting card whose time is up. Returns how many were closed."""
        async with self._lock:
            now, count = self._now(), 0
            for card in await self.store.waiting_cards():
                if now >= card.expires_at:
                    await self._close(card, CardStatus.EXPIRED, card.expires_at)
                    await self.store.log_event("card_expired", "Card expired without an answer",
                                               signal_id=card.signal_id, data={"card_id": card.id})
                    count += 1
            return count

    async def _waiting_card(self, card_id: int) -> Card | None:
        """The card, if its buttons still count. A card past its time is expired here and now."""
        card = await self.store.get_card(card_id)
        if card is None or card.status is not CardStatus.WAITING:
            return None
        if self._now() >= card.expires_at:
            await self._close(card, CardStatus.EXPIRED, card.expires_at)
            return None
        return card

    async def signal_edited(self, signal_id: int, *, reference: Decimal | None = None,
                            new_reference: bool = False) -> int:
        """The channel edited the post behind a signal: redraw its waiting cards with the new values.

        The owner's own edits on the card stay. `new_reference` replaces the
        card's price at the time of the post with `reference`, for an edit
        that changed the pair. Returns how many cards were redrawn.
        """
        count = 0
        async with self._lock:
            for card in await self.store.cards_for_signal(signal_id):
                card = await self._waiting_card(card.id)
                if card is None:
                    continue
                if new_reference:
                    card = replace(card, reference=reference)
                if card.auto_at is not None:   # the owner has not seen the new values: no auto-execution
                    card = self._stopped(card, STOPPED_BY_EDIT)
                self._warned.pop(card.id, None)   # the plan changed, so an earlier warning no longer covers it
                card = await self._show(await self._look(card))
                await self.reply_to_card(card, "The channel edited this post. The card above now shows the new values.")
                log.info("Card %d redrawn after the post was edited", card.id)
                count += 1
        return count

    async def stop_countdown(self, signal_id: int) -> int:
        """The channel edited the post into something that is no longer a signal: stop its cards' countdowns.

        Returns how many were stopped.
        """
        count = 0
        async with self._lock:
            for card in await self.store.cards_for_signal(signal_id):
                card = await self._waiting_card(card.id)
                if card is not None and card.auto_at is not None:
                    await self._save_and_redraw(self._stopped(card, STOPPED_BY_EDIT))
                    count += 1
        return count

    def _stopped(self, card: Card, note: str) -> Card:
        """The card with its countdown stopped, and a note saying why. It still has to be saved."""
        self._timers.cancel(card.id)
        log.info("Card %d will not auto-execute: %s", card.id, note)
        return replace(card, auto_at=None, auto_note=note)

    async def _save_and_redraw(self, card: Card) -> None:
        """Save a card and redraw it from its saved body, without fetching new prices."""
        await self.store.save_card(card)
        if card.message_id is not None:
            await self._redraw(card, card_buttons(card, None, warned=card.id in self._warned))

    async def _stop_countdowns(self, note: str) -> int:
        """Stop every countdown that runs. The caller holds the lock. Returns how many were stopped."""
        count = 0
        for card in await self.store.waiting_cards():
            if card.auto_at is not None:
                await self._save_and_redraw(self._stopped(card, note))
                await self.store.log_event("auto_stopped", note, signal_id=card.signal_id,
                                           data={"card_id": card.id})
                count += 1
        return count

    async def reply_to_card(self, card: Card, text: str) -> None:
        """Send the owner a message that hangs under a card."""
        reply = (ReplyParameters(message_id=card.message_id, allow_sending_without_reply=True)
                 if card.message_id else None)
        await self.say(text, reply_parameters=reply)

    def _extended(self, card: Card) -> Card:
        """The card with its time to live started again: the owner is working on it."""
        ttl = timedelta(minutes=self.store.settings["CARD_TTL_MIN"])
        return replace(card, expires_at=self._now() + ttl)

    # ----------------------------------------------------------------------
    # Cards: the buttons
    # ----------------------------------------------------------------------

    async def _on_button(self, query: CallbackQuery) -> None:
        action, _, rest = (query.data or "").partition(":")
        card_id, _, field = rest.partition(":")
        async with self._lock:
            card = await self._waiting_card(int(card_id)) if card_id.isdigit() else None
            counting = card is not None and card.auto_at is not None and action in ("approve", "reject", "edit")
            if counting:
                # Any tap stops the countdown for good. The card then behaves like a daytime card.
                card = self._stopped(card, STOPPED_BY_TAP)
                await self.store.save_card(card)
            if card is None:
                await self._answer(query, "This card is closed.", alert=True)
            elif action == "approve":
                await self._approve(query, card)
            elif action == "reject":
                await self._close(card, CardStatus.REJECTED, self._now())
                await self.store.log_event("card_rejected", "Card rejected by the owner",
                                           signal_id=card.signal_id, data={"card_id": card.id})
                await self._answer(query, "Rejected.")
            elif action == "edit" and field in FIELDS:
                card = self._extended(card)
                if counting:   # the countdown line must go now, not only when the new value comes
                    await self._save_and_redraw(card)
                else:
                    await self.store.save_card(card)
                self._question = _EditQuestion(card.id, field)
                await self._answer(query)
                pair = (await self.store.get_signal(card.signal_id)).signal.pair
                await self.say(f"{pair}: {_EDIT_PROMPTS[field]}\n"
                               "Send <code>reset</code> to undo your own edit, or /cancel to leave it as it is.")
            else:
                await self._answer(query)

    async def _approve(self, query: CallbackQuery, card: Card) -> None:
        """Approve was tapped: run every check again at this moment, then place the order."""
        tapped = self._now()
        # The card's time starts again, like after an edit: a tap that is answered
        # with a warning must leave the owner time to read it and tap again.
        look = await self._look(self._extended(card))
        result = look.result
        if result is None:
            await self._show(look)
            await self._answer(query, "Bitunix could not be reached. Nothing was placed. Try again.", alert=True)
            return

        stops = result.blocking(confirmed=self._is_second_tap(card.id, result, tapped))
        refusals = [finding for finding in stops if finding.severity is Severity.REFUSE]
        if refusals or result.plan is None:
            self._warned.pop(card.id, None)
            log.info("Approve of card %d refused: %s", card.id, ", ".join(f.code for f in refusals))
            await self._show(look)
            await self._answer(query, "Cannot be placed: " + refusals[0].message, alert=True)
            return
        if stops:   # warnings the owner has not confirmed yet
            log.info("Approve of card %d needs a second tap: %s", card.id, ", ".join(f.code for f in stops))
            self._warned[card.id] = (frozenset(finding.code for finding in stops), tapped)
            await self._show(look)   # the button now reads "Approve anyway"
            await self._answer(query, f"Warning: {stops[0].message} Tap “Approve anyway” to go ahead.",
                               alert=True)
            return

        try:
            trade = await self.broker.open(result.plan, card.signal_id)
        except BrokerError as error:
            await self._show(look)
            await self._answer(query, f"The order was not placed: {error}", alert=True)
            return
        card = await self._close(look.card, CardStatus.EXECUTED, self._now(),
                                 approved_at=tapped, trade_id=trade.id)
        await self._answer(query, "Order placed.")
        record = look.record
        stages = [("posted", record.posted_at), ("detected", record.detected_at), ("card sent", card.sent_at),
                  ("approved", card.approved_at), ("order confirmed", card.closed_at)]
        await self.say(opened_text(trade, look.base, self._timezone, stages))

    def _is_second_tap(self, card_id: int, result: Assessment, now: datetime) -> bool:
        """True when the owner has already been shown every warning this plan carries, a moment ago."""
        if card_id not in self._warned:
            return False
        shown, when = self._warned[card_id]
        warnings = {finding.code for finding in result.findings if finding.severity is Severity.CONFIRM}
        return warnings <= shown and now - when <= CONFIRM_WINDOW

    # ----------------------------------------------------------------------
    # Night auto mode: a countdown that ran out
    # ----------------------------------------------------------------------

    async def fire_due(self) -> int:
        """Auto-execute every night card whose countdown has run out. Returns how many were placed.

        The timers call this. Each card is read afresh, so a countdown that a
        tap or /auto off stopped a moment ago does not fire.
        """
        placed = 0
        async with self._lock:
            for waiting in await self.store.waiting_cards():
                card = await self._waiting_card(waiting.id)
                if card is not None and card.auto_at is not None and self._now() >= card.auto_at:
                    placed += await self._auto_execute(card)
        return placed

    async def _timer_ran_out(self) -> None:
        """What a countdown calls when it ends. A failure is told to the owner, never left silent."""
        try:
            await self.fire_due()
        except Exception:
            log.exception("Auto-executing a night card failed")
            try:
                await self.say("⚠️ Auto-executing a night card failed. The details are in logs/kestrel.log. "
                               "Check /positions, then the card.")
            except AiogramError:
                pass

    async def _auto_execute(self, card: Card) -> int:
        """Place a night card nobody touched, if every guard passes. Returns 1 if it was placed, else 0."""
        fired = self._now()
        card = replace(card, auto_at=None)
        reason, loss_limit = "", False
        if not self.store.settings["AUTO_ENABLED"]:
            look, reason = await self._look(card), "auto mode is off"
        else:
            look = await self._look(card, auto=True)
            result = look.result
            held = hold_reasons(look.record, result, card.edits)
            if result is None:
                reason = "Bitunix could not be reached"
            elif held:
                reason = "; ".join(held)
            else:
                stops = result.blocking(auto=True)
                loss_limit = any(finding.code == "daily_loss" for finding in stops)
                if stops:
                    reason = stops[0].message.rstrip(".")
                elif result.plan is None:
                    reason = "there is no plan"
        trade = None
        if not reason:
            try:
                trade = await self.broker.open(look.result.plan, card.signal_id)
            except BrokerError as error:
                reason = f"the order was not placed: {error}"

        if trade is None:
            log.info("Card %d was not auto-executed: %s", card.id, reason)
            note = f"🌙 Auto mode did not place this trade: {reason}. The card waits for your answer."
            await self._show(replace(look, card=replace(look.card, auto_note=note)))
            await self.store.log_event("auto_skipped", f"Not auto-executed: {reason}",
                                       signal_id=card.signal_id, data={"card_id": card.id})
            if loss_limit:
                await self._switch_off_for_loss()
            return 0

        card = await self._close(look.card, CardStatus.EXECUTED, self._now(),
                                 trade_id=trade.id, auto_executed=True)
        await self.store.log_event("auto_executed", f"Auto-executed {trade.pair} {trade.direction.value}",
                                   signal_id=card.signal_id, data={"card_id": card.id, "trade_id": trade.id})
        record = look.record
        stages = [("posted", record.posted_at), ("detected", record.detected_at), ("card sent", card.sent_at),
                  ("auto timer ran out", fired), ("order confirmed", card.closed_at)]
        await self.say("🌙 <b>Night auto mode placed this trade.</b> Nobody tapped the card within "
                       f"{self.store.settings['AUTO_TIMEOUT_SEC']} s.\n\n"
                       + opened_text(trade, look.base, self._timezone, stages))
        return 1

    async def _switch_off_for_loss(self) -> None:
        """DAILY_LOSS_LIMIT_USDT is reached: auto mode switches off until the owner turns it on again.

        The caller holds the lock.
        """
        settings = self.store.settings
        if not settings["AUTO_ENABLED"]:
            return
        await self.store.set_setting("AUTO_ENABLED", "false")
        account = await load_account(self.broker, self.store, now=self._now())
        await self.store.log_event("auto_off", "Auto mode switched off: DAILY_LOSS_LIMIT_USDT reached",
                                   data={"loss_today": str(account.loss_today)})
        log.warning("Auto mode switched off: today's loss %s reached DAILY_LOSS_LIMIT_USDT", account.loss_today)
        stopped = await self._stop_countdowns(STOPPED_BY_LOSS)
        lines = [f"🌙 <b>Auto mode switched itself off.</b> Today's loss is {usdt(account.loss_today)}, and "
                 f"DAILY_LOSS_LIMIT_USDT is {plain(settings['DAILY_LOSS_LIMIT_USDT'])} USDT.",
                 "Every card now waits for Approve. Send /auto on to turn auto mode back on."]
        if stopped:
            lines.append(f"{stopped} card(s) stopped counting down.")
        await self.say("\n".join(lines))

    async def _take_edit(self, question: _EditQuestion, text: str) -> None:
        """The owner's answer to an edit button: check it, save it, redraw the card."""
        card = await self._waiting_card(question.card_id)
        if card is None:
            self._question = None
            await self.say("That card is closed, so nothing was changed.")
            return
        try:
            edits = apply_edit(card.edits, question.field, text)
        except ValueError as error:
            await self.say(f"{error} Send it again, or /cancel.")
            return

        self._question = None
        look = await self._look(replace(self._extended(card), edits=edits))
        unusable = [finding for finding in (look.result.findings if look.result else ())
                    if finding.code == f"{question.field}_edit_unused"]
        if unusable:   # not saved: the card keeps the value it had
            await self.say(escape(unusable[0].message))
            return
        self._warned.pop(card.id, None)   # the plan changed, so an earlier warning no longer covers it
        log.info("Card %d edited: %s = %s", card.id, question.field, text.strip())
        await self._show(look)
        await self.say(f"{FIELDS[question.field]} changed. The card above is updated.")

    # ----------------------------------------------------------------------
    # Trade reports (the broker calls this)
    # ----------------------------------------------------------------------

    async def on_trade(self, trade: Trade) -> None:
        """Tell the owner when an order fills later, a position closes, or an order is cancelled.

        The placing of an order is not reported from here: `_approve` does
        that itself, because it knows the time each stage took.
        """
        if trade.book is not Book.OWNER:
            return
        if trade.status is TradeStatus.PENDING or (
                trade.status is TradeStatus.OPEN and trade.opened_at == trade.created_at):
            return
        if trade.status is TradeStatus.OPEN:
            text = opened_text(trade, await self._base(trade.pair), self._timezone)
        elif trade.status is TradeStatus.CLOSED:
            text = closed_text(trade)
        else:
            text = cancelled_text(trade)
        await self.say(text)
        if trade.status is TradeStatus.CLOSED and trade.pnl is not None and trade.pnl < 0:
            await self._check_loss_limit()

    async def _check_loss_limit(self) -> None:
        """After a losing trade: switch auto mode off if today's loss has reached DAILY_LOSS_LIMIT_USDT."""
        settings = self.store.settings
        if not settings["AUTO_ENABLED"]:
            return
        account = await load_account(self.broker, self.store, now=self._now())
        if account.loss_today >= settings["DAILY_LOSS_LIMIT_USDT"]:
            async with self._lock:
                await self._switch_off_for_loss()

    # ----------------------------------------------------------------------
    # Manual trades
    # ----------------------------------------------------------------------

    async def _cmd_trade(self, message: Message, command: CommandObject) -> None:
        # A photo whose caption starts with /trade lands here too.
        await self._manual(command.args or "", message)

    async def _on_photo(self, message: Message) -> None:
        await self._manual(message.caption or "", message)

    async def _manual(self, text: str, message: Message) -> None:
        if not text.strip():
            await self.say("Send /trade followed by the trade, for example:\n"
                           f"<code>/trade {TRADE_EXAMPLE}</code>\n"
                           "A photo with that text as its caption works too.")
            return
        reply_to = message.message_id if message.photo else None
        await self._draft(_Draft(text.strip(), message.date, reply_to))

    async def _draft(self, draft: _Draft) -> None:
        """Turn a manual trade's text into a card, asking for the pair or the direction if it lacks one."""
        symbols = self.market.symbols or None   # no list yet (Bitunix unreachable at startup): accept any coin
        text = draft.text
        result = parse_post(text, symbols)
        if result.signal is None:
            pair, direction = stated_parts(text, symbols)
            pair, direction = draft.pair or pair, draft.direction or direction
            if pair is None:
                self._question = replace(draft, asking="pair", direction=direction)
                await self.say("Which pair is this trade for? For example <code>AKE</code>. Or /cancel.")
                return
            if direction is None:
                self._question = replace(draft, asking="direction", pair=pair)
                await self.say(f"{pair}: long or short? Or /cancel.")
                return
            # Put what is now known on a first line of its own, where the parser cannot miss it.
            text = f"{pair.removesuffix('USDT')}/USDT {direction.value.lower()}\n{text}"
            result = parse_post(text, symbols)
        self._question = None
        if result.signal is None:
            await self.say(f"I could not read that as a trade ({escape(result.reason)}). "
                           f"Write it like this:\n<code>/trade {TRADE_EXAMPLE}</code>")
            return

        now = self._now()
        signal_id = await self.store.add_signal(
            result.signal, source="manual", raw_text=text, posted_at=draft.posted_at,
            detected_at=now, is_late=now - draft.posted_at > LATE_AFTER,
        )
        record = await self.store.get_signal(signal_id)
        await self.open_card(record, reply_to=draft.reply_to)

    async def _take_draft_answer(self, draft: _Draft, message: Message) -> None:
        answer = message.text.strip()
        if draft.asking == "pair":
            pair = normalize_pair(answer)
            if pair is None:
                await self.say("That does not look like a pair. Send something like <code>AKE</code> "
                               "or <code>AKE/USDT</code>, or /cancel.")
                return
            draft = replace(draft, pair=pair)
        else:
            direction = _DIRECTION_ANSWERS.get(answer.lower())
            if direction is None:
                await self.say("Send <code>long</code> or <code>short</code>, or /cancel.")
                return
            draft = replace(draft, direction=direction)
        # The trade is complete from this answer on, so this is when it was "posted".
        await self._draft(replace(draft, posted_at=message.date))

    async def _on_text(self, message: Message) -> None:
        """A message that is not a known command: the answer to a question, or something to explain."""
        text = message.text.strip()
        question = self._question
        if text.startswith("/"):
            await self.say("I do not know that command. Send /start for the list.")
        elif isinstance(question, _EditQuestion):
            async with self._lock:
                await self._take_edit(question, text)
        elif isinstance(question, _Draft):
            await self._take_draft_answer(question, message)
        else:
            await self.say("To make a trade card, send /trade followed by the trade, or a photo "
                           "with the trade as its caption. /start lists the commands.")

    async def _cmd_cancel(self, message: Message) -> None:
        if self._question is None:
            await self.say("There is nothing to cancel.")
        else:
            self._question = None
            await self.say("Cancelled. Nothing was changed.")

    # ----------------------------------------------------------------------
    # Commands
    # ----------------------------------------------------------------------

    async def _cmd_start(self, message: Message) -> None:
        mode = self.broker.mode.upper()
        real = "No real orders are placed." if self.broker.mode == "paper" else "Orders are REAL."
        await self.say("\n".join([
            f"<b>Kestrel is running in {mode} mode.</b> {real}",
            "",
            "I send a card for every signal. Nothing is traded until you tap Approve on it, "
            "except by night auto mode when you have switched it on (/auto).",
            "",
            "<b>Make a card yourself</b>",
            f"/trade {TRADE_EXAMPLE}",
            "A photo with that text as its caption works too.",
            "",
            "<b>Look</b>",
            "/status  /positions  /stats  /export  /settings",
            "",
            "<b>Change</b>",
            "/set KEY value: change a setting",
            "/close PAIR: close a position at the market price",
            "/pause and /resume: the kill switch",
            "/auto on, /auto off: night auto mode",
            "/paper, /live confirm: the trading mode",
        ]))

    async def _cmd_status(self, message: Message) -> None:
        settings = self.store.settings
        mode = self.broker.mode
        positions = await self.broker.positions()
        pairs = ", ".join(trade.pair for trade in positions)
        today = await self.store.realised_pnl(
            Book.OWNER, mode=mode, since=day_start(self._now(), self._timezone))
        auto = await self._auto_state()
        await self.say("\n".join([
            f"<b>Mode: {mode.upper()}</b>" + (" (no real orders)" if mode == "paper" else ""),
            ("Trading: <b>PAUSED</b>. Nothing executes until /resume."
             if await self.store.is_paused() else "Trading: on"),
            f"Auto mode: {auto}",
            "Channel: " + (escape(f"{self.channel_name or 'the signal channel'}, {self.channel_status}")
                           if self.channel_status else "not watched (the listener is off)"),
            f"Open positions and orders: {len(positions)} of {settings['MAX_OPEN_POSITIONS']}"
            + (f" ({pairs})" if pairs else ""),
            f"Cards waiting: {len(await self.store.waiting_cards())}",
            f"Free balance: {usdt(await self.broker.balance())}",
            f"Result today: {signed(today)}",
        ]))

    async def _auto_state(self) -> str:
        """One line for /status: is auto mode on, is it night now, and how much of tonight's room is used."""
        settings = self.store.settings
        if not settings["AUTO_ENABLED"]:
            return "off"
        now = self._now()
        inside = "inside it now" if in_window(now, settings) else "outside it now"
        tonight = await self.store.count_auto_executed(window_opened(now, settings))
        counting = sum(1 for card in await self.store.waiting_cards() if card.auto_at is not None)
        return (f"on, window {window_text(settings)}, {inside}. Auto trades tonight: {tonight} of "
                f"{settings['MAX_AUTO_TRADES_PER_NIGHT']}. Cards counting down: {counting}")

    async def _cmd_settings(self, message: Message) -> None:
        changed = self.store.changed_settings()
        lines = ["<b>Settings</b> (* = changed from the placeholder)"]
        for key, value in self.store.settings.items():
            lines.append(f"<code>{key}</code> = {escape(setting_text(value))}" + (" *" if key in changed else ""))
        lines += [f"⚠️ {escape(problem)}" for problem in check_settings(self.store.settings)]
        lines += ["", "Change one with /set KEY value. /set KEY alone explains it."]
        await self.say("\n".join(lines))

    async def _cmd_set(self, message: Message, command: CommandObject) -> None:
        parts = (command.args or "").split(maxsplit=1)
        if not parts:
            await self.say("Use it like this: <code>/set DEFAULT_AMOUNT_USDT 10</code>\n/settings lists every setting.")
            return
        key = parts[0].upper()
        if key not in SETTINGS:
            await self.say(f"There is no setting called {escape(key)}. /settings lists them.")
            return
        setting = SETTINGS[key]
        if len(parts) == 1:
            await self.say(f"<code>{key}</code> = {escape(setting_text(self.store.settings[key]))}\n"
                           f"{escape(setting.help)}\nPlaceholder: {escape(setting.default)}")
            return
        if setting.locked:
            await self.say(f"{key} cannot be changed with /set. {escape(setting.help)}")
            return
        try:
            value = await self.store.set_setting(key, parts[1])
        except ValueError as error:
            await self.say(f"Not changed: {escape(str(error))}.")
            return
        await self.store.log_event("setting_changed", f"{key} set to {setting_text(value)}")
        lines = [f"<code>{key}</code> is now {escape(setting_text(value))}."]
        if key == "AUTO_ENABLED" and value is False:
            async with self._lock:
                if stopped := await self._stop_countdowns(STOPPED_BY_SWITCH):
                    lines.append(f"{stopped} card(s) stopped counting down.")
        lines += [f"⚠️ {escape(problem)}" for problem in check_settings(self.store.settings)]
        await self.say("\n".join(lines))

    async def _cmd_auto(self, message: Message, command: CommandObject) -> None:
        choice = (command.args or "").strip().lower()
        if choice not in ("on", "off"):
            state = "on" if self.store.settings["AUTO_ENABLED"] else "off"
            await self.say(f"Auto mode is {state}. Send /auto on or /auto off.")
            return
        await self.store.set_setting("AUTO_ENABLED", choice)
        await self.store.log_event("setting_changed", f"AUTO_ENABLED set to {choice}")
        if choice == "off":
            async with self._lock:
                stopped = await self._stop_countdowns(STOPPED_BY_SWITCH)
            await self.say("Auto mode is switched off. Every card waits for Approve."
                           + (f" {stopped} card(s) stopped counting down." if stopped else ""))
            return
        await self.say(await self._auto_on_text())

    async def _auto_on_text(self) -> str:
        """What /auto on answers: the settings auto mode will use, so the owner can check them."""
        settings = self.store.settings
        now = self._now()
        lines = [
            "🌙 <b>Auto mode is switched on.</b>",
            f"Window: {window_text(settings)}. " + ("It is inside the window now." if in_window(now, settings)
                                                     else "It is outside the window now."),
            f"A channel card that arrives in the window is placed after {settings['AUTO_TIMEOUT_SEC']} s "
            f"if you do not tap it, with {plain(settings['NIGHT_AMOUNT_USDT'])} USDT (NIGHT_AMOUNT_USDT), "
            "and only if every guard passes. Any tap stops the countdown.",
            f"At most {settings['MAX_AUTO_TRADES_PER_NIGHT']} auto trades per night (MAX_AUTO_TRADES_PER_NIGHT). "
            "Auto mode switches itself off when today's loss reaches "
            f"{plain(settings['DAILY_LOSS_LIMIT_USDT'])} USDT (DAILY_LOSS_LIMIT_USDT).",
            "Never auto-executed: manual cards, LATE cards, an inferred pair or direction, a signal whose own SL "
            'was on the wrong side of the entry, and a "sell" with no TP and no SL.',
        ]
        account = await load_account(self.broker, self.store, now=now)
        if account.loss_today >= settings["DAILY_LOSS_LIMIT_USDT"]:
            lines.append(f"⚠️ Today's loss ({usdt(account.loss_today)}) has already reached the limit, so auto "
                         "trades are refused until midnight, and the first one refused switches auto mode off again.")
        lines += [f"⚠️ {escape(problem)}" for problem in check_settings(settings)]
        lines.append("/settings shows every setting. /auto off switches it off.")
        return "\n".join(lines)

    async def _cmd_pause(self, message: Message) -> None:
        await self.store.set_paused(True)
        await self.store.log_event("paused", "Trading paused by the owner")
        await self.say("<b>Paused.</b> Nothing will execute until /resume. "
                       "Open positions keep their TP and SL, and /close still works.")

    async def _cmd_resume(self, message: Message) -> None:
        await self.store.set_paused(False)
        await self.store.log_event("resumed", "Trading resumed by the owner")
        await self.say("Resumed. Approved cards execute again.")

    async def _cmd_positions(self, message: Message) -> None:
        trades = await self.broker.positions()
        try:
            prices = await self.market.prices(trade.pair for trade in trades)
        except MarketError:
            prices = {}
        await self.say(positions_text(trades, prices, self._now(), self._timezone))

    async def _cmd_close(self, message: Message, command: CommandObject) -> None:
        pair = normalize_pair(command.args or "")
        if pair is None:
            await self.say("Say which pair, for example <code>/close AKE</code>. /positions shows what is open.")
            return
        try:
            done = await self.broker.close(pair)
        except BrokerError as error:
            await self.say(f"{pair} was not closed: {escape(str(error))}")
            return
        if done is None:
            await self.say(f"There is no position or order on {pair}.")
        # When something was closed, the broker has already called `on_trade`, which reported it.

    async def _cmd_stats(self, message: Message) -> None:
        mode = self.broker.mode
        # The baseline book is always traded on paper, whatever the mode.
        await self.say(stats_text(
            mode=mode,
            channel_signals=await self.store.count_signals("channel"),
            manual_signals=await self.store.count_signals("manual"),
            owner=summarise(await self.store.closed_trades(Book.OWNER, mode=mode)),
            baseline=summarise(await self.store.closed_trades(Book.BASELINE, mode="paper")),
            owner_open=len(await self.store.active_trades(mode=mode, book=Book.OWNER)),
            baseline_open=len(await self.store.active_trades(mode="paper", book=Book.BASELINE)),
        ))

    async def _cmd_export(self, message: Message) -> None:
        signals = await self.store.all_signals()
        trades = await self.store.all_trades()
        stamp = self._now().strftime("%Y%m%d_%H%M")
        files = [
            (f"kestrel_signals_{stamp}.csv", signals_csv(signals, await self.store.price_ranges()),
             f"Signals: {len(signals)}"),
            (f"kestrel_trades_{stamp}.csv", trades_csv(trades, await self.store.auto_trade_ids()),
             f"Trades of both books: {len(trades)}. The signal_id column links to the signals file."),
        ]
        for name, text, caption in files:
            # utf-8-sig, so that Excel shows the emoji and accents of a post correctly
            await self.bot.send_document(
                self._owner, BufferedInputFile(text.encode("utf-8-sig"), filename=name), caption=caption)

    async def _cmd_live(self, message: Message) -> None:
        await self.say("Live trading is not built yet. It is Milestone 6, and it will also need "
                       "LIVE_ENABLED=true in .env. The bot stays in paper mode and places no real orders.")

    async def _cmd_paper(self, message: Message) -> None:
        await self.store.set_setting("MODE", "paper")
        await self.say("Paper mode is on. No real orders are placed.")
