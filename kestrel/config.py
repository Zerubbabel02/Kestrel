"""Configuration: secrets from `.env`, and the list of runtime settings.

Two kinds of configuration, kept apart on purpose:

* Secrets (API keys, tokens) live in the `.env` file, are loaded once at
  startup and are never written to the database, logs or bot messages.
* Runtime settings (amounts, limits, the night window) live in SQLite and are
  changed from Telegram with /set. This file only says which settings exist,
  what their defaults are and what counts as a valid value.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
DB_FILE = ROOT / "kestrel.db"
LOG_DIR = ROOT / "logs"
BACKUP_DIR = ROOT / "backups"   # where `python -m kestrel backup` puts its copies
# The listener's Telegram login. As good as the account's password: never share or commit it.
SESSION_FILE = ROOT / "kestrel_listener.session"


class ConfigError(Exception):
    """Something is missing or wrong in `.env`."""


# --------------------------------------------------------------------------
# Secrets
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Secrets:
    """The values from `.env`. Empty or None means "not filled in yet".

    Values are hidden from repr() so a stray print or log line cannot leak them.
    """

    tg_api_id: int | None = field(default=None, repr=False)
    tg_api_hash: str = field(default="", repr=False)
    tg_bot_token: str = field(default="", repr=False)
    owner_id: int | None = field(default=None, repr=False)
    channel: int | str | None = field(default=None, repr=False)
    bitunix_api_key: str = field(default="", repr=False)
    bitunix_secret_key: str = field(default="", repr=False)
    live_enabled: bool = False

    def missing(self, *names: str) -> list[str]:
        """Which of these fields are still empty, as their `.env` names."""
        return [name.upper() for name in names if getattr(self, name) in (None, "")]

    def require(self, *names: str) -> None:
        """Stop with a clear message if any of these fields is empty."""
        if absent := self.missing(*names):
            raise ConfigError("Missing in .env: " + ", ".join(absent))

    def status(self) -> dict[str, bool]:
        """Each `.env` name and whether it is filled in. Safe to print."""
        names = [f.name for f in fields(self) if f.name != "live_enabled"]
        return {name.upper(): not self.missing(name) for name in names}


def _to_int(name: str, text: str) -> int | None:
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        raise ConfigError(f"{name} in .env must be a whole number") from None


def _to_channel(text: str) -> int | str | None:
    """A channel is a numeric ID (-1001234567890) or a username (@name, t.me/name)."""
    text = text.removeprefix("https://").removeprefix("t.me/").removeprefix("@")
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return text


def load_secrets(
    env_file: Path | str = ENV_FILE,
    environ: Mapping[str, str] | None = None,
) -> Secrets:
    """Read `.env`. A real environment variable with the same name wins over the file."""
    values = {**dotenv_values(env_file), **(os.environ if environ is None else environ)}

    def get(name: str) -> str:
        return (values.get(name) or "").strip()

    return Secrets(
        tg_api_id=_to_int("TG_API_ID", get("TG_API_ID")),
        tg_api_hash=get("TG_API_HASH"),
        tg_bot_token=get("TG_BOT_TOKEN"),
        owner_id=_to_int("OWNER_ID", get("OWNER_ID")),
        channel=_to_channel(get("CHANNEL")),
        bitunix_api_key=get("BITUNIX_API_KEY"),
        bitunix_secret_key=get("BITUNIX_SECRET_KEY"),
        live_enabled=get("LIVE_ENABLED").lower() in ("true", "1", "yes", "on"),
    )


# --------------------------------------------------------------------------
# Runtime settings
# --------------------------------------------------------------------------

def _decimal(minimum: str | None = None, above: str | None = None, below: str | None = None):
    """A number. `minimum` is allowed itself; `above` and `below` are not."""
    def parse(text: str) -> Decimal:
        try:
            value = Decimal(text)
        except InvalidOperation:
            raise ValueError("must be a number") from None
        if not value.is_finite():
            raise ValueError("must be a number")
        if minimum is not None and value < Decimal(minimum):
            raise ValueError(f"must be {minimum} or more")
        if above is not None and value <= Decimal(above):
            raise ValueError(f"must be more than {above}")
        if below is not None and value >= Decimal(below):
            raise ValueError(f"must be less than {below}")
        return value
    return parse


def _integer(minimum: int, maximum: int | None = None):
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise ValueError("must be a whole number") from None
        if value < minimum:
            raise ValueError(f"must be {minimum} or more")
        if maximum is not None and value > maximum:
            raise ValueError(f"must be {maximum} or less")
        return value
    return parse


def _choice(*options: str):
    def parse(text: str) -> str:
        if text.lower() not in options:
            raise ValueError("must be one of: " + ", ".join(options))
        return text.lower()
    return parse


def _boolean(text: str) -> bool:
    if text.lower() in ("true", "on", "yes", "1"):
        return True
    if text.lower() in ("false", "off", "no", "0"):
        return False
    raise ValueError("must be on or off")


def _clock(text: str) -> time:
    try:
        return datetime.strptime(text, "%H:%M").time()
    except ValueError:
        raise ValueError("must be a 24-hour time such as 07:00") from None


def _timezone(text: str) -> str:
    try:
        ZoneInfo(text)
    except (KeyError, ValueError, OSError):   # an unknown zone raises a KeyError subclass
        raise ValueError("must be a timezone name such as Africa/Lagos") from None
    return text


@dataclass(frozen=True)
class Setting:
    default: str                  # written the same way the owner would type it in /set
    parse: Callable[[str], Any]   # text -> value; raises ValueError saying what is wrong
    help: str
    locked: bool = False          # True: cannot be changed with /set


# All numbers here are the brief's placeholders, for the owner to confirm.
# Milestone 2 added four the brief did not name: DEFAULT_LEVERAGE,
# LIQ_BUFFER_PCT, PAPER_BALANCE_USDT and PAPER_POLL_SEC. Their numbers are
# placeholders too.
SETTINGS: dict[str, Setting] = {
    "MODE": Setting("paper", _choice("paper", "live"),
                    "paper or live. Changed with /paper and /live confirm. A restart always comes back in paper.",
                    locked=True),
    "DEFAULT_AMOUNT_USDT": Setting("5", _decimal(above="0"), "Margin per trade, in USDT."),
    "NIGHT_AMOUNT_USDT": Setting("5", _decimal(above="0"), "Margin per night auto trade, in USDT."),
    "MAX_LEVERAGE": Setting("5", _integer(0, 200),
                            "Higher leverage is cut to this. 0: no cap of your own, only Bitunix's maximum "
                            "for the pair."),
    "DEFAULT_LEVERAGE": Setting("5", _integer(1, 200), "Leverage used when a signal states none."),
    "DEFAULT_SL_PCT": Setting("20", _decimal(above="0", below="100"),
                              "Stop loss used when the signal has no usable one, in percent."),
    "DEFAULT_TP_PCT": Setting("40", _decimal(above="0"),
                              "Take profit used when the signal has no usable one, in percent."),
    "MAX_TP_PCT": Setting("300", _decimal(minimum="0"),
                          "A signal TP further away than this is replaced. 0 turns the rule off."),
    "PCT_BASIS": Setting("margin", _choice("margin", "price"),
                         "margin: percentages are of the trade amount. price: of the price."),
    "LIQ_BUFFER_PCT": Setting("10", _decimal(minimum="0", below="100"),
                              "A stop loss must stop this far short of liquidation, "
                              "in percent of the distance from entry to liquidation."),
    "SLIPPAGE_LIMIT_PCT": Setting("2", _decimal(minimum="0"),
                                  "How far the price may have run before a trade is held back."),
    "MAX_OPEN_POSITIONS": Setting("3", _integer(1), "No new trades above this many open positions."),
    "MAX_AUTO_TRADES_PER_NIGHT": Setting("2", _integer(0), "Auto mode stops after this many trades."),
    "DAILY_LOSS_LIMIT_USDT": Setting("10", _decimal(above="0"),
                                     "Auto mode switches off after losing this much in a day."),
    "AUTO_ENABLED": Setting("false", _boolean, "Night auto mode. Also /auto on and /auto off."),
    "AUTO_WINDOW_START": Setting("00:00", _clock, "Start of the night window, in TIMEZONE."),
    "AUTO_WINDOW_END": Setting("07:00", _clock, "End of the night window, in TIMEZONE."),
    "AUTO_TIMEOUT_SEC": Setting("60", _integer(5), "Seconds a night card waits before auto-executing."),
    "TIMEZONE": Setting("Africa/Lagos", _timezone, "The owner's timezone."),
    "CARD_TTL_MIN": Setting("30", _integer(1), "Minutes before an unanswered daytime card expires."),
    "LIMIT_TTL_MIN": Setting("30", _integer(1), "Minutes before an unfilled limit order is cancelled."),
    "MAX_HOLD_HOURS": Setting("72", _integer(1), "Paper trades are closed at market after this long."),
    "TP_PICK": Setting("first", _choice("first", "last"), "Which TP to use when a signal has several."),
    "PAPER_TAKER_FEE": Setting("0.0006", _decimal(minimum="0", below="0.01"),
                               "Fee rate charged on paper entries and exits."),
    "PAPER_BALANCE_USDT": Setting("100", _decimal(above="0"),
                                  "Starting balance of the paper account, in USDT."),
    "PAPER_POLL_SEC": Setting("3", _integer(1, 60),
                              "Seconds between price checks on open paper trades."),
    "SL_FAIL_ACTION": Setting("close", _choice("close"),
                              "What to do when a live stop loss cannot be placed."),
}


def parse_setting(key: str, text: str) -> tuple[str, Any]:
    """Check a /set value. Returns (KEY, value) or raises ValueError with a readable message."""
    key = key.strip().upper()
    if key not in SETTINGS:
        raise ValueError(f"Unknown setting {key}")
    try:
        return key, SETTINGS[key].parse(text.strip())
    except ValueError as error:
        raise ValueError(f"{key} {error}") from None


def setting_text(value: Any) -> str:
    """A setting value as the text that is stored and shown: on/off as true/false, etc."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def default_settings() -> dict[str, Any]:
    return {key: setting.parse(setting.default) for key, setting in SETTINGS.items()}
