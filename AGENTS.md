# Agent Guide - Freelance Tracker

Quick reference for AI agents working on this project.

> **Note on this file:** `AGENTS.md` is the real file. `CLAUDE.md` is a symlink to it (`CLAUDE.md -> AGENTS.md`). Edit `AGENTS.md` and both Claude Code and other agentic tooling will see the same content. Do not replace the symlink with a separate copy or the two will drift out of sync.

## CRITICAL: Only Generic Code in Git

Everything committed must be generic plumbing that anyone could use. Never commit personal or account-specific data: no credentials, cookies, tokens, or captured request headers, but also no real names, emails, client or company names, account/company slugs, IDs from real systems (tracker ids, shift ids, Toggl entry ids), real time entries or descriptions, or local home-directory paths.

- Tests and examples use placeholders (`Acme`, `acme-inc`, `12345`, `design review`).
- Real values live only in local, untracked files: `~/Library/Application Support/TogglMenuBar/` (preferences, state), `.env`, `.claude/settings.local.json`, `.playwright-mcp/`.
- Before committing, scan the diff for real identifiers, not just secrets.

## CRITICAL: Primary Interface

**The WebKit dashboard popover in `dashboard_panel.py` is the canonical user interface.** It is what the user actually sees and interacts with.

When adding or changing any user-facing UI:
- All net-new UI work goes in `dashboard_panel.py` (the WebKit popover with embedded HTML/CSS/JS)
- Do NOT add features to the rumps fallback menu in `menubar_app.py` (`_update_fallback_menu`, `_show_fallback_error_menu`, `_build_export_fallback_menu`)
- The fallback menu exists ONLY as an emergency path when WebKit/PyObjC is unavailable, and must remain a minimal degraded view — never the place to ship new features
- The menu bar title (the `💰 $X` string set via `self.title`) is fine to update for status; that is not the same as adding UI

If a feature needs to surface in both for accessibility reasons, ask the user first — default is dashboard-only.

## CRITICAL: Source of Truth

**Before making any feature changes, READ `docs/SOT.md` first.**

This is the master features & benefits document. When you:
- Add a new feature
- Modify existing functionality
- Change user-facing behavior

You MUST:
1. Read `docs/SOT.md` to understand current feature set
2. Update `docs/SOT.md` to reflect your changes
3. Update README.md with user-facing changes
4. Implement the feature
5. Update API call counts (see below) if relevant

## CRITICAL: API Call Minimization

**Toggl API has rate limits. Minimizing API calls is CRITICAL.**

Current API usage per operation:
- **Refresh Now**: 0-3 calls (0 if cached, 1-3 if stale)
  - Projects: 1 call (cached for 24h)
  - Time entries: 1 call (cached for 30min)
  - Workspace plan: 1 call (cached for 24h; see below)
- **Refresh Projects**: 1 call (forces project refresh)
- **Workspace plan** (`GET /me/features`, whether Toggl's billable flag counts): 1 call per `cache_ttl_projects` (24h), only when a non-billable entry is seen and "Assume all hours are billable" is off; 0 in cache-only mode

**When adding new features:**
1. ALWAYS check if data can be cached
2. UPDATE the API call counts in menu items
3. UPDATE this documentation with new call patterns
4. Use the audit log to verify call counts: `~/Library/Logs/toggl-api-audit.log`

**MCP server rule:** every *read* added to `mcp_server.py` must keep working under `toggl_data.CACHE_ONLY` (0 Toggl calls). If a read needs data the dashboard does not already keep warm, it returns a `CacheMissError` message rather than fetching.

**MCP write rule:** writes (`mcp_write.py`) are the one exception, at 1 Toggl call each. Any new write must keep all three properties: gated behind `mcp_write_enabled` (off by default), **one entry per call** with no bulk form, and two-step — preview with a one-shot fingerprinted `confirm` token, then execute. After writing, patch the day shard in place (`upsert_cached_entry` / `remove_cached_entry`); never invalidate it, or the next cache-only read breaks until the user opens the dashboard. Then call `app_notify.notify_data_changed(...)` so the running menu bar app re-reads and the 💰 total is current at once (0 Toggl calls; the cache is already patched).

**Upwork push:** 0 Toggl calls for the dashboard line, badge, reminders and `get_upwork_push` (day cache); opening the diary to fill entries costs 1 fresh call, memoised 5 minutes for the extension's requests. The app never calls Upwork; the extension (`upwork_extension/`) only fills the form and never clicks Save.

**Gusto push:** 1 Toggl call per run, and per Settings "Preview next push" (a dry run) (fetched fresh via `fetch_entries_fresh`, never the day cache, so payroll is never under-reported).

**Gusto rule:** `gusto_client.py` must only ever drive a **visible** Chrome window (never headless) and never try to get past Gusto's Cloudflare check; never enter passwords or approve passkeys; never save Gusto request headers/cookies to disk. Tests must use fake sessions, never real Gusto. Don't submit test shifts: the only real writes are the user's own Toggl hours. When Gusto's API changes, use the `gusto-recapture` skill.

**Billing periods:** closing a period (dashboard "Mark billed") and `get_billing_periods` cost 0 Toggl calls: the preview reads the day cache and the log is a local file. Never edit a log record in place; append one that `supersedes` it. `last_billed_date` must stay the mirror of the latest cutoff (`billing_log.mirror_date`), so code that fetches unbilled entries goes through `toggl_data.get_billing_cutoff` / `_lbd_all_entries`, not `last_billed_date + 1`.

**Cache TTLs:**
- Projects: 24 hours (`cache_ttl_projects`)
- Today's entries: 30 minutes (`cache_ttl_today`)
- Historical entries: Permanent (immutable)

## CRITICAL: No Network on the Main Thread

The main thread draws the menu bar and the popover; one slow request there freezes the app. `net_guard.forbid_on_main_thread()` (on in `menubar_app.py`) enforces it: main-thread reads serve the cache whatever its age, and any `requests` call there is refused and logged as `BLOCKED` in `/tmp/freelance_dashboard_debug.log`.

- Anything that may fetch (Toggl, the calendar feed, Stripe, OpenAI) runs in `FreelanceTrackerApp._run_data_job` / `background_work.run_in_background`; only the `done` callback touches AppKit or the dashboard.
- Drawing (`_generate_html`) reads data the last background refresh prepared. New data a bar needs is loaded in `_compute_display_data`, on the worker.
- An action that writes something (invoice, closing a period) needs a "running" flag, since the UI no longer blocks a second click.

## CRITICAL: Preferences UX & Delivery

When introducing or changing any user-facing preference:

1. Add/update the key in `preferences.py` defaults and validation
2. Expose it in the native preferences UI (`preferences_window.py`) unless explicitly internal-only
3. Ensure load/save/reset flows preserve the value
4. Update `docs/SOT.md` and `README.md` with user-facing behavior

When delivering completed feature work to the user:

1. Run relevant tests/checks
2. Restart the app service: `./restart_service.sh`
3. Verify runtime status: `./status_service.sh`
4. Report restart/status outcome in the handoff message

## Common Commands

### Service Management
```bash
./restart_service.sh          # Restart after code changes
./status_service.sh           # Check if running, memory, uptime
./install_service.sh          # Install as system service
./uninstall_service.sh        # Remove system service
```

### Logs
```bash
./logs.sh                     # View output log (live)
./logs.sh errors              # View error log (live)
./logs.sh clear               # Clear logs
```

### Testing
```bash
source venv/bin/activate && python menubar_app.py     # Test manually
source venv/bin/activate && python toggl_earnings.py  # Test CLI
```

### Cache
```bash
rm -rf ~/Library/Caches/TogglMenuBar/*    # Clear cache
```

## Typical Workflow

1. Make code changes
2. Test: `source venv/bin/activate && python menubar_app.py`
3. Restart: `./restart_service.sh`
4. Verify: `./status_service.sh`
5. Check: `./logs.sh`

## Key Files

- `dashboard_panel.py` - **Canonical UI**: WebKit popover with embedded HTML/CSS/JS (the dashboard the user actually sees)
- `menubar_app.py` - Menu bar host process; owns the 💰 status item, refresh loop, and a minimal rumps fallback menu used only when WebKit is unavailable
- `toggl_data.py` - Toggl API integration (GET/POST/PUT, caching, audit logging)
- `toggl_earnings.py` - CLI version
- `preferences.py` - Settings
- `preferences_window.py` - Native preferences UI
- `billing_log.py` - Append-only log of billing periods per capped project (cutoff timestamps); `last_billed_date` is its date-only mirror
- `billing_close.py` - Preview and write behind the dashboard's "Mark billed" step
- `pacing.py` - Pure monthly pacing decision tree shared by the dashboard bars and the MCP server
- `mcp_server.py` - stdio MCP server for agents (Claude Code, Codex); reads run the data layer in cache-only mode and never call Toggl
- `mcp_write.py` - Agent write path: log/update/delete one entry at a time, each previewed and confirmed
- `app_notify.py` - Cross-process "the cache changed" signal (distributed notification + marker file) so the menu bar refreshes right after an MCP write
- `mcp_support.py` - Registration snippets, registration detection, and the settings "Test server" probe
- `gusto_client.py` - Gusto contractor timesheet access via Gusto's internal GraphQL API, from inside a logged-in page in the app's own visible Chrome window
- `gusto_sync.py` - Weekly/manual push of a Toggl project's hours into Gusto shifts: schedule, ledger, drift flags, payday, dashboard status; CLI `login | dry-run | run`
- `.env` - API credentials (never commit!)

## File Locations

```
~/Library/Application Support/TogglMenuBar/preferences.json  # Settings
~/Library/Application Support/TogglMenuBar/billing_periods.json  # Billing periods log
~/Library/Caches/TogglMenuBar/                               # Cache
~/Library/Logs/freelancetracker-*.log                        # Logs
```

## Linear MCP

For this project, use the `linear-freelancers-copilot` Linear MCP server (not the generic `linear` one). This project has its own `.codex/config.toml` registering `linear-freelancers-copilot`; use that workspace.

## Quick Reference

| User Says | Run |
|-----------|-----|
| "Restart the app" | `./restart_service.sh` |
| "Check status" | `./status_service.sh` |
| "Show logs" | `./logs.sh` |
| "Test changes" | `source venv/bin/activate && python menubar_app.py` |
| "Clear cache" | `rm -rf ~/Library/Caches/TogglMenuBar/*` |
