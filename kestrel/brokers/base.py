"""What every broker can do. The rest of the bot talks only to this.

The paper broker and (later) the live Bitunix broker both provide these
methods, so the card, the guards and auto mode never need to know which one
is active.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Protocol

from ..models import Trade, TradePlan


class BrokerError(Exception):
    """The broker could not do what was asked. The message is fit to show the owner."""


class Broker(Protocol):
    mode: str   # "paper" or "live"

    # Each of these is called with a trade whenever one fills, closes or is
    # cancelled. The control bot adds itself here to report results to the owner.
    listeners: list[Callable[[Trade], Awaitable[None]]]

    async def balance(self) -> Decimal:
        """Free balance in USDT: what is not tied up in positions or waiting orders."""
        ...

    async def positions(self) -> list[Trade]:
        """The owner's open positions and waiting limit orders."""
        ...

    async def open(self, plan: TradePlan, signal_id: int | None = None) -> Trade:
        """Place the order for this plan, with its TP and SL attached.

        The caller has just run the guards. Raises `BrokerError` if the order
        cannot be placed.
        """
        ...

    async def close(self, pair: str) -> Trade | None:
        """Close the owner's position on this pair at market, or cancel its waiting order.

        Returns the finished trade, or None if there was nothing on the pair.
        """
        ...
