"""Regression tests for dashboard popover HTML sizing."""

from datetime import date, datetime, timedelta

import dashboard_panel
import pacing
from dashboard_panel import DashboardPanelController


class _FakePopover:
    def __init__(self):
        self.sizes = []

    def setContentSize_(self, size):
        self.sizes.append(size)


class _FakeViewController:
    def __init__(self):
        self.sizes = []

    def resizeTo_(self, size):
        self.sizes.append(size)


def _make_controller():
    DashboardPanelController._instance = None
    return DashboardPanelController()


def test_dashboard_html_measures_document_height():
    """Popover sizing should measure document height and observe later layout changes."""
    controller = _make_controller()
    controller.set_exportable_projects([
        {
            "id": "1",
            "name": "Pied Piper",
            "can_export": True,
            "can_invoice": True,
            "stripe_customer_id": "cus_123",
            "upwork_contract_id": "12345678",
            "last_billed_date": "",
            "cap_fill_date": "",
        },
    ])
    controller.set_last_updated(datetime(2026, 4, 6, 17, 4))
    controller.set_rate_limited(True)
    controller.set_error_message("network timeout")
    html = controller._generate_html(
        {
            "total": 812.5,
            "all_projects": [
                {
                    "name": "Acme Inc",
                    "earnings": 562,
                    "hours": 3.8,
                    "billable": True,
                    "time_blocks": [
                        {
                            "start": datetime(2026, 4, 6, 9, 0),
                            "stop": datetime(2026, 4, 6, 9, 30),
                            "duration": 1800,
                            "description": "Write follow-up email",
                        },
                    ],
                },
            ],
        },
        {
            "total": 2291.19,
            "all_projects": [
                {"name": "Globex", "earnings": 600, "hours": 4.5, "billable": True},
            ],
        },
        {
            "total": 5062.5,
            "all_projects": [
                {"name": "Stark Industries", "earnings": 4000, "hours": 1.2, "billable": True},
            ],
            "projection": {},
        },
    )

    assert 'class="section-list"' in html
    assert "scheduleReportHeight" in html
    assert "new ResizeObserver" in html
    assert "refresh_projects" in html
    assert "settings" in html
    assert "update_app" in html
    assert "toggleRefreshMenu" in html
    assert "refresh-primary" in html
    assert "refresh-arrow" in html
    assert "Refresh Data" in html
    assert "Refresh Projects" in html
    assert "Clear All Caches" in html
    assert "Open Cache Folder" in html
    assert "Push to Upwork" in html
    assert "upwork_push:" in html
    assert "save_upwork_contract:" in html
    assert "copyDescription(this)" in html
    assert "copy_text:" in html
    assert "Settings" in html
    assert "Toggl rate limit reached. Showing cached data." in html
    assert "Refresh failed. Showing last successful data." in html
    assert "network timeout" in html
    assert "Retry" in html
    assert "document.body.scrollHeight" in html
    assert "document.documentElement.scrollHeight" in html
    assert "window.addEventListener('resize', function()" in html
    assert "syncFooterClearance();" in html
    assert "Last updated: 05:04 PM" in html


def test_measured_height_reapplies_after_estimate_resizes_popover():
    """A repeated DOM height must still override a newer estimated popover size."""
    controller = _make_controller()
    controller.popover = _FakePopover()
    controller._view_controller = _FakeViewController()
    controller._current_panel_height = 422
    controller._last_measured_height = 386

    controller.set_measured_height(386)

    assert controller._current_panel_height == 386
    assert controller.popover.sizes == [(controller.PANEL_WIDTH, 386)]
    assert controller._view_controller.sizes == [(controller.PANEL_WIDTH, 386)]


def test_measured_height_skips_when_native_size_is_already_current():
    """Duplicate DOM reports should not thrash once the native size already matches."""
    controller = _make_controller()
    controller.popover = _FakePopover()
    controller._view_controller = _FakeViewController()
    controller._current_panel_height = 386
    controller._last_measured_height = 386

    controller.set_measured_height(386)

    assert controller.popover.sizes == []
    assert controller._view_controller.sizes == []


def test_preferred_height_uses_last_measured_value():
    """Once the web view has measured content, later opens should reuse that value."""
    controller = _make_controller()
    controller._last_measured_height = 386

    preferred = controller._preferred_panel_height({}, {}, {})

    assert preferred == 386


def test_month_section_includes_zero_hour_projects_with_targets(monkeypatch):
    """Tracked projects should stay visible before any time has been logged this month."""
    controller = _make_controller()

    monkeypatch.setattr(
        dashboard_panel,
        "load_preferences",
        lambda: {
            "project_targets": {
                "Bench Project": 12,
            },
            "projects": {
                "Retainer Client": {
                    "billing_type": "fixed_monthly",
                    "monthly_amount": 2400,
                    "hour_tracking": "required",
                    "target_hours": 20,
                },
            },
            "dashboard_sections": {
                "today": True,
                "week": True,
                "month": True,
            },
        },
    )
    monkeypatch.setattr(
        dashboard_panel,
        "get_previous_month_balance",
        lambda name: (0.0, "Mar"),
    )

    html = controller._generate_html(
        {"total": 0, "all_projects": []},
        {"total": 0, "all_projects": []},
        {
            "total": 0,
            "all_projects": [
                {"name": "Worked Client", "earnings": 500, "hours": 3.0, "billable": True},
            ],
            "projection": {},
        },
    )

    assert "Bench Project: 0.0h / 12.0h (0%)" in html
    assert "Retainer Client: 0.0h / 20.0h (0%)" in html


def test_lbd_capped_projects_use_billing_cycle_pace(monkeypatch):
    """LBD capped projects should pace against their billing-cycle window, not the calendar month."""
    controller = _make_controller()

    monkeypatch.setattr(
        dashboard_panel,
        "load_preferences",
        lambda: {
            "pace_by_workdays": False,  # these cases pin calendar-day pacing
            "project_targets": {},
            "projects": {
                "Retainer Client": {
                    "billing_type": "hourly_with_cap",
                    "hourly_rate": 200,
                    "cap_hours": 132,
                    "last_billed_date": "2026-04-10",
                },
            },
            "dashboard_sections": {
                "today": True,
                "week": True,
                "month": True,
            },
        },
    )
    monkeypatch.setattr(
        dashboard_panel,
        "get_previous_month_balance",
        lambda name: (0.0, "Mar"),
    )
    monkeypatch.setattr(
        pacing,
        "get_lbd_cycle_progress",
        lambda last_billed_date, today=None: 20.0,
    )

    html = controller._generate_html(
        {"total": 0, "all_projects": []},
        {"total": 0, "all_projects": []},
        {
            "total": 6440,
            "all_projects": [
                {
                    "name": "Retainer Client",
                    "earnings": 6440,
                    "hours": 32.2,
                    "billable": True,
                },
            ],
            "projection": {},
        },
    )

    assert "Retainer Client: 32.2h / 132.0h (24%)" in html
    assert "Ahead of pace" in html
    assert 'class="calendar-marker" style="left: 20.0%;' in html


def test_late_cycle_unreachable_cap_downgrades_to_behind(monkeypatch):
    """Final 2 business days: if filling the cap needs >8h/day, a green
    'on pace' is downgraded to 'cap out of reach'."""
    controller = _make_controller()

    monkeypatch.setattr(
        dashboard_panel,
        "load_preferences",
        lambda: {
            "pace_by_workdays": False,  # these cases pin calendar-day pacing
            "project_targets": {},
            "projects": {
                "Retainer Client": {
                    "billing_type": "hourly_with_cap",
                    "hourly_rate": 200,
                    "cap_hours": 132,
                    "last_billed_date": "2026-04-10",
                },
            },
            "dashboard_sections": {"today": True, "week": True, "month": True},
        },
    )
    monkeypatch.setattr(dashboard_panel, "get_previous_month_balance", lambda name: (0.0, "Mar"))
    # 104/132 = 78.7% done, 87.5% of cycle elapsed -> pace ratio ~0.90 -> "On pace".
    monkeypatch.setattr(pacing, "get_lbd_cycle_progress",
                        lambda last_billed_date, today=None: 87.5)
    # 2 business days left; 28h needed / 2 = 14h/day > 8 -> unreachable.
    monkeypatch.setattr(pacing, "get_lbd_remaining_business_days",
                        lambda last_billed_date, today=None: 2)

    html = controller._generate_html(
        {"total": 0, "all_projects": []},
        {"total": 0, "all_projects": []},
        {"total": 20800, "all_projects": [
            {"name": "Retainer Client", "earnings": 20800, "hours": 104.0, "billable": True},
        ], "projection": {}},
    )

    assert "cap out of reach" in html
    assert "On pace" not in html


def test_late_cycle_reachable_cap_stays_on_pace(monkeypatch):
    """Same tail of the cycle, but the remaining gap is small enough to finish
    at a normal pace -> the guard must NOT fire."""
    controller = _make_controller()

    monkeypatch.setattr(
        dashboard_panel,
        "load_preferences",
        lambda: {
            "pace_by_workdays": False,  # these cases pin calendar-day pacing
            "project_targets": {},
            "projects": {
                "Retainer Client": {
                    "billing_type": "hourly_with_cap",
                    "hourly_rate": 200,
                    "cap_hours": 132,
                    "last_billed_date": "2026-04-10",
                },
            },
            "dashboard_sections": {"today": True, "week": True, "month": True},
        },
    )
    monkeypatch.setattr(dashboard_panel, "get_previous_month_balance", lambda name: (0.0, "Mar"))
    monkeypatch.setattr(pacing, "get_lbd_cycle_progress",
                        lambda last_billed_date, today=None: 87.5)
    monkeypatch.setattr(pacing, "get_lbd_remaining_business_days",
                        lambda last_billed_date, today=None: 2)

    # 124/132 = 93.9% done; only 8h to go over 2 days = 4h/day -> reachable.
    html = controller._generate_html(
        {"total": 0, "all_projects": []},
        {"total": 0, "all_projects": []},
        {"total": 24800, "all_projects": [
            {"name": "Retainer Client", "earnings": 24800, "hours": 124.0, "billable": True},
        ], "projection": {}},
    )

    assert "cap out of reach" not in html


def _early_cycle_prefs():
    return {
        "project_targets": {},
        "projects": {
            "Retainer Client": {
                "billing_type": "hourly_with_cap",
                "hourly_rate": 200,
                "cap_hours": 132,
                "last_billed_date": "2026-04-10",
            },
        },
        "dashboard_sections": {"today": True, "week": True, "month": True},
    }


def _patch_early_cycle(monkeypatch):
    today = date.today()
    monkeypatch.setattr(dashboard_panel, "load_preferences", _early_cycle_prefs)
    monkeypatch.setattr(
        dashboard_panel,
        "get_previous_month_balance",
        lambda name: (0.0, "Mar"),
    )
    monkeypatch.setattr(
        pacing,
        "get_lbd_cycle_progress",
        lambda last_billed_date, today=None: 100.0 / 33,
    )
    monkeypatch.setattr(
        pacing,
        "get_lbd_billing_cycle_bounds",
        lambda last_billed_date: (today, today + timedelta(days=32)),
    )


def test_early_cycle_small_lead_shrinks_to_on_pace(monkeypatch):
    """Day 1 of a 33-day cycle: ~1.5pp lead must not trip 'Well ahead'."""
    controller = _make_controller()
    _patch_early_cycle(monkeypatch)

    # 6.0h / 132h = 4.55% vs calendar 3.03% -> raw ratio 1.5 -> "Well ahead"
    # Shrunk on day 1 (weight 0.2): 1.5*0.2 + 0.8 = 1.10 -> "On pace"
    html = controller._generate_html(
        {"total": 0, "all_projects": []},
        {"total": 0, "all_projects": []},
        {
            "total": 1200,
            "all_projects": [
                {"name": "Retainer Client", "earnings": 1200, "hours": 6.0, "billable": True},
            ],
            "projection": {},
        },
    )

    assert "On pace" in html
    assert "Well ahead" not in html


def test_early_cycle_small_lag_shrinks_to_on_pace(monkeypatch):
    """Day 1 of a 33-day cycle: small lag must not trip 'Way behind'."""
    controller = _make_controller()
    _patch_early_cycle(monkeypatch)

    # 1.0h / 132h = 0.76% vs calendar 3.03% -> raw ratio 0.25 -> "Way behind"
    # Shrunk on day 1 (weight 0.2): 0.25*0.2 + 0.8 = 0.85 -> "On pace"
    html = controller._generate_html(
        {"total": 0, "all_projects": []},
        {"total": 0, "all_projects": []},
        {
            "total": 200,
            "all_projects": [
                {"name": "Retainer Client", "earnings": 200, "hours": 1.0, "billable": True},
            ],
            "projection": {},
        },
    )

    assert "On pace" in html
    assert "Way behind" not in html
    assert "Behind" not in html


def test_assistant_apply_runs_off_main_thread_and_reports_back(monkeypatch):
    """Apply must not block the popover: writes go through run_in_background,
    the card shows an in-flight state meanwhile, and the menubar is told how
    many entries landed once they do."""
    from tests.test_assistant import _resolved

    controller = _make_controller()
    proposal = controller.assistant.accept(
        {"kind": "proposal", "entries": _resolved(2), "collisions": [], "message": None}
    )
    writes = []
    controller.assistant._writer = lambda **kw: writes.append(kw)
    monkeypatch.setattr(dashboard_panel, "refresh_contents_calls", [], raising=False)
    monkeypatch.setattr(controller, "refresh_contents", lambda: None)
    invalidated = []
    import toggl_data
    monkeypatch.setattr(toggl_data, "invalidate_entry_days", lambda days: invalidated.extend(days))

    captured = {}

    def fake_run(work, on_done, on_error=None, name=None):
        # Snapshot the in-flight state before completing, as the UI would see it.
        captured["applying_during"] = proposal.applying
        on_done(work())

    monkeypatch.setattr(dashboard_panel, "run_in_background", fake_run)

    reported = []
    controller.assistant_apply(proposal.id, "0,1", on_written=reported.append)

    assert captured["applying_during"] is True
    assert proposal.applying is False
    assert proposal.applied is True
    assert len(writes) == 2
    assert reported == [2]
    assert len(invalidated) >= 1
    # A second click on an applied card is a no-op.
    controller.assistant_apply(proposal.id, "0", on_written=reported.append)
    assert reported == [2]


def _gusto_html(controller):
    return controller._generate_html(
        {"total": 0, "all_projects": []},
        {"total": 0, "all_projects": []},
        {"total": 0, "all_projects": [], "projection": {}},
    )


def test_gusto_push_option_and_stale_badge():
    controller = _make_controller()
    assert 'onclick="gustoPush(event)"' not in _gusto_html(controller)

    controller.set_gusto_status({"configured": True, "stale": True, "running": False,
                                 "meta": "Oct 5–Oct 11 not pushed"})
    html = _gusto_html(controller)
    assert "Push to Gusto" in html
    assert "gustoPush(event)" in html
    assert '<span class="export-badge"' in html
    assert "Oct 5–Oct 11 not pushed" in html

    controller.set_gusto_status({"configured": True, "stale": False, "running": False,
                                 "meta": "Up to date through Oct 11"})
    html = _gusto_html(controller)
    assert "Push to Gusto" in html
    assert '<span class="export-badge"' not in html


def test_gusto_result_card():
    controller = _make_controller()
    controller.set_gusto_card({"status": "success", "title": "Pushed to Gusto",
                               "detail": "Pushed 3 shifts (5.50h) for Oct 5–Oct 11",
                               "issues": ["Tue Oct 6: an entry's times changed in Toggl after it was pushed"]})
    html = _gusto_html(controller)
    assert "Pushed 3 shifts (5.50h)" in html
    assert "times changed in Toggl" in html
    assert "postAction('gusto_dismiss')" in html


def test_gusto_surplus_option_card_button_and_pushed_line():
    controller = _make_controller()
    status = {"configured": True, "stale": True, "running": False, "project": "Acme",
              "meta": "1.5h over the 30h cap held back", "held_hours": 1.5, "held_alert": True,
              "held": ["Nov: 1.5h over the 30h cap held back (0.5h still fits)"],
              "pushed_line": "Gusto: 29.5h of 30h pushed for Nov · as of Mon Nov 23, 9:00 AM"}
    controller.set_gusto_status(status)
    html = _gusto_html(controller)
    assert 'onclick="gustoPushSurplus(event)"' in html and "1.5h over cap" in html

    line = controller._gusto_pushed_html("Acme")
    assert "Gusto: 29.5h of 30h pushed for Nov" in line and "0.5h still fits" in line
    assert 'class="carryover warn"' in line
    assert controller._gusto_pushed_html("Other") == ""

    controller.set_gusto_status({**status, "held_hours": 0, "held_alert": False, "held": [], "stale": False})
    assert 'onclick="gustoPushSurplus(event)"' not in _gusto_html(controller)
    assert 'class="carryover"' in controller._gusto_pushed_html("Acme")

    controller.set_gusto_card({"status": "success", "title": "Pushed to Gusto",
                               "detail": "Nothing new", "held": True})
    assert ">Push surplus too<" in _gusto_html(controller)
    controller.set_gusto_card({"status": "success", "title": "Pushed to Gusto", "detail": "x"})
    assert ">Push surplus too<" not in _gusto_html(controller)


def test_rows_show_non_billable_hours_without_counting_them(monkeypatch):
    controller = _make_controller()
    monkeypatch.setattr(
        dashboard_panel,
        "load_preferences",
        lambda: {
            "project_targets": {},
            "projects": {
                "Retainer Client": {
                    "billing_type": "fixed_monthly",
                    "monthly_amount": 1500,
                    "hour_tracking": "required",
                    "target_hours": 10,
                },
            },
            "dashboard_sections": {"today": True, "week": True, "month": True},
        },
    )
    monkeypatch.setattr(dashboard_panel, "get_previous_month_balance", lambda name: (0.0, "Mar"))

    retainer = {"name": "Retainer Client", "earnings": 1500, "hours": 9.0,
                "non_billable_hours": 5.0, "total_hours": 14.0, "billable": True}
    personal = {"name": "Side Project", "earnings": 0, "hours": 0.0,
                "non_billable_hours": 2.0, "total_hours": 2.0, "billable": False}
    html = controller._generate_html(
        {"total": 0, "all_projects": [dict(retainer, earnings=0, hours=0.0,
                                           non_billable_hours=0.5, total_hours=0.5), personal]},
        {"total": 0, "all_projects": []},
        {"total": 1500, "all_projects": [retainer], "projection": {}},
    )

    # Pacing bar uses the 9 billable hours; the 5 are listed, not counted.
    assert "Retainer Client: 9.0h / 10.0h (90%)" in html
    assert "+5.0h non-billable, not counted (14.0h total)" in html
    assert "(0.0h +0.5h non-billable)" in html
    # A project with no rate shows all its time, no split.
    assert '<span class="hours">2.0h</span>' in html


def _upwork_status(connected=True, pending=130):
    return {
        "configured": True, "connected": connected, "stale": bool(pending),
        "token": "abcd1234", "extension_seen": "2026-03-06T10:00:00" if connected else "",
        "extension_folder": "/path/to/upwork_extension",
        "meta": "2h 10m to add · locks Mon 7:00 AM" if pending else "Up to date",
        "projects": {"Acme": {"line": "Upwork: 2h 10m to add before Mon 7:00 AM",
                              "pending_minutes": pending, "warn": bool(pending)}},
    }


def test_push_to_upwork_lists_linked_projects_first_with_time_to_add():
    controller = _make_controller()
    controller.set_exportable_projects([
        {"id": "1", "name": "Aardvark", "can_export": True, "can_invoice": True},
        {"id": "2", "name": "Acme", "can_export": True, "can_invoice": True,
         "upwork_contract_id": "12345"},
    ])
    controller.set_upwork_status(_upwork_status())
    html = _gusto_html(controller)
    stage = html[html.index('id="upworkStage1"'):html.index('id="upworkSetup"')]
    assert stage.index('data-project-name="Acme"') < stage.index('data-project-name="Aardvark"')
    assert "2h 10m to add" in stage and "Needs contract" in stage
    assert "<span>Push to Upwork</span>" in html and "locks Mon 7:00 AM" in html
    assert 'class="export-badge"' in html
    assert 'data-upwork-connected="1"' in html


def test_upwork_setup_walkthrough_and_project_sub_line():
    controller = _make_controller()
    controller.set_upwork_status(_upwork_status(connected=False))
    html = _gusto_html(controller)
    assert "Set up Upwork push" in html and "Load unpacked" in html
    assert "abcd1234" in html and "/path/to/upwork_extension" in html
    assert "postAction('upwork_setup_extensions')" in html
    assert "Waiting for the extension" in html
    assert 'data-upwork-connected="1"' not in html

    controller.set_upwork_status({**_upwork_status(connected=True), "pairing": "paired",
                                  "extension_text": "Extension paired · last seen Fri Mar 6, 10:00 AM"})
    assert "Extension paired · last seen Fri Mar 6, 10:00 AM" in _gusto_html(controller)

    # A reinstalled extension without its code is not "connected".
    controller.set_upwork_status({**_upwork_status(connected=False), "pairing": "unpaired",
                                  "extension_text": "Extension installed but not paired"})
    html = _gusto_html(controller)
    assert 'upwork-setup-state warn">Extension installed but not paired' in html
    assert 'data-upwork-connected="1"' not in html

    # Firefox-based browsers (Zen) load it as a temporary add-on instead.
    controller.set_upwork_status({**_upwork_status(connected=False), "browser": "Zen", "gecko": True})
    html = _gusto_html(controller)
    assert "Load Temporary Add-on" in html and "about:debugging#/runtime/this-firefox" in html
    assert "Load unpacked" not in html and "In Zen, open" in html

    line = controller._upwork_line_html("Acme")
    assert "Upwork: 2h 10m to add before Mon 7:00 AM" in line and "warn" in line
    assert controller._upwork_line_html("Other") == ""
    controller.set_upwork_status(_upwork_status(pending=0))
    assert 'class="carryover"' in controller._upwork_line_html("Acme")
    assert 'class="export-badge"' not in _gusto_html(controller)


def test_cap_reached_label_names_the_time_and_the_overage():
    from dashboard_panel import _cap_reached_label

    assert _cap_reached_label({"cap_reached": {"at": "2026-11-25T14:00-05:00", "over_hours": 0.25},
                               "cap_fill_date": "2026-11-24"}) == "cap reached Wed Nov 25, 2:00 PM \u00b7 0.25h over"
    assert _cap_reached_label({"cap_reached": {"at": "2026-11-25T14:00-05:00", "over_hours": 0}}) == \
        "cap reached Wed Nov 25, 2:00 PM"
    assert _cap_reached_label({"cap_fill_date": "2026-11-24"}) == "capped as of Nov 24"
    assert _cap_reached_label({}) == ""


def test_filled_cap_surplus_is_shown_quietly():
    controller = _make_controller()
    controller.set_gusto_status({
        "configured": True, "stale": False, "running": False, "project": "Acme",
        "meta": "30h cap filled \u00b7 up to date", "held_hours": 0.5, "held_alert": False,
        "held": ["Nov: 30h cap filled, 0.5h over not pushed"],
        "pushed_line": "Gusto: 30h of 30h pushed for Nov · as of Wed Nov 25, 3:16 PM"})
    html = _gusto_html(controller)
    assert "30h cap filled · up to date" in html
    assert '<span class="export-option-meta">0.5h over cap</span>' in html
    assert 'title="Gusto hours not pushed"' not in html
    assert 'class="carryover warn"' not in controller._gusto_pushed_html("Acme")
