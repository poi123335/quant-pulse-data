"""End-to-end verification suite for the 3-stage Institutional Quant Research Pipeline."""
from __future__ import annotations

import ast
import json
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.backtest.engine import run_batch_backtest
from src.collectors.save_catalysts import save_catalysts_payload
from src.config_loader import load_settings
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
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end="2026-12-02", periods=n_days)
    returns = rng.normal(drift, vol, size=n_days)
    closes = start_price * np.cumprod(1.0 + returns)
    opens = closes * (1.0 + rng.normal(0.0, 0.003, size=n_days))
    highs = np.maximum(opens, closes) * (1.0 + rng.uniform(0.002, 0.015, size=n_days))
    lows = np.minimum(opens, closes) * (1.0 - rng.uniform(0.002, 0.015, size=n_days))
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
        # Verify no leftover temp files
        assert [f.name for f in Path(tmp).iterdir()] == ["test.json"]
        # Verify safe fallback on corrupted JSON
        bad = Path(tmp) / "corrupt.json"
        atomic_write_text(bad, "{broken json")
        assert safe_read_json(bad, default={"fallback": 1}) == {"fallback": 1}
    print("[PASS] Resilience utilities (retry, atomic write, safe JSON fallback) verified.")


def verify_workflow_syntax() -> None:
    wf_path = PROJECT_ROOT / "workflows" / "daily_research_workflow.py"
    source = wf_path.read_text(encoding="utf-8")
    compile(source, str(wf_path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    print("[PASS] Workflow script syntax (top-level await) verified.")


def verify_pipeline_e2e() -> None:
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

        watchlist_file = Path(settings["paths"]["watchlist_csv"])
        watchlist_file.parent.mkdir(parents=True, exist_ok=True)
        watchlist_file.write_text(
            "\n".join(
                [
                    "symbol,market,name,sector,futu_code,yfinance_ticker,enabled",
                    "STRONG.US,US,Strong US Leader,Tech,US.STRONG,STRONG,true",
                    "0700.HK,HK,Tencent Test,Internet,HK.00700,0700.HK,true",
                    "WEAK.US,US,Weak Downtrend,Retail,US.WEAK,WEAK,true",
                    "MICRO.US,US,Too Small Cap,Biotech,US.MICRO,MICRO,true",
                    "ILLIQ.HK,HK,Low Turnover HK,Industrial,HK.09999,9999.HK,true",
                    "FARHIGH.US,US,Far Below 52W High,Tech,US.FARHIGH,FARHIGH,true",
                ]
            ),
            encoding="utf-8",
        )

        storage = QuantStorage(settings["paths"]["db_path"], settings["paths"]["csv_dir"])

        # Seed deterministic test bars
        far_df = _make_series(320, 100.0, 0.0022, 0.010, 1_500_000, seed=11).copy()
        # Inject a spike 120 bars ago so latest close is >30% below 52W high despite intact MAs
        far_df.loc[far_df.index[-120], "high"] = float(far_df["close"].iloc[-1]) * 1.60
        datasets = [
            ("STRONG.US", "US", _make_series(320, 100.0, 0.0022, 0.012, 1_500_000, seed=11), 500e8),
            ("0700.HK", "HK", _make_series(320, 300.0, 0.0024, 0.010, 1_000_000, seed=7), 35000e8),
            ("WEAK.US", "US", _make_series(320, 150.0, -0.0020, 0.015, 1_200_000, seed=33), 400e8),
            ("MICRO.US", "US", _make_series(320, 50.0, 0.0024, 0.010, 1_000_000, seed=44), 5e8),
            ("ILLIQ.HK", "HK", _make_series(320, 20.0, 0.0024, 0.010, 50_000, seed=55), 200e8),
            ("FARHIGH.US", "US", far_df, 600e8),
        ]

        for sym, mkt, df, mcap in datasets:
            inserted = storage.upsert_ohlcv(sym, mkt, df, source="synthetic_test")
            assert inserted == 320, f"Expected 320 bars for {sym}, got {inserted}"
            storage.upsert_fundamentals(
                {
                    "symbol": sym,
                    "market": mkt,
                    "as_of_date": "2026-12-03",
                    "currency": "HKD" if mkt == "HK" else "USD",
                    "market_cap": mcap,
                    "pe_ttm": 22.5,
                    "roe": 0.21,
                    "revenue_growth": 0.18,
                    "source": "synthetic_test",
                }
            )

        # Verify HK orderbook persistence
        storage.insert_orderbook(
            {
                "symbol": "0700.HK",
                "market": "HK",
                "bids": [{"price": 450.0, "volume": 12000, "orders": 35}],
                "asks": [{"price": 450.2, "volume": 8000, "orders": 22}],
                "source": "futu_openapi_mock",
            }
        )

        # Verify Catalyst persistence
        cat_path = save_catalysts_payload(
            [
                {
                    "symbol": "STRONG.US",
                    "earnings_date": "2027-01-25",
                    "ex_dividend_date": None,
                    "major_news": ["AI accelerator demand exceeds guidance"],
                    "risk_flags": [],
                    "summary": "基本面催化劑正向，距離業績期尚餘超過一個月。",
                }
            ],
            settings,
            scan_date="2026-12-03",
        )
        assert cat_path.exists()

        # Run Stage 2 Screener
        screen_res = run_screening(settings, universe_mode="watchlist", run_date="2026-12-03")
        passed_syms = {c["symbol"] for c in screen_res["candidates"]}
        assert passed_syms == {"STRONG.US", "0700.HK"}, f"Unexpected passed symbols: {passed_syms}"
        assert Path(screen_res["candidates_csv"]).exists()
        assert Path(screen_res["full_csv"]).exists()
        full_df = pd.read_csv(screen_res["full_csv"]).set_index("symbol")
        assert "market_cap_out_of_range" in str(full_df.loc["MICRO.US", "fail_reasons"])
        assert "low_turnover" in str(full_df.loc["ILLIQ.HK", "fail_reasons"])
        assert "far_from_52w_high" in str(full_df.loc["FARHIGH.US", "fail_reasons"])
        weak_reasons = str(full_df.loc["WEAK.US", "fail_reasons"])
        assert any(tag in weak_reasons for tag in ("close<=ma50", "ma50<=ma150", "ma150<=ma200")), weak_reasons
        print(f"[PASS] Stage 2 Screener filtered 5 -> {len(passed_syms)} candidates: {sorted(passed_syms)}")

        # Run Stage 3 Backtester
        bt_res = run_batch_backtest(settings, sorted(passed_syms), run_date="2026-12-03")
        assert bt_res["count"] == 2
        for m in bt_res["results"]:
            assert m["status"] == "ok"
            assert m["total_trades"] >= 1
            assert m["max_drawdown"] <= 0.0
            assert m["suggested_stop_loss"] < m["suggested_entry"] < m["suggested_target"]
            print(
                f"[PASS] Stage 3 Backtest {m['symbol']}: "
                f"trades={m['total_trades']}, win_rate={m['win_rate']}%, "
                f"max_dd={m['max_drawdown']}%, sharpe={m['sharpe_ratio']}, "
                f"entry={m['suggested_entry']}, target={m['suggested_target']}, sl={m['suggested_stop_loss']}"
            )


if __name__ == "__main__":
    verify_resilience_utilities()
    verify_workflow_syntax()
    verify_pipeline_e2e()
    print("ALL VERIFICATION CHECKS PASSED.")
