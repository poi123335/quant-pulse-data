---
name: quant-daily-pipeline
description: Institutional v5 US Barbell Asymmetric Debit Spread workflow (72 liquid US stocks & zero-earnings ETFs, 75% safe cash floor + 25% bidirectional Bull Call / Bear Put Debit Spreads with Max Profit > Max Loss, GTC +85% TP / -50% SL / 14-DTE roll discipline, 1-tap position tracker, and GitHub Actions cloud sync).
---

# Institutional US Barbell Convexity Desk (v5)

This skill documents the `v5` small-account (`<$10,000 USD`, default `$8,000`) US Barbell Asymmetric Options workflow.

## Architecture

1. **Stage 1 — 72-Asset US Stock & Liquid Macro/Sector ETF Collection**
   - `python src/collectors/run_collect.py --markets US --no-futu`: Collects 60 liquid US equities + 12 zero-earnings-risk ETFs (`SPY, QQQ, IWM, SMH, XLK, XLF, XLE, XLV, XLI, XLY, GLD, TLT`) + `^VIX` & `^TNX` benchmarks.
2. **Stage 2 — Bidirectional Cross-Sectional Factor Model (`v5_bidirectional_us_convexity`)**
   - `python src/screener/trend_screener.py --universe watchlist`: Identifies top `BULL_ALPHA` leaders (for `Bull Call Debit Spreads`) and bottom `BEAR_SHORT` structural breakdowns (for `Bear Put Debit Spreads`) with a 7-day pre-earnings embargo.
3. **Stage 3 — 100% Positive-Skew Debit Spread Desk (`v5_positive_skew_debit_only`)**
   - `python src/options/premium_scanner.py --all-us`: Completely bans short-premium strategies; constructs `Bull Call` & `Bear Put` Debit Spreads (`Max Profit >= 1.20x Max Loss`, `debit <= $240` for Tier 1) with slippage-adjusted fills, 3-year empirical touch POP, GTC `+85%` TP / `-50%` SL prices, and `14-DTE` roll dates.
4. **Stage 4 — 2-Year Walk-Forward $8,000 Barbell Backtester & Spread Basket Allocator**
   - `python src/backtest/engine.py --all-watchlist`: Simulates 75%+ T-bill cash + <=25% uncorrelated Debit Spreads over 504 trading days and builds today's optimal uncorrelated Barbell basket.
5. **Stage 5 & 6 — Automated Event Radar, 1-Tap Position Tracker UI & Cloud Sync**
   - `python src/collectors/auto_catalysts.py` & `python src/dashboard/build_dashboard.py`: Generates desktop & Android HTML/JSON with persistent `localStorage` 1-tap position tracking and daily exit/14-DTE roll alerts.
   - `.github/workflows/daily_premarket.yml`: Cloud-hosted GitHub Actions schedule at `08:30 America/New_York` Mon–Fri.
