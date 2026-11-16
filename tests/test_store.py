"""Store tests. Each test gets its own throwaway database file."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from kestrel.models import (
    Book,
    Card,
    CardStatus,
    Direction,
    Edits,
    EntryKind,
    ExitReason,
    PriceRange,
    Signal,
    Trade,
    TradeStatus,
)
from kestrel.parser import parse_post
from kestrel.store import MIGRATIONS, Store

POSTED = datetime(2026, 11, 14, 9, 30, 0, 250000, tzinfo=timezone.utc)

FULL_SIGNAL = Signal(
    pair="AKEUSDT",
    direction=Direction.LONG,
    entry_kind=EntryKind.RANGE,
    entry_price=D("0.00265"),
    entry_low=D("0.0026"),
    entry_high=D("0.0027"),
    take_profits=(D("0.4"), D("0.5")),
    stop_loss=D("0.00200"),
    leverage=5,
    amount=D("10"),
)


async def test_new_database_is_created_and_reopens(tmp_path):
    path = tmp_path / "kestrel.db"
    async with await Store.open(path) as store:
        assert await store.schema_version() == len(MIGRATIONS)
        assert await store.count_signals() == 0
    async with await Store.open(path) as store:   # opening again must not re-run migrations
        assert await store.schema_version() == len(MIGRATIONS)


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

async def test_settings_start_at_their_defaults(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        assert store.settings["MODE"] == "paper"
        assert store.settings["MAX_LEVERAGE"] == 5
        assert store.changed_settings() == set()


async def test_setting_is_saved_and_survives_a_restart(tmp_path):
    path = tmp_path / "t.db"
    async with await Store.open(path) as store:
        assert await store.set_setting("max_leverage", "10") == 10
        assert await store.set_setting("AUTO_ENABLED", "on") is True
        await store.set_setting("MAX_LEVERAGE", "8")   # changing it again overwrites
        assert store.settings["MAX_LEVERAGE"] == 8
    async with await Store.open(path) as store:
        assert store.settings["MAX_LEVERAGE"] == 8
        assert store.settings["AUTO_ENABLED"] is True
        assert store.settings["DEFAULT_AMOUNT_USDT"] == D("5")
        assert store.changed_settings() == {"MAX_LEVERAGE", "AUTO_ENABLED"}


async def test_invalid_setting_is_refused_and_nothing_changes(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        with pytest.raises(ValueError, match="MAX_LEVERAGE"):
            await store.set_setting("MAX_LEVERAGE", "-1")
        with pytest.raises(ValueError, match="Unknown setting"):
            await store.set_setting("NOPE", "1")
        assert store.settings["MAX_LEVERAGE"] == 5


async def test_a_bad_stored_value_falls_back_to_the_default(tmp_path):
    path = tmp_path / "t.db"
    async with await Store.open(path):
        pass
    with closing(sqlite3.connect(path)) as db:   # simulate a value that is no longer valid
        db.execute("INSERT INTO settings VALUES ('MAX_LEVERAGE', 'banana', '2026-01-01')")
        db.commit()
    async with await Store.open(path) as store:
        assert store.settings["MAX_LEVERAGE"] == 5


async def test_settings_is_a_copy(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        store.settings["MAX_LEVERAGE"] = 100   # changing the copy must not change the store
        assert store.settings["MAX_LEVERAGE"] == 5


# --------------------------------------------------------------------------
# Signals
# --------------------------------------------------------------------------

async def test_signal_round_trip_keeps_every_value(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        detected = POSTED + timedelta(seconds=2)
        signal_id = await store.add_signal(
            FULL_SIGNAL, source="channel", raw_text="Ake/usdt 🔥\nLong position",
            posted_at=POSTED, detected_at=detected, channel_id=-100123, message_id=42,
        )
        record = await store.get_signal(signal_id)
        assert record.signal == FULL_SIGNAL
        assert record.id == signal_id
        assert record.source == "channel"
        assert (record.channel_id, record.message_id) == (-100123, 42)
        assert record.posted_at == POSTED
        assert record.detected_at == detected
        assert record.edited_at is None
        assert record.is_late is False
        assert record.raw_text == "Ake/usdt 🔥\nLong position"
        assert await store.find_signal(-100123, 42) == record
        assert await store.get_signal(999) is None
        assert await store.find_signal(-100123, 43) is None


async def test_minimal_signal_round_trip(tmp_path):
    minimal = Signal(pair="BTCUSDT", direction=Direction.SHORT)
    async with await Store.open(tmp_path / "t.db") as store:
        signal_id = await store.add_signal(
            minimal, source="channel", raw_text="btc short", posted_at=POSTED,
            channel_id=1, message_id=1, is_late=True,
        )
        record = await store.get_signal(signal_id)
        assert record.signal == minimal
        assert record.is_late is True


async def test_inferred_flags_are_saved(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        details = dict(source="channel", raw_text="x", posted_at=POSTED, channel_id=1)
        plain_id = await store.add_signal(FULL_SIGNAL, message_id=1, **details)
        guessed_direction = Signal("AINUSDT", Direction.LONG, direction_inferred=True)
        guessed_pair = Signal("ETHUSDT", Direction.LONG, pair_inferred=True)
        direction_id = await store.add_signal(guessed_direction, message_id=2, **details)
        pair_id = await store.add_signal(guessed_pair, message_id=3, **details)

        assert (await store.get_signal(plain_id)).signal.is_inferred is False
        assert (await store.get_signal(direction_id)).signal == guessed_direction
        assert (await store.get_signal(pair_id)).signal == guessed_pair

        # An edit that adds the missing word clears the flag.
        await store.update_signal(direction_id, Signal("AINUSDT", Direction.LONG), "Ain/usdt\nLong")
        assert (await store.get_signal(direction_id)).signal.is_inferred is False


async def test_a_version_1_database_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)   # build the database the way Milestone 1 first shipped it
    old.executescript(MIGRATIONS[0] + "PRAGMA user_version = 1;")
    old.execute(
        "INSERT INTO signals (source, posted_at, detected_at, raw_text, pair, direction) "
        "VALUES ('manual', '2026-11-14T09:30:00+00:00', '2026-11-14T09:30:01+00:00', 'x', 'AKEUSDT', 'LONG')"
    )
    old.commit()
    old.close()

    async with await Store.open(path) as store:
        assert await store.schema_version() == len(MIGRATIONS)
        record = await store.get_signal(1)   # the old row is still there, with the new flags off
        assert record.signal == Signal("AKEUSDT", Direction.LONG)
        assert record.signal.is_inferred is False


async def test_the_same_channel_post_is_never_saved_twice(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        details = dict(source="channel", raw_text="x", posted_at=POSTED, channel_id=-100123)
        first = await store.add_signal(FULL_SIGNAL, message_id=42, **details)
        again = await store.add_signal(FULL_SIGNAL, message_id=42, **details)
        other = await store.add_signal(FULL_SIGNAL, message_id=43, **details)
        assert first is not None
        assert again is None
        assert other is not None and other != first
        assert await store.count_signals() == 2


async def test_manual_trades_have_no_message_id_and_never_clash(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        first = await store.add_signal(FULL_SIGNAL, source="manual", raw_text="a", posted_at=POSTED)
        second = await store.add_signal(FULL_SIGNAL, source="manual", raw_text="a", posted_at=POSTED)
        assert first is not None and second is not None and first != second


async def test_edited_post_replaces_the_parsed_values(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        original = "Ake/usdt\nLong position\nTp 0.4"
        signal_id = await store.add_signal(
            parse_post(original).signal, source="channel", raw_text=original,
            posted_at=POSTED, channel_id=1, message_id=7,
        )
        edited = "Ake/usdt\nLong position\nTp 0.5\nSl 0.002"
        await store.update_signal(signal_id, parse_post(edited).signal, edited)

        record = await store.get_signal(signal_id)
        assert record.signal.take_profits == (D("0.5"),)
        assert record.signal.stop_loss == D("0.002")
        assert record.raw_text == edited
        assert record.edited_at is not None
        assert record.posted_at == POSTED   # unchanged
        assert await store.count_signals() == 1


async def test_unknown_source_is_refused(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        with pytest.raises(sqlite3.IntegrityError):
            await store.add_signal(FULL_SIGNAL, source="rumour", raw_text="x", posted_at=POSTED)


async def test_times_must_carry_a_timezone(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        with pytest.raises(ValueError, match="timezone"):
            await store.add_signal(
                FULL_SIGNAL, source="manual", raw_text="x", posted_at=datetime(2026, 11, 14, 9, 30),
            )


# --------------------------------------------------------------------------
# Trades
# --------------------------------------------------------------------------

def a_trade(**changes) -> Trade:
    """An open paper long on ETH, the way the paper broker would save it."""
    values = dict(
        id=0, signal_id=None, book=Book.OWNER, mode="paper", status=TradeStatus.OPEN,
        pair="ETHUSDT", direction=Direction.LONG, leverage=5, quantity=D("0.012"),
        entry_kind=EntryKind.MARKET, limit_price=None,
        take_profit=D("2100"), stop_loss=D("1900"), mmr=D("0.003"), margin=D("4.8"),
        created_at=POSTED, checked_at=POSTED, opened_at=POSTED,
        fill_price=D("2000"), entry_fee=D("0.0144"), liquidation_price=D("1604.8144433299899"),
        plan={"pair": "ETHUSDT", "sources": {"sl": "signal"}},
    )
    values.update(changes)
    return Trade(**values)


def closed(trade: Trade, pnl: str, after: timedelta = timedelta(hours=1)) -> Trade:
    return replace(
        trade, status=TradeStatus.CLOSED, closed_at=trade.opened_at + after,
        exit_price=D("2100"), exit_fee=D("0.01512"), exit_reason=ExitReason.TP, pnl=D(pnl),
    )


async def test_trade_round_trip_keeps_every_value(tmp_path):
    path = tmp_path / "t.db"
    async with await Store.open(path) as store:
        signal_id = await store.add_signal(FULL_SIGNAL, source="manual", raw_text="x", posted_at=POSTED)
        saved = await store.add_trade(a_trade(signal_id=signal_id))
        assert saved.id == 1
        assert await store.get_trade(1) == saved
        assert await store.get_trade(99) is None

        finished = closed(saved, "1.17048")
        await store.save_trade(finished)
    async with await Store.open(path) as store:   # and it is still all there after a restart
        assert await store.get_trade(1) == finished


async def test_a_waiting_limit_order_round_trip(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        waiting = a_trade(
            status=TradeStatus.PENDING, entry_kind=EntryKind.PRICE, limit_price=D("1950"),
            expires_at=POSTED + timedelta(minutes=30),
            opened_at=None, fill_price=None, entry_fee=None, liquidation_price=None,
        )
        saved = await store.add_trade(waiting)
        assert await store.get_trade(saved.id) == saved
        assert saved.is_active


async def test_active_trades_are_the_open_and_the_waiting_ones(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        mine = await store.add_trade(a_trade())
        waiting = await store.add_trade(a_trade(status=TradeStatus.PENDING, pair="AKEUSDT"))
        baseline = await store.add_trade(a_trade(book=Book.BASELINE))
        live = await store.add_trade(a_trade(mode="live", pair="TAUSDT"))
        await store.add_trade(closed(a_trade(), "1"))
        await store.add_trade(a_trade(status=TradeStatus.CANCELLED))

        assert [t.id for t in await store.active_trades()] == [mine.id, waiting.id, baseline.id, live.id]
        assert [t.id for t in await store.active_trades(mode="paper")] == [mine.id, waiting.id, baseline.id]
        assert [t.id for t in await store.active_trades(book=Book.OWNER, mode="paper")] == [mine.id, waiting.id]
        assert [t.id for t in await store.active_trades(book=Book.BASELINE)] == [baseline.id]


async def test_realised_pnl_is_per_book_and_can_start_from_a_moment(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        assert await store.realised_pnl(Book.OWNER) == 0
        await store.add_trade(closed(a_trade(), "1.5", after=timedelta(hours=1)))
        await store.add_trade(closed(a_trade(), "-4", after=timedelta(hours=5)))
        await store.add_trade(closed(a_trade(book=Book.BASELINE), "2"))
        await store.add_trade(closed(a_trade(mode="live"), "100"))
        await store.add_trade(a_trade())   # still open: no result yet

        assert await store.realised_pnl(Book.OWNER, mode="paper") == D("-2.5")
        assert await store.realised_pnl(Book.BASELINE) == D("2")
        assert await store.realised_pnl(Book.OWNER) == D("97.5")   # paper and live together
        # Only what closed three hours after the start, or later.
        assert await store.realised_pnl(Book.OWNER, mode="paper", since=POSTED + timedelta(hours=3)) == D("-4")
        assert [t.pnl for t in await store.closed_trades(Book.OWNER, mode="paper")] == [D("1.5"), D("-4")]


async def test_a_trade_with_an_unknown_mode_is_refused(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        with pytest.raises(sqlite3.IntegrityError):
            await store.add_trade(a_trade(mode="demo"))


async def test_a_version_2_database_gets_the_trades_table(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)   # the database as Milestone 1 left it
    old.executescript(MIGRATIONS[0] + MIGRATIONS[1] + "PRAGMA user_version = 2;")
    old.execute(
        "INSERT INTO signals (source, posted_at, detected_at, raw_text, pair, direction) "
        "VALUES ('manual', '2026-11-14T09:30:00+00:00', '2026-11-14T09:30:01+00:00', 'x', 'AKEUSDT', 'LONG')"
    )
    old.commit()
    old.close()

    async with await Store.open(path) as store:
        assert await store.schema_version() == len(MIGRATIONS)
        assert (await store.get_signal(1)).signal == Signal("AKEUSDT", Direction.LONG)   # nothing lost
        saved = await store.add_trade(a_trade(signal_id=1))
        assert (await store.get_trade(saved.id)).signal_id == 1


async def test_all_trades_and_all_signals_are_listed_for_the_export(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        await store.add_signal(FULL_SIGNAL, source="manual", raw_text="mine", posted_at=POSTED)
        await store.add_signal(FULL_SIGNAL, source="channel", raw_text="theirs", posted_at=POSTED,
                               channel_id=-100123, message_id=7)
        await store.add_trade(closed(a_trade(), "1"))
        await store.add_trade(a_trade(book=Book.BASELINE))
        await store.add_trade(a_trade(status=TradeStatus.CANCELLED))

        assert [record.raw_text for record in await store.all_signals()] == ["mine", "theirs"]
        assert [trade.id for trade in await store.all_trades()] == [1, 2, 3]   # every book, every status
        assert await store.count_signals("channel") == 1
        assert await store.count_signals("manual") == 1
        assert await store.count_signals() == 2


# --------------------------------------------------------------------------
# Cards
# --------------------------------------------------------------------------

async def a_card(store, **changes) -> Card:
    """A waiting card for a new manual signal, saved."""
    signal_id = await store.add_signal(FULL_SIGNAL, source="manual", raw_text="x", posted_at=POSTED)
    values = dict(id=0, signal_id=signal_id, status=CardStatus.WAITING,
                  created_at=POSTED, expires_at=POSTED + timedelta(minutes=30))
    values.update(changes)
    return await store.add_card(Card(**values))


async def test_card_round_trip_keeps_every_value(tmp_path):
    path = tmp_path / "t.db"
    async with await Store.open(path) as store:
        card = await a_card(store, reference=D("0.00263"))
        assert card.id == 1
        assert await store.get_card(1) == card
        assert await store.get_card(99) is None
        assert card.edits == Edits() and card.message_id is None

        trade = await store.add_trade(a_trade(signal_id=card.signal_id))
        done = replace(
            card, status=CardStatus.EXECUTED, text="<b>PAPER</b>\nthe card",
            edits=Edits(amount=D("12.50"), leverage=3, entry=D("0.0026"),
                        take_profit=D("0.003"), stop_loss=D("0.0024")),
            chat_id=42, message_id=1001, sent_at=POSTED + timedelta(seconds=1),
            approved_at=POSTED + timedelta(seconds=20), closed_at=POSTED + timedelta(seconds=21),
            trade_id=trade.id,
        )
        await store.save_card(done)
    async with await Store.open(path) as store:   # and it is still all there after a restart
        assert await store.get_card(1) == done


async def test_an_edit_back_to_market_is_kept_apart_from_no_edit(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        card = await a_card(store, edits=Edits(entry=EntryKind.MARKET))
        saved = await store.get_card(card.id)
        assert saved.edits.entry is EntryKind.MARKET   # "the owner chose market", not "left alone"
        assert saved.edits == Edits(entry=EntryKind.MARKET)


async def test_waiting_cards_are_the_ones_not_yet_answered(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        first = await a_card(store)
        rejected = await a_card(store)
        await store.save_card(replace(rejected, status=CardStatus.REJECTED, closed_at=POSTED))
        expired = await a_card(store)
        await store.save_card(replace(expired, status=CardStatus.EXPIRED, closed_at=POSTED))
        last = await a_card(store)
        assert [card.id for card in await store.waiting_cards()] == [first.id, last.id]


async def test_a_card_needs_a_real_signal_and_a_known_status(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        card = await a_card(store)
        with pytest.raises(sqlite3.IntegrityError):
            await store.add_card(replace(card, id=0, signal_id=999))
        with pytest.raises(sqlite3.IntegrityError):
            await store._db.execute("UPDATE cards SET status = 'maybe' WHERE id = ?", (card.id,))


async def test_a_version_3_database_gets_the_cards_table(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)   # the database as Milestone 2 left it
    old.executescript("".join(MIGRATIONS[:3]) + "PRAGMA user_version = 3;")
    old.execute(
        "INSERT INTO signals (source, posted_at, detected_at, raw_text, pair, direction) "
        "VALUES ('manual', '2026-11-14T09:30:00+00:00', '2026-11-14T09:30:01+00:00', 'x', 'AKEUSDT', 'LONG')"
    )
    old.commit()
    old.close()

    async with await Store.open(path) as store:
        assert await store.schema_version() == len(MIGRATIONS) == 8
        assert (await store.get_signal(1)).signal == Signal("AKEUSDT", Direction.LONG)   # nothing lost
        card = await store.add_card(Card(id=0, signal_id=1, status=CardStatus.WAITING,
                                         created_at=POSTED, expires_at=POSTED + timedelta(minutes=30)))
        assert await store.waiting_cards() == [card]


async def test_a_version_4_database_gets_the_signal_ledger(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)   # the database as Milestone 3 left it
    old.executescript("".join(MIGRATIONS[:4]) + "PRAGMA user_version = 4;")
    old.execute(
        "INSERT INTO signals (source, posted_at, detected_at, raw_text, pair, direction) "
        "VALUES ('manual', '2026-11-14T09:30:00+00:00', '2026-11-14T09:30:01+00:00', 'x', 'AKEUSDT', 'LONG')"
    )
    old.commit()
    old.close()

    async with await Store.open(path) as store:
        assert await store.schema_version() == 8
        record = await store.get_signal(1)
        assert (record.signal, record.post_price, record.baseline) == (Signal("AKEUSDT", Direction.LONG), None, None)
        assert await store.price_ranges() == {}


async def test_a_version_6_database_gets_the_photo_column_and_keeps_everything(tmp_path):
    """The UI redesign adds one column. Tried on a copy, made here, never on a real kestrel.db."""
    path = tmp_path / "copy.db"
    old = sqlite3.connect(path)   # the database as Milestone 7 left it, with a card that became a trade
    old.executescript("".join(MIGRATIONS[:6]) + "PRAGMA user_version = 6;")
    old.execute(
        "INSERT INTO signals (source, posted_at, detected_at, raw_text, pair, direction) "
        "VALUES ('channel', '2026-11-14T09:30:00+00:00', '2026-11-14T09:30:01+00:00', 'x', 'ETHUSDT', 'LONG')"
    )
    old.execute(
        "INSERT INTO trades (signal_id, book, mode, status, pair, direction, leverage, quantity, entry_kind, "
        "take_profit, stop_loss, mmr, margin, created_at, checked_at) VALUES (1, 'owner', 'paper', 'open', "
        "'ETHUSDT', 'LONG', 5, '0.012', 'market', '2100', '1900', '0.005', '4.8', "
        "'2026-11-14T09:31:00+00:00', '2026-11-14T09:31:00+00:00')"
    )
    old.execute(
        "INSERT INTO cards (signal_id, status, created_at, expires_at, text, message_id, trade_id, night, "
        "auto_note) VALUES (1, 'executed', '2026-11-14T09:30:01+00:00', '2026-11-14T10:00:01+00:00', "
        "'the old card', 55, 1, 1, '')"
    )
    old.commit()
    old.close()

    async with await Store.open(path) as store:
        assert await store.schema_version() == len(MIGRATIONS) == 8
        card = await store.card_for_trade(1)
        # A card from before the redesign is a text message: it is edited as text from now on.
        assert (card.id, card.photo, card.text, card.message_id, card.night) == (1, False, "the old card", 55, True)
        assert (await store.get_signal(1)).signal == Signal("ETHUSDT", Direction.LONG)
        assert [trade.id for trade in await store.active_trades()] == [1]
        await store.save_card(replace(card, photo=True))
        assert (await store.get_card(1)).photo is True
        assert await store.card_for_trade(99) is None


async def test_a_version_7_database_gets_the_bitunix_ids_and_keeps_its_trades(tmp_path):
    """Milestone 6 adds three columns to trades. Tried on a copy, made here, never on a real kestrel.db."""
    path = tmp_path / "copy.db"
    old = sqlite3.connect(path)   # the database as the UI redesign left it, with an open paper trade
    old.executescript("".join(MIGRATIONS[:7]) + "PRAGMA user_version = 7;")
    old.execute(
        "INSERT INTO signals (source, posted_at, detected_at, raw_text, pair, direction) "
        "VALUES ('channel', '2026-11-14T09:30:00+00:00', '2026-11-14T09:30:01+00:00', 'x', 'ETHUSDT', 'LONG')"
    )
    old.execute(
        "INSERT INTO trades (signal_id, book, mode, status, pair, direction, leverage, quantity, entry_kind, "
        "take_profit, stop_loss, mmr, margin, created_at, checked_at) VALUES (1, 'owner', 'paper', 'open', "
        "'ETHUSDT', 'LONG', 5, '0.012', 'market', '2100', '1900', '0.005', '4.8', "
        "'2026-11-14T09:31:00+00:00', '2026-11-14T09:31:00+00:00')"
    )
    old.commit()
    old.close()

    async with await Store.open(path) as store:
        assert await store.schema_version() == len(MIGRATIONS) == 8
        paper = await store.get_trade(1)
        assert (paper.pair, paper.quantity, paper.status) == ("ETHUSDT", D("0.012"), TradeStatus.OPEN)
        assert (paper.client_id, paper.order_id, paper.position_id) == (None, None, None)

        live = await store.add_trade(replace(paper, id=0, mode="live", client_id="k1t2", order_id="9001",
                                             position_id="7001"))
        assert (await store.get_trade(live.id)) == live          # the three names come back as they went in
        assert [trade.id for trade in await store.active_trades(mode="live")] == [live.id]
        await store.delete_trade(live.id)                        # a refused live order leaves no trade behind
        assert await store.get_trade(live.id) is None
        assert [trade.id for trade in await store.active_trades()] == [1]


# --------------------------------------------------------------------------
# The signal ledger
# --------------------------------------------------------------------------

async def a_channel_signal(store, message_id, posted_at=POSTED, source="channel"):
    return await store.add_signal(
        Signal("AKEUSDT", Direction.LONG), source=source, raw_text="x", posted_at=posted_at,
        channel_id=-100123 if source == "channel" else None, message_id=message_id if source == "channel" else None,
    )


async def test_the_post_price_and_the_baseline_outcome_are_kept(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        signal_id = await a_channel_signal(store, 1)
        await store.set_post_price(signal_id, D("0.002630"))
        await store.set_baseline(signal_id, "opened")
        record = await store.get_signal(signal_id)
        assert (record.post_price, record.baseline) == (D("0.002630"), "opened")


async def test_only_channel_signals_wait_for_the_baseline_book(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        first = await a_channel_signal(store, 1)
        second = await a_channel_signal(store, 2)
        await a_channel_signal(store, None, source="manual")
        await store.set_baseline(first, "skipped: AKEUSDT is not listed on Bitunix")
        assert [record.id for record in await store.signals_without_baseline()] == [second]


async def test_a_signal_is_measured_once_its_hours_have_passed(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        signal_id = await a_channel_signal(store, 1)
        await a_channel_signal(store, None, source="manual")          # never measured
        assert await store.signals_to_measure(24, POSTED + timedelta(hours=23)) == []
        due = await store.signals_to_measure(24, POSTED + timedelta(hours=24))
        assert [record.id for record in due] == [signal_id]
        assert await store.signals_to_measure(72, POSTED + timedelta(hours=24)) == []

        await store.save_range(PriceRange(signal_id, 24, D("0.0031"), D("0.0024")))
        await store.save_range(PriceRange(signal_id, 72, None, None))   # no prices for it
        assert await store.signals_to_measure(24, POSTED + timedelta(days=9)) == []
        assert await store.price_ranges() == {
            (signal_id, 24): PriceRange(signal_id, 24, D("0.0031"), D("0.0024")),
            (signal_id, 72): PriceRange(signal_id, 72, None, None),
        }


async def test_the_cards_of_one_signal(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        card = await a_card(store)
        other = await a_channel_signal(store, 9)
        assert await store.cards_for_signal(card.signal_id) == [card]
        assert await store.cards_for_signal(other) == []


# --------------------------------------------------------------------------
# State and events
# --------------------------------------------------------------------------

async def test_the_pause_switch_survives_a_restart(tmp_path):
    path = tmp_path / "t.db"
    async with await Store.open(path) as store:
        assert await store.is_paused() is False
        await store.set_paused(True)
        assert await store.is_paused() is True
    async with await Store.open(path) as store:
        assert await store.is_paused() is True
        await store.set_paused(False)
        assert await store.is_paused() is False


async def test_last_message_id_only_moves_forward(tmp_path):
    path = tmp_path / "t.db"
    async with await Store.open(path) as store:
        assert await store.last_message_id(-100123) == 0
        await store.mark_processed(-100123, 50)
        await store.mark_processed(-100123, 48)   # an older post arriving late
        assert await store.last_message_id(-100123) == 50
        assert await store.last_message_id(-100999) == 0   # each channel has its own mark
    async with await Store.open(path) as store:
        assert await store.last_message_id(-100123) == 50


async def test_state_values(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        assert await store.get_state("missing") is None
        assert await store.get_state("missing", "fallback") == "fallback"
        await store.set_state("key", "one")
        await store.set_state("key", "two")
        assert await store.get_state("key") == "two"


async def test_event_log(tmp_path):
    async with await Store.open(tmp_path / "t.db") as store:
        signal_id = await store.add_signal(FULL_SIGNAL, source="manual", raw_text="x", posted_at=POSTED)
        await store.log_event("startup", "Bot started")
        await store.log_event("signal", "New signal", signal_id, {"pair": "AKEUSDT", "tp": D("0.4")})

        newest, oldest = await store.recent_events()
        assert newest["kind"] == "signal"
        assert newest["signal_id"] == signal_id
        assert newest["data"] == {"pair": "AKEUSDT", "tp": "0.4"}
        assert newest["at"].tzinfo is not None
        assert oldest["message"] == "Bot started"
        assert oldest["data"] == {}
        assert len(await store.recent_events(limit=1)) == 1
