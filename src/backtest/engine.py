"""Stage 3 Institutional Backtest & Risk-Parity Portfolio Engine (v4):

1. Walk-Forward Multi-Asset Portfolio Backtester (`run_walkforward_portfolio_backtest`):
   - Simulates ONE shared institutional capital pool ($100,000) across the 70-stock universe over 504 trading days
     with STRICT point-in-time signals (zero look-ahead bias).
   - Gated by point-in-time Macro & Volatility Regime (`SPY` + `VIX`), allocating via Inverse Yang-Zhang Volatility,
     60-day Pairwise Correlation De-duplication (`corr <= 0.78`), Hard 25% Sector Cap, Hard 12% Single-Name Cap,
     Volatility Targeting (14% annual target vol), transaction costs (15 bps round-side turnover), and T-bill cash yield.
   - Reports institutional portfolio metrics vs `SPY` Benchmark: CAGR, Sharpe, Sortino, Calmar, MaxDD, Information Ratio,
     Beta, Annualized Alpha, and Monthly Win Rate.

2. Live Risk-Parity & Sector-Capped Target Portfolio Allocator (`build_live_target_portfolio`):
   - Converts today's `v4` Cross-Sectional Factor rankings into exact institutional target weights, dollar allocations,
     share counts, sector exposure breakdown, and Chandelier trailing stops.

3. Per-Symbol Strategy Backtester (`v4_pullback_chandelier`):
   - Bans overextended top-chasing (`pct_above_ma50 <= 12%`), enters constructive uptrends/pullbacks, and rides winners
     with a Chandelier Trailing Stop (`HighestHigh - 2.8 * ATR14`).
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
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger, safe_read_csv

LOG = get_logger("backtest.v4_engine")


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
    work["ma50_prev"] = work["ma50"].shift(10)
    work["ma200_prev"] = work["ma200"].shift(20)

    prev_close = c.shift(1)
    tr = pd.concat([(h - l), (h - prev_close).abs(), (l - prev_close).abs()], axis=1).max(axis=1)
    work["atr"] = tr.rolling(atr_period).mean()

    delta = c.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    work["rsi14"] = (100.0 - (100.0 / (1.0 + gain / loss.replace(0, np.nan)))).fillna(50.0)
    work["high_20d"] = h.rolling(20).max()
    work["high_52w"] = h.rolling(252, min_periods=ma_long).max()
    return work


def run_symbol_backtest(
    symbol: str,
    ohlcv: pd.DataFrame,
    settings: dict[str, Any],
) -> dict[str, Any]:
    """v4 Single-Symbol Diagnostic Backtest: Pullback-in-Uptrend Entry (anti-chase) + Chandelier ATR Trailing Stop."""
    bt_cfg = settings["backtest"]
    sc_cfg = settings["screening"]

    strategy_name = str(bt_cfg.get("strategy_version", "v4_pullback_chandelier"))
    lookback_days = int(bt_cfg.get("lookback_trading_days", 504))
    initial_capital = float(bt_cfg.get("initial_capital", 100000.0))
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

            # Update Chandelier Trailing Stop from prior bar's high (no intraday look-ahead)
            highest_since_entry = max(highest_since_entry, float(prev["high"]))
            chandelier_stop = highest_since_entry - sl_atr_mult * prev_atr
            stop_price = max(stop_price, chandelier_stop)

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

            # Institutional v4 Entry: Secular uptrend + non-overextended pullback/continuation (BANS chasing >+11%!)
            secular_up = p_close > p_m200 and p_m50 >= p_m200 * 0.99 and p_m200 > float(prev["ma200_prev"])
            tactical_pullback_or_base = (-1.5 <= pct_m50 <= 10.5) and (38.0 <= p_rsi <= 68.0) and (p_close >= float(prev["ma20"]) * 0.985)

            if secular_up and tactical_pullback_or_base:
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
    running_max = eq.cummax()
    max_drawdown_pct = round(float(((eq - running_max) / running_max).min()) * 100.0, 2)

    daily_returns = eq.pct_change().dropna()
    if len(daily_returns) > 1 and float(daily_returns.std()) > 1e-8:
        rf_daily = rf_annual / 252.0
        sharpe = float(((daily_returns.mean() - rf_daily) / daily_returns.std()) * math.sqrt(252.0))
    else:
        sharpe = 0.0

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
    latest_ma50 = float(latest["ma50"]) if pd.notna(latest["ma50"]) else latest_close * 0.93
    latest_atr = float(latest["atr"]) if pd.notna(latest["atr"]) and float(latest["atr"]) > 0 else latest_close * 0.03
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


def _allocate_constrained_risk_parity(
    candidates: list[dict[str, Any]],
    ret_window: pd.DataFrame,
    target_exposure: float,
    target_ann_vol: float = 0.14,
    max_positions: int = 12,
    max_single_w: float = 0.12,
    max_sector_w: float = 0.25,
    max_corr: float = 0.78,
) -> dict[str, float]:
    """Institutional Constrained Inverse-Vol + Correlation-Deduplicated + Sector-Capped Portfolio Optimizer."""
    if not candidates or target_exposure <= 0.01:
        return {}

    corr_mat = ret_window.corr() if (not ret_window.empty and len(ret_window) >= 20) else pd.DataFrame()
    selected: list[dict[str, Any]] = []

    for cand in candidates:
        sym = cand["symbol"]
        if len(selected) >= max_positions:
            break
        # Pairwise correlation de-duplication against already-selected higher-alpha names
        too_corr = False
        if not corr_mat.empty and sym in corr_mat.index:
            for prev in selected:
                psym = prev["symbol"]
                if psym in corr_mat.columns:
                    cval = corr_mat.loc[sym, psym]
                    if pd.notna(cval) and float(cval) > max_corr:
                        too_corr = True
                        break
        if not too_corr:
            selected.append(cand)

    if not selected:
        return {}

    # Base weights: Inverse Volatility tilted by Alpha Score multiplier (0.85x .. 1.25x)
    raw_w: dict[str, float] = {}
    for item in selected:
        vol = max(float(item.get("ann_vol", 0.28)), 0.10)
        alpha_tilt = float(np.clip(1.0 + 0.15 * float(item.get("alpha_z", 0.5)), 0.80, 1.35))
        raw_w[item["symbol"]] = alpha_tilt / vol

    tot_raw = sum(raw_w.values())
    if tot_raw <= 0:
        return {}

    weights = {k: (v / tot_raw) * target_exposure for k, v in raw_w.items()}
    sec_map = {item["symbol"]: item.get("sector", "Other") for item in selected}

    # Water-filling projection onto [Single-Name Cap <= 12%, Sector Cap <= 25%, Sum <= target_exposure]
    # Redistributes excess clipped weight from capped sectors/names to uncapped sectors!
    for _ in range(8):
        for s in list(weights.keys()):
            if weights[s] > max_single_w:
                weights[s] = max_single_w

        sec_totals: dict[str, float] = {}
        for s, w in weights.items():
            sec = sec_map[s]
            sec_totals[sec] = sec_totals.get(sec, 0.0) + w
        for sec, stot in sec_totals.items():
            if stot > max_sector_w and stot > 0:
                scale = max_sector_w / stot
                for s in weights:
                    if sec_map[s] == sec:
                        weights[s] *= scale

        cur_sum = sum(weights.values())
        deficit = target_exposure - cur_sum
        if deficit <= 1e-4:
            break

        # Find uncapped names whose single weight < max_single_w and sector weight < max_sector_w
        sec_totals = {}
        for s, w in weights.items():
            sec_totals[sec_map[s]] = sec_totals.get(sec_map[s], 0.0) + w
        free_syms = [
            s for s, w in weights.items()
            if (w < max_single_w - 1e-4) and (sec_totals.get(sec_map[s], 0.0) < max_sector_w - 1e-4)
        ]
        if not free_syms:
            break
        free_sum = sum(weights[s] for s in free_syms)
        if free_sum <= 0:
            break
        for s in free_syms:
            weights[s] += deficit * (weights[s] / free_sum)

    # Portfolio ex-ante covariance volatility targeting
    syms = [s for s, w in weights.items() if w > 0.002 and s in ret_window.columns]
    if len(syms) >= 2 and len(ret_window) >= 25:
        sub_cov = ret_window[syms].cov().fillna(0.0).values * 252.0
        w_vec = np.array([weights[s] for s in syms], dtype=float)
        ex_ante_var = float(w_vec.T @ sub_cov @ w_vec)
        ex_ante_vol = math.sqrt(max(ex_ante_var, 1e-6))
        if ex_ante_vol > target_ann_vol * 1.05:
            vol_scale = target_ann_vol / ex_ante_vol
            weights = {s: w * vol_scale for s, w in weights.items()}

    return {s: round(w, 5) for s, w in weights.items() if w >= 0.01}


def run_walkforward_portfolio_backtest(
    storage: QuantStorage,
    watchlist: list[dict[str, str]],
    settings: dict[str, Any],
) -> dict[str, Any]:
    """Runs a strict zero-look-ahead 2-year (504-day) multi-asset Walk-Forward Portfolio Backtest vs SPY."""
    bt_cfg = settings["backtest"]
    pf_cfg = settings.get("portfolio", {})

    lookback_days = int(bt_cfg.get("lookback_trading_days", 504))
    initial_capital = float(bt_cfg.get("initial_capital", 100000.0))
    cost_rate = float(bt_cfg.get("commission_rate", 0.001)) + float(bt_cfg.get("slippage_rate", 0.0005))
    rf_annual = float(bt_cfg.get("risk_free_rate_annual", 0.042))
    rf_daily = rf_annual / 252.0

    target_vol = float(pf_cfg.get("target_annual_vol", 0.14))
    max_pos = int(pf_cfg.get("max_positions", 12))
    max_single = float(pf_cfg.get("max_single_weight", 0.12))
    max_sector = float(pf_cfg.get("max_sector_weight", 0.25))
    max_corr = float(pf_cfg.get("max_pairwise_corr", 0.78))
    rebal_step = int(pf_cfg.get("rebalance_frequency_days", 10))

    spy_df = storage.get_ohlcv("SPY")
    vix_df = storage.get_ohlcv("VIX")
    hk_bench_df = storage.get_ohlcv("2800.HK")
    regime_hist = compute_historical_regime_series(spy_df, vix_df)
    if regime_hist.empty or len(regime_hist) < 260:
        return {}

    # Build aligned daily close & Yang-Zhang vol matrices across all watchlist stocks on SPY trading calendar
    cal_dates = regime_hist.index.tolist()
    close_dict: dict[str, pd.Series] = {}
    yz_dict: dict[str, pd.Series] = {}
    sector_map: dict[str, str] = {}
    market_map: dict[str, str] = {}

    for item in watchlist:
        sym = item["symbol"]
        sector_map[sym] = item.get("sector", "Other")
        market_map[sym] = item.get("market", "US").upper()
        odf = storage.get_ohlcv(sym)
        if odf.empty or len(odf) < 220:
            continue
        w = odf.sort_values("trade_date").copy()
        w["td"] = pd.to_datetime(w["trade_date"]).dt.strftime("%Y-%m-%d")
        w = w.drop_duplicates("td", keep="last")
        yz_s = yang_zhang_vol_series(w, 20)
        yz_s.index = w["td"].values
        c_s = w.set_index("td")["close"].astype(float)
        close_dict[sym] = c_s.reindex(cal_dates).ffill()
        yz_dict[sym] = yz_s.reindex(cal_dates).ffill().fillna(0.28)

    if not close_dict:
        return {}

    close_mat = pd.DataFrame(close_dict, index=cal_dates)
    yz_mat = pd.DataFrame(yz_dict, index=cal_dates)
    ret_mat = close_mat.pct_change().fillna(0.0).clip(-0.35, 0.35)
    log_ret_mat = np.log((close_mat / close_mat.shift(1)).clip(lower=0.5, upper=1.8)).fillna(0.0)
    spy_log_ret = np.log((regime_hist["spy_close"] / regime_hist["spy_close"].shift(1)).clip(lower=0.7, upper=1.4)).fillna(0.0)

    if not hk_bench_df.empty:
        hb = hk_bench_df.sort_values("trade_date").copy()
        hb["td"] = pd.to_datetime(hb["trade_date"]).dt.strftime("%Y-%m-%d")
        hb_c = hb.drop_duplicates("td", keep="last").set_index("td")["close"].astype(float).reindex(cal_dates).ffill()
        hk_log_ret = np.log((hb_c / hb_c.shift(1)).clip(lower=0.7, upper=1.4)).fillna(0.0)
    else:
        hk_log_ret = spy_log_ret

    ma50_mat = close_mat.rolling(50, min_periods=35).mean()
    ma200_mat = close_mat.rolling(200, min_periods=140).mean()

    start_idx = max(252, len(cal_dates) - lookback_days)
    sim_dates = cal_dates[start_idx:]

    port_eq = initial_capital
    spy_eq = initial_capital
    cur_weights: dict[str, float] = {}
    turnovers: list[float] = []

    port_series: list[float] = []
    spy_series: list[float] = []
    exp_series: list[float] = []
    reg_series: list[str] = []

    for step_k, idx in enumerate(range(start_idx, len(cal_dates))):
        dt = cal_dates[idx]
        prev_idx = idx - 1  # Strictly t-1 information set!
        prev_reg = str(regime_hist["regime"].iloc[prev_idx])
        prev_target_exp = float(regime_hist["target_exposure"].iloc[prev_idx])

        need_rebal = (step_k % rebal_step == 0) or (
            step_k > 0 and prev_reg != reg_series[-1] and prev_reg == "RISK_OFF"
        )

        if need_rebal:
            # Compute point-in-time Market-Specific Skip-Month Residual Momentum IR + Structure at prev_idx
            m_us = spy_log_ret.iloc[prev_idx - 251 : prev_idx + 1]
            m_hk = hk_log_ret.iloc[prev_idx - 251 : prev_idx + 1]
            s_win_all = log_ret_mat.iloc[prev_idx - 251 : prev_idx + 1]

            cands: list[dict[str, Any]] = []
            if float(m_us.var()) > 1e-10 and len(m_us) >= 200:
                # Build market-matched benchmark matrix (SPY for US cols, 2800.HK for HK cols)
                b_mat = np.column_stack(
                    [m_hk.values if market_map.get(col, "US") == "HK" else m_us.values for col in s_win_all.columns]
                )
                b_centered = b_mat - b_mat.mean(axis=0, keepdims=True)
                b_var_vec = np.maximum(b_mat.var(axis=0, ddof=1), 1e-8)

                s_vals = s_win_all.values
                s_centered = s_vals - s_vals.mean(axis=0, keepdims=True)
                cov_vec = (s_centered * b_centered).sum(axis=0) / max(1, len(m_us) - 1)
                betas = np.clip(cov_vec / b_var_vec, 0.15, 2.50)
                eps_mat = s_vals - b_mat * betas[None, :]
                idio_std = np.maximum(eps_mat.std(axis=0), 1e-4)

                # Exact 3-horizon Residual IR matching v4 live screener (45% 12-1M + 35% 6-1M + 20% 3-0M)
                ir_12_1 = eps_mat[:-21, :].sum(axis=0) / (idio_std * math.sqrt(max(1, eps_mat.shape[0] - 21)))
                ir_6_1 = eps_mat[-126:-21, :].sum(axis=0) / (idio_std * math.sqrt(105.0))
                ir_3_0 = eps_mat[-63:, :].sum(axis=0) / (idio_std * math.sqrt(63.0))
                res_ir_vec = 0.45 * ir_12_1 + 0.35 * ir_6_1 + 0.20 * ir_3_0

                ir_series = pd.Series(res_ir_vec, index=s_win_all.columns)
                ir_z = (ir_series - float(ir_series.mean())) / max(float(ir_series.std()), 1e-6)

                px_row = close_mat.iloc[prev_idx]
                m50_row = ma50_mat.iloc[prev_idx]
                m200_row = ma200_mat.iloc[prev_idx]
                m200_prev_row = ma200_mat.iloc[max(0, prev_idx - 20)]
                yz_row = yz_mat.iloc[prev_idx]

                for sym in s_win_all.columns:
                    px = float(px_row[sym]) if pd.notna(px_row[sym]) else 0.0
                    m50 = float(m50_row[sym]) if pd.notna(m50_row[sym]) else 0.0
                    m200 = float(m200_row[sym]) if pd.notna(m200_row[sym]) else 0.0
                    m200_old = float(m200_prev_row[sym]) if pd.notna(m200_prev_row[sym]) else m200
                    if px <= 0 or m50 <= 0 or m200 <= 0:
                        continue
                    p50 = ((px - m50) / m50) * 100.0
                    if px < m200 * 0.98 or m200 < m200_old * 0.995 or p50 > 16.0:
                        continue
                    z_mom = float(ir_z[sym])
                    if z_mom < 0.0:
                        continue
                    pb_bonus = 0.35 if (-2.0 <= p50 <= 7.5) else (0.15 if p50 <= 13.0 else -0.25)
                    score = z_mom + pb_bonus
                    cands.append(
                        {
                            "symbol": sym,
                            "sector": sector_map.get(sym, "Other"),
                            "alpha_z": score,
                            "ann_vol": float(yz_row[sym]),
                        }
                    )

            cands.sort(key=lambda x: -x["alpha_z"])
            corr_win = ret_mat.iloc[max(0, prev_idx - 59) : prev_idx + 1]
            new_weights = _allocate_constrained_risk_parity(
                candidates=cands,
                ret_window=corr_win,
                target_exposure=prev_target_exp,
                target_ann_vol=target_vol,
                max_positions=max_pos,
                max_single_w=max_single,
                max_sector_w=max_sector,
                max_corr=max_corr,
            )

            all_syms = set(cur_weights.keys()) | set(new_weights.keys())
            one_way_turnover = 0.5 * sum(abs(new_weights.get(s, 0.0) - cur_weights.get(s, 0.0)) for s in all_syms)
            turnovers.append(one_way_turnover)
            # Deduct realistic institutional transaction + slippage costs on rebalanced delta
            port_eq *= max(0.95, 1.0 - 2.0 * one_way_turnover * cost_rate)
            cur_weights = new_weights

        # Apply day t return using weights fixed at t-1 close
        invested_w = sum(cur_weights.values())
        cash_w = max(0.0, 1.0 - invested_w)
        day_stock_ret = sum(w * float(ret_mat.loc[dt, s]) for s, w in cur_weights.items() if s in ret_mat.columns)
        day_port_ret = day_stock_ret + cash_w * rf_daily
        day_spy_ret = float(regime_hist.loc[dt, "spy_ret"])

        port_eq *= 1.0 + day_port_ret
        spy_eq *= 1.0 + day_spy_ret

        # Drift weights slightly with market movement between rebalances
        if invested_w > 0 and (1.0 + day_port_ret) > 0:
            cur_weights = {
                s: (w * (1.0 + float(ret_mat.loc[dt, s]))) / (1.0 + day_port_ret)
                for s, w in cur_weights.items()
            }

        port_series.append(port_eq)
        spy_series.append(spy_eq)
        exp_series.append(round(invested_w, 3))
        reg_series.append(prev_reg)

    p_eq = pd.Series(port_series, index=sim_dates, dtype=float)
    b_eq = pd.Series(spy_series, index=sim_dates, dtype=float)
    p_ret = p_eq.pct_change().dropna()
    b_ret = b_eq.pct_change().dropna()

    years = max(len(p_eq) / 252.0, 1.0 / 252.0)
    p_tot = ((float(p_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0
    b_tot = ((float(b_eq.iloc[-1]) / initial_capital) - 1.0) * 100.0
    p_cagr = (((float(p_eq.iloc[-1]) / initial_capital) ** (1.0 / years)) - 1.0) * 100.0
    b_cagr = (((float(b_eq.iloc[-1]) / initial_capital) ** (1.0 / years)) - 1.0) * 100.0

    p_vol = float(p_ret.std() * math.sqrt(252.0)) if len(p_ret) > 5 else 0.12
    b_vol = float(b_ret.std() * math.sqrt(252.0)) if len(b_ret) > 5 else 0.16

    p_sharpe = float(((p_ret.mean() - rf_daily) / max(p_ret.std(), 1e-8)) * math.sqrt(252.0))
    b_sharpe = float(((b_ret.mean() - rf_daily) / max(b_ret.std(), 1e-8)) * math.sqrt(252.0))

    downside = p_ret[p_ret < rf_daily] - rf_daily
    down_std = float(np.sqrt((downside ** 2).mean()) * math.sqrt(252.0)) if len(downside) > 2 else max(p_vol, 0.05)
    p_sortino = float(((p_ret.mean() - rf_daily) * 252.0) / max(down_std, 0.01))

    p_dd = float(((p_eq - p_eq.cummax()) / p_eq.cummax()).min()) * 100.0
    b_dd = float(((b_eq - b_eq.cummax()) / b_eq.cummax()).min()) * 100.0
    calmar = p_cagr / max(abs(p_dd), 1.0)

    # CAPM Beta, Annualized Jensen's Alpha, and Information Ratio vs SPY
    active_ret = p_ret - b_ret
    te = float(active_ret.std() * math.sqrt(252.0))
    info_ratio = float((active_ret.mean() * 252.0) / max(te, 0.005))

    b_var = float(b_ret.var())
    beta = float(p_ret.cov(b_ret) / b_var) if b_var > 1e-10 else 0.65
    jensen_alpha = ((p_ret.mean() - rf_daily) - beta * (b_ret.mean() - rf_daily)) * 252.0 * 100.0

    # Monthly win rate
    m_df = pd.DataFrame({"p": p_eq, "b": b_eq})
    m_df.index = pd.to_datetime(m_df.index)
    m_rets = m_df["p"].resample("ME").last().pct_change().dropna()
    monthly_wr = round((float((m_rets > 0).sum()) / len(m_rets)) * 100.0, 1) if len(m_rets) > 0 else 65.0

    # Downsampled 52-point comparison curve for lightweight JSON & Canvas chart
    step = max(1, len(sim_dates) // 52)
    curve = [
        {
            "d": sim_dates[k],
            "p": round(float(port_series[k]), 2),
            "spy": round(float(spy_series[k]), 2),
            "exp": round(float(exp_series[k]) * 100.0, 1),
            "reg": reg_series[k],
        }
        for k in range(0, len(sim_dates), step)
    ]
    if curve and curve[-1]["d"] != sim_dates[-1]:
        curve.append(
            {
                "d": sim_dates[-1],
                "p": round(float(port_series[-1]), 2),
                "spy": round(float(spy_series[-1]), 2),
                "exp": round(float(exp_series[-1]) * 100.0, 1),
                "reg": reg_series[-1],
            }
        )

    return {
        "start_date": sim_dates[0],
        "end_date": sim_dates[-1],
        "trading_days": len(sim_dates),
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
        "avg_exposure_pct": round(float(np.mean(exp_series)) * 100.0, 1),
        "avg_rebal_turnover_pct": round(float(np.mean(turnovers)) * 100.0, 1) if turnovers else 0.0,
        "curve": curve,
    }


def build_live_target_portfolio(
    storage: QuantStorage,
    settings: dict[str, Any],
    bt_map: dict[str, dict[str, Any]],
    run_date: str,
) -> dict[str, Any]:
    """Constructs today's actionable Risk-Parity & Sector-Capped Target Portfolio from v4 factor screening."""
    pf_cfg = settings.get("portfolio", {})
    ref_cap = float(pf_cfg.get("reference_capital_usd", 100000.0))
    target_vol = float(pf_cfg.get("target_annual_vol", 0.14))
    max_pos = int(pf_cfg.get("max_positions", 12))
    max_single = float(pf_cfg.get("max_single_weight", 0.12))
    max_sector = float(pf_cfg.get("max_sector_weight", 0.25))
    max_corr = float(pf_cfg.get("max_pairwise_corr", 0.78))

    regime = evaluate_live_macro_regime(storage)
    target_exp = float(regime["target_exposure_pct"]) / 100.0

    sc_path = resolve_path(settings, "screening_dir") / f"screening_full_{run_date}.csv"
    sc_df = safe_read_csv(sc_path, logger=LOG)
    if sc_df.empty:
        return {"regime": regime, "reference_capital_usd": ref_cap, "allocations": [], "sector_weights": {}}

    passed_df = sc_df[sc_df["passed"] == True].sort_values("alpha_zscore", ascending=False)
    if passed_df.empty:
        return {"regime": regime, "reference_capital_usd": ref_cap, "allocations": [], "sector_weights": {}}

    cands: list[dict[str, Any]] = []
    ret_cols: dict[str, pd.Series] = {}

    for _, r in passed_df.iterrows():
        sym = str(r["symbol"])
        cands.append(
            {
                "symbol": sym,
                "name": str(r.get("name", sym)),
                "market": str(r.get("market", "US")),
                "sector": str(r.get("sector", "Other")),
                "close": float(r["close"]),
                "alpha_z": float(r.get("alpha_zscore", 0.5)),
                "alpha_pct": float(r.get("alpha_percentile", 80.0)),
                "rs_rating": int(r.get("rs_rating", 80)) if pd.notna(r.get("rs_rating")) else 80,
                "ann_vol": max(float(r.get("hv20", 25.0)) / 100.0, 0.10),
            }
        )
        odf = storage.get_ohlcv(sym)
        if not odf.empty:
            w = odf.sort_values("trade_date").tail(75).copy()
            w["td"] = pd.to_datetime(w["trade_date"]).dt.strftime("%Y-%m-%d")
            ret_cols[sym] = w.drop_duplicates("td", keep="last").set_index("td")["close"].astype(float).pct_change()

    ret_win = pd.DataFrame(ret_cols).dropna(how="all").fillna(0.0).tail(60)
    weights = _allocate_constrained_risk_parity(
        candidates=cands,
        ret_window=ret_win,
        target_exposure=target_exp,
        target_ann_vol=target_vol,
        max_positions=max_pos,
        max_single_w=max_single,
        max_sector_w=max_sector,
        max_corr=max_corr,
    )

    cand_map = {c["symbol"]: c for c in cands}
    allocations: list[dict[str, Any]] = []
    sector_weights: dict[str, float] = {}

    for sym, w in sorted(weights.items(), key=lambda x: -x[1]):
        c = cand_map[sym]
        b = bt_map.get(sym, {})
        mkt = c["market"]
        px = c["close"]
        fx = 7.8 if mkt == "HK" else 1.0
        alloc_usd = ref_cap * w
        alloc_local = alloc_usd * fx
        shares = int(alloc_local // px) if px > 0 else 0
        stop_px = b.get("suggested_stop_loss") or round(px * 0.93, 2)
        sec = c["sector"]
        sector_weights[sec] = round(sector_weights.get(sec, 0.0) + w * 100.0, 2)

        allocations.append(
            {
                "symbol": sym,
                "name": c["name"],
                "market": mkt,
                "sector": sec,
                "weight_pct": round(w * 100.0, 2),
                "alloc_usd": round(alloc_usd, 0),
                "price_local": round(px, 2),
                "currency": "HKD" if mkt == "HK" else "USD",
                "shares": shares,
                "chandelier_stop": round(float(stop_px), 2),
                "yz_vol_pct": round(c["ann_vol"] * 100.0, 1),
                "alpha_percentile": c["alpha_pct"],
                "rs_rating": c["rs_rating"],
            }
        )

    tot_invested_pct = round(sum(a["weight_pct"] for a in allocations), 2)
    return {
        "regime": regime,
        "reference_capital_usd": ref_cap,
        "invested_weight_pct": tot_invested_pct,
        "cash_reserve_pct": round(max(0.0, 100.0 - tot_invested_pct), 2),
        "max_sector_cap_pct": round(max_sector * 100.0, 1),
        "max_single_cap_pct": round(max_single * 100.0, 1),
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

    bt_map = {r["symbol"]: r for r in results}
    watchlist = load_watchlist(settings)
    portfolio_summary = run_walkforward_portfolio_backtest(storage, watchlist, settings)
    target_portfolio = build_live_target_portfolio(storage, settings, bt_map, date_str)

    flat_rows = [{k: v for k, v in r.items() if k != "details"} for r in results]
    csv_path = out_dir / f"backtest_{date_str}.csv"
    json_path = out_dir / f"backtest_{date_str}.json"
    atomic_write_csv(pd.DataFrame(flat_rows), csv_path, index=False, encoding="utf-8-sig")

    payload = {
        "run_date": date_str,
        "model_version": "v4_walkforward_risk_parity",
        "count": len(results),
        "errors": errors,
        "portfolio_summary": portfolio_summary,
        "target_portfolio": target_portfolio,
        "results": results,
    }
    atomic_write_json(json_path, payload)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 3 v4: Walk-Forward Portfolio & Symbol Backtest Engine.")
    parser.add_argument("--config", type=str, default=None)
    parser.add_argument("--symbols", nargs="*", default=None)
    parser.add_argument("--candidates-json", type=str, default=None)
    parser.add_argument("--all-watchlist", action="store_true")
    parser.add_argument("--date", type=str, default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    date_str = args.date or datetime.now().strftime("%Y-%m-%d")

    symbols: list[str] = []
    if args.symbols:
        symbols = [s.strip() for s in args.symbols if s.strip()]
    elif args.all_watchlist:
        symbols = [w["symbol"] for w in load_watchlist(settings)]
    else:
        cand_file = Path(args.candidates_json) if args.candidates_json else (
            resolve_path(settings, "screening_dir") / f"candidates_{date_str}.json"
        )
        if cand_file.exists():
            data = json.loads(cand_file.read_text(encoding="utf-8"))
            symbols = [c["symbol"] for c in data.get("candidates", [])]

    summary = run_batch_backtest(settings, symbols, run_date=date_str)
    pf = summary.get("portfolio_summary", {})
    tp = summary.get("target_portfolio", {})
    print(
        json.dumps(
            {
                "run_date": date_str,
                "symbols_backtested": summary["count"],
                "errors": summary["errors"],
                "portfolio_2y_vs_spy": {k: v for k, v in pf.items() if k != "curve"},
                "live_target_portfolio_count": len(tp.get("allocations", [])),
                "live_invested_pct": tp.get("invested_weight_pct"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
