# Market Desk

A personal dashboard for Indian markets (Nifty, Bank Nifty, F&O) that updates itself and pings your phone.

- **Closing candle read:** pattern, trend, RSI, pivot levels and the likely next-candle lean, with the level that cancels it
- **News rated for India:** Claude scores every headline for impact on Indian markets (Iran or crude = high, Russia-Ukraine = usually low)
- **FII and DII positioning:** daily cash flows, month-to-date totals, and FII / Pro / Client long-short in index futures and options
- **Global drivers:** Brent, USD/INR, dollar index, US 10Y, S&P 500, gold, India VIX
- **Options:** biggest call and put OI strikes (ceiling and floor), PCR, max pain, ATM IV, the range priced in by the straddle, an OI-by-strike ladder, India VIX versus its 1-year range, futures OI buildup for the indices and heavyweights, and a position-size calculator
- **Live chart read:** today's 5-minute candles with the opening range, 21-bar average, supertrend, call and put walls and your own strikes, plus a plain-English intraday lean. Updates about every 10 minutes in market hours
- **For option sellers:** option IV versus Nifty's actual recent movement (is premium worth selling?), the ATM straddle's decay through the day, strikes outside the expected move with an estimated chance of expiring worthless, and a tracker for your own sold strikes
- **Track record:** the next-day call is re-tested on the past year of data so you can see how often it's actually right, compared with a coin flip. From launch, every call (next-day, intraday and buyers-vs-sellers) is logged and marked right or wrong automatically
- **Journal:** log trades in a few taps, a daily loss limit that tells you to stop, a warning after two losses in a row, and stats that show which setups, days and sides make or lose you money. Stored only on your phone; download a CSV backup from *All trades*
- **GIFT Nifty** before the open, read from pre-market news
- **Event cautions:** RBI, Fed, expiries and other scheduled events, shown as a banner and sent to Telegram 3 days before, the day before and on the day
- **Telegram alerts:** high-impact news as it breaks, Nifty crossing key levels (pivots and the big OI strikes), a pre-market brief at about 8:15 IST and an evening wrap after FII/DII data

The dashboard lives at `https://<your-username>.github.io/market-desk/`.

## Finding your way around

Five tabs along the bottom (along the top on a laptop): **Chart**, **Options**, **News**, **FII/DII**, **Journal** and **Learn**. Each tab has a row of sub-tabs, for example Options › Overview, For buyers, For sellers, OI chart, Lot calculator. The Nifty / Bank Nifty switch sits at the top on Chart and Options. Every page has its own link (like `#options-sellers`), so you can bookmark the one you use most.

## Setup (about 10 minutes, once)

1. **Turn on the website.** Settings → Pages → Source: *Deploy from a branch* → Branch: `main`, folder `/docs` → Save.
2. **Add your keys.** Settings → Secrets and variables → Actions → *New repository secret*:
   - `ANTHROPIC_API_KEY`: from console.anthropic.com (rates news and writes the daily brief; costs cents a day)
   - `TELEGRAM_BOT_TOKEN`: in Telegram, message **@BotFather**, send `/newbot`, copy the token
   - `MY_STRIKES` (optional): your sold strikes, e.g. `NIFTY 24500 CE, NIFTY 23800 PE`. You get a Telegram warning when price comes within about 0.6% of one, and again if it crosses. Update it whenever your positions change.
   - `TELEGRAM_CHAT_ID`: send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the number after `"chat":{"id":`
3. **Run it once.** Actions tab → *Update market desk* → *Run workflow*. After about two minutes the dashboard fills in.
4. **Bookmark it**, or on your phone use Share → *Add to Home Screen* so it opens like an app.

After that it runs on its own: about every 10 minutes in market hours, plus the morning and evening runs, and every 3 hours overnight.

## Adding your own events

Edit `events.json` in GitHub (pencil icon) and add an entry like:

```json
{"date": "2027-02-01", "time": "11:00", "name": "Union Budget", "type": "budget", "impact": "high", "note": "Watch capital gains tax and F&O STT."}
```

`type` can be `rbi`, `fed`, `budget`, `data`, `expiry` or `other`. Expiries are added automatically from NSE. Events Claude spots in headlines are added too, marked "spotted in the news".

## Good to know

- Without the Anthropic key everything still works, but news is rated by simple keyword matching and there's no written brief.
- NSE sometimes blocks cloud servers. If FII/DII data fails, the page keeps the last good data and lists the problem under *Data sources and problems*.
- GitHub's scheduler can run a few minutes late at busy times.
- To change the AI model, add a secret named `CLAUDE_MODEL`, and reference it in `.github/workflows/update.yml`.
- To add news sources, edit `FEEDS` in `scripts/update.py`. Rating rules are in `CLASSIFY_SYSTEM` in the same file.

For information only. This is not investment advice, and candle reads are probabilities, not predictions.
