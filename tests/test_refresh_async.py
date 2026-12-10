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
    assert app.computed == 2  # the refresh, then the replay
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
