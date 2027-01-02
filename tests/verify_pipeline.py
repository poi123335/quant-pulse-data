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

from src.backtest.engine import (
    _construct_synthetic_debit_ticket,
    _prepare_barbell_universe,
    build_live_barbell_portfolio,
    build_live_stock_sleeve,
    run_batch_backtest,
    run_walkforward_barbell_backtest,
)
from src.charts.analytics import analyze_candles, compute_channel_lines
from src.charts.short_selling import _get_tw_short_data, _get_us_short_data
from src.collectors.auto_catalysts import build_auto_catalysts
from src.config_loader import load_settings
from src.dashboard.build_dashboard import export_dashboard
from src.options.premium_scanner import (
    _bs_vertical_np,
    _passes_tier1_liquidity,
    _pick_expiry,
    bs_greeks,
    compute_vol_and_empirical_dist,
    scan_symbol_options,
    simulate_double_barrier_ev,
)
from src.regime.macro_regime import compute_historical_regime_series
from src.screener.trend_screener import run_screening
from src.storage.db import QuantStorage
from src.utils.market_calendar import check_monotonic_freshness, is_nyse_trading_day, nyse_holidays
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
        assert "v6.0" in html_txt
        assert "220 筆雙向價差勝率" not in html_txt
        assert "$9,792" not in html_txt and "9,792" not in html_txt
        assert "tab-history" in html_txt
        assert "histStatsGrid" in html_txt
        assert "structComparePanel" in html_txt
        assert "allocModeBar" in html_txt
        assert "riskHealthBar" in html_txt
        assert "copyOrderTicket" in html_txt
        assert "eqCurveSwitch" in html_txt
        assert "quantpulse_v5_stock_positions" in html_txt
        assert "stockPicksGrid" in html_txt
        assert "trackAllStockBtn" in html_txt
        assert "syncTrackedPositions" in html_txt
        assert "bsVerticalJs" in html_txt
        assert "ed-pos-btn" in html_txt
        assert "macroRateBanner" in html_txt
        assert "quantpulse_dual_positions_" in html_txt
        assert "tab-chart" in html_txt
        latest_json = json.loads((Path(settings["paths"]["reports_dir"]) / "dashboard_data_latest.json").read_text(encoding="utf-8"))
        assert "LEAD1" in latest_json.get("charts", {}), "Integrated charts payload missing LEAD1"
        assert latest_json.get("series") == {}, "v6.0 slimmed payload must omit redundant series dict"
        assert "mode_curves" in latest_json.get("portfolio_bt", {}), "v6.0 portfolio_bt missing mode_curves"
        assert all("bcs" not in o and "bps" not in o for o in latest_json.get("options", [])), "v6.0 options payload leaked nested bcs/bps"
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


def verify_10y_upgrade_guards() -> None:
    # (a) premium_scanner slices empirical arrays to <= 756 bars even when DB holds 2,800 bars
    df_2800 = _make_series(2800, 100.0, 0.0004, 0.012, 20_000_000, seed=77, end_date="2026-12-29")
    vs_default = compute_vol_and_empirical_dist(df_2800)
    assert len(vs_default["close_arr"]) == 756, f"Expected <=756 bars, got {len(vs_default['close_arr'])}"
    assert len(vs_default["high_arr"]) == 756 and len(vs_default["low_arr"]) == 756
    vs_custom = compute_vol_and_empirical_dist(df_2800, max_bars=500)
    assert len(vs_custom["close_arr"]) == 500

    # (b) macro_regime percentage slope200 is strictly scale-invariant ($180 vs $730 SPY)
    spy_730 = _make_series(400, 730.0, 0.0002, 0.012, 50_000_000, seed=88, end_date="2026-12-29")
    spy_180 = spy_730.copy()
    scale = 180.0 / 730.0
    for col in ("open", "high", "low", "close"):
        spy_180[col] = spy_730[col] * scale
    vix_s = pd.DataFrame(
        {
            "trade_date": spy_730["trade_date"],
            "open": 18.0, "high": 19.0, "low": 17.0, "close": 18.0,
            "volume": 0.0, "turnover": 0.0,
        }
    )
    reg_730 = compute_historical_regime_series(spy_730, vix_s)["regime"].tolist()
    reg_180 = compute_historical_regime_series(spy_180, vix_s)["regime"].tolist()
    assert reg_730 == reg_180, "macro_regime is NOT scale-invariant across $180 vs $730 SPY!"

    # (c) Split-adjusted low-price (<$50) ticket construction works cleanly (e.g. 2016 NVDA at $3.50)
    low_px_ticket = _construct_synthetic_debit_ticket(
        "NVDA", "Semiconductors", spot=3.50, yz_vol=0.32, direction="BULL", max_debit_usd=240.0
    )
    assert low_px_ticket is not None and low_px_ticket["px_scale"] > 20.0, f"Low-price ticket failed: {low_px_ticket}"

    # (d) Engine dynamic ^IRX vs static 4.2%, late-IPO zero-perturbation, and 10Y portfolio_bt contract
    base_settings = load_settings()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        settings = json.loads(json.dumps(base_settings))
        settings["_project_root"] = str(tmp_path)
        settings["backtest"]["lookback_trading_days"] = 2520
        settings["backtest"]["risk_free_rate_annual"] = 0.042
        settings["paths"]["db_path"] = str(tmp_path / "data" / "quant_data.db")
        settings["paths"]["csv_dir"] = str(tmp_path / "data" / "csv")

        storage = QuantStorage(settings["paths"]["db_path"], settings["paths"]["csv_dir"])
        n_full = 2800
        spy_full = _make_series(n_full, 200.0, 0.00045, 0.010, 60_000_000, seed=201, end_date="2026-12-29")
        storage.upsert_ohlcv("SPY", "US", spy_full, source="test")
        storage.upsert_ohlcv(
            "VIX", "BENCHMARK",
            pd.DataFrame({"trade_date": spy_full["trade_date"], "open": 17.0, "high": 18.0, "low": 16.0, "close": 17.0, "volume": 0.0, "turnover": 0.0}),
            source="test",
        )
        full_specs = [
            ("SPY", None),
            ("QQQ", _make_series(n_full, 120.0, 0.0006, 0.012, 45_000_000, seed=202, end_date="2026-12-29")),
            ("LEAD1", _make_series(n_full, 100.0, 0.0009, 0.013, 30_000_000, seed=203, end_date="2026-12-29")),
            ("LEAD2", _make_series(n_full, 80.0, 0.0007, 0.011, 25_000_000, seed=204, end_date="2026-12-29")),
            ("MID1", _make_series(n_full, 70.0, 0.0002, 0.011, 20_000_000, seed=205, end_date="2026-12-29")),
            ("WEAK1", _make_series(n_full, 150.0, -0.0004, 0.013, 20_000_000, seed=206, end_date="2026-12-29")),
        ]
        for sym, df_s in full_specs:
            if df_s is not None:
                storage.upsert_ohlcv(sym, "US", df_s, source="test")

        wl_base = [{"symbol": s, "sector": "Technology" if s != "SPY" else "Macro ETF"} for s, _ in full_specs]
        uni_base = _prepare_barbell_universe(storage, wl_base, settings)
        assert uni_base is not None

        # Add 3 late-IPO symbols (1,200 bars only -> NaN for first 1,600 bars!)
        late_syms = ["LATE1", "LATE2", "LATE3"]
        for k, lsym in enumerate(late_syms):
            storage.upsert_ohlcv(
                lsym, "US",
                _make_series(1200, 40.0, 0.0008, 0.015, 15_000_000, seed=210 + k, end_date="2026-12-29"),
                source="test",
            )
        wl_with_late = wl_base + [{"symbol": s, "sector": "Financials"} for s in late_syms]
        uni_late = _prepare_barbell_universe(storage, wl_with_late, settings)
        assert uni_late is not None

        # Pre-IPO (idx=500) and partial-IPO (ipo_idx + 150 < 252 bars): ZERO perturbation on full-history signals!
        ipo_idx = n_full - 1200
        for check_idx in (500, ipo_idx + 150):
            b0, s0, _ = uni_base["daily_signals"][check_idx]
            b1, s1, _ = uni_late["daily_signals"][check_idx]
            assert b0 == b1 and s0 == s1, f"Late-IPO perturbed full-history signals at idx={check_idx}: {b0} vs {b1}"
            assert all(sym not in late_syms for _, sym in b1 + s1), f"Late-IPO entered early at idx={check_idx}!"

        # Static fallback backtest (no IRX in DB yet)
        bt_static = run_walkforward_barbell_backtest(storage, wl_with_late, settings)
        assert bt_static["rf_rate_source"] == "static_fallback"
        assert bt_static["avg_rf_rate_pct"] == 4.2

        # Now insert low-rate ^IRX (0.10% -> 0.10 in Yahoo percentage points) and verify dynamic rate takes effect!
        irx_df = pd.DataFrame(
            {
                "trade_date": spy_full["trade_date"],
                "open": 0.10, "high": 0.12, "low": 0.05, "close": 0.10,
                "volume": 0.0, "turnover": 0.0,
            }
        )
        storage.upsert_ohlcv("IRX", "BENCHMARK", irx_df, source="test")
        bt_irx = run_walkforward_barbell_backtest(storage, wl_with_late, settings)
        assert bt_irx["rf_rate_source"] == "^IRX_dynamic"
        assert bt_irx["avg_rf_rate_pct"] == 0.1
        assert bt_irx["avg_cash_interest_usd"] < bt_static["avg_cash_interest_usd"] * 0.25, (
            f"Dynamic IRX cash interest did not drop: {bt_irx['avg_cash_interest_usd']} vs {bt_static['avg_cash_interest_usd']}"
        )

        # Verify all new 10Y portfolio_bt shared-contract keys & strict JSON finite values
        assert bt_irx["lookback_years"] >= 9.5
        assert isinstance(bt_irx["survivorship_note_zh"], str) and len(bt_irx["survivorship_note_zh"]) > 10
        assert len(bt_irx["annual_returns"]) >= 9
        for row in bt_irx["annual_returns"]:
            assert {"year", "port_pct", "spy_pct", "excess_pct", "port_dd_pct", "spy_dd_pct"}.issubset(row.keys())
        crisis_labels = {c["label"] for c in bt_irx["crisis_stress"]}
        assert crisis_labels == {"2018 Q4", "2020 COVID", "2022 Bear"}, f"Missing crisis episodes: {crisis_labels}"
        assert 200 <= len(bt_irx["curve"]) <= 280, f"Unexpected curve len: {len(bt_irx['curve'])}"
        json.dumps(bt_irx, allow_nan=False)

    print(
        f"[PASS] 10Y upgrade guards verified (scanner<=756, scale-invariant regime, "
        f"late-IPO 0-perturbation, IRX dynamic cash ${bt_irx['avg_cash_interest_usd']:.0f} vs static ${bt_static['avg_cash_interest_usd']:.0f}, "
        f"{len(bt_irx['annual_returns'])} annual rows, {len(bt_irx['crisis_stress'])} crises, {len(bt_irx['curve'])} curve pts)."
    )


def verify_p0_market_calendar_and_tier1_unlock() -> None:
    from datetime import date, datetime, timedelta

    # (a) NYSE Holiday Calendar & Monotonic Freshness Guard (P0 #1)
    assert not is_nyse_trading_day(date(2026, 12, 25)), "2026-12-25 Christmas must be a holiday!"
    assert not is_nyse_trading_day(date(2026, 4, 3)), "2026-04-03 Good Friday must be a holiday!"
    assert is_nyse_trading_day(date(2026, 12, 29)), "2026-12-29 Tuesday must be a trading day!"
    assert date(2026, 12, 25) in nyse_holidays(2026) and date(2026, 4, 3) in nyse_holidays(2026)

    old_dec29 = {"run_date": "2026-12-29", "macro_regime": {"as_of_date": "2026-12-29"}, "options": [{"symbol": "SPY"}]}
    new_dec28 = {"run_date": "2026-12-29", "macro_regime": {"as_of_date": "2026-12-28"}, "options": [{"symbol": "SPY"}]}
    new_dec29_empty = {"run_date": "2026-12-29", "macro_regime": {"as_of_date": "2026-12-29"}, "options": []}
    new_dec30 = {"run_date": "2026-12-30", "macro_regime": {"as_of_date": "2026-12-30"}, "options": [{"symbol": "SPY"}]}

    ok_rev, msg_rev = check_monotonic_freshness(old_dec29, new_dec28)
    assert not ok_rev and "stale_t_minus_1_reversion" in msg_rev, f"T-1 reversion not blocked: {(ok_rev, msg_rev)}"
    ok_emp, msg_emp = check_monotonic_freshness(old_dec29, new_dec29_empty)
    assert not ok_emp and "empty_options_overwrite_blocked" in msg_emp, f"Empty options overwrite not blocked: {(ok_emp, msg_emp)}"
    ok_fwd, _ = check_monotonic_freshness(old_dec29, new_dec30)
    assert ok_fwd, "Forward date update unexpectedly blocked!"

    # (b) 21-56 DTE window mathematically guarantees a 3rd-Friday monthly exists on EVERY day of the year!
    third_fridays = []
    for yr in (2026, 2027):
        for mo in range(1, 13):
            for day in range(15, 22):
                d = date(yr, mo, day)
                if d.weekday() == 4:
                    third_fridays.append(d.isoformat())
    exps_tuple = tuple(third_fridays)
    for offset in range(365):
        day_dt = datetime(2026, 1, 1) + timedelta(days=offset)
        picked = _pick_expiry(exps_tuple, day_dt, min_dte=21, max_dte=56, ideal_dte=38)
        assert picked is not None and 21 <= picked[1] <= 56, f"3rd-Friday gap on {day_dt.date()}: {picked}"

    # (c) Pre-earnings expiry selection avoids crossing earnings when a clean >=18 DTE expiry exists
    cand_exps = ("2027-01-15", "2027-01-22", "2027-01-29", "2027-02-19")
    picked_pre = _pick_expiry(
        cand_exps, datetime(2026, 12, 29),
        min_dte=21, max_dte=56, ideal_dte=38,
        earnings_date="2027-01-29", pre_earnings_min_dte=18, pre_earnings_buffer_days=2,
    )
    assert picked_pre == ("2027-01-22", 24), f"Expected pre-earnings 2027-01-22 (24d), got {picked_pre}"

    # (d) Strict v5.5 Tier-1 liquidity: <=6.0% live NBBO only (rejects 6.5%/8.5%/12%/fallback!)
    opt_cfg = load_settings()["options"]
    assert _passes_tier1_liquidity("live_nbbo", 5.8, 0.10, opt_cfg) is True
    assert _passes_tier1_liquidity("live_nbbo", 6.5, 0.05, opt_cfg) is False
    assert _passes_tier1_liquidity("live_nbbo", 8.5, 0.05, opt_cfg) is False
    assert _passes_tier1_liquidity("live_nbbo", 12.0, 0.05, opt_cfg) is False
    assert _passes_tier1_liquidity("live_nbbo", 8.5, 0.20, opt_cfg) is False
    assert _passes_tier1_liquidity("last_fallback", 3.0, 0.05, opt_cfg) is False

    # (e) Trend-conditioned Bear Put EV: strong 2.5Y bull + 0.5Y bear regime -> unconditional Bear Put EV < 0,
    #     but downtrend-conditioned (close < MA50) Bear Put EV > 0!
    n_bull, n_bear = 580, 176
    dates = pd.bdate_range(end="2026-12-29", periods=n_bull + n_bear)
    bull_r = np.full(n_bull, 0.0018)
    bear_r = np.full(n_bear, -0.0032)
    closes = 100.0 * np.cumprod(1.0 + np.concatenate([bull_r, bear_r]))
    regime_df = pd.DataFrame(
        {
            "trade_date": dates.strftime("%Y-%m-%d"),
            "open": closes,
            "high": closes * 1.004,
            "low": closes * 0.996,
            "close": closes,
            "volume": 5_000_000.0,
            "turnover": closes * 5_000_000.0,
        }
    )
    vs_reg = compute_vol_and_empirical_dist(regime_df, max_bars=756)
    bear_mask = np.isfinite(vs_reg["ma50_arr"]) & (vs_reg["close_arr"] < vs_reg["ma50_arr"])
    sim_uncond = simulate_double_barrier_ev(
        spot=100.0, k_long=100.0, k_short=95.0, dte=38, roll_dte=14,
        exec_debit=2.10, gtc_tp_sh=3.46, gtc_sl_sh=1.26,
        iv_long=0.25, iv_short=0.25, r=0.042, q=0.0,
        vol_stats=vs_reg, direction="BEAR", rt_comm=2.60, exit_slip_sh=0.02,
        drift_neutral=False, use_option_sl=False,
    )
    sim_cond = simulate_double_barrier_ev(
        spot=100.0, k_long=100.0, k_short=95.0, dte=38, roll_dte=14,
        exec_debit=2.10, gtc_tp_sh=3.46, gtc_sl_sh=1.26,
        iv_long=0.25, iv_short=0.25, r=0.042, q=0.0,
        vol_stats=vs_reg, direction="BEAR", rt_comm=2.60, exit_slip_sh=0.02,
        drift_neutral=False, use_option_sl=False, start_mask=bear_mask,
    )
    assert sim_uncond["ev_1c"] < 0 and sim_cond["ev_1c"] > 0, (
        f"Conditional Bear Put EV guard failed: uncond={sim_uncond}, cond={sim_cond}"
    )

    print(
        f"[PASS] P0 market_calendar & TIER_1 unlock guards verified "
        f"(holidays/monotonic OK, 365/365d 3rd-Fri coverage, pre-earnings 2027-01-22, "
        f"hybrid NBBO spread OK, Bear Put uncond EV=${sim_uncond['ev_1c']:+.1f} -> cond EV=${sim_cond['ev_1c']:+.1f})."
    )


def verify_v54_hd_sl_fomc_history() -> None:
    from src.regime.macro_regime import evaluate_rate_environment
    from src.utils.history_tracker import compute_structural_stock_sl, update_recommendation_history

    # 1) FOMC countdown & RATE_SHOCK_UP detection (+12bps 1d / +34bps 15d)
    tnx_vals = [4.84] * 15 + [5.06, 5.18]
    tnx_df = pd.DataFrame({"trade_date": pd.bdate_range(end="2026-12-31", periods=len(tnx_vals)).strftime("%Y-%m-%d"), "close": tnx_vals})
    irx_df = pd.DataFrame({"trade_date": pd.bdate_range(end="2026-12-31", periods=5).strftime("%Y-%m-%d"), "close": [4.30] * 5})
    rate = evaluate_rate_environment(tnx_df, irx_df, as_of_date="2026-12-31")
    assert rate["rate_regime"] == "RATE_SHOCK_UP", rate
    assert rate["next_fomc_date"] == "2027-01-27" and rate["days_to_fomc"] == 27, rate
    assert rate["tnx_1d_chg_bps"] == 12.0, rate

    # 2) Structural stock SL computation
    assert compute_structural_stock_sl(330.36, 337.88, 324.0, 321.90, is_bull=True) == 324.0
    assert compute_structural_stock_sl(31.75, 36.0, 40.0, 34.0, is_bull=False) == 34.0

    # 3) Recommendation history persistence + mark-to-market SL_BROKEN
    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        opts = [{
            "symbol": "HD", "name": "Home Depot", "sector": "Consumer Discretionary", "tier": "TIER_1",
            "dir_aligned": True, "primary_payoff_type": "DEBIT_BULL", "rec_strategy": "Bull Call Debit Spread",
            "primary_legs": "BUY $335C / SELL $340C (2027-01-15) @ $2.23dr", "expiry": "2027-01-15", "dte": 28,
            "roll_exit_date": "2027-01-01", "primary_short_strike": 340.0, "primary_long_strike": 335.0,
            "spot": 330.36, "primary_debit_sh": 2.23, "primary_capital_1c": 223.0, "primary_credit_1c": 277.0,
            "primary_rr_ratio": 1.24, "primary_gtc_tp_sh": 3.68, "primary_gtc_sl_sh": 1.34,
            "primary_ev_1c": 5.0, "primary_rn_ev_1c": 1.0, "primary_emp_ev_1c": 9.0, "primary_emp_touch_pop": 55.0,
            "primary_spread_pct": 4.2, "quote_source": "live_nbbo",
        }]
        rows_entry = [{"s": "HD", "n": "Home Depot", "sec": "Consumer Discretionary", "c": 330.36, "m50": 337.88, "m200": 324.0, "sl": 321.90}]
        update_recommendation_history(tp, "2026-12-18", opts, rows_entry, {"allocations": [{"symbol": "HD"}]}, rate, app_version="v5.4", git_commit="abc1234")
        # Mark-to-market on 2026-12-31 with HD dropping to $318.32 (< $324.00 SL)
        rows_later = [{"s": "HD", "n": "Home Depot", "sec": "Consumer Discretionary", "c": 318.32, "m50": 338.0, "m200": 324.0, "sl": 321.90}]
        after = update_recommendation_history(tp, "2026-12-31", [], rows_later, {"allocations": []}, rate, app_version="v5.4", git_commit="abc1234")
        assert len(after) == 1 and after[0]["status"] == "SL_BROKEN" and after[0]["git_commit"] == "abc1234" and after[0]["rate_sensitive"] is True, after
    print("[PASS] v5.4 FOMC rate-shock radar, structural stock SL & History tracker verified.")


def verify_v55_tightening_and_rate_guard() -> None:
    base_opt_cfg = load_settings()["options"]
    assert float(base_opt_cfg["tier1_max_spread_pct"]) == 6.0
    assert float(base_opt_cfg["tier1_hard_spread_pct"]) == 6.0
    assert float(base_opt_cfg["min_ev_tier1_usd"]) == 0.0

    # 1) Basket rejects spread > 6.0%, EV < 0, and rate_shock_blocked!
    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        s = json.loads(json.dumps(load_settings()))
        s["_project_root"] = str(tp)
        s["paths"]["db_path"] = str(tp / "data" / "quant_data.db")
        s["paths"]["csv_dir"] = str(tp / "data" / "csv")
        st = QuantStorage(s["paths"]["db_path"], s["paths"]["csv_dir"])
        spy = _make_series(260, 500.0, 0.0005, 0.01, 50_000_000, seed=55)
        st.upsert_ohlcv("SPY", "US", spy, source="test")
        opt_dir = tp / "data" / "options"
        opt_dir.mkdir(parents=True, exist_ok=True)
        base_rec = {
            "name": "Test", "sector": "Financials", "tier": "TIER_1", "dir_aligned": True,
            "quote_source": "live_nbbo", "earnings_before_exp": False,
            "primary_capital_1c": 195.0, "primary_rr_ratio": 1.45,
            "primary_payoff_type": "DEBIT_BULL", "rec_strategy": "Bull Call Debit Spread",
            "primary_legs": "BUY $100C / SELL $105C", "expiry": "2027-02-19", "dte": 49,
            "roll_exit_date": "2027-02-05", "spot": 100.0, "primary_long_strike": 100.0,
            "primary_short_strike": 105.0, "primary_opt_type": "CALL", "primary_debit_sh": 1.94,
            "primary_gtc_tp_sh": 3.20, "primary_gtc_sl_sh": 1.16, "primary_sl_1c": 80.0,
            "primary_credit_1c": 305.0, "primary_emp_touch_pop": 55.0, "alpha_percentile": 85.0,
            "primary_rn_ev_1c": -2.0, "primary_cond_emp_ev_1c": 8.0, "primary_emp_ev_1c": 6.0,
            "primary_ev_1c": 3.0, "primary_spread_pct": 4.5, "primary_max_leg_spread_sh": 0.05,
            "rate_shock_blocked": False,
        }
        (opt_dir / "options_income_2026-12-31.json").write_text(
            json.dumps({
                "results": [
                    {**base_rec, "symbol": "GOOD1"},
                    {**base_rec, "symbol": "WIDE1", "primary_spread_pct": 8.7},
                    {**base_rec, "symbol": "NEGEV", "primary_ev_1c": -2.7},
                    {**base_rec, "symbol": "RBLK1", "rate_shock_blocked": True},
                ]
            }),
            encoding="utf-8",
        )
        port = build_live_barbell_portfolio(st, s, "2026-12-31")
        got = [a["symbol"] for a in port["allocations"]]
        assert got == ["GOOD1"], f"v5.5 basket leaked invalid TIER_1 picks: {got}"

    # 2) Scanner blocks HD Bull Call during RATE_SHOCK_UP (demotes to TIER_3 with rate_shock_blocked=True)
    class _MockCh:
        def __init__(self, calls, puts):
            self.calls = calls
            self.puts = puts

    class _MockHD:
        options = ("2027-02-19",)
        fast_info = {"lastPrice": 330.0}

        def option_chain(self, _e):
            g1 = bs_greeks(330.0, 330.0, 50.0 / 365.0, 0.24, r=0.042, q=0.024, opt_type="call")["theo"]
            g2 = bs_greeks(330.0, 335.0, 50.0 / 365.0, 0.24, r=0.042, q=0.024, opt_type="call")["theo"]
            # Make debit slightly cheaper (~$2.10) to cleanly satisfy R:R >= 1.20x & live NBBO <= 6.0%
            p1 = round(g1, 2)
            p2 = round(g1 - 2.10, 2)
            calls = pd.DataFrame([
                {"strike": 330.0, "bid": round(p1 - 0.10, 2), "ask": round(p1 + 0.10, 2), "lastPrice": p1, "openInterest": 5000, "volume": 500, "impliedVolatility": 0.24},
                {"strike": 335.0, "bid": round(p2 - 0.10, 2), "ask": round(p2 + 0.10, 2), "lastPrice": p2, "openInterest": 5000, "volume": 500, "impliedVolatility": 0.24},
            ])
            # Ensure strike 335 sits within 72%-138% BS theo check (print exact g2 fallback via wider 337.5 or shift 335 price)
            if abs((p1 - p2) - (g1 - g2)) / max(0.1, g1 - g2) > 0.20:
                p2 = round(g2, 2)
                calls = pd.DataFrame([
                    {"strike": 330.0, "bid": round(p1 - 0.08, 2), "ask": round(p1 + 0.08, 2), "lastPrice": p1, "openInterest": 5000, "volume": 500, "impliedVolatility": 0.24},
                    {"strike": 335.0, "bid": round(p2 - 0.08, 2), "ask": round(p2 + 0.08, 2), "lastPrice": p2, "openInterest": 5000, "volume": 500, "impliedVolatility": 0.24},
                ])
            return _MockCh(calls, pd.DataFrame(columns=calls.columns))

    vs = compute_vol_and_empirical_dist(_make_series(500, 310.0, 0.0005, 0.012, 5_000_000, seed=123, end_date="2026-12-31"))
    sc_hd = {
        "name": "Home Depot", "sector": "Consumer Discretionary", "is_etf": False, "close": 330.0, "ma50": 325.0,
        "pct_above_ma50": 1.5, "bull_passed": True, "bear_passed": False, "inst_action": "BULL_ALPHA",
        "alpha_percentile": 82.0, "mf_score": 0.7, "rsi14": 54.0, "passed": True,
    }
    with patch("yfinance.Ticker", return_value=_MockHD()):
        res_hd = scan_symbol_options(
            "HD", sc_hd, {}, {"dividend_yield": 2.4}, vs,
            pd.Timestamp("2026-12-31").to_pydatetime(), "NEUTRAL_CHOP",
            base_opt_cfg, rate_regime="RATE_SHOCK_UP",
        )
    assert res_hd["status"] == "ok" and res_hd["rate_shock_blocked"] is True and res_hd["tier"] == "TIER_3", res_hd
    print("[PASS] v5.5 strict <=6.0% spread, EV>=0 & RATE_SHOCK_UP HD Bull guard verified.")


def verify_dual_track_sleeve() -> None:
    from src.utils.history_tracker import compute_history_stats, merge_history_files, update_recommendation_history

    with tempfile.TemporaryDirectory() as tmp:
        tp = Path(tmp)
        s = json.loads(json.dumps(load_settings()))
        s["_project_root"] = str(tp)
        s["paths"]["db_path"] = str(tp / "data" / "quant_data.db")
        s["paths"]["csv_dir"] = str(tp / "data" / "csv")
        s["paths"]["screening_dir"] = str(tp / "data" / "screening")
        st = QuantStorage(s["paths"]["db_path"], s["paths"]["csv_dir"])
        # 1) Start in clear RISK_ON (uptrend SPY + VIX=13.5 + 100% breadth >= MA200) -> regime_scale = 1.0 (max 6 slots)
        spy = _make_series(260, 500.0, 0.0012, 0.007, 50_000_000, seed=11, end_date="2026-12-31")
        st.upsert_ohlcv("SPY", "US", spy, source="test")
        st.upsert_ohlcv(
            "VIX", "BENCHMARK",
            pd.DataFrame({"trade_date": spy["trade_date"], "open": 13.5, "high": 14.0, "low": 13.0, "close": 13.5, "volume": 0.0, "turnover": 0.0}),
            source="test",
        )
        tnx_vals = [4.90] * 18 + [5.06, 5.18]
        st.upsert_ohlcv(
            "TNX", "BENCHMARK",
            pd.DataFrame({
                "trade_date": spy["trade_date"].tail(20).tolist(),
                "open": tnx_vals, "high": tnx_vals, "low": tnx_vals, "close": tnx_vals,
                "volume": 0.0, "turnover": 0.0,
            }),
            source="test",
        )
        sc_dir = Path(s["paths"]["screening_dir"])
        sc_dir.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([
            {"symbol": "MA", "name": "Mastercard", "sector": "Financials", "close": 670.0, "ma50": 650.0, "ma200": 560.0, "hv20": 21.0, "pct_above_ma50": 3.0, "alpha_percentile": 99.0, "rs_rating": 95, "rsi14": 58.0, "inst_action": "BULL_ALPHA", "days_to_earnings": 40, "next_earnings_date": "2027-02-09"},
            {"symbol": "V", "name": "Visa", "sector": "Financials", "close": 440.0, "ma50": 420.0, "ma200": 360.0, "hv20": 23.0, "pct_above_ma50": 4.7, "alpha_percentile": 97.0, "rs_rating": 92, "rsi14": 59.0, "inst_action": "BULL_ALPHA", "days_to_earnings": 38, "next_earnings_date": "2027-02-07"},
            {"symbol": "JPM", "name": "JPMorgan", "sector": "Financials", "close": 250.0, "ma50": 240.0, "ma200": 210.0, "hv20": 25.0, "pct_above_ma50": 4.1, "alpha_percentile": 95.0, "rs_rating": 88, "rsi14": 55.0, "inst_action": "BULL_ALPHA", "days_to_earnings": 45, "next_earnings_date": "2027-02-14"},
            {"symbol": "AMZN", "name": "Amazon", "sector": "Consumer Discretionary", "close": 269.0, "ma50": 258.0, "ma200": 252.0, "hv20": 28.0, "pct_above_ma50": 4.2, "alpha_percentile": 94.0, "rs_rating": 72, "rsi14": 56.0, "inst_action": "BULL_ALPHA", "days_to_earnings": 35, "next_earnings_date": "2027-02-04"},
            {"symbol": "KO", "name": "Coca-Cola", "sector": "Consumer Staples", "close": 94.0, "ma50": 95.0, "ma200": 85.0, "hv20": 14.0, "pct_above_ma50": -1.0, "alpha_percentile": 93.0, "rs_rating": 74, "rsi14": 48.0, "inst_action": "BULL_ALPHA", "days_to_earnings": 45, "next_earnings_date": "2027-02-14"},
            {"symbol": "EARN1", "name": "PreEarn Co", "sector": "Technology", "close": 120.0, "ma50": 115.0, "ma200": 100.0, "hv20": 38.0, "pct_above_ma50": 4.3, "alpha_percentile": 98.0, "rs_rating": 90, "rsi14": 57.0, "inst_action": "BULL_ALPHA", "days_to_earnings": 12, "next_earnings_date": "2027-01-12"},
        ]).to_csv(sc_dir / "screening_full_2026-12-31.csv", index=False)

        sleeve = build_live_stock_sleeve(st, s, "2026-12-31")
        assert sleeve["us_regime"] == "RISK_ON" and sleeve["regime_scale"] == 1.0, sleeve
        syms = [a["symbol"] for a in sleeve["allocations"]]
        assert "AMZN" in sleeve["blocked_rate_shock"] and "AMZN" not in syms, sleeve
        assert "JPM" not in syms, f"Sector cap=2 violated: {syms}"
        # Clean leaders MA, V, KO come BEFORE pre-earnings fallback EARN1, and EARN1 gets pre_earnings_exit_date = 2027-01-10!
        assert syms == ["MA", "V", "KO", "EARN1"], syms
        earn_rec = next(a for a in sleeve["allocations"] if a["symbol"] == "EARN1")
        ko_rec = next(a for a in sleeve["allocations"] if a["symbol"] == "KO")
        assert earn_rec["earnings_in_window"] is True and earn_rec["pre_earnings_exit_date"] == "2027-01-10", earn_rec
        # v6.0 Inverse-Volatility Risk Parity: low-vol KO (14%) must receive larger weight than high-vol EARN1 (38%), summing to 100%!
        assert ko_rec["weight_in_sleeve_pct"] > earn_rec["weight_in_sleeve_pct"], (ko_rec, earn_rec)
        assert abs(sum(a["weight_in_sleeve_pct"] for a in sleeve["allocations"]) - 100.0) < 0.05, sleeve["allocations"]
        assert all(-14.1 <= a["sl_pct"] <= -3.4 for a in sleeve["allocations"]), sleeve["allocations"]

        # 2) NEUTRAL_CHOP (VIX=23.5 > 22.0) -> auto scales stock sleeve to 0.55x (27.5% dual pct, max 3 clean slots, EARN1 skipped)!
        st.upsert_ohlcv(
            "VIX", "BENCHMARK",
            pd.DataFrame({"trade_date": spy["trade_date"], "open": 23.5, "high": 24.0, "low": 23.0, "close": 23.5, "volume": 0.0, "turnover": 0.0}),
            source="test",
        )
        sleeve_nc = build_live_stock_sleeve(st, s, "2026-12-31")
        assert sleeve_nc["us_regime"] == "NEUTRAL_CHOP" and sleeve_nc["regime_scale"] == 0.55, sleeve_nc
        assert sleeve_nc["effective_dual_stock_pct"] == 27.5 and [a["symbol"] for a in sleeve_nc["allocations"]] == ["MA", "V", "KO"], sleeve_nc

        # 3) RISK_OFF (VIX=32) -> auto de-risks stock sleeve to 0.25x (max 2 positions, 12.5% dual pct)!
        st.upsert_ohlcv(
            "VIX", "BENCHMARK",
            pd.DataFrame({"trade_date": spy["trade_date"], "open": 32.0, "high": 33.0, "low": 31.0, "close": 32.0, "volume": 0.0, "turnover": 0.0}),
            source="test",
        )
        sleeve_ro = build_live_stock_sleeve(st, s, "2026-12-31")
        assert sleeve_ro["us_regime"] == "RISK_OFF" and sleeve_ro["regime_scale"] == 0.25, sleeve_ro
        assert sleeve_ro["effective_dual_stock_pct"] == 12.5 and len(sleeve_ro["allocations"]) == 2, sleeve_ro
        # And EARN1 was cleanly excluded because 2 clean leaders (MA, V) already filled RISK_OFF slots!
        assert "EARN1" in sleeve_ro["blocked_earnings_window"], sleeve_ro

        # Stock sleeve history tracking, HOLD_LEADER vs ROTATE_DUE, summary_stats & conflict-free merge
        rows_d0 = [{"s": "MA", "c": 670.0}, {"s": "V", "c": 440.0}]
        update_recommendation_history(tp, "2026-12-31", [], rows_d0, {"allocations": []}, {"us_regime": "NEUTRAL_CHOP"}, app_version="v6.0", git_commit="111aaaa", stock_sleeve=sleeve_ro)
        # Fast-forward 25 days to 2027-01-25: MA stays in leader sleeve (HOLD_LEADER, +4.5%), V drops out (ROTATE_DUE, -2.3%)
        rows_d25 = [{"s": "MA", "c": 700.0}, {"s": "V", "c": 430.0}]
        next_sleeve = {"allocations": [{"symbol": "MA", "spot": 700.0, "exit_review_date": "2027-02-18", "stock_sl": 650.0, "target_usd_dual50": 1333.0, "est_shares_dual50": 1.904}]}
        hist_after = update_recommendation_history(tp, "2027-01-25", [], rows_d25, {"allocations": []}, {"us_regime": "RISK_ON"}, app_version="v6.0", git_commit="222bbbb", stock_sleeve=next_sleeve)
        ma_old = next(x for x in hist_after if x["run_date"] == "2026-12-31" and x["symbol"] == "MA")
        v_old = next(x for x in hist_after if x["run_date"] == "2026-12-31" and x["symbol"] == "V")
        assert ma_old["status"] == "HOLD_LEADER" and ma_old["dir_spot_pct"] > 4.0, ma_old
        assert v_old["status"] == "ROTATE_DUE" and v_old["dir_spot_pct"] < 0.0, v_old
        stats = compute_history_stats(hist_after, as_of_date="2027-01-25")
        assert stats["stock_count"] == 3 and abs(stats["stock_win_rate_pct"] - 50.0) < 0.2, stats

        # Conflict-free CI history merger check
        f_old, f_new, f_out = tp / "old_h.json", tp / "new_h.json", tp / "merged_h.json"
        atomic_write_json(f_old, {"app_version": "v5.6", "entries": [{"id": "A1", "run_date": "2026-12-20", "tier": "TIER_1", "dir_spot_pct": 5.0}]})
        atomic_write_json(f_new, {"app_version": "v5.6", "entries": [{"id": "A1", "run_date": "2026-12-20", "tier": "TIER_1", "dir_spot_pct": 8.0}, {"id": "B2", "run_date": "2026-12-31", "tier": "STOCK_CORE", "dir_spot_pct": 2.0}]})
        merge_history_files(f_old, f_new, f_out)
        merged_b = safe_read_json(f_out)
        assert merged_b["count"] == 2 and any(x["id"] == "A1" and x["dir_spot_pct"] == 8.0 for x in merged_b["entries"]), merged_b
    print("[PASS] v5.6 P0+P1+P2 upgrades (24d earnings guard, RISK_OFF 50% de-risk, HOLD_LEADER, history stats & CI merge) verified.")


if __name__ == "__main__":
    verify_resilience_utilities()
    verify_workflow_syntax()
    verify_macro_regime_vix_deescalation()
    verify_double_barrier_and_no_flip()
    verify_pipeline_e2e_v52()
    verify_charts_module_fixes()
    verify_10y_upgrade_guards()
    verify_p0_market_calendar_and_tier1_unlock()
    verify_v54_hd_sl_fomc_history()
    verify_v55_tightening_and_rate_guard()
    verify_dual_track_sleeve()
    print("ALL V5.6 P0+P1+P2 VERIFICATION CHECKS PASSED.")
