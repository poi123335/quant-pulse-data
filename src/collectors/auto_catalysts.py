"""Automated Corporate Event & Quantitative Risk Radar Generator (v5.2):
Deterministically synthesizes live upcoming Earnings Dates, Ex-Dividend Dates, Macro Regime warnings,
and top quantitative Alpha / Overextension warnings across the 72 US equities & ETFs so daily cloud &
local runs NEVER suffer from stale manual countdowns or legacy HK/short-premium text.
"""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import sys
from typing import Any

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import load_settings, resolve_path
from src.regime.macro_regime import evaluate_live_macro_regime
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_csv, atomic_write_json, get_logger, safe_read_csv

LOG = get_logger("collectors.auto_catalysts")


def build_auto_catalysts(settings: dict[str, Any], run_date: str | None = None) -> list[dict[str, Any]]:
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")
    today_dt = datetime.strptime(date_str, "%Y-%m-%d")

    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )
    funda_df = safe_read_csv(resolve_path(settings, "csv_dir") / "fundamentals_latest.csv", logger=LOG)
    sc_df = safe_read_csv(resolve_path(settings, "screening_dir") / f"screening_full_{date_str}.csv", logger=LOG)
    sc_map = {str(r["symbol"]): r.to_dict() for _, r in sc_df.iterrows()} if not sc_df.empty else {}

    max_overext = float(settings.get("screening", {}).get("max_overextension_above_ma50_pct", 10.0))
    regime = evaluate_live_macro_regime(storage)
    events: list[tuple[int, dict[str, Any]]] = []

    # 1) Macro Regime Radar Card (always #1 so portfolio manager sees macro posture first)
    events.append(
        (
            0,
            {
                "symbol": "MACRO/SPY",
                "scan_date": date_str,
                "earnings_date": None,
                "ex_dividend_date": None,
                "dividend_amount": f"VIX {regime['vix']} · 10Y美債 {regime['tnx_yield']}%",
                "major_news": [
                    f"美股政權：{regime['regime_label_zh']}（建議期權預算上限 {regime['target_exposure_pct']}%，目標組合波幅 {regime['target_vol_pct']}%）",
                    f"基準表現：SPY 距 MA50 {regime['spy_vs_ma50_pct']:+.2f}% / 距 MA200 {regime['spy_vs_ma200_pct']:+.2f}% · QQQ 距 MA50 {regime['qqq_vs_ma50_pct']:+.2f}% · VIX20日比 {regime['vix_ratio20']:.2f}x",
                    regime["playbook_zh"],
                ],
                "risk_flags": [
                    f"regime_{regime['us_regime'].lower()}",
                    f"vix_{regime['vix']}",
                ],
                "summary": regime["playbook_zh"],
                "sources": ["CBOE VIX", "NYSE/Nasdaq Benchmark Engine v5.4"],
            },
        )
    )

    # 1b) FOMC & Bond Yield Shock Radar Card
    if regime.get("next_fomc_date") or regime.get("rate_regime"):
        fomc_d = regime.get("next_fomc_date") or "TBD"
        fomc_days = regime.get("days_to_fomc")
        tnx_y = regime.get("tnx_yield", 0.0)
        irx_y = regime.get("irx_yield", 0.0)
        tnx_5d = regime.get("tnx_5d_chg_bps", 0.0)
        tnx_1d = regime.get("tnx_1d_chg_bps", 0.0)
        events.append(
            (
                1,
                {
                    "symbol": "MACRO/FOMC",
                    "scan_date": date_str,
                    "earnings_date": fomc_d if fomc_d != "TBD" else None,
                    "ex_dividend_date": None,
                    "dividend_amount": f"10Y {tnx_y}% (5日 {tnx_5d:+.0f}bps) · 短債息 {irx_y}%",
                    "major_news": [
                        f"利率狀態：{regime.get('rate_label_zh', '平穩')}（單日 {tnx_1d:+.0f}bps / 5日 {tnx_5d:+.0f}bps / 15日 {regime.get('tnx_15d_chg_bps', 0.0):+.0f}bps）",
                        f"下次議息：{fomc_d}（{regime.get('next_fomc_label', 'FOMC')}，倒數 {fomc_days} 日）",
                        regime.get("rate_summary_zh", ""),
                    ],
                    "risk_flags": [
                        str(regime.get("rate_regime", "RATE_STABLE")).lower(),
                        *(["fomc_window"] if regime.get("fomc_window") else []),
                    ],
                    "summary": regime.get("rate_summary_zh", ""),
                    "sources": ["Federal Reserve FOMC Calendar", "Yahoo Finance ^TNX / ^IRX"],
                },
            )
        )

    if not funda_df.empty:
        for _, f in funda_df.iterrows():
            sym = str(f.get("symbol", ""))
            if not sym or str(f.get("market", "")).upper() != "US":
                continue
            sc = sc_map.get(sym, {})
            if not sc:
                continue
            is_etf = bool(sc.get("is_etf", False))
            earn_str = None if is_etf else (str(f.get("next_earnings_date"))[:10] if pd.notna(f.get("next_earnings_date")) else None)
            ex_str = str(f.get("ex_dividend_date"))[:10] if pd.notna(f.get("ex_dividend_date")) else None
            div_y = float(f.get("dividend_yield")) if pd.notna(f.get("dividend_yield")) else None
            # yfinance `dividendYield` is already in percentage points (e.g. 0.20 = 0.20%, 2.43 = 2.43%)
            div_txt = f"股息率 {div_y:.2f}%" if (div_y is not None and div_y > 0) else "無派息/待定"

            days_to_earn = None
            if earn_str and len(earn_str) == 10 and earn_str != "None":
                try:
                    days_to_earn = (datetime.strptime(earn_str, "%Y-%m-%d") - today_dt).days
                except ValueError:
                    days_to_earn = None

            days_to_ex = None
            if ex_str and len(ex_str) == 10 and ex_str != "None":
                try:
                    days_to_ex = (datetime.strptime(ex_str, "%Y-%m-%d") - today_dt).days
                except ValueError:
                    days_to_ex = None

            alpha_pct = float(sc.get("alpha_percentile", 50.0)) if pd.notna(sc.get("alpha_percentile")) else 50.0
            p50 = float(sc.get("pct_above_ma50", 0.0)) if pd.notna(sc.get("pct_above_ma50")) else 0.0
            passed = bool(sc.get("passed", False))

            # A) Imminent Earnings Alert (0 to 18 days away)
            if days_to_earn is not None and 0 <= days_to_earn <= 18:
                embargo = days_to_earn <= 5
                flags = ["earnings_embargo_5d", "high_event_volatility"] if embargo else [f"earnings_in_{days_to_earn}d"]
                headline = (
                    f"【業績禁入期・倒數 {days_to_earn} 日】將於 {earn_str} 公布業績！v5.2 風控已自動凍結新開期權價差。"
                    if embargo
                    else f"【業績預警・倒數 {days_to_earn} 日】預計於 {earn_str} 公布業績，正偏度買方價差（Bull Call / Bear Put）須避開跨越該日期的合約。"
                )
                events.append(
                    (
                        1 if embargo else 3,
                        {
                            "symbol": sym,
                            "scan_date": date_str,
                            "earnings_date": earn_str,
                            "ex_dividend_date": ex_str,
                            "dividend_amount": div_txt,
                            "major_news": [
                                headline,
                                f"目前橫截面 Alpha 分位 {alpha_pct:.0f}/99 · 距 MA50 {p50:+.2f}%",
                            ],
                            "risk_flags": flags,
                            "summary": headline,
                            "sources": ["yfinance Corporate Calendar"],
                        },
                    )
                )
                continue

            # B) Upcoming Ex-Dividend Alert (0 to 12 days away)
            if days_to_ex is not None and 0 <= days_to_ex <= 12:
                events.append(
                    (
                        4,
                        {
                            "symbol": sym,
                            "scan_date": date_str,
                            "earnings_date": earn_str,
                            "ex_dividend_date": ex_str,
                            "dividend_amount": div_txt,
                            "major_news": [
                                f"將於 {days_to_ex} 日後（{ex_str}）除淨（{div_txt}）；若有價內 Short Call 須留意除淨前夕提早被行權風險（Early Assignment）。",
                                f"橫截面 Alpha 分位 {alpha_pct:.0f}/99 · 距 MA50 {p50:+.2f}%",
                            ],
                            "risk_flags": [f"ex_dividend_in_{days_to_ex}d"],
                            "summary": f"{ex_str} 除淨（倒數 {days_to_ex} 日），注意 Short Call 提早行權檢查。",
                            "sources": ["yfinance Dividend Calendar"],
                        },
                    )
                )
                continue

            # C) Top Institutional Alpha Leaders & Overextended Blow-off Warnings
            if passed and alpha_pct >= 88.0:
                res_z = float(sc.get("z_res_mom", 0.0)) if pd.notna(sc.get("z_res_mom")) else 0.0
                q_z = float(sc.get("z_quality", 0.0)) if pd.notna(sc.get("z_quality")) else 0.0
                events.append(
                    (
                        2,
                        {
                            "symbol": sym,
                            "scan_date": date_str,
                            "earnings_date": earn_str,
                            "ex_dividend_date": ex_str,
                            "dividend_amount": div_txt,
                            "major_news": [
                                f"【機構 Top Alpha 核心入選】橫截面排名第 {alpha_pct:.0f} 百分位（殘差動能 Z={res_z:+.2f} · 盈利質量 Z={q_z:+.2f}）",
                                f"股價距 MA50 {p50:+.2f}%（未超買過熱），下次業績日 {earn_str or '待定'} 無迫近跳空地雷。",
                            ],
                            "risk_flags": ["top_decile_alpha_long"],
                            "summary": f"橫截面 Alpha 分位 {alpha_pct:.0f}/99，兼具獨立超額殘差動能與高盈利質量。",
                            "sources": ["Cross-Sectional Factor Engine v5.2"],
                        },
                    )
                )
            elif p50 > max_overext:
                events.append(
                    (
                        5,
                        {
                            "symbol": sym,
                            "scan_date": date_str,
                            "earnings_date": earn_str,
                            "ex_dividend_date": ex_str,
                            "dividend_amount": div_txt,
                            "major_news": [
                                f"【超買過熱禁追警告】現價拋離 MA50 達 {p50:+.1f}%（超過 v5.2 +{max_overext:.0f}% 追高紅線），均值回歸風險極高，已自動剔除新開 Bull Call。",
                            ],
                            "risk_flags": ["overextended_ban_chase"],
                            "summary": f"拋離 MA50 {p50:+.1f}% 觸發超買風控紅線，嚴禁高位追入，宜待回調收斂。",
                            "sources": ["Risk Control Engine v5.2"],
                        },
                    )
                )

    events.sort(key=lambda x: x[0])
    records = [item for _, item in events[:14]]

    for rec in records:
        storage.upsert_catalyst(rec)
    out_dir = resolve_path(settings, "catalysts_dir")
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / f"catalysts_{date_str}.json", records)
    atomic_write_csv(pd.DataFrame(records), out_dir / f"catalysts_{date_str}.csv", index=False, encoding="utf-8-sig")
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-generate v4 corporate & macro risk catalysts.")
    parser.add_argument("--config", default=None)
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    recs = build_auto_catalysts(settings, run_date=args.date)
    print(f"Generated {len(recs)} v4 automated catalyst & risk records.")


if __name__ == "__main__":
    main()
