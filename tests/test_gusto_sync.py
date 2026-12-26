"""Gusto sync: schedule, payday, planning, drift, and run_sync against a fake
Gusto session. Nothing here launches Chrome or talks to Gusto."""

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import pytest

import gusto_client
import gusto_sync as g


PROJECT_ID = "111"
PREFS = {
    "gusto_sync_enabled": True,
    "gusto_project": "Acme",
    "gusto_company_slug": "acme-inc",
}


def _local(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm).astimezone()


def _entry(entry_id, start, minutes, desc="work", project_id=PROJECT_ID):
    stop = start + timedelta(minutes=minutes)
    utc = timezone.utc
    return {
        "id": entry_id,
        "project_id": int(project_id),
        "start": start.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stop": stop.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration": minutes * 60,
        "description": desc,
    }


class FakeSession:
    _next_id = 9000

    def __init__(self, existing=(), reject_days=(), login_required=False):
        self.existing = list(existing)
        self.reject_days = set(reject_days)
        self.login_required = login_required
        self.added = []

    def tracker_id(self):
        if self.login_required:
            raise gusto_client.GustoLoginRequired()
        return "12345"

    def browser_timezone(self):
        return "America/New_York"

    def list_shifts(self, tracker_id, start, end):
        return list(self.existing)

    def add_shift(self, tracker_id, clock_in, clock_out, note, timezone):
        if clock_in.date().isoformat() in self.reject_days:
            raise gusto_client.GustoError("day is locked")
        # Unique across sessions, like Gusto's own ids.
        FakeSession._next_id += 1
        shift_id = str(FakeSession._next_id)
        self.added.append({"id": shift_id, "clock_in": clock_in, "clock_out": clock_out,
                           "note": note, "timezone": timezone})
        return shift_id


def _factory(session):
    @contextmanager
    def factory(slug):
        assert slug == "acme-inc"
        yield session
    return factory


def _run(entries, state=None, session=None, now=None, window=None, persisted=None):
    session = session or FakeSession()
    return session, g.run_sync(
        PREFS, state or {"pushed": {}}, now=now or datetime(2026, 10, 12, 9, 30),
        window=window, session_factory=_factory(session),
        entries_provider=lambda start, end: entries,
        projects_provider=lambda: {PROJECT_ID: {"name": "Acme"}, "222": {"name": "Other"}},
        persist=(persisted.append if persisted is not None else None),
    )


# --- schedule ----------------------------------------------------------------


def test_target_week_is_previous_monday_to_sunday_after_9am():
    assert g.target_week(datetime(2026, 10, 12, 9, 0)) == (date(2026, 10, 5), date(2026, 10, 11))
    # Before 09:00 on Monday the run has not happened yet: still the week before.
    assert g.target_week(datetime(2026, 10, 12, 8, 59)) == (date(2026, 9, 28), date(2026, 10, 4))
    # Mid-week it stays on the last completed week.
    assert g.target_week(datetime(2026, 10, 15, 14, 0)) == (date(2026, 10, 5), date(2026, 10, 11))


def test_sync_due_respects_synced_through_login_and_backoff():
    monday = datetime(2026, 10, 12, 9, 5)
    assert g.sync_due(monday, {"synced_through": "2026-10-05"})
    assert not g.sync_due(monday, {"synced_through": "2026-10-11"})
    assert not g.sync_due(monday, {"login_required": True})
    assert not g.sync_due(monday, {}, enabled=False)
    failed = {"last_error": "boom", "last_attempt": "2026-10-12T09:01:00"}
    assert not g.sync_due(monday, failed)
    assert g.sync_due(datetime(2026, 10, 12, 10, 2), failed)


def test_first_run_does_not_backfill_beyond_target_week():
    start, end = g.sync_window(datetime(2026, 10, 12, 9, 30), {})
    assert (start, end) == (date(2026, 10, 5), date(2026, 10, 11))
    # With a recorded first day, the lookback reaches back to it.
    start, _ = g.sync_window(datetime(2026, 10, 26, 9, 30), {"first_day": "2026-10-05"})
    assert start == date(2026, 10, 5)
    # An explicit start date preference wins.
    start, _ = g.sync_window(datetime(2026, 10, 12, 9, 30), {}, first_day=date(2026, 10, 1))
    assert start == date(2026, 10, 1)


def test_manual_window_runs_through_today():
    # Today's finished entries go too, so a click can fill the month's cap.
    start, end = g.manual_window(datetime(2026, 10, 8, 15, 0), {"first_day": "2026-10-05"})
    assert (start, end) == (date(2026, 10, 5), date(2026, 10, 8))


# --- month-end deadline and payday -------------------------------------------


@pytest.mark.parametrize("year,month,cutoff,payday", [
    (2026, 10, date(2026, 10, 30), date(2026, 11, 2)),  # Oct 31 Sat; Nov 1 Sun
    (2027, 12, date(2027, 12, 30), date(2028, 1, 3)),  # Dec 31 observed New Year's
    (2025, 8, date(2025, 8, 29), date(2025, 9, 2)),  # Aug 31 Sun; Sep 1 Labor Day
    (2026, 11, date(2026, 11, 30), date(2026, 12, 1)),  # plain weekdays
])
def test_cutoff_is_last_business_day_and_payday_the_next_one(year, month, cutoff, payday):
    assert g.last_business_day(year, month) == cutoff
    assert g.payday_after(year, month) == payday


def test_next_deadline_rolls_over_at_the_cutoff_hour():
    assert g.next_deadline(datetime(2026, 10, 13, 10)) == (date(2026, 10, 30), date(2026, 11, 2))
    assert g.next_deadline(datetime(2026, 10, 30, 14, 59)) == (date(2026, 10, 30), date(2026, 11, 2))
    assert g.next_deadline(datetime(2026, 10, 30, 15, 0)) == (date(2026, 11, 30), date(2026, 12, 1))


def test_deadline_push_window_and_retries():
    assert g.deadline_push_due(datetime(2026, 10, 30, 13, 0), {})
    assert not g.deadline_push_due(datetime(2026, 10, 30, 12, 59), {})
    assert not g.deadline_push_due(datetime(2026, 10, 30, 15, 0), {})
    assert not g.deadline_push_due(datetime(2026, 10, 28, 13, 30), {})  # neither cutoff nor the day before
    assert not g.deadline_push_due(datetime(2026, 10, 30, 13, 0), {}, enabled=False)
    assert not g.deadline_push_due(datetime(2026, 10, 30, 14, 0), {"deadline_pushed": "2026-10-30"})
    # A pending login does not stop the month-end push (unlike the weekly one).
    assert g.deadline_push_due(datetime(2026, 10, 30, 13, 0), {"login_required": True})
    failed = {"last_error": "passkey", "last_attempt": "2026-10-30T13:00:00"}
    assert not g.deadline_push_due(datetime(2026, 10, 30, 13, 15), failed)
    assert g.deadline_push_due(datetime(2026, 10, 30, 13, 21), failed)


def test_deadline_and_manual_windows_include_the_cutoff_day():
    state = {"first_day": "2026-10-05"}
    assert g.deadline_window(datetime(2026, 10, 30, 13), state) == (date(2026, 10, 5), date(2026, 10, 30))
    assert g.manual_window(datetime(2026, 10, 30, 11), state)[1] == date(2026, 10, 30)
    assert g.manual_window(datetime(2026, 10, 29, 11), state)[1] == date(2026, 10, 29)


def test_run_on_cutoff_day_marks_month_pushed_and_clears_stale():
    now = datetime(2026, 10, 30, 13, 5)
    entries = [_entry(1, _local(2026, 10, 30, 9), 120, "morning")]
    session, (state, summary) = _run(entries, now=now,
                                     state={"pushed": {}, "synced_through": "2026-10-25"},
                                     window=(date(2026, 10, 26), date(2026, 10, 30)))
    assert summary["pushed"] == 1 and session.added[0]["note"] == "morning"
    assert state["deadline_pushed"] == "2026-10-30"
    assert not g.deadline_push_due(datetime(2026, 10, 30, 13, 30), state)
    view = g.status_view(PREFS, state, now=datetime(2026, 10, 30, 13, 30))
    assert not view["stale"]
    assert view["next_deadline"] == "Hours due Fri Oct 30 by 3 PM \u00b7 payday Mon Nov 2"


def test_cutoff_day_is_stale_until_the_month_is_pushed():
    state = {"synced_through": "2026-10-25", "pushed": {}}
    view = g.status_view(PREFS, state, now=datetime(2026, 10, 30, 9))
    assert view["stale"] and view["meta"] == "Month's hours due today by 3 PM"


# --- planning ----------------------------------------------------------------


def test_plan_filters_project_running_pushed_and_out_of_window():
    entries = [
        _entry(1, _local(2026, 10, 6, 9), 60, "a"),
        _entry(2, _local(2026, 10, 6, 11), 30, "", project_id="222"),
        {**_entry(3, _local(2026, 10, 7, 9), 60), "duration": -1, "stop": None},
        _entry(4, _local(2026, 10, 8, 9), 45, "already"),
        _entry(5, _local(2026, 10, 13, 9), 60, "next week"),
        _entry(6, _local(2026, 10, 9, 9), 90, "  "),
    ]
    state = {"pushed": {"4": {"day": "2026-10-08"}}}
    plan = g.plan_pushes(entries, PROJECT_ID, state, date(2026, 10, 5), date(2026, 10, 11))
    assert [item["toggl_id"] for item in plan] == ["1", "6"]
    assert plan[1]["note"] == g.DEFAULT_NOTE
    assert plan[0]["hours"] == 1.0


def test_plan_marks_entries_already_in_gusto():
    start = _local(2026, 10, 6, 9)
    existing = [{"id": "77", "clock_in": start.isoformat(),
                 "clock_out": (start + timedelta(hours=1)).isoformat()}]
    plan = g.plan_pushes([_entry(1, start, 60)], PROJECT_ID, {"pushed": {}},
                         date(2026, 10, 5), date(2026, 10, 11), existing)
    assert plan[0]["existing_shift_id"] == "77"


def test_drift_flags_changed_and_deleted_entries_only_in_window():
    start = _local(2026, 10, 6, 9)
    record = lambda day, s, e: {"day": day, "start": s.isoformat(timespec="seconds"),
                                "stop": e.isoformat(timespec="seconds")}
    state = {"pushed": {
        "1": record("2026-10-06", start, start + timedelta(hours=1)),
        "2": record("2026-10-07", start + timedelta(days=1), start + timedelta(days=1, hours=1)),
        "3": record("2026-10-08", start + timedelta(days=2), start + timedelta(days=2, hours=1)),
        "4": record("2026-09-01", start, start),
    }}
    entries = [
        _entry(1, start, 60),  # unchanged
        _entry(2, start + timedelta(days=1), 90),  # longer now
    ]  # 3 deleted; 4 outside window
    issues = g.find_drift(entries, PROJECT_ID, state, date(2026, 10, 5), date(2026, 10, 11))
    assert [i["kind"] for i in issues] == ["changed", "deleted"]


# --- run_sync ----------------------------------------------------------------


def test_run_pushes_records_and_persists_each_write():
    entries = [_entry(1, _local(2026, 10, 6, 9), 60, "a"), _entry(2, _local(2026, 10, 7, 9), 30, "b")]
    persisted = []
    session, (state, summary) = _run(entries, persisted=persisted)
    assert summary["pushed"] == 2 and summary["hours"] == 1.5 and not summary["error"]
    assert [a["note"] for a in session.added] == ["a", "b"]
    assert session.added[0]["timezone"] == "America/New_York"
    assert set(state["pushed"]) == {"1", "2"}
    assert state["synced_through"] == "2026-10-11"
    assert len(persisted) == 2
    # A second run pushes nothing again.
    session2, (_, summary2) = _run(entries, state=state)
    assert session2.added == [] and summary2["pushed"] == 0


def test_run_adopts_matching_gusto_shift_instead_of_adding():
    start = _local(2026, 10, 6, 9)
    session = FakeSession(existing=[{"id": "77", "clock_in": start.isoformat(),
                                     "clock_out": (start + timedelta(hours=1)).isoformat()}])
    _, (state, summary) = _run([_entry(1, start, 60)], session=session)
    assert session.added == []
    assert summary["adopted"] == 1 and summary["pushed"] == 0
    assert state["pushed"]["1"]["shift_id"] == "77"


def test_dry_run_writes_nothing_and_keeps_state():
    session = FakeSession()
    _, (state, summary) = (session, g.run_sync(
        PREFS, {"pushed": {}}, now=datetime(2026, 10, 12, 9, 30), dry_run=True,
        session_factory=_factory(session),
        entries_provider=lambda s, e: [_entry(1, _local(2026, 10, 6, 9), 60)],
        projects_provider=lambda: {PROJECT_ID: {"name": "Acme"}},
    ))
    assert session.added == []
    assert len(summary["planned"]) == 1
    assert "synced_through" not in state and "last_attempt" not in state


def test_login_required_stops_retries_until_cleared():
    _, (state, summary) = _run([_entry(1, _local(2026, 10, 6, 9), 60)],
                               session=FakeSession(login_required=True))
    assert summary["login_required"] and state["login_required"]
    assert not g.sync_due(datetime(2026, 10, 12, 11, 0), state)


def test_rejected_shift_is_reported_and_others_still_push():
    entries = [_entry(1, _local(2026, 10, 6, 9), 60), _entry(2, _local(2026, 10, 7, 9), 60)]
    session, (state, summary) = _run(entries, session=FakeSession(reject_days={"2026-10-06"}))
    assert summary["pushed"] == 1
    assert [i["kind"] for i in summary["issues"]] == ["rejected"]
    assert set(state["pushed"]) == {"2"}


def test_missing_project_or_login_fails_cleanly():
    _, summary = g.run_sync({**PREFS, "gusto_project": ""}, {"pushed": {}},
                            now=datetime(2026, 10, 12, 9, 30))
    assert "Choose which Toggl project" in summary["error"]
    _, summary = g.run_sync({**PREFS, "gusto_company_slug": ""}, {"pushed": {}},
                            now=datetime(2026, 10, 12, 9, 30))
    assert summary["login_required"]


# --- status ------------------------------------------------------------------


def test_status_is_stale_from_monday_until_last_week_is_pushed():
    synced = {"synced_through": "2026-10-04", "pushed": {}}
    sunday = g.status_view(PREFS, synced, now=datetime(2026, 10, 11, 20, 0))
    monday = g.status_view(PREFS, synced, now=datetime(2026, 10, 12, 9, 1))
    assert not sunday["stale"] and sunday["meta"] == "Up to date through Oct 4"
    assert monday["stale"] and monday["meta"] == "Oct 5–Oct 11 not pushed"
    done = g.status_view(PREFS, {"synced_through": "2026-10-11"}, now=datetime(2026, 10, 12, 10))
    assert not done["stale"]


def test_status_flags_attention_and_hides_when_unconfigured():
    state = {"synced_through": "2026-10-11", "issues": [{"message": "Tue Oct 6: changed"}]}
    view = g.status_view(PREFS, state, now=datetime(2026, 10, 12, 10))
    assert view["stale"] and view["meta"] == "1 needs attention"
    assert g.status_view({**PREFS, "gusto_sync_enabled": False}, state)["configured"] is False
    assert g.status_view(PREFS, state, running=True)["stale"] is False


# --- review fixes --------------------------------------------------------------


def test_retry_backoff_doubles_and_caps():
    assert g.retry_delay({"consecutive_failures": 1}) == timedelta(hours=1)
    assert g.retry_delay({"consecutive_failures": 3}) == timedelta(hours=4)
    assert g.retry_delay({"consecutive_failures": 10}) == timedelta(hours=24)
    state = {"last_error": "schema", "last_attempt": "2026-10-12T09:00:00", "consecutive_failures": 3}
    assert not g.sync_due(datetime(2026, 10, 12, 12, 0), state)
    assert g.sync_due(datetime(2026, 10, 12, 13, 1), state)


def test_failures_count_up_and_reset_on_success():
    _, (state, _) = _run([], session=FakeSession(login_required=True))
    assert state["consecutive_failures"] == 1
    _, (state, _) = _run([], state={**state, "login_required": False, "consecutive_failures": 1},
                         session=FakeSession(login_required=True))
    assert state["consecutive_failures"] == 2
    _, (state, _) = _run([], state=state)
    assert state["consecutive_failures"] == 0


def test_future_start_date_means_nothing_to_push_and_no_browser():
    def no_browser(slug):
        raise AssertionError("must not open Gusto")
    state, summary = g.run_sync(
        PREFS, {"pushed": {}}, now=datetime(2026, 10, 8, 12),
        window=(date(2026, 10, 9), date(2026, 10, 7)), session_factory=no_browser,
    )
    assert summary["empty"] and not summary["error"]
    assert g.describe_result(summary) == "Nothing to push yet"
    assert g.manual_window(datetime(2026, 10, 8, 12), {}, first_day=date(2026, 10, 9))[0] > \
        g.manual_window(datetime(2026, 10, 8, 12), {}, first_day=date(2026, 10, 9))[1]


def test_drift_ignores_time_zone_changes():
    start = datetime(2026, 10, 6, 13, 0, tzinfo=timezone.utc)
    stop = start + timedelta(hours=1)
    # Recorded while the Mac was in another zone: same instants, different offsets.
    other = timezone(timedelta(hours=-7))
    state = {"pushed": {"1": {"day": "2026-10-06",
                              "start": start.astimezone(other).isoformat(timespec="seconds"),
                              "stop": stop.astimezone(other).isoformat(timespec="seconds")}}}
    issues = g.find_drift([_entry(1, start, 60)], PROJECT_ID, state, date(2026, 10, 5), date(2026, 10, 11))
    assert issues == []


def test_shift_that_landed_despite_an_error_is_adopted_not_retried():
    start = _local(2026, 10, 6, 9)

    class LandsButErrors(FakeSession):
        def add_shift(self, tracker_id, clock_in, clock_out, note, timezone):
            self.existing.append({"id": "555", "clock_in": clock_in.isoformat(),
                                  "clock_out": clock_out.isoformat()})
            raise gusto_client.GustoError("Gusto accepted the shift but did not return it.")

    session = LandsButErrors()
    _, (state, summary) = _run([_entry(1, start, 60)], session=session)
    assert state["pushed"]["1"]["shift_id"] == "555"
    assert summary["issues"] == []


def test_same_shift_falls_back_to_day_duration_note_without_timestamps():
    start = _local(2026, 10, 6, 9)
    hidden = {"id": "9", "date": "2026-10-06", "minutes": 60, "clock_in": None,
              "clock_out": None, "notes": ["a"]}
    assert g._same_shift(hidden, start, start + timedelta(hours=1), "a")
    assert not g._same_shift(hidden, start, start + timedelta(hours=2), "a")
    assert not g._same_shift(hidden, start, start + timedelta(hours=1), "b")


def test_run_locked_refuses_while_another_push_holds_the_lock(tmp_path):
    lock = tmp_path / "sync.lock"
    state_path = tmp_path / "state.json"
    g.save_state({"pushed": {"x": {}}}, state_path)
    with g.run_lock(lock):
        state, summary = g.run_locked(PREFS, lock_path=lock, state_path=state_path,
                                      window=(date(2026, 10, 5), date(2026, 10, 11)))
    assert summary["busy"] and "already running" in summary["error"]
    assert state == {"pushed": {"x": {}}}


def test_run_locked_saves_ledger_under_the_lock(tmp_path):
    session = FakeSession()
    state, summary = g.run_locked(
        PREFS, now=datetime(2026, 10, 12, 9, 30), session_factory=_factory(session),
        state_path=tmp_path / "s.json", lock_path=tmp_path / "l.lock",
        entries_provider=lambda s, e: [_entry(1, _local(2026, 10, 6, 9), 60)],
        projects_provider=lambda: {PROJECT_ID: {"name": "Acme"}},
    )
    assert summary["pushed"] == 1
    assert "1" in g.load_state(tmp_path / "s.json")["pushed"]


def test_fresh_fetch_raises_instead_of_returning_cached_or_empty(monkeypatch):
    import toggl_data

    class Response:
        status_code = 402

    monkeypatch.setattr(toggl_data, "CACHE_ONLY", False)
    monkeypatch.setattr(toggl_data, "_get_api_token", lambda: "token")
    monkeypatch.setattr(toggl_data.requests, "get", lambda *a, **k: Response())
    monkeypatch.setattr(toggl_data, "log_api_request", lambda *a, **k: None)  # keep the real audit log clean
    monkeypatch.setattr(toggl_data, "_rate_limited", False)
    stored = []
    monkeypatch.setattr(toggl_data, "_store_entries_for_range", lambda *a: stored.append(a))
    with pytest.raises(toggl_data.TogglFetchError, match="rate limit"):
        toggl_data.fetch_entries_fresh(_local(2026, 10, 5, 0), _local(2026, 10, 11, 23))
    assert stored == []


def test_cutoff_missed_reads_as_missed_not_a_week_label():
    state = {"synced_through": "2026-10-25", "pushed": {}}
    view = g.status_view(PREFS, state, now=datetime(2026, 10, 30, 15, 30))
    assert view["stale"] and view["meta"] == "Month's hours missed the 3 PM cutoff"


def test_early_redundancy_push_the_business_day_before_the_cutoff():
    assert g.month_end_push_kind(date(2026, 10, 29)) == "early"
    assert g.month_end_push_kind(date(2026, 10, 30)) == "cutoff"
    assert g.month_end_push_kind(date(2026, 10, 28)) is None
    # Cutoff Fri Aug 29 2025 (Aug 31 is a Sunday): early is Thu Aug 28.
    assert g.month_end_push_kind(date(2025, 8, 28)) == "early"
    assert g.deadline_push_due(datetime(2026, 10, 29, 13, 0), {})
    assert not g.deadline_push_due(datetime(2026, 10, 29, 14, 0), {"deadline_pushed": "2026-10-29"})
    # The early push does not stand in for the cutoff-day push.
    assert g.deadline_push_due(datetime(2026, 10, 30, 13, 0), {"deadline_pushed": "2026-10-29"})


def test_early_push_marks_its_day_but_cutoff_day_stays_due():
    now = datetime(2026, 10, 29, 13, 5)
    entries = [_entry(1, _local(2026, 10, 29, 9), 60, "thursday")]
    session, (state, summary) = _run(entries, now=now, state={"pushed": {}, "synced_through": "2026-10-25"},
                                     window=(date(2026, 10, 26), date(2026, 10, 29)))
    assert summary["pushed"] == 1
    assert state["deadline_pushed"] == "2026-10-29"
    assert not g.status_view(PREFS, state, now=datetime(2026, 10, 29, 16))["stale"]
    assert g.status_view(PREFS, state, now=datetime(2026, 10, 30, 9))["stale"]


# --- non-billable entries ----------------------------------------------------


def _non_billable(entry):
    return {**entry, "billable": False}


def test_plan_never_pushes_non_billable_entries():
    entries = [
        _entry(1, _local(2026, 10, 6, 9), 60, "billable"),
        _non_billable(_entry(2, _local(2026, 10, 6, 11), 30, "own bug")),
    ]
    plan = g.plan_pushes(entries, PROJECT_ID, {"pushed": {}}, date(2026, 10, 5), date(2026, 10, 11))
    assert [item["toggl_id"] for item in plan] == ["1"]


def test_run_skips_non_billable_entries():
    entries = [
        _entry(1, _local(2026, 10, 6, 9), 60, "billable"),
        _non_billable(_entry(2, _local(2026, 10, 7, 9), 120, "own bug")),
    ]
    session, (state, summary) = _run(entries)
    assert summary["pushed"] == 1
    assert summary["hours"] == 1.0
    assert list(state["pushed"]) == ["1"]
    assert len(session.added) == 1


def test_compare_hours_leaves_non_billable_out_of_toggl_side():
    start = _local(2026, 10, 6, 9)
    entries = [
        _entry(1, start, 60, "billable"),
        _non_billable(_entry(2, start + timedelta(hours=2), 30, "own bug")),
    ]
    out = g.compare_hours(entries, PROJECT_ID, [])
    assert out["toggl_hours"] == 1.0
    assert out["toggl_non_billable_hours"] == 0.5
    assert [e["toggl_id"] for e in out["toggl_only"]] == ["1"]


def test_drift_flags_pushed_entry_later_marked_non_billable():
    start = _local(2026, 10, 6, 9)
    state = {"pushed": {"1": {"day": "2026-10-06", "start": start.isoformat(timespec="seconds"),
                              "stop": (start + timedelta(hours=1)).isoformat(timespec="seconds")}}}
    entries = [_non_billable(_entry(1, start, 60))]
    issues = g.find_drift(entries, PROJECT_ID, state, date(2026, 10, 5), date(2026, 10, 11))
    assert [i["kind"] for i in issues] == ["non_billable"]
    assert "non-billable" in issues[0]["message"]


# --- monthly cap ---------------------------------------------------------------


CAPPED_PREFS = {**PREFS, "projects": {"Acme": {"billing_type": "hourly_with_cap",
                                                "hourly_rate": 100, "cap_hours": 4}}}


def _ledger(day, start_hour, hours, shift_id=None):
    start = _local(*day, start_hour)
    return {"shift_id": shift_id or f"s{day[1]}-{day[2]}-{start_hour}", "day": start.date().isoformat(),
            "start": start.isoformat(timespec="seconds"),
            "stop": (start + timedelta(hours=hours)).isoformat(timespec="seconds"),
            "pushed_at": "2026-10-05T09:00:00"}


def _run_capped(entries, state, session=None, **kwargs):
    session = session or FakeSession()
    return session, g.run_sync(
        CAPPED_PREFS, state, now=datetime(2026, 10, 12, 9, 30),
        session_factory=_factory(session),
        entries_provider=lambda start, end: entries,
        projects_provider=lambda: {PROJECT_ID: {"name": "Acme"}},
        **kwargs,
    )


def test_cap_comes_from_the_gusto_projects_capped_definition():
    assert g.cap_hours(CAPPED_PREFS) == 4.0
    assert g.cap_hours(PREFS) is None
    fixed = {**PREFS, "projects": {"Acme": {"billing_type": "fixed_monthly", "monthly_amount": 1}}}
    assert g.cap_hours(fixed) is None


def test_the_entry_crossing_the_cap_is_split_and_the_tail_held():
    # 2.5h already in Gusto for October; cap 4h. The 1h on Oct 6 fits (3.5h).
    # The 1h on Oct 7 crosses it: its first 30 min fill the cap exactly, the
    # other 30 min are held, and the 0.5h on Oct 8 is held too even though
    # it would fit: the surplus is always the month's tail.
    state = {"pushed": {"900": _ledger((2026, 10, 1), 9, 2.5)}}
    entries = [_entry(1, _local(2026, 10, 6, 9), 60, "a"),
               _entry(2, _local(2026, 10, 7, 9), 60, "b"),
               _entry(3, _local(2026, 10, 8, 9), 30, "c")]
    session, (state, summary) = _run_capped(entries, state)

    assert [a["note"] for a in session.added] == ["a", "b"]
    split = session.added[1]
    assert (split["clock_in"], split["clock_out"]) == (_local(2026, 10, 7, 9), _local(2026, 10, 7, 9, 30))
    assert summary["held"] == [{"month": "2026-10", "hours": 1.0, "entries": 2, "room": 0.0}]
    assert state["held"] == summary["held"]
    assert set(state["pushed"]) == {"900", "1", "2"}
    assert state["pushed"]["2"]["partial"] and state["pushed"]["2"]["toggl_stop"].startswith("2026-10-07T10:00")
    assert g.pushed_hours_by_month(state)["2026-10"] == 4.0
    assert "Oct: 4h cap filled, 1h over not pushed" in g.describe_result(summary)

    # The split entry is not "changed in Toggl", and the next run offers only
    # its held tail (still held: the month is full).
    assert g.find_drift(entries, PROJECT_ID, state, date(2026, 10, 2), date(2026, 10, 31)) == []
    session, (state, summary) = _run_capped(entries, state)
    assert session.added == []
    assert summary["held"] == [{"month": "2026-10", "hours": 1.0, "entries": 2, "room": 0.0}]

    # Pushing the surplus later sends the tail as its own shift.
    session, (state, summary) = _run_capped(entries, state, allow_surplus=True)
    assert [(a["note"], a["clock_in"]) for a in session.added] == [
        ("b", _local(2026, 10, 7, 9, 30)), ("c", _local(2026, 10, 8, 9))]
    assert state["pushed"]["2"]["rest"]["stop"].startswith("2026-10-07T10:00")
    assert g.find_drift(entries, PROJECT_ID, state, date(2026, 10, 2), date(2026, 10, 31)) == []
    assert g.pushed_hours_by_month(state)["2026-10"] == 5.0


def test_split_entry_edited_in_toggl_is_flagged():
    state = {"pushed": {"900": _ledger((2026, 10, 1), 9, 3.5)}}
    entries = [_entry(2, _local(2026, 10, 7, 9), 60, "b")]
    _, (state, _) = _run_capped(entries, state)
    assert state["pushed"]["2"]["partial"]
    longer = [_entry(2, _local(2026, 10, 7, 9), 75, "b")]
    issues = g.find_drift(longer, PROJECT_ID, state, date(2026, 10, 2), date(2026, 10, 31))
    assert [i["kind"] for i in issues] == ["changed"]


class OverlapSession(FakeSession):
    """Gusto refuses a shift that overlaps one it already has."""

    def list_shifts(self, tracker_id, start, end):
        return list(self.existing) + [
            {"id": a["id"], "clock_in": a["clock_in"].isoformat(), "clock_out": a["clock_out"].isoformat()}
            for a in self.added]

    def add_shift(self, tracker_id, clock_in, clock_out, note, timezone):
        for a in self.added:
            if clock_in < a["clock_out"] and a["clock_in"] < clock_out:
                raise gusto_client.GustoError("overlaps another shift")
        return super().add_shift(tracker_id, clock_in, clock_out, note, timezone)


def test_two_overlapping_entries_never_share_one_gusto_shift():
    start = _local(2026, 10, 7, 14)
    entries = [_entry(1, start, 30, "design review"), _entry(2, start, 30, "code review")]
    session, (state, summary) = _run(entries, session=OverlapSession(),
                                     window=(date(2026, 10, 5), date(2026, 10, 11)))
    assert [a["note"] for a in session.added] == ["design review"]
    assert set(state["pushed"]) == {"1"}
    assert [i["kind"] for i in summary["issues"]] == ["rejected"]


def test_hours_count_each_gusto_shift_once():
    # An older ledger recorded two overlapping entries against one shift.
    state = {"pushed": {"1": _ledger((2026, 11, 12), 14, 0.5, shift_id="488"),
                        "2": _ledger((2026, 11, 12), 14, 0.5, shift_id="488"),
                        "3": _ledger((2026, 11, 13), 9, 1)}}
    assert g.pushed_hours_by_month(state) == {"2026-11": 1.5}


def test_push_surplus_sends_the_held_hours_and_says_so():
    state = {"pushed": {"900": _ledger((2026, 10, 1), 9, 3.5)}}
    entries = [_entry(1, _local(2026, 10, 6, 9), 60, "a")]
    session, (state, summary) = _run_capped(entries, state, allow_surplus=True)

    assert [a["note"] for a in session.added] == ["a"]
    assert summary["held"] == [] and state["held"] == []
    assert summary["over_cap_hours"] == 1.0
    assert "1.00h of it over the cap" in g.describe_result(summary)


def test_each_month_has_its_own_cap_and_gusto_shifts_are_never_held():
    state = {"pushed": {"900": _ledger((2026, 10, 1), 9, 4)}}
    adopted_start = _local(2026, 10, 7, 9)
    session = FakeSession(existing=[{"id": "77", "clock_in": adopted_start.isoformat(),
                                     "clock_out": (adopted_start + timedelta(hours=1)).isoformat()}])
    entries = [_entry(1, adopted_start, 60, "already there"),
               _entry(2, _local(2026, 10, 8, 9), 60, "october surplus"),
               _entry(3, _local(2026, 11, 2, 9), 60, "november")]
    session, (state, summary) = _run_capped(entries, state, session=session,
                                            window=(date(2026, 10, 1), date(2026, 11, 2)))

    assert [a["note"] for a in session.added] == ["november"]
    assert state["pushed"]["1"]["shift_id"] == "77"
    assert summary["held"] == [{"month": "2026-10", "hours": 1.0, "entries": 1, "room": 0.0}]


def test_dry_run_reports_held_hours_without_saving_them():
    state = {"pushed": {"900": _ledger((2026, 10, 1), 9, 4)}}
    session, (new_state, summary) = _run_capped([_entry(1, _local(2026, 10, 6, 9), 60)], state,
                                                dry_run=True)
    assert session.added == [] and summary["held"][0]["hours"] == 1.0
    assert "held" not in new_state
    assert "Oct: 4h cap filled, 1h over not pushed" in g.describe_result(summary)


def test_status_alerts_on_held_hours_and_always_shows_hours_in_gusto():
    state = {"synced_through": "2026-10-11", "last_success": "2026-10-12T09:00:05",
             "pushed": {"900": _ledger((2026, 10, 1), 9, 2.5), "901": _ledger((2026, 9, 30), 9, 3)},
             "held": [{"month": "2026-10", "hours": 1.5, "entries": 2, "room": 0.5}]}
    view = g.status_view(CAPPED_PREFS, state, now=datetime(2026, 10, 12, 10))
    assert view["stale"] and view["meta"] == "1.5h over the 4h cap held back"
    assert view["held_hours"] == 1.5
    assert view["held"] == ["Oct: 1.5h over the 4h cap held back (0.5h still fits)"]
    assert view["pushed_line"] == "Gusto: 2.5h of 4h pushed for Oct · as of Mon Oct 12, 9:00 AM"

    fresh = g.status_view(PREFS, {"pushed": {}}, now=datetime(2026, 10, 12, 10))
    assert fresh["pushed_line"] == "Gusto: 0h pushed for Oct · not pushed yet"


# --- cap reached label (toggl_data) --------------------------------------------


def test_cap_reached_lands_inside_the_entry_that_crosses_it():
    import toggl_data

    spans = [(_local(2026, 11, 24, 15, 30), 27.5),   # everything before today
             (_local(2026, 11, 25, 10, 30), 1.5),
             (_local(2026, 11, 25, 13, 0), 1.25)]
    reached = toggl_data._calculate_cap_reached(spans, 30)
    assert reached == {"at": _local(2026, 11, 25, 14, 0).isoformat(timespec="minutes"),
                       "over_hours": 0.25}
    assert toggl_data._calculate_cap_reached(spans[:2], 30) is None
    exact = toggl_data._calculate_cap_reached(spans[:2] + [(_local(2026, 11, 25, 13, 0), 1.0)], 30)
    assert exact["over_hours"] == 0


def test_a_filled_cap_with_only_surplus_left_is_up_to_date():
    # Everything up to the cap is in Gusto; only the surplus is held. That is
    # covered: no orange, no dot, no nagging.
    state = {"synced_through": "2026-10-11", "last_success": "2026-10-12T09:00:05",
             "pushed": {"900": _ledger((2026, 10, 1), 9, 4)},
             "held": [{"month": "2026-10", "hours": 0.5, "entries": 1, "room": 0.0}]}
    now = datetime(2026, 10, 12, 10)
    assert not g.is_stale(now, state)
    view = g.status_view(CAPPED_PREFS, state, now=now)
    assert not view["stale"] and not view["held_alert"]
    assert view["meta"] == "4h cap filled \u00b7 up to date"
    assert view["held"] == ["Oct: 4h cap filled, 0.5h over not pushed"]
    assert g.held_needs_attention(state["held"]) == []
    # Room left under the cap still alerts.
    assert g.held_needs_attention([{"month": "2026-10", "hours": 1, "room": 0.5}])


def test_compare_matches_a_split_entry_through_the_ledger():
    # 2.5h in Gusto already; the 1h entry crossed the 4h cap and was split.
    state = {"pushed": {"900": _ledger((2026, 10, 1), 9, 3.5)}}
    entries = [_entry(2, _local(2026, 10, 7, 9), 60, "b")]
    session, (state, _) = _run_capped(entries, state)
    shift = session.added[0]
    gusto = [{"id": shift["id"], "date": "2026-10-07", "minutes": 30, "notes": ["b"],
              "clock_in": shift["clock_in"].isoformat(), "clock_out": shift["clock_out"].isoformat()}]

    out = g.compare_hours(entries, PROJECT_ID, gusto, state)
    assert out["toggl_only"] == [] and out["gusto_only"] == []
    assert out["held_over_cap_hours"] == 0.5
    assert out["held_over_cap"][0]["start"] == _local(2026, 10, 7, 9, 30).isoformat(timespec="minutes")
    assert out["difference_hours"] == 0.5

    # Without the ledger it looks like a mismatch (the old behaviour).
    plain = g.compare_hours(entries, PROJECT_ID, gusto)
    assert len(plain["toggl_only"]) == 1 and len(plain["gusto_only"]) == 1

    # A shift edited in Gusto by hand is not excused.
    edited = [dict(gusto[0], clock_out=_local(2026, 10, 7, 9, 20).isoformat(), minutes=20)]
    out = g.compare_hours(entries, PROJECT_ID, edited, state)
    assert len(out["toggl_only"]) == 1 and len(out["gusto_only"]) == 1 and out["held_over_cap"] == []

    # Nor is an entry changed in Toggl after the push.
    longer = [_entry(2, _local(2026, 10, 7, 9), 75, "b")]
    out = g.compare_hours(longer, PROJECT_ID, gusto, state)
    assert len(out["toggl_only"]) == 1 and out["held_over_cap"] == []


def test_compare_matches_by_recorded_shift_id_even_if_the_note_differs():
    start = _local(2026, 10, 7, 14)
    state = {"pushed": {"1": {"shift_id": "488", "day": "2026-10-07",
                              "start": start.isoformat(), "stop": (start + timedelta(minutes=30)).isoformat()}}}
    entries = [_entry(1, start, 30, "design review + code review")]
    gusto = [{"id": "488", "date": "2026-10-07", "minutes": 30, "notes": ["design review"],
              "clock_in": start.isoformat(), "clock_out": (start + timedelta(minutes=30)).isoformat()}]
    out = g.compare_hours(entries, PROJECT_ID, gusto, state)
    assert out["toggl_only"] == [] and out["gusto_only"] == [] and out["difference_hours"] == 0


# --- shifts entered in Gusto by hand -------------------------------------------


def _hand_shift(shift_id, y, m, d, hour, minutes, note):
    clock_in = _local(y, m, d, hour)
    return {"id": shift_id, "date": clock_in.date().isoformat(), "minutes": minutes,
            "clock_in": clock_in.isoformat(), "clock_out": (clock_in + timedelta(minutes=minutes)).isoformat(),
            "notes": [note]}


def test_overflow_note_names_the_work_date():
    assert g.overflow_target("FOR 10/2: design review", date(2026, 10, 18)) == (date(2026, 10, 2), "design review")
    assert g.overflow_target("for 10/28:design review ", date(2026, 11, 7)) == (date(2026, 10, 28), "design review")
    # A December work date on a January shift is last year's.
    assert g.overflow_target("FOR 12/30: x", date(2027, 1, 4)) == (date(2026, 12, 30), "x")
    assert g.overflow_target("design review", date(2026, 10, 18)) is None
    assert g.overflow_target("FOR 13/40: x", date(2026, 10, 18)) is None
    # Too long after the work date to be its overflow.
    assert g.overflow_target("FOR 1/2: x", date(2026, 10, 18)) is None


def test_hand_entered_shift_on_the_same_day_is_not_pushed_again():
    # Typed by hand at 10:00-12:00; Toggl has 09:10-11:10 with the same note.
    entries = [_entry(1, _local(2026, 10, 7, 9, 10), 120, "design review")]
    session = FakeSession(existing=[_hand_shift("h1", 2026, 10, 7, 10, 120, "design review")])
    session, (state, summary) = _run(entries, session=session)

    assert session.added == []
    assert summary["adopted"] == 1 and summary["issues"] == []
    record = state["pushed"]["1"]
    assert record["matched_by"] == "note" and record["shift_ids"] == ["h1"]

    # The next run neither pushes it nor reuses the shift for anything else.
    session2, (_, summary2) = _run(entries, state=state, session=FakeSession(existing=session.existing))
    assert session2.added == [] and summary2["planned"] == []


def test_overflow_shifts_on_other_days_cover_the_entry():
    # 3h of Oct 6 work entered by hand on the Oct 10 and 11 weekend.
    entries = [_entry(1, _local(2026, 10, 6, 9), 120, "design review"),
               _entry(2, _local(2026, 10, 6, 14), 60, "design review")]
    shifts = [_hand_shift("w1", 2026, 10, 10, 9, 120, "FOR 10/6: design review"),
              _hand_shift("w2", 2026, 10, 11, 9, 60, "FOR 10/6: design review")]
    session, (state, summary) = _run(entries, session=FakeSession(existing=shifts))

    assert session.added == []
    assert summary["issues"] == []
    assert {state["pushed"][k]["matched_by"] for k in ("1", "2")} == {"overflow", "shared"}
    assert sorted(state["pushed"]["1"]["shift_ids"]) == ["w1", "w2"]

    out = g.compare_hours(entries, PROJECT_ID, shifts, state)
    assert out["toggl_only"] == [] and out["gusto_only"] == []
    # Without the ledger too: the note and the total length agree.
    plain = g.compare_hours(entries[:1], PROJECT_ID, shifts[:1])
    assert plain["toggl_only"] == [] and plain["gusto_only"] == []


def test_hand_entered_shift_of_a_different_length_is_reported_not_pushed():
    entries = [_entry(1, _local(2026, 10, 7, 9), 180, "design review")]
    shifts = [_hand_shift("h1", 2026, 10, 7, 9, 120, "design review")]
    session, (_, summary) = _run(entries, session=FakeSession(existing=shifts))

    assert session.added == []
    assert [i["kind"] for i in summary["issues"]] == ["hand_entered_mismatch"]
    assert "Gusto has 2h entered by hand, Toggl has 3h" in summary["issues"][0]["message"]
    # The comparison keeps showing both sides until it is fixed in Gusto.
    plain = g.compare_hours(entries, PROJECT_ID, shifts)
    assert len(plain["toggl_only"]) == 1 and len(plain["gusto_only"]) == 1


def test_cap_counts_hours_entered_in_gusto_by_hand():
    # Gusto already has 3h this month that the app never pushed; the cap is 4h.
    shifts = [_hand_shift("h1", 2026, 10, 1, 9, 180, "kickoff")]
    entries = [_entry(2, _local(2026, 10, 7, 9), 120, "b")]
    session, (state, summary) = _run_capped(entries, {"pushed": {}}, session=FakeSession(existing=shifts))

    assert [round((a["clock_out"] - a["clock_in"]).total_seconds() / 60) for a in session.added] == [60]
    assert state["pushed"]["2"]["partial"]
    assert summary["held"] == [{"month": "2026-10", "hours": 1.0, "entries": 1, "room": 0.0}]


def test_month_already_full_in_gusto_pushes_nothing():
    shifts = [_hand_shift("h1", 2026, 10, 1, 9, 240, "kickoff")]
    entries = [_entry(2, _local(2026, 10, 7, 9), 60, "b")]
    session, (_, summary) = _run_capped(entries, {"pushed": {}}, session=FakeSession(existing=shifts))
    assert session.added == []
    assert summary["held"][0]["hours"] == 1.0


def test_run_lists_whole_months_of_gusto_shifts_for_the_cap():
    class RecordingSession(FakeSession):
        def __init__(self):
            super().__init__()
            self.ranges = []

        def list_shifts(self, tracker_id, start, end):
            self.ranges.append((start, end))
            return super().list_shifts(tracker_id, start, end)

    session = RecordingSession()
    _run([], session=session, now=datetime(2026, 11, 2, 9, 30),
         state={"pushed": {}, "first_day": "2026-10-01"})
    # Window Oct 1 - Nov 1 (lookback), listed as Oct 1 - Nov 30.
    assert session.ranges[0] == (date(2026, 10, 1), date(2026, 11, 30))


def test_hand_entered_mismatch_stays_flagged_until_fixed_in_gusto():
    entries = [_entry(1, _local(2026, 10, 7, 9), 180, "design review")]
    short = [_hand_shift("h1", 2026, 10, 7, 9, 120, "design review")]
    _, (state, first) = _run(entries, session=FakeSession(existing=short))
    assert [i["kind"] for i in first["issues"]] == ["hand_entered_mismatch"]

    # Next run: already in the ledger, still too short in Gusto -> still flagged.
    session, (state, second) = _run(entries, state=state, session=FakeSession(existing=short))
    assert session.added == []
    assert [i["kind"] for i in second["issues"]] == ["hand_entered_mismatch"]
    assert state["issues"] == second["issues"]

    # Fixed in Gusto by hand -> the flag clears.
    fixed = [_hand_shift("h1", 2026, 10, 7, 9, 180, "design review")]
    _, (state, third) = _run(entries, state=state, session=FakeSession(existing=fixed))
    assert third["issues"] == [] and state["issues"] == []


def test_overflow_mismatch_counts_every_shift_of_the_entry():
    entries = [_entry(1, _local(2026, 10, 6, 9), 180, "design review")]
    shifts = [_hand_shift("w1", 2026, 10, 10, 9, 120, "FOR 10/6: design review"),
              _hand_shift("w2", 2026, 10, 11, 9, 60, "FOR 10/6: design review")]
    _, (state, summary) = _run(entries, session=FakeSession(existing=shifts))
    assert summary["issues"] == []
    _, (_, again) = _run(entries, state=state, session=FakeSession(existing=shifts))
    assert again["issues"] == []
    # One of the two deleted in Gusto (its month was listed): 2h left for 3h of work.
    _, (_, after) = _run(entries, state=state, session=FakeSession(existing=shifts[:1]))
    assert [i["kind"] for i in after["issues"]] == ["hand_entered_mismatch"]
    assert "Gusto has 2h entered by hand, Toggl has 3h" in after["issues"][0]["message"]

    # A shift dated in a month this run did not list is not assumed deleted.
    state["pushed"]["1"]["shift_days"]["w2"] = "2026-12-05"
    _, (_, unlisted) = _run(entries, state=state, session=FakeSession(existing=shifts[:1]))
    assert unlisted["issues"] == []


def test_dry_run_reports_hand_entered_mismatch_without_writing():
    entries = [_entry(1, _local(2026, 10, 7, 9), 180, "design review")]
    session = FakeSession(existing=[_hand_shift("h1", 2026, 10, 7, 9, 120, "design review")])
    _, summary = g.run_sync(PREFS, {"pushed": {}}, now=datetime(2026, 10, 12, 9, 30), dry_run=True,
                            session_factory=_factory(session),
                            entries_provider=lambda start, end: entries,
                            projects_provider=lambda: {PROJECT_ID: {"name": "Acme"}})
    assert [i["kind"] for i in summary["issues"]] == ["hand_entered_mismatch"]
    assert session.added == []


# --- billing-cycle cap and weekend backfill --------------------------------------

LBD_PREFS = {**PREFS, "projects": {"Acme": {"billing_type": "hourly_with_cap", "hourly_rate": 100,
                                            "cap_hours": 20, "last_billed_date": "2026-10-22"}}}
SAT_NOV_28 = datetime(2026, 11, 28, 13, 0)


def _cycle_entries():
    return [
        _entry(1, _local(2026, 10, 23, 9), 6 * 60, "db work"),     # Fri, after the last bill
        _entry(2, _local(2026, 10, 26, 9), 7 * 60, "radar"),        # Mon
        _entry(3, _local(2026, 10, 27, 9), 7 * 60, "tiles"),        # Tue
        _entry(4, _local(2026, 11, 2, 9), 7 * 60, "pipeline"),
        _entry(5, _local(2026, 11, 3, 9), 7 * 60, "alerts"),
    ]


def _billed_october():
    # Oct 1-22 already in Gusto (billed): 19h, which must not use this cycle's cap.
    return [_hand_shift(f"o{d}", 2026, 10, d, 9, 60 * 19 // 3 if d < 3 else 60 * 19 // 3, "billed")
            for d in (1, 2, 5)]


def _run_cycle(prefs, entries, state=None, existing=(), dry_run=False, now=SAT_NOV_28):
    session = RecordingShifts(existing)
    return session, g.run_sync(
        prefs, state or {"pushed": {}}, now=now, dry_run=dry_run,
        session_factory=_factory(session),
        entries_provider=lambda start, end: [e for e in entries
                                             if start <= g.entry_bounds(e)[0].date() <= end],
        projects_provider=lambda: {PROJECT_ID: {"name": "Acme"}},
    )


class RecordingShifts(FakeSession):
    def __init__(self, existing=()):
        super().__init__(existing=existing)
        self.ranges = []

    def list_shifts(self, tracker_id, start, end):
        self.ranges.append((start, end))
        return super().list_shifts(tracker_id, start, end)


def test_billing_cycle_runs_from_the_day_after_the_last_bill():
    assert g.billing_cycle(LBD_PREFS) == (date(2026, 10, 23), date(2026, 11, 30))
    assert g.billing_cycle(CAPPED_PREFS) is None
    cycle = g.billing_cycle(LBD_PREFS)
    assert g.period_key(date(2026, 10, 22), cycle) == "2026-10"
    assert g.period_key(date(2026, 10, 23), cycle) == "2026-10-23..2026-11-30"
    assert g._month_label("2026-10-23..2026-11-30") == "Oct 23–Nov 30"
    # Billed through a month end: the cycle is a calendar month and reads as one.
    month_end = {**PREFS, "projects": {"Acme": {**LBD_PREFS["projects"]["Acme"],
                                                "last_billed_date": "2026-10-31"}}}
    assert g.period_key(date(2026, 11, 5), g.billing_cycle(month_end)) == "2026-11"


def test_cap_covers_the_billing_cycle_not_each_month():
    # Without backfill: hours since the last bill fill one 20h cap on their real
    # dates; the billed October hours in Gusto do not use it up.
    prefs = LBD_PREFS
    session, (state, summary) = _run_cycle(prefs, _cycle_entries(), existing=_billed_october())

    pushed_days = sorted(a["clock_in"].date().isoformat() for a in session.added)
    assert pushed_days == ["2026-10-23", "2026-10-26", "2026-10-27"]
    assert summary["held"] == [{"month": "2026-10-23..2026-11-30", "hours": 14.0, "entries": 2, "room": 0.0}]
    assert g.held_text(summary["held"][0], 20) == "Oct 23–Nov 30: 20h cap filled, 14h over not pushed"
    # The window reached back to the cycle start and the listing covers it.
    assert summary["start"] == "2026-10-23"
    assert session.ranges[0][0] == date(2026, 10, 1)


def _shifts(session):
    return [(a["clock_in"].date().isoformat(), a["clock_in"].strftime("%H:%M"),
             round((a["clock_out"] - a["clock_in"]).total_seconds() / 3600, 2), a["note"])
            for a in session.added]


def _as_gusto(session):
    return [{"id": a["id"], "date": a["clock_in"].date().isoformat(),
             "minutes": round((a["clock_out"] - a["clock_in"]).total_seconds() / 60),
             "clock_in": a["clock_in"].isoformat(), "clock_out": a["clock_out"].isoformat(),
             "notes": [a["note"]]} for a in session.added]


def test_backfill_puts_each_work_day_on_its_own_unworked_day():
    prefs = {**LBD_PREFS, "gusto_backfill_unworked_days": True}
    worked_sunday = _hand_shift("n8", 2026, 11, 8, 10, 60, "outage")  # a worked weekend day
    session, (state, summary) = _run_cycle(prefs, _cycle_entries(),
                                           existing=_billed_october() + [worked_sunday])

    # Nov 2 and 3 have Toggl time, so after Sun Nov 1 the next unworked days are Nov 4 and 5.
    # The 1h already on Nov 8 is in this cycle: 19h fit the 20h cap and Oct 27 is split.
    assert _shifts(session) == [
        ("2026-11-01", "09:00", 6.0, "FOR 10/23: db work"),
        ("2026-11-04", "09:00", 7.0, "FOR 10/26: radar"),
        ("2026-11-05", "09:00", 6.0, "FOR 10/27: tiles"),
    ]
    assert summary["pushed"] == 3 and summary["hours"] == 19
    assert summary["backfill_hours"] == 19 and summary["issues"] == []
    record = state["pushed"]["2"]
    assert record["matched_by"] == "backfill" and record["shift_minutes"] == {record["shift_ids"][0]: 420}
    assert record["bucket_day"] == "2026-11-04"
    assert state["pushed"]["3"]["partial"]
    assert g.pushed_hours_by_month(state, g.billing_cycle(prefs)) == {"2026-10-23..2026-11-30": 19.0}

    # Next run: nothing pushed again, nothing flagged.
    added = _as_gusto(session)
    existing = _billed_october() + [worked_sunday] + added
    again, (state2, summary2) = _run_cycle(prefs, _cycle_entries(), state=state, existing=existing)
    assert again.added == [] and summary2["issues"] == []
    out = g.compare_hours(_cycle_entries()[:3], PROJECT_ID, added, state2)
    assert out["toggl_only"] == [] and out["gusto_only"] == []

    # A backfill shift deleted in Gusto is flagged.
    _, (_, summary3) = _run_cycle(prefs, _cycle_entries(), state=state2,
                                  existing=[s for s in existing if s["id"] != added[0]["id"]])
    assert summary3["issues"][0] == {
        "kind": "backfill_mismatch", "day": "2026-11-01",
        "message": "Sun Nov 1: the backfill shift has 0h in Gusto, the app put 6h there. "
                   "Not pushed again; fix it in Gusto"}


def test_lost_ledger_adopts_backfill_shifts():
    prefs = {**LBD_PREFS, "gusto_backfill_unworked_days": True}
    first, _ = _run_cycle(prefs, _cycle_entries())
    session, (state, summary) = _run_cycle(prefs, _cycle_entries(), existing=_as_gusto(first))
    assert session.added == [] and summary["issues"] == []
    assert summary["adopted"] == 3
    # And combined ones (several FOR lines in one note) for every entry they name.
    early = datetime(2026, 11, 5, 10, 0)
    worked = [_entry(20 + d, _local(2026, 11, d, 9), 60, "nov work") for d in (2, 3, 4)]
    first, _ = _run_cycle(prefs, _cycle_entries()[:2] + worked, now=early)
    session, (state, summary) = _run_cycle(prefs, _cycle_entries()[:2] + worked, existing=_as_gusto(first), now=early)
    assert session.added == [] and summary["issues"] == []
    assert {state["pushed"][k]["matched_by"] for k in ("1", "2")} == {"combined"}


def test_dry_run_shows_where_everything_goes_in_date_order(capsys, monkeypatch):
    prefs = {**LBD_PREFS, "gusto_backfill_unworked_days": True}
    _, (_, summary) = _run_cycle(prefs, _cycle_entries(), dry_run=True)
    assert g.describe_result(summary).startswith(
        "Would push 3 shifts (20.00h) on Nov 1\u2013Nov 5 \u00b7 20h of it is Oct 23\u2013Oct 27 work, "
        "put on unworked days (its month is closed)")
    monkeypatch.setattr(g, "run_sync", lambda *a, **k: (None, summary))
    monkeypatch.setattr(g, "load_state", lambda: {})
    monkeypatch.setattr("preferences.load_preferences", lambda: prefs)
    g.main(["dry-run"])
    out = capsys.readouterr().out
    rows = [line for line in out.splitlines() if line.startswith("  2026-")]
    assert rows == [
        "  2026-11-01  09:00-15:00  6.00h  [backfill of Fri Oct 23]",
        "  2026-11-02  09:00-16:00  7.00h  pipeline  [held back, not pushed]",
        "  2026-11-03  09:00-16:00  7.00h  alerts  [held back, not pushed]",
        "  2026-11-04  09:00-16:00  7.00h  [backfill of Mon Oct 26]",
        "  2026-11-05  09:00-16:00  7.00h  [backfill of Tue Oct 27]",
    ]
    assert "      FOR 10/23: db work" in out
    assert "    unworked (used earliest first): Nov 1, Nov 4, Nov 5, Nov 6" in out
    assert "    skipped, Toggl time: Nov 2, Nov 3" in out


def test_days_combine_only_when_unworked_days_run_out():
    # Thu Nov 5, with Toggl time on Nov 2-4: Sun Nov 1 is the only unworked day so far.
    early = datetime(2026, 11, 5, 10, 0)
    worked = [_entry(20 + d, _local(2026, 11, d, 9), 60, "nov work") for d in (2, 3, 4)]
    prefs = {**LBD_PREFS, "gusto_backfill_unworked_days": True}
    session, (_, summary) = _run_cycle(prefs, _cycle_entries()[:2] + worked, now=early)
    assert _shifts(session) == [("2026-11-01", "09:00", 13.0, "FOR 10/23: db work\n\nFOR 10/26: radar")]
    assert summary["backfill_waiting_hours"] == 0


def test_place_backfill_never_combines_while_unworked_days_remain():
    def item(i, day, hours, note):
        return {"backfill": True, "day": day, "hours": hours, "note": note, "toggl_id": str(i)}
    plan = [item(1, "2026-10-26", 2.0, "a"), item(2, "2026-10-26", 3.0, "b"),   # one work day, two entries
            item(3, "2026-10-27", 1.0, "c"), item(4, "2026-10-28", 11.0, "long")]
    days = [date(2026, 11, d) for d in (1, 7, 8, 14)]
    placed, waiting, shifts = g.place_backfill(plan, days)
    assert waiting == []
    # Small days are not stacked together, and a long day is not cut: one work day per day.
    assert [(s["day"], s["hours"], s["note"]) for s in shifts] == [
        ("2026-11-01", 5.0, "FOR 10/26: a\n\nFOR 10/26: b"),
        ("2026-11-07", 1.0, "FOR 10/27: c"),
        ("2026-11-08", 11.0, "FOR 10/28: long"),
    ]


def test_place_backfill_doubles_up_breadth_first_when_days_run_out():
    def item(i, day, hours):
        return {"backfill": True, "day": day, "hours": hours, "note": f"n{i}", "toggl_id": str(i)}
    # Seven work days, three unworked days: every day gets a second before any gets a third.
    plan = [item(i, f"2026-10-{20 + i}", 2.0) for i in range(1, 8)]
    days = [date(2026, 11, d) for d in (1, 7, 8)]
    placed, waiting, shifts = g.place_backfill(plan, days)
    assert waiting == []
    assert [(s["day"], [c["work_day"][-2:] for c in s["covers"]]) for s in shifts] == [
        ("2026-11-01", ["21", "24", "27"]), ("2026-11-07", ["22", "25"]), ("2026-11-08", ["23", "26"])]
    # A day never holds more than fits in a day: what fits nowhere waits.
    long = [item(i, f"2026-10-{20 + i}", 13.0) for i in range(1, 4)]
    placed, waiting, shifts = g.place_backfill(long, days[:1])
    assert [(s["day"], s["hours"]) for s in shifts] == [("2026-11-01", 13.0)]
    assert [w["day"] for w in waiting] == ["2026-10-22", "2026-10-23"]


def test_backfill_never_moves_billed_or_open_month_work():
    prefs = {**LBD_PREFS, "gusto_backfill_unworked_days": True}
    entries = [_entry(9, _local(2026, 10, 21, 9), 60, "billed day"),   # before the last bill
               _entry(4, _local(2026, 11, 2, 9), 60, "pipeline")]      # November is open
    session, (_, summary) = _run_cycle(prefs, entries)
    days = sorted(a["clock_in"].date().isoformat() for a in session.added)
    assert days == ["2026-11-02"]  # Oct 21 is outside the window (billed); Nov 2 on its date
    assert summary["backfill_hours"] == 0


def test_backfill_already_billed_does_not_use_the_next_cycles_cap():
    # Oct 27's work lands on Nov 5. The period is then billed through Nov 3,
    # so the Nov 5 shift is inside the new cycle but its work is not.
    prefs = {**LBD_PREFS, "gusto_backfill_unworked_days": True}
    first, (state, _) = _run_cycle(prefs, _cycle_entries()[:3])
    record = state["pushed"]["3"]
    record.update(bucket_day="2026-11-05", shift_days={record["shift_id"]: "2026-11-05"})
    shifts = [dict(s, date="2026-11-05", clock_in=_local(2026, 11, 5, 9).isoformat(),
                   clock_out=_local(2026, 11, 5, 16).isoformat())
              if s["id"] == record["shift_id"] else s for s in _as_gusto(first)]
    billed = {**prefs, "projects": {"Acme": {**LBD_PREFS["projects"]["Acme"],
                                             "last_billed_date": "2026-11-03"}}}
    cycle = g.billing_cycle(billed)
    period = "2026-11-04..2026-12-31"

    assert g.pushed_hours_by_month(state, cycle) == {"2026-10": 20.0}
    assert g.gusto_hours_by_month(shifts, cycle, state) == {"2026-10": 20.0}
    # Minutes added to that shift by hand in Gusto are not billed work.
    longer = [dict(s, minutes=s["minutes"] + 60) if s["id"] == record["shift_id"] else s for s in shifts]
    assert g.gusto_hours_by_month(longer, cycle, state) == {"2026-10": 20.0, period: 1.0}

    # The new cycle still has its full 20h cap.
    work = [_entry(20 + d, _local(2026, 11, d, 8), 10 * 60, f"day {d}") for d in (9, 10)]
    second, (state, summary) = _run_cycle(billed, work, state=state, existing=shifts)
    assert len(second.added) == 2 and summary["held"] == []
    assert g.pushed_hours_by_month(state, cycle)[period] == 20.0


def test_backfill_billed_through_a_month_end_does_not_use_the_next_months_cap():
    # October's work lands on November days, then October is billed through its
    # last day: the new cycle is exactly November, the shifts' own month.
    prefs = {**LBD_PREFS, "gusto_backfill_unworked_days": True}
    first, (state, _) = _run_cycle(prefs, _cycle_entries()[:3])
    shifts = _as_gusto(first)
    assert {s["date"][:7] for s in shifts} == {"2026-11"}
    billed = {**prefs, "projects": {"Acme": {**LBD_PREFS["projects"]["Acme"],
                                             "last_billed_date": "2026-10-31"}}}
    cycle = g.billing_cycle(billed)

    assert g.period_key(cycle[0], cycle) == "2026-11"
    assert g.pushed_hours_by_month(state, cycle) == {"2026-10": 20.0}
    assert g.gusto_hours_by_month(shifts, cycle, state) == {"2026-10": 20.0}


def test_keep_entries_whole_holds_the_crossing_entry_uncut():
    prefs = {**CAPPED_PREFS, "gusto_keep_entries_whole": True}
    entries = [_entry(1, _local(2026, 10, 6, 9), 180, "a"), _entry(2, _local(2026, 10, 7, 9), 120, "b"),
               _entry(3, _local(2026, 10, 8, 9), 30, "c")]
    session = FakeSession()
    state, summary = g.run_sync(prefs, {"pushed": {}}, now=datetime(2026, 10, 12, 9, 30),
                                session_factory=_factory(session),
                                entries_provider=lambda start, end: entries,
                                projects_provider=lambda: {PROJECT_ID: {"name": "Acme"}})
    # 4h cap: 3h pushed, the 2h entry is not cut to 1h, and later ones wait too.
    assert [a["note"] for a in session.added] == ["a"]
    assert "partial" not in state["pushed"]["1"] and "2" not in state["pushed"]
    assert summary["held"] == [{"month": "2026-10", "hours": 2.5, "entries": 2, "room": 1.0, "whole": True}]
    assert g.held_text(summary["held"][0], 4) == "Oct: 2.5h held back to keep entries whole (1h under the 4h cap)"
    assert g.held_needs_attention(summary["held"]) == []


def test_backfill_days_are_any_unworked_day():
    busy = {date(2026, 11, 2), date(2026, 11, 7)}
    assert g.backfill_days(date(2026, 11, 1), date(2026, 11, 8), busy) == [
        date(2026, 11, d) for d in (1, 3, 4, 5, 6, 8)]


def test_backfill_uses_unworked_days_after_the_push_window():
    # The dry-run window ends Sun Nov 22, but Nov 23-27 are unworked days too.
    prefs = {**LBD_PREFS, "gusto_backfill_unworked_days": True,
             "projects": {"Acme": {**LBD_PREFS["projects"]["Acme"], "cap_hours": 60}}}
    weekdays = [d for d in range(2, 23) if date(2026, 11, d).weekday() < 5]
    entries = _cycle_entries()[:3] + [_entry(40 + d, _local(2026, 11, d, 9), 60, "nov") for d in weekdays] \
        + [_entry(70, _local(2026, 11, 24, 9), 60, "after the window")]
    weekend = [_hand_shift(f"w{d}", 2026, 11, d, 9, 60, "outage") for d in (1, 7, 8, 14, 15, 21, 22)]
    _, (_, summary) = _run_cycle(prefs, entries, existing=weekend, dry_run=True)
    assert [s["day"] for s in summary["backfill_shifts"]] == ["2026-11-23", "2026-11-25", "2026-11-26"]
    assert summary["backfill_days"]["worked"]["2026-11-24"] == "Toggl time"   # after the window
    assert summary["backfill_days"]["worked"]["2026-11-21"] == "Gusto shift"
    assert all(item["day"] != "2026-11-24" for item in summary["planned"])  # ...and not pushed yet


def test_preview_lines_are_what_the_cli_prints():
    prefs = {**LBD_PREFS, "gusto_backfill_unworked_days": True}
    _, (_, summary) = _run_cycle(prefs, _cycle_entries(), dry_run=True)
    lines = g.preview_lines(summary)
    assert lines[0] == "  Backfill days, Nov 1 to Nov 27:"
    assert "  2026-11-01  09:00-15:00  6.00h  [backfill of Fri Oct 23]\n      FOR 10/23: db work" in lines
    assert lines[-1] == g.describe_result(summary)
    assert g.preview_lines({"error": "Log in to Gusto first."}) == ["Log in to Gusto first."]


# --- a billing cutoff inside a day (the cap filled mid-day) -------------------------

def test_cycle_starting_inside_a_day_carries_the_rest_of_that_day(monkeypatch, tmp_path):
    import billing_log

    monkeypatch.setattr(billing_log, "LOG_FILE", tmp_path / "billing_periods.json")
    acme = {"billing_type": "hourly_with_cap", "hourly_rate": 100, "cap_hours": 3,
            "last_billed_date": "2026-10-31"}
    prefs = {**PREFS, "gusto_backfill_unworked_days": True, "projects": {"Acme": acme}}
    entries = [
        _entry(1, _local(2026, 11, 25, 13), 120, "radar"),
        _entry(2, _local(2026, 11, 25, 15), 120, "tiles"),   # the 3h cap fills at 16:00
        _entry(3, _local(2026, 11, 30, 10), 60, "alerts"),
    ]

    def run(prefs, state, now, existing=()):
        session = FakeSession(existing=existing)
        return session, g.run_sync(
            prefs, state, now=now, window=(date(2026, 11, 1), now.date() - timedelta(days=1)),
            session_factory=_factory(session),
            entries_provider=lambda start, end: [e for e in entries
                                                 if start <= g.entry_bounds(e)[0].date() <= end],
            projects_provider=lambda: {PROJECT_ID: {"name": "Acme"}})

    # November, while the month is open: the cap fills at 16:00 and the tail is held.
    first, (state, summary) = run(prefs, {"pushed": {}}, datetime(2026, 11, 27, 13, 0))
    assert _shifts(first) == [("2026-11-25", "13:00", 2.0, "radar"), ("2026-11-25", "15:00", 1.0, "tiles")]
    assert summary["held"] == [{"month": "2026-11", "hours": 1.0, "entries": 1, "room": 0.0}]
    november = _as_gusto(first)

    # The period is closed at the moment the cap filled; the date mirror is that day.
    cutoff = _local(2026, 11, 25, 16)
    billing_log.append_period("Acme", cutoff, start=_local(2026, 11, 1, 0), hours_billed=3, cap_hours=3)
    closed = {**prefs, "projects": {"Acme": {**acme, "last_billed_date": "2026-11-25"}}}
    cycle = g.billing_cycle(closed)
    assert cycle == (date(2026, 11, 25), date(2026, 12, 31)) and cycle.cutoff == cutoff
    assert g.period_key(date(2026, 11, 25), cycle, at=_local(2026, 11, 25, 15)) == "2026-11"
    assert g.period_key(date(2026, 11, 25), cycle, at=cutoff) == "2026-11-25..2026-12-31"
    assert g.period_key(date(2026, 11, 25), cycle) == "2026-11"
    # November's billed shifts do not use the new period's cap.
    assert g.pushed_hours_by_month(state, cycle) == {"2026-11": 3.0}
    assert g.gusto_hours_by_month(november, cycle) == {"2026-11": 3.0}
    assert not g.cycle_filled(state, 3, datetime(2026, 12, 2, 10), cycle)

    # December: the held tail and Nov 30 carry into the new period, on an unworked day.
    second, (state, summary) = run(closed, state, datetime(2026, 12, 2, 10, 0), existing=november)
    assert _shifts(second) == [("2026-12-01", "09:00", 2.0, "FOR 11/25: tiles\n\nFOR 11/30: alerts")]
    assert summary["held"] == [] and summary["issues"] == []
    assert g.pushed_hours_by_month(state, cycle) == {"2026-11": 3.0, "2026-11-25..2026-12-31": 2.0}
    # The label names the day the shift is on and the work it holds, not the
    # Nov 1-Dec 1 window that was looked at.
    assert summary["start"] == "2026-11-01"
    assert g.describe_result(summary) == (
        "Pushed 1 shifts (2.00h) on Dec 1 \u00b7 2h of it is Nov 25\u2013Nov 30 work, "
        "put on unworked days (its month is closed)")
    assert state["last_result"]["pushed_days"] == ["2026-12-01", "2026-12-01"]
    assert g.status_view(closed, state, now=datetime(2026, 12, 2, 10, 5))["last_result"] == \
        "Pushed 1 shifts (2.00h) on Dec 1"
    # November's own run: shifts on their real dates, one day.
    assert g.describe_result({"start": "2026-11-01", "end": "2026-11-26", "pushed": 2, "hours": 3.0,
                              "pushed_days": ["2026-11-25"]}) == "Pushed 2 shifts (3.00h) on Nov 25"
    # A ledger written before pushed days were recorded still reads as the window.
    assert g.describe_result({"start": "2026-11-01", "end": "2026-11-26", "pushed": 2, "hours": 3.0}) == \
        "Pushed 2 shifts (3.00h) for Nov 1\u2013Nov 26"

    # With only the date (no log) the cutoff is the end of Nov 25: its tail stays November's surplus.
    billing_log.LOG_FILE.unlink()
    assert g.billing_cycle(closed).cutoff is None
    assert g.billing_cycle(closed) == (date(2026, 11, 26), date(2026, 12, 31))
