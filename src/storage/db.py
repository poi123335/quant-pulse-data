"""SQLite database and CSV dual-storage manager for market data, catalysts, screening, and backtests."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger, retry_call

LOG = get_logger("storage.db")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ohlcv_daily (
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume REAL,
    turnover REAL,
    source TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_ohlcv_symbol_date
    ON ohlcv_daily (symbol, trade_date);

CREATE TABLE IF NOT EXISTS fundamentals (
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    as_of_date TEXT NOT NULL,
    currency TEXT,
    market_cap REAL,
    pe_ttm REAL,
    forward_pe REAL,
    pb_ratio REAL,
    ps_ratio REAL,
    roe REAL,
    gross_margin REAL,
    revenue_growth REAL,
    debt_to_equity REAL,
    dividend_yield REAL,
    eps_ttm REAL,
    next_earnings_date TEXT,
    ex_dividend_date TEXT,
    source TEXT,
    raw_json TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, as_of_date)
);

CREATE TABLE IF NOT EXISTS orderbook_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    best_bid REAL,
    best_ask REAL,
    spread_bps REAL,
    bid_volume_top10 REAL,
    ask_volume_top10 REAL,
    imbalance_ratio REAL,
    bids_json TEXT,
    asks_json TEXT,
    source TEXT
);

CREATE TABLE IF NOT EXISTS catalysts (
    symbol TEXT NOT NULL,
    scan_date TEXT NOT NULL,
    earnings_date TEXT,
    ex_dividend_date TEXT,
    dividend_amount TEXT,
    major_news_json TEXT,
    risk_flags_json TEXT,
    summary TEXT,
    sources_json TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, scan_date)
);

CREATE TABLE IF NOT EXISTS screening_results (
    run_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    name TEXT,
    close REAL,
    ma50 REAL,
    ma150 REAL,
    ma200 REAL,
    market_cap REAL,
    avg_turnover_20d REAL,
    pct_above_ma50 REAL,
    pct_from_52w_high REAL,
    passed INTEGER NOT NULL,
    fail_reasons TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_date, symbol)
);

CREATE TABLE IF NOT EXISTS backtest_metrics (
    run_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    strategy_name TEXT NOT NULL,
    total_trades INTEGER,
    win_rate REAL,
    max_drawdown REAL,
    sharpe_ratio REAL,
    total_return REAL,
    cagr REAL,
    profit_factor REAL,
    suggested_entry REAL,
    suggested_target REAL,
    suggested_stop_loss REAL,
    risk_reward_ratio REAL,
    details_json TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_date, symbol, strategy_name)
);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class QuantStorage:
    """Manages SQLite persistence and mirrored CSV exports."""

    def __init__(self, db_path: str | Path, csv_dir: str | Path) -> None:
        self.db_path = Path(db_path)
        self.csv_dir = Path(csv_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.csv_dir.mkdir(parents=True, exist_ok=True)
        (self.csv_dir / "ohlcv").mkdir(parents=True, exist_ok=True)
        (self.csv_dir / "orderbook").mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _run_write(self, op_name: str, fn) -> Any:
        return retry_call(
            fn,
            max_attempts=4,
            base_delay=0.25,
            max_delay=2.0,
            retry_exceptions=(sqlite3.OperationalError,),
            label=f"sqlite:{op_name}",
            logger=LOG,
        )

    def _init_db(self) -> None:
        def _exec() -> None:
            with self._connect() as conn:
                conn.executescript(SCHEMA_SQL)

        self._run_write("init_db", _exec)

    def upsert_ohlcv(
        self,
        symbol: str,
        market: str,
        df: pd.DataFrame,
        source: str,
        export_csv: bool = True,
    ) -> int:
        if df.empty:
            return 0

        now = _utc_now()
        records: list[tuple[Any, ...]] = []
        work = df.copy()
        work["trade_date"] = pd.to_datetime(work["trade_date"]).dt.strftime("%Y-%m-%d")
        work = work.sort_values("trade_date").drop_duplicates(subset=["trade_date"], keep="last")

        for row in work.itertuples(index=False):
            close_val = float(row.close) if pd.notna(row.close) else None
            vol_val = float(row.volume) if pd.notna(row.volume) else 0.0
            turnover_raw = getattr(row, "turnover", None)
            if turnover_raw is not None and pd.notna(turnover_raw) and float(turnover_raw) > 0:
                turnover_val = float(turnover_raw)
            elif close_val is not None:
                turnover_val = close_val * vol_val
            else:
                turnover_val = 0.0

            records.append(
                (
                    symbol,
                    market.upper(),
                    row.trade_date,
                    float(row.open) if pd.notna(row.open) else None,
                    float(row.high) if pd.notna(row.high) else None,
                    float(row.low) if pd.notna(row.low) else None,
                    close_val,
                    vol_val,
                    turnover_val,
                    source,
                    now,
                )
            )

        sql = """
        INSERT INTO ohlcv_daily (
            symbol, market, trade_date, open, high, low, close, volume, turnover, source, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, trade_date) DO UPDATE SET
            market=excluded.market,
            open=excluded.open,
            high=excluded.high,
            low=excluded.low,
            close=excluded.close,
            volume=excluded.volume,
            turnover=excluded.turnover,
            source=excluded.source,
            updated_at=excluded.updated_at
        """
        def _exec() -> None:
            with self._connect() as conn:
                conn.executemany(sql, records)

        self._run_write(f"upsert_ohlcv:{symbol}", _exec)

        if export_csv:
            full_df = self.get_ohlcv(symbol)
            safe_sym = symbol.replace("/", "_").replace(":", "_")
            atomic_write_csv(full_df, self.csv_dir / "ohlcv" / f"{safe_sym}.csv", index=False, encoding="utf-8")

        return len(records)

    def upsert_fundamentals(self, record: dict[str, Any], export_csv: bool = True) -> None:
        now = _utc_now()
        as_of = record.get("as_of_date") or datetime.now().strftime("%Y-%m-%d")
        sql = """
        INSERT INTO fundamentals (
            symbol, market, as_of_date, currency, market_cap, pe_ttm, forward_pe,
            pb_ratio, ps_ratio, roe, gross_margin, revenue_growth, debt_to_equity,
            dividend_yield, eps_ttm, next_earnings_date, ex_dividend_date, source,
            raw_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, as_of_date) DO UPDATE SET
            market=excluded.market,
            currency=excluded.currency,
            market_cap=excluded.market_cap,
            pe_ttm=excluded.pe_ttm,
            forward_pe=excluded.forward_pe,
            pb_ratio=excluded.pb_ratio,
            ps_ratio=excluded.ps_ratio,
            roe=excluded.roe,
            gross_margin=excluded.gross_margin,
            revenue_growth=excluded.revenue_growth,
            debt_to_equity=excluded.debt_to_equity,
            dividend_yield=excluded.dividend_yield,
            eps_ttm=excluded.eps_ttm,
            next_earnings_date=excluded.next_earnings_date,
            ex_dividend_date=excluded.ex_dividend_date,
            source=excluded.source,
            raw_json=excluded.raw_json,
            updated_at=excluded.updated_at
        """
        params = (
            record["symbol"],
            str(record.get("market", "US")).upper(),
            as_of,
            record.get("currency"),
            record.get("market_cap"),
            record.get("pe_ttm"),
            record.get("forward_pe"),
            record.get("pb_ratio"),
            record.get("ps_ratio"),
            record.get("roe"),
            record.get("gross_margin"),
            record.get("revenue_growth"),
            record.get("debt_to_equity"),
            record.get("dividend_yield"),
            record.get("eps_ttm"),
            record.get("next_earnings_date"),
            record.get("ex_dividend_date"),
            record.get("source"),
            json.dumps(record.get("raw", {}), ensure_ascii=False, default=str),
            now,
        )
        def _exec() -> None:
            with self._connect() as conn:
                conn.execute(sql, params)

        self._run_write(f"upsert_fundamentals:{record['symbol']}", _exec)

        if export_csv:
            self.export_latest_fundamentals_csv()

    def export_latest_fundamentals_csv(self) -> Path:
        query = """
        SELECT f.*
        FROM fundamentals f
        INNER JOIN (
            SELECT symbol, MAX(as_of_date) AS max_date
            FROM fundamentals
            GROUP BY symbol
        ) latest
        ON f.symbol = latest.symbol AND f.as_of_date = latest.max_date
        ORDER BY f.market, f.symbol
        """
        with self._connect() as conn:
            df = pd.read_sql_query(query, conn)
        if "raw_json" in df.columns:
            df = df.drop(columns=["raw_json"])
        out_path = self.csv_dir / "fundamentals_latest.csv"
        atomic_write_csv(df, out_path, index=False, encoding="utf-8")
        return out_path

    def insert_orderbook(self, snapshot: dict[str, Any], export_csv: bool = True) -> None:
        captured_at = snapshot.get("captured_at") or _utc_now()
        bids = snapshot.get("bids", [])
        asks = snapshot.get("asks", [])
        best_bid = bids[0]["price"] if bids else None
        best_ask = asks[0]["price"] if asks else None
        spread_bps = None
        if best_bid and best_ask and best_bid > 0:
            mid = (best_bid + best_ask) / 2.0
            spread_bps = round(((best_ask - best_bid) / mid) * 10000.0, 2)
        bid_vol = sum(float(x.get("volume", 0)) for x in bids)
        ask_vol = sum(float(x.get("volume", 0)) for x in asks)
        imbalance = round((bid_vol - ask_vol) / (bid_vol + ask_vol), 4) if (bid_vol + ask_vol) > 0 else 0.0

        sql = """
        INSERT INTO orderbook_snapshots (
            symbol, market, captured_at, best_bid, best_ask, spread_bps,
            bid_volume_top10, ask_volume_top10, imbalance_ratio, bids_json, asks_json, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    snapshot["symbol"],
                    str(snapshot.get("market", "HK")).upper(),
                    captured_at,
                    best_bid,
                    best_ask,
                    spread_bps,
                    bid_vol,
                    ask_vol,
                    imbalance,
                    json.dumps(bids, ensure_ascii=False),
                    json.dumps(asks, ensure_ascii=False),
                    snapshot.get("source", "futu_openapi"),
                ),
            )

        if export_csv:
            safe_sym = snapshot["symbol"].replace("/", "_").replace(":", "_")
            out_path = self.csv_dir / "orderbook" / f"{safe_sym}_latest.json"
            atomic_write_json(
                out_path,
                {
                    "symbol": snapshot["symbol"],
                    "market": snapshot.get("market", "HK"),
                    "captured_at": captured_at,
                    "best_bid": best_bid,
                    "best_ask": best_ask,
                    "spread_bps": spread_bps,
                    "bid_volume_top10": bid_vol,
                    "ask_volume_top10": ask_vol,
                    "imbalance_ratio": imbalance,
                    "bids": bids,
                    "asks": asks,
                },
            )

    def upsert_catalyst(self, item: dict[str, Any]) -> None:
        now = _utc_now()
        scan_date = item.get("scan_date") or datetime.now().strftime("%Y-%m-%d")
        sql = """
        INSERT INTO catalysts (
            symbol, scan_date, earnings_date, ex_dividend_date, dividend_amount,
            major_news_json, risk_flags_json, summary, sources_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, scan_date) DO UPDATE SET
            earnings_date=excluded.earnings_date,
            ex_dividend_date=excluded.ex_dividend_date,
            dividend_amount=excluded.dividend_amount,
            major_news_json=excluded.major_news_json,
            risk_flags_json=excluded.risk_flags_json,
            summary=excluded.summary,
            sources_json=excluded.sources_json,
            updated_at=excluded.updated_at
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    item["symbol"],
                    scan_date,
                    item.get("earnings_date"),
                    item.get("ex_dividend_date"),
                    item.get("dividend_amount"),
                    json.dumps(item.get("major_news", []), ensure_ascii=False),
                    json.dumps(item.get("risk_flags", []), ensure_ascii=False),
                    item.get("summary", ""),
                    json.dumps(item.get("sources", []), ensure_ascii=False),
                    now,
                ),
            )

    def save_screening_results(self, run_date: str, rows: Iterable[dict[str, Any]]) -> None:
        now = _utc_now()
        sql = """
        INSERT INTO screening_results (
            run_date, symbol, market, name, close, ma50, ma150, ma200,
            market_cap, avg_turnover_20d, pct_above_ma50, pct_from_52w_high,
            passed, fail_reasons, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_date, symbol) DO UPDATE SET
            market=excluded.market,
            name=excluded.name,
            close=excluded.close,
            ma50=excluded.ma50,
            ma150=excluded.ma150,
            ma200=excluded.ma200,
            market_cap=excluded.market_cap,
            avg_turnover_20d=excluded.avg_turnover_20d,
            pct_above_ma50=excluded.pct_above_ma50,
            pct_from_52w_high=excluded.pct_from_52w_high,
            passed=excluded.passed,
            fail_reasons=excluded.fail_reasons,
            created_at=excluded.created_at
        """
        payload = [
            (
                run_date,
                r["symbol"],
                r["market"],
                r.get("name", ""),
                r.get("close"),
                r.get("ma50"),
                r.get("ma150"),
                r.get("ma200"),
                r.get("market_cap"),
                r.get("avg_turnover_20d"),
                r.get("pct_above_ma50"),
                r.get("pct_from_52w_high"),
                1 if r.get("passed") else 0,
                json.dumps(r.get("fail_reasons", []), ensure_ascii=False),
                now,
            )
            for r in rows
        ]
        with self._connect() as conn:
            conn.executemany(sql, payload)

    def save_backtest_metrics_batch(self, run_date: str, metrics: Iterable[dict[str, Any]]) -> None:
        now = _utc_now()
        sql = """
        INSERT INTO backtest_metrics (
            run_date, symbol, strategy_name, total_trades, win_rate, max_drawdown,
            sharpe_ratio, total_return, cagr, profit_factor, suggested_entry,
            suggested_target, suggested_stop_loss, risk_reward_ratio, details_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(run_date, symbol, strategy_name) DO UPDATE SET
            total_trades=excluded.total_trades,
            win_rate=excluded.win_rate,
            max_drawdown=excluded.max_drawdown,
            sharpe_ratio=excluded.sharpe_ratio,
            total_return=excluded.total_return,
            cagr=excluded.cagr,
            profit_factor=excluded.profit_factor,
            suggested_entry=excluded.suggested_entry,
            suggested_target=excluded.suggested_target,
            suggested_stop_loss=excluded.suggested_stop_loss,
            risk_reward_ratio=excluded.risk_reward_ratio,
            details_json=excluded.details_json,
            created_at=excluded.created_at
        """
        payload = [
            (
                run_date,
                m["symbol"],
                m.get("strategy_name", "trend_ma_breakout"),
                m.get("total_trades", 0),
                m.get("win_rate", 0.0),
                m.get("max_drawdown", 0.0),
                m.get("sharpe_ratio", 0.0),
                m.get("total_return", 0.0),
                m.get("cagr", 0.0),
                m.get("profit_factor", 0.0),
                m.get("suggested_entry"),
                m.get("suggested_target"),
                m.get("suggested_stop_loss"),
                m.get("risk_reward_ratio"),
                json.dumps(m.get("details", {}), ensure_ascii=False, default=str),
                now,
            )
            for m in metrics
        ]
        if not payload:
            return
        with self._connect() as conn:
            conn.executemany(sql, payload)

    def save_backtest_metric(self, run_date: str, metric: dict[str, Any]) -> None:
        self.save_backtest_metrics_batch(run_date, [metric])

    def get_ohlcv_bulk(self, symbols: Iterable[str] | None = None) -> dict[str, pd.DataFrame]:
        sym_list = [str(s) for s in symbols] if symbols is not None else []
        with self._connect() as conn:
            if sym_list:
                placeholders = ",".join("?" for _ in sym_list)
                query = f"""
                SELECT symbol, market, trade_date, open, high, low, close, volume, turnover, source
                FROM ohlcv_daily
                WHERE symbol IN ({placeholders})
                ORDER BY symbol ASC, trade_date ASC
                """
                df = pd.read_sql_query(query, conn, params=tuple(sym_list))
            else:
                query = """
                SELECT symbol, market, trade_date, open, high, low, close, volume, turnover, source
                FROM ohlcv_daily
                ORDER BY symbol ASC, trade_date ASC
                """
                df = pd.read_sql_query(query, conn)
        if df.empty:
            return {}
        df["trade_date"] = pd.to_datetime(df["trade_date"])
        return {str(sym): grp.reset_index(drop=True) for sym, grp in df.groupby("symbol", sort=False)}

    def get_ohlcv(self, symbol: str) -> pd.DataFrame:
        query = """
        SELECT symbol, market, trade_date, open, high, low, close, volume, turnover, source
        FROM ohlcv_daily
        WHERE symbol = ?
        ORDER BY trade_date ASC
        """
        with self._connect() as conn:
            df = pd.read_sql_query(query, conn, params=(symbol,))
        if not df.empty:
            df["trade_date"] = pd.to_datetime(df["trade_date"])
        return df

    def get_latest_fundamentals(self, symbol: str | None = None) -> pd.DataFrame:
        if symbol:
            query = """
            SELECT * FROM fundamentals
            WHERE symbol = ?
            ORDER BY as_of_date DESC
            LIMIT 1
            """
            with self._connect() as conn:
                return pd.read_sql_query(query, conn, params=(symbol,))
        query = """
        SELECT f.*
        FROM fundamentals f
        INNER JOIN (
            SELECT symbol, MAX(as_of_date) AS max_date
            FROM fundamentals
            GROUP BY symbol
        ) latest
        ON f.symbol = latest.symbol AND f.as_of_date = latest.max_date
        ORDER BY f.symbol
        """
        with self._connect() as conn:
            return pd.read_sql_query(query, conn)

    def list_symbols(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT DISTINCT symbol FROM ohlcv_daily ORDER BY symbol").fetchall()
        return [r["symbol"] for r in rows]
