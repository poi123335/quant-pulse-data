"""Institutional Options Strategy Scanner v3 (30-45 DTE):
Combines local SQLite OHLCV (HV20/HV60/HV Rank/ATR14), Stage 2 S4 Multi-Factor & S5 Dip Radar,
2Y backtest metrics, and live yfinance option chains to construct EV-positive, risk-proportioned strategies:
- Bull Call Debit Spread (BCS)  [Positive-Skew: Max Profit > Max Loss, deployed when IV is cheap (VRP < 1.05)]
- Cash-Secured Put (CSP / Wheel) [Discounted equity entry at support / oversold dip when IV is rich]
- Bull Put Credit Spread (PCS)   [Strict >=28% credit-to-width & +EV guardrail when VRP >= 1.05]
- Iron Condor (IC)               [Strict >=30% credit-to-width, exact BS profit-range POP & +EV guardrail]
- Covered Call (CC)              [Equity yield overlay]

Key v3 Risk-Reward Fixes:
1. Eliminates 'picking up pennies in front of a steamroller' (negative-EV / 5:1 risk-reward spreads).
2. Auto-switches to Bull Call Debit Spreads (Max Profit > Max Loss) when VRP < 1.05 (cheap implied volatility).
3. Replaces 2x credit stop-loss with institutional 50% TP / 1.0x Credit SL (or +75% TP / -50% SL for Debits).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import load_settings, resolve_path
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger, retry_call, safe_read_csv, safe_read_json

LOG = get_logger("options.scanner")


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_prob_above(spot: float, level: float, t_years: float, iv: float, r: float = 0.042) -> float:
    """Black-Scholes risk-neutral probability Prob(S_T > level) in percent [0, 100]."""
    if spot <= 0 or level <= 0 or t_years <= 0 or iv <= 0.01:
        return 50.0
    vol_sqrt_t = iv * math.sqrt(t_years)
    d2 = (math.log(spot / level) + (r - 0.5 * iv * iv) * t_years) / vol_sqrt_t
    return round(_norm_cdf(d2) * 100.0, 1)


def bs_greeks(spot: float, strike: float, t_years: float, iv: float, r: float = 0.042, opt_type: str = "put") -> dict[str, float]:
    """Computes Black-Scholes Delta, daily Theta, and OTM Probability of Profit."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or iv <= 0.01:
        return {"delta": 0.0, "theta_day": 0.0, "pop": 50.0}
    vol_sqrt_t = iv * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    if opt_type == "put":
        delta = _norm_cdf(d1) - 1.0
        theta_ann = -(spot * _norm_pdf(d1) * iv) / (2.0 * math.sqrt(t_years)) + r * strike * math.exp(-r * t_years) * _norm_cdf(-d2)
        pop = _norm_cdf(d2) * 100.0  # Prob(S_T > K)
    else:
        delta = _norm_cdf(d1)
        theta_ann = -(spot * _norm_pdf(d1) * iv) / (2.0 * math.sqrt(t_years)) - r * strike * math.exp(-r * t_years) * _norm_cdf(d2)
        pop = _norm_cdf(-d2) * 100.0  # Prob(S_T < K)
    return {
        "delta": round(delta, 3),
        "theta_day": round(theta_ann / 365.0, 4),
        "pop": round(pop, 1),
    }


def compute_hv_stats(ohlcv: pd.DataFrame) -> dict[str, float]:
    df = ohlcv.sort_values("trade_date").copy()
    log_ret = np.log(df["close"] / df["close"].shift(1)).dropna()
    hv20_series = log_ret.rolling(20).std() * math.sqrt(252.0)
    hv60_series = log_ret.rolling(60).std() * math.sqrt(252.0)
    hv20 = float(hv20_series.iloc[-1]) if not hv20_series.dropna().empty else 0.30
    hv60 = float(hv60_series.iloc[-1]) if not hv60_series.dropna().empty else 0.30

    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [
            (df["high"] - df["low"]),
            (df["high"] - prev_c).abs(),
            (df["low"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14 = float(tr.rolling(14).mean().iloc[-1]) if len(df) >= 15 and pd.notna(tr.rolling(14).mean().iloc[-1]) else float(df["close"].iloc[-1] * 0.03)

    tail_1y = hv20_series.dropna().tail(252)
    if len(tail_1y) > 20 and (tail_1y.max() - tail_1y.min()) > 1e-6:
        hv_rank = float(((hv20 - tail_1y.min()) / (tail_1y.max() - tail_1y.min())) * 100.0)
    else:
        hv_rank = 50.0
    return {
        "hv20": round(hv20 * 100.0, 1),
        "hv60": round(hv60 * 100.0, 1),
        "hv_rank": round(hv_rank, 1),
        "atr14": round(atr14, 2),
    }


def _is_third_friday(dt: datetime) -> bool:
    return dt.weekday() == 4 and 15 <= dt.day <= 21


def _pick_expiry(expirations: tuple[str, ...], today: datetime, min_dte: int = 25, max_dte: int = 55, ideal_dte: int = 42) -> tuple[str, int] | None:
    monthly_best = None
    monthly_dist = 9999
    weekly_best = None
    weekly_dist = 9999
    fallback = None
    fallback_dist = 9999
    for exp in expirations:
        try:
            dt = datetime.strptime(exp, "%Y-%m-%d")
        except ValueError:
            continue
        dte = (dt - today).days
        if dte < 14:
            continue
        dist = abs(dte - ideal_dte)
        if min_dte <= dte <= max_dte:
            if _is_third_friday(dt) and dist < monthly_dist:
                monthly_best = (exp, dte)
                monthly_dist = dist
            elif dist < weekly_dist:
                weekly_best = (exp, dte)
                weekly_dist = dist
        if dist < fallback_dist:
            fallback = (exp, dte)
            fallback_dist = dist
    return monthly_best or weekly_best or fallback


def _option_mid(row: pd.Series) -> float:
    bid = float(row.get("bid", 0) or 0)
    ask = float(row.get("ask", 0) or 0)
    last = float(row.get("lastPrice", 0) or 0)
    if bid > 0 and ask > 0 and ask >= bid:
        if (ask - bid) <= max(0.50, bid * 0.60):
            return round((bid + ask) / 2.0, 2)
        return round(bid + (ask - bid) * 0.25, 2)
    if bid > 0:
        return round(bid, 2)
    return round(last, 2) if (int(row.get("openInterest") or 0) >= 50 and last > 0) else 0.0


def _pick_by_delta(
    df: pd.DataFrame,
    spot: float,
    t_years: float,
    target_abs_delta: float,
    opt_type: str,
    hv_fallback: float,
    allow_itm: bool = False,
) -> dict[str, Any] | None:
    if df is None or df.empty:
        return None
    work = df.copy()
    if not allow_itm:
        if opt_type == "put":
            work = work[work["strike"] <= spot * 1.01]
        else:
            work = work[work["strike"] >= spot * 0.99]
    else:
        work = work[(work["strike"] >= spot * 0.80) & (work["strike"] <= spot * 1.25)]
    if work.empty:
        return None

    best_diff = 999.0
    best_info: dict[str, Any] | None = None

    for _, row in work.iterrows():
        strike = float(row["strike"])
        mid = _option_mid(row)
        bid = float(row.get("bid", 0) or 0)
        ask = float(row.get("ask", 0) or 0)
        oi = int(row["openInterest"]) if pd.notna(row.get("openInterest")) else 0
        if mid <= 0.05 or (bid <= 0 and oi < 50):
            continue
        iv = float(row.get("impliedVolatility", 0) or 0)
        if iv < 0.12 or iv > 2.5:
            iv = hv_fallback
        g = bs_greeks(spot, strike, t_years, iv, opt_type=opt_type)
        diff = abs(abs(g["delta"]) - target_abs_delta)
        if diff < best_diff:
            best_diff = diff
            best_info = {
                "strike": strike,
                "bid": round(bid, 2),
                "ask": round(ask, 2),
                "mid": mid,
                "iv_pct": round(iv * 100.0, 1),
                "delta": g["delta"],
                "theta_day": g["theta_day"],
                "pop": g["pop"],
                "oi": oi,
                "vol": int(row["volume"]) if pd.notna(row.get("volume")) else 0,
                "contract": str(row.get("contractSymbol", "")),
            }
    return best_info


def _pick_wing(
    df: pd.DataFrame,
    short_strike: float,
    spot: float,
    t_years: float,
    opt_type: str,
    hv_fallback: float,
    width_frac: float = 0.08,
) -> dict[str, Any] | None:
    """Picks a protective wing with tighter institutional width (~6-10% of spot) to improve credit-to-width."""
    if df is None or df.empty:
        return None
    desired_width = max(1.0, min(10.0, round((spot * width_frac) * 2.0) / 2.0))
    target_strike = short_strike - desired_width if opt_type == "put" else short_strike + desired_width
    work = df[df["strike"] < short_strike] if opt_type == "put" else df[df["strike"] > short_strike]
    if work.empty:
        return None

    best_info = None
    best_dist = 9999.0
    for _, row in work.iterrows():
        strike = float(row["strike"])
        width = abs(strike - short_strike)
        if width < 1.0 or width > max(10.0, spot * 0.20):
            continue
        mid = _option_mid(row)
        bid = float(row.get("bid", 0) or 0)
        ask = float(row.get("ask", 0) or 0)
        oi = int(row["openInterest"]) if pd.notna(row.get("openInterest")) else 0
        if mid <= 0.01 and ask <= 0.02:
            continue
        if mid <= 0.01 and ask > 0:
            mid = round(ask, 2)
        dist = abs(strike - target_strike)
        if dist < best_dist:
            best_dist = dist
            iv = float(row.get("impliedVolatility", 0) or 0)
            if iv < 0.12 or iv > 2.5:
                iv = hv_fallback
            g = bs_greeks(spot, strike, t_years, iv, opt_type=opt_type)
            best_info = {
                "strike": strike,
                "bid": round(bid, 2),
                "ask": round(ask, 2),
                "mid": mid,
                "iv_pct": round(iv * 100.0, 1),
                "delta": g["delta"],
                "theta_day": g["theta_day"],
                "pop": g["pop"],
                "oi": oi,
                "vol": int(row["volume"]) if pd.notna(row.get("volume")) else 0,
                "contract": str(row.get("contractSymbol", "")),
            }
    return best_info


def _credit_ev(credit_1c: float, max_risk_1c: float, pop_be: float) -> dict[str, float]:
    """Computes Reward:Risk, breakeven win rate, and managed EV (50% TP / 1.0x Credit SL)."""
    rr = round(credit_1c / max_risk_1c, 2) if max_risk_1c > 0 else 0.0
    be_wr = round((max_risk_1c / (credit_1c + max_risk_1c)) * 100.0, 1) if (credit_1c + max_risk_1c) > 0 else 50.0
    tp_1c = round(credit_1c * 0.50, 1)
    sl_1c = round(min(credit_1c * 1.00, max_risk_1c), 1)
    # Empirical probability of hitting 50% TP before 1.0x SL is modestly higher than expiration POP
    p_win_managed = min(0.88, max(0.30, (pop_be + 6.0) / 100.0))
    ev_managed = round(p_win_managed * tp_1c - (1.0 - p_win_managed) * sl_1c, 1)
    ev_expiry = round((pop_be / 100.0) * credit_1c - (1.0 - pop_be / 100.0) * max_risk_1c, 1)
    return {
        "reward_risk_ratio": rr,
        "breakeven_win_rate": be_wr,
        "managed_tp_1c": tp_1c,
        "managed_sl_1c": sl_1c,
        "managed_ev_1c": ev_managed,
        "expiry_ev_1c": ev_expiry,
    }


def _build_bull_call_debit_spread(
    calls: pd.DataFrame,
    spot: float,
    t_years: float,
    dte: int,
    hv_fallback: float,
) -> dict[str, Any] | None:
    """Constructs an asymmetric positive-skew Bull Call Debit Spread (Max Profit > Max Loss, R:R >= 1.10x)."""
    if calls is None or calls.empty:
        return None
    best: dict[str, Any] | None = None
    best_score = -9999.0

    # Try ATM/slightly-ITM long calls (55Δ, 50Δ, 45Δ) paired with OTM short calls (28Δ, 22Δ)
    for long_d in (0.55, 0.50, 0.45):
        lc = _pick_by_delta(calls, spot, t_years, long_d, "call", hv_fallback, allow_itm=True)
        if not lc:
            continue
        for wf in (0.08, 0.12, 0.06):
            sc = _pick_wing(calls, lc["strike"], spot, t_years, "call", hv_fallback, width_frac=wf)
            if not sc or sc["strike"] <= lc["strike"]:
                continue
            width = round(sc["strike"] - lc["strike"], 2)
            debit = round(lc["mid"] - sc["mid"], 2)
            # Require debit between 22% and 47% of width -> guarantees Max Profit > Max Loss (R:R >= 1.13x)
            if debit < max(0.15, width * 0.22) or debit > width * 0.47:
                continue
            max_profit = round(width - debit, 2)
            if max_profit <= debit * 1.08:
                continue
            debit_1c = round(debit * 100.0, 2)
            max_profit_1c = round(max_profit * 100.0, 2)
            rr = round(max_profit_1c / debit_1c, 2)
            be = round(lc["strike"] + debit, 2)
            iv_eff = max(0.15, (lc["iv_pct"] + sc["iv_pct"]) / 200.0)
            pop_be = bs_prob_above(spot, be, t_years, iv_eff)
            if pop_be < 34.0:
                continue
            # Institutional debit management: +75% of max profit TP / -50% debit SL
            tp_1c = round(max_profit_1c * 0.75, 1)
            sl_1c = round(debit_1c * 0.50, 1)
            p_win_m = min(0.75, max(0.32, (pop_be + 4.0) / 100.0))
            ev_m = round(p_win_m * tp_1c - (1.0 - p_win_m) * sl_1c, 1)
            ev_exp = round((pop_be / 100.0) * max_profit_1c - (1.0 - pop_be / 100.0) * debit_1c, 1)
            roc = round((max_profit_1c / debit_1c) * 100.0, 1)
            ann = round(roc * (365.0 / dte), 1)
            be_wr = round((debit_1c / (max_profit_1c + debit_1c)) * 100.0, 1)

            score = ev_m + rr * 15.0 + (pop_be - be_wr) * 2.0
            if score > best_score:
                best_score = score
                best = {
                    "long_strike": lc["strike"],
                    "short_strike": sc["strike"],
                    "width": width,
                    "debit_per_share": debit,
                    "debit_1c": debit_1c,
                    "max_risk_1c": debit_1c,
                    "max_profit_1c": max_profit_1c,
                    "reward_risk_ratio": rr,
                    "breakeven_win_rate": be_wr,
                    "roc_pct": roc,
                    "ann_yield_pct": ann,
                    "pop": pop_be,
                    "breakeven": be,
                    "managed_tp_1c": tp_1c,
                    "managed_sl_1c": sl_1c,
                    "managed_ev_1c": ev_m,
                    "expiry_ev_1c": ev_exp,
                    "long_oi": lc["oi"],
                    "short_oi": sc["oi"],
                }
    return best


def scan_symbol_options(
    symbol: str,
    screen_row: dict[str, Any],
    bt_row: dict[str, Any],
    funda_row: dict[str, Any],
    hv_stats: dict[str, float],
    today: datetime,
) -> dict[str, Any]:
    import yfinance as yf  # type: ignore

    spot = float(screen_row["close"])
    ma50 = float(screen_row["ma50"])
    ma200 = float(screen_row["ma200"])
    pct_ma50 = float(screen_row["pct_above_ma50"])
    passed = bool(screen_row["passed"])
    mf_score = float(screen_row["mf_score"]) if pd.notna(screen_row.get("mf_score")) else 0.0
    dip_signal = str(screen_row.get("dip_signal") or "NONE")
    rsi14 = float(screen_row["rsi14"]) if pd.notna(screen_row.get("rsi14")) else 50.0
    sharpe_2y = float(bt_row.get("sharpe_ratio", 0.0))
    ret_2y = float(bt_row.get("total_return", 0.0))
    max_dd = float(bt_row.get("max_drawdown", 0.0))
    next_earn = funda_row.get("next_earnings_date")
    div_yield = funda_row.get("dividend_yield")

    tk = yf.Ticker(symbol)
    exps = retry_call(
        lambda: tuple(tk.options or ()),
        max_attempts=3,
        base_delay=1.2,
        label=f"options.expirations:{symbol}",
        logger=LOG,
    )
    picked = _pick_expiry(exps, today)
    if not picked:
        return {"symbol": symbol, "status": "no_options"}
    expiry, dte = picked
    t_years = max(dte, 1) / 365.0

    chain = retry_call(
        lambda: tk.option_chain(expiry),
        max_attempts=3,
        base_delay=1.2,
        label=f"options.chain:{symbol}:{expiry}",
        logger=LOG,
    )
    hv_fallback = max(0.18, hv_stats["hv60"] / 100.0)

    # Core legs for Wheel / Covered Call
    short_put = _pick_by_delta(chain.puts, spot, t_years, 0.23, "put", hv_fallback)
    short_call = _pick_by_delta(chain.calls, spot, t_years, 0.22, "call", hv_fallback)

    if not short_put:
        return {"symbol": symbol, "status": "no_valid_put"}

    # Check if earnings falls before expiration
    earnings_before_exp = False
    if next_earn and isinstance(next_earn, str) and len(next_earn) >= 10:
        try:
            ed_dt = datetime.strptime(next_earn[:10], "%Y-%m-%d")
            exp_dt = datetime.strptime(expiry, "%Y-%m-%d")
            earnings_before_exp = today <= ed_dt <= exp_dt
        except ValueError:
            pass

    iv_pct = short_put["iv_pct"]
    vrp_ratio = round(iv_pct / max(10.0, hv_stats["hv20"]), 2)
    high_vol = iv_pct >= 45.0 or abs(max_dd) >= 30.0
    iv_rich = vrp_ratio >= 1.05
    iv_cheap = vrp_ratio < 1.05

    # 1) Cash-Secured Put (Wheel) — distinguish full assignment collateral vs practical 2x ATR stop risk
    csp_credit_sh = short_put["mid"]
    csp_credit_1c = round(csp_credit_sh * 100.0, 2)
    csp_collateral = round(short_put["strike"] * 100.0, 2)
    csp_roc = round((csp_credit_1c / csp_collateral) * 100.0, 2) if csp_collateral > 0 else 0.0
    csp_ann = round(csp_roc * (365.0 / dte), 1)
    csp_breakeven = round(short_put["strike"] - csp_credit_sh, 2)
    csp_buffer_pct = round(((spot - csp_breakeven) / spot) * 100.0, 1)
    csp_pop_be = bs_prob_above(spot, csp_breakeven, t_years, max(0.15, iv_pct / 100.0))
    csp_atr_risk_1c = round(max(csp_credit_1c * 1.5, hv_stats["atr14"] * 2.0 * 100.0), 2)
    csp_ev = _credit_ev(csp_credit_1c, csp_atr_risk_1c, csp_pop_be)

    # 2) Bull Put Credit Spread (PCS) — optimize for credit-to-width (>=25-33%) & Managed EV
    pcs_data = None
    best_pcs_score = -9999.0
    for sd in (0.25, 0.30, 0.22):
        sp_cand = short_put if sd == 0.25 else _pick_by_delta(chain.puts, spot, t_years, sd, "put", hv_fallback)
        if not sp_cand:
            continue
        for wf in (0.07, 0.10, 0.05):
            lp_cand = _pick_wing(chain.puts, sp_cand["strike"], spot, t_years, "put", hv_fallback, width_frac=wf)
            if not lp_cand or sp_cand["strike"] <= lp_cand["strike"]:
                continue
            width = round(sp_cand["strike"] - lp_cand["strike"], 2)
            net_credit = round(sp_cand["mid"] - lp_cand["mid"], 2)
            if net_credit < 0.15 or net_credit > width * 0.52:
                continue
            ctw_pct = round((net_credit / width) * 100.0, 1)
            if ctw_pct < 20.0:
                continue
            credit_1c = round(net_credit * 100.0, 2)
            max_risk_1c = round(max(0.05, width - net_credit) * 100.0, 2)
            pcs_be = round(sp_cand["strike"] - net_credit, 2)
            pop_be = bs_prob_above(spot, pcs_be, t_years, max(0.15, sp_cand["iv_pct"] / 100.0))
            ev_m = _credit_ev(credit_1c, max_risk_1c, pop_be)
            pcs_roc = round((credit_1c / max_risk_1c) * 100.0, 1)
            sc_val = ev_m["managed_ev_1c"] + (ctw_pct - 25.0) * 1.5
            if sc_val > best_pcs_score:
                best_pcs_score = sc_val
                pcs_data = {
                    "short_strike": sp_cand["strike"],
                    "long_strike": lp_cand["strike"],
                    "width": width,
                    "credit_per_share": net_credit,
                    "credit_to_width_pct": ctw_pct,
                    "credit_1c": credit_1c,
                    "max_risk_1c": max_risk_1c,
                    "roc_pct": pcs_roc,
                    "ann_yield_pct": round(pcs_roc * (365.0 / dte), 1),
                    "pop": pop_be,
                    "breakeven": pcs_be,
                    **ev_m,
                }

    # 3) Iron Condor (IC) — exact Black-Scholes in-range POP & credit-to-width check
    ic_data = None
    if pcs_data and short_call:
        long_call = _pick_wing(chain.calls, short_call["strike"], spot, t_years, "call", hv_fallback, width_frac=0.08)
        if long_call and long_call["strike"] > short_call["strike"]:
            call_width = round(long_call["strike"] - short_call["strike"], 2)
            call_credit = round(short_call["mid"] - long_call["mid"], 2)
            if 0.08 <= call_credit <= call_width * 0.50:
                total_credit = round(pcs_data["credit_per_share"] + call_credit, 2)
                max_wing = max(pcs_data["width"], call_width)
                ctw_pct = round((total_credit / max_wing) * 100.0, 1)
                if 24.0 <= ctw_pct <= 60.0:
                    ic_credit_1c = round(total_credit * 100.0, 2)
                    ic_max_risk = round(max(0.10, max_wing - total_credit) * 100.0, 2)
                    ic_roc = round((ic_credit_1c / ic_max_risk) * 100.0, 1)
                    put_be = round(pcs_data["short_strike"] - total_credit, 2)
                    call_be = round(short_call["strike"] + total_credit, 2)
                    iv_eff = max(0.15, (iv_pct + short_call["iv_pct"]) / 200.0)
                    p_above_put = bs_prob_above(spot, put_be, t_years, iv_eff)
                    p_above_call = bs_prob_above(spot, call_be, t_years, iv_eff)
                    ic_pop = round(max(25.0, min(90.0, p_above_put - p_above_call)), 1)
                    ev_ic = _credit_ev(ic_credit_1c, ic_max_risk, ic_pop)
                    ic_data = {
                        "put_short": pcs_data["short_strike"],
                        "put_long": pcs_data["long_strike"],
                        "call_short": short_call["strike"],
                        "call_long": long_call["strike"],
                        "credit_per_share": total_credit,
                        "credit_to_width_pct": ctw_pct,
                        "credit_1c": ic_credit_1c,
                        "max_risk_1c": ic_max_risk,
                        "roc_pct": ic_roc,
                        "ann_yield_pct": round(ic_roc * (365.0 / dte), 1),
                        "pop": ic_pop,
                        "profit_range": f"${put_be} – ${call_be}",
                        **ev_ic,
                    }

    # 4) Bull Call Debit Spread (BCS) — Positive-Skew (Max Profit > Max Loss!)
    bcs_data = _build_bull_call_debit_spread(chain.calls, spot, t_years, dte, hv_fallback)

    # =========================================================================
    # v3 Institutional Regime Routing (VRP x S4 Multi-Factor x S5 Dip x EV Gate)
    # =========================================================================
    bullish_or_dip = passed or mf_score >= 0.12 or dip_signal != "NONE" or (pct_ma50 >= -2.5 and spot >= ma200 * 0.96)
    ic_healthy = bool(ic_data and ic_data["credit_to_width_pct"] >= 30.0 and ic_data["managed_ev_1c"] > 0 and ic_data["pop"] >= 50.0)
    pcs_healthy = bool(pcs_data and pcs_data["credit_to_width_pct"] >= 28.0 and pcs_data["managed_ev_1c"] > 0)
    bcs_healthy = bool(bcs_data and bcs_data["reward_risk_ratio"] >= 1.15 and bcs_data["managed_ev_1c"] > 0)

    if iv_cheap and bullish_or_dip and bcs_healthy:
        rec_strategy = "Bull Call Debit Spread"
        rec_zh = "牛市認購借方價差（賺多過蝕・低IV順勢）"
        rec_reason = (
            f"引伸波幅低於實際波幅（VRP {vrp_ratio:.2f}x < 1.05），賣出期權收金偏低反而不划算；"
            f"改用買方牛市價差鎖定最大虧損 ${bcs_data['max_risk_1c']:.0f}，博取最高利潤 ${bcs_data['max_profit_1c']:.0f}"
            f"（賺賠比 {bcs_data['reward_risk_ratio']:.2f}:1，真正賺多過蝕！4維評分 {mf_score:+.2f}）。"
        )
    elif iv_rich and bullish_or_dip:
        if high_vol and pcs_healthy:
            rec_strategy = "Bull Put Spread"
            rec_zh = "牛市認沽價差（高VRP限定風險收金）"
            rec_reason = (
                f"IV 溢價充足（VRP {vrp_ratio:.2f}x）且技術/多因子偏強（4維 {mf_score:+.2f}）；"
                f"收金佔價差寬度 {pcs_data['credit_to_width_pct']}%（賺賠比 {pcs_data['reward_risk_ratio']:.2f}:1），"
                f"配 50% 止盈 / 1.0x 止蝕具正預期值（+${pcs_data['managed_ev_1c']:.0f}/張）。"
            )
        else:
            rec_strategy = "Cash-Secured Put (Wheel)"
            rec_zh = "現金擔保賣出認沽（Wheel 折讓接貨收租）"
            dip_note = "並觸發 S5 超賣反彈共鳴，" if dip_signal != "NONE" else ""
            rec_reason = (
                f"IV 溢價合理（VRP {vrp_ratio:.2f}x），{dip_note}距 MA50 {pct_ma50:+.1f}%；"
                f"賣出 ~23Δ Put（POP {csp_pop_be}%），折讓 {csp_buffer_pct}% 接貨，實務 2x ATR 風控預期值 +${csp_ev['managed_ev_1c']:.0f}/張。"
            )
    elif iv_rich and ic_healthy and -12.0 < pct_ma50 < -2.0:
        rec_strategy = "Iron Condor"
        rec_zh = "鐵鷹價差（高VRP區間雙邊收租）"
        rec_reason = (
            f"VRP 高達 {vrp_ratio:.2f}x 且股價於 MA50 下方溫和整固（{pct_ma50:+.1f}%）；"
            f"收金佔翼寬 {ic_data['credit_to_width_pct']}%（達 1/3 機構門檻，賺賠比 {ic_data['reward_risk_ratio']:.2f}:1），"
            f"配 50% 止盈 / 1.0x 止蝕管理預期值 +${ic_data['managed_ev_1c']:.0f}/張。"
        )
    elif bcs_healthy and (dip_signal != "NONE" or (iv_cheap and pct_ma50 > -15.0)):
        rec_strategy = "Bull Call Debit Spread"
        rec_zh = "牛市認購借方價差（賺多過蝕・反彈博弈）"
        rec_reason = (
            f"IV 偏平（VRP {vrp_ratio:.2f}x）且短線超賣/調整（RSI {rsi14:.1f}），賣方收金風報比差；"
            f"以買方價差限定小額風險 ${bcs_data['max_risk_1c']:.0f} 博取 ${bcs_data['max_profit_1c']:.0f}"
            f"（賺賠比 {bcs_data['reward_risk_ratio']:.2f}:1）。"
        )
    elif pcs_healthy:
        rec_strategy = "Bull Put Spread (Defensive)"
        rec_zh = "防禦性牛市認沽價差（控險收金）"
        rec_reason = (
            f"收金佔翼寬 {pcs_data['credit_to_width_pct']}%、管理預期值 +${pcs_data['managed_ev_1c']:.0f}/張；"
            f"惟趨勢仍處調整（距 MA50 {pct_ma50:+.1f}%），嚴格執行 1.0x 期權金止蝕。"
        )
    else:
        rec_strategy = "Cash-Secured Put (Wheel)"
        rec_zh = "現金擔保賣出認沽（低位收息觀察）"
        rec_reason = (
            f"現階段價差收金佔比偏低或 VRP 僅 {vrp_ratio:.2f}x（價差風報比不佳），"
            f"僅建議以極輕倉或等待 IV 拉升／站穩 MA50 後再執行。"
        )

    # Select headline metrics cleanly (keeping backward-compatible keys!)
    if rec_strategy.startswith("Bull Call Debit") and bcs_data:
        primary_payoff_type = "DEBIT_ASYM"
        primary_credit = bcs_data["max_profit_1c"]  # Headline max profit per contract
        primary_capital = bcs_data["max_risk_1c"]   # Net debit = max loss
        primary_roc = bcs_data["roc_pct"]
        primary_ann = bcs_data["ann_yield_pct"]
        primary_pop = bcs_data["pop"]
        primary_rr = bcs_data["reward_risk_ratio"]
        primary_ev = bcs_data["managed_ev_1c"]
        primary_tp = bcs_data["managed_tp_1c"]
        primary_sl = bcs_data["managed_sl_1c"]
        primary_legs = f"Buy ${bcs_data['long_strike']}C / Sell ${bcs_data['short_strike']}C ({expiry}) @ ${bcs_data['debit_per_share']}dr"
    elif rec_strategy.startswith("Iron Condor") and ic_data:
        primary_payoff_type = "CREDIT_INCOME"
        primary_credit = ic_data["credit_1c"]
        primary_capital = ic_data["max_risk_1c"]
        primary_roc = ic_data["roc_pct"]
        primary_ann = ic_data["ann_yield_pct"]
        primary_pop = ic_data["pop"]
        primary_rr = ic_data["reward_risk_ratio"]
        primary_ev = ic_data["managed_ev_1c"]
        primary_tp = ic_data["managed_tp_1c"]
        primary_sl = ic_data["managed_sl_1c"]
        primary_legs = f"Put {ic_data['put_long']}/{ic_data['put_short']} + Call {ic_data['call_short']}/{ic_data['call_long']} ({expiry})"
    elif rec_strategy.startswith("Bull Put") and pcs_data:
        primary_payoff_type = "CREDIT_INCOME"
        primary_credit = pcs_data["credit_1c"]
        primary_capital = pcs_data["max_risk_1c"]
        primary_roc = pcs_data["roc_pct"]
        primary_ann = pcs_data["ann_yield_pct"]
        primary_pop = pcs_data["pop"]
        primary_rr = pcs_data["reward_risk_ratio"]
        primary_ev = pcs_data["managed_ev_1c"]
        primary_tp = pcs_data["managed_tp_1c"]
        primary_sl = pcs_data["managed_sl_1c"]
        primary_legs = f"Sell ${pcs_data['short_strike']}P / Buy ${pcs_data['long_strike']}P ({expiry})"
    else:
        primary_payoff_type = "CREDIT_WHEEL"
        primary_credit = csp_credit_1c
        primary_capital = csp_collateral
        primary_roc = csp_roc
        primary_ann = csp_ann
        primary_pop = csp_pop_be
        primary_rr = csp_ev["reward_risk_ratio"]
        primary_ev = csp_ev["managed_ev_1c"]
        primary_tp = csp_ev["managed_tp_1c"]
        primary_sl = csp_ev["managed_sl_1c"]
        primary_legs = f"Sell {expiry} ${short_put['strike']}P @ ${short_put['mid']}"

    # Strict v3 EV & Risk-Reward Tiering
    if earnings_before_exp:
        tier = "TIER_3"
    elif primary_payoff_type == "DEBIT_ASYM":
        if primary_rr >= 1.15 and primary_ev > 0 and bullish_or_dip:
            tier = "TIER_1"
        elif primary_ev > 0:
            tier = "TIER_2"
        else:
            tier = "TIER_3"
    elif primary_payoff_type == "CREDIT_INCOME":
        ctw = ic_data["credit_to_width_pct"] if rec_strategy.startswith("Iron Condor") and ic_data else (pcs_data["credit_to_width_pct"] if pcs_data else 0.0)
        if iv_rich and ctw >= 28.0 and primary_ev > 0 and primary_pop >= 52.0:
            tier = "TIER_1"
        elif primary_ev > 0 and ctw >= 22.0:
            tier = "TIER_2"
        else:
            tier = "TIER_3"
    else:  # CREDIT_WHEEL
        if bullish_or_dip and vrp_ratio >= 0.95 and primary_ann >= 15.0 and primary_ev > 0 and short_put["oi"] >= 100:
            tier = "TIER_1"
        elif primary_ev > 0 and primary_ann >= 12.0:
            tier = "TIER_2"
        else:
            tier = "TIER_3"

    return {
        "symbol": symbol,
        "name": screen_row["name"],
        "status": "ok",
        "tier": tier,
        "spot": round(spot, 2),
        "ma50": round(ma50, 2),
        "pct_ma50": round(pct_ma50, 2),
        "passed_screen": passed,
        "mf_score": round(mf_score, 3),
        "dip_signal": dip_signal,
        "rsi14": round(rsi14, 1),
        "sharpe_2y": sharpe_2y,
        "ret_2y": ret_2y,
        "expiry": expiry,
        "dte": dte,
        "earnings_date": next_earn if isinstance(next_earn, str) else None,
        "earnings_before_exp": earnings_before_exp,
        "div_yield_pct": round(float(div_yield), 2) if (div_yield is not None and pd.notna(div_yield)) else None,
        "hv20": hv_stats["hv20"],
        "hv60": hv_stats["hv60"],
        "hv_rank": hv_stats["hv_rank"],
        "iv_pct": iv_pct,
        "vrp_ratio": vrp_ratio,
        "rec_strategy": rec_strategy,
        "rec_zh": rec_zh,
        "rec_reason": rec_reason,
        "primary_payoff_type": primary_payoff_type,
        "primary_legs": primary_legs,
        "primary_credit_1c": primary_credit,
        "primary_capital_1c": primary_capital,
        "primary_roc_pct": primary_roc,
        "primary_ann_yield_pct": primary_ann,
        "primary_pop": primary_pop,
        "primary_rr_ratio": primary_rr,
        "primary_ev_1c": primary_ev,
        "primary_tp_1c": primary_tp,
        "primary_sl_1c": primary_sl,
        "csp": {
            "strike": short_put["strike"],
            "bid": short_put["bid"],
            "ask": short_put["ask"],
            "mid": short_put["mid"],
            "delta": short_put["delta"],
            "theta_day": short_put["theta_day"],
            "pop": csp_pop_be,
            "oi": short_put["oi"],
            "credit_1c": csp_credit_1c,
            "collateral_1c": csp_collateral,
            "atr_risk_1c": csp_atr_risk_1c,
            "roc_pct": csp_roc,
            "ann_yield_pct": csp_ann,
            "breakeven": csp_breakeven,
            "buffer_pct": csp_buffer_pct,
            **csp_ev,
        },
        "covered_call": {
            "strike": short_call["strike"],
            "mid": short_call["mid"],
            "delta": short_call["delta"],
            "credit_1c": round(short_call["mid"] * 100.0, 2),
            "ann_yield_pct": round(((short_call["mid"] / spot) * 100.0) * (365.0 / dte), 1),
            "oi": short_call["oi"],
        } if short_call else None,
        "pcs": pcs_data,
        "iron_condor": ic_data,
        "bcs": bcs_data,
    }


def run_options_scan(settings: dict[str, Any], symbols: list[str], run_date: str | None = None) -> dict[str, Any]:
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")
    today = datetime.strptime(date_str, "%Y-%m-%d")
    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )

    sc_df = safe_read_csv(resolve_path(settings, "screening_dir") / f"screening_full_{date_str}.csv")
    if sc_df.empty:
        raise FileNotFoundError(f"Screening output missing or empty for {date_str}")
    sc_df = sc_df.set_index("symbol")
    bt_raw = safe_read_json(resolve_path(settings, "backtest_dir") / f"backtest_{date_str}.json", default={}).get("results", [])
    bt_map = {r["symbol"]: r for r in bt_raw}
    fu_df = safe_read_csv(resolve_path(settings, "csv_dir") / "fundamentals_latest.csv")
    fu_df = fu_df.set_index("symbol") if not fu_df.empty else pd.DataFrame()

    hv_map = {sym: compute_hv_stats(storage.get_ohlcv(sym)) for sym in symbols}

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = {}
        for sym in symbols:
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
                    hv_map[sym],
                    today,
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

    payload = {"run_date": date_str, "count": len(results), "errors": errors, "results": results}
    atomic_write_json(out_json, payload)

    flat = [
        {
            "symbol": r["symbol"],
            "tier": r["tier"],
            "spot": r["spot"],
            "mf_score": r["mf_score"],
            "dip_signal": r["dip_signal"],
            "expiry": r["expiry"],
            "dte": r["dte"],
            "iv_pct": r["iv_pct"],
            "hv20": r["hv20"],
            "vrp_ratio": r["vrp_ratio"],
            "rec_strategy": r["rec_strategy"],
            "primary_payoff_type": r["primary_payoff_type"],
            "primary_legs": r["primary_legs"],
            "primary_credit_1c": r["primary_credit_1c"],
            "primary_capital_1c": r["primary_capital_1c"],
            "primary_rr_ratio": r["primary_rr_ratio"],
            "primary_ev_1c": r["primary_ev_1c"],
            "primary_roc_pct": r["primary_roc_pct"],
            "primary_ann_yield_pct": r["primary_ann_yield_pct"],
            "primary_pop": r["primary_pop"],
            "csp_strike": r["csp"]["strike"],
            "csp_mid": r["csp"]["mid"],
            "csp_ann_yield_pct": r["csp"]["ann_yield_pct"],
            "csp_buffer_pct": r["csp"]["buffer_pct"],
            "earnings_before_exp": r["earnings_before_exp"],
        }
        for r in results
    ]
    atomic_write_csv(pd.DataFrame(flat), out_csv, index=False, encoding="utf-8-sig")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Scan live 30-45 DTE option chains for EV-positive strategies.")
    parser.add_argument("--symbols", nargs="*", required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    res = run_options_scan(settings, args.symbols, run_date=args.date)
    print(f"Scanned {res['count']} option chains (errors={len(res['errors'])})")
    for r in res["results"]:
        tag = "MaxP" if r["primary_payoff_type"] == "DEBIT_ASYM" else "Cr"
        print(
            f"{r['tier']} | {r['symbol']:<5} ${r['spot']:<6.2f} | MF {r['mf_score']:+.2f} | IV {r['iv_pct']:>5.1f}% (VRP {r['vrp_ratio']:>4.2f}x) | "
            f"{r['rec_strategy']:<26} | {tag} ${r['primary_credit_1c']:>5.0f} / Risk ${r['primary_capital_1c']:>5.0f} | "
            f"R:R {r['primary_rr_ratio']:>4.2f}x | EV ${r['primary_ev_1c']:>+5.0f} | POP {r['primary_pop']:>4.1f}% | EarnRisk={r['earnings_before_exp']}"
        )


if __name__ == "__main__":
    main()
