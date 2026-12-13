---
name: quant-daily-pipeline
description: Institutional v4 automated quantitative equity & volatility desk workflow (Macro Regime state machine, Beta-stripped Skip-Month Residual Momentum & QARP cross-sectional factor model, zero-look-ahead Walk-Forward Risk-Parity Portfolio backtester, 60-stock slippage-net & empirical fat-tail options Vol Desk, and GitHub Actions cloud sync).
---

# Institutional Quant & Vol Desk Pipeline (v4)

This skill documents the `v4` institutional systematic workflow inside this workspace.

## Architecture

1. **Stage 1 — Equity & Macro Regime Data Collection**
   - `python src/collectors/run_collect.py --markets US HK`: Collects 70 liquid US/HK watchlist equities **plus 5 macro benchmarks** (`SPY`, `QQQ`, `VIX` -> `^VIX`, `TNX` -> `^TNX`, `2800.HK`) and fundamental quality/margin/calendar metrics into `data/quant_data.db` and `data/csv/`.
   - `src/regime/macro_regime.py`: Classifies US and HK markets into `RISK_ON` (95% target exposure), `NEUTRAL_CHOP` (68% exposure), or `RISK_OFF` (25% defensive exposure + 75% T-bill reserve) using Yang-Zhang 20d OHLC volatility, `VIX`, and 200-day structural trend.

2. **Stage 2 — Cross-Sectional Factor Model (`v4_cross_sectional_residual_qarp`)**
   - `python src/screener/trend_screener.py --universe watchlist --markets US HK`:
     - **Bans** lagging binary `Close > MA50 > MA150 > MA200` cutoffs.
     - **Pillar 1 (35%)**: OLS Beta-stripped **Skip-Month (12-1M & 6-1M) Residual Momentum Information Ratio** vs `SPY` / `2800.HK`.
     - **Pillar 2 (25%)**: **Quality-at-a-Reasonable-Price (QARP)** (`ROE`, `Operating/Gross Margin`, `Revenue Growth`, and `Earnings Yield` valuation anchor).
     - **Pillar 3 (25%)**: **Structural Trend & Pullback Timing** (rewards bases/pullbacks near `MA50`/`EMA21`; **bans** `>+16%` overextended top-chasing and enforces a mandatory **5-day Pre-Earnings Embargo**).
     - **Pillar 4 (15%)**: **Yang-Zhang Volatility Contraction (`YZ20/YZ60`) & Dollar-Turnover Liquidity**.

3. **Stage 3 — Walk-Forward Portfolio Backtester & Risk-Parity Allocator**
   - `python src/backtest/engine.py --all-watchlist`:
     - Runs a strict zero-look-ahead 2-year (504-trading-day) multi-asset Walk-Forward Portfolio Backtest vs `SPY` with 15 bps transaction/slippage costs and T-bill cash yield.
     - Allocates live target weights via **Inverse Yang-Zhang Volatility**, **60-day Pairwise Correlation De-duplication (`corr <= 0.78`)**, **Hard 25% Sector Cap**, **Hard 12% Single-Stock Cap**, and **Chandelier ATR Trailing Stops (`High20 - 2.8 * ATR14`)**.

4. **Stage 4 — Institutional Vol Desk Options Scanner (All 60 US Stocks)**
   - `python src/options/premium_scanner.py --all-us`:
     - Scans all 60 US stocks, enforcing tight Bid-Ask spread & Open Interest gates, pricing fills with realistic execution slippage (`sell_fill` / `buy_fill`) and deducting round-trip per-leg brokerage commissions.
     - Cross-validates Black-Scholes POP against **3-Year Empirical Fat-Tail Bootstrap POP (`emp_pop`)** and Yang-Zhang Forecast Volatility VRP.

5. **Stage 5 & 6 — Automated Event Radar, Unified Desktop/Mobile Workstation & Cloud Sync**
   - `python src/collectors/auto_catalysts.py` & `python src/dashboard/build_dashboard.py`: Builds `reports/dashboard_latest.html`, `reports/dashboard_data_latest.json`, and syncs `android-app/app/src/main/assets/mobile_dashboard.html`.
   - `.github/workflows/daily_premarket.yml`: Cloud-hosted GitHub Actions schedule running every weekday at `08:30 America/New_York` even when local PC is powered off.
