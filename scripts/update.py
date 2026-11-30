"""
Market Desk updater.

Runs on a schedule (GitHub Actions). Each run:
  1. Pulls Indian + global market news from RSS feeds
  2. Has Claude rate each new headline's impact on Indian markets
  3. Pulls daily candles for Nifty, Bank Nifty, VIX and global drivers
  4. Reads the closing candle, trend and key levels
  5. Pulls FII/DII cash flows and FII/Client/Pro derivatives positioning from NSE
  6. Writes docs/data.json for the dashboard
  7. Sends Telegram alerts (high-impact news, morning brief, evening wrap)

Nothing here is investment advice. Candle reads are probabilities, not predictions.
"""

import datetime as dt
import hashlib
import io
import json
import os
import re
import time
import traceback

import feedparser
import pandas as pd
import requests
import yfinance as yf

import fno
import track

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "docs", "data.json")
STATE_PATH = os.path.join(ROOT, "state.json")

ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
CLAUDE_MODEL = (os.environ.get("CLAUDE_MODEL") or "claude-haiku-5-5").strip()
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "").strip()
MY_STRIKES = os.environ.get("MY_STRIKES", "").strip()
PUSH_CONFIG = os.environ.get("PUSH_CONFIG", "").strip()
PUSH_ERRORS = []

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

FEEDS = {
    "ET Markets": "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "ET Economy": "https://economictimes.indiatimes.com/news/economy/rssfeeds/1373380680.cms",
    "Moneycontrol": "https://www.moneycontrol.com/rss/marketreports.xml",
    "Moneycontrol Business": "https://www.moneycontrol.com/rss/business.xml",
    "Mint": "https://www.livemint.com/rss/markets",
    "Business Standard": "https://www.business-standard.com/rss/markets-106.rss",
    "Google News India": "https://news.google.com/rss/search?q=Sensex+OR+Nifty+OR+RBI+OR+SEBI+when:1d&hl=en-IN&gl=IN&ceid=IN:en",
    "Google News Global": "https://news.google.com/rss/search?q=Fed+OR+%22crude+oil%22+OR+tariffs+OR+Iran+OR+OPEC+OR+%22Strait+of+Hormuz%22+when:1d&hl=en-IN&gl=IN&ceid=IN:en",
    "Google News Geopolitics": "https://news.google.com/rss/search?q=geopolitics+India+OR+Pakistan+OR+China+border+OR+Middle+East+war+when:1d&hl=en-IN&gl=IN&ceid=IN:en",
}

INDICES = {
    "nifty": ("^NSEI", "Nifty 50"),
    "banknifty": ("^NSEBANK", "Bank Nifty"),
}

DRIVERS = [
    ("^INDIAVIX", "India VIX", "The market's fear meter. Higher means bigger swings and costlier options."),
    ("BZ=F", "Brent crude", "India buys most of its oil from abroad. Costlier oil hurts the rupee, raises prices, and hits oil companies (OMCs)."),
    ("INR=X", "USD/INR", "When the rupee gets weaker (this number rises), foreign investors (FIIs) tend to sell Indian stocks."),
    ("DX-Y.NYB", "Dollar index", "A stronger US dollar pulls money out of countries like India."),
    ("^TNX", "US 10Y yield", "When safe US bonds pay more (yields up), foreign investors find Indian stocks less attractive."),
    ("^GSPC", "S&P 500", "The main US market. It sets the mood for the next morning in India."),
    ("GC=F", "Gold", "People rush to gold when they're scared (safe haven), like during wars."),
]


# ---------------------------------------------------------------- helpers

def now_ist():
    return dt.datetime.now(IST)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, default=str)


def rnd(x, n=2):
    try:
        if x is None or pd.isna(x):
            return None
        return round(float(x), n)
    except Exception:
        return None


def market_status(t):
    if t.weekday() >= 5:
        return "closed", "Weekend"
    hm = t.hour * 60 + t.minute
    if hm < 8 * 60:
        return "closed", "Market closed, opens 9:15"
    if hm < 9 * 60 + 15:
        return "pre", "Pre-open session"
    if hm < 15 * 60 + 30:
        return "open", "Market open"
    return "closed", "Market closed"


# ---------------------------------------------------------------- news

KEYWORDS_HIGH = [
    "iran", "israel", "hormuz", "middle east", "opec", "crude", "brent", "oil price",
    "fed ", "federal reserve", "powell", "rate cut", "rate hike", "rbi", "repo rate",
    "sebi", "f&o", "derivative", "expiry", "tariff", "trump", "fii", "fpi",
    "budget", "gst", "rupee", "inflation", "cpi", "gdp", "pakistan", "border",
    "china", "recession", "us yields", "treasury", "sanction", "war",
]
KEYWORDS_MED = [
    "reliance", "hdfc bank", "icici", "infosys", "tcs", "sbi", "earnings", "results",
    "q1", "q2", "q3", "q4", "monsoon", "ipo", "block deal", "ukraine", "russia",
    "japan", "boj", "ecb", "dollar", "gold", "nasdaq", "dow", "s&p",
]


KEYWORDS_TOP = ["hormuz", "iran", "opec", "federal reserve", "fomc", "repo rate", "rbi policy",
                "sebi", "tariff", "union budget", "fii selling", "fpi outflow"]


def keyword_score(text):
    t = " " + text.lower() + " "
    if any(k in t for k in KEYWORDS_TOP):
        return "high"
    if any(k in t for k in KEYWORDS_HIGH):
        return "medium"
    if any(k in t for k in KEYWORDS_MED):
        return "low"
    return "none"


def clean_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", s).strip()


def fetch_news():
    items, errors = [], []
    seen_titles = set()
    for source, url in FEEDS.items():
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
            feed = feedparser.parse(r.content)
            for e in feed.entries[:30]:
                title = clean_html(e.get("title", ""))
                if not title:
                    continue
                # Google News appends " - Publisher"
                src = source
                if source.startswith("Google News") and " - " in title:
                    title, src = title.rsplit(" - ", 1)
                key = re.sub(r"[^a-z0-9]", "", title.lower())[:80]
                if key in seen_titles:
                    continue
                seen_titles.add(key)
                published = None
                for f in ("published_parsed", "updated_parsed"):
                    if e.get(f):
                        published = dt.datetime(*e[f][:6], tzinfo=dt.timezone.utc).astimezone(IST)
                        break
                items.append({
                    "id": hashlib.sha1(key.encode()).hexdigest()[:12],
                    "title": title,
                    "source": src,
                    "link": e.get("link", ""),
                    "summary": clean_html(e.get("summary", ""))[:300],
                    "published": published.isoformat() if published else None,
                })
        except Exception as ex:
            errors.append(f"News feed {source}: {ex}")
    return items, errors


CLASSIFY_SYSTEM = """You rate news headlines for an Indian equity and F&O (Nifty, Bank Nifty) trader.
For each headline decide how much it can move Indian markets in the next 1-5 sessions.

Guidance on impact for India specifically:
- HIGH: Iran / Israel / Gulf conflict, Strait of Hormuz, OPEC decisions, big crude oil moves (India imports ~85% of its oil),
  US Fed decisions or surprise US inflation/jobs data, US tariffs or trade actions involving India, RBI policy,
  SEBI rules on F&O or FPIs, Union Budget / tax changes, large FII selling or buying, India-Pakistan or India-China
  border tension, sharp rupee moves, global market crashes, major moves in index heavyweights (Reliance, HDFC Bank, ICICI Bank, Infosys, TCS).
- MEDIUM: China stimulus or slowdown, Japan/BoJ yen carry moves, ECB, sector-level policy (PLI, defence orders, PSU bank news),
  quarterly results of large caps, monsoon, India macro data (GDP, CPI, IIP), large IPOs, US big-tech moves.
- LOW: Russia-Ukraine developments unless they move oil, gas, or sanctions touching India; mid/small-cap company news; opinion pieces.
- NONE: unrelated, lifestyle, stock tips, astrology-style predictions, duplicated market-close recaps with no new info.

Be strict. HIGH is for genuinely NEW information that can still move the market. As a rule, no more than about
1 in 6 headlines should be HIGH. Specifically:
- Reports of moves that already happened ("Sensex zooms 900 pts", "HDFC Bank shares climb 1%", "Nifty ends higher",
  "Gold rates today", "Crude oil prices today") are LOW, or NONE if they add nothing new.
- Previews, explainers and "what to watch this week" pieces are LOW unless they contain new facts.
- When several headlines cover the same ongoing story (e.g. the same oil or Iran situation), only the one with the
  most important NEW development is HIGH; the rest are MEDIUM or LOW.

direction is the likely effect on the Nifty: "bullish", "bearish", "mixed" or "neutral".
event: ONLY if the headline names a specific upcoming date for a scheduled market-moving event
(central bank decision, Union Budget, CPI/GDP release, election result, tariff deadline, major court ruling),
add "event": {"name": "short name", "date": "YYYY-MM-DD", "type": "rbi|fed|budget|data|other"}. Use the
"Today is" date given to resolve relative dates. Otherwise omit "event". Never guess a date.
sectors: up to 3 short sector names most affected (e.g. "OMCs", "Banks", "IT", "Metals", "Auto", "Pharma", "Defence", "FMCG", "Aviation", "Paints").
why: one very simple sentence under 22 words, as if explaining to a beginner, saying how this news reaches Indian markets.
Keep any market term but explain it in brackets, e.g. "costlier oil hurts oil marketing companies (OMCs)".

Reply with ONLY a JSON array, no prose, no code fences:
[{"id":"...","impact":"high|medium|low|none","direction":"...","sectors":["..."],"why":"...","event":{...optional}}]"""


def call_claude(system, user, max_tokens=4000):
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": CLAUDE_MODEL,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        },
        timeout=120,
    )
    r.raise_for_status()
    data = r.json()
    LAST_CLAUDE["stop_reason"] = data.get("stop_reason")
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


LAST_CLAUDE = {}


def parse_json_reply(text):
    text = re.sub(r"\x60{3}(?:json)?", "", text).strip()
    start = min([i for i in (text.find("["), text.find("{")) if i >= 0], default=0)
    try:
        return json.loads(text[start:])
    except Exception:
        # Salvage: pull out each complete {...} object one by one (handles cut-off or slightly broken replies)
        out, depth, obj_start, in_str, esc = [], 0, None, False, False
        for i, ch in enumerate(text):
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                if depth == 0:
                    obj_start = i
                depth += 1
            elif ch == "}" and depth:
                depth -= 1
                if depth == 0 and obj_start is not None:
                    try:
                        o = json.loads(text[obj_start:i + 1])
                        if isinstance(o, dict) and o.get("id"):
                            out.append(o)
                    except Exception:
                        pass
                    obj_start = None
        if not out:
            raise
        return out


def classify_news(new_items, errors):
    """Returns {id: rating}. Falls back to keywords if no API key or on error."""
    ratings = {}
    if not new_items:
        return ratings
    if ANTHROPIC_KEY:
        def rate(batch):
            payload = f"Today is {now_ist().date().isoformat()} (IST).\n" + "\n".join(
                f'{it["id"]} | {it["source"]} | {it["title"]} | {it["summary"][:160]}' for it in batch
            )
            return parse_json_reply(call_claude(CLASSIFY_SYSTEM, payload, max_tokens=6000))

        batches = [new_items[i:i + 15] for i in range(0, len(new_items), 15)][:12]
        for batch in batches:
            try:
                try:
                    arr = rate(batch)
                except Exception:
                    half = len(batch) // 2 or 1
                    arr = rate(batch[:half]) + (rate(batch[half:]) if batch[half:] else [])
                for r in arr:
                    if isinstance(r, dict) and r.get("id"):
                        ratings[r["id"]] = {
                            "impact": str(r.get("impact", "none")).lower(),
                            "direction": str(r.get("direction", "neutral")).lower(),
                            "sectors": [str(s) for s in (r.get("sectors") or [])][:3],
                            "why": str(r.get("why", ""))[:200],
                            "event": r.get("event") if isinstance(r.get("event"), dict) else None,
                            "rated_by": "claude",
                        }
            except Exception as ex:
                errors.append(f"Claude news rating: {ex} (stop: {LAST_CLAUDE.get('stop_reason')})")
    for it in new_items:
        if it["id"] not in ratings:
            ks = keyword_score(it["title"] + " " + it["summary"])
            if ANTHROPIC_KEY and ks == "high":
                ks = "medium"  # only Claude marks news as high impact; unrated items get retried
            ratings[it["id"]] = {
                "impact": ks,
                "direction": "neutral",
                "sectors": [],
                "why": "",
                "rated_by": "keywords",
            }
    return ratings


# ---------------------------------------------------------------- prices and candles

def history(symbol, period="1y"):
    df = yf.Ticker(symbol).history(period=period, interval="1d", auto_adjust=False)
    if df is None or df.empty:
        raise ValueError(f"no data for {symbol}")
    df = df[["Open", "High", "Low", "Close"]].dropna()
    return df


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, 1e-9)
    return 100 - 100 / (1 + rs)


def atr(df, n=14):
    pc = df["Close"].shift()
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def candle_pattern(c, p, trend):
    """c = current candle row, p = previous row. Returns (name, meaning, lean)."""
    o, h, l, cl = c["Open"], c["High"], c["Low"], c["Close"]
    rng = max(h - l, 1e-9)
    body = abs(cl - o)
    upper = h - max(o, cl)
    lower = min(o, cl) - l
    green = cl >= o
    po, pc_ = p["Open"], p["Close"]
    p_green = pc_ >= po

    if green and not p_green and cl >= po and o <= pc_ and body > abs(pc_ - po):
        return "Bullish engulfing", "Buyers completely swallowed the previous red day (bullish engulfing). Often a sign of a turn upward.", 2
    if not green and p_green and cl <= po and o >= pc_ and body > abs(pc_ - po):
        return "Bearish engulfing", "Sellers completely swallowed the previous green day (bearish engulfing). Often a sign of a turn downward.", -2
    if body / rng < 0.1:
        if lower / rng > 0.6:
            return "Dragonfly doji", "Sellers pushed it down hard, but buyers brought it all the way back. Buyers are defending this level.", 1
        if upper / rng > 0.6:
            return "Gravestone doji", "Buyers pushed it up, but sellers brought it all the way back down. Sellers are defending this level.", -1
        return "Doji", "Opened and closed at almost the same price (doji). Buyers and sellers are tied; the next day usually decides who wins.", 0
    if body / rng > 0.85:
        if green:
            return "Bullish marubozu", "Buyers pushed it up from open to close without a break (marubozu). Very strong buying.", 2
        return "Bearish marubozu", "Sellers pushed it down from open to close without a break (marubozu). Very strong selling.", -2
    if lower >= 2 * body and upper <= body:
        if trend == "bearish":
            return "Hammer", "After falling, it dipped and bounced back strongly (hammer). Buyers stepped in. Needs a green day next to confirm.", 1
        return "Hanging man", "After rising, it dipped sharply during the day (hanging man). A warning sign if the next day closes lower.", -1
    if upper >= 2 * body and lower <= body:
        if trend == "bullish":
            return "Shooting star", "After rising, it went higher but got pushed back down (shooting star). Sellers are waiting up there.", -1
        return "Inverted hammer", "After falling, buyers tried to push it up but couldn't hold (inverted hammer). Needs a strong green day next.", 1
    if h <= p["High"] and l >= p["Low"]:
        return "Inside bar", "The whole day stayed inside the previous day's range (inside bar). The market is coiling; a bigger move usually follows.", 0
    if h > p["High"] and l < p["Low"]:
        return ("Outside bar (green)", "It went below and above the previous day, then closed higher (outside bar). Buyers won a wild day.", 1) if green else \
               ("Outside bar (red)", "It went above and below the previous day, then closed lower (outside bar). Sellers won a wild day.", -1)
    if body / rng < 0.35:
        return "Spinning top", "Small body with long tails both sides (spinning top). The move is losing steam.", 0
    return ("Green candle", "A normal up day.", 1) if green else ("Red candle", "A normal down day.", -1)


def analyse_index(symbol, name, t_ist):
    df = history(symbol, period="2y")
    df.index = pd.to_datetime(df.index)
    closes = df["Close"]
    df["ema20"] = ema(closes, 20)
    df["ema50"] = ema(closes, 50)
    df["sma200"] = closes.rolling(200).mean()
    df["rsi"] = rsi(closes)
    df["atr"] = atr(df)

    last_date = df.index[-1].date()
    status, _ = market_status(t_ist)
    forming = last_date == t_ist.date() and status in ("open", "pre")

    # The "closing candle" is the last completed daily candle.
    done = df.iloc[:-1] if forming else df
    c, p = done.iloc[-1], done.iloc[-2]
    live = df.iloc[-1]

    price = float(live["Close"])
    ref_prev = float(df.iloc[-2]["Close"])
    change = price - ref_prev
    change_pct = change / ref_prev * 100

    e20, e50, s200 = c["ema20"], c["ema50"], c["sma200"]
    cl = c["Close"]
    if cl > e20 > e50:
        trend = "bullish"
    elif cl < e20 < e50:
        trend = "bearish"
    else:
        trend = "sideways"
    regime = None
    if not pd.isna(s200):
        regime = "above 200-day average (long-term uptrend)" if cl > s200 else "below 200-day average (long-term downtrend)"

    pattern, meaning, lean = candle_pattern(c, p, trend)

    rng = max(c["High"] - c["Low"], 1e-9)
    close_loc = (cl - c["Low"]) / rng  # 1 = closed at high

    # Classic floor pivots from the closing candle
    P = (c["High"] + c["Low"] + cl) / 3
    R1, S1 = 2 * P - c["Low"], 2 * P - c["High"]
    R2, S2 = P + (c["High"] - c["Low"]), P - (c["High"] - c["Low"])
    swing_hi = float(done["High"].tail(20).max())
    swing_lo = float(done["Low"].tail(20).min())

    # Score the next-candle lean
    score = 0
    reasons = []
    score += {"bullish": 1.5, "bearish": -1.5, "sideways": 0}[trend]
    reasons.append({"bullish": "The bigger direction is up (trend: bullish). Price is above its 20-day and 50-day average prices (moving averages).",
                    "bearish": "The bigger direction is down (trend: bearish). Price is below its 20-day and 50-day average prices (moving averages).",
                    "sideways": "No clear bigger direction (trend: sideways). Price is tangled around its 20-day and 50-day averages."}[trend])
    score += lean
    reasons.append(f"Yesterday's candle shape: {pattern}. {meaning}")
    if close_loc > 0.75:
        score += 1
        reasons.append("It closed near the top of the day. Buyers were winning right till the end.")
    elif close_loc < 0.25:
        score -= 1
        reasons.append("It closed near the bottom of the day. Sellers were winning right till the end.")
    r = c["rsi"]
    if r > 70:
        score -= 0.75
        reasons.append(f"It has gone up too fast (RSI {r:.0f}, overbought). A rest or small fall often comes next.")
    elif r < 30:
        score += 0.75
        reasons.append(f"It has fallen too fast (RSI {r:.0f}, oversold). A bounce often comes next.")

    if score >= 2:
        bias = "bullish"
    elif score <= -2:
        bias = "bearish"
    else:
        bias = "neutral"
    strength = "moderate" if abs(score) >= 3 else "weak"
    if bias == "neutral":
        strength = "none"

    a = float(c["atr"])
    lr = (closes / closes.shift()).apply(lambda x: __import__("math").log(x)).dropna()
    hv20 = float(lr.tail(20).std() * (252 ** 0.5) * 100)
    hv10 = float(lr.tail(10).std() * (252 ** 0.5) * 100)
    if bias == "bullish":
        plan = (f"More likely to go up while it stays above {S1:,.0f} (support). If it crosses {R1:,.0f}, "
                f"the next stop is around {R2:,.0f}. If it closes below {S1:,.0f}, forget this view.")
        invalid = S1
    elif bias == "bearish":
        plan = (f"More likely to go down while it stays below {R1:,.0f} (resistance). If it breaks {S1:,.0f}, "
                f"the next stop is around {S2:,.0f}. If it closes above {R1:,.0f}, forget this view.")
        invalid = R1
    else:
        plan = (f"No side is winning. Expect it to move between {S1:,.0f} (support) and {R1:,.0f} (resistance). "
                f"Whichever side it closes outside of will likely decide the next move.")
        invalid = None

    hv20_ = None
    if bias == "bullish":
        buyer_next = (f"Buyers: calls (CE) have the better chance tomorrow if price holds above {S1:,.0f}. "
                      "Wait for it to cross yesterday's high before buying; don't buy just because it opens up.")
        seller_next = (f"Sellers: puts (PE) below {S1:,.0f} are the safer side to sell. Avoid selling calls (CE) close to the market.")
    elif bias == "bearish":
        buyer_next = (f"Buyers: puts (PE) have the better chance tomorrow if price stays below {R1:,.0f}. "
                      "Wait for it to break yesterday's low before buying.")
        seller_next = (f"Sellers: calls (CE) above {R1:,.0f} are the safer side to sell. Avoid selling puts (PE) close to the market.")
    else:
        buyer_next = ("Buyers: no clear direction, so bought options can lose value just waiting (time decay). "
                      f"Buy only if price breaks out of {S1:,.0f} to {R1:,.0f}.")
        seller_next = (f"Sellers: a range day suits you. Selling both sides outside {S1:,.0f} to {R1:,.0f} (strangle) can work, "
                       "with a stop-loss if price breaks out.")

    same = track.daily_call(c, p, candle_pattern)["bias"] == bias
    try:
        bt = track.backtest_daily(done, candle_pattern)
        bt["rules_match_live"] = same
    except Exception:
        bt = None

    recent = done.tail(30)
    candles = [
        {"d": i.strftime("%Y-%m-%d"), "o": rnd(row["Open"]), "h": rnd(row["High"]),
         "l": rnd(row["Low"]), "c": rnd(row["Close"])}
        for i, row in recent.iterrows()
    ]

    return {
        "name": name,
        "symbol": symbol,
        "price": rnd(price),
        "change": rnd(change),
        "change_pct": rnd(change_pct),
        "live_candle_forming": bool(forming),
        "candle": {
            "date": done.index[-1].strftime("%Y-%m-%d"),
            "open": rnd(c["Open"]), "high": rnd(c["High"]), "low": rnd(c["Low"]), "close": rnd(cl),
            "pattern": pattern, "meaning": meaning,
            "close_location_pct": rnd(close_loc * 100, 0),
        },
        "trend": trend,
        "regime": regime,
        "ema20": rnd(e20), "ema50": rnd(e50), "sma200": rnd(s200),
        "rsi": rnd(r, 1),
        "atr": rnd(a),
        "hv10": rnd(hv10, 1), "hv20": rnd(hv20, 1),
        "levels": {
            "R2": rnd(R2), "R1": rnd(R1), "P": rnd(P), "S1": rnd(S1), "S2": rnd(S2),
            "swing_high_20d": rnd(swing_hi), "swing_low_20d": rnd(swing_lo),
        },
        "expected_range": [rnd(cl - a), rnd(cl + a)],
        "next": {
            "bias": bias, "strength": strength, "score": rnd(score, 2),
            "plan": plan, "invalidation": rnd(invalid), "reasons": reasons,
            "buyer": buyer_next, "seller": seller_next,
        },
        "candles": candles,
        "backtest": bt,
    }


def supertrend(df, n=10, mult=3.0):
    hl2 = (df["High"] + df["Low"]) / 2
    a = atr(df, n)
    upper, lower = hl2 + mult * a, hl2 - mult * a
    st, direction = [None] * len(df), [1] * len(df)
    fu, fl = upper.copy(), lower.copy()
    for i in range(1, len(df)):
        fu.iloc[i] = upper.iloc[i] if (upper.iloc[i] < fu.iloc[i - 1] or df["Close"].iloc[i - 1] > fu.iloc[i - 1]) else fu.iloc[i - 1]
        fl.iloc[i] = lower.iloc[i] if (lower.iloc[i] > fl.iloc[i - 1] or df["Close"].iloc[i - 1] < fl.iloc[i - 1]) else fl.iloc[i - 1]
        if direction[i - 1] == 1:
            direction[i] = -1 if df["Close"].iloc[i] < fl.iloc[i] else 1
        else:
            direction[i] = 1 if df["Close"].iloc[i] > fu.iloc[i] else -1
        st[i] = fl.iloc[i] if direction[i] == 1 else fu.iloc[i]
    return pd.Series(st, index=df.index), pd.Series(direction, index=df.index)


def intraday(symbol, name, prev_close, daily_atr, t_ist):
    """5-minute read of the current (or last) session."""
    df = yf.Ticker(symbol).history(period="5d", interval="5m", auto_adjust=False)
    if df is None or df.empty:
        raise ValueError("no intraday data")
    df = df[["Open", "High", "Low", "Close"]].dropna()
    df.index = pd.to_datetime(df.index).tz_convert(IST)
    df["ema9"], df["ema21"] = ema(df["Close"], 9), ema(df["Close"], 21)
    df["rsi"] = rsi(df["Close"])
    df["st"], df["st_dir"] = supertrend(df)
    sess_day = df.index[-1].date()
    day = df[df.index.date == sess_day]
    if len(day) < 2:
        raise ValueError("too few intraday bars")
    prior = df[df.index.date < sess_day]
    pc = float(prior["Close"].iloc[-1]) if len(prior) else prev_close

    last = day.iloc[-1]
    px = float(last["Close"])
    orh, orl = float(day["High"].iloc[:3].max()), float(day["Low"].iloc[:3].min())
    hi, lo = float(day["High"].max()), float(day["Low"].min())
    o = float(day["Open"].iloc[0])
    rng = hi - lo
    lines, score = [], 0

    gap = o - pc
    if abs(gap) / pc > 0.002:
        lines.append(f"It opened {abs(gap):,.0f} points {'higher' if gap > 0 else 'lower'} than yesterday's close (gap {'up' if gap > 0 else 'down'}).")
    if len(day) > 3:
        if px > orh:
            score += 1
            lines.append(f"It has climbed above the high of the first 15 minutes ({orh:,.0f}, opening range breakout). Buyers are in control.")
        elif px < orl:
            score -= 1
            lines.append(f"It has dropped below the low of the first 15 minutes ({orl:,.0f}, opening range breakdown). Sellers are in control.")
        else:
            lines.append(f"It is still stuck between the high and low of the first 15 minutes ({orl:,.0f} to {orh:,.0f}). Nobody has won yet.")
    if last["ema9"] > last["ema21"] and px > last["ema21"]:
        score += 1
        lines.append("Price is above its short-term average line (21 EMA) and the line is rising. Small trend is up.")
    elif last["ema9"] < last["ema21"] and px < last["ema21"]:
        score -= 1
        lines.append("Price is below its short-term average line (21 EMA) and the line is falling. Small trend is down.")
    else:
        lines.append("Price keeps crossing its short-term average line (21 EMA). It is moving up and down without direction (choppy).")
    if last["st_dir"] == 1:
        score += 1
        lines.append(f"The trend-follower indicator (Supertrend) says up. It turns to down if price falls below {last['st']:,.0f}.")
    else:
        score -= 1
        lines.append(f"The trend-follower indicator (Supertrend) says down. It turns to up if price rises above {last['st']:,.0f}.")
    r = float(last["rsi"])
    if r > 70:
        lines.append(f"It has run up too fast in the short term (5-min RSI {r:.0f}, overbought). A small dip often comes.")
    elif r < 30:
        lines.append(f"It has fallen too fast in the short term (5-min RSI {r:.0f}, oversold). A small bounce often comes.")

    # Recent swing structure (last ~1 hour)
    tail = day.tail(12)
    if len(tail) >= 6:
        h1, h2 = tail["High"].iloc[:6].max(), tail["High"].iloc[6:].max()
        l1, l2 = tail["Low"].iloc[:6].min(), tail["Low"].iloc[6:].min()
        if h2 > h1 and l2 > l1:
            score += 1
            lines.append("In the last hour, every rise went higher and every dip stopped higher (higher highs, higher lows). That is an uptrend.")
        elif h2 < h1 and l2 < l1:
            score -= 1
            lines.append("In the last hour, every bounce stopped lower and every fall went lower (lower highs, lower lows). That is a downtrend.")

    bias = "bullish" if score >= 2 else "bearish" if score <= -2 else "sideways"
    strong = abs(score) >= 3
    used = (rng / daily_atr * 100) if daily_atr else None
    late = last.name.hour * 60 + last.name.minute >= 13 * 60 + 30

    # For option buyers
    if bias == "sideways":
        buyer_note = ("Bad day to buy options so far. When the market goes nowhere, bought options lose value every hour "
                      "(time decay, theta). Better to wait for a clear breakout.")
    elif used is not None and used >= 100:
        buyer_note = ("The big move has already happened today. Buying now is chasing; late buyers often get trapped when price snaps back. "
                      "Only buy on a fresh breakout, with a tight stop-loss.")
    elif strong:
        side = "calls (CE)" if bias == "bullish" else "puts (PE)"
        stop = last["st"]
        buyer_note = (f"Clear direction today, which is what option buyers need. {side[0].upper() + side[1:]} have the better chance. "
                      f"Keep a stop-loss: if price {'falls below' if bias == 'bullish' else 'rises above'} {stop:,.0f}, the move is likely over.")
    else:
        buyer_note = ("Some direction, but not strong. If you buy, buy small and in the direction of the move, "
                      "and exit fast if it reverses.")
    if late:
        buyer_note += " It's late in the day: bought options lose value fastest now, especially near expiry."

    # For option sellers
    if used is None:
        seller_note = None
    elif used >= 100:
        seller_note = (f"Today's move ({rng:,.0f} pts) is already bigger than a normal day ({daily_atr:,.0f} pts). "
                       "This is a trending day: dangerous for sold straddles and strangles. Keep stop-losses tight or hedge.")
    elif bias == "sideways":
        seller_note = (f"Quiet, directionless day so far ({rng:,.0f} pts, {used:.0f}% of a normal day). This suits sellers: "
                       "time decay (theta) is working for you.")
    elif strong:
        seller_note = (f"Price is trending {'up' if bias == 'bullish' else 'down'}. If you sold {'calls (CE)' if bias == 'bullish' else 'puts (PE)'} "
                       "near the market, watch them closely. The other side is safer today.")
    else:
        seller_note = f"Today's move so far is {rng:,.0f} pts ({used:.0f}% of a normal day). Fine for sellers, but stay alert."

    return {
        "name": name, "session": sess_day.isoformat(), "last_bar": day.index[-1].strftime("%H:%M"),
        "price": rnd(px), "prev_close": rnd(pc), "change": rnd(px - pc), "change_pct": rnd((px - pc) / pc * 100),
        "day_high": rnd(hi), "day_low": rnd(lo), "or_high": rnd(orh), "or_low": rnd(orl),
        "supertrend": rnd(last["st"]), "rsi": rnd(r, 1), "bias": bias, "score": score,
        "lines": lines, "seller_note": seller_note, "buyer_note": buyer_note,
        "bars": [{"t": i.strftime("%H:%M"), "o": rnd(b["Open"]), "h": rnd(b["High"]), "l": rnd(b["Low"]),
                  "c": rnd(b["Close"]), "e": rnd(b["ema21"])} for i, b in day.iterrows()],
    }


def fetch_drivers(errors):
    out = []
    for sym, name, why in DRIVERS:
        try:
            df = history(sym, period="1mo")
            last, prev = float(df["Close"].iloc[-1]), float(df["Close"].iloc[-2])
            out.append({
                "symbol": sym, "name": name, "why": why,
                "price": rnd(last), "change_pct": rnd((last - prev) / prev * 100),
                "week_pct": rnd((last - float(df["Close"].iloc[-6])) / float(df["Close"].iloc[-6]) * 100) if len(df) > 6 else None,
            })
        except Exception as ex:
            errors.append(f"Price {name}: {ex}")
    return out


# ---------------------------------------------------------------- NSE: FII / DII

def nse_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/reports/fii-dii",
    })
    try:
        s.get("https://www.nseindia.com", timeout=20)
        time.sleep(1)
        s.get("https://www.nseindia.com/reports/fii-dii", timeout=20)
    except Exception:
        pass
    return s


def to_num(x):
    try:
        return float(str(x).replace(",", ""))
    except Exception:
        return None


def fetch_fii_dii_cash(s):
    r = s.get("https://www.nseindia.com/api/fiidiiTradeReact", timeout=20)
    r.raise_for_status()
    rows = r.json()
    out = {}
    for row in rows:
        cat = str(row.get("category", "")).upper()
        key = "fii" if ("FII" in cat or "FPI" in cat) else ("dii" if "DII" in cat else None)
        if not key:
            continue
        out["date"] = row.get("date")
        out[key] = {
            "buy": to_num(row.get("buyValue")),
            "sell": to_num(row.get("sellValue")),
            "net": to_num(row.get("netValue")),
        }
    if "fii" not in out:
        raise ValueError("unexpected FII/DII response")
    return out


def fetch_participant_oi(s, t_ist):
    """NSE participant-wise open interest. Returns latest two days found."""
    found = []
    d = t_ist.date()
    for _ in range(12):
        if d.weekday() < 5:
            url = f"https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{d.strftime('%d%m%Y')}.csv"
            try:
                r = s.get(url, timeout=20)
                if r.status_code == 200 and b"Client Type" in r.content:
                    df = pd.read_csv(io.BytesIO(r.content), skiprows=1)
                    df.columns = [str(c).strip() for c in df.columns]
                    df["Client Type"] = df["Client Type"].astype(str).str.strip()
                    found.append((d, df))
                    if len(found) == 2:
                        break
            except Exception:
                pass
        d -= dt.timedelta(days=1)
    if not found:
        raise ValueError("participant OI file not found (NSE may be blocking cloud servers)")

    def col(df, who, name):
        row = df[df["Client Type"].str.upper() == who]
        if row.empty:
            return 0.0
        for c in df.columns:
            if c.lower().replace(" ", "") == name.lower().replace(" ", ""):
                return float(str(row.iloc[0][c]).replace(",", ""))
        return 0.0

    def summarise(df):
        res = {}
        for who in ("FII", "DII", "PRO", "CLIENT"):
            fl, fs = col(df, who, "Future Index Long"), col(df, who, "Future Index Short")
            cl_, ps_l = col(df, who, "Option Index Call Long"), col(df, who, "Option Index Put Long")
            cs, ps = col(df, who, "Option Index Call Short"), col(df, who, "Option Index Put Short")
            total = fl + fs
            res[who.lower()] = {
                "idx_fut_long": fl, "idx_fut_short": fs,
                "idx_fut_net": fl - fs,
                "idx_fut_long_pct": round(fl / total * 100, 1) if total else None,
                "idx_call_long": cl_, "idx_call_short": cs,
                "idx_put_long": ps_l, "idx_put_short": ps,
                # Positive = options book leans bullish (net long calls / net short puts)
                "idx_opt_net_bias": (cl_ - cs) - (ps_l - ps),
            }
        return res

    latest_d, latest_df = found[0]
    out = {"date": latest_d.isoformat(), "today": summarise(latest_df)}
    if len(found) > 1:
        prev_d, prev_df = found[1]
        prev = summarise(prev_df)
        out["prev_date"] = prev_d.isoformat()
        for who, v in out["today"].items():
            pv = prev.get(who, {})
            v["idx_fut_net_change"] = v["idx_fut_net"] - pv.get("idx_fut_net", 0)
            v["idx_fut_long_pct_prev"] = pv.get("idx_fut_long_pct")
    return out


def read_fii_stance(oi):
    if not oi:
        return None
    f = oi["today"].get("fii", {})
    pct = f.get("idx_fut_long_pct")
    if pct is None:
        return None
    if pct >= 60:
        s = "Foreign investors (FIIs) are betting mostly on the market going up (net long index futures). That's positive."
    elif pct >= 45:
        s = "Foreign investors (FIIs) are split between up and down bets (balanced index futures)."
    elif pct >= 30:
        s = "Foreign investors (FIIs) are betting more on the market going down (short index futures). That's cautious."
    else:
        s = ("Foreign investors (FIIs) are betting heavily on the market going down (heavily short index futures). "
             "But when they rush to close those bets (short covering), the market can jump suddenly.")
    ch = f.get("idx_fut_net_change")
    if ch:
        s += f" Since the previous day they {'added' if ch > 0 else 'removed'} {abs(ch):,.0f} up-bets (net long contracts)."
    return s


# ---------------------------------------------------------------- brief

BRIEF_SYSTEM = """You are one of India's most experienced F&O traders, explaining today's market to your younger brother,
who is new to trading. Use ONLY the data given. 4 to 6 short, simple sentences. No bullet points, no hype.
When you use a market term, keep it but explain it in brackets, e.g. "put writers (people selling puts)".
Say what it means for both option buyers and option sellers in one sentence each.
Write the brief straight away: no planning notes, no preamble, no headings.
Cover: overall mood (bullish/bearish/sideways) and why, the 1-2 news items that matter most, FII/DII stance if given,
the key Nifty levels to watch (candle pivots plus the big option OI strikes), and any high-impact event in the next 3 days. Never tell the reader to buy or sell anything. Do not invent numbers."""


def make_brief(data, errors):
    if not ANTHROPIC_KEY:
        return None
    try:
        slim = {
            "time_ist": data["updated_at"],
            "status": data["market_status"],
            "indices": {k: {kk: v.get(kk) for kk in ("price", "change_pct", "trend", "rsi", "candle", "levels", "next")}
                        for k, v in data["indices"].items()},
            "drivers": [{k: d[k] for k in ("name", "price", "change_pct")} for d in data["drivers"]],
            "fii_dii": {"cash_latest": (data["fii_dii"]["cash_history"] or [None])[-1],
                        "fii_stance": data["fii_dii"].get("fii_stance")},
            "options": {k: {kk: v.get(kk) for kk in ("spot", "expiry", "pcr", "max_pain", "resistance", "support", "expected_range")}
                        for k, v in (data.get("options") or {}).items()},
            "gift_nifty": data.get("gift_nifty"),
            "upcoming_events": [{k: e[k] for k in ("name", "date", "days", "note")} for e in data.get("events", [])[:5]],
            "top_news": [{k: n.get(k) for k in ("title", "impact", "direction", "why")}
                         for n in data["news"] if n["impact"] in ("high", "medium")][:10],
        }
        txt = call_claude(BRIEF_SYSTEM, json.dumps(slim, default=str), max_tokens=4000).strip()
        if not txt:
            errors.append(f"Claude brief: empty reply (stop: {LAST_CLAUDE.get('stop_reason')})")
        return txt or None
    except Exception as ex:
        errors.append(f"Claude brief: {ex}")
        return None


# ---------------------------------------------------------------- telegram

def _telegram(text):
    if not (TG_TOKEN and TG_CHAT):
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": text[:4000], "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=20,
        )
        return r.ok
    except Exception:
        return False


def _push_targets():
    """PUSH_CONFIG secret: the JSON copied from the dashboard's Phone alerts page (one phone, or a list)."""
    if not PUSH_CONFIG:
        return []
    try:
        cfg = json.loads(PUSH_CONFIG)
    except Exception:
        PUSH_ERRORS.append("Phone alerts: PUSH_CONFIG isn't valid. Copy it again from Learn › Phone alerts.")
        return []
    return [c for c in (cfg if isinstance(cfg, list) else [cfg]) if isinstance(c, dict) and c.get("subscription")]


def _push_path(text):
    t = text.lower()
    if "your sold" in t or "crossed" in t:
        return "#chart-today"
    if "coming up" in t or "tomorrow:" in t or "today:" in t:
        return "#news-events"
    if "high-impact news" in t:
        return "#news-movers"
    if "brief" in t or "wrap" in t:
        return "#chart-read"
    return ""


def _contact(u):
    """VAPID 'sub' must be a mailto: or a bare https://host."""
    m = re.match(r"(https://[^/]+)", u or "")
    if m:
        return m.group(1)
    return u if (u or "").startswith("mailto:") else "mailto:alerts@example.com"


def _push(text):
    targets = _push_targets()
    if not targets:
        return False
    from pywebpush import webpush, WebPushException
    from py_vapid import Vapid01
    import html as _html
    plain = re.sub(r"<a [^>]*>.*?</a>", "", text, flags=re.S)
    plain = _html.unescape(re.sub(r"<[^>]+>", "", plain)).strip()
    lines = [l.strip() for l in plain.split("\n") if l.strip()]
    title = lines[0][:80] if lines else "Market Desk"
    body = " ".join(lines[1:])[:280]
    payload = json.dumps({"title": title, "body": body, "url": (DASHBOARD_URL or "./") + _push_path(plain),
                          "tag": hashlib.sha1(title.encode()).hexdigest()[:10]})
    ok = False
    for c in targets:
        try:
            v = Vapid01.from_raw(c["vapid_private"].encode())
            webpush(c["subscription"], payload, vapid_private_key=v,
                    vapid_claims={"sub": _contact(c.get("contact") or DASHBOARD_URL)},
                    ttl=3600, timeout=20)
            ok = True
        except WebPushException as ex:
            code = getattr(getattr(ex, "response", None), "status_code", None)
            if code in (404, 410):
                PUSH_ERRORS.append("Phone alerts: this phone's subscription has expired. Turn alerts on again in Learn › Phone alerts and update PUSH_CONFIG.")
            else:
                PUSH_ERRORS.append(f"Phone alerts: {ex}"[:200])
        except Exception as ex:
            PUSH_ERRORS.append(f"Phone alerts: {ex}"[:200])
    return ok


def tg_send(text):
    """Send an alert everywhere that's set up: phone notifications and/or Telegram."""
    a = _push(text)
    b = _telegram(text)
    return a or b


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def arrow(direction):
    return {"bullish": "🟢", "bearish": "🔴", "mixed": "🟡"}.get(direction, "⚪")


def index_line(ix):
    n = ix["next"]
    return (f"<b>{ix['name']}</b> {ix['price']:,.0f} ({ix['change_pct']:+.2f}%), trend {ix['trend']}\n"
            f"Last day: {ix['candle']['pattern']}. My read for next day: <b>{ {'bullish':'likely up','bearish':'likely down'}.get(n['bias'],'no clear direction') }</b>\n"
            f"S1 {ix['levels']['S1']:,.0f} · P {ix['levels']['P']:,.0f} · R1 {ix['levels']['R1']:,.0f}")


def fmt_event_when(e):
    d = dt.date.fromisoformat(e["date"])
    when = d.strftime("%a %d %b")
    if e.get("time"):
        when += f", {e['time']} IST"
    return when


def caution_text(e, lead):
    s = f"⏳ <b>{lead}: {esc(e['name'])}</b> ({fmt_event_when(e)})"
    if e.get("note"):
        s += f"\n{esc(e['note'])}"
    s += f"\n<i>{esc(e['caution'])}</i>"
    s += "\nSmart traders trade smaller, protect positions (hedge), or simply wait until it's over."
    if e.get("source") == "news":
        s += "\n(Date spotted in the news; double-check it.)"
    return s


def send_alerts(data, state, new_ids, t_ist):
    sent = set(state.get("alerted", []))
    link = f"\n\n<a href=\"{DASHBOARD_URL}\">Open dashboard</a>" if DASHBOARD_URL else ""
    today = t_ist.date().isoformat()
    hm = t_ist.hour * 60 + t_ist.minute
    weekday = t_ist.weekday() < 5
    status = data["market_status"]

    # 1. Instant alerts for new high-impact news
    fresh = [n for n in data["news"] if n["impact"] == "high" and n["id"] in new_ids and n["id"] not in sent]
    if fresh and state.get("initialised"):
        lines = ["⚠️ <b>High-impact news for Indian markets</b>"]
        for n in fresh[:6]:
            lines.append(f"\n{arrow(n['direction'])} {esc(n['title'])}\n<i>{esc(n.get('why',''))}</i>")
        if tg_send("\n".join(lines) + link):
            sent.update(n["id"] for n in fresh)
    else:
        sent.update(n["id"] for n in fresh)  # first run: don't flood

    # 2. Event cautions: 3 days before, the day before, and the day itself (high-impact only)
    if 8 * 60 <= hm <= 21 * 60:
        for e in data.get("events", []):
            if e.get("impact") != "high":
                continue
            lead = {3: "Coming up in 3 days", 1: "Tomorrow", 0: "Today"}.get(e["days"])
            if lead is None:
                continue
            key = f"ev:{e['id']}:{e['days']}"
            if key in sent:
                continue
            if tg_send(caution_text(e, lead) + link):
                sent.add(key)

    # 3. Level-break alerts during market hours (Nifty)
    if status == "open" and state.get("initialised"):
        nifty = data["indices"].get("nifty") or {}
        opt = (data.get("options") or {}).get("nifty") or {}
        px = opt.get("spot") or nifty.get("price")
        prev = (state.get("last_px") or {}).get("nifty")
        levels = []
        lv = nifty.get("levels") or {}
        for k in ("R1", "S1", "R2", "S2"):
            if lv.get(k):
                levels.append((k, lv[k]))
        if opt.get("resistance"):
            levels.append(("biggest call OI strike", opt["resistance"][0]["k"]))
        if opt.get("support"):
            levels.append(("biggest put OI strike", opt["support"][0]["k"]))
        if px and prev and prev.get("d") == today:
            p0 = prev["px"]
            for name, L in levels:
                up = p0 < L <= px
                dn = p0 > L >= px
                if not (up or dn):
                    continue
                key = f"lvl:{today}:{name}:{round(L)}:{'up' if up else 'dn'}"
                if key in sent:
                    continue
                msg = (f"{'📈' if up else '📉'} <b>Nifty crossed {'above' if up else 'below'} {name} {L:,.0f}</b>\n"
                       f"Now {px:,.0f}.")
                if tg_send(msg + link):
                    sent.add(key)
        if px:
            state.setdefault("last_px", {})["nifty"] = {"d": today, "px": px}

    # 3b. Your sold strikes (from the MY_STRIKES secret): warn when price gets close or crosses
    if status == "open" and MY_STRIKES:
        for pos in fno.parse_my_strikes(MY_STRIKES):
            o = (data.get("options") or {}).get(pos["idx"]) or {}
            spot = o.get("spot") or (data["indices"].get(pos["idx"]) or {}).get("price")
            if not spot:
                continue
            st = fno.strike_status(spot, pos["k"], pos["side"])
            if st == "safe":
                continue
            key = f"pos:{today}:{pos['idx']}:{pos['k']}:{pos['side']}:{st}"
            if key in sent:
                continue
            label = f"{'Bank Nifty' if pos['idx'] == 'banknifty' else 'Nifty'} {pos['k']:,.0f} {pos['side'].upper()}"
            dist = abs(pos["k"] - spot)
            if st == "breached":
                msg = f"🚨 <b>Your sold {label} is now in the money</b>\nSpot {spot:,.0f}. Review your stop-loss or hedge."
            else:
                msg = f"⚠️ <b>Price is near your sold {label}</b>\nSpot {spot:,.0f}, only {dist:,.0f} points away."
            if tg_send(msg + link):
                sent.add(key)

    # 4. Morning brief (8:00-9:14 IST, once a day)
    if weekday and 8 * 60 <= hm < 9 * 60 + 15 and state.get("morning_sent") != today:
        parts = ["☀️ <b>Pre-market brief</b>"]
        g = data.get("gift_nifty")
        if g:
            parts.append(f"GIFT Nifty ~{g['level']:,.0f}, a gap of {g['gap']:+,.0f} pts ({g['gap_pct']:+.2f}%) vs Nifty's close (from {esc(g['source'])}).")
        if data.get("brief"):
            parts.append(esc(data["brief"]))
        parts += [index_line(ix) for ix in data["indices"].values()]
        o = (data.get("options") or {}).get("nifty")
        if o and o.get("resistance") and o.get("support"):
            parts.append(f"Options: ceiling {o['resistance'][0]['k']:,.0f} CE, floor {o['support'][0]['k']:,.0f} PE, PCR {o.get('pcr')}, max pain {o['max_pain']:,.0f}")
        soon = [e for e in data.get("events", []) if e["days"] <= 7 and e.get("impact") == "high"]
        if soon:
            parts.append("⏳ Coming up: " + "; ".join(f"{esc(e['name'])} {fmt_event_when(e)}" for e in soon))
        drv = ", ".join(f"{d['name']} {d['change_pct']:+.1f}%" for d in data["drivers"] if d.get("change_pct") is not None)
        if drv:
            parts.append("Global: " + drv)
        if tg_send("\n\n".join(parts) + link):
            state["morning_sent"] = today

    # 5. Evening wrap (after 18:30 IST, once FII/DII data is usually out)
    if weekday and hm >= 18 * 60 + 30 and state.get("evening_sent") != today:
        parts = ["🌙 <b>Evening wrap</b>"]
        if data.get("brief"):
            parts.append(esc(data["brief"]))
        parts += [index_line(ix) for ix in data["indices"].values()]
        ch = data["fii_dii"]["cash_history"]
        if ch:
            c = ch[-1]
            parts.append(f"FII cash {c['fii_net']:+,.0f} cr · DII cash {c['dii_net']:+,.0f} cr ({c['date']})")
        if data["fii_dii"].get("fii_stance"):
            parts.append(esc(data["fii_dii"]["fii_stance"]))
        if tg_send("\n\n".join(parts) + link):
            state["evening_sent"] = today

    state["alerted"] = list(sent)[-800:]


# ---------------------------------------------------------------- main

def main():
    t = now_ist()
    errors = []
    state = load_json(STATE_PATH, {})
    prev_data = load_json(DATA_PATH, {})
    status, status_label = market_status(t)

    # News
    raw, errs = fetch_news()
    errors += errs
    cutoff = (t - dt.timedelta(hours=48)).isoformat()
    # Ignore stories older than 48 hours (some feeds carry old items); they'd be dropped anyway
    raw = [it for it in raw if not it.get("published") or it["published"] >= cutoff]
    rated = state.get("rated", {})
    if state.get("rating_rules") != 2:
        rated = {}  # stricter rating rules: re-rate current stories once
        state["rating_rules"] = 2
    new_items = [it for it in raw if it["id"] not in rated]
    retry = [it for it in raw if ANTHROPIC_KEY and it["id"] in rated
             and rated[it["id"]].get("rated_by") == "keywords" and rated[it["id"]].get("tries", 0) < 2]
    ratings = classify_news(new_items + retry, errors)
    for it in new_items:
        rated[it["id"]] = {**it, **ratings.get(it["id"], {}), "first_seen": t.isoformat(), "tries": 1}
    for it in retry:
        old = rated[it["id"]]
        rated[it["id"]] = {**old, **ratings.get(it["id"], {}), "tries": old.get("tries", 0) + 1}
    # keep 48h
    rated = {k: v for k, v in rated.items() if (v.get("published") or v.get("first_seen") or "") >= cutoff}
    order = {"high": 0, "medium": 1, "low": 2, "none": 3}
    news = sorted(rated.values(), key=lambda n: (order.get(n.get("impact"), 3),
                                                  -(dt.datetime.fromisoformat(n.get("published") or n["first_seen"]).timestamp())))
    news = [n for n in news if n.get("impact") != "none"][:120]
    state["rated"] = rated
    try:
        fno.remember_auto_events(state, [rated[it["id"]] for it in new_items if it["id"] in rated], t)
    except Exception as ex:
        errors.append(f"Events from news: {ex}")

    # Indices
    indices = {}
    for key, (sym, name) in INDICES.items():
        try:
            indices[key] = analyse_index(sym, name, t)
        except Exception as ex:
            errors.append(f"Index {name}: {ex}")
            if prev_data.get("indices", {}).get(key):
                indices[key] = {**prev_data["indices"][key], "stale": True}

    intra = {}
    for key, (sym, name) in INDICES.items():
        ix = indices.get(key) or {}
        try:
            intra[key] = intraday(sym, name, ix.get("price"), ix.get("atr"), t)
        except Exception as ex:
            errors.append(f"Intraday {name}: {ex}")

    drivers = fetch_drivers(errors)
    try:
        vix = fno.vix_context(history)
    except Exception as ex:
        errors.append(f"VIX context: {ex}")
        vix = None

    s = nse_session()

    # Options, futures buildup, lot sizes (market data from NSE)
    try:
        options = fno.fetch_options(s, t, state, errors)
    except Exception as ex:
        errors.append(f"Options: {ex}")
        options = {}
    try:
        buildup = fno.fetch_buildup(s, errors, t)
    except Exception as ex:
        errors.append(f"Futures buildup: {ex}")
        buildup = []
    if buildup:
        state["buildup_last"] = buildup
    else:
        buildup = state.get("buildup_last", [])
    lots = fno.fetch_lot_sizes(s, state, errors)


    # GIFT Nifty (read from pre-market news)
    nclose = (indices.get("nifty") or {}).get("candle", {}).get("close")
    try:
        gift = fno.gift_nifty_from_news(raw, nclose, t) if status != "open" else None
    except Exception as ex:
        errors.append(f"GIFT Nifty: {ex}")
        gift = None

    # Events and cautions
    try:
        events = fno.finalise_events(fno.add_expiry_events(fno.load_events(ROOT, state, t), options), t)
    except Exception as ex:
        errors.append(f"Events: {ex}")
        events = []

    # FII / DII
    cash_hist = state.get("cash_history", [])
    oi = None
    try:
        cash = fetch_fii_dii_cash(s)
        entry = {"date": cash.get("date"),
                 "fii_buy": cash["fii"]["buy"], "fii_sell": cash["fii"]["sell"], "fii_net": cash["fii"]["net"],
                 "dii_buy": cash.get("dii", {}).get("buy"), "dii_sell": cash.get("dii", {}).get("sell"),
                 "dii_net": cash.get("dii", {}).get("net")}
        cash_hist = [c for c in cash_hist if c.get("date") != entry["date"]] + [entry]

        def dkey(c):
            try:
                return dt.datetime.strptime(c["date"], "%d-%b-%Y")
            except Exception:
                return dt.datetime.min
        cash_hist = sorted(cash_hist, key=dkey)[-60:]
        state["cash_history"] = cash_hist
    except Exception as ex:
        errors.append(f"NSE FII/DII cash: {ex}")
    try:
        oi = fetch_participant_oi(s, t)
        state["participant_oi"] = oi
    except Exception as ex:
        errors.append(f"NSE participant OI: {ex}")
        oi = state.get("participant_oi")

    # Month-to-date sums
    mtd = {"fii": 0.0, "dii": 0.0, "days": 0}
    for c in cash_hist:
        try:
            d = dt.datetime.strptime(c["date"], "%d-%b-%Y")
            if d.year == t.year and d.month == t.month:
                mtd["fii"] += c["fii_net"] or 0
                mtd["dii"] += c["dii_net"] or 0
                mtd["days"] += 1
        except Exception:
            pass

    data = {
        "updated_at": t.isoformat(),
        "market_status": status, "market_status_label": status_label,
        "indices": indices,
        "drivers": drivers,
        "fii_dii": {
            "cash_history": cash_hist[-15:],
            "mtd": mtd,
            "participant_oi": oi,
            "fii_stance": read_fii_stance(oi),
            "note": ("Big investors don't publish how much cash they're holding. Their daily buying and selling, "
                     "plus their futures bets, are the best public clues to what they're thinking."),
        },
        "news": news,
        "options": options,
        "intraday": intra,
        "buildup": buildup,
        "lot_sizes": lots,
        "vix": vix,
        "gift_nifty": gift,
        "events": events,
        "brief": None,
        "errors": errors,
        "ai_enabled": bool(ANTHROPIC_KEY),
        "alerts_enabled": bool((TG_TOKEN and TG_CHAT) or PUSH_CONFIG),
        "push_enabled": bool(PUSH_CONFIG),
        "telegram_enabled": bool(TG_TOKEN and TG_CHAT),
    }

    try:
        track.update_live(state, data, t)
    except Exception as ex:
        errors.append(f"Track record: {ex}")
    data["track"] = track.summary(state)

    # Brief: refresh at most every 2 hours, or when new high-impact news arrives
    last_brief_at = state.get("brief_at")
    new_ids = {it["id"] for it in new_items}
    has_new_high = any(n["id"] in new_ids and n["impact"] == "high" for n in news)
    stale = (not last_brief_at) or (t - dt.datetime.fromisoformat(last_brief_at)).total_seconds() > 7200
    if stale or has_new_high:
        b = make_brief(data, errors)
        if b:
            state["brief"], state["brief_at"] = b, t.isoformat()
    data["brief"] = state.get("brief")
    data["brief_at"] = state.get("brief_at")

    try:
        send_alerts(data, state, new_ids, t)
    except Exception as ex:
        errors.append(f"Telegram alerts: {ex}")
    state["initialised"] = True
    errors += PUSH_ERRORS

    save_json(DATA_PATH, data)
    save_json(STATE_PATH, state)
    print(f"Updated {t.isoformat()} | news {len(news)} ({len(new_items)} new) | errors: {len(errors)}")
    for e in errors:
        print("  -", e)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise
