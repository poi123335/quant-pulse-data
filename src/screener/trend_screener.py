"""Stage 2 Quantitative Stock Screener (v3):
- Market Cap: 10億 - 100,000億 (1e9 - 1e13)
- Trend Alignment: Close > MA50, MA50 > MA150, MA150 > MA200
- Liquidity Filter: 20-day average daily turnover threshold by market (US / HK)
- S4 Multi-Factor Composite Score (-1.0 to +1.0: Trend 30% + Momentum 25% + Mean Reversion 25% + Volatility 20%)
- S5 Oversold Mean-Reversion Dip Radar (RSI14 < 32 & Close <= BB_Lower; Watch: RSI14 < 38 & BB %B <= 0.15)
- Exports daily candidate list (CSV + JSON + SQLite)
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import load_settings, load_watchlist, resolve_path
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger

LOG = get_logger("screener.trend")


def compute_multifactor_and_dip(df: pd.DataFrame) -> dict[str, Any]:
    """Computes S4 4-dimension continuous composite score and S5 oversold mean-reversion metrics."""
    c = df["close"].astype(float)
    h = df["high"].astype(float)
    l = df["low"].astype(float)

    ema8 = c.ewm(span=8, adjust=False).mean()
    ema21 = c.ewm(span=21, adjust=False).mean()
    ema55 = c.ewm(span=55, adjust=False).mean()
    ma20 = c.rolling(20).mean()
    ma50 = c.rolling(50).mean()

    # RSI(14)
    delta = c.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi14_s = 100.0 - (100.0 / (1.0 + rs))

    # Bollinger Bands (20, 2)
    bb_std = c.rolling(20).std()
    bb_mid_s = ma20
    bb_upper_s = bb_mid_s + 2.0 * bb_std
    bb_lower_s = bb_mid_s - 2.0 * bb_std
    bb_pctb_s = (c - bb_lower_s) / (bb_upper_s - bb_lower_s).replace(0, np.nan)

    # ADX(14)
    prev_c = c.shift(1)
    tr = pd.concat([(h - l), (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    up_move = h.diff()
    down_move = -l.diff()
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index)
    tr_s = tr.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    plus_di = 100.0 * plus_dm.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean() / tr_s.replace(0, np.nan)
    minus_di = 100.0 * minus_dm.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean() / tr_s.replace(0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    adx14_s = dx.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()

    # Returns, HV20/HV60, Z-score(50)
    ret_21d = float(c.pct_change(21).iloc[-1]) if len(c) > 21 and pd.notna(c.pct_change(21).iloc[-1]) else 0.0
    ret_63d = float(c.pct_change(63).iloc[-1]) if len(c) > 63 and pd.notna(c.pct_change(63).iloc[-1]) else 0.0
    ret_126d = float(c.pct_change(126).iloc[-1]) if len(c) > 126 and pd.notna(c.pct_change(126).iloc[-1]) else 0.0
    daily_ret = c.pct_change()
    hv20_v = float(daily_ret.rolling(20).std().iloc[-1] * math.sqrt(252.0)) if len(c) > 21 else 0.30
    hv60_v = float(daily_ret.rolling(60).std().iloc[-1] * math.sqrt(252.0)) if len(c) > 61 else 0.30
    if not np.isfinite(hv20_v):
        hv20_v = 0.30
    if not np.isfinite(hv60_v) or hv60_v <= 1e-6:
        hv60_v = 0.30

    std50 = c.rolling(50).std().iloc[-1]
    z50 = float((c.iloc[-1] - ma50.iloc[-1]) / std50) if pd.notna(std50) and std50 > 1e-6 else 0.0

    close_last = float(c.iloc[-1])
    e8, e21, e55 = float(ema8.iloc[-1]), float(ema21.iloc[-1]), float(ema55.iloc[-1])
    adx_last = float(adx14_s.iloc[-1]) if pd.notna(adx14_s.iloc[-1]) else 20.0
    rsi_last = float(rsi14_s.iloc[-1]) if pd.notna(rsi14_s.iloc[-1]) else 50.0
    bb_low_last = float(bb_lower_s.iloc[-1]) if pd.notna(bb_lower_s.iloc[-1]) else close_last
    bb_mid_last = float(bb_mid_s.iloc[-1]) if pd.notna(bb_mid_s.iloc[-1]) else close_last
    bb_pctb_last = float(bb_pctb_s.iloc[-1]) if pd.notna(bb_pctb_s.iloc[-1]) else 0.5

    # S4 4-Dimension Continuous Scores
    if e8 > e21 > e55:
        mf_trend = float(np.clip(adx_last / 40.0, 0.3, 1.0))
    elif e8 < e21 < e55:
        mf_trend = -float(np.clip(adx_last / 40.0, 0.3, 1.0))
    else:
        mf_trend = 0.0

    mom_raw = 0.4 * ret_21d + 0.3 * ret_63d + 0.3 * ret_126d
    mf_mom = float(np.clip(mom_raw / 0.15, -1.0, 1.0))

    if z50 < -1.5 and rsi_last < 35.0:
        mf_mr = 1.0
    elif z50 > 2.0 and rsi_last > 75.0:
        mf_mr = -1.0
    else:
        mf_mr = 0.0

    vol_ratio = hv20_v / hv60_v
    if vol_ratio < 0.85:
        mf_vol = 0.5
    elif vol_ratio > 1.35:
        mf_vol = -0.5
    else:
        mf_vol = 0.0

    mf_score = 0.30 * mf_trend + 0.25 * mf_mom + 0.25 * mf_mr + 0.20 * mf_vol

    # S5 Oversold Mean-Reversion Dip Radar
    if rsi_last < 32.0 and close_last <= bb_low_last:
        dip_signal = "OVERSOLD_BUY"
    elif rsi_last < 38.0 and bb_pctb_last <= 0.15:
        dip_signal = "DIP_WATCH"
    else:
        dip_signal = "NONE"

    return {
        "mf_score": round(mf_score, 3),
        "mf_trend": round(mf_trend, 3),
        "mf_mom": round(mf_mom, 3),
        "mf_mr": round(mf_mr, 3),
        "mf_vol": round(mf_vol, 3),
        "rsi14": round(rsi_last, 1),
        "adx14": round(adx_last, 1),
        "bb_lower": round(bb_low_last, 2),
        "bb_mid": round(bb_mid_last, 2),
        "bb_pctb": round(bb_pctb_last, 2),
        "zscore50": round(z50, 2),
        "hv20": round(hv20_v * 100.0, 1),
        "hv60": round(hv60_v * 100.0, 1),
        "dip_signal": dip_signal,
    }


def evaluate_symbol(
    symbol: str,
    market: str,
    name: str,
    ohlcv: pd.DataFrame,
    fundamental: dict[str, Any] | None,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    ma_short = int(cfg.get("ma_short", 50))
    ma_mid = int(cfg.get("ma_mid", 150))
    ma_long = int(cfg.get("ma_long", 200))
    mc_min = float(cfg.get("market_cap_min", 1e9))
    mc_max = float(cfg.get("market_cap_max", 1e13))

    liq_cfg = cfg.get("liquidity_filter", {})
    turnover_window = int(liq_cfg.get("avg_turnover_window_days", 20))
    min_turnover = float(
        liq_cfg.get("min_avg_daily_turnover_hkd", 50_000_000)
        if market.upper() == "HK"
        else liq_cfg.get("min_avg_daily_turnover_usd", 20_000_000)
    )

    fail_reasons: list[str] = []
    if ohlcv.empty or len(ohlcv) < ma_long:
        return {
            "symbol": symbol,
            "market": market.upper(),
            "name": name,
            "as_of_trade_date": None,
            "close": None,
            "ma50": None,
            "ma150": None,
            "ma200": None,
            "market_cap": fundamental.get("market_cap") if fundamental else None,
            "avg_turnover_20d": None,
            "pct_above_ma50": None,
            "pct_from_52w_high": None,
            "passed": False,
            "fail_reasons": [f"insufficient_history ({len(ohlcv)} < {ma_long} bars)"],
        }

    df = ohlcv.sort_values("trade_date").copy()
    df["ma50"] = df["close"].rolling(ma_short).mean()
    df["ma150"] = df["close"].rolling(ma_mid).mean()
    df["ma200"] = df["close"].rolling(ma_long).mean()
    df["turnover_calc"] = np.where(
        df["turnover"].fillna(0) > 0, df["turnover"], df["close"] * df["volume"]
    )
    df["avg_turnover_20d"] = df["turnover_calc"].rolling(turnover_window).mean()

    latest = df.iloc[-1]
    close = float(latest["close"])
    ma50 = float(latest["ma50"])
    ma150 = float(latest["ma150"])
    ma200 = float(latest["ma200"])
    avg_turnover_20d = float(latest["avg_turnover_20d"]) if pd.notna(latest["avg_turnover_20d"]) else 0.0

    high_52w = float(df["high"].tail(252).max())
    low_52w = float(df["low"].tail(252).min())
    pct_above_ma50 = round(((close - ma50) / ma50) * 100.0, 2) if ma50 > 0 else None
    pct_from_52w_high = round(((close - high_52w) / high_52w) * 100.0, 2) if high_52w > 0 else None
    pct_above_52w_low = round(((close - low_52w) / low_52w) * 100.0, 2) if low_52w > 0 else None

    market_cap = None
    if fundamental and fundamental.get("market_cap") is not None and pd.notna(fundamental.get("market_cap")):
        market_cap = float(fundamental["market_cap"])

    # Rule 1: Market Cap 10億 - 100,000億
    if market_cap is None:
        fail_reasons.append("missing_market_cap")
    elif not (mc_min <= market_cap <= mc_max):
        fail_reasons.append(f"market_cap_out_of_range ({market_cap:,.0f} not in [{mc_min:,.0f}, {mc_max:,.0f}])")

    # Rule 2: Close > MA50
    if cfg.get("require_close_gt_ma50", True) and not (close > ma50):
        fail_reasons.append(f"close<=ma50 ({close:.2f}<={ma50:.2f})")

    # Rule 3: MA50 > MA150
    if cfg.get("require_ma50_gt_ma150", True) and not (ma50 > ma150):
        fail_reasons.append(f"ma50<=ma150 ({ma50:.2f}<={ma150:.2f})")

    # Rule 4: MA150 > MA200
    if cfg.get("require_ma150_gt_ma200", True) and not (ma150 > ma200):
        fail_reasons.append(f"ma150<=ma200 ({ma150:.2f}<={ma200:.2f})")

    # Optional Rule: MA200 rising over last 20 sessions
    if cfg.get("require_ma200_uptrend", False) and len(df) >= ma_long + 20:
        ma200_prev = float(df["ma200"].iloc[-21])
        if not (ma200 > ma200_prev):
            fail_reasons.append(f"ma200_not_rising ({ma200:.2f}<={ma200_prev:.2f})")

    # Rule 5: 52-week High / Low proximity filters (Minervini Trend Template)
    if cfg.get("require_near_52w_high", True) and pct_from_52w_high is not None:
        max_below = float(cfg.get("max_pct_below_52w_high", 25.0))
        if pct_from_52w_high < -max_below:
            fail_reasons.append(f"far_from_52w_high ({pct_from_52w_high:.2f}% < -{max_below:.1f}%)")

    if cfg.get("require_above_52w_low", False) and pct_above_52w_low is not None:
        min_above = float(cfg.get("min_pct_above_52w_low", 25.0))
        if pct_above_52w_low < min_above:
            fail_reasons.append(f"too_close_to_52w_low (+{pct_above_52w_low:.2f}% < +{min_above:.1f}%)")

    # Rule 6: Liquidity / Turnover filter
    if avg_turnover_20d < min_turnover:
        fail_reasons.append(
            f"low_turnover ({avg_turnover_20d:,.0f} < {min_turnover:,.0f})"
        )

    mf_dip = compute_multifactor_and_dip(df)

    return {
        "symbol": symbol,
        "market": market.upper(),
        "name": name,
        "as_of_trade_date": pd.to_datetime(latest["trade_date"]).strftime("%Y-%m-%d"),
        "close": round(close, 4),
        "ma50": round(ma50, 4),
        "ma150": round(ma150, 4),
        "ma200": round(ma200, 4),
        "market_cap": market_cap,
        "market_cap_yi": round(market_cap / 1e8, 2) if market_cap else None,
        "avg_turnover_20d": round(avg_turnover_20d, 2),
        "pct_above_ma50": pct_above_ma50,
        "pct_from_52w_high": pct_from_52w_high,
        "pct_above_52w_low": pct_above_52w_low,
        "pe_ttm": fundamental.get("pe_ttm") if fundamental else None,
        "roe": fundamental.get("roe") if fundamental else None,
        "revenue_growth": fundamental.get("revenue_growth") if fundamental else None,
        **mf_dip,
        "passed": len(fail_reasons) == 0,
        "fail_reasons": fail_reasons,
    }


def run_screening(
    settings: dict[str, Any],
    universe_mode: str = "watchlist",
    watchlist_path: str | Path | None = None,
    markets: list[str] | None = None,
    run_date: str | None = None,
) -> dict[str, Any]:
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")
    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )
    screening_dir = resolve_path(settings, "screening_dir")
    screening_dir.mkdir(parents=True, exist_ok=True)

    funda_df = storage.get_latest_fundamentals()
    funda_map = {row["symbol"]: row.to_dict() for _, row in funda_df.iterrows()} if not funda_df.empty else {}

    watchlist_items = load_watchlist(settings, watchlist_path=watchlist_path, markets=markets)
    watchlist_map = {w["symbol"]: w for w in watchlist_items}

    if universe_mode == "full_db":
        symbols = storage.list_symbols()
        targets = []
        allowed = {m.upper() for m in markets} if markets else None
        for sym in symbols:
            meta = watchlist_map.get(sym, {})
            mkt = meta.get("market") or ("HK" if sym.endswith(".HK") else "US")
            if allowed and mkt.upper() not in allowed:
                continue
            targets.append({"symbol": sym, "market": mkt, "name": meta.get("name", sym)})
    else:
        targets = watchlist_items

    results: list[dict[str, Any]] = []
    for item in targets:
        sym = item["symbol"]
        mkt = item["market"]
        name = item.get("name", sym)
        try:
            ohlcv = storage.get_ohlcv(sym)
            res = evaluate_symbol(
                symbol=sym,
                market=mkt,
                name=name,
                ohlcv=ohlcv,
                fundamental=funda_map.get(sym),
                cfg=settings["screening"],
            )
            results.append(res)
        except Exception as exc:
            LOG.error("Screening failed for %s: %s", sym, exc)
            results.append(
                {
                    "symbol": sym,
                    "market": mkt.upper(),
                    "name": name,
                    "as_of_trade_date": None,
                    "close": None,
                    "ma50": None,
                    "ma150": None,
                    "ma200": None,
                    "market_cap": None,
                    "market_cap_yi": None,
                    "avg_turnover_20d": None,
                    "pct_above_ma50": None,
                    "pct_from_52w_high": None,
                    "passed": False,
                    "fail_reasons": [f"screening_error: {exc}"],
                }
            )

    storage.save_screening_results(date_str, results)

    candidates = [r for r in results if r["passed"]]
    # Rank candidates by S4 4-Dimension Multi-Factor Composite Score (primary), then 52w high proximity
    candidates.sort(
        key=lambda x: (
            x.get("mf_score") if x.get("mf_score") is not None else -999.0,
            x["pct_from_52w_high"] if x["pct_from_52w_high"] is not None else -999.0,
        ),
        reverse=True,
    )

    oversold_radar = [
        r for r in results if r.get("dip_signal") in ("OVERSOLD_BUY", "DIP_WATCH")
    ]
    oversold_radar.sort(
        key=lambda x: (
            0 if x.get("dip_signal") == "OVERSOLD_BUY" else 1,
            x.get("rsi14") if x.get("rsi14") is not None else 999.0,
        )
    )

    top_mf_leaders = sorted(
        [r for r in results if r.get("mf_score") is not None],
        key=lambda x: x["mf_score"],
        reverse=True,
    )[:10]

    cand_csv = screening_dir / f"candidates_{date_str}.csv"
    full_csv = screening_dir / f"screening_full_{date_str}.csv"
    cand_json = screening_dir / f"candidates_{date_str}.json"

    full_df = pd.DataFrame(results)
    if not full_df.empty:
        full_df_out = full_df.copy()
        full_df_out["fail_reasons"] = full_df_out["fail_reasons"].apply(lambda v: "; ".join(v))
        atomic_write_csv(full_df_out, full_csv, index=False, encoding="utf-8-sig")

    cand_df = pd.DataFrame(candidates)
    if not cand_df.empty:
        cand_df_out = cand_df.drop(columns=["fail_reasons"], errors="ignore")
        atomic_write_csv(cand_df_out, cand_csv, index=False, encoding="utf-8-sig")
    else:
        atomic_write_csv(
            pd.DataFrame(
                columns=[
                    "symbol", "market", "name", "as_of_trade_date", "close",
                    "ma50", "ma150", "ma200", "market_cap_yi", "avg_turnover_20d",
                    "pct_above_ma50", "pct_from_52w_high",
                ]
            ),
            cand_csv,
            index=False,
            encoding="utf-8-sig",
        )

    summary = {
        "run_date": date_str,
        "universe_mode": universe_mode,
        "total_scanned": len(results),
        "total_passed": len(candidates),
        "total_oversold_radar": len(oversold_radar),
        "candidates_csv": str(cand_csv),
        "candidates_json": str(cand_json),
        "full_csv": str(full_csv),
        "candidates": candidates,
        "oversold_radar": oversold_radar,
        "top_mf_leaders": top_mf_leaders,
    }
    atomic_write_json(cand_json, summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 2: Quantitative Trend + Market Cap + Liquidity Screener.")
    parser.add_argument("--config", default=None, help="Path to settings.json")
    parser.add_argument("--watchlist", default=None, help="Path to watchlist CSV")
    parser.add_argument(
        "--universe",
        choices=["watchlist", "full_db"],
        default="watchlist",
        help="Scan watchlist or all symbols in local SQLite DB",
    )
    parser.add_argument("--markets", nargs="*", default=None, help="Filter markets, e.g. US HK")
    parser.add_argument("--date", default=None, help="Override run date YYYY-MM-DD")
    args = parser.parse_args()

    settings = load_settings(args.config)
    summary = run_screening(
        settings=settings,
        universe_mode=args.universe,
        watchlist_path=args.watchlist,
        markets=args.markets,
        run_date=args.date,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
