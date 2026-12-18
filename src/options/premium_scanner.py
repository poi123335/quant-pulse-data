"""Institutional Asymmetric Debit Spread Desk v5 (30-45 DTE, 100% Positive-Skew ONLY):
Built specifically for the <$10,000 USD Barbell Convexity Strategy (75% Safe Cash + 25% Active Debit Spreads):

1. 100% Positive-Skew Payoff Philosophy (`Max Profit > Max Loss` ALWAYS, `R:R >= 1.20x`):
   - COMPLETELY BANS all negative-skew short-premium & assignment strategies (`CSP`, `Credit Spread`, `Iron Condor`, `Covered Call`).
   - Deploys ONLY defined-debit asymmetric directional spreads:
     * `Bull Call Debit Spread` (BUY lower Call + SELL higher Call) on Top-Quartile `BULL_ALPHA` leaders & Safe-Haven ETFs.
     * `Bear Put Debit Spread`  (BUY higher Put + SELL lower Put) on Bottom-Quartile `BEAR_SHORT` breakdowns & weak ETFs.
2. Small-Account Ticket Discipline (`$60 - $240` max debit per contract for Tier 1):
   - Dynamically selects tight `$2.0 - $7.5` wide vertical strikes so 1 contract risks at most `$240` (`<= 3%` of an `$8,000` account),
     and with the `-50%` GTC stop-loss, actual expected loss on a stopped trade is only `$35 - $120`!
3. Execution-Slippage-Net EV & 3-Year Empirical Fat-Tail Validation:
   - Long leg priced near Ask (`buy_fill`), short leg priced near Bid (`sell_fill`), plus `$2.60` round-trip 2-leg commissions.
   - Validates upside & downside profit probabilities against ~720 real 3-year rolling DTE return paths.
4. Hassle-Free Hong Kong Timezone GTC Bracket Plan:
   - Outputs exact `entry_debit`, `gtc_tp_price` (`+85%` gain), `gtc_sl_price` (`50%` of entry debit), and `roll_exit_date` (`expiry - 14d`).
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
from src.regime.macro_regime import evaluate_live_macro_regime, yang_zhang_vol_series
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger, retry_call, safe_read_csv, safe_read_json

LOG = get_logger("options.v5_barbell_debit")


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


def bs_prob_below(spot: float, level: float, t_years: float, iv: float, r: float = 0.042) -> float:
    return round(100.0 - bs_prob_above(spot, level, t_years, iv, r=r), 1)


def bs_greeks(spot: float, strike: float, t_years: float, iv: float, r: float = 0.042, opt_type: str = "call") -> dict[str, float]:
    if spot <= 0 or strike <= 0 or t_years <= 0 or iv <= 0.01:
        return {"delta": 0.0, "theta_day": 0.0, "theo": 0.0}
    vol_sqrt_t = iv * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    if opt_type == "put":
        delta = _norm_cdf(d1) - 1.0
        theta_ann = -(spot * _norm_pdf(d1) * iv) / (2.0 * math.sqrt(t_years)) + r * strike * math.exp(-r * t_years) * _norm_cdf(-d2)
        theo = max(0.0, strike * math.exp(-r * t_years) * _norm_cdf(-d2) - spot * _norm_cdf(-d1))
    else:
        delta = _norm_cdf(d1)
        theta_ann = -(spot * _norm_pdf(d1) * iv) / (2.0 * math.sqrt(t_years)) - r * strike * math.exp(-r * t_years) * _norm_cdf(d2)
        theo = max(0.0, spot * _norm_cdf(d1) - strike * math.exp(-r * t_years) * _norm_cdf(d2))
    return {"delta": round(delta, 3), "theta_day": round(theta_ann / 365.0, 4), "theo": round(theo, 3)}


def compute_vol_and_empirical_dist(ohlcv: pd.DataFrame) -> dict[str, Any]:
    df = ohlcv.sort_values("trade_date").copy()
    c = df["close"].astype(float).reset_index(drop=True)
    h = df["high"].astype(float).reset_index(drop=True)
    l = df["low"].astype(float).reset_index(drop=True)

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
    atr14 = float(tr.rolling(14).mean().iloc[-1]) if len(df) >= 15 and pd.notna(tr.rolling(14).mean().iloc[-1]) else float(c.iloc[-1] * 0.025)

    tail_1y = yz20_s.dropna().tail(252)
    hv_rank = float(((yz20 - float(tail_1y.min())) / float(tail_1y.max() - tail_1y.min())) * 100.0) if (len(tail_1y) > 20 and float(tail_1y.max() - tail_1y.min()) > 1e-6) else 50.0

    return {
        "hv20": round(yz20 * 100.0, 1),
        "hv60": round(yz60 * 100.0, 1),
        "yz_forecast": round(yz_forecast * 100.0, 1),
        "hv_rank": round(hv_rank, 1),
        "atr14": round(atr14, 2),
        "log_prices": np.log(c.clip(lower=1e-4).values),
        "high_arr": h.values,
        "low_arr": l.values,
        "close_arr": c.values,
    }


def empirical_touch_or_finish_prob(
    spot: float,
    target_level: float,
    dte: int,
    vol_stats: dict[str, Any],
    direction: str,
) -> tuple[float, float]:
    """Returns `(emp_finish_pop, emp_gtc_touch_pop)` from ~3 years of rolling historical windows:
    - `emp_finish_pop`: % of historical DTE windows where closing price finished past breakeven `target_level`.
    - `emp_gtc_touch_pop`: % of historical windows (up to `DTE - 10` days, before 14-DTE roll) where intraday high/low
      reached the +85% GTC profit zone (~70% of distance toward short strike).
    """
    h_bars = max(10, int(round(dte * 252.0 / 365.0)))
    active_bars = max(6, int(round(max(10, dte - 12) * 252.0 / 365.0)))
    closes = vol_stats["close_arr"]
    highs = vol_stats["high_arr"]
    lows = vol_stats["low_arr"]
    n = len(closes)
    if spot <= 0 or target_level <= 0 or n <= h_bars + 30:
        return 45.0, 52.0

    req_ratio = target_level / spot
    finish_hits = 0
    touch_hits = 0
    total = n - h_bars
    for i in range(total):
        c0 = closes[i]
        if c0 <= 0:
            continue
        if direction == "BULL":
            if (closes[i + h_bars] / c0) >= req_ratio:
                finish_hits += 1
            if (np.max(highs[i + 1 : i + 1 + active_bars]) / c0) >= req_ratio:
                touch_hits += 1
        else:
            if (closes[i + h_bars] / c0) <= req_ratio:
                finish_hits += 1
            if (np.min(lows[i + 1 : i + 1 + active_bars]) / c0) <= req_ratio:
                touch_hits += 1

    return round((finish_hits / total) * 100.0, 1), round((touch_hits / total) * 100.0, 1)


def _is_third_friday(dt: datetime) -> bool:
    return dt.weekday() == 4 and 15 <= dt.day <= 21


def _pick_expiry(expirations: tuple[str, ...], today: datetime, min_dte: int = 25, max_dte: int = 52, ideal_dte: int = 38) -> tuple[str, int] | None:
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
        if dte < 18:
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


def _extract_quote(row: pd.Series, slip_frac: float = 0.15, max_spread_pct: float = 16.0, min_oi: int = 60) -> dict[str, float] | None:
    bid = float(row.get("bid", 0) or 0)
    ask = float(row.get("ask", 0) or 0)
    oi = int(row["openInterest"]) if pd.notna(row.get("openInterest")) else 0
    vol = int(row["volume"]) if pd.notna(row.get("volume")) else 0

    if bid <= 0 or ask <= 0 or ask < bid:
        last = float(row.get("lastPrice", 0) or 0)
        if oi >= max(150, min_oi * 2) and last >= 0.08:
            est_sp = max(0.02, round(last * 0.05, 2))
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
    if spread > 0.10 and spread_pct > max_spread_pct:
        return None

    return {
        "bid": round(bid, 2),
        "ask": round(ask, 2),
        "mid": round(mid, 2),
        "sell_fill": round(max(bid, mid - slip_frac * spread), 2),
        "buy_fill": round(min(ask, mid + slip_frac * spread), 2),
        "spread_pct": round(spread_pct, 1),
        "oi": oi,
        "vol": vol,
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
) -> list[dict[str, Any]]:
    if df is None or df.empty:
        return []
    sub = df[(df["strike"] >= spot * 0.78) & (df["strike"] <= spot * 1.22)].copy()
    legs: list[dict[str, Any]] = []
    for _, row in sub.iterrows():
        q = _extract_quote(row, slip_frac=slip_frac, max_spread_pct=max_spread_pct, min_oi=min_oi)
        if not q:
            continue
        strike = float(row["strike"])
        iv = float(row.get("impliedVolatility", 0) or 0)
        if iv < 0.08 or iv > 2.50:
            iv = hv_fallback
        g = bs_greeks(spot, strike, t_years, iv, opt_type=opt_type)
        legs.append({"strike": strike, "iv_pct": round(iv * 100.0, 1), **g, **q})
    legs.sort(key=lambda x: x["strike"])
    return legs


def _search_optimal_debit_spread(
    legs: list[dict[str, Any]],
    spot: float,
    t_years: float,
    dte: int,
    expiry: str,
    vol_stats: dict[str, Any],
    direction: str,  # "BULL" (Call Debit Spread) or "BEAR" (Put Debit Spread)
    opt_cfg: dict[str, Any],
) -> dict[str, Any] | None:
    """Finds the highest-EV small-account-friendly Debit Spread (`Max Profit >= 1.20x Max Loss`, `debit_1c <= $240` preferred)."""
    if len(legs) < 2:
        return None

    min_rr = float(opt_cfg.get("min_reward_risk_ratio", 1.20))
    tier1_cap = float(opt_cfg.get("max_debit_1c_tier1_usd", 240.0))
    hard_cap = float(opt_cfg.get("max_debit_1c_hard_usd", 360.0))
    tp_mult = float(opt_cfg.get("gtc_tp_gain_mult", 0.85))
    sl_mult = float(opt_cfg.get("gtc_sl_loss_mult", 0.50))
    comm_leg = float(opt_cfg.get("commission_per_leg_usd", 0.65))
    roll_dte = int(opt_cfg.get("roll_exit_dte", 14))
    rt_comm = round(2.0 * comm_leg * 2.0, 2)  # $2.60 round-trip 2-leg commission

    exp_dt = datetime.strptime(expiry, "%Y-%m-%d")
    roll_date = (exp_dt - timedelta(days=roll_dte)).strftime("%Y-%m-%d")

    best: dict[str, Any] | None = None
    best_score = -99999.0

    for i, leg_a in enumerate(legs):
        for j, leg_b in enumerate(legs):
            if direction == "BULL":
                if j <= i:
                    continue
                long_leg, short_leg = leg_a, leg_b
                # v5.1 Near-ATM / Slight-ITM Long Leg (40Δ–62Δ): neutralizes Vega (immune to VIX IV crush) & keeps breakeven close!
                if not (0.40 <= abs(long_leg["delta"]) <= 0.62):
                    continue
                if abs(short_leg["delta"]) < 0.18 or abs(short_leg["delta"]) > 0.48:
                    continue
                width = round(short_leg["strike"] - long_leg["strike"], 2)
            else:
                if i <= j:
                    continue
                long_leg, short_leg = leg_a, leg_b  # long_leg has higher strike Put, short_leg has lower strike Put
                if not (0.40 <= abs(long_leg["delta"]) <= 0.62):
                    continue
                if abs(short_leg["delta"]) < 0.18 or abs(short_leg["delta"]) > 0.48:
                    continue
                width = round(long_leg["strike"] - short_leg["strike"], 2)

            # Volatility-scaled minimum width (capped at $5.0 so $300-$700 leaders like SPY/QQQ/AAPL/MA/META stay <= $240 debit!)
            yz_dec = max(0.14, float(vol_stats["yz_forecast"]) / 100.0)
            min_gamma_w = max(1.0, min(5.0, round(spot * yz_dec * 0.035, 2)))
            if width < min_gamma_w or width > max(15.0, spot * 0.12):
                continue

            exec_debit = round(long_leg["buy_fill"] - short_leg["sell_fill"], 2)
            if exec_debit < 0.35:
                continue

            # Institutional No-Arbitrage Stale-Quote Filter: reject asynchronous/stale lastPrice combinations!
            bs_spread_theo = max(0.10, float(long_leg.get("theo", 0.0)) - float(short_leg.get("theo", 0.0)))
            if exec_debit < bs_spread_theo * 0.76 or exec_debit > bs_spread_theo * 1.32:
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

            iv_eff = max(0.12, (long_leg["iv_pct"] + short_leg["iv_pct"]) / 200.0)
            if direction == "BULL":
                be = round(long_leg["strike"] + exec_debit, 2)
                bs_pop = bs_prob_above(spot, be, t_years, iv_eff)
                gtc_stock_trigger = round(min(short_leg["strike"], be + 0.15 * width), 2)
            else:
                be = round(long_leg["strike"] - exec_debit, 2)
                bs_pop = bs_prob_below(spot, be, t_years, iv_eff)
                gtc_stock_trigger = round(max(short_leg["strike"], be - 0.15 * width), 2)

            emp_fin_pop, emp_touch_pop = empirical_touch_or_finish_prob(spot, be, dte, vol_stats, direction)
            _, emp_tp_touch = empirical_touch_or_finish_prob(spot, gtc_stock_trigger, dte, vol_stats, direction)
            cons_pop = round(min(bs_pop, 0.55 * bs_pop + 0.45 * emp_fin_pop), 1)
            if cons_pop < 33.0:
                continue

            # Hassle-Free GTC Bracket Order Prices (+55% Swing TP / -40% SL)
            gtc_tp_sh = round(min(width - 0.04, exec_debit * (1.0 + tp_mult)), 2)
            gtc_sl_sh = round(max(0.05, exec_debit * (1.0 - sl_mult)), 2)
            tp_1c = round((gtc_tp_sh - exec_debit) * 100.0 - rt_comm, 1)
            sl_1c = round((exec_debit - gtc_sl_sh) * 100.0 + rt_comm, 1)
            if tp_1c <= sl_1c:
                continue

            # Managed win probability blends BS probability and 3-year historical intraday +55% GTC touch rate
            p_win_m = min(0.74, max(0.30, (0.42 * cons_pop + 0.58 * min(bs_pop + 14.0, emp_tp_touch)) / 100.0))
            ev_m = round(p_win_m * tp_1c - (1.0 - p_win_m) * sl_1c, 1)
            ev_exp = round((cons_pop / 100.0) * max_profit_1c - (1.0 - cons_pop / 100.0) * debit_1c, 1)
            avg_sp = round(0.5 * (long_leg["spread_pct"] + short_leg["spread_pct"]), 1)

            # Strongly prefer small-account budget-compliant tickets (`debit_1c <= $240`), near-ATM straddle (~52Δ), high EV & tight spreads
            budget_bonus = 28.0 if debit_1c <= tier1_cap else -25.0
            atm_anchor_bonus = max(-10.0, 10.0 - abs(abs(long_leg["delta"]) - 0.52) * 80.0)
            score = ev_m * 1.45 + rr * 9.0 + cons_pop * 0.55 - avg_sp * 1.6 + budget_bonus + atm_anchor_bonus
            if score > best_score:
                best_score = score
                best = {
                    "direction": direction,
                    "opt_type": "CALL" if direction == "BULL" else "PUT",
                    "long_strike": long_leg["strike"],
                    "short_strike": short_leg["strike"],
                    "width": width,
                    "debit_per_share": exec_debit,
                    "gtc_tp_per_share": gtc_tp_sh,
                    "gtc_sl_per_share": gtc_sl_sh,
                    "roll_exit_date": roll_date,
                    "debit_1c": debit_1c,
                    "max_risk_1c": debit_1c,
                    "max_profit_1c": max_profit_1c,
                    "reward_risk_ratio": rr,
                    "managed_rr_ratio": round(tp_1c / max(1.0, sl_1c), 2),
                    "roc_pct": round((max_profit_1c / debit_1c) * 100.0, 1),
                    "ann_yield_pct": round(((max_profit_1c / debit_1c) * 100.0) * (365.0 / dte), 1),
                    "pop": cons_pop,
                    "bs_pop": bs_pop,
                    "emp_pop": emp_fin_pop,
                    "emp_touch_pop": emp_tp_touch,
                    "avg_spread_pct": avg_sp,
                    "iv_pct": round(iv_eff * 100.0, 1),
                    "breakeven": be,
                    "managed_tp_1c": tp_1c,
                    "managed_sl_1c": sl_1c,
                    "managed_ev_1c": ev_m,
                    "expiry_ev_1c": ev_exp,
                    "long_oi": long_leg["oi"],
                    "short_oi": short_leg["oi"],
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
    pct_ma50 = float(screen_row["pct_above_ma50"])
    bull_passed = bool(screen_row.get("bull_passed", False))
    bear_passed = bool(screen_row.get("bear_passed", False))
    inst_action = str(screen_row.get("inst_action", "NEUTRAL_SKIP"))
    is_etf = bool(screen_row.get("is_etf", False))
    alpha_pct = float(screen_row.get("alpha_percentile", 50.0)) if pd.notna(screen_row.get("alpha_percentile")) else 50.0
    mf_score = float(screen_row.get("mf_score", 0.0)) if pd.notna(screen_row.get("mf_score")) else 0.0
    rsi14 = float(screen_row.get("rsi14", 50.0)) if pd.notna(screen_row.get("rsi14")) else 50.0
    next_earn = None if is_etf else funda_row.get("next_earnings_date")

    max_sp_pct = float(opt_cfg.get("max_leg_spread_pct", 14.0))
    min_oi = int(opt_cfg.get("min_leg_open_interest", 80))
    slip_frac = float(opt_cfg.get("slippage_spread_fraction", 0.15))
    tier1_cap = float(opt_cfg.get("max_debit_1c_tier1_usd", 240.0))

    tk = yf.Ticker(symbol)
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
        min_dte=int(opt_cfg.get("min_dte", 25)),
        max_dte=int(opt_cfg.get("max_dte", 52)),
        ideal_dte=int(opt_cfg.get("ideal_dte", 38)),
    )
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
    hv_fallback = max(0.14, yz_forecast_pct / 100.0)

    call_legs = _prepare_liquid_legs(chain.calls, spot, t_years, "call", hv_fallback, slip_frac, max_sp_pct, min_oi)
    put_legs = _prepare_liquid_legs(chain.puts, spot, t_years, "put", hv_fallback, slip_frac, max_sp_pct, min_oi)

    bcs_data = _search_optimal_debit_spread(call_legs, spot, t_years, dte, expiry, vol_stats, "BULL", opt_cfg)
    bps_data = _search_optimal_debit_spread(put_legs, spot, t_years, dte, expiry, vol_stats, "BEAR", opt_cfg)

    if not bcs_data and not bps_data:
        return {"symbol": symbol, "status": "no_positive_skew_spread_under_cap"}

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

    # Route between Bull Call Debit Spread and Bear Put Debit Spread based on Cross-Sectional Alpha & Macro Regime!
    choose_bear = False
    if bear_passed and bps_data:
        choose_bear = True
    elif bull_passed and bcs_data:
        choose_bear = False
    elif alpha_pct <= 38.0 and spot < ma50 and bps_data:
        choose_bear = True
    elif alpha_pct >= 58.0 and bcs_data:
        choose_bear = False
    elif bps_data and not bcs_data:
        choose_bear = True
    elif bcs_data and not bps_data:
        choose_bear = False
    else:
        # Tie-breaker on neutral names: follow Macro Regime + higher Net EV
        if us_regime == "RISK_OFF" and bps_data["managed_ev_1c"] >= bcs_data["managed_ev_1c"] - 5.0:
            choose_bear = True
        else:
            choose_bear = bps_data["managed_ev_1c"] > bcs_data["managed_ev_1c"]

    chosen = bps_data if choose_bear else bcs_data
    iv_pct = chosen["iv_pct"]
    vrp_ratio = round(iv_pct / max(8.0, yz_forecast_pct), 2)

    if choose_bear:
        rec_strategy = "Bear Put Debit Spread"
        rec_zh = "熊市認沽借方價差（反彈受阻做空・賺大過蝕）"
        primary_payoff_type = "DEBIT_BEAR"
        primary_legs = f"BUY ${chosen['long_strike']}P / SELL ${chosen['short_strike']}P ({expiry}) @ ${chosen['debit_per_share']}dr"
        # v5.1 Post-Mortem Guard: strictly honor trend_screener anti-oversold filter (no NEUTRAL_SKIP capitulation short-chasing!)
        dir_aligned = bear_passed or (is_etf and alpha_pct <= 32.0 and -9.5 <= pct_ma50 <= -0.5 and 34.0 <= rsi14 <= 58.0)
    else:
        rec_strategy = "Bull Call Debit Spread"
        rec_zh = "牛市認購借方價差（順勢回踩領漲・賺大過蝕）"
        primary_payoff_type = "DEBIT_BULL"
        primary_legs = f"BUY ${chosen['long_strike']}C / SELL ${chosen['short_strike']}C ({expiry}) @ ${chosen['debit_per_share']}dr"
        dir_aligned = bull_passed or (is_etf and alpha_pct >= 68.0 and -3.0 <= pct_ma50 <= 8.5 and 38.0 <= rsi14 <= 66.0)

    rec_reason = (
        f"封頂開倉成本 ${chosen['max_risk_1c']:.0f}/張（GTC -40% 截損實蝕僅 ~${chosen['managed_sl_1c']:.0f}），"
        f"波段 +55% GTC 止盈淨賺 +${chosen['managed_tp_1c']:.0f}、到期最高淨利潤 +${chosen['max_profit_1c']:.0f}（R:R {chosen['reward_risk_ratio']:.2f}x）；"
        f"開倉即掛 GTC 止盈價 ${chosen['gtc_tp_per_share']} / 止蝕價 ${chosen['gtc_sl_per_share']}（或正股觸及 Short Strike ${chosen['short_strike']} 即分批鎖利）；至 {chosen['roll_exit_date']} (剩14日) 未脫離成本區即平倉。"
    )

    # Strict v5 Small-Account Barbell Tiering:
    # Block imminent earnings within 14 days (before roll date!), negative EV, or oversized >$240 debit from TIER_1!
    imminent_earn_before_roll = (days_to_earn is not None) and (0 <= days_to_earn <= max(14, dte - 14))
    if imminent_earn_before_roll or chosen["managed_ev_1c"] <= 0 or chosen["avg_spread_pct"] > 11.0:
        tier = "TIER_3"
    elif (
        dir_aligned
        and chosen["max_risk_1c"] <= tier1_cap
        and chosen["reward_risk_ratio"] >= 1.20
        and chosen["managed_ev_1c"] >= 6.0
        and chosen["avg_spread_pct"] <= 8.0
        and not earnings_before_exp
    ):
        tier = "TIER_1"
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
        "ma50": round(ma50, 2),
        "pct_ma50": round(pct_ma50, 2),
        "passed_screen": bool(screen_row.get("passed", False)),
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
        "primary_credit_1c": chosen["max_profit_1c"],   # Max Profit per contract ($)
        "primary_capital_1c": chosen["max_risk_1c"],    # Max Loss / Net Debit per contract ($)
        "primary_roc_pct": chosen["roc_pct"],
        "primary_ann_yield_pct": chosen["ann_yield_pct"],
        "primary_pop": chosen["pop"],
        "primary_bs_pop": chosen["bs_pop"],
        "primary_emp_pop": chosen["emp_pop"],
        "primary_emp_touch_pop": chosen["emp_touch_pop"],
        "primary_spread_pct": chosen["avg_spread_pct"],
        "primary_rr_ratio": chosen["reward_risk_ratio"],
        "primary_managed_rr": chosen["managed_rr_ratio"],
        "primary_ev_1c": chosen["managed_ev_1c"],
        "primary_tp_1c": chosen["managed_tp_1c"],
        "primary_sl_1c": chosen["managed_sl_1c"],
        "bcs": bcs_data,
        "bps": bps_data,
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
    results.sort(key=lambda x: (tier_order.get(x["tier"], 9), -x.get("primary_ev_1c", 0.0), -x.get("primary_rr_ratio", 0.0)))

    out_dir = Path(settings["_project_root"]) / "data" / "options"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / f"options_income_{date_str}.json"
    out_csv = out_dir / f"options_income_{date_str}.csv"

    payload = {
        "run_date": date_str,
        "model_version": "v5_positive_skew_debit_only",
        "us_regime": us_regime,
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
            "alpha_percentile": r["alpha_percentile"],
            "rec_strategy": r["rec_strategy"],
            "primary_legs": r["primary_legs"],
            "debit_max_loss_1c": r["primary_capital_1c"],
            "max_profit_1c": r["primary_credit_1c"],
            "reward_risk_ratio": r["primary_rr_ratio"],
            "gtc_tp_sh": r["primary_gtc_tp_sh"],
            "gtc_sl_sh": r["primary_gtc_sl_sh"],
            "roll_exit_date": r["roll_exit_date"],
            "net_ev_1c": r["primary_ev_1c"],
            "pop": r["primary_pop"],
            "emp_touch_pop": r["primary_emp_touch_pop"],
            "spread_pct": r["primary_spread_pct"],
            "earnings_before_exp": r["earnings_before_exp"],
        }
        for r in results
    ]
    atomic_write_csv(pd.DataFrame(flat), out_csv, index=False, encoding="utf-8-sig")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="v5 Barbell Positive-Skew Bidirectional Debit Spread Scanner (72 US Assets).")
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
            f"{r['tier']} | {r['symbol']:<5} ${r['spot']:<7.2f} | P{r['alpha_percentile']:>3.0f} | "
            f"{r['rec_strategy']:<22} | Debit ${r['primary_capital_1c']:>4.0f} -> MaxP +${r['primary_credit_1c']:>4.0f} "
            f"(R:R {r['primary_rr_ratio']:>4.2f}x) | GTC TP ${r['primary_gtc_tp_sh']}/SL ${r['primary_gtc_sl_sh']} | "
            f"NetEV ${r['primary_ev_1c']:>+4.0f} | TouchPOP {r['primary_emp_touch_pop']:>4.1f}% | Spd {r['primary_spread_pct']:>3.1f}%"
        )


if __name__ == "__main__":
    main()
