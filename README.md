# Kestrel

A Telegram signal bot for Bitunix futures.

Kestrel watches one Telegram channel for trade signals, turns each signal into a card in a private Telegram bot, and waits for the owner to approve or reject it. Approved trades open on Bitunix USDT perpetual futures with a take profit and a stop loss attached.

It starts in **paper mode**: no real orders and no real money, only simulated trades at live prices, so the signal provider can be measured first.

Full specification: [BUILD_BRIEF.md](BUILD_BRIEF.md)

## Status

Milestone 1 is built. The bot does not connect to Telegram or Bitunix yet.

| # | Milestone | State |
|---|---|---|
| 1 | Skeleton and parser | Done |
| 2 | Market data and paper broker | Next |
| 3 | Control bot | |
| 4 | Listener | |
| 5 | Night auto mode | |
| 6 | Live broker (only when the owner asks) | |
| 7 | Deployment | |

## Setup

You need Python 3.11 or newer. All commands are run from the project folder.

1. Create the virtual environment (a private copy of Python for this project):

   ```powershell
   python -m venv .venv
   ```

   If Windows answers "Python was not found", Python is installed but not on your PATH. Use its full path for this one command:

   ```powershell
   & "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe" -m venv .venv
   ```

2. Install the libraries:

   ```powershell
   .venv\Scripts\python -m pip install -r requirements.txt
   ```

3. Run the tests. Every test should pass:

   ```powershell
   .venv\Scripts\python -m pytest
   ```

No `.env` file, Telegram account or Bitunix key is needed for Milestone 1.

## What you can run today

**Test the parser on a post.** Give it a text file holding one post:

```powershell
.venv\Scripts\python -m kestrel parse tests\samples\signal_ake_long.txt
```

```
Signal found
  Pair       AKEUSDT
  Direction  LONG
  Entry      market
  TP         0.4
  SL         0.002
  Leverage   5x
```

Leave out the file name to paste a post instead. A post that is not a signal prints the reason, for example `Not a signal: no direction (long/short/buy/sell)`.

To check the parser against the real channel, save a few real posts as `.txt` files in [tests/samples/](tests/samples/) and run the command on each.

**Check the setup.** Shows which `.env` values are filled in (names only, never the values), creates the database, and lists every setting:

```powershell
.venv\Scripts\python -m kestrel check
```

## Layout

| Path | Job |
|---|---|
| [kestrel/parser.py](kestrel/parser.py) | Turns the text of a post into a `Signal`, or says why it is not one. |
| [kestrel/models.py](kestrel/models.py) | The data shapes: `Signal`, `Direction`, `EntryKind`. |
| [kestrel/config.py](kestrel/config.py) | Loads secrets from `.env`. Lists every runtime setting with its default and its validation. |
| [kestrel/store.py](kestrel/store.py) | SQLite storage: settings, signals, bookkeeping, event log. |
| [kestrel/main.py](kestrel/main.py) | The `check` and `parse` commands, and logging. |
| [tests/](tests/) | Tests for the parser, config and store. |
| [.env.example](.env.example) | Template for the secrets file. |

Still to come, each in its milestone: `market.py`, `risk.py`, `brokers/`, `bot.py`, `listener.py`, `auto.py`.

## How the parser reads a post

1. It looks for a line that says long, short, buy or sell. The line must be short (`Long position`) or carry a label (`AKE long entry cmp tp 0.4`), so ordinary sentences are not mistaken for calls.
2. It takes the trading pair closest to that line. This is why `still holding home/usdt` at the top of a post does not become the pair.
3. From there down, it reads the values after the labels entry, tp, sl, leverage and amt.

Known limits:

- One post gives one signal. If a post holds two signals, only the first is read.
- `sell` is read as short, as the brief says. A post such as `Ake/usdt` / `Sell now` that means "close the trade" would produce a short card.
- A coin written without `/usdt` (`AKE long`) is only accepted next to the direction word, and never when its name is an everyday word. Write `HOME/USDT`, not `HOME`.

## Safety

- Secrets live in a `.env` file that is never committed.
- The Telegram session file and the database are never committed.
- Live trading stays off until two separate switches are turned on.
