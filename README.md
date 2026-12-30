# QuantPulse v5.2 — US Barbell Convexity Desk

全美股 **72 隻高流動性資產**（60 隻美股龍頭 + 12 隻零財報地雷宏觀／板塊／避險 ETF）之**全天候槓鈴正偏度期權工作台**，專為 `< $10,000 USD` 小倉戶設計。

## 核心架構（`v5.2`）

- **資金結構**：`>= 75%` 保本現金／貨幣基金收息底盤 ＋ `<= 25%` 雙向正偏度買方價差（`Bull Call Debit Spread` / `Bear Put Debit Spread`）。
- **100% 正偏度紀律**：封頂開倉成本（`TIER_1 <= $240/張`，買賣價差 `<= 5.0%`），`Max Profit >= 1.20x Max Loss`，嚴禁所有賣方收金策略。
- **GTC 波段紀律**：`+65%` 止盈 / **不掛盤中期權止蝕**（防假跌穿掃損，定義風險價差即最大止損）/ `14 DTE` 換月，並嚴格禁止超賣底追空（`<-10.5% vs MA50` 或 `RSI < 34`）。
- **嚴格 `TIER_1` 籃子一致**：`target_portfolio` 只接受 `TIER_1`（價差 `<= 5.0%` + 順勢對齊 + 即時 `live_nbbo`），其餘資金 100% 留現金收息。
- **誠實定量驗證（`v5.2` 審計升級）**：
  - `src/collectors/run_collect.py`：收集 **11 年歷史行情**（`4050` 日曆日，含 `^IRX` 13 週美債動態無風險利率、`^VIX`、`^TNX`），為 10 年回測提供完整 1 年均線／因子暖身視窗。
  - `src/options/premium_scanner.py`：即時未還原 `spot` 同步、雙重障礙逐日 BS 路徑模擬（`SL` 先於 `TP` 保守排序，同時輸出**漂移中性 EV** 與鎖定 **3 年（756 交易日）視窗實證 EV**，不受 11 年歷史 DB 干擾）、禁止反向兜底翻單。
  - `src/backtest/engine.py`：與 `settings.json` 規則 100% 同步、採用 **`^IRX` 動態無風險利率**、**10 年（2,520 交易日）週一至週五 5 相位平均回測**、年度歸因、危機壓力測試（2018 Q4 / 2020 COVID / 2022 Bear）、滑點壓力測試矩陣與靜態名單倖存者偏差揭露。

## 六階段流程

```powershell
# 一鍵執行（收集 → 多空選股 → 雙重障礙期權掃描 → 5相位回測 → 自動催化劑 → 儀表板 + GitHub 同步）
.\scripts\run_premarket_pipeline.ps1

# 或雙擊一鍵批次檔
.\Update_QuantPulse_Now.bat
```

分步指令：

```powershell
python src/collectors/run_collect.py --markets US --no-futu
python src/screener/trend_screener.py --universe watchlist --date YYYY-MM-DD
python src/options/premium_scanner.py --all-us --date YYYY-MM-DD
python src/backtest/engine.py --all-watchlist --date YYYY-MM-DD
python src/collectors/auto_catalysts.py --date YYYY-MM-DD
python src/dashboard/build_dashboard.py --date YYYY-MM-DD
```

## 測試驗證

```powershell
python tests/verify_pipeline.py
```

## 雲端自動排程 & Android App 同步

- **GitHub Actions**（`.github/workflows/daily_premarket.yml`）：逢星期一至五於美股盤中 (`14:50 UTC`) 與收市後結算 (`21:30 UTC`) 自動更新 `reports/dashboard_data_latest.json` 及 `reports/dashboard_latest.html`。
- **QuantPulse Android App**（`android-app/`）：自動拉取 GitHub Raw JSON，支援雙重障礙數據展示、離線互動式 K 線圖（波浪理論／趨勢通道／黃金分割／MACD／RSI）、多空政權通知推送及本機持倉監控備份（匯出／匯入 JSON）。

## 互動式股票技術圖表引擎（`src/charts/`）

- 已整合 `stock-dashboard` 並修正多項錯誤（對數通道線、波浪重疊對數計算、ABC 平台規則誠實檢核、TWSE/HKEX 沽空比邊界防呆、FINRA 造市商高佔比誤警、Yahoo crumb 失敗負快取、前端 XSS 轉義與請求競態 `AbortController`）。
- **離線模式**（免伺服器）：儀表板內建 **`📈 圖表分析`** 分頁，覆蓋 72 隻美股／ETF 近 120 交易日日線 K 線＋MA＋波浪＋通道＋黃金分割＋量＋MACD＋RSI。
- **即時全市場模式**（支援日內 5 分／週／月／年線＋港美台即時沽空＋全球代號搜尋）：

```powershell
.\scripts\start_chart_server.ps1
```
