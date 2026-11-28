"""When Toggl's per-entry billable flag counts, and LBD windows that cross months."""

from datetime import date
import json

import pytest

import settings_handler
import toggl_data
from preferences import DEFAULT_PREFERENCES, validate_preferences
from tests.test_toggl_data_cache_sync import (
    _FakeResponse,
    _configure_cache_env,
    _entry,
)

# The real functions; conftest stubs them for every other test.
REAL_SUPPORT = toggl_data.get_workspace_billable_support
REAL_LOOKBACK = toggl_data._workspaces_without_billable_entries

PAID_WS = 111
FREE_WS = 222

FEATURES_PAYLOAD = [
    {"workspace_id": PAID_WS, "features": [
        {"feature_id": 0, "name": "free", "enabled": True},
        {"feature_id": 72, "name": "billable_rates", "enabled": True},
    ]},
    {"workspace_id": FREE_WS, "features": [
        {"feature_id": 0, "name": "free", "enabled": True},
        {"feature_id": 72, "name": "billable_rates", "enabled": False},
    ]},
]


def _ws(entry, workspace_id, billable):
    return {**entry, "workspace_id": workspace_id, "billable": billable}


def _env(monkeypatch, tmp_path, *, projects=None, assume_all=False):
    prefs = {
        "cache_ttl_today": 1800,
        "cache_ttl_projects": 86400,
        "projects": projects or {},
        "retainer_hourly_rates": {},
        "assume_all_billable": assume_all,
    }
    cache_dir, entry_dir = _configure_cache_env(monkeypatch, tmp_path, prefs=prefs)
    monkeypatch.setattr(toggl_data, "is_currently_rate_limited", lambda: False)
    return prefs, cache_dir, entry_dir


def _use_real_detection(monkeypatch, features=FEATURES_PAYLOAD):
    calls = []

    def fake_get(url, auth=None, params=None, timeout=None):
        calls.append(url)
        assert url.endswith("/me/features"), url
        return _FakeResponse(features)

    monkeypatch.setattr(toggl_data.requests, "get", fake_get)
    monkeypatch.setattr(toggl_data, "get_workspace_billable_support", REAL_SUPPORT)
    monkeypatch.setattr(toggl_data, "_workspaces_without_billable_entries", REAL_LOOKBACK)
    toggl_data.reset_billable_policy()
    return calls


# --- plan detection ----------------------------------------------------------


def test_parse_billable_support_reads_billable_rates_per_workspace():
    assert toggl_data._parse_billable_support(FEATURES_PAYLOAD) == {
        str(PAID_WS): True, str(FREE_WS): False}
    # No billable_rates feature listed -> unknown, left out.
    assert toggl_data._parse_billable_support(
        [{"workspace_id": 5, "features": [{"name": "free", "enabled": True}]}]) == {}
    assert toggl_data._parse_billable_support({"unexpected": "shape"}) == {}


def test_free_plan_ignores_flag_and_paid_plan_respects_it(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    _use_real_detection(monkeypatch)

    assert toggl_data.is_billable_entry({"workspace_id": FREE_WS, "billable": False})
    # Paid plan: a deliberate non-billable entry still does not count.
    assert not toggl_data.is_billable_entry({"workspace_id": PAID_WS, "billable": False})
    assert toggl_data.is_billable_entry({"workspace_id": PAID_WS, "billable": True})


def test_plan_lookup_is_one_call_then_cached(monkeypatch, tmp_path):
    _, cache_dir, _ = _env(monkeypatch, tmp_path)
    calls = _use_real_detection(monkeypatch)

    toggl_data.get_workspace_billable_support()
    toggl_data.get_workspace_billable_support()
    toggl_data.reset_billable_policy()
    toggl_data.is_billable_entry({"workspace_id": FREE_WS, "billable": False})

    assert len(calls) == 1
    cached = json.loads((cache_dir / "workspace_features.json").read_text())
    assert cached == {"workspaces": {str(PAID_WS): True, str(FREE_WS): False}}


def test_plan_lookup_never_calls_toggl_in_cache_only_mode(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    calls = _use_real_detection(monkeypatch)
    monkeypatch.setattr(toggl_data, "CACHE_ONLY", True)

    assert toggl_data.get_workspace_billable_support() == {}
    assert calls == []


def test_plan_lookup_failure_keeps_stale_cache(monkeypatch, tmp_path):
    _, cache_dir, _ = _env(monkeypatch, tmp_path)
    (cache_dir / "workspace_features.json").write_text(
        json.dumps({"workspaces": {str(FREE_WS): False}}))
    monkeypatch.setattr(toggl_data, "get_workspace_billable_support", REAL_SUPPORT)
    monkeypatch.setattr(toggl_data, "load_preferences",
                        lambda: {"cache_ttl_projects": 0})  # force a refetch

    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(toggl_data.requests, "get", boom)
    assert toggl_data.get_workspace_billable_support() == {str(FREE_WS): False}


# --- data fallback when the plan is unknown ----------------------------------


def _write_shard(entry_dir, day, entries):
    (entry_dir / f"{day.isoformat()}.json").write_text(json.dumps({
        "version": toggl_data.ENTRY_CACHE_VERSION, "day": day.isoformat(),
        "entries": entries, "fetched_at": "2026-04-11T00:00:00+00:00"}))


def test_unknown_plan_with_only_non_billable_entries_counts_them(monkeypatch, tmp_path):
    _, _, entry_dir = _env(monkeypatch, tmp_path)
    _use_real_detection(monkeypatch, features=[])  # plan unknown for every workspace
    _write_shard(entry_dir, date(2026, 4, 9), [
        _ws(_entry(1, 101, "2026-04-09T14:00:00Z", 3600, "a"), FREE_WS, False),
        _ws(_entry(2, 101, "2026-04-09T16:00:00Z", 3600, "b"), PAID_WS, True),
    ])
    _write_shard(entry_dir, date(2026, 4, 10), [
        _ws(_entry(3, 101, "2026-04-10T14:00:00Z", 3600, "c"), PAID_WS, False),
    ])

    # Never a billable:true entry in this workspace -> the flag was never set.
    assert toggl_data.is_billable_entry({"workspace_id": FREE_WS, "billable": False})
    # This workspace uses the flag, so its non-billable entry stays excluded.
    assert not toggl_data.is_billable_entry({"workspace_id": PAID_WS, "billable": False})


def test_known_plan_beats_the_data_fallback(monkeypatch, tmp_path):
    _, _, entry_dir = _env(monkeypatch, tmp_path)
    _use_real_detection(monkeypatch)
    # Paid workspace where every recent entry happens to be non-billable.
    _write_shard(entry_dir, date(2026, 4, 9), [
        _ws(_entry(1, 101, "2026-04-09T14:00:00Z", 3600, "a"), PAID_WS, False),
    ])
    assert not toggl_data.is_billable_entry({"workspace_id": PAID_WS, "billable": False})


# --- the setting -------------------------------------------------------------


def test_assume_all_billable_setting_overrides_the_plan(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, assume_all=True)
    calls = _use_real_detection(monkeypatch)

    assert toggl_data.is_billable_entry({"workspace_id": PAID_WS, "billable": False})
    assert toggl_data.is_billable_entry({"billable": False})
    assert calls == []  # no plan lookup needed


def test_assume_all_billable_is_validated_and_saved(monkeypatch):
    assert DEFAULT_PREFERENCES["assume_all_billable"] is False
    assert validate_preferences({**DEFAULT_PREFERENCES, "assume_all_billable": True}) == []
    assert validate_preferences({**DEFAULT_PREFERENCES, "assume_all_billable": "yes"}) == [
        "'assume_all_billable': must be true or false"]

    saved = {}
    monkeypatch.setattr(settings_handler, "load_preferences", lambda: {})
    monkeypatch.setattr(settings_handler, "validate_preferences", lambda prefs: [])
    monkeypatch.setattr(settings_handler, "save_preferences", lambda prefs: saved.update(prefs))
    result = settings_handler.apply_settings_save({"assume_all_billable": 1})
    assert result["ok"]
    assert saved["assume_all_billable"] is True


# --- free plan end to end, and LBD windows that start last month -------------


LBD_PROJECTS = {
    "Client A": {"billing_type": "hourly_with_cap", "hourly_rate": 100,
                 "cap_hours": 50, "last_billed_date": "2026-03-22"},
}


def _lbd_env(monkeypatch, tmp_path, since_entries, month_entries):
    _env(monkeypatch, tmp_path, projects=LBD_PROJECTS)
    monkeypatch.setattr(toggl_data, "get_projects", lambda: {"101": {"name": "Client A"}})
    monkeypatch.setattr(toggl_data, "get_entries_since_date", lambda start: since_entries)
    monkeypatch.setattr(toggl_data, "get_entries_with_cache", lambda period: month_entries)


def test_lbd_non_billable_hours_cover_the_billing_period_not_the_month(monkeypatch, tmp_path):
    # Today is 2026-04-11 (frozen); the period runs 3/23 -> 4/30.
    march = [
        _ws(_entry(1, 101, "2026-03-25T14:00:00Z", 3 * 3600, "own bug"), PAID_WS, False),
        _ws(_entry(2, 101, "2026-03-26T14:00:00Z", 6 * 3600, "work"), PAID_WS, True),
    ]
    april = [
        _ws(_entry(3, 101, "2026-04-03T14:00:00Z", 2 * 3600, "own bug"), PAID_WS, False),
        _ws(_entry(4, 101, "2026-04-06T14:00:00Z", 5 * 3600, "work"), PAID_WS, True),
    ]
    _lbd_env(monkeypatch, tmp_path, march + april, april)

    data = toggl_data.calculate_period_earnings("monthly")
    (project,) = data["all_projects"]

    assert project["hours"] == pytest.approx(11)
    assert project["non_billable_hours"] == pytest.approx(5)  # was 2: April only
    assert project["total_hours"] == pytest.approx(16)
    assert project["earnings"] == pytest.approx(1100)


def test_free_plan_lbd_project_counts_every_hour_since_last_billed(monkeypatch, tmp_path):
    march = [_ws(_entry(1, 101, "2026-03-25T14:00:00Z", 3 * 3600, "w"), FREE_WS, False)]
    april = [_ws(_entry(2, 101, "2026-04-03T14:00:00Z", 4 * 3600, "w"), FREE_WS, False)]
    _lbd_env(monkeypatch, tmp_path, march + april, april)
    _use_real_detection(monkeypatch)

    data = toggl_data.calculate_period_earnings("monthly")
    (project,) = data["all_projects"]

    assert project["hours"] == pytest.approx(7)
    assert project["non_billable_hours"] == 0
    assert project["earnings"] == pytest.approx(700)


def test_lbd_project_with_only_last_month_non_billable_time_is_still_listed(monkeypatch, tmp_path):
    march = [_ws(_entry(1, 101, "2026-03-25T14:00:00Z", 3 * 3600, "own bug"), PAID_WS, False)]
    _lbd_env(monkeypatch, tmp_path, march, [])

    data = toggl_data.calculate_period_earnings("monthly")
    (project,) = data["all_projects"]
    assert project["hours"] == 0
    assert project["non_billable_hours"] == pytest.approx(3)
