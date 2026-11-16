"""Command-line tests: `plan`, `check`, `run` and `login`, with Bitunix played by FakeBitunix
and Telegram by FakeTelegram (the control bot) and FakeClient (the listener)."""

import asyncio
import os
import signal
import sqlite3
from datetime import datetime, timezone

import httpx
import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from aiogram.methods import DeleteWebhook, GetUpdates, SendMessage
from telethon import errors as telegram_errors
from telethon.tl.types import User

import kestrel.main as cli
from kestrel import config
from kestrel.brokers.bitunix import BitunixClient
from kestrel.config import Secrets
from kestrel.market import Market
from kestrel.store import Store

from conftest import SAMPLES, FakeExchange, FakeTelegram
from test_listener import FakeClient, channel_entity

AKE = str(SAMPLES / "real" / "signal_ake.txt")
ETH_20X = str(SAMPLES / "real" / "signal_eth_20x.txt")
# 08:15 in Lagos is 07:15 UTC.
POSTED_UTC = datetime(2026, 11, 13, 7, 15, tzinfo=timezone.utc)


@pytest.fixture
def run(bitunix, tmp_path, monkeypatch, capsys):
    """Run a kestrel command against the fake Bitunix and a throwaway database.

    Returns the exit code and everything the command printed.
    """
    monkeypatch.setattr(config, "DB_FILE", tmp_path / "kestrel.db")
    monkeypatch.setattr(cli, "open_market", lambda: Market(bitunix.client()))
    monkeypatch.setattr(cli, "load_secrets", lambda: Secrets())
    monkeypatch.setattr(cli, "setup_logging", lambda: None)

    def go(*arguments):
        code = cli.main([str(argument) for argument in arguments])
        return code, capsys.readouterr().out

    return go


def lines(output):
    """The output with runs of spaces squeezed, so column widths do not matter."""
    return [" ".join(line.split()) for line in output.splitlines()]


# --------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------

def test_plan_at_the_live_price(run):
    code, output = run("plan", AKE)
    assert code == 0
    assert "Signal found" in output
    assert "Plan at 0.012937 (the live price)" in output
    assert "Nothing stands in the way of this trade." in output
    assert "Nothing was placed." in output


def test_plan_at_a_given_price_shows_each_value_and_why_it_changed(run):
    code, output = run("plan", AKE, "--price", "0.00263")
    shown = lines(output)
    assert code == 0
    assert "Plan at 0.00263 (the price you gave)" in output
    assert "Entry market, about 0.00263 signal" in shown
    assert "Leverage 5x signal" in shown
    assert "Amount 5 USDT default" in shown
    assert ("SL 0.002525 default was 0.002: it is at or beyond the estimated liquidation price "
            "(0.002136)") in shown
    assert ("TP 0.00284 default was 0.4: reaching it would be a 75546% gain on the amount, "
            "and MAX_TP_PCT allows 300%") in shown
    assert "Quantity 9505 AKE" in shown
    assert "Liquidation about 0.002136" in shown
    assert "Loss at SL 1.03 USDT" in shown


def test_plan_shows_a_cut_leverage(run):
    code, output = run("plan", ETH_20X, "--price", "2150")
    assert "Leverage 5x capped was 20x: MAX_LEVERAGE is 5" in lines(output)


def test_plan_at_the_price_when_the_post_went_out(run, bitunix):
    bitunix.add_candle("AKEUSDT", POSTED_UTC, low="0.0026", high="0.0027", open="0.00263", close="0.00265")
    code, output = run("plan", AKE, "--at", "2026-11-13 08:15")
    assert code == 0
    assert "Plan at 0.00263 (the price at 2026-11-13 08:15 Africa/Lagos)" in output
    assert "Price moved" not in output          # planned at that very price


def test_plan_late_shows_the_slippage_guard(run, bitunix):
    bitunix.add_candle("AKEUSDT", POSTED_UTC, low="0.0026", high="0.0027", open="0.00263", close="0.00265")
    code, output = run("plan", AKE, "--at", "2026-11-13 08:15", "--late")
    shown = lines(output)
    assert code == 0
    assert ("Plan at 0.012937 (the live price; the post went out at 0.00263, "
            "2026-11-13 08:15 Africa/Lagos)") in output
    assert "Price moved 391.9% in the trade's direction since the post" in shown
    assert "Needs a second tap on Approve (auto mode would skip it):" in shown
    assert "- The price has already run 392% past the post; SLIPPAGE_LIMIT_PCT is 2%." in shown
    assert "Nothing stands in the way" not in output


def test_plan_late_refuses_a_call_that_was_stopped_out(run, bitunix):
    bitunix.add_candle("ETHUSDT", POSTED_UTC, low="2140", high="2160", open="2150", close="2155")
    code, output = run("plan", ETH_20X, "--at", "2026-11-13 08:15", "--late")
    shown = lines(output)
    assert "Cannot be placed:" in shown
    assert ("- The price (1929.2) has already passed the signal's stop loss (2070). "
            "This call is over.") in shown


def test_plan_with_another_amount(run):
    code, output = run("plan", AKE, "--amount", "50")
    assert "Amount 50 USDT edited" in lines(output)


def test_plan_places_nothing(run, tmp_path):
    run("plan", AKE)

    async def trades():
        async with await Store.open(tmp_path / "kestrel.db") as store:
            return await store.active_trades(), await store.count_signals()

    assert asyncio.run(trades()) == ([], 0)


def test_plan_of_a_post_that_is_not_a_signal(run):
    code, output = run("plan", SAMPLES / "real" / "promo_whales.txt")
    assert code == 0
    assert output.startswith("Not a signal:")


def test_plan_of_a_pair_bitunix_does_not_list(run, tmp_path):
    post = tmp_path / "post.txt"
    post.write_text("Zzzq/usdt\nLong position\nTp 2\nSl 1\n", encoding="utf-8")
    code, output = run("plan", post)
    assert code == 0
    assert "No plan" in output
    assert "ZZZQUSDT is not tradable on Bitunix: it is not listed there." in output
    assert "Nothing was placed" not in output


def test_plan_says_so_when_bitunix_cannot_be_reached(run, bitunix):
    bitunix.failures = [httpx.ConnectError("[Errno 11001] getaddrinfo failed")] * 3
    code, output = run("plan", AKE)
    assert code == 1
    assert "Bitunix could not be reached" in output
    assert "DNS problem" in output and "README.md" in output


def test_plan_rejects_a_bad_time_and_a_time_without_a_price(run):
    code, output = run("plan", AKE, "--at", "yesterday morning")
    assert code == 1 and "is not a time" in output
    code, output = run("plan", AKE, "--at", "2026-11-13 08:15")     # the fake has no candle for it
    assert code == 1 and "Bitunix has no price for AKEUSDT at 2026-11-13 08:15" in output


@pytest.mark.parametrize("option", ["--price", "--amount"])
@pytest.mark.parametrize("value", ["cheap", "0", "-3"])
def test_plan_rejects_bad_numbers(run, option, value):
    code, output = run("plan", AKE, option, value)
    assert code == 1 and "must be numbers above zero" in output


def test_late_needs_a_time(run):
    with pytest.raises(SystemExit):
        run("plan", AKE, "--late")


# --------------------------------------------------------------------------
# check
# --------------------------------------------------------------------------

def test_check_reports_bitunix_and_the_settings(run):
    code, output = run("check")
    assert code == 0
    assert "No clashes between the settings." in output
    assert "reachable, 6 USDT pairs listed" in output          # the six recorded in the fixtures
    assert "schema version 8" in output
    assert "Listener: off, it needs TG_API_ID, TG_API_HASH, CHANNEL in .env" in output
    assert "Control bot: cannot start yet, needs TG_BOT_TOKEN and OWNER_ID" in output


def test_check_reports_a_setting_clash(run, tmp_path):
    async def clash():
        async with await Store.open(tmp_path / "kestrel.db") as store:
            await store.set_setting("PCT_BASIS", "price")

    asyncio.run(clash())
    code, output = run("check")
    assert code == 0
    assert "Problem: DEFAULT_SL_PCT (20%) is too wide at 5x" in output


def test_check_fails_when_bitunix_cannot_be_reached(run, bitunix):
    bitunix.failures = [503] * 3
    code, output = run("check")
    assert code == 1
    assert "Bitunix could not be reached" in output


def test_check_says_when_the_control_bot_has_what_it_needs(run, monkeypatch):
    monkeypatch.setattr(cli, "load_secrets", lambda: Secrets(tg_bot_token="123456:TEST", owner_id=42))
    code, output = run("check")
    assert code == 0 and "Control bot: has what it needs" in output
    assert "123456" not in output                      # names and states only, never a value


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------

class CtrlCTelegram(FakeTelegram):
    """Lets the bot start, then presses Ctrl+C the first time it looks for new messages."""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetUpdates):
            if self.failures:
                raise self.failures.pop(0)
            signal.raise_signal(signal.SIGINT)     # what the keyboard's Ctrl+C sends
            await asyncio.sleep(60)                # a long poll with no news, until the bot is stopped
            return []
        return await super().make_request(bot, method, timeout)


@pytest.fixture
def telegram(monkeypatch):
    fake = CtrlCTelegram()
    monkeypatch.setattr(cli, "open_telegram", lambda: fake)
    monkeypatch.setattr(cli, "load_secrets", lambda: Secrets(tg_bot_token="123456:TEST", owner_id=42))
    return fake


def test_run_starts_the_bot_and_stops_cleanly_on_ctrl_c(run, telegram):
    code, output = run("run")
    assert code == 0
    assert "Kestrel is running in paper mode. Press Ctrl+C to stop." in output
    assert "Kestrel stopped." in output
    assert telegram.texts[0].startswith("<b>Kestrel started in PAPER mode.</b>")
    assert telegram.messages[telegram.sent[0]]["buttons"] == []
    assert [call.chat_id for call in telegram.calls if isinstance(call, SendMessage)] == [42]   # the owner only


def test_run_starts_even_when_bitunix_cannot_be_reached(run, telegram, bitunix):
    bitunix.failures = [503] * 3
    code, output = run("run")
    assert code == 0
    assert "Bitunix could not be reached" in output and "Starting anyway." in output
    assert telegram.texts[0].startswith("<b>Kestrel started in PAPER mode.</b>")


def test_run_with_the_bitunix_keys_still_starts_in_paper_mode(run, telegram, monkeypatch, exchange):
    keys = dict(bitunix_api_key=FakeExchange.API_KEY, bitunix_secret_key=FakeExchange.SECRET)
    monkeypatch.setattr(cli, "load_secrets",
                        lambda: Secrets(tg_bot_token="123456:TEST", owner_id=42, live_enabled=True, **keys))
    monkeypatch.setattr(cli, "open_bitunix",
                        lambda secrets: BitunixClient(FakeExchange.API_KEY, FakeExchange.SECRET, client=exchange.client()))
    code, output = run("run")
    assert code == 0
    assert ("Live trading: keys set, LIVE_ENABLED=true. Live mode starts only with /live confirm in the bot."
            in output)
    assert telegram.texts[0].startswith("<b>Kestrel started in PAPER mode.</b>")
    assert [path for method, path, _ in exchange.requests if method == "POST"] == []   # nothing was placed


# --------------------------------------------------------------------------
# bitunix
# --------------------------------------------------------------------------

@pytest.fixture
def keys(monkeypatch, exchange):
    """Both Bitunix keys in .env, and Bitunix's signed half played by FakeExchange."""
    monkeypatch.setattr(cli, "load_secrets", lambda: Secrets(
        bitunix_api_key=FakeExchange.API_KEY, bitunix_secret_key=FakeExchange.SECRET))
    monkeypatch.setattr(cli, "open_bitunix",
                        lambda secrets: BitunixClient(FakeExchange.API_KEY, FakeExchange.SECRET, client=exchange.client()))
    return exchange


def test_bitunix_check_needs_both_keys(run):
    code, output = run("bitunix")
    assert code == 1
    assert "BITUNIX_API_KEY empty" in lines(output) and "BITUNIX_SECRET_KEY empty" in lines(output)
    assert "Both keys are needed in .env." in output


def test_bitunix_check_reads_the_account_and_never_shows_the_keys(run, keys):
    code, output = run("bitunix")
    assert code == 0
    shown = lines(output)
    assert "BITUNIX_API_KEY set" in shown and "LIVE_ENABLED false" in shown
    assert "Public API: reachable, 6 pairs listed" in output
    assert "Signed request: the key works from here" in output
    assert "Futures account 50 USDT free, 0 USDT in orders, 0 USDT in positions" in shown
    assert "Position mode one-way" in shown and "Open positions none" in shown
    assert "LIVE_ENABLED is false, so the bot cannot trade live yet." in output
    assert FakeExchange.API_KEY not in output and FakeExchange.SECRET not in output
    assert [method for method, _, _ in keys.requests] == ["GET", "GET"]   # reads only: nothing is placed


def test_bitunix_check_explains_an_ip_that_is_not_on_the_list(run, keys):
    keys.refuse["/api/v1/futures/account"] = (10004, "The current ip is not in the apikey ip whitelist")
    code, output = run("bitunix")
    assert code == 1
    assert "this server's IP address is not on the API key's IP list on Bitunix" in output
    assert "add this server's public IP address to the key's IP list" in output


def test_run_needs_the_bot_token_and_the_owner_id(run):
    code, output = run("run")                          # the fixture's .env is empty
    assert code == cli.FIX_FIRST                       # the server's service does not restart after this
    assert "Cannot start: Missing in .env: TG_BOT_TOKEN, OWNER_ID" in output


def test_run_explains_a_token_that_is_not_one(run, telegram, monkeypatch):
    monkeypatch.setattr(cli, "load_secrets", lambda: Secrets(tg_bot_token="not a token", owner_id=42))
    code, output = run("run")
    assert code == cli.FIX_FIRST
    assert "TG_BOT_TOKEN in .env does not look like a bot token." in output
    assert "not a token" not in output                 # the value itself is never printed


def test_run_explains_a_token_telegram_refuses(run, telegram):
    telegram.failures = [TelegramUnauthorizedError(method=GetUpdates(), message="Unauthorized")]
    code, output = run("run")                          # the very first call to Telegram is refused
    assert code == cli.FIX_FIRST and "Telegram refused TG_BOT_TOKEN." in output
    assert "Kestrel stopped." not in output


class UnreachableTelegram(CtrlCTelegram):
    """Telegram cannot be reached at all: the bot's first call fails."""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, DeleteWebhook):
            raise TelegramNetworkError(method=method, message="Cannot connect to host api.telegram.org")
        return await super().make_request(bot, method, timeout)


def test_run_ends_with_1_when_telegram_cannot_be_reached(run, telegram, monkeypatch):
    monkeypatch.setattr(cli, "open_telegram", lambda: UnreachableTelegram())
    code, output = run("run")
    assert code == 1                                   # worth another try: the service restarts the bot
    assert "Telegram could not be reached" in output


class StopTelegram(CtrlCTelegram):
    """Lets the bot start, then stops it the way systemd does: with SIGTERM."""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetUpdates):
            signal.raise_signal(signal.SIGTERM)
            await asyncio.sleep(60)
            return []
        return await super().make_request(bot, method, timeout)


@pytest.mark.skipif(os.name != "posix", reason="SIGTERM ends a Windows process at once; this is for the server")
def test_run_stops_cleanly_when_systemd_stops_it(run, telegram, monkeypatch):
    monkeypatch.setattr(cli, "open_telegram", lambda: StopTelegram())
    code, output = run("run")
    assert code == 0
    assert "Kestrel stopped." in output


# --------------------------------------------------------------------------
# backup
# --------------------------------------------------------------------------

def make_database(path, signals=2):
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("CREATE TABLE signals (id INTEGER PRIMARY KEY)")
        db.executemany("INSERT INTO signals VALUES (?)", [(n,) for n in range(signals)])
        db.execute("PRAGMA user_version = 6")
    db.close()


def test_backup_copies_the_database_into_backups(run, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "backups")
    make_database(config.DB_FILE)
    code, output = run("backup")
    assert code == 0
    [copy] = (tmp_path / "backups").glob("kestrel-*.db")
    assert f"Backup made: {copy}" in output
    assert "schema version 6, 2 signals saved" in output
    with sqlite3.connect(copy) as db:
        assert db.execute("SELECT COUNT(*) FROM signals").fetchone() == (2,)
    db.close()


def test_backup_holds_what_the_running_bot_has_not_written_back_yet(run, tmp_path):
    make_database(config.DB_FILE)
    bot = sqlite3.connect(config.DB_FILE)               # the running bot, its last save still in the -wal file
    bot.execute("PRAGMA wal_autocheckpoint = 0")
    bot.execute("INSERT INTO signals VALUES (99)")
    bot.commit()
    try:
        code, output = run("backup", tmp_path / "copy.db")
    finally:
        bot.close()
    assert code == 0 and "3 signals saved" in output


def test_backup_never_overwrites_a_file(run, tmp_path):
    make_database(config.DB_FILE)
    (tmp_path / "copy.db").write_text("an older backup")
    code, output = run("backup", tmp_path / "copy.db")
    assert code == 1 and "No backup made:" in output and "already exists" in output
    assert (tmp_path / "copy.db").read_text() == "an older backup"


def test_backup_without_a_database(run, tmp_path):
    code, output = run("backup", tmp_path / "copy.db")
    assert code == 1 and "No backup made: there is no database at" in output
    assert not (tmp_path / "copy.db").exists()
    assert not config.DB_FILE.exists()                  # read-only: it does not create one either


# --------------------------------------------------------------------------
# The listener: run, login and check
# --------------------------------------------------------------------------

LISTENER_SECRETS = Secrets(tg_api_id=12345, tg_api_hash="0" * 32, channel="wilsonspace",
                           tg_bot_token="123456:TEST", owner_id=42)


class LoginClient(FakeClient):
    """FakeClient, plus what `login` uses: start() runs the questions, get_me() says who logged in."""

    def __init__(self, *args, refuse=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.refuse = refuse
        self.answers = {}

    async def start(self, *, phone, code_callback, password):
        self.answers["phone"] = phone()
        if self.refuse:
            raise self.refuse
        self.answers["code"] = code_callback()
        self.authorized = True

    async def get_me(self):
        return User(id=7, is_self=True, first_name="Tester", username="tester")


@pytest.fixture
def listener_client(run, monkeypatch, tmp_path):
    """The listener's .env values filled in, a saved login, and a fake Telegram behind it."""
    session = tmp_path / "kestrel_listener.session"
    session.write_text("login")
    monkeypatch.setattr(config, "SESSION_FILE", session)
    monkeypatch.setattr(cli, "load_secrets", lambda: LISTENER_SECRETS)
    client = LoginClient()
    monkeypatch.setattr(cli, "open_listener_client", lambda secrets: client)
    return client


def test_check_reports_a_listener_that_works(run, listener_client):
    code, output = run("check")
    assert code == 0
    assert "Listener: logged in, channel WILSON SPACE (joined)" in output
    assert "wilsonspace" not in output and "12345" not in output        # values are never printed


def test_check_fails_when_the_saved_login_no_longer_works(run, listener_client):
    listener_client.authorized = False
    code, output = run("check")
    assert code == 1 and "Listener: the saved login no longer works. Run: python -m kestrel login" in output


def test_check_says_when_the_account_has_not_joined_the_channel(run, listener_client):
    listener_client.entity = channel_entity(left=True)
    code, output = run("check")
    assert code == 1 and "(not joined yet: join it with that account)" in output


def test_check_says_how_to_log_the_listener_in(run, listener_client, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SESSION_FILE", tmp_path / "none.session")
    code, output = run("check")
    assert code == 0
    assert "Listener: off, its account is not logged in yet. Run: python -m kestrel login" in output


def test_login_asks_the_questions_and_names_the_account_and_the_channel(run, listener_client, monkeypatch):
    answers = iter(["123456:ABC-a-bot-token", "+2348000000000", "12345"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    code, output = run("login")
    assert code == 0
    assert "That looks like a bot token." in output                    # asked again for a phone number
    assert listener_client.answers == {"phone": "+2348000000000", "code": "12345"}
    assert "Logged in as Tester (@tester)." in output
    assert "The channel is WILSON SPACE." in output
    assert "Two-Step Verification" in output and "Next: python -m kestrel run" in output
    assert listener_client.is_connected() is False                      # it hung up when done


def test_login_says_when_the_account_has_not_joined_the_channel(run, listener_client, monkeypatch):
    listener_client.entity = channel_entity(left=True)
    monkeypatch.setattr("builtins.input", lambda prompt: "+2348000000000")
    code, output = run("login")
    assert code == 0 and "This account has not joined it yet." in output


def test_login_explains_a_refusal(run, listener_client, monkeypatch):
    listener_client.refuse = telegram_errors.PhoneNumberInvalidError(request=None)
    monkeypatch.setattr("builtins.input", lambda prompt: "+1")
    code, output = run("login")
    assert code == 1 and "Telegram refused the login" in output


def test_login_needs_the_api_id_and_hash(run):
    code, output = run("login")
    assert code == 1
    assert "Cannot log in: Missing in .env: TG_API_ID, TG_API_HASH" in output


class CtrlCWhenWatching(CtrlCTelegram):
    """Presses Ctrl+C only once the listener has said that it is watching the channel."""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetUpdates):
            for _ in range(300):
                if any("Watching" in text for text in self.texts):
                    break
                await asyncio.sleep(0.01)
        return await super().make_request(bot, method, timeout)


def test_run_reads_the_channel_once_the_bot_is_up(run, listener_client, monkeypatch):
    telegram = CtrlCWhenWatching()
    monkeypatch.setattr(cli, "open_telegram", lambda: telegram)
    code, output = run("run")
    assert code == 0
    assert "The listener will read the channel once the control bot is up." in output
    assert telegram.texts[0].startswith("<b>Kestrel started in PAPER mode.</b>")   # the hello comes first
    assert telegram.texts[1] == "👂 Watching WILSON SPACE."
    assert listener_client.is_connected() is False                                # hung up on the way out
    assert "Kestrel stopped." in output


def test_run_says_why_the_channel_is_not_read(run, telegram):
    code, output = run("run")
    assert code == 0
    assert "The channel is not being read: it needs TG_API_ID, TG_API_HASH, CHANNEL in .env" in output
