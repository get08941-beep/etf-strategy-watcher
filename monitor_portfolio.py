#!/usr/bin/env python3
"""
Generic Quantitative ETF & Mutual Fund Signal Monitor with NTFY + Apprise Push Notifications.
All personal holdings, target levels, and notification endpoints are loaded exclusively from
encrypted environment secrets (PORTFOLIO_CONFIG_B64, NTFY_TOPIC, NTFY_TOKEN, APPRISE_URLS).
When running under GitHub Actions (GITHUB_ACTIONS=true), zero sensitive data is
printed to stdout and deduplication keys are SHA-256 hashed.
"""
import argparse
import base64
import contextlib
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_CONFIG_PATH = os.path.join(BASE_DIR, "portfolio.json")
STATE_PATH = os.path.join(BASE_DIR, "alert_state.json")
TW_TZ = timezone(timedelta(hours=8))
IS_CI = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


def load_config():
    b64 = os.environ.get("PORTFOLIO_CONFIG_B64", "").strip()
    if b64:
        raw = base64.b64decode(b64).decode("utf-8")
        return json.loads(raw)
    if os.path.exists(LOCAL_CONFIG_PATH):
        with open(LOCAL_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    raise RuntimeError("Missing PORTFOLIO_CONFIG_B64 secret or local portfolio.json")


def load_state():
    if not os.path.exists(STATE_PATH):
        return {"hashes": {}}
    with open(STATE_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if "hashes" in data else {"hashes": {}}


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def hash_key(raw_key):
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:20]


def http_get_text(url, timeout=15, retries=2):
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def fetch_twse_etf_nav():
    """Fetch official TWSE real-time ETF market price, estimated NAV, and premium/discount (%)."""
    result = {}
    try:
        raw = http_get_text("https://mis.twse.com.tw/stock/data/all_etf.txt", timeout=12, retries=1)
        data = json.loads(raw)
        for block in data.get("a1", []):
            for item in block.get("msgArray", []):
                code = str(item.get("a", "")).strip()
                if not code:
                    continue
                try:
                    mkt = float(item["e"]) if item.get("e") not in (None, "", "-") else None
                    nav = float(item["f"]) if item.get("f") not in (None, "", "-") else None
                    prem = float(item["g"]) if item.get("g") not in (None, "", "-") else None
                except (ValueError, TypeError):
                    continue
                result[code] = {
                    "market_price": mkt,
                    "est_nav": nav,
                    "premium_pct": prem,
                    "date": item.get("i", ""),
                    "time": item.get("j", ""),
                }
    except Exception:
        pass
    return result


def fetch_fred_ig_oas(cutoff_date=None):
    """Fetch official ICE BofA US Corporate Index OAS (BAMLC0A0CM) in bps from FRED."""
    try:
        if cutoff_date:
            base_dt = datetime.strptime(cutoff_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            base_dt = datetime.now(timezone.utc)
        since = (base_dt - timedelta(days=45)).strftime("%Y-%m-%d")
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLC0A0CM&cosd={since}"
        csv_txt = http_get_text(url, timeout=8, retries=1)
        for line in reversed(csv_txt.strip().splitlines()):
            parts = line.strip().split(",")
            if len(parts) == 2 and parts[1] not in ("", ".") and parts[0] != "observation_date":
                if cutoff_date and parts[0] > cutoff_date:
                    continue
                return round(float(parts[1]) * 100.0, 1), parts[0]
    except Exception:
        pass
    return None, None


def _range_to_days(range_str):
    mapping = {"1mo": 35, "3mo": 105, "6mo": 200, "1y": 380, "2y": 760, "5y": 1900}
    return mapping.get(str(range_str), 380)


def _fetch_series_yahoo_direct(symbol, range_str="1y", ref_price=None):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range={range_str}&interval=1d"
    data = json.loads(http_get_text(url, timeout=15, retries=2))
    res = data["chart"]["result"][0]
    meta = res["meta"]
    ts = res.get("timestamp", [])
    q = res["indicators"]["quote"][0]
    closes = q.get("close", [])
    highs = q.get("high", [])
    lows = q.get("low", [])
    vols = q.get("volume", [])
    adj = res["indicators"].get("adjclose", [{}])[0].get("adjclose", closes)
    is_zac = meta.get("currency") == "ZAc"

    rows = []
    for i, t in enumerate(ts):
        c = closes[i] if i < len(closes) else None
        a = adj[i] if i < len(adj) else c
        h = highs[i] if i < len(highs) else c
        l = lows[i] if i < len(lows) else c
        v = vols[i] if i < len(vols) and vols[i] is not None else 0
        if c is None or c <= 0:
            continue
        if a is None or a <= 0:
            a = c
        if h is None or h <= 0:
            h = c
        if l is None or l <= 0:
            l = c
        if is_zac and ref_price is not None:
            if c > ref_price * 10.0:
                c /= 100.0
            if a > ref_price * 10.0:
                a /= 100.0
            if h > ref_price * 10.0:
                h /= 100.0
            if l > ref_price * 10.0:
                l /= 100.0
        dt = datetime.fromtimestamp(t, tz=TW_TZ).strftime("%Y-%m-%d")
        rows.append({"date": dt, "close": c, "adj": a, "high": h, "low": l, "vol": float(v)})

    dedup = {}
    for row in rows:
        dedup[row["date"]] = row
    out = [dedup[k] for k in sorted(dedup.keys())]

    live_px = meta.get("regularMarketPrice")
    if live_px is not None and live_px > 0:
        if is_zac and ref_price is not None and live_px > ref_price * 10.0:
            live_px /= 100.0
        live_ts = meta.get("regularMarketTime")
        if live_ts:
            live_dt = datetime.fromtimestamp(live_ts, tz=TW_TZ).strftime("%Y-%m-%d")
            if out and out[-1]["date"] == live_dt:
                ratio = live_px / out[-1]["close"] if out[-1]["close"] else 1.0
                out[-1]["close"] = live_px
                out[-1]["adj"] *= ratio
                out[-1]["high"] = max(out[-1]["high"], live_px)
                out[-1]["low"] = min(out[-1]["low"], live_px)
            elif out and live_dt > out[-1]["date"]:
                ratio = live_px / out[-1]["close"] if out[-1]["close"] else 1.0
                out.append({
                    "date": live_dt,
                    "close": live_px,
                    "adj": out[-1]["adj"] * ratio,
                    "high": live_px,
                    "low": live_px,
                    "vol": float(meta.get("regularMarketVolume") or 0),
                })
    return out, meta


def _fetch_series_yfinance(symbol, range_str="1y", ref_price=None):
    """Fallback fetcher using yfinance (curl_cffi TLS impersonation) with silenced CI output."""
    try:
        import yfinance as yf
    except ImportError:
        return None, None

    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        ticker = yf.Ticker(symbol)
        df = ticker.history(period=range_str, interval="1d", auto_adjust=False)
        try:
            currency = ticker.fast_info.get("currency")
        except Exception:
            currency = None

    if df is None or df.empty:
        return None, None

    is_zac = (currency == "ZAc")
    rows = []
    for idx, rec in df.iterrows():
        c = float(rec.get("Close", float("nan")))
        if math.isnan(c) or c <= 0:
            continue
        a = float(rec.get("Adj Close", c)) if "Adj Close" in rec else c
        h = float(rec.get("High", c))
        l = float(rec.get("Low", c))
        v = float(rec.get("Volume", 0.0))
        if math.isnan(a) or a <= 0:
            a = c
        if math.isnan(h) or h <= 0:
            h = c
        if math.isnan(l) or l <= 0:
            l = c
        if math.isnan(v) or v < 0:
            v = 0.0
        if (is_zac or (ref_price is not None and c > ref_price * 20.0)) and ref_price is not None:
            if c > ref_price * 10.0:
                c /= 100.0
            if a > ref_price * 10.0:
                a /= 100.0
            if h > ref_price * 10.0:
                h /= 100.0
            if l > ref_price * 10.0:
                l /= 100.0
        dt = idx.strftime("%Y-%m-%d")
        rows.append({"date": dt, "close": c, "adj": a, "high": h, "low": l, "vol": v})

    if not rows:
        return None, None
    dedup = {r["date"]: r for r in rows}
    out = [dedup[k] for k in sorted(dedup.keys())]
    meta = {"source": "yfinance", "currency": currency or "", "regularMarketPrice": out[-1]["close"]}
    return out, meta


def _fetch_series_finmind(symbol, range_str="1y"):
    """Third-tier fallback for Taiwan tickers (*.TW / *.TWO) via FinMind free open API."""
    if not (symbol.endswith(".TW") or symbol.endswith(".TWO")):
        return None, None
    stock_id = symbol.rsplit(".", 1)[0]
    since = (datetime.now(TW_TZ) - timedelta(days=_range_to_days(range_str))).strftime("%Y-%m-%d")
    params = {
        "dataset": "TaiwanStockPrice",
        "data_id": stock_id,
        "start_date": since,
    }
    token = os.environ.get("FINMIND_TOKEN", "").strip()
    if token:
        params["token"] = token
    url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(params)
    data = json.loads(http_get_text(url, timeout=12, retries=1))
    if data.get("status") != 200 or not data.get("data"):
        return None, None
    rows = []
    for rec in data["data"]:
        c = float(rec.get("close") or 0)
        if c <= 0:
            continue
        h = float(rec.get("max") or c)
        l = float(rec.get("min") or c)
        v = float(rec.get("Trading_Volume") or 0)
        rows.append({
            "date": str(rec["date"]),
            "close": c,
            "adj": c,
            "high": h if h > 0 else c,
            "low": l if l > 0 else c,
            "vol": v,
        })
    if not rows:
        return None, None
    dedup = {r["date"]: r for r in rows}
    out = [dedup[k] for k in sorted(dedup.keys())]
    return out, {"source": "finmind", "currency": "TWD", "regularMarketPrice": out[-1]["close"]}


def fetch_series(symbol, range_str="1y", ref_price=None):
    """Fetch daily OHLCV series with automatic fallback: Yahoo urllib -> yfinance -> FinMind (TW)."""
    last_err = None
    try:
        out, meta = _fetch_series_yahoo_direct(symbol, range_str, ref_price=ref_price)
        if out:
            return out, meta
    except Exception as e:
        last_err = e

    try:
        out, meta = _fetch_series_yfinance(symbol, range_str, ref_price=ref_price)
        if out:
            return out, meta
    except Exception as e:
        last_err = e

    try:
        out, meta = _fetch_series_finmind(symbol, range_str)
        if out:
            return out, meta
    except Exception as e:
        last_err = e

    raise last_err or RuntimeError("Failed to fetch price series")


def fetch_finmind_institutional_flow(code, lookback_days=14):
    """Fetch free FinMind 3-institutional-investor net buy/sell (in lots = shares/1000) for a TW ticker."""
    try:
        since = (datetime.now(TW_TZ) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        params = {
            "dataset": "TaiwanStockInstitutionalInvestorsBuySell",
            "data_id": str(code).strip(),
            "start_date": since,
        }
        token = os.environ.get("FINMIND_TOKEN", "").strip()
        if token:
            params["token"] = token
        url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(params)
        data = json.loads(http_get_text(url, timeout=10, retries=1))
        rows = data.get("data") or []
        if data.get("status") != 200 or not rows:
            return None

        by_date = {}
        for rec in rows:
            dt = str(rec.get("date", ""))
            if not dt:
                continue
            net_lots = (float(rec.get("buy") or 0) - float(rec.get("sell") or 0)) / 1000.0
            slot = by_date.setdefault(dt, {"foreign": 0.0, "trust": 0.0, "dealer": 0.0})
            name = str(rec.get("name", ""))
            if name in ("Foreign_Investor", "Foreign_Dealer_Self"):
                slot["foreign"] += net_lots
            elif name == "Investment_Trust":
                slot["trust"] += net_lots
            elif name in ("Dealer_self", "Dealer_Hedging"):
                slot["dealer"] += net_lots

        dates = sorted(by_date.keys())
        if not dates:
            return None
        latest_dt = dates[-1]
        latest = by_date[latest_dt]
        total_1d = latest["foreign"] + latest["trust"] + latest["dealer"]
        recent_dates = dates[-5:]
        total_5d = sum(
            by_date[d]["foreign"] + by_date[d]["trust"] + by_date[d]["dealer"]
            for d in recent_dates
        )
        return {
            "date": latest_dt,
            "foreign": latest["foreign"],
            "trust": latest["trust"],
            "dealer": latest["dealer"],
            "total_1d": total_1d,
            "total_5d": total_5d,
            "days": len(recent_dates),
        }
    except Exception:
        return None


def sma(vals, n):
    out = [None] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def rsi_wilder(vals, n=14):
    out = [None] * len(vals)
    if len(vals) <= n:
        return out
    gains = [max(vals[i] - vals[i - 1], 0.0) for i in range(1, n + 1)]
    losses = [max(vals[i - 1] - vals[i], 0.0) for i in range(1, n + 1)]
    avg_g, avg_l = sum(gains) / n, sum(losses) / n
    out[n] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for i in range(n + 1, len(vals)):
        d = vals[i] - vals[i - 1]
        avg_g = (avg_g * (n - 1) + max(d, 0.0)) / n
        avg_l = (avg_l * (n - 1) + max(-d, 0.0)) / n
        out[i] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def bollinger(vals, n=20, num_std=2.0):
    mid = sma(vals, n)
    upper = [None] * len(vals)
    lower = [None] * len(vals)
    zscore = [None] * len(vals)
    for i in range(n - 1, len(vals)):
        w = vals[i - n + 1 : i + 1]
        m = mid[i]
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        upper[i] = m + num_std * sd
        lower[i] = m - num_std * sd
        zscore[i] = (vals[i] - m) / sd if sd > 1e-12 else 0.0
    return mid, upper, lower, zscore


def calc_slope_r2(vals, window=20):
    """Weighted log-price regression slope (annualized %) * R^2 over the trailing window."""
    if not vals or len(vals) < window:
        return None, None
    seg = vals[-window:]
    if any(v is None or v <= 0 for v in seg):
        return None, None
    logp = [math.log(v) for v in seg]
    w_raw = [1.0 + (k / (window - 1.0)) for k in range(window)]
    w_sum = sum(w_raw)
    w = [x / w_sum for x in w_raw]
    xm = sum(w[k] * k for k in range(window))
    x_var = sum(w[k] * ((k - xm) ** 2) for k in range(window))
    if x_var <= 1e-12:
        return None, None
    ym = sum(w[k] * logp[k] for k in range(window))
    cov = sum(w[k] * (k - xm) * (logp[k] - ym) for k in range(window))
    slope = cov / x_var
    ss_res = sum(w[k] * ((logp[k] - (ym + slope * (k - xm))) ** 2) for k in range(window))
    ss_tot = sum(w[k] * ((logp[k] - ym) ** 2) for k in range(window))
    r2 = max(0.0, min(1.0, 1.0 - (ss_res / ss_tot))) if ss_tot > 1e-12 else 0.0
    ann_slope = math.exp(max(-5.0, min(5.0, slope * 252.0))) - 1.0
    return ann_slope * r2 * 100.0, r2


def format_trend_tag(score_pct, r2, r2_min=0.25):
    if score_pct is None or r2 is None:
        return "⚪資料不足"
    if score_pct > 0 and r2 >= r2_min:
        return "✅順勢多頭"
    if score_pct < 0 and r2 >= r2_min:
        return "🔴趨勢偏空"
    return "⚪盤整低R²"


def _keller_13612w_pct(rows):
    """Keller normalized 1/3/6/12m weighted momentum: (12*r1 + 4*r3 + 2*r6 + r12) / 19 * 100."""
    adj = [r["adj"] for r in rows if r.get("adj") and r["adj"] > 0]
    if len(adj) < 253:
        return None
    p = adj[-1]
    r1 = p / adj[-22] - 1.0
    r3 = p / adj[-64] - 1.0
    r6 = p / adj[-127] - 1.0
    r12 = p / adj[-253] - 1.0
    return ((12.0 * r1 + 4.0 * r3 + 2.0 * r6 + 1.0 * r12) / 19.0) * 100.0


def truncate_rows_to_date(rows, cutoff_date=None):
    """Return rows with date <= cutoff_date (YYYY-MM-DD) for deterministic historical replay."""
    if not cutoff_date or not rows:
        return rows
    return [r for r in rows if r.get("date", "") <= cutoff_date]


def fetch_daa_canary(cutoff_date=None):
    """Fetch Keller DAA Canary Universe (VWO + AGG) weighted momentum regime signal."""
    try:
        vwo_rows, _ = fetch_series("VWO", "2y")
        agg_rows, _ = fetch_series("AGG", "2y")
        vwo_rows = truncate_rows_to_date(vwo_rows, cutoff_date)
        agg_rows = truncate_rows_to_date(agg_rows, cutoff_date)
        vwo_pct = _keller_13612w_pct(vwo_rows)
        agg_pct = _keller_13612w_pct(agg_rows)
        if vwo_pct is None or agg_pct is None:
            return None
        bad = int(vwo_pct <= 0.0) + int(agg_pct <= 0.0)
        if bad == 0:
            lamp = "🟢 綠燈 (0/2 正常執行風險策略)"
        elif bad == 1:
            lamp = "🟡 黃燈 (1/2 減半加碼、留意總經轉弱)"
        else:
            lamp = "🔴 紅燈 (2/2 危機煞車！暫緩抄底、新資金守 SGOV)"
        return {
            "vwo_pct": vwo_pct,
            "agg_pct": agg_pct,
            "bad": bad,
            "lamp": lamp,
        }
    except Exception:
        return None


def fetch_vix_term_structure(cutoff_date=None):
    """Fetch ^VIX / ^VIX3M volatility term structure (panic inversion brake & right-side reversal)."""
    try:
        rng = "2y" if cutoff_date else "3mo"
        vix_rows, _ = fetch_series("^VIX", rng)
        vix3m_rows, _ = fetch_series("^VIX3M", rng)
        vix_rows = truncate_rows_to_date(vix_rows, cutoff_date)
        vix3m_rows = truncate_rows_to_date(vix3m_rows, cutoff_date)
        v3_map = {r["date"]: r["close"] for r in vix3m_rows if r.get("close") and r["close"] > 0}
        ratios = []
        last_vix, last_v3 = None, None
        for r in vix_rows:
            dt = r["date"]
            v = r.get("close")
            v3 = v3_map.get(dt)
            if v and v > 0 and v3 and v3 > 0:
                ratios.append(v / v3)
                last_vix, last_v3 = v, v3
        if len(ratios) < 5:
            return None
        ratio = ratios[-1]
        prev_ratio = ratios[-2]
        ratio_3d = sum(ratios[-3:]) / 3.0
        max_20d = max(ratios[-20:])
        panic_brake = (ratio >= 1.05 or ratio_3d >= 1.05)
        panic_reversal = (max_20d >= 1.05 and ratio < 0.98 and prev_ratio >= 0.98)
        if panic_brake:
            lamp = f"🔴 恐慌倒掛煞車 ({ratio:.3f} ≥ 1.05，禁接飛刀)"
        elif panic_reversal:
            lamp = f"🔥 右側恐慌釋放確認 ({ratio:.3f} < 0.98，15年VOO 6M/1Y勝率100%)"
        elif ratio >= 0.95:
            lamp = f"🟡 警戒趨平 ({ratio:.3f})"
        else:
            lamp = f"🟢 平靜正價差 ({ratio:.3f})"
        return {
            "vix": last_vix,
            "vix3m": last_v3,
            "ratio": ratio,
            "prev_ratio": prev_ratio,
            "ratio_3d": ratio_3d,
            "max_20d": max_20d,
            "panic_brake": panic_brake,
            "panic_reversal": panic_reversal,
            "lamp": lamp,
        }
    except Exception:
        return None


def _fetch_5y_daily_closes(symbol, clean_range=None):
    """Fetch guaranteed daily closes over trailing 5 years using explicit period1/period2 timestamps."""
    now_utc = datetime.now(timezone.utc)
    p2 = int(now_utc.timestamp()) + 86400
    p1 = int((now_utc - timedelta(days=5 * 365 + 15)).timestamp())
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        f"?period1={p1}&period2={p2}&interval=1d"
    )
    vals = []
    try:
        data = json.loads(http_get_text(url, timeout=15, retries=1))
        res = data["chart"]["result"][0]
        closes = res["indicators"]["quote"][0].get("close", [])
        vals = [float(c) for c in closes if c is not None and c > 0]
    except Exception:
        rows, _ = _fetch_series_yfinance(symbol, "5y")
        if rows:
            vals = [float(r["close"]) for r in rows if r.get("close") and r["close"] > 0]
    if clean_range and vals:
        lo_b, hi_b = clean_range
        vals = [v for v in vals if lo_b <= v <= hi_b]
    return vals


def fetch_fx_and_yield_percentiles(cfg):
    """Compute 5-year rolling historical percentile ranks for configured FX pairs and US 10Y yield."""
    items = []
    buy_fx = {"USD", "JPY"}
    for cur, sym in cfg.get("fx_symbols", {}).items():
        if not sym:
            continue
        clean = (26.0, 36.0) if sym == "TWD=X" else None
        vals = _fetch_5y_daily_closes(sym, clean_range=clean)
        if len(vals) < 200:
            continue
        now_v = vals[-1]
        pct = (sum(1 for v in vals if v <= now_v) / len(vals)) * 100.0
        lo5, hi5 = min(vals), max(vals)
        is_buy_fx = cur in buy_fx
        if is_buy_fx:
            tag = "🟢5年低檔換匯區" if pct <= 15.0 else ("🔴5年高檔緩換" if pct >= 85.0 else "⚪中位區間")
        else:
            tag = "💰5年高檔！可評估分批減碼" if pct >= 75.0 else ("⚪5年地板(暫不硬砍)" if pct <= 15.0 else "⚪中位區間")
        items.append({
            "kind": "fx",
            "code": cur,
            "label": f"{cur}/TWD",
            "price": now_v,
            "low_5y": lo5,
            "high_5y": hi5,
            "pct_5y": pct,
            "is_buy_fx": is_buy_fx,
            "tag": tag,
        })

    us10y_sym = cfg.get("macro_symbols", {}).get("US10Y")
    if us10y_sym:
        vals = _fetch_5y_daily_closes(us10y_sym)
        if len(vals) >= 200:
            now_v = vals[-1]
            pct = (sum(1 for v in vals if v <= now_v) / len(vals)) * 100.0
            tag = "🟢5年高息鎖利甜蜜區" if pct >= 85.0 else ("⚪偏低利率區" if pct <= 20.0 else "⚪中位區間")
            items.append({
                "kind": "yield",
                "code": "US10Y",
                "label": "美債10Y(%)",
                "price": now_v,
                "low_5y": min(vals),
                "high_5y": max(vals),
                "pct_5y": pct,
                "is_buy_fx": False,
                "tag": tag,
            })
    return items


def _ewma_series(vals, span):
    alpha = 2.0 / (span + 1.0)
    out = []
    cur = None
    for v in vals:
        cur = v if cur is None else (alpha * v + (1.0 - alpha) * cur)
        out.append(cur)
    return out


def _ewma_diff_std(vals, span=36):
    """EWMA standard deviation of daily price changes (Rob Carver pysystemtrade vol denominator)."""
    if len(vals) < 22:
        return []
    alpha = 2.0 / (span + 1.0)
    mean_d = 0.0
    var_d = 0.0
    out = [None]
    for i in range(1, len(vals)):
        d = vals[i] - vals[i - 1]
        if i == 1:
            mean_d = d
            var_d = 0.0
        else:
            prev_m = mean_d
            mean_d = alpha * d + (1.0 - alpha) * mean_d
            var_d = (1.0 - alpha) * (var_d + alpha * ((d - prev_m) ** 2))
        out.append(math.sqrt(max(var_d, 0.0)) if i >= 20 else None)
    return out


def calc_carver_ewmac(vals):
    """Rob Carver (pysystemtrade) multi-horizon EWMAC composite forecast (-20 to +20) for latest and prev bar."""
    if not vals or len(vals) < 40:
        return None, None
    vol = _ewma_diff_std(vals, span=36)
    if not vol:
        return None, None
    pairs = [(8, 32, 5.3), (16, 64, 3.75), (32, 128, 2.65), (64, 256, 1.87)]
    active = []
    n = len(vals)
    for fast, slow, scalar in pairs:
        if n >= min(slow, 200):
            active.append((_ewma_series(vals, fast), _ewma_series(vals, slow), scalar))
    if not active:
        return None, None

    def score_at(idx):
        if idx < 20 or idx >= len(vol):
            return None
        sd = vol[idx]
        if sd is None or sd <= 1e-12:
            return None
        parts = []
        for ef, es, sc in active:
            raw = ((ef[idx] - es[idx]) / sd) * sc
            parts.append(max(-20.0, min(20.0, raw)))
        comp = (sum(parts) / len(parts)) * 1.15
        return max(-20.0, min(20.0, comp))

    return score_at(n - 1), score_at(n - 2)


def format_ewmac_tag(ew):
    if ew is None:
        return "⚪N/A"
    if ew >= 5.0:
        return "🔥強多"
    if ew > 0.0:
        return "🟢偏多"
    if ew > -5.0:
        return "🟡轉弱"
    return "🔴偏空"


def fetch_tsm_adr_signal(fx_rates):
    """Fetch TSM ADR vs 2330.TW premium and overnight TSM/^SOX returns (12Y 71.1% TW open-gap hit rate)."""
    try:
        usd_twd = float(fx_rates.get("USD") or 0)
        if usd_twd <= 0:
            return None
        tsm_rows, _ = fetch_series("TSM", "1mo")
        tw2330_rows, _ = fetch_series("2330.TW", "1mo")
        sox_rows, _ = fetch_series("^SOX", "1mo")
        if len(tsm_rows) < 2 or not tw2330_rows or len(sox_rows) < 2:
            return None
        tsm_p, tsm_prev = tsm_rows[-1]["close"], tsm_rows[-2]["close"]
        sox_p, sox_prev = sox_rows[-1]["close"], sox_rows[-2]["close"]
        p2330 = tw2330_rows[-1]["close"]
        tsm_chg = (tsm_p / tsm_prev - 1.0) * 100.0 if tsm_prev > 0 else 0.0
        sox_chg = (sox_p / sox_prev - 1.0) * 100.0 if sox_prev > 0 else 0.0
        adr_twd = (tsm_p / 5.0) * usd_twd
        adr_prem = (adr_twd / p2330 - 1.0) * 100.0 if p2330 > 0 else 0.0
        return {
            "date": tsm_rows[-1]["date"],
            "tsm_price": tsm_p,
            "tsm_chg_pct": tsm_chg,
            "sox_chg_pct": sox_chg,
            "tw2330_price": p2330,
            "adr_twd": adr_twd,
            "adr_prem_pct": adr_prem,
        }
    except Exception:
        return None


def fetch_finmind_tw_futures_and_margin(lookback_days=14):
    """Fetch free FinMind foreign TX futures net OI and TAIEX total margin balance (億元)."""
    since = (datetime.now(TW_TZ) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    token = os.environ.get("FINMIND_TOKEN", "").strip()
    out = {}

    try:
        params = {"dataset": "TaiwanFuturesInstitutionalInvestors", "data_id": "TX", "start_date": since}
        if token:
            params["token"] = token
        url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(params)
        data = json.loads(http_get_text(url, timeout=10, retries=1))
        rows = [
            r for r in (data.get("data") or [])
            if str(r.get("institutional_investors", "")).strip() == "外資"
        ]
        if data.get("status") == 200 and rows:
            rows.sort(key=lambda x: str(x.get("date", "")))
            latest = rows[-1]
            net_oi = int(latest.get("long_open_interest_balance_volume") or 0) - int(
                latest.get("short_open_interest_balance_volume") or 0
            )
            prev_oi = (
                int(rows[-2].get("long_open_interest_balance_volume") or 0)
                - int(rows[-2].get("short_open_interest_balance_volume") or 0)
                if len(rows) >= 2 else None
            )
            out["tx_date"] = str(latest.get("date", ""))
            out["tx_foreign_net_oi"] = net_oi
            out["tx_foreign_chg"] = (net_oi - prev_oi) if prev_oi is not None else None
    except Exception:
        pass

    try:
        params = {"dataset": "TaiwanStockTotalMarginPurchaseShortSale", "start_date": since}
        if token:
            params["token"] = token
        url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(params)
        data = json.loads(http_get_text(url, timeout=10, retries=1))
        rows = [r for r in (data.get("data") or []) if r.get("name") == "MarginPurchaseMoney"]
        if data.get("status") == 200 and rows:
            rows.sort(key=lambda x: str(x.get("date", "")))
            latest = rows[-1]
            today_b = float(latest.get("TodayBalance") or 0) / 1e8
            yes_b = float(latest.get("YesBalance") or 0) / 1e8
            out["margin_date"] = str(latest.get("date", ""))
            out["margin_bal_yi"] = today_b
            out["margin_chg_yi"] = today_b - yes_b
    except Exception:
        pass

    return out if out else None


def estimate_tw_intraday_vol_multiplier(now_tw):
    """Project partial TWSE intraday volume (09:00-13:30 TST, 270 mins) to full-day equivalent.
    Floors elapsed minutes at 15 min and caps multiplier at 8.0x to avoid opening-auction noise.
    Returns 1.0 outside regular TW trading hours or on weekends.
    """
    if now_tw is None or now_tw.weekday() >= 5:
        return 1.0
    mins_since_open = (now_tw.hour - 9) * 60.0 + now_tw.minute + now_tw.second / 60.0
    if mins_since_open <= 0.0 or mins_since_open >= 270.0:
        return 1.0
    elapsed = max(15.0, mins_since_open)
    return min(8.0, 270.0 / elapsed)


def count_trading_days_since(entry_date_str, dates=None, current_date_str=None):
    """Count trading days elapsed strictly after entry_date_str up to latest date."""
    if not entry_date_str:
        return 0
    if dates:
        latest = dates[-1]
        if entry_date_str <= latest:
            return sum(1 for d in dates if d > entry_date_str)
    if current_date_str and entry_date_str < current_date_str:
        try:
            d0 = datetime.strptime(entry_date_str, "%Y-%m-%d").date()
            d1 = datetime.strptime(current_date_str, "%Y-%m-%d").date()
            days = 0
            cur = d0 + timedelta(days=1)
            while cur <= d1:
                if cur.weekday() < 5:
                    days += 1
                cur += timedelta(days=1)
            return days
        except ValueError:
            return 0
    return 0


def calc_peak_since_entry(entry_date_str, entry_cost, date_highs, current_price, entry_peak=None):
    """Compute highest observed price since entry_date_str (inclusive) for deterministic trailing-stop."""
    peak = max(float(entry_cost), float(current_price))
    if entry_peak is not None:
        peak = max(peak, float(entry_peak))
    if entry_date_str and date_highs:
        for dt, hi in date_highs:
            if dt >= entry_date_str and hi is not None and hi > peak:
                peak = float(hi)
    dd_from_peak_pct = ((float(current_price) / peak) - 1.0) * 100.0 if peak > 0 else 0.0
    return peak, dd_from_peak_pct


def calc_snapshot(rows, intraday_vol_mult=1.0):
    close = [r["close"] for r in rows]
    adj = [r["adj"] for r in rows]
    high = [r["high"] for r in rows]
    low = [r["low"] for r in rows]
    vol = [r["vol"] for r in rows]

    ma5_p = sma(close, 5)
    ma20_p = sma(close, 20)
    _, bb_up_p, bb_lo_p, _ = bollinger(close, 20, 2.0)

    ma10 = sma(adj, 10)
    ma20 = sma(adj, 20)
    ma60 = sma(adj, 60)
    ma200 = sma(adj, 200)
    rsi2 = rsi_wilder(adj, 2)
    rsi14 = rsi_wilder(adj, 14)
    _, bb_up, bb_lo, z20 = bollinger(adj, 20, 2.0)
    slope20_score, slope20_r2 = calc_slope_r2(adj, 20)
    slope20_score_prev, slope20_r2_prev = calc_slope_r2(adj[:-1], 20) if len(adj) > 20 else (None, None)
    ewmac, ewmac_prev = calc_carver_ewmac(adj)

    i = len(rows) - 1
    prev_close = close[i - 1] if i >= 1 else close[i]
    day_chg_pct = (close[i] / prev_close - 1.0) * 100.0 if prev_close else 0.0

    vol_window = [v for v in vol[max(0, i - 20) : i] if v > 0]
    avg_vol20 = sum(vol_window) / len(vol_window) if vol_window else 0.0
    mult = max(1.0, float(intraday_vol_mult or 1.0))
    raw_vol_ratio = (vol[i] / avg_vol20) if avg_vol20 > 0 else 0.0
    vol_ratio = (raw_vol_ratio * mult) if vol[i] > 0 else 0.0

    hi_52w = max(high[-252:]) if high else close[i]
    hi_52w_prev = max(high[max(0, i - 252) : i]) if i >= 1 else hi_52w
    hi_120d = max(high[-120:]) if high else close[i]
    hi_60d = max(high[-60:]) if high else close[i]
    lo_20d = min(low[-20:]) if low else close[i]
    dd_52w_pct = (close[i] / hi_52w - 1.0) * 100.0
    prev_dd_52w_pct = ((close[i - 1] / hi_52w_prev - 1.0) * 100.0) if (i >= 1 and hi_52w_prev) else dd_52w_pct
    dd_120d_pct = (close[i] / hi_120d - 1.0) * 100.0
    dd_60d_pct = (close[i] / hi_60d - 1.0) * 100.0
    bias20_pct = ((close[i] / ma20_p[i]) - 1.0) * 100.0 if ma20_p[i] else 0.0

    recent_b20 = [((close[k] / ma20_p[k]) - 1.0) * 100.0 for k in range(max(0, i - 5), i + 1) if ma20_p[k]]
    min_bias20_5d = min(recent_b20) if recent_b20 else bias20_pct
    recent_r14_5 = [rsi14[k] for k in range(max(0, i - 5), i + 1) if rsi14[k] is not None]
    recent_r14_10 = [rsi14[k] for k in range(max(0, i - 10), i + 1) if rsi14[k] is not None]
    recent_r14_15 = [rsi14[k] for k in range(max(0, i - 15), i + 1) if rsi14[k] is not None]

    return {
        "date": rows[i]["date"],
        "dates": [r["date"] for r in rows[-120:]],
        "date_highs": [(r["date"], r["high"]) for r in rows[-120:]],
        "price": close[i],
        "prev_close": prev_close,
        "adj": adj[i],
        "prev_adj": adj[i - 1] if i >= 1 else adj[i],
        "high": high[i],
        "low": low[i],
        "prev_low": low[i - 1] if i >= 1 else low[i],
        "vol": vol[i],
        "avg_vol20": avg_vol20,
        "raw_vol_ratio": raw_vol_ratio,
        "vol_mult": mult,
        "vol_projected": bool(mult > 1.001 and vol[i] > 0),
        "vol_ratio": vol_ratio,
        "day_chg_pct": day_chg_pct,
        "ma5_p": ma5_p[i],
        "ma5_p_prev": ma5_p[i - 1] if i >= 1 else None,
        "ma20_p": ma20_p[i],
        "ma20_p_prev": ma20_p[i - 1] if i >= 1 else None,
        "bb_up_p": bb_up_p[i],
        "bb_lo_p": bb_lo_p[i],
        "bias20_pct": bias20_pct,
        "min_bias20_5d": min_bias20_5d,
        "hi_52w": hi_52w,
        "hi_120d": hi_120d,
        "hi_60d": hi_60d,
        "lo_20d": lo_20d,
        "dd_52w_pct": dd_52w_pct,
        "prev_dd_52w_pct": prev_dd_52w_pct,
        "dd_120d_pct": dd_120d_pct,
        "dd_60d_pct": dd_60d_pct,
        "ma10": ma10[i],
        "ma20": ma20[i],
        "ma60": ma60[i],
        "ma200": ma200[i],
        "ma200_prev": ma200[i - 1] if i >= 1 else None,
        "ma200_history": [(adj[k], ma200[k]) for k in range(len(rows)) if ma200[k] is not None],
        "above_ma200": (adj[i] > ma200[i]) if ma200[i] is not None else None,
        "ma20_prev": ma20[i - 1] if i >= 1 else None,
        "ma60_prev": ma60[i - 1] if i >= 1 else None,
        "rsi2": rsi2[i],
        "rsi14": rsi14[i],
        "rsi14_prev": rsi14[i - 1] if i >= 1 else None,
        "min_rsi14_5d": min(recent_r14_5) if recent_r14_5 else (rsi14[i] or 50.0),
        "min_rsi14_10d": min(recent_r14_10) if recent_r14_10 else (rsi14[i] or 50.0),
        "min_rsi14_15d": min(recent_r14_15) if recent_r14_15 else (rsi14[i] or 50.0),
        "bb_lo": bb_lo[i],
        "bb_up": bb_up[i],
        "z20": z20[i],
        "slope20_score": slope20_score,
        "slope20_r2": slope20_r2,
        "slope20_score_prev": slope20_score_prev,
        "slope20_r2_prev": slope20_r2_prev,
        "ewmac": ewmac,
        "ewmac_prev": ewmac_prev,
    }


def get_ig_oas(cfg, lqd_rows, ief_rows, cutoff_date=None):
    fred_bps, fred_date = fetch_fred_ig_oas(cutoff_date=cutoff_date)
    if fred_bps is not None:
        return fred_bps, f"FRED {fred_date}"

    cs = cfg["credit_spread"]
    anchor_date = cs["anchor_date"]
    anchor_bps = float(cs["anchor_ig_oas_bps"])
    d_lqd = float(cs.get("lqd_duration", 8.3))
    d_ief = float(cs.get("ief_duration", 7.2))
    dur_ratio = d_lqd / d_ief

    lqd_anchor = next((r["adj"] for r in reversed(lqd_rows) if r["date"] <= anchor_date), lqd_rows[-1]["adj"])
    ief_anchor = next((r["adj"] for r in reversed(ief_rows) if r["date"] <= anchor_date), ief_rows[-1]["adj"])
    lqd_ret = math.log(lqd_rows[-1]["adj"] / lqd_anchor) if lqd_anchor > 0 else 0.0
    ief_ret = math.log(ief_rows[-1]["adj"] / ief_anchor) if ief_anchor > 0 else 0.0
    delta_bps = -((lqd_ret - dur_ratio * ief_ret) / d_lqd) * 10000.0
    return round(max(30.0, anchor_bps + delta_bps), 1), "LQD/IEF估算"


def prem_str(twse_nav, code, max_abs=None):
    info = twse_nav.get(code)
    if not info or info.get("premium_pct") is None:
        return "折溢價N/A", None
    p = info["premium_pct"]
    tag = ""
    if max_abs is not None:
        tag = "✅" if abs(p) <= max_abs else f"⚠️超±{max_abs:.1f}%"
    return f"折溢價{p:+.2f}%{tag}", p


def holding_units(cfg, code):
    return sum(float(h["units"]) for h in cfg.get("holdings", []) if h["code"] == code)


def get_nhi_lot_status(cfg, code, spec=None):
    """Compute held lots vs NHI 2.11% safe max lots (uses conservative max of holdings and spec.held_lots)."""
    spec = spec or cfg.get("custom_strategies", {}).get(code, {})
    max_lots = float(spec.get("nhi_safe_max_lots", 0) or 0)
    held_from_holdings = holding_units(cfg, code) / 1000.0
    held_from_spec = float(spec.get("held_lots", 0) or 0)
    held_lots = max(held_from_holdings, held_from_spec)
    rem_lots = max(0.0, max_lots - held_lots) if max_lots > 0 else 0.0
    capped = bool(max_lots > 0 and held_lots >= max_lots)
    return {
        "held_lots": held_lots,
        "max_lots": max_lots,
        "rem_lots": rem_lots,
        "capped": capped,
    }


def _build_tw_buy_alert(code, p_val, max_abs, level, key_suffix, headline, detail):
    """Build a TW ETF buy alert with a hard premium gate (never fire urgent buy above +max_abs%)."""
    if max_abs is not None and p_val is not None:
        max_f = float(max_abs)
        if p_val > max_f:
            return {
                "level": 3,
                "key_suffix": f"{key_suffix}:PREM_BLOCKED",
                "code": code,
                "blocked": True,
                "block_reason": f"溢價{p_val:+.2f}%>+{max_f:.2f}%",
                "headline": f"🛑 {code} 達買點但溢價超標 ({p_val:+.2f}% > +{max_f:.2f}%) 暫緩買進！",
                "detail": f"原訊號：{headline}｜{detail}",
            }
        if p_val < -max_f:
            detail = f"{detail}｜⚠️深度折價({p_val:+.2f}%)請核對即時淨值並用限價單"
    return {
        "level": level,
        "key_suffix": key_suffix,
        "code": code,
        "headline": headline,
        "detail": detail,
    }


def calc_0050_dynamic_dca(s50):
    """Compute 0050 dynamic weekly DCA multiplier (1x/2x/3x) based on MA20/MA60 trend depth.
    10-year empirical backtest (2017-2026): 3Y rolling avg return +91.57% (100% win rate, 100% deployed).
    """
    ma60 = s50.get("ma60")
    ma20_p = s50.get("ma20_p")
    if ma60 and s50["adj"] < ma60:
        return 3, "🔥破季線 3x 加速區"
    if ma20_p and s50["price"] < ma20_p:
        return 2, "⚡破月線 2x 加碼區"
    return 1, "✅均線上 1x 基準扣"


def compute_ma200_hysteresis_state(history, buf_pct=1.5, confirm_days=2):
    """Deterministic MA200 hysteresis state machine (Zero-Lookahead).
    23.5Y (2004-2026) & 17Y pure 0050.TW #1 net-of-cost champion (±1.5% + 2-day confirm):
    cuts switches by 70%-73% (~1.5-1.7/yr) while maximizing net CAGR (15.56% / 19.28%) & Sharpe.
    """
    valid = [(float(a), float(m)) for a, m in (history or []) if a is not None and m is not None and a > 0 and m > 0]
    if not valid:
        return {
            "on": False, "prev_on": False,
            "crossed_on": False, "crossed_off": False,
            "streak_on": 0, "streak_off": 0,
        }
    buf = max(0.0, float(buf_pct)) / 100.0
    need = max(1, int(confirm_days))
    state_on = (valid[0][0] > valid[0][1])
    prev_on = state_on
    streak_on = 0
    streak_off = 0
    for a_v, m_v in valid[1:]:
        prev_on = state_on
        hi = m_v * (1.0 + buf)
        lo = m_v * (1.0 - buf)
        if not state_on:
            streak_on = (streak_on + 1) if (a_v > hi) else 0
            streak_off = 0
            if streak_on >= need:
                state_on = True
                streak_on = 0
        else:
            streak_off = (streak_off + 1) if (a_v < lo) else 0
            streak_on = 0
            if streak_off >= need:
                state_on = False
                streak_off = 0
    return {
        "on": state_on,
        "prev_on": prev_on,
        "crossed_on": bool(state_on and not prev_on),
        "crossed_off": bool((not state_on) and prev_on),
        "streak_on": streak_on,
        "streak_off": streak_off,
    }


def calc_0050_core_leverage_status(s50, target_00685l_pct=30, buf_pct=1.5, confirm_days=2):
    """Evaluate 70% 0050 + 30% 00685L MA200 hysteresis core-leverage switch (±1.5% + 2-day confirm)."""
    ma200 = s50.get("ma200")
    ma200_prev = s50.get("ma200_prev")
    adj = s50["adj"]
    prev_adj = s50.get("prev_adj")
    lev_pct = int(target_00685l_pct)
    spot_pct = 100 - lev_pct
    buf = max(0.0, float(buf_pct))
    need = max(1, int(confirm_days))

    hist = s50.get("ma200_history")
    if hist and len(hist) >= 2:
        hs = compute_ma200_hysteresis_state(hist, buf_pct=buf, confirm_days=need)
    elif ma200 and ma200_prev and prev_adj is not None:
        hs = compute_ma200_hysteresis_state([(prev_adj, ma200_prev), (adj, ma200)], buf_pct=buf, confirm_days=need)
    else:
        on_simple = bool(ma200 and adj > ma200)
        hs = {
            "on": on_simple, "prev_on": on_simple,
            "crossed_on": False, "crossed_off": False,
            "streak_on": 0, "streak_off": 0,
        }

    on = hs["on"]
    on_price = ma200 * (1.0 + buf / 100.0) if ma200 else None
    off_price = ma200 * (1.0 - buf / 100.0) if ma200 else None
    dist_pct = ((adj / ma200 - 1.0) * 100.0) if ma200 else 0.0
    dist_on_pct = ((adj / on_price - 1.0) * 100.0) if on_price else 0.0

    if on:
        prog = f"（⚠️已破關機線 {hs['streak_off']}/{need} 日）" if hs["streak_off"] > 0 else ""
        off_s = f"{off_price:.2f}" if off_price else "N/A"
        label = f"🚀ON（{spot_pct}% 0050+{lev_pct}% 00685L｜關機線<{off_s}連{need}日{prog}）"
    else:
        prog = f"（🔥已站開機線 {hs['streak_on']}/{need} 日）" if hs["streak_on"] > 0 else ""
        on_s = f"{on_price:.2f}" if on_price else "N/A"
        label = f"🛡️OFF（100% 0050現貨｜開機線>{on_s}連{need}日，差{dist_on_pct:+.1f}%{prog}）"

    return {
        "on": on,
        "crossed_on": hs["crossed_on"],
        "crossed_off": hs["crossed_off"],
        "streak_on": hs["streak_on"],
        "streak_off": hs["streak_off"],
        "buf_pct": buf,
        "confirm_days": need,
        "on_price": on_price,
        "off_price": off_price,
        "dist_ma200_pct": dist_pct,
        "spot_pct": spot_pct,
        "lev_pct": lev_pct,
        "label": label,
    }


def evaluate_custom_tw_strategies(cfg, snaps, twse_nav, total_twd, is_friday, weekday=None):
    alerts = []
    cs = cfg.get("custom_strategies", {})

    # 1. Core TW index ETF (e.g. 0050) — Ultimate Growth Engine (Dynamic DCA + Aggressive Pullbacks + MA200 70/30 Switch)
    if "0050" in cs and "0050" in snaps:
        s50, c50 = snaps["0050"], cs["0050"]
        max_p50 = c50.get("max_abs_premium_pct", 0.30)
        p50_txt, p50_val = prem_str(twse_nav, "0050", max_p50)
        matched_tier = None
        for t in sorted(c50.get("tiers", []), key=lambda x: x["price"]):
            if s50["price"] <= t["price"]:
                matched_tier = t
                break
        if matched_tier:
            shares_note = f"買 {matched_tier['shares']:,} 股（約 {matched_tier['est_twd']/10000:.1f} 萬）" if matched_tier.get("shares") else "股災大額加碼區"
            alerts.append(_build_tw_buy_alert(
                "0050", p50_val, max_p50, 5, f"0050:TIER_{matched_tier['price']}",
                f"🔥 0050 到價觸發【{matched_tier['tier']}】≤ {matched_tier['price']}",
                f"現價 {s50['price']:.2f}（{p50_txt}）｜計畫：{shares_note}",
            ))
        elif c50.get("tiers"):
            t2 = c50["tiers"][0]
            dist_pct = (s50["price"] / t2["price"] - 1.0) * 100.0
            if 0 < dist_pct <= c50.get("near_alert_pct", 1.5):
                alerts.append({
                    "level": 3, "key_suffix": "0050:NEAR_T2", "code": "0050",
                    "headline": f"👀 0050 接近【{t2['tier']}】{t2['price']}（差 {dist_pct:.2f}%）",
                    "detail": f"現價 {s50['price']:.2f}（{p50_txt}），準備低接 {t2['shares']:,} 股",
                })

        vol_tag = f"{s50['vol_ratio']:.2f}x(盤中推估)" if s50.get("vol_projected") else f"{s50['vol_ratio']:.2f}x"
        if s50["bias20_pct"] <= c50.get("deep_floor_bias20_pct", -6.0) and s50["vol_ratio"] >= c50.get("deep_floor_vol_mult", 1.5):
            alerts.append(_build_tw_buy_alert(
                "0050", p50_val, max_p50, 5, "0050:DEEP_FLOOR_VOL",
                "🚨 0050 深度抄底加強訊號【月乖離≤-6%＋1.5x爆量】(120D勝率90%)！",
                f"現價 {s50['price']:.2f}｜月乖離 {s50['bias20_pct']:+.2f}%、量比 {vol_tag}｜{p50_txt}",
            ))
        elif s50["bias20_pct"] <= c50.get("floor_bias20_min_pct", -4.89) and s50["rsi14"] is not None and s50["rsi14"] < c50.get("floor_rsi14_max", 35.0):
            alerts.append(_build_tw_buy_alert(
                "0050", p50_val, max_p50, 4, "0050:FLOOR_RSI",
                "🟢 0050 地板線＋RSI超賣訊號（120D勝率76.9%）",
                f"現價 {s50['price']:.2f}｜月乖離 {s50['bias20_pct']:+.2f}%、RSI14={s50['rsi14']:.1f}<35｜{p50_txt}",
            ))
        elif (
            s50["min_rsi14_10d"] < c50.get("floor_rsi14_max", 35.0)
            and s50["ma5_p"] is not None
            and s50["ma5_p_prev"] is not None
            and s50["price"] > s50["ma5_p"]
            and s50["prev_close"] <= s50["ma5_p_prev"]
        ):
            alerts.append(_build_tw_buy_alert(
                "0050", p50_val, max_p50, 5, "0050:V4_FLOOR_RECLAIM_MA5",
                "🔥 0050 V4右側止跌確認買點（60D勝率70.8%｜120D勝率82.6%）！",
                f"近10日RSI14低點{s50['min_rsi14_10d']:.1f}<35後站回MA5({s50['ma5_p']:.2f})，平均回撤僅-5.9%｜{p50_txt}",
            ))

        # Option 2 Pillar 1: Weekly Dynamic DCA Multiplier (1x/2x/3x) + Bond-Dividend Flywheel
        dca_mult, dca_lbl = calc_0050_dynamic_dca(s50)
        dca_weekday = int(c50.get("weekly_dca_weekday", 0))
        if weekday is not None and weekday == dca_weekday:
            ma20_s = f"{s50['ma20_p']:.2f}" if s50.get("ma20_p") else "N/A"
            ma60_s = f"{s50['ma60']:.2f}" if s50.get("ma60") else "N/A"
            alerts.append({
                "level": 4 if dca_mult >= 2 else 3,
                "key_suffix": f"0050:WEEKLY_DCA_{dca_mult}X",
                "code": "0050",
                "headline": f"📅 0050 本週動態週扣倍率：【{dca_mult}x】{dca_lbl}",
                "detail": f"現價 {s50['price']:.2f}（MA20={ma20_s} / MA60={ma60_s}｜{p50_txt}）｜TISA續扣＋債息全數導流買0050（10年實證3Y報酬+91.6%）",
            })

        # Option 2 Pillar 2: High-Frequency Aggressive 0050 Entry Signals (all protected by ±0.3% premium hard-gate)
        if c50.get("agg_enabled", True):
            # 2a) Bull-regime sharp pullback (MA200+ & RSI2 < 10 -> 8.7x/yr, 1Y win 79.7%, 20D MDD -3.0%)
            rsi2_max = float(c50.get("agg_rsi2_max", 10.0))
            if s50.get("above_ma200") is True and s50.get("rsi2") is not None and s50["rsi2"] < rsi2_max:
                alerts.append(_build_tw_buy_alert(
                    "0050", p50_val, max_p50, 5, "0050:AGG_BULL_RSI2",
                    f"🔥 0050 激進多頭急殺狙擊【年線上＋RSI2<{rsi2_max:.0f}】(1Y勝率79.7%/均+31.1%)！",
                    f"現價 {s50['price']:.2f} > 年線({s50['ma200']:.2f})、RSI2={s50['rsi2']:.1f}｜20D平均回撤僅-3.0%｜{p50_txt}",
                ))

            # 2b) Right-side MA20 reclaim with momentum (Close > MA20 & RSI14 >= 50 -> 6.6x/yr, 1Y win 82.0%, 20D MDD -2.8%)
            rsi14_min = float(c50.get("agg_reclaim_ma20_rsi14_min", 50.0))
            if (
                s50.get("ma20_p") is not None
                and s50.get("ma20_p_prev") is not None
                and s50.get("rsi14") is not None
                and s50.get("rsi14_prev") is not None
            ):
                now_ok = (s50["price"] > s50["ma20_p"] and s50["rsi14"] >= rsi14_min)
                prev_ok = (s50["prev_close"] > s50["ma20_p_prev"] and s50["rsi14_prev"] >= rsi14_min)
                if now_ok and not prev_ok:
                    alerts.append(_build_tw_buy_alert(
                        "0050", p50_val, max_p50, 5, "0050:AGG_RECLAIM_MA20",
                        f"🔥 0050 右側站回月線確認買點【Close>MA20＋RSI14≥{rsi14_min:.0f}】(1Y勝率82.0%)！",
                        f"現價 {s50['price']:.2f} > MA20({s50['ma20_p']:.2f})、RSI14={s50['rsi14']:.1f}｜20D平均回撤僅-2.8%｜{p50_txt}",
                    ))

            # 2c) Dynamic 52W-High Drawdown Ladder (-5% / -8% / -10% / -15% / -20%) — fires ONLY on fresh downward cross
            dd_tiers = sorted(float(x) for x in c50.get("dd52w_tiers", [-5.0, -8.0, -10.0, -15.0, -20.0]))
            dd_now = s50["dd_52w_pct"]
            dd_prev = s50.get("prev_dd_52w_pct", dd_now)
            for th in dd_tiers:
                if dd_now <= th and dd_prev > th:
                    alerts.append(_build_tw_buy_alert(
                        "0050", p50_val, max_p50, 5, f"0050:DD52W_{int(abs(th))}",
                        f"🔥 0050 跌破 52 週高點回撤 {th:.0f}% 動態加碼線（1Y勝率89%+）！",
                        f"現價 {s50['price']:.2f}（52W高 {s50['hi_52w']:.2f}、回撤 {dd_now:+.2f}%）｜自動適應除息與多頭高點｜{p50_txt}",
                    ))
                    break

        # Option 2 Pillar 3: Ultimate Growth MA200 Hysteresis Core-Leverage Switch (70% 0050 + 30% 00685L, ±1.5% + 2d confirm)
        if c50.get("core_lev_enabled", True):
            lev_pct = int(c50.get("core_lev_target_00685l_pct", 30))
            buf_pct = float(c50.get("core_lev_buffer_pct", 1.5))
            confirm_days = int(c50.get("core_lev_confirm_days", 2))
            lev_st = calc_0050_core_leverage_status(
                s50, target_00685l_pct=lev_pct, buf_pct=buf_pct, confirm_days=confirm_days
            )
            p685_txt_l, p685_l = prem_str(twse_nav, "00685L")
            hard_p685 = float(cs.get("00685L", {}).get("hard_stop_premium_pct", 0.80))
            lev_prem_blocked = (p685_l is not None and p685_l > hard_p685)
            on_px_s = f"{lev_st['on_price']:.2f}" if lev_st.get("on_price") else "N/A"
            off_px_s = f"{lev_st['off_price']:.2f}" if lev_st.get("off_price") else "N/A"
            if lev_st["crossed_on"]:
                if lev_prem_blocked:
                    alerts.append({
                        "level": 3,
                        "key_suffix": "0050:CORE_LEV_ON:PREM_BLOCKED",
                        "code": "0050/00685L",
                        "blocked": True,
                        "block_reason": f"00685L溢價{p685_l:+.2f}%>{hard_p685:.1f}%",
                        "headline": f"🛑【終極成長開關 ON 但 00685L 溢價超標暫緩】({p685_l:+.2f}% > +{hard_p685:.1f}%)",
                        "detail": f"0050({s50['price']:.2f}) 連{confirm_days}日站穩年線+{buf_pct:.1f}%({on_px_s})，待 00685L 溢價回落再切換 {lev_st['spot_pct']}/{lev_st['lev_pct']}",
                    })
                else:
                    alerts.append({
                        "level": 5,
                        "key_suffix": "0050:CORE_LEV_ON",
                        "code": "0050/00685L",
                        "headline": f"🚀【終極成長開關 ON】0050 連{confirm_days}日站穩年線+{buf_pct:.1f}%！啟動 {lev_st['spot_pct']}% 0050 + {lev_st['lev_pct']}% 00685L",
                        "detail": f"0050 現價 {s50['price']:.2f} > 開機線({on_px_s})｜00685L {p685_txt_l}｜23.5年實證 26.69x / 切換-73%",
                    })
            elif lev_st["crossed_off"]:
                alerts.append({
                    "level": 5,
                    "key_suffix": "0050:CORE_LEV_OFF",
                    "code": "0050/00685L",
                    "headline": f"🛡️【終極成長開關 OFF】0050 連{confirm_days}日跌破年線-{buf_pct:.1f}%！將 {lev_st['lev_pct']}% 00685L 切回 100% 0050 現貨",
                    "detail": f"0050 現價 {s50['price']:.2f} < 關機線({off_px_s})｜關閉槓桿避開空頭 2 倍波動耗損",
                })

    # 2. High-dividend target ETFs (00713, 00878) — Static targets + Dynamic 52W-high drawdown (-5/-8/-10%) + NHI 2.11% auto-cap guardrail
    for div_code in ("00713", "00878"):
        if div_code not in cs or div_code not in snaps:
            continue
        sd, cd = snaps[div_code], cs[div_code]
        max_pd = cd.get("max_abs_premium_pct", 0.30)
        pd_txt, pd_val = prem_str(twse_nav, div_code, max_pd)
        nhi = get_nhi_lot_status(cfg, div_code, cd)
        dca_m, dca_lbl = calc_0050_dynamic_dca(sd)
        rem_lots = nhi["rem_lots"]
        nhi_note = f"免二代健保尚有 {rem_lots:g} 張空間" if nhi["max_lots"] > 0 else ""

        def _append_div_buy(level, key_suffix, headline, detail):
            if nhi["capped"]:
                alerts.append({
                    "level": 3,
                    "key_suffix": f"{key_suffix}:NHI_CAPPED",
                    "code": div_code,
                    "blocked": True,
                    "block_reason": f"已達免二代健保上限({nhi['held_lots']:g}/{nhi['max_lots']:g}張)",
                    "headline": f"🛑 {div_code} 達買點但已達免二代健保上限 ({nhi['held_lots']:g}/{nhi['max_lots']:g} 張) 自動停買！",
                    "detail": f"原訊號：{headline}｜新資金與股息改導流 0050（免補充保費紀律）",
                })
                return
            alerts.append(_build_tw_buy_alert(div_code, pd_val, max_pd, level, key_suffix, headline, detail))

        for tp in sorted(cd.get("target_prices", []), key=lambda x: x["price"]):
            if sd["price"] <= tp["price"]:
                rsi_ok = sd["rsi14"] is not None and sd["rsi14"] < cd.get("confirm_rsi14", 32.0)
                rsi_bonus = f"＋✅RSI14={sd['rsi14']:.1f}<32雙確認(1Y勝率94%~100%)" if rsi_ok else f"（RSI14={sd['rsi14']:.1f}，建議小批分進）"
                _append_div_buy(
                    5 if rsi_ok else 4,
                    f"{div_code}:TGT_{tp['price']}",
                    f"🔥 {div_code} 到價觸發【{tp['label']}】≤ {tp['price']}",
                    f"現價 {sd['price']:.2f}（{pd_txt}）｜{nhi_note} {rsi_bonus}".strip(),
                )
                break
        else:
            if not nhi["capped"] and cd.get("target_prices"):
                t1 = cd["target_prices"][0]["price"]
                dist = (sd["price"] / t1 - 1.0) * 100.0
                if 0 < dist <= 1.5:
                    alerts.append({
                        "level": 3, "key_suffix": f"{div_code}:NEAR_T1", "code": div_code,
                        "headline": f"👀 {div_code} 接近左側目標價 {t1}（差 {dist:.2f}%）",
                        "detail": f"現價 {sd['price']:.2f}（{pd_txt}）｜RSI14={sd['rsi14']:.1f}｜{nhi_note}",
                    })

        # Dynamic 52W-high drawdown ladder (-5% / -8% / -10%) — fires ONLY on fresh downward cross (1Y win 94%~100%)
        if cd.get("dd52w_enabled", True):
            dd_tiers = sorted(float(x) for x in cd.get("dd52w_tiers", [-5.0, -8.0, -10.0]))
            dd_now = sd["dd_52w_pct"]
            dd_prev = sd.get("prev_dd_52w_pct", dd_now)
            for th in dd_tiers:
                if dd_now <= th and dd_prev > th:
                    rsi_ok = sd["rsi14"] is not None and sd["rsi14"] < cd.get("confirm_rsi14", 32.0)
                    _append_div_buy(
                        5 if (th <= -8.0 or rsi_ok) else 4,
                        f"{div_code}:DD52W_{int(abs(th))}",
                        f"🔥 {div_code} 跌破 52 週高點回撤 {th:.0f}% 動態加碼線（1Y勝率100%）！",
                        f"現價 {sd['price']:.2f}（52W高 {sd['hi_52w']:.2f}、回撤 {dd_now:+.2f}%｜{pd_txt}）｜{nhi_note}｜自動適應季配除息",
                    )
                    break

        # Monday dynamic DCA multiplier reminder (only when below MA20/MA60 & still below NHI cap)
        dca_wd = int(cd.get("weekly_dca_weekday", 0))
        if weekday is not None and weekday == dca_wd and (not nhi["capped"]) and dca_m >= 2:
            alerts.append({
                "level": 3,
                "key_suffix": f"{div_code}:WEEKLY_DCA_{dca_m}X",
                "code": div_code,
                "headline": f"📅 {div_code} 本週動態倍率：【{dca_m}x】{dca_lbl}（{nhi_note}）",
                "detail": f"現價 {sd['price']:.2f}（距52W高 {sd['dd_52w_pct']:+.1f}%｜{pd_txt}）｜在免健保張數內分批佈局，領息導流 0050",
            })

    # 3. Satellite active income ETF (00406A)
    if "00406A" in cs and "00406A" in snaps:
        s406, c406 = snaps["00406A"], cs["00406A"]
        p406_txt, p406 = prem_str(twse_nav, "00406A")
        val_406 = holding_units(cfg, "00406A") * s406["price"]
        pct_total = (val_406 / total_twd * 100.0) if total_twd > 0 else 0.0
        if p406 is not None and p406 > c406.get("no_chase_premium_pct", 1.0):
            alerts.append({
                "level": 4, "key_suffix": "00406A:PREM_HIGH", "code": "00406A",
                "headline": f"🛑 00406A 盤中溢價紅線 ({p406:+.2f}% > +1.0%) 絕不追價",
                "detail": f"現價 {s406['price']:.2f}｜佔總資產 {pct_total:.2f}%（上限 3%～5%）",
            })
        if pct_total > c406.get("max_total_asset_pct", 5.0):
            alerts.append({
                "level": 4, "key_suffix": "00406A:WEIGHT_CAP", "code": "00406A",
                "headline": f"⚠️ 00406A 比重超過總資產上限 ({pct_total:.2f}% > 5%)",
                "detail": f"目前市值 NT${val_406:,.0f}，建議維持不加碼領息或適度平衡",
            })
        if is_friday and c406.get("friday_tdcc_reminder"):
            alerts.append({
                "level": 3, "key_suffix": "00406A:FRIDAY_TDCC", "code": "00406A",
                "headline": "📅 週五提醒：檢視 00406A TDCC 千張大戶籌碼",
                "detail": f"現價 {s406['price']:.2f}（{p406_txt}）｜目前佔總資產 {pct_total:.2f}%（安全區 3%～5%）",
            })

    # 4. Tactical leveraged swing ETF (00685L)
    if "00685L" in cs and "00685L" in snaps and "0050" in snaps:
        s685, c685, s50 = snaps["00685L"], cs["00685L"], snaps["0050"]
        p685_txt, p685 = prem_str(twse_nav, "00685L")
        hard_prem = c685.get("hard_stop_premium_pct", 0.80)
        prem_blocked = (p685 is not None and p685 > hard_prem)
        prem_warn = (p685 is not None and p685 > c685.get("safe_premium_pct", 0.50))
        prem_note = (
            f"🛑溢價{p685:+.2f}%>{hard_prem:.1f}%強制停手！" if prem_blocked
            else (f"⚠️溢價{p685:+.2f}%超0.5%安全線" if prem_warn else p685_txt)
        )
        r2_min = float(c685.get("slope_r2_min", 0.25))
        sc685, r2_685 = s685.get("slope20_score"), s685.get("slope20_r2")
        sc685_p, r2_685_p = s685.get("slope20_score_prev"), s685.get("slope20_r2_prev")
        ew685, ew685_p = s685.get("ewmac"), s685.get("ewmac_prev")
        trend_tag = format_trend_tag(sc685, r2_685, r2_min=r2_min)
        ew_str = f"｜EWMAC {ew685:+.1f}({format_ewmac_tag(ew685)})" if ew685 is not None else ""
        trend_note = (
            f"斜率×R² {sc685:+.1f}% (R²={r2_685:.2f} {trend_tag}){ew_str}"
            if sc685 is not None and r2_685 is not None else f"斜率×R² N/A{ew_str}"
        )
        reclaim_ma5 = (
            s685["ma5_p"] is not None
            and s685["ma5_p_prev"] is not None
            and s685["price"] > s685["ma5_p"]
            and s685["prev_close"] <= s685["ma5_p_prev"]
        )
        if s50["ma60"] and s50["adj"] > s50["ma60"] and s50["min_bias20_5d"] <= c685.get("track_a_0050_bias20_pct", -3.0) and reclaim_ma5:
            alerts.append({
                "level": 3 if prem_blocked else 5,
                "key_suffix": "00685L:V3_TRACK_A:PREM_BLOCKED" if prem_blocked else "00685L:V3_TRACK_A",
                "code": "00685L",
                "blocked": prem_blocked,
                "block_reason": f"溢價{p685:+.2f}%>{hard_prem:.1f}%" if prem_blocked else None,
                "headline": "🛑 00685L 多頭右側買點觸發但溢價超標停手！" if prem_blocked else "🔥 00685L V3多頭右側買點（5年勝率72.7%｜預算10萬）！",
                "detail": f"0050站穩季線拉回({s50['min_bias20_5d']:+.1f}%)＋00685L站回MA5({s685['ma5_p']:.2f})｜{trend_note}｜設-10%硬停損／峰回-12%移動停利(PF 1.89)｜{prem_note}",
            })
        elif s50["min_rsi14_5d"] < c685.get("track_b_0050_rsi14", 32.0) and reclaim_ma5:
            alerts.append({
                "level": 3 if prem_blocked else 5,
                "key_suffix": "00685L:V3_TRACK_B:PREM_BLOCKED" if prem_blocked else "00685L:V3_TRACK_B",
                "code": "00685L",
                "blocked": prem_blocked,
                "block_reason": f"溢價{p685:+.2f}%>{hard_prem:.1f}%" if prem_blocked else None,
                "headline": "🛑 00685L 恐慌反轉觸發但溢價超標停手！" if prem_blocked else "🔥 00685L V3恐慌右側反轉買點（預算10萬）！",
                "detail": f"0050近5日RSI14低點{s50['min_rsi14_5d']:.1f}<32＋00685L翻紅站回MA5({s685['ma5_p']:.2f})｜{trend_note}｜設-10%硬停損／峰回-12%移動停利(PF 1.89)｜{prem_note}",
            })

        # Secondary trend-quality confirmations (advisory level=3, never compete with primary V3 entry triggers)
        bull_now = (sc685 is not None and r2_685 is not None and sc685 > 0.0 and r2_685 >= r2_min)
        bull_prev = (sc685_p is not None and r2_685_p is not None and sc685_p > 0.0 and r2_685_p >= r2_min)
        if bull_now and not bull_prev and s685["ma20_p"] and s685["price"] > s685["ma20_p"]:
            alerts.append({
                "level": 3,
                "key_suffix": "00685L:SLOPE_R2_TREND:PREM_BLOCKED" if prem_blocked else "00685L:SLOPE_R2_TREND",
                "code": "00685L",
                "blocked": prem_blocked,
                "headline": "🛑 00685L 斜率×R²轉強但溢價超標停手！" if prem_blocked else "🧭 00685L 趨勢輔助確認：20日斜率×R²轉強（供波段加分參考）",
                "detail": f"現價 {s685['price']:.2f} > MA20({s685['ma20_p']:.2f})｜{trend_note}｜{prem_note}",
            })

        if ew685 is not None and ew685_p is not None and ew685 > 0.0 and ew685_p <= 0.0:
            alerts.append({
                "level": 3,
                "key_suffix": "00685L:EWMAC_BULL:PREM_BLOCKED" if prem_blocked else "00685L:EWMAC_BULL",
                "code": "00685L",
                "blocked": prem_blocked,
                "headline": "🛑 00685L Carver EWMAC翻正但溢價超標停手！" if prem_blocked else f"🧭 00685L 趨勢輔助確認：Carver多週期EWMAC翻正 ({ew685:+.1f})",
                "detail": f"現價 {s685['price']:.2f}｜{trend_note}（低換手波段趨勢輔助）｜{prem_note}",
            })

        entry_cost = c685.get("entry_cost")
        if entry_cost:
            gain_pct = (s685["price"] / float(entry_cost) - 1.0) * 100.0
            hard_stop = float(c685.get("hard_stop_loss_pct", -10.0))
            trail_stop = float(c685.get("trailing_stop_from_peak_pct", -12.0))
            dead_money_days = int(c685.get("dead_money_stop_days", 25))
            wave_max_days = int(c685.get("wave_hold_trading_days", 60))
            held_days = count_trading_days_since(c685.get("entry_date"), s685.get("dates"), s685.get("date"))
            peak_p, dd_from_peak = calc_peak_since_entry(
                c685.get("entry_date"), entry_cost, s685.get("date_highs"), s685["price"], c685.get("entry_peak")
            )
            trail_armed = (held_days >= 5 or c685.get("entry_peak") is not None)
            if gain_pct <= hard_stop:
                alerts.append({
                    "level": 5, "key_suffix": "00685L:HARD_STOP", "code": "00685L",
                    "headline": f"🚨 00685L 觸發硬停損紅線 ({gain_pct:+.1f}% ≤ {hard_stop:.0f}%)！立即離場",
                    "detail": f"現價 {s685['price']:.2f} vs 成本 {entry_cost}｜嚴守紀律避免2倍槓桿套牢耗損",
                })
            elif trail_armed and peak_p > float(entry_cost) and dd_from_peak <= trail_stop:
                alerts.append({
                    "level": 5, "key_suffix": "00685L:TRAILING_STOP", "code": "00685L",
                    "headline": f"💰 00685L 觸發高點回撤移動停利 ({dd_from_peak:+.1f}% ≤ {trail_stop:.0f}%｜波段 {gain_pct:+.1f}%)！全數出場",
                    "detail": f"現價 {s685['price']:.2f} vs 進場後高點 {peak_p:.2f}（成本 {entry_cost}｜持有 {held_days} 交易日）｜讓獲利奔跑、守住波段利潤（實證PF 1.89）",
                })
            elif c685.get("entry_date") and held_days >= wave_max_days:
                alerts.append({
                    "level": 5, "key_suffix": "00685L:WAVE_60D_EXIT", "code": "00685L",
                    "headline": f"💰 00685L 完成 {wave_max_days} 日波段週期（持有 {held_days} 交易日｜報酬 {gain_pct:+.1f}%）！鎖定獲利轉回 0050",
                    "detail": f"進場日 {c685['entry_date']}、現價 {s685['price']:.2f} vs 成本 {entry_cost}（實證60D波段均賺+14.8% / PF 3.15）",
                })
            elif c685.get("entry_date") and held_days >= dead_money_days and gain_pct <= 2.0:
                alerts.append({
                    "level": 5, "key_suffix": "00685L:TIME_STOP", "code": "00685L",
                    "headline": f"⏰ 00685L 觸發 {dead_money_days} 日橫盤時間停損（持有 {held_days} 交易日｜報酬 {gain_pct:+.1f}%）！紀律離場",
                    "detail": f"進場日 {c685['entry_date']}、現價 {s685['price']:.2f} vs 成本 {entry_cost}｜橫盤無利潤時離場避開2倍波動耗損（獲利單則續抱至移動停利）",
                })
            elif ew685 is not None and ew685_p is not None and ew685 < 0.0 and ew685_p >= 0.0 and held_days >= 10:
                alerts.append({
                    "level": 4, "key_suffix": "00685L:EWMAC_BEAR", "code": "00685L",
                    "headline": f"🔴 00685L Carver多週期EWMAC翻負 ({ew685:+.1f}｜報酬 {gain_pct:+.1f}%)，建議減碼／嚴守移動停利",
                    "detail": f"現價 {s685['price']:.2f} vs 高點 {peak_p:.2f}（成本 {entry_cost}）｜{trend_note}，多週期趨勢共振轉弱",
                })
            elif sc685 is not None and r2_685 is not None and sc685 < 0.0 and r2_685 >= r2_min:
                alerts.append({
                    "level": 4, "key_suffix": "00685L:SLOPE_R2_EXIT", "code": "00685L",
                    "headline": f"🔴 00685L 20日斜率×R² 趨勢轉空 ({gain_pct:+.1f}%)，留意減碼／停損",
                    "detail": f"現價 {s685['price']:.2f} vs 高點 {peak_p:.2f}（成本 {entry_cost}）｜{trend_note}，避免槓桿趨勢下殺擴大回撤",
                })

    # 5. Zero-latency TWSE ETF deep-discount bargain scanner (reuses all_etf.txt)
    # Strictly whitelist ONLY TW ETFs with active planned buy ladders/targets (e.g. 0050/00713/00878);
    # NEVER trigger bargain-buy alerts on long-duration bonds (00931B/00687B), no-add satellites (00406A),
    # FX-unhedged short bonds (00864B), leveraged ETFs (00685L), or green-light IG bonds (00937B/00933B).
    buy_eligible_tw = [
        code for code, spec in cs.items()
        if str(spec.get("yf_symbol", "")).endswith((".TW", ".TWO"))
        and (spec.get("tiers") or spec.get("target_prices"))
        and not get_nhi_lot_status(cfg, code, spec)["capped"]
    ]
    deep_disc_th = float(cfg.get("twse_deep_discount_pct", -0.50))
    for code in buy_eligible_tw:
        info = twse_nav.get(code)
        if not info:
            continue
        prem = info.get("premium_pct")
        mkt, nav = info.get("market_price"), info.get("est_nav")
        if prem is not None and prem <= deep_disc_th and mkt and nav:
            alerts.append({
                "level": 4, "key_suffix": f"{code}:DEEP_DISCOUNT", "code": code,
                "headline": f"💎 {code} 盤中異常深度折價 ({prem:+.2f}% ≤ {deep_disc_th:.2f}%) 撿便宜機會！",
                "detail": f"市價 {mkt:.2f} vs 證交所估計淨值 {nav:.2f}｜造市商流動性短暫抽離折扣，適合原訂買盤分批切入",
            })

    return alerts


def evaluate_us_and_macro_strategies(cfg, snaps, twse_nav, oas_bps, oas_src, total_twd):
    alerts = []
    cs = cfg.get("custom_strategies", {})

    if "VOO" in cs and "VOO" in snaps:
        svoo, cvoo = snaps["VOO"], cs["VOO"]
        dd_voo = svoo["dd_52w_pct"]
        t1_dd = cvoo.get("tier1_drawdown_pct", -15.0)
        t2_dd = cvoo.get("tier2_drawdown_pct", -20.0)
        res_usd = cvoo.get("reserve_usd", 0)
        t1_pct = cvoo.get("tier1_alloc_pct", 35)
        t2_pct = cvoo.get("tier2_alloc_pct", 65)
        if dd_voo <= t2_dd:
            alerts.append({
                "level": 5, "key_suffix": "VOO:DD20", "code": "VOO",
                "headline": f"🔥 VOO 觸發第二階 {t2_dd:.0f}% 狙擊（{dd_voo:+.2f}%）打入剩餘 {t2_pct}%！",
                "detail": f"現價 ${svoo['price']:.2f}（52週高 ${svoo['hi_52w']:.2f}）｜約 USD {res_usd*t2_pct/100:,.0f} 分批打入（1Y勝率100%）",
            })
        elif dd_voo <= t1_dd:
            alerts.append({
                "level": 5, "key_suffix": "VOO:DD15", "code": "VOO",
                "headline": f"🔥 VOO 觸發第一階 {t1_dd:.0f}% 狙擊（{dd_voo:+.2f}%）先打入 {t1_pct}%！",
                "detail": f"現價 ${svoo['price']:.2f}（52週高 ${svoo['hi_52w']:.2f}）｜約 USD {res_usd*t1_pct/100:,.0f}（10年實證1Y勝率100%）",
            })
        elif dd_voo <= cvoo.get("correction_drawdown_pct", -10.0):
            alerts.append({
                "level": 3, "key_suffix": "VOO:DD10", "code": "VOO",
                "headline": f"📊 VOO 進入 -10% 技術修正區（{dd_voo:+.2f}%）",
                "detail": f"現價 ${svoo['price']:.2f}｜續抱 SGOV 預備金，守候 -15% (${svoo['hi_52w']*0.85:.2f}) / -20% (${svoo['hi_52w']*0.80:.2f})",
            })

    if "GLDM" in cs and "GLDM" in snaps:
        sgld, cgld = snaps["GLDM"], cs["GLDM"]
        dd_gld = sgld["dd_60d_pct"]
        ma200, ma20, rsi14 = sgld["ma200"], sgld["ma20_p"], sgld["rsi14"]
        target_min_twd = total_twd * cgld.get("target_min_pct", 3.0) / 100.0
        target_max_twd = total_twd * cgld.get("target_max_pct", 5.0) / 100.0

        above_ma200 = (ma200 is not None and sgld["adj"] > ma200)
        reclaim_trend = (
            ma20 is not None
            and sgld["price"] >= ma20
            and rsi14 is not None
            and rsi14 >= cgld.get("downtrend_rsi_reclaim", 40.0)
            and sgld["min_rsi14_15d"] < cgld.get("downtrend_rsi_floor", 35.0)
        )
        if above_ma200 and dd_gld <= cgld.get("uptrend_dip_pct", -5.0):
            alerts.append({
                "level": 5, "key_suffix": "GLDM:V3_UPTREND_DIP", "code": "GLDM",
                "headline": f"🔥 GLDM 多頭年線上急跌買點（{dd_gld:+.1f}%｜60D勝率75%）！",
                "detail": f"現價 ${sgld['price']:.2f} > 年線 ${ma200:.2f}｜目標總資產 3%～5%（約 NT${target_min_twd/10000:.0f}～{target_max_twd/10000:.0f} 萬）分批買入",
            })
        elif not above_ma200 and reclaim_trend:
            alerts.append({
                "level": 4, "key_suffix": "GLDM:V3_BOTTOM_CONFIRM", "code": "GLDM",
                "headline": f"🟢 GLDM 空頭止跌確認買點（站回MA20＋RSI反轉≥40｜120D勝率70%）",
                "detail": f"現價 ${sgld['price']:.2f} ≥ MA20 ${ma20:.2f}，RSI14={rsi14:.1f}（曾落{sgld['min_rsi14_15d']:.1f}）｜可啟動第一批買入",
            })
        elif not above_ma200 and dd_gld <= -10.0 and ma200 and ma20:
            alerts.append({
                "level": 3, "key_suffix": "GLDM:FALLING_KNIFE_GUARD", "code": "GLDM",
                "headline": f"🛡️ GLDM 紅隊防護：急跌 {dd_gld:+.1f}% 但破年線，暫禁盲接！",
                "detail": f"現價 ${sgld['price']:.2f} < MA200(${ma200:.2f}) & MA20(${ma20:.2f})｜盲接-10%勝率僅33%，等站回MA20(${ma20:.2f})再進",
            })

    s937, s933 = snaps.get("00937B"), snaps.get("00933B")
    dd_937 = s937["dd_120d_pct"] if s937 else 0.0
    dd_933 = s933["dd_120d_pct"] if s933 else 0.0
    worst_ig_dd = min(dd_937, dd_933)
    p937_txt, _ = prem_str(twse_nav, "00937B", 0.30)
    p933_txt, _ = prem_str(twse_nav, "00933B", 0.30)

    lv = cfg["credit_spread"]["levels_bps"]
    if oas_bps >= lv["red_min"]:
        lamp = f"🔴 紅燈（{oas_bps:.0f} bps, {oas_src}）"
        alerts.append({
            "level": 5, "key_suffix": "IG_OAS:RED", "code": "債券燈號",
            "headline": f"🔴 投資級債信用利差紅燈！{oas_bps:.0f} bps (>200, {oas_src})",
            "detail": f"把握極端流動性錯殺！進場前必確認非降評潮｜00937B {p937_txt}、00933B {p933_txt}",
        })
    elif oas_bps >= lv["orange_min"] or worst_ig_dd <= cfg["credit_spread"]["bond_etf_drawdown_orange_pct"]:
        lamp = f"🟠 橘燈（{oas_bps:.0f} bps, {oas_src}）"
        alerts.append({
            "level": 5, "key_suffix": "IG_OAS:ORANGE", "code": "債券燈號",
            "headline": f"🟠 債券橘燈觸發！OAS {oas_bps:.0f} bps / 投等債波段回檔 {worst_ig_dd:+.1f}%",
            "detail": f"評估第一批左側承接 00937B({dd_937:+.1f}%, {p937_txt}) / 00933B({dd_933:+.1f}%, {p933_txt})；必確認非降評潮",
        })
    elif oas_bps >= lv["yellow_min"]:
        lamp = f"🟡 黃燈（{oas_bps:.0f} bps, {oas_src}）"
        alerts.append({
            "level": 4, "key_suffix": "IG_OAS:YELLOW", "code": "債券燈號",
            "headline": f"🟡 投資級債信用利差黃燈（{oas_bps:.0f} bps, {oas_src}）",
            "detail": "警戒流動性變化，維持抱穩領息、新資金停泊短債不追長債",
        })
    else:
        lamp = f"🟢 綠燈（{oas_bps:.0f} bps, {oas_src}，抱穩領息、買短不買長）"

    return alerts, lamp


def evaluate_fund_signals(h, snap, tnx_z):
    signals = []
    g = h["group"]
    adj, ma20, ma60 = snap["adj"], snap["ma20"], snap["ma60"]
    rsi2, rsi14, z20, bb_lo = snap["rsi2"], snap["rsi14"], snap["z20"], snap["bb_lo"]

    if g == "科技成長基金":
        if tnx_z is not None and z20 is not None and tnx_z > 1.3 and z20 < -1.5:
            signals.append((5, "STRONG_BUY", "🔥 利率共振超賣買點", f"美債10Y急升(Z={tnx_z:+.2f})＋標的超賣(Z={z20:+.2f})（5年勝率91.7%）"))
        elif bb_lo is not None and rsi14 is not None and adj < bb_lo and rsi14 < 36:
            signals.append((4, "BUY", "🟢 布林+RSI 雙確認買點", f"跌破布林下軌且 RSI14={rsi14:.1f}（OOS勝率80%）"))
        elif z20 is not None and rsi14 is not None and z20 > 2.0 and rsi14 > 68:
            signals.append((3, "OVERBOUGHT", "🟡 逢高過熱停利提醒", f"Z20={z20:+.2f} 且 RSI14={rsi14:.1f}>68"))
    elif g == "平衡月配基金":
        if bb_lo is not None and rsi14 is not None and adj < bb_lo and rsi14 < 36:
            signals.append((5, "STRONG_BUY", "🔥 波段雙確認買點", f"跌破布林下軌且 RSI14={rsi14:.1f}（5年勝率75%）"))
        elif ma60 is not None and rsi2 is not None and adj > ma60 and rsi2 < 15:
            signals.append((4, "BUY", "🟢 多頭拉回短線買點", f"站穩季線下 RSI2={rsi2:.1f}<15（OOS勝率73.7%）"))
        elif z20 is not None and rsi2 is not None and z20 > 2.0 and rsi2 > 95:
            signals.append((3, "OVERBOUGHT", "🟡 短線過熱提醒", f"Z20={z20:+.2f} 且 RSI2={rsi2:.1f}>95"))
    elif g == "新興市場債基金":
        if rsi14 is not None and rsi14 < 32:
            signals.append((4, "BUY", "🟢 RSI14 低檔買點", f"RSI14={rsi14:.1f}<32（5年勝率68.8%）"))
        if ma20 and ma60 and snap["ma20_prev"] and snap["ma60_prev"]:
            if snap["ma20_prev"] >= snap["ma60_prev"] and ma20 < ma60:
                signals.append((4, "RISK_OFF", "🔴 均線死叉風控警示", "MA20 跌破 MA60，留意信用利差風險"))
            elif snap["ma20_prev"] <= snap["ma60_prev"] and ma20 > ma60:
                signals.append((4, "TREND_UP", "🟢 均線金叉轉強", "MA20 上穿 MA60（OOS勝率70%）"))
    elif g == "非投等債基金":
        if rsi14 is not None and rsi14 < 30:
            signals.append((4, "BUY", "🟢 深度超賣加碼點", f"RSI14={rsi14:.1f}<30（5年勝率69%）"))
        if ma20 and ma60 and snap["ma20_prev"] and snap["ma60_prev"]:
            if snap["ma20_prev"] >= snap["ma60_prev"] and ma20 < ma60:
                signals.append((4, "RISK_OFF", "🔴 均線死叉風控警示", "MA20 跌破 MA60，留意回撤風險"))
        if z20 is not None and rsi2 is not None and z20 > 2.0 and rsi2 > 95:
            signals.append((3, "OVERBOUGHT", "🟡 短線乖離過熱", f"Z20={z20:+.2f} 且 RSI2={rsi2:.1f}>95，暫緩追高"))
    return signals


def _parse_apprise_urls(raw):
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(u).strip() for u in raw if str(u).strip()]
    return [u.strip() for u in re.split(r"[\n,;]+", str(raw)) if u.strip()]


def send_apprise(ntfy_cfg, title, message, priority=3):
    """Send notification to optional Apprise channels (APPRISE_URLS secret or cfg) without leaking URLs."""
    raw = os.environ.get("APPRISE_URLS") or ntfy_cfg.get("apprise_urls") or ""
    urls = _parse_apprise_urls(raw)
    if not urls:
        return 0, False
    try:
        import apprise
    except ImportError:
        return len(urls), False

    notify_type = (
        apprise.NotifyType.FAILURE if priority >= 5
        else apprise.NotifyType.WARNING if priority == 4
        else apprise.NotifyType.INFO
    )
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        apobj = apprise.Apprise()
        added = 0
        for u in urls:
            if apobj.add(u):
                added += 1
        if added == 0:
            return len(urls), False
        ok = bool(apobj.notify(title=title, body=message, notify_type=notify_type))
    return added, ok


def send_ntfy(ntfy_cfg, title, message, priority=3, tags=None):
    server = os.environ.get("NTFY_SERVER") or ntfy_cfg.get("server", "https://ntfy.sh")
    topic = os.environ.get("NTFY_TOPIC") or ntfy_cfg.get("topic", "")
    token = os.environ.get("NTFY_TOKEN") or ntfy_cfg.get("token", "")

    ntfy_status = None
    ntfy_err = None
    if topic:
        payload = {
            "topic": topic,
            "title": title,
            "message": message,
            "priority": priority,
            "tags": tags or ["chart_with_upwards_trend"],
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            req = urllib.request.Request(server.rstrip("/"), data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=15) as r:
                ntfy_status = r.status
        except Exception as e:
            ntfy_err = e

    ap_count, ap_ok = send_apprise(ntfy_cfg, title, message, priority=priority)

    if ntfy_status is not None:
        return f"{ntfy_status}+apprise" if ap_ok else ntfy_status
    if ap_ok:
        return "apprise_fallback"
    if ntfy_err is not None:
        raise ntfy_err
    if ap_count > 0:
        raise RuntimeError("Apprise notification delivery failed")
    raise RuntimeError("Neither NTFY_TOPIC nor APPRISE_URLS secret is configured")


BUY_KEY_PATTERNS = (
    "TIER_", "FLOOR", "TGT_", "V3_TRACK", "DD15", "DD20",
    "V3_UPTREND", "V3_BOTTOM", "PANIC_REVERSAL", "ORANGE", "RED", "DEEP_DISCOUNT",
    "AGG_BULL_RSI2", "AGG_RECLAIM_MA20", "DD52W_", "CORE_LEV_ON",
)
MACRO_HARD_BLOCK_PREFIXES = (
    "00685L:V3_TRACK", "00685L:SLOPE_R2_TREND", "00685L:EWMAC_BULL", "0050:CORE_LEV_ON",
)
MACRO_GUARD_PATTERNS = (
    "0050:TIER_", "0050:DEEP_FLOOR_VOL", "0050:FLOOR_RSI", "0050:V4_FLOOR_RECLAIM_MA5",
    "0050:AGG_BULL_RSI2", "0050:DD52W_",
    "00713:TGT_", "00713:DD52W_", "00878:TGT_", "00878:DD52W_",
    ":DEEP_DISCOUNT", "VOO:DD15", "GLDM:V3_UPTREND_DIP",
)
MACRO_VIX_ONLY_GUARD_PATTERNS = (
    "0050:AGG_RECLAIM_MA20",
)
MACRO_CRASH_NOTE_KEYS = (
    "VOO:DD20", "IG_OAS:RED", "IG_OAS:ORANGE", "VIX_TERM:PANIC_REVERSAL",
)


def apply_macro_gates(alerts, daa_canary=None, vix_term=None):
    """Gate risky buy signals when DAA Canary (2/2 red) or VIX/VIX3M (>=1.05 panic inversion) brakes are active.
    - Leveraged entries (00685L / 0050:CORE_LEV_ON): HARD-BLOCKED (never catch leveraged knives).
    - Left-side spot ETF / VOO -15% / GLDM dip buys: DOWNGRADED & guarded (never fire urgent Priority-5 buy).
    - Right-side spot 0050 monthly reclaim (AGG_RECLAIM_MA20): guarded on VIX panic inversion, allowed with split-tranche note on DAA red alone.
    - Extreme generational crash levels (VOO -20%, IG OAS Red/Orange): kept actionable with split-entry note.
    - Stop-loss / take-profit / risk-off / CORE_LEV_OFF alerts: NEVER blocked.
    """
    daa_red = bool(daa_canary and daa_canary.get("bad", 0) >= 2)
    vix_brake = bool(vix_term and vix_term.get("panic_brake"))
    if not daa_red and not vix_brake:
        return alerts

    reasons = []
    if daa_red:
        reasons.append("DAA紅燈(2/2)")
    if vix_brake:
        ratio = vix_term.get("ratio")
        reasons.append(f"VIX/VIX3M倒掛({ratio:.2f}≥1.05)" if ratio is not None else "VIX/VIX3M恐慌倒掛")
    reason_str = "＋".join(reasons)

    gated = []
    for alert in alerts:
        a = dict(alert)
        ks = a.get("key_suffix", "")
        if a.get("blocked"):
            gated.append(a)
            continue

        if any(ks.startswith(p) for p in MACRO_HARD_BLOCK_PREFIXES):
            a["level"] = 3
            a["key_suffix"] = f"{ks}:MACRO_BLOCKED"
            a["blocked"] = True
            a["block_reason"] = reason_str
            a["headline"] = f"🛑 [宏觀煞車攔截] {a['headline']}"
            a["detail"] = f"煞車生效：{reason_str}｜槓桿標的嚴禁逆勢接刀｜原條件：{a['detail']}"
        elif any(p in ks for p in MACRO_GUARD_PATTERNS):
            a["level"] = 3
            a["key_suffix"] = f"{ks}:MACRO_GUARD"
            a["blocked"] = True
            a["block_reason"] = reason_str
            a["headline"] = f"🛡️ [煞車降級觀望] {a['headline']}"
            a["detail"] = f"煞車生效：{reason_str}｜已自緊急買訊降級，建議待 VIX/VIX3M<0.98 或極小批限價｜{a['detail']}"
        elif any(p in ks for p in MACRO_VIX_ONLY_GUARD_PATTERNS):
            if vix_brake:
                a["level"] = 3
                a["key_suffix"] = f"{ks}:MACRO_GUARD"
                a["blocked"] = True
                a["block_reason"] = reason_str
                a["headline"] = f"🛡️ [VIX恐慌降級觀望] {a['headline']}"
                a["detail"] = f"煞車生效：{reason_str}｜待 VIX/VIX3M<0.98 再進場｜{a['detail']}"
            else:
                a["detail"] = f"{a['detail']}｜⚠️{reason_str}中，屬右側站回月線現貨買點，請分批執行且勿開槓桿"
        elif any(k in ks for k in MACRO_CRASH_NOTE_KEYS):
            a["detail"] = f"{a['detail']}｜⚠️{reason_str}生效中，嚴守分批執行勿單筆歐印"
        gated.append(a)
    return gated


def classify_alerts(actionable):
    """Classify actionable alerts into genuine unblocked buy hits and overall max priority."""
    buy_hits = [
        a for a in actionable
        if not a.get("blocked")
        and ":PREM_BLOCKED" not in a.get("key_suffix", "")
        and ":MACRO_BLOCKED" not in a.get("key_suffix", "")
        and ":MACRO_GUARD" not in a.get("key_suffix", "")
        and ":NHI_CAPPED" not in a.get("key_suffix", "")
        and a.get("level", 0) >= 4
        and any(k in a.get("key_suffix", "") for k in BUY_KEY_PATTERNS)
    ]
    max_prio = 5 if buy_hits else max([a.get("level", 3) for a in actionable] + [3])
    return buy_hits, max_prio


def _get_cached_macro(state, cache_key, ttl_minutes, fetch_fn, force_fresh=False):
    """Cache non-sensitive public macro indicators (DAA / VIX term) across rapid 5-min intraday runs."""
    cache = state.setdefault("macro_cache", {})
    now_ts = time.time()
    if not force_fresh:
        entry = cache.get(cache_key)
        if isinstance(entry, dict) and entry.get("ts") and (now_ts - float(entry["ts"])) <= ttl_minutes * 60:
            return entry.get("data")
    val = fetch_fn()
    if val is not None:
        cache[cache_key] = {"ts": now_ts, "data": val}
    return val


def main():
    parser = argparse.ArgumentParser(description="Secret-Backed Portfolio Signal Monitor")
    parser.add_argument("--mode", choices=["intraday", "us_intraday", "us_close", "daily", "test"], default="intraday")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--replay-date", default=None, help="Historical replay date (YYYY-MM-DD); forces dry-run & never sends NTFY")
    args = parser.parse_args()

    replay_date = args.replay_date.strip() if args.replay_date else None
    if replay_date:
        datetime.strptime(replay_date, "%Y-%m-%d")  # validate format strictly
        args.dry_run = True

    cfg = load_config()
    now_tw = datetime.now(TW_TZ)
    if replay_date:
        today_str = replay_date
        today_ymd = replay_date.replace("-", "")
        time_str = f"{replay_date} REPLAY"
        today_weekday = datetime.strptime(replay_date, "%Y-%m-%d").weekday()
        is_friday = (today_weekday == 4)
        state = {"hashes": {}}
    else:
        today_str = now_tw.strftime("%Y-%m-%d")
        today_ymd = now_tw.strftime("%Y%m%d")
        time_str = now_tw.strftime("%Y-%m-%d %H:%M TST")
        today_weekday = now_tw.weekday()
        is_friday = (today_weekday == 4)
        state = load_state()

    hist_rng = "2y" if replay_date else "1y"
    macro_rng = "2y" if replay_date else "6mo"
    fx_rng = "2y" if replay_date else "3mo"

    # 1. Macro & FX
    tnx_rows, _ = fetch_series(cfg["macro_symbols"]["US10Y"], macro_rng)
    tnx_rows = truncate_rows_to_date(tnx_rows, replay_date)
    tnx_snap = calc_snapshot(tnx_rows)
    lqd_rows, _ = fetch_series(cfg["macro_symbols"]["IG_BOND_ETF"], macro_rng)
    lqd_rows = truncate_rows_to_date(lqd_rows, replay_date)
    ief_rows, _ = fetch_series(cfg["macro_symbols"]["UST_7_10Y_ETF"], macro_rng)
    ief_rows = truncate_rows_to_date(ief_rows, replay_date)
    oas_bps, oas_src = get_ig_oas(cfg, lqd_rows, ief_rows, cutoff_date=replay_date)

    fx_rates = {"TWD": 1.0}
    fx_alerts = []
    for cur, sym in cfg["fx_symbols"].items():
        if not sym:
            continue
        rows, _ = fetch_series(sym, fx_rng)
        rows = truncate_rows_to_date(rows, replay_date)
        snap = calc_snapshot(rows)
        fx_rates[cur] = snap["price"]
        if (snap["z20"] is not None and abs(snap["z20"]) >= 2.0) or abs(snap["day_chg_pct"]) >= 1.2:
            direction = "急升" if snap["day_chg_pct"] >= 0 else "急貶"
            fx_alerts.append((cur, snap["price"], snap["day_chg_pct"], snap["z20"] or 0.0, direction))

    twse_nav = {} if replay_date else fetch_twse_etf_nav()
    tw_vol_mult = estimate_tw_intraday_vol_multiplier(now_tw) if (args.mode == "intraday" and not replay_date) else 1.0

    # Dynamic symbol maps from encrypted cfg (zero hardcoded symbols/prices)
    ref_by_code = {h["code"]: h.get("reference_price") for h in cfg.get("holdings", [])}
    snaps = {}
    yf_cache = {}

    def get_snap(code, sym, range_str="1y", ref=None):
        if sym not in yf_cache:
            eff_range = "2y" if replay_date else range_str
            rows, _ = fetch_series(sym, eff_range, ref_price=ref)
            rows = truncate_rows_to_date(rows, replay_date)
            nav_info = twse_nav.get(code)
            vol_mult = 1.0
            if nav_info and nav_info.get("market_price") and nav_info.get("date") == today_ymd:
                live_p = float(nav_info["market_price"])
                if rows and rows[-1]["date"] == today_str:
                    ratio = live_p / rows[-1]["close"] if rows[-1]["close"] else 1.0
                    rows[-1]["close"] = live_p
                    rows[-1]["adj"] *= ratio
                    rows[-1]["high"] = max(rows[-1]["high"], live_p)
                    rows[-1]["low"] = min(rows[-1]["low"], live_p)
                    vol_mult = tw_vol_mult
                elif rows and today_str > rows[-1]["date"]:
                    ratio = live_p / rows[-1]["close"] if rows[-1]["close"] else 1.0
                    # Do NOT copy yesterday's volume into today's synthesized bar (prevents false 1.5x vol signals)
                    rows.append({
                        "date": today_str, "close": live_p, "adj": rows[-1]["adj"] * ratio,
                        "high": live_p, "low": live_p, "vol": 0.0,
                    })
            elif args.mode == "intraday" and not replay_date and str(sym).endswith((".TW", ".TWO")) and rows and rows[-1]["date"] == today_str:
                vol_mult = tw_vol_mult
            yf_cache[sym] = calc_snapshot(rows, intraday_vol_mult=vol_mult)
        snaps[code] = yf_cache[sym]
        return snaps[code]

    # Collect TW & US strategy tickers dynamically from cfg
    tw_targets = {}
    us_targets = {}
    for code, spec in cfg.get("custom_strategies", {}).items():
        sym = spec.get("yf_symbol", "")
        if sym.endswith(".TW") or sym.endswith(".TWO"):
            tw_targets[code] = (sym, ref_by_code.get(code))
        elif sym:
            us_targets[code] = (sym, ref_by_code.get(code))
    for h in cfg.get("holdings", []):
        if h.get("category") == "國內ETF":
            tw_targets[h["code"]] = (h["yf_symbol"], h.get("reference_price"))

    if args.mode in ("intraday", "daily", "test"):
        for code, (sym, ref) in tw_targets.items():
            get_snap(code, sym, "2y" if code == "0050" else hist_rng, ref)
    if args.mode in ("us_intraday", "us_close", "daily", "test"):
        for code, (sym, ref) in us_targets.items():
            get_snap(code, sym, hist_rng, ref)
        for bond_code in ("00937B", "00933B"):
            if bond_code in tw_targets and bond_code not in snaps:
                get_snap(bond_code, tw_targets[bond_code][0], hist_rng, tw_targets[bond_code][1])

    holdings_twd = 0.0
    fund_alerts = []
    if args.mode in ("daily", "test"):
        for h in cfg.get("holdings", []):
            snap = get_snap(h["code"], h["yf_symbol"], "6mo", h.get("reference_price"))
            holdings_twd += h["units"] * snap["price"] * fx_rates[h["currency"]]
            if h["category"] in ("境外基金", "境內基金"):
                for lvl, sc, hl, det in evaluate_fund_signals(h, snap, tnx_snap["z20"]):
                    fund_alerts.append({
                        "level": lvl, "key_suffix": f"{h['code']}:{sc}", "code": h["code"],
                        "headline": f"{hl} | {h['code']}",
                        "detail": f"淨值 {snap['price']:.4f} {h['currency']}｜{det}",
                    })
    else:
        for h in cfg.get("holdings", []):
            px = snaps[h["code"]]["price"] if h["code"] in snaps else h["reference_price"]
            holdings_twd += h["units"] * px * fx_rates[h["currency"]]

    reserve_usd = cfg.get("custom_strategies", {}).get("VOO", {}).get("reserve_usd", 0)
    total_assets_twd = holdings_twd + reserve_usd * fx_rates["USD"]

    all_alerts = []
    if args.mode in ("intraday", "daily", "test"):
        all_alerts.extend(evaluate_custom_tw_strategies(cfg, snaps, twse_nav, total_assets_twd, is_friday, weekday=today_weekday))

    us_alerts, oas_lamp = evaluate_us_and_macro_strategies(cfg, snaps, twse_nav, oas_bps, oas_src, total_assets_twd)
    if args.mode in ("us_intraday", "us_close", "daily", "test"):
        all_alerts.extend(us_alerts)
    else:
        all_alerts.extend([a for a in us_alerts if a["code"] == "債券燈號"])

    all_alerts.extend(fund_alerts)

    # Fetch Macro Brakes (DAA Canary + VIX Term Structure) across ALL modes (cached during rapid intraday polls)
    force_fresh_macro = bool(replay_date or args.mode in ("us_close", "daily", "test"))
    daa_canary = _get_cached_macro(
        state, "daa", 360, lambda: fetch_daa_canary(cutoff_date=replay_date), force_fresh=force_fresh_macro
    )
    if daa_canary and daa_canary["bad"] >= 2:
        all_alerts.append({
            "level": 4, "key_suffix": "DAA_CANARY:RISK_OFF", "code": "DAA金絲雀",
            "headline": "🔴 DAA 金絲雀雙轉負 (2/2)！啟動總經防禦煞車",
            "detail": f"VWO {daa_canary['vwo_pct']:+.2f}% / AGG {daa_canary['agg_pct']:+.2f}%（15年回測 Calmar 0.50）｜暫緩抄底與正2加碼，新資金停泊 SGOV/短債",
        })

    vix_term = _get_cached_macro(
        state, "vix", 15, lambda: fetch_vix_term_structure(cutoff_date=replay_date), force_fresh=force_fresh_macro
    )
    if vix_term:
        if vix_term["panic_brake"]:
            all_alerts.append({
                "level": 4, "key_suffix": "VIX_TERM:PANIC_BRAKE", "code": "VIX期限結構",
                "headline": f"🔴 VIX/VIX3M 恐慌倒掛煞車 ({vix_term['ratio']:.3f} ≥ 1.05)！禁接飛刀",
                "detail": f"VIX {vix_term['vix']:.2f} / VIX3M {vix_term['vix3m']:.2f}（3日均 {vix_term['ratio_3d']:.3f}）｜配合 DAA 壓回撤（15年 Calmar 0.63），待回落 < 0.98 再分批進場",
            })
        elif vix_term["panic_reversal"]:
            all_alerts.append({
                "level": 5, "key_suffix": "VIX_TERM:PANIC_REVERSAL", "code": "VIX期限結構",
                "headline": f"🔥 VIX/VIX3M 恐慌釋放右側確認 ({vix_term['ratio']:.3f} < 0.98)！",
                "detail": f"近20日曾倒掛達 {vix_term['max_20d']:.3f} 今確認回落｜15年20次實測：VOO 6M/1Y勝率100%(均+13%/+21%)、0050 1Y均+36%",
            })

    # Apply Macro Gate BEFORE deduplication and classification so blocked/guarded buys never fire Priority-5
    all_alerts = apply_macro_gates(all_alerts, daa_canary=daa_canary, vix_term=vix_term)

    pct5y_items = fetch_fx_and_yield_percentiles(cfg) if (args.mode in ("daily", "test") and not replay_date) else []
    for item in pct5y_items:
        if item["kind"] != "fx":
            continue
        if item["is_buy_fx"] and item["pct_5y"] <= 15.0:
            all_alerts.append({
                "level": 4, "key_suffix": f"FX_PCT5Y:{item['code']}:BUY_ZONE", "code": item["label"],
                "headline": f"🟢 {item['label']} 落入5年低檔換匯區 ({item['price']:.4f}｜分位 {item['pct_5y']:.1f}%)",
                "detail": f"5年區間 [{item['low_5y']:.4f}, {item['high_5y']:.4f}]｜適合分批換匯備戰海外 ETF",
            })
        elif (not item["is_buy_fx"]) and item["pct_5y"] >= 75.0:
            all_alerts.append({
                "level": 4, "key_suffix": f"FX_PCT5Y:{item['code']}:EXIT_WINDOW", "code": item["label"],
                "headline": f"💰 {item['label']} 反彈至5年高檔 ({item['price']:.4f}｜分位 {item['pct_5y']:.1f}%)",
                "detail": f"5年區間 [{item['low_5y']:.4f}, {item['high_5y']:.4f}]｜歷史 >75% 後6M均值回歸偏貶，可評估分批減碼出逃",
            })

    tsm_adr = fetch_tsm_adr_signal(fx_rates) if (args.mode in ("us_close", "daily", "test") and not replay_date) else None
    if tsm_adr:
        if tsm_adr["tsm_chg_pct"] >= 3.0:
            all_alerts.append({
                "level": 4, "key_suffix": "TSM_ADR:GAP_UP_WARN", "code": "台積電ADR",
                "headline": f"⚠️ TSM 隔夜大漲 ({tsm_adr['tsm_chg_pct']:+.2f}%)｜09:00台股料跳空開高，勿開盤追市價！",
                "detail": f"ADR折合NT${tsm_adr['adr_twd']:.0f} vs 2330({tsm_adr['tw2330_price']:.0f}) 溢價{tsm_adr['adr_prem_pct']:+.1f}%｜費半 {tsm_adr['sox_chg_pct']:+.2f}%（12年實測0050開盤跳空+1.24%，日內-0.01%追高無肉）",
            })
        elif tsm_adr["tsm_chg_pct"] <= -3.0:
            all_alerts.append({
                "level": 4, "key_suffix": "TSM_ADR:GAP_DOWN_WARN", "code": "台積電ADR",
                "headline": f"📉 TSM 隔夜急跌 ({tsm_adr['tsm_chg_pct']:+.2f}%)｜09:00台股料跳空開低，留意0050低接梯隊",
                "detail": f"ADR折合NT${tsm_adr['adr_twd']:.0f} vs 2330({tsm_adr['tw2330_price']:.0f}) 溢價{tsm_adr['adr_prem_pct']:+.1f}%｜費半 {tsm_adr['sox_chg_pct']:+.2f}%（12年實測0050開盤跳空-1.34%，5日均反彈+0.78%）",
            })

    if replay_date:
        buy_hits, max_prio = classify_alerts(all_alerts)
        if not IS_CI:
            print(f"=== 歷史單日重播除錯報告 ({replay_date} | mode={args.mode}) ===")
            print(f"債券燈號: {oas_lamp} | 美債10Y: {tnx_snap['price']:.2f}% (RSI14={tnx_snap['rsi14'] or 0:.1f})")
            if daa_canary:
                print(f"DAA金絲雀: {daa_canary['lamp']} (VWO {daa_canary['vwo_pct']:+.2f}% / AGG {daa_canary['agg_pct']:+.2f}%)")
            if vix_term:
                print(f"VIX期限結構: {vix_term['lamp']} (VIX {vix_term['vix']:.2f} / VIX3M {vix_term['vix3m']:.2f})")
            print(f"總觸發訊號: {len(all_alerts)} 筆 | 有效購入條件符合: {len(buy_hits)} 筆 | 最高優先級: {max_prio}")
            for a in sorted(all_alerts, key=lambda x: -x["level"]):
                flag = f" [BLOCKED: {a.get('block_reason')}]" if a.get("blocked") else ""
                print(f"  - [L{a['level']}] {a['key_suffix']}{flag}: {a['headline']}")
                print(f"    {a['detail']}")
        else:
            print(f"[{time_str}] mode={args.mode} | status=replay_ok | alerts={len(all_alerts)} | buy_triggers={len(buy_hits)}")
        return

    # Deduplicate using hashed keys (zero sensitive strings in alert_state.json)
    new_alerts = []
    for a in all_alerts:
        hkey = hash_key(f"{today_str}:{a['key_suffix']}")
        a["hkey"] = hkey
        if hkey not in state["hashes"]:
            new_alerts.append(a)

    if args.mode in ("intraday", "us_intraday", "us_close"):
        new_fx = []
        for x in fx_alerts:
            hk = hash_key(f"{today_str}:FX:{x[0]}")
            if hk not in state["hashes"]:
                new_fx.append((hk, x))

        suppressed = ("FRIDAY_TDCC", "FALLING_KNIFE_GUARD")
        actionable = [a for a in new_alerts if not any(s in a["key_suffix"] for s in suppressed)]
        if not actionable and not new_fx:
            print(f"[{time_str}] mode={args.mode} | status=ok | triggers=0 | ntfy=skipped")
            save_state(state)
            return

        buy_hits, max_prio = classify_alerts(actionable)
        tag_lbl = {"intraday": "台股盤中", "us_intraday": "美股盤中", "us_close": "美股收盤"}[args.mode]
        if buy_hits:
            codes_str = "/".join(dict.fromkeys(a["code"] for a in buy_hits))
            title = f"🚨【購入條件符合】{codes_str} 立即推播 ({tag_lbl})"
        else:
            title = f"⚠️ {tag_lbl}策略／風控提醒 ({len(actionable)}訊號 / {len(new_fx)}匯率)"

        lines = [f"⏰ {time_str}｜債券燈號：{oas_lamp}", ""]
        for a in sorted(actionable, key=lambda x: -x["level"]):
            lines.append(f"• {a['headline']}")
            lines.append(f"  {a['detail']}")
        if new_fx:
            lines.append("\n【💱 匯率異常波動】")
            for _, (cur, px, chg, z, d) in new_fx:
                lines.append(f"• {cur}/TWD {d}: {px:.4f} ({chg:+.2f}%, Z={z:+.2f})")

        msg = "\n".join(lines)
        if not IS_CI:
            print(title)
            print(msg)
        if not args.dry_run:
            tags = ["rotating_light", "money_with_wings"] if buy_hits else ["warning", "chart_with_upwards_trend"]
            status = send_ntfy(cfg.get("ntfy", {}), title, msg, priority=max_prio, tags=tags)
            print(f"[{time_str}] mode={args.mode} | status=ok | buy_triggers={len(buy_hits)} | alerts={len(actionable)} | ntfy_http={status}")
            for a in actionable:
                state["hashes"][a["hkey"]] = today_str
            for hk, _ in new_fx:
                state["hashes"][hk] = today_str
            cutoff = (now_tw - timedelta(days=7)).strftime("%Y-%m-%d")
            state["hashes"] = {k: v for k, v in state["hashes"].items() if v >= cutoff}
            save_state(state)

    else:
        is_test = (args.mode == "test")
        title = "🚀 無限免費雲端排程上線｜加密 Secrets 測試成功" if is_test else "📊 每日全策略監控與部位日報"
        s50, svoo = snaps["0050"], snaps["VOO"]
        s713, s878, s406 = snaps["00713"], snaps["00878"], snaps["00406A"]
        s685, sgld, ssgov, s864 = snaps["00685L"], snaps["GLDM"], snaps["SGOV"], snaps["00864B"]
        t2_50 = cfg["custom_strategies"]["0050"]["tiers"][0]["price"]
        p50_t, _ = prem_str(twse_nav, "0050", 0.3)
        p713_t, _ = prem_str(twse_nav, "00713", 0.3)
        p878_t, _ = prem_str(twse_nav, "00878", 0.3)
        p406_t, _ = prem_str(twse_nav, "00406A")
        p685_t, _ = prem_str(twse_nav, "00685L")
        p937_t, _ = prem_str(twse_nav, "00937B", 0.3)
        p933_t, _ = prem_str(twse_nav, "00933B", 0.3)
        pct_406 = (holding_units(cfg, "00406A") * s406["price"]) / total_assets_twd * 100.0
        t713 = " / ".join(str(x["price"]) for x in cfg["custom_strategies"]["00713"]["target_prices"])
        t878 = " / ".join(str(x["price"]) for x in cfg["custom_strategies"]["00878"]["target_prices"])
        s685_sc, s685_r2, s685_ew = s685.get("slope20_score"), s685.get("slope20_r2"), s685.get("ewmac")
        s685_tr = (
            f"｜斜率×R² {s685_sc:+.1f}% (R²={s685_r2:.2f} {format_trend_tag(s685_sc, s685_r2)})"
            if s685_sc is not None and s685_r2 is not None else ""
        )
        if s685_ew is not None:
            s685_tr += f"｜EWMAC {s685_ew:+.1f}({format_ewmac_tag(s685_ew)})"

        lines = [
            f"⏰ {time_str}",
            f"💰 總資產估計：NT$ {total_assets_twd:,.0f}（{len(cfg['holdings'])}檔持股 {holdings_twd/10000:.1f}萬 + 美股預備金 USD {reserve_usd/10000:.0f}萬）",
            f"🚦 債券信用利差：{oas_lamp}｜美債10Y {tnx_snap['price']:.2f}%",
        ]
        if daa_canary:
            lines.append(
                f"🐤 DAA 金絲雀：{daa_canary['lamp']}（VWO {daa_canary['vwo_pct']:+.2f}% / AGG {daa_canary['agg_pct']:+.2f}%）"
            )
        if vix_term:
            lines.append(
                f"📉 波動期限結構：{vix_term['lamp']}（VIX {vix_term['vix']:.1f} / VIX3M {vix_term['vix3m']:.1f}）"
            )
        if tsm_adr:
            lines.append(
                f"🛰️ 台積電ADR：{tsm_adr['tsm_chg_pct']:+.2f}%（溢價 {tsm_adr['adr_prem_pct']:+.1f}%）｜費半 {tsm_adr['sox_chg_pct']:+.2f}%"
            )
        dca_mult, dca_lbl = calc_0050_dynamic_dca(s50)
        c50_rep = cfg.get("custom_strategies", {}).get("0050", {})
        lev_st_50 = calc_0050_core_leverage_status(
            s50,
            target_00685l_pct=int(c50_rep.get("core_lev_target_00685l_pct", 30)),
            buf_pct=float(c50_rep.get("core_lev_buffer_pct", 1.5)),
            confirm_days=int(c50_rep.get("core_lev_confirm_days", 2)),
        )
        m713, l713 = calc_0050_dynamic_dca(s713)
        m878, l878 = calc_0050_dynamic_dca(s878)
        nhi713 = get_nhi_lot_status(cfg, "00713")
        nhi878 = get_nhi_lot_status(cfg, "00878")
        n713_s = "🛑滿上限停買" if nhi713["capped"] else f"免健保尚餘{nhi713['rem_lots']:g}張"
        n878_s = "🛑滿上限停買" if nhi878["capped"] else f"免健保尚餘{nhi878['rem_lots']:g}張"
        lines.extend([
            "",
            "【1. 核心成長引擎（終極成長版）】",
            f"• 0050 {s50['price']:.2f} ({p50_t})｜距52W高 {s50['dd_52w_pct']:+.1f}%｜月乖離 {s50['bias20_pct']:+.2f}% RSI14={s50['rsi14']:.1f}｜下階低接 {t2_50}",
            f"  ↳ 動態週扣：【{dca_mult}x】{dca_lbl}｜70/30槓桿開關：{lev_st_50['label']}",
            f"• VOO ${svoo['price']:.2f}｜距52週高 {svoo['dd_52w_pct']:+.2f}%（-15%打35% ${svoo['hi_52w']*0.85:.1f} / -20%打65% ${svoo['hi_52w']*0.80:.1f}）",
            "",
            "【2. 高息與衛星領息】",
            f"• 00713 {s713['price']:.2f} ({p713_t})｜距52W高 {s713['dd_52w_pct']:+.1f}%｜【{m713}x】{l713}｜{n713_s}｜目標 {t713}",
            f"• 00878 {s878['price']:.2f} ({p878_t})｜距52W高 {s878['dd_52w_pct']:+.1f}%｜【{m878}x】{l878}｜{n878_s}｜目標 {t878}",
            f"• 00406A {s406['price']:.2f} ({p406_t})｜佔總資產 {pct_406:.2f}%（上限3-5%）",
            "",
            "【3. 正2波段與防禦避險】",
            f"• 00685L {s685['price']:.2f} ({p685_t})｜MA5 {s685['ma5_p']:.2f} / MA20 {s685['ma20_p']:.2f}{s685_tr}",
            f"• 投等債：00937B {snaps['00937B']['price']:.2f} ({p937_t})｜00933B {snaps['00933B']['price']:.2f} ({p933_t})",
            f"• 短債/黃金：SGOV ${ssgov['price']:.2f}｜00864B {s864['price']:.2f}｜GLDM ${sgld['price']:.2f}（MA20 ${sgld['ma20_p']:.2f} / MA200 ${sgld['ma200']:.2f}）",
        ])

        if all_alerts:
            lines.append(f"\n【⚡ 目前觸發／提醒 ({len(all_alerts)} 筆)】")
            for a in sorted(all_alerts, key=lambda x: -x["level"]):
                lines.append(f"• {a['headline']}")
                lines.append(f"  {a['detail']}")
        else:
            lines.append("\n【⚡ 今日訊號】全部標的均處於守候區間，暫無進出場觸發。")

        if fx_alerts:
            lines.append("\n【💱 外幣匯率異常】")
            for cur, px, chg, z, d in fx_alerts:
                lines.append(f"• {cur}/TWD {d} {px:.4f} ({chg:+.2f}%, Z={z:+.2f})")

        if pct5y_items:
            lines.append("\n【🌍 5年匯率＆美債殖利率分位數】")
            for it in pct5y_items:
                fmt = f"{it['price']:.2f}%" if it["kind"] == "yield" else f"{it['price']:.4f}"
                lines.append(
                    f"• {it['label']}: {fmt}｜5年分位 {it['pct_5y']:.1f}% ({it['tag']})"
                )

        trend_codes = [c for c in cfg.get("custom_strategies", {}).keys() if c in snaps][:8]
        trend_lines = []
        for code in trend_codes:
            sn = snaps[code]
            sc, r2, ew = sn.get("slope20_score"), sn.get("slope20_r2"), sn.get("ewmac")
            if sc is None or r2 is None:
                continue
            ma200_flag = "站上年線" if sn.get("above_ma200") else ("破年線" if sn.get("above_ma200") is False else "年線N/A")
            ew_txt = f"｜EWMAC {ew:+.1f}({format_ewmac_tag(ew)})" if ew is not None else ""
            trend_lines.append(
                f"• {code}: {sc:+.1f}% (R²={r2:.2f} {format_trend_tag(sc, r2)}){ew_txt}｜{ma200_flag}"
            )
        if trend_lines:
            lines.append("\n【🧭 趨勢品質與年線健檢 (20日斜率×R² / Carver EWMAC)】")
            lines.extend(trend_lines)

        tw_macro_chips = fetch_finmind_tw_futures_and_margin()
        tw_chip_codes = [
            code for code, spec in cfg.get("custom_strategies", {}).items()
            if str(spec.get("yf_symbol", "")).endswith((".TW", ".TWO"))
        ][:6]
        chip_lines = []
        if tw_macro_chips:
            parts = []
            if "tx_foreign_net_oi" in tw_macro_chips:
                chg_s = f"（日變 {tw_macro_chips['tx_foreign_chg']:+,d}）" if tw_macro_chips.get("tx_foreign_chg") is not None else ""
                parts.append(f"外資台指期未平倉 {tw_macro_chips['tx_foreign_net_oi']:+,d}口{chg_s}")
            if "margin_bal_yi" in tw_macro_chips:
                parts.append(f"大盤融資 {tw_macro_chips['margin_bal_yi']:,.1f}億（{tw_macro_chips['margin_chg_yi']:+.1f}億）")
            if parts:
                dt_tag = (tw_macro_chips.get("tx_date") or tw_macro_chips.get("margin_date") or "")[5:]
                chip_lines.append(f"• 大盤籌碼 ({dt_tag})：{'｜'.join(parts)}")
        for code in tw_chip_codes:
            flow = fetch_finmind_institutional_flow(code)
            if flow:
                chip_lines.append(
                    f"• {code} ({flow['date'][5:]})：合計 {flow['total_1d']:+,.0f}張"
                    f"（外 {flow['foreign']:+,.0f} / 投 {flow['trust']:+,.0f} / 自 {flow['dealer']:+,.0f}）"
                    f"｜近{flow['days']}日 {flow['total_5d']:+,.0f}張"
                )
        if chip_lines:
            lines.append("\n【🏦 台股籌碼與期貨融資 (FinMind)】")
            lines.extend(chip_lines)

        msg = "\n".join(lines)
        if not IS_CI:
            print(title)
            print(msg)
        if not args.dry_run:
            max_prio = max([a["level"] for a in all_alerts] + [3])
            status = send_ntfy(
                cfg.get("ntfy", {}),
                title,
                msg,
                priority=min(max_prio, 4),
                tags=["rocket", "lock"] if is_test else ["dart", "chart_with_upwards_trend"],
            )
            print(f"[{time_str}] mode={args.mode} | status=ok | alerts={len(all_alerts)} | ntfy_http={status}")
        save_state(state)


if __name__ == "__main__":
    main()
