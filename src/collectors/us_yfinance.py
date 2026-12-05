"""US (and HK fallback) OHLCV + fundamental ratios collector powered by yfinance (supports batch download)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        out = float(val)
        return None if pd.isna(out) else out
    except (TypeError, ValueError):
        return None


def _epoch_to_date(val: Any) -> str | None:
    if val is None:
        return None
    try:
        if isinstance(val, (int, float)) and val > 0:
            return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%d")
        if hasattr(val, "strftime"):
            return val.strftime("%Y-%m-%d")
        return str(val)[:10]
    except Exception:
        return None


def _normalize_ohlcv_df(raw: pd.DataFrame) -> pd.DataFrame:
    if raw is None or raw.empty:
        return pd.DataFrame(columns=["trade_date", "open", "high", "low", "close", "volume", "turnover"])
    if isinstance(raw.columns, pd.MultiIndex):
        raw = raw.copy()
        raw.columns = [c[0] for c in raw.columns]
    df = raw.reset_index().rename(
        columns={
            "Date": "trade_date",
            "Datetime": "trade_date",
            "Open": "open",
            "High": "high",
            "Low": "low",
            "Close": "close",
            "Volume": "volume",
        }
    )
    cols = ["trade_date", "open", "high", "low", "close", "volume"]
    if not all(c in df.columns for c in cols):
        return pd.DataFrame(columns=cols + ["turnover"])
    df = df[cols].dropna(subset=["close"]).copy()
    df["turnover"] = df["close"].astype(float) * df["volume"].fillna(0).astype(float)
    return df


class YFinanceCollector:
    """Fetches daily OHLCV bars (batch-capable) and fundamental ratios from Yahoo Finance."""

    def __init__(self, history_days: int = 1100, auto_adjust: bool = True, max_workers: int = 6) -> None:
        self.history_days = history_days
        self.auto_adjust = auto_adjust
        self.max_workers = max_workers

    def _import_yf(self):
        try:
            import yfinance as yf  # type: ignore
            return yf
        except ImportError as exc:
            raise RuntimeError(
                "yfinance is not installed. Run `pip install yfinance` to fetch live US/HK data."
            ) from exc

    def fetch_ohlcv(self, ticker: str, days: int | None = None) -> pd.DataFrame:
        yf = self._import_yf()
        lookback = days or self.history_days
        start_date = (datetime.now() - timedelta(days=lookback)).strftime("%Y-%m-%d")
        raw = yf.download(
            ticker,
            start=start_date,
            interval="1d",
            auto_adjust=self.auto_adjust,
            progress=False,
            threads=False,
        )
        return _normalize_ohlcv_df(raw)

    def fetch_ohlcv_batch(self, tickers: list[str], days: int | None = None) -> dict[str, pd.DataFrame]:
        """Batch-downloads OHLCV for many tickers in parallel via yfinance."""
        if not tickers:
            return {}
        if len(tickers) == 1:
            return {tickers[0]: self.fetch_ohlcv(tickers[0], days=days)}

        yf = self._import_yf()
        lookback = days or self.history_days
        start_date = (datetime.now() - timedelta(days=lookback)).strftime("%Y-%m-%d")
        raw = yf.download(
            tickers=tickers,
            start=start_date,
            interval="1d",
            auto_adjust=self.auto_adjust,
            group_by="ticker",
            progress=False,
            threads=True,
        )
        result: dict[str, pd.DataFrame] = {}
        if raw is None or raw.empty:
            return result

        if isinstance(raw.columns, pd.MultiIndex):
            top_levels = set(raw.columns.get_level_values(0))
            for tk in tickers:
                if tk in top_levels:
                    result[tk] = _normalize_ohlcv_df(raw[tk])
        return result

    def fetch_fundamentals(self, symbol: str, market: str, ticker: str) -> dict[str, Any]:
        yf = self._import_yf()
        tk = yf.Ticker(ticker)
        info = tk.info or {}

        next_earnings = None
        try:
            cal = tk.calendar
            if isinstance(cal, dict) and "Earnings Date" in cal and cal["Earnings Date"]:
                ed = cal["Earnings Date"]
                next_earnings = _epoch_to_date(ed[0] if isinstance(ed, (list, tuple)) else ed)
        except Exception:
            pass

        ex_div = _epoch_to_date(info.get("exDividendDate"))

        return {
            "symbol": symbol,
            "market": market.upper(),
            "as_of_date": datetime.now().strftime("%Y-%m-%d"),
            "currency": info.get("currency", "USD" if market.upper() == "US" else "HKD"),
            "market_cap": _safe_float(info.get("marketCap")),
            "pe_ttm": _safe_float(info.get("trailingPE")),
            "forward_pe": _safe_float(info.get("forwardPE")),
            "pb_ratio": _safe_float(info.get("priceToBook")),
            "ps_ratio": _safe_float(info.get("priceToSalesTrailing12Months")),
            "roe": _safe_float(info.get("returnOnEquity")),
            "gross_margin": _safe_float(info.get("grossMargins")),
            "revenue_growth": _safe_float(info.get("revenueGrowth")),
            "debt_to_equity": _safe_float(info.get("debtToEquity")),
            "dividend_yield": _safe_float(info.get("dividendYield")),
            "eps_ttm": _safe_float(info.get("trailingEps")),
            "next_earnings_date": next_earnings,
            "ex_dividend_date": ex_div,
            "source": "yfinance",
            "raw": {
                "shortName": info.get("shortName"),
                "sector": info.get("sector"),
                "industry": info.get("industry"),
                "fiftyTwoWeekHigh": info.get("fiftyTwoWeekHigh"),
                "fiftyTwoWeekLow": info.get("fiftyTwoWeekLow"),
                "averageVolume": info.get("averageVolume"),
            },
        }

    def fetch_fundamentals_batch(self, items: list[dict[str, str]]) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
        """Fetches fundamental ratios concurrently using a bounded thread pool."""
        results: dict[str, dict[str, Any]] = {}
        errors: list[dict[str, str]] = []
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            fut_map = {
                pool.submit(
                    self.fetch_fundamentals,
                    item["symbol"],
                    item["market"],
                    item.get("yfinance_ticker") or item["symbol"],
                ): item
                for item in items
            }
            for fut in as_completed(fut_map):
                item = fut_map[fut]
                try:
                    results[item["symbol"]] = fut.result()
                except Exception as exc:
                    errors.append({"symbol": item["symbol"], "market": item["market"], "error": str(exc)})
        return results, errors
