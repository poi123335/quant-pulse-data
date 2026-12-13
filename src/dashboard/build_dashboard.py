"""Institutional Quant & Vol Desk Workstation Dashboard Generator (v4):
Builds self-contained interactive HTML dashboards (`reports/dashboard_YYYY-MM-DD.html`,
`reports/dashboard_latest.html`), live JSON payloads (`reports/dashboard_data_latest.json`),
and automatically keeps the Android WebView asset (`android-app/app/src/main/assets/mobile_dashboard.html`)
in lockstep from a single unified template.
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

LOG = get_logger("dashboard.v4_builder")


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
  <title>機構級系統化量化與期權投研工作台 v4｜__RUN_DATE__</title>
  <script src="__TAILWIND_SRC__"></script>
__EXTRA_HEAD__
</head>
<body class="bg-[var(--background)] text-[var(--foreground)] antialiased m-0 p-0">
  <div class="max-w-7xl mx-auto px-4 sm:px-6 py-5 space-y-4 min-w-0">

    <!-- Header -->
    <header class="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 pb-3.5 border-b border-[var(--border)]">
      <div class="min-w-0">
        <div class="flex flex-wrap items-center gap-2">
          <h1 id="mainHeading" class="text-xl sm:text-2xl font-bold tracking-tight">機構級系統化量化與期權工作台 v4</h1>
          <span id="versionBadge" class="px-2.5 py-0.5 text-xs font-semibold rounded-full bg-[var(--secondary)] text-[var(--primary)] border border-[var(--border)]">
            __RUN_DATE__ · Cross-Sectional Alpha &amp; Vol Desk
          </span>
        </div>
        <p id="subHeading" class="text-xs text-[var(--muted-foreground)] mt-1">
          宏觀波動率政權 · 剝離Beta殘差動能 (12-1M) · QARP盈利質量 · 逆波動率風險平價組合 (板塊上限25%) · 全60美股扣滑價肥尾期權
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2 text-xs">
        <span class="px-2.5 py-1 rounded-md bg-[var(--card)] border border-[var(--border)] text-[var(--muted-foreground)]">
          零前視偏差 Walk-Forward 驗證
        </span>
        <span class="px-2.5 py-1 rounded-md bg-[var(--card)] border border-[var(--border)] text-[var(--muted-foreground)]">
          5日財報禁入 · +16%追高禁令
        </span>
      </div>
    </header>

    <!-- Macro & Volatility Regime Banner -->
    <section id="regimeBanner" class="rounded-xl border border-[var(--border)] bg-[var(--card)] p-3.5"></section>

    <!-- KPI Strip -->
    <section id="kpiStrip" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5"></section>

    <!-- Tabs -->
    <nav class="flex items-center gap-1.5 border-b border-[var(--border)] overflow-x-auto whitespace-nowrap pb-2" id="tabBar">
      <button data-tab="overview" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        組合Alpha曲線 / 個股技術與風控
      </button>
      <button data-tab="portfolio" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        風險平價目標持倉與2年組合歸因
      </button>
      <button data-tab="screener" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        橫截面四因子選股總表 (70股)
      </button>
      <button data-tab="options" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        機構期權 Vol Desk v4 (全60美股)
      </button>
      <button data-tab="catalysts" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        自動財報除淨與事件風控雷達
      </button>
    </nav>

    <!-- TAB 1: Overview & Triple-Mode Canvas Chart -->
    <section id="tab-overview" class="tab-panel space-y-4">
      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-3.5 space-y-2.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="text-xs font-semibold text-[var(--muted-foreground)]">機構 Alpha 核心入選股（綠點=Top Alpha多頭 · 黃點=拉回觀察 · 紅點=迴避）：</span>
            <select id="symbolSelect" class="px-2.5 py-1 text-xs font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]"></select>
          </div>
          <div id="symbolPills" class="flex flex-wrap gap-1.5"></div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3.5 space-y-2">
          <div class="flex items-center justify-between text-xs">
            <span class="font-semibold">板塊 Alpha 強度分佈</span>
            <span class="text-[var(--muted-foreground)]">入選 / 總數</span>
          </div>
          <div id="sectorBreadth" class="space-y-1.5 text-xs"></div>
        </div>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 min-w-0">
          <div class="flex flex-wrap items-start justify-between gap-2 mb-3">
            <div>
              <div class="flex flex-wrap items-center gap-2">
                <h2 id="chartTitle" class="text-lg font-bold font-mono">PORTFOLIO</h2>
                <span id="chartName" class="text-xs text-[var(--muted-foreground)]"></span>
                <span id="chartBadge" class="px-2 py-0.5 text-xs font-semibold rounded-full"></span>
                <span id="chartSector" class="px-2 py-0.5 text-xs rounded-full bg-[var(--background)] border border-[var(--border)] text-[var(--muted-foreground)]"></span>
              </div>
              <div id="chartMeta" class="text-xs text-[var(--muted-foreground)] mt-1 font-mono tabular-nums"></div>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <div class="inline-flex rounded-lg border border-[var(--border)] bg-[var(--background)] p-0.5 text-xs">
                <button id="modePort" class="px-2.5 py-1 rounded-md font-semibold">組合vs標普500</button>
                <button id="modePrice" class="px-2.5 py-1 rounded-md font-semibold">個股均線</button>
                <button id="modeEquity" class="px-2.5 py-1 rounded-md font-semibold">單股2年回測</button>
              </div>
              <label id="levelsToggleWrap" class="inline-flex items-center gap-1.5 text-xs text-[var(--muted-foreground)] cursor-pointer select-none">
                <input id="toggleLevels" type="checkbox" checked class="accent-[var(--primary)]" />
                風控價位
              </label>
            </div>
          </div>

          <div id="legendRow" class="flex flex-wrap items-center gap-3 text-xs text-[var(--muted-foreground)] mb-2"></div>

          <div id="chartWrap" class="relative w-full h-80 sm:h-96">
            <canvas id="mainCanvas" class="w-full h-full block"></canvas>
            <div id="chartTooltip" class="hidden pointer-events-none absolute top-2 left-2 bg-[var(--background)] border border-[var(--border)] rounded-lg px-3 py-2 text-xs font-mono tabular-nums shadow-lg z-10"></div>
          </div>

          <div id="diagBanner" class="mt-3 text-xs px-3 py-2 rounded-lg border border-[var(--border)] bg-[var(--background)]"></div>
        </div>

        <!-- Single-Stock Factor Breakdown & ATR Risk-Parity Sizing -->
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3.5 min-w-0">
          <div class="flex items-center justify-between border-b border-[var(--border)] pb-2.5">
            <h3 class="text-sm font-bold">四因子剖面與 Chandelier 倉位計算</h3>
            <span id="planSymbolTag" class="text-xs font-mono px-2 py-0.5 rounded bg-[var(--secondary)] text-[var(--secondary-foreground)]">JNJ</span>
          </div>

          <div class="grid grid-cols-4 gap-1.5 text-center font-mono tabular-nums text-xs">
            <div class="p-2 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">Alpha分位</div>
              <div id="fAlphaPct" class="font-bold mt-0.5 text-[var(--success)]">—</div>
            </div>
            <div class="p-2 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">殘差動能Z</div>
              <div id="fMomZ" class="font-bold mt-0.5">—</div>
            </div>
            <div class="p-2 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">盈利質量Z</div>
              <div id="fQualZ" class="font-bold mt-0.5">—</div>
            </div>
            <div class="p-2 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">YZ波幅</div>
              <div id="fYzVol" class="font-bold mt-0.5">—</div>
            </div>
          </div>

          <div class="grid grid-cols-3 gap-2 text-center">
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="text-xs text-[var(--muted-foreground)]">參考進場</div>
              <div id="lvlEntry" class="text-sm font-bold font-mono tabular-nums mt-0.5">—</div>
            </div>
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="text-xs text-[var(--muted-foreground)]">2.5R 目標</div>
              <div id="lvlTarget" class="text-sm font-bold font-mono tabular-nums text-[var(--success)] mt-0.5">—</div>
            </div>
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="text-xs text-[var(--muted-foreground)]">Chandelier止蝕</div>
              <div id="lvlStop" class="text-sm font-bold font-mono tabular-nums text-[var(--error)] mt-0.5">—</div>
            </div>
          </div>

          <div class="space-y-2">
            <div>
              <div class="flex justify-between text-xs mb-1">
                <label for="capitalInput" class="text-[var(--muted-foreground)]">組合總資金 (USD 等值)</label>
                <span id="capitalDisplay" class="font-mono tabular-nums font-semibold">100,000</span>
              </div>
              <input id="capitalInput" type="number" min="10000" step="10000" value="100000"
                class="w-full px-3 py-1.5 text-xs font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]" />
            </div>
            <div>
              <div class="flex justify-between text-xs mb-1">
                <label for="riskSlider" class="text-[var(--muted-foreground)]">單筆最大風險預算 (%)</label>
                <span id="riskDisplay" class="font-mono tabular-nums font-semibold text-[var(--primary)]">1.00%</span>
              </div>
              <input id="riskSlider" type="range" min="0.5" max="2.5" step="0.25" value="1.0" class="w-full accent-[var(--primary)]" />
            </div>
          </div>

          <div class="rounded-lg bg-[var(--background)] border border-[var(--border)] p-3 space-y-1.5 text-xs">
            <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">風控上限買入股數 (單股&le;12%)</span><span id="calcShares" class="font-mono font-bold tabular-nums">—</span></div>
            <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">所需倉位金額（佔總資金）</span><span id="calcPosVal" class="font-mono tabular-nums">—</span></div>
            <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">觸及止蝕最大虧損</span><span id="calcMaxLoss" class="font-mono tabular-nums text-[var(--error)]">—</span></div>
            <div class="flex justify-between border-t border-[var(--border)] pt-1.5"><span class="text-[var(--muted-foreground)]">單股2年診斷夏普 / 獲利因子</span><span id="calc2YPerf" class="font-mono font-bold tabular-nums">—</span></div>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 2: Live Risk-Parity Target Portfolio & 2-Year Walk-Forward Portfolio Attribution -->
    <section id="tab-portfolio" class="tab-panel hidden space-y-4">
      <div id="portMetricsGrid" class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3"></div>

      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 class="text-sm font-bold">今日機構風險平價目標組合（Inverse-Vol + 相關性去重 + 板塊&le;25%上限）</h3>
              <p id="targetPortSub" class="text-xs text-[var(--muted-foreground)] mt-0.5"></p>
            </div>
            <div class="flex items-center gap-2 text-xs">
              <span class="text-[var(--muted-foreground)]">總本金 (USD):</span>
              <input id="portCapInput" type="number" min="10000" step="10000" value="100000"
                class="w-28 px-2.5 py-1 font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]" />
            </div>
          </div>
          <div class="overflow-x-auto">
            <table class="w-full text-xs text-left border-collapse min-w-[680px]">
              <thead>
                <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
                  <th class="py-2 px-2">代號 / 名稱</th>
                  <th class="py-2 px-2">板塊</th>
                  <th class="py-2 px-2 text-right">Alpha分位</th>
                  <th class="py-2 px-2 text-right">YZ波幅</th>
                  <th class="py-2 px-2 text-right">目標權重</th>
                  <th class="py-2 px-2 text-right">配置金額(USD)</th>
                  <th class="py-2 px-2 text-right">建議股數</th>
                  <th class="py-2 px-2 text-right">Chandelier止蝕</th>
                </tr>
              </thead>
              <tbody id="targetPortBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
            </table>
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
          <h3 class="text-sm font-bold">板塊權重風控檢查（硬上限 25.0%）</h3>
          <div id="sectorCapBars" class="space-y-2.5 text-xs"></div>
          <div class="border-t border-[var(--border)] pt-3 space-y-1.5 text-xs text-[var(--muted-foreground)]">
            <div class="font-semibold text-[var(--foreground)]">機構組合建構規則：</div>
            <div>1. 60日回報相關係數 &gt; 0.78 自動去重（保留高 Alpha 標的）</div>
            <div>2. 權重按 1 / Yang-Zhang 波幅分配，高波股自動降倉</div>
            <div>3. 單一板塊上限 25%、單一個股上限 12%，剩餘資金配置國債現金緩衝</div>
          </div>
        </div>
      </div>

      <!-- Single-Stock Diagnostic Trade Log -->
      <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 id="btLogTitle" class="text-sm font-bold">個股 Chandelier 策略歷史逐筆交易明細</h3>
            <p id="btLogSub" class="text-xs text-[var(--muted-foreground)] mt-0.5"></p>
          </div>
          <select id="btSymbolSelect" class="px-2.5 py-1.5 text-xs font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]"></select>
        </div>
        <div class="overflow-x-auto">
          <table class="w-full text-xs text-left border-collapse min-w-[680px]">
            <thead>
              <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
                <th class="py-2 px-2">#</th>
                <th class="py-2 px-2">進場日期</th>
                <th class="py-2 px-2">出場日期</th>
                <th class="py-2 px-2 text-right">進場價</th>
                <th class="py-2 px-2 text-right">出場價</th>
                <th class="py-2 px-2 text-right">單筆報酬</th>
                <th class="py-2 px-2 text-right">損益</th>
                <th class="py-2 px-2 text-right">持倉日</th>
                <th class="py-2 px-2">出場原因</th>
              </tr>
            </thead>
            <tbody id="btTradeBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 3: Full 70-Stock Cross-Sectional Factor Screener -->
    <section id="tab-screener" class="tab-panel hidden space-y-4">
      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3.5 space-y-2">
          <div class="flex items-center justify-between text-xs">
            <span class="font-bold">Top Quartile 橫截面殘差 Alpha 領漲榜</span>
            <span class="text-[var(--muted-foreground)] font-mono">ResMom·QARP·Pullback·Vol</span>
          </div>
          <div id="mfLeadersStrip" class="flex flex-wrap gap-1.5"></div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3.5 space-y-2">
          <div class="flex items-center justify-between text-xs">
            <span class="font-bold">上升結構超賣均值回歸雷達（附2年10日反彈勝率驗證）</span>
            <span class="text-[var(--muted-foreground)] font-mono">Close&gt;MA200 + RSI&lt;38</span>
          </div>
          <div id="dipRadarStrip" class="flex flex-wrap gap-1.5"></div>
        </div>
      </div>

      <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2.5">
          <div class="flex flex-wrap items-center gap-2">
            <input id="searchInput" type="text" placeholder="搜尋代號、名稱或板塊..."
              class="px-3 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)] w-48" />
            <select id="marketFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
              <option value="ALL">全部市場 (70)</option>
              <option value="US">美股 (60)</option>
              <option value="HK">港股 (10)</option>
            </select>
            <select id="priceFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
              <option value="ALL">全部股價</option>
              <option value="US_LT100">美股 $100 以下</option>
              <option value="GE100">$100 以上龍頭</option>
            </select>
            <select id="sectorFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
              <option value="ALL">全部板塊</option>
            </select>
            <select id="statusFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
              <option value="ALL">全部評級</option>
              <option value="PASS">機構核心多頭 (ALPHA_LONG)</option>
              <option value="NEARMISS">拉回觀察 (WATCH_PULLBACK)</option>
              <option value="DIP">超賣反彈雷達</option>
              <option value="FAIL">低配 / 風控剔除</option>
            </select>
          </div>
          <span id="tableCount" class="text-xs text-[var(--muted-foreground)]"></span>
        </div>

        <div class="overflow-x-auto">
          <table class="w-full text-xs text-left border-collapse min-w-[1060px]">
            <thead>
              <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
                <th class="py-2.5 px-2 cursor-pointer hover:text-[var(--foreground)]" data-sort="s">代號 / 板塊</th>
                <th class="py-2.5 px-2">評級</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="c">現價</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="ap">Alpha分位</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="zm">殘差動能Z</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="zq">盈利質量Z</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="rs">RS強度</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="p50">距MA50</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="yz">YZ波幅</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="rsi">RSI / 歷史反彈勝率</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="sh">單股夏普</th>
                <th class="py-2.5 px-2">風控診斷 / 剔除原因</th>
              </tr>
            </thead>
            <tbody id="screenerBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 4: Institutional Vol Desk v4 (All 60 US Equities) -->
    <section id="tab-options" class="tab-panel hidden space-y-4">
      <div id="optKpiStrip" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5"></div>

      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3.5">
          <div class="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <h3 class="text-sm font-bold">機構期權落盤模擬器（已扣滑價與佣金）</h3>
            <span id="optExpBadge" class="text-xs font-mono px-2 py-0.5 rounded bg-[var(--secondary)]">—</span>
          </div>

          <div class="space-y-2.5 text-xs">
            <div>
              <label class="text-[var(--muted-foreground)] block mb-1">選擇美股期權標的（全 60 美股流動性過濾）</label>
              <select id="optSymbolSelect" class="w-full px-2.5 py-1.5 font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]"></select>
            </div>
            <div>
              <label class="text-[var(--muted-foreground)] block mb-1">策略結構模式</label>
              <select id="optModeSelect" class="w-full px-2.5 py-1.5 rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="RECOMMENDED">Vol Desk 推薦（VRP×Skew×肥尾淨EV最優）</option>
                <option value="BCS">Bull Call Debit Spread (低IV買方・賺多過蝕)</option>
                <option value="PCS">Bull Put Credit Spread (高VRP賣方控險價差)</option>
                <option value="IC">Iron Condor (高VRP震盪收Theta・POP&ge;52%)</option>
                <option value="CSP">Cash-Secured Put (支撐折讓接貨 Wheel)</option>
                <option value="CC">Covered Call (持股備兌收租)</option>
              </select>
            </div>
            <div>
              <div class="flex justify-between mb-1">
                <label for="optContracts" class="text-[var(--muted-foreground)]">合約張數 (1張 = 100股)</label>
                <span id="optContractsDisp" class="font-mono font-bold text-[var(--primary)]">1 張</span>
              </div>
              <input id="optContracts" type="range" min="1" max="10" step="1" value="1" class="w-full accent-[var(--primary)]" />
            </div>
          </div>

          <div id="optSimOutput" class="rounded-lg bg-[var(--background)] border border-[var(--border)] p-3 space-y-1.5 text-xs"></div>
          <p id="optSimReason" class="text-xs text-[var(--muted-foreground)] leading-relaxed"></p>
        </div>

        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3 min-w-0">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <select id="optTierFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="ALL">全部分層</option>
                <option value="TIER_1">Tier 1 機構首選 (扣滑價高淨EV)</option>
                <option value="TIER_2">Tier 2 次選正EV觀察</option>
                <option value="TIER_3">Tier 3 負EV / 跨業績封鎖</option>
              </select>
              <select id="optStratFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="ALL">全部策略</option>
                <option value="Bull Call">Bull Call Debit (買方正偏度)</option>
                <option value="Bull Put">Bull Put Credit (牛市貸方價差)</option>
                <option value="Iron Condor">Iron Condor (控險鐵鷹)</option>
                <option value="Cash-Secured">Cash-Secured Put (Wheel接貨)</option>
              </select>
            </div>
            <span class="text-xs text-[var(--muted-foreground)]">點擊任意行載入左側落盤模擬器</span>
          </div>

          <div class="overflow-x-auto">
            <table class="w-full text-xs text-left border-collapse min-w-[840px]">
              <thead>
                <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
                  <th class="py-2 px-2">分層</th>
                  <th class="py-2 px-2">代號 / Alpha</th>
                  <th class="py-2 px-2">策略與實盤執行腿</th>
                  <th class="py-2 px-2 text-right">IV / YZ (VRP)</th>
                  <th class="py-2 px-2 text-right">買賣差價</th>
                  <th class="py-2 px-2 text-right">最大利潤</th>
                  <th class="py-2 px-2 text-right">最大風險</th>
                  <th class="py-2 px-2 text-right">扣滑價淨EV</th>
                  <th class="py-2 px-2 text-right">肥尾/BS勝率</th>
                  <th class="py-2 px-2 text-center">財報安全</th>
                </tr>
              </thead>
              <tbody id="optTableBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
            </table>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 5: Automated Catalysts & Corporate Event Risk Radar -->
    <section id="tab-catalysts" class="tab-panel hidden space-y-4">
      <div id="catalystGrid" class="grid grid-cols-1 lg:grid-cols-2 gap-4"></div>
    </section>

  </div>

  <script>
__DATA_INIT_BLOCK__

    let selectedSymbol = (ROWS.find(x => x.st === "PASS") || ROWS[0] || { s: "JNJ" }).s;
    let selectedBtSymbol = selectedSymbol;
    let chartMode = (PORT_BT && PORT_BT.curve && PORT_BT.curve.length) ? "portfolio" : "price";
    let sortKey = "ap";
    let sortAsc = false;
    let hoverIdx = -1;

    function fmt(v, d = 2) {
      if (v === null || v === undefined || Number.isNaN(Number(v))) return "N/A";
      return Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    }

    function statusMeta(st, act) {
      if (st === "PASS") return { text: "ALPHA多頭", cls: "bg-[var(--secondary)] text-[var(--success)] border border-[var(--border)]", dot: "var(--success)" };
      if (act === "MEAN_REV_DIP") return { text: "超賣反彈", cls: "bg-[var(--secondary)] text-[var(--primary)] border border-[var(--border)]", dot: "var(--primary)" };
      if (st === "NEARMISS") return { text: "拉回觀察", cls: "bg-[var(--secondary)] text-[var(--warning)] border border-[var(--border)]", dot: "var(--warning)" };
      return { text: "風控低配", cls: "bg-[var(--secondary)] text-[var(--error)] border border-[var(--border)]", dot: "var(--error)" };
    }

    function renderRegimeBanner() {
      const reg = REGIME || {};
      const u = reg.us_regime || "NEUTRAL_CHOP";
      const badgeCls = u === "RISK_ON"
        ? "bg-[var(--secondary)] text-[var(--success)] border-[var(--success)]"
        : u === "RISK_OFF"
        ? "bg-[var(--secondary)] text-[var(--error)] border-[var(--error)]"
        : "bg-[var(--secondary)] text-[var(--warning)] border-[var(--warning)]";
      document.getElementById("regimeBanner").innerHTML = `
        <div class="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-2.5 text-xs">
          <div class="flex flex-wrap items-center gap-2">
            <span class="px-2.5 py-1 rounded-full font-bold border ${badgeCls}">${reg.regime_label_zh || u}</span>
            <span class="font-mono">建議總倉位上限 <b>${fmt(reg.target_exposure_pct ?? 55, 0)}%</b></span>
            <span class="text-[var(--muted-foreground)]">|</span>
            <span class="font-mono">VIX <b>${fmt(reg.vix ?? 18, 2)}</b> (${fmt(reg.vix_ratio20 ?? 1, 2)}x)</span>
            <span class="font-mono">10Y美債 <b>${fmt(reg.tnx_yield ?? 4.2, 2)}%</b></span>
            <span class="font-mono">SPY距MA200 <b>${(reg.spy_vs_ma200_pct ?? 0) >= 0 ? '+' : ''}${fmt(reg.spy_vs_ma200_pct ?? 0, 1)}%</b></span>
            <span class="font-mono">港股(2800) <b>${reg.hk_regime || 'NEUTRAL'}</b></span>
          </div>
          <div class="text-[var(--muted-foreground)] leading-relaxed">${reg.playbook_zh || ''}</div>
        </div>`;
    }

    function renderKPIs() {
      const usCnt = ROWS.filter(r => r.m === "US").length;
      const hkCnt = ROWS.filter(r => r.m === "HK").length;
      const passed = ROWS.filter(r => r.st === "PASS");
      const near = ROWS.filter(r => r.st === "NEARMISS");
      const topAlpha = [...ROWS].sort((a, b) => (b.ap ?? 0) - (a.ap ?? 0))[0] || ROWS[0];
      const pf = PORT_BT || {};
      const tp = TARGET_PORT || {};
      const allocs = tp.allocations || [];
      const t1Opts = OPTIONS.filter(o => o.tier === "TIER_1" && !o.earnings_before_exp);
      const bestOpt = [...OPTIONS].filter(o => !o.earnings_before_exp).sort((a, b) => (b.primary_ev_1c ?? -999) - (a.primary_ev_1c ?? -999))[0];

      document.getElementById("mainHeading").textContent = `機構級量化與期權工作台 v4 (${DATA.run_date})`;

      const pRet = pf.portfolio_total_return_pct ?? 0;
      const bRet = pf.spy_total_return_pct ?? 0;
      const pSh = pf.portfolio_sharpe ?? 0;
      const pAlpha = pf.annualized_alpha_pct ?? 0;

      document.getElementById("kpiStrip").innerHTML = `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>2年滾動全組合回測 (vs SPY)</span><span class="font-mono text-[var(--success)]">Alpha ${pAlpha >= 0 ? '+' : ''}${fmt(pAlpha, 1)}%/年</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono tabular-nums ${pRet >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${pRet >= 0 ? '+' : ''}${fmt(pRet, 1)}%</span>
            <span class="text-xs font-mono text-[var(--muted-foreground)]">SPY ${bRet >= 0 ? '+' : ''}${fmt(bRet, 1)}%</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono">
            夏普 ${fmt(pSh, 2)} · Sortino ${fmt(pf.portfolio_sortino ?? 0, 2)} · 回撤 ${fmt(pf.portfolio_max_dd_pct ?? 0, 1)}%
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>今日風險平價目標組合</span><span class="font-mono">板塊上限 &le;25%</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono tabular-nums">${allocs.length} 隻持倉</span>
            <span class="text-xs font-mono text-[var(--primary)]">總敞口 ${fmt(tp.invested_weight_pct ?? 0, 1)}%</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono truncate">
            現金國債儲備 ${fmt(tp.cash_reserve_pct ?? 0, 1)}% · ${allocs.slice(0, 4).map(a => a.symbol).join(" · ") || "防守觀望"}
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>橫截面殘差 Alpha 領頭羊</span><span class="font-mono">${usCnt} US / ${hkCnt} HK</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono">${topAlpha ? topAlpha.s : '—'}</span>
            <span class="text-xs font-mono text-[var(--success)]">P${topAlpha ? fmt(topAlpha.ap ?? 99, 0) : '—'} / RS ${topAlpha ? (topAlpha.rs ?? '—') : '—'}</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono">
            核心多頭 ${passed.length} 隻 · 拉回觀察 ${near.length} 隻
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>Vol Desk 全美股期權精選</span><span class="px-1.5 py-0.5 rounded bg-[var(--secondary)] text-[var(--success)] font-semibold">扣滑價+肥尾</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono text-[var(--success)]">${t1Opts.length} 隻 T1</span>
            <span class="text-xs font-mono text-[var(--muted-foreground)]">/ ${OPTIONS.length} 流動鏈</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono truncate">
            最高淨EV：${bestOpt ? `${bestOpt.symbol} (+$${fmt(bestOpt.primary_ev_1c, 0)}/張 · POP ${bestOpt.primary_pop}%)` : '暫無'}
          </div>
        </div>`;
    }

    function renderSectorBreadth() {
      const map = {};
      ROWS.forEach(r => {
        if (!map[r.sec]) map[r.sec] = { pass: 0, near: 0, total: 0 };
        map[r.sec].total++;
        if (r.st === "PASS") map[r.sec].pass++;
        else if (r.st === "NEARMISS") map[r.sec].near++;
      });
      const list = Object.entries(map).sort((a, b) => (b[1].pass / b[1].total) - (a[1].pass / a[1].total));
      document.getElementById("sectorBreadth").innerHTML = list.slice(0, 6).map(([sec, v]) => {
        const pPct = (v.pass / v.total) * 100;
        const nPct = (v.near / v.total) * 100;
        return `
          <div>
            <div class="flex justify-between mb-0.5">
              <span class="truncate pr-2">${sec}</span>
              <span class="font-mono tabular-nums text-[var(--muted-foreground)]">${v.pass}/${v.total}</span>
            </div>
            <div class="w-full h-1.5 rounded-full bg-[var(--background)] overflow-hidden flex">
              <div style="width:${pPct}%;background:var(--success)"></div>
              <div style="width:${nPct}%;background:var(--warning)"></div>
            </div>
          </div>`;
      }).join("");

      const secSel = document.getElementById("sectorFilter");
      secSel.innerHTML = '<option value="ALL">全部板塊</option>';
      Object.keys(map).sort().forEach(sec => {
        secSel.add(new Option(sec, sec));
      });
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

    function setChartMode(mode) {
      chartMode = mode;
      hoverIdx = -1;
      document.getElementById("chartTooltip").classList.add("hidden");
      ["modePort", "modePrice", "modeEquity"].forEach(id => {
        const m = id === "modePort" ? "portfolio" : id === "modePrice" ? "price" : "equity";
        document.getElementById(id).className = "px-2.5 py-1 rounded-md font-semibold " +
          (mode === m ? "bg-[var(--primary)] text-[var(--primary-foreground)]" : "text-[var(--muted-foreground)]");
      });
      document.getElementById("levelsToggleWrap").style.display = mode === "price" ? "inline-flex" : "none";
      updateLegend();
      updateOverviewPanel();
      drawChart();
    }
    document.getElementById("modePort").addEventListener("click", () => setChartMode("portfolio"));
    document.getElementById("modePrice").addEventListener("click", () => setChartMode("price"));
    document.getElementById("modeEquity").addEventListener("click", () => setChartMode("equity"));

    function updateLegend() {
      const el = document.getElementById("legendRow");
      if (chartMode === "portfolio") {
        el.innerHTML = `
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--success)"></span>v4 風險平價組合淨值 ($100k起始)</span>
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-2)"></span>SPY 標普500基準 ($100k起始)</span>`;
      } else if (chartMode === "price") {
        el.innerHTML = `
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-1)"></span>收市價</span>
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-2)"></span>MA50</span>
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-3)"></span>MA150</span>
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-4)"></span>MA200</span>`;
      } else {
        el.innerHTML = `
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-1)"></span>單股 Chandelier 策略淨值</span>
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block border-t border-dashed" style="border-color:var(--muted-foreground)"></span>起始本金 (100,000)</span>`;
      }
    }

    function initSelectors() {
      const sel = document.getElementById("symbolSelect");
      const btSel = document.getElementById("btSymbolSelect");
      sel.innerHTML = "";
      btSel.innerHTML = "";
      const sorted = [...ROWS].sort((a, b) => (a.st === "PASS" ? -1 : 1) - (b.st === "PASS" ? -1 : 1) || (b.ap ?? 0) - (a.ap ?? 0));
      sorted.forEach(r => {
        const label = `${r.s} · ${r.n} [Alpha P${fmt(r.ap ?? 50, 0)} · RS ${r.rs ?? 50}]`;
        sel.add(new Option(label, r.s));
        btSel.add(new Option(label, r.s));
      });
      if (!ROWS.find(x => x.s === selectedSymbol) && sorted.length) selectedSymbol = sorted[0].s;
      selectedBtSymbol = selectedSymbol;
      sel.value = selectedSymbol;
      btSel.value = selectedBtSymbol;
      sel.onchange = () => { if (chartMode === "portfolio") setChartMode("price"); selectStock(sel.value); };
      btSel.onchange = () => { selectedBtSymbol = btSel.value; renderTradeLog(); };
      renderPills();
    }

    function renderPills() {
      const passList = ROWS.filter(r => r.st === "PASS").sort((a, b) => (b.ap ?? 0) - (a.ap ?? 0));
      const topWatch = ROWS.filter(r => r.st !== "PASS").sort((a, b) => (b.ap ?? 0) - (a.ap ?? 0)).slice(0, 5);
      const featured = [...passList, ...topWatch];
      const wrap = document.getElementById("symbolPills");
      wrap.innerHTML = "";
      featured.forEach(item => {
        const active = item.s === selectedSymbol;
        const sm = statusMeta(item.st, item.act);
        const btn = document.createElement("button");
        btn.className = "px-2 py-1 text-xs font-mono rounded-lg border transition-colors inline-flex items-center gap-1.5 " +
          (active ? "bg-[var(--primary)] text-[var(--primary-foreground)] border-transparent font-bold" : "bg-[var(--background)] text-[var(--foreground)] border-[var(--border)] hover:bg-[var(--secondary)]");
        btn.innerHTML = `<span class="w-1.5 h-1.5 rounded-full" style="background:${active ? 'currentColor' : sm.dot}"></span>${item.s}`;
        btn.addEventListener("click", () => { if (chartMode === "portfolio") chartMode = "price"; selectStock(item.s); setChartMode(chartMode); });
        wrap.appendChild(btn);
      });
    }

    function selectStock(sym) {
      selectedSymbol = sym;
      selectedBtSymbol = sym;
      hoverIdx = -1;
      document.getElementById("symbolSelect").value = sym;
      document.getElementById("btSymbolSelect").value = sym;
      renderPills();
      updateOverviewPanel();
      renderTradeLog();
      drawChart();
    }

    function updateOverviewPanel() {
      const r = ROWS.find(x => x.s === selectedSymbol) || ROWS[0];
      if (!r) return;
      const sm = statusMeta(r.st, r.act);
      const curr = r.m === "HK" ? "HKD" : "USD";
      const pf = PORT_BT || {};

      if (chartMode === "portfolio" && pf.curve && pf.curve.length) {
        document.getElementById("chartTitle").textContent = "v4 組合 vs SPY";
        document.getElementById("chartName").textContent = `${pf.start_date} 至 ${pf.end_date} (${pf.trading_days} 交易日)`;
        const badge = document.getElementById("chartBadge");
        badge.textContent = `超額 ${(pf.excess_return_pct ?? 0) >= 0 ? '+' : ''}${fmt(pf.excess_return_pct ?? 0, 1)}%`;
        badge.className = "px-2 py-0.5 text-xs font-semibold rounded-full bg-[var(--secondary)] text-[var(--success)] border border-[var(--border)]";
        document.getElementById("chartSector").textContent = `IR ${fmt(pf.information_ratio ?? 0, 2)} · Beta ${fmt(pf.beta_to_spy ?? 0, 2)}`;
        document.getElementById("chartMeta").textContent =
          `組合CAGR ${fmt(pf.portfolio_cagr_pct, 1)}% (SPY ${fmt(pf.spy_cagr_pct, 1)}%) · 組合夏普 ${fmt(pf.portfolio_sharpe, 2)} · Sortino ${fmt(pf.portfolio_sortino, 2)} · 最大回撤 ${fmt(pf.portfolio_max_dd_pct, 1)}% · 月勝率 ${fmt(pf.monthly_win_rate_pct, 1)}%`;
      } else {
        document.getElementById("chartTitle").textContent = r.s;
        document.getElementById("chartName").textContent = `${r.n} (${r.m})`;
        const badge = document.getElementById("chartBadge");
        badge.textContent = sm.text;
        badge.className = "px-2 py-0.5 text-xs font-semibold rounded-full " + sm.cls;
        document.getElementById("chartSector").textContent = r.sec;
        document.getElementById("chartMeta").textContent =
          `現價 ${curr} ${fmt(r.c)} · Alpha P${fmt(r.ap ?? 50, 0)} · RS ${r.rs ?? 50} · 距MA50 ${r.p50 > 0 ? '+' : ''}${fmt(r.p50)}% · Yang-Zhang波幅 ${fmt(r.yz ?? 25, 1)}%`;
      }

      const diag = document.getElementById("diagBanner");
      if (r.st === "PASS") {
        diag.innerHTML = `<span class="font-semibold text-[var(--success)]">${r.s} 機構核心多頭確認：</span>橫截面 Alpha 分位 P${fmt(r.ap, 0)} · 殘差動能 Z=${(r.zm ?? 0) >= 0 ? '+' : ''}${fmt(r.zm, 2)} · 盈利質量 Z=${(r.zq ?? 0) >= 0 ? '+' : ''}${fmt(r.zq, 2)} · ROE ${r.roe !== null ? fmt(r.roe, 1)+'%' : 'N/A'} · 下次財報 ${r.ed || '無迫近風險'}`;
      } else {
        diag.innerHTML = `<span class="font-semibold text-[var(--warning)]">${r.s} 風控診斷：</span>${r.f || '橫截面排名未達 Top Quartile'}（Alpha P${fmt(r.ap, 0)} · 殘差動能 Z=${fmt(r.zm, 2)}）`;
      }

      document.getElementById("planSymbolTag").textContent = `${r.s} (${curr})`;
      document.getElementById("fAlphaPct").textContent = `P${fmt(r.ap ?? 50, 0)}`;
      document.getElementById("fMomZ").textContent = `${(r.zm ?? 0) >= 0 ? '+' : ''}${fmt(r.zm ?? 0, 2)}`;
      document.getElementById("fQualZ").textContent = `${(r.zq ?? 0) >= 0 ? '+' : ''}${fmt(r.zq ?? 0, 2)}`;
      document.getElementById("fYzVol").textContent = `${fmt(r.yz ?? 25, 1)}%`;

      const entry = r.en || r.c;
      const stop = r.sl || Number((r.c * 0.93).toFixed(2));
      const target = r.tg || Number((entry + 2.5 * (entry - stop)).toFixed(2));
      document.getElementById("lvlEntry").textContent = fmt(entry);
      document.getElementById("lvlTarget").textContent = fmt(target);
      document.getElementById("lvlStop").textContent = fmt(stop);

      const capUsd = Math.max(5000, Number(document.getElementById("capitalInput").value) || 100000);
      const fx = r.m === "HK" ? 7.8 : 1.0;
      const capLocal = capUsd * fx;
      const riskPct = Number(document.getElementById("riskSlider").value) || 1.0;
      document.getElementById("capitalDisplay").textContent = `USD ${fmt(capUsd, 0)}`;
      document.getElementById("riskDisplay").textContent = `${riskPct.toFixed(2)}%`;

      const riskBudget = capLocal * (riskPct / 100);
      const riskPerShare = Math.max(0.01, entry - stop);
      // Enforce institutional 12% single-stock cap!
      const maxSingleCapShares = Math.floor((capLocal * 0.12) / entry);
      const shares = Math.max(0, Math.min(Math.floor(riskBudget / riskPerShare), maxSingleCapShares));
      const posVal = shares * entry;
      document.getElementById("calcShares").textContent = `${shares.toLocaleString()} 股`;
      document.getElementById("calcPosVal").textContent = `${curr} ${fmt(posVal, 0)} (${((posVal / capLocal) * 100).toFixed(1)}%)`;
      document.getElementById("calcMaxLoss").textContent = `-${curr} ${fmt(shares * riskPerShare, 0)}`;
      document.getElementById("calc2YPerf").textContent = `夏普 ${fmt(r.sh, 2)} / PF ${fmt(r.pf, 2)}`;
    }

    document.getElementById("capitalInput").addEventListener("input", updateOverviewPanel);
    document.getElementById("riskSlider").addEventListener("input", updateOverviewPanel);
    document.getElementById("toggleLevels").addEventListener("change", drawChart);

    const canvas = document.getElementById("mainCanvas");
    const ctx = canvas.getContext("2d");

    function getThemeColors() {
      const s = getComputedStyle(document.documentElement);
      const v = (k, fb) => s.getPropertyValue(k).trim() || fb;
      return {
        fg: v("--foreground", "#e5e7eb"),
        muted: v("--muted-foreground", "#9ca3af"),
        border: v("--border", "#374151"),
        c1: v("--chart-1", "#3b82f6"),
        c2: v("--chart-2", "#f59e0b"),
        c3: v("--chart-3", "#a855f7"),
        c4: v("--chart-4", "#06b6d4"),
        success: v("--success", "#10b981"),
        error: v("--error", "#ef4444"),
        primary: v("--primary", "#3b82f6")
      };
    }

    function drawChart() {
      const wrap = document.getElementById("chartWrap");
      const rect = wrap.getBoundingClientRect();
      if (rect.width < 10 || rect.height < 10) return;

      const dpr = window.devicePixelRatio || 1;
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const W = rect.width, H = rect.height;
      const pad = { top: 18, right: 68, bottom: 28, left: 12 };
      const plotW = W - pad.left - pad.right;
      const plotH = H - pad.top - pad.bottom;

      ctx.clearRect(0, 0, W, H);
      const colors = getThemeColors();
      const row = ROWS.find(x => x.s === selectedSymbol) || ROWS[0];

      if (chartMode === "portfolio" && PORT_BT && PORT_BT.curve && PORT_BT.curve.length) {
        const cv = PORT_BT.curve;
        const vals = [...cv.map(x => x.p), ...cv.map(x => x.spy), 100000];
        let minV = Math.min(...vals), maxV = Math.max(...vals);
        const span = Math.max(2000, maxV - minV);
        minV -= span * 0.08; maxV += span * 0.08;
        const xFor = i => pad.left + (i / Math.max(1, cv.length - 1)) * plotW;
        const yFor = val => pad.top + ((maxV - val) / (maxV - minV)) * plotH;

        ctx.font = "12px ui-monospace, SFMono-Regular, Menlo, monospace";
        for (let g = 0; g <= 4; g++) {
          const val = minV + (g / 4) * (maxV - minV);
          const y = yFor(val);
          ctx.strokeStyle = colors.border; ctx.globalAlpha = 0.45;
          ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
          ctx.globalAlpha = 1; ctx.fillStyle = colors.muted;
          ctx.textAlign = "left"; ctx.textBaseline = "middle";
          ctx.fillText("$" + (val / 1000).toFixed(0) + "k", W - pad.right + 6, y);
        }

        // SPY Benchmark line
        ctx.save(); ctx.strokeStyle = colors.c2; ctx.lineWidth = 1.8; ctx.beginPath();
        cv.forEach((pt, idx) => { const x = xFor(idx), y = yFor(pt.spy); if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
        ctx.stroke(); ctx.restore();

        // v4 Portfolio line
        ctx.save(); ctx.strokeStyle = colors.success; ctx.lineWidth = 2.6; ctx.beginPath();
        cv.forEach((pt, idx) => { const x = xFor(idx), y = yFor(pt.p); if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
        ctx.stroke(); ctx.restore();

        ctx.textAlign = "center"; ctx.textBaseline = "top"; ctx.fillStyle = colors.muted;
        const step = Math.max(1, Math.floor(cv.length / 6));
        for (let i = 0; i < cv.length; i += step) ctx.fillText(cv[i].d.slice(2), xFor(i), H - pad.bottom + 8);

        if (hoverIdx >= 0 && hoverIdx < cv.length) {
          const x = xFor(hoverIdx), y = yFor(cv[hoverIdx].p);
          ctx.save(); ctx.strokeStyle = colors.muted; ctx.setLineDash([3, 3]);
          ctx.beginPath(); ctx.moveTo(x, pad.top); ctx.lineTo(x, H - pad.bottom); ctx.stroke();
          ctx.setLineDash([]); ctx.fillStyle = colors.success;
          ctx.beginPath(); ctx.arc(x, y, 4.5, 0, Math.PI * 2); ctx.fill(); ctx.restore();
        }
        return;
      }

      if (chartMode === "equity") {
        const eq = EQUITY[selectedSymbol];
        if (!eq || !eq.length) return;
        const vals = eq.map(p => p.v);
        let minV = Math.min(...vals, 100000), maxV = Math.max(...vals, 100000);
        const span = Math.max(1000, maxV - minV);
        minV -= span * 0.08; maxV += span * 0.08;
        const xFor = i => pad.left + (i / Math.max(1, eq.length - 1)) * plotW;
        const yFor = val => pad.top + ((maxV - val) / (maxV - minV)) * plotH;

        ctx.font = "12px ui-monospace, SFMono-Regular, Menlo, monospace";
        for (let g = 0; g <= 4; g++) {
          const val = minV + (g / 4) * (maxV - minV);
          const y = yFor(val);
          ctx.strokeStyle = colors.border; ctx.globalAlpha = 0.45;
          ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
          ctx.globalAlpha = 1; ctx.fillStyle = colors.muted;
          ctx.textAlign = "left"; ctx.textBaseline = "middle";
          ctx.fillText((val / 1000).toFixed(0) + "k", W - pad.right + 6, y);
        }

        const yBase = yFor(100000);
        ctx.save(); ctx.strokeStyle = colors.muted; ctx.setLineDash([4, 4]);
        ctx.beginPath(); ctx.moveTo(pad.left, yBase); ctx.lineTo(W - pad.right, yBase); ctx.stroke(); ctx.restore();

        ctx.save(); ctx.strokeStyle = row.ret >= 0 ? colors.success : colors.error; ctx.lineWidth = 2.4; ctx.beginPath();
        eq.forEach((pt, idx) => { const x = xFor(idx), y = yFor(pt.v); if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
        ctx.stroke(); ctx.restore();

        ctx.textAlign = "center"; ctx.textBaseline = "top"; ctx.fillStyle = colors.muted;
        const step = Math.max(1, Math.floor(eq.length / 6));
        for (let i = 0; i < eq.length; i += step) ctx.fillText(eq[i].d.slice(2), xFor(i), H - pad.bottom + 8);
        return;
      }

      const series = SERIES[selectedSymbol];
      if (!series) return;
      const showLevels = document.getElementById("toggleLevels").checked && row.en;
      const allVals = [...series.c, ...series.m50, ...series.m150, ...series.m200].filter(v => v !== null);
      if (showLevels) allVals.push(row.en, row.tg, row.sl);
      let minV = Math.min(...allVals), maxV = Math.max(...allVals);
      const span = Math.max(1, maxV - minV);
      minV -= span * 0.06; maxV += span * 0.06;

      const xFor = i => pad.left + (i / Math.max(1, series.d.length - 1)) * plotW;
      const yFor = val => pad.top + ((maxV - val) / (maxV - minV)) * plotH;

      ctx.font = "12px ui-monospace, SFMono-Regular, Menlo, monospace";
      for (let g = 0; g <= 5; g++) {
        const val = minV + (g / 5) * (maxV - minV);
        const y = yFor(val);
        ctx.strokeStyle = colors.border; ctx.globalAlpha = 0.45;
        ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
        ctx.globalAlpha = 1; ctx.fillStyle = colors.muted;
        ctx.textAlign = "left"; ctx.textBaseline = "middle";
        ctx.fillText(val.toFixed(1), W - pad.right + 6, y);
      }

      ctx.textAlign = "center"; ctx.textBaseline = "top"; ctx.fillStyle = colors.muted;
      const tickStep = Math.max(1, Math.floor(series.d.length / 6));
      for (let i = 0; i < series.d.length; i += tickStep) ctx.fillText(series.d[i], xFor(i), H - pad.bottom + 8);

      function plotLine(arr, color, width) {
        ctx.save(); ctx.strokeStyle = color; ctx.lineWidth = width; ctx.beginPath();
        let started = false;
        arr.forEach((val, idx) => {
          if (val === null) return;
          const x = xFor(idx), y = yFor(val);
          if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
        });
        ctx.stroke(); ctx.restore();
      }

      if (showLevels) {
        [
          { y: row.tg, color: colors.success, label: `目標 ${fmt(row.tg)}` },
          { y: row.en, color: colors.primary, label: `參考 ${fmt(row.en)}` },
          { y: row.sl, color: colors.error, label: `Chandelier止蝕 ${fmt(row.sl)}` }
        ].forEach(lv => {
          const y = yFor(lv.y);
          ctx.save(); ctx.strokeStyle = lv.color; ctx.lineWidth = 1.25; ctx.setLineDash([5, 4]);
          ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
          ctx.setLineDash([]); ctx.fillStyle = lv.color; ctx.textAlign = "left"; ctx.textBaseline = "bottom";
          ctx.fillText(lv.label, pad.left + 6, y - 3); ctx.restore();
        });
      }

      plotLine(series.m200, colors.c4, 1.5);
      plotLine(series.m150, colors.c3, 1.5);
      plotLine(series.m50, colors.c2, 1.8);
      plotLine(series.c, colors.c1, 2.4);
    }

    canvas.addEventListener("mousemove", e => {
      const rect = canvas.getBoundingClientRect();
      const padLeft = 12, padRight = 68;
      const plotW = rect.width - padLeft - padRight;
      const relX = Math.max(0, Math.min(plotW, e.clientX - rect.left - padLeft));
      const tip = document.getElementById("chartTooltip");
      if (chartMode === "portfolio" && PORT_BT && PORT_BT.curve && PORT_BT.curve.length) {
        const cv = PORT_BT.curve;
        hoverIdx = Math.round((relX / plotW) * (cv.length - 1));
        const pt = cv[hoverIdx];
        const pChg = ((pt.p / 100000 - 1) * 100).toFixed(1);
        const sChg = ((pt.spy / 100000 - 1) * 100).toFixed(1);
        tip.classList.remove("hidden");
        tip.innerHTML = `<div class="font-bold">${pt.d} [${pt.reg}]</div><div class="text-[var(--success)]">v4組合: $${fmt(pt.p, 0)} (${pChg >= 0 ? '+' : ''}${pChg}%)</div><div>SPY基準: $${fmt(pt.spy, 0)} (${sChg >= 0 ? '+' : ''}${sChg}%)</div><div>倉位敞口: ${pt.exp}%</div>`;
      } else if (chartMode === "price") {
        const s = SERIES[selectedSymbol];
        if (!s) return;
        hoverIdx = Math.round((relX / plotW) * (s.d.length - 1));
        tip.classList.remove("hidden");
        tip.innerHTML = `<div class="font-bold mb-0.5">${selectedSymbol} · ${s.d[hoverIdx]}</div><div>Close: ${fmt(s.c[hoverIdx])}</div><div>MA50 : ${fmt(s.m50[hoverIdx])}</div><div>MA200: ${fmt(s.m200[hoverIdx])}</div>`;
      }
      drawChart();
    });
    canvas.addEventListener("mouseleave", () => {
      hoverIdx = -1;
      document.getElementById("chartTooltip").classList.add("hidden");
      drawChart();
    });
    window.addEventListener("themechange", drawChart);
    new ResizeObserver(drawChart).observe(document.getElementById("chartWrap"));

    // TAB 2: Target Portfolio & Walk-Forward Attribution
    function renderTargetPortfolio() {
      const pf = PORT_BT || {};
      const tp = TARGET_PORT || {};
      const cap = Math.max(5000, Number(document.getElementById("portCapInput").value) || 100000);
      const scale = cap / (tp.reference_capital_usd || 100000);

      document.getElementById("portMetricsGrid").innerHTML = [
        { k: "組合2年CAGR", v: `${(pf.portfolio_cagr_pct ?? 0) >= 0 ? '+' : ''}${fmt(pf.portfolio_cagr_pct ?? 0, 1)}%`, s: `SPY ${fmt(pf.spy_cagr_pct ?? 0, 1)}%`, ok: true },
        { k: "組合夏普 / Sortino", v: `${fmt(pf.portfolio_sharpe ?? 0, 2)} / ${fmt(pf.portfolio_sortino ?? 0, 2)}`, s: `SPY夏普 ${fmt(pf.spy_sharpe ?? 0, 2)}`, ok: true },
        { k: "年化純Alpha / IR", v: `${(pf.annualized_alpha_pct ?? 0) >= 0 ? '+' : ''}${fmt(pf.annualized_alpha_pct ?? 0, 1)}%`, s: `Info Ratio ${fmt(pf.information_ratio ?? 0, 2)}`, ok: (pf.annualized_alpha_pct ?? 0) >= 0 },
        { k: "組合最大回撤", v: `${fmt(pf.portfolio_max_dd_pct ?? 0, 1)}%`, s: `SPY回撤 ${fmt(pf.spy_max_dd_pct ?? 0, 1)}%`, ok: Math.abs(pf.portfolio_max_dd_pct ?? 0) <= Math.abs(pf.spy_max_dd_pct ?? 99) },
        { k: "組合Beta / 年波幅", v: `${fmt(pf.beta_to_spy ?? 0, 2)}`, s: `年化波幅 ${fmt(pf.portfolio_vol_pct ?? 0, 1)}%`, ok: true },
        { k: "月度勝率 / Calmar", v: `${fmt(pf.monthly_win_rate_pct ?? 0, 1)}%`, s: `Calmar ${fmt(pf.calmar_ratio ?? 0, 2)}`, ok: true },
      ].map(m => `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3">
          <div class="text-xs text-[var(--muted-foreground)]">${m.k}</div>
          <div class="text-base font-bold font-mono mt-1 ${m.ok ? 'text-[var(--success)]' : ''}">${m.v}</div>
          <div class="text-xs font-mono text-[var(--muted-foreground)] mt-0.5">${m.s}</div>
        </div>`).join("");

      const allocs = tp.allocations || [];
      document.getElementById("targetPortSub").textContent =
        `總配置敞口 ${fmt(tp.invested_weight_pct ?? 0, 1)}% + 國債現金緩衝 ${fmt(tp.cash_reserve_pct ?? 100, 1)}%（政權目標波幅 ${REGIME.target_vol_pct ?? 14}%）`;

      const tbody = document.getElementById("targetPortBody");
      tbody.innerHTML = "";
      allocs.forEach(a => {
        const usdVal = Math.round(a.alloc_usd * scale);
        const fx = a.market === "HK" ? 7.8 : 1.0;
        const shs = Math.floor((usdVal * fx) / Math.max(0.01, a.price_local));
        const tr = document.createElement("tr");
        tr.className = "hover:bg-[var(--secondary)] cursor-pointer";
        tr.innerHTML = `
          <td class="py-2 px-2 font-bold">${a.symbol}<div class="text-xs font-sans font-normal text-[var(--muted-foreground)]">${a.name}</div></td>
          <td class="py-2 px-2 font-sans">${a.sector}</td>
          <td class="py-2 px-2 text-right text-[var(--success)] font-bold">P${fmt(a.alpha_percentile, 0)}</td>
          <td class="py-2 px-2 text-right">${fmt(a.yz_vol_pct, 1)}%</td>
          <td class="py-2 px-2 text-right font-bold text-[var(--primary)]">${fmt(a.weight_pct, 2)}%</td>
          <td class="py-2 px-2 text-right">$${fmt(usdVal, 0)}</td>
          <td class="py-2 px-2 text-right font-bold">${shs.toLocaleString()} 股</td>
          <td class="py-2 px-2 text-right text-[var(--error)]">${a.currency} ${fmt(a.chandelier_stop)}</td>`;
        tr.addEventListener("click", () => { chartMode = "price"; selectStock(a.symbol); setTab("overview"); setChartMode("price"); });
        tbody.appendChild(tr);
      });

      const secW = tp.sector_weights || {};
      const secEntries = Object.entries(secW).sort((a, b) => b[1] - a[1]);
      document.getElementById("sectorCapBars").innerHTML = secEntries.map(([sec, w]) => {
        const barPct = Math.min(100, (w / 25.0) * 100);
        return `
          <div>
            <div class="flex justify-between mb-0.5">
              <span>${sec}</span>
              <span class="font-mono">${fmt(w, 1)}% / 25.0%</span>
            </div>
            <div class="w-full h-2 rounded-full bg-[var(--background)] overflow-hidden">
              <div style="width:${barPct}%;background:${w >= 24.5 ? 'var(--warning)' : 'var(--primary)'}" class="h-full"></div>
            </div>
          </div>`;
      }).join("") || `<div class="text-[var(--muted-foreground)]">目前無主動板塊敞口</div>`;
    }
    document.getElementById("portCapInput").addEventListener("input", renderTargetPortfolio);

    function renderTradeLog() {
      const r = ROWS.find(x => x.s === selectedBtSymbol) || ROWS[0];
      if (!r) return;
      const list = TRADES[selectedBtSymbol] || [];
      document.getElementById("btLogTitle").textContent = `${r.s} (${r.n}) — Chandelier 策略歷史逐筆紀錄`;
      document.getElementById("btLogSub").textContent =
        `共 ${r.tr} 筆交易 · 勝率 ${fmt(r.wr, 1)}% · 總回報 ${r.ret >= 0 ? '+' : ''}${fmt(r.ret, 2)}% · 夏普 ${fmt(r.sh, 2)} · 最大回撤 ${fmt(r.dd, 2)}%`;

      const tbody = document.getElementById("btTradeBody");
      tbody.innerHTML = "";
      if (!list.length) {
        tbody.innerHTML = `<tr><td colspan="9" class="py-4 text-center text-[var(--muted-foreground)] font-sans">該標的於最近 2 年內無觸發非追高拉回進場條件</td></tr>`;
        return;
      }
      list.forEach((t, idx) => {
        const pos = t.pnl >= 0;
        const tr = document.createElement("tr");
        tr.innerHTML = `
          <td class="py-2 px-2 text-[var(--muted-foreground)]">${idx + 1}</td>
          <td class="py-2 px-2">${t.in}</td>
          <td class="py-2 px-2">${t.out}</td>
          <td class="py-2 px-2 text-right">${fmt(t.pIn)}</td>
          <td class="py-2 px-2 text-right">${fmt(t.pOut)}</td>
          <td class="py-2 px-2 text-right font-semibold ${pos ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${pos ? '+' : ''}${fmt(t.ret)}%</td>
          <td class="py-2 px-2 text-right ${pos ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${pos ? '+' : ''}${fmt(t.pnl, 0)}</td>
          <td class="py-2 px-2 text-right">${t.days}d</td>
          <td class="py-2 px-2 text-[var(--muted-foreground)]">${t.reason}</td>`;
        tbody.appendChild(tr);
      });
    }

    // TAB 3: Cross-Sectional Factor Screener Table
    function renderMfAndDipStrips() {
      const mfWrap = document.getElementById("mfLeadersStrip");
      const dipWrap = document.getElementById("dipRadarStrip");
      mfWrap.innerHTML = ""; dipWrap.innerHTML = "";

      [...ROWS].sort((a, b) => (b.ap ?? 0) - (a.ap ?? 0)).slice(0, 8).forEach(r => {
        const btn = document.createElement("button");
        btn.className = "px-2 py-1 rounded-md text-xs font-mono bg-[var(--background)] border border-[var(--border)] hover:bg-[var(--secondary)] flex items-center gap-1.5";
        btn.innerHTML = `<span class="font-bold">${r.s}</span><span class="text-[var(--success)] font-semibold">P${fmt(r.ap ?? 50, 0)}</span>`;
        btn.addEventListener("click", () => { chartMode = "price"; selectStock(r.s); setTab("overview"); setChartMode("price"); });
        mfWrap.appendChild(btn);
      });

      const dips = ROWS.filter(r => r.dip && r.dip !== "NONE").sort((a, b) => (a.rsi ?? 99) - (b.rsi ?? 99));
      if (!dips.length) {
        dipWrap.innerHTML = `<span class="text-xs text-[var(--muted-foreground)]">目前無符合「長線MA200之上 + RSI&lt;38」的安全超賣拉回標的（系統已自動攔截下跌趨勢接飛刀股）。</span>`;
      } else {
        dips.forEach(r => {
          const isBuy = r.dip === "OVERSOLD_BUY";
          const btn = document.createElement("button");
          btn.className = "px-2 py-1 rounded-md text-xs font-mono bg-[var(--background)] border border-[var(--border)] hover:bg-[var(--secondary)] flex items-center gap-1.5";
          btn.innerHTML = `<span class="font-bold">${r.s}</span><span class="${isBuy ? 'text-[var(--success)] font-bold' : 'text-[var(--warning)]'}">${isBuy ? '超賣買點' : '拉回觀察'}</span><span class="text-[var(--muted-foreground)]">歷史勝率 ${fmt(r.dwr ?? 60, 0)}%</span>`;
          btn.addEventListener("click", () => { chartMode = "price"; selectStock(r.s); setTab("overview"); setChartMode("price"); });
          dipWrap.appendChild(btn);
        });
      }
    }

    function renderTable() {
      renderMfAndDipStrips();
      const q = document.getElementById("searchInput").value.trim().toLowerCase();
      const mkt = document.getElementById("marketFilter").value;
      const px = document.getElementById("priceFilter").value;
      const sec = document.getElementById("sectorFilter").value;
      const st = document.getElementById("statusFilter").value;

      let list = ROWS.filter(r => {
        if (mkt !== "ALL" && r.m !== mkt) return false;
        if (px === "US_LT100" && !(r.m === "US" && r.c < 100)) return false;
        if (px === "GE100" && !(r.c >= 100)) return false;
        if (sec !== "ALL" && r.sec !== sec) return false;
        if (st === "DIP" && !(r.dip && r.dip !== "NONE")) return false;
        else if (st !== "ALL" && st !== "DIP" && r.st !== st) return false;
        if (q && !(r.s.toLowerCase().includes(q) || r.n.toLowerCase().includes(q) || r.sec.toLowerCase().includes(q))) return false;
        return true;
      });

      list.sort((a, b) => {
        const av = a[sortKey] ?? -999999, bv = b[sortKey] ?? -999999;
        if (typeof av === "string") return sortAsc ? av.localeCompare(bv) : bv.localeCompare(av);
        return sortAsc ? av - bv : bv - av;
      });

      document.getElementById("tableCount").textContent = `顯示 ${list.length} / ${ROWS.length} 隻 · 點擊行檢視技術與因子剖面`;
      const tbody = document.getElementById("screenerBody");
      tbody.innerHTML = "";
      list.forEach(r => {
        const sm = statusMeta(r.st, r.act);
        const tr = document.createElement("tr");
        tr.className = "hover:bg-[var(--secondary)] cursor-pointer transition-colors";
        tr.innerHTML = `
          <td class="py-2 px-2 font-bold">${r.s}<div class="text-xs font-sans font-normal text-[var(--muted-foreground)]">${r.n} · ${r.sec}</div></td>
          <td class="py-2 px-2"><span class="px-2 py-0.5 rounded-full text-xs font-sans font-semibold ${sm.cls}">${sm.text}</span></td>
          <td class="py-2 px-2 text-right font-semibold">${fmt(r.c)}</td>
          <td class="py-2 px-2 text-right font-bold ${(r.ap ?? 0) >= 75 ? 'text-[var(--success)]' : ''}">P${fmt(r.ap ?? 50, 0)}</td>
          <td class="py-2 px-2 text-right ${(r.zm ?? 0) >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${(r.zm ?? 0) >= 0 ? '+' : ''}${fmt(r.zm ?? 0, 2)}</td>
          <td class="py-2 px-2 text-right ${(r.zq ?? 0) >= 0 ? 'text-[var(--success)]' : 'text-[var(--muted-foreground)]'}">${(r.zq ?? 0) >= 0 ? '+' : ''}${fmt(r.zq ?? 0, 2)}</td>
          <td class="py-2 px-2 text-right">${r.rs ?? 50}</td>
          <td class="py-2 px-2 text-right ${r.p50 > 16 ? 'text-[var(--error)] font-bold' : r.p50 >= 0 ? 'text-[var(--success)]' : 'text-[var(--muted-foreground)]'}">${r.p50 > 0 ? '+' : ''}${fmt(r.p50)}%</td>
          <td class="py-2 px-2 text-right">${fmt(r.yz ?? 25, 1)}%</td>
          <td class="py-2 px-2 text-right">${fmt(r.rsi, 1)} <span class="text-[var(--muted-foreground)]">(${fmt(r.dwr ?? 55, 0)}%)</span></td>
          <td class="py-2 px-2 text-right ${r.sh >= 0.4 ? 'text-[var(--success)] font-semibold' : ''}">${fmt(r.sh, 2)}</td>
          <td class="py-2 px-2 font-sans text-xs text-[var(--muted-foreground)] truncate max-w-[220px]">${r.st === 'PASS' ? '符合機構 Top Alpha 與流動性風控' : (r.f || '—')}</td>`;
        tr.addEventListener("click", () => { chartMode = "price"; selectStock(r.s); setTab("overview"); setChartMode("price"); });
        tbody.appendChild(tr);
      });
    }
    ["searchInput", "marketFilter", "priceFilter", "sectorFilter", "statusFilter"].forEach(id => {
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

    // TAB 4: Vol Desk Options Studio (All 60 US Stocks)
    let selectedOptSymbol = OPTIONS.length ? OPTIONS[0].symbol : "";

    function tierBadge(t) {
      if (t === "TIER_1") return { txt: "T1 機構首選", cls: "bg-[var(--secondary)] text-[var(--success)] border border-[var(--border)]" };
      if (t === "TIER_2") return { txt: "T2 正EV次選", cls: "bg-[var(--secondary)] text-[var(--warning)] border border-[var(--border)]" };
      return { txt: "T3 封鎖/觀望", cls: "bg-[var(--secondary)] text-[var(--error)] border border-[var(--border)]" };
    }

    function initOptionsStudio() {
      if (!OPTIONS.length) return;
      const t1 = OPTIONS.filter(x => x.tier === "TIER_1");
      const earnRisk = OPTIONS.filter(x => x.earnings_before_exp);
      const asymPicks = OPTIONS.filter(x => x.primary_payoff_type === "DEBIT_ASYM" && x.primary_ev_1c > 0 && !x.earnings_before_exp);
      const bestEv = [...OPTIONS].filter(x => !x.earnings_before_exp).sort((a, b) => (b.primary_ev_1c ?? -999) - (a.primary_ev_1c ?? -999))[0];

      document.getElementById("optKpiStrip").innerHTML = `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">Tier 1 扣滑價+肥尾雙過關</div>
          <div class="mt-1.5 text-2xl font-bold font-mono text-[var(--success)]">${t1.length} / ${OPTIONS.length} 隻</div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono truncate">${t1.slice(0, 6).map(x => x.symbol).join(" · ") || "暫無達標"}</div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">全場最高實盤淨 EV (已扣佣滑)</div>
          <div class="mt-1.5 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono">${bestEv ? bestEv.symbol : "—"}</span>
            <span class="text-sm font-mono font-bold text-[var(--success)]">${bestEv ? `+$${fmt(bestEv.primary_ev_1c, 0)}/張` : ""}</span>
          </div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono">${bestEv ? `肥尾勝率 ${bestEv.primary_emp_pop ?? bestEv.primary_pop}% · 差價 ${bestEv.primary_spread_pct ?? 2}%` : ""}</div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">低 IV 買方正偏度價差 (Bull Call)</div>
          <div class="mt-1.5 text-2xl font-bold font-mono text-[var(--primary)]">${asymPicks.length} 隻觸發</div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono truncate">${asymPicks.slice(0, 6).map(x => x.symbol).join(" · ") || "目前以賣方高VRP為主"}</div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">跨財報地雷自動封鎖</div>
          <div class="mt-1.5 text-2xl font-bold font-mono text-[var(--error)]">${earnRisk.length} 隻攔截</div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono truncate">${earnRisk.slice(0, 6).map(x => x.symbol).join(" · ") || "無"}</div>
        </div>`;

      const sel = document.getElementById("optSymbolSelect");
      sel.innerHTML = "";
      OPTIONS.forEach(o => {
        sel.add(new Option(`${o.symbol} ($${o.spot}) · ${o.tier} · ${o.rec_strategy} [EV ${o.primary_ev_1c >= 0 ? '+' : ''}$${fmt(o.primary_ev_1c, 0)}]`, o.symbol));
      });
      if (!OPTIONS.find(x => x.symbol === selectedOptSymbol)) selectedOptSymbol = OPTIONS[0].symbol;
      sel.value = selectedOptSymbol;
      sel.onchange = () => { selectedOptSymbol = sel.value; updateOptSim(); };
      document.getElementById("optModeSelect").onchange = updateOptSim;
      document.getElementById("optContracts").oninput = updateOptSim;
      document.getElementById("optTierFilter").onchange = renderOptTable;
      document.getElementById("optStratFilter").onchange = renderOptTable;

      updateOptSim();
      renderOptTable();
    }

    function updateOptSim() {
      const o = OPTIONS.find(x => x.symbol === selectedOptSymbol);
      if (!o) return;
      const mode = document.getElementById("optModeSelect").value;
      const qty = Number(document.getElementById("optContracts").value) || 1;
      document.getElementById("optContractsDisp").textContent = `${qty} 張 (${qty * 100} 股)`;
      document.getElementById("optExpBadge").textContent = `${o.expiry} (${o.dte}D)`;

      const pill = (side, txt) => {
        const cls = side === "SELL"
          ? "bg-[var(--secondary)] text-[var(--error)] border border-[var(--border)]"
          : "bg-[var(--secondary)] text-[var(--success)] border border-[var(--border)]";
        return `<div class="flex items-center gap-1.5"><span class="px-1.5 py-0.5 rounded text-[11px] font-bold ${cls}">${side}</span><span>${txt}</span></div>`;
      };

      const effMode = mode === "RECOMMENDED"
        ? (o.rec_strategy.startsWith("Bull Call") ? "BCS" : o.rec_strategy.startsWith("Cash-Secured") ? "CSP" : o.rec_strategy.startsWith("Iron Condor") ? "IC" : o.rec_strategy.startsWith("Bull Put") ? "PCS" : "PCS")
        : mode;

      let legsHtml = "";
      let cr1 = o.primary_credit_1c, cap1 = o.primary_capital_1c, pop = o.primary_pop, empPop = o.primary_emp_pop ?? pop, bsPop = o.primary_bs_pop ?? pop;
      let rr = o.primary_rr_ratio ?? 0, ev1 = o.primary_ev_1c ?? 0, tp1 = o.primary_tp_1c ?? (cr1 * 0.5), sl1 = o.primary_sl_1c ?? cr1;
      let spPct = o.primary_spread_pct ?? 2.5, extra = "";
      let profitLbl = "扣滑價實收期權金", riskLbl = "最大鎖定風險 / 擔保", ruleLbl = "50% 止盈 / 1.0x 止蝕";

      if (effMode === "BCS" && o.bcs) {
        const b = o.bcs;
        legsHtml = [
          pill("BUY", `${qty}張 ${o.expiry} $${b.long_strike} Call（買入主升腿）`),
          pill("SELL", `${qty}張 ${o.expiry} $${b.short_strike} Call（賣出降成本）`)
        ].join("");
        cr1 = b.max_profit_1c; cap1 = b.max_risk_1c; pop = b.pop; empPop = b.emp_pop ?? pop; bsPop = b.bs_pop ?? pop; spPct = b.avg_spread_pct ?? spPct;
        rr = b.reward_risk_ratio; ev1 = b.managed_ev_1c; tp1 = b.managed_tp_1c; sl1 = b.managed_sl_1c;
        profitLbl = "扣佣後最大淨利潤"; riskLbl = "扣滑價最大淨成本"; ruleLbl = "+75% 止盈 / -50% 止蝕";
        extra = `實盤淨付 $${b.debit_per_share}/股 · 翼寬 $${b.width} · 打和價 $${b.breakeven}`;
      } else if (effMode === "PCS" && o.pcs) {
        const p = o.pcs;
        legsHtml = [
          pill("SELL", `${qty}張 ${o.expiry} $${p.short_strike} Put（賣出收Theta）`),
          pill("BUY", `${qty}張 ${o.expiry} $${p.long_strike} Put（買入尾部保護）`)
        ].join("");
        cr1 = p.credit_1c; cap1 = p.max_risk_1c; pop = p.pop; empPop = p.emp_pop ?? pop; bsPop = p.bs_pop ?? pop; spPct = p.avg_spread_pct ?? spPct;
        rr = p.reward_risk_ratio; ev1 = p.managed_ev_1c; tp1 = p.managed_tp_1c; sl1 = p.managed_sl_1c;
        extra = `扣滑價實收 $${p.credit_per_share}/股（佔翼寬 ${p.credit_to_width_pct}%）· 打和價 $${p.breakeven}`;
      } else if (effMode === "IC" && o.iron_condor) {
        const ic = o.iron_condor;
        legsHtml = [
          pill("SELL", `${qty}張 ${o.expiry} $${ic.put_short} Put`),
          pill("BUY", `${qty}張 ${o.expiry} $${ic.put_long} Put`),
          pill("SELL", `${qty}張 ${o.expiry} $${ic.call_short} Call`),
          pill("BUY", `${qty}張 ${o.expiry} $${ic.call_long} Call`)
        ].join("");
        cr1 = ic.credit_1c; cap1 = ic.max_risk_1c; pop = ic.pop; empPop = ic.emp_pop ?? pop; bsPop = ic.bs_pop ?? pop; spPct = ic.avg_spread_pct ?? spPct;
        rr = ic.reward_risk_ratio; ev1 = ic.managed_ev_1c; tp1 = ic.managed_tp_1c; sl1 = ic.managed_sl_1c;
        extra = `獲利區間 ${ic.profit_range}（實收佔翼寬 ${ic.credit_to_width_pct}%）`;
      } else if (effMode === "CC" && o.covered_call) {
        const cc = o.covered_call;
        legsHtml = [
          pill("BUY", `持有 ${qty * 100} 股 ${o.symbol} 正股 ($${o.spot})`),
          pill("SELL", `${qty}張 ${o.expiry} $${cc.strike} Call @ $${cc.mid}`)
        ].join("");
        cr1 = cc.credit_1c; cap1 = Math.round(o.spot * 100); pop = Number(((1 - Math.abs(cc.delta)) * 100).toFixed(1)); empPop = pop; bsPop = pop;
        rr = Number((cr1 / Math.max(1, cap1 * 0.08)).toFixed(2)); ev1 = Number((cr1 * 0.35).toFixed(1)); tp1 = cr1 * 0.5; sl1 = cr1;
        extra = cc.ex_div_early_assign_risk ? "注意：到期前有除淨日，價內 Short Call 具提早被行權風險！" : `年化備兌收益 ${cc.ann_yield_pct}%`;
      } else {
        legsHtml = pill("SELL", `${qty}張 ${o.expiry} $${o.csp.strike} Put @ $${o.csp.mid}`);
        cr1 = o.csp.credit_1c; cap1 = o.csp.collateral_1c; pop = o.csp.pop; empPop = o.csp.emp_pop ?? pop; bsPop = o.csp.bs_pop ?? pop; spPct = o.csp.spread_pct ?? spPct;
        rr = o.csp.reward_risk_ratio; ev1 = o.csp.managed_ev_1c; tp1 = o.csp.managed_tp_1c; sl1 = o.csp.managed_sl_1c;
        extra = `打和價 $${o.csp.breakeven}（折讓緩衝 ${o.csp.buffer_pct}%）· 年化 ${o.csp.ann_yield_pct}%`;
      }

      document.getElementById("optSimOutput").innerHTML = `
        <div class="font-mono space-y-1.5 pb-2 border-b border-[var(--border)]">${legsHtml}</div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">${profitLbl}</span><span class="font-mono font-bold text-[var(--success)]">+$${fmt(cr1 * qty, 0)}</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">${riskLbl}</span><span class="font-mono font-semibold">$${fmt(cap1 * qty, 0)}</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">賺賠比 / 扣佣滑淨EV</span><span class="font-mono font-bold ${ev1 > 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${fmt(rr, 2)}x / ${(ev1 * qty) >= 0 ? '+' : ''}$${fmt(ev1 * qty, 0)}</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">3年肥尾勝率 / BS勝率</span><span class="font-mono">${fmt(empPop, 1)}% / ${fmt(bsPop, 1)}%</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">買賣差價 / Put-Call Skew</span><span class="font-mono">${fmt(spPct, 1)}% / ${(o.put_call_skew_pct ?? 0) >= 0 ? '+' : ''}${fmt(o.put_call_skew_pct ?? 0, 1)}%</span></div>
        <div class="flex justify-between border-t border-[var(--border)] pt-1.5"><span class="text-[var(--muted-foreground)]">${ruleLbl}</span><span class="font-mono">+$${(tp1 * qty).toFixed(0)} / -$${(sl1 * qty).toFixed(0)}</span></div>
        ${extra ? `<div class="text-[var(--muted-foreground)] pt-1">${extra}</div>` : ""}
        ${o.earnings_before_exp ? `<div class="text-[var(--error)] font-semibold pt-1">風控封鎖：合約跨越財報日 (${o.earnings_date || '期內'})，嚴禁裸賣波動率！</div>` : ""}`;
      document.getElementById("optSimReason").textContent = `${o.rec_zh}：${o.rec_reason}`;
    }

    function renderOptTable() {
      const tf = document.getElementById("optTierFilter").value;
      const sf = document.getElementById("optStratFilter").value;
      const list = OPTIONS.filter(o => {
        if (tf !== "ALL" && o.tier !== tf) return false;
        if (sf !== "ALL" && !o.rec_strategy.includes(sf)) return false;
        return true;
      });
      const tbody = document.getElementById("optTableBody");
      tbody.innerHTML = "";
      list.forEach(o => {
        const tb = tierBadge(o.tier);
        let clearLegs = o.primary_legs;
        if (o.rec_strategy.startsWith("Bull Call") && o.bcs) {
          clearLegs = `BUY $${o.bcs.long_strike}C / SELL $${o.bcs.short_strike}C @ $${o.bcs.debit_per_share}`;
        } else if (o.rec_strategy.startsWith("Iron Condor") && o.iron_condor) {
          const ic = o.iron_condor;
          clearLegs = `SELL $${ic.put_short}P/BUY $${ic.put_long}P + SELL $${ic.call_short}C/BUY $${ic.call_long}C`;
        } else if (o.rec_strategy.startsWith("Bull Put") && o.pcs) {
          clearLegs = `SELL $${o.pcs.short_strike}P / BUY $${o.pcs.long_strike}P @ $${o.pcs.credit_per_share}cr`;
        } else {
          clearLegs = `SELL $${o.csp.strike}P @ $${o.csp.mid}`;
        }
        const ev = o.primary_ev_1c ?? 0;
        const isAsym = o.primary_payoff_type === "DEBIT_ASYM";
        const sp = o.primary_spread_pct ?? 2.0;
        const tr = document.createElement("tr");
        tr.className = "hover:bg-[var(--secondary)] cursor-pointer transition-colors";
        tr.innerHTML = `
          <td class="py-2 px-2"><span class="px-2 py-0.5 rounded-full text-xs font-sans font-semibold ${tb.cls}">${tb.txt}</span></td>
          <td class="py-2 px-2 font-bold">${o.symbol}<div class="text-xs font-normal text-[var(--muted-foreground)]">$${fmt(o.spot)} · P${fmt(o.alpha_percentile ?? 50, 0)}</div></td>
          <td class="py-2 px-2 font-sans"><div class="font-semibold ${isAsym ? 'text-[var(--primary)]' : ''}">${o.rec_strategy}</div><div class="text-xs font-mono text-[var(--muted-foreground)]">${clearLegs}</div></td>
          <td class="py-2 px-2 text-right">${o.iv_pct}% / ${o.yz_forecast ?? o.hv20}%<div class="text-xs text-[var(--muted-foreground)]">VRP ${o.vrp_ratio}x</div></td>
          <td class="py-2 px-2 text-right ${sp <= 5.0 ? 'text-[var(--success)]' : 'text-[var(--warning)]'}">${fmt(sp, 1)}%</td>
          <td class="py-2 px-2 text-right font-bold text-[var(--success)]">+$${fmt(o.primary_credit_1c, 0)}</td>
          <td class="py-2 px-2 text-right">$${fmt(o.primary_capital_1c, 0)}</td>
          <td class="py-2 px-2 text-right font-bold ${ev > 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${ev >= 0 ? '+' : ''}$${fmt(ev, 0)}</td>
          <td class="py-2 px-2 text-right">${fmt(o.primary_emp_pop ?? o.primary_pop, 1)}%<div class="text-xs text-[var(--muted-foreground)]">BS ${fmt(o.primary_bs_pop ?? o.primary_pop, 1)}%</div></td>
          <td class="py-2 px-2 text-center font-sans">${o.earnings_before_exp ? '<span class="text-[var(--error)] font-bold">跨財報封鎖</span>' : '<span class="text-[var(--success)]">安全</span>'}</td>`;
        tr.addEventListener("click", () => {
          selectedOptSymbol = o.symbol;
          document.getElementById("optSymbolSelect").value = o.symbol;
          document.getElementById("optModeSelect").value = "RECOMMENDED";
          updateOptSim();
        });
        tbody.appendChild(tr);
      });
    }

    // TAB 5: Catalysts
    function renderCatalysts() {
      const grid = document.getElementById("catalystGrid");
      grid.innerHTML = "";
      (CATALYSTS || []).forEach(c => {
        const row = ROWS.find(x => x.s === c.symbol);
        const sm = row ? statusMeta(row.st, row.act) : { text: "宏觀政權", cls: "bg-[var(--secondary)] text-[var(--primary)] border border-[var(--border)]" };
        const isHot = (c.risk_flags || []).some(f => f.includes("embargo") || f.includes("earnings") || f.includes("overextended"));
        const card = document.createElement("div");
        card.className = "bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3";
        card.innerHTML = `
          <div class="flex items-start justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="text-base font-bold font-mono">${c.symbol}</span>
              <span class="text-xs text-[var(--muted-foreground)]">${row ? row.n : ''}</span>
              <span class="px-2 py-0.5 text-xs font-semibold rounded-full ${sm.cls}">${sm.text}</span>
            </div>
            ${isHot ? '<span class="px-2 py-0.5 text-xs font-semibold rounded bg-[var(--secondary)] text-[var(--error)]">風控警報</span>' : ''}
          </div>
          <div class="grid grid-cols-2 gap-2 text-xs">
            <div class="p-2 rounded bg-[var(--background)] border border-[var(--border)]">
              <div class="text-[var(--muted-foreground)]">下次財報日</div>
              <div class="font-mono font-bold mt-0.5">${c.earnings_date || '—'}</div>
            </div>
            <div class="p-2 rounded bg-[var(--background)] border border-[var(--border)]">
              <div class="text-[var(--muted-foreground)]">除淨 / 指標摘要</div>
              <div class="font-mono font-semibold mt-0.5 truncate">${c.ex_dividend_date ? c.ex_dividend_date + ' · ' : ''}${c.dividend_amount || '—'}</div>
            </div>
          </div>
          <p class="text-xs leading-relaxed font-semibold">${c.summary || ''}</p>
          <ul class="space-y-1 text-xs text-[var(--muted-foreground)] list-disc pl-4">
            ${(c.major_news || []).map(n => `<li>${n}</li>`).join("")}
          </ul>`;
        grid.appendChild(card);
      });
    }

    function bootAll() {
      renderRegimeBanner();
      renderKPIs();
      renderSectorBreadth();
      initSelectors();
      renderTargetPortfolio();
      renderTable();
      renderTradeLog();
      renderCatalysts();
      initOptionsStudio();
      setChartMode(chartMode);
    }

    bootAll();
    setTab("overview");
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
      selectedSymbol = (ROWS.find(x => x.st === "PASS") || ROWS[0] || { s: "JNJ" }).s;
      selectedBtSymbol = selectedSymbol;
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
        fails = "" if pd.isna(r.get("fail_reasons")) else str(r.get("fail_reasons"))
        act = str(r.get("inst_action", "")) if pd.notna(r.get("inst_action")) else ""
        st = "PASS" if bool(r["passed"]) else ("NEARMISS" if act in ("WATCH_PULLBACK", "MEAN_REV_DIP") else "FAIL")

        rows.append(
            {
                "s": s,
                "m": r["market"],
                "n": r["name"],
                "sec": sec,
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
                "dwr": round(float(r["dip_winrate_10d"]), 1) if ("dip_winrate_10d" in r and pd.notna(r["dip_winrate_10d"])) else 55.0,
                "mf": round(float(r["mf_score"]), 3) if ("mf_score" in r and pd.notna(r["mf_score"])) else 0.0,
                "rsi": round(float(r["rsi14"]), 1) if ("rsi14" in r and pd.notna(r["rsi14"])) else 50.0,
                "bb": round(float(r["bb_pctb"]), 2) if ("bb_pctb" in r and pd.notna(r["bb_pctb"])) else 0.5,
                "dip": str(r["dip_signal"]) if ("dip_signal" in r and pd.notna(r["dip_signal"])) else "NONE",
                "mc": round(float(r["market_cap_yi"]), 1) if pd.notna(r.get("market_cap_yi")) else None,
                "tv": round(float(r["avg_turnover_20d"]) / 1e8, 2),
                "pe": round(float(r["pe_ttm"]), 1) if pd.notna(r.get("pe_ttm")) else None,
                "roe": round(float(r["roe"]) * 100, 1) if pd.notna(r.get("roe")) else None,
                "rg": round(float(r["revenue_growth"]) * 100, 1) if pd.notna(r.get("revenue_growth")) else None,
                "ed": str(f["next_earnings_date"]) if ("next_earnings_date" in f and pd.notna(f["next_earnings_date"])) else None,
                "f": fails,
                "tr": b.get("total_trades", 0),
                "wr": b.get("win_rate", 0.0),
                "dd": b.get("max_drawdown", 0.0),
                "sh": b.get("sharpe_ratio", 0.0),
                "ret": b.get("total_return", 0.0),
                "cagr": b.get("cagr", 0.0),
                "pf": b.get("profit_factor", 0.0),
                "en": b.get("suggested_entry"),
                "tg": b.get("suggested_target"),
                "sl": b.get("suggested_stop_loss"),
                "rr": b.get("risk_reward_ratio"),
                "b0": det.get("backtest_start_date"),
                "b1": det.get("backtest_end_date"),
            }
        )

        raw_eq = det.get("equity_curve", [])
        if raw_eq:
            step = max(1, len(raw_eq) // 25)
            sampled = raw_eq[::step]
            if sampled[-1] != raw_eq[-1]:
                sampled.append(raw_eq[-1])
            equity[s] = sampled
        else:
            equity[s] = []

        trades[s] = [
            {
                "in": t["entry_date"],
                "out": t["exit_date"],
                "pIn": round(float(t["entry_price"]), 2),
                "pOut": round(float(t["exit_price"]), 2),
                "ret": t["return_pct"],
                "pnl": round(float(t["pnl"]), 0),
                "days": t["holding_days"],
                "reason": t["exit_reason"],
            }
            for t in det.get("recent_trades", [])
        ]

        df = storage.get_ohlcv(s)
        if not df.empty:
            df["ma50"] = df["close"].rolling(50).mean()
            df["ma150"] = df["close"].rolling(150).mean()
            df["ma200"] = df["close"].rolling(200).mean()
            sub = df.tail(76).iloc[::3]
            if sub.index[-1] != df.index[-1]:
                sub = pd.concat([sub, df.tail(1)])
            series[s] = {
                "d": [pd.to_datetime(x).strftime("%m-%d") for x in sub["trade_date"]],
                "c": [round(float(x), 2) for x in sub["close"]],
                "m50": [round(float(x), 2) if pd.notna(x) else None for x in sub["ma50"]],
                "m150": [round(float(x), 2) if pd.notna(x) else None for x in sub["ma150"]],
                "m200": [round(float(x), 2) if pd.notna(x) else None for x in sub["ma200"]],
            }

    return {
        "run_date": date_str,
        "model_version": "v4_institutional_alpha_voldesk",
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

    # Automatically sync Android WebView mobile_dashboard.html & offline seed data if android-app/ exists!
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
    parser = argparse.ArgumentParser(description="Build v4 Institutional Quant & Vol Desk HTML/JSON dashboard.")
    parser.add_argument("--config", default=None)
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    out = export_dashboard(settings, run_date=args.date)
    print(f"Generated v4 institutional HTML dashboard: {out} ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
