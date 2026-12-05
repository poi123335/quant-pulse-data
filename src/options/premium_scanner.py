"""Institutional Options Income Strategy Scanner (30-45 DTE):
Combines local SQLite OHLCV (HV20/HV60/HV Rank), Stage 2 technical trend & 2Y backtest metrics,
and live yfinance option chains to construct actionable premium-selling strategies:
- Cash-Secured Put (CSP) / Wheel
- Bull Put Credit Spread (PCS)
- Iron Condor (IC)
- Covered Call (CC)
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

    tail_1y = hv20_series.dropna().tail(252)
    if len(tail_1y) > 20 and (tail_1y.max() - tail_1y.min()) > 1e-6:
        hv_rank = float(((hv20 - tail_1y.min()) / (tail_1y.max() - tail_1y.min())) * 100.0)
    else:
        hv_rank = 50.0
    return {
        "hv20": round(hv20 * 100.0, 1),
        "hv60": round(hv60 * 100.0, 1),
        "hv_rank": round(hv_rank, 1),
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
        # Guard against wildly wide quotes
        if (ask - bid) <= max(0.50, bid * 0.60):
            return round((bid + ask) / 2.0, 2)
        return round(bid + (ask - bid) * 0.25, 2)
    if bid > 0:
        return round(bid, 2)
    return round(last, 2) if (int(row.get("openInterest") or 0) >= 50 and last > 0) else 0.0


def _pick_by_delta(df: pd.DataFrame, spot: float, t_years: float, target_abs_delta: float, opt_type: str, hv_fallback: float) -> dict[str, Any] | None:
    if df is None or df.empty:
        return None
    work = df.copy()
    if opt_type == "put":
        work = work[work["strike"] <= spot * 1.01]
    else:
        work = work[work["strike"] >= spot * 0.99]
    if work.empty:
        return None

    best_row = None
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
            best_row = row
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


def _pick_wing(df: pd.DataFrame, short_strike: float, spot: float, t_years: float, opt_type: str, hv_fallback: float) -> dict[str, Any] | None:
    """Picks a protective long wing with institutional symmetric width (~8-15% of spot, min $1, max $10)."""
    if df is None or df.empty:
        return None
    desired_width = max(1.0, min(10.0, round((spot * 0.10) * 2.0) / 2.0))
    target_strike = short_strike - desired_width if opt_type == "put" else short_strike + desired_width
    work = df[df["strike"] < short_strike] if opt_type == "put" else df[df["strike"] > short_strike]
    if work.empty:
        return None

    best_info = None
    best_dist = 9999.0
    for _, row in work.iterrows():
        strike = float(row["strike"])
        width = abs(strike - short_strike)
        if width < 1.0 or width > max(12.5, spot * 0.22):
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

    # Pick key legs: ~23Δ short put, symmetric protective long put, ~22Δ short call, symmetric protective long call
    short_put = _pick_by_delta(chain.puts, spot, t_years, 0.23, "put", hv_fallback)
    short_call = _pick_by_delta(chain.calls, spot, t_years, 0.22, "call", hv_fallback)

    if not short_put:
        return {"symbol": symbol, "status": "no_valid_put"}

    long_put = _pick_wing(chain.puts, short_put["strike"], spot, t_years, "put", hv_fallback)
    long_call = _pick_wing(chain.calls, short_call["strike"], spot, t_years, "call", hv_fallback) if short_call else None

    # Check if earnings falls before expiration
    earnings_before_exp = False
    if next_earn and isinstance(next_earn, str) and len(next_earn) >= 10:
        try:
            ed_dt = datetime.strptime(next_earn[:10], "%Y-%m-%d")
            exp_dt = datetime.strptime(expiry, "%Y-%m-%d")
            earnings_before_exp = today <= ed_dt <= exp_dt
        except ValueError:
            pass

    # Determine optimal institutional income strategy by technical regime + IV + volatility
    iv_pct = short_put["iv_pct"]
    vrp_ratio = round(iv_pct / max(10.0, hv_stats["hv20"]), 2)
    high_vol = iv_pct >= 45.0 or abs(max_dd) >= 30.0

    # Compute metrics for CSP, PCS, and Iron Condor
    csp_credit_sh = short_put["mid"]
    csp_credit_1c = round(csp_credit_sh * 100.0, 2)
    csp_collateral = round(short_put["strike"] * 100.0, 2)
    csp_roc = round((csp_credit_1c / csp_collateral) * 100.0, 2) if csp_collateral > 0 else 0.0
    csp_ann = round(csp_roc * (365.0 / dte), 1)
    csp_breakeven = round(short_put["strike"] - csp_credit_sh, 2)
    csp_buffer_pct = round(((spot - csp_breakeven) / spot) * 100.0, 1)

    pcs_data = None
    if long_put and short_put["strike"] > long_put["strike"]:
        width = round(short_put["strike"] - long_put["strike"], 2)
        net_credit = round(max(0.05, short_put["mid"] - long_put["mid"]), 2)
        if net_credit <= width * 0.50 and net_credit >= 0.12:
            max_risk = round(max(0.05, width - net_credit) * 100.0, 2)
            pcs_roc = round(((net_credit * 100.0) / max_risk) * 100.0, 1)
            pcs_data = {
                "short_strike": short_put["strike"],
                "long_strike": long_put["strike"],
                "width": width,
                "credit_per_share": net_credit,
                "credit_1c": round(net_credit * 100.0, 2),
                "max_risk_1c": max_risk,
                "roc_pct": pcs_roc,
                "ann_yield_pct": round(pcs_roc * (365.0 / dte), 1),
                "pop": short_put["pop"],
                "breakeven": round(short_put["strike"] - net_credit, 2),
            }

    ic_data = None
    if pcs_data and short_call and long_call and long_call["strike"] > short_call["strike"]:
        call_width = round(long_call["strike"] - short_call["strike"], 2)
        call_credit = round(max(0.05, short_call["mid"] - long_call["mid"]), 2)
        if call_credit <= call_width * 0.50:
            total_credit = round(pcs_data["credit_per_share"] + call_credit, 2)
            max_wing = max(pcs_data["width"], call_width)
            if total_credit < max_wing * 0.60:
                ic_max_risk = round(max(0.10, max_wing - total_credit) * 100.0, 2)
                ic_roc = round(((total_credit * 100.0) / ic_max_risk) * 100.0, 1)
                ic_pop = round(max(35.0, 100.0 - (100.0 - short_put["pop"]) - (100.0 - short_call["pop"])), 1)
                ic_data = {
                    "put_short": short_put["strike"],
                    "put_long": long_put["strike"],
                    "call_short": short_call["strike"],
                    "call_long": long_call["strike"],
                    "credit_per_share": total_credit,
                    "credit_1c": round(total_credit * 100.0, 2),
                    "max_risk_1c": ic_max_risk,
                    "roc_pct": ic_roc,
                    "ann_yield_pct": round(ic_roc * (365.0 / dte), 1),
                    "pop": ic_pop,
                    "profit_range": f"${round(short_put['strike'] - total_credit, 2)} – ${round(short_call['strike'] + total_credit, 2)}",
                }

    # Strategy recommendation engine
    if passed or (pct_ma50 >= -2.5 and spot >= ma200 * 0.96):
        if high_vol and pcs_data:
            rec_strategy = "Bull Put Spread"
            rec_zh = "牛市認沽價差（限定風險收金）"
            rec_reason = f"技術結構強勢／貼近支撐（距MA50 {pct_ma50:+.1f}%），惟 IV 偏高（{iv_pct:.1f}%），採用價差鎖定最大虧損並大幅提升保證金回報率。"
        else:
            rec_strategy = "Cash-Secured Put (Wheel)"
            rec_zh = "現金擔保賣出認沽（Wheel 接貨收租）"
            rec_reason = f"均線多頭或貼近支撐（距MA50 {pct_ma50:+.1f}%），股價低於 $100 擔保金輕，賣出 ~23Δ Put 賺取高勝率期權金（POP {short_put['pop']}%），即使被行權亦可低於現價 {csp_buffer_pct}% 接貨轉做 Covered Call。"
    elif pct_ma50 <= -12.0 and high_vol and pcs_data:
        if sharpe_2y >= 0.5 and ic_data:
            rec_strategy = "Iron Condor (Defensive)"
            rec_zh = "鐵鷹價差（區間雙邊收金）"
            rec_reason = f"過去 2 年趨勢回測表現極強（夏普 {sharpe_2y:.2f}、回報 {ret_2y:+.1f}%），但短線深度回調（距MA50 {pct_ma50:+.1f}%）且 IV 高達 {iv_pct:.1f}%，未見站回 MA50 前以寬區間鐵鷹雙邊收租控風險。"
        else:
            rec_strategy = "Bull Put Spread (Deep OTM)"
            rec_zh = "深價外牛市認沽價差（高波幅控險）"
            rec_reason = f"目前處於均線下方調整（距MA50 {pct_ma50:+.1f}%），嚴禁裸賣 Put；若參與收金須用限定風險價差並維持小倉位。"
    elif ic_data and -12.0 < pct_ma50 < -2.5:
        rec_strategy = "Iron Condor"
        rec_zh = "鐵鷹價差（中性震盪收租）"
        rec_reason = f"股價處於 MA50 下方溫和整固區間（距MA50 {pct_ma50:+.1f}%），方向性未明，透過鐵鷹價差同時收取上下兩端時間值（Theta）。"
    else:
        rec_strategy = "Cash-Secured Put (Wheel)"
        rec_zh = "現金擔保賣出認沽（低位收息接貨）"
        rec_reason = f"低波幅大型機構股（IV {iv_pct:.1f}%），適合透過賣出 OTM Put 穩健收取期權金。"

    # Select primary headline yield/collateral based on recommended strategy
    if rec_strategy.startswith("Cash-Secured"):
        primary_credit = csp_credit_1c
        primary_capital = csp_collateral
        primary_roc = csp_roc
        primary_ann = csp_ann
        primary_pop = short_put["pop"]
        primary_legs = f"Sell {expiry} ${short_put['strike']}P @ ${short_put['mid']}"
    elif rec_strategy.startswith("Iron Condor") and ic_data:
        primary_credit = ic_data["credit_1c"]
        primary_capital = ic_data["max_risk_1c"]
        primary_roc = ic_data["roc_pct"]
        primary_ann = ic_data["ann_yield_pct"]
        primary_pop = ic_data["pop"]
        primary_legs = f"Put {ic_data['put_long']}/{ic_data['put_short']} + Call {ic_data['call_short']}/{ic_data['call_long']} ({expiry})"
    elif pcs_data:
        primary_credit = pcs_data["credit_1c"]
        primary_capital = pcs_data["max_risk_1c"]
        primary_roc = pcs_data["roc_pct"]
        primary_ann = pcs_data["ann_yield_pct"]
        primary_pop = pcs_data["pop"]
        primary_legs = f"Sell ${pcs_data['short_strike']}P / Buy ${pcs_data['long_strike']}P ({expiry})"
    else:
        primary_credit = csp_credit_1c
        primary_capital = csp_collateral
        primary_roc = csp_roc
        primary_ann = csp_ann
        primary_pop = short_put["pop"]
        primary_legs = f"Sell {expiry} ${short_put['strike']}P @ ${short_put['mid']}"

    # Suitability tier (Tier 1 = Prime Income Pick, Tier 2 = Tactical/Spread Only, Tier 3 = Caution/Earnings Risk)
    if (passed or pct_ma50 >= -5.0) and not earnings_before_exp and primary_ann >= 15.0 and short_put["oi"] >= 100:
        tier = "TIER_1"
    elif not earnings_before_exp and primary_ann >= 12.0:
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
        "primary_legs": primary_legs,
        "primary_credit_1c": primary_credit,
        "primary_capital_1c": primary_capital,
        "primary_roc_pct": primary_roc,
        "primary_ann_yield_pct": primary_ann,
        "primary_pop": primary_pop,
        "csp": {
            "strike": short_put["strike"],
            "bid": short_put["bid"],
            "ask": short_put["ask"],
            "mid": short_put["mid"],
            "delta": short_put["delta"],
            "theta_day": short_put["theta_day"],
            "pop": short_put["pop"],
            "oi": short_put["oi"],
            "credit_1c": csp_credit_1c,
            "collateral_1c": csp_collateral,
            "roc_pct": csp_roc,
            "ann_yield_pct": csp_ann,
            "breakeven": csp_breakeven,
            "buffer_pct": csp_buffer_pct,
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
    results.sort(key=lambda x: (tier_order.get(x["tier"], 9), -x["primary_ann_yield_pct"]))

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
            "expiry": r["expiry"],
            "dte": r["dte"],
            "iv_pct": r["iv_pct"],
            "hv20": r["hv20"],
            "vrp_ratio": r["vrp_ratio"],
            "rec_strategy": r["rec_strategy"],
            "primary_legs": r["primary_legs"],
            "primary_credit_1c": r["primary_credit_1c"],
            "primary_capital_1c": r["primary_capital_1c"],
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
    parser = argparse.ArgumentParser(description="Scan live 30-45 DTE option chains for income strategies.")
    parser.add_argument("--symbols", nargs="*", required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    res = run_options_scan(settings, args.symbols, run_date=args.date)
    print(f"Scanned {res['count']} option chains (errors={len(res['errors'])})")
    for r in res["results"]:
        print(
            f"{r['tier']} | {r['symbol']:<5} ${r['spot']:<6.2f} | IV {r['iv_pct']:>5.1f}% (VRP {r['vrp_ratio']:>4.2f}x) | "
            f"{r['rec_strategy']:<26} | {r['primary_legs']:<36} | "
            f"Cr ${r['primary_credit_1c']:>6.0f} / Cap ${r['primary_capital_1c']:>6.0f} | "
            f"Ann {r['primary_ann_yield_pct']:>5.1f}% | POP {r['primary_pop']:>4.1f}% | EarnRisk={r['earnings_before_exp']}"
        )


if __name__ == "__main__":
    main()
