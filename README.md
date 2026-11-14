# Kestrel

A Telegram signal bot for Bitunix futures.

Kestrel watches one Telegram channel for trade signals, turns each signal into a card in a private Telegram bot, and waits for the owner to approve or reject it. Approved trades open on Bitunix USDT perpetual futures with a take profit and a stop loss attached.

It starts in **paper mode**: no real orders and no real money, only simulated trades at live prices, so the signal provider can be measured first.

Full specification: [BUILD_BRIEF.md](BUILD_BRIEF.md)

## Status

Milestones 1 and 2 are built. The bot reads public prices from Bitunix. It does not connect to Telegram yet, and nothing in the code can place a real order.

| # | Milestone | State |
|---|---|---|
| 1 | Skeleton and parser | Done |
| 2 | Market data and paper broker | Done |
| 3 | Control bot | Next |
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

2. Install the libraries. Run this again after pulling a new milestone, because each one may add a library:

   ```powershell
   .venv\Scripts\python -m pip install -r requirements.txt
   ```

3. Run the tests. Every test should pass:

   ```powershell
   .venv\Scripts\python -m pytest
   ```

No `.env` file, Telegram account or Bitunix key is needed for Milestones 1 and 2. The tests need no internet connection. The `plan` and `check` commands do, because they ask Bitunix for prices.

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

**See the trade the bot would plan for a post.** This reads the post, fetches the pair's rules and price from Bitunix, and prints the plan. It places nothing.

```powershell
.venv\Scripts\python -m kestrel plan tests\samples\real\signal_ake.txt --price 0.00263
```

```
Plan at 0.00263 (the price you gave)
  Entry        market, about 0.00263   signal
  Leverage     5x                      signal
  Amount       5 USDT                  default
  TP           0.00284                 default   was 0.4: reaching it would be a 75546% gain on the amount, and MAX_TP_PCT allows 300%
  SL           0.002525                default   was 0.002: it is at or beyond the estimated liquidation price (0.002136)
  Quantity     9505 AKE
  Position     25 USDT, using 5 USDT of margin
  Liquidation  about 0.002136
  Loss at SL   1.03 USDT
  Gain at TP   1.96 USDT

  Nothing stands in the way of this trade.
```

The word after each value says where it came from: `signal`, `default`, `edited` or `capped`. A value that was given but not used shows what it was and why.

| Option | What it does |
|---|---|
| (none) | Plans at the live Bitunix price, as if the post had just arrived. |
| `--at "2026-11-13 08:15"` | Plans at the price Bitunix had at that time (in your `TIMEZONE`). Use the time the post went out. |
| `--at "..." --late` | Plans at the live price, as if the post from that time were only found now. This shows the slippage guard and the "call is over" refusal at work. |
| `--price 0.00263` | Plans at a price you choose. |
| `--amount 20` | Uses this amount in USDT instead of `DEFAULT_AMOUNT_USDT`. |

**Check the setup.** Shows which `.env` values are filled in (names only, never the values), creates the database, lists every setting, reports any clash between settings, and says whether Bitunix can be reached:

```powershell
.venv\Scripts\python -m kestrel check
```

## Layout

| Path | Job |
|---|---|
| [kestrel/parser.py](kestrel/parser.py) | Turns the text of a post into a `Signal`, or says why it is not one. |
| [kestrel/market.py](kestrel/market.py) | Bitunix public data: trading pairs, prices, position tiers, past prices. No API key. |
| [kestrel/risk.py](kestrel/risk.py) | Turns a `Signal` into a `TradePlan`, with all fallbacks, and checks the guards. |
| [kestrel/brokers/paper.py](kestrel/brokers/paper.py) | The paper broker: simulated trades at live prices. |
| [kestrel/brokers/base.py](kestrel/brokers/base.py) | What every broker can do. The live broker will follow the same interface. |
| [kestrel/models.py](kestrel/models.py) | The data shapes: `Signal`, `TradePlan`, `Trade` and the smaller ones. |
| [kestrel/config.py](kestrel/config.py) | Loads secrets from `.env`. Lists every runtime setting with its default and its validation. |
| [kestrel/store.py](kestrel/store.py) | SQLite storage: settings, signals, trades, bookkeeping, event log. |
| [kestrel/main.py](kestrel/main.py) | The `check`, `parse` and `plan` commands, and logging. |
| [tests/](tests/) | Tests for all of the above. |
| [tests/samples/real/](tests/samples/real/) | Real posts from the channel, one per file. |
| [tests/fixtures/bitunix/](tests/fixtures/bitunix/) | Real Bitunix answers recorded on 2026-11-14, so the tests need no network. |
| [.env.example](.env.example) | Template for the secrets file. |

Still to come, each in its milestone: `bot.py`, `listener.py`, `auto.py`, `brokers/bitunix.py`.

## How the parser reads a post

1. It looks for a line that says long, short, buy or sell. The line must be short (`Long position`) or carry a label (`AKE long entry cmp tp 0.4`), so ordinary sentences are not mistaken for calls.
2. It takes the trading pair closest to that line. This is why `still holding home/usdt` at the top of a post does not become the pair.
3. From there down, it reads the values after the labels entry, tp, sl, leverage and amt.

Two gaps are filled in from the rest of the post. The signal is then marked **inferred**:

- **Direction inferred.** No long/short word, but a pair on a line of its own with a TP and an SL below it. TP above SL means long; below means short.
- **Pair inferred.** A direction with no pair near it, in a post that names exactly one pair. That pair is used.

An inferred signal never auto-executes at night. Its card always waits for Approve.

## How a plan is built

The risk engine works the trade out in this order. Each rule is from section 6 of the brief.

1. **Amount.** `DEFAULT_AMOUNT_USDT`, or `NIGHT_AMOUNT_USDT` for a night auto-execution. A channel post can never set the amount. A manual trade may (`amt 10`).
2. **Leverage.** The signal's leverage, cut down to `MAX_LEVERAGE` and to the pair's own maximum on Bitunix. `DEFAULT_LEVERAGE` when the signal states none.
3. **Entry.** Market, or a limit order when a price is stated. A range becomes a limit order at its midpoint.
4. **Stop loss.** The signal's SL, unless it is missing, on the wrong side of the entry, or too close to the estimated liquidation price. Then the SL is set from `DEFAULT_SL_PCT`.
5. **Take profit.** The signal's TP, unless it is missing, on the wrong side, or further away than `MAX_TP_PCT`. Then the TP is set from `DEFAULT_TP_PCT`.
6. **Quantity.** Amount × leverage ÷ price, rounded down to the pair's step. An order below the pair's minimum is refused, never rounded up.

`DEFAULT_SL_PCT`, `DEFAULT_TP_PCT` and `MAX_TP_PCT` are percentages of the trade amount while `PCT_BASIS=margin`. At 5x, an SL of 20% is a 4% price move.

The liquidation price is an estimate, worked out from the leverage and the pair's maintenance margin rate. A stop loss must stop `LIQ_BUFFER_PCT` short of it. With the placeholder settings on a small coin at 5x, liquidation is about 18.8% from the entry, so a stop loss may be at most 16.9% away. A default SL that would break this rule is pulled in.

Guards are checked when a plan is built and again at the moment of execution. Each has one of two strengths:

| Guard | Result |
|---|---|
| `/pause` is on | Refused |
| A position or order is already open on the pair | Refused |
| `MAX_OPEN_POSITIONS` reached | Refused |
| Free balance below the amount plus fees | Refused |
| The price is at or past the plan's stop loss | Refused |
| The price has gone through the signal's own stop loss since the post | Refused: the call is over |
| The pair is not listed, not open, or not tradable through the API | Refused |
| The price has run more than `SLIPPAGE_LIMIT_PCT` in the trade's direction | Needs a second tap. Auto mode skips. |
| The price has already reached the signal's take profit | Needs a second tap. Auto mode skips. |
| `MAX_AUTO_TRADES_PER_NIGHT` or `DAILY_LOSS_LIMIT_USDT` reached | Auto mode only: refused |

## How paper trades work

The paper broker keeps each trade as a row in the database and moves it along by watching the real Bitunix price every `PAPER_POLL_SEC` seconds.

- A market order fills at once, at the live last price.
- A limit order waits for its price and is cancelled after `LIMIT_TTL_MIN`.
- A position closes at its TP, its SL or its estimated liquidation price, whichever the price meets first. After `MAX_HOLD_HOURS` it closes at the market price.
- `PAPER_TAKER_FEE` is charged on the way in and on the way out.
- The paper account starts with `PAPER_BALANCE_USDT`.

If the bot was off or the laptop slept, the missed time is replayed from one-minute candles when it starts again. A stop that was hit overnight is found, even if the price has recovered since.

Trades are kept in two books. The **owner** book holds the trades you approved. The **baseline** book will hold every signal, traded with default settings, to measure the provider fairly. The broker and the database support both now. The listener fills the baseline book in Milestone 4.

## Settings added in Milestone 2

The brief asked for these without naming a setting. Like every other number, they are placeholders for you to confirm.

| Setting | Placeholder | Meaning |
|---|---|---|
| `DEFAULT_LEVERAGE` | 5 | Leverage used when a signal states none. |
| `LIQ_BUFFER_PCT` | 10 | How far short of liquidation a stop loss must stop, in percent of the distance from entry to liquidation. |
| `PAPER_BALANCE_USDT` | 100 | Starting balance of the paper account. |
| `PAPER_POLL_SEC` | 3 | Seconds between price checks on open paper trades. |

## If Bitunix cannot be reached

`check` or `plan` may print `Bitunix could not be reached ... getaddrinfo failed`. That means this network's DNS server did not find the name `fapi.bitunix.com`. It happened on the development laptop from time to time and cleared up by itself within minutes.

First try again after a minute. To see what the DNS says:

```powershell
nslookup fapi.bitunix.com
```

If it keeps happening, use a public DNS server instead of the router's. On Windows 11:

1. Open **Settings → Network & internet → Wi-Fi → Hardware properties**.
2. Next to **DNS server assignment**, click **Edit** and choose **Manual**.
3. Turn on **IPv4**: Preferred DNS `1.1.1.1`, Alternate DNS `1.0.0.1`.
4. Turn on **IPv6**: Preferred DNS `2606:4700:4700::1111`, Alternate DNS `2606:4700:4700::1001`.
5. Click **Save**.

To undo it, set the same screen back to **Automatic (DHCP)**.

When the bot itself is running, a failed price request is tried three times and then again on the next check. Open paper trades are not lost: the missed time is replayed from candles.

## Known limits

Parser:

- One post gives one signal. If a post holds two signals, only the first is read.
- `sell` is read as short, as the brief says. A post such as `Ake/usdt` / `Sell now` that means "close the trade" would produce a short card.
- A coin written without `/usdt` (`AKE long`) is only accepted next to the direction word, and never when its name is an everyday word. Write `HOME/USDT`, not `HOME`.

Risk engine:

- The liquidation price is an estimate. Bitunix also counts fees and uses the mark price. `LIQ_BUFFER_PCT` is the margin for that.
- When a signal lists several TPs, only the one picked by `TP_PICK` is considered.

Paper broker:

- An exit fills exactly at the TP or SL price. A real stop order slips a little.
- Between two price checks a quick spike can be missed. After a gap, a one-minute candle that touched both the SL and the TP counts as the SL.
- Funding fees are not simulated.

## Safety

- Secrets live in a `.env` file that is never committed.
- The Telegram session file and the database are never committed.
- Live trading stays off until two separate switches are turned on.
- Nothing built so far can place a real order. The paper broker only writes to the local database.
