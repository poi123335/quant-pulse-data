"""
Technical Analysis & Market Data Engine for Stock Dashboard.

Provides:
- Real-time & historical OHLCV fetching via Yahoo Finance API
  (Supports Intraday 5m, Daily, Weekly, Monthly, and resampled Yearly K-lines)
- Moving Averages (MA5, MA10, MA20, MA60, MA120)
- Volume & Volume MAs (Vol MA5, Vol MA20, Volume Ratio)
- RSI (RSI6, RSI14) via Wilder's smoothing
- MACD (12, 26, 9: DIF, DEA, Histogram)
- Parallel Regression Channel Lines (Upper, Mid, Lower, trend slope & position)
- Fibonacci Retracement & Extension levels with Linear / Logarithmic scale support
  and separated Retracement vs Breakout Extension levels + diagonal anchor points
- Strictly Validated Elliott Wave Engine:
  * Enforces the 3 Elliott Wave Iron Rules (Rule 1: W2 < 100% W1;
    Rule 2: W3 never shortest; Rule 3: W4 never overlaps W1 in standard impulse)
  * Separates Standard Impulse vs Diagonal candidates
  * Prevents micro-noise trailing bars from fabricating false waves
  * Uses log-return proportions on multi-year charts (Weekly/Monthly/Yearly)
"""

from __future__ import annotations

import datetime
import http.cookiejar
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

try:
    from .short_selling import fetch_short_selling
except ImportError:
    from short_selling import fetch_short_selling


YAHOO_HOSTS = [
    "https://query2.finance.yahoo.com",
    "https://query1.finance.yahoo.com",
]
_host_cursor = 0
_cookie_jar = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_cookie_jar))

YAHOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

_CACHE_LOCK = threading.Lock()
_CHART_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_SEARCH_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
CHART_CACHE_TTL = 12.0
SEARCH_CACHE_TTL = 120.0

# Primary timeframes: 日內 / 日線 / 週線 / 月線 / 年線
# (yahoo_range, yahoo_interval, display_label, output_interval)
TIMEFRAME_PRESETS: dict[str, tuple[str, str, str, str]] = {
    "intraday": ("1d", "5m", "日內 (5分)", "5m"),
    "daily": ("1y", "1d", "日線 (1年)", "1d"),
    "weekly": ("5y", "1wk", "週線 (5年)", "1wk"),
    "monthly": ("10y", "1mo", "月線 (10年)", "1mo"),
    "yearly": ("max", "1mo", "年線 (歷年)", "1yr"),
    # Backward-compatible aliases
    "5m": ("1d", "5m", "日內 (5分)", "5m"),
    "15m": ("5d", "15m", "15分線 (5日)", "15m"),
    "1h": ("1mo", "1h", "小時線 (1月)", "1h"),
    "3mo": ("3mo", "1d", "日線 (3月)", "1d"),
    "6mo": ("6mo", "1d", "日線 (6月)", "1d"),
    "1y": ("1y", "1d", "日線 (1年)", "1d"),
    "2y": ("2y", "1wk", "週線 (2年)", "1wk"),
}

PRIMARY_TIMEFRAMES = ["intraday", "daily", "weekly", "monthly", "yearly"]


def normalize_symbol(raw: str) -> str:
    s = raw.strip().upper()
    if not s:
        return "NVDA"
    return s


def _fetch_yahoo_json(path_and_query: str, timeout: float = 10.0) -> dict[str, Any]:
    global _host_cursor
    last_err: Exception | None = None
    for attempt in range(4):
        host = YAHOO_HOSTS[(_host_cursor + attempt) % len(YAHOO_HOSTS)]
        url = f"{host}{path_and_query}"
        req = urllib.request.Request(url, headers=YAHOO_HEADERS)
        try:
            with _opener.open(req, timeout=timeout) as resp:
                _host_cursor = (_host_cursor + attempt + 1) % len(YAHOO_HOSTS)
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            time.sleep(0.25)
    if last_err:
        raise last_err
    raise RuntimeError("Yahoo Finance request failed")


def search_symbols(query: str) -> list[dict[str, Any]]:
    q = query.strip()
    if not q:
        return []
    key = q.lower()
    now = time.time()
    with _CACHE_LOCK:
        cached = _SEARCH_CACHE.get(key)
    if cached and now - cached[0] < SEARCH_CACHE_TTL:
        return cached[1]
    path = "/v1/finance/search?" + urllib.parse.urlencode(
        {"q": q, "quotesCount": 8, "newsCount": 0}
    )
    try:
        data = _fetch_yahoo_json(path, timeout=6.0)
    except Exception:
        return cached[1] if cached else []
    results = []
    for item in data.get("quotes", []):
        sym = item.get("symbol")
        if not sym:
            continue
        results.append(
            {
                "symbol": sym,
                "name": item.get("shortname") or item.get("longname") or sym,
                "exchange": item.get("exchDisp") or item.get("exchange") or "",
                "type": item.get("quoteType") or "",
            }
        )
    with _CACHE_LOCK:
        _SEARCH_CACHE[key] = (now, results)
    return results


def _resample_yearly(candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate monthly OHLCV candles into true calendar-year K-lines (年線)."""
    buckets: dict[int, list[dict[str, Any]]] = {}
    for c in candles:
        yr = datetime.datetime.fromtimestamp(c["time"], tz=datetime.timezone.utc).year
        buckets.setdefault(yr, []).append(c)

    yearly: list[dict[str, Any]] = []
    for yr in sorted(buckets.keys()):
        group = buckets[yr]
        yearly.append(
            {
                "time": group[-1]["time"],
                "year": yr,
                "open": round(group[0]["open"], 4),
                "high": round(max(x["high"] for x in group), 4),
                "low": round(min(x["low"] for x in group), 4),
                "close": round(group[-1]["close"], 4),
                "volume": int(sum(x["volume"] for x in group)),
            }
        )
    return yearly


def fetch_yahoo_chart(
    symbol: str, timeframe: str = "daily", force_refresh: bool = False
) -> dict[str, Any]:
    """Fetch OHLCV candles and quote metadata from Yahoo Finance with TTL caching."""
    rng, y_interval, tf_label, out_interval = TIMEFRAME_PRESETS.get(
        timeframe, TIMEFRAME_PRESETS["daily"]
    )
    base = normalize_symbol(symbol)
    cache_key = (base, timeframe)
    now = time.time()
    with _CACHE_LOCK:
        cached = _CHART_CACHE.get(cache_key)
    if not force_refresh and cached and (now - cached[0]) < CHART_CACHE_TTL:
        return dict(cached[1])

    candidates = [base]
    if base.isdigit():
        if len(base) <= 4:
            candidates = [f"{base.zfill(4)}.HK", f"{base}.TW", base]
        elif len(base) == 5:
            candidates = [f"{base}.HK", base]

    last_err: Exception | None = None
    data = None
    resolved_symbol = candidates[0]

    for sym in candidates:
        encoded = urllib.parse.quote(sym, safe="^.-=")
        path = (
            f"/v8/finance/chart/{encoded}"
            f"?range={rng}&interval={y_interval}&includePrePost=false"
        )
        try:
            payload = _fetch_yahoo_json(path, timeout=10.0)
            chart = payload.get("chart", {})
            if chart.get("error"):
                last_err = ValueError(chart["error"].get("description", "Symbol error"))
                continue
            results = chart.get("result") or []
            if not results or not results[0].get("timestamp"):
                last_err = ValueError(f"找不到股票代號 {sym} 的行情數據")
                continue
            data = results[0]
            resolved_symbol = data.get("meta", {}).get("symbol", sym)
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and cached:
                return dict(cached[1])
            last_err = ValueError(f"無法取得 {sym} 數據 (HTTP {e.code})")
        except Exception as e:
            if cached:
                return dict(cached[1])
            last_err = e

    if data is None:
        raise ValueError(str(last_err or f"無法取得 {symbol} 的市場數據"))

    meta = data.get("meta", {})
    timestamps = data.get("timestamp", [])
    quote = (data.get("indicators", {}).get("quote") or [{}])[0]
    opens = quote.get("open", [])
    highs = quote.get("high", [])
    lows = quote.get("low", [])
    closes = quote.get("close", [])
    volumes = quote.get("volume", [])

    candles: list[dict[str, Any]] = []
    for i, ts in enumerate(timestamps):
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        c = closes[i] if i < len(closes) else None
        v = volumes[i] if i < len(volumes) else 0
        if o is None or h is None or l is None or c is None:
            continue
        if o <= 0 or h <= 0 or l <= 0 or c <= 0:
            continue
        candles.append(
            {
                "time": int(ts),
                "open": round(float(o), 4),
                "high": round(float(h), 4),
                "low": round(float(l), 4),
                "close": round(float(c), 4),
                "volume": int(v or 0),
            }
        )

    if out_interval == "1yr":
        candles = _resample_yearly(candles)

    if len(candles) < 3:
        raise ValueError(f"{resolved_symbol} 有效K線數據不足 ({len(candles)} 根)")

    price = meta.get("regularMarketPrice")
    if price is None:
        price = candles[-1]["close"]

    # Determine accurate previous-period / daily change:
    prev_close = meta.get("regularMarketPreviousClose") or meta.get("previousClose")
    if prev_close is None:
        if rng == "1d" and meta.get("chartPreviousClose"):
            prev_close = meta.get("chartPreviousClose")
        elif len(candles) >= 2:
            prev_close = candles[-2]["close"]
        else:
            prev_close = candles[0]["open"]

    change = float(price) - float(prev_close)
    change_pct = (change / float(prev_close) * 100.0) if prev_close else 0.0

    period_base = candles[0]["open"] or candles[0]["close"]
    period_change_pct = (
        ((float(price) - float(period_base)) / float(period_base) * 100.0)
        if period_base
        else 0.0
    )

    result = {
        "symbol": resolved_symbol,
        "name": meta.get("shortName") or meta.get("longName") or resolved_symbol,
        "currency": meta.get("currency") or "USD",
        "exchange": meta.get("fullExchangeName") or meta.get("exchangeName") or "",
        "timezone": meta.get("exchangeTimezoneName") or "UTC",
        "timeframe": timeframe,
        "timeframe_label": tf_label,
        "interval": out_interval,
        "market_time": int(meta.get("regularMarketTime") or candles[-1]["time"]),
        "fetched_at": int(time.time()),
        "price": round(float(price), 4),
        "prev_close": round(float(prev_close), 4),
        "change": round(change, 4),
        "change_pct": round(change_pct, 2),
        "period_change_pct": round(period_change_pct, 2),
        "day_high": round(float(meta.get("regularMarketDayHigh") or candles[-1]["high"]), 4),
        "day_low": round(float(meta.get("regularMarketDayLow") or candles[-1]["low"]), 4),
        "day_volume": int(meta.get("regularMarketVolume") or candles[-1]["volume"]),
        "fifty_two_week_high": meta.get("fiftyTwoWeekHigh"),
        "fifty_two_week_low": meta.get("fiftyTwoWeekLow"),
        "candles": candles,
    }
    with _CACHE_LOCK:
        _CHART_CACHE[cache_key] = (now, result)
        _CHART_CACHE[(resolved_symbol, timeframe)] = (now, result)
    return dict(result)


def _sma(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    window_sum = sum(values[:period])
    out[period - 1] = round(window_sum / period, 4)
    for i in range(period, len(values)):
        window_sum += values[i] - values[i - period]
        out[i] = round(window_sum / period, 4)
    return out


def _ema(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if not values or period <= 0:
        return out
    alpha = 2.0 / (period + 1.0)
    ema_val = values[0]
    out[0] = round(ema_val, 4)
    for i in range(1, len(values)):
        ema_val = alpha * values[i] + (1.0 - alpha) * ema_val
        out[i] = round(ema_val, 4)
    return out


def compute_rsi(closes: list[float], period: int = 14) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    if n <= period:
        return out

    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains[i] = diff
        else:
            losses[i] = -diff

    avg_gain = sum(gains[1 : period + 1]) / period
    avg_loss = sum(losses[1 : period + 1]) / period

    if avg_loss == 0:
        out[period] = 100.0
    else:
        rs = avg_gain / avg_loss
        out[period] = round(100.0 - (100.0 / (1.0 + rs)), 2)

    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        if avg_loss == 0:
            out[i] = 100.0
        else:
            rs = avg_gain / avg_loss
            out[i] = round(100.0 - (100.0 / (1.0 + rs)), 2)
    return out


def compute_macd(
    closes: list[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> dict[str, Any]:
    n = len(closes)
    if n == 0:
        return {"dif": [], "dea": [], "hist": [], "latest": {"dif": None, "dea": None, "hist": None, "status": "數據不足"}}

    ema_fast = _ema(closes, fast)
    ema_slow = _ema(closes, slow)
    dif: list[float | None] = []
    for i in range(n):
        if ema_fast[i] is not None and ema_slow[i] is not None:
            dif.append(round(ema_fast[i] - ema_slow[i], 4))
        else:
            dif.append(None)

    dif_vals = [x if x is not None else 0.0 for x in dif]
    dea = _ema(dif_vals, signal)
    hist: list[float | None] = []
    for i in range(n):
        if dif[i] is not None and dea[i] is not None:
            hist.append(round(dif[i] - dea[i], 4))
        else:
            hist.append(None)

    status = "中性"
    if n >= 2 and dif[-1] is not None and dea[-1] is not None and dif[-2] is not None and dea[-2] is not None:
        if dif[-2] <= dea[-2] and dif[-1] > dea[-1]:
            status = "黃金交叉 (偏多)"
        elif dif[-2] >= dea[-2] and dif[-1] < dea[-1]:
            status = "死亡交叉 (偏空)"
        elif dif[-1] > dea[-1] and dif[-1] > 0:
            status = "零軸上方多頭"
        elif dif[-1] > dea[-1]:
            status = "零軸下方反彈"
        elif dif[-1] < dea[-1] and dif[-1] < 0:
            status = "零軸下方空頭"
        else:
            status = "高檔回調"

    return {
        "dif": dif,
        "dea": dea,
        "hist": hist,
        "latest": {
            "dif": dif[-1],
            "dea": dea[-1],
            "hist": hist[-1],
            "status": status,
        },
    }


def compute_atr(candles: list[dict[str, Any]], period: int = 14) -> list[float]:
    n = len(candles)
    if n == 0:
        return []
    trs = [candles[0]["high"] - candles[0]["low"]]
    for i in range(1, n):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atrs: list[float] = []
    cur = trs[0]
    for i in range(n):
        if i < period:
            cur = sum(trs[: i + 1]) / (i + 1)
        else:
            cur = (cur * (period - 1) + trs[i]) / period
        atrs.append(cur)
    return atrs


def compute_channel_lines(
    candles: list[dict[str, Any]],
    window: int | None = None,
    use_log: bool = False,
) -> dict[str, Any]:
    """Compute Parallel Linear or Log-Price Regression Channel over the active trend window."""
    n = len(candles)
    if n < 5:
        return {"available": False}

    if window is not None:
        lookback = min(n, window)
    elif n <= 35:
        lookback = n
    else:
        lookback = min(max(int(n * 0.55), 35), min(n, 100))

    start_idx = max(0, n - lookback)
    seg = candles[start_idx:]
    m = len(seg)

    eff_log = bool(use_log and all(c["low"] > 0 and c["close"] > 0 for c in seg))
    xs = list(range(m))
    ys = [math.log(c["close"]) if eff_log else c["close"] for c in seg]
    hi_vals = [math.log(c["high"]) if eff_log else c["high"] for c in seg]
    lo_vals = [math.log(c["low"]) if eff_log else c["low"] for c in seg]
    mean_x = (m - 1) / 2.0
    mean_y = sum(ys) / m

    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    den = sum((x - mean_x) ** 2 for x in xs) or 1.0
    slope = num / den
    intercept = mean_y - slope * mean_x

    high_res = sorted(hi_vals[i] - (intercept + slope * i) for i in range(m))
    low_res = sorted(lo_vals[i] - (intercept + slope * i) for i in range(m))

    upper_offset = high_res[min(m - 1, int(m * 0.96))]
    lower_offset = low_res[max(0, int(m * 0.04))]

    std_dev = math.sqrt(sum((ys[i] - (intercept + slope * i)) ** 2 for i in range(m)) / m)
    upper_offset = max(upper_offset, std_dev * 1.4)
    lower_offset = min(lower_offset, -std_dev * 1.4)

    s_mid_raw = intercept
    e_mid_raw = intercept + slope * (m - 1)
    if eff_log:
        start_mid = math.exp(s_mid_raw)
        end_mid = math.exp(e_mid_raw)
        start_upper = math.exp(s_mid_raw + upper_offset)
        end_upper = math.exp(e_mid_raw + upper_offset)
        start_lower = math.exp(s_mid_raw + lower_offset)
        end_lower = math.exp(e_mid_raw + lower_offset)
        last_y = math.log(max(seg[-1]["close"], 1e-6))
        width = max((e_mid_raw + upper_offset) - (e_mid_raw + lower_offset), 1e-6)
        pos_pct = (last_y - (e_mid_raw + lower_offset)) / width * 100.0
    else:
        start_mid = s_mid_raw
        end_mid = e_mid_raw
        start_upper = start_mid + upper_offset
        end_upper = end_mid + upper_offset
        start_lower = max(0.0001, start_mid + lower_offset)
        end_lower = max(0.0001, end_mid + lower_offset)
        last_close = seg[-1]["close"]
        width = max(end_upper - end_lower, 1e-6)
        pos_pct = (last_close - end_lower) / width * 100.0

    total_change_pct = ((end_mid - start_mid) / abs(start_mid) * 100.0) if start_mid else 0.0
    if total_change_pct > 3.0:
        direction = "上升通道"
        direction_code = "up"
    elif total_change_pct < -3.0:
        direction = "下降通道"
        direction_code = "down"
    else:
        direction = "橫盤震盪通道"
        direction_code = "sideways"

    if pos_pct >= 85:
        position_note = "逼近通道上軌 (壓力區)"
    elif pos_pct <= 15:
        position_note = "逼近通道下軌 (支撐區)"
    elif pos_pct >= 55:
        position_note = "處於通道上半部 (偏強)"
    elif pos_pct <= 45:
        position_note = "處於通道下半部 (偏弱)"
    else:
        position_note = "貼近通道中軸"

    ss_tot = sum((y - mean_y) ** 2 for y in ys) or 1e-9
    ss_res = sum((ys[i] - (intercept + slope * i)) ** 2 for i in range(m))
    r2 = max(0.0, min(1.0, 1.0 - ss_res / ss_tot))

    return {
        "available": True,
        "scale_used": "log" if eff_log else "linear",
        "start_index": start_idx,
        "end_index": n - 1,
        "start_time": candles[start_idx]["time"],
        "end_time": candles[-1]["time"],
        "upper": {"start": round(start_upper, 4), "end": round(end_upper, 4)},
        "mid": {"start": round(start_mid, 4), "end": round(end_mid, 4)},
        "lower": {"start": round(start_lower, 4), "end": round(end_lower, 4)},
        "slope_pct": round(total_change_pct, 2),
        "r_squared": round(r2, 2),
        "direction": direction,
        "direction_code": direction_code,
        "position_pct": round(pos_pct, 1),
        "position_note": position_note,
    }


def _wave_len(a: float, b: float, use_log: bool) -> float:
    if use_log and a > 0 and b > 0:
        return abs(math.log(b / a))
    return abs(b - a)


def _project_price(base: float, ref_len: float, mult: float, bullish: bool, use_log: bool) -> float:
    if use_log and base > 0:
        delta = ref_len * mult
        return base * math.exp(delta if bullish else -delta)
    return base + ref_len * mult if bullish else base - ref_len * mult


def _detect_zigzag_pivots(
    candles: list[dict[str, Any]], sensitivity: str = "standard", interval: str = "1d"
) -> tuple[list[dict[str, Any]], float]:
    """
    Adaptive percentage/ATR ZigZag pivot detector.
    - Uses percentage reversal threshold adapted to timeframe volatility.
    - Never fabricates a false trailing wave from sub-threshold closing noise.
    """
    n = len(candles)
    if n < 5:
        return [], 0.05

    # Compute median relative bar range (high-low)/close for scale-invariant volatility (handles multi-year 10x moves!)
    rel_ranges = sorted(
        (c["high"] - c["low"]) / c["close"] for c in candles if c["close"] > 0
    )
    med_rel = rel_ranges[len(rel_ranges) // 2] if rel_ranges else 0.02

    mult_map = {"sensitive": 2.2, "standard": 3.4, "conservative": 4.8}
    mult = mult_map.get(sensitivity, 3.4)

    # Bounds tailored by interval
    if interval == "1yr":
        threshold = max(0.12, min(0.38, med_rel * (mult * 0.45)))
    elif interval == "1mo":
        threshold = max(0.08, min(0.28, med_rel * (mult * 0.65)))
    elif interval == "1wk":
        threshold = max(0.05, min(0.20, med_rel * (mult * 0.85)))
    elif interval in ("5m", "15m"):
        threshold = max(0.006, min(0.04, med_rel * mult))
    else:
        threshold = max(0.03, min(0.15, med_rel * mult))

    pivots: list[dict[str, Any]] = []
    direction = 0  # 1 = searching for high, -1 = searching for low
    ext_idx = 0
    ext_high = candles[0]["high"]
    ext_low = candles[0]["low"]
    hi_idx = 0
    lo_idx = 0

    for i in range(1, n):
        h = candles[i]["high"]
        l = candles[i]["low"]

        if direction == 0:
            if h > ext_high:
                ext_high = h
                hi_idx = i
            if l < ext_low:
                ext_low = l
                lo_idx = i

            if ext_low > 0 and (h - ext_low) / ext_low >= threshold:
                pivots.append(
                    {
                        "index": lo_idx,
                        "time": candles[lo_idx]["time"],
                        "price": round(ext_low, 4),
                        "type": "low",
                    }
                )
                direction = 1
                ext_idx = i
                ext_high = h
            elif ext_high > 0 and (ext_high - l) / ext_high >= threshold:
                pivots.append(
                    {
                        "index": hi_idx,
                        "time": candles[hi_idx]["time"],
                        "price": round(ext_high, 4),
                        "type": "high",
                    }
                )
                direction = -1
                ext_idx = i
                ext_low = l
        elif direction == 1:
            if h >= ext_high:
                ext_high = h
                ext_idx = i
            elif ext_high > 0 and (ext_high - l) / ext_high >= threshold:
                pivots.append(
                    {
                        "index": ext_idx,
                        "time": candles[ext_idx]["time"],
                        "price": round(ext_high, 4),
                        "type": "high",
                    }
                )
                direction = -1
                ext_idx = i
                ext_low = l
        else:
            if l <= ext_low:
                ext_low = l
                ext_idx = i
            elif ext_low > 0 and (h - ext_low) / ext_low >= threshold:
                pivots.append(
                    {
                        "index": ext_idx,
                        "time": candles[ext_idx]["time"],
                        "price": round(ext_low, 4),
                        "type": "low",
                    }
                )
                direction = 1
                ext_idx = i
                ext_high = h

    # Append final active extreme
    if direction == 1:
        pivots.append(
            {
                "index": ext_idx,
                "time": candles[ext_idx]["time"],
                "price": round(ext_high, 4),
                "type": "high",
                "developing": True,
            }
        )
    elif direction == -1:
        pivots.append(
            {
                "index": ext_idx,
                "time": candles[ext_idx]["time"],
                "price": round(ext_low, 4),
                "type": "low",
                "developing": True,
            }
        )
    else:
        if lo_idx <= hi_idx:
            pivots = [
                {"index": lo_idx, "time": candles[lo_idx]["time"], "price": round(ext_low, 4), "type": "low"},
                {"index": hi_idx, "time": candles[hi_idx]["time"], "price": round(ext_high, 4), "type": "high", "developing": True},
            ]
        else:
            pivots = [
                {"index": hi_idx, "time": candles[hi_idx]["time"], "price": round(ext_high, 4), "type": "high"},
                {"index": lo_idx, "time": candles[lo_idx]["time"], "price": round(ext_low, 4), "type": "low", "developing": True},
            ]

    # CRITICAL ELLIOTT WAVE FIX:
    # Only add a developing reversal leg after the last extreme if price has reversed by
    # a meaningful fraction (>= 55% of threshold) — never turn tiny 0.2% noise into a new wave!
    if pivots and pivots[-1]["index"] < n - 1:
        last_pt = pivots[-1]
        sub_candles = candles[last_pt["index"] :]
        if last_pt["type"] == "high":
            min_i_rel = min(range(len(sub_candles)), key=lambda j: sub_candles[j]["low"])
            min_p = sub_candles[min_i_rel]["low"]
            rev_pct = (last_pt["price"] - min_p) / last_pt["price"] if last_pt["price"] > 0 else 0
            if rev_pct >= threshold * 0.55 and min_i_rel > 0:
                last_pt.pop("developing", None)
                abs_i = last_pt["index"] + min_i_rel
                pivots.append(
                    {
                        "index": abs_i,
                        "time": candles[abs_i]["time"],
                        "price": round(min_p, 4),
                        "type": "low",
                        "developing": True,
                    }
                )
        else:
            max_i_rel = max(range(len(sub_candles)), key=lambda j: sub_candles[j]["high"])
            max_p = sub_candles[max_i_rel]["high"]
            rev_pct = (max_p - last_pt["price"]) / last_pt["price"] if last_pt["price"] > 0 else 0
            if rev_pct >= threshold * 0.55 and max_i_rel > 0:
                last_pt.pop("developing", None)
                abs_i = last_pt["index"] + max_i_rel
                pivots.append(
                    {
                        "index": abs_i,
                        "time": candles[abs_i]["time"],
                        "price": round(max_p, 4),
                        "type": "high",
                        "developing": True,
                    }
                )

    return pivots, threshold


def _score_impulse(
    pts: list[dict[str, Any]], bullish: bool, use_log: bool
) -> tuple[float, bool, list[dict[str, Any]], list[str]]:
    """
    Strictly validate and score a sequence of 3 to 6 pivots (P0..Pk) as an Elliott Impulse Wave.

    Returns:
      (score or -1 if invalid, is_diagonal, rules_check_list, explanation_notes)
    """
    k = len(pts) - 1
    p = [pt["price"] for pt in pts]
    notes: list[str] = []
    rules: list[dict[str, Any]] = []
    is_diagonal = False
    score = 52.0

    if bullish and pts[0]["type"] != "low":
        return -1.0, False, [], []
    if not bullish and pts[0]["type"] != "high":
        return -1.0, False, [], []

    w1 = _wave_len(p[0], p[1], use_log)
    if w1 <= 0:
        return -1.0, False, [], []

    # ---- Iron Rule 1: Wave 2 must NEVER retrace beyond start of Wave 1 (P0) ----
    if k >= 2:
        if (bullish and p[2] <= p[0]) or (not bullish and p[2] >= p[0]):
            return -1.0, False, [], []
        w2 = _wave_len(p[1], p[2], use_log)
        ret2 = w2 / w1
        rules.append({"rule": "鐵律一：第 2 浪未跌破/突破第 1 浪起點", "passed": True})
        if 0.382 <= ret2 <= 0.786:
            score += 14.0
            notes.append(f"第 2 浪回調 {ret2*100:.1f}%，精準落於黃金分割區間 (38.2%–78.6%)")
        elif 0.236 <= ret2 < 0.382:
            score += 8.0
            notes.append(f"第 2 浪強勢淺回調 {ret2*100:.1f}%，未破第 1 浪起點")
        else:
            score += 3.0
            notes.append(f"第 2 浪回調 {ret2*100:.1f}%，守住第 1 浪起點 (符合鐵律一)")

    # ---- Wave 3 progress & extension check ----
    if k >= 3:
        if (bullish and p[3] <= p[1]) or (not bullish and p[3] >= p[1]):
            return -1.0, False, [], []
        w3 = _wave_len(p[2], p[3], use_log)
        ratio31 = w3 / w1
        if ratio31 >= 1.618:
            score += 18.0
            notes.append(f"第 3 浪幅度為第 1 浪的 {ratio31:.2f} 倍 (≥1.618 黃金延伸主推浪)")
        elif ratio31 >= 1.0:
            score += 11.0
            notes.append(f"第 3 浪幅度為第 1 浪的 {ratio31:.2f} 倍，確認突破第 1 浪極值")
        else:
            score -= 5.0
            notes.append(f"第 3 浪目前為第 1 浪的 {ratio31:.2f} 倍，尚未達典型主升/主跌倍數")

    # ---- Iron Rule 3: Standard Impulse Wave 4 must NEVER overlap Wave 1 price territory ----
    if k >= 4:
        w3 = _wave_len(p[2], p[3], use_log)
        w4 = _wave_len(p[3], p[4], use_log)
        ret4 = w4 / w3 if w3 > 0 else 0

        # Cannot break Wave 2 extreme
        if (bullish and p[4] <= p[2]) or (not bullish and p[4] >= p[2]):
            return -1.0, False, [], []

        strict_no_overlap = (bullish and p[4] > p[1]) or (not bullish and p[4] < p[1])
        if strict_no_overlap:
            rules.append({"rule": "鐵律三：第 4 浪未重疊第 1 浪區間 (標準推動浪)", "passed": True})
            if 0.236 <= ret4 <= 0.50:
                score += 13.0
                notes.append(f"第 4 浪回調第 3 浪的 {ret4*100:.1f}% (標準 23.6%–50%) 且不重疊第 1 浪")
            else:
                score += 7.0
                notes.append(f"第 4 浪回調 {ret4*100:.1f}%，未重疊第 1 浪價位 (符合鐵律三)")
        else:
            # Overlap violates standard impulse! Only allow as a Diagonal candidate if overlap is mild
            # (retraces <= 35% into Wave 1 territory) and penalize score clearly.
            overlap_depth = _wave_len(p[1], p[4], use_log) / max(_wave_len(p[0], p[1], use_log), 1e-9)
            if overlap_depth > 0.35:
                return -1.0, False, [], []
            is_diagonal = True
            score -= 18.0
            rules.append({"rule": "鐵律三：第 4 浪重疊第 1 浪 (非標準推動浪，僅屬楔形候選)", "passed": False})
            notes.append(f"注意：第 4 浪侵入第 1 浪區間，不屬標準推動浪，僅視為引導/終結楔形候選")

    # ---- Iron Rule 2: Wave 3 must NEVER be the shortest among Waves 1, 3, 5 ----
    if k == 5:
        w3 = _wave_len(p[2], p[3], use_log)
        w5 = _wave_len(p[4], p[5], use_log)
        if w3 < w1 and w3 < w5:
            return -1.0, False, [], []
        rules.append({"rule": "鐵律二：第 3 浪非 1、3、5 浪中最短浪", "passed": True})
        if (bullish and p[5] > p[3]) or (not bullish and p[5] < p[3]):
            score += 9.0
            notes.append(f"第 5 浪創波段新極值，第 3 浪確認非最短浪 (符合鐵律二)")
        else:
            score += 2.0
            notes.append("第 5 浪未創新極值，屬「失敗第五浪 / 截斷浪」動能衰竭訊號")
    elif k >= 3:
        rules.append({"rule": "鐵律二：第 3 浪進行中（須待 5 浪完成最終檢核）", "passed": True})

    # Bonus for richer valid structure
    score += k * 2.0
    max_cap = 72.0 if is_diagonal else 95.0
    return max(35.0, min(max_cap, round(score, 1))), is_diagonal, rules, notes


def compute_elliott_wave(
    candles: list[dict[str, Any]], sensitivity: str = "standard", interval: str = "1d"
) -> dict[str, Any]:
    """
    Strictly validated Elliott Wave Counter:
    1) Evaluates 5-wave Impulse + A/B/C correction
    2) Evaluates active Impulse waves (2, 3, 4, 5) under strict Iron Rules
    3) Evaluates standalone 3-wave Corrective A-B-C (Zigzag / Flat) structures
    """
    n = len(candles)
    if n < 5:
        return {
            "available": False,
            "current_wave": "K線根數過少，無法計數",
            "wave_label_short": "N/A",
            "confidence": 0,
            "pivots": [],
            "rules_check": [],
            "notes": ["建議切換至日線或週線以取得足夠波段轉折點。"],
        }

    pivots, threshold = _detect_zigzag_pivots(candles, sensitivity=sensitivity, interval=interval)
    if len(pivots) < 3:
        return {
            "available": False,
            "current_wave": "波段轉折點不足",
            "wave_label_short": "盤整",
            "confidence": 0,
            "pivots": [],
            "rules_check": [],
            "notes": ["此週期轉折幅度低於門檻，可將波浪靈敏度調為「靈敏」或切換週期。"],
        }

    min_p = min(c["low"] for c in candles)
    max_p = max(c["high"] for c in candles)
    use_log = min_p > 0 and (max_p / min_p >= 2.0)

    best_candidate: dict[str, Any] | None = None

    # Helper: check whether P0 is a meaningful extreme in the slice [P0..Pk]
    def _is_valid_origin(sub: list[dict[str, Any]], bullish: bool) -> bool:
        p0 = sub[0]["price"]
        # P0 should be the lowest (bullish) or highest (bearish) of the impulse segment
        for pt in sub[1:]:
            if bullish and pt["price"] < p0:
                return False
            if not bullish and pt["price"] > p0:
                return False
        return True

    # 1) Check Completed 5-Wave Impulse + Corrective A / A-B / A-B-C
    for corr_len in (3, 2, 1):
        total_needed = 6 + corr_len
        if len(pivots) < total_needed:
            continue
        sub = pivots[-total_needed:]
        imp_pts = sub[:6]
        corr_pts = sub[5:]
        for bullish_imp in (True, False):
            if not _is_valid_origin(imp_pts, bullish_imp):
                continue
            imp_score, is_diag, rules, imp_notes = _score_impulse(imp_pts, bullish_imp, use_log)
            if imp_score < 0:
                continue

            p0 = imp_pts[0]["price"]
            p5 = corr_pts[0]["price"]
            pA = corr_pts[1]["price"]
            if (bullish_imp and pA >= p5) or (not bullish_imp and pA <= p5):
                continue

            imp_total = _wave_len(p0, p5, use_log)
            wA = _wave_len(p5, pA, use_log)
            # Wave A must retrace a meaningful portion of the 5-wave move (>= 15%)
            if imp_total <= 0 or (wA / imp_total) < 0.15:
                continue

            score = imp_score + (3.0 if not is_diag else -4.0)
            corr_notes = list(imp_notes)

            if corr_len >= 2:
                pB = corr_pts[2]["price"]
                if (bullish_imp and pB <= pA) or (not bullish_imp and pB >= pA):
                    continue
                wB = _wave_len(pA, pB, use_log)
                retB = wB / max(wA, 1e-9)
                # Standard Zigzag (0.382-0.786) or Flat (0.8-1.272); reject huge >1.382 breakouts as B
                if retB > 1.382:
                    continue
                if 0.35 <= retB <= 0.786:
                    score += 6.0
                    corr_notes.append(f"B 浪反彈 A 浪的 {retB*100:.1f}%，符合典型鋸齒形修正 (Zigzag)")
                elif 0.786 < retB <= 1.05:
                    score += 4.0
                    corr_notes.append(f"B 浪回測 A 浪 {retB*100:.1f}%，偏向平台形修正 (Flat)")
                else:
                    score -= 3.0
                    corr_notes.append(f"B 浪反彈幅度達 A 浪 {retB*100:.1f}% (屬淺反彈或擴張平台)")

            if corr_len == 3:
                pC = corr_pts[3]["price"]
                if (bullish_imp and pC >= corr_pts[2]["price"]) or (not bullish_imp and pC <= corr_pts[2]["price"]):
                    continue
                wC = _wave_len(corr_pts[2]["price"], pC, use_log)
                ratioCA = wC / max(wA, 1e-9)
                if 0.618 <= ratioCA <= 1.618:
                    score += 6.0
                corr_notes.append(f"C 浪長度為 A 浪的 {ratioCA:.2f} 倍，ABC 修正進入末段")

            labels = ["0", "1", "2", "3", "4", "5"] + ["A", "B", "C"][:corr_len]
            labeled_pivots = [{**pt, "label": lbl} for pt, lbl in zip(sub, labels)]
            wave_letter = ["A", "B", "C"][corr_len - 1]
            dir_txt = "多頭5浪後修正" if bullish_imp else "空頭5浪後反彈"
            phase_desc = {
                "A": f"{dir_txt} A 浪 (初段修正)",
                "B": f"{dir_txt} B 浪 (次級反抽)",
                "C": f"{dir_txt} C 浪 (修正末段)",
            }[wave_letter]

            if wave_letter == "A":
                invalidation = p5
                target = _project_price(p5, imp_total, 0.382, not bullish_imp, use_log)
                outlook = "完成 5 浪推動進入 A 浪修正，初步留意整段 5 浪的 38.2% 回調位"
            elif wave_letter == "B":
                invalidation = p5
                target = _project_price(corr_pts[2]["price"], wA, 1.0, not bullish_imp, use_log)
                outlook = "B 浪反抽完成後，C 浪典型等距目標約為 A 浪的 1.0 倍"
            else:
                invalidation = corr_pts[2]["price"]
                ratio_c_curr = _wave_len(corr_pts[2]["price"], pC, use_log) / max(wA, 1e-9)
                ext_mult = 1.272 if ratio_c_curr < 1.272 else 1.618
                target = _project_price(corr_pts[2]["price"], wA, ext_mult, not bullish_imp, use_log)
                outlook = f"C 浪修正推進中，參考 A 浪 {ext_mult:.3f}x 延伸位，留意完成後開啟新一輪 5 浪循環"

            cand = {
                "score": min(94.0 if not is_diag else 72.0, round(score, 1)),
                "current_wave": phase_desc,
                "wave_label_short": f"修正 {wave_letter} 浪",
                "wave_number": wave_letter,
                "trend": "corrective_down" if bullish_imp else "corrective_up",
                "trend_label": "ABC 修正結構" + (" (前段為楔形)" if is_diag else " (前段符合標準5浪)"),
                "is_diagonal": is_diag,
                "rules_check": rules,
                "pivots": labeled_pivots,
                "invalidation": round(invalidation, 4),
                "target_price": round(target, 4),
                "next_outlook": outlook,
                "notes": corr_notes[-3:],
            }
            if best_candidate is None or cand["score"] > best_candidate["score"]:
                best_candidate = cand

    # 2) Check Active Impulse Waves (5, 4, 3, 2 waves)
    for num_waves in (5, 4, 3, 2):
        needed = num_waves + 1
        if len(pivots) < needed:
            continue
        sub = pivots[-needed:]
        for bullish in (True, False):
            if not _is_valid_origin(sub, bullish):
                continue
            sc, is_diag, rules, notes = _score_impulse(sub, bullish, use_log)
            if sc < 0:
                continue
            labels = [str(i) for i in range(needed)]
            labeled_pivots = [{**pt, "label": lbl} for pt, lbl in zip(sub, labels)]
            dir_word = "上升" if bullish else "下跌"
            stage_map = {
                2: "回調蓄勢",
                3: "主升段" if bullish else "主跌段",
                4: "中繼整理",
                5: "末升段" if bullish else "末跌段",
            }
            p = [pt["price"] for pt in sub]
            w1 = _wave_len(p[0], p[1], use_log)

            if num_waves == 2:
                invalidation = p[0]
                target = _project_price(p[2], w1, 1.618, bullish, use_log)
                next_desc = "守穩第 1 浪起點則有望展開第 3 浪主趨勢 (1.618x 延伸目標)"
            elif num_waves == 3:
                invalidation = p[1]  # Standard impulse invalidated if price falls back into W1
                target = _project_price(p[2], w1, 1.618, bullish, use_log)
                if (bullish and p[3] >= target) or (not bullish and p[3] <= target):
                    target = _project_price(p[2], w1, 2.618, bullish, use_log)
                next_desc = "第 3 浪主推段延續中，留意 1.618 / 2.618 倍延伸目標；回調不應重疊第 1 浪"
            elif num_waves == 4:
                invalidation = p[1]
                target = _project_price(p[4], w1, 1.0, bullish, use_log)
                next_desc = "第 4 浪整理守穩第 1 浪價位後，第 5 浪等距目標約為第 1 浪的 1.0 倍"
            else:  # 5
                invalidation = p[4]
                w05 = _wave_len(p[0], p[5], use_log)
                target = _project_price(p[5], w05, 0.382, not bullish, use_log)
                next_desc = "第 5 浪末段留意 RSI/MACD 背離，完成後通常進入 ABC 三浪修正"

            cand = {
                "score": sc,
                "current_wave": f"{dir_word}第 {num_waves} 浪 ({stage_map[num_waves]})",
                "wave_label_short": f"第 {num_waves} 浪" + ("·楔形" if is_diag else ""),
                "wave_number": str(num_waves),
                "trend": "impulse_up" if bullish else "impulse_down",
                "trend_label": (
                    ("多頭" if bullish else "空頭")
                    + ("楔形候選 (Diagonal)" if is_diag else "標準推動浪 (1-5)")
                ),
                "is_diagonal": is_diag,
                "rules_check": rules,
                "pivots": labeled_pivots,
                "invalidation": round(invalidation, 4),
                "target_price": round(target, 4),
                "next_outlook": next_desc,
                "notes": notes[-3:],
            }
            if best_candidate is None or cand["score"] > best_candidate["score"]:
                best_candidate = cand

    # 3) Evaluate Standalone 3-Wave Corrective Structure (0 -> A -> B -> C)
    if len(pivots) >= 4:
        sub = pivots[-4:]
        p = [pt["price"] for pt in sub]
        # Downward ABC (P0 high -> PA low -> PB high -> PC low) or Upward ABC
        for abc_down in (True, False):
            if abc_down and not (sub[0]["type"] == "high" and p[1] < p[0] and p[2] > p[1] and p[3] < p[2]):
                continue
            if not abc_down and not (sub[0]["type"] == "low" and p[1] > p[0] and p[2] < p[1] and p[3] > p[2]):
                continue
            wA = _wave_len(p[0], p[1], use_log)
            wB = _wave_len(p[1], p[2], use_log)
            wC = _wave_len(p[2], p[3], use_log)
            if wA <= 0:
                continue
            retB = wB / wA
            ratioCA = wC / wA
            if retB <= 1.05:
                sc = 64.0
                notes_abc = []
                if 0.382 <= retB <= 0.786:
                    sc += 10.0
                    notes_abc.append(f"B 浪回調 A 浪 {retB*100:.1f}%，符合鋸齒形 ABC 修正比例")
                else:
                    notes_abc.append(f"B 浪回調 A 浪 {retB*100:.1f}%，屬平台/淺幅反抽結構")
                if 0.618 <= ratioCA <= 1.618:
                    sc += 8.0
                    notes_abc.append(f"C 浪為 A 浪的 {ratioCA:.2f} 倍，符合常見黃金比率 (0.618–1.618x)")
                else:
                    notes_abc.append(f"C 浪目前為 A 浪的 {ratioCA:.2f} 倍")

                labels = ["0", "A", "B", "C"]
                labeled_pivots = [{**pt, "label": lbl} for pt, lbl in zip(sub, labels)]
                target = _project_price(p[2], wA, 1.0 if ratioCA < 1.0 else 1.618, not abc_down, use_log)
                cand = {
                    "score": round(sc, 1),
                    "current_wave": ("下跌修正 C 浪" if abc_down else "反彈修正 C 浪") + " (ABC 結構)",
                    "wave_label_short": "修正 C 浪",
                    "wave_number": "C",
                    "trend": "corrective_down" if abc_down else "corrective_up",
                    "trend_label": "獨立 ABC 三浪修正",
                    "is_diagonal": False,
                    "rules_check": [
                        {
                            "rule": (
                                "B 浪未突破 A 浪起點 (符合標準鋸齒/平台修正)"
                                if retB <= 1.0
                                else f"B 浪輕微超越 A 浪起點 ({retB*100:.1f}%)，屬擴張平台候選"
                            ),
                            "passed": retB <= 1.0,
                        },
                        {"rule": "C 浪與 A 浪呈現黃金延伸結構", "passed": 0.618 <= ratioCA <= 1.618},
                    ],
                    "pivots": labeled_pivots,
                    "invalidation": round(p[0], 4),
                    "target_price": round(target, 4),
                    "next_outlook": "目前偏向獨立 ABC 調整浪，留意 C 浪完成於 A 浪 1.0x / 1.618x 等距位置",
                    "notes": notes_abc,
                }
                if best_candidate is None or cand["score"] > best_candidate["score"]:
                    best_candidate = cand

    # 4) Fallback if only 3 pivots form a preliminary wave
    if best_candidate is None:
        sub = pivots[-min(3, len(pivots)) :]
        bullish = sub[-1]["price"] >= sub[0]["price"]
        labels = ["0", "1", "2"][: len(sub)]
        labeled_pivots = [{**pt, "label": lbl} for pt, lbl in zip(sub, labels)]
        best_candidate = {
            "score": 50.0,
            "current_wave": ("上升" if bullish else "下跌") + f"第 {len(sub)-1} 浪 (初期結構)",
            "wave_label_short": f"第 {len(sub)-1} 浪",
            "wave_number": labels[-1],
            "trend": "impulse_up" if bullish else "impulse_down",
            "trend_label": "初期波段形成中",
            "is_diagonal": False,
            "rules_check": [{"rule": "波段剛起步，尚待後續浪型確認三鐵律", "passed": True}],
            "pivots": labeled_pivots,
            "invalidation": round(sub[0]["price"], 4),
            "target_price": round(
                _project_price(
                    sub[-1]["price"],
                    _wave_len(sub[0]["price"], sub[1]["price"], use_log),
                    1.0,
                    bullish,
                    use_log,
                ),
                4,
            ),
            "next_outlook": "轉折剛起步，建議配合均線、通道與成交量確認主趨勢方向",
            "notes": ["此區間僅形成初步轉折，尚未構成完整 5 浪或 ABC 結構。"],
        }

    last_pt = best_candidate["pivots"][-1]
    proj_index = n - 1 + max(2, min(14, max(2, n // 10)))
    best_candidate["projection"] = {
        "from_index": last_pt["index"],
        "from_price": last_pt["price"],
        "to_index": proj_index,
        "to_price": best_candidate["target_price"],
    }
    best_candidate["available"] = True
    best_candidate["scale_used"] = "log" if use_log else "linear"
    best_candidate["reversal_threshold_pct"] = round(threshold * 100, 1)
    best_candidate["confidence"] = int(round(best_candidate.pop("score")))
    best_candidate.setdefault("next_outlook", "依據波浪結構推估下一關鍵價位")
    return best_candidate


def compute_fibonacci(
    candles: list[dict[str, Any]],
    mode: str = "swing",
    fib_scale: str = "auto",
    elliott: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Standard Fibonacci Retracement & Extension Engine:
    - Anchor modes:
      * 'swing': Major swing high/low in active window (last 75% or full on short series)
      * 'wave': Anchors directly to the primary leg of the detected Elliott Wave
      * 'full': Entire loaded chart High & Low
    - Scale:
      * 'auto': Uses Logarithmic Fibonacci when High/Low >= 2.2 (essential for Weekly/Monthly/Yearly!)
      * 'linear': Arithmetic retracement
      * 'log': Logarithmic proportional retracement
    - Clearly separates Retracement (0% -> 100%) from Breakout/Breakdown Extensions (127.2%, 161.8%).
    """
    n = len(candles)
    if n < 3:
        return {"available": False}

    hi_idx = None
    lo_idx = None

    if mode == "wave" and elliott and elliott.get("available") and len(elliott.get("pivots", [])) >= 2:
        pivs = elliott["pivots"]
        hi_pt = max(pivs, key=lambda pt: pt["price"])
        lo_pt = min(pivs, key=lambda pt: pt["price"])
        hi_idx = hi_pt["index"]
        lo_idx = lo_pt["index"]

    if hi_idx is None or lo_idx is None or hi_idx == lo_idx:
        if mode == "full":
            start_idx = 0
        elif n <= 15:
            start_idx = 0
        elif n <= 50:
            # Yearly charts (e.g. 20-45 years): anchor swing to recent ~10 years
            start_idx = max(0, n - 10)
        else:
            start_idx = max(0, int(n * 0.25))
        window = candles[start_idx:]
        hi_rel = max(range(len(window)), key=lambda i: window[i]["high"])
        lo_rel = min(range(len(window)), key=lambda i: window[i]["low"])
        hi_idx = start_idx + hi_rel
        lo_idx = start_idx + lo_rel

    high_price = candles[hi_idx]["high"]
    low_price = candles[lo_idx]["low"]
    if high_price <= low_price or low_price <= 0:
        return {"available": False}

    # Determine scale (Linear vs Logarithmic)
    if fib_scale == "log":
        use_log = True
    elif fib_scale == "linear":
        use_log = False
    else:
        use_log = (high_price / low_price) >= 2.2

    # Uptrend anchor (Low happened BEFORE High):
    #   Measure retracement DOWNWARD from High (0%) to Low (100%)
    #   Measure breakout extension UPWARD above High (127.2%, 161.8% of Low->High move)
    # Downtrend anchor (High happened BEFORE Low):
    #   Measure rebound retracement UPWARD from Low (0%) to High (100%)
    #   Measure breakdown extension DOWNWARD below Low (127.2%, 161.8% of High->Low move)
    uptrend_anchor = lo_idx < hi_idx
    anchor_a = (
        {"index": lo_idx, "price": round(low_price, 4), "label": "波段低點 (100%)"}
        if uptrend_anchor
        else {"index": hi_idx, "price": round(high_price, 4), "label": "波段高點 (100%)"}
    )
    anchor_b = (
        {"index": hi_idx, "price": round(high_price, 4), "label": "波段高點 (0%)"}
        if uptrend_anchor
        else {"index": lo_idx, "price": round(low_price, 4), "label": "波段低點 (0%)"}
    )

    ret_ratios = [
        (0.0, "0.0%", False),
        (0.236, "23.6%", False),
        (0.382, "38.2%", True),
        (0.5, "50.0%", False),
        (0.618, "61.8%", True),
        (0.786, "78.6%", False),
        (1.0, "100.0%", False),
    ]
    ext_ratios = [
        (1.272, "1.272x 延伸", False),
        (1.618, "1.618x 黃金延伸", True),
    ]

    diff = high_price - low_price
    log_diff = math.log(high_price / low_price)

    def _calc_ret(ratio: float) -> float:
        if uptrend_anchor:
            if use_log:
                return high_price * math.exp(-log_diff * ratio)
            return high_price - diff * ratio
        else:
            if use_log:
                return low_price * math.exp(log_diff * ratio)
            return low_price + diff * ratio

    def _calc_ext(ratio: float) -> float:
        # Extension projects BEYOND anchor_b in the original trend direction
        if uptrend_anchor:
            if use_log:
                return low_price * math.exp(log_diff * ratio)
            return low_price + diff * ratio
        else:
            if use_log:
                return high_price * math.exp(-log_diff * ratio)
            return max(0.0001, high_price - diff * ratio)

    retracements = []
    for ratio, label, is_key in ret_ratios:
        retracements.append(
            {
                "ratio": ratio,
                "label": label,
                "price": round(_calc_ret(ratio), 4),
                "is_key": is_key,
                "kind": "retracement",
            }
        )

    extensions = []
    for ratio, label, is_key in ext_ratios:
        p_ext = _calc_ext(ratio)
        if p_ext > 0:
            extensions.append(
                {
                    "ratio": ratio,
                    "label": label,
                    "price": round(p_ext, 4),
                    "is_key": is_key,
                    "kind": "extension",
                }
            )

    # Keep unified levels list sorted cleanly by price descending for easy reading & chart plotting
    all_levels = sorted(retracements + extensions, key=lambda x: x["price"], reverse=True)

    last_close = candles[-1]["close"]
    supports = [lv for lv in retracements if lv["price"] <= last_close]
    resistances = [lv for lv in retracements if lv["price"] >= last_close]
    nearest_support = max(supports, key=lambda x: x["price"]) if supports else None
    nearest_resistance = min(resistances, key=lambda x: x["price"]) if resistances else None

    return {
        "available": True,
        "direction": "上升波段回調 (由低→高)" if uptrend_anchor else "下跌波段反彈 (由高→低)",
        "uptrend_anchor": uptrend_anchor,
        "scale_used": "log" if use_log else "linear",
        "scale_label": "對數比例 (Log)" if use_log else "線性比例 (Linear)",
        "start_index": min(lo_idx, hi_idx),
        "anchor_a": anchor_a,
        "anchor_b": anchor_b,
        "high_index": hi_idx,
        "low_index": lo_idx,
        "high_price": round(high_price, 4),
        "low_price": round(low_price, 4),
        "retracements": retracements,
        "extensions": extensions,
        "levels": all_levels,
        "nearest_support": nearest_support,
        "nearest_resistance": nearest_resistance,
    }


def analyze_candles(
    candles: list[dict[str, Any]],
    interval: str = "1d",
    wave_sensitivity: str = "standard",
    fib_mode: str = "swing",
    fib_scale: str = "auto",
) -> dict[str, Any]:
    """Compute MA, Volume, RSI, MACD, Channel (linear/log aware), Elliott Wave & Fibonacci directly on candles."""
    closes = [c["close"] for c in candles]
    volumes = [float(c.get("volume", 0) or 0) for c in candles]

    ma5 = _sma(closes, 5)
    ma10 = _sma(closes, 10)
    ma20 = _sma(closes, 20)
    ma60 = _sma(closes, 60)
    ma120 = _sma(closes, 120)

    vol_ma5 = _sma(volumes, 5)
    vol_ma20 = _sma(volumes, 20)

    rsi6 = compute_rsi(closes, 6)
    rsi14 = compute_rsi(closes, 14)
    macd = compute_macd(closes, 12, 26, 9)
    elliott = compute_elliott_wave(candles, sensitivity=wave_sensitivity, interval=interval)
    fibonacci = compute_fibonacci(candles, mode=fib_mode, fib_scale=fib_scale, elliott=elliott)
    use_log_ch = fib_scale == "log" or (fib_scale == "auto" and fibonacci.get("scale_used") == "log")
    channel = compute_channel_lines(candles, use_log=use_log_ch)

    m5, m10, m20, m60 = ma5[-1], ma10[-1], ma20[-1], ma60[-1]
    if all(v is not None for v in (m5, m10, m20)):
        if m5 > m10 > m20 and (m60 is None or m20 > m60):
            ma_signal, ma_bias = "多頭排列", "bullish"
        elif m5 < m10 < m20 and (m60 is None or m20 < m60):
            ma_signal, ma_bias = "空頭排列", "bearish"
        elif closes[-1] > m20:
            ma_signal, ma_bias = "站上20均線 (偏多)", "bullish"
        else:
            ma_signal, ma_bias = "20均線下方 (偏弱)", "bearish"
    elif m5 is not None and m10 is not None:
        ma_signal = "短期均線多頭" if m5 > m10 else "短期均線空頭"
        ma_bias = "bullish" if m5 > m10 else "bearish"
    else:
        ma_signal, ma_bias = "均線形成中", "neutral"

    r14 = rsi14[-1]
    if r14 is None:
        rsi_signal, rsi_bias = "數據不足", "neutral"
    elif r14 >= 70:
        rsi_signal, rsi_bias = "超買區 (留意回檔)", "bearish"
    elif r14 >= 55:
        rsi_signal, rsi_bias = "多方強勢區", "bullish"
    elif r14 <= 30:
        rsi_signal, rsi_bias = "超賣區 (留意反彈)", "bullish"
    elif r14 <= 45:
        rsi_signal, rsi_bias = "空方弱勢區", "bearish"
    else:
        rsi_signal, rsi_bias = "中性均衡區", "neutral"

    v_last = volumes[-1] if volumes else 0
    v_avg20 = vol_ma20[-1] or vol_ma5[-1] or (sum(volumes[-5:]) / max(1, len(volumes[-5:])))
    vol_ratio = round(v_last / v_avg20, 2) if v_avg20 else 1.0
    if vol_ratio >= 1.8:
        vol_signal = "明顯放量"
    elif vol_ratio >= 1.2:
        vol_signal = "溫和放量"
    elif vol_ratio <= 0.7:
        vol_signal = "縮量整理"
    else:
        vol_signal = "量能平穩"

    return {
        "ma": {
            "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60, "ma120": ma120,
            "latest": {
                "ma5": m5, "ma10": m10, "ma20": m20, "ma60": m60, "ma120": ma120[-1],
                "signal": ma_signal, "bias": ma_bias,
            },
        },
        "volume": {
            "ma5": vol_ma5, "ma20": vol_ma20,
            "latest": {
                "volume": int(v_last), "ma5": vol_ma5[-1], "ma20": vol_ma20[-1],
                "ratio": vol_ratio, "signal": vol_signal,
            },
        },
        "rsi": {
            "rsi6": rsi6, "rsi14": rsi14,
            "latest": {
                "rsi6": rsi6[-1], "rsi14": r14,
                "signal": rsi_signal, "bias": rsi_bias,
            },
        },
        "macd": macd,
        "channel": channel,
        "fibonacci": fibonacci,
        "elliott_wave": elliott,
    }


def analyze_stock(
    symbol: str,
    timeframe: str = "daily",
    wave_sensitivity: str = "standard",
    fib_mode: str = "swing",
    fib_scale: str = "auto",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch live data and compute all requested technical indicators."""
    raw = fetch_yahoo_chart(symbol, timeframe=timeframe, force_refresh=force_refresh)
    indicators = analyze_candles(
        raw["candles"],
        interval=raw["interval"],
        wave_sensitivity=wave_sensitivity,
        fib_mode=fib_mode,
        fib_scale=fib_scale,
    )
    indicators["short_selling"] = fetch_short_selling(
        raw["symbol"],
        current_price=raw["price"],
        day_volume=raw["day_volume"],
    )
    raw["indicators"] = indicators
    return raw
