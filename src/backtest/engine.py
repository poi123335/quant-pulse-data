"""Stage 3 Quantitative Backtest Engine (v2):
Institutional Trend-Following Backtester with:
- Trend Alignment (Close > MA50 > MA150 > MA200)
- Rising MA Slope Confirmation (MA50 10d rising & MA200 20d rising) to filter topping distributions
- Buffered MA50 Trend-Break Exit (Close < MA50 - 1.0*ATR) + 3.0x ATR Stop-Loss to prevent whipsaws
- Uncapped Trend Riding (optional fixed R:R cap) + 5-day Re-Entry Cooldown
- Atomic file exports & per-symbol fault isolation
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
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger, safe_read_json

LOG = get_logger("backtest.engine")


def compute_indicators(
    df: pd.DataFrame,
    ma_short: int = 50,
    ma_mid: int = 150,
    ma_long: int = 200,
    atr_period: int = 14,
    ma50_slope_lb: int = 10,
    ma200_slope_lb: int = 20,
) -> pd.DataFrame:
    work = df.sort_values("trade_date").copy().reset_index(drop=True)
    work["ma50"] = work["close"].rolling(ma_short).mean()
    work["ma150"] = work["close"].rolling(ma_mid).mean()
    work["ma200"] = work["close"].rolling(ma_long).mean()
    work["ma50_prev"] = work["ma50"].shift(ma50_slope_lb)
    work["ma200_prev"] = work["ma200"].shift(ma200_slope_lb)

    prev_close = work["close"].shift(1)
    tr = pd.concat(
        [
            work["high"] - work["low"],
            (work["high"] - prev_close).abs(),
            (work["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    work["atr"] = tr.rolling(atr_period).mean()
    work["high_20d"] = work["high"].rolling(20).max()
    work["low_20d"] = work["low"].rolling(20).min()
    work["high_52w"] = work["high"].rolling(252, min_periods=ma_long).max()
    work["low_52w"] = work["low"].rolling(252, min_periods=ma_long).min()
    return work


def run_symbol_backtest(
    symbol: str,
    ohlcv: pd.DataFrame,
    settings: dict[str, Any],
) -> dict[str, Any]:
    bt_cfg = settings["backtest"]
    sc_cfg = settings["screening"]

    strategy_name = str(bt_cfg.get("strategy_version", "v2_trend_slope_buffered"))
    lookback_days = int(bt_cfg.get("lookback_trading_days", 504))
    initial_capital = float(bt_cfg.get("initial_capital", 100000.0))
    commission = float(bt_cfg.get("commission_rate", 0.001))
    slippage = float(bt_cfg.get("slippage_rate", 0.0005))
    rf_annual = float(bt_cfg.get("risk_free_rate_annual", 0.04))
    atr_period = int(bt_cfg.get("atr_period", 14))
    sl_atr_mult = float(bt_cfg.get("stop_loss_atr_multiplier", 3.0))
    ma50_buf_atr = float(bt_cfg.get("ma50_exit_buffer_atr", 1.0))
    use_fixed_tp = bool(bt_cfg.get("use_fixed_take_profit_cap", False))
    tp_rr = float(bt_cfg.get("take_profit_rr_ratio", 2.5))
    max_hold = int(bt_cfg.get("max_holding_days", 180))
    cooldown_bars = int(bt_cfg.get("reentry_cooldown_days", 5))
    req_ma50_up = bool(bt_cfg.get("require_ma50_rising", True))
    req_ma200_up = bool(bt_cfg.get("require_ma200_rising", True))
    ma50_slope_lb = int(bt_cfg.get("ma50_slope_lookback", 10))
    ma200_slope_lb = int(bt_cfg.get("ma200_slope_lookback", 20))
    req_near_52w_h = bool(bt_cfg.get("require_near_52w_high", True))
    max_below_52w_h = float(bt_cfg.get("max_pct_below_52w_high", 25.0)) / 100.0
    req_above_52w_l = bool(bt_cfg.get("require_above_52w_low", False))
    min_above_52w_l = float(bt_cfg.get("min_pct_above_52w_low", 25.0)) / 100.0

    ma_short = int(sc_cfg.get("ma_short", 50))
    ma_mid = int(sc_cfg.get("ma_mid", 150))
    ma_long = int(sc_cfg.get("ma_long", 200))

    if ohlcv.empty or len(ohlcv) < ma_long + 10:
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

    df = compute_indicators(ohlcv, ma_short, ma_mid, ma_long, atr_period, ma50_slope_lb, ma200_slope_lb)

    cash = initial_capital
    shares = 0.0
    in_pos = False
    entry_price = 0.0
    entry_date = ""
    stop_price = 0.0
    target_price = 0.0
    entry_idx = 0
    last_exit_idx = -999

    trades: list[dict[str, Any]] = []
    equity_curve: list[float] = []
    equity_dates: list[str] = []

    start_idx = max(ma_long, len(df) - lookback_days)
    for i in range(start_idx, len(df)):
        row = df.iloc[i]
        prev = df.iloc[i - 1]
        trade_date = pd.to_datetime(row["trade_date"]).strftime("%Y-%m-%d")

        if in_pos:
            holding_days = i - entry_idx
            exit_price = None
            exit_reason = None
            prev_atr = float(prev["atr"]) if pd.notna(prev["atr"]) else 0.0

            if float(row["low"]) <= stop_price:
                exit_price = min(float(row["open"]), stop_price) * (1.0 - slippage)
                exit_reason = "stop_loss"
            elif use_fixed_tp and float(row["high"]) >= target_price:
                exit_price = max(float(row["open"]), target_price) * (1.0 - slippage)
                exit_reason = "take_profit"
            elif pd.notna(row["ma50"]) and float(row["close"]) < (float(row["ma50"]) - ma50_buf_atr * prev_atr):
                exit_price = float(row["close"]) * (1.0 - slippage)
                exit_reason = "trend_break_ma50"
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
            and pd.notna(prev["atr"])
            and float(prev["atr"]) > 0
        ):
            aligned = (
                float(prev["close"]) > float(prev["ma50"])
                and float(prev["ma50"]) > float(prev["ma150"])
                and float(prev["ma150"]) > float(prev["ma200"])
            )
            if aligned and req_ma50_up:
                aligned = pd.notna(prev["ma50_prev"]) and float(prev["ma50"]) > float(prev["ma50_prev"])
            if aligned and req_ma200_up:
                aligned = pd.notna(prev["ma200_prev"]) and float(prev["ma200"]) > float(prev["ma200_prev"])
            if aligned and req_near_52w_h and pd.notna(prev["high_52w"]) and float(prev["high_52w"]) > 0:
                aligned = float(prev["close"]) >= float(prev["high_52w"]) * (1.0 - max_below_52w_h)
            if aligned and req_above_52w_l and pd.notna(prev["low_52w"]) and float(prev["low_52w"]) > 0:
                aligned = float(prev["close"]) >= float(prev["low_52w"]) * (1.0 + min_above_52w_l)

            if aligned:
                entry_price = float(row["open"]) * (1.0 + slippage)
                risk_per_share = sl_atr_mult * float(prev["atr"])
                if entry_price > 0 and risk_per_share > 0:
                    stop_price = entry_price - risk_per_share
                    target_price = entry_price + tp_rr * risk_per_share
                    shares = cash / (entry_price * (1.0 + commission))
                    cash = 0.0
                    in_pos = True
                    entry_date = trade_date
                    entry_idx = i

        mark_equity = cash + (shares * float(row["close"]) if in_pos else 0.0)
        equity_curve.append(mark_equity)
        equity_dates.append(trade_date)

    # Mark open position at last close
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

    eq = pd.Series(equity_curve, dtype=float)
    if eq.empty:
        eq = pd.Series([initial_capital], dtype=float)

    running_max = eq.cummax()
    drawdowns = (eq - running_max) / running_max
    max_drawdown_pct = round(float(drawdowns.min()) * 100.0, 2)

    daily_returns = eq.pct_change().dropna()
    if len(daily_returns) > 1 and float(daily_returns.std()) > 0:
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

    # Actionable next-session trade plan levels based on latest bar
    latest = df.iloc[-1]
    latest_close = float(latest["close"])
    latest_ma50 = float(latest["ma50"]) if pd.notna(latest["ma50"]) else latest_close * 0.92
    latest_atr = float(latest["atr"]) if pd.notna(latest["atr"]) and float(latest["atr"]) > 0 else latest_close * 0.03

    suggested_entry = round(latest_close, 4)
    atr_stop = latest_close - sl_atr_mult * latest_atr
    ma50_buf_stop = latest_ma50 - ma50_buf_atr * latest_atr
    candidate_stop = max(atr_stop, ma50_buf_stop) if ma50_buf_stop < latest_close - 1.2 * latest_atr else atr_stop
    suggested_stop_loss = round(max(candidate_stop, 0.01), 4)
    risk = max(suggested_entry - suggested_stop_loss, latest_atr)
    suggested_target = round(suggested_entry + tp_rr * risk, 4)
    rr_ratio = round((suggested_target - suggested_entry) / (suggested_entry - suggested_stop_loss), 2) if suggested_entry > suggested_stop_loss else tp_rr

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
            ] + ([{"d": equity_dates[-1], "v": round(equity_curve[-1], 2)}] if equity_dates else []),
        },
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

    out_json = out_dir / f"backtest_{date_str}.json"
    out_csv = out_dir / f"backtest_{date_str}.csv"
    payload = {"run_date": date_str, "count": len(results), "errors": errors, "results": results}
    atomic_write_json(out_json, payload)

    flat = [
        {k: v for k, v in r.items() if k != "details"}
        | {
            "stop_loss_pct": r["details"].get("stop_loss_pct"),
            "target_upside_pct": r["details"].get("target_upside_pct"),
            "latest_atr14": r["details"].get("latest_atr14"),
        }
        for r in results
    ]
    atomic_write_csv(pd.DataFrame(flat), out_csv, index=False, encoding="utf-8-sig")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 3: Historical Strategy Backtest & Trade Plan Engine (v2).")
    parser.add_argument("--symbols", nargs="*", default=None, help="Symbols to backtest (e.g. NVDA 0700.HK)")
    parser.add_argument("--candidates-json", default=None, help="Load symbols from Stage 2 candidates JSON")
    parser.add_argument("--all-watchlist", action="store_true", help="Backtest all enabled watchlist symbols")
    parser.add_argument("--config", default=None, help="Path to settings.json")
    parser.add_argument("--date", default=None, help="Override run date YYYY-MM-DD")
    args = parser.parse_args()

    settings = load_settings(args.config)
    symbols: list[str] = list(args.symbols or [])
    if args.candidates_json:
        cand_data = safe_read_json(args.candidates_json, default={}, logger=LOG)
        symbols.extend([c["symbol"] for c in cand_data.get("candidates", [])])
    if args.all_watchlist:
        symbols.extend([w["symbol"] for w in load_watchlist(settings)])
    symbols = list(dict.fromkeys(symbols))

    if not symbols:
        raise SystemExit("No symbols provided. Use --symbols, --candidates-json, or --all-watchlist.")

    result = run_batch_backtest(settings, symbols, run_date=args.date)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
