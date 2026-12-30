"""US (and HK fallback) OHLCV + fundamental ratios collector powered by yfinance with retry & timeout hardening."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd

from src.utils.resilience import get_logger, retry_call

LOG = get_logger("collectors.yfinance")


def _is_yield_or_index_ticker(ticker: str | None) -> bool:
    """Returns True for Yahoo index/yield tickers (e.g. ^IRX, ^TNX, ^VIX) where 0 volume or <=0 yields are valid."""
    return bool(ticker and str(ticker).strip().startswith("^"))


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


def _normalize_ohlcv_df(raw: pd.DataFrame, *, allow_nonpositive_close: bool = False) -> pd.DataFrame:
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
    df = df[cols].copy()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    valid_close = np.isfinite(df["close"].to_numpy(dtype=float))
    if not allow_nonpositive_close:
        valid_close = valid_close & (df["close"].to_numpy(dtype=float) > 0.0)
    df = df.loc[valid_close].copy()
    if df.empty:
        return pd.DataFrame(columns=cols + ["turnover"])
    for col in ("open", "high", "low"):
        df[col] = df[col].fillna(df["close"])
    df["volume"] = df["volume"].fillna(0.0).clip(lower=0.0)
    df["turnover"] = df["close"].clip(lower=0.0) * df["volume"]
    return df


class YFinanceCollector:
    """Fetches daily OHLCV bars (batch-capable) and fundamental ratios with automatic retries and timeouts."""

    def __init__(
        self,
        history_days: int = 4050,
        auto_adjust: bool = True,
        max_workers: int = 6,
        max_retries: int = 3,
        request_timeout: int = 30,
    ) -> None:
        self.history_days = history_days
        self.auto_adjust = auto_adjust
        self.max_workers = max_workers
        self.max_retries = max_retries
        self.request_timeout = request_timeout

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

        def _do() -> pd.DataFrame:
            raw = yf.download(
                ticker,
                start=start_date,
                interval="1d",
                auto_adjust=self.auto_adjust,
                progress=False,
                threads=False,
                timeout=self.request_timeout,
            )
            df = _normalize_ohlcv_df(raw, allow_nonpositive_close=_is_yield_or_index_ticker(ticker))
            if df.empty:
                raise RuntimeError(f"Empty OHLCV response from yfinance for {ticker}")
            return df

        return retry_call(
            _do,
            max_attempts=self.max_retries,
            base_delay=1.5,
            max_delay=10.0,
            label=f"yfinance.ohlcv:{ticker}",
            logger=LOG,
        )

    def fetch_ohlcv_batch(self, tickers: list[str], days: int | None = None) -> dict[str, pd.DataFrame]:
        """Batch-downloads OHLCV with retry, automatically falling back per-ticker for any missing symbols."""
        if not tickers:
            return {}
        if len(tickers) == 1:
            return {tickers[0]: self.fetch_ohlcv(tickers[0], days=days)}

        yf = self._import_yf()
        lookback = days or self.history_days
        start_date = (datetime.now() - timedelta(days=lookback)).strftime("%Y-%m-%d")

        def _do_batch():
            raw = yf.download(
                tickers=tickers,
                start=start_date,
                interval="1d",
                auto_adjust=self.auto_adjust,
                group_by="ticker",
                progress=False,
                threads=True,
                timeout=self.request_timeout,
            )
            if raw is None or raw.empty:
                raise RuntimeError("Empty batch OHLCV response from yfinance")
            return raw

        result: dict[str, pd.DataFrame] = {}
        try:
            raw = retry_call(
                _do_batch,
                max_attempts=self.max_retries,
                base_delay=2.0,
                max_delay=12.0,
                label=f"yfinance.batch_ohlcv({len(tickers)})",
                logger=LOG,
            )
            if isinstance(raw.columns, pd.MultiIndex):
                top_levels = set(raw.columns.get_level_values(0))
                for tk in tickers:
                    if tk in top_levels:
                        df = _normalize_ohlcv_df(raw[tk], allow_nonpositive_close=_is_yield_or_index_ticker(tk))
                        if not df.empty:
                            result[tk] = df
        except Exception as exc:
            LOG.warning("Batch OHLCV failed (%s); falling back to per-ticker retried fetches.", exc)

        return result

    def fetch_fundamentals(self, symbol: str, market: str, ticker: str) -> dict[str, Any]:
        yf = self._import_yf()

        def _do() -> dict[str, Any]:
            tk = yf.Ticker(ticker)
            info = tk.info or {}
            if not info:
                raise RuntimeError(f"Empty fundamentals dict for {ticker}")

            next_earnings = None
            if str(info.get("quoteType", "")).upper() != "ETF":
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
                "market_cap": _safe_float(info.get("marketCap") or info.get("totalAssets") or info.get("netAssets")),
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
                    "operatingMargins": _safe_float(info.get("operatingMargins")),
                    "profitMargins": _safe_float(info.get("profitMargins")),
                    "freeCashflow": _safe_float(info.get("freeCashflow")),
                    "beta": _safe_float(info.get("beta")),
                    "preMarketPrice": _safe_float(info.get("preMarketPrice")),
                    "regularMarketPrice": _safe_float(info.get("regularMarketPrice")),
                    "fiftyTwoWeekHigh": info.get("fiftyTwoWeekHigh"),
                    "fiftyTwoWeekLow": info.get("fiftyTwoWeekLow"),
                    "averageVolume": info.get("averageVolume"),
                },
            }

        return retry_call(
            _do,
            max_attempts=self.max_retries,
            base_delay=1.2,
            max_delay=8.0,
            label=f"yfinance.fundamentals:{symbol}",
            logger=LOG,
        )

    def fetch_fundamentals_batch(
        self, items: list[dict[str, str]]
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
        """Fetches fundamental ratios concurrently with per-symbol fault isolation."""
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
