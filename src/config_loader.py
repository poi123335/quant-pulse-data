"""Configuration and watchlist loader with safe validation for the Quant Research Pipeline."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from src.utils.resilience import get_logger

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG = get_logger("config_loader")


def load_settings(config_path: str | Path | None = None) -> dict[str, Any]:
    path = Path(config_path) if config_path else PROJECT_ROOT / "config" / "settings.json"
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")
    try:
        with path.open("r", encoding="utf-8") as f:
            settings = json.load(f)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in configuration file {path}: {exc}") from exc
    settings["_project_root"] = str(PROJECT_ROOT)
    return settings


def resolve_path(settings: dict[str, Any], key: str) -> Path:
    root = Path(settings.get("_project_root", PROJECT_ROOT))
    raw = settings["paths"][key]
    p = Path(raw)
    return p if p.is_absolute() else root / p


def load_watchlist(
    settings: dict[str, Any],
    watchlist_path: str | Path | None = None,
    markets: list[str] | None = None,
) -> list[dict[str, str]]:
    path = Path(watchlist_path) if watchlist_path else resolve_path(settings, "watchlist_csv")
    if not path.exists():
        raise FileNotFoundError(f"Watchlist CSV not found: {path}")
    rows: list[dict[str, str]] = []
    allowed = {m.upper() for m in markets} if markets else None
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for idx, row in enumerate(reader, start=2):
                sym = (row.get("symbol") or "").strip()
                if not sym:
                    LOG.warning("Skipping empty symbol row %d in %s", idx, path)
                    continue
                if str(row.get("enabled", "true")).strip().lower() not in {"true", "1", "yes"}:
                    continue
                mkt = (row.get("market") or "").strip().upper()
                if allowed and mkt not in allowed:
                    continue
                rows.append({k: (v.strip() if isinstance(v, str) else v) for k, v in row.items()})
    except OSError as exc:
        raise RuntimeError(f"Failed reading watchlist {path}: {exc}") from exc
    return rows
