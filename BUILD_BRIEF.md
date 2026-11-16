# Build brief: Telegram signal bot for Bitunix futures

**How to use this file:** put it in an empty project folder, open the folder in VS Code, open Claude Code and say: *"Read BUILD_BRIEF.md and start with Milestone 1."*

This brief is the agreed specification. Where it says "placeholder", the owner still has to confirm the number.

---

## 1. What we are building

A Python program that:

1. Watches one Telegram channel (WILSON SPACE) for trade signals.
2. Parses each signal into pair, direction, entry, TP, SL and leverage.
3. Sends the owner a "signal card" through a private Telegram bot, with buttons to edit every value and to Approve or Reject.
4. On approval (or automatically inside a night window), opens the trade on Bitunix USDT perpetual futures with TP and SL attached.
5. Starts in **paper mode**: no real orders, simulated fills at live Bitunix prices, full win/loss statistics.

The owner is a computer science student and will run and maintain this himself. Explain setup steps plainly and keep the code simple and readable.

### Hard requirements

- **Free end to end.** No paid APIs, no paid libraries, no LLM calls. Parsing is rule-based.
- **Fast.** Event-driven listener (no polling for new posts), one warm HTTP client, trading-pair data cached at startup.
- **Nothing executes without approval**, except inside the night auto window described in section 7. Signals whose pair or direction was inferred (section 3) are never an exception: they always need Approve.
- **Paper mode is the default.** Live trading needs two deliberate switches (section 9).

---

## 2. Architecture

One Python 3.11+ asyncio process with these parts:

| Module | Job |
|---|---|
| `listener.py` | Telethon **user** client. Reads new posts from the channel. Read-only. |
| `parser.py` | Rule-based text parser. Turns a post into a `Signal` or says "not a signal". |
| `risk.py` | Turns a `Signal` plus settings into a `TradePlan`. Applies all fallbacks and guards. |
| `bot.py` | aiogram v3 control bot. Signal cards, edit buttons, commands. Talks only to the owner. |
| `auto.py` | Night-window timers and auto-execution. |
| `brokers/paper.py` | Simulated broker using live Bitunix prices. |
| `brokers/bitunix.py` | Live broker: signed REST calls to Bitunix futures. |
| `market.py` | Bitunix public market data: tickers, trading pairs, position tiers. No API key needed. |
| `store.py` | SQLite (aiosqlite): signals, plans, trades, settings, event log. |
| `config.py` | Loads `.env` secrets and runtime settings. |
| `main.py` | Wires everything together, logging, graceful shutdown. |

Both brokers implement the same interface so the rest of the code does not care which one is active.

Libraries: `telethon`, `aiogram` (v3), `httpx`, `aiosqlite`, `python-dotenv`, `pytest`. Add `websockets` only if the price stream needs it.

Why a user client: a normal Telegram bot cannot read a channel it is not an admin of. The listener therefore logs in as a Telegram user account that has joined the channel. The owner will use a spare account if he can get one, otherwise his main account.

---

## 3. Signal parsing

Rule-based and tolerant of typos, casing and spacing. The channel's real format looks like this:

```
Morning traders
Market is at downtrend but soon it comes back

👉 still holding home/usdt

New singal

Ake/usdt
Long position
Entry Cmp
Tp 0.4
Sl 0.00200
Leverage 5x
Becareful of volatility
```

Expected result: `AKEUSDT`, LONG, entry = market ("CMP" means current market price), TP 0.4, SL 0.002, leverage 5.

Rules:

- A post is a signal only if it has a **pair** and a **direction** (long/short/buy/sell). Entry, TP, SL and leverage are optional and get fallbacks.
- Some gaps are **inferred** from the rest of the post. Each rule comes from a real post on the channel. An inferred signal is marked on its card (section 4) and **never auto-executes** (section 7).
  - **Direction inferred:** the post has no direction word, but has a pair on a line of its own with a TP and an SL below it. TP above SL means long; TP below SL means short. Real example: `Ain/usdt`, `Morning food`, `Entry Cmp`, `Tp 0.5`, `Sl 0.08300`, `Leverage 7`.
  - **Pair inferred:** the post has a direction but no pair near it, and the whole post names exactly one pair. That pair is used. Real example: `Eth/usdt previous hit Sl after little movement`, then `Long position` in a later paragraph.
  - **Pair and direction inferred:** the post has no direction word and no pair written out, but a line starts with a bare coin name that is on Bitunix's list, with a TP and an SL below it. The pair comes from the coin and the direction from the TP and SL, as above. The card is marked both PAIR INFERRED and DIRECTION INFERRED. Real example (WILSON SPACE, 16 Nov 2026): `Morning food again`, `Jct is showing a powerful demand`, `Tp 0.6`, `Sl 0.001720`, `Leverage 6x`. Result posts stay as they are today and get no card: a post that says hit, profit or closed (also hits, profits, close, closing), or that repeats the TP and SL of an open trade for that pair. The update rules below apply to them. Manual trades (section 5) still ask the owner for the direction. (Added by the owner, 16 Nov 2026.)
  - Nothing else is inferred. Apart from the case just above, a post that needs both a pair and a direction worked out is not a signal.
- In the sample above, "still holding home/usdt" must **not** become a signal for HOMEUSDT. Anchor the pair to the block that contains the direction line.
- Normalise pairs: `Ake/usdt`, `AKE-USDT`, `ake usdt`, `$AKE` all become `AKEUSDT`. Validate against Bitunix's trading-pairs list. If the pair is not listed, still send a card, marked "not tradable on Bitunix", with Approve disabled.
- Entry: `cmp`, `market`, `now` mean market. A number means a price. A range (`0.0026-0.0027`) is stored as a range; use the midpoint as the reference price.
- Multiple TPs (`TP1`, `TP2`, or a list): store all, use the first by default (setting `TP_PICK=first|last`).
- Leverage: `5x`, `x5`, `lev 5`, `leverage: 5`.
- Edited posts (Telegram edit events): if the trade has not been executed yet, re-parse and refresh the card. Never double-process a message ID.

Not signals (ignore or forward as information only):

```
9000% 🔥🔥🔥
Tp 0.6
Ake 🔥🥷🔥
```
This is an update about an existing call. If it mentions a pair with an open position, forward it to the owner as an info message. Do not act on it.

When one of the trades it is about is the owner's own, the forwarded message also shows that trade's result so far, as a % of the margin and in USDT ("Your JCT trade: now +X% · +Y USDT"), with the buttons [🔄 Refresh] (works the result out again at the live price) and [✋ Close now] (the same Close now, with the same confirmation, as on the trade's card). (Added by the owner, 16 Nov 2026.)

An update may also name no pair at all and repeat the exact TP or SL of an open trade, as `tests/samples/real/update_check_profit.txt` (`Tp 0.5`, `Sl 0.09200`) and `update_20000_hit.txt` (`Tp 0.6`) do. Forward such a post as an info message too, matched to that trade. Do not act on it. (Added by the owner for Milestone 4.)

```
Should I continue cooking 👨‍🍳 @all
Sign Bitunix all traders
https://www.bitunix.com/register?vipCode=zzup
```
Promotion. Ignore. Image-only posts (profit cards) are also ignored.

Write unit tests for all of the samples above plus at least ten variations (short, missing SL, missing TP, missing leverage, price entry, multiple TPs, typos).

Real posts from the channel are kept in `tests/samples/real/`, one post per file, each with its expected result in `tests/test_real_posts.py`. When the parser misreads a new post, add the post there first, then fix the parser.

---

## 4. The signal card

Sent by the control bot to the owner for every detected signal.

Contents:

- Mode badge: `PAPER` or `LIVE`. Extra badge `LATE` if the post is older than 60 seconds when detected.
- Extra badge `DIRECTION INFERRED` or `PAIR INFERRED` when the parser worked that value out itself (section 3). The pair or direction line on the card shows `inferred` as its source, with the reason. These cards always wait for Approve.
- Channel name and post time (owner's timezone).
- The original post text (truncate long posts).
- Pair and direction.
- Entry, TP, SL, Leverage, Amount. Next to each value show where it came from: `signal`, `default` or `edited`.
- Calculated lines: position size, estimated liquidation price, loss at SL in USDT, gain at TP in USDT, and how far the price has moved since the post. Next to the loss and the gain, the same figure as a % of the margin: "At TP +3,431 USDT (+171,566%)", "At SL −0.40 USDT (−20%)". The replies to an edit show it too. (Added by the owner, 16 Nov 2026.)
- Any warnings from section 6.

Buttons (inline keyboard):

```
[ Amount ] [ Leverage ]
[ Entry ] [ TP ] [ SL ]
[ ✅ Approve ] [ ❌ Reject ]
```

- Tapping an edit button makes the bot ask for the new value. The owner replies with a number (or `market` for Entry). The bot validates it and re-renders the same card in place.
- The TP also takes a profit % of the margin (of the price when `PCT_BASIS=price`): `600%`. It is kept as that %, so it stays 600% when the owner changes the leverage or the amount afterwards, and the card shows the price it comes to as the owner's edit. The question says "Send a price (0.0023) or a profit % of the margin (600%)" and shows the post's TP with its %. `reset` goes back to the post's TP. (Added by the owner, 16 Nov 2026.)
- Approve runs the guards again at that moment, then executes. Reject closes the card.
- Daytime cards that get no response expire after `CARD_TTL_MIN` and never execute.
- Only the Telegram user whose ID equals `OWNER_ID` can use the bot. Ignore everyone else silently.

After execution the bot reports: fill price, quantity, fee, TP and SL in place, and the time taken at each stage (posted → detected → card sent → approved → order confirmed).

When a position closes, the bot reports the result and PnL.

---

## 5. Manual trades

The owner can create a card himself when the bot missed a post or he wants to place his own trade:

- Send the bot a **photo with a caption**, or use `/trade` followed by text. Example caption: `AKE long entry cmp tp 0.4 sl 0.002 lev 5 amt 10`
- The same parser reads the caption. If pair or direction is missing, the bot asks for it.
- The bot builds a normal card marked `manual`. The photo is kept as a reference only; the bot does not read text out of images.
- Manual cards **never** auto-execute, even inside the night window. They always wait for Approve.

---

## 6. Amounts, fallbacks and guards

### Amount

- `DEFAULT_AMOUNT_USDT`: margin used per trade. Editable on every card.
- `NIGHT_AMOUNT_USDT`: fixed margin used for night auto-executions.
- Quantity sent to the exchange = amount × leverage ÷ price, rounded **down** to the pair's step size. Check the pair's minimum quantity.

### Default SL and TP (owner's requirement)

The owner sets percentages that apply whenever a signal has no usable SL or TP.

- `DEFAULT_SL_PCT` and `DEFAULT_TP_PCT` are percentages **of the trade amount** (the ROI figure the Bitunix app shows). Price distance = percentage ÷ leverage.
  - Example: amount 10 USDT at 5x is a 50 USDT position. SL 20% means losing 2 USDT, which is a 4% price move against the entry. TP 40% means gaining 4 USDT, a price move of 8%.
- `PCT_BASIS=margin|price` lets the owner switch to plain price percentages later. Default `margin`.
- The default SL is used when:
  - the signal has no SL, or
  - the signal's SL is on the wrong side of the entry, or
  - the signal's SL is at or beyond the estimated liquidation price for the leverage used. (The sample signal has this problem: SL is 24% below entry at 5x, where liquidation is near 20%.)
  - When the signal's SL is replaced for this reason (or because it sits inside the safety buffer), the card adds one line: "The post's SL fits at up to Nx.", the highest leverage at which it would stay clear of liquidation and the buffer. (Added by the owner, 16 Nov 2026.)
- The default TP is used when:
  - the signal has no TP, or
  - the signal's TP is further away than `MAX_TP_PCT` (same basis). Setting `MAX_TP_PCT=0` turns this rule off. (The sample TP of 0.4 is about 150 times the entry price.)
- Every replacement is shown on the card with the original value and the reason.
- Validate the settings themselves: the default SL must always sit safely inside the liquidation price for the leverage in use. Use Bitunix's position-tiers data for the maintenance margin rate and add a safety buffer.

### Guards

Applied when the plan is built and again at execution time.

| Guard | Behaviour |
|---|---|
| `MAX_LEVERAGE` | A higher signal leverage is reduced to the cap and flagged. Use the leverage written in the signal text. `0` means no cap of the owner's: the post's leverage, and one the owner types, are used up to Bitunix's maximum for the pair. The settings check then only checks `DEFAULT_LEVERAGE`, since the highest leverage depends on the pair; each plan still pulls a too-wide default SL in. (0 added by the owner, 16 Nov 2026.) |
| `SLIPPAGE_LIMIT_PCT` | Reference price = price at post time for market entries, or the stated entry price. If the price has already run further than the limit in the trade's direction: auto mode skips; manual Approve shows a warning and needs a second tap. If the price is already past the SL, refuse. |
| One position per pair | If a position on that pair is already open, do not open another. Flag it. |
| `MAX_OPEN_POSITIONS` | Refuse new trades above this count. |
| `MAX_AUTO_TRADES_PER_NIGHT` | Auto mode stops after this many trades in one window. |
| `DAILY_LOSS_LIMIT_USDT` | When reached, auto mode switches off until the owner turns it back on. |
| Balance check | Refuse if free balance is below the amount plus fees. |
| `/pause` | Kill switch. Nothing executes until `/resume`. |

### Posts found late

Two rules for a signal the price has moved on from since it was posted. Both compare the live price with the price when the post went out (the slippage guard's reference price). Like the guards, they are checked when the card is built and again at Approve.

- **The signal's own stop loss has already been hit: refuse.** If the signal's SL was on the correct side of the price when the post went out, and the price has gone through it since, the call is over. The card says so and Approve is refused; auto mode places nothing. This is not the "wrong side of the entry" case above: an SL that was already on the wrong side when the post went out never made sense, and it is replaced by the default SL.
- **The signal's take profit has already been reached: second tap.** If the signal's TP was ahead of the price when the post went out, and the price has reached it since, the plan uses the default TP, manual Approve shows a warning and needs a second tap, and auto mode skips.

Both rules judge the signal's values only. A stop loss or take profit the owner types on the card is the owner's own call and is checked like any other edit. They apply to market entries; a limit order's entry is its own price, so "price already past the SL: refuse" covers it. When the price at post time is not known, neither rule applies and the wrong-side rules above are used.

**Core safety rule:** a live position must never exist without a stop loss on the exchange. See section 9.

---

## 7. Night auto mode

- Settings: `AUTO_ENABLED`, `AUTO_WINDOW_START` (for example `00:00`), `AUTO_WINDOW_END` (for example `07:00`), `TIMEZONE=Africa/Lagos`, `AUTO_TIMEOUT_SEC=60`, `NIGHT_AMOUNT_USDT`.
- When a **channel** signal arrives inside the window, the card is sent as usual with a note that it will auto-execute after the timeout.
- If the owner does nothing for `AUTO_TIMEOUT_SEC`, the bot executes with `NIGHT_AMOUNT_USDT`, provided every guard passes.
- Any interaction (edit, Approve, Reject) cancels the timer. The card then behaves like a daytime card.
- If a guard fails, no trade is placed and the card shows the reason.
- `LATE` cards and manual cards never auto-execute.
- **Inferred cards never auto-execute** (`DIRECTION INFERRED` or `PAIR INFERRED`, section 3). Inside the night window they are sent without the auto-execute note and no timer is started. They wait for Approve like a daytime card. In code, check `Signal.is_inferred`.
- Two more kinds of card wait for Approve at night, like an inferred card. (Added by the owner for Milestone 5.)
  - **The signal's own SL was replaced because it sat on the wrong side of the entry** (section 6). It is probably a bad post or a misread number. An SL replaced for being at or beyond the liquidation price does not hold the card back.
  - **The direction comes from the word "sell", and the post has no TP and no SL.** It may mean "close the trade", not "open a short".
- Auto mode is **off by default**. Commands: `/auto on`, `/auto off`.
- The server clock will be UTC. Always evaluate the window in `TIMEZONE`.

---

## 8. Paper mode

Bitunix has a Demo Trading mode, but only inside its mobile app. Its API documentation lists no demo or testnet environment, so the bot cannot place demo orders. Paper mode is therefore simulated by the bot itself:

- Fills at the live Bitunix last price at execution time.
- Charges a taker fee on entry and exit (`PAPER_TAKER_FEE=0.0006`, Bitunix's base futures taker rate; configurable).
- Watches the live price and closes the position at TP, SL or the estimated liquidation price, whichever comes first.
- `MAX_HOLD_HOURS`: close at market after this long so every trade gets a result.
- Needs **no Bitunix API key** and no funds. Public market endpoints are enough.

### Signal ledger

Separate from the owner's own decisions, record **every** detected signal as a baseline paper trade with the default settings, whether or not he approved it. This measures the signal provider fairly, including signals posted while the owner was asleep. Also record the best and worst price reached in the 24 and 72 hours after each signal.

### Statistics

- `/stats`: number of signals, wins, losses, win rate, average win, average loss, total PnL after fees, expectancy per trade. Show the owner's trades and the baseline ledger separately.
- `/export`: CSV of all signals and trades.

The owner plans one to two weeks of paper trading. Report the number of closed trades prominently, because a small number of trades says little.

---

## 9. Live mode

Live trading needs **both** `LIVE_ENABLED=true` in `.env` and the bot command `/live confirm`. Every card shows the `LIVE` badge. Do not build or test anything that places a real order until the owner explicitly asks for Milestone 6.

### Bitunix API facts (verified from the official docs, November 2026)

- REST base URL: `https://fapi.bitunix.com`
- Docs index: `https://www.bitunix.com/api-docs/futures/common/introduction.html` (the old `openapidoc.bitunix.com` links redirect here)
- Official examples: `https://github.com/BitunixOfficial/open-api`
- No testnet exists. Every signed order is real.
- Signing (page `common/sign.html`). Headers: `api-key`, `nonce` (random string), `timestamp` (milliseconds, within 60,000 ms of server time), `sign`.
  - `digest = SHA256(nonce + timestamp + apiKey + queryParams + body)`
  - `sign = SHA256(digest + secretKey)`, as a hex string (the docs' examples are lowercase)
  - Query params are sorted by key (ASCII) and concatenated as key+value with no separators. The body is the exact JSON string sent, with no spaces.
  - The docs' example timestamp is not in milliseconds; follow the header description, not the example.
- Place order: `POST /api/v1/futures/trade/place_order`. Fields include `symbol`, `qty` (base coin), `side` (BUY/SELL), `tradeSide` (OPEN/CLOSE, hedge mode), `orderType` (LIMIT/MARKET), `price`, `effect`, `clientId`, `reduceOnly`, and `tpPrice`, `tpStopType`, `slPrice`, `slStopType` to attach TP and SL to the order. Stop types are `MARK_PRICE` or `LAST_PRICE`.
- Place TP/SL on a position: `POST /api/v1/futures/tpsl/place_order` (needs `positionId`).
- Other pages to read before coding: `account/change_leverage`, `account/change_margin_mode`, `account/get_position_mode`, `account/get_single_account`, `market/get_tickers`, `market/get_trading_pairs`, `position/get_pending_positions`, `position/get_position_tiers`, `trade/flash_close_position`, `ErrorCode/error_code`, and the WebSocket pages.

Read the current docs pages yourself before writing `brokers/bitunix.py`. Do not rely only on this summary.

### Execution sequence

1. Confirm margin mode is isolated for the pair and set the leverage.
2. Check position mode (one-way or hedge) and set `tradeSide` accordingly.
3. Place the order with TP and SL attached. Market order for market entries. If the owner typed an entry price, place a limit order and cancel it if unfilled after `LIMIT_TTL_MIN`.
4. Use a deterministic `clientId` built from the signal ID. On a timeout, **query by clientId first**; never blindly resend an order.
5. After the fill, confirm the TP and SL orders exist. If the SL is missing, place it on the position. If that fails, alert the owner loudly and flash-close the position (`SL_FAIL_ACTION=close`).
6. Report the fill to the owner.

Because TP and SL live on the exchange, open positions stay protected if the server or the bot goes down.

---

## 10. Missed signals and restarts

- On startup and after any reconnect, fetch channel posts newer than the last processed message ID.
- Send cards for missed signals marked `LATE` with their age. They never auto-execute, and the slippage guard and the two "posts found late" rules of section 6 apply.
- On startup, reconcile open positions and pending cards from the database.

---

## 11. Commands

`/start`, `/status` (mode, auto state, open positions, balance), `/settings`, `/set <key> <value>`, `/auto on|off`, `/pause`, `/resume`, `/positions`, `/close <pair>`, `/stats`, `/export`, `/trade <text>`, `/live confirm`, `/paper`.

---

## 12. Settings

Secrets in `.env` (never committed):

```
TG_API_ID=
TG_API_HASH=
TG_BOT_TOKEN=
OWNER_ID=
CHANNEL=            # username or numeric ID of the signal channel
BITUNIX_API_KEY=    # only needed for live mode
BITUNIX_SECRET_KEY= # only needed for live mode
LIVE_ENABLED=false
```

Runtime settings (stored in SQLite, changed with `/set`). **All numbers below are placeholders for the owner to confirm; they are not recommendations.**

```
MODE=paper
DEFAULT_AMOUNT_USDT=5
NIGHT_AMOUNT_USDT=5
MAX_LEVERAGE=5          # 0: no cap of the owner's, only the pair's maximum on Bitunix
DEFAULT_SL_PCT=20
DEFAULT_TP_PCT=40
MAX_TP_PCT=300
PCT_BASIS=margin
SLIPPAGE_LIMIT_PCT=2
MAX_OPEN_POSITIONS=3
MAX_AUTO_TRADES_PER_NIGHT=2
DAILY_LOSS_LIMIT_USDT=10
AUTO_ENABLED=false
AUTO_WINDOW_START=00:00
AUTO_WINDOW_END=07:00
AUTO_TIMEOUT_SEC=60
TIMEZONE=Africa/Lagos
CARD_TTL_MIN=30
LIMIT_TTL_MIN=30
MAX_HOLD_HOURS=72
TP_PICK=first
PAPER_TAKER_FEE=0.0006
SL_FAIL_ACTION=close
```

Added while building Milestone 2. The brief asked for these things without naming a setting. The numbers are placeholders too:

```
DEFAULT_LEVERAGE=5      # leverage used when a signal states none (section 3: leverage "gets a fallback")
LIQ_BUFFER_PCT=10       # the safety buffer of section 6: a stop loss must stop this far short of
                        # liquidation, in percent of the distance from entry to liquidation
PAPER_BALANCE_USDT=100  # starting balance of the paper account, for the balance check
PAPER_POLL_SEC=3        # seconds between price checks on open paper trades
```

---

## 13. Security rules

- `.gitignore` must cover `.env`, `*.session`, the SQLite file and logs.
- The Telethon session file gives full access to that Telegram account. Restrict its file permissions, never share it, and remind the owner to turn on two-step verification for that account.
- The listener account is read-only in code: it never sends, joins, reacts or forwards.
- Bitunix API key: trading permission only, withdrawals off, bound to the server's IP if Bitunix offers that option.
- Never print secrets in logs or bot messages.

---

## 14. Hosting

- Develop and paper-test on the owner's laptop.
- Target host: an AWS EC2 instance on the owner's AWS **Free plan** account (already created, no card on file). Changed by the owner for Milestone 7; this replaces the earlier Oracle Cloud plan.
  - The plan gives USD 100 of credit. It ends on **15 May 2027**, or earlier if the credit runs out. AWS then closes the account and keeps the data for 90 days. Upgrading to the Paid plan within those 90 days restores it.
  - Region: **Europe (Stockholm) eu-north-1**, the only European region the owner's Free plan offered (London, the first choice, was not available). The region must be in a country Bitunix serves. Bitunix restricts the United States, Canada, Singapore, the UAE, Hong Kong and others, so do **not** use a US region. Sweden was not on the third-party restricted lists in November 2026; check Bitunix's own list before live trading.
  - Instance: the smallest type the Free plan allows. That is **t4g.micro** (Arm), or **t3.micro** (x86) if t4g.micro is not offered. **Ubuntu Server 26.04 LTS** (Arm, Python 3.14; 24.04 was not offered), 8 GB gp3 disk, CPU credits set to **Standard**, termination protection on.
  - In service since 15 November 2026: t4g.micro, Ubuntu 26.04.1, public IPv4 13.53.243.178. The address changes if the instance is stopped and started.
  - SSH with an EC2 key pair (`.pem`) from the owner's Windows laptop. The security group allows SSH (port 22) from anywhere (`0.0.0.0/0`), because the owner's home IP changes often, and no other inbound port. The server accepts keys only, never passwords. The bot only makes outgoing connections.
- Run as a `systemd` service with automatic restart. Provide the unit file and a short deployment README (`DEPLOY.md`).
- The deployment README must warn about anything that uses up the credit faster, and list what to back up before the plan ends.
- Fallbacks: the laptop, or the owner's Android phone through Termux.

---

## 15. What the owner must do himself

1. Create Telegram API credentials at my.telegram.org for the listener account.
2. Create the control bot with @BotFather and copy the token.
3. Find his numeric Telegram user ID.
4. Give the channel's username or ID.
5. Later, for live mode only: create a Bitunix API key.
6. Later, for hosting: sign up for the server.

Walk him through each step when it is needed, one at a time.

---

## 16. Milestones

Build in this order. Stop after each milestone, show what works, and wait for the owner.

1. **Skeleton and parser:** project layout, config, store, parser with tests.
2. **Market data and paper broker:** public Bitunix client, risk engine with fallbacks and guards, paper broker, tests.
3. **Control bot:** cards, edit flows, Approve/Reject, manual trades, settings, stats.
4. **Listener:** Telethon login, channel watching, missed-post backfill, full paper pipeline end to end.
5. **Night auto mode:** timers, window logic, auto guards.
6. **Live broker:** signing, order flow, TP/SL verification. Only when the owner asks. First live test uses the smallest size the pair allows.
7. **Deployment:** systemd unit, README, move to the server.

---

## 17. Things the owner should keep in mind

- The signal provider's results are unverified. Paper mode exists to measure them before any money is used.
- The provider's own profit card showed an entry about three minutes before the signal was posted, so followers always enter later and at a different price. The slippage guard is the protection against this.
- Bitunix charges its trading fee on every real trade. That cost cannot be removed.
