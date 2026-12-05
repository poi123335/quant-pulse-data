"""Resilience utilities: exponential-backoff retry, atomic file writes, safe reads, and structured logging."""
from __future__ import annotations

import json
import logging
import os
import random
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

import pandas as pd

T = TypeVar("T")


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def retry_call(
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 15.0,
    backoff: float = 2.0,
    jitter: float = 0.25,
    retry_exceptions: tuple[type[BaseException], ...] = (Exception,),
    label: str = "operation",
    logger: logging.Logger | None = None,
) -> T:
    """Execute `fn` with exponential backoff + jitter on transient exceptions."""
    log = logger or get_logger("resilience")
    attempts = max(1, int(max_attempts))
    last_exc: BaseException | None = None

    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except retry_exceptions as exc:
            last_exc = exc
            if attempt >= attempts:
                log.error("%s failed after %d attempt(s): %s", label, attempts, exc)
                raise
            delay = min(max_delay, base_delay * (backoff ** (attempt - 1)))
            delay += random.uniform(0.0, delay * jitter)
            log.warning(
                "%s attempt %d/%d failed (%s); retrying in %.2fs...",
                label,
                attempt,
                attempts,
                exc,
                delay,
            )
            time.sleep(delay)

    assert last_exc is not None
    raise last_exc


def atomic_write_text(path: str | Path, content: str, encoding: str = "utf-8") -> Path:
    """Atomically write text via a same-directory temp file + os.replace to prevent partial/corrupted writes."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
        return target
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def atomic_write_json(path: str | Path, payload: Any, *, indent: int | None = 2, compact: bool = False) -> Path:
    if compact:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=indent, default=str)
    return atomic_write_text(path, text, encoding="utf-8")


def atomic_write_csv(df: pd.DataFrame, path: str | Path, *, index: bool = False, encoding: str = "utf-8-sig") -> Path:
    """Atomically write a pandas DataFrame to CSV."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        df.to_csv(tmp_path, index=index, encoding=encoding)
        os.replace(tmp_path, target)
        return target
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def safe_read_json(path: str | Path, default: Any = None, logger: logging.Logger | None = None) -> Any:
    log = logger or get_logger("resilience")
    p = Path(path)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Failed to read JSON %s (%s); returning fallback default.", p, exc)
        return default


def safe_read_csv(path: str | Path, logger: logging.Logger | None = None) -> pd.DataFrame:
    log = logger or get_logger("resilience")
    p = Path(path)
    if not p.exists():
        return pd.DataFrame()
    try:
        return pd.read_csv(p)
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError) as exc:
        log.warning("Failed to read CSV %s (%s); returning empty DataFrame.", p, exc)
        return pd.DataFrame()
