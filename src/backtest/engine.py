"""Stage 3 Institutional Barbell Convexity Backtest & Spread Portfolio Allocator (v5.2):

Aligns the multi-year (default 10-year / 2,520 trading days) walk-forward simulation with live `settings.json` rules & eliminates single-phase illusions:
- 75%+ Safe Cash / Money-Market Treasury Floor (dynamic historical `^IRX` 13-week T-bill yield when available, static fallback otherwise)
- <= 25% Active Bidirectional Positive-Skew Debit Spread Sleeve (`Bull Call` + `Bear Put`):
  * Strict point-in-time signals (t-1 close data only, zero look-ahead bias) across the 72-asset US universe
  * Valid-history cross-sectional masking (`>= 252` real bars) so post-2019 IPOs never pollute pre-IPO `ir_z`
  * Scale-invariant split-adjusted strike/slippage normalization & equity-proportional contract sizing
  * Matched entry & mark/exit IV (`1.05x Yang-Zhang 20d`), near-ATM BS delta selection (`40Δ-62Δ` long leg),
    dividend yield `q`, `$2.60/contract` round-trip commissions, and conservative SL-before-TP bar ordering
  * True Multi-Phase 5-Cohort Ensemble (Mon / Tue / Wed / Thu / Fri independent cohorts averaged daily)
    so reported performance is NOT a cherry-picked weekday artifact!
  * Built-in Slippage & Close-Only Stress Test Matrix (`$0.02 / $0.04 / $0.06 / $0.10/sh` + `close_only`),
    calendar-year attribution (`annual_returns`), and historical crisis stress tests (`2018 Q4 / 2020 COVID / 2022 Bear`).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path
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
    _norm_yield,
    compute_historical_regime_series,
    evaluate_live_macro_regime,
    yang_zhang_vol_series,
)
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger, safe_read_json

LOG = get_logger("backtest.v5_barbell")

WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri")
ETF_DIV_MAP = {
    "SPY": 0.013, "QQQ": 0.006, "IWM": 0.013, "SMH": 0.006,
    "XLK": 0.007, "XLF": 0.015, "XLE": 0.032, "XLV": 0.016,
    "XLI": 0.014, "XLY": 0.008, "GLD": 0.0, "TLT": 0.038,
}


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_option_price(
    spot: float,
    strike: float,
    t_years: float,
    sigma: float,
    r: float = 0.042,
    q: float = 0.008,
    is_call: bool = True,
) -> float:
    if t_years <= 1e-5:
        return max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
    sigma = max(0.08, min(2.0, sigma))
    vol_sqrt_t = sigma * math.sqrt(t_years)
    d1 = (math.log(max(spot, 1e-4) / max(strike, 1e-4)) + (r - q + 0.5 * sigma * sigma) * t_years) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    disc_q = math.exp(-q * t_years)
    disc_r = math.exp(-r * t_years)
    if is_call:
        return max(0.0, spot * disc_q * _norm_cdf(d1) - strike * disc_r * _norm_cdf(d2))
    return max(0.0, strike * disc_r * _norm_cdf(-d2) - spot * disc_q * _norm_cdf(-d1))


def _bs_delta(
    spot: float,
    strike: float,
    t_years: float,
    sigma: float,
    r: float = 0.042,
    q: float = 0.008,
    is_call: bool = True,
) -> float:
    if t_years <= 1e-5 or sigma <= 0.01:
        return 1.0 if (is_call and spot > strike) else (-1.0 if (not is_call and spot < strike) else 0.0)
    d1 = (math.log(max(spot, 1e-4) / max(strike, 1e-4)) + (r - q + 0.5 * sigma * sigma) * t_years) / (sigma * math.sqrt(t_years))
    disc_q = math.exp(-q * t_years)
    return disc_q * _norm_cdf(d1) if is_call else disc_q * (_norm_cdf(d1) - 1.0)


def _bs_vertical_debit_value(
    spot: float,
    k_long: float,
    k_short: float,
    t_years: float,
    sigma: float,
    direction: str,
    r: float = 0.042,
    q: float = 0.008,
) -> float:
    is_call = direction == "BULL"
    v_long = _bs_option_price(spot, k_long, t_years, sigma, r=r, q=q, is_call=is_call)
    v_short = _bs_option_price(spot, k_short, t_years, sigma, r=r, q=q, is_call=is_call)
    width = abs(k_short - k_long)
    return max(0.0, min(width, v_long - v_short))


def _bs_vertical_pair_or_triple(
    s_close: float,
    s_fav: float,
    s_adv: float,
    k_long: float,
    k_short: float,
    t_years: float,
    sigma: float,
    is_call: bool,
    r: float = 0.042,
    q: float = 0.008,
    need_adv: bool = False,
) -> tuple[float, float, float]:
    """Fused Black-Scholes vertical spread evaluator: precomputes shared log/exp/sqrt terms once per bar."""
    width = abs(k_short - k_long)
    if t_years <= 1e-5:
        if is_call:
            vc = max(0.0, min(width, max(0.0, s_close - k_long) - max(0.0, s_close - k_short)))
            vf = max(0.0, min(width, max(0.0, s_fav - k_long) - max(0.0, s_fav - k_short)))
            va = max(0.0, min(width, max(0.0, s_adv - k_long) - max(0.0, s_adv - k_short))) if need_adv else 0.0
        else:
            vc = max(0.0, min(width, max(0.0, k_long - s_close) - max(0.0, k_short - s_close)))
            vf = max(0.0, min(width, max(0.0, k_long - s_fav) - max(0.0, k_short - s_fav)))
            va = max(0.0, min(width, max(0.0, k_long - s_adv) - max(0.0, k_short - s_adv))) if need_adv else 0.0
        return vc, vf, va

    sig = max(0.08, min(2.0, sigma))
    vst = sig * math.sqrt(t_years)
    inv_vst = 1.0 / vst
    drift = (r - q + 0.5 * sig * sig) * t_years
    dq = math.exp(-q * t_years)
    dr = math.exp(-r * t_years)
    ln_kl = math.log(max(k_long, 1e-4))
    ln_ks = math.log(max(k_short, 1e-4))
    inv_sqrt2 = 1.0 / math.sqrt(2.0)

    def _eval_one(sp: float) -> float:
        ln_s = math.log(max(sp, 1e-4))
        d1_l = (ln_s - ln_kl + drift) * inv_vst
        d2_l = d1_l - vst
        d1_s = (ln_s - ln_ks + drift) * inv_vst
        d2_s = d1_s - vst
        sdq = sp * dq
        if is_call:
            vl = max(0.0, sdq * 0.5 * (1.0 + math.erf(d1_l * inv_sqrt2)) - k_long * dr * 0.5 * (1.0 + math.erf(d2_l * inv_sqrt2)))
            vs = max(0.0, sdq * 0.5 * (1.0 + math.erf(d1_s * inv_sqrt2)) - k_short * dr * 0.5 * (1.0 + math.erf(d2_s * inv_sqrt2)))
        else:
            vl = max(0.0, k_long * dr * 0.5 * (1.0 + math.erf(-d2_l * inv_sqrt2)) - sdq * 0.5 * (1.0 + math.erf(-d1_l * inv_sqrt2)))
            vs = max(0.0, k_short * dr * 0.5 * (1.0 + math.erf(-d2_s * inv_sqrt2)) - sdq * 0.5 * (1.0 + math.erf(-d1_s * inv_sqrt2)))
        return max(0.0, min(width, vl - vs))

    vc = _eval_one(s_close)
    vf = vc if abs(s_fav - s_close) < 1e-9 else _eval_one(s_fav)
    va = (_eval_one(s_adv) if abs(s_adv - s_close) >= 1e-9 else vc) if need_adv else 0.0
    return vc, vf, va


def _fast_pair_corr(ret_np: np.ndarray, prev_idx: int, i1: int, i2: int) -> float:
    """O(1) lazy 60-bar pairwise Pearson correlation (replaces 2,520 full 72x72 DataFrame .corr() builds)."""
    if i1 == i2:
        return 1.0
    s0 = max(0, prev_idx - 59)
    x = ret_np[s0 : prev_idx + 1, i1]
    y = ret_np[s0 : prev_idx + 1, i2]
    m = np.isfinite(x) & np.isfinite(y)
    if int(m.sum()) < 20:
        return 0.0
    xm = x[m]
    ym = y[m]
    dx = xm - float(xm.mean())
    dy = ym - float(ym.mean())
    den = math.sqrt(float((dx * dx).sum()) * float((dy * dy).sum()))
    return float((dx * dy).sum() / den) if den > 1e-12 else 0.0


def _compute_v6_stock_sl(spot: float, ma200: float | None, atr14: float | None, atr_mult: float = 3.2) -> float:
    """v6.0 Volatility-Normalized ATR14 + MA200 structural closing stop-loss (clamped [-14%, -3.5%])."""
    atr_v = float(atr14) if (atr14 is not None and math.isfinite(atr14) and atr14 > 0) else spot * 0.022
    atr_stop = spot - atr_mult * atr_v
    m2_buf = (float(ma200) * 0.985) if (ma200 is not None and math.isfinite(ma200) and 0 < ma200 < spot * 0.995) else 0.0
    raw_sl = max(m2_buf, atr_stop, spot * 0.86)
    return round(min(spot * 0.965, raw_sl), 2)


def _compute_v6_stock_regime_scale(
    us_regime: str,
    breadth_200_pct: float,
    risk_off_scale: float = 0.25,
    neutral_scale: float = 0.55,
    use_breadth: bool = True,
) -> float:
    """v6.0 3-state macro + cross-sectional MA200 breadth dynamic stock exposure scaler."""
    if not use_breadth:
        return risk_off_scale if us_regime == "RISK_OFF" else 1.0
    if us_regime == "RISK_OFF" or breadth_200_pct < 30.0:
        return risk_off_scale
    if us_regime == "NEUTRAL_CHOP" or breadth_200_pct < 50.0:
        return neutral_scale
    return 1.0


def compute_indicators(
    df: pd.DataFrame,
    ma_short: int = 50,
    ma_mid: int = 150,
    ma_long: int = 200,
    atr_period: int = 14,
) -> pd.DataFrame:
    work = df.sort_values("trade_date").copy().reset_index(drop=True)
    c = work["close"].astype(float)
    h = work["high"].astype(float)
    l = work["low"].astype(float)

    work["ma20"] = c.rolling(20).mean()
    work["ma50"] = c.rolling(ma_short).mean()
    work["ma150"] = c.rolling(ma_mid).mean()
    work["ma200"] = c.rolling(ma_long).mean()
    work["ma200_prev"] = work["ma200"].shift(20)

    prev_close = c.shift(1)
    tr = pd.concat([(h - l), (h - prev_close).abs(), (l - prev_close).abs()], axis=1).max(axis=1)
    work["atr"] = tr.rolling(atr_period).mean()

    delta = c.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    work["rsi14"] = (100.0 - (100.0 / (1.0 + gain / loss.replace(0, np.nan)))).fillna(50.0)
    work["high_20d"] = h.rolling(20).max()
    return work


def run_symbol_backtest(
    symbol: str,
    ohlcv: pd.DataFrame,
    settings: dict[str, Any],
) -> dict[str, Any]:
    """Single-asset diagnostic trend/pullback backtest + Chandelier ATR reference levels for underlying chart."""
    bt_cfg = settings["backtest"]
    sc_cfg = settings["screening"]

    strategy_name = str(bt_cfg.get("strategy_version", "v5.2_barbell_multiphase_debit"))
    lookback_days = int(bt_cfg.get("lookback_trading_days", 2520))
    initial_capital = 100000.0
    commission = float(bt_cfg.get("commission_rate", 0.001))
    slippage = float(bt_cfg.get("slippage_rate", 0.0005))
    rf_annual = float(bt_cfg.get("risk_free_rate_annual", 0.042))
    atr_period = int(bt_cfg.get("atr_period", 14))
    sl_atr_mult = float(bt_cfg.get("stop_loss_atr_multiplier", 2.8))
    ma50_buf_atr = float(bt_cfg.get("ma50_exit_buffer_atr", 0.8))
    tp_rr = float(bt_cfg.get("take_profit_rr_ratio", 2.5))
    max_hold = int(bt_cfg.get("max_holding_days", 180))
    cooldown_bars = int(bt_cfg.get("reentry_cooldown_days", 5))

    ma_short = int(sc_cfg.get("ma_short", 50))
    ma_mid = int(sc_cfg.get("ma_mid", 150))
    ma_long = int(sc_cfg.get("ma_long", 200))

    if ohlcv.empty or len(ohlcv) < ma_long + 15:
        return {
            "symbol": symbol,
            "strategy_name": strategy_name,
            "status": "insufficient_data",
            "total_trades": 0,
            "win_rate": 0.0,
            "max_drawdown": 0.0,
            "sharpe_ratio": 0.0,
            "total_return": 0.0,
            "cagr": 0.0,
            "profit_factor": 0.0,
            "suggested_entry": None,
            "suggested_target": None,
            "suggested_stop_loss": None,
            "risk_reward_ratio": None,
            "details": {"bars": len(ohlcv)},
        }

    df = compute_indicators(ohlcv, ma_short, ma_mid, ma_long, atr_period)
    dates_arr = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d").to_numpy()
    open_arr = df["open"].to_numpy(dtype=float)
    high_arr = df["high"].to_numpy(dtype=float)
    low_arr = df["low"].to_numpy(dtype=float)
    close_arr = df["close"].to_numpy(dtype=float)
    ma20_arr = df["ma20"].to_numpy(dtype=float)
    ma50_arr = df["ma50"].to_numpy(dtype=float)
    ma200_arr = df["ma200"].to_numpy(dtype=float)
    ma200_prev_arr = df["ma200_prev"].to_numpy(dtype=float)
    atr_arr = df["atr"].to_numpy(dtype=float)
    rsi_arr = df["rsi14"].to_numpy(dtype=float)
    n_bars = len(close_arr)

    cash = initial_capital
    shares = 0.0
    in_pos = False
    entry_price = 0.0
    entry_date = ""
    stop_price = 0.0
    highest_since_entry = 0.0
    entry_idx = 0
    last_exit_idx = -999

    trades: list[dict[str, Any]] = []
    equity_curve: list[float] = []
    equity_dates: list[str] = []

    start_idx = max(ma_long + 20, n_bars - lookback_days)
    for i in range(start_idx, n_bars):
        p_idx = i - 1
        trade_date = str(dates_arr[i])
        r_open = float(open_arr[i])
        r_low = float(low_arr[i])
        r_close = float(close_arr[i])
        r_ma50 = float(ma50_arr[i])

        if in_pos:
            holding_days = i - entry_idx
            exit_price = None
            exit_reason = None
            p_atr_v = float(atr_arr[p_idx])
            prev_atr = p_atr_v if math.isfinite(p_atr_v) else entry_price * 0.025
            p_high = float(high_arr[p_idx])
            if p_high > highest_since_entry:
                highest_since_entry = p_high
            cand_stop = highest_since_entry - sl_atr_mult * prev_atr
            if cand_stop > stop_price:
                stop_price = cand_stop

            if r_low <= stop_price:
                exit_price = min(r_open, stop_price) * (1.0 - slippage)
                exit_reason = "chandelier_trailing_stop" if stop_price > entry_price else "atr_stop_loss"
            elif math.isfinite(r_ma50) and r_close < (r_ma50 - ma50_buf_atr * prev_atr):
                exit_price = r_close * (1.0 - slippage)
                exit_reason = "trend_break_ma50_buf"
            elif holding_days >= max_hold:
                exit_price = r_close * (1.0 - slippage)
                exit_reason = "max_holding_days"

            if exit_price is not None:
                proceeds = shares * exit_price * (1.0 - commission)
                cost_basis = shares * entry_price * (1.0 + commission)
                pnl = proceeds - cost_basis
                ret_pct = (proceeds / cost_basis) - 1.0 if cost_basis > 0 else 0.0
                cash = proceeds
                trades.append(
                    {
                        "entry_date": entry_date,
                        "exit_date": trade_date,
                        "entry_price": round(entry_price, 4),
                        "exit_price": round(exit_price, 4),
                        "return_pct": round(ret_pct * 100.0, 2),
                        "pnl": round(pnl, 2),
                        "holding_days": holding_days,
                        "exit_reason": exit_reason,
                    }
                )
                shares = 0.0
                in_pos = False
                last_exit_idx = i

        elif (i - last_exit_idx) >= cooldown_bars:
            p_m200 = float(ma200_arr[p_idx])
            p_m200_prev = float(ma200_prev_arr[p_idx])
            p_atr = float(atr_arr[p_idx])
            if math.isfinite(p_m200) and math.isfinite(p_m200_prev) and math.isfinite(p_atr) and p_atr > 0:
                p_close = float(close_arr[p_idx])
                p_m50 = float(ma50_arr[p_idx])
                p_m20 = float(ma20_arr[p_idx])
                p_rsi = float(rsi_arr[p_idx])
                pct_m50 = ((p_close - p_m50) / p_m50) * 100.0 if (math.isfinite(p_m50) and p_m50 > 0) else 99.0

                secular_up = p_close > p_m200 and math.isfinite(p_m50) and p_m50 >= p_m200 * 0.99 and p_m200 > p_m200_prev
                tactical_pullback = (
                    (-1.5 <= pct_m50 <= 10.5)
                    and (38.0 <= p_rsi <= 68.0)
                    and (math.isfinite(p_m20) and p_close >= p_m20 * 0.985)
                )

                if secular_up and tactical_pullback:
                    entry_price = r_open * (1.0 + slippage)
                    risk_per_share = sl_atr_mult * p_atr
                    if entry_price > 0 and risk_per_share > 0:
                        stop_price = entry_price - risk_per_share
                        highest_since_entry = max(entry_price, float(high_arr[p_idx]))
                        shares = cash / (entry_price * (1.0 + commission))
                        cash = 0.0
                        in_pos = True
                        entry_date = trade_date
                        entry_idx = i

        mark_equity = cash + (shares * r_close if in_pos else 0.0)
        equity_curve.append(mark_equity)
        equity_dates.append(trade_date)

    if in_pos:
        last_close = float(close_arr[-1])
        proceeds = shares * last_close * (1.0 - commission)
        cost_basis = shares * entry_price * (1.0 + commission)
        ret_pct = (proceeds / cost_basis) - 1.0 if cost_basis > 0 else 0.0
        trades.append(
            {
                "entry_date": entry_date,
                "exit_date": str(dates_arr[-1]),
                "entry_price": round(entry_price, 4),
                "exit_price": round(last_close, 4),
                "return_pct": round(ret_pct * 100.0, 2),
                "pnl": round(proceeds - cost_basis, 2),
                "holding_days": n_bars - 1 - entry_idx,
                "exit_reason": "open_mark_to_market",
            }
        )

    eq = pd.Series(equity_curve, dtype=float) if equity_curve else pd.Series([initial_capital], dtype=float)
    max_drawdown_pct = round(float(((eq - eq.cummax()) / eq.cummax()).min()) * 100.0, 2)
    daily_returns = eq.pct_change().dropna()
    sharpe = float(((daily_returns.mean() - rf_annual / 252.0) / daily_returns.std()) * math.sqrt(252.0)) if (len(daily_returns) > 1 and float(daily_returns.std()) > 1e-8) else 0.0

    total_return_pct = round(((float(eq.iloc[-1]) / initial_capital) - 1.0) * 100.0, 2)
    years = max(len(eq) / 252.0, 1.0 / 252.0)
    cagr_pct = round((((float(eq.iloc[-1]) / initial_capital) ** (1.0 / years)) - 1.0) * 100.0, 2)

    total_trades = len(trades)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    win_rate_pct = round((len(wins) / total_trades) * 100.0, 2) if total_trades > 0 else 0.0
    gross_profit = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    latest = df.iloc[-1]
    latest_close = float(latest["close"])
    latest_ma50 = float(latest["ma50"]) if pd.notna(latest["ma50"]) else latest_close * 0.94
    latest_atr = float(latest["atr"]) if pd.notna(latest["atr"]) and float(latest["atr"]) > 0 else latest_close * 0.025
    high20 = float(latest["high_20d"]) if pd.notna(latest["high_20d"]) else latest_close

    suggested_entry = round(latest_close, 4)
    chandelier_lvl = high20 - sl_atr_mult * latest_atr
    atr_stop = latest_close - sl_atr_mult * latest_atr
    suggested_stop_loss = round(max(min(chandelier_lvl, latest_close - 1.5 * latest_atr), atr_stop, 0.01), 4)
    risk = max(suggested_entry - suggested_stop_loss, latest_atr)
    suggested_target = round(suggested_entry + tp_rr * risk, 4)
    rr_ratio = round((suggested_target - suggested_entry) / max(0.01, suggested_entry - suggested_stop_loss), 2)

    return {
        "symbol": symbol,
        "strategy_name": strategy_name,
        "status": "ok",
        "total_trades": total_trades,
        "win_rate": win_rate_pct,
        "max_drawdown": max_drawdown_pct,
        "sharpe_ratio": round(sharpe, 2),
        "total_return": total_return_pct,
        "cagr": cagr_pct,
        "profit_factor": profit_factor,
        "suggested_entry": suggested_entry,
        "suggested_target": suggested_target,
        "suggested_stop_loss": suggested_stop_loss,
        "risk_reward_ratio": rr_ratio,
        "details": {
            "latest_trade_date": pd.to_datetime(latest["trade_date"]).strftime("%Y-%m-%d"),
            "latest_close": round(latest_close, 4),
            "latest_ma50": round(latest_ma50, 4),
            "latest_atr14": round(latest_atr, 4),
            "stop_loss_pct": round(((suggested_stop_loss - suggested_entry) / suggested_entry) * 100.0, 2),
            "target_upside_pct": round(((suggested_target - suggested_entry) / suggested_entry) * 100.0, 2),
            "backtest_start_date": equity_dates[0] if equity_dates else None,
            "backtest_end_date": equity_dates[-1] if equity_dates else None,
            "backtest_trading_days": len(equity_dates),
            "avg_holding_days": round(float(np.mean([t["holding_days"] for t in trades])), 1) if trades else 0.0,
            "recent_trades": trades[-25:],
            "equity_curve": [
                {"d": equity_dates[k], "v": round(equity_curve[k], 2)}
                for k in range(0, len(equity_dates), max(1, len(equity_dates) // 48))
            ]
            + ([{"d": equity_dates[-1], "v": round(equity_curve[-1], 2)}] if equity_dates else []),
        },
    }


def _construct_synthetic_debit_ticket(
    symbol: str,
    sector: str,
    spot: float,
    yz_vol: float,
    direction: str,
    max_debit_usd: float = 240.0,
    r: float = 0.042,
    q: float = 0.008,
    iv_mult: float = 1.05,
    entry_slip_sh: float = 0.04,
    comm_side: float = 1.30,
    min_rr: float = 1.20,
) -> dict[str, Any] | None:
    """Constructs a point-in-time 38-DTE near-ATM positive-skew Debit Spread matching live `v5.2` rules:
    - Long leg delta in `[0.40, 0.62]`, short leg delta in `[0.18, 0.48]` (Vega-neutralized).
    - Scale-invariant split-adjusted normalization: for split-adjusted historical prices `< $50`,
      normalizes spot into canonical `$100` pre-split pricing space (exploiting BS degree-1 homogeneity)
      so strike widths and `$0.04/sh` slippage remain realistic across 10-year split histories.
    - Uses exact `entry_slip_sh` per share and `iv_mult` matched with daily mark/exit IV!
    """
    if not math.isfinite(spot) or spot <= 1.0 or yz_vol > 0.55:
        return None
    px_scale = (100.0 / spot) if spot < 50.0 else 1.0
    eff_spot = spot * px_scale
    t_entry = 38.0 / 365.0
    iv_entry = max(0.13, min(0.62, yz_vol * iv_mult))
    is_call = direction == "BULL"
    min_gamma_w = max(1.5, min(5.0, eff_spot * yz_vol * 0.035))

    candidate_widths = [w for w in (2.0, 2.5, 3.0, 4.0, 5.0, 7.5) if w >= min_gamma_w]
    if not candidate_widths:
        return None

    step = 0.5 if eff_spot < 60 else (1.0 if eff_spot < 200 else 2.5)
    # Test ATM and slight OTM anchors matching live 40Δ-62Δ long-leg selector
    multipliers = (1.0, 1.008, 0.992, 1.016) if is_call else (1.0, 0.992, 1.008, 0.984)

    best_ticket = None
    best_score = -999.0
    for w in candidate_widths:
        for mult in multipliers:
            k_long = round((eff_spot * mult) / step) * step
            k_short = (k_long + w) if is_call else max(0.5, k_long - w)
            if not is_call and (k_long - k_short) < min_gamma_w:
                continue
            d_long = abs(_bs_delta(eff_spot, k_long, t_entry, iv_entry, r=r, q=q, is_call=is_call))
            d_short = abs(_bs_delta(eff_spot, k_short, t_entry, iv_entry, r=r, q=q, is_call=is_call))
            if not (0.40 <= d_long <= 0.62) or not (0.18 <= d_short <= 0.48):
                continue

            theo_debit = _bs_vertical_debit_value(eff_spot, k_long, k_short, t_entry, iv_entry, direction, r=r, q=q)
            exec_debit = theo_debit + entry_slip_sh
            debit_1c = exec_debit * 100.0 + comm_side
            max_profit_1c = max(0.0, (w - exec_debit) * 100.0 - comm_side)

            if debit_1c < 45.0 or debit_1c > max_debit_usd or max_profit_1c <= 0:
                continue
            rr = max_profit_1c / debit_1c
            if min_rr <= rr <= 2.60:
                sc = 10.0 - abs(d_long - 0.50) * 50.0 + (4.0 if 130.0 <= debit_1c <= max_debit_usd else 0.0) + min(rr, 1.8) * 2.0
                if sc > best_score:
                    best_score = sc
                    best_ticket = {
                        "symbol": symbol,
                        "sector": sector,
                        "direction": direction,
                        "k_long": k_long,
                        "k_short": k_short,
                        "width": w,
                        "qty": 1,
                        "px_scale": px_scale,
                        "div_q": q,
                        "entry_spot": spot,
                        "entry_iv": iv_entry,
                        "entry_debit_sh": exec_debit,
                        "debit_1c": debit_1c,
                        "unit_debit_1c": debit_1c,
                        "rem_calendar_days": 38.0,
                    }
    return best_ticket


def _prepare_barbell_universe(
    storage: QuantStorage,
    watchlist: list[dict[str, str]],
    settings: dict[str, Any],
    ohlcv_map: dict[str, pd.DataFrame] | None = None,
) -> dict[str, Any] | None:
    req_syms = list(dict.fromkeys([w["symbol"] for w in watchlist] + ["SPY", "VIX", "IRX", "TNX"]))
    bulk = ohlcv_map if ohlcv_map is not None else storage.get_ohlcv_bulk(req_syms)
    spy_df = bulk.get("SPY", pd.DataFrame())
    vix_df = bulk.get("VIX", pd.DataFrame())
    irx_df = bulk.get("IRX", pd.DataFrame())
    regime_hist = compute_historical_regime_series(spy_df, vix_df)
    if regime_hist.empty or len(regime_hist) < 260:
        return None

    cal_dates = regime_hist.index.tolist()
    rf_static = float(settings["backtest"].get("risk_free_rate_annual", 0.042))
    if irx_df is not None and not irx_df.empty and len(irx_df) >= 20:
        irx_w = irx_df.sort_values("trade_date").copy()
        irx_w["td"] = pd.to_datetime(irx_w["trade_date"]).dt.strftime("%Y-%m-%d")
        irx_w = irx_w.drop_duplicates("td", keep="last").set_index("td")
        irx_raw = pd.to_numeric(irx_w["close"], errors="coerce") / 100.0
        rf_series = irx_raw.clip(lower=0.0, upper=0.15).reindex(cal_dates).ffill().bfill().fillna(rf_static)
        rf_rate_source = "^IRX_dynamic"
    else:
        rf_series = pd.Series(rf_static, index=cal_dates, dtype=float)
        rf_rate_source = "static_fallback"
    rf_arr = rf_series.to_numpy(dtype=float)

    close_dict, high_dict, low_dict, yz_dict, rsi_dict = {}, {}, {}, {}, {}
    sector_map: dict[str, str] = {}
    div_map: dict[str, float] = {}

    for item in watchlist:
        sym = item["symbol"]
        sector_map[sym] = item.get("sector", "Other")
        div_map[sym] = ETF_DIV_MAP.get(sym, 0.008)
        odf = bulk.get(sym, pd.DataFrame())
        if odf.empty or len(odf) < 220:
            continue
        w = odf.sort_values("trade_date").copy()
        w["td"] = pd.to_datetime(w["trade_date"]).dt.strftime("%Y-%m-%d")
        w = w.drop_duplicates("td", keep="last")
        c_s = w["close"].astype(float)
        delta = c_s.diff()
        gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
        loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
        rsi_s = (100.0 - (100.0 / (1.0 + gain / loss.replace(0, np.nan)))).fillna(50.0)
        rsi_s.index = w["td"].values

        yz_s = yang_zhang_vol_series(w, 20)
        yz_s.index = w["td"].values
        idx_w = w.set_index("td")

        close_dict[sym] = idx_w["close"].astype(float).reindex(cal_dates).ffill()
        high_dict[sym] = idx_w["high"].astype(float).reindex(cal_dates).ffill()
        low_dict[sym] = idx_w["low"].astype(float).reindex(cal_dates).ffill()
        yz_dict[sym] = yz_s.reindex(cal_dates).ffill().fillna(0.25)
        rsi_dict[sym] = rsi_s.reindex(cal_dates).ffill().fillna(50.0)

    if not close_dict:
        return None

    close_mat = pd.DataFrame(close_dict, index=cal_dates)
    high_mat = pd.DataFrame(high_dict, index=cal_dates)
    low_mat = pd.DataFrame(low_dict, index=cal_dates)
    yz_mat = pd.DataFrame(yz_dict, index=cal_dates)
    rsi_mat = pd.DataFrame(rsi_dict, index=cal_dates)
    raw_ret_mat = close_mat.pct_change(fill_method=None).clip(-0.35, 0.35)
    raw_log_ret_mat = np.log((close_mat / close_mat.shift(1)).clip(lower=0.5, upper=1.8))
    spy_log_ret = np.log((regime_hist["spy_close"] / regime_hist["spy_close"].shift(1)).clip(lower=0.7, upper=1.4)).fillna(0.0)

    ma50_mat = close_mat.rolling(50, min_periods=35).mean()
    ma150_mat = close_mat.rolling(150, min_periods=100).mean()
    ma200_mat = close_mat.rolling(200, min_periods=140).mean()
    prev_c_mat = close_mat.shift(1)
    tr_np = np.maximum(
        (high_mat - low_mat).to_numpy(dtype=float),
        np.maximum(
            np.abs((high_mat - prev_c_mat).to_numpy(dtype=float)),
            np.abs((low_mat - prev_c_mat).to_numpy(dtype=float)),
        ),
    )
    atr14_np = pd.DataFrame(tr_np, index=cal_dates, columns=close_mat.columns).rolling(14, min_periods=10).mean().to_numpy(dtype=float)

    lookback_days = int(settings["backtest"].get("lookback_trading_days", 2520))
    start_idx = max(252, len(cal_dates) - lookback_days)
    sc_cfg = settings["screening"]
    min_bull_p50 = float(sc_cfg.get("min_pullback_below_ma50_pct", -1.5))
    max_bull_p50 = float(sc_cfg.get("max_overextension_above_ma50_pct", 10.0))
    min_buf_ma200 = float(sc_cfg.get("min_buffer_above_ma200_pct", 2.0)) / 100.0
    min_bear_p50 = float(sc_cfg.get("max_bear_distance_below_ma50_pct", -10.5))
    max_bear_p50 = float(sc_cfg.get("min_bear_distance_below_ma50_pct", -0.8))
    min_rsi_long = float(sc_cfg.get("min_rsi_for_new_long", 36.0))
    max_rsi_long = float(sc_cfg.get("max_rsi_for_new_long", 67.0))
    min_rsi_short = float(sc_cfg.get("min_rsi_for_new_short", 34.0))
    max_rsi_short = float(sc_cfg.get("max_rsi_for_new_short", 58.0))

    # Precompute daily t-1 signal pools ONCE (strict 252-bar valid_mask prevents late-IPO zero-padding bias; lazy O(1) pair corr!)
    daily_signals: dict[int, tuple[list[tuple[float, str]], list[tuple[float, str]], None]] = {}
    cols = close_mat.columns.tolist()
    col_to_idx = {sym: k for k, sym in enumerate(cols)}
    close_np = close_mat.to_numpy(dtype=float)
    high_np = high_mat.to_numpy(dtype=float)
    low_np = low_mat.to_numpy(dtype=float)
    yz_np = yz_mat.to_numpy(dtype=float)
    rsi_np = rsi_mat.to_numpy(dtype=float)
    ma50_np = ma50_mat.to_numpy(dtype=float)
    ma150_np = ma150_mat.to_numpy(dtype=float)
    ma200_np = ma200_mat.to_numpy(dtype=float)
    ret_np = raw_ret_mat.to_numpy(dtype=float)
    log_ret_np = raw_log_ret_mat.to_numpy(dtype=float)
    spy_log_np = spy_log_ret.to_numpy(dtype=float)
    notna_close_np = np.isfinite(close_np)
    valid_m200 = notna_close_np & np.isfinite(ma200_np) & (ma200_np > 0)
    breadth_200_arr = np.where(
        valid_m200.sum(axis=1) > 0,
        ((valid_m200 & (close_np >= ma200_np)).sum(axis=1) / np.maximum(1, valid_m200.sum(axis=1))) * 100.0,
        50.0,
    )

    for idx in range(start_idx, len(cal_dates)):
        prev_idx = idx - 1
        win_start = prev_idx - 251
        m_v = spy_log_np[win_start : prev_idx + 1]
        n_win = len(m_v)
        if n_win < 200:
            continue
        m_c = m_v - m_v.mean()
        m_var = float((m_c * m_c).sum() / max(1, n_win - 1))
        if m_var <= 1e-10:
            continue

        # Only symbols with FULL 252 valid close bars enter cross-sectional Z-score & signal eligibility
        valid_mask = notna_close_np[win_start : prev_idx + 1, :].all(axis=0)
        if int(valid_mask.sum()) < 4:
            continue

        s_v = np.nan_to_num(log_ret_np[win_start : prev_idx + 1, :][:, valid_mask], nan=0.0)
        s_c = s_v - s_v.mean(axis=0, keepdims=True)
        cov_vec = (s_c * m_c[:, None]).sum(axis=0) / max(1, n_win - 1)
        betas = np.clip(cov_vec / m_var, -1.2, 2.5)
        eps_mat = s_v - m_v[:, None] * betas[None, :]
        idio_std = np.maximum(eps_mat.std(axis=0), 1e-4)

        ir_12_1 = eps_mat[:-21, :].sum(axis=0) / (idio_std * math.sqrt(max(1, eps_mat.shape[0] - 21)))
        ir_6_1 = eps_mat[-126:-21, :].sum(axis=0) / (idio_std * math.sqrt(105.0))
        ir_3_0 = eps_mat[-63:, :].sum(axis=0) / (idio_std * math.sqrt(63.0))
        res_ir_valid = 0.45 * ir_12_1 + 0.35 * ir_6_1 + 0.20 * ir_3_0
        ir_z_full = np.full(len(cols), np.nan, dtype=float)
        ir_z_full[valid_mask] = (res_ir_valid - res_ir_valid.mean()) / max(float(res_ir_valid.std()), 1e-6)

        px_r = close_np[prev_idx]
        m50_r = ma50_np[prev_idx]
        m150_r = ma150_np[prev_idx]
        m200_r = ma200_np[prev_idx]
        rsi_r = rsi_np[prev_idx]

        valid_k = (
            valid_mask
            & np.isfinite(px_r)
            & (px_r > 1.0)
            & np.isfinite(ir_z_full)
            & np.isfinite(m50_r)
            & (m50_r > 0)
            & np.isfinite(m200_r)
            & (m200_r > 0)
        )
        m150_clean = np.where(np.isfinite(m150_r), m150_r, 0.0)
        rsi_clean = np.where(np.isfinite(rsi_r), rsi_r, 50.0)
        p50_vec = np.where(valid_k, ((px_r - m50_r) / np.where(m50_r > 0, m50_r, 1.0)) * 100.0, 0.0)

        bull_hit = (
            valid_k
            & (px_r >= m200_r * (1.0 + min_buf_ma200))
            & (p50_vec >= min_bull_p50)
            & (p50_vec <= max_bull_p50)
            & (rsi_clean >= min_rsi_long)
            & (rsi_clean <= max_rsi_long)
            & (ir_z_full >= 0.45)
        )
        bear_hit = (
            valid_k
            & (~bull_hit)
            & (px_r < m50_r)
            & ((px_r < m200_r) | (m50_r < m150_clean))
            & (p50_vec >= min_bear_p50)
            & (p50_vec <= max_bear_p50)
            & (rsi_clean >= min_rsi_short)
            & (rsi_clean <= max_rsi_short)
            & (ir_z_full <= -0.45)
        )

        bull_pool = sorted(
            [(float(ir_z_full[k]) + (0.25 if float(p50_vec[k]) <= 6.5 else 0.0), cols[k]) for k in np.flatnonzero(bull_hit)],
            reverse=True,
        )
        bear_pool = sorted(
            [(abs(float(ir_z_full[k])), cols[k]) for k in np.flatnonzero(bear_hit)],
            reverse=True,
        )
        daily_signals[idx] = (bull_pool, bear_pool, None)

    tnx_df = bulk.get("TNX", pd.DataFrame())
    tnx_shock = np.zeros(len(cal_dates), dtype=bool)
    if tnx_df is not None and not tnx_df.empty and len(tnx_df) >= 20:
        tw = tnx_df.sort_values("trade_date").copy()
        tw["td"] = pd.to_datetime(tw["trade_date"]).dt.strftime("%Y-%m-%d")
        tw = tw.drop_duplicates("td", keep="last").set_index("td")
        ts = pd.to_numeric(tw["close"], errors="coerce").apply(_norm_yield).reindex(cal_dates).ffill().bfill()
        tnx_shock = (
            ((ts - ts.shift(1)) * 100.0 >= 10.0)
            | ((ts - ts.shift(5)) * 100.0 >= 15.0)
            | ((ts - ts.shift(15)) * 100.0 >= 25.0)
        ).fillna(False).to_numpy()

    return {
        "regime_hist": regime_hist,
        "cal_dates": cal_dates,
        "start_idx": start_idx,
        "rf_series": rf_series,
        "rf_arr": rf_arr,
        "rf_rate_source": rf_rate_source,
        "tnx_shock": tnx_shock,
        "close_mat": close_mat,
        "high_mat": high_mat,
        "low_mat": low_mat,
        "yz_mat": yz_mat,
        "col_to_idx": col_to_idx,
        "close_np": close_np,
        "high_np": high_np,
        "low_np": low_np,
        "yz_np": yz_np,
        "ma200_np": ma200_np,
        "atr14_np": atr14_np,
        "ret_np": ret_np,
        "breadth_200_arr": breadth_200_arr,
        "spy_ret_arr": regime_hist["spy_ret"].to_numpy(dtype=float),
        "reg_arr": regime_hist["regime"].astype(str).to_numpy(),
        "iso_weeks": [(int(ts.isocalendar()[0]), int(ts.isocalendar()[1])) for ts in pd.to_datetime(cal_dates)],
        "weekdays": [int(ts.weekday()) for ts in pd.to_datetime(cal_dates)],
        "sector_map": sector_map,
        "div_map": div_map,
        "daily_signals": daily_signals,
        "ticket_cache": {},
    }


def _simulate_single_cohort(
    uni: dict[str, Any],
    settings: dict[str, Any],
    rebal_weekday: int,
    slippage_sh: float,
    close_only: bool = False,
) -> dict[str, Any]:
    bt_cfg = settings["backtest"]
    pf_cfg = settings.get("portfolio", {})
    opt_cfg = settings.get("options", {})

    initial_capital = float(pf_cfg.get("reference_capital_usd", 8000.0))
    rf_annual = float(bt_cfg.get("risk_free_rate_annual", 0.042))
    rf_daily = rf_annual / 252.0
    iv_mult = float(bt_cfg.get("option_mark_iv_mult", bt_cfg.get("option_entry_iv_mult", 1.05)))
    comm_side = float(opt_cfg.get("commission_per_leg_usd", 0.65)) * 2.0  # $1.30 per 2-leg contract per side
    min_rr = float(opt_cfg.get("min_reward_risk_ratio", 1.20))

    opt_budget_frac = float(pf_cfg.get("active_options_budget_pct", 25.0)) / 100.0
    max_spreads = int(pf_cfg.get("max_concurrent_spreads", 6))
    max_neutral_bear = int(pf_cfg.get("max_neutral_bear_spreads", 2))
    block_rate_sens = bool(pf_cfg.get("block_rate_sensitive_bull_on_shock", True))
    max_sec_spreads = int(pf_cfg.get("max_sector_spreads", 2))
    max_corr = float(pf_cfg.get("max_pairwise_corr", 0.78))
    tp_mult = float(pf_cfg.get("gtc_take_profit_pct", opt_cfg.get("gtc_tp_gain_mult", 0.65)))
    sl_mult = float(pf_cfg.get("gtc_stop_loss_pct", opt_cfg.get("gtc_sl_loss_mult", 0.40)))
    use_option_sl = bool(pf_cfg.get("use_intraday_option_sl", opt_cfg.get("use_intraday_option_sl", False)))
    roll_dte = float(pf_cfg.get("roll_exit_dte", opt_cfg.get("roll_exit_dte", 14)))

    cal_dates = uni["cal_dates"]
    start_idx = uni["start_idx"]
    rf_arr = uni["rf_arr"]
    col_to_idx = uni["col_to_idx"]
    close_np = uni["close_np"]
    high_np = uni["high_np"]
    low_np = uni["low_np"]
    yz_np = uni["yz_np"]
    spy_ret_arr = uni["spy_ret_arr"]
    reg_arr = uni["reg_arr"]
    iso_weeks = uni["iso_weeks"]
    weekdays = uni["weekdays"]
    sector_map = uni["sector_map"]
    div_map = uni["div_map"]
    daily_signals = uni["daily_signals"]
    tnx_shock = uni.get("tnx_shock")
    ret_np = uni["ret_np"]
    ticket_cache: dict[tuple[Any, ...], dict[str, Any] | None] = uni.get("ticket_cache", {})

    cash = initial_capital
    spy_eq = initial_capital
    interest_usd = 0.0
    bull_pnl = 0.0
    bear_pnl = 0.0
    bull_trades = 0
    bear_trades = 0
    bull_wins = 0
    bear_wins = 0

    open_spreads: list[dict[str, Any]] = []
    port_series: list[float] = []
    spy_series: list[float] = []
    exp_series: list[float] = []
    reg_series: list[str] = []
    last_rebal_wk: tuple[int, int] = (-1, -1)

    for idx in range(start_idx, len(cal_dates)):
        prev_idx = idx - 1
        prev_reg = str(reg_arr[prev_idx])
        rf_ann_t = float(rf_arr[idx])
        rf_daily_t = rf_ann_t / 252.0

        # 1) Cash earns daily money-market yield (dynamic ^IRX or static fallback)
        d_int = cash * rf_daily_t
        cash += d_int
        interest_usd += d_int
        spy_eq *= 1.0 + float(spy_ret_arr[idx])

        # 2) Mark & manage existing open Debit Spreads using EXACT live settings.json GTC bracket rules!
        still_open: list[dict[str, Any]] = []
        active_mark_value = 0.0

        for pos in open_spreads:
            c_i = col_to_idx[pos["symbol"]]
            pos["rem_calendar_days"] -= 365.0 / 252.0
            t_rem = max(0.0, pos["rem_calendar_days"] / 365.0)
            px_scale = float(pos.get("px_scale", 1.0))
            cur_spot = float(close_np[idx, c_i]) * px_scale
            day_hi = float(high_np[idx, c_i]) * px_scale
            day_lo = float(low_np[idx, c_i]) * px_scale
            cur_iv = max(0.12, min(0.85, float(yz_np[idx, c_i]) * iv_mult))
            q = float(pos.get("div_q", 0.008))

            is_call_pos = pos["direction"] == "BULL"
            fav_spot = day_hi if is_call_pos else day_lo
            adv_spot = day_lo if is_call_pos else day_hi
            close_val, fav_val, adv_val = _bs_vertical_pair_or_triple(
                cur_spot,
                fav_spot,
                adv_spot,
                pos["k_long"],
                pos["k_short"],
                t_rem,
                cur_iv,
                is_call=is_call_pos,
                r=rf_ann_t,
                q=q,
                need_adv=(use_option_sl and not close_only),
            )

            tp_sh = min(pos["width"] - 0.04, pos["entry_debit_sh"] * (1.0 + tp_mult))
            sl_sh = max(0.05, pos["entry_debit_sh"] * (1.0 - sl_mult))

            exit_sh = None
            if close_only:
                if use_option_sl and close_val <= sl_sh:
                    exit_sh = max(0.01, close_val - slippage_sh)
                elif close_val >= tp_sh:
                    exit_sh = max(0.01, close_val - slippage_sh)
                elif pos["rem_calendar_days"] <= roll_dte:
                    exit_sh = max(0.01, close_val - slippage_sh)
            else:
                # Strict SL-before-TP when intraday SL is enabled; v5.2 default False (defined-risk spread IS the stop!)
                if use_option_sl and adv_val <= sl_sh:
                    exit_sh = max(0.01, min(sl_sh, close_val) - slippage_sh)
                elif fav_val >= tp_sh:
                    exit_sh = max(0.01, tp_sh - slippage_sh)
                elif pos["rem_calendar_days"] <= roll_dte:
                    exit_sh = max(0.01, close_val - slippage_sh)

            qty = int(pos.get("qty", 1))
            if exit_sh is not None:
                proceeds = max(0.0, (exit_sh * 100.0 - comm_side) * qty)
                cash += proceeds
                pnl = proceeds - pos["debit_1c"]
                if pos["direction"] == "BULL":
                    bull_pnl += pnl
                    bull_trades += 1
                    if pnl > 0:
                        bull_wins += 1
                else:
                    bear_pnl += pnl
                    bear_trades += 1
                    if pnl > 0:
                        bear_wins += 1
            else:
                still_open.append(pos)
                active_mark_value += close_val * 100.0 * qty

        open_spreads = still_open
        total_eq_before_entry = cash + active_mark_value

        # 3) Calendar-anchored weekly entry for this weekday cohort (t-1 close signals only)
        cur_wk = iso_weeks[idx]
        is_rebal = (cur_wk != last_rebal_wk) and (weekdays[idx] >= rebal_weekday)
        if is_rebal:
            last_rebal_wk = cur_wk

        if is_rebal and len(open_spreads) < max_spreads and idx in daily_signals:
            max_opt_dollars = total_eq_before_entry * opt_budget_frac
            avail_opt_dollars = max_opt_dollars - active_mark_value
            # Equity-proportional ticket budget (3.0% = $240 at $8,000 initial capital; scales cleanly over 10Y)
            target_ticket_usd = max(120.0, total_eq_before_entry * 0.03)
            single_contract_cap = min(240.0, target_ticket_usd)

            if avail_opt_dollars >= 95.0:
                bull_pool, bear_pool, _ = daily_signals[idx]
                held_syms = {p["symbol"] for p in open_spreads}
                bull_avail = [(sc, s) for sc, s in bull_pool if s not in held_syms]
                bear_avail = [(sc, s) for sc, s in bear_pool if s not in held_syms]

                if prev_reg == "RISK_ON":
                    desired_plan = [("BULL", s) for _, s in bull_avail[:6]]
                elif prev_reg == "RISK_OFF":
                    desired_plan = [("BEAR", s) for _, s in bear_avail[:4]] + [("BULL", s) for _, s in bull_avail[:2]]
                else:
                    # v5.5+: Prioritize up to 4 Bulls first, then up to `max_neutral_bear` (2) Bear Put hedges
                    nb = min(max_neutral_bear, len(bear_avail))
                    n_bull_first = max(0, max_spreads - nb)
                    desired_plan = (
                        [("BULL", s) for _, s in bull_avail[:n_bull_first]]
                        + [("BEAR", s) for _, s in bear_avail[:nb]]
                        + [("BULL", s) for _, s in bull_avail[n_bull_first:]]
                    )

                sec_counts: dict[str, int] = {}
                for p in open_spreads:
                    sec_counts[p["sector"]] = sec_counts.get(p["sector"], 0) + 1

                for direction, sym in desired_plan:
                    if len(open_spreads) >= max_spreads or avail_opt_dollars < 90.0:
                        break
                    sec = sector_map.get(sym, "Other")
                    if (
                        direction == "BULL"
                        and block_rate_sens
                        and tnx_shock is not None
                        and bool(tnx_shock[prev_idx])
                        and (sym.upper() in RATE_SENSITIVE_SYMBOLS or sec in RATE_SENSITIVE_SECTORS)
                    ):
                        continue
                    if sec_counts.get(sec, 0) >= max_sec_spreads:
                        continue
                    c_i = col_to_idx[sym]
                    too_corr = False
                    for p in open_spreads:
                        if p["direction"] == direction and _fast_pair_corr(ret_np, prev_idx, c_i, col_to_idx[p["symbol"]]) > max_corr:
                            too_corr = True
                            break
                    if too_corr:
                        continue

                    eff_cap = round(min(single_contract_cap, avail_opt_dollars, 240.0), 2)
                    t_key = (prev_idx, sym, direction, round(slippage_sh, 4), eff_cap)
                    if t_key in ticket_cache:
                        cached_tk = ticket_cache[t_key]
                        ticket = cached_tk.copy() if cached_tk is not None else None
                    else:
                        spot_entry = float(close_np[prev_idx, c_i])
                        yz_entry = float(yz_np[prev_idx, c_i])
                        cached_tk = _construct_synthetic_debit_ticket(
                            sym, sec, spot_entry, yz_entry, direction,
                            max_debit_usd=eff_cap,
                            r=rf_ann_t, q=div_map.get(sym, 0.008),
                            iv_mult=iv_mult, entry_slip_sh=slippage_sh,
                            comm_side=comm_side, min_rr=min_rr,
                        )
                        ticket_cache[t_key] = cached_tk
                        ticket = cached_tk.copy() if cached_tk is not None else None
                    if ticket:
                        unit_cost = ticket["unit_debit_1c"]
                        max_spend = min(target_ticket_usd, avail_opt_dollars, cash * 0.25)
                        qty = int(max_spend // unit_cost) if unit_cost > 0 else 0
                        if qty >= 1:
                            total_cost = unit_cost * qty
                            ticket["qty"] = qty
                            ticket["debit_1c"] = total_cost
                            cash -= total_cost
                            avail_opt_dollars -= total_cost
                            px_scale = float(ticket.get("px_scale", 1.0))
                            cur_s = float(close_np[idx, c_i]) * px_scale
                            cur_v = max(0.12, min(0.85, float(yz_np[idx, c_i]) * iv_mult))
                            eod_val = _bs_vertical_debit_value(cur_s, ticket["k_long"], ticket["k_short"], 37.0 / 365.0, cur_v, direction, r=rf_ann_t, q=ticket["div_q"])
                            active_mark_value += eod_val * 100.0 * qty
                            open_spreads.append(ticket)
                            sec_counts[sec] = sec_counts.get(sec, 0) + 1

        day_total_eq = cash + active_mark_value
        port_series.append(day_total_eq)
        spy_series.append(spy_eq)
        exp_series.append(round(active_mark_value / max(1.0, day_total_eq), 4))
        reg_series.append(prev_reg)

    sim_dates = cal_dates[start_idx:]
    p_eq = pd.Series(port_series, index=sim_dates, dtype=float)
    b_eq = pd.Series(spy_series, index=sim_dates, dtype=float)
    p_tot = ((float(p_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0
    b_tot = ((float(b_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0
    p_dd = float(((p_eq - p_eq.cummax()) / p_eq.cummax()).min()) * 100.0
    p_ret = p_eq.pct_change().dropna()
    rf_daily_s = (uni["rf_series"].iloc[start_idx:] / 252.0).reindex(p_ret.index).fillna(rf_daily)
    p_ex = p_ret - rf_daily_s
    p_sharpe = float((p_ex.mean() / max(float(p_ex.std()), 1e-8)) * math.sqrt(252.0))
    total_trades = bull_trades + bear_trades
    total_wins = bull_wins + bear_wins

    return {
        "weekday": WEEKDAY_NAMES[rebal_weekday],
        "p_eq": p_eq,
        "b_eq": b_eq,
        "exp_series": exp_series,
        "reg_series": reg_series,
        "total_return_pct": round(p_tot, 2),
        "spy_return_pct": round(b_tot, 2),
        "max_dd_pct": round(p_dd, 2),
        "sharpe": round(p_sharpe, 2),
        "interest_usd": round(interest_usd, 2),
        "bull_pnl_usd": round(bull_pnl, 2),
        "bear_pnl_usd": round(bear_pnl, 2),
        "bull_trades": bull_trades,
        "bear_trades": bear_trades,
        "bull_wins": bull_wins,
        "bear_wins": bear_wins,
        "total_trades": total_trades,
        "total_wins": total_wins,
    }


def run_walkforward_barbell_backtest(
    storage: QuantStorage,
    watchlist: list[dict[str, str]],
    settings: dict[str, Any],
    ohlcv_map: dict[str, pd.DataFrame] | None = None,
) -> dict[str, Any]:
    """Runs a true 5-cohort (Mon-Fri) multi-phase walk-forward Barbell simulation + slippage & close-only stress matrix."""
    uni = _prepare_barbell_universe(storage, watchlist, settings, ohlcv_map=ohlcv_map)
    if not uni:
        return {}

    bt_cfg = settings["backtest"]
    pf_cfg = settings.get("portfolio", {})
    initial_capital = float(pf_cfg.get("reference_capital_usd", 8000.0))
    rf_annual = float(bt_cfg.get("risk_free_rate_annual", 0.042))
    rf_daily = rf_annual / 252.0
    base_slip = float(bt_cfg.get("option_slippage_per_share", 0.04))

    # 1) Primary 5-Cohort Multi-Phase Ensemble (Mon / Tue / Wed / Thu / Fri)
    cohorts = [_simulate_single_cohort(uni, settings, wd, slippage_sh=base_slip, close_only=False) for wd in range(5)]
    sim_dates = uni["cal_dates"][uni["start_idx"] :]

    p_eq = sum(c["p_eq"] for c in cohorts) / 5.0
    b_eq = cohorts[0]["b_eq"]
    avg_exp_daily = np.mean([c["exp_series"] for c in cohorts], axis=0)
    reg_series = cohorts[0]["reg_series"]

    p_ret = p_eq.pct_change().dropna()
    b_ret = b_eq.pct_change().dropna()
    years = max(len(p_eq) / 252.0, 1.0 / 252.0)
    rf_sim_ann = uni["rf_series"].iloc[uni["start_idx"] :]
    rf_rate_source = str(uni.get("rf_rate_source", "static_fallback"))
    avg_rf_rate_pct = round(float(rf_sim_ann.mean() * 100.0), 2)
    rf_daily_s = (rf_sim_ann / 252.0).reindex(p_ret.index).fillna(rf_daily)
    p_ex = p_ret - rf_daily_s
    b_ex = b_ret - rf_daily_s

    p_tot = ((float(p_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0
    b_tot = ((float(b_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0
    p_cagr = (((float(p_eq.iloc[-1]) / initial_capital) ** (1.0 / years)) - 1.0) * 100.0
    b_cagr = (((float(b_eq.iloc[-1]) / initial_capital) ** (1.0 / years)) - 1.0) * 100.0

    p_vol = float(p_ret.std() * math.sqrt(252.0)) if len(p_ret) > 5 else 0.08
    b_vol = float(b_ret.std() * math.sqrt(252.0)) if len(b_ret) > 5 else 0.16
    p_sharpe = float((p_ex.mean() / max(float(p_ex.std()), 1e-8)) * math.sqrt(252.0))
    b_sharpe = float((b_ex.mean() / max(float(b_ex.std()), 1e-8)) * math.sqrt(252.0))

    downside = p_ex[p_ex < 0.0]
    down_std = float(np.sqrt((downside ** 2).mean()) * math.sqrt(252.0)) if len(downside) > 2 else max(p_vol, 0.04)
    p_sortino = float((p_ex.mean() * 252.0) / max(down_std, 0.01))

    p_dd = float(((p_eq - p_eq.cummax()) / p_eq.cummax()).min()) * 100.0
    b_dd = float(((b_eq - b_eq.cummax()) / b_eq.cummax()).min()) * 100.0
    calmar = p_cagr / max(abs(p_dd), 0.5)

    active_ret = p_ret - b_ret
    info_ratio = float((active_ret.mean() * 252.0) / max(float(active_ret.std() * math.sqrt(252.0)), 0.005))
    b_var = float(b_ret.var())
    beta = float(p_ret.cov(b_ret) / b_var) if b_var > 1e-10 else 0.10
    jensen_alpha = (float(p_ex.mean()) - beta * float(b_ex.mean())) * 252.0 * 100.0

    m_df = pd.DataFrame({"p": p_eq})
    m_df.index = pd.to_datetime(m_df.index)
    m_rets = m_df["p"].resample("ME").last().pct_change().dropna()
    monthly_wr = round((float((m_rets > 0).sum()) / len(m_rets)) * 100.0, 1) if len(m_rets) > 0 else 50.0

    cohort_rets = {c["weekday"]: c["total_return_pct"] for c in cohorts}
    cohort_vals = list(cohort_rets.values())
    avg_trades = round(float(np.mean([c["total_trades"] for c in cohorts])))
    avg_bull_tr = round(float(np.mean([c["bull_trades"] for c in cohorts])), 1)
    avg_bear_tr = round(float(np.mean([c["bear_trades"] for c in cohorts])), 1)
    avg_wins = sum(c["total_wins"] for c in cohorts)
    tot_tr_all = sum(c["total_trades"] for c in cohorts)
    bull_w_all = sum(c["bull_wins"] for c in cohorts)
    bull_t_all = sum(c["bull_trades"] for c in cohorts)
    bear_w_all = sum(c["bear_wins"] for c in cohorts)
    bear_t_all = sum(c["bear_trades"] for c in cohorts)

    # 2) Real Multi-Phase Stress Tests (5-cohort average per scenario!)
    stress_tests: dict[str, dict[str, float]] = {}
    for lbl, slp, co in (
        ("slip_002", 0.02, False),
        ("slip_004", 0.04, False),
        ("slip_006", 0.06, False),
        ("slip_010", 0.10, False),
        ("close_only_004", 0.04, True),
    ):
        if abs(slp - base_slip) < 1e-6 and not co:
            sc_cohorts = cohorts
        else:
            sc_cohorts = [_simulate_single_cohort(uni, settings, wd, slippage_sh=slp, close_only=co) for wd in range(5)]
        sc_eq = sum(x["p_eq"] for x in sc_cohorts) / 5.0
        sc_r = sc_eq.pct_change().dropna()
        sc_ex = sc_r - rf_daily_s.reindex(sc_r.index).fillna(rf_daily)
        stress_tests[lbl] = {
            "return_pct": round(((float(sc_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0, 2),
            "ending_equity": round(float(sc_eq.iloc[-1]), 2),
            "sharpe": round(float((sc_ex.mean() / max(float(sc_ex.std()), 1e-8)) * math.sqrt(252.0)), 2),
            "max_dd_pct": round(float(((sc_eq - sc_eq.cummax()) / sc_eq.cummax()).min()) * 100.0, 2),
            "options_pnl_usd": round(float(np.mean([x["bull_pnl_usd"] + x["bear_pnl_usd"] for x in sc_cohorts])), 0),
        }

    # 3) Calendar-year performance & drawdown attribution (`annual_returns`)
    eq_df = pd.DataFrame({"p": p_eq.values, "b": b_eq.values}, index=pd.to_datetime(sim_dates))
    annual_returns: list[dict[str, Any]] = []
    prev_p_last: float | None = None
    prev_b_last: float | None = None
    for yr, grp in eq_df.groupby(eq_df.index.year):
        if len(grp) < 5:
            prev_p_last = float(grp["p"].iloc[-1])
            prev_b_last = float(grp["b"].iloc[-1])
            continue
        p_base = prev_p_last if prev_p_last is not None else float(grp["p"].iloc[0])
        b_base = prev_b_last if prev_b_last is not None else float(grp["b"].iloc[0])
        p_yr_s = pd.concat([pd.Series([p_base]), grp["p"].reset_index(drop=True)], ignore_index=True)
        b_yr_s = pd.concat([pd.Series([b_base]), grp["b"].reset_index(drop=True)], ignore_index=True)
        yr_p_pct = ((float(grp["p"].iloc[-1]) / max(p_base, 1e-6)) - 1.0) * 100.0
        yr_b_pct = ((float(grp["b"].iloc[-1]) / max(b_base, 1e-6)) - 1.0) * 100.0
        yr_p_dd = float(((p_yr_s - p_yr_s.cummax()) / p_yr_s.cummax()).min()) * 100.0
        yr_b_dd = float(((b_yr_s - b_yr_s.cummax()) / b_yr_s.cummax()).min()) * 100.0
        annual_returns.append(
            {
                "year": int(yr),
                "port_pct": round(yr_p_pct, 2),
                "spy_pct": round(yr_b_pct, 2),
                "excess_pct": round(yr_p_pct - yr_b_pct, 2),
                "port_dd_pct": round(yr_p_dd, 2),
                "spy_dd_pct": round(yr_b_dd, 2),
            }
        )
        prev_p_last = float(grp["p"].iloc[-1])
        prev_b_last = float(grp["b"].iloc[-1])

    # 4) Historical Crisis Stress Episodes (only included when overlapping sim_dates by >= 10 bars)
    crisis_stress: list[dict[str, Any]] = []
    crisis_defs = (
        ("2018 Q4", "2018-09-20", "2018-12-24"),
        ("2020 COVID", "2020-02-19", "2020-03-23"),
        ("2022 Bear", "2022-01-03", "2022-10-12"),
    )
    for c_label, c_start, c_end in crisis_defs:
        sub = eq_df.loc[(eq_df.index >= pd.Timestamp(c_start)) & (eq_df.index <= pd.Timestamp(c_end))]
        if len(sub) >= 10:
            cp = sub["p"]
            cb = sub["b"]
            c_p_pct = ((float(cp.iloc[-1]) / max(float(cp.iloc[0]), 1e-6)) - 1.0) * 100.0
            c_b_pct = ((float(cb.iloc[-1]) / max(float(cb.iloc[0]), 1e-6)) - 1.0) * 100.0
            c_p_dd = float(((cp - cp.cummax()) / cp.cummax()).min()) * 100.0
            c_b_dd = float(((cb - cb.cummax()) / cb.cummax()).min()) * 100.0
            crisis_stress.append(
                {
                    "label": c_label,
                    "port_pct": round(c_p_pct, 2),
                    "spy_pct": round(c_b_pct, 2),
                    "port_dd_pct": round(c_p_dd, 2),
                    "spy_dd_pct": round(c_b_dd, 2),
                }
            )

    step = max(1, math.ceil(len(sim_dates) / 260))
    sample_indices = list(range(0, len(sim_dates), step))
    if sample_indices and sample_indices[-1] != len(sim_dates) - 1:
        sample_indices.append(len(sim_dates) - 1)
    curve = [
        {
            "d": sim_dates[k],
            "p": round(float(p_eq.iloc[k]), 2),
            "spy": round(float(b_eq.iloc[k]), 2),
            "exp": round(float(avg_exp_daily[k]) * 100.0, 1),
            "reg": reg_series[k],
        }
        for k in sample_indices
    ]

    lookback_years = round(len(sim_dates) / 252.0, 1)
    survivorship_note_zh = (
        "提示：本回測採用 2026 年靜態 72 隻美股／ETF 名單，存在倖存者偏差（未含歷史退市或掉隊股）；"
        "7 隻 2019–2021 後上市標的（UBER/CRWD/PLTR/RKLB/SOFI/HOOD/NU）皆於滿 252 個交易日後動態納入，"
        "不參與上市前橫截面評分。歷史無風險利率優先採用 ^IRX 13 週美債實績。"
    )

    # 5) Honest Unified-Wallet Structure Comparison (v6.0 Risk-Parity + ATR/MA200 Stop + 3-State Breadth Regime):
    risk_off_scale = float(pf_cfg.get("stock_risk_off_scale", 0.25))
    neutral_scale = float(pf_cfg.get("stock_neutral_scale", 0.55))
    atr_stop_mult = float(pf_cfg.get("stock_atr_stop_mult", 3.2))
    use_inv_vol = bool(pf_cfg.get("stock_use_inv_vol_parity", True))
    use_breadth_reg = bool(pf_cfg.get("stock_use_breadth_regime", True))
    hold_through_leader = bool(pf_cfg.get("stock_hold_through_if_leader", True))
    stk_hold_days = float(pf_cfg.get("stock_hold_days", 24.0))
    block_rs = bool(pf_cfg.get("block_rate_sensitive_bull_on_shock", True))
    max_spreads_cfg = int(pf_cfg.get("max_concurrent_spreads", 6))
    max_nb_cfg = int(pf_cfg.get("max_neutral_bear_spreads", 2))
    max_sec_cfg = int(pf_cfg.get("max_sector_spreads", 2))
    max_corr_cfg = float(pf_cfg.get("max_pairwise_corr", 0.78))
    tp_mult_cfg = float(pf_cfg.get("gtc_take_profit_pct", settings.get("options", {}).get("gtc_tp_gain_mult", 0.65)))
    roll_dte_cfg = float(pf_cfg.get("roll_exit_dte", settings.get("options", {}).get("roll_exit_dte", 14)))
    min_rr_cfg = float(settings.get("options", {}).get("min_reward_risk_ratio", 1.20))
    iv_mult_cfg = float(bt_cfg.get("option_mark_iv_mult", bt_cfg.get("option_entry_iv_mult", 1.05)))
    comm_side_2l = float(settings.get("options", {}).get("commission_per_leg_usd", 0.65)) * 2.0
    tnx_sh_arr = uni.get("tnx_shock")
    ma200_arr_u = uni["ma200_np"]
    atr14_arr_u = uni["atr14_np"]
    ret_np_u = uni["ret_np"]
    breadth_arr_u = uni["breadth_200_arr"]
    tk_cache_u: dict[tuple[Any, ...], dict[str, Any] | None] = uni.get("ticket_cache", {})

    def _sim_unified_wallet_ensemble(
        stock_frac: float,
        opt_frac: float,
        single_call_mode: bool = False,
    ) -> tuple[dict[str, Any], list[float]]:
        ens_cohs = []
        for wd in range(5):
            cash_w = initial_capital
            stk_pos: list[dict[str, Any]] = []
            opt_pos: list[dict[str, Any]] = []
            eq_w: list[float] = []
            last_wk_w = (-1, -1)

            for idx_w in range(uni["start_idx"], len(uni["cal_dates"])):
                pidx = idx_w - 1
                prev_reg = str(uni["reg_arr"][pidx])
                prev_br = float(breadth_arr_u[pidx])
                rft = float(uni["rf_arr"][idx_w])
                cash_w += cash_w * (rft / 252.0)

                reg_mult = _compute_v6_stock_regime_scale(
                    prev_reg,
                    prev_br,
                    risk_off_scale=risk_off_scale,
                    neutral_scale=neutral_scale,
                    use_breadth=use_breadth_reg,
                )
                eff_stk_max_n = max(2, int(round(6 * reg_mult))) if stock_frac > 0 else 0

                # Build today's top-6 eligible BULL leader set for 24d Hold-Through check (don't churn an existing top-6 leader on minor chop)
                top_leaders_today: set[str] = set()
                if stock_frac > 0 and idx_w in uni["daily_signals"]:
                    bp_today, _, _ = uni["daily_signals"][idx_w]
                    for _, sym_l in bp_today:
                        sec_l = uni["sector_map"].get(sym_l, "Other")
                        if block_rs and tnx_sh_arr is not None and bool(tnx_sh_arr[pidx]) and (sym_l.upper() in RATE_SENSITIVE_SYMBOLS or sec_l in RATE_SENSITIVE_SECTORS):
                            continue
                        top_leaders_today.add(sym_l)
                        if len(top_leaders_today) >= max(6, eff_stk_max_n):
                            break

                # A) Mark & manage Stock Sleeve (initial 3.2x ATR14 floor + rising dynamic MA200*0.985 trend stop + 24d Hold-Through)
                kept_stk: list[dict[str, Any]] = []
                val_stk = 0.0
                for p in stk_pos:
                    ci = uni["col_to_idx"][p["symbol"]]
                    p["held"] += 365.0 / 252.0
                    cs = float(uni["close_np"][idx_w, ci])
                    m2_now = float(ma200_arr_u[idx_w, ci])
                    dyn_m2_sl = (m2_now * 0.985) if (math.isfinite(m2_now) and m2_now > 0) else 0.0
                    eff_sl = max(p["sl_px"], dyn_m2_sl)
                    hit_sl = eff_sl > 0 and cs <= eff_sl
                    if hit_sl:
                        cash_w += p["sh"] * cs * 0.9995 * 0.9995
                    elif p["held"] >= stk_hold_days:
                        if hold_through_leader and (p["symbol"] in top_leaders_today) and (len(kept_stk) < eff_stk_max_n):
                            p["held"] = 0.0
                            if dyn_m2_sl > p["sl_px"] and dyn_m2_sl < cs * 0.995:
                                p["sl_px"] = dyn_m2_sl
                            kept_stk.append(p)
                            val_stk += p["sh"] * cs
                        else:
                            cash_w += p["sh"] * cs * 0.9995 * 0.9995
                    else:
                        kept_stk.append(p)
                        val_stk += p["sh"] * cs
                stk_pos = kept_stk

                # B) Mark & manage Option Sleeve (Debit Spreads or realistic-VRP Single-Leg Call)
                kept_opt: list[dict[str, Any]] = []
                val_opt = 0.0
                for p in opt_pos:
                    ci = uni["col_to_idx"][p["symbol"]]
                    p["rem_calendar_days"] -= 365.0 / 252.0
                    tr = max(0.0, p["rem_calendar_days"] / 365.0)
                    ps = float(p.get("px_scale", 1.0))
                    cs = float(uni["close_np"][idx_w, ci]) * ps
                    if single_call_mode:
                        iv_m = max(0.12, min(0.85, float(uni["yz_np"][idx_w, ci]) * 1.12))
                        cv = _bs_option_price(cs, p["k_long"], tr, iv_m, r=rft, q=p["div_q"], is_call=True)
                        if p["rem_calendar_days"] <= roll_dte_cfg:
                            cash_w += max(0.0, (max(0.01, cv - 0.03) * 100.0 - 0.65) * p["qty"])
                        else:
                            kept_opt.append(p)
                            val_opt += cv * 100.0 * p["qty"]
                    else:
                        hs = float(uni["high_np"][idx_w, ci]) * ps
                        ls = float(uni["low_np"][idx_w, ci]) * ps
                        iv_m = max(0.12, min(0.85, float(uni["yz_np"][idx_w, ci]) * iv_mult_cfg))
                        is_bull_o = p["direction"] == "BULL"
                        fav = hs if is_bull_o else ls
                        cv, fv, _ = _bs_vertical_pair_or_triple(
                            cs, fav, cs, p["k_long"], p["k_short"], tr, iv_m,
                            is_call=is_bull_o, r=rft, q=p["div_q"], need_adv=False,
                        )
                        tp_sh = min(p["width"] - 0.04, p["entry_debit_sh"] * (1.0 + tp_mult_cfg))
                        ex_sh = None
                        if fv >= tp_sh:
                            ex_sh = max(0.01, tp_sh - base_slip)
                        elif p["rem_calendar_days"] <= roll_dte_cfg:
                            ex_sh = max(0.01, cv - base_slip)
                        if ex_sh is not None:
                            cash_w += max(0.0, (ex_sh * 100.0 - comm_side_2l) * p["qty"])
                        else:
                            kept_opt.append(p)
                            val_opt += cv * 100.0 * p["qty"]
                opt_pos = kept_opt

                tot_w = cash_w + val_stk + val_opt
                wk_w = uni["iso_weeks"][idx_w]
                is_rb = (wk_w != last_wk_w) and (uni["weekdays"][idx_w] >= wd)
                if is_rb:
                    last_wk_w = wk_w

                if is_rb and idx_w in uni["daily_signals"]:
                    bp_w, sp_w, _ = uni["daily_signals"][idx_w]

                    # 1) Stock Sleeve Entries (from unified cash_w, 3-state breadth scaled + normalized Inverse-Vol Risk Parity!)
                    if stock_frac > 0 and len(stk_pos) < eff_stk_max_n:
                        eff_s_frac = stock_frac * reg_mult
                        avail_s = min(tot_w * eff_s_frac - val_stk, cash_w * 0.96)
                        if avail_s >= 80.0:
                            held_s = {p["symbol"] for p in stk_pos}
                            sec_s: dict[str, int] = {}
                            for p in stk_pos:
                                sec_s[p["sec"]] = sec_s.get(p["sec"], 0) + 1
                            cands_s: list[tuple[str, str, int, float, float]] = []
                            for _, sym in bp_w:
                                if len(stk_pos) + len(cands_s) >= eff_stk_max_n or sym in held_s:
                                    continue
                                sec_nm = uni["sector_map"].get(sym, "Other")
                                if block_rs and tnx_sh_arr is not None and bool(tnx_sh_arr[pidx]) and (sym.upper() in RATE_SENSITIVE_SYMBOLS or sec_nm in RATE_SENSITIVE_SECTORS):
                                    continue
                                if sec_s.get(sec_nm, 0) >= 2:
                                    continue
                                ci = uni["col_to_idx"][sym]
                                prev_cis = [uni["col_to_idx"][p["symbol"]] for p in stk_pos] + [x[2] for x in cands_s]
                                if any(_fast_pair_corr(ret_np_u, pidx, ci, pci) > max_corr_cfg for pci in prev_cis):
                                    continue
                                se = float(uni["close_np"][pidx, ci])
                                if not math.isfinite(se) or se <= 1.0:
                                    continue
                                yz_s = min(0.52, max(0.13, float(uni["yz_np"][pidx, ci])))
                                cands_s.append((sym, sec_nm, ci, se, yz_s))
                                sec_s[sec_nm] = sec_s.get(sec_nm, 0) + 1

                            if cands_s:
                                if use_inv_vol:
                                    rw = np.array([1.0 / x[4] for x in cands_s], dtype=float)
                                    rw = np.clip(rw / rw.mean(), 0.55, 1.65)
                                    wn = rw / rw.sum()
                                else:
                                    wn = np.full(len(cands_s), 1.0 / len(cands_s))
                                deploy_s = avail_s
                                cap_per_stk = max(120.0, tot_w * eff_s_frac * 0.35)
                                for (sym, sec_nm, ci, se, _), wf in zip(cands_s, wn):
                                    spend_s = min(deploy_s * float(wf), avail_s, cap_per_stk)
                                    if spend_s < 80.0:
                                        continue
                                    atr_e = float(atr14_arr_u[pidx, ci]) if np.isfinite(atr14_arr_u[pidx, ci]) and float(atr14_arr_u[pidx, ci]) > 0 else se * 0.025
                                    m2_e = float(ma200_arr_u[pidx, ci])
                                    m2_sl = (m2_e * 0.985) if (math.isfinite(m2_e) and 0 < m2_e < se * 0.995) else 0.0
                                    sl_px = max(se - atr_stop_mult * atr_e, m2_sl)
                                    sh_s = (spend_s / 1.0005) / (se * 1.0005)
                                    cash_w -= spend_s
                                    avail_s -= spend_s
                                    val_stk += sh_s * float(uni["close_np"][idx_w, ci])
                                    stk_pos.append({"symbol": sym, "sec": sec_nm, "sh": sh_s, "held": 0.0, "sl_px": sl_px})

                    # 2) Option Sleeve Entries (from remaining unified cash_w, breadth-aware!)
                    max_o_n = 2 if single_call_mode else max_spreads_cfg
                    if opt_frac > 0 and len(opt_pos) < max_o_n:
                        avail_o = min(tot_w * opt_frac - val_opt, cash_w * 0.95)
                        t_pct = 0.125 if single_call_mode else 0.03
                        target_o = max(120.0, tot_w * t_pct)
                        unit_cap_o = target_o if single_call_mode else min(240.0, target_o)
                        if avail_o >= 90.0:
                            held_o = {p["symbol"] for p in opt_pos}
                            b_av = [(sc, s) for sc, s in bp_w if s not in held_o]
                            s_av = [(sc, s) for sc, s in sp_w if s not in held_o]
                            if single_call_mode or (prev_reg == "RISK_ON" and (not use_breadth_reg or prev_br >= 45.0)):
                                plan_o = [("BULL", s) for _, s in b_av[:6]]
                            elif prev_reg == "RISK_OFF" or (use_breadth_reg and prev_br < 30.0):
                                plan_o = [("BEAR", s) for _, s in s_av[:4]] + [("BULL", s) for _, s in b_av[:2]]
                            else:
                                nb = min(max_nb_cfg, len(s_av))
                                n_bf = max(0, max_spreads_cfg - nb)
                                plan_o = [("BULL", s) for _, s in b_av[:n_bf]] + [("BEAR", s) for _, s in s_av[:nb]] + [("BULL", s) for _, s in b_av[n_bf:]]
                            sec_o: dict[str, int] = {}
                            for p in opt_pos:
                                sec_o[p["sector"]] = sec_o.get(p["sector"], 0) + 1
                            for dir_o, sym in plan_o:
                                if len(opt_pos) >= max_o_n or avail_o < 90.0:
                                    break
                                sec_nm = uni["sector_map"].get(sym, "Other")
                                if dir_o == "BULL" and block_rs and tnx_sh_arr is not None and bool(tnx_sh_arr[pidx]) and (sym.upper() in RATE_SENSITIVE_SYMBOLS or sec_nm in RATE_SENSITIVE_SECTORS):
                                    continue
                                if sec_o.get(sec_nm, 0) >= max_sec_cfg:
                                    continue
                                ci = uni["col_to_idx"][sym]
                                too_c = any(
                                    (p["direction"] == dir_o and _fast_pair_corr(ret_np_u, pidx, ci, uni["col_to_idx"][p["symbol"]]) > max_corr_cfg)
                                    for p in opt_pos
                                )
                                if too_c:
                                    continue
                                se = float(uni["close_np"][pidx, ci])
                                yze = float(uni["yz_np"][pidx, ci])
                                q_div = uni["div_map"].get(sym, 0.008)
                                if single_call_mode:
                                    if not math.isfinite(se) or se <= 1.0 or yze > 0.55:
                                        continue
                                    ps = (100.0 / se) if se < 50.0 else 1.0
                                    es = se * ps
                                    ive = max(0.14, min(0.75, yze * 1.20))
                                    step_k = 0.5 if es < 60 else (1.0 if es < 200 else 2.5)
                                    k_pick = round(es / step_k) * step_k
                                    px_c = _bs_option_price(es, k_pick, 38.0 / 365.0, ive, r=rft, q=q_div, is_call=True) + 0.03
                                    u_c = px_c * 100.0 + 0.65
                                    if u_c <= 0 or u_c > min(target_o, avail_o):
                                        continue
                                    qty_c = int(min(target_o, avail_o) // u_c)
                                    if qty_c < 1:
                                        continue
                                    cost_c = u_c * qty_c
                                    cash_w -= cost_c
                                    avail_o -= cost_c
                                    cv0 = _bs_option_price(float(uni["close_np"][idx_w, ci]) * ps, k_pick, 37.0 / 365.0, max(0.12, min(0.85, float(uni["yz_np"][idx_w, ci]) * 1.12)), r=rft, q=q_div, is_call=True)
                                    val_opt += cv0 * 100.0 * qty_c
                                    opt_pos.append({"symbol": sym, "sector": sec_nm, "direction": "BULL", "k_long": k_pick, "px_scale": ps, "div_q": q_div, "qty": qty_c, "rem_calendar_days": 38.0})
                                    sec_o[sec_nm] = sec_o.get(sec_nm, 0) + 1
                                else:
                                    eff_cap_o = round(min(unit_cap_o, avail_o, 240.0), 2)
                                    tk_key = (pidx, sym, dir_o, round(base_slip, 4), eff_cap_o)
                                    if tk_key in tk_cache_u:
                                        c_tk = tk_cache_u[tk_key]
                                        tk = c_tk.copy() if c_tk is not None else None
                                    else:
                                        c_tk = _construct_synthetic_debit_ticket(
                                            sym, sec_nm, se, yze, dir_o,
                                            max_debit_usd=eff_cap_o,
                                            r=rft, q=q_div, iv_mult=iv_mult_cfg,
                                            entry_slip_sh=base_slip, comm_side=comm_side_2l, min_rr=min_rr_cfg,
                                        )
                                        tk_cache_u[tk_key] = c_tk
                                        tk = c_tk.copy() if c_tk is not None else None
                                    if tk:
                                        u_d = tk["unit_debit_1c"]
                                        max_sp = min(target_o, avail_o, cash_w * 0.50)
                                        qty_d = int(max_sp // u_d) if u_d > 0 else 0
                                        if qty_d >= 1:
                                            cost_d = u_d * qty_d
                                            tk["qty"] = qty_d
                                            tk["debit_1c"] = cost_d
                                            cash_w -= cost_d
                                            avail_o -= cost_d
                                            ps = float(tk.get("px_scale", 1.0))
                                            cv0 = _bs_vertical_debit_value(float(uni["close_np"][idx_w, ci]) * ps, tk["k_long"], tk["k_short"], 37.0 / 365.0, max(0.12, min(0.85, float(uni["yz_np"][idx_w, ci]) * iv_mult_cfg)), dir_o, r=rft, q=q_div)
                                            val_opt += cv0 * 100.0 * qty_d
                                            opt_pos.append(tk)
                                            sec_o[sec_nm] = sec_o.get(sec_nm, 0) + 1

                eq_w.append(cash_w + val_stk + val_opt)
            ens_cohs.append(pd.Series(eq_w, index=sim_dates, dtype=float))

        ae = sum(ens_cohs) / 5.0
        ar = ae.pct_change().dropna()
        aex = ar - rf_daily_s.reindex(ar.index).fillna(rf_daily)
        cagr_m = (((float(ae.iloc[-1]) / initial_capital) ** (1.0 / years)) - 1.0) * 100.0
        dd_m = float(((ae - ae.cummax()) / ae.cummax()).min()) * 100.0
        sampled_vals = [round(float(ae.iloc[k]), 1) for k in sample_indices]
        return (
            {
                "ending_equity": round(float(ae.iloc[-1]), 2),
                "total_return_pct": round(((float(ae.iloc[-1]) / initial_capital) - 1.0) * 100.0, 2),
                "cagr_pct": round(cagr_m, 2),
                "max_dd_pct": round(dd_m, 2),
                "sharpe": round(float((aex.mean() / max(float(aex.std()), 1e-8)) * math.sqrt(252.0)), 2),
                "calmar": round(cagr_m / max(abs(dd_m), 0.5), 2),
            },
            sampled_vals,
        )

    dual_raw, dual_curve = _sim_unified_wallet_ensemble(0.50, 0.25, single_call_mode=False)
    st50_raw, st50_curve = _sim_unified_wallet_ensemble(0.50, 0.0, single_call_mode=False)
    st75_raw, st75_curve = _sim_unified_wallet_ensemble(0.75, 0.0, single_call_mode=False)
    sl_raw, _ = _sim_unified_wallet_ensemble(0.0, 0.25, single_call_mode=True)

    dual_stats = {
        "label_zh": "⚡ 雙軌 50%正股 + 25%價差 + 25%美債 (v6.0 風險平價)",
        **dual_raw,
    }
    st_50 = {
        "label_zh": "正股碎股 50% + 美債 50% (ATR止蝕+風險平價)",
        **st50_raw,
    }
    st_75 = {
        "label_zh": "正股碎股 75% + 美債 25% (ATR止蝕+風險平價)",
        **st75_raw,
    }
    sl_call = {
        "label_zh": "單腿 ATM Call (VRP 1.20/1.12)",
        **sl_raw,
    }

    structure_comparison = {
        "dual_track_50_25_25": dual_stats,
        "barbell_spread": {
            "label_zh": "2腿借方價差 (v6.0 槓鈴 0/25/75)",
            "ending_equity": round(float(p_eq.iloc[-1]), 2),
            "total_return_pct": round(p_tot, 2),
            "cagr_pct": round(p_cagr, 2),
            "max_dd_pct": round(p_dd, 2),
            "sharpe": round(p_sharpe, 2),
            "calmar": round(calmar, 2),
        },
        "single_leg_call": sl_call,
        "stock_swing_50": st_50,
        "stock_swing_75": st_75,
    }
    mode_curves = {
        "dual": dual_curve,
        "stock75": st75_curve,
        "stock50": st50_curve,
    }

    return {
        "strategy_label": "75%+ 保本收息 + <=25% 雙向貼價正偏度價差（5相位平均）",
        "model_version": str(bt_cfg.get("strategy_version", "v5.5_barbell_multiphase_debit")),
        "start_date": sim_dates[0],
        "end_date": sim_dates[-1],
        "trading_days": len(sim_dates),
        "lookback_years": lookback_years,
        "rf_rate_source": rf_rate_source,
        "avg_rf_rate_pct": avg_rf_rate_pct,
        "survivorship_note_zh": survivorship_note_zh,
        "baseline_slippage_sh": base_slip,
        "initial_capital": initial_capital,
        "ending_equity": round(float(p_eq.iloc[-1]), 2),
        "spy_ending_equity": round(float(b_eq.iloc[-1]), 2),
        "portfolio_total_return_pct": round(p_tot, 2),
        "spy_total_return_pct": round(b_tot, 2),
        "excess_return_pct": round(p_tot - b_tot, 2),
        "portfolio_cagr_pct": round(p_cagr, 2),
        "spy_cagr_pct": round(b_cagr, 2),
        "portfolio_vol_pct": round(p_vol * 100.0, 2),
        "spy_vol_pct": round(b_vol * 100.0, 2),
        "portfolio_sharpe": round(p_sharpe, 2),
        "spy_sharpe": round(b_sharpe, 2),
        "portfolio_sortino": round(p_sortino, 2),
        "calmar_ratio": round(calmar, 2),
        "information_ratio": round(info_ratio, 2),
        "portfolio_max_dd_pct": round(p_dd, 2),
        "spy_max_dd_pct": round(b_dd, 2),
        "beta_to_spy": round(beta, 2),
        "annualized_alpha_pct": round(jensen_alpha, 2),
        "monthly_win_rate_pct": monthly_wr,
        "total_spreads_traded": int(avg_trades),
        "spread_win_rate_pct": round((avg_wins / max(1, tot_tr_all)) * 100.0, 1),
        "avg_exposure_pct": round(float(np.mean(avg_exp_daily)) * 100.0, 1),
        "cohort_returns_pct": cohort_rets,
        "min_cohort_return_pct": round(min(cohort_vals), 2),
        "max_cohort_return_pct": round(max(cohort_vals), 2),
        "median_cohort_return_pct": round(float(np.median(cohort_vals)), 2),
        "cohort_dispersion_pp": round(max(cohort_vals) - min(cohort_vals), 2),
        "avg_cash_interest_usd": round(float(np.mean([c["interest_usd"] for c in cohorts])), 0),
        "avg_bull_pnl_usd": round(float(np.mean([c["bull_pnl_usd"] for c in cohorts])), 0),
        "avg_bear_pnl_usd": round(float(np.mean([c["bear_pnl_usd"] for c in cohorts])), 0),
        "avg_bull_trades": avg_bull_tr,
        "avg_bear_trades": avg_bear_tr,
        "bull_win_rate_pct": round((bull_w_all / max(1, bull_t_all)) * 100.0, 1),
        "bear_win_rate_pct": round((bear_w_all / max(1, bear_t_all)) * 100.0, 1),
        "stress_tests": stress_tests,
        "structure_comparison": structure_comparison,
        "annual_returns": annual_returns,
        "crisis_stress": crisis_stress,
        "curve": curve,
        "mode_curves": mode_curves,
    }


def build_live_barbell_portfolio(
    storage: QuantStorage,
    settings: dict[str, Any],
    run_date: str,
    ohlcv_map: dict[str, pd.DataFrame] | None = None,
) -> dict[str, Any]:
    """Selects today's optimal uncorrelated Barbell Debit Spread Basket (holds extra cash if fewer qualify!)."""
    pf_cfg = settings.get("portfolio", {})
    opt_cfg = settings.get("options", {})
    ref_cap = float(pf_cfg.get("reference_capital_usd", 8000.0))
    opt_budget_pct = float(pf_cfg.get("active_options_budget_pct", 25.0))
    max_opt_usd = ref_cap * (opt_budget_pct / 100.0)
    max_spreads = int(pf_cfg.get("max_concurrent_spreads", 6))
    max_neutral_bear = int(pf_cfg.get("max_neutral_bear_spreads", 2))
    max_debit_ticket = float(pf_cfg.get("max_debit_per_spread_usd", 240.0))
    max_sec_spreads = int(pf_cfg.get("max_sector_spreads", 2))
    max_corr = float(pf_cfg.get("max_pairwise_corr", 0.78))
    max_basket_sp = float(opt_cfg.get("tier1_max_spread_pct", 6.0))
    max_basket_leg_sh = float(opt_cfg.get("tier1_max_leg_spread_sh", 0.10))
    hard_basket_sp = float(opt_cfg.get("tier1_hard_spread_pct", 6.0))
    min_rr_req = float(opt_cfg.get("min_reward_risk_ratio", 1.20))
    max_rn_usd = float(opt_cfg.get("tier1_max_rn_friction_usd", 12.0))
    max_rn_pct = float(opt_cfg.get("tier1_max_rn_friction_pct", 0.08))
    min_ev_t1 = float(opt_cfg.get("min_ev_tier1_usd", 0.0))

    regime = evaluate_live_macro_regime(storage)
    us_reg = regime["us_regime"]

    opt_path = Path(settings["_project_root"]) / "data" / "options" / f"options_income_{run_date}.json"
    opt_raw = safe_read_json(opt_path, default={}, logger=LOG).get("results", [])
    if not opt_raw:
        return {
            "regime": regime,
            "reference_capital_usd": ref_cap,
            "cash_reserve_usd": ref_cap,
            "cash_reserve_pct": 100.0,
            "invested_debit_usd": 0.0,
            "invested_weight_pct": 0.0,
            "max_potential_profit_usd": 0.0,
            "gtc_truncated_risk_usd": 0.0,
            "sector_weights": {},
            "allocations": [],
        }

    def _basket_eligible(o: dict[str, Any]) -> bool:
        if o.get("tier") != "TIER_1" or not bool(o.get("dir_aligned", False)):
            return False
        if bool(o.get("rate_shock_blocked", False)):
            return False
        if o.get("quote_source", "live_nbbo") != "live_nbbo" or o.get("earnings_before_exp", False):
            return False
        sp_pct = float(o.get("primary_spread_pct", 99.0))
        leg_sh = o.get("primary_max_leg_spread_sh")
        liq_ok = (sp_pct <= max_basket_sp) or (
            leg_sh is not None and float(leg_sh) <= max_basket_leg_sh and sp_pct <= hard_basket_sp
        )
        if not liq_ok:
            return False
        debit_1c = float(o.get("primary_capital_1c", 9999.0))
        if debit_1c > max_debit_ticket or float(o.get("primary_rr_ratio", 0.0)) < min_rr_req:
            return False
        ev_1c = float(o.get("primary_ev_1c", -999.0))
        if ev_1c < min_ev_t1:
            return False
        cond_ev = float(o.get("primary_cond_emp_ev_1c", o.get("primary_emp_ev_1c", ev_1c)))
        if cond_ev <= 0.0:
            return False
        rn_ev = float(o.get("primary_rn_ev_1c", 0.0))
        if rn_ev < -max(max_rn_usd, max_rn_pct * debit_1c):
            return False
        return True

    # Strict v5.5 basket gate: TIER_1 ONLY, <=6.0% live NBBO, EV>=0, rate-shock protected & positive conditional EV!
    eligible = [o for o in opt_raw if _basket_eligible(o)]

    bull_opts = sorted(
        [o for o in eligible if o.get("primary_payoff_type") == "DEBIT_BULL"],
        key=lambda x: (
            -(1 if x["tier"] == "TIER_1" else 0),
            -float(x.get("primary_cond_emp_ev_1c", x.get("primary_ev_1c", 0.0))),
        ),
    )
    bear_opts = sorted(
        [o for o in eligible if o.get("primary_payoff_type") == "DEBIT_BEAR"],
        key=lambda x: (
            -(1 if x["tier"] == "TIER_1" else 0),
            -float(x.get("primary_cond_emp_ev_1c", x.get("primary_ev_1c", 0.0))),
        ),
    )

    if us_reg == "RISK_OFF":
        ordered_pool = bear_opts[:4] + bull_opts[:2] + bear_opts[4:] + bull_opts[2:]
    elif us_reg == "RISK_ON":
        ordered_pool = bull_opts[:6] + bear_opts[:2] + bull_opts[6:]
    else:
        bear_cap = bear_opts[:max_neutral_bear]
        n_bull_first = max(0, max_spreads - len(bear_cap))
        ordered_pool = bull_opts[:n_bull_first] + bear_cap + bull_opts[n_bull_first:]

    ret_cols: dict[str, pd.Series] = {}
    pool_syms = [o["symbol"] for o in ordered_pool]
    pool_bulk = ohlcv_map if ohlcv_map is not None else (storage.get_ohlcv_bulk(pool_syms) if pool_syms else {})
    for o in ordered_pool:
        sym = o["symbol"]
        odf = pool_bulk.get(sym, pd.DataFrame())
        if not odf.empty:
            w = odf.sort_values("trade_date").tail(75).copy()
            w["td"] = pd.to_datetime(w["trade_date"]).dt.strftime("%Y-%m-%d")
            ret_cols[sym] = w.drop_duplicates("td", keep="last").set_index("td")["close"].astype(float).pct_change()
    corr_mat = pd.DataFrame(ret_cols).dropna(how="all").fillna(0.0).tail(60).corr() if ret_cols else pd.DataFrame()

    allocations: list[dict[str, Any]] = []
    sec_counts: dict[str, int] = {}
    sector_weights: dict[str, float] = {}
    used_usd = 0.0

    for o in ordered_pool:
        if len(allocations) >= max_spreads:
            break
        sym = o["symbol"]
        sec = o.get("sector") or "Other"
        debit_1c = float(o["primary_capital_1c"])
        if used_usd + debit_1c > max_opt_usd:
            continue
        if sec_counts.get(sec, 0) >= max_sec_spreads:
            continue

        too_corr = False
        if not corr_mat.empty and sym in corr_mat.index:
            for prev in allocations:
                if prev["payoff_type"] == o["primary_payoff_type"] and prev["symbol"] in corr_mat.columns:
                    cv = corr_mat.loc[sym, prev["symbol"]]
                    if pd.notna(cv) and float(cv) > max_corr:
                        too_corr = True
                        break
        if too_corr:
            continue

        w_pct = round((debit_1c / ref_cap) * 100.0, 2)
        used_usd += debit_1c
        sec_counts[sec] = sec_counts.get(sec, 0) + 1
        sector_weights[sec] = round(sector_weights.get(sec, 0.0) + w_pct, 2)

        allocations.append(
            {
                "symbol": sym,
                "name": o["name"],
                "sector": sec,
                "tier": o["tier"],
                "strategy": o["rec_strategy"],
                "payoff_type": o["primary_payoff_type"],
                "legs": o["primary_legs"],
                "expiry": o["expiry"],
                "dte": o["dte"],
                "roll_exit_date": o["roll_exit_date"],
                "contracts": 1,
                "spot": o["spot"],
                "long_strike": o["primary_long_strike"],
                "short_strike": o["primary_short_strike"],
                "opt_type": o["primary_opt_type"],
                "entry_debit_sh": o["primary_debit_sh"],
                "gtc_tp_sh": o["primary_gtc_tp_sh"],
                "gtc_sl_sh": o["primary_gtc_sl_sh"],
                "debit_usd": round(debit_1c, 0),
                "gtc_sl_risk_usd": round(float(o["primary_sl_1c"]), 0),
                "max_profit_usd": round(float(o["primary_credit_1c"]), 0),
                "reward_risk_ratio": o["primary_rr_ratio"],
                "net_ev_usd": o["primary_ev_1c"],
                "rn_ev_usd": o.get("primary_rn_ev_1c", 0.0),
                "emp_ev_usd": o.get("primary_emp_ev_1c", 0.0),
                "db_win_rate": o.get("primary_emp_touch_pop", 0.0),
                "spread_pct": o.get("primary_spread_pct", 0.0),
                "weight_pct": w_pct,
                "alpha_percentile": o["alpha_percentile"],
            }
        )

    inv_pct = round((used_usd / ref_cap) * 100.0, 2) if ref_cap > 0 else 0.0
    return {
        "regime": regime,
        "reference_capital_usd": ref_cap,
        "cash_reserve_usd": round(ref_cap - used_usd, 0),
        "cash_reserve_pct": round(100.0 - inv_pct, 2),
        "invested_debit_usd": round(used_usd, 0),
        "invested_weight_pct": inv_pct,
        "max_potential_profit_usd": round(sum(a["max_profit_usd"] for a in allocations), 0),
        "gtc_truncated_risk_usd": round(sum(a["gtc_sl_risk_usd"] for a in allocations), 0),
        "sector_weights": sector_weights,
        "allocations": allocations,
    }


def build_live_stock_sleeve(
    storage: QuantStorage,
    settings: dict[str, Any],
    run_date: str,
    max_positions: int = 6,
    max_sector: int = 2,
    max_corr: float = 0.78,
    hold_days: int | None = None,
    ohlcv_map: dict[str, pd.DataFrame] | None = None,
) -> dict[str, Any]:
    """Selects diversified fractional-stock BULL_ALPHA leaders (zero Theta, zero option spread) with v6.0 upgrades:
    - 24-day pre-earnings guard (`pre_earnings_exit_date` fallback when needed).
    - 3-state Macro + Cross-Sectional `MA200` Breadth (`breadth_200_pct`) exposure scaling (`1.00 / 0.55 / 0.25`).
    - Volatility-normalized `ATR14 + MA200` structural closing stop-loss (`_compute_v6_stock_sl`).
    - Inverse-Volatility Risk-Parity sizing (`weight_in_sleeve_pct ∝ 1 / clamp(yz20, 0.13, 0.52)`).
    """
    pf_cfg = settings.get("portfolio", {})
    ref_cap = float(pf_cfg.get("reference_capital_usd", 8000.0))
    hold_d = int(hold_days if hold_days is not None else pf_cfg.get("stock_hold_days", 24))
    earn_buf_d = int(pf_cfg.get("stock_earnings_buffer_days", hold_d))
    risk_off_scale = float(pf_cfg.get("stock_risk_off_scale", 0.25))
    neutral_scale = float(pf_cfg.get("stock_neutral_scale", 0.55))
    atr_stop_mult = float(pf_cfg.get("stock_atr_stop_mult", 3.2))
    use_inv_vol = bool(pf_cfg.get("stock_use_inv_vol_parity", True))
    use_breadth_reg = bool(pf_cfg.get("stock_use_breadth_regime", True))
    block_rate_sens = bool(pf_cfg.get("block_rate_sensitive_bull_on_shock", True))

    regime = evaluate_live_macro_regime(storage)
    us_regime = str(regime.get("us_regime", "NEUTRAL_CHOP"))
    rate_regime = str(regime.get("rate_regime", "RATE_STABLE"))

    sc_path = resolve_path(settings, "screening_dir") / f"screening_full_{run_date}.csv"
    sc_df = pd.read_csv(sc_path) if sc_path.exists() else pd.DataFrame()
    if not sc_df.empty and "close" in sc_df.columns and "ma200" in sc_df.columns:
        c_s = pd.to_numeric(sc_df["close"], errors="coerce")
        m2_s = pd.to_numeric(sc_df["ma200"], errors="coerce")
        v_m2 = c_s.notna() & m2_s.notna() & (m2_s > 0)
        breadth_200_pct = round(float(((c_s[v_m2] >= m2_s[v_m2]).sum() / max(1, int(v_m2.sum()))) * 100.0), 1) if int(v_m2.sum()) > 0 else 50.0
    else:
        breadth_200_pct = 50.0

    regime_scale = _compute_v6_stock_regime_scale(
        us_regime,
        breadth_200_pct,
        risk_off_scale=risk_off_scale,
        neutral_scale=neutral_scale,
        use_breadth=use_breadth_reg,
    )
    eff_max_pos = max(2, int(round(max_positions * regime_scale)))
    sleeve_budget_50 = round(ref_cap * 0.50 * regime_scale, 2)

    empty_out = {
        "hold_days": hold_d,
        "exit_review_date": "",
        "us_regime": us_regime,
        "rate_regime": rate_regime,
        "breadth_200_pct": breadth_200_pct,
        "regime_scale": regime_scale,
        "sizing_method": "inverse_vol_risk_parity" if use_inv_vol else "equal_weight",
        "effective_dual_stock_pct": round(50.0 * regime_scale, 1),
        "effective_stock75_pct": round(75.0 * regime_scale, 1),
        "blocked_rate_shock": [],
        "blocked_earnings_window": [],
        "count": 0,
        "allocations": [],
    }
    if sc_df.empty or "inst_action" not in sc_df.columns:
        return empty_out

    bulls = sc_df[sc_df["inst_action"].astype(str) == "BULL_ALPHA"].copy()
    bulls = bulls.sort_values(["alpha_percentile", "rs_rating"], ascending=[False, False])

    bull_syms = bulls["symbol"].astype(str).tolist()
    bull_bulk = ohlcv_map if ohlcv_map is not None else (storage.get_ohlcv_bulk(bull_syms) if bull_syms else {})
    ret_cols: dict[str, pd.Series] = {}
    atr_map: dict[str, float] = {}
    yz_live_map: dict[str, float] = {}
    for sym in bull_syms:
        odf = bull_bulk.get(sym, pd.DataFrame())
        if not odf.empty:
            w = odf.sort_values("trade_date").tail(75).copy()
            w["td"] = pd.to_datetime(w["trade_date"]).dt.strftime("%Y-%m-%d")
            w = w.drop_duplicates("td", keep="last")
            c_col = w["close"].astype(float)
            h_col = w["high"].astype(float)
            l_col = w["low"].astype(float)
            ret_cols[sym] = w.set_index("td")["close"].astype(float).pct_change()
            if len(w) >= 15:
                pc = c_col.shift(1)
                tr_s = pd.concat([(h_col - l_col), (h_col - pc).abs(), (l_col - pc).abs()], axis=1).max(axis=1)
                atr_v = float(tr_s.rolling(14, min_periods=10).mean().iloc[-1])
                if math.isfinite(atr_v) and atr_v > 0:
                    atr_map[sym] = atr_v
            if len(w) >= 22:
                yz_v = float(yang_zhang_vol_series(w, 20).iloc[-1])
                if math.isfinite(yz_v) and yz_v > 0:
                    yz_live_map[sym] = yz_v
    corr_mat = pd.DataFrame(ret_cols).dropna(how="all").fillna(0.0).tail(60).corr() if ret_cols else pd.DataFrame()

    try:
        base_dt = datetime.strptime(run_date[:10], "%Y-%m-%d")
        review_dt = (base_dt + timedelta(days=hold_d)).strftime("%Y-%m-%d")
    except ValueError:
        base_dt = datetime.now()
        review_dt = run_date

    # Partition into clean (no earnings in 24d window) vs pre-earnings fallback (8..24d)
    clean_rows: list[pd.Series] = []
    earn_window_rows: list[pd.Series] = []
    blocked_earn: list[str] = []
    for _, row in bulls.iterrows():
        is_etf = bool(row.get("is_etf", False)) or ("ETF" in str(row.get("sector", "")).upper())
        dte_raw = row.get("days_to_earnings")
        ne_raw = str(row.get("next_earnings_date") or "")[:10]
        dte_val: int | None = None
        if not is_etf and pd.notna(dte_raw):
            try:
                dte_val = int(round(float(dte_raw)))
            except (TypeError, ValueError):
                dte_val = None
        elif not is_etf and len(ne_raw) == 10 and ne_raw != "None":
            try:
                dte_val = (datetime.strptime(ne_raw, "%Y-%m-%d") - base_dt).days
            except ValueError:
                dte_val = None

        if dte_val is not None and 0 <= dte_val <= earn_buf_d:
            earn_window_rows.append(row)
        else:
            clean_rows.append(row)

    chosen: list[dict[str, Any]] = []
    blocked_rate: list[str] = []
    sec_counts: dict[str, int] = {}

    def _try_add(row: pd.Series, earn_in_win: bool) -> None:
        sym = str(row["symbol"])
        if len(chosen) >= eff_max_pos:
            if earn_in_win:
                blocked_earn.append(sym)
            return
        sec = str(row.get("sector") or "Other")
        is_rs = (sym.upper() in RATE_SENSITIVE_SYMBOLS) or (sec in RATE_SENSITIVE_SECTORS)
        if block_rate_sens and rate_regime == "RATE_SHOCK_UP" and is_rs:
            if sym not in blocked_rate:
                blocked_rate.append(sym)
            return
        if sec_counts.get(sec, 0) >= max_sector:
            return
        if not corr_mat.empty and sym in corr_mat.index:
            too_corr = any(
                (prev["symbol"] in corr_mat.columns and pd.notna(corr_mat.loc[sym, prev["symbol"]]) and float(corr_mat.loc[sym, prev["symbol"]]) > max_corr)
                for prev in chosen
            )
            if too_corr:
                return

        spot = float(row.get("close") or 0.0)
        if spot <= 0:
            return
        ma50 = float(row["ma50"]) if pd.notna(row.get("ma50")) else None
        ma200 = float(row["ma200"]) if pd.notna(row.get("ma200")) else None
        atr14_v = atr_map.get(sym)
        if atr14_v is None and pd.notna(row.get("atr14")):
            try:
                atr14_v = float(row["atr14"])
            except (TypeError, ValueError):
                atr14_v = None
        hv20_pct = None
        if pd.notna(row.get("hv20")):
            try:
                hv20_pct = float(row["hv20"])
            except (TypeError, ValueError):
                hv20_pct = None
        if (hv20_pct is None or hv20_pct <= 0) and sym in yz_live_map:
            hv20_pct = yz_live_map[sym] * 100.0
        vol_ann = min(0.52, max(0.13, (hv20_pct / 100.0) if (hv20_pct is not None and hv20_pct > 0) else 0.22))

        stock_sl = _compute_v6_stock_sl(spot, ma200, atr14_v, atr_mult=atr_stop_mult)
        sl_pct = round(((stock_sl - spot) / spot) * 100.0, 1)

        ne_str = str(row.get("next_earnings_date") or "")[:10]
        if ne_str in ("None", "nan", "NaT"):
            ne_str = ""
        pre_earn_exit = ""
        earn_warn_zh = ""
        eff_review = review_dt
        if earn_in_win and len(ne_str) == 10:
            try:
                pe_dt = datetime.strptime(ne_str, "%Y-%m-%d") - timedelta(days=2)
                pre_earn_exit = pe_dt.strftime("%Y-%m-%d")
                if pre_earn_exit < eff_review:
                    eff_review = pre_earn_exit
                earn_warn_zh = f"財報 {ne_str}（建議 {pre_earn_exit} 前先平避跳空）"
            except ValueError:
                earn_warn_zh = f"24日內有財報 {ne_str}"

        chosen.append({
            "symbol": sym,
            "name": str(row.get("name") or sym),
            "sector": sec,
            "spot": round(spot, 2),
            "ma50": round(ma50, 2) if ma50 is not None else None,
            "ma200": round(ma200, 2) if ma200 is not None else None,
            "pct_ma50": round(float(row.get("pct_above_ma50") or 0.0), 2),
            "alpha_percentile": round(float(row.get("alpha_percentile") or 50.0), 1),
            "rs_rating": int(round(float(row.get("rs_rating") or 50))),
            "rsi14": round(float(row.get("rsi14") or 50.0), 1),
            "hv20_pct": round(vol_ann * 100.0, 1),
            "atr14": round(atr14_v, 2) if atr14_v is not None else round(spot * 0.022, 2),
            "stock_sl": stock_sl,
            "sl_pct": sl_pct,
            "hold_days": hold_d,
            "exit_review_date": eff_review,
            "rate_sensitive": is_rs,
            "earnings_in_window": earn_in_win,
            "next_earnings_date": ne_str or None,
            "pre_earnings_exit_date": pre_earn_exit or None,
            "earnings_warning_zh": earn_warn_zh,
        })
        sec_counts[sec] = sec_counts.get(sec, 0) + 1

    # Always prioritize earnings-clean leaders first; record skipped pre-earnings stocks clearly!
    for r_clean in clean_rows:
        _try_add(r_clean, earn_in_win=False)
    for r_earn in earn_window_rows:
        if len(chosen) < eff_max_pos:
            _try_add(r_earn, earn_in_win=True)
        else:
            blocked_earn.append(str(r_earn["symbol"]))

    n_pick = len(chosen)
    if n_pick > 0:
        if use_inv_vol:
            raw_inv = [1.0 / max(0.13, min(0.52, float(it.get("hv20_pct", 22.0)) / 100.0)) for it in chosen]
            mean_inv = sum(raw_inv) / len(raw_inv)
            clipped_inv = [min(1.65 * mean_inv, max(0.55 * mean_inv, w)) for w in raw_inv]
            tot_inv = sum(clipped_inv) or 1.0
            weights_pct = [round((w / tot_inv) * 100.0, 2) for w in clipped_inv]
            # Adjust last weight slightly so sum == 100.00%
            weights_pct[-1] = round(100.0 - sum(weights_pct[:-1]), 2)
        else:
            w_eq = round(100.0 / n_pick, 2)
            weights_pct = [w_eq] * n_pick
            weights_pct[-1] = round(100.0 - sum(weights_pct[:-1]), 2)

        for item, w_sleeve in zip(chosen, weights_pct):
            ticket_50 = round(sleeve_budget_50 * (w_sleeve / 100.0), 2)
            item["weight_in_sleeve_pct"] = w_sleeve
            item["target_usd_dual50"] = ticket_50
            item["est_shares_dual50"] = round(ticket_50 / item["spot"], 4)

    return {
        "hold_days": hold_d,
        "exit_review_date": review_dt,
        "us_regime": us_regime,
        "rate_regime": rate_regime,
        "breadth_200_pct": breadth_200_pct,
        "regime_scale": regime_scale,
        "sizing_method": "inverse_vol_risk_parity" if use_inv_vol else "equal_weight",
        "effective_dual_stock_pct": round(50.0 * regime_scale, 1),
        "effective_stock75_pct": round(75.0 * regime_scale, 1),
        "blocked_rate_shock": blocked_rate,
        "blocked_earnings_window": blocked_earn,
        "count": n_pick,
        "allocations": chosen,
    }


def run_batch_backtest(
    settings: dict[str, Any],
    symbols: list[str],
    run_date: str | None = None,
) -> dict[str, Any]:
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")
    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )
    out_dir = resolve_path(settings, "backtest_dir")
    out_dir.mkdir(parents=True, exist_ok=True)

    watchlist = load_watchlist(settings, markets=["US"])
    all_syms = list(dict.fromkeys(list(symbols) + [w["symbol"] for w in watchlist] + ["SPY", "VIX", "IRX", "TNX"]))
    ohlcv_map = storage.get_ohlcv_bulk(all_syms)

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for sym in symbols:
        try:
            ohlcv = ohlcv_map.get(sym, pd.DataFrame())
            metric = run_symbol_backtest(sym, ohlcv, settings)
            results.append(metric)
        except Exception as exc:
            LOG.error("Backtest failed for %s: %s", sym, exc)
            errors.append({"symbol": sym, "error": str(exc)})
    storage.save_backtest_metrics_batch(date_str, results)

    portfolio_summary = run_walkforward_barbell_backtest(storage, watchlist, settings, ohlcv_map=ohlcv_map)
    target_portfolio = build_live_barbell_portfolio(storage, settings, date_str, ohlcv_map=ohlcv_map)
    stock_sleeve = build_live_stock_sleeve(storage, settings, date_str, ohlcv_map=ohlcv_map)

    flat_rows = [{k: v for k, v in r.items() if k != "details"} for r in results]
    csv_path = out_dir / f"backtest_{date_str}.csv"
    json_path = out_dir / f"backtest_{date_str}.json"
    atomic_write_csv(pd.DataFrame(flat_rows), csv_path, index=False, encoding="utf-8-sig")

    payload = {
        "run_date": date_str,
        "model_version": str(settings["backtest"].get("strategy_version", "v6.0_risk_parity_dual_track")),
        "count": len(results),
        "errors": errors,
        "portfolio_summary": portfolio_summary,
        "target_portfolio": target_portfolio,
        "stock_sleeve": stock_sleeve,
        "results": results,
    }
    atomic_write_json(json_path, payload)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 3 v5.2: Multi-Phase Walk-Forward $8k Barbell Backtester.")
    parser.add_argument("--config", type=str, default=None)
    parser.add_argument("--symbols", nargs="*", default=None)
    parser.add_argument("--all-watchlist", action="store_true")
    parser.add_argument("--date", type=str, default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    date_str = args.date or datetime.now().strftime("%Y-%m-%d")
    symbols = args.symbols if args.symbols else [w["symbol"] for w in load_watchlist(settings, markets=["US"])]

    summary = run_batch_backtest(settings, symbols, run_date=date_str)
    pf = summary.get("portfolio_summary", {})
    tp = summary.get("target_portfolio", {})
    print(
        json.dumps(
            {
                "run_date": date_str,
                "symbols_backtested": summary["count"],
                "barbell_multiphase_vs_spy": {k: v for k, v in pf.items() if k != "curve"},
                "barbell_2y_multiphase_vs_spy": {k: v for k, v in pf.items() if k != "curve"},
                "live_barbell_spreads": len(tp.get("allocations", [])),
                "live_cash_pct": tp.get("cash_reserve_pct"),
                "live_debit_usd": tp.get("invested_debit_usd"),
                "live_max_profit_usd": tp.get("max_potential_profit_usd"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
