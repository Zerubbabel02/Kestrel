"""Control bot tests.

Telegram is played by FakeTelegram and Bitunix by FakeBitunix, and the clock
is moved by hand. Each test talks to the bot the way the owner's phone would:
it sends messages and taps buttons, then reads what the chat shows.

Pictures are not drawn here: the bot is given a quick stand-in renderer that
keeps what it was asked to draw (picture.py has tests of its own, and one
test below draws a real one). A card is a photo, so its text is its caption.

Most tests trade ETH at 2000 with the placeholder settings, like the paper
broker tests: 5 USDT at 5x buys 0.012 ETH (a 24 USDT position, 4.8 USDT of
margin), and the entry fee is 0.0144 USDT.
"""

import io
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    DeleteWebhook,
    EditMessageCaption,
    EditMessageMedia,
    EditMessageText,
    SendMessage,
    SendPhoto,
    SetMyCommands,
)
from aiogram.types import Update
from PIL import Image

from kestrel.bot import CONFIRM_WINDOW, MENU, ControlBot, apply_edit
from kestrel.brokers.base import BrokerError
from kestrel.brokers import bitunix as live_module
from kestrel.brokers.bitunix import BitunixClient, LiveBroker
from kestrel.brokers.paper import PaperBroker
from kestrel.cards import SHARE_CAPTION
from kestrel.market import Market
from kestrel.models import LATE_AFTER, Book, CardStatus, Edits, EntryKind, ExitReason, TradeStatus
from kestrel.parser import parse_post
from kestrel.picture import NightPicture, ResultPicture, SignalPicture, StatusPicture, WelcomePicture, render
from kestrel.risk import assess, load_account
from kestrel.store import Store

from conftest import FIXTURES, SAMPLES, Clock, FakeExchange, FakeTelegram, check_telegram_html

OWNER, STRANGER = 42, 99
START = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)   # 13:00 on the owner's clock (Africa/Lagos)
ETH = "/trade ETH long entry cmp tp 2100 sl 1900 lev 5"
ALL_BUTTONS = [["💵 Amount", "⚡ Leverage", "📍 Entry"], ["🎯 TP", "🛡️ SL"], ["✅ Approve", "❌ Reject"]]
OPEN_BUTTONS = [["🔄 Refresh", "✋ Close now"]]
WAITING = "⏳ Edit anything below, then Approve. Open until {}."

CARD_HEAD = re.compile(r"^(?:🟢|🔴) <b>\S+ · (?:LONG|SHORT)")      # the first line of every card
TREE_ROW = re.compile(r"^<code>[├└] (.+?)\s*</code>(.*)$")


class Phone:
    """The owner's side of the chat: it sends messages and taps buttons, as Telegram would deliver them."""

    def __init__(self, control, telegram, clock) -> None:
        self.control, self.telegram, self.clock = control, telegram, clock
        self._updates = 0

    async def _deliver(self, body: dict) -> None:
        self._updates += 1
        update = Update.model_validate({"update_id": self._updates, **body})
        await self.control.dispatcher.feed_update(self.control.bot, update)

    async def send(self, text=None, *, sender=OWNER, chat_type="private", sent_at=None, **content) -> int:
        """Send the bot a message. Returns the ID of that message."""
        if text is not None:
            content["text"] = text
        message_id = self._updates + 1
        await self._deliver({"message": {
            "message_id": message_id,
            "date": int((sent_at or self.clock()).timestamp()),
            "chat": {"id": sender, "type": chat_type},
            "from": {"id": sender, "is_bot": False, "first_name": "Someone"},
            **content,
        }})
        return message_id

    async def photo(self, caption=None) -> int:
        content = {"photo": [{"file_id": "F1", "file_unique_id": "U1", "width": 90, "height": 90}]}
        if caption:
            content["caption"] = caption
        return await self.send(**content)

    async def tap(self, label: str, message: int | None = None) -> None:
        """Tap the button with this label on a message: the newest card, unless one is named."""
        message = message or self.card
        await self.tap_data(self.telegram.data(message, label), message)

    async def tap_data(self, data: str, message: int, *, sender=OWNER) -> None:
        """Send a button's data straight in, as an old or a forged tap would arrive."""
        shown = {"message_id": message, "date": 0, "chat": {"id": OWNER, "type": "private"}}
        if self.telegram.messages.get(message, {}).get("photo") is not None:
            shown["photo"] = [{"file_id": "P", "file_unique_id": "P", "width": 1200, "height": 675}]
        await self._deliver({"callback_query": {
            "id": f"tap{self._updates + 1}", "chat_instance": "x", "data": data,
            "from": {"id": sender, "is_bot": False, "first_name": "Someone"},
            "message": shown,
        }})

    @property
    def cards(self) -> list[int]:
        """The message IDs of the cards in the chat, oldest first."""
        return [message_id for message_id in self.telegram.sent
                if CARD_HEAD.match(self.telegram.messages[message_id]["text"])]

    @property
    def card(self) -> int:
        return self.cards[-1]

    def text(self, card: int | None = None) -> str:
        return self.telegram.messages[card or self.card]["text"]

    def lines(self, card: int | None = None) -> list[str]:
        return self.text(card).splitlines()

    def rows(self, card: int | None = None) -> dict[str, str]:
        """The rows of the trees on a card, by label: {"Entry": "market ≈ 2000", ...}."""
        return {match[1]: match[2] for line in self.lines(card) if (match := TREE_ROW.match(line))}

    def row(self, label: str, card: int | None = None) -> str:
        return self.rows(card)[label]

    def buttons(self, message: int | None = None) -> list[list[str]]:
        return self.telegram.labels(message or self.card)


@asynccontextmanager
async def chat(tmp_path, bitunix, eth="2000", renderer=None, exchange=None, live_enabled=True, **settings):
    """The whole bot wired together against the fakes, with ETH at a round price.

    With `exchange` (a FakeExchange) the Bitunix keys count as set, and the
    live broker trades on that fake account. `live_enabled` is LIVE_ENABLED.
    """
    bitunix.prices["ETHUSDT"] = eth
    pictures = []

    def quick(picture, art):   # what the bot asked to draw, instead of drawing it
        pictures.append(SimpleNamespace(picture=picture, art=art.stem))
        return b"a picture"

    async with await Store.open(tmp_path / "bot.db") as store:
        for key, value in settings.items():
            await store.set_setting(key, str(value))
        async with Market(bitunix.client()) as market:
            clock = Clock(START)
            broker = PaperBroker(store, market, clock)
            live = None
            if exchange is not None:
                exchange.clock = clock
                client = BitunixClient(FakeExchange.API_KEY, FakeExchange.SECRET, client=exchange.client())
                live = LiveBroker(store, market, client, clock)
            telegram = FakeTelegram()
            control = ControlBot(token="123456:TEST", owner_id=OWNER, store=store, market=market,
                                 broker=broker, live=live, live_enabled=live_enabled, session=telegram, clock=clock,
                                 renderer=renderer or quick)
            yield SimpleNamespace(
                store=store, market=market, broker=broker, clock=clock, bitunix=bitunix, pictures=pictures,
                telegram=telegram, control=control, phone=Phone(control, telegram, clock), live=live,
                exchange=exchange, quick=quick,
            )


def move(env, price, **time_passed) -> None:
    env.bitunix.prices["ETHUSDT"] = str(price)
    env.clock.advance(**(time_passed or {"seconds": 3}))


async def channel_post(env, text, *, age=timedelta(0)):
    """Save a signal the way the listener will: a channel post, `age` old when the bot saw it."""
    signal = parse_post(text, env.market.symbols).signal
    signal_id = await env.store.add_signal(
        signal, source="channel", raw_text=text, posted_at=env.clock() - age, detected_at=env.clock(),
        channel_id=-100123, message_id=7, is_late=age > LATE_AFTER,
    )
    return await env.store.get_signal(signal_id)


async def approved(env, text=ETH):
    """A card for this trade, approved: the position is open."""
    await env.phone.send(text)
    await env.phone.tap("Approve")
    return env.phone.card


# --------------------------------------------------------------------------
# Only the owner
# --------------------------------------------------------------------------

async def test_a_stranger_is_ignored_without_a_reply(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH, sender=STRANGER)
        await env.phone.send("/status", sender=STRANGER)
        await env.phone.photo("ETH long")   # the owner's, so the next line has a card to aim at
        await env.phone.tap_data(env.telegram.data(env.phone.card, "Approve"), env.phone.card, sender=STRANGER)

        assert await env.store.count_signals() == 1                 # only the owner's own photo
        assert len(env.telegram.calls) == 1                         # ... and its card: nothing else was sent
        assert await env.broker.positions() == []
        assert (await env.store.get_card(1)).status is CardStatus.WAITING


async def test_the_owner_is_only_heard_in_the_private_chat(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/pause", chat_type="group")
        assert env.telegram.calls == [] and await env.store.is_paused() is False


# --------------------------------------------------------------------------
# Manual trades: making a card
# --------------------------------------------------------------------------

async def test_a_manual_trade_gets_a_picture_card_with_its_plan_and_risk(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)

        lines = env.phone.lines()
        assert lines[:2] == ["🟢 <b>ETH/USDT · LONG · 5x</b>", "<code>PAPER</code> <code>MANUAL</code> · your trade · 13:00"]
        assert lines[2] == "<blockquote expandable>ETH long entry cmp tp 2100 sl 1900 lev 5</blockquote>"
        assert lines[3] == "🎯 <b>Plan</b>"
        assert lines[4] == "<code>├ Entry  </code>market ≈ 2000"
        assert env.phone.rows() == {
            "Entry": "market ≈ 2000", "TP": "2100", "SL": "1900", "Lev": "5x", "Size": "5 USDT · 24 USDT position",
            "At SL": "−1.23 USDT (−25.58%)", "At TP": "+1.17 USDT (+24.38%)", "Liq": "≈ 1604.81",
        }
        assert "⚖️ <b>Risk</b>" in lines
        assert lines[-2:] == ["<i>now 2000, unchanged since the post</i>", WAITING.format("13:30")]
        assert env.phone.buttons() == ALL_BUTTONS                    # nothing changed, so no Why ✱

        shown = env.telegram.messages[env.phone.card]
        assert shown["photo"] == b"a picture"
        [drawn] = env.pictures
        assert drawn.picture == SignalPicture("ETH/USDT", True, "Market entry", "14 Nov 2026 · 13:00", ("PAPER", "MANUAL"))
        assert drawn.art.startswith("alert_")

        record = await env.store.get_signal(1)
        assert record.source == "manual" and record.is_late is False and record.posted_at == START
        card = await env.store.get_card(1)
        assert card.status is CardStatus.WAITING and card.reference == D("2000") and card.photo is True
        assert card.message_id == env.phone.card and card.sent_at == START
        assert card.expires_at == START + timedelta(minutes=30)     # CARD_TTL_MIN


async def test_a_photo_with_a_caption_makes_a_card_under_the_photo(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        photo = await env.phone.photo("ETH short entry cmp tp 1900 sl 2100 lev 3 amt 10")
        assert env.phone.lines()[0] == "🔴 <b>ETH/USDT · SHORT · 3x</b>"
        assert env.phone.row("Size").startswith("10 USDT · ")         # a manual trade may set its own amount
        assert env.telegram.messages[env.phone.card]["reply_to"] == photo

        with_command = await env.phone.photo("/trade ETH long tp 2100 sl 1900")   # the same, written as a command
        assert env.telegram.messages[env.phone.card]["reply_to"] == with_command
        assert len(env.phone.cards) == 2


async def test_a_trade_with_no_text_explains_how_to_write_one(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/trade")
        assert "Send /trade followed by the trade" in env.telegram.last
        await env.phone.photo()
        assert "A photo with that text as its caption works too." in env.telegram.last
        assert await env.store.count_signals() == 0


async def test_the_bot_asks_for_a_missing_direction(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/trade ETH entry cmp tp 2100")
        assert env.telegram.last == "ETHUSDT: long or short? Or /cancel."
        await env.phone.send("maybe")
        assert "Send <code>long</code> or <code>short</code>" in env.telegram.last
        await env.phone.send("Long")

        assert env.phone.lines()[0].startswith("🟢 <b>ETH/USDT · LONG") and env.phone.row("TP") == "2100"
        assert "<blockquote expandable>ETH/USDT long\nETH entry cmp tp 2100</blockquote>" in env.phone.text()
        assert "INFERRED" not in env.phone.text()                    # the owner said it; nothing was guessed


async def test_the_bot_asks_for_a_missing_pair_and_then_the_direction(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/trade tp 1900 sl 2100 lev 4")
        assert env.telegram.last.startswith("Which pair is this trade for?")
        await env.phone.send("two words")
        assert "That does not look like a pair." in env.telegram.last
        await env.phone.send("eth")
        assert env.telegram.last == "ETHUSDT: long or short? Or /cancel."
        await env.phone.send("sell")

        assert env.phone.lines()[0] == "🔴 <b>ETH/USDT · SHORT · 4x</b>"
        assert (env.phone.row("TP"), env.phone.row("SL"), env.phone.row("Lev")) == ("1900", "2100", "4x")


async def test_the_time_of_the_last_answer_is_when_a_manual_trade_was_posted(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/trade ETH tp 2100 sl 1900 lev 5 entry cmp")
        env.clock.advance(minutes=5)          # the owner takes a while to answer
        await env.phone.send("long")
        record = await env.store.get_signal(1)
        assert record.posted_at == START + timedelta(minutes=5) and record.is_late is False
        assert "LATE" not in env.phone.text()


async def test_cancel_drops_the_question(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/cancel")
        assert env.telegram.last == "There is nothing to cancel."
        await env.phone.send("/trade ETH tp 2100")
        await env.phone.send("/cancel")
        assert env.telegram.last == "Cancelled. Nothing was changed."
        await env.phone.send("long")           # no longer an answer to anything
        assert "To make a trade card, send /trade" in env.telegram.last
        assert await env.store.count_signals() == 0


async def test_a_pair_bitunix_does_not_list_gets_a_card_that_cannot_be_approved(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/trade xyzcoin/usdt short tp 1 sl 2 lev 3")
        lines = env.phone.lines()
        assert lines[0] == "🔴 <b>XYZCOIN/USDT · SHORT · 3x</b>"
        assert "🎯 <b>From the post</b>" in lines
        assert env.phone.rows() == {"Entry": "not stated", "TP": "1", "SL": "2", "Lev": "3x"}
        assert "⛔ <b>Cannot be placed</b>: XYZCOINUSDT is not tradable on Bitunix: it is not listed there." in lines
        assert lines[-1] == "⏳ Only Reject is left. Open until 13:30."
        assert env.phone.buttons() == [["❌ Reject"]]                 # no Approve, no edit buttons

        await env.phone.tap_data("approve:1", env.phone.card)        # a forged tap gets nowhere
        assert env.telegram.alerts[-1].startswith("Cannot be placed: XYZCOINUSDT is not tradable")
        assert await env.broker.positions() == []


async def test_a_manual_trade_delivered_late_is_marked_and_measured_from_its_own_minute(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        sent = START - timedelta(minutes=10)     # the laptop slept; Telegram delivers the message ten minutes on
        bitunix.add_candle("ETHUSDT", sent, low=1940, high=1960, open=1950, close=1955)
        await env.phone.send(ETH, sent_at=sent)

        lines = env.phone.lines()
        assert lines[1] == ("<code>PAPER</code> <code>MANUAL</code> <code>LATE</code> · your trade · 12:50 · "
                            "10 min old when found")
        assert "<i>now 2000, up 2.56% since the post</i>" in lines     # from 1950 to 2000
        assert ("⚠️ <b>Needs a second tap</b>: The price has already run 2.6% past the post; "
                "SLIPPAGE_LIMIT_PCT is 2%.") in lines
        assert (await env.store.get_card(1)).reference == D("1950")
        assert (await env.store.get_signal(1)).is_late is True


async def test_a_card_is_still_sent_when_bitunix_cannot_be_reached(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        bitunix.failures = [503] * 6             # the price for the reference, then the price for the plan
        await env.phone.send(ETH)
        text = env.phone.text()
        assert "⚠️ Bitunix could not be reached, so the plan could not be worked out" in text
        assert env.phone.row("TP") == "2100" and env.phone.buttons() == ALL_BUTTONS
        assert (await env.store.get_card(1)).reference is None

        await env.phone.tap("Approve")           # Bitunix is back: the tap works the plan out and places it
        assert len(await env.broker.positions()) == 1


# --------------------------------------------------------------------------
# The picture: drawn for real, and what happens when it fails
# --------------------------------------------------------------------------

async def test_a_card_carries_a_real_1200_by_675_picture(tmp_path, bitunix):
    async with chat(tmp_path, bitunix, renderer=render) as env:
        await env.phone.send(ETH)
        picture = Image.open(io.BytesIO(env.telegram.messages[env.phone.card]["photo"]))
        assert (picture.format, picture.size) == ("JPEG", (1200, 675))


async def test_a_picture_telegram_refuses_becomes_a_text_card(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        env.telegram.refuse_photos = True
        await env.phone.send(ETH)
        card = await env.store.get_card(1)
        assert card.photo is False and env.telegram.messages[card.message_id]["photo"] is None
        assert env.phone.row("Entry") == "market ≈ 2000"             # the same caption, as a text message
        assert env.telegram.count(SendPhoto) == 1 and env.telegram.count(SendMessage) == 1

        await env.phone.tap("Amount")
        await env.phone.send("10")                # a text card is edited as text from now on
        assert env.phone.row("Size", card.message_id).startswith("<b>10 USDT</b>")
        assert env.telegram.count(EditMessageText) >= 1 and env.telegram.count(EditMessageCaption) == 0
        await env.phone.tap("Approve", card.message_id)
        assert env.phone.buttons(card.message_id) == OPEN_BUTTONS


async def test_a_picture_that_cannot_be_drawn_becomes_a_text_card(tmp_path, bitunix):
    def broken(picture, art):
        raise OSError("no such font")

    async with chat(tmp_path, bitunix, renderer=broken) as env:
        await env.phone.send(ETH)
        assert (await env.store.get_card(1)).photo is False
        assert env.telegram.count(SendPhoto) == 0
        assert env.phone.buttons() == ALL_BUTTONS                    # the signal is never lost to a picture


# --------------------------------------------------------------------------
# Channel cards
# --------------------------------------------------------------------------

async def test_a_channel_card_links_to_the_post_and_takes_no_amount_from_it(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        env.control.channel_name = "WILSON <SPACE>"
        record = await channel_post(env, "Eth/usdt\nLong position\nEntry cmp\nTp 2100\nSl 1900\nLeverage 5x\nAmt 50")
        card = await env.control.open_card(record)

        assert env.phone.lines()[:2] == [
            "🟢 <b>ETH/USDT · LONG · 5x</b>",
            '<code>PAPER</code> · from <a href="https://t.me/c/123/7">WILSON &lt;SPACE&gt;</a> · 13:00',   # private
        ]
        assert env.phone.row("Size").startswith("5 USDT · ")        # a channel post can never set the stake
        assert card.reference == D("2000") and card.status is CardStatus.WAITING

        env.control.channel_username = "wilson_space"               # a public channel has a username
        await env.control.open_card(record)
        assert 'from <a href="https://t.me/wilson_space/7">' in env.phone.lines()[1]


async def test_a_late_channel_card_shows_its_age_and_the_inferred_badge(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        text = (SAMPLES / "real" / "signal_ain_no_direction.txt").read_text(encoding="utf-8")
        record = await channel_post(env, text, age=timedelta(hours=2, minutes=5))
        await env.control.open_card(record)          # the fake has no candle for that minute

        lines = env.phone.lines()
        assert lines[1].startswith("<code>PAPER</code> <code>LATE</code> <code>DIRECTION INFERRED</code> · from ")
        assert lines[1].endswith(" · 10:55 · 2 h 5 min old when found")
        assert "ℹ️ <b>Direction inferred</b>: the TP is above the SL." in lines
        assert any(line.startswith("<i>") and "no price for the time of the post" in line for line in lines)
        assert (await env.store.get_card(1)).reference is None


async def test_a_reference_price_given_by_the_caller_is_used_as_it_is(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        record = await channel_post(env, "Eth/usdt\nShort\nTp 1900\nSl 2100")
        card = await env.control.open_card(record, reference=D("2040"))
        assert card.reference == D("2040")
        assert "<i>now 2000, down 1.96% since the post</i>" in env.phone.lines()   # a short, and it fell


# --------------------------------------------------------------------------
# Editing a card
# --------------------------------------------------------------------------

async def test_an_edit_asks_under_the_card_and_redraws_the_same_card(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        card = env.phone.card
        await env.phone.tap("Amount")
        prompt = env.telegram.sent[-1]
        assert env.telegram.messages[prompt]["reply_to"] == card
        assert env.telegram.last.splitlines() == [
            "💵 <b>New amount</b> · ETH/USDT LONG",
            "<code>├ Now    </code>5 USDT <i>(Kestrel default)</i>",
            "<code>└ Price  </code>2000",
            "Send the new amount in USDT, for example 10",
        ]
        assert env.phone.buttons(prompt) == [["↩️ Keep 5 USDT"]]
        await env.phone.send("10")

        assert env.phone.cards == [card]                              # no second card
        assert env.phone.row("Size", card) == "<b>10 USDT</b> <i>(yours)</i> ✎ · 50 USDT position"
        assert "✎ your edit" in env.phone.lines(card)[-2]
        assert env.telegram.last.splitlines() == [
            "✅ <b>Amount set to 10 USDT</b> (your edit)",
            "<code>└ Size  </code>50 USDT position",
            "The card above is updated ↑",
        ]
        assert env.phone.buttons(prompt) == []                        # the question is answered
        assert (await env.store.get_card(1)).edits == Edits(amount=D("10"))


async def test_keep_on_the_question_changes_nothing(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("TP")
        prompt = env.telegram.sent[-1]
        assert env.telegram.last.splitlines()[-1] == "Send a price (2100) or a profit % of the margin (600%)"
        await env.phone.tap("Keep 2100", prompt)
        assert prompt not in env.telegram.messages                    # the question went away
        assert env.telegram.alerts[-1] == "Nothing was changed."
        await env.phone.send("2200")                                  # no longer an answer
        assert "To make a trade card" in env.telegram.last
        assert (await env.store.get_card(1)).edits == Edits()


async def test_each_field_can_be_edited(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        for button, answer in [("Leverage", "x3"), ("TP", "2200"), ("SL", "1950"), ("Entry", "1990")]:
            await env.phone.tap(button)
            await env.phone.send(answer)
        rows = env.phone.rows()
        assert rows["Lev"] == "<b>3x</b> <i>(yours)</i> ✎"
        assert (rows["TP"], rows["SL"]) == ("<b>2200</b> <i>(yours)</i> ✎", "<b>1950</b> <i>(yours)</i> ✎")
        assert rows["Entry"] == "<b>limit 1990</b> <i>(yours)</i> ✎"
        # The entry shows on the picture, so the picture is drawn again for it.
        assert env.telegram.count(EditMessageMedia) == 1
        assert env.pictures[-1].picture.entry == "Limit entry"

        await env.phone.tap("Entry")
        await env.phone.send("market")
        assert env.phone.row("Entry") == "<b>market ≈ 2000</b> <i>(yours)</i> ✎"
        assert env.pictures[-1].picture.entry == "Market entry"
        assert (await env.store.get_card(1)).edits == Edits(
            leverage=3, entry=EntryKind.MARKET, take_profit=D("2200"), stop_loss=D("1950"))


async def test_leverage_above_the_cap_is_cut_and_why_says_so(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Leverage")
        await env.phone.send("20")
        assert env.phone.row("Lev") == "5x <i>(yours 20x)</i> ✱"
        assert env.phone.lines()[-2].startswith("<i>✱ changed by your limits · ")
        assert env.phone.buttons()[1] == ["🎯 TP", "🛡️ SL", "❔ Why ✱"]
        assert env.telegram.last.splitlines()[0] == "✅ <b>Leverage set to 5x</b> (capped by your limits)"
        await env.phone.tap("Why")
        assert env.telegram.alerts[-1] == "Lev 20x → 5x: MAX_LEVERAGE is 5"


async def test_a_value_that_is_not_a_number_is_asked_for_again(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("TP")
        await env.phone.send("soon")
        assert env.telegram.last == ("That is not a price above zero, or a profit % like 600%. "
                                     "Send it again, or /cancel.")
        await env.phone.send("-5")
        assert env.telegram.last == ("That is not a price above zero, or a profit % like 600%. "
                                     "Send it again, or /cancel.")
        await env.phone.send("-5%")
        assert env.telegram.last == "That is not a profit % above zero, like 600%. Send it again, or /cancel."
        await env.phone.send("2150")              # the question was still open
        assert env.phone.row("TP") == "<b>2150</b> <i>(yours)</i> ✎"


async def test_a_stop_loss_that_cannot_be_used_is_not_saved(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("SL")
        await env.phone.send("2050")              # above the price, on a long
        assert env.telegram.last == ("Your stop loss (2050) cannot be used: it is on the wrong side of "
                                     "the entry. Tap SL to send another.")
        assert env.phone.row("SL") == "1900"                          # the card kept the signal's value
        assert (await env.store.get_card(1)).edits == Edits()

        await env.phone.tap("SL")
        await env.phone.send("1500")              # beyond the liquidation price at 5x
        assert "at or beyond the estimated liquidation price (1604.81)" in env.telegram.last
        assert (await env.store.get_card(1)).edits == Edits()


async def test_reset_takes_the_owners_edit_away_again(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("SL")
        await env.phone.send("1950")
        assert env.phone.row("SL") == "<b>1950</b> <i>(yours)</i> ✎"
        await env.phone.tap("SL")
        assert "Send <code>reset</code> to undo your edit." in env.telegram.last
        await env.phone.send("reset")
        assert env.phone.row("SL") == "1900"
        assert env.telegram.last.splitlines()[:2] == ["✅ <b>SL back to 1900</b> (from the post)",
                                                      "<code>└ At SL  </code>−1.23 USDT (−25.58%)"]
        assert (await env.store.get_card(1)).edits == Edits()


async def test_working_on_a_card_gives_it_its_full_time_again(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        env.clock.advance(minutes=20)
        await env.phone.tap("Amount")             # 13:20: the card now lasts until 13:50
        env.clock.advance(minutes=20)
        assert await env.control.expire_cards() == 0
        await env.phone.send("8")                 # 13:40
        assert env.phone.row("Size").startswith("<b>8 USDT</b>")
        assert env.phone.lines()[-1] == WAITING.format("14:10")


async def test_an_answer_for_a_card_that_has_closed_changes_nothing(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        card = env.phone.card
        await env.phone.tap("Amount")
        prompt = env.telegram.sent[-1]
        await env.phone.tap("Reject", card)
        assert env.phone.buttons(prompt) == []    # the question went with the card
        await env.phone.send("10")
        assert "To make a trade card, send /trade" in env.telegram.last
        assert (await env.store.get_card(1)).edits == Edits()


@pytest.mark.parametrize("field, text, expected", [
    ("amount", " 12.5 ", Edits(amount=D("12.5"))),
    ("amount", "10usdt", Edits(amount=D("10"))),
    ("leverage", "5x", Edits(leverage=5)),
    ("leverage", "X7", Edits(leverage=7)),
    ("entry", "CMP", Edits(entry=EntryKind.MARKET)),
    ("entry", "0.0026", Edits(entry=D("0.0026"))),
    ("tp", "$0.4", Edits(take_profit=D("0.4"))),
    ("tp", "600%", Edits(tp_pct=D("600"))),
    ("tp", " +250.5 % ", Edits(tp_pct=D("250.5"))),
    ("sl", "0.002", Edits(stop_loss=D("0.002"))),
])
def test_what_the_owner_may_type_for_an_edit(field, text, expected):
    assert apply_edit(Edits(), field, text) == expected


@pytest.mark.parametrize("field, text", [
    ("amount", "0"), ("amount", "ten"), ("amount", "nan"), ("amount", "inf"), ("amount", ""),
    ("leverage", "2.5"), ("leverage", "0"), ("leverage", "-3"), ("leverage", "five"),
    ("tp", "market"), ("sl", "-1"), ("entry", "soon"),
    ("tp", "0%"), ("tp", "-50%"), ("tp", "lots%"), ("sl", "20%"), ("amount", "50%"),   # only the TP takes a %
])
def test_what_the_owner_may_not_type_for_an_edit(field, text):
    with pytest.raises(ValueError):
        apply_edit(Edits(), field, text)


def test_reset_clears_one_edit_and_leaves_the_others():
    edits = Edits(amount=D("10"), stop_loss=D("1950"))
    assert apply_edit(edits, "sl", "RESET") == Edits(amount=D("10"))
    assert apply_edit(edits, "tp", "reset") == edits               # nothing to clear is not an error


def test_a_tp_price_and_a_tp_percent_replace_each_other():
    assert apply_edit(Edits(tp_pct=D("600")), "tp", "2.5") == Edits(take_profit=D("2.5"))
    assert apply_edit(Edits(take_profit=D("2.5")), "tp", "300%") == Edits(tp_pct=D("300"))
    assert apply_edit(Edits(tp_pct=D("600"), leverage=10), "tp", "reset") == Edits(leverage=10)


async def test_a_tp_percent_stays_that_percent_when_the_leverage_changes(tmp_path, bitunix):
    async with chat(tmp_path, bitunix, MAX_LEVERAGE=0) as env:
        await env.phone.send(ETH)                     # ETH at 2000, TP 2100, SL 1900, 5x
        await env.phone.tap("TP")
        rows = last_rows(env)
        assert rows["Now"] == "2100 (+25%) <i>(from your trade)</i>"   # 5% up at 5x is 25% of the margin
        assert rows["Yours"] == "2100 (+25%)"                         # the TP the trade was typed with
        assert env.telegram.last.splitlines()[-1] == "Send a price (2100) or a profit % of the margin (600%)"
        await env.phone.send("600%")
        assert env.phone.row("TP") == "<b>4400</b> <i>(yours: +600%)</i> ✎"      # a 120% move at 5x
        assert env.telegram.last.splitlines()[:2] == [
            "✅ <b>TP set to 4400</b> (your edit: +600%)",
            "<code>└ At TP  </code>+28.75 USDT (+599%)",             # after both fees
        ]
        await env.phone.tap("Leverage")
        await env.phone.send("40")                    # above the old cap of 5x: with MAX_LEVERAGE 0 it stays
        assert env.phone.row("Lev") == "<b>40x</b> <i>(yours)</i> ✎"
        assert env.phone.row("TP") == "<b>2300</b> <i>(yours: +600%)</i> ✎"      # still 600%: a 15% move at 40x
        assert (await env.store.get_card(1)).edits == Edits(leverage=40, tp_pct=D("600"))
        await env.phone.tap("TP")
        await env.phone.send("reset")                 # back to the post's TP
        assert env.phone.row("TP") == "2100"
        assert (await env.store.get_card(1)).edits == Edits(leverage=40)


async def test_max_leverage_0_takes_the_post_leverage_and_says_where_its_sl_fits(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/set MAX_LEVERAGE 0")
        assert env.telegram.last == "<code>MAX_LEVERAGE</code> is now 0."   # and no setting warnings
        await env.phone.send("/trade ETH long entry cmp tp 2100 sl 1980 lev 40")
        assert env.phone.row("Lev") == "40x" and env.phone.row("SL") == "1980"   # used as posted
        # An SL 5% away does not fit at 40x: the default replaces it, and the card says where it would fit.
        await env.phone.send("/trade ETH long entry cmp tp 2100 sl 1900 lev 40")
        assert env.phone.row("SL") == "1990 <i>(post 1900)</i> ✱"
        assert "ℹ️ Your trade's SL fits at up to 17x." in env.phone.lines()


# --------------------------------------------------------------------------
# Approve
# --------------------------------------------------------------------------

async def test_approve_places_the_trade_and_the_card_becomes_the_open_trade(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        env.clock.advance(seconds=12)
        await env.phone.tap("Approve")

        [trade] = await env.broker.positions()
        assert trade.status is TradeStatus.OPEN and trade.signal_id == 1
        assert trade.fill_price == D("2000") and trade.quantity == D("0.012")
        card = await env.store.get_card(1)
        assert card.status is CardStatus.EXECUTED and card.trade_id == trade.id
        assert card.approved_at == card.closed_at == START + timedelta(seconds=12)
        assert env.telegram.alerts[-1] == "Order placed."
        assert len(env.telegram.sent) == 1                            # one message per trade: the card itself

        lines = env.phone.lines()
        assert lines[:3] == ["🟢 <b>ETH/USDT · LONG · 5x</b>", "<code>PAPER</code> <code>MANUAL</code> · your trade · 13:00",
                             "📈 <b>Open</b> since 13:00 · 0.0 s"]
        assert env.phone.rows() == {"Entry": "2000", "Now": "2000", "So far": "<b>≈ −0.03 USDT</b> (−0.60%)",
                                    "TP": "2100", "SL": "1900"}
        assert "<i>After fees. Tap 🔄 to update.</i>" in lines
        # The fill report the brief asks for, folded away under the card.
        assert ("<blockquote expandable>🧾 Fill details\n"
                "Fill 2000 · 0.012 ETH\n"
                "24 USDT position · 4.8 USDT margin\n"
                "Fee 0.0144 USDT · liquidation ≈ 1604.81\n"
                "Timing: posted → detected 0.0 s → card sent 0.0 s → approved 12 s → order confirmed 0.0 s "
                "(total 12 s)</blockquote>") in env.phone.text()
        assert env.phone.buttons() == OPEN_BUTTONS


async def test_a_second_approve_cannot_place_a_second_trade(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        card = env.phone.card
        await env.phone.tap("Approve")
        await env.phone.tap_data("approve:1", card)          # a tap that was already on its way
        assert env.telegram.alerts[-1] == "This card is closed."
        assert len(await env.store.all_trades()) == 1


async def test_the_guards_run_again_at_the_moment_of_approve(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)                 # nothing stood in its way when the card was drawn
        await env.phone.send("/pause")
        await env.phone.tap("Approve")

        assert await env.broker.positions() == []
        assert env.telegram.alerts[-1] == "Cannot be placed: Trading is paused. Send /resume to start again."
        assert "⛔ <b>Cannot be placed</b>: Trading is paused. Send /resume to start again." in env.phone.lines()
        assert (await env.store.get_card(1)).status is CardStatus.WAITING
        assert env.phone.buttons() == ALL_BUTTONS

        await env.phone.send("/resume")
        await env.phone.tap("Approve")
        assert len(await env.broker.positions()) == 1


async def test_a_price_that_ran_away_needs_a_second_tap(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        move(env, 2050)                           # 2.5% up since the card; SLIPPAGE_LIMIT_PCT is 2
        await env.phone.tap("Approve")

        assert await env.broker.positions() == []
        assert env.telegram.alerts[-1] == ("Warning: The price has already run 2.5% past the post; "
                                           "SLIPPAGE_LIMIT_PCT is 2%. Tap “Approve anyway” to go ahead.")
        assert env.phone.buttons()[-1] == ["⚠️ Approve anyway", "❌ Reject"]
        assert ("⚠️ <b>Needs a second tap</b>: The price has already run 2.5% past the post; "
                "SLIPPAGE_LIMIT_PCT is 2%.") in env.phone.lines()

        await env.phone.tap("Approve anyway")
        [trade] = await env.broker.positions()
        assert trade.fill_price == D("2050")


async def test_the_second_tap_only_counts_for_a_short_while(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        move(env, 2050)
        await env.phone.tap("Approve")
        env.clock.advance(seconds=CONFIRM_WINDOW.total_seconds() + 1)
        await env.phone.tap("Approve anyway")     # too long after the warning: warned again, nothing placed
        assert await env.broker.positions() == []
        assert env.telegram.alerts[-1].startswith("Warning: The price has already run 2.5%")
        await env.phone.tap("Approve anyway")
        assert len(await env.broker.positions()) == 1


async def test_a_warning_leaves_time_for_the_second_tap_even_on_a_card_about_to_expire(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        move(env, 2050, minutes=29)
        await env.phone.tap("Approve")            # 13:29, one minute before the card would have expired
        assert env.phone.lines()[-1] == WAITING.format("13:59")
        env.clock.advance(seconds=90)             # 13:30:30: past the old deadline, inside the two minutes
        await env.phone.tap("Approve anyway")
        assert len(await env.broker.positions()) == 1


async def test_an_edit_after_the_warning_asks_for_the_warning_again(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        move(env, 2050)
        await env.phone.tap("Approve")
        await env.phone.tap("Amount")
        await env.phone.send("10")                # the plan changed, so the earlier warning no longer covers it
        assert env.phone.buttons()[-1] == ["✅ Approve", "❌ Reject"]
        await env.phone.tap("Approve")
        assert await env.broker.positions() == []


async def test_a_call_whose_stop_loss_was_hit_since_the_post_is_refused(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        move(env, 1890)                           # through the signal's stop loss of 1900
        await env.phone.tap("Approve")
        assert await env.broker.positions() == []
        assert env.telegram.alerts[-1] == ("Cannot be placed: The price (1890) has already passed the "
                                           "signal's stop loss (1900). This call is over.")
        assert ("⛔ <b>Cannot be placed</b>: The price (1890) has already passed the signal's stop loss (1900). "
                "This call is over.") in env.phone.lines()


async def test_a_take_profit_reached_since_the_post_needs_a_second_tap(tmp_path, bitunix):
    async with chat(tmp_path, bitunix, SLIPPAGE_LIMIT_PCT="10") as env:
        await env.phone.send(ETH)
        move(env, 2110)                           # past the signal's take profit of 2100
        await env.phone.tap("Approve")
        assert await env.broker.positions() == []
        assert "has already reached the signal's take profit (2100)" in env.telegram.alerts[-1]
        assert env.phone.row("TP") == "2278.8 <i>(post 2100)</i> ✱"
        await env.phone.tap("Why")
        assert env.telegram.alerts[-1].startswith("TP 2100 → 2278.8: the price has already reached it")
        await env.phone.tap("Approve anyway")
        [trade] = await env.broker.positions()
        assert trade.take_profit == D("2278.8")


async def test_why_sends_a_long_list_of_reasons_as_a_reply(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/trade ETH long entry cmp tp 9000000 sl 1000 lev 20")   # three values cut by the limits
        card = env.phone.card
        assert env.phone.row("TP").endswith("<i>(post 9000000)</i> ✱") and env.phone.row("Lev") == "5x <i>(post 20x)</i> ✱"
        await env.phone.tap("Why")
        assert env.telegram.alerts[-1] == "The reasons are in the reply under the card."
        reply = env.telegram.sent[-1]
        assert env.telegram.messages[reply]["reply_to"] == card
        assert env.telegram.last.startswith("❔ <b>Why ✱</b>\n")
        assert "Lev 20x → 5x: MAX_LEVERAGE is 5" in env.telegram.last and "TP 9000000 → " in env.telegram.last


async def test_a_stop_loss_the_owner_typed_is_never_swapped_for_the_default(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("SL")
        await env.phone.send("1980")
        move(env, 1975)                           # the price falls through the owner's own stop loss
        await env.phone.tap("Approve")

        assert await env.broker.positions() == []
        assert env.telegram.alerts[-1] == ("Cannot be placed: Your stop loss (1980) cannot be used: it is on "
                                           "the wrong side of the entry. Tap SL to send another.")
        await env.phone.tap("SL")
        await env.phone.send("1900")
        await env.phone.tap("Approve")
        [trade] = await env.broker.positions()
        assert trade.stop_loss == D("1900")


async def test_only_one_position_per_pair(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await approved(env)
        await env.phone.send(ETH)                 # a second card for the same pair
        assert "⛔ <b>Cannot be placed</b>: There is already a position or an order on ETHUSDT." in env.phone.lines()
        await env.phone.tap("Approve")
        assert len(await env.store.all_trades()) == 1


async def test_a_card_stays_open_when_the_broker_cannot_place_the_order(tmp_path, bitunix, monkeypatch):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)

        async def no_order(plan, signal_id=None):
            raise BrokerError("No price for ETHUSDT.")
        monkeypatch.setattr(env.broker, "open", no_order)
        await env.phone.tap("Approve")
        assert env.telegram.alerts[-1] == "The order was not placed: No price for ETHUSDT."
        assert (await env.store.get_card(1)).status is CardStatus.WAITING
        assert env.phone.buttons() == ALL_BUTTONS


async def test_approve_says_so_when_bitunix_cannot_be_reached(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        bitunix.failures = [503] * 3
        await env.phone.tap("Approve")
        assert env.telegram.alerts[-1] == "Bitunix could not be reached. Nothing was placed. Try again."
        assert await env.broker.positions() == []
        assert (await env.store.get_card(1)).status is CardStatus.WAITING


# --------------------------------------------------------------------------
# Reject and expiry
# --------------------------------------------------------------------------

async def test_reject_closes_the_card(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        card = env.phone.card
        env.clock.advance(seconds=30)
        await env.phone.tap("Reject")

        assert env.phone.lines()[-1] == "❌ <b>Rejected</b> at 13:00:30."
        assert env.phone.buttons() == []
        assert (await env.store.get_card(1)).status is CardStatus.REJECTED
        await env.phone.tap_data("approve:1", card)
        assert env.telegram.alerts[-1] == "This card is closed."
        assert await env.store.all_trades() == []


async def test_an_unanswered_card_expires_and_can_never_execute(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        card = env.phone.card
        env.clock.advance(minutes=29)
        assert await env.control.expire_cards() == 0
        env.clock.advance(minutes=2)
        assert await env.control.expire_cards() == 1

        assert env.phone.lines()[-1] == ("⌛ <b>Expired</b> at 13:30:00. It was not answered in time "
                                         "and can no longer be approved.")
        assert env.phone.buttons() == []
        assert (await env.store.get_card(1)).status is CardStatus.EXPIRED
        await env.phone.tap_data("approve:1", card)
        assert env.telegram.alerts[-1] == "This card is closed."
        assert await env.store.all_trades() == []


async def test_a_tap_on_a_card_past_its_time_expires_it_on_the_spot(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        env.clock.advance(minutes=31)             # the regular check has not come round yet
        await env.phone.tap("Approve")
        assert env.telegram.alerts[-1] == "This card is closed."
        assert await env.store.all_trades() == []
        assert (await env.store.get_card(1)).status is CardStatus.EXPIRED
        assert env.phone.buttons() == []


async def test_starting_up_tidies_the_cards_and_says_hello(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        stale = env.phone.card
        env.clock.advance(minutes=20)
        await env.phone.send(ETH)
        env.clock.advance(minutes=15)             # the first card is past its time, the second is not
        await env.phone.send("/pause")

        await env.control.start()
        try:
            dropped = [call for call in env.telegram.calls if isinstance(call, DeleteWebhook)]
            assert [call.drop_pending_updates for call in dropped] == [True]    # nothing stale is acted on
            [menu] = [call for call in env.telegram.calls if isinstance(call, SetMyCommands)]
            assert [command.command for command in menu.commands] == [name for name, _ in MENU]
            assert "card" in [command.command for command in menu.commands]
            assert "⌛ <b>Expired</b>" in env.phone.lines(stale)[-1]
            assert env.phone.buttons() == ALL_BUTTONS
            assert env.telegram.last.splitlines() == [
                "<b>Kestrel started in PAPER mode.</b>",
                "<code>├ Open     </code>0 positions and orders",
                "<code>├ Waiting  </code>1 card",
                "<code>└ Night    </code>auto off",
                "Anything you sent while it was off was not acted on.",
                "⏸️ Trading is paused. Send /resume to allow executions.",
            ]
        finally:
            await env.control.stop()


# --------------------------------------------------------------------------
# The card through the trade's life
# --------------------------------------------------------------------------

async def test_a_take_profit_redraws_the_card_and_sends_a_result_picture(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        card = await approved(env)
        move(env, 2100, hours=3)
        await env.broker.check()

        lines = env.phone.lines(card)
        assert lines[2] == "✅ <b>Closed at take profit</b>"
        assert env.phone.rows(card) == {"Opened": "13:00 at 2000", "Closed": "16:00 at 2100",
                                        "Result": "<b>+1.17 USDT</b> (+24.38%)", "Held": "3 h"}
        assert lines[-1] == "<i>After both fees (0.0295 USDT).</i>"
        assert env.phone.buttons(card) == []

        result = env.telegram.sent[-1]
        assert env.telegram.last == "🟢 ETH/USDT LONG closed at take profit · <b>+1.17 USDT</b>"
        assert env.telegram.messages[result]["photo"] is not None
        assert env.phone.buttons(result) == [["🖼️ Share", "📈 Stats", "🗑️ Delete"]]
        drawn = env.pictures[-1]
        assert drawn.art.startswith("win_")
        assert drawn.picture == ResultPicture(
            label="TAKE PROFIT HIT", label_color="#F4B942", pair="ETH/USDT", side="LONG 5x", long=True,
            big="+24.38%", good=True, amount="+1.17 USDT", note="on the 4.8 USDT margin",
            stats=(("ENTRY", "2000"), ("EXIT", "2100"), ("HELD", "3 h")), date="14 Nov 2026", pills=("PAPER", "MANUAL"))


async def test_a_loss_is_drawn_as_a_loss(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        card = await approved(env)
        move(env, 1890, minutes=1)
        await env.broker.check()
        assert env.phone.lines(card)[2] == "🛑 <b>Closed at stop loss</b>"
        assert env.phone.row("Result", card) == "<b>−1.23 USDT</b> (−25.58%)"
        assert env.telegram.last == "🔴 ETH/USDT LONG closed at stop loss · <b>−1.23 USDT</b>"
        assert env.pictures[-1].art.startswith("loss_") and env.pictures[-1].picture.big == "−25.58%"


async def test_a_big_win_gets_the_big_win_art(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await approved(env, "/trade ETH long entry cmp tp 2500 sl 1900 lev 5")
        move(env, 2500, hours=1)                  # +25% on the price at 5x: more than the margin
        await env.broker.check()
        assert env.pictures[-1].art.startswith("bigwin_")


async def test_a_limit_order_waits_fills_and_is_told(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Entry")
        await env.phone.send("1970")
        await env.phone.tap("Approve")
        card = env.phone.card
        assert env.phone.lines(card)[2] == "🕓 <b>Waiting to fill</b> at 1970"
        assert env.phone.rows(card) == {"Now": "2000", "TP": "2100", "SL": "1900", "Cancel": "at 13:30 if not filled"}
        assert "🧾 Order details\nLimit 1970 · 0.012 ETH" in env.phone.text(card)
        assert env.phone.buttons(card) == [["✋ Cancel order"]]

        move(env, 1970)
        await env.broker.check()
        assert env.phone.lines(card)[2].startswith("📈 <b>Open</b> since 13:00")
        assert env.phone.row("Entry", card) == "1970"
        assert env.phone.buttons(card) == OPEN_BUTTONS
        assert env.telegram.last == ("✅ <b>Limit order filled</b> at 1970: ETH/USDT LONG is open. "
                                     "The TP and SL are in place.")
        assert env.telegram.messages[env.telegram.sent[-1]]["reply_to"] == card


async def test_a_limit_order_that_runs_out_is_cancelled_and_told(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Entry")
        await env.phone.send("1970")
        await env.phone.tap("Approve")
        card = env.phone.card
        move(env, 1980, minutes=31)                     # LIMIT_TTL_MIN passes and the price never came
        await env.broker.check()
        assert env.phone.lines(card)[2] == "⚪ <b>Order cancelled</b>"
        assert env.phone.row("Ended", card).endswith(", the price did not reach it in time")
        assert env.phone.buttons(card) == []
        assert env.telegram.last == ("⚪ The ETH/USDT LONG limit order is cancelled: the price did not reach "
                                     "1970 within LIMIT_TTL_MIN. Nothing was traded.")


async def test_a_waiting_limit_order_can_be_cancelled_with_close(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Entry")
        await env.phone.send("1970")
        await env.phone.tap("Approve")
        move(env, 1990, minutes=2)
        await env.phone.send("/close ETH")
        assert env.telegram.last == ("⚪ The ETH/USDT LONG limit order is cancelled: you cancelled it before "
                                     "it filled. Nothing was traded.")
        assert await env.broker.positions() == []


async def test_refresh_fetches_the_price_again(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        card = await approved(env)
        move(env, 2040, minutes=8)
        await env.phone.tap("Refresh", card)
        assert env.phone.lines(card)[2] == "📈 <b>Open</b> since 13:00 · 8 min"
        assert env.phone.row("Now", card) == "2040"
        assert env.phone.row("So far", card) == "<b>≈ +0.45 USDT</b> (+9.39%)"
        assert env.telegram.alerts[-1] == "Updated."


async def test_close_now_asks_first_and_keep_changes_nothing(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        card = await approved(env)
        move(env, 2040, minutes=8)
        await env.phone.tap("Close now", card)
        question = env.telegram.sent[-1]
        assert env.telegram.messages[question]["reply_to"] == card
        assert env.telegram.last.splitlines() == [
            "✋ <b>Close ETH/USDT LONG now?</b>",
            "<code>├ Price   </code>2040",
            "<code>├ Result  </code>≈ +0.45 USDT (+9.39%)",
            "<code>└ How     </code>at the market price, win or lose",
            "The TP and SL are cancelled with it.",
        ]
        assert env.phone.buttons(question) == [["✅ Yes, close it", "↩️ Keep it open"]]
        await env.phone.tap("Keep it open", question)
        assert question not in env.telegram.messages
        assert len(await env.broker.positions()) == 1


async def test_close_now_closes_through_the_close_path(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        card = await approved(env)
        move(env, 2040, minutes=8)
        await env.phone.tap("Close now", card)
        question = env.telegram.sent[-1]
        await env.phone.tap("Yes, close it", question)

        assert await env.broker.positions() == []
        [trade] = await env.store.all_trades()
        assert (trade.status, trade.exit_reason, trade.exit_price) == (TradeStatus.CLOSED, ExitReason.MANUAL, D("2040"))
        assert question not in env.telegram.messages
        assert env.telegram.alerts[-1] == "Closed."
        assert env.phone.lines(card)[2] == "✋ <b>Closed by you</b>"
        assert env.telegram.last == "🟢 ETH/USDT LONG closed by you · <b>+0.45 USDT</b>"

        await env.phone.tap_data(f"closeyes:{trade.id}", card)       # a second tap that was on its way
        assert env.telegram.alerts[-1] == "This trade has already ended. Nothing was done."
        await env.phone.tap_data(f"close:{trade.id}", card)
        assert env.telegram.alerts[-1] == "This trade has already ended. Nothing was done."


async def test_cancel_order_asks_and_cancels_a_waiting_limit_order(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Entry")
        await env.phone.send("1970")
        await env.phone.tap("Approve")
        card = env.phone.card
        await env.phone.tap("Cancel order", card)
        question = env.telegram.sent[-1]
        assert env.telegram.last.splitlines()[0] == "✋ <b>Cancel the ETH/USDT LONG order?</b>"
        await env.phone.tap("Yes, cancel it", question)
        assert await env.broker.positions() == []
        assert env.phone.lines(card)[2] == "⚪ <b>Order cancelled</b>"
        assert env.telegram.alerts[-1] == "Cancelled."


async def test_the_baseline_book_is_never_reported(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        signal = parse_post("Eth/usdt\nLong\nTp 2100\nSl 1900", env.market.symbols).signal
        account = await load_account(env.broker, env.store, now=env.clock())
        result = await assess(signal, settings=env.store.settings, market=env.market, account=account)
        await env.broker.open(result.plan, book=Book.BASELINE)
        move(env, 2100)
        await env.broker.check()
        assert env.telegram.calls == []


# --------------------------------------------------------------------------
# Share cards
# --------------------------------------------------------------------------

async def test_share_asks_whether_to_show_the_usdt_and_sends_the_picture(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await approved(env)
        move(env, 2100, hours=3)
        await env.broker.check()
        result = env.telegram.sent[-1]
        await env.phone.tap("Share", result)
        question = env.telegram.sent[-1]
        assert env.telegram.last.splitlines() == [
            "🖼️ <b>Share card</b> · ETH/USDT LONG",
            "<code>├ Result  </code>+24.38% · +1.17 USDT",
            "<code>└ Closed  </code>14 Nov, at take profit",
            "Show the USDT amount on the picture?",
        ]
        assert env.phone.buttons(question) == [["💵 % and USDT", "🙈 Only %"]]

        await env.phone.tap("Only %", question)
        shared = env.telegram.sent[-1]
        assert question not in env.telegram.messages                  # answered
        assert env.telegram.last == SHARE_CAPTION
        assert env.phone.buttons(shared) == [["🎲 Another picture", "🗑️ Delete"]]
        drawn = env.pictures[-1].picture
        assert (drawn.amount, drawn.note, drawn.big) == (None, "Return on the margin", "+24.38%")

        art = env.pictures[-1].art
        await env.phone.tap("Another picture", shared)
        assert env.telegram.count(EditMessageMedia) == 1               # the same message, a new picture
        assert env.pictures[-1].art != art and env.pictures[-1].picture.amount is None
        await env.phone.tap("Delete", shared)
        assert shared not in env.telegram.messages


async def test_the_card_command_finds_the_latest_closed_trade(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/card")
        assert env.telegram.last == "There is no closed trade yet. A share card needs a trade that has ended."
        await approved(env)
        move(env, 1890, minutes=1)
        await env.broker.check()
        await env.phone.send("/card BTC")
        assert env.telegram.last == "There is no closed trade on BTCUSDT yet. A share card needs a trade that has ended."
        await env.phone.send("/card eth")
        assert env.telegram.last.splitlines()[:2] == ["🖼️ <b>Share card</b> · ETH/USDT LONG",
                                                      "<code>├ Result  </code>−25.58% · −1.23 USDT"]
        await env.phone.tap("% and USDT", env.telegram.sent[-1])
        assert env.pictures[-1].picture.amount == "−1.23 USDT"


async def test_the_result_picture_has_stats_and_delete(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await approved(env)
        move(env, 2100, hours=3)
        await env.broker.check()
        result = env.telegram.sent[-1]
        await env.phone.tap("Stats", result)
        assert env.telegram.last.startswith("📈 <b>Statistics</b>")
        await env.phone.tap("Delete", result)
        assert result not in env.telegram.messages


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

async def test_close_ends_a_position_at_the_market_price(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/close")
        assert env.telegram.last.startswith("Say which pair, for example <code>/close AKE</code>.")
        await env.phone.send("/close eth")
        assert env.telegram.last == "There is no position or order on ETHUSDT."

        card = await approved(env)
        await env.phone.send("/pause")                  # the kill switch stops new trades, never a close
        move(env, 2010, minutes=5)
        before = env.telegram.count(SendMessage), env.telegram.count(SendPhoto)
        await env.phone.send("/close ETH/USDT")
        assert (env.telegram.count(SendMessage), env.telegram.count(SendPhoto)) == (before[0], before[1] + 1)
        assert env.telegram.last == "🟢 ETH/USDT LONG closed by you · <b>+0.09 USDT</b>"
        assert env.phone.lines(card)[2] == "✋ <b>Closed by you</b>"
        assert await env.broker.positions() == []


async def test_status_is_a_picture_with_the_details_folded_away(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await approved(env)
        await env.phone.send("/trade BTC long tp 70000 sl 67000")
        await env.phone.send("/status")
        status = env.telegram.sent[-1]
        lines = env.telegram.last.splitlines()
        assert lines[0] == "📊 Paper balance <b>100.00 USDT</b> · 1 open"
        assert lines[1:] == [
            "<blockquote expandable>⚙️ <b>Details</b>",
            "<code>├ Trading  </code>on",
            "<code>├ Auto     </code>off",
            "<code>├ Channel  </code>not watched (the listener is off)",
            "<code>├ Open     </code>1 of 3 (ETHUSDT)",
            "<code>├ Waiting  </code>1 card",
            "<code>├ Free     </code>95.19 USDT",
            "<code>└ Today    </code>0.00 USDT</blockquote>",
        ]
        assert env.phone.buttons(status) == [["🔄 Refresh", "📂 Positions"]]
        drawn = env.pictures[-1]
        assert drawn.art.startswith("status_")
        assert drawn.picture == StatusPicture(
            label="PAPER BALANCE", balance="100.00", change="0.00 USDT · 0.00% all time", good=True,
            stats=(("TRADES", "0"), ("WON", "0"), ("LOST", "0"), ("OPEN", "1")), night=None,
            date="14 Nov 2026", pills=("PAPER",))

        move(env, 1900)
        await env.broker.check()
        await env.phone.send("/pause")
        await env.phone.tap("Refresh", status)                        # the same message, drawn again
        lines = env.telegram.messages[status]["text"].splitlines()
        assert lines[0] == "📊 Paper balance <b>98.77 USDT</b> · nothing open · ⏸️ <b>paused</b>"
        assert "<code>├ Trading  </code><b>PAUSED</b>, nothing executes until /resume" in lines
        assert lines[-2:] == ["<code>├ Free     </code>98.77 USDT", "<code>└ Today    </code>−1.23 USDT</blockquote>"]
        assert env.pictures[-1].picture.stats == (("TRADES", "1"), ("WON", "0"), ("LOST", "1"), ("OPEN", "0"))
        assert env.pictures[-1].picture.change == "−1.23 USDT · −1.23% all time"


async def test_pause_and_resume(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/pause")
        assert await env.store.is_paused() is True and env.telegram.last.startswith("<b>Paused.</b>")
        await env.phone.send("/resume")
        assert await env.store.is_paused() is False and env.telegram.last.startswith("Resumed.")


async def test_settings_are_listed_and_changed(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/set default_amount_usdt 12.5")
        assert env.telegram.last == "<code>DEFAULT_AMOUNT_USDT</code> is now 12.5."
        assert env.store.settings["DEFAULT_AMOUNT_USDT"] == D("12.5")

        await env.phone.send("/settings")
        lines = env.telegram.last.splitlines()
        assert "<code>DEFAULT_AMOUNT_USDT</code> = 12.5 *" in lines       # marked as changed
        assert "<code>MAX_LEVERAGE</code> = 5" in lines
        assert "<code>AUTO_WINDOW_END</code> = 07:00" in lines

        await env.phone.send(ETH)                       # and a new card uses it
        assert env.phone.row("Size").startswith("12.5 USDT · ")


async def test_set_refuses_what_it_cannot_take(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/set")
        assert env.telegram.last.startswith("Use it like this: <code>/set DEFAULT_AMOUNT_USDT 10</code>")
        await env.phone.send("/set COFFEE 3")
        assert env.telegram.last == "There is no setting called COFFEE. /settings lists them."
        await env.phone.send("/set MAX_LEVERAGE lots")
        assert env.telegram.last == "Not changed: MAX_LEVERAGE must be a whole number."
        await env.phone.send("/set MODE live")          # live mode has its own two switches
        assert env.telegram.last.startswith("MODE cannot be changed with /set.")
        assert env.store.settings["MODE"] == "paper" and env.store.changed_settings() == set()

        await env.phone.send("/set SLIPPAGE_LIMIT_PCT")  # the name alone explains the setting
        assert env.telegram.last.splitlines() == [
            "<code>SLIPPAGE_LIMIT_PCT</code> = 2",
            "How far the price may have run before a trade is held back.",
            "Placeholder: 2",
        ]


async def test_set_warns_when_the_settings_clash(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/set PCT_BASIS price")
        assert "⚠️ DEFAULT_SL_PCT (20%) is too wide at 5x" in env.telegram.last
        await env.phone.send("/settings")
        assert "⚠️ DEFAULT_SL_PCT (20%) is too wide at 5x" in env.telegram.last


async def test_auto_on_and_off_flip_the_switch(tmp_path, bitunix):
    # The night auto mode itself is tested in test_auto.py.
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/auto")
        assert env.telegram.last == "Auto mode is off. Send /auto on or /auto off."
        await env.phone.send("/auto on")
        assert env.store.settings["AUTO_ENABLED"] is True
        assert "Auto mode is switched on." in env.telegram.last
        assert env.telegram.messages[env.telegram.sent[-1]]["photo"] is not None
        assert env.pictures[-1].art == "night"
        assert env.pictures[-1].picture == NightPicture("00:00 to 07:00", "5 USDT a trade · at most 2 a night",
                                                        "Africa/Lagos · 14 Nov 2026", ("PAPER",))
        await env.phone.send("/status")
        assert "on, window 00:00 to 07:00 (Africa/Lagos), outside it now." in env.telegram.last
        assert env.pictures[-1].picture.night == "00:00 to 07:00"
        await env.phone.send("/auto off")
        assert env.store.settings["AUTO_ENABLED"] is False
        assert env.telegram.last == "Auto mode is switched off. Every card waits for Approve."


async def test_positions_lists_open_trades_and_waiting_orders(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/positions")
        assert env.telegram.last == "📂 No open trades and no waiting orders."

        await approved(env)
        await env.phone.send("/trade BTC long entry 68000 tp 70000 sl 67000 lev 5")
        await env.phone.tap("Approve")
        move(env, 2040, minutes=90)
        await env.phone.send("/positions")
        assert env.telegram.last.split("\n\n") == [
            "📂 <b>Open trades</b> · 2",
            "🟢 <b>ETH/USDT · LONG · 5x</b> · open 1 h 30 min\n"
            "<code>├ Entry   </code>2000\n"
            "<code>├ Now     </code>2040\n"
            "<code>├ So far  </code>≈ +0.45 USDT (+9.39%)\n"
            "<code>├ TP      </code>2100\n"
            "<code>└ SL      </code>1900",
            "🟢 <b>BTC/USDT · LONG · 5x</b> · waiting to fill\n"
            "<code>├ Limit   </code>68000\n"
            "<code>├ Now     </code>68286\n"
            "<code>└ Cancel  </code>at 13:30 if not filled",
            "<i>Results so far are after both fees.</i>",
        ]


async def test_stats_show_both_books_and_lead_with_the_number_of_closed_trades(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await approved(env)
        move(env, 2100)
        await env.broker.check()
        await env.phone.send("/stats")
        assert env.telegram.last.splitlines() == [
            "📈 <b>Statistics</b> · <code>PAPER</code>",
            "Signals: 0 from the channel, 1 manual",
            "",
            "<b>Your trades: 1 closed trade</b>",
            "<code>├ Record      </code>1 won, 0 lost (win rate 100%)",
            "<code>├ Avg win     </code>+1.17 USDT",
            "<code>├ Avg loss    </code>none yet",
            "<code>├ Total       </code>+1.17 USDT after fees",
            "<code>├ Expectancy  </code>+1.17 USDT per trade",
            "<code>└ Ended       </code>1 TP",
            "",
            "<b>Baseline: 0 closed trades</b>",
            "<i>Every channel signal, traded with the default settings.</i>",
            "",
            "⚠️ Fewer than 30 closed trades is a small sample. These numbers say little yet.",
        ]


async def test_export_sends_the_signals_and_the_trades_as_two_files(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await approved(env)
        await env.phone.send("/export")

        (signals_name, signals), (trades_name, trades) = env.telegram.documents
        assert signals_name == "kestrel_signals_20261114_1200.csv"
        assert trades_name == "kestrel_trades_20261114_1200.csv"
        header, row = signals.splitlines()
        assert header.startswith("signal_id,source,channel_id,message_id,posted_at_utc")
        assert row == ("1,manual,,,2026-11-14 12:00:00,2026-11-14 12:00:00,no,ETHUSDT,LONG,no,no,no,market,"
                       ",,,2100,1900,5,,,,,,,,,,,,ETH long entry cmp tp 2100 sl 1900 lev 5")
        header, row = trades.splitlines()
        assert header.startswith("trade_id,signal_id,book,auto,mode,status,pair,direction")
        assert row.startswith("1,1,owner,no,paper,open,ETHUSDT,LONG,5,0.012,market,,2100,1900,4.8,")
        assert env.telegram.texts[-2:] == [
            "Signals: 1", "Trades of both books: 1. The signal_id column links to the signals file."]


# --------------------------------------------------------------------------
# Live mode: the two switches, and live trades after a restart
# --------------------------------------------------------------------------

def last_rows(env) -> dict[str, str]:
    """The tree rows of the newest message."""
    return env.phone.rows(env.telegram.sent[-1])


async def test_live_mode_stays_off_without_the_bitunix_keys(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/live")
        assert env.telegram.last.startswith("Live mode is <b>off</b>.") and "(now missing)" in env.telegram.last
        await env.phone.send("/live confirm")
        assert env.telegram.last.startswith(
            "Live mode stays off: BITUNIX_API_KEY and BITUNIX_SECRET_KEY are not in .env.")
        assert env.store.settings["MODE"] == "paper" and env.control.broker is env.broker
        await env.phone.send("/paper")
        assert env.telegram.last == "Paper mode is on. No real orders are placed."
        assert env.store.settings["MODE"] == "paper"


async def test_live_mode_stays_off_until_live_enabled_is_true(tmp_path, bitunix, exchange):
    async with chat(tmp_path, bitunix, exchange=exchange, live_enabled=False) as env:
        await env.phone.send("/live confirm")
        assert env.telegram.last.startswith("Live mode stays off: LIVE_ENABLED is not true in .env.")
        assert env.store.settings["MODE"] == "paper" and env.control.broker is env.broker
        assert exchange.requests == []                    # Bitunix was not even asked


async def test_live_mode_stays_off_when_bitunix_refuses_the_key(tmp_path, bitunix, exchange):
    async with chat(tmp_path, bitunix, exchange=exchange) as env:
        exchange.refuse[live_module.ACCOUNT_PATH] = (10004, "The current ip is not in the apikey ip whitelist")
        await env.phone.send("/live confirm")
        assert env.telegram.last == (
            "Live mode stays off: the key check on Bitunix failed. Bitunix said: The current ip is not in the "
            "apikey ip whitelist (code 10004): this server's IP address is not on the API key's IP list on Bitunix")
        assert env.store.settings["MODE"] == "paper" and env.control.broker is env.broker


async def test_live_confirm_switches_on_and_approve_places_a_real_order(tmp_path, bitunix, exchange):
    async with chat(tmp_path, bitunix, exchange=exchange) as env:
        await env.phone.send("/live confirm")
        assert env.telegram.last.splitlines()[0] == (
            "🔴 <b>LIVE mode is on.</b> Approve now places real orders on Bitunix, with real money.")
        rows = last_rows(env)
        assert rows["Free"] == "50 USDT in the futures account"
        assert rows["Positions"] == "one-way mode; each trade on isolated margin"
        assert rows["Night"] == "auto off"
        assert rows["Restart"] == "comes back in paper mode: send /live confirm again"
        assert env.store.settings["MODE"] == "live" and env.control.broker is env.live

        await env.phone.send(ETH)
        assert "<code>LIVE</code>" in env.phone.lines()[1]
        await env.phone.tap("Approve")
        [order] = exchange.sent(live_module.PLACE_ORDER_PATH)
        assert (order["qty"], order["tpPrice"], order["slPrice"]) == ("0.012", "2100", "1900")
        [trade] = await env.live.positions()
        assert trade.status is TradeStatus.OPEN and trade.mode == "live"
        assert env.phone.buttons() == OPEN_BUTTONS and "📈 <b>Open</b>" in env.phone.text()
        assert await env.broker.positions() == []         # nothing on paper

        await env.phone.send("/status")                   # the balance is Bitunix's own
        assert env.telegram.last.startswith("📊 Live balance on Bitunix <b>49.99 USDT</b> · 1 open")
        assert last_rows(env)["Free"] == "45.19 USDT" and last_rows(env)["In use"] == "4.8 USDT in positions and orders"
        assert env.pictures[-1].picture.label == "LIVE BALANCE"

        await env.phone.send("/paper")
        assert env.telegram.last.splitlines() == [
            "Paper mode is on. No real orders are placed.",
            "📡 1 live trade(s) are still running on Bitunix, with their TP and SL there. Kestrel keeps watching "
            "them, and ✋ Close now and /close still work.",
        ]
        assert env.store.settings["MODE"] == "paper" and env.control.broker is env.broker
        await env.phone.send("/positions")
        assert "ETH/USDT · LONG · 5x</b> · <code>LIVE</code>" in env.telegram.last
        await env.phone.send("/close ETH")                # in paper mode, it still closes the live trade
        assert exchange.sent(live_module.FLASH_CLOSE_PATH) == [{"positionId": trade.position_id}]
        [closed] = await env.store.closed_trades(Book.OWNER, mode="live")
        assert closed.id == trade.id and closed.exit_reason is ExitReason.MANUAL
        assert isinstance(env.pictures[-1].picture, ResultPicture)


async def test_a_mode_switch_redraws_waiting_cards_and_stops_their_countdowns(tmp_path, bitunix, exchange):
    async with chat(tmp_path, bitunix, exchange=exchange, AUTO_ENABLED="true", AUTO_WINDOW_START="12:00",
                    AUTO_WINDOW_END="14:00") as env:
        record = await channel_post(env, "ETH/USDT\nLong position\nEntry cmp\nTp 2100\nSl 1900\nLeverage 5x")
        card = await env.control.open_card(record)
        assert card.auto_at is not None                   # a night card, counting down on paper
        assert "<code>PAPER</code>" in env.phone.lines(card.message_id)[1]

        await env.phone.send("/live confirm")
        assert "1 waiting card(s) now show LIVE: Approve places them for real." in env.telegram.last
        assert "1 card(s) stopped counting down, because the mode changed." in env.telegram.last
        assert "a night card that counts down places a real order" in last_rows(env)["Night"]
        assert "<code>LIVE</code>" in env.phone.lines(card.message_id)[1]
        stored = await env.store.get_card(card.id)
        assert stored.auto_at is None and "mode changed between paper and live" in stored.auto_note

        await env.phone.send("/paper")
        assert "1 waiting card(s) now show PAPER." in env.telegram.last
        assert "<code>PAPER</code>" in env.phone.lines(card.message_id)[1]
        assert exchange.sent(live_module.PLACE_ORDER_PATH) == []


async def test_after_a_restart_the_bot_is_in_paper_mode_and_still_looks_after_live_trades(tmp_path, bitunix,
                                                                                          exchange):
    """The owner's check 1: after a restart in paper mode, a live position is still checked against
    Bitunix at startup, watched, reported and closable."""
    async with chat(tmp_path, bitunix, exchange=exchange) as env:
        await env.phone.send("/live confirm")
        card = await approved(env)
        [trade] = await env.live.positions()
        exchange.tpsl.clear()                             # while the bot was off, the stop loss went missing

        # The restart: a new bot and a new live broker, on the same database and in the same chat.
        client = BitunixClient(FakeExchange.API_KEY, FakeExchange.SECRET, client=exchange.client())
        live = LiveBroker(env.store, env.market, client, env.clock)
        control = ControlBot(token="123456:TEST", owner_id=OWNER, store=env.store, market=env.market,
                             broker=env.broker, live=live, live_enabled=True, session=env.telegram,
                             clock=env.clock, renderer=env.quick)
        phone = Phone(control, env.telegram, env.clock)
        await control.start()
        try:
            hello = env.telegram.last.splitlines()
            assert hello[0] == "<b>Kestrel started in PAPER mode.</b>"
            assert ("🔴 Live mode was on before the restart. Kestrel is back in <b>paper mode</b>: no real orders. "
                    "Send /live confirm to trade live again.") in hello
            assert any(line.startswith("📡 1 live trade(s) are still running on Bitunix") for line in hello)
            assert env.store.settings["MODE"] == "paper" and control.broker is env.broker

            await live.check(startup=True)                # the watcher's first look
            assert len(exchange.stop_losses(trade.position_id)) == 1    # the missing stop loss is back
            assert env.telegram.last == ("🔎 <b>Live trades checked against Bitunix</b>\n"
                                         "• ETHUSDT LONG: open on Bitunix, its stop loss is in place.")

            await phone.send("/positions")
            assert "<code>LIVE</code>" in env.telegram.last
            await phone.tap("Close now", card)            # the card from before the restart still works
            await phone.tap("Yes, close it", env.telegram.sent[-1])
            [closed] = await env.store.closed_trades(Book.OWNER, mode="live")
            assert closed.id == trade.id and closed.exit_reason is ExitReason.MANUAL
            assert phone.buttons(card) == []                # the card shows the closed trade
            assert isinstance(env.pictures[-1].picture, ResultPicture)
            assert exchange.positions == {}
        finally:
            await control.stop()
            await client.close()


async def test_card_4_of_the_first_live_test_shows_the_open_trade_after_the_fix(tmp_path, bitunix, exchange):
    """The first live test (16 Nov 2026): the order filled, but the card stayed on "Waiting for Bitunix to
    confirm the fill", because Bitunix wrote the position's side as BUY. After the fix and a restart in
    paper mode the card is the open trade, with Refresh and Close now, and nothing else was placed."""
    first = json.loads((FIXTURES / "live_first_test.json").read_text(encoding="utf-8"))
    bitunix.pairs.append(first["trading_pair"])
    bitunix.tiers["XRPUSDT"] = first["tiers"]
    bitunix.prices["XRPUSDT"] = "0.9612"
    exchange.position_mode = "HEDGE"
    async with chat(tmp_path, bitunix, exchange=exchange) as env:
        await env.phone.send("/live confirm")
        await env.phone.send("/trade XRP long entry cmp lev 2 amt 1")
        assert env.phone.row("TP").startswith("1.1534") and env.phone.row("SL").startswith("0.8651")
        card = env.phone.card
        exchange.fill = "none"                         # as on the day: the fill is not matched while Approve waits
        await env.phone.tap("Approve")
        assert "Waiting for Bitunix to confirm the fill" in env.phone.text(card)
        assert env.phone.buttons(card) == [["✋ Cancel order"]]
        [trade] = await env.live.positions()
        # Bitunix as it was then: the order filled, and the position and its TP and SL as Bitunix answered.
        exchange.orders[trade.order_id].update(status="FILLED", tradeQty="2", fee="-0.00115356")
        exchange.positions = {row["positionId"]: dict(row) for row in first["pending_positions"]}
        exchange.tpsl = {row["id"]: dict(row) for row in first["pending_tpsl"]}
        await env.phone.send("/paper")
        asked = len(exchange.requests)

        # update.sh restarts the bot: a new bot and a new live broker, on the same database and chat.
        client = BitunixClient(FakeExchange.API_KEY, FakeExchange.SECRET, client=exchange.client())
        live = LiveBroker(env.store, env.market, client, env.clock)
        control = ControlBot(token="123456:TEST", owner_id=OWNER, store=env.store, market=env.market,
                             broker=env.broker, live=live, live_enabled=True, session=env.telegram,
                             clock=env.clock, renderer=env.quick)
        phone = Phone(control, env.telegram, env.clock)
        await control.start()
        try:
            # The hello counts the live trade that still runs (it said "0 positions and orders" on the day).
            assert "<code>├ Open     </code>1 positions and orders (1 live)" in env.telegram.last.splitlines()
            await live.check(startup=True)             # the watcher's first look
            assert [path for method, path, _ in exchange.requests[asked:] if method == "POST"] == []   # no SL, no close
            assert phone.buttons(card) == OPEN_BUTTONS and "📈 <b>Open</b>" in phone.text(card)
            rows = phone.rows(card)
            assert (rows["Entry"], rows["TP"], rows["SL"]) == ("0.9613", "1.1534", "0.8651")
            assert ("✅ <b>Order filled</b> at 0.9613: XRP/USDT LONG is open. The TP and SL are in place."
                    in env.telegram.texts)
            assert env.telegram.last == ("🔎 <b>Live trades checked against Bitunix</b>\n"
                                         "• XRPUSDT LONG: open on Bitunix, its stop loss is in place.")
            assert not any("did not open" in text for text in env.telegram.texts)

            bitunix.prices["XRPUSDT"] = "0.9437"       # and Close now works on it, in paper mode, as on the day
            await phone.tap("Close now", card)
            await phone.tap("Yes, close it", env.telegram.sent[-1])
            assert exchange.sent(live_module.FLASH_CLOSE_PATH) == [{"positionId": "2226648834554673980"}]
            assert phone.buttons(card) == []
            result = env.pictures[-1].picture           # Bitunix showed -0.037486 USDT, ROI -3.89%
            assert isinstance(result, ResultPicture) and result.big == "−3.89%"
            [closed] = await env.store.closed_trades(Book.OWNER, mode="live")
            assert closed.pnl == D("-0.037486")
        finally:
            await control.stop()
            await client.close()


async def test_status_in_live_mode_says_when_bitunix_does_not_answer(tmp_path, bitunix, exchange):
    async with chat(tmp_path, bitunix, exchange=exchange) as env:
        await env.phone.send("/live confirm")
        exchange.unreachable = True
        await env.phone.send("/status")
        assert env.telegram.last.startswith("📊 Live balance on Bitunix <b>unknown</b> · nothing open")
        assert last_rows(env)["Free"] == "unknown: Bitunix did not answer"


async def test_a_live_limit_order_that_fills_in_part_is_reported_with_its_part(tmp_path, bitunix, exchange):
    async with chat(tmp_path, bitunix, exchange=exchange) as env:
        exchange.fill = D("0.005")
        await env.phone.send("/live confirm")
        await env.phone.send("/trade ETH long entry 1990 tp 2100 sl 1900 lev 5")
        await env.phone.tap("Approve")
        assert "🕓 <b>Waiting to fill</b> at 1990" in env.phone.text()
        env.clock.advance(minutes=31)                    # LIMIT_TTL_MIN: the rest is cancelled
        await env.live.check()
        assert env.telegram.last.startswith("🟡 <b>Limit order filled in part</b>: 0.005 of 0.012 at 1990. "
                                            "The rest is cancelled.")
        assert env.phone.buttons() == OPEN_BUTTONS


async def test_start_is_a_welcome_picture_with_the_desk_and_the_commands(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/start")
        home = env.telegram.sent[-1]
        text = env.telegram.last
        assert text.splitlines()[:3] == ["👋 <b>Welcome back to Kestrel</b>", "Signals in. You decide.",
                                         "<blockquote>📊 <b>Your desk</b>"]
        assert "<code>├ Mode     </code>PAPER · no real orders" in text
        assert "<code>└ Night    </code>auto off</blockquote>" in text
        assert "<blockquote expandable>📖 <b>Commands</b>\n/status: mode, balance and open trades\n" in text
        for name, _ in MENU:
            assert f"/{name}" in text, name
        assert env.phone.buttons(home) == [["📊 Status", "📂 Positions", "📈 Stats"],
                                           ["⚙️ Settings", "🌙 Night auto", "⏸️ Pause"]]
        assert env.pictures[-1].picture == WelcomePicture() and env.pictures[-1].art == "banner"

        await env.phone.send("/dance")
        assert env.telegram.last == "I do not know that command. Send /start for the list."
        await env.phone.send("ETH long tp 2100")       # a trade without /trade is not acted on
        assert "To make a trade card, send /trade" in env.telegram.last
        assert await env.store.count_signals() == 0


async def test_the_home_buttons_do_what_their_commands_do(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/start")
        home = env.telegram.sent[-1]
        await env.phone.tap("Pause", home)
        assert await env.store.is_paused() is True
        assert env.telegram.last.startswith("<b>Paused.</b>")
        assert env.phone.buttons(home)[1][2] == "▶️ Resume"            # the home screen follows
        assert "PAPER · <b>paused</b>, nothing executes" in env.telegram.messages[home]["text"]
        await env.phone.tap("Resume", home)
        assert await env.store.is_paused() is False and env.phone.buttons(home)[1][2] == "⏸️ Pause"

        await env.phone.tap("Night auto", home)        # it says how to switch; it never switches by itself
        assert env.telegram.last == "Auto mode is off. Send /auto on or /auto off."
        assert env.store.settings["AUTO_ENABLED"] is False
        await env.phone.tap("Positions", home)
        assert env.telegram.last == "📂 No open trades and no waiting orders."
        await env.phone.tap("Settings", home)
        assert env.telegram.last.startswith("⚙️ <b>Settings</b>")
        await env.phone.tap("Stats", home)
        assert env.telegram.last.startswith("📈 <b>Statistics</b>")
        await env.phone.tap("Status", home)
        assert env.telegram.last.startswith("📊 Paper balance")


async def test_a_crash_while_handling_a_message_is_told_to_the_owner(tmp_path, bitunix, monkeypatch):
    async with chat(tmp_path, bitunix) as env:
        async def broken():
            raise RuntimeError("disk full")
        monkeypatch.setattr(env.broker, "positions", broken)
        await env.phone.send("/status")
        assert env.telegram.last.startswith("Something went wrong while handling that.")


async def test_odd_characters_in_what_the_owner_types_cannot_break_a_message(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:        # FakeTelegram refuses text Telegram could not parse
        await env.phone.send("/trade <b>ETH</b> long & strong\ntp 2100 sl 1900")
        assert "&lt;b&gt;ETH&lt;/b&gt; long &amp; strong" in env.phone.text()   # quoted, not read as HTML
        assert env.phone.lines()[0].startswith("🟢 <b>ETH/USDT · LONG")
        await env.phone.send("/set <KEY> 1")
        assert env.telegram.last == "There is no setting called &lt;KEY&gt;. /settings lists them."
        await env.phone.send("/set TIMEZONE <Mars>")
        assert env.telegram.last == "Not changed: TIMEZONE must be a timezone name such as Africa/Lagos."
        await env.phone.send("/close <&>")
        assert env.telegram.last.startswith("Say which pair")


@pytest.mark.parametrize("text", [
    "a < b", "fish & chips", "<b>never closed", "<i><b>crossed</i></b>", "<div>not a Telegram tag</div>",
    "<a>no address</a>", '<b class="x">bold</b>', "<blockquote folded>x</blockquote>",
])
def test_the_fake_telegram_refuses_what_the_real_one_would(text):
    check_telegram_html('<b>fine</b> 1 &lt; 2 &amp; <code>/set</code>\n<blockquote>a\nb</blockquote>'
                        '<blockquote expandable>c</blockquote> <a href="https://t.me/c/1/2">post</a>')
    with pytest.raises(AssertionError):
        check_telegram_html(text)


async def test_a_tap_that_names_no_real_button_changes_nothing(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        card = env.phone.card
        before = len(env.telegram.sent), env.telegram.count(EditMessageCaption)
        await env.phone.tap_data("edit:1:nonsense", card)      # a field that does not exist
        await env.phone.tap_data("approve:999", card)          # a card that does not exist
        await env.phone.tap_data("launch", card)               # not a button at all
        await env.phone.tap_data("refresh:abc", card)          # a trade that is not a number
        assert env.telegram.alerts[-3:] == ["This card is closed.", "That button no longer works.",
                                            "That trade is no longer here."]
        assert (len(env.telegram.sent), env.telegram.count(EditMessageCaption)) == before
        assert (await env.store.get_card(1)).status is CardStatus.WAITING
        assert await env.store.all_trades() == []


async def test_a_card_whose_message_was_deleted_can_still_be_closed(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        gone = TelegramBadRequest(method=EditMessageCaption(caption="x"), message="Bad Request: message to edit not found")
        env.telegram.failures = [gone]                         # Telegram refuses the redraw
        await env.phone.tap("Reject")
        assert (await env.store.get_card(1)).status is CardStatus.REJECTED   # the database is right all the same
        assert env.telegram.alerts[-1] == "Rejected."
