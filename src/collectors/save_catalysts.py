"""Persists structured Catalyst & News JSON outputs (produced by Browser Agent) into SQLite & CSV."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import load_settings, resolve_path
from src.storage.db import QuantStorage


def save_catalysts_payload(payload: list[dict], settings: dict, scan_date: str | None = None) -> Path:
    date_str = scan_date or datetime.now().strftime("%Y-%m-%d")
    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )
    catalysts_dir = resolve_path(settings, "catalysts_dir")
    catalysts_dir.mkdir(parents=True, exist_ok=True)

    normalized: list[dict] = []
    for item in payload:
        rec = dict(item)
        rec.setdefault("scan_date", date_str)
        storage.upsert_catalyst(rec)
        normalized.append(rec)

    json_out = catalysts_dir / f"catalysts_{date_str}.json"
    json_out.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")

    flat_rows = [
        {
            "symbol": r.get("symbol"),
            "scan_date": r.get("scan_date"),
            "earnings_date": r.get("earnings_date"),
            "ex_dividend_date": r.get("ex_dividend_date"),
            "dividend_amount": r.get("dividend_amount"),
            "risk_flags": "; ".join(r.get("risk_flags", [])),
            "summary": r.get("summary", ""),
        }
        for r in normalized
    ]
    pd.DataFrame(flat_rows).to_csv(catalysts_dir / f"catalysts_{date_str}.csv", index=False, encoding="utf-8-sig")
    return json_out


def main() -> None:
    parser = argparse.ArgumentParser(description="Save Browser Agent catalyst scan JSON into SQLite and CSV.")
    parser.add_argument("--input", required=True, help="Path to catalyst JSON file")
    parser.add_argument("--config", default=None, help="Path to settings.json")
    parser.add_argument("--date", default=None, help="Scan date YYYY-MM-DD")
    args = parser.parse_args()

    settings = load_settings(args.config)
    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else raw.get("catalysts", [])
    out = save_catalysts_payload(items, settings, scan_date=args.date)
    print(f"Saved {len(items)} catalyst records to {out}")


if __name__ == "__main__":
    main()
