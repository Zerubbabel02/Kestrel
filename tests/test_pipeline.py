"""Pipeline tests: what happens to each channel post.

The control bot runs against FakeTelegram and Bitunix is FakeBitunix, as in
test_bot.py; `chat` and `Phone` come from there. The listener is left out:
posts are handed to the pipeline directly, the way the listener hands them
over. FakeChannel plays the channel for catching up.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal as D

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage

from kestrel import pipeline as pipeline_module
from kestrel.cards import money, share, so_far
from kestrel.ledger import Ledger
from kestrel.models import BASELINE_OPENED, Book, CardStatus, TradeStatus
from kestrel.pipeline import (
    FAILED,
    IGNORED,
    NO_LONGER_A_SIGNAL,
    REFRESHED,
    SEEN,
    SIGNAL,
    TOO_LATE,
    UNCHANGED,
    UNSEEN,
    UPDATE,
    Pipeline,
    Post,
)

from conftest import SAMPLES
from test_bot import START, chat, move

CHANNEL_ID = -1001234567890
ETH_POST = "Eth/usdt\nLong position\nEntry cmp\nTp 2100\nSl 1900\nLeverage 5x"
LINK = '<a href="https://t.me/c/1234567890/{}">WILSON SPACE</a>'   # a private channel's post


def real(name: str) -> str:
    return (SAMPLES / "real" / name).read_text(encoding="utf-8")


def post(text, message_id=1, *, posted_at=START, edited_at=None) -> Post:
    return Post(CHANNEL_ID, message_id, posted_at, text, edited_at)


class FakeChannel:
    """The channel's history, for catching up."""

    def __init__(self) -> None:
        self.posts: dict[int, Post] = {}

    def add(self, *posts: Post) -> None:
        for one in posts:
            self.posts[one.message_id] = one

    async def posts_after(self, message_id: int) -> list[Post]:
        return [one for number, one in sorted(self.posts.items()) if number > message_id]

    async def newest_id(self) -> int | None:
        return max(self.posts, default=None)


@asynccontextmanager
async def channel(tmp_path, bitunix, **settings):
    async with chat(tmp_path, bitunix, **settings) as env:
        env.control.channel_name = "WILSON SPACE"
        env.ledger = Ledger(env.store, env.market, env.broker, env.clock)
        env.pipeline = Pipeline(store=env.store, market=env.market, control=env.control,
                                ledger=env.ledger, clock=env.clock)
        env.channel = FakeChannel()
        await env.store.mark_processed(CHANNEL_ID, 0)
        yield env


async def started(env, last_seen=100):
    """The bot has handled posts up to `last_seen` before: from here on, every post is news."""
    await env.store.mark_processed(CHANNEL_ID, last_seen)


async def trades(env, book):
    return [trade for trade in await env.store.all_trades() if trade.book is book]


def messages(env) -> list[str]:
    """Every message the bot sent that is not a card."""
    cards = set(env.phone.cards)
    return [env.telegram.messages[number]["text"] for number in env.telegram.sent if number not in cards]


# --------------------------------------------------------------------------
# A new signal
# --------------------------------------------------------------------------

async def test_a_signal_gets_a_card_a_record_and_a_baseline_trade(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        env.clock.advance(seconds=2)
        assert await env.pipeline.new_post(post(ETH_POST, 101)) == SIGNAL

        lines = env.phone.lines()
        assert lines[:2] == ["🟢 <b>ETH/USDT · LONG · 5x</b>",
                             f"<code>PAPER</code> · from {LINK.format(101)} · 13:00"]
        assert env.phone.buttons()[-1] == ["✅ Approve", "❌ Reject"]
        record = await env.store.get_signal(1)
        assert (record.source, record.channel_id, record.message_id) == ("channel", CHANNEL_ID, 101)
        assert (record.posted_at, record.detected_at, record.is_late) == (START, START + timedelta(seconds=2), False)
        assert (record.post_price, record.baseline) == (D("2000"), BASELINE_OPENED)
        assert (await env.store.get_card(1)).reference == D("2000")

        [baseline] = await trades(env, Book.BASELINE)
        assert (baseline.fill_price, baseline.opened_at, baseline.signal_id) == (D("2000"), START, record.id)
        assert await trades(env, Book.OWNER) == []                 # nothing of the owner's without Approve
        assert await env.store.last_message_id(CHANNEL_ID) == 101


async def test_the_pair_comes_from_the_signal_not_from_an_earlier_line(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(real("signal_ake.txt"), 101))
        assert env.phone.lines()[0].startswith("🟢 <b>AKE/USDT · LONG")   # not HOME ("still holding home/usdt")


async def test_a_post_found_more_than_a_minute_late_is_marked_late(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        posted = START - timedelta(minutes=5)
        bitunix.add_candle("ETHUSDT", posted, low=1979, high=1990, open=1980, close=1985)
        await env.pipeline.new_post(post(ETH_POST, 101, posted_at=posted))

        lines = env.phone.lines()
        assert lines[1] == (f"<code>PAPER</code> <code>LATE</code> · from {LINK.format(101)} · 12:55 · "
                            "5 min old when found")
        assert "<i>now 2000, up 1.01% since the post</i>" in lines
        record = await env.store.get_signal(1)
        assert record.is_late and record.post_price == D("1980")
        [baseline] = await trades(env, Book.BASELINE)
        assert (baseline.fill_price, baseline.opened_at) == (D("1980"), posted)   # as of the post


async def test_an_inferred_signal_says_so_on_its_card(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(real("signal_eth_30x_pair_in_sentence.txt"), 101))
        assert env.phone.lines()[1].startswith("<code>PAPER</code> <code>PAIR INFERRED</code> · ")
        assert "ℹ️ <b>Pair inferred</b>: it is the only pair the post names." in env.phone.lines()
        assert (await env.store.get_signal(1)).signal.is_inferred


COIN_NAME_POST = "Morning food again\nAin is showing a powerful demand\nTp 0.5\nSl 0.083\nLeverage 7x"


async def test_a_post_with_only_a_coin_name_gets_a_card_with_both_parts_inferred(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        assert await env.pipeline.new_post(post(COIN_NAME_POST, 101)) == SIGNAL
        lines = env.phone.lines()
        assert lines[0] == "🟢 <b>AIN/USDT · LONG · 5x</b>"   # 7x, cut to MAX_LEVERAGE
        assert lines[1].startswith("<code>PAPER</code> <code>DIRECTION INFERRED</code> <code>PAIR INFERRED</code> · ")
        assert "ℹ️ <b>Pair inferred</b>: a line of the post starts with the coin name AIN." in lines
        assert (await env.store.get_signal(1)).signal.is_inferred


async def test_a_coin_name_post_that_repeats_an_open_trade_is_an_update_not_a_card(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(real("signal_ain_no_direction.txt"), 101))   # TP 0.5, SL 0.083
        assert await env.pipeline.new_post(post("Ain 🔥🔥🔥\nTp 0.5\nSl 0.08300", 102)) == UPDATE
        assert "• AINUSDT LONG (baseline book): it names AIN" in env.telegram.last.splitlines()
        assert await env.store.count_signals() == 1 and len(env.phone.cards) == 1
        # New levels for the same coin are a new call.
        assert await env.pipeline.new_post(post("Ain again\nTp 0.6\nSl 0.09", 103)) == SIGNAL


async def test_a_pair_bitunix_does_not_list_still_gets_a_card(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post("Nope/usdt\nLong\nTp 2\nSl 1", 101))
        assert env.phone.buttons() == [["❌ Reject"]]
        assert (await env.store.get_signal(1)).baseline == "skipped: NOPEUSDT is not listed on Bitunix"


async def test_a_card_that_cannot_be_sent_still_leaves_the_signal_and_the_baseline_trade(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        down = TelegramNetworkError(method=SendMessage(chat_id=1, text="x"), message="down")
        env.telegram.failures = [down, down]   # the picture, and then the same card as plain text
        assert await env.pipeline.new_post(post(ETH_POST, 101)) == SIGNAL
        assert (await env.store.get_signal(1)).baseline == BASELINE_OPENED
        assert "card_not_sent" in [event["kind"] for event in await env.store.recent_events(10)]
        assert env.phone.cards == []                                 # the owner really saw nothing


# --------------------------------------------------------------------------
# Each post once, in order
# --------------------------------------------------------------------------

async def test_a_post_is_handled_only_once(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        assert await env.pipeline.new_post(post(ETH_POST, 101)) == SIGNAL
        assert await env.pipeline.new_post(post(ETH_POST, 101)) == SEEN
        assert await env.pipeline.new_post(post(ETH_POST, 99)) == SEEN      # older than the last one handled
        assert len(env.phone.cards) == 1 and await env.store.count_signals() == 1
        assert len(await trades(env, Book.BASELINE)) == 1


async def test_the_first_run_starts_from_the_newest_post_and_leaves_the_history_alone(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        env.channel.add(post(ETH_POST, 7, posted_at=START - timedelta(days=3)), post("Hello", 8))
        assert await env.pipeline.catch_up(env.channel, CHANNEL_ID) == []
        assert await env.store.last_message_id(CHANNEL_ID) == 8
        assert env.telegram.calls == []


async def test_posts_missed_while_the_bot_was_off_are_caught_up_in_order(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env, last_seen=10)
        two_hours_ago = START - timedelta(hours=2)
        env.channel.add(
            post(ETH_POST, 9, posted_at=two_hours_ago),                                  # handled before
            post(real("promo_whales.txt"), 12, posted_at=two_hours_ago),
            post(real("signal_home.txt"), 11, posted_at=two_hours_ago),
            post("", 13, posted_at=two_hours_ago),                                       # a picture
        )
        assert await env.pipeline.catch_up(env.channel, CHANNEL_ID) == [SIGNAL, IGNORED, IGNORED]
        assert env.phone.lines()[1].startswith("<code>PAPER</code> <code>LATE</code> · ")
        assert env.phone.lines()[0].startswith("🟢 <b>HOME/USDT · LONG")
        assert await env.store.last_message_id(CHANNEL_ID) == 13
        assert await env.pipeline.catch_up(env.channel, CHANNEL_ID) == []               # nothing new


async def test_a_post_that_arrives_while_catching_up_is_not_handled_twice(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        fresh = post(ETH_POST, 101)
        env.channel.add(fresh)
        await asyncio.gather(env.pipeline.catch_up(env.channel, CHANNEL_ID), env.pipeline.new_post(fresh))
        assert len(env.phone.cards) == 1 and await env.store.count_signals() == 1


async def test_a_post_that_breaks_the_pipeline_is_reported_and_the_next_one_still_works(
        tmp_path, bitunix, monkeypatch):
    async with channel(tmp_path, bitunix) as env:
        await started(env)

        def broken(*args, **kwargs):
            raise RuntimeError("a bug")

        monkeypatch.setattr(pipeline_module, "parse_post", broken)
        assert await env.pipeline.new_post(post(ETH_POST, 101)) == FAILED
        assert "could not be handled" in env.telegram.last
        assert await env.store.last_message_id(CHANNEL_ID) == 101   # not tried again and again

        monkeypatch.undo()
        assert await env.pipeline.new_post(post(ETH_POST, 102)) == SIGNAL


# --------------------------------------------------------------------------
# Posts that are not signals
# --------------------------------------------------------------------------

async def test_adverts_and_pictures_are_ignored(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        for number, name in enumerate(["promo_singapore.txt", "promo_smartx.txt", "promo_whales.txt"], 101):
            assert await env.pipeline.new_post(post(real(name), number)) == IGNORED
        assert await env.pipeline.new_post(post("", 104)) == IGNORED
        assert env.telegram.calls == []
        assert await env.store.last_message_id(CHANNEL_ID) == 104


async def test_an_update_naming_the_pair_of_an_open_trade_is_passed_on(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(real("signal_ake.txt"), 101))
        update = (SAMPLES / "update_ake.txt").read_text(encoding="utf-8")
        assert await env.pipeline.new_post(post(update, 102, posted_at=START + timedelta(hours=1))) == UPDATE
        assert env.telegram.last.splitlines() == [
            "ℹ️ <b>Update from WILSON SPACE</b> · posted 14 Nov 14:00",
            "<blockquote expandable>9000% 🔥🔥🔥",
            "Tp 0.6",
            "Ake 🔥🥷🔥</blockquote>",
            "It looks like it is about:",
            "• AKEUSDT LONG (baseline book): it names AKE",
            "<i>Information only. Nothing was changed.</i>",
        ]
        assert await env.store.count_signals() == 1 and len(env.phone.cards) == 1


async def test_an_update_about_my_own_trade_shows_its_result_with_refresh_and_close_now(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        bitunix.prices["AKEUSDT"] = "0.00263"
        await env.pipeline.new_post(post(real("signal_ake.txt"), 101))
        await env.phone.tap("Approve")                     # my own trade, beside the baseline book's
        [mine] = await env.store.active_trades(book=Book.OWNER)

        def result_line(price: str) -> str:
            result = so_far(mine, D(price), D("0.0006"))
            return f"📈 <b>Your AKE trade</b>: now {share(result / mine.margin * 100)} · {money(result)}"

        bitunix.prices["AKEUSDT"] = "0.00273"
        update = (SAMPLES / "update_ake.txt").read_text(encoding="utf-8")
        assert await env.pipeline.new_post(post(update, 102, posted_at=START + timedelta(hours=1))) == UPDATE
        message = env.telegram.sent[-1]
        lines = env.telegram.last.splitlines()
        assert "• AKEUSDT LONG (your trade, baseline book): it names AKE" in lines
        assert lines[-2:] == [result_line("0.00273"), "<i>Information only. Nothing was changed.</i>"]
        assert lines[-2].startswith("📈 <b>Your AKE trade</b>: now +")
        assert env.telegram.labels(message) == [["🔄 Refresh", "✋ Close now"]]

        bitunix.prices["AKEUSDT"] = "0.00253"
        await env.phone.tap("Refresh", message)            # the same message, at the price now
        assert env.telegram.messages[message]["text"].splitlines()[-2] == result_line("0.00253")
        assert env.telegram.alerts[-1] == "Updated."

        await env.phone.tap("Close now", message)          # it asks first, as on the card
        assert env.telegram.last.startswith("✋ <b>Close AKE/USDT LONG now?</b>")
        await env.phone.tap("Yes, close it", env.telegram.sent[-1])
        assert await env.store.active_trades(book=Book.OWNER) == []
        await env.phone.tap("Refresh", message)
        assert env.telegram.messages[message]["text"].splitlines()[-2].startswith(
            "🏁 <b>Your AKE trade</b> has ended: −")
        assert env.telegram.labels(message) == []          # nothing left to close


async def test_an_update_about_a_pair_with_nothing_open_is_ignored(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        update = (SAMPLES / "update_ake.txt").read_text(encoding="utf-8")
        assert await env.pipeline.new_post(post(update, 101)) == IGNORED
        assert env.telegram.calls == []


async def test_an_update_with_no_pair_is_matched_by_the_tp_and_sl_it_repeats(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(real("signal_ta.txt"), 101))          # TP 0.5, SL 0.092
        await env.pipeline.new_post(post(real("signal_ain_no_direction.txt"), 102))   # TP 0.5, SL 0.083
        # Both trades run on the default TP and SL: the signals' own levels did not fit.
        [ta, ain] = await trades(env, Book.BASELINE)
        assert ta.take_profit != D("0.5") and ta.stop_loss != D("0.092")

        assert await env.pipeline.new_post(post(real("update_check_profit.txt"), 103)) == UPDATE
        lines = env.telegram.last.splitlines()
        assert "It looks like it is about:" in lines
        assert "• TAUSDT LONG (baseline book): it repeats the TP 0.5 and the SL 0.092" in lines   # 2 levels beat 1


async def test_an_update_that_matches_several_trades_equally_lists_them_all(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(real("signal_home.txt"), 101))   # TP 0.5000
        await env.pipeline.new_post(post(real("signal_ta.txt"), 102))     # TP 0.5
        assert await env.pipeline.new_post(post("Smashed 🔥\nTp 0.5", 103)) == UPDATE
        lines = env.telegram.last.splitlines()
        assert "It could be about any of these:" in lines
        assert "• HOMEUSDT LONG (baseline book): it repeats the TP 0.5" in lines
        assert "• TAUSDT LONG (baseline book): it repeats the TP 0.5" in lines


async def test_an_update_with_only_a_tp_is_matched_to_the_trade_with_that_tp(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(real("signal_ake.txt"), 101))                  # TP 0.4
        assert await env.pipeline.new_post(post(real("update_20000_hit.txt"), 102)) == IGNORED

        await env.pipeline.new_post(post("Home/usdt\nLong\nTp 0.6\nSl 0.0047\nLeverage 5x", 103))
        assert await env.pipeline.new_post(post(real("update_20000_hit.txt"), 104)) == UPDATE
        assert "• HOMEUSDT LONG (baseline book): it repeats the TP 0.6" in env.telegram.last.splitlines()


async def test_an_update_that_names_another_pair_is_not_matched_by_its_levels(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(real("signal_ta.txt"), 101))
        assert await env.pipeline.new_post(post("Btc/usdt hit 🔥\nTp 0.5\nSl 0.092", 102)) == IGNORED


async def test_the_owners_trade_and_the_baseline_trade_of_one_signal_are_one_line(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(ETH_POST, 101))
        await env.phone.tap("Approve")
        assert await env.pipeline.new_post(post("Eth 🔥🔥", 102)) == UPDATE
        assert "• ETHUSDT LONG (your trade, baseline book): it names ETH" in env.telegram.last.splitlines()


async def test_an_update_matches_the_tp_the_trade_really_has(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.phone.send("/trade ETH long tp 2100 sl 1900")                    # a manual trade
        await env.phone.tap("Approve")
        assert await env.pipeline.new_post(post("Profit!\nTp 2100", 101)) == UPDATE
        assert "• ETHUSDT LONG (your trade): it repeats the TP 2100" in env.telegram.last.splitlines()


# --------------------------------------------------------------------------
# Edited posts
# --------------------------------------------------------------------------

async def test_an_edit_redraws_the_waiting_card_and_keeps_the_owners_edits(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(ETH_POST, 101))
        card = env.phone.card
        await env.phone.tap("Amount")
        await env.phone.send("10")

        edited = ETH_POST.replace("Tp 2100", "Tp 2150")
        assert await env.pipeline.edited_post(post(edited, 101, edited_at=START + timedelta(minutes=1))) == REFRESHED
        assert env.phone.card == card                                    # the same card, redrawn in place
        assert env.phone.row("TP", card) == "2150"
        assert env.phone.row("Size", card).startswith("<b>10 USDT</b> <i>(yours)</i> ✎")
        assert "Tp 2150" in env.phone.text(card)
        assert env.telegram.last == "The channel edited this post. The card above now shows the new values."
        assert env.telegram.messages[env.telegram.sent[-1]]["reply_to"] == card
        assert (await env.store.get_signal(1)).signal.take_profits == (D("2150"),)


async def test_an_edit_that_changes_the_pair_takes_the_new_pairs_price(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(real("signal_ta.txt"), 101))
        await env.pipeline.edited_post(post(real("signal_ta.txt").replace("TA/Usdt", "Ain/usdt"), 101))
        assert env.phone.lines()[0].startswith("🟢 <b>AIN/USDT · LONG")
        assert env.pictures[-1].picture.pair == "AIN/USDT"           # the picture is drawn again for the new pair
        assert (await env.store.get_signal(1)).post_price == D("0.11244")
        assert (await env.store.get_card(1)).reference == D("0.11244")


async def test_an_edit_that_leaves_the_text_alone_changes_nothing(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(ETH_POST, 101))
        sent = len(env.telegram.calls)
        assert await env.pipeline.edited_post(post(ETH_POST, 101)) == UNCHANGED
        assert len(env.telegram.calls) == sent


async def test_an_edit_after_the_trade_was_placed_changes_nothing_but_is_told(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(ETH_POST, 101))
        await env.phone.tap("Approve")
        assert await env.pipeline.edited_post(post(ETH_POST.replace("Sl 1900", "Sl 1950"), 101)) == TOO_LATE
        assert env.telegram.last.startswith("✏️ The channel edited the post behind your ETHUSDT LONG trade")
        [trade] = await trades(env, Book.OWNER)
        assert trade.stop_loss == D("1900")
        assert (await env.store.get_signal(1)).signal.stop_loss == D("1900")   # the record keeps what was traded


async def test_an_edit_after_the_card_was_rejected_is_left_alone(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(ETH_POST, 101))
        await env.phone.tap("Reject")
        sent = len(env.telegram.sent)
        assert await env.pipeline.edited_post(post(ETH_POST.replace("Tp 2100", "Tp 2200"), 101)) == TOO_LATE
        assert len(env.telegram.sent) == sent


async def test_an_edit_after_the_card_ran_out_of_time_is_left_alone(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(ETH_POST, 101))
        env.clock.advance(minutes=31)                     # past CARD_TTL_MIN; the sweep has not run yet
        assert await env.pipeline.edited_post(post(ETH_POST.replace("Tp 2100", "Tp 2200"), 101)) == TOO_LATE
        assert (await env.store.get_signal(1)).signal.take_profits == (D("2100"),)


async def test_an_edit_that_leaves_no_signal_is_told_under_the_card(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(ETH_POST, 101))
        card = env.phone.card
        assert await env.pipeline.edited_post(post("Deleted, sorry", 101)) == NO_LONGER_A_SIGNAL
        assert env.telegram.last.startswith("✏️ The channel edited this post, and it no longer reads as a signal")
        assert env.telegram.messages[env.telegram.sent[-1]]["reply_to"] == card
        assert (await env.store.get_card(1)).status is CardStatus.WAITING


async def test_a_post_that_becomes_a_signal_through_an_edit_gets_a_card(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post("Eth/usdt coming soon 👀", 101, posted_at=START - timedelta(minutes=10)))
        assert env.telegram.calls == []
        outcome = await env.pipeline.edited_post(
            post(ETH_POST, 101, posted_at=START - timedelta(minutes=10), edited_at=START))
        assert outcome == SIGNAL
        assert env.phone.lines()[1].startswith("<code>PAPER</code> · from ")   # readable since the edit: not late
        assert (await env.store.get_signal(1)).posted_at == START


async def test_an_edit_of_a_post_not_handled_yet_waits_for_its_turn(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        assert await env.pipeline.edited_post(post(ETH_POST, 150)) == UNSEEN
        assert env.telegram.calls == []


# --------------------------------------------------------------------------
# The whole way: a post, a card, Approve, a paper result, /stats
# --------------------------------------------------------------------------

async def test_from_a_channel_post_to_the_statistics(tmp_path, bitunix):
    async with channel(tmp_path, bitunix) as env:
        await started(env)
        await env.pipeline.new_post(post(ETH_POST, 101))
        await env.phone.tap("Approve")
        assert env.phone.lines()[2].startswith("📈 <b>Open</b> since 13:00")
        [owner] = await trades(env, Book.OWNER)
        assert owner.status is TradeStatus.OPEN and owner.signal_id == 1

        move(env, 2100, hours=2)
        await env.broker.check()                                     # both books reach the TP
        assert env.phone.lines()[2] == "✅ <b>Closed at take profit</b>"
        assert env.telegram.last == "🟢 ETH/USDT LONG closed at take profit · <b>+1.17 USDT</b>"
        await env.phone.send("/stats")
        stats = env.telegram.last.splitlines()
        assert "Signals: 1 from the channel, 0 manual" in stats
        assert "<b>Your trades: 1 closed trade</b>" in stats
        assert "<b>Baseline: 1 closed trade</b>" in stats
        assert stats.count("<code>├ Total       </code>+1.17 USDT after fees") == 2
