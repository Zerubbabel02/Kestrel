"""The real channel posts, taken all the way from text to trade plan.

tests/test_real_posts.py checks what the parser reads out of each post. This
file checks what the risk engine then does with it, using the pair rules and
position tiers recorded from Bitunix on 2026-11-14 (tests/fixtures/bitunix/).

The posts do not say what the market price was when they went out, and a
plan depends on it. PRICES says which price each post is checked at and
where that price comes from. The two ETH prices are real: what Bitunix
showed in the minute the post went out. The post times of the other four
are not known yet. When they are, put the real prices here; this command
prints the price for a time:

    python -m kestrel plan tests/samples/real/signal_eth_20x.txt --at "2026-11-10 05:12"

Besides the fixed prices, every post is also run across a wide band of
prices and several settings, and each plan must keep the promises listed in
`assert_plan_is_sound`.
"""

from decimal import Decimal as D

import pytest

from kestrel.market import Market
from kestrel.models import Severity, Source
from kestrel.parser import parse_post
from kestrel.risk import Account, assess, distance_to_pct, liquidation_price, side

from conftest import SAMPLES, settings_with
from test_real_posts import EXPECTED as PARSED

SIGNAL, DEFAULT, CAPPED = Source.SIGNAL, Source.DEFAULT, Source.CAPPED
RICH = Account(free_balance=D("100000"))

# The market price each post is checked at.
PRICES = {
    # From the brief: this SL is "24% below entry" and this TP "about 150 times the entry price".
    "signal_ake.txt": D("0.00263"),
    # The price Bitunix showed when the fixtures were recorded.
    "signal_home.txt": D("0.005078"),
    "signal_ta.txt": D("0.11577"),
    "signal_ain_no_direction.txt": D("0.11244"),
    # Real. Posted 2026-11-10 05:12 Lagos time. Bitunix's candle for that minute opened here.
    "signal_eth_20x.txt": D("2113.49"),
    # Real. Posted 2026-11-10 17:22 Lagos time, after the earlier call had hit its SL at 2070.
    "signal_eth_30x_pair_in_sentence.txt": D("2028.61"),
}

# What the plan must be at that price, with the brief's placeholder settings
# (5 USDT, MAX_LEVERAGE 5, default SL 20% and TP 40% of the amount, MAX_TP_PCT 300).
# Each row: leverage and its source, SL and its source, TP and its source, quantity.
EXPECTED = {
    # SL 24% away is past liquidation (18.8% at 5x). TP is 150 times the price. Both replaced.
    "signal_ake.txt": (5, SIGNAL, "0.002525", DEFAULT, "0.00284", DEFAULT, "9505"),
    # SL 7.4% away is fine. TP is 98 times the price.
    "signal_home.txt": (5, CAPPED, "0.0047", SIGNAL, "0.005484", DEFAULT, "4923"),
    # SL 20.5% away is past liquidation. TP is 4.3 times the price.
    "signal_ta.txt": (5, CAPPED, "0.11114", DEFAULT, "0.12503", DEFAULT, "215"),
    # SL 26% away is past liquidation. TP is 4.4 times the price.
    "signal_ain_no_direction.txt": (5, CAPPED, "0.10795", DEFAULT, "0.12143", DEFAULT, "222"),
    # The two ETH posts are the only ones whose own SL and TP both survive.
    # SL 2.1% away, TP 8.8% away (a 44% gain on the amount at 5x).
    "signal_eth_20x.txt": (5, CAPPED, "2070", SIGNAL, "2300", SIGNAL, "0.011"),
    # SL 4.9% away, TP 13.4% away (a 67% gain on the amount at 5x).
    "signal_eth_30x_pair_in_sentence.txt": (5, CAPPED, "1930", SIGNAL, "2300", SIGNAL, "0.012"),
}


def real_signal(name):
    return parse_post((SAMPLES / "real" / name).read_text(encoding="utf-8")).signal


def refusals(findings):
    return [f.code for f in findings if f.severity is Severity.REFUSE]


def replaced(plan):
    return {change.field for change in plan.changes}


# Real signals whose pair was not in the recording of 2026-11-14, so there are no rules or tiers to plan with.
# Record the pair's tiers_*.json and its trading_pairs.json row, then move the post into PRICES and EXPECTED.
NOT_RECORDED = {
    "signal_jct_no_pair_no_direction.txt",   # JCTUSDT, posted 2026-11-16 08:29 Lagos time
}


def test_every_real_signal_is_checked_here():
    signals = {name for name, signal in PARSED.items() if signal is not None}
    assert set(EXPECTED) == signals - NOT_RECORDED == set(PRICES)
    assert NOT_RECORDED <= signals


@pytest.mark.parametrize("name", sorted(EXPECTED))
async def test_real_post_becomes_this_plan(name, bitunix):
    leverage, leverage_from, sl, sl_from, tp, tp_from, quantity = EXPECTED[name]
    async with Market(bitunix.client()) as market:
        result = await assess(real_signal(name), settings=settings_with(), market=market,
                              account=RICH, price=PRICES[name])
    plan = result.plan
    assert (plan.leverage, plan.sources["leverage"]) == (leverage, leverage_from)
    assert (plan.stop_loss, plan.sources["sl"]) == (D(sl), sl_from)
    assert (plan.take_profit, plan.sources["tp"]) == (D(tp), tp_from)
    assert plan.quantity == D(quantity)
    assert plan.amount == D("5") and plan.margin <= D("5")
    assert result.blocking() == []          # every one of them could be approved


async def test_what_the_placeholder_settings_replace(bitunix):
    """The overall picture, so a change in it does not go unnoticed."""
    changed = {}
    async with Market(bitunix.client()) as market:
        for name in EXPECTED:
            result = await assess(real_signal(name), settings=settings_with(), market=market,
                                  account=RICH, price=PRICES[name])
            changed[name.removeprefix("signal_").removesuffix(".txt")] = replaced(result.plan)

    assert changed == {
        "ake": {"sl", "tp"},
        "home": {"leverage", "tp"},
        "ta": {"leverage", "sl", "tp"},
        "ain_no_direction": {"leverage", "sl", "tp"},
        "eth_20x": {"leverage"},
        "eth_30x_pair_in_sentence": {"leverage"},
    }


async def test_every_replacement_carries_the_original_and_a_reason(bitunix):
    async with Market(bitunix.client()) as market:
        for name in EXPECTED:
            signal = real_signal(name)
            result = await assess(signal, settings=settings_with(), market=market,
                                  account=RICH, price=PRICES[name])
            originals = {"leverage": signal.leverage, "sl": signal.stop_loss, "tp": signal.take_profits[0]}
            for change in result.plan.changes:
                assert change.original == originals[change.field]
                assert change.reason


async def test_at_the_signals_own_leverage(bitunix):
    """Without the MAX_LEVERAGE cap: which of the provider's stop losses could even work?"""
    kept_sl = {}
    async with Market(bitunix.client()) as market:
        for name in EXPECTED:
            signal = real_signal(name)
            result = await assess(signal, settings=settings_with(MAX_LEVERAGE=50), market=market,
                                  account=RICH, price=PRICES[name])
            assert result.plan.leverage == signal.leverage
            kept_sl[name.removeprefix("signal_").removesuffix(".txt")] = result.plan.sources["sl"] is SIGNAL

    assert kept_sl == {
        "ake": False,                        # 5x: SL 24% away, liquidation 18.8%
        "home": True,                        # 7x: SL 7.4% away, liquidation 13%
        "ta": False,                         # 6x: SL 20.5% away, liquidation 15.4%
        "ain_no_direction": False,           # 7x: SL 26% away, liquidation 13%
        "eth_20x": True,                     # 20x: SL 2.1% away, liquidation 4.7%
        "eth_30x_pair_in_sentence": False,   # 30x: SL 4.9% away, liquidation 3.0%. Liquidated before its own stop.
    }


@pytest.mark.parametrize("name", ["signal_eth_20x.txt", "signal_eth_30x_pair_in_sentence.txt"])
async def test_an_eth_post_found_late_is_refused_once_its_stop_was_hit(name, bitunix):
    # ETH stood at 1929.2 when the fixtures were recorded: below both posts' stop losses.
    async with Market(bitunix.client()) as market:
        result = await assess(real_signal(name), settings=settings_with(), market=market,
                              account=RICH, reference=PRICES[name])
    assert result.price == D("1929.2")
    assert refusals(result.blocking(confirmed=True)) == ["stopped_out"]


async def test_the_ake_post_found_a_day_late_trips_the_slippage_guard(bitunix):
    # AKE went from 0.00263 to 0.012937 in the day before the fixtures were recorded.
    async with Market(bitunix.client()) as market:
        result = await assess(real_signal("signal_ake.txt"), settings=settings_with(), market=market,
                              account=RICH, reference=PRICES["signal_ake.txt"])
    assert result.moved_pct > 390
    assert [f.code for f in result.blocking()] == ["slippage"]
    assert [f.code for f in result.blocking(auto=True)] == ["slippage"]   # auto mode skips it
    assert result.blocking(confirmed=True) == []                          # the owner may still insist
    assert result.plan.sources["sl"] is DEFAULT and result.plan.sources["tp"] is DEFAULT


# --------------------------------------------------------------------------
# The promises every plan keeps, whatever the price
# --------------------------------------------------------------------------

FACTORS = ["0.25", "0.5", "0.8", "0.95", "1", "1.05", "1.25", "2", "5"]
SETTINGS = {
    "placeholders": {},
    "no leverage cap": {"MAX_LEVERAGE": 50},
    "price basis": {"PCT_BASIS": "price"},
    "big amount": {"DEFAULT_AMOUNT_USDT": D("400")},
    "tiny amount": {"DEFAULT_AMOUNT_USDT": D("0.5")},
    "no buffer, last TP": {"LIQ_BUFFER_PCT": D("0"), "TP_PICK": "last"},
    "no TP limit": {"MAX_TP_PCT": D("0")},
}


def assert_plan_is_sound(plan, signal, rules, settings):
    sign = side(plan.direction)
    entry = plan.entry_price

    # Leverage never above the cap or the pair's maximum.
    assert plan.leverage <= min(settings["MAX_LEVERAGE"], rules.max_leverage)

    # The stop loss is on the losing side and before liquidation, with the buffer to spare.
    sl_distance = (entry - plan.stop_loss) * sign / entry
    liquidation = liquidation_price(entry, plan.leverage, plan.mmr, plan.direction)
    liq_distance = (entry - liquidation) * sign / entry
    assert sl_distance > 0
    assert sl_distance <= liq_distance * (1 - settings["LIQ_BUFFER_PCT"] / 100)

    # The take profit is on the winning side and within MAX_TP_PCT (unless that rule is off).
    tp_distance = (plan.take_profit - entry) * sign / entry
    assert tp_distance > 0
    if settings["MAX_TP_PCT"] > 0:
        assert distance_to_pct(tp_distance, plan.leverage, settings["PCT_BASIS"]) <= settings["MAX_TP_PCT"]

    # Prices and the quantity sit on the pair's steps.
    assert plan.stop_loss % rules.price_step == 0
    assert plan.take_profit % rules.price_step == 0
    assert plan.quantity % rules.qty_step == 0

    # The margin tied up never exceeds the amount, and a stop-out never costs more than the margin.
    assert plan.margin <= plan.amount
    if plan.quantity > 0 and plan.leverage <= 20:
        assert plan.loss_at_sl < plan.margin

    # Too small an order is refused, never rounded up.
    too_small = plan.quantity < rules.min_qty
    assert too_small == ("min_qty" in refusals(plan.findings))

    # A value that was given but not used is explained.
    explained = replaced(plan)
    if signal.stop_loss is not None and plan.sources["sl"] is not SIGNAL:
        assert "sl" in explained
    if plan.sources["tp"] is not SIGNAL:
        assert "tp" in explained
    if plan.leverage != signal.leverage:
        assert "leverage" in explained and plan.sources["leverage"] is CAPPED


@pytest.mark.parametrize("variant", sorted(SETTINGS))
@pytest.mark.parametrize("name", sorted(EXPECTED))
async def test_every_plan_is_sound_across_prices_and_settings(name, variant, bitunix):
    signal = real_signal(name)
    settings = settings_with(**SETTINGS[variant])
    async with Market(bitunix.client()) as market:
        rules = await market.rules(signal.pair)
        for factor in FACTORS:
            price = PRICES[name] * D(factor)
            for reference in (None, PRICES[name]):
                result = await assess(signal, settings=settings, market=market, account=RICH,
                                      price=price, reference=reference)
                assert_plan_is_sound(result.plan, signal, rules, settings)
