# pricewatch: eBay price monitor

Scans eBay on a schedule for items you pick. For each item it:

1. Tracks the market price over time: asking-price median, spread, daily trend, and a **likely-sold** price estimate.
2. Flags listings priced well below market and pushes an alert to your phone (ntfy) or Discord.

Uses the official eBay Browse API. No scraping. Runs on macOS, Windows and Linux with Python 3.9 or newer, or as a Docker container on a NAS.

## Get started

Pick your system. Each guide takes you from nothing to scheduled scans.

- [macOS](#macos)
- [Windows](#windows)
- [Linux](#linux)
- [ZimaOS NAS (or any Docker host)](#zimaos-nas-or-any-docker-host): runs around the clock with a web page for managing items, no computer left on

The computer guides share the same five steps:

1. Install Python
2. Download the code
3. Run the demo (no eBay account needed)
4. Connect to eBay and run your first real scan
5. Schedule automatic scans

---

## macOS

All commands go in **Terminal** (press Cmd+Space, type Terminal, press Enter).

### 1. Install Python

```bash
python3 --version
```

If it prints `Python 3.9` or higher, go to step 2. If macOS offers to install the **Command Line Tools**, click Install, wait for it to finish, then run the command again. This also installs `git`.

### 2. Download the code

```bash
mkdir -p ~/code && cd ~/code
git clone https://github.com/marshenmanhunter/marshenmanhunter.git
cd marshenmanhunter/ebay-price-monitor
```

Keep the project out of Desktop, Documents and Downloads. macOS blocks scheduled jobs from those folders.

### 3. Run the demo

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m pricewatch demo
```

You see 30 days of simulated scans, a price trend and alerts. See [what the demo shows](#what-the-demo-shows).

Each time you open a new Terminal window, get back in with:

```bash
cd ~/code/marshenmanhunter/ebay-price-monitor && source .venv/bin/activate
```

### 4. Connect to eBay

Get your keys first: [Get your eBay API keys](#get-your-ebay-api-keys). Then:

```bash
cp config.example.yaml config.yaml
nano config.yaml
```

Fill in your keys and items ([how to edit the config](#edit-your-config)). In nano, save with Ctrl+O then Enter, quit with Ctrl+X. Avoid TextEdit: it swaps in curly quotes, which break the file.

```bash
python -m pricewatch check
python -m pricewatch run --no-notify --show-excluded
```

`check` confirms your keys work. `run` does a real scan and lists every listing it threw out, so you can tune your filters.

### 5. Schedule automatic scans

```bash
./scheduling/install-mac.sh            # every 60 minutes
./scheduling/install-mac.sh 15         # or every 15 minutes (5, 10, 15, 20, 30, 60)
tail -f pricewatch.log                 # watch results, Ctrl+C to stop watching
```

To stop: `./scheduling/install-mac.sh --uninstall`

A sleeping Mac does not scan. It runs one catch-up scan when it wakes. For round-the-clock scans on a MacBook, keep it plugged in and turn on the option to prevent automatic sleep on power adapter in **System Settings > Battery > Options**.

### Common problems on macOS

| You see | Fix |
|---|---|
| `command not found: python` or `pip` | You are outside the virtualenv. Run `source .venv/bin/activate`. |
| `externally-managed-environment` | Same cause, same fix. |
| `Operation not permitted` in pricewatch.log | The project sits in Desktop, Documents or Downloads. Move it to `~/code` and rerun the install script. |
| `missing eBay credentials` in pricewatch.log | Scheduled jobs ignore `export` lines. Put your keys in config.yaml. |

---

## Windows

All commands go in **PowerShell** (press Start, type PowerShell, press Enter).

### 1. Install Python

Download Python from [python.org/downloads](https://www.python.org/downloads/) and run the installer. On the first screen, tick **Add python.exe to PATH**, then click Install Now.

Close and reopen PowerShell, then check:

```powershell
py --version
```

It should print `Python 3.9` or higher.

### 2. Download the code

**Option A, no git:** on the [GitHub page](https://github.com/marshenmanhunter/marshenmanhunter), click **Code > Download ZIP**. Right-click the ZIP, choose **Extract All**, and extract to `C:\Users\<you>\code`. Then:

```powershell
cd $HOME\code\marshenmanhunter-main\ebay-price-monitor
```

**Option B, with git** (install it with `winget install Git.Git`):

```powershell
mkdir $HOME\code -Force; cd $HOME\code
git clone https://github.com/marshenmanhunter/marshenmanhunter.git
cd marshenmanhunter\ebay-price-monitor
```

### 3. Run the demo

```powershell
py -m venv .venv
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m pricewatch demo
```

The `Set-ExecutionPolicy` line is a one-time setting so PowerShell runs the activation script. Answer `Y` if asked.

You see 30 days of simulated scans, a price trend and alerts. See [what the demo shows](#what-the-demo-shows).

Each time you open a new PowerShell window, get back in with (use your folder from step 2):

```powershell
cd $HOME\code\marshenmanhunter\ebay-price-monitor; .venv\Scripts\Activate.ps1
```

### 4. Connect to eBay

Get your keys first: [Get your eBay API keys](#get-your-ebay-api-keys). Then:

```powershell
copy config.example.yaml config.yaml
notepad config.yaml
```

Fill in your keys and items ([how to edit the config](#edit-your-config)), save, close Notepad.

```powershell
python -m pricewatch check
python -m pricewatch run --no-notify --show-excluded
```

`check` confirms your keys work. `run` does a real scan and lists every listing it threw out, so you can tune your filters.

### 5. Schedule automatic scans

```powershell
powershell -ExecutionPolicy Bypass -File scheduling\install-windows.ps1              # every 60 minutes
powershell -ExecutionPolicy Bypass -File scheduling\install-windows.ps1 -Every 15    # or every 15 minutes
Get-Content pricewatch.log -Wait -Tail 30                                            # watch results
```

To stop: `powershell -ExecutionPolicy Bypass -File scheduling\install-windows.ps1 -Uninstall`

Scans run in the background while you are signed in, with no window popping up. A scan missed during sleep or shutdown runs once at the next chance. To keep a laptop scanning, set **Settings > System > Power > Sleep** to Never when plugged in.

### Common problems on Windows

| You see | Fix |
|---|---|
| `running scripts is disabled on this system` | Run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` and answer Y. |
| `py` is not recognized | Reinstall from python.org. The `py` launcher comes with it. |
| `python` opens the Microsoft Store | You are outside the virtualenv. Run `.venv\Scripts\Activate.ps1`. |
| `missing eBay credentials` in pricewatch.log | Scheduled tasks ignore `$env:` variables. Put your keys in config.yaml. |

---

## Linux

All commands go in a terminal.

### 1. Install Python

Most distributions ship Python 3.9 or newer. Install the virtualenv module and git:

```bash
sudo apt install python3 python3-venv git      # Debian, Ubuntu, Raspberry Pi OS
sudo dnf install python3 git                   # Fedora
sudo pacman -S python git                      # Arch
```

### 2. Download the code

```bash
mkdir -p ~/code && cd ~/code
git clone https://github.com/marshenmanhunter/marshenmanhunter.git
cd marshenmanhunter/ebay-price-monitor
```

### 3. Run the demo

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m pricewatch demo
```

You see 30 days of simulated scans, a price trend and alerts. See [what the demo shows](#what-the-demo-shows).

Each time you open a new terminal, get back in with:

```bash
cd ~/code/marshenmanhunter/ebay-price-monitor && source .venv/bin/activate
```

### 4. Connect to eBay

Get your keys first: [Get your eBay API keys](#get-your-ebay-api-keys). Then:

```bash
cp config.example.yaml config.yaml
nano config.yaml
```

Fill in your keys and items ([how to edit the config](#edit-your-config)). Save with Ctrl+O then Enter, quit with Ctrl+X.

```bash
python -m pricewatch check
python -m pricewatch run --no-notify --show-excluded
```

`check` confirms your keys work. `run` does a real scan and lists every listing it threw out, so you can tune your filters.

### 5. Schedule automatic scans

Open your crontab:

```bash
crontab -e
```

Add this line (every hour, on the hour). Replace `you` with your username, or run `pwd` in the project folder to get the full path:

```cron
0 * * * * cd /home/you/code/marshenmanhunter/ebay-price-monitor && .venv/bin/python -m pricewatch run --log pricewatch.log
```

For every 15 minutes, start the line with `*/15 * * * *` instead. Watch results with `tail -f pricewatch.log`.

cron skips runs while the machine sleeps. A Raspberry Pi or an always-on server avoids this.

### Common problems on Linux

| You see | Fix |
|---|---|
| `ensurepip is not available` | `sudo apt install python3-venv`, delete the `.venv` folder, redo step 3. |
| `externally-managed-environment` | You are outside the virtualenv. Run `source .venv/bin/activate`. |
| `missing eBay credentials` in pricewatch.log | cron ignores `export` lines. Put your keys in config.yaml. |

## ZimaOS NAS (or any Docker host)

A NAS stays on all day, so it scans around the clock without your computer. pricewatch runs as a Docker container with its own web page, where you add, edit and pause items. The image is built for Intel/AMD (ZimaBoard, ZimaCube) and ARM machines.

### 1. Install the app

In the ZimaOS dashboard, click **+**, choose **Install a customized app**, then **Import**. Paste this into the Docker Compose box and install. (Button names come from ZimaOS 1.x and differ a little between versions.)

```yaml
name: pricewatch
services:
  pricewatch:
    image: ghcr.io/marshenmanhunter/pricewatch:latest
    container_name: pricewatch
    restart: unless-stopped
    environment:
      PRICEWATCH_EVERY: "60"   # default minutes between scans. The web page's Settings can override it.
      TZ: UTC
    ports:
      - target: 8399
        published: "8399"
        protocol: tcp
    volumes:
      - type: bind
        source: /DATA/AppData/pricewatch
        target: /data
        bind:
          create_host_path: true
      - type: bind
        source: /var/run/docker.sock
        target: /var/run/docker.sock
x-casaos:
  id: io.github.marshenmanhunter.pricewatch
  main: pricewatch
  index: /
  port_map: "8399"
  scheme: http
  icon: https://raw.githubusercontent.com/marshenmanhunter/marshenmanhunter/claude/ebay-price-monitor-yik77k/ebay-price-monitor/pricewatch/web/icon.svg
  title:
    en_US: pricewatch
  tagline:
    en_US: eBay price tracker and deal alerts
  category: Finance
  version: "0.3.0"
  architectures:
    - amd64
    - arm64
```

The same file sits in this repo at `zimaos/docker-compose.yml`.

**Port 8399 taken?** Another app on the NAS may use it. Change only the `published: "8399"` line (and `port_map`) to a free number such as 8400. The app inside keeps 8399.

### 2. Open the web page

Click the app's tile, or open `http://<your NAS address>:8399` on any computer or phone at home. The NAS address is the one you use for the ZimaOS dashboard.

### 3. Add your eBay keys

Open **Settings** on the page, paste your App ID and Cert ID ([how to get them](#get-your-ebay-api-keys)), and click **Save and test keys**. The page says right away whether eBay accepts them. Scanning starts on its own.

### 4. Add the items you want to watch

Click **+ Add item**. Type a name and the search words, tick the conditions, and set a price range. Click **Test search** before you save: it shows how many listings match, what your filters throw out, and the cheapest real matches, without saving anything. Save, and the first scan of that item runs at once.

### Updating from an older version

Your price history and keys carry over. On the first start, the app moves the items list out of config.yaml and into the web page, and keeps the old file as `config.yaml.bak`.

Remove the app in the ZimaOS dashboard (leave its data), then import the compose file above. Your data in `AppData/pricewatch` stays. You do this once: the new file adds the web page port and the Docker access the Update button needs.

### Update to a newer version

The page checks GitHub for a new version every 6 hours. When one is ready, a green banner says so. Click **Update now**. The app downloads the new version, restarts on it, and the page comes back by itself, usually within a minute. If the new version fails to start, the old one comes back on its own and the page tells you why.

Tick **Install new versions on their own** in Settings > Updates to skip the click. It installs between scans.

The button needs this line in the compose file, which the file above has:

```yaml
      - type: bind
        source: /var/run/docker.sock
        target: /var/run/docker.sock
```

It gives pricewatch control of Docker on the NAS. pricewatch uses it for one thing: replacing its own container with the new version. If you would rather not grant that, delete those three lines. Everything else works, and Settings > Updates shows a command to update by hand over SSH:

```bash
cd /var/lib/casaos/apps/pricewatch && sudo docker compose pull && sudo docker compose up -d
```

`pull` downloads the new image, and `up -d` swaps the container to it. A plain restart keeps the old image. If that folder does not exist on your ZimaOS version, run `ls /var/lib/casaos/apps` to find the app's folder.

### What the web page does

- **Items:** every watched item with its current price, a 30-day trend line, its alert status, and the cheapest listing. Paused items stay listed with their history.
- **Item page:** a price chart (asking median, the middle half of asking prices, and the likely-sold median), plus tabs for listings below market, the cheapest listings, price drops, likely sales, what your filters removed and why, every scan in a table, and a timeline of your edits and alerts. Each listing has a **price history** button. **Export CSV** downloads every scan.
- **Scan every:** each item can have its own schedule, like every 15 minutes for a hot item and hourly for the rest. Blank follows the app's schedule. Test search shows what the schedule costs per day.
- **Edit:** change anything about an item. Renaming keeps its history. Changing the search drops listings that stop matching without counting them as sales, so the likely-sold price stays honest.
- **Remove** moves an item to **Archived** with its history. Restore it later, merge its history into another item, or delete it for good.
- **Settings:** eBay keys, your zip code, a guided phone alert setup, Discord, minutes between scans, updates, and an optional page password.
- **Over https:** if you put the page behind a reverse proxy with https, set `PRICEWATCH_HTTPS: "1"` in the compose file. The login cookie then never travels over plain http, so the plain http address stops accepting logins.
- **Log:** the live scan output.
- **Scan now** at the top runs every item at once. Each item page has its own Scan now.

The page shows how many eBay API calls you used today and expect per day. eBay allows about 5,000.

Each item costs 1 call per 200 matching listings, every scan. At one scan an hour that is 24 calls a day for a small item (under 200 listings) and about 144 for one with 1,000 listings. Scanning every 15 minutes costs 4 times as much. Keep the expected number under about 4,000 to leave room for Test search and Scan now.

### Keeping data on the hard drives

The database stays small: a summary row per scan, plus a row per listing that only changes when the price does. A few items scanned hourly use a few tens of MB a year. To store it on the HDDs anyway, stop the app, copy `AppData/pricewatch` to the new place, and point the compose `source:` line there.

### Command line (optional, over SSH)

```bash
docker logs -f pricewatch                              # live output
docker exec pricewatch python -m pricewatch report     # price trends in text
docker exec pricewatch python -m pricewatch check      # test your keys
```

### Other Docker hosts (Unraid, Synology, TrueNAS, a Raspberry Pi)

Use the compose file above with `source` set to a folder on that machine (other hosts ignore the `x-casaos` block), or:

```bash
docker run -d --name pricewatch --restart unless-stopped \
  -p 8399:8399 \
  -v /path/to/pricewatch-data:/data \
  ghcr.io/marshenmanhunter/pricewatch:latest
```

### Common problems on a NAS

| You see | Fix |
|---|---|
| The page does not load | Check the app runs in the dashboard, and that you use the right port. The log says `web page could not start on port 8399` when another app holds it: change the published port. |
| Banner: `Add your eBay keys` | Settings > eBay keys. |
| Banner: `eBay rejected your keys` | The page saved them fine. See [Get your eBay API keys](#get-your-ebay-api-keys). The app retries every 5 minutes, and right away when you save new keys. |
| `config.yaml is not valid YAML at line N` | You edited the file by hand. Fix the indent on that line. Use spaces, not tabs. |
| Install fails with `denied` or `unauthorized` pulling the image | The image on GitHub is private. The repo owner sets it public once: GitHub profile > Packages > pricewatch > Package settings > Change visibility > Public. |
| Badge: `Sold tracking paused: search too big` | The scan fetched only part of the listings, because eBay stops at 10,000 or your watches together passed 5,000 calls a day. Edit the item and press Test search: it shows where the listings come from and what to filter out. |

---

## Get your eBay API keys

Same on every system. Free.

1. Sign up at [developer.ebay.com](https://developer.ebay.com) and sign in.
2. Open **Application Keys** and create a **Production** keyset (not Sandbox, which holds fake data).
3. eBay asks how your app handles **Marketplace Account Deletion** notifications. You either set up a notification endpoint or claim an exemption. This tool stores no buyer or seller personal data (only item ID, title, URL, condition and price), which fits the exemption. Read eBay's wording and decide for yourself.
4. Copy the **App ID** (this is your `client_id`) and **Cert ID** (your `client_secret`) into config.yaml. Skip the Dev ID. This tool does not use it.

In config.yaml the key lines start commented out. Delete the `# ` at the start (the hash **and** the space after it), then replace the example value. Keep the two-space indent under `ebay:`, and paste the bare key with no quotes:

```yaml
ebay:
  marketplace: EBAY_US
  client_id: Marshall-pricewat-PRD-1a2b3c4d5-6e7f8a9b
  client_secret: PRD-1a2b3c4d5e6f-7a8b-9c0d-1e2f-3a4b
```

Then run `python -m pricewatch check`. It shows which keys it read, where from, and flags common mistakes before calling eBay.

**If eBay says `invalid_client`:** the file is fine. eBay received your keys and rejected them. In order of likelihood:

1. **Production keyset still disabled.** eBay turns it on only after the Marketplace Account Deletion step (3 above). On the Application Keys page, look for a notice next to the Production keyset and complete it.
2. **Wrong value pasted.** App ID goes in `client_id`, Cert ID in `client_secret`.
3. **Sandbox keys.** Copy from the Production column.
4. **Old `export` lines.** Keys set with `export` (or `$env:` on Windows) override config.yaml. Open a new terminal window.

config.yaml is git-ignored, so your keys never get committed. For one-off runs you can instead set `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET` as environment variables. Scheduled scans only read config.yaml.

## Edit your config

Using the web page (`serve`, or the NAS app)? Skip this section. Settings and **+ Add item** do it for you, and items live in the database instead of this file.

config.yaml has four parts. The example file explains every setting in comments.

```yaml
ebay:
  marketplace: EBAY_US                     # EBAY_GB, EBAY_DE, EBAY_CA, EBAY_AU, ...
  client_id: YourApp-PRD-xxxxxxxx-xxxxxxxx
  client_secret: PRD-xxxxxxxxxxxx-xxxx-xxxx
  ship_to: {country: US, zip: "10001"}     # your location, for real shipping costs

notify:
  ntfy_topic: pricewatch-k3j9x2            # see Phone alerts below
  discord_webhook: ""

defaults:
  deal_pct: 0.20                           # alert at 20% below the likely-sold price

items:
  - name: Steam Deck OLED 512GB
    query: steam deck oled 512gb           # what you would type in eBay's search box
    require_words: [oled, 512]             # title must contain all of these
    exclude_words: [carrying case, skin, lcd]  # title must contain none of these
    condition_ids: [3000]                  # 3000 = used. Track new and used as separate items
    min_price: 150
    max_price: 900
```

Rules of thumb for items:

- Make the query specific. "steam deck oled 512gb" beats "steam deck".
- Put the model number in `require_words` and sibling models in `exclude_words`.
- Track new and used as two items. They are different markets.
- Set `min_price` above accessory prices and `max_price` above the new price.

## Phone alerts

Using the web page? Open **Settings > Phone alerts** and follow the four steps:

1. **Get the ntfy app.** Free, no account. Links for Android and iPhone are on the page.
2. **Create your private topic.** One click makes a random name. On Android, scan the QR code with your camera and the app subscribes. On iPhone, open ntfy, tap +, and type the name the page shows (Copy button included).
3. **Send a test alert.** The page lists fixes if nothing arrives.
4. **Choose what to send:** deals always, plus "check carefully" listings and problem alerts (eBay rejects your keys or scans keep failing, and again when it works) if you want them.

Anyone who knows the topic name can read the alerts, so keep the random one.

Without the web page, put the topic in `notify.ntfy_topic` in config.yaml, and subscribe to the same name in the app.

**Discord:** in your server, open **Server Settings > Integrations > Webhooks**, create a webhook, and paste its URL in Settings > Discord alerts (or `notify.discord_webhook`).

Alerts show price, discount, seller feedback and a link that opens the listing.

---

## What the demo shows

The demo simulates 30 days of scans on a fake market (listings arrive, sell and expire, plus planted junk, scams and real deals) and runs it through the real pipeline. Sample result:

```
asking   median $481.55  middle half $449.81 to $514.56  (n=224)
sold*    median $414.66  middle half $390.69 to $442.12  (n=195, last 14d)
gap      asking median is +16.1% vs likely-sold
(simulator's real median sale price, last 14d: $410.46)
```

The asking median is 17% above what items sell for. The likely-sold estimate lands within 1%. That gap is the reason this tool exists.

## Read this before trusting any number

**Asking price is not market price.** Overpriced listings sit unsold and pile up. Well-priced listings sell within hours and vanish. A snapshot of active listings skews high. Flag "20% below the asking median" and you get alerts for normal prices.

**eBay does not give you sold prices.** The old Finding API (`findCompletedItems`) shut down in February 2025. The Marketplace Insights API (sold history) is limited to developers eBay approves. The Browse API returns active listings only.

**How this tool estimates sold prices:** it remembers every listing it sees. When a fixed-price listing disappears between two complete scans, it most likely sold. Its last price goes into the likely-sold pool. Some vanished listings were ended or relisted by the seller, so the estimate leans a little high. That errs toward fewer false alerts. It only works when a scan fetches every matching listing, so keep queries narrow.

**Default behavior:** alerts stay off until the likely-sold pool has 8 listings (`sold_min_sample`). In a busy market that takes hours to a day. For rare items where few listings vanish, set `baseline: asking` on that item and raise `deal_pct`.

**Junk is the real enemy.** A $40 "Steam Deck" is a box, a case, or a broken unit. Filters remove:

- titles with phrases like `for parts`, `box only`, `broken`, `as is`, `untested`, `replacement` (full list in `pricewatch/config.py`)
- your own `exclude_words` per item
- titles missing any of your `require_words`
- the "For parts" condition
- multi-variation listings (eBay shows the cheapest variant's price, so a $99 case option makes a $500 console look cheap)

Run with `--show-excluded` to audit what got dropped and why.

## Commands

Same on every system, inside the activated virtualenv.

| Command | What it does |
|---|---|
| `python -m pricewatch run` | One scan of every item. Prints stats and outliers, sends alerts. |
| `python -m pricewatch run --item deck` | One item only (matches part of the name). |
| `python -m pricewatch run --log pricewatch.log` | Same, output appended to a file. |
| `python -m pricewatch loop --every 60` | Scan every 60 minutes until Ctrl+C. Simple alternative to step 5. It ignores each item's own schedule. Use `serve` for that. |
| `python -m pricewatch serve --data DIR` | Run forever with the web page at http://localhost:8399 (`--port` to change it, `--no-web` to skip it). Waits for keys, survives errors, logs to DIR/pricewatch.log. The Docker image runs this. On a computer it works too: your items then live on the web page instead of config.yaml. |
| `python -m pricewatch report` | Trend per item: daily median chart, 1d/7d/30d change, likely-sold median, cheapest listings. |
| `python -m pricewatch report --csv prices.csv` | Export every scan for a spreadsheet. |
| `python -m pricewatch check` | Test your keys. |
| `python -m pricewatch demo` | Fake-market simulation. |

## How often to scan

Hourly suits most items. Faster scans catch deals sooner and sharpen the likely-sold estimate. Underpriced listings on popular items sell within minutes because resellers run alert tools too, so scan those every 5 to 15 minutes.

**API budget:** the Browse API allows 5,000 calls per day by default. Every scan fetches all the listings its search matches, at 1 call per 200 listings, plus the stock checks. A 1,200-listing search scanned hourly costs 6 x 24 = 144 search calls a day. When all your watches together would pass 5,000 calls a day, pricewatch gives the biggest searches fewer pages (plus 1 page of the cheapest listings), so small searches keep every page, and the dashboard says which ones. When today's real count gets close to 5,000, scans fetch only the calls left. Test search shows the daily cost before you save, warns when a search is big, and says where its listings come from (eBay's own counts by category and condition) so you know what to filter out.

## How a listing becomes an alert

A listing is a **deal** when all of these hold:

- price + shipping is at least `deal_pct` (20%) below the baseline median
- it sits at least `deal_min_z` (2.0) robust standard deviations below the median, so a wide-spread market does not fire on normal variation (spread = 1.4826 x median absolute deviation, floored at 2% of the median)
- the seller has at least `min_seller_score` feedback and `min_seller_pct` positive
- it sits less than `suspicious_pct` (55%) below the median

Anything failing the seller or "too cheap" rules becomes **check carefully**. It shows in the scan output and only gets pushed when `notify_suspicious: true`. Each listing alerts once, then again only if its price drops another 3%.


**The cheap end gets checked with eBay.** Search results are summaries. They show sold-out listings, ended listings, and single options of multi-option listings (usually the cheapest option) without saying so. All of these land at the cheap end, right where deals and the price stats look. So before any stats, pricewatch looks up the 20 cheapest clean listings and everything 10% or more below the median (up to 80 per scan, 20 per API call, each result reused for 2 hours). The 20-per-call lookup needs an eBay permission (buy.item.bulk) that new keys do not have. When eBay refuses it, pricewatch switches by itself to the lookup every key has: 1 listing per call, up to 25 per scan, each result reused for 6 hours. Sold-out and ended listings go to Filtered out with "out of stock" or "listing ended". They never count toward the stats, never alert, and never count as sales.

**Listings with options.** A listing that sells several options (64GB, 512GB, 1TB, or colors) shows its cheapest option's price in search. pricewatch looks up the options (1 API call per listing, reused for 6 hours or until its price changes) and prices the listing at the cheapest in-stock option that passes your required and excluded words. This covers listings eBay marks as multi-option and listings the check above finds to be one option of a group. Its title gets the option in brackets, like `[Storage: 512GB]`. Words that pick an option (sizes, numbers, colors) must match what sets that option apart, because titles and the details every option shares often list every size. "32gb" matches "32 GB" and "32GB (2 x 16GB)", not "8GB" or "132GB". When search returns the same option twice, it counts once. If no option fits, or eBay gives no way to tell the options apart, the listing goes to Filtered out with the reason. Turn either check off per item under Edit: "Skip sold-out listings" and "Price multi-option listings by the option you want".
## Track models

One watch can follow several models at once. Example: one "GPUs" watch with a $1,200 cap tracks the RTX 4080 Super, RTX 4070 and RX 7900 XTX, each on its own.

1. In Add an item (or Edit), tick **Track models**. It is off by default.
2. Press **Find models on eBay**. eBay breaks your search down by an item detail sellers fill in, like "Chipset/GPU Model" or "Model", with a listing count per value. pricewatch picks the detail that covers the most listings. Switch to another one in the "Split by" list.
3. Tick the values you want. Values with the same model name merge into one model ("P1S" and "Bambu Lab P1S" become "P1S"). Type to rename. The panel shows the daily API cost as you tick and warns when all your watches together would pass 4,000 calls a day.

How it works:

- Each scan runs one search per ticked model, narrowed by eBay's `aspect_filter`, with the watch's price cap, condition and exclude words. Merged values go into one search.
- Each model is judged only against its own listings: own median, own deals, own learning period, own sold tracking. Stock checks, multi-option pricing and filters all run per model.
- Alerts name the model: `DEAL: GPUs / RTX 4080 Super at $899.00`.
- The watch page shows one chart with a line per model (daily median) and a table with each model's median, lowest price, listings and deals now.
- Listings with no value for the detail (or "Does not apply") are not tracked. The page says how many.
- A listing that comes back under two models is filtered out with "matches more than one model".
- pricewatch asks eBay for the breakdown again once a day. A new value with 5 or more listings shows as "New model found" on the watch page. It is never added until you tick it. If that daily check fails, scans keep using your ticked models.
- Cost: about 1 search per model per scan, plus the cheap-end checks, plus 1 call a day for the breakdown. 5 models every 30 minutes cost about 600 to 1,400 calls a day, depending on how many listings each model has and whether your key can check stock in batches.
- Works in any category, since nothing in it knows about GPUs. A watch with Track models off scans exactly as before.

### Models by title words

eBay's item details depend on sellers filling them in, and for newer products most don't. On ebay.com in January 2027, a "gaming gpu" search had 1,652 of about 2,800 listings with no "Chipset/GPU Model", and no RTX 40 or 50 series value existed at all. The panel warns when more than half the listings have no value for the picked detail.

For those, set **Models by** to **Words in the title**:

1. Add a row per model: a name, and the words its title must have, comma separated (`4080, super`). Leave the words blank to use the name's words.
2. Press **Count listings** (1 API call per model) to see each model's listings and the daily cost.
3. Set the category ID under Advanced (27386 for graphics cards on ebay.com). Each model searches only its own words, so without a category "4080" also finds laptops and water blocks.

How it differs from item details:

- Each model runs its own search for its words, with the watch's prices, conditions, category and exclude words. The watch's own search words are not used.
- A listing found by two models goes to the one whose words include the other's: "4080, super" keeps a 4080 Super listing, and "4080" drops it with "belongs to model 'RTX 4080 Super'". Two unrelated models ("4080" and "5080" on a water block that fits both) both filter it out.
- No daily breakdown call and no "New model found" notices. Add new models yourself.
- Titles are less exact than item details. Add words to the watch's exclude list for listings you don't want, like "laptop".

## Views

A view regroups a watch's saved listings by title words, so you switch between groupings on the watch page without a new scan. Example: a 32GB DDR5 watch tracks SODIMM and DIMM as models, and a "Speed" view regroups the same listings into 4800, 5600 and 6000.

1. In Edit, open **Views** and press **Add view**. Give it a name, then one group per line: a name, a colon, then title words. Any of the words puts a listing in the group.
   ```
   4800: 4800, 38400
   5600: 5600, 44800
   6000: 6000, 48000
   ```
   A line with no colon uses its name as the word (`Crucial`). The first matching line wins, so put `SODIMM` above `DIMM`.
2. On the watch page, pick the view under **View by**. The chart and table switch to its groups: median, lowest price and listings now, plus a daily median line per group.
3. In the **Cheapest now** tab, **Show the 25 cheapest** filters by model or by any view group, including Other.

How it works:

- No API calls. Views read the listings pricewatch already saved, and past days fill in right away from saved price changes.
- Numbers match whole: `5600` matches "DDR5-5600" and "PC5-5600", not "56000". Add the PC5 number (44800) for sellers who write that instead.
- Listings that match no group count as Other. The page shows how many. A big Other count means sellers write it differently: add their words.
- A view sees only what the watch fetched. On a watch with tracked models, that means only listings its models found.
- Views don't alert. Deal alerts and sold tracking stay with the watch and its models.

## Tuning

- **No alerts ever:** check for "learning" or "only N were fetched" warnings in `run` output. Narrow the query, add `min_price`/`max_price`, or set a category ID. Test search says which.
- **Too many alerts:** raise `deal_pct` to 0.25 or 0.30, add exclude words, split new and used into separate items with `condition_ids`.
- **Mixed models in results:** add the model number to `require_words`, add sibling models (`xm4`, `lcd`) to `exclude_words`.
- **Bundles skew prices:** add `bundle`, `lot`, `with games` to `exclude_words`, or track bundles as their own item.

## Files

```
pricewatch/
  ebay.py      Browse API client (OAuth, paging, cheapest-first pass)
  listing.py   normalize API results, junk filters
  stats.py     medians, percentiles, robust z-score, trend helpers
  store.py     SQLite history (runs, listings, alerts)
  monitor.py   one scan: fetch, filter, measure, track sold, flag outliers
  notify.py    ntfy and Discord alerts
  report.py    terminal output, CSV export
  demo.py      fake market simulator
  cli.py       commands
  service.py   long-running NAS/server mode (serve)
  web.py       the web page's server and API
  updater.py   the Update button: checks GitHub for new versions and swaps the container
  variations.py  prices multi-option listings by the option you watch
  verify.py    checks the cheap end with eBay: stock, ended listings, hidden options
  configedit.py  saves changes from the web page
  web/         the web page itself (HTML, CSS, JavaScript, no outside libraries)
scheduling/
  install-mac.sh        launchd job for macOS
  install-windows.ps1   Task Scheduler job for Windows
zimaos/
  docker-compose.yml    ZimaOS custom app install
Dockerfile              container image (built by .github/workflows/pricewatch-image.yml)
tests/                  python -m unittest discover -s tests
```
