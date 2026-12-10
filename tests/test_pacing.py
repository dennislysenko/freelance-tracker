"""Table tests for the shared pacing decision tree (pacing.py)."""

from datetime import date, timedelta

import pytest

import pacing
from pacing import compute_pacing


# A mid-month Wednesday: day 15 of 30 -> calendar_pct 50, shrinkage weight 1.
MID = date(2026, 4, 15)


def _band(hours, target=100, **kw):
    return compute_pacing(hours, target, today=MID, **kw)["band"]


@pytest.mark.parametrize("hours, expected", [
    (106, "over_target"),
    (100, "complete"),
    (95, "almost"),
    (80, "well_ahead"),     # ratio 1.6
    (60, "ahead"),          # ratio 1.2
    (45, "on_pace"),        # ratio 0.9
    (30, "behind"),         # ratio 0.6
    (20, "way_behind"),     # ratio 0.4
])
def test_bands_mid_month(hours, expected):
    assert _band(hours) == expected


def test_percentage_beats_ratio_ordering():
    # 96% done on day 15 would be "well ahead" by ratio, but percentage wins.
    assert _band(96) == "almost"


def test_carryover_lowers_effective_target():
    r = compute_pacing(40, 100, carryover_balance=20, today=MID)
    assert r["effective_target"] == 80
    assert r["percentage"] == pytest.approx(50)
    assert r["hours_needed"] == 40


def test_negative_carryover_raises_target():
    r = compute_pacing(40, 100, carryover_balance=-10, today=MID)
    assert r["effective_target"] == 110


@pytest.mark.parametrize("day, weight", [(1, 0.2), (3, 0.6), (5, 1.0), (20, 1.0)])
def test_early_cycle_shrinkage(day, weight):
    today = date(2026, 4, day)
    # 10h of 100 on day N of 30 -> raw ratio = (10 / (N/30*100)) ... compute directly.
    r = compute_pacing(10, 100, today=today)
    expected = r["raw_ratio"] * weight + 1.0 * (1 - weight)
    assert r["pace_ratio"] == pytest.approx(expected)


def test_day_one_big_lead_is_shrunk_to_on_pace():
    # 5h on day 1: raw ratio 1.5, shrunk to 1.1 -> on pace, not "ahead".
    r = compute_pacing(5, 100, today=date(2026, 4, 1))
    assert r["raw_ratio"] == pytest.approx(1.5)
    assert r["band"] == "on_pace"


def test_lbd_project_paces_against_billing_cycle(monkeypatch):
    monkeypatch.setattr(pacing, "get_lbd_cycle_progress",
                        lambda lbd, today=None: 20.0)
    monkeypatch.setattr(pacing, "get_lbd_billing_cycle_bounds",
                        lambda lbd: (date(2026, 4, 11), date(2026, 5, 31)))
    monkeypatch.setattr(pacing, "get_lbd_remaining_business_days",
                        lambda lbd, today=None: 30)
    r = compute_pacing(32.2, 132, 0.0, "hourly_with_cap",
                       {"last_billed_date": "2026-04-10"}, today=MID)
    assert r["calendar_pct"] == 20.0
    assert r["cycle_start"] == "2026-04-11"
    assert r["cycle_end"] == "2026-05-31"
    assert r["elapsed_days"] == 5
    assert r["band"] == "ahead"
    assert r["remaining_biz_days"] == 30
    assert r["hours_per_remaining_day"] == pytest.approx((132 - 32.2) / 30)


def test_lbd_bad_date_falls_back_to_calendar_month():
    r = compute_pacing(50, 100, 0.0, "hourly_with_cap",
                       {"last_billed_date": "not-a-date"}, today=MID)
    assert r["cycle_start"] is None
    assert r["calendar_pct"] == pytest.approx(50)


def test_late_cycle_unreachable_cap_downgrades(monkeypatch):
    monkeypatch.setattr(pacing, "get_lbd_cycle_progress", lambda lbd, today=None: 87.5)
    monkeypatch.setattr(pacing, "get_lbd_billing_cycle_bounds",
                        lambda lbd: (date(2026, 3, 1), date(2026, 4, 17)))
    monkeypatch.setattr(pacing, "get_lbd_remaining_business_days", lambda lbd, today=None: 2)
    # 104/132 = 78.7%, ratio 0.9 -> on pace; 28h / 2 days = 14h/day > 8.
    r = compute_pacing(104, 132, 0.0, "hourly_with_cap",
                       {"last_billed_date": "2026-02-28"}, today=MID)
    assert r["band"] == "cap_out_of_reach"
    assert r["color"] == pacing.BLUE


def test_late_cycle_reachable_cap_stays_green(monkeypatch):
    monkeypatch.setattr(pacing, "get_lbd_cycle_progress", lambda lbd, today=None: 87.5)
    monkeypatch.setattr(pacing, "get_lbd_billing_cycle_bounds",
                        lambda lbd: (date(2026, 3, 1), date(2026, 4, 17)))
    monkeypatch.setattr(pacing, "get_lbd_remaining_business_days", lambda lbd, today=None: 2)
    # 120/132 = 90.9%, ratio 1.04 -> on pace; 12h / 2 = 6h/day, fine.
    r = compute_pacing(120, 132, 0.0, "hourly_with_cap",
                       {"last_billed_date": "2026-02-28"}, today=MID)
    assert r["band"] == "on_pace"


def test_guard_inert_with_three_business_days_left(monkeypatch):
    monkeypatch.setattr(pacing, "get_lbd_cycle_progress", lambda lbd, today=None: 85.0)
    monkeypatch.setattr(pacing, "get_lbd_billing_cycle_bounds",
                        lambda lbd: (date(2026, 3, 1), date(2026, 4, 20)))
    monkeypatch.setattr(pacing, "get_lbd_remaining_business_days", lambda lbd, today=None: 3)
    r = compute_pacing(100, 132, 0.0, "hourly_with_cap",
                       {"last_billed_date": "2026-02-28"}, today=MID)
    assert r["band"] == "on_pace"


def test_guard_does_not_apply_to_fixed_monthly():
    # Last business day of the month, far from target: guard is capped-only.
    today = date(2026, 4, 30)
    r = compute_pacing(90, 100, 0.0, "fixed_monthly", {}, today=today)
    assert r["band"] != "cap_out_of_reach"
    assert r["remaining_biz_days"] == 0
    assert r["hours_per_remaining_day"] is None


def test_calendar_month_remaining_business_days():
    # Wed Apr 15 2026: remaining weekdays Apr 16-30 = 11.
    r = compute_pacing(10, 100, today=MID)
    assert r["remaining_biz_days"] == 11
    assert r["hours_per_remaining_day"] == pytest.approx(90 / 11)


def test_label_and_color_follow_band():
    r = compute_pacing(20, 100, today=MID)
    assert r["label"] == pacing.BAND_LABELS["way_behind"]
    assert r["color"] == pacing.BLUE


# --- Work-day pacing -------------------------------------------------------
# December 2026: 23 weekdays; these 6 are calendar days off, leaving 17.
DEC_OFF = {date(2026, 12, d) for d in (11, 14, 15, 24, 25, 28)}


def _dec(hours=40, target=100, today=date(2026, 12, 10), **kw):
    kw.setdefault("is_day_off", lambda d: d in DEC_OFF)
    return compute_pacing(hours, target, today=today, by_workdays=True, **kw)


def test_workdays_today_counts_half_until_logged():
    # Dec 1-4 and 7-9 are 7 full work days; Thu 12-10 is today.
    assert _dec(today_logged=False)["calendar_pct"] == pytest.approx(7.5 / 17 * 100)
    assert _dec(today_logged=True)["calendar_pct"] == pytest.approx(8 / 17 * 100)


def test_workdays_marker_holds_still_over_days_off_and_weekends():
    friday_off = _dec(today=date(2026, 12, 11))["calendar_pct"]
    saturday = _dec(today=date(2026, 12, 12))["calendar_pct"]
    tuesday_off = _dec(today=date(2026, 12, 15))["calendar_pct"]
    assert friday_off == saturday == tuesday_off == pytest.approx(8 / 17 * 100)


def test_workdays_remaining_skips_days_off():
    # After 12-10: 16-18, 21-23, 29-31.
    assert _dec()["remaining_biz_days"] == 9


def test_workdays_without_calendar_count_weekdays():
    r = compute_pacing(40, 100, today=date(2026, 12, 10), by_workdays=True, today_logged=True)
    assert r["calendar_pct"] == pytest.approx(8 / 23 * 100)
    assert r["by_workdays"] is True


def test_workdays_read_more_behind_than_calendar_days_with_days_off_ahead():
    calendar_days = compute_pacing(35, 100, today=date(2026, 12, 10))
    work_days = _dec(35, today_logged=True)
    assert calendar_days["band"] == "on_pace"    # 35% vs 32% of the month
    assert work_days["band"] == "behind"         # 35% vs 47% of the work days


def test_workdays_shrinkage_counts_work_days():
    # Thu 12-3 before logging: 2.5 work days elapsed -> half-strength signal.
    r = _dec(0, today=date(2026, 12, 3))
    assert r["elapsed_days"] == 2.5
    assert r["pace_ratio"] == pytest.approx(0.5)


def test_workdays_lbd_cycle_spans_two_months():
    # Billed through 11-25: cycle 11-26..12-31. Nov 26 is a day off.
    off = DEC_OFF | {date(2026, 11, 26)}
    r = _dec(today=date(2026, 12, 10), billing_type="hourly_with_cap",
             proj_def={"last_billed_date": "2026-11-25"},
             is_day_off=lambda d: d in off, today_logged=True)
    # Nov: 27 (Fri), 30 (Mon) = 2 work days; Dec: 17 -> 19 total; 2 + 8 elapsed.
    assert r["calendar_pct"] == pytest.approx(10 / 19 * 100)
    assert r["remaining_biz_days"] == 9


def test_workday_options_follow_the_preference(monkeypatch):
    import calendar_days_off

    assert pacing.workday_options({"pace_by_workdays": False}) == {"by_workdays": False}

    monkeypatch.setattr(
        calendar_days_off, "get_month_days_off",
        lambda y, m, prefs=None: {"source": "calendar", "vacation_days": 1,
                                  "dates": ["2026-12-11"] if m == 12 else []},
    )
    projection = {"trace": {"worked_day_dates": ["2026-12-09", "2026-12-10"]}}
    opts = pacing.workday_options({}, projection, today=date(2026, 12, 10))
    assert opts["by_workdays"] is True  # on by default
    assert opts["today_logged"] is True
    assert opts["is_day_off"](date(2026, 12, 11))
    assert not opts["is_day_off"](date(2026, 12, 10))
    assert not opts["is_day_off"](date(2026, 11, 11))

    opts = pacing.workday_options({}, {"trace": {"worked_day_dates": ["2026-12-09"]}},
                                  today=date(2026, 12, 10))
    assert opts["today_logged"] is False


def test_pace_by_workdays_preference_validates():
    from preferences import DEFAULT_PREFERENCES, validate_preferences

    assert DEFAULT_PREFERENCES["pace_by_workdays"] is True
    prefs = dict(DEFAULT_PREFERENCES, pace_by_workdays="yes")
    errors = validate_preferences(prefs)
    errors = errors[1] if isinstance(errors, tuple) else errors
    assert any("pace_by_workdays" in e for e in errors)


def test_pace_by_workdays_saves_from_dashboard_settings(monkeypatch):
    import settings_handler
    import settings_view

    saved = {}
    monkeypatch.setattr(settings_handler, "load_preferences", lambda: {})
    monkeypatch.setattr(settings_handler, "validate_preferences", lambda prefs: [])
    monkeypatch.setattr(settings_handler, "save_preferences", lambda prefs: saved.update(prefs))
    assert settings_handler.apply_settings_save({"pace_by_workdays": 0})["ok"]
    assert saved["pace_by_workdays"] is False

    on = settings_view._render_panel_work({})
    off = settings_view._render_panel_work({"pace_by_workdays": False})
    assert 'id="set_pace_by_workdays" checked' in on
    assert 'id="set_pace_by_workdays">' in off


def test_workdays_lists_the_counted_days():
    days = _dec()["workdays"]
    assert len(days) == 17
    assert days[:5] == ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07"]
    assert "2026-12-11" not in days and "2026-12-12" not in days
    assert compute_pacing(40, 100, today=date(2026, 12, 10))["workdays"] is None


def test_workday_segments_render_on_hover_and_can_be_hidden(monkeypatch):
    import dashboard_panel
    from dashboard_panel import DashboardPanelController

    prefs = {
        "project_targets": {},
        "projects": {"Retainer": {"billing_type": "fixed_monthly", "monthly_amount": 1000,
                                  "hour_tracking": "soft", "target_hours": 20}},
    }
    monkeypatch.setattr(dashboard_panel, "load_preferences", lambda: prefs)
    monkeypatch.setattr(dashboard_panel, "get_previous_month_balance", lambda name: (0.0, ""))
    monthly = {"total": 500, "projection": {},
               "all_projects": [{"name": "Retainer", "earnings": 500, "hours": 8, "billable": True}]}

    def render():
        DashboardPanelController._instance = None
        c = DashboardPanelController()
        return c._generate_html({"total": 0, "all_projects": []}, {"total": 0, "all_projects": []}, monthly)

    html = render()
    weekdays_this_month = sum(1 for d in range(1, 32)
                              if _safe_date(d) and _safe_date(d).weekday() < 5)
    assert '<div class="workday-segments">' in html
    assert html.count('class="wd-seg') == weekdays_this_month
    assert 'data-label="' in html

    prefs["show_workday_segments"] = False
    assert '<div class="workday-segments">' not in render()

    prefs["show_workday_segments"] = True
    prefs["pace_by_workdays"] = False
    assert '<div class="workday-segments">' not in render()


def _safe_date(day):
    today = date.today()
    try:
        return date(today.year, today.month, day)
    except ValueError:
        return None
