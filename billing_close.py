"""Closing a billing period: the preview and the write behind the dashboard's
"Mark billed" step.

A period runs from the project's current cutoff to a new cutoff the user
confirms. The proposal is the moment the cap filled (bill exactly the cap,
the rest starts the next period); the user may move it, including past the
cap. Confirming appends a record to the billing log and mirrors the cutoff's
date into `last_billed_date`.

Reads entries through the shared day cache (0 Toggl calls when the days are
cached, as they are for anything the dashboard already shows).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Optional

import billing_log
import gusto_sync
import toggl_data


class CloseError(ValueError):
    """The period cannot be closed as asked; the message is for the user."""


def _minute(moment: datetime) -> datetime:
    return moment.astimezone().replace(second=0, microsecond=0)


def _last_month_boundary(now: datetime, gusto: bool) -> datetime:
    """The most recent month-end cutoff that has passed.

    For the Gusto project that is Gusto's deadline (DEADLINE_HOUR on the
    month's last business day); otherwise local midnight ending the month.
    """
    local = now.astimezone()
    if gusto:
        year, month = local.year, local.month
        for _ in range(2):
            day = gusto_sync.last_business_day(year, month)
            deadline = datetime(day.year, day.month, day.day, gusto_sync.DEADLINE_HOUR).astimezone()
            if deadline <= local:
                return deadline
            year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def cycle_ended(prefs: Dict[str, Any], project_name: str, now: Optional[datetime] = None) -> bool:
    """True once the project's billing cycle is over and its period is due to
    be billed: for the Gusto project at Gusto's deadline for the cycle's last
    month, otherwise once that month has ended."""
    now = (now or datetime.now()).astimezone()
    defn = (prefs.get("projects") or {}).get(project_name) or {}
    try:
        _start, last = toggl_data.get_lbd_billing_cycle_bounds(str(defn.get("last_billed_date") or ""))
    except ValueError:
        return False
    if (prefs.get("gusto_project") or "").strip() == project_name:
        day = gusto_sync.last_business_day(last.year, last.month)
        return now >= datetime(day.year, day.month, day.day, gusto_sync.DEADLINE_HOUR).astimezone()
    return now.date() > last


def _project_entries(project_name, start_day, projects_map, entries_provider=None):
    provider = entries_provider or toggl_data.get_entries_since_date
    return [e for e in provider(start_day)
            if (projects_map.get(str(e.get('project_id')), {}).get('name') == project_name
                and e.get('duration', 0) > 0 and toggl_data.is_billable_entry(e))]


def preview(prefs: Dict[str, Any], project_name: str, cutoff=None, replace_last: bool = False,
            now: Optional[datetime] = None, projects_map=None,
            entries_provider=None) -> Dict[str, Any]:
    """What closing the project's period at `cutoff` would record.

    Without `cutoff` the proposal is used. With `replace_last` the latest
    logged period is recomputed from its own start and superseded, which is
    how a wrong close is corrected.
    """
    now = (now or datetime.now()).astimezone()
    defn = (prefs.get("projects") or {}).get(project_name) or {}
    if defn.get("billing_type") != "hourly_with_cap" or not defn.get("last_billed_date"):
        raise CloseError(f"{project_name} has no last billed date to bill from.")
    cap = float(defn.get("cap_hours") or 0)
    rate = float(defn.get("hourly_rate") or 0)
    latest = billing_log.latest_period(project_name)
    replaces = None
    if replace_last:
        if not latest or not latest.get("start"):
            raise CloseError("The last period has no recorded start, so it cannot be replaced.")
        start = billing_log.parse_ts(latest["start"])
        replaces = latest["id"]
    else:
        start = billing_log.cutoff_for(project_name, defn["last_billed_date"])
    if start is None:
        raise CloseError(f"{project_name} has no valid last billed date.")

    if projects_map is None:
        projects_map = toggl_data.get_projects()
    entries = toggl_data.clip_entries(
        _project_entries(project_name, billing_log.fetch_start_day(start), projects_map, entries_provider),
        not_before=start, not_after=now)
    reached = toggl_data._calculate_cap_reached(toggl_data._entry_spans(entries), cap)
    cap_at = billing_log.parse_ts(reached["at"]) if reached else None

    gusto = (prefs.get("gusto_project") or "").strip() == project_name
    if cap_at:
        proposed = cap_at
    else:
        proposed = _last_month_boundary(now, gusto)
        if proposed <= start:
            proposed = _minute(now)
    chosen = _minute(billing_log.parse_ts(cutoff)) if cutoff else proposed

    error = None
    if chosen <= start:
        error = "The cutoff must be after the period's start."
    elif chosen > now + timedelta(minutes=1):
        error = "The cutoff cannot be in the future."

    billed = sum(e["duration"] for e in toggl_data.clip_entries(entries, not_after=chosen)) / 3600
    after = sum(e["duration"] for e in toggl_data.clip_entries(entries, not_before=chosen)) / 3600
    billed, after = round(billed, 4), round(after, 4)
    return {
        "project": project_name,
        "start": start.isoformat(timespec="seconds"),
        "cutoff": chosen.isoformat(timespec="minutes"),
        "proposed": proposed.isoformat(timespec="minutes"),
        "cap_at": cap_at.isoformat(timespec="minutes") if cap_at else None,
        "at_cap": bool(cap_at and chosen == _minute(cap_at)),
        "cap_hours": cap,
        "hourly_rate": rate,
        "hours_billed": billed,
        "hours_after": after,
        "over_cap_hours": round(max(0.0, billed - cap), 4) if cap else 0.0,
        "under_cap_hours": round(max(0.0, cap - billed), 4) if cap else 0.0,
        "destination": "gusto" if gusto else "invoice",
        "replaces": replaces,
        "error": error,
    }


def summary_line(view: Dict[str, Any]) -> str:
    """The preview in one sentence."""
    cap = view.get("cap_hours") or 0
    billed = view.get("hours_billed") or 0
    if view.get("over_cap_hours"):
        text = f"{billed:g}h billed, {view['over_cap_hours']:g}h over the {cap:g}h cap"
    elif view.get("under_cap_hours"):
        text = f"{billed:g}h billed ({view['under_cap_hours']:g}h under the {cap:g}h cap)"
    else:
        text = f"{billed:g}h billed, exactly the {cap:g}h cap"
    after = view.get("hours_after") or 0
    if after:
        text += f" · {after:g}h after the cutoff starts the next period"
    return text


def close(prefs: Dict[str, Any], project_name: str, cutoff, destination: Optional[str] = None,
          note: str = "", replace_last: bool = False, now: Optional[datetime] = None,
          projects_map=None, entries_provider=None) -> Dict[str, Any]:
    """Close the period at `cutoff`: append the record and mirror its date
    into `prefs` (the caller saves the preferences). Returns the record."""
    view = preview(prefs, project_name, cutoff=cutoff, replace_last=replace_last, now=now,
                   projects_map=projects_map, entries_provider=entries_provider)
    if view["error"]:
        raise CloseError(view["error"])
    record = billing_log.append_period(
        project_name, view["cutoff"], start=view["start"], hours_billed=view["hours_billed"],
        cap_hours=view["cap_hours"], hourly_rate=view["hourly_rate"],
        destination=destination or view["destination"], note=note,
        source="manual", supersedes=view["replaces"], now=now,
    )
    mirror = billing_log.mirror_date(billing_log.parse_ts(record["billed_through"]))
    prefs["projects"][project_name]["last_billed_date"] = mirror.isoformat()
    return record
