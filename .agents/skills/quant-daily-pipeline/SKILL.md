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

2. **Stage 2 — Quantitative Stock Screening (v3)**
   - `python src/screener/trend_screener.py --universe watchlist` (or `--universe full_db`):
     - Market Cap: 10億 – 100,000億 (`1e9` – `1e13`)
     - Trend Alignment: `Close > MA50`, `MA50 > MA150`, `MA150 > MA200`
     - Liquidity Filter: Filters out low 20-day average daily turnover stocks
     - **S4 Multi-Factor Composite Score** (`mf_score` in `[-1.0, +1.0]`: Trend 30% + Momentum 25% + Mean Reversion 25% + Volatility 20%) used as primary candidate ranking
     - **S5 Oversold Mean-Reversion Dip Radar** (`OVERSOLD_BUY`: `RSI14 < 32` & `Close <= BB_Lower`; `DIP_WATCH`: `RSI14 < 38` & `BB %B <= 0.15`)
   - Outputs `data/screening/candidates_YYYY-MM-DD.csv` and `.json`.

   - **Options Strategy Scanner v3** (`python src/options/premium_scanner.py --symbols ...`):
     - Auto-routes between **Bull Call Debit Spreads** (Max Profit > Max Loss, positive skew when `VRP < 1.05`) and **EV-Gated Credit Spreads / Iron Condors / Wheel** (requiring `VRP >= 1.05`, credit-to-width >= 28–30%, positive Managed EV under 50% TP / 1.0x SL, and zero earnings overlap).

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
     - **Risk & Adversarial Bull/Bear Debate Officer**: Enforces mandatory 14-day earnings veto (`HIGH_EVENT_RISK`), outputs 2 quantified bull points vs. 2 fatal bear risks (anti-sycophancy), explicit 3.0x ATR invalidation level, and `BUY / WATCH / AVOID` action.
   - **Chief Research Strategist**: Compiles `reports/daily_report_YYYY-MM-DD.md`.
