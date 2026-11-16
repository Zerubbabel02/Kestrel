"""Entry point. Run with:  python -m kestrel <command>

Commands so far (Milestones 1 to 7):

    run            Start the bot: the listener that reads the channel, the
                   control bot in Telegram, the paper broker and the signal
                   ledger. Runs until Ctrl+C.
    login          Log the listener's Telegram account in, once. Saves the
                   session file the listener uses from then on.
    check          Show what is set up: .env values, the listener's login,
                   database, settings, and whether Bitunix can be reached.
    parse [FILE]   Read a post from FILE (or from pasted text) and show what
                   the parser makes of it.
    plan [FILE]    Read a post and show the trade the bot would plan for it,
                   at live Bitunix prices. Places nothing.
    backup [FILE]  Make a safe copy of the database, also while the bot runs.
    bitunix        Check the Bitunix API key with signed reads: balance,
                   position mode, open positions. Places nothing, and does
                   not touch Telegram, so it is safe while the bot runs.

`run` ends with exit code 2 (FIX_FIRST) when .env needs fixing, and 1 when
Telegram could not be reached. The server's systemd service restarts the bot
after a 1, and stops after a 2, since trying again cannot help until the owner
has fixed .env (deploy/kestrel.service).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sqlite3
import sys
import time
from datetime import datetime
from getpass import getpass
from decimal import Decimal, InvalidOperation
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram.exceptions import AiogramError, TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError
from telethon import errors as telegram_errors

from . import config
from .bot import ControlBot
from .brokers.bitunix import BitunixClient, BitunixError, LiveBroker
from .brokers.paper import PaperBroker
from .config import ConfigError, Secrets, load_secrets, setting_text
from .ledger import Ledger
from .listener import Listener, ListenerError, make_client, protect_session, resolve_channel
from .market import Market, MarketError
from .models import Edits, EntryKind, Severity, Signal, plain, usdt
from .parser import parse_post
from .pipeline import Pipeline
from .risk import Assessment, assess, check_settings, load_account
from .store import Store, backup_database

LOGIN_HELP = 'README.md, "Setting up the listener", shows where these values come from.'
FIX_FIRST = 2   # exit code of `run` when .env must be fixed before a restart can help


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


def open_bitunix(secrets: Secrets) -> BitunixClient | None:
    """Signed access to Bitunix, when both keys are in .env. None without them. Tests swap in a fake."""
    if secrets.missing("bitunix_api_key", "bitunix_secret_key"):
        return None
    return BitunixClient(secrets.bitunix_api_key, secrets.bitunix_secret_key)


def open_listener_client(secrets: Secrets):
    """The listener's Telegram user client. Tests swap in a fake."""
    return make_client(secrets.tg_api_id, secrets.tg_api_hash)


def listener_problem(secrets: Secrets) -> str:
    """Why the listener cannot start, or '' when it can."""
    missing = secrets.missing("tg_api_id", "tg_api_hash", "channel")
    if missing:
        return f"it needs {', '.join(missing)} in .env"
    if not config.SESSION_FILE.exists():
        return "its account is not logged in yet. Run: python -m kestrel login"
    return ""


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

    if signal.pair_inferred and signal.direction_inferred:
        pair_note = "  (inferred: a line of the post starts with this coin name)"
    else:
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
    if signal.may_mean_close:
        text += '\n  A "sell" with no TP and no SL may mean "close the trade". At night it waits for Approve.'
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

async def _listen_once_started(control: ControlBot, listener: Listener) -> None:
    """Start reading the channel once the control bot is up, so the hello comes before any card."""
    await control.started.wait()
    protect_session()
    try:
        await listener.run()
    except Exception:   # a bug: say so, rather than let the channel go quiet without a word
        log.exception("The listener crashed")
        try:
            await control.say("⚠️ The listener crashed, so the channel is not being read. The details are in "
                              "logs/kestrel.log. Restart the bot.")
        except AiogramError:
            pass


async def _watch_once_started(control: ControlBot, live: LiveBroker) -> None:
    """Start following the live trades once the control bot is up, so its report comes after the hello."""
    await control.started.wait()
    live.start()


async def run_bot() -> int:
    """Start the listener, the control bot, the brokers and the ledger, and serve until stopped."""
    try:
        secrets = load_secrets()
        secrets.require("tg_bot_token", "owner_id")
    except ConfigError as error:
        print(f"Cannot start: {error}")
        print('README.md, "Setting up the control bot", shows where these values come from.')
        return FIX_FIRST

    async with await Store.open(config.DB_FILE) as store:
        market = open_market()
        broker = PaperBroker(store, market)
        ledger = Ledger(store, market, broker)
        # The live broker exists whenever the keys are in .env, so open live trades
        # are watched even in paper mode. Real orders still need both switches.
        bitunix = open_bitunix(secrets)
        live = LiveBroker(store, market, bitunix) if bitunix is not None else None
        listener: Listener | None = None
        listening: asyncio.Task | None = None
        watching: asyncio.Task | None = None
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
                store=store, market=market, broker=broker, live=live, live_enabled=secrets.live_enabled,
                session=open_telegram(),
            )
            problem = listener_problem(secrets)
            if problem:
                print(f"The channel is not being read: {problem}")
            else:
                pipeline = Pipeline(store=store, market=market, control=control, ledger=ledger)
                listener = Listener(open_listener_client(secrets), secrets.channel, pipeline, control)
                listening = asyncio.create_task(_listen_once_started(control, listener), name="listener")
                print("The listener will read the channel once the control bot is up.")
            broker.start()
            ledger.start()
            if live is not None:
                watching = asyncio.create_task(_watch_once_started(control, live), name="live-watch")
            print("Kestrel is running in paper mode. Press Ctrl+C to stop.")
            if live is None:
                print("Live trading: off, the Bitunix keys are not in .env.")
            else:
                print(f"Live trading: keys set, LIVE_ENABLED={setting_text(secrets.live_enabled)}. "
                      "Live mode starts only with /live confirm in the bot.")
            await control.run()
            return 0
        except TokenValidationError:
            print("TG_BOT_TOKEN in .env does not look like a bot token. Copy it again from @BotFather.")
            return FIX_FIRST
        except TelegramUnauthorizedError:
            print("Telegram refused TG_BOT_TOKEN. Copy it again from @BotFather into .env.")
            return FIX_FIRST
        except AiogramError as error:   # worth another try: the server's service restarts the bot
            print(f"Telegram could not be reached: {error}")
            return 1
        finally:
            if listener is not None:
                await listener.stop()
            if listening is not None:
                listening.cancel()
                await asyncio.gather(listening, return_exceptions=True)
            if watching is not None:
                watching.cancel()
                await asyncio.gather(watching, return_exceptions=True)
            await ledger.stop()
            await broker.stop()
            if live is not None:
                await live.stop()
                await bitunix.close()
            await market.close()


# --------------------------------------------------------------------------
# login
# --------------------------------------------------------------------------

def _ask_phone() -> str:
    while True:
        answer = input("Phone number of the listener account, with the country code (for example +234...): ")
        if ":" in answer:   # Telethon would take this for a bot token; the listener must be a user
            print("That looks like a bot token. The listener logs in as a user: give a phone number.")
            continue
        return answer.strip()


def _ask_code() -> str:
    return input("Telegram has sent a login code, usually as a message in the Telegram app of that "
                 "account. Type it here: ").strip()


def _ask_password() -> str:
    return getpass("This account has two-step verification. Type its password (it is not shown): ")


async def run_login() -> int:
    """Log the listener's Telegram account in, once, and save the session file."""
    try:
        secrets = load_secrets()
        secrets.require("tg_api_id", "tg_api_hash")
    except ConfigError as error:
        print(f"Cannot log in: {error}")
        print(LOGIN_HELP)
        return 1

    print("This logs the listener in to Telegram as a user account. It is done once; the login is")
    print(f"saved in {config.SESSION_FILE.name}, which works like the account's password. Never share it.\n")
    client = open_listener_client(secrets)
    try:
        try:
            await client.start(phone=_ask_phone, code_callback=_ask_code, password=_ask_password)
        except (telegram_errors.RPCError, ValueError) as error:
            print(f"\nTelegram refused the login: {error}")
            return 1
        except OSError as error:
            print(f"\nTelegram could not be reached: {error}")
            return 1
        protect_session()
        me = await client.get_me()
        print(f"\nLogged in as {me.first_name or ''}" + (f" (@{me.username})" if me.username else "") + ".")

        if not secrets.channel:
            print("CHANNEL is still empty in .env. Fill it in, then run: python -m kestrel check")
        else:
            try:
                channel = await resolve_channel(client, secrets.channel)
            except ListenerError as error:
                print(f"But: {error}")
                return 1
            print(f"The channel is {channel.title}.")
            if channel.left:
                print("This account has not joined it yet. Join the channel in the Telegram app with this "
                      "account, or new posts will not reach the bot.")
        print("\nTurn on two-step verification for this account, if it is not on yet: in Telegram, "
              "Settings > Privacy and Security > Two-Step Verification.")
        print("Next: python -m kestrel run")
        return 0
    finally:
        await client.disconnect()


# --------------------------------------------------------------------------
# backup
# --------------------------------------------------------------------------

def run_backup(file: str | None) -> int:
    """Copy the database to FILE, or to backups/kestrel-<date>-<time>.db."""
    if file:
        target = Path(file)
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = config.BACKUP_DIR / f"kestrel-{stamp}.db"
    try:
        version, signals = backup_database(config.DB_FILE, target)
    except (FileNotFoundError, FileExistsError) as error:
        print(f"No backup made: {error}")
        return 1
    except sqlite3.Error as error:
        print(f"No backup made: the database could not be read ({error})")
        return 1
    print(f"Backup made: {target}")
    print(f"  schema version {version}, {signals} signals saved")
    return 0


# --------------------------------------------------------------------------
# bitunix
# --------------------------------------------------------------------------

async def run_bitunix_check() -> int:
    """Check the Bitunix key from this machine with signed reads. Places nothing; Telegram is not touched."""
    print("Bitunix key check (reads only, places nothing)\n")
    try:
        secrets = load_secrets()
    except ConfigError as error:
        print(f"Problem in .env: {error}")
        return 1
    for name in ("BITUNIX_API_KEY", "BITUNIX_SECRET_KEY"):   # names only, never the values
        print(f"  {name:<20} {'set' if not secrets.missing(name.lower()) else 'empty'}")
    print(f"  {'LIVE_ENABLED':<20} {setting_text(secrets.live_enabled)}")
    client = open_bitunix(secrets)
    if client is None:
        print("\nBoth keys are needed in .env. README.md, \"Live trading\", says how to make them.")
        return 1

    market = open_market()
    try:
        started = time.monotonic()
        try:
            await market.start()
        except MarketError as error:
            print("\nPublic API: " + unreachable(error))
            return 1
        print(f"\nPublic API: reachable, {len(market.symbols)} pairs listed "
              f"({time.monotonic() - started:.2f} s)")

        live = LiveBroker(None, market, client)
        started = time.monotonic()
        try:
            wallet = await live.wallet()
            seconds = time.monotonic() - started
            positions = await live.bitunix_positions()
        except BitunixError as error:
            print(f"Signed request: refused or failed.\n  {error}")
            if hint := _KEY_HINTS.get(error.code):
                print(hint)
            return 1
        print(f"Signed request: the key works from here ({seconds:.2f} s)")
        print(f"  Futures account  {usdt(wallet.available)} free, {usdt(wallet.frozen)} in orders, "
              f"{usdt(wallet.margin)} in positions")
        mode = {"ONE_WAY": "one-way", "HEDGE": "hedge"}.get(wallet.position_mode, wallet.position_mode or "unknown")
        print(f"  Position mode    {mode}")
        if positions:
            for position in positions:
                print(f"  Open position    {position.symbol} {position.side} {plain(position.qty)} "
                      f"at {plain(position.entry)}")
        else:
            print("  Open positions   none")
        if not secrets.live_enabled:
            print("\nLIVE_ENABLED is false, so the bot cannot trade live yet. Set it to true in .env and restart "
                  "the bot to allow /live confirm.")
        else:
            print("\nNext: send /live confirm to the bot. A restart always comes back in paper mode.")
        return 0
    finally:
        await client.close()
        await market.close()


# What to do about the refusals a new key meets most often.
_KEY_HINTS = {
    403: "  Edit the key on Bitunix (API Management) and give it the Trade permission.",
    10003: "  Fill in BITUNIX_API_KEY in .env.",
    10004: "  On Bitunix (API Management), add this server's public IP address to the key's IP list.",
    10007: "  Copy both keys into .env again: the secret key was probably cut short or has a space.",
    10011: "  Check the server's clock: timedatectl status should say 'System clock synchronized: yes'.",
}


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
    if not secrets.missing("bitunix_api_key", "bitunix_secret_key"):
        print("  Bitunix key: python -m kestrel bitunix checks it")
    needed = secrets.missing("tg_bot_token", "owner_id")
    print("  Control bot: " + (f"cannot start yet, needs {' and '.join(needed)}" if needed
                               else "has what it needs (python -m kestrel run)"))
    listener_ok = await check_listener(secrets)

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
    return 0 if listener_ok else 1


async def check_listener(secrets: Secrets) -> bool:
    """Print whether the listener can read the channel. False only when it is set up but does not work."""
    problem = listener_problem(secrets)
    if problem:
        print(f"  Listener: off, {problem}")
        return True   # not set up yet is not a fault: the rest of the bot works without it
    client = open_listener_client(secrets)
    try:
        await asyncio.wait_for(client.connect(), timeout=20)
        if not await client.is_user_authorized():
            print("  Listener: the saved login no longer works. Run: python -m kestrel login")
            return False
        channel = await resolve_channel(client, secrets.channel)
        joined = "not joined yet: join it with that account" if channel.left else "joined"
        print(f"  Listener: logged in, channel {channel.title} ({joined})")
        return not channel.left
    except ListenerError as error:
        print(f"  Listener: {error}")
        return False
    except (OSError, asyncio.TimeoutError, telegram_errors.RPCError) as error:
        print(f"  Listener: Telegram could not be reached ({type(error).__name__}: {error})")
        return False
    finally:
        await client.disconnect()


def main(argv: list[str] | None = None) -> int:
    # Windows consoles often cannot print emoji; replace them instead of crashing.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")

    cli = argparse.ArgumentParser(prog="kestrel", description="Telegram signal bot for Bitunix futures.")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="start the bot: listener, control bot, paper broker and ledger")
    commands.add_parser("login", help="log the listener's Telegram account in (once)")
    commands.add_parser("check", help="show what is set up")
    commands.add_parser("bitunix", help="check the Bitunix API key with signed reads (places nothing)")
    backup = commands.add_parser("backup", help="make a safe copy of the database, also while the bot runs")
    backup.add_argument("file", nargs="?",
                        help="where to put the copy (default: backups/kestrel-<date>-<time>.db)")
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
    if args.command == "backup":
        return run_backup(args.file)
    if args.command == "bitunix":
        return asyncio.run(run_bitunix_check())

    setup_logging()
    if args.command == "run":
        try:
            code = asyncio.run(run_bot())
        except KeyboardInterrupt:   # Ctrl+C on Windows. Everything was closed on the way out.
            code = 0
        if code == 0:
            print("Kestrel stopped.")
        return code
    if args.command == "login":
        try:
            return asyncio.run(run_login())
        except (KeyboardInterrupt, EOFError):
            print("\nLogin cancelled.")
            return 1
    return asyncio.run(run_check())
