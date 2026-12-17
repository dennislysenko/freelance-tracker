"""Monthly project pacing: where a tracked project stands against its cycle.

Pure computation shared by the dashboard (which renders label + colour) and
the MCP server (which hands agents the underlying numbers). The decision tree
is documented in docs/SOT.md under "Pacing decision tree".

`compute_pacing` never touches Toggl. It only needs numbers the caller already
has plus the project definition; the LBD cycle helpers it calls are pure date
math.
"""

from __future__ import annotations

import calendar as _calendar
from datetime import date, timedelta

from toggl_data import (
    get_lbd_billing_cycle_bounds,
    get_lbd_cycle_progress,
    get_lbd_remaining_business_days,
)

GREEN = "#3fb950"
ORANGE = "#f0883e"
RED = "#f85149"
BLUE = "#58a6ff"

BAND_LABELS = {
    "over_target": "Over target",
    "complete": "Complete",
    "almost": "Almost there",
    "well_ahead": "Well ahead — ease off or bank hours",
    "ahead": "Ahead of pace",
    "on_pace": "On pace",
    "behind": "Behind — ramp up to stay on track",
    "way_behind": "Way behind — needs attention",
    "cap_out_of_reach": "Behind — cap out of reach",
}

BAND_COLORS = {
    "over_target": RED,
    "complete": ORANGE,
    "almost": ORANGE,
    "well_ahead": GREEN,
    "ahead": GREEN,
    "on_pace": GREEN,
    "behind": BLUE,
    "way_behind": BLUE,
    "cap_out_of_reach": BLUE,
}

# Bands that mean the project needs hours, most urgent first.
NEEDS_ATTENTION = ("cap_out_of_reach", "way_behind", "behind")


def _is_workday(d, is_day_off):
    return d.weekday() < 5 and not (is_day_off and is_day_off(d))


def _workday_progress(cycle_start, cycle_end, today, is_day_off, today_logged):
    """(elapsed workdays, work days) in [cycle_start, cycle_end].

    Today counts half until any time is logged on it, so the bar doesn't open
    each morning a full day behind.
    """
    days = []
    elapsed = 0.0
    d = cycle_start
    while d <= cycle_end:
        if _is_workday(d, is_day_off):
            days.append(d)
            if d < today:
                elapsed += 1
            elif d == today:
                elapsed += 1.0 if today_logged else 0.5
        d += timedelta(days=1)
    return elapsed, days


def _remaining_workdays(today, cycle_end, is_day_off):
    count = 0
    d = today + timedelta(days=1)
    while d <= cycle_end:
        if _is_workday(d, is_day_off):
            count += 1
        d += timedelta(days=1)
    return count


def workday_options(prefs, projection=None, today=None):
    """compute_pacing keyword arguments for the user's pacing preference.

    Reads `pace_by_workdays` (default on) and the days-off calendar (Google
    Calendar dates when connected; weekdays only otherwise). `projection` is
    the month projection, used to tell whether anything is logged today.
    0 Toggl calls.
    """
    if not prefs.get("pace_by_workdays", True):
        return {"by_workdays": False}
    today = today or date.today()
    from calendar_days_off import get_month_days_off

    months = {}

    def is_day_off(d):
        key = (d.year, d.month)
        if key not in months:
            try:
                info = get_month_days_off(d.year, d.month, prefs=prefs)
                months[key] = set(info.get("dates") or [])
            except Exception:
                months[key] = set()
        return d.isoformat() in months[key]

    worked = ((projection or {}).get("trace") or {}).get("worked_day_dates") or []
    return {
        "by_workdays": True,
        "is_day_off": is_day_off,
        "today_logged": today.isoformat() in worked,
    }


def warm_workday_calendar(prefs, today=None):
    """Resolve the days off every work-day-paced bar needs, off the main thread.

    Covers this month and each month of a capped project's billing cycle, so
    drawing the bars only reads answers that are already worked out.
    """
    if not prefs.get("pace_by_workdays", True):
        return
    today = today or date.today()
    months = {(today.year, today.month)}
    for defn in (prefs.get("projects") or {}).values():
        if defn.get("billing_type") != "hourly_with_cap" or not defn.get("last_billed_date"):
            continue
        try:
            d, end = get_lbd_billing_cycle_bounds(defn["last_billed_date"])
        except (TypeError, ValueError):
            continue
        while d <= end:
            months.add((d.year, d.month))
            d += timedelta(days=1)
    from calendar_days_off import get_month_days_off
    for year, month in sorted(months):
        get_month_days_off(year, month, prefs=prefs)


def _remaining_month_biz_days(today):
    days_in_month = _calendar.monthrange(today.year, today.month)[1]
    return sum(
        1 for d in range(today.day + 1, days_in_month + 1)
        if date(today.year, today.month, d).weekday() < 5
    )


def compute_pacing(hours, target, carryover_balance=0.0, billing_type=None,
                   proj_def=None, today=None, by_workdays=False, is_day_off=None,
                   today_logged=False):
    """Return the pacing state for one tracked project.

    Args:
        hours: hours logged in the cycle so far.
        target: monthly target / cap in hours (must be truthy).
        carryover_balance: signed carryover from the previous month; positive
            means over-delivered last month, which lowers this month's target.
        billing_type: the project's billing type, or None.
        proj_def: the project definition dict (used for `last_billed_date`).
        today: override for tests.
        by_workdays: measure elapsed time in work days (weekdays minus
            `is_day_off` dates) instead of calendar days; see workday_options.
        is_day_off: callable date -> bool for calendar days off.
        today_logged: whether anything is logged today; until then today
            counts as half a work day elapsed.

    Returns a dict with the numbers behind the label so callers can be as
    blunt as they like: `pace_ratio` (post-shrinkage), `raw_ratio`,
    `hours_needed`, `hours_per_remaining_day`, `remaining_biz_days`, plus
    `band`, `label`, `color`, `calendar_pct`, `clamped_pct`.
    """
    proj_def = proj_def or {}
    today = today or date.today()

    effective_target = max(0.1, float(target) - float(carryover_balance or 0.0))
    percentage = (hours / effective_target) * 100
    clamped_pct = min(percentage, 100)

    days_in_month = _calendar.monthrange(today.year, today.month)[1]
    calendar_pct = (today.day / days_in_month) * 100
    elapsed_days = today.day
    cycle_start = None
    cycle_end = None
    is_lbd = billing_type == 'hourly_with_cap' and bool(proj_def.get('last_billed_date'))
    if is_lbd:
        try:
            calendar_pct = get_lbd_cycle_progress(proj_def['last_billed_date'], today=today)
            cycle_start, cycle_end = get_lbd_billing_cycle_bounds(proj_def['last_billed_date'])
            elapsed_days = (today - cycle_start).days + 1 if today >= cycle_start else 0
        except ValueError:
            is_lbd = False

    if by_workdays:
        if not is_lbd:
            cycle_bounds = (date(today.year, today.month, 1),
                            date(today.year, today.month, days_in_month))
        else:
            cycle_bounds = (cycle_start, cycle_end)
        elapsed_work, workdays = _workday_progress(
            *cycle_bounds, today, is_day_off, today_logged)
        total_work = len(workdays)
        if today > cycle_bounds[1]:
            calendar_pct = 100.0
        elif total_work:
            calendar_pct = elapsed_work / total_work * 100
        # else: a cycle with no work days keeps the calendar-day share
        elapsed_days = elapsed_work

    raw_ratio = percentage / max(calendar_pct, 0.1)
    # Bayesian shrinkage toward neutral (1.0) early in the cycle: the ratio is
    # a noisy estimator when the denominator is tiny, so blend it with 1.0
    # weighted by elapsed days (full signal by day 5).
    shrink_weight = min(max(elapsed_days, 0) / 5.0, 1.0)
    pace_ratio = raw_ratio * shrink_weight + 1.0 * (1 - shrink_weight)

    if percentage > 105:
        band = "over_target"
    elif percentage >= 100:
        band = "complete"
    elif percentage >= 95:
        band = "almost"
    elif pace_ratio >= 1.5:
        band = "well_ahead"
    elif pace_ratio >= 1.15:
        band = "ahead"
    elif pace_ratio >= 0.85:
        band = "on_pace"
    elif pace_ratio >= 0.5:
        band = "behind"
    else:
        band = "way_behind"

    # Remaining business days in the cycle. Computed for every project so the
    # MCP side can report hours/day; only capped projects use it for banding.
    remaining_biz_days = None
    if by_workdays:
        remaining_biz_days = _remaining_workdays(today, cycle_bounds[1], is_day_off)
    elif is_lbd:
        try:
            remaining_biz_days = get_lbd_remaining_business_days(
                proj_def['last_billed_date'], today=today)
        except ValueError:
            remaining_biz_days = None
    else:
        remaining_biz_days = _remaining_month_biz_days(today)

    hours_needed = max(0.0, effective_target - hours)
    hours_per_remaining_day = None
    if remaining_biz_days:
        hours_per_remaining_day = hours_needed / remaining_biz_days

    # Late-cycle feasibility guard (capped projects only). The pace ratio
    # above still credits time that hasn't elapsed, so a cap that is
    # mathematically out of reach can still read "on pace" in the final
    # couple of days. If filling the cap would now need more than a full
    # workday (8h) per remaining business day, downgrade. Only ever turns
    # green -> "Behind"; with 3+ business days left this branch does nothing.
    if (billing_type == 'hourly_with_cap' and BAND_COLORS[band] == GREEN
            and calendar_pct >= 80
            and remaining_biz_days is not None and remaining_biz_days <= 2):
        if hours_needed > 0 and (
            remaining_biz_days == 0 or hours_needed / remaining_biz_days > 8.0
        ):
            band = "cap_out_of_reach"

    return {
        "effective_target": effective_target,
        "percentage": percentage,
        "clamped_pct": clamped_pct,
        "calendar_pct": calendar_pct,
        "elapsed_days": elapsed_days,
        "by_workdays": bool(by_workdays),
        # The work days the elapsed share counts, in order (work-day pacing only).
        "workdays": [d.isoformat() for d in workdays] if by_workdays else None,
        "raw_ratio": raw_ratio,
        "pace_ratio": pace_ratio,
        "band": band,
        "label": BAND_LABELS[band],
        "color": BAND_COLORS[band],
        "cycle_start": cycle_start.isoformat() if cycle_start else None,
        "cycle_end": cycle_end.isoformat() if cycle_end else None,
        "remaining_biz_days": remaining_biz_days,
        "hours_needed": hours_needed,
        "hours_per_remaining_day": hours_per_remaining_day,
    }
