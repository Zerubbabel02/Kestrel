"""Command-line tests: `plan` and `check`, with Bitunix played by FakeBitunix."""

import asyncio
from datetime import datetime, timezone

import httpx
import pytest

import kestrel.main as cli
from kestrel import config
from kestrel.config import Secrets
from kestrel.market import Market
from kestrel.store import Store

from conftest import SAMPLES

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
    assert "schema version 3" in output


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
