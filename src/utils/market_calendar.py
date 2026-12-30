"""NYSE Market Holiday Calendar & Cloud Monotonic Freshness Guard (pure stdlib).

Single source of truth for GitHub Actions scheduling and T-1 stale-overwrite protection:
- Exact NYSE observed holiday calendar (incl. Good Friday via Meeus/Jones/Butcher,
  Juneteenth 2022+, and cross-year Saturday New Year's Day Dec 31 observance).
- Monotonic freshness check preventing delayed post-close cloud runs from overwriting
  a fresher `macro_regime.as_of_date` with stale T-1 bars or an empty options chain.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import sys
from typing import Any
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")


def _easter_sunday(year: int) -> date:
    """Compute Gregorian Easter Sunday using the Meeus/Jones/Butcher algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed(d: date) -> date:
    """Apply standard NYSE weekend observance rules (Sat -> Fri, Sun -> Mon)."""
    wd = d.weekday()
    if wd == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if wd == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th occurrence (1-indexed) of `weekday` (0=Mon..6=Sun) in month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of `weekday` (0=Mon..6=Sun) in month."""
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = next_month - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def nyse_holidays(year: int) -> set[date]:
    """Return the set of NYSE observed market holidays for `year`.

    Cross-year New Year's Day handling:
    - If Jan 1 of `year` falls on Saturday, `_observed(date(year, 1, 1))` returns
      `date(year - 1, 12, 31)` (included in `nyse_holidays(year)`).
    - If Jan 1 of `year + 1` falls on Saturday, `date(year, 12, 31)` is also
      included in `nyse_holidays(year)` so calendar-year queries see it too.
    """
    holidays: set[date] = {
        _observed(date(year, 1, 1)),               # New Year's Day
        _nth_weekday(year, 1, 0, 3),               # Martin Luther King Jr. Day (3rd Mon Jan)
        _nth_weekday(year, 2, 0, 3),               # Presidents' Day (3rd Mon Feb)
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),                 # Memorial Day (last Mon May)
        _observed(date(year, 7, 4)),               # Independence Day
        _nth_weekday(year, 9, 0, 1),               # Labor Day (1st Mon Sep)
        _nth_weekday(year, 11, 3, 4),              # Thanksgiving Day (4th Thu Nov)
        _observed(date(year, 12, 25)),             # Christmas Day
    }
    if year >= 2022:
        holidays.add(_observed(date(year, 6, 19)))  # Juneteenth National Independence Day

    # Cross-year observance when next year's New Year's Day falls on Saturday
    if date(year + 1, 1, 1).weekday() == 5:
        holidays.add(date(year, 12, 31))

    return holidays


def is_nyse_trading_day(d: date) -> bool:
    """Return True iff `d` is a regular NYSE weekday trading session (not weekend or holiday)."""
    if isinstance(d, datetime):
        d = d.date()
    if d.weekday() >= 5:
        return False
    if d in nyse_holidays(d.year):
        return False
    if d.month == 12 and d.day == 31 and d in nyse_holidays(d.year + 1):
        return False
    return True


def _extract_as_of_date(data: dict[str, Any] | None) -> str | None:
    """Extract a validated ISO `YYYY-MM-DD` date from `macro_regime.as_of_date` or `run_date`."""
    if not isinstance(data, dict):
        return None
    mr = data.get("macro_regime")
    raw = mr.get("as_of_date") if isinstance(mr, dict) else None
    if not raw:
        raw = data.get("run_date")
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()[:10]
    try:
        date.fromisoformat(candidate)
        return candidate
    except ValueError:
        return None


def check_monotonic_freshness(
    old_data: dict[str, Any] | None,
    new_data: dict[str, Any],
) -> tuple[bool, str]:
    """Verify `new_data` does not regress `as_of_date` backwards or wipe out live options."""
    new_as_of = _extract_as_of_date(new_data)
    if new_as_of is None:
        return (False, "invalid_new_as_of_date")

    old_as_of = _extract_as_of_date(old_data)
    if old_data is None or old_as_of is None:
        return (True, "no_baseline")

    if new_as_of < old_as_of:
        return (False, f"stale_t_minus_1_reversion: new {new_as_of} < old {old_as_of}")

    old_opts = old_data.get("options")
    new_opts = new_data.get("options")
    old_opt_count = len(old_opts) if isinstance(old_opts, list) else 0
    new_opt_count = len(new_opts) if isinstance(new_opts, list) else 0
    if new_as_of == old_as_of and new_opt_count == 0 and old_opt_count > 0:
        return (False, "empty_options_overwrite_blocked")

    return (True, f"ok: {old_as_of} -> {new_as_of}")


def _load_json_optional(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return None
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(parsed).__name__}")
    return parsed


def _run_check_schedule(override_date: str | None = None) -> int:
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    ny_now = datetime.now(NY_TZ)
    target_date = date.fromisoformat(override_date) if override_date else ny_now.date()
    trading_day = is_nyse_trading_day(target_date)
    should_run = (event != "schedule") or trading_day

    if not trading_day:
        reason = "weekend" if target_date.weekday() >= 5 else "NYSE holiday"
        print(
            f"[MARKET_CALENDAR] {target_date.isoformat()} is a {reason} "
            f"(Event={event or 'local'}, NY_Time={ny_now.isoformat()}, should_run={should_run})"
        )
    else:
        print(
            f"[MARKET_CALENDAR] {target_date.isoformat()} is an NYSE trading day "
            f"(Event={event or 'local'}, NY_Time={ny_now.isoformat()}, should_run={should_run})"
        )

    gh_output = os.environ.get("GITHUB_OUTPUT", "").strip()
    if gh_output:
        with open(gh_output, "a", encoding="utf-8") as fh:
            fh.write(f"run={'true' if should_run else 'false'}\n")
            fh.write(f"run_date={target_date.strftime('%Y-%m-%d')}\n")
    return 0


def _run_check_monotonic(old_path_str: str, new_path_str: str) -> int:
    old_path = Path(old_path_str)
    new_path = Path(new_path_str)

    try:
        old_data = _load_json_optional(old_path)
    except Exception as exc:
        print(f"[MONOTONIC_GUARD] Warning: could not parse baseline {old_path}: {exc}; treating as no_baseline.")
        old_data = None

    if not new_path.exists():
        print(f"[MONOTONIC_GUARD] ERROR: new payload file not found: {new_path}", file=sys.stderr)
        return 1

    try:
        new_data = json.loads(new_path.read_text(encoding="utf-8"))
        if not isinstance(new_data, dict):
            raise ValueError(f"Expected JSON object, got {type(new_data).__name__}")
    except Exception as exc:
        print(f"[MONOTONIC_GUARD] ERROR: failed reading new payload {new_path}: {exc}", file=sys.stderr)
        return 1

    allowed, reason = check_monotonic_freshness(old_data, new_data)
    verdict = "ALLOW" if allowed else "BLOCK"
    print(f"[MONOTONIC_GUARD] {verdict}: {reason}")
    return 0 if allowed else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="NYSE market holiday schedule check & monotonic dashboard freshness guard."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--check-schedule",
        action="store_true",
        help="Check NY trading day & NYSE holidays and emit run/run_date to GITHUB_OUTPUT.",
    )
    group.add_argument(
        "--check-monotonic",
        nargs=2,
        metavar=("OLD_JSON", "NEW_JSON"),
        help="Verify NEW_JSON is monotonically >= OLD_JSON (exit 0=allow, 2=block, 1=error).",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Optional YYYY-MM-DD override for --check-schedule testing.",
    )
    args = parser.parse_args(argv)

    if args.check_schedule:
        return _run_check_schedule(override_date=args.date)
    return _run_check_monotonic(args.check_monotonic[0], args.check_monotonic[1])


if __name__ == "__main__":
    raise SystemExit(main())
