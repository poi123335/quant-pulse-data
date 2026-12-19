# QuantPulse v5.2 — US Barbell Convexity Desk

全美股 **72 隻高流動性資產**（60 隻美股龍頭 + 12 隻零財報地雷宏觀／板塊／避險 ETF）之**全天候槓鈴正偏度期權工作台**，專為 `< $10,000 USD` 小倉戶設計。

## 核心架構（`v5.2`）

- **資金結構**：`>= 75%` 保本現金／貨幣基金收息底盤 ＋ `<= 25%` 雙向正偏度買方價差（`Bull Call Debit Spread` / `Bear Put Debit Spread`）。
- **100% 正偏度紀律**：封頂開倉成本（`TIER_1 <= $240/張`），`Max Profit >= 1.20x Max Loss`，嚴禁所有賣方收金策略。
- **GTC 波段紀律**：`+55%` 止盈 / `-40%` 截損 / `14 DTE` 換月，並嚴格禁止超賣底追空（`<-10.5% vs MA50` 或 `RSI < 34`）。
- **誠實定量驗證（`v5.2` 審計升級）**：
  - `src/options/premium_scanner.py`：即時未還原 `spot` 同步、雙重障礙逐日 BS 路徑模擬（`SL` 先於 `TP` 保守排序，同時輸出**漂移中性 EV** 與 **3 年實證 EV**）、禁止反向兜底翻單。
  - `src/backtest/engine.py`：與 `settings.json` 規則 100% 同步、統一 IV 估值、**週一至週五 5 相位平均回測**及內置滑點壓力測試矩陣。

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
- **QuantPulse Android App**（`android-app/`）：自動拉取 GitHub Raw JSON，支援雙重障礙數據展示、多空政權通知推送及本機持倉監控備份（匯出／匯入 JSON）。
