"""Institutional US Barbell Asymmetric Debit Spread Workstation Generator (v5):
Builds self-contained desktop HTML (`reports/dashboard_latest.html`), mobile JSON (`reports/dashboard_data_latest.json`),
and Android WebView UI (`android-app/app/src/main/assets/mobile_dashboard.html`) featuring:
- $8,000 Small-Account Barbell Engine (75% Safe Cash Floor + 25% Bidirectional Bull Call / Bear Put Debit Spreads)
- 100% Positive-Skew Options Studio (Max Profit > Max Loss, GTC TP/SL Bracket Prices, 14-DTE Roll Dates)
- Persistent 1-Tap Position Tracker (`localStorage`) with automatic Daily Sync Exit / Stop / 14-DTE Roll Alerts!
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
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

LOG = get_logger("dashboard.v5_barbell")


MOBILE_DARK_STYLE = """  <style>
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
  </style>"""


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-HK">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>美股全天候槓鈴正偏度期權工作台 v5.2｜__RUN_DATE__</title>
  <script src="__TAILWIND_SRC__"></script>
__EXTRA_HEAD__
</head>
<body class="bg-[var(--background)] text-[var(--foreground)] antialiased m-0 p-0">
  <div class="max-w-7xl mx-auto px-4 sm:px-6 py-4 space-y-4 min-w-0">

    <!-- Header -->
    <header class="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 pb-3 border-b border-[var(--border)]">
      <div class="min-w-0">
        <div class="flex flex-wrap items-center gap-2">
          <h1 id="mainHeading" class="text-lg sm:text-2xl font-bold tracking-tight">美股全天候槓鈴正偏度期權工作台 v5.2</h1>
          <span class="px-2.5 py-0.5 text-xs font-semibold rounded-full bg-[var(--secondary)] text-[var(--primary)] border border-[var(--border)]">
            __RUN_DATE__ · 100% 賺大過蝕 (R:R &ge; 1.2x)
          </span>
        </div>
        <p id="subHeading" class="text-xs text-[var(--muted-foreground)] mt-1">
          72隻全美股與零財報地雷ETF · 75%保本現金底盤 + 25%雙向買方價差 (Bull Call / Bear Put) · 免捱夜 GTC 止盈止蝕 + 14DTE 換月
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2 text-xs">
        <button id="headerPosBtn" class="px-3 py-1.5 rounded-lg bg-[var(--primary)] text-[var(--primary-foreground)] font-semibold">
          我的持倉監控 (<span id="headerPosCount">0</span>)
        </button>
      </div>
    </header>

    <!-- Live Saved Position Exit / Roll Alert Strip (visible whenever user tracks positions) -->
    <section id="posAlertBanner" class="hidden rounded-xl border p-3.5 space-y-2"></section>

    <!-- Macro & Volatility Regime Banner -->
    <section id="regimeBanner" class="rounded-xl border border-[var(--border)] bg-[var(--card)] p-3.5"></section>

    <!-- KPI Strip -->
    <section id="kpiStrip" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5"></section>

    <!-- Tabs -->
    <nav class="flex items-center gap-1.5 border-b border-[var(--border)] overflow-x-auto whitespace-nowrap pb-2" id="tabBar">
      <button data-tab="barbell" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        今日槓鈴推薦籃 &amp; 我的持倉
      </button>
      <button data-tab="options" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        雙向正偏度期權室 (賺&gt;蝕)
      </button>
      <button data-tab="overview" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        $8k槓鈴2年淨值 / 走勢圖
      </button>
      <button data-tab="screener" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        72美股與ETF多空四因子榜
      </button>
      <button data-tab="catalysts" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        自動財報禁入與宏觀雷達
      </button>
    </nav>

    <!-- TAB 1: Today's $8k Barbell Action Basket & 1-Tap Position Tracker -->
    <section id="tab-barbell" class="tab-panel space-y-4">
      <!-- MyTracked Positions Tracker Card -->
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 class="text-sm font-bold">我的實戰期權持倉與每日平倉／14日換月警報</h2>
            <p class="text-xs text-[var(--muted-foreground)] mt-0.5">在下方推薦籃或期權模擬器點「+ 記入持倉」，每晚按同步即自動檢查止盈、破位止蝕及 &le;14 DTE 換月提醒（本機永久保存）。</p>
          </div>
          <div class="flex flex-wrap items-center gap-1.5">
            <button id="exportPosBtn" class="px-2.5 py-1 text-xs rounded-lg bg-[var(--secondary)] text-[var(--foreground)] border border-[var(--border)]">
              匯出備份
            </button>
            <button id="importPosBtn" class="px-2.5 py-1 text-xs rounded-lg bg-[var(--secondary)] text-[var(--foreground)] border border-[var(--border)]">
              匯入備份
            </button>
            <input id="importPosFile" type="file" accept=".json,application/json" class="hidden" />
            <button id="clearClosedBtn" class="px-2.5 py-1 text-xs rounded-lg bg-[var(--secondary)] text-[var(--muted-foreground)] hover:text-[var(--foreground)] border border-[var(--border)]">
              清空全部紀錄
            </button>
          </div>
        </div>
        <div id="myPositionsWrap" class="space-y-2 text-xs"></div>
      </div>

      <!-- Barbell Allocation Basket -->
      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 class="text-sm font-bold">今日槓鈴最優去重期權籃（75%+ 保本現金 ＋ &le;25% 雙向正偏度價差）</h3>
              <p id="targetPortSub" class="text-xs text-[var(--muted-foreground)] mt-0.5"></p>
            </div>
            <div class="flex items-center gap-2 text-xs">
              <span class="text-[var(--muted-foreground)]">我的總本金 (USD):</span>
              <input id="portCapInput" type="number" min="1000" step="500" value="8000"
                class="w-24 px-2.5 py-1 font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]" />
            </div>
          </div>

          <div class="overflow-x-auto">
            <table class="w-full text-xs text-left border-collapse min-w-[720px]">
              <thead>
                <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
                  <th class="py-2 px-2">方向 / 標的</th>
                  <th class="py-2 px-2">實盤合約與到期日</th>
                  <th class="py-2 px-2 text-right">建議張數</th>
                  <th class="py-2 px-2 text-right">開倉總成本</th>
                  <th class="py-2 px-2 text-right">最高淨利潤</th>
                  <th class="py-2 px-2 text-right">GTC 止盈 / 止蝕價</th>
                  <th class="py-2 px-2 text-right">14日換月日</th>
                  <th class="py-2 px-2 text-center">記倉追蹤</th>
                </tr>
              </thead>
              <tbody id="targetPortBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
            </table>
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
          <h3 class="text-sm font-bold">槓鈴資金安全墊與免捱夜操作鐵律</h3>
          <div id="barbellSplitBox" class="space-y-2.5 text-xs"></div>
          <div class="border-t border-[var(--border)] pt-3 space-y-1.5 text-xs text-[var(--muted-foreground)] leading-relaxed">
            <div class="font-semibold text-[var(--foreground)]">香港時區免捱夜 3 步曲：</div>
            <div>1. <b>開倉限價單</b>：美股開市後按「實盤淨付」掛 Combo 限價單買入價差（最大虧損完全封頂）。</div>
            <div>2. <b>只掛 GTC 止盈、禁掛盤中止蝕</b>：買方價差成本已封頂（佔$8k僅~2.5%）；5相位回測證實盤中 -40% 止蝕會被假跌穿掃損大蝕 54pp！只掛 <b>GTC +65% 止盈限價單</b>即可安心瞓覺。</div>
            <div>3. <b>剩 14 日換月</b>：若去到「14日換月日」仍未入價獲利，主動平倉收回殘值，絕不死坐最後兩週。</div>
          </div>
        </div>
      </div>

      <!-- 2Y Multi-Phase Barbell Walk-Forward Attribution Strip -->
      <div id="portMetricsGrid" class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3"></div>
      <!-- Honesty Audit: 5-Cohort Dispersion + Cash/Bull/Bear Attribution + Slippage Stress Matrix -->
      <div id="stressTestPanel" class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3"></div>
    </section>

    <!-- TAB 2: 100% Positive-Skew Bidirectional Options Studio -->
    <section id="tab-options" class="tab-panel hidden space-y-4">
      <div id="optKpiStrip" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5"></div>

      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3.5">
          <div class="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <h3 class="text-sm font-bold">雙向買方價差 GTC 落盤計算機</h3>
            <span id="optExpBadge" class="text-xs font-mono px-2 py-0.5 rounded bg-[var(--secondary)]">—</span>
          </div>

          <div class="space-y-2.5 text-xs">
            <div>
              <label class="text-[var(--muted-foreground)] block mb-1">選擇美股 / ETF 標的</label>
              <select id="optSymbolSelect" class="w-full px-2.5 py-1.5 font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]"></select>
            </div>
            <div>
              <label class="text-[var(--muted-foreground)] block mb-1">正偏度買方方向（100% 賺大過蝕）</label>
              <select id="optModeSelect" class="w-full px-2.5 py-1.5 rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="RECOMMENDED">系統多空因子自動配對（最優淨EV）</option>
                <option value="BCS">Bull Call Debit Spread（買升・封頂博大）</option>
                <option value="BPS">Bear Put Debit Spread（買跌・跌市進攻/對沖）</option>
              </select>
            </div>
            <div>
              <div class="flex justify-between mb-1">
                <label for="optContracts" class="text-[var(--muted-foreground)]">合約張數 (1張 = 100股)</label>
                <span id="optContractsDisp" class="font-mono font-bold text-[var(--primary)]">1 張</span>
              </div>
              <input id="optContracts" type="range" min="1" max="5" step="1" value="1" class="w-full accent-[var(--primary)]" />
            </div>
          </div>

          <div id="optSimOutput" class="rounded-lg bg-[var(--background)] border border-[var(--border)] p-3 space-y-1.5 text-xs"></div>
          <button id="simTrackBtn" class="w-full py-2 rounded-lg bg-[var(--primary)] text-[var(--primary-foreground)] text-xs font-bold hover:opacity-90 transition-opacity">
            + 一鍵記入我的持倉監控
          </button>
          <p id="optSimReason" class="text-xs text-[var(--muted-foreground)] leading-relaxed"></p>
        </div>

        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3 min-w-0">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <select id="optTierFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="ALL">全部分層</option>
                <option value="TIER_1">Tier 1 細倉首選 (&le;$240·高淨EV)</option>
                <option value="TIER_2">Tier 2 正EV次選觀察</option>
                <option value="TIER_3">Tier 3 跨財報/差價闊封鎖</option>
              </select>
              <select id="optStratFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="ALL">全部方向 (Bull + Bear)</option>
                <option value="Bull Call">🟢 Bull Call (順勢買升)</option>
                <option value="Bear Put">🔴 Bear Put (破位買跌)</option>
              </select>
              <select id="optAssetFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="ALL">個股 + ETF</option>
                <option value="ETF">只看零財報地雷 ETF</option>
                <option value="STOCK">只看美股龍頭個股</option>
              </select>
            </div>
            <span class="text-xs text-[var(--muted-foreground)]">點擊任意行載入左側模擬器</span>
          </div>

          <div class="overflow-x-auto">
            <table class="w-full text-xs text-left border-collapse min-w-[860px]">
              <thead>
                <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
                  <th class="py-2 px-2">分層</th>
                  <th class="py-2 px-2">標的 / Alpha</th>
                  <th class="py-2 px-2">正偏度買方價差合約</th>
                  <th class="py-2 px-2 text-right">封頂成本</th>
                  <th class="py-2 px-2 text-right">最高利潤</th>
                  <th class="py-2 px-2 text-right">賺賠比</th>
                  <th class="py-2 px-2 text-right">GTC 止盈/止蝕</th>
                  <th class="py-2 px-2 text-right">混合淨EV (RN/實證)</th>
                  <th class="py-2 px-2 text-right">雙重障礙勝率</th>
                  <th class="py-2 px-2 text-center">記倉</th>
                </tr>
              </thead>
              <tbody id="optTableBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
            </table>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 3: $8k Barbell 2-Year Equity Curve & Underlying Technical Chart -->
    <section id="tab-overview" class="tab-panel hidden space-y-4">
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3.5 space-y-2.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-xs font-semibold text-[var(--muted-foreground)]">快速切換美股／ETF（綠點=多頭領漲 · 紅點=空頭破位 · 黃點=觀察）：</span>
          <select id="symbolSelect" class="px-2.5 py-1 text-xs font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]"></select>
        </div>
        <div id="symbolPills" class="flex flex-wrap gap-1.5"></div>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 min-w-0">
          <div class="flex flex-wrap items-start justify-between gap-2 mb-3">
            <div>
              <div class="flex flex-wrap items-center gap-2">
                <h2 id="chartTitle" class="text-lg font-bold font-mono">BARBELL</h2>
                <span id="chartName" class="text-xs text-[var(--muted-foreground)]"></span>
                <span id="chartBadge" class="px-2 py-0.5 text-xs font-semibold rounded-full"></span>
                <span id="chartSector" class="px-2 py-0.5 text-xs rounded-full bg-[var(--background)] border border-[var(--border)] text-[var(--muted-foreground)]"></span>
              </div>
              <div id="chartMeta" class="text-xs text-[var(--muted-foreground)] mt-1 font-mono tabular-nums"></div>
            </div>
            <div class="inline-flex rounded-lg border border-[var(--border)] bg-[var(--background)] p-0.5 text-xs">
              <button id="modePort" class="px-2.5 py-1 rounded-md font-semibold">$8k槓鈴vs標普</button>
              <button id="modePrice" class="px-2.5 py-1 rounded-md font-semibold">標的技術均線</button>
            </div>
          </div>

          <div id="legendRow" class="flex flex-wrap items-center gap-3 text-xs text-[var(--muted-foreground)] mb-2"></div>

          <div id="chartWrap" class="relative w-full h-80 sm:h-96">
            <canvas id="mainCanvas" class="w-full h-full block"></canvas>
            <div id="chartTooltip" class="hidden pointer-events-none absolute top-2 left-2 bg-[var(--background)] border border-[var(--border)] rounded-lg px-3 py-2 text-xs font-mono tabular-nums shadow-lg z-10"></div>
          </div>

          <div id="diagBanner" class="mt-3 text-xs px-3 py-2 rounded-lg border border-[var(--border)] bg-[var(--background)]"></div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3.5 min-w-0">
          <div class="flex items-center justify-between border-b border-[var(--border)] pb-2.5">
            <h3 class="text-sm font-bold">標的多空因子剖面</h3>
            <span id="planSymbolTag" class="text-xs font-mono px-2 py-0.5 rounded bg-[var(--secondary)]">SPY</span>
          </div>
          <div class="grid grid-cols-2 gap-2 text-center font-mono tabular-nums text-xs">
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">橫截面 Alpha 分位</div>
              <div id="fAlphaPct" class="text-base font-bold mt-0.5">—</div>
            </div>
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">RS 相對強度 (1-99)</div>
              <div id="fRsRating" class="text-base font-bold mt-0.5">—</div>
            </div>
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">殘差動能 Z-Score</div>
              <div id="fMomZ" class="text-base font-bold mt-0.5">—</div>
            </div>
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">Yang-Zhang 波幅</div>
              <div id="fYzVol" class="text-base font-bold mt-0.5">—</div>
            </div>
          </div>
          <div id="stockOptQuickBox" class="rounded-lg bg-[var(--background)] border border-[var(--border)] p-3 space-y-2 text-xs"></div>
        </div>
      </div>
    </section>

    <!-- TAB 4: 72-Asset Bidirectional Factor Screener -->
    <section id="tab-screener" class="tab-panel hidden space-y-4">
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2.5">
          <div class="flex flex-wrap items-center gap-2">
            <input id="searchInput" type="text" placeholder="搜尋美股或 ETF 代號..."
              class="px-3 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)] w-44" />
            <select id="assetTypeFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
              <option value="ALL">全部美股與ETF (72)</option>
              <option value="ETF">12隻零財報地雷 ETF</option>
              <option value="STOCK">60隻美股龍頭個股</option>
            </select>
            <select id="statusFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
              <option value="ALL">全部多空方向</option>
              <option value="BULL_ALPHA">🟢 多頭領漲 (配 Bull Call)</option>
              <option value="BEAR_SHORT">🔴 空頭破位 (配 Bear Put)</option>
              <option value="WATCH_PULLBACK">🟡 拉回觀察</option>
            </select>
          </div>
          <span id="tableCount" class="text-xs text-[var(--muted-foreground)]"></span>
        </div>

        <div class="overflow-x-auto">
          <table class="w-full text-xs text-left border-collapse min-w-[960px]">
            <thead>
              <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
                <th class="py-2.5 px-2 cursor-pointer" data-sort="s">代號 / 類別</th>
                <th class="py-2.5 px-2">多空方向</th>
                <th class="py-2.5 px-2 text-right cursor-pointer" data-sort="c">現價</th>
                <th class="py-2.5 px-2 text-right cursor-pointer" data-sort="ap">Alpha分位</th>
                <th class="py-2.5 px-2 text-right cursor-pointer" data-sort="zm">殘差動能Z</th>
                <th class="py-2.5 px-2 text-right cursor-pointer" data-sort="zq">盈利質量Z</th>
                <th class="py-2.5 px-2 text-right cursor-pointer" data-sort="rs">RS強度</th>
                <th class="py-2.5 px-2 text-right cursor-pointer" data-sort="p50">距MA50</th>
                <th class="py-2.5 px-2 text-right cursor-pointer" data-sort="yz">YZ波幅</th>
                <th class="py-2.5 px-2 text-right cursor-pointer" data-sort="rsi">RSI14</th>
                <th class="py-2.5 px-2">下次財報日</th>
              </tr>
            </thead>
            <tbody id="screenerBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 5: Automated Catalysts & Macro Radar -->
    <section id="tab-catalysts" class="tab-panel hidden space-y-4">
      <div id="catalystGrid" class="grid grid-cols-1 lg:grid-cols-2 gap-4"></div>
    </section>

  </div>

  <script>
__DATA_INIT_BLOCK__

    const POS_STORAGE_KEY = "quantpulse_v5_barbell_positions";
    let selectedSymbol = (ROWS[0] || { s: "SPY" }).s;
    let selectedOptSymbol = (OPTIONS[0] || { symbol: "QQQ" }).symbol;
    let chartMode = (PORT_BT && PORT_BT.curve && PORT_BT.curve.length) ? "portfolio" : "price";
    let sortKey = "ap";
    let sortAsc = false;
    let hoverIdx = -1;

    function fmt(v, d = 2) {
      if (v === null || v === undefined || Number.isNaN(Number(v))) return "N/A";
      return Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    }

    function actionMeta(act) {
      if (act === "BULL_ALPHA") return { text: "BULL 多頭領漲", cls: "bg-[var(--secondary)] text-[var(--success)] border border-[var(--border)]", dot: "var(--success)" };
      if (act === "BEAR_SHORT") return { text: "BEAR 空頭破位", cls: "bg-[var(--secondary)] text-[var(--error)] border border-[var(--border)]", dot: "var(--error)" };
      if (act === "MEAN_REV_DIP") return { text: "超賣反彈", cls: "bg-[var(--secondary)] text-[var(--primary)] border border-[var(--border)]", dot: "var(--primary)" };
      if (act === "WATCH_PULLBACK") return { text: "拉回觀察", cls: "bg-[var(--secondary)] text-[var(--warning)] border border-[var(--border)]", dot: "var(--warning)" };
      return { text: "中性觀望", cls: "bg-[var(--secondary)] text-[var(--muted-foreground)] border border-[var(--border)]", dot: "var(--muted-foreground)" };
    }

    // Persistent LocalStorage Position Tracker & Daily Exit / 14-DTE Roll Auditor
    function loadSavedPositions() {
      try {
        const raw = localStorage.getItem(POS_STORAGE_KEY);
        return raw ? JSON.parse(raw) : [];
      } catch (e) {
        return [];
      }
    }

    function savePositions(list) {
      try {
        localStorage.setItem(POS_STORAGE_KEY, JSON.stringify(list));
      } catch (e) {}
      renderPositionTracker();
    }

    function addTrackedPosition(posObj) {
      const list = loadSavedPositions();
      const key = `${posObj.symbol}_${posObj.expiry}_${posObj.opt_type}_${posObj.long_strike}_${posObj.short_strike}`;
      const existing = list.find(x => x.key === key);
      if (existing) {
        existing.qty = (existing.qty || 1) + (posObj.qty || 1);
      } else {
        list.unshift({
          key,
          added_date: DATA.run_date || new Date().toISOString().slice(0, 10),
          ...posObj
        });
      }
      savePositions(list);
    }

    function removeTrackedPosition(key) {
      savePositions(loadSavedPositions().filter(x => x.key !== key));
    }

    function daysBetween(d1Str, d2Str) {
      const a = new Date(d1Str + "T00:00:00Z");
      const b = new Date(d2Str + "T00:00:00Z");
      return Math.round((b - a) / 86400000);
    }

    function evaluatePositionAlert(pos) {
      const todayStr = (DATA.run_date && DATA.run_date.length === 10) ? DATA.run_date : new Date().toISOString().slice(0, 10);
      const row = ROWS.find(x => x.s === pos.symbol);
      const liveSpot = row ? row.c : pos.entry_spot;
      const ma50 = row ? row.m50 : pos.entry_spot;
      const earnDate = row ? row.ed : null;
      const remDte = daysBetween(todayStr, pos.expiry);
      const daysToEarn = (earnDate && earnDate.length >= 10) ? daysBetween(todayStr, earnDate.slice(0, 10)) : null;
      const isBull = pos.opt_type === "CALL";

      if (remDte <= 0) {
        return { level: "URGENT", cls: "text-[var(--error)] border-[var(--error)]", tag: "已到期結算", msg: `合約已到期 (${pos.expiry})，請核對結算損益並移除紀錄。`, liveSpot, remDte };
      }
      // 1) Target Profit Zone Reached!
      if ((isBull && liveSpot >= pos.short_strike * 0.996) || (!isBull && liveSpot <= pos.short_strike * 1.004)) {
        return { level: "TP", cls: "text-[var(--success)] border-[var(--success)]", tag: "達標止盈區", msg: `現價 $${fmt(liveSpot)} 已殺入目標行使價 $${pos.short_strike}！請檢查 GTC 止盈單 ($${pos.gtc_tp_sh}) 是否已成交或立即平倉鎖利！`, liveSpot, remDte };
      }
      // 2) Imminent Earnings Warning (<= 3 days)
      if (daysToEarn !== null && daysToEarn >= 0 && daysToEarn <= 3) {
        return { level: "WARN", cls: "text-[var(--error)] border-[var(--error)]", tag: `財報倒數${daysToEarn}日`, msg: `${pos.symbol} 將於 ${earnDate} 公布業績，建議放榜前平倉規避 IV Crush！`, liveSpot, remDte };
      }
      // 3) 14-DTE Time-Stop Roll Alert
      if (remDte <= 14) {
        const inProfitDir = (isBull && liveSpot > pos.long_strike) || (!isBull && liveSpot < pos.long_strike);
        return {
          level: "ROLL",
          cls: "text-[var(--warning)] border-[var(--warning)]",
          tag: `剩 ${remDte} 日換月`,
          msg: inProfitDir
            ? `剩餘 ${remDte} 日且處於順勢價內區，可上移止盈保護利潤，最遲剩 4 日前平倉。`
            : `剩餘 ${remDte} 日 (<=14DTE) 仍未入價脫離成本區，建議立即平倉收回殘值或換下月合約！`,
          liveSpot,
          remDte
        };
      }
      // 4) Underlying Trend Reversal Warning
      if ((isBull && liveSpot < Math.min(pos.entry_spot * 0.955, ma50 * 0.975)) || (!isBull && liveSpot > Math.max(pos.entry_spot * 1.045, ma50 * 1.025))) {
        return { level: "SL", cls: "text-[var(--warning)] border-[var(--warning)]", tag: "趨勢破位提醒", msg: `現價 $${fmt(liveSpot)} 已反向偏離趨勢（定義風險價差無須恐慌盤中市價斬倉，最大虧損已鎖死；可參考 $${pos.gtc_sl_sh} 檢視是否換馬）。`, liveSpot, remDte };
      }
      const movePct = ((liveSpot - pos.entry_spot) / Math.max(0.01, pos.entry_spot)) * 100 * (isBull ? 1 : -1);
      return { level: "HOLD", cls: "text-[var(--primary)] border-[var(--border)]", tag: `順勢持有 (${remDte}D)`, msg: `現價 $${fmt(liveSpot)}（順向變動 ${movePct >= 0 ? '+' : ''}${fmt(movePct, 1)}%），續掛 GTC 止盈 $${pos.gtc_tp_sh} / 止蝕 $${pos.gtc_sl_sh}（換月日 ${pos.roll_exit_date}）。`, liveSpot, remDte };
    }

    function renderPositionTracker() {
      const list = loadSavedPositions();
      document.getElementById("headerPosCount").textContent = String(list.length);
      const wrap = document.getElementById("myPositionsWrap");
      const banner = document.getElementById("posAlertBanner");

      if (!list.length) {
        banner.classList.add("hidden");
        wrap.innerHTML = `<div class="p-3 rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--muted-foreground)]">目前未有記錄持倉。開倉後點擊下方任意策略右側嘅 <b>「+ 記倉」</b>，系統每晚同步就會自動幫你盯實止盈、止蝕同 14 日換月時間！</div>`;
        return;
      }

      const evals = list.map(p => ({ pos: p, ev: evaluatePositionAlert(p) }));
      const actionNeeded = evals.filter(x => x.ev.level !== "HOLD");

      if (actionNeeded.length) {
        banner.className = "rounded-xl border border-[var(--warning)] bg-[var(--card)] p-3.5 space-y-1.5 text-xs";
        banner.innerHTML = `
          <div class="font-bold text-[var(--warning)]">每日持倉出場／換月雷達：你有 ${actionNeeded.length} 筆持倉觸發操作提醒！</div>
          ${actionNeeded.map(x => `<div class="font-mono"><b>[${x.ev.tag}] ${x.pos.symbol}</b> (${x.pos.qty}張 ${x.pos.expiry} $${x.pos.long_strike}/$${x.pos.short_strike}${x.pos.opt_type[0]}) — ${x.ev.msg}</div>`).join("")}`;
      } else {
        banner.className = "rounded-xl border border-[var(--border)] bg-[var(--card)] p-3 text-xs flex items-center justify-between";
        banner.innerHTML = `<span><b>持倉狀態正常：</b>已追蹤 ${list.length} 筆正偏度價差，全部處於 GTC 自動監控區間內，無須熬夜盯盤。</span>`;
      }

      wrap.innerHTML = evals.map(({ pos, ev }) => `
        <div class="p-3 rounded-lg bg-[var(--background)] border ${ev.cls} flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2">
          <div class="space-y-0.5">
            <div class="flex flex-wrap items-center gap-2 font-mono">
              <span class="px-2 py-0.5 rounded font-bold bg-[var(--secondary)] ${ev.cls}">${ev.tag}</span>
              <span class="font-bold text-sm">${pos.symbol}</span>
              <span>${pos.qty}張 · BUY $${pos.long_strike}${pos.opt_type[0]} / SELL $${pos.short_strike}${pos.opt_type[0]} (${pos.expiry})</span>
              <span class="text-[var(--muted-foreground)]">成本 $${pos.entry_debit_sh}/股 ($${Math.round(pos.entry_debit_sh * 100 * pos.qty)})</span>
            </div>
            <div class="text-[var(--muted-foreground)]">${ev.msg}</div>
          </div>
          <button data-rm="${pos.key}" class="rm-pos-btn shrink-0 px-2.5 py-1 rounded bg-[var(--secondary)] hover:bg-[var(--error)] hover:text-white text-xs font-semibold transition-colors">
            已平倉移除
          </button>
        </div>`).join("");

      wrap.querySelectorAll(".rm-pos-btn").forEach(btn => {
        btn.addEventListener("click", () => removeTrackedPosition(btn.dataset.rm));
      });
    }

    document.getElementById("clearClosedBtn").addEventListener("click", () => savePositions([]));
    document.getElementById("exportPosBtn").addEventListener("click", () => {
      const payload = JSON.stringify(loadSavedPositions(), null, 2);
      const blob = new Blob([payload], { type: "application/json" });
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
      const file = ev.target.files && ev.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        try {
          const parsed = JSON.parse(String(reader.result || "[]"));
          if (Array.isArray(parsed)) savePositions(parsed);
        } catch (e) {}
      };
      reader.readAsText(file);
      ev.target.value = "";
    });
    document.getElementById("headerPosBtn").addEventListener("click", () => setTab("barbell"));

    function renderRegimeBanner() {
      const reg = REGIME || {};
      const u = reg.us_regime || "NEUTRAL_CHOP";
      const badgeCls = u === "RISK_ON"
        ? "bg-[var(--secondary)] text-[var(--success)] border-[var(--success)]"
        : u === "RISK_OFF"
        ? "bg-[var(--secondary)] text-[var(--error)] border-[var(--error)]"
        : "bg-[var(--secondary)] text-[var(--warning)] border-[var(--warning)]";
      document.getElementById("regimeBanner").innerHTML = `
        <div class="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-2 text-xs">
          <div class="flex flex-wrap items-center gap-2">
            <span class="px-2.5 py-1 rounded-full font-bold border ${badgeCls}">${reg.regime_label_zh || u}</span>
            <span class="font-mono">VIX <b>${fmt(reg.vix ?? 18, 2)}</b></span>
            <span class="font-mono">10Y美債 <b>${fmt(reg.tnx_yield ?? 4.2, 2)}%</b></span>
            <span class="font-mono">SPY距MA200 <b>${(reg.spy_vs_ma200_pct ?? 0) >= 0 ? '+' : ''}${fmt(reg.spy_vs_ma200_pct ?? 0, 1)}%</b></span>
            <span class="font-mono">QQQ距MA50 <b>${(reg.qqq_vs_ma50_pct ?? 0) >= 0 ? '+' : ''}${fmt(reg.qqq_vs_ma50_pct ?? 0, 1)}%</b></span>
          </div>
          <div class="text-[var(--muted-foreground)] leading-relaxed">${reg.playbook_zh || ''}</div>
        </div>`;
    }

    function renderKPIs() {
      const pf = PORT_BT || {};
      const tp = TARGET_PORT || {};
      const allocs = tp.allocations || [];
      const t1Bull = OPTIONS.filter(o => o.tier === "TIER_1" && o.primary_payoff_type === "DEBIT_BULL");
      const t1Bear = OPTIONS.filter(o => o.tier === "TIER_1" && o.primary_payoff_type === "DEBIT_BEAR");
      const bestOpt = [...OPTIONS].filter(o => o.tier === "TIER_1").sort((a, b) => (b.primary_ev_1c ?? 0) - (a.primary_ev_1c ?? 0))[0] || OPTIONS[0];

      document.getElementById("mainHeading").textContent = `美股全天候槓鈴正偏度期權工作台 v5.2 (${DATA.run_date})`;

      const pRet = pf.portfolio_total_return_pct ?? 0;
      const bRet = pf.spy_total_return_pct ?? 0;
      const pAlpha = pf.annualized_alpha_pct ?? 0;

      document.getElementById("kpiStrip").innerHTML = `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>$8k 槓鈴2年 5相位平均 (vs SPY)</span><span class="font-mono ${pAlpha >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">Alpha ${pAlpha >= 0 ? '+' : ''}${fmt(pAlpha, 1)}%/年</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono tabular-nums ${pRet >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${pRet >= 0 ? '+' : ''}${fmt(pRet, 1)}%</span>
            <span class="text-xs font-mono text-[var(--muted-foreground)]">SPY ${bRet >= 0 ? '+' : ''}${fmt(bRet, 1)}%</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono">
            Beta ${fmt(pf.beta_to_spy ?? 0, 2)} · 均${pf.total_spreads_traded ?? 0}筆勝率 ${fmt(pf.spread_win_rate_pct ?? 0, 1)}% · 月勝率 ${fmt(pf.monthly_win_rate_pct ?? 0, 1)}%
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>今日 $8,000 槓鈴資金保護</span><span class="font-mono text-[var(--primary)]">保本底盤 ${fmt(tp.cash_reserve_pct ?? 83, 1)}%</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono tabular-nums">$${fmt(tp.invested_debit_usd ?? 0, 0)}</span>
            <span class="text-xs font-mono text-[var(--success)]">博最高 +$${fmt(tp.max_potential_profit_usd ?? 0, 0)}</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono">
            共 ${allocs.length} 張去重價差 · 最大封頂虧損即開倉成本（無盤中止蝕防掃損）
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>Tier 1 雙向買方信號 (&le;$240/張)</span><span class="font-mono">72 美股+ETF</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-xl font-bold font-mono text-[var(--success)]">${t1Bull.length} 買升</span>
            <span class="text-muted">/</span>
            <span class="text-xl font-bold font-mono text-[var(--error)]">${t1Bear.length} 買跌</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono truncate">
            買升: ${t1Bull.map(x => x.symbol).join("·") || "—"} | 買跌: ${t1Bear.slice(0, 4).map(x => x.symbol).join("·") || "—"}
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>全場最高正偏度淨 EV 首選</span><span class="px-1.5 py-0.5 rounded bg-[var(--secondary)] text-[var(--success)] font-semibold">賺&gt;蝕</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono">${bestOpt ? bestOpt.symbol : '—'}</span>
            <span class="text-xs font-mono text-[var(--success)]">${bestOpt ? `R:R ${fmt(bestOpt.primary_rr_ratio, 2)}x (+$${fmt(bestOpt.primary_ev_1c, 0)} EV)` : ''}</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono truncate">
            ${bestOpt ? `成本 $${fmt(bestOpt.primary_capital_1c, 0)} 博 +$${fmt(bestOpt.primary_credit_1c, 0)} · 差價 ${bestOpt.primary_spread_pct}%` : ''}
          </div>
        </div>`;
    }

    function setTab(id) {
      document.querySelectorAll(".tab-panel").forEach(el => el.classList.add("hidden"));
      document.getElementById("tab-" + id).classList.remove("hidden");
      document.querySelectorAll(".tab-btn").forEach(btn => {
        const active = btn.dataset.tab === id;
        btn.className = "tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors " +
          (active ? "bg-[var(--primary)] text-[var(--primary-foreground)]" : "text-[var(--muted-foreground)] hover:bg-[var(--secondary)]");
      });
      if (id === "overview") requestAnimationFrame(drawChart);
    }
    document.querySelectorAll(".tab-btn").forEach(b => b.addEventListener("click", () => setTab(b.dataset.tab)));

    // TAB 1: Barbell Basket & Metrics
    function renderBarbellTab() {
      const pf = PORT_BT || {};
      const tp = TARGET_PORT || {};
      const userCap = Math.max(1000, Number(document.getElementById("portCapInput").value) || 8000);
      const maxOptBudget = userCap * 0.25;
      const allocs = tp.allocations || [];

      // Dynamically fit spreads into user's 25% active budget!
      let runningDebit = 0;
      let runningMaxP = 0;
      let runningSl = 0;
      const fitted = [];
      allocs.forEach(a => {
        const unitDebit = a.debit_usd;
        if (runningDebit + unitDebit <= maxOptBudget + 25) {
          const mult = Math.max(1, Math.min(3, Math.floor((maxOptBudget / Math.max(3, allocs.length)) / unitDebit) || 1));
          const effQty = (runningDebit + unitDebit * mult <= maxOptBudget) ? mult : 1;
          runningDebit += unitDebit * effQty;
          runningMaxP += a.max_profit_usd * effQty;
          runningSl += a.gtc_sl_risk_usd * effQty;
          fitted.push({ ...a, effQty });
        }
      });

      const cashUsd = Math.max(0, userCap - runningDebit);
      const cashPct = (cashUsd / userCap) * 100;
      const optPct = (runningDebit / userCap) * 100;

      document.getElementById("targetPortSub").textContent =
        `總本金 $${fmt(userCap, 0)} → 保本現金 $${fmt(cashUsd, 0)} (${fmt(cashPct, 1)}%) ＋ 期權開倉總成本 $${fmt(runningDebit, 0)} (${fmt(optPct, 1)}%)，最高潛在淨利潤 +$${fmt(runningMaxP, 0)}`;

      document.getElementById("barbellSplitBox").innerHTML = `
        <div class="p-3 rounded-lg bg-[var(--background)] border border-[var(--border)] space-y-2">
          <div class="flex justify-between"><span>保本貨幣基金底盤 (~4.2%息)</span><span class="font-mono font-bold text-[var(--success)]">$${fmt(cashUsd, 0)} (${fmt(cashPct, 1)}%)</span></div>
          <div class="flex justify-between"><span>雙向買方期權封頂總投入</span><span class="font-mono font-bold text-[var(--primary)]">$${fmt(runningDebit, 0)} (${fmt(optPct, 1)}%)</span></div>
          <div class="flex justify-between"><span>軟性警戒參考 (-40%)</span><span class="font-mono text-[var(--warning)]">-$${fmt(runningSl, 0)} (-${fmt((runningSl / userCap) * 100, 1)}%)</span></div>
          <div class="flex justify-between border-t border-[var(--border)] pt-1.5"><span>全部達標最高總淨利潤</span><span class="font-mono font-bold text-[var(--success)]">+$${fmt(runningMaxP, 0)} (+${fmt((runningMaxP / userCap) * 100, 1)}%)</span></div>
          <div class="w-full h-2.5 rounded-full bg-[var(--secondary)] overflow-hidden flex mt-1">
            <div style="width:${cashPct}%;background:var(--success)"></div>
            <div style="width:${optPct}%;background:var(--primary)"></div>
          </div>
        </div>`;

      const tbody = document.getElementById("targetPortBody");
      tbody.innerHTML = "";
      fitted.forEach(a => {
        const isBull = a.payoff_type === "DEBIT_BULL";
        const dirBadge = isBull
          ? '<span class="px-2 py-0.5 rounded text-xs font-sans font-bold bg-[var(--secondary)] text-[var(--success)]">買升 CALL</span>'
          : '<span class="px-2 py-0.5 rounded text-xs font-sans font-bold bg-[var(--secondary)] text-[var(--error)]">買跌 PUT</span>';
        const tr = document.createElement("tr");
        tr.className = "hover:bg-[var(--secondary)] transition-colors";
        tr.innerHTML = `
          <td class="py-2.5 px-2">${dirBadge}<div class="font-bold mt-1">${a.symbol} <span class="font-normal text-[var(--muted-foreground)]">$${fmt(a.spot)}</span></div></td>
          <td class="py-2.5 px-2"><div class="font-semibold">BUY $${a.long_strike}${a.opt_type[0]} / SELL $${a.short_strike}${a.opt_type[0]}</div><div class="text-xs text-[var(--muted-foreground)]">到期 ${a.expiry} (${a.dte}D) · 單價 $${a.entry_debit_sh}</div></td>
          <td class="py-2.5 px-2 text-right font-bold">${a.effQty} 張</td>
          <td class="py-2.5 px-2 text-right">$${fmt(a.debit_usd * a.effQty, 0)}</td>
          <td class="py-2.5 px-2 text-right font-bold text-[var(--success)]">+$${fmt(a.max_profit_usd * a.effQty, 0)}<div class="text-xs font-normal">${fmt(a.reward_risk_ratio, 2)}x</div></td>
          <td class="py-2.5 px-2 text-right"><span class="text-[var(--success)]">$${a.gtc_tp_sh}</span> / <span class="text-[var(--error)]">$${a.gtc_sl_sh}</span></td>
          <td class="py-2.5 px-2 text-right">${a.roll_exit_date}</td>
          <td class="py-2.5 px-2 text-center"><button class="track-basket-btn px-2.5 py-1 rounded bg-[var(--primary)] text-[var(--primary-foreground)] font-sans font-semibold text-xs">+ 記倉</button></td>`;
        tr.querySelector(".track-basket-btn").addEventListener("click", (ev) => {
          ev.stopPropagation();
          addTrackedPosition({
            symbol: a.symbol,
            strategy: a.strategy,
            expiry: a.expiry,
            roll_exit_date: a.roll_exit_date,
            long_strike: a.long_strike,
            short_strike: a.short_strike,
            opt_type: a.opt_type,
            qty: a.effQty,
            entry_debit_sh: a.entry_debit_sh,
            gtc_tp_sh: a.gtc_tp_sh,
            gtc_sl_sh: a.gtc_sl_sh,
            entry_spot: a.spot
          });
        });
        tbody.appendChild(tr);
      });

      document.getElementById("portMetricsGrid").innerHTML = [
        { k: "5相位平均總回報", v: `${(pf.portfolio_total_return_pct ?? 0) >= 0 ? '+' : ''}${fmt(pf.portfolio_total_return_pct ?? 0, 1)}%`, s: `終值 $${fmt(pf.ending_equity ?? 0, 0)} (SPY $${fmt(pf.spy_ending_equity ?? 0, 0)})` },
        { k: "週一至五回報區間", v: `${fmt(pf.min_cohort_return_pct ?? 0, 1)}% ~ ${fmt(pf.max_cohort_return_pct ?? 0, 1)}%`, s: `中位數 ${fmt(pf.median_cohort_return_pct ?? 0, 1)}% (落差 ${fmt(pf.cohort_dispersion_pp ?? 0, 1)}pp)` },
        { k: "槓鈴夏普 / 回撤", v: `${fmt(pf.portfolio_sharpe ?? 0, 2)} / ${fmt(pf.portfolio_max_dd_pct ?? 0, 1)}%`, s: `SPY 夏普 ${fmt(pf.spy_sharpe ?? 0, 2)} / ${fmt(pf.spy_max_dd_pct ?? 0, 1)}%` },
        { k: "平均價差筆數", v: `${pf.total_spreads_traded ?? 0} 筆`, s: `勝率 ${fmt(pf.spread_win_rate_pct ?? 0, 1)}% · IR ${fmt(pf.information_ratio ?? 0, 2)}` },
        { k: "盈虧歸因 (利息/多/空)", v: `$${fmt(pf.avg_cash_interest_usd ?? 0, 0)} 息`, s: `Bull $${fmt(pf.avg_bull_pnl_usd ?? 0, 0)} / Bear $${fmt(pf.avg_bear_pnl_usd ?? 0, 0)}` },
        { k: "平均期權敞口", v: `${fmt(pf.avg_exposure_pct ?? 0, 1)}%`, s: `月勝率 ${fmt(pf.monthly_win_rate_pct ?? 0, 1)}% · 餘款保本收息` },
      ].map(m => `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3">
          <div class="text-xs text-[var(--muted-foreground)]">${m.k}</div>
          <div class="text-sm font-bold font-mono mt-1 text-[var(--primary)]">${m.v}</div>
          <div class="text-xs font-mono text-[var(--muted-foreground)] mt-0.5">${m.s}</div>
        </div>`).join("");

      const st = pf.stress_tests || {};
      const coh = pf.cohort_returns_pct || {};
      const stressEl = document.getElementById("stressTestPanel");
      if (stressEl) {
        stressEl.innerHTML = `
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h3 class="text-xs font-bold">v5.2 誠實壓力測試與 5 相位歸因（基準滑點 $${fmt(pf.baseline_slippage_sh ?? 0.04, 2)}/股・entry/mark 同 IV）</h3>
            <span class="text-xs font-mono text-[var(--muted-foreground)]">
              ${Object.entries(coh).map(([d, v]) => `${d}: ${v >= 0 ? '+' : ''}${fmt(v, 1)}%`).join(" · ")}
            </span>
          </div>
          <div class="grid grid-cols-2 sm:grid-cols-5 gap-2 text-xs font-mono">
            ${[
              ["極窄 ETF 滑點 $0.02", st.slip_002],
              ["基準現實滑點 $0.04", st.slip_004],
              ["個股保守滑點 $0.06", st.slip_006],
              ["闊差壓力滑點 $0.10", st.slip_010],
              ["只用收市價 $0.04", st.close_only_004],
            ].map(([lbl, obj]) => {
              const r = obj ? obj.return_pct : null;
              const col = r === null ? "" : (r >= 10 ? "text-[var(--success)]" : (r >= 0 ? "text-[var(--warning)]" : "text-[var(--error)]"));
              return `<div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
                <div class="font-sans text-[var(--muted-foreground)]">${lbl}</div>
                <div class="font-bold mt-0.5 ${col}">${r === null ? "—" : `${r >= 0 ? '+' : ''}${fmt(r, 1)}%`}</div>
                <div class="text-[11px] text-[var(--muted-foreground)]">${obj ? `Sh ${fmt(obj.sharpe, 2)} · 期權$${fmt(obj.options_pnl_usd, 0)}` : ""}</div>
              </div>`;
            }).join("")}
          </div>`;
      }
    }
    document.getElementById("portCapInput").addEventListener("input", renderBarbellTab);

    // TAB 2: Positive-Skew Bidirectional Options Studio
    let currentSimSpread = null;

    function tierBadge(t) {
      if (t === "TIER_1") return { txt: "T1 細倉首選", cls: "bg-[var(--secondary)] text-[var(--success)] border border-[var(--border)]" };
      if (t === "TIER_2") return { txt: "T2 正EV觀察", cls: "bg-[var(--secondary)] text-[var(--warning)] border border-[var(--border)]" };
      return { txt: "T3 風控封鎖", cls: "bg-[var(--secondary)] text-[var(--error)] border border-[var(--border)]" };
    }

    function initOptionsStudio() {
      if (!OPTIONS.length) return;
      const t1 = OPTIONS.filter(x => x.tier === "TIER_1");
      const bullCnt = OPTIONS.filter(x => x.primary_payoff_type === "DEBIT_BULL" && x.tier !== "TIER_3").length;
      const bearCnt = OPTIONS.filter(x => x.primary_payoff_type === "DEBIT_BEAR" && x.tier !== "TIER_3").length;
      const etfT1 = t1.filter(x => x.is_etf);

      document.getElementById("optKpiStrip").innerHTML = `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">Tier 1 細倉首選 (&le;$240/張)</div>
          <div class="mt-1.5 text-2xl font-bold font-mono text-[var(--success)]">${t1.length} 張精選</div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono truncate">${t1.map(x => x.symbol).join(" · ")}</div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">多空買方價差分佈 (T1+T2)</div>
          <div class="mt-1.5 text-xl font-bold font-mono"><span class="text-[var(--success)]">${bullCnt} Bull Call</span> / <span class="text-[var(--error)]">${bearCnt} Bear Put</span></div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)]">100% 最大利潤 &gt; 最大成本</div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">零財報地雷 ETF 首選</div>
          <div class="mt-1.5 text-2xl font-bold font-mono text-[var(--primary)]">${etfT1.length} 隻 T1 ETF</div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono truncate">${etfT1.map(x => `${x.symbol}(差價${x.primary_spread_pct}%)`).join(" · ") || "SPY · QQQ · IWM"}</div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">GTC 免捱夜止蝕保護</div>
          <div class="mt-1.5 text-xl font-bold font-mono text-[var(--success)]">只掛 GTC +65%</div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)]">定義風險不掛盤中止蝕（防假跌穿掃損）</div>
        </div>`;

      const sel = document.getElementById("optSymbolSelect");
      sel.innerHTML = "";
      OPTIONS.forEach(o => {
        const dirTxt = o.primary_payoff_type === "DEBIT_BEAR" ? "買跌PUT" : "買升CALL";
        sel.add(new Option(`${o.symbol} ($${o.spot}) · ${o.tier} · ${dirTxt} [成本$${fmt(o.primary_capital_1c,0)}→博+$${fmt(o.primary_credit_1c,0)}]`, o.symbol));
      });
      if (!OPTIONS.find(x => x.symbol === selectedOptSymbol)) selectedOptSymbol = OPTIONS[0].symbol;
      sel.value = selectedOptSymbol;
      sel.onchange = () => { selectedOptSymbol = sel.value; updateOptSim(); };
      document.getElementById("optModeSelect").onchange = updateOptSim;
      document.getElementById("optContracts").oninput = updateOptSim;
      document.getElementById("optTierFilter").onchange = renderOptTable;
      document.getElementById("optStratFilter").onchange = renderOptTable;
      document.getElementById("optAssetFilter").onchange = renderOptTable;

      updateOptSim();
      renderOptTable();
    }

    function updateOptSim() {
      const o = OPTIONS.find(x => x.symbol === selectedOptSymbol);
      if (!o) return;
      const mode = document.getElementById("optModeSelect").value;
      const qty = Number(document.getElementById("optContracts").value) || 1;
      document.getElementById("optContractsDisp").textContent = `${qty} 張`;
      document.getElementById("optExpBadge").textContent = `${o.expiry} (${o.dte}D)`;

      let sp = null;
      let stratName = o.rec_strategy;
      if (mode === "BCS" && o.bcs) { sp = o.bcs; stratName = "Bull Call Debit Spread"; }
      else if (mode === "BPS" && o.bps) { sp = o.bps; stratName = "Bear Put Debit Spread"; }
      else { sp = (o.primary_payoff_type === "DEBIT_BEAR" ? o.bps : o.bcs) || o.bcs || o.bps; }

      if (!sp) return;
      const isBull = sp.opt_type === "CALL";
      currentSimSpread = {
        symbol: o.symbol,
        strategy: stratName,
        expiry: o.expiry,
        roll_exit_date: sp.roll_exit_date,
        long_strike: sp.long_strike,
        short_strike: sp.short_strike,
        opt_type: sp.opt_type,
        qty,
        entry_debit_sh: sp.debit_per_share,
        gtc_tp_sh: sp.gtc_tp_per_share,
        gtc_sl_sh: sp.gtc_sl_per_share,
        entry_spot: o.spot
      };

      document.getElementById("optSimOutput").innerHTML = `
        <div class="font-mono space-y-1.5 pb-2 border-b border-[var(--border)]">
          <div class="flex items-center gap-1.5"><span class="px-1.5 py-0.5 rounded text-[11px] font-bold bg-[var(--secondary)] text-[var(--success)]">BUY</span><span>${qty}張 ${o.expiry} $${sp.long_strike} ${sp.opt_type}（主進攻腿）</span></div>
          <div class="flex items-center gap-1.5"><span class="px-1.5 py-0.5 rounded text-[11px] font-bold bg-[var(--secondary)] text-[var(--error)]">SELL</span><span>${qty}張 ${o.expiry} $${sp.short_strike} ${sp.opt_type}（降成本鎖翼寬 $${sp.width}）</span></div>
        </div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">開倉封頂總成本 (Max Loss)</span><span class="font-mono font-semibold">$${fmt(sp.max_risk_1c * qty, 0)} ($${sp.debit_per_share}/股)</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">到期最高淨利潤 (Max Profit)</span><span class="font-mono font-bold text-[var(--success)]">+$${fmt(sp.max_profit_1c * qty, 0)} (R:R ${fmt(sp.reward_risk_ratio, 2)}x)</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">GTC 波段止盈限價 (+65%)</span><span class="font-mono font-bold text-[var(--success)]">$${sp.gtc_tp_per_share}/股 (賺 +$${fmt(sp.managed_tp_1c * qty, 0)})</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">最大虧損封頂 (不設盤中止蝕)</span><span class="font-mono font-bold text-[var(--warning)]">-$${fmt(sp.max_risk_1c * qty, 0)} (軟性警示 $${sp.gtc_sl_per_share})</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">14DTE 換月日 / 打和價</span><span class="font-mono">${sp.roll_exit_date} / $${sp.breakeven}</span></div>
        <div class="flex justify-between border-t border-[var(--border)] pt-1.5"><span class="text-[var(--muted-foreground)]">混合EV (漂移中性 / 實證)</span><span class="font-mono font-bold ${sp.managed_ev_1c > 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${sp.managed_ev_1c >= 0 ? '+' : ''}$${fmt(sp.managed_ev_1c * qty, 0)} (${fmt((sp.rn_ev_1c ?? 0) * qty, 0)}/${fmt((sp.emp_ev_1c ?? 0) * qty, 0)})</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">雙重障礙勝率 (TP/SL/換月)</span><span class="font-mono">${fmt(sp.emp_touch_pop ?? 0, 1)}% (${sp.emp_tp_rate ?? 0}/${sp.emp_sl_rate ?? 0}/${sp.emp_roll_rate ?? 0}%)</span></div>`;
      document.getElementById("optSimReason").textContent = `${isBull ? '順勢買升' : '破位買跌'}：${o.rec_reason}`;
    }

    document.getElementById("simTrackBtn").addEventListener("click", () => {
      if (currentSimSpread) {
        addTrackedPosition(currentSimSpread);
        setTab("barbell");
      }
    });

    function renderOptTable() {
      const tf = document.getElementById("optTierFilter").value;
      const sf = document.getElementById("optStratFilter").value;
      const af = document.getElementById("optAssetFilter").value;
      const list = OPTIONS.filter(o => {
        if (tf !== "ALL" && o.tier !== tf) return false;
        if (sf !== "ALL" && !o.rec_strategy.includes(sf)) return false;
        if (af === "ETF" && !o.is_etf) return false;
        if (af === "STOCK" && o.is_etf) return false;
        return true;
      });
      const tbody = document.getElementById("optTableBody");
      tbody.innerHTML = "";
      list.forEach(o => {
        const tb = tierBadge(o.tier);
        const isBear = o.primary_payoff_type === "DEBIT_BEAR";
        const ev = o.primary_ev_1c ?? 0;
        const tr = document.createElement("tr");
        tr.className = "hover:bg-[var(--secondary)] cursor-pointer transition-colors";
        tr.innerHTML = `
          <td class="py-2 px-2"><span class="px-2 py-0.5 rounded-full text-xs font-sans font-semibold ${tb.cls}">${tb.txt}</span></td>
          <td class="py-2 px-2 font-bold">${o.symbol} ${o.is_etf ? '<span class="text-[10px] px-1 rounded bg-[var(--secondary)] text-[var(--primary)]">ETF</span>' : ''}<div class="text-xs font-normal text-[var(--muted-foreground)]">$${fmt(o.spot)} · P${fmt(o.alpha_percentile, 0)}</div></td>
          <td class="py-2 px-2 font-sans"><div class="font-semibold ${isBear ? 'text-[var(--error)]' : 'text-[var(--success)]'}">${o.rec_strategy}</div><div class="text-xs font-mono text-[var(--muted-foreground)]">${o.primary_legs}</div></td>
          <td class="py-2 px-2 text-right font-semibold">$${fmt(o.primary_capital_1c, 0)}</td>
          <td class="py-2 px-2 text-right font-bold text-[var(--success)]">+$${fmt(o.primary_credit_1c, 0)}</td>
          <td class="py-2 px-2 text-right font-bold text-[var(--primary)]">${fmt(o.primary_rr_ratio, 2)}x</td>
          <td class="py-2 px-2 text-right"><span class="text-[var(--success)]">$${o.primary_gtc_tp_sh}</span> / <span class="text-[var(--error)]">$${o.primary_gtc_sl_sh}</span></td>
          <td class="py-2 px-2 text-right font-bold ${ev > 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${ev >= 0 ? '+' : ''}$${fmt(ev, 1)}<div class="text-[11px] font-normal text-[var(--muted-foreground)]">${fmt(o.primary_rn_ev_1c ?? 0, 0)}/${fmt(o.primary_emp_ev_1c ?? 0, 0)}</div></td>
          <td class="py-2 px-2 text-right">${fmt(o.primary_emp_touch_pop ?? o.primary_pop, 1)}%<div class="text-xs text-[var(--muted-foreground)]">差價 ${o.primary_spread_pct}% · ${o.quote_source === 'live_nbbo' ? 'NBBO' : '舊價'}</div></td>
          <td class="py-2 px-2 text-center"><button class="row-track-btn px-2 py-1 rounded bg-[var(--secondary)] hover:bg-[var(--primary)] hover:text-white text-xs font-sans font-semibold">+記倉</button></td>`;
        tr.addEventListener("click", () => {
          selectedOptSymbol = o.symbol;
          document.getElementById("optSymbolSelect").value = o.symbol;
          document.getElementById("optModeSelect").value = "RECOMMENDED";
          updateOptSim();
        });
        tr.querySelector(".row-track-btn").addEventListener("click", (e) => {
          e.stopPropagation();
          addTrackedPosition({
            symbol: o.symbol,
            strategy: o.rec_strategy,
            expiry: o.expiry,
            roll_exit_date: o.roll_exit_date,
            long_strike: o.primary_long_strike,
            short_strike: o.primary_short_strike,
            opt_type: o.primary_opt_type,
            qty: 1,
            entry_debit_sh: o.primary_debit_sh,
            gtc_tp_sh: o.primary_gtc_tp_sh,
            gtc_sl_sh: o.primary_gtc_sl_sh,
            entry_spot: o.spot
          });
        });
        tbody.appendChild(tr);
      });
    }

    // TAB 3: Chart & Overview
    function initSelectors() {
      const sel = document.getElementById("symbolSelect");
      sel.innerHTML = "";
      ROWS.forEach(r => {
        sel.add(new Option(`${r.s} · ${r.n} [${r.act} · P${fmt(r.ap, 0)}]`, r.s));
      });
      sel.value = selectedSymbol;
      sel.onchange = () => { chartMode = "price"; selectStock(sel.value); setChartMode("price"); };
      renderPills();
    }

    function renderPills() {
      const bulls = ROWS.filter(r => r.act === "BULL_ALPHA").slice(0, 8);
      const bears = ROWS.filter(r => r.act === "BEAR_SHORT").slice(0, 8);
      const wrap = document.getElementById("symbolPills");
      wrap.innerHTML = "";
      [...bulls, ...bears].forEach(item => {
        const active = item.s === selectedSymbol && chartMode === "price";
        const am = actionMeta(item.act);
        const btn = document.createElement("button");
        btn.className = "px-2 py-1 text-xs font-mono rounded-lg border transition-colors inline-flex items-center gap-1.5 " +
          (active ? "bg-[var(--primary)] text-[var(--primary-foreground)] border-transparent font-bold" : "bg-[var(--background)] text-[var(--foreground)] border-[var(--border)] hover:bg-[var(--secondary)]");
        btn.innerHTML = `<span class="w-1.5 h-1.5 rounded-full" style="background:${active ? 'currentColor' : am.dot}"></span>${item.s}`;
        btn.addEventListener("click", () => { chartMode = "price"; selectStock(item.s); setChartMode("price"); });
        wrap.appendChild(btn);
      });
    }

    function selectStock(sym) {
      selectedSymbol = sym;
      hoverIdx = -1;
      document.getElementById("symbolSelect").value = sym;
      renderPills();
      updateOverviewPanel();
      drawChart();
    }

    function setChartMode(mode) {
      chartMode = mode;
      hoverIdx = -1;
      document.getElementById("chartTooltip").classList.add("hidden");
      document.getElementById("modePort").className = "px-2.5 py-1 rounded-md font-semibold " + (mode === "portfolio" ? "bg-[var(--primary)] text-[var(--primary-foreground)]" : "text-[var(--muted-foreground)]");
      document.getElementById("modePrice").className = "px-2.5 py-1 rounded-md font-semibold " + (mode === "price" ? "bg-[var(--primary)] text-[var(--primary-foreground)]" : "text-[var(--muted-foreground)]");
      document.getElementById("legendRow").innerHTML = mode === "portfolio"
        ? `<span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--success)"></span>v5 $8,000 槓鈴雙向價差淨值</span><span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-2)"></span>SPY 標普500 ($8,000起始)</span>`
        : `<span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-1)"></span>收市價</span><span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-2)"></span>MA50</span><span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-4)"></span>MA200</span>`;
      updateOverviewPanel();
      drawChart();
    }
    document.getElementById("modePort").addEventListener("click", () => setChartMode("portfolio"));
    document.getElementById("modePrice").addEventListener("click", () => setChartMode("price"));

    function updateOverviewPanel() {
      const r = ROWS.find(x => x.s === selectedSymbol) || ROWS[0];
      if (!r) return;
      const am = actionMeta(r.act);
      const pf = PORT_BT || {};

      if (chartMode === "portfolio" && pf.curve && pf.curve.length) {
        document.getElementById("chartTitle").textContent = "$8k 槓鈴 vs SPY";
        document.getElementById("chartName").textContent = `${pf.start_date} 至 ${pf.end_date}`;
        const badge = document.getElementById("chartBadge");
        badge.textContent = `終值 $${fmt(pf.ending_equity, 0)} (+${fmt(pf.portfolio_total_return_pct, 1)}%)`;
        badge.className = "px-2 py-0.5 text-xs font-semibold rounded-full bg-[var(--secondary)] text-[var(--success)]";
        document.getElementById("chartSector").textContent = `Beta ${fmt(pf.beta_to_spy, 2)} · Alpha +${fmt(pf.annualized_alpha_pct, 1)}%/年`;
        document.getElementById("chartMeta").textContent = `75%+ 保本現金底盤 · 平均 ${pf.total_spreads_traded ?? 0} 筆雙向價差勝率 ${fmt(pf.spread_win_rate_pct ?? 0, 1)}% · 月勝率 ${fmt(pf.monthly_win_rate_pct ?? 0, 1)}%`;
      } else {
        document.getElementById("chartTitle").textContent = r.s;
        document.getElementById("chartName").textContent = r.n;
        const badge = document.getElementById("chartBadge");
        badge.textContent = am.text;
        badge.className = "px-2 py-0.5 text-xs font-semibold rounded-full " + am.cls;
        document.getElementById("chartSector").textContent = r.sec;
        document.getElementById("chartMeta").textContent = `現價 $${fmt(r.c)} · MA50 $${fmt(r.m50)} (${r.p50 >= 0 ? '+' : ''}${fmt(r.p50)}%) · MA200 $${fmt(r.m200)}`;
      }

      document.getElementById("planSymbolTag").textContent = r.s;
      document.getElementById("fAlphaPct").textContent = `P${fmt(r.ap, 0)}`;
      document.getElementById("fRsRating").textContent = `${r.rs}`;
      document.getElementById("fMomZ").textContent = `${r.zm >= 0 ? '+' : ''}${fmt(r.zm, 2)}`;
      document.getElementById("fYzVol").textContent = `${fmt(r.yz, 1)}%`;

      const opt = OPTIONS.find(o => o.symbol === r.s);
      document.getElementById("stockOptQuickBox").innerHTML = opt
        ? `<div class="font-bold">${opt.rec_strategy} (${opt.tier})</div>
           <div class="font-mono text-[var(--muted-foreground)]">${opt.primary_legs}</div>
           <div class="flex justify-between"><span>成本 / 最高利潤:</span><span class="font-mono font-bold text-[var(--success)]">$${fmt(opt.primary_capital_1c,0)} → +$${fmt(opt.primary_credit_1c,0)} (${opt.primary_rr_ratio}x)</span></div>
           <div class="flex justify-between"><span>GTC 止盈 / 止蝕:</span><span class="font-mono">$${opt.primary_gtc_tp_sh} / $${opt.primary_gtc_sl_sh}</span></div>`
        : `<div class="text-[var(--muted-foreground)]">此標的目前未有符合 &le;$360 細倉預算且 R:R &ge;1.2x 之買方價差。</div>`;

      document.getElementById("diagBanner").innerHTML = `<span class="font-semibold">${r.s} 多空診斷：</span>${am.text}（Alpha P${fmt(r.ap,0)} · 殘差動能 Z=${fmt(r.zm,2)} · 下次財報 ${r.ed || 'ETF零財報地雷'}）`;
    }

    const canvas = document.getElementById("mainCanvas");
    const ctx = canvas.getContext("2d");

    function drawChart() {
      const wrap = document.getElementById("chartWrap");
      const rect = wrap.getBoundingClientRect();
      if (rect.width < 10 || rect.height < 10) return;
      const dpr = window.devicePixelRatio || 1;
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const W = rect.width, H = rect.height;
      const pad = { top: 18, right: 64, bottom: 26, left: 12 };
      const plotW = W - pad.left - pad.right, plotH = H - pad.top - pad.bottom;
      ctx.clearRect(0, 0, W, H);
      const s = getComputedStyle(document.documentElement);
      const cGet = (k, fb) => s.getPropertyValue(k).trim() || fb;

      if (chartMode === "portfolio" && PORT_BT && PORT_BT.curve && PORT_BT.curve.length) {
        const cv = PORT_BT.curve;
        const vals = [...cv.map(x => x.p), ...cv.map(x => x.spy)];
        let minV = Math.min(...vals) * 0.98, maxV = Math.max(...vals) * 1.02;
        const xFor = i => pad.left + (i / Math.max(1, cv.length - 1)) * plotW;
        const yFor = v => pad.top + ((maxV - v) / Math.max(1, maxV - minV)) * plotH;
        ctx.font = "11px ui-monospace, monospace";
        for (let g = 0; g <= 4; g++) {
          const val = minV + (g / 4) * (maxV - minV), y = yFor(val);
          ctx.strokeStyle = cGet("--border", "#374151"); ctx.globalAlpha = 0.4;
          ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
          ctx.globalAlpha = 1; ctx.fillStyle = cGet("--muted-foreground", "#9ca3af");
          ctx.fillText("$" + Math.round(val), W - pad.right + 6, y + 3);
        }
        const plot = (key, col, lw) => {
          ctx.save(); ctx.strokeStyle = col; ctx.lineWidth = lw; ctx.beginPath();
          cv.forEach((pt, i) => { const x = xFor(i), y = yFor(pt[key]); if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
          ctx.stroke(); ctx.restore();
        };
        plot("spy", cGet("--chart-2", "#f59e0b"), 1.8);
        plot("p", cGet("--success", "#10b981"), 2.6);
        return;
      }

      const ser = SERIES[selectedSymbol];
      if (!ser) return;
      const allV = [...ser.c, ...ser.m50, ...ser.m200].filter(v => v !== null);
      let minV = Math.min(...allV) * 0.98, maxV = Math.max(...allV) * 1.02;
      const xFor = i => pad.left + (i / Math.max(1, ser.d.length - 1)) * plotW;
      const yFor = v => pad.top + ((maxV - v) / Math.max(0.1, maxV - minV)) * plotH;
      ctx.font = "11px ui-monospace, monospace";
      for (let g = 0; g <= 4; g++) {
        const val = minV + (g / 4) * (maxV - minV), y = yFor(val);
        ctx.strokeStyle = cGet("--border", "#374151"); ctx.globalAlpha = 0.4;
        ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
        ctx.globalAlpha = 1; ctx.fillStyle = cGet("--muted-foreground", "#9ca3af");
        ctx.fillText(val.toFixed(1), W - pad.right + 6, y + 3);
      }
      const plotArr = (arr, col, lw) => {
        ctx.save(); ctx.strokeStyle = col; ctx.lineWidth = lw; ctx.beginPath();
        let st = false;
        arr.forEach((v, i) => { if (v === null) return; const x = xFor(i), y = yFor(v); if (!st) { ctx.moveTo(x, y); st = true; } else ctx.lineTo(x, y); });
        ctx.stroke(); ctx.restore();
      };
      plotArr(ser.m200, cGet("--chart-4", "#06b6d4"), 1.5);
      plotArr(ser.m50, cGet("--chart-2", "#f59e0b"), 1.8);
      plotArr(ser.c, cGet("--chart-1", "#3b82f6"), 2.4);
    }
    new ResizeObserver(drawChart).observe(document.getElementById("chartWrap"));

    // TAB 4: 72-Asset Bidirectional Screener
    function renderTable() {
      const q = document.getElementById("searchInput").value.trim().toLowerCase();
      const at = document.getElementById("assetTypeFilter").value;
      const st = document.getElementById("statusFilter").value;

      let list = ROWS.filter(r => {
        if (at === "ETF" && !r.etf) return false;
        if (at === "STOCK" && r.etf) return false;
        if (st !== "ALL" && r.act !== st) return false;
        if (q && !(r.s.toLowerCase().includes(q) || r.n.toLowerCase().includes(q) || r.sec.toLowerCase().includes(q))) return false;
        return true;
      });
      list.sort((a, b) => {
        const av = a[sortKey] ?? -999999, bv = b[sortKey] ?? -999999;
        if (typeof av === "string") return sortAsc ? av.localeCompare(bv) : bv.localeCompare(av);
        return sortAsc ? av - bv : bv - av;
      });
      document.getElementById("tableCount").textContent = `顯示 ${list.length} / ${ROWS.length} 隻美股與 ETF`;
      const tbody = document.getElementById("screenerBody");
      tbody.innerHTML = "";
      list.forEach(r => {
        const am = actionMeta(r.act);
        const tr = document.createElement("tr");
        tr.className = "hover:bg-[var(--secondary)] cursor-pointer transition-colors";
        tr.innerHTML = `
          <td class="py-2 px-2 font-bold">${r.s} ${r.etf ? '<span class="text-[10px] px-1 rounded bg-[var(--secondary)] text-[var(--primary)]">ETF</span>' : ''}<div class="text-xs font-sans font-normal text-[var(--muted-foreground)]">${r.n} · ${r.sec}</div></td>
          <td class="py-2 px-2"><span class="px-2 py-0.5 rounded-full text-xs font-sans font-semibold ${am.cls}">${am.text}</span></td>
          <td class="py-2 px-2 text-right font-semibold">$${fmt(r.c)}</td>
          <td class="py-2 px-2 text-right font-bold ${r.ap >= 70 ? 'text-[var(--success)]' : r.ap <= 30 ? 'text-[var(--error)]' : ''}">P${fmt(r.ap, 0)}</td>
          <td class="py-2 px-2 text-right ${r.zm >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${r.zm >= 0 ? '+' : ''}${fmt(r.zm, 2)}</td>
          <td class="py-2 px-2 text-right">${r.etf ? 'ETF中性' : (r.zq >= 0 ? '+' : '') + fmt(r.zq, 2)}</td>
          <td class="py-2 px-2 text-right">${r.rs}</td>
          <td class="py-2 px-2 text-right ${r.p50 >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${r.p50 >= 0 ? '+' : ''}${fmt(r.p50)}%</td>
          <td class="py-2 px-2 text-right">${fmt(r.yz, 1)}%</td>
          <td class="py-2 px-2 text-right">${fmt(r.rsi, 1)}</td>
          <td class="py-2 px-2 font-sans text-xs text-[var(--muted-foreground)]">${r.etf ? '<span class="text-[var(--success)]">全年零財報</span>' : (r.ed || '待定')}</td>`;
        tr.addEventListener("click", () => { chartMode = "price"; selectStock(r.s); setTab("overview"); setChartMode("price"); });
        tbody.appendChild(tr);
      });
    }
    ["searchInput", "assetTypeFilter", "statusFilter"].forEach(id => {
      document.getElementById(id).addEventListener("input", renderTable);
      document.getElementById(id).addEventListener("change", renderTable);
    });
    document.querySelectorAll("th[data-sort]").forEach(th => {
      th.addEventListener("click", () => {
        const k = th.dataset.sort;
        if (sortKey === k) sortAsc = !sortAsc; else { sortKey = k; sortAsc = false; }
        renderTable();
      });
    });

    // TAB 5: Catalysts
    function renderCatalysts() {
      const grid = document.getElementById("catalystGrid");
      grid.innerHTML = "";
      (CATALYSTS || []).forEach(c => {
        const row = ROWS.find(x => x.s === c.symbol);
        const am = row ? actionMeta(row.act) : { text: "宏觀政權", cls: "bg-[var(--secondary)] text-[var(--primary)]" };
        const card = document.createElement("div");
        card.className = "bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-2.5";
        card.innerHTML = `
          <div class="flex items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="text-base font-bold font-mono">${c.symbol}</span>
              <span class="text-xs text-[var(--muted-foreground)]">${row ? row.n : ''}</span>
              <span class="px-2 py-0.5 text-xs font-semibold rounded-full ${am.cls}">${am.text}</span>
            </div>
            <span class="text-xs font-mono text-[var(--muted-foreground)]">${c.earnings_date ? '財報 ' + c.earnings_date : (c.dividend_amount || '')}</span>
          </div>
          <p class="text-xs font-semibold leading-relaxed">${c.summary || ''}</p>
          <ul class="space-y-1 text-xs text-[var(--muted-foreground)] list-disc pl-4">
            ${(c.major_news || []).map(n => `<li>${n}</li>`).join("")}
          </ul>`;
        grid.appendChild(card);
      });
    }

    function bootAll() {
      renderRegimeBanner();
      renderKPIs();
      renderPositionTracker();
      renderBarbellTab();
      initOptionsStudio();
      initSelectors();
      renderTable();
      renderCatalysts();
      setChartMode(chartMode);
    }

    bootAll();
    setTab("barbell");
  </script>
</body>
</html>
"""


DESKTOP_DATA_INIT = """    const DATA = __DASHBOARD_JSON__;
    const ROWS = DATA.rows || [];
    const SERIES = DATA.series || {};
    const EQUITY = DATA.equity || {};
    const TRADES = DATA.trades || {};
    const CATALYSTS = DATA.catalysts || [];
    const OPTIONS = DATA.options || [];
    const REGIME = DATA.macro_regime || {};
    const PORT_BT = DATA.portfolio_bt || {};
    const TARGET_PORT = DATA.target_portfolio || {};"""


MOBILE_DATA_INIT = """    let DATA = window.QuantBridge
      ? JSON.parse(window.QuantBridge.getDashboardJson())
      : { run_date: "offline", rows: [], series: {}, equity: {}, trades: {}, catalysts: [], options: [], macro_regime: {}, portfolio_bt: {}, target_portfolio: {} };
    let ROWS = DATA.rows || [];
    let SERIES = DATA.series || {};
    let EQUITY = DATA.equity || {};
    let TRADES = DATA.trades || {};
    let CATALYSTS = DATA.catalysts || [];
    let OPTIONS = DATA.options || [];
    let REGIME = DATA.macro_regime || {};
    let PORT_BT = DATA.portfolio_bt || {};
    let TARGET_PORT = DATA.target_portfolio || {};

    window.reloadFromBridge = function() {
      if (!window.QuantBridge) return;
      DATA = JSON.parse(window.QuantBridge.getDashboardJson());
      ROWS = DATA.rows || [];
      SERIES = DATA.series || {};
      EQUITY = DATA.equity || {};
      TRADES = DATA.trades || {};
      CATALYSTS = DATA.catalysts || [];
      OPTIONS = DATA.options || [];
      REGIME = DATA.macro_regime || {};
      PORT_BT = DATA.portfolio_bt || {};
      TARGET_PORT = DATA.target_portfolio || {};
      selectedSymbol = (ROWS[0] || { s: "SPY" }).s;
      selectedOptSymbol = (OPTIONS[0] || { symbol: "QQQ" }).symbol;
      chartMode = (PORT_BT && PORT_BT.curve && PORT_BT.curve.length) ? "portfolio" : "price";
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
    equity = {}
    trades = {}
    series = {}

    for _, r in sc.iterrows():
        s = str(r["symbol"])
        b = bt_map.get(s, {})
        det = b.get("details", {})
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
        "equity": equity,
        "trades": trades,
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

    desktop_init = DESKTOP_DATA_INIT.replace("__DASHBOARD_JSON__", json_str)
    desktop_html = (
        HTML_TEMPLATE.replace("__RUN_DATE__", date_str)
        .replace("__TAILWIND_SRC__", "https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js")
        .replace("__EXTRA_HEAD__", "")
        .replace("__DATA_INIT_BLOCK__", desktop_init)
    )
    html_path = reports_dir / f"dashboard_{date_str}.html"
    atomic_write_text(html_path, desktop_html, encoding="utf-8")
    atomic_write_text(reports_dir / "dashboard_latest.html", desktop_html, encoding="utf-8")

    android_assets = Path(settings["_project_root"]) / "android-app" / "app" / "src" / "main" / "assets"
    if android_assets.exists():
        mobile_html = (
            HTML_TEMPLATE.replace("__RUN_DATE__", "Live Sync")
            .replace("__TAILWIND_SRC__", "tailwindcss.min.js")
            .replace("__EXTRA_HEAD__", MOBILE_DARK_STYLE)
            .replace("__DATA_INIT_BLOCK__", MOBILE_DATA_INIT)
        )
        atomic_write_text(android_assets / "mobile_dashboard.html", mobile_html, encoding="utf-8")
        atomic_write_text(android_assets / "seed_dashboard_data.json", json_str, encoding="utf-8")

    return html_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Build v5 US Barbell Asymmetric Debit Spread HTML/JSON dashboard.")
    parser.add_argument("--config", default=None)
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    out = export_dashboard(settings, run_date=args.date)
    print(f"Generated v5 Barbell HTML dashboard: {out} ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
