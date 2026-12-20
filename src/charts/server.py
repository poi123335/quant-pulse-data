"""
FastAPI backend for the Real-Time Stock Technical Analysis Dashboard.
Serves live market data, technical indicators, symbol search, and the web UI.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

try:
    from .analytics import PRIMARY_TIMEFRAMES, TIMEFRAME_PRESETS, analyze_stock, search_symbols
    from .short_selling import fetch_short_selling
except ImportError:
    from analytics import PRIMARY_TIMEFRAMES, TIMEFRAME_PRESETS, analyze_stock, search_symbols
    from short_selling import fetch_short_selling

_SYM_RE = re.compile(r"^[A-Za-z0-9^.\-=]{1,20}$")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(
    title="Stock Technical Analysis Dashboard API",
    version="1.2.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/timeframes")
def list_timeframes() -> list[dict[str, str]]:
    return [
        {
            "id": key,
            "range": TIMEFRAME_PRESETS[key][0],
            "interval": TIMEFRAME_PRESETS[key][3],
            "label": TIMEFRAME_PRESETS[key][2],
        }
        for key in PRIMARY_TIMEFRAMES
    ]


@app.get("/api/search")
def api_search(q: str = Query(..., min_length=1, max_length=32)) -> dict[str, object]:
    return {"query": q, "results": search_symbols(q)}


@app.get("/api/short/{symbol}")
def api_short(
    symbol: str,
    price: float = Query(0.0, ge=0.0),
    volume: int = Query(0, ge=0),
) -> dict[str, object]:
    if not _SYM_RE.match(symbol.strip()):
        raise HTTPException(status_code=400, detail="無效的股票代號格式")
    return fetch_short_selling(symbol, current_price=price, day_volume=volume)


@app.get("/api/stock/{symbol}")
def api_stock(
    symbol: str,
    timeframe: str = Query("daily", description="intraday, daily, weekly, monthly, yearly"),
    wave_sensitivity: str = Query("standard", description="sensitive, standard, conservative"),
    fib_mode: str = Query("swing", description="swing, wave, or full"),
    fib_scale: str = Query("auto", description="auto, linear, or log"),
    refresh: bool = Query(False),
) -> dict[str, object]:
    if not _SYM_RE.match(symbol.strip()):
        raise HTTPException(status_code=400, detail="無效的股票代號格式")
    if timeframe not in TIMEFRAME_PRESETS:
        timeframe = "daily"
    if wave_sensitivity not in ("sensitive", "standard", "conservative"):
        wave_sensitivity = "standard"
    if fib_mode not in ("swing", "wave", "full"):
        fib_mode = "swing"
    if fib_scale not in ("auto", "linear", "log"):
        fib_scale = "auto"
    try:
        return analyze_stock(
            symbol=symbol,
            timeframe=timeframe,
            wave_sensitivity=wave_sensitivity,
            fib_mode=fib_mode,
            fib_scale=fib_scale,
            force_refresh=refresh,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"取得市場數據時發生錯誤：{e}")


STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
