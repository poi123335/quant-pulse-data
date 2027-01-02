"""Stage 2 Institutional Bidirectional US Factor Screener (v5):
100% US Equities (60) + Liquid Macro/Sector/Safe-Haven ETFs (12) = 72 All-Weather Optionable Assets.
Ranks the entire 72-asset cross-section on 4 institutional pillars to power BOTH legs of the
Positive-Skew Debit Spread Barbell:

- Top Alpha Leaders (`BULL_ALPHA`, P70+): Positive Beta-stripped Skip-Month Residual Momentum + QARP +
  Constructive Uptrend/Pullback (not overextended <= +16% vs MA50) -> Routed to `Bull Call Debit Spread`.
- Bottom Breakdown Laggards (`BEAR_SHORT`, P30-): Negative Residual Momentum + Broken MA50/MA200 structure +
  Non-capitulated RSI (>= 29, anti-short-squeeze guard) -> Routed to `Bear Put Debit Spread`.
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

LOG = get_logger("screener.v5_bidirectional")

ETF_SYMBOLS = {"SPY", "QQQ", "IWM", "SMH", "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "GLD", "TLT"}


def _winsorized_zscore(vals: pd.Series, lower_q: float = 0.05, upper_q: float = 0.95) -> pd.Series:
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
    symbol: str,
    stock_df: pd.DataFrame,
    bench_ret: pd.Series,
) -> dict[str, float]:
    w = stock_df.sort_values("trade_date").copy()
    w["td"] = pd.to_datetime(w["trade_date"]).dt.strftime("%Y-%m-%d")
    w = w.drop_duplicates("td", keep="last").set_index("td")
    c = w["close"].astype(float)
    s_ret = np.log(c / c.shift(1)).dropna()

    ret_6m = float(c.iloc[-1] / c.iloc[-127] - 1.0) if len(c) >= 127 else float(c.iloc[-1] / c.iloc[0] - 1.0)

    # For SPY itself or uncorrelated macro hedges (TLT/GLD), allow clean volatility-scaled momentum when beta ~ 0
    aligned = pd.DataFrame({"s": s_ret, "m": bench_ret}).dropna().tail(252)
    if len(aligned) < 80 or symbol == "SPY":
        daily_std = max(float(s_ret.tail(252).std()), 1e-4)
        vol = daily_std * math.sqrt(252.0)
        sub_12_1 = s_ret.tail(252).iloc[:-21] if len(s_ret) >= 230 else s_ret
        ir = float(sub_12_1.sum() / (daily_std * math.sqrt(max(1, len(sub_12_1)))))
        return {
            "beta_1y": 1.0 if symbol == "SPY" else 0.5,
            "res_mom_ir": round(ir, 4),
            "rs_excess_6m_pct": 0.0 if symbol == "SPY" else round(ret_6m * 100.0, 2),
            "idio_vol_pct": round(vol * 100.0, 1),
        }

    m_var = float(aligned["m"].var())
    if m_var > 1e-10:
        cov = float(aligned["s"].cov(aligned["m"]))
        # Allow negative beta for safe-haven assets like TLT / GLD!
        beta = float(np.clip(cov / m_var, -1.20, 2.60))
    else:
        beta = 1.0

    eps = aligned["s"] - beta * aligned["m"]
    idio_daily_std = max(float(eps.std()), 1e-4)
    idio_vol = max(idio_daily_std * math.sqrt(252.0), 0.06)

    if len(eps) >= 230:
        eps_12_1 = eps.iloc[:-21]
        ir_12_1 = float(eps_12_1.sum() / (idio_daily_std * math.sqrt(len(eps_12_1))))
    else:
        eps_sub = eps.iloc[:-15] if len(eps) > 45 else eps
        ir_12_1 = float(eps_sub.sum() / (idio_daily_std * math.sqrt(max(1, len(eps_sub)))))

    eps_6_1 = eps.iloc[-126:-21] if len(eps) >= 126 else eps
    ir_6_1 = float(eps_6_1.sum() / (idio_daily_std * math.sqrt(max(1, len(eps_6_1)))))
    eps_3_0 = eps.tail(63)
    ir_3_0 = float(eps_3_0.sum() / (idio_daily_std * math.sqrt(max(1, len(eps_3_0)))))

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
    c = df["close"].astype(float).reset_index(drop=True)
    h = df["high"].astype(float).reset_index(drop=True)
    l = df["low"].astype(float).reset_index(drop=True)

    ema21 = c.ewm(span=21, adjust=False).mean()
    ma20 = c.rolling(20).mean()
    ma50 = c.rolling(50).mean()
    ma150 = c.rolling(150).mean()
    ma200 = c.rolling(200).mean()

    delta = c.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    rsi14_s = (100.0 - (100.0 / (1.0 + gain / loss.replace(0, np.nan)))).fillna(50.0)

    bb_std = c.rolling(20).std()
    bb_upper_s = ma20 + 2.0 * bb_std
    bb_lower_s = ma20 - 2.0 * bb_std
    bb_pctb_s = ((c - bb_lower_s) / (bb_upper_s - bb_lower_s).replace(0, np.nan)).fillna(0.5)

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

    yz20_s = yang_zhang_vol_series(df, 20)
    yz60_s = yang_zhang_vol_series(df, 60)
    yz20_v = float(yz20_s.iloc[-1]) if not yz20_s.dropna().empty else 0.25
    yz60_v = float(yz60_s.iloc[-1]) if not yz60_s.dropna().empty else 0.25
    if not np.isfinite(yz20_v) or yz20_v <= 0.01:
        yz20_v = 0.25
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

    struct_score = 0.0
    if close_last >= m200_last:
        struct_score += 0.50
    elif close_last >= m200_last * 0.97:
        struct_score += 0.10
    else:
        struct_score -= 0.80

    if m200_rising:
        struct_score += 0.35
    if m50_last > m200_last:
        struct_score += 0.35
    elif m50_last < m150_last < m200_last:
        struct_score -= 0.45

    if -2.0 <= p50 <= 6.5 and 38.0 <= rsi_last <= 65.0:
        struct_score += 0.75
    elif 6.5 < p50 <= 12.0 and rsi_last <= 70.0:
        struct_score += 0.30
    elif p50 > 16.0 or rsi_last > 74.0:
        struct_score -= 1.25
    elif -6.0 <= p50 < -2.0 and close_last > m200_last and 30.0 <= rsi_last <= 46.0:
        # v5.4 fix: NEVER reward weak falling knives sitting below MA50 with RSI 30-46 (e.g. HD 2026-12)
        struct_score -= 0.25

    tail_n = min(len(c) - 11, 520)
    dip_rets: list[float] = []
    if tail_n > 60:
        start_k = len(c) - 10 - tail_n
        for k in range(max(50, start_k), len(c) - 10):
            if float(rsi14_s.iloc[k]) < 38.0 and float(bb_pctb_s.iloc[k]) <= 0.20:
                dip_rets.append((float(c.iloc[k + 10]) / float(c.iloc[k])) - 1.0)

    dip_samples = len(dip_rets)
    dip_winrate = round((sum(1 for r in dip_rets if r > 0) / dip_samples) * 100.0, 1) if dip_samples >= 3 else 55.0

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
        "hv20": round(yz20_v * 100.0, 1),
        "hv60": round(yz60_v * 100.0, 1),
        "dip_signal": dip_signal,
        "dip_winrate_10d": dip_winrate,
        "dip_samples": dip_samples,
    }


def compute_qarp_raw(fundamental: dict[str, Any] | None, is_etf: bool = False) -> float | None:
    if is_etf:
        return None  # Filled with neutral cross-sectional median so ETFs aren't distorted by corporate ROE/PE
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
            op_margin = json.loads(raw_js).get("operatingMargins")
        except Exception:
            op_margin = None

    roe_v = float(np.clip(float(roe), -0.25, 0.75)) if (roe is not None and pd.notna(roe)) else 0.12
    gm_v = float(np.clip(float(gm), 0.0, 0.85)) if (gm is not None and pd.notna(gm)) else 0.35
    om_v = float(np.clip(float(op_margin), -0.15, 0.55)) if (op_margin is not None and pd.notna(op_margin)) else (gm_v * 0.45)
    rg_v = float(np.clip(float(rg), -0.25, 0.65)) if (rg is not None and pd.notna(rg)) else 0.06

    eff_pe = None
    if fpe is not None and pd.notna(fpe) and float(fpe) > 0:
        eff_pe = float(fpe)
    elif pe is not None and pd.notna(pe) and float(pe) > 0:
        eff_pe = float(pe)

    if eff_pe is None:
        ey_v = -0.02
    else:
        ey_v = float(np.clip(1.0 / max(eff_pe, 5.0), 0.005, 0.14))
        if eff_pe > 120.0:
            ey_v -= 0.03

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

    spy_df = storage.get_ohlcv("SPY")
    spy_ret = pd.Series(dtype=float)
    if not spy_df.empty:
        b = spy_df.sort_values("trade_date").copy()
        b["td"] = pd.to_datetime(b["trade_date"]).dt.strftime("%Y-%m-%d")
        b = b.drop_duplicates("td", keep="last").set_index("td")
        spy_ret = np.log(b["close"].astype(float) / b["close"].astype(float).shift(1)).dropna()

    funda_df = storage.get_latest_fundamentals()
    funda_map = {row["symbol"]: row.to_dict() for _, row in funda_df.iterrows()} if not funda_df.empty else {}

    targets = load_watchlist(settings, watchlist_path=watchlist_path, markets=["US"])
    watchlist_map = {w["symbol"]: w for w in targets}
    bulk_ohlcv = storage.get_ohlcv_bulk([w["symbol"] for w in targets])

    mc_min_usd = float(cfg.get("market_cap_min", 2e9))
    mc_max = float(cfg.get("market_cap_max", 1e13))
    liq_cfg = cfg.get("liquidity_filter", {})
    turnover_win = int(liq_cfg.get("avg_turnover_window_days", 20))
    min_tv_usd = float(liq_cfg.get("min_avg_daily_turnover_usd", 50_000_000))
    max_overext = float(cfg.get("max_overextension_above_ma50_pct", 10.0))
    min_pullback = float(cfg.get("min_pullback_below_ma50_pct", -1.5))
    min_rs_bull = float(cfg.get("min_rs_rating_for_bull", 55.0))
    min_ma200_buf_pct = float(cfg.get("min_buffer_above_ma200_pct", 2.0))
    max_bear_p50 = float(cfg.get("max_bear_distance_below_ma50_pct", -10.5))
    min_bear_p50 = float(cfg.get("min_bear_distance_below_ma50_pct", -0.8))
    max_rsi_long = float(cfg.get("max_rsi_for_new_long", 67.0))
    min_rsi_long = float(cfg.get("min_rsi_for_new_long", 36.0))
    min_rsi_short = float(cfg.get("min_rsi_for_new_short", 34.0))
    max_rsi_short = float(cfg.get("max_rsi_for_new_short", 58.0))
    embargo_days = int(cfg.get("earnings_embargo_days", 7))

    raw_rows: list[dict[str, Any]] = []
    for item in targets:
        sym = item["symbol"]
        name = item.get("name", sym)
        sector = item.get("sector") or watchlist_map.get(sym, {}).get("sector", "Other")
        is_etf = ("ETF" in sector.upper()) or (sym in ETF_SYMBOLS)
        ohlcv = bulk_ohlcv.get(sym, pd.DataFrame())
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

        high_52w = float(df["high"].tail(252).max())
        low_52w = float(df["low"].tail(252).min())
        p50 = round(((close - ma50) / ma50) * 100.0, 2) if ma50 > 0 else 0.0
        p52 = round(((close - high_52w) / high_52w) * 100.0, 2) if high_52w > 0 else 0.0
        p52_low = round(((close - low_52w) / low_52w) * 100.0, 2) if low_52w > 0 else 0.0

        mcap = float(funda["market_cap"]) if (funda and funda.get("market_cap") is not None and pd.notna(funda.get("market_cap"))) else None
        res_stats = compute_residual_momentum(sym, df, spy_ret)
        tech_stats = compute_technical_and_dip_backtest(df)
        qarp_raw = compute_qarp_raw(funda, is_etf=is_etf)

        vc_ratio = tech_stats["vol_contraction_ratio"]
        vc_component = float(np.clip(1.10 - vc_ratio, -0.60, 0.50))
        liq_component = 0.12 * math.log10(max(avg_tv, 1e6) / 1e8)
        vol_liq_raw = round(vc_component + liq_component, 4)

        days_to_earn = None
        next_earn = None if is_etf else (str(funda.get("next_earnings_date"))[:10] if (funda and pd.notna(funda.get("next_earnings_date"))) else None)
        if next_earn and len(next_earn) == 10 and next_earn != "None":
            try:
                days_to_earn = (datetime.strptime(next_earn, "%Y-%m-%d") - today_dt).days
            except ValueError:
                days_to_earn = None

        raw_rows.append(
            {
                "symbol": sym,
                "market": "US",
                "name": name,
                "sector": sector,
                "is_etf": is_etf,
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
                "pe_ttm": None if is_etf else (funda.get("pe_ttm") if funda else None),
                "forward_pe": None if is_etf else (funda.get("forward_pe") if funda else None),
                "roe": None if is_etf else (funda.get("roe") if funda else None),
                "revenue_growth": None if is_etf else (funda.get("revenue_growth") if funda else None),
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
        raise RuntimeError("No symbols evaluated in v5 bidirectional screener.")

    fw = cfg.get("factor_weights", {})
    w_mom = float(fw.get("residual_momentum", 0.38))
    w_qual = float(fw.get("quality_qarp", 0.22))
    w_struct = float(fw.get("pullback_structure", 0.25))
    w_vol = float(fw.get("vol_contraction_liquidity", 0.15))

    full_df["z_res_mom"] = _winsorized_zscore(full_df["res_mom_ir"]).round(3)
    full_df["z_quality"] = _winsorized_zscore(full_df["qarp_raw"]).round(3)
    # Force ETFs to exact neutral 0.0 quality Z-score
    full_df.loc[full_df["is_etf"] == True, "z_quality"] = 0.0
    full_df["z_entry_struct"] = _winsorized_zscore(full_df["struct_raw"]).round(3)
    full_df["z_vol_liq"] = _winsorized_zscore(full_df["vol_liq_raw"]).round(3)

    full_df["alpha_zscore"] = (
        w_mom * full_df["z_res_mom"]
        + w_qual * full_df["z_quality"]
        + w_struct * full_df["z_entry_struct"]
        + w_vol * full_df["z_vol_liq"]
    ).round(3)

    full_df["alpha_percentile"] = (full_df["alpha_zscore"].rank(pct=True) * 98.0 + 1.0).round(1)
    full_df["rs_rating"] = (full_df["rs_excess_6m_pct"].rank(pct=True) * 98.0 + 1.0).round(0).astype(int)

    full_df["mf_score"] = np.tanh(full_df["alpha_zscore"] * 0.75).round(3)
    full_df["mf_trend"] = np.tanh(full_df["z_entry_struct"] * 0.7).round(3)
    full_df["mf_mom"] = np.tanh(full_df["z_res_mom"] * 0.7).round(3)
    full_df["mf_mr"] = np.tanh(full_df["z_quality"] * 0.7).round(3)
    full_df["mf_vol"] = np.tanh(full_df["z_vol_liq"] * 0.7).round(3)

    bull_cut = 76.0 if us_regime == "RISK_OFF" else float(cfg.get("bull_alpha_percentile", 70.0))
    bear_cut = 32.0 if us_regime == "RISK_OFF" else float(cfg.get("bear_short_percentile", 28.0))
    results: list[dict[str, Any]] = []

    for row in full_df.to_dict(orient="records"):
        fail_reasons: list[str] = []
        is_etf = bool(row["is_etf"])
        mcap = row["market_cap"]
        if not is_etf and (mcap is None or not (mc_min_usd <= mcap <= mc_max)):
            fail_reasons.append("market_cap_outside_bounds")

        if row["avg_turnover_20d"] < min_tv_usd:
            fail_reasons.append(f"low_liquidity (<{min_tv_usd/1e6:.0f}M)")

        dte_earn = row["days_to_earnings"]
        has_earn_embargo = (not is_etf) and (dte_earn is not None) and (0 <= int(dte_earn) <= embargo_days)
        if has_earn_embargo:
            fail_reasons.append(f"earnings_embargo ({dte_earn}d to {row['next_earnings_date']})")

        # 1) Bull Call Spread Eligibility (v5.4: block fake-bull laggards below MA50 / hugging MA200!)
        bull_reasons = list(fail_reasons)
        if row["pct_above_ma50"] > max_overext or row["pct_above_ma50"] < min_pullback:
            bull_reasons.append(f"outside_ma50_pullback_zone ({row['pct_above_ma50']:+.1f}%)")
        if row["rsi14"] > max_rsi_long or row["rsi14"] < min_rsi_long:
            bull_reasons.append(f"rsi_outside_bull_zone ({row['rsi14']:.1f})")
        if row["close"] < row["ma200"] * (1.0 + min_ma200_buf_pct / 100.0):
            bull_reasons.append(f"insufficient_ma200_buffer ({row['pct_above_ma200']:+.1f}% < +{min_ma200_buf_pct:.1f}%)")
        if float(row["rs_rating"]) < min_rs_bull:
            bull_reasons.append(f"weak_relative_strength (RS {row['rs_rating']} < {min_rs_bull:.0f})")
        if row["alpha_percentile"] < bull_cut:
            bull_reasons.append(f"alpha_below_bull_cut (P{row['alpha_percentile']:.0f} < P{bull_cut:.0f})")
        bull_passed = len(bull_reasons) == 0

        # 2) Bear Put Spread Eligibility (short failed bounces below falling MA50 — NEVER chase capitulation!)
        bear_passed = (
            not has_earn_embargo
            and row["avg_turnover_20d"] >= min_tv_usd
            and row["alpha_percentile"] <= bear_cut
            and row["close"] < row["ma50"]
            and (row["close"] < row["ma200"] or row["ma50"] < row["ma150"])
            and row["z_res_mom"] <= -0.20
            and min_rsi_short <= row["rsi14"] <= max_rsi_short
            and max_bear_p50 <= row["pct_above_ma50"] <= min_bear_p50
        )

        if bull_passed:
            inst_action = "BULL_ALPHA"
        elif bear_passed:
            inst_action = "BEAR_SHORT"
        elif row["dip_signal"] == "OVERSOLD_BUY" and row["close"] >= row["ma200"] * 0.96:
            inst_action = "MEAN_REV_DIP"
        elif row["alpha_percentile"] >= 55.0:
            inst_action = "WATCH_PULLBACK"
        else:
            inst_action = "NEUTRAL_SKIP"

        row["bull_passed"] = bull_passed
        row["bear_passed"] = bear_passed
        row["inst_action"] = inst_action
        row["regime"] = us_regime
        # Keep `passed` true for actionable directional signals (BULL_ALPHA, or BEAR_SHORT in RISK_OFF/CHOP)
        row["passed"] = bull_passed or bear_passed
        row["fail_reasons"] = [] if row["passed"] else bull_reasons
        results.append(row)

    results.sort(key=lambda r: (not r["bull_passed"], not r["bear_passed"], -abs(float(r["alpha_zscore"]))))
    storage.save_screening_results(date_str, results)

    export_df = pd.DataFrame(results)
    export_df["fail_reasons"] = export_df["fail_reasons"].apply(lambda x: "; ".join(x) if isinstance(x, list) else str(x))

    full_csv_path = screening_dir / f"screening_full_{date_str}.csv"
    atomic_write_csv(export_df, full_csv_path, index=False, encoding="utf-8-sig")

    passed_rows = [r for r in results if r["passed"]]
    cand_csv_path = screening_dir / f"candidates_{date_str}.csv"
    cand_json_path = screening_dir / f"candidates_{date_str}.json"
    atomic_write_csv(export_df[export_df["passed"]].copy(), cand_csv_path, index=False, encoding="utf-8-sig")

    payload = {
        "run_date": date_str,
        "model_version": str(cfg.get("model_version", "v5.2_bidirectional_us_convexity")),
        "macro_regime": regime,
        "universe_mode": universe_mode,
        "total_scanned": len(results),
        "total_passed": len(passed_rows),
        "bull_candidates_count": sum(1 for r in results if r["bull_passed"]),
        "bear_candidates_count": sum(1 for r in results if r["bear_passed"]),
        "candidates_csv": str(cand_csv_path),
        "candidates_json": str(cand_json_path),
        "full_csv": str(full_csv_path),
        "candidates": passed_rows,
    }
    atomic_write_json(cand_json_path, payload)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 2 v5: Bidirectional US Stock & ETF Convexity Screener.")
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
        markets=["US"],
        run_date=args.date,
    )
    print(
        json.dumps(
            {
                "run_date": summary["run_date"],
                "us_regime": summary["macro_regime"]["us_regime"],
                "total_scanned": summary["total_scanned"],
                "bull_alpha_count": summary["bull_candidates_count"],
                "bear_short_count": summary["bear_candidates_count"],
                "top_bulls": [r["symbol"] for r in summary["candidates"] if r["bull_passed"]][:10],
                "top_bears": [r["symbol"] for r in summary["candidates"] if r["bear_passed"]][:10],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
