"""Shared test setup."""

import pytest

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
