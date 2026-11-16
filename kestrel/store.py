"""SQLite storage: settings, signals, trades, bookkeeping and the event log.

One `Store` is opened at startup and shared by the whole program.

Times are stored as UTC text (ISO 8601). Prices are stored as text too, so a
`Decimal` comes back exactly as it went in.

The `trades` table holds every order a broker took, paper or live, with the
plan it was opened from. The `cards` table holds every signal card the control
bot sent: the owner's edits, whether it is still waiting for an answer, and
the time of each stage.

The two `..._inferred` columns of `signals` come back as `Signal.is_inferred`.
A signal with that flag must wait for Approve and never auto-execute
(BUILD_BRIEF.md, sections 3 and 7).
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import aiosqlite

from .config import SETTINGS, default_settings, parse_setting, setting_text
from .models import (
    Book,
    Card,
    CardStatus,
    Direction,
    Edits,
    EntryKind,
    ExitReason,
    PriceRange,
    Signal,
    SignalRecord,
    Trade,
    TradeStatus,
)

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
    # Version 3: every order a broker took. One row follows a trade through
    # its whole life: pending (a limit order waiting), open, then closed or
    # cancelled. `book` keeps the owner's trades apart from the baseline
    # ledger, which paper-trades every signal to measure the provider.
    """
    CREATE TABLE trades (
        id                INTEGER PRIMARY KEY,
        signal_id         INTEGER REFERENCES signals (id),
        book              TEXT NOT NULL CHECK (book IN ('owner', 'baseline')),
        mode              TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
        status            TEXT NOT NULL CHECK (status IN ('pending', 'open', 'closed', 'cancelled')),
        pair              TEXT NOT NULL,
        direction         TEXT NOT NULL,
        leverage          INTEGER NOT NULL,
        quantity          TEXT NOT NULL,
        entry_kind        TEXT NOT NULL,
        limit_price       TEXT,
        take_profit       TEXT NOT NULL,
        stop_loss         TEXT NOT NULL,
        mmr               TEXT NOT NULL,
        margin            TEXT NOT NULL,
        created_at        TEXT NOT NULL,
        checked_at        TEXT NOT NULL,
        expires_at        TEXT,
        opened_at         TEXT,
        fill_price        TEXT,
        entry_fee         TEXT,
        liquidation_price TEXT,
        closed_at         TEXT,
        exit_price        TEXT,
        exit_fee          TEXT,
        exit_reason       TEXT,
        pnl               TEXT,
        plan              TEXT NOT NULL DEFAULT '{}'
    );

    CREATE INDEX trades_by_status ON trades (status);
    """,
    # Version 4: the signal cards of the control bot. A card is `waiting`
    # until the owner approves or rejects it, or until it expires. `edits`
    # holds what the owner changed on it, `reference` the market price when
    # the post went out, and `text` the card as it was last shown.
    """
    CREATE TABLE cards (
        id          INTEGER PRIMARY KEY,
        signal_id   INTEGER NOT NULL REFERENCES signals (id),
        status      TEXT NOT NULL CHECK (status IN ('waiting', 'executed', 'rejected', 'expired')),
        created_at  TEXT NOT NULL,
        expires_at  TEXT NOT NULL,
        edits       TEXT NOT NULL DEFAULT '{}',
        reference   TEXT,
        text        TEXT NOT NULL DEFAULT '',
        chat_id     INTEGER,
        message_id  INTEGER,
        sent_at     TEXT,
        approved_at TEXT,
        closed_at   TEXT,
        trade_id    INTEGER REFERENCES trades (id)
    );

    CREATE INDEX cards_by_status ON cards (status);
    """,
    # Version 5: the signal ledger. `post_price` is the market price when the
    # post went out. `baseline` says what the baseline book did with a channel
    # signal: 'opened', or 'skipped: <why>'; NULL means not done yet, and it
    # is tried again. `price_ranges` holds the highest and lowest price in the
    # 24 and 72 hours after each channel signal.
    """
    ALTER TABLE signals ADD COLUMN post_price TEXT;
    ALTER TABLE signals ADD COLUMN baseline TEXT;

    CREATE TABLE price_ranges (
        signal_id   INTEGER NOT NULL REFERENCES signals (id),
        hours       INTEGER NOT NULL,
        high        TEXT,              -- both NULL: Bitunix had no prices for that stretch
        low         TEXT,
        measured_at TEXT NOT NULL,
        PRIMARY KEY (signal_id, hours)
    );

    CREATE INDEX cards_by_signal ON cards (signal_id);
    """,
    # Version 6: night auto mode. `direction_from_sell` marks a signal whose
    # direction came from the word "sell". On a card, `night` means it plans
    # with NIGHT_AMOUNT_USDT, `auto_at` is when its auto-execute timer fires
    # (NULL: no timer), `auto_note` says why it waits or what auto mode did,
    # and `auto_executed` marks a card that auto mode placed.
    """
    ALTER TABLE signals ADD COLUMN direction_from_sell INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE cards ADD COLUMN night INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE cards ADD COLUMN auto_at TEXT;
    ALTER TABLE cards ADD COLUMN auto_note TEXT NOT NULL DEFAULT '';
    ALTER TABLE cards ADD COLUMN auto_executed INTEGER NOT NULL DEFAULT 0;
    """,
    # Version 7: the UI redesign. A card is now sent as a photo with a caption,
    # or as a plain text message when the picture could not be made or sent.
    # `photo` says which, because the two are edited with different calls.
    # Cards from before this version are text messages: 0 is right for them.
    """
    ALTER TABLE cards ADD COLUMN photo INTEGER NOT NULL DEFAULT 0;
    """,
    # Version 8: Milestone 6, the live broker. A live trade keeps the names
    # Bitunix knows it by: the clientId Kestrel chose (saved before the order
    # is sent), and the order and position IDs Bitunix gave it. Paper trades
    # leave all three empty.
    """
    ALTER TABLE trades ADD COLUMN client_id TEXT;
    ALTER TABLE trades ADD COLUMN order_id TEXT;
    ALTER TABLE trades ADD COLUMN position_id TEXT;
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
        "direction_from_sell": int(signal.direction_from_sell),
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
        direction_from_sell=bool(row["direction_from_sell"]),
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
        post_price=_price(row["post_price"]),
        baseline=row["baseline"],
    )


def _opt_time_text(moment: datetime | None) -> str | None:
    return None if moment is None else _time_text(moment)


def _opt_time(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


def _trade_columns(trade: Trade) -> dict[str, Any]:
    return {
        "signal_id": trade.signal_id,
        "book": trade.book.value,
        "mode": trade.mode,
        "status": trade.status.value,
        "pair": trade.pair,
        "direction": trade.direction.value,
        "leverage": trade.leverage,
        "quantity": _price_text(trade.quantity),
        "entry_kind": trade.entry_kind.value,
        "limit_price": _price_text(trade.limit_price),
        "take_profit": _price_text(trade.take_profit),
        "stop_loss": _price_text(trade.stop_loss),
        "mmr": _price_text(trade.mmr),
        "margin": _price_text(trade.margin),
        "created_at": _time_text(trade.created_at),
        "checked_at": _time_text(trade.checked_at),
        "expires_at": _opt_time_text(trade.expires_at),
        "opened_at": _opt_time_text(trade.opened_at),
        "fill_price": _price_text(trade.fill_price),
        "entry_fee": _price_text(trade.entry_fee),
        "liquidation_price": _price_text(trade.liquidation_price),
        "closed_at": _opt_time_text(trade.closed_at),
        "exit_price": _price_text(trade.exit_price),
        "exit_fee": _price_text(trade.exit_fee),
        "exit_reason": trade.exit_reason.value if trade.exit_reason else None,
        "pnl": _price_text(trade.pnl),
        "plan": json.dumps(trade.plan, default=str),
        "client_id": trade.client_id,
        "order_id": trade.order_id,
        "position_id": trade.position_id,
    }


def _trade(row: aiosqlite.Row) -> Trade:
    return Trade(
        id=row["id"],
        signal_id=row["signal_id"],
        book=Book(row["book"]),
        mode=row["mode"],
        status=TradeStatus(row["status"]),
        pair=row["pair"],
        direction=Direction(row["direction"]),
        leverage=row["leverage"],
        quantity=Decimal(row["quantity"]),
        entry_kind=EntryKind(row["entry_kind"]),
        limit_price=_price(row["limit_price"]),
        take_profit=Decimal(row["take_profit"]),
        stop_loss=Decimal(row["stop_loss"]),
        mmr=Decimal(row["mmr"]),
        margin=Decimal(row["margin"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        checked_at=datetime.fromisoformat(row["checked_at"]),
        expires_at=_opt_time(row["expires_at"]),
        opened_at=_opt_time(row["opened_at"]),
        fill_price=_price(row["fill_price"]),
        entry_fee=_price(row["entry_fee"]),
        liquidation_price=_price(row["liquidation_price"]),
        closed_at=_opt_time(row["closed_at"]),
        exit_price=_price(row["exit_price"]),
        exit_fee=_price(row["exit_fee"]),
        exit_reason=ExitReason(row["exit_reason"]) if row["exit_reason"] else None,
        pnl=_price(row["pnl"]),
        plan=json.loads(row["plan"]),
        client_id=row["client_id"],
        order_id=row["order_id"],
        position_id=row["position_id"],
    )


def _edits_text(edits: Edits) -> str:
    """The owner's edits as JSON. Only the values that were changed are written."""
    values: dict[str, Any] = {}
    if edits.amount is not None:
        values["amount"] = _price_text(edits.amount)
    if edits.leverage is not None:
        values["leverage"] = edits.leverage
    if edits.entry is not None:
        values["entry"] = "market" if edits.entry is EntryKind.MARKET else _price_text(edits.entry)
    if edits.take_profit is not None:
        values["take_profit"] = _price_text(edits.take_profit)
    if edits.stop_loss is not None:
        values["stop_loss"] = _price_text(edits.stop_loss)
    if edits.tp_pct is not None:
        values["tp_pct"] = _price_text(edits.tp_pct)
    return json.dumps(values)


def _edits(text: str) -> Edits:
    values = json.loads(text)
    entry = values.get("entry")
    return Edits(
        amount=_price(values.get("amount")),
        leverage=values.get("leverage"),
        entry=EntryKind.MARKET if entry == "market" else _price(entry),
        take_profit=_price(values.get("take_profit")),
        stop_loss=_price(values.get("stop_loss")),
        tp_pct=_price(values.get("tp_pct")),
    )


def _card_columns(card: Card) -> dict[str, Any]:
    return {
        "signal_id": card.signal_id,
        "status": card.status.value,
        "created_at": _time_text(card.created_at),
        "expires_at": _time_text(card.expires_at),
        "edits": _edits_text(card.edits),
        "reference": _price_text(card.reference),
        "text": card.text,
        "chat_id": card.chat_id,
        "message_id": card.message_id,
        "sent_at": _opt_time_text(card.sent_at),
        "approved_at": _opt_time_text(card.approved_at),
        "closed_at": _opt_time_text(card.closed_at),
        "trade_id": card.trade_id,
        "night": int(card.night),
        "auto_at": _opt_time_text(card.auto_at),
        "auto_note": card.auto_note,
        "auto_executed": int(card.auto_executed),
        "photo": int(card.photo),
    }


def _card(row: aiosqlite.Row) -> Card:
    return Card(
        id=row["id"],
        signal_id=row["signal_id"],
        status=CardStatus(row["status"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        expires_at=datetime.fromisoformat(row["expires_at"]),
        edits=_edits(row["edits"]),
        reference=_price(row["reference"]),
        text=row["text"],
        chat_id=row["chat_id"],
        message_id=row["message_id"],
        sent_at=_opt_time(row["sent_at"]),
        approved_at=_opt_time(row["approved_at"]),
        closed_at=_opt_time(row["closed_at"]),
        trade_id=row["trade_id"],
        night=bool(row["night"]),
        auto_at=_opt_time(row["auto_at"]),
        auto_note=row["auto_note"],
        auto_executed=bool(row["auto_executed"]),
        photo=bool(row["photo"]),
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

    async def is_paused(self) -> bool:
        """True after /pause: nothing may execute until /resume."""
        return await self.get_state("paused", "0") == "1"

    async def set_paused(self, paused: bool) -> None:
        await self.set_state("paused", "1" if paused else "0")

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

    async def count_signals(self, source: str | None = None) -> int:
        """How many signals are saved. `source` counts only the "channel" or only the "manual" ones."""
        query, values = "SELECT COUNT(*) FROM signals", ()
        if source is not None:
            query, values = query + " WHERE source = ?", (source,)
        async with self._db.execute(query, values) as cursor:
            return (await cursor.fetchone())[0]

    async def all_signals(self) -> list[SignalRecord]:
        """Every saved signal, oldest first. For /export."""
        async with self._db.execute("SELECT * FROM signals ORDER BY id") as cursor:
            return [_signal_record(row) for row in await cursor.fetchall()]

    async def set_post_price(self, signal_id: int, price: Decimal | None) -> None:
        """Remember the market price when the post went out."""
        await self._db.execute("UPDATE signals SET post_price = ? WHERE id = ?", (_price_text(price), signal_id))
        await self._db.commit()

    # ----------------------------------------------------------------------
    # The signal ledger
    # ----------------------------------------------------------------------

    async def set_baseline(self, signal_id: int, outcome: str) -> None:
        """Record what the baseline book did with a signal: 'opened', or 'skipped: <why>'."""
        await self._db.execute("UPDATE signals SET baseline = ? WHERE id = ?", (outcome, signal_id))
        await self._db.commit()

    async def signals_without_baseline(self) -> list[SignalRecord]:
        """Channel signals the baseline book has not dealt with yet, oldest first."""
        async with self._db.execute(
            "SELECT * FROM signals WHERE source = 'channel' AND baseline IS NULL ORDER BY id"
        ) as cursor:
            return [_signal_record(row) for row in await cursor.fetchall()]

    async def signals_to_measure(self, hours: int, now: datetime) -> list[SignalRecord]:
        """Channel signals posted at least `hours` ago whose price range over those hours is not saved yet."""
        async with self._db.execute(
            "SELECT * FROM signals WHERE source = 'channel' AND posted_at <= ? "
            "AND id NOT IN (SELECT signal_id FROM price_ranges WHERE hours = ?) ORDER BY id",
            (_time_text(now - timedelta(hours=hours)), hours),
        ) as cursor:
            return [_signal_record(row) for row in await cursor.fetchall()]

    async def save_range(self, price_range: PriceRange) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO price_ranges (signal_id, hours, high, low, measured_at) VALUES (?, ?, ?, ?, ?)",
            (price_range.signal_id, price_range.hours, _price_text(price_range.high),
             _price_text(price_range.low), _time_text(utcnow())),
        )
        await self._db.commit()

    async def price_ranges(self) -> dict[tuple[int, int], PriceRange]:
        """Every saved price range, by (signal ID, hours). For /export."""
        async with self._db.execute("SELECT * FROM price_ranges") as cursor:
            rows = await cursor.fetchall()
        return {
            (row["signal_id"], row["hours"]): PriceRange(
                row["signal_id"], row["hours"], _price(row["high"]), _price(row["low"]))
            for row in rows
        }

    # ----------------------------------------------------------------------
    # Cards
    # ----------------------------------------------------------------------

    async def add_card(self, card: Card) -> Card:
        """Save a new card and return it with its ID filled in."""
        columns = _card_columns(card)
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        cursor = await self._db.execute(
            f"INSERT INTO cards ({names}) VALUES ({marks})", tuple(columns.values())
        )
        await self._db.commit()
        return replace(card, id=cursor.lastrowid)

    async def save_card(self, card: Card) -> None:
        """Write a card's current values over its saved row."""
        columns = _card_columns(card)
        assignments = ", ".join(f"{name} = ?" for name in columns)
        await self._db.execute(
            f"UPDATE cards SET {assignments} WHERE id = ?", (*columns.values(), card.id)
        )
        await self._db.commit()

    async def get_card(self, card_id: int) -> Card | None:
        async with self._db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)) as cursor:
            row = await cursor.fetchone()
        return _card(row) if row else None

    async def waiting_cards(self) -> list[Card]:
        """The cards still waiting for the owner's answer, oldest first."""
        async with self._db.execute(
            "SELECT * FROM cards WHERE status = 'waiting' ORDER BY id"
        ) as cursor:
            return [_card(row) for row in await cursor.fetchall()]

    async def count_auto_executed(self, since: datetime) -> int:
        """How many cards auto mode has placed since this time. For MAX_AUTO_TRADES_PER_NIGHT."""
        async with self._db.execute(
            "SELECT COUNT(*) FROM cards WHERE auto_executed = 1 AND closed_at >= ?", (_time_text(since),)
        ) as cursor:
            return (await cursor.fetchone())[0]

    async def auto_trade_ids(self) -> set[int]:
        """The IDs of the trades that auto mode placed. For /export."""
        async with self._db.execute(
            "SELECT trade_id FROM cards WHERE auto_executed = 1 AND trade_id IS NOT NULL"
        ) as cursor:
            return {row["trade_id"] for row in await cursor.fetchall()}

    async def card_for_trade(self, trade_id: int) -> Card | None:
        """The card whose order became this trade. Its message follows the trade through its life."""
        async with self._db.execute(
            "SELECT * FROM cards WHERE trade_id = ? ORDER BY id DESC LIMIT 1", (trade_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _card(row) if row else None

    async def cards_for_signal(self, signal_id: int) -> list[Card]:
        """Every card sent for this signal, oldest first."""
        async with self._db.execute(
            "SELECT * FROM cards WHERE signal_id = ? ORDER BY id", (signal_id,)
        ) as cursor:
            return [_card(row) for row in await cursor.fetchall()]

    # ----------------------------------------------------------------------
    # Trades
    # ----------------------------------------------------------------------

    async def add_trade(self, trade: Trade) -> Trade:
        """Save a new trade and return it with its ID filled in."""
        columns = _trade_columns(trade)
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        cursor = await self._db.execute(
            f"INSERT INTO trades ({names}) VALUES ({marks})", tuple(columns.values())
        )
        await self._db.commit()
        return replace(trade, id=cursor.lastrowid)

    async def save_trade(self, trade: Trade) -> None:
        """Write a trade's current values over its saved row."""
        columns = _trade_columns(trade)
        assignments = ", ".join(f"{name} = ?" for name in columns)
        await self._db.execute(
            f"UPDATE trades SET {assignments} WHERE id = ?", (*columns.values(), trade.id)
        )
        await self._db.commit()

    async def delete_trade(self, trade_id: int) -> None:
        """Remove a trade that never existed outside this database: a live order Bitunix refused.

        The event log keeps the record of the refusal.
        """
        await self._db.execute("DELETE FROM trades WHERE id = ?", (trade_id,))
        await self._db.commit()

    async def get_trade(self, trade_id: int) -> Trade | None:
        async with self._db.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)) as cursor:
            row = await cursor.fetchone()
        return _trade(row) if row else None

    async def active_trades(self, *, mode: str | None = None, book: Book | None = None) -> list[Trade]:
        """Trades that are still running: open positions and limit orders waiting to fill."""
        query = "SELECT * FROM trades WHERE status IN ('pending', 'open')"
        values: list[Any] = []
        if mode is not None:
            query += " AND mode = ?"
            values.append(mode)
        if book is not None:
            query += " AND book = ?"
            values.append(book.value)
        async with self._db.execute(query + " ORDER BY id", values) as cursor:
            return [_trade(row) for row in await cursor.fetchall()]

    async def all_trades(self) -> list[Trade]:
        """Every saved trade of both books, oldest first. For /export."""
        async with self._db.execute("SELECT * FROM trades ORDER BY id") as cursor:
            return [_trade(row) for row in await cursor.fetchall()]

    async def closed_trades(self, book: Book, *, mode: str | None = None,
                            since: datetime | None = None) -> list[Trade]:
        """Finished trades of one book, oldest first. `since` keeps those closed at or after that time."""
        query = "SELECT * FROM trades WHERE status = 'closed' AND book = ?"
        values: list[Any] = [book.value]
        if mode is not None:
            query += " AND mode = ?"
            values.append(mode)
        if since is not None:
            query += " AND closed_at >= ?"   # same text format on both sides, so text order is time order
            values.append(_time_text(since))
        async with self._db.execute(query + " ORDER BY closed_at, id", values) as cursor:
            return [_trade(row) for row in await cursor.fetchall()]

    async def realised_pnl(self, book: Book, *, mode: str | None = None,
                           since: datetime | None = None) -> Decimal:
        """Profit minus loss on finished trades, after fees. Negative means a net loss."""
        trades = await self.closed_trades(book, mode=mode, since=since)
        return sum((trade.pnl for trade in trades if trade.pnl is not None), Decimal(0))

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


# --------------------------------------------------------------------------
# Backup
# --------------------------------------------------------------------------

def backup_database(source: Path, target: Path) -> tuple[int, int]:
    """Copy the database at `source` into the new file `target`, safely.

    It uses SQLite's own backup, which also works while the bot is running:
    the copy holds everything saved so far, including what still sits in the
    -wal file, which a plain file copy would miss. `source` is opened read-only,
    so it is never changed.

    Returns the copy's schema version and its number of signals.
    """
    import sqlite3   # only here: the rest of the program talks to SQLite through aiosqlite

    if not source.exists():
        raise FileNotFoundError(f"there is no database at {source}")
    if target.exists():
        raise FileExistsError(f"{target} already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    original = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        copy = sqlite3.connect(target)
        try:
            original.backup(copy)
            version = copy.execute("PRAGMA user_version").fetchone()[0]
            tables = {row[0] for row in copy.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            signals = copy.execute("SELECT COUNT(*) FROM signals").fetchone()[0] if "signals" in tables else 0
        finally:
            copy.close()
    finally:
        original.close()
    return version, signals
