# Institutional Quant Research Pipeline (機構級自動化投研系統)

基於機構投資研究分工模式建立的三階段自動化交易研究系統，結合 Python 量化引擎與 Antigravity 多代理工作流（Multi-Agent Workflow）。

## 系統架構

```
Stage 1: Data Collection & Catalyst Monitoring
  ├── 美股 OHLCV + 基本面比率 (yfinance) ─────────┐
  ├── 港股 K 線 + 基本面 + 10 檔實時盤口 (富途 OpenAPI) ├──▶ SQLite (data/quant_data.db) + CSV (data/csv/)
  └── Browser Agent 催化劑監察（業績日、除淨日、重大新聞）┘
                        │
                        ▼
Stage 2: Quantitative Stock Screening
  └── 市值 10–100,000 億 + Close > MA50 > MA150 > MA200 + 20日成交額過濾
                        │
                        ▼  data/screening/candidates_YYYY-MM-DD.csv / .json
Stage 3: Multi-Agent Parallel Analysis & Backtesting (Antigravity run_workflow)
  ├── Parallel Agent A: 量化策略回測（勝率、最大回撤、夏普比率、ATR 止蝕與目標價）
  ├── Parallel Agent B: 業績與基本面風險審計（14天業績窗口、除淨、新聞風險）
  └── Chief Strategist: 整合生成每日機構級研究報告 -> reports/daily_report_YYYY-MM-DD.md
```

## 快速開始

### 1. 安裝依賴
```powershell
pip install -r requirements.txt
```
> 若使用港股實時盤口與 K 線，請同時啟動本地 **富途 OpenD**（預設 `127.0.0.1:11111`）。若 OpenD 未啟動，系統可自動切換 `yfinance` 作為港股日線降級備援。

### 2. 設定觀察名單與篩選參數
- 編輯 `config/watchlist.csv` 新增或調整美股 / 港股清單
- 編輯 `config/settings.json` 調整市值範圍、均線週期、流動性成交額門檻與回測參數

### 3. 執行各階段腳本
```powershell
# 階段 1：抓取行情與基本面數據
python src/collectors/run_collect.py --markets US HK

# 階段 2：開市前量化選股出表
python src/screener/trend_screener.py --universe watchlist

# 階段 3：對候選股執行策略回測
python src/backtest/engine.py --candidates-json data/screening/candidates_YYYY-MM-DD.json
```

或一鍵執行盤前 PowerShell 腳本：
```powershell
.\scripts\run_premarket_pipeline.ps1
```

### 4. 透過 Antigravity 執行全自動 Multi-Agent 研究工作流
將本資料夾設為工作區後，直接向 Antigravity 下達指令：
> 「請用 `workflows/daily_research_workflow.py` 執行今日嘅三階段量化投研流程，生成每日研究報告。」

Antigravity 會自動載入 `.agents/skills/quant-daily-pipeline/SKILL.md` 並透過 `run_workflow` 平行派發 Browser Agent、量化回測 Agent、業績風險審計 Agent 及首席策略師 Agent。
