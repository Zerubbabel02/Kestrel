"""The control bot: the owner's remote control, in a private Telegram chat.

It sends a card for every signal, takes the owner's edits, and places the
trade when the owner taps Approve. It also answers the commands (/status,
/set, /stats and the rest). It talks to one person only: the Telegram user
whose ID is OWNER_ID. Everyone else is ignored without a reply.

The life of a card:

    open_card   the card is saved and sent, as a picture with a caption and its buttons
    edit        a button asks for a value; the owner's next message is the answer
    approve     the guards run again at that moment, then the broker opens the trade
    reject      the card is closed
    expire      a card not answered within CARD_TTL_MIN is closed and can never execute
    auto        a night card that nobody touched for AUTO_TIMEOUT_SEC is placed
                by night auto mode, if every guard passes (see `auto.py`)

Once its order is placed, the card's message follows the trade: its caption
is edited to show the open position (with 🔄 Refresh and ✋ Close now), and
then how it closed. A closed trade also gets a result picture of its own.

Nothing in this file decides whether a trade is sound. `risk.assess` does
that, each time a card is drawn and once more at the moment of Approve or of
an auto-execution. Which cards may auto-execute is decided in `auto.py`.
The words of every message are in `cards.py`, and the pictures are drawn
in `picture.py`. A picture that cannot be drawn or sent is never a reason to
lose a message: the same caption is then sent as plain text.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path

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
    InputMediaPhoto,
    Message,
    ReplyParameters,
)

from .auto import Timers, held_note, hold_reasons, in_window, window_opened, window_text
from .brokers.base import Broker, BrokerError
from .brokers.bitunix import LiveBroker
from .cards import (
    CAPTION_LIMIT,
    FIELDS,
    SHARE_CAPTION,
    Button,
    Desk,
    card_body,
    card_buttons,
    card_message,
    close_buttons,
    close_question,
    edit_done,
    edit_prompt,
    night_picture,
    pair_name,
    positions_text,
    result_buttons,
    result_caption,
    result_event,
    result_picture,
    share_buttons,
    share_picture_buttons,
    share_question,
    signal_picture,
    start_buttons,
    start_caption,
    status_buttons,
    status_caption,
    status_picture,
    trade_buttons,
    trade_caption,
    tree,
    untradable,
    update_buttons,
    update_results,
    visible_length,
    why_text,
    window_hours,
    with_results,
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
    usdt,
)
from .parser import normalize_pair, parse_post, stated_parts
from .picture import Gallery, Picture, WelcomePicture, render
from .risk import Assessment, assess, check_settings, day_start, load_account, loss_today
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
STOPPED_BY_MODE = ("🌙 The mode changed between paper and live, so this card will not auto-execute. "
                   "It waits for your answer.")
STOPPED_BY_LOSS = ("🌙 Auto mode switched itself off (DAILY_LOSS_LIMIT_USDT), so this card will not "
                   "auto-execute. It waits for your answer.")
# What the Why ✱ pop-up adds when the tap stopped a countdown.
WHY_STOPPED = "🌙 The timer stopped. This card now waits for your Approve."

# The command menu Telegram shows when the owner types "/".
MENU = [
    ("status", "Mode, balance and open trades"),
    ("positions", "Open trades and waiting orders"),
    ("close", "Stop a trade now: /close JCT"),
    ("trade", "Make a trade card yourself"),
    ("stats", "Your results so far"),
    ("card", "A picture of a trade to share: /card JCT"),
    ("auto", "Night auto mode: /auto on or /auto off"),
    ("pause", "Kill switch: nothing executes"),
    ("resume", "Allow trades again"),
    ("settings", "See every setting"),
    ("set", "Change a setting: /set KEY value"),
    ("paper", "Switch to paper mode"),
    ("live", "Switch to live mode: /live confirm"),
    ("export", "Your signals and trades as files"),
    ("cancel", "Drop the question the bot asked"),
    ("start", "Home screen and the list of commands"),
]

_EDIT_NAMES = {"amount": "amount", "leverage": "leverage", "entry": "entry",
               "tp": "take_profit", "sl": "stop_loss"}   # button name -> field of Edits
_DIRECTION_ANSWERS = {"long": Direction.LONG, "buy": Direction.LONG,
                      "short": Direction.SHORT, "sell": Direction.SHORT}
_CARD_ACTIONS = ("approve", "reject", "edit", "why")   # buttons on a waiting card; any of them stops a countdown


# --------------------------------------------------------------------------
# Reading what the owner typed
# --------------------------------------------------------------------------

def apply_edit(edits: Edits, field: str, text: str) -> Edits:
    """The card's edits with one value changed to what the owner typed.

    `field` is the button's name: amount, leverage, entry, tp or sl.
    `reset` takes the owner's edit away again, so the card goes back to the
    signal's own value or the default. A TP may also be a profit % of the
    margin ("600%"), kept as that %. Raises ValueError, with a sentence fit
    to show the owner, when the text is not a usable value.
    """
    name = _EDIT_NAMES[field]
    text = text.strip().lower()
    if text == "reset":
        return replace(edits, **{name: None}, **({"tp_pct": None} if field == "tp" else {}))
    if field == "tp" and text.endswith("%"):
        try:
            pct = Decimal(text.removesuffix("%").strip().removeprefix("+"))
        except InvalidOperation:
            pct = None
        if pct is None or not pct.is_finite() or pct <= 0:
            raise ValueError("That is not a profit % above zero, like 600%.")
        return replace(edits, take_profit=None, tp_pct=pct)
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
        wanted = {"entry": "a number above zero, or market",
                  "tp": "a price above zero, or a profit % like 600%"}.get(field, "a number above zero")
        raise ValueError(f"That is not {wanted}.")
    return replace(edits, **{name: value}, **({"tp_pct": None} if field == "tp" else {}))


@dataclass(frozen=True)
class _EditQuestion:
    """The bot has asked for a new value for one field of one card."""

    card_id: int
    field: str
    prompt_id: int | None = None      # the question's message, which carries the Keep button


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


def _closed_word(before: Trade, done: Trade) -> str:
    """What a close or cancel did, in a few words: closed, cancelled, or not confirmed by Bitunix yet."""
    if done.status is TradeStatus.CANCELLED:
        return "Cancelled."
    if done.status is TradeStatus.CLOSED:
        return "Closed."
    if before.status is TradeStatus.PENDING and done.status is TradeStatus.OPEN:
        return "The rest of the order is cancelled. The part that filled stays open, with its TP and SL."
    if done.status is TradeStatus.PENDING:
        return "Bitunix has not confirmed the cancel yet. Kestrel keeps trying, and tells you."
    return "Sent to Bitunix. The result follows as soon as Bitunix confirms the close."


def _card_event(card: Card) -> str:
    """Which art a card gets: the night watch for a card that came in at night with auto mode on.

    Such a card either counts down (`night`) or says why it waits (`auto_note`);
    no daytime card has either.
    """
    return "night" if card.night or card.auto_note else "alert"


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
        live: LiveBroker | None = None,
        live_enabled: bool = False,
        session: BaseSession | None = None,
        clock: Callable[[], datetime] = utcnow,
        renderer: Callable[[Picture, Path], bytes] = render,
        gallery: Gallery | None = None,
    ) -> None:
        # `session` is how the bot reaches Telegram. Tests pass in a fake one, and
        # a quicker `renderer`.
        self.bot = Bot(token, session=session,
                       default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True))
        self.dispatcher = Dispatcher()
        self.store = store
        self.market = market
        self.paper = broker
        # The live broker exists whenever the Bitunix keys are in .env, so open
        # live trades are always watched and can be closed. New live orders need
        # both switches: LIVE_ENABLED in .env and /live confirm in this run.
        self.live = live
        self.live_enabled = live_enabled
        self._live_on = False              # only /live confirm sets it: a restart always comes back in paper
        self.channel_name = ""             # shown on channel cards; the listener fills it in
        self.channel_username = ""         # for links to the posts; empty for a private channel
        self.channel_status = ""           # for /status, e.g. "watching"; the listener keeps it up to date
        self.started = asyncio.Event()     # set once the bot is ready; the listener waits for it
        self.gallery = gallery or Gallery()
        self._renderer = renderer
        self._owner = owner_id
        self._now = clock                  # tests pass in a clock they can move
        self._lock = asyncio.Lock()        # one thing at a time changes a card
        self._trade_lock = asyncio.Lock()  # one thing at a time redraws a trade, so the latest state wins
        self._question: _EditQuestion | _Draft | None = None
        # card ID -> the warnings the owner was shown on the first tap of Approve, and when.
        self._warned: dict[int, tuple[frozenset[str], datetime]] = {}
        self._sweeper: asyncio.Task | None = None
        self._timers = Timers()            # the countdowns of night cards
        broker.listeners.append(self.on_trade)
        if live is not None:
            live.listeners.append(self.on_trade)
            live.alerts.append(self._broker_alert)
        self._register()

    @property
    def broker(self) -> Broker:
        """The broker new trades go to: the live one only after /live confirm, else the paper one."""
        return self.live if self._live_on and self.live is not None else self.paper

    def _broker_for(self, trade: Trade) -> Broker | None:
        """The broker that holds this trade, whatever the mode is now. None for a live trade without keys."""
        return self.live if trade.mode == "live" else self.paper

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
            "cancel": self._cmd_cancel, "card": self._cmd_card,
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

        # A restart always comes back in paper mode. Live needs /live confirm again.
        was_live = self.store.settings["MODE"] == "live"
        self._live_on = False
        if was_live:
            await self.store.set_setting("MODE", "paper")
            await self.store.log_event("mode", "Restarted in paper mode; live mode was on before")
        positions = await self.broker.positions()
        live_open = await self.store.active_trades(mode="live", book=Book.OWNER)
        waiting = await self.store.waiting_cards()
        settings = self.store.settings
        night = f"auto on, {window_text(settings)}" if settings["AUTO_ENABLED"] else "auto off"
        lines = [
            f"<b>Kestrel started in {self.broker.mode.upper()} mode.</b>",
            *tree([("Open", f"{len(positions) + len(live_open)} positions and orders"
                            + (f" ({len(live_open)} live)" if live_open else "")),
                   ("Waiting", f"{len(waiting)} card" + ("" if len(waiting) == 1 else "s")),
                   ("Night", night)]),
            "Anything you sent while it was off was not acted on.",
        ]
        if was_live:
            lines.append("🔴 Live mode was on before the restart. Kestrel is back in <b>paper mode</b>: no real "
                         "orders. Send /live confirm to trade live again.")
        if live_open and self.live is not None:
            lines.append(f"📡 {len(live_open)} live trade(s) are still running on Bitunix, with their TP and SL "
                         "there. Kestrel checks them against Bitunix now and keeps watching them. ✋ Close now "
                         "and /close still work.")
        elif live_open:
            lines.append(f"⚠️ {len(live_open)} live trade(s) are running on Bitunix, but BITUNIX_API_KEY and "
                         "BITUNIX_SECRET_KEY are not in .env, so Kestrel cannot watch them. Their TP and SL are "
                         "on Bitunix. Put the keys back, or look after them in the Bitunix app.")
        if stopped:
            lines.append(f"🌙 {stopped} night card(s) were counting down when the bot stopped. "
                         "They will not auto-execute; they wait for Approve.")
        if await self.store.is_paused():
            lines.append("⏸️ Trading is paused. Send /resume to allow executions.")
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

    async def forward_update(self, text: str, trade_ids: Sequence[int] = ()) -> Message:
        """An update post about open trades, passed on to the owner.

        For the owner's own trades among them it adds where each stands now,
        with 🔄 Refresh and ✋ Close now (which asks first, as on the card).
        What the refresh needs is kept in the state table under the message.
        """
        if not trade_ids:
            return await self.say(text)
        trades = await self._trades(trade_ids)
        message = await self._send(with_results(text, await self._results(trades)), update_buttons(trades))
        await self.store.set_state(f"update:{message.message_id}",
                                   json.dumps({"text": text, "trades": list(trade_ids)}))
        return message

    async def _trades(self, trade_ids: Sequence[int]) -> list[Trade]:
        trades = [await self.store.get_trade(trade_id) for trade_id in trade_ids]
        return [trade for trade in trades if trade is not None and trade.book is Book.OWNER]

    async def _results(self, trades: Sequence[Trade]) -> list[str]:
        """Each trade's result so far, at the live price."""
        pairs = [trade.pair for trade in trades if trade.status is TradeStatus.OPEN]
        try:
            prices = await self.market.prices(pairs) if pairs else {}
        except MarketError:
            prices = {}
        return update_results(trades, prices, self.store.settings["PAPER_TAKER_FEE"])

    async def _tap_update(self, query: CallbackQuery, action: str, rest: str) -> None:
        """🔄 Refresh under an update post: the owner's results again, at the live price."""
        saved = await self.store.get_state(f"update:{query.message.message_id}") if query.message else None
        if saved is None:
            await self._answer(query, "This message can no longer be refreshed. /positions shows your trades.",
                               alert=True)
            return
        data = json.loads(saved)
        trades = await self._trades(data["trades"])
        await self._edit(query.message.chat.id, query.message.message_id, False,
                         with_results(data["text"], await self._results(trades)), update_buttons(trades))
        await self._answer(query, "Updated.")

    async def _broker_alert(self, text: str) -> None:
        """Something the live broker needs the owner to see now (a missing stop loss, a stray position)."""
        try:
            await self.say(text)
        except AiogramError as error:
            log.error("Could not send the owner a live broker alert (%s): %s", error, text)

    async def _send(self, text: str, buttons: list[list[Button]] | None = None,
                    reply_to: int | None = None) -> Message:
        """Send the owner a text message, with buttons, hanging under another message if `reply_to` is given."""
        return await self.say(text, reply_markup=self._markup(buttons or []), reply_parameters=self._reply(reply_to))

    @staticmethod
    def _reply(message_id: int | None) -> ReplyParameters | None:
        return ReplyParameters(message_id=message_id, allow_sending_without_reply=True) if message_id else None

    async def _render(self, picture: Picture, event: str) -> bytes | None:
        """Draw a picture with art for `event`, in a thread. None when it fails: the caller sends text instead."""
        try:
            art = self.gallery.pick(event)
            return await asyncio.to_thread(self._renderer, picture, art)
        except Exception:
            log.exception("Could not draw the %s picture", event)
            return None

    async def _send_picture(self, picture: Picture, event: str, caption: str,
                            buttons: list[list[Button]] | None = None,
                            reply_to: int | None = None) -> tuple[Message, bool]:
        """Send a picture with its caption. Returns the message, and whether it went out as a photo.

        When the picture cannot be drawn or sent, the caption goes out as a
        plain text message instead: no message is lost because of a picture.
        """
        markup, reply = self._markup(buttons or []), self._reply(reply_to)
        # A caption Telegram would refuse on a photo goes out as text straight away (a text may be 4096).
        data = await self._render(picture, event) if visible_length(caption) <= CAPTION_LIMIT else None
        if data is not None:
            try:
                sent = await self.bot.send_photo(self._owner, BufferedInputFile(data, filename="kestrel.jpg"),
                                                 caption=caption, reply_markup=markup, reply_parameters=reply)
                return sent, True
            except AiogramError as error:
                log.warning("Could not send the %s picture (%s); sending its text alone", event, error)
        return await self.say(caption, reply_markup=markup, reply_parameters=reply), False

    async def _edit(self, chat_id: int, message_id: int, photo: bool, text: str,
                    buttons: list[list[Button]]) -> bool:
        """Change a message's caption (a photo) or text, and its buttons. False when Telegram refused."""
        try:
            if photo:
                await self.bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=text,
                                                    reply_markup=self._markup(buttons))
            else:
                await self.bot.edit_message_text(text=text, chat_id=chat_id, message_id=message_id,
                                                 reply_markup=self._markup(buttons))
            return True
        except AiogramError as error:
            # The owner deleted the message, or Telegram is out of reach for a moment.
            # "message is not modified" only means it already looks like this.
            if "not modified" not in str(error):
                log.warning("Could not redraw message %d: %s", message_id, error)
            return False

    async def _replace_picture(self, chat_id: int, message_id: int, picture: Picture, event: str, caption: str,
                               buttons: list[list[Button]]) -> None:
        """Swap a photo message's picture and caption. If the new picture fails, only the caption changes."""
        data = await self._render(picture, event)
        if data is not None:
            try:
                media = InputMediaPhoto(media=BufferedInputFile(data, filename="kestrel.jpg"), caption=caption)
                await self.bot.edit_message_media(media=media, chat_id=chat_id, message_id=message_id,
                                                  reply_markup=self._markup(buttons))
                return
            except AiogramError as error:
                log.warning("Could not replace the %s picture (%s); changing the caption only", event, error)
        await self._edit(chat_id, message_id, True, caption, buttons)

    async def _delete(self, message) -> None:
        """Delete one of the bot's messages, if Telegram still lets it."""
        if message is None:
            return
        try:
            await self.bot.delete_message(chat_id=message.chat.id, message_id=message.message_id)
        except AiogramError as error:
            log.info("Could not delete message %d: %s", message.message_id, error)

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

    @staticmethod
    def _markup(buttons: list[list[Button]]) -> InlineKeyboardMarkup | None:
        if not buttons:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=button.text, callback_data=button.data) for button in row]
            for row in buttons
        ])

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
        if untradable(result):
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
        body = card_body(record, result, mode=self.broker.mode, timezone_name=self._timezone, now=self._now(),
                         edits=card.edits, channel=self.channel_name, username=self.channel_username,
                         problem=problem)
        return _Look(replace(card, text=body), record, result, base)

    async def _show(self, look: _Look, reply_to: int | None = None, *, new_picture: bool = False) -> Card:
        """Send the card, or redraw it in place when it is already in the chat. Saves it either way.

        `new_picture` draws the picture again too, for a change that shows on
        it (the entry, or a channel edit that may change the pair).
        """
        card = look.card
        buttons = card_buttons(card, look.result, warned=card.id in self._warned)
        caption = card_message(card, self._timezone, tradable=not untradable(look.result))
        picture = signal_picture(look.record, look.result, mode=self.broker.mode, timezone_name=self._timezone)
        if card.message_id is None:
            sent, photo = await self._send_picture(picture, _card_event(card), caption, buttons, reply_to=reply_to)
            card = replace(card, chat_id=sent.chat.id, message_id=sent.message_id, sent_at=self._now(), photo=photo)
            await self.store.save_card(card)
            signal = look.record.signal
            log.info("Card %d sent: %s %s (signal %d, %s)", card.id, signal.pair, signal.direction.value,
                     look.record.id, look.record.source)
        else:
            await self.store.save_card(card)   # saved first: the database must be right even if Telegram fails
            if new_picture and card.photo:
                await self._replace_picture(card.chat_id, card.message_id, picture, _card_event(card), caption,
                                            buttons)
            else:
                await self._redraw(card, buttons, caption)
        return card

    async def _redraw(self, card: Card, buttons: list[list[Button]], text: str | None = None) -> None:
        """Replace the card's message in the chat with its current text and buttons.

        The card is already saved, so a redraw that fails is not worth stopping for.
        """
        await self._edit(card.chat_id, card.message_id, card.photo, text or card_message(card, self._timezone),
                         buttons)

    # ----------------------------------------------------------------------
    # Cards: closing them
    # ----------------------------------------------------------------------

    async def _close(self, card: Card, status: CardStatus, when: datetime, *, redraw: bool = True,
                     **changes) -> Card:
        """Mark a card executed, rejected or expired, and take its buttons away.

        An executed card is not redrawn here (`redraw=False`): its message goes
        on to show the trade, which `_show_trade` draws.
        """
        card = replace(card, status=status, closed_at=when, auto_at=None, **changes)
        self._timers.cancel(card.id)
        await self.store.save_card(card)
        log.info("Card %d is now %s", card.id, status.value)
        self._warned.pop(card.id, None)
        if isinstance(self._question, _EditQuestion) and self._question.card_id == card.id:
            await self._retire_prompt(self._question)
            self._question = None
        if redraw and card.message_id is not None:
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
                card = await self._show(await self._look(card), new_picture=True)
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

    async def reply_to_card(self, card: Card | None, text: str, buttons: list[list[Button]] | None = None) -> Message:
        """Send the owner a message that hangs under a card."""
        return await self._send(text, buttons, reply_to=card.message_id if card else None)

    def _extended(self, card: Card) -> Card:
        """The card with its time to live started again: the owner is working on it."""
        ttl = timedelta(minutes=self.store.settings["CARD_TTL_MIN"])
        return replace(card, expires_at=self._now() + ttl)

    # ----------------------------------------------------------------------
    # Buttons
    # ----------------------------------------------------------------------

    async def _on_button(self, query: CallbackQuery) -> None:
        action, _, rest = (query.data or "").partition(":")
        if action in _CARD_ACTIONS:
            await self._card_button(query, action, rest)
            return
        handlers = {
            "keep": self._tap_keep, "refresh": self._tap_refresh, "close": self._tap_close,
            "closeyes": self._tap_close_yes, "closeno": self._tap_close_no, "share": self._tap_share,
            "pic": self._tap_picture, "again": self._tap_picture, "delete": self._tap_delete,
            "stats": self._tap_stats, "go": self._tap_home, "status": self._tap_status,
            "upd": self._tap_update,
        }
        handler = handlers.get(action)
        if handler is None:
            await self._answer(query, "That button no longer works.", alert=True)
            return
        await handler(query, action, rest)

    async def _card_button(self, query: CallbackQuery, action: str, rest: str) -> None:
        """A button on a waiting card: Approve, Reject, an edit, or Why ✱."""
        card_id, _, field = rest.partition(":")
        async with self._lock:
            card = await self._waiting_card(int(card_id)) if card_id.isdigit() else None
            counting = card is not None and card.auto_at is not None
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
                await self._ask_edit(query, card, field, counting)
            elif action == "why":
                await self._why(query, card, counting)
            else:
                if counting:
                    await self._save_and_redraw(card)
                await self._answer(query)

    async def _ask_edit(self, query: CallbackQuery, card: Card, field: str, counting: bool) -> None:
        """An edit button: ask for the new value, under the card. The owner's next message is the answer."""
        card = self._extended(card)
        if counting:   # the countdown line must go now, not only when the new value comes
            await self._save_and_redraw(card)
        else:
            await self.store.save_card(card)
        await self._answer(query)
        if isinstance(self._question, _EditQuestion):
            await self._retire_prompt(self._question)
        look = await self._look(card)   # for the value it has now, and the price
        text, keep = edit_prompt(field, look.record, look.result, card.edits, self.store.settings)
        prompt = await self.reply_to_card(card, text, [[Button(keep, f"keep:{card.id}")]])
        self._question = _EditQuestion(card.id, field, prompt.message_id)

    async def _retire_prompt(self, question) -> None:
        """Take the Keep button off an edit question that has been answered or dropped."""
        if not isinstance(question, _EditQuestion) or question.prompt_id is None:
            return
        try:
            await self.bot.edit_message_reply_markup(chat_id=self._owner, message_id=question.prompt_id,
                                                     reply_markup=None)
        except AiogramError:
            pass   # already gone, or already without its button

    async def _why(self, query: CallbackQuery, card: Card, counting: bool) -> None:
        """Why ✱: what the limits changed and why, in a pop-up. A long list comes as a reply instead.

        Like any tap on a night card, it stops the countdown; the pop-up then says so.
        """
        look = await self._look(card)
        await self._show(look)   # the card shows the same values as the reasons, and the stopped countdown
        result = look.result
        if result is None:
            reasons = "Bitunix could not be reached, so the reasons could not be worked out. Try again."
        elif result.plan is None or not result.plan.changes:
            reasons = "Your limits changed nothing on this card."
        else:
            reasons = why_text(result)
        full = f"{reasons}\n\n{WHY_STOPPED}" if counting else reasons
        if len(full) <= ALERT_LIMIT:
            await self._answer(query, full, alert=True)
            return
        await self.reply_to_card(look.card, "❔ <b>Why ✱</b>\n" + escape(full))
        if counting:
            await self._answer(query, f"{WHY_STOPPED} The reasons are in the reply under the card.", alert=True)
        else:
            await self._answer(query, "The reasons are in the reply under the card.")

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
        card = await self._close(look.card, CardStatus.EXECUTED, self._now(), redraw=False,
                                 approved_at=tapped, trade_id=trade.id)
        await self._answer(query, "Order placed.")
        await self._show_trade(card, look.record, price=result.price, base=look.base)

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

        card = await self._close(look.card, CardStatus.EXECUTED, self._now(), redraw=False,
                                 trade_id=trade.id, auto_executed=True)
        await self.store.log_event("auto_executed", f"Auto-executed {trade.pair} {trade.direction.value}",
                                   signal_id=card.signal_id, data={"card_id": card.id, "trade_id": trade.id})
        await self._show_trade(card, look.record, price=look.result.price, base=look.base)
        await self.reply_to_card(card, "🌙 <b>Night auto mode placed this trade.</b> Nobody tapped the card within "
                                       f"{self.store.settings['AUTO_TIMEOUT_SEC']} s. The card above shows it.")
        return 1

    async def _switch_off_for_loss(self) -> None:
        """DAILY_LOSS_LIMIT_USDT is reached: auto mode switches off until the owner turns it on again.

        The caller holds the lock.
        """
        settings = self.store.settings
        if not settings["AUTO_ENABLED"]:
            return
        await self.store.set_setting("AUTO_ENABLED", "false")
        lost = await loss_today(self.store, self.broker.mode, self._now())
        await self.store.log_event("auto_off", "Auto mode switched off: DAILY_LOSS_LIMIT_USDT reached",
                                   data={"loss_today": str(lost)})
        log.warning("Auto mode switched off: today's loss %s reached DAILY_LOSS_LIMIT_USDT", lost)
        stopped = await self._stop_countdowns(STOPPED_BY_LOSS)
        lines = [f"🌙 <b>Auto mode switched itself off.</b> Today's loss is {usdt(lost)}, and "
                 f"DAILY_LOSS_LIMIT_USDT is {plain(settings['DAILY_LOSS_LIMIT_USDT'])} USDT.",
                 "Every card now waits for Approve. Send /auto on to turn auto mode back on."]
        if stopped:
            lines.append(f"{stopped} card(s) stopped counting down.")
        await self.say("\n".join(lines))

    # ----------------------------------------------------------------------
    # Editing a card: the owner's answer
    # ----------------------------------------------------------------------

    async def _take_edit(self, question: _EditQuestion, text: str) -> None:
        """The owner's answer to an edit button: check it, save it, redraw the card."""
        card = await self._waiting_card(question.card_id)
        if card is None:
            self._question = None
            await self._retire_prompt(question)
            await self.say("That card is closed, so nothing was changed.")
            return
        try:
            edits = apply_edit(card.edits, question.field, text)
        except ValueError as error:
            await self.say(f"{error} Send it again, or /cancel.")
            return

        self._question = None
        await self._retire_prompt(question)
        look = await self._look(replace(self._extended(card), edits=edits))
        unusable = [finding for finding in (look.result.findings if look.result else ())
                    if finding.code == f"{question.field}_edit_unused"]
        if unusable:   # not saved: the card keeps the value it had
            await self.say(escape(unusable[0].message))
            return
        self._warned.pop(card.id, None)   # the plan changed, so an earlier warning no longer covers it
        log.info("Card %d edited: %s = %s", card.id, question.field, text.strip())
        card = await self._show(look, new_picture=question.field == "entry")   # the picture says market or limit
        await self.reply_to_card(card, edit_done(question.field, look.result,
                                                 reset=text.strip().lower() == "reset", edits=edits))

    async def _tap_keep(self, query: CallbackQuery, action: str, rest: str) -> None:
        """↩️ Keep on an edit question: like /cancel, nothing changes. The question goes away."""
        question = self._question
        if isinstance(question, _EditQuestion) and str(question.card_id) == rest:
            self._question = None
        await self._delete(query.message)
        await self._answer(query, "Nothing was changed.")

    # ----------------------------------------------------------------------
    # The card once it is a trade
    # ----------------------------------------------------------------------

    async def _show_trade(self, card: Card, record: SignalRecord | None = None, *,
                          price: Decimal | None = None, base: str | None = None) -> Trade | None:
        """Redraw a card as the trade its order became: open, waiting to fill, closed or cancelled.

        The trade is read afresh, under a lock, so that a Refresh and a close
        happening at the same moment can never leave the older view on top.
        Returns the trade as it was drawn.
        """
        if card.trade_id is None:
            return None
        record = record or await self.store.get_signal(card.signal_id)
        async with self._trade_lock:
            trade = await self.store.get_trade(card.trade_id)
            if trade is None or card.message_id is None:
                return trade
            base = base if base is not None else await self._base(trade.pair)
            caption = trade_caption(
                record, trade, timezone_name=self._timezone, now=self._now(), channel=self.channel_name,
                username=self.channel_username, price=price, base=base, stages=self._stages(record, card),
                auto=card.auto_executed, fee_rate=self.store.settings["PAPER_TAKER_FEE"],
            )
            await self._edit(card.chat_id, card.message_id, card.photo, caption, trade_buttons(trade))
            return trade

    @staticmethod
    def _stages(record: SignalRecord | None, card: Card) -> list[tuple[str, datetime | None]]:
        """The time of each stage, from the post to the order, for the fill details."""
        if record is None:
            return []
        stages = [("posted", record.posted_at), ("detected", record.detected_at), ("card sent", card.sent_at)]
        if card.auto_executed:
            return stages + [("placed by night auto", card.closed_at)]
        return stages + [("approved", card.approved_at), ("order confirmed", card.closed_at)]

    async def on_trade(self, trade: Trade) -> None:
        """The broker says a trade changed: an order filled later, a position closed, or an order was cancelled.

        The card's message is redrawn to show it. A fill and a cancellation
        also get a short reply under the card, so the owner is told; a close
        gets the result picture. The placing of an order is drawn by
        `_approve` and `_auto_execute` themselves.
        """
        if trade.book is not Book.OWNER:
            return
        # The paper broker also reports the market order it has just placed (it opened the moment it was
        # made); `_approve` draws that one. The live broker never reports its own placing.
        if trade.status is TradeStatus.PENDING or (
                trade.mode == "paper" and trade.status is TradeStatus.OPEN and trade.opened_at == trade.created_at):
            return
        try:
            await self._report(trade)
        finally:
            # Checked even when Telegram could not be reached: the loss limit must never be skipped.
            if trade.status is TradeStatus.CLOSED and trade.pnl is not None and trade.pnl < 0:
                await self._check_loss_limit()

    async def _report(self, trade: Trade) -> None:
        card = await self.store.card_for_trade(trade.id)
        record = await self.store.get_signal(trade.signal_id) if trade.signal_id else None
        if card is not None and card.message_id is not None:
            await self._show_trade(card, record, price=trade.fill_price if trade.status is TradeStatus.OPEN else None)
        else:
            # No card to redraw (it was never delivered): say it in a message of its own.
            await self.say(trade_caption(record, trade, timezone_name=self._timezone, now=self._now(),
                                         channel=self.channel_name, username=self.channel_username,
                                         base=await self._base(trade.pair),
                                         fee_rate=self.store.settings["PAPER_TAKER_FEE"]))
        name = f"{pair_name(trade.pair)} {trade.direction.value}"
        kind = "Limit order" if trade.entry_kind is EntryKind.PRICE else "Order"
        if trade.status is TradeStatus.OPEN and trade.quantity < trade.planned_quantity:
            # The rest was cancelled (its time ran out, or the owner cancelled it). What filled stays open.
            await self.reply_to_card(card, f"🟡 <b>{kind} filled in part</b>: {plain(trade.quantity)} of "
                                           f"{plain(trade.planned_quantity)} at {plain(trade.fill_price)}. The rest "
                                           f"is cancelled. {name} is open for the part that filled, and its TP and "
                                           "SL cover exactly that part.")
        elif trade.status is TradeStatus.OPEN:
            await self.reply_to_card(card, f"✅ <b>{kind} filled</b> at {plain(trade.fill_price)}: {name} is "
                                           "open. The TP and SL are in place.")
        elif trade.status is TradeStatus.CANCELLED:
            ran_out = trade.expires_at is not None and trade.closed_at >= trade.expires_at
            if trade.limit_price is None:
                why = "it did not fill"
            elif ran_out:
                why = f"the price did not reach {plain(trade.limit_price)} within LIMIT_TTL_MIN"
            else:
                why = "you cancelled it before it filled"
            await self.reply_to_card(card, f"⚪ The {name} {kind.lower()} is cancelled: {why}. Nothing was traded.")
        elif trade.status is TradeStatus.CLOSED:
            manual = record is not None and record.source == "manual"
            await self._send_picture(result_picture(trade, self._timezone, manual=manual), result_event(trade),
                                     result_caption(trade), result_buttons(trade))

    async def _check_loss_limit(self) -> None:
        """After a losing trade: switch auto mode off if today's loss has reached DAILY_LOSS_LIMIT_USDT."""
        settings = self.store.settings
        if not settings["AUTO_ENABLED"]:
            return
        if await loss_today(self.store, self.broker.mode, self._now()) >= settings["DAILY_LOSS_LIMIT_USDT"]:
            async with self._lock:
                await self._switch_off_for_loss()

    async def _owner_trade(self, rest: str) -> Trade | None:
        trade = await self.store.get_trade(int(rest)) if rest.isdigit() else None
        return trade if trade is not None and trade.book is Book.OWNER else None

    async def _tap_refresh(self, query: CallbackQuery, action: str, rest: str) -> None:
        """🔄 Refresh on an open trade: fetch the price again and redraw."""
        trade = await self._owner_trade(rest)
        card = await self.store.card_for_trade(trade.id) if trade else None
        if trade is None or card is None:
            await self._answer(query, "That trade is no longer here.", alert=True)
            return
        price, note = None, "Updated."
        if trade.is_active:
            try:
                price = await self.market.price(trade.pair)
            except MarketError:
                note = "Bitunix could not be reached. Try again in a moment."
        else:
            note = "This trade has ended."
        await self._show_trade(card, price=price)
        await self._answer(query, note)

    async def _tap_close(self, query: CallbackQuery, action: str, rest: str) -> None:
        """✋ Close now (or ✋ Cancel order): ask first, under the card."""
        trade = await self._owner_trade(rest)
        if trade is None or not trade.is_active:
            await self._answer(query, "This trade has already ended. Nothing was done.", alert=True)
            card = await self.store.card_for_trade(trade.id) if trade else None
            if card is not None:
                await self._show_trade(card)   # take the stale buttons away
            return
        price = None
        try:
            price = await self.market.price(trade.pair)
        except MarketError:
            pass   # the question says the price is not known; the close itself fetches one
        await self._answer(query)
        card = await self.store.card_for_trade(trade.id)
        await self.reply_to_card(card, close_question(trade, price, self.store.settings["PAPER_TAKER_FEE"]),
                                 close_buttons(trade))

    async def _tap_close_yes(self, query: CallbackQuery, action: str, rest: str) -> None:
        """✅ Yes, close it: through the same path as /close. The broker then reports the end of the trade."""
        trade = await self._owner_trade(rest)
        broker = self._broker_for(trade) if trade else None
        if broker is None and trade is not None and trade.is_active:
            await self._answer(query, "This is a live trade, and the Bitunix keys are not in .env. Close it in "
                                      "the Bitunix app.", alert=True)
            return
        on_pair = [active for active in await broker.positions() if active.pair == trade.pair] if broker else []
        if trade is None or not on_pair or on_pair[0].id != trade.id:
            await self._answer(query, "This trade has already ended. Nothing was done.", alert=True)
            await self._delete(query.message)
            return
        try:
            done = await broker.close(trade.pair)
        except BrokerError as error:
            await self._answer(query, _clip(f"It was not closed: {error}"), alert=True)
            return
        await self._delete(query.message)
        if done is None:
            await self._answer(query, "This trade has already ended. Nothing was done.", alert=True)
            return
        await self._answer(query, _closed_word(trade, done))
        if done.id != trade.id:   # never expected: the guard above checked it was this trade
            await self.say(f"⚠️ The {pair_name(done.pair)} trade that was closed is not the one on that card. "
                           "Check /positions.")

    async def _tap_close_no(self, query: CallbackQuery, action: str, rest: str) -> None:
        await self._delete(query.message)
        await self._answer(query, "Nothing was changed.")

    # ----------------------------------------------------------------------
    # Results and share cards
    # ----------------------------------------------------------------------

    async def _tap_share(self, query: CallbackQuery, action: str, rest: str) -> None:
        trade = await self._owner_trade(rest)
        if trade is None or trade.status is not TradeStatus.CLOSED:
            await self._answer(query, "Only a closed trade has a share card.", alert=True)
            return
        await self._answer(query)
        await self._send(share_question(trade, self._timezone), share_buttons(trade))

    async def _tap_picture(self, query: CallbackQuery, action: str, rest: str) -> None:
        """A share card: 💵 % and USDT, 🙈 Only %, or 🎲 Another picture (new art, same message)."""
        trade_id, _, choice = rest.partition(":")
        trade = await self._owner_trade(trade_id)
        if trade is None or trade.status is not TradeStatus.CLOSED or choice not in ("u", "p"):
            await self._answer(query, "Only a closed trade has a share card.", alert=True)
            return
        only_pct = choice == "p"
        record = await self.store.get_signal(trade.signal_id) if trade.signal_id else None
        picture = result_picture(trade, self._timezone, manual=record is not None and record.source == "manual",
                                 only_pct=only_pct)
        buttons = share_picture_buttons(trade, only_pct)
        if action == "again" and query.message is not None and getattr(query.message, "photo", None):
            await self._answer(query)
            await self._replace_picture(query.message.chat.id, query.message.message_id, picture,
                                        result_event(trade), SHARE_CAPTION, buttons)
            return
        data = await self._render(picture, result_event(trade))
        if data is None:
            await self._answer(query, "The picture could not be made. The details are in logs/kestrel.log.",
                               alert=True)
            return
        try:
            await self.bot.send_photo(self._owner, BufferedInputFile(data, filename="kestrel.jpg"),
                                      caption=SHARE_CAPTION, reply_markup=self._markup(buttons))
        except AiogramError as error:
            log.warning("Could not send a share card: %s", error)
            await self._answer(query, "Telegram did not take the picture. Try again.", alert=True)
            return
        await self._answer(query)
        if action == "pic":
            await self._delete(query.message)   # the question is answered

    async def _tap_delete(self, query: CallbackQuery, action: str, rest: str) -> None:
        await self._delete(query.message)
        await self._answer(query)

    async def _tap_stats(self, query: CallbackQuery, action: str, rest: str) -> None:
        await self._answer(query)
        await self._send_stats()

    async def _cmd_card(self, message: Message, command: CommandObject) -> None:
        """/card PAIR: a share card of the latest closed trade on that pair. /card alone: the latest of all."""
        wanted = (command.args or "").strip()
        pair = normalize_pair(wanted) if wanted else None
        if wanted and pair is None:
            await self.say("Say which pair, for example <code>/card JCT</code>.")
            return
        trades = await self.store.closed_trades(Book.OWNER, mode=self.broker.mode)
        if pair:
            trades = [trade for trade in trades if trade.pair == pair]
        if not trades:
            where = f" on {pair}" if pair else ""
            await self.say(f"There is no closed trade{where} yet. A share card needs a trade that has ended.")
            return
        trade = trades[-1]   # oldest first, so the last one closed most recently
        await self._send(share_question(trade, self._timezone), share_buttons(trade))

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
        # Both parts inferred means only a coin name with a TP and an SL: ask the owner, do not guess.
        if result.signal is None or (result.signal.pair_inferred and result.signal.direction_inferred):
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
            await self._retire_prompt(self._question)
            self._question = None
            await self.say("Cancelled. Nothing was changed.")

    # ----------------------------------------------------------------------
    # /start, /status and the home buttons
    # ----------------------------------------------------------------------

    async def _desk(self) -> Desk:
        """The account at a glance, for /status and /start."""
        settings = self.store.settings
        mode = self.broker.mode
        summary = summarise(await self.store.closed_trades(Book.OWNER, mode=mode))
        positions = await self.broker.positions()
        today = await self.store.realised_pnl(Book.OWNER, mode=mode, since=day_start(self._now(), self._timezone))
        channel = (f"{self.channel_name or 'the signal channel'}, {self.channel_status}"
                   if self.channel_status else "")
        wallet, free = None, None
        if mode == "live":
            try:
                wallet = await self.live.wallet()   # the futures account on Bitunix
                free = wallet.available
            except MarketError as error:
                log.warning("No Bitunix balance for /status: %s", error)
        else:
            free = await self.broker.balance()
        return Desk(
            mode=mode, paused=await self.store.is_paused(), start_balance=settings["PAPER_BALANCE_USDT"],
            realised=summary.total, free=free, today=today, closed=summary.closed,
            won=summary.wins, lost=summary.losses, open=len(positions), max_open=settings["MAX_OPEN_POSITIONS"],
            open_pairs=tuple(trade.pair for trade in positions), waiting=len(await self.store.waiting_cards()),
            auto=settings["AUTO_ENABLED"], auto_state=await self._auto_state(), window=window_hours(settings),
            channel=channel, wallet=wallet.total if wallet else None,
            in_use=wallet.margin + wallet.frozen if wallet else None,
            live_open=0 if mode == "live" else len(await self.store.active_trades(mode="live", book=Book.OWNER)),
        )

    async def _cmd_start(self, message: Message) -> None:
        desk = await self._desk()
        await self._send_picture(WelcomePicture(), "banner", start_caption(desk), start_buttons(desk.paused))

    async def _cmd_status(self, message: Message) -> None:
        await self._send_status()

    async def _send_status(self) -> None:
        desk = await self._desk()
        await self._send_picture(status_picture(desk, self._timezone, self._now()), "status",
                                 status_caption(desk), status_buttons())

    async def _tap_status(self, query: CallbackQuery, action: str, rest: str) -> None:
        """🔄 Refresh on /status: the same message, drawn again with today's numbers."""
        if rest != "refresh" or query.message is None:
            await self._answer(query)
            return
        desk = await self._desk()
        await self._answer(query, "Updated.")
        if getattr(query.message, "photo", None):
            await self._replace_picture(query.message.chat.id, query.message.message_id,
                                        status_picture(desk, self._timezone, self._now()), "status",
                                        status_caption(desk), status_buttons())
        else:
            await self._edit(query.message.chat.id, query.message.message_id, False, status_caption(desk),
                             status_buttons())

    async def _tap_home(self, query: CallbackQuery, action: str, rest: str) -> None:
        """The buttons under /start. Each does what its command does."""
        if rest in ("pause", "resume"):
            await self._set_paused(rest == "pause")
            await self._answer(query, "Paused." if rest == "pause" else "Resumed.")
            if query.message is not None:   # the home screen's desk and its Pause/Resume button follow
                desk = await self._desk()
                await self._edit(query.message.chat.id, query.message.message_id,
                                 bool(getattr(query.message, "photo", None)), start_caption(desk),
                                 start_buttons(desk.paused))
            return
        await self._answer(query)
        if rest == "status":
            await self._send_status()
        elif rest == "positions":
            await self._send_positions()
        elif rest == "stats":
            await self._send_stats()
        elif rest == "settings":
            await self._send_settings()
        elif rest == "auto":
            await self._send_auto_state()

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

    # ----------------------------------------------------------------------
    # Commands
    # ----------------------------------------------------------------------

    async def _cmd_settings(self, message: Message) -> None:
        await self._send_settings()

    async def _send_settings(self) -> None:
        changed = self.store.changed_settings()
        lines = ["⚙️ <b>Settings</b> (* = changed from the placeholder)"]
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
            await self._send_auto_state()
            return
        await self.store.set_setting("AUTO_ENABLED", choice)
        await self.store.log_event("setting_changed", f"AUTO_ENABLED set to {choice}")
        if choice == "off":
            async with self._lock:
                stopped = await self._stop_countdowns(STOPPED_BY_SWITCH)
            await self.say("Auto mode is switched off. Every card waits for Approve."
                           + (f" {stopped} card(s) stopped counting down." if stopped else ""))
            return
        await self._send_picture(night_picture(self.store.settings, self.broker.mode, self._now()), "night",
                                 await self._auto_on_text())

    async def _send_auto_state(self) -> None:
        """Whether auto mode is on. Switching it is always a typed command, never a single tap."""
        state = "on" if self.store.settings["AUTO_ENABLED"] else "off"
        await self.say(f"Auto mode is {state}. Send /auto on or /auto off.")

    async def _auto_on_text(self) -> str:
        """What /auto on answers: the settings auto mode will use, so the owner can check them."""
        settings = self.store.settings
        now = self._now()
        inside = "inside it now" if in_window(now, settings) else "outside it now"
        lines = [
            "🌙 <b>Auto mode is switched on.</b>",
            *tree([
                ("Window", f"{window_text(settings)}, {inside}"),
                ("Wait", f"{settings['AUTO_TIMEOUT_SEC']} s without a tap, then it places the trade"),
                ("Amount", f"{plain(settings['NIGHT_AMOUNT_USDT'])} USDT (NIGHT_AMOUNT_USDT)"),
                ("Per night", f"at most {settings['MAX_AUTO_TRADES_PER_NIGHT']} trades (MAX_AUTO_TRADES_PER_NIGHT)"),
                ("Stops", f"when today's loss reaches {plain(settings['DAILY_LOSS_LIMIT_USDT'])} USDT "
                          "(DAILY_LOSS_LIMIT_USDT)"),
            ]),
            "Only a channel card that arrives in the window counts down, and only if every guard passes. "
            "Any tap stops the countdown.",
            "Never auto-executed: manual cards, LATE cards, an inferred pair or direction, a signal whose own SL "
            'was on the wrong side of the entry, and a "sell" with no TP and no SL.',
        ]
        lost = await loss_today(self.store, self.broker.mode, now)
        if self.broker.mode == "live":
            lines.append("🔴 <b>Live mode is on</b>: a night card that counts down places a real order.")
        if lost >= settings["DAILY_LOSS_LIMIT_USDT"]:
            lines.append(f"⚠️ Today's loss ({usdt(lost)}) has already reached the limit, so auto "
                         "trades are refused until midnight, and the first one refused switches auto mode off again.")
        lines += [f"⚠️ {escape(problem)}" for problem in check_settings(settings)]
        lines.append("/settings shows every setting. /auto off switches it off.")
        return "\n".join(lines)

    async def _cmd_pause(self, message: Message) -> None:
        await self._set_paused(True)

    async def _cmd_resume(self, message: Message) -> None:
        await self._set_paused(False)

    async def _set_paused(self, paused: bool) -> None:
        """The kill switch, from /pause and /resume or from the buttons on /start."""
        await self.store.set_paused(paused)
        if paused:
            await self.store.log_event("paused", "Trading paused by the owner")
            await self.say("<b>Paused.</b> Nothing will execute until /resume. "
                           "Open positions keep their TP and SL, and /close still works.")
        else:
            await self.store.log_event("resumed", "Trading resumed by the owner")
            await self.say("Resumed. Approved cards execute again.")

    async def _cmd_positions(self, message: Message) -> None:
        await self._send_positions()

    async def _send_positions(self) -> None:
        # Both modes: a live trade still running after a switch to paper (or a restart) is listed too.
        trades = await self.store.active_trades(book=Book.OWNER)
        try:
            prices = await self.market.prices(trade.pair for trade in trades)
        except MarketError:
            prices = {}
        await self.say(positions_text(trades, prices, self._now(), self._timezone,
                                      self.store.settings["PAPER_TAKER_FEE"]))

    async def _cmd_close(self, message: Message, command: CommandObject) -> None:
        pair = normalize_pair(command.args or "")
        if pair is None:
            await self.say("Say which pair, for example <code>/close AKE</code>. /positions shows what is open.")
            return
        # The current mode's trade first. A live trade left from before a switch or a restart is found too.
        brokers = [self.broker] + [other for other in (self.paper, self.live)
                                   if other is not None and other is not self.broker]
        for broker in brokers:
            running = [trade for trade in await broker.positions() if trade.pair == pair]
            if not running:
                continue
            try:
                done = await broker.close(pair)
            except BrokerError as error:
                await self.say(f"{pair} was not closed: {escape(str(error))}")
                return
            if done is not None and done.is_active:   # not finished yet: say where it stands
                await self.say(f"{pair}: {_closed_word(running[0], done)}")
            # When something was closed or cancelled, the broker has already called `on_trade`, which reported it.
            return
        if self.live is None and any(trade.pair == pair
                                     for trade in await self.store.active_trades(mode="live", book=Book.OWNER)):
            await self.say(f"The {pair} trade is live, and the Bitunix keys are not in .env, so Kestrel cannot "
                           "close it. Close it in the Bitunix app.")
            return
        await self.say(f"There is no position or order on {pair}.")

    async def _cmd_stats(self, message: Message) -> None:
        await self._send_stats()

    async def _send_stats(self) -> None:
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

    async def _cmd_live(self, message: Message, command: CommandObject) -> None:
        """/live confirm: the second switch for real orders (the first is LIVE_ENABLED in .env)."""
        if (command.args or "").strip().lower() != "confirm":
            await self.say(self._live_help())
            return
        if self._live_on:
            await self.say("Live mode is already on. Approve places real orders on Bitunix. /paper switches back.")
            return
        if not self.live_enabled:
            await self.say("Live mode stays off: LIVE_ENABLED is not true in .env. That is the first of the two "
                           "switches. Set LIVE_ENABLED=true in .env on the server, restart the bot, then send "
                           "/live confirm again.")
            return
        if self.live is None:
            await self.say("Live mode stays off: BITUNIX_API_KEY and BITUNIX_SECRET_KEY are not in .env. "
                           'README.md, "Live trading", says how to make the key.')
            return
        try:
            wallet = await self.live.wallet()   # the key check: a signed read, nothing is placed
        except MarketError as error:
            await self.say(f"Live mode stays off: the key check on Bitunix failed. {escape(str(error), quote=False)}")
            return
        async with self._lock:
            self._live_on = True
            await self.store.set_setting("MODE", "live")
            await self.store.log_event("mode", "Live mode switched on with /live confirm")
            stopped, redrawn = await self._mode_switched()
        settings = self.store.settings
        positions = {"ONE_WAY": "one-way", "HEDGE": "hedge"}.get(wallet.position_mode, "unknown")
        night = (f"auto <b>on</b>: a night card that counts down places a real order of "
                 f"{plain(settings['NIGHT_AMOUNT_USDT'])} USDT" if settings["AUTO_ENABLED"] else "auto off")
        lines = [
            "🔴 <b>LIVE mode is on.</b> Approve now places real orders on Bitunix, with real money.",
            *tree([
                ("Free", f"{usdt(wallet.available)} in the futures account"),
                ("In use", f"{usdt(wallet.margin + wallet.frozen)} in positions and orders"),
                ("Positions", f"{positions} mode; each trade on isolated margin"),
                ("Amount", f"{plain(settings['DEFAULT_AMOUNT_USDT'])} USDT a trade (DEFAULT_AMOUNT_USDT)"),
                ("Night", night),
                ("Restart", "comes back in paper mode: send /live confirm again"),
            ]),
        ]
        if redrawn:
            lines.append(f"{redrawn} waiting card(s) now show LIVE: Approve places them for real.")
        if stopped:
            lines.append(f"{stopped} card(s) stopped counting down, because the mode changed.")
        if await self.store.is_paused():
            lines.append("⏸️ Trading is paused: nothing executes until /resume.")
        lines.append("/paper switches back to paper mode.")
        await self.say("\n".join(lines))

    def _live_help(self) -> str:
        state = "on" if self._live_on else "off"
        keys = "set" if self.live is not None else "missing"
        enabled = "true" if self.live_enabled else "false"
        return (f"Live mode is <b>{state}</b>. In live mode Approve places real orders on Bitunix.\n"
                f"It needs LIVE_ENABLED=true in .env (now {enabled}), the Bitunix keys in .env (now {keys}), "
                "and then /live confirm. A restart always comes back in paper mode.")

    async def _cmd_paper(self, message: Message) -> None:
        lines = ["Paper mode is on. No real orders are placed."]
        if self._live_on:
            async with self._lock:
                self._live_on = False
                await self.store.set_setting("MODE", "paper")
                await self.store.log_event("mode", "Paper mode switched on with /paper")
                stopped, redrawn = await self._mode_switched()
            if redrawn:
                lines.append(f"{redrawn} waiting card(s) now show PAPER.")
            if stopped:
                lines.append(f"{stopped} card(s) stopped counting down, because the mode changed.")
        else:
            await self.store.set_setting("MODE", "paper")
        live_open = await self.store.active_trades(mode="live", book=Book.OWNER)
        if live_open:
            lines.append(f"📡 {len(live_open)} live trade(s) are still running on Bitunix, with their TP and SL "
                         "there. Kestrel keeps watching them, and ✋ Close now and /close still work.")
        await self.say("\n".join(lines))

    async def _mode_switched(self) -> tuple[int, int]:
        """Paper became live, or live became paper. The caller holds the lock.

        Every countdown stops: a night card must not place a real order that
        started counting on paper, nor the other way round. Every waiting card
        is drawn again, so its badge says what Approve would do now.
        Returns (countdowns stopped, cards redrawn).
        """
        stopped = await self._stop_countdowns(STOPPED_BY_MODE)
        redrawn = 0
        for card in await self.store.waiting_cards():
            if card.message_id is None:
                continue
            self._warned.pop(card.id, None)   # an "Approve anyway" given in the other mode does not carry over
            await self._show(await self._look(card), new_picture=True)
            redrawn += 1
        return stopped, redrawn
