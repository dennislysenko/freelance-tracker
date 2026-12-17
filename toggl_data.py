"""Real Toggl API integration for menu bar app."""

import os
import json
import shutil
import requests
import calendar
import net_guard
from datetime import datetime, timedelta, timezone
from collections import defaultdict
from pathlib import Path
from preferences import CACHE_DIR, load_preferences
from api_audit import log_api_request, is_currently_rate_limited
from carryover import get_balance, get_balance_record, set_balance, get_previous_month_str
from integrations import load_integration_settings

# Configuration
BASE_URL = "https://api.track.toggl.com/api/v9"

# Rate limit state
_rate_limited = False

# Cache-only mode: never call Toggl, serve whatever is on disk. Set by the MCP
# server (FREELANCE_TRACKER_CACHE_ONLY=1) so a second process can read the
# shared cache without spending the menu bar app's API budget. Stale shards
# are served as-is; only a shard that does not exist at all is an error.
CACHE_ONLY = os.getenv("FREELANCE_TRACKER_CACHE_ONLY") == "1"


def _cache_only():
    """Cache-only for the whole process, or on the app's main thread (net_guard)."""
    return CACHE_ONLY or not net_guard.network_allowed()


class CacheMissError(RuntimeError):
    """Raised in cache-only mode when required data has never been cached."""

    def __init__(self, days=None, what="time entries"):
        self.days = sorted(set(days or []))
        if self.days:
            first, last = self.days[0], self.days[-1]
            span = first.isoformat() if first == last else f"{first.isoformat()} to {last.isoformat()}"
            detail = f"{what} for {span} are not cached"
        else:
            detail = f"{what} are not cached"
        super().__init__(
            f"{detail}. Open the Freelance Tracker dashboard (or press Refresh Now) "
            "to populate the cache, then retry."
        )
ENTRY_CACHE_VERSION = 1
ENTRY_CACHE_DIR = CACHE_DIR / "entries" / "by_day"
ENTRY_CACHE_DIR.mkdir(parents=True, exist_ok=True)

def _get_api_token():
    token = load_integration_settings().get("TOGGL_API_TOKEN") or os.getenv("TOGGL_API_TOKEN")
    if not token:
        raise ValueError("TOGGL_API_TOKEN not found. Add it in Settings > Integrations.")
    return token


def _get_workspace_id():
    return load_integration_settings().get("TOGGL_WORKSPACE_ID") or os.getenv("TOGGL_WORKSPACE_ID")


def is_rate_limited():
    """Check if we're currently rate limited."""
    global _rate_limited
    return _rate_limited


def _entry_cache_file_for_day(day):
    ENTRY_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return ENTRY_CACHE_DIR / f"{day.isoformat()}.json"


def _local_day_bounds(day):
    return (
        datetime.combine(day, datetime.min.time()).astimezone(),
        datetime.combine(day, datetime.max.time()).astimezone(),
    )


def _list_days_in_range(start_date, end_date):
    start_day = start_date.astimezone().date()
    end_day = end_date.astimezone().date()
    days = []
    current = start_day
    while current <= end_day:
        days.append(current)
        current += timedelta(days=1)
    return days


def _partition_entries_by_local_start_day(entries):
    grouped = defaultdict(list)
    for entry in entries:
        start_iso = entry.get("start")
        if not start_iso:
            continue
        try:
            local_day = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).astimezone().date()
        except ValueError:
            continue
        grouped[local_day].append(entry)
    return grouped


def _entry_in_range(entry, start_date, end_date):
    start_iso = entry.get("start")
    if not start_iso:
        return False
    try:
        entry_start = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return False
    return start_date <= entry_start <= end_date


def _load_entry_day_payload(day):
    cache_file = _entry_cache_file_for_day(day)
    if cache_file.exists():
        try:
            with open(cache_file, 'r') as f:
                payload = json.load(f)
            if payload.get("version") == ENTRY_CACHE_VERSION and payload.get("day") == day.isoformat():
                return payload
        except Exception:
            pass

    # Upgrade path: reuse legacy full-day daily cache files if present.
    start_dt, end_dt = _local_day_bounds(day)
    legacy_entries = get_cached_entries(f"daily_{day.isoformat()}", start_dt, end_dt)
    if legacy_entries is None:
        return None
    _store_entry_day_payload(day, legacy_entries)
    try:
        with open(cache_file, 'r') as f:
            return json.load(f)
    except Exception:
        return None


def _store_entry_day_payload(day, entries):
    cache_file = _entry_cache_file_for_day(day)
    with open(cache_file, 'w') as f:
        json.dump({
            "version": ENTRY_CACHE_VERSION,
            "day": day.isoformat(),
            "fetched_at": datetime.now().isoformat(),
            "entries": entries,
        }, f)


def _store_entries_for_range(start_date, end_date, entries):
    grouped = _partition_entries_by_local_start_day(entries)
    for day in _list_days_in_range(start_date, end_date):
        _store_entry_day_payload(day, grouped.get(day, []))


def _day_cache_is_fresh(day):
    cache_file = _entry_cache_file_for_day(day)
    if not cache_file.exists():
        return False

    today = datetime.now().astimezone().date()
    if day != today:
        return True

    prefs = load_preferences()
    cache_ttl = prefs.get('cache_ttl_today', 1800)
    cache_age = datetime.now().timestamp() - cache_file.stat().st_mtime
    return cache_age < cache_ttl


def _read_cached_entries_from_day_shards(start_date, end_date, ignore_today_ttl=False):
    all_entries = []
    for day in _list_days_in_range(start_date, end_date):
        payload = _load_entry_day_payload(day)
        if payload is None:
            return None
        if not ignore_today_ttl and not _day_cache_is_fresh(day):
            return None
        all_entries.extend(payload.get("entries", []))
    return [entry for entry in all_entries if _entry_in_range(entry, start_date, end_date)]


def merge_ranges(ranges):
    """Merge overlapping or touching datetime ranges."""
    normalized = []
    for start_date, end_date in ranges:
        if start_date is None or end_date is None:
            continue
        start_local = start_date.astimezone()
        end_local = end_date.astimezone()
        if end_local < start_local:
            start_local, end_local = end_local, start_local
        normalized.append((start_local, end_local))

    if not normalized:
        return []

    normalized.sort(key=lambda pair: pair[0])
    merged = [normalized[0]]
    for start_date, end_date in normalized[1:]:
        last_start, last_end = merged[-1]
        if start_date <= last_end + timedelta(seconds=1):
            merged[-1] = (last_start, max(last_end, end_date))
        else:
            merged.append((start_date, end_date))
    return merged


def _day_ranges_within(start_date, end_date, days):
    ranges = []
    sorted_days = sorted(set(days))
    if not sorted_days:
        return ranges

    run_start = run_end = sorted_days[0]
    for day in sorted_days[1:]:
        if day == run_end + timedelta(days=1):
            run_end = day
            continue
        start_bound, _ = _local_day_bounds(run_start)
        _, end_bound = _local_day_bounds(run_end)
        ranges.append((max(start_date, start_bound), min(end_date, end_bound)))
        run_start = run_end = day

    start_bound, _ = _local_day_bounds(run_start)
    _, end_bound = _local_day_bounds(run_end)
    ranges.append((max(start_date, start_bound), min(end_date, end_bound)))
    return ranges


def _missing_entry_ranges(start_date, end_date):
    missing_days = [
        day for day in _list_days_in_range(start_date, end_date)
        if not _day_cache_is_fresh(day)
    ]
    return _day_ranges_within(start_date, end_date, missing_days)


def refresh_entry_ranges(ranges):
    """Fetch fresh Toggl entries for each merged range and populate day shards."""
    for start_date, end_date in merge_ranges(ranges):
        entries = get_time_entries(start_date, end_date)
        _store_entries_for_range(start_date, end_date, entries)


def invalidate_entry_days(days):
    """Delete shared day shards for the given days."""
    for day in set(days):
        _entry_cache_file_for_day(day).unlink(missing_ok=True)


def clear_all_caches():
    """Delete all cached Toggl data, including shared day shards and legacy cache files."""
    if ENTRY_CACHE_DIR.exists():
        shutil.rmtree(ENTRY_CACHE_DIR)

    for path in CACHE_DIR.iterdir():
        if path == ENTRY_CACHE_DIR:
            continue
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.is_file():
            path.unlink(missing_ok=True)

    ENTRY_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def get_entries_for_range(start_date, end_date, force_refresh=False):
    """Return raw Toggl entries for a date range using shared day-sharded caches."""
    start_local = start_date.astimezone()
    end_local = end_date.astimezone()
    if end_local < start_local:
        start_local, end_local = end_local, start_local

    if _cache_only():
        absent = [
            day for day in _list_days_in_range(start_local, end_local)
            if not _entry_cache_file_for_day(day).exists()
        ]
        if absent:
            raise CacheMissError(absent)
    elif force_refresh:
        refresh_entry_ranges([(start_local, end_local)])
    else:
        missing_ranges = _missing_entry_ranges(start_local, end_local)
        if missing_ranges:
            refresh_entry_ranges(missing_ranges)

    cached_entries = _read_cached_entries_from_day_shards(
        start_local, end_local, ignore_today_ttl=True
    )
    return cached_entries or []


class TogglFetchError(RuntimeError):
    """A fresh Toggl fetch failed (rate limit, network, HTTP error)."""


def fetch_entries_fresh(start_date, end_date):
    """Fetch entries straight from Toggl, never from cache; raise on failure.

    For callers that must not act on stale data. Past days are cached
    permanently once written, so a day cached before its last entries were
    logged would otherwise be read short forever; the Gusto push uses this so
    hours are never under-reported. Unlike `get_time_entries` there is no
    fallback: a rate limit or network error raises `TogglFetchError` instead
    of returning cached or empty data. Successful results refresh the day
    shards. Costs 1 call.
    """
    global _rate_limited
    if _cache_only():
        raise TogglFetchError("Toggl is in cache-only mode in this process.")
    start_local = start_date.astimezone()
    end_local = end_date.astimezone()
    try:
        response = requests.get(
            f"{BASE_URL}/me/time_entries",
            auth=(_get_api_token(), "api_token"),
            params={"start_date": start_local.isoformat(), "end_date": end_local.isoformat()},
            timeout=10,
        )
    except requests.exceptions.RequestException as exc:
        log_api_request("/me/time_entries", "GET", error=str(exc))
        raise TogglFetchError(f"Toggl request failed: {exc}") from exc
    if response.status_code == 402:
        _rate_limited = True
        log_api_request("/me/time_entries", "GET", status_code=402, rate_limited=True)
        raise TogglFetchError("Toggl rate limit reached; try again later.")
    if response.status_code >= 400:
        log_api_request("/me/time_entries", "GET", status_code=response.status_code)
        raise TogglFetchError(f"Toggl returned HTTP {response.status_code}.")
    _rate_limited = False
    log_api_request("/me/time_entries", "GET", status_code=response.status_code)
    entries = response.json() or []
    _store_entries_for_range(start_local, end_local, entries)
    return entries


def get_time_entries(start_date, end_date):
    """
    Fetch time entries for a date range.
    Returns cached data if rate limited (402) or the request fails.
    """
    global _rate_limited
    url = f"{BASE_URL}/me/time_entries"
    api_token = _get_api_token()
    params = {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat()
    }

    try:
        response = requests.get(url, auth=(api_token, "api_token"), params=params, timeout=10)

        # Check for rate limiting (402)
        if response.status_code == 402:
            _rate_limited = True
            log_api_request("/me/time_entries", "GET", status_code=402, rate_limited=True, cached=True)

            # Try to return cached data
            cached_data = _read_cached_entries_from_day_shards(
                start_date, end_date, ignore_today_ttl=True
            )
            if cached_data is None:
                cache_key = f"daily_{start_date.date().isoformat()}"
                cached_data = get_cached_entries(cache_key, start_date, end_date)
            if cached_data is not None:
                return cached_data
            else:
                # No cache available, return empty
                return []

        response.raise_for_status()
        _rate_limited = False
        log_api_request("/me/time_entries", "GET", status_code=response.status_code)
        return response.json()

    except requests.exceptions.RequestException as e:
        log_api_request("/me/time_entries", "GET", error=str(e))
        # Try to return cached data on any error
        cached_data = _read_cached_entries_from_day_shards(
            start_date, end_date, ignore_today_ttl=True
        )
        if cached_data is None:
            cache_key = f"daily_{start_date.date().isoformat()}"
            cached_data = get_cached_entries(cache_key, start_date, end_date)
        if cached_data is not None:
            log_api_request("/me/time_entries", "GET", cached=True)
            return cached_data
        raise


def get_projects():
    """
    Fetch all projects with their rates (cached).
    Returns cached data if rate limited (402).
    """
    global _rate_limited
    cache_file = CACHE_DIR / "projects.json"
    prefs = load_preferences()
    cache_ttl = prefs.get('cache_ttl_projects', 86400)

    # Check if cache exists and is still valid
    if cache_file.exists():
        cache_age = datetime.now().timestamp() - cache_file.stat().st_mtime
        if cache_age < cache_ttl or _cache_only():
            log_api_request("/me/projects", "GET", cached=True)
            with open(cache_file, 'r') as f:
                return json.load(f)
    if _cache_only():
        raise CacheMissError(what="projects")

    # Fetch fresh data
    url = f"{BASE_URL}/me/projects"
    api_token = _get_api_token()

    try:
        response = requests.get(url, auth=(api_token, "api_token"), timeout=10)

        # Check for rate limiting (402)
        if response.status_code == 402:
            _rate_limited = True
            log_api_request("/me/projects", "GET", status_code=402, rate_limited=True, cached=True)

            # Return cached data even if stale
            if cache_file.exists():
                with open(cache_file, 'r') as f:
                    return json.load(f)
            else:
                return {}

        response.raise_for_status()
        _rate_limited = False
        log_api_request("/me/projects", "GET", status_code=response.status_code)

        # Create a mapping of project_id -> project info
        projects = {}
        for project in response.json():
            projects[str(project["id"])] = {
                "name": project["name"],
                "rate": project.get("rate"),
                "billable": project["billable"],
                "client_name": project.get("client_name")
            }

        # Cache it
        with open(cache_file, 'w') as f:
            json.dump(projects, f)

        return projects

    except requests.exceptions.RequestException as e:
        log_api_request("/me/projects", "GET", error=str(e))
        # Return stale cache on error
        if cache_file.exists():
            log_api_request("/me/projects", "GET", cached=True)
            with open(cache_file, 'r') as f:
                return json.load(f)
        raise


def create_time_entry(start, duration_seconds, description, project_id=None, billable=True, tags=None):
    """
    Create a new time entry in Toggl.

    Args:
        start: timezone-aware datetime for the entry start
        duration_seconds: positive int for a completed entry's duration
        description: entry description/label
        project_id: optional Toggl project id
        billable: whether the entry is billable
        tags: optional list of tag names

    Returns the created entry dict on success.
    """
    global _rate_limited
    workspace_id = _get_workspace_id()
    if workspace_id is None:
        raise ValueError("TOGGL_WORKSPACE_ID not found. Add it in Settings > Integrations.")
    api_token = _get_api_token()

    if start.tzinfo is None:
        raise ValueError("start datetime must be timezone-aware")

    start_utc = start.astimezone(timezone.utc)
    payload = {
        "created_with": "freelance-tracker",
        "description": description,
        "workspace_id": int(workspace_id),
        "start": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration": int(duration_seconds),
        "billable": billable,
    }
    if project_id is not None:
        payload["project_id"] = int(project_id)
    if tags:
        payload["tags"] = list(tags)

    url = f"{BASE_URL}/workspaces/{workspace_id}/time_entries"
    endpoint = f"/workspaces/{workspace_id}/time_entries"

    try:
        response = requests.post(
            url,
            auth=(api_token, "api_token"),
            json=payload,
            timeout=10,
        )

        if response.status_code == 402:
            _rate_limited = True
            log_api_request(endpoint, "POST", status_code=402, rate_limited=True)
            raise RuntimeError("Toggl API is rate limited (402); time entry not created.")

        response.raise_for_status()
        _rate_limited = False
        log_api_request(endpoint, "POST", status_code=response.status_code)
        return response.json()

    except requests.exceptions.RequestException as e:
        log_api_request(endpoint, "POST", error=str(e))
        raise


def update_time_entry(entry_id, **fields):
    """
    Update an existing time entry. Pass any subset of:
        description, project_id, billable, tags,
        start (tz-aware datetime), duration_seconds (int),
        stop (tz-aware datetime).

    Returns the updated entry dict on success.
    """
    global _rate_limited
    workspace_id = _get_workspace_id()
    if workspace_id is None:
        raise ValueError("TOGGL_WORKSPACE_ID not found. Add it in Settings > Integrations.")
    api_token = _get_api_token()

    payload = {}
    for key in ("description", "billable", "tags"):
        if key in fields:
            payload[key] = fields[key]
    if "project_id" in fields and fields["project_id"] is not None:
        payload["project_id"] = int(fields["project_id"])
    if "duration_seconds" in fields:
        payload["duration"] = int(fields["duration_seconds"])
    if "start" in fields:
        start = fields["start"]
        if start.tzinfo is None:
            raise ValueError("start datetime must be timezone-aware")
        payload["start"] = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if "stop" in fields:
        stop = fields["stop"]
        if stop.tzinfo is None:
            raise ValueError("stop datetime must be timezone-aware")
        payload["stop"] = stop.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if not payload:
        raise ValueError("update_time_entry requires at least one field to update")

    url = f"{BASE_URL}/workspaces/{workspace_id}/time_entries/{entry_id}"
    endpoint = f"/workspaces/{workspace_id}/time_entries/{entry_id}"

    try:
        response = requests.put(
            url,
            auth=(api_token, "api_token"),
            json=payload,
            timeout=10,
        )

        if response.status_code == 402:
            _rate_limited = True
            log_api_request(endpoint, "PUT", status_code=402, rate_limited=True)
            raise RuntimeError("Toggl API is rate limited (402); time entry not updated.")

        response.raise_for_status()
        _rate_limited = False
        log_api_request(endpoint, "PUT", status_code=response.status_code)
        return response.json()

    except requests.exceptions.RequestException as e:
        log_api_request(endpoint, "PUT", error=str(e))
        raise


def delete_time_entry(entry_id):
    """
    Delete a single time entry in Toggl.

    Returns True on success. A 404 is treated as success: the entry is gone,
    which is what the caller asked for.
    """
    global _rate_limited
    workspace_id = _get_workspace_id()
    if workspace_id is None:
        raise ValueError("TOGGL_WORKSPACE_ID not found. Add it in Settings > Integrations.")
    api_token = _get_api_token()

    url = f"{BASE_URL}/workspaces/{workspace_id}/time_entries/{entry_id}"
    endpoint = f"/workspaces/{workspace_id}/time_entries/{entry_id}"

    try:
        response = requests.delete(url, auth=(api_token, "api_token"), timeout=10)

        if response.status_code == 402:
            _rate_limited = True
            log_api_request(endpoint, "DELETE", status_code=402, rate_limited=True)
            raise RuntimeError("Toggl API is rate limited (402); time entry not deleted.")

        if response.status_code != 404:
            response.raise_for_status()
        _rate_limited = False
        log_api_request(endpoint, "DELETE", status_code=response.status_code)
        return True

    except requests.exceptions.RequestException as e:
        log_api_request(endpoint, "DELETE", error=str(e))
        raise


# --- keeping the shared cache coherent after a write ----------------------
#
# A write invalidates what the day shard says, but deleting the shard would
# make the next cache-only read (the MCP server) raise CacheMissError until
# the user opens the dashboard. Toggl hands back the authoritative entry on
# create/update, so patch the shard in place instead: coherent cache, zero
# extra API calls. Shards that do not exist are left alone — writing one
# would misrepresent a never-fetched day as fully cached.


def entry_local_day(entry):
    """The local calendar day a raw Toggl entry starts on, or None."""
    start = (entry or {}).get("start")
    if not start:
        return None
    try:
        return datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone().date()
    except (AttributeError, ValueError):
        return None


def is_billable_entry(entry):
    """Whether a raw Toggl entry is billable time.

    Non-billable entries (Toggl's per-entry billable flag set to false) never
    count toward targets, caps, carryover, earnings, the projection, invoices
    or Gusto; they are only shown alongside the billable hours. Only an
    explicit false excludes an entry, so data without the field still counts.

    The flag is only meaningful where the user can set it. On Toggl plans
    without billable rates (the free plan) every entry comes back
    billable:false, so it is ignored there; see `_billable_policy`.
    """
    entry = entry or {}
    if entry.get("billable", True) is not False:
        return True
    assume_all, flag_ignored_workspaces = _billable_policy()
    if assume_all:
        return True
    workspace_id = entry.get("workspace_id", entry.get("wid"))
    return workspace_id is not None and str(workspace_id) in flag_ignored_workspaces


# --- Whether Toggl's billable flag means anything ---------------------------
#
# Toggl's free plan has no billable rates, so every entry it returns is
# billable:false and a free-plan user would see all their time as
# non-billable. Per workspace, in order:
#   1. The "Assume all hours are billable" setting overrides everything.
#   2. Toggl's plan: GET /me/features lists a `billable_rates` feature per
#      workspace. Disabled -> the flag is ignored; enabled -> it is respected.
#      One call for all workspaces, cached like projects (24h by default).
#   3. Plan unknown (call failed, never cached, cache-only process): if the
#      cached entries of the last BILLABLE_LOOKBACK_DAYS hold no billable:true
#      entry for that workspace, the flag is treated as never set.

BILLABLE_FEATURE_NAME = "billable_rates"
BILLABLE_LOOKBACK_DAYS = 90
_BILLABLE_POLICY_TTL_SECONDS = 5
_billable_policy_memo = {"at": 0.0, "value": None}


def reset_billable_policy():
    """Forget the memoised policy (after settings or plan info change)."""
    _billable_policy_memo["at"] = 0.0
    _billable_policy_memo["value"] = None


def _billable_policy():
    """(assume_all, workspace ids whose billable flag is ignored), memoised briefly.

    `is_billable_entry` runs once per entry, so the inputs (preferences, the
    plan cache, the lookback scan) are read at most every few seconds.
    """
    now = datetime.now().timestamp()
    memo = _billable_policy_memo
    if memo["value"] is not None and now - memo["at"] < _BILLABLE_POLICY_TTL_SECONDS:
        return memo["value"]
    try:
        assume_all = bool(load_preferences().get("assume_all_billable", False))
    except Exception:
        assume_all = False
    ignored = set()
    if not assume_all:
        support = get_workspace_billable_support()
        ignored = {ws for ws, supported in support.items() if supported is False}
        ignored |= {ws for ws in _workspaces_without_billable_entries()
                    if ws not in support}
    memo["value"] = (assume_all, frozenset(ignored))
    memo["at"] = now
    return memo["value"]


def _parse_billable_support(payload):
    """{workspace id: bool} from a GET /me/features payload.

    Workspaces whose feature list has no `billable_rates` entry are left out
    (unknown), so the data fallback decides for them.
    """
    support = {}
    if not isinstance(payload, list):
        return support
    for item in payload:
        if not isinstance(item, dict) or item.get("workspace_id") is None:
            continue
        for feature in item.get("features") or []:
            if isinstance(feature, dict) and feature.get("name") == BILLABLE_FEATURE_NAME:
                support[str(item["workspace_id"])] = bool(feature.get("enabled"))
                break
    return support


def _read_billable_support_cache(cache_file):
    try:
        with open(cache_file, "r") as f:
            data = json.load(f)
        return {str(k): bool(v) for k, v in (data.get("workspaces") or {}).items()}
    except (OSError, ValueError, AttributeError):
        return None


def get_workspace_billable_support():
    """{workspace id: whether its Toggl plan has billable rates}, cached.

    1 Toggl call (GET /me/features) per `cache_ttl_projects`, shared with the
    projects refresh cadence; 0 in cache-only mode. Never raises: on any
    failure it returns the stale cache, or {} (unknown) when there is none.
    """
    cache_file = CACHE_DIR / "workspace_features.json"
    cached = _read_billable_support_cache(cache_file) if cache_file.exists() else None
    if cached is not None:
        try:
            ttl = load_preferences().get("cache_ttl_projects", 86400)
        except Exception:
            ttl = 86400
        age = datetime.now().timestamp() - cache_file.stat().st_mtime
        if age < ttl or _cache_only() or is_currently_rate_limited():
            return cached
    if _cache_only():
        return {}
    try:
        support = _fetch_workspace_billable_support()
    except Exception as e:
        log_api_request("/me/features", "GET", error=str(e))
        return cached or {}
    if support is None:
        return cached or {}
    try:
        with open(cache_file, "w") as f:
            json.dump({"workspaces": support}, f)
    except OSError:
        pass
    return support


def _fetch_workspace_billable_support():
    """One GET /me/features call -> {workspace id: bool}, or None on a non-200."""
    url = f"{BASE_URL}/me/features"
    response = requests.get(url, auth=(_get_api_token(), "api_token"), timeout=10)
    if response.status_code != 200:
        log_api_request("/me/features", "GET", status_code=response.status_code,
                        rate_limited=response.status_code in (402, 429))
        return None
    log_api_request("/me/features", "GET", status_code=response.status_code)
    return _parse_billable_support(response.json())


def _workspaces_without_billable_entries(today=None):
    """Workspace ids seen in the cached entries of the lookback window that
    have no billable:true entry there. Reads day shards only (0 API calls)."""
    if today is None:
        today = datetime.now().astimezone().date()
    seen = set()
    with_billable = set()
    for offset in range(BILLABLE_LOOKBACK_DAYS):
        day = today - timedelta(days=offset)
        path = ENTRY_CACHE_DIR / f"{day.isoformat()}.json"
        if not path.exists():
            continue
        payload = _load_entry_day_payload(day)
        for e in (payload or {}).get("entries", []) or []:
            ws = e.get("workspace_id", e.get("wid"))
            if ws is None:
                continue
            ws = str(ws)
            seen.add(ws)
            if e.get("billable", True) is not False:
                with_billable.add(ws)
    return seen - with_billable


def _rewrite_shard(day, mutate):
    """Apply `mutate(entries)` to an existing day shard. No-op if absent."""
    if day is None:
        return False
    payload = _load_entry_day_payload(day)
    if payload is None:
        return False
    entries = list(payload.get("entries", []))
    mutate(entries)
    _store_entry_day_payload(day, entries)
    return True


def upsert_cached_entry(entry, previous_day=None):
    """Insert or replace a raw Toggl entry in its day shard.

    `previous_day` is the day the entry used to sit on, when an update moved
    it; the stale copy is dropped from that shard.
    """
    day = entry_local_day(entry)
    entry_id = (entry or {}).get("id")
    if previous_day is not None and previous_day != day:
        remove_cached_entry(entry_id, previous_day)

    def mutate(entries):
        for index, existing in enumerate(entries):
            if existing.get("id") == entry_id:
                entries[index] = entry
                return
        entries.append(entry)

    return _rewrite_shard(day, mutate)


def remove_cached_entry(entry_id, day):
    """Drop an entry from its day shard after a delete."""
    def mutate(entries):
        entries[:] = [e for e in entries if e.get("id") != entry_id]

    return _rewrite_shard(day, mutate)


def find_cached_entry(entry_id, start_date, end_date):
    """Locate a cached entry by id within a date range.

    Returns (entry, day) or (None, None). Reads only what is already cached,
    so it is safe under CACHE_ONLY.
    """
    for day in _list_days_in_range(start_date, end_date):
        payload = _load_entry_day_payload(day)
        if payload is None:
            continue
        for entry in payload.get("entries", []):
            if str(entry.get("id")) == str(entry_id):
                return entry, day
    return None, None


def get_cached_entries(cache_key, start_date, end_date):
    """Get cached time entries if they exist and are valid."""
    cache_file = CACHE_DIR / f"{cache_key}.json"

    if cache_file.exists():
        with open(cache_file, 'r') as f:
            cached_data = json.load(f)
            # Verify the cache covers the requested date range
            if (cached_data.get("start_date") == start_date.isoformat() and
                cached_data.get("end_date") == end_date.isoformat()):
                return cached_data.get("entries", [])

    return None


def cache_entries(cache_key, entries, start_date, end_date):
    """Cache time entries."""
    cache_file = CACHE_DIR / f"{cache_key}.json"

    with open(cache_file, 'w') as f:
        json.dump({
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "entries": entries
        }, f)


def get_entries_with_cache(period):
    """Fetch entries for the given dashboard period via the shared entry cache."""
    today = datetime.now().astimezone().date()

    if period == "daily":
        start_date = datetime.combine(today, datetime.min.time()).astimezone()
        end_date = datetime.combine(today, datetime.max.time()).astimezone()
    elif period == "weekly":
        start_of_week = today - timedelta(days=today.weekday())
        start_date = datetime.combine(start_of_week, datetime.min.time()).astimezone()
        end_date = datetime.combine(today, datetime.max.time()).astimezone()
    elif period == "monthly":
        start_of_month = today.replace(day=1)
        start_date = datetime.combine(start_of_month, datetime.min.time()).astimezone()
        end_date = datetime.combine(today, datetime.max.time()).astimezone()
    else:
        raise ValueError(f"Unsupported period: {period}")

    return get_entries_for_range(start_date, end_date)


def get_entries_since_date(start_date):
    """Get time entries from start_date to today (inclusive) via the shared cache."""
    today = datetime.now().date()
    start_dt = datetime.combine(start_date, datetime.min.time()).astimezone()
    end_dt = datetime.combine(today, datetime.max.time()).astimezone()
    return get_entries_for_range(start_dt, end_dt)


def get_lbd_billing_cycle_bounds(last_billed_date):
    """Return the pacing/projection window for an LBD capped project.

    The month containing ``last_billed_date`` is treated as already billed.
    Unbilled hours accrue from the next day through the end of the following month.
    """
    if isinstance(last_billed_date, str):
        last_billed_date = datetime.strptime(last_billed_date, '%Y-%m-%d').date()

    cycle_start = last_billed_date + timedelta(days=1)
    target_year = last_billed_date.year
    target_month = last_billed_date.month + 1
    if target_month > 12:
        target_month = 1
        target_year += 1
    cycle_end = datetime(
        target_year,
        target_month,
        calendar.monthrange(target_year, target_month)[1],
    ).date()
    return cycle_start, cycle_end


def get_lbd_cycle_progress(last_billed_date, today=None):
    """Return elapsed percentage for the LBD pacing window as a 0-100 float."""
    if today is None:
        today = datetime.now().date()
    cycle_start, cycle_end = get_lbd_billing_cycle_bounds(last_billed_date)
    if today < cycle_start:
        return 0.0
    if today >= cycle_end:
        return 100.0

    total_days = (cycle_end - cycle_start).days + 1
    elapsed_days = (today - cycle_start).days + 1
    return (elapsed_days / max(total_days, 1)) * 100


def get_lbd_remaining_business_days(last_billed_date, today=None):
    """Return remaining business days after today in the active LBD pacing window."""
    if today is None:
        today = datetime.now().date()
    _cycle_start, cycle_end = get_lbd_billing_cycle_bounds(last_billed_date)
    if today >= cycle_end:
        return 0

    return sum(
        1
        for offset in range(1, (cycle_end - today).days + 1)
        if (today + timedelta(days=offset)).weekday() < 5
    )


def _calculate_cap_fill_date(hours_by_day, cap_hours):
    """
    Walk through actual time entries chronologically and find the last date
    where cumulative hours are at or just under the cap.
    Returns a date string (YYYY-MM-DD) or None if under cap (all days fit).
    Only meaningful when total hours exceed the cap.
    """
    if not hours_by_day or cap_hours <= 0:
        return None
    total = sum(hours_by_day.values())
    if total <= cap_hours:
        return None  # all hours fit within cap, no cutoff needed

    # Walk through days in chronological order
    cumulative = 0.0
    last_date_under_cap = None
    for day in sorted(hours_by_day.keys()):
        if cumulative + hours_by_day[day] > cap_hours:
            # This day would push us over — the previous day is the cutoff
            return (last_date_under_cap or day).isoformat()
        cumulative += hours_by_day[day]
        last_date_under_cap = day
        if cumulative == cap_hours:
            return day.isoformat()

    return None


def _calculate_cap_reached(spans, cap_hours):
    """When the cap was reached, to the minute, from (start datetime, hours) spans.

    Returns {"at": ISO local datetime, "over_hours": hours past the cap} once
    the billable hours reach `cap_hours`, else None. Unlike the cap fill date
    (whole days, used for export ranges) this lands inside the entry that
    crosses the cap, so a cap crossed this afternoon says this afternoon.
    """
    if not spans or cap_hours <= 0:
        return None
    total = sum(hours for _, hours in spans)
    if total + 1e-9 < cap_hours:
        return None
    used = 0.0
    for start, hours in sorted(spans, key=lambda span: span[0]):
        if used + hours + 1e-9 >= cap_hours:
            at = start + timedelta(hours=cap_hours - used)
            return {"at": at.astimezone().isoformat(timespec="minutes"),
                    "over_hours": round(total - cap_hours, 2)}
        used += hours
    return None


def _entry_spans(entries):
    """(local start, hours) for finished entries."""
    spans = []
    for e in entries:
        if e.get('duration', 0) > 0 and e.get('start'):
            start = datetime.fromisoformat(e['start'].replace('Z', '+00:00')).astimezone()
            spans.append((start, e['duration'] / 3600))
    return spans


def compute_lbd_cap_fill_date(project_name, last_billed_date, cap_hours, projects_map):
    """Compute the cap fill date for an hourly_with_cap project in last_billed_date mode.

    Returns an ISO date string for the last day on which cumulative unbilled hours
    stay at or under cap_hours, or None if total unbilled hours are within the cap.
    Uses the same cached range fetch as the dashboard's unbilled calculation, so no
    additional API calls in a normal refresh cycle.
    """
    if not last_billed_date or cap_hours <= 0:
        return None
    hours_by_day = _lbd_hours_by_day(project_name, last_billed_date, projects_map)
    return _calculate_cap_fill_date(hours_by_day, cap_hours)


def clip_entries(entries, not_before=None, not_after=None):
    """Entries cut down to the time between two moments (either may be None).

    An entry that straddles a bound is returned as a copy holding only the
    part inside, so a billing cutoff in the middle of an entry splits its
    hours between two periods. Entries wholly outside are dropped. Toggl and
    the cache are never changed.
    """
    kept = []
    for e in entries:
        duration = e.get('duration', 0) or 0
        if duration <= 0 or not e.get('start'):
            continue
        start = datetime.fromisoformat(e['start'].replace('Z', '+00:00'))
        stop = start + timedelta(seconds=duration)
        new_start = max(start, not_before) if not_before else start
        new_stop = min(stop, not_after) if not_after else stop
        if new_stop <= new_start:
            continue
        if new_start == start and new_stop == stop:
            kept.append(e)
            continue
        clipped = dict(e)
        clipped['start'] = new_start.astimezone(start.tzinfo).isoformat()
        clipped['stop'] = new_stop.astimezone(start.tzinfo).isoformat()
        clipped['duration'] = int(round((new_stop - new_start).total_seconds()))
        clipped['clipped'] = True
        kept.append(clipped)
    return kept


def get_billing_cutoff(project_name, last_billed_date):
    """Where a project's unbilled time starts, as an aware datetime.

    The billing log's timestamp while it mirrors `last_billed_date` (so a
    cutoff can fall inside a day), else local midnight after that date.
    """
    import billing_log

    if isinstance(last_billed_date, datetime):
        last_billed_date = last_billed_date.date()
    return billing_log.cutoff_for(project_name, last_billed_date)


def get_unbilled_start_day(project_name, last_billed_date):
    """The first local day that can hold unbilled time: the cutoff's own day
    when it falls inside a day, else the day after `last_billed_date`."""
    cutoff = get_billing_cutoff(project_name, last_billed_date)
    if cutoff is None:
        return last_billed_date + timedelta(days=1)
    return cutoff.astimezone().date()


def _lbd_all_entries(project_name, last_billed_date, projects_map):
    """Finished entries on a project since its billing cutoff, billable or not.

    An entry that straddles the cutoff counts only its part after it."""
    cutoff = get_billing_cutoff(project_name, last_billed_date)
    start_day = cutoff.astimezone().date() if cutoff else last_billed_date + timedelta(days=1)
    entries = [e for e in get_entries_since_date(start_day)
               if (projects_map.get(str(e.get('project_id')), {}).get('name') == project_name
                   and e.get('duration', 0) > 0)]
    return clip_entries(entries, not_before=cutoff) if cutoff else entries


def _lbd_entries(project_name, last_billed_date, projects_map):
    """Finished billable entries on a project since its last billed date."""
    return [e for e in _lbd_all_entries(project_name, last_billed_date, projects_map)
            if is_billable_entry(e)]


def _lbd_hours_by_day(project_name, last_billed_date, projects_map, entries=None):
    """Billable hours per day logged on a project since its last billed date."""
    hours_by_day = defaultdict(float)
    if entries is None:
        entries = _lbd_entries(project_name, last_billed_date, projects_map)
    for e in entries:
        entry_date = datetime.fromisoformat(e['start'].replace('Z', '+00:00')).date()
        hours_by_day[entry_date] += e['duration'] / 3600
    return hours_by_day


def _get_monthly_project_hours(project_id, projects_map, entries_cache=None):
    """Get billable hours for a project in the current month (from cache, no API calls)."""
    monthly_entries = get_entries_with_cache("monthly")
    total = 0.0
    for e in monthly_entries:
        if (str(e.get("project_id")) == str(project_id) and e.get("duration", 0) > 0
                and is_billable_entry(e)):
            total += e["duration"] / 3600
    return total


def get_effective_project_rate(project_info, retainer_hourly_rates, projects_config=None):
    """
    Resolve the effective rate source for a project.

    Priority:
    1) projects_config: hourly_with_cap → (hourly_rate, "hourly_with_cap")  [cap must apply]
    2) projects_config: fixed_monthly required/soft → (monthly/target, "fixed_monthly")
    3) projects_config: fixed_monthly none → (None, "fixed_monthly_flat")
    4) Toggl billable + Toggl project rate → (rate, "toggl")  [also used for billing_type "hourly"]
    5) Legacy retainer_hourly_rates → (rate, "retainer")
    6) No rate → (None, None)

    Note: projects_config takes priority over Toggl for non-hourly billing types so that
    hourly_with_cap cap logic and fixed_monthly flat amounts are always applied correctly,
    regardless of whether the Toggl project also has a billable rate configured.
    """
    if projects_config is None:
        projects_config = {}

    project_name = project_info.get("name")
    if not project_name:
        return None, None

    proj_def = projects_config.get(project_name)
    if proj_def:
        billing_type = proj_def.get('billing_type')
        if billing_type == 'hourly_with_cap':
            hourly_rate = proj_def.get('hourly_rate')
            if hourly_rate and hourly_rate > 0:
                return hourly_rate, "hourly_with_cap"
        elif billing_type == 'fixed_monthly':
            monthly_amount = proj_def.get('monthly_amount', 0)
            hour_tracking = proj_def.get('hour_tracking', 'none')
            if hour_tracking in ('required', 'soft'):
                target_hours = proj_def.get('target_hours', 0)
                if target_hours > 0:
                    return monthly_amount / target_hours, "fixed_monthly"
            else:
                return None, "fixed_monthly_flat"
        # billing_type == 'hourly': fall through to Toggl rate below

    toggl_rate = project_info.get("rate")
    toggl_billable = project_info.get("billable")
    if toggl_billable and toggl_rate:
        return toggl_rate, "toggl"

    retainer_rate = retainer_hourly_rates.get(project_name)
    if isinstance(retainer_rate, (int, float)) and retainer_rate > 0:
        return retainer_rate, "retainer"

    return None, None


def get_month_rev_share(prefs, today):
    """This month's manually entered rev share (0 when none is set)."""
    return (prefs.get('monthly_rev_share', {}) or {}).get(today.strftime('%Y-%m'), 0) or 0


def calculate_period_earnings(period):
    """Calculate earnings for a given period and return in menu bar format.

    The monthly total includes this month's rev share as a flat amount, the
    same way fixed retainers count their full fee.
    """
    entries = get_entries_with_cache(period)
    projects_map = get_projects()
    prefs = load_preferences()
    retainer_hourly_rates = prefs.get('retainer_hourly_rates', {})
    projects_config = prefs.get('projects', {})

    now = datetime.now()
    today = now.date()
    biz_days_this_month = calculate_business_days(today.year, today.month)
    prev_month_str, _ = get_previous_month_str()

    # For hourly_with_cap projects with last_billed_date, pre-compute unbilled hours
    # (only relevant for monthly view — daily/weekly show regular period hours)
    lbd_results = {}  # proj_name -> {hours, earnings}
    if period == "monthly":
        for proj_name, defn in projects_config.items():
            if defn.get('billing_type') == 'hourly_with_cap' and defn.get('last_billed_date'):
                try:
                    last_billed = datetime.strptime(defn['last_billed_date'], '%Y-%m-%d').date()
                except ValueError:
                    continue
                lbd_all = _lbd_all_entries(proj_name, last_billed, projects_map)
                lbd_entries = [e for e in lbd_all if is_billable_entry(e)]
                hours_by_day = _lbd_hours_by_day(proj_name, last_billed, projects_map, lbd_entries)
                unbilled_h = sum(hours_by_day.values())
                # Non-billable time over the same window as the billable hours,
                # not the calendar month: the cycle can start before the 1st.
                lbd_non_billable_h = sum(
                    e['duration'] / 3600 for e in lbd_all if not is_billable_entry(e))
                worked_days_count = len(hours_by_day)
                cap_hours = defn.get('cap_hours', 0)
                hourly_rate = defn.get('hourly_rate', 0)
                lbd_results[proj_name] = {
                    'hours': unbilled_h,
                    'non_billable_hours': lbd_non_billable_h,
                    'earnings': min(unbilled_h, cap_hours) * hourly_rate,
                    'rate': hourly_rate,
                    'cap_fill_date': _calculate_cap_fill_date(hours_by_day, cap_hours),
                    'cap_reached': _calculate_cap_reached(_entry_spans(lbd_entries), cap_hours),
                }

    # Group entries by project. "duration"/"entries" hold billable time only,
    # which is all that counts; non-billable time is tallied for display.
    project_data = defaultdict(
        lambda: {"duration": 0, "non_billable_duration": 0, "entries": [], "all_entries": []}
    )

    for entry in entries:
        if entry.get("duration", 0) <= 0:
            continue
        project_id = str(entry.get("project_id"))
        if project_id and project_id != "None":
            data = project_data[project_id]
            data["all_entries"].append(entry)
            if is_billable_entry(entry):
                data["duration"] += entry["duration"]
                data["entries"].append(entry)
            else:
                data["non_billable_duration"] += entry["duration"]

    # Calculate earnings
    total_earnings = 0
    fixed_earnings = 0
    total_hours = 0
    total_non_billable_hours = 0
    billable_projects_list = []
    all_projects_list = []

    for project_id, data in project_data.items():
        project_info = projects_map.get(project_id, {})
        project_name = project_info.get("name", "Unknown Project")
        hours = data["duration"] / 3600
        non_billable_hours = data["non_billable_duration"] / 3600
        total_hours += hours
        total_non_billable_hours += non_billable_hours

        effective_rate, rate_source = get_effective_project_rate(
            project_info, retainer_hourly_rates, projects_config
        )
        has_earnings = effective_rate is not None or rate_source == "fixed_monthly_flat"

        # "hours" is billable hours: what earnings, targets and pacing use.
        project_entry = {
            "name": project_name,
            "hours": hours,
            "non_billable_hours": non_billable_hours,
            "total_hours": hours + non_billable_hours,
            "billable": has_earnings
        }

        if period == "daily":
            time_blocks = []
            for e in data["all_entries"]:
                if e.get("duration", 0) <= 0 or not e.get("start"):
                    continue
                try:
                    start_dt = datetime.fromisoformat(e["start"].replace("Z", "+00:00")).astimezone()
                except ValueError:
                    continue
                stop_dt = start_dt + timedelta(seconds=e["duration"])
                time_blocks.append({
                    "start": start_dt,
                    "stop": stop_dt,
                    "duration": e["duration"],
                    "description": e.get("description") or "",
                    "billable": is_billable_entry(e),
                })
            time_blocks.sort(key=lambda b: b["start"])
            project_entry["time_blocks"] = time_blocks

        all_projects_list.append(project_entry)

        if has_earnings:
            proj_def = projects_config.get(project_name, {})

            if rate_source == "fixed_monthly_flat":
                monthly_amount = proj_def.get('monthly_amount', 0)
                if period == 'monthly':
                    earnings = monthly_amount
                else:
                    days_active = len(set(
                        datetime.fromisoformat(e['start'].replace('Z', '+00:00')).date()
                        for e in data['entries'] if e.get('start')
                    ))
                    earnings = (monthly_amount / biz_days_this_month * days_active
                                if biz_days_this_month > 0 else 0)
                fixed_earnings += earnings

            elif rate_source == "fixed_monthly":
                hour_tracking = proj_def.get('hour_tracking', 'none')
                if hour_tracking in ('soft', 'required'):
                    target_hours = proj_def.get('target_hours', 0)
                    monthly_amount = proj_def.get('monthly_amount', 0)
                    if period == 'monthly' and hour_tracking == 'required':
                        # The fee is fixed; hours over/under target roll into
                        # carryover, never into dollars.
                        earnings = monthly_amount
                    elif period == 'monthly':
                        # Cap at the fixed monthly amount
                        earnings = min(hours * effective_rate, monthly_amount)
                    else:
                        # Daily/weekly: $0 once monthly target is reached
                        monthly_project_hours = _get_monthly_project_hours(
                            project_id, projects_map, entries_cache=None
                        )
                        remaining = max(0, target_hours - (monthly_project_hours - hours))
                        earnings = min(hours, remaining) * effective_rate
                else:
                    earnings = hours * effective_rate
                fixed_earnings += earnings

            elif rate_source == "hourly_with_cap" and period == "monthly":
                if project_name in lbd_results:
                    # last_billed_date mode: use unbilled hours since that date
                    hours = lbd_results[project_name]['hours']
                    project_entry["hours"] = hours
                    project_entry["non_billable_hours"] = lbd_results[project_name]['non_billable_hours']
                    project_entry["total_hours"] = hours + project_entry["non_billable_hours"]
                    earnings = lbd_results[project_name]['earnings']
                    project_entry["cap_fill_date"] = lbd_results[project_name].get('cap_fill_date')
                    project_entry["cap_reached"] = lbd_results[project_name].get('cap_reached')
                else:
                    prev_carryover = get_balance(project_name, prev_month_str)
                    # Positive carryover = over-delivered last month → reduces this month's cap
                    effective_cap = max(0, proj_def.get('cap_hours', 0) - max(0, prev_carryover))
                    earnings = min(hours, effective_cap) * effective_rate
                    # Calculate cap fill date for calendar-month mode
                    cal_hours_by_day = defaultdict(float)
                    for e in data['entries']:
                        if e.get('duration', 0) > 0 and e.get('start'):
                            ed = datetime.fromisoformat(e['start'].replace('Z', '+00:00')).date()
                            cal_hours_by_day[ed] += e['duration'] / 3600
                    project_entry["cap_fill_date"] = _calculate_cap_fill_date(cal_hours_by_day, effective_cap)
                    project_entry["cap_reached"] = _calculate_cap_reached(
                        _entry_spans(data['entries']), effective_cap)

            else:
                earnings = hours * effective_rate

            total_earnings += earnings
            project_entry["earnings"] = earnings
            project_entry["rate"] = effective_rate
            project_entry["rate_source"] = rate_source
            billable_projects_list.append(project_entry)

    # Add lbd projects that had no entries in the current period (all work was before period start)
    if period == "monthly":
        processed_names = {p['name'] for p in all_projects_list}
        for proj_name, lbd in lbd_results.items():
            if proj_name not in processed_names and (lbd['hours'] > 0 or lbd['non_billable_hours'] > 0):
                entry = {
                    'name': proj_name,
                    'hours': lbd['hours'],
                    'non_billable_hours': lbd['non_billable_hours'],
                    'total_hours': lbd['hours'] + lbd['non_billable_hours'],
                    'earnings': lbd['earnings'],
                    'cap_fill_date': lbd.get('cap_fill_date'),
                    'cap_reached': lbd.get('cap_reached'),
                    'billable': True,
                    'rate': lbd['rate'],
                    'rate_source': 'hourly_with_cap',
                }
                billable_projects_list.append(entry)
                all_projects_list.append(entry)
                total_earnings += lbd['earnings']

    # Rev share is income for the month, not tied to any entry: it counts in
    # full in the monthly total, like a fixed retainer's fee.
    rev_share = get_month_rev_share(prefs, today) if period == "monthly" else 0
    total_earnings += rev_share

    billable_projects_list.sort(key=lambda x: x["earnings"], reverse=True)
    all_projects_list.sort(key=lambda x: x["hours"], reverse=True)

    return {
        "total": total_earnings,
        "fixed_earnings": fixed_earnings,
        "rev_share": rev_share,
        "hours": total_hours,
        "non_billable_hours": total_non_billable_hours,
        "total_hours": total_hours + total_non_billable_hours,
        "projects": billable_projects_list,
        "all_projects": all_projects_list
    }


def force_refresh_entries():
    """
    Force refresh the shared entry shards used by the current dashboard periods.
    Used for manual "Refresh Now" button.
    Invalidates the visible dashboard ranges plus active billing-cycle ranges so
    edits in Toggl are reflected consistently across dashboard, export, and invoice.
    """
    ranges = _get_manual_refresh_ranges()
    days = []
    for start_date, end_date in merge_ranges(ranges):
        days.extend(_list_days_in_range(start_date, end_date))
    invalidate_entry_days(days)

    # Legacy cleanup for old feature-specific cache namespaces.
    for cache_file in _get_manual_refresh_cache_files():
        cache_file.unlink(missing_ok=True)


def _get_manual_refresh_ranges(today=None):
    """Return the date ranges manual refresh should invalidate."""
    if today is None:
        today = datetime.now().astimezone().date()

    yesterday = today - timedelta(days=1)
    ranges = [(
        datetime.combine(today, datetime.min.time()).astimezone(),
        datetime.combine(today, datetime.max.time()).astimezone(),
    )]

    start_of_week = today - timedelta(days=today.weekday())
    if start_of_week < today:
        ranges.append((
            datetime.combine(start_of_week, datetime.min.time()).astimezone(),
            datetime.combine(yesterday, datetime.max.time()).astimezone(),
        ))

    start_of_month = today.replace(day=1)
    if start_of_month < today:
        ranges.append((
            datetime.combine(start_of_month, datetime.min.time()).astimezone(),
            datetime.combine(yesterday, datetime.max.time()).astimezone(),
        ))

    projects_config = load_preferences().get('projects', {})
    for project_name, defn in projects_config.items():
        if defn.get('billing_type') != 'hourly_with_cap':
            continue
        last_billed_date = defn.get('last_billed_date')
        if last_billed_date:
            try:
                start_date = get_unbilled_start_day(
                    project_name, datetime.strptime(last_billed_date, '%Y-%m-%d').date())
            except ValueError:
                continue
            ranges.append((
                datetime.combine(start_date, datetime.min.time()).astimezone(),
                datetime.combine(today, datetime.max.time()).astimezone(),
            ))

    prev_month_str, _ = get_previous_month_str(today)
    prev_record_month = prev_month_str
    year, month = map(int, prev_record_month.split('-'))
    prev_month_start = datetime(year, month, 1).date()
    prev_month_end = datetime(year, month, calendar.monthrange(year, month)[1]).date()

    for project_name, defn in projects_config.items():
        needs_carryover = (
            (defn.get('billing_type') == 'fixed_monthly' and defn.get('hour_tracking') == 'required')
            or defn.get('billing_type') == 'hourly_with_cap'
        )
        if not needs_carryover:
            continue
        record = get_balance_record(project_name, prev_record_month)
        if record and record.get("source") == "manual":
            continue
        ranges.append((
            datetime.combine(prev_month_start, datetime.min.time()).astimezone(),
            datetime.combine(prev_month_end, datetime.max.time()).astimezone(),
        ))
        break

    return merge_ranges(ranges)


def _get_manual_refresh_cache_files(today=None):
    """Return legacy cache files that manual refresh should invalidate during migration."""
    if today is None:
        today = datetime.now().astimezone().date()

    yesterday = today - timedelta(days=1)
    cache_files = [CACHE_DIR / f"daily_{today.isoformat()}.json"]

    start_of_week = today - timedelta(days=today.weekday())
    if start_of_week < today:
        cache_files.append(
            CACHE_DIR / f"weekly_{start_of_week.isoformat()}_to_{yesterday.isoformat()}.json"
        )

    start_of_month = today.replace(day=1)
    if start_of_month < today:
        cache_files.append(
            CACHE_DIR / f"monthly_{start_of_month.isoformat()}_to_{yesterday.isoformat()}.json"
        )

    cache_files.extend(sorted(CACHE_DIR.glob(f"lbd_*_to_{today.isoformat()}.json")))
    cache_files.extend(sorted(CACHE_DIR.glob("export_*.json")))
    return cache_files


def estimate_manual_refresh_entry_api_calls(today=None):
    """
    Estimate entry API calls triggered by manual refresh.
    Counts merged dashboard, billing-cycle, and carryover refresh spans.
    """
    if today is None:
        today = datetime.now().astimezone().date()
    return len(_get_manual_refresh_ranges(today=today))


def get_daily_earnings():
    """
    Fetch today's earnings from Toggl.
    Returns same structure as mock_data.get_daily_earnings()
    """
    return calculate_period_earnings("daily")


def get_weekly_earnings():
    """Fetch this week's earnings."""
    return calculate_period_earnings("weekly")


def _try_calculate_last_month_carryover(projects_config):
    """
    Auto-calculate and store last month's carryover balances from the shared entry cache.
    Manual overrides are preserved; auto-derived values are recomputed from the shared
    raw-entry cache so prior-month Toggl edits can flow into current-month carryover.
    """
    today = datetime.now().date()
    prev_month_str, _ = get_previous_month_str(today)
    year, month = map(int, prev_month_str.split('-'))
    last_day = calendar.monthrange(year, month)[1]

    prev_start = datetime(year, month, 1).date()
    prev_end = datetime(year, month, last_day).date()
    prev_start_dt = datetime.combine(prev_start, datetime.min.time()).astimezone()
    prev_end_dt = datetime.combine(prev_end, datetime.max.time()).astimezone()

    try:
        prev_month_entries = get_entries_for_range(prev_start_dt, prev_end_dt)
    except Exception:
        return

    projects_map = get_projects()

    for project_name, defn in projects_config.items():
        billing_type = defn.get('billing_type')
        hour_tracking = defn.get('hour_tracking')

        needs_carryover = (
            (billing_type == 'fixed_monthly' and hour_tracking == 'required') or
            billing_type == 'hourly_with_cap'
        )
        if not needs_carryover:
            continue

        record = get_balance_record(project_name, prev_month_str)
        if record and record.get("source") == "manual":
            continue

        total_hours = sum(
            e["duration"] / 3600
            for e in prev_month_entries
            if projects_map.get(str(e.get("project_id")), {}).get("name") == project_name
               and e.get("duration", 0) > 0
               and is_billable_entry(e)
        )

        if billing_type == 'hourly_with_cap':
            cap_hours = defn.get('cap_hours', 0)
            # Only positive overflow carries (under-cap = no carryover for this type)
            balance = max(0.0, total_hours - cap_hours)
        else:
            # fixed_monthly/required: both over and under carry
            # Prior month's effective target also needs its own carryover applied
            prior_carryover = get_balance(project_name, _month_before(prev_month_str))
            effective_target = defn.get('target_hours', 0) - prior_carryover
            balance = total_hours - effective_target

        set_balance(project_name, prev_month_str, balance, source="auto")


def _month_before(year_month_str):
    """Return YYYY-MM string for the month before the given one."""
    year, month = map(int, year_month_str.split('-'))
    if month == 1:
        return f"{year - 1}-12"
    return f"{year}-{month - 1:02d}"


def get_monthly_earnings():
    """Fetch this month's earnings with detailed breakdown and projection."""
    prefs = load_preferences()
    projects_config = prefs.get('projects', {})

    # Try to auto-calculate last month's carryover if not yet stored
    if projects_config:
        _try_calculate_last_month_carryover(projects_config)

    data = calculate_period_earnings("monthly")

    # Add monthly projection
    projection = calculate_monthly_projection()
    data["projection"] = projection

    return data


def calculate_business_days(year, month):
    """Calculate the number of business days (Mon-Fri) in a given month."""
    import calendar
    _, last_day = calendar.monthrange(year, month)
    business_days = 0

    for day in range(1, last_day + 1):
        date = datetime(year, month, day).date()
        # Monday = 0, Sunday = 6
        if date.weekday() < 5:  # Monday to Friday
            business_days += 1

    return business_days


def get_worked_days_this_month():
    """
    Calculate the number of days this month with earnings-contributing time entries.
    Returns a set of dates (YYYY-MM-DD) where billable work had an effective rate;
    a day with only non-billable time earned nothing, so it does not count.
    """
    entries = get_entries_with_cache("monthly")
    projects_map = get_projects()
    prefs = load_preferences()
    retainer_hourly_rates = prefs.get('retainer_hourly_rates', {})
    projects_config = prefs.get('projects', {})

    worked_days = set()

    for entry in entries:
        if not is_billable_entry(entry):
            continue
        project_id = str(entry.get("project_id"))
        if project_id and project_id != "None":
            project_info = projects_map.get(project_id, {})
            effective_rate, rate_source = get_effective_project_rate(
                project_info, retainer_hourly_rates, projects_config
            )
            # Count entries that contribute to earnings
            if effective_rate is not None or rate_source == "fixed_monthly_flat":
                # Parse the entry start time to get the date
                start_time = entry.get("start")
                if start_time:
                    # Parse ISO format datetime
                    entry_date = datetime.fromisoformat(start_time.replace('Z', '+00:00')).date()
                    worked_days.add(entry_date.isoformat())

    return worked_days


def _remaining_workable_days(today, days_off_info, total_business_days, workable_days, worked_days):
    """Business days still ahead this month that are expected to be worked.

    Today counts while nothing is logged on it yet. Calendar days off are
    excluded by date; the flat vacation estimate has no dates, so it is spread
    evenly over the month's business days.
    """
    last_day = calendar.monthrange(today.year, today.month)[1]
    first = today.day + 1 if today.isoformat() in worked_days else today.day
    ahead = [
        today.replace(day=d) for d in range(first, last_day + 1)
        if today.replace(day=d).weekday() < 5
    ]
    if days_off_info.get('source') == 'calendar':
        off = set(days_off_info.get('dates') or [])
        return sum(1 for d in ahead if d.isoformat() not in off)
    if total_business_days <= 0:
        return 0
    return len(ahead) * max(0, workable_days) / total_business_days


def calculate_monthly_projection():
    """
    Calculate monthly earnings projection.

    fixed_monthly projects are treated as guaranteed income (full monthly_amount).
    Only hourly/hourly_with_cap earnings are extrapolated by pace.

    Formula: fixed_monthly_total + rev_share
             + variable_earnings + (variable_earnings / worked_days) * remaining_workable_days
             + capped (last_billed_date) projects projected to their cap

    Earnings already logged count as they are, so the projection never falls
    below what has been earned; only the workable days still ahead are paced.
    """
    now = datetime.now()
    today = now.date()

    prefs = load_preferences()
    projects_config = prefs.get('projects', {})

    # Days off: actual calendar events (Google Calendar ICS) when configured,
    # otherwise the flat vacation_days_per_month estimate.
    from calendar_days_off import get_month_days_off
    days_off_info = get_month_days_off(today.year, today.month, prefs=prefs)
    vacation_days = days_off_info['vacation_days']

    # Get current month's earnings (includes fixed_earnings breakdown)
    monthly_data = calculate_period_earnings("monthly")
    current_total = monthly_data["total"]
    fixed_earnings_so_far = monthly_data.get("fixed_earnings", 0)

    # Guaranteed monthly income = sum of all fixed_monthly project amounts
    fixed_monthly_total = sum(
        defn['monthly_amount']
        for defn in projects_config.values()
        if defn.get('billing_type') == 'fixed_monthly'
    )

    # Rev share for the current month (manually entered, treated as guaranteed
    # income for this month only — not extrapolated by pace).
    rev_share_amount = get_month_rev_share(prefs, today)

    # Handle hourly_with_cap projects with last_billed_date separately.
    # Their unbilled hours span from last_billed_date+1 through the end of the
    # following month for pacing/projection purposes.
    projects_map = get_projects()
    lbd_current_earnings = 0.0
    lbd_projected_earnings = 0.0

    from carryover import get_balance, get_previous_month_str as _prev_month_str
    _prev_ym, _ = _prev_month_str()

    for proj_name, defn in projects_config.items():
        if defn.get('billing_type') != 'hourly_with_cap' or not defn.get('last_billed_date'):
            continue
        try:
            last_billed = datetime.strptime(defn['last_billed_date'], '%Y-%m-%d').date()
        except ValueError:
            continue

        hours_by_day = _lbd_hours_by_day(proj_name, last_billed, projects_map)

        unbilled_hours = sum(hours_by_day.values())
        worked_days_in_period = len(hours_by_day)
        cap_hours = defn.get('cap_hours', 0)
        hourly_rate = defn.get('hourly_rate', 0)

        lbd_current_earnings += min(unbilled_hours, cap_hours) * hourly_rate

        remaining_cycle_biz_days = get_lbd_remaining_business_days(last_billed)

        if worked_days_in_period > 0:
            daily_avg = unbilled_hours / worked_days_in_period
            projected_unbilled = unbilled_hours + daily_avg * remaining_cycle_biz_days
        else:
            projected_unbilled = unbilled_hours

        lbd_projected_earnings += min(projected_unbilled, cap_hours) * hourly_rate

    # Variable earnings so far this month (hourly + hourly_with_cap), excluding
    # lbd projects and the rev share (already in the month total, never paced)
    rev_share_so_far = monthly_data.get("rev_share", 0)
    variable_earnings = (
        current_total - fixed_earnings_so_far - rev_share_so_far - lbd_current_earnings
    )

    # Business days and workable days
    total_business_days = calculate_business_days(today.year, today.month)
    workable_days = total_business_days - vacation_days

    # Worked days (days with any earnings-contributing entries)
    worked_days = get_worked_days_this_month()
    worked_days_count = len(worked_days)

    remaining_workable_days = _remaining_workable_days(
        today, days_off_info, total_business_days, workable_days, worked_days
    )

    # Project generic variable earnings by pace over the days still ahead
    if worked_days_count > 0:
        daily_variable_avg = variable_earnings / worked_days_count
        projected_variable = variable_earnings + daily_variable_avg * remaining_workable_days
    else:
        daily_variable_avg = 0
        projected_variable = 0

    # Add lbd projected earnings to variable total
    projected_variable += lbd_projected_earnings

    # Cap the projected variable earnings for non-lbd hourly_with_cap projects.
    capped_ceiling = 0.0
    has_uncapped_hourly = False
    for proj_name, defn in projects_config.items():
        bt = defn.get('billing_type', 'hourly')
        if bt == 'hourly_with_cap':
            if defn.get('last_billed_date'):
                continue  # already handled above
            prev_carryover = get_balance(proj_name, _prev_ym)
            effective_cap = max(0.0, defn.get('cap_hours', 0) - max(0.0, prev_carryover))
            capped_ceiling += effective_cap * defn.get('hourly_rate', 0)
        elif bt == 'hourly':
            has_uncapped_hourly = True

    # Toggl-rate projects (billable via Toggl's project rate, not in projects_config)
    # are effectively uncapped hourly — without this, the cap below clamps their
    # projected earnings to the hourly_with_cap ceiling.
    for proj in monthly_data.get('projects', []):
        if proj.get('rate_source') == 'toggl' and proj.get('earnings', 0) > 0:
            has_uncapped_hourly = True
            break

    # Add lbd ceilings to capped_ceiling for the overall cap check
    for proj_name, defn in projects_config.items():
        if defn.get('billing_type') == 'hourly_with_cap' and defn.get('last_billed_date'):
            capped_ceiling += defn.get('cap_hours', 0) * defn.get('hourly_rate', 0)

    is_projection_capped = (
        not has_uncapped_hourly
        and capped_ceiling > 0
        and projected_variable > capped_ceiling
    )
    if is_projection_capped:
        projected_variable = capped_ceiling

    projected_total = fixed_monthly_total + rev_share_amount + projected_variable

    return {
        "projected_earnings": projected_total,
        "fixed_monthly_total": fixed_monthly_total,
        "rev_share_amount": rev_share_amount,
        "projected_variable": projected_variable,
        "worked_days": worked_days_count,
        "total_business_days": total_business_days,
        "workable_days": workable_days,
        "remaining_workable_days": remaining_workable_days,
        "vacation_days": vacation_days,
        "vacation_source": days_off_info['source'],
        "daily_average": daily_variable_avg,
        "is_projection_capped": is_projection_capped,
        "capped_ceiling": capped_ceiling if not has_uncapped_hourly else None,
        # Raw intermediate terms — surfaced for diagnostics so a "weird" pace
        # can be traced back to its inputs without re-deriving the math.
        "trace": {
            "current_total": current_total,
            "fixed_earnings_so_far": fixed_earnings_so_far,
            "rev_share_so_far": rev_share_so_far,
            "lbd_current_earnings": lbd_current_earnings,
            "lbd_projected_earnings": lbd_projected_earnings,
            "variable_earnings": variable_earnings,
            "has_uncapped_hourly": has_uncapped_hourly,
            "worked_day_dates": sorted(worked_days),
            "days_off_dates": days_off_info['dates'],
        },
    }
