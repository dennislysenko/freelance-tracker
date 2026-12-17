"""Nothing on the app's main thread may reach the network."""

import json
import threading
from datetime import date, datetime

import pytest
import requests

import calendar_days_off
import net_guard
import pacing
import toggl_data


@pytest.fixture
def guarded(monkeypatch):
    """Turn the guard on as the app does; any request that gets through is recorded."""
    sent = []

    def fake_request(self, method, url, *a, **k):
        sent.append(url)
        raise requests.exceptions.ConnectionError("offline")

    monkeypatch.setattr(requests.Session, "request", fake_request)
    monkeypatch.setattr(net_guard, "_forbidden", False)
    log = []
    net_guard.forbid_on_main_thread(log=log.append)
    return sent, log


def _on_worker(fn):
    out = []
    t = threading.Thread(target=lambda: out.append(fn()))
    t.start()
    t.join()
    return out[0]


def test_main_thread_request_is_refused_and_logged_without_the_path(guarded):
    sent, log = guarded
    with pytest.raises(net_guard.MainThreadNetworkError):
        requests.get("https://example.com/private-secret/basic.ics")
    assert sent == []
    assert "example.com" in log[0] and "private-secret" not in log[0].splitlines()[0]


def test_worker_thread_requests_go_through(guarded):
    sent, _log = guarded

    def call():
        with pytest.raises(requests.exceptions.ConnectionError):
            requests.get("https://example.com/x")
        return True

    assert _on_worker(call)
    assert sent == ["https://example.com/x"]


def test_other_processes_are_unaffected():
    assert net_guard.network_allowed()


def test_toggl_reads_serve_old_cache_on_the_main_thread(guarded, monkeypatch, tmp_path):
    import os

    sent, _log = guarded
    monkeypatch.setattr(toggl_data, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(toggl_data, "ENTRY_CACHE_DIR", tmp_path / "entries")
    cache = tmp_path / "projects.json"
    cache.write_text(json.dumps({"1": {"name": "Acme"}}))
    os.utime(cache, (0, 0))  # long past its TTL
    assert toggl_data.get_projects() == {"1": {"name": "Acme"}}
    day = datetime(2026, 4, 1).astimezone()
    with pytest.raises(toggl_data.CacheMissError):
        toggl_data.get_entries_for_range(day, day)
    assert sent == []


def test_stale_calendar_is_not_downloaded_or_parsed_while_drawing(guarded, monkeypatch, tmp_path):
    sent, _log = guarded
    monkeypatch.setattr(calendar_days_off, "load_integration_settings",
                        lambda: {"GOOGLE_CALENDAR_ICS_URL": "https://example.com/cal.ics"})
    monkeypatch.setattr(calendar_days_off, "ICS_CACHE_FILE", tmp_path / "cal.ics")
    monkeypatch.setattr(calendar_days_off, "ICS_META_FILE", tmp_path / "meta.json")
    monkeypatch.setattr(calendar_days_off, "_LAST_RESOLVED", {})
    (tmp_path / "cal.ics").write_text("feed")
    (tmp_path / "meta.json").write_text(
        json.dumps({"url": "https://example.com/cal.ics", "fetched_at": 0}))
    parsed = []

    def parse(first, last, keywords, text):
        parsed.append(first)
        return {date(first.year, first.month, 10)}

    monkeypatch.setattr(calendar_days_off, "get_days_off_dates", parse)
    prefs = {"days_off_keywords": ["ooo"], "projects": {"Acme": {
        "billing_type": "hourly_with_cap", "last_billed_date": "2026-11-25"}}}

    # The background refresh tries the network and works out both cycle months.
    _on_worker(lambda: pacing.warm_workday_calendar(prefs, today=date(2026, 12, 10)))
    assert sent and [(d.year, d.month) for d in parsed] == [(2026, 11), (2026, 12)]

    sent.clear()
    parsed.clear()
    is_off = pacing.workday_options(prefs, today=date(2026, 12, 10))["is_day_off"]
    assert is_off(date(2026, 12, 10)) and is_off(date(2026, 11, 10))
    assert not is_off(date(2026, 12, 11))
    assert sent == [] and parsed == []
