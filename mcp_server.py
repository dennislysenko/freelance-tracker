#!/usr/bin/env python3
"""Freelance Tracker MCP server: lets agents read hours, projections, and rules.

Run by an MCP host (Claude Code, Codex) over stdio. It reads the same on-disk
state as the menu bar app and never calls Toggl itself; see
docs/mcp-server-plan.md for the design and docs/mcp-agents.md for setup.

Read-only. Nothing here writes to Toggl, preferences, or carryover.
`get_gusto_hours` is the one read that leaves the machine: it reads the
user's Gusto timesheet through the app's Chrome window (still 0 Toggl calls).
"""

from __future__ import annotations

import os
import sys

# stdio MCP owns stdout. Project modules print() on error paths, which would
# corrupt the protocol stream, so route stdout to stderr before importing any
# of them. The transport is handed the real stdout explicitly below.
_REAL_STDOUT = sys.stdout
sys.stdout = sys.stderr
os.environ["FREELANCE_TRACKER_CACHE_ONLY"] = "1"

from datetime import date, datetime, timedelta  # noqa: E402
from typing import Any, Dict, List, Optional  # noqa: E402

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

import billing_log  # noqa: E402
import mcp_write  # noqa: E402
import toggl_data  # noqa: E402
import upwork_push  # noqa: E402
from carryover import get_previous_month_balance  # noqa: E402
from diagnostics import _excel_label  # noqa: E402
from pacing import compute_pacing, workday_options  # noqa: E402
from preferences import CACHE_DIR, load_preferences  # noqa: E402
from toggl_data import (  # noqa: E402
    CacheMissError,
    calculate_monthly_projection,
    calculate_period_earnings,
    get_entries_for_range,
    get_projects,
)


def _enforce_cache_only() -> None:
    """Belt and braces: the env var above covers a fresh interpreter, this
    covers the case where toggl_data was imported before we set it."""
    toggl_data.CACHE_ONLY = True


SERVER_NAME = "freelance-tracker"
MAX_ENTRY_RANGE_DAYS = 92

INSTRUCTIONS = """\
The user's Freelance Tracker: Toggl hours, earnings, the monthly projection,
per-project pacing, and the billing rules behind them. Reads come from the
app's local cache and are as fresh as its last refresh; every response carries
`data_as_of`. Start with `get_month_status` when asked how the month is going.

Writing (log_time, update_entry, delete_entry) is off unless the user has
turned it on, acts on exactly ONE time entry per call, and is always two-step:
call without `confirm` to get a preview plus a token, show that preview to the
user, and only call again with the token once they say yes. Never chain writes
to cover several entries without checking back in between, and never confirm
on the user's behalf.

Durations: projects linked to an Upwork contract are billed in 10-minute
steps (Upwork's manual time), every other project in 15-minute steps; see
`billing_step_minutes` in `get_project_rules`. Write previews carry a
`step_warning` when a duration doesn't fit.
"""

mcp = MCPServer(SERVER_NAME, instructions=INSTRUCTIONS)


class DisabledError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# Guards and shared helpers
# --------------------------------------------------------------------------

def _require_enabled(prefs: Dict[str, Any]) -> None:
    if not prefs.get("mcp_enabled", False):
        raise DisabledError(
            "The MCP server is disabled. Enable it in Freelance Tracker → "
            "Settings → Integrations → Agents (MCP)."
        )


def _finish(prefs: Dict[str, Any], payload: Dict[str, Any], start: date, end: date) -> Dict[str, Any]:
    """Attach freshness metadata and apply anonymization if configured."""
    payload["data_as_of"] = _data_as_of(start, end)
    return _maybe_anonymize(prefs, payload)


# Keys whose values are dollars (rates count: they carry a dollar). Kept as a
# superset of diagnostics._MONEY_KEYS plus this server's own field names.
_MONEY_KEYS = frozenset({
    "hourly_rate", "monthly_amount", "rate", "earnings", "total", "month_total",
    "fixed_earnings", "projected_earnings", "fixed_monthly_total",
    "rev_share_amount", "projected_variable", "daily_average", "capped_ceiling",
    "current_total", "fixed_earnings_so_far", "lbd_current_earnings",
    "lbd_projected_earnings", "variable_earnings", "rev_share", "rev_share_so_far",
    "amount_billed",
})
# Dicts whose *values* are all dollars, keyed by project or month.
_MONEY_VALUE_DICTS = frozenset({"retainer_hourly_rates", "monthly_rev_share"})
# Dicts keyed by project name.
_NAME_KEYED_DICTS = frozenset({"projects", "project_targets", "retainer_hourly_rates"})
# String fields holding a project name.
_NAME_FIELDS = frozenset({"name", "project", "project_filter"})


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _collect_project_names(prefs: Dict[str, Any], payload: Any) -> List[str]:
    names = set()
    for key in _NAME_KEYED_DICTS:
        names.update((prefs.get(key) or {}).keys())

    def walk(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in _NAME_FIELDS and isinstance(v, str):
                    names.add(v)
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)

    walk(payload)
    names.discard("")
    return sorted(names)


def _anonymize(obj: Any, name_map: Dict[str, str], scale: float, in_money_dict=False) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key = name_map.get(k, k) if isinstance(k, str) else k
            if k in _NAME_FIELDS and isinstance(v, str):
                out[key] = name_map.get(v, v)
            elif in_money_dict and _is_number(v):
                out[key] = round(v * scale, 2)
            elif k in _MONEY_KEYS and _is_number(v):
                out[key] = round(v * scale, 2)
            elif k in _MONEY_VALUE_DICTS and isinstance(v, dict):
                out[key] = _anonymize(v, name_map, scale, in_money_dict=True)
            else:
                out[key] = _anonymize(v, name_map, scale)
        return out
    if isinstance(obj, list):
        return [_anonymize(x, name_map, scale, in_money_dict) for x in obj]
    return obj


def _maybe_anonymize(prefs: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """Replace project names with stable labels and rescale every dollar value
    by one undisclosed constant, as the diagnostics export does. Ratios
    survive; absolute rates and amounts do not."""
    if not prefs.get("mcp_anonymize", False):
        return payload
    names = _collect_project_names(prefs, payload)
    name_map = {n: _excel_label(i) for i, n in enumerate(names)}
    magnitudes: List[float] = []

    def collect(obj, in_money_dict=False):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if (in_money_dict or k in _MONEY_KEYS) and _is_number(v):
                    magnitudes.append(abs(v))
                elif k in _MONEY_VALUE_DICTS and isinstance(v, dict):
                    collect(v, True)
                else:
                    collect(v)
        elif isinstance(obj, list):
            for x in obj:
                collect(x, in_money_dict)

    collect(payload)
    reference = max(magnitudes, default=0.0)
    scale = (1000.0 / reference) if reference > 0 else 1.0
    out = _anonymize(payload, name_map, scale)
    out["anonymized"] = True
    return out


def _shard_mtime(day: date) -> Optional[datetime]:
    path = toggl_data.ENTRY_CACHE_DIR / f"{day.isoformat()}.json"
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).astimezone()
    except OSError:
        return None


def _data_as_of(start: date, end: date) -> Optional[str]:
    """Oldest shard mtime in the range; None if any shard is missing."""
    oldest = None
    day = start
    while day <= end:
        mtime = _shard_mtime(day)
        if mtime is None:
            return None
        if oldest is None or mtime < oldest:
            oldest = mtime
        day += timedelta(days=1)
    return oldest.isoformat(timespec="minutes") if oldest else None


def _today() -> date:
    return datetime.now().astimezone().date()


def _month_start(today: date) -> date:
    return today.replace(day=1)


def _week_start(today: date) -> date:
    return today - timedelta(days=today.weekday())


def _round(v: Any, nd: int = 2) -> Any:
    if isinstance(v, float):
        return round(v, nd)
    return v


def _slim_project(p: Dict[str, Any]) -> Dict[str, Any]:
    # `hours` is billable hours, the figure earnings and pacing use.
    hours = p.get("hours", 0.0)
    non_billable = p.get("non_billable_hours", 0.0)
    return {
        "name": p.get("name"),
        "hours": _round(hours),
        "billable_hours": _round(hours),
        "non_billable_hours": _round(non_billable),
        "total_hours": _round(p.get("total_hours", hours + non_billable)),
        "earnings": _round(p.get("earnings")),
        "rate": p.get("rate"),
        "rate_source": p.get("rate_source"),
        "billable": p.get("billable"),
    }


def _resolve_target(name, project_targets, projects_config):
    proj_def = projects_config.get(name, {}) or {}
    billing_type = proj_def.get("billing_type")
    hour_tracking = proj_def.get("hour_tracking")
    target = project_targets.get(name)
    if not target and billing_type == "fixed_monthly" and hour_tracking in ("required", "soft"):
        target = proj_def.get("target_hours")
    elif not target and billing_type == "hourly_with_cap":
        target = proj_def.get("cap_hours")
    return target, proj_def, billing_type, hour_tracking


def _tool_error(exc: Exception) -> Dict[str, Any]:
    return {"error": str(exc), "error_type": type(exc).__name__}


# --------------------------------------------------------------------------
# Core builders (pure functions over the data layer; unit-tested directly)
# --------------------------------------------------------------------------

def build_overview() -> Dict[str, Any]:
    prefs = load_preferences()
    _require_enabled(prefs)
    today = _today()

    daily = calculate_period_earnings("daily")
    weekly = calculate_period_earnings("weekly")
    monthly = calculate_period_earnings("monthly")
    projection = calculate_monthly_projection()

    def period(d):
        return {
            "total": _round(d.get("total", 0.0)),
            "rev_share": _round(d.get("rev_share", 0.0)),
            "hours": _round(d.get("hours", 0.0)),
            "non_billable_hours": _round(d.get("non_billable_hours", 0.0)),
            "total_hours": _round(d.get("total_hours", d.get("hours", 0.0))),
            "projects": [_slim_project(p) for p in d.get("all_projects", [])],
        }

    payload = {
        "today": period(daily),
        "this_week": period(weekly),
        "this_month": period(monthly),
        "projection": {
            "projected_earnings": _round(projection.get("projected_earnings")),
            "fixed_monthly_total": _round(projection.get("fixed_monthly_total")),
            "rev_share_amount": _round(projection.get("rev_share_amount")),
            "projected_variable": _round(projection.get("projected_variable")),
            "daily_average": _round(projection.get("daily_average")),
            "worked_days": projection.get("worked_days"),
            "workable_days": projection.get("workable_days"),
            "total_business_days": projection.get("total_business_days"),
            "vacation_days": projection.get("vacation_days"),
            "vacation_source": projection.get("vacation_source"),
            "is_projection_capped": projection.get("is_projection_capped"),
        },
        "today_date": today.isoformat(),
    }
    return _finish(prefs, payload, _month_start(today), today)


def build_month_status() -> Dict[str, Any]:
    prefs = load_preferences()
    _require_enabled(prefs)
    today = _today()
    project_targets = prefs.get("project_targets", {}) or {}
    projects_config = prefs.get("projects", {}) or {}

    monthly = calculate_period_earnings("monthly")
    projection = calculate_monthly_projection()
    pace_options = workday_options(prefs, projection, today)
    by_name = {p.get("name"): p for p in monthly.get("all_projects", [])}

    names = list(by_name.keys())
    for name in list(project_targets) + list(projects_config):
        if name not in by_name:
            names.append(name)

    projects: List[Dict[str, Any]] = []
    attention: List[Dict[str, Any]] = []
    for name in dict.fromkeys(names):
        p = by_name.get(name, {"name": name, "hours": 0.0, "non_billable_hours": 0.0,
                               "total_hours": 0.0, "billable": False})
        target, proj_def, billing_type, hour_tracking = _resolve_target(
            name, project_targets, projects_config
        )
        row = _slim_project(p)
        row["billing_type"] = billing_type or ("hourly" if p.get("billable") else None)
        row["hour_tracking"] = hour_tracking
        row["cap_fill_date"] = p.get("cap_fill_date")
        row["cap_reached"] = p.get("cap_reached")
        row["target_hours"] = target

        if not (p.get("billable") or target or name in projects_config):
            continue
        if p.get("total_hours", p.get("hours", 0)) <= 0 and not target:
            continue

        if target:
            carryover_balance, prev_label = 0.0, ""
            if (billing_type == "fixed_monthly" and hour_tracking == "required") \
                    or billing_type == "hourly_with_cap":
                carryover_balance, prev_label = get_previous_month_balance(name)
            pacing = compute_pacing(
                p.get("hours", 0.0), target, carryover_balance, billing_type, proj_def, today=today,
                **pace_options,
            )
            row["carryover_hours"] = carryover_balance
            row["carryover_from"] = prev_label or None
            row["pacing"] = {k: _round(v, 3) for k, v in pacing.items()}
            _rank_attention(attention, name, pacing, billing_type)
        projects.append(row)

    attention.sort(key=lambda a: a["severity"])
    for a in attention:
        a.pop("severity", None)

    payload = {
        "today_date": today.isoformat(),
        "month_total": _round(monthly.get("total", 0.0)),
        "rev_share": _round(monthly.get("rev_share", 0.0)),
        "month_hours": _round(monthly.get("hours", 0.0)),
        "month_non_billable_hours": _round(monthly.get("non_billable_hours", 0.0)),
        "month_total_hours": _round(monthly.get("total_hours", monthly.get("hours", 0.0))),
        "hours_note": (
            "hours/billable_hours count toward earnings, targets, caps, carryover and the "
            "projection; non_billable_hours are shown for reference only."
        ),
        "projected_earnings": _round(projection.get("projected_earnings")),
        "is_projection_capped": projection.get("is_projection_capped"),
        "worked_days": projection.get("worked_days"),
        "workable_days": projection.get("workable_days"),
        "projects": projects,
        "attention": attention,
    }
    return _finish(prefs, payload, _month_start(today), today)


def _rank_attention(attention, name, pacing, billing_type):
    """Append an attention item for this project, if any. Lower severity sorts first."""
    band = pacing["band"]
    base = {
        "project": name,
        "band": band,
        "hours_needed": _round(pacing["hours_needed"]),
        "remaining_biz_days": pacing["remaining_biz_days"],
        "hours_per_remaining_day": _round(pacing["hours_per_remaining_day"]),
    }
    if band in ("cap_out_of_reach", "way_behind"):
        attention.append({**base, "severity": 0, "reason": pacing["label"]})
    elif band == "behind":
        attention.append({**base, "severity": 1, "reason": pacing["label"]})
    elif (billing_type == "hourly_with_cap" and pacing["cycle_end"]
          and pacing["remaining_biz_days"] is not None
          and pacing["remaining_biz_days"] <= 3 and pacing["hours_needed"] > 0):
        attention.append({
            **base, "severity": 2,
            "reason": f"Billing cycle ends {pacing['cycle_end']} with hours still unfilled",
        })
    elif band == "over_target":
        attention.append({
            **base, "severity": 3,
            "reason": "Over target: extra hours beyond the cap/target are not billable this cycle",
        })
    elif band == "well_ahead":
        attention.append({
            **base, "severity": 4,
            "reason": "Well ahead: hours here could move to a project that is behind",
        })


def build_projection() -> Dict[str, Any]:
    prefs = load_preferences()
    _require_enabled(prefs)
    today = _today()
    projection = calculate_monthly_projection()
    payload = {"today_date": today.isoformat(), **projection}
    return _finish(prefs, payload, _month_start(today), today)


def describe_rule(name: str, defn: Dict[str, Any]) -> str:
    bt = defn.get("billing_type", "hourly")
    if bt == "hourly_with_cap":
        s = f"{name}: hourly at ${defn.get('hourly_rate', 0):g}/h, capped at {defn.get('cap_hours', 0):g}h"
        lbd = defn.get("last_billed_date")
        if lbd:
            try:
                start, end = toggl_data.get_lbd_billing_cycle_bounds(lbd)
                cutoff = billing_log.cutoff_for(name, lbd)
                if cutoff is not None and billing_log.is_midday(cutoff):
                    since = cutoff.astimezone().strftime("%Y-%m-%d %H:%M")
                    s += (f"; billed through {since} (the cap filled mid-day; later time counts "
                          f"toward the next period), billing cycle {since} to {end.isoformat()}")
                else:
                    s += f"; unbilled since {lbd}, billing cycle {start.isoformat()} to {end.isoformat()}"
            except ValueError:
                s += f"; last billed {lbd}"
        else:
            s += " per calendar month; overflow hours carry to next month"
        return s
    if bt == "fixed_monthly":
        amt = defn.get("monthly_amount", 0)
        tracking = defn.get("hour_tracking", "none")
        s = f"{name}: fixed ${amt:g}/month (guaranteed income)"
        if tracking == "required":
            s += f"; {defn.get('target_hours', 0):g}h expected, over/under rolls forward as carryover"
        elif tracking == "soft":
            s += f"; {defn.get('target_hours', 0):g}h soft target, no carryover"
        else:
            s += "; no hour tracking"
        return s
    rate = defn.get("hourly_rate")
    return f"{name}: hourly" + (f" at ${rate:g}/h" if rate else " at the Toggl project rate") + ", no cap"


def build_project_rules() -> Dict[str, Any]:
    prefs = load_preferences()
    _require_enabled(prefs)
    today = _today()
    projects_config = prefs.get("projects", {}) or {}
    ym = today.strftime("%Y-%m")

    rules = [describe_rule(n, d) for n, d in projects_config.items() if isinstance(d, dict)]
    upwork_linked = upwork_push.linked_contracts(prefs)
    for name in upwork_linked:
        rules.append(
            f"{name}: billed through Upwork; log time in {upwork_push.STEP_MINUTES}-minute steps "
            f"(10, 20, 30 min...), not {upwork_push.DEFAULT_STEP_MINUTES}"
        )
    for name, hours in (prefs.get("project_targets") or {}).items():
        rules.append(f"{name}: monthly hour target {hours:g}h")
    for name, rate in (prefs.get("retainer_hourly_rates") or {}).items():
        if name not in projects_config:
            rules.append(f"{name}: legacy retainer hourly override ${rate:g}/h")

    payload = {
        "today_date": today.isoformat(),
        "projects": projects_config,
        "project_targets": prefs.get("project_targets", {}),
        "retainer_hourly_rates": prefs.get("retainer_hourly_rates", {}),
        "monthly_rev_share": {ym: (prefs.get("monthly_rev_share") or {}).get(ym, 0)},
        "vacation_days_per_month": prefs.get("vacation_days_per_month"),
        "billing_step_minutes": {
            "default": upwork_push.DEFAULT_STEP_MINUTES,
            **{name: upwork_push.STEP_MINUTES for name in upwork_linked},
        },
        "days_off_keywords": prefs.get("days_off_keywords", []),
        "rules_plain_english": rules + [
            "Entries marked non-billable in Toggl never count toward earnings, targets, caps, "
            "carryover, the projection, invoices or Gusto; they are reported separately. "
            "Exceptions: on a Toggl plan without billable rates (the free plan) or with "
            "'Assume all hours are billable' on, every entry counts."
        ],
        "pacing_bands": (
            "Bands on pace_ratio (hours% / calendar%): >=1.5 well_ahead, >=1.15 ahead, "
            ">=0.85 on_pace, >=0.5 behind, else way_behind. Percentage >105 over_target, "
            ">=100 complete, >=95 almost. Capped projects in the last 2 business days "
            "needing >8h/day read cap_out_of_reach."
        ),
    }
    payload["data_as_of"] = datetime.now().astimezone().isoformat(timespec="minutes")
    if prefs.get("mcp_anonymize", False):
        payload["rules_plain_english"] = ["(hidden: anonymization is on)"]
        payload = _maybe_anonymize(prefs, payload)
    return payload


def build_billing_periods(project: Optional[str] = None) -> Dict[str, Any]:
    """The billing log: every closed period per capped project. Local file only."""
    prefs = load_preferences()
    _require_enabled(prefs)
    anonymize = bool(prefs.get("mcp_anonymize", False))
    projects_config = prefs.get("projects", {}) or {}
    log = billing_log.load_log()
    names = [n for n, d in projects_config.items()
             if isinstance(d, dict) and d.get("billing_type") == "hourly_with_cap"]
    names += [n for n in log.get("projects", {}) if n not in names]
    if project:
        wanted = project.strip().casefold()
        names = [n for n in names if n.casefold() == wanted]
        if not names:
            raise ValueError(f"No capped project named {project!r}.")
    out: Dict[str, Any] = {}
    for name in names:
        defn = projects_config.get(name) or {}
        cutoff = billing_log.cutoff_for(name, defn.get("last_billed_date"), log)
        rows = []
        for record in billing_log.periods(name, log):
            row = {k: record.get(k) for k in (
                "id", "start", "billed_through", "hours_billed", "cap_hours", "hourly_rate",
                "over_cap_hours", "destination", "source", "supersedes", "closed_at")}
            if record.get("hours_billed") is not None and record.get("hourly_rate") is not None:
                row["amount_billed"] = round(record["hours_billed"] * record["hourly_rate"], 2)
            if not anonymize:
                row["note"] = record.get("note") or ""
                row["reference"] = record.get("reference") or ""
                row["summary"] = billing_log.describe_period(record)
            rows.append(row)
        out[name] = {
            "last_billed_date": defn.get("last_billed_date"),
            "billed_through": cutoff.isoformat(timespec="minutes") if cutoff else None,
            "periods": rows,
        }
    payload = {
        "today_date": _today().isoformat(),
        "projects": out,
        "note": (
            "billed_through is where the project's unbilled time starts; time after it counts "
            "toward the next period. Periods are closed in the dashboard (Mark billed), not here."
        ),
        "data_as_of": datetime.now().astimezone().isoformat(timespec="minutes"),
    }
    return _maybe_anonymize(prefs, payload)


def build_time_entries(start: str, end: str, project: Optional[str] = None) -> Dict[str, Any]:
    prefs = load_preferences()
    _require_enabled(prefs)
    try:
        start_d = date.fromisoformat(start)
        end_d = date.fromisoformat(end)
    except ValueError as exc:
        raise ValueError(f"Dates must be YYYY-MM-DD: {exc}") from exc
    if end_d < start_d:
        start_d, end_d = end_d, start_d
    if (end_d - start_d).days + 1 > MAX_ENTRY_RANGE_DAYS:
        raise ValueError(f"Range too long: at most {MAX_ENTRY_RANGE_DAYS} days per call")

    start_dt = datetime.combine(start_d, datetime.min.time()).astimezone()
    end_dt = datetime.combine(end_d, datetime.max.time()).astimezone()
    entries = get_entries_for_range(start_dt, end_dt)
    projects_map = get_projects()

    days: Dict[str, Dict[str, Any]] = {}
    total_seconds = 0
    non_billable_seconds = 0
    for e in entries:
        if e.get("duration", 0) <= 0 or not e.get("start"):
            continue
        pname = projects_map.get(str(e.get("project_id")), {}).get("name") or "(no project)"
        if project and pname.lower() != project.lower():
            continue
        try:
            start_local = datetime.fromisoformat(e["start"].replace("Z", "+00:00")).astimezone()
        except ValueError:
            continue
        day_key = start_local.date().isoformat()
        billable = toggl_data.is_billable_entry(e)
        bucket = days.setdefault(day_key, {"date": day_key, "hours": 0.0,
                                           "non_billable_hours": 0.0, "entries": []})
        bucket["entries"].append({
            "entry_id": e.get("id"),
            "project": pname,
            "description": e.get("description") or "",
            "start": start_local.isoformat(timespec="minutes"),
            "hours": _round(e["duration"] / 3600),
            "billable": billable,
        })
        bucket["hours"] += e["duration"] / 3600
        total_seconds += e["duration"]
        if not billable:
            bucket["non_billable_hours"] += e["duration"] / 3600
            non_billable_seconds += e["duration"]

    for b in days.values():
        b["hours"] = _round(b["hours"])
        b["non_billable_hours"] = _round(b["non_billable_hours"])
        b["entries"].sort(key=lambda x: x["start"])

    payload = {
        "start": start_d.isoformat(),
        "end": end_d.isoformat(),
        "project_filter": project,
        "total_hours": _round(total_seconds / 3600),
        "billable_hours": _round((total_seconds - non_billable_seconds) / 3600),
        "non_billable_hours": _round(non_billable_seconds / 3600),
        "days": [days[k] for k in sorted(days)],
    }
    return _finish(prefs, payload, start_d, end_d)


GUSTO_LOGIN_TIMEOUT_SECONDS = 120


def build_gusto_hours(start: Optional[str] = None, end: Optional[str] = None,
                      session_factory=None) -> Dict[str, Any]:
    """Shifts in the user's Gusto timesheet, compared with cached Toggl entries
    for the Gusto project. Reads Gusto live through the app's Chrome window
    (0 Toggl calls); never writes to Gusto."""
    import gusto_client
    import gusto_sync

    prefs = load_preferences()
    _require_enabled(prefs)
    project_name = (prefs.get("gusto_project") or "").strip()
    company_slug = prefs.get("gusto_company_slug") or ""
    if not company_slug:
        raise ValueError("Gusto is not connected. Log in under Settings → Integrations → Gusto.")
    today = _today()
    try:
        start_d = date.fromisoformat(start) if start else _month_start(today)
        end_d = date.fromisoformat(end) if end else today
    except ValueError as exc:
        raise ValueError(f"Dates must be YYYY-MM-DD: {exc}") from exc
    if end_d < start_d:
        start_d, end_d = end_d, start_d
    if (end_d - start_d).days + 1 > MAX_ENTRY_RANGE_DAYS:
        raise ValueError(f"Range too long: at most {MAX_ENTRY_RANGE_DAYS} days per call")

    session_factory = session_factory or (
        lambda slug: gusto_client.open_session(
            slug, login_timeout_seconds=GUSTO_LOGIN_TIMEOUT_SECONDS))
    try:
        # The push's lock: a read must not drive the window mid-push.
        with gusto_sync.run_lock(gusto_sync.LOCK_FILE), session_factory(company_slug) as session:
            shifts = session.list_shifts(session.tracker_id(), start_d, end_d)
    except gusto_sync.SyncBusy:
        raise ValueError("A Gusto push is running right now. Try again in a minute.")
    except Exception as exc:  # noqa: BLE001 - Chrome, Playwright, or Gusto: report, don't drop the call
        raise ValueError(f"Could not read Gusto: {exc}") from exc

    days: Dict[str, Dict[str, Any]] = {}
    for shift in shifts:
        day = shift.get("date") or ""
        bucket = days.setdefault(day, {"date": day, "hours": 0.0, "shifts": []})
        bucket["shifts"].append({
            "start": shift.get("clock_in"),
            "end": shift.get("clock_out"),
            "hours": _round((shift.get("minutes") or 0) / 60),
            "note": "; ".join(shift.get("notes") or []),
        })
        bucket["hours"] += (shift.get("minutes") or 0) / 60
    for b in days.values():
        b["hours"] = _round(b["hours"])
        b["shifts"].sort(key=lambda s: s["start"] or "")

    payload: Dict[str, Any] = {
        "start": start_d.isoformat(),
        "end": end_d.isoformat(),
        "project": project_name or None,
        "gusto_total_hours": _round(sum(s.get("minutes") or 0 for s in shifts) / 60),
        "gusto_days": [days[k] for k in sorted(days)],
    }
    # The comparison is cache-only like every other read; a missing day only
    # drops the comparison, not the Gusto numbers.
    try:
        project_id = gusto_sync._project_id(project_name, get_projects()) if project_name else None
        if project_id is None:
            raise ValueError("No Toggl project is set to push to Gusto.")
        # Days after today have no finished hours and are never cached.
        toggl_end = min(end_d, today)
        entries = get_entries_for_range(
            datetime.combine(start_d, datetime.min.time()).astimezone(),
            datetime.combine(toggl_end, datetime.max.time()).astimezone(),
        ) if start_d <= toggl_end else []
        payload["comparison"] = gusto_sync.compare_hours(
            entries, project_id, shifts, gusto_sync.load_state(gusto_sync.STATE_FILE))
        payload["comparison"]["toggl_through"] = toggl_end.isoformat()
        payload["data_as_of"] = _data_as_of(start_d, toggl_end) if start_d <= toggl_end else None
    except (CacheMissError, ValueError) as exc:
        payload["comparison"] = None
        payload["comparison_error"] = str(exc)
        payload["data_as_of"] = None
    payload["gusto_as_of"] = datetime.now().astimezone().isoformat(timespec="minutes")
    return _maybe_anonymize(prefs, payload)


def build_upwork_push() -> Dict[str, Any]:
    """Upwork manual time each linked project still needs, from the cache only.

    The same plan the dashboard and the browser extension use: 10-minute
    segments for every Upwork week that is still open, which are already in
    the local "added" ledger, and drift issues.
    """
    prefs = load_preferences()
    _require_enabled(prefs)
    now = datetime.now().astimezone()
    contracts = upwork_push.linked_contracts(prefs)
    state = upwork_push.load_state()
    start, end = upwork_push.window_for(now)
    entries = get_entries_for_range(start, end) if contracts else []
    projects_map = get_projects() if contracts else {}
    out = []
    for name, contract in contracts.items():
        pid = next((p for p, info in projects_map.items() if (info or {}).get("name") == name), None)
        if pid is None:
            out.append({"project": name, "contract_id": contract, "error": "Toggl project not found"})
            continue
        plan = upwork_push.plan(entries, pid, name, contract, state, now)
        out.append({
            "project": name,
            "contract_id": contract,
            "summary": upwork_push.project_line(plan),
            "weeks": plan["weeks"],
            "segments": [
                {k: seg[k] for k in ("date", "start", "end", "minutes", "memo", "added")}
                for seg in plan["segments"]
            ],
            "issues": plan["issues"],
        })
    payload = {
        "projects": out,
        "step_minutes": upwork_push.STEP_MINUTES,
        "rules": (
            "Upwork weeks run Monday-Sunday UTC and lock the next Monday 12:00 UTC. Each week's "
            "segments total floor-to-10 of the Toggl minutes, so Upwork never exceeds Toggl. "
            "`added` comes from the local ledger (the browser extension records each Save); "
            "to check against Upwork itself, compare with Upwork's timesheet for the contract."
        ),
        "extension_last_seen": state.get("extension_seen") or None,
    }
    payload["data_as_of"] = _data_as_of(start.date(), min(end.date(), _today()))
    return _maybe_anonymize(prefs, payload)


def build_data_freshness() -> Dict[str, Any]:
    prefs = load_preferences()
    today = _today()
    ttl = prefs.get("cache_ttl_today", 1800)
    today_mtime = _shard_mtime(today)
    today_age = (datetime.now().astimezone() - today_mtime).total_seconds() if today_mtime else None

    projects_file = CACHE_DIR / "projects.json"
    try:
        projects_age = datetime.now().timestamp() - projects_file.stat().st_mtime
    except OSError:
        projects_age = None

    return {
        "mcp_enabled": bool(prefs.get("mcp_enabled", False)),
        "mcp_anonymize": bool(prefs.get("mcp_anonymize", False)),
        "mcp_write_enabled": bool(prefs.get("mcp_write_enabled", False)),
        "today_date": today.isoformat(),
        "today_shard_as_of": today_mtime.isoformat(timespec="minutes") if today_mtime else None,
        "today_shard_stale": (today_age is None) or (today_age > ttl),
        "this_week_as_of": _data_as_of(_week_start(today), today),
        "this_month_as_of": _data_as_of(_month_start(today), today),
        "projects_cache_age_seconds": int(projects_age) if projects_age is not None else None,
        "note": (
            "This server never calls Toggl. To refresh, open the Freelance Tracker "
            "dashboard or press Refresh Now there."
        ),
    }


# --------------------------------------------------------------------------
# MCP surface
# --------------------------------------------------------------------------

def _run(fn, *args, **kwargs) -> Dict[str, Any]:
    _enforce_cache_only()
    try:
        return fn(*args, **kwargs)
    except (DisabledError, CacheMissError, ValueError) as exc:
        return _tool_error(exc)


def _run_write(fn, **kwargs) -> Dict[str, Any]:
    """Writes report every failure as a tool error.

    A half-finished write must come back as a message the agent can read out,
    not an exception that drops the connection mid-conversation.
    """
    _enforce_cache_only()
    try:
        prefs = load_preferences()
        _require_enabled(prefs)
        return fn(prefs=prefs, **kwargs)
    except Exception as exc:  # noqa: BLE001 - deliberate: see docstring
        return _tool_error(exc)


@mcp.tool(annotations=ToolAnnotations(title='Earnings overview', read_only_hint=True))
def get_overview() -> Dict[str, Any]:
    """Today / this week / this month totals and hours, per-project, plus the month projection summary."""
    return _run(build_overview)


@mcp.tool(annotations=ToolAnnotations(title='Month status and pacing', read_only_hint=True))
def get_month_status() -> Dict[str, Any]:
    """Per-project month status with pacing (percentage, pace_ratio, hours needed per remaining business day) and a ranked `attention` list of projects that need hours. Start here for 'how is my month going'."""
    return _run(build_month_status)


@mcp.tool(annotations=ToolAnnotations(title='Month projection', read_only_hint=True))
def get_projection() -> Dict[str, Any]:
    """The full monthly earnings projection including the raw `trace` terms and days-off dates."""
    return _run(build_projection)


@mcp.tool(annotations=ToolAnnotations(title='Project billing rules', read_only_hint=True))
def get_project_rules() -> Dict[str, Any]:
    """Billing rules per project (hourly / capped / fixed monthly, caps, targets, last billed date), rev share, vacation settings, plus a plain-English rendering of each rule."""
    return _run(build_project_rules)


@mcp.tool(annotations=ToolAnnotations(title='Billing periods', read_only_hint=True))
def get_billing_periods(project: Optional[str] = None) -> Dict[str, Any]:
    """The billing log for capped hourly projects: each closed billing period
    (start, the timestamp it was billed through, hours billed, cap and rate at
    the time, hours over the cap, where it was billed) and `billed_through`,
    where unbilled time currently starts. A cutoff can fall inside a day when
    the cap filled mid-day; time after it belongs to the next period. Read
    only: periods are closed by the user in the dashboard. Optional `project`
    filters to one project by name."""
    return _run(build_billing_periods, project)


@mcp.tool(annotations=ToolAnnotations(title='List time entries', read_only_hint=True))
def get_time_entries(start: str, end: str, project: Optional[str] = None) -> Dict[str, Any]:
    """Cached Toggl time entries between two YYYY-MM-DD dates (inclusive, max 92 days), grouped by day. Optional exact project-name filter."""
    return _run(build_time_entries, start, end, project)


@mcp.tool(annotations=ToolAnnotations(title='Cache freshness', read_only_hint=True))
def get_data_freshness() -> Dict[str, Any]:
    """How fresh the cached data is, whether the server is enabled, and how to refresh."""
    return _run(build_data_freshness)


@mcp.tool(annotations=ToolAnnotations(title='Gusto hours', read_only_hint=True, open_world_hint=True))
def get_gusto_hours(start: Optional[str] = None, end: Optional[str] = None) -> Dict[str, Any]:
    """Hours actually in the user's Gusto contractor timesheet between two YYYY-MM-DD dates (default: this month to today, max 92 days), by day, compared with the cached Toggl entries of the project pushed to Gusto: totals, the difference, Toggl entries not in Gusto yet (`toggl_only`), and Gusto shifts with no matching entry (`gusto_only`). Read-only, but unlike the other tools it reads Gusto LIVE: it brings up the app's visible Chrome window and may need the user to approve a passkey (waits up to 2 minutes). Call it once per question, not in a loop."""
    return _run(build_gusto_hours, start, end)


@mcp.tool(annotations=ToolAnnotations(title='Upwork manual time to add', read_only_hint=True))
def get_upwork_push() -> Dict[str, Any]:
    """For each Toggl project linked to an Upwork contract: the manual-time segments (date, start, end, minutes, memo) for the Upwork weeks still open, which are already added (per the local ledger the browser extension keeps), how long until each week locks, and drift issues. Cache-only, 0 Toggl calls. Use it to remind the user before Monday's lock or to check against Upwork's own timesheet."""
    return _run(build_upwork_push)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Log one time entry", read_only_hint=False, destructive_hint=False
    )
)
def log_time(
    date: str,
    start_time: str,
    duration_minutes: int,
    project: str,
    description: Optional[str] = None,
    billable: bool = True,
    confirm: Optional[str] = None,
) -> Dict[str, Any]:
    """Log ONE new time entry to Toggl. `date` is YYYY-MM-DD and `start_time` is
    local 24-hour HH:MM. The preview flags any existing entry it would overlap.

    Two-step: call WITHOUT `confirm` to validate and get a preview plus a
    one-shot token, show that preview to the user, then call again with the
    SAME arguments plus `confirm=<token>` once they agree. One entry per call."""
    return _run_write(
        mcp_write.build_log_time,
        date_=date,
        start_time=start_time,
        duration_minutes=duration_minutes,
        project=project,
        description=description,
        billable=billable,
        confirm=confirm,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Edit one time entry",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
    )
)
def update_entry(
    entry_id: int,
    date: Optional[str] = None,
    start_time: Optional[str] = None,
    duration_minutes: Optional[int] = None,
    project: Optional[str] = None,
    description: Optional[str] = None,
    billable: Optional[bool] = None,
    on_date: Optional[str] = None,
    confirm: Optional[str] = None,
) -> Dict[str, Any]:
    """Change ONE existing time entry, given its `entry_id` from get_time_entries.
    Pass only the fields to change; the rest stay as they are. `on_date` narrows
    the lookup when you already know which day the entry is on. The preview shows
    before and after.

    Two-step: call WITHOUT `confirm` to validate and get a preview plus a
    one-shot token, show that preview to the user, then call again with the
    SAME arguments plus `confirm=<token>` once they agree. One entry per call."""
    return _run_write(
        mcp_write.build_update_entry,
        entry_id=entry_id,
        date_=date,
        start_time=start_time,
        duration_minutes=duration_minutes,
        project=project,
        description=description,
        billable=billable,
        on_date=on_date,
        confirm=confirm,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Delete one time entry", read_only_hint=False, destructive_hint=True
    )
)
def delete_entry(
    entry_id: int,
    on_date: Optional[str] = None,
    confirm: Optional[str] = None,
) -> Dict[str, Any]:
    """Delete ONE time entry, given its `entry_id`. Destructive and not undoable
    from here, so the preview must be read back to the user and explicitly agreed
    to. Delete one entry per call; never loop over a list of ids.

    Two-step: call WITHOUT `confirm` to validate and get a preview plus a
    one-shot token, show that preview to the user, then call again with the
    SAME arguments plus `confirm=<token>` once they agree. One entry per call."""
    return _run_write(
        mcp_write.build_delete_entry,
        entry_id=entry_id,
        on_date=on_date,
        confirm=confirm,
    )


@mcp.prompt()
def progress_checkin() -> str:
    """Discuss how the user's freelance month is going and where to put hours."""
    return (
        "Check in on my freelance month using the freelance-tracker tools.\n\n"
        "1. Call get_month_status first. Lead with the `attention` list: for each item, "
        "say the project, how many hours it still needs, and what that is per remaining "
        "business day. Quote those numbers rather than the pacing label.\n"
        "2. Then summarise the projection from the same response (projected vs. what is "
        "already earned; note if it is capped).\n"
        "3. Treat fixed_monthly projects as guaranteed income; do not suggest adding hours "
        "there unless a required-hours target is behind.\n"
        "4. Be direct. If I am behind, say so plainly; do not soften it.\n"
        "5. If a response contains `error`, tell me what it says instead of guessing. "
        "Data is only as fresh as `data_as_of`.\n"
        "6. This is a check-in, not a logging session: do not propose writing or "
        "changing entries unless I ask. If I do ask, one entry per call, and show "
        "me the preview before you confirm."
    )


def main() -> None:
    # Hand the real stdout back for the protocol stream; everything else keeps
    # going to stderr.
    _enforce_cache_only()
    sys.stdout = _REAL_STDOUT
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
