"""Parser tests: the brief's sample posts, then variations on them."""

from decimal import Decimal as D

import pytest

from kestrel.models import Direction, EntryKind
from kestrel.parser import mentioned_pairs, names_a_pair, normalize_pair, parse_post, stated_levels, stated_parts


def signal_from(text, known_symbols=None):
    """Parse a post that must be a signal and return the signal."""
    result = parse_post(text, known_symbols)
    assert result.signal is not None, f"not a signal: {result.reason}"
    return result.signal


# --------------------------------------------------------------------------
# The brief's samples
# --------------------------------------------------------------------------

def test_sample_signal(sample):
    signal = signal_from(sample("signal_ake_long.txt"))
    assert signal.pair == "AKEUSDT"   # not HOMEUSDT from "still holding home/usdt"
    assert signal.direction is Direction.LONG
    assert signal.entry_kind is EntryKind.MARKET
    assert signal.entry_price is None
    assert signal.take_profits == (D("0.4"),)
    assert signal.stop_loss == D("0.002")
    assert signal.leverage == 5
    assert signal.amount is None


def test_sample_update_is_not_a_signal(sample):
    text = sample("update_ake.txt")
    assert parse_post(text).signal is None
    # ...but it can be matched to an open position and forwarded as information.
    assert mentioned_pairs(text, ["BTCUSDT", "AKEUSDT"]) == ["AKEUSDT"]


def test_sample_promo_is_not_a_signal(sample):
    text = sample("promo.txt")
    assert parse_post(text).signal is None
    assert mentioned_pairs(text, ["AKEUSDT"]) == []


@pytest.mark.parametrize("text", ["", "   \n\n ", "🔥🔥🔥", None])
def test_image_only_or_empty_post_is_not_a_signal(text):
    result = parse_post(text)
    assert result.signal is None
    assert result.reason == "empty post"


def test_manual_caption_from_the_brief():
    signal = signal_from("AKE long entry cmp tp 0.4 sl 0.002 lev 5 amt 10")
    assert signal.pair == "AKEUSDT"
    assert signal.direction is Direction.LONG
    assert signal.entry_kind is EntryKind.MARKET
    assert signal.take_profits == (D("0.4"),)
    assert signal.stop_loss == D("0.002")
    assert signal.leverage == 5
    assert signal.amount == D("10")


# --------------------------------------------------------------------------
# Variations: direction and missing fields
# --------------------------------------------------------------------------

def test_short_signal():
    signal = signal_from("Btc/usdt\nShort position\nEntry 65000\nTp 62000\nSl 66500\nLeverage 10x")
    assert signal.pair == "BTCUSDT"
    assert signal.direction is Direction.SHORT
    assert signal.entry_kind is EntryKind.PRICE
    assert signal.entry_price == D("65000")
    assert signal.take_profits == (D("62000"),)
    assert signal.stop_loss == D("66500")
    assert signal.leverage == 10


@pytest.mark.parametrize("word, direction", [
    ("Long", Direction.LONG), ("LONG", Direction.LONG), ("buy", Direction.LONG),
    ("Short", Direction.SHORT), ("SELL", Direction.SHORT), ("Buy/Long", Direction.LONG),
])
def test_direction_words(word, direction):
    assert signal_from(f"Ake/usdt\n{word}\nEntry cmp").direction is direction


def test_only_pair_and_direction_are_required():
    signal = signal_from("Ake/usdt\nLong position")
    assert signal.entry_kind is None
    assert signal.take_profits == ()
    assert signal.stop_loss is None
    assert signal.leverage is None


def test_missing_sl():
    signal = signal_from("Ake/usdt\nLong position\nEntry Cmp\nTp 0.4\nLeverage 5x")
    assert signal.stop_loss is None
    assert signal.take_profits == (D("0.4"),)
    assert signal.leverage == 5


def test_missing_tp():
    signal = signal_from("Ake/usdt\nLong position\nEntry Cmp\nSl 0.002\nLeverage 5x")
    assert signal.take_profits == ()
    assert signal.stop_loss == D("0.002")


def test_missing_leverage():
    signal = signal_from("Ake/usdt\nLong position\nEntry Cmp\nTp 0.4\nSl 0.002")
    assert signal.leverage is None


def test_missing_entry_is_left_unstated():
    signal = signal_from("Ake/usdt\nLong position\nTp 0.4\nSl 0.002")
    assert signal.entry_kind is None


# --------------------------------------------------------------------------
# Variations: entry
# --------------------------------------------------------------------------

@pytest.mark.parametrize("line", ["Entry Cmp", "entry: MARKET", "Entry now", "Entry - cmp"])
def test_market_entry_words(line):
    assert signal_from(f"Ake/usdt\nLong\n{line}").entry_kind is EntryKind.MARKET


def test_price_entry():
    signal = signal_from("Ake/usdt\nLong position\nEntry 0.0026\nTp 0.004\nSl 0.002")
    assert signal.entry_kind is EntryKind.PRICE
    assert signal.entry_price == D("0.0026")
    assert signal.entry_low is None and signal.entry_high is None


@pytest.mark.parametrize("line", [
    "Entry 0.0026-0.0027", "Entry: 0.0026 - 0.0027", "Entry 0.0027 – 0.0026", "entry 0.0026 to 0.0027",
])
def test_range_entry_uses_the_midpoint(line):
    signal = signal_from(f"Ake/usdt\nLong position\n{line}\nSl 0.002")
    assert signal.entry_kind is EntryKind.RANGE
    assert signal.entry_low == D("0.0026")
    assert signal.entry_high == D("0.0027")
    assert signal.entry_price == D("0.00265")


def test_entry_after_at():
    signal = signal_from("AKE long at 0.0026 tp 0.004 sl 0.002")
    assert signal.entry_kind is EntryKind.PRICE
    assert signal.entry_price == D("0.0026")


# --------------------------------------------------------------------------
# Variations: take profits
# --------------------------------------------------------------------------

@pytest.mark.parametrize("tp_lines", [
    "TP1 0.4\nTP2 0.5\nTP3 0.6",
    "Tp 1: 0.4\nTp 2: 0.5\nTp 3: 0.6",
    "TP: 0.4, 0.5, 0.6",
    "Tp 0.4 - 0.5 - 0.6",
    "tp1 0.4 tp2 0.5 tp3 0.6",
    "Targets:\n0.4\n0.5\n0.6",
    "Take profit\n1) 0.4\n2) 0.5\n3) 0.6",
    "Targets\n🎯 0.4\n🎯 0.5\n🎯 0.6",
    "Target 1️⃣ 0.4\nTarget 2️⃣ 0.5\nTarget 3️⃣ 0.6",
])
def test_multiple_take_profits_are_all_kept_in_order(tp_lines):
    signal = signal_from(f"Ake/usdt\nLong position\nEntry cmp\n{tp_lines}\nSl 0.002\nLeverage 5x")
    assert signal.take_profits == (D("0.4"), D("0.5"), D("0.6"))
    assert signal.stop_loss == D("0.002")
    assert signal.leverage == 5


def test_tp_that_is_a_whole_number():
    assert signal_from("Home/usdt\nLong\nTp 1\nSl 0.02").take_profits == (D("1"),)
    assert signal_from("Home/usdt\nLong\nTp 10\nSl 0.02").take_profits == (D("10"),)
    assert signal_from("Home/usdt\nLong\nTp 1.5\nSl 0.02").take_profits == (D("1.5"),)


def test_percent_tp_is_not_a_price():
    signal = signal_from("Ake/usdt\nLong position\nTp 40%\nSl 0.002")
    assert signal.take_profits == ()
    assert signal.stop_loss == D("0.002")


def test_tp_mentioned_in_a_later_block_is_not_added():
    text = "Ake/usdt\nLong position\nTp 0.4\nSl 0.002\n\nHome/usdt tp 0.6 hit 🔥"
    assert signal_from(text).take_profits == (D("0.4"),)


# --------------------------------------------------------------------------
# Variations: leverage
# --------------------------------------------------------------------------

@pytest.mark.parametrize("line", [
    "Leverage 5x", "leverage: 5", "Lev 5", "lev: x5", "5x", "x5", "Leverage: 5X",
    "Leverage cross 5x", "Use 5x leverage",
])
def test_leverage_formats(line):
    assert signal_from(f"Ake/usdt\nLong position\nEntry cmp\n{line}").leverage == 5


def test_leverage_is_not_mistaken_for_a_price():
    signal = signal_from("Ake/usdt long 20x\nTp 0.4\nSl 0.002")
    assert signal.leverage == 20
    assert signal.take_profits == (D("0.4"),)


# --------------------------------------------------------------------------
# Variations: pair formats and anchoring
# --------------------------------------------------------------------------

@pytest.mark.parametrize("written", [
    "Ake/usdt", "AKE-USDT", "ake usdt", "$AKE", "AKEUSDT", "#AKE/USDT", "ake / usdt",
    "AKEUSDT.P", "Ake/ustd", "🔥 AKE/USDT 🔥",
])
def test_pair_formats_all_normalise(written):
    assert signal_from(f"{written}\nLong position\nEntry cmp").pair == "AKEUSDT"
    assert normalize_pair(written) == "AKEUSDT"


def test_normalize_pair_accepts_a_bare_coin():
    assert normalize_pair("ake") == "AKEUSDT"
    assert normalize_pair(" Ake ") == "AKEUSDT"
    assert normalize_pair("1000pepe/usdt") == "1000PEPEUSDT"
    assert normalize_pair("long position") is None
    assert normalize_pair("0.4") is None


def test_pair_and_direction_on_one_line():
    assert signal_from("AKE/USDT LONG\nEntry cmp").pair == "AKEUSDT"
    assert signal_from("Long ake/usdt\nEntry cmp").pair == "AKEUSDT"
    assert signal_from("#AKE long 5x").pair == "AKEUSDT"
    assert signal_from("Short BTC").pair == "BTCUSDT"


def test_pair_below_the_direction():
    assert signal_from("Long position\nAke/usdt\nEntry cmp").pair == "AKEUSDT"


def test_nearest_pair_wins_even_without_blank_lines():
    text = "still holding home/usdt\nNew signal\nAke/usdt\nLong position\nEntry cmp"
    assert signal_from(text).pair == "AKEUSDT"


def test_blank_lines_between_every_part():
    text = "👉 still holding home/usdt\n\nNew singal\n\nAke/usdt\n\nLong position\n\nEntry cmp\n\nTp 0.4\n\nSl 0.002"
    signal = signal_from(text)
    assert signal.pair == "AKEUSDT"
    assert signal.take_profits == (D("0.4"),)
    assert signal.stop_loss == D("0.002")


def test_values_above_the_signal_are_ignored():
    text = "Home/usdt tp 1 hit 🔥 sl moved to 0.03\nNew signal\nAke/usdt\nLong position\nEntry cmp"
    signal = signal_from(text)
    assert signal.pair == "AKEUSDT"
    assert signal.take_profits == ()
    assert signal.stop_loss is None


def test_bare_coin_on_its_own_line():
    assert signal_from("Ake\nLong position\nEntry cmp").pair == "AKEUSDT"


def test_bare_coin_must_be_listed_when_the_symbol_list_is_known():
    known = {"AKEUSDT", "BTCUSDT"}
    assert signal_from("AKE long entry cmp", known).pair == "AKEUSDT"
    assert parse_post("Long setup loading", known).signal is None
    assert parse_post("XYZ long entry cmp", known).signal is None


def test_full_pair_is_kept_even_when_not_listed():
    # The card will say "not tradable on Bitunix"; the parser still reports it.
    assert signal_from("Xyz/usdt\nLong position", {"AKEUSDT"}).pair == "XYZUSDT"


def test_everyday_words_are_not_coins():
    assert parse_post("Long position").signal is None
    assert parse_post("Long now guys").signal is None
    assert parse_post("Buy now").signal is None


# --------------------------------------------------------------------------
# Variations: typos, casing, spacing, odd characters
# --------------------------------------------------------------------------

def test_typos_in_labels_and_words():
    text = "New singal\n\nake/usdt\nLonng position\nEntery cmp\nTP 0.4\nStoploss 0.002\nLeverge 5x"
    signal = signal_from(text)
    assert signal.pair == "AKEUSDT"
    assert signal.direction is Direction.LONG
    assert signal.entry_kind is EntryKind.MARKET
    assert signal.take_profits == (D("0.4"),)
    assert signal.stop_loss == D("0.002")
    assert signal.leverage == 5


def test_casing_spacing_and_punctuation():
    text = "  AKE / USDT  \n  SHORT   POSITION\nENTRY :  0.0030\nTP:0.002\nSL=0.0035\nLEVERAGE : 5 X"
    signal = signal_from(text)
    assert signal.pair == "AKEUSDT"
    assert signal.direction is Direction.SHORT
    assert signal.entry_price == D("0.003")
    assert signal.take_profits == (D("0.002"),)
    assert signal.stop_loss == D("0.0035")
    assert signal.leverage == 5


def test_emoji_and_bold_unicode_letters():
    text = "🚀 𝗔𝗞𝗘/𝗨𝗦𝗗𝗧 🚀\n🟢 𝗟𝗼𝗻𝗴\n📍 Entry: CMP\n🎯 TP: 0.4\n🛑 SL: 0.002\n⚡ Leverage: 5x"
    signal = signal_from(text)
    assert signal.pair == "AKEUSDT"
    assert signal.direction is Direction.LONG
    assert signal.take_profits == (D("0.4"),)
    assert signal.stop_loss == D("0.002")
    assert signal.leverage == 5


def test_stop_loss_labels():
    for label in ("Sl", "SL:", "Stop loss", "stop-loss", "Stoploss", "Stop", "S/L"):
        assert signal_from(f"Ake/usdt\nLong\n{label} 0.002").stop_loss == D("0.002"), label


def test_number_formats():
    signal = signal_from("Btc/usdt\nLong\nEntry 65,000\nTp 66,500.5\nSl $63,000")
    assert signal.entry_price == D("65000")
    assert signal.take_profits == (D("66500.5"),)
    assert signal.stop_loss == D("63000")

    signal = signal_from("Ake/usdt\nLong\nTp 0,4\nSl 0,002")   # decimal comma
    assert signal.take_profits == (D("0.4"),)
    assert signal.stop_loss == D("0.002")


def test_numbers_in_commentary_are_not_values():
    text = (
        "Ake/usdt\nLong position\n"
        "Non-stop pump for 3 days\n"
        "Enter in 2 parts\n"
        "Target will hit in 4 hours\n"
        "Tp 0.4 in 2 days\n"
        "Sl 0.002 (3% risk) keep it tight for 5 hours\n"
        "Leverage is risky, max 3 trades\n"
    )
    signal = signal_from(text)
    assert signal.entry_kind is None
    assert signal.take_profits == (D("0.4"),)
    assert signal.stop_loss == D("0.002")
    assert signal.leverage is None


def test_words_allowed_between_a_label_and_its_value():
    signal = signal_from("Ake/usdt\nLong\nEntry price: 0.0026\nTp at 0.004 and 0.005\nStop loss below 0.002")
    assert signal.entry_price == D("0.0026")
    assert signal.take_profits == (D("0.004"), D("0.005"))
    assert signal.stop_loss == D("0.002")
    assert signal_from("Ake/usdt\nLong\nEntry (cmp/market)").entry_kind is EntryKind.MARKET


def test_a_celebration_is_not_a_targets_heading():
    signal = signal_from("Ake/usdt\nLong\nTargets smashed 🔥\n9000\nSl 0.002")
    assert signal.take_profits == ()


def test_one_line_signal():
    signal = signal_from("ake/usdt long entry 0.0026 tp 0.004 sl 0.002 lev 5")
    assert signal.entry_price == D("0.0026")
    assert signal.take_profits == (D("0.004"),)
    assert signal.stop_loss == D("0.002")
    assert signal.leverage == 5


# --------------------------------------------------------------------------
# Things that must not become signals
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "It has been a long week traders, still holding home/usdt",
    "Home/usdt is a long term hold",
    "Don't sell home/usdt",
    "Closed long on home/usdt, nice profit",
    "We are waiting for the market to settle before we buy anything, home/usdt still good",
    "Home/usdt tp 1 hit 🔥🔥",
    "Good morning traders",
])
def test_ordinary_talk_is_not_a_signal(text):
    assert parse_post(text).signal is None


def test_reason_says_what_is_missing():
    assert parse_post("Ake/usdt\nEntry cmp\nTp 0.4").reason.startswith("no direction")
    assert parse_post("Long position\nEntry cmp").reason.startswith("direction found")


def test_link_text_is_ignored():
    text = "Long position\nEntry cmp\nhttps://www.bitunix.com/trade/akeusdt"
    assert parse_post(text).signal is None


# --------------------------------------------------------------------------
# Inferred direction: no long/short word, read from TP and SL
# --------------------------------------------------------------------------

def test_direction_is_inferred_long_when_tp_is_above_sl():
    signal = signal_from("Ain/usdt\nMorning food\nEntry Cmp\nTp 0.5\nSl 0.083\nLeverage 7")
    assert signal.pair == "AINUSDT"
    assert signal.direction is Direction.LONG
    assert signal.direction_inferred and not signal.pair_inferred
    assert signal.is_inferred
    assert signal.entry_kind is EntryKind.MARKET
    assert signal.leverage == 7


def test_direction_is_inferred_short_when_tp_is_below_sl():
    signal = signal_from("Btc/usdt\nEntry 65000\nTp 62000\nSl 66500")
    assert signal.direction is Direction.SHORT
    assert signal.direction_inferred


def test_a_stated_direction_is_never_marked_inferred():
    signal = signal_from("Ain/usdt\nLong position\nEntry Cmp\nTp 0.5\nSl 0.083")
    assert not signal.direction_inferred
    assert not signal.pair_inferred
    assert not signal.is_inferred


def test_blank_line_between_the_pair_and_its_values():
    signal = signal_from("Ain/usdt\n\nMorning food\nEntry Cmp\nTp 0.5\nSl 0.083")
    assert (signal.pair, signal.direction, signal.direction_inferred) == ("AINUSDT", Direction.LONG, True)


def test_inferred_direction_uses_the_pair_line_nearest_the_values():
    text = "Home/usdt\nTp hit 🔥\n\nAin/usdt\nEntry Cmp\nTp 0.5\nSl 0.083"
    assert signal_from(text).pair == "AINUSDT"


@pytest.mark.parametrize("text", [
    "Ain/usdt\nEntry Cmp\nTp 0.5",                          # no SL
    "Ain/usdt\nEntry Cmp\nSl 0.083",                        # no TP
    "Ain/usdt\nEntry Cmp\nTp 0.5\nSl 0.5",                  # TP equal to SL
    "Ain/usdt\nEntry Cmp\nTp 0.5, 0.05\nSl 0.083",          # TPs on both sides of the SL
    "Ain/usdt\nEntry 0.9\nTp 0.5\nSl 0.083",                # entry is not between SL and TP
    "Ain/usdt tp 0.5 hit 🔥 sl 0.083 was close",            # pair is not on a line of its own
    "Ain\nEntry Cmp\nTp 0.5\nSl 0.083",                     # bare coin name is too weak
    "Omo🔥🔥\nCheck out your profit\nTp 0.5\nSl 0.092",     # no pair at all
])
def test_direction_is_not_inferred_without_solid_evidence(text):
    result = parse_post(text)
    assert result.signal is None
    assert result.reason.startswith("no direction")


# --------------------------------------------------------------------------
# Inferred pair and direction: a coin name starting a line, then TP and SL
# --------------------------------------------------------------------------

LISTED = {"JCTUSDT", "AINUSDT", "BTCUSDT"}


def test_a_coin_name_starting_a_line_gives_the_pair_and_the_levels_the_direction():
    signal = signal_from("Morning food again\nJct is showing a powerful demand\nTp 0.6\nSl 0.001720\n"
                         "Leverage 6x\n\nDon't miss out", LISTED)
    assert (signal.pair, signal.direction) == ("JCTUSDT", Direction.LONG)
    assert signal.pair_inferred and signal.direction_inferred
    assert (signal.take_profits, signal.stop_loss, signal.leverage) == ((D("0.6"),), D("0.00172"), 6)


def test_a_coin_name_with_tp_below_sl_is_a_short():
    signal = signal_from("Btc looking weak\nEntry 65000\nTp 62000\nSl 66500", LISTED)
    assert (signal.pair, signal.direction) == ("BTCUSDT", Direction.SHORT)
    assert signal.pair_inferred and signal.direction_inferred


@pytest.mark.parametrize("text, known", [
    ("Jct is showing a powerful demand\nTp 0.6\nSl 0.00172", None),          # no list to check the coin
    ("Doge is showing a powerful demand\nTp 0.6\nSl 0.00172", LISTED),       # not a coin Bitunix lists
    ("The jct chart is strong\nTp 0.6\nSl 0.00172", LISTED),                 # the coin does not start the line
    ("Jct is showing a powerful demand\nTp 0.6", LISTED),                    # no SL
    ("Tp 0.6\nSl 0.00172\nJct is showing a powerful demand", LISTED),        # TP and SL are not below it
    ("Jct is showing a powerful demand\n\nTp 0.6\nSl 0.00172", LISTED),      # ...nor in its paragraph
    ("Jct tp hit 🔥\nTp 0.6\nSl 0.00172", LISTED),                           # a result: hit
    ("Jct 🔥🔥\nCheck out your profit\nTp 0.6\nSl 0.00172", LISTED),         # a result: profit
    ("Jct closed in profit\nTp 0.6\nSl 0.00172", LISTED),                    # a result: closed
    ("Still holding ain/usdt\n\nJct is strong\nTp 0.6\nSl 0.00172", LISTED),   # a pair is written out
])
def test_a_coin_name_needs_a_listed_coin_and_levels_below_and_no_result_words(text, known):
    result = parse_post(text, known)
    assert result.signal is None
    assert result.reason.startswith("no direction")


# --------------------------------------------------------------------------
# Inferred pair: a direction, and one pair somewhere else in the post
# --------------------------------------------------------------------------

def test_pair_is_inferred_when_it_is_the_only_one_in_the_post():
    text = (
        "Eth/usdt previous hit Sl after little movement\n\n"
        "👉👉Long position\n\n"
        "Good entry currently\nTp 2300\nSl 1930\nLeverage 30x"
    )
    signal = signal_from(text)
    assert signal.pair == "ETHUSDT"
    assert signal.direction is Direction.LONG
    assert signal.pair_inferred and not signal.direction_inferred
    assert signal.is_inferred
    assert signal.entry_kind is EntryKind.MARKET   # "currently" means now
    assert signal.take_profits == (D("2300"),)
    assert signal.stop_loss == D("1930")
    assert signal.leverage == 30


def test_inferred_pair_reads_values_from_the_direction_line_down():
    # The old SL in the sentence about the pair must not become this signal's SL.
    text = "Eth/usdt previous hit Sl 2070 after little movement\n\nLong position\n\nTp 2300\nSl 1930"
    assert signal_from(text).stop_loss == D("1930")


def test_a_pair_beside_the_direction_is_never_marked_inferred():
    assert not signal_from("Long position\nEth/usdt\nTp 2300\nSl 2070").pair_inferred
    assert not signal_from("Eth/usdt\n\nLong position\n\nTp 2300").pair_inferred


def test_a_holding_note_becomes_an_inferred_pair_that_waits_for_approval():
    signal = signal_from("👉 still holding home/usdt\n\nNew singal\n\nLong position\nEntry cmp")
    assert signal.pair == "HOMEUSDT"
    assert signal.is_inferred


@pytest.mark.parametrize("text", [
    "Eth/usdt and btc/usdt both moving\n\nLong position\n\nTp 2300",   # two pairs: which one?
    "The market is moving\n\nLong position\n\nTp 2300",                # no pair
])
def test_pair_is_not_inferred_when_the_post_names_none_or_several(text):
    result = parse_post(text)
    assert result.signal is None
    assert result.reason.startswith("direction found")


def test_the_same_pair_written_twice_counts_as_one():
    text = "Eth/usdt previous hit sl, $ETH is still strong\n\nLong position\n\nTp 2300\nSl 1930"
    assert signal_from(text).pair == "ETHUSDT"


def test_currently_means_a_market_entry():
    assert signal_from("Ake/usdt\nLong\nGood entry currently").entry_kind is EntryKind.MARKET
    assert normalize_pair("$AKEUSDT") == "AKEUSDT"


# --------------------------------------------------------------------------
# mentioned_pairs
# --------------------------------------------------------------------------

def test_mentioned_pairs():
    open_pairs = ["AKEUSDT", "HOMEUSDT"]
    assert mentioned_pairs("👉 still holding home/usdt", open_pairs) == ["HOMEUSDT"]
    assert mentioned_pairs("$AKE and HOMEUSDT both flying", open_pairs) == open_pairs
    assert mentioned_pairs("Take profits now", open_pairs) == []   # "take" is not AKE
    assert mentioned_pairs(None, open_pairs) == []


# --------------------------------------------------------------------------
# stated_parts: what a manual trade says when it is not a whole signal
# --------------------------------------------------------------------------

def test_stated_parts_finds_the_pair_or_the_direction_a_text_does_state():
    known = {"AKEUSDT", "ETHUSDT"}
    assert stated_parts("AKE entry cmp tp 0.4 sl 0.002", known) == ("AKEUSDT", None)
    assert stated_parts("long entry cmp tp 0.4", known) == (None, Direction.LONG)
    assert stated_parts("sell entry cmp tp 0.4", known) == (None, Direction.SHORT)
    assert stated_parts("tp 0.4 sl 0.002", known) == (None, None)
    assert stated_parts("", known) == (None, None)
    assert stated_parts(None) == (None, None)


def test_stated_parts_never_guesses_between_two_coins():
    known = {"AKEUSDT", "ETHUSDT"}
    assert stated_parts("ake eth tp 0.4 short", known) == (None, Direction.SHORT)
    assert stated_parts("ake/usdt and eth tp 0.4", known) == ("AKEUSDT", None)   # written in full wins
    assert stated_parts("doge tp 0.4", known) == (None, None)                    # not a coin Bitunix lists
    assert stated_parts("doge/usdt tp 0.4", known) == ("DOGEUSDT", None)         # in full: the card will say so


# --------------------------------------------------------------------------
# Update posts: the levels they repeat
# --------------------------------------------------------------------------

def test_an_update_that_names_no_pair_still_gives_its_levels(sample):
    text = sample("real/update_check_profit.txt")
    assert stated_levels(text) == ((D("0.5"),), D("0.092"))   # "Sl 0.09200" is the same price as 0.092
    assert names_a_pair(text) is False


def test_an_update_with_a_take_profit_only(sample):
    text = sample("real/update_20000_hit.txt")
    assert stated_levels(text) == ((D("0.6"),), None)          # the "20,000%" is not a level
    assert names_a_pair(text) is False


def test_a_post_with_no_levels_gives_none(sample):
    assert stated_levels(sample("real/promo_whales.txt")) == ((), None)


@pytest.mark.parametrize("text, named", [
    ("Ake/usdt tp hit 🔥", True),
    ("AKEUSDT smashed it", True),
    ("$AKE flying", True),
    ("Ake 🔥🥷🔥", False),             # a bare coin name is too weak to count
    ("Check out your profit", False),
    ("", False),
])
def test_whether_a_post_writes_out_a_pair(text, named):
    assert names_a_pair(text) is named
