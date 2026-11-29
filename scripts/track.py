"""
Track record: how often the app's calls turn out right.

  1. Backtest of the daily "next day" call over the past year (available from day one).
  2. Live log of every call the app makes from now on, scored once the result is known:
       - daily next-day call (Nifty, Bank Nifty)
       - intraday call made around 10:30 IST, scored at the close
       - "who has the edge" verdict made around 10:30 IST, scored by how much the market moved that day
"""

import datetime as dt


def daily_call(c, p, pattern_fn):
    """Same scoring as the live daily read. c = candle row, p = previous row (with ema20/ema50/rsi)."""
    cl, e20, e50 = c["Close"], c["ema20"], c["ema50"]
    trend = "bullish" if cl > e20 > e50 else "bearish" if cl < e20 < e50 else "sideways"
    _, _, lean = pattern_fn(c, p, trend)
    score = {"bullish": 1.5, "bearish": -1.5, "sideways": 0}[trend] + lean
    rng = max(c["High"] - c["Low"], 1e-9)
    loc = (cl - c["Low"]) / rng
    if loc > 0.75:
        score += 1
    elif loc < 0.25:
        score -= 1
    if c["rsi"] > 70:
        score -= 0.75
    elif c["rsi"] < 30:
        score += 0.75
    bias = "bullish" if score >= 2 else "bearish" if score <= -2 else "neutral"
    P = (c["High"] + c["Low"] + cl) / 3
    return {"bias": bias, "score": score, "strong": abs(score) >= 3,
            "R1": 2 * P - c["Low"], "S1": 2 * P - c["High"]}


def judge_daily(call, close_then, next_close):
    if call["bias"] == "bullish":
        return next_close > close_then
    if call["bias"] == "bearish":
        return next_close < close_then
    return call["S1"] <= next_close <= call["R1"]


def backtest_daily(df, pattern_fn, days=250):
    """df: completed daily candles with ema20/ema50/rsi columns."""
    stats = {k: {"calls": 0, "right": 0} for k in ("bullish", "bearish", "neutral", "strong")}
    ups = total = 0
    start = max(60, len(df) - days - 1)
    for i in range(start, len(df) - 1):
        c, p, n = df.iloc[i], df.iloc[i - 1], df.iloc[i + 1]
        call = daily_call(c, p, pattern_fn)
        ok = judge_daily(call, c["Close"], n["Close"])
        stats[call["bias"]]["calls"] += 1
        stats[call["bias"]]["right"] += int(ok)
        if call["strong"] and call["bias"] != "neutral":
            stats["strong"]["calls"] += 1
            stats["strong"]["right"] += int(ok)
        total += 1
        ups += int(n["Close"] > c["Close"])
    for v in stats.values():
        v["pct"] = round(v["right"] / v["calls"] * 100) if v["calls"] else None
    dir_calls = stats["bullish"]["calls"] + stats["bearish"]["calls"]
    dir_right = stats["bullish"]["right"] + stats["bearish"]["right"]
    return {
        "days": total,
        "from": df.index[start].strftime("%Y-%m-%d"), "to": df.index[len(df) - 1].strftime("%Y-%m-%d"),
        "up_days_pct": round(ups / total * 100) if total else None,
        "direction_calls": dir_calls,
        "direction_pct": round(dir_right / dir_calls * 100) if dir_calls else None,
        "by_bias": stats,
    }


# ---------------------------------------------------------------- live edge verdict (same rules as the page)

def edge_call(opt, ix, intra, vix, events, market_open):
    if not opt:
        return None
    buy = sell = 0
    iv, hv = opt.get("atm_iv"), ix.get("hv20")
    if iv and hv:
        r = iv / hv
        sell += r >= 1.15
        buy += r <= 0.9
    hs = [x for x in (opt.get("pcr_today") or []) if x.get("straddle")]
    if len(hs) >= 2:
        ch = (hs[-1]["straddle"] - hs[0]["straddle"]) / hs[0]["straddle"] * 100
        sell += ch <= -5
        buy += ch >= 5
    if intra and market_open:
        sell += intra.get("bias") == "sideways"
        buy += abs(intra.get("score", 0)) >= 3
    elif ix.get("next"):
        sell += ix["next"].get("bias") == "neutral"
        buy += ix["next"].get("strength") == "moderate"
    if vix and vix.get("percentile_1y") is not None:
        sell += vix["percentile_1y"] >= 70
        buy += vix["percentile_1y"] <= 25
    if opt.get("days_to_expiry") is not None and opt["days_to_expiry"] <= 1:
        sell += 1
    if sell - buy >= 2:
        return "sellers"
    if buy - sell >= 2:
        return "buyers"
    return "none"


# ---------------------------------------------------------------- live log

def _candle_on(ix, date_iso):
    for c in ix.get("candles") or []:
        if c["d"] == date_iso:
            return c
    return None


def _candle_after(ix, date_iso):
    for c in ix.get("candles") or []:
        if c["d"] > date_iso:
            return c
    return None


def update_live(state, data, t_ist):
    log = state.setdefault("track_log", [])
    have = {x["id"] for x in log}
    today = t_ist.date().isoformat()
    hm = t_ist.hour * 60 + t_ist.minute
    market_open = data["market_status"] == "open"

    for key, ix in (data.get("indices") or {}).items():
        if not ix or ix.get("stale"):
            continue
        # daily call: one per completed candle
        cd = ix["candle"]["date"]
        cid = f"daily:{key}:{cd}"
        if cid not in have:
            n = ix["next"]
            log.append({"id": cid, "type": "daily", "idx": key, "made_on": cd, "bias": n["bias"],
                        "strong": n.get("strength") == "moderate", "close": ix["candle"]["close"],
                        "S1": ix["levels"]["S1"], "R1": ix["levels"]["R1"], "result": None})
            have.add(cid)

        # intraday + edge calls once a day, first run after 10:30 IST
        intra = (data.get("intraday") or {}).get(key)
        if market_open and hm >= 10 * 60 + 30 and intra and intra.get("session") == today:
            iid = f"intraday:{key}:{today}"
            if iid not in have:
                log.append({"id": iid, "type": "intraday", "idx": key, "made_on": today, "time": intra["last_bar"],
                            "bias": intra["bias"], "price": intra["price"], "atr": ix.get("atr"), "result": None})
                have.add(iid)
            eid = f"edge:{key}:{today}"
            if eid not in have:
                v = edge_call((data.get("options") or {}).get(key), ix, intra, data.get("vix"), data.get("events"), True)
                if v:
                    log.append({"id": eid, "type": "edge", "idx": key, "made_on": today, "verdict": v,
                                "atr": ix.get("atr"), "result": None})
                    have.add(eid)

    # score anything whose result is now known
    for x in log:
        if x.get("result") is not None:
            continue
        ix = (data.get("indices") or {}).get(x["idx"]) or {}
        if x["type"] == "daily":
            nxt = _candle_after(ix, x["made_on"])
            if nxt:
                ok = judge_daily(x, x["close"], nxt["c"])
                x.update(result=bool(ok), outcome_close=nxt["c"], outcome_date=nxt["d"])
        elif x["type"] == "intraday":
            c = _candle_on(ix, x["made_on"])
            if c:
                move = c["c"] - x["price"]
                if x["bias"] == "bullish":
                    ok = move > 0
                elif x["bias"] == "bearish":
                    ok = move < 0
                else:
                    ok = abs(move) <= 0.3 * (x.get("atr") or abs(move) + 1)
                x.update(result=bool(ok), outcome_close=c["c"])
        elif x["type"] == "edge":
            c = _candle_on(ix, x["made_on"])
            if c and x.get("atr"):
                rng = c["h"] - c["l"]
                ratio = rng / x["atr"]
                day = "quiet" if ratio < 0.85 else "big" if ratio > 1.15 else "normal"
                if x["verdict"] == "sellers":
                    ok = day == "quiet"
                elif x["verdict"] == "buyers":
                    ok = day == "big"
                else:
                    ok = None  # "no clear edge" isn't a call
                x.update(result=ok if ok is not None else "skip", day_type=day, range=round(rng),
                         range_pct=round(ratio * 100))
    state["track_log"] = log[-600:]


def summary(state):
    log = state.get("track_log", [])
    out = {}
    for typ in ("daily", "intraday", "edge"):
        rows = [x for x in log if x["type"] == typ and x.get("result") in (True, False)]
        s = {"calls": len(rows), "right": sum(1 for x in rows if x["result"] is True)}
        s["pct"] = round(s["right"] / s["calls"] * 100) if s["calls"] else None
        recent = rows[-20:]
        s["last20_pct"] = round(sum(1 for x in recent if x["result"]) / len(recent) * 100) if recent else None
        out[typ] = s
    out["recent"] = [x for x in log if x.get("result") is not None][-40:][::-1]
    out["pending"] = [x for x in log if x.get("result") is None][-6:]
    return out
