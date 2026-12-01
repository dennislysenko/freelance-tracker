"""The billing-period log: cutoffs as timestamps, the `last_billed_date`
mirror, counting from a mid-day cutoff, and the close step."""

from datetime import date, datetime, timedelta, timezone

import pytest

import billing_close
import billing_log
import hours_csv_export
import mcp_server as S
import toggl_data
from dashboard_panel import DashboardPanelController

PROJECTS = {"101": {"name": "Acme"}}
DEFN = {"billing_type": "hourly_with_cap", "hourly_rate": 100, "cap_hours": 30,
        "last_billed_date": "2026-10-31"}


def _local(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm).astimezone()


def _entry(entry_id, start, minutes, project_id=101, billable=True):
    return {
        "id": entry_id, "project_id": project_id, "billable": billable,
        "start": start.astimezone(timezone.utc).isoformat(),
        "stop": (start + timedelta(minutes=minutes)).astimezone(timezone.utc).isoformat(),
        "duration": minutes * 60, "description": "design review",
    }


def _november():
    """28.5h by Nov 24, then Nov 25: 13:00-14:15 and 14:15-15:00 (the cap fills at 14:30),
    and 1h on Nov 30."""
    days = [_entry(d, _local(2026, 11, d, 9), 7 * 60 + 15) for d in (2, 3, 4)]
    days.append(_entry(5, _local(2026, 11, 5, 9), 6 * 60 + 45))
    return days + [
        _entry(25, _local(2026, 11, 25, 13), 75),
        _entry(26, _local(2026, 11, 25, 14, 15), 45),
        _entry(30, _local(2026, 11, 30, 10), 60),
    ]


def _prefs(**defn):
    return {"projects": {"Acme": {**DEFN, **defn}}, "gusto_project": "Acme"}


# --- log ---------------------------------------------------------------------

def test_mirror_date_is_the_last_billed_day():
    assert billing_log.mirror_date(_local(2026, 12, 1)) == date(2026, 11, 30)
    assert billing_log.mirror_date(_local(2026, 11, 25, 14, 30)) == date(2026, 11, 25)
    assert billing_log.date_cutoff("2026-11-30") == _local(2026, 12, 1)
    assert billing_log.is_midday(_local(2026, 11, 25, 14, 30))
    assert not billing_log.is_midday(_local(2026, 12, 1))


def test_cutoff_falls_back_to_the_date_without_a_log():
    assert billing_log.cutoff_for("Acme", "2026-10-31") == _local(2026, 11, 1)
    assert billing_log.cutoff_for("Acme", None) is None
    assert billing_log.cutoff_for("Acme", "nonsense") is None


def test_log_timestamp_is_used_only_while_it_mirrors_the_date():
    billing_log.append_period("Acme", _local(2026, 11, 25, 14, 30), start=_local(2026, 11, 1),
                              hours_billed=30, cap_hours=30, hourly_rate=100, destination="gusto")
    assert billing_log.cutoff_for("Acme", "2026-11-25") == _local(2026, 11, 25, 14, 30)
    # The date was changed by hand afterwards: it wins, as a whole day.
    assert billing_log.cutoff_for("Acme", "2026-11-30") == _local(2026, 12, 1)
    # No last billed date: calendar-month billing, whatever the log holds.
    assert billing_log.cutoff_for("Acme", "") is None


def test_records_are_appended_and_corrected_by_superseding():
    first = billing_log.append_period("Acme", _local(2026, 11, 1), start=_local(2026, 10, 1),
                                      hours_billed=31, cap_hours=30, hourly_rate=100)
    assert first["over_cap_hours"] == 1
    wrong = billing_log.append_period("Acme", _local(2026, 11, 26), start=_local(2026, 11, 1), hours_billed=31)
    fixed = billing_log.append_period("Acme", _local(2026, 11, 25, 14, 30), start=_local(2026, 11, 1),
                                      hours_billed=30, cap_hours=30, supersedes=wrong["id"])
    assert len(billing_log.all_records("Acme")) == 3
    assert [r["id"] for r in billing_log.periods("Acme")] == [first["id"], fixed["id"]]
    assert billing_log.latest_period("Acme")["id"] == fixed["id"]
    with pytest.raises(ValueError):
        billing_log.append_period("Acme", _local(2026, 11, 1), start=_local(2026, 11, 2))
    with pytest.raises(ValueError):
        billing_log.append_period("Acme", _local(2026, 12, 1), supersedes="missing")
    assert "over the 30h cap" in billing_log.describe_period(first)
    assert billing_log.describe_period(fixed).startswith("Nov 1 – Nov 25, 2:30 PM · 30h")


def test_reconcile_records_dates_set_outside_the_log():
    prefs = _prefs()
    (seed,) = billing_log.reconcile(prefs)
    assert seed["source"] == "migrated" and seed["start"] is None
    assert billing_log.parse_ts(seed["billed_through"]) == _local(2026, 11, 1)
    assert billing_log.reconcile(prefs) == []  # already agrees

    prefs["projects"]["Acme"]["last_billed_date"] = "2026-11-30"  # typed into Settings
    (typed,) = billing_log.reconcile(prefs)
    assert typed["source"] == "manual_date"
    assert billing_log.parse_ts(typed["start"]) == _local(2026, 11, 1)
    assert billing_log.cutoff_for("Acme", "2026-11-30") == _local(2026, 12, 1)

    # A mid-day close mirrors to its own day; saving Settings again adds nothing.
    billing_log.append_period("Acme", _local(2026, 12, 22, 11), start=_local(2026, 12, 1))
    prefs["projects"]["Acme"]["last_billed_date"] = "2026-12-22"
    assert billing_log.reconcile(prefs) == []


def test_reconcile_skips_projects_without_a_capped_date():
    prefs = {"projects": {"Fixed": {"billing_type": "fixed_monthly", "monthly_amount": 1000},
                          "Capped": {"billing_type": "hourly_with_cap", "cap_hours": 10, "hourly_rate": 50}}}
    assert billing_log.reconcile(prefs) == []
    assert billing_log.load_log()["projects"] == {}


# --- counting from a mid-day cutoff ------------------------------------------

def test_clip_entries_splits_a_straddling_entry():
    entries = _november()
    kept = toggl_data.clip_entries(entries, not_before=_local(2026, 11, 25, 14, 30))
    assert [e["id"] for e in kept] == [26, 30]
    assert kept[0]["duration"] == 30 * 60 and kept[0]["clipped"]
    assert datetime.fromisoformat(kept[0]["start"]) == _local(2026, 11, 25, 14, 30)
    assert kept[1] is entries[-1]  # untouched entries are not copied
    assert entries[5]["duration"] == 45 * 60  # the cached entry is unchanged
    before = toggl_data.clip_entries(entries, not_after=_local(2026, 11, 25, 14, 30))
    assert sum(e["duration"] for e in before) == 30 * 3600


def test_unbilled_hours_start_at_the_logged_cutoff(monkeypatch):
    asked = []
    monkeypatch.setattr(toggl_data, "get_entries_since_date",
                        lambda start: asked.append(start) or _november())
    # Date only (no log): from the next day, so Nov 25 is not counted at all.
    hours = toggl_data._lbd_hours_by_day("Acme", date(2026, 11, 25), PROJECTS)
    assert asked == [date(2026, 11, 26)] and sum(hours.values()) == pytest.approx(1.0)

    billing_log.append_period("Acme", _local(2026, 11, 25, 14, 30), start=_local(2026, 11, 1), hours_billed=30)
    asked.clear()
    hours = toggl_data._lbd_hours_by_day("Acme", date(2026, 11, 25), PROJECTS)
    assert asked == [date(2026, 11, 25)]
    assert sum(hours.values()) == pytest.approx(1.5)  # 0.5h tail of Nov 25 + 1h on Nov 30
    assert toggl_data.get_unbilled_start_day("Acme", date(2026, 11, 25)) == date(2026, 11, 25)
    assert toggl_data.get_unbilled_start_day("Acme", date(2026, 11, 30)) == date(2026, 12, 1)


def test_export_starting_on_the_cutoff_day_starts_at_the_cutoff(monkeypatch):
    monkeypatch.setattr(hours_csv_export, "get_entries_for_range", lambda start, end: _november())
    import preferences
    monkeypatch.setattr(preferences, "load_preferences", lambda: _prefs(last_billed_date="2026-11-25"))
    billing_log.append_period("Acme", _local(2026, 11, 25, 14, 30), start=_local(2026, 11, 1), hours_billed=30)

    def hours(start_d):
        found = hours_csv_export.get_project_entries_for_range(101, "Acme", start_d, date(2026, 11, 30))
        return sum(e["duration"] for e in found) / 3600

    assert hours(date(2026, 11, 25)) == pytest.approx(1.5)
    # A range the user starts earlier on purpose is left whole.
    assert hours(date(2026, 11, 2)) == pytest.approx(31.5)


# --- closing a period --------------------------------------------------------

NOW = _local(2026, 12, 1, 17)


def _preview(prefs, **kwargs):
    return billing_close.preview(prefs, "Acme", now=NOW, projects_map=PROJECTS,
                                 entries_provider=lambda start: _november(), **kwargs)


def test_close_proposes_the_moment_the_cap_filled():
    view = _preview(_prefs())
    assert billing_log.parse_ts(view["cutoff"]) == _local(2026, 11, 25, 14, 30)
    assert view["at_cap"] and view["error"] is None
    assert view["hours_billed"] == 30 and view["hours_after"] == 1.5
    assert view["over_cap_hours"] == 0 and view["destination"] == "gusto"
    assert billing_close.summary_line(view) == (
        "30h billed, exactly the 30h cap · 1.5h after the cutoff starts the next period")


def test_the_cutoff_can_be_moved_past_the_cap():
    view = _preview(_prefs(), cutoff="2026-11-25T15:00")
    assert view["hours_billed"] == 30.5 and view["over_cap_hours"] == 0.5
    assert view["hours_after"] == 1.0 and not view["at_cap"]
    assert "0.5h over the 30h cap" in billing_close.summary_line(view)
    assert _preview(_prefs(), cutoff="2026-12-02T09:00")["error"] == "The cutoff cannot be in the future."
    assert _preview(_prefs(), cutoff="2026-10-31T09:00")["error"] == "The cutoff must be after the period's start."


def test_under_the_cap_the_proposal_is_the_last_month_boundary():
    prefs = _prefs(cap_hours=40)
    view = _preview(prefs)
    # The Gusto project: Gusto's deadline, 15:00 on the last business day (Mon Nov 30).
    assert billing_log.parse_ts(view["proposed"]) == _local(2026, 11, 30, 15)
    assert view["hours_billed"] == 31.5 and view["under_cap_hours"] == 8.5
    prefs["gusto_project"] = "Other"
    assert billing_log.parse_ts(_preview(prefs)["proposed"]) == _local(2026, 12, 1)


def test_close_writes_the_record_and_mirrors_the_date():
    prefs = _prefs()
    record = billing_close.close(prefs, "Acme", None, now=NOW, projects_map=PROJECTS,
                                 entries_provider=lambda start: _november())
    assert record["hours_billed"] == 30 and record["destination"] == "gusto"
    assert billing_log.parse_ts(record["start"]) == _local(2026, 11, 1)
    assert prefs["projects"]["Acme"]["last_billed_date"] == "2026-11-25"
    assert billing_log.cutoff_for("Acme", "2026-11-25") == _local(2026, 11, 25, 14, 30)

    # The next period starts at the cutoff: its 1.5h are already on it.
    nxt = _preview(prefs)
    assert billing_log.parse_ts(nxt["start"]) == _local(2026, 11, 25, 14, 30)
    assert nxt["hours_billed"] == 1.5 and nxt["cap_at"] is None

    # Correcting the close replaces the record instead of starting after it.
    fixed = billing_close.close(prefs, "Acme", "2026-11-30T10:00", replace_last=True, now=NOW,
                                projects_map=PROJECTS, entries_provider=lambda start: _november())
    assert fixed["supersedes"] == record["id"] and fixed["hours_billed"] == 30.5
    assert [r["id"] for r in billing_log.periods("Acme")] == [fixed["id"]]
    assert prefs["projects"]["Acme"]["last_billed_date"] == "2026-11-30"


def test_close_refuses_a_bad_cutoff_and_projects_without_a_date():
    with pytest.raises(billing_close.CloseError):
        billing_close.close(_prefs(), "Acme", "2026-12-05T09:00", now=NOW, projects_map=PROJECTS,
                            entries_provider=lambda start: _november())
    assert billing_log.periods("Acme") == []
    with pytest.raises(billing_close.CloseError):
        _preview(_prefs(last_billed_date=""))
    with pytest.raises(billing_close.CloseError):
        _preview(_prefs(), replace_last=True)  # nothing logged to replace


# --- surfaces ----------------------------------------------------------------

def test_mcp_lists_billing_periods(monkeypatch):
    prefs = {**_prefs(last_billed_date="2026-11-25"), "mcp_enabled": True}
    monkeypatch.setattr(S, "load_preferences", lambda: prefs)
    monkeypatch.setattr(toggl_data, "CACHE_ONLY", toggl_data.CACHE_ONLY)
    billing_log.append_period("Acme", _local(2026, 11, 25, 14, 30), start=_local(2026, 11, 1),
                              hours_billed=30, cap_hours=30, hourly_rate=100, destination="gusto")
    out = S.get_billing_periods()
    acme = out["projects"]["Acme"]
    assert billing_log.parse_ts(acme["billed_through"]) == _local(2026, 11, 25, 14, 30)
    (row,) = acme["periods"]
    assert row["hours_billed"] == 30 and row["amount_billed"] == 3000 and row["destination"] == "gusto"
    assert S.get_billing_periods(project="nobody")["error_type"] == "ValueError"
    assert "billed through 2026-11-25 14:30" in S.describe_rule("Acme", prefs["projects"]["Acme"])

    prefs["mcp_anonymize"] = True
    hidden = S.get_billing_periods()
    assert "Acme" not in hidden["projects"] and hidden["anonymized"]
    (row,) = next(iter(hidden["projects"].values()))["periods"]
    assert "note" not in row and row["amount_billed"] != 3000


def test_dashboard_offers_mark_billed_and_renders_the_card(monkeypatch):
    import preferences
    monkeypatch.setattr(preferences, "load_preferences", lambda: _prefs())
    DashboardPanelController._instance = None
    controller = DashboardPanelController()
    capped = {"cap_reached": {"at": "2026-11-25T14:30-05:00", "over_hours": 1.5}}

    mid = _local(2026, 11, 10, 12)       # inside the Nov 1 - Nov 30 cycle
    # Mid-period, nothing to bill and nothing logged to correct: plain text, no link.
    line = controller._billing_line_html("Acme", {}, now=mid)
    assert "billed through Oct 31" in line and "billing-link" not in line
    # The cap is filled: the offer, whatever the date.
    assert "Cap filled: mark billed" in controller._billing_line_html("Acme", capped, now=mid)
    # The Gusto project waits until Gusto holds the cap.
    controller.set_gusto_status({"configured": True, "project": "Acme", "cycle_filled": False})
    assert "Cap filled" not in controller._billing_line_html("Acme", capped, now=mid)
    controller.set_gusto_status({"configured": True, "project": "Acme", "cycle_filled": True})
    assert "Cap filled" in controller._billing_line_html("Acme", capped, now=mid)
    assert controller._billing_line_html("Other", capped, now=mid) == ""
    # Under the cap, "Mark billed" appears at Gusto's deadline for the cycle's last month.
    assert "Mark billed" not in controller._billing_line_html("Acme", {}, now=_local(2026, 11, 30, 14))
    assert "Mark billed\u2026" in controller._billing_line_html("Acme", {}, now=_local(2026, 11, 30, 15))
    # Mid-period with a closed period behind it: only a quiet link to correct that close.
    billing_log.append_period("Acme", _local(2026, 11, 1, 0), start=_local(2026, 10, 1, 0), hours_billed=31)
    line = controller._billing_line_html("Acme", {}, now=mid)
    assert "Mark billed" not in line and 'data-replace="1"' in line and ">Edit<" in line
    billing_log.LOG_FILE.unlink()

    assert controller._render_billing_card_html() == ""
    view = _preview(_prefs(), cutoff="2026-11-25T15:00")
    controller.set_billing_card({**view, "summary": billing_close.summary_line(view),
                                 "start_label": "Sun Nov 1", "history": ["through Oct 31"]})
    html = controller._render_billing_card_html()
    assert 'value="2026-11-25T15:00"' in html and "Bill to cap" in html
    assert "0.5h over the 30h cap" in html and "through Oct 31" in html
    controller.set_billing_card({"project": "Acme", "done": True, "message": "Nov 1 – Nov 25"})
    assert "Acme marked billed" in controller._render_billing_card_html()
