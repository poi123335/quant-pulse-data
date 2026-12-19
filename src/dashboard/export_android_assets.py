"""Exports self-contained Android WebView assets (`mobile_dashboard.html` + `seed_dashboard_data.json`)
by delegating directly to the canonical v5.2 `build_dashboard.export_dashboard` generator.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import load_settings
from src.dashboard.build_dashboard import export_dashboard


def export_android_assets(run_date: str | None = None) -> None:
    settings = load_settings()
    out = export_dashboard(settings, run_date=run_date)
    print(f"Exported unified v5.2 desktop & Android WebView assets via {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export v5.2 Android WebView assets.")
    parser.add_argument("--date", default=None)
    args = parser.parse_args()
    export_android_assets(run_date=args.date)

