# Kestrel

A Telegram signal bot for Bitunix futures.

Kestrel watches one Telegram channel for trade signals, turns each signal into a card in a private Telegram bot, and waits for the owner to approve or reject it. Approved trades open on Bitunix USDT perpetual futures with a take profit and a stop loss attached.

It starts in **paper mode**: no real orders and no real money, only simulated trades at live prices, so the signal provider can be measured first.

## Status

Nothing is built yet. This repo holds the agreed specification only.

- Full specification: [BUILD_BRIEF.md](BUILD_BRIEF.md)
- Next step: Milestone 1 (project skeleton and the signal parser, with tests)

## Milestones

1. Skeleton and parser
2. Market data and paper broker
3. Control bot
4. Listener
5. Night auto mode
6. Live broker (only when the owner asks)
7. Deployment

## Safety

- Secrets live in a `.env` file that is never committed.
- The Telegram session file and the database are never committed.
- Live trading stays off until two separate switches are turned on.
