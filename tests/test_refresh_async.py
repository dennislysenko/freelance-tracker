"""The dashboard Refresh loads data off the main thread and shows a spinner."""

import calendar_days_off
import menubar_app
from dashboard_panel import DashboardPanelController
from menubar_app import FreelanceTrackerApp


class _FakeDashboard:
    def __init__(self):
        self.refreshing = []
        self.succeeded = []

    def set_refreshing(self, on, push=True, succeeded=False):
        self.refreshing.append(on)
        if not on:
            self.succeeded.append(succeeded)


class _ManualBackground:
    """Stands in for run_in_background; the test decides when work finishes."""

    def __init__(self):
        self.calls = []

    def __call__(self, work, on_done, on_error=None, name=""):
        self.calls.append((work, on_done, on_error))

    def finish(self, index=-1):
        work, on_done, on_error = self.calls[index]
        try:
            result = work()
        except Exception as exc:
            on_error(exc)
            return
        on_done(result)


def _make_app(monkeypatch):
    app = object.__new__(FreelanceTrackerApp)
    app._dashboard_enabled = True
    app.dashboard = _FakeDashboard()
    app._refresh_in_flight = False
    app._display_dirty = False
    app.computed = 0
    app.applied = []
    app.errors = []

    def compute():
        app.computed += 1
        return ("daily", "weekly", "monthly", 0)

    app._compute_display_data = compute
    app._apply_display_data = app.applied.append
    app._show_display_error = app.errors.append
    bg = _ManualBackground()
    monkeypatch.setattr(menubar_app, "run_in_background", bg)
    return app, bg


def test_forced_refresh_invalidates_then_renders_and_clears_spinner(monkeypatch):
    app, bg = _make_app(monkeypatch)
    steps = []
    monkeypatch.setattr(menubar_app, "force_refresh_entries", lambda: steps.append("entries"))
    monkeypatch.setattr(calendar_days_off, "mark_calendar_stale", lambda: steps.append("calendar"))

    app.update_display_async(force=True)
    assert app._refresh_in_flight
    assert app.dashboard.refreshing == [True]
    assert app.applied == []  # nothing renders until the worker is done

    bg.finish()
    assert steps == ["entries", "calendar"]
    assert app.applied == [("daily", "weekly", "monthly", 0)]
    assert app.dashboard.refreshing == [True, False]
    assert app.dashboard.succeeded == [True]
    assert not app._refresh_in_flight


def test_second_refresh_while_loading_is_dropped(monkeypatch):
    app, bg = _make_app(monkeypatch)
    app.update_display_async()
    app.update_display_async()
    assert len(bg.calls) == 1


def test_sync_update_during_refresh_waits_and_replays(monkeypatch):
    app, bg = _make_app(monkeypatch)
    app.update_display_async()
    app.update_display()  # e.g. an MCP write landed mid-refresh
    assert app.computed == 0
    bg.finish()
    assert len(bg.calls) == 2  # the refresh, then the replay, also in the background
    bg.finish()
    assert app.computed == 2
    assert len(app.applied) == 2
    assert not app._display_dirty


def test_failed_refresh_shows_error_and_clears_spinner(monkeypatch):
    app, bg = _make_app(monkeypatch)

    def boom():
        raise RuntimeError("network down")

    app._compute_display_data = boom
    app.update_display_async()
    bg.finish()
    assert [str(e) for e in app.errors] == ["network down"]
    assert app.dashboard.refreshing == [True, False]
    assert app.dashboard.succeeded == [False]  # no "Refreshed!" after a failure
    assert not app._refresh_in_flight


def test_refresh_button_renders_loading_state():
    DashboardPanelController._instance = None
    controller = DashboardPanelController()
    controller.set_refreshing(True, push=False)
    html = controller._generate_html(*controller._placeholder_data())
    assert 'class="refresh-primary is-loading"' in html
    assert "Refreshing…" in html

    controller.set_refreshing(False, push=False)
    html = controller._generate_html(*controller._placeholder_data())
    assert "refresh-primary is-loading" not in html
    assert 'onclick="startRefresh()"' in html


def test_refreshed_label_shows_briefly_after_success(monkeypatch):
    import dashboard_panel

    DashboardPanelController._instance = None
    controller = DashboardPanelController()
    clock = {"now": 1000.0}
    monkeypatch.setattr(dashboard_panel.time, "time", lambda: clock["now"])

    controller.set_refreshing(True, push=False)
    controller.set_refreshing(False, push=False, succeeded=True)
    html = controller._generate_html(*controller._placeholder_data())
    assert 'class="refresh-primary is-done"' in html
    assert "Refreshed!" in html
    assert 'data-done-ms="3000"' in html

    clock["now"] += dashboard_panel.REFRESHED_LABEL_SECONDS + 0.1
    html = controller._generate_html(*controller._placeholder_data())
    assert "Refreshed!" not in html
    assert 'data-done-ms="0"' in html


def test_failed_refresh_does_not_say_refreshed():
    DashboardPanelController._instance = None
    controller = DashboardPanelController()
    controller.set_refreshing(True, push=False)
    controller.set_refreshing(False, push=False, succeeded=False)
    html = controller._generate_html(*controller._placeholder_data())
    assert "Refreshed!" not in html


def test_auto_refresh_does_not_say_refreshed(monkeypatch):
    app, bg = _make_app(monkeypatch)
    app.update_display_async()  # the 30-minute timer, not a click
    bg.finish()
    assert app.dashboard.succeeded == [False]


def test_update_display_never_computes_inline(monkeypatch):
    app, bg = _make_app(monkeypatch)
    app.update_display()
    assert app.computed == 0 and len(bg.calls) == 1


def test_clear_caches_during_a_refresh_runs_after_it(monkeypatch):
    app, bg = _make_app(monkeypatch)
    cleared = []
    app.update_display_async()
    app.update_display_async(prepare=lambda: cleared.append(1))
    bg.finish()
    assert cleared == [] and len(bg.calls) == 2
    bg.finish()
    assert cleared == [1]
    assert len(bg.calls) == 2


def test_opening_on_old_data_reloads_in_the_background(monkeypatch):
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    app, bg = _make_app(monkeypatch)
    app.dashboard.popover = SimpleNamespace(isShown=lambda: True)
    app.last_update = datetime.now()
    app._reload_if_stale()
    assert bg.calls == []
    app.last_update = datetime.now() - timedelta(hours=2)
    app._reload_if_stale()
    assert len(bg.calls) == 1


def test_second_invoice_click_does_not_create_a_second_draft(monkeypatch):
    import stripe_invoice

    app, bg = _make_app(monkeypatch)
    states = []
    app._set_invoice_state = lambda status, title, detail, **kw: states.append(status)
    app._invoice_project = lambda pid: ("Acme", 100)
    app._save_stripe_customer_mapping = lambda *a: None
    made = []

    def create(**kw):
        made.append(kw)
        return {"date_range_label": "x", "total_hours": 1, "amount_usd": 100,
                "summary": "", "dashboard_url": "u"}

    monkeypatch.setattr(stripe_invoice, "create_draft_invoice_for_project_range", create)
    app._dashboard_create_stripe_invoice("1", "2026-04-01", "2026-04-30", "cus_1")
    app._dashboard_create_stripe_invoice("1", "2026-04-01", "2026-04-30", "cus_1")
    assert states == ["working"] and len(bg.calls) == 1
    bg.finish()
    assert len(made) == 1 and states == ["working", "success"]


def test_second_mark_billed_click_is_ignored(monkeypatch):
    app, bg = _make_app(monkeypatch)
    app._dashboard_billing_confirm({"project": "Acme"})
    app._dashboard_billing_confirm({"project": "Acme"})
    assert len(bg.calls) == 1


def test_network_handlers_hand_off_to_a_worker(monkeypatch):
    """Each of these reaches Toggl, Stripe or OpenAI, so none may do it inline."""
    import settings_handler
    import stripe_invoice

    app, bg = _make_app(monkeypatch)
    inline = []
    monkeypatch.setattr(settings_handler, "apply_settings_save",
                        lambda payload: inline.append("save") or {"ok": True, "errors": []})
    monkeypatch.setattr(stripe_invoice, "list_customers",
                        lambda **kw: inline.append("stripe") or [{"id": "cus_1"}])
    app._billing_card = lambda *a, **k: inline.append("billing") or {"project": "Acme"}
    app._compute_upwork_status = lambda: inline.append("upwork") or {"x": 1}
    replies = []
    app.dashboard._view = "settings"
    app.dashboard.settings_ack = replies.append
    app.dashboard.set_billing_card = replies.append
    app.dashboard.set_upwork_status = replies.append
    app.dashboard.refresh_contents = lambda: None

    app._dashboard_settings_save({})
    app._dashboard_settings_refresh_stripe({"api_key": "x"})
    app._dashboard_billing_preview({"project": "Acme"})
    app._refresh_upwork_status()
    assert inline == [] and replies == []
    for i in range(4):
        bg.finish(i)
    assert inline == ["save", "stripe", "billing", "upwork"]
    assert replies[0]["ok"] and replies[1]["customers"] == [{"id": "cus_1", "display_name": "cus_1"}]
    assert replies[2:] == [{"project": "Acme"}, {"x": 1}]


def test_dismissed_billing_card_does_not_pop_back(monkeypatch):
    app, bg = _make_app(monkeypatch)
    app._billing_card = lambda *a, **k: {"project": "Acme"}
    cards = []
    app.dashboard.set_billing_card = cards.append
    app.dashboard.refresh_contents = lambda: None
    app._dashboard_billing_preview({"project": "Acme"})
    app._dashboard_billing_dismiss()
    bg.finish()
    assert cards == [None]


def test_invoice_working_state_renders():
    DashboardPanelController._instance = None
    controller = DashboardPanelController()
    controller.set_stripe_invoice_state(
        {"status": "working", "title": "Creating draft invoice…", "detail": "Apr"})
    html = controller._generate_html(*controller._placeholder_data())
    assert "Creating draft invoice…" in html
