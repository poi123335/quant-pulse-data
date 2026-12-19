"""Stage 3 Institutional Barbell Convexity Backtest & Spread Portfolio Allocator (v5.2):

Aligns the 2-year walk-forward simulation 100% with live `settings.json` rules & eliminates single-phase illusions:
- 75%+ Safe Cash / Money-Market Treasury Floor (~4.2% annual risk-free yield)
- <= 25% Active Bidirectional Positive-Skew Debit Spread Sleeve (`Bull Call` + `Bear Put`):
  * Strict point-in-time signals (t-1 close data only, zero look-ahead bias) across the 72-asset US universe
  * Reads exact live thresholds from `settings.json` (`+55%` GTC TP, `-40%` GTC SL, `14 DTE` roll, `-10.5%` bear
    anti-oversold floor, `-4% .. +10%` bull pullback zone, `RSI14` guards)
  * Matched entry & mark/exit IV (`1.05x Yang-Zhang 20d`), near-ATM BS delta selection (`40Δ-62Δ` long leg),
    dividend yield `q`, `$2.60/contract` round-trip commissions, and conservative SL-before-TP bar ordering
  * True Multi-Phase 5-Cohort Ensemble (Mon / Tue / Wed / Thu / Fri independent cohorts averaged daily)
    so reported performance is NOT a cherry-picked weekday artifact!
  * Built-in Slippage & Close-Only Stress Test Matrix (`$0.02 / $0.04 / $0.06 / $0.10/sh` + `close_only`)
    and P&L attribution (`Cash Interest` vs `Bull Call P&L` vs `Bear Put P&L`).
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
from src.regime.macro_regime import compute_historical_regime_series, evaluate_live_macro_regime, yang_zhang_vol_series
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
    return float(np.clip(v_long - v_short, 0.0, width))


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
    lookback_days = int(bt_cfg.get("lookback_trading_days", 504))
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

    start_idx = max(ma_long + 20, len(df) - lookback_days)
    for i in range(start_idx, len(df)):
        row = df.iloc[i]
        prev = df.iloc[i - 1]
        trade_date = pd.to_datetime(row["trade_date"]).strftime("%Y-%m-%d")

        if in_pos:
            holding_days = i - entry_idx
            exit_price = None
            exit_reason = None
            prev_atr = float(prev["atr"]) if pd.notna(prev["atr"]) else entry_price * 0.025
            highest_since_entry = max(highest_since_entry, float(prev["high"]))
            stop_price = max(stop_price, highest_since_entry - sl_atr_mult * prev_atr)

            if float(row["low"]) <= stop_price:
                exit_price = min(float(row["open"]), stop_price) * (1.0 - slippage)
                exit_reason = "chandelier_trailing_stop" if stop_price > entry_price else "atr_stop_loss"
            elif pd.notna(row["ma50"]) and float(row["close"]) < (float(row["ma50"]) - ma50_buf_atr * prev_atr):
                exit_price = float(row["close"]) * (1.0 - slippage)
                exit_reason = "trend_break_ma50_buf"
            elif holding_days >= max_hold:
                exit_price = float(row["close"]) * (1.0 - slippage)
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

        elif (
            (i - last_exit_idx) >= cooldown_bars
            and pd.notna(prev["ma200"])
            and pd.notna(prev["ma200_prev"])
            and pd.notna(prev["atr"])
            and float(prev["atr"]) > 0
        ):
            p_close = float(prev["close"])
            p_m50 = float(prev["ma50"])
            p_m200 = float(prev["ma200"])
            p_rsi = float(prev["rsi14"])
            pct_m50 = ((p_close - p_m50) / p_m50) * 100.0 if p_m50 > 0 else 99.0

            secular_up = p_close > p_m200 and p_m50 >= p_m200 * 0.99 and p_m200 > float(prev["ma200_prev"])
            tactical_pullback = (-1.5 <= pct_m50 <= 10.5) and (38.0 <= p_rsi <= 68.0) and (p_close >= float(prev["ma20"]) * 0.985)

            if secular_up and tactical_pullback:
                entry_price = float(row["open"]) * (1.0 + slippage)
                risk_per_share = sl_atr_mult * float(prev["atr"])
                if entry_price > 0 and risk_per_share > 0:
                    stop_price = entry_price - risk_per_share
                    highest_since_entry = max(entry_price, float(prev["high"]))
                    shares = cash / (entry_price * (1.0 + commission))
                    cash = 0.0
                    in_pos = True
                    entry_date = trade_date
                    entry_idx = i

        mark_equity = cash + (shares * float(row["close"]) if in_pos else 0.0)
        equity_curve.append(mark_equity)
        equity_dates.append(trade_date)

    if in_pos:
        last_row = df.iloc[-1]
        last_close = float(last_row["close"])
        proceeds = shares * last_close * (1.0 - commission)
        cost_basis = shares * entry_price * (1.0 + commission)
        ret_pct = (proceeds / cost_basis) - 1.0 if cost_basis > 0 else 0.0
        trades.append(
            {
                "entry_date": entry_date,
                "exit_date": pd.to_datetime(last_row["trade_date"]).strftime("%Y-%m-%d"),
                "entry_price": round(entry_price, 4),
                "exit_price": round(last_close, 4),
                "return_pct": round(ret_pct * 100.0, 2),
                "pnl": round(proceeds - cost_basis, 2),
                "holding_days": len(df) - 1 - entry_idx,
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
    - Uses exact `entry_slip_sh` per share and `iv_mult` matched with daily mark/exit IV!
    """
    if yz_vol > 0.55:
        return None
    t_entry = 38.0 / 365.0
    iv_entry = max(0.13, min(0.62, yz_vol * iv_mult))
    is_call = direction == "BULL"
    min_gamma_w = max(1.5, min(5.0, spot * yz_vol * 0.035))

    candidate_widths = [w for w in (2.0, 2.5, 3.0, 4.0, 5.0, 7.5) if w >= min_gamma_w]
    if not candidate_widths:
        return None

    step = 0.5 if spot < 60 else (1.0 if spot < 200 else 2.5)
    # Test ATM and slight OTM anchors matching live 40Δ-62Δ long-leg selector
    multipliers = (1.0, 1.008, 0.992, 1.016) if is_call else (1.0, 0.992, 1.008, 0.984)

    best_ticket = None
    best_score = -999.0
    for w in candidate_widths:
        for mult in multipliers:
            k_long = round((spot * mult) / step) * step
            k_short = (k_long + w) if is_call else max(0.5, k_long - w)
            if not is_call and (k_long - k_short) < min_gamma_w:
                continue
            d_long = abs(_bs_delta(spot, k_long, t_entry, iv_entry, r=r, q=q, is_call=is_call))
            d_short = abs(_bs_delta(spot, k_short, t_entry, iv_entry, r=r, q=q, is_call=is_call))
            if not (0.40 <= d_long <= 0.62) or not (0.18 <= d_short <= 0.48):
                continue

            theo_debit = _bs_vertical_debit_value(spot, k_long, k_short, t_entry, iv_entry, direction, r=r, q=q)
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
) -> dict[str, Any] | None:
    spy_df = storage.get_ohlcv("SPY")
    vix_df = storage.get_ohlcv("VIX")
    regime_hist = compute_historical_regime_series(spy_df, vix_df)
    if regime_hist.empty or len(regime_hist) < 260:
        return None

    cal_dates = regime_hist.index.tolist()
    close_dict, high_dict, low_dict, yz_dict, rsi_dict = {}, {}, {}, {}, {}
    sector_map: dict[str, str] = {}
    div_map: dict[str, float] = {}

    for item in watchlist:
        sym = item["symbol"]
        sector_map[sym] = item.get("sector", "Other")
        div_map[sym] = ETF_DIV_MAP.get(sym, 0.008)
        odf = storage.get_ohlcv(sym)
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
    ret_mat = close_mat.pct_change().fillna(0.0).clip(-0.35, 0.35)
    log_ret_mat = np.log((close_mat / close_mat.shift(1)).clip(lower=0.5, upper=1.8)).fillna(0.0)
    spy_log_ret = np.log((regime_hist["spy_close"] / regime_hist["spy_close"].shift(1)).clip(lower=0.7, upper=1.4)).fillna(0.0)

    ma50_mat = close_mat.rolling(50, min_periods=35).mean()
    ma150_mat = close_mat.rolling(150, min_periods=100).mean()
    ma200_mat = close_mat.rolling(200, min_periods=140).mean()

    lookback_days = int(settings["backtest"].get("lookback_trading_days", 504))
    start_idx = max(252, len(cal_dates) - lookback_days)
    sc_cfg = settings["screening"]
    min_bull_p50 = float(sc_cfg.get("min_pullback_below_ma50_pct", -4.0))
    max_bull_p50 = float(sc_cfg.get("max_overextension_above_ma50_pct", 10.0))
    min_bear_p50 = float(sc_cfg.get("max_bear_distance_below_ma50_pct", -10.5))
    max_bear_p50 = float(sc_cfg.get("min_bear_distance_below_ma50_pct", -0.8))
    min_rsi_long = float(sc_cfg.get("min_rsi_for_new_long", 36.0))
    max_rsi_long = float(sc_cfg.get("max_rsi_for_new_long", 67.0))
    min_rsi_short = float(sc_cfg.get("min_rsi_for_new_short", 34.0))
    max_rsi_short = float(sc_cfg.get("max_rsi_for_new_short", 58.0))

    # Precompute daily t-1 signal pools & correlations ONCE (massive speedup for 5-cohort + stress matrix!)
    daily_signals: dict[int, tuple[list[tuple[float, str]], list[tuple[float, str]], pd.DataFrame]] = {}
    cols = log_ret_mat.columns.tolist()
    for idx in range(start_idx, len(cal_dates)):
        prev_idx = idx - 1
        m_us = spy_log_ret.iloc[prev_idx - 251 : prev_idx + 1]
        s_win = log_ret_mat.iloc[prev_idx - 251 : prev_idx + 1]
        m_var = float(m_us.var())
        if m_var <= 1e-10 or len(m_us) < 200:
            continue

        m_c = m_us.values - m_us.values.mean()
        s_v = s_win.values
        s_c = s_v - s_v.mean(axis=0, keepdims=True)
        cov_vec = (s_c * m_c[:, None]).sum(axis=0) / max(1, len(m_us) - 1)
        betas = np.clip(cov_vec / m_var, -1.2, 2.5)
        eps_mat = s_v - m_us.values[:, None] * betas[None, :]
        idio_std = np.maximum(eps_mat.std(axis=0), 1e-4)

        ir_12_1 = eps_mat[:-21, :].sum(axis=0) / (idio_std * math.sqrt(max(1, eps_mat.shape[0] - 21)))
        ir_6_1 = eps_mat[-126:-21, :].sum(axis=0) / (idio_std * math.sqrt(105.0))
        ir_3_0 = eps_mat[-63:, :].sum(axis=0) / (idio_std * math.sqrt(63.0))
        res_ir = 0.45 * ir_12_1 + 0.35 * ir_6_1 + 0.20 * ir_3_0
        ir_z = (res_ir - res_ir.mean()) / max(float(res_ir.std()), 1e-6)

        px_r = close_mat.iloc[prev_idx].values
        m50_r = ma50_mat.iloc[prev_idx].values
        m150_r = ma150_mat.iloc[prev_idx].values
        m200_r = ma200_mat.iloc[prev_idx].values
        rsi_r = rsi_mat.iloc[prev_idx].values

        bull_pool: list[tuple[float, str]] = []
        bear_pool: list[tuple[float, str]] = []
        for k, sym in enumerate(cols):
            px = float(px_r[k])
            m50 = float(m50_r[k]) if np.isfinite(m50_r[k]) else 0.0
            m150 = float(m150_r[k]) if np.isfinite(m150_r[k]) else 0.0
            m200 = float(m200_r[k]) if np.isfinite(m200_r[k]) else 0.0
            rsi_v = float(rsi_r[k]) if np.isfinite(rsi_r[k]) else 50.0
            if px <= 10.0 or m50 <= 0 or m200 <= 0:
                continue
            p50 = ((px - m50) / m50) * 100.0
            z = float(ir_z[k])
            if px >= m200 * 0.985 and min_bull_p50 <= p50 <= max_bull_p50 and min_rsi_long <= rsi_v <= max_rsi_long and z >= 0.45:
                bull_pool.append((z + (0.25 if p50 <= 6.5 else 0.0), sym))
            elif (
                px < m50
                and (px < m200 or m50 < m150)
                and min_bear_p50 <= p50 <= max_bear_p50
                and min_rsi_short <= rsi_v <= max_rsi_short
                and z <= -0.45
            ):
                bear_pool.append((abs(z), sym))

        bull_pool.sort(reverse=True)
        bear_pool.sort(reverse=True)
        daily_signals[idx] = (bull_pool, bear_pool, ret_mat.iloc[max(0, prev_idx - 59) : prev_idx + 1].corr())

    return {
        "regime_hist": regime_hist,
        "cal_dates": cal_dates,
        "start_idx": start_idx,
        "close_mat": close_mat,
        "high_mat": high_mat,
        "low_mat": low_mat,
        "yz_mat": yz_mat,
        "sector_map": sector_map,
        "div_map": div_map,
        "daily_signals": daily_signals,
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
    max_sec_spreads = int(pf_cfg.get("max_sector_spreads", 2))
    max_corr = float(pf_cfg.get("max_pairwise_corr", 0.78))
    tp_mult = float(pf_cfg.get("gtc_take_profit_pct", opt_cfg.get("gtc_tp_gain_mult", 0.65)))
    sl_mult = float(pf_cfg.get("gtc_stop_loss_pct", opt_cfg.get("gtc_sl_loss_mult", 0.40)))
    use_option_sl = bool(pf_cfg.get("use_intraday_option_sl", opt_cfg.get("use_intraday_option_sl", False)))
    roll_dte = float(pf_cfg.get("roll_exit_dte", opt_cfg.get("roll_exit_dte", 14)))

    regime_hist = uni["regime_hist"]
    cal_dates = uni["cal_dates"]
    start_idx = uni["start_idx"]
    close_mat = uni["close_mat"]
    high_mat = uni["high_mat"]
    low_mat = uni["low_mat"]
    yz_mat = uni["yz_mat"]
    sector_map = uni["sector_map"]
    div_map = uni["div_map"]
    daily_signals = uni["daily_signals"]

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
        dt = cal_dates[idx]
        prev_idx = idx - 1
        prev_reg = str(regime_hist["regime"].iloc[prev_idx])

        # 1) Cash earns daily money-market yield
        d_int = cash * rf_daily
        cash += d_int
        interest_usd += d_int
        spy_eq *= 1.0 + float(regime_hist.loc[dt, "spy_ret"])

        # 2) Mark & manage existing open Debit Spreads using EXACT live settings.json GTC bracket rules!
        still_open: list[dict[str, Any]] = []
        active_mark_value = 0.0

        for pos in open_spreads:
            sym = pos["symbol"]
            pos["rem_calendar_days"] -= 365.0 / 252.0
            t_rem = max(0.0, pos["rem_calendar_days"] / 365.0)
            cur_spot = float(close_mat.loc[dt, sym])
            day_hi = float(high_mat.loc[dt, sym])
            day_lo = float(low_mat.loc[dt, sym])
            cur_iv = max(0.12, min(0.85, float(yz_mat.loc[dt, sym]) * iv_mult))
            q = float(pos.get("div_q", 0.008))

            fav_spot = day_hi if pos["direction"] == "BULL" else day_lo
            adv_spot = day_lo if pos["direction"] == "BULL" else day_hi
            close_val = _bs_vertical_debit_value(cur_spot, pos["k_long"], pos["k_short"], t_rem, cur_iv, pos["direction"], r=rf_annual, q=q)
            fav_val = _bs_vertical_debit_value(fav_spot, pos["k_long"], pos["k_short"], t_rem, cur_iv, pos["direction"], r=rf_annual, q=q)
            adv_val = _bs_vertical_debit_value(adv_spot, pos["k_long"], pos["k_short"], t_rem, cur_iv, pos["direction"], r=rf_annual, q=q)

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
        dt_ts = pd.Timestamp(dt)
        iso_cal = dt_ts.isocalendar()
        cur_wk = (int(iso_cal[0]), int(iso_cal[1]))
        is_rebal = (cur_wk != last_rebal_wk) and (dt_ts.weekday() >= rebal_weekday)
        if is_rebal:
            last_rebal_wk = cur_wk

        if is_rebal and len(open_spreads) < max_spreads and idx in daily_signals:
            max_opt_dollars = total_eq_before_entry * opt_budget_frac
            avail_opt_dollars = max_opt_dollars - active_mark_value
            per_ticket_cap = min(240.0, max(120.0, total_eq_before_entry * 0.032))

            if avail_opt_dollars >= 95.0:
                bull_pool, bear_pool, corr_win = daily_signals[idx]
                held_syms = {p["symbol"] for p in open_spreads}
                bull_avail = [(sc, s) for sc, s in bull_pool if s not in held_syms]
                bear_avail = [(sc, s) for sc, s in bear_pool if s not in held_syms]

                if prev_reg == "RISK_ON":
                    desired_plan = [("BULL", s) for _, s in bull_avail[:6]]
                elif prev_reg == "RISK_OFF":
                    desired_plan = [("BEAR", s) for _, s in bear_avail[:4]] + [("BULL", s) for _, s in bull_avail[:2]]
                else:
                    desired_plan = [("BULL", s) for _, s in bull_avail[:3]] + [("BEAR", s) for _, s in bear_avail[:3]]

                sec_counts: dict[str, int] = {}
                for p in open_spreads:
                    sec_counts[p["sector"]] = sec_counts.get(p["sector"], 0) + 1

                for direction, sym in desired_plan:
                    if len(open_spreads) >= max_spreads or avail_opt_dollars < 90.0:
                        break
                    sec = sector_map.get(sym, "Other")
                    if sec_counts.get(sec, 0) >= max_sec_spreads:
                        continue
                    too_corr = False
                    for p in open_spreads:
                        if p["direction"] == direction and sym in corr_win.index and p["symbol"] in corr_win.columns:
                            cv = corr_win.loc[sym, p["symbol"]]
                            if pd.notna(cv) and float(cv) > max_corr:
                                too_corr = True
                                break
                    if too_corr:
                        continue

                    spot_entry = float(close_mat.iloc[prev_idx][sym])
                    yz_entry = float(yz_mat.iloc[prev_idx][sym])
                    ticket = _construct_synthetic_debit_ticket(
                        sym, sec, spot_entry, yz_entry, direction,
                        max_debit_usd=min(per_ticket_cap, avail_opt_dollars),
                        r=rf_annual, q=div_map.get(sym, 0.008),
                        iv_mult=iv_mult, entry_slip_sh=slippage_sh,
                        comm_side=comm_side, min_rr=min_rr,
                    )
                    if ticket and ticket["debit_1c"] <= avail_opt_dollars and ticket["debit_1c"] <= cash * 0.25:
                        cash -= ticket["debit_1c"]
                        avail_opt_dollars -= ticket["debit_1c"]
                        cur_s = float(close_mat.loc[dt, sym])
                        cur_v = max(0.12, min(0.85, float(yz_mat.loc[dt, sym]) * iv_mult))
                        eod_val = _bs_vertical_debit_value(cur_s, ticket["k_long"], ticket["k_short"], 37.0 / 365.0, cur_v, direction, r=rf_annual, q=ticket["div_q"])
                        active_mark_value += eod_val * 100.0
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
    p_sharpe = float(((p_ret.mean() - rf_daily) / max(p_ret.std(), 1e-8)) * math.sqrt(252.0))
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
) -> dict[str, Any]:
    """Runs a true 5-cohort (Mon-Fri) multi-phase walk-forward Barbell simulation + slippage & close-only stress matrix."""
    uni = _prepare_barbell_universe(storage, watchlist, settings)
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

    p_tot = ((float(p_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0
    b_tot = ((float(b_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0
    p_cagr = (((float(p_eq.iloc[-1]) / initial_capital) ** (1.0 / years)) - 1.0) * 100.0
    b_cagr = (((float(b_eq.iloc[-1]) / initial_capital) ** (1.0 / years)) - 1.0) * 100.0

    p_vol = float(p_ret.std() * math.sqrt(252.0)) if len(p_ret) > 5 else 0.08
    b_vol = float(b_ret.std() * math.sqrt(252.0)) if len(b_ret) > 5 else 0.16
    p_sharpe = float(((p_ret.mean() - rf_daily) / max(p_ret.std(), 1e-8)) * math.sqrt(252.0))
    b_sharpe = float(((b_ret.mean() - rf_daily) / max(b_ret.std(), 1e-8)) * math.sqrt(252.0))

    downside = p_ret[p_ret < rf_daily] - rf_daily
    down_std = float(np.sqrt((downside ** 2).mean()) * math.sqrt(252.0)) if len(downside) > 2 else max(p_vol, 0.04)
    p_sortino = float(((p_ret.mean() - rf_daily) * 252.0) / max(down_std, 0.01))

    p_dd = float(((p_eq - p_eq.cummax()) / p_eq.cummax()).min()) * 100.0
    b_dd = float(((b_eq - b_eq.cummax()) / b_eq.cummax()).min()) * 100.0
    calmar = p_cagr / max(abs(p_dd), 0.5)

    active_ret = p_ret - b_ret
    info_ratio = float((active_ret.mean() * 252.0) / max(float(active_ret.std() * math.sqrt(252.0)), 0.005))
    b_var = float(b_ret.var())
    beta = float(p_ret.cov(b_ret) / b_var) if b_var > 1e-10 else 0.10
    jensen_alpha = ((p_ret.mean() - rf_daily) - beta * (b_ret.mean() - rf_daily)) * 252.0 * 100.0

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
        stress_tests[lbl] = {
            "return_pct": round(((float(sc_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0, 2),
            "ending_equity": round(float(sc_eq.iloc[-1]), 2),
            "sharpe": round(float(((sc_r.mean() - rf_daily) / max(sc_r.std(), 1e-8)) * math.sqrt(252.0)), 2),
            "max_dd_pct": round(float(((sc_eq - sc_eq.cummax()) / sc_eq.cummax()).min()) * 100.0, 2),
            "options_pnl_usd": round(float(np.mean([x["bull_pnl_usd"] + x["bear_pnl_usd"] for x in sc_cohorts])), 0),
        }

    step = max(1, len(sim_dates) // 52)
    curve = [
        {
            "d": sim_dates[k],
            "p": round(float(p_eq.iloc[k]), 2),
            "spy": round(float(b_eq.iloc[k]), 2),
            "exp": round(float(avg_exp_daily[k]) * 100.0, 1),
            "reg": reg_series[k],
        }
        for k in range(0, len(sim_dates), step)
    ]
    if curve and curve[-1]["d"] != sim_dates[-1]:
        curve.append(
            {
                "d": sim_dates[-1],
                "p": round(float(p_eq.iloc[-1]), 2),
                "spy": round(float(b_eq.iloc[-1]), 2),
                "exp": round(float(avg_exp_daily[-1]) * 100.0, 1),
                "reg": reg_series[-1],
            }
        )

    return {
        "strategy_label": "75%+ 保本收息 + <=25% 雙向貼價正偏度價差（5相位平均）",
        "model_version": str(bt_cfg.get("strategy_version", "v5.2_barbell_multiphase_debit")),
        "start_date": sim_dates[0],
        "end_date": sim_dates[-1],
        "trading_days": len(sim_dates),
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
        "curve": curve,
    }


def build_live_barbell_portfolio(
    storage: QuantStorage,
    settings: dict[str, Any],
    run_date: str,
) -> dict[str, Any]:
    """Selects today's optimal uncorrelated Barbell Debit Spread Basket (holds extra cash if fewer qualify!)."""
    pf_cfg = settings.get("portfolio", {})
    opt_cfg = settings.get("options", {})
    ref_cap = float(pf_cfg.get("reference_capital_usd", 8000.0))
    opt_budget_pct = float(pf_cfg.get("active_options_budget_pct", 25.0))
    max_opt_usd = ref_cap * (opt_budget_pct / 100.0)
    max_spreads = int(pf_cfg.get("max_concurrent_spreads", 6))
    max_debit_ticket = float(pf_cfg.get("max_debit_per_spread_usd", 240.0))
    max_sec_spreads = int(pf_cfg.get("max_sector_spreads", 2))
    max_corr = float(pf_cfg.get("max_pairwise_corr", 0.78))
    max_basket_sp = float(opt_cfg.get("tier1_max_spread_pct", 5.0)) + 1.0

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

    # Strict v5.2 basket gate: live NBBO, tight spread, strict directional alignment, positive empirical EV & bounded blended EV!
    eligible = [
        o for o in opt_raw
        if o.get("tier") in ("TIER_1", "TIER_2")
        and bool(o.get("dir_aligned", False))
        and o.get("quote_source", "live_nbbo") == "live_nbbo"
        and float(o.get("primary_spread_pct", 99.0)) <= max_basket_sp
        and not o.get("earnings_before_exp", False)
        and float(o.get("primary_emp_ev_1c", o.get("primary_ev_1c", -999.0))) > 0
        and float(o.get("primary_ev_1c", -999.0)) >= float(opt_cfg.get("min_ev_tier1_usd", -2.0))
        and float(o.get("primary_capital_1c", 9999.0)) <= max_debit_ticket
        and float(o.get("primary_rr_ratio", 0.0)) >= 1.20
    ]

    bull_opts = sorted(
        [o for o in eligible if o.get("primary_payoff_type") == "DEBIT_BULL"],
        key=lambda x: (-(1 if x["tier"] == "TIER_1" else 0), -float(x["primary_ev_1c"])),
    )
    bear_opts = sorted(
        [o for o in eligible if o.get("primary_payoff_type") == "DEBIT_BEAR"],
        key=lambda x: (-(1 if x["tier"] == "TIER_1" else 0), -float(x["primary_ev_1c"])),
    )

    if us_reg == "RISK_OFF":
        ordered_pool = bear_opts[:4] + bull_opts[:2] + bear_opts[4:] + bull_opts[2:]
    elif us_reg == "RISK_ON":
        ordered_pool = bull_opts[:6] + bear_opts[:2] + bull_opts[6:]
    else:
        ordered_pool = []
        for k in range(max(len(bull_opts), len(bear_opts))):
            if k < len(bull_opts):
                ordered_pool.append(bull_opts[k])
            if k < len(bear_opts):
                ordered_pool.append(bear_opts[k])

    ret_cols: dict[str, pd.Series] = {}
    for o in ordered_pool:
        sym = o["symbol"]
        odf = storage.get_ohlcv(sym)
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

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for sym in symbols:
        try:
            ohlcv = storage.get_ohlcv(sym)
            metric = run_symbol_backtest(sym, ohlcv, settings)
            storage.save_backtest_metric(date_str, metric)
            results.append(metric)
        except Exception as exc:
            LOG.error("Backtest failed for %s: %s", sym, exc)
            errors.append({"symbol": sym, "error": str(exc)})

    watchlist = load_watchlist(settings, markets=["US"])
    portfolio_summary = run_walkforward_barbell_backtest(storage, watchlist, settings)
    target_portfolio = build_live_barbell_portfolio(storage, settings, date_str)

    flat_rows = [{k: v for k, v in r.items() if k != "details"} for r in results]
    csv_path = out_dir / f"backtest_{date_str}.csv"
    json_path = out_dir / f"backtest_{date_str}.json"
    atomic_write_csv(pd.DataFrame(flat_rows), csv_path, index=False, encoding="utf-8-sig")

    payload = {
        "run_date": date_str,
        "model_version": str(settings["backtest"].get("strategy_version", "v5.2_barbell_multiphase_debit")),
        "count": len(results),
        "errors": errors,
        "portfolio_summary": portfolio_summary,
        "target_portfolio": target_portfolio,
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
