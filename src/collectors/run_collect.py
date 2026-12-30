"""CLI runner for Stage 1 Data Collection (fast batch US yfinance + HK Futu OpenAPI + SQLite/CSV export)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.collectors.hk_futu import FutuHKCollector, to_futu_code
from src.collectors.us_yfinance import YFinanceCollector
from src.config_loader import load_settings, load_watchlist, resolve_path
from src.storage.db import QuantStorage
from src.utils.resilience import get_logger

LOG = get_logger("collectors.runner")


def _collect_via_yfinance_batch(
    items: list[dict[str, str]],
    yf_collector: YFinanceCollector,
    storage: QuantStorage,
    source_label: str,
    summary: dict[str, Any],
) -> None:
    if not items:
        return
    tickers = [item.get("yfinance_ticker") or item["symbol"] for item in items]
    ohlcv_map = yf_collector.fetch_ohlcv_batch(tickers)
    funda_map, funda_errors = yf_collector.fetch_fundamentals_batch(items)
    summary["errors"].extend(funda_errors)

    for item in items:
        symbol = item["symbol"]
        market = item["market"].upper()
        ticker = item.get("yfinance_ticker") or symbol
        df = ohlcv_map.get(ticker)
        if df is None or df.empty:
            try:
                df = yf_collector.fetch_ohlcv(ticker)
            except Exception as exc:
                summary["errors"].append({"symbol": symbol, "market": market, "error": str(exc)})
                continue
        try:
            bars = storage.upsert_ohlcv(symbol, market, df, source=source_label)
            if symbol in funda_map:
                funda = funda_map[symbol]
                funda["source"] = source_label
                storage.upsert_fundamentals(funda, export_csv=False)
            summary["collected"].append({"symbol": symbol, "market": market, "bars": bars, "source": source_label})
        except Exception as exc:
            LOG.error("Storage persistence failed for %s: %s", symbol, exc)
            summary["errors"].append({"symbol": symbol, "market": market, "error": f"storage_error: {exc}"})

    try:
        storage.export_latest_fundamentals_csv()
    except Exception as exc:
        LOG.error("Failed exporting latest fundamentals CSV: %s", exc)
        summary["errors"].append({"symbol": "FUNDAMENTALS_CSV", "market": "ALL", "error": str(exc)})


def collect_market_data(
    settings: dict[str, Any],
    watchlist: list[dict[str, str]],
    include_orderbook: bool = True,
    use_futu: bool = True,
) -> dict[str, Any]:
    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )
    dc_cfg = settings["data_collection"]
    history_days = int(dc_cfg.get("history_days", 4050))
    yf_cfg = dc_cfg.get("yfinance", {})
    futu_cfg = dc_cfg.get("futu_openapi", {})

    yf_collector = YFinanceCollector(
        history_days=history_days,
        auto_adjust=bool(yf_cfg.get("auto_adjust", True)),
        max_workers=int(yf_cfg.get("fundamental_workers", 6)),
    )

    us_items = [w for w in watchlist if w["market"].upper() == "US"]
    hk_items = [w for w in watchlist if w["market"].upper() == "HK"]

    summary: dict[str, Any] = {"collected": [], "benchmarks": [], "errors": [], "orderbooks": []}

    # 0) Macro & Market Regime Benchmarks (SPY, QQQ, ^VIX, ^TNX, ^IRX)
    bench_items = dc_cfg.get(
        "macro_benchmarks",
        [
            {"symbol": "SPY", "market": "US", "yfinance_ticker": "SPY"},
            {"symbol": "QQQ", "market": "US", "yfinance_ticker": "QQQ"},
            {"symbol": "VIX", "market": "BENCHMARK", "yfinance_ticker": "^VIX"},
            {"symbol": "TNX", "market": "BENCHMARK", "yfinance_ticker": "^TNX"},
            {"symbol": "IRX", "market": "BENCHMARK", "yfinance_ticker": "^IRX"},
        ],
    )
    if bench_items:
        bench_tickers = [b.get("yfinance_ticker") or b["symbol"] for b in bench_items]
        bench_map = yf_collector.fetch_ohlcv_batch(bench_tickers)
        for b in bench_items:
            bsym = b["symbol"]
            bmarket = str(b.get("market", "BENCHMARK")).upper()
            btk = b.get("yfinance_ticker") or bsym
            bdf = bench_map.get(btk)
            if bdf is None or bdf.empty:
                try:
                    bdf = yf_collector.fetch_ohlcv(btk)
                except Exception as exc:
                    summary["errors"].append({"symbol": bsym, "market": bmarket, "error": str(exc)})
                    continue
            try:
                bbars = storage.upsert_ohlcv(bsym, bmarket, bdf, source="yfinance_benchmark")
                summary["benchmarks"].append({"symbol": bsym, "ticker": btk, "bars": bbars})
            except Exception as exc:
                summary["errors"].append({"symbol": bsym, "market": bmarket, "error": str(exc)})

    # 1) US stocks via fast batch yfinance
    _collect_via_yfinance_batch(us_items, yf_collector, storage, "yfinance", summary)

    # 2) HK stocks via Futu OpenAPI (with optional fast batch yfinance fallback)
    if hk_items:
        futu_succeeded = False
        if use_futu and futu_cfg.get("enabled", True):
            try:
                with FutuHKCollector(
                    host=futu_cfg.get("host", "127.0.0.1"),
                    port=int(futu_cfg.get("port", 11111)),
                    orderbook_levels=int(futu_cfg.get("orderbook_levels", 10)),
                ) as futu:
                    for item in hk_items:
                        symbol = item["symbol"]
                        futu_code = item.get("futu_code") or to_futu_code(symbol, "HK")
                        try:
                            df = futu.fetch_ohlcv(
                                futu_code,
                                history_days=history_days,
                                max_count=int(futu_cfg.get("kline_max_count", 1000)),
                            )
                            bars = storage.upsert_ohlcv(symbol, "HK", df, source="futu_openapi")
                            funda = futu.fetch_fundamentals(symbol, futu_code, market="HK")
                            storage.upsert_fundamentals(funda, export_csv=False)
                            if include_orderbook:
                                ob = futu.fetch_orderbook(symbol, futu_code, market="HK")
                                storage.insert_orderbook(ob)
                                summary["orderbooks"].append(symbol)
                            summary["collected"].append(
                                {"symbol": symbol, "market": "HK", "bars": bars, "source": "futu_openapi"}
                            )
                        except Exception as exc:
                            summary["errors"].append({"symbol": symbol, "market": "HK", "error": str(exc)})
                storage.export_latest_fundamentals_csv()
                futu_succeeded = True
            except Exception as exc:
                summary["errors"].append({"symbol": "FUTU_GATEWAY", "market": "HK", "error": str(exc)})

        if not futu_succeeded and yf_cfg.get("hk_fallback_when_futu_unavailable", True):
            _collect_via_yfinance_batch(hk_items, yf_collector, storage, "yfinance_fallback", summary)

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 1: Collect US/HK OHLCV, fundamentals, and HK orderbook.")
    parser.add_argument("--config", type=str, default=None, help="Path to settings.json")
    parser.add_argument("--watchlist", type=str, default=None, help="Path to watchlist CSV")
    parser.add_argument("--markets", nargs="*", default=None, help="Filter markets, e.g. US HK")
    parser.add_argument("--no-orderbook", action="store_true", help="Skip HK real-time orderbook snapshots")
    parser.add_argument("--no-futu", action="store_true", help="Skip Futu OpenAPI and use yfinance fallback")
    args = parser.parse_args()

    settings = load_settings(args.config)
    watchlist = load_watchlist(settings, watchlist_path=args.watchlist, markets=args.markets)
    result = collect_market_data(
        settings=settings,
        watchlist=watchlist,
        include_orderbook=not args.no_orderbook,
        use_futu=not args.no_futu,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if len(result.get("collected", [])) < 10 or not any(b.get("symbol") == "SPY" for b in result.get("benchmarks", [])):
        raise SystemExit("CRITICAL: Market data collection incomplete (network/sandbox blocked). Aborting to prevent stale data overwrite.")


if __name__ == "__main__":
    main()
