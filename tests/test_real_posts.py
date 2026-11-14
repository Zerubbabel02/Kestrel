"""Real posts from the channel, kept in tests/samples/real/.

Each file is one post, saved exactly as it was published. When the parser
misreads a new post: save the post there, add what it should give to
EXPECTED below, watch this test fail, then fix the parser.
"""

from decimal import Decimal as D

import pytest

from kestrel.models import Direction, EntryKind, Signal
from kestrel.parser import parse_post

from conftest import SAMPLES

LONG, MARKET = Direction.LONG, EntryKind.MARKET

# File name -> the signal it must give, or None when it is not a signal.
EXPECTED = {
    # Promotions and adverts.
    "promo_singapore.txt": None,
    "promo_whales.txt": None,
    "promo_smartx.txt": None,

    # Updates about earlier calls. They repeat a TP or SL but name no pair.
    "update_20000_hit.txt": None,
    "update_check_profit.txt": None,

    # Signals in the channel's usual shape.
    "signal_ake.txt": Signal(
        "AKEUSDT", LONG, entry_kind=MARKET, take_profits=(D("0.4"),), stop_loss=D("0.002"), leverage=5,
    ),
    "signal_home.txt": Signal(
        "HOMEUSDT", LONG, take_profits=(D("0.5"),), stop_loss=D("0.0047"), leverage=7,
    ),
    "signal_eth_20x.txt": Signal(
        "ETHUSDT", LONG, take_profits=(D("2300"),), stop_loss=D("2070"), leverage=20,
    ),
    "signal_ta.txt": Signal(
        "TAUSDT", LONG, entry_kind=MARKET, take_profits=(D("0.5"),), stop_loss=D("0.092"), leverage=6,
    ),

    # No "long" or "short" anywhere: the direction comes from TP being above SL.
    "signal_ain_no_direction.txt": Signal(
        "AINUSDT", LONG, entry_kind=MARKET, take_profits=(D("0.5"),), stop_loss=D("0.083"), leverage=7,
        direction_inferred=True,
    ),

    # The pair is inside a sentence, two paragraphs above "Long position".
    "signal_eth_30x_pair_in_sentence.txt": Signal(
        "ETHUSDT", LONG, entry_kind=MARKET, take_profits=(D("2300"),), stop_loss=D("1930"), leverage=30,
        pair_inferred=True,
    ),
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_real_post(name, sample):
    result = parse_post(sample(f"real/{name}"))
    assert result.signal == EXPECTED[name], result.reason


def test_every_real_post_has_an_expected_result():
    saved = {path.name for path in (SAMPLES / "real").glob("*.txt")}
    assert saved == set(EXPECTED)


def test_only_the_two_unusual_posts_are_marked_inferred():
    inferred = {name for name, signal in EXPECTED.items() if signal and signal.is_inferred}
    assert inferred == {"signal_ain_no_direction.txt", "signal_eth_30x_pair_in_sentence.txt"}
