# Kestrel

A Telegram signal bot for Bitunix futures.

Kestrel watches one Telegram channel for trade signals, turns each signal into a card in a private Telegram bot, and waits for the owner to approve or reject it. Approved trades open on Bitunix USDT perpetual futures with a take profit and a stop loss attached.

It starts in **paper mode**: no real orders and no real money, only simulated trades at live prices, so the signal provider can be measured first.

Full specification: [BUILD_BRIEF.md](BUILD_BRIEF.md)

## Status

Milestones 1 to 7 are built. The listener reads the signal channel and every signal becomes a card in your control bot. You edit it, approve it, and the paper broker trades it at live Bitunix prices. Every channel signal is also traded in the baseline book, to measure the provider. Night auto mode can place a channel signal by itself inside the night window, but it is **off** until you switch it on.

Milestone 6 adds the live broker: real orders on Bitunix, with the TP and SL on the exchange. It stays **off** until both switches are on: `LIVE_ENABLED=true` in `.env` and `/live confirm` in the bot. A restart always comes back in paper mode. "Live trading" below explains it all, and the first real test trade.

Milestone 7 adds what is needed to run the bot on a Linux server: a systemd service, a setup script and an update script. [DEPLOY.md](DEPLOY.md) walks through the move to an AWS server, from the AWS console to the first start.

The UI redesign (step 1) gives the bot a new look: cards are pictures with the kestrel mascot and a short "tree" caption, one message follows each trade from the card to its result, and there are a home screen (`/start`), ✋ Close now on open trades and share cards (`/card`). Nothing about trading changed: every guard, approval rule, night auto rule and risk calculation is as it was.

| # | Milestone | State |
|---|---|---|
| 1 | Skeleton and parser | Done |
| 2 | Market data and paper broker | Done |
| 3 | Control bot | Done |
| 4 | Listener | Done |
| 5 | Night auto mode | Done |
| 6 | Live broker | Built; off by default; the first real test trade is still to do ("Live trading") |
| 7 | Deployment | Done: running on the AWS server since 15 Nov 2026 ([DEPLOY.md](DEPLOY.md)) |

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

The tests need no `.env` file, no Telegram account and no internet connection. The `plan` and `check` commands need the internet, because they ask Bitunix for prices. `run` needs a `.env` file: the control bot needs the two values from the next section, and reading the channel needs the three values and the login of "Setting up the listener". No Bitunix key is needed, except for live trading.

## Setting up the control bot

The control bot is a Telegram bot of your own. It needs two values in a file called `.env`.

1. **Create the bot.** In Telegram, open a chat with `@BotFather` (the one with the blue tick) and send `/newbot`. Give it a name, then a username that ends in `bot`. BotFather answers with a token that looks like `1234567890:AAH...`. Treat it like a password: whoever has it controls the bot.

2. **Find your numeric Telegram ID.** It is a number such as `123456789`, not your @username. Either:
   - send any message to `@userinfobot`, which answers with your ID, or
   - without a third party: send your new bot any message, then open `https://api.telegram.org/botTOKEN/getUpdates` in a browser, with your token in place of `TOKEN`. Your ID is the number after `"from":{"id":`.

3. **Write both into `.env`.** Copy the template and fill in the two lines:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

   ```
   TG_BOT_TOKEN=1234567890:AAH...
   OWNER_ID=123456789
   ```

   `.env` is never committed to git. `python -m kestrel check` shows which values are filled in, without printing them.

4. **Open your bot's chat and press Start.** A bot may only write to someone who has started it.

## Setting up the listener

The listener reads the signal channel. A normal bot cannot read a channel it does not run, so the listener logs in as a Telegram **user**: an account that has joined the channel. Use a spare account if you have one, otherwise your main account. The listener only ever reads. It never sends, joins, reacts or forwards anything.

It needs three more values in `.env` and a login, done once.

1. **Get the API ID and hash.** In a browser, log in at <https://my.telegram.org> with the phone number of the listener account. Telegram sends the login code to the Telegram app of that account. Open **API development tools** and fill in the form: App title `Kestrel`, Short name `kestrel`, Platform `Desktop`. The URL and the description may stay empty. The page then shows **App api_id** (a number) and **App api_hash** (32 letters and digits). The hash belongs to your account: treat it like a password.

2. **Name the channel.** Open the channel's info in Telegram. If it has a link such as `t.me/channelname`, the part after `t.me/` is its username. If it has no link, open the channel in Telegram Web (<https://web.telegram.org>): the number at the end of the address is its ID, for example `-1001234567890`. Any of these forms works: `channelname`, `@channelname`, `https://t.me/channelname`, `-1001234567890`, `1234567890`.

3. **Write the three values into `.env`:**

   ```
   TG_API_ID=1234567
   TG_API_HASH=0123456789abcdef0123456789abcdef
   CHANNEL=channelname
   ```

4. **Join the channel with the listener account**, in the Telegram app, if it has not joined yet. New posts only reach an account that has joined. The bot never joins by itself.

5. **Log in, once:**

   ```powershell
   .venv\Scripts\python -m kestrel login
   ```

   It asks for the phone number of the listener account (with the country code, for example `+234...`), then for the code Telegram sends to that account's Telegram app, then for the two-step verification password if the account has one. It ends by naming the account and the channel it found, so you can see that both are the right ones.

   The login is saved in `kestrel_listener.session` in the project folder. **That file works like the account's password**: whoever has it can use the account. It is never committed to git, and on the Linux server the bot closes it to other users. If it is ever copied or lost, end it in Telegram (**Settings → Devices**, the session called "Kestrel listener") and log in again.

6. **Turn on two-step verification** for the listener account, if it is not on: in Telegram, **Settings → Privacy and Security → Two-Step Verification**. Then a stolen login code alone is not enough to take the account.

7. **Check it:**

   ```powershell
   .venv\Scripts\python -m kestrel check
   ```

   The line to look for is `Listener: logged in, channel ... (joined)`.

## What you can run today

**Run the bot.** This starts the listener, the control bot, the paper broker and the signal ledger. It runs until you press Ctrl+C:

```powershell
.venv\Scripts\python -m kestrel run
```

The bot says hello in Telegram, and then `👂 Watching` and the channel's name. From then on every signal in the channel becomes a card. Posts that came in while the bot was off are fetched first and get `LATE` cards. Without the listener's values or login, `run` starts the control bot alone and says why the channel is not being read.

Send the bot `/start` for the list of commands, or make a card yourself:

```
/trade ETH long entry cmp lev 5
```

The section "The control bot" below describes the card and every command.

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

**Check the Bitunix key**, once it is in `.env` (live trading only). It makes signed reads, places nothing and does not touch Telegram, so it is safe while the bot runs:

```powershell
.venv\Scripts\python -m kestrel bitunix
```

"Live trading" below explains what it prints.

**Check the setup.** Shows which `.env` values are filled in (names only, never the values), whether the control bot has what it needs, whether the listener is logged in and has joined the channel, creates the database, lists every setting, reports any clash between settings, and says whether Bitunix can be reached:

```powershell
.venv\Scripts\python -m kestrel check
```

**Back up the database.** Makes a safe copy of `kestrel.db` in `backups/`, named after the date and time. It works while the bot is running, and it never overwrites a file. Give a file name to choose where the copy goes:

```powershell
.venv\Scripts\python -m kestrel backup
.venv\Scripts\python -m kestrel backup backups\before-the-update.db
```

A plain file copy of `kestrel.db` can miss the latest saves, because SQLite keeps them in `kestrel.db-wal` for a while. The backup copy holds everything in one file.

## The control bot

The bot talks to one person: the Telegram user whose ID is `OWNER_ID`, in the private chat. Anyone else who finds the bot gets no answer at all.

### The card

Every signal becomes a card: each signal from the channel, and each trade you make yourself. A card is a picture with a caption. The picture shows the pair, LONG or SHORT, market or limit entry and the time of the post, next to a cartoon of the kestrel (a different one each time). The caption holds the plan:

```
🟢 JCT/USDT · LONG · 5x
PAPER · from WILSON SPACE · 13:43
▸ the post (tap to unfold)
🎯 Plan
├ Entry  market ≈ 0.002091
├ TP     0.002258 (post 0.6) ✱
├ SL     0.002008 (post 0.00172) ✱
├ Lev    5x (post 6x) ✱
└ Size   5 USDT · 25 USDT position
⚖️ Risk
├ At SL  −1.02 USDT (−20.4%)
├ At TP  +1.97 USDT (+39.4%)
└ Liq    ≈ 0.001707
✱ changed by your limits · now 0.002091, up 1.95% since the post
⏳ Edit anything below, then Approve. Open until 14:13.

[ 💵 Amount ] [ ⚡ Leverage ] [ 📍 Entry ]
[ 🎯 TP ] [ 🛡️ SL ] [ ❔ Why ✱ ]
[ ✅ Approve ] [ ❌ Reject ]
```

- The first line names the trade. 🟢 is a long, 🔴 a short.
- The second line holds the badges: `PAPER` or `LIVE`, then `MANUAL`, `LATE`, `DIRECTION INFERRED` or `PAIR INFERRED` when they apply. A post is `LATE` when it was more than 60 seconds old when the bot first saw it. Then where the signal came from (the channel's name is a link to the post) and when it was posted. A late one also says how old the post was when it was found.
- A value your limits changed shows what the post said and a ✱. **❔ Why ✱** then explains each change in a pop-up. A value you typed shows in bold with ✎. A value the post did not give at all says `(default)`.
- The Risk lines give the loss at the SL and the gain at the TP in USDT and as a % of the margin, after both fees.
- When the post's SL was replaced because it sits beyond liquidation (or inside the safety buffer) at this leverage, a line says up to which leverage it would fit: `ℹ️ The post's SL fits at up to 3x.`
- Under the numbers the card lists what stands in the way of the trade, one line each: **⛔ Cannot be placed**, **⚠️ Needs a second tap**, and ℹ️ notes.
- A pair that Bitunix does not list still gets a card. It says "not tradable on Bitunix" and has only the Reject button.
- The picture never names the channel: pictures get shared.

The prices on a card are from the moment it was last drawn. The card is drawn again each time you edit it or tap Approve.

The last line says where the card stands: waiting until a time, rejected or expired. A night card that counts down says `🌙 Auto-executes at 01:31:00` instead (see "Night auto mode" below).

A caption may be 1024 characters at most, so the post is shortened to about 300 characters, and folded away until you tap it. If a picture cannot be drawn or sent, the same caption arrives as a plain text message: a signal is never lost because of a picture.

### Editing

Tap **Amount**, **Leverage**, **Entry**, **TP** or **SL**. The bot asks under the card, showing the value it has now and the price, and takes your next message as the answer. It then says what the new value does (`✅ TP set to 0.0023 (your edit)` and the gain at the TP), and the same card is redrawn in place.

- For Entry, a number makes a limit order at that price, and `market` goes back to a market order.
- For TP, a price, or a profit % of the margin: `600%` (of the price when `PCT_BASIS=price`). The % is kept, so the TP stays at 600% when you change the leverage or the amount afterwards; the card shows the price it comes to, as your edit. The question shows the TP now and the post's TP, each with its %.
- `reset` takes your own edit away again, so the card returns to the signal's value or the default.
- **↩️ Keep** under the question, or `/cancel`, drops the question and changes nothing.
- A stop loss or take profit that cannot be used (on the wrong side of the entry, or too close to liquidation) is not saved. The bot says why.

### Approve, Reject and expiry

**Approve** works the plan out again at that moment and runs every guard again. Then one of three things happens:

- **Nothing stands in the way:** the paper broker places the order, and the card turns into the open trade (see "After the order" below).
- **Something refuses the trade** (trading is paused, a position is already open on the pair, the balance is too low, the call is over): nothing is placed, a pop-up says why, and the card stays open. After you have fixed the cause, Approve works.
- **A warning** (the price has run more than `SLIPPAGE_LIMIT_PCT`, or has already reached the signal's take profit): nothing is placed, a pop-up shows the warning, and the button changes to **⚠️ Approve anyway**. A second tap within two minutes places the order. After two minutes, or after an edit, the bot warns again with fresh numbers.

A stop loss or take profit that you typed is never swapped for a default behind your back. If the price moves through it while the card waits, Approve is refused until you type another one.

**Reject** closes the card. A card that gets no answer within `CARD_TTL_MIN` **expires** and can never execute. Working on a card (an edit, or an Approve that was refused or answered with a warning) gives it its full time again. A closed card keeps its text and loses its buttons.

### Night auto mode

Night auto mode places a channel signal without a tap, while you sleep. It is **off** until you send `/auto on`. `/auto on` answers with the settings it will use, so check them there first.

When it is on and a channel signal arrives inside the night window (`AUTO_WINDOW_START` to `AUTO_WINDOW_END`, on your clock in `TIMEZONE`), the card counts down:

```
🌙 Auto-executes at 01:31:00 unless you tap a button. A tap stops the countdown, and the card then waits for your answer until 02:00.
```

- If nobody touches the card for `AUTO_TIMEOUT_SEC`, the bot works the plan out again at that moment, with `NIGHT_AMOUNT_USDT`, and runs every guard. If all of them pass, the trade is placed and the bot reports it, marked `🌙 Night auto mode placed this trade`.
- If a guard stands in the way, nothing is placed. The card says why (`🌙 Auto mode did not place this trade: ...`) and then waits for Approve like a daytime card, until `CARD_TTL_MIN`. A warning that would need a second tap by day (the price has run past `SLIPPAGE_LIMIT_PCT`, or has reached the signal's TP) also makes auto mode skip.
- A night card keeps the night amount for its whole life, even after you tap it, unless you edit the amount. Approve places what the card shows.

A card that arrives inside the window while auto mode is on carries the night watch picture, whether it counts down or waits.

**What stops a countdown.** Any tap on the card (an edit button, Approve, Reject, Why ✱), a channel edit of the post, `/auto off` (or `/set AUTO_ENABLED false`), and a restart of the bot. The card says which one. A stopped countdown never starts again: the card waits for your answer. `/pause` does not stop a countdown, but the pause guard refuses the trade when it runs out.

**What never auto-executes.** These cards get no countdown, even inside the window. Each says why, and waits for Approve with the daytime amount:

- manual cards (`/trade`, or a photo) and `LATE` cards;
- an inferred pair or direction (`PAIR INFERRED`, `DIRECTION INFERRED`);
- a signal whose own SL was on the wrong side of the entry, so that the default SL replaced it. The post is probably bad, or a number was misread. An SL replaced for being at or beyond liquidation does not hold a card back.
- a post whose direction comes from the word `sell` and that has no TP and no SL. It may mean "close the trade", not "open a short".
- a pair Bitunix does not list (it has no Approve button anyway).

**The two limits that bind auto mode only:**

- `MAX_AUTO_TRADES_PER_NIGHT`: auto mode places at most this many trades between the opening of the window and its end. Then it refuses, and the card waits.
- `DAILY_LOSS_LIMIT_USDT`: when your trades' losses since midnight reach it, auto mode **switches itself off** and tells you, and every countdown stops. It stays off until you send `/auto on`. Turning it back on the same day is allowed, but the bot warns that today's loss still refuses auto trades, and the first refusal switches it off again.

A card that arrives inside the window and counts down past `AUTO_WINDOW_END` still executes: arriving inside the window is what counts.

`/status` shows whether auto mode is on, the window, whether it is night now, the auto trades tonight and the cards counting down.

### After the order

The card stays one message for the trade's whole life. Its caption changes:

- **Open:** `📈 Open since 14:02 · 8 min`, then the entry, the price now, the result so far (after both fees), the TP and the SL. **🔄 Refresh** fetches the price again. A folded **🧾 Fill details** holds the fill price, the quantity, the fee, the liquidation estimate and the time each stage took (posted → detected → card sent → approved → order confirmed).
- **Waiting to fill** (a limit order): its price, the TP and SL it will get, and when it is cancelled if it has not filled. **✋ Cancel order** cancels it, after asking.
- **Closed:** how it ended (take profit, stop loss, by you, at the time limit, or liquidated), when it opened and closed, the result in USDT and in % of the margin, and how long it was held.

A limit order that fills, and one that is cancelled, also get a short reply under the card, so you are told. A night auto trade gets one too.

**✋ Close now** on an open trade asks first, under the card: the price, the result it would give, and that it closes at the market price, win or lose. **✅ Yes, close it** closes it the same way as `/close`. **↩️ Keep it open** takes the question away.

When a trade closes, a **result picture** follows: the result in % of the margin, big, with the USDT amount, the entry, the exit and how long it was held. A loss, a win, and a big win (the whole margin or more) each get their own cartoons. Under it:

- **🖼️ Share** makes a share card. The bot asks whether to show the USDT amount: **💵 % and USDT**, or **🙈 Only %**. **🎲 Another picture** draws it again with another cartoon. Hold the picture to forward or save it.
- **📈 Stats** sends `/stats`. **🗑️ Delete** removes the message.

`/card JCT` makes a share card of the latest closed trade on that pair, and `/card` alone of the latest closed trade of all.

### Home and status

`/start` shows the welcome picture, your desk (mode, balance, open trades, channel, night auto) and the list of commands, folded away until you tap it. Its buttons do what the commands do: 📊 Status, 📂 Positions, 📈 Stats, ⚙️ Settings, 🌙 Night auto and ⏸️ Pause (▶️ Resume while paused). 🌙 Night auto only says whether auto mode is on: switching it on is always a typed `/auto on`.

`/status` is a picture of the paper balance, its change since the start, the trades won and lost, and the night window when auto mode is on. The caption gives the balance in one line and folds the rest away: the pause switch, auto mode, the channel, open trades, waiting cards, the free balance and today's result. **🔄 Refresh** draws it again.

The bot's own profile photo is set by you, once: in `@BotFather` send `/setuserpic`, choose the bot, and send `advisor/design/art/cartoon/avatar.png`.

### What happens to each channel post

The listener hands every new post to the pipeline ([kestrel/pipeline.py](kestrel/pipeline.py)), which decides what it is:

- **A signal** (it has a pair and a direction): you get a card, and the baseline book trades it (see "The signal ledger" below). Nothing of yours is traded until you tap Approve.
- **An update about an open trade:** it is passed on to you as information, marked `ℹ️ Update`, and nothing is acted on. A post counts as an update when it names the pair of an open trade (`Ake 🔥 Tp 0.6`). A post that names no pair at all counts when it repeats the exact TP or SL of an open trade (`Check out your profit / Tp 0.5 / Sl 0.09200`). The values compared are the ones the signal wrote, and also the TP and SL the trade really has, since a default may have replaced the signal's own. When several trades match, the ones matching the most values win, and if that still leaves more than one, the message lists them all. When one of them is your own trade, the message adds where it stands now (`📈 Your JCT trade: now +12.5% · +0.63 USDT`), with **🔄 Refresh** to work it out again and **✋ Close now**, which asks first, as on the card.
- **Anything else** (adverts, chat, a picture without text): ignored.

Each post is handled once, in the order of the channel, and the bot remembers the last one it handled. When it starts, and every time the connection comes back, it first fetches the posts it missed. On the very first run there is nothing to catch up on: it starts from the newest post and leaves the channel's history alone.

**Edited posts.** When the channel edits a post:

- If its card is still waiting, the post is read again and the card is redrawn in place with the new values. A short message under the card says so. Your own edits on the card stay.
- If its card is closed (approved, rejected or expired), nothing changes. If you had approved it, the bot tells you about the edit, because the trade still has the old values.
- If the edit leaves no signal (the post now says "deleted, sorry"), the card is left as it is and a message under it says so. Reject it if the call was withdrawn.
- A post that only becomes a signal through an edit gets a card then. It counts as posted at the time of the edit, because that is when it became readable.

### Manual trades

Send `/trade` followed by the trade, or a photo with the trade as its caption:

```
/trade AKE long entry cmp tp 0.4 sl 0.002 lev 5 amt 10
```

- The same parser reads it, so a whole post pasted after `/trade` works too.
- If the pair or the direction is missing, the bot asks for it.
- `amt 10` sets the amount. Only a manual trade can do that. A channel post never sets the stake.
- A photo is kept as a reference: the card hangs under it as a reply. The bot does not read text out of pictures.

### Commands

| Command | What it does |
|---|---|
| `/start` | The home screen: a welcome picture, your desk, the list of commands, and buttons for the common ones. |
| `/status` | A picture of the balance and the results, and the details: pause switch, auto mode (its window, auto trades tonight, cards counting down), whether the channel is being read, open positions, waiting cards, free balance, today's result. In live mode the balance is the Bitunix futures account's, and the details add what positions and orders hold. |
| `/card <pair>` | A share card of the latest closed trade on that pair, with or without the USDT amount. `/card` alone takes the latest closed trade of all. |
| `/positions` | Open positions and waiting limit orders, with the result so far. Live trades are marked `LIVE`, also in paper mode. |
| `/trade <text>` | Makes a card for a trade of your own. |
| `/close <pair>` | Closes the position on that pair at the market price, or cancels its waiting limit order. Works while paused, and on a live trade in paper mode. |
| `/stats` | Wins, losses, win rate, average win and loss, total after fees, and expectancy. Your trades and the baseline book are shown apart, each led by its number of closed trades. |
| `/export` | Sends two CSV files: every signal and every trade. The `signal_id` column links them. The signals file also has the price at the time of each post, what the baseline book did with it, and the best and worst price in the 24 and 72 hours after it. In the trades file, `auto` says which trades night auto mode placed. |
| `/settings` | Lists every setting. Changed ones are marked `*`. |
| `/set <KEY> <value>` | Changes a setting. `/set KEY` alone explains that setting. |
| `/pause`, `/resume` | The kill switch. While paused, nothing executes. |
| `/auto on`, `/auto off` | Night auto mode. `/auto on` lists the settings it will use. `/auto off` stops every countdown. `/auto` alone says whether it is on. |
| `/paper` | Back to paper mode. Live trades that are open stay on Bitunix and are still watched. |
| `/live confirm` | Live mode: Approve places real orders on Bitunix. Needs `LIVE_ENABLED=true` and the Bitunix keys in `.env`, and checks the key first. `/live` alone says what it needs. |
| `/cancel` | Drops the question the bot is asking. |

## Live trading

Live mode sends **real orders** to Bitunix USDT perpetual futures, with real money. Bitunix has no test environment: every order the live broker sends is real. Live mode stays off until both switches are on:

1. `LIVE_ENABLED=true` in `.env`, and
2. `/live confirm` in the bot, after every start of the bot. **A restart always comes back in paper mode**, and the hello message says so.

### Making the API key

On bitunix.com, logged in: the profile icon → **API** (API Management) → **Create API**.

- **Purpose:** Trading API. Not Copy Trading, and not "Bind third-party app".
- **Permission:** Trade. The bot also reads the balance and the positions. If the form has separate boxes, tick only reading and futures trading. **Never tick withdrawal or transfer.**
- **IP address:** the server's, `13.53.243.178`, and no other. The key then works from the server only, not even from the laptop. If the server's address ever changes, see DEPLOY.md, "Live trading on the server".
- Confirm with the code Bitunix e-mails you. Bitunix shows the secret key **once**: paste both keys straight into the server's `.env` (DEPLOY.md shows how). Never put them in a chat, an e-mail or the laptop's `.env`.

### Checking the key

On the server:

```bash
cd ~/Kestrel && .venv/bin/python -m kestrel bitunix
```

```
Bitunix key check (reads only, places nothing)

  BITUNIX_API_KEY      set
  BITUNIX_SECRET_KEY   set
  LIVE_ENABLED         false

Public API: reachable, 604 pairs listed (0.41 s)
Signed request: the key works from here (0.38 s)
  Futures account  5 USDT free, 0 USDT in orders, 0 USDT in positions
  Position mode    one-way
  Open positions   none
```

It never prints the keys, places nothing, and does not touch Telegram, so it is safe while the bot runs. When Bitunix refuses, the line says why:

| Code | Meaning |
|---|---|
| 10004 | The IP address on the key is not this server's. |
| 10007 | The signature was refused: a key was copied wrong (cut short, or with a space). |
| 403 | The key lacks the Trade permission. |
| 10011 | The server's clock is more than a minute off. |

### Switching on and off

Set `LIVE_ENABLED=true` in `.env`, restart the bot, and send `/live confirm`. The bot first checks the key with a signed read, then answers with the free balance on Bitunix, the position mode, the amount per trade, and whether night auto mode is on. **With auto mode on, a night card that counts down places a real order.** Every card now carries the `LIVE` badge.

`/paper` switches back. Either switch stops every countdown, so a night card never places a real order it started counting for on paper, or the other way round. Every waiting card is drawn again with its new badge.

### What Approve does in live mode

1. It refuses if Bitunix already holds a position on that pair that Kestrel did not open.
2. It sets the pair to isolated margin and the plan's leverage, when they are not set so already.
3. It reads the position mode (one-way or hedge).
4. It saves the trade, then sends the order with its TP and SL attached: a market order for a market entry, a limit order for a price you typed. The order carries a clientId made from the signal and the trade. If Bitunix's answer is lost, the bot asks for the order by that clientId; it never sends it twice.
5. As soon as anything has filled, it checks that Bitunix holds the stop loss (and the TP). A missing one is placed on the position. If that fails too, you get a 🚨 message and the position is closed at market (`SL_FAIL_ACTION=close`).
6. The card turns into the open trade, as in paper mode.

The stop loss triggers on Bitunix's mark price, which is also what liquidation follows; the take profit triggers on the last price, like the chart.

### After the order

While a live trade runs, the bot looks at it on Bitunix every 5 seconds:

- **A limit order that fills** is reported under the card. One that runs out of time (`LIMIT_TTL_MIN`) is cancelled. If part of it had filled, that part stays open, and its stop loss covers exactly that part: it is checked as soon as anything fills, and again whenever more fills.
- **A position that closes** on Bitunix (TP, SL, liquidation, or by hand in the app) gets its result picture. The numbers are Bitunix's own: fill and close price, both fees, and the funding.
- **✋ Close now** and `/close` close at market (Bitunix's flash close). ✋ Cancel order on a waiting order cancels it; a part that had filled stays open with its TP and SL.
- **A position Kestrel did not open** is reported once and left alone.
- `/status` shows Bitunix's futures balance, and what positions and orders hold of it.

**After a restart** the bot is in paper mode, but it still looks after the live trades: the first look checks every one of them against Bitunix, stop loss included, and reports `🔎 Live trades checked against Bitunix`. A trade that closed while the bot was off is reported then. `/positions` lists live trades with a `LIVE` mark, and ✋ Close now and `/close` work on them in paper mode too. New live orders wait for `/live confirm`.

### The first test trade

The smallest real trade: **2 XRP**, about 1.9 USDT of position (XRPUSDT's minimum on Bitunix).

1. In the Bitunix app, move about 5 USDT into the **futures** account.
2. Keep night auto mode off (`/auto off`).
3. On the server, run `python -m kestrel bitunix` (above) until it says the key works.
4. Set `LIVE_ENABLED=true` in `.env`, restart the bot, and send `/live confirm`.
5. Send `/trade XRP long entry cmp lev 2 amt 1`. The card should show **Size 1 USDT** and a position of about 1.9 USDT (2 to 2.1 XRP). Approve only then.
6. The card turns into the open trade. In the Bitunix app, check that the XRP position shows a TP and an SL.
7. Tap **✋ Close now**, then **✅ Yes, close it**. The result follows.
8. Send `/paper`.

It costs about 0.002 USDT in fees, plus what the price does while the trade is open (at 2x on 1.9 USDT, a 1% move is about 0.02 USDT). If Bitunix refuses the order, nothing is placed and the pop-up says why.

## Layout

| Path | Job |
|---|---|
| [kestrel/listener.py](kestrel/listener.py) | Reads the channel as a Telegram user, with Telethon. Read-only. Catches up after a restart or a lost connection. |
| [kestrel/auto.py](kestrel/auto.py) | Night auto mode: the window, which cards may count down, and their timers. |
| [kestrel/pipeline.py](kestrel/pipeline.py) | What happens to each channel post: a card, an update passed on, or nothing. Edited posts. |
| [kestrel/ledger.py](kestrel/ledger.py) | The signal ledger: the baseline book, and the best and worst price after each signal. |
| [kestrel/parser.py](kestrel/parser.py) | Turns the text of a post into a `Signal`, or says why it is not one. |
| [kestrel/market.py](kestrel/market.py) | Bitunix public data: trading pairs, prices, position tiers, past prices. No API key. |
| [kestrel/risk.py](kestrel/risk.py) | Turns a `Signal` into a `TradePlan`, with all fallbacks, and checks the guards. |
| [kestrel/bot.py](kestrel/bot.py) | The control bot: cards, edits, Approve and Reject, manual trades, commands. |
| [kestrel/cards.py](kestrel/cards.py) | The words of every message, its buttons, and what goes on each picture. No Telegram in it, only text. |
| [kestrel/picture.py](kestrel/picture.py) | Draws the pictures (1200×675) with Pillow: signal, result, share, status, welcome, night. Picks the cartoon for each. |
| [kestrel/assets/](kestrel/assets/) | The kestrel cartoons (`art/`, JPEG) and the two fonts with their licences (`fonts/`, Space Grotesk and Inter, both under the SIL Open Font License). |
| [kestrel/stats.py](kestrel/stats.py) | The numbers behind `/stats` and the CSV files behind `/export`. |
| [kestrel/brokers/paper.py](kestrel/brokers/paper.py) | The paper broker: simulated trades at live prices. |
| [kestrel/brokers/bitunix.py](kestrel/brokers/bitunix.py) | The live broker: signed requests to Bitunix, real orders with TP and SL, the stop loss check, and the watcher that follows live trades. |
| [kestrel/brokers/base.py](kestrel/brokers/base.py) | What every broker can do. Both brokers follow it. |
| [kestrel/models.py](kestrel/models.py) | The data shapes: `Signal`, `TradePlan`, `Trade`, `Card` and the smaller ones. |
| [kestrel/config.py](kestrel/config.py) | Loads secrets from `.env`. Lists every runtime setting with its default and its validation. |
| [kestrel/store.py](kestrel/store.py) | SQLite storage: settings, signals, trades, cards, bookkeeping, event log. |
| [kestrel/main.py](kestrel/main.py) | The `run`, `login`, `check`, `bitunix`, `parse`, `plan` and `backup` commands, and logging. |
| [tests/](tests/) | Tests for all of the above. Telegram and Bitunix are played by fakes: the control bot's side, Bitunix's public data and a Bitunix futures account (which checks every signature) in [tests/conftest.py](tests/conftest.py), the listener's side in [tests/test_listener.py](tests/test_listener.py). |
| [tests/samples/real/](tests/samples/real/) | Real posts from the channel, one per file. |
| [tests/fixtures/bitunix/](tests/fixtures/bitunix/) | Real Bitunix answers recorded on 2026-11-14, so the tests need no network. |
| [.env.example](.env.example) | Template for the secrets file. |
| [deploy/](deploy/) | The server: the systemd service, `setup.sh` and `update.sh`. [DEPLOY.md](DEPLOY.md) explains them. |

`cards.py` and `stats.py` are not in the brief's module table. They were split out of `bot.py` to keep it readable. For the same reason, `pipeline.py` and `ledger.py` hold what the brief puts under the listener and paper mode: `listener.py` only deals with Telegram.

`auto.py` decides which cards may count down and runs the timers; placing the order is in `bot.py` (`fire_due`), next to Approve, Reject and expiry.

## How the parser reads a post

1. It looks for a line that says long, short, buy or sell. The line must be short (`Long position`) or carry a label (`AKE long entry cmp tp 0.4`), so ordinary sentences are not mistaken for calls.
2. It takes the trading pair closest to that line. This is why `still holding home/usdt` at the top of a post does not become the pair.
3. From there down, it reads the values after the labels entry, tp, sl, leverage and amt.

Two gaps are filled in from the rest of the post. The signal is then marked **inferred**:

- **Direction inferred.** No long/short word, but a pair on a line of its own with a TP and an SL below it. TP above SL means long; below means short.
- **Pair inferred.** A direction with no pair near it, in a post that names exactly one pair. That pair is used.

An inferred signal never auto-executes at night. Its card always waits for Approve.

The parser also notes when the direction came from the word `sell`. Such a post with no TP and no SL never auto-executes at night either.

## How a plan is built

The risk engine works the trade out in this order. Each rule is from section 6 of the brief.

1. **Amount.** `DEFAULT_AMOUNT_USDT`, or `NIGHT_AMOUNT_USDT` for a night auto-execution. A channel post can never set the amount. A manual trade may (`amt 10`).
2. **Leverage.** The signal's leverage, cut down to `MAX_LEVERAGE` and to the pair's own maximum on Bitunix. `DEFAULT_LEVERAGE` when the signal states none. With `MAX_LEVERAGE` 0 there is no cap of your own: the post's leverage, or one you type, is used up to the pair's maximum.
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
| A stop loss or take profit you typed on the card can no longer be used | Refused until you type another |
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

Trades are kept in two books. The **owner** book holds the trades you approved. The **baseline** book holds every channel signal, traded with the default settings, to measure the provider fairly. `/stats` shows the two apart.

## The signal ledger

Separate from your own decisions, every channel signal is measured the same way ([kestrel/ledger.py](kestrel/ledger.py)). That includes the calls you skipped or slept through.

**The baseline book** paper-trades every channel signal with the default settings, whether or not you approved it:

- It enters at the price when the post went out, as of the time of the post. A post found late (the bot was off) is entered at the price of its own minute, and the time since is replayed from one-minute candles. So a late post is measured as if it had been seen at once.
- It ignores your account: `/pause`, the balance, `MAX_OPEN_POSITIONS` and your own positions do not stop it. It measures the provider, not your account.
- It keeps the refusals that make a trade impossible: a pair Bitunix does not list or does not trade, a quantity below the pair's minimum, a leverage the position tier does not allow.
- One baseline trade per pair at a time. A second signal on a pair whose baseline trade is still running is recorded, but not traded.
- It trades the post as it was first seen. A later edit of the post does not change the baseline trade.
- When Bitunix cannot be reached, nothing is decided: the signal is tried again a minute later.

What the baseline book did with each signal is in the `baseline` column of the signals file from `/export`: `opened`, or `skipped:` and the reason.

**The best and worst price** in the 24 and the 72 hours after each channel signal is recorded once those hours have passed. "Best" is the highest price for a long and the lowest for a short. The signals file shows both prices, and each as a move in percent from the price when the post went out, positive in the trade's favour. They show how far each call ran, and how far it went against you first, whatever the TP and SL were.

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
- `sell` is read as short, as the brief says. A post such as `Ake/usdt` / `Sell now` that means "close the trade" produces a short card. With no TP and no SL that card never auto-executes: it waits for your Approve, at night too.
- A coin written without `/usdt` (`AKE long`) is only accepted next to the direction word, and never when its name is an everyday word. Write `HOME/USDT`, not `HOME`.

Risk engine:

- The liquidation price is an estimate. Bitunix also counts fees and uses the mark price. `LIQ_BUFFER_PCT` is the margin for that.
- When a signal lists several TPs, only the one picked by `TP_PICK` is considered.

Paper broker:

- An exit fills exactly at the TP or SL price. A real stop order slips a little.
- Between two price checks a quick spike can be missed. After a gap, a one-minute candle that touched both the SL and the TP counts as the SL.
- Funding fees are not simulated.

Control bot:

- Anything you send while the bot is not running is dropped when it starts again. This is on purpose: a tap or a `/close` from hours ago should not act late. The bot says so in its hello message.
- A question the bot is asking (a new value, a missing pair) and a pending "Approve anyway" are kept in memory only. After a restart, tap the button again.
- A card does not refresh by itself. Its prices are from the last time it was drawn. Approve always works from fresh prices.
- A limit entry more than `SLIPPAGE_LIMIT_PCT` away from the market price gets the slippage warning, also when you typed that entry yourself.
- `/stats` calls fewer than 30 closed trades a small sample. The 30 is a rule of thumb in [kestrel/stats.py](kestrel/stats.py), not a setting.
- A card that Telegram could not deliver (the bot's connection was down at that moment) is not sent again. The signal and its baseline trade are still recorded, and the event log says `card_not_sent`.
- A card's picture is drawn when it is sent, and again only when the entry changes or the channel edits the post. Other edits change the caption, not the picture.
- Which cartoon was used last for each kind of picture is kept in memory, so the first picture after a restart may repeat the last one.
- Drawing a picture takes a few hundred milliseconds on the server. It runs beside the bot, so nothing waits for it, but a card arrives that much later than a text would.
- Cards sent before the redesign stay text messages. They are still edited, as text, through the rest of their trade.

Night auto mode:

- A countdown lives in memory. After a restart it is not resumed: the card says so and waits for Approve.
- A card held back at night (late, inferred, a bare sell, an SL on the wrong side) keeps its note if the channel edits the post. It still waits for Approve.
- `DAILY_LOSS_LIMIT_USDT` counts the losses of all your trades since midnight in `TIMEZONE`, the ones you approved too, not only the auto trades.
- The window is checked when the card arrives, not when it fires: a card that arrives at 06:59 fires after 07:00.

Live broker:

- The tests play Bitunix with a fake built from its API docs. The first test trade is the first contact with Bitunix's real signed answers; a field Bitunix names differently from its docs would show there.
- How a live trade ended is read from its close price, because Bitunix does not say: a close by hand in the app near the TP or the SL counts as the TP or the SL.
- A position the bot closed because its stop loss could not be placed shows as "closed by you". The 🚨 message says what really happened.
- `MAX_HOLD_HOURS` applies to paper trades only. A live trade stays open until its TP, its SL, or you.
- Live trades are followed every 5 seconds with ordinary requests, not a WebSocket stream. Their TP and SL are on Bitunix, so nothing waits for the bot.
- The daily loss limit and `/stats` count the trades of the mode the bot is in. The baseline book always trades on paper.
- If the server's address changes, the key stops working until its IP is updated on Bitunix (DEPLOY.md).

Listener:

- On the very first run the bot starts from the newest post. The channel's history is not traded in the baseline book.
- At most 500 missed posts are fetched in one go. After a longer gap, the rest come at the next reconnect.
- An update post that names no pair is matched by its TP or SL only when they are exactly the same numbers as an open trade's. `Tp 0.50` matches `0.5`; `Tp 0.49` does not.
- An update post is passed on only while the trade it is about is open. One that comes after the trade closed is ignored.
- Telethon reconnects by itself after a short drop. To fetch what was missed meanwhile, the bot hooks into a part of Telethon that is not documented. A test checks that this part still exists, so a Telethon update that removes it fails the tests instead of going unnoticed.

## Safety

- Secrets live in a `.env` file that is never committed.
- The Telegram session file and the database are never committed. On Linux the session file is closed to other users.
- The listener only reads the channel. It never sends, joins, reacts or forwards. The tests play Telegram with a client that has only reading methods, so any other call would fail them.
- The control bot answers only `OWNER_ID`, and only in the private chat.
- Nothing executes without a tap on Approve, and Approve runs every guard again first. The one exception is night auto mode. It is off until you send `/auto on`, works only inside the night window and only for channel signals that nothing holds back, and runs every guard (plus its own two) at the moment it fires.
- Live trading stays off until two separate switches are turned on: `LIVE_ENABLED=true` in `.env`, and `/live confirm` in the bot. A restart always comes back in paper mode. The paper broker only writes to the local database.
- The Bitunix key has the Trade permission only (no withdrawals), is locked to the server's IP address, and lives in the server's `.env` only. It is never logged or shown: `python -m kestrel bitunix` prints only whether it is set.
- A live position never stays without a stop loss on Bitunix: the bot checks after every fill and after every restart, places a missing one, and closes the position if it cannot (`SL_FAIL_ACTION=close`).
