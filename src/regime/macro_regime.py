"""Institutional 3-State Macro & Volatility Regime Engine (v4):
Evaluates point-in-time US (`SPY`, `QQQ`, `VIX`, `TNX`) and HK (`2800.HK`) market regimes
with Yang-Zhang OHLC volatility, VIX term/momentum ratio, and structural trend alignment.
Zero look-ahead bias so the exact same regime classifier drives both live allocation and
the multi-year walk-forward portfolio backtester.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from src.storage.db import QuantStorage


def yang_zhang_vol_series(df: pd.DataFrame, window: int = 20) -> pd.Series:
    """Institutional Yang-Zhang (2000) OHLC historical volatility estimator (annualized decimal).
    Captures overnight jump risk + Rogers-Satchell intraday drift-independent volatility (~8x efficiency vs close-to-close).
    """
    if df.empty or len(df) < window + 2:
        return pd.Series(dtype=float)

    o = df["open"].astype(float).replace(0, np.nan).ffill()
    h = df["high"].astype(float).replace(0, np.nan).ffill()
    l = df["low"].astype(float).replace(0, np.nan).ffill()
    c = df["close"].astype(float).replace(0, np.nan).ffill()
    prev_c = c.shift(1)

    log_oc_prev = np.log((o / prev_c).clip(lower=1e-6))
    log_co = np.log((c / o).clip(lower=1e-6))
    log_ho = np.log((h / o).clip(lower=1e-6))
    log_lo = np.log((l / o).clip(lower=1e-6))
    log_hc = np.log((h / c).clip(lower=1e-6))
    log_lc = np.log((l / c).clip(lower=1e-6))

    rs = log_ho * log_hc + log_lo * log_lc
    var_overnight = log_oc_prev.rolling(window).var()
    var_open_close = log_co.rolling(window).var()
    var_rs = rs.rolling(window).mean()

    k = 0.34 / (1.34 + (window + 1.0) / max(1.0, window - 1.0))
    yz_var = (var_overnight + k * var_open_close + (1.0 - k) * var_rs).clip(lower=1e-8)
    return np.sqrt(yz_var * 252.0)


def compute_historical_regime_series(
    spy_df: pd.DataFrame,
    vix_df: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Builds a daily point-in-time US macro regime DataFrame indexed by `trade_date`:
    Columns: `spy_close`, `spy_ret`, `spy_ma50`, `spy_ma200`, `spy_yz20`, `vix_close`, `vix_ratio20`,
             `regime` (`RISK_ON` | `NEUTRAL_CHOP` | `RISK_OFF`), `target_exposure` (0.20 .. 0.95).
    """
    if spy_df.empty:
        return pd.DataFrame()

    s = spy_df.sort_values("trade_date").copy()
    s["trade_date"] = pd.to_datetime(s["trade_date"]).dt.strftime("%Y-%m-%d")
    s = s.drop_duplicates("trade_date", keep="last").set_index("trade_date")

    c = s["close"].astype(float)
    s["spy_close"] = c
    s["spy_ret"] = c.pct_change().fillna(0.0)
    s["spy_ma50"] = c.rolling(50, min_periods=20).mean()
    s["spy_ma200"] = c.rolling(200, min_periods=60).mean()
    s["spy_ma200_slope_pct"] = s["spy_ma200"] / s["spy_ma200"].shift(20).replace(0, np.nan) - 1.0
    s["spy_yz20"] = yang_zhang_vol_series(s.reset_index(), 20).values

    if vix_df is not None and not vix_df.empty:
        v = vix_df.sort_values("trade_date").copy()
        v["trade_date"] = pd.to_datetime(v["trade_date"]).dt.strftime("%Y-%m-%d")
        v = v.drop_duplicates("trade_date", keep="last").set_index("trade_date")
        s["vix_close"] = v["close"].astype(float).reindex(s.index).ffill()
    else:
        # Fallback synthetic VIX proxy from SPY Yang-Zhang realized vol * 1.15 VRP
        s["vix_close"] = (s["spy_yz20"].fillna(0.16) * 115.0).clip(11.0, 65.0)

    s["vix_close"] = s["vix_close"].fillna((s["spy_yz20"].fillna(0.16) * 115.0).clip(12.0, 65.0))
    s["vix_ma20"] = s["vix_close"].rolling(20, min_periods=5).mean()
    s["vix_ratio20"] = (s["vix_close"] / s["vix_ma20"].replace(0, np.nan)).fillna(1.0)

    regimes: list[str] = []
    exposures: list[float] = []

    for row in s.itertuples():
        px = float(row.spy_close)
        m50 = float(row.spy_ma50) if pd.notna(row.spy_ma50) else px
        m200 = float(row.spy_ma200) if pd.notna(row.spy_ma200) else px
        slope200_pct = float(row.spy_ma200_slope_pct) if pd.notna(row.spy_ma200_slope_pct) else 0.0
        vix = float(row.vix_close) if pd.notna(row.vix_close) else 18.0
        vr = float(row.vix_ratio20) if pd.notna(row.vix_ratio20) else 1.0
        yz = float(row.spy_yz20) if pd.notna(row.spy_yz20) else 0.16

        ret1d = float(row.spy_ret) if pd.notna(row.spy_ret) else 0.0

        # Institutional 3-state transition rules (v5.1 Vol-Crush & Short-Squeeze De-escalation):
        # Never stay locked in backward-looking YZ20 RISK_OFF when forward-looking VIX drops < 21 or collapses < 0.92x VIX_MA20 (V-bottom squeeze!)
        vol_expanding_or_elevated = (vix >= 21.5 and vr >= 0.93) or (yz >= 0.22 and vix >= 21.0 and vr >= 0.92 and ret1d < 0.018)
        if vix >= 28.0 or (px < m200 and vol_expanding_or_elevated) or (vr >= 1.35 and px < m50 and vix >= 23.0):
            regimes.append("RISK_OFF")
            exposures.append(0.25)
        # 2) RISK_ON: Intact rising 200d secular bull market (including constructive bull pullbacks to MA50!) with VIX < 23.5
        elif px >= m200 and slope200_pct >= -0.001 and vix < 23.5:
            regimes.append("RISK_ON")
            exposures.append(0.95)
        # 3) NEUTRAL_CHOP: Transitional or elevated-vol choppy market
        else:
            regimes.append("NEUTRAL_CHOP")
            exposures.append(0.68)

    s["regime"] = regimes
    s["target_exposure"] = exposures
    return s[
        [
            "spy_close",
            "spy_ret",
            "spy_ma50",
            "spy_ma200",
            "spy_yz20",
            "vix_close",
            "vix_ratio20",
            "regime",
            "target_exposure",
        ]
    ]


def evaluate_live_macro_regime(storage: QuantStorage) -> dict[str, Any]:
    """Produces today's comprehensive Macro & Volatility Regime snapshot for Screener, Allocator & Dashboard."""
    spy_df = storage.get_ohlcv("SPY")
    qqq_df = storage.get_ohlcv("QQQ")
    vix_df = storage.get_ohlcv("VIX")
    tnx_df = storage.get_ohlcv("TNX")
    hk_df = storage.get_ohlcv("2800.HK")

    hist = compute_historical_regime_series(spy_df, vix_df)
    if hist.empty:
        return {
            "us_regime": "NEUTRAL_CHOP",
            "hk_regime": "NEUTRAL_CHOP",
            "regime_label_zh": "震盪分化精選態 (Neutral / Chop)",
            "target_exposure_pct": 55.0,
            "target_vol_pct": 10.0,
            "vix": 18.0,
            "vix_ratio20": 1.0,
            "tnx_yield": 4.2,
            "spy_close": None,
            "spy_vs_ma50_pct": 0.0,
            "spy_vs_ma200_pct": 0.0,
            "spy_yz20_pct": 15.0,
            "qqq_vs_ma50_pct": 0.0,
            "hk_vs_ma50_pct": 0.0,
            "hk_vs_ma200_pct": 0.0,
            "playbook_zh": "基準數據尚未齊全，預設採用 55% 中性風險預算。",
        }

    last = hist.iloc[-1]
    us_regime = str(last["regime"])
    target_exp = float(last["target_exposure"])
    spy_px = float(last["spy_close"])
    spy_m50 = float(last["spy_ma50"])
    spy_m200 = float(last["spy_ma200"])
    spy_p50 = round(((spy_px - spy_m50) / spy_m50) * 100.0, 2) if spy_m50 > 0 else 0.0
    spy_p200 = round(((spy_px - spy_m200) / spy_m200) * 100.0, 2) if spy_m200 > 0 else 0.0
    spy_yz = round(float(last["spy_yz20"]) * 100.0, 1) if pd.notna(last["spy_yz20"]) else 15.0
    vix_val = round(float(last["vix_close"]), 2)
    vix_rat = round(float(last["vix_ratio20"]), 2)

    qqq_p50 = 0.0
    if not qqq_df.empty and len(qqq_df) >= 50:
        qc = qqq_df.sort_values("trade_date")["close"].astype(float)
        qm50 = float(qc.rolling(50).mean().iloc[-1])
        qqq_p50 = round(((float(qc.iloc[-1]) - qm50) / qm50) * 100.0, 2) if qm50 > 0 else 0.0

    tnx_val = 4.20
    if not tnx_df.empty:
        tc = float(tnx_df.sort_values("trade_date")["close"].astype(float).iloc[-1])
        # ^TNX on Yahoo is quoted as 42.5 -> 4.25% or 4.25 directly depending on feed
        tnx_val = round(tc / 10.0 if tc > 15.0 else tc, 2)

    hk_regime = "NEUTRAL_CHOP"
    hk_p50 = 0.0
    hk_p200 = 0.0
    if not hk_df.empty and len(hk_df) >= 60:
        hc = hk_df.sort_values("trade_date")["close"].astype(float)
        hpx = float(hc.iloc[-1])
        hm50 = float(hc.rolling(50, min_periods=20).mean().iloc[-1])
        hm200 = float(hc.rolling(200, min_periods=60).mean().iloc[-1])
        hk_p50 = round(((hpx - hm50) / hm50) * 100.0, 2) if hm50 > 0 else 0.0
        hk_p200 = round(((hpx - hm200) / hm200) * 100.0, 2) if hm200 > 0 else 0.0
        if hpx > hm50 and hpx > hm200:
            hk_regime = "RISK_ON"
        elif hpx < hm200 and hk_p50 < -3.0:
            hk_regime = "RISK_OFF"

    if us_regime == "RISK_ON":
        label_zh = "Risk-On 低波多頭進攻態"
        target_vol_pct = 14.0
        playbook_zh = (
            f"SPY 企穩長期牛熊線 MA200 ({spy_p200:+.1f}%) 上方且 VIX {vix_val} 溫和；"
            "槓鈴策略：75% 本金穩守貨幣基金收息，25% 期權倉主攻強勢領漲股 Bull Call Spread（賺大過蝕），配 1 張 Bear Put 防黑天鵝。"
        )
    elif us_regime == "RISK_OFF":
        label_zh = "Risk-Off 高波下跌進攻／避險態"
        target_vol_pct = 9.0
        playbook_zh = (
            f"美股破位警報（VIX {vix_val}，SPY 跌穿 MA200 {spy_p200:+.1f}%、20日波幅 {spy_yz}%）；"
            "槓鈴策略：75% 本金鎖定現金零回撤，25% 期權倉自動翻空主攻弱勢破位股 Bear Put Spread 賺跌市波段，僅對黃金/美債或極強防禦股開 Bull Call！"
        )
    else:
        label_zh = "Neutral / Chop 雙向多空對沖態"
        target_vol_pct = 11.0
        playbook_zh = (
            f"美股處於震盪分化期（SPY 距 MA50 {spy_p50:+.1f}%、距 MA200 {spy_p200:+.1f}%，VIX {vix_val}）；"
            "槓鈴策略：75% 保本收息，25% 期權倉均衡配對「最強領漲股 Bull Call Spread ＋ 最弱破位股 Bear Put Spread」雙向捕捉分化行情。"
        )

    return {
        "as_of_date": str(hist.index[-1]),
        "us_regime": us_regime,
        "hk_regime": hk_regime,
        "regime_label_zh": label_zh,
        "target_exposure_pct": round(target_exp * 100.0, 1),
        "target_vol_pct": target_vol_pct,
        "vix": vix_val,
        "vix_ratio20": vix_rat,
        "tnx_yield": tnx_val,
        "spy_close": round(spy_px, 2),
        "spy_vs_ma50_pct": spy_p50,
        "spy_vs_ma200_pct": spy_p200,
        "spy_yz20_pct": spy_yz,
        "qqq_vs_ma50_pct": qqq_p50,
        "hk_vs_ma50_pct": hk_p50,
        "hk_vs_ma200_pct": hk_p200,
        "playbook_zh": playbook_zh,
    }
