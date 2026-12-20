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
  </style>"""


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-HK">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>QuantPulse v5.2 · 彩繪簡明槓鈴工作台｜__RUN_DATE__</title>
__EXTRA_HEAD__
</head>
<body class="__DEFAULT_THEME__">
  <div class="app-wrap" style="display:flex;flex-direction:column;gap:14px;">

    <!-- Slim Top Bar -->
    <header style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <span style="font-size:20px;font-weight:900;background:linear-gradient(135deg,#7c3aed,#ec4899,#06b6d4);-webkit-background-clip:text;-webkit-text-fill-color:transparent;">QuantPulse</span>
        <span id="datePill" class="badge badge-soft mono">__RUN_DATE__ · v5.2</span>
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

    <!-- Position Alert Toast (shown only when user has saved positions) -->
    <section id="posAlertBanner" class="hidden glass-card" style="padding:12px 15px;font-size:12px;"></section>

    <!-- 3 Clean Colorful Tabs -->
    <nav class="tab-bar" id="tabBar">
      <button data-tab="today" class="tab-btn active">🌸 今日行動</button>
      <button data-tab="explore" class="tab-btn">🔎 更多候選</button>
      <button data-tab="record" class="tab-btn">📊 成績單 &amp; 導航團</button>
    </nav>

    <!-- TAB 1: Today's Simple Action -->
    <section id="tab-today" class="tab-panel" style="display:flex;flex-direction:column;gap:14px;">
      <!-- 3 Big Essential KPI Cards -->
      <div id="kpiStrip" class="grid-3"></div>

      <!-- Today's Picks -->
      <div class="glass-card" style="padding:16px;display:flex;flex-direction:column;gap:12px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div>
            <h2 style="margin:0;font-size:16px;font-weight:800;">🎯 今日精選策略（只留必要數字）</h2>
            <p id="targetPortSub" style="margin:3px 0 0;font-size:12px;color:var(--ink-muted);"></p>
          </div>
          <div style="display:flex;align-items:center;gap:6px;font-size:12px;">
            <span style="color:var(--ink-muted);">本金 USD</span>
            <input id="portCapInput" type="number" min="1000" step="500" value="8000" class="mono" style="width:88px;font-weight:700;" />
          </div>
        </div>
        <div id="todayPicksGrid" class="grid-2"></div>
      </div>

      <!-- 3-Step Ultra-Simple Cheat Sheet -->
      <div class="grid-3">
        <div class="step-bubble">
          <div class="step-num" style="background:linear-gradient(135deg,#3b82f6,#6366f1);">1</div>
          <div><div style="font-weight:800;">開市限價買入</div><div style="color:var(--ink-muted);">最多只蝕開倉成本（~2.5% 本金）</div></div>
        </div>
        <div class="step-bubble">
          <div class="step-num" style="background:linear-gradient(135deg,#10b981,#06b6d4);">2</div>
          <div><div style="font-weight:800;">只掛 GTC +65% 止盈</div><div style="color:var(--ink-muted);">唔掛盤中止蝕，避免假跌穿掃損！</div></div>
        </div>
        <div class="step-bubble">
          <div class="step-num" style="background:linear-gradient(135deg,#f472b6,#fb923c);">3</div>
          <div><div style="font-weight:800;">剩 14 日換月</div><div style="color:var(--ink-muted);">未達標就平倉收返殘值～</div></div>
        </div>
      </div>

      <!-- My Tracked Positions -->
      <div id="positionsCard" class="glass-card" style="padding:16px;display:flex;flex-direction:column;gap:10px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <h2 style="margin:0;font-size:15px;font-weight:800;">💼 我的持倉監控</h2>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button id="exportPosBtn" class="pill-btn">匯出</button>
            <button id="importPosBtn" class="pill-btn">匯入</button>
            <input id="importPosFile" type="file" accept=".json,application/json" class="hidden" />
            <button id="clearClosedBtn" class="pill-btn">清空</button>
          </div>
        </div>
        <div id="myPositionsWrap" style="display:flex;flex-direction:column;gap:8px;"></div>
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

    <!-- TAB 3: Track Record & Anime Guide Crew Intro -->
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

      <!-- Simple 2-Year Equity Chart -->
      <div class="glass-card" style="padding:16px;">
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:8px;">
          <div>
            <h2 style="margin:0;font-size:16px;font-weight:800;">📈 $8,000 槓鈴 2 年成績（vs 標普 SPY）</h2>
            <p id="chartSub" style="margin:2px 0 0;font-size:12px;color:var(--ink-muted);"></p>
          </div>
          <div style="display:flex;gap:12px;font-size:12px;font-weight:700;">
            <span style="color:#ec4899;">● 槓鈴策略</span>
            <span style="color:#06b6d4;">● SPY 基準</span>
          </div>
        </div>
        <div id="chartWrap" style="position:relative;width:100%;height:270px;">
          <canvas id="eqCanvas" style="width:100%;height:100%;display:block;"></canvas>
          <div id="chartTip" class="hidden mono" style="position:absolute;top:10px;left:10px;background:var(--surface-solid);border:1.5px solid var(--line);border-radius:12px;padding:7px 10px;font-size:11px;box-shadow:var(--shadow);pointer-events:none;"></div>
        </div>
      </div>

      <!-- 4 Clean Headline Metrics -->
      <div id="simpleMetricsGrid" class="grid-4"></div>

      <!-- Advanced Details Collapsed by Default (Honest v5.2 Transparency!) -->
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
    const THEME_STORAGE_KEY = "quantpulse_ui_theme";
    let exploreDir = "ALL";

    function fmt(v, d = 2) {
      if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
      return Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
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
    }
    document.querySelectorAll(".tab-btn").forEach(b => b.addEventListener("click", () => setTab(b.dataset.tab)));
    document.getElementById("headerPosBtn").addEventListener("click", () => {
      setTab("today");
      document.getElementById("positionsCard").scrollIntoView({ behavior: "smooth", block: "start" });
    });

    // Position Tracker (Preserves v5.2 localStorage schema!)
    function loadSavedPositions() {
      try {
        const raw = localStorage.getItem(POS_STORAGE_KEY);
        return raw ? JSON.parse(raw) : [];
      } catch (e) { return []; }
    }
    function savePositions(list) {
      try { localStorage.setItem(POS_STORAGE_KEY, JSON.stringify(list)); } catch (e) {}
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
    function removeTrackedPosition(key) {
      savePositions(loadSavedPositions().filter(x => x.key !== key));
    }
    function daysBetween(d1, d2) {
      return Math.round((new Date(d2 + "T00:00:00Z") - new Date(d1 + "T00:00:00Z")) / 86400000);
    }
    function evalPos(pos) {
      const today = (DATA.run_date && DATA.run_date.length === 10) ? DATA.run_date : new Date().toISOString().slice(0, 10);
      const row = ROWS.find(x => x.s === pos.symbol);
      const liveSpot = row ? row.c : pos.entry_spot;
      const remDte = daysBetween(today, pos.expiry);
      const isBull = pos.opt_type === "CALL";
      if (remDte <= 0) return { level: "URGENT", cls: "badge-bear", tag: "已到期", msg: `請核對結算並移除`, liveSpot };
      if ((isBull && liveSpot >= pos.short_strike * 0.996) || (!isBull && liveSpot <= pos.short_strike * 1.004)) {
        return { level: "TP", cls: "badge-bull", tag: "🎉 達標止盈", msg: `現價 $${fmt(liveSpot)} 已到目標位 $${pos.short_strike}，留意 GTC $${pos.gtc_tp_sh} 止盈！`, liveSpot };
      }
      if (remDte <= 14) {
        return { level: "ROLL", cls: "badge-warn", tag: `剩 ${remDte} 日換月`, msg: `已進入 14 日內，考慮平倉收返殘值或換下月`, liveSpot };
      }
      return { level: "HOLD", cls: "badge-soft", tag: `安心持有 ${remDte}D`, msg: `現價 $${fmt(liveSpot)} · 續掛 GTC 止盈 $${pos.gtc_tp_sh}`, liveSpot };
    }

    function renderPositionTracker() {
      const list = loadSavedPositions();
      document.getElementById("headerPosCount").textContent = String(list.length);
      const wrap = document.getElementById("myPositionsWrap");
      const banner = document.getElementById("posAlertBanner");
      if (!list.length) {
        banner.classList.add("hidden");
        wrap.innerHTML = `<div style="font-size:12px;color:var(--ink-muted);padding:10px;border-radius:14px;background:var(--surface-soft);">仲未有持倉紀錄～見到啱心水嘅推薦卡按 <b>「＋記倉」</b>，小脈每晚同步就會自動幫你睇住止盈同換月日！</div>`;
        return;
      }
      const evals = list.map(p => ({ p, ev: evalPos(p) }));
      const alerts = evals.filter(x => x.ev.level !== "HOLD");
      if (alerts.length) {
        banner.classList.remove("hidden");
        banner.innerHTML = `<b>🔔 小脈提醒你有 ${alerts.length} 張持倉到價／到期：</b> ` + alerts.map(x => `<span class="mono">${x.p.symbol} [${x.ev.tag}]</span>`).join(" · ");
      } else {
        banner.classList.add("hidden");
      }
      wrap.innerHTML = evals.map(({ p, ev }) => `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:11px 13px;border-radius:14px;background:var(--surface-soft);border:1px solid var(--line);">
          <div style="display:flex;flex-direction:column;gap:3px;">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span class="badge ${ev.cls}">${ev.tag}</span>
              <b class="mono" style="font-size:14px;">${p.symbol}</b>
              <span class="mono" style="font-size:12px;color:var(--ink-muted);">${p.qty}張 · $${p.long_strike}/${p.short_strike}${p.opt_type[0]} · ${p.expiry}</span>
            </div>
            <div style="font-size:12px;color:var(--ink-muted);">${ev.msg}</div>
          </div>
          <button data-rm="${p.key}" class="pill-btn rm-pos-btn">移除</button>
        </div>`).join("");
      wrap.querySelectorAll(".rm-pos-btn").forEach(btn => btn.addEventListener("click", () => removeTrackedPosition(btn.dataset.rm)));
    }
    document.getElementById("clearClosedBtn").addEventListener("click", () => savePositions([]));
    document.getElementById("exportPosBtn").addEventListener("click", () => {
      const blob = new Blob([JSON.stringify(loadSavedPositions(), null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `quantpulse_positions_${DATA.run_date || "backup"}.json`;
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
          if (Array.isArray(parsed)) savePositions(parsed);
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
      document.getElementById("datePill").textContent = `${DATA.run_date} · v5.2`;
      document.getElementById("heroMiniMarket").textContent = `SPY $${fmt(reg.spy_close ?? 0, 2)} · VIX ${fmt(reg.vix ?? 0, 1)}`;
      const cashPct = fmt((TARGET_PORT && TARGET_PORT.cash_reserve_pct) ?? 100, 1);
      const speech = allocs.length
        ? `今日嚴選 ${allocs.length} 張高質素「賺大過蝕」價差，其餘 ${cashPct}% 現金穩穩收息～記得只掛 +65% 止盈單就得啦！`
        : `今日大市未有啱心水嘅靚價單，寧缺勿濫！100% 資金留喺現金池安全收息，等機會再出手～`;
      document.getElementById("heroSpeech").textContent = speech;
      document.getElementById("mainHeading").textContent = allocs.length
        ? `小脈今日精選：${allocs.map(a => a.symbol).join("、")} ✨`
        : `今日安心觀望，守護本金最緊要 ✨`;
    }

    function computeFittedBasket() {
      const userCap = Math.max(1000, Number(document.getElementById("portCapInput").value) || 8000);
      const maxOpt = userCap * 0.25;
      const allocs = (TARGET_PORT && TARGET_PORT.allocations) || [];
      let used = 0, maxP = 0;
      const fitted = [];
      allocs.forEach(a => {
        if (used + a.debit_usd <= maxOpt + 25) {
          const mult = Math.max(1, Math.min(3, Math.floor((maxOpt / Math.max(3, allocs.length)) / a.debit_usd) || 1));
          const effQty = (used + a.debit_usd * mult <= maxOpt) ? mult : 1;
          used += a.debit_usd * effQty;
          maxP += a.max_profit_usd * effQty;
          fitted.push({ ...a, effQty });
        }
      });
      return { userCap, cashUsd: Math.max(0, userCap - used), cashPct: (Math.max(0, userCap - used) / userCap) * 100, used, maxP, fitted };
    }

    function renderToday() {
      const pf = PORT_BT || {};
      const f = computeFittedBasket();
      document.getElementById("kpiStrip").innerHTML = `
        <div class="kpi-tile kpi-mint">
          <div style="font-size:12px;opacity:.92;font-weight:700;">🛡️ 安心現金底盤</div>
          <div class="mono" style="font-size:26px;font-weight:900;margin-top:4px;">$${fmt(f.cashUsd, 0)}</div>
          <div style="font-size:12px;opacity:.92;margin-top:2px;">佔總本金 ${fmt(f.cashPct, 1)}% · 穩賺利息</div>
        </div>
        <div class="kpi-tile kpi-sky">
          <div style="font-size:12px;opacity:.92;font-weight:700;">🎯 今日期權投入</div>
          <div class="mono" style="font-size:26px;font-weight:900;margin-top:4px;">$${fmt(f.used, 0)}</div>
          <div style="font-size:12px;opacity:.92;margin-top:2px;">目標最高賺 +$${fmt(f.maxP, 0)}</div>
        </div>
        <div class="kpi-tile kpi-sakura">
          <div style="font-size:12px;opacity:.92;font-weight:700;">📈 2 年回測表現</div>
          <div class="mono" style="font-size:26px;font-weight:900;margin-top:4px;">${(pf.portfolio_total_return_pct ?? 0) >= 0 ? '+' : ''}${fmt(pf.portfolio_total_return_pct ?? 0, 1)}%</div>
          <div style="font-size:12px;opacity:.92;margin-top:2px;">跑贏標普 ${(pf.spy_total_return_pct ?? 0) >= 0 ? '+' : ''}${fmt(pf.spy_total_return_pct ?? 0, 1)}% 基準</div>
        </div>`;

      document.getElementById("targetPortSub").textContent =
        `總本金 $${fmt(f.userCap, 0)}：現金 ${fmt(f.cashPct, 1)}% ＋ 期權 ${fmt((f.used / f.userCap) * 100, 1)}%`;

      const grid = document.getElementById("todayPicksGrid");
      grid.innerHTML = "";
      f.fitted.forEach(a => {
        const isBull = a.payoff_type === "DEBIT_BULL";
        const card = document.createElement("div");
        card.className = "pick-card";
        card.innerHTML = `
          <div style="display:flex;align-items:center;gap:11px;">
            <img class="avatar-ring" src="${isBull ? IMGS.bull_guide : IMGS.bear_guide}" alt="${isBull ? '多頭' : '防禦'}" />
            <div style="flex:1;min-width:0;">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <span class="badge ${isBull ? 'badge-bull' : 'badge-bear'}">${isBull ? '🟢 買升' : '🔴 買跌'}</span>
                <b class="mono" style="font-size:18px;">${a.symbol}</b>
                <span class="mono" style="font-size:12px;color:var(--ink-muted);">$${fmt(a.spot)}</span>
              </div>
              <div class="mono" style="font-size:12px;color:var(--ink-muted);margin-top:3px;">BUY $${a.long_strike}${a.opt_type[0]} / SELL $${a.short_strike}${a.opt_type[0]} · ${a.expiry}</div>
            </div>
            <button class="grad-btn track-btn" style="padding:7px 13px;font-size:12px;">＋記倉</button>
          </div>
          <div class="grid-4" style="font-size:12px;">
            <div class="stat-mini"><div style="color:var(--ink-muted);font-size:11px;">成本(最多蝕)</div><div class="mono" style="font-weight:800;font-size:14px;">$${fmt(a.debit_usd * a.effQty, 0)}</div></div>
            <div class="stat-mini"><div style="color:var(--ink-muted);font-size:11px;">最高賺 (${fmt(a.reward_risk_ratio, 2)}x)</div><div class="mono" style="font-weight:800;font-size:14px;color:var(--mint);">+$${fmt(a.max_profit_usd * a.effQty, 0)}</div></div>
            <div class="stat-mini"><div style="color:var(--ink-muted);font-size:11px;">GTC +65% 止盈</div><div class="mono" style="font-weight:800;font-size:14px;color:var(--accent);">$${a.gtc_tp_sh}</div></div>
            <div class="stat-mini"><div style="color:var(--ink-muted);font-size:11px;">換月提醒日</div><div class="mono" style="font-weight:800;font-size:13px;">${a.roll_exit_date.slice(5)}</div></div>
          </div>`;
        card.querySelector(".track-btn").addEventListener("click", () => {
          addTrackedPosition({
            symbol: a.symbol, strategy: a.strategy, expiry: a.expiry, roll_exit_date: a.roll_exit_date,
            long_strike: a.long_strike, short_strike: a.short_strike, opt_type: a.opt_type,
            qty: a.effQty, entry_debit_sh: a.entry_debit_sh, gtc_tp_sh: a.gtc_tp_sh,
            gtc_sl_sh: a.gtc_sl_sh, entry_spot: a.spot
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
              <div style="font-weight:900;font-size:14px;color:var(--accent);">小雅話你知：寧缺勿濫～</div>
              <div style="font-size:12px;color:var(--ink-muted);line-height:1.5;margin-top:3px;">
                其餘 <b>$${fmt(f.cashUsd, 0)} (${fmt(f.cashPct, 1)}%)</b> 安心放喺現金池收息，唔好為咗買而硬開唔夠靚嘅單！
              </div>
            </div>
          </div>`;
        grid.appendChild(calm);
      }
    }
    document.getElementById("portCapInput").addEventListener("input", renderToday);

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
          card.innerHTML = `
            <div style="display:flex;align-items:center;gap:10px;">
              <img class="avatar-ring" style="width:44px;height:44px;" src="${isBull ? IMGS.bull_guide : IMGS.bear_guide}" alt="" />
              <div style="flex:1;min-width:0;">
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  ${tBadge}
                  <b class="mono" style="font-size:16px;">${o.symbol}</b>
                  <span class="mono" style="font-size:12px;color:var(--ink-muted);">$${fmt(o.spot)}</span>
                </div>
                <div class="mono" style="font-size:11px;color:var(--ink-muted);margin-top:2px;">${o.primary_legs}</div>
              </div>
              <button class="pill-btn exp-track" style="font-weight:800;">＋記倉</button>
            </div>
            <div class="grid-4" style="font-size:11px;">
              <div class="stat-mini"><div style="color:var(--ink-muted);">成本</div><div class="mono" style="font-weight:800;">$${fmt(o.primary_capital_1c, 0)}</div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);">最高賺</div><div class="mono" style="font-weight:800;color:var(--mint);">+$${fmt(o.primary_credit_1c, 0)}</div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);">GTC止盈</div><div class="mono" style="font-weight:800;color:var(--accent);">$${o.primary_gtc_tp_sh}</div></div>
              <div class="stat-mini"><div style="color:var(--ink-muted);">歷史勝率</div><div class="mono" style="font-weight:800;">${fmt(o.primary_emp_touch_pop ?? o.primary_pop, 1)}%</div></div>
            </div>`;
          card.querySelector(".exp-track").addEventListener("click", () => {
            addTrackedPosition({
              symbol: o.symbol, strategy: o.rec_strategy, expiry: o.expiry, roll_exit_date: o.roll_exit_date,
              long_strike: o.primary_long_strike, short_strike: o.primary_short_strike, opt_type: o.primary_opt_type,
              qty: 1, entry_debit_sh: o.primary_debit_sh, gtc_tp_sh: o.primary_gtc_tp_sh,
              gtc_sl_sh: o.primary_gtc_sl_sh, entry_spot: o.spot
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
      document.getElementById("chartSub").textContent =
        `${pf.start_date || ''} 至 ${pf.end_date || ''}（5 相位平均 · 基準滑點 $${fmt(pf.baseline_slippage_sh ?? 0.04, 2)}/股）`;

      document.getElementById("simpleMetricsGrid").innerHTML = [
        ["2 年總回報", `${(pf.portfolio_total_return_pct ?? 0) >= 0 ? '+' : ''}${fmt(pf.portfolio_total_return_pct ?? 0, 1)}%`, `終值 $${fmt(pf.ending_equity ?? 0, 0)}`, "var(--mint)"],
        ["最大回撤", `${fmt(pf.portfolio_max_dd_pct ?? 0, 1)}%`, `標普 ${fmt(pf.spy_max_dd_pct ?? 0, 1)}%`, "var(--accent)"],
        ["交易勝率", `${fmt(pf.spread_win_rate_pct ?? 0, 1)}%`, `均 ${pf.total_spreads_traded ?? 0} 筆`, "#ec4899"],
        ["平均期權佔比", `${fmt(pf.avg_exposure_pct ?? 0, 1)}%`, "其餘現金收息", "#0ea5e9"],
      ].map(([k, v, s, col]) => `
        <div class="glass-card" style="padding:13px;text-align:center;">
          <div style="font-size:11px;color:var(--ink-muted);font-weight:700;">${k}</div>
          <div class="mono" style="font-size:20px;font-weight:900;color:${col};margin-top:3px;">${v}</div>
          <div class="mono" style="font-size:11px;color:var(--ink-muted);margin-top:2px;">${s}</div>
        </div>`).join("");

      const coh = pf.cohort_returns_pct || {};
      const st = pf.stress_tests || {};
      document.getElementById("stressTestPanel").innerHTML = `
        <div style="font-size:12px;color:var(--ink-muted);" class="mono">
          週一至五相位：${Object.entries(coh).map(([d, v]) => `${d} ${v >= 0 ? '+' : ''}${fmt(v, 1)}%`).join(" · ")}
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
              <div style="color:var(--ink-muted);">${lbl}</div>
              <div style="font-weight:800;margin-top:2px;">${o ? `${o.return_pct >= 0 ? '+' : ''}${fmt(o.return_pct, 1)}%` : '—'}</div>
            </div>`).join("")}
        </div>`;

      const cats = (CATALYSTS || []).filter(c => c.symbol !== "MACRO/SPY").slice(0, 6);
      document.getElementById("catSimpleWrap").innerHTML = cats.length
        ? cats.map(c => `<div style="padding:9px 11px;border-radius:12px;background:var(--surface-soft);"><b class="mono">${c.symbol}</b> · ${c.earnings_date ? '財報 ' + c.earnings_date : (c.dividend_amount || '')} — <span style="color:var(--ink-muted);">${c.summary || ''}</span></div>`).join("")
        : `<div style="color:var(--ink-muted);">暫無迫近特別事件。</div>`;
    }

    // Smooth Colorful 2Y Equity Chart
    const canvas = document.getElementById("eqCanvas");
    const ctx = canvas.getContext("2d");
    function drawEqChart() {
      const cv = (PORT_BT && PORT_BT.curve) || [];
      if (!cv.length) return;
      const wrap = document.getElementById("chartWrap");
      const rect = wrap.getBoundingClientRect();
      if (rect.width < 20 || rect.height < 20) return;
      const dpr = window.devicePixelRatio || 1;
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const W = rect.width, H = rect.height;
      const pad = { top: 16, right: 56, bottom: 26, left: 10 };
      const pW = W - pad.left - pad.right, pH = H - pad.top - pad.bottom;
      ctx.clearRect(0, 0, W, H);
      const vals = [...cv.map(x => x.p), ...cv.map(x => x.spy)];
      const minV = Math.min(...vals) * 0.97, maxV = Math.max(...vals) * 1.02;
      const xFor = i => pad.left + (i / Math.max(1, cv.length - 1)) * pW;
      const yFor = v => pad.top + ((maxV - v) / Math.max(1, maxV - minV)) * pH;
      const dark = document.body.classList.contains("theme-dark");

      ctx.font = "11px ui-monospace, monospace";
      for (let g = 0; g <= 3; g++) {
        const val = minV + (g / 3) * (maxV - minV), y = yFor(val);
        ctx.strokeStyle = dark ? "rgba(196,181,253,0.18)" : "rgba(124,58,237,0.12)";
        ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
        ctx.fillStyle = dark ? "#c4b5fd" : "#5b587a";
        ctx.fillText("$" + Math.round(val), W - pad.right + 6, y + 4);
      }

      // SPY line
      ctx.save();
      ctx.strokeStyle = "#06b6d4"; ctx.lineWidth = 2; ctx.setLineDash([4, 3]); ctx.beginPath();
      cv.forEach((pt, i) => { const x = xFor(i), y = yFor(pt.spy); if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
      ctx.stroke(); ctx.restore();

      // Barbell gradient area
      const areaGrad = ctx.createLinearGradient(0, pad.top, 0, H - pad.bottom);
      areaGrad.addColorStop(0, "rgba(236,72,153,0.28)");
      areaGrad.addColorStop(1, "rgba(124,58,237,0.02)");
      ctx.beginPath();
      cv.forEach((pt, i) => { const x = xFor(i), y = yFor(pt.p); if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
      ctx.lineTo(xFor(cv.length - 1), H - pad.bottom);
      ctx.lineTo(xFor(0), H - pad.bottom);
      ctx.closePath();
      ctx.fillStyle = areaGrad;
      ctx.fill();

      // Barbell vibrant stroke
      const lnGrad = ctx.createLinearGradient(pad.left, 0, W - pad.right, 0);
      lnGrad.addColorStop(0, "#7c3aed"); lnGrad.addColorStop(1, "#ec4899");
      ctx.beginPath();
      ctx.strokeStyle = lnGrad; ctx.lineWidth = 3;
      cv.forEach((pt, i) => { const x = xFor(i), y = yFor(pt.p); if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
      ctx.stroke();

      // X dates
      ctx.fillStyle = dark ? "#c4b5fd" : "#5b587a";
      ctx.fillText(cv[0].d.slice(2, 7), pad.left, H - 8);
      ctx.fillText(cv[cv.length - 1].d.slice(2, 7), W - pad.right - 36, H - 8);
    }
    canvas.addEventListener("mousemove", (ev) => {
      const cv = (PORT_BT && PORT_BT.curve) || [];
      if (!cv.length) return;
      const rect = canvas.getBoundingClientRect();
      const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left - 10) / Math.max(1, rect.width - 66)));
      const pt = cv[Math.round(frac * (cv.length - 1))];
      const tip = document.getElementById("chartTip");
      tip.classList.remove("hidden");
      tip.innerHTML = `<b>${pt.d}</b><br/>槓鈴 $${fmt(pt.p, 0)} · SPY $${fmt(pt.spy, 0)}`;
    });
    canvas.addEventListener("mouseleave", () => document.getElementById("chartTip").classList.add("hidden"));
    new ResizeObserver(drawEqChart).observe(document.getElementById("chartWrap"));

    function bootAll() {
      mountImages();
      renderHero();
      renderPositionTracker();
      renderToday();
      renderExplore();
      renderRecord();
      requestAnimationFrame(drawEqChart);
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
    const TARGET_PORT = DATA.target_portfolio || {};"""


MOBILE_DATA_INIT = """    let DATA = window.QuantBridge
      ? JSON.parse(window.QuantBridge.getDashboardJson())
      : { run_date: "offline", rows: [], catalysts: [], options: [], macro_regime: {}, portfolio_bt: {}, target_portfolio: {} };
    let ROWS = DATA.rows || [];
    let CATALYSTS = DATA.catalysts || [];
    let OPTIONS = DATA.options || [];
    let REGIME = DATA.macro_regime || {};
    let PORT_BT = DATA.portfolio_bt || {};
    let TARGET_PORT = DATA.target_portfolio || {};

    window.reloadFromBridge = function() {
      if (!window.QuantBridge) return;
      DATA = JSON.parse(window.QuantBridge.getDashboardJson());
      ROWS = DATA.rows || [];
      CATALYSTS = DATA.catalysts || [];
      OPTIONS = DATA.options || [];
      REGIME = DATA.macro_regime || {};
      PORT_BT = DATA.portfolio_bt || {};
      TARGET_PORT = DATA.target_portfolio || {};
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

    macro_regime = target_portfolio.get("regime") or evaluate_live_macro_regime(storage)
    catalysts = safe_read_json(catalysts_dir / f"catalysts_{date_str}.json", default=[], logger=LOG)
    opt_json = Path(settings["_project_root"]) / "data" / "options" / f"options_income_{date_str}.json"
    options_data = safe_read_json(opt_json, default={}, logger=LOG).get("results", [])

    rows = []
    series = {}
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

        df = storage.get_ohlcv(s)
        if not df.empty:
            df["ma50"] = df["close"].rolling(50).mean()
            df["ma200"] = df["close"].rolling(200).mean()
            sub = df.tail(76).iloc[::3]
            if sub.index[-1] != df.index[-1]:
                sub = pd.concat([sub, df.tail(1)])
            series[s] = {
                "d": [pd.to_datetime(x).strftime("%m-%d") for x in sub["trade_date"]],
                "c": [round(float(x), 2) for x in sub["close"]],
                "m50": [round(float(x), 2) if pd.notna(x) else None for x in sub["ma50"]],
                "m200": [round(float(x), 2) if pd.notna(x) else None for x in sub["ma200"]],
            }

    return {
        "run_date": date_str,
        "model_version": "v5.2_barbell_asymmetric_debit",
        "bull_count": sum(1 for r in rows if r.get("act") == "BULL_ALPHA"),
        "bear_count": sum(1 for r in rows if r.get("act") == "BEAR_SHORT"),
        "macro_regime": macro_regime,
        "portfolio_bt": portfolio_bt,
        "target_portfolio": target_portfolio,
        "rows": rows,
        "series": series,
        "equity": {},
        "trades": {},
        "catalysts": catalysts,
        "options": options_data,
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
