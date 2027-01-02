"""QuantPulse v5.2 Colorful & Simplified US Barbell Dashboard Generator (with Anime Guide Crew):
Builds self-contained desktop HTML (`reports/dashboard_latest.html`, base64-embedded WebP artwork),
mobile JSON (`reports/dashboard_data_latest.json` — identical schema for GitHub & Android sync),
and lightweight Android WebView UI (`android-app/app/src/main/assets/mobile_dashboard.html`).

Design principles:
- Only 3 clean, colorful tabs: `今日行動` (default), `更多候選`, `成績單` (with 3-guide anime crew intro!).
- Keeps ONLY essential trading numbers front-and-center; hides advanced 5-cohort / slippage stress
  diagnostics inside a collapsible `<details>` block so nothing feels cluttered.
- Zero changes to quantitative strategy math or `dashboard_data_latest.json` API schema.
- Preserves `localStorage` position tracker key (`quantpulse_v5_barbell_positions`) + JSON backup export/import.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime
import json
from pathlib import Path
import sys

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import load_settings, resolve_path
from src.regime.macro_regime import evaluate_live_macro_regime
from src.storage.db import QuantStorage
from src.utils.history_tracker import (
    APP_VERSION,
    compute_history_stats,
    compute_structural_stock_sl,
    get_short_commit,
    is_rate_sensitive,
    update_recommendation_history,
)
from src.utils.resilience import atomic_write_text, get_logger, safe_read_csv, safe_read_json

LOG = get_logger("dashboard.v5_colorful")
ASSETS_IMG_DIR = Path(__file__).resolve().parent / "assets"


def _load_desktop_img_map() -> dict[str, str]:
    out = {}
    for key in ("hero_guide", "bull_guide", "balance_guide", "bear_guide"):
        p = ASSETS_IMG_DIR / f"{key}.webp"
        if p.exists():
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            out[key] = f"data:image/webp;base64,{b64}"
        else:
            out[key] = ""
    return out


MOBILE_IMG_MAP = {
    "hero_guide": "img/hero_guide.webp",
    "bull_guide": "img/bull_guide.webp",
    "balance_guide": "img/balance_guide.webp",
    "bear_guide": "img/bear_guide.webp",
}


COLORFUL_CSS = """  <style>
    :root, body.theme-light {
      --bg-page: linear-gradient(135deg, #f6f3ff 0%, #eff8ff 48%, #fff4f8 100%);
      --surface: rgba(255, 255, 255, 0.90);
      --surface-solid: #ffffff;
      --surface-soft: #f5f3ff;
      --line: rgba(124, 58, 237, 0.14);
      --ink: #1e1b4b;
      --ink-muted: #5b587a;
      --accent: #7c3aed;
      --accent-2: #ec4899;
      --mint: #059669;
      --mint-bg: #ecfdf5;
      --mint-grad: linear-gradient(135deg, #10b981 0%, #06b6d4 100%);
      --sky-grad: linear-gradient(135deg, #3b82f6 0%, #8b5cf6 100%);
      --sakura-grad: linear-gradient(135deg, #f472b6 0%, #fb923c 100%);
      --bear: #e11d48;
      --bear-bg: #fff1f2;
      --warn: #d97706;
      --warn-bg: #fffbeb;
      --hero-overlay: linear-gradient(90deg, rgba(255,255,255,0.92) 0%, rgba(255,248,252,0.82) 48%, rgba(255,255,255,0.10) 100%);
      --shadow: 0 10px 28px -10px rgba(99, 102, 241, 0.22);
    }
    body.theme-dark {
      --bg-page: linear-gradient(135deg, #11102a 0%, #17153b 50%, #241634 100%);
      --surface: rgba(29, 27, 64, 0.88);
      --surface-solid: #1e1b4b;
      --surface-soft: #272357;
      --line: rgba(167, 139, 250, 0.22);
      --ink: #f8fafc;
      --ink-muted: #c4b5fd;
      --accent: #a78bfa;
      --accent-2: #f472b6;
      --mint: #34d399;
      --mint-bg: rgba(16, 185, 129, 0.16);
      --mint-grad: linear-gradient(135deg, #10b981 0%, #06b6d4 100%);
      --sky-grad: linear-gradient(135deg, #6366f1 0%, #a855f7 100%);
      --sakura-grad: linear-gradient(135deg, #ec4899 0%, #f59e0b 100%);
      --bear: #fb7185;
      --bear-bg: rgba(244, 63, 94, 0.16);
      --warn: #fbbf24;
      --warn-bg: rgba(245, 158, 11, 0.16);
      --hero-overlay: linear-gradient(90deg, rgba(17,16,42,0.92) 0%, rgba(28,23,60,0.78) 52%, rgba(17,16,42,0.08) 100%);
      --shadow: 0 12px 32px -12px rgba(0, 0, 0, 0.55);
    }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      min-height: 100vh;
      background: var(--bg-page);
      color: var(--ink);
      font-family: system-ui, -apple-system, "Segoe UI", "PingFang TC", "Microsoft JhengHei", sans-serif;
      -webkit-tap-highlight-color: transparent;
    }
    .app-wrap { max-width: 1120px; margin: 0 auto; padding: 14px 16px 36px; }
    .glass-card {
      background: var(--surface);
      border: 1.5px solid var(--line);
      border-radius: 20px;
      box-shadow: var(--shadow);
      backdrop-filter: blur(10px);
    }
    .hero-banner {
      position: relative;
      overflow: hidden;
      border-radius: 24px;
      min-height: 205px;
      border: 2px solid var(--line);
      box-shadow: var(--shadow);
      background: #e9d5ff;
      display: flex;
      align-items: center;
    }
    .hero-bg-img {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: cover;
      object-position: right 22%;
      z-index: 0;
    }
    .hero-scrim {
      position: absolute;
      inset: 0;
      background: var(--hero-overlay);
      z-index: 1;
    }
    .hero-content {
      position: relative;
      z-index: 2;
      padding: 20px 22px;
      max-width: 65%;
    }
    @media (max-width: 640px) {
      .hero-banner { min-height: 215px; flex-direction: column; align-items: stretch; }
      .hero-bg-img { object-position: 82% top; opacity: 0.45; }
      .hero-content { max-width: 100%; padding: 16px; }
    }
    .grad-btn {
      background: linear-gradient(135deg, #ec4899 0%, #8b5cf6 55%, #3b82f6 100%);
      color: #ffffff;
      border: none;
      border-radius: 999px;
      font-weight: 700;
      cursor: pointer;
      box-shadow: 0 6px 18px -6px rgba(139, 92, 246, 0.55);
      transition: transform 0.15s ease, opacity 0.15s ease;
    }
    .grad-btn:hover { transform: translateY(-1px); opacity: 0.94; }
    .pill-btn {
      background: var(--surface-soft);
      color: var(--ink);
      border: 1.5px solid var(--line);
      border-radius: 999px;
      padding: 6px 12px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .pill-btn.active {
      background: linear-gradient(135deg, #7c3aed, #ec4899);
      color: #fff;
      border-color: transparent;
      box-shadow: 0 4px 12px -4px rgba(236, 72, 153, 0.5);
    }
    .kpi-tile {
      border-radius: 20px;
      padding: 16px 18px;
      color: #ffffff;
      box-shadow: 0 10px 24px -10px rgba(30, 27, 75, 0.35);
    }
    .kpi-mint { background: var(--mint-grad); }
    .kpi-sky { background: var(--sky-grad); }
    .kpi-sakura { background: var(--sakura-grad); }
    .tab-bar {
      display: flex;
      gap: 8px;
      padding: 6px;
      border-radius: 999px;
      background: var(--surface);
      border: 1.5px solid var(--line);
      box-shadow: var(--shadow);
      overflow-x: auto;
    }
    .tab-btn {
      flex: 1;
      white-space: nowrap;
      border: none;
      background: transparent;
      color: var(--ink-muted);
      font-size: 13px;
      font-weight: 700;
      padding: 9px 16px;
      border-radius: 999px;
      cursor: pointer;
      transition: all 0.18s ease;
    }
    .tab-btn.active {
      background: linear-gradient(135deg, #7c3aed 0%, #ec4899 100%);
      color: #ffffff;
      box-shadow: 0 6px 14px -6px rgba(124, 58, 237, 0.65);
    }
    .pick-card {
      background: var(--surface-solid);
      border: 1.5px solid var(--line);
      border-radius: 20px;
      padding: 15px;
      box-shadow: var(--shadow);
      display: flex;
      flex-direction: column;
      gap: 11px;
    }
    .avatar-ring {
      width: 54px;
      height: 54px;
      border-radius: 999px;
      object-fit: cover;
      object-position: center top;
      border: 2.5px solid #ffffff;
      box-shadow: 0 4px 12px rgba(124, 58, 237, 0.25);
      flex-shrink: 0;
    }
    .crew-card {
      background: var(--surface-solid);
      border: 1.5px solid var(--line);
      border-radius: 20px;
      padding: 14px;
      text-align: center;
      box-shadow: var(--shadow);
    }
    .crew-img {
      width: 100%;
      max-width: 208px;
      aspect-ratio: 1 / 1;
      border-radius: 22px;
      object-fit: cover;
      object-position: center top;
      margin: 0 auto 10px;
      border: 3px solid #ffffff;
      box-shadow: 0 8px 20px -6px rgba(124, 58, 237, 0.35);
      display: block;
    }
    .stat-mini {
      background: var(--surface-soft);
      border-radius: 14px;
      padding: 8px 10px;
      border: 1px solid var(--line);
    }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }
    .badge-bull { background: var(--mint-bg); color: var(--mint); }
    .badge-bear { background: var(--bear-bg); color: var(--bear); }
    .badge-warn { background: var(--warn-bg); color: var(--warn); }
    .badge-soft { background: var(--surface-soft); color: var(--accent); }
    .hidden { display: none !important; }
    .grid-3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
    .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
    .grid-4 { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
    .grid-5 { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 8px; }
    @media (max-width: 780px) {
      .grid-3, .grid-2 { grid-template-columns: 1fr; }
      .grid-4 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .grid-5 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    details summary { cursor: pointer; list-style: none; font-weight: 700; font-size: 13px; color: var(--accent); }
    details summary::-webkit-details-marker { display: none; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-variant-numeric: tabular-nums; }
    input[type="text"], input[type="number"] {
      background: var(--surface-solid);
      color: var(--ink);
      border: 1.5px solid var(--line);
      border-radius: 12px;
      padding: 7px 11px;
      font-size: 12px;
      outline: none;
    }
    input[type="text"]:focus, input[type="number"]:focus { border-color: var(--accent); }
    .step-bubble {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 11px 13px;
      border-radius: 16px;
      background: var(--surface-soft);
      border: 1px solid var(--line);
      font-size: 12px;
    }
    .step-num {
      width: 26px;
      height: 26px;
      border-radius: 999px;
      display: flex;
      align-items: center;
      justify-content: center;
      color: #fff;
      font-weight: 800;
      font-size: 12px;
      flex-shrink: 0;
    }
    .bt-table-wrap {
      width: 100%;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
    }
    .bt-table {
      width: 100%;
      border-collapse: collapse;
      font-size: 12px;
      white-space: nowrap;
    }
    .bt-table th, .bt-table td {
      padding: 7px 9px;
      text-align: right;
      border-bottom: 1px solid var(--line);
    }
    .bt-table th:first-child, .bt-table td:first-child { text-align: left; }
    .bt-table th {
      font-size: 11px;
      color: var(--ink-muted);
      font-weight: 700;
      background: var(--surface-soft);
    }
    .bt-table tr:last-child td { border-bottom: none; }
    .pos-txt { color: var(--mint); font-weight: 700; }
    .neg-txt { color: var(--bear); font-weight: 700; }
    .copy-toast {
      position: fixed;
      bottom: 22px;
      left: 50%;
      transform: translateX(-50%);
      z-index: 999;
      background: linear-gradient(135deg, #1e1b4b, #4c1d95);
      color: #ffffff;
      padding: 9px 18px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      box-shadow: 0 10px 26px rgba(30, 27, 75, 0.45);
      pointer-events: none;
      transition: opacity 0.2s ease;
    }
  </style>"""


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-HK">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>QuantPulse v6.0 · 彩繪風險平價雙軌工作台｜__RUN_DATE__</title>
__EXTRA_HEAD__
</head>
<body class="__DEFAULT_THEME__">
  <div id="copyToast" class="copy-toast hidden">📋 已複製落盤指令！</div>
  <div class="app-wrap" style="display:flex;flex-direction:column;gap:14px;">

    <!-- Slim Top Bar -->
    <header style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <span style="font-size:20px;font-weight:900;background:linear-gradient(135deg,#7c3aed,#ec4899,#06b6d4);-webkit-background-clip:text;-webkit-text-fill-color:transparent;">QuantPulse</span>
        <span id="datePill" class="badge badge-soft mono">__RUN_DATE__ · v6.0</span>
      </div>
      <div style="display:flex;align-items:center;gap:8px;">
        <button id="themeToggleBtn" class="pill-btn" title="切換亮彩／夜霓主題">☀️ 亮彩模式</button>
        <button id="headerPosBtn" class="grad-btn" style="padding:7px 14px;font-size:12px;">
          我的持倉 (<span id="headerPosCount">0</span>)
        </button>
      </div>
    </header>

    <!-- Anime Hero Guide Banner (Pulse-chan) -->
    <section class="hero-banner">
      <img id="heroImg" class="hero-bg-img" alt="小脈動畫導航" />
      <div class="hero-scrim"></div>
      <div class="hero-content" style="display:flex;flex-direction:column;gap:8px;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span id="heroRegimeBadge" class="badge badge-warn">載入中...</span>
          <span id="heroMiniMarket" class="mono" style="font-size:12px;color:var(--ink-muted);font-weight:700;"></span>
        </div>
        <h1 id="mainHeading" style="margin:0;font-size:22px;font-weight:900;line-height:1.25;">嗨！小脈為你整理好今日重點 ✨</h1>
        <p id="heroSpeech" style="margin:0;font-size:13px;line-height:1.55;color:var(--ink);font-weight:600;"></p>
      </div>
    </section>

    <!-- FOMC & Bond Yield Rate-Shock Banner -->
    <section id="macroRateBanner" class="glass-card" style="padding:11px 15px;font-size:12px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;"></section>

    <!-- Position Alert Toast (shown only when user has saved positions) -->
    <section id="posAlertBanner" class="hidden glass-card" style="padding:12px 15px;font-size:12px;"></section>

    <!-- 5 Clean Colorful Tabs -->
    <nav class="tab-bar" id="tabBar">
      <button data-tab="today" class="tab-btn active">🌸 今日行動</button>
      <button data-tab="explore" class="tab-btn">🔎 更多候選</button>
      <button data-tab="history" class="tab-btn">📜 推薦紀錄</button>
      <button data-tab="chart" class="tab-btn">📈 圖表分析</button>
      <button data-tab="record" class="tab-btn">📊 成績單 &amp; 導航團</button>
    </nav>

    <!-- TAB 1: Today's Simple Dual-Track Action -->
    <section id="tab-today" class="tab-panel" style="display:flex;flex-direction:column;gap:14px;">
      <!-- 1-Tap Dual-Track Allocation Switcher -->
      <div id="allocModeBar" class="glass-card" style="padding:12px 15px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <span style="font-size:12px;font-weight:800;color:var(--accent);margin-right:2px;">配置模式：</span>
          <button data-mode="dual" class="pill-btn active mode-btn">⚡ 雙軌 50/25/25</button>
          <button data-mode="barbell" class="pill-btn mode-btn">🛡️ 保守槓鈴 0/25/75</button>
          <button data-mode="stock75" class="pill-btn mode-btn">📈 純碎股穩健 75/0/25</button>
        </div>
        <div style="display:flex;align-items:center;gap:6px;font-size:12px;">
          <span style="color:var(--ink-muted);">本金 USD</span>
          <input id="portCapInput" type="number" min="1000" step="500" value="8000" class="mono" style="width:88px;font-weight:700;" />
        </div>
      </div>

      <!-- 3 Big Essential KPI Cards -->
      <div id="kpiStrip" class="grid-3"></div>

      <!-- v6.0 Live Risk Budget, T-Bill Annual Cash Yield & Market Breadth Health Strip -->
      <div id="riskHealthBar" class="glass-card" style="padding:11px 15px;font-size:12px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;"></div>

      <!-- Track A: Fractional Stock Swing Sleeve (Zero Theta, 24d Rotation) -->
      <div id="stockTrackCard" class="glass-card" style="padding:16px;display:flex;flex-direction:column;gap:12px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div>
            <h2 style="margin:0;font-size:16px;font-weight:800;">📈 正股碎股波段（零 Theta · 零期權價差）</h2>
            <p id="stockTrackSub" style="margin:3px 0 0;font-size:12px;color:var(--ink-muted);"></p>
          </div>
          <button id="trackAllStockBtn" class="grad-btn" style="padding:7px 14px;font-size:12px;">⚡ 一鍵全記正股</button>
        </div>
        <div id="stockPicksGrid" class="grid-2"></div>
      </div>

      <!-- Track B: Barbell Debit Spreads (v5.5 TIER_1 Only) -->
      <div id="optTrackCard" class="glass-card" style="padding:16px;display:flex;flex-direction:column;gap:12px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div>
            <h2 style="margin:0;font-size:16px;font-weight:800;">🎯 槓鈴期權精選（v5.5 嚴選 TIER_1）</h2>
            <p id="targetPortSub" style="margin:3px 0 0;font-size:12px;color:var(--ink-muted);"></p>
          </div>
          <button id="trackAllOptBtn" class="grad-btn hidden" style="padding:7px 14px;font-size:12px;">⚡ 一鍵全記期權</button>
        </div>
        <div id="todayPicksGrid" class="grid-2"></div>
      </div>

      <!-- 3-Step Ultra-Simple Cheat Sheet -->
      <div class="grid-3">
        <div class="step-bubble">
          <div class="step-num" style="background:linear-gradient(135deg,#3b82f6,#6366f1);">1</div>
          <div><div style="font-weight:800;">正股零 Theta · 期權嚴控細注</div><div style="color:var(--ink-muted);">碎股領漲打底，期權最多只蝕開倉成本</div></div>
        </div>
        <div class="step-bubble">
          <div class="step-num" style="background:linear-gradient(135deg,#10b981,#06b6d4);">2</div>
          <div><div style="font-weight:800;">掛 GTC +65% 止盈 · 睇收市止蝕</div><div style="color:var(--ink-muted);">唔掛盤中市價止蝕；收市跌穿止蝕位再紀律離場！</div></div>
        </div>
        <div class="step-bubble">
          <div class="step-num" style="background:linear-gradient(135deg,#f472b6,#fb923c);">3</div>
          <div><div style="font-weight:800;">正股 24 日輪動 · 期權 14 日換月</div><div style="color:var(--ink-muted);">定期汰弱留強，未動用資金留美債池收息～</div></div>
        </div>
      </div>

      <!-- My Dual-Track Positions Monitor -->
      <div id="positionsCard" class="glass-card" style="padding:16px;display:flex;flex-direction:column;gap:12px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <h2 style="margin:0;font-size:15px;font-weight:800;">💼 我的雙軌持倉監控</h2>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button id="exportPosBtn" class="pill-btn">匯出雙軌備份</button>
            <button id="importPosBtn" class="pill-btn">匯入</button>
            <input id="importPosFile" type="file" accept=".json,application/json" class="hidden" />
            <button id="clearClosedBtn" class="pill-btn">清空全部</button>
          </div>
        </div>
        <div style="display:flex;flex-direction:column;gap:6px;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <span style="font-size:12px;font-weight:800;color:var(--mint);">📈 正股碎股持倉 <span id="stockPosCountBadge" class="badge badge-bull mono">0</span></span>
            <button id="clearStockPosBtn" class="pill-btn" style="font-size:11px;padding:3px 9px;">清空正股</button>
          </div>
          <div id="myStockPositionsWrap" style="display:flex;flex-direction:column;gap:8px;"></div>
        </div>
        <div style="border-top:1px dashed var(--line);padding-top:10px;display:flex;flex-direction:column;gap:6px;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <span style="font-size:12px;font-weight:800;color:var(--accent);">🎯 期權價差持倉 <span id="optPosCountBadge" class="badge badge-soft mono">0</span></span>
            <button id="clearOptPosBtn" class="pill-btn" style="font-size:11px;padding:3px 9px;">清空期權</button>
          </div>
          <div id="myPositionsWrap" style="display:flex;flex-direction:column;gap:8px;"></div>
        </div>
      </div>
    </section>

    <!-- TAB 2: Simple Explore Picks -->
    <section id="tab-explore" class="tab-panel hidden" style="display:flex;flex-direction:column;gap:14px;">
      <div class="glass-card" style="padding:14px 16px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;">
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button data-dir="ALL" class="pill-btn active dir-filter-btn">全部</button>
          <button data-dir="BULL" class="pill-btn dir-filter-btn">🟢 買升 CALL</button>
          <button data-dir="BEAR" class="pill-btn dir-filter-btn">🔴 買跌 PUT</button>
        </div>
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <label style="font-size:12px;color:var(--ink-muted);display:inline-flex;align-items:center;gap:5px;cursor:pointer;">
            <input id="showBlockedChk" type="checkbox" /> 顯示封鎖名單 (T3)
          </label>
          <input id="optSearchInput" type="text" placeholder="搜尋代號 (如 COST)" style="width:155px;" />
        </div>
      </div>

      <div id="exploreCardsGrid" class="grid-2"></div>

      <details class="glass-card" style="padding:14px 16px;">
        <summary>🌟 點開睇：目前強勢多頭 &amp; 弱勢空頭焦點股（只供參考）</summary>
        <div id="focusStocksWrap" style="margin-top:12px;display:flex;flex-direction:column;gap:10px;font-size:12px;"></div>
      </details>
    </section>

    <!-- TAB 3: Persistent Dual-Track Stock & Option Recommendation History -->
    <section id="tab-history" class="tab-panel hidden" style="display:flex;flex-direction:column;gap:12px;">
      <div class="glass-card" style="padding:14px 16px;display:flex;flex-direction:column;gap:10px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div>
            <h2 style="margin:0;font-size:16px;font-weight:800;">📜 歷史推薦與實盤勝率追蹤（雙軌正股 &amp; 期權）</h2>
            <p id="histSummarySub" style="margin:2px 0 0;font-size:12px;color:var(--ink-muted);">自動追蹤每次版本、雙軌正股與期權組合、止盈止蝕、當時債息／議息倒數及現價表現。</p>
          </div>
          <input id="histSearchInput" type="text" placeholder="搜尋代號 (如 MA / HD)" style="width:165px;" />
        </div>
        <div id="histStatsGrid" class="grid-4"></div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;" id="histFilterBar">
          <button data-hf="ALL" class="pill-btn active hist-filter-btn">全部</button>
          <button data-hf="STOCK_CORE" class="pill-btn hist-filter-btn">📈 雙軌正股</button>
          <button data-hf="BASKET" class="pill-btn hist-filter-btn">🎯 期權入籃</button>
          <button data-hf="TIER_1" class="pill-btn hist-filter-btn">⭐ TIER_1</button>
          <button data-hf="TIER_2" class="pill-btn hist-filter-btn">👀 TIER_2</button>
          <button data-hf="SL_BROKEN" class="pill-btn hist-filter-btn">🛑 已破止蝕</button>
          <button data-hf="TARGET_HIT" class="pill-btn hist-filter-btn">🎉 已達標</button>
        </div>
      </div>
      <div id="historyListWrap" style="display:flex;flex-direction:column;gap:10px;"></div>
    </section>

    <!-- TAB 4: Interactive Technical Stock Chart (Unlimited Global Search + D/W/M + Elliott/Channel/Fib/MACD/RSI) -->
    <section id="tab-chart" class="tab-panel hidden" style="display:flex;flex-direction:column;gap:12px;">
      <div class="glass-card" style="padding:14px 16px;display:flex;flex-direction:column;gap:10px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <form id="tcSearchForm" style="position:relative;display:flex;align-items:center;gap:6px;flex:1;min-width:220px;max-width:390px;" autocomplete="off">
            <input id="tcSearchInput" type="text" placeholder="搜尋全球任意股票 (如 AMD, 0700.HK, 2330.TW, BTC-USD)" style="flex:1;font-weight:700;" />
            <button id="tcSearchBtn" type="submit" class="grad-btn" style="padding:7px 14px;font-size:12px;">查詢</button>
            <div id="tcSearchDropdown" class="hidden" style="position:absolute;top:100%;left:0;right:0;z-index:40;margin-top:4px;background:var(--surface-solid);border:1.5px solid var(--line);border-radius:14px;box-shadow:var(--shadow);max-height:240px;overflow-y:auto;"></div>
          </form>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span id="tcQuoteTag" class="mono" style="font-size:13px;font-weight:800;"></span>
            <span id="tcSourceBadge" class="badge badge-soft">⚡ 離線快取</span>
          </div>
        </div>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div style="display:flex;gap:5px;flex-wrap:wrap;" id="tcTfGroup">
            <button data-tf="daily" class="pill-btn active tc-tf-btn">日線</button>
            <button data-tf="weekly" class="pill-btn tc-tf-btn">週線</button>
            <button data-tf="monthly" class="pill-btn tc-tf-btn">月線</button>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;" id="tcQuickChips"></div>
        </div>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div style="display:flex;gap:5px;flex-wrap:wrap;" id="tcLayerToggles">
            <button data-layer="ma" class="pill-btn active tc-layer-btn">MA均線</button>
            <button data-layer="ew" class="pill-btn active tc-layer-btn">波浪</button>
            <button data-layer="ch" class="pill-btn active tc-layer-btn">通道</button>
            <button data-layer="fib" class="pill-btn active tc-layer-btn">黃金分割</button>
            <button data-layer="vol" class="pill-btn active tc-layer-btn">量</button>
            <button data-layer="macd" class="pill-btn active tc-layer-btn">MACD</button>
            <button data-layer="rsi" class="pill-btn active tc-layer-btn">RSI</button>
          </div>
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            <button id="tcLogBtn" class="pill-btn">對數座標</button>
            <button id="tcColorBtn" class="pill-btn">綠升紅跌</button>
            <button id="tcResetBtn" class="pill-btn">重置縮放</button>
          </div>
        </div>
        <div id="tcMsg" class="hidden" style="font-size:12px;padding:7px 10px;border-radius:10px;background:var(--warn-bg);color:var(--warn);font-weight:600;"></div>
        <div id="tcHud" class="mono" style="font-size:11px;color:var(--ink-muted);display:flex;gap:10px;flex-wrap:wrap;padding:6px 10px;border-radius:10px;background:var(--surface-soft);"></div>
        <div id="tcWrap" style="position:relative;width:100%;height:430px;border-radius:14px;overflow:hidden;border:1px solid var(--line);touch-action:none;">
          <canvas id="tcCanvas" style="width:100%;height:100%;display:block;cursor:crosshair;"></canvas>
        </div>
        <div id="tcHint" style="font-size:11px;color:var(--ink-muted);">支援全球任意代號（美股／港股 <span class="mono">0700.HK</span>／台股 <span class="mono">2330.TW</span>／指數 <span class="mono">^HSI</span>／加密 <span class="mono">BTC-USD</span>）· Android App 內建直連 Yahoo 抓取 1 年日線／5 年週線／10 年月線；電腦離線查非清單股請啟動 <span class="mono">scripts\start_chart_server.ps1</span>。</div>
      </div>

      <div class="grid-3" id="tcAnalysisCards"></div>
    </section>

    <!-- TAB 4: Track Record & Anime Guide Crew Intro -->
    <section id="tab-record" class="tab-panel hidden" style="display:flex;flex-direction:column;gap:14px;">
      <!-- Meet the 3 Anime Guides (Introduction Section!) -->
      <div class="glass-card" style="padding:16px;">
        <h2 style="margin:0 0 12px;font-size:16px;font-weight:800;">🎀 認識你的 3 位槓鈴策略導航員</h2>
        <div class="grid-3">
          <div class="crew-card">
            <img id="crewBullImg" class="crew-img" alt="多頭導航員小晴" />
            <div style="font-size:14px;font-weight:900;color:var(--mint);">小晴 · 多頭領漲</div>
            <p style="margin:5px 0 0;font-size:12px;line-height:1.5;color:var(--ink-muted);">專搵強勢抗跌美股做 <b>Bull Call</b>，賺大過蝕！</p>
          </div>
          <div class="crew-card">
            <img id="crewBalImg" class="crew-img" alt="槓鈴守護員小雅" />
            <div style="font-size:14px;font-weight:900;color:var(--accent);">小雅 · 現金安全墊</div>
            <p style="margin:5px 0 0;font-size:12px;line-height:1.5;color:var(--ink-muted);">守住 <b>75%+ 現金</b> 收息，寧缺勿濫絕唔歸零～</p>
          </div>
          <div class="crew-card">
            <img id="crewBearImg" class="crew-img" alt="防禦策略師小凜" />
            <div style="font-size:14px;font-weight:900;color:var(--bear);">小凜 · 跌市護盾</div>
            <p style="margin:5px 0 0;font-size:12px;line-height:1.5;color:var(--ink-muted);">大市走弱時開 <b>Bear Put</b>，跌市一樣有得賺！</p>
          </div>
        </div>
      </div>

      <!-- Dynamic Multi-Year Equity Chart -->
      <div class="glass-card" style="padding:16px;">
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:8px;">
          <div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <h2 id="eqChartTitle" style="margin:0;font-size:16px;font-weight:800;">📈 $8,000 雙軌／槓鈴回測成績（vs 標普 SPY）</h2>
              <span id="rfRateBadge" class="badge badge-soft hidden"></span>
            </div>
            <p id="chartSub" style="margin:2px 0 0;font-size:12px;color:var(--ink-muted);"></p>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;" id="eqCurveSwitch">
            <button data-eqm="all" class="pill-btn active eq-mode-btn">🌈 三軌同圖</button>
            <button data-eqm="dual" class="pill-btn eq-mode-btn">⚡ 雙軌 50/25/25</button>
            <button data-eqm="stock75" class="pill-btn eq-mode-btn">📈 純碎股 75/0/25</button>
            <button data-eqm="barbell" class="pill-btn eq-mode-btn">🛡️ 槓鈴 0/25/75</button>
          </div>
        </div>
        <div style="display:flex;gap:12px;flex-wrap:wrap;font-size:11px;font-weight:700;margin-bottom:6px;" id="eqChartLegend">
          <span style="color:#8b5cf6;">● 雙軌 50/25/25</span>
          <span style="color:#10b981;">● 純碎股 75/0/25</span>
          <span style="color:#ec4899;">● 槓鈴 0/25/75</span>
          <span style="color:#06b6d4;">-- SPY 基準</span>
        </div>
        <div id="chartWrap" style="position:relative;width:100%;height:270px;">
          <canvas id="eqCanvas" style="width:100%;height:100%;display:block;"></canvas>
          <div id="chartTip" class="hidden mono" style="position:absolute;top:10px;left:10px;background:var(--surface-solid);border:1.5px solid var(--line);border-radius:12px;padding:7px 10px;font-size:11px;box-shadow:var(--shadow);pointer-events:none;"></div>
        </div>
      </div>

      <!-- 4 Clean Headline Metrics -->
      <div id="simpleMetricsGrid" class="grid-4"></div>

      <!-- Survivorship Bias & Dynamic Late-IPO Disclosure -->
      <div id="survivorshipBanner" class="hidden glass-card" style="padding:11px 14px;font-size:12px;line-height:1.55;background:var(--warn-bg);border-color:rgba(217,119,6,0.34);color:var(--ink);"></div>

      <!-- Crisis Stress & Annual Returns Tables -->
      <div id="crisisAnnualWrap" class="hidden" style="display:flex;flex-direction:column;gap:12px;"></div>

      <!-- Structure Comparison Collapsed by Default (v5.5 Spread vs Single-Leg vs Stock!) -->
      <details class="glass-card" style="padding:14px 16px;">
        <summary>⚖️ 一定要做期權組合？價差 vs 單腿 Call vs 正股碎股（10年實測）</summary>
        <div id="structComparePanel" style="margin-top:12px;display:flex;flex-direction:column;gap:8px;font-size:12px;"></div>
      </details>

      <!-- Advanced Details Collapsed by Default (Honest v5.5 Transparency!) -->
      <details class="glass-card" style="padding:14px 16px;">
        <summary>🔬 進階量化壓力測試 &amp; 5 相位明細（想睇先點開）</summary>
        <div id="stressTestPanel" style="margin-top:12px;display:flex;flex-direction:column;gap:10px;"></div>
      </details>

      <!-- Imminent Earnings Notice (Only if any!) -->
      <details class="glass-card" style="padding:14px 16px;">
        <summary>🗓 近期財報禁入 &amp; 除淨雷達</summary>
        <div id="catSimpleWrap" style="margin-top:12px;display:flex;flex-direction:column;gap:8px;font-size:12px;"></div>
      </details>
    </section>

  </div>

  <script>
__DATA_INIT_BLOCK__
    const IMGS = __IMG_MAP_JSON__;
    const POS_STORAGE_KEY = "quantpulse_v5_barbell_positions";
    const STOCK_POS_STORAGE_KEY = "quantpulse_v5_stock_positions";
    const ALLOC_MODE_KEY = "quantpulse_alloc_mode";
    const ALLOC_CAP_KEY = "quantpulse_ref_capital";
    const THEME_STORAGE_KEY = "quantpulse_ui_theme";
    let exploreDir = "ALL";
    let allocMode = "dual";
    try {
      const sm = localStorage.getItem(ALLOC_MODE_KEY);
      if (sm === "dual" || sm === "barbell" || sm === "stock75") allocMode = sm;
    } catch (e) {}
    const ALLOC_PRESETS = {
      dual:    { stockPct: 0.50, optPct: 0.25, floorPct: 0.25, label: "雙軌 50/25/25" },
      barbell: { stockPct: 0.00, optPct: 0.25, floorPct: 0.75, label: "保守槓鈴 0/25/75" },
      stock75: { stockPct: 0.75, optPct: 0.00, floorPct: 0.25, label: "純碎股穩健 75/0/25" },
    };

    function fmt(v, d = 2) {
      if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
      return Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    }
    function fmtPct(v, d = 1) {
      if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
      return `${fmt(v, d)}%`;
    }
    function fmtSignedPct(v, d = 1) {
      if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
      const n = Number(v);
      return `${n >= 0 ? "+" : ""}${fmt(n, d)}%`;
    }
    function getLookbackYears(pf) {
      const p = pf || {};
      const raw = Number(p.lookback_years);
      if (Number.isFinite(raw) && raw > 0) return Math.round(raw * 10) / 10;
      const td = Number(p.trading_days);
      if (Number.isFinite(td) && td > 0) return Math.round((td / 252) * 10) / 10;
      return 2;
    }
    function formatYearsLabel(yrs) {
      const rounded = Math.round(yrs * 10) / 10;
      const str = Math.abs(rounded - Math.round(rounded)) < 0.05 ? String(Math.round(rounded)) : rounded.toFixed(1);
      return { zh: `${str} 年`, en: `${str}Y`, num: str };
    }
    function escHtml(v) {
      return String(v ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    }
    let copyToastTimer = null;
    function showCopyToast(msg) {
      const el = document.getElementById("copyToast");
      if (!el) return;
      el.textContent = msg || "📋 已複製落盤指令！";
      el.classList.remove("hidden");
      clearTimeout(copyToastTimer);
      copyToastTimer = setTimeout(() => el.classList.add("hidden"), 2200);
    }
    function copyOrderTicket(txt, sym) {
      const done = () => showCopyToast(`📋 已複製 ${sym || ''} 落盤指令！`);
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(txt).then(done).catch(() => fallbackCopyText(txt, done));
      } else {
        fallbackCopyText(txt, done);
      }
    }
    function fallbackCopyText(txt, onOk) {
      try {
        const ta = document.createElement("textarea");
        ta.value = txt;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        document.execCommand("copy");
        ta.remove();
        if (onOk) onOk();
      } catch (e) {}
    }

    function applyTheme(t) {
      document.body.className = t === "dark" ? "theme-dark" : "theme-light";
      const btn = document.getElementById("themeToggleBtn");
      if (btn) btn.textContent = t === "dark" ? "🌙 夜霓模式" : "☀️ 亮彩模式";
      try { localStorage.setItem(THEME_STORAGE_KEY, t); } catch (e) {}
      requestAnimationFrame(drawEqChart);
    }

    function initTheme() {
      let saved = "__DEFAULT_THEME__".includes("dark") ? "dark" : "light";
      try {
        const ls = localStorage.getItem(THEME_STORAGE_KEY);
        if (ls === "dark" || ls === "light") saved = ls;
      } catch (e) {}
      applyTheme(saved);
    }
    document.getElementById("themeToggleBtn").addEventListener("click", () => {
      applyTheme(document.body.classList.contains("theme-dark") ? "light" : "dark");
    });

    function mountImages() {
      const setImg = (id, key) => {
        const el = document.getElementById(id);
        if (el && IMGS[key]) el.src = IMGS[key];
      };
      setImg("heroImg", "hero_guide");
      setImg("crewBullImg", "bull_guide");
      setImg("crewBalImg", "balance_guide");
      setImg("crewBearImg", "bear_guide");
    }

    function setTab(id) {
      document.querySelectorAll(".tab-panel").forEach(el => el.classList.add("hidden"));
      document.getElementById("tab-" + id).classList.remove("hidden");
      document.querySelectorAll(".tab-btn").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.tab === id);
      });
      if (id === "record") requestAnimationFrame(drawEqChart);
      if (id === "chart") requestAnimationFrame(drawTcChart);
    }
    document.querySelectorAll(".tab-btn").forEach(b => b.addEventListener("click", () => setTab(b.dataset.tab)));
    document.getElementById("headerPosBtn").addEventListener("click", () => {
      setTab("today");
      document.getElementById("positionsCard").scrollIntoView({ behavior: "smooth", block: "start" });
    });

    // Dual-Track Position Trackers (Options key preserved verbatim; Stocks use isolated key; syncs with Android Bridge!)
    let editingPosKey = null;
    function syncNativeTrackedPositions() {
      try {
        if (window.QuantBridge && typeof window.QuantBridge.syncTrackedPositions === "function") {
          window.QuantBridge.syncTrackedPositions(
            JSON.stringify(loadStockPositions()),
            JSON.stringify(loadSavedPositions())
          );
        }
      } catch (e) {}
    }
    function normCdfJs(x) {
      const a1 = 0.254829592, a2 = -0.284496736, a3 = 1.421413741, a4 = -1.453152027, a5 = 1.061405429, p = 0.3275911;
      const sign = x < 0 ? -1 : 1;
      const ax = Math.abs(x) / Math.SQRT2;
      const t = 1.0 / (1.0 + p * ax);
      const y = 1.0 - (((((a5 * t + a4) * t) + a3) * t + a2) * t + a1) * t * Math.exp(-ax * ax);
      return 0.5 * (1.0 + sign * y);
    }
    function bsOptJs(spot, strike, tY, iv, r, q, isCall) {
      if (tY <= 1e-5) return isCall ? Math.max(0, spot - strike) : Math.max(0, strike - spot);
      const sig = Math.max(0.08, Math.min(1.8, iv || 0.28));
      const vs = sig * Math.sqrt(tY);
      const d1 = (Math.log(Math.max(spot, 0.01) / Math.max(strike, 0.01)) + (r - q + 0.5 * sig * sig) * tY) / vs;
      const d2 = d1 - vs;
      const dq = Math.exp(-q * tY), dr = Math.exp(-r * tY);
      return isCall
        ? Math.max(0, spot * dq * normCdfJs(d1) - strike * dr * normCdfJs(d2))
        : Math.max(0, strike * dr * normCdfJs(-d2) - spot * dq * normCdfJs(-d1));
    }
    function bsVerticalJs(spot, kLong, kShort, tY, iv, isBull) {
      const w = Math.abs(kShort - kLong);
      const vl = bsOptJs(spot, kLong, tY, iv, 0.043, 0.008, isBull);
      const vs = bsOptJs(spot, kShort, tY, iv, 0.043, 0.008, isBull);
      return Math.max(0, Math.min(w, vl - vs));
    }
    function addDaysIso(isoStr, addD) {
      const d = new Date((isoStr || new Date().toISOString().slice(0, 10)) + "T00:00:00Z");
      d.setUTCDate(d.getUTCDate() + addD);
      return d.toISOString().slice(0, 10);
    }
    function loadSavedPositions() {
      try {
        const raw = localStorage.getItem(POS_STORAGE_KEY);
        return raw ? JSON.parse(raw) : [];
      } catch (e) { return []; }
    }
    function savePositions(list) {
      try { localStorage.setItem(POS_STORAGE_KEY, JSON.stringify(list)); } catch (e) {}
      syncNativeTrackedPositions();
      renderPositionTracker();
    }
    function loadStockPositions() {
      try {
        const raw = localStorage.getItem(STOCK_POS_STORAGE_KEY);
        return raw ? JSON.parse(raw) : [];
      } catch (e) { return []; }
    }
    function saveStockPositions(list) {
      try { localStorage.setItem(STOCK_POS_STORAGE_KEY, JSON.stringify(list)); } catch (e) {}
      syncNativeTrackedPositions();
      renderPositionTracker();
    }
    function addTrackedPosition(p) {
      const list = loadSavedPositions();
      const key = `${p.symbol}_${p.expiry}_${p.opt_type}_${p.long_strike}_${p.short_strike}`;
      const hit = list.find(x => x.key === key);
      if (hit) hit.qty = (hit.qty || 1) + (p.qty || 1);
      else list.unshift({ key, added_date: DATA.run_date || new Date().toISOString().slice(0, 10), ...p });
      savePositions(list);
    }
    function addStockPosition(p) {
      const list = loadStockPositions();
      const key = `STK_${p.symbol}`;
      const hit = list.find(x => x.key === key);
      if (hit) {
        const newCost = (Number(hit.cost_usd) || 0) + (Number(p.cost_usd) || 0);
        const newSh = (Number(hit.shares) || 0) + (Number(p.shares) || 0);
        hit.shares = Math.round(newSh * 10000) / 10000;
        hit.cost_usd = Math.round(newCost * 100) / 100;
        hit.entry_price = newSh > 0 ? Math.round((newCost / newSh) * 100) / 100 : p.entry_price;
        if (p.stock_sl) hit.stock_sl = p.stock_sl;
      } else {
        list.unshift({ key, added_date: DATA.run_date || new Date().toISOString().slice(0, 10), ...p });
      }
      saveStockPositions(list);
    }
    function extendStockLeader24d(key) {
      const today = (DATA.run_date && DATA.run_date.length === 10) ? DATA.run_date : new Date().toISOString().slice(0, 10);
      const list = loadStockPositions();
      const hit = list.find(x => x.key === key);
      if (hit) {
        hit.exit_review_date = addDaysIso(today, 24);
        const liveSleeve = ((STOCK_SLEEVE && STOCK_SLEEVE.allocations) || []).find(a => a.symbol === hit.symbol);
        if (liveSleeve) {
          const m2Ratchet = (liveSleeve.ma200 && liveSleeve.ma200 < liveSleeve.spot * 0.995)
            ? Math.round(Number(liveSleeve.ma200) * 0.985 * 100) / 100
            : Number(hit.stock_sl || 0);
          hit.stock_sl = Math.max(Number(hit.stock_sl || 0), m2Ratchet);
        }
        saveStockPositions(list);
      }
    }
    function removeTrackedPosition(key) {
      savePositions(loadSavedPositions().filter(x => x.key !== key));
    }
    function removeStockPosition(key) {
      saveStockPositions(loadStockPositions().filter(x => x.key !== key));
    }
    function daysBetween(d1, d2) {
      return Math.round((new Date(d2 + "T00:00:00Z") - new Date(d1 + "T00:00:00Z")) / 86400000);
    }
    function evalStockPos(pos) {
      const today = (DATA.run_date && DATA.run_date.length === 10) ? DATA.run_date : new Date().toISOString().slice(0, 10);
      const row = ROWS.find(x => x.s === pos.symbol);
      const liveSpot = row ? Number(row.c) : Number(pos.entry_price || 0);
      const sh = Number(pos.shares || 0);
      const cost = Number(pos.cost_usd || (sh * Number(pos.entry_price || 0)));
      const curVal = sh * liveSpot;
      const pnlUsd = curVal - cost;
      const pnlPct = cost > 0 ? (pnlUsd / cost) * 100 : 0;
      const remD = pos.exit_review_date ? daysBetween(today, pos.exit_review_date) : 24;
      const sl = Number(pos.stock_sl || 0);
      const activeLeaders = new Set(((STOCK_SLEEVE && STOCK_SLEEVE.allocations) || []).map(a => a.symbol));
      const stillLeader = activeLeaders.has(pos.symbol);
      if (sl > 0 && liveSpot <= sl) {
        return { level: "SL", cls: "badge-bear", tag: "🛑 破位止蝕", pnlUsd, pnlPct, liveSpot, canExtend: false, msg: `現價 $${fmt(liveSpot)} 已收穿止蝕位 $${fmt(sl)}，留意紀律離場` };
      }
      if (remD <= 0) {
        if (stillLeader) {
          return { level: "HOLD_LEADER", cls: "badge-bull", tag: "✅ 強勢榜 · 免賣續抱", pnlUsd, pnlPct, liveSpot, canExtend: true, msg: `已滿 24 日但 ${pos.symbol} 仍在雙軌強勢榜，免賣慳差價！可點「順延24日」更新止蝕與檢視日` };
        }
        return { level: "ROTATE", cls: "badge-warn", tag: "⏰ 跌出榜 · 換股輪動", pnlUsd, pnlPct, liveSpot, canExtend: false, msg: `已滿 24 日且已跌出最新強勢精選榜，建議平倉換入新領漲股` };
      }
      return { level: "HOLD", cls: "badge-bull", tag: `持有 · 剩 ${remD}D${stillLeader ? ' · 在榜' : ''}`, pnlUsd, pnlPct, liveSpot, canExtend: false, msg: `現價 $${fmt(liveSpot)} · 止蝕 $${fmt(sl)} · 檢視日 ${pos.exit_review_date || '—'}` };
    }
    function evalPos(pos) {
      const today = (DATA.run_date && DATA.run_date.length === 10) ? DATA.run_date : new Date().toISOString().slice(0, 10);
      const row = ROWS.find(x => x.s === pos.symbol);
      const liveSpot = row ? Number(row.c) : Number(pos.entry_spot || 0);
      const remDte = daysBetween(today, pos.expiry);
      const isBull = pos.opt_type === "CALL";
      const qty = Number(pos.qty || 1);
      const entrySh = Number(pos.entry_debit_sh || 0);

      // Live option spread valuation: prefer exact live contract match in OPTIONS, else BS vertical mark
      const exactOpt = OPTIONS.find(o =>
        o.symbol === pos.symbol && o.expiry === pos.expiry && o.primary_opt_type === pos.opt_type &&
        Math.abs(Number(o.primary_long_strike) - Number(pos.long_strike)) < 0.01 &&
        Math.abs(Number(o.primary_short_strike) - Number(pos.short_strike)) < 0.01
      );
      const symOpt = OPTIONS.find(o => o.symbol === pos.symbol);
      const ivEst = symOpt && symOpt.iv_pct ? Number(symOpt.iv_pct) / 100.0 : (row && row.hv20 ? Number(row.hv20) / 100.0 : 0.28);
      const estSh = exactOpt && exactOpt.primary_debit_sh
        ? Number(exactOpt.primary_debit_sh)
        : bsVerticalJs(liveSpot, Number(pos.long_strike), Number(pos.short_strike), Math.max(0, remDte) / 365.0, ivEst, isBull);
      const pnlUsd = entrySh > 0 ? ((estSh - entrySh) * 100.0 - 2.60) * qty : 0;
      const pnlPct = entrySh > 0 ? ((estSh - entrySh) / entrySh) * 100.0 : 0;
      const slSh = Number(pos.gtc_sl_sh || (entrySh * 0.60));
      const stkSl = Number(pos.stock_sl || 0);
      const stkSlBroken = stkSl > 0 && ((isBull && liveSpot <= stkSl) || (!isBull && liveSpot >= stkSl));

      if (remDte <= 0) return { level: "URGENT", cls: "badge-bear", tag: "已到期", estSh, pnlUsd, pnlPct, msg: `請核對結算並移除`, liveSpot };
      if ((isBull && liveSpot >= pos.short_strike * 0.996) || (!isBull && liveSpot <= pos.short_strike * 1.004) || (pos.gtc_tp_sh && estSh >= Number(pos.gtc_tp_sh) * 0.99)) {
        return { level: "TP", cls: "badge-bull", tag: "🎉 達標止盈", estSh, pnlUsd, pnlPct, msg: `現價 $${fmt(liveSpot)} · 估價 $${fmt(estSh)} 已達 GTC 止盈 $${pos.gtc_tp_sh} 區間！`, liveSpot };
      }
      if (stkSlBroken || (slSh > 0 && estSh <= slSh)) {
        return { level: "SL", cls: "badge-bear", tag: "🛑 收市止蝕警戒", estSh, pnlUsd, pnlPct, msg: `現價 $${fmt(liveSpot)}${stkSl > 0 ? ' (正股止蝕 $' + fmt(stkSl) + ')' : ''} · 期權估價 $${fmt(estSh)} ≤ 止蝕參考 $${fmt(slSh)}`, liveSpot };
      }
      if (remDte <= 14) {
        return { level: "ROLL", cls: "badge-warn", tag: `剩 ${remDte} 日換月`, estSh, pnlUsd, pnlPct, msg: `已進入 14 日內（估價 $${fmt(estSh)}），考慮平倉收返殘值或換下月`, liveSpot };
      }
      return { level: "HOLD", cls: "badge-soft", tag: `安心持有 ${remDte}D`, estSh, pnlUsd, pnlPct, msg: `正股 $${fmt(liveSpot)} · 期權估價 $${fmt(estSh)} · 續掛 GTC 止盈 $${pos.gtc_tp_sh}`, liveSpot };
    }

    function renderPositionTracker() {
      const optList = loadSavedPositions();
      const stkList = loadStockPositions();
      document.getElementById("headerPosCount").textContent = String(optList.length + stkList.length);
      document.getElementById("stockPosCountBadge").textContent = String(stkList.length);
      document.getElementById("optPosCountBadge").textContent = String(optList.length);

      const stkWrap = document.getElementById("myStockPositionsWrap");
      const optWrap = document.getElementById("myPositionsWrap");
      const banner = document.getElementById("posAlertBanner");

      const stkEvals = stkList.map(p => ({ p, ev: evalStockPos(p) }));
      const optEvals = optList.map(p => ({ p, ev: evalPos(p) }));
      const alerts = [
        ...stkEvals.filter(x => x.ev.level !== "HOLD" && x.ev.level !== "HOLD_LEADER").map(x => `${x.p.symbol}(正股)[${x.ev.tag}]`),
        ...optEvals.filter(x => x.ev.level !== "HOLD").map(x => `${x.p.symbol}(期權)[${x.ev.tag}]`),
      ];
      if (alerts.length) {
        banner.classList.remove("hidden");
        banner.innerHTML = `<b>🔔 小脈提醒你有 ${alerts.length} 個持倉需處理：</b> ` + alerts.map(t => `<span class="mono">${escHtml(t)}</span>`).join(" · ");
      } else {
        banner.classList.add("hidden");
      }

      if (!stkList.length) {
        stkWrap.innerHTML = `<div style="font-size:12px;color:var(--ink-muted);padding:9px 11px;border-radius:12px;background:var(--surface-soft);">未有正股碎股持倉～按上方 <b>「⚡ 一鍵全記正股」</b> 或單卡 <b>「＋記正股」</b> 即會自動追蹤浮動盈虧、止蝕同 24 日強勢續抱！</div>`;
      } else {
        stkWrap.innerHTML = stkEvals.map(({ p, ev }) => {
          const isEd = editingPosKey === p.key;
          const edRow = isEd ? `
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:6px;padding-top:6px;border-top:1px dashed var(--line);font-size:11px;">
              <span>股數 <input type="number" step="0.0001" class="mono ed-stk-sh" value="${p.shares}" style="width:76px;padding:3px 6px;" /></span>
              <span>買入價 $ <input type="number" step="0.01" class="mono ed-stk-px" value="${p.entry_price}" style="width:76px;padding:3px 6px;" /></span>
              <span>止蝕 $ <input type="number" step="0.01" class="mono ed-stk-sl" value="${p.stock_sl || ''}" style="width:76px;padding:3px 6px;" /></span>
              <button data-sv-stk="${escHtml(p.key)}" class="grad-btn sv-stk-btn" style="padding:4px 10px;font-size:11px;">儲存</button>
              <button class="pill-btn cancel-ed-btn" style="padding:4px 9px;font-size:11px;">取消</button>
            </div>` : "";
          return `
          <div style="display:flex;flex-direction:column;padding:10px 13px;border-radius:14px;background:var(--surface-soft);border:1px solid var(--line);">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
              <div style="display:flex;flex-direction:column;gap:3px;">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <span class="badge ${ev.cls}">${escHtml(ev.tag)}</span>
                  <b class="mono" style="font-size:14px;">${escHtml(p.symbol)}</b>
                  <span class="mono" style="font-size:12px;color:var(--ink-muted);">${fmt(p.shares, 4)} 股 · 成本 $${fmt(p.cost_usd, 0)} (@$${fmt(p.entry_price)})</span>
                  <span class="mono" style="font-size:12px;font-weight:800;color:${ev.pnlUsd >= 0 ? 'var(--mint)' : 'var(--bear)'};">${ev.pnlUsd >= 0 ? '+' : ''}$${fmt(ev.pnlUsd, 1)} (${ev.pnlPct >= 0 ? '+' : ''}${fmt(ev.pnlPct, 2)}%)</span>
                </div>
                <div style="font-size:12px;color:var(--ink-muted);">${escHtml(ev.msg)}</div>
              </div>
              <div style="display:flex;gap:5px;flex-wrap:wrap;">
                ${ev.canExtend ? `<button data-ext-stk="${escHtml(p.key)}" class="grad-btn ext-stk-btn" style="padding:4px 10px;font-size:11px;">順延24日</button>` : ''}
                <button data-ed="${escHtml(p.key)}" class="pill-btn ed-pos-btn" style="font-size:11px;padding:4px 9px;">✏️ 改倉</button>
                <button data-rm-stk="${escHtml(p.key)}" class="pill-btn rm-stk-btn" style="font-size:11px;padding:4px 9px;">移除</button>
              </div>
            </div>
            ${edRow}
          </div>`;
        }).join("");
        stkWrap.querySelectorAll(".rm-stk-btn").forEach(btn => btn.addEventListener("click", () => removeStockPosition(btn.dataset.rmStk)));
        stkWrap.querySelectorAll(".ext-stk-btn").forEach(btn => btn.addEventListener("click", () => extendStockLeader24d(btn.dataset.extStk)));
        stkWrap.querySelectorAll(".ed-pos-btn").forEach(btn => btn.addEventListener("click", () => {
          editingPosKey = (editingPosKey === btn.dataset.ed) ? null : btn.dataset.ed;
          renderPositionTracker();
        }));
        stkWrap.querySelectorAll(".cancel-ed-btn").forEach(btn => btn.addEventListener("click", () => { editingPosKey = null; renderPositionTracker(); }));
        stkWrap.querySelectorAll(".sv-stk-btn").forEach(btn => btn.addEventListener("click", () => {
          const box = btn.closest("div");
          const sh = Math.max(0.0001, Number(box.querySelector(".ed-stk-sh").value) || 0);
          const px = Math.max(0.01, Number(box.querySelector(".ed-stk-px").value) || 0);
          const sl = Number(box.querySelector(".ed-stk-sl").value) || 0;
          const list = loadStockPositions();
          const hit = list.find(x => x.key === btn.dataset.svStk);
          if (hit && sh > 0 && px > 0) {
            hit.shares = Math.round(sh * 10000) / 10000;
            hit.entry_price = Math.round(px * 100) / 100;
            hit.cost_usd = Math.round(sh * px * 100) / 100;
            if (sl > 0) hit.stock_sl = Math.round(sl * 100) / 100;
          }
          editingPosKey = null;
          saveStockPositions(list);
        }));
      }

      if (!optList.length) {
        optWrap.innerHTML = `<div style="font-size:12px;color:var(--ink-muted);padding:9px 11px;border-radius:12px;background:var(--surface-soft);">未有期權價差持倉～見到心水推薦按 <b>「＋記倉」</b>，小脈自動幫你估算期權浮動盈虧、盯止盈止蝕同換月！</div>`;
      } else {
        optWrap.innerHTML = optEvals.map(({ p, ev }) => {
          const isEd = editingPosKey === p.key;
          const edRow = isEd ? `
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:6px;padding-top:6px;border-top:1px dashed var(--line);font-size:11px;">
              <span>張數 <input type="number" step="1" min="1" class="mono ed-opt-qty" value="${p.qty || 1}" style="width:54px;padding:3px 6px;" /></span>
              <span>開倉 $/股 <input type="number" step="0.01" class="mono ed-opt-dr" value="${p.entry_debit_sh || ''}" style="width:68px;padding:3px 6px;" /></span>
              <span>止盈 $/股 <input type="number" step="0.01" class="mono ed-opt-tp" value="${p.gtc_tp_sh || ''}" style="width:68px;padding:3px 6px;" /></span>
              <span>正股止蝕 $ <input type="number" step="0.01" class="mono ed-opt-sl" value="${p.stock_sl || ''}" style="width:74px;padding:3px 6px;" /></span>
              <button data-sv-opt="${escHtml(p.key)}" class="grad-btn sv-opt-btn" style="padding:4px 10px;font-size:11px;">儲存</button>
              <button class="pill-btn cancel-ed-btn" style="padding:4px 9px;font-size:11px;">取消</button>
            </div>` : "";
          return `
          <div style="display:flex;flex-direction:column;padding:10px 13px;border-radius:14px;background:var(--surface-soft);border:1px solid var(--line);">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
              <div style="display:flex;flex-direction:column;gap:3px;">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <span class="badge ${ev.cls}">${escHtml(ev.tag)}</span>
                  <b class="mono" style="font-size:14px;">${escHtml(p.symbol)}</b>
                  <span class="mono" style="font-size:12px;color:var(--ink-muted);">${p.qty}張 · $${p.long_strike}/${p.short_strike}${p.opt_type[0]} · @${fmt(p.entry_debit_sh)} · ${escHtml(p.expiry)}</span>
                  <span class="mono" style="font-size:12px;font-weight:800;color:${ev.pnlUsd >= 0 ? 'var(--mint)' : 'var(--bear)'};">${ev.pnlUsd >= 0 ? '+' : ''}$${fmt(ev.pnlUsd, 1)} (${ev.pnlPct >= 0 ? '+' : ''}${fmt(ev.pnlPct, 1)}%)</span>
                </div>
                <div style="font-size:12px;color:var(--ink-muted);">${escHtml(ev.msg)}</div>
              </div>
              <div style="display:flex;gap:5px;flex-wrap:wrap;">
                <button data-ed="${escHtml(p.key)}" class="pill-btn ed-opt-btn" style="font-size:11px;padding:4px 9px;">✏️ 改倉</button>
                <button data-rm="${escHtml(p.key)}" class="pill-btn rm-pos-btn" style="font-size:11px;padding:4px 9px;">移除</button>
              </div>
            </div>
            ${edRow}
          </div>`;
        }).join("");
        optWrap.querySelectorAll(".rm-pos-btn").forEach(btn => btn.addEventListener("click", () => removeTrackedPosition(btn.dataset.rm)));
        optWrap.querySelectorAll(".ed-opt-btn").forEach(btn => btn.addEventListener("click", () => {
          editingPosKey = (editingPosKey === btn.dataset.ed) ? null : btn.dataset.ed;
          renderPositionTracker();
        }));
        optWrap.querySelectorAll(".cancel-ed-btn").forEach(btn => btn.addEventListener("click", () => { editingPosKey = null; renderPositionTracker(); }));
        optWrap.querySelectorAll(".sv-opt-btn").forEach(btn => btn.addEventListener("click", () => {
          const box = btn.closest("div");
          const qty = Math.max(1, Math.round(Number(box.querySelector(".ed-opt-qty").value) || 1));
          const dr = Math.max(0.05, Number(box.querySelector(".ed-opt-dr").value) || 0);
          const tp = Math.max(0.05, Number(box.querySelector(".ed-opt-tp").value) || 0);
          const sl = Number(box.querySelector(".ed-opt-sl").value) || 0;
          const list = loadSavedPositions();
          const hit = list.find(x => x.key === btn.dataset.svOpt);
          if (hit) {
            hit.qty = qty;
            if (dr > 0) {
              hit.entry_debit_sh = Math.round(dr * 100) / 100;
              hit.gtc_sl_sh = Math.round(dr * 0.60 * 100) / 100;
            }
            if (tp > 0) hit.gtc_tp_sh = Math.round(tp * 100) / 100;
            if (sl > 0) hit.stock_sl = Math.round(sl * 100) / 100;
          }
          editingPosKey = null;
          savePositions(list);
        }));
      }
    }
    document.getElementById("clearStockPosBtn").addEventListener("click", () => saveStockPositions([]));
    document.getElementById("clearOptPosBtn").addEventListener("click", () => savePositions([]));
    document.getElementById("clearClosedBtn").addEventListener("click", () => { saveStockPositions([]); savePositions([]); });
    document.getElementById("exportPosBtn").addEventListener("click", () => {
      const bundle = { schema: "quantpulse_dual_v1", exported_at: new Date().toISOString(), stocks: loadStockPositions(), options: loadSavedPositions() };
      const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `quantpulse_dual_positions_${DATA.run_date || "backup"}.json`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    });
    document.getElementById("importPosBtn").addEventListener("click", () => document.getElementById("importPosFile").click());
    document.getElementById("importPosFile").addEventListener("change", (ev) => {
      const f = ev.target.files && ev.target.files[0];
      if (!f) return;
      const rd = new FileReader();
      rd.onload = () => {
        try {
          const parsed = JSON.parse(String(rd.result || "[]"));
          if (Array.isArray(parsed)) {
            savePositions(parsed);
          } else if (parsed && typeof parsed === "object") {
            if (Array.isArray(parsed.options)) savePositions(parsed.options);
            if (Array.isArray(parsed.stocks)) saveStockPositions(parsed.stocks);
          }
        } catch (e) {}
      };
      rd.readAsText(f);
      ev.target.value = "";
    });

    function renderHero() {
      const reg = REGIME || {};
      const u = reg.us_regime || "NEUTRAL_CHOP";
      const allocs = (TARGET_PORT && TARGET_PORT.allocations) || [];
      const b = document.getElementById("heroRegimeBadge");
      if (u === "RISK_ON") { b.className = "badge badge-bull"; b.textContent = "☀️ 多頭順風"; }
      else if (u === "RISK_OFF") { b.className = "badge badge-bear"; b.textContent = "☂️ 高波防禦"; }
      else { b.className = "badge badge-warn"; b.textContent = "🌤 震盪均衡"; }
      document.getElementById("datePill").textContent = `${DATA.run_date} · ${DATA.app_version || 'v6.0'}${DATA.git_commit ? ' (' + DATA.git_commit + ')' : ''}`;
      document.getElementById("heroMiniMarket").textContent = `SPY $${fmt(reg.spy_close ?? 0, 2)} · VIX ${fmt(reg.vix ?? 0, 1)} · 10Y ${fmt(reg.tnx_yield ?? 0, 2)}%`;
      const cashPct = fmt((TARGET_PORT && TARGET_PORT.cash_reserve_pct) ?? 100, 1);
      const speech = allocs.length
        ? `今日嚴選 ${allocs.length} 張高質素「賺大過蝕」價差，其餘 ${cashPct}% 現金穩穩收息～已同時標明止盈同收市止蝕參考！`
        : `今日大市未有啱心水嘅靚價單，寧缺勿濫！100% 資金留喺現金池安全收息，等機會再出手～`;
      document.getElementById("heroSpeech").textContent = speech;
      document.getElementById("mainHeading").textContent = allocs.length
        ? `小脈今日精選：${allocs.map(a => a.symbol).join("、")} ✨`
        : `今日安心觀望，守護本金最緊要 ✨`;

      // FOMC & Bond Yield Impact Banner
      const rb = document.getElementById("macroRateBanner");
      const rr = reg.rate_regime || "RATE_STABLE";
      const rCls = (rr === "RATE_SHOCK_UP" || reg.fomc_window) ? "badge-bear" : (rr === "RATE_ELEVATED" ? "badge-warn" : (rr === "RATE_EASING" ? "badge-bull" : "badge-soft"));
      const fomcTxt = reg.next_fomc_date
        ? `📅 下次議息 ${reg.next_fomc_date}（倒數 ${reg.days_to_fomc} 日${reg.next_fomc_has_dotplot ? ' · 點陣圖' : ''}）`
        : `📅 議息排期待更新`;
      rb.innerHTML = `
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span class="badge ${rCls}">${escHtml(reg.rate_label_zh || '利率平穩')}</span>
          <span class="mono" style="font-weight:700;">10Y ${fmt(reg.tnx_yield ?? 0, 2)}% (5日 ${(reg.tnx_5d_chg_bps ?? 0) >= 0 ? '+' : ''}${fmt(reg.tnx_5d_chg_bps ?? 0, 0)}bps) · 短債 ${fmt(reg.irx_yield ?? 0, 2)}%</span>
          <span class="badge badge-soft">${escHtml(fomcTxt)}</span>
        </div>
        <div style="color:var(--ink-muted);line-height:1.4;">${escHtml(reg.rate_summary_zh || '')}</div>`;
    }

    function computeFittedBasket() {
      const preset = ALLOC_PRESETS[allocMode] || ALLOC_PRESETS.dual;
      const userCap = Math.max(1000, Number(document.getElementById("portCapInput").value) || 8000);
      const regScale = Number((STOCK_SLEEVE && STOCK_SLEEVE.regime_scale) ?? (REGIME.us_regime === "RISK_OFF" ? 0.50 : 1.0));
      const effStockPct = preset.stockPct * regScale;
      const stockBudget = userCap * effStockPct;
      const optBudget = userCap * preset.optPct;

      // Track A: Stock fractional leaders (v6.0 Inverse-Volatility Risk Parity weights!)
      const stkAll = (STOCK_SLEEVE && Array.isArray(STOCK_SLEEVE.allocations)) ? STOCK_SLEEVE.allocations : [];
      const stkFitted = [];
      let usedStock = 0;
      if (stockBudget > 0 && stkAll.length > 0) {
        const rawW = stkAll.map(s => Number(s.weight_in_sleeve_pct) > 0 ? Number(s.weight_in_sleeve_pct) : (100 / stkAll.length));
        const totW = rawW.reduce((acc, v) => acc + v, 0) || 100;
        stkAll.forEach((s, idx) => {
          const wNorm = rawW[idx] / totW;
          const perTicket = Math.round(stockBudget * wNorm * 100) / 100;
          const sh = s.spot > 0 ? Math.round((perTicket / s.spot) * 10000) / 10000 : 0;
          usedStock += perTicket;
          stkFitted.push({ ...s, weightPctNorm: Math.round(wNorm * 1000) / 10, allocUsd: perTicket, allocShares: sh });
        });
      }

      // Track B: v5.6 TIER_1 Option Debit Spreads
      const allocs = (TARGET_PORT && TARGET_PORT.allocations) || [];
      let usedOpt = 0, maxP = 0;
      const fitted = [];
      if (optBudget > 0) {
        allocs.forEach(a => {
          if (usedOpt + a.debit_usd <= optBudget + 25) {
            const mult = Math.max(1, Math.min(3, Math.floor((optBudget / Math.max(3, allocs.length)) / a.debit_usd) || 1));
            const effQty = (usedOpt + a.debit_usd * mult <= optBudget) ? mult : 1;
            usedOpt += a.debit_usd * effQty;
            maxP += a.max_profit_usd * effQty;
            fitted.push({ ...a, effQty });
          }
        });
      }

      const cashUsd = Math.max(0, userCap - usedStock - usedOpt);
      return {
        preset, regScale, effStockPct, userCap, stockBudget, optBudget,
        usedStock, stkFitted,
        usedOpt, maxP, fitted,
        cashUsd, cashPct: (cashUsd / userCap) * 100,
      };
    }

    function renderToday() {
      document.querySelectorAll(".mode-btn").forEach(b => b.classList.toggle("active", b.dataset.mode === allocMode));
      const pf = PORT_BT || {};
      const sc = pf.structure_comparison || {};
      const yr = formatYearsLabel(getLookbackYears(pf));
      const f = computeFittedBasket();

      const modeStats = allocMode === "dual"
        ? (sc.dual_track_50_25_25 || pf)
        : (allocMode === "stock75" ? (sc.stock_swing_75 || pf) : (sc.barbell_spread || pf));
      const dispRet = modeStats.total_return_pct ?? pf.portfolio_total_return_pct ?? 0;
      const dispDd = modeStats.max_dd_pct ?? pf.portfolio_max_dd_pct ?? 0;
      const dispSh = modeStats.sharpe ?? pf.portfolio_sharpe ?? 0;

      const activeTotal = f.usedStock + f.usedOpt;
      const skyTitle = allocMode === "dual"
        ? "⚡ 雙軌投入 (正股 + 期權)"
        : (allocMode === "stock75" ? "📈 正股碎股投入" : "🎯 今日期權投入");
      const skySub = allocMode === "dual"
        ? `正股 $${fmt(f.usedStock, 0)} · 期權 $${fmt(f.usedOpt, 0)}`
        : (allocMode === "stock75" ? `${f.stkFitted.length} 隻領漲 · 零 Theta` : `目標最高賺 +$${fmt(f.maxP, 0)}`);

      document.getElementById("kpiStrip").innerHTML = `
        <div class="kpi-tile kpi-mint">
          <div style="font-size:12px;opacity:.92;font-weight:700;">🛡️ 安心美債現金</div>
          <div class="mono" style="font-size:26px;font-weight:900;margin-top:4px;">$${fmt(f.cashUsd, 0)}</div>
          <div style="font-size:12px;opacity:.92;margin-top:2px;">佔本金 ${fmt(f.cashPct, 1)}%（含未動用預算）</div>
        </div>
        <div class="kpi-tile kpi-sky">
          <div style="font-size:12px;opacity:.92;font-weight:700;">${skyTitle}</div>
          <div class="mono" style="font-size:26px;font-weight:900;margin-top:4px;">$${fmt(activeTotal, 0)}</div>
          <div style="font-size:12px;opacity:.92;margin-top:2px;">${skySub}</div>
        </div>
        <div class="kpi-tile kpi-sakura">
          <div style="font-size:12px;opacity:.92;font-weight:700;">🏆 ${f.preset.label} ${yr.zh}</div>
          <div class="mono" style="font-size:26px;font-weight:900;margin-top:4px;">${fmtSignedPct(dispRet, 1)}</div>
          <div class="mono" style="font-size:12px;opacity:.92;margin-top:2px;">Sharpe ${fmt(dispSh, 2)} · DD ${fmt(dispDd, 1)}%</div>
        </div>`;

      // v6.0 Live Risk Budget, T-Bill Annual Yield & Market Breadth Health Bar
      const worstStkLoss = f.stkFitted.reduce((acc, s) => acc + Math.max(0, (Number(s.spot) - Number(s.stock_sl || (s.spot * 0.92))) * Number(s.allocShares)), 0);
      const worstOptLoss = f.usedOpt;
      const totWorstRisk = worstStkLoss + worstOptLoss;
      const totWorstRiskPct = f.userCap > 0 ? (totWorstRisk / f.userCap) * 100 : 0;
      const liveIrx = Number(REGIME.irx_yield ?? pf.avg_rf_rate_pct ?? 4.2);
      const estAnnualInt = f.cashUsd * (Math.max(0, liveIrx) / 100);
      const breadth200 = Number((STOCK_SLEEVE && STOCK_SLEEVE.breadth_200_pct) ?? 50);
      const brCls = breadth200 >= 50 ? "badge-bull" : (breadth200 >= 30 ? "badge-warn" : "badge-bear");
      document.getElementById("riskHealthBar").innerHTML = `
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span class="badge badge-bear mono">🛡️ 極端全止蝕最大風險 -$${fmt(totWorstRisk, 0)} (-${fmt(totWorstRiskPct, 1)}%)</span>
          <span class="badge badge-bull mono">💵 美債現金預計年息 +$${fmt(estAnnualInt, 0)}/年 (@${fmt(liveIrx, 2)}%)</span>
          <span class="badge ${brCls} mono">📊 市場廣度(&gt;MA200) ${fmt(breadth200, 1)}% · 正股倉位係數 ${Math.round(f.regScale * 100)}%</span>
        </div>
        <div style="color:var(--ink-muted);font-size:11px;">⚖️ 反波動率風險平價 + ATR14/MA200 結構止蝕</div>`;

      // Track A: Stock Sleeve
      const stkCard = document.getElementById("stockTrackCard");
      const stkGrid = document.getElementById("stockPicksGrid");
      const stkAllBtn = document.getElementById("trackAllStockBtn");
      if (f.preset.stockPct <= 0) {
        stkCard.classList.add("hidden");
      } else {
        stkCard.classList.remove("hidden");
        const blkList = (STOCK_SLEEVE && STOCK_SLEEVE.blocked_rate_shock) || [];
        const earnSkip = (STOCK_SLEEVE && STOCK_SLEEVE.blocked_earnings_window) || [];
        const roNote = f.regScale < 1.0 ? ` · 🛡️ 廣度/宏觀自動控倉至 ${Math.round(f.effStockPct * 100)}%` : "";
        const blkNote = blkList.length ? ` · 債息擋截 ${blkList.join("/")}` : "";
        const earnNote = earnSkip.length ? ` · 避開24日內財報 ${earnSkip.join("/")}` : "";
        document.getElementById("stockTrackSub").textContent =
          `預算 $${fmt(f.stockBudget, 0)} (${Math.round(f.effStockPct * 100)}%)${roNote} · ${f.stkFitted.length} 隻風險平價強勢股 · 24日強勢續抱檢視 ${STOCK_SLEEVE.exit_review_date || '—'}${blkNote}${earnNote}`;
        stkAllBtn.classList.toggle("hidden", f.stkFitted.length === 0);
        stkGrid.innerHTML = "";
        if (!f.stkFitted.length) {
          stkGrid.innerHTML = `<div class="pick-card" style="background:var(--surface-soft);font-size:12px;color:var(--ink-muted);">今日未有合資格強勢領漲正股，資金保留喺美債現金池～</div>`;
        } else {
          f.stkFitted.forEach(s => {
            const card = document.createElement("div");
            card.className = "pick-card";
            card.innerHTML = `
              <div style="display:flex;align-items:center;gap:10px;">
                <img class="avatar-ring" style="width:46px;height:46px;" src="${IMGS.bull_guide}" alt="正股多頭" />
                <div style="flex:1;min-width:0;">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <span class="badge badge-bull">📈 碎股多頭</span>
                    <b class="mono" style="font-size:17px;">${escHtml(s.symbol)}</b>
                    <span class="mono" style="font-size:12px;color:var(--ink-muted);">$${fmt(s.spot)} · P${fmt(s.alpha_percentile, 0)} · RS${s.rs_rating}</span>
                    <span class="badge badge-soft mono">⚖️ ${fmt(s.weightPctNorm, 1)}%</span>
                    ${s.earnings_in_window ? `<span class="badge badge-warn">⚠️ ${escHtml(s.earnings_warning_zh || '期內財報')}</span>` : ''}
                  </div>
                  <div style="font-size:11px;color:var(--ink-muted);margin-top:2px;">${escHtml(s.sector || '')} · 波動 ${fmt(s.hv20_pct ?? 22, 0)}% · 距 MA50 ${fmtSignedPct(s.pct_ma50, 1)}</div>
                </div>
                <button class="pill-btn stk-copy-btn" title="一鍵複製券商指令">📋</button>
                <button class="pill-btn stk-chart-btn" title="睇圖表">📈</button>
                <button class="grad-btn track-stk-btn" style="padding:6px 11px;font-size:12px;">＋記正股</button>
              </div>
              <div class="grid-4" style="font-size:11px;">
                <div class="stat-mini"><div style="color:var(--ink-muted);">風險平價投入</div><div class="mono" style="font-weight:800;font-size:13px;">$${fmt(s.allocUsd, 0)}</div></div>
                <div class="stat-mini"><div style="color:var(--ink-muted);">參考碎股數</div><div class="mono" style="font-weight:800;font-size:13px;color:var(--accent);">${fmt(s.allocShares, 3)} 股</div></div>
                <div class="stat-mini"><div style="color:var(--ink-muted);">🛑 ATR/MA200止蝕</div><div class="mono" style="font-weight:800;font-size:13px;color:var(--bear);">$${fmt(s.stock_sl)} (${fmt(s.sl_pct, 1)}%)</div></div>
                <div class="stat-mini"><div style="color:var(--ink-muted);">⏰ 檢視/續抱日</div><div class="mono" style="font-weight:800;font-size:12px;">${(s.exit_review_date || '').slice(5)}</div></div>
              </div>`;
            card.querySelector(".stk-copy-btn").addEventListener("click", () => {
              const ord = `[QuantPulse v6.0 正股碎股] BUY ${s.symbol} ${fmt(s.allocShares, 4)}股 (~$${fmt(s.allocUsd, 0)}, 權重 ${fmt(s.weightPctNorm, 1)}%) @ 限價 $${fmt(s.spot)} | 收市確認止蝕 $${fmt(s.stock_sl)} (${fmt(s.sl_pct, 1)}%) | 24日續抱檢視 ${s.exit_review_date || '—'}`;
              copyOrderTicket(ord, s.symbol);
            });
            card.querySelector(".stk-chart-btn").addEventListener("click", () => openStockChart(s.symbol));
            card.querySelector(".track-stk-btn").addEventListener("click", () => {
              addStockPosition({
                symbol: s.symbol, shares: s.allocShares, entry_price: s.spot,
                cost_usd: s.allocUsd, stock_sl: s.stock_sl, exit_review_date: s.exit_review_date,
              });
            });
            stkGrid.appendChild(card);
          });
        }
      }

      // Track B: Option Debit Spreads
      const optCard = document.getElementById("optTrackCard");
      const optAllBtn = document.getElementById("trackAllOptBtn");
      const grid = document.getElementById("todayPicksGrid");
      if (f.preset.optPct <= 0) {
        optCard.classList.add("hidden");
      } else {
        optCard.classList.remove("hidden");
        optAllBtn.classList.toggle("hidden", f.fitted.length === 0);
        document.getElementById("targetPortSub").textContent =
          `期權預算上限 $${fmt(f.optBudget, 0)} (${Math.round(f.preset.optPct * 100)}%) · 已配 $${fmt(f.usedOpt, 0)} · 未動用留美債現金收息`;

        grid.innerHTML = "";
        f.fitted.forEach(a => {
          const isBull = a.payoff_type === "DEBIT_BULL";
          const card = document.createElement("div");
          card.className = "pick-card";
          const rateWarn = a.rate_sensitive && (REGIME.rate_regime === "RATE_SHOCK_UP" || REGIME.rate_regime === "RATE_ELEVATED" || REGIME.fomc_window);
          card.innerHTML = `
            <div style="display:flex;align-items:center;gap:11px;">
              <img class="avatar-ring" src="${isBull ? IMGS.bull_guide : IMGS.bear_guide}" alt="${isBull ? '多頭' : '防禦'}" />
              <div style="flex:1;min-width:0;">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <span class="badge ${isBull ? 'badge-bull' : 'badge-bear'}">${isBull ? '🟢 買升' : '🔴 買跌'}</span>
                  <b class="mono" style="font-size:18px;">${escHtml(a.symbol)}</b>
                  <span class="mono" style="font-size:12px;color:var(--ink-muted);">$${fmt(a.spot)}</span>
                  <span class="badge badge-soft mono">${escHtml(a.app_version || DATA.app_version || 'v6.0')}</span>
                  ${rateWarn ? `<span class="badge badge-bear">⚠️ 利率敏感</span>` : ''}
                </div>
                <div class="mono" style="font-size:12px;color:var(--ink-muted);margin-top:3px;">BUY $${a.long_strike}${a.opt_type[0]} / SELL $${a.short_strike}${a.opt_type[0]} · ${a.expiry} · 換月 ${a.roll_exit_date.slice(5)}</div>
              </div>
              <button class="pill-btn opt-copy-btn" title="一鍵複製期權價差指令">📋</button>
              <button class="grad-btn track-btn" style="padding:7px 13px;font-size:12px;">＋記倉</button>
            </div>
            <div class="grid-4" style="font-size:12px;">
              <div class="stat-mini"><div style="color:var(--ink-muted);font-size:11px;">成本(最多蝕)</div><div class="mono" style="font-weight:800;font-size:14px;">$${fmt(a.debit_usd * a.effQty, 0)}</div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);font-size:11px;">最高賺 (${fmt(a.reward_risk_ratio, 2)}x)</div><div class="mono" style="font-weight:800;font-size:14px;color:var(--mint);">+$${fmt(a.max_profit_usd * a.effQty, 0)}</div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);font-size:11px;">🎯 GTC +65% 止盈</div><div class="mono" style="font-weight:800;font-size:14px;color:var(--accent);">$${a.gtc_tp_sh}</div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);font-size:11px;">🛑 止蝕 (收市確認)</div><div class="mono" style="font-weight:800;font-size:13px;color:var(--bear);">正股 $${a.stock_sl ? fmt(a.stock_sl) : '—'}</div><div class="mono" style="font-size:10px;color:var(--ink-muted);">期權-40% $${a.gtc_sl_sh ?? '—'}</div></div>
            </div>`;
          card.querySelector(".opt-copy-btn").addEventListener("click", () => {
            const ord = `[QuantPulse v6.0 期權價差] ${a.symbol} (${a.expiry}) BUY ${a.effQty}張 $${a.long_strike}${a.opt_type[0]} / SELL ${a.effQty}張 $${a.short_strike}${a.opt_type[0]} @ 限價淨借方 ≤$${fmt(a.entry_debit_sh)} (總成本 $${fmt(a.debit_usd * a.effQty, 0)}) | 成交即掛 GTC 止盈 $${a.gtc_tp_sh} (+65%) | 收市止蝕參考: 正股 $${a.stock_sl ? fmt(a.stock_sl) : '—'} / 期權 $${a.gtc_sl_sh ?? '—'} | 14DTE換月 ${a.roll_exit_date}`;
            copyOrderTicket(ord, a.symbol);
          });
          card.querySelector(".track-btn").addEventListener("click", () => {
            addTrackedPosition({
              symbol: a.symbol, strategy: a.strategy, expiry: a.expiry, roll_exit_date: a.roll_exit_date,
              long_strike: a.long_strike, short_strike: a.short_strike, opt_type: a.opt_type,
              qty: a.effQty, entry_debit_sh: a.entry_debit_sh, gtc_tp_sh: a.gtc_tp_sh,
              gtc_sl_sh: a.gtc_sl_sh, entry_spot: a.spot, stock_sl: a.stock_sl
            });
          });
          grid.appendChild(card);
        });

        if (f.fitted.length < 2) {
          const calm = document.createElement("div");
          calm.className = "pick-card";
          calm.style.background = "var(--surface-soft)";
          calm.style.justifyContent = "center";
          calm.innerHTML = `
            <div style="display:flex;align-items:center;gap:12px;">
              <img class="avatar-ring" src="${IMGS.balance_guide}" alt="小雅" />
              <div>
                <div style="font-weight:900;font-size:14px;color:var(--accent);">小雅話你知：期權寧缺勿濫～</div>
                <div style="font-size:12px;color:var(--ink-muted);line-height:1.5;margin-top:3px;">
                  未動用期權預算（連同底盤共 <b>$${fmt(f.cashUsd, 0)} / ${fmt(f.cashPct, 1)}%</b>）穩放美債池收息；${allocMode === "dual" ? '正股碎股軌道已幫你自動接力領漲！' : '可按頂部「⚡ 雙軌 50/25/25」改用零 Theta 正股碎股～'}
                </div>
              </div>
            </div>`;
          grid.appendChild(calm);
        }
      }
    }
    document.querySelectorAll(".mode-btn").forEach(btn => {
      btn.addEventListener("click", () => {
        allocMode = btn.dataset.mode;
        try { localStorage.setItem(ALLOC_MODE_KEY, allocMode); } catch (e) {}
        renderToday();
      });
    });
    document.getElementById("trackAllStockBtn").addEventListener("click", () => {
      const f = computeFittedBasket();
      f.stkFitted.forEach(s => {
        addStockPosition({
          symbol: s.symbol, shares: s.allocShares, entry_price: s.spot,
          cost_usd: s.allocUsd, stock_sl: s.stock_sl, exit_review_date: s.exit_review_date,
        });
      });
      document.getElementById("positionsCard").scrollIntoView({ behavior: "smooth", block: "start" });
    });
    document.getElementById("trackAllOptBtn").addEventListener("click", () => {
      const f = computeFittedBasket();
      f.fitted.forEach(a => {
        addTrackedPosition({
          symbol: a.symbol, strategy: a.strategy, expiry: a.expiry, roll_exit_date: a.roll_exit_date,
          long_strike: a.long_strike, short_strike: a.short_strike, opt_type: a.opt_type,
          qty: a.effQty, entry_debit_sh: a.entry_debit_sh, gtc_tp_sh: a.gtc_tp_sh,
          gtc_sl_sh: a.gtc_sl_sh, entry_spot: a.spot
        });
      });
      document.getElementById("positionsCard").scrollIntoView({ behavior: "smooth", block: "start" });
    });
    try {
      const savedCap = localStorage.getItem(ALLOC_CAP_KEY);
      if (savedCap && Number(savedCap) >= 1000) document.getElementById("portCapInput").value = savedCap;
    } catch (e) {}
    document.getElementById("portCapInput").addEventListener("input", () => {
      try { localStorage.setItem(ALLOC_CAP_KEY, String(document.getElementById("portCapInput").value || 8000)); } catch (e) {}
      renderToday();
    });

    function renderExplore() {
      const q = document.getElementById("optSearchInput").value.trim().toLowerCase();
      const showT3 = document.getElementById("showBlockedChk").checked;
      const list = OPTIONS.filter(o => {
        if (!showT3 && o.tier === "TIER_3") return false;
        if (exploreDir === "BULL" && o.primary_payoff_type !== "DEBIT_BULL") return false;
        if (exploreDir === "BEAR" && o.primary_payoff_type !== "DEBIT_BEAR") return false;
        if (q && !(o.symbol.toLowerCase().includes(q) || (o.name || "").toLowerCase().includes(q))) return false;
        return true;
      });
      const grid = document.getElementById("exploreCardsGrid");
      grid.innerHTML = "";
      if (!list.length) {
        grid.innerHTML = `<div class="glass-card" style="padding:18px;font-size:13px;color:var(--ink-muted);text-align:center;">呢個篩選條件暫時未有合資格候選～</div>`;
      } else {
        list.forEach(o => {
          const isBull = o.primary_payoff_type === "DEBIT_BULL";
          const tBadge = o.tier === "TIER_1"
            ? `<span class="badge badge-bull">⭐ 首選</span>`
            : (o.tier === "TIER_2" ? `<span class="badge badge-warn">👀 觀察</span>` : `<span class="badge badge-bear">⛔ 封鎖</span>`);
          const card = document.createElement("div");
          card.className = "pick-card";
          const rateWarn = o.rate_sensitive && (REGIME.rate_regime === "RATE_SHOCK_UP" || REGIME.rate_regime === "RATE_ELEVATED" || REGIME.fomc_window);
          card.innerHTML = `
            <div style="display:flex;align-items:center;gap:10px;">
              <img class="avatar-ring" style="width:44px;height:44px;" src="${isBull ? IMGS.bull_guide : IMGS.bear_guide}" alt="" />
              <div style="flex:1;min-width:0;">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  ${tBadge}
                  <b class="mono" style="font-size:16px;">${escHtml(o.symbol)}</b>
                  <span class="mono" style="font-size:12px;color:var(--ink-muted);">$${fmt(o.spot)}</span>
                  ${rateWarn ? `<span class="badge badge-bear">⚠️ 利率</span>` : ''}
                  ${o.rate_shock_blocked ? `<span class="badge badge-bear">🛑 債息擋截</span>` : ''}
                  ${o.spot_stock_alt ? `<span class="badge badge-soft">💡 可改買正股碎股</span>` : ''}
                </div>
                <div class="mono" style="font-size:11px;color:var(--ink-muted);margin-top:2px;">${escHtml(o.primary_legs)}</div>
              </div>
              <button class="pill-btn exp-copy" style="font-weight:700;" title="複製落盤指令">📋</button>
              <button class="pill-btn exp-chart" style="font-weight:700;" title="睇圖表分析">📈</button>
              <button class="pill-btn exp-track" style="font-weight:800;">＋記倉</button>
            </div>
            <div class="grid-4" style="font-size:11px;">
              <div class="stat-mini"><div style="color:var(--ink-muted);">成本 / 最高賺</div><div class="mono" style="font-weight:800;">$${fmt(o.primary_capital_1c, 0)} / <span style="color:var(--mint);">+$${fmt(o.primary_credit_1c, 0)}</span></div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);">🎯 GTC止盈</div><div class="mono" style="font-weight:800;color:var(--accent);">$${o.primary_gtc_tp_sh}</div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);">🛑 止蝕(收市)</div><div class="mono" style="font-weight:800;color:var(--bear);">$${o.stock_sl ? fmt(o.stock_sl) : '—'}</div><div class="mono" style="font-size:10px;color:var(--ink-muted);">期權 $${o.primary_gtc_sl_sh ?? '—'}</div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);">歷史勝率</div><div class="mono" style="font-weight:800;">${fmt(o.primary_emp_touch_pop ?? o.primary_pop, 1)}%</div></div>
            </div>`;
          card.querySelector(".exp-copy").addEventListener("click", () => {
            const ord = `[QuantPulse v6.0 期權候選 ${o.tier}] ${o.symbol} (${o.expiry}) ${o.primary_legs} | GTC 止盈 $${o.primary_gtc_tp_sh} | 收市止蝕參考: 正股 $${o.stock_sl ? fmt(o.stock_sl) : '—'} / 期權 $${o.primary_gtc_sl_sh ?? '—'} | 換月 ${o.roll_exit_date}`;
            copyOrderTicket(ord, o.symbol);
          });
          card.querySelector(".exp-chart").addEventListener("click", () => openStockChart(o.symbol));
          card.querySelector(".exp-track").addEventListener("click", () => {
            addTrackedPosition({
              symbol: o.symbol, strategy: o.rec_strategy, expiry: o.expiry, roll_exit_date: o.roll_exit_date,
              long_strike: o.primary_long_strike, short_strike: o.primary_short_strike, opt_type: o.primary_opt_type,
              qty: 1, entry_debit_sh: o.primary_debit_sh, gtc_tp_sh: o.primary_gtc_tp_sh,
              gtc_sl_sh: o.primary_gtc_sl_sh, entry_spot: o.spot, stock_sl: o.stock_sl
            });
            setTab("today");
          });
          grid.appendChild(card);
        });
      }

      const bulls = ROWS.filter(r => r.act === "BULL_ALPHA").slice(0, 8);
      const bears = ROWS.filter(r => r.act === "BEAR_SHORT").slice(0, 8);
      document.getElementById("focusStocksWrap").innerHTML = `
        <div><b>🟢 多頭強勢：</b> ${bulls.map(x => `<span class="badge badge-bull mono" style="margin:2px;">${x.s} $${fmt(x.c, 0)}</span>`).join("") || "—"}</div>
        <div><b>🔴 空頭弱勢：</b> ${bears.map(x => `<span class="badge badge-bear mono" style="margin:2px;">${x.s} $${fmt(x.c, 0)}</span>`).join("") || "—"}</div>`;
    }
    document.querySelectorAll(".dir-filter-btn").forEach(btn => {
      btn.addEventListener("click", () => {
        exploreDir = btn.dataset.dir;
        document.querySelectorAll(".dir-filter-btn").forEach(b => b.classList.toggle("active", b === btn));
        renderExplore();
      });
    });
    document.getElementById("showBlockedChk").addEventListener("change", renderExplore);
    document.getElementById("optSearchInput").addEventListener("input", renderExplore);

    function renderRecord() {
      const pf = PORT_BT || {};
      const yr = formatYearsLabel(getLookbackYears(pf));
      const initCap = pf.initial_capital ?? 8000;
      document.getElementById("eqChartTitle").textContent =
        `📈 $${fmt(initCap, 0)} 槓鈴 ${yr.zh}成績（vs 標普 SPY）`;

      const rfBadge = document.getElementById("rfRateBadge");
      if (pf.rf_rate_source || (pf.avg_rf_rate_pct !== undefined && pf.avg_rf_rate_pct !== null)) {
        const isDyn = pf.rf_rate_source === "^IRX_dynamic";
        const avgStr = (pf.avg_rf_rate_pct !== undefined && pf.avg_rf_rate_pct !== null) ? ` 均值 ${fmt(pf.avg_rf_rate_pct, 2)}%` : "";
        rfBadge.className = `badge ${isDyn ? "badge-bull" : "badge-warn"}`;
        rfBadge.textContent = isDyn ? `🏦 ^IRX 動態利率${avgStr}` : `🏦 靜態利率${avgStr}`;
      } else {
        rfBadge.className = "badge badge-soft hidden";
        rfBadge.textContent = "";
      }

      document.getElementById("chartSub").textContent =
        `${pf.start_date || ''} 至 ${pf.end_date || ''}（${yr.zh} · 5 相位平均 · 基準滑點 $${fmt(pf.baseline_slippage_sh ?? 0.04, 2)}/股）`;

      const cagrTxt = (pf.portfolio_cagr_pct !== undefined && pf.portfolio_cagr_pct !== null)
        ? ` · 年化 ${fmtSignedPct(pf.portfolio_cagr_pct, 1)}`
        : "";
      document.getElementById("simpleMetricsGrid").innerHTML = [
        [`${yr.zh}總回報`, fmtSignedPct(pf.portfolio_total_return_pct ?? 0, 1), `終值 $${fmt(pf.ending_equity ?? 0, 0)}${cagrTxt}`, "var(--mint)"],
        ["最大回撤", `${fmt(pf.portfolio_max_dd_pct ?? 0, 1)}%`, `標普 ${fmt(pf.spy_max_dd_pct ?? 0, 1)}%`, "var(--accent)"],
        ["交易勝率", `${fmt(pf.spread_win_rate_pct ?? 0, 1)}%`, `均 ${pf.total_spreads_traded ?? 0} 筆`, "#ec4899"],
        ["平均期權佔比", `${fmt(pf.avg_exposure_pct ?? 0, 1)}%`, "其餘現金收息", "#0ea5e9"],
      ].map(([k, v, s, col]) => `
        <div class="glass-card" style="padding:13px;text-align:center;">
          <div style="font-size:11px;color:var(--ink-muted);font-weight:700;">${escHtml(k)}</div>
          <div class="mono" style="font-size:20px;font-weight:900;color:${col};margin-top:3px;">${escHtml(v)}</div>
          <div class="mono" style="font-size:11px;color:var(--ink-muted);margin-top:2px;">${escHtml(s)}</div>
        </div>`).join("");

      const survEl = document.getElementById("survivorshipBanner");
      if (pf.survivorship_note_zh) {
        survEl.innerHTML = `<b>⚠️ 回測偏差與方法揭露：</b>${escHtml(pf.survivorship_note_zh)}`;
        survEl.classList.remove("hidden");
      } else {
        survEl.classList.add("hidden");
        survEl.innerHTML = "";
      }

      const caWrap = document.getElementById("crisisAnnualWrap");
      const crisisList = Array.isArray(pf.crisis_stress) ? pf.crisis_stress : [];
      const annualList = Array.isArray(pf.annual_returns) ? pf.annual_returns : [];
      const pctCls = (v) => (Number(v) >= 0 ? "pos-txt" : "neg-txt");
      const parts = [];
      if (crisisList.length) {
        parts.push(`
          <div class="glass-card" style="padding:14px 16px;">
            <h3 style="margin:0 0 8px;font-size:14px;font-weight:800;">🛡️ 歷史危機壓力測試（大熊市抗跌驗證）</h3>
            <div class="bt-table-wrap">
              <table class="bt-table mono">
                <thead>
                  <tr><th>危機區間</th><th>槓鈴回報</th><th>SPY 回報</th><th>槓鈴最大回撤</th><th>SPY 最大回撤</th></tr>
                </thead>
                <tbody>
                  ${crisisList.map(c => `
                    <tr>
                      <td style="font-weight:700;">${escHtml(c.label)}</td>
                      <td class="${pctCls(c.port_pct)}">${escHtml(fmtSignedPct(c.port_pct, 1))}</td>
                      <td class="${pctCls(c.spy_pct)}">${escHtml(fmtSignedPct(c.spy_pct, 1))}</td>
                      <td>${escHtml(fmtPct(c.port_dd_pct, 1))}</td>
                      <td style="color:var(--ink-muted);">${escHtml(fmtPct(c.spy_dd_pct, 1))}</td>
                    </tr>`).join("")}
                </tbody>
              </table>
            </div>
          </div>`);
      }
      if (annualList.length) {
        parts.push(`
          <div class="glass-card" style="padding:14px 16px;">
            <h3 style="margin:0 0 8px;font-size:14px;font-weight:800;">📅 年度收益與回撤明細（${yr.zh}逐年對比 SPY）</h3>
            <div class="bt-table-wrap">
              <table class="bt-table mono">
                <thead>
                  <tr><th>年份</th><th>槓鈴回報</th><th>SPY 回報</th><th>超額表現</th><th>槓鈴回撤</th><th>SPY 回撤</th></tr>
                </thead>
                <tbody>
                  ${annualList.map(r => `
                    <tr>
                      <td style="font-weight:800;">${escHtml(r.year)}</td>
                      <td class="${pctCls(r.port_pct)}">${escHtml(fmtSignedPct(r.port_pct, 1))}</td>
                      <td class="${pctCls(r.spy_pct)}">${escHtml(fmtSignedPct(r.spy_pct, 1))}</td>
                      <td class="${pctCls(r.excess_pct)}">${escHtml(fmtSignedPct(r.excess_pct, 1))}</td>
                      <td>${escHtml(fmtPct(r.port_dd_pct, 1))}</td>
                      <td style="color:var(--ink-muted);">${escHtml(fmtPct(r.spy_dd_pct, 1))}</td>
                    </tr>`).join("")}
                </tbody>
              </table>
            </div>
          </div>`);
      }
      if (parts.length) {
        caWrap.innerHTML = parts.join("");
        caWrap.classList.remove("hidden");
      } else {
        caWrap.innerHTML = "";
        caWrap.classList.add("hidden");
      }

      const sc = pf.structure_comparison || {};
      const scRows = [sc.dual_track_50_25_25, sc.stock_swing_75, sc.barbell_spread, sc.stock_swing_50, sc.single_leg_call].filter(Boolean);
      const scEl = document.getElementById("structComparePanel");
      if (scEl) {
        scEl.innerHTML = scRows.length
          ? `<div class="bt-table-wrap"><table class="bt-table mono">
              <thead><tr><th>結構方案</th><th>10年總回報</th><th>年化 CAGR</th><th>最大回撤</th><th>Sharpe</th><th>Calmar</th></tr></thead>
              <tbody>
                ${scRows.map(r => `<tr>
                  <td style="font-weight:700;">${escHtml(r.label_zh)}</td>
                  <td class="${pctCls(r.total_return_pct)}">${escHtml(fmtSignedPct(r.total_return_pct, 1))}</td>
                  <td>${escHtml(fmtSignedPct(r.cagr_pct, 1))}</td>
                  <td>${escHtml(fmtPct(r.max_dd_pct, 1))}</td>
                  <td style="font-weight:800;">${escHtml(fmt(r.sharpe, 2))}</td>
                  <td>${r.calmar !== undefined ? escHtml(fmt(r.calmar, 2)) : '—'}</td>
                </tr>`).join("")}
              </tbody>
            </table></div>
            <div style="color:var(--ink-muted);line-height:1.5;">
              💡 結論：<b>單腿裸買 Call</b> 遇 VRP 及 Theta 侵蝕（大熊市回撤極深），絕不建議 $8,000 小帳戶重倉；<b>v6.0 雙軌 50/25/25</b> 結合反波動率風險平價正股與 2 腿正偏度價差，兼顧長線爆發力與熊市抗跌；若偏好極低回撤與零期權摩擦，<b>純碎股穩健 75/0/25</b> 擁有最高 Sharpe (1.07) 與 Calmar (1.13)！
            </div>`
          : `<div style="color:var(--ink-muted);">暫無結構比較數據。</div>`;
      }

      const coh = pf.cohort_returns_pct || {};
      const st = pf.stress_tests || {};
      document.getElementById("stressTestPanel").innerHTML = `
        <div style="font-size:12px;color:var(--ink-muted);" class="mono">
          週一至五相位：${Object.entries(coh).map(([d, v]) => `${escHtml(d)} ${v >= 0 ? '+' : ''}${fmt(v, 1)}%`).join(" · ")}
        </div>
        <div style="font-size:12px;" class="mono">
          盈虧歸因：利息 <b>$${fmt(pf.avg_cash_interest_usd ?? 0, 0)}</b> · Bull <b>$${fmt(pf.avg_bull_pnl_usd ?? 0, 0)}</b> · Bear <b>$${fmt(pf.avg_bear_pnl_usd ?? 0, 0)}</b>
        </div>
        <div class="grid-5" style="font-size:11px;">
          ${[
            ["$0.02 滑點", st.slip_002],
            ["$0.04 基準", st.slip_004],
            ["$0.06 保守", st.slip_006],
            ["$0.10 壓力", st.slip_010],
            ["純收市價", st.close_only_004],
          ].map(([lbl, o]) => `
            <div class="stat-mini mono">
              <div style="color:var(--ink-muted);">${escHtml(lbl)}</div>
              <div style="font-weight:800;margin-top:2px;">${o ? `${o.return_pct >= 0 ? '+' : ''}${fmt(o.return_pct, 1)}%` : '—'}</div>
            </div>`).join("")}
        </div>`;

      const cats = (CATALYSTS || []).filter(c => c.symbol !== "MACRO/SPY").slice(0, 6);
      document.getElementById("catSimpleWrap").innerHTML = cats.length
        ? cats.map(c => `<div style="padding:9px 11px;border-radius:12px;background:var(--surface-soft);"><b class="mono">${escHtml(c.symbol)}</b> · ${escHtml(c.earnings_date ? '財報 ' + c.earnings_date : (c.dividend_amount || ''))} — <span style="color:var(--ink-muted);">${escHtml(c.summary || '')}</span></div>`).join("")
        : `<div style="color:var(--ink-muted);">暫無迫近特別事件。</div>`;
    }

    // Smooth Colorful Multi-Year Multi-Curve Equity Chart (v6.0 Dual-Track / Stock75 / Barbell vs SPY + Drawdown Tooltip)
    const canvas = document.getElementById("eqCanvas");
    const ctx = canvas.getContext("2d");
    let eqPadRight = 64;
    let eqCurveMode = "all";
    function getEqSeriesBundle() {
      const cv = (PORT_BT && PORT_BT.curve) || [];
      const mc = (PORT_BT && PORT_BT.mode_curves) || {};
      const hasDual = Array.isArray(mc.dual) && mc.dual.length === cv.length;
      const hasS75 = Array.isArray(mc.stock75) && mc.stock75.length === cv.length;
      return { cv, dual: hasDual ? mc.dual : null, stock75: hasS75 ? mc.stock75 : null };
    }
    function computeRunningDd(arr) {
      if (!arr || !arr.length) return [];
      let pk = -Infinity;
      return arr.map(v => {
        const n = Number(v) || 0;
        if (n > pk) pk = n;
        return pk > 0 ? ((n - pk) / pk) * 100 : 0;
      });
    }
    function drawEqChart() {
      const { cv, dual, stock75 } = getEqSeriesBundle();
      if (!cv.length) return;
      const wrap = document.getElementById("chartWrap");
      const rect = wrap.getBoundingClientRect();
      if (rect.width < 20 || rect.height < 20) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const W = rect.width, H = rect.height;

      const barbArr = cv.map(x => Number(x.p));
      const spyArr = cv.map(x => Number(x.spy));
      const activeLines = [];
      if (eqCurveMode === "dual" && dual) {
        activeLines.push({ key: "dual", arr: dual, col: "#8b5cf6", lw: 2.6, fill: "rgba(139,92,246,0.22)" });
      } else if (eqCurveMode === "stock75" && stock75) {
        activeLines.push({ key: "stock75", arr: stock75, col: "#10b981", lw: 2.6, fill: "rgba(16,185,129,0.22)" });
      } else if (eqCurveMode === "barbell" || (!dual && !stock75)) {
        activeLines.push({ key: "barbell", arr: barbArr, col: "#ec4899", lw: 2.6, fill: "rgba(236,72,153,0.22)" });
      } else {
        if (dual) activeLines.push({ key: "dual", arr: dual, col: "#8b5cf6", lw: 2.5, fill: "rgba(139,92,246,0.16)" });
        activeLines.push({ key: "barbell", arr: barbArr, col: "#ec4899", lw: 2.2, fill: null });
        if (stock75) activeLines.push({ key: "stock75", arr: stock75, col: "#10b981", lw: 2.2, fill: null });
      }

      const vals = [...spyArr, ...activeLines.flatMap(l => l.arr)].filter(Number.isFinite);
      if (!vals.length) return;
      const minV = Math.min(...vals) * 0.97, maxV = Math.max(...vals) * 1.02;
      ctx.font = "11px ui-monospace, monospace";
      const fmtDollar = (v) => {
        const av = Math.abs(v);
        if (av >= 100000) return "$" + (v / 1000).toFixed(0) + "k";
        return "$" + Math.round(v).toLocaleString("en-US");
      };
      eqPadRight = Math.max(60, Math.min(82, Math.ceil(ctx.measureText(fmtDollar(maxV)).width) + 12));
      const pad = { top: 16, right: eqPadRight, bottom: 26, left: 10 };
      const pW = Math.max(40, W - pad.left - pad.right), pH = Math.max(40, H - pad.top - pad.bottom);
      ctx.clearRect(0, 0, W, H);
      const xFor = i => pad.left + (i / Math.max(1, cv.length - 1)) * pW;
      const yFor = v => pad.top + ((maxV - v) / Math.max(1, maxV - minV)) * pH;
      const dark = document.body.classList.contains("theme-dark");

      for (let g = 0; g <= 3; g++) {
        const val = minV + (g / 3) * (maxV - minV), y = yFor(val);
        ctx.strokeStyle = dark ? "rgba(196,181,253,0.18)" : "rgba(124,58,237,0.12)";
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
        ctx.fillStyle = dark ? "#c4b5fd" : "#5b587a";
        ctx.fillText(fmtDollar(val), W - pad.right + 6, y + 4);
      }

      const firstYr = parseInt(String(cv[0].d || "").slice(0, 4), 10);
      const lastYr = parseInt(String(cv[cv.length - 1].d || "").slice(0, 4), 10);
      const spanYrs = (Number.isFinite(firstYr) && Number.isFinite(lastYr)) ? (lastYr - firstYr) : 0;
      const maxLabels = Math.max(3, Math.floor(pW / 58));
      const xTicks = [];
      if (spanYrs >= 3) {
        const seen = new Set();
        const yrMarks = [];
        cv.forEach((pt, i) => {
          const yStr = String(pt.d || "").slice(0, 4);
          if (yStr && !seen.has(yStr)) { seen.add(yStr); yrMarks.push({ i, lbl: yStr }); }
        });
        const step = Math.max(1, Math.ceil(yrMarks.length / maxLabels));
        yrMarks.forEach((m, idx) => {
          if (idx % step === 0 || idx === yrMarks.length - 1) xTicks.push(m);
        });
      } else {
        const cnt = Math.min(maxLabels, 5, cv.length);
        for (let k = 0; k < cnt; k++) {
          const idx = cnt === 1 ? 0 : Math.round((k / (cnt - 1)) * (cv.length - 1));
          xTicks.push({ i: idx, lbl: String(cv[idx].d || "").slice(2, 7) });
        }
      }

      let lastDrawnX = -999;
      ctx.fillStyle = dark ? "#c4b5fd" : "#5b587a";
      xTicks.forEach((tk) => {
        const x = xFor(tk.i);
        const tw = ctx.measureText(tk.lbl).width;
        const drawX = Math.max(pad.left, Math.min(W - pad.right - tw, x - tw / 2));
        if (drawX - lastDrawnX < 18) return;
        lastDrawnX = drawX + tw;
        ctx.strokeStyle = dark ? "rgba(196,181,253,0.10)" : "rgba(124,58,237,0.07)";
        ctx.beginPath(); ctx.moveTo(x, pad.top); ctx.lineTo(x, H - pad.bottom); ctx.stroke();
        ctx.fillText(tk.lbl, drawX, H - 8);
      });

      // SPY benchmark dashed line
      ctx.save();
      ctx.strokeStyle = "#06b6d4"; ctx.lineWidth = 1.7; ctx.lineJoin = "round"; ctx.setLineDash([4, 3]); ctx.beginPath();
      spyArr.forEach((v, i) => { const x = xFor(i), y = yFor(v); if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
      ctx.stroke(); ctx.restore();

      // Primary soft gradient fill + crisp lines
      activeLines.forEach((ln) => {
        if (ln.fill) {
          const areaGrad = ctx.createLinearGradient(0, pad.top, 0, H - pad.bottom);
          areaGrad.addColorStop(0, ln.fill);
          areaGrad.addColorStop(1, "rgba(124,58,237,0.01)");
          ctx.beginPath();
          ln.arr.forEach((v, i) => { const x = xFor(i), y = yFor(v); if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
          ctx.lineTo(xFor(ln.arr.length - 1), H - pad.bottom);
          ctx.lineTo(xFor(0), H - pad.bottom);
          ctx.closePath();
          ctx.fillStyle = areaGrad;
          ctx.fill();
        }
        ctx.beginPath();
        ctx.strokeStyle = ln.col;
        ctx.lineWidth = ln.lw;
        ctx.lineJoin = "round";
        ln.arr.forEach((v, i) => { const x = xFor(i), y = yFor(v); if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
        ctx.stroke();
      });
    }
    function showEqTip(clientX) {
      const { cv, dual, stock75 } = getEqSeriesBundle();
      if (!cv.length) return;
      const rect = canvas.getBoundingClientRect();
      const frac = Math.max(0, Math.min(1, (clientX - rect.left - 10) / Math.max(1, rect.width - 10 - eqPadRight)));
      const idx = Math.round(frac * (cv.length - 1));
      const pt = cv[idx];
      const barbDd = computeRunningDd(cv.map(x => x.p))[idx] || 0;
      const dualDd = dual ? (computeRunningDd(dual)[idx] || 0) : 0;
      const s75Dd = stock75 ? (computeRunningDd(stock75)[idx] || 0) : 0;
      const regZh = pt.reg === "RISK_ON" ? "☀️多頭" : (pt.reg === "RISK_OFF" ? "☂️防禦" : "🌤震盪");
      const lines = [`<b>${escHtml(pt.d)}</b> · ${regZh}`];
      if (dual && (eqCurveMode === "all" || eqCurveMode === "dual")) lines.push(`<span style="color:#8b5cf6;">⚡雙軌 $${fmt(dual[idx], 0)}</span> (${fmt(dualDd, 1)}%)`);
      if (stock75 && (eqCurveMode === "all" || eqCurveMode === "stock75")) lines.push(`<span style="color:#10b981;">📈純碎股 $${fmt(stock75[idx], 0)}</span> (${fmt(s75Dd, 1)}%)`);
      if (eqCurveMode === "all" || eqCurveMode === "barbell" || (!dual && !stock75)) lines.push(`<span style="color:#ec4899;">🛡️槓鈴 $${fmt(pt.p, 0)}</span> (${fmt(barbDd, 1)}%)`);
      lines.push(`<span style="color:#06b6d4;">SPY $${fmt(pt.spy, 0)}</span>`);
      const tip = document.getElementById("chartTip");
      tip.classList.remove("hidden");
      tip.innerHTML = lines.join("<br/>");
    }
    document.querySelectorAll(".eq-mode-btn").forEach(btn => {
      btn.addEventListener("click", () => {
        eqCurveMode = btn.dataset.eqm || "all";
        document.querySelectorAll(".eq-mode-btn").forEach(b => b.classList.toggle("active", b === btn));
        requestAnimationFrame(drawEqChart);
      });
    });
    canvas.addEventListener("mousemove", (ev) => showEqTip(ev.clientX));
    canvas.addEventListener("touchmove", (ev) => { if (ev.touches && ev.touches[0]) showEqTip(ev.touches[0].clientX); }, { passive: true });
    canvas.addEventListener("mouseleave", () => document.getElementById("chartTip").classList.add("hidden"));
    canvas.addEventListener("touchend", () => document.getElementById("chartTip").classList.add("hidden"));
    new ResizeObserver(drawEqChart).observe(document.getElementById("chartWrap"));

    // ==================== INTEGRATED TECHNICAL CHART ENGINE (Unlimited Live + D/W/M + Offline) ====================
    let CHARTS = DATA.charts || {};
    const TC_RECENTS_KEY = "quantpulse_chart_recents";
    const LOCAL_CHART_API = "http://127.0.0.1:8080";
    const tcState = {
      sym: "SPY",
      name: "SPDR S&P 500 ETF",
      tf: "daily",
      source: "offline",
      layers: { ma: true, ew: true, ch: true, fib: true, vol: true, macd: true, rsi: true },
      log: false,
      asiaColors: false,
      vStart: 0, vEnd: 120,
      hoverIdx: null, mouseX: null, mouseY: null,
      dragging: false, dragX: 0, dragS: 0, dragE: 0,
      pinchDist: null,
      reqSeq: 0,
      searchSeq: 0,
      searchTimer: null,
      liveCache: {},
      indCache: {},
      curData: null,
    };
    const tcCanvas = document.getElementById("tcCanvas");
    const tcCtx = tcCanvas.getContext("2d");

    function hasNativeChartBridge() {
      return !!(window.QuantBridge && typeof window.QuantBridge.hasLiveChartBridge === "function" && window.QuantBridge.hasLiveChartBridge());
    }
    function setTcMsg(msg) {
      const el = document.getElementById("tcMsg");
      if (!msg) { el.classList.add("hidden"); el.textContent = ""; }
      else { el.textContent = msg; el.classList.remove("hidden"); }
    }
    function setTcSource(src) {
      tcState.source = src;
      const b = document.getElementById("tcSourceBadge");
      if (src === "yahoo_live") { b.className = "badge badge-bull"; b.textContent = "🟢 即時 Yahoo"; }
      else if (src === "local_server") { b.className = "badge badge-bull"; b.textContent = "🚀 本機即時伺服"; }
      else { b.className = "badge badge-soft"; b.textContent = "⚡ 離線快取"; }
    }
    function loadRecents() {
      try { const r = JSON.parse(localStorage.getItem(TC_RECENTS_KEY) || "[]"); return Array.isArray(r) ? r : []; } catch (e) { return []; }
    }
    function saveRecent(sym) {
      const s = String(sym || "").toUpperCase();
      if (!s) return;
      const next = [s, ...loadRecents().filter(x => x !== s)].slice(0, 6);
      try { localStorage.setItem(TC_RECENTS_KEY, JSON.stringify(next)); } catch (e) {}
    }
    function tcSma(arr, p) {
      const out = new Array(arr.length).fill(null);
      let sum = 0;
      for (let i = 0; i < arr.length; i++) {
        sum += arr[i];
        if (i >= p) sum -= arr[i - p];
        if (i >= p - 1) out[i] = sum / p;
      }
      return out;
    }
    function tcEma(arr, p) {
      const out = [];
      const a = 2 / (p + 1);
      let e = arr[0] || 0;
      for (let i = 0; i < arr.length; i++) {
        e = i === 0 ? arr[i] : a * arr[i] + (1 - a) * e;
        out.push(e);
      }
      return out;
    }
    function tcRsi(closes, p) {
      const n = closes.length, out = new Array(n).fill(null);
      if (n <= p) return out;
      let ag = 0, al = 0;
      for (let i = 1; i <= p; i++) { const d = closes[i] - closes[i - 1]; if (d > 0) ag += d; else al -= d; }
      ag /= p; al /= p;
      out[p] = al === 0 ? 100 : 100 - 100 / (1 + ag / al);
      for (let i = p + 1; i < n; i++) {
        const d = closes[i] - closes[i - 1];
        ag = (ag * (p - 1) + (d > 0 ? d : 0)) / p;
        al = (al * (p - 1) + (d < 0 ? -d : 0)) / p;
        out[i] = al === 0 ? 100 : 100 - 100 / (1 + ag / al);
      }
      return out;
    }
    function tcResampleBars(bars, tf) {
      if (tf === "daily" || !bars.length) return bars;
      const buckets = {};
      bars.forEach(b => {
        const ds = b[0];
        let key = ds;
        if (tf === "monthly") key = ds.slice(0, 7);
        else {
          const dt = new Date(ds + "T00:00:00Z");
          const day = dt.getUTCDay() || 7;
          dt.setUTCDate(dt.getUTCDate() - day + 1);
          key = dt.toISOString().slice(0, 10);
        }
        if (!buckets[key]) buckets[key] = [b[0], b[1], b[2], b[3], b[4], b[5]];
        else {
          const g = buckets[key];
          g[0] = b[0];
          g[2] = Math.max(g[2], b[2]);
          g[3] = Math.min(g[3], b[3]);
          g[4] = b[4];
          g[5] += b[5];
        }
      });
      return Object.keys(buckets).sort().map(k => buckets[k]);
    }
    function jsWaveLen(a, b, useLog) {
      return (useLog && a > 0 && b > 0) ? Math.abs(Math.log(b / a)) : Math.abs(b - a);
    }
    function jsProject(base, refLen, mult, bullish, useLog) {
      if (useLog && base > 0) return base * Math.exp((bullish ? 1 : -1) * refLen * mult);
      return base + (bullish ? 1 : -1) * refLen * mult;
    }
    function jsComputeChannel(bars, useLog) {
      const n = bars.length;
      if (n < 5) return { available: false };
      const lookback = n <= 35 ? n : Math.min(Math.max(Math.floor(n * 0.55), 35), Math.min(n, 100));
      const sIdx = Math.max(0, n - lookback), seg = bars.slice(sIdx), m = seg.length;
      const effLog = !!(useLog && seg.every(b => b[3] > 0 && b[4] > 0));
      const ys = seg.map(b => effLog ? Math.log(b[4]) : b[4]);
      const hiV = seg.map(b => effLog ? Math.log(b[2]) : b[2]);
      const loV = seg.map(b => effLog ? Math.log(b[3]) : b[3]);
      const mx = (m - 1) / 2, my = ys.reduce((a, x) => a + x, 0) / m;
      let num = 0, den = 0;
      for (let i = 0; i < m; i++) { num += (i - mx) * (ys[i] - my); den += (i - mx) ** 2; }
      const slope = num / (den || 1), intercept = my - slope * mx;
      const hRes = hiV.map((v, i) => v - (intercept + slope * i)).sort((a, b) => a - b);
      const lRes = loV.map((v, i) => v - (intercept + slope * i)).sort((a, b) => a - b);
      const sd = Math.sqrt(ys.reduce((a, v, i) => a + (v - (intercept + slope * i)) ** 2, 0) / m);
      const uOff = Math.max(hRes[Math.min(m - 1, Math.floor(m * 0.96))], sd * 1.4);
      const lOff = Math.min(lRes[Math.max(0, Math.floor(m * 0.04))], -sd * 1.4);
      const smr = intercept, emr = intercept + slope * (m - 1);
      const sMid = effLog ? Math.exp(smr) : smr, eMid = effLog ? Math.exp(emr) : emr;
      const sUp = effLog ? Math.exp(smr + uOff) : smr + uOff, eUp = effLog ? Math.exp(emr + uOff) : emr + uOff;
      const sLo = effLog ? Math.exp(smr + lOff) : Math.max(0.0001, smr + lOff), eLo = effLog ? Math.exp(emr + lOff) : Math.max(0.0001, emr + lOff);
      const lastY = effLog ? Math.log(Math.max(seg[m - 1][4], 1e-6)) : seg[m - 1][4];
      const posPct = effLog ? ((lastY - (emr + lOff)) / Math.max(uOff - lOff, 1e-6)) * 100 : ((lastY - eLo) / Math.max(eUp - eLo, 1e-6)) * 100;
      const chgPct = sMid ? ((eMid - sMid) / Math.abs(sMid)) * 100 : 0;
      const dir = chgPct > 3 ? "上升通道" : (chgPct < -3 ? "下降通道" : "橫盤震盪通道");
      const note = posPct >= 85 ? "逼近通道上軌 (壓力區)" : posPct <= 15 ? "逼近通道下軌 (支撐區)" : posPct >= 55 ? "處於通道上半部 (偏強)" : posPct <= 45 ? "處於通道下半部 (偏弱)" : "貼近通道中軸";
      const ssTot = ys.reduce((a, v) => a + (v - my) ** 2, 0) || 1e-9;
      const ssRes = ys.reduce((a, v, i) => a + (v - (intercept + slope * i)) ** 2, 0);
      return {
        available: true, scale_used: effLog ? "log" : "linear", start_index: sIdx, end_index: n - 1,
        upper: { start: sUp, end: eUp }, mid: { start: sMid, end: eMid }, lower: { start: sLo, end: eLo },
        r_squared: Math.round(Math.max(0, Math.min(1, 1 - ssRes / ssTot)) * 100) / 100,
        direction: dir, position_pct: Math.round(posPct * 10) / 10, position_note: note,
      };
    }
    function jsComputeElliott(bars, tf) {
      const n = bars.length;
      if (n < 5) return { available: false, current_wave: "數據不足", confidence: 0, pivots: [], rules_check: [] };
      const rr = bars.filter(b => b[4] > 0).map(b => (b[2] - b[3]) / b[4]).sort((a, b) => a - b);
      const med = rr[Math.floor(rr.length / 2)] || 0.02;
      const th = tf === "monthly" ? Math.max(0.08, Math.min(0.28, med * 2.2)) : tf === "weekly" ? Math.max(0.05, Math.min(0.20, med * 2.9)) : Math.max(0.03, Math.min(0.15, med * 3.4));
      let piv = [], dir = 0, ei = 0, eh = bars[0][2], el = bars[0][3], hi = 0, li = 0;
      for (let i = 1; i < n; i++) {
        const h = bars[i][2], l = bars[i][3];
        if (dir === 0) {
          if (h > eh) { eh = h; hi = i; } if (l < el) { el = l; li = i; }
          if (el > 0 && (h - el) / el >= th) { piv.push({ index: li, price: el, type: "low" }); dir = 1; ei = i; eh = h; }
          else if (eh > 0 && (eh - l) / eh >= th) { piv.push({ index: hi, price: eh, type: "high" }); dir = -1; ei = i; el = l; }
        } else if (dir === 1) {
          if (h >= eh) { eh = h; ei = i; }
          else if (eh > 0 && (eh - l) / eh >= th) { piv.push({ index: ei, price: eh, type: "high" }); dir = -1; ei = i; el = l; }
        } else {
          if (l <= el) { el = l; ei = i; }
          else if (el > 0 && (h - el) / el >= th) { piv.push({ index: ei, price: el, type: "low" }); dir = 1; ei = i; eh = h; }
        }
      }
      if (dir === 1) piv.push({ index: ei, price: eh, type: "high" });
      else if (dir === -1) piv.push({ index: ei, price: el, type: "low" });
      else piv = li <= hi ? [{ index: li, price: el, type: "low" }, { index: hi, price: eh, type: "high" }] : [{ index: hi, price: eh, type: "high" }, { index: li, price: el, type: "low" }];
      if (piv.length < 3) return { available: false, current_wave: "波段轉折點不足", confidence: 0, pivots: [], rules_check: [] };
      const minP = Math.min(...bars.map(b => b[3])), maxP = Math.max(...bars.map(b => b[2]));
      const useLog = minP > 0 && maxP / minP >= 2.0;
      let best = null;
      const scoreImp = (pts, bull) => {
        const k = pts.length - 1, p = pts.map(x => x.price);
        if ((bull && pts[0].type !== "low") || (!bull && pts[0].type !== "high")) return null;
        for (let i = 1; i < pts.length; i++) if ((bull && p[i] < p[0]) || (!bull && p[i] > p[0])) return null;
        const w1 = jsWaveLen(p[0], p[1], useLog); if (w1 <= 0) return null;
        let sc = 52, diag = false, rules = [];
        if (k >= 2) {
          if ((bull && p[2] <= p[0]) || (!bull && p[2] >= p[0])) return null;
          const r2 = jsWaveLen(p[1], p[2], useLog) / w1;
          sc += (r2 >= 0.382 && r2 <= 0.786) ? 14 : (r2 >= 0.236 ? 8 : 3);
          rules.push({ rule: "鐵律一：第 2 浪未破第 1 浪起點", passed: true });
        }
        if (k >= 3) {
          if ((bull && p[3] <= p[1]) || (!bull && p[3] >= p[1])) return null;
          const r31 = jsWaveLen(p[2], p[3], useLog) / w1;
          sc += r31 >= 1.618 ? 18 : (r31 >= 1 ? 11 : -5);
        }
        if (k >= 4) {
          if ((bull && p[4] <= p[2]) || (!bull && p[4] >= p[2])) return null;
          const noOv = (bull && p[4] > p[1]) || (!bull && p[4] < p[1]);
          if (noOv) { sc += 11; rules.push({ rule: "鐵律三：第 4 浪未重疊第 1 浪", passed: true }); }
          else {
            if (jsWaveLen(p[1], p[4], useLog) / Math.max(w1, 1e-9) > 0.35) return null;
            diag = true; sc -= 18; rules.push({ rule: "鐵律三：重疊第 1 浪 (楔形候選)", passed: false });
          }
        }
        if (k === 5) {
          const w3 = jsWaveLen(p[2], p[3], useLog), w5 = jsWaveLen(p[4], p[5], useLog);
          if (w3 < w1 && w3 < w5) return null;
          sc += 8; rules.push({ rule: "鐵律二：第 3 浪非最短浪", passed: true });
        }
        return { sc: Math.min(diag ? 72 : 95, Math.max(35, Math.round(sc + k * 2))), diag, rules };
      };
      for (const nw of [5, 4, 3, 2]) {
        if (piv.length < nw + 1) continue;
        const sub = piv.slice(-(nw + 1)), p = sub.map(x => x.price);
        for (const bull of [true, false]) {
          const res = scoreImp(sub, bull); if (!res) continue;
          const w1 = jsWaveLen(p[0], p[1], useLog);
          let tgt = jsProject(p[p.length - 1], w1, 1.0, bull, useLog), inv = p[0];
          if (nw === 2) { inv = p[0]; tgt = jsProject(p[2], w1, 1.618, bull, useLog); }
          else if (nw === 3) { inv = p[1]; tgt = jsProject(p[2], w1, 1.618, bull, useLog); }
          else if (nw === 4) { inv = p[1]; tgt = jsProject(p[4], w1, 1.0, bull, useLog); }
          else { inv = p[4]; tgt = jsProject(p[5], jsWaveLen(p[0], p[5], useLog), 0.382, !bull, useLog); }
          const cand = {
            available: true, confidence: res.sc, current_wave: `${bull ? '上升' : '下跌'}第 ${nw} 浪${res.diag ? ' (楔形)' : ''}`,
            target_price: tgt, invalidation: inv, rules_check: res.rules,
            pivots: sub.map((pt, i) => ({ ...pt, label: String(i) })),
            projection: { from_index: sub[nw].index, from_price: p[nw], to_index: n - 1 + Math.max(2, Math.min(14, Math.floor(n / 10))), to_price: tgt },
          };
          if (!best || cand.confidence > best.confidence) best = cand;
        }
      }
      if (!best) {
        const sub = piv.slice(-Math.min(3, piv.length)), bull = sub[sub.length - 1].price >= sub[0].price;
        const tgt = jsProject(sub[sub.length - 1].price, jsWaveLen(sub[0].price, sub[1].price, useLog), 1.0, bull, useLog);
        best = {
          available: true, confidence: 50, current_wave: `${bull ? '上升' : '下跌'}初期波段 (${sub.length - 1}浪)`,
          target_price: tgt, invalidation: sub[0].price, rules_check: [{ rule: "波段形成中，待確認三鐵律", passed: true }],
          pivots: sub.map((pt, i) => ({ ...pt, label: String(i) })),
          projection: { from_index: sub[sub.length - 1].index, from_price: sub[sub.length - 1].price, to_index: n - 1 + 4, to_price: tgt },
        };
      }
      return best;
    }
    function jsComputeFib(bars, forceLog) {
      const n = bars.length; if (n < 3) return { available: false };
      const sIdx = n <= 15 ? 0 : Math.floor(n * 0.25);
      let hiI = sIdx, loI = sIdx;
      for (let i = sIdx; i < n; i++) { if (bars[i][2] > bars[hiI][2]) hiI = i; if (bars[i][3] < bars[loI][3]) loI = i; }
      const hiP = bars[hiI][2], loP = bars[loI][3];
      if (hiP <= loP || loP <= 0) return { available: false };
      const useLog = forceLog === true ? true : (forceLog === false ? false : (hiP / loP >= 2.2));
      const up = loI < hiI, diff = hiP - loP, ldiff = Math.log(hiP / loP);
      const calcR = r => up ? (useLog ? hiP * Math.exp(-ldiff * r) : hiP - diff * r) : (useLog ? loP * Math.exp(ldiff * r) : loP + diff * r);
      const specs = [[0.0, "0.0%"], [0.236, "23.6%"], [0.382, "38.2%"], [0.5, "50.0%"], [0.618, "61.8%"], [0.786, "78.6%"], [1.0, "100.0%"]];
      return {
        available: true, scale_used: useLog ? "log" : "linear", start_index: Math.min(loI, hiI),
        direction: up ? "上升波段回調 (由低→高)" : "下跌波段反彈 (由高→低)",
        retracements: specs.map(([ratio, label]) => ({ ratio, label, price: calcR(ratio) })),
      };
    }
    function buildTcObject(bars, tf, presetEw, presetCh, presetFib, forceLog) {
      const cl = bars.map(x => x[4]), vl = bars.map(x => x[5]);
      const e12 = tcEma(cl, 12), e26 = tcEma(cl, 26);
      const dif = e12.map((v, i) => v - e26[i]), dea = tcEma(dif, 9), hist = dif.map((v, i) => v - dea[i]);
      const fib = presetFib && !forceLog ? presetFib : jsComputeFib(bars, forceLog ? true : null);
      const useLog = forceLog || (fib && fib.scale_used === "log");
      const ch = presetCh && !forceLog ? presetCh : jsComputeChannel(bars, useLog);
      const ew = presetEw || jsComputeElliott(bars, tf);
      return {
        bars, ew, ch, fib,
        ma5: tcSma(cl, 5), ma10: tcSma(cl, 10), ma20: tcSma(cl, 20), ma60: tcSma(cl, 60),
        vma5: tcSma(vl, 5), vma20: tcSma(vl, 20),
        dif, dea, hist, rsi14: tcRsi(cl, 14), rsi6: tcRsi(cl, 6),
      };
    }
    function getTcData() {
      return tcState.curData;
    }
    function tcColors() {
      const dark = document.body.classList.contains("theme-dark");
      return {
        dark,
        bg: dark ? "#18163a" : "#ffffff",
        grid: dark ? "rgba(196,181,253,0.12)" : "rgba(124,58,237,0.09)",
        ink: dark ? "#f8fafc" : "#1e1b4b",
        muted: dark ? "#c4b5fd" : "#5b587a",
        up: tcState.asiaColors ? "#ef4444" : "#10b981",
        down: tcState.asiaColors ? "#10b981" : "#f43f5e",
        wave: "#8b5cf6", ch: "#3b82f6", fib: "#f59e0b", accent: "#ec4899",
      };
    }
    function renderTcQuickChips() {
      const picks = ((TARGET_PORT && TARGET_PORT.allocations) || []).map(a => a.symbol);
      const quick = [...new Set([tcState.sym, ...loadRecents(), ...picks, "SPY", "QQQ", "NVDA", "0700.HK", "2330.TW"])].slice(0, 7);
      const qc = document.getElementById("tcQuickChips");
      qc.innerHTML = quick.map(s => `<button data-sym="${escHtml(s)}" class="pill-btn tc-quick-btn ${s === tcState.sym ? 'active' : ''}">${escHtml(s)}</button>`).join("");
      qc.querySelectorAll(".tc-quick-btn").forEach(btn => btn.addEventListener("click", () => loadTcStock(btn.dataset.sym, tcState.tf)));
    }
    function initTcControls() {
      if (!CHARTS[tcState.sym]) {
        const syms = Object.keys(CHARTS).sort();
        if (syms.length) tcState.sym = syms[0];
      }
      renderTcQuickChips();
      applyOfflineTc(tcState.sym, tcState.tf);
    }
    function applyOfflineTc(sym, tf) {
      const raw = CHARTS[sym];
      if (!raw || !raw.b || !raw.b.length) return false;
      const isDaily = tf === "daily";
      const bars = isDaily ? raw.b : tcResampleBars(raw.b, tf);
      tcState.sym = sym;
      tcState.name = (ROWS.find(r => r.s === sym) || {}).n || sym;
      tcState.curData = buildTcObject(bars, tf, isDaily ? raw.ew : null, isDaily ? raw.ch : null, isDaily ? raw.fib : null, tcState.log);
      setTcSource("offline");
      setTcMsg("");
      document.getElementById("tcSearchInput").value = sym;
      renderTcQuickChips();
      resetTcZoom();
      renderTcCards();
      requestAnimationFrame(drawTcChart);
      return true;
    }
    function applyLiveTcPayload(payload, src) {
      if (!payload || !payload.bars || !payload.bars.length) return;
      const sym = String(payload.symbol || tcState.sym).toUpperCase();
      tcState.sym = sym;
      tcState.name = payload.name || sym;
      tcState.liveCache[`${sym}_${tcState.tf}`] = payload;
      tcState.curData = buildTcObject(payload.bars, tcState.tf, payload.ew || null, payload.ch || null, payload.fib || null, tcState.log);
      saveRecent(sym);
      setTcSource(src);
      setTcMsg("");
      document.getElementById("tcSearchInput").value = sym;
      renderTcQuickChips();
      resetTcZoom();
      renderTcCards();
      requestAnimationFrame(drawTcChart);
    }
    window.onLiveChartResult = function(reqId, jsonStr) {
      if (reqId !== tcState.reqSeq) return;
      try {
        const res = JSON.parse(jsonStr);
        if (res && res.ok) {
          applyLiveTcPayload(res, "yahoo_live");
        } else {
          if (!applyOfflineTc(tcState.sym, tcState.tf)) {
            setTcMsg("查詢失敗：" + ((res && res.error) || "找不到該代號"));
          } else {
            setTcMsg("即時連線失敗，暫時顯示離線快取：" + ((res && res.error) || ""));
          }
        }
      } catch (e) { setTcMsg("解析即時數據錯誤"); }
    };
    window.onLiveSearchResult = function(reqId, jsonStr) {
      if (reqId !== tcState.searchSeq) return;
      try {
        const res = JSON.parse(jsonStr);
        renderSearchDropdown((res && res.results) || []);
      } catch (e) { closeTcDropdown(); }
    };
    async function loadTcStock(rawSym, tf) {
      const sym = String(rawSym || "").trim().toUpperCase();
      if (!sym) return;
      tcState.tf = tf || tcState.tf;
      document.querySelectorAll(".tc-tf-btn").forEach(b => b.classList.toggle("active", b.dataset.tf === tcState.tf));
      closeTcDropdown();

      const ck = `${sym}_${tcState.tf}`;
      if (tcState.liveCache[ck]) {
        applyLiveTcPayload(tcState.liveCache[ck], tcState.liveCache[ck]._src || "yahoo_live");
        return;
      }
      // Show offline instantly if available while upgrading to live
      const hadOffline = !!CHARTS[sym];
      if (hadOffline) applyOfflineTc(sym, tcState.tf);
      else setTcMsg(`正在搜尋並載入 ${sym} (${tcState.tf === 'weekly' ? '週線 5 年' : tcState.tf === 'monthly' ? '月線 10 年' : '日線 1 年'}) ...`);

      const reqId = ++tcState.reqSeq;
      if (hasNativeChartBridge()) {
        window.QuantBridge.fetchChartAsync(reqId, sym, tcState.tf);
        return;
      }
      // Desktop: try local FastAPI live server (scripts/start_chart_server.ps1)
      try {
        const ctrl = new AbortController();
        const tid = setTimeout(() => ctrl.abort(), 3500);
        const resp = await fetch(`${LOCAL_CHART_API}/api/stock/${encodeURIComponent(sym)}?timeframe=${encodeURIComponent(tcState.tf)}`, { signal: ctrl.signal });
        clearTimeout(tid);
        if (reqId !== tcState.reqSeq) return;
        if (resp.ok) {
          const j = await resp.json();
          const bars = (j.candles || []).map(c => {
            const ds = new Date(c.time * 1000).toISOString().slice(0, 10);
            return [ds, c.open, c.high, c.low, c.close, c.volume];
          });
          const ind = j.indicators || {};
          const payload = { ok: true, symbol: j.symbol, name: j.name, bars, ew: ind.elliott_wave, ch: ind.channel, fib: ind.fibonacci, _src: "local_server" };
          applyLiveTcPayload(payload, "local_server");
          return;
        }
      } catch (e) {}
      if (reqId !== tcState.reqSeq) return;
      if (!hadOffline) {
        setTcMsg(`電腦離線 HTML 暫無 ${sym}：請用 Android v1.7.0 App（全球直連免伺服）或先啟動 scripts\\start_chart_server.ps1 再查詢！`);
      }
    }
    function closeTcDropdown() {
      document.getElementById("tcSearchDropdown").classList.add("hidden");
    }
    function renderSearchDropdown(items) {
      const dd = document.getElementById("tcSearchDropdown");
      if (!items || !items.length) { closeTcDropdown(); return; }
      dd.innerHTML = items.map(it => `
        <button type="button" data-sym="${escHtml(it.symbol)}" class="tc-dd-opt" style="width:100%;display:flex;align-items:center;justify-content:space-between;gap:8px;padding:9px 12px;border:none;border-bottom:1px solid var(--line);background:transparent;color:var(--ink);cursor:pointer;text-align:left;font-size:12px;">
          <span><b class="mono">${escHtml(it.symbol)}</b> <span style="color:var(--ink-muted);">${escHtml(it.name || '')}</span></span>
          <span style="font-size:10px;color:var(--accent);">${escHtml(it.exchange || '')}</span>
        </button>`).join("");
      dd.querySelectorAll(".tc-dd-opt").forEach(btn => btn.addEventListener("click", () => loadTcStock(btn.dataset.sym, tcState.tf)));
      dd.classList.remove("hidden");
    }
    async function runTcSearch(q) {
      const text = String(q || "").trim();
      if (!text) { closeTcDropdown(); return; }
      const reqId = ++tcState.searchSeq;
      if (hasNativeChartBridge()) {
        window.QuantBridge.searchSymbolsAsync(reqId, text);
        return;
      }
      // Try local live server search first; fall back to watchlist filter
      try {
        const ctrl = new AbortController();
        const tid = setTimeout(() => ctrl.abort(), 2000);
        const resp = await fetch(`${LOCAL_CHART_API}/api/search?q=${encodeURIComponent(text)}`, { signal: ctrl.signal });
        clearTimeout(tid);
        if (reqId !== tcState.searchSeq) return;
        if (resp.ok) {
          const j = await resp.json();
          if (j.results && j.results.length) { renderSearchDropdown(j.results); return; }
        }
      } catch (e) {}
      if (reqId !== tcState.searchSeq) return;
      const ql = text.toLowerCase();
      const localHits = ROWS.filter(r => r.s.toLowerCase().includes(ql) || (r.n || "").toLowerCase().includes(ql)).slice(0, 8)
        .map(r => ({ symbol: r.s, name: r.n, exchange: "離線清單" }));
      renderSearchDropdown(localHits);
    }
    function selectTcSym(sym) { loadTcStock(sym, tcState.tf); }
    function openStockChart(sym) {
      setTab("chart");
      loadTcStock(sym, tcState.tf);
    }
    function resetTcZoom() {
      const d = getTcData();
      if (!d) return;
      tcState.vStart = -0.5;
      tcState.vEnd = d.bars.length - 1 + Math.max(4, Math.round(d.bars.length * 0.08));
      tcState.hoverIdx = null;
    }
    function clampTcZoom() {
      const d = getTcData();
      if (!d) return;
      const n = d.bars.length;
      const maxR = n + Math.max(6, Math.round(n * 0.16));
      const span = Math.max(Math.min(12, n), Math.min(n + 24, tcState.vEnd - tcState.vStart));
      if (tcState.vStart < -2) { tcState.vStart = -2; tcState.vEnd = tcState.vStart + span; }
      if (tcState.vEnd > maxR) { tcState.vEnd = maxR; tcState.vStart = Math.max(-2, tcState.vEnd - span); }
    }
    function updateTcHud(idx) {
      const d = getTcData();
      if (!d) return;
      const i = Math.max(0, Math.min(d.bars.length - 1, idx));
      const b = d.bars[i];
      const prevC = i > 0 ? d.bars[i - 1][4] : b[1];
      const chg = prevC ? ((b[4] - prevC) / prevC) * 100 : 0;
      const cols = tcColors();
      const chgCol = chg >= 0 ? cols.up : cols.down;
      document.getElementById("tcHud").innerHTML =
        `<b>${escHtml(b[0])}</b> <span>開 <b>${fmt(b[1])}</b></span> <span>高 <b>${fmt(b[2])}</b></span> <span>低 <b>${fmt(b[3])}</b></span> <span>收 <b>${fmt(b[4])}</b></span> <span style="color:${chgCol};font-weight:800;">${chg >= 0 ? '+' : ''}${fmt(chg)}%</span>` +
        ` <span style="color:#f59e0b;">MA5 ${d.ma5[i] ? fmt(d.ma5[i]) : '—'}</span> <span style="color:#06b6d4;">MA20 ${d.ma20[i] ? fmt(d.ma20[i]) : '—'}</span> <span style="color:#8b5cf6;">MA60 ${d.ma60[i] ? fmt(d.ma60[i]) : '—'}</span>`;
    }
    function renderTcCards() {
      const d = getTcData(tcState.sym);
      if (!d) { document.getElementById("tcAnalysisCards").innerHTML = ""; return; }
      const last = d.bars[d.bars.length - 1];
      const prev = d.bars.length > 1 ? d.bars[d.bars.length - 2][4] : last[1];
      const chg = prev ? ((last[4] - prev) / prev) * 100 : 0;
      const cols = tcColors();
      document.getElementById("tcQuoteTag").innerHTML = `$${fmt(last[4])} <span style="color:${chg >= 0 ? cols.up : cols.down};">(${chg >= 0 ? '+' : ''}${fmt(chg)}%)</span>`;
      updateTcHud(tcState.hoverIdx !== null ? tcState.hoverIdx : d.bars.length - 1);

      const ew = d.ew || {}, ch = d.ch || {}, fib = d.fib || {};
      const rulesHtml = (ew.rules_check || []).map(r => `<div style="font-size:11px;color:${r.passed ? 'var(--mint)' : 'var(--warn)'};">${r.passed ? '✓' : '⚠'} ${escHtml(r.rule)}</div>`).join("");
      const fibRows = (fib.retracements || []).filter(x => [0.236, 0.382, 0.5, 0.618, 0.786].includes(x.ratio)).map(lv => {
        const isKey = lv.ratio === 0.382 || lv.ratio === 0.618;
        return `<div style="display:flex;justify-content:space-between;font-size:12px;padding:2px 6px;border-radius:6px;${isKey ? 'background:var(--warn-bg);font-weight:800;' : ''}"><span>${escHtml(lv.label)}</span><span class="mono">$${fmt(lv.price)}</span></div>`;
      }).join("");
      const clampedPos = ch.available ? Math.max(0, Math.min(100, ch.position_pct)) : 50;

      document.getElementById("tcAnalysisCards").innerHTML = `
        <div class="pick-card">
          <div style="display:flex;justify-content:space-between;align-items:center;"><b style="font-size:14px;">🌊 艾略特波浪</b><span class="badge badge-soft">${ew.available ? escHtml(ew.confidence + '%') : '—'}</span></div>
          <div style="font-size:13px;font-weight:800;color:var(--accent);">${escHtml(ew.current_wave || '判別中')}</div>
          <div class="grid-2" style="font-size:11px;">
            <div class="stat-mini"><div style="color:var(--ink-muted);">目標位</div><div class="mono" style="font-weight:800;">$${ew.target_price ? fmt(ew.target_price) : '—'}</div></div>
            <div class="stat-mini"><div style="color:var(--ink-muted);">失效位</div><div class="mono" style="font-weight:800;">$${ew.invalidation ? fmt(ew.invalidation) : '—'}</div></div>
          </div>
          <div style="display:flex;flex-direction:column;gap:3px;">${rulesHtml}</div>
        </div>
        <div class="pick-card">
          <div style="display:flex;justify-content:space-between;align-items:center;"><b style="font-size:14px;">📐 趨勢通道</b><span class="badge badge-soft">${ch.available ? escHtml(ch.direction) : '—'}</span></div>
          <div style="font-size:12px;color:var(--ink-muted);">${ch.available ? `${escHtml(ch.position_note)} · R² ${ch.r_squared} · ${ch.scale_used === 'log' ? '對數' : '線性'}` : '數據不足'}</div>
          <div style="height:8px;border-radius:999px;background:var(--surface-soft);position:relative;overflow:hidden;"><div style="width:${clampedPos}%;height:100%;background:linear-gradient(90deg,#3b82f6,#ec4899);border-radius:999px;"></div></div>
          <div class="grid-3" style="display:grid;grid-template-columns:repeat(3,1fr);gap:6px;font-size:11px;">
            <div class="stat-mini"><div style="color:var(--ink-muted);">下軌</div><div class="mono" style="font-weight:800;">$${ch.lower ? fmt(ch.lower.end) : '—'}</div></div>
            <div class="stat-mini"><div style="color:var(--ink-muted);">中軸</div><div class="mono" style="font-weight:800;">$${ch.mid ? fmt(ch.mid.end) : '—'}</div></div>
            <div class="stat-mini"><div style="color:var(--ink-muted);">上軌</div><div class="mono" style="font-weight:800;">$${ch.upper ? fmt(ch.upper.end) : '—'}</div></div>
          </div>
        </div>
        <div class="pick-card">
          <div style="display:flex;justify-content:space-between;align-items:center;"><b style="font-size:14px;">✨ 黃金分割</b><span class="badge badge-warn">${fib.available ? (fib.scale_used === 'log' ? 'Log' : 'Linear') : '—'}</span></div>
          <div style="font-size:11px;color:var(--ink-muted);">${fib.available ? escHtml(fib.direction) : '數據不足'}</div>
          <div style="display:flex;flex-direction:column;gap:3px;">${fibRows}</div>
        </div>`;
    }
    function drawTcLine(c, arr, i0, i1, xOf, yOf, col, lw) {
      c.beginPath(); let st = false;
      for (let i = i0; i <= i1; i++) {
        const v = arr[i]; if (v === null || v === undefined || !Number.isFinite(v)) continue;
        const x = xOf(i), y = yOf(v);
        if (!st) { c.moveTo(x, y); st = true; } else c.lineTo(x, y);
      }
      c.strokeStyle = col; c.lineWidth = lw; c.stroke();
    }
    function drawTcChart() {
      const d = getTcData(tcState.sym);
      if (!d) return;
      const wrap = document.getElementById("tcWrap");
      const rect = wrap.getBoundingClientRect();
      if (rect.width < 40 || rect.height < 40) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const W = Math.floor(rect.width), H = Math.floor(rect.height);
      if (tcCanvas.width !== W * dpr || tcCanvas.height !== H * dpr) { tcCanvas.width = W * dpr; tcCanvas.height = H * dpr; }
      tcCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const C = tcColors();
      tcCtx.fillStyle = C.bg; tcCtx.fillRect(0, 0, W, H);

      const bars = d.bars, n = bars.length;
      const padL = 8, axisR = 64, axisB = 22, plotW = Math.max(100, W - padL - axisR), totH = H - axisB;
      const subs = [];
      if (tcState.layers.vol) subs.push({ k: "vol", w: 0.14 });
      if (tcState.layers.macd) subs.push({ k: "macd", w: 0.17 });
      if (tcState.layers.rsi) subs.push({ k: "rsi", w: 0.16 });
      const sw = subs.reduce((a, x) => a + x.w, 0), mw = Math.max(0.48, 1 - sw), norm = mw + sw;
      const panes = { price: { x: padL, y: 0, w: plotW, h: Math.floor((totH * mw) / norm) } };
      let py = panes.price.h;
      subs.forEach((s, idx) => { const h = idx === subs.length - 1 ? totH - py : Math.floor((totH * s.w) / norm); panes[s.k] = { x: padL, y: py, w: plotW, h }; py += h; });

      const vSpan = Math.max(4, tcState.vEnd - tcState.vStart);
      const xOf = i => padL + ((i - tcState.vStart) / vSpan) * plotW;
      const i0 = Math.max(0, Math.floor(tcState.vStart)), i1 = Math.min(n - 1, Math.ceil(tcState.vEnd));
      const bw = Math.max(2, Math.min(18, Math.floor((plotW / vSpan) * 0.64)));

      const pR = panes.price;
      let pMin = Infinity, pMax = -Infinity;
      for (let i = i0; i <= i1; i++) {
        pMin = Math.min(pMin, bars[i][3]); pMax = Math.max(pMax, bars[i][2]);
        if (tcState.layers.ma) [d.ma5[i], d.ma10[i], d.ma20[i], d.ma60[i]].forEach(v => { if (v > 0) { pMin = Math.min(pMin, v); pMax = Math.max(pMax, v); } });
      }
      if (tcState.layers.ch && d.ch && d.ch.available && (!tcState.log || d.ch.scale_used === "log")) {
        pMin = Math.min(pMin, d.ch.lower.start, d.ch.lower.end);
        pMax = Math.max(pMax, d.ch.upper.start, d.ch.upper.end);
      }
      if (!Number.isFinite(pMin) || pMax <= pMin) { pMin = bars[0][3] * 0.98; pMax = bars[0][2] * 1.02; }
      const useLog = tcState.log && pMin > 0;
      let yOfP, pOfY;
      if (useLog) {
        const lm = Math.log(pMin), lx = Math.log(pMax), lp = (lx - lm) * 0.1;
        const em = lm - lp, ex = lx + lp;
        pMin = Math.exp(em); pMax = Math.exp(ex);
        yOfP = p => pR.y + 10 + ((ex - Math.log(Math.max(pMin * 0.5, p))) / (ex - em)) * (pR.h - 20);
        pOfY = y => Math.exp(ex - ((y - (pR.y + 10)) / (pR.h - 20)) * (ex - em));
      } else {
        const pp = (pMax - pMin) * 0.1; pMin = Math.max(0.01, pMin - pp); pMax += pp;
        yOfP = p => pR.y + 10 + ((pMax - p) / (pMax - pMin)) * (pR.h - 20);
        pOfY = y => pMax - ((y - (pR.y + 10)) / (pR.h - 20)) * (pMax - pMin);
      }

      tcCtx.save(); tcCtx.beginPath(); tcCtx.rect(pR.x, pR.y, pR.w, pR.h); tcCtx.clip();
      tcCtx.strokeStyle = C.grid; tcCtx.lineWidth = 1;
      for (let g = 0; g <= 4; g++) {
        const pv = pMin + (g / 4) * (pMax - pMin), gy = Math.round(yOfP(pv)) + 0.5;
        tcCtx.beginPath(); tcCtx.moveTo(pR.x, gy); tcCtx.lineTo(pR.x + pR.w, gy); tcCtx.stroke();
      }
      // Fibonacci
      if (tcState.layers.fib && d.fib && d.fib.available) {
        const fx1 = Math.max(pR.x, xOf(d.fib.start_index || 0)), fx2 = pR.x + pR.w;
        const l382 = (d.fib.retracements || []).find(x => x.ratio === 0.382);
        const l618 = (d.fib.retracements || []).find(x => x.ratio === 0.618);
        if (l382 && l618) {
          const y1 = yOfP(l382.price), y2 = yOfP(l618.price);
          tcCtx.fillStyle = "rgba(245,158,11,0.08)"; tcCtx.fillRect(fx1, Math.min(y1, y2), fx2 - fx1, Math.abs(y2 - y1));
        }
        tcCtx.font = "10px ui-monospace, monospace";
        (d.fib.retracements || []).filter(x => [0.236, 0.382, 0.5, 0.618, 0.786].includes(x.ratio)).forEach(lv => {
          const yy = Math.round(yOfP(lv.price)) + 0.5;
          tcCtx.save(); tcCtx.strokeStyle = lv.ratio === 0.618 ? "rgba(245,158,11,0.8)" : "rgba(245,158,11,0.35)"; tcCtx.setLineDash([4, 4]);
          tcCtx.beginPath(); tcCtx.moveTo(fx1, yy); tcCtx.lineTo(fx2, yy); tcCtx.stroke(); tcCtx.restore();
          tcCtx.fillStyle = C.muted; tcCtx.fillText(lv.label, pR.x + 6, yy - 2);
        });
      }
      // Channel
      if (tcState.layers.ch && d.ch && d.ch.available) {
        const x1 = xOf(d.ch.start_index), x2 = xOf(d.ch.end_index);
        const yu1 = yOfP(d.ch.upper.start), yu2 = yOfP(d.ch.upper.end);
        const yl1 = yOfP(Math.max(0.01, d.ch.lower.start)), yl2 = yOfP(Math.max(0.01, d.ch.lower.end));
        tcCtx.beginPath(); tcCtx.moveTo(x1, yu1); tcCtx.lineTo(x2, yu2); tcCtx.lineTo(x2, yl2); tcCtx.lineTo(x1, yl1); tcCtx.closePath();
        tcCtx.fillStyle = "rgba(59,130,246,0.08)"; tcCtx.fill();
        tcCtx.strokeStyle = C.ch; tcCtx.lineWidth = 1.3;
        tcCtx.beginPath(); tcCtx.moveTo(x1, yu1); tcCtx.lineTo(x2, yu2); tcCtx.moveTo(x1, yl1); tcCtx.lineTo(x2, yl2); tcCtx.stroke();
      }
      // Candles
      for (let i = i0; i <= i1; i++) {
        const b = bars[i], cx = Math.round(xOf(i)), col = b[4] >= b[1] ? C.up : C.down;
        const yH = yOfP(b[2]), yL = yOfP(b[3]), yO = yOfP(b[1]), yC = yOfP(b[4]);
        tcCtx.strokeStyle = col; tcCtx.lineWidth = 1; tcCtx.beginPath(); tcCtx.moveTo(cx + 0.5, yH); tcCtx.lineTo(cx + 0.5, yL); tcCtx.stroke();
        tcCtx.fillStyle = col; tcCtx.fillRect(Math.round(cx - bw / 2), Math.min(yO, yC), bw, Math.max(1.5, Math.abs(yC - yO)));
      }
      // MAs
      if (tcState.layers.ma) {
        drawTcLine(tcCtx, d.ma5, i0, i1, xOf, yOfP, "#f59e0b", 1.2);
        drawTcLine(tcCtx, d.ma10, i0, i1, xOf, yOfP, "#ec4899", 1.2);
        drawTcLine(tcCtx, d.ma20, i0, i1, xOf, yOfP, "#06b6d4", 1.3);
        drawTcLine(tcCtx, d.ma60, i0, i1, xOf, yOfP, "#8b5cf6", 1.4);
      }
      // Elliott Wave
      if (tcState.layers.ew && d.ew && d.ew.available && (d.ew.pivots || []).length >= 2) {
        const pv = d.ew.pivots;
        tcCtx.strokeStyle = C.wave; tcCtx.lineWidth = 2; tcCtx.beginPath();
        pv.forEach((pt, idx) => { const x = xOf(pt.index), y = yOfP(pt.price); if (idx === 0) tcCtx.moveTo(x, y); else tcCtx.lineTo(x, y); });
        tcCtx.stroke();
        if (d.ew.projection && d.ew.projection.to_price > 0) {
          const lx = xOf(d.ew.projection.from_index), ly = yOfP(d.ew.projection.from_price);
          const tx = Math.min(pR.x + pR.w - 8, xOf(d.ew.projection.to_index)), ty = Math.max(pR.y + 12, Math.min(pR.y + pR.h - 12, yOfP(d.ew.projection.to_price)));
          tcCtx.save(); tcCtx.strokeStyle = C.accent; tcCtx.setLineDash([4, 4]); tcCtx.lineWidth = 1.6;
          tcCtx.beginPath(); tcCtx.moveTo(lx, ly); tcCtx.lineTo(tx, ty); tcCtx.stroke(); tcCtx.restore();
          tcCtx.fillStyle = C.accent; tcCtx.beginPath(); tcCtx.arc(tx, ty, 3, 0, Math.PI * 2); tcCtx.fill();
        }
        tcCtx.font = "bold 10px ui-monospace, monospace";
        pv.forEach((pt, idx) => {
          const x = xOf(pt.index), y = yOfP(pt.price), dy = pt.type === "high" ? -14 : 16;
          tcCtx.fillStyle = idx === pv.length - 1 ? C.accent : C.ink;
          tcCtx.fillRect(x - 10, Math.max(pR.y + 2, Math.min(pR.y + pR.h - 16, y + dy - 9)), 20, 14);
          tcCtx.fillStyle = C.dark && idx !== pv.length - 1 ? "#1e1b4b" : "#fff";
          tcCtx.textAlign = "center"; tcCtx.fillText(pt.label, x, Math.max(pR.y + 12, Math.min(pR.y + pR.h - 6, y + dy + 1))); tcCtx.textAlign = "left";
        });
      }
      tcCtx.restore();

      // Right price axis ticks + last price pill
      tcCtx.font = "10px ui-monospace, monospace"; tcCtx.fillStyle = C.muted;
      for (let g = 0; g <= 4; g++) {
        const pv = pMin + (g / 4) * (pMax - pMin), gy = yOfP(pv);
        if (gy > pR.y + 10 && gy < pR.y + pR.h - 6) tcCtx.fillText(fmt(pv, pv >= 100 ? 1 : 2), pR.x + pR.w + 5, gy + 3);
      }
      const lastC = bars[n - 1][4], ly = yOfP(lastC);
      if (ly >= pR.y + 6 && ly <= pR.y + pR.h - 6) {
        const pTxt = fmt(lastC, lastC >= 100 ? 1 : 2), pw = Math.min(axisR - 4, Math.max(46, tcCtx.measureText(pTxt).width + 8));
        tcCtx.fillStyle = lastC >= (bars[n - 2] ? bars[n - 2][4] : bars[n - 1][1]) ? C.up : C.down;
        tcCtx.fillRect(pR.x + pR.w + 2, ly - 8, pw, 16);
        tcCtx.fillStyle = "#fff"; tcCtx.fillText(pTxt, pR.x + pR.w + 5, ly + 4);
      }

      // Volume
      if (panes.vol) {
        const r = panes.vol; let vm = 1;
        for (let i = i0; i <= i1; i++) vm = Math.max(vm, bars[i][5]);
        const yV = v => r.y + r.h - 3 - (v / (vm * 1.15)) * (r.h - 14);
        tcCtx.strokeStyle = C.grid; tcCtx.beginPath(); tcCtx.moveTo(0, r.y + 0.5); tcCtx.lineTo(W, r.y + 0.5); tcCtx.stroke();
        for (let i = i0; i <= i1; i++) {
          const b = bars[i], cx = Math.round(xOf(i)), yv = yV(b[5]);
          tcCtx.fillStyle = b[4] >= b[1] ? C.up : C.down; tcCtx.globalAlpha = 0.55;
          tcCtx.fillRect(Math.round(cx - bw / 2), yv, bw, Math.max(1, r.y + r.h - 3 - yv));
        }
        tcCtx.globalAlpha = 1;
        drawTcLine(tcCtx, d.vma5, i0, i1, xOf, yV, "#f59e0b", 1.1);
        drawTcLine(tcCtx, d.vma20, i0, i1, xOf, yV, "#06b6d4", 1.1);
        tcCtx.fillStyle = C.muted; tcCtx.fillText("VOL", r.x + 4, r.y + 11);
      }
      // MACD
      if (panes.macd) {
        const r = panes.macd; let ma = 0.01;
        for (let i = i0; i <= i1; i++) ma = Math.max(ma, Math.abs(d.dif[i]), Math.abs(d.dea[i]), Math.abs(d.hist[i]));
        ma *= 1.15;
        const yM = v => r.y + 12 + ((ma - v) / (2 * ma)) * (r.h - 18), y0 = yM(0);
        tcCtx.strokeStyle = C.grid; tcCtx.beginPath(); tcCtx.moveTo(0, r.y + 0.5); tcCtx.lineTo(W, r.y + 0.5); tcCtx.moveTo(r.x, y0); tcCtx.lineTo(r.x + r.w, y0); tcCtx.stroke();
        for (let i = i0; i <= i1; i++) {
          const hv = d.hist[i], cx = Math.round(xOf(i)), yh = yM(hv);
          tcCtx.fillStyle = hv >= 0 ? C.up : C.down; tcCtx.globalAlpha = 0.7;
          tcCtx.fillRect(Math.round(cx - bw / 2), Math.min(y0, yh), bw, Math.max(1, Math.abs(yh - y0)));
        }
        tcCtx.globalAlpha = 1;
        drawTcLine(tcCtx, d.dif, i0, i1, xOf, yM, "#f59e0b", 1.2);
        drawTcLine(tcCtx, d.dea, i0, i1, xOf, yM, "#3b82f6", 1.2);
        tcCtx.fillStyle = C.muted; tcCtx.fillText("MACD", r.x + 4, r.y + 11);
      }
      // RSI
      if (panes.rsi) {
        const r = panes.rsi; const yR = v => r.y + 12 + ((100 - v) / 100) * (r.h - 18);
        tcCtx.strokeStyle = C.grid; tcCtx.beginPath(); tcCtx.moveTo(0, r.y + 0.5); tcCtx.lineTo(W, r.y + 0.5); tcCtx.stroke();
        tcCtx.save(); tcCtx.setLineDash([3, 3]); tcCtx.strokeStyle = "rgba(239,68,68,0.4)";
        tcCtx.beginPath(); tcCtx.moveTo(r.x, yR(70)); tcCtx.lineTo(r.x + r.w, yR(70)); tcCtx.stroke();
        tcCtx.strokeStyle = "rgba(16,185,129,0.4)";
        tcCtx.beginPath(); tcCtx.moveTo(r.x, yR(30)); tcCtx.lineTo(r.x + r.w, yR(30)); tcCtx.stroke(); tcCtx.restore();
        drawTcLine(tcCtx, d.rsi6, i0, i1, xOf, yR, "#f59e0b", 1.0);
        drawTcLine(tcCtx, d.rsi14, i0, i1, xOf, yR, "#ec4899", 1.4);
        tcCtx.fillStyle = C.muted; tcCtx.fillText("RSI", r.x + 4, r.y + 11);
        tcCtx.fillText("70", r.x + r.w + 5, yR(70) + 3); tcCtx.fillText("30", r.x + r.w + 5, yR(30) + 3);
      }
      // Bottom dates
      tcCtx.fillStyle = C.muted; tcCtx.textAlign = "center";
      const step = Math.max(1, Math.round(vSpan / Math.max(4, Math.floor(plotW / 80))));
      for (let i = Math.max(0, Math.ceil(tcState.vStart / step) * step); i <= i1; i += step) {
        const xx = xOf(i);
        const dlbl = (tcState.tf === "weekly" || tcState.tf === "monthly") ? bars[i][0].slice(2, 7).replace("-", "/") : bars[i][0].slice(5);
        if (xx > padL + 22 && xx < padL + plotW - 22) tcCtx.fillText(dlbl, xx, totH + 15);
      }
      tcCtx.textAlign = "left";
      // Crosshair
      if (tcState.mouseX !== null && tcState.mouseX >= padL && tcState.mouseX <= padL + plotW && tcState.mouseY <= totH) {
        const si = Math.max(0, Math.min(n - 1, Math.round(tcState.vStart + ((tcState.mouseX - padL) / plotW) * vSpan)));
        const sx = Math.round(xOf(si)) + 0.5;
        tcCtx.save(); tcCtx.strokeStyle = C.muted; tcCtx.globalAlpha = 0.5; tcCtx.setLineDash([4, 4]);
        tcCtx.beginPath(); tcCtx.moveTo(sx, 0); tcCtx.lineTo(sx, totH); tcCtx.moveTo(padL, tcState.mouseY); tcCtx.lineTo(padL + plotW, tcState.mouseY); tcCtx.stroke(); tcCtx.restore();
      }
    }
    document.getElementById("tcSearchForm").addEventListener("submit", (e) => {
      e.preventDefault();
      const v = document.getElementById("tcSearchInput").value.trim();
      if (v) loadTcStock(v, tcState.tf);
    });
    document.getElementById("tcSearchInput").addEventListener("input", (e) => {
      clearTimeout(tcState.searchTimer);
      const q = e.target.value.trim();
      if (!q) { closeTcDropdown(); return; }
      tcState.searchTimer = setTimeout(() => runTcSearch(q), 240);
    });
    document.addEventListener("click", (e) => { if (!e.target.closest("#tcSearchForm")) closeTcDropdown(); });
    document.querySelectorAll(".tc-tf-btn").forEach(btn => btn.addEventListener("click", () => {
      loadTcStock(tcState.sym, btn.dataset.tf);
    }));
    document.querySelectorAll(".tc-layer-btn").forEach(btn => btn.addEventListener("click", () => {
      const k = btn.dataset.layer; tcState.layers[k] = !tcState.layers[k]; btn.classList.toggle("active", tcState.layers[k]); drawTcChart();
    }));
    document.getElementById("tcLogBtn").addEventListener("click", (e) => {
      tcState.log = !tcState.log; e.target.classList.toggle("active", tcState.log);
      if (tcState.curData) {
        tcState.curData = buildTcObject(tcState.curData.bars, tcState.tf, tcState.curData.ew, null, null, tcState.log);
        renderTcCards();
      }
      drawTcChart();
    });
    document.getElementById("tcColorBtn").addEventListener("click", (e) => { tcState.asiaColors = !tcState.asiaColors; e.target.textContent = tcState.asiaColors ? "紅升綠跌" : "綠升紅跌"; renderTcCards(); drawTcChart(); });
    document.getElementById("tcResetBtn").addEventListener("click", () => { resetTcZoom(); drawTcChart(); });
    tcCanvas.addEventListener("wheel", (e) => {
      const d = getTcData(tcState.sym); if (!d) return;
      e.preventDefault();
      const rect = tcCanvas.getBoundingClientRect(), plotW = Math.max(100, rect.width - 72);
      const r = Math.max(0, Math.min(1, (e.clientX - rect.left - 8) / plotW));
      const sp = tcState.vEnd - tcState.vStart, anc = tcState.vStart + r * sp;
      const nsp = Math.max(Math.min(12, d.bars.length), Math.min(d.bars.length + 24, sp * (e.deltaY > 0 ? 1.15 : 0.86)));
      tcState.vStart = anc - r * nsp; tcState.vEnd = tcState.vStart + nsp; clampTcZoom(); drawTcChart();
    }, { passive: false });
    tcCanvas.addEventListener("pointerdown", (e) => { tcState.dragging = true; tcState.dragX = e.clientX; tcState.dragS = tcState.vStart; tcState.dragE = tcState.vEnd; tcCanvas.setPointerCapture(e.pointerId); });
    tcCanvas.addEventListener("pointermove", (e) => {
      const d = getTcData(tcState.sym); if (!d) return;
      const rect = tcCanvas.getBoundingClientRect(), plotW = Math.max(100, rect.width - 72);
      if (tcState.dragging) {
        const shift = (-(e.clientX - tcState.dragX) / plotW) * (tcState.dragE - tcState.dragS);
        tcState.vStart = tcState.dragS + shift; tcState.vEnd = tcState.dragE + shift; clampTcZoom();
      }
      tcState.mouseX = e.clientX - rect.left; tcState.mouseY = e.clientY - rect.top;
      tcState.hoverIdx = Math.max(0, Math.min(d.bars.length - 1, Math.round(tcState.vStart + ((tcState.mouseX - 8) / plotW) * (tcState.vEnd - tcState.vStart))));
      updateTcHud(tcState.hoverIdx); drawTcChart();
    });
    tcCanvas.addEventListener("pointerup", (e) => { tcState.dragging = false; try { tcCanvas.releasePointerCapture(e.pointerId); } catch (_) {} });
    tcCanvas.addEventListener("pointerleave", () => { if (!tcState.dragging) { tcState.mouseX = null; tcState.hoverIdx = null; const d = getTcData(tcState.sym); if (d) updateTcHud(d.bars.length - 1); drawTcChart(); } });
    tcCanvas.addEventListener("touchmove", (e) => {
      if (e.touches.length !== 2) return;
      const d = getTcData(tcState.sym); if (!d) return;
      e.preventDefault();
      const dist = Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY);
      if (tcState.pinchDist && dist > 10) {
        const sp = tcState.vEnd - tcState.vStart, mid = (tcState.vStart + tcState.vEnd) / 2;
        const nsp = Math.max(Math.min(12, d.bars.length), Math.min(d.bars.length + 24, sp * (tcState.pinchDist / dist)));
        tcState.vStart = mid - nsp / 2; tcState.vEnd = mid + nsp / 2; clampTcZoom(); drawTcChart();
      }
      tcState.pinchDist = dist;
    }, { passive: false });
    tcCanvas.addEventListener("touchend", () => { tcState.pinchDist = null; });
    new ResizeObserver(drawTcChart).observe(document.getElementById("tcWrap"));

    let histFilter = "ALL";
    function computeClientHistoryStats(listAll) {
      const today = DATA.run_date || "";
      const wrAvg = (arr) => {
        if (!arr.length) return [0, 0, 0];
        const m = arr.filter(x => (today && String(x.run_date || "") < today) || Math.abs(Number(x.dir_spot_pct || 0)) > 1e-6);
        const sub = m.length ? m : arr;
        const w = sub.filter(x => Number(x.dir_spot_pct || 0) > 0).length;
        const a = sub.reduce((acc, x) => acc + Number(x.dir_spot_pct || 0), 0) / sub.length;
        return [arr.length, (w / sub.length) * 100, a];
      };
      const t1Bull = listAll.filter(x => x.tier === "TIER_1" && x.payoff_type === "DEBIT_BULL");
      const bask = listAll.filter(x => x.in_basket && x.tier === "TIER_1");
      const stks = listAll.filter(x => x.tier === "STOCK_CORE" || x.asset_type === "STOCK");
      const [tbN, tbWr, tbAvg] = wrAvg(t1Bull);
      const [bkN, bkWr, bkAvg] = wrAvg(bask);
      const [skN, skWr, skAvg] = wrAvg(stks);
      return {
        tier1_bull_count: tbN, tier1_bull_dir_win_rate_pct: tbWr, tier1_bull_avg_dir_pct: tbAvg,
        basket_count: bkN, basket_dir_win_rate_pct: bkWr, basket_avg_dir_pct: bkAvg,
        stock_count: skN, stock_win_rate_pct: skWr, stock_avg_ret_pct: skAvg,
        target_hit_count: listAll.filter(x => x.status === "TARGET_HIT").length,
        sl_broken_count: listAll.filter(x => x.status === "SL_BROKEN").length,
      };
    }
    function renderHistory() {
      const listAll = DATA.history || [];
      const hs = DATA.history_stats || computeClientHistoryStats(listAll);
      const q = (document.getElementById("histSearchInput").value || "").trim().toLowerCase();
      const filt = listAll.filter(e => {
        const isStk = e.tier === "STOCK_CORE" || e.asset_type === "STOCK";
        if (histFilter === "STOCK_CORE" && !isStk) return false;
        if (histFilter === "BASKET" && (!e.in_basket || isStk)) return false;
        if (histFilter === "TIER_1" && e.tier !== "TIER_1") return false;
        if (histFilter === "TIER_2" && e.tier !== "TIER_2") return false;
        if (histFilter === "SL_BROKEN" && e.status !== "SL_BROKEN") return false;
        if (histFilter === "TARGET_HIT" && e.status !== "TARGET_HIT") return false;
        if (q && !(String(e.symbol || "").toLowerCase().includes(q) || String(e.name || "").toLowerCase().includes(q) || String(e.git_commit || "").toLowerCase().includes(q))) return false;
        return true;
      });
      const stkn = listAll.filter(x => x.tier === "STOCK_CORE" || x.asset_type === "STOCK").length;
      const t1n = listAll.filter(x => x.tier === "TIER_1").length;
      const t2n = listAll.filter(x => x.tier === "TIER_2").length;
      const hitn = listAll.filter(x => x.status === "TARGET_HIT").length;
      const sln = listAll.filter(x => x.status === "SL_BROKEN").length;
      document.getElementById("histSummarySub").textContent =
        `共紀錄 ${listAll.length} 筆（正股: ${stkn} · TIER_1: ${t1n} · TIER_2: ${t2n} · 達標: ${hitn} · 破止蝕: ${sln}）`;

      const statsEl = document.getElementById("histStatsGrid");
      if (statsEl) {
        const stkNewOnly = (hs.stock_count ?? 0) > 0 && Math.abs(Number(hs.stock_win_rate_pct || 0)) < 1e-6 && Math.abs(Number(hs.stock_avg_ret_pct || 0)) < 1e-6;
        const stkValTxt = stkNewOnly ? "首日建檔" : `${fmt(hs.stock_win_rate_pct ?? 0, 1)}%`;
        const stkSubTxt = stkNewOnly ? `${hs.stock_count} 隻 · 下交易日計勝率` : `${hs.stock_count ?? 0} 筆 · 均 ${fmtSignedPct(hs.stock_avg_ret_pct ?? 0, 2)}`;
        statsEl.innerHTML = [
          ["⭐ 近360筆 T1 多頭勝率", `${fmt(hs.tier1_bull_dir_win_rate_pct ?? 0, 1)}%`, `${hs.tier1_bull_count ?? 0} 筆 · 均 ${fmtSignedPct(hs.tier1_bull_avg_dir_pct ?? 0, 2)}`, "var(--mint)"],
          ["🎯 期權入籃方向勝率", `${fmt(hs.basket_dir_win_rate_pct ?? 0, 1)}%`, `${hs.basket_count ?? 0} 筆 · 均 ${fmtSignedPct(hs.basket_avg_dir_pct ?? 0, 2)}`, "var(--accent)"],
          ["📈 雙軌正股實盤勝率", stkValTxt, stkSubTxt, "#0ea5e9"],
          ["🏆 觸及止盈 / 破止蝕", `${hs.target_hit_count ?? hitn} / ${hs.sl_broken_count ?? sln}`, "自動對比最新市價", "#ec4899"],
        ].map(([k, v, s, col]) => `
          <div class="stat-mini" style="padding:10px;text-align:center;">
            <div style="font-size:11px;color:var(--ink-muted);font-weight:700;">${escHtml(k)}</div>
            <div class="mono" style="font-size:17px;font-weight:900;color:${col};margin-top:2px;">${escHtml(v)}</div>
            <div class="mono" style="font-size:10px;color:var(--ink-muted);margin-top:2px;">${escHtml(s)}</div>
          </div>`).join("");
      }

      const wrap = document.getElementById("historyListWrap");
      if (!filt.length) {
        wrap.innerHTML = `<div class="glass-card" style="padding:18px;font-size:13px;color:var(--ink-muted);text-align:center;">呢個篩選暫無歷史紀錄～</div>`;
        return;
      }
      wrap.innerHTML = filt.slice(0, 140).map(e => {
        const isStk = e.tier === "STOCK_CORE" || e.asset_type === "STOCK";
        const isBull = isStk || e.payoff_type === "DEBIT_BULL";
        const stMap = {
          TARGET_HIT: ["badge-bull", "🎉 達標"],
          SL_BROKEN: ["badge-bear", "🛑 破止蝕"],
          HOLD_LEADER: ["badge-bull", "✅ 強勢續抱"],
          ROTATE_DUE: ["badge-warn", "⏰ 待換股"],
          ROLL_DUE: ["badge-warn", "⏰ 待換月"],
          EXPIRED: ["badge-soft", "⌛ 已到期"],
          ACTIVE: ["badge-soft", "● 追蹤中"],
        };
        const [stCls, stTxt] = stMap[e.status] || stMap.ACTIVE;
        const pct = Number(e.dir_spot_pct || 0);
        const pctCol = pct >= 0 ? "var(--mint)" : "var(--bear)";
        const tierPill = isStk
          ? `<span class="badge badge-bull">📈 雙軌正股</span>`
          : `<span class="badge ${e.in_basket ? 'badge-bull' : (e.tier === 'TIER_1' ? 'badge-bull' : 'badge-warn')}">${e.in_basket ? '🎯 精選' : escHtml(e.tier)}</span>`;
        const typePill = isStk ? `<span class="badge badge-soft">零Theta</span>` : `<span class="badge ${isBull ? 'badge-bull' : 'badge-bear'}">${isBull ? 'CALL' : 'PUT'}</span>`;
        const costTxt = isStk
          ? `${escHtml(e.legs)} · 建議投入 $${fmt(e.debit_usd, 0)}`
          : `${escHtml(e.legs)} · 成本 $${fmt(e.debit_usd, 0)} / 最高 +$${fmt(e.max_profit_usd, 0)}`;
        return `
          <div class="pick-card" style="padding:12px 14px;gap:8px;">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <span class="mono" style="font-size:11px;color:var(--ink-muted);font-weight:700;">${escHtml(e.run_date)}</span>
                ${tierPill}
                ${typePill}
                <b class="mono" style="font-size:15px;">${escHtml(e.symbol)}</b>
                <span class="badge badge-soft mono">${escHtml(e.app_version || '')} ${escHtml(e.git_commit || '')}</span>
                ${e.rate_sensitive ? `<span class="badge badge-warn">利率敏感</span>` : ''}
              </div>
              <span class="badge ${stCls}">${stTxt}</span>
            </div>
            <div class="mono" style="font-size:11px;color:var(--ink-muted);">${costTxt}</div>
            <div class="grid-4" style="font-size:11px;">
              <div class="stat-mini"><div style="color:var(--ink-muted);">開倉→現價</div><div class="mono" style="font-weight:800;">$${fmt(e.entry_spot)} → $${fmt(e.live_spot)} <span style="color:${pctCol};">(${pct >= 0 ? '+' : ''}${fmt(pct, 1)}%)</span></div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);">${isStk ? '⏰ 輪動規則' : '🎯 止盈'}</div><div class="mono" style="font-weight:800;color:var(--accent);">${isStk ? '24日強勢續抱' : '$' + (e.tp_sh ?? '—')}</div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);">🛑 止蝕(收市)</div><div class="mono" style="font-weight:800;color:var(--bear);">正股 $${e.stock_sl ? fmt(e.stock_sl) : '—'}</div>${isStk ? '' : `<div class="mono" style="font-size:10px;color:var(--ink-muted);">期權 $${e.opt_sl_ref_sh ?? '—'}</div>`}</div>
              <div class="stat-mini"><div style="color:var(--ink-muted);">當時債息/議息</div><div class="mono" style="font-weight:700;">10Y ${e.tnx_yield ? fmt(e.tnx_yield, 2) + '%' : '—'} · ${e.days_to_fomc !== null && e.days_to_fomc !== undefined ? '議息' + e.days_to_fomc + '日' : (e.regime || '—')}</div></div>
            </div>
          </div>`;
      }).join("");
    }
    document.querySelectorAll(".hist-filter-btn").forEach(btn => btn.addEventListener("click", () => {
      histFilter = btn.dataset.hf;
      document.querySelectorAll(".hist-filter-btn").forEach(b => b.classList.toggle("active", b === btn));
      renderHistory();
    }));
    document.getElementById("histSearchInput").addEventListener("input", renderHistory);

    function bootAll() {
      CHARTS = DATA.charts || {};
      mountImages();
      syncNativeTrackedPositions();
      renderHero();
      renderPositionTracker();
      renderToday();
      renderExplore();
      renderHistory();
      renderRecord();
      tcState.indCache = {};
      initTcControls();
      requestAnimationFrame(drawEqChart);
      requestAnimationFrame(drawTcChart);
    }
    initTheme();
    bootAll();
  </script>
</body>
</html>
"""


DESKTOP_DATA_INIT = """    const DATA = __DASHBOARD_JSON__;
    const ROWS = DATA.rows || [];
    const CATALYSTS = DATA.catalysts || [];
    const OPTIONS = DATA.options || [];
    const REGIME = DATA.macro_regime || {};
    const PORT_BT = DATA.portfolio_bt || {};
    const TARGET_PORT = DATA.target_portfolio || {};
    const STOCK_SLEEVE = DATA.stock_sleeve || {};"""


MOBILE_DATA_INIT = """    let DATA = window.QuantBridge
      ? JSON.parse(window.QuantBridge.getDashboardJson())
      : { run_date: "offline", rows: [], catalysts: [], options: [], macro_regime: {}, portfolio_bt: {}, target_portfolio: {}, stock_sleeve: {} };
    let ROWS = DATA.rows || [];
    let CATALYSTS = DATA.catalysts || [];
    let OPTIONS = DATA.options || [];
    let REGIME = DATA.macro_regime || {};
    let PORT_BT = DATA.portfolio_bt || {};
    let TARGET_PORT = DATA.target_portfolio || {};
    let STOCK_SLEEVE = DATA.stock_sleeve || {};

    window.reloadFromBridge = function() {
      if (!window.QuantBridge) return;
      DATA = JSON.parse(window.QuantBridge.getDashboardJson());
      ROWS = DATA.rows || [];
      CATALYSTS = DATA.catalysts || [];
      OPTIONS = DATA.options || [];
      REGIME = DATA.macro_regime || {};
      PORT_BT = DATA.portfolio_bt || {};
      TARGET_PORT = DATA.target_portfolio || {};
      STOCK_SLEEVE = DATA.stock_sleeve || {};
      bootAll();
    };"""


def build_dashboard_payload(settings: dict, run_date: str | None = None) -> dict:
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")
    storage = QuantStorage(
        db_path=resolve_path(settings, "db_path"),
        csv_dir=resolve_path(settings, "csv_dir"),
    )
    wl_path = resolve_path(settings, "watchlist_csv")
    screening_dir = resolve_path(settings, "screening_dir")
    backtest_dir = resolve_path(settings, "backtest_dir")
    catalysts_dir = resolve_path(settings, "catalysts_dir")

    wl_df = safe_read_csv(wl_path, logger=LOG)
    wl = wl_df.set_index("symbol") if not wl_df.empty else pd.DataFrame()
    sc = safe_read_csv(screening_dir / f"screening_full_{date_str}.csv", logger=LOG)
    if sc.empty:
        raise FileNotFoundError(f"Screening CSV missing or empty for {date_str}")
    fu_df = safe_read_csv(resolve_path(settings, "csv_dir") / "fundamentals_latest.csv", logger=LOG)
    fu = fu_df.set_index("symbol") if not fu_df.empty else pd.DataFrame()

    bt_bundle = safe_read_json(backtest_dir / f"backtest_{date_str}.json", default={}, logger=LOG)
    bt_raw = bt_bundle.get("results", [])
    bt_map = {r["symbol"]: r for r in bt_raw}
    portfolio_bt = bt_bundle.get("portfolio_summary", {})
    target_portfolio = bt_bundle.get("target_portfolio", {})
    stock_sleeve = bt_bundle.get("stock_sleeve", {})

    macro_regime = target_portfolio.get("regime") or evaluate_live_macro_regime(storage)
    catalysts = safe_read_json(catalysts_dir / f"catalysts_{date_str}.json", default=[], logger=LOG)
    opt_json = Path(settings["_project_root"]) / "data" / "options" / f"options_income_{date_str}.json"
    options_data = safe_read_json(opt_json, default={}, logger=LOG).get("results", [])

    rows = []
    charts = {}
    ohlcv_map = storage.get_ohlcv_bulk(sc["symbol"].astype(str).tolist())
    for _, r in sc.iterrows():
        s = str(r["symbol"])
        b = bt_map.get(s, {})
        f = fu.loc[s] if (not fu.empty and s in fu.index) else {}
        sec = str(wl.loc[s, "sector"]) if s in wl.index else str(r.get("sector", "Other"))
        is_etf = bool(r.get("is_etf", False)) or ("ETF" in sec.upper())
        fails = "" if pd.isna(r.get("fail_reasons")) else str(r.get("fail_reasons"))
        act = str(r.get("inst_action", "NEUTRAL_SKIP")) if pd.notna(r.get("inst_action")) else "NEUTRAL_SKIP"
        st = "PASS" if bool(r["passed"]) else ("NEARMISS" if act in ("WATCH_PULLBACK", "MEAN_REV_DIP") else "FAIL")

        rows.append(
            {
                "s": s,
                "m": "US",
                "n": r["name"],
                "sec": sec,
                "etf": is_etf,
                "st": st,
                "act": act,
                "c": round(float(r["close"]), 2),
                "m50": round(float(r["ma50"]), 2),
                "m150": round(float(r["ma150"]), 2),
                "m200": round(float(r["ma200"]), 2),
                "p50": round(float(r["pct_above_ma50"]), 2),
                "p52": round(float(r["pct_from_52w_high"]), 2),
                "ap": round(float(r["alpha_percentile"]), 1) if ("alpha_percentile" in r and pd.notna(r["alpha_percentile"])) else 50.0,
                "az": round(float(r["alpha_zscore"]), 3) if ("alpha_zscore" in r and pd.notna(r["alpha_zscore"])) else 0.0,
                "zm": round(float(r["z_res_mom"]), 2) if ("z_res_mom" in r and pd.notna(r["z_res_mom"])) else 0.0,
                "zq": round(float(r["z_quality"]), 2) if ("z_quality" in r and pd.notna(r["z_quality"])) else 0.0,
                "rs": int(r["rs_rating"]) if ("rs_rating" in r and pd.notna(r["rs_rating"])) else 50,
                "yz": round(float(r["hv20"]), 1) if ("hv20" in r and pd.notna(r["hv20"])) else 25.0,
                "mf": round(float(r["mf_score"]), 3) if ("mf_score" in r and pd.notna(r["mf_score"])) else 0.0,
                "rsi": round(float(r["rsi14"]), 1) if ("rsi14" in r and pd.notna(r["rsi14"])) else 50.0,
                "ed": None if is_etf else (str(f["next_earnings_date"]) if ("next_earnings_date" in f and pd.notna(f["next_earnings_date"])) else None),
                "f": fails,
                "tr": b.get("total_trades", 0),
                "wr": b.get("win_rate", 0.0),
                "dd": b.get("max_drawdown", 0.0),
                "sh": b.get("sharpe_ratio", 0.0),
                "ret": b.get("total_return", 0.0),
                "pf": b.get("profit_factor", 0.0),
                "en": b.get("suggested_entry"),
                "tg": b.get("suggested_target"),
                "sl": b.get("suggested_stop_loss"),
            }
        )

        df = ohlcv_map.get(s, pd.DataFrame())
        if not df.empty and len(df) >= 10:
            # v6.0 Compact 120-bar offline payload: JS `buildTcObject` computes Elliott/Channel/Fib on-the-fly in <2ms (-530 KB JSON!)
            c_tail = df.tail(120)
            ds_list = pd.to_datetime(c_tail["trade_date"]).dt.strftime("%Y-%m-%d").tolist()
            o_list = c_tail["open"].astype(float).round(2).tolist()
            h_list = c_tail["high"].astype(float).round(2).tolist()
            l_list = c_tail["low"].astype(float).round(2).tolist()
            cl_list = c_tail["close"].astype(float).round(2).tolist()
            v_list = c_tail["volume"].fillna(0).astype(float).astype(int).tolist()
            charts[s] = {"b": [[d_i, o_i, h_i, l_i, c_i, v_i] for d_i, o_i, h_i, l_i, c_i, v_i in zip(ds_list, o_list, h_list, l_list, cl_list, v_list)]}

    row_map = {str(r["s"]): r for r in rows}
    short_commit = get_short_commit(Path(settings["_project_root"]))
    # Enrich options & strip redundant nested `bcs`/`bps` sub-dicts from dashboard JSON (-105 KB!)
    options_slim = []
    for o_orig in options_data:
        o = {k: v for k, v in o_orig.items() if k not in ("bcs", "bps")}
        sym = str(o.get("symbol") or "")
        ri = row_map.get(sym, {})
        is_bull = o.get("primary_payoff_type") == "DEBIT_BULL"
        o["stock_sl"] = compute_structural_stock_sl(
            spot=float(o.get("spot") or ri.get("c") or 0.0),
            ma50=ri.get("m50"),
            ma200=ri.get("m200"),
            bt_sl=ri.get("sl"),
            is_bull=is_bull,
        )
        o["rate_sensitive"] = is_rate_sensitive(sym, str(o.get("sector") or ri.get("sec") or ""))
        o["app_version"] = APP_VERSION
        o["git_commit"] = short_commit
        options_slim.append(o)

    for a in (target_portfolio or {}).get("allocations", []):
        sym = str(a.get("symbol") or "")
        ri = row_map.get(sym, {})
        is_bull = a.get("payoff_type") == "DEBIT_BULL"
        a["stock_sl"] = compute_structural_stock_sl(
            spot=float(a.get("spot") or ri.get("c") or 0.0),
            ma50=ri.get("m50"),
            ma200=ri.get("m200"),
            bt_sl=ri.get("sl"),
            is_bull=is_bull,
        )
        a["rate_sensitive"] = is_rate_sensitive(sym, str(a.get("sector") or ri.get("sec") or ""))
        a["app_version"] = APP_VERSION
        a["git_commit"] = short_commit

    history_entries = update_recommendation_history(
        project_root=Path(settings["_project_root"]),
        run_date=date_str,
        options_data=options_slim,
        rows=rows,
        target_portfolio=target_portfolio,
        macro_regime=macro_regime,
        app_version=APP_VERSION,
        git_commit=short_commit,
        stock_sleeve=stock_sleeve,
    )
    history_stats = compute_history_stats(history_entries, as_of_date=date_str)

    return {
        "run_date": date_str,
        "app_version": APP_VERSION,
        "git_commit": short_commit,
        "model_version": "v6.0_risk_parity_dual_track",
        "bull_count": sum(1 for r in rows if r.get("act") == "BULL_ALPHA"),
        "bear_count": sum(1 for r in rows if r.get("act") == "BEAR_SHORT"),
        "macro_regime": macro_regime,
        "portfolio_bt": portfolio_bt,
        "target_portfolio": target_portfolio,
        "stock_sleeve": stock_sleeve,
        "rows": rows,
        "series": {},
        "charts": charts,
        "equity": {},
        "trades": {},
        "catalysts": catalysts,
        "options": options_slim,
        "history_stats": history_stats,
        "history": history_entries[:180],
    }


def export_dashboard(settings: dict, run_date: str | None = None) -> Path:
    date_str = run_date or datetime.now().strftime("%Y-%m-%d")
    reports_dir = resolve_path(settings, "reports_dir")
    reports_dir.mkdir(parents=True, exist_ok=True)

    payload = build_dashboard_payload(settings, run_date=date_str)
    json_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    atomic_write_text(reports_dir / f"dashboard_data_{date_str}.json", json_str, encoding="utf-8")
    atomic_write_text(reports_dir / "dashboard_data_latest.json", json_str, encoding="utf-8")

    desktop_imgs = _load_desktop_img_map()
    desktop_init = DESKTOP_DATA_INIT.replace("__DASHBOARD_JSON__", json_str)
    desktop_html = (
        HTML_TEMPLATE.replace("__RUN_DATE__", date_str)
        .replace("__EXTRA_HEAD__", COLORFUL_CSS)
        .replace("__DEFAULT_THEME__", "theme-light")
        .replace("__DATA_INIT_BLOCK__", desktop_init)
        .replace("__IMG_MAP_JSON__", json.dumps(desktop_imgs))
    )
    html_path = reports_dir / f"dashboard_{date_str}.html"
    atomic_write_text(html_path, desktop_html, encoding="utf-8")
    atomic_write_text(reports_dir / "dashboard_latest.html", desktop_html, encoding="utf-8")

    android_assets = Path(settings["_project_root"]) / "android-app" / "app" / "src" / "main" / "assets"
    if android_assets.exists():
        mobile_html = (
            HTML_TEMPLATE.replace("__RUN_DATE__", "Live Sync")
            .replace("__EXTRA_HEAD__", COLORFUL_CSS)
            .replace("__DEFAULT_THEME__", "theme-light")
            .replace("__DATA_INIT_BLOCK__", MOBILE_DATA_INIT)
            .replace("__IMG_MAP_JSON__", json.dumps(MOBILE_IMG_MAP))
        )
        atomic_write_text(android_assets / "mobile_dashboard.html", mobile_html, encoding="utf-8")
        atomic_write_text(android_assets / "seed_dashboard_data.json", json_str, encoding="utf-8")

    return html_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Build colorful simplified QuantPulse v5.2 HTML/JSON dashboard.")
    parser.add_argument("--config", default=None)
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    out = export_dashboard(settings, run_date=args.date)
    print(f"Generated colorful QuantPulse dashboard: {out} ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
