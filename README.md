# CardWatch

Checks marketplaces for new Yu-Gi-Oh! listings that match your rules and sends
each one to your phone with the photo, price (with a £ conversion) and a
tap-to-open link. It runs on GitHub's servers, so nothing needs to be switched
on at home, and it costs nothing.

Everything you will ever want to change is in one file: **`config.yaml`**.

## What is watched

| Source | Status | How |
|---|---|---|
| eBay UK (UK-located listings) | **On** | eBay's official API (free keys) |
| Mercari Japan | **On** | The search call Mercari's own website makes. Unofficial, so it can change or be blocked without notice; you get a message if it stops working |
| JDirect Fleamarket (via Buyee) | Off, your call | Page reader. See "Japanese sites" below |
| JDirect / Yahoo! Auctions (via Buyee) | Off, your call | Page reader |
| Rakuma | Off, your call | Page reader |
| eBay, Asia-located sellers | Off, one word to switch on | Official API. Recommended for Asian-English cards |
| Vinted UK, Carousell Singapore | Off | Page reader in browser mode |
| Facebook groups | Not automated | See "Facebook groups" below |

The searches that ship in `config.yaml`:

1. Vintage Ultimate Rares, English print (SOD to EXVC set codes), on eBay UK and on the Japanese sites
2. Vintage Asian-English cards, with Ultimate Rares flagged as a separate high-priority alert
3. Sealed Asian-English product
4. Legend of Blue Eyes 1st Edition ultra rares
5. Japanese-print ultimates (レリーフ). **Switched off**, because I wasn't sure you collect them and it is a busy search

## Set up (about 20 minutes, all free)

### 1. Telegram, for the phone alerts

1. Install Telegram, open a chat with **@BotFather**, send `/newbot`, and follow the prompts. It gives you a **bot token**.
2. Open a chat with your new bot and send it any message.
3. In a browser, open `https://api.telegram.org/bot<YOUR TOKEN>/getUpdates` and find `"chat":{"id":123456789`. That number is your **chat id**.

Prefer something else? `config.yaml` section 4 also has ntfy (a free push app, no account), email, and Discord.

### 2. eBay keys

1. Register at developer.ebay.com (approval can take a day).
2. Under **Application Keys**, create a **Production** keyset.
3. eBay shows the keyset as disabled until you deal with "Marketplace Account Deletion". Choose the opt-out / exemption option: this tool stores no eBay user data.
4. Copy the **App ID (Client ID)** and **Cert ID (Client Secret)**.

Until the keys exist, eBay is simply skipped and the other sites still run.

### 3. GitHub, the free always-on computer

1. Create a GitHub account and a new **public** repository (see "Why public" below).
2. Upload everything in this folder, including the hidden `.github` folder (on a Mac press Cmd+Shift+. in Finder to see it).
3. In the repository: **Settings → Secrets and variables → Actions → New repository secret**. Add:
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET`
4. **Actions** tab → **CardWatch tools** → **Run workflow** → `test-notify`. Your phone should buzz.
5. Run it again with `check`. Open the run to see, per site and per query, how many listings were read and which would have alerted. This is the real test of each site, so do it before trusting the alerts.
6. That's it. **CardWatch** now runs by itself roughly every 5 minutes.

**Why public:** GitHub gives public repositories unlimited free run time. Private ones get 2,000 minutes a month, which a 5-minute schedule would exceed; if you want it private, change the `cron` line in `.github/workflows/watch.yml` to `*/30 * * * *`. In a public repository your keys stay hidden (they are secrets) and listing titles are kept out of the logs, but `config.yaml` is visible. To hide your searches too, paste the whole contents of `config.yaml` into a secret called `CARDWATCH_CONFIG` and edit it there from then on.

## Changing what it looks for

Open `config.yaml` on github.com (works from your phone), press the pencil, edit, **Commit changes**. The next check uses it.

- **Searches** (section 1): `queries` are what gets typed into each site; `title_must_contain` / `title_must_not_contain` / `price_gbp` are the stricter filter applied to what comes back. Copy a block to add a search; `enabled: false` pauses one.
- **Word lists** (section 2): set codes, junk words, the LOB ultra-rare list. You know these better than I do, so please check them.
- **Sites** (section 3): `enabled: true/false` per site. To add a site, copy a `type: page` block, run a search on that site in your own browser sorted by newest, and paste the address in as `search_url` with your keywords replaced by `{query}`.

After any edit, run **CardWatch tools → check** to see what the new rules would catch.

## How alerts behave

- The first time a query runs, everything already listed is remembered silently. You are only told about listings that appear afterwards.
- A listing is announced once, even if several searches match it (the alert names all of them).
- If a site fails 5 checks in a row you get one warning naming it, and one message when it recovers.
- If your phone can't be reached, the alert is kept and retried.

**Speed, honestly.** GitHub's schedule is "about every 5 minutes" and runs late at busy times, so expect alerts 5 to 15 minutes after listing. For a tighter loop, add a repository **variable** `CARDWATCH_PASSES` = `2` (two checks per run), or run it on any always-on machine instead (a Raspberry Pi, a free cloud VM):

```
pip install -r requirements.txt
cp .env.example .env      # fill in the same four values
python run.py run         # Mercari every 2 min, eBay every 5; re-reads config.yaml when you save it
```

## Japanese sites

Mercari is on by default. The other three are built but switched off, for two reasons you should know about:

- Rakuma's and Yahoo Japan's published robot rules ask automated tools not to read their search pages, and Buyee refused the automated test requests I made while building this.
- Because of that I could not confirm them working, and they may be blocked from GitHub's servers.

To try one, set `enabled: true` for it in `config.yaml` and run **check**. If it reports `refused`, change that site's `fetch: http` to `fetch: browser` (slower, but it loads the page the way a person's browser does). If it reads listings but they aren't the newest, open the same search on the site, sort by newest, and paste that address into `search_url`.

All Japanese alerts link to the Buyee purchase page where one exists.

## Facebook groups

Not automated, deliberately. Facebook offers no way for a group member to read posts by program, so the only route is a robot logged in as you, which breaks Facebook's terms and risks your account. What works instead, and is instant:

- In each buying/selling group, set the group's notifications to **All posts**, with push notifications on for the Facebook app. You get every new post with its photo the moment it goes up.
- Keyword alerts inside a group exist only for its admins. If you know the admins of the groups that matter, it is worth asking.

## Other places worth watching

- **eBay sellers in Singapore, Malaysia, Hong Kong, the Philippines, Taiwan and Thailand** for Asian-English cards: set `ebay_asia` to `enabled: true`.
- **Yahoo! Auctions Japan** (JDirect Auction): block included, off.
- **Carousell** (Singapore/Malaysia/Hong Kong), the home market for Asian-English: block included, off, and strict about robots.
- **Vinted UK**: block included, off.
- eBay's own saved searches with app notifications are a useful free backstop alongside this.

## Commands

| Command | What it does |
|---|---|
| `python run.py check [site ...]` | Dry run: what each site returns and what would alert. Sends nothing |
| `python run.py test-notify` | Sends one sample alert |
| `python run.py once` | One pass (what GitHub runs) |
| `python run.py run` | Run continuously |
| `python run.py status` | Recent alerts and site health |

## If something goes wrong

| You see | Meaning |
|---|---|
| A red ✗ on a run in the Actions tab | Open it; the last lines say what failed. "Config problem" means a typo in `config.yaml`, usually indentation |
| `eBay refused the API keys` | The keys aren't the Production ones, or the keyset is still disabled (step 2.3) |
| `Mercari search failed, HTTP 403` | Mercari is blocking GitHub's servers. Run CardWatch on a home machine or small VM instead |
| `0 listings found` on a page site | Blocked, or the page layout changed. Try `fetch: browser` |
| Too many alerts | Raise `price_gbp: {min: ...}` or add words to `title_must_not_contain` |
| No alerts for days | Run `check`; if it shows listings but "0 would alert", the filter is too strict |
