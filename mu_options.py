#!/usr/bin/env python3
"""Daily MU options summary from Cboe's free delayed-quote options chain.

Downloads the full chain, picks the expiry closest to each horizon
(about 1 day, 1 week, 1 month, 6 months, 1 year) and writes a small
dated summary to summary/latest.json, summary/latest.md and
summary/history/YYYY-MM-DD.json.

Standard library only. Usage: python3 mu_options.py [TICKER] [--input file.json]
"""
import json
import math
import os
import re
import sys
import time
import urllib.request
from datetime import date, datetime, timezone, timedelta

URLS = [
    "https://cdn.cboe.com/api/global/delayed_quotes/options/{t}.json",
    "https://cdn-api.cboe.com/api/global/delayed_quotes/options/{t}.json",
]
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.cboe.com/",
    "Origin": "https://www.cboe.com",
}
HORIZONS = [("1 day", 1), ("1 week", 7), ("1 month", 30), ("6 months", 182), ("1 year", 365)]
SYM = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")
OUT = "summary"


def fetch(ticker):
    errors = []
    for url in URLS:
        url = url.format(t=ticker)
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers=HEADERS)
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.load(r), url
            except Exception as e:  # noqa: BLE001
                errors.append(f"{url} try {attempt + 1}: {e}")
                time.sleep(5 * (attempt + 1))
    raise RuntimeError("Could not download the Cboe chain:\n" + "\n".join(errors))


def num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def mid(o):
    b, a = num(o.get("bid")), num(o.get("ask"))
    if b is not None and a is not None and a > 0 and b >= 0 and a >= b:
        return (a + b) / 2
    for k in ("last_trade_price", "theo"):
        v = num(o.get(k))
        if v:
            return v
    return None


def ratio(p, c):
    return round(p / c, 2) if c else None


def parse_day(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


def summarize(raw, ticker):
    data = raw.get("data", raw)
    spot = num(data.get("current_price")) or num(data.get("close"))
    asof_text = data.get("last_trade_time") or raw.get("timestamp")
    trade_day = parse_day(asof_text) or datetime.now(timezone(timedelta(hours=-5))).date()

    rows = []
    for o in data.get("options", []):
        m = SYM.match(str(o.get("option", "")))
        if not m or m.group(1) != ticker:
            continue  # skips adjusted or non-standard contracts
        exp = datetime.strptime(m.group(2), "%y%m%d").date()
        rows.append({
            "exp": exp, "type": m.group(3), "strike": int(m.group(4)) / 1000,
            "vol": num(o.get("volume")) or 0, "oi": num(o.get("open_interest")) or 0,
            "iv": num(o.get("iv")), "mid": mid(o),
        })
    if not rows:
        raise RuntimeError("The Cboe chain had no usable contracts.")

    # Cboe gives option IV as a decimal; guard against a switch to percent.
    ivs = sorted(r["iv"] for r in rows if r["iv"])
    iv_scale = 100.0 if ivs and ivs[len(ivs) // 2] > 5 else 1.0

    by_exp = {}
    for r in rows:
        if r["exp"] >= trade_day:
            by_exp.setdefault(r["exp"], []).append(r)
    expiries = sorted(by_exp)

    def expiry_stats(exp):
        rs = by_exp[exp]
        dte = (exp - trade_day).days
        calls = [r for r in rs if r["type"] == "C"]
        puts = [r for r in rs if r["type"] == "P"]
        cv, pv = sum(r["vol"] for r in calls), sum(r["vol"] for r in puts)
        co, po = sum(r["oi"] for r in calls), sum(r["oi"] for r in puts)
        out = {
            "expiry": exp.isoformat(), "days_to_expiry": dte,
            "call_volume": int(cv), "put_volume": int(pv), "put_call_volume": ratio(pv, cv),
            "call_open_interest": int(co), "put_open_interest": int(po), "put_call_open_interest": ratio(po, co),
        }
        if spot:
            strikes = sorted({r["strike"] for r in calls} & {r["strike"] for r in puts})
            if strikes:
                k = min(strikes, key=lambda s: abs(s - spot))
                c = next(r for r in calls if r["strike"] == k)
                p = next(r for r in puts if r["strike"] == k)
                iv_pair = [x["iv"] / iv_scale for x in (c, p) if x["iv"]]
                atm_iv = sum(iv_pair) / len(iv_pair) if iv_pair else None
                out["atm_strike"] = k
                out["atm_iv_pct"] = round(atm_iv * 100, 1) if atm_iv else None
                if c["mid"] and p["mid"]:
                    straddle = c["mid"] + p["mid"]
                    out["implied_move_straddle"] = round(straddle, 2)
                    out["implied_move_straddle_pct"] = round(straddle / spot * 100, 1)
                if atm_iv and dte > 0:
                    sd = spot * atm_iv * math.sqrt(dte / 365)
                    out["one_sd_move"] = round(sd, 2)
                    out["one_sd_move_pct"] = round(sd / spot * 100, 1)

        def top(lst, key):
            best = max(lst, key=lambda r: r[key], default=None)
            if not best or not best[key]:
                return None
            return {"strike": best["strike"], "volume": int(best["vol"]), "open_interest": int(best["oi"])}

        out["busiest_call_by_volume"] = top(calls, "vol")
        out["busiest_put_by_volume"] = top(puts, "vol")
        out["biggest_call_open_interest"] = top(calls, "oi")
        out["biggest_put_open_interest"] = top(puts, "oi")
        return out

    horizons = []
    for name, target in HORIZONS:
        pool = [e for e in expiries if (e - trade_day).days >= 1] or expiries
        if not pool:
            continue
        exp = min(pool, key=lambda e: (abs((e - trade_day).days - target), e))
        h = expiry_stats(exp)
        h = {"horizon": name, "target_days": target, **h}
        horizons.append(h)

    tc = sum(r["vol"] for r in rows if r["type"] == "C")
    tp = sum(r["vol"] for r in rows if r["type"] == "P")
    toc = sum(r["oi"] for r in rows if r["type"] == "C")
    top_ = sum(r["oi"] for r in rows if r["type"] == "P")
    iv30 = num(data.get("iv30"))
    return {
        "ticker": ticker,
        "trading_day": trade_day.isoformat(),
        "cboe_as_of": asof_text,
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "underlying_price": spot,
        "underlying_change_pct": num(data.get("percent_change")),
        "iv30": iv30,
        "iv30_change": num(data.get("iv30_change")),
        "all_expiries": {
            "contracts": len(rows), "expiries": len(expiries),
            "call_volume": int(tc), "put_volume": int(tp), "put_call_volume": ratio(tp, tc),
            "call_open_interest": int(toc), "put_open_interest": int(top_),
            "put_call_open_interest": ratio(top_, toc),
        },
        "horizons": horizons,
        "notes": "Cboe delayed data. Open interest is as of the prior day's close (OCC updates it each morning). "
                 "Implied move = at-the-money straddle mid price; one_sd_move = price x ATM IV x sqrt(days/365).",
    }


def fmt(v, suffix=""):
    return "n/a" if v is None else f"{v:,}{suffix}" if isinstance(v, int) else f"{v}{suffix}"


def strike_text(t):
    if not t:
        return "n/a"
    return f"${t['strike']:g} ({t['volume']:,} vol, {t['open_interest']:,} OI)"


def to_markdown(s):
    a = s["all_expiries"]
    lines = [
        f"# {s['ticker']} options summary for {s['trading_day']}",
        "",
        f"- Source: Cboe delayed quotes, as of {s['cboe_as_of']} (built {s['generated_utc']})",
        f"- {s['ticker']} price: {fmt(s['underlying_price'])} ({fmt(s['underlying_change_pct'], '%')} on the day)",
        f"- IV30: {fmt(s['iv30'])} (change {fmt(s['iv30_change'])})",
        f"- All expiries: put/call {fmt(a['put_call_volume'])} by volume, {fmt(a['put_call_open_interest'])} by open interest "
        f"({a['call_volume']:,} calls / {a['put_volume']:,} puts traded)",
        "",
    ]
    for h in s["horizons"]:
        lines += [
            f"## {h['horizon']}: {h['expiry']} expiry ({h['days_to_expiry']} days)",
            f"- Put/call: {fmt(h['put_call_volume'])} by volume ({h['call_volume']:,} calls / {h['put_volume']:,} puts), "
            f"{fmt(h['put_call_open_interest'])} by open interest",
            f"- ATM strike {fmt(h.get('atm_strike'))}, ATM IV {fmt(h.get('atm_iv_pct'), '%')}",
            f"- Implied move (straddle): ±${fmt(h.get('implied_move_straddle'))} (±{fmt(h.get('implied_move_straddle_pct'), '%')}); "
            f"1-sd from IV: ±${fmt(h.get('one_sd_move'))} (±{fmt(h.get('one_sd_move_pct'), '%')})",
            f"- Busiest call: {strike_text(h['busiest_call_by_volume'])}; busiest put: {strike_text(h['busiest_put_by_volume'])}",
            f"- Biggest open interest: call {strike_text(h['biggest_call_open_interest'])}; put {strike_text(h['biggest_put_open_interest'])}",
            "",
        ]
    lines.append(f"_{s['notes']}_")
    return "\n".join(lines) + "\n"


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    ticker = (args[0] if args else "MU").upper()
    if "--input" in sys.argv:
        with open(sys.argv[sys.argv.index("--input") + 1]) as f:
            raw, src = json.load(f), "file"
    else:
        raw, src = fetch(ticker)
    s = summarize(raw, ticker)
    s["source_url"] = src
    os.makedirs(os.path.join(OUT, "history"), exist_ok=True)
    body = json.dumps(s, indent=2)
    for path in (os.path.join(OUT, "latest.json"), os.path.join(OUT, "history", f"{s['trading_day']}.json")):
        with open(path, "w") as f:
            f.write(body + "\n")
    with open(os.path.join(OUT, "latest.md"), "w") as f:
        f.write(to_markdown(s))
    print(to_markdown(s))


if __name__ == "__main__":
    main()
