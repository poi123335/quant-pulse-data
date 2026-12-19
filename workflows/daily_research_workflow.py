"""[LEGACY OPTIONAL v3 MULTI-AGENT WORKFLOW]
Note: The canonical production pipeline is the v5.2 US Barbell Convexity Desk
(`scripts/run_premarket_pipeline.ps1` / `.github/workflows/daily_premarket.yml`).
This file is retained solely as an optional Antigravity multi-agent equity report workflow.

Run via Antigravity's `run_workflow` tool:
  run_workflow(
      ScriptPath="C:/Users/Hoff/.gemini/antigravity/scratch/quant-research-pipeline/workflows/daily_research_workflow.py",
      Cwd="C:/Users/Hoff/.gemini/antigravity/scratch/quant-research-pipeline",
      Description="Institutional 3-stage daily quant screening, backtest & research report",
      Args={"markets": ["US", "HK"], "universe": "watchlist", "skip_collect": False, "skip_browser": False}
  )
"""
from __future__ import annotations

import asyncio
import csv
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

PROJECT_DIR = Path.cwd()
RUN_DATE = (args.get("date") if "args" in dir() and isinstance(args, dict) else None) or datetime.now().strftime("%Y-%m-%d")
MARKETS = (args.get("markets") if "args" in dir() and isinstance(args, dict) else None) or ["US", "HK"]
UNIVERSE = (args.get("universe") if "args" in dir() and isinstance(args, dict) else None) or "watchlist"
SKIP_COLLECT = bool(args.get("skip_collect", False)) if "args" in dir() and isinstance(args, dict) else False
SKIP_BROWSER = bool(args.get("skip_browser", False)) if "args" in dir() and isinstance(args, dict) else False
CATALYST_SCOPE = (args.get("catalyst_scope") if "args" in dir() and isinstance(args, dict) else None) or "candidates_and_nearmiss"
PYTHON_EXE = (
    (args.get("python_exe") if "args" in dir() and isinstance(args, dict) else None)
    or shutil.which("python")
    or sys.executable
)


async def run_py(script_rel: str, cli_args: list[str]) -> str:
    proc = await asyncio.create_subprocess_exec(
        PYTHON_EXE,
        str(PROJECT_DIR / script_rel),
        *cli_args,
        cwd=str(PROJECT_DIR),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"{script_rel} failed (exit {proc.returncode}):\n{err_text}\n{out_text}")
    return out_text


CATALYST_SCHEMA = {
    "type": "object",
    "properties": {
        "catalysts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "earnings_date": {"type": ["string", "null"]},
                    "ex_dividend_date": {"type": ["string", "null"]},
                    "dividend_amount": {"type": ["string", "null"]},
                    "major_news": {"type": "array", "items": {"type": "string"}},
                    "risk_flags": {"type": "array", "items": {"type": "string"}},
                    "summary": {"type": "string"},
                    "sources": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["symbol", "summary", "major_news", "risk_flags"],
            },
        }
    },
    "required": ["catalysts"],
}

BACKTEST_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "symbol": {"type": "string"},
        "win_rate_pct": {"type": "number"},
        "max_drawdown_pct": {"type": "number"},
        "sharpe_ratio": {"type": "number"},
        "profit_factor": {"type": "number"},
        "suggested_entry": {"type": ["number", "null"]},
        "suggested_target": {"type": ["number", "null"]},
        "suggested_stop_loss": {"type": ["number", "null"]},
        "risk_reward_ratio": {"type": ["number", "null"]},
        "quant_grade": {"type": "string", "enum": ["A", "B", "C", "REJECT"]},
        "quant_commentary": {"type": "string"},
    },
    "required": [
        "symbol",
        "win_rate_pct",
        "max_drawdown_pct",
        "sharpe_ratio",
        "quant_grade",
        "quant_commentary",
    ],
}

RISK_AUDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "symbol": {"type": "string"},
        "earnings_within_14d": {"type": "boolean"},
        "ex_dividend_soon": {"type": "boolean"},
        "risk_level": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]},
        "bull_case_2_points": {"type": "array", "items": {"type": "string"}},
        "bear_case_2_points": {"type": "array", "items": {"type": "string"}},
        "invalidation_rule": {"type": "string"},
        "action": {"type": "string", "enum": ["BUY", "WATCH", "AVOID"]},
        "key_catalysts": {"type": "array", "items": {"type": "string"}},
        "risk_flags": {"type": "array", "items": {"type": "string"}},
        "position_sizing_note": {"type": "string"},
        "fundamental_summary": {"type": "string"},
    },
    "required": [
        "symbol",
        "earnings_within_14d",
        "risk_level",
        "bull_case_2_points",
        "bear_case_2_points",
        "invalidation_rule",
        "action",
        "risk_flags",
        "fundamental_summary",
    ],
}

REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "report_path": {"type": "string"},
        "top_picks": {"type": "array", "items": {"type": "string"}},
        "executive_summary": {"type": "string"},
    },
    "required": ["report_path", "top_picks", "executive_summary"],
}


# ==============================================================================
# PHASE 1: Market Data Collection (OHLCV + Fundamentals + HK Orderbook)
# ==============================================================================
phase("Stage 1: Market Data Collection")
log(f"Starting institutional daily pipeline for {RUN_DATE} (markets={MARKETS}, universe={UNIVERSE})")

if SKIP_COLLECT:
    log("Using freshly collected SQLite/CSV market data (skip_collect=True).")
else:
    log("Running US yfinance + HK Futu OpenAPI data collection...")
    collect_output = await run_py("src/collectors/run_collect.py", ["--markets", *MARKETS])
    log(f"Stage 1 market collection complete: {collect_output[:300]}")


# ==============================================================================
# PHASE 2: Quantitative Stock Screening
# ==============================================================================
phase("Stage 2: Quantitative Stock Screening")
screen_stdout = await run_py(
    "src/screener/trend_screener.py",
    ["--universe", UNIVERSE, "--markets", *MARKETS, "--date", RUN_DATE],
)
screen_summary = json.loads(screen_stdout)
candidates = screen_summary.get("candidates", [])

# Read full screening diagnostics to identify near-miss setups & breadth
full_rows: list[dict] = []
full_csv_path = Path(screen_summary["full_csv"])
if full_csv_path.exists():
    with full_csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        full_rows = list(csv.DictReader(f))

near_miss = [
    r for r in full_rows
    if str(r.get("passed", "")).lower() == "false"
    and r.get("fail_reasons", "").count(";") == 0
    and r.get("fail_reasons", "").strip() != ""
]

log(
    f"Screened {screen_summary['total_scanned']} stocks -> "
    f"{screen_summary['total_passed']} passed, {len(near_miss)} near-miss (1 condition away)."
)

# Determine symbols for Browser Agent Catalyst & News Scan
if CATALYST_SCOPE == "all_watchlist":
    scan_targets = [{"symbol": r["symbol"], "market": r["market"], "name": r["name"]} for r in full_rows]
else:
    target_syms = [c["symbol"] for c in candidates] + [r["symbol"] for r in near_miss[:2]]
    target_set = list(dict.fromkeys(target_syms))
    row_lookup = {r["symbol"]: r for r in full_rows}
    scan_targets = [
        {"symbol": s, "market": row_lookup[s]["market"], "name": row_lookup[s]["name"]}
        for s in target_set
        if s in row_lookup
    ]


# ==============================================================================
# PHASE 3: Parallel Catalyst Browser Scan + Historical Backtest + Risk Audit
# ==============================================================================
phase("Stage 3: Multi-Agent Catalyst Scan, Backtesting & Risk Audit")

async def _run_browser_catalyst_scan() -> dict:
    if SKIP_BROWSER or not scan_targets:
        log("Skipping Browser Agent catalyst scan.")
        return {"catalysts": []}
    target_json = json.dumps(scan_targets, ensure_ascii=False, indent=2)
    prompt = f"""You are the Catalyst & News Monitoring Coordinator for date {RUN_DATE}.
Scan upcoming earnings release dates, ex-dividend dates, dividend amounts, and top recent major news for these specific focus stocks:

{target_json}

Instructions:
1. Prefer delegating live page inspection to the `browser` subagent (Model="flash") on Yahoo Finance (https://finance.yahoo.com/quote/<TICKER>) or StockAnalysis / AAStocks (for HK stocks). If any site is blocked or unreachable in the browser, you may supplement with `search_web` so no stock is left blank.
2. For each stock, extract:
   - `earnings_date` (YYYY-MM-DD or approximate window / null)
   - `ex_dividend_date` (YYYY-MM-DD or null) and `dividend_amount`
   - `major_news` (top 2-3 material headlines relevant to price/fundamentals)
   - `risk_flags` (e.g., "earnings_within_14d", "ex_div_soon", "regulatory_risk", "guidance_watch")
   - `summary` (concise Traditional Chinese summary)
   - `sources` (URLs or source names verified)
3. Return the structured JSON object via `finish`."""
    return await agent(
        prompt=prompt,
        schema=CATALYST_SCHEMA,
        role="Browser Catalyst Scanner",
        type_name="self",
        model="flash",
    )


async def _run_backtest_engine() -> dict:
    bt_symbols = list(dict.fromkeys([c["symbol"] for c in candidates] + [r["symbol"] for r in near_miss[:2]]))
    if not bt_symbols:
        return {"results": []}
    bt_stdout = await run_py(
        "src/backtest/engine.py",
        ["--symbols", *bt_symbols, "--date", RUN_DATE],
    )
    return json.loads(bt_stdout)


# Run Browser Catalyst Scanner and Quantitative Backtest Engine concurrently!
catalyst_output, bt_payload = await asyncio.gather(_run_browser_catalyst_scan(), _run_backtest_engine())

catalysts_dir = PROJECT_DIR / "data" / "catalysts"
catalysts_dir.mkdir(parents=True, exist_ok=True)
catalyst_raw_path = catalysts_dir / f"catalysts_raw_{RUN_DATE}.json"
catalyst_raw_path.write_text(json.dumps(catalyst_output, ensure_ascii=False, indent=2), encoding="utf-8")
if catalyst_output.get("catalysts"):
    await run_py("src/collectors/save_catalysts.py", ["--input", str(catalyst_raw_path), "--date", RUN_DATE])
    log(f"Saved {len(catalyst_output['catalysts'])} catalyst records to SQLite & CSV.")

bt_map = {r["symbol"]: r for r in bt_payload.get("results", [])}
cat_map = {c["symbol"]: c for c in catalyst_output.get("catalysts", [])}


async def analyze_candidate(cand: dict) -> dict:
    sym = cand["symbol"]
    bt_data = bt_map.get(sym, {})
    cat_data = cat_map.get(sym, {})

    quant_agent = agent(
        prompt=f"""You are an institutional Quantitative Backtest Analyst reviewing candidate {sym} ({cand.get('name', '')}) on {RUN_DATE}.

Screening Snapshot:
{json.dumps(cand, ensure_ascii=False, indent=2)}

Historical Strategy Backtest Output (Close > MA50 > MA150 > MA200 with ATR Stop & R:R Take Profit):
{json.dumps(bt_data, ensure_ascii=False, indent=2)}

Evaluate:
1. Statistical edge based on Win Rate, Maximum Drawdown, Sharpe Ratio, and Profit Factor.
2. Whether the current extension above MA50 ({cand.get('pct_above_ma50')}%) is actionable or overextended.
3. Validate the suggested Entry, Target, and Stop-Loss levels (refine if needed based on MA50 support and ATR).
4. Assign a quant_grade (A / B / C / REJECT) and concise Traditional Chinese commentary.""",
        schema=BACKTEST_REVIEW_SCHEMA,
        role=f"Quant Backtest: {sym}",
        model="flash",
    )

    risk_agent = agent(
        prompt=f"""You are the Institutional Risk Auditor & Adversarial Bull/Bear Debate Officer checking candidate {sym} ({cand.get('name', '')}) on {RUN_DATE}.

Strict Institutional Guardrails (Backtest-Verified v3 Rules):
- NEVER fabricate numbers or predict prices from memory. Cite ONLY exact numbers from the provided point-in-time data below.
- DO NOT reject strong multi-factor trend setups merely due to a single overbought oscillator; evaluate holistically via the S4 4-dimension score (mf_score={cand.get('mf_score')}, Trend 30% + Momentum 25% + Mean Reversion 25% + Volatility 20%) and S5 dip status (dip_signal={cand.get('dip_signal')}, RSI14={cand.get('rsi14')}).
- MANDATORY 14-DAY EARNINGS VETO: If earnings release is within 14 calendar days, you MUST flag `earnings_within_14d=true`, add `"HIGH_EVENT_RISK"` to `risk_flags`, set `risk_level="HIGH"`, and set `action="AVOID"` or `"WATCH"` (never `"BUY"` ahead of earnings).

Screening & Multi-Factor Snapshot:
{json.dumps(cand, ensure_ascii=False, indent=2)}

Historical Backtest Snapshot (3.0x ATR stop-loss & buffered MA50 exit):
{json.dumps(bt_data, ensure_ascii=False, indent=2)}

Catalyst & News Scan (from Browser Agent):
{json.dumps(cat_data, ensure_ascii=False, indent=2)}

Also check `data/csv/fundamentals_latest.csv` (and `data/csv/orderbook/{sym}_latest.json` if it exists for HK stocks) if you need extra fundamental ratios or orderbook spread/imbalance data.

Required Adversarial Output (Traditional Chinese):
1. `bull_case_2_points`: Exactly 2 strongest quantified bullish arguments (citing exact metrics).
2. `bear_case_2_points`: Exactly 2 most fatal quantified bearish/event risks (countering sycophancy bias).
3. `invalidation_rule`: Explicit exit/invalidation price or condition (anchored to 3.0x ATR stop or MA50 break).
4. `action` (`BUY` / `WATCH` / `AVOID`), `risk_level` (`LOW` / `MEDIUM` / `HIGH`), `position_sizing_note`, and concise `fundamental_summary`.""",
        schema=RISK_AUDIT_SCHEMA,
        role=f"Risk & Debate Officer: {sym}",
        model="flash",
    )

    quant_res, risk_res = await asyncio.gather(quant_agent, risk_agent)
    return {"candidate": cand, "quant": quant_res, "risk": risk_res}


analyses = await parallel(candidates, analyze_candidate) if candidates else []
log(f"Completed parallel backtest + risk audits for {len(analyses)} passing candidate(s).")


# ==============================================================================
# PHASE 4: Chief Strategist Daily Research Report Synthesis
# ==============================================================================
phase("Stage 4: Daily Research Report Generation")
report_path = str(PROJECT_DIR / "reports" / f"daily_report_{RUN_DATE}.md")

near_miss_context = [
    {
        "screening": r,
        "backtest": bt_map.get(r["symbol"]),
        "catalyst": cat_map.get(r["symbol"]),
    }
    for r in near_miss[:3]
]

report_res = await agent(
    prompt=f"""You are the Chief Research Strategist at a quantitative equity desk.
Write today's institutional daily research report in Traditional Chinese (Hong Kong professional financial style) and save it to:
`{report_path}`

Inputs:
- Run Date: {RUN_DATE}
- Screening Summary: Total Scanned = {screen_summary['total_scanned']}, Passed = {screen_summary['total_passed']}, Oversold Dip Radar = {screen_summary.get('total_oversold_radar', 0)}, Near-Miss = {len(near_miss)}
- S5 Oversold Mean-Reversion Dip Radar (2Y Backtest: 69.4% Win Rate, -7.7% MDD):
{json.dumps(screen_summary.get('oversold_radar', []), ensure_ascii=False, indent=2)}
- S4 Top Multi-Factor Leaders (2Y Backtest: +55.3%, PF 2.01):
{json.dumps(screen_summary.get('top_mf_leaders', [])[:8], ensure_ascii=False, indent=2)}
- Full Watchlist Breadth Rows:
{json.dumps(full_rows, ensure_ascii=False, indent=2)}
- Passing Candidates Multi-Agent Analyses (Quant Backtest + Earnings/Risk Audit):
{json.dumps(analyses, ensure_ascii=False, indent=2)}
- Near-Miss Watchlist Context (1 condition away from trigger):
{json.dumps(near_miss_context, ensure_ascii=False, indent=2)}

Required Report Sections:
1. **執行摘要 (Executive Summary)**: Market breadth across US & HK watchlist, passing setup count, top conviction action plan.
2. **達標候選股總覽表 (Candidate Trade Plan Matrix)**: Markdown table with columns:
   代號 | 市場 | 現價 | 市值(億) | 勝率 | 最大回撤 | 夏普比率 | 量化評級 | 風險評級 | 建議進場價 | 目標價 | 止蝕位 | 盈虧比
3. **達標個股深度研究 (Per-Stock Institutional Deep Dive)**: For each passing candidate:
   - 技術結構（Close / MA50 / MA150 / MA200 與 52 週高位距離）
   - 歷史策略回測表現（勝率、最大回撤、夏普比率、盈虧比及量化評級）
   - 業績催化劑與基本面風險核對（業績日、除淨日、重大新聞、風險旗標與倉位建議）
   - 交易執行計劃（進場價、目標價、止蝕位與風控邏輯）
4. **觀察名單廣度與準達標股追蹤 (Watchlist Breadth & Near-Miss Radar)**:
   - Full 12-stock screening diagnostic table (showing why non-passing stocks were filtered)
   - Highlight the near-miss stocks (only 1 condition away, e.g., slight dip below MA50) with their catalyst notes and breakout trigger levels.
5. **流程狀態與風險披露 (Pipeline Status & Disclaimer)**

Use `write_file` with Overwrite=true to write `{report_path}`, then call `finish`.""",
    schema=REPORT_SCHEMA,
    role="Chief Research Strategist",
)

log(f"Daily research report generated: {report_res['report_path']}")
print(json.dumps(report_res, ensure_ascii=False, indent=2))
