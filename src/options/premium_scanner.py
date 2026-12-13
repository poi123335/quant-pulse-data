"""Institutional Volatility Desk Options Engine v4 (30-45 DTE):
Upgrades retail mid-price single-metric scanning to institutional Vol Desk execution standards across ALL 60 US equities:

1. Execution-Realistic Fill Pricing & Bid-Ask Microstructure Gate:
   - Rejects illiquid chains (`spread_pct > max_leg_spread_pct` or low Open Interest).
   - Prices sell legs at `Mid - 15% * Spread` and buy legs at `Mid + 15% * Spread`, deducting round-trip per-leg commissions.
2. Yang-Zhang OHLC Forecast Volatility & Skew-Aware VRP:
   - Compares leg-specific Implied Volatility against `YZ_Forecast = 0.60 * YZ20 + 0.40 * YZ60` and measures 25-Delta Put-Call Skew.
3. 3-Year Empirical Fat-Tail Bootstrap POP (`emp_pop`) vs Black-Scholes (`bs_pop`):
   - Evaluates ~720 historical `DTE`-trading-day rolling return paths per stock to penalize fat-tail crash risk that Gaussian BS misses.
   - Computes Net Execution EV (`managed_ev_1c`) from `conservative_pop = min(bs_pop, 0.55 * bs_pop + 0.45 * emp_pop)`.
4. Full 60-Stock US Coverage + Ex-Dividend Early Assignment & Earnings Embargo Guards:
   - Unlocks tight-spread defined-risk Vertical Spreads (`Bull Call Debit`, `Bull Put Credit`, `Iron Condor`) on all 60 liquid US leaders,
     while automatically restricting `Cash-Secured Put (Wheel)` recommendations to practical underlying prices (`<= $120`).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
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
from src.regime.macro_regime import evaluate_live_macro_regime, yang_zhang_vol_series
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger, retry_call, safe_read_csv, safe_read_json

LOG = get_logger("options.v4_voldesk")


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_prob_above(spot: float, level: float, t_years: float, iv: float, r: float = 0.042) -> float:
    if spot <= 0 or level <= 0 or t_years <= 0 or iv <= 0.01:
        return 50.0
    vol_sqrt_t = iv * math.sqrt(t_years)
    d2 = (math.log(spot / level) + (r - 0.5 * iv * iv) * t_years) / vol_sqrt_t
    return round(_norm_cdf(d2) * 100.0, 1)


def bs_greeks(spot: float, strike: float, t_years: float, iv: float, r: float = 0.042, opt_type: str = "put") -> dict[str, float]:
    if spot <= 0 or strike <= 0 or t_years <= 0 or iv <= 0.01:
        return {"delta": 0.0, "theta_day": 0.0, "pop": 50.0}
    vol_sqrt_t = iv * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    if opt_type == "put":
        delta = _norm_cdf(d1) - 1.0
        theta_ann = -(spot * _norm_pdf(d1) * iv) / (2.0 * math.sqrt(t_years)) + r * strike * math.exp(-r * t_years) * _norm_cdf(-d2)
        pop = _norm_cdf(d2) * 100.0
    else:
        delta = _norm_cdf(d1)
        theta_ann = -(spot * _norm_pdf(d1) * iv) / (2.0 * math.sqrt(t_years)) - r * strike * math.exp(-r * t_years) * _norm_cdf(d2)
        pop = _norm_cdf(-d2) * 100.0
    return {
        "delta": round(delta, 3),
        "theta_day": round(theta_ann / 365.0, 4),
        "pop": round(pop, 1),
    }


def compute_vol_and_empirical_dist(ohlcv: pd.DataFrame) -> dict[str, Any]:
    """Computes Yang-Zhang OHLC Forecast Volatility (YZ20/YZ60), HV Rank, ATR14, and log-close array for Empirical Fat-Tail Bootstrap."""
    df = ohlcv.sort_values("trade_date").copy()
    c = df["close"].astype(float).reset_index(drop=True)
    h = df["high"].astype(float).reset_index(drop=True)
    l = df["low"].astype(float).reset_index(drop=True)

    yz20_s = yang_zhang_vol_series(df, 20)
    yz60_s = yang_zhang_vol_series(df, 60)
    yz20 = float(yz20_s.iloc[-1]) if not yz20_s.dropna().empty else 0.28
    yz60 = float(yz60_s.iloc[-1]) if not yz60_s.dropna().empty else 0.28
    if not np.isfinite(yz20) or yz20 <= 0.01:
        yz20 = 0.28
    if not np.isfinite(yz60) or yz60 <= 0.01:
        yz60 = yz20
    yz_forecast = 0.60 * yz20 + 0.40 * yz60

    prev_c = c.shift(1)
    tr = pd.concat([(h - l), (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    atr14 = float(tr.rolling(14).mean().iloc[-1]) if len(df) >= 15 and pd.notna(tr.rolling(14).mean().iloc[-1]) else float(c.iloc[-1] * 0.03)

    tail_1y = yz20_s.dropna().tail(252)
    if len(tail_1y) > 20 and float(tail_1y.max() - tail_1y.min()) > 1e-6:
        hv_rank = float(((yz20 - float(tail_1y.min())) / float(tail_1y.max() - tail_1y.min())) * 100.0)
    else:
        hv_rank = 50.0

    log_prices = np.log(c.clip(lower=1e-4).values)
    return {
        "hv20": round(yz20 * 100.0, 1),
        "hv60": round(yz60 * 100.0, 1),
        "yz_forecast": round(yz_forecast * 100.0, 1),
        "hv_rank": round(hv_rank, 1),
        "atr14": round(atr14, 2),
        "log_prices": log_prices,
    }


def empirical_prob_above(spot: float, level: float, dte: int, log_prices: np.ndarray) -> float:
    """Computes non-parametric historical fat-tail probability Prob(S_T > level) from real ~3-year rolling DTE returns."""
    h_bars = max(8, int(round(dte * 252.0 / 365.0)))
    if spot <= 0 or level <= 0 or len(log_prices) <= h_bars + 30:
        return 50.0
    rolling_log_rets = log_prices[h_bars:] - log_prices[:-h_bars]
    req_log_ret = math.log(level / spot)
    prob = float(np.mean(rolling_log_rets > req_log_ret)) * 100.0
    return round(prob, 1)


def empirical_prob_between(spot: float, low_lvl: float, high_lvl: float, dte: int, log_prices: np.ndarray) -> float:
    """Computes non-parametric historical fat-tail probability Prob(low_lvl < S_T < high_lvl)."""
    h_bars = max(8, int(round(dte * 252.0 / 365.0)))
    if spot <= 0 or low_lvl <= 0 or high_lvl <= low_lvl or len(log_prices) <= h_bars + 30:
        return 45.0
    rolling_log_rets = log_prices[h_bars:] - log_prices[:-h_bars]
    lo_r = math.log(low_lvl / spot)
    hi_r = math.log(high_lvl / spot)
    prob = float(np.mean((rolling_log_rets > lo_r) & (rolling_log_rets < hi_r))) * 100.0
    return round(prob, 1)


def _conservative_pop(bs_pop: float, emp_pop: float) -> float:
    """Penalizes Gaussian BS POP whenever empirical fat-tail history shows greater tail-breach frequency."""
    return round(min(bs_pop, 0.55 * bs_pop + 0.45 * emp_pop), 1)


def _is_third_friday(dt: datetime) -> bool:
    return dt.weekday() == 4 and 15 <= dt.day <= 21


def _pick_expiry(expirations: tuple[str, ...], today: datetime, min_dte: int = 24, max_dte: int = 54, ideal_dte: int = 38) -> tuple[str, int] | None:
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
        if dte < 16:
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


def _extract_quote(
    row: pd.Series,
    slip_frac: float = 0.15,
    max_spread_pct: float = 14.0,
    min_oi: int = 80,
) -> dict[str, float] | None:
    """Institutional microstructure quote extractor: enforces live Bid/Ask & Open Interest and computes execution-realistic fills."""
    bid = float(row.get("bid", 0) or 0)
    ask = float(row.get("ask", 0) or 0)
    oi = int(row["openInterest"]) if pd.notna(row.get("openInterest")) else 0
    vol = int(row["volume"]) if pd.notna(row.get("volume")) else 0

    if bid <= 0 or ask <= 0 or ask < bid:
        # Weekend / off-hours fallback ONLY if open interest is deep and lastPrice is clean
        last = float(row.get("lastPrice", 0) or 0)
        if oi >= max(200, min_oi * 2) and last >= 0.08:
            est_sp = max(0.02, round(last * 0.06, 2))
            bid = round(max(0.01, last - 0.5 * est_sp), 2)
            ask = round(last + 0.5 * est_sp, 2)
        else:
            return None

    if oi < min_oi and vol < min_oi:
        return None

    mid = 0.5 * (bid + ask)
    if mid < 0.05:
        return None
    spread = ask - bid
    spread_pct = (spread / mid) * 100.0

    # Allow tiny absolute penny spreads ($0.05-$0.08) on inexpensive options; otherwise enforce strict percentage cap
    if spread > 0.08 and spread_pct > max_spread_pct:
        return None

    sell_fill = round(max(bid, mid - slip_frac * spread), 2)
    buy_fill = round(min(ask, mid + slip_frac * spread), 2)
    return {
        "bid": round(bid, 2),
        "ask": round(ask, 2),
        "mid": round(mid, 2),
        "sell_fill": sell_fill,
        "buy_fill": buy_fill,
        "spread_pct": round(spread_pct, 1),
        "oi": oi,
        "vol": vol,
    }


def _pick_by_delta(
    df: pd.DataFrame,
    spot: float,
    t_years: float,
    target_abs_delta: float,
    opt_type: str,
    hv_fallback: float,
    allow_itm: bool = False,
    slip_frac: float = 0.15,
    max_spread_pct: float = 14.0,
    min_oi: int = 80,
) -> dict[str, Any] | None:
    if df is None or df.empty:
        return None
    work = df.copy()
    if not allow_itm:
        work = work[work["strike"] <= spot * 1.01] if opt_type == "put" else work[work["strike"] >= spot * 0.99]
    else:
        work = work[(work["strike"] >= spot * 0.82) & (work["strike"] <= spot * 1.20)]
    if work.empty:
        return None

    best_diff = 999.0
    best_info: dict[str, Any] | None = None

    for _, row in work.iterrows():
        q = _extract_quote(row, slip_frac=slip_frac, max_spread_pct=max_spread_pct, min_oi=min_oi)
        if not q:
            continue
        strike = float(row["strike"])
        iv = float(row.get("impliedVolatility", 0) or 0)
        if iv < 0.10 or iv > 2.50:
            iv = hv_fallback
        g = bs_greeks(spot, strike, t_years, iv, opt_type=opt_type)
        diff = abs(abs(g["delta"]) - target_abs_delta)
        if diff < best_diff:
            best_diff = diff
            best_info = {
                "strike": strike,
                **q,
                "iv_pct": round(iv * 100.0, 1),
                "delta": g["delta"],
                "theta_day": g["theta_day"],
                "pop": g["pop"],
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
    width_frac: float = 0.06,
    slip_frac: float = 0.15,
    max_spread_pct: float = 30.0,
) -> dict[str, Any] | None:
    """Dynamically scales institutional wing width across $12 to $1,500 stocks ($1, $2.5, $5, $10, $20, $50)."""
    if df is None or df.empty:
        return None
    raw_w = spot * width_frac
    if spot < 35:
        desired_width = max(1.0, round(raw_w * 2.0) / 2.0)
    elif spot < 150:
        desired_width = max(2.5, round(raw_w / 2.5) * 2.5)
    elif spot < 750:
        desired_width = max(5.0, min(35.0, round(raw_w / 5.0) * 5.0))
    else:
        desired_width = max(20.0, min(80.0, round(raw_w / 10.0) * 10.0))

    target_strike = short_strike - desired_width if opt_type == "put" else short_strike + desired_width
    work = df[df["strike"] < short_strike] if opt_type == "put" else df[df["strike"] > short_strike]
    if work.empty:
        return None

    best_info = None
    best_dist = 9999.0
    max_allowed_w = max(10.0, spot * 0.14)

    for _, row in work.iterrows():
        strike = float(row["strike"])
        width = abs(strike - short_strike)
        if width < 1.0 or width > max_allowed_w:
            continue
        q = _extract_quote(row, slip_frac=slip_frac, max_spread_pct=max_spread_pct, min_oi=20)
        if not q:
            continue
        dist = abs(strike - target_strike)
        if dist < best_dist:
            best_dist = dist
            iv = float(row.get("impliedVolatility", 0) or 0)
            if iv < 0.10 or iv > 2.50:
                iv = hv_fallback
            g = bs_greeks(spot, strike, t_years, iv, opt_type=opt_type)
            best_info = {
                "strike": strike,
                **q,
                "iv_pct": round(iv * 100.0, 1),
                "delta": g["delta"],
                "theta_day": g["theta_day"],
                "pop": g["pop"],
                "contract": str(row.get("contractSymbol", "")),
            }
    return best_info


def _credit_net_ev(
    exec_credit_1c: float,
    max_risk_1c: float,
    cons_pop: float,
    num_legs: int,
    comm_per_leg: float = 0.65,
) -> dict[str, float]:
    """Computes slippage-and-commission-net Reward:Risk and Managed EV (50% TP / 1.0x Credit SL)."""
    rt_comm = round(num_legs * comm_per_leg * 2.0, 2)
    rr = round(exec_credit_1c / max_risk_1c, 2) if max_risk_1c > 0 else 0.0
    be_wr = round((max_risk_1c / (exec_credit_1c + max_risk_1c)) * 100.0, 1) if (exec_credit_1c + max_risk_1c) > 0 else 50.0
    tp_1c = round(max(1.0, exec_credit_1c * 0.50 - rt_comm), 1)
    sl_1c = round(min(exec_credit_1c * 1.00 + rt_comm, max_risk_1c), 1)
    p_win_managed = min(0.86, max(0.25, (cons_pop + 4.5) / 100.0))
    ev_managed = round(p_win_managed * tp_1c - (1.0 - p_win_managed) * sl_1c, 1)
    ev_expiry = round((cons_pop / 100.0) * (exec_credit_1c - 0.5 * rt_comm) - (1.0 - cons_pop / 100.0) * max_risk_1c, 1)
    return {
        "reward_risk_ratio": rr,
        "breakeven_win_rate": be_wr,
        "managed_tp_1c": tp_1c,
        "managed_sl_1c": sl_1c,
        "managed_ev_1c": ev_managed,
        "expiry_ev_1c": ev_expiry,
        "roundtrip_comm_1c": rt_comm,
    }


def _build_bull_call_debit_spread(
    calls: pd.DataFrame,
    spot: float,
    t_years: float,
    dte: int,
    hv_fallback: float,
    log_prices: np.ndarray,
    slip_frac: float,
    max_spread_pct: float,
    min_oi: int,
    comm_per_leg: float,
) -> dict[str, Any] | None:
    """Slippage-adjusted + Empirical Fat-Tail validated Bull Call Debit Spread (Max Profit > Max Loss)."""
    if calls is None or calls.empty:
        return None
    best: dict[str, Any] | None = None
    best_score = -9999.0
    rt_comm = 2.0 * comm_per_leg * 2.0

    for long_d in (0.55, 0.50, 0.45):
        lc = _pick_by_delta(
            calls, spot, t_years, long_d, "call", hv_fallback,
            allow_itm=True, slip_frac=slip_frac, max_spread_pct=max_spread_pct, min_oi=min_oi,
        )
        if not lc:
            continue
        for wf in (0.05, 0.07, 0.10):
            sc = _pick_wing(calls, lc["strike"], spot, t_years, "call", hv_fallback, width_frac=wf, slip_frac=slip_frac)
            if not sc or sc["strike"] <= lc["strike"]:
                continue
            width = round(sc["strike"] - lc["strike"], 2)
            # Execution-realistic debit: BUY long call near ask, SELL short call near bid!
            exec_debit = round(lc["buy_fill"] - sc["sell_fill"], 2)
            if exec_debit < max(0.15, width * 0.22) or exec_debit > width * 0.47:
                continue
            max_profit = round(width - exec_debit, 2)
            if max_profit <= exec_debit * 1.08:
                continue

            debit_1c = round(exec_debit * 100.0 + 0.5 * rt_comm, 2)
            max_profit_1c = round(max_profit * 100.0 - 0.5 * rt_comm, 2)
            rr = round(max_profit_1c / debit_1c, 2)
            be = round(lc["strike"] + exec_debit, 2)
            iv_eff = max(0.14, (lc["iv_pct"] + sc["iv_pct"]) / 200.0)
            bs_pop = bs_prob_above(spot, be, t_years, iv_eff)
            emp_pop = empirical_prob_above(spot, be, dte, log_prices)
            cons_pop = _conservative_pop(bs_pop, emp_pop)
            if cons_pop < 35.0:
                continue

            tp_1c = round(max_profit_1c * 0.75 - 0.5 * rt_comm, 1)
            sl_1c = round(debit_1c * 0.50 + 0.5 * rt_comm, 1)
            p_win_m = min(0.74, max(0.30, (cons_pop + 3.5) / 100.0))
            ev_m = round(p_win_m * tp_1c - (1.0 - p_win_m) * sl_1c, 1)
            ev_exp = round((cons_pop / 100.0) * max_profit_1c - (1.0 - cons_pop / 100.0) * debit_1c, 1)
            roc = round((max_profit_1c / debit_1c) * 100.0, 1)
            ann = round(roc * (365.0 / dte), 1)
            be_wr = round((debit_1c / (max_profit_1c + debit_1c)) * 100.0, 1)

            score = ev_m + rr * 14.0 + (cons_pop - be_wr) * 1.8
            if score > best_score:
                best_score = score
                best = {
                    "long_strike": lc["strike"],
                    "short_strike": sc["strike"],
                    "width": width,
                    "debit_per_share": exec_debit,
                    "debit_1c": debit_1c,
                    "max_risk_1c": debit_1c,
                    "max_profit_1c": max_profit_1c,
                    "reward_risk_ratio": rr,
                    "breakeven_win_rate": be_wr,
                    "roc_pct": roc,
                    "ann_yield_pct": ann,
                    "pop": cons_pop,
                    "bs_pop": bs_pop,
                    "emp_pop": emp_pop,
                    "avg_spread_pct": round(0.5 * (lc["spread_pct"] + sc["spread_pct"]), 1),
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
    vol_stats: dict[str, Any],
    today: datetime,
    us_regime: str,
    opt_cfg: dict[str, Any],
) -> dict[str, Any]:
    import yfinance as yf  # type: ignore

    spot = float(screen_row["close"])
    ma50 = float(screen_row["ma50"])
    ma200 = float(screen_row["ma200"])
    pct_ma50 = float(screen_row["pct_above_ma50"])
    passed = bool(screen_row["passed"])
    alpha_pct = float(screen_row.get("alpha_percentile", 50.0)) if pd.notna(screen_row.get("alpha_percentile")) else 50.0
    mf_score = float(screen_row["mf_score"]) if pd.notna(screen_row.get("mf_score")) else 0.0
    dip_signal = str(screen_row.get("dip_signal") or "NONE")
    rsi14 = float(screen_row["rsi14"]) if pd.notna(screen_row.get("rsi14")) else 50.0
    sharpe_2y = float(bt_row.get("sharpe_ratio", 0.0))
    ret_2y = float(bt_row.get("total_return", 0.0))

    next_earn = funda_row.get("next_earnings_date")
    ex_div = funda_row.get("ex_dividend_date")
    div_yield = funda_row.get("dividend_yield")

    max_csp_px = float(opt_cfg.get("max_csp_underlying_price", 120.0))
    max_sp_pct = float(opt_cfg.get("max_leg_spread_pct", 12.0))
    min_oi = int(opt_cfg.get("min_leg_open_interest", 100))
    slip_frac = float(opt_cfg.get("slippage_spread_fraction", 0.15))
    comm_leg = float(opt_cfg.get("commission_per_leg_usd", 0.65))

    tk = yf.Ticker(symbol)
    exps = retry_call(
        lambda: tuple(tk.options or ()),
        max_attempts=3,
        base_delay=1.0,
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
        base_delay=1.0,
        label=f"options.chain:{symbol}:{expiry}",
        logger=LOG,
    )
    yz_forecast_pct = float(vol_stats["yz_forecast"])
    hv_fallback = max(0.16, yz_forecast_pct / 100.0)
    log_prices = vol_stats["log_prices"]

    short_put = _pick_by_delta(
        chain.puts, spot, t_years, 0.23, "put", hv_fallback,
        slip_frac=slip_frac, max_spread_pct=max_sp_pct, min_oi=min_oi,
    )
    short_call = _pick_by_delta(
        chain.calls, spot, t_years, 0.22, "call", hv_fallback,
        slip_frac=slip_frac, max_spread_pct=max_sp_pct, min_oi=min_oi,
    )

    if not short_put:
        return {"symbol": symbol, "status": "illiquid_or_wide_spread"}

    exp_dt = datetime.strptime(expiry, "%Y-%m-%d")
    earnings_before_exp = False
    if next_earn and isinstance(next_earn, str) and len(next_earn) >= 10:
        try:
            ed_dt = datetime.strptime(next_earn[:10], "%Y-%m-%d")
            earnings_before_exp = today <= ed_dt <= exp_dt
        except ValueError:
            pass

    ex_div_before_exp = False
    if ex_div and isinstance(ex_div, str) and len(ex_div) >= 10:
        try:
            ex_dt = datetime.strptime(ex_div[:10], "%Y-%m-%d")
            ex_div_before_exp = today <= ex_dt <= exp_dt
        except ValueError:
            pass

    iv_pct = short_put["iv_pct"]
    call_iv_pct = short_call["iv_pct"] if short_call else iv_pct
    put_call_skew_pct = round(iv_pct - call_iv_pct, 1)
    vrp_ratio = round(iv_pct / max(10.0, yz_forecast_pct), 2)
    iv_rich = vrp_ratio >= 1.05
    iv_cheap = vrp_ratio < 1.05

    # 1) Cash-Secured Put (Wheel) — execution fill near Bid (`sell_fill`) + Empirical Fat-Tail POP
    csp_credit_sh = short_put["sell_fill"]
    csp_credit_1c = round(csp_credit_sh * 100.0, 2)
    csp_collateral = round(short_put["strike"] * 100.0, 2)
    csp_roc = round((csp_credit_1c / csp_collateral) * 100.0, 2) if csp_collateral > 0 else 0.0
    csp_ann = round(csp_roc * (365.0 / dte), 1)
    csp_breakeven = round(short_put["strike"] - csp_credit_sh, 2)
    csp_buffer_pct = round(((spot - csp_breakeven) / spot) * 100.0, 1)
    csp_bs_pop = bs_prob_above(spot, csp_breakeven, t_years, max(0.14, iv_pct / 100.0))
    csp_emp_pop = empirical_prob_above(spot, csp_breakeven, dte, log_prices)
    csp_cons_pop = _conservative_pop(csp_bs_pop, csp_emp_pop)
    csp_atr_risk_1c = round(max(csp_credit_1c * 1.5, vol_stats["atr14"] * 2.0 * 100.0), 2)
    csp_ev = _credit_net_ev(csp_credit_1c, csp_atr_risk_1c, csp_cons_pop, num_legs=1, comm_per_leg=comm_leg)

    # 2) Bull Put Credit Spread (PCS) — execution-slippage net credit + Empirical Fat-Tail POP
    pcs_data = None
    best_pcs_score = -9999.0
    for sd in (0.24, 0.28, 0.20):
        sp_cand = short_put if sd == 0.24 else _pick_by_delta(
            chain.puts, spot, t_years, sd, "put", hv_fallback,
            slip_frac=slip_frac, max_spread_pct=max_sp_pct, min_oi=min_oi,
        )
        if not sp_cand:
            continue
        for wf in (0.05, 0.07, 0.09):
            lp_cand = _pick_wing(chain.puts, sp_cand["strike"], spot, t_years, "put", hv_fallback, width_frac=wf, slip_frac=slip_frac)
            if not lp_cand or sp_cand["strike"] <= lp_cand["strike"]:
                continue
            width = round(sp_cand["strike"] - lp_cand["strike"], 2)
            # Sell short put at sell_fill, Buy protective put at buy_fill!
            net_credit = round(sp_cand["sell_fill"] - lp_cand["buy_fill"], 2)
            if net_credit < 0.15 or net_credit > width * 0.52:
                continue
            ctw_pct = round((net_credit / width) * 100.0, 1)
            if ctw_pct < 22.0:
                continue
            credit_1c = round(net_credit * 100.0, 2)
            max_risk_1c = round(max(0.05, width - net_credit) * 100.0, 2)
            pcs_be = round(sp_cand["strike"] - net_credit, 2)
            bs_pop = bs_prob_above(spot, pcs_be, t_years, max(0.14, sp_cand["iv_pct"] / 100.0))
            emp_pop = empirical_prob_above(spot, pcs_be, dte, log_prices)
            cons_pop = _conservative_pop(bs_pop, emp_pop)
            if cons_pop < 54.0:
                continue
            ev_m = _credit_net_ev(credit_1c, max_risk_1c, cons_pop, num_legs=2, comm_per_leg=comm_leg)
            pcs_roc = round((credit_1c / max_risk_1c) * 100.0, 1)
            sc_val = ev_m["managed_ev_1c"] + (ctw_pct - 25.0) * 1.4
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
                    "pop": cons_pop,
                    "bs_pop": bs_pop,
                    "emp_pop": emp_pop,
                    "avg_spread_pct": round(0.5 * (sp_cand["spread_pct"] + lp_cand["spread_pct"]), 1),
                    "breakeven": pcs_be,
                    **ev_m,
                }

    # 3) Iron Condor (IC) — 4-leg slippage deducted, BANS <52% POP lottery narrow condors!
    ic_data = None
    best_ic_score = -9999.0
    for ic_delta in (0.18, 0.22):
        ic_sp = _pick_by_delta(
            chain.puts, spot, t_years, ic_delta, "put", hv_fallback,
            slip_frac=slip_frac, max_spread_pct=max_sp_pct, min_oi=min_oi,
        )
        ic_sc = _pick_by_delta(
            chain.calls, spot, t_years, ic_delta, "call", hv_fallback,
            slip_frac=slip_frac, max_spread_pct=max_sp_pct, min_oi=min_oi,
        )
        if not (ic_sp and ic_sc) or ic_sc["strike"] <= ic_sp["strike"] * 1.03:
            continue
        for wf in (0.05, 0.07):
            ic_lp = _pick_wing(chain.puts, ic_sp["strike"], spot, t_years, "put", hv_fallback, width_frac=wf, slip_frac=slip_frac)
            ic_lc = _pick_wing(chain.calls, ic_sc["strike"], spot, t_years, "call", hv_fallback, width_frac=wf, slip_frac=slip_frac)
            if not (ic_lp and ic_lc):
                continue
            put_w = ic_sp["strike"] - ic_lp["strike"]
            call_w = ic_lc["strike"] - ic_sc["strike"]
            max_w = max(put_w, call_w)
            ic_cr = round((ic_sp["sell_fill"] - ic_lp["buy_fill"]) + (ic_sc["sell_fill"] - ic_lc["buy_fill"]), 2)
            if ic_cr < 0.22 or ic_cr >= max_w * 0.56:
                continue
            ic_ctw = round((ic_cr / max_w) * 100.0, 1)
            if ic_ctw < 25.0:
                continue
            ic_cr_1c = round(ic_cr * 100.0, 2)
            ic_risk_1c = round(max(0.10, max_w - ic_cr) * 100.0, 2)
            be_low = round(ic_sp["strike"] - ic_cr, 2)
            be_high = round(ic_sc["strike"] + ic_cr, 2)
            p_above_low = bs_prob_above(spot, be_low, t_years, max(0.14, ic_sp["iv_pct"] / 100.0))
            p_above_high = bs_prob_above(spot, be_high, t_years, max(0.14, ic_sc["iv_pct"] / 100.0))
            bs_pop = round(max(15.0, min(88.0, p_above_low - p_above_high)), 1)
            emp_pop = empirical_prob_between(spot, be_low, be_high, dte, log_prices)
            cons_pop = _conservative_pop(bs_pop, emp_pop)
            # Institutional BAN on low-POP lottery Iron Condors (<52% POP)
            if cons_pop < 52.0:
                continue
            # Ex-dividend early-assignment guard on short call leg
            ex_div_call_risk = bool(ex_div_before_exp and ic_sc["strike"] <= spot * 1.03)
            if ex_div_call_risk:
                continue

            ic_ev = _credit_net_ev(ic_cr_1c, ic_risk_1c, cons_pop, num_legs=4, comm_per_leg=comm_leg)
            ic_roc = round((ic_cr_1c / ic_risk_1c) * 100.0, 1)
            ic_score = ic_ev["managed_ev_1c"] + (cons_pop - 55.0) * 1.2
            if ic_score > best_ic_score:
                best_ic_score = ic_score
                ic_data = {
                    "put_long": ic_lp["strike"],
                    "put_short": ic_sp["strike"],
                    "call_short": ic_sc["strike"],
                    "call_long": ic_lc["strike"],
                    "max_wing_width": round(max_w, 2),
                    "credit_per_share": ic_cr,
                    "credit_to_width_pct": ic_ctw,
                    "credit_1c": ic_cr_1c,
                    "max_risk_1c": ic_risk_1c,
                    "roc_pct": ic_roc,
                    "ann_yield_pct": round(ic_roc * (365.0 / dte), 1),
                    "pop": cons_pop,
                    "bs_pop": bs_pop,
                    "emp_pop": emp_pop,
                    "avg_spread_pct": round(0.25 * (ic_sp["spread_pct"] + ic_lp["spread_pct"] + ic_sc["spread_pct"] + ic_lc["spread_pct"]), 1),
                    "profit_range": f"${be_low:.2f} – ${be_high:.2f}",
                    **ic_ev,
                }

    # 4) Bull Call Debit Spread (BCS) — cheap-IV positive-skew directional structure
    bcs_data = _build_bull_call_debit_spread(
        chain.calls, spot, t_years, dte, hv_fallback, log_prices,
        slip_frac=slip_frac, max_spread_pct=max_sp_pct, min_oi=min_oi, comm_per_leg=comm_leg,
    )

    # Institutional Vol Desk Strategy Router (v4)
    bullish_alpha = (passed or alpha_pct >= 68.0 or dip_signal == "OVERSOLD_BUY") and (spot >= ma200 * 0.96) and (us_regime != "RISK_OFF")
    neutral_range = (-8.0 <= pct_ma50 <= 9.0) and (36.0 <= rsi14 <= 66.0)
    csp_eligible_price = spot <= max_csp_px and us_regime != "RISK_OFF"

    if bullish_alpha and iv_cheap and bcs_data and bcs_data["managed_ev_1c"] > 0:
        rec_strategy = "Bull Call Debit Spread"
        rec_zh = "牛市認購借方價差（低IV正偏度・賺多過蝕）"
        rec_reason = (
            f"IV 僅 {iv_pct}% 低於 Yang-Zhang 預測波幅（VRP {vrp_ratio:.2f}x），買方具波動率優勢；"
            f"扣滑價與佣金後最大利潤 +${bcs_data['max_profit_1c']:.0f} > 最大風險 ${bcs_data['max_risk_1c']:.0f} "
            f"（R:R {bcs_data['reward_risk_ratio']:.2f}x，肥尾校驗勝率 {bcs_data['pop']}%，實盤 EV +${bcs_data['managed_ev_1c']:.0f}/張）。"
        )
    elif bullish_alpha and iv_rich and pcs_data and pcs_data["managed_ev_1c"] > 0 and pcs_data["credit_to_width_pct"] >= 26.0:
        rec_strategy = "Bull Put Credit Spread"
        rec_zh = "機構牛市認沽貸方價差（高VRP・鎖險收Theta）"
        rec_reason = (
            f"VRP 達 {vrp_ratio:.2f}x（Put-Call Skew {put_call_skew_pct:+.1f}%）且 Alpha 分位 P{alpha_pct:.0f}；"
            f"扣滑價後實收佔翼寬 {pcs_data['credit_to_width_pct']}%，3年肥尾勝率 {pcs_data['emp_pop']}%（BS {pcs_data['bs_pop']}%），"
            f"淨期望值 +${pcs_data['managed_ev_1c']:.0f}/張。"
        )
    elif neutral_range and iv_rich and ic_data and ic_data["managed_ev_1c"] > 0:
        rec_strategy = "Iron Condor"
        rec_zh = "機構控險鐵禿鷹（高VRP震盪收Theta）"
        rec_reason = (
            f"VRP {vrp_ratio:.2f}x 溢價豐厚且股價處均線震盪區（RSI {rsi14:.0f}）；"
            f"扣除 4 腿滑價與佣金後獲利區間 {ic_data['profit_range']}，歷史肥尾勝率 {ic_data['emp_pop']}%，淨 EV +${ic_data['managed_ev_1c']:.0f}/張。"
        )
    elif csp_eligible_price and bullish_alpha and csp_ev["managed_ev_1c"] > 0 and csp_ann >= 13.0:
        rec_strategy = "Cash-Secured Put (Wheel)"
        rec_zh = "現金擔保賣出認沽（支撐位折讓接貨 Wheel）"
        rec_reason = (
            f"單張接貨本金 ${csp_collateral:,.0f} 適中，打折緩衝 {csp_buffer_pct}%（損益平衡 ${csp_breakeven}）；"
            f"歷史肥尾不穿價勝率 {csp_emp_pop}%（BS {csp_bs_pop}%），扣佣年化 {csp_ann}%。"
        )
    elif pcs_data and pcs_data["managed_ev_1c"] > 0:
        rec_strategy = "Bull Put Credit Spread"
        rec_zh = "防禦型認沽貸方價差（控險收金）"
        rec_reason = (
            f"扣滑價實收佔翼寬 {pcs_data['credit_to_width_pct']}%、歷史肥尾勝率 {pcs_data['emp_pop']}%、"
            f"淨 EV +${pcs_data['managed_ev_1c']:.0f}/張；嚴格執行 50% 止盈 / 1.0x 止蝕紀律。"
        )
    elif bcs_data and bcs_data["managed_ev_1c"] > 0 and us_regime != "RISK_OFF":
        rec_strategy = "Bull Call Debit Spread"
        rec_zh = "輕倉認購借方價差（鎖定最大虧損博反彈）"
        rec_reason = (
            f"低波幅買方結構鎖定單張最大風險 ${bcs_data['max_risk_1c']:.0f}，賺賠比 {bcs_data['reward_risk_ratio']:.2f}x，"
            f"淨 EV +${bcs_data['managed_ev_1c']:.0f}/張。"
        )
    else:
        rec_strategy = "Cash-Secured Put (Wheel)"
        rec_zh = "觀望／等待波動率或流動性改善" if spot > max_csp_px else "現金擔保認沽觀察（等待更佳VRP）"
        rec_reason = (
            f"扣除買賣差價滑價與歷史肥尾風險後，垂直價差淨期望值不足或翼腿差價偏闊（VRP {vrp_ratio:.2f}x，政權 {us_regime}），"
            "機構風控建議暫不勉強開倉。"
        )

    if rec_strategy.startswith("Bull Call") and bcs_data:
        primary_payoff_type = "DEBIT_ASYM"
        primary_credit = bcs_data["max_profit_1c"]
        primary_capital = bcs_data["max_risk_1c"]
        primary_roc = bcs_data["roc_pct"]
        primary_ann = bcs_data["ann_yield_pct"]
        primary_pop = bcs_data["pop"]
        primary_bs_pop = bcs_data["bs_pop"]
        primary_emp_pop = bcs_data["emp_pop"]
        primary_spread_pct = bcs_data["avg_spread_pct"]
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
        primary_bs_pop = ic_data["bs_pop"]
        primary_emp_pop = ic_data["emp_pop"]
        primary_spread_pct = ic_data["avg_spread_pct"]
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
        primary_bs_pop = pcs_data["bs_pop"]
        primary_emp_pop = pcs_data["emp_pop"]
        primary_spread_pct = pcs_data["avg_spread_pct"]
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
        primary_pop = csp_cons_pop
        primary_bs_pop = csp_bs_pop
        primary_emp_pop = csp_emp_pop
        primary_spread_pct = short_put["spread_pct"]
        primary_rr = csp_ev["reward_risk_ratio"]
        primary_ev = csp_ev["managed_ev_1c"]
        primary_tp = csp_ev["managed_tp_1c"]
        primary_sl = csp_ev["managed_sl_1c"]
        primary_legs = f"Sell {expiry} ${short_put['strike']}P @ ${short_put['sell_fill']}"

    # Institutional v4 Tiering: requires slippage-net +EV, empirical fat-tail resilience, tight spread, Alpha quality, and zero earnings gamble!
    if earnings_before_exp or primary_ev <= 0 or primary_spread_pct > 11.0 or (us_regime == "RISK_OFF" and primary_payoff_type != "CREDIT_INCOME"):
        tier = "TIER_3"
    elif primary_payoff_type == "DEBIT_ASYM":
        tier = "TIER_1" if (primary_rr >= 1.18 and primary_ev >= 12.0 and alpha_pct >= 62.0 and primary_spread_pct <= 7.0) else "TIER_2"
    elif primary_payoff_type == "CREDIT_INCOME":
        ctw = ic_data["credit_to_width_pct"] if (rec_strategy.startswith("Iron Condor") and ic_data) else (pcs_data["credit_to_width_pct"] if pcs_data else 0.0)
        high_conviction_spread = (
            alpha_pct >= 60.0
            and ctw >= 23.0
            and primary_ev >= 12.0
            and primary_pop >= 62.0
            and primary_emp_pop >= 65.0
            and primary_spread_pct <= 7.5
            and (iv_rich or vrp_ratio >= 0.90)
        )
        tier = "TIER_1" if high_conviction_spread else "TIER_2"
    else:
        tier = "TIER_1" if (csp_eligible_price and alpha_pct >= 65.0 and vrp_ratio >= 0.95 and primary_ann >= 15.0 and primary_ev >= 10.0 and primary_pop >= 68.0) else "TIER_2"

    return {
        "symbol": symbol,
        "name": screen_row["name"],
        "status": "ok",
        "tier": tier,
        "spot": round(spot, 2),
        "ma50": round(ma50, 2),
        "pct_ma50": round(pct_ma50, 2),
        "passed_screen": passed,
        "alpha_percentile": round(alpha_pct, 1),
        "mf_score": round(mf_score, 3),
        "dip_signal": dip_signal,
        "rsi14": round(rsi14, 1),
        "sharpe_2y": sharpe_2y,
        "ret_2y": ret_2y,
        "expiry": expiry,
        "dte": dte,
        "earnings_date": next_earn if isinstance(next_earn, str) else None,
        "earnings_before_exp": earnings_before_exp,
        "ex_div_before_exp": ex_div_before_exp,
        "div_yield_pct": round(float(div_yield) * 100.0 if (div_yield is not None and pd.notna(div_yield) and float(div_yield) < 0.25) else float(div_yield or 0.0), 2) if (div_yield is not None and pd.notna(div_yield)) else None,
        "hv20": vol_stats["hv20"],
        "hv60": vol_stats["hv60"],
        "yz_forecast": yz_forecast_pct,
        "hv_rank": vol_stats["hv_rank"],
        "iv_pct": iv_pct,
        "put_call_skew_pct": put_call_skew_pct,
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
        "primary_bs_pop": primary_bs_pop,
        "primary_emp_pop": primary_emp_pop,
        "primary_spread_pct": primary_spread_pct,
        "primary_rr_ratio": primary_rr,
        "primary_ev_1c": primary_ev,
        "primary_tp_1c": primary_tp,
        "primary_sl_1c": primary_sl,
        "csp": {
            "strike": short_put["strike"],
            "bid": short_put["bid"],
            "ask": short_put["ask"],
            "mid": short_put["sell_fill"],
            "delta": short_put["delta"],
            "theta_day": short_put["theta_day"],
            "pop": csp_cons_pop,
            "bs_pop": csp_bs_pop,
            "emp_pop": csp_emp_pop,
            "spread_pct": short_put["spread_pct"],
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
            "mid": short_call["sell_fill"],
            "delta": short_call["delta"],
            "credit_1c": round(short_call["sell_fill"] * 100.0, 2),
            "ann_yield_pct": round(((short_call["sell_fill"] / spot) * 100.0) * (365.0 / dte), 1),
            "oi": short_call["oi"],
            "ex_div_early_assign_risk": bool(ex_div_before_exp and short_call["strike"] <= spot * 1.03),
        } if short_call else None,
        "pcs": pcs_data,
        "iron_condor": ic_data,
        "bcs": bcs_data,
    }


def run_options_scan(settings: dict[str, Any], symbols: list[str] | None = None, run_date: str | None = None) -> dict[str, Any]:
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")
    today = datetime.strptime(date_str, "%Y-%m-%d")
    opt_cfg = settings.get("options", {})

    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )
    regime = evaluate_live_macro_regime(storage)
    us_regime = regime["us_regime"]

    # Default or `--all-us`: scan ALL 60 liquid US equities in watchlist!
    if not symbols or opt_cfg.get("scan_all_us_watchlist", True):
        us_wl = [w["symbol"] for w in load_watchlist(settings, markets=["US"])]
        target_symbols = us_wl if not symbols else list(dict.fromkeys(list(symbols) + us_wl))
    else:
        target_symbols = symbols

    sc_df = safe_read_csv(resolve_path(settings, "screening_dir") / f"screening_full_{date_str}.csv")
    if sc_df.empty:
        raise FileNotFoundError(f"Screening output missing or empty for {date_str}")
    sc_df = sc_df.set_index("symbol")

    bt_raw = safe_read_json(resolve_path(settings, "backtest_dir") / f"backtest_{date_str}.json", default={}).get("results", [])
    bt_map = {r["symbol"]: r for r in bt_raw}
    fu_df = safe_read_csv(resolve_path(settings, "csv_dir") / "fundamentals_latest.csv")
    fu_df = fu_df.set_index("symbol") if not fu_df.empty else pd.DataFrame()

    vol_map = {sym: compute_vol_and_empirical_dist(storage.get_ohlcv(sym)) for sym in target_symbols if sym in sc_df.index}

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
    results.sort(key=lambda x: (tier_order.get(x["tier"], 9), -x.get("primary_ev_1c", 0.0), -x.get("alpha_percentile", 0.0)))

    out_dir = Path(settings["_project_root"]) / "data" / "options"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / f"options_income_{date_str}.json"
    out_csv = out_dir / f"options_income_{date_str}.csv"

    payload = {
        "run_date": date_str,
        "model_version": "v4_vol_desk_empirical_fattail",
        "us_regime": us_regime,
        "count": len(results),
        "errors": errors,
        "results": results,
    }
    atomic_write_json(out_json, payload)

    flat = [
        {
            "symbol": r["symbol"],
            "tier": r["tier"],
            "spot": r["spot"],
            "alpha_percentile": r["alpha_percentile"],
            "mf_score": r["mf_score"],
            "dip_signal": r["dip_signal"],
            "expiry": r["expiry"],
            "dte": r["dte"],
            "iv_pct": r["iv_pct"],
            "yz_forecast": r["yz_forecast"],
            "put_call_skew_pct": r["put_call_skew_pct"],
            "vrp_ratio": r["vrp_ratio"],
            "rec_strategy": r["rec_strategy"],
            "primary_payoff_type": r["primary_payoff_type"],
            "primary_legs": r["primary_legs"],
            "primary_credit_1c": r["primary_credit_1c"],
            "primary_capital_1c": r["primary_capital_1c"],
            "primary_rr_ratio": r["primary_rr_ratio"],
            "primary_ev_1c": r["primary_ev_1c"],
            "primary_pop": r["primary_pop"],
            "primary_bs_pop": r["primary_bs_pop"],
            "primary_emp_pop": r["primary_emp_pop"],
            "primary_spread_pct": r["primary_spread_pct"],
            "earnings_before_exp": r["earnings_before_exp"],
        }
        for r in results
    ]
    atomic_write_csv(pd.DataFrame(flat), out_csv, index=False, encoding="utf-8-sig")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Institutional Vol Desk v4: 60-Stock Slippage-Net & Fat-Tail Options Scanner.")
    parser.add_argument("--symbols", nargs="*", default=None, help="Optional subset; defaults to all 60 US stocks in v4.")
    parser.add_argument("--all-us", action="store_true", help="Scan all 60 US watchlist stocks.")
    parser.add_argument("--config", default=None)
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    syms = None if args.all_us else args.symbols
    res = run_options_scan(settings, syms, run_date=args.date)
    print(f"Scanned {res['count']} US option chains (regime={res['us_regime']}, filtered/illiquid={len(res['errors'])})")
    for r in res["results"][:28]:
        tag = "MaxP" if r["primary_payoff_type"] == "DEBIT_ASYM" else "Cr"
        print(
            f"{r['tier']} | {r['symbol']:<5} ${r['spot']:<7.2f} | P{r['alpha_percentile']:>4.0f} | "
            f"IV {r['iv_pct']:>4.1f}%/YZ {r['yz_forecast']:>4.1f}% ({r['vrp_ratio']:>4.2f}x) | "
            f"{r['rec_strategy']:<24} | {tag} ${r['primary_credit_1c']:>4.0f}/Risk ${r['primary_capital_1c']:>5.0f} | "
            f"NetEV ${r['primary_ev_1c']:>+5.0f} | POP {r['primary_pop']:>4.1f}% (Emp {r['primary_emp_pop']:>4.1f}%) | "
            f"Spd {r['primary_spread_pct']:>3.1f}% | Earn={r['earnings_before_exp']}"
        )


if __name__ == "__main__":
    main()
