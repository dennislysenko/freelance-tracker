"""Weekly push of one Toggl project's hours into Gusto contractor shifts.

Every Monday from 09:00 local, the previous Monday-Sunday week's finished
Toggl entries for the configured project become Gusto shifts on their real
dates, with the entry's description as the shift note (Gusto requires one).
The user reviews hours in Toggl; this sync is fully automatic.

Contract:
- **Only ever adds.** A Toggl entry pushed once is recorded in a local ledger
  and never pushed again. If it is later edited or deleted in Toggl, the
  mismatch is flagged for the user to fix in Gusto; the app never edits or
  deletes a Gusto shift (those are payroll records a manager may have seen).
- Entries added late to an already-synced week are pushed on the next run if
  they fall inside the lookback window; Gusto may refuse a locked day, which
  is reported, not retried forever.
- A shift already in Gusto with the same start and end is not added again, so
  a lost ledger cannot double-log.
- Non-billable Toggl entries are never pushed (they are not payable hours).
  One that is marked non-billable after it was pushed is flagged like an edit.
- The Gusto session is a browser login (see gusto_client). When it expires the
  run stops, the user is notified once a day, and nothing retries until they
  log in again.

The pure helpers (`sync_window`, `sync_due`, `plan_pushes`, `find_drift`)
carry the decisions and are unit tested; `run_sync` wires them to Toggl and
Gusto through injectable providers.
"""

from __future__ import annotations

import calendar
import fcntl
import json
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from preferences import APP_SUPPORT_DIR

STATE_FILE = APP_SUPPORT_DIR / "gusto_sync_state.json"
LOCK_FILE = APP_SUPPORT_DIR / "gusto_sync.lock"

SYNC_WEEKDAY = 0  # Monday
SYNC_HOUR = 9  # 09:00 local
RETRY_AFTER = timedelta(hours=1)  # first retry after a non-login failure; doubles each time
MAX_RETRY_AFTER = timedelta(hours=24)
# Month-end cutoff: all of a month's hours are due by DEADLINE_HOUR (local) on
# its last business day. The month-end push starts DEADLINE_PUSH_HOUR, leaving
# time for a passkey approval or a retry before the cutoff.
DEADLINE_HOUR = 15
DEADLINE_PUSH_HOUR = 13
DEADLINE_RETRY = timedelta(minutes=20)
LOOKBACK_DAYS = 35  # how far back late additions and edits are noticed
DEFAULT_NOTE = "Logged from Toggl"
# A shift entered by hand on another day for an entry's hours, noted
# "FOR 10/2: <the entry's note>" (the 10/2 work, logged on, say, 10/18).
OVERFLOW_NOTE = re.compile(r"^\s*FOR\s+(\d{1,2})/(\d{1,2})\s*:\s*(.*?)\s*$", re.IGNORECASE | re.DOTALL)
OVERFLOW_MAX_DAYS = 92  # how long after the work date such a shift may be
BACKFILL_START_HOUR = 9  # backfill shifts start at 09:00 local
BACKFILL_MAX_DAY_MINUTES = 24 * 60 - 1  # a combined backfill shift must still fit inside one day
ENTRY_TOLERANCE = timedelta(minutes=1)  # Gusto works in whole minutes


# --- state -----------------------------------------------------------------


def load_state(path: Path = STATE_FILE):
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("pushed", {})
            return data
    except Exception:
        pass
    return {"pushed": {}}


def save_state(state, path: Path = STATE_FILE):
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    tmp.replace(path)


# --- schedule --------------------------------------------------------------


def _sync_anchor(now):
    """The most recent Monday 09:00 at or before `now`."""
    monday = now.date() - timedelta(days=(now.weekday() - SYNC_WEEKDAY) % 7)
    anchor = datetime.combine(monday, datetime.min.time()).replace(hour=SYNC_HOUR)
    if now.tzinfo is not None:
        anchor = anchor.replace(tzinfo=now.tzinfo)
    if now < anchor:
        anchor -= timedelta(days=7)
    return anchor


def target_week(now):
    """(start, end) of the Monday-Sunday week the latest Monday run covers."""
    end = _sync_anchor(now).date() - timedelta(days=1)
    return end - timedelta(days=6), end


def sync_window(now, state, first_day=None, cycle_start=None):
    """Dates one run looks at: (start, end).

    `end` is the last day of the target week. `start` reaches back
    LOOKBACK_DAYS so late additions and edits are noticed, but never before
    `first_day` (the user's "push hours from" date) or, on a first run without
    one, before the target week itself, so enabling the sync does not suddenly
    backfill a month. With a billing cycle (`cycle_start`, the day after the
    last bill) the window also reaches back to it: every unbilled hour stays
    in view, even past the lookback, unless "push hours from" is later.
    """
    week_start, end = target_week(now)
    start = end - timedelta(days=LOOKBACK_DAYS - 1)
    recorded = state.get("first_day")
    floor = first_day or (date.fromisoformat(recorded) if recorded else week_start)
    if cycle_start and cycle_start <= end:
        start = min(start, cycle_start)
        if not first_day:
            floor = min(floor, cycle_start)
    return max(start, floor), end


def sync_due(now, state, enabled=True):
    """True when an automatic run should start now."""
    if not enabled or state.get("login_required"):
        return False
    _, end = target_week(now)
    synced = state.get("synced_through")
    if synced and date.fromisoformat(synced) >= end:
        return False
    last_attempt = state.get("last_attempt")
    if last_attempt and state.get("last_error"):
        try:
            if now - datetime.fromisoformat(last_attempt) < retry_delay(state):
                return False
        except (TypeError, ValueError):
            pass
    return True


def retry_delay(state):
    """Backoff after consecutive failures: 1h, 2h, 4h ... capped at 24h, so a
    persistent error (schema change, missing project) cannot pop the Gusto
    window up every hour."""
    failures = max(int(state.get("consecutive_failures") or 1), 1)
    return min(RETRY_AFTER * (2 ** (failures - 1)), MAX_RETRY_AFTER)


def manual_window(now, state, first_day=None, cycle_start=None):
    """Dates a "Push to Gusto" click covers: the lookback window through
    today. Only finished entries are pushed (a running timer is skipped), so
    the rest of today goes out with the next push; a click can therefore fill
    the month's cap with today's hours."""
    start, _ = sync_window(now, state, first_day, cycle_start)
    return start, now.date()  # start > end means nothing to push yet


def month_end_push_kind(day):
    """"cutoff" on the month's last business day, "early" on the business day
    before it (a redundancy push, so a missed cutoff-day run leaves only that
    day's hours outstanding), else None."""
    cutoff = last_business_day(day.year, day.month)
    if day == cutoff:
        return "cutoff"
    if day == previous_business_day(cutoff):
        return "early"
    return None


def deadline_push_due(now, state, enabled=True):
    """True when a month-end push should start: the month's last business day
    or the one before it, between DEADLINE_PUSH_HOUR and DEADLINE_HOUR, not
    yet done that day.

    Unlike the weekly run this ignores a pending login (the cutoff matters
    more than not nagging) and retries every DEADLINE_RETRY until the cutoff.
    """
    today = now.date()
    if not enabled or month_end_push_kind(today) is None:
        return False
    if state.get("deadline_pushed") == today.isoformat():
        return False
    if not (DEADLINE_PUSH_HOUR <= now.hour < DEADLINE_HOUR):
        return False
    last_attempt = state.get("last_attempt")
    if last_attempt and state.get("last_error"):
        try:
            attempted = datetime.fromisoformat(last_attempt)
            if attempted.date() == today and now - attempted < DEADLINE_RETRY:
                return False
        except (TypeError, ValueError):
            pass
    return True


def deadline_window(now, state, first_day=None, cycle_start=None):
    """The month-end push covers the lookback window through today."""
    start, _ = sync_window(now, state, first_day, cycle_start)
    return start, now.date()


def is_configured(prefs):
    """True when a Toggl project is set as the source of Gusto hours."""
    return bool(prefs.get("gusto_sync_enabled") and (prefs.get("gusto_project") or "").strip())


def held_needs_attention(held):
    """Held rows that still leave room under the cap.

    Once the cap is filled (room 0, which the split at the cap now always
    reaches) the held hours are just the month's surplus: the month is
    covered and nothing needs doing, so they no longer alert.
    """
    return [row for row in held or []
            if (row.get("room") or 0) >= 1 / 60 and not row.get("whole")]


def is_stale(now, state):
    """Last week not in Gusto yet, or something needs the user.

    Drives the orange dot on Export/Invoice. Unlike `sync_due` this ignores
    retry backoff: a failed run is still stale.
    """
    _, end = target_week(now)
    synced = state.get("synced_through")
    behind = not synced or date.fromisoformat(synced) < end
    today = now.date()
    month_due = (today == last_business_day(today.year, today.month)
                 and state.get("deadline_pushed") != today.isoformat())
    return bool(behind or month_due or state.get("login_required") or state.get("issues")
                or state.get("last_error") or held_needs_attention(state.get("held")))


def status_view(prefs, state, now=None, running=False):
    """Everything the dashboard and settings show about the Gusto sync."""
    now = now or datetime.now()
    configured = is_configured(prefs)
    week_start, week_end = target_week(now)
    due_day, payday = next_deadline(now)
    today = now.date()
    month_open = (today == last_business_day(today.year, today.month)
                  and state.get("deadline_pushed") != today.isoformat())
    due_today = month_open and now.hour < DEADLINE_HOUR
    missed_today = month_open and now.hour >= DEADLINE_HOUR
    issues = [issue.get("message", "") for issue in state.get("issues") or []]
    cap = cap_hours(prefs)
    cycle = billing_cycle(prefs)
    held = state.get("held") or []
    held_hours = round(sum(row.get("hours", 0) for row in held), 2)
    held_alert = bool(held_needs_attention(held))

    if running:
        meta = "Pushing\u2026"
    elif state.get("login_required"):
        meta = "Needs your Gusto passkey"
    elif state.get("last_error"):
        meta = "Last push failed"
    elif held_alert:
        meta = f"{held_hours:g}h over the {cap:g}h cap held back" if cap else f"{held_hours:g}h held back"
    elif issues:
        meta = f"{len(issues)} need{'s' if len(issues) == 1 else ''} attention"
    elif due_today:
        meta = f"Month's hours due today by {_hour_label(DEADLINE_HOUR)}"
    elif missed_today:
        meta = f"Month's hours missed the {_hour_label(DEADLINE_HOUR)} cutoff"
    elif is_stale(now, state):
        meta = f"{_short(week_start.isoformat())}\u2013{_short(week_end.isoformat())} not pushed"
    elif held and cap:
        meta = f"{cap:g}h cap filled \u00b7 up to date"
    else:
        synced = state.get("synced_through")
        meta = f"Up to date through {_short(synced)}" if synced else "Not pushed yet"

    last = state.get("last_result") or {}
    if last:
        last_text = (
            f"Pushed {last.get('pushed', 0)} shifts ({last.get('hours', 0):.2f}h) "
            + (f"on {_day_span(last['pushed_days'])}" if last.get("pushed_days")
               else f"for {_short(last['start'])}\u2013{_short(last['end'])}")
            if last.get("pushed") else
            f"Nothing new for {_short(last['start'])}\u2013{_short(last['end'])}"
        )
    else:
        last_text = ""
    return {
        "configured": configured,
        "stale": configured and not running and is_stale(now, state),
        "running": running,
        "meta": meta,
        "issues": issues,
        "error": state.get("last_error") or "",
        "login_required": bool(state.get("login_required")),
        "last_result": last_text,
        "last_success": state.get("last_success") or "",
        "next_deadline": (f"Hours due {due_day.strftime('%a %b %-d')} by {_hour_label(DEADLINE_HOUR)}"
                          f" \u00b7 payday {payday.strftime('%a %b %-d')}"),
        "project": prefs.get("gusto_project") or "",
        "company": prefs.get("gusto_company_slug") or "",
        "cap_hours": cap,
        "held": [held_text(row, cap) for row in held],
        "held_hours": held_hours,
        "held_alert": held_alert,
        "pushed_line": pushed_line(state, cap, now, cycle),
        "cycle_filled": cycle_filled(state, cap, now, cycle),
    }


def cycle_filled(state, cap, now=None, cycle=None):
    """True once the ledger holds the full cap for the period being billed:
    the project's billing cycle, else the current calendar month."""
    if not cap:
        return False
    now = now or datetime.now()
    if cycle:
        cutoff = getattr(cycle, "cutoff", None)
        period = period_key(cycle[0], cycle, at=cutoff or now)
    else:
        period = period_key(now.date())
    return pushed_hours_by_month(state, cycle).get(period, 0.0) >= cap - 1e-6


def pushed_line(state, cap=None, now=None, cycle=None):
    """"Gusto: 14.5h of 30h pushed for Nov · as of Mon Nov 16, 9:00 AM", or
    "for Oct 23–Nov 30" when the cap runs over a billing cycle.

    Counts the ledger (shifts this app pushed or matched), so it is as of
    the last successful push, not a live read of Gusto.
    """
    now = now or datetime.now()
    period = period_key(now.date(), cycle, at=now)
    hours = round(pushed_hours_by_month(state, cycle).get(period, 0.0), 2)
    of_cap = f" of {cap:g}h" if cap else ""
    text = f"Gusto: {hours:g}h{of_cap} pushed for {_month_label(period)}"
    checked = state.get("last_success")
    if checked:
        try:
            text += f" \u00b7 as of {datetime.fromisoformat(checked).strftime('%a %b %-d, %-I:%M %p')}"
        except ValueError:
            pass
    else:
        text += " \u00b7 not pushed yet"
    return text


# --- payday (for display) --------------------------------------------------


def _nth_weekday(year, month, weekday, n):
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year, month, weekday):
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day):
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def us_bank_holidays(year):
    """Federal holidays for `year` (observed dates), plus next New Year's Day
    when it is observed on Dec 31."""
    fixed = [(1, 1), (6, 19), (7, 4), (11, 11), (12, 25)]
    days = {_observed(date(year, m, d)) for m, d in fixed}
    days |= {
        _nth_weekday(year, 1, 0, 3),  # MLK
        _nth_weekday(year, 2, 0, 3),  # Presidents
        _last_weekday(year, 5, 0),  # Memorial
        _nth_weekday(year, 9, 0, 1),  # Labor
        _nth_weekday(year, 10, 0, 2),  # Columbus
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
    }
    days.add(_observed(date(year + 1, 1, 1)))
    return days


def is_business_day(day):
    return day.weekday() < 5 and day not in (us_bank_holidays(day.year) | us_bank_holidays(day.year - 1))


def last_business_day(year, month):
    """The month's last weekday that is not a bank holiday: the hours cutoff."""
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    day = nxt - timedelta(days=1)
    while not is_business_day(day):
        day -= timedelta(days=1)
    return day


def previous_business_day(day):
    day -= timedelta(days=1)
    while not is_business_day(day):
        day -= timedelta(days=1)
    return day


def payday_after(year, month):
    """Payday for a month's hours: the first business day after it ends."""
    day = date(year + (month == 12), month % 12 + 1, 1)
    while not is_business_day(day):
        day += timedelta(days=1)
    return day


def next_deadline(now):
    """(cutoff day, payday) for the month whose cutoff has not passed yet."""
    year, month = now.year, now.month
    cutoff = last_business_day(year, month)
    if now.date() > cutoff or (now.date() == cutoff and now.hour >= DEADLINE_HOUR):
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        cutoff = last_business_day(year, month)
    return cutoff, payday_after(year, month)


def _hour_label(hour):
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


# --- planning --------------------------------------------------------------


def _parse(ts):
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))


def is_billable(entry):
    """Toggl's per-entry billable flag, read by toggl_data.is_billable_entry
    (which ignores it on Toggl plans without billable rates)."""
    import toggl_data

    return toggl_data.is_billable_entry(entry)


def entry_bounds(entry):
    """(start, stop) as local aware datetimes, or None for a running timer."""
    duration = entry.get("duration") or 0
    if duration <= 0 or not entry.get("start"):
        return None
    start = _parse(entry["start"]).astimezone()
    if entry.get("stop"):
        stop = _parse(entry["stop"]).astimezone()
    else:
        stop = start + timedelta(seconds=duration)
    return start, stop


def _same_shift(shift, start, stop, note=None):
    """Does a Gusto shift represent this Toggl entry?

    Compares clock-in/out times. If Gusto returned no timestamps, falls back
    to day + duration + note, so a shift whose times are hidden still counts
    as present (erring towards "already there" rather than double-logging).
    """
    try:
        clock_in = _parse(shift["clock_in"])
        clock_out = _parse(shift["clock_out"])
    except (KeyError, TypeError, ValueError):
        minutes = round((stop - start).total_seconds() / 60)
        same_day = shift.get("date") == start.date().isoformat()
        same_length = shift.get("minutes") is not None and abs(int(shift["minutes"]) - minutes) <= 1
        same_note = note is None or note in (shift.get("notes") or [])
        return bool(same_day and same_length and same_note)
    return abs(clock_in - start) <= ENTRY_TOLERANCE and abs(clock_out - stop) <= ENTRY_TOLERANCE


def _shift_day(shift):
    """The local date a Gusto shift is on, or None."""
    try:
        return date.fromisoformat(str(shift.get("date"))[:10])
    except (TypeError, ValueError):
        try:
            return _parse(shift["clock_in"]).date()
        except (KeyError, TypeError, ValueError):
            return None


def _shift_minutes(shift):
    if shift.get("minutes") is not None:
        try:
            return int(shift["minutes"])
        except (TypeError, ValueError):
            pass
    try:
        return round((_parse(shift["clock_out"]) - _parse(shift["clock_in"])).total_seconds() / 60)
    except (KeyError, TypeError, ValueError):
        return 0


def _norm_note(text):
    return " ".join(str(text or "").split()).casefold()


def overflow_target(note, shift_day):
    """(work date, original note) named by a hand-entered overflow note.

    "FOR 10/2: design review" on a 10/18 shift -> (Oct 2, "design review").
    The year is the shift's own, or the one before when the work date would
    otherwise fall after the shift. None for any other note.
    """
    match = OVERFLOW_NOTE.match(note or "")
    if not match or shift_day is None:
        return None
    month, day = int(match.group(1)), int(match.group(2))
    for year in (shift_day.year, shift_day.year - 1):
        try:
            work = date(year, month, day)
        except ValueError:
            continue
        if 0 <= (shift_day - work).days <= OVERFLOW_MAX_DAYS:
            return work, match.group(3)
    return None


def _hand_entered_cover(shifts, claimed, entry_day, note, shared=frozenset()):
    """Gusto shifts the user entered by hand for this entry, or None.

    Times typed by hand rarely match Toggl to the minute, so the note decides:
    a shift on the entry's day with the entry's note, or shifts on any later
    day noted "FOR M/D: <note>" for this entry's day (an entry may be spread
    over several). A note may list several ("FOR 10/27: a", new line,
    "FOR 10/28: b"): such a combined shift covers each entry it names, so it
    stays available (`shared`) after the first one claims it. Returns
    (shifts, "note" | "overflow" | "combined").
    """
    wanted = _norm_note(note)
    same_day = next((s for s in shifts
                     if str(s.get("id")) not in claimed and _shift_day(s) == entry_day
                     and any(_norm_note(n) == wanted for n in s.get("notes") or [])), None)
    if same_day is not None:
        return [same_day], "note"
    overflow = []
    combined = False
    for s in shifts:
        if str(s.get("id")) in claimed and str(s.get("id")) not in shared:
            continue
        targets = [overflow_target(line, _shift_day(s))
                   for n in s.get("notes") or [] for line in str(n).splitlines() if line.strip()]
        targets = [t for t in targets if t]
        if any(t[0] == entry_day and _norm_note(t[1]) == wanted for t in targets):
            overflow.append(s)
            combined = combined or len(targets) > 1
    if not overflow:
        return None
    return overflow, "combined" if combined else "overflow"


def is_adopted(item):
    """A planned item Gusto already has: recorded in the ledger, never added."""
    return bool(item.get("existing_shift_id") or item.get("covered"))


def plan_pushes(entries, project_id, state, start, end, existing_shifts=()):
    """Entries that should become Gusto shifts, oldest first.

    An entry whose start and end already match a shift in Gusto carries that
    shift's id as `existing_shift_id`: the caller records it in the ledger
    (so later Toggl edits are still flagged) instead of adding it again.
    So does an entry the user already entered in Gusto by hand (matched by
    its note, see `_hand_entered_cover`); it also carries `covered` and the
    shifts' ids and minutes. Entries sharing a day and note share the
    hand-entered shifts: once those are claimed, the rest count as covered.
    """
    pushed = state.get("pushed", {})
    claimed = claimed_shift_ids(state)
    covered_keys = set()
    shared = set()  # combined "FOR ..." shifts: every entry they name may adopt them
    plan = []
    for entry in entries:
        if str(entry.get("project_id")) != str(project_id):
            continue
        record = pushed.get(str(entry.get("id")))
        if record is not None:
            rest = _remainder_item(entry, record, start, end)
            if rest:
                plan.append(rest)
            continue
        if not is_billable(entry):
            continue
        bounds = entry_bounds(entry)
        if bounds is None:
            continue
        entry_start, entry_stop = bounds
        if not (start <= entry_start.date() <= end):
            continue
        if entry_stop - entry_start < ENTRY_TOLERANCE:
            continue
        note = (entry.get("description") or "").strip() or DEFAULT_NOTE
        # A shift another entry already owns is not this entry's: two
        # overlapping entries must not both claim one shift.
        match = next((s for s in existing_shifts
                      if str(s.get("id")) not in claimed and _same_shift(s, entry_start, entry_stop, note)), None)
        item = {
            "existing_shift_id": match.get("id") if match else None,
            "toggl_id": str(entry.get("id")),
            "day": entry_start.date().isoformat(),
            "start": entry_start,
            "stop": entry_stop,
            "hours": (entry_stop - entry_start).total_seconds() / 3600,
            "note": note,
        }
        if match:
            claimed.add(str(match.get("id")))
        else:
            key = (entry_start.date(), _norm_note(note))
            cover = _hand_entered_cover(existing_shifts, claimed, entry_start.date(), note, shared)
            if cover:
                found, kind = cover
                claimed.update(str(s.get("id")) for s in found)
                if kind == "combined":
                    shared.update(str(s.get("id")) for s in found)
                covered_keys.add(key)
                item.update(existing_shift_id=found[0].get("id"), covered=kind,
                            existing_shift_ids=[str(s.get("id")) for s in found],
                            existing_shift_days={str(s.get("id")): (_shift_day(s) or entry_start.date()).isoformat()
                                                 for s in found},
                            covered_minutes=sum(_shift_minutes(s) for s in found))
            elif key in covered_keys:
                item.update(covered="shared", existing_shift_ids=[], covered_minutes=0)
        plan.append(item)
    plan.sort(key=lambda item: item["start"])
    return plan


def claimed_shift_ids(state):
    """Gusto shift ids the ledger already gives to some Toggl entry."""
    ids = set()
    for record in (state.get("pushed") or {}).values():
        for rec in (record, record.get("rest") or {}):
            if rec.get("shift_id"):
                ids.add(str(rec["shift_id"]))
            ids.update(str(i) for i in rec.get("shift_ids") or [])
    return ids


def covered_mismatches(plan, entries=(), project_id=None, state=None, shifts=None,
                       start=None, end=None):
    """Issues for hand-entered Gusto shifts whose length differs from Toggl.

    Such entries are never pushed (the user's shifts stand), so a difference
    is reported for the user to fix in Gusto rather than silently kept. It is
    re-checked every run against Gusto's current shifts for entries already
    in the ledger (`matched_by`), so the flag stays until the lengths agree,
    plus this run's newly matched entries in `plan` (all of them on a dry run).
    """
    groups = {}

    def row_for(day, note):
        return groups.setdefault((day, _norm_note(note)),
                                 {"day": day, "note": note, "toggl": 0.0, "gusto": 0, "ids": set(),
                                  "unknown": False})

    by_id = {str(s.get("id")): s for s in shifts or []}
    # The months this run listed: a shift dated inside them that Gusto no
    # longer returns was deleted (0h); one dated outside is just not listed.
    listed = None
    if start is not None and end is not None:
        listed = (start.replace(day=1), end.replace(day=calendar.monthrange(end.year, end.month)[1]))
    ledger = (state or {}).get("pushed") or {}
    current = {str(e.get("id")): e for e in entries if str(e.get("project_id")) == str(project_id)}
    for toggl_id, record in ledger.items():
        # Backfill shifts are checked per shift below; a combined hand-entered
        # shift covers several entries, so its length says nothing about one.
        if not record.get("matched_by") or record["matched_by"] in ("backfill", "combined"):
            continue
        day = record.get("day")
        entry = current.get(toggl_id)
        if not day or entry is None or start is None or not (start <= date.fromisoformat(day) <= end):
            continue
        bounds = entry_bounds(entry)
        if bounds is None or not is_billable(entry):
            continue
        row = row_for(day, (entry.get("description") or "").strip() or DEFAULT_NOTE)
        parts = [record] + ([record["rest"]] if record.get("rest") else [])
        row["toggl"] += (bounds[1] - bounds[0]).total_seconds() / 60
        shift_days = {}
        shift_ids = []
        for part in parts:
            shift_days.update(part.get("shift_days") or {})
            shift_ids += part.get("shift_ids") or []
        for shift_id in shift_ids:
            if str(shift_id) not in by_id:
                try:
                    shift_day = date.fromisoformat(shift_days[str(shift_id)])
                except (KeyError, TypeError, ValueError):
                    shift_day = None
                if shift_day is None or listed is None or not (listed[0] <= shift_day <= listed[1]):
                    row["unknown"] = True  # outside this run's listing: cannot tell
            elif str(shift_id) not in row["ids"]:
                row["ids"].add(str(shift_id))
                row["gusto"] += _shift_minutes(by_id[str(shift_id)])
    for item in plan:
        if (not item.get("covered") or item["covered"] == "combined"
                or ledger.get(item["toggl_id"], {}).get("matched_by")):
            continue
        row = row_for(item["day"], item["note"])
        row["toggl"] += item["hours"] * 60
        row["gusto"] += item.get("covered_minutes") or 0
    issues = []
    for row in groups.values():
        if row["unknown"]:
            continue
        if abs(row["toggl"] - row["gusto"]) > 1:
            label = date.fromisoformat(row["day"]).strftime("%a %b %-d")
            message = (f"{label} ({row['note']}): Gusto has {row['gusto'] / 60:g}h entered by hand, "
                       f"Toggl has {round(row['toggl'] / 60, 2):g}h. Not pushed; fix it in Gusto if needed")
            issues.append({"kind": "hand_entered_mismatch", "day": row["day"], "message": message})
    # Backfill shifts: each should still hold exactly what the app put there.
    expected, shift_day_of = {}, {}
    for record in ledger.values():
        for part in (record, record.get("rest") or {}):
            if part.get("matched_by") != "backfill":
                continue
            for shift_id, minutes in (part.get("shift_minutes") or {}).items():
                expected[shift_id] = expected.get(shift_id, 0) + minutes
                shift_day_of[shift_id] = (part.get("shift_days") or {}).get(shift_id)
    for shift_id, minutes in sorted(expected.items(), key=lambda kv: shift_day_of.get(kv[0]) or ""):
        try:
            shift_day = date.fromisoformat(shift_day_of[shift_id])
        except (TypeError, ValueError):
            continue
        if listed is None or not (listed[0] <= shift_day <= listed[1]):
            continue
        actual = _shift_minutes(by_id[shift_id]) if shift_id in by_id else 0
        if abs(actual - minutes) > 1:
            issues.append({
                "kind": "backfill_mismatch", "day": shift_day.isoformat(),
                "message": (f"{shift_day.strftime('%a %b %-d')}: the backfill shift has {actual / 60:g}h in Gusto, "
                            f"the app put {minutes / 60:g}h there. Not pushed again; fix it in Gusto"),
            })
    return issues


def _remainder_item(entry, record, start, end):
    """The unpushed tail of an entry that was split at the cap, or None."""
    if not record.get("partial") or record.get("rest") or not is_billable(entry):
        return None
    bounds = entry_bounds(entry)
    if bounds is None:
        return None
    try:
        rest_start = _parse(record["stop"])
    except (KeyError, TypeError, ValueError):
        return None
    rest_stop = bounds[1]
    if rest_stop - rest_start < ENTRY_TOLERANCE or not (start <= bounds[0].date() <= end):
        return None
    return {
        "existing_shift_id": None,
        "toggl_id": str(entry.get("id")),
        "rest_of": str(entry.get("id")),
        "day": bounds[0].date().isoformat(),
        "start": rest_start,
        "stop": rest_stop,
        "hours": (rest_stop - rest_start).total_seconds() / 3600,
        "note": (entry.get("description") or "").strip() or DEFAULT_NOTE,
    }


# --- cap -------------------------------------------------------------------


def cap_hours(prefs):
    """The Gusto project's monthly hour cap, or None when it has none.

    Read from the project's `hourly_with_cap` definition, so the push stops
    where the projection stops paying.
    """
    project = (prefs.get("gusto_project") or "").strip()
    defn = (prefs.get("projects") or {}).get(project) or {}
    if defn.get("billing_type") != "hourly_with_cap":
        return None
    cap = defn.get("cap_hours") or 0
    return float(cap) if cap > 0 else None


class Cycle(tuple):
    """A billing cycle: `(first day, last day)`, plus `cutoff` when the cycle
    starts inside its first day (the cap filled mid-day and the period was
    closed there). Time on the first day before `cutoff` is already billed."""

    cutoff = None

    def __new__(cls, first, last, cutoff=None):
        self = super().__new__(cls, (first, last))
        self.cutoff = cutoff
        return self


def billing_cycle(prefs):
    """(first, last) day of the Gusto project's billing cycle, or None.

    For an `hourly_with_cap` project with a last billed date the cap covers
    every unbilled hour since that bill, through the end of the following
    month (the same window the dashboard paces), not each calendar month.
    The billing log can put the cutoff inside a day (`Cycle.cutoff`): the
    cycle then starts on that day, at that time.
    """
    import billing_log

    project = (prefs.get("gusto_project") or "").strip()
    defn = (prefs.get("projects") or {}).get(project) or {}
    if defn.get("billing_type") != "hourly_with_cap" or not defn.get("last_billed_date"):
        return None
    try:
        last_billed = date.fromisoformat(str(defn["last_billed_date"]))
    except ValueError:
        return None
    year, month = (last_billed.year + 1, 1) if last_billed.month == 12 else (last_billed.year, last_billed.month + 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    cutoff = billing_log.cutoff_for(project, last_billed)
    if cutoff is not None and billing_log.is_midday(cutoff):
        return Cycle(cutoff.astimezone().date(), last, cutoff)
    return Cycle(last_billed + timedelta(days=1), last)


def period_key(day, cycle=None, at=None):
    """The cap period a day belongs to: its billing cycle "YYYY-MM-DD..YYYY-MM-DD",
    else its calendar month "YYYY-MM". A cycle that is exactly one calendar
    month keeps the month key, so month-end billing reads as before.

    When the cycle starts inside its first day, `at` (the moment in question)
    decides which side of the cutoff that day's time is on; without it the
    time counts as already billed."""
    if isinstance(day, str):
        day = date.fromisoformat(day[:10])
    if cycle and cycle[0] <= day <= cycle[1]:
        first, last = cycle
        cutoff = getattr(cycle, "cutoff", None)
        if cutoff is not None and day == first:
            if at is None:
                return day.isoformat()[:7]
            if isinstance(at, str):
                at = _parse(at)
            if at.tzinfo is None:
                at = at.astimezone()
            if at < cutoff:
                return day.isoformat()[:7]
        if first.day == 1 and (first.year, first.month) == (last.year, last.month) \
                and last.day == calendar.monthrange(last.year, last.month)[1]:
            return first.isoformat()[:7]
        return f"{first.isoformat()}..{last.isoformat()}"
    return day.isoformat()[:7]


def _item_period(item, cycle=None):
    """The cap period a planned or held item counts in: where its backfill
    lands (`bucket_day`), else its own start."""
    if item.get("bucket_day"):
        return period_key(item["bucket_day"], cycle, at=getattr(cycle, "cutoff", None))
    return period_key(item["day"], cycle, at=item.get("start"))


def _record_hours(record):
    try:
        return (_parse(record["stop"]) - _parse(record["start"])).total_seconds() / 3600
    except (KeyError, TypeError, ValueError):
        return 0.0


def _billed_backfill(rec, day, cycle):
    """True for a backfill part whose work was billed before `cycle` began,
    even though its shift is on a day inside it. `day` is the work day.

    Closed-month work lands on whatever day was free, so billing a period can
    leave its last backfill shifts dated after the cutoff.
    """
    if not cycle or rec.get("matched_by") != "backfill" or not day:
        return False
    cutoff = getattr(cycle, "cutoff", None)
    if cutoff is not None:
        try:
            return _parse(rec["start"]) < cutoff
        except (KeyError, TypeError, ValueError):
            pass
    return date.fromisoformat(day) < cycle[0]


def _billed_shift_minutes(state, cycle):
    """{shift id: {work month: minutes}} of backfilled work billed before `cycle` began."""
    minutes = {}
    for record in ((state or {}).get("pushed") or {}).values():
        for rec in (record, record.get("rest") or {}):
            work_day = rec.get("day") or record.get("day")
            if _billed_backfill(rec, work_day, cycle):
                for shift_id, part in (rec.get("shift_minutes") or {}).items():
                    months = minutes.setdefault(str(shift_id), {})
                    months[period_key(work_day)] = months.get(period_key(work_day), 0) + part
    return minutes


def pushed_hours_by_month(state, cycle=None):
    """Hours the ledger has put in Gusto (pushed or adopted), per cap period
    (`period_key`: the calendar month, or the billing cycle).

    Each Gusto shift counts once, even if an older ledger recorded two
    overlapping Toggl entries against the same shift. Backfilled work that was
    billed before the cycle counts in the month it was done, not its shift's:
    a shift's month can be the new cycle itself.
    """
    totals = {}
    seen = set()
    for record in (state.get("pushed") or {}).values():
        for rec in (record, record.get("rest") or {}):
            day = rec.get("bucket_day") or rec.get("day") or record.get("day")
            if not day or not rec.get("start"):
                continue
            if rec.get("bucket_day"):
                at = getattr(cycle, "cutoff", None)
            else:
                try:
                    at = _parse(rec["start"])
                except (TypeError, ValueError):
                    at = None
            work_day = rec.get("day") or record.get("day")
            billed = _billed_backfill(rec, work_day, cycle)
            month = period_key(work_day) if billed else period_key(day, cycle, at=at)
            shift = rec.get("shift_id") if rec.get("matched_by") != "backfill" else None
            if shift:
                if str(shift) in seen:
                    continue
                seen.add(str(shift))
            totals[month] = totals.get(month, 0.0) + _record_hours(rec)
    return totals


def gusto_hours_by_month(shifts, cycle=None, state=None):
    """Hours of every Gusto shift (pushed by the app or entered by hand) per cap period.

    With the ledger (`state`), backfilled work billed before the cycle counts
    in the month it was done, as in `pushed_hours_by_month`.
    """
    totals = {}
    billed_minutes = _billed_shift_minutes(state, cycle)
    for shift in shifts or []:
        day = _shift_day(shift)
        if day is None:
            continue
        try:
            at = _parse(shift["clock_in"])
        except (KeyError, TypeError, ValueError):
            at = None
        minutes = _shift_minutes(shift)
        for month, part in billed_minutes.get(str(shift.get("id")), {}).items():
            part = min(part, minutes)
            minutes -= part
            totals[month] = totals.get(month, 0.0) + part / 60
        if minutes:
            month = period_key(day, cycle, at=at)
            totals[month] = totals.get(month, 0.0) + minutes / 60
    return totals


def apply_cap(plan, state, cap, allow_surplus=False, shifts=None, cycle=None, split=True):
    """Split a plan into (to_push, held) so no cap period goes over `cap` hours.

    A period is a calendar month, or the project's billing cycle (`cycle`,
    see `billing_cycle`) for the days it covers. An item counts in the
    period of its `bucket_day` (a backfill: the day it lands on)
    else its own day.

    Each month fills in date order: hours already in Gusto count first, then
    planned entries oldest first. The entry that crosses the cap is split at
    the cap (to the whole minute): its first part is pushed as a shorter
    shift marked `partial`, the rest is held with everything after it that
    month, so the surplus is always the month's tail. Toggl is not changed.
    Shifts Gusto already has are never held. With `allow_surplus` (the
    user's explicit "push surplus") nothing is held; entries past the cap are
    pushed whole and marked `over_cap`. Held entries carry `room`: the hours
    still free under the cap.

    `shifts` are all of Gusto's shifts for the months the plan touches. A
    month counts as used whichever is more: what the ledger says the app put
    there, or what Gusto actually has, so hours entered by hand also fill
    the cap and are never topped up past it.

    With `split=False` ("keep entries whole") the crossing entry is not cut:
    it is held whole with the rest, marked `whole`, and the period stops a
    little under the cap.
    """
    if cap is None:
        return list(plan), []
    used = pushed_hours_by_month(state, cycle)
    for item in plan:
        if is_adopted(item):
            month = _item_period(item, cycle)
            used[month] = used.get(month, 0.0) + item["hours"]
    if shifts is not None:
        for month, hours in gusto_hours_by_month(shifts, cycle, state).items():
            used[month] = max(used.get(month, 0.0), hours)
    full = set()
    to_push, held = [], []
    for item in plan:
        month = _item_period(item, cycle)
        if is_adopted(item):
            to_push.append(item)
            continue
        if month not in full and used.get(month, 0.0) + item["hours"] <= cap + 1e-6:
            used[month] = used.get(month, 0.0) + item["hours"]
            to_push.append(item)
            continue
        if month not in full and not allow_surplus and split:
            room_minutes = int((cap - used.get(month, 0.0)) * 60 + 1e-6)
            if room_minutes >= 1:
                cut = item["start"] + timedelta(minutes=room_minutes)
                head = dict(item, stop=cut, hours=room_minutes / 60, partial=True,
                            toggl_stop=item["stop"])
                used[month] = used.get(month, 0.0) + head["hours"]
                to_push.append(head)
                item = dict(item, start=cut, hours=(item["stop"] - cut).total_seconds() / 3600,
                            split_from=item["toggl_id"])
        full.add(month)
        if allow_surplus:
            to_push.append(dict(item, over_cap=True))
        else:
            room = max(0.0, cap - used.get(month, 0.0))
            held.append(dict(item, room=room, **({} if split or room < 1 / 60 else {"whole": True})))
    return to_push, held


def held_by_month(held, cycle=None):
    """Held entries summed per cap period: [{month, hours, entries, room}]
    (`month` is the period key: "YYYY-MM", or a billing cycle)."""
    months = {}
    for item in held:
        month = _item_period(item, cycle)
        row = months.setdefault(month, {"month": month, "hours": 0.0, "entries": 0,
                                        "room": item.get("room", 0.0)})
        row["hours"] += item["hours"]
        row["entries"] += 1
        if item.get("whole"):
            row["whole"] = True
    return [dict(row, hours=round(row["hours"], 2), room=round(row["room"], 2))
            for _, row in sorted(months.items())]


def _month_label(month):
    """"Nov" for a month key, "Oct 23–Nov 30" for a billing cycle key."""
    if ".." in month:
        first, last = (date.fromisoformat(part) for part in month.split(".."))
        return f"{first.strftime('%b %-d')}\u2013{last.strftime('%b %-d')}"
    return date.fromisoformat(month + "-01").strftime("%b")


# --- backfill onto unworked days --------------------------------------------------------


def month_closed(day, now):
    """True once `day`'s month is past its Gusto cutoff (DEADLINE_HOUR on its
    last business day): its pay period is done, new shifts can't go there."""
    cutoff = last_business_day(day.year, day.month)
    return now.date() > cutoff or (now.date() == cutoff and now.hour >= DEADLINE_HOUR)


def first_open_day(day, now):
    """The first day of the earliest month, from `day`'s on, still open."""
    first = date(day.year, day.month, 1)
    while month_closed(first, now):
        first = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first


def overflow_note(work_day, note):
    """The note on a backfilled shift, the same format users type by hand."""
    return f"FOR {work_day.month}/{work_day.day}: {note}"


def mark_backfill(plan, now, after=None, cutoff=None):
    """Flag planned entries whose month is closed in Gusto for backfill.

    Only work after the last bill is moved: billed hours are already in
    Gusto. `after` is the last billed day; `cutoff` (a datetime) is used
    instead when the bill ended inside a day, so that day's later work still
    moves. Each flagged item counts in the cap period of the first open
    month (`bucket_day`), where its shifts will land.
    """
    for item in plan:
        if is_adopted(item):
            continue
        work = date.fromisoformat(item["day"])
        if cutoff is not None and item.get("start") is not None:
            if item["start"] < cutoff:
                continue
        elif after and work <= after:
            continue
        if month_closed(work, now):
            item["backfill"] = True
            item["bucket_day"] = first_open_day(work, now).isoformat()
    return plan


def backfill_days(first, last, busy):
    """Unworked days from `first` to `last`, earliest first: every day,
    weekday or weekend, that is not in `busy`."""
    days = []
    day = first
    while day <= last:
        if day not in busy:
            days.append(day)
        day += timedelta(days=1)
    return days


def place_backfill(plan, days, max_day_minutes=BACKFILL_MAX_DAY_MINUTES):
    """Lay backfill items onto unworked `days`: (placed plan, waiting, day shifts).

    One work day goes to one unworked day: the oldest work day takes the
    earliest unworked day, and so on, each with all of its entries, whatever
    they add up to. Only when there are more work days than unworked days are
    days doubled up, breadth first: the remaining work days go round the
    unworked days again in order, one each (a second on every day before any
    day gets a third), skipping a day that would pass `max_day_minutes`, a
    full day. What fits nowhere waits, with every work day after it, for the
    next run. An entry is never cut across days. Other items pass through.

    Each used day becomes ONE Gusto shift from BACKFILL_START_HOUR whose note
    lists the work it covers ("FOR 10/27: note 1", blank line, "FOR 10/28:
    note 2"); `day shifts` are those, with `covers` naming each item's part.
    A placed item carries `pieces` (its day and minutes) and `bf_key`.
    """
    groups = {}
    for item in plan:
        if item.get("backfill"):
            groups.setdefault(item["day"], []).append(item)
    work_days = sorted(groups)
    need = {work: sum(int(round(item["hours"] * 60)) for item in groups[work]) for work in work_days}
    used = {day: 0 for day in days}
    assigned = {}
    for work, day in zip(work_days, days):
        assigned[work] = day
        used[day] = need[work]
    stuck = False
    turn = 0  # whose turn it is to take the next extra work day
    for work in work_days[len(days):]:
        offset = None if stuck else next(
            (k for k in range(len(days))
             if used[days[(turn + k) % len(days)]] + need[work] <= max_day_minutes), None)
        if offset is None:
            stuck = True
            continue
        day = days[(turn + offset) % len(days)]
        assigned[work] = day
        used[day] += need[work]
        turn = (turn + offset + 1) % len(days)

    covers = {day: [] for day in days}
    placed, waiting = [], []
    for item in plan:
        if not item.get("backfill"):
            placed.append(item)
            continue
        day = assigned.get(item["day"])
        if day is None:
            waiting.append(item)
            continue
        minutes = int(round(item["hours"] * 60))
        key = f"{item['toggl_id']}:{'rest' if item.get('rest_of') else 'main'}"
        covers[day].append({"key": key, "toggl_id": item["toggl_id"], "work_day": item["day"],
                            "minutes": minutes, "note": item["note"]})
        placed.append(dict(item, bf_key=key, bucket_day=day.isoformat(),
                           pieces=[{"day": day.isoformat(), "minutes": minutes, "hours": minutes / 60}]))
    day_shifts = []
    for day in days:
        if not covers[day]:
            continue
        covers[day].sort(key=lambda cover: cover["work_day"])
        total = sum(cover["minutes"] for cover in covers[day])
        midnight = datetime(day.year, day.month, day.day).astimezone()
        # From 09:00, or earlier when the day holds more than fits before midnight.
        start = midnight + timedelta(minutes=min(BACKFILL_START_HOUR * 60, max(0, 24 * 60 - 1 - total)))
        lines = []
        for cover in covers[day]:
            line = overflow_note(date.fromisoformat(cover["work_day"]), cover["note"])
            if line not in lines:
                lines.append(line)
        day_shifts.append({"day": day.isoformat(), "start": start,
                           "stop": start + timedelta(minutes=total), "hours": total / 60,
                           "note": "\n\n".join(lines), "covers": covers[day]})
    return placed, waiting, day_shifts

def _ledger_match(entry_start, entry_stop, record, unmatched):
    """Shifts the push ledger says this entry became, if Gusto still has them
    exactly as recorded and Toggl still has the entry as it was pushed.

    Returns (matched shifts, held tail or None), or None when the ledger does
    not account for the entry (then plain time matching decides). Only what
    the app itself recorded is excused: a shift edited in Gusto by hand, or an
    entry changed in Toggl since, falls through and is reported as usual.
    """
    parts = [record] + ([record["rest"]] if record.get("rest") else [])
    try:
        toggl_stop = _parse(parts[-1]["stop"] if record.get("rest") else
                            record.get("toggl_stop") or record["stop"])
        if (abs(entry_start - _parse(record["start"])) > ENTRY_TOLERANCE
                or abs(entry_stop - toggl_stop) > ENTRY_TOLERANCE):
            return None
        found = []
        for part in parts:
            shift = next((s for s in unmatched if part.get("shift_id")
                          and str(s.get("id")) == str(part["shift_id"])), None)
            if shift is None:
                return None
            clock_in, clock_out = _parse(shift["clock_in"]), _parse(shift["clock_out"])
            if (abs(clock_in - _parse(part["start"])) > ENTRY_TOLERANCE
                    or abs(clock_out - _parse(part["stop"])) > ENTRY_TOLERANCE):
                return None
            found.append(shift)
    except (KeyError, TypeError, ValueError):
        return None
    held = None
    pushed_stop = _parse(parts[-1]["stop"])
    if entry_stop - pushed_stop >= ENTRY_TOLERANCE:
        held = (pushed_stop, entry_stop)
    return found, held


def compare_hours(entries, project_id, shifts, state=None):
    """Toggl entries for the project vs. shifts in Gusto, matched one to one.

    Returns hour totals for each side plus whatever is on only one side: Toggl
    entries no shift matches (not in Gusto yet) and shifts no entry matches
    (added or edited in Gusto by hand). Running timers are left out, and so
    are non-billable entries: they never belong in Gusto, so they only show
    up as `toggl_non_billable_hours`.

    With the push ledger (`state`), an entry is first matched to the Gusto
    shift ids the app recorded for it. An entry split at the monthly cap then
    matches its pushed part, and the unpushed tail is listed under
    `held_over_cap` instead of looking missing.
    """
    unmatched = list(shifts)
    pushed = (state or {}).get("pushed") or {}
    held_over_cap = []
    toggl_hours = 0.0
    non_billable_hours = 0.0
    toggl_only = []
    for entry in sorted(entries, key=lambda e: e.get("start") or ""):
        if str(entry.get("project_id")) != str(project_id):
            continue
        bounds = entry_bounds(entry)
        if bounds is None:
            continue
        entry_start, entry_stop = bounds
        hours = (entry_stop - entry_start).total_seconds() / 3600
        if not is_billable(entry):
            non_billable_hours += hours
            continue
        toggl_hours += hours
        record = pushed.get(str(entry.get("id")))
        if record and record.get("matched_by"):
            # Entered in Gusto by hand and adopted, or backfilled onto other days:
            # its shifts, whatever their days and times.
            ids = {str(i) for part in (record, record.get("rest") or {})
                   for i in part.get("shift_ids") or []}
            unmatched = [s for s in unmatched if str(s.get("id")) not in ids]
            continue
        by_ledger = _ledger_match(entry_start, entry_stop, record, unmatched) if record else None
        if by_ledger is not None:
            found, held = by_ledger
            for shift in found:
                unmatched.remove(shift)
            if held:
                held_over_cap.append({
                    "toggl_id": str(entry.get("id")),
                    "day": entry_start.date().isoformat(),
                    "start": held[0].astimezone().isoformat(timespec="minutes"),
                    "end": held[1].astimezone().isoformat(timespec="minutes"),
                    "hours": round((held[1] - held[0]).total_seconds() / 3600, 2),
                    "description": entry.get("description") or "",
                })
            continue
        note = (entry.get("description") or "").strip() or DEFAULT_NOTE
        match = next((s for s in unmatched if _same_shift(s, entry_start, entry_stop, note)), None)
        if match is not None:
            unmatched.remove(match)
            continue
        cover = _hand_entered_cover(unmatched, set(), entry_start.date(), note)
        # Entered by hand: matched by note, but only when the length agrees,
        # so a short or long shift still shows up on both sides.
        if cover and abs(sum(_shift_minutes(s) for s in cover[0]) - hours * 60) <= 1:
            ids = {str(s.get("id")) for s in cover[0]}
            unmatched = [s for s in unmatched if str(s.get("id")) not in ids]
            continue
        toggl_only.append({
            "toggl_id": str(entry.get("id")),
            "day": entry_start.date().isoformat(),
            "start": entry_start.isoformat(timespec="minutes"),
            "hours": round(hours, 2),
            "description": entry.get("description") or "",
        })
    gusto_hours = sum(s.get("minutes") or 0 for s in shifts) / 60
    return {
        "gusto_hours": round(gusto_hours, 2),
        "toggl_hours": round(toggl_hours, 2),
        "toggl_non_billable_hours": round(non_billable_hours, 2),
        "difference_hours": round(toggl_hours - gusto_hours, 2),
        "toggl_only": toggl_only,
        "held_over_cap": held_over_cap,
        "held_over_cap_hours": round(sum(h["hours"] for h in held_over_cap), 2),
        "gusto_only": sorted(unmatched, key=lambda s: (s.get("date") or "", s.get("clock_in") or "")),
    }


def find_drift(entries, project_id, state, start, end):
    """Pushed entries (within the window) whose Toggl copy changed, vanished,
    or was marked non-billable."""
    current = {
        str(e.get("id")): e for e in entries if str(e.get("project_id")) == str(project_id)
    }
    issues = []
    records = sorted(state.get("pushed", {}).items(), key=lambda kv: kv[1].get("start", ""))
    for toggl_id, record in records:
        day = record.get("day")
        if not day or not (start <= date.fromisoformat(day) <= end):
            continue
        label = date.fromisoformat(day).strftime("%a %b %-d")
        entry = current.get(toggl_id)
        if entry is None:
            issues.append({"kind": "deleted", "day": day,
                           "message": f"{label}: an entry pushed to Gusto was deleted in Toggl"})
            continue
        if not is_billable(entry):
            issues.append({"kind": "non_billable", "day": day,
                           "message": f"{label}: an entry pushed to Gusto was marked non-billable in Toggl"})
            continue
        bounds = entry_bounds(entry)
        if bounds is None:
            continue
        try:
            # Compare instants, not strings: a Mac time zone change (travel)
            # must not flag every pushed entry. A split entry ends in Toggl
            # where it did when it was split, not where its shift ends.
            rest = record.get("rest") or {}
            toggl_stop = rest.get("stop") or record.get("toggl_stop") or record["stop"]
            changed = (abs(bounds[0] - _parse(record["start"])) > ENTRY_TOLERANCE
                       or abs(bounds[1] - _parse(toggl_stop)) > ENTRY_TOLERANCE)
        except (KeyError, TypeError, ValueError):
            changed = True
        if changed:
            issues.append({"kind": "changed", "day": day,
                           "message": f"{label}: an entry's times changed in Toggl after it was pushed"})
    return issues


# --- orchestration ---------------------------------------------------------


def _default_entries(start, end):
    """Fresh from Toggl (1 call), never the day cache: past days are cached
    forever once written, so a cached day could be missing hours logged after
    it was fetched, and the push would under-report payroll. Raises on a rate
    limit or network error rather than pushing from stale or empty data."""
    import toggl_data

    start_dt = datetime.combine(start, datetime.min.time()).astimezone()
    end_dt = datetime.combine(end, datetime.max.time()).astimezone()
    return toggl_data.fetch_entries_fresh(start_dt, end_dt)


def _default_projects():
    import toggl_data

    return toggl_data.get_projects() or {}


def _project_id(project_name, projects):
    for pid, info in (projects or {}).items():
        if (info or {}).get("name") == project_name:
            return str(pid)
    return None


def run_sync(prefs, state, now=None, dry_run=False, window=None,
             session_factory=None, entries_provider=None, projects_provider=None,
             persist=None, allow_surplus=False):
    """Push due entries. Returns (new_state, summary).

    Hours past the project's monthly cap are held back and reported in
    `summary["held"]` unless `allow_surplus` (see `apply_cap`).

    Never raises for Gusto or Toggl failures; they are recorded in the state
    and summary instead. `window` overrides the computed (start, end) dates
    for manual runs. `persist(state)` is called after every successful write
    so a crash mid-run cannot forget a shift Gusto already has.
    """
    import gusto_client

    now = now or datetime.now()
    state = json.loads(json.dumps(state or {"pushed": {}}))
    state.setdefault("pushed", {})
    entries_provider = entries_provider or _default_entries
    projects_provider = projects_provider or _default_projects
    session_factory = session_factory or gusto_client.open_session
    persist = persist or (lambda _state: None)

    project_name = prefs.get("gusto_project") or ""
    company_slug = prefs.get("gusto_company_slug") or ""
    first_day_pref = prefs.get("gusto_sync_start_date") or ""
    first_day = date.fromisoformat(first_day_pref) if first_day_pref else None
    cycle = billing_cycle(prefs)
    backfill = bool(prefs.get("gusto_backfill_unworked_days"))
    whole = bool(prefs.get("gusto_keep_entries_whole"))

    start, end = window or sync_window(now, state, first_day, cycle[0] if cycle else None)
    if start > end:  # e.g. "push hours from" is in the future
        return state, {"start": end.isoformat(), "end": end.isoformat(), "pushed": 0,
                       "hours": 0.0, "adopted": 0, "planned": [], "issues": [], "error": None,
                       "login_required": False, "dry_run": dry_run, "empty": True,
                       "held": [], "over_cap_hours": 0.0}
    summary = {"start": start.isoformat(), "end": end.isoformat(), "pushed": 0, "hours": 0.0,
               "adopted": 0,
               "planned": [], "issues": [], "error": None, "login_required": False,
               "dry_run": dry_run, "held": [], "over_cap_hours": 0.0,
               "cap": cap_hours(prefs), "backfill_hours": 0.0, "backfill_waiting_hours": 0.0}
    if not dry_run:
        state["last_attempt"] = now.isoformat(timespec="seconds")
        if not state.get("first_day"):
            state["first_day"] = (first_day or start).isoformat()

    def fail(message, login=False):
        summary["error"] = message
        summary["login_required"] = login
        if not dry_run:
            state["last_error"] = message
            state["login_required"] = login
            state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
        return state, summary

    if not project_name:
        return fail("Choose which Toggl project to push to Gusto.")
    if not company_slug:
        return fail("Log in to Gusto first.", login=True)

    try:
        project_id = _project_id(project_name, projects_provider())
        if project_id is None:
            return fail(f"Toggl project {project_name!r} not found.")
        # With backfill on, read through yesterday: days after the push
        # window still count as worked or unworked. Only start..end is pushed.
        through = max(end, now.date() - timedelta(days=1)) if backfill else end
        entries = entries_provider(start, through) or []
    except Exception as exc:
        return fail(f"Could not read Toggl entries: {exc}")

    drift = find_drift(entries, project_id, state, start, end)
    failures = []
    day_shifts = []  # backfill: one combined shift per unworked day
    added_now = []  # shifts this run added: the mismatch check must see them
    try:
        with session_factory(company_slug) as session:
            tracker_id = session.tracker_id()
            timezone = session.browser_timezone()
            # Whole months (and the whole billing cycle), so the cap sees
            # every hour Gusto has in them.
            list_start = min(start, cycle[0] if cycle else start).replace(day=1)
            list_end = end.replace(day=calendar.monthrange(end.year, end.month)[1])
            existing = session.list_shifts(tracker_id, list_start, list_end)
            plan = plan_pushes(entries, project_id, state, start, end, existing)
            if backfill:
                mark_backfill(plan, now, after=cycle[0] - timedelta(days=1) if cycle else None,
                              cutoff=getattr(cycle, "cutoff", None))
            plan, held = apply_cap(plan, state, summary["cap"], allow_surplus,
                                   shifts=existing, cycle=cycle, split=not whole)
            if any(item.get("backfill") for item in plan):
                busy = {bounds[0].date(): "Toggl time" for bounds in
                        (entry_bounds(e) for e in entries if str(e.get("project_id")) == str(project_id))
                        if bounds}
                busy.update({_shift_day(sh): "Gusto shift" for sh in existing if _shift_day(sh)})
                first = min(date.fromisoformat(item["bucket_day"]) for item in plan if item.get("backfill"))
                # Through yesterday: a shift later today could still be in the future.
                last = now.date() - timedelta(days=1)
                free_days = backfill_days(first, last, busy)
                summary["backfill_days"] = {
                    "first": first.isoformat(), "last": last.isoformat(),
                    "unworked": [d.isoformat() for d in free_days],
                    "worked": {d.isoformat(): why for d, why in sorted(busy.items()) if first <= d <= last},
                }
                plan, waiting, day_shifts = place_backfill(
                    plan, free_days)
                summary["backfill_shifts"] = [_jsonable(shift) for shift in day_shifts]
                summary["backfill_waiting_hours"] = round(sum(item["hours"] for item in waiting), 2)
                summary["waiting_entries"] = [_jsonable(item) for item in waiting]
            summary["backfill_hours"] = round(
                sum(item["hours"] for item in plan if item.get("pieces")), 2)
            summary["held"] = held_by_month(held, cycle)
            summary["held_entries"] = [_jsonable(item) for item in held]
            summary["over_cap_hours"] = round(
                sum(item["hours"] for item in plan if item.get("over_cap")), 2)
            summary["planned"] = [_jsonable(item) for item in plan]
            # What the label names: the days the new shifts are on, and the
            # work days behind any backfilled ones. Not the window looked at.
            summary["backfill_work_days"] = sorted({item["day"] for item in plan if item.get("pieces")})
            pushed_days = []
            if dry_run:
                pushed_days = [item["day"] for item in plan
                               if not is_adopted(item) and not item.get("pieces")]
                pushed_days += [shift["day"] for shift in day_shifts]
                summary["pushed_days"] = sorted(set(pushed_days))
            if not dry_run:
                def add(start_at, stop_at, note, day_iso):
                    """Add one shift; its id, or None if Gusto refused it."""
                    try:
                        new_id = session.add_shift(tracker_id, start_at, stop_at, note, timezone)
                        added_now.append({"id": str(new_id), "date": day_iso,
                                          "minutes": round((stop_at - start_at).total_seconds() / 60)})
                        return new_id
                    except gusto_client.GustoLoginRequired:
                        raise
                    except gusto_client.GustoError as exc:
                        # The write may have landed even though the reply was
                        # unusable. Look before recording a refusal, or the
                        # next run would add the same hours again.
                        day = date.fromisoformat(day_iso)
                        claimed = claimed_shift_ids(state)
                        landed = next(
                            (sh for sh in session.list_shifts(tracker_id, day, day)
                             if str(sh.get("id")) not in claimed
                             and _same_shift(sh, start_at, stop_at, note)),
                            None,
                        )
                        if landed is None:
                            failures.append({"kind": "rejected", "day": day_iso,
                                             "message": f"{day.strftime('%a %b %-d')}: Gusto refused a shift ({exc})"})
                            return None
                        return landed.get("id")

                # Backfill first: one shift per day, recorded against every
                # entry it covers as soon as it is in Gusto.
                by_key = {item["bf_key"]: item for item in plan if item.get("pieces")}
                for shift in day_shifts:
                    shift_id = add(shift["start"], shift["stop"], shift["note"], shift["day"])
                    if shift_id is None:
                        continue
                    shift_id = str(shift_id)
                    summary["pushed"] += 1
                    pushed_days.append(shift["day"])
                    for cover in shift["covers"]:
                        item = by_key[cover["key"]]
                        if item.get("rest_of"):
                            record = state["pushed"][item["rest_of"]].setdefault("rest", {})
                        else:
                            record = state["pushed"].setdefault(item["toggl_id"], {})
                        if record.get("matched_by") != "backfill":
                            # Toggl times in start/stop (drift checks); the
                            # shifts, their days and this entry's minutes alongside.
                            record.update({
                                "shift_id": shift_id, "day": item["day"],
                                "start": item["start"].isoformat(timespec="seconds"),
                                "stop": item["stop"].isoformat(timespec="seconds"),
                                "pushed_at": now.isoformat(timespec="seconds"),
                                "matched_by": "backfill", "bucket_day": shift["day"],
                                "shift_ids": [], "shift_days": {}, "shift_minutes": {},
                            })
                            if item.get("partial"):
                                record["partial"] = True
                                record["toggl_stop"] = item["toggl_stop"].isoformat(timespec="seconds")
                        record["shift_ids"].append(shift_id)
                        record["shift_days"][shift_id] = shift["day"]
                        record["shift_minutes"][shift_id] = cover["minutes"]
                        summary["hours"] += cover["minutes"] / 60
                    persist(state)
                for item in by_key.values():
                    parent = state["pushed"].get(item.get("rest_of") or item["toggl_id"]) or {}
                    record = (parent.get("rest") or {}) if item.get("rest_of") else parent
                    got = sum((record.get("shift_minutes") or {}).values()) if record.get("matched_by") == "backfill" else 0
                    if 0 < got < item["hours"] * 60 - 1:
                        label = date.fromisoformat(item["day"]).strftime("%a %b %-d")
                        failures.append({"kind": "backfill_partial", "day": item["day"],
                                         "message": f"{label}: only {got / 60:g}h of this entry was backfilled; "
                                                    "add the rest in Gusto by hand"})

                for item in plan:
                    if item.get("pieces"):
                        continue
                    adopted = is_adopted(item)
                    if adopted:
                        shift_id = item.get("existing_shift_id")
                    else:
                        shift_id = add(item["start"], item["stop"], item["note"], item["day"])
                        if shift_id is None:
                            continue
                    record = {
                        "shift_id": shift_id,
                        "day": item["day"],
                        "start": item["start"].isoformat(timespec="seconds"),
                        "stop": item["stop"].isoformat(timespec="seconds"),
                        "pushed_at": now.isoformat(timespec="seconds"),
                    }
                    if item.get("rest_of"):
                        # The held tail of a split entry, pushed later (surplus).
                        state["pushed"][item["rest_of"]]["rest"] = record
                    else:
                        if item.get("partial"):
                            record["partial"] = True
                            record["toggl_stop"] = item["toggl_stop"].isoformat(timespec="seconds")
                        state["pushed"][item["toggl_id"]] = record
                    if item.get("covered"):
                        state["pushed"][item["toggl_id"]]["matched_by"] = item["covered"]
                        state["pushed"][item["toggl_id"]]["shift_ids"] = item.get("existing_shift_ids") or []
                        state["pushed"][item["toggl_id"]]["shift_days"] = item.get("existing_shift_days") or {}
                    if adopted:
                        state["pushed"][item["toggl_id"]]["adopted"] = True
                        summary["adopted"] += 1
                    else:
                        summary["pushed"] += 1
                        summary["hours"] += item["hours"]
                        pushed_days.append(item["day"])
                    persist(state)
                summary["pushed_days"] = sorted(set(pushed_days))
    except gusto_client.GustoLoginRequired as exc:
        return fail(str(exc), login=True)
    except Exception as exc:
        return fail(f"Gusto sync failed: {exc}")

    summary["issues"] = drift + covered_mismatches(
        plan, entries, project_id, state, list(existing) + added_now, start, end) + failures
    if not dry_run:
        state["issues"] = summary["issues"]
        state["synced_through"] = max(end.isoformat(), state.get("synced_through") or "")
        state["last_success"] = now.isoformat(timespec="seconds")
        state["last_result"] = {k: summary[k] for k in ("start", "end", "pushed", "hours")}
        if summary.get("pushed_days"):
            state["last_result"]["pushed_days"] = [summary["pushed_days"][0], summary["pushed_days"][-1]]
        state["held"] = summary["held"]
        state["last_error"] = None
        state["login_required"] = False
        state["consecutive_failures"] = 0
        today = now.date()
        if month_end_push_kind(today) and end >= today:
            state["deadline_pushed"] = today.isoformat()
    return state, summary


def _jsonable(value):
    """A plan item with its datetimes as ISO strings (pieces too)."""
    if isinstance(value, datetime):
        return value.isoformat(timespec="minutes")
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


class SyncBusy(RuntimeError):
    """Another process is already pushing to Gusto."""


@contextmanager
def run_lock(path: Path = LOCK_FILE):
    """Cross-process lock for a real push (the app and the CLI share a ledger).

    Without it, an overlapping `gusto_sync.py run` and the app's Monday run
    would both push the same entries, and the last to save would drop the
    other's ledger records.
    """
    with open(path, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncBusy("Another Gusto push is already running.")
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def run_locked(prefs, now=None, window=None, session_factory=None, state_path: Path = STATE_FILE,
               lock_path: Path = LOCK_FILE, **kwargs):
    """A real push under the lock, with the ledger loaded and saved inside it.

    Returns (state, summary). If another push holds the lock, nothing runs
    and the summary carries the error; the saved state is untouched.
    """
    try:
        with run_lock(lock_path):
            state = load_state(state_path)
            new_state, summary = run_sync(
                prefs, state, now=now, window=window, session_factory=session_factory,
                persist=lambda st: save_state(st, state_path), **kwargs,
            )
            save_state(new_state, state_path)
            return new_state, summary
    except SyncBusy as exc:
        start, end = window or (date.today(), date.today())
        return load_state(state_path), {
            "start": start.isoformat(), "end": end.isoformat(), "pushed": 0, "hours": 0.0,
            "adopted": 0, "planned": [], "issues": [], "error": str(exc),
            "login_required": False, "dry_run": False, "busy": True,
            "held": [], "over_cap_hours": 0.0,
        }


def held_text(row, cap=None):
    """"Nov: 1.25h over the 30h cap held back (0.5h still fits)", or once the
    cap is filled "Nov: 30h cap filled, 0.5h over not pushed"."""
    if cap and row.get("whole"):
        return (f"{_month_label(row['month'])}: {row['hours']:g}h held back to keep entries whole "
                f"({row['room']:g}h under the {cap:g}h cap)")
    if cap and not held_needs_attention([row]):
        return f"{_month_label(row['month'])}: {cap:g}h cap filled, {row['hours']:g}h over not pushed"
    cap_label = f"the {cap:g}h cap" if cap else "the cap"
    room = f" ({row['room']:g}h still fits)" if row.get("room") else ""
    return (f"{_month_label(row['month'])}: {row['hours']:g}h over {cap_label} "
            f"held back{room}")


def describe_result(summary):
    """One-line status for notifications and the settings pane."""
    if summary.get("error"):
        return summary["error"]
    if summary.get("empty"):
        return "Nothing to push yet"
    # The window that was looked at, and the days the shifts are actually on.
    span = f"{_short(summary['start'])}–{_short(summary['end'])}"
    days = _day_span(summary.get("pushed_days"))
    where = f"on {days}" if days else f"for {span}"
    extra = ""
    if summary.get("backfill_hours"):
        work = _day_span(summary.get("backfill_work_days"))
        extra += (f" · {summary['backfill_hours']:g}h of it is {work} work, put on unworked days"
                  " (its month is closed)" if work else
                  f" · {summary['backfill_hours']:g}h of it backfilled onto unworked days (closed-month work)")
    if summary.get("backfill_waiting_hours"):
        extra += f" · {summary['backfill_waiting_hours']:g}h waiting for an unworked day"
    if summary.get("dry_run"):
        new = [item for item in summary.get("planned", []) if not is_adopted(item)]
        shifts = (sum(1 for item in new if not item.get("pieces"))
                  + len(summary.get("backfill_shifts") or []))
        hours = sum(item["hours"] for item in new)
        held = "".join(f" · {held_text(row, summary.get('cap'))}" for row in summary.get("held") or [])
        if not shifts:
            return f"Nothing new to push for {span}{extra}{held}"
        return f"Would push {shifts} shifts ({hours:.2f}h) {where}{extra}{held}"
    if summary.get("pushed"):
        text = f"Pushed {summary['pushed']} shifts ({summary['hours']:.2f}h) {where}"
        if summary.get("over_cap_hours"):
            text += f", {summary['over_cap_hours']:.2f}h of it over the cap"
    else:
        text = f"Nothing new to push for {span}"
    text += extra
    text += "".join(f" · {held_text(row, summary.get('cap'))}" for row in summary.get("held") or [])
    if summary.get("issues"):
        text += f" · {len(summary['issues'])} need attention"
    return text


def _short(iso_day):
    return date.fromisoformat(iso_day).strftime("%b %-d")


def _day_span(days):
    """"Dec 1–Dec 6" for a list of ISO days (first to last), "Dec 1" for one day, "" for none."""
    days = sorted(days or [])
    if not days:
        return ""
    first, last = _short(days[0]), _short(days[-1])
    return first if first == last else f"{first}–{last}"


def default_window(prefs, state, now=None):
    """The dates a push covers when none are given: the same as the dashboard's
    Push to Gusto (through today), so a dry run previews the next real push."""
    first_day_pref = prefs.get("gusto_sync_start_date") or ""
    cycle = billing_cycle(prefs)
    return manual_window(now or datetime.now(), state,
                         date.fromisoformat(first_day_pref) if first_day_pref else None,
                         cycle[0] if cycle else None)


def preview_lines(summary):
    """A run's plan as text: the days considered for backfill, every shift in
    date order (and every entry not going to Gusto), issues, then the summary.
    Shared by the CLI and the Settings "Preview next push" button."""
    lines = []
    if summary.get("error"):
        return [summary["error"]]
    days = summary.get("backfill_days")
    if days:
        def label(isos):
            return ", ".join(date.fromisoformat(d).strftime("%b %-d") for d in isos) or "none"
        lines.append(f"  Backfill days, {label([days['first']])} to {label([days['last']])}:")
        lines.append(f"    unworked (used earliest first): {label(days['unworked'])}")
        for why in ("Toggl time", "Gusto shift"):
            skipped = [d for d, reason in days["worked"].items() if reason == why]
            if skipped:
                lines.append(f"    skipped, {why}: {label(skipped)}")
    # One list in date order: backfill shifts, shifts on their real dates, and
    # everything that is NOT going to Gusto, so every entry is accounted for.
    rows = []
    for shift in summary.get("backfill_shifts") or []:
        works = [(date.fromisoformat(c["work_day"]).strftime("%a %b %-d"), c["minutes"] / 60)
                 for c in shift["covers"]]
        names = []
        for name in dict.fromkeys(name for name, _ in works):
            hours = sum(h for n, h in works if n == name)
            names.append(name if len(set(n for n, _ in works)) == 1 else f"{name} {hours:g}h")
        text = (f"  {shift['day']}  {shift['start'][11:16]}-{shift['stop'][11:16]}  "
                f"{shift['hours']:.2f}h  [backfill of {', '.join(names)}]")
        text += "".join(f"\n      {line}" for line in shift["note"].split("\n\n"))
        rows.append((shift["day"], shift["start"], text))
    for key, tag in (("planned", ""), ("waiting_entries", "  [waiting for an unworked day]"),
                     ("held_entries", "  [held back, not pushed]")):
        for item in summary.get(key) or []:
            if item.get("pieces"):
                continue
            if key == "planned":
                tag = ("  (already in Gusto, entered by hand)" if item.get("covered")
                       else "  (already in Gusto)" if item.get("existing_shift_id") else "")
            rows.append((item["day"], item["start"],
                         f"  {item['day']}  {item['start'][11:16]}-{item['stop'][11:16]}  "
                         f"{item['hours']:.2f}h  {item['note']}{tag}"))
    for _, _, text in sorted(rows, key=lambda row: row[:2]):
        lines.append(text)
    for issue in summary["issues"]:
        lines.append(f"  ! {issue['message']}")
    lines.append(describe_result(summary))
    return lines


def main(argv=None):
    """CLI: `python gusto_sync.py login | dry-run | run [--start D --end D]`."""
    import argparse

    from preferences import load_preferences, save_preferences

    parser = argparse.ArgumentParser(description="Push Toggl hours to Gusto shifts.")
    parser.add_argument("command", choices=["login", "dry-run", "run"])
    parser.add_argument("--start")
    parser.add_argument("--end")
    args = parser.parse_args(argv)

    if args.command == "login":
        import gusto_client

        result = gusto_client.login()
        prefs = load_preferences()
        prefs["gusto_company_slug"] = result["company_slug"]
        save_preferences(prefs)
        state = load_state()
        state["login_required"] = False
        save_state(state)
        print(f"Logged in to Gusto ({result['company_slug']}).")
        return 0

    window = None
    if args.start or args.end:
        if not (args.start and args.end):
            parser.error("--start and --end go together")
        window = (date.fromisoformat(args.start), date.fromisoformat(args.end))

    prefs = load_preferences()
    if window is None:
        window = default_window(prefs, load_state())
    if args.command == "dry-run":
        _, summary = run_sync(prefs, load_state(), dry_run=True, window=window)
    else:
        _, summary = run_locked(prefs, window=window)
    print("\n".join(preview_lines(summary)))
    return 1 if summary["error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
