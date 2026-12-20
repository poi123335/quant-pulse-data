"""Comprehensive end-to-end verification suite for QuantPulse v5.2 US Barbell Convexity Desk."""
from __future__ import annotations

import ast
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.backtest.engine import build_live_barbell_portfolio, run_batch_backtest
from src.charts.analytics import analyze_candles, compute_channel_lines
from src.charts.short_selling import _get_tw_short_data, _get_us_short_data
from src.collectors.auto_catalysts import build_auto_catalysts
from src.config_loader import load_settings
from src.dashboard.build_dashboard import export_dashboard
from src.options.premium_scanner import (
    _bs_vertical_np,
    bs_greeks,
    compute_vol_and_empirical_dist,
    scan_symbol_options,
    simulate_double_barrier_ev,
)
from src.regime.macro_regime import compute_historical_regime_series
from src.screener.trend_screener import run_screening
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_json, atomic_write_text, retry_call, safe_read_json


def _make_series(
    n_days: int,
    start_price: float,
    drift: float,
    vol: float,
    volume: float,
    seed: int,
    end_date: str = "2026-12-18",
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=end_date, periods=n_days)
    returns = rng.normal(drift, vol, size=n_days)
    closes = start_price * np.cumprod(1.0 + returns)
    opens = closes * (1.0 + rng.normal(0.0, 0.002, size=n_days))
    highs = np.maximum(opens, closes) * (1.0 + rng.uniform(0.002, 0.012, size=n_days))
    lows = np.minimum(opens, closes) * (1.0 - rng.uniform(0.002, 0.012, size=n_days))
    vols = volume * rng.uniform(0.85, 1.15, size=n_days)
    return pd.DataFrame(
        {
            "trade_date": dates.strftime("%Y-%m-%d"),
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": vols,
            "turnover": closes * vols,
        }
    )


def verify_resilience_utilities() -> None:
    attempts = {"n": 0}

    def flaky() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise ConnectionError("transient timeout")
        return "recovered"

    out = retry_call(flaky, max_attempts=3, base_delay=0.01, jitter=0.0, label="test_flaky")
    assert out == "recovered" and attempts["n"] == 3

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "test.json"
        atomic_write_json(p, {"ok": True, "count": 42})
        assert safe_read_json(p)["count"] == 42
        assert [f.name for f in Path(tmp).iterdir()] == ["test.json"]
        bad = Path(tmp) / "corrupt.json"
        atomic_write_text(bad, "{broken json")
        assert safe_read_json(bad, default={"fallback": 1}) == {"fallback": 1}
    print("[PASS] Resilience utilities verified.")


def verify_workflow_syntax() -> None:
    wf_path = PROJECT_ROOT / "workflows" / "daily_research_workflow.py"
    source = wf_path.read_text(encoding="utf-8")
    compile(source, str(wf_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    print("[PASS] Workflow script syntax verified.")


def verify_macro_regime_vix_deescalation() -> None:
    spy_df = _make_series(320, 600.0, 0.0005, 0.018, 50_000_000, seed=101)
    # Force final 10 bars below MA200 with high backward YZ20, then sharp V-bottom squeeze with VIX falling < 20.5!
    spy_df.loc[spy_df.index[-15:-1], "close"] = spy_df["close"].iloc[-200:-1].mean() * 0.96
    spy_df.loc[spy_df.index[-15:-1], "high"] = spy_df["close"].iloc[-15:-1] * 1.02
    spy_df.loc[spy_df.index[-15:-1], "low"] = spy_df["close"].iloc[-15:-1] * 0.98
    spy_df.loc[spy_df.index[-1], "close"] = spy_df["close"].iloc[-2] * 1.025
    spy_df.loc[spy_df.index[-1], "high"] = spy_df["close"].iloc[-1] * 1.005
    spy_df.loc[spy_df.index[-1], "low"] = spy_df["close"].iloc[-2] * 0.998

    vix_df = pd.DataFrame(
        {
            "trade_date": spy_df["trade_date"],
            "open": 23.0,
            "high": 24.0,
            "low": 22.0,
            "close": 23.5,
            "volume": 0.0,
            "turnover": 0.0,
        }
    )
    vix_df.loc[vix_df.index[-1], "close"] = 19.7
    hist = compute_historical_regime_series(spy_df, vix_df)
    assert hist["regime"].iloc[-1] == "NEUTRAL_CHOP", f"Expected NEUTRAL_CHOP on VIX vol-crush squeeze, got {hist['regime'].iloc[-1]}"
    assert hist["regime"].iloc[-5] == "RISK_OFF", f"Expected RISK_OFF during elevated vol selloff, got {hist['regime'].iloc[-5]}"
    print("[PASS] Macro regime forward-VIX vol-crush de-escalation verified.")


def verify_double_barrier_and_no_flip() -> None:
    # 1) Day-0 basis calibration & conservative SL-before-TP test
    ohlcv = _make_series(500, 266.0, 0.0003, 0.011, 20_000_000, seed=42)
    vol_stats = compute_vol_and_empirical_dist(ohlcv)
    sim_put = simulate_double_barrier_ev(
        spot=266.54, k_long=270.0, k_short=265.0, dte=28, roll_dte=14,
        exec_debit=2.16, gtc_tp_sh=3.35, gtc_sl_sh=1.30,
        iv_long=0.143, iv_short=0.158, r=0.042, q=0.013,
        vol_stats=vol_stats, direction="BEAR", rt_comm=2.60, exit_slip_sh=0.02, drift_neutral=True,
    )
    # Must NEVER produce fake 95% touchPOP / +$32 EV on an efficient drift-neutral ETF put spread!
    assert sim_put["win_rate"] < 72.0, f"Double-barrier drift-neutral win_rate suspiciously inflated: {sim_put}"
    assert sim_put["ev_1c"] < 15.0, f"Drift-neutral EV suspiciously inflated: {sim_put}"
    assert abs((sim_put["tp_rate"] + sim_put["sl_rate"] + sim_put["roll_rate"]) - 100.0) <= 0.5, sim_put

    # 2) Same-bar SL-before-TP test: huge intraday swing crossing BOTH SL and TP on day 1 MUST record SL!
    huge_swing = pd.DataFrame(
        {
            "trade_date": pd.bdate_range(end="2026-12-18", periods=80).strftime("%Y-%m-%d"),
            "open": [100.0] * 80,
            "high": [100.0] * 40 + [140.0] * 40,
            "low": [100.0] * 40 + [60.0] * 40,
            "close": [100.0] * 80,
        }
    )
    vs_sw = compute_vol_and_empirical_dist(huge_swing)
    res_sw = simulate_double_barrier_ev(
        spot=100.0, k_long=100.0, k_short=105.0, dte=35, roll_dte=14,
        exec_debit=2.10, gtc_tp_sh=3.25, gtc_sl_sh=1.26,
        iv_long=0.25, iv_short=0.25, r=0.042, q=0.0,
        vol_stats=vs_sw, direction="BULL", rt_comm=2.60, exit_slip_sh=0.02, drift_neutral=False, use_option_sl=True,
    )
    assert res_sw["sl_rate"] > 0 and res_sw["ev_1c"] < 0, f"SL-before-TP ordering failed: {res_sw}"
    res_nosl = simulate_double_barrier_ev(
        spot=100.0, k_long=100.0, k_short=105.0, dte=35, roll_dte=14,
        exec_debit=2.10, gtc_tp_sh=3.46, gtc_sl_sh=1.26,
        iv_long=0.25, iv_short=0.25, r=0.042, q=0.0,
        vol_stats=vs_sw, direction="BULL", rt_comm=2.60, exit_slip_sh=0.02, drift_neutral=False, use_option_sl=False,
    )
    assert res_nosl["sl_rate"] == 0.0, f"Defined-risk default must NOT trigger intraday option SL: {res_nosl}"

    # 3) No silent direction flip: BULL_ALPHA with empty Call chain MUST NOT flip to Bear Put!
    class _MockChain:
        def __init__(self, calls, puts):
            self.calls = calls
            self.puts = puts

    class _MockTicker:
        options = ("2027-01-15",)
        fast_info = {"lastPrice": 200.0}

        def option_chain(self, _exp):
            empty_calls = pd.DataFrame(columns=["strike", "bid", "ask", "lastPrice", "openInterest", "volume", "impliedVolatility"])
            puts = pd.DataFrame(
                [
                    {"strike": 200.0, "bid": 6.40, "ask": 6.50, "lastPrice": 6.45, "openInterest": 5000, "volume": 800, "impliedVolatility": 0.28},
                    {"strike": 195.0, "bid": 4.30, "ask": 4.40, "lastPrice": 4.35, "openInterest": 5000, "volume": 800, "impliedVolatility": 0.29},
                ]
            )
            return _MockChain(empty_calls, puts)

    sc_bull = {
        "name": "Test Bull", "sector": "Technology", "is_etf": False, "close": 200.0, "ma50": 196.0,
        "pct_above_ma50": 2.04, "bull_passed": True, "bear_passed": False, "inst_action": "BULL_ALPHA",
        "alpha_percentile": 92.0, "mf_score": 0.8, "rsi14": 54.0, "passed": True,
    }
    with patch("yfinance.Ticker", return_value=_MockTicker()):
        out_opt = scan_symbol_options(
            "TESTB", sc_bull, {}, {"dividend_yield": 0.5}, vol_stats,
            pd.Timestamp("2026-12-18").to_pydatetime(), "NEUTRAL_CHOP",
            load_settings()["options"],
        )
    assert out_opt["status"] == "no_aligned_bull_spread", f"Silent direction flip detected: {out_opt}"

    # Verify exact zero day-0 residual when basis_adj applied
    val0 = _bs_vertical_np(np.array([266.54]), 270.0, 265.0, 28 / 365, 0.143, 0.158, 0.042, 0.013, "BEAR", 0.0)[0]
    val0_adj = _bs_vertical_np(np.array([266.54]), 270.0, 265.0, 28 / 365, 0.143, 0.158, 0.042, 0.013, "BEAR", 2.16 - val0)[0]
    assert abs(val0_adj - 2.16) < 1e-6
    print(f"[PASS] Double-barrier EV (IWM-like RN WR={sim_put['win_rate']}%, EV=${sim_put['ev_1c']:+.1f}), SL-before-TP & no-flip guard verified.")


def verify_pipeline_e2e_v52() -> None:
    base_settings = load_settings()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        settings = json.loads(json.dumps(base_settings))
        settings["_project_root"] = str(tmp_path)
        settings["paths"] = {
            "db_path": str(tmp_path / "data" / "quant_data.db"),
            "csv_dir": str(tmp_path / "data" / "csv"),
            "screening_dir": str(tmp_path / "data" / "screening"),
            "catalysts_dir": str(tmp_path / "data" / "catalysts"),
            "backtest_dir": str(tmp_path / "data" / "backtest"),
            "reports_dir": str(tmp_path / "reports"),
            "watchlist_csv": str(tmp_path / "config" / "watchlist.csv"),
        }

        wl_file = Path(settings["paths"]["watchlist_csv"])
        wl_file.parent.mkdir(parents=True, exist_ok=True)
        wl_file.write_text(
            "\n".join(
                [
                    "symbol,market,name,sector,futu_code,yfinance_ticker,enabled",
                    "SPY,US,SPDR S&P 500 ETF,Macro ETF,US.SPY,SPY,true",
                    "QQQ,US,Invesco QQQ,Macro ETF,US.QQQ,QQQ,true",
                    "LEAD1,US,Strong Leader 1,Technology,US.LEAD1,LEAD1,true",
                    "LEAD2,US,Strong Leader 2,Healthcare,US.LEAD2,LEAD2,true",
                    "MID1,US,Mid Asset,Financials,US.MID1,MID1,true",
                    "WEAK1,US,Weak Breakdown 1,Industrials,US.WEAK1,WEAK1,true",
                    "CAPIT,US,Capitulated Oversold,Consumer Discretionary,US.CAPIT,CAPIT,true",
                ]
            ),
            encoding="utf-8",
        )

        storage = QuantStorage(settings["paths"]["db_path"], settings["paths"]["csv_dir"])
        spy_df = _make_series(780, 500.0, 0.0005, 0.009, 60_000_000, seed=1)
        storage.upsert_ohlcv("SPY", "US", spy_df, source="test")
        storage.upsert_ohlcv("VIX", "BENCHMARK", pd.DataFrame({"trade_date": spy_df["trade_date"], "open": 17.0, "high": 18.0, "low": 16.0, "close": 17.0, "volume": 0.0, "turnover": 0.0}), source="test")

        # Build Capitulated oversold series (-18% below MA50) to verify anti-oversold guard
        capit_df = _make_series(780, 100.0, -0.0005, 0.012, 10_000_000, seed=9)
        capit_df.loc[capit_df.index[-5:], "close"] = capit_df["close"].iloc[-60:-5].mean() * 0.80
        capit_df.loc[capit_df.index[-5:], "low"] = capit_df["close"].iloc[-5:] * 0.99
        capit_df.loc[capit_df.index[-5:], "high"] = capit_df["close"].iloc[-5:] * 1.01

        rows_spec = [
            ("QQQ", _make_series(780, 420.0, 0.0007, 0.011, 45_000_000, seed=2), 200e9, 0.55),
            ("LEAD1", _make_series(780, 180.0, 0.0012, 0.012, 30_000_000, seed=3), 150e9, 0.20),
            ("LEAD2", _make_series(780, 140.0, 0.0010, 0.010, 20_000_000, seed=4), 120e9, 2.10),
            ("MID1", _make_series(780, 90.0, 0.0002, 0.011, 15_000_000, seed=5), 80e9, 1.50),
            ("WEAK1", _make_series(780, 150.0, -0.0009, 0.012, 20_000_000, seed=6), 50e9, 0.80),
            ("CAPIT", capit_df, 30e9, 0.0),
        ]
        for sym, df, mcap, div_y in rows_spec:
            storage.upsert_ohlcv(sym, "US", df, source="test")
            storage.upsert_fundamentals(
                {
                    "symbol": sym, "market": "US", "as_of_date": "2026-12-18", "currency": "USD",
                    "market_cap": mcap, "pe_ttm": 20.0, "roe": 0.22, "revenue_growth": 0.14,
                    "dividend_yield": div_y, "ex_dividend_date": "2026-12-22" if sym == "LEAD1" else None,
                    "source": "test",
                },
                export_csv=False,
            )
        storage.export_latest_fundamentals_csv()

        # 1) Screener check
        sc_res = run_screening(settings, universe_mode="watchlist", run_date="2026-12-18")
        full_df = pd.read_csv(sc_res["full_csv"]).set_index("symbol")
        assert not bool(full_df.loc["CAPIT", "bear_passed"]), "Oversold <-10.5% stock MUST NOT pass bear_passed!"

        # 2) Multi-phase 5-cohort Barbell Backtest check
        bt_res = run_batch_backtest(settings, ["SPY", "QQQ", "LEAD1", "LEAD2", "MID1", "WEAK1", "CAPIT"], run_date="2026-12-18")
        pf = bt_res["portfolio_summary"]
        assert set(pf["cohort_returns_pct"].keys()) == {"Mon", "Tue", "Wed", "Thu", "Fri"}
        assert {"slip_002", "slip_004", "slip_006", "slip_010", "close_only_004"}.issubset(pf["stress_tests"].keys())
        assert pf["stress_tests"]["slip_002"]["return_pct"] >= pf["stress_tests"]["slip_010"]["return_pct"]

        # 3) Auto-catalysts check: dividend_yield 0.20 -> "0.20%" (NOT "20.00%"!), no "2800.HK", no "賣方期權"
        cats = build_auto_catalysts(settings, run_date="2026-12-18")
        cat_txt = json.dumps(cats, ensure_ascii=False)
        assert "2800.HK" not in cat_txt
        assert "賣方期權" not in cat_txt
        lead1_cat = next((c for c in cats if c["symbol"] == "LEAD1"), None)
        assert lead1_cat and lead1_cat["dividend_amount"] == "股息率 0.20%", f"Dividend bug: {lead1_cat}"

        # 4) Strict TIER_1-only basket guard: TIER_2 aligned candidate (e.g. 5.5% spread) MUST NOT enter target_portfolio!
        opt_dir = tmp_path / "data" / "options"
        opt_dir.mkdir(parents=True, exist_ok=True)
        (opt_dir / "options_income_2026-12-18.json").write_text(
            json.dumps(
                {
                    "results": [
                        {
                            "symbol": "COST", "name": "Costco", "sector": "Consumer Staples", "tier": "TIER_2",
                            "dir_aligned": True, "quote_source": "live_nbbo", "primary_spread_pct": 5.5,
                            "earnings_before_exp": False, "primary_emp_ev_1c": 9.3, "primary_ev_1c": -0.8,
                            "primary_capital_1c": 213.0, "primary_rr_ratio": 1.34, "primary_payoff_type": "DEBIT_BULL",
                            "rec_strategy": "Bull Call Debit Spread", "primary_legs": "BUY $1060C / SELL $1065C",
                            "expiry": "2027-01-15", "dte": 28, "roll_exit_date": "2027-01-01",
                            "spot": 1041.0, "primary_long_strike": 1060.0, "primary_short_strike": 1065.0,
                            "primary_opt_type": "CALL", "primary_debit_sh": 2.12, "primary_gtc_tp_sh": 3.5,
                            "primary_gtc_sl_sh": 1.27, "primary_sl_1c": 88.0, "primary_credit_1c": 287.0, "primary_emp_touch_pop": 54.5,
                            "primary_rn_ev_1c": -10.9, "alpha_percentile": 88.1,
                        },
                        {
                            "symbol": "LEAD1", "name": "Strong Leader 1", "sector": "Technology", "tier": "TIER_1",
                            "dir_aligned": True, "quote_source": "live_nbbo", "primary_spread_pct": 3.2,
                            "earnings_before_exp": False, "primary_emp_ev_1c": 14.0, "primary_ev_1c": 8.0,
                            "primary_capital_1c": 200.0, "primary_rr_ratio": 1.50, "primary_payoff_type": "DEBIT_BULL",
                            "rec_strategy": "Bull Call Debit Spread", "primary_legs": "BUY $180C / SELL $185C",
                            "expiry": "2027-01-15", "dte": 28, "roll_exit_date": "2027-01-01",
                            "spot": 180.0, "primary_long_strike": 180.0, "primary_short_strike": 185.0,
                            "primary_opt_type": "CALL", "primary_debit_sh": 2.00, "primary_gtc_tp_sh": 3.30,
                            "primary_gtc_sl_sh": 1.20, "primary_sl_1c": 80.0, "primary_credit_1c": 300.0, "primary_emp_touch_pop": 58.0,
                            "primary_rn_ev_1c": 2.0, "alpha_percentile": 91.0,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        t1_port = build_live_barbell_portfolio(storage, settings, "2026-12-18")
        picked_syms = [a["symbol"] for a in t1_port["allocations"]]
        assert picked_syms == ["LEAD1"], f"Expected strictly TIER_1 ['LEAD1'], got {picked_syms}"

        # 5) Dashboard build check: no stale hardcoded "220 筆" / "9792" strings + integrated charts
        html_path = export_dashboard(settings, run_date="2026-12-18")
        html_txt = html_path.read_text(encoding="utf-8")
        assert "v5.2" in html_txt
        assert "220 筆雙向價差勝率" not in html_txt
        assert "9792" not in html_txt
        assert "quantpulse_positions_" in html_txt
        assert "tab-chart" in html_txt
        latest_json = json.loads((Path(settings["paths"]["reports_dir"]) / "dashboard_data_latest.json").read_text(encoding="utf-8"))
        assert "LEAD1" in latest_json.get("charts", {}), "Integrated charts payload missing LEAD1"
        print(f"[PASS] Full v5.2 E2E (Screener, 5-Cohort Backtest, Catalysts, Dashboard + Charts) verified.")


def verify_charts_module_fixes() -> None:
    # 1) Log-space channel handles 10x parabolic growth cleanly without negative lower rail
    exp_candles = [
        {"time": f"2026-01-{i+1:02d}", "open": 10.0 * (1.06 ** i), "high": 10.3 * (1.06 ** i), "low": 9.8 * (1.06 ** i), "close": 10.1 * (1.06 ** i), "volume": 1_000_000}
        for i in range(40)
    ]
    ch_log = compute_channel_lines(exp_candles, use_log=True)
    assert ch_log["available"] and ch_log["scale_used"] == "log"
    assert ch_log["lower"]["start"] > 0 and ch_log["r_squared"] > 0.98, ch_log
    ind = analyze_candles(exp_candles, interval="1d", fib_scale="log")
    assert ind["channel"]["scale_used"] == "log" and ind["fibonacci"]["scale_used"] == "log"

    # 2) TWSE short ratio sanity guard rejects >100% partial-volume distortion
    with patch("src.charts.short_selling._load_twse_table", return_value={"date": "2026-12-18", "rows": {"2330": {"name": "TSMC", "margin_short_sell": 5000, "margin_short_balance": 20000, "sbl_short_sell": 5000, "sbl_short_balance": 30000}}}):
        tw_bad = _get_tw_short_data("2330.TW", day_volume=500)
        assert tw_bad["short_ratio_pct"] is None, f"Expected >100% TWSE ratio to be guarded as None, got {tw_bad}"

    # 3) FINRA daily short volume >=55% alone MUST NOT trigger bearish squeeze alert when float short % is low
    with (
        patch("src.charts.short_selling._load_finra_recent", return_value={"dates": ["2026-12-18"], "by_symbol": {"AAPL": [{"date": "2026-12-18", "short_volume": 600, "total_volume": 1000, "short_ratio_pct": 60.0}]}}),
        patch("src.charts.short_selling._get_yahoo_short_interest", return_value={"shares_short": 100, "short_pct_of_float": 0.8}),
    ):
        us_mm = _get_us_short_data("AAPL")
        assert us_mm["pressure_bias"] != "bearish", f"FINRA market-maker ratio wrongly flagged bearish: {us_mm}"
    print("[PASS] Charts module fixes (log channel, TWSE >100% guard, FINRA wording) verified.")


if __name__ == "__main__":
    verify_resilience_utilities()
    verify_workflow_syntax()
    verify_macro_regime_vix_deescalation()
    verify_double_barrier_and_no_flip()
    verify_pipeline_e2e_v52()
    verify_charts_module_fixes()
    print("ALL V5.2 VERIFICATION CHECKS PASSED.")
