"""Tests for the MCP server's tool builders, with the data layer stubbed."""

from contextlib import contextmanager as contextmanager_factory
from datetime import date
import json
import sys
from pathlib import Path

import pytest

import mcp_server as S
import mcp_support
import toggl_data


REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _restore_cache_only_flag(monkeypatch):
    # Tool calls force cache-only mode on the shared module; keep that from
    # leaking into other test files that exercise the real fetch path.
    monkeypatch.setattr(toggl_data, "CACHE_ONLY", toggl_data.CACHE_ONLY)


@pytest.fixture
def stubbed(monkeypatch, tmp_path):
    prefs = {
        "mcp_enabled": True,
        "mcp_anonymize": False,
        "cache_ttl_today": 1800,
        "vacation_days_per_month": 4,
        "days_off_keywords": ["pto"],
        "pace_by_workdays": False,  # pacing cases below pin calendar-day pacing
        "project_targets": {"Side Gig": 10},
        "retainer_hourly_rates": {},
        "monthly_rev_share": {"2026-04": 500},
        "projects": {
            "Acme Corp": {
                "billing_type": "hourly_with_cap",
                "hourly_rate": 150,
                "cap_hours": 40,
            },
            "Globex": {
                "billing_type": "fixed_monthly",
                "monthly_amount": 3000,
                "hour_tracking": "soft",
                "target_hours": 30,
            },
        },
    }
    monthly = {
        "total": 4500.0,
        "hours": 32.0,
        "fixed_earnings": 3000.0,
        "all_projects": [
            {"name": "Acme Corp", "hours": 10.0, "earnings": 1500.0, "rate": 150,
             "rate_source": "hourly_with_cap", "billable": True},
            {"name": "Globex", "hours": 22.0, "earnings": 3000.0, "rate": 100,
             "rate_source": "fixed_monthly", "billable": True},
        ],
        "projects": [],
    }
    projection = {
        "projected_earnings": 6000.0,
        "fixed_monthly_total": 3000.0,
        "rev_share_amount": 500.0,
        "projected_variable": 2500.0,
        "worked_days": 8,
        "total_business_days": 22,
        "workable_days": 18,
        "vacation_days": 4,
        "vacation_source": "flat",
        "daily_average": 187.5,
        "is_projection_capped": False,
        "capped_ceiling": None,
        "trace": {"current_total": 4500.0, "worked_day_dates": ["2026-04-01"]},
    }

    monkeypatch.setattr(S, "load_preferences", lambda: prefs)
    monkeypatch.setattr(S, "calculate_period_earnings",
                        lambda period: monthly if period == "monthly"
                        else {"total": 0.0, "hours": 0.0, "all_projects": []})
    monkeypatch.setattr(S, "calculate_monthly_projection", lambda: projection)
    monkeypatch.setattr(S, "get_previous_month_balance", lambda name: (0.0, "Mar"))
    monkeypatch.setattr(S, "_today", lambda: date(2026, 4, 15))

    entry_dir = tmp_path / "by_day"
    entry_dir.mkdir()
    monkeypatch.setattr(toggl_data, "ENTRY_CACHE_DIR", entry_dir)
    monkeypatch.setattr(S, "CACHE_DIR", tmp_path)
    for d in range(1, 16):
        (entry_dir / f"2026-04-{d:02d}.json").write_text('{"version":1,"entries":[]}')
    return prefs, entry_dir


def test_disabled_flag_short_circuits(stubbed):
    prefs, _ = stubbed
    prefs["mcp_enabled"] = False
    out = S.get_overview()
    assert out["error_type"] == "DisabledError"
    assert "Settings" in out["error"]
    # Freshness still answers so an agent can explain why.
    assert S.get_data_freshness()["mcp_enabled"] is False


def test_overview_shape(stubbed):
    out = S.get_overview()
    assert out["this_month"]["total"] == 4500.0
    assert out["projection"]["projected_earnings"] == 6000.0
    assert out["today_date"] == "2026-04-15"
    assert out["data_as_of"] is not None


def test_month_status_pacing_and_attention(stubbed):
    out = S.get_month_status()
    by_name = {p["name"]: p for p in out["projects"]}
    # Acme: 10/40 = 25% on day 15 of 30 (50%) -> ratio 0.5 -> "behind".
    acme = by_name["Acme Corp"]
    assert acme["billing_type"] == "hourly_with_cap"
    assert acme["pacing"]["band"] == "behind"
    assert acme["pacing"]["hours_needed"] == 30
    # Globex: 22/30 = 73% vs 50% -> ratio 1.47 -> "ahead".
    assert by_name["Globex"]["pacing"]["band"] == "ahead"
    # Side Gig has a target but no hours -> still listed, way behind.
    assert by_name["Side Gig"]["pacing"]["band"] == "way_behind"

    reasons = [(a["project"], a["band"]) for a in out["attention"]]
    assert reasons[0] == ("Side Gig", "way_behind")
    assert reasons[1] == ("Acme Corp", "behind")
    assert all("severity" not in a for a in out["attention"])
    assert out["attention"][1]["hours_per_remaining_day"] == pytest.approx(30 / 11, abs=0.01)


def test_project_rules_plain_english(stubbed):
    out = S.get_project_rules()
    text = "\n".join(out["rules_plain_english"])
    assert "Acme Corp: hourly at $150/h, capped at 40h per calendar month" in text
    assert "Globex: fixed $3000/month" in text and "30h soft target" in text
    assert "Side Gig: monthly hour target 10h" in text
    assert out["monthly_rev_share"] == {"2026-04": 500}


def test_anonymize_hides_names_and_scales_money(stubbed):
    prefs, _ = stubbed
    prefs["mcp_anonymize"] = True
    out = S.get_month_status()
    names = {p["name"] for p in out["projects"]}
    assert "Acme Corp" not in names
    assert any(n.startswith("Project ") for n in names)
    assert out["anonymized"] is True
    assert out["month_total"] != 4500.0
    rules = S.get_project_rules()
    assert "Acme" not in json.dumps(rules)


def test_time_entries_grouped_and_filtered(stubbed, monkeypatch):
    entries = [
        {"id": 1, "project_id": 1, "start": "2026-04-14T14:00:00Z", "duration": 3600, "description": "a"},
        {"id": 2, "project_id": 2, "start": "2026-04-14T16:00:00Z", "duration": 1800, "description": "b"},
        {"id": 3, "project_id": 1, "start": "2026-04-15T09:00:00Z", "duration": 7200, "description": "c"},
        {"id": 4, "project_id": 1, "start": "2026-04-15T10:00:00Z", "duration": -1, "description": "running"},
    ]
    monkeypatch.setattr(S, "get_entries_for_range", lambda s, e: entries)
    monkeypatch.setattr(S, "get_projects", lambda: {"1": {"name": "Acme Corp"}, "2": {"name": "Globex"}})

    out = S.get_time_entries("2026-04-14", "2026-04-15")
    assert out["total_hours"] == 3.5
    assert len(out["days"]) == 2

    only_acme = S.get_time_entries("2026-04-15", "2026-04-14", project="acme corp")
    assert only_acme["total_hours"] == 3.0
    assert all(e["project"] == "Acme Corp" for d in only_acme["days"] for e in d["entries"])


def test_time_entries_range_guard(stubbed):
    out = S.get_time_entries("2026-01-01", "2026-06-01")
    assert out["error_type"] == "ValueError"
    assert "92" in out["error"]
    assert S.get_time_entries("nope", "2026-01-01")["error_type"] == "ValueError"


def test_cache_miss_becomes_tool_error(stubbed, monkeypatch):
    def miss(s, e):
        raise toggl_data.CacheMissError([date(2026, 3, 1)])
    monkeypatch.setattr(S, "get_entries_for_range", miss)
    out = S.get_time_entries("2026-03-01", "2026-03-01")
    assert out["error_type"] == "CacheMissError"
    assert "Refresh Now" in out["error"]


def test_data_freshness_reports_stale_today(stubbed):
    out = S.get_data_freshness()
    assert out["today_shard_as_of"] is not None
    assert out["today_shard_stale"] is False
    assert out["this_month_as_of"] is not None


def test_registered_tools_and_prompt():
    tool_names = {t.name for t in S.mcp._tool_manager.list_tools()}
    assert tool_names == {
        "get_overview", "get_month_status", "get_projection",
        "get_project_rules", "get_time_entries", "get_data_freshness", "get_upwork_push",
        "get_gusto_hours", "get_billing_periods", "log_time", "update_entry", "delete_entry",
    }
    assert {p.name for p in S.mcp._prompt_manager.list_prompts()} == {"progress_checkin"}


class _FakeGusto:
    def __init__(self, shifts):
        self.shifts = shifts
        self.calls = []

    def tracker_id(self):
        return "12345"

    def list_shifts(self, tracker_id, start, end):
        self.calls.append((start, end))
        return list(self.shifts)

    def add_shift(self, *args, **kwargs):
        raise AssertionError("a read must never add a shift")


def _gusto_factory(session):
    from contextlib import contextmanager

    @contextmanager
    def factory(slug):
        assert slug == "acme-inc"
        yield session
    return factory


@pytest.fixture
def gusto_stubbed(stubbed, monkeypatch, tmp_path):
    import gusto_sync

    prefs, entry_dir = stubbed
    prefs.update({"gusto_project": "Acme Corp", "gusto_company_slug": "acme-inc"})
    monkeypatch.setattr(gusto_sync, "LOCK_FILE", tmp_path / "gusto_sync.lock")
    monkeypatch.setattr(gusto_sync, "STATE_FILE", tmp_path / "gusto_sync_state.json")
    monkeypatch.setattr(S, "get_projects", lambda: {"111": {"name": "Acme Corp"}})
    entries = [
        {"id": 1, "project_id": 111, "description": "design review",
         "start": "2026-04-02T14:00:00Z", "stop": "2026-04-02T16:00:00Z", "duration": 7200},
        {"id": 2, "project_id": 111, "description": "call",
         "start": "2026-04-14T17:00:00Z", "stop": "2026-04-14T17:15:00Z", "duration": 900},
        {"id": 3, "project_id": 222, "description": "other client",
         "start": "2026-04-03T14:00:00Z", "stop": "2026-04-03T15:00:00Z", "duration": 3600},
    ]
    monkeypatch.setattr(S, "get_entries_for_range", lambda start, end: entries)
    shifts = [
        {"id": "9001", "date": "2026-04-02", "minutes": 120, "notes": ["design review"],
         "clock_in": "2026-04-02T14:00:00Z", "clock_out": "2026-04-02T16:00:00Z"},
        {"id": "9002", "date": "2026-04-09", "minutes": 30, "notes": ["added by hand"],
         "clock_in": "2026-04-09T14:00:00Z", "clock_out": "2026-04-09T14:30:00Z"},
    ]
    return _FakeGusto(shifts)


def test_gusto_hours_compares_with_toggl(gusto_stubbed):
    session = gusto_stubbed
    out = S.build_gusto_hours(session_factory=_gusto_factory(session))
    assert session.calls == [(date(2026, 4, 1), date(2026, 4, 15))]
    assert out["gusto_total_hours"] == 2.5
    assert [d["date"] for d in out["gusto_days"]] == ["2026-04-02", "2026-04-09"]
    cmp = out["comparison"]
    assert cmp["toggl_hours"] == 2.25
    assert cmp["gusto_hours"] == 2.5
    assert cmp["difference_hours"] == -0.25
    assert [e["toggl_id"] for e in cmp["toggl_only"]] == ["2"]
    assert [s["id"] for s in cmp["gusto_only"]] == ["9002"]


def test_gusto_hours_compares_toggl_only_up_to_today(gusto_stubbed, monkeypatch):
    seen = []
    monkeypatch.setattr(S, "get_entries_for_range", lambda start, end: seen.append(end.date()) or [])
    out = S.build_gusto_hours("2026-04-01", "2026-04-30", session_factory=_gusto_factory(gusto_stubbed))
    assert gusto_stubbed.calls == [(date(2026, 4, 1), date(2026, 4, 30))]
    assert seen == [date(2026, 4, 15)]
    assert out["comparison"]["toggl_through"] == "2026-04-15"


def test_gusto_hours_keeps_gusto_numbers_on_cache_miss(gusto_stubbed, monkeypatch):
    def missing(start, end):
        raise toggl_data.CacheMissError([date(2026, 4, 3)])
    monkeypatch.setattr(S, "get_entries_for_range", missing)
    out = S.build_gusto_hours("2026-04-01", "2026-04-10", session_factory=_gusto_factory(gusto_stubbed))
    assert out["gusto_total_hours"] == 2.5
    assert out["comparison"] is None
    assert "Refresh Now" in out["comparison_error"]


def test_gusto_hours_errors_are_tool_errors(gusto_stubbed, stubbed, monkeypatch):
    import gusto_client

    @contextmanager_factory
    def expired(slug):
        raise gusto_client.GustoLoginRequired()
        yield

    out = S._run(S.build_gusto_hours, session_factory=expired)
    assert out["error_type"] == "ValueError"
    assert "Log in to Gusto" in out["error"]

    prefs, _ = stubbed
    prefs["gusto_company_slug"] = ""
    out = S._run(S.build_gusto_hours, session_factory=_gusto_factory(gusto_stubbed))
    assert "not connected" in out["error"]


def test_gusto_hours_waits_for_a_running_push(gusto_stubbed):
    import fcntl
    import gusto_sync

    with open(gusto_sync.LOCK_FILE, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = S._run(S.build_gusto_hours, session_factory=_gusto_factory(gusto_stubbed))
    assert "push is running" in out["error"]
    assert gusto_stubbed.calls == []


def test_server_speaks_mcp_over_stdio(tmp_path):
    """End-to-end: spawn the real server and list tools through the SDK client.

    Preferences are read from the real user location; only the handshake and
    tool listing are exercised, which never touch Toggl.
    """
    import anyio
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def run():
        params = StdioServerParameters(
            command=sys.executable, args=[str(REPO / "mcp_server.py")], cwd=str(REPO),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                return sorted(t.name for t in tools.tools)

    names = anyio.run(run)
    assert "get_month_status" in names


# ---- mcp_support --------------------------------------------------------

def test_registration_snippets_point_at_repo():
    cmd = mcp_support.claude_code_command()
    assert cmd.startswith("claude mcp add --scope user --transport stdio freelance-tracker -- ")
    assert cmd.endswith("mcp_server.py")
    toml = mcp_support.codex_config_block()
    assert toml.startswith("[mcp_servers.freelance-tracker]\n")
    assert 'args = ["' in toml and "mcp_server.py" in toml


def test_detect_registrations(tmp_path):
    assert mcp_support.detect_registrations(tmp_path) == {"claude_code": False, "codex": False}

    (tmp_path / ".claude.json").write_text(json.dumps({
        "projects": {"/x": {"mcpServers": {"freelance-tracker": {}}}}
    }))
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        "[mcp_servers.other]\ncommand='x'\n\n[mcp_servers.freelance-tracker]\ncommand = 'y'\n"
    )
    assert mcp_support.detect_registrations(tmp_path) == {"claude_code": True, "codex": True}

    (tmp_path / ".claude.json").write_text("{not json")
    assert mcp_support.detect_registrations(tmp_path)["claude_code"] is False


def test_month_status_separates_billable_and_non_billable_hours(stubbed):
    _, _ = stubbed
    monthly = S.calculate_period_earnings("monthly")
    monthly.update({"hours": 32.0, "non_billable_hours": 5.0, "total_hours": 37.0})
    globex = monthly["all_projects"][1]
    globex.update({"non_billable_hours": 5.0, "total_hours": 27.0})

    out = S.get_month_status()
    row = {p["name"]: p for p in out["projects"]}["Globex"]

    assert out["month_hours"] == 32.0
    assert out["month_non_billable_hours"] == 5.0
    assert out["month_total_hours"] == 37.0
    assert row["hours"] == row["billable_hours"] == 22.0
    assert row["non_billable_hours"] == 5.0
    assert row["total_hours"] == 27.0
    # Pacing is on billable hours only: 22/30 on day 15 -> "ahead", as before.
    assert row["pacing"]["band"] == "ahead"


def test_time_entries_flag_non_billable(stubbed, monkeypatch):
    entries = [
        {"id": 1, "project_id": 1, "start": "2026-04-14T14:00:00Z", "duration": 3600,
         "description": "a", "billable": True},
        {"id": 2, "project_id": 1, "start": "2026-04-14T16:00:00Z", "duration": 1800,
         "description": "own bug", "billable": False},
    ]
    monkeypatch.setattr(S, "get_entries_for_range", lambda s, e: entries)
    monkeypatch.setattr(S, "get_projects", lambda: {"1": {"name": "Acme Corp"}})

    out = S.get_time_entries("2026-04-14", "2026-04-14")

    assert out["total_hours"] == 1.5
    assert out["billable_hours"] == 1.0
    assert out["non_billable_hours"] == 0.5
    assert out["days"][0]["non_billable_hours"] == 0.5
    assert [e["billable"] for e in out["days"][0]["entries"]] == [True, False]


def test_gusto_hours_comparison_skips_non_billable(gusto_stubbed, monkeypatch):
    entries = [
        {"id": 1, "project_id": 111, "description": "design review", "billable": True,
         "start": "2026-04-02T14:00:00Z", "stop": "2026-04-02T16:00:00Z", "duration": 7200},
        {"id": 2, "project_id": 111, "description": "own bug", "billable": False,
         "start": "2026-04-14T17:00:00Z", "stop": "2026-04-14T17:15:00Z", "duration": 900},
    ]
    monkeypatch.setattr(S, "get_entries_for_range", lambda start, end: entries)

    cmp = S.build_gusto_hours(session_factory=_gusto_factory(gusto_stubbed))["comparison"]

    assert cmp["toggl_hours"] == 2.0
    assert cmp["toggl_non_billable_hours"] == 0.25
    assert cmp["toggl_only"] == []
