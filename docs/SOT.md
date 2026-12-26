# Source of Truth - Freelance Tracker Features & Benefits

**Last Updated:** 2026-12-01

Master reference for all features and benefits. Agents must update this file when adding or modifying functionality.

---

## What It Does

Freelance Tracker is a macOS menu bar app that shows real-time Toggl earnings at a glance. Click the menu bar icon to open the dashboard popover with detailed breakdowns of today, this week, this month, and projected monthly earnings.

## Primary Interface

The **WebKit dashboard popover** (`dashboard_panel.py`) is the canonical user interface — every user-facing feature documented in this file lives there. The rumps dropdown menu in `menubar_app.py` is a degraded fallback that only renders when the WebKit bridge is unavailable, and is intentionally feature-incomplete. New features must be added to the dashboard popover, not the fallback menu.

---

## Core Features

### Real-Time Earnings Display
- Menu bar icon showing daily total (e.g., "💰 $400")
- Click to see detailed breakdown
- Rich popover dashboard uses WebKit when available; if the WebKit bridge is missing, the app falls back to the classic dropdown menu instead of failing to launch
- Dashboard popover auto-sizes to the current content for short project lists, while preserving scrolling for taller dashboards
- `This Week` is collapsed by default; section collapse state is then persisted per user across launches
- Preferences are edited in the dashboard popover itself via the `⋯` → `Settings` menu. Clicking opens an in-popover Preferences view with the same six tabs (`Caching`, `Work Planning`, `Projects`, `Billing`, `Integrations`, `Advanced`) and the back chevron returns to the dashboard. The native AppKit Preferences window is retained only as the fallback path for when the WebKit bridge is unavailable.
- Preferences view relaxes the native quirks where doing so has no persistence impact: add/remove rows instead of fixed-count grids, masked credential inputs with a show/hide eye toggle, and inline validation errors at the top of the panel in addition to modal alerts for bulk issues
- Reminder configuration lives in the `Billing` tab and diagnostics stay in `Advanced`
- Dashboard footer provides a `Refresh` split button with a drop-up (`Refresh Data`, one-off `Refresh Projects`, `Clear All Caches`, or `Open Cache Folder`), `Settings`, `Update`, and `Quit`
- Dashboard footer provides a single `Export/Invoice` forced drop-up that branches into `Export CSV`, `Create Stripe Invoice`, `Push to Upwork`, or (once configured) `Push to Gusto`. An orange dot on the `Export/Invoice` button means Gusto is stale or Upwork time is waiting (see "Gusto Shift Sync" and "Upwork Push")
- Dashboard footer is rendered as a bottom drawer flush with the sheet edge, while the dashboard content scrolls above it with enough bottom padding to stay readable
- Dashboard shows a rate-limit warning when cached data is being used and an inline retry state when refresh fails
- Local billing reminders can be configured in Preferences to fire weekly macOS notifications without touching Toggl or Stripe APIs
- Auto-refresh every 30 minutes
- The popover opens at once on the last loaded numbers. If they are over 30 minutes old (the timer missed its turn, e.g. during sleep), a background refresh follows. Nothing on the main thread reaches the network (`net_guard.py`): every fetch runs on a worker, and drawing only reads what the last refresh loaded
- Manual refresh available. Refresh and the 30-minute auto-refresh load data on a worker thread (`update_display_async`), so the popover and menu bar stay responsive; the Refresh button shows a spinner and "Refreshing…" until the data lands, then reads "Refreshed!" for 3 seconds (`REFRESHED_LABEL_SECONDS`; manual refreshes only, not after a failure), and a second click meanwhile is ignored. A display update asked for mid-refresh (e.g. after an MCP write) waits and runs once the refresh lands. The parsed days-off calendar is memoised per feed text so a render does not re-parse it

### Daily View
- Today's total earnings and hours
- Per-project breakdown
- In the Today section, expanded time-block descriptions can be copied to the clipboard by clicking the description text; the dashboard briefly shows `Copied` inline as feedback
- Billable projects show earnings and hours
- Projects with a defined `billing_type` contribute earnings even if not billable in Toggl

### Weekly & Monthly Summaries
- Current week total with per-project breakdown in the dashboard
- Current month total
- Monthly hours breakdown by project
- Today / This Week / This Month sections can each be collapsed or expanded from the dashboard, and their state persists across app relaunches

### Non-billable time
- Toggl's per-entry **billable** flag decides whether time counts. An entry with `billable: false` (e.g. time spent fixing your own bug) counts toward **nothing**: earnings, `fixed_monthly` targets and carryover, `hourly_with_cap` caps and cap-fill dates, `last_billed_date` unbilled hours, worked days and the month projection, CSV exports, Stripe draft invoices, and Gusto pushes. Only an explicit `false` excludes an entry (`toggl_data.is_billable_entry`)
- **The flag only counts where it can be set.** Toggl's free plan has no billable rates, so every entry it returns is `billable: false`. Per workspace (`toggl_data._billable_policy`):
  1. **Settings → Toggl → "Assume all hours are billable"** (`assume_all_billable`, default off; also in the native window's Work Planning tab) counts every entry, overriding the rest
  2. Otherwise Toggl's plan decides: `GET /me/features` lists a `billable_rates` feature per workspace. Disabled → the flag is ignored and all time counts; enabled → the flag is respected. 1 call for all workspaces, cached in `~/Library/Caches/TogglMenuBar/workspace_features.json` for `cache_ttl_projects` (24h), only looked up when a `billable: false` entry is seen; 0 calls in cache-only mode (MCP)
  3. Plan unknown (lookup failed and never cached, or a cache-only process before the app cached it): if the cached day shards of the last 90 days hold no `billable: true` entry for that workspace, the flag is treated as never set and all time counts
  - A paid workspace with deliberate non-billable entries is unchanged: step 2 says billable rates are on, so those entries stay excluded
- It stays **visible**: Today/This Week rows of paying projects read `$X (9.0h +1.5h non-billable)`, non-billable time blocks are tagged `non-billable`, and monthly rows get a `↳ +5.0h non-billable, not counted (14.0h total)` line under the pacing bar. Projects with no rate show all their time with no split
- In the period data, a project's `hours` is billable hours; `non_billable_hours` and `total_hours` sit alongside (also at the period level)
- Toggl applies the project's default billable setting to new entries, so entries on a project that is non-billable in Toggl come in non-billable unless they are marked billable when logged
- API cost: 0 extra calls (the flag is already on every cached entry)

### Month Projection
- Intelligent forecast based on current performance
- Accounts for business days vs worked days
- Configurable vacation days
- **Google Calendar days off (optional)**: when a Google Calendar secret iCal URL is set (Settings → Integrations → "Google Calendar ICS URL", stored as `GOOGLE_CALENDAR_ICS_URL` in `.env`), the projection counts the month's *actual* days off instead of the flat `vacation_days_per_month` estimate. A business day counts as off when a calendar event's title matches one of the configurable `days_off_keywords` (Settings → Work Planning; case-insensitive substring, defaults include "vacation", "day off", "ooo", "out of office", "ceo day", "holiday", "pto"). Only all-day events and timed events of at least 4 hours count (`MIN_TIMED_EVENT_HOURS`), so a 15-minute reminder titled "Tell the client: OOO Friday" doesn't take its own day off, while a 9–5 "CEO Day" does. Recurring events (e.g. a weekly "CEO Day") are expanded via RRULE and count once per occurrence; multi-day all-day events count each covered business day (weekend days never reduce workable days). The dashboard shows "N days off excluded (from calendar)" when the calendar drives the count. The flat `vacation_days_per_month` remains the fallback when no URL is configured or the feed is unreachable with no cache. Implemented in `calendar_days_off.py`. API cost: 0 Toggl calls; the ICS feed is fetched at most once per 30 minutes, always on a worker thread, and cached in `~/Library/Caches/TogglMenuBar/` (only events whose title matches a keyword are parsed); the dashboard's Refresh marks it stale so the next read fetches it again (a stale cache is reused when a fetch fails).
- Formula for hourly projects: `earned so far + (earnings ÷ worked days) × workable days still ahead`. Days still ahead = business days after today (plus today while nothing is logged on it), minus calendar days off by date; with the flat estimate, the remaining business days are scaled by `workable ÷ business days`. The projection never falls below what is already earned, and at month end it equals the month's actual earnings (working a weekend or a day marked off no longer pulls it down). The dashboard line reads "N days worked, M left".
- `fixed_monthly` projects are always treated as guaranteed income — only `hourly` and `hourly_with_cap` earnings are extrapolated by pace: `fixed_monthly_total + rev_share + project((variable earnings) by pace)`
- **Monthly rev share**: a manually-entered, variable rev-share amount for the current month (set in Settings → Work Planning, e.g. last month $3k, this month $7k). It counts in full in the "This Month" total, the way a fixed retainer counts its whole fee, and shows as a "Rev share" row in that section. In the projection it is guaranteed income (not extrapolated by pace, and kept out of the hourly daily average) and shown as a "$X rev share (this month)" breakdown line. `calculate_period_earnings("monthly")` returns it as `rev_share`; MCP `get_overview` (`this_month.rev_share`) and `get_month_status` (`rev_share`) expose it too. Stored per month (`monthly_rev_share: {"YYYY-MM": amount}`), so it never carries a stale value forward — each new month starts blank until you enter the new amount; entering `0` clears it. No Toggl API calls.

#### Projection Diagnostics Export

Settings → Advanced → **Copy Projection Diagnostics** copies an **anonymized** JSON snapshot of the projection math to the clipboard, so a user can share *why* their on-pace estimate looks wrong without exposing rates or client names. Implemented in `diagnostics.py`; uses only already-cached data (0 Toggl API calls).

The blob contains the projection-relevant config (`projects`, `vacation_days_per_month`, `days_off_keywords`, `monthly_rev_share`, `retainer_hourly_rates`, `project_targets`), the full `calculate_monthly_projection()` result including its `trace` of raw intermediate terms (`current_total`, `variable_earnings`, `worked_day_dates`, cap state, etc.), and the `calculate_period_earnings("monthly")` per-project breakdown (rate, `rate_source`, hours, earnings — where misclassification shows up).

Anonymization (always on for the share button):
- Project names → stable labels (`Project A`, `Project B`, …). `monthly_rev_share` month keys are left intact.
- Every monetary value (rates **and** dollar amounts) is multiplied by a single undisclosed constant, which is then dropped. Because the projection math is linear in dollars, all ratios and the `projected_variable` vs `capped_ceiling` cap comparison are preserved while absolute rates/earnings are removed. The inter-project rate *ratio* necessarily survives — it is the math being debugged.
- Secrets are structurally excluded: API tokens live in `.env`, never in `preferences.json`. The `stripe_project_customers` / `upwork_contracts` mappings are dropped entirely (irrelevant to projection, and sensitive).

### Project Definitions

Every project can have an optional definition in the `projects` preference key. Projects without a definition default to `billing_type: hourly` using the rate from Toggl.

#### Billing Types

**`hourly`** (default)
- Standard Toggl hourly rate
- No cap, no carryover
- Projection: extrapolated by pace

**`hourly_with_cap`**
- Billed at hourly rate up to a monthly cap (hours × rate)
- Under cap: bill actual hours worked (no penalty)
- Over cap: overflow hours carry forward as a credit to next month, reducing available cap
- Projection: `min(pace_projected_hours, cap_hours) × rate` — projection line notes "(capped at $X)" when clamped
- Monthly progress bar (without `last_billed_date`): numerator = current month hours, denominator = `cap_hours - carryover` (carryover adjusts the denominator)
- Optional `last_billed_date` (YYYY-MM-DD): when set, unbilled hours are counted from that date + 1 day through today, crossing month boundaries. Replaces carryover-based tracking for projects with non-calendar billing cycles. Fetches the full date range from the Toggl API (1 call, cached daily).
  - Non-billable hours on the row (`↳ +Xh non-billable, not counted`) cover the same window as the unbilled hours, not just the calendar month, so a cycle that started last month counts its last-month time too
  - Monthly progress bar: numerator = all unbilled hours since last_billed_date, denominator = raw `cap_hours` (no carryover adjustment)
  - Pacing marker + status: compares capped progress against the billing-cycle window from `last_billed_date + 1 day` through the end of the following month, instead of the current calendar month. Pacing label uses early-cycle Bayesian shrinkage (see Pacing decision tree below).
  - Projection: `min(unbilled_hours + daily_avg_since_date × remaining_biz_days_in_billing_cycle, cap_hours) × rate`
  - Carryover store is cleared when last_billed_date is saved; manual carryover field hidden in UI
- **Billing periods log** (`billing_log.py`, `~/Library/Application Support/TogglMenuBar/billing_periods.json`): an append-only history of closed billing periods per capped project. Each record holds the period's `start`, the timestamp it was `billed_through` (the cutoff, to the minute), `hours_billed`, the `cap_hours` and `hourly_rate` at the time, `over_cap_hours`, where it was billed (`destination`: gusto / invoice / upwork / other), a note, and its `source` (`manual`, `manual_date`, `migrated`, `backfilled`). Records are never edited: a correction is a new record whose `supersedes` names the one it replaces
  - **The cutoff is where the next period starts.** When the cap fills in the middle of a day, the period closes at that moment and everything after it counts toward the next period: the monthly bar, pacing, projection, cap-fill date, Gusto cap and exports all count from the timestamp. An entry that straddles the cutoff is split there for counting (`toggl_data.clip_entries`); Toggl and the cache are never changed
  - **`last_billed_date` stays, as a mirror.** It is the cutoff's local date (a cutoff at midnight mirrors to the day before, so "billed through Nov 30" is unchanged), written whenever a period is closed, and everything that reads it keeps working. A project with no log behaves exactly as before. The log's timestamp is used only while it mirrors the date: a date typed into Settings wins, stands for the end of that day, and is added to the log as a date-only period on save (`billing_log.reconcile`; also run at app start, which seeds the log from dates set before it existed)
  - **Mark billed** (dashboard): every capped project with a last billed date shows "↳ billed through Nov 25, 2:30 PM" under its bar. A link follows only when there is something to do: orange "Cap filled: mark billed…" once the cap is reached and, for the Gusto project, Gusto holds the full cap for the cycle; blue "Mark billed…" once the billing cycle has ended under the cap (`billing_close.cycle_ended`: Gusto's deadline for the cycle's last month for the Gusto project, otherwise the end of that month); mid-period only a blue "Edit", which opens the card set to replace the last closed period. It opens a card with an editable **Billed through** date and time, proposed as the moment the cap filled; under the cap the proposal is the last month boundary (for the Gusto project, Gusto's deadline, 15:00 on the last business day) and the user picks. The card previews the result ("30h billed, exactly the 30h cap · 1.5h after the cutoff starts the next period")
  - **The cap is the default, not a limit.** Moving the cutoff later bills more ("31h billed, 1h over the 30h cap"); **Bill to cap** returns to the proposal. For the Gusto project the card notes that the extra hours reach Gusto only through **Push surplus to Gusto**, which sends every held hour. The record keeps both the cap and the hours billed
  - **Correct the last period** on the card recomputes the latest period from its own start and supersedes it. The card lists the last six periods
  - Implemented in `billing_close.py` (preview, close). API cost: 0 Toggl calls when the period's days are cached (they are for anything the dashboard shows), otherwise the usual one call per missing range
- **Timesheet last day**: shown below the progress bar when over 100%. Walks through actual time entries chronologically and finds the last date where cumulative hours were at or just under the cap. Displayed as "↳ timesheet last day: Mar 15". Tells you what date to put on a timesheet as your last worked day to bill as close to 100% as possible without exceeding the cap. Works for both `last_billed_date` and calendar-month modes.

**`fixed_monthly`**
- Guaranteed monthly amount regardless of hours worked
- Three hour-tracking modes:
  - `hour_tracking: required` — expected hours per month; over/under rolls forward as carryover balance. Monthly earnings are always `monthly_amount` (extra or missing hours move carryover, never dollars). Daily/weekly show $0 for hours beyond `target_hours` (checked against monthly total), so the periods add up to the fee.
  - `hour_tracking: soft` — display-only target; effective hourly rate = `monthly_amount / target_hours`; no carryover. Monthly earnings capped at `monthly_amount`. Daily/weekly show $0 for hours beyond `target_hours` (checked against monthly total).
  - `hour_tracking: none` — freeform; no hour tracking
- Effective hourly rate for daily/weekly display: `monthly_amount / target_hours` (required/soft), or `monthly_amount / working_days` per day (none)
- These projects are assumed to not have a billable rate configured in Toggl

#### Pacing decision tree (monthly project bars)

Applies to all tracked monthly projects (calendar-month and LBD-capped).

Inputs:
- `percentage` = hours / target × 100
- `calendar_pct` = elapsed time in cycle (calendar month, or LBD billing cycle if `last_billed_date` is set)
- `elapsed_days` = days into the cycle (1 on the first day)

**Work-day pacing** (`pace_by_workdays`, default on; Settings → Work Planning → "Pace retainers by work days", also in the native window's Work Planning tab): `calendar_pct` and `elapsed_days` count **work days** instead of calendar days. Work days are weekdays minus calendar days off (Google Calendar dates when connected, see Projection; weekdays only otherwise), across every month an LBD cycle spans. Today counts as **half** a work day until any time is logged today (from the projection's `worked_day_dates`), then a full one, so the bar does not open each morning a day behind. The marker holds still over weekends and days off. Remaining business days (hours per remaining day, the late-cycle guard) also skip days off. Shrinkage reaches full strength after 5 work days. Off → the calendar-day behaviour below, unchanged. **Hover segments** (`show_workday_segments`, default on; "Show work days on hover" next to it): hovering a work-day-paced retainer splits its bar into one segment per counted work day (`compute_pacing` returns them as `workdays`), with today's segment shaded; hovering a segment shows its date ("Wed Dec 16"). Implemented in `pacing.workday_options` (reads the preference and days off) and `compute_pacing(by_workdays=…)`; both the dashboard bars and the MCP `get_month_status` use it. API cost: 0 Toggl calls (days off come from the cached calendar feed).

Ratio with early-cycle Bayesian shrinkage:
```
raw_ratio       = percentage / max(calendar_pct, 0.1)
shrink_weight   = min(elapsed_days / 5, 1.0)        # 0.2 on day 1, 1.0 by day 5 (work days when work-day pacing is on)
effective_ratio = raw_ratio · shrink_weight + 1.0 · (1 − shrink_weight)
```
The shrinkage damps noisy ratios when the denominator is tiny at the start of a cycle. By day 5 it has no effect.

Banding (first match wins):
1. `percentage > 105` → **Over target** (red)
2. `percentage ≥ 100` → **Complete** (orange)
3. `percentage ≥ 95` → **Almost there** (orange)
4. `effective_ratio ≥ 1.5` → **Well ahead — ease off or bank hours** (green)
5. `effective_ratio ≥ 1.15` → **Ahead of pace** (green)
6. `effective_ratio ≥ 0.85` → **On pace** (green)
7. `effective_ratio ≥ 0.5` → **Behind — ramp up to stay on track** (blue)
8. else → **Way behind — needs attention** (blue)

**Late-cycle feasibility guard** (`hourly_with_cap` only): the proportional ratio above keeps crediting time that has not elapsed yet, so a cap that is mathematically out of reach can still read green in the final couple of days. As a counterpart to the early-cycle shrinkage, once the cycle is near its end (`calendar_pct ≥ 80`) and only the last business days remain (remaining business days in the cycle ≤ 2), if filling the cap would now require more than a full workday (>8h) per remaining business day, a green band is downgraded to **Behind — cap out of reach** (blue). It runs after banding, only ever turns green → blue, and is inert with 3+ business days left, so earlier-cycle pacing is unchanged. Remaining business days come from `get_lbd_remaining_business_days` (LBD projects) or the remaining weekdays in the month (calendar-month caps).

#### Project Definition Schema

```json
"projects": {
  "Client A": {
    "billing_type": "hourly_with_cap",
    "hourly_rate": 150,
    "cap_hours": 20,
    "last_billed_date": "2025-02-15"  // optional — unbilled hours counted from Feb 16 onward
  },
  "Client B": {
    "billing_type": "fixed_monthly",
    "monthly_amount": 2000,
    "hour_tracking": "required",
    "target_hours": 10
  },
  "Client C": {
    "billing_type": "fixed_monthly",
    "monthly_amount": 2500,
    "hour_tracking": "soft",
    "target_hours": 25
  },
  "Client D": {
    "billing_type": "fixed_monthly",
    "monthly_amount": 3500,
    "hour_tracking": "none"
  }
}
```

#### Carryover

Carryover applies to `hourly_with_cap` and `fixed_monthly / hour_tracking: required`. Balance is stored in `~/Library/Application Support/TogglMenuBar/retainer_carryover.json` and displayed in the monthly hours progress bar. Auto-calculated from the shared cached Toggl entry data for the previous month; can also be manually set or overridden via the Projects tab in preferences (the "Feb carryover h" field shown for applicable billing types). Manual overrides are preserved and are not overwritten by auto recomputation:

```
Client B: 8.5h / 12h (71%)     ← denominator adjusted by carryover
[████████░░░░░░░░]
↳ -2h carryover from Feb
```

| Billing type | Under | Over |
|---|---|---|
| `fixed_monthly / required` | hours owed roll forward (target increases next month) | hours credited forward (target decreases next month) |
| `hourly_with_cap` | bill actual hours (no penalty) | overflow hours credited to next month (cap decreases next month) |

#### Project Hour Targets
- Set monthly hour targets for any project (also configurable via `project_targets` for non-project-definition projects)
- Visual progress bars with Unicode blocks on separate line
- Progress tracking with percentages inline with hours
- Example: "Client A: 45.2h / 80h (57%)" followed by "[██████░░░░░░]" on next line
- In the dashboard month section, target-bearing projects stay visible at `0.0h / target` even before any hours are logged that month
- For `fixed_monthly / required` and `hourly_with_cap`, the target denominator is adjusted by carryover balance

#### Legacy: Retainer Hourly Overrides
- `retainer_hourly_rates` preference key is still supported as a fallback for projects without a definition
- Migrate to `projects` with `billing_type: fixed_monthly` for full functionality
- Preferences view (both in-popover and the fallback AppKit window): `Retainer Rates` tab replaced by `Projects` tab

### Smart Caching
- Minimizes API calls to respect Toggl rate limits
- Raw Toggl time entries are cached once in shared day-based shards under `~/Library/Caches/TogglMenuBar/entries/by_day/`
- Dashboard, CSV export, Stripe draft invoices, capped `last_billed_date` calculations, and auto carryover all read from the same shared entry cache
- Historical day shards remain cached until explicitly refreshed; today's shard still uses the configurable `cache_ttl_today`
- Manual `Refresh Now` invalidates the visible dashboard ranges, active capped-project billing-cycle ranges, and the previous-month range needed for auto carryover when applicable, so dashboard and billing outputs stay in sync after Toggl edits
- `Clear All Caches` removes all cached Toggl entry shards, project metadata, and legacy cache files, then immediately repopulates the currently needed data. This is a heavier recovery action than `Refresh Data` and can cost additional API calls on the next reload
- `Open Cache Folder` reveals `~/Library/Caches/TogglMenuBar/` in Finder for manual inspection or cleanup
- Typical API call cost:
  - background / on-demand reads: 0-1 calls when required day shards are already cached, otherwise one call per missing merged range
  - manual `Refresh Now`: typically 2-5 calls depending on overlapping dashboard, billing-cycle, and carryover ranges
  - workspace plan (`GET /me/features`, to know whether the billable flag counts): at most 1 call per 24h, only when a non-billable entry is seen and the setting is off
  - `Clear All Caches`: variable; the next dashboard render and any later export/invoice flows will fetch whatever data is no longer cached
- Running Toggl entries and any non-positive durations are excluded from earnings/hour totals so live timers cannot corrupt dashboard totals

### System Service
- Runs as macOS LaunchAgent
- Auto-starts on login (optional)
- No dock icon
- Standard macOS storage locations
- Auto-restarts on crashes

### Preferences
- JSON-based configuration
- Configurable refresh intervals
- Customizable goals and targets
- Vacation day settings (fallback when no days-off calendar is configured)
- Work Planning tab: "Days Off Keywords" field (comma-separated) controlling which calendar events mark a day off (`days_off_keywords` key)
- Work Planning tab: "This Month's Rev Share" field for variable rev-share income, added to the current month's projection (`monthly_rev_share` key, month-scoped)
- Billing tab supports weekly local reminder rules like `Friday 14:00 → invoice Acme Inc`
- Cache TTL controls
- Project definitions with billing types (`projects` key)
- Integrations tab is a **grid of integration cells** grouped by purpose (Time tracking, Assistant, Billing & invoicing, Planning). Each cell shows the integration name and its status — green "✓ Active" when configured, "Configure integration" when not — so the whole tab fits on one screen with no scrolling
- Clicking a cell **drills into a detail pane** containing only that integration's fields and setup guidance, with a back arrow to the grid. Replaces the previous single long scrolling column of every credential
- Covers Toggl (token + workspace id), OpenAI (natural-language logging), Stripe (draft invoices), Project Mapping (Toggl project → Stripe customer / Upwork contract grid), Gusto (contractor shift sync), Google Calendar (days off), and Agents (MCP) (agent read access, plus optional one-entry-at-a-time write access, see "Agent access (MCP server)"). "Open Google Calendar Settings" and "Open OpenAI API Keys" buttons open the relevant provider page in the browser
- The active tab **and** the open integration are mirrored to Python (`settings_tab:` / `settings_intg:` bridge messages) and re-rendered on the next load. The popover is transient, so leaving to fetch a credential in a browser dismisses it; without this the user was dropped back on the first tab and had to re-navigate every time
- Integrations tab also maps Toggl projects to Stripe customers by fetching live Stripe customers and letting the user pick by name
- The same project-mapping grid can store optional Upwork contract ids per Toggl project; a linked project is pushed to Upwork in 10-minute manual-time entries (see "Upwork Push")
- `fixed_monthly` projects are always fixed in projections — no toggle needed
- Legacy `retainer_hourly_rates` still supported

### Monitoring & Logging
- API audit log for transparency
- Output and error logs
- Status monitoring (memory, uptime)
- API call tracking per operation

### Billing Reminders
- Billing reminders are local notifications generated by the menu bar app while it is running as a LaunchAgent
- Reminder rules currently support:
  - project name
  - task type (`invoice`)
  - schedule: either a weekday (fires weekly) **or** a `day_of_month` (fires monthly). `day_of_month` accepts `1`–`28` for nth-day-of-month and `-1`/`-2`/`-3` for last / 2nd-to-last / 3rd-to-last day
  - local time in `HH:MM` 24-hour format
- Notifications are deduped per reminder per local day, so a `Friday 14:00` reminder will alert once each Friday (and a `day_of_month: -1` reminder once on the last day of each month) even though the app checks on a 60-second loop
- Preferences → `Billing` tab includes a `Send Test Notification` button that posts an example reminder immediately so the user can verify macOS notification permissions and preview the copy
- Billing tab help text warns that notifications post as "Python" (because the LaunchAgent runs the interpreter directly, no `.app` bundle): any active Focus must allowlist Python, and full Do Not Disturb will suppress reminders entirely
- Reminder delivery uses 0 Toggl API calls and 0 third-party API calls

### CLI Version
- Standalone command-line tool
- Daily, weekly, monthly reports
- Works independently of menu bar app

### Hours CSV Export
- Footer `Export/Invoice` drop-up in the dashboard popover includes an `Export CSV` path that lists every project that has a resolvable billing rate
- Click a project to export a billing-ready CSV with columns: `Description, Start date, Start time, End date, End time, Duration, Time Billed (hours), Hourly Rate (USD), Money Billed (USD)` plus a `---- Total ----` row
- Output format is byte-compatible with the standalone `process_toggl_hours.py` script (per-project, one CSV per export)
- Range selection respects the project's billing cycle:
  - `hourly_with_cap` projects with `last_billed_date` set and unbilled hours that exceed `cap_hours`: the "Since last billed" preset is replaced with an **"Unbilled (under cap)"** preset whose range is `last_billed_date + 1` through the project's `cap_fill_date` (the last day on which cumulative unbilled hours stay at or under the cap). The day that first pushes cumulative hours over the cap is excluded entirely — no partial-day splitting — so the exported CSV total never exceeds the cap. The dashboard's monthly row shows the cap to the minute instead (`cap_reached`, from `toggl_data._calculate_cap_reached`): "↳ cap reached Wed Nov 25, 2:00 PM · 0.25h over", so a cap crossed today says today.
  - `hourly_with_cap` projects with `last_billed_date` set whose unbilled hours are still within the cap: the "Since last billed" preset runs from `last_billed_date + 1` through today, unchanged.
  - When the billing log puts the cutoff inside a day, both presets start on that day instead, and a range that starts on the cutoff day starts at the cutoff: that day's earlier time is already billed and is left out (`hours_csv_export._clip_at_billing_cutoff`; the same for Stripe draft invoices). A custom range that starts earlier is exported whole
  - All other projects: presets include `This week`, `Last week`, `Last month`, `Year to date`, plus a custom range
- Hourly rate uses the project's effective rate from `get_effective_project_rate` (the same rate used everywhere else in the app)
- Non-billable entries are left out of the CSV (it is a bill)
- Output saved to `~/Downloads/{project_slug}_{range}_hours.csv`, then revealed in Finder; a notification confirms the export
- Also available as a submenu in the fallback dropdown menu when the WebKit dashboard is unavailable
- API call cost: 0-1 calls per export range. Exports reuse the same shared day-based entry cache as the dashboard, so exporting right after a refresh or a prior export usually hits cached day shards only

### Stripe Draft Invoice Creation
- Footer `Export/Invoice` drop-up includes a `Create Stripe Invoice` workflow that mirrors the CSV flow: choose a project, choose a billing range, and create a Stripe draft invoice
- Uses the same project/range presets as CSV export:
  - `hourly_with_cap` projects with `last_billed_date` set and unbilled hours over the cap: "Unbilled (under cap)" preset from `last_billed_date + 1` through the project's `cap_fill_date`, same cap-safe semantics as the CSV export
  - `hourly_with_cap` projects with `last_billed_date` set and unbilled hours still under the cap: "Since last billed" preset from `last_billed_date + 1` through today
  - All other projects: this week, last week, last month, year to date, or a custom date range
- If the project has not been linked to a Stripe customer yet, the dashboard fetches Stripe customers and prompts the user to pick one by name immediately after date selection; the mapping is then saved for future invoices
- While creating the invoice, the dashboard shows an in-place loading state instead of silently dismissing
- Success state is explicit that the app created a **draft** invoice only, and offers an `Open in Stripe` button so the user can review and send it manually
- The draft invoice footer contains an hours breakdown line for each billed Toggl entry in the selected range; non-billable entries are neither billed nor listed
- Output creates one Stripe draft invoice plus one attached invoice item for the selected project/range
- API call cost:
  - Toggl: 0-1 calls per invoice range (reuses the same shared day-based entry cache as the dashboard and CSV export)
  - Stripe: 1 customer-list call only when associating an unmapped project, then 2 write calls per invoice (draft invoice + invoice item)

### Gusto Shift Sync (contractor hours → Gusto timesheet)
- Pushes one Toggl project's hours (`gusto_project`) into the user's Gusto **contractor** timesheet as shifts on their real dates, with each entry's start/end and its description as the shift note (Gusto requires a note; empty descriptions become "Logged from Toggl")
- **Why a browser:** Gusto's public API is partner-only and its CLI/MCP need a company admin, so a contractor cannot log their own hours through them. The app drives the same internal GraphQL API Gusto's web app uses (`addHours`, `tracker.groupedShiftsWithTotals`), issuing `fetch` calls from inside a logged-in Gusto page. It is undocumented and can change; when it does, the run fails loudly and the `gusto-recapture` project skill (`.claude/skills/gusto-recapture/`) re-captures the request shapes
- **Visible Chrome only.** Gusto sits behind a Cloudflare bot check that blocks headless Chrome; the app never runs headless and never tries to defeat a challenge. It uses the installed Google Chrome with a dedicated profile (`~/Library/Application Support/TogglMenuBar/gusto-browser`), started as its own process with a DevTools port bound to `127.0.0.1:9333`; each run attaches, works, and detaches. The window is **never closed by the app**, so the user can take over, and Gusto's session (a browser-session cookie Chrome drops on quit) survives between runs while it stays open. Trade-off: while that window is logged in, local processes can drive it through the port
- **Login is a passkey.** If Gusto asks to log in, the app picks the remembered account and the user approves the passkey (Touch ID); a notification asks for it. The app never enters a password or approves a passkey. Settings → Integrations → **Gusto** → `Log in to Gusto` does the same on demand and stores the company (`gusto_company_slug`)
- **Schedule:** Mondays from 09:00 local the app pushes the previous Monday–Sunday week (`check_gusto_sync`, 60-second timer).
- **Month-end push:** a month's hours are due in Gusto by 15:00 local on its last business day (the last weekday that is not a US federal holiday), so on that day the app pushes everything through the day's finished entries from 13:00 (`deadline_push_due` / `deadline_window`). The same push also runs on the business day before (`month_end_push_kind` "early"), for redundancy: if the cutoff-day run is missed (Mac off or asleep, passkey unanswered), only that day's hours are outstanding. Both take priority over the weekly run, run even if a login was pending, and retry every 20 minutes until 15:00. Cutoff-day failures notify every time; the early push notifies its result and its first failure. A successful run that covered the cutoff day records `deadline_pushed`. Entries still running at the push, or logged after it, go out with the next run A run that needs a login waits 10 minutes for the passkey, then stops and does not retry until the user pushes manually or logs in; other failures retry with backoff (1h, 2h, 4h … capped at 24h), and a scheduled run only notifies the first time a given error appears
- **Manual:** `Export/Invoice` → `Push to Gusto` pushes every finished entry in the lookback window through today (a running timer is skipped and goes out with the next push), so a click can fill the month's cap with today's hours, and shows a result card with anything that needs attention. The CLI's `dry-run` and `run` cover the same dates when no `--start/--end` is given, so a dry run previews what the next push will do
- **Stale badge:** an orange dot on `Export/Invoice` (and an orange status on the `Push to Gusto` row) from Monday 09:00 until last week is in Gusto, all day on the month's cutoff day until the month-end push succeeds, and whenever something needs the user: an expired login, a failed push, a shift Gusto refused, or a pushed entry later edited/deleted in Toggl
- **Only ever adds.** Each pushed Toggl entry is recorded in a local ledger (`gusto_sync_state.json`) and never pushed twice; the ledger is saved after every write. A Toggl entry already matching a Gusto shift's start/end is adopted into the ledger instead of added, so a lost ledger cannot double-log. Entries edited or deleted in Toggl after pushing are flagged (Settings card, result card, badge), never mirrored: the app does not edit or delete Gusto shifts. Late additions to the last 35 days are pushed on the next run; Gusto may refuse a locked day, which is reported
- **Monthly cap.** When `gusto_project` is an `hourly_with_cap` project, no push takes a month past `cap_hours` (`gusto_sync.cap_hours` / `apply_cap`), so Gusto stops where the projection stops paying. Each month fills in date order: hours already in Gusto (the ledger, pushed or adopted) count first, then new entries oldest first; the entry that crosses the cap is **split at the cap** (to the whole minute): its first part goes to Gusto as a shorter shift (ledger record `partial`, with the entry's Toggl end in `toggl_stop` so drift checks don't flag it), and its tail plus every later entry that month are **held back**, so the surplus is always the month's tail. Toggl is never changed. A held split tail, pushed later as surplus, is its own shift (recorded under the entry's `rest`). Shifts Gusto already has are never held. Each Gusto shift belongs to one Toggl entry: a shift the ledger already gives to an entry is never matched or adopted for another (two overlapping entries used to share one shift and count twice), and hours per month count each shift once. Held hours are saved (`held` in the ledger file). While the month still has room under the cap (`held_needs_attention`) they turn the `Push to Gusto` row orange ("1.25h over the 30h cap held back"), light the stale badge and make scheduled runs notify ("over the monthly cap"). Once the cap is filled, which the split always reaches, the month is covered: the row reads "30h cap filled · up to date" without orange or a badge, the held hours show quietly as "Nov: 30h cap filled, 0.5h over not pushed", and scheduled runs stay silent. **Push surplus to Gusto** (an `Export/Invoice` row shown while hours are held, and a "Push surplus too" button on the result card) runs a manual push with `allow_surplus`, which sends the held entries and reports "Xh of it over the cap". Scheduled runs never push surplus. Months are calendar months of the shift's date; a project without a cap is never held
- **Cap over the billing cycle.** When the Gusto project has a `last_billed_date`, the cap covers its billing cycle instead (`billing_cycle` / `period_key`): every unbilled hour from the day after the last bill through the end of the following month counts against one `cap_hours`, the window the dashboard paces. Days outside the cycle still cap per calendar month, and a cycle that is exactly one calendar month (billed through a month end) keeps the month label, so month-end billing behaves as before. The push window reaches back to the cycle start (unless "push hours from" is later) and Gusto shifts are listed from the cycle's first month, so unbilled hours past the 35-day lookback and the cycle's hours already in Gusto are both counted. Labels name the cycle: "Oct 23–Nov 30: 132h cap filled, 13h over not pushed", "Gusto: 40h of 132h pushed for Oct 23–Nov 30". When the billing log closed the last period inside a day (the cap filled mid-day), the cycle starts on that day at that time (`Cycle.cutoff`): shifts and ledger records before the cutoff stay in the billed month, and the held tail of the entry that was split at the cap, with everything after it, counts toward the new cycle (and is backfilled into the open month once its own month is closed)
- **Keep entries whole (opt-in).** Settings → Integrations → Gusto → **Keep entries whole** (`gusto_keep_entries_whole`, off by default; also on the native Advanced tab). No Toggl entry is ever cut in two: the entry that would cross the cap is held back whole with everything after it (`apply_cap(split=False)`; held rows carry `whole`, read "Nov: 14h held back to keep entries whole (0.5h under the 132h cap)" and do not alert, since the room left is deliberate). **Push surplus to Gusto** still sends the held entries whole
- **Backfill onto unworked days (opt-in).** Settings → Integrations → Gusto → **Put closed-month hours on unworked days** (`gusto_backfill_unworked_days`; off by default; a value saved under the earlier name `gusto_weekend_backfill` is carried over on load; also on the native window's Advanced tab). Work after the last bill whose month is past its Gusto cutoff (`month_closed`: 15:00 on its last business day) is not pushed on its real date: it goes onto the first open month's unworked days (`mark_backfill` / `backfill_days` / `place_backfill`). An unworked day is any day, weekday or weekend, with no Gusto shift and no Toggl time on the project, from the open month's 1st through yesterday, including days after the push window's end (the run reads Toggl through yesterday for this, still 1 call, but only pushes entries inside its window); a weekend worked on an outage is therefore left alone. **One work day goes to one unworked day**: the oldest work day takes the earliest unworked day, and so on, with all of its entries, whatever they total; an entry is never cut across days and there are no hours-per-day settings. Only when there are more work days than unworked days do days **double up, breadth first**: the remaining work days go round the unworked days again in order, one each, so every day has a second before any has a third. A day never holds more than fits in one day (`BACKFILL_MAX_DAY_MINUTES`, 23h59); what fits nowhere waits for the next run ("5h waiting for an unworked day"). Each used day becomes **one** Gusto shift from 09:00 whose note lists the work it covers, one `FOR M/D: <the entry's note>` per line with a blank line between (the format users type by hand; a lost ledger adopts them, and a combined shift for every entry it names, `matched_by: "combined"`). It counts in the cap period of the day it lands on, except when the work was billed before the current cycle began: a shift can be dated after the cutoff and still hold work from the last bill, and then it counts in the month the work was done and uses none of the new cycle's cap (`_billed_backfill`, applied to both the ledger tally and Gusto's own shifts). Ledger records keep the Toggl times (drift checks) plus `matched_by: "backfill"`, `shift_ids`, `shift_days`, `shift_minutes` (this entry's minutes in the shift, since entries can share one) and `bucket_day`. Each run checks every backfill shift still holds what the app put there: one deleted or changed in Gusto is flagged (`backfill_mismatch`: "the backfill shift has 0h in Gusto, the app put 8h there"), never re-added. **Preview next push** (Settings → Integrations → Gusto, next to `Log in to Gusto`; action `settings:gusto_preview`) runs that same dry run from the app with the saved settings and shows its output in the card (`gusto_sync.preview_lines`, shared with the CLI): it reads Gusto in its visible window, writes nothing to Gusto or the ledger, costs 1 fresh Toggl call like a push, and is refused while a push is running. The dry run first prints the days it looked at ("unworked (used earliest first): Nov 1, Nov 7 …" and the days skipped as worked, by reason: Toggl time or Gusto shift), then one list in date order: each backfill shift on the day and time it will land (`[backfill of Fri Oct 23]`, with its note lines), shifts on their real dates, and every entry that is not going to Gusto, tagged `[waiting for an unworked day]` or `[held back, not pushed]`; summaries add "Xh of it backfilled onto unworked days (closed-month work)"
- **Hours in Gusto, always shown:** under the Gusto project's monthly bar the dashboard shows "↳ Gusto: 14.5h of 30h pushed for Nov · as of Mon Nov 16, 9:00 AM" (orange, with the held line, while hours are held); Settings shows the same line. It sums the ledger for the current month, so it is as of the last successful push, not a live read (use `get_gusto_hours` for that)
- **Shifts entered by hand count.** A Toggl entry the user already put in Gusto by hand is adopted, never pushed again, even when the typed times differ from Toggl (`_hand_entered_cover`): a shift on the entry's day with the entry's note, or shifts on any later day (up to 92 days) noted `FOR M/D: <the entry's note>` for overflow work logged on another day (`overflow_target`; case-insensitive; one entry may be spread over several such shifts, and entries sharing a day and note share them). The ledger records them with `matched_by` (`note`, `overflow` or `shared`) and their `shift_ids`, so no other entry can claim them. When the hand-entered length differs from Toggl by more than a minute the run reports a `hand_entered_mismatch` issue (Settings card, result card, orange badge) and still pushes nothing. Every run re-checks adopted entries in the lookback window against Gusto's current shifts (`covered_mismatches`; shift dates are kept in `shift_days`), so the flag stays until the lengths agree, and a hand-entered shift later deleted in Gusto counts as 0h and is flagged too; `compare_hours` (`get_gusto_hours`) only pairs such shifts when the lengths agree, so a difference stays visible on both sides
- **The cap counts all of Gusto.** Each run lists the Gusto shifts of the whole months its window touches, and a month's used hours are whichever is more: the ledger's, or every shift Gusto has that month (`gusto_hours_by_month`), so hours entered by hand also fill the cap and a push never tops a month up past it
- **Billable entries only.** Non-billable entries are never pushed. One marked non-billable after it was pushed is flagged like an edit ("marked non-billable in Toggl"), never removed from Gusto
- First run pushes only the target week unless `gusto_sync_start_date` sets an earlier floor; a floor in the future means there is nothing to push yet
- **Always fresh Toggl data.** Past days are cached forever once fetched, so a cached day can be missing hours logged after it was fetched. The push therefore fetches its whole window straight from Toggl (`toggl_data.fetch_entries_fresh`, which also refreshes the day shards) and fails the run on a rate limit or network error instead of pushing from stale or empty data
- **The result names the days the shifts are on.** The notification, result card and Settings line read "Pushed 15 shifts (13.25h) on Dec 1–Dec 6 · 1.5h of it is Nov 25–Nov 30 work, put on unworked days (its month is closed)": the first to last date of the shifts actually added (`pushed_days`), then, for backfilled hours, the dates the work was done. The window a run looks at (35 days back, or the cycle start) is only named when nothing was pushed ("Nothing new to push for Nov 2–Dec 6")
- **One push at a time.** Real pushes hold a cross-process file lock (`gusto_sync.lock`) and load/save the ledger inside it, so the app's Monday run and a CLI `run` cannot both push the same entries
- If Gusto's reply to a write is unusable, the day's shifts are re-read and a matching shift is adopted rather than reported as refused, so the next run cannot add it twice. Matching uses clock-in/out times, falling back to day + duration + note when Gusto omits them
- Drift compares instants, not strings, so changing the Mac's time zone does not flag pushed entries
- Settings card shows the next cutoff and payday ("Hours due Fri Oct 30 by 3 PM · payday Mon Nov 2"): hours are due by 15:00 on the month's last business day; payday is the first business day after the month ends (both skip weekends and US federal holidays). The Push to Gusto row reads "Month's hours due today by 3 PM" on the cutoff day until it is pushed
- Preferences: `gusto_sync_enabled`, `gusto_project`, `gusto_company_slug` (set by login), `gusto_sync_start_date` (optional), `gusto_backfill_unworked_days`, `gusto_keep_entries_whole`. Also on the fallback AppKit window's Advanced tab (enable + project)
- CLI: `python gusto_sync.py login | dry-run | run [--start YYYY-MM-DD --end YYYY-MM-DD]`; `dry-run` lists what would be pushed and writes nothing
- Implemented in `gusto_client.py` (Chrome session, GraphQL calls) and `gusto_sync.py` (schedule, planning, ledger, payday, status). Dependency: `playwright` Python package (drives the installed Chrome; no `playwright install`)
- API call cost:
  - Toggl: 1 call per run (the window is fetched fresh, never from cache)
  - Gusto: 1 REST call (tracker id) + 1 GraphQL read for the window, then per new shift 1 read + 1 `addHours` write
- **Agent read (`get_gusto_hours`, MCP):** reads the timesheet live through the same Chrome window (0 Toggl calls; Gusto: 1 REST + 1 GraphQL read), never writes. The comparison first matches each entry to the Gusto shift ids the push ledger recorded for it (exact: the shift must still have the recorded times and the Toggl entry its pushed times), then falls back to matching by times. So an entry split at the cap matches its pushed part, and the unpushed tail is listed under `held_over_cap` (`held_over_cap_hours`) instead of `toggl_only`/`gusto_only`; a shift edited in Gusto by hand or an entry changed in Toggl since is still reported as a mismatch. The Toggl side of its comparison is cache-only and stops at today (`comparison.toggl_through`; later days have no finished hours and are never cached); a cache miss drops the comparison but still returns Gusto's hours. It takes the push's `gusto_sync.lock` so it can never drive the window mid-push (a running push makes it return "try again in a minute"; a push that finds the read holding the lock simply retries on its next tick). If Gusto wants a login it waits 2 minutes for the passkey, then returns a "log in to Gusto" error

### Upwork Push (manual time, filled by a browser extension)
- For Toggl projects linked to an Upwork hourly contract (the Upwork contract id column in Project Mapping, `upwork_contracts`). Upwork has no API for adding time and its policy forbids tools that drive the site, so the app never touches Upwork itself: it works out the manual-time entries and a companion browser extension (`upwork_extension/`, one Manifest V3 build for Chrome and Firefox-based browsers such as Zen) fills Upwork's **Add manual time** form. The user checks each one and clicks **Save**; the extension never saves
- **Planning** (`upwork_push.plan`, pure and unit tested):
  - Upwork weeks run Monday–Sunday **UTC** and lock the following **Monday 12:00 UTC** (7 AM Eastern in winter). Only weeks that are still open are planned
  - Finished, billable entries of the project; non-billable entries, other projects and a running timer are left out
  - Same-day entries 5 minutes apart or closer merge into one block; the gap is not billed; memos are the descriptions joined with `; `, cut to Upwork's 140 characters (default "Logged from Toggl")
  - Minutes per block are floor-to-10 of the week's running Toggl total minus what is already allocated, so **a week never exceeds Toggl** and lone 15-minute entries come out 10, 20, 10, 20; leftovers carry to the next block
  - Starts snap to the nearest 10-minute mark and never overlap the previous segment that day; a segment always ends by 11:50 PM on its own day
- **Ledger** (`~/Library/Application Support/TogglMenuBar/upwork_push_state.json`): the extension reports each Save and the segment is recorded with its Toggl entry ids, so it is never offered again (matched by any shared entry id, so re-merging blocks cannot double-offer). **Add-only**: nothing ever edits or deletes Upwork time. **Drift is flagged, not fixed**: an entry changed in Toggl after it was added, one deleted or made non-billable, or a week where Upwork now has more than Toggl is listed for the user to fix in Upwork by hand; extra Toggl time on an added block carries into the next segment
- **Dashboard**:
  - `Export/Invoice → Push to Upwork` (replaces "Open Upwork Diary") shows "2h 10m to add · locks Mon 7:00 AM" / "Up to date" / "Set up"; the orange dot on `Export/Invoice` also lights while Upwork time is waiting or something needs attention
  - The project list puts **Upwork-linked projects first**, each with its time to add; unlinked ones keep `Needs contract` and the inline contract-id form
  - Clicking a linked project opens its work diary (in `upwork_browser`, default Google Chrome) on the first day with time to add, where the extension takes over
  - Every linked project's monthly row has a sub-line: "↳ Upwork: 2h 10m to add before Mon 7:00 AM · 30m added this week" (orange while waiting), "Upwork: all 2h added this week", or "nothing to add this week"
- **First-time setup** walks through installing the extension inside the same menu, following `upwork_browser`. Chrome-based: open the extensions page and turn on Developer mode, **Load unpacked** with the folder (a "Show folder" button). Firefox-based (`upwork_push.is_gecko`: Zen, Firefox, LibreWolf, Floorp, Waterfox): open `about:debugging#/runtime/this-firefox` (button plus Copy address) and **Load Temporary Add-on…** with `manifest.json`; release Firefox builds refuse unsigned add-ons, so it lasts until the browser quits. `sign_upwork_extension.py` has Mozilla sign it as an unlisted (self-distributed, never published) add-on through the addons.mozilla.org API: standard library only, JWT from API credentials kept in the macOS Keychain (`amo-jwt-issuer` / `amo-jwt-secret`, never on disk or printed), signed `.xpi` saved to `dist/` (gitignored) for a permanent install. The manifest declares `data_collection_permissions: none` (it only talks to 127.0.0.1). Firefox-based browsers also need the two site permissions turned on in `about:addons` → the extension → Permissions, since a temporary add-on gets none at install. Then click the extension and paste the **pairing code** shown there; Connect also asks for access to Upwork and the bridge, which Firefox-based browsers may not grant at install. It shows "✓ Extension paired · last seen …" once the extension has called the app with the code. Pairing is tracked honestly (`upwork_push.pairing_state`): an extension without a valid code (fresh install, reinstalled, storage cleared) calls `GET /hello` (no code; requires an `X-FT-Hello: 1` header, so web pages would need a CORS preflight, which only extension origins pass), and if that is newer than the last paired call the app shows "Extension installed but not paired" (Settings, setup steps, `Push to Upwork` meta "Pair the extension") and Push to Upwork opens the setup steps again. Settings → Integrations → Upwork shows the pairing code with a Copy button, and the panel on the work diary has its own pairing field when the extension isn't paired, so the toolbar popup is optional. Settings → Integrations → **Upwork** shows the linked projects, the extension status, the reminder toggle and the browser
- **Reminders** (`upwork_reminders_enabled`, default on): a macOS notification on **Friday 4 PM** and **Sunday 6 PM** (local) of each Upwork week while time is still waiting, once per slot; a slot missed while the Mac slept fires on wake as long as the week has not locked
- **Bridge** (`upwork_bridge.py`): an HTTP server inside the menu bar app on `127.0.0.1:47619` only. Every request needs the pairing code in `X-FT-Token`. CORS headers (and answers to OPTIONS preflights) go only to browser-extension origins (`chrome-extension://`, `moz-extension://`), because Firefox-based browsers apply CORS to an extension's own requests; web pages get none, so they cannot read it. `GET /ping`, `GET /upwork/queue?contract=<id>` (segments still to add), `POST /upwork/added {contract, key}`
- **Agents**: projects linked to an Upwork contract bill in **10-minute steps**, every other project in 15. `get_project_rules` returns `billing_step_minutes` and a plain-English rule; `log_time` / `update_entry` previews carry a `step_warning` when a duration doesn't fit; `get_upwork_push` lists the open weeks' segments (added or not), lock times and drift issues so an agent can remind the user or compare with Upwork's own timesheet
- API call cost:
  - Toggl: 0 calls for the dashboard line, badge, reminders and `get_upwork_push` (day cache). Opening the diary to fill entries costs **1 call** (fresh read of the open weeks, since past days are cached forever and could miss a late entry), shared for 5 minutes across the extension's queue and "added" requests
  - Upwork: 0 app-side calls; the extension only fills the form in the user's own logged-in page

### Natural-Language Time Logging (optional, bring-your-own OpenAI key)
- Lets the user type shorthand — "put 1 hour of Globex retainer at 9am for the past 2 days, no note" — and have it turned into proposed Toggl entries
- **Nothing is written without confirmation.** The parse produces a *proposal* (one row per entry, e.g. "mon aug 3, 9:00am · 1.00h · Globex - Retainer"), which the user applies or cancels
- Also classifies read questions ("how many hours on Acme this month?") into a local date-range query answered from the existing entry cache — **zero Toggl API calls**. The answer lists the total, a per-project breakdown, and per-entry rows (time range, project, note) for ranges of 7 days or less; longer ranges (max 92 days) get day totals only
- **Follow-ups**: the last 8 transcript turns are sent with each command, proposals spelled out with absolute dates and whether they were applied, so "round to the half hour mark" or "actually that was yesterday" refines the previous proposal into a new, complete one instead of reading as a command with no subject
- **Entry point**: a one-line input pinned to the top of the dashboard, shown only when an OpenAI key is configured (the absent key is the feature's off switch, so there is no separate preference). Submitting routes to a dedicated **Assistant view** — transcript, proposal cards, back arrow — so a long conversation never resizes the content-sized popover
- **Proposal cards** list one row per entry with date, time range, project, duration, and note. Rows that overlap time already in Toggl render unchecked, highlighted, and labelled "Overlaps time already logged"; clean rows stay checked. Apply writes only the checked rows, so re-running "the past 2 days" cannot silently double-log while genuinely overlapping work stays possible
- Applying invalidates the affected day caches (`invalidate_entry_days`) and triggers a dashboard refresh, so totals update immediately. Partial failures report how many entries actually landed, and a failed proposal stays retryable
- **Threading**: the OpenAI call and the Toggl writes on apply both run on a worker thread (`background_work.py`) so the menu bar stays responsive, with completions delivered back via `NSOperationQueue.mainQueue()`. A generation token discards replies from superseded commands. While writes are in flight the card shows "Logging to Toggl…" with its rows disabled, and repeat clicks are ignored
- Transcript text is selectable (the rest of the popover is not) so answers can be copied out
- Transcript state lives in Python (`assistant.py`), not the DOM, because `loadHTML_` reloads the document on every dashboard refresh and would otherwise wipe an in-progress conversation. Capped at 40 turns
- The view applies a proposal **by id**; entry data never travels back across the bridge, so a rendering bug cannot become a wrong time entry
- The utterance is **base64-encoded** across the bridge, which splits raw action strings on `:` and spaces — a note like "note: sprint planning, 2:30 standup" would otherwise be shredded
- Implemented in `nl_time.py` (parsing), `assistant.py` (session/write path), `assistant_view.py` (rendering); the write path reuses the long-standing `toggl_data.create_time_entry`
- Available projects are passed to the model as a JSON-schema **enum**, so it cannot propose a project that does not exist in the workspace. Ambiguous commands return an `unclear` intent asking for what is missing rather than guessing a project
- The model never performs timezone math: it returns a local calendar date plus a local wall-clock time, and `resolve_entries` attaches the machine's local zone to build the aware datetime `create_time_entry` requires
- `find_collisions` flags proposals overlapping an entry already in Toggl, so re-running "the past 2 days" warns instead of silently double-logging
- **Bring-your-own key**: set `OPENAI_API_KEY` in Settings → Integrations (stored in `.env`, never in `preferences.json`). With no key set, the feature is simply unavailable; every other feature is unaffected
- The key is **verified with a live call when saved** (only when it actually changed), so a bad key surfaces in the settings pane rather than mid-command. Errors are distinguished: rejected key (401), no billing credit (`insufficient_quota`), rate limit, and service/network failure each produce a different message
- Uses the OpenAI **Responses** API (`/v1/responses`), not chat/completions: a restricted project key with *Model capabilities: Request* grants Write on `/v1/responses` specifically, so this is the endpoint covered by the scoped key the setup guide tells users to mint
- Model is pinned to `gpt-4.1-mini`, overridable via `OPENAI_MODEL` in `.env`
- **Privacy**: the utterance and the user's Toggl *project names* (often client names) are sent to OpenAI under the user's own account and retention terms. This is stated in the Integrations tab. Nothing is sent unless the feature is used; no other credential leaves the machine
- API call cost:
  - Toggl: 0 calls to parse; **1 POST per entry** on apply (a "past 2 days" command applies 2 entries = 2 calls); read questions cost 0
  - OpenAI: 1 call per command, plus 1 on key save; billed to the user's own account
  - OpenAI calls are deliberately **not** recorded in the Toggl audit log, which stays Toggl-only so the documented Toggl call counts remain accurate

### Agent access (MCP server)
- `mcp_server.py` is a stdio [MCP](https://modelcontextprotocol.io) server that lets coding agents (Claude Code, Codex, any MCP host) read the same numbers the dashboard shows. Setup guide: `docs/mcp-agents.md`; design: `docs/mcp-server-plan.md`
- **Reads are read-only and free.** The `get_*` tools never write and never call Toggl. `get_gusto_hours` is the one read that leaves the machine (it reads Gusto, see below)
- **Never calls Toggl.** The server runs the data layer in **cache-only mode** (`FREELANCE_TRACKER_CACHE_ONLY=1` → `toggl_data.CACHE_ONLY`): it reads the shared day-shard cache and projects cache as-is, serves a stale today shard rather than refetching, and raises `CacheMissError` ("open the dashboard or press Refresh Now") only for a day that has never been cached. Every response carries `data_as_of` (oldest shard mtime in the range)
- It calls `calculate_period_earnings` / `calculate_monthly_projection` directly, never `get_monthly_earnings`, so the auto-carryover write never runs from the agent process
- `get_billing_periods` (optional `project`) returns the billing log: each closed period per capped project and `billed_through`, where unbilled time currently starts. It reads a local file only (0 Toggl calls, nothing to miss in cache-only mode). Read only: periods are closed in the dashboard, never by an agent. With `mcp_anonymize` on, notes and references are left out
- Tools: `get_overview` (today / week / month + projection summary), `get_month_status` (per-project pacing on billable hours, with `billable_hours` / `non_billable_hours` / `total_hours` per project and `month_non_billable_hours` / `month_total_hours`, plus a ranked `attention` list: cap out of reach / way behind → behind → capped cycle ending within 3 business days with hours unfilled → over target → well ahead), `get_projection` (full projection incl. `trace`), `get_project_rules` (definitions, targets, rev share, vacation settings, plus plain-English rules), `get_time_entries` (cached entries between two dates, max 92 days, optional project filter; each entry carries `billable`, with `billable_hours` / `non_billable_hours` totals), `get_data_freshness`, `get_upwork_push` (Upwork manual time still to add for linked projects, see "Upwork Push"), `get_gusto_hours` (Gusto timesheet shifts between two dates, default this month to today, max 92 days, by day, plus `comparison` against the cached Toggl entries of `gusto_project`: `gusto_hours`, `toggl_hours`, `difference_hours`, `toggl_only` entries not in Gusto yet, `gusto_only` shifts no entry matches; non-billable entries are left out of `toggl_hours` and reported as `toggl_non_billable_hours`; matching is `gusto_sync.compare_hours`, the same start/end rule the push uses). One prompt, `progress_checkin`, tells the host model to lead with `attention` and quote hours per remaining business day rather than labels
- Pacing numbers come from `pacing.py`, the same pure module the dashboard now uses for its progress bars (`compute_pacing`): percentage, calendar progress, raw and shrunk pace ratio, band, label, colour, billing-cycle bounds, remaining business days, hours needed, hours per remaining day. Extracted from the dashboard renderer so both surfaces cannot drift
- **Preferences** (Settings → Integrations → **Agents (MCP)** cell, in a new "Agents" group; also two checkboxes on the fallback AppKit window's Advanced tab):
  - `mcp_enabled` (default `false`). Checked on every tool call; when off, every tool returns a "disabled" error, so registering the server with an agent before enabling it is harmless
  - `mcp_anonymize` (default `false`). When on, project names become `Project A`, `Project B`, … and every dollar value is rescaled by one undisclosed constant (same approach as the diagnostics export); plain-English rules are hidden
- The detail pane shows best-effort, read-only detection of existing registrations (`~/.claude.json` and `~/.codex/config.toml`), copy buttons for the Claude Code `claude mcp add` command and the Codex TOML block with real paths filled in, and a **Test server** button that spawns the server on a worker thread (`background_work`) and reports tool count and data freshness. The app never edits agent config files
- stdio owns stdout, so the server redirects `sys.stdout` to stderr before importing project modules (some `print()` on error paths) and hands the real stdout back to the transport
- API call cost: **0 Toggl calls** for every read tool, always. Writes cost exactly 1 call each (see below). Dependency: `mcp>=2.0` (Python SDK)
- Tools carry MCP annotations so a host can style them: the readers are `read_only_hint` (`get_gusto_hours` also `open_world_hint`), `delete_entry` is `destructive_hint`

#### Agent write access (optional, off by default)

Three write tools let an agent change tracked time: `log_time`, `update_entry`, `delete_entry`. Implemented in `mcp_write.py`.

- **Off by default.** Gated behind `mcp_write_enabled` (Settings → Integrations → Agents (MCP) → "Allow agents to log and edit time"), *in addition to* `mcp_enabled`. With it off, every write tool returns a message naming the setting; reads are unaffected
- **Exactly one time entry per call.** None of the three takes a list, a date range, or a count. Changing two entries means two previews and two confirmations. The tool descriptions tell the model not to loop
- **Two-step confirmation, always.** The first call validates arguments, resolves the project, and returns a preview with a one-shot `confirm` token; nothing reaches Toggl. The second call replays the *same* arguments with that token and performs the write. This mirrors the in-app assistant's propose-then-apply contract: the user reads the exact change in the conversation before it happens
  - Tokens are single-use, expire after 10 minutes, and are fingerprinted against the operation plus its arguments — a token issued to delete entry 1 cannot confirm deleting entry 2, and one issued for a 1-hour entry cannot confirm an 8-hour one
  - Tokens live in the server process only, so they never outlive the agent session that created them
- **`log_time`** takes a date, local 24-hour start time, duration in minutes, project name, optional description, and billable flag. The preview flags any existing cached entry the new one would overlap, so re-logging the same block warns instead of silently double-counting
- **`update_entry`** takes an `entry_id` (from `get_time_entries`, which now returns one per entry) plus only the fields to change; everything else keeps its current value. The preview shows before, after, and the specific fields that differ. An update to values the entry already has is a no-op costing 0 calls. Moving an entry to another day relocates it between day shards
- **`delete_entry`** takes an `entry_id` and carries a `destructive_hint` annotation; its preview restates the entry and warns that it cannot be undone from the agent
- **Anonymization and writing are mutually exclusive.** With `mcp_anonymize` on, writes are refused: an agent that sees "Project A" cannot safely be trusted to edit hours on the right client
- **Cache stays coherent without a refetch.** Toggl returns the authoritative entry on create/update, so the affected day shard is *patched in place* (`upsert_cached_entry` / `remove_cached_entry`) rather than invalidated. Invalidating would make the next cache-only read raise `CacheMissError` until the user opened the dashboard. Shards that were never fetched are left alone, so a never-cached day is never misrepresented as complete
- Entry lookup for update/delete reads cached shards only (default window: the last 92 days, narrowed by the optional `on_date`). An id that is not cached returns an actionable message rather than a fetch
- Every write failure — rate limit, network, bad id, expired token — comes back as a tool error the agent can read out, never as an exception that drops the connection
- `toggl_data.delete_time_entry` is the new DELETE path; a 404 counts as success, since the entry is gone either way
- **The menu bar catches up immediately.** The MCP server is its own process, so after a confirmed write it announces the change (`app_notify.notify_data_changed`) and the running app re-reads and re-renders at once, instead of showing a stale 💰 total until its next half-hourly refresh. Two signals, because they fail differently:
  - A macOS **distributed notification** (`com.freelancetracker.dataChanged`), which the app observes and which arrives instantly. This is the one that normally does the work
  - A **marker file** in the cache directory, polled once a minute by `check_external_changes`. It covers a notification that was never delivered (no PyObjC in the writing process, or a dropped post), so the worst case is a minute of staleness rather than thirty
  - Neither costs a Toggl call: the writer already patched the day shard, so the app's re-read is served entirely from disk. Posting is best-effort and never fails a write
  - Only *confirmed* writes announce. Previews, no-op updates, and failed writes stay silent
- API call cost: **1 Toggl call per confirmed write**, 0 for every preview, 0 for a no-op update, 0 for the menu bar refresh that follows. All writes are recorded in the Toggl audit log (`~/Library/Logs/toggl-api-audit.log`) like every other call

---

## Key Benefits

### Productivity
- Instant visibility into daily earnings
- No need to log into Toggl web interface
- Always know where you stand financially
- Motivating real-time feedback

### Financial Planning
- Accurate monthly projections
- Accounts for vacation time
- Project-level hour tracking
- Trend visibility (week/month)

### Efficiency
- Minimal API usage (respects rate limits)
- Smart caching reduces wait times
- Background updates don't block
- Low resource footprint

### Native macOS Experience
- True menu bar integration
- No dock icon clutter
- Standard storage locations
- Auto-start capability
- Clean, native UI

### Developer-Friendly
- Simple JSON configuration
- Comprehensive logging
- Easy management scripts
- Clean, maintainable code
- Well-documented

### Reliability
- Auto-restart on failures
- Graceful error handling
- Offline capability (uses cache)
- Service management built-in

---

**When adding or changing features:**
1. Update this file first
2. Implement the feature
3. Update README.md with user-facing changes
