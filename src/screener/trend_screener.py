"""Stage 2 Institutional Cross-Sectional Factor Screener (v4):
Replaces lagging retail binary MA cutoffs (`Close > MA50 > MA150 > MA200`) with a 4-Pillar
Cross-Sectional Winsorized Z-Score Factor Model gated by the live Macro & Volatility Regime:

1. Idiosyncratic / Residual Momentum (35%):
   - OLS Beta-stripped residuals vs market benchmark (`SPY` for US, `2800.HK` for HK)
   - Skip-Month (12-1M & 6-1M) volatility-scaled Information Ratio (Blitz, Huij & Martens 2011)
2. Quality-at-a-Reasonable-Price / QARP (25%):
   - ROE, Gross/Operating Margin, Revenue Growth + Earnings Yield valuation anchor (penalizes bubble PEs)
3. Structural Trend & Tactical Pullback Timing (25%):
   - Rewards uptrends pulling back cleanly near support (`-2%` to `+7%` vs MA50); BANS overextended blow-offs (`>+16%` vs MA50 or `RSI > 74`)
4. Yang-Zhang Volatility Contraction & Liquidity Microstructure (15%):
   - Yang-Zhang OHLC vol contraction (`YZ20 / YZ60`) + institutional dollar-turnover depth

Also backtests each stock's historical 10-day forward Dip Bounce Win-Rate (`dip_winrate_10d`) and enforces
a mandatory 5-day Pre-Earnings Embargo.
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
from src.regime.macro_regime import evaluate_live_macro_regime, yang_zhang_vol_series
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger

LOG = get_logger("screener.v4_factor")


def _winsorized_zscore(vals: pd.Series, lower_q: float = 0.05, upper_q: float = 0.95) -> pd.Series:
    """Cross-sectional outlier-robust winsorized Z-score."""
    s = pd.to_numeric(vals, errors="coerce")
    valid = s.dropna()
    if len(valid) < 4:
        return pd.Series(0.0, index=vals.index)
    lo = float(valid.quantile(lower_q))
    hi = float(valid.quantile(upper_q))
    clipped = s.clip(lower=lo, upper=hi).fillna(float(valid.median()))
    std = float(clipped.std())
    if std <= 1e-8:
        return pd.Series(0.0, index=vals.index)
    return (clipped - float(clipped.mean())) / std


def compute_residual_momentum(
    stock_df: pd.DataFrame,
    bench_ret: pd.Series,
) -> dict[str, float]:
    """Computes market-neutral OLS Beta, Skip-Month (12-1M & 6-1M) Residual Information Ratio,
    and 6-month excess return vs benchmark.
    """
    w = stock_df.sort_values("trade_date").copy()
    w["td"] = pd.to_datetime(w["trade_date"]).dt.strftime("%Y-%m-%d")
    w = w.drop_duplicates("td", keep="last").set_index("td")
    c = w["close"].astype(float)
    s_ret = np.log(c / c.shift(1)).dropna()

    # 6M raw return vs benchmark 6M return
    ret_6m = float(c.iloc[-1] / c.iloc[-127] - 1.0) if len(c) >= 127 else float(c.iloc[-1] / c.iloc[0] - 1.0)

    aligned = pd.DataFrame({"s": s_ret, "m": bench_ret}).dropna().tail(252)
    if len(aligned) < 80:
        vol = float(s_ret.tail(126).std() * math.sqrt(252.0)) if len(s_ret) > 20 else 0.30
        raw_ir = ret_6m / max(vol, 0.10)
        return {
            "beta_1y": 1.0,
            "res_mom_ir": round(raw_ir, 3),
            "rs_excess_6m_pct": round(ret_6m * 100.0, 2),
            "idio_vol_pct": round(vol * 100.0, 1),
        }

    m_var = float(aligned["m"].var())
    if m_var > 1e-10:
        cov = float(aligned["s"].cov(aligned["m"]))
        beta = float(np.clip(cov / m_var, 0.15, 2.60))
    else:
        beta = 1.0

    eps = aligned["s"] - beta * aligned["m"]
    idio_daily_std = float(eps.std())
    idio_vol = max(idio_daily_std * math.sqrt(252.0), 0.08)

    # Skip most recent 21 trading days (1-month short-term reversal filter)
    if len(eps) >= 230:
        eps_12_1 = eps.iloc[:-21]
        ir_12_1 = float(eps_12_1.sum() / (max(idio_daily_std, 1e-5) * math.sqrt(len(eps_12_1))))
    else:
        eps_sub = eps.iloc[:-15] if len(eps) > 45 else eps
        ir_12_1 = float(eps_sub.sum() / (max(idio_daily_std, 1e-5) * math.sqrt(max(1, len(eps_sub)))))

    if len(eps) >= 126:
        eps_6_1 = eps.iloc[-126:-21]
        ir_6_1 = float(eps_6_1.sum() / (max(idio_daily_std, 1e-5) * math.sqrt(max(1, len(eps_6_1)))))
    else:
        ir_6_1 = ir_12_1

    eps_3_0 = eps.tail(63)
    ir_3_0 = float(eps_3_0.sum() / (max(idio_daily_std, 1e-5) * math.sqrt(max(1, len(eps_3_0)))))

    res_mom_ir = 0.45 * ir_12_1 + 0.35 * ir_6_1 + 0.20 * ir_3_0
    bench_6m = float(np.exp(aligned["m"].tail(126).sum()) - 1.0) if len(aligned) >= 126 else 0.0
    rs_excess_6m = (ret_6m - bench_6m) * 100.0

    return {
        "beta_1y": round(beta, 2),
        "res_mom_ir": round(res_mom_ir, 4),
        "rs_excess_6m_pct": round(rs_excess_6m, 2),
        "idio_vol_pct": round(idio_vol * 100.0, 1),
    }


def compute_technical_and_dip_backtest(df: pd.DataFrame) -> dict[str, Any]:
    """Computes Yang-Zhang OHLC volatility, RSI14, Bollinger %B, ADX14, Pullback Structure Score,
    and historical 2-year 10-day forward bounce win-rate for Oversold Uptrend Dips.
    """
    c = df["close"].astype(float).reset_index(drop=True)
    h = df["high"].astype(float).reset_index(drop=True)
    l = df["low"].astype(float).reset_index(drop=True)

    ema21 = c.ewm(span=21, adjust=False).mean()
    ma20 = c.rolling(20).mean()
    ma50 = c.rolling(50).mean()
    ma150 = c.rolling(150).mean()
    ma200 = c.rolling(200).mean()

    # RSI(14)
    delta = c.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi14_s = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)

    # Bollinger Bands (20, 2)
    bb_std = c.rolling(20).std()
    bb_upper_s = ma20 + 2.0 * bb_std
    bb_lower_s = ma20 - 2.0 * bb_std
    bb_pctb_s = ((c - bb_lower_s) / (bb_upper_s - bb_lower_s).replace(0, np.nan)).fillna(0.5)

    # ADX(14)
    prev_c = c.shift(1)
    tr = pd.concat([(h - l), (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    up_move = h.diff()
    down_move = -l.diff()
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0))
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0))
    tr_s = tr.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    plus_di = 100.0 * plus_dm.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean() / tr_s.replace(0, np.nan)
    minus_di = 100.0 * minus_dm.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean() / tr_s.replace(0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    adx14_s = dx.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()

    # Yang-Zhang OHLC Volatility (20d & 60d)
    yz20_s = yang_zhang_vol_series(df, 20)
    yz60_s = yang_zhang_vol_series(df, 60)
    yz20_v = float(yz20_s.iloc[-1]) if not yz20_s.dropna().empty else 0.28
    yz60_v = float(yz60_s.iloc[-1]) if not yz60_s.dropna().empty else 0.28
    if not np.isfinite(yz20_v) or yz20_v <= 0.01:
        yz20_v = 0.28
    if not np.isfinite(yz60_v) or yz60_v <= 0.01:
        yz60_v = yz20_v

    std50 = float(c.rolling(50).std().iloc[-1]) if len(c) >= 50 else 1.0
    z50 = float((c.iloc[-1] - ma50.iloc[-1]) / std50) if std50 > 1e-6 and pd.notna(ma50.iloc[-1]) else 0.0

    close_last = float(c.iloc[-1])
    m50_last = float(ma50.iloc[-1])
    m150_last = float(ma150.iloc[-1])
    m200_last = float(ma200.iloc[-1])
    e21_last = float(ema21.iloc[-1])
    rsi_last = float(rsi14_s.iloc[-1])
    adx_last = float(adx14_s.iloc[-1]) if pd.notna(adx14_s.iloc[-1]) else 20.0
    bb_low_last = float(bb_lower_s.iloc[-1]) if pd.notna(bb_lower_s.iloc[-1]) else close_last
    bb_mid_last = float(ma20.iloc[-1]) if pd.notna(ma20.iloc[-1]) else close_last
    bb_pctb_last = float(bb_pctb_s.iloc[-1])

    p50 = ((close_last - m50_last) / m50_last) * 100.0 if m50_last > 0 else 0.0
    p200 = ((close_last - m200_last) / m200_last) * 100.0 if m200_last > 0 else 0.0
    m200_rising = len(ma200.dropna()) > 21 and float(ma200.iloc[-1]) > float(ma200.iloc[-21])

    # Pillar 3 Raw: Structural Uptrend + Pullback Timing (penalizing blow-off top chasing!)
    struct_score = 0.0
    if close_last >= m200_last:
        struct_score += 0.50
    elif close_last >= m200_last * 0.97:
        struct_score += 0.10
    else:
        struct_score -= 0.75

    if m200_rising:
        struct_score += 0.35
    if m50_last > m200_last:
        struct_score += 0.35

    # Tactical entry bell-curve around MA50 / EMA21
    if -2.0 <= p50 <= 6.5 and 38.0 <= rsi_last <= 65.0:
        struct_score += 0.75  # Institutional pullback / base sweet spot
    elif 6.5 < p50 <= 12.0 and rsi_last <= 70.0:
        struct_score += 0.30  # Healthy trend continuation
    elif p50 > 16.0 or rsi_last > 74.0:
        struct_score -= 1.25  # Overextended blow-off penalty (BAN chasing!)
    elif -6.0 <= p50 < -2.0 and close_last > m200_last and 30.0 <= rsi_last <= 46.0:
        struct_score += 0.45  # Constructive mean-reversion pullback to rising 200d trend

    # Historical 2-Year (504d) Empirical Dip Bounce Backtest (10-day forward return when RSI14 < 38 & BB %B <= 0.20)
    tail_n = min(len(c) - 11, 520)
    dip_rets: list[float] = []
    if tail_n > 60:
        start_k = len(c) - 10 - tail_n
        for k in range(max(50, start_k), len(c) - 10):
            if float(rsi14_s.iloc[k]) < 38.0 and float(bb_pctb_s.iloc[k]) <= 0.20:
                fwd10 = (float(c.iloc[k + 10]) / float(c.iloc[k])) - 1.0
                dip_rets.append(fwd10)

    dip_samples = len(dip_rets)
    dip_winrate = round((sum(1 for r in dip_rets if r > 0) / dip_samples) * 100.0, 1) if dip_samples >= 3 else 55.0

    # Institutional S5 Dip Radar: ONLY trigger OVERSOLD_BUY when secular trend isn't broken OR historical bounce edge >= 60%
    if rsi_last < 33.0 and bb_pctb_last <= 0.08 and close_last >= m200_last * 0.90 and dip_winrate >= 55.0:
        dip_signal = "OVERSOLD_BUY"
    elif rsi_last < 38.0 and bb_pctb_last <= 0.16 and close_last >= m200_last * 0.85:
        dip_signal = "DIP_WATCH"
    else:
        dip_signal = "NONE"

    return {
        "ema21": round(e21_last, 4),
        "ma200_rising": bool(m200_rising),
        "pct_above_ma200": round(p200, 2),
        "struct_raw": round(struct_score, 4),
        "vol_contraction_ratio": round(yz20_v / max(yz60_v, 0.05), 3),
        "rsi14": round(rsi_last, 1),
        "adx14": round(adx_last, 1),
        "bb_lower": round(bb_low_last, 2),
        "bb_mid": round(bb_mid_last, 2),
        "bb_pctb": round(bb_pctb_last, 2),
        "zscore50": round(z50, 2),
        "hv20": round(yz20_v * 100.0, 1),  # Upgraded to Yang-Zhang 20d OHLC Vol (%)
        "hv60": round(yz60_v * 100.0, 1),  # Upgraded to Yang-Zhang 60d OHLC Vol (%)
        "dip_signal": dip_signal,
        "dip_winrate_10d": dip_winrate,
        "dip_samples": dip_samples,
    }


def compute_qarp_raw(fundamental: dict[str, Any] | None) -> float:
    """Computes raw Quality-at-a-Reasonable-Price (QARP) composite before cross-sectional Z-scoring."""
    if not fundamental:
        return 0.0

    roe = fundamental.get("roe")
    gm = fundamental.get("gross_margin")
    rg = fundamental.get("revenue_growth")
    pe = fundamental.get("pe_ttm")
    fpe = fundamental.get("forward_pe")

    op_margin = None
    raw_js = fundamental.get("raw_json")
    if isinstance(raw_js, str) and raw_js.startswith("{"):
        try:
            parsed = json.loads(raw_js)
            op_margin = parsed.get("operatingMargins")
        except Exception:
            op_margin = None

    roe_v = float(np.clip(float(roe), -0.25, 0.75)) if (roe is not None and pd.notna(roe)) else 0.12
    gm_v = float(np.clip(float(gm), 0.0, 0.85)) if (gm is not None and pd.notna(gm)) else 0.35
    om_v = float(np.clip(float(op_margin), -0.15, 0.55)) if (op_margin is not None and pd.notna(op_margin)) else (gm_v * 0.45)
    rg_v = float(np.clip(float(rg), -0.25, 0.65)) if (rg is not None and pd.notna(rg)) else 0.06

    # Earnings yield anchor (1 / PE) — rewards cash-generative compounders, penalizes 200x+ bubble multiples
    eff_pe = None
    if fpe is not None and pd.notna(fpe) and float(fpe) > 0:
        eff_pe = float(fpe)
    elif pe is not None and pd.notna(pe) and float(pe) > 0:
        eff_pe = float(pe)

    if eff_pe is None:
        ey_v = -0.02  # Unprofitable / negative EPS penalty
    else:
        ey_v = float(np.clip(1.0 / max(eff_pe, 5.0), 0.005, 0.14))
        if eff_pe > 120.0:
            ey_v -= 0.03  # Explicit speculative multiple penalty

    # Institutional QARP blend
    return round(0.32 * roe_v + 0.22 * om_v + 0.24 * rg_v + 2.20 * ey_v, 4)


def run_screening(
    settings: dict[str, Any],
    universe_mode: str = "watchlist",
    watchlist_path: str | Path | None = None,
    markets: list[str] | None = None,
    run_date: str | None = None,
) -> dict[str, Any]:
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")
    today_dt = datetime.strptime(date_str, "%Y-%m-%d")
    cfg = settings["screening"]

    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )
    screening_dir = resolve_path(settings, "screening_dir")
    screening_dir.mkdir(parents=True, exist_ok=True)

    regime = evaluate_live_macro_regime(storage)
    us_regime = regime["us_regime"]
    hk_regime = regime["hk_regime"]

    # Benchmark log-return series for Beta-stripping Residual Momentum
    spy_df = storage.get_ohlcv("SPY")
    hk_bench_df = storage.get_ohlcv("2800.HK")

    def _log_ret_series(bdf: pd.DataFrame) -> pd.Series:
        if bdf.empty:
            return pd.Series(dtype=float)
        b = bdf.sort_values("trade_date").copy()
        b["td"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
        b = b.drop_duplicates("td", keep="last").set_index("td")
        return np.log(b["close"].astype(float) / b["close"].astype(float).shift(1)).dropna()

    spy_ret = _log_ret_series(spy_df)
    hk_ret = _log_ret_series(hk_bench_df)

    funda_df = storage.get_latest_fundamentals()
    funda_map = {row["symbol"]: row.to_dict() for _, row in funda_df.iterrows()} if not funda_df.empty else {}

    watchlist_items = load_watchlist(settings, watchlist_path=watchlist_path, markets=markets)
    watchlist_map = {w["symbol"]: w for w in watchlist_items}

    if universe_mode == "full_db":
        symbols = storage.list_symbols()
        targets = []
        allowed = {m.upper() for m in markets} if markets else None
        for sym in symbols:
            if sym in {"SPY", "QQQ", "VIX", "TNX", "2800.HK"}:
                continue
            meta = watchlist_map.get(sym, {})
            mkt = meta.get("market") or ("HK" if sym.endswith(".HK") else "US")
            if mkt.upper() == "BENCHMARK":
                continue
            if allowed and mkt.upper() not in allowed:
                continue
            targets.append({"symbol": sym, "market": mkt, "name": meta.get("name", sym), "sector": meta.get("sector", "")})
    else:
        targets = watchlist_items

    mc_min_usd = float(cfg.get("market_cap_min", 2e9))
    mc_max = float(cfg.get("market_cap_max", 1e13))
    liq_cfg = cfg.get("liquidity_filter", {})
    turnover_win = int(liq_cfg.get("avg_turnover_window_days", 20))
    min_tv_usd = float(liq_cfg.get("min_avg_daily_turnover_usd", 50_000_000))
    min_tv_hkd = float(liq_cfg.get("min_avg_daily_turnover_hkd", 100_000_000))
    max_overext = float(cfg.get("max_overextension_above_ma50_pct", 16.0))
    max_rsi_long = float(cfg.get("max_rsi_for_new_long", 74.0))
    embargo_days = int(cfg.get("earnings_embargo_days", 5))

    raw_rows: list[dict[str, Any]] = []
    for item in targets:
        sym = item["symbol"]
        mkt = item["market"].upper()
        name = item.get("name", sym)
        sector = item.get("sector") or watchlist_map.get(sym, {}).get("sector", "Other")
        ohlcv = storage.get_ohlcv(sym)
        funda = funda_map.get(sym)

        if ohlcv.empty or len(ohlcv) < 200:
            continue

        df = ohlcv.sort_values("trade_date").copy()
        df["ma50"] = df["close"].rolling(50).mean()
        df["ma150"] = df["close"].rolling(150).mean()
        df["ma200"] = df["close"].rolling(200).mean()
        df["turnover_calc"] = np.where(df["turnover"].fillna(0) > 0, df["turnover"], df["close"] * df["volume"])
        df["avg_turnover_20d"] = df["turnover_calc"].rolling(turnover_win).mean()

        latest = df.iloc[-1]
        close = float(latest["close"])
        ma50 = float(latest["ma50"])
        ma150 = float(latest["ma150"])
        ma200 = float(latest["ma200"])
        avg_tv = float(latest["avg_turnover_20d"]) if pd.notna(latest["avg_turnover_20d"]) else 0.0
        usd_tv = avg_tv / 7.8 if mkt == "HK" else avg_tv

        high_52w = float(df["high"].tail(252).max())
        low_52w = float(df["low"].tail(252).min())
        p50 = round(((close - ma50) / ma50) * 100.0, 2) if ma50 > 0 else 0.0
        p52 = round(((close - high_52w) / high_52w) * 100.0, 2) if high_52w > 0 else 0.0
        p52_low = round(((close - low_52w) / low_52w) * 100.0, 2) if low_52w > 0 else 0.0

        mcap = float(funda["market_cap"]) if (funda and funda.get("market_cap") is not None and pd.notna(funda.get("market_cap"))) else None

        bench_r = hk_ret if mkt == "HK" else spy_ret
        res_stats = compute_residual_momentum(df, bench_r)
        tech_stats = compute_technical_and_dip_backtest(df)
        qarp_raw = compute_qarp_raw(funda)

        # Vol contraction + log USD liquidity raw score
        vc_ratio = tech_stats["vol_contraction_ratio"]
        vc_component = float(np.clip(1.10 - vc_ratio, -0.60, 0.50))
        liq_component = 0.12 * math.log10(max(usd_tv, 1e6) / 1e8)
        vol_liq_raw = round(vc_component + liq_component, 4)

        # Upcoming earnings distance check
        days_to_earn = None
        next_earn = str(funda.get("next_earnings_date"))[:10] if (funda and pd.notna(funda.get("next_earnings_date"))) else None
        if next_earn and len(next_earn) == 10 and next_earn != "None":
            try:
                days_to_earn = (datetime.strptime(next_earn, "%Y-%m-%d") - today_dt).days
            except ValueError:
                days_to_earn = None

        raw_rows.append(
            {
                "symbol": sym,
                "market": mkt,
                "name": name,
                "sector": sector,
                "as_of_trade_date": pd.to_datetime(latest["trade_date"]).strftime("%Y-%m-%d"),
                "close": round(close, 4),
                "ma50": round(ma50, 4),
                "ma150": round(ma150, 4),
                "ma200": round(ma200, 4),
                "market_cap": mcap,
                "market_cap_yi": round(mcap / 1e8, 2) if mcap else None,
                "avg_turnover_20d": round(avg_tv, 2),
                "pct_above_ma50": p50,
                "pct_from_52w_high": p52,
                "pct_above_52w_low": p52_low,
                "pe_ttm": funda.get("pe_ttm") if funda else None,
                "forward_pe": funda.get("forward_pe") if funda else None,
                "roe": funda.get("roe") if funda else None,
                "revenue_growth": funda.get("revenue_growth") if funda else None,
                "next_earnings_date": next_earn,
                "days_to_earnings": days_to_earn,
                **res_stats,
                **tech_stats,
                "qarp_raw": qarp_raw,
                "vol_liq_raw": vol_liq_raw,
            }
        )

    full_df = pd.DataFrame(raw_rows)
    if full_df.empty:
        raise RuntimeError("No symbols evaluated in v4 factor screener.")

    # Cross-Sectional Winsorized Z-Score Standardization across the 70-stock universe
    fw = cfg.get("factor_weights", {})
    w_mom = float(fw.get("residual_momentum", 0.35))
    w_qual = float(fw.get("quality_qarp", 0.25))
    w_struct = float(fw.get("pullback_structure", 0.25))
    w_vol = float(fw.get("vol_contraction_liquidity", 0.15))

    full_df["z_res_mom"] = _winsorized_zscore(full_df["res_mom_ir"]).round(3)
    full_df["z_quality"] = _winsorized_zscore(full_df["qarp_raw"]).round(3)
    full_df["z_entry_struct"] = _winsorized_zscore(full_df["struct_raw"]).round(3)
    full_df["z_vol_liq"] = _winsorized_zscore(full_df["vol_liq_raw"]).round(3)

    full_df["alpha_zscore"] = (
        w_mom * full_df["z_res_mom"]
        + w_qual * full_df["z_quality"]
        + w_struct * full_df["z_entry_struct"]
        + w_vol * full_df["z_vol_liq"]
    ).round(3)

    # Cross-sectional percentile ranks (1 to 99)
    full_df["alpha_percentile"] = (full_df["alpha_zscore"].rank(pct=True) * 98.0 + 1.0).round(1)
    full_df["rs_rating"] = (full_df["rs_excess_6m_pct"].rank(pct=True) * 98.0 + 1.0).round(0).astype(int)

    # Map normalized [-1, +1] multi-factor aliases for backward compatibility with mobile/desktop UI
    full_df["mf_score"] = np.tanh(full_df["alpha_zscore"] * 0.75).round(3)
    full_df["mf_trend"] = np.tanh(full_df["z_entry_struct"] * 0.7).round(3)
    full_df["mf_mom"] = np.tanh(full_df["z_res_mom"] * 0.7).round(3)
    full_df["mf_mr"] = np.tanh(full_df["z_quality"] * 0.7).round(3)
    full_df["mf_vol"] = np.tanh(full_df["z_vol_liq"] * 0.7).round(3)

    base_pass_pct = float(cfg.get("alpha_pass_percentile", 72.0))
    results: list[dict[str, Any]] = []

    for row in full_df.to_dict(orient="records"):
        mkt = row["market"]
        mkt_regime = hk_regime if mkt == "HK" else us_regime
        eff_pass_pct = 86.0 if mkt_regime == "RISK_OFF" else (75.0 if mkt_regime == "NEUTRAL_CHOP" else base_pass_pct)

        fail_reasons: list[str] = []
        mcap = row["market_cap"]
        min_mc = mc_min_usd * 7.8 if mkt == "HK" else mc_min_usd
        if mcap is None or not (min_mc <= mcap <= mc_max):
            fail_reasons.append("market_cap_outside_inst_bounds")

        min_tv = min_tv_hkd if mkt == "HK" else min_tv_usd
        if row["avg_turnover_20d"] < min_tv:
            fail_reasons.append(f"low_liquidity (<{min_tv/1e6:.0f}M)")

        # Pre-earnings 5-day embargo
        dte_earn = row["days_to_earnings"]
        if dte_earn is not None and 0 <= int(dte_earn) <= embargo_days:
            fail_reasons.append(f"earnings_embargo ({dte_earn}d to {row['next_earnings_date']})")

        # Anti-chase overextension ban
        if row["pct_above_ma50"] > max_overext:
            fail_reasons.append(f"overextended_chase (+{row['pct_above_ma50']:.1f}% > +{max_overext:.0f}% vs MA50)")
        if row["rsi14"] > max_rsi_long:
            fail_reasons.append(f"rsi_overbought ({row['rsi14']:.1f} > {max_rsi_long:.0f})")

        # Secular trend floor & positive residual momentum
        if row["close"] < row["ma200"] * 0.98:
            fail_reasons.append(f"below_secular_ma200 ({row['pct_above_ma200']:+.1f}%)")
        if row["z_res_mom"] < -0.15:
            fail_reasons.append(f"negative_residual_alpha (Z={row['z_res_mom']:+.2f})")

        # Cross-sectional Alpha Percentile Gate
        if row["alpha_percentile"] < eff_pass_pct:
            fail_reasons.append(
                f"alpha_rank_below_cutoff (P{row['alpha_percentile']:.0f} < P{eff_pass_pct:.0f} [{mkt_regime}])"
            )

        passed = len(fail_reasons) == 0
        if passed:
            inst_action = "ALPHA_LONG"
        elif row["dip_signal"] == "OVERSOLD_BUY" and mkt_regime != "RISK_OFF":
            inst_action = "MEAN_REV_DIP"
        elif row["alpha_percentile"] >= 55.0 and row["close"] >= row["ma200"] * 0.96:
            inst_action = "WATCH_PULLBACK"
        else:
            inst_action = "UNDERWEIGHT"

        row["inst_action"] = inst_action
        row["regime"] = mkt_regime
        row["passed"] = passed
        row["fail_reasons"] = fail_reasons
        results.append(row)

    results.sort(key=lambda r: (not r["passed"], -float(r["alpha_zscore"])))
    storage.save_screening_results(date_str, results)

    export_df = pd.DataFrame(results)
    export_df["fail_reasons"] = export_df["fail_reasons"].apply(lambda x: "; ".join(x) if isinstance(x, list) else str(x))

    full_csv_path = screening_dir / f"screening_full_{date_str}.csv"
    atomic_write_csv(export_df, full_csv_path, index=False, encoding="utf-8-sig")

    passed_rows = [r for r in results if r["passed"]]
    cand_csv_path = screening_dir / f"candidates_{date_str}.csv"
    cand_json_path = screening_dir / f"candidates_{date_str}.json"
    cand_df = export_df[export_df["passed"]].copy()
    atomic_write_csv(cand_df, cand_csv_path, index=False, encoding="utf-8-sig")

    payload = {
        "run_date": date_str,
        "model_version": "v4_cross_sectional_residual_qarp",
        "macro_regime": regime,
        "universe_mode": universe_mode,
        "total_scanned": len(results),
        "total_passed": len(passed_rows),
        "candidates_csv": str(cand_csv_path),
        "candidates_json": str(cand_json_path),
        "full_csv": str(full_csv_path),
        "candidates": passed_rows,
    }
    atomic_write_json(cand_json_path, payload)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 2 v4: Institutional Cross-Sectional Factor Screener.")
    parser.add_argument("--config", type=str, default=None)
    parser.add_argument("--universe", choices=["watchlist", "full_db"], default="watchlist")
    parser.add_argument("--watchlist", type=str, default=None)
    parser.add_argument("--markets", nargs="*", default=None)
    parser.add_argument("--date", type=str, default=None)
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
