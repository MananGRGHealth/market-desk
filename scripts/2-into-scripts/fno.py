"""
F&O helpers for Market Desk:
  option chain OI (support/resistance, PCR, max pain, straddle expected move),
  futures OI buildup, lot sizes, GIFT Nifty from news, events calendar and cautions.
"""

import datetime as dt
import io
import math
import json
import os
import re
import time

import pandas as pd

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

BUILDUP_SYMBOLS = [
    ("NIFTY", "Nifty fut", True), ("BANKNIFTY", "Bank Nifty fut", True),
    ("RELIANCE", "Reliance", False), ("HDFCBANK", "HDFC Bank", False), ("ICICIBANK", "ICICI Bank", False),
    ("INFY", "Infosys", False), ("TCS", "TCS", False), ("SBIN", "SBI", False),
    ("BHARTIARTL", "Bharti Airtel", False), ("LT", "L&T", False), ("ITC", "ITC", False),
    ("AXISBANK", "Axis Bank", False), ("KOTAKBANK", "Kotak Bank", False),
]


def f(x):
    try:
        return float(str(x).replace(",", ""))
    except Exception:
        return 0.0


def parse_nse_date(s):
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return dt.datetime.strptime(str(s).strip(), fmt).date()
        except Exception:
            pass
    return None


# ---------------------------------------------------------------- option chain

def _get_json(s, url):
    r = s.get(url, timeout=25)
    r.raise_for_status()
    return r.json()


def fetch_chain_raw(s, symbol):
    """Try NSE's newer option-chain API first, then the older one."""
    errors = []
    try:
        info = _get_json(s, f"https://www.nseindia.com/api/option-chain-contract-info?symbol={symbol}")
        expiries = info.get("expiryDates") or info.get("records", {}).get("expiryDates") or []
        if expiries:
            exp = expiries[0]
            data = _get_json(s, f"https://www.nseindia.com/api/option-chain-v3?type=Indices&symbol={symbol}&expiry={exp}")
            if data.get("records", {}).get("data"):
                return data, exp, expiries
    except Exception as ex:
        errors.append(f"v3: {ex}")
    try:
        data = _get_json(s, f"https://www.nseindia.com/api/option-chain-indices?symbol={symbol}")
        expiries = data["records"]["expiryDates"]
        return data, expiries[0], expiries
    except Exception as ex:
        errors.append(f"legacy: {ex}")
    raise ValueError("; ".join(errors))


def analyse_chain(data, expiry, expiries, t_ist):
    rec = data["records"]
    spot = f(rec.get("underlyingValue"))
    rows = []
    for d in rec["data"]:
        rexp = d.get("expiryDate") or d.get("expiryDates")
        if rexp and rexp != expiry:
            continue
        k = f(d.get("strikePrice"))
        ce, pe = d.get("CE") or {}, d.get("PE") or {}
        rows.append({
            "k": k,
            "ce_oi": f(ce.get("openInterest")), "ce_chg": f(ce.get("changeinOpenInterest")),
            "ce_ltp": f(ce.get("lastPrice")), "ce_iv": f(ce.get("impliedVolatility")),
            "pe_oi": f(pe.get("openInterest")), "pe_chg": f(pe.get("changeinOpenInterest")),
            "pe_ltp": f(pe.get("lastPrice")), "pe_iv": f(pe.get("impliedVolatility")),
        })
    if not rows:
        raise ValueError("empty option chain")
    df = pd.DataFrame(rows).groupby("k", as_index=False).sum().sort_values("k").reset_index(drop=True)
    if not spot:
        spot = float(df.loc[(df["ce_ltp"] - df["pe_ltp"]).abs().idxmin(), "k"])

    atm_i = int((df["k"] - spot).abs().idxmin())
    atm = df.loc[atm_i]
    straddle = atm["ce_ltp"] + atm["pe_ltp"]
    ivs = [v for v in (atm["ce_iv"], atm["pe_iv"]) if v > 0]
    atm_iv = sum(ivs) / len(ivs) if ivs else None

    total_ce, total_pe = df["ce_oi"].sum(), df["pe_oi"].sum()
    pcr = total_pe / total_ce if total_ce else None
    chg_pcr = (df["pe_chg"].sum() / df["ce_chg"].sum()) if df["ce_chg"].sum() > 0 else None

    # Max pain: strike where option buyers lose the most
    ks = df["k"].values
    pain = []
    for K in ks:
        p = ((K - df["k"]).clip(lower=0) * df["ce_oi"]).sum() + ((df["k"] - K).clip(lower=0) * df["pe_oi"]).sum()
        pain.append(p)
    max_pain = float(ks[int(pd.Series(pain).idxmin())])

    def top(col, n=3, above=None):
        d = df
        if above is True:
            d = df[df["k"] >= spot]
        elif above is False:
            d = df[df["k"] <= spot]
        d = d.nlargest(n, col)
        return [{"k": float(r["k"]), "v": float(r[col])} for _, r in d.iterrows()]

    res = top("ce_oi", 3, above=True) or top("ce_oi", 3)
    sup = top("pe_oi", 3, above=False) or top("pe_oi", 3)

    exp_d = parse_nse_date(expiry)
    dte = (exp_d - t_ist.date()).days if exp_d else None

    lo, hi = max(0, atm_i - 10), min(len(df), atm_i + 11)
    ladder = [{"k": float(r["k"]), "ce": float(r["ce_oi"]), "pe": float(r["pe_oi"]),
               "ce_chg": float(r["ce_chg"]), "pe_chg": float(r["pe_chg"]),
               "ce_ltp": float(r["ce_ltp"]), "pe_ltp": float(r["pe_ltp"])} for _, r in df.iloc[lo:hi].iterrows()]

    # Seller view: estimated chance each OTM strike expires worthless, from option-implied volatility
    seller = {"ce": [], "pe": []}
    T = max(dte if dte is not None else 3, 0.3) / 365.0
    base_iv = (atm_iv or 14.0) / 100.0
    for _, r in df.iterrows():
        k = float(r["k"])
        for side in ("ce", "pe"):
            otm = k > spot if side == "ce" else k < spot
            ltp = float(r[f"{side}_ltp"])
            if not otm or ltp <= 0:
                continue
            iv = float(r[f"{side}_iv"]) / 100.0 if r[f"{side}_iv"] > 0 else base_iv
            z = math.log(k / spot) / (iv * math.sqrt(T)) + 0.5 * iv * math.sqrt(T)
            p_below = 0.5 * (1 + math.erf(z / math.sqrt(2)))
            p_otm = p_below if side == "ce" else 1 - p_below
            seller[side].append({"k": k, "ltp": round(ltp, 2), "p_otm": round(p_otm * 100, 1),
                                 "oi": float(r[f"{side}_oi"]), "dist": round(abs(k - spot), 0)})
    picks = {}
    for side in ("ce", "pe"):
        rows_ = sorted(seller[side], key=lambda x: x["dist"])
        out_ = []
        for target in (80, 85, 90):
            c = next((x for x in rows_ if x["p_otm"] >= target), None)
            if c and c not in out_:
                out_.append(dict(c, target=target))
        picks[side] = out_

    # Plain-English read
    reads = []
    if res and sup:
        reads.append(f"Call writers are defending {res[0]['k']:,.0f} (ceiling) and put writers {sup[0]['k']:,.0f} (floor).")
    if pcr is not None:
        if pcr >= 1.3:
            reads.append(f"PCR {pcr:.2f} is high: put writing dominates, a supportive tilt, though very high PCR can mean the market is stretched.")
        elif pcr >= 1.0:
            reads.append(f"PCR {pcr:.2f}: puts slightly outweigh calls, mildly supportive.")
        elif pcr >= 0.7:
            reads.append(f"PCR {pcr:.2f}: calls outweigh puts, a cautious tilt.")
        else:
            reads.append(f"PCR {pcr:.2f} is low: heavy call writing, a bearish tilt, though extreme lows can precede short covering.")
    if straddle:
        reads.append(f"The ATM straddle costs {straddle:,.0f}, so options price in roughly {spot - straddle:,.0f} to {spot + straddle:,.0f} by expiry.")
    big_ce = df.nlargest(1, "ce_chg").iloc[0]
    big_pe = df.nlargest(1, "pe_chg").iloc[0]
    if big_ce["ce_chg"] > 0 or big_pe["pe_chg"] > 0:
        reads.append(f"Today's biggest additions: {big_ce['k']:,.0f} CE (+{big_ce['ce_chg']:,.0f}) and {big_pe['k']:,.0f} PE (+{big_pe['pe_chg']:,.0f}).")

    return {
        "spot": round(spot, 2), "expiry": expiry, "expiry_date": exp_d.isoformat() if exp_d else None,
        "days_to_expiry": dte, "expiries": expiries[:6],
        "atm": float(atm["k"]), "straddle": round(float(straddle), 2),
        "expected_range": [round(spot - straddle, 0), round(spot + straddle, 0)],
        "atm_iv": round(atm_iv, 2) if atm_iv else None,
        "pcr": round(pcr, 2) if pcr else None, "chg_pcr": round(chg_pcr, 2) if chg_pcr else None,
        "max_pain": max_pain, "resistance": res, "support": sup,
        "ladder": ladder, "read": reads, "seller_strikes": picks,
        "as_of": t_ist.isoformat(),
    }


def fetch_options(s, t_ist, state, errors):
    out = {}
    hist = state.setdefault("pcr_hist", {})
    today = t_ist.date().isoformat()
    for sym, key in (("NIFTY", "nifty"), ("BANKNIFTY", "banknifty")):
        try:
            data, exp, exps = fetch_chain_raw(s, sym)
            a = analyse_chain(data, exp, exps, t_ist)
            h = [x for x in hist.get(key, []) if x.get("d") == today]
            if a["pcr"] is not None:
                h.append({"d": today, "t": t_ist.strftime("%H:%M"), "pcr": a["pcr"], "spot": a["spot"],
                          "straddle": a["straddle"], "atm": a["atm"]})
            hist[key] = h[-40:]
            a["pcr_today"] = hist[key]
            out[key] = a
            time.sleep(1)
        except Exception as ex:
            errors.append(f"NSE option chain {sym}: {ex}")
            prev = state.get("options_last", {}).get(key)
            if prev:
                out[key] = {**prev, "stale": True}
    if out:
        state["options_last"] = {k: {kk: vv for kk, vv in v.items() if kk != "stale"} for k, v in out.items()}
    return out


# ---------------------------------------------------------------- futures OI buildup

def classify_buildup(price_chg, oi_chg):
    if price_chg is None or oi_chg is None:
        return None
    if price_chg >= 0 and oi_chg >= 0:
        return "Long buildup"
    if price_chg < 0 and oi_chg >= 0:
        return "Short buildup"
    if price_chg >= 0 and oi_chg < 0:
        return "Short covering"
    return "Long unwinding"


BUILDUP_MEANING = {
    "Long buildup": "Price up and new bets added. Fresh buyers are coming in. Good sign.",
    "Short buildup": "Price down and new bets added. Fresh sellers are coming in. Bad sign.",
    "Short covering": "Price up but bets closing. Sellers are running away, not new buyers coming. The rise may not last.",
    "Long unwinding": "Price down but bets closing. Buyers are leaving, not new sellers coming. The fall may not last.",
}


def _col(df, *names):
    low = {c.lower().replace(" ", ""): c for c in df.columns}
    for n in names:
        c = low.get(n.lower().replace(" ", ""))
        if c:
            return c
    raise KeyError(names[0])


def fetch_buildup(s, errors, t_ist=None):
    """End-of-day futures OI buildup from NSE's official F&O bhavcopy (latest trading day)."""
    import zipfile
    d = (t_ist or dt.datetime.now(IST)).date()
    raw, day = None, None
    for _ in range(10):
        if d.weekday() < 5:
            url = f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d.strftime('%Y%m%d')}_F_0000.csv.zip"
            try:
                r = s.get(url, timeout=30)
                if r.status_code == 200 and r.content[:2] == b"PK":
                    raw, day = r.content, d
                    break
            except Exception:
                pass
        d -= dt.timedelta(days=1)
    if raw is None:
        errors.append("NSE futures buildup: bhavcopy not found for the last 10 days")
        return []
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
            df = pd.read_csv(z.open(name))
        df.columns = [str(c).strip() for c in df.columns]
        c_typ = _col(df, "FinInstrmTp")
        c_sym = _col(df, "TckrSymb")
        c_exp = _col(df, "XpryDt", "FininstrmActlXpryDt")
        c_cls = _col(df, "ClsPric", "SttlmPric")
        c_prv = _col(df, "PrvsClsgPric")
        c_oi = _col(df, "OpnIntrst")
        c_doi = _col(df, "ChngInOpnIntrst")
        fut = df[df[c_typ].astype(str).str.strip().str.upper().isin(["IDF", "STF"])].copy()
        fut[c_sym] = fut[c_sym].astype(str).str.strip().str.upper()
        fut["_exp"] = pd.to_datetime(fut[c_exp], errors="coerce")
    except Exception as ex:
        errors.append(f"NSE futures buildup: couldn't read bhavcopy ({ex})")
        return []
    out = []
    for sym, name, is_index in BUILDUP_SYMBOLS:
        rows = fut[fut[c_sym] == sym].dropna(subset=["_exp"]).sort_values("_exp")
        if rows.empty:
            continue
        r = rows.iloc[0]
        cls, prv, oi, doi = f(r[c_cls]), f(r[c_prv]), f(r[c_oi]), f(r[c_doi])
        pchg = (cls - prv) / prv * 100 if prv else 0.0
        base = oi - doi
        oi_pchg = doi / base * 100 if base else 0.0
        tag = classify_buildup(pchg, doi)
        out.append({"symbol": sym, "name": name, "index": is_index, "ltp": cls,
                    "pchg": round(pchg, 2), "oi_pchg": round(oi_pchg, 2),
                    "expiry": r["_exp"].date().isoformat(), "tag": tag,
                    "meaning": BUILDUP_MEANING.get(tag, ""), "as_of": day.isoformat()})
    if not out:
        errors.append("NSE futures buildup: no matching futures in bhavcopy")
    return out


# ---------------------------------------------------------------- lot sizes

def fetch_lot_sizes(s, state, errors):
    try:
        r = s.get("https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv", timeout=25)
        r.raise_for_status()
        df = pd.read_csv(io.BytesIO(r.content))
        df.columns = [str(c).strip() for c in df.columns]
        sym_col = next(c for c in df.columns if c.upper() == "SYMBOL")
        out = {}
        for want in ("NIFTY", "BANKNIFTY"):
            row = df[df[sym_col].astype(str).str.strip().str.upper() == want]
            if row.empty:
                continue
            for c in df.columns[2:]:
                v = f(row.iloc[0][c])
                if v > 0:
                    out[want.lower()] = int(v)
                    break
        if out:
            state["lot_sizes"] = out
        return out
    except Exception as ex:
        errors.append(f"NSE lot sizes: {ex}")
        return state.get("lot_sizes", {})


# ---------------------------------------------------------------- VIX context

def vix_context(history_fn):
    df = history_fn("^INDIAVIX", period="1y")
    c = df["Close"]
    now = float(c.iloc[-1])
    pctile = float((c < now).mean() * 100)
    if pctile >= 70:
        read = "Fear is high compared with the past year. Options are expensive: good money for sellers, but swings are bigger. Buyers pay a lot."
    elif pctile <= 25:
        read = "Fear is low compared with the past year. Options are cheap: good for buyers, but sellers earn less and a sudden shock can hurt them."
    else:
        read = "Fear is at a normal level for the past year. Options are fairly priced."
    return {"vix": round(now, 2), "percentile_1y": round(pctile), "low_1y": round(float(c.min()), 2),
            "high_1y": round(float(c.max()), 2), "read": read}


# ---------------------------------------------------------------- GIFT Nifty from news

GIFT_RE = re.compile(r"gift\s*nifty[^0-9]{0,60}?(\d{2},?\d{3}(?:\.\d+)?)", re.I)


def gift_nifty_from_news(raw_items, nifty_close, t_ist):
    best = None
    for it in raw_items:
        txt = f"{it.get('title', '')} {it.get('summary', '')}"
        m = GIFT_RE.search(txt)
        if not m:
            continue
        lvl = f(m.group(1))
        if nifty_close and not (0.9 * nifty_close < lvl < 1.1 * nifty_close):
            continue
        pub = it.get("published")
        if pub and dt.datetime.fromisoformat(pub) < t_ist - dt.timedelta(hours=18):
            continue
        if best is None or (pub or "") > (best.get("published") or ""):
            best = {"level": lvl, "source": it.get("source"), "published": pub, "title": it.get("title")}
    if best and nifty_close:
        best["gap"] = round(best["level"] - nifty_close, 0)
        best["gap_pct"] = round((best["level"] - nifty_close) / nifty_close * 100, 2)
    return best


# ---------------------------------------------------------------- events and cautions

CAUTION = {
    "rbi": "Interest rate news can make Bank Nifty and Nifty jump or crash within minutes. Option prices usually rise before it and fall sharply right after (IV crush), which hurts buyers who bought just before.",
    "fed": "This happens at night India time, so the market can open with a big jump or drop (gap). Positions held overnight carry that risk.",
    "expiry": "Expiry day: options lose value very fast (time decay) and price can whip around the big OI strikes.",
    "budget": "Tax and policy surprises can move whole sectors in minutes.",
    "data": "If this number surprises, interest rate expectations and the market can move fast.",
    "other": "A scheduled event that can cause sharp moves.",
}


def load_events(root, state, t_ist):
    path = os.path.join(root, "events.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            manual = json.load(fh)
    except Exception:
        manual = []
    ev = []
    for e in manual:
        e = dict(e)
        e.setdefault("source", "calendar")
        ev.append(e)
    for e in state.get("auto_events", []):
        ev.append(dict(e, source="news"))
    return ev


def add_expiry_events(events, options):
    have = {(e.get("type"), e.get("date"), e.get("name")) for e in events}
    for key, label in (("nifty", "Nifty"), ("banknifty", "Bank Nifty")):
        o = options.get(key) or {}
        for i, exp in enumerate((o.get("expiries") or [])[:2 if key == "nifty" else 1]):
            d = parse_nse_date(exp)
            if not d:
                continue
            name = f"{label} expiry"
            if (("expiry", d.isoformat(), name)) in have:
                continue
            events.append({"date": d.isoformat(), "time": "15:30", "name": name, "type": "expiry",
                           "impact": "medium", "source": "nse", "note": ""})
    return events


def finalise_events(events, t_ist, horizon_days=45):
    today = t_ist.date()
    out, seen = [], set()
    for e in events:
        d = parse_nse_date(e.get("date"))
        if not d:
            continue
        days = (d - today).days
        if days < 0 or days > horizon_days:
            continue
        key = (re.sub(r"[^a-z]", "", str(e.get("name", "")).lower())[:30], d.isoformat())
        if key in seen:
            continue
        seen.add(key)
        typ = e.get("type") or "other"
        out.append({
            "id": f"{key[0]}-{d.isoformat()}",
            "date": d.isoformat(), "time": e.get("time"), "days": days,
            "name": e.get("name"), "type": typ, "impact": e.get("impact", "high"),
            "note": e.get("note", ""), "caution": e.get("caution") or CAUTION.get(typ, CAUTION["other"]),
            "source": e.get("source", "calendar"),
        })
    out.sort(key=lambda e: (e["date"], e.get("time") or ""))
    return out


def remember_auto_events(state, rated_items, t_ist):
    """Events Claude spotted in headlines ('RBI policy on Dec 4' etc.)."""
    cur = state.get("auto_events", [])
    seen = {(re.sub(r"[^a-z]", "", e["name"].lower())[:30], e["date"]) for e in cur}
    today = t_ist.date()
    for it in rated_items:
        ev = it.get("event")
        if not isinstance(ev, dict):
            continue
        d = parse_nse_date(ev.get("date"))
        name = str(ev.get("name", "")).strip()[:80]
        if not d or not name or (d - today).days < 0 or (d - today).days > 60:
            continue
        k = (re.sub(r"[^a-z]", "", name.lower())[:30], d.isoformat())
        if k in seen:
            continue
        seen.add(k)
        cur.append({"date": d.isoformat(), "name": name, "type": ev.get("type", "other"),
                    "impact": "high", "note": f"Spotted in news: {it.get('title', '')[:120]}"})
    state["auto_events"] = [e for e in cur if (parse_nse_date(e["date"]) - today).days >= 0][-40:]


# ---------------------------------------------------------------- your sold strikes (from a hidden secret)

STRIKE_RE = re.compile(r"(BANKNIFTY|NIFTY)\s*(\d{4,6})\s*(CE|PE)", re.I)


def parse_my_strikes(text):
    out = []
    for m in STRIKE_RE.finditer(text or ""):
        out.append({"idx": "banknifty" if m.group(1).upper() == "BANKNIFTY" else "nifty",
                    "k": float(m.group(2)), "side": m.group(3).lower()})
    return out


def strike_status(spot, k, side, warn_pct=0.6):
    """safe / near / breached for a SOLD option."""
    if side == "ce":
        if spot >= k:
            return "breached"
        return "near" if (k - spot) / spot * 100 <= warn_pct else "safe"
    if spot <= k:
        return "breached"
    return "near" if (spot - k) / spot * 100 <= warn_pct else "safe"
