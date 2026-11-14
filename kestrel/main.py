"""Entry point. Run with:  python -m kestrel <command>

Commands so far (Milestone 1):

    check          Show what is set up: .env values, database, settings.
    parse [FILE]   Read a post from FILE (or from pasted text) and show what
                   the parser makes of it.

Later milestones add the command that starts the bot itself.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import config
from .config import ConfigError, load_secrets, setting_text
from .models import EntryKind, Signal, plain
from .parser import parse_post
from .store import Store


def setup_logging(log_dir: Path = config.LOG_DIR) -> None:
    """Log to the console and to logs/kestrel.log (rotated, so it cannot fill the disk)."""
    log_dir.mkdir(exist_ok=True)
    line = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    to_file = RotatingFileHandler(
        log_dir / "kestrel.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8"
    )
    to_console = logging.StreamHandler()
    for handler in (to_file, to_console):
        handler.setFormatter(line)
    logging.basicConfig(level=logging.INFO, handlers=[to_file, to_console], force=True)


def describe(signal: Signal) -> str:
    """A parsed signal as a few lines of plain text."""
    if signal.entry_kind is EntryKind.MARKET:
        entry = "market"
    elif signal.entry_kind is EntryKind.PRICE:
        entry = plain(signal.entry_price)
    elif signal.entry_kind is EntryKind.RANGE:
        entry = (f"{plain(signal.entry_low)} to {plain(signal.entry_high)}"
                 f" (midpoint {plain(signal.entry_price)})")
    else:
        entry = "not stated"

    pair_note = "  (inferred: the only pair the post names)" if signal.pair_inferred else ""
    direction_note = "  (inferred: from TP and SL)" if signal.direction_inferred else ""
    rows = {
        "Pair": signal.pair + pair_note,
        "Direction": signal.direction.value + direction_note,
        "Entry": entry,
        "TP": ", ".join(plain(tp) for tp in signal.take_profits) or "not stated",
        "SL": plain(signal.stop_loss) if signal.stop_loss else "not stated",
        "Leverage": f"{signal.leverage}x" if signal.leverage else "not stated",
    }
    if signal.amount:
        rows["Amount"] = plain(signal.amount) + " USDT"
    text = "\n".join(f"  {name:<10} {value}" for name, value in rows.items())
    if signal.is_inferred:
        text += "\n  Inferred signals never auto-execute. They always wait for Approve."
    return text


def run_parse(file: str | None) -> int:
    if file:
        text = Path(file).read_text(encoding="utf-8-sig")
    else:
        if sys.stdin.isatty():   # typed by hand, not piped in from another command
            print("Paste the post, then press Ctrl+Z and Enter (Ctrl+D on Linux):")
        text = sys.stdin.read()

    result = parse_post(text)
    if result.signal:
        print("Signal found")
        print(describe(result.signal))
    else:
        print(f"Not a signal: {result.reason}")
    return 0


async def run_check() -> int:
    print("Kestrel setup check\n")

    found = "found" if config.ENV_FILE.exists() else "not found (copy .env.example to .env)"
    print(f".env file: {found}")
    try:
        secrets = load_secrets()
    except ConfigError as error:
        print(f"  Problem: {error}")
        return 1
    for name, is_set in secrets.status().items():   # names only, never the values
        print(f"  {name:<20} {'set' if is_set else 'empty'}")
    print(f"  {'LIVE_ENABLED':<20} {setting_text(secrets.live_enabled)}")

    async with await Store.open(config.DB_FILE) as store:
        version = await store.schema_version()
        count = await store.count_signals()
        print(f"\nDatabase: {config.DB_FILE}")
        print(f"  schema version {version}, {count} signals saved")

        print("\nSettings:")
        changed = store.changed_settings()
        for key, value in store.settings.items():
            note = "  (changed)" if key in changed else ""
            print(f"  {key:<28} {setting_text(value)}{note}")
    return 0


def main(argv: list[str] | None = None) -> int:
    # Windows consoles often cannot print emoji; replace them instead of crashing.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")

    cli = argparse.ArgumentParser(prog="kestrel", description="Telegram signal bot for Bitunix futures.")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="show what is set up")
    parse = commands.add_parser("parse", help="test the signal parser on a post")
    parse.add_argument("file", nargs="?", help="text file holding one post (default: paste it)")
    args = cli.parse_args(argv)

    if args.command == "parse":
        return run_parse(args.file)

    setup_logging()
    return asyncio.run(run_check())
