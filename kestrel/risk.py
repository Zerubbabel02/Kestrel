"""The risk engine: turns a Signal into a TradePlan, and checks the guards.

Brief, section 6. Almost everything here is plain arithmetic on the values it
is given: no network and no database, so every rule can be tested with fixed
numbers. Only the last section (`assess`, `load_account`) fetches anything.

How a plan is built, in order:

1. Amount    the owner's edit, else the night amount, else the default.
2. Leverage  the signal's, cut down to MAX_LEVERAGE (unless it is 0) and to
             the pair's own maximum.
3. Entry     market, or a limit order at a stated price.
4. Stop loss the signal's, unless it is missing, on the wrong side of the
             entry, or too close to the liquidation price. Then DEFAULT_SL_PCT,
             with a note of the highest leverage the signal's own SL fits at.
5. Take profit  the owner's (a price, or a profit % of the margin), else the
             signal's, unless it is missing, on the wrong side, or further
             away than MAX_TP_PCT (0: no limit). Then DEFAULT_TP_PCT.
6. Quantity  amount x leverage / price, rounded down to the pair's step.

Whatever happens, the stop loss of a plan sits before the estimated
liquidation price, with LIQ_BUFFER_PCT to spare.

A plan carries findings: notes, warnings that need a second tap, and
refusals. A refused plan still has all its numbers, so the card can show
what was wrong with it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from .models import (
    Book,
    Change,
    Direction,
    Edits,
    EntryKind,
    Finding,
    PairRules,
    Severity,
    Signal,
    Source,
    Tier,
    TradePlan,
    plain,
)

HUNDRED = Decimal(100)
MICRO_USDT = Decimal("0.000001")   # money is kept to six decimal places
TYPICAL_MMR = Decimal("0.015")     # maintenance margin rate of a small coin's first tier on Bitunix
# `Change.code` of a signal's stop loss or take profit that sat on the wrong
# side of the entry. A night card whose own SL was replaced for this reason
# waits for Approve: the post is probably bad or its number misread (auto.py).
WRONG_SIDE = "wrong_side"


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def side(direction: Direction) -> int:
    """+1 for a long, -1 for a short. Multiplying by it turns "up" into "in the trade's favour"."""
    return 1 if direction is Direction.LONG else -1


def round_down(value: Decimal, step: Decimal) -> Decimal:
    """The largest multiple of `step` that is not above `value`."""
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def round_up(value: Decimal, step: Decimal) -> Decimal:
    """The smallest multiple of `step` that is not below `value`."""
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def _nearest(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_HALF_EVEN) * step


def _toward(value: Decimal, entry: Decimal, step: Decimal) -> Decimal:
    """Put a price on the pair's price step, moving toward the entry but never onto it.

    Moving a stop loss toward the entry can only make it safer, and moving a
    take profit toward the entry can only make it easier to reach.
    """
    if value < entry:
        snapped = round_up(value, step)
        return snapped if snapped < entry else round_down(value, step)
    snapped = round_down(value, step)
    return snapped if snapped > entry else round_up(value, step)


def money(value: Decimal) -> Decimal:
    """An amount of USDT, rounded to six decimal places."""
    return value.quantize(MICRO_USDT, rounding=ROUND_HALF_EVEN)


def _pct_text(value: Decimal) -> str:
    """A percentage for a message: whole numbers when large, one decimal when small."""
    return plain(value.quantize(Decimal(1) if abs(value) >= 100 else Decimal("0.1")))


def pct_to_distance(pct: Decimal, leverage: int, basis: str) -> Decimal:
    """A percentage setting as a price move, written as a fraction of the entry price.

    On the `margin` basis the percentage is of the trade amount (the ROI the
    Bitunix app shows), so the price only has to move pct / leverage:
    20% at 5x is a 4% price move, 0.04. On the `price` basis 20% is 0.20.
    """
    distance = pct / HUNDRED
    return distance / leverage if basis == "margin" else distance


def distance_to_pct(distance: Decimal, leverage: int, basis: str) -> Decimal:
    """The reverse of `pct_to_distance`."""
    pct = distance * HUNDRED
    return pct * leverage if basis == "margin" else pct


def tier_for(tiers: Sequence[Tier], notional: Decimal) -> Tier:
    """The position tier a position of this size (in USDT) falls into."""
    if not tiers:
        raise ValueError("no position tiers")
    for tier in tiers:
        if notional <= tier.end:
            return tier
    return tiers[-1]


def highest_leverage_for_stop(distance: Decimal, direction: Direction, amount: Decimal, tiers: Sequence[Tier],
                              buffer_pct: Decimal, lowest: int, below: int) -> int | None:
    """The highest leverage under `below` at which a stop loss `distance` from the entry (a fraction of
    the entry) stays clear of liquidation, LIQ_BUFFER_PCT included. None when no leverage from `lowest` does.

    The same test `build_plan` makes, with each leverage's own position tier.
    """
    for leverage in range(below - 1, lowest - 1, -1):
        tier = tier_for(tiers, amount * leverage)
        if leverage > tier.leverage:
            continue
        liq_distance = (1 - liquidation_price(Decimal(1), leverage, tier.mmr, direction)) * side(direction)
        if liq_distance > 0 and distance <= liq_distance * (1 - buffer_pct / HUNDRED):
            return leverage
    return None


def liquidation_price(entry: Decimal, leverage: int, mmr: Decimal, direction: Direction) -> Decimal:
    """Estimated liquidation price of an isolated-margin position.

    A position is liquidated when the margin left (what was put in, minus the
    loss so far) falls to the maintenance margin, which is `mmr` times the
    position's value. Solving that for the price gives the two formulas.
    At 5x with a 1.5% rate, a long is liquidated about 18.8% below its entry.

    It is an estimate: Bitunix also counts fees and uses the mark price.
    That is what LIQ_BUFFER_PCT is for.
    """
    if direction is Direction.LONG:
        return entry * (1 - Decimal(1) / leverage) / (1 - mmr)
    return entry * (1 + Decimal(1) / leverage) / (1 + mmr)


def moved_pct(direction: Direction, reference: Decimal, price: Decimal) -> Decimal:
    """How far the price has moved from `reference`, in percent of the price.

    Positive means it ran in the trade's direction (the entry got worse);
    negative means it came back toward the stop loss.
    """
    return (price - reference) / reference * HUNDRED * side(direction)


# --------------------------------------------------------------------------
# Building the plan
# --------------------------------------------------------------------------

def build_plan(
    signal: Signal,
    settings: Mapping[str, Any],
    rules: PairRules,
    tiers: Sequence[Tier],
    price: Decimal,
    *,
    edits: Edits = Edits(),
    reference: Decimal | None = None,
    manual: bool = False,
    night: bool = False,
) -> TradePlan:
    """Work out the trade for this signal at this market price.

    `price` is the live price. `edits` are the owner's changes on the card.
    `reference` is the market price when the post went out. It tells a stop
    loss that never made sense (replaced by the default) from one the price
    has run through since the post (the call is over, so the plan is refused).
    `manual` marks a trade typed in by the owner: only then does an amount
    written in the text count, so a channel post can never set the stake.
    `night` uses NIGHT_AMOUNT_USDT, for a night auto-execution.
    """
    sign = side(signal.direction)
    symbol = rules.symbol
    basis = settings["PCT_BASIS"]
    sources: dict[str, Source] = {}
    changes: list[Change] = []
    findings: list[Finding] = []

    def note(code: str, message: str) -> None:
        findings.append(Finding(code, Severity.NOTE, message))

    def refuse(code: str, message: str) -> None:
        findings.append(Finding(code, Severity.REFUSE, message))

    if rules.status != "OPEN":
        refuse("not_tradable", f"{symbol} is not tradable on Bitunix: trading is not open (status {rules.status}).")
    elif not rules.api_supported:
        refuse("not_tradable", f"{symbol} is not tradable on Bitunix through the API.")

    # 1. Amount: the margin put into the trade.
    if edits.amount is not None:
        amount, sources["amount"] = edits.amount, Source.EDITED
    elif night:
        amount, sources["amount"] = settings["NIGHT_AMOUNT_USDT"], Source.DEFAULT
    elif manual and signal.amount is not None:
        amount, sources["amount"] = signal.amount, Source.SIGNAL
    else:
        amount, sources["amount"] = settings["DEFAULT_AMOUNT_USDT"], Source.DEFAULT

    # 2. Leverage: never above MAX_LEVERAGE (0: no cap of the owner's), never above what Bitunix allows on the pair.
    if edits.leverage is not None:
        asked, sources["leverage"] = edits.leverage, Source.EDITED
    elif signal.leverage is not None:
        asked, sources["leverage"] = signal.leverage, Source.SIGNAL
    else:
        asked, sources["leverage"] = settings["DEFAULT_LEVERAGE"], Source.DEFAULT
    caps = [(rules.max_leverage, f"Bitunix allows at most {rules.max_leverage}x on {symbol}")]
    if settings["MAX_LEVERAGE"] > 0:
        caps.append((settings["MAX_LEVERAGE"], f"MAX_LEVERAGE is {settings['MAX_LEVERAGE']}"))
    cap, why = min(caps)
    leverage = max(min(asked, cap), rules.min_leverage)
    if leverage < asked:
        changes.append(Change("leverage", asked, leverage, why))
        sources["leverage"] = Source.CAPPED

    tier = tier_for(tiers, amount * leverage)
    if leverage > tier.leverage:
        refuse("tier", f"A position of {plain(money(amount * leverage))} USDT on {symbol} "
                       f"allows at most {tier.leverage}x on Bitunix.")

    # 3. Entry: at the market price, or a limit order at a stated price.
    limit: Decimal | None = None
    if isinstance(edits.entry, Decimal):
        limit, sources["entry"] = edits.entry, Source.EDITED
    elif edits.entry is not None:                      # the owner chose "market"
        sources["entry"] = Source.EDITED
    elif signal.entry_kind in (EntryKind.PRICE, EntryKind.RANGE) and signal.entry_price is not None:
        limit, sources["entry"] = signal.entry_price, Source.SIGNAL
        if signal.entry_kind is EntryKind.RANGE:
            note("entry_zone", f"Entry zone {plain(signal.entry_low)} to {plain(signal.entry_high)}: "
                               "a limit order at its midpoint.")
    else:
        sources["entry"] = Source.SIGNAL if signal.entry_kind is EntryKind.MARKET else Source.DEFAULT
    if limit is not None:
        entry_kind = EntryKind.PRICE
        entry = max(_nearest(limit, rules.price_step), rules.price_step)
    else:
        entry_kind, entry = EntryKind.MARKET, price
    # What the entry was when the post went out. A limit order's entry does not move.
    posted_entry = reference if limit is None and reference is not None else entry

    # 4. Where the position would be liquidated, and how close a stop loss may come to that.
    liquidation = liquidation_price(entry, leverage, tier.mmr, signal.direction)
    liq_distance = (entry - liquidation) * sign / entry
    safe_distance = liq_distance * (1 - settings["LIQ_BUFFER_PCT"] / HUNDRED)
    liquidation_text = plain(_nearest(liquidation, rules.price_step))
    if liq_distance <= 0:
        refuse("liquidation", f"At {leverage}x this position would be liquidated the moment it opened.")

    # 5. Stop loss.
    if edits.stop_loss is not None:
        given, source = edits.stop_loss, Source.EDITED
    else:
        given, source = signal.stop_loss, Source.SIGNAL
    problem, code = "", ""
    if given is not None:
        distance = (entry - given) * sign / entry
        if distance <= 0 and source is Source.SIGNAL and (posted_entry - given) * sign > 0:
            # It was a proper stop when the post went out, and the price has gone through it since.
            problem, code = "the price has already passed it", "passed"
            refuse("stopped_out", f"The price ({plain(price)}) has already passed the signal's "
                                  f"stop loss ({plain(given)}). This call is over.")
        elif distance <= 0:
            problem, code = "it is on the wrong side of the entry", WRONG_SIDE
        elif distance >= liq_distance:
            problem, code = f"it is at or beyond the estimated liquidation price ({liquidation_text})", "liquidation"
        elif distance > safe_distance:
            problem = (f"it is inside the {plain(settings['LIQ_BUFFER_PCT'])}% safety buffer "
                       f"before the estimated liquidation price ({liquidation_text})")
            code = "buffer"
        if source is Source.SIGNAL and code in ("liquidation", "buffer"):
            # Too close to liquidation at this leverage only: say up to which leverage it would fit.
            fits = highest_leverage_for_stop(distance, signal.direction, amount, tiers, settings["LIQ_BUFFER_PCT"],
                                             rules.min_leverage, leverage)
            if fits is not None:
                whose = "Your trade's" if manual else "The post's"
                note("sl_fits", f"{whose} SL fits at up to {fits}x.")
    if given is None or problem:
        distance = pct_to_distance(settings["DEFAULT_SL_PCT"], leverage, basis)
        if distance > safe_distance > 0:
            distance = safe_distance
            note("default_sl_clamped",
                 f"DEFAULT_SL_PCT ({plain(settings['DEFAULT_SL_PCT'])}%) is too wide at {leverage}x, "
                 "so the stop loss was pulled in to stay clear of liquidation.")
        stop_loss = _toward(entry * (1 - sign * distance), entry, rules.price_step)
        sources["sl"] = Source.DEFAULT
        if given is not None:
            changes.append(Change("sl", given, stop_loss, problem, code))
    else:
        stop_loss, sources["sl"] = _toward(given, entry, rules.price_step), source

    # 6. Take profit.
    below_zero = False
    if edits.tp_pct is not None:
        # A profit % the owner typed, worked out at this entry and leverage: it stays that % whatever else changes.
        given, source = entry * (1 + sign * pct_to_distance(edits.tp_pct, leverage, basis)), Source.EDITED
        below_zero = given < rules.price_step          # a short cannot aim at zero or below
    elif edits.take_profit is not None:
        given, source = edits.take_profit, Source.EDITED
    elif signal.take_profits:
        given = signal.take_profits[0 if settings["TP_PICK"] == "first" else -1]
        source = Source.SIGNAL
    else:
        given, source = None, Source.DEFAULT
    problem, code = "", ""
    if given is not None:
        distance = (given - entry) * sign / entry
        max_tp = settings["MAX_TP_PCT"]
        if below_zero:
            problem, code = (f"a short cannot make {plain(edits.tp_pct)}% at {leverage}x: the price would have "
                             "to fall to zero or below"), "below_zero"
        elif distance <= 0 and source is Source.SIGNAL and (given - posted_entry) * sign > 0:
            # The target was ahead of the price when the post went out, and has been reached since.
            problem, code = "the price has already reached it", "reached"
            findings.append(Finding(
                "tp_reached", Severity.CONFIRM,
                f"The price ({plain(price)}) has already reached the signal's take profit "
                f"({plain(given)}). The move may be over."))
        elif distance <= 0:
            problem, code = "it is on the wrong side of the entry", WRONG_SIDE
        elif source is Source.SIGNAL and max_tp > 0:   # a TP the owner typed is the owner's call
            away = distance_to_pct(distance, leverage, basis)
            if away > max_tp:
                measure = (f"reaching it would be a {_pct_text(away)}% gain on the amount"
                           if basis == "margin" else f"it is {_pct_text(away)}% away from the entry")
                problem, code = f"{measure}, and MAX_TP_PCT allows {plain(max_tp)}%", "max_tp"
    if given is None or problem:
        distance = pct_to_distance(settings["DEFAULT_TP_PCT"], leverage, basis)
        target = entry * (1 + sign * distance)
        if target < rules.price_step:                  # a short cannot aim below zero
            target = rules.price_step
            note("default_tp_clamped", "DEFAULT_TP_PCT asks a short for more than the whole price, "
                                       "so the take profit was set to the lowest price there is.")
        take_profit = _toward(target, entry, rules.price_step)
        sources["tp"] = Source.DEFAULT
        if given is not None:
            changes.append(Change("tp", given, take_profit, problem, code))
    else:
        take_profit, sources["tp"] = _toward(given, entry, rules.price_step), source

    # 7. Quantity, rounded down so the margin used never goes above the amount.
    quantity = round_down(amount * leverage / entry, rules.qty_step)
    if quantity < rules.min_qty:
        needed = round_up(rules.min_qty * entry / leverage, Decimal("0.01"))
        refuse("min_qty", f"{plain(amount)} USDT at {leverage}x buys {plain(quantity)} {rules.base}, "
                          f"below Bitunix's minimum of {plain(rules.min_qty)}. "
                          f"It needs about {plain(needed)} USDT.")
    largest = rules.max_market_qty if entry_kind is EntryKind.MARKET else rules.max_limit_qty
    if quantity > largest:
        refuse("max_qty", f"{plain(quantity)} {rules.base} is more than Bitunix takes in one order "
                          f"({plain(largest)}).")

    # 8. The money lines for the card. Fees are charged on the way in and on the way out.
    fee_rate = settings["PAPER_TAKER_FEE"]
    notional = quantity * entry
    entry_fee = notional * fee_rate
    loss = quantity * (entry - stop_loss) * sign + entry_fee + quantity * stop_loss * fee_rate
    gain = quantity * (take_profit - entry) * sign - entry_fee - quantity * take_profit * fee_rate
    if quantity > 0 and gain <= 0:
        note("tp_too_close", "The take profit is so close to the entry that the fees would eat the gain.")

    return TradePlan(
        pair=symbol,
        direction=signal.direction,
        entry_kind=entry_kind,
        entry_price=entry,
        leverage=leverage,
        amount=amount,
        quantity=quantity,
        take_profit=take_profit,
        stop_loss=stop_loss,
        liquidation_price=_nearest(liquidation, rules.price_step),
        mmr=tier.mmr,
        margin=money(notional / leverage),
        notional=money(notional),
        fees=money(2 * entry_fee),
        loss_at_sl=money(loss),
        gain_at_tp=money(gain),
        sources=sources,
        changes=tuple(changes),
        findings=tuple(findings),
    )


def check_settings(settings: Mapping[str, Any], mmr: Decimal = TYPICAL_MMR) -> list[str]:
    """Problems with the settings themselves, as sentences for the owner.

    The main one: the default stop loss must sit safely before liquidation at
    every leverage the bot may use. `build_plan` pulls a too-wide default in
    anyway, trade by trade, with the pair's real rate; this check says so up
    front, using a typical small-coin rate.
    """
    problems = []
    max_leverage = settings["MAX_LEVERAGE"]   # 0: no cap of the owner's; each pair's own maximum decides
    default_leverage = settings["DEFAULT_LEVERAGE"]
    if max_leverage and default_leverage > max_leverage:
        problems.append(f"DEFAULT_LEVERAGE ({default_leverage}) is above MAX_LEVERAGE ({max_leverage}) "
                        "and will be cut to it.")

    buffer = settings["LIQ_BUFFER_PCT"]
    wanted_pct = settings["DEFAULT_SL_PCT"]
    # Without a cap of the owner's, the highest leverage depends on the pair, so only the default leverage
    # can be checked here. build_plan still pulls a too-wide default SL in, trade by trade.
    levels = {min(default_leverage, max_leverage), max_leverage} if max_leverage else {default_leverage}
    for leverage in sorted(levels):
        wanted = pct_to_distance(wanted_pct, leverage, settings["PCT_BASIS"])
        # A short is liquidated a little sooner than a long, so measure with the short.
        liq_distance = liquidation_price(Decimal(1), leverage, mmr, Direction.SHORT) - 1
        safe = liq_distance * (1 - buffer / HUNDRED)
        if wanted > safe:
            problems.append(
                f"DEFAULT_SL_PCT ({plain(wanted_pct)}%) is too wide at {leverage}x: it puts the stop loss "
                f"{_pct_text(wanted * HUNDRED)}% from the entry, but liquidation is only about "
                f"{_pct_text(liq_distance * HUNDRED)}% away and the stop must stay {plain(buffer)}% short "
                f"of it ({_pct_text(safe * HUNDRED)}%). The stop loss will be pulled in on each trade."
            )

    max_tp = settings["MAX_TP_PCT"]
    if 0 < max_tp < settings["DEFAULT_TP_PCT"]:
        problems.append(f"DEFAULT_TP_PCT ({plain(settings['DEFAULT_TP_PCT'])}%) is above MAX_TP_PCT "
                        f"({plain(max_tp)}%).")

    # Night auto mode.
    if settings["AUTO_WINDOW_START"] == settings["AUTO_WINDOW_END"]:
        problems.append("AUTO_WINDOW_START and AUTO_WINDOW_END are the same time, so the night window is "
                        "empty and auto mode never places a trade.")
    if settings["AUTO_TIMEOUT_SEC"] >= settings["CARD_TTL_MIN"] * 60:
        problems.append(f"AUTO_TIMEOUT_SEC ({settings['AUTO_TIMEOUT_SEC']} s) is not shorter than CARD_TTL_MIN "
                        f"({settings['CARD_TTL_MIN']} min), so a night card expires before it can auto-execute.")
    return problems


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Account:
    """What the guards need to know about the account at this moment."""

    free_balance: Decimal
    open_pairs: frozenset[str] = frozenset()   # pairs with a position or a waiting order
    paused: bool = False
    loss_today: Decimal = Decimal(0)           # money lost on closed trades since midnight, as a positive number
    auto_trades_tonight: int = 0


def check_guards(
    plan: TradePlan,
    settings: Mapping[str, Any],
    account: Account,
    price: Decimal,
    *,
    reference: Decimal | None = None,
    auto: bool = False,
) -> list[Finding]:
    """The checks that depend on the moment. Run when a card is built and again at execution.

    `price` is the live price. `reference` is the price when the post went
    out; a limit order measures from its own entry price. `auto` adds the
    rules that only bind auto mode.
    """
    found: list[Finding] = []
    sign = side(plan.direction)

    def add(code: str, severity: Severity, message: str) -> None:
        found.append(Finding(code, severity, message))

    if account.paused:
        add("paused", Severity.REFUSE, "Trading is paused. Send /resume to start again.")

    if plan.pair in account.open_pairs:
        add("pair_open", Severity.REFUSE, f"There is already a position or an order on {plan.pair}.")
    elif len(account.open_pairs) >= settings["MAX_OPEN_POSITIONS"]:
        add("max_positions", Severity.REFUSE,
            f"{len(account.open_pairs)} positions are open; MAX_OPEN_POSITIONS is "
            f"{settings['MAX_OPEN_POSITIONS']}.")

    needed = plan.amount + plan.fees
    if account.free_balance < needed:
        add("balance", Severity.REFUSE,
            f"Free balance is {plain(money(account.free_balance))} USDT; this trade needs "
            f"{plain(money(needed))} USDT (amount plus fees).")

    if (price - plan.stop_loss) * sign <= 0:
        add("past_sl", Severity.REFUSE,
            f"The price ({plain(price)}) is already at or past the stop loss ({plain(plan.stop_loss)}).")

    since = "the post"
    if plan.entry_kind is EntryKind.PRICE:
        reference, since = plan.entry_price, "the entry price"
    if reference:
        moved = moved_pct(plan.direction, reference, price)
        if moved > settings["SLIPPAGE_LIMIT_PCT"]:
            add("slippage", Severity.CONFIRM,
                f"The price has already run {_pct_text(moved)}% past {since}; "
                f"SLIPPAGE_LIMIT_PCT is {plain(settings['SLIPPAGE_LIMIT_PCT'])}%.")

    if auto:
        if account.auto_trades_tonight >= settings["MAX_AUTO_TRADES_PER_NIGHT"]:
            add("auto_limit", Severity.REFUSE,
                f"Auto mode has placed {account.auto_trades_tonight} trades tonight; "
                f"MAX_AUTO_TRADES_PER_NIGHT is {settings['MAX_AUTO_TRADES_PER_NIGHT']}.")
        if account.loss_today >= settings["DAILY_LOSS_LIMIT_USDT"]:
            add("daily_loss", Severity.REFUSE,
                f"Today's loss is {plain(money(account.loss_today))} USDT; DAILY_LOSS_LIMIT_USDT is "
                f"{plain(settings['DAILY_LOSS_LIMIT_USDT'])}.")
    return found


def check_edits(plan: TradePlan, edits: Edits) -> list[Finding]:
    """Refuse a plan that does not use a stop loss or take profit the owner typed.

    `build_plan` swaps a stop loss or take profit it cannot use for the
    default one. For a value from the post that is right. For a value the
    owner typed it is not: the trade would open with a number the owner never
    chose. So the plan is refused until the owner types another one.

    A typed value stops being usable when the price moves through it while
    the card waits, or when a later edit (more leverage) pulls the liquidation
    price inside it.
    """
    found = []
    tp_typed = f"{plain(edits.tp_pct)}%" if edits.tp_pct is not None else (
        plain(edits.take_profit) if edits.take_profit is not None else None)
    typed = (("sl", "stop loss", "SL", plain(edits.stop_loss) if edits.stop_loss is not None else None),
             ("tp", "take profit", "TP", tp_typed))
    for field, name, button, value in typed:
        if value is not None and plan.sources[field] is not Source.EDITED:
            reason = next((change.reason for change in plan.changes if change.field == field), "it does not fit")
            found.append(Finding(
                f"{field}_edit_unused", Severity.REFUSE,
                f"Your {name} ({value}) cannot be used: {reason}. Tap {button} to send another."))
    return found


def blocking(findings: Sequence[Finding], *, auto: bool = False, confirmed: bool = False) -> list[Finding]:
    """The findings that stop the trade right now.

    A refusal always stops it. A "confirm" finding stops auto mode, and stops
    a manual Approve until the owner taps a second time (`confirmed`).
    """
    stops = {Severity.REFUSE}
    if auto or not confirmed:
        stops.add(Severity.CONFIRM)
    return [finding for finding in findings if finding.severity in stops]


# --------------------------------------------------------------------------
# The part that fetches what the arithmetic needs
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Assessment:
    """A signal looked at right now: its plan, and everything that speaks for or against it."""

    plan: TradePlan | None             # None when Bitunix does not list the pair
    findings: tuple[Finding, ...]      # the plan's own findings, then the guards', then `check_edits`
    price: Decimal | None = None       # the market price it was worked out at
    moved_pct: Decimal | None = None   # how far the price has run since the post, in the trade's direction

    def blocking(self, *, auto: bool = False, confirmed: bool = False) -> list[Finding]:
        return blocking(self.findings, auto=auto, confirmed=confirmed)


async def assess(
    signal: Signal,
    *,
    settings: Mapping[str, Any],
    market,
    account: Account,
    edits: Edits = Edits(),
    reference: Decimal | None = None,
    price: Decimal | None = None,
    manual: bool = False,
    night: bool = False,
    auto: bool = False,
) -> Assessment:
    """Fetch the pair's rules, tiers and price, build the plan and run the guards.

    Call it to draw a card and call it again at the moment of execution: the
    second call sees the price and the account as they are then.
    `price` replaces the live price, for "what if the price were ..." checks.
    Raises `MarketError` if Bitunix cannot be reached.
    """
    rules = await market.rules(signal.pair)
    if rules is None:
        not_listed = Finding("not_tradable", Severity.REFUSE,
                             f"{signal.pair} is not tradable on Bitunix: it is not listed there.")
        return Assessment(None, (not_listed,))
    if price is None:
        price = await market.price(signal.pair)
    tiers = await market.tiers(signal.pair)

    plan = build_plan(signal, settings, rules, tiers, price,
                      edits=edits, reference=reference, manual=manual, night=night)
    guards = check_guards(plan, settings, account, price, reference=reference, auto=auto)
    guards += check_edits(plan, edits)
    if plan.entry_kind is EntryKind.PRICE:
        reference = plan.entry_price
    moved = moved_pct(plan.direction, reference, price) if reference else None
    return Assessment(plan, plan.findings + tuple(guards), price, moved)


def day_start(now: datetime, timezone_name: str) -> datetime:
    """Midnight at the start of today, in the owner's timezone."""
    local = now.astimezone(ZoneInfo(timezone_name))
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


async def loss_today(store, mode: str, now: datetime | None = None) -> Decimal:
    """The owner's net loss since midnight in TIMEZONE, in one mode. 0 when today is a win so far.

    It needs no balance, so it works when Bitunix cannot be reached: the
    daily loss limit is never skipped for want of an answer.
    """
    now = now or datetime.now(timezone.utc)
    midnight = day_start(now, store.settings["TIMEZONE"])
    return max(Decimal(0), -await store.realised_pnl(Book.OWNER, mode=mode, since=midnight))


async def load_account(broker, store, *, auto_trades_tonight: int = 0, now: datetime | None = None) -> Account:
    """Gather what the guards need: balance, open pairs, the pause switch, today's loss.

    Raises `MarketError` when the broker is the live one and Bitunix cannot
    tell the balance.
    """
    return Account(
        free_balance=await broker.balance(),
        open_pairs=frozenset(trade.pair for trade in await broker.positions()),
        paused=await store.is_paused(),
        loss_today=await loss_today(store, broker.mode, now),
        auto_trades_tonight=auto_trades_tonight,
    )
