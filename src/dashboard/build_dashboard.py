"""Reusable Institutional Quant Dashboard Generator:
Builds a self-contained interactive HTML dashboard (`reports/dashboard_YYYY-MM-DD.html` and
`reports/dashboard_latest.html`) from SQLite OHLCV + Screening + 2-Year Backtest + Catalysts.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import load_settings, resolve_path
from src.storage.db import QuantStorage
from src.utils.resilience import atomic_write_text, get_logger, safe_read_csv, safe_read_json

LOG = get_logger("dashboard.builder")


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-HK">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>機構級 70 股量化投研儀表板（含20隻$100以下美股・2年回測）｜__RUN_DATE__</title>
  <script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>
</head>
<body class="bg-[var(--background)] text-[var(--foreground)] antialiased m-0 p-0">
  <div class="max-w-7xl mx-auto px-4 sm:px-6 py-5 space-y-5 min-w-0">

    <!-- Header -->
    <header class="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 pb-4 border-b border-[var(--border)]">
      <div class="min-w-0">
        <div class="flex flex-wrap items-center gap-2">
          <h1 id="mainHeading" class="text-xl sm:text-2xl font-bold tracking-tight">機構級量化投研儀表板</h1>
          <span class="px-2.5 py-0.5 text-xs font-medium rounded-full bg-[var(--secondary)] text-[var(--secondary-foreground)] border border-[var(--border)]">
            __RUN_DATE__ · 2 年回測 (504 交易日)
          </span>
        </div>
        <p id="subHeading" class="text-xs text-[var(--muted-foreground)] mt-1">
          市值 10–100,000 億 · Close &gt; MA50 &gt; MA150 &gt; MA200 · 20日流動性過濾 · 含 $100 以下機構熱門美股
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2 text-xs">
        <span class="px-2.5 py-1 rounded-md bg-[var(--card)] border border-[var(--border)] text-[var(--muted-foreground)]">
          回測區間：2024-11 至 2026-12
        </span>
        <span class="px-2.5 py-1 rounded-md bg-[var(--card)] border border-[var(--border)] text-[var(--muted-foreground)]">
          已啟用 3 日冷卻防洗盤
        </span>
      </div>
    </header>

    <!-- KPI Strip -->
    <section id="kpiStrip" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5"></section>

    <!-- Tabs -->
    <nav class="flex items-center gap-1.5 border-b border-[var(--border)] overflow-x-auto whitespace-nowrap pb-2" id="tabBar">
      <button data-tab="overview" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        走勢圖 / 2年淨值與交易計劃
      </button>
      <button data-tab="screener" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        全名單選股與 2 年回測總表
      </button>
      <button data-tab="backtest" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        2 年回測排行榜與逐筆明細
      </button>
      <button data-tab="catalysts" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        催化劑與事件風險雷達
      </button>
      <button data-tab="options" class="tab-btn px-3.5 py-2 text-xs font-semibold rounded-lg transition-colors">
        期權策略室 v3 (含賺多過蝕價差)
      </button>
    </nav>

    <!-- TAB 1: Overview & Interactive Chart + Position Sizing -->
    <section id="tab-overview" class="tab-panel space-y-4">
      <!-- Quick Pick Bar + Sector Breadth -->
      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-3.5 space-y-2.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="text-xs font-semibold text-[var(--muted-foreground)]">快速切換個股（綠點=達標 · 黃點=準達標 · 紅點=未達標）：</span>
            <select id="symbolSelect" class="px-2.5 py-1 text-xs font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]"></select>
          </div>
          <div id="symbolPills" class="flex flex-wrap gap-1.5"></div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3.5 space-y-2">
          <div class="flex items-center justify-between text-xs">
            <span class="font-semibold">板塊達標廣度 (Sector Breadth)</span>
            <span class="text-[var(--muted-foreground)]">達標 / 總數</span>
          </div>
          <div id="sectorBreadth" class="space-y-1.5 text-xs"></div>
        </div>
      </div>

      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <!-- Main Dual-Mode Canvas Chart -->
        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 min-w-0">
          <div class="flex flex-wrap items-start justify-between gap-2 mb-3">
            <div>
              <div class="flex flex-wrap items-center gap-2">
                <h2 id="chartTitle" class="text-lg font-bold font-mono">JNJ</h2>
                <span id="chartName" class="text-xs text-[var(--muted-foreground)]"></span>
                <span id="chartBadge" class="px-2 py-0.5 text-xs font-semibold rounded-full"></span>
                <span id="chartSector" class="px-2 py-0.5 text-xs rounded-full bg-[var(--background)] border border-[var(--border)] text-[var(--muted-foreground)]"></span>
              </div>
              <div id="chartMeta" class="text-xs text-[var(--muted-foreground)] mt-1 font-mono tabular-nums"></div>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <div class="inline-flex rounded-lg border border-[var(--border)] bg-[var(--background)] p-0.5 text-xs">
                <button id="modePrice" class="px-2.5 py-1 rounded-md font-semibold">技術均線</button>
                <button id="modeEquity" class="px-2.5 py-1 rounded-md font-semibold">2年淨值曲線</button>
              </div>
              <label id="levelsToggleWrap" class="inline-flex items-center gap-1.5 text-xs text-[var(--muted-foreground)] cursor-pointer select-none">
                <input id="toggleLevels" type="checkbox" checked class="accent-[var(--primary)]" />
                價位線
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

        <!-- Trade Plan & Interactive Position Sizing Calculator -->
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-4 min-w-0">
          <div class="flex items-center justify-between border-b border-[var(--border)] pb-2.5">
            <h3 class="text-sm font-bold">2 年回測摘要與倉位計算機</h3>
            <span id="planSymbolTag" class="text-xs font-mono px-2 py-0.5 rounded bg-[var(--secondary)] text-[var(--secondary-foreground)]">JNJ</span>
          </div>

          <div class="grid grid-cols-4 gap-1.5 text-center font-mono tabular-nums text-xs">
            <div class="p-2 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">2年交易</div>
              <div id="btMiniTrades" class="font-bold mt-0.5">—</div>
            </div>
            <div class="p-2 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">勝率</div>
              <div id="btMiniWr" class="font-bold mt-0.5">—</div>
            </div>
            <div class="p-2 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">夏普</div>
              <div id="btMiniSh" class="font-bold mt-0.5">—</div>
            </div>
            <div class="p-2 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="font-sans text-[var(--muted-foreground)]">最大回撤</div>
              <div id="btMiniDd" class="font-bold mt-0.5 text-[var(--error)]">—</div>
            </div>
          </div>

          <div class="grid grid-cols-3 gap-2 text-center">
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="text-xs text-[var(--muted-foreground)]">進場價</div>
              <div id="lvlEntry" class="text-sm font-bold font-mono tabular-nums mt-0.5">—</div>
            </div>
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="text-xs text-[var(--muted-foreground)]">目標價</div>
              <div id="lvlTarget" class="text-sm font-bold font-mono tabular-nums text-[var(--success)] mt-0.5">—</div>
            </div>
            <div class="p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)]">
              <div class="text-xs text-[var(--muted-foreground)]">止蝕位</div>
              <div id="lvlStop" class="text-sm font-bold font-mono tabular-nums text-[var(--error)] mt-0.5">—</div>
            </div>
          </div>

          <div class="space-y-2.5">
            <div>
              <div class="flex justify-between text-xs mb-1">
                <label for="capitalInput" class="text-[var(--muted-foreground)]">帳戶總資金 (本地幣種)</label>
                <span id="capitalDisplay" class="font-mono tabular-nums font-semibold">100,000</span>
              </div>
              <input id="capitalInput" type="number" min="10000" step="10000" value="100000"
                class="w-full px-3 py-1.5 text-xs font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]" />
            </div>
            <div>
              <div class="flex justify-between text-xs mb-1">
                <label for="riskSlider" class="text-[var(--muted-foreground)]">單筆最大風險 (%)</label>
                <span id="riskDisplay" class="font-mono tabular-nums font-semibold text-[var(--primary)]">1.00%</span>
              </div>
              <input id="riskSlider" type="range" min="0.5" max="3.0" step="0.25" value="1.0" class="w-full accent-[var(--primary)]" />
            </div>
          </div>

          <div class="rounded-lg bg-[var(--background)] border border-[var(--border)] p-3 space-y-1.5 text-xs">
            <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">建議買入股數</span><span id="calcShares" class="font-mono font-bold tabular-nums">—</span></div>
            <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">所需倉位金額（佔比）</span><span id="calcPosVal" class="font-mono tabular-nums">—</span></div>
            <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">止蝕最大虧損</span><span id="calcMaxLoss" class="font-mono tabular-nums text-[var(--error)]">—</span></div>
            <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">目標預期利潤</span><span id="calcTargetProfit" class="font-mono tabular-nums text-[var(--success)]">—</span></div>
            <div class="flex justify-between border-t border-[var(--border)] pt-1.5"><span class="text-[var(--muted-foreground)]">2年總回報 / 獲利因子</span><span id="calc2YPerf" class="font-mono font-bold tabular-nums">—</span></div>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 2: Full 70-Stock Screener + S4 Multi-Factor + S5 Dip Radar -->
    <section id="tab-screener" class="tab-panel hidden space-y-4">
      <!-- S4 Multi-Factor Top 6 & S5 Oversold Dip Radar Strip -->
      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3.5 space-y-2">
          <div class="flex items-center justify-between text-xs">
            <span class="font-bold">S4 四維多因子強勢領跑（2年實測 +55.3% / PF 2.01）</span>
            <span class="text-[var(--muted-foreground)] font-mono">Trend·Mom·MR·Vol</span>
          </div>
          <div id="mfLeadersStrip" class="flex flex-wrap gap-1.5"></div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-3.5 space-y-2">
          <div class="flex items-center justify-between text-xs">
            <span class="font-bold">S5 超賣均值回歸雷達（2年勝率 69.4% / 回撤 -7.7%）</span>
            <span class="text-[var(--muted-foreground)] font-mono">RSI&lt;32 + 布林下軌</span>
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
              <option value="ALL">全部市場</option>
              <option value="US">美股 (US)</option>
              <option value="HK">港股 (HK)</option>
            </select>
            <select id="priceFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
              <option value="ALL">全部股價</option>
              <option value="LT100">$100 以下 (細/中低價)</option>
              <option value="US_LT100">美股 $100 以下</option>
              <option value="GE100">$100 以上</option>
            </select>
            <select id="sectorFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
              <option value="ALL">全部板塊</option>
            </select>
            <select id="statusFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
              <option value="ALL">全部狀態</option>
              <option value="PASS">趨勢達標</option>
              <option value="MF_HIGH">S4 四維強勢 (&gt;=0.35)</option>
              <option value="DIP">S5 超賣反彈雷達</option>
              <option value="NEARMISS">準達標</option>
              <option value="FAIL">未達標</option>
            </select>
          </div>
          <span id="tableCount" class="text-xs text-[var(--muted-foreground)]"></span>
        </div>

        <div class="overflow-x-auto">
          <table class="w-full text-xs text-left border-collapse min-w-[1040px]">
            <thead>
              <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
                <th class="py-2.5 px-2 cursor-pointer hover:text-[var(--foreground)]" data-sort="s">代號 / 名稱</th>
                <th class="py-2.5 px-2">市場</th>
                <th class="py-2.5 px-2">狀態</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="c">現價</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="mf">S4四維分</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="rsi">RSI14/抄底</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="p50">距MA50</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="p52">距52週高</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="mc">市值(億)</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="tr">2年筆數</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="wr">2年勝率</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="sh">2年夏普</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="dd">最大回撤</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="ret">2年回報</th>
                <th class="py-2.5 px-2 text-right cursor-pointer hover:text-[var(--foreground)]" data-sort="pf">獲利因子</th>
              </tr>
            </thead>
            <tbody id="screenerBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 3: 2-Year Backtest Leaderboard & Trade Log -->
    <section id="tab-backtest" class="tab-panel hidden space-y-4">
      <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
          <div class="flex items-center justify-between">
            <h3 class="text-sm font-bold">達標股 2 年回測 Top 6（按夏普排序）</h3>
            <span class="text-xs text-[var(--muted-foreground)]">點擊查看逐筆紀錄</span>
          </div>
          <div id="btPassLeaders" class="space-y-2"></div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
          <div class="flex items-center justify-between">
            <h3 class="text-sm font-bold">全名單 2 年策略總榜 Top 8（含 $100 以下黑馬）</h3>
            <span class="text-xs text-[var(--muted-foreground)]">點擊查看逐筆紀錄</span>
          </div>
          <div id="btAllLeaders" class="space-y-2"></div>
        </div>
      </div>

      <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 id="btLogTitle" class="text-sm font-bold">逐筆交易明細</h3>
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
                <th class="py-2 px-2 text-right">損益 (PnL)</th>
                <th class="py-2 px-2 text-right">持倉日數</th>
                <th class="py-2 px-2">出場原因</th>
              </tr>
            </thead>
            <tbody id="btTradeBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- TAB 4: Catalysts & Risk Radar -->
    <section id="tab-catalysts" class="tab-panel hidden space-y-4">
      <div id="catalystGrid" class="grid grid-cols-1 lg:grid-cols-2 gap-4"></div>
    </section>

    <!-- TAB 5: Options Income Studio (20 Sub-$100 US Stocks) -->
    <section id="tab-options" class="tab-panel hidden space-y-4">
      <div id="optKpiStrip" class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5"></div>

      <!-- Interactive Options Income Simulator -->
      <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3.5">
          <div class="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <h3 class="text-sm font-bold">互動期權收金模擬器</h3>
            <span id="optExpBadge" class="text-xs font-mono px-2 py-0.5 rounded bg-[var(--secondary)]">2027-01-15 (43D)</span>
          </div>

          <div class="space-y-2.5 text-xs">
            <div>
              <label class="text-[var(--muted-foreground)] block mb-1">選擇標的（20 隻 &lt;$100 美股）</label>
              <select id="optSymbolSelect" class="w-full px-2.5 py-1.5 font-mono rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]"></select>
            </div>
            <div>
              <label class="text-[var(--muted-foreground)] block mb-1">期權收金策略模式</label>
              <select id="optModeSelect" class="w-full px-2.5 py-1.5 rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="RECOMMENDED">系統推薦策略（VRP×多因子×正EV自動配對）</option>
                <option value="BCS">Bull Call Debit Spread (買方價差・賺多過蝕)</option>
                <option value="CSP">Cash-Secured Put (賣出認沽 / Wheel)</option>
                <option value="PCS">Bull Put Spread (牛市認沽價差・控險)</option>
                <option value="IC">Iron Condor (鐵鷹價差・高VRP收租)</option>
                <option value="CC">Covered Call (備兌認購・持股收租)</option>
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

        <!-- 20-Stock Options Matrix -->
        <div class="lg:col-span-2 bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3 min-w-0">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <select id="optTierFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="ALL">全部分層 (20)</option>
                <option value="TIER_1">Tier 1 首選收金</option>
                <option value="TIER_2">Tier 2 價差控險</option>
                <option value="TIER_3">Tier 3 慎入 / 跨業績</option>
              </select>
              <select id="optStratFilter" class="px-2.5 py-1.5 text-xs rounded-lg bg-[var(--background)] border border-[var(--border)] text-[var(--foreground)]">
                <option value="ALL">全部策略</option>
                <option value="Bull Call">Bull Call Debit (賺多過蝕)</option>
                <option value="Cash-Secured">Cash-Secured Put (Wheel)</option>
                <option value="Iron Condor">Iron Condor (鐵鷹)</option>
                <option value="Bull Put">Bull Put Spread (牛市價差)</option>
              </select>
            </div>
            <span class="text-xs text-[var(--muted-foreground)]">點擊任意行載入左側模擬器</span>
          </div>

          <div class="overflow-x-auto">
            <table class="w-full text-xs text-left border-collapse min-w-[780px]">
              <thead>
                <tr class="border-b border-[var(--border)] text-[var(--muted-foreground)]">
                  <th class="py-2 px-2">分層</th>
                  <th class="py-2 px-2">代號 / 現價</th>
                  <th class="py-2 px-2">推薦策略與合約</th>
                  <th class="py-2 px-2 text-right">IV (VRP)</th>
                  <th class="py-2 px-2 text-right">最高利潤/收金</th>
                  <th class="py-2 px-2 text-right">擔保/最大風險</th>
                  <th class="py-2 px-2 text-right">賺賠比 R:R</th>
                  <th class="py-2 px-2 text-right">管理 EV</th>
                  <th class="py-2 px-2 text-right">勝率 POP</th>
                  <th class="py-2 px-2 text-center">跨業績</th>
                </tr>
              </thead>
              <tbody id="optTableBody" class="divide-y divide-[var(--border)] font-mono tabular-nums"></tbody>
            </table>
          </div>
        </div>
      </div>
    </section>

  </div>

  <script>
    const DATA = __DASHBOARD_JSON__;
    const ROWS = DATA.rows;
    const SERIES = DATA.series;
    const EQUITY = DATA.equity;
    const TRADES = DATA.trades;
    const CATALYSTS = DATA.catalysts;
    const OPTIONS = DATA.options || [];

    let selectedSymbol = "JNJ";
    let selectedBtSymbol = "JNJ";
    let chartMode = "price";
    let sortKey = "sh";
    let sortAsc = false;
    let hoverIdx = -1;

    function fmt(v, d = 2) {
      if (v === null || v === undefined || Number.isNaN(v)) return "N/A";
      return Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
    }

    function statusMeta(st) {
      if (st === "PASS") return { text: "達標", cls: "bg-[var(--secondary)] text-[var(--success)] border border-[var(--border)]", dot: "var(--success)" };
      if (st === "NEARMISS") return { text: "準達標", cls: "bg-[var(--secondary)] text-[var(--warning)] border border-[var(--border)]", dot: "var(--warning)" };
      return { text: "未達標", cls: "bg-[var(--secondary)] text-[var(--error)] border border-[var(--border)]", dot: "var(--error)" };
    }

    // KPI Cards
    function renderKPIs() {
      const usCnt = ROWS.filter(r => r.m === "US").length;
      const hkCnt = ROWS.filter(r => r.m === "HK").length;
      const usSub100 = ROWS.filter(r => r.m === "US" && r.c < 100);
      const passed = ROWS.filter(r => r.st === "PASS");
      const near = ROWS.filter(r => r.st === "NEARMISS");
      const fail = ROWS.filter(r => r.st === "FAIL");
      const topPass = [...passed].sort((a, b) => b.sh - a.sh)[0];
      const topAll = [...ROWS].sort((a, b) => b.sh - a.sh)[0];
      const topSub100 = [...usSub100].sort((a, b) => b.sh - a.sh)[0];

      document.getElementById("mainHeading").textContent = `機構級 ${ROWS.length} 股量化投研儀表板`;
      document.getElementById("subHeading").textContent =
        `${ROWS.length} 隻機構核心持倉（${usCnt} 美股含 ${usSub100.length} 隻 <$100 + ${hkCnt} 港股）· 市值 10–100,000 億 · Close > MA50 > MA150 > MA200 · 2 年完整策略驗證`;

      const passSub100 = passed.filter(r => r.c < 100).sort((a, b) => b.sh - a.sh);
      const topMf = [...ROWS].filter(r => r.mf !== null && r.mf !== undefined).sort((a, b) => b.mf - a.mf)[0];
      const dipList = ROWS.filter(r => r.dip && r.dip !== "NONE");

      document.getElementById("kpiStrip").innerHTML = `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>${ROWS.length} 股機構名單廣度</span><span class="font-mono">${usCnt} US / ${hkCnt} HK</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold tabular-nums">${passed.length} 達標</span>
            <span class="text-xs font-semibold text-[var(--success)]">${((passed.length / ROWS.length) * 100).toFixed(1)}%</span>
          </div>
          <div class="mt-2 flex items-center gap-2.5 text-xs text-[var(--muted-foreground)]">
            <span>達標 ${passed.length}</span>·<span>準達標 ${near.length}</span>·<span>未達 ${fail.length}</span>
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>達標股 2 年夏普冠軍</span><span class="px-1.5 py-0.5 rounded bg-[var(--secondary)] text-[var(--success)] font-semibold">PASS</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono">${topPass.s}</span>
            <span class="text-xs font-mono text-[var(--success)]">+${topPass.ret.toFixed(1)}% (2Y)</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono">
            夏普 ${topPass.sh.toFixed(2)} · 勝率 ${topPass.wr.toFixed(1)}% · PF ${topPass.pf.toFixed(2)}
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>美股 &lt;$100 2 年回測王</span><span class="font-mono">共 ${usSub100.length} 隻 &lt;$100</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono">${topSub100.s}</span>
            <span class="text-xs font-mono text-[var(--success)]">+${topSub100.ret.toFixed(1)}% ($${topSub100.c})</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono">
            夏普 ${topSub100.sh.toFixed(2)} · 勝率 ${topSub100.wr.toFixed(1)}% · PF ${topSub100.pf.toFixed(2)}
          </div>
        </div>

        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="flex items-center justify-between text-xs text-[var(--muted-foreground)]">
            <span>S4 四維強勢 &amp; S5 超賣雷達</span><span class="px-1.5 py-0.5 rounded bg-[var(--secondary)] text-[var(--success)] font-semibold">${dipList.length} 抄底訊號</span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="text-base font-bold font-mono truncate">${topMf ? `${topMf.s} (MF ${topMf.mf >= 0 ? '+' : ''}${fmt(topMf.mf, 2)})` : passSub100.map(x => x.s).join(' · ')}</span>
          </div>
          <div class="mt-2 text-xs text-[var(--muted-foreground)] font-mono truncate">
            抄底雷達：${dipList.length ? dipList.map(x => `${x.s}(RSI ${x.rsi})`).slice(0, 4).join(' · ') : '目前無極端超賣'}
          </div>
        </div>`;
    }

    // Sector Breadth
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
      Object.keys(map).sort().forEach(sec => {
        const opt = document.createElement("option");
        opt.value = sec;
        opt.textContent = sec;
        secSel.appendChild(opt);
      });
    }

    // Tabs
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

    // Chart mode toggle
    function setChartMode(mode) {
      chartMode = mode;
      hoverIdx = -1;
      document.getElementById("chartTooltip").classList.add("hidden");
      const pBtn = document.getElementById("modePrice");
      const eBtn = document.getElementById("modeEquity");
      pBtn.className = "px-2.5 py-1 rounded-md font-semibold " + (mode === "price" ? "bg-[var(--primary)] text-[var(--primary-foreground)]" : "text-[var(--muted-foreground)]");
      eBtn.className = "px-2.5 py-1 rounded-md font-semibold " + (mode === "equity" ? "bg-[var(--primary)] text-[var(--primary-foreground)]" : "text-[var(--muted-foreground)]");
      document.getElementById("levelsToggleWrap").style.display = mode === "price" ? "inline-flex" : "none";
      updateLegend();
      drawChart();
    }
    document.getElementById("modePrice").addEventListener("click", () => setChartMode("price"));
    document.getElementById("modeEquity").addEventListener("click", () => setChartMode("equity"));

    function updateLegend() {
      const el = document.getElementById("legendRow");
      if (chartMode === "price") {
        el.innerHTML = `
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-1)"></span>收市價</span>
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-2)"></span>MA50</span>
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-3)"></span>MA150</span>
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-4)"></span>MA200</span>`;
      } else {
        el.innerHTML = `
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block" style="background:var(--chart-1)"></span>2年策略淨值 (起始 100,000)</span>
          <span class="inline-flex items-center gap-1.5"><span class="w-3 h-0.5 inline-block border-t border-dashed" style="border-color:var(--muted-foreground)"></span>保本線 (100,000)</span>`;
      }
    }

    // Symbol Pills (14 PASS + Top 6 2Y Sharpe) & Dropdown (all 50)
    function initSelectors() {
      const sel = document.getElementById("symbolSelect");
      const btSel = document.getElementById("btSymbolSelect");
      const sorted = [...ROWS].sort((a, b) => (a.st === "PASS" ? -1 : 1) - (b.st === "PASS" ? -1 : 1) || b.sh - a.sh);
      sorted.forEach(r => {
        const label = `${r.s} · ${r.n} (${r.st === 'PASS' ? '達標' : r.st === 'NEARMISS' ? '準達標' : '未達'}) [2Y夏普 ${r.sh.toFixed(2)}]`;
        sel.add(new Option(label, r.s));
        btSel.add(new Option(label, r.s));
      });
      sel.value = selectedSymbol;
      btSel.value = selectedBtSymbol;
      sel.addEventListener("change", () => selectStock(sel.value));
      btSel.addEventListener("change", () => { selectedBtSymbol = btSel.value; renderTradeLog(); });
      renderPills();
    }

    function renderPills() {
      const passList = ROWS.filter(r => r.st === "PASS").sort((a, b) => b.sh - a.sh);
      const topNonPass = ROWS.filter(r => r.st !== "PASS").sort((a, b) => b.sh - a.sh).slice(0, 4);
      const featured = [...passList, ...topNonPass];
      const wrap = document.getElementById("symbolPills");
      wrap.innerHTML = "";
      featured.forEach(item => {
        const active = item.s === selectedSymbol;
        const sm = statusMeta(item.st);
        const btn = document.createElement("button");
        btn.className = "px-2 py-1 text-xs font-mono rounded-lg border transition-colors inline-flex items-center gap-1.5 " +
          (active ? "bg-[var(--primary)] text-[var(--primary-foreground)] border-transparent font-bold" : "bg-[var(--background)] text-[var(--foreground)] border-[var(--border)] hover:bg-[var(--secondary)]");
        btn.innerHTML = `<span class="w-1.5 h-1.5 rounded-full" style="background:${active ? 'currentColor' : sm.dot}"></span>${item.s}`;
        btn.addEventListener("click", () => selectStock(item.s));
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
      const r = ROWS.find(x => x.s === selectedSymbol);
      const sm = statusMeta(r.st);
      const curr = r.m === "HK" ? "HKD" : "USD";

      document.getElementById("chartTitle").textContent = r.s;
      document.getElementById("chartName").textContent = `${r.n} (${r.m})`;
      const badge = document.getElementById("chartBadge");
      badge.textContent = sm.text;
      badge.className = "px-2 py-0.5 text-xs font-semibold rounded-full " + sm.cls;
      document.getElementById("chartSector").textContent = r.sec;

      document.getElementById("chartMeta").textContent =
        `收市 ${curr} ${fmt(r.c)} · MA50 ${fmt(r.m50)} · MA150 ${fmt(r.m150)} · MA200 ${fmt(r.m200)} · 距MA50 ${r.p50 > 0 ? '+' : ''}${fmt(r.p50)}% · 距52週高 ${fmt(r.p52)}%`;

      const diag = document.getElementById("diagBanner");
      if (r.st === "PASS") {
        diag.innerHTML = `<span class="font-semibold text-[var(--success)]">達標確認：</span>市值 ${fmt(r.mc, 1)} 億 · 20日均成交額 ${fmt(r.tv, 2)} 億 · PE ${r.pe ? fmt(r.pe, 1)+'x' : 'N/A'} · ROE ${r.roe !== null ? fmt(r.roe, 1)+'%' : 'N/A'} · 營收增速 ${r.rg !== null ? fmt(r.rg, 1)+'%' : 'N/A'}`;
      } else {
        diag.innerHTML = `<span class="font-semibold text-[var(--warning)]">篩選未達標原因：</span>${r.f}（市值 ${fmt(r.mc, 1)} 億 · 20日成交額 ${fmt(r.tv, 2)} 億）`;
      }

      document.getElementById("planSymbolTag").textContent = `${r.s} (${curr})`;
      document.getElementById("btMiniTrades").textContent = `${r.tr} 筆`;
      document.getElementById("btMiniWr").textContent = `${fmt(r.wr, 1)}%`;
      const shEl = document.getElementById("btMiniSh");
      shEl.textContent = fmt(r.sh, 2);
      shEl.className = "font-bold mt-0.5 " + (r.sh >= 0.4 ? "text-[var(--success)]" : r.sh < 0 ? "text-[var(--error)]" : "");
      document.getElementById("btMiniDd").textContent = `${fmt(r.dd, 1)}%`;

      const entry = r.en || r.c;
      const stop = r.sl || Number((r.c * 0.94).toFixed(2));
      const target = r.tg || Number((entry + 2.5 * (entry - stop)).toFixed(2));
      document.getElementById("lvlEntry").textContent = fmt(entry);
      document.getElementById("lvlTarget").textContent = fmt(target);
      document.getElementById("lvlStop").textContent = fmt(stop);

      const capital = Math.max(1000, Number(document.getElementById("capitalInput").value) || 100000);
      const riskPct = Number(document.getElementById("riskSlider").value) || 1.0;
      document.getElementById("capitalDisplay").textContent = `${curr} ${fmt(capital, 0)}`;
      document.getElementById("riskDisplay").textContent = `${riskPct.toFixed(2)}%`;

      const riskBudget = capital * (riskPct / 100);
      const riskPerShare = Math.max(0.01, entry - stop);
      const shares = Math.min(Math.floor(riskBudget / riskPerShare), Math.floor(capital / entry));
      const posVal = shares * entry;
      document.getElementById("calcShares").textContent = `${shares.toLocaleString()} 股`;
      document.getElementById("calcPosVal").textContent = `${curr} ${fmt(posVal, 0)} (${((posVal / capital) * 100).toFixed(1)}%)`;
      document.getElementById("calcMaxLoss").textContent = `-${curr} ${fmt(shares * riskPerShare, 0)}`;
      document.getElementById("calcTargetProfit").textContent = `+${curr} ${fmt(shares * Math.max(0, target - entry), 0)}`;
      document.getElementById("calc2YPerf").textContent = `${r.ret >= 0 ? '+' : ''}${fmt(r.ret, 1)}% / PF ${fmt(r.pf, 2)}`;
    }

    document.getElementById("capitalInput").addEventListener("input", updateOverviewPanel);
    document.getElementById("riskSlider").addEventListener("input", updateOverviewPanel);
    document.getElementById("toggleLevels").addEventListener("change", drawChart);

    // Canvas Rendering (Price+MA OR 2Y Equity Curve)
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
      const row = ROWS.find(x => x.s === selectedSymbol);

      if (chartMode === "equity") {
        const eq = EQUITY[selectedSymbol];
        if (!eq || !eq.length) return;
        const vals = eq.map(p => p.v);
        let minV = Math.min(...vals, 100000);
        let maxV = Math.max(...vals, 100000);
        const span = Math.max(1000, maxV - minV);
        minV -= span * 0.08;
        maxV += span * 0.08;
        const xFor = i => pad.left + (i / Math.max(1, eq.length - 1)) * plotW;
        const yFor = val => pad.top + ((maxV - val) / (maxV - minV)) * plotH;

        ctx.font = "12px ui-monospace, SFMono-Regular, Menlo, monospace";
        for (let g = 0; g <= 4; g++) {
          const val = minV + (g / 4) * (maxV - minV);
          const y = yFor(val);
          ctx.strokeStyle = colors.border;
          ctx.globalAlpha = 0.45;
          ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(W - pad.right, y); ctx.stroke();
          ctx.globalAlpha = 1;
          ctx.fillStyle = colors.muted;
          ctx.textAlign = "left"; ctx.textBaseline = "middle";
          ctx.fillText((val / 1000).toFixed(0) + "k", W - pad.right + 6, y);
        }

        // Baseline 100k
        const yBase = yFor(100000);
        ctx.save();
        ctx.strokeStyle = colors.muted;
        ctx.setLineDash([4, 4]);
        ctx.beginPath(); ctx.moveTo(pad.left, yBase); ctx.lineTo(W - pad.right, yBase); ctx.stroke();
        ctx.restore();

        // Area + Line
        ctx.save();
        ctx.strokeStyle = row.ret >= 0 ? colors.success : colors.error;
        ctx.lineWidth = 2.4;
        ctx.beginPath();
        eq.forEach((pt, idx) => {
          const x = xFor(idx), y = yFor(pt.v);
          if (idx === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        });
        ctx.stroke();
        ctx.restore();

        // X ticks
        ctx.textAlign = "center"; ctx.textBaseline = "top"; ctx.fillStyle = colors.muted;
        const step = Math.max(1, Math.floor(eq.length / 6));
        for (let i = 0; i < eq.length; i += step) ctx.fillText(eq[i].d.slice(2), xFor(i), H - pad.bottom + 8);

        if (hoverIdx >= 0 && hoverIdx < eq.length) {
          const x = xFor(hoverIdx), y = yFor(eq[hoverIdx].v);
          ctx.save();
          ctx.strokeStyle = colors.muted; ctx.setLineDash([3, 3]);
          ctx.beginPath(); ctx.moveTo(x, pad.top); ctx.lineTo(x, H - pad.bottom); ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = row.ret >= 0 ? colors.success : colors.error;
          ctx.beginPath(); ctx.arc(x, y, 4.5, 0, Math.PI * 2); ctx.fill();
          ctx.restore();
        }
        return;
      }

      // Price + MA mode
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
          { y: row.en, color: colors.primary, label: `進場 ${fmt(row.en)}` },
          { y: row.sl, color: colors.error, label: `止蝕 ${fmt(row.sl)}` }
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

      if (hoverIdx >= 0 && hoverIdx < series.d.length) {
        const x = xFor(hoverIdx), y = yFor(series.c[hoverIdx]);
        ctx.save(); ctx.strokeStyle = colors.muted; ctx.setLineDash([3, 3]);
        ctx.beginPath(); ctx.moveTo(x, pad.top); ctx.lineTo(x, H - pad.bottom); ctx.stroke();
        ctx.setLineDash([]); ctx.fillStyle = colors.c1;
        ctx.beginPath(); ctx.arc(x, y, 4.5, 0, Math.PI * 2); ctx.fill(); ctx.restore();
      }
    }

    canvas.addEventListener("mousemove", e => {
      const rect = canvas.getBoundingClientRect();
      const padLeft = 12, padRight = 68;
      const plotW = rect.width - padLeft - padRight;
      const relX = Math.max(0, Math.min(plotW, e.clientX - rect.left - padLeft));
      const tip = document.getElementById("chartTooltip");
      if (chartMode === "equity") {
        const eq = EQUITY[selectedSymbol];
        if (!eq || !eq.length) return;
        hoverIdx = Math.round((relX / plotW) * (eq.length - 1));
        const pt = eq[hoverIdx];
        const chg = ((pt.v / 100000 - 1) * 100).toFixed(2);
        tip.classList.remove("hidden");
        tip.innerHTML = `<div class="font-bold">${selectedSymbol} · ${pt.d}</div><div>淨值: ${fmt(pt.v, 0)} (${chg >= 0 ? '+' : ''}${chg}%)</div>`;
      } else {
        const s = SERIES[selectedSymbol];
        if (!s) return;
        hoverIdx = Math.round((relX / plotW) * (s.d.length - 1));
        tip.classList.remove("hidden");
        tip.innerHTML = `<div class="font-bold mb-0.5">${selectedSymbol} · 2026-${s.d[hoverIdx]}</div><div>Close: ${fmt(s.c[hoverIdx])}</div><div>MA50 : ${fmt(s.m50[hoverIdx])}</div><div>MA150: ${fmt(s.m150[hoverIdx])}</div><div>MA200: ${fmt(s.m200[hoverIdx])}</div>`;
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

    // TAB 2: Screener + S4/S5 Strips + 2Y Table
    function renderMfAndDipStrips() {
      const mfWrap = document.getElementById("mfLeadersStrip");
      const dipWrap = document.getElementById("dipRadarStrip");
      if (!mfWrap || !dipWrap) return;
      mfWrap.innerHTML = "";
      dipWrap.innerHTML = "";

      const topMf = [...ROWS].filter(r => r.mf !== null && r.mf !== undefined).sort((a, b) => b.mf - a.mf).slice(0, 8);
      topMf.forEach(r => {
        const btn = document.createElement("button");
        btn.className = "px-2 py-1 rounded-md text-xs font-mono bg-[var(--background)] border border-[var(--border)] hover:bg-[var(--secondary)] flex items-center gap-1.5";
        btn.innerHTML = `<span class="font-bold">${r.s}</span><span class="${r.mf >= 0.35 ? 'text-[var(--success)] font-semibold' : 'text-[var(--muted-foreground)]'}">${r.mf >= 0 ? '+' : ''}${fmt(r.mf, 2)}</span>`;
        btn.addEventListener("click", () => { selectStock(r.s); setTab("overview"); });
        mfWrap.appendChild(btn);
      });

      const dips = ROWS.filter(r => r.dip && r.dip !== "NONE").sort((a, b) => (a.rsi ?? 99) - (b.rsi ?? 99));
      if (!dips.length) {
        dipWrap.innerHTML = `<span class="text-xs text-[var(--muted-foreground)]">今日全名單暫無 RSI &lt; 38 貼近布林下軌之超賣標的（市場未見恐慌性超跌）。</span>`;
      } else {
        dips.forEach(r => {
          const isBuy = r.dip === "OVERSOLD_BUY";
          const btn = document.createElement("button");
          btn.className = "px-2 py-1 rounded-md text-xs font-mono bg-[var(--background)] border border-[var(--border)] hover:bg-[var(--secondary)] flex items-center gap-1.5";
          btn.innerHTML = `<span class="font-bold">${r.s}</span><span class="${isBuy ? 'text-[var(--success)] font-bold' : 'text-[var(--warning)]'}">${isBuy ? '超賣買點' : '超賣觀察'}</span><span class="text-[var(--muted-foreground)]">RSI ${fmt(r.rsi, 1)}</span>`;
          btn.addEventListener("click", () => { selectStock(r.s); setTab("overview"); });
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
        if (px === "LT100" && !(r.c < 100)) return false;
        if (px === "US_LT100" && !(r.m === "US" && r.c < 100)) return false;
        if (px === "GE100" && !(r.c >= 100)) return false;
        if (sec !== "ALL" && r.sec !== sec) return false;
        if (st === "MF_HIGH" && !((r.mf ?? -9) >= 0.35)) return false;
        else if (st === "DIP" && !(r.dip && r.dip !== "NONE")) return false;
        else if (st !== "ALL" && st !== "MF_HIGH" && st !== "DIP" && r.st !== st) return false;
        if (q && !(r.s.toLowerCase().includes(q) || r.n.toLowerCase().includes(q) || r.sec.toLowerCase().includes(q))) return false;
        return true;
      });

      list.sort((a, b) => {
        const av = a[sortKey] ?? -999999, bv = b[sortKey] ?? -999999;
        if (typeof av === "string") return sortAsc ? av.localeCompare(bv) : bv.localeCompare(av);
        return sortAsc ? av - bv : bv - av;
      });

      document.getElementById("tableCount").textContent = `顯示 ${list.length} / ${ROWS.length} 隻 · 點擊行跳轉圖表`;
      const tbody = document.getElementById("screenerBody");
      tbody.innerHTML = "";
      list.forEach(r => {
        const sm = statusMeta(r.st);
        const mfVal = r.mf ?? 0;
        const dipBadge = r.dip === "OVERSOLD_BUY"
          ? '<span class="ml-1 px-1 py-0.5 rounded text-[10px] font-sans bg-[var(--secondary)] text-[var(--success)] font-bold">超賣買點</span>'
          : r.dip === "DIP_WATCH"
          ? '<span class="ml-1 px-1 py-0.5 rounded text-[10px] font-sans bg-[var(--secondary)] text-[var(--warning)]">觀察</span>'
          : '';
        const tr = document.createElement("tr");
        tr.className = "hover:bg-[var(--secondary)] cursor-pointer transition-colors";
        tr.innerHTML = `
          <td class="py-2 px-2 font-bold">${r.s}<div class="text-xs font-sans font-normal text-[var(--muted-foreground)]">${r.n} · ${r.sec}</div></td>
          <td class="py-2 px-2">${r.m}</td>
          <td class="py-2 px-2"><span class="px-2 py-0.5 rounded-full text-xs font-sans font-semibold ${sm.cls}">${sm.text}</span></td>
          <td class="py-2 px-2 text-right font-semibold">${fmt(r.c)}</td>
          <td class="py-2 px-2 text-right font-bold ${mfVal >= 0.35 ? 'text-[var(--success)]' : mfVal < 0 ? 'text-[var(--error)]' : ''}">${mfVal >= 0 ? '+' : ''}${fmt(mfVal, 2)}</td>
          <td class="py-2 px-2 text-right">${r.rsi !== null && r.rsi !== undefined ? fmt(r.rsi, 1) : '—'}${dipBadge}</td>
          <td class="py-2 px-2 text-right ${r.p50 >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${r.p50 > 0 ? '+' : ''}${fmt(r.p50)}%</td>
          <td class="py-2 px-2 text-right">${fmt(r.p52)}%</td>
          <td class="py-2 px-2 text-right">${fmt(r.mc, 0)}</td>
          <td class="py-2 px-2 text-right">${r.tr}</td>
          <td class="py-2 px-2 text-right">${fmt(r.wr, 1)}%</td>
          <td class="py-2 px-2 text-right font-semibold ${r.sh >= 0.4 ? 'text-[var(--success)]' : r.sh < 0 ? 'text-[var(--error)]' : ''}">${fmt(r.sh, 2)}</td>
          <td class="py-2 px-2 text-right text-[var(--error)]">${fmt(r.dd, 1)}%</td>
          <td class="py-2 px-2 text-right font-semibold ${r.ret >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${r.ret >= 0 ? '+' : ''}${fmt(r.ret, 1)}%</td>
          <td class="py-2 px-2 text-right">${fmt(r.pf, 2)}</td>`;
        tr.addEventListener("click", () => { selectStock(r.s); setTab("overview"); });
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

    // TAB 3: Backtest Leaderboards & Full 2Y Trade Log
    function renderLeaderRow(r) {
      const sm = statusMeta(r.st);
      const div = document.createElement("div");
      div.className = "flex items-center justify-between gap-2 p-2.5 rounded-lg bg-[var(--background)] border border-[var(--border)] hover:bg-[var(--secondary)] cursor-pointer text-xs";
      div.innerHTML = `
        <div class="min-w-0">
          <div class="flex items-center gap-1.5">
            <span class="font-mono font-bold">${r.s}</span>
            <span class="text-[var(--muted-foreground)] truncate">${r.n}</span>
            <span class="px-1.5 py-0.5 rounded-full text-xs ${sm.cls}">${sm.text}</span>
          </div>
          <div class="text-[var(--muted-foreground)] font-mono mt-0.5">${r.tr} 筆 · 勝率 ${fmt(r.wr, 1)}% · 回撤 ${fmt(r.dd, 1)}% · PF ${fmt(r.pf, 2)}</div>
        </div>
        <div class="text-right font-mono shrink-0">
          <div class="font-bold text-[var(--success)]">夏普 ${fmt(r.sh, 2)}</div>
          <div class="${r.ret >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${r.ret >= 0 ? '+' : ''}${fmt(r.ret, 1)}%</div>
        </div>`;
      div.addEventListener("click", () => {
        selectedBtSymbol = r.s;
        document.getElementById("btSymbolSelect").value = r.s;
        renderTradeLog();
      });
      return div;
    }

    function renderBacktestLeaders() {
      const pWrap = document.getElementById("btPassLeaders");
      const aWrap = document.getElementById("btAllLeaders");
      pWrap.innerHTML = ""; aWrap.innerHTML = "";
      ROWS.filter(r => r.st === "PASS").sort((a, b) => b.sh - a.sh).slice(0, 8).forEach(r => pWrap.appendChild(renderLeaderRow(r)));
      [...ROWS].sort((a, b) => b.sh - a.sh).slice(0, 8).forEach(r => aWrap.appendChild(renderLeaderRow(r)));
      renderTradeLog();
    }

    function renderTradeLog() {
      const r = ROWS.find(x => x.s === selectedBtSymbol);
      const list = TRADES[selectedBtSymbol] || [];
      document.getElementById("btLogTitle").textContent = `${r.s} (${r.n}) — 最近 2 年逐筆回測明細`;
      document.getElementById("btLogSub").textContent =
        `回測期 ${r.b0 || '2024-11'} 至 ${r.b1 || '2026-12'} · 共 ${r.tr} 筆交易 · 勝率 ${fmt(r.wr, 1)}% · 總回報 ${r.ret >= 0 ? '+' : ''}${fmt(r.ret, 2)}% · 夏普 ${fmt(r.sh, 2)} · 最大回撤 ${fmt(r.dd, 2)}%`;

      const tbody = document.getElementById("btTradeBody");
      tbody.innerHTML = "";
      if (!list.length) {
        tbody.innerHTML = `<tr><td colspan="9" class="py-4 text-center text-[var(--muted-foreground)] font-sans">該標的於最近 2 年內無觸發進場條件之交易紀錄</td></tr>`;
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
          <td class="py-2 px-2 text-right ${pos ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${pos ? '+' : ''}${fmt(t.pnl)}</td>
          <td class="py-2 px-2 text-right">${t.days}d</td>
          <td class="py-2 px-2 text-[var(--muted-foreground)]">${t.reason}</td>`;
        tbody.appendChild(tr);
      });
    }

    // TAB 4: Catalysts
    function renderCatalysts() {
      const grid = document.getElementById("catalystGrid");
      grid.innerHTML = "";
      CATALYSTS.forEach(c => {
        const row = ROWS.find(x => x.s === c.symbol);
        const sm = row ? statusMeta(row.st) : statusMeta("NEARMISS");
        const isHot = (c.risk_flags || []).some(f => f.includes("earnings_within_14d") || f.includes("ex_dividend_today"));
        const card = document.createElement("div");
        card.className = "bg-[var(--card)] border border-[var(--border)] rounded-xl p-4 space-y-3";
        card.innerHTML = `
          <div class="flex items-start justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="text-base font-bold font-mono">${c.symbol}</span>
              <span class="text-xs text-[var(--muted-foreground)]">${row ? row.n : ''}</span>
              <span class="px-2 py-0.5 text-xs font-semibold rounded-full ${sm.cls}">${sm.text}</span>
            </div>
            ${isHot ? '<span class="px-2 py-0.5 text-xs font-semibold rounded bg-[var(--secondary)] text-[var(--error)]">短期事件焦點</span>' : ''}
          </div>
          <div class="grid grid-cols-2 gap-2 text-xs">
            <div class="p-2 rounded bg-[var(--background)] border border-[var(--border)]">
              <div class="text-[var(--muted-foreground)]">下次業績公布日</div>
              <div class="font-mono font-bold mt-0.5">${c.earnings_date || '待公布'}</div>
            </div>
            <div class="p-2 rounded bg-[var(--background)] border border-[var(--border)]">
              <div class="text-[var(--muted-foreground)]">除淨日 / 股息</div>
              <div class="font-mono font-semibold mt-0.5">${c.ex_dividend_date || '—'} · ${c.dividend_amount || '—'}</div>
            </div>
          </div>
          <div class="flex flex-wrap gap-1.5">
            ${(c.risk_flags || []).map(f => `<span class="px-2 py-0.5 text-xs font-mono rounded bg-[var(--secondary)] text-[var(--muted-foreground)] border border-[var(--border)]">${f}</span>`).join("")}
          </div>
          <p class="text-xs leading-relaxed">${c.summary}</p>
          <ul class="space-y-1 text-xs text-[var(--muted-foreground)] list-disc pl-4">
            ${(c.major_news || []).map(n => `<li>${n}</li>`).join("")}
          </ul>`;
        grid.appendChild(card);
      });
    }

    // TAB 5: Options Income Studio
    let selectedOptSymbol = OPTIONS.length ? (OPTIONS.find(x => x.symbol === "BMY") || OPTIONS[0]).symbol : "";

    function tierBadge(t) {
      if (t === "TIER_1") return { txt: "T1 首選", cls: "bg-[var(--secondary)] text-[var(--success)] border border-[var(--border)]" };
      if (t === "TIER_2") return { txt: "T2 價差", cls: "bg-[var(--secondary)] text-[var(--warning)] border border-[var(--border)]" };
      return { txt: "T3 慎入", cls: "bg-[var(--secondary)] text-[var(--error)] border border-[var(--border)]" };
    }

    function initOptionsStudio() {
      if (!OPTIONS.length) return;
      const t1 = OPTIONS.filter(x => x.tier === "TIER_1");
      const earnRisk = OPTIONS.filter(x => x.earnings_before_exp);
      const asymPicks = OPTIONS.filter(x => x.primary_payoff_type === "DEBIT_ASYM" && !x.earnings_before_exp);
      const bestEv = [...OPTIONS].filter(x => !x.earnings_before_exp).sort((a, b) => (b.primary_ev_1c ?? -999) - (a.primary_ev_1c ?? -999))[0];

      document.getElementById("optKpiStrip").innerHTML = `
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">Tier 1 正 EV 優選標的</div>
          <div class="mt-1.5 text-2xl font-bold font-mono text-[var(--success)]">${t1.length} / ${OPTIONS.length} 隻</div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono">${t1.map(x => x.symbol).join(" · ") || "暫無達標"}</div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">最高正預期值 (Managed EV)</div>
          <div class="mt-1.5 flex items-baseline gap-2">
            <span class="text-2xl font-bold font-mono">${bestEv ? bestEv.symbol : "—"}</span>
            <span class="text-sm font-mono font-bold text-[var(--success)]">${bestEv ? `+$${fmt(bestEv.primary_ev_1c, 0)}/張` : ""}</span>
          </div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono">${bestEv ? `R:R ${fmt(bestEv.primary_rr_ratio, 2)}x · POP ${bestEv.primary_pop}%` : ""}</div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">賺多過蝕（買方牛市價差）</div>
          <div class="mt-1.5 text-2xl font-bold font-mono text-[var(--primary)]">${asymPicks.length} 隻觸發</div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono">${asymPicks.map(x => x.symbol).slice(0, 5).join(" · ") || "目前 IV 偏貴以賣方為主"}</div>
        </div>
        <div class="bg-[var(--card)] border border-[var(--border)] rounded-xl p-4">
          <div class="text-xs text-[var(--muted-foreground)]">跨業績地雷自動攔截</div>
          <div class="mt-1.5 text-2xl font-bold font-mono text-[var(--error)]">${earnRisk.length} 隻迴避</div>
          <div class="mt-1 text-xs text-[var(--muted-foreground)] font-mono">${earnRisk.map(x => x.symbol).join(" · ") || "無"}（勿跨財報開倉）</div>
        </div>`;

      const sel = document.getElementById("optSymbolSelect");
      sel.innerHTML = "";
      OPTIONS.forEach(o => {
        sel.add(new Option(`${o.symbol} ($${o.spot}) · ${o.tier} · ${o.rec_strategy}`, o.symbol));
      });
      sel.value = selectedOptSymbol;
      sel.addEventListener("change", () => { selectedOptSymbol = sel.value; updateOptSim(); });
      document.getElementById("optModeSelect").addEventListener("change", updateOptSim);
      document.getElementById("optContracts").addEventListener("input", updateOptSim);
      document.getElementById("optTierFilter").addEventListener("change", renderOptTable);
      document.getElementById("optStratFilter").addEventListener("change", renderOptTable);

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

      let legsHtml = "";
      let cr1 = o.primary_credit_1c, cap1 = o.primary_capital_1c, roc = o.primary_roc_pct, ann = o.primary_ann_yield_pct, pop = o.primary_pop, extra = "";
      const pill = (side, txt) => {
        const cls = side === "SELL"
          ? "bg-[var(--secondary)] text-[var(--error)] border border-[var(--border)]"
          : "bg-[var(--secondary)] text-[var(--success)] border border-[var(--border)]";
        return `<div class="flex items-center gap-1.5"><span class="px-1.5 py-0.5 rounded text-[11px] font-bold ${cls}">${side}</span><span>${txt}</span></div>`;
      };

      const effMode = mode === "RECOMMENDED"
        ? (o.rec_strategy.startsWith("Bull Call") ? "BCS" : o.rec_strategy.startsWith("Cash-Secured") ? "CSP" : o.rec_strategy.startsWith("Iron Condor") ? "IC" : o.rec_strategy.startsWith("Bull Put") ? "PCS" : "CSP")
        : mode;

      let rr = o.primary_rr_ratio ?? 0, ev1 = o.primary_ev_1c ?? 0, tp1 = o.primary_tp_1c ?? (cr1 * 0.5), sl1 = o.primary_sl_1c ?? cr1;
      let profitLbl = "即時落袋總期權金", riskLbl = "所需擔保 / 最大風險", ruleLbl = "50% 止盈 / 1.0x 止蝕";

      if (effMode === "BCS" && o.bcs) {
        const b = o.bcs;
        legsHtml = [
          pill("BUY", `${qty}張 ${o.expiry} $${b.long_strike} Call（買入主升腿）`),
          pill("SELL", `${qty}張 ${o.expiry} $${b.short_strike} Call（賣出降成本）`)
        ].join("");
        cr1 = b.max_profit_1c; cap1 = b.max_risk_1c; roc = b.roc_pct; ann = b.ann_yield_pct; pop = b.pop;
        rr = b.reward_risk_ratio; ev1 = b.managed_ev_1c; tp1 = b.managed_tp_1c; sl1 = b.managed_sl_1c;
        profitLbl = "最高潛在利潤（賺多過蝕）"; riskLbl = "淨付出成本（最大虧損）"; ruleLbl = "+75% 止盈 / -50% 止蝕";
        extra = `淨付 $${b.debit_per_share}/股 · 價差寬度 $${b.width} · 打和價 $${b.breakeven}`;
      } else if (effMode === "CSP") {
        legsHtml = pill("SELL", `${qty}張 ${o.expiry} $${o.csp.strike} Put @ $${o.csp.mid}（收期權金）`);
        cr1 = o.csp.credit_1c; cap1 = o.csp.collateral_1c; roc = o.csp.roc_pct; ann = o.csp.ann_yield_pct; pop = o.csp.pop;
        rr = o.csp.reward_risk_ratio ?? rr; ev1 = o.csp.managed_ev_1c ?? ev1; tp1 = o.csp.managed_tp_1c ?? (cr1 * 0.5); sl1 = o.csp.managed_sl_1c ?? cr1;
        extra = `打和價 $${o.csp.breakeven}（折讓 ${o.csp.buffer_pct}%）· 實務 2x ATR 風控風險約 $${fmt(o.csp.atr_risk_1c || cap1, 0)}`;
      } else if (effMode === "PCS" && o.pcs) {
        legsHtml = [
          pill("SELL", `${qty}張 ${o.expiry} $${o.pcs.short_strike} Put（主要收金）`),
          pill("BUY", `${qty}張 ${o.expiry} $${o.pcs.long_strike} Put（買保險鎖定最大虧損）`)
        ].join("");
        cr1 = o.pcs.credit_1c; cap1 = o.pcs.max_risk_1c; roc = o.pcs.roc_pct; ann = o.pcs.ann_yield_pct; pop = o.pcs.pop;
        rr = o.pcs.reward_risk_ratio ?? rr; ev1 = o.pcs.managed_ev_1c ?? ev1; tp1 = o.pcs.managed_tp_1c ?? (cr1 * 0.5); sl1 = o.pcs.managed_sl_1c ?? cr1;
        extra = `淨收 $${o.pcs.credit_per_share}/股（佔翼寬 ${o.pcs.credit_to_width_pct ?? '—'}%）· 打和價 $${o.pcs.breakeven}`;
      } else if (effMode === "IC" && o.iron_condor) {
        const ic = o.iron_condor;
        legsHtml = [
          pill("SELL", `${qty}張 ${o.expiry} $${ic.put_short} Put（賣下方收金）`),
          pill("BUY", `${qty}張 ${o.expiry} $${ic.put_long} Put（下方買保險）`),
          pill("SELL", `${qty}張 ${o.expiry} $${ic.call_short} Call（賣上方收金）`),
          pill("BUY", `${qty}張 ${o.expiry} $${ic.call_long} Call（上方買保險）`)
        ].join("");
        cr1 = ic.credit_1c; cap1 = ic.max_risk_1c; roc = ic.roc_pct; ann = ic.ann_yield_pct; pop = ic.pop;
        rr = ic.reward_risk_ratio ?? rr; ev1 = ic.managed_ev_1c ?? ev1; tp1 = ic.managed_tp_1c ?? (cr1 * 0.5); sl1 = ic.managed_sl_1c ?? cr1;
        extra = `獲利區間 ${ic.profit_range}（收金佔翼寬 ${ic.credit_to_width_pct ?? '—'}%）`;
      } else if (effMode === "CC" && o.covered_call) {
        const cc = o.covered_call;
        legsHtml = [
          pill("BUY", `持有 ${qty * 100} 股 ${o.symbol} 正股（現價 $${o.spot}）`),
          pill("SELL", `${qty}張 ${o.expiry} $${cc.strike} Call @ $${cc.mid}（收期權金）`)
        ].join("");
        cr1 = cc.credit_1c; cap1 = Math.round(o.spot * 100); roc = Number(((cr1 / cap1) * 100).toFixed(2)); ann = cc.ann_yield_pct; pop = Number(((1 - Math.abs(cc.delta)) * 100).toFixed(1));
        rr = Number((cr1 / Math.max(1, cap1 * 0.08)).toFixed(2)); ev1 = Number((cr1 * 0.35).toFixed(1)); tp1 = cr1 * 0.5; sl1 = cr1;
        extra = `若被行權每股額外賺取價差 $${fmt(Math.max(0, cc.strike - o.spot))}`;
      } else {
        legsHtml = pill("SELL", `${qty}張 ${o.expiry} $${o.csp.strike} Put @ $${o.csp.mid}`);
      }

      const totCr = cr1 * qty;
      const totCap = cap1 * qty;
      const totEv = ev1 * qty;
      const totTp = (tp1 * qty).toFixed(0);
      const totSl = (sl1 * qty).toFixed(0);

      document.getElementById("optSimOutput").innerHTML = `
        <div class="font-mono space-y-1.5 pb-2 border-b border-[var(--border)]">${legsHtml}</div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">${profitLbl}</span><span class="font-mono font-bold text-[var(--success)]">+$${fmt(totCr, 0)}</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">${riskLbl}</span><span class="font-mono font-semibold">$${fmt(totCap, 0)}</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">賺賠比 (R:R) / 管理預期值 (EV)</span><span class="font-mono font-bold ${ev1 > 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${fmt(rr, 2)}x / ${totEv >= 0 ? '+' : ''}$${fmt(totEv, 0)}</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">${o.dte}日回報 / 年化收益</span><span class="font-mono">${roc}% / ${ann}%</span></div>
        <div class="flex justify-between"><span class="text-[var(--muted-foreground)]">模型勝率 (POP) / IV (VRP)</span><span class="font-mono">${pop}% / ${o.iv_pct}% (${o.vrp_ratio}x)</span></div>
        <div class="flex justify-between border-t border-[var(--border)] pt-1.5"><span class="text-[var(--muted-foreground)]">${ruleLbl}</span><span class="font-mono">+$${totTp} / -$${totSl}</span></div>
        ${extra ? `<div class="text-[var(--muted-foreground)] pt-1">${extra}</div>` : ""}
        ${o.earnings_before_exp ? `<div class="text-[var(--error)] font-semibold pt-1">警告：此合約跨越業績公布日（${o.earnings_date || '期內'}），建議避開或改用業績前週期！</div>` : ""}`;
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
          clearLegs = `SELL $${ic.put_short}P / BUY $${ic.put_long}P + SELL $${ic.call_short}C / BUY $${ic.call_long}C`;
        } else if (o.rec_strategy.startsWith("Bull Put") && o.pcs) {
          clearLegs = `SELL $${o.pcs.short_strike}P / BUY $${o.pcs.long_strike}P`;
        } else {
          clearLegs = `SELL $${o.csp.strike}P @ $${o.csp.mid}`;
        }
        const rr = o.primary_rr_ratio ?? 0;
        const ev = o.primary_ev_1c ?? 0;
        const isAsym = o.primary_payoff_type === "DEBIT_ASYM";
        const tr = document.createElement("tr");
        tr.className = "hover:bg-[var(--secondary)] cursor-pointer transition-colors";
        tr.innerHTML = `
          <td class="py-2 px-2"><span class="px-2 py-0.5 rounded-full text-xs font-sans font-semibold ${tb.cls}">${tb.txt}</span></td>
          <td class="py-2 px-2 font-bold">${o.symbol}<div class="text-xs font-normal text-[var(--muted-foreground)]">$${fmt(o.spot)} · MF ${(o.mf_score ?? 0) >= 0 ? '+' : ''}${fmt(o.mf_score ?? 0, 2)}</div></td>
          <td class="py-2 px-2 font-sans"><div class="font-semibold ${isAsym ? 'text-[var(--primary)]' : ''}">${o.rec_strategy}</div><div class="text-xs font-mono text-[var(--muted-foreground)]">${clearLegs}</div></td>
          <td class="py-2 px-2 text-right">${o.iv_pct}%<div class="text-xs text-[var(--muted-foreground)]">${o.vrp_ratio}x</div></td>
          <td class="py-2 px-2 text-right font-bold text-[var(--success)]">+$${fmt(o.primary_credit_1c, 0)}</td>
          <td class="py-2 px-2 text-right">$${fmt(o.primary_capital_1c, 0)}</td>
          <td class="py-2 px-2 text-right font-bold ${rr >= 1.0 ? 'text-[var(--primary)]' : rr >= 0.4 ? 'text-[var(--success)]' : 'text-[var(--warning)]'}">${fmt(rr, 2)}x</td>
          <td class="py-2 px-2 text-right font-bold ${ev > 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}">${ev >= 0 ? '+' : ''}$${fmt(ev, 0)}</td>
          <td class="py-2 px-2 text-right">${fmt(o.primary_pop, 1)}%</td>
          <td class="py-2 px-2 text-center font-sans">${o.earnings_before_exp ? '<span class="text-[var(--error)] font-bold">有地雷</span>' : '<span class="text-[var(--success)]">安全</span>'}</td>`;
        tr.addEventListener("click", () => {
          selectedOptSymbol = o.symbol;
          document.getElementById("optSymbolSelect").value = o.symbol;
          document.getElementById("optModeSelect").value = "RECOMMENDED";
          updateOptSim();
        });
        tbody.appendChild(tr);
      });
    }

    // Boot
    renderKPIs();
    renderSectorBreadth();
    initSelectors();
    updateOverviewPanel();
    setChartMode("price");
    renderTable();
    renderBacktestLeaders();
    renderCatalysts();
    initOptionsStudio();
    setTab("options");
  </script>
</body>
</html>
"""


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

    bt_json = backtest_dir / f"backtest_{date_str}.json"
    bt_raw = safe_read_json(bt_json, default={}, logger=LOG).get("results", [])
    bt_map = {r["symbol"]: r for r in bt_raw}

    cat_json = catalysts_dir / f"catalysts_{date_str}.json"
    catalysts = safe_read_json(cat_json, default=[], logger=LOG)

    opt_json = Path(settings["_project_root"]) / "data" / "options" / f"options_income_{date_str}.json"
    options_data = safe_read_json(opt_json, default={}, logger=LOG).get("results", [])

    rows = []
    equity = {}
    trades = {}
    series = {}

    for _, r in sc.iterrows():
        s = r["symbol"]
        b = bt_map.get(s, {})
        det = b.get("details", {})
        f = fu.loc[s] if (not fu.empty and s in fu.index) else {}
        sec = str(wl.loc[s, "sector"]) if s in wl.index else ""
        fails = "" if pd.isna(r["fail_reasons"]) else str(r["fail_reasons"])
        st = "PASS" if bool(r["passed"]) else ("NEARMISS" if fails and ";" not in fails else "FAIL")

        rows.append(
            {
                "s": s,
                "m": r["market"],
                "n": r["name"],
                "sec": sec,
                "st": st,
                "c": round(float(r["close"]), 2),
                "m50": round(float(r["ma50"]), 2),
                "m150": round(float(r["ma150"]), 2),
                "m200": round(float(r["ma200"]), 2),
                "p50": round(float(r["pct_above_ma50"]), 2),
                "p52": round(float(r["pct_from_52w_high"]), 2),
                "mf": round(float(r["mf_score"]), 3) if ("mf_score" in r and pd.notna(r["mf_score"])) else None,
                "rsi": round(float(r["rsi14"]), 1) if ("rsi14" in r and pd.notna(r["rsi14"])) else None,
                "bb": round(float(r["bb_pctb"]), 2) if ("bb_pctb" in r and pd.notna(r["bb_pctb"])) else None,
                "dip": str(r["dip_signal"]) if ("dip_signal" in r and pd.notna(r["dip_signal"])) else "NONE",
                "mc": round(float(r["market_cap_yi"]), 1) if pd.notna(r["market_cap_yi"]) else None,
                "tv": round(float(r["avg_turnover_20d"]) / 1e8, 2),
                "pe": round(float(r["pe_ttm"]), 1) if pd.notna(r["pe_ttm"]) else None,
                "roe": round(float(r["roe"]) * 100, 1) if pd.notna(r["roe"]) else None,
                "rg": round(float(r["revenue_growth"]) * 100, 1) if pd.notna(r["revenue_growth"]) else None,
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

        # Compact 2-year equity curve (~26 points)
        raw_eq = det.get("equity_curve", [])
        if raw_eq:
            step = max(1, len(raw_eq) // 25)
            sampled = raw_eq[::step]
            if sampled[-1] != raw_eq[-1]:
                sampled.append(raw_eq[-1])
            equity[s] = sampled
        else:
            equity[s] = []

        # Full 2-year trades (compact keys)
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

        # Price + MA series (~26 points covering ~4 months)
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

    bundle_path = reports_dir / f"dashboard_data_{date_str}.json"
    atomic_write_text(bundle_path, json_str, encoding="utf-8")
    atomic_write_text(reports_dir / "dashboard_data_latest.json", json_str, encoding="utf-8")

    html = HTML_TEMPLATE.replace("__RUN_DATE__", date_str).replace("__DASHBOARD_JSON__", json_str)
    html_path = reports_dir / f"dashboard_{date_str}.html"
    atomic_write_text(html_path, html, encoding="utf-8")
    atomic_write_text(reports_dir / "dashboard_latest.html", html, encoding="utf-8")
    return html_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Build standalone 50-stock 2Y interactive HTML dashboard.")
    parser.add_argument("--config", default=None)
    parser.add_argument("--date", default=None)
    args = parser.parse_args()

    settings = load_settings(args.config)
    out = export_dashboard(settings, run_date=args.date)
    print(f"Generated interactive HTML dashboard: {out} ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
