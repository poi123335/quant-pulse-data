"""
Official Multi-Market Short Selling Data Engine.

Supports:
1. Hong Kong Stocks (*.HK) via HKEX Official Daily Short Selling Turnover Report
   (Main Board Full Day ASHTMAIN.HTM + Morning Session MSHTMAIN.HTM fallback):
   - Short Selling Shares, Short Selling Turnover (HKD), Short Volume Ratio (%),
     Short Average Price (vs. current price to gauge short squeeze / short profit).
2. US Stocks (e.g. NVDA, AAPL, TSLA) via dual official sources:
   - FINRA Reg SHO Daily Short Sale Volume (last 5 trading days: daily short volume,
     total volume, short volume ratio %, 5-day trend sparkline & average).
   - Yahoo Finance defaultKeyStatistics (Exchange Semi-Monthly Short Interest:
     sharesShort, MoM change %, shortPercentOfFloat %, Days to Cover).
3. Taiwan Stocks (*.TW) via TWSE Official Daily Short Sale / Margin Shorting (TWT93U):
   - Margin Short Sale & Balance (融券賣出 / 餘額)
   - Securities Borrowing Short Sale & Balance (借券賣出 / 餘額)
"""

from __future__ import annotations

import datetime
import http.cookiejar
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any
from zoneinfo import ZoneInfo

UA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

# Thread-safe in-memory caches to keep latency near-zero and avoid hammering exchanges
_LOCK = threading.Lock()
_HKEX_CACHE: dict[str, Any] = {"ts": 0.0, "date": "", "session": "", "rows": {}}
_HKEX_TTL = 600.0  # 10 minutes

_FINRA_CACHE: dict[str, Any] = {"ts": 0.0, "dates": [], "by_symbol": {}}
_FINRA_TTL = 1800.0  # 30 minutes

_TWSE_CACHE: dict[str, Any] = {"ts": 0.0, "date": "", "rows": {}}
_TWSE_TTL = 900.0  # 15 minutes

_YAHOO_SHORT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_YAHOO_SHORT_TTL = 1800.0  # 30 minutes

_YAHOO_CRUMB_STATE: dict[str, Any] = {"ts": 0.0, "fail_ts": 0.0, "crumb": None, "opener": None}
_YAHOO_CRUMB_FAIL_TTL = 180.0


def _parse_int(s: str) -> int:
    cleaned = re.sub(r"[^0-9\-]", "", (s or "").strip())
    return int(cleaned) if cleaned and cleaned != "-" else 0


# =============================================================================
# 1. HONG KONG — HKEX Official Daily Short Selling Report
# =============================================================================

def _load_hkex_table() -> dict[str, Any]:
    now = time.time()
    if _HKEX_CACHE["rows"] and (now - _HKEX_CACHE["ts"]) < _HKEX_TTL:
        return _HKEX_CACHE

    urls = [
        ("全日收市", "https://www.hkex.com.hk/eng/stat/smstat/ssturnover/ncms/ASHTMAIN.HTM"),
        ("午市半日", "https://www.hkex.com.hk/eng/stat/smstat/ssturnover/ncms/MSHTMAIN.HTM"),
    ]
    row_re = re.compile(r"^\s*(\d{1,5})\s+(.+?)\s+([\d,]+)\s+([\d,]+)\s*$")
    date_re = re.compile(r"TRADING DATE\s*:\s*([0-9]{1,2}\s+[A-Z]{3}\s+[0-9]{4})", re.IGNORECASE)

    for session_label, url in urls:
        try:
            req = urllib.request.Request(url, headers=UA_HEADERS)
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                txt = resp.read().decode("utf-8", errors="ignore")
        except Exception:
            continue

        m_date = date_re.search(txt)
        trade_date = m_date.group(1) if m_date else ""
        if trade_date:
            try:
                dt = datetime.datetime.strptime(trade_date.title(), "%d %b %Y")
                trade_date = dt.strftime("%Y-%m-%d")
            except Exception:
                pass

        rows: dict[int, dict[str, Any]] = {}
        for line in txt.splitlines():
            m = row_re.match(line)
            if not m:
                continue
            code = int(m.group(1))
            name = m.group(2).strip().lstrip("%*").strip()
            shares = _parse_int(m.group(3))
            turnover = _parse_int(m.group(4))
            rows[code] = {
                "code": code,
                "name": name,
                "short_shares": shares,
                "short_turnover": turnover,
            }

        if rows:
            with _LOCK:
                _HKEX_CACHE["ts"] = now
                _HKEX_CACHE["date"] = trade_date
                _HKEX_CACHE["session"] = session_label
                _HKEX_CACHE["rows"] = rows
            return _HKEX_CACHE

    return _HKEX_CACHE


def _get_hk_short_data(symbol: str, current_price: float, day_volume: int) -> dict[str, Any]:
    code_str = symbol.upper().replace(".HK", "").strip()
    if not code_str.isdigit():
        return {"available": False, "market": "HK", "message": "此代號非港股個股，無港交所沽空紀錄。"}

    code = int(code_str)
    table = _load_hkex_table()
    entry = table["rows"].get(code)
    if not entry:
        return {
            "available": False,
            "market": "HK",
            "source": f"香港交易所 HKEX ({table.get('session') or '主板'})",
            "date": table.get("date") or "",
            "message": f"港交所 {table.get('date') or '最新交易日'} 主板沽空名單中無 {code:04d}.HK 沽空紀錄（可能非指定可沽空證券或當日零沽空）。",
        }

    short_shares = entry["short_shares"]
    short_turnover = entry["short_turnover"]
    avg_short_price = round(short_turnover / short_shares, 3) if short_shares > 0 else None

    short_ratio_pct = None
    if day_volume and day_volume > 0:
        # Cap ratio softly if intraday volume hasn't caught up to full-day HKEX report
        raw_ratio = (short_shares / day_volume) * 100.0
        if raw_ratio <= 100.0:
            short_ratio_pct = round(raw_ratio, 2)

    vs_price_pct = None
    squeeze_note = ""
    if avg_short_price and current_price and avg_short_price > 0:
        vs_price_pct = round(((current_price - avg_short_price) / avg_short_price) * 100.0, 2)
        if vs_price_pct >= 1.0:
            squeeze_note = f"現價高於沽空均價 +{vs_price_pct:.2f}%（當日淡友暫處虧損／留意挾淡倉）"
        elif vs_price_pct <= -1.0:
            squeeze_note = f"現價低於沽空均價 {vs_price_pct:.2f}%（當日淡友佔優）"
        else:
            squeeze_note = "現價貼近當日沽空均價（多空角力區）"

    if short_ratio_pct is None:
        pressure_label, pressure_bias = "有沽空紀錄", "neutral"
    elif short_ratio_pct >= 25.0:
        pressure_label, pressure_bias = "高沽空壓力 (≥25%)", "bearish"
    elif short_ratio_pct >= 15.0:
        pressure_label, pressure_bias = "中等偏高 (15%–25%)", "neutral"
    else:
        pressure_label, pressure_bias = "沽空溫和 (<15%)", "bullish"

    return {
        "available": True,
        "market": "HK",
        "currency": "HKD",
        "source": f"HKEX 官方 ({table['session']})",
        "date": table["date"],
        "short_shares": short_shares,
        "short_turnover": short_turnover,
        "short_ratio_pct": short_ratio_pct,
        "avg_short_price": avg_short_price,
        "vs_price_pct": vs_price_pct,
        "squeeze_note": squeeze_note,
        "pressure_label": pressure_label,
        "pressure_bias": pressure_bias,
        "summary_short": (
            f"沽空 {short_ratio_pct:.1f}%"
            if short_ratio_pct is not None
            else f"沽空 {short_turnover / 1e8:.2f}億"
        ),
    }


# =============================================================================
# 2. US STOCKS — FINRA Daily Short Volume + Yahoo Finance Short Interest
# =============================================================================

def _load_finra_recent(target_days: int = 5) -> dict[str, Any]:
    now = time.time()
    if _FINRA_CACHE["by_symbol"] and (now - _FINRA_CACHE["ts"]) < _FINRA_TTL:
        return _FINRA_CACHE

    try:
        today = datetime.datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:
        today = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=5)).date()
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    found_dates: list[str] = []

    for delta in range(0, 14):
        if len(found_dates) >= target_days:
            break
        d = today - datetime.timedelta(days=delta)
        if d.weekday() >= 5:
            continue
        ymd = d.strftime("%Y%m%d")
        iso = d.strftime("%Y-%m-%d")
        url = f"https://cdn.finra.org/equity/regsho/daily/CNMSshvol{ymd}.txt"
        try:
            req = urllib.request.Request(url, headers=UA_HEADERS)
            with urllib.request.urlopen(req, timeout=7.0) as resp:
                txt = resp.read().decode("utf-8", errors="ignore")
        except Exception:
            continue

        lines = txt.splitlines()
        if len(lines) < 50:
            continue

        found_dates.append(iso)
        for line in lines[1:]:
            parts = line.split("|")
            if len(parts) < 5:
                continue
            sym = parts[1].strip().upper()
            try:
                short_vol = float(parts[2])
                total_vol = float(parts[4])
            except ValueError:
                continue
            if total_vol <= 0:
                continue
            ratio = round((short_vol / total_vol) * 100.0, 2)
            by_symbol.setdefault(sym, []).append(
                {
                    "date": iso,
                    "short_volume": int(round(short_vol)),
                    "total_volume": int(round(total_vol)),
                    "short_ratio_pct": ratio,
                }
            )

    if found_dates:
        # Sort each symbol's history ascending by date (oldest -> newest)
        for sym in by_symbol:
            by_symbol[sym].sort(key=lambda x: x["date"])
        with _LOCK:
            _FINRA_CACHE["ts"] = now
            _FINRA_CACHE["dates"] = sorted(found_dates)
            _FINRA_CACHE["by_symbol"] = by_symbol

    return _FINRA_CACHE


def _get_yahoo_crumb_opener() -> tuple[Any, str | None]:
    now = time.time()
    with _LOCK:
        if _YAHOO_CRUMB_STATE["crumb"] and (now - _YAHOO_CRUMB_STATE["ts"]) < 1800:
            return _YAHOO_CRUMB_STATE["opener"], _YAHOO_CRUMB_STATE["crumb"]
        if not _YAHOO_CRUMB_STATE["crumb"] and (now - _YAHOO_CRUMB_STATE["fail_ts"]) < _YAHOO_CRUMB_FAIL_TTL:
            return _YAHOO_CRUMB_STATE["opener"], None

    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    try:
        opener.open(urllib.request.Request("https://fc.yahoo.com", headers=UA_HEADERS), timeout=5.0)
    except Exception:
        pass

    crumb = None
    for host in ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com"):
        try:
            with opener.open(
                urllib.request.Request(f"{host}/v1/test/getcrumb", headers=UA_HEADERS), timeout=6.0
            ) as resp:
                c = resp.read().decode("utf-8", errors="ignore").strip()
                if c and "<html" not in c.lower():
                    crumb = c
                    break
        except Exception:
            continue

    with _LOCK:
        _YAHOO_CRUMB_STATE["ts"] = now
        _YAHOO_CRUMB_STATE["fail_ts"] = 0.0 if crumb else now
        _YAHOO_CRUMB_STATE["opener"] = opener
        _YAHOO_CRUMB_STATE["crumb"] = crumb
    return opener, crumb


def _get_yahoo_short_interest(symbol: str) -> dict[str, Any]:
    sym = symbol.upper()
    now = time.time()
    cached = _YAHOO_SHORT_CACHE.get(sym)
    if cached and (now - cached[0]) < _YAHOO_SHORT_TTL:
        return cached[1]

    opener, crumb = _get_yahoo_crumb_opener()
    if not crumb:
        return {}

    encoded = urllib.parse.quote(sym, safe="^.-=")
    url = (
        f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{encoded}"
        f"?modules=defaultKeyStatistics&crumb={urllib.parse.quote(crumb)}"
    )
    try:
        with opener.open(urllib.request.Request(url, headers=UA_HEADERS), timeout=7.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        ks = (payload.get("quoteSummary", {}).get("result") or [{}])[0].get(
            "defaultKeyStatistics", {}
        )
        shares_short = (ks.get("sharesShort") or {}).get("raw")
        prior_month = (ks.get("sharesShortPriorMonth") or {}).get("raw")
        short_ratio_days = (ks.get("shortRatio") or {}).get("raw")
        short_pct_float = (ks.get("shortPercentOfFloat") or {}).get("raw")
        date_si = (ks.get("dateShortInterest") or {}).get("fmt")

        mom_pct = None
        if shares_short is not None and prior_month and prior_month > 0:
            mom_pct = round(((shares_short - prior_month) / prior_month) * 100.0, 2)

        out = {
            "shares_short": int(shares_short) if shares_short is not None else None,
            "shares_short_prior_month": int(prior_month) if prior_month is not None else None,
            "mom_change_pct": mom_pct,
            "days_to_cover": round(float(short_ratio_days), 2) if short_ratio_days is not None else None,
            "short_pct_of_float": round(float(short_pct_float) * 100.0, 2) if short_pct_float is not None else None,
            "short_interest_date": date_si or "",
        }
        _YAHOO_SHORT_CACHE[sym] = (now, out)
        return out
    except Exception:
        return {}


def _get_us_short_data(symbol: str) -> dict[str, Any]:
    sym = symbol.upper()
    finra = _load_finra_recent(target_days=5)
    history = finra["by_symbol"].get(sym, [])
    yh = _get_yahoo_short_interest(sym)

    if not history and not yh.get("shares_short"):
        return {
            "available": False,
            "market": "US",
            "message": f"查無 {sym} 的 FINRA 每日沽空或交易所空單統計（指數或加密貨幣不適用）。",
        }

    latest = history[-1] if history else None
    avg_5d_ratio = (
        round(sum(x["short_ratio_pct"] for x in history) / len(history), 2) if history else None
    )

    daily_ratio = latest["short_ratio_pct"] if latest else None
    float_pct = yh.get("short_pct_of_float")

    # Classify short pressure separating true Short Interest (% of Float) from FINRA daily short volume
    # (FINRA daily short volume often sits at 45-58% for liquid mega-caps due to market-maker hedging).
    if float_pct is not None and float_pct >= 10.0:
        pressure_label, pressure_bias = "高空單警戒 (留意挾空)", "bearish"
    elif float_pct is not None and float_pct >= 5.0:
        pressure_label, pressure_bias = "未平倉空單偏高", "neutral"
    elif daily_ratio is not None and daily_ratio >= 55.0:
        pressure_label, pressure_bias = "當日做空成交偏高 (含造市商對沖)", "neutral"
    else:
        pressure_label, pressure_bias = "沽空水位正常", "bullish"

    sources = []
    if latest:
        sources.append("FINRA Reg SHO")
    if yh.get("shares_short") is not None:
        sources.append("交易所空單")

    summary_parts = []
    if daily_ratio is not None:
        summary_parts.append(f"日沽空 {daily_ratio:.1f}%")
    if float_pct is not None:
        summary_parts.append(f"空單 {float_pct:.2f}%")

    return {
        "available": True,
        "market": "US",
        "currency": "USD",
        "source": " + ".join(sources),
        "date": latest["date"] if latest else yh.get("short_interest_date", ""),
        "short_shares": latest["short_volume"] if latest else None,
        "total_finra_volume": latest["total_volume"] if latest else None,
        "short_ratio_pct": daily_ratio,
        "avg_5d_ratio_pct": avg_5d_ratio,
        "history": history,
        "shares_short_interest": yh.get("shares_short"),
        "shares_short_prior_month": yh.get("shares_short_prior_month"),
        "mom_change_pct": yh.get("mom_change_pct"),
        "short_pct_of_float": float_pct,
        "days_to_cover": yh.get("days_to_cover"),
        "short_interest_date": yh.get("short_interest_date", ""),
        "pressure_label": pressure_label,
        "pressure_bias": pressure_bias,
        "summary_short": " · ".join(summary_parts) if summary_parts else "已載入",
    }


# =============================================================================
# 3. TAIWAN STOCKS (*.TW) — TWSE Official Daily Short Sale (TWT93U)
# =============================================================================

def _load_twse_table() -> dict[str, Any]:
    now = time.time()
    if _TWSE_CACHE["rows"] and (now - _TWSE_CACHE["ts"]) < _TWSE_TTL:
        return _TWSE_CACHE

    url = "https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?response=json"
    try:
        req = urllib.request.Request(url, headers=UA_HEADERS)
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if data.get("stat") != "OK":
            return _TWSE_CACHE

        raw_date = str(data.get("date") or "")
        iso_date = (
            f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
            if len(raw_date) == 8
            else raw_date
        )
        rows: dict[str, dict[str, Any]] = {}
        for r in data.get("data", []):
            if not r or len(r) < 13:
                continue
            code = r[0].strip()
            rows[code] = {
                "name": r[1].strip(),
                "margin_short_sell": _parse_int(r[3]),
                "margin_short_cover": _parse_int(r[4]),
                "margin_short_balance": _parse_int(r[6]),
                "sbl_short_sell": _parse_int(r[9]),
                "sbl_short_return": _parse_int(r[10]),
                "sbl_short_balance": _parse_int(r[12]),
            }
        if rows:
            with _LOCK:
                _TWSE_CACHE["ts"] = now
                _TWSE_CACHE["date"] = iso_date
                _TWSE_CACHE["rows"] = rows
    except Exception:
        pass
    return _TWSE_CACHE


def _get_tw_short_data(symbol: str, day_volume: int) -> dict[str, Any]:
    code = symbol.upper().replace(".TW", "").strip()
    table = _load_twse_table()
    entry = table["rows"].get(code)
    if not entry:
        return {
            "available": False,
            "market": "TW",
            "message": f"台灣證交所最新信用交易統計中查無 {symbol} 放空數據。",
        }

    total_short_sell = entry["margin_short_sell"] + entry["sbl_short_sell"]
    total_short_balance = entry["margin_short_balance"] + entry["sbl_short_balance"]
    short_ratio_pct = None
    if day_volume and day_volume > 0:
        raw_ratio = (total_short_sell / day_volume) * 100.0
        # Sanity guard against partial intraday or mismatched-date denominator
        if 0.0 <= raw_ratio <= 100.0:
            short_ratio_pct = round(raw_ratio, 2)

    if short_ratio_pct is not None and short_ratio_pct >= 15.0:
        pressure_label, pressure_bias = "放空偏高", "bearish"
    elif short_ratio_pct is not None and short_ratio_pct >= 6.0:
        pressure_label, pressure_bias = "放空中性", "neutral"
    else:
        pressure_label, pressure_bias = "放空溫和", "bullish"

    return {
        "available": True,
        "market": "TW",
        "currency": "TWD",
        "source": "台灣證交所 TWSE",
        "date": table["date"],
        "short_shares": total_short_sell,
        "short_ratio_pct": short_ratio_pct,
        "margin_short_sell": entry["margin_short_sell"],
        "margin_short_balance": entry["margin_short_balance"],
        "sbl_short_sell": entry["sbl_short_sell"],
        "sbl_short_balance": entry["sbl_short_balance"],
        "total_short_balance": total_short_balance,
        "pressure_label": pressure_label,
        "pressure_bias": pressure_bias,
        "summary_short": (
            f"放空 {short_ratio_pct:.2f}%"
            if short_ratio_pct is not None
            else f"餘額 {total_short_balance / 1e6:.2f}M"
        ),
    }


# =============================================================================
# UNIFIED PUBLIC ENTRYPOINT
# =============================================================================

def fetch_short_selling(symbol: str, current_price: float = 0.0, day_volume: int = 0) -> dict[str, Any]:
    """Fetch official short-selling metrics for HK, US, or TW stocks safely without raising."""
    sym = symbol.strip().upper()
    try:
        if sym.startswith("^") or sym.endswith("-USD"):
            return {
                "available": False,
                "market": "OTHER",
                "message": "指數或加密貨幣不適用股票市場沽空報告。",
            }
        if sym.endswith(".HK"):
            return _get_hk_short_data(sym, current_price=current_price, day_volume=day_volume)
        if sym.endswith(".TW"):
            return _get_tw_short_data(sym, day_volume=day_volume)
        # Default: US equities (symbols without foreign exchange suffix)
        if "." not in sym:
            return _get_us_short_data(sym)
        return {
            "available": False,
            "market": "OTHER",
            "message": f"目前支援港股 (.HK)、美股與台股 (.TW) 官方沽空數據，暫未涵蓋 {sym} 所屬交易所。",
        }
    except Exception as e:
        return {
            "available": False,
            "market": "OTHER",
            "message": f"暫時無法取得沽空數據 ({e})。",
        }
