"""Entry point. Run with:  python -m kestrel <command>

Commands so far (Milestones 1 to 3):

    run            Start the bot: the control bot in Telegram and the paper
                   broker. Runs until Ctrl+C.
    check          Show what is set up: .env values, database, settings,
                   and whether Bitunix can be reached.
    parse [FILE]   Read a post from FILE (or from pasted text) and show what
                   the parser makes of it.
    plan [FILE]    Read a post and show the trade the bot would plan for it,
                   at live Bitunix prices. Places nothing.

`run` does not read the signal channel yet. That is the listener, Milestone 4.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram.exceptions import AiogramError, TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError

from . import config
from .bot import ControlBot
from .brokers.paper import PaperBroker
from .config import ConfigError, load_secrets, setting_text
from .market import Market, MarketError
from .models import Edits, EntryKind, Severity, Signal, plain, usdt
from .parser import parse_post
from .risk import Assessment, assess, check_settings, load_account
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
    logging.getLogger("httpx").setLevel(logging.WARNING)   # it logs every request at INFO


log = logging.getLogger(__name__)


def open_market() -> Market:
    """The connection to Bitunix's public data. Tests swap this for a fake."""
    return Market()


def open_telegram():
    """How the control bot reaches Telegram. None means the real Telegram; tests swap in a fake."""
    return None


def read_post(file: str | None) -> str:
    if file:
        return Path(file).read_text(encoding="utf-8-sig")
    if sys.stdin.isatty():   # typed by hand, not piped in from another command
        print("Paste the post, then press Ctrl+Z and Enter (Ctrl+D on Linux):")
    return sys.stdin.read()


def unreachable(error: MarketError) -> str:
    """What to tell the owner when Bitunix does not answer."""
    text = f"Bitunix could not be reached: {error}"
    if "getaddrinfo" in str(error) or "Name or service not known" in str(error):
        text += ("\n  The name fapi.bitunix.com could not be looked up. That is a DNS problem on this "
                 "network, not a fault in the bot.\n  See \"If Bitunix cannot be reached\" in README.md.")
    return text


# --------------------------------------------------------------------------
# parse
# --------------------------------------------------------------------------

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
    result = parse_post(read_post(file))
    if result.signal:
        print("Signal found")
        print(describe(result.signal))
    else:
        print(f"Not a signal: {result.reason}")
    return 0


# --------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------

def describe_plan(result: Assessment, base: str) -> str:
    """A trade plan as plain text: each value, where it came from, and what stands in its way."""
    plan = result.plan
    if plan is None:
        return "\n".join(f"  {finding.message}" for finding in result.findings)

    was = {change.field: change for change in plan.changes}

    def source(field: str) -> str:
        text = plan.sources[field].value
        if field in was:
            original = plain(Decimal(was[field].original)) + ("x" if field == "leverage" else "")
            text += f"   was {original}: {was[field].reason}"
        return text

    if plan.entry_kind is EntryKind.MARKET:
        entry = f"market, about {plain(plan.entry_price)}"
    else:
        entry = f"limit order at {plain(plan.entry_price)}"
    rows = [
        ("Entry", entry, source("entry")),
        ("Leverage", f"{plan.leverage}x", source("leverage")),
        ("Amount", usdt(plan.amount), source("amount")),
        ("TP", plain(plan.take_profit), source("tp")),
        ("SL", plain(plan.stop_loss), source("sl")),
        ("Quantity", f"{plain(plan.quantity)} {base}", ""),
        ("Position", f"{usdt(plan.notional)}, using {usdt(plan.margin)} of margin", ""),
        ("Liquidation", f"about {plain(plan.liquidation_price)}", ""),
        ("Loss at SL", usdt(plan.loss_at_sl), ""),
        ("Gain at TP", usdt(plan.gain_at_tp), ""),
    ]
    moved = None if result.moved_pct is None else result.moved_pct.quantize(Decimal("0.01"))
    if moved:
        how = "in the trade's direction" if moved > 0 else "against the trade"
        since = "from the entry price" if plan.entry_kind is EntryKind.PRICE else "since the post"
        rows.append(("Price moved", f"{plain(abs(moved))}% {how} {since}", ""))
    width = max(len(value) for _, value, _ in rows)
    lines = [f"  {name:<12} {value:<{width}}   {note}".rstrip() for name, value, note in rows]

    groups = [
        (Severity.REFUSE, "Cannot be placed:"),
        (Severity.CONFIRM, "Needs a second tap on Approve (auto mode would skip it):"),
        (Severity.NOTE, "Notes:"),
    ]
    for severity, heading in groups:
        found = [finding.message for finding in result.findings if finding.severity is severity]
        if found:
            lines += ["", f"  {heading}"] + [f"    - {message}" for message in found]
    if not result.blocking():
        lines += ["", "  Nothing stands in the way of this trade."]
    return "\n".join(lines)


def _parse_time(text: str, timezone_name: str) -> datetime:
    for layout in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text.strip(), layout).replace(tzinfo=ZoneInfo(timezone_name))
        except ValueError:
            continue
    raise ValueError(f'"{text}" is not a time. Write it like "2026-11-13 08:15".')


async def run_plan(args: argparse.Namespace) -> int:
    text = read_post(args.file)
    try:
        amount = None if args.amount is None else Decimal(args.amount)
        fixed_price = None if args.price is None else Decimal(args.price)
        if (amount is not None and amount <= 0) or (fixed_price is not None and fixed_price <= 0):
            raise InvalidOperation
    except InvalidOperation:
        print("--price and --amount must be numbers above zero.")
        return 1

    async with await Store.open(config.DB_FILE) as store:
        settings = store.settings
        market = open_market()
        try:
            await market.start()
            result = parse_post(text, market.symbols)
            if not result.signal:
                print(f"Not a signal: {result.reason}")
                return 0
            signal = result.signal
            print("Signal found")
            print(describe(signal))

            # Which price to plan at, and which price counts as "when the post went out".
            price, reference = fixed_price, None
            price_note = "the live price" if fixed_price is None else "the price you gave"
            if args.at:
                try:
                    posted = _parse_time(args.at, settings["TIMEZONE"])
                except ValueError as error:
                    print(f"\n{error}")
                    return 1
                reference = await market.price_at(signal.pair, posted)
                when = f"{posted:%Y-%m-%d %H:%M} {settings['TIMEZONE']}"
                if reference is None:
                    print(f"\nBitunix has no price for {signal.pair} at {when}.")
                    return 1
                if args.late:
                    price_note += f"; the post went out at {plain(reference)}, {when}"
                elif fixed_price is None:
                    price, price_note = reference, f"the price at {when}"

            broker = PaperBroker(store, market)
            assessment = await assess(
                signal,
                settings=settings,
                market=market,
                account=await load_account(broker, store),
                edits=Edits(amount=amount),
                reference=reference,
                price=price,
            )
            if assessment.plan is None:
                print("\nNo plan")
                print(describe_plan(assessment, ""))
                return 0
            print(f"\nPlan at {plain(assessment.price)} ({price_note})")
            rules = await market.rules(signal.pair)
            print(describe_plan(assessment, rules.base))
            print("\nThis only shows the plan. Nothing was placed.")
            return 0
        except MarketError as error:
            print(unreachable(error))
            return 1
        finally:
            await market.close()


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------

async def run_bot() -> int:
    """Start the control bot and the paper broker, and serve until stopped."""
    try:
        secrets = load_secrets()
        secrets.require("tg_bot_token", "owner_id")
    except ConfigError as error:
        print(f"Cannot start: {error}")
        print('README.md, "Setting up the control bot", shows where these values come from.')
        return 1

    async with await Store.open(config.DB_FILE) as store:
        market = open_market()
        broker = PaperBroker(store, market)
        try:
            try:
                await market.start()
            except MarketError as error:
                # Not a reason to stay down: the bot can still answer, and it
                # asks Bitunix again each time it draws a card.
                log.warning("Starting without Bitunix: %s", error)
                print(unreachable(error))
                print("Starting anyway. The bot keeps trying.")
            control = ControlBot(
                token=secrets.tg_bot_token, owner_id=secrets.owner_id,
                store=store, market=market, broker=broker, session=open_telegram(),
            )
            broker.start()
            print("Kestrel is running in paper mode. Press Ctrl+C to stop.")
            await control.run()
            return 0
        except TokenValidationError:
            print("TG_BOT_TOKEN in .env does not look like a bot token. Copy it again from @BotFather.")
            return 1
        except TelegramUnauthorizedError:
            print("Telegram refused TG_BOT_TOKEN. Copy it again from @BotFather into .env.")
            return 1
        except AiogramError as error:
            print(f"Telegram could not be reached: {error}")
            return 1
        finally:
            await broker.stop()
            await market.close()


# --------------------------------------------------------------------------
# check
# --------------------------------------------------------------------------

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
    needed = secrets.missing("tg_bot_token", "owner_id")
    print("  Control bot: " + (f"cannot start yet, needs {' and '.join(needed)}" if needed
                               else "has what it needs (python -m kestrel run)"))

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
        problems = check_settings(store.settings)
        for problem in problems:
            print(f"  Problem: {problem}")
        if not problems:
            print("  No clashes between the settings.")

    print("\nBitunix:")
    market = open_market()
    try:
        await market.start()
        usdt = [symbol for symbol in market.symbols if symbol.endswith("USDT")]
        print(f"  reachable, {len(usdt)} USDT pairs listed")
    except MarketError as error:
        print("  " + unreachable(error))
        return 1
    finally:
        await market.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    # Windows consoles often cannot print emoji; replace them instead of crashing.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")

    cli = argparse.ArgumentParser(prog="kestrel", description="Telegram signal bot for Bitunix futures.")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="start the bot (control bot and paper broker)")
    commands.add_parser("check", help="show what is set up")
    parse = commands.add_parser("parse", help="test the signal parser on a post")
    parse.add_argument("file", nargs="?", help="text file holding one post (default: paste it)")
    plan = commands.add_parser(
        "plan", help="show the trade the bot would plan for a post (places nothing)")
    plan.add_argument("file", nargs="?", help="text file holding one post (default: paste it)")
    plan.add_argument("--at", metavar="TIME",
                      help='when the post went out, e.g. "2026-11-13 08:15" in your TIMEZONE: '
                           "plan at the price Bitunix had then")
    plan.add_argument("--late", action="store_true",
                      help="with --at: plan at the live price, as if the post were only found now")
    plan.add_argument("--price", help="plan at this market price instead of the live one")
    plan.add_argument("--amount", help="use this amount in USDT instead of DEFAULT_AMOUNT_USDT")
    args = cli.parse_args(argv)

    if args.command == "parse":
        return run_parse(args.file)
    if args.command == "plan":
        if args.late and not args.at:
            cli.error("--late needs --at")
        return asyncio.run(run_plan(args))

    setup_logging()
    if args.command == "run":
        try:
            code = asyncio.run(run_bot())
        except KeyboardInterrupt:   # Ctrl+C on Windows. Everything was closed on the way out.
            code = 0
        if code == 0:
            print("Kestrel stopped.")
        return code
    return asyncio.run(run_check())
