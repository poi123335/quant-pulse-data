"""HK stock daily OHLCV, fundamental snapshot, and real-time orderbook collector via Futu OpenAPI."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import socket
from typing import Any

import pandas as pd

from src.utils.resilience import get_logger, retry_call

LOG = get_logger("collectors.futu")


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        out = float(val)
        return None if pd.isna(out) else out
    except (TypeError, ValueError):
        return None


def to_futu_code(symbol: str, market: str = "HK") -> str:
    """Convert standard ticker like `0700.HK` or `NVDA` to Futu format (`HK.00700` / `US.NVDA`)."""
    sym = symbol.strip().upper()
    if sym.startswith(("HK.", "US.", "SH.", "SZ.")):
        return sym
    if sym.endswith(".HK"):
        code = sym[:-3].zfill(5)
        return f"HK.{code}"
    if market.upper() == "HK":
        return f"HK.{sym.zfill(5)}"
    return f"{market.upper()}.{sym}"


class FutuHKCollector:
    """Connects to local Futu OpenD gateway (default 127.0.0.1:11111) for HK data & real-time orderbook."""

    def __init__(self, host: str = "127.0.0.1", port: int = 11111, orderbook_levels: int = 10) -> None:
        self.host = host
        self.port = port
        self.orderbook_levels = orderbook_levels
        self._ctx = None

    def _import_futu(self):
        try:
            import futu as ft  # type: ignore
            return ft
        except ImportError as exc:
            raise RuntimeError(
                "futu-api is not installed. Run `pip install futu-api` and start Futu OpenD."
            ) from exc

    def __enter__(self) -> "FutuHKCollector":
        try:
            with socket.create_connection((self.host, self.port), timeout=1.5):
                pass
        except OSError as exc:
            raise RuntimeError(
                f"Futu OpenD gateway not reachable at {self.host}:{self.port} ({exc})."
            ) from exc
        ft = self._import_futu()
        self._ctx = ft.OpenQuoteContext(host=self.host, port=self.port)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception as exc:
                LOG.warning("Error while closing Futu OpenQuoteContext: %s", exc)
            finally:
                self._ctx = None

    def fetch_ohlcv(self, futu_code: str, history_days: int = 400, max_count: int = 400) -> pd.DataFrame:
        ft = self._import_futu()
        if self._ctx is None:
            raise RuntimeError("FutuHKCollector must be used inside a `with` context manager.")

        start = (datetime.now() - timedelta(days=history_days)).strftime("%Y-%m-%d")
        end = datetime.now().strftime("%Y-%m-%d")

        frames: list[pd.DataFrame] = []
        page_req_key = None
        while True:
            def _fetch_page():
                ret, data, next_key = self._ctx.request_history_kline(
                    code=futu_code,
                    start=start,
                    end=end,
                    ktype=ft.KLType.K_DAY,
                    autype=ft.AuType.QFQ,
                    max_count=max_count,
                    page_req_key=page_req_key,
                )
                if ret != ft.RET_OK:
                    raise RuntimeError(f"Futu request_history_kline failed for {futu_code}: {data}")
                return data, next_key

            data, page_req_key = retry_call(
                _fetch_page, max_attempts=3, base_delay=1.0, label=f"futu.kline:{futu_code}", logger=LOG
            )
            if data is not None and not data.empty:
                frames.append(data)
            if page_req_key is None:
                break

        if not frames:
            return pd.DataFrame(columns=["trade_date", "open", "high", "low", "close", "volume", "turnover"])

        raw = pd.concat(frames, ignore_index=True)
        df = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(raw["time_key"]).dt.strftime("%Y-%m-%d"),
                "open": raw["open"].astype(float),
                "high": raw["high"].astype(float),
                "low": raw["low"].astype(float),
                "close": raw["close"].astype(float),
                "volume": raw["volume"].astype(float),
                "turnover": raw["turnover"].astype(float)
                if "turnover" in raw.columns
                else raw["close"].astype(float) * raw["volume"].astype(float),
            }
        )
        return df.drop_duplicates(subset=["trade_date"], keep="last").sort_values("trade_date")

    def fetch_fundamentals(self, symbol: str, futu_code: str, market: str = "HK") -> dict[str, Any]:
        ft = self._import_futu()
        if self._ctx is None:
            raise RuntimeError("FutuHKCollector must be used inside a `with` context manager.")

        def _do_snap():
            ret, snap_df = self._ctx.get_market_snapshot([futu_code])
            if ret != ft.RET_OK or snap_df.empty:
                raise RuntimeError(f"Futu get_market_snapshot failed for {futu_code}: {snap_df}")
            return snap_df

        snap = retry_call(_do_snap, max_attempts=3, base_delay=1.0, label=f"futu.snapshot:{futu_code}", logger=LOG)

        row = snap.iloc[0].to_dict()
        return {
            "symbol": symbol,
            "market": market.upper(),
            "as_of_date": datetime.now().strftime("%Y-%m-%d"),
            "currency": "HKD" if market.upper() == "HK" else "USD",
            "market_cap": _safe_float(row.get("total_market_val")),
            "pe_ttm": _safe_float(row.get("pe_ttm_ratio")),
            "forward_pe": _safe_float(row.get("pe_ratio")),
            "pb_ratio": _safe_float(row.get("pb_ratio")),
            "ps_ratio": None,
            "roe": None,
            "gross_margin": None,
            "revenue_growth": None,
            "debt_to_equity": None,
            "dividend_yield": _safe_float(row.get("dividend_ratio_ttm")),
            "eps_ttm": _safe_float(row.get("earning_per_share")),
            "next_earnings_date": None,
            "ex_dividend_date": None,
            "source": "futu_openapi",
            "raw": {
                "futu_code": futu_code,
                "last_price": _safe_float(row.get("last_price")),
                "lot_size": row.get("lot_size"),
                "turnover_rate": _safe_float(row.get("turnover_rate")),
                "volume_ratio": _safe_float(row.get("volume_ratio")),
                "high_price_52w": _safe_float(row.get("highest52weeks_price")),
                "low_price_52w": _safe_float(row.get("lowest52weeks_price")),
            },
        }

    def fetch_orderbook(self, symbol: str, futu_code: str, market: str = "HK") -> dict[str, Any]:
        """Subscribes to ORDER_BOOK briefly and captures top-N bid/ask depth."""
        ft = self._import_futu()
        if self._ctx is None:
            raise RuntimeError("FutuHKCollector must be used inside a `with` context manager.")

        def _do_ob():
            sub_ret, sub_err = self._ctx.subscribe([futu_code], [ft.SubType.ORDER_BOOK], subscribe_push=False)
            if sub_ret != ft.RET_OK:
                raise RuntimeError(f"Futu orderbook subscribe failed for {futu_code}: {sub_err}")
            ret, ob_res = self._ctx.get_order_book(futu_code, num=self.orderbook_levels)
            if ret != ft.RET_OK:
                raise RuntimeError(f"Futu get_order_book failed for {futu_code}: {ob_res}")
            return ob_res

        ob = retry_call(_do_ob, max_attempts=3, base_delay=1.0, label=f"futu.orderbook:{futu_code}", logger=LOG)

        bids = [
            {"price": float(item[0]), "volume": float(item[1]), "orders": int(item[2])}
            for item in ob.get("Bid", [])
        ]
        asks = [
            {"price": float(item[0]), "volume": float(item[1]), "orders": int(item[2])}
            for item in ob.get("Ask", [])
        ]

        return {
            "symbol": symbol,
            "market": market.upper(),
            "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bids": bids,
            "asks": asks,
            "source": "futu_openapi",
        }
