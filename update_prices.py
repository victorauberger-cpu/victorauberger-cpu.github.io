"""
Fetches prices from Yahoo Finance (free, via the yfinance library) and writes data/prices.json:
  - the latest price of every ticker in data/positions.json
  - an equal-weighted performance series (in %) of the whole portfolio since inception
  - the S&P 500 (or whichever benchmark is set in data/settings.json) over the same period

Runs automatically on GitHub (see .github/workflows/deploy.yml). You never need to run it yourself,
but you can locally with:  pip install yfinance pandas && python scripts/update_prices.py

Method: each day, the open positions' gains weighted by their size (sizes come from the private
GitHub secret POSITION_SIZES and are never published). On days with no open position, the money is
assumed to sit in the S&P 500. The benchmark line is the S&P 500 held throughout. A position
starts at your entry price (start of its entry day) and ends at your exit price (end of its exit
day), so it matches what you recorded. Returns are in each stock's own currency.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

# Works whether the files sit in a data/ folder or all at the top of the repository.
_here = Path(__file__).resolve().parent
_candidates = [_here.parent / "data", _here / "data", _here, _here.parent]
DATA = next((d for d in _candidates if (d / "positions.json").exists()), _here)
POSITIONS = DATA / "positions.json"
SETTINGS = DATA / "settings.json"
OUT = DATA / "prices.json"
EOD = pd.Timedelta(hours=23, minutes=59)   # daily closes are stamped at the end of their day


def _clean_index(s):
    idx = pd.to_datetime(s.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    s.index = idx.normalize() + EOD
    return s


def fetch_closes(tickers, start):
    """Batch download from Yahoo, then retry any ticker that came back empty one by one.
    Yahoo sometimes drops a symbol from a batch request; without the retry it would show no price."""
    import time
    import yfinance as yf

    try:
        df = yf.download(tickers, start=start, interval="1d", auto_adjust=False,
                         progress=False, threads=False)
        closes = df["Close"]
        if isinstance(closes, pd.Series):
            closes = closes.to_frame(tickers[0])
        closes = _clean_index(closes)
    except Exception as e:
        print("Batch download failed:", e)
        closes = pd.DataFrame()

    missing = [t for t in tickers if t not in closes.columns or closes[t].dropna().empty]
    for t in missing:
        for attempt in range(3):
            try:
                h = yf.Ticker(t).history(start=start, interval="1d", auto_adjust=False)
                if not h.empty:
                    s = _clean_index(h["Close"].copy()).rename(t)
                    closes = closes.drop(columns=[t], errors="ignore").join(s, how="outer") if not closes.empty else s.to_frame()
                    print(f"Recovered {t} on retry {attempt + 1}")
                    break
            except Exception as e:
                print(f"Retry {attempt + 1} for {t} failed:", e)
            time.sleep(3 * (attempt + 1))
        else:
            print(f"WARNING: no price for {t} from Yahoo this run")
    return closes.sort_index().ffill()


# ---- Trading costs at Interactive Brokers (IBKR Pro, fixed pricing), as a share of the money in each trade ----
IB_MARGIN_RATE = 0.0525     # USD margin loans: benchmark + 1.5%, about 5.1-5.4% a year; charged on the borrowed part of a leveraged long, per night held
IB_BORROW_FEE = 0.0025      # borrow fee for easy-to-borrow (general collateral) stocks, a year on the value shorted, per night held
def ib_commission(ticker, price):
    """Commission per side as a fraction of the trade value (per-order minimums ignored: they depend on the amount)."""
    suf = ticker.rsplit(".", 1)[1].upper() if "." in ticker else ""
    if suf == "":
        return min(0.005 / max(price, 0.01), 0.01)            # US stocks: USD 0.005 a share, at most 1% of the trade value
    if suf in ("TO", "V", "NE", "CN"):
        return min(0.01 / max(price, 0.01), 0.005)            # Canada: CAD 0.01 a share
    return {"T": 0.0008, "HK": 0.0008, "KS": 0.0008, "TW": 0.0008, "SS": 0.0008, "SZ": 0.0008, "AX": 0.0008, "SI": 0.0008}.get(suf, 0.0005)   # Asia-Pacific about 0.08%, Europe and others about 0.05%


import re as _re
AH_SPLIT_FROM = "2026-12-09"


# Real closing time of foreign markets, in New York time, so their daily move lands when it happened
_CLOSE_NY = {".T": (1, 30), ".KS": (1, 30), ".KQ": (1, 30), ".HK": (3, 0), ".SS": (2, 0), ".SZ": (2, 0), ".TW": (0, 30),
             ".SI": (4, 0), ".AX": (0, 0), ".NS": (5, 0), ".BO": (5, 0), ".L": (11, 30), ".DE": (11, 30), ".F": (11, 30),
             ".PA": (11, 30), ".AS": (11, 30), ".BR": (11, 30), ".MI": (11, 30), ".MC": (11, 30), ".SW": (11, 30),
             ".ST": (11, 30), ".CO": (11, 0), ".OL": (10, 25), ".HE": (11, 30), ".LS": (11, 30), ".VI": (11, 30)}


def close_times(ticker, s):
    """From AH_SPLIT_FROM on, stamp a foreign stock's daily closes at its market's real closing time (New York clock)."""
    suf = "." + ticker.rsplit(".", 1)[1] if "." in ticker else ""
    if suf not in _CLOSE_NY or not len(s):
        return s
    h, m = _CLOSE_NY[suf]
    cut = pd.Timestamp(AH_SPLIT_FROM)
    s = s.copy()
    s.index = pd.DatetimeIndex([ts.normalize() + pd.Timedelta(hours=h, minutes=m) if ts.normalize() >= cut else ts for ts in s.index])
    return s


_TZ_OFF = {"CET": 6, "CEST": 6, "JST": 14, "KST": 14, "HKT": 13, "SGT": 13, "GMT": 5, "UTC": 5, "BST": 5, "AEDT": 16, "AEST": 15}


def trade_time(date, tstr, is_exit):
    """A trade's New York clock time on its site date. After-hours fills (dated the next weekday) go just after
    midnight of that date, before its pre-market and session. No time recorded: start of day (entry) or close (exit)."""
    d = pd.Timestamp(date)
    t = str(tstr or "")
    m = _re.match(r"\s*(\d{1,2}):(\d{2})", t)
    if not m:
        return d + EOD if is_exit else d
    mins = int(m.group(1)) * 60 + int(m.group(2))
    z = _re.search(r"\b(" + "|".join(_TZ_OFF) + r")\b", t)
    if z:
        mins -= _TZ_OFF[z.group(1)] * 60
    if _re.search(r"after hours|overnight", t, _re.I) and mins >= 16 * 60:
        mins = 1 + (mins - 16 * 60)
    return d + pd.Timedelta(minutes=max(1, min(mins, 23 * 60 + 57)))


def ah_time(date, tstr):
    """For an after-hours fill ("16:07 (8 Dec after hours)"), a time just after midnight of its site date; otherwise None."""
    t = str(tstr or "")
    m = _re.match(r"\s*(\d{1,2}):(\d{2})", t)
    if not m or not _re.search(r"after hours", t, _re.I):
        return None
    mins = max(0, int(m.group(1)) * 60 + int(m.group(2)) - 16 * 60)
    return pd.Timestamp(date) + pd.Timedelta(minutes=1 + min(mins, 58))


def trade_costs(ticker, side, entry, entry_price, exit_, lev, index):
    """Cumulative IBKR costs over a trade's life, per 1 unit put into it: commission on the way in (on the leveraged
    amount), financing for each night held (margin interest on a leveraged long, borrow fee on a short), commission on the way out."""
    c = ib_commission(ticker, entry_price) * lev
    nightly = ((lev - 1) * IB_MARGIN_RATE if side != "short" else lev * IB_BORROW_FEE) / 360
    out = []
    for ts in index:
        until = min(ts, exit_) if exit_ is not None else ts
        nights = max(0, (until.normalize() - entry.normalize()).days)
        out.append(c + nightly * nights + (c if exit_ is not None and ts >= exit_ else 0.0))
    return pd.Series(out, index=index)

def compute(positions, closes, settings=None, live=None):
    """Time-weighted performance, as funds report it.
    Each day: the gain of the open positions, weighted by their size, divided by what they were worth that
    morning. On days with no open position the money is assumed to sit in the benchmark (S&P 500).
    The benchmark line is the S&P 500 held throughout."""
    settings = settings or {}
    start = pd.Timestamp(settings.get("inception") or min(p["entryDate"] for p in positions))
    b = settings.get("benchmark")
    bs = closes[b].dropna() if b and b in closes.columns else None

    last, legs = {}, []
    for p in positions:
        t = p["ticker"]
        s = closes[t].dropna() if t in closes.columns else pd.Series(dtype=float)
        last[t] = round(float(s.iloc[-1]), 4) if len(s) else None
        s = close_times(t, s)

        entry = pd.Timestamp(p["entryDate"])
        exit_ = pd.Timestamp(p["exitDate"]) + EOD if p.get("exitDate") else None
        # From AH_SPLIT_FROM on, each trade counts from its exact entry time to its exact exit time: trades held at the same
        # time share the money, trades made one after another compound. Earlier days keep the original method unchanged.
        if p["entryDate"] >= AH_SPLIT_FROM:
            entry = trade_time(p["entryDate"], p.get("entryTime"), False)
        if exit_ is not None and p["exitDate"] >= AH_SPLIT_FROM:
            exit_ = trade_time(p["exitDate"], p.get("exitTime"), True)
            if exit_ <= entry:
                exit_ = entry + pd.Timedelta(minutes=1)
        mask = s.index > entry
        if exit_ is not None:
            mask &= s.index < exit_
        inside = s[mask]
        # If Yahoo's listing trades at a different price level from the one recorded (another
        # exchange, currency or ADR ratio), use Yahoo only for the day-to-day moves, scaled to the entry.
        on_entry = s[s.index >= entry]
        if len(on_entry) and abs(on_entry.iloc[0] / float(p["entry"]) - 1) > 0.25:
            inside = inside * (float(p["entry"]) / on_entry.iloc[0])
        parts = [pd.Series({entry: float(p["entry"])}), inside]
        if exit_ is not None and p.get("exit") not in (None, ""):
            parts.append(pd.Series({exit_: float(p["exit"])}))
        path = pd.concat(parts).sort_index()
        path = path[~path.index.duplicated(keep="last")]
        # open positions also get a point "now" at their latest trade (pre-market, after-hours or overnight),
        # so the total includes moves since the last close and positions opened since then
        if exit_ is None and live and t in live and len(path):
            now = pd.Timestamp.now(tz="UTC").tz_localize(None).floor("min")
            if now > path.index.max():
                path.loc[now] = float(live[t]["price"])

        e = float(p["entry"])
        lev = float(p.get("leverage") or 1)
        raw = path / e - 1 if p["side"].lower() != "short" else (e - path) / e
        value = (1 + lev * raw).clip(lower=1e-6)       # 1 unit put into the trade
        net = (value - trade_costs(t, p["side"].lower(), entry, e, exit_, lev, value.index)).clip(lower=1e-6)
        w = float(p.get("weight") or 1)
        key = t + "_" + p["entryDate"]
        legs.append((key, w, value, net, exit_ is None))

    idx = closes.index[closes.index >= start].union(pd.DatetimeIndex([start]))
    for _, _, value, _, _ in legs:
        idx = idx.union(value.index)
    idx = idx[idx >= start]
    cash_from = pd.Timestamp(settings["idleCashFrom"]) if settings.get("idleCashFrom") else None
    if cash_from is not None and cash_from >= start:
        idx = idx.union(pd.DatetimeIndex([cash_from]))

    # Each position keeps its last price on days its own market has no new price (another exchange traded,
    # or the day is still in progress), so it counts in the day's weights with a 0% move instead of the day's
    # return being computed from whichever single position happened to have a price.
    def daily_returns(k):
        filled = []
        for leg in legs:
            key, w, still_open, value = leg[0], leg[1], leg[4], leg[k]
            end = idx.max() if still_open else value.index.max()      # open positions run to the latest date
            span = idx[(idx >= value.index.min()) & (idx <= end)]
            v = value.reindex(value.index.union(span)).ffill()
            filled.append(((w * v.shift(1)).dropna().rename(key), (w * v.diff()).dropna().rename(key)))
        if not filled:
            return pd.Series(False, index=idx), pd.Series(float("nan"), index=idx)
        V = pd.concat([v for v, _ in filled], axis=1).reindex(idx)
        G = pd.concat([g for _, g in filled], axis=1).reindex(idx)
        den = V.sum(axis=1, min_count=1)
        held = den > 0
        return held, (G.sum(axis=1, min_count=1) / den).where(held)
    held, r_port = daily_returns(2)
    _, r_net = daily_returns(3)

    bench = None
    if bs is not None and len(bs):
        base = settings.get("benchmarkAtInception")
        if base is None:
            prior = bs[bs.index < start]
            base = float(prior.iloc[-1]) if len(prior) else float(bs.iloc[0])
        level = bs.reindex(bs.index.union(idx)).ffill().reindex(idx)
        level.iloc[0] = float(base) if pd.isna(level.iloc[0]) or idx[0] == start else level.iloc[0]
        level = level.ffill()
        r_bench = level.pct_change().fillna(0.0)
        bench = level / float(base) - 1
        last[b] = round(float(bs.iloc[-1]), 4)
        idle = r_bench if cash_from is None else r_bench.where(r_bench.index <= cash_from, 0.0)
        r_port = r_port.where(held, idle)               # idle money sits in the S&P 500 (as cash from idleCashFrom on)
        r_net = r_net.where(held, idle)
    port = (1 + r_port.fillna(0.0)).cumprod() - 1
    port_net = (1 + r_net.fillna(0.0)).cumprod() - 1     # the same, after Interactive Brokers costs

    series = []
    for ts in idx:
        row = [ts.strftime("%Y-%m-%dT%H:%M"), round(float(port[ts]), 5)]
        row.append(round(float(bench[ts]), 5) if bench is not None else None)
        row.append(round(float(port_net[ts]), 5))
        series.append(row)
    return last, series


def apply_private_sizes(positions):
    """Position sizes live in the private GitHub secret POSITION_SIZES, never in the public files.
    Format: {"LDOS 2024-01-30": 8.3, "NVDA 2024-02-26": 4.1, ...} (any unit, e.g. thousands of euros).
    Trades without a size get the median size, i.e. they count as a typical position."""
    import os
    raw = os.environ.get("POSITION_SIZES", "").strip()
    sizes = {}
    if raw:
        try:
            sizes = {k.strip(): float(v) for k, v in json.loads(raw).items()}
        except Exception:
            print("POSITION_SIZES is not valid JSON; using equal sizes")
    if not sizes:
        return
    typical = float(pd.Series(list(sizes.values())).median())
    found = 0
    for p in positions:
        s = sizes.get(f'{p["ticker"]} {p["entryDate"]}')
        if s is not None:
            found += 1
        p["weight"] = s if s is not None else typical
    print(f"Private sizes applied to {found} of {len(positions)} trades")  # counts only, never the sizes


# ---------------- Live Kalshi snapshot (for the prediction-markets paper on the Research page) ----------------
KALSHI_API = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_OUT = DATA / "kalshi.json"


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def update_kalshi(max_pages=120, budget_s=120):
    """Scans Kalshi's open events (public API, no key) and writes kalshi.json with the most-traded live
    markets plus the share of the last 24h of contracts traded in each category."""
    import time
    import urllib.parse
    import urllib.request

    t0, cursor, pages = time.time(), "", 0
    by_cat, markets, scanned = {}, [], 0
    while pages < max_pages and time.time() - t0 < budget_s:
        q = {"status": "open", "with_nested_markets": "true", "limit": "200"}
        if cursor:
            q["cursor"] = cursor
        req = urllib.request.Request(f"{KALSHI_API}/events?" + urllib.parse.urlencode(q),
                                     headers={"User-Agent": "personal-site-updater", "Accept": "application/json"})
        data = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.load(r)
                break
            except Exception as e:
                print(f"Kalshi page {pages} attempt {attempt + 1} failed: {e}")
                time.sleep(2 * (attempt + 1))
        if data is None:
            break
        pages += 1
        for ev in data.get("events") or []:
            cat = ev.get("category") or "Other"
            ms = ev.get("markets") or []
            for m in ms:
                if m.get("status") != "active":
                    continue
                scanned += 1
                vol = _num(m.get("volume_24h_fp", m.get("volume_24h")))
                by_cat[cat] = by_cat.get(cat, 0.0) + vol
                if vol <= 0 or m.get("ticker", "").startswith("KXMVE"):
                    continue   # skip dead markets and auto-generated parlay combos
                bid, ask = _num(m.get("yes_bid_dollars")), _num(m.get("yes_ask_dollars"))
                last = _num(m.get("last_price_dollars"))
                p = (bid + ask) / 2 if bid > 0 and ask > 0 and ask - bid <= 0.10 else last
                if not 0.03 <= p <= 0.97:
                    continue   # near-certain outcomes are dull to show
                title, sub = (m.get("title") or ev.get("title") or "").strip(), (m.get("yes_sub_title") or "").strip()
                if len(ms) > 1 and sub:
                    question, outcome = (ev.get("title") or title).strip(), sub
                else:
                    question, outcome = title, ""
                markets.append({"ev": ev.get("event_ticker"),
                    "q": question, "o": outcome, "p": round(p, 3), "chg": round(p - _num(m.get("previous_price_dollars")), 3)
                    if _num(m.get("previous_price_dollars")) > 0 else None,
                    "v24": round(vol), "cat": cat, "close": m.get("close_time"),
                    "url": "https://kalshi.com/markets/" + (ev.get("series_ticker") or m.get("event_ticker", "")).lower(),
                })
        cursor = data.get("cursor") or ""
        if not cursor:
            break
        time.sleep(0.1)
    if scanned == 0:
        print("Kalshi: nothing fetched; keeping the previous kalshi.json")
        return
    markets.sort(key=lambda x: -x["v24"])
    seen, top = set(), []
    for m in markets:              # one market per event, so the random pick varies
        if m["ev"] not in seen:
            seen.add(m["ev"])
            top.append({k: v for k, v in m.items() if k != "ev"})
    total = sum(by_cat.values())
    KALSHI_OUT.write_text(json.dumps({
        "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "complete": not cursor,             # False if the scan stopped before the last page
        "marketsScanned": scanned,
        "volume24h": round(total),
        "byCategory": sorted([[c, round(v)] for c, v in by_cat.items() if v > 0], key=lambda x: -x[1]),
        "markets": top[:150],
    }, separators=(",", ":")))
    print(f"Kalshi: {scanned} markets on {pages} pages, {len(top)} live events, wrote {KALSHI_OUT.name}")


def latest_prices(tickers):
    """Most recent trade for each ticker in any session: pre-market, regular, after-hours (Yahoo 1-minute data)
    or overnight (Blue Ocean ATS price shown on the Yahoo quote page, 20:00–04:00 New York time)."""
    import yfinance as yf
    out = {}
    now_et = pd.Timestamp.now(tz="America/New_York")
    overnight = now_et.hour >= 20 or now_et.hour < 4
    for t in tickers:
        try:
            df = yf.download(t, period="5d", interval="1m", prepost=True, progress=False, auto_adjust=False)
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            df = df.dropna(subset=["Close"])
            if len(df):
                ts = df.index[-1]
                ts = (ts if ts.tzinfo else ts.tz_localize("UTC")).tz_convert("America/New_York")
                mins = ts.hour * 60 + ts.minute
                session = "pre-market" if mins < 570 else "regular" if mins < 960 else "after-hours"
                if "." in t:          # non-US listings: no extended hours on Yahoo
                    session = "regular"
                out[t] = {"price": round(float(df["Close"].iloc[-1]), 4), "time": ts.isoformat(), "session": session}
        except Exception as e:
            print(f"Latest price failed for {t}: {e}")
        if overnight and "." not in t and not t.startswith("^"):
            try:
                from orders import overnight_price
                px = overnight_price(t)
                if px is not None:
                    out[t] = {"price": px, "time": now_et.floor("min").isoformat(), "session": "overnight"}
            except Exception as e:
                print(f"Overnight price failed for {t}: {e}")
    return out


def main():
    try:
        update_kalshi()
    except Exception as e:   # never let Kalshi break the price update
        print(f"Kalshi update failed: {e}")
    positions = json.loads(POSITIONS.read_text())
    apply_private_sizes(positions)
    settings = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
    tickers = sorted({p["ticker"] for p in positions} | ({settings["benchmark"]} if settings.get("benchmark") else set()))
    start = min([p["entryDate"] for p in positions] + ([settings["inception"]] if settings.get("inception") else []))
    # start a few days early so the benchmark has a prior close if needed
    fetch_from = (pd.Timestamp(start) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
    closes = fetch_closes(tickers, fetch_from)
    if closes.empty:
        sys.exit("Yahoo Finance returned no data; keeping the previous prices.json")
    # Before the US open, Yahoo already returns a daily row for "today" filled with stale prices. Drop it for US
    # listings (and anything dated in the future); the latest pre-market/overnight price is added below instead.
    now_et = pd.Timestamp.now(tz="America/New_York")
    today = now_et.tz_localize(None).normalize()
    us = [c for c in closes.columns if "." not in c]
    future = closes.index >= today + pd.Timedelta(days=1)
    closes.loc[future, us] = float("nan")
    if now_et.hour * 60 + now_et.minute < 570:          # before 9:30 New York
        closes.loc[(closes.index >= today) & ~future, us] = float("nan")
    closes = closes.dropna(how="all")
    open_tickers = sorted({p["ticker"] for p in positions if not p.get("exitDate")})
    live = latest_prices(open_tickers)
    # Yahoo's daily row for the current session can lag the actual trades (e.g. a Tokyo close still showing the
    # previous day's price). Use the latest traded price for that day's row instead.
    for t, info in live.items():
        if t in closes.columns:
            day = pd.Timestamp(info["time"]).tz_convert("America/New_York").tz_localize(None).normalize() + EOD
            if day in closes.index:
                closes.loc[day, t] = float(info["price"])
    print("Total return now:", end=" ")
    last, series = compute(positions, closes, settings, live)
    print(series[-1][1] if series else None)
    for t, v in live.items():
        last[t] = v["price"]           # open positions are marked at the latest trade, in whatever session
    OUT.write_text(json.dumps({
        "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "sample": False,
        "benchmarkName": settings.get("benchmarkName"),
        "last": last,
        "lastInfo": live,

        "series": series,
    }, indent=1))
    print(f"Wrote {OUT} with {len(series)} points, {len(last)} tickers")


if __name__ == "__main__":
    main()
