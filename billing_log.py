"""Append-only log of billing periods for `hourly_with_cap` projects.

Each record says "this project was billed through <timestamp>": the cutoff is
where one billing period ends and the next one starts, to the minute, so a cap
filled in the middle of a day splits that day between two periods.

The log lives beside the preferences (`billing_periods.json`), never in git.
`last_billed_date` in the project definition stays as a date-only mirror of
the latest cutoff, so everything that reads it keeps working:

- no log, or a `last_billed_date` typed by hand that differs from the log:
  the date wins and stands for "billed through the end of that day"
- log and date agree: the log's timestamp is the cutoff

Records are never edited. A correction is a new record whose `supersedes`
names the one it replaces.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from preferences import APP_SUPPORT_DIR

LOG_FILE = APP_SUPPORT_DIR / "billing_periods.json"
VERSION = 1
DESTINATIONS = ("gusto", "invoice", "upwork", "other")
SOURCES = ("manual", "manual_date", "migrated", "backfilled")


# --- time helpers ----------------------------------------------------------

def parse_ts(value) -> datetime:
    """An ISO timestamp as an aware datetime; a naive one is taken as local."""
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.astimezone()


def date_cutoff(last_billed) -> datetime:
    """The cutoff a bare last-billed date stands for: local midnight after it."""
    if isinstance(last_billed, str):
        last_billed = date.fromisoformat(last_billed)
    return datetime.combine(last_billed + timedelta(days=1), time.min).astimezone()


def mirror_date(cutoff: datetime) -> date:
    """The `last_billed_date` that mirrors a cutoff.

    A cutoff at local midnight mirrors to the day before (billed through the
    end of that day); a cutoff inside a day mirrors to that day.
    """
    return (cutoff.astimezone() - timedelta(microseconds=1)).date()


def is_midday(cutoff: datetime) -> bool:
    """True when the cutoff falls inside a local day, not on midnight."""
    local = cutoff.astimezone()
    return (local.hour, local.minute, local.second) != (0, 0, 0)


def fetch_start_day(cutoff: datetime) -> date:
    """The first local day that can hold unbilled time after a cutoff."""
    return cutoff.astimezone().date()


# --- storage ---------------------------------------------------------------

def load_log(path: Optional[Path] = None) -> Dict[str, Any]:
    path = path or LOG_FILE
    if path.exists():
        try:
            with open(path, "r") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("projects"), dict):
                return data
        except Exception:
            pass
    return {"version": VERSION, "projects": {}}


def save_log(log: Dict[str, Any], path: Optional[Path] = None) -> None:
    """Write the log atomically, so a crash never leaves half a file."""
    path = path or LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(log, f, indent=2)
    os.replace(tmp, path)


# --- reading ---------------------------------------------------------------

def all_records(project_name: str, log: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Every record for a project, superseded ones included, oldest first."""
    log = load_log() if log is None else log
    records = log.get("projects", {}).get(project_name) or []
    return [r for r in records if isinstance(r, dict) and r.get("billed_through")]


def periods(project_name: str, log: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """A project's current periods in the order they were recorded
    (records another record supersedes are left out)."""
    records = all_records(project_name, log)
    replaced = {r.get("supersedes") for r in records if r.get("supersedes")}
    return [r for r in records if r.get("id") not in replaced]


def latest_period(project_name: str, log: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    current = periods(project_name, log)
    return current[-1] if current else None


def cutoff_for(project_name: str, last_billed_date,
               log: Optional[Dict[str, Any]] = None) -> Optional[datetime]:
    """Where a project's unbilled time starts, as an aware datetime, or None.

    `last_billed_date` is the value in the project definition. With none
    there is no cutoff (the project bills by calendar month), whatever the
    log holds. The log's timestamp is used only while it mirrors that date;
    otherwise the date was changed by hand and wins.
    """
    if not last_billed_date:
        return None
    try:
        from_date = date_cutoff(last_billed_date if isinstance(last_billed_date, date)
                                else str(last_billed_date))
    except ValueError:
        return None
    latest = latest_period(project_name, log)
    if latest:
        try:
            logged = parse_ts(latest["billed_through"])
        except (KeyError, TypeError, ValueError):
            return from_date
        if mirror_date(logged) == mirror_date(from_date):
            return logged
    return from_date


# --- writing ---------------------------------------------------------------

def append_period(project_name: str, billed_through, *, start=None, hours_billed=None,
                  cap_hours=None, hourly_rate=None, destination: str = "other",
                  reference: str = "", note: str = "", source: str = "manual",
                  supersedes: Optional[str] = None, now: Optional[datetime] = None,
                  path: Optional[Path] = None) -> Dict[str, Any]:
    """Append one period and return its record. Nothing is ever rewritten."""
    cutoff = parse_ts(billed_through)
    start_ts = parse_ts(start) if start else None
    if start_ts and start_ts >= cutoff:
        raise ValueError("A billing period must end after it starts.")
    if destination not in DESTINATIONS:
        destination = "other"
    if source not in SOURCES:
        source = "manual"
    log = load_log(path)
    records = log.setdefault("projects", {}).setdefault(project_name, [])
    if supersedes and not any(r.get("id") == supersedes for r in records):
        raise ValueError("The period to replace is not in the log.")
    hours = None if hours_billed is None else round(float(hours_billed), 4)
    cap = None if cap_hours is None else float(cap_hours)
    record = {
        "id": uuid.uuid4().hex[:12],
        "start": start_ts.isoformat(timespec="seconds") if start_ts else None,
        "billed_through": cutoff.isoformat(timespec="seconds"),
        "hours_billed": hours,
        "cap_hours": cap,
        "hourly_rate": None if hourly_rate is None else float(hourly_rate),
        "over_cap_hours": (round(max(0.0, hours - cap), 4)
                           if hours is not None and cap else 0.0),
        "destination": destination,
        "reference": str(reference or ""),
        "note": str(note or ""),
        "source": source,
        "supersedes": supersedes or None,
        "closed_at": (now or datetime.now()).astimezone().isoformat(timespec="seconds"),
    }
    records.append(record)
    log["version"] = VERSION
    save_log(log, path)
    return record


def reconcile(prefs: Dict[str, Any], now: Optional[datetime] = None,
              path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Record last-billed dates that were set outside the log.

    For every capped project whose `last_billed_date` is not the mirror of
    its latest period (typed into Settings, or set before the log existed),
    append a date-only period ending at the end of that day. Returns the
    records added. Safe to call often: it adds nothing when they agree.
    """
    added = []
    log = load_log(path)
    for name, defn in (prefs.get("projects") or {}).items():
        if not isinstance(defn, dict) or defn.get("billing_type") != "hourly_with_cap":
            continue
        last_billed = defn.get("last_billed_date")
        if not last_billed:
            continue
        try:
            cutoff = date_cutoff(str(last_billed))
        except ValueError:
            continue
        latest = latest_period(name, log)
        if latest:
            try:
                if mirror_date(parse_ts(latest["billed_through"])) == mirror_date(cutoff):
                    continue
                previous = parse_ts(latest["billed_through"])
            except (KeyError, TypeError, ValueError):
                previous = None
        else:
            previous = None
        added.append(append_period(
            name, cutoff,
            start=previous if previous and previous < cutoff else None,
            cap_hours=defn.get("cap_hours"), hourly_rate=defn.get("hourly_rate"),
            source="manual_date" if latest else "migrated",
            note="From the last billed date in Settings", now=now, path=path,
        ))
        log = load_log(path)
    return added


# --- display ---------------------------------------------------------------

def describe_cutoff(cutoff: datetime) -> str:
    """"Nov 25, 2:30 PM" for a cutoff inside a day, "Nov 30" for a day's end."""
    if is_midday(cutoff):
        return cutoff.astimezone().strftime("%b %-d, %-I:%M %p")
    return mirror_date(cutoff).strftime("%b %-d")


def describe_period(record: Dict[str, Any]) -> str:
    """One line for a period: "Nov 1 – Nov 25, 2:30 PM · 30h · Gusto"."""
    try:
        cutoff = parse_ts(record["billed_through"])
    except (KeyError, TypeError, ValueError):
        return ""
    text = describe_cutoff(cutoff)
    if record.get("start"):
        try:
            start = parse_ts(record["start"])
            first = (start.astimezone().strftime("%b %-d, %-I:%M %p") if is_midday(start)
                     else start.astimezone().strftime("%b %-d"))
            text = f"{first} – {text}"
        except (TypeError, ValueError):
            pass
    else:
        text = f"through {text}"
    hours = record.get("hours_billed")
    if hours is not None:
        text += f" · {hours:g}h"
        over = record.get("over_cap_hours") or 0
        if over > 0:
            text += f" ({over:g}h over the {record.get('cap_hours'):g}h cap)"
    destination = record.get("destination")
    if destination and destination != "other":
        text += f" · {destination.capitalize()}"
    return text
