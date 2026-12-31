"""Institutional Asymmetric Debit Spread Desk v5.2 (30-45 DTE, 100% Positive-Skew ONLY):
Built specifically for the <$10,000 USD Barbell Convexity Strategy (75% Safe Cash + 25% Active Debit Spreads):

Fixes implemented in v5.2 post-audit:
1. Synchronized live unadjusted `spot` fetching (`fast_info` / `history(auto_adjust=False)`) inside the option
   scanner so spot prices never drift from live option chain strikes across ex-dividend dates or Stage-1 lag.
2. True 3-year chronological Double-Barrier Path Simulation (`simulate_double_barrier_ev`):
   - Skew-preserving dual-IV Black-Scholes vertical valuation (with dividend yield `q` and decaying entry basis
     so day-0 spread value equals exact `exec_debit` — eliminates phantom ITM Put instant-profit artifacts!).
   - Checks `-40%` GTC Stop-Loss BEFORE `+55%` GTC Take-Profit on every bar (conservative path ordering!).
   - Outputs BOTH raw empirical EV (`emp_ev_1c`) and drift-neutralized EV (`rn_ev_1c`), eliminating the fake
     95% single-barrier touchPOP bug!
3. Zero Silent Direction Flips:
   - Strictly honors `trend_screener` multi-factor direction (`BULL_ALPHA` -> Bull Call ONLY,
     `BEAR_SHORT` -> Bear Put ONLY). Never flips a bullish stock into a Bear Put when one leg fails filters!
4. Tight Slippage & Quote-Quality Discipline:
   - Prioritizes live NBBO quotes with `avg_spread_pct <= 5.0%` for `TIER_1` (rejects `lastPrice` fallbacks
     from `TIER_1`), reflecting stress-test evidence that `>=$0.06/sh` combo slippage destroys Debit Spread edge.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
import math
from pathlib import Path
import sys
from typing import Any

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import load_settings, load_watchlist, resolve_path
from src.regime.macro_regime import (
    RATE_SENSITIVE_SECTORS,
    RATE_SENSITIVE_SYMBOLS,
    evaluate_live_macro_regime,
    yang_zhang_vol_series,
)
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger, retry_call, safe_read_csv, safe_read_json

LOG = get_logger("options.v5_barbell_debit")

ETF_DEFAULT_DIV_YIELD = {
    "SPY": 0.013,
    "QQQ": 0.006,
    "IWM": 0.013,
    "SMH": 0.006,
    "XLK": 0.007,
    "XLF": 0.015,
    "XLE": 0.032,
    "XLV": 0.016,
    "XLI": 0.014,
    "XLY": 0.008,
    "GLD": 0.0,
    "TLT": 0.038,
}


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_cdf_np(x: np.ndarray) -> np.ndarray:
    """Fast vectorized Abramowitz-Stegun normal CDF (max error < 7.5e-8)."""
    a1, a2, a3, a4, a5 = 0.254829592, -0.284496736, 1.421413741, -1.453152027, 1.061405429
    p = 0.3275911
    sign = np.sign(x)
    ax = np.abs(x) / math.sqrt(2.0)
    t = 1.0 / (1.0 + p * ax)
    y = 1.0 - (((((a5 * t + a4) * t) + a3) * t + a2) * t + a1) * t * np.exp(-ax * ax)
    return 0.5 * (1.0 + sign * y)


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _bs_price_np(
    spot: np.ndarray,
    strike: float,
    t_years: float,
    iv: float,
    r: float,
    q: float,
    is_call: bool,
) -> np.ndarray:
    if t_years <= 1e-5:
        return np.maximum(0.0, spot - strike) if is_call else np.maximum(0.0, strike - spot)
    sigma = max(0.06, min(2.5, iv))
    sqrt_t = math.sqrt(t_years)
    vol_sqrt_t = sigma * sqrt_t
    d1 = (np.log(np.maximum(spot, 1e-4) / strike) + (r - q + 0.5 * sigma * sigma) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    disc_r = math.exp(-r * t_years)
    disc_q = math.exp(-q * t_years)
    if is_call:
        return np.maximum(0.0, spot * disc_q * _norm_cdf_np(d1) - strike * disc_r * _norm_cdf_np(d2))
    return np.maximum(0.0, strike * disc_r * _norm_cdf_np(-d2) - spot * disc_q * _norm_cdf_np(-d1))


def _bs_vertical_np(
    spot: np.ndarray,
    k_long: float,
    k_short: float,
    t_years: float,
    iv_long: float,
    iv_short: float,
    r: float,
    q: float,
    direction: str,
    basis_adj: float = 0.0,
) -> np.ndarray:
    is_call = direction == "BULL"
    width = abs(k_short - k_long)
    v_l = _bs_price_np(spot, k_long, t_years, iv_long, r, q, is_call)
    v_s = _bs_price_np(spot, k_short, t_years, iv_short, r, q, is_call)
    return np.clip((v_l - v_s) + basis_adj, 0.0, width)


def bs_prob_above(spot: float, level: float, t_years: float, iv: float, r: float = 0.042, q: float = 0.0) -> float:
    if spot <= 0 or level <= 0 or t_years <= 0 or iv <= 0.01:
        return 50.0
    vol_sqrt_t = iv * math.sqrt(t_years)
    d2 = (math.log(spot / level) + (r - q - 0.5 * iv * iv) * t_years) / vol_sqrt_t
    return round(_norm_cdf(d2) * 100.0, 1)


def bs_prob_below(spot: float, level: float, t_years: float, iv: float, r: float = 0.042, q: float = 0.0) -> float:
    return round(100.0 - bs_prob_above(spot, level, t_years, iv, r=r, q=q), 1)


def bs_greeks(
    spot: float,
    strike: float,
    t_years: float,
    iv: float,
    r: float = 0.042,
    q: float = 0.0,
    opt_type: str = "call",
) -> dict[str, float]:
    if spot <= 0 or strike <= 0 or t_years <= 0 or iv <= 0.01:
        return {"delta": 0.0, "theta_day": 0.0, "theo": 0.0}
    vol_sqrt_t = iv * math.sqrt(t_years)
    disc_q = math.exp(-q * t_years)
    disc_r = math.exp(-r * t_years)
    d1 = (math.log(spot / strike) + (r - q + 0.5 * iv * iv) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    if opt_type == "put":
        delta = disc_q * (_norm_cdf(d1) - 1.0)
        theta_ann = (
            -(spot * disc_q * _norm_pdf(d1) * iv) / (2.0 * math.sqrt(t_years))
            + r * strike * disc_r * _norm_cdf(-d2)
            - q * spot * disc_q * _norm_cdf(-d1)
        )
        theo = max(0.0, strike * disc_r * _norm_cdf(-d2) - spot * disc_q * _norm_cdf(-d1))
    else:
        delta = disc_q * _norm_cdf(d1)
        theta_ann = (
            -(spot * disc_q * _norm_pdf(d1) * iv) / (2.0 * math.sqrt(t_years))
            - r * strike * disc_r * _norm_cdf(d2)
            + q * spot * disc_q * _norm_cdf(d1)
        )
        theo = max(0.0, spot * disc_q * _norm_cdf(d1) - strike * disc_r * _norm_cdf(d2))
    return {"delta": round(delta, 3), "theta_day": round(theta_ann / 365.0, 4), "theo": round(theo, 3)}


def _infer_div_yield(symbol: str, funda_row: dict[str, Any], is_etf: bool) -> float:
    if symbol in ETF_DEFAULT_DIV_YIELD:
        return ETF_DEFAULT_DIV_YIELD[symbol]
    raw = funda_row.get("dividend_yield")
    if raw is not None and pd.notna(raw):
        try:
            dv = float(raw)
            # yfinance returns percentage points (e.g. 2.43 = 2.43%), never >15% decimal for mega-caps
            dv_dec = dv / 100.0 if dv > 0.12 else dv
            return float(np.clip(dv_dec, 0.0, 0.08))
        except (TypeError, ValueError):
            pass
    return 0.012 if is_etf else 0.008


def compute_vol_and_empirical_dist(ohlcv: pd.DataFrame, max_bars: int = 756) -> dict[str, Any]:
    df = ohlcv.sort_values("trade_date").copy()
    # Compute MA50 before tail-slicing so trend-conditioned empirical windows have valid MA50 from bar 0
    df["_ma50"] = df["close"].astype(float).rolling(50, min_periods=20).mean()
    if max_bars and max_bars > 0 and len(df) > max_bars:
        df = df.tail(max_bars).copy()
    c = df["close"].astype(float).reset_index(drop=True)
    h = df["high"].astype(float).reset_index(drop=True)
    l = df["low"].astype(float).reset_index(drop=True)
    ma50_s = df["_ma50"].astype(float).reset_index(drop=True)

    yz20_s = yang_zhang_vol_series(df, 20)
    yz60_s = yang_zhang_vol_series(df, 60)
    yz20 = float(yz20_s.iloc[-1]) if not yz20_s.dropna().empty else 0.25
    yz60 = float(yz60_s.iloc[-1]) if not yz60_s.dropna().empty else 0.25
    if not np.isfinite(yz20) or yz20 <= 0.01:
        yz20 = 0.25
    if not np.isfinite(yz60) or yz60 <= 0.01:
        yz60 = yz20
    yz_forecast = 0.60 * yz20 + 0.40 * yz60

    prev_c = c.shift(1)
    tr = pd.concat([(h - l), (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    atr14 = (
        float(tr.rolling(14).mean().iloc[-1])
        if len(df) >= 15 and pd.notna(tr.rolling(14).mean().iloc[-1])
        else float(c.iloc[-1] * 0.025)
    )

    tail_1y = yz20_s.dropna().tail(252)
    hv_rank = (
        float(((yz20 - float(tail_1y.min())) / float(tail_1y.max() - tail_1y.min())) * 100.0)
        if (len(tail_1y) > 20 and float(tail_1y.max() - tail_1y.min()) > 1e-6)
        else 50.0
    )

    return {
        "hv20": round(yz20 * 100.0, 1),
        "hv60": round(yz60 * 100.0, 1),
        "yz_forecast": round(yz_forecast * 100.0, 1),
        "hv_rank": round(hv_rank, 1),
        "atr14": round(atr14, 2),
        "high_arr": h.values.astype(float),
        "low_arr": l.values.astype(float),
        "close_arr": c.values.astype(float),
        "ma50_arr": ma50_s.values.astype(float),
    }


def simulate_double_barrier_ev(
    spot: float,
    k_long: float,
    k_short: float,
    dte: int,
    roll_dte: int,
    exec_debit: float,
    gtc_tp_sh: float,
    gtc_sl_sh: float,
    iv_long: float,
    iv_short: float,
    r: float,
    q: float,
    vol_stats: dict[str, Any],
    direction: str,
    rt_comm: float,
    exit_slip_sh: float = 0.02,
    drift_neutral: bool = False,
    use_option_sl: bool = False,
    start_mask: np.ndarray | None = None,
    min_cond_samples: int = 40,
) -> dict[str, float]:
    """Chronological vectorized double-barrier vertical spread simulation over ~3Y rolling historical windows.

    Enforces:
    - Exact entry price calibration (`basis_adj` decays linearly to 0 at expiry so day-0 value == `exec_debit`).
    - Conservative SL-before-TP check when both intraday extremes could cross thresholds on the same bar.
    - Mandatory time-stop exit at `dte - roll_dte` calendar days (default 14 DTE).
    - Optional `drift_neutral=True` de-means historical log-returns to risk-neutral carry `(r - q)` so bull-market
      drift does not fool the scanner into calling fair/overpriced spreads high-EV.
    """
    closes = vol_stats["close_arr"]
    highs = vol_stats["high_arr"]
    lows = vol_stats["low_arr"]
    n = len(closes)

    hold_cal_days = max(5, dte - roll_dte)
    hold_bars = max(4, int(round(hold_cal_days * 252.0 / 365.0)))
    exp_bars = max(hold_bars, int(round(dte * 252.0 / 365.0)))
    if spot <= 0 or n <= exp_bars + 30:
        return {
            "ev_1c": 0.0,
            "win_rate": 45.0,
            "tp_rate": 25.0,
            "sl_rate": 35.0,
            "roll_rate": 40.0,
            "emp_fin_pop": 45.0,
            "samples": 0,
        }

    total_w = n - exp_bars
    if start_mask is not None and len(start_mask) >= total_w:
        m_sub = np.asarray(start_mask[:total_w], dtype=bool)
        if int(np.sum(m_sub)) >= min_cond_samples:
            start_idx_arr = np.where(m_sub)[0]
        else:
            start_idx_arr = np.arange(total_w, dtype=int)
    else:
        start_idx_arr = np.arange(total_w, dtype=int)

    n_sim = len(start_idx_arr)
    t_entry = max(1, dte) / 365.0
    theo_0 = float(
        _bs_vertical_np(np.array([spot]), k_long, k_short, t_entry, iv_long, iv_short, r, q, direction, 0.0)[0]
    )
    basis_0 = exec_debit - theo_0

    c0 = np.maximum(closes[start_idx_arr], 1e-4)
    # Build drift adjustment per trading day step when drift_neutral=True
    if drift_neutral:
        log_rets = np.diff(np.log(np.maximum(closes, 1e-4)))
        emp_mu = float(np.mean(log_rets))
        rn_mu = (r - q) / 252.0
        daily_drift_shift = rn_mu - emp_mu
    else:
        daily_drift_shift = 0.0

    # Expiry breakeven finishing probability on this return series
    be = (k_long + exec_debit) if direction == "BULL" else (k_long - exec_debit)
    exp_scale = math.exp(daily_drift_shift * exp_bars)
    fin_spots = spot * (closes[start_idx_arr + exp_bars] / c0) * exp_scale
    emp_fin_pop = float(np.mean(fin_spots >= be) * 100.0) if direction == "BULL" else float(np.mean(fin_spots <= be) * 100.0)

    active = np.ones(n_sim, dtype=bool)
    pnl = np.zeros(n_sim, dtype=float)
    outcome = np.zeros(n_sim, dtype=np.int8)  # 1=TP, -1=SL, 0=ROLL
    width = abs(k_short - k_long)

    for step in range(1, hold_bars + 1):
        if not np.any(active):
            break
        idx_a = np.where(active)[0]
        src_a = start_idx_arr[idx_a]
        t_rem = max(0.0, (dte - step * (365.0 / 252.0)) / 365.0)
        basis_step = basis_0 * (t_rem / t_entry)
        scale_step = math.exp(daily_drift_shift * step)

        s_close = spot * (closes[src_a + step] / c0[idx_a]) * scale_step
        s_hi = spot * (highs[src_a + step] / c0[idx_a]) * scale_step
        s_lo = spot * (lows[src_a + step] / c0[idx_a]) * scale_step

        s_fav = s_hi if direction == "BULL" else s_lo
        s_adv = s_lo if direction == "BULL" else s_hi

        v_close = _bs_vertical_np(s_close, k_long, k_short, t_rem, iv_long, iv_short, r, q, direction, basis_step)
        v_fav = _bs_vertical_np(s_fav, k_long, k_short, t_rem, iv_long, iv_short, r, q, direction, basis_step)
        v_adv = _bs_vertical_np(s_adv, k_long, k_short, t_rem, iv_long, iv_short, r, q, direction, basis_step)

        # Conservative ordering: only trigger intraday SL when `use_option_sl=True` (v5.2 default False: defined-risk spread IS the stop!)
        sl_mask = (v_adv <= gtc_sl_sh) if use_option_sl else np.zeros(len(idx_a), dtype=bool)
        if np.any(sl_mask):
            hit_idx = idx_a[sl_mask]
            # If close breaks even further below SL (e.g. overnight gap), fill at close rather than lucky stop level
            fill_sh = np.maximum(0.01, np.minimum(gtc_sl_sh, v_close[sl_mask]) - exit_slip_sh)
            pnl[hit_idx] = (fill_sh - exec_debit) * 100.0 - rt_comm
            outcome[hit_idx] = -1
            active[hit_idx] = False

        tp_mask = (~sl_mask) & (v_fav >= gtc_tp_sh)
        if np.any(tp_mask):
            hit_idx = idx_a[tp_mask]
            fill_sh = np.minimum(width, np.maximum(0.01, gtc_tp_sh - exit_slip_sh))
            pnl[hit_idx] = (fill_sh - exec_debit) * 100.0 - rt_comm
            outcome[hit_idx] = 1
            active[hit_idx] = False

        if step == hold_bars:
            rem_mask = (~sl_mask) & (~tp_mask)
            if np.any(rem_mask):
                hit_idx = idx_a[rem_mask]
                fill_sh = np.maximum(0.01, v_close[rem_mask] - exit_slip_sh)
                pnl[hit_idx] = (fill_sh - exec_debit) * 100.0 - rt_comm
                outcome[hit_idx] = 0
                active[hit_idx] = False

    return {
        "ev_1c": round(float(np.mean(pnl)), 1),
        "win_rate": round(float(np.mean(pnl > 0.0) * 100.0), 1),
        "tp_rate": round(float(np.mean(outcome == 1) * 100.0), 1),
        "sl_rate": round(float(np.mean(outcome == -1) * 100.0), 1),
        "roll_rate": round(float(np.mean(outcome == 0) * 100.0), 1),
        "emp_fin_pop": round(emp_fin_pop, 1),
        "samples": int(n_sim),
    }


def _is_third_friday(dt: datetime) -> bool:
    return dt.weekday() == 4 and 15 <= dt.day <= 21


def _pick_expiry(
    expirations: tuple[str, ...],
    today: datetime,
    min_dte: int = 21,
    max_dte: int = 56,
    ideal_dte: int = 38,
    earnings_date: str | datetime | None = None,
    pre_earnings_min_dte: int = 18,
    pre_earnings_buffer_days: int = 2,
) -> tuple[str, int] | None:
    """Selects optimal liquid expiry in [min_dte, max_dte], preferring pre-earnings expiries when earnings fall inside."""
    safe_cutoff: datetime | None = None
    if isinstance(earnings_date, datetime):
        if earnings_date >= today:
            safe_cutoff = earnings_date - timedelta(days=pre_earnings_buffer_days)
    elif isinstance(earnings_date, str) and len(earnings_date) >= 10 and earnings_date != "None":
        try:
            ed_dt = datetime.strptime(earnings_date[:10], "%Y-%m-%d")
            if ed_dt >= today:
                safe_cutoff = ed_dt - timedelta(days=pre_earnings_buffer_days)
        except ValueError:
            pass

    clean_monthly_best = None
    clean_monthly_dist = 9999
    clean_any_monthly_best = None
    clean_any_monthly_dist = 9999
    clean_any_best = None
    clean_any_dist = 9999

    monthly_best = None
    monthly_dist = 9999
    weekly_best = None
    weekly_dist = 9999
    fallback = None
    fallback_dist = 9999

    floor_dte = max(14, min(min_dte, pre_earnings_min_dte))
    for exp in expirations:
        try:
            dt = datetime.strptime(exp, "%Y-%m-%d")
        except ValueError:
            continue
        dte = (dt - today).days
        if dte < floor_dte:
            continue
        dist = abs(dte - ideal_dte)
        is_monthly = _is_third_friday(dt)
        is_clean = (safe_cutoff is None) or (dt <= safe_cutoff)

        if min_dte <= dte <= max_dte:
            if is_monthly and dist < monthly_dist:
                monthly_best = (exp, dte)
                monthly_dist = dist
            elif not is_monthly and dist < weekly_dist:
                weekly_best = (exp, dte)
                weekly_dist = dist
            if is_clean and is_monthly and dist < clean_monthly_dist:
                clean_monthly_best = (exp, dte)
                clean_monthly_dist = dist

        if safe_cutoff is not None and is_clean and pre_earnings_min_dte <= dte <= max_dte:
            if is_monthly and dist < clean_any_monthly_dist:
                clean_any_monthly_best = (exp, dte)
                clean_any_monthly_dist = dist
            elif dist < clean_any_dist:
                clean_any_best = (exp, dte)
                clean_any_dist = dist

        if dist < fallback_dist:
            fallback = (exp, dte)
            fallback_dist = dist

    if safe_cutoff is not None:
        return (
            clean_monthly_best
            or clean_any_monthly_best
            or clean_any_best
            or monthly_best
            or weekly_best
            or fallback
        )
    return monthly_best or weekly_best or fallback


def _passes_tier1_liquidity(
    quote_source: str,
    avg_spread_pct: float,
    max_leg_spread_sh: float,
    opt_cfg: dict[str, Any],
) -> bool:
    """Strict v5.5 Tier-1 NBBO liquidity gate (default <=6.0% spread ceiling, live NBBO only)."""
    t1_max_sp = float(opt_cfg.get("tier1_max_spread_pct", 6.0))
    t1_max_leg_sh = float(opt_cfg.get("tier1_max_leg_spread_sh", 0.10))
    t1_hard_sp = float(opt_cfg.get("tier1_hard_spread_pct", 6.0))
    return quote_source == "live_nbbo" and (
        avg_spread_pct <= t1_max_sp
        or (max_leg_spread_sh <= t1_max_leg_sh and avg_spread_pct <= t1_hard_sp)
    )


def _extract_quote(
    row: pd.Series,
    slip_frac: float = 0.25,
    max_spread_pct: float = 10.0,
    min_oi: int = 100,
) -> dict[str, Any] | None:
    bid = float(row.get("bid", 0) or 0)
    ask = float(row.get("ask", 0) or 0)
    oi = int(row["openInterest"]) if pd.notna(row.get("openInterest")) else 0
    vol = int(row["volume"]) if pd.notna(row.get("volume")) else 0
    quote_source = "live_nbbo"

    if bid <= 0 or ask <= 0 or ask < bid:
        last = float(row.get("lastPrice", 0) or 0)
        if oi >= max(200, min_oi * 2) and last >= 0.10:
            est_sp = max(0.02, round(last * 0.06, 2))
            bid = round(max(0.01, last - 0.5 * est_sp), 2)
            ask = round(last + 0.5 * est_sp, 2)
            quote_source = "last_fallback"
        else:
            return None

    if oi < min_oi and vol < min_oi:
        return None

    mid = 0.5 * (bid + ask)
    if mid < 0.05:
        return None
    spread = ask - bid
    spread_pct = (spread / mid) * 100.0
    if spread > 0.05 and spread_pct > max_spread_pct:
        return None

    return {
        "bid": round(bid, 2),
        "ask": round(ask, 2),
        "mid": round(mid, 2),
        "sell_fill": round(max(bid, mid - slip_frac * spread), 2),
        "buy_fill": round(min(ask, mid + slip_frac * spread), 2),
        "spread_sh": round(spread, 2),
        "spread_pct": round(spread_pct, 1),
        "oi": oi,
        "vol": vol,
        "quote_source": quote_source,
    }


def _prepare_liquid_legs(
    df: pd.DataFrame,
    spot: float,
    t_years: float,
    opt_type: str,
    hv_fallback: float,
    slip_frac: float,
    max_spread_pct: float,
    min_oi: int,
    r: float,
    q: float,
) -> list[dict[str, Any]]:
    if df is None or df.empty:
        return []
    sub = df[(df["strike"] >= spot * 0.78) & (df["strike"] <= spot * 1.22)].copy()
    legs: list[dict[str, Any]] = []
    for _, row in sub.iterrows():
        q_info = _extract_quote(row, slip_frac=slip_frac, max_spread_pct=max_spread_pct, min_oi=min_oi)
        if not q_info:
            continue
        strike = float(row["strike"])
        iv = float(row.get("impliedVolatility", 0) or 0)
        if iv < 0.08 or iv > 2.50:
            iv = hv_fallback
        g = bs_greeks(spot, strike, t_years, iv, r=r, q=q, opt_type=opt_type)
        legs.append({"strike": strike, "iv": iv, "iv_pct": round(iv * 100.0, 1), **g, **q_info})
    legs.sort(key=lambda x: x["strike"])
    return legs


def _search_optimal_debit_spread(
    legs: list[dict[str, Any]],
    spot: float,
    t_years: float,
    dte: int,
    expiry: str,
    vol_stats: dict[str, Any],
    direction: str,
    opt_cfg: dict[str, Any],
    div_yield: float = 0.0,
    r: float = 0.042,
) -> dict[str, Any] | None:
    """Selects the highest double-barrier EV small-account Debit Spread (`R:R >= 1.20x`, `debit_1c <= $240` preferred)."""
    if len(legs) < 2:
        return None

    min_rr = float(opt_cfg.get("min_reward_risk_ratio", 1.20))
    tier1_cap = float(opt_cfg.get("max_debit_1c_tier1_usd", 240.0))
    hard_cap = float(opt_cfg.get("max_debit_1c_hard_usd", 360.0))
    tp_mult = float(opt_cfg.get("gtc_tp_gain_mult", 0.65))
    sl_mult = float(opt_cfg.get("gtc_sl_loss_mult", 0.40))
    use_option_sl = bool(opt_cfg.get("use_intraday_option_sl", False))
    comm_leg = float(opt_cfg.get("commission_per_leg_usd", 0.65))
    roll_dte = int(opt_cfg.get("roll_exit_dte", 14))
    t1_max_rn_usd = float(opt_cfg.get("tier1_max_rn_friction_usd", 12.0))
    t1_max_rn_pct = float(opt_cfg.get("tier1_max_rn_friction_pct", 0.08))
    min_wr = float(opt_cfg.get("min_win_rate_pct", 42.0))
    rt_comm = round(2.0 * comm_leg * 2.0, 2)  # $2.60 round-trip 2-leg commission
    exit_slip_sh = float(opt_cfg.get("exit_slippage_per_share", 0.02))

    exp_dt = datetime.strptime(expiry, "%Y-%m-%d")
    roll_date = (exp_dt - timedelta(days=roll_dte)).strftime("%Y-%m-%d")

    finalists: list[tuple[float, dict[str, Any]]] = []
    yz_dec = max(0.14, float(vol_stats["yz_forecast"]) / 100.0)
    min_gamma_w = max(1.0, min(5.0, round(spot * yz_dec * 0.035, 2)))

    for i, leg_a in enumerate(legs):
        for j, leg_b in enumerate(legs):
            if direction == "BULL":
                if j <= i:
                    continue
                long_leg, short_leg = leg_a, leg_b
                # Allow 30Δ-62Δ long leg so $5-wide spreads on high-priced ETFs/stocks (SPY/AAPL/GLD) can satisfy R:R >= 1.20x!
                if not (0.30 <= abs(long_leg["delta"]) <= 0.62):
                    continue
                if abs(short_leg["delta"]) < 0.14 or abs(short_leg["delta"]) > 0.48:
                    continue
                width = round(short_leg["strike"] - long_leg["strike"], 2)
            else:
                if i <= j:
                    continue
                long_leg, short_leg = leg_a, leg_b
                if not (0.30 <= abs(long_leg["delta"]) <= 0.62):
                    continue
                if abs(short_leg["delta"]) < 0.14 or abs(short_leg["delta"]) > 0.48:
                    continue
                width = round(long_leg["strike"] - short_leg["strike"], 2)

            if width < min_gamma_w or width > max(15.0, spot * 0.12):
                continue

            exec_debit = round(long_leg["buy_fill"] - short_leg["sell_fill"], 2)
            if exec_debit < 0.35:
                continue

            # No-arbitrage stale-quote guard (skew-aware dual-IV BS comparison with dividend yield)
            bs_spread_theo = max(0.10, float(long_leg.get("theo", 0.0)) - float(short_leg.get("theo", 0.0)))
            if exec_debit < bs_spread_theo * 0.72 or exec_debit > bs_spread_theo * 1.38:
                continue

            debit_1c = round(exec_debit * 100.0 + 0.5 * rt_comm, 2)
            if debit_1c > hard_cap:
                continue

            gross_max_p = round(width - exec_debit, 2)
            if gross_max_p <= 0:
                continue
            max_profit_1c = round(gross_max_p * 100.0 - 0.5 * rt_comm, 2)
            rr = round(max_profit_1c / debit_1c, 2)
            if rr < min_rr or rr > 3.20:
                continue

            gtc_tp_sh = round(min(width - 0.04, exec_debit * (1.0 + tp_mult)), 2)
            gtc_sl_sh = round(max(0.05, exec_debit * (1.0 - sl_mult)), 2)
            tp_1c = round((gtc_tp_sh - exec_debit) * 100.0 - rt_comm, 1)
            sl_1c = round((exec_debit - gtc_sl_sh) * 100.0 + rt_comm, 1)
            if tp_1c <= sl_1c:
                continue

            avg_sp = round(0.5 * (long_leg["spread_pct"] + short_leg["spread_pct"]), 1)
            long_sp_sh = float(long_leg.get("spread_sh", round(long_leg["ask"] - long_leg["bid"], 2)))
            short_sp_sh = float(short_leg.get("spread_sh", round(short_leg["ask"] - short_leg["bid"], 2)))
            max_leg_sp_sh = round(max(long_sp_sh, short_sp_sh), 2)
            is_live_nbbo = (long_leg["quote_source"] == "live_nbbo") and (short_leg["quote_source"] == "live_nbbo")

            # Preliminary ranking to shortlist top 12 candidates before full 3Y vectorized path simulation
            budget_b = 20.0 if debit_1c <= tier1_cap else -20.0
            nbbo_b = 12.0 if is_live_nbbo else -18.0
            atm_b = 10.0 - abs(abs(long_leg["delta"]) - 0.50) * 60.0
            pre_score = budget_b + nbbo_b + atm_b - avg_sp * 2.5 + rr * 8.0
            finalists.append(
                (
                    pre_score,
                    {
                        "long_leg": long_leg,
                        "short_leg": short_leg,
                        "width": width,
                        "exec_debit": exec_debit,
                        "debit_1c": debit_1c,
                        "max_profit_1c": max_profit_1c,
                        "rr": rr,
                        "gtc_tp_sh": gtc_tp_sh,
                        "gtc_sl_sh": gtc_sl_sh,
                        "tp_1c": tp_1c,
                        "sl_1c": sl_1c,
                        "avg_sp": avg_sp,
                        "max_leg_spread_sh": max_leg_sp_sh,
                        "quote_source": "live_nbbo" if is_live_nbbo else "last_fallback",
                    },
                )
            )

    if not finalists:
        return None

    finalists.sort(key=lambda x: x[0], reverse=True)
    best: dict[str, Any] | None = None
    best_score = -99999.0

    # Prebuild trend-conditioned start mask (BULL: close > MA50; BEAR: close < MA50)
    close_arr = vol_stats.get("close_arr")
    ma50_arr = vol_stats.get("ma50_arr")
    cond_mask: np.ndarray | None = None
    if close_arr is not None and ma50_arr is not None and len(close_arr) == len(ma50_arr):
        valid_ma = np.isfinite(ma50_arr) & (ma50_arr > 0)
        cond_mask = (valid_ma & (close_arr > ma50_arr)) if direction == "BULL" else (valid_ma & (close_arr < ma50_arr))

    for _, cand in finalists[:12]:
        long_leg = cand["long_leg"]
        short_leg = cand["short_leg"]
        exec_debit = cand["exec_debit"]
        width = cand["width"]
        debit_1c = cand["debit_1c"]
        max_profit_1c = cand["max_profit_1c"]
        rr = cand["rr"]
        gtc_tp_sh = cand["gtc_tp_sh"]
        gtc_sl_sh = cand["gtc_sl_sh"]
        avg_sp = cand["avg_sp"]

        iv_eff = max(0.10, 0.5 * (long_leg["iv"] + short_leg["iv"]))
        be = round(long_leg["strike"] + exec_debit, 2) if direction == "BULL" else round(long_leg["strike"] - exec_debit, 2)
        bs_pop = (
            bs_prob_above(spot, be, t_years, iv_eff, r=r, q=div_yield)
            if direction == "BULL"
            else bs_prob_below(spot, be, t_years, iv_eff, r=r, q=div_yield)
        )

        # True chronological double-barrier simulations: unconditional 3Y, trend-conditioned 3Y, and drift-neutral!
        sim_emp = simulate_double_barrier_ev(
            spot, long_leg["strike"], short_leg["strike"], dte, roll_dte,
            exec_debit, gtc_tp_sh, gtc_sl_sh, long_leg["iv"], short_leg["iv"],
            r, div_yield, vol_stats, direction, rt_comm, exit_slip_sh=exit_slip_sh, drift_neutral=False, use_option_sl=use_option_sl,
        )
        sim_cond = simulate_double_barrier_ev(
            spot, long_leg["strike"], short_leg["strike"], dte, roll_dte,
            exec_debit, gtc_tp_sh, gtc_sl_sh, long_leg["iv"], short_leg["iv"],
            r, div_yield, vol_stats, direction, rt_comm, exit_slip_sh=exit_slip_sh, drift_neutral=False, use_option_sl=use_option_sl,
            start_mask=cond_mask,
        )
        sim_rn = simulate_double_barrier_ev(
            spot, long_leg["strike"], short_leg["strike"], dte, roll_dte,
            exec_debit, gtc_tp_sh, gtc_sl_sh, long_leg["iv"], short_leg["iv"],
            r, div_yield, vol_stats, direction, rt_comm, exit_slip_sh=exit_slip_sh, drift_neutral=True, use_option_sl=use_option_sl,
        )

        # Honest blended Net EV (50% drift-neutral fair-pricing reality + 50% 3Y empirical fat-tail path EV)
        managed_ev = round(0.50 * sim_rn["ev_1c"] + 0.50 * sim_emp["ev_1c"], 1)
        cons_pop = round(min(bs_pop, 0.55 * bs_pop + 0.45 * sim_emp["emp_fin_pop"]), 1)
        ev_exp = round((cons_pop / 100.0) * max_profit_1c - (1.0 - cons_pop / 100.0) * debit_1c, 1)

        budget_bonus = 24.0 if debit_1c <= tier1_cap else -22.0
        nbbo_bonus = 14.0 if cand["quote_source"] == "live_nbbo" else -25.0
        liq_ok = _passes_tier1_liquidity(cand["quote_source"], avg_sp, cand["max_leg_spread_sh"], opt_cfg)
        liq_bonus = 8.0 if liq_ok else -6.0
        rn_fair = sim_rn["ev_1c"] >= -max(t1_max_rn_usd, t1_max_rn_pct * debit_1c)
        t1_ready_bonus = (
            18.0
            if (debit_1c <= tier1_cap and liq_ok and rn_fair and sim_cond["ev_1c"] > 0.0 and sim_cond["win_rate"] >= min_wr)
            else 0.0
        )
        atm_bonus = max(-8.0, 8.0 - abs(abs(long_leg["delta"]) - 0.45) * 45.0)
        score = (
            sim_cond["ev_1c"] * 1.3
            + sim_rn["ev_1c"] * 1.0
            + sim_cond["win_rate"] * 0.35
            - avg_sp * 2.2
            + budget_bonus
            + nbbo_bonus
            + liq_bonus
            + t1_ready_bonus
            + atm_bonus
        )

        if score > best_score:
            best_score = score
            best = {
                "direction": direction,
                "opt_type": "CALL" if direction == "BULL" else "PUT",
                "long_strike": long_leg["strike"],
                "short_strike": short_leg["strike"],
                "long_delta": long_leg["delta"],
                "short_delta": short_leg["delta"],
                "width": width,
                "debit_per_share": exec_debit,
                "gtc_tp_per_share": gtc_tp_sh,
                "gtc_sl_per_share": gtc_sl_sh,
                "roll_exit_date": roll_date,
                "debit_1c": debit_1c,
                "max_risk_1c": debit_1c,
                "max_profit_1c": max_profit_1c,
                "reward_risk_ratio": rr,
                "managed_rr_ratio": round(cand["tp_1c"] / max(1.0, cand["sl_1c"]), 2),
                "roc_pct": round((max_profit_1c / debit_1c) * 100.0, 1),
                "ann_yield_pct": round(((max_profit_1c / debit_1c) * 100.0) * (365.0 / dte), 1),
                "pop": cons_pop,
                "bs_pop": bs_pop,
                "emp_pop": sim_emp["emp_fin_pop"],
                # Honest chronological double-barrier metrics (replaces broken single-barrier touchPOP!)
                "emp_touch_pop": sim_emp["win_rate"],
                "emp_tp_rate": sim_emp["tp_rate"],
                "emp_sl_rate": sim_emp["sl_rate"],
                "emp_roll_rate": sim_emp["roll_rate"],
                "cond_emp_ev_1c": sim_cond["ev_1c"],
                "cond_emp_touch_pop": sim_cond["win_rate"],
                "rn_win_rate": sim_rn["win_rate"],
                "rn_ev_1c": sim_rn["ev_1c"],
                "emp_ev_1c": sim_emp["ev_1c"],
                "avg_spread_pct": avg_sp,
                "max_leg_spread_sh": cand["max_leg_spread_sh"],
                "quote_source": cand["quote_source"],
                "iv_pct": round(iv_eff * 100.0, 1),
                "breakeven": be,
                "managed_tp_1c": cand["tp_1c"],
                "managed_sl_1c": cand["sl_1c"],
                "managed_ev_1c": managed_ev,
                "expiry_ev_1c": ev_exp,
                "long_oi": long_leg["oi"],
                "short_oi": short_leg["oi"],
            }
    return best


def _fetch_live_unadjusted_spot(tk: Any, fallback_spot: float) -> tuple[float, str]:
    """Fetches unadjusted spot synchronized with the live option chain timestamp."""
    try:
        fi = getattr(tk, "fast_info", None)
        if fi is not None:
            px = fi.get("lastPrice") or fi.get("regularMarketPrice") or fi.get("previousClose")
            if px is not None and math.isfinite(float(px)) and float(px) > 0.5:
                return float(px), "fast_info"
    except Exception:
        pass
    try:
        hist = tk.history(period="3d", auto_adjust=False)
        if hist is not None and not hist.empty and "Close" in hist.columns:
            px = float(hist["Close"].dropna().iloc[-1])
            if math.isfinite(px) and px > 0.5:
                return px, "history_unadj"
    except Exception:
        pass
    return fallback_spot, "screener_fallback"


def scan_symbol_options(
    symbol: str,
    screen_row: dict[str, Any],
    bt_row: dict[str, Any],
    funda_row: dict[str, Any],
    vol_stats: dict[str, Any],
    today: datetime,
    us_regime: str,
    opt_cfg: dict[str, Any],
    r_free: float = 0.042,
    rate_regime: str = "RATE_STABLE",
) -> dict[str, Any]:
    import yfinance as yf  # type: ignore

    screener_spot = float(screen_row["close"])
    ma50 = float(screen_row["ma50"])
    pct_ma50 = float(screen_row["pct_above_ma50"])
    bull_passed = bool(screen_row.get("bull_passed", False))
    bear_passed = bool(screen_row.get("bear_passed", False))
    inst_action = str(screen_row.get("inst_action", "NEUTRAL_SKIP"))
    is_etf = bool(screen_row.get("is_etf", False))
    alpha_pct = float(screen_row.get("alpha_percentile", 50.0)) if pd.notna(screen_row.get("alpha_percentile")) else 50.0
    mf_score = float(screen_row.get("mf_score", 0.0)) if pd.notna(screen_row.get("mf_score")) else 0.0
    rsi14 = float(screen_row.get("rsi14", 50.0)) if pd.notna(screen_row.get("rsi14")) else 50.0
    next_earn = None if is_etf else funda_row.get("next_earnings_date")
    div_yield = _infer_div_yield(symbol, funda_row, is_etf)

    max_sp_pct = float(opt_cfg.get("max_leg_spread_pct", 10.0))
    t2_max_sp = float(opt_cfg.get("tier2_max_spread_pct", 8.0))
    min_oi = int(opt_cfg.get("min_leg_open_interest", 100))
    slip_frac = float(opt_cfg.get("slippage_spread_fraction", 0.25))
    tier1_cap = float(opt_cfg.get("max_debit_1c_tier1_usd", 240.0))
    min_rr_req = float(opt_cfg.get("min_reward_risk_ratio", 1.20))
    t1_max_rn_usd = float(opt_cfg.get("tier1_max_rn_friction_usd", 12.0))
    t1_max_rn_pct = float(opt_cfg.get("tier1_max_rn_friction_pct", 0.08))
    min_wr = float(opt_cfg.get("min_win_rate_pct", 42.0))

    tk = yf.Ticker(symbol)
    spot, spot_source = _fetch_live_unadjusted_spot(tk, screener_spot)

    exps = retry_call(
        lambda: tuple(tk.options or ()),
        max_attempts=3,
        base_delay=1.0,
        label=f"options.expirations:{symbol}",
        logger=LOG,
    )
    picked = _pick_expiry(
        exps,
        today,
        min_dte=int(opt_cfg.get("min_dte", 21)),
        max_dte=int(opt_cfg.get("max_dte", 56)),
        ideal_dte=int(opt_cfg.get("ideal_dte", 38)),
        earnings_date=next_earn,
        pre_earnings_min_dte=int(opt_cfg.get("pre_earnings_min_dte", 18)),
        pre_earnings_buffer_days=int(opt_cfg.get("pre_earnings_buffer_days", 2)),
    )
    if not picked:
        return {"symbol": symbol, "status": "no_options"}
    expiry, dte = picked
    t_years = max(dte, 1) / 365.0

    yz_forecast_pct = float(vol_stats["yz_forecast"])
    hv_fallback = max(0.14, yz_forecast_pct / 100.0)

    def _scan_expiry(exp_str: str, exp_dte: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        t_y = max(exp_dte, 1) / 365.0
        ch = retry_call(
            lambda: tk.option_chain(exp_str),
            max_attempts=3,
            base_delay=1.0,
            label=f"options.chain:{symbol}:{exp_str}",
            logger=LOG,
        )
        c_legs = _prepare_liquid_legs(ch.calls, spot, t_y, "call", hv_fallback, slip_frac, max_sp_pct, min_oi, r_free, div_yield)
        p_legs = _prepare_liquid_legs(ch.puts, spot, t_y, "put", hv_fallback, slip_frac, max_sp_pct, min_oi, r_free, div_yield)
        return (
            _search_optimal_debit_spread(c_legs, spot, t_y, exp_dte, exp_str, vol_stats, "BULL", opt_cfg, div_yield=div_yield, r=r_free),
            _search_optimal_debit_spread(p_legs, spot, t_y, exp_dte, exp_str, vol_stats, "BEAR", opt_cfg, div_yield=div_yield, r=r_free),
        )

    bcs_data, bps_data = _scan_expiry(expiry, dte)

    # If a pre-earnings weekly had thin OI and failed to form the aligned spread, fall back to the liquid monthly (flagged earnings_before_exp -> TIER_2/TIER_3, never TIER_1)
    need_fallback = (bear_passed and not bps_data) or (bull_passed and not bcs_data) or (not bear_passed and not bull_passed and not bcs_data and not bps_data)
    if need_fallback and next_earn:
        monthly_fb = _pick_expiry(
            exps,
            today,
            min_dte=int(opt_cfg.get("min_dte", 21)),
            max_dte=int(opt_cfg.get("max_dte", 56)),
            ideal_dte=int(opt_cfg.get("ideal_dte", 38)),
            earnings_date=None,
        )
        if monthly_fb and monthly_fb[0] != expiry:
            fb_bcs, fb_bps = _scan_expiry(monthly_fb[0], monthly_fb[1])
            if (bear_passed and fb_bps) or (bull_passed and fb_bcs) or (not bear_passed and not bull_passed and (fb_bcs or fb_bps)):
                expiry, dte = monthly_fb
                t_years = max(dte, 1) / 365.0
                bcs_data, bps_data = fb_bcs, fb_bps

    # STRICT v5.2 Direction Routing — NEVER silently flip BULL_ALPHA to Bear Put or BEAR_SHORT to Bull Call!
    if bear_passed:
        if not bps_data:
            return {"symbol": symbol, "status": "no_aligned_bear_spread"}
        choose_bear = True
        dir_aligned = True
    elif bull_passed:
        if not bcs_data:
            return {"symbol": symbol, "status": "no_aligned_bull_spread"}
        choose_bear = False
        dir_aligned = True
    elif inst_action == "WATCH_PULLBACK" and alpha_pct >= 58.0:
        if not bcs_data:
            return {"symbol": symbol, "status": "no_aligned_bull_spread"}
        choose_bear = False
        dir_aligned = False
    elif alpha_pct <= 35.0 and spot < ma50:
        if not bps_data:
            return {"symbol": symbol, "status": "no_aligned_bear_spread"}
        choose_bear = True
        dir_aligned = False
    else:
        # True neutral name (35 < P < 58): pick higher honest EV solely for TIER_2/TIER_3 reference, NEVER TIER_1!
        if not bcs_data and not bps_data:
            return {"symbol": symbol, "status": "no_positive_skew_spread_under_cap"}
        if bcs_data and not bps_data:
            choose_bear = False
        elif bps_data and not bcs_data:
            choose_bear = True
        else:
            choose_bear = bps_data["managed_ev_1c"] > bcs_data["managed_ev_1c"]
        dir_aligned = False

    chosen = bps_data if choose_bear else bcs_data
    assert chosen is not None
    iv_pct = chosen["iv_pct"]
    vrp_ratio = round(iv_pct / max(8.0, yz_forecast_pct), 2)

    exp_dt = datetime.strptime(expiry, "%Y-%m-%d")
    earnings_before_exp = False
    days_to_earn = None
    if next_earn and isinstance(next_earn, str) and len(next_earn) >= 10 and next_earn != "None":
        try:
            ed_dt = datetime.strptime(next_earn[:10], "%Y-%m-%d")
            days_to_earn = (ed_dt - today).days
            earnings_before_exp = today <= ed_dt <= exp_dt
        except ValueError:
            pass

    if choose_bear:
        rec_strategy = "Bear Put Debit Spread"
        rec_zh = "熊市認沽借方價差（反彈受阻做空・賺大過蝕）"
        primary_payoff_type = "DEBIT_BEAR"
        primary_legs = f"BUY ${chosen['long_strike']}P / SELL ${chosen['short_strike']}P ({expiry}) @ ${chosen['debit_per_share']}dr"
    else:
        rec_strategy = "Bull Call Debit Spread"
        rec_zh = "牛市認購借方價差（順勢回踩領漲・賺大過蝕）"
        primary_payoff_type = "DEBIT_BULL"
        primary_legs = f"BUY ${chosen['long_strike']}C / SELL ${chosen['short_strike']}C ({expiry}) @ ${chosen['debit_per_share']}dr"

    tp_pct_lbl = int(round(float(opt_cfg.get("gtc_tp_gain_mult", 0.65)) * 100))
    sl_pct_lbl = int(round(float(opt_cfg.get("gtc_sl_loss_mult", 0.40)) * 100))
    use_opt_sl = bool(opt_cfg.get("use_intraday_option_sl", False))
    sl_desc = (
        f"GTC -{sl_pct_lbl}% 截損實蝕 ~${chosen['managed_sl_1c']:.0f}"
        if use_opt_sl
        else f"定義風險封頂（不掛盤中止蝕防假跌穿掃損，最大虧損鎖死 ${chosen['max_risk_1c']:.0f}）"
    )
    rec_reason = (
        f"開倉成本 ${chosen['max_risk_1c']:.0f}/張（{sl_desc}），"
        f"GTC +{tp_pct_lbl}% 止盈淨賺 +${chosen['managed_tp_1c']:.0f}、到期最高 +${chosen['max_profit_1c']:.0f}（R:R {chosen['reward_risk_ratio']:.2f}x）；"
        f"3年順勢路徑：勝率 {chosen['cond_emp_touch_pop']}% / 條件EV ${chosen['cond_emp_ev_1c']:+.0f}（無條件 {chosen['emp_touch_pop']}% / ${chosen['emp_ev_1c']:+.0f}，漂移中性摩擦 ${chosen['rn_ev_1c']:+.0f}）；至 {chosen['roll_exit_date']} 換月。"
    )

    # Strict v5.5 Small-Account Tiering: <=6.0% live NBBO + EV>=0 + RN fairness + rate-shock protection + zero earnings gamble!
    imminent_earn_before_roll = (days_to_earn is not None) and (0 <= days_to_earn <= max(14, dte - 14))
    t1_liq_ok = _passes_tier1_liquidity(
        chosen["quote_source"], chosen["avg_spread_pct"], chosen["max_leg_spread_sh"], opt_cfg
    )
    rn_floor = -max(t1_max_rn_usd, t1_max_rn_pct * chosen["max_risk_1c"])
    rn_fair_ok = chosen["rn_ev_1c"] >= rn_floor
    min_ev_t1 = float(opt_cfg.get("min_ev_tier1_usd", 0.0))
    ev_t1_ok = chosen["managed_ev_1c"] >= min_ev_t1
    cond_edge_ok = (chosen["cond_emp_ev_1c"] > 0.0) and (chosen["cond_emp_touch_pop"] >= min_wr)
    is_rate_sens = (symbol.upper() in RATE_SENSITIVE_SYMBOLS) or (str(screen_row.get("sector", "")) in RATE_SENSITIVE_SECTORS)
    block_rate_sens = bool(opt_cfg.get("block_rate_sensitive_bull_on_shock", True))
    rate_shock_blocked = bool(block_rate_sens and rate_regime == "RATE_SHOCK_UP" and (not choose_bear) and is_rate_sens)
    spot_stock_alt = bool(bull_passed and (not rate_shock_blocked) and ((not t1_liq_ok) or chosen["max_risk_1c"] > tier1_cap))

    if rate_shock_blocked:
        rec_reason = "⚠️ 債息急升警戒：暫停開立利率敏感股 Bull Call 期權（避免重演 HD 急挫）。" + rec_reason
    elif spot_stock_alt:
        rec_reason = "💡 期權價差偏闊或成本偏高：如看好多頭方向，可考慮改用正股碎股（零 Theta・零價差磨損）。" + rec_reason

    if (
        dir_aligned
        and t1_liq_ok
        and chosen["max_risk_1c"] <= tier1_cap
        and chosen["reward_risk_ratio"] >= min_rr_req
        and rn_fair_ok
        and ev_t1_ok
        and cond_edge_ok
        and not rate_shock_blocked
        and not earnings_before_exp
        and not imminent_earn_before_roll
    ):
        tier = "TIER_1"
    elif (
        rate_shock_blocked
        or imminent_earn_before_roll
        or (not t1_liq_ok and chosen["avg_spread_pct"] > t2_max_sp)
        or chosen["cond_emp_ev_1c"] <= 0.0
        or chosen["cond_emp_touch_pop"] < min_wr
    ):
        tier = "TIER_3"
    else:
        tier = "TIER_2"

    return {
        "symbol": symbol,
        "name": screen_row["name"],
        "sector": screen_row.get("sector", ""),
        "is_etf": is_etf,
        "status": "ok",
        "tier": tier,
        "spot": round(spot, 2),
        "spot_source": spot_source,
        "ma50": round(ma50, 2),
        "pct_ma50": round(((spot - ma50) / ma50) * 100.0, 2) if ma50 > 0 else round(pct_ma50, 2),
        "passed_screen": bool(screen_row.get("passed", False)),
        "dir_aligned": dir_aligned,
        "inst_action": inst_action,
        "alpha_percentile": round(alpha_pct, 1),
        "mf_score": round(mf_score, 3),
        "rsi14": round(rsi14, 1),
        "expiry": expiry,
        "dte": dte,
        "roll_exit_date": chosen["roll_exit_date"],
        "earnings_date": next_earn if isinstance(next_earn, str) else None,
        "earnings_before_exp": earnings_before_exp,
        "hv20": vol_stats["hv20"],
        "hv60": vol_stats["hv60"],
        "yz_forecast": yz_forecast_pct,
        "hv_rank": vol_stats["hv_rank"],
        "iv_pct": iv_pct,
        "vrp_ratio": vrp_ratio,
        "quote_source": chosen["quote_source"],
        "rec_strategy": rec_strategy,
        "rec_zh": rec_zh,
        "rec_reason": rec_reason,
        "primary_payoff_type": primary_payoff_type,
        "primary_legs": primary_legs,
        "primary_long_strike": chosen["long_strike"],
        "primary_short_strike": chosen["short_strike"],
        "primary_opt_type": chosen["opt_type"],
        "primary_debit_sh": chosen["debit_per_share"],
        "primary_gtc_tp_sh": chosen["gtc_tp_per_share"],
        "primary_gtc_sl_sh": chosen["gtc_sl_per_share"],
        "primary_credit_1c": chosen["max_profit_1c"],
        "primary_capital_1c": chosen["max_risk_1c"],
        "primary_roc_pct": chosen["roc_pct"],
        "primary_ann_yield_pct": chosen["ann_yield_pct"],
        "primary_pop": chosen["pop"],
        "primary_bs_pop": chosen["bs_pop"],
        "primary_emp_pop": chosen["emp_pop"],
        "primary_emp_touch_pop": chosen["emp_touch_pop"],
        "primary_emp_tp_rate": chosen["emp_tp_rate"],
        "primary_emp_sl_rate": chosen["emp_sl_rate"],
        "primary_emp_roll_rate": chosen["emp_roll_rate"],
        "primary_rn_ev_1c": chosen["rn_ev_1c"],
        "primary_emp_ev_1c": chosen["emp_ev_1c"],
        "primary_cond_emp_ev_1c": chosen["cond_emp_ev_1c"],
        "primary_cond_emp_touch_pop": chosen["cond_emp_touch_pop"],
        "primary_spread_pct": chosen["avg_spread_pct"],
        "primary_max_leg_spread_sh": chosen["max_leg_spread_sh"],
        "primary_rr_ratio": chosen["reward_risk_ratio"],
        "primary_managed_rr": chosen["managed_rr_ratio"],
        "primary_ev_1c": chosen["managed_ev_1c"],
        "primary_tp_1c": chosen["managed_tp_1c"],
        "primary_sl_1c": chosen["managed_sl_1c"],
        "rate_sensitive": is_rate_sens,
        "rate_shock_blocked": rate_shock_blocked,
        "spot_stock_alt": spot_stock_alt,
        "bcs": bcs_data,
        "bps": bps_data,
    }


def run_options_scan(settings: dict[str, Any], symbols: list[str] | None = None, run_date: str | None = None) -> dict[str, Any]:
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")
    today = datetime.strptime(date_str, "%Y-%m-%d")
    opt_cfg = settings.get("options", {})
    opt_strat_cfg = settings.get("options_strategy", {})
    emp_window_days = int(
        opt_cfg.get(
            "empirical_ev_window_days",
            opt_strat_cfg.get("empirical_ev_window_days", 756),
        )
    )
    r_free = float(settings.get("backtest", {}).get("risk_free_rate_annual", 0.042))

    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )
    regime = evaluate_live_macro_regime(storage)
    us_regime = regime["us_regime"]
    rate_regime = str(regime.get("rate_regime", "RATE_STABLE"))

    us_wl = [w["symbol"] for w in load_watchlist(settings, markets=["US"])]
    target_symbols = us_wl if not symbols else list(dict.fromkeys(list(symbols) + us_wl))

    sc_df = safe_read_csv(resolve_path(settings, "screening_dir") / f"screening_full_{date_str}.csv")
    if sc_df.empty:
        raise FileNotFoundError(f"Screening output missing or empty for {date_str}")
    sc_df = sc_df.set_index("symbol")

    bt_raw = safe_read_json(resolve_path(settings, "backtest_dir") / f"backtest_{date_str}.json", default={}).get("results", [])
    bt_map = {r["symbol"]: r for r in bt_raw}
    fu_df = safe_read_csv(resolve_path(settings, "csv_dir") / "fundamentals_latest.csv")
    fu_df = fu_df.set_index("symbol") if not fu_df.empty else pd.DataFrame()

    vol_map = {
        sym: compute_vol_and_empirical_dist(storage.get_ohlcv(sym), max_bars=emp_window_days)
        for sym in target_symbols
        if sym in sc_df.index
    }

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = {}
        for sym in target_symbols:
            if sym not in sc_df.index:
                continue
            sc_row = sc_df.loc[sym].to_dict()
            fu_row = fu_df.loc[sym].to_dict() if sym in fu_df.index else {}
            futs[
                pool.submit(
                    scan_symbol_options,
                    sym,
                    sc_row,
                    bt_map.get(sym, {}),
                    fu_row,
                    vol_map[sym],
                    today,
                    us_regime,
                    opt_cfg,
                    r_free,
                    rate_regime,
                )
            ] = sym

        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                res = fut.result()
                if res.get("status") == "ok":
                    results.append(res)
                else:
                    errors.append({"symbol": sym, "error": res.get("status", "unknown")})
            except Exception as exc:
                errors.append({"symbol": sym, "error": str(exc)})

    tier_order = {"TIER_1": 0, "TIER_2": 1, "TIER_3": 2}
    results.sort(key=lambda x: (tier_order.get(x["tier"], 9), -x.get("primary_ev_1c", 0.0), -x.get("primary_rr_ratio", 0.0)))

    out_dir = Path(settings["_project_root"]) / "data" / "options"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / f"options_income_{date_str}.json"
    out_csv = out_dir / f"options_income_{date_str}.csv"

    payload = {
        "run_date": date_str,
        "model_version": str(opt_cfg.get("model_version", "v5.5_double_barrier_debit_only")),
        "us_regime": us_regime,
        "rate_regime": rate_regime,
        "count": len(results),
        "errors": errors,
        "results": results,
    }
    atomic_write_json(out_json, payload)

    flat = [
        {
            "symbol": r["symbol"],
            "is_etf": r["is_etf"],
            "tier": r["tier"],
            "spot": r["spot"],
            "spot_source": r["spot_source"],
            "alpha_percentile": r["alpha_percentile"],
            "inst_action": r["inst_action"],
            "rec_strategy": r["rec_strategy"],
            "primary_legs": r["primary_legs"],
            "debit_max_loss_1c": r["primary_capital_1c"],
            "max_profit_1c": r["primary_credit_1c"],
            "reward_risk_ratio": r["primary_rr_ratio"],
            "gtc_tp_sh": r["primary_gtc_tp_sh"],
            "gtc_sl_sh": r["primary_gtc_sl_sh"],
            "roll_exit_date": r["roll_exit_date"],
            "net_ev_1c": r["primary_ev_1c"],
            "rn_ev_1c": r["primary_rn_ev_1c"],
            "emp_ev_1c": r["primary_emp_ev_1c"],
            "db_win_rate": r["primary_emp_touch_pop"],
            "tp_rate": r["primary_emp_tp_rate"],
            "sl_rate": r["primary_emp_sl_rate"],
            "spread_pct": r["primary_spread_pct"],
            "quote_source": r["quote_source"],
            "earnings_before_exp": r["earnings_before_exp"],
        }
        for r in results
    ]
    atomic_write_csv(pd.DataFrame(flat), out_csv, index=False, encoding="utf-8-sig")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="v5.2 Barbell Double-Barrier Positive-Skew Debit Spread Scanner.")
    parser.add_argument("--symbols", nargs="*", default=None)
    parser.add_argument("--all-us", action="store_true")
    parser.add_argument("--config", default=None)
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    res = run_options_scan(settings, None if args.all_us else args.symbols, run_date=args.date)
    t1_cnt = sum(1 for r in res["results"] if r["tier"] == "TIER_1")
    print(f"Scanned {res['count']} US Debit Spreads (regime={res['us_regime']}, TIER_1={t1_cnt}, skipped={len(res['errors'])})")
    for r in res["results"][:24]:
        print(
            f"{r['tier']} | {r['symbol']:<5} ${r['spot']:<7.2f} | P{r['alpha_percentile']:>3.0f} {r['inst_action'][:4]:4s} | "
            f"{r['rec_strategy']:<22} | Dr ${r['primary_capital_1c']:>3.0f}->+${r['primary_credit_1c']:>3.0f} "
            f"({r['primary_rr_ratio']:>4.2f}x) | EV ${r['primary_ev_1c']:>+5.1f} (RN {r['primary_rn_ev_1c']:>+5.1f}/E {r['primary_emp_ev_1c']:>+5.1f}) "
            f"| WR {r['primary_emp_touch_pop']:>4.1f}% | Spd {r['primary_spread_pct']:>3.1f}% [{r['quote_source'][:4]}]"
        )


if __name__ == "__main__":
    main()
