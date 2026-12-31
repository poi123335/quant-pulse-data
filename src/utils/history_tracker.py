"""Persistent Recommendation History Tracker for QuantPulse (TIER_1 & TIER_2 Audit Log).

Logs every TIER_1 and TIER_2 spread combination presented to the user, stamped with:
- Exact version (`v5.4`) + git short commit hash so we always know WHICH version suggested a trade
- Entry spot, option debit, GTC +65% TP, underlying structural stop-loss (`stock_sl`),
  close-only -40% option SL reference (`opt_sl_ref_sh`), macro regime, `^TNX` 5d yield shock,
  and countdown to next FOMC decision (`days_to_fomc`)
- Automatic mark-to-market status tracking on subsequent runs (`ACTIVE` / `TARGET_HIT` / `SL_BROKEN` / `ROLL_DUE` / `EXPIRED`)
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.regime.macro_regime import RATE_SENSITIVE_SECTORS, RATE_SENSITIVE_SYMBOLS
from src.utils.resilience import atomic_write_json, safe_read_json

HISTORY_REL_PATH = Path("reports") / "recommendation_history.json"
APP_VERSION = "v5.4"


def get_short_commit(repo_root: Path = PROJECT_ROOT) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", "ignore").strip() or "unknown"
    except Exception:
        return "unknown"


def compute_structural_stock_sl(
    spot: float,
    ma50: float | None,
    ma200: float | None,
    bt_sl: float | None,
    is_bull: bool,
) -> float:
    """Computes a clear closing-basis underlying structural stop-loss level."""
    if spot <= 0:
        return 0.0
    if is_bull:
        cands = [x for x in (ma200, bt_sl) if x is not None and 0 < float(x) < spot * 0.995]
        return round(max(cands), 2) if cands else round(spot * 0.95, 2)
    cands = [x for x in (ma50, ma200, bt_sl) if x is not None and float(x) > spot * 1.005]
    return round(min(cands), 2) if cands else round(spot * 1.05, 2)


def is_rate_sensitive(symbol: str, sector: str) -> bool:
    return symbol.upper() in RATE_SENSITIVE_SYMBOLS or (sector or "") in RATE_SENSITIVE_SECTORS


def _evaluate_entry_status(entry: dict[str, Any], live_spot: float | None, as_of_date: str) -> dict[str, Any]:
    out = dict(entry)
    spot_e = float(entry.get("entry_spot") or 0.0)
    is_bull = entry.get("payoff_type") == "DEBIT_BULL"
    cur_spot = float(live_spot) if (live_spot is not None and live_spot > 0) else float(entry.get("live_spot") or spot_e)
    out["live_spot"] = round(cur_spot, 2) if cur_spot > 0 else None

    if spot_e > 0 and cur_spot > 0:
        raw_pct = ((cur_spot - spot_e) / spot_e) * 100.0
        out["spot_chg_pct"] = round(raw_pct, 2)
        out["dir_spot_pct"] = round(raw_pct if is_bull else -raw_pct, 2)
    else:
        out["spot_chg_pct"] = 0.0
        out["dir_spot_pct"] = 0.0

    # Track worst/best price seen? Keep simple honest point-in-time evaluation vs levels
    exp = str(entry.get("expiry") or "")
    roll_d = str(entry.get("roll_exit_date") or "")
    sl_px = float(entry.get("stock_sl") or 0.0)
    short_k = float(entry.get("short_strike") or 0.0)

    status = "ACTIVE"
    if exp and as_of_date >= exp:
        status = "EXPIRED"
    elif (is_bull and sl_px > 0 and cur_spot <= sl_px) or (not is_bull and sl_px > 0 and cur_spot >= sl_px):
        status = "SL_BROKEN"
    elif (is_bull and short_k > 0 and cur_spot >= short_k * 0.996) or (not is_bull and short_k > 0 and cur_spot <= short_k * 1.004):
        status = "TARGET_HIT"
    elif roll_d and as_of_date >= roll_d:
        status = "ROLL_DUE"

    out["status"] = status
    out["last_checked"] = as_of_date
    return out


def update_recommendation_history(
    project_root: Path,
    run_date: str,
    options_data: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    target_portfolio: dict[str, Any],
    macro_regime: dict[str, Any],
    app_version: str = APP_VERSION,
    git_commit: str | None = None,
    max_entries: int = 300,
) -> list[dict[str, Any]]:
    hist_path = project_root / HISTORY_REL_PATH
    hist_path.parent.mkdir(parents=True, exist_ok=True)

    existing_bundle = safe_read_json(hist_path, default={})
    entries: list[dict[str, Any]] = list(existing_bundle.get("entries", [])) if isinstance(existing_bundle, dict) else []
    by_key: dict[str, dict[str, Any]] = {str(e.get("id")): e for e in entries if e.get("id")}

    row_map = {str(r.get("s")): r for r in rows}
    basket_syms = {str(a.get("symbol")) for a in (target_portfolio or {}).get("allocations", [])}
    commit_id = git_commit or get_short_commit(project_root)

    # 1) Append all TIER_1 & TIER_2 options recommendations from this run
    for o in options_data:
        tier = str(o.get("tier") or "")
        if tier not in ("TIER_1", "TIER_2"):
            continue
        sym = str(o.get("symbol") or "")
        legs = str(o.get("primary_legs") or "")
        if not sym or not legs:
            continue

        rec_id = f"{run_date}|{sym}|{tier}|{legs}"
        r_info = row_map.get(sym, {})
        spot = float(o.get("spot") or r_info.get("c") or 0.0)
        is_bull = o.get("primary_payoff_type") == "DEBIT_BULL"
        stock_sl = compute_structural_stock_sl(
            spot=spot,
            ma50=r_info.get("m50"),
            ma200=r_info.get("m200"),
            bt_sl=r_info.get("sl"),
            is_bull=is_bull,
        )
        sec = str(o.get("sector") or r_info.get("sec") or "")
        rec = {
            "id": rec_id,
            "run_date": run_date,
            "logged_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "app_version": app_version,
            "git_commit": commit_id,
            "symbol": sym,
            "name": str(o.get("name") or r_info.get("n") or sym),
            "sector": sec,
            "tier": tier,
            "in_basket": sym in basket_syms,
            "dir_aligned": bool(o.get("dir_aligned", False)),
            "payoff_type": str(o.get("primary_payoff_type") or ""),
            "strategy": str(o.get("rec_strategy") or ""),
            "legs": legs,
            "expiry": str(o.get("expiry") or ""),
            "dte": o.get("dte"),
            "roll_exit_date": str(o.get("roll_exit_date") or ""),
            "short_strike": o.get("primary_short_strike"),
            "long_strike": o.get("primary_long_strike"),
            "entry_spot": round(spot, 2),
            "entry_debit_sh": o.get("primary_debit_sh"),
            "debit_usd": round(float(o.get("primary_capital_1c") or 0.0), 0),
            "max_profit_usd": round(float(o.get("primary_credit_1c") or 0.0), 0),
            "rr_ratio": o.get("primary_rr_ratio"),
            "tp_sh": o.get("primary_gtc_tp_sh"),
            "opt_sl_ref_sh": o.get("primary_gtc_sl_sh"),
            "stock_sl": stock_sl,
            "ev_1c": o.get("primary_ev_1c"),
            "rn_ev_1c": o.get("primary_rn_ev_1c"),
            "emp_ev_1c": o.get("primary_emp_ev_1c"),
            "wr_pct": o.get("primary_emp_touch_pop"),
            "spread_pct": o.get("primary_spread_pct"),
            "quote_source": str(o.get("quote_source") or ""),
            "regime": str(macro_regime.get("us_regime") or ""),
            "vix": macro_regime.get("vix"),
            "tnx_yield": macro_regime.get("tnx_yield"),
            "tnx_5d_chg_bps": macro_regime.get("tnx_5d_chg_bps"),
            "rate_regime": str(macro_regime.get("rate_regime") or ""),
            "next_fomc_date": macro_regime.get("next_fomc_date"),
            "days_to_fomc": macro_regime.get("days_to_fomc"),
            "rate_sensitive": is_rate_sensitive(sym, sec),
            "live_spot": round(spot, 2),
            "spot_chg_pct": 0.0,
            "dir_spot_pct": 0.0,
            "status": "ACTIVE",
            "last_checked": run_date,
        }
        if rec_id not in by_key:
            by_key[rec_id] = rec
        else:
            # Refresh metadata only if we upgraded from premarket fallback to live_nbbo
            prev = by_key[rec_id]
            if prev.get("quote_source") != "live_nbbo" and rec["quote_source"] == "live_nbbo":
                by_key[rec_id] = rec

    # 2) Mark-to-market ALL historical entries against latest prices
    updated: list[dict[str, Any]] = []
    for e in by_key.values():
        sym = str(e.get("symbol") or "")
        live_spot = row_map[sym].get("c") if sym in row_map else None
        updated.append(_evaluate_entry_status(e, live_spot, run_date))

    updated.sort(key=lambda x: (str(x.get("run_date") or ""), 0 if x.get("in_basket") else (1 if x.get("tier") == "TIER_1" else 2), str(x.get("symbol") or "")), reverse=True)
    # Fix inner tier sorting so same day shows in_basket / TIER_1 first!
    updated.sort(key=lambda x: (str(x.get("run_date") or "")), reverse=True)
    trimmed = updated[:max_entries]

    bundle = {
        "updated_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "app_version": app_version,
        "count": len(trimmed),
        "entries": trimmed,
    }
    atomic_write_json(hist_path, bundle)
    return trimmed


def backfill_from_git(project_root: Path = PROJECT_ROOT, since: str = "2026-12-15") -> int:
    """Retroactively seeds recommendation_history.json from git commits containing dashboard_data_latest.json."""
    commits_raw = subprocess.check_output(
        ["git", "-C", str(project_root), "log", "--reverse", f"--since={since}", "--format=%h %s"],
        stderr=subprocess.DEVNULL,
    ).decode("utf-8", "ignore").splitlines()
    count_commits = 0
    for line in commits_raw:
        if not line.strip():
            continue
        h = line.split()[0]
        try:
            raw = subprocess.check_output(
                ["git", "-C", str(project_root), "show", f"{h}:reports/dashboard_data_latest.json"],
                stderr=subprocess.DEVNULL,
            ).decode("utf-8", "ignore")
            d = json.loads(raw)
        except Exception:
            continue
        rd = str(d.get("run_date") or "")
        opts = d.get("options") or []
        if not rd or not opts:
            continue
        update_recommendation_history(
            project_root=project_root,
            run_date=rd,
            options_data=opts,
            rows=d.get("rows") or [],
            target_portfolio=d.get("target_portfolio") or {},
            macro_regime=d.get("macro_regime") or {},
            app_version=str(d.get("model_version") or "legacy"),
            git_commit=h,
        )
        count_commits += 1
    return count_commits


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="QuantPulse Recommendation History Tracker")
    ap.add_argument("--backfill-git", action="store_true")
    ap.add_argument("--since", default="2026-12-15")
    args = ap.parse_args()
    if args.backfill_git:
        n = backfill_from_git(PROJECT_ROOT, since=args.since)
        hp = PROJECT_ROOT / HISTORY_REL_PATH
        data = safe_read_json(hp, default={})
        print(f"Backfilled from {n} git snapshots -> {data.get('count', 0)} TIER_1/TIER_2 entries in {hp}")
