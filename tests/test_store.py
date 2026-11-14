"""Store tests. Each test gets its own throwaway database file."""

import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from kestrel.models import Direction, EntryKind, Signal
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
            await store.set_setting("MAX_LEVERAGE", "0")
        with pytest.raises(ValueError, match="Unknown setting"):
            await store.set_setting("NOPE", "1")
        assert store.settings["MAX_LEVERAGE"] == 5


async def test_a_bad_stored_value_falls_back_to_the_default(tmp_path):
    path = tmp_path / "t.db"
    async with await Store.open(path):
        pass
    with sqlite3.connect(path) as db:   # simulate a value that is no longer valid
        db.execute("INSERT INTO settings VALUES ('MAX_LEVERAGE', 'banana', '2026-01-01')")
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
# State and events
# --------------------------------------------------------------------------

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
