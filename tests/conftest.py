"""Shared test setup."""

import pytest

import billing_log
import toggl_data


@pytest.fixture(autouse=True)
def _hermetic_billable_policy(monkeypatch):
    """Keep `is_billable_entry` from reaching Toggl or the real cache.

    By default the Toggl plan is unknown and the lookback sees no workspace,
    so an entry's own billable flag decides. Tests of the plan detection
    patch these back to the real functions (captured at import time).
    """
    toggl_data.reset_billable_policy()
    monkeypatch.setattr(toggl_data, "get_workspace_billable_support", lambda: {})
    monkeypatch.setattr(toggl_data, "_workspaces_without_billable_entries", lambda today=None: set())
    yield
    toggl_data.reset_billable_policy()


@pytest.fixture(autouse=True)
def _hermetic_billing_log(monkeypatch, tmp_path):
    """Keep the billing log off the real Application Support folder."""
    monkeypatch.setattr(billing_log, "LOG_FILE", tmp_path / "billing_periods.json")


@pytest.fixture(autouse=True)
def _hermetic_days_off_calendar(monkeypatch):
    """Keep the days-off calendar off the network and the real .env.

    With no ICS URL the projection and work-day pacing use weekdays only.
    Calendar tests patch `load_integration_settings` back themselves.
    """
    import calendar_days_off

    monkeypatch.setattr(calendar_days_off, "load_integration_settings", lambda: {})
