---
name: quant-daily-pipeline
description: Institutional 3-stage automated quantitative equity workflow (US yfinance + HK Futu OpenAPI data collection, Browser Agent catalyst scan, Minervini-style MA & Market Cap screening, and multi-agent parallel backtest + risk audit report generation).
---

# Institutional Quant Daily Research Pipeline

This skill teaches Antigravity how to run the full 3-stage institutional research workflow inside this workspace.

## Architecture

1. **Stage 1 — Data Collection & Catalyst Monitoring**
   - `python src/collectors/run_collect.py`: Fetches daily OHLCV and fundamental ratios via `yfinance` (US & HK fallback) and `Futu OpenAPI` (HK K-lines + 10-level real-time orderbook snapshots) into `data/quant_data.db` (SQLite) and `data/csv/`.
   - **Browser Agent**: Scans earnings dates, ex-dividend dates, and major news for watchlist tickers and persists structured JSON/CSV via `src/collectors/save_catalysts.py`.

2. **Stage 2 — Quantitative Stock Screening**
   - `python src/screener/trend_screener.py --universe watchlist` (or `--universe full_db`):
     - Market Cap: 10億 – 100,000億 (`1e9` – `1e13`)
     - Trend Alignment: `Close > MA50`, `MA50 > MA150`, `MA150 > MA200`
     - Liquidity Filter: Filters out low 20-day average daily turnover stocks
   - Outputs `data/screening/candidates_YYYY-MM-DD.csv` and `.json`.

3. **Stage 3 — Multi-Agent Parallel Analysis & Backtesting**
   - Trigger the Antigravity dynamic workflow using `run_workflow`:
     ```python
     run_workflow(
         ScriptPath="<PROJECT_ROOT>/workflows/daily_research_workflow.py",
         Cwd="<PROJECT_ROOT>",
         Description="Institutional 3-stage daily quant research pipeline",
         Args={
             "markets": ["US", "HK"],
             "universe": "watchlist",
             "skip_collect": False,
             "skip_browser": False,
         },
     )
     ```
   - Fans out two parallel agents per candidate stock:
     - **Quant Backtest Analyst**: Evaluates Win Rate, Max Drawdown, Sharpe Ratio, and ATR-based Entry/Target/Stop-Loss levels from `src/backtest/engine.py`.
     - **Earnings & Fundamental Risk Auditor**: Checks 14-day earnings proximity, ex-dividend dates, ratios, orderbook spread, and news catalysts.
   - **Chief Research Strategist**: Compiles `reports/daily_report_YYYY-MM-DD.md`.
