# Handoff: deploy Market Desk to GitHub (for Claude Code)

## Goal

Put this project live on GitHub so that:

- a scheduled GitHub Actions workflow fetches Indian market data, scores news with Claude, and sends Telegram alerts
- a GitHub Pages site at **https://manangrghealth.github.io/market-desk/** shows the dashboard

The code is finished and tested offline (with simulated data). Your job is deployment and verification, not rewriting it.

- **GitHub user:** `MananGRGHealth`
- **Repo (already exists, public, currently only a starter README):** `MananGRGHealth/market-desk`
- **Source:** the folder this file sits in (unzipped from `market-desk.zip`)

## What's in this folder

```
.github/workflows/update.yml   scheduler: runs scripts/update.py, commits docs/data.json + state.json
scripts/update.py              main job: news, Claude ratings, candles, intraday read, FII/DII, alerts, writes docs/data.json
scripts/fno.py                 option chain (OI walls, PCR, max pain, straddle), futures OI buildup, lot sizes, GIFT Nifty, events
scripts/track.py               track record: 1-year backtest of the daily call + live scoring of every call
docs/index.html                the dashboard (single static page; reads docs/data.json; journal stored in browser localStorage)
events.json                    hand-maintained event calendar (RBI 4 Dec 2026, Fed 10 Dec 2026 IST)
requirements.txt               feedparser, pandas, requests, yfinance
README.md                      user-facing readme
HANDOFF.md                     this file
```

`docs/data.json` and `state.json` are created by the first workflow run. Don't commit test versions of them.

## Rules

- **Never handle secret values.** The user types them into `gh secret set` prompts themselves. Don't echo, log, or commit them.
- Don't change analysis logic, wording, or design unless the user asks. If something must change to make it run, keep the change minimal and tell the user what you changed.
- The repo is public. Nothing personal goes in it (the trade journal lives only in the user's browser).

## Steps

### 1. Prerequisites

```bash
git --version
gh --version
gh auth status
```

If `gh` isn't logged in as `MananGRGHealth`, have the user run `gh auth login`. Pushing a workflow file needs the `workflow` scope:

```bash
gh auth refresh -h github.com -s workflow
```

### 2. Clone and copy the files in

```bash
gh repo clone MananGRGHealth/market-desk ~/market-desk
rsync -av --exclude 'docs/data.json' --exclude 'state.json' --exclude '__pycache__' ./ ~/market-desk/
cd ~/market-desk
git status
```

Confirm `.github/workflows/update.yml` is present (hidden folders are easy to miss).

### 3. Optional local smoke test (no keys needed)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/update.py
python -c "import json;d=json.load(open('docs/data.json'));print(list(d['indices']), len(d['news']), d['errors'])"
rm -f docs/data.json state.json && deactivate && rm -rf .venv scripts/__pycache__
```

Without keys it still works: news is rated by keywords and Telegram is skipped. Errors mentioning NSE are expected from some networks (see Troubleshooting). Delete the generated files before committing, as shown.

### 4. Commit and push

```bash
git add -A
git commit -m "Add Market Desk dashboard"
git push origin main
```

### 5. Let the workflow write back to the repo

```bash
gh api -X PUT repos/MananGRGHealth/market-desk/actions/permissions/workflow -f default_workflow_permissions=write
```

### 6. Turn on GitHub Pages (main branch, /docs folder)

```bash
gh api -X POST repos/MananGRGHealth/market-desk/pages -f "source[branch]=main" -f "source[path]=/docs" \
  || gh api -X PUT repos/MananGRGHealth/market-desk/pages -f "source[branch]=main" -f "source[path]=/docs"
```

### 7. Secrets (the user types the values)

Ask the user to run these and paste each value when prompted:

```bash
gh secret set ANTHROPIC_API_KEY  -R MananGRGHealth/market-desk
gh secret set TELEGRAM_BOT_TOKEN -R MananGRGHealth/market-desk
gh secret set TELEGRAM_CHAT_ID   -R MananGRGHealth/market-desk
gh secret set MY_STRIKES         -R MananGRGHealth/market-desk   # optional, e.g. NIFTY 24500 CE, NIFTY 23800 PE
```

How the user gets them:

- **Anthropic key:** console.anthropic.com → API Keys. Separate from a Claude subscription; needs credit.
- **Telegram token:** message @BotFather in Telegram, send `/newbot`.
- **Telegram chat ID:** send any message to the new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the number after `"chat":{"id":`.

Optional: if the Anthropic API rejects the default model name (`claude-haiku-5-5`), set a repo **variable** (not a secret):

```bash
gh variable set CLAUDE_MODEL -R MananGRGHealth/market-desk --body "<model id>"
```

### 8. First run

```bash
gh workflow run update.yml -R MananGRGHealth/market-desk
sleep 10
gh run watch -R MananGRGHealth/market-desk
```

If it fails: `gh run view --log-failed -R MananGRGHealth/market-desk`

### 9. Verify

```bash
git pull
python3 -c "
import json; d=json.load(open('docs/data.json'))
print('updated:', d['updated_at'], d['market_status_label'])
print('indices:', {k:(v.get('price'), v['next']['bias']) for k,v in d['indices'].items()})
print('options:', list((d.get('options') or {}).keys()), '| buildup rows:', len(d.get('buildup') or []))
print('news:', len(d['news']), '| high impact:', sum(n['impact']=='high' for n in d['news']))
print('FII/DII days:', len(d['fii_dii']['cash_history']))
print('backtest:', {k:(v.get('backtest') or {}).get('direction_pct') for k,v in d['indices'].items()})
print('AI on:', d['ai_enabled'], '| alerts on:', d['alerts_enabled'])
print('ERRORS:', *d['errors'], sep='\n  ')
"
gh api repos/MananGRGHealth/market-desk/pages --jq '.status, .html_url'
```

Then open https://manangrghealth.github.io/market-desk/ (Pages can take a few minutes the first time). The user should see a "Salaam Saab" greeting, and six tabs: Chart, Options, News, FII/DII, Journal, Learn.

Report back to the user in plain English: what's live, what data is missing, and the exact errors if any.

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| Push rejected for `.github/workflows/update.yml` | `gh` token lacks `workflow` scope | `gh auth refresh -h github.com -s workflow`, then push again |
| Run fails at "Save results" with 403 | Workflow can't write | Redo step 5 |
| `NSE ... 401/403` or empty option chain / FII/DII in `errors` | NSE blocks many cloud IPs (GitHub runners included) | Expected risk. Dashboard shows last good data marked stale. Re-run later to see if it's intermittent. If it's permanent, tell the user; the real fix is a broker data API (Zerodha/Upstox/Dhan). Don't add proxies or scraping workarounds without the user's say-so. |
| `Claude news rating: 404` or `400 ... model` | Model name not accepted | Set the `CLAUDE_MODEL` variable (step 7) |
| `Claude ... 401` | Bad or missing Anthropic key | User re-runs `gh secret set ANTHROPIC_API_KEY` |
| No Telegram messages, `alerts_enabled` true | User never messaged the bot, or wrong chat ID | User sends the bot a message, re-checks chat ID |
| Index/intraday errors from yfinance | Yahoo rate limit or temporary outage | Re-run; it keeps the last good data |
| Pages URL 404 | Pages still building | Wait 2–5 minutes; check step 6 output |
| Schedule runs late | GitHub cron delays at busy times | Normal; nothing to fix |

## Schedule (from update.yml, times IST)

- 08:15 pre-market brief (Telegram)
- every 10 minutes, 08:30–16:00 on weekdays
- 18:45 evening wrap (FII/DII data is usually out)
- 20:30 late FII/DII update
- every 3 hours overnight and on weekends (news)

## How the code fits together (for future edits)

- `update.py: main()` → `fetch_news` → `classify_news` (Claude, keyword fallback) → `analyse_index` (daily candle read + `track.backtest_daily`) → `intraday` (5-min read, buyer/seller notes) → `fetch_drivers` → `fno.vix_context` → NSE session: `fno.fetch_options`, `fno.fetch_buildup`, `fno.fetch_lot_sizes`, FII/DII cash + participant OI → `fno.gift_nifty_from_news` → events (`events.json` + expiries + news-spotted) → `track.update_live` → `make_brief` (Claude) → `send_alerts` (Telegram) → writes `docs/data.json` and `state.json`.
- `docs/index.html` is plain HTML/CSS/JS with no build step. Navigation is hash-based (`#tab-subtab`, e.g. `#options-sellers`). Text shown to the user is deliberately simple English with trading terms in brackets; keep that style.
- Event calendar: edit `events.json`.
- Nothing here is investment advice; keep the disclaimers.
