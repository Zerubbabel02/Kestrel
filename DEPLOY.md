# Moving Kestrel to a server

This moves the bot from the laptop to an always-on Linux server, so it keeps running when the laptop sleeps or its internet drops. The server is an Amazon Web Services (AWS) **EC2 instance**, a virtual machine running Ubuntu, on your account's **Free plan**. On the server, systemd (Linux's service manager) starts the bot at boot and restarts it if it stops.

Steps 1 to 3 happen in the AWS console in a browser, and only you can do them. From step 4 on everything is typed in a terminal and can be done for you.

Words used below:

- **EC2 instance**: a virtual machine in AWS's data centre.
- **SSH**: the encrypted remote terminal you use to type commands on the server. Windows 11 has it built in (`ssh` and `scp`).
- **Key pair**: a pair of keys that let the laptop log in to the server without a password. AWS keeps the public half. You download the private half once, as a `.pem` file, and it stays on the laptop.
- **Security group**: the server's firewall. It says which connections from outside may reach the server.
- **scp**: copies files over SSH.

## The Free plan and its credits

Your account is on AWS's Free plan: USD 100 of credit, no card on file. The plan ends on **15 May 2027**, or earlier if the credit runs out. Then **AWS closes the account**: the server stops, and with it the bot. AWS keeps the data for 90 days. Upgrading to the Paid plan within those 90 days gets it all back. After that, everything is deleted.

The server draws on the credit every hour it exists. At Stockholm prices (November 2026, from price lists outside AWS, so treat them as estimates):

| What | Price | A month |
|---|---|---|
| t4g.micro instance (2 vCPU, 1 GB of memory) | about $0.0086 an hour | about $6.30 |
| Its public IPv4 address | $0.005 an hour | about $3.65 |
| 8 GB disk (gp3) | about $0.08 per GB a month | about $0.70 |
| **Together** | | **about $10.65** |

Six months come to about $64, which leaves about $35 of the $100 spare. The real balance is in the console: **Billing and Cost Management → Credits**. The console's home page also shows the days left on the plan. Look every two weeks or so. The console home also lists a few activities that each add credit, up to $100 more. Launching an EC2 instance is one of them, so step 3 may already earn some.

### ⚠️ What uses up the credit faster

When the credit is gone, the account closes, even before 15 May. Avoid these:

- **A bigger instance type.** The Free plan also allows t3.small, t4g.small, c7i-flex.large and m7i-flex.large. They cost two to ten times as much. A c7i-flex.large alone would use the whole $100 in about six weeks. Kestrel needs only a t4g.micro.
- **"Unlimited" CPU credits.** t4g and t3 instances start in **Unlimited** mode. In that mode, when the instance works hard for a long time, AWS charges extra for the extra CPU. Step 3 switches the instance to **Standard**, which slows it down instead of charging. Kestrel is far below the limit either way. Drawing the pictures on the bot's messages (since the UI redesign) takes a few hundred milliseconds of CPU each, which changes nothing here.
- **A second instance**, a test instance, or one left running in another region. Every instance costs the same again. The region menu (top right) shows only one region at a time. **EC2 → Global View** lists all of them.
- **Elastic IP addresses.** A spare Elastic IP that is attached to nothing costs $3.65 a month. Kestrel only needs one if you want the Bitunix key's IP lock to survive a stop and start of the server (see "Live trading on the server").
- **More disk, snapshots and saved images (AMIs).** Each one is charged every month, until it is deleted. A disk you detach from the instance keeps costing until it is deleted too.
- **Extras the console offers**: a NAT gateway (about $35 a month on its own), a load balancer, an RDS database, detailed monitoring. Kestrel needs none of them. Say no to anything the console offers beyond the steps below.
- **Large downloads from the server.** The first 100 GB a month leaving AWS are free, and Kestrel uses a tiny part of that: each picture it sends to Telegram is about 200 KB, so even a busy day of cards is a few MB. Copying big files out every day would not be free.

Stopping the instance saves the instance's and the address's share, but not the disk's. **Terminate** deletes the instance and its disk for good, along with the database on it. Only terminate after the database is safely copied off.

## 1. Choose the Stockholm region

Sign in at <https://console.aws.amazon.com>. In the region menu at the top right, choose **Europe (Stockholm) eu-north-1**. It is the only European region this account's Free plan offers; London was the first choice, but it was not available. Everything below happens in that region. Check the menu each time you open the console. AWS sometimes opens a different region, and the instance is not listed there.

The server must be in a country Bitunix serves. Bitunix does not serve the United States, Canada, Singapore, the UAE, Hong Kong and several others. Sweden was not on the lists of restricted countries found in November 2026, but those lists came from sites other than Bitunix's own. Before live trading, check Bitunix's own list of restricted regions to see whether it serves Sweden on that day.

## 2. Create the key pair

1. In the console, open **EC2** (type `EC2` in the search bar at the top). In the left menu choose **Network & Security → Key Pairs → Create key pair**.
2. **Name:** `kestrel`. **Key pair type:** ED25519. **Private key file format:** `.pem`. Click **Create key pair**.
3. The browser downloads `kestrel.pem`. This is the only copy: AWS cannot send it again. Whoever has it can log in to the server.
4. Move it into your `.ssh` folder and close it to other Windows users. In PowerShell:

   ```powershell
   New-Item -ItemType Directory -Force "$env:USERPROFILE\.ssh"
   Move-Item "$env:USERPROFILE\Downloads\kestrel.pem" "$env:USERPROFILE\.ssh\"
   icacls "$env:USERPROFILE\.ssh\kestrel.pem" /inheritance:r /grant:r "${env:USERNAME}:R"
   ```

   Windows' `ssh` refuses a key file that other users can read. The last line makes it readable by you only.

## 3. Launch the instance

**EC2 → Instances → Launch instances.** Set these, and leave everything else as it is:

1. **Name:** `kestrel`.
2. **Application and OS Images:** **Ubuntu**, then **Ubuntu Server 26.04 LTS**. Under it, set **Architecture** to **64-bit (Arm)**. The t4g instance runs on Arm chips. The libraries Kestrel uses all exist for Arm. 24.04 LTS works too, if the console offers it. 26.04 brings Python 3.14, and all the tests pass on it.
3. **Instance type:** **t4g.micro**. It is the smallest type the Free plan allows, together with t3.micro. If the console does not offer t4g.micro, set the architecture back to **64-bit (x86)** and choose **t3.micro** instead. It costs about $1.70 a month more.
4. **Key pair (login):** `kestrel`.
5. **Network settings.** Keep the default network and **Auto-assign public IP: Enable**. Under **Firewall (security groups)**:
   - choose **Create security group**
   - tick **Allow SSH traffic from**, and set it to **Anywhere** (`0.0.0.0/0`)
   - leave **Allow HTTPS traffic from the internet** and **Allow HTTP traffic from the internet** unticked

   This opens port 22 (SSH) and nothing else. "Anywhere" is chosen because your home internet address changes often: with "My IP", SSH would stop working after every change. It is safe enough because the server accepts only your key, never a password. Without `kestrel.pem` nobody gets in, so keep that file safe. The bot itself needs no open ports, because it only connects out, to Telegram and Bitunix. Outgoing connections are allowed by default; leave that as it is.
6. **Configure storage:** keep **1 × 8 GiB gp3**. After `setup.sh`, 2.4 GB of it is in use, Ubuntu included.
7. **Advanced details** (click to open):
   - **Termination protection:** **Enable**. A slip of the mouse then cannot delete the server.
   - **Credit specification:** **Standard**, not Unlimited (see the warning above).
8. **Number of instances:** 1. Click **Launch instance**.

Open **View all instances**. After a minute or two the instance shows **Running** and **2/2 checks passed**. Select it and copy its **Public IPv4 address**.

The Ubuntu image accepts keys only, never passwords.

## 4. Connect to the server

Give the laptop a short name for the server. Open (or create) `C:\Users\<you>\.ssh\config` in Notepad and add, with your IP:

```
Host kestrel
    HostName 203.0.113.10
    User ubuntu
    IdentityFile ~/.ssh/kestrel.pem
```

Save it with no `.txt` ending. Then:

```powershell
ssh kestrel
```

The first time, it asks whether to trust the server's fingerprint: type `yes`. The prompt changes to `ubuntu@ip-...:~$`. You are now typing on the server. `exit` goes back to the laptop.

## 5. Get the code onto the server

The repository is private, so the server needs a key of its own. A **deploy key** can read this one repository and nothing else.

On the server:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/github_kestrel -N "" -C "kestrel server"
printf 'Host github.com\n    IdentityFile ~/.ssh/github_kestrel\n    IdentitiesOnly yes\n' >> ~/.ssh/config
cat ~/.ssh/github_kestrel.pub
```

Copy the line it prints. On GitHub, open the Kestrel repository → **Settings → Deploy keys → Add deploy key**. Title it `kestrel server`, paste the line, leave **Allow write access** off, and click **Add key**.

Back on the server:

```bash
git clone git@github.com:Zerubbabel02/Kestrel.git ~/Kestrel
```

If it asks whether to trust `github.com`, the fingerprint must be `SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU` (GitHub publishes it). Then type `yes`.

## 6. Set the server up

```bash
cd ~/Kestrel
bash deploy/setup.sh
```

This installs Python, makes the virtual environment, installs the libraries and installs the service. It does **not** start the bot. It takes a few minutes. You can run it again at any time.

To run the tests on Linux too (optional, a few seconds):

```bash
.venv/bin/python -m pytest -q
```

## 7. Move the bot over

Only one copy of the bot may run at a time. Two copies would share one Telegram login, and Telegram may cancel a login that is used from two places at once. The control bot would also fight itself for messages.

1. **Stop the bot on the laptop.** In its VS Code terminal press Ctrl+C and wait for `Kestrel stopped.`
2. **Make a clean copy of the database** on the laptop, in PowerShell in the project folder:

   ```powershell
   .venv\Scripts\python -m kestrel backup backups\move.db
   ```

3. **Copy the three files over** (still on the laptop):

   ```powershell
   scp .env kestrel_listener.session kestrel:Kestrel/
   scp backups\move.db kestrel:Kestrel/kestrel.db
   ```

   These are the bot's secrets and its trading record. They go straight to the server over SSH and never through GitHub.
4. **On the server**, close them to other users and check the setup:

   ```bash
   cd ~/Kestrel
   chmod 600 .env kestrel_listener.session kestrel.db
   .venv/bin/python -m kestrel check
   ```

   Look for `Listener: logged in, channel ... (joined)`, `Bitunix: reachable`, and the same number of signals as on the laptop.
5. **Start it:**

   ```bash
   sudo systemctl start kestrel
   systemctl status kestrel
   ```

   `active (running)` is what you want. In Telegram the bot says hello, then `👂 Watching`. Posts from the minutes it was down come in as `LATE` cards. Send `/status` to see that all is well.

From now on, **do not run `kestrel run` on the laptop.** The laptop's `kestrel.db` stops being updated. The real one is on the server.

## Everyday use

| What | Command (on the server) |
|---|---|
| Is it running? | `systemctl status kestrel` |
| Watch what it prints | `journalctl -u kestrel -f` (Ctrl+C stops the watching, not the bot) |
| Its last hour | `journalctl -u kestrel --since "1 hour ago"` |
| The bot's own log file | `tail -n 50 ~/Kestrel/logs/kestrel.log` |
| Restart it | `sudo systemctl restart kestrel` |
| Stop it | `sudo systemctl stop kestrel` |
| Start it | `sudo systemctl start kestrel` |
| Check the Bitunix key (reads only, safe while the bot runs) | `cd ~/Kestrel && .venv/bin/python -m kestrel bitunix` |

Most of the time `/status` in Telegram is enough. The server's clock is in UTC, so times in the logs are one hour behind Lagos. The bot itself works in `TIMEZONE`, so the night window and the cards are unaffected.

The bot restarts by itself 10 seconds after a crash or a lost connection, and after the server reboots. Ubuntu installs its own security updates by itself.

**The server's address changes** when the instance is stopped and started again in the console (a reboot keeps it). Copy the new **Public IPv4 address** into `HostName` in `.ssh\config`. A Bitunix key locked to the old address stops working at the same moment: see "Live trading on the server" below.

## Updating to a new milestone

Once the new code is committed and pushed to GitHub:

```bash
cd ~/Kestrel
bash deploy/update.sh
```

It backs up the database into `backups/`, pulls the new code, installs any new libraries, restarts the bot and shows its status.

A restart always brings the bot back in **paper mode**, also after an update. If you were trading live, send `/live confirm` again. Live trades that are open stay on Bitunix with their TP and SL, and the bot checks them against Bitunix as soon as it is back.

## Live trading on the server

The Bitunix API key lives in the server's `.env` only, never on the laptop. README.md, "Live trading", explains how to make the key (Trade permission only, no withdrawals, locked to the server's IP address).

1. Put the two keys in, and keep live trading switched off for now:

   ```bash
   cd ~/Kestrel && nano .env
   ```

   ```
   BITUNIX_API_KEY=...
   BITUNIX_SECRET_KEY=...
   LIVE_ENABLED=false
   ```

   Save with Ctrl+O and Enter, leave with Ctrl+X. Paste the keys straight from the Bitunix page into nano: never into a chat or an e-mail.

2. Check the key from the server. This only reads (balance, position mode, open positions), places nothing, and does not touch Telegram, so it is safe while the bot runs:

   ```bash
   .venv/bin/python -m kestrel bitunix
   ```

   `Signed request: the key works from here` means Bitunix accepts this server, its Swedish IP address and the key. Anything else is explained on the next line: `code 10004` means the IP address on the key is not this server's; `code 10007` means a key was copied wrong.

3. When you are ready for real orders, set `LIVE_ENABLED=true` in `.env`, restart the bot (`sudo systemctl restart kestrel`) and send `/live confirm` in Telegram.

**If the server's address changes** (after a stop and start in the console), the key stops working: Bitunix answers `code 10004`, and the bot cannot place, watch or close live trades until it is fixed. Open trades keep their TP and SL on Bitunix. Put the new address on the key (Bitunix, **API Management**, edit the key), or attach an **Elastic IP** to the instance in the EC2 console so the address never changes. While the server runs, an Elastic IP costs the same $0.005 an hour as the address it has now. It costs that much while the server is stopped too, and you must release it if you ever delete the server.

## Backups

On the server, at any time, also while the bot runs:

```bash
cd ~/Kestrel && .venv/bin/python -m kestrel backup
```

To keep a copy on the laptop too (in PowerShell, in the project folder):

```powershell
scp "kestrel:Kestrel/backups/*.db" backups\
```

Copy one to the laptop every week or two. If the account ever closed by surprise, that copy is what is left.

## Before the Free plan ends

The plan ends on **15 May 2027**, or earlier if the credit runs out. Do this by **1 May 2027**, or as soon as the credit falls below about $15, whichever comes first:

1. **Send `/export` to the bot** and keep the two CSV files. They are a readable record of every signal and trade, which opens in any spreadsheet.
2. **Stop the bot**, so that nothing changes after the copy:

   ```bash
   sudo systemctl stop kestrel
   sudo systemctl disable kestrel
   ```

3. **Copy everything that exists only on the server to the laptop.** The database matters most: it holds all the paper trading, the baseline book and your settings. The code is on GitHub already. On the server:

   ```bash
   cd ~/Kestrel && .venv/bin/python -m kestrel backup backups/final.db
   ```

   On the laptop, in PowerShell in the project folder, first move the laptop's old database out of the way:

   ```powershell
   Rename-Item kestrel.db kestrel.laptop-old.db
   Remove-Item kestrel.db-wal, kestrel.db-shm -ErrorAction SilentlyContinue
   scp kestrel:Kestrel/backups/final.db kestrel.db
   scp kestrel:Kestrel/kestrel_listener.session .
   scp kestrel:Kestrel/.env .env.server
   scp -r kestrel:Kestrel/logs logs-server
   scp -r kestrel:Kestrel/backups backups-server
   ```

   The two `Remove-Item` files belong to the old database: left next to the new one, they would not fit it. `.env.server` is the server's `.env`. Compare it with the laptop's and keep the newer one, in case you changed a value on the server. `logs-server` and `backups-server` are optional history.
4. **Check the copy** on the laptop: `.venv\Scripts\python -m kestrel check` shows the same number of signals as the server.
5. **Remove the deploy key** on GitHub (**Settings → Deploy keys**), since the server that held it is going away.
6. Then choose one:
   - **Keep the server:** upgrade to the Paid plan in the console (**Billing and Cost Management → Upgrade plan**) before 15 May. At the prices above it costs about $10.65 a month. AWS then needs a card, and any credit left is used up first. The server and the bot carry on as they are: start the bot again with `sudo systemctl enable --now kestrel`, and skip the rest of this list.
   - **Go back to the laptop:** `.venv\Scripts\python -m kestrel run`, as before the move.
   - **Another server:** follow this guide again from step 4, with the files from step 3.

## When something is wrong

- **`status` says `activating (auto-restart)`**: the bot keeps stopping. `journalctl -u kestrel -n 50` shows why.
- **`status` says `inactive (dead)` or `failed`, with `status=2`**: `.env` needs fixing (a wrong token, a missing value). The journal names it. Fix it with `nano ~/Kestrel/.env` (Ctrl+O saves, Ctrl+X leaves), then `sudo systemctl restart kestrel`. The service does not retry by itself after this, since retrying cannot help.
- **"Conflict: terminated by other getUpdates request"** in the journal: a second copy of the bot is running, usually the laptop's. Stop it.
- **"the saved login no longer works"**: Telegram ended the listener's login. Run `sudo systemctl stop kestrel`, then `.venv/bin/python -m kestrel login`, then `sudo systemctl start kestrel`.
- **Never run `check` or `login` while the service runs.** They use the same Telegram login as the running bot. Stop the service first.
- **`ssh kestrel` hangs**: check that the console is set to **Europe (Stockholm)** and the instance is **Running**. Check that its public IPv4 address is still the one in `.ssh\config`. Check that the security group's SSH rule still says **Anywhere**: **EC2 → Security Groups**, the group whose name starts with `launch-wizard`, **Inbound rules**.
- **"UNPROTECTED PRIVATE KEY FILE"** or **"Permission denied (publickey)"**: run the `icacls` line of step 2 again, and check that `IdentityFile` in `.ssh\config` names `kestrel.pem`.

## Moving back to the laptop

Do steps 2 to 4 of "Before the Free plan ends": stop and disable the bot on the server, copy its files to the laptop, and check them. Then `.venv\Scripts\python -m kestrel run` on the laptop as before.

## Other places to run it

- **The laptop**, as before. It stops when the laptop sleeps or the VS Code terminal closes. To keep it awake while plugged in: **Settings → System → Power → Screen, sleep and hibernate timeouts → When plugged in, put my device to sleep after: Never**.
- **Another Ubuntu server** (any provider, in a country Bitunix serves) works the same way from step 4 on. The user name may not be `ubuntu`: `setup.sh` uses whichever user runs it.
- **An Android phone with Termux**: not tested. Termux has no systemd, so the bot runs in a Termux session (`termux-wake-lock` keeps it awake), and Android's battery saver must be turned off for Termux. One of aiogram's libraries (`pydantic-core`) may have to be compiled on the phone, which needs `pkg install rust` and a long wait.

## The files

| File | Job |
|---|---|
| [deploy/kestrel.service](deploy/kestrel.service) | The systemd service: how the bot is started, restarted and fenced in. |
| [deploy/setup.sh](deploy/setup.sh) | Sets the server up once. Installs the service, does not start it. |
| [deploy/update.sh](deploy/update.sh) | Backup, new code, new libraries, restart. |

What the service file does:

- runs the bot as your user, never as root
- restarts it 10 seconds after it stops, without limit, except when it ends with exit code 2 (`.env` must be fixed)
- stops it with SIGTERM, which closes it in good order
- lets it write only in its own folder, and makes its new files readable by your user only
