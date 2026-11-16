"""Risk engine tests: the plan arithmetic, the fallbacks and the guards.

Most tests use a made-up pair priced at exactly 1 USDT, so the numbers can be
checked in the head: at 5x, 5 USDT buys 25 coins, and a 4% move is 0.04.
"""

from dataclasses import replace
from decimal import Decimal as D

import pytest

from kestrel.market import Market
from kestrel.models import (
    Direction,
    Edits,
    EntryKind,
    PairRules,
    Severity,
    Signal,
    Source,
    Tier,
)
from kestrel.risk import (
    Account,
    assess,
    blocking,
    build_plan,
    check_edits,
    check_guards,
    check_settings,
    distance_to_pct,
    liquidation_price,
    moved_pct,
    pct_to_distance,
    round_down,
    round_up,
    tier_for,
)

from conftest import settings_with

LONG, SHORT = Direction.LONG, Direction.SHORT

RULES = PairRules(
    symbol="TESTUSDT", base="TEST",
    min_qty=D("1"), qty_step=D("1"), price_step=D("0.0001"),
    max_leverage=50, min_leverage=1,
    max_market_qty=D("1000000"), max_limit_qty=D("5000000"),
    status="OPEN", api_supported=True,
)
# The same shape as a small coin on Bitunix: 1.5% maintenance margin in the first tier.
TIERS = (
    Tier(start=D("0"), end=D("10000"), leverage=50, mmr=D("0.015")),
    Tier(start=D("10000"), end=D("20000"), leverage=25, mmr=D("0.02")),
)
NO_FEE = {"PAPER_TAKER_FEE": D("0")}
RICH = Account(free_balance=D("1000"))


def signal(direction=LONG, **values) -> Signal:
    return Signal("TESTUSDT", direction, **values)


def plan(sig=None, price="1", rules=RULES, tiers=TIERS, edits=Edits(), reference=None,
         manual=False, night=False, **settings):
    return build_plan(
        sig or signal(), settings_with(**settings), rules, tiers, D(price),
        edits=edits, reference=None if reference is None else D(reference), manual=manual, night=night,
    )


def codes(findings, severity=None):
    return [f.code for f in findings if severity is None or f.severity is severity]


def change(plan_, field):
    found = [c for c in plan_.changes if c.field == field]
    return found[0] if found else None


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def test_rounding_to_a_step():
    assert round_down(D("83.33"), D("1")) == D("83")
    assert round_down(D("0.012957"), D("0.001")) == D("0.012")
    assert round_down(D("7"), D("1")) == D("7")
    assert round_up(D("0.0025248"), D("0.000001")) == D("0.002525")
    assert round_up(D("7"), D("1")) == D("7")


def test_percentages_on_the_two_bases():
    # The brief's example: 20% of the trade amount at 5x is a 4% price move.
    assert pct_to_distance(D("20"), 5, "margin") == D("0.04")
    assert pct_to_distance(D("20"), 5, "price") == D("0.2")
    assert distance_to_pct(D("0.04"), 5, "margin") == D("20")
    assert distance_to_pct(D("0.04"), 5, "price") == D("4")


def test_liquidation_price_estimate():
    # 5x long, 1.5% maintenance margin: liquidated about 18.8% below the entry.
    assert liquidation_price(D("1"), 5, D("0.015"), LONG).quantize(D("0.0001")) == D("0.8122")
    # The short is the mirror image, a little nearer.
    assert liquidation_price(D("1"), 5, D("0.015"), SHORT).quantize(D("0.0001")) == D("1.1823")
    # More leverage, less room.
    assert liquidation_price(D("1"), 20, D("0.003"), LONG).quantize(D("0.0001")) == D("0.9529")
    # Without leverage a long cannot be liquidated above zero.
    assert liquidation_price(D("1"), 1, D("0.015"), LONG) == 0


def test_tier_for_picks_by_position_size():
    assert tier_for(TIERS, D("25")).mmr == D("0.015")
    assert tier_for(TIERS, D("10000")).mmr == D("0.015")
    assert tier_for(TIERS, D("10001")).mmr == D("0.02")
    assert tier_for(TIERS, D("999999")).mmr == D("0.02")   # past the last tier: the last tier
    with pytest.raises(ValueError):
        tier_for((), D("25"))


def test_moved_pct_is_positive_when_the_price_ran_ahead():
    assert moved_pct(LONG, D("100"), D("103")) == D("3")
    assert moved_pct(LONG, D("100"), D("98")) == D("-2")
    assert moved_pct(SHORT, D("100"), D("97")) == D("3")
    assert moved_pct(SHORT, D("100"), D("102")) == D("-2")


# --------------------------------------------------------------------------
# The brief's worked example (section 6)
# --------------------------------------------------------------------------

def test_the_brief_example_10_usdt_at_5x():
    # "amount 10 USDT at 5x is a 50 USDT position. SL 20% means losing 2 USDT,
    #  which is a 4% price move against the entry. TP 40% means gaining 4 USDT,
    #  a price move of 8%."
    p = plan(signal(leverage=5), DEFAULT_AMOUNT_USDT=D("10"), **NO_FEE)
    assert p.notional == D("50")
    assert p.quantity == D("50")
    assert p.stop_loss == D("0.96")
    assert p.take_profit == D("1.08")
    assert p.loss_at_sl == D("2")
    assert p.gain_at_tp == D("4")
    assert p.sources == {
        "amount": Source.DEFAULT, "leverage": Source.SIGNAL, "entry": Source.DEFAULT,
        "sl": Source.DEFAULT, "tp": Source.DEFAULT,
    }
    assert p.changes == () and p.findings == ()


def test_the_same_example_short():
    p = plan(signal(SHORT, leverage=5), DEFAULT_AMOUNT_USDT=D("10"), **NO_FEE)
    assert p.stop_loss == D("1.04")
    assert p.take_profit == D("0.92")
    assert p.loss_at_sl == D("2")
    assert p.gain_at_tp == D("4")


def test_fees_are_charged_both_ways():
    p = plan(signal(leverage=5), DEFAULT_AMOUNT_USDT=D("10"))   # fee 0.06% a side
    assert p.fees == D("0.06")                       # 50 x 0.0006, twice
    assert p.loss_at_sl == D("2.0588")               # 2 + 0.03 in + 0.0288 out at 0.96
    assert p.gain_at_tp == D("3.9376")               # 4 - 0.03 in - 0.0324 out at 1.08


def test_price_basis_uses_plain_price_percentages():
    p = plan(signal(leverage=5), PCT_BASIS="price", DEFAULT_SL_PCT=D("10"), DEFAULT_TP_PCT=D("20"))
    assert p.stop_loss == D("0.9")
    assert p.take_profit == D("1.2")


# --------------------------------------------------------------------------
# Amount
# --------------------------------------------------------------------------

def test_amount_comes_from_the_default():
    p = plan()
    assert p.amount == D("5") and p.sources["amount"] is Source.DEFAULT


def test_a_channel_post_can_never_set_the_amount():
    p = plan(signal(amount=D("500")))
    assert p.amount == D("5") and p.sources["amount"] is Source.DEFAULT


def test_a_manual_trade_may_state_its_amount():
    p = plan(signal(amount=D("12")), manual=True)
    assert p.amount == D("12") and p.sources["amount"] is Source.SIGNAL


def test_night_uses_the_night_amount():
    p = plan(night=True, NIGHT_AMOUNT_USDT=D("3"))
    assert p.amount == D("3") and p.sources["amount"] is Source.DEFAULT


def test_an_edited_amount_wins():
    p = plan(signal(amount=D("12")), manual=True, night=True, edits=Edits(amount=D("7")))
    assert p.amount == D("7") and p.sources["amount"] is Source.EDITED


# --------------------------------------------------------------------------
# Leverage
# --------------------------------------------------------------------------

def test_signal_leverage_within_the_cap_is_used():
    p = plan(signal(leverage=3))
    assert p.leverage == 3 and p.sources["leverage"] is Source.SIGNAL and change(p, "leverage") is None


def test_signal_leverage_above_the_cap_is_cut_and_flagged():
    p = plan(signal(leverage=20))
    assert p.leverage == 5
    assert p.sources["leverage"] is Source.CAPPED
    cut = change(p, "leverage")
    assert (cut.original, cut.used) == (20, 5)
    assert "MAX_LEVERAGE" in cut.reason


def test_the_pair_maximum_also_caps():
    p = plan(signal(leverage=75), MAX_LEVERAGE=100)
    assert p.leverage == 50
    assert "Bitunix allows at most 50x" in change(p, "leverage").reason


def test_missing_leverage_gets_the_default():
    p = plan(DEFAULT_LEVERAGE=4)
    assert p.leverage == 4 and p.sources["leverage"] is Source.DEFAULT


def test_a_default_leverage_above_the_cap_is_cut_too():
    p = plan(DEFAULT_LEVERAGE=10)
    assert p.leverage == 5 and p.sources["leverage"] is Source.CAPPED


def test_an_edited_leverage_wins_but_is_still_capped():
    assert plan(signal(leverage=3), edits=Edits(leverage=4)).leverage == 4
    p = plan(signal(leverage=3), edits=Edits(leverage=40))
    assert p.leverage == 5 and change(p, "leverage").original == 40


def test_with_max_leverage_0_the_post_leverage_is_used_up_to_the_pair_maximum():
    p = plan(signal(leverage=40), MAX_LEVERAGE=0)                 # no cap of the owner's
    assert p.leverage == 40 and p.sources["leverage"] is Source.SIGNAL and change(p, "leverage") is None
    p = plan(signal(leverage=75), MAX_LEVERAGE=0)                 # the pair allows 50x
    assert p.leverage == 50 and change(p, "leverage").reason == "Bitunix allows at most 50x on TESTUSDT"
    p = plan(signal(leverage=5), edits=Edits(leverage=45), MAX_LEVERAGE=0)   # a typed leverage too
    assert p.leverage == 45 and p.sources["leverage"] is Source.EDITED


def test_with_max_leverage_0_a_too_wide_default_sl_is_still_pulled_in():
    # 60% of the amount at 45x is a 1.33% move, but liquidation is only about 0.73% away.
    p = plan(signal(leverage=45), MAX_LEVERAGE=0, DEFAULT_SL_PCT=D("60"))
    assert "default_sl_clamped" in codes(p.findings)
    assert p.stop_loss > p.liquidation_price


def test_a_position_too_big_for_its_tier_is_refused():
    small_tiers = (Tier(D("0"), D("100"), 50, D("0.015")), Tier(D("100"), D("1000"), 3, D("0.1")))
    p = plan(signal(leverage=5), tiers=small_tiers, DEFAULT_AMOUNT_USDT=D("50"))   # a 250 USDT position
    assert codes(p.findings, Severity.REFUSE) == ["tier"]


# --------------------------------------------------------------------------
# Stop loss
# --------------------------------------------------------------------------
# At 5x on this pair liquidation is 18.8% below the entry, and the 10% buffer
# leaves 16.9% for a stop loss.

def test_a_sensible_signal_sl_is_kept():
    p = plan(signal(leverage=5, stop_loss=D("0.95")))
    assert p.stop_loss == D("0.95") and p.sources["sl"] is Source.SIGNAL and change(p, "sl") is None


def test_missing_sl_gets_the_default_without_a_change_note():
    p = plan(signal(leverage=5))
    assert p.stop_loss == D("0.96") and p.sources["sl"] is Source.DEFAULT and change(p, "sl") is None


@pytest.mark.parametrize("direction, wrong_sl", [(LONG, "1.05"), (LONG, "1"), (SHORT, "0.95")])
def test_sl_on_the_wrong_side_is_replaced(direction, wrong_sl):
    p = plan(signal(direction, leverage=5, stop_loss=D(wrong_sl)))
    assert p.sources["sl"] is Source.DEFAULT
    assert p.stop_loss == (D("0.96") if direction is LONG else D("1.04"))
    replaced = change(p, "sl")
    assert replaced.original == D(wrong_sl) and "wrong side" in replaced.reason
    assert codes(p.findings, Severity.REFUSE) == []


def test_sl_at_or_beyond_liquidation_is_replaced():
    # The sample signal's problem: its SL is further away than the liquidation price.
    p = plan(signal(leverage=5, stop_loss=D("0.76")))
    assert p.stop_loss == D("0.96") and p.sources["sl"] is Source.DEFAULT
    assert "at or beyond the estimated liquidation price (0.8122)" in change(p, "sl").reason


def test_sl_inside_the_safety_buffer_is_replaced():
    p = plan(signal(leverage=5, stop_loss=D("0.82")))   # 18% away: before liquidation, but only just
    assert p.sources["sl"] is Source.DEFAULT
    assert "safety buffer" in change(p, "sl").reason


def test_the_buffer_can_be_turned_off():
    p = plan(signal(leverage=5, stop_loss=D("0.82")), LIQ_BUFFER_PCT=D("0"))
    assert p.stop_loss == D("0.82") and p.sources["sl"] is Source.SIGNAL


def test_cutting_the_leverage_can_rescue_a_signal_sl():
    # 8% away is past liquidation at 20x (4.5%) but fine at the 5x the bot actually uses.
    p = plan(signal(leverage=20, stop_loss=D("0.92")))
    assert p.leverage == 5 and p.stop_loss == D("0.92") and p.sources["sl"] is Source.SIGNAL
    # Without the cap the same stop loss cannot be used.
    p = plan(signal(leverage=20, stop_loss=D("0.92")), MAX_LEVERAGE=50)
    assert p.leverage == 20 and p.sources["sl"] is Source.DEFAULT


def test_a_default_sl_that_is_too_wide_is_pulled_in():
    # 20% of the price at 5x would sit past liquidation, so it is held at the safe limit.
    p = plan(signal(leverage=5), PCT_BASIS="price")
    assert p.stop_loss == D("0.831")
    assert p.stop_loss > liquidation_price(D("1"), 5, D("0.015"), LONG)
    assert "default_sl_clamped" in codes(p.findings, Severity.NOTE)


def test_an_edited_sl_is_used_and_checked_like_any_other():
    p = plan(signal(leverage=5, stop_loss=D("0.95")), edits=Edits(stop_loss=D("0.97")))
    assert p.stop_loss == D("0.97") and p.sources["sl"] is Source.EDITED
    p = plan(signal(leverage=5), edits=Edits(stop_loss=D("0.5")))
    assert p.sources["sl"] is Source.DEFAULT and change(p, "sl").original == D("0.5")


def test_sl_is_put_on_the_price_step_toward_the_entry():
    p = plan(signal(leverage=5, stop_loss=D("0.95123")))
    assert p.stop_loss == D("0.9513")                     # long: up, toward the entry
    p = plan(signal(SHORT, leverage=5, stop_loss=D("1.04567")))
    assert p.stop_loss == D("1.0456")                     # short: down, toward the entry


# --------------------------------------------------------------------------
# A signal the price has already left behind
# --------------------------------------------------------------------------

def test_price_already_through_the_signal_sl_is_refused():
    # Posted at 1.10 with SL 1.05. The price is now 1.00: the call was stopped out.
    p = plan(signal(leverage=5, stop_loss=D("1.05")), price="1", reference="1.10")
    assert codes(p.findings, Severity.REFUSE) == ["stopped_out"]
    assert "already passed" in change(p, "sl").reason
    assert p.stop_loss == D("0.96")                       # the plan still has numbers to show


def test_without_a_post_price_a_wrong_side_sl_is_only_replaced():
    p = plan(signal(leverage=5, stop_loss=D("1.05")), price="1")
    assert codes(p.findings, Severity.REFUSE) == []


def test_sl_that_never_made_sense_is_replaced_not_refused():
    # Above the price both when posted and now.
    p = plan(signal(leverage=5, stop_loss=D("1.20")), price="1", reference="1.10")
    assert codes(p.findings, Severity.REFUSE) == []
    assert "wrong side" in change(p, "sl").reason


def test_price_already_at_the_signal_tp_needs_a_second_look():
    # Posted at 0.90 with TP 0.95. The price is now 1.00: the target is behind us.
    p = plan(signal(leverage=5, take_profits=(D("0.95"),)), price="1", reference="0.90")
    assert codes(p.findings, Severity.CONFIRM) == ["tp_reached"]
    assert p.take_profit == D("1.08") and "already reached" in change(p, "tp").reason


def test_the_late_post_rules_judge_the_signals_values_not_the_owners():
    # The same two late posts, but the owner typed a stop loss and a take profit on the card.
    own_sl = plan(signal(leverage=5, stop_loss=D("1.05")), price="1", reference="1.10",
                  edits=Edits(stop_loss=D("0.97")))
    assert own_sl.findings == () and own_sl.stop_loss == D("0.97")
    own_tp = plan(signal(leverage=5, take_profits=(D("0.95"),)), price="1", reference="0.90",
                  edits=Edits(take_profit=D("1.2")))
    assert own_tp.findings == () and own_tp.take_profit == D("1.2")


# --------------------------------------------------------------------------
# Take profit
# --------------------------------------------------------------------------

def test_a_reachable_signal_tp_is_kept():
    p = plan(signal(leverage=5, take_profits=(D("1.5"),)))   # 50% of the price, 250% of the amount
    assert p.take_profit == D("1.5") and p.sources["tp"] is Source.SIGNAL


def test_a_tp_beyond_max_tp_pct_is_replaced():
    p = plan(signal(leverage=5, take_profits=(D("1.7"),)))   # 350% of the amount
    assert p.take_profit == D("1.08") and p.sources["tp"] is Source.DEFAULT
    replaced = change(p, "tp")
    assert replaced.original == D("1.7")
    assert replaced.reason == "reaching it would be a 350% gain on the amount, and MAX_TP_PCT allows 300%"


def test_the_sample_signal_tp_of_150_times_the_price_is_replaced():
    p = plan(signal(leverage=5, take_profits=(D("150"),)))
    assert p.sources["tp"] is Source.DEFAULT


def test_max_tp_pct_zero_turns_the_rule_off():
    p = plan(signal(leverage=5, take_profits=(D("150"),)), MAX_TP_PCT=D("0"))
    assert p.take_profit == D("150") and p.sources["tp"] is Source.SIGNAL


def test_max_tp_pct_on_the_price_basis():
    too_far = plan(signal(leverage=5, take_profits=(D("1.5"),)), PCT_BASIS="price",
                   DEFAULT_SL_PCT=D("10"), MAX_TP_PCT=D("40"))
    assert too_far.sources["tp"] is Source.DEFAULT
    assert change(too_far, "tp").reason == "it is 50% away from the entry, and MAX_TP_PCT allows 40%"
    assert plan(signal(leverage=5, take_profits=(D("1.5"),)), PCT_BASIS="price",
                DEFAULT_SL_PCT=D("10"), MAX_TP_PCT=D("60")).sources["tp"] is Source.SIGNAL


@pytest.mark.parametrize("direction, wrong_tp", [(LONG, "0.9"), (SHORT, "1.1")])
def test_tp_on_the_wrong_side_is_replaced(direction, wrong_tp):
    p = plan(signal(direction, leverage=5, take_profits=(D(wrong_tp),)))
    assert p.sources["tp"] is Source.DEFAULT and "wrong side" in change(p, "tp").reason


def test_tp_pick_first_or_last():
    several = signal(leverage=5, take_profits=(D("1.1"), D("1.2"), D("1.3")))
    assert plan(several).take_profit == D("1.1")
    assert plan(several, TP_PICK="last").take_profit == D("1.3")


def test_the_owner_may_type_a_tp_beyond_max_tp_pct():
    p = plan(signal(leverage=5), edits=Edits(take_profit=D("3")))
    assert p.take_profit == D("3") and p.sources["tp"] is Source.EDITED


def test_a_tp_too_close_to_pay_its_fees_is_noted():
    p = plan(signal(leverage=5, take_profits=(D("1.0005"),)))
    assert "tp_too_close" in codes(p.findings, Severity.NOTE)


# --------------------------------------------------------------------------
# Entry
# --------------------------------------------------------------------------

def test_market_entry_from_the_signal():
    p = plan(signal(entry_kind=EntryKind.MARKET), price="1.25")
    assert p.entry_kind is EntryKind.MARKET and p.entry_price == D("1.25")
    assert p.sources["entry"] is Source.SIGNAL


def test_no_entry_stated_means_market_by_default():
    p = plan(price="1.25")
    assert p.entry_kind is EntryKind.MARKET and p.sources["entry"] is Source.DEFAULT


def test_a_stated_price_becomes_a_limit_order_and_everything_is_measured_from_it():
    p = plan(signal(leverage=5, entry_kind=EntryKind.PRICE, entry_price=D("0.95")), price="1")
    assert p.entry_kind is EntryKind.PRICE and p.entry_price == D("0.95")
    assert p.sources["entry"] is Source.SIGNAL
    assert p.stop_loss == D("0.912")          # 4% below 0.95
    assert p.take_profit == D("1.026")        # 8% above 0.95
    assert p.quantity == D("26")              # 25 / 0.95, rounded down


def test_a_range_becomes_a_limit_order_at_its_midpoint():
    zone = signal(leverage=5, entry_kind=EntryKind.RANGE, entry_price=D("0.95"),
                  entry_low=D("0.94"), entry_high=D("0.96"))
    p = plan(zone)
    assert p.entry_kind is EntryKind.PRICE and p.entry_price == D("0.95")
    assert "entry_zone" in codes(p.findings, Severity.NOTE)


def test_the_owner_can_type_an_entry_price_or_switch_back_to_market():
    p = plan(edits=Edits(entry=D("0.9")))
    assert p.entry_kind is EntryKind.PRICE and p.entry_price == D("0.9") and p.sources["entry"] is Source.EDITED
    priced = signal(entry_kind=EntryKind.PRICE, entry_price=D("0.95"))
    p = plan(priced, edits=Edits(entry=EntryKind.MARKET))
    assert p.entry_kind is EntryKind.MARKET and p.entry_price == D("1") and p.sources["entry"] is Source.EDITED


# --------------------------------------------------------------------------
# Quantity
# --------------------------------------------------------------------------

def test_quantity_is_rounded_down_so_the_margin_never_exceeds_the_amount():
    p = plan(signal(leverage=5), price="0.3")   # 25 / 0.3 = 83.33
    assert p.quantity == D("83")
    assert p.margin == D("4.98") and p.margin <= p.amount


def test_quantity_follows_the_pair_step():
    fine = replace(RULES, qty_step=D("0.001"), min_qty=D("0.003"))
    assert plan(signal(leverage=5), price="1930", rules=fine).quantity == D("0.012")


def test_below_the_minimum_quantity_is_refused_with_the_amount_needed():
    big_minimum = replace(RULES, min_qty=D("100"))
    p = plan(signal(leverage=5), rules=big_minimum)   # buys 25, needs 100
    refusal = [f for f in p.findings if f.code == "min_qty"][0]
    assert refusal.severity is Severity.REFUSE
    assert "about 20 USDT" in refusal.message


def test_above_the_largest_order_is_refused():
    p = plan(signal(leverage=5), rules=replace(RULES, max_market_qty=D("10")))
    assert "max_qty" in codes(p.findings, Severity.REFUSE)


@pytest.mark.parametrize("rules", [replace(RULES, status="PREVIEW"), replace(RULES, api_supported=False)])
def test_a_pair_that_cannot_be_traded_is_refused(rules):
    p = plan(rules=rules)
    assert codes(p.findings, Severity.REFUSE) == ["not_tradable"]
    assert "not tradable on Bitunix" in p.findings[0].message


# --------------------------------------------------------------------------
# The settings themselves
# --------------------------------------------------------------------------

def test_the_placeholder_settings_are_safe():
    assert check_settings(settings_with()) == []


def test_a_default_sl_past_liquidation_is_reported():
    problems = check_settings(settings_with(PCT_BASIS="price"))   # 20% of the price at 5x
    assert len(problems) == 1 and "DEFAULT_SL_PCT" in problems[0] and "at 5x" in problems[0]
    assert check_settings(settings_with(DEFAULT_SL_PCT=D("95"))) != []   # 95% of the amount is too wide as well


def test_without_a_leverage_cap_of_my_own_only_the_default_leverage_is_checked():
    assert check_settings(settings_with(MAX_LEVERAGE=0)) == []
    assert check_settings(settings_with(MAX_LEVERAGE=0, DEFAULT_LEVERAGE=10)) == []   # nothing to cut it to
    problems = check_settings(settings_with(MAX_LEVERAGE=0, DEFAULT_LEVERAGE=50, DEFAULT_SL_PCT=D("40")))
    assert len(problems) == 1 and "DEFAULT_SL_PCT (40%) is too wide at 50x" in problems[0]


def test_other_setting_clashes_are_reported():
    assert "DEFAULT_LEVERAGE" in check_settings(settings_with(DEFAULT_LEVERAGE=10))[0]
    assert "DEFAULT_TP_PCT" in check_settings(settings_with(DEFAULT_TP_PCT=D("400")))[0]
    assert check_settings(settings_with(DEFAULT_TP_PCT=D("400"), MAX_TP_PCT=D("0"))) == []


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------

def guards(p=None, account=RICH, price="1", reference=None, auto=False, **settings):
    return check_guards(
        p or plan(signal(leverage=5)), settings_with(**settings), account, D(price),
        reference=None if reference is None else D(reference), auto=auto,
    )


def test_nothing_in_the_way():
    assert guards(reference="1") == []


def test_pause_refuses_everything():
    assert codes(guards(account=replace(RICH, paused=True))) == ["paused"]


def test_one_position_per_pair():
    assert codes(guards(account=replace(RICH, open_pairs=frozenset({"TESTUSDT"})))) == ["pair_open"]


def test_max_open_positions():
    full = replace(RICH, open_pairs=frozenset({"AUSDT", "BUSDT", "CUSDT"}))
    assert codes(guards(account=full)) == ["max_positions"]
    assert guards(account=full, MAX_OPEN_POSITIONS=4) == []


def test_balance_must_cover_the_amount_and_the_fees():
    # 5 USDT plus 0.03 in fees.
    assert codes(guards(account=Account(free_balance=D("5.02")))) == ["balance"]
    assert guards(account=Account(free_balance=D("5.03"))) == []


@pytest.mark.parametrize("direction, price", [(LONG, "0.96"), (LONG, "0.90"), (SHORT, "1.04"), (SHORT, "1.2")])
def test_price_at_or_past_the_stop_loss_is_refused(direction, price):
    found = guards(plan(signal(direction, leverage=5)), price=price)
    assert codes(found, Severity.REFUSE) == ["past_sl"]


def test_slippage_needs_a_second_tap():
    assert guards(reference="1", price="1.02") == []                     # exactly at the limit is allowed
    found = guards(reference="1", price="1.03")
    assert [(f.code, f.severity) for f in found] == [("slippage", Severity.CONFIRM)]
    assert "3%" in found[0].message
    assert guards(reference="1", price="1.03", SLIPPAGE_LIMIT_PCT=D("5")) == []


def test_slippage_only_counts_in_the_trade_direction():
    assert guards(reference="1", price="0.97") == []                     # a long got 3% cheaper: fine
    short = plan(signal(SHORT, leverage=5))
    assert codes(guards(short, reference="1", price="0.97")) == ["slippage"]
    assert guards(short, reference="1", price="1.03") == []              # a short got 3% dearer: fine


def test_a_limit_order_measures_slippage_from_its_own_price():
    limit = plan(signal(leverage=5, entry_kind=EntryKind.PRICE, entry_price=D("0.95")))
    found = guards(limit, price="1", reference="1")    # 5.3% above the limit price
    assert codes(found) == ["slippage"] and "the entry price" in found[0].message
    assert guards(limit, price="0.96") == []


def test_auto_mode_has_two_extra_limits():
    spent = replace(RICH, auto_trades_tonight=2)
    assert guards(account=spent) == []                                   # a manual Approve is not held back
    assert codes(guards(account=spent, auto=True)) == ["auto_limit"]
    losing = replace(RICH, loss_today=D("10"))
    assert guards(account=losing) == []
    assert codes(guards(account=losing, auto=True)) == ["daily_loss"]


def test_what_blocks_a_trade():
    refuse = guards(account=replace(RICH, paused=True))
    confirm = guards(reference="1", price="1.03")
    assert blocking(refuse) and blocking(refuse, confirmed=True)         # a refusal always blocks
    assert blocking(confirm)                                             # first tap: blocked
    assert blocking(confirm, confirmed=True) == []                       # second tap: goes through
    assert blocking(confirm, auto=True, confirmed=True)                  # auto mode never taps twice
    assert blocking([]) == []


def test_a_typed_stop_loss_or_take_profit_that_is_not_used_refuses_the_plan():
    usable = Edits(stop_loss=D("0.97"), take_profit=D("1.2"))
    assert check_edits(plan(signal(leverage=5), edits=usable), usable) == []
    # A value from the post that was replaced is not the owner's, so it refuses nothing.
    assert check_edits(plan(signal(leverage=5, stop_loss=D("0.5"))), Edits()) == []

    passed = Edits(stop_loss=D("0.97"))           # typed at 1.00; the price has since fallen through it
    found = check_edits(plan(signal(leverage=5), price="0.96", edits=passed), passed)
    assert codes(found, Severity.REFUSE) == ["sl_edit_unused"]
    assert found[0].message == ("Your stop loss (0.97) cannot be used: it is on the wrong side of the "
                                "entry. Tap SL to send another.")

    reached = Edits(take_profit=D("1.05"))        # typed at 1.00; the price has since gone past it
    found = check_edits(plan(signal(leverage=5), price="1.06", edits=reached), reached)
    assert codes(found, Severity.REFUSE) == ["tp_edit_unused"] and "Tap TP to send another." in found[0].message


def test_more_leverage_can_make_a_typed_stop_loss_unusable():
    wide = Edits(stop_loss=D("0.82"), leverage=3)                        # 18% away: fine at 3x
    assert check_edits(plan(edits=wide), wide) == []
    more = replace(wide, leverage=5)                                     # at 5x a stop may be 16.9% away at most
    found = check_edits(plan(edits=more), more)
    assert codes(found) == ["sl_edit_unused"] and "safety buffer" in found[0].message


# --------------------------------------------------------------------------
# assess: the whole thing against (fake) Bitunix
# --------------------------------------------------------------------------

async def test_assess_builds_a_plan_at_the_live_price(bitunix):
    async with Market(bitunix.client()) as market:
        ake = Signal("AKEUSDT", LONG, entry_kind=EntryKind.MARKET, take_profits=(D("0.4"),),
                     stop_loss=D("0.002"), leverage=5)
        result = await assess(ake, settings=settings_with(), market=market, account=RICH)
        assert result.price == D("0.012937")
        assert result.plan.entry_price == D("0.012937")
        assert result.plan.mmr == D("0.015")
        assert result.blocking() == []
        assert result.moved_pct is None           # no post price was given


async def test_assess_reports_how_far_the_price_has_run(bitunix):
    async with Market(bitunix.client()) as market:
        bitunix.prices["ETHUSDT"] = "2060"
        eth = Signal("ETHUSDT", LONG, leverage=5)
        result = await assess(eth, settings=settings_with(), market=market, account=RICH, reference=D("2000"))
        assert result.moved_pct == D("3")
        assert codes(result.blocking()) == ["slippage"]
        assert result.blocking(confirmed=True) == []


async def test_assess_of_an_unlisted_pair_has_no_plan(bitunix):
    async with Market(bitunix.client()) as market:
        result = await assess(Signal("NOPEUSDT", LONG), settings=settings_with(), market=market, account=RICH)
        assert result.plan is None
        assert codes(result.blocking()) == ["not_tradable"]
        assert "not listed" in result.findings[0].message


async def test_assess_refuses_a_plan_that_dropped_the_owners_stop_loss(bitunix):
    async with Market(bitunix.client()) as market:
        bitunix.prices["ETHUSDT"] = "1975"        # below the 1980 the owner typed for this long
        eth = Signal("ETHUSDT", LONG, leverage=5)
        result = await assess(eth, settings=settings_with(), market=market, account=RICH,
                              edits=Edits(stop_loss=D("1980")))
        assert result.plan.sources["sl"] is Source.DEFAULT
        assert codes(result.blocking(confirmed=True)) == ["sl_edit_unused"]   # no second tap gets past it


async def test_assess_can_be_asked_what_if(bitunix):
    async with Market(bitunix.client()) as market:
        ake = Signal("AKEUSDT", LONG, leverage=5)
        result = await assess(ake, settings=settings_with(), market=market, account=RICH, price=D("0.00263"))
        assert result.plan.entry_price == D("0.00263")


# --------------------------------------------------------------------------
# The post's SL, when it only fits at a lower leverage
# --------------------------------------------------------------------------

def notes(plan_):
    return [finding.message for finding in plan_.findings if finding.severity is Severity.NOTE]


def test_a_post_sl_beyond_liquidation_says_up_to_which_leverage_it_fits():
    # SL 0.85 is 15% below the entry. At 10x liquidation is about 8.6% away; at 5x it is 18.8% away,
    # and 15% is inside that with the 10% buffer to spare (16.9%). At 6x it is not (13.9%).
    p = plan(signal(leverage=10, stop_loss=D("0.85")), MAX_LEVERAGE=20)
    assert change(p, "sl").code == "liquidation" and p.sources["sl"] is Source.DEFAULT
    assert "The post's SL fits at up to 5x." in notes(p)
    assert plan(signal(leverage=5, stop_loss=D("0.85"))).stop_loss == D("0.85")   # and at 5x it is used


def test_a_post_sl_inside_the_buffer_says_it_too():
    p = plan(signal(leverage=6, stop_loss=D("0.855")), MAX_LEVERAGE=20)   # 14.5%: past the 13.9% at 6x
    assert change(p, "sl").code == "buffer" and "The post's SL fits at up to 5x." in notes(p)


def test_a_manual_trade_says_your_trades_sl():
    p = plan(signal(leverage=10, stop_loss=D("0.85")), manual=True, MAX_LEVERAGE=20)
    assert "Your trade's SL fits at up to 5x." in notes(p)


def test_no_leverage_line_for_an_sl_on_the_wrong_side_or_one_you_typed():
    assert not any("fits at up to" in note for note in notes(plan(signal(stop_loss=D("1.1")))))
    typed = plan(signal(leverage=10), edits=Edits(stop_loss=D("0.85")), MAX_LEVERAGE=20)
    assert not any("fits at up to" in note for note in notes(typed))


# --------------------------------------------------------------------------
# A take profit typed as a profit % of the margin
# --------------------------------------------------------------------------

def test_a_tp_typed_as_a_profit_percent_stays_that_percent():
    p = plan(signal(leverage=5), edits=Edits(tp_pct=D("600")), **NO_FEE)
    assert p.take_profit == D("2.2") and p.sources["tp"] is Source.EDITED   # 600% at 5x is a 120% move
    assert p.gain_at_tp / p.margin * 100 == D("600")
    p = plan(signal(leverage=5), edits=Edits(tp_pct=D("600"), leverage=10), MAX_LEVERAGE=20, **NO_FEE)
    assert p.take_profit == D("1.6") and p.gain_at_tp / p.margin * 100 == D("600")   # still 600%, at 10x
    p = plan(signal(leverage=5), edits=Edits(tp_pct=D("600"), amount=D("20")), **NO_FEE)
    assert p.take_profit == D("2.2")                                         # the amount does not move it


def test_a_tp_percent_follows_pct_basis_and_a_short_goes_down():
    assert plan(edits=Edits(tp_pct=D("20")), PCT_BASIS="price").take_profit == D("1.2")
    assert plan(signal(SHORT, leverage=5), edits=Edits(tp_pct=D("50")), **NO_FEE).take_profit == D("0.9")


def test_a_tp_percent_a_short_cannot_make_is_refused():
    edits = Edits(tp_pct=D("600"))                     # a 120% fall at 5x: below zero
    p = plan(signal(SHORT, leverage=5), edits=edits)
    assert p.sources["tp"] is Source.DEFAULT
    [refused] = check_edits(p, edits)
    assert refused.message == ("Your take profit (600%) cannot be used: a short cannot make 600% at 5x: the "
                               "price would have to fall to zero or below. Tap TP to send another.")


def test_max_tp_pct_0_keeps_the_post_tp_however_far():
    p = plan(signal(take_profits=(D("400"),)), MAX_TP_PCT=D("0"))
    assert p.take_profit == D("400") and p.sources["tp"] is Source.SIGNAL
