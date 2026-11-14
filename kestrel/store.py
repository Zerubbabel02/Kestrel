"""SQLite storage: settings, signals, bookkeeping and the event log.

One `Store` is opened at startup and shared by the whole program.

Times are stored as UTC text (ISO 8601). Prices are stored as text too, so a
`Decimal` comes back exactly as it went in.

The `plans` and `trades` tables arrive with Milestone 2, together with the
risk engine and the paper broker that fill them.

The two `..._inferred` columns of `signals` come back as `Signal.is_inferred`.
A signal with that flag must wait for Approve and never auto-execute
(BUILD_BRIEF.md, sections 3 and 7).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import aiosqlite

from .config import SETTINGS, default_settings, parse_setting, setting_text
from .models import Direction, EntryKind, Signal, SignalRecord

log = logging.getLogger(__name__)

# One entry per schema version, applied in order to bring a database up to
# date. To change the schema, add a new entry at the end. Never edit an entry
# that has already run on a database you care about.
MIGRATIONS = [
    """
    CREATE TABLE settings (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    -- Small facts the bot keeps for itself, such as the last channel post it read.
    CREATE TABLE state (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    CREATE TABLE signals (
        id           INTEGER PRIMARY KEY,
        source       TEXT NOT NULL CHECK (source IN ('channel', 'manual')),
        channel_id   INTEGER,
        message_id   INTEGER,
        posted_at    TEXT NOT NULL,
        detected_at  TEXT NOT NULL,
        edited_at    TEXT,
        is_late      INTEGER NOT NULL DEFAULT 0,
        raw_text     TEXT NOT NULL,
        pair         TEXT NOT NULL,
        direction    TEXT NOT NULL,
        entry_kind   TEXT,
        entry_price  TEXT,
        entry_low    TEXT,
        entry_high   TEXT,
        take_profits TEXT NOT NULL DEFAULT '[]',
        stop_loss    TEXT,
        leverage     INTEGER,
        amount       TEXT,
        -- A channel post can become a signal only once. Manual trades have
        -- no message ID (NULL), and NULLs never clash with each other.
        UNIQUE (channel_id, message_id)
    );

    CREATE TABLE events (
        id        INTEGER PRIMARY KEY,
        at        TEXT NOT NULL,
        kind      TEXT NOT NULL,
        message   TEXT NOT NULL,
        signal_id INTEGER REFERENCES signals (id),
        data      TEXT
    );
    """,
    # Version 2: remember when the parser worked out the pair or the direction
    # itself. Such signals are flagged on the card and never auto-execute.
    """
    ALTER TABLE signals ADD COLUMN direction_inferred INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE signals ADD COLUMN pair_inferred INTEGER NOT NULL DEFAULT 0;
    """,
]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _time_text(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("times must carry a timezone")
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _price_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _price(text: str | None) -> Decimal | None:
    return None if text is None else Decimal(text)


def _signal_columns(signal: Signal) -> dict[str, Any]:
    return {
        "pair": signal.pair,
        "direction": signal.direction.value,
        "entry_kind": signal.entry_kind.value if signal.entry_kind else None,
        "entry_price": _price_text(signal.entry_price),
        "entry_low": _price_text(signal.entry_low),
        "entry_high": _price_text(signal.entry_high),
        "take_profits": json.dumps([format(tp, "f") for tp in signal.take_profits]),
        "stop_loss": _price_text(signal.stop_loss),
        "leverage": signal.leverage,
        "amount": _price_text(signal.amount),
        "direction_inferred": int(signal.direction_inferred),
        "pair_inferred": int(signal.pair_inferred),
    }


def _signal_record(row: aiosqlite.Row) -> SignalRecord:
    signal = Signal(
        pair=row["pair"],
        direction=Direction(row["direction"]),
        entry_kind=EntryKind(row["entry_kind"]) if row["entry_kind"] else None,
        entry_price=_price(row["entry_price"]),
        entry_low=_price(row["entry_low"]),
        entry_high=_price(row["entry_high"]),
        take_profits=tuple(Decimal(tp) for tp in json.loads(row["take_profits"])),
        stop_loss=_price(row["stop_loss"]),
        leverage=row["leverage"],
        amount=_price(row["amount"]),
        direction_inferred=bool(row["direction_inferred"]),
        pair_inferred=bool(row["pair_inferred"]),
    )
    return SignalRecord(
        id=row["id"],
        source=row["source"],
        channel_id=row["channel_id"],
        message_id=row["message_id"],
        posted_at=datetime.fromisoformat(row["posted_at"]),
        detected_at=datetime.fromisoformat(row["detected_at"]),
        edited_at=datetime.fromisoformat(row["edited_at"]) if row["edited_at"] else None,
        is_late=bool(row["is_late"]),
        raw_text=row["raw_text"],
        signal=signal,
    )


class Store:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db
        self._settings: dict[str, Any] = default_settings()

    @classmethod
    async def open(cls, path: Path | str) -> Store:
        """Open (or create) the database file and bring its tables up to date."""
        db = await aiosqlite.connect(path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA foreign_keys = ON")
        store = cls(db)
        await store._migrate()
        await store._load_settings()
        return store

    async def close(self) -> None:
        await self._db.close()

    async def __aenter__(self) -> Store:
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    async def schema_version(self) -> int:
        async with self._db.execute("PRAGMA user_version") as cursor:
            return (await cursor.fetchone())[0]

    async def _migrate(self) -> None:
        version = await self.schema_version()
        for number in range(version, len(MIGRATIONS)):
            # One script, so the tables and the new version number are saved together.
            await self._db.executescript(
                f"BEGIN;\n{MIGRATIONS[number]}\nPRAGMA user_version = {number + 1};\nCOMMIT;"
            )
            log.info("Database updated to schema version %d", number + 1)

    # ----------------------------------------------------------------------
    # Settings
    # ----------------------------------------------------------------------

    async def _load_settings(self) -> None:
        async with self._db.execute("SELECT key, value FROM settings") as cursor:
            rows = await cursor.fetchall()
        for row in rows:
            try:
                key, value = parse_setting(row["key"], row["value"])
            except ValueError as error:
                log.warning("Ignoring stored setting, using the default: %s", error)
                continue
            self._settings[key] = value

    @property
    def settings(self) -> dict[str, Any]:
        """Every setting with its current value (the default unless changed).

        Kept in memory, so reading a setting never touches the disk.
        """
        return dict(self._settings)

    async def set_setting(self, key: str, text: str) -> Any:
        """Validate and save one setting. Raises ValueError if the value is not acceptable."""
        key, value = parse_setting(key, text)
        await self._db.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, setting_text(value), _time_text(utcnow())),
        )
        await self._db.commit()
        self._settings[key] = value
        return value

    def changed_settings(self) -> set[str]:
        """The settings the owner has changed from their defaults."""
        defaults = default_settings()
        return {key for key in SETTINGS if self._settings[key] != defaults[key]}

    # ----------------------------------------------------------------------
    # State
    # ----------------------------------------------------------------------

    async def get_state(self, key: str, default: str | None = None) -> str | None:
        async with self._db.execute("SELECT value FROM state WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
        return row["value"] if row else default

    async def set_state(self, key: str, value: str) -> None:
        await self._db.execute(
            "INSERT INTO state (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self._db.commit()

    async def last_message_id(self, channel_id: int) -> int:
        """The newest channel post already handled (0 if none). Backfill starts after it."""
        return int(await self.get_state(f"last_message_id:{channel_id}", "0"))

    async def mark_processed(self, channel_id: int, message_id: int) -> None:
        """Remember that a channel post has been handled. The mark only moves forward."""
        if message_id > await self.last_message_id(channel_id):
            await self.set_state(f"last_message_id:{channel_id}", str(message_id))

    # ----------------------------------------------------------------------
    # Signals
    # ----------------------------------------------------------------------

    async def add_signal(
        self,
        signal: Signal,
        *,
        source: str,
        raw_text: str,
        posted_at: datetime,
        detected_at: datetime | None = None,
        channel_id: int | None = None,
        message_id: int | None = None,
        is_late: bool = False,
    ) -> int | None:
        """Save a new signal and return its ID.

        Returns None when this channel post is already saved, which is how a
        post is kept from being processed twice.
        """
        columns = {
            "source": source,
            "channel_id": channel_id,
            "message_id": message_id,
            "posted_at": _time_text(posted_at),
            "detected_at": _time_text(detected_at or utcnow()),
            "is_late": int(is_late),
            "raw_text": raw_text,
            **_signal_columns(signal),
        }
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        cursor = await self._db.execute(
            f"INSERT INTO signals ({names}) VALUES ({marks}) "
            "ON CONFLICT (channel_id, message_id) DO NOTHING",
            tuple(columns.values()),
        )
        await self._db.commit()
        return cursor.lastrowid if cursor.rowcount == 1 else None

    async def update_signal(self, signal_id: int, signal: Signal, raw_text: str) -> None:
        """Replace the parsed values after the channel edited the post."""
        columns = {**_signal_columns(signal), "raw_text": raw_text, "edited_at": _time_text(utcnow())}
        assignments = ", ".join(f"{name} = ?" for name in columns)
        await self._db.execute(
            f"UPDATE signals SET {assignments} WHERE id = ?",
            (*columns.values(), signal_id),
        )
        await self._db.commit()

    async def get_signal(self, signal_id: int) -> SignalRecord | None:
        async with self._db.execute("SELECT * FROM signals WHERE id = ?", (signal_id,)) as cursor:
            row = await cursor.fetchone()
        return _signal_record(row) if row else None

    async def find_signal(self, channel_id: int, message_id: int) -> SignalRecord | None:
        """The signal that came from this channel post, if there is one."""
        async with self._db.execute(
            "SELECT * FROM signals WHERE channel_id = ? AND message_id = ?",
            (channel_id, message_id),
        ) as cursor:
            row = await cursor.fetchone()
        return _signal_record(row) if row else None

    async def count_signals(self) -> int:
        async with self._db.execute("SELECT COUNT(*) FROM signals") as cursor:
            return (await cursor.fetchone())[0]

    # ----------------------------------------------------------------------
    # Event log
    # ----------------------------------------------------------------------

    async def log_event(
        self,
        kind: str,
        message: str,
        signal_id: int | None = None,
        data: dict | None = None,
    ) -> None:
        """Record something that happened. Never pass secrets in here."""
        await self._db.execute(
            "INSERT INTO events (at, kind, message, signal_id, data) VALUES (?, ?, ?, ?, ?)",
            (
                _time_text(utcnow()),
                kind,
                message,
                signal_id,
                json.dumps(data, default=str) if data else None,
            ),
        )
        await self._db.commit()

    async def recent_events(self, limit: int = 20) -> list[dict]:
        """The latest events, newest first."""
        async with self._db.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
        events = []
        for row in rows:
            event = dict(row)
            event["at"] = datetime.fromisoformat(event["at"])
            event["data"] = json.loads(event["data"]) if event["data"] else {}
            events.append(event)
        return events
