"""Live broker tests: the real-order logic, against a fake Bitunix account.

Nothing here touches the network. FakeExchange (conftest.py) plays the signed
half of Bitunix and checks the signature of every request; FakeBitunix plays
the public half. The clock is moved by hand.

ETH trades at 2000, as in the other tests: 5 USDT at 5x buys 0.012 ETH (a 24
USDT position, 4.8 USDT of margin), with TP 2100 and SL 1900. Bitunix's fee
in the fake is 0.06%, so the entry fee is 0.0144 USDT.
"""

import copy
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from kestrel.brokers import bitunix as live
from kestrel.brokers.base import BrokerError
from kestrel.cards import percent, return_pct
from kestrel.brokers.bitunix import (
    BitunixClient,
    BitunixError,
    LiveBroker,
    body_text,
    covers,
    query_text,
    side_name,
    sign,
)
from kestrel.market import Market
from kestrel.models import Book, Direction, EntryKind, ExitReason, Trade, TradeStatus, plan_record
from kestrel.parser import parse_post
from kestrel.risk import Account, assess
from kestrel.store import Store

from conftest import FIXTURES, Clock, FakeExchange

START = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
ETH = "ETH long entry cmp tp 2100 sl 1900 lev 5"
ETH_LIMIT = "ETH long entry 1990 tp 2100 sl 1900 lev 5"


@asynccontextmanager
async def account(tmp_path, bitunix, exchange, **settings):
    """A live broker wired to the fakes, with ETH at 2000 and 50 USDT free on Bitunix."""
    bitunix.prices["ETHUSDT"] = "2000"
    async with await Store.open(tmp_path / "live.db") as store:
        for key, value in settings.items():
            await store.set_setting(key, str(value))
        async with Market(bitunix.client()) as market:
            clock = Clock(START)
            exchange.clock = clock
            client = BitunixClient(FakeExchange.API_KEY, FakeExchange.SECRET, client=exchange.client())
            told, alerts = [], []
            broker = new_broker(store, market, client, clock, told, alerts)
            try:
                yield SimpleNamespace(store=store, market=market, clock=clock, exchange=exchange, client=client,
                                      broker=broker, told=told, alerts=alerts)
            finally:
                await client.close()


def new_broker(store, market, client, clock, told, alerts) -> LiveBroker:
    """A live broker that writes what it reports into `told` and `alerts`. A second one plays a restart."""
    broker = LiveBroker(store, market, client, clock)

    async def tell(trade):
        told.append(trade)

    async def alert(text):
        alerts.append(text)

    broker.listeners.append(tell)
    broker.alerts.append(alert)
    return broker


async def plan(env, text=ETH):
    signal = parse_post(text, env.market.symbols).signal
    result = await assess(signal, settings=env.store.settings, market=env.market,
                          account=Account(free_balance=D(100)), manual=True)
    return result.plan


async def a_signal(env, text=ETH) -> int:
    signal = parse_post(text, env.market.symbols).signal
    return await env.store.add_signal(signal, source="manual", raw_text=text, posted_at=START, detected_at=START)


# --------------------------------------------------------------------------
# Signing and refusals
# --------------------------------------------------------------------------

def test_the_signature_follows_the_docs_recipe():
    # The example of Bitunix's docs (api-docs, common/sign), step by step.
    nonce, timestamp, key, secret = "123456", "20241120123045", "yourApiKey", "yourSecretKey"
    query = "id1uid200"
    body = '{"uid":"2899","arr":[{"id":1,"name":"maple"},{"id":2,"name":"lily"}]}'
    digest = hashlib.sha256((nonce + timestamp + key + query + body).encode("utf-8")).hexdigest()
    assert sign(nonce, timestamp, key, query, body, secret) == hashlib.sha256(
        (digest + secret).encode("utf-8")).hexdigest()
    assert query_text({"uid": "200", "id": "1"}) == "id1uid200"   # sorted by key, nothing between
    assert body_text({"uid": "2899", "arr": [{"id": 1, "name": "maple"}, {"id": 2, "name": "lily"}]}) == body


def test_the_keys_never_show():
    client = BitunixClient("my-api-key", "my-secret", client=object())
    assert "my-api-key" not in repr(client) and "my-secret" not in repr(client)
    with pytest.raises(ValueError):
        BitunixClient("", "my-secret")


async def test_signed_reads_and_orders_pass_bitunix_checks(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        wallet = await env.broker.wallet()
        assert (wallet.available, wallet.total, wallet.position_mode) == (D(50), D(50), "ONE_WAY")
        assert await env.broker.balance() == D(50)
        await env.broker.open(await plan(env))       # a POST with a body: also signed as Bitunix wants
        assert exchange.sent(live.PLACE_ORDER_PATH)


async def test_a_wrong_secret_is_refused_and_explained(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        wrong = BitunixClient(FakeExchange.API_KEY, "not-the-secret", client=exchange.client())
        with pytest.raises(BitunixError) as caught:
            await LiveBroker(env.store, env.market, wrong).wallet()
        assert caught.value.code == 10007
        assert "check BITUNIX_API_KEY and BITUNIX_SECRET_KEY in .env" in str(caught.value)
        await wrong.close()


async def test_a_refusal_says_why(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.refuse[live.ACCOUNT_PATH] = (10004, "The current ip is not in the apikey ip whitelist")
        with pytest.raises(BitunixError) as caught:
            await env.broker.wallet()
        assert str(caught.value) == ("Bitunix said: The current ip is not in the apikey ip whitelist (code 10004): "
                                     "this server's IP address is not on the API key's IP list on Bitunix")
        exchange.refuse[live.ACCOUNT_PATH] = (403, "This API key does not support this operation")
        with pytest.raises(BitunixError, match="it needs the Trade permission"):
            await env.broker.wallet()


async def test_a_read_is_tried_three_times_when_bitunix_is_out_of_reach(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.unreachable = True
        with pytest.raises(BitunixError, match="could not be reached after 3 tries"):
            await env.broker.wallet()
        with pytest.raises(BrokerError, match="could not be reached"):   # before any order went out
            await env.broker.open(await plan(env))
        assert exchange.sent(live.PLACE_ORDER_PATH) == []


# --------------------------------------------------------------------------
# Placing an order
# --------------------------------------------------------------------------

async def test_a_market_order_goes_out_isolated_with_its_tp_and_sl_attached(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        signal_id = await a_signal(env)
        trade = await env.broker.open(await plan(env), signal_id)

        assert exchange.sent(live.CHANGE_MARGIN_MODE_PATH) == [
            {"marginMode": "ISOLATION", "symbol": "ETHUSDT", "marginCoin": "USDT"}]
        assert exchange.sent(live.CHANGE_LEVERAGE_PATH) == [{"symbol": "ETHUSDT", "leverage": 5, "marginCoin": "USDT"}]
        [order] = exchange.sent(live.PLACE_ORDER_PATH)
        assert order == {   # one-way mode: no tradeSide
            "symbol": "ETHUSDT", "qty": "0.012", "side": "BUY", "orderType": "MARKET", "clientId": "k1t1",
            "tpPrice": "2100", "tpStopType": "LAST_PRICE", "tpOrderType": "MARKET",
            "slPrice": "1900", "slStopType": "MARK_PRICE", "slOrderType": "MARKET",
        }
        position = exchange.position("ETHUSDT")
        assert trade.status is TradeStatus.OPEN and trade.mode == "live"
        assert trade.client_id == "k1t1" and trade.order_id and trade.position_id == position["positionId"]
        assert (trade.fill_price, trade.quantity, trade.margin, trade.entry_fee) == (
            D(2000), D("0.012"), D("4.8"), D("0.0144"))
        assert trade.liquidation_price == D(1600)                      # Bitunix's own estimate
        assert exchange.sent(live.TPSL_PENDING_PATH)                   # the stop loss was looked for ...
        assert exchange.sent(live.POSITION_TPSL_PATH) == []            # ... and found, so nothing more was placed
        assert await env.broker.positions() == [trade]
        assert await env.store.get_trade(trade.id) == trade
        assert env.told == [] and env.alerts == []                     # the bot reports a new order itself


async def test_hedge_mode_sends_trade_side_and_settings_already_right_are_left_alone(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.position_mode = "HEDGE"
        exchange.margin_modes["ETHUSDT"], exchange.leverages["ETHUSDT"] = "ISOLATION", 5
        trade = await env.broker.open(await plan(env, "ETH short entry cmp tp 1900 sl 2100 lev 5"))
        assert exchange.sent(live.CHANGE_MARGIN_MODE_PATH) == [] and exchange.sent(live.CHANGE_LEVERAGE_PATH) == []
        [order] = exchange.sent(live.PLACE_ORDER_PATH)
        assert (order["side"], order["tradeSide"], order["clientId"]) == ("SELL", "OPEN", "k0t1")
        assert trade.direction is Direction.SHORT and trade.status is TradeStatus.OPEN


async def test_an_order_bitunix_refuses_leaves_no_trade_behind(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.refuse[live.PLACE_ORDER_PATH] = (20003, "Insufficient balance")
        with pytest.raises(BrokerError) as caught:
            await env.broker.open(await plan(env))
        assert str(caught.value) == ("Bitunix refused the order. Bitunix said: Insufficient balance (code 20003): "
                                     "the futures account does not have enough free USDT")
        assert await env.store.all_trades() == [] and await env.broker.positions() == []
        assert (await env.store.recent_events(1))[0]["kind"] == "order_refused"


async def test_an_order_whose_answer_was_lost_is_looked_up_and_never_sent_again(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.drop.add(live.PLACE_ORDER_PATH)    # Bitunix took the order, but the answer never came back
        trade = await env.broker.open(await plan(env))
        assert len(exchange.sent(live.PLACE_ORDER_PATH)) == 1
        assert exchange.sent(live.ORDER_DETAIL_PATH)[0] == {"clientId": "k0t1"}   # asked by its clientId first
        assert trade.status is TradeStatus.OPEN and trade.order_id is not None


async def test_an_order_that_never_arrived_is_not_sent_again(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.lose.add(live.PLACE_ORDER_PATH)    # the order was lost on the way
        with pytest.raises(BrokerError, match="Bitunix did not answer, and it shows no order for this trade"):
            await env.broker.open(await plan(env))
        assert len(exchange.sent(live.PLACE_ORDER_PATH)) == 1
        assert exchange.sent(live.ORDER_DETAIL_PATH) == [{"clientId": "k0t1"}] * live.FIND_TRIES
        assert await env.store.all_trades() == [] and exchange.positions == {}


async def test_bitunix_holding_a_position_kestrel_did_not_open_refuses_the_trade(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange._place_order({"symbol": "ETHUSDT", "qty": "0.01", "side": "BUY", "orderType": "MARKET",
                               "clientId": "made-in-the-app"})
        with pytest.raises(BrokerError, match="Bitunix already holds a position on ETHUSDT that Kestrel did not open"):
            await env.broker.open(await plan(env))
        assert [order["clientId"] for order in exchange.orders.values()] == ["made-in-the-app"]


# --------------------------------------------------------------------------
# The stop loss on Bitunix: the core safety rule
# --------------------------------------------------------------------------

def test_what_counts_as_a_stop_loss_for_the_whole_position():
    whole = {"slPrice": "1900", "slQty": None, "tpPrice": "2100", "tpQty": None}
    assert covers([whole], "sl", D("0.012")) and covers([whole], "tp", D("0.012"))
    part = {"slPrice": "1900", "slQty": "0.005"}
    assert not covers([part], "sl", D("0.012"))
    assert covers([part, {"slPrice": "1900", "slQty": "0.007"}], "sl", D("0.012"))
    assert not covers([{"tpPrice": "2100", "tpQty": "0.012", "slPrice": None}], "sl", D("0.012"))
    assert not covers([], "sl", D("0.012"))


async def test_a_missing_stop_loss_is_placed_on_the_position(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.attach = False                     # Bitunix took the order but kept no TP and no SL
        trade = await env.broker.open(await plan(env))
        position = exchange.position("ETHUSDT")["positionId"]
        assert exchange.sent(live.POSITION_TPSL_PATH) == [{
            "symbol": "ETHUSDT", "positionId": position,
            "slPrice": "1900", "slStopType": "MARK_PRICE", "tpPrice": "2100", "tpStopType": "LAST_PRICE",
        }]
        [stop] = exchange.stop_losses(position)
        assert stop["slQty"] is None                 # a position TP/SL: it closes whatever the position holds
        assert trade.status is TradeStatus.OPEN and env.alerts == []
        assert "sl_placed" in [event["kind"] for event in await env.store.recent_events(5)]


async def test_a_stop_loss_that_cannot_be_placed_closes_the_position(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.attach = False
        exchange.refuse[live.POSITION_TPSL_PATH] = (30029, "SL price must be less than mark price:")
        exchange.refuse[live.TPSL_PATH] = (30029, "SL price must be less than mark price:")
        trade = await env.broker.open(await plan(env))

        [alert] = env.alerts
        assert alert.startswith("🚨 <b>ETHUSDT LONG has no stop loss on Bitunix</b>, and Kestrel could not place one")
        assert "closing the position at market now (SL_FAIL_ACTION=close)" in alert
        assert len(exchange.sent(live.FLASH_CLOSE_PATH)) == 1 and exchange.positions == {}
        assert trade.status is TradeStatus.OPEN           # Bitunix confirms the close on the next look
        [closed] = await env.broker.check()
        assert closed.status is TradeStatus.CLOSED and closed.exit_reason is ExitReason.MANUAL
        assert env.told == [closed]


async def test_when_even_the_close_fails_the_owner_is_told_to_close_it_by_hand(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.attach = False
        exchange.refuse[live.POSITION_TPSL_PATH] = (10001, "Network Error")
        exchange.refuse[live.TPSL_PATH] = (10001, "Network Error")
        exchange.refuse[live.FLASH_CLOSE_PATH] = (10001, "Network Error")
        await env.broker.open(await plan(env))
        assert len(env.alerts) == 2
        assert env.alerts[1].startswith("🚨🚨 <b>Closing ETHUSDT LONG failed too</b>")
        assert "Close it in the Bitunix app <b>now</b>" in env.alerts[1]

        await env.broker.check()                     # it tries again: this time the stop loss goes on
        position = exchange.position("ETHUSDT")["positionId"]
        assert len(exchange.stop_losses(position)) == 1
        assert len(env.alerts) == 2                  # the owner is not told the same thing twice


# --------------------------------------------------------------------------
# Limit orders, and the part of one that filled
# --------------------------------------------------------------------------

async def test_a_limit_order_waits_and_its_fill_is_reported(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.fill = "none"
        trade = await env.broker.open(await plan(env, ETH_LIMIT))
        [order] = exchange.sent(live.PLACE_ORDER_PATH)
        assert (order["orderType"], order["price"], order["effect"]) == ("LIMIT", "1990", "GTC")
        assert trade.status is TradeStatus.PENDING and trade.entry_kind is EntryKind.PRICE
        assert trade.expires_at == START + timedelta(minutes=30)          # LIMIT_TTL_MIN
        assert await env.broker.check() == []                             # still waiting

        env.clock.advance(minutes=5)
        exchange.fill_order(trade.order_id)
        [filled] = await env.broker.check()
        assert filled.status is TradeStatus.OPEN and filled.fill_price == D(1990)
        assert filled.opened_at == START + timedelta(minutes=5) and filled.expires_at is None
        assert env.told == [filled]


async def test_a_limit_order_that_fills_in_part_keeps_a_stop_loss_for_that_part(tmp_path, bitunix, exchange):
    """The owner's check 2: a part that filled before the cancel must still have its SL on Bitunix."""
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.fill, exchange.attach = D("0.005"), False    # 0.005 of 0.012 fills, and Bitunix keeps no TP/SL
        trade = await env.broker.open(await plan(env, ETH_LIMIT))
        position = exchange.position("ETHUSDT")["positionId"]
        assert trade.status is TradeStatus.PENDING and trade.position_id == position
        # The part that filled has its stop loss at once, while the rest of the order still waits.
        assert covers(exchange.stop_losses(position), "sl", D("0.005"))

        env.clock.advance(minutes=31)                          # past LIMIT_TTL_MIN: the rest is cancelled
        [done] = await env.broker.check()
        assert exchange.sent(live.CANCEL_ORDERS_PATH) == [{"symbol": "ETHUSDT", "orderList": [{"orderId": trade.order_id}]}]
        assert done.status is TradeStatus.OPEN and done.quantity == D("0.005") == D(exchange.position("ETHUSDT")["qty"])
        assert done.planned_quantity == D("0.012")
        assert covers(exchange.stop_losses(position), "sl", done.quantity)
        assert env.told == [done]


async def test_a_stop_loss_that_covers_only_the_first_fill_is_completed(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.fill = D("0.005")                    # the first part fills, with the order's TP and SL for it
        trade = await env.broker.open(await plan(env, ETH_LIMIT))
        position = exchange.position("ETHUSDT")["positionId"]
        assert exchange.sent(live.POSITION_TPSL_PATH) == []   # 0.005 is covered by the order's own SL

        exchange.attach = False                       # more fills, but this time Bitunix adds no SL for it
        exchange.fill_order(trade.order_id, D("0.004"))
        assert not covers(exchange.stop_losses(position), "sl", D("0.009"))
        await env.broker.check()
        assert covers(exchange.stop_losses(position), "sl", D("0.009"))   # the position's SL now covers it all


async def test_a_limit_order_that_never_fills_is_cancelled_when_its_time_is_up(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.fill = "none"
        trade = await env.broker.open(await plan(env, ETH_LIMIT))
        env.clock.advance(minutes=31)
        [cancelled] = await env.broker.check()
        assert cancelled.status is TradeStatus.CANCELLED and cancelled.closed_at >= trade.expires_at
        assert exchange.orders[trade.order_id]["status"] == "CANCELED"
        assert env.told == [cancelled] and await env.broker.positions() == []


async def test_cancelling_a_waiting_order(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        exchange.fill = "none"
        trade = await env.broker.open(await plan(env, ETH_LIMIT))
        env.clock.advance(minutes=2)
        done = await env.broker.close("ETHUSDT")
        assert done.status is TradeStatus.CANCELLED and done.closed_at < trade.expires_at   # "cancelled by you"
        assert env.told == [done]
        assert await env.broker.close("ETHUSDT") is None


# --------------------------------------------------------------------------
# How a position ends
# --------------------------------------------------------------------------

async def test_close_now_closes_at_market_with_bitunix_own_numbers(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        trade = await env.broker.open(await plan(env))
        bitunix.prices["ETHUSDT"] = "2050"
        env.clock.advance(minutes=10)
        done = await env.broker.close("ETHUSDT")
        assert exchange.sent(live.FLASH_CLOSE_PATH) == [{"positionId": trade.position_id}]
        assert done.status is TradeStatus.CLOSED and done.exit_reason is ExitReason.MANUAL
        assert (done.exit_price, done.entry_fee, done.exit_fee) == (D(2050), D("0.0144"), D("0.01476"))
        assert done.pnl == D("0.57084")                  # 50 x 0.012, minus both fees
        assert done.closed_at == START + timedelta(minutes=10)
        assert env.told == [done] and await env.broker.positions() == []


async def test_a_take_profit_hit_on_bitunix_is_found_and_reported(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        trade = await env.broker.open(await plan(env))
        assert await env.broker.check() == []           # nothing happened yet
        exchange.trigger(trade.position_id, "tp")
        [done] = await env.broker.check()
        assert done.exit_reason is ExitReason.TP and done.exit_price == D(2100)
        assert done.pnl == D("1.17048")                  # 100 x 0.012, minus 0.0144 and 0.01512
        assert env.told == [done]


async def test_a_stop_loss_hit_counts_the_funding_too(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        trade = await env.broker.open(await plan(env))
        exchange.close_position(trade.position_id, D("1899"), funding=D("-0.01"))   # it slipped one dollar
        [done] = await env.broker.check()
        assert done.exit_reason is ExitReason.SL
        assert done.pnl == D("-1.250073")                # -101 x 0.012, both fees, and 0.01 of funding paid


async def test_a_liquidation_is_marked_and_costs_the_margin(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        trade = await env.broker.open(await plan(env))
        exchange.close_position(trade.position_id, D(1600), liquidated=True)
        [done] = await env.broker.check()
        assert done.exit_reason is ExitReason.LIQUIDATION and done.pnl == D("-4.8144")


async def test_a_close_bitunix_has_not_written_down_yet_waits_and_is_reported_later(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        trade = await env.broker.open(await plan(env))
        exchange.trigger(trade.position_id, "sl")
        written = exchange.history.pop()                 # Bitunix's history lags behind
        assert await env.broker.check() == []
        env.clock.advance(minutes=4)
        assert await env.broker.check() == []
        assert env.alerts == ["⚠️ ETHUSDT LONG is no longer open on Bitunix, but Bitunix's history does not "
                              "show its result yet. Kestrel keeps asking."]
        exchange.history.append(written)
        [done] = await env.broker.check()
        assert done.exit_reason is ExitReason.SL


# --------------------------------------------------------------------------
# After a restart
# --------------------------------------------------------------------------

async def test_after_a_restart_every_live_trade_is_checked_against_bitunix(tmp_path, bitunix, exchange):
    """The owner's check 1, on the broker's side: the first look after a restart checks the stop loss again."""
    async with account(tmp_path, bitunix, exchange) as env:
        trade = await env.broker.open(await plan(env))
        exchange.tpsl.clear()                            # while the bot was off, the stop loss went missing

        told, alerts = [], []
        restarted = new_broker(env.store, env.market, env.client, env.clock, told, alerts)
        assert await restarted.positions() == [trade]
        assert await restarted.check(startup=True) == []
        assert len(exchange.stop_losses(trade.position_id)) == 1    # placed again
        assert alerts == ["🔎 <b>Live trades checked against Bitunix</b>\n"
                          "• ETHUSDT LONG: open on Bitunix, its stop loss is in place."]

        asked = len(exchange.sent(live.TPSL_PENDING_PATH))
        await restarted.check()                          # later looks do not check the same stop loss again
        assert len(exchange.sent(live.TPSL_PENDING_PATH)) == asked


async def test_a_trade_that_closed_while_the_bot_was_off_is_reported_at_startup(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        trade = await env.broker.open(await plan(env))
        exchange.trigger(trade.position_id, "tp")         # it hit its TP during the night, with the bot off

        told, alerts = [], []
        restarted = new_broker(env.store, env.market, env.client, env.clock, told, alerts)
        [done] = await restarted.check(startup=True)
        assert done.exit_reason is ExitReason.TP and told == [done]
        assert alerts == ["🔎 <b>Live trades checked against Bitunix</b>\n"
                          "• ETHUSDT LONG: closed on Bitunix while Kestrel was off, +1.17 USDT."]


async def a_trade_saved_but_not_answered(env) -> Trade:
    """A live trade as the bot leaves it when it stops right after sending the order: no orderId yet."""
    p = await plan(env)
    return await env.store.add_trade(Trade(
        id=0, signal_id=None, book=Book.OWNER, mode="live", status=TradeStatus.PENDING, pair=p.pair,
        direction=p.direction, leverage=p.leverage, quantity=p.quantity, entry_kind=EntryKind.MARKET,
        limit_price=None, take_profit=p.take_profit, stop_loss=p.stop_loss, mmr=p.mmr, margin=p.margin,
        created_at=START, checked_at=START, expires_at=START + timedelta(minutes=1), plan=plan_record(p),
        client_id="k0t1",
    ))


async def test_an_order_that_went_out_just_before_a_stop_is_found_by_its_client_id(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        saved = await a_trade_saved_but_not_answered(env)
        exchange._place_order({"symbol": "ETHUSDT", "qty": "0.012", "side": "BUY", "orderType": "MARKET",
                               "clientId": "k0t1", "tpPrice": "2100", "slPrice": "1900"})   # it did arrive
        [found] = await env.broker.check(startup=True)
        assert found.id == saved.id and found.status is TradeStatus.OPEN and found.order_id is not None
        assert len(exchange.sent(live.PLACE_ORDER_PATH)) == 0   # looked up, never sent again


async def test_an_order_that_never_went_out_before_a_stop_is_dropped_after_a_minute(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        await a_trade_saved_but_not_answered(env)
        assert await env.broker.check() == []           # Bitunix has not heard of it yet: wait a moment
        env.clock.advance(minutes=2)
        [dropped] = await env.broker.check()
        assert dropped.status is TradeStatus.CANCELLED and await env.broker.positions() == []


async def test_a_position_kestrel_did_not_open_is_reported_once(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        await env.broker.open(await plan(env))
        exchange.leverages["BTCUSDT"] = 10
        bitunix.prices["BTCUSDT"] = "90000"
        exchange._place_order({"symbol": "BTCUSDT", "qty": "0.001", "side": "SELL", "orderType": "MARKET",
                               "clientId": "made-in-the-app"})
        await env.broker.check()
        await env.broker.check()
        assert env.alerts == ["ℹ️ Bitunix holds a position Kestrel did not open: BTCUSDT SHORT 0.001. Kestrel "
                              "leaves it alone. Make sure it has a stop loss in the Bitunix app."]


# --------------------------------------------------------------------------
# The first live test (16 Nov 2026), with Bitunix's real answers
# --------------------------------------------------------------------------

FIRST_TEST = json.loads((FIXTURES / "live_first_test.json").read_text(encoding="utf-8"))
FIRST_POSITION = "2226648834554673980"
FILLED_AT = datetime(2026, 11, 16, 15, 0, 33, tzinfo=timezone.utc)   # the position's ctime, 1794841233000


def real(name: str):
    """A fresh copy of one of the real answers in tests/fixtures/bitunix/live_first_test.json."""
    return copy.deepcopy(FIRST_TEST[name])


def as_on_the_first_test(bitunix, exchange) -> None:
    """The fakes as Bitunix stood after trade 5 filled: XRPUSDT listed, the account in hedge mode,
    the position (side "BUY") and its TP and SL as two rows."""
    bitunix.pairs.append(real("trading_pair"))
    bitunix.tiers["XRPUSDT"] = real("tiers")
    bitunix.prices["XRPUSDT"] = "0.9612"
    exchange.position_mode = "HEDGE"
    exchange.margin_modes["XRPUSDT"], exchange.leverages["XRPUSDT"] = "ISOLATION", 2
    exchange.positions = {row["positionId"]: row for row in real("pending_positions")}
    exchange.tpsl = {row["id"]: row for row in real("pending_tpsl")}
    # The real order detail was not recorded: this one follows the docs, with the order's real IDs and fill.
    exchange.orders[FIRST_TEST["order_id"]] = {
        "orderId": FIRST_TEST["order_id"], "clientId": FIRST_TEST["client_id"], "symbol": "XRPUSDT",
        "qty": "2", "tradeQty": "2", "price": None, "side": "BUY", "orderType": "MARKET", "status": "FILLED",
        "fee": "-0.00115356", "leverage": 2, "tpPrice": "1.1534", "slPrice": "0.8651",
    }


async def trade_5(env) -> Trade:
    """Trade 5 as the bot left it on the day: the order sent and filled, its position never matched."""
    return await env.store.add_trade(Trade(
        id=0, signal_id=None, book=Book.OWNER, mode="live", status=TradeStatus.PENDING, pair="XRPUSDT",
        direction=Direction.LONG, leverage=2, quantity=D("2.0"), entry_kind=EntryKind.MARKET, limit_price=None,
        take_profit=D("1.1534"), stop_loss=D("0.8651"), mmr=D("0.005"), margin=D("0.9612"),
        created_at=FILLED_AT, checked_at=FILLED_AT, expires_at=FILLED_AT + timedelta(minutes=1),
        plan={"quantity": "2.0"}, client_id=FIRST_TEST["client_id"], order_id=FIRST_TEST["order_id"],
    ))


def test_bitunix_buy_and_sell_are_read_as_long_and_short():
    assert [side_name(word) for word in ("BUY", "SELL", "LONG", "SHORT", "buy ", None)] == [
        "LONG", "SHORT", "LONG", "SHORT", "LONG", ""]


def test_the_tp_and_sl_bitunix_keeps_as_two_rows_both_count():
    rows = real("pending_tpsl")                      # the TP row has no SL price, the SL row no TP price
    assert covers(rows, "sl", D(2)) and covers(rows, "tp", D(2))
    assert not covers(rows, "sl", D(3))              # they cover the 2 XRP, not more
    assert not covers([rows[0]], "sl", D(2))         # the TP row alone is no stop loss
    assert not covers([rows[1]], "tp", D(2))


async def test_the_real_position_is_read_as_a_long(tmp_path, bitunix, exchange):
    as_on_the_first_test(bitunix, exchange)
    async with account(tmp_path, bitunix, exchange) as env:
        [position] = await env.broker.bitunix_positions("XRPUSDT")
        assert (position.id, position.symbol, position.side, position.qty) == (FIRST_POSITION, "XRPUSDT", "LONG", D(2))
        assert (position.entry, position.margin, position.liquidation) == (D("0.9613"), D("0.96247636"), D("0.485"))
        assert position.opened_at == FILLED_AT


async def test_trade_5_is_adopted_with_its_tp_and_sl_and_nothing_is_placed_or_closed(tmp_path, bitunix, exchange):
    """The fix for the first live test: Kestrel takes the "BUY" position as its own trade 5, sees the
    TP 1.1534 and the SL 0.8651 on Bitunix, and places no second SL and closes nothing."""
    as_on_the_first_test(bitunix, exchange)
    async with account(tmp_path, bitunix, exchange) as env:
        env.clock.now = datetime(2026, 11, 16, 15, 5, tzinfo=timezone.utc)
        stuck = await trade_5(env)
        told, alerts = [], []
        restarted = new_broker(env.store, env.market, env.client, env.clock, told, alerts)   # after update.sh

        [opened] = await restarted.check(startup=True)
        assert opened.id == stuck.id and opened.status is TradeStatus.OPEN
        assert (opened.position_id, opened.quantity, opened.fill_price) == (FIRST_POSITION, D(2), D("0.9613"))
        assert (opened.margin, opened.liquidation_price, opened.entry_fee) == (
            D("0.962476"), D("0.485"), D("0.001154"))
        assert (opened.take_profit, opened.stop_loss, opened.opened_at) == (D("1.1534"), D("0.8651"), FILLED_AT)
        assert told == [opened]
        assert alerts == ["🔎 <b>Live trades checked against Bitunix</b>\n"
                          "• XRPUSDT LONG: open on Bitunix, its stop loss is in place."]   # and no "did not open"
        assert [path for method, path, _ in exchange.requests if method == "POST"] == []   # no second SL, no close
        assert sorted(exchange.tpsl) == ["5267339600204606404", "7336969927042285941"]   # the two rows, untouched

        assert await restarted.check() == []             # from then on it simply stays open
        assert [method for method, _, _ in exchange.requests].count("POST") == 0 and len(alerts) == 1


async def test_an_order_that_has_filled_all_of_it_is_done_whatever_its_status_says(tmp_path, bitunix, exchange):
    # The real order detail of trade 5 was not recorded. Should Bitunix still call it NEW once all of
    # it has filled, the trade is adopted all the same.
    as_on_the_first_test(bitunix, exchange)
    exchange.orders[FIRST_TEST["order_id"]]["status"] = "NEW"
    async with account(tmp_path, bitunix, exchange) as env:
        env.clock.now = datetime(2026, 11, 16, 15, 5, tzinfo=timezone.utc)
        await trade_5(env)
        [opened] = await env.broker.check(startup=True)
        assert opened.status is TradeStatus.OPEN and opened.position_id == FIRST_POSITION
        assert exchange.sent(live.CANCEL_ORDERS_PATH) == []     # a filled order is not cancelled


async def test_trade_5_can_then_be_closed(tmp_path, bitunix, exchange):
    as_on_the_first_test(bitunix, exchange)
    async with account(tmp_path, bitunix, exchange) as env:
        env.clock.now = datetime(2026, 11, 16, 15, 5, tzinfo=timezone.utc)
        await trade_5(env)
        await env.broker.check(startup=True)
        bitunix.prices["XRPUSDT"] = "0.96"
        done = await env.broker.close("XRPUSDT")
        assert exchange.sent(live.FLASH_CLOSE_PATH) == [{"positionId": FIRST_POSITION}]
        assert done.status is TradeStatus.CLOSED and done.exit_reason is ExitReason.MANUAL
        assert done.exit_price == D("0.96")


async def test_the_result_of_trade_5_is_bitunix_own_position_pnl(tmp_path, bitunix, exchange):
    """The Close now test of trade 5 (16 Nov 2026), closed by hand at 0.9437. Bitunix showed a Position PnL
    of -0.037486 USDT, ROI -3.89%: (0.9437 - 0.9613) x 2 = -0.0352, minus the open fee 0.00115356 and the
    close fee 0.00113244. Its history's realizedPNL already holds both fees; Kestrel had taken them off a
    second time (-0.039772, -4.13%)."""
    as_on_the_first_test(bitunix, exchange)
    async with account(tmp_path, bitunix, exchange) as env:
        env.clock.now = datetime(2026, 11, 16, 15, 5, tzinfo=timezone.utc)
        await trade_5(env)
        await env.broker.check(startup=True)
        # Closed in the app, by the owner. Bitunix's history row, with the figures it showed for trade 5:
        exchange.positions.clear()
        exchange.tpsl.clear()
        exchange.history.append({
            "positionId": FIRST_POSITION, "symbol": "XRPUSDT", "maxQty": "2", "entryPrice": "0.9613",
            "closePrice": "0.9437", "liqQty": "0", "side": "BUY", "marginMode": "ISOLATION", "positionMode": "HEDGE",
            "leverage": 2, "fee": "-0.002286", "funding": "0", "realizedPNL": "-0.037486", "liqPrice": "0.485",
            "ctime": "1794841233000", "mtime": "1794842100000",
        })
        [done] = await env.broker.check()
        assert done.pnl == D("-0.037486")                 # Bitunix's own Position PnL, fees counted once
        assert percent(return_pct(done)) == "−3.89%"      # the ROI Bitunix showed
        assert (done.exit_price, done.exit_reason) == (D("0.9437"), ExitReason.MANUAL)
        assert (done.entry_fee, done.exit_fee) == (D("0.001154"), D("0.001132"))   # the 0.002286 split in two


async def test_a_close_through_kestrel_gives_the_same_result(tmp_path, bitunix, exchange):
    as_on_the_first_test(bitunix, exchange)
    async with account(tmp_path, bitunix, exchange) as env:
        env.clock.now = datetime(2026, 11, 16, 15, 5, tzinfo=timezone.utc)
        await trade_5(env)
        await env.broker.check(startup=True)
        bitunix.prices["XRPUSDT"] = "0.9437"
        done = await env.broker.close("XRPUSDT")          # ✋ Close now: the fake charges Bitunix's 0.06%
        assert done.pnl == D("-0.037486") and percent(return_pct(done)) == "−3.89%"


async def test_nothing_is_asked_of_bitunix_while_no_live_trade_runs(tmp_path, bitunix, exchange):
    async with account(tmp_path, bitunix, exchange) as env:
        assert await env.broker.check(startup=True) == []
        assert exchange.requests == [] and env.alerts == []
