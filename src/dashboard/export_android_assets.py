"""Exports self-contained Android WebView assets (`mobile_dashboard.html` + `seed_dashboard_data.json`)
from the shared `HTML_TEMPLATE` and `dashboard_data_latest.json`.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.dashboard.build_dashboard import HTML_TEMPLATE
from src.utils.resilience import atomic_write_text

MOBILE_THEME_CSS = """
  <style>
    :root {
      --background: #0b1120;
      --card: #111827;
      --card-border: #1f2937;
      --border: #1f2937;
      --foreground: #f3f4f6;
      --muted-foreground: #9ca3af;
      --primary: #3b82f6;
      --primary-foreground: #ffffff;
      --secondary: #1f2937;
      --secondary-foreground: #e5e7eb;
      --success: #10b981;
      --warning: #f59e0b;
      --error: #ef4444;
      --chart-1: #3b82f6;
      --chart-2: #f59e0b;
      --chart-3: #a855f7;
      --chart-4: #06b6d4;
    }
    html, body {
      background-color: #0b1120;
      color: #f3f4f6;
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      -webkit-tap-highlight-color: transparent;
    }
  </style>
"""

BRIDGE_LOADER_JS = """    let DATA = window.QuantBridge
      ? JSON.parse(window.QuantBridge.getDashboardJson())
      : { run_date: "offline", rows: [], series: {}, equity: {}, trades: {}, catalysts: [], options: [] };
    let ROWS = DATA.rows;
    let SERIES = DATA.series;
    let EQUITY = DATA.equity;
    let TRADES = DATA.trades;
    let CATALYSTS = DATA.catalysts;
    let OPTIONS = DATA.options || [];

    window.reloadFromBridge = function() {
      if (!window.QuantBridge) return;
      DATA = JSON.parse(window.QuantBridge.getDashboardJson());
      ROWS = DATA.rows;
      SERIES = DATA.series;
      EQUITY = DATA.equity;
      TRADES = DATA.trades;
      CATALYSTS = DATA.catalysts;
      OPTIONS = DATA.options || [];
      document.getElementById("sectorFilter").innerHTML = '<option value="ALL">全部板塊</option>';
      document.getElementById("symbolSelect").innerHTML = '';
      document.getElementById("btSymbolSelect").innerHTML = '';
      renderKPIs();
      renderSectorBreadth();
      initSelectors();
      updateOverviewPanel();
      renderTable();
      renderBacktestLeaders();
      renderCatalysts();
      initOptionsStudio();
      drawChart();
    };"""


def export_android_assets() -> None:
    assets_dir = PROJECT_ROOT / "android-app" / "app" / "src" / "main" / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    latest_json = PROJECT_ROOT / "reports" / "dashboard_data_latest.json"
    if not latest_json.exists():
        raise FileNotFoundError(f"Missing {latest_json}; run build_dashboard.py first.")

    shutil.copyfile(latest_json, assets_dir / "seed_dashboard_data.json")

    mobile_html = (
        HTML_TEMPLATE
        .replace("__RUN_DATE__", "Live Sync")
        .replace(
            '<script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>',
            '<script src="tailwindcss.min.js"></script>\n' + MOBILE_THEME_CSS,
        )
        .replace(
            """    const DATA = __DASHBOARD_JSON__;
    const ROWS = DATA.rows;
    const SERIES = DATA.series;
    const EQUITY = DATA.equity;
    const TRADES = DATA.trades;
    const CATALYSTS = DATA.catalysts;
    const OPTIONS = DATA.options || [];""",
            BRIDGE_LOADER_JS,
        )
    )

    # Update dynamic run-date badge in mobile header on load & reload
    mobile_html = mobile_html.replace(
        "document.getElementById(\"mainHeading\").textContent = `機構級 ${ROWS.length} 股量化投研儀表板`;",
        "document.getElementById(\"mainHeading\").textContent = `機構級 ${ROWS.length} 股量化投研 (${DATA.run_date})`;",
    )

    out_html = assets_dir / "mobile_dashboard.html"
    atomic_write_text(out_html, mobile_html, encoding="utf-8")
    print(f"Exported Android WebView assets to {assets_dir}")


if __name__ == "__main__":
    export_android_assets()
