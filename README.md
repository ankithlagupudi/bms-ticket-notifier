# Track Movie Tickets

Watches BookMyShow and pushes an alert the moment booking opens for
your movie — a Telegram or ntfy push, not email.

## Why the old version missed alerts

The old `bms-ticket-notifier` ran on GitHub Actions and got
`HTTP 403` from BookMyShow on every date, then exited with success.
Runs stayed green, no alert was sent, and `state.json` in that repo
still holds stale November dates.

Root cause: BookMyShow sits behind Cloudflare bot protection and
blocks GitHub-hosted (datacenter) IPs. The same request from a home
connection returns `200`. Two fixes are built in here:

1. **Fail loudly.** A blocked fetch retries with backoff, exits
   non-zero (red run), preserves state, and pushes a "watcher
   failing" alert on the 1st and every 25th consecutive failure.
2. **Browser-style fetch.** When `curl_cffi` is installed, requests
   impersonate Chrome's TLS fingerprint and keep session cookies
   from a first page visit. A probe from a GitHub runner on
   2026-12-14 returned HTTP 200 for every fetch style, including
   plain requests, hours after plain requests got 403 that morning.
   So blocking is intermittent per runner IP: retries ride out bad
   windows, and loud failure covers long ones. Re-run the manual
   `probe` workflow any time to re-check.

## Running it always-on (works with your Mac off)

GitHub Actions every 5 minutes via `.github/workflows/check.yml`.

**Keep the repository public.** Actions minutes are free and
unlimited for public repositories. Private repositories burn the
monthly minute quota — that is the quota you ran out of.

State (`state.json`) is committed back by the workflow, so checks
remember previous dates and shows between runs.

### Setup

1. Push this folder to a new **public** GitHub repository.
2. Actions → `Probe BMS blocking (manual)` → Run workflow.
   - If line 3 or 4 shows `HTTP 200`, the scheduled checker will work.
   - If all lines show `403`, add a residential proxy secret
     `BMS_PROXY` (e.g. `http://user:pass@host:port` from a
     pay-as-you-go provider; this watcher uses only a few MB/month),
     or use the home-device option below.
3. Add secrets under Settings → Secrets and variables → Actions:

   | Secret | Needed for |
   |---|---|
   | `TELEGRAM_BOT_TOKEN` | Telegram pushes |
   | `TELEGRAM_CHAT_ID` | Telegram pushes |
   | `NTFY_TOPIC` | ntfy pushes (optional, no account) |
   | `BMS_PROXY` | Only if the probe shows 403 everywhere |

   Telegram: message `@BotFather` → `/newbot` → copy the token.
   Then message your new bot once, open
   `https://api.telegram.org/bot<TOKEN>/getUpdates`, and copy
   `chat.id` from the result.
   ntfy alternative: install the ntfy app, pick any private topic
   name, put it in `NTFY_TOPIC`, and subscribe to that topic.
4. Trigger `BMS Ticket Watcher` once manually (Run workflow) to
   seed the baseline. You get one "Watching …" push, then silence
   until booking opens.

### Reliable triggering (external pinger)

GitHub cron is best-effort. In this repo the old ten-minute schedule
actually ran every eight to sixteen hours, and the new five-minute
schedule produced no automatic run in its first hour. So an external
timer triggers the workflow instead, and the GitHub schedule stays
as a backup. Duplicate triggers are safe: the concurrency group
serialises runs, and state is committed between them.

1. Create a fine-grained GitHub token: Settings → Developer
   settings → Personal access tokens → Fine-grained tokens.
   Repository access: only `bms-ticket-notifier`.
   Permissions: Actions → Read and write. Expiry: one year.
2. Create a free cron-job.org account and a cronjob:
   - URL: `https://api.github.com/repos/YOUR-USERNAME/bms-ticket-notifier/actions/workflows/check.yml/dispatches`
     (replace YOUR-USERNAME with your GitHub username)
   - Method: POST
   - Headers: `Authorization: Bearer <TOKEN>`,
     `Accept: application/vnd.github+json`,
     `Content-Type: application/json`
   - Body: `{"ref":"main"}`
   - Schedule: every five minutes
3. Runs then appear in the Actions tab every five minutes as
   `workflow_dispatch` events started by the timer.

Never paste the token into chat or commit it. If it ever leaks,
revoke it in GitHub settings and issue a new one.

### Adding a movie

Edit `config.json`, one entry per watch:

```json
{"name": "Movie — City", "url": "https://in.bookmyshow.com/movies/<city>/<slug>/buytickets/ETxxxxxxxx",
 "theatres": ["PVR"], "languages": ["HINDI"], "times": ["evening", "night"], "dates": [],
 "formats": ["DOLBY"], "from_date": "20261221"}
```

`formats` matches substrings of the screen attribute (for example
`LASER 4K ATMOS` at ALLU Cinemas), and `from_date` (YYYYMMDD) ignores
every date before it. Both filters are optional.

Empty `dates` means auto-detect: the next ~7 days from BookMyShow,
alerting when a greyed-out date opens. Filters are optional;
empty means no filtering.

## Home-device option (no cloud IP problem at all)

Any always-on device on your home connection passes the bot wall
with plain stdlib Python — no proxy, no minutes:

- Spare Android phone: Termux → `pkg install python` →
  `crontab -e` → `*/5 * * * * cd ~/track && python3 main.py >> log.txt 2>&1`
- Raspberry Pi / old laptop: same crontab line, plus secrets in
  the environment or a local `.env` file read by your shell profile.

`BMS_STATE` / `BMS_CONFIG` env vars can point at other files.

## What alerts look like

- `DATE OPENED: 20261215 (BOOKABLE)` — the main signal.
- `NEW SHOW: <theatre> <time> …` and `BACK ON SALE:` for flips.
- One baseline push at first run. No email, no per-check spam.

## Local run and tests

```bash
python3 main.py                       # uses urllib; curl_cffi optional
pip install -r requirements.txt       # enables Chrome impersonation
python3 -m unittest discover -s tests
```

Exit codes: `0` ok · `2` config error · `3` every watch blocked ·
`4` change found but all notify channels failed.
