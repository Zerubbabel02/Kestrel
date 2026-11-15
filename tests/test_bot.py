"""Control bot tests.

Telegram is played by FakeTelegram and Bitunix by FakeBitunix, and the clock
is moved by hand. Each test talks to the bot the way the owner's phone would:
it sends messages and taps buttons, then reads what the chat shows.

Most tests trade ETH at 2000 with the placeholder settings, like the paper
broker tests: 5 USDT at 5x buys 0.012 ETH (a 24 USDT position, 4.8 USDT of
margin), and the entry fee is 0.0144 USDT.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteWebhook, EditMessageText, SendMessage, SetMyCommands
from aiogram.types import Update

from kestrel.bot import CONFIRM_WINDOW, MENU, ControlBot, apply_edit
from kestrel.brokers.base import BrokerError
from kestrel.brokers.paper import PaperBroker
from kestrel.market import Market
from kestrel.models import LATE_AFTER, Book, CardStatus, Edits, EntryKind, TradeStatus
from kestrel.parser import parse_post
from kestrel.risk import assess, load_account
from kestrel.store import Store

from conftest import SAMPLES, Clock, FakeTelegram, check_telegram_html

OWNER, STRANGER = 42, 99
START = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)   # 13:00 on the owner's clock (Africa/Lagos)
ETH = "/trade ETH long entry cmp tp 2100 sl 1900 lev 5"
ALL_BUTTONS = [["Amount", "Leverage"], ["Entry", "TP", "SL"], ["✅ Approve", "❌ Reject"]]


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

    async def tap(self, label: str, card: int | None = None) -> None:
        """Tap the button with this label on a card: the newest card, unless one is named."""
        card = card or self.card
        await self.tap_data(self.telegram.data(card, label), card)

    async def tap_data(self, data: str, card: int, *, sender=OWNER) -> None:
        """Send a button's data straight in, as an old or a forged tap would arrive."""
        await self._deliver({"callback_query": {
            "id": f"tap{self._updates + 1}", "chat_instance": "x", "data": data,
            "from": {"id": sender, "is_bot": False, "first_name": "Someone"},
            "message": {"message_id": card, "date": 0, "chat": {"id": OWNER, "type": "private"}},
        }})

    @property
    def cards(self) -> list[int]:
        """The message IDs of the cards in the chat, oldest first."""
        return [message_id for message_id in self.telegram.sent
                if "\nPair: " in self.telegram.messages[message_id]["text"]]

    @property
    def card(self) -> int:
        return self.cards[-1]

    def text(self, card: int | None = None) -> str:
        return self.telegram.messages[card or self.card]["text"]

    def lines(self, card: int | None = None) -> list[str]:
        return self.text(card).splitlines()

    def buttons(self, card: int | None = None) -> list[list[str]]:
        return self.telegram.labels(card or self.card)


@asynccontextmanager
async def chat(tmp_path, bitunix, eth="2000", **settings):
    """The whole bot wired together against the fakes, with ETH at a round price."""
    bitunix.prices["ETHUSDT"] = eth
    async with await Store.open(tmp_path / "bot.db") as store:
        for key, value in settings.items():
            await store.set_setting(key, str(value))
        async with Market(bitunix.client()) as market:
            clock = Clock(START)
            broker = PaperBroker(store, market, clock)
            telegram = FakeTelegram()
            control = ControlBot(token="123456:TEST", owner_id=OWNER, store=store, market=market,
                                 broker=broker, session=telegram, clock=clock)
            yield SimpleNamespace(
                store=store, market=market, broker=broker, clock=clock, bitunix=bitunix,
                telegram=telegram, control=control, phone=Phone(control, telegram, clock),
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

async def test_a_manual_trade_gets_a_card_with_every_value_and_its_source(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)

        lines = env.phone.lines()
        assert lines[:3] == ["<b>PAPER · MANUAL</b>", "<b>ETHUSDT LONG</b>", "Manual trade · posted 14 Nov 13:00"]
        assert "<blockquote>ETH long entry cmp tp 2100 sl 1900 lev 5</blockquote>" in lines
        for line in [
            "Pair: ETHUSDT (signal)", "Direction: LONG (signal)",
            "Entry: market, about 2000 (signal)", "TP: 2100 (signal)", "SL: 1900 (signal)",
            "Leverage: 5x (signal)", "Amount: 5 USDT (default)",
            "Position: 24 USDT (0.012 ETH)", "Liquidation: about 1604.81",
            "Loss at SL: 1.23 USDT", "Gain at TP: 1.17 USDT",
            "Price now: 2000 at 13:00:00", "Moved: 0% since the post",
            "Waiting for your answer until 13:30.",
        ]:
            assert line in lines, line
        assert env.phone.buttons() == ALL_BUTTONS

        record = await env.store.get_signal(1)
        assert record.source == "manual" and record.is_late is False and record.posted_at == START
        card = await env.store.get_card(1)
        assert card.status is CardStatus.WAITING and card.reference == D("2000")
        assert card.message_id == env.phone.card and card.sent_at == START
        assert card.expires_at == START + timedelta(minutes=30)     # CARD_TTL_MIN


async def test_a_photo_with_a_caption_makes_a_card_under_the_photo(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        photo = await env.phone.photo("ETH short entry cmp tp 1900 sl 2100 lev 3 amt 10")
        assert "<b>ETHUSDT SHORT</b>" in env.phone.lines()
        assert "Amount: 10 USDT (signal)" in env.phone.lines()        # a manual trade may set its own amount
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

        assert "<b>ETHUSDT LONG</b>" in env.phone.lines() and "TP: 2100 (signal)" in env.phone.lines()
        assert "<blockquote>ETH/USDT long\nETH entry cmp tp 2100</blockquote>" in env.phone.text()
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

        assert "<b>ETHUSDT SHORT</b>" in env.phone.lines()
        for line in ["TP: 1900 (signal)", "SL: 2100 (signal)", "Leverage: 4x (signal)"]:
            assert line in env.phone.lines()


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
        assert "<b>XYZCOINUSDT SHORT</b>" in lines
        assert "• XYZCOINUSDT is not tradable on Bitunix: it is not listed there." in lines
        assert ["Entry: not stated", "TP: 1", "SL: 2", "Leverage: 3x"] == lines[6:10]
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
        assert lines[0] == "<b>PAPER · MANUAL · LATE</b>"
        assert lines[2] == "Manual trade · posted 14 Nov 12:50 · 10 min old when found"
        assert "Moved: 2.56% in the trade's direction since the post" in lines     # from 1950 to 2000
        assert "• The price has already run 2.6% past the post; SLIPPAGE_LIMIT_PCT is 2%." in lines
        assert (await env.store.get_card(1)).reference == D("1950")
        assert (await env.store.get_signal(1)).is_late is True


async def test_a_card_is_still_sent_when_bitunix_cannot_be_reached(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        bitunix.failures = [503] * 6             # the price for the reference, then the price for the plan
        await env.phone.send(ETH)
        text = env.phone.text()
        assert "⚠️ Bitunix could not be reached, so the plan could not be worked out" in text
        assert "TP: 2100" in env.phone.lines() and env.phone.buttons() == ALL_BUTTONS
        assert (await env.store.get_card(1)).reference is None

        await env.phone.tap("Approve")           # Bitunix is back: the tap works the plan out and places it
        assert len(await env.broker.positions()) == 1


# --------------------------------------------------------------------------
# Channel cards (the listener will send these in Milestone 4)
# --------------------------------------------------------------------------

async def test_a_channel_card_names_the_channel_and_takes_no_amount_from_the_post(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        env.control.channel_name = "WILSON <SPACE>"
        record = await channel_post(env, "Eth/usdt\nLong position\nEntry cmp\nTp 2100\nSl 1900\nLeverage 5x\nAmt 50")
        card = await env.control.open_card(record)

        lines = env.phone.lines()
        assert lines[:3] == ["<b>PAPER</b>", "<b>ETHUSDT LONG</b>", "WILSON &lt;SPACE&gt; · posted 14 Nov 13:00"]
        assert "Amount: 5 USDT (default)" in lines     # a channel post can never set the stake
        assert card.reference == D("2000") and card.status is CardStatus.WAITING


async def test_a_late_channel_card_shows_its_age_and_the_inferred_badge(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        text = (SAMPLES / "real" / "signal_ain_no_direction.txt").read_text(encoding="utf-8")
        record = await channel_post(env, text, age=timedelta(hours=2, minutes=5))
        await env.control.open_card(record)          # the fake has no candle for that minute

        lines = env.phone.lines()
        assert lines[0] == "<b>PAPER · LATE · DIRECTION INFERRED</b>"
        assert lines[2] == "Signal channel · posted 14 Nov 10:55 · 2 h 5 min old when found"
        assert "Direction: LONG (inferred: the TP is above the SL)" in lines
        assert "Moved since the post: not known (no price for the time of the post)" in lines
        assert (await env.store.get_card(1)).reference is None


async def test_a_reference_price_given_by_the_caller_is_used_as_it_is(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        record = await channel_post(env, "Eth/usdt\nShort\nTp 1900\nSl 2100")
        card = await env.control.open_card(record, reference=D("2040"))
        assert card.reference == D("2040")
        assert "Moved: 1.96% in the trade's direction since the post" in env.phone.lines()   # a short, and it fell


# --------------------------------------------------------------------------
# Editing a card
# --------------------------------------------------------------------------

async def test_an_edit_redraws_the_same_card_in_place(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        card = env.phone.card
        await env.phone.tap("Amount")
        assert env.telegram.last.startswith("ETHUSDT: Send the new amount in USDT, for example 10.")
        await env.phone.send("10")

        assert env.phone.cards == [card]                              # no second card
        assert "Amount: 10 USDT (edited)" in env.phone.lines(card)
        assert "Position: 50 USDT (0.025 ETH)" in env.phone.lines(card)
        assert env.telegram.last == "Amount changed. The card above is updated."
        assert (await env.store.get_card(1)).edits == Edits(amount=D("10"))


async def test_each_field_can_be_edited(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        for button, answer in [("Leverage", "x3"), ("TP", "2200"), ("SL", "1950"), ("Entry", "1990")]:
            await env.phone.tap(button)
            await env.phone.send(answer)
        lines = env.phone.lines()
        for line in ["Leverage: 3x (edited)", "TP: 2200 (edited)", "SL: 1950 (edited)",
                     "Entry: limit order at 1990 (edited)"]:
            assert line in lines, line

        await env.phone.tap("Entry")
        await env.phone.send("market")
        assert "Entry: market, about 2000 (edited)" in env.phone.lines()
        assert (await env.store.get_card(1)).edits == Edits(
            leverage=3, entry=EntryKind.MARKET, take_profit=D("2200"), stop_loss=D("1950"))


async def test_leverage_above_the_cap_is_cut_and_the_card_says_why(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Leverage")
        await env.phone.send("20")
        assert "Leverage: 5x (capped)\n    was 20x: MAX_LEVERAGE is 5" in env.phone.text()


async def test_a_value_that_is_not_a_number_is_asked_for_again(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("TP")
        await env.phone.send("soon")
        assert env.telegram.last == "That is not a number above zero. Send it again, or /cancel."
        await env.phone.send("-5")
        assert env.telegram.last == "That is not a number above zero. Send it again, or /cancel."
        await env.phone.send("2150")              # the question was still open
        assert "TP: 2150 (edited)" in env.phone.lines()


async def test_a_stop_loss_that_cannot_be_used_is_not_saved(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("SL")
        await env.phone.send("2050")              # above the price, on a long
        assert env.telegram.last == ("Your stop loss (2050) cannot be used: it is on the wrong side of "
                                     "the entry. Tap SL to send another.")
        assert "SL: 1900 (signal)" in env.phone.lines()               # the card kept the signal's value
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
        assert "SL: 1950 (edited)" in env.phone.lines()
        await env.phone.tap("SL")
        await env.phone.send("reset")
        assert "SL: 1900 (signal)" in env.phone.lines()
        assert (await env.store.get_card(1)).edits == Edits()


async def test_working_on_a_card_gives_it_its_full_time_again(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        env.clock.advance(minutes=20)
        await env.phone.tap("Amount")             # 13:20: the card now lasts until 13:50
        env.clock.advance(minutes=20)
        assert await env.control.expire_cards() == 0
        await env.phone.send("8")                 # 13:40
        assert "Amount: 8 USDT (edited)" in env.phone.lines()
        assert env.phone.lines()[-1] == "Waiting for your answer until 14:10."


async def test_an_answer_for_a_card_that_has_closed_changes_nothing(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Amount")
        await env.phone.tap("Reject")
        await env.phone.send("10")                # the question went with the card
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
    ("sl", "0.002", Edits(stop_loss=D("0.002"))),
])
def test_what_the_owner_may_type_for_an_edit(field, text, expected):
    assert apply_edit(Edits(), field, text) == expected


@pytest.mark.parametrize("field, text", [
    ("amount", "0"), ("amount", "ten"), ("amount", "nan"), ("amount", "inf"), ("amount", ""),
    ("leverage", "2.5"), ("leverage", "0"), ("leverage", "-3"), ("leverage", "five"),
    ("tp", "market"), ("sl", "-1"), ("entry", "soon"),
])
def test_what_the_owner_may_not_type_for_an_edit(field, text):
    with pytest.raises(ValueError):
        apply_edit(Edits(), field, text)


def test_reset_clears_one_edit_and_leaves_the_others():
    edits = Edits(amount=D("10"), stop_loss=D("1950"))
    assert apply_edit(edits, "sl", "RESET") == Edits(amount=D("10"))
    assert apply_edit(edits, "tp", "reset") == edits               # nothing to clear is not an error


# --------------------------------------------------------------------------
# Approve
# --------------------------------------------------------------------------

async def test_approve_places_the_trade_and_reports_every_stage(tmp_path, bitunix):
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

        assert env.phone.buttons() == []
        assert env.phone.lines()[-1] == "✅ <b>Approved</b> at 13:00:12. The order was placed."
        assert env.telegram.alerts[-1] == "Order placed."
        assert env.telegram.last.splitlines() == [
            "✅ <b>Paper trade opened: ETHUSDT LONG 5x</b>",
            "Fill price: 2000",
            "Quantity: 0.012 ETH (24 USDT position, 4.8 USDT margin)",
            "Fee: 0.0144 USDT",
            "TP 2100 and SL 1900 are in place.",
            "Liquidation: about 1604.81",
            "",
            "Timing: posted → detected 0.0 s → card sent 0.0 s → approved 12 s → "
            "order confirmed 0.0 s (total 12 s)",
        ]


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
        assert "• Trading is paused. Send /resume to start again." in env.phone.lines()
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
        assert "⚠️ <b>Needs a second tap on Approve</b>" in env.phone.lines()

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
        assert env.phone.lines()[-1] == "Waiting for your answer until 13:59."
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
        assert "⛔ <b>Cannot be placed</b>" in env.phone.lines()


async def test_a_take_profit_reached_since_the_post_needs_a_second_tap(tmp_path, bitunix):
    async with chat(tmp_path, bitunix, SLIPPAGE_LIMIT_PCT="10") as env:
        await env.phone.send(ETH)
        move(env, 2110)                           # past the signal's take profit of 2100
        await env.phone.tap("Approve")
        assert await env.broker.positions() == []
        assert "has already reached the signal's take profit (2100)" in env.telegram.alerts[-1]
        assert "TP: 2278.8 (default)\n    was 2100: the price has already reached it" in env.phone.text()
        await env.phone.tap("Approve anyway")
        [trade] = await env.broker.positions()
        assert trade.take_profit == D("2278.8")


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
        await env.phone.send(ETH)
        await env.phone.tap("Approve")
        await env.phone.send(ETH)                 # a second card for the same pair
        assert "• There is already a position or an order on ETHUSDT." in env.phone.lines()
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
            assert "⌛ <b>Expired</b>" in env.phone.lines(stale)[-1]
            assert env.phone.buttons() == ALL_BUTTONS
            assert env.telegram.last.splitlines() == [
                "<b>Kestrel started in PAPER mode.</b>",
                "Open positions and orders: 0. Cards waiting: 1.",
                "Anything you sent while it was off was not acted on.",
                "Trading is paused. Send /resume to allow executions.",
            ]
        finally:
            await env.control.stop()


# --------------------------------------------------------------------------
# Reports after the order
# --------------------------------------------------------------------------

async def test_a_closed_position_is_reported_with_its_result(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Approve")
        move(env, 2100, hours=3)
        await env.broker.check()
        assert env.telegram.last.splitlines() == [
            "🟢 <b>Paper trade closed at the take profit: ETHUSDT LONG 5x</b>",
            "Entry 2000 → exit 2100",
            "Result: +1.17 USDT after fees (24.38% of the 4.8 USDT margin)",
            "Fees: 0.0295 USDT",
            "Held for 3 h",
        ]


async def test_a_loss_is_reported_as_a_loss(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Approve")
        move(env, 1890, minutes=1)
        await env.broker.check()
        assert env.telegram.last.splitlines()[:3] == [
            "🔴 <b>Paper trade closed at the stop loss: ETHUSDT LONG 5x</b>",
            "Entry 2000 → exit 1900",
            "Result: -1.23 USDT after fees (-25.58% of the 4.8 USDT margin)",
        ]


async def test_a_limit_order_is_reported_when_placed_when_filled_and_when_cancelled(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Entry")
        await env.phone.send("1970")
        await env.phone.tap("Approve")
        assert env.telegram.last.splitlines() == [
            "🕓 <b>Paper limit order placed: ETHUSDT LONG 5x</b>",
            "Limit price: 1970",
            "Quantity: 0.012 ETH",
            "It fills when the price reaches 1970. If it has not filled by 13:30, it is cancelled.",
            "TP 2100 and SL 1900 start when it fills.",
            "",
            "Timing: posted → detected 0.0 s → card sent 0.0 s → approved 0.0 s → "
            "order confirmed 0.0 s (total 0.0 s)",
        ]
        move(env, 1970)
        await env.broker.check()
        assert env.telegram.last.splitlines()[:2] == [
            "✅ <b>Paper limit order filled: ETHUSDT LONG 5x</b>", "Fill price: 1970"]
        assert "Timing:" not in env.telegram.last       # the stage times belong to the placing, not the fill

        await env.phone.send("/close eth")
        await env.phone.send(ETH)
        await env.phone.tap("Entry")
        await env.phone.send("1960.5")
        await env.phone.tap("Approve")
        move(env, 1980, minutes=31)                     # LIMIT_TTL_MIN passes and the price never came
        await env.broker.check()
        assert env.telegram.last == ("⚪ <b>Paper limit order cancelled: ETHUSDT LONG 5x</b>\n"
                                     "The price did not reach 1960.5 within LIMIT_TTL_MIN. Nothing was traded.")


async def test_a_waiting_limit_order_can_be_cancelled_with_close(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Entry")
        await env.phone.send("1970")
        await env.phone.tap("Approve")
        move(env, 1990, minutes=2)
        await env.phone.send("/close ETH")
        assert env.telegram.last == ("⚪ <b>Paper limit order cancelled: ETHUSDT LONG 5x</b>\n"
                                     "You cancelled it before it filled. Nothing was traded.")
        assert await env.broker.positions() == []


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
# Commands
# --------------------------------------------------------------------------

async def test_close_ends_a_position_at_the_market_price(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/close")
        assert env.telegram.last.startswith("Say which pair, for example <code>/close AKE</code>.")
        await env.phone.send("/close eth")
        assert env.telegram.last == "There is no position or order on ETHUSDT."

        await env.phone.send(ETH)
        await env.phone.tap("Approve")
        await env.phone.send("/pause")                  # the kill switch stops new trades, never a close
        move(env, 2010, minutes=5)
        before = env.telegram.count(SendMessage)
        await env.phone.send("/close ETH/USDT")
        assert env.telegram.count(SendMessage) == before + 1       # one report, not two
        assert env.telegram.last.splitlines()[0] == (
            "🟢 <b>Paper trade closed by you, at the market price: ETHUSDT LONG 5x</b>")
        assert await env.broker.positions() == []


async def test_status(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Approve")
        await env.phone.send("/trade BTC long tp 70000 sl 67000")
        await env.phone.send("/status")
        assert env.telegram.last.splitlines() == [
            "<b>Mode: PAPER</b> (no real orders)",
            "Trading: on",
            "Auto mode: off",
            "Channel: not watched (the listener is off)",
            "Open positions and orders: 1 of 3 (ETHUSDT)",
            "Cards waiting: 1",
            "Free balance: 95.19 USDT",
            "Result today: 0 USDT",
        ]
        move(env, 1900)
        await env.broker.check()
        await env.phone.send("/pause")
        await env.phone.send("/status")
        lines = env.telegram.last.splitlines()
        assert lines[1] == "Trading: <b>PAUSED</b>. Nothing executes until /resume."
        assert lines[4] == "Open positions and orders: 0 of 3"
        assert lines[-2:] == ["Free balance: 98.77 USDT", "Result today: -1.23 USDT"]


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
        assert "Amount: 12.5 USDT (default)" in env.phone.lines()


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
        await env.phone.send("/status")
        assert "Auto mode: on, window 00:00 to 07:00 (Africa/Lagos), outside it now." in env.telegram.last
        await env.phone.send("/auto off")
        assert env.store.settings["AUTO_ENABLED"] is False
        assert env.telegram.last == "Auto mode is switched off. Every card waits for Approve."


async def test_positions_lists_open_trades_and_waiting_orders(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/positions")
        assert env.telegram.last == "No open positions and no waiting orders."

        await env.phone.send(ETH)
        await env.phone.tap("Approve")
        await env.phone.send("/trade BTC long entry 68000 tp 70000 sl 67000 lev 5")
        await env.phone.tap("Approve")
        move(env, 2040, minutes=90)
        await env.phone.send("/positions")
        assert env.telegram.last.split("\n\n") == [
            "<b>ETHUSDT LONG 5x</b> (paper) · open for 1 h 30 min\n"
            "Entry 2000 · now 2040\n"
            "TP 2100 · SL 1900\n"
            "Result so far: +0.47 USDT (before the exit fee)",
            "<b>BTCUSDT LONG 5x</b> (paper) · limit order waiting\n"
            "Limit 68000 · now 68286\n"
            "Cancelled at 13:30 if not filled",
        ]


async def test_stats_show_both_books_and_lead_with_the_number_of_closed_trades(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Approve")
        move(env, 2100)
        await env.broker.check()
        await env.phone.send("/stats")
        assert env.telegram.last.splitlines() == [
            "<b>Statistics (PAPER)</b>",
            "Signals: 0 from the channel, 1 manual",
            "",
            "<b>Your trades: 1 closed trade</b>",
            "1 won, 0 lost (win rate 100%)",
            "Average win: +1.17 USDT",
            "Average loss: none yet",
            "Total: +1.17 USDT after fees",
            "Expectancy: +1.17 USDT per trade",
            "Ended: 1 TP",
            "",
            "<b>Baseline (every channel signal, default settings): 0 closed trades</b>",
            "",
            "Fewer than 30 closed trades is a small sample. These numbers say little yet.",
        ]


async def test_export_sends_the_signals_and_the_trades_as_two_files(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        await env.phone.tap("Approve")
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


async def test_live_mode_cannot_be_switched_on_yet(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/live confirm")
        assert env.telegram.last.startswith("Live trading is not built yet.")
        assert env.store.settings["MODE"] == "paper" and env.broker.mode == "paper"
        await env.phone.send("/paper")
        assert env.telegram.last == "Paper mode is on. No real orders are placed."
        assert env.store.settings["MODE"] == "paper"


async def test_start_lists_the_commands_and_other_text_gets_a_hint(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send("/start")
        assert env.telegram.last.startswith("<b>Kestrel is running in PAPER mode.</b> No real orders are placed.")
        for name, _ in MENU:
            assert name == "cancel" or name == "start" or f"/{name}" in env.telegram.last, name
        await env.phone.send("/dance")
        assert env.telegram.last == "I do not know that command. Send /start for the list."
        await env.phone.send("ETH long tp 2100")       # a trade without /trade is not acted on
        assert "To make a trade card, send /trade" in env.telegram.last
        assert await env.store.count_signals() == 0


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
        assert "&lt;b&gt;ETH&lt;/b&gt; long &amp; strong" in env.phone.lines()   # quoted, not read as HTML
        assert "<b>ETHUSDT LONG</b>" in env.phone.lines()
        await env.phone.send("/set <KEY> 1")
        assert env.telegram.last == "There is no setting called &lt;KEY&gt;. /settings lists them."
        await env.phone.send("/set TIMEZONE <Mars>")
        assert env.telegram.last == "Not changed: TIMEZONE must be a timezone name such as Africa/Lagos."
        await env.phone.send("/close <&>")
        assert env.telegram.last.startswith("Say which pair")


@pytest.mark.parametrize("text", [
    "a < b", "fish & chips", "<b>never closed", "<i><b>crossed</i></b>", "<div>not a Telegram tag</div>",
])
def test_the_fake_telegram_refuses_what_the_real_one_would(text):
    check_telegram_html("<b>fine</b> 1 &lt; 2 &amp; <code>/set</code>\n<blockquote>a\nb</blockquote>")
    with pytest.raises(AssertionError):
        check_telegram_html(text)


async def test_a_tap_that_names_no_real_button_changes_nothing(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        card = env.phone.card
        before = len(env.telegram.sent), env.telegram.count(EditMessageText)
        await env.phone.tap_data("edit:1:nonsense", card)      # a field that does not exist
        await env.phone.tap_data("approve:999", card)          # a card that does not exist
        await env.phone.tap_data("launch", card)               # not a button at all
        assert env.telegram.alerts[-2:] == ["This card is closed."] * 2
        assert (len(env.telegram.sent), env.telegram.count(EditMessageText)) == before
        assert (await env.store.get_card(1)).status is CardStatus.WAITING
        assert await env.store.all_trades() == []


async def test_a_card_whose_message_was_deleted_can_still_be_closed(tmp_path, bitunix):
    async with chat(tmp_path, bitunix) as env:
        await env.phone.send(ETH)
        gone = TelegramBadRequest(method=EditMessageText(text="x"), message="Bad Request: message to edit not found")
        env.telegram.failures = [gone]                         # Telegram refuses the redraw
        await env.phone.tap("Reject")
        assert (await env.store.get_card(1)).status is CardStatus.REJECTED   # the database is right all the same
        assert env.telegram.alerts[-1] == "Rejected."
