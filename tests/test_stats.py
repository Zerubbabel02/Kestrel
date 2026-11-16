"""Statistics and export tests. Plain functions: trades in, numbers and text out."""

import csv
import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from kestrel.models import (
    Book,
    Direction,
    EntryKind,
    ExitReason,
    PriceRange,
    Signal,
    SignalRecord,
    Trade,
    TradeStatus,
)
from kestrel.stats import (
    SMALL_SAMPLE,
    Summary,
    best_and_worst,
    signals_csv,
    stats_text,
    summarise,
    trades_csv,
)

OPENED = datetime(2026, 11, 14, 9, 30, tzinfo=timezone.utc)


def a_trade(pnl=None, reason=ExitReason.TP, **changes) -> Trade:
    """A paper long on ETH. With `pnl` it is closed with that result; without, it is still open."""
    values = dict(
        id=1, signal_id=4, book=Book.OWNER, mode="paper", status=TradeStatus.OPEN,
        pair="ETHUSDT", direction=Direction.LONG, leverage=5, quantity=D("0.012"),
        entry_kind=EntryKind.MARKET, limit_price=None,
        take_profit=D("2100"), stop_loss=D("1900"), mmr=D("0.003"), margin=D("4.8"),
        created_at=OPENED, checked_at=OPENED, opened_at=OPENED,
        fill_price=D("2000"), entry_fee=D("0.0144"), liquidation_price=D("1604.8144433299899"),
    )
    if pnl is not None:
        values.update(status=TradeStatus.CLOSED, closed_at=OPENED + timedelta(hours=2),
                      exit_price=D("2100"), exit_fee=D("0.01512"), exit_reason=reason, pnl=D(pnl))
    values.update(changes)
    return Trade(**values)


def read(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text)))


# --------------------------------------------------------------------------
# The numbers
# --------------------------------------------------------------------------

def test_no_trades_give_an_empty_summary():
    empty = summarise([])
    assert empty == Summary() and empty.closed == 0
    assert empty.win_rate is None and empty.expectancy is None      # nothing to divide by


def test_wins_losses_and_averages():
    summary = summarise([
        a_trade("2"), a_trade("4"), a_trade("-1.5", ExitReason.SL), a_trade("-0.5", ExitReason.SL),
        a_trade("-4.8144", ExitReason.LIQUIDATION),
    ])
    assert (summary.closed, summary.wins, summary.losses) == (5, 2, 3)
    assert summary.total == D("-0.8144")
    assert summary.average_win == D("3")
    assert summary.average_loss.quantize(D("0.0001")) == D("-2.2715")     # -6.8144 over three losses
    assert summary.win_rate == D("40")
    assert summary.expectancy == D("-0.16288")
    assert summary.exits == {"tp": 2, "sl": 2, "liquidation": 1}


def test_only_closed_trades_are_counted():
    still_open = a_trade()
    waiting = a_trade(status=TradeStatus.PENDING, opened_at=None, fill_price=None)
    cancelled = a_trade(status=TradeStatus.CANCELLED, closed_at=OPENED)
    summary = summarise([still_open, waiting, cancelled, a_trade("1")])
    assert (summary.closed, summary.wins, summary.total) == (1, 1, D("1"))


def test_a_trade_that_ends_on_exactly_zero_is_neither_a_win_nor_a_loss():
    summary = summarise([a_trade("0", ExitReason.MANUAL), a_trade("1")])
    assert (summary.closed, summary.wins, summary.losses) == (2, 1, 0)
    assert summary.win_rate == D("50") and summary.average_loss is None


# --------------------------------------------------------------------------
# The /stats message
# --------------------------------------------------------------------------

def text_for(owner=(), baseline=(), **options) -> list[str]:
    values = {"mode": "paper", "channel_signals": 9, "manual_signals": 2, **options}
    return stats_text(owner=summarise(owner), baseline=summarise(baseline), **values).splitlines()


def test_the_two_books_are_shown_apart_and_each_leads_with_its_closed_trades():
    lines = text_for(
        owner=[a_trade("2"), a_trade("-1", ExitReason.SL), a_trade("0", ExitReason.TIMEOUT)],
        baseline=[a_trade("-1.23", ExitReason.SL, book=Book.BASELINE)],
        owner_open=2, baseline_open=4,
    )
    assert lines == [
        "📈 <b>Statistics</b> · <code>PAPER</code>",
        "Signals: 9 from the channel, 2 manual",
        "",
        "<b>Your trades: 3 closed trades</b>",
        "<code>├ Record      </code>1 won, 1 lost, 1 broke even (win rate 33%)",
        "<code>├ Avg win     </code>+2.00 USDT",
        "<code>├ Avg loss    </code>−1.00 USDT",
        "<code>├ Total       </code>+1.00 USDT after fees",
        "<code>├ Expectancy  </code>+0.33 USDT per trade",
        "<code>├ Ended       </code>1 SL, 1 timed out, 1 TP",
        "<code>└ Still open  </code>2",
        "",
        "<b>Baseline: 1 closed trade</b>",
        "<i>Every channel signal, traded with the default settings.</i>",
        "<code>├ Record      </code>0 won, 1 lost (win rate 0%)",
        "<code>├ Avg win     </code>none yet",
        "<code>├ Avg loss    </code>−1.23 USDT",
        "<code>├ Total       </code>−1.23 USDT after fees",
        "<code>├ Expectancy  </code>−1.23 USDT per trade",
        "<code>├ Ended       </code>1 SL",
        "<code>└ Still open  </code>4",
        "",
        f"⚠️ Fewer than {SMALL_SAMPLE} closed trades is a small sample. These numbers say little yet.",
    ]


def test_the_small_sample_note_goes_once_there_are_enough_closed_trades():
    enough = [a_trade("1")] * SMALL_SAMPLE
    assert "small sample" in text_for(owner=enough[:-1])[-1]
    assert "small sample" not in "\n".join(text_for(owner=enough))
    assert "small sample" not in "\n".join(text_for(baseline=enough))     # either book will do
    assert text_for(owner=enough, mode="live")[0] == "📈 <b>Statistics</b> · <code>LIVE</code>"


# --------------------------------------------------------------------------
# The export
# --------------------------------------------------------------------------

def test_the_signals_file_has_one_row_per_signal_and_keeps_the_post_whole():
    post = 'Ake/usdt, "new" signal\nLong position 🔥\nTp 0.4'
    full = SignalRecord(
        id=4, source="channel", channel_id=-100123, message_id=77,
        posted_at=datetime(2026, 11, 14, 10, 30, 5, tzinfo=timezone(timedelta(hours=1))),   # 09:30:05 UTC
        detected_at=OPENED + timedelta(minutes=3), edited_at=None, is_late=True, raw_text=post,
        signal=Signal(
            "AKEUSDT", Direction.LONG, entry_kind=EntryKind.RANGE, entry_price=D("0.00265"),
            entry_low=D("0.0026"), entry_high=D("0.0027"), take_profits=(D("0.4"), D("0.50")),
            stop_loss=D("0.00200"), leverage=5, direction_inferred=True,
        ),
    )
    bare = SignalRecord(id=5, source="manual", channel_id=None, message_id=None, posted_at=OPENED,
                        detected_at=OPENED, edited_at=None, is_late=False, raw_text="eth short",
                        signal=Signal("ETHUSDT", Direction.SHORT, amount=D("10")))
    first, second = read(signals_csv([full, bare]))
    assert first == {
        "signal_id": "4", "source": "channel", "channel_id": "-100123", "message_id": "77",
        "posted_at_utc": "2026-11-14 09:30:05", "detected_at_utc": "2026-11-14 09:33:00", "late": "yes",
        "pair": "AKEUSDT", "direction": "LONG", "pair_inferred": "no", "direction_inferred": "yes",
        "direction_from_sell": "no", "entry_kind": "range", "entry_price": "0.00265", "entry_low": "0.0026", "entry_high": "0.0027",
        "take_profits": "0.4 0.5", "stop_loss": "0.002", "leverage": "5", "amount": "", "post_price": "",
        "baseline": "", "best_24h": "", "worst_24h": "", "best_24h_pct": "", "worst_24h_pct": "",
        "best_72h": "", "worst_72h": "", "best_72h_pct": "", "worst_72h_pct": "", "text": post,
    }
    assert (second["source"], second["channel_id"], second["entry_kind"], second["take_profits"]) == (
        "manual", "", "", "")
    assert (second["direction"], second["amount"], second["late"]) == ("SHORT", "10", "no")


def test_the_trades_file_has_one_row_per_trade_of_either_book():
    waiting = a_trade(id=2, signal_id=None, book=Book.BASELINE, status=TradeStatus.PENDING,
                      entry_kind=EntryKind.PRICE, limit_price=D("1950"),
                      opened_at=None, fill_price=None, entry_fee=None, liquidation_price=None)
    first, second = read(trades_csv([a_trade("1.17048"), waiting], auto_ids={1}))
    assert first == {
        "trade_id": "1", "signal_id": "4", "book": "owner", "auto": "yes", "mode": "paper", "status": "closed",
        "pair": "ETHUSDT", "direction": "LONG", "leverage": "5", "quantity": "0.012",
        "entry_kind": "market", "limit_price": "", "take_profit": "2100", "stop_loss": "1900",
        "margin": "4.8", "created_at_utc": "2026-11-14 09:30:00", "opened_at_utc": "2026-11-14 09:30:00",
        "fill_price": "2000", "entry_fee": "0.0144", "liquidation_price": "1604.8144433299899",
        "closed_at_utc": "2026-11-14 11:30:00", "exit_price": "2100", "exit_fee": "0.01512",
        "exit_reason": "tp", "pnl": "1.17048",
    }
    assert (second["book"], second["auto"], second["status"], second["signal_id"], second["limit_price"]) == (
        "baseline", "no", "pending", "", "1950")
    assert (second["fill_price"], second["closed_at_utc"], second["exit_reason"], second["pnl"]) == ("", "", "", "")


def test_an_empty_export_is_still_a_file_with_its_header():
    assert signals_csv([]).splitlines() == [
        "signal_id,source,channel_id,message_id,posted_at_utc,detected_at_utc,late,pair,direction,"
        "pair_inferred,direction_inferred,direction_from_sell,entry_kind,entry_price,entry_low,entry_high,take_profits,"
        "stop_loss,leverage,amount,post_price,baseline,best_24h,worst_24h,best_24h_pct,worst_24h_pct,"
        "best_72h,worst_72h,best_72h_pct,worst_72h_pct,text"]
    assert len(trades_csv([]).splitlines()) == 1


def a_channel_record(direction=Direction.LONG, post_price=D("2000")) -> SignalRecord:
    return SignalRecord(id=8, source="channel", channel_id=-100123, message_id=90, posted_at=OPENED,
                        detected_at=OPENED, edited_at=None, is_late=False, raw_text="x",
                        signal=Signal("ETHUSDT", direction), post_price=post_price, baseline="opened")


def test_best_and_worst_are_seen_from_the_direction_of_the_signal():
    price_range = PriceRange(8, 24, high=D("2100"), low=D("1950"))
    assert best_and_worst(a_channel_record(), price_range) == [D("2100"), D("1950"), D("5.00"), D("-2.50")]
    assert best_and_worst(a_channel_record(Direction.SHORT), price_range) == [
        D("1950"), D("2100"), D("2.50"), D("-5.00")]


def test_best_and_worst_without_a_post_price_or_without_prices():
    price_range = PriceRange(8, 24, high=D("2100"), low=D("1950"))
    assert best_and_worst(a_channel_record(post_price=None), price_range) == [D("2100"), D("1950"), None, None]
    assert best_and_worst(a_channel_record(), PriceRange(8, 24, None, None)) == [None, None, None, None]
    assert best_and_worst(a_channel_record(), None) == [None, None, None, None]


def test_the_signals_file_carries_the_ledger_columns():
    ranges = {(8, 24): PriceRange(8, 24, D("2100"), D("1950")), (8, 72): PriceRange(8, 72, D("2300"), D("1800"))}
    [row] = read(signals_csv([a_channel_record()], ranges))
    assert (row["post_price"], row["baseline"]) == ("2000", "opened")
    assert (row["best_24h"], row["worst_24h"], row["best_24h_pct"], row["worst_24h_pct"]) == (
        "2100", "1950", "5", "-2.5")
    assert (row["best_72h"], row["worst_72h"], row["best_72h_pct"], row["worst_72h_pct"]) == (
        "2300", "1800", "15", "-10")
