#!/usr/bin/env python3
"""Freelance Tracker - Menu Bar App

Uses NSPopover (like Claude Usage Tracker) to show a rich dashboard
when clicking the status bar icon.
"""

import objc
import rumps
import subprocess
import os
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote
from toggl_data import (
    get_daily_earnings,
    get_weekly_earnings,
    get_monthly_earnings,
    is_rate_limited,
    force_refresh_entries,
    clear_all_caches,
    estimate_manual_refresh_entry_api_calls,
)
from preferences import CACHE_DIR, load_preferences, save_preferences
from preferences_window import PreferencesWindowController
from update_window import UpdateWindowController
from carryover import get_previous_month_balance
from upwork_work_diary import build_work_diary_url
import gusto_sync
import net_guard
import upwork_bridge
import upwork_push
from background_work import on_main_thread, run_in_background
from billing_reminders import (
    collect_due_reminders,
    load_reminder_state,
    mark_reminder_sent,
    reminder_key,
    reminder_notification,
    save_reminder_state,
)

try:
    from dashboard_panel import DashboardPanelController
    DASHBOARD_IMPORT_ERROR = None
except ModuleNotFoundError as exc:
    if exc.name != "WebKit":
        raise
    DashboardPanelController = None
    DASHBOARD_IMPORT_ERROR = exc

# Hide dock icon - must be set before app creation
from AppKit import NSBundle, NSObject, NSPasteboard, NSPasteboardTypeString
from Foundation import (
    NSDistributedNotificationCenter,
    NSNotificationSuspensionBehaviorDeliverImmediately,
)
from app_notify import NOTIFICATION_NAME, marker_mtime

UPWORK_EXTENSION_DIR = Path(__file__).resolve().parent / "upwork_extension"
UPWORK_FRESH_SECONDS = 300  # one fresh Toggl read covers a run of fills
bundle = NSBundle.mainBundle()
info = bundle.localizedInfoDictionary() or bundle.infoDictionary()
if info:
    info['LSUIElement'] = '1'


def _debug(msg):
    with open('/tmp/freelance_dashboard_debug.log', 'a') as f:
        f.write(f"{datetime.now().isoformat()} {msg}\n")


def create_progress_bar(percent, width=12):
    """Create a Unicode block-based progress bar."""
    filled = min(int(width * percent / 100), width)
    bar = '█' * filled + '░' * (width - filled)
    return f"[{bar}]"


class DataChangedObserver(NSObject):
    """Listens for another process announcing that the cache changed.

    The MCP server writes time entries from its own process and patches the
    day shard; this is how the 💰 total catches up at once instead of at the
    next half-hourly refresh. The re-read is served from the patched cache,
    so it costs no Toggl calls.
    """

    def initWithApp_(self, app):
        self = objc.super(DataChangedObserver, self).init()
        if self is None:
            return None
        self._app = app
        return self

    def dataChanged_(self, notification):
        try:
            info = notification.userInfo() or {}
            _debug(f"data changed externally: {dict(info)}")
            self._app.note_external_change()
        except Exception as exc:
            _debug(f"dataChanged_ failed: {exc}")


class StatusItemClickHandler(NSObject):
    """Handles clicks on the status bar item to toggle the popover."""

    def initWithApp_(self, app):
        self = objc.super(StatusItemClickHandler, self).init()
        if self is None:
            return None
        self._app = app
        return self

    @objc.typedSelector(b'v@:@')
    def togglePopover_(self, sender):
        _debug("togglePopover_ called")
        self._app.toggle_dashboard()


# A popover opened on data older than this reloads behind it. Normally the
# 30-minute timer keeps it fresher; after sleep it may not have fired yet.
STALE_ON_OPEN_SECONDS = 1800


class FreelanceTrackerApp(rumps.App):
    # One background job at a time reads and writes the shared cache files.
    _data_lock = threading.Lock()
    _queued_prepare = None
    _upwork_check_running = False
    _invoice_running = False
    _billing_closing = False

    def __init__(self):
        super(FreelanceTrackerApp, self).__init__(
            "Freelance Tracker",
            "💰 Loading...",
            quit_button=None
        )
        self.last_update = None
        self.prefs_controller = PreferencesWindowController()
        self.update_controller = UpdateWindowController()
        self._click_handler = None
        self._status_item_hooked = False
        self._dashboard_enabled = DashboardPanelController is not None
        self.dashboard = None
        self._billing_reminder_state = load_reminder_state()
        # Seen marker time, so the one-minute poll only fires on a change it
        # has not already handled via the instant notification.
        self._seen_data_change = marker_mtime()
        self._data_observer = None
        self._gusto_running = False
        # A dashboard refresh loading data on a worker thread; a display update
        # asked for meanwhile is replayed once it lands (see update_display_async).
        self._refresh_in_flight = False
        self._display_dirty = False
        # Upwork push: fresh plans served to the extension, memoised briefly so
        # a run of fills costs one Toggl call, not one per page load.
        self._upwork_fresh = (0.0, None)
        self._upwork_lock = threading.Lock()
        self._upwork_bridge = None
        self._start_upwork_bridge()

        if self._dashboard_enabled:
            # Set up dashboard popover with action callbacks
            self.dashboard = DashboardPanelController()
            self.dashboard.set_callbacks({
                'refresh': self._dashboard_refresh,
                'refresh_projects': self._dashboard_refresh_projects,
                'clear_all_caches': self._dashboard_clear_all_caches,
                'open_cache_folder': self._dashboard_open_cache_folder,
                'settings': self._dashboard_preferences,
                'update_app': self._dashboard_update_app,
                'quit': self._dashboard_quit,
                'export_csv': self._dashboard_export_csv,
                'stripe_invoice_prepare': self._dashboard_prepare_stripe_invoice,
                'stripe_invoice_create': self._dashboard_create_stripe_invoice,
                'stripe_invoice_open': self._dashboard_open_stripe_invoice,
                'stripe_invoice_dismiss': self._dashboard_dismiss_stripe_invoice,
                'open_upwork_diary': self._dashboard_open_upwork_diary,
                'save_upwork_contract': self._dashboard_save_upwork_contract,
                'copy_text': self._dashboard_copy_text,
                'copy_diagnostics': self._dashboard_copy_diagnostics,
                # In-popover settings view (settings:<name> bridge messages)
                'settings:save': self._dashboard_settings_save,
                'settings:test_notification': self._dashboard_settings_test_notification,
                'settings:open_audit_log': self._dashboard_settings_open_audit_log,
                'settings:open_gcal_settings': self._dashboard_settings_open_gcal_settings,
                'settings:open_openai_settings': self._dashboard_settings_open_openai_settings,
                'settings:refresh_stripe': self._dashboard_settings_refresh_stripe,
                'settings:test_mcp': self._dashboard_settings_test_mcp,
                'settings:gusto_login': self._dashboard_settings_gusto_login,
                'settings:gusto_preview': self._dashboard_settings_gusto_preview,
                'gusto_push': self._dashboard_gusto_push,
                'gusto_push_surplus': self._dashboard_gusto_push_surplus,
                'gusto_dismiss': self._dashboard_gusto_dismiss,
                'billing:open': self._dashboard_billing_preview,
                'billing:preview': self._dashboard_billing_preview,
                'billing:confirm': self._dashboard_billing_confirm,
                'billing:dismiss': self._dashboard_billing_dismiss,
                'upwork_push': self._dashboard_upwork_push,
                'upwork_setup_extensions': self._dashboard_upwork_setup_extensions,
                'upwork_setup_folder': self._dashboard_upwork_setup_folder,
                'assistant_ask': self._dashboard_assistant_ask,
                'assistant_apply': self._dashboard_assistant_apply,
                'assistant_clear': self._dashboard_assistant_clear,
            })
        else:
            _debug(f"Dashboard disabled: missing optional dependency ({DASHBOARD_IMPORT_ERROR})")

        try:
            # Last billed dates set before the billing log existed become its first records.
            import billing_log
            billing_log.reconcile(load_preferences())
        except Exception as exc:
            _debug(f"billing log reconcile failed: {exc}")

        self.update_display()

    def _start_data_change_observer(self):
        """Subscribe to cross-process cache-change announcements."""
        try:
            self._data_observer = DataChangedObserver.alloc().initWithApp_(self)
            NSDistributedNotificationCenter.defaultCenter().addObserver_selector_name_object_suspensionBehavior_(
                self._data_observer,
                "dataChanged:",
                NOTIFICATION_NAME,
                None,
                NSNotificationSuspensionBehaviorDeliverImmediately,
            )
        except Exception as exc:
            _debug(f"data change observer failed to start: {exc}")

    def note_external_change(self):
        """Another process changed the cache: re-read it and update the title."""
        self._seen_data_change = marker_mtime()
        self.update_display()

    def _hook_status_item(self):
        """Replace the default menu with a click handler that shows the NSPopover."""
        if not self._dashboard_enabled or self._status_item_hooked:
            return

        try:
            nsstatusitem = self._nsapp.nsstatusitem

            # Remove the rumps menu - we'll use the popover instead
            nsstatusitem.setMenu_(None)

            # Set the button's target/action to our handler
            self._click_handler = StatusItemClickHandler.alloc().initWithApp_(self)
            button = nsstatusitem.button()
            button.setTarget_(self._click_handler)
            button.setAction_(self._click_handler.togglePopover_)
            # Must explicitly set which mouse events trigger the action
            button.sendActionOn_(1 << 1)  # NSLeftMouseDownMask

            self._status_item_hooked = True
            _debug(f"Popover hooked to status item. action={button.action()}, target={button.target()}")
        except Exception as e:
            _debug(f"Failed to hook status item: {e}")
            import traceback
            _debug(traceback.format_exc())

    def toggle_dashboard(self):
        """Toggle the dashboard popover relative to the status item button."""
        if not self._dashboard_enabled or self.dashboard is None:
            return
        try:
            button = self._nsapp.nsstatusitem.button()
            _debug(f"toggle_dashboard: button={button}")
            self.dashboard.toggle(status_item_button=button)
            self._reload_if_stale()
        except Exception as e:
            _debug(f"toggle_dashboard error: {e}")
            import traceback
            _debug(traceback.format_exc())

    def _reload_if_stale(self):
        """Just opened on old numbers: they show at once, newer ones follow."""
        popover = self.dashboard.popover
        if popover is None or not popover.isShown() or self.last_update is None:
            return
        if (datetime.now() - self.last_update).total_seconds() > STALE_ON_OPEN_SECONDS:
            self.update_display_async()

    def _run_data_job(self, work, done, failed, name):
        """Run `work` on a worker thread, one data job at a time (see net_guard:
        nothing on the main thread may touch the network)."""
        def locked():
            with self._data_lock:
                return work()

        run_in_background(locked, done, failed, name=name)

    def _dashboard_refresh(self):
        """Called from dashboard Refresh button — update in-place, don't dismiss.

        Loads on a worker thread (Toggl entries and the days-off calendar can
        take seconds) while the button shows a spinner.
        """
        self.update_display_async(force=True)

    def _dashboard_refresh_projects(self):
        """Called from dashboard Projects button — refresh project cache and update in-place."""
        self.refresh_projects(None)

    def _dashboard_clear_all_caches(self):
        """Called from dashboard cache-clear action — wipe caches and repopulate current data."""
        self.update_display_async(prepare=clear_all_caches)

    def _dashboard_open_cache_folder(self):
        """Called from dashboard cache action — reveal the cache folder in Finder."""
        subprocess.run(["open", str(CACHE_DIR)], check=False)

    def _dashboard_preferences(self):
        """Legacy callback for the dashboard Settings action.

        The dashboard now switches to an in-popover settings view, so this
        callback is no longer invoked from the popover. Kept as an emergency
        fallback (and still used by the rumps `Edit Preferences` item).
        """
        if self.dashboard is not None:
            self.dashboard.hide()
        self.prefs_controller.show_window()

    def _dashboard_settings_save(self, payload):
        """Save settings payload from the in-popover settings view.

        Phase 1: empty payload, no-op ack. Real save assembly lives in
        `settings_handler.apply_settings_save` once fields are wired in
        Phase 2+.
        """
        from settings_handler import apply_settings_save

        def done(result):
            if self.dashboard is None:
                return
            self.dashboard.settings_ack(result)
            # Went back to the dashboard before the save landed (a new OpenAI
            # key is checked online): show the new settings there too.
            if self.dashboard._view == "dashboard":
                self.update_display()

        def failed(exc):
            _debug(f"settings_save failed: {exc}")
            done({"ok": False, "errors": [f"Save failed: {exc}"]})

        run_in_background(lambda: apply_settings_save(payload or {}), done, failed,
                          name="settings-save")
        # Do NOT call self.update_display() here: it reloads the popover HTML
        # and wipes the "Saved ✓" flash. The dashboard picks up the new
        # preferences on the next auto-refresh cycle, and also refreshes
        # immediately when the user navigates back to the dashboard view.

    def _dashboard_settings_test_notification(self):
        """Post a sample billing-reminder notification."""
        from billing_reminders import reminder_notification
        title, subtitle, message = reminder_notification({
            "project_name": "Example Project",
            "task": "invoice",
        })
        try:
            rumps.notification(title, subtitle, message)
        except Exception as exc:
            _debug(f"test notification failed: {exc}")

    def _dashboard_settings_open_audit_log(self):
        """Open the Toggl API audit log via Terminal."""
        from pathlib import Path
        log_path = Path.home() / "Library" / "Logs" / "toggl-api-audit.log"
        applescript = f'''
        tell application "Terminal"
            activate
            do script "tail -f {log_path}"
        end tell
        '''
        try:
            subprocess.run(["osascript", "-e", applescript], check=False)
        except Exception as exc:
            _debug(f"open_audit_log failed: {exc}")

    def _dashboard_settings_open_gcal_settings(self):
        """Open Google Calendar's settings page (secret iCal URL lives under
        the specific calendar's "Integrate calendar" section)."""
        try:
            subprocess.run(
                ["open", "https://calendar.google.com/calendar/u/0/r/settings"],
                check=False,
            )
        except Exception as exc:
            _debug(f"open_gcal_settings failed: {exc}")

    def _dashboard_settings_open_openai_settings(self):
        """Open the OpenAI API keys page so the user can mint a scoped key."""
        try:
            subprocess.run(
                ["open", "https://platform.openai.com/api-keys"],
                check=False,
            )
        except Exception as exc:
            _debug(f"open_openai_settings failed: {exc}")

    def _dashboard_settings_refresh_stripe(self, payload):
        """Refresh the Stripe customer list using the supplied API key."""
        from stripe_invoice import list_customers

        api_key = (payload or {}).get("api_key") or ""

        def done(customers):
            if self.dashboard is not None:
                self.dashboard.settings_ack({
                    "type": "stripe_customers",
                    "ok": True,
                    "customers": [
                        {"id": c.get("id", ""), "display_name": c.get("display_name") or c.get("id", "")}
                        for c in customers
                    ],
                })

        def failed(exc):
            _debug(f"refresh_stripe failed: {exc}")
            done([])

        run_in_background(lambda: list_customers(api_key=api_key), done, failed,
                          name="stripe-customers")

    def _dashboard_settings_test_mcp(self):
        """Spawn mcp_server.py and do an initialize + tools/list round trip.

        Runs on a worker thread (same pattern as the OpenAI key check) so the
        menu bar stays responsive; the reply goes back to the settings view.
        """
        from background_work import run_in_background
        from mcp_support import probe_server

        def done(result):
            if self.dashboard is not None:
                self.dashboard.settings_ack({"type": "mcp_test", **result})

        def failed(exc):
            _debug(f"test_mcp failed: {exc}")
            if self.dashboard is not None:
                self.dashboard.settings_ack({"type": "mcp_test", "ok": False, "error": str(exc)})

        run_in_background(probe_server, done, failed, name="mcp-test")

    # --- Gusto sync -------------------------------------------------------

    def _refresh_gusto_status(self, rerender=True):
        """Recompute the Export/Invoice badge and Push to Gusto row."""
        if self.dashboard is None:
            return
        prefs = load_preferences()
        status = (
            gusto_sync.status_view(prefs, gusto_sync.load_state(), running=self._gusto_running)
            if gusto_sync.is_configured(prefs) else None
        )
        self.dashboard.set_gusto_status(status)
        if rerender:
            self.dashboard.refresh_contents()

    def _start_gusto_sync(self, manual, deadline=False, allow_surplus=False):
        """Push Toggl hours to Gusto on a worker thread.

        Manual pushes (Export/Invoice -> Push to Gusto) cover every finished
        day up to yesterday (through today on the month's deadline day) and
        show a result card; the Monday run covers the scheduled window and
        only notifies. A month-end `deadline` run ("early" the business day
        before the cutoff, "cutoff" on it) covers through today and notifies
        its result; cutoff-day failures notify every time, since the cutoff
        is hours away. Gusto runs in its own
        visible Chrome window, which is left open afterwards.

        Hours past the project's monthly cap are held back and alerted on;
        only a manual `allow_surplus` push (Push surplus to Gusto) sends them.
        """
        if self._gusto_running:
            return
        prefs = load_preferences()
        if not gusto_sync.is_configured(prefs):
            return
        from background_work import on_main_thread, run_in_background
        import gusto_client

        state = gusto_sync.load_state()
        now = datetime.now()
        first_day_pref = prefs.get('gusto_sync_start_date') or ''
        first_day = datetime.strptime(first_day_pref, "%Y-%m-%d").date() if first_day_pref else None
        cycle = gusto_sync.billing_cycle(prefs)
        cycle_start = cycle[0] if cycle else None
        if manual:
            window = gusto_sync.manual_window(now, state, first_day, cycle_start)
        elif deadline:
            window = gusto_sync.deadline_window(now, state, first_day, cycle_start)
        else:
            window = None
        month_end = gusto_sync.month_end_push_kind(now.date()) if deadline else None
        self._gusto_running = True
        if manual and self.dashboard is not None:
            start, end = window
            self.dashboard.set_gusto_card({
                "status": "running",
                "title": "Pushing surplus to Gusto…" if allow_surplus else "Pushing to Gusto…",
                "detail": f"{prefs.get('gusto_project')} · {start.strftime('%b %-d')}–{end.strftime('%b %-d')}",
            })
        self._refresh_gusto_status()

        def notify_login():
            on_main_thread(lambda: rumps.notification(
                "Gusto", "Approve your passkey",
                "Log in to Gusto in the Chrome window to push your hours.",
            ))

        def session_factory(slug):
            return gusto_client.open_session(slug, on_login_needed=notify_login)

        prior_error = state.get("last_error")

        def work():
            # Locked across processes; the ledger is re-read inside the lock.
            return gusto_sync.run_locked(
                prefs, now=now, window=window, session_factory=session_factory,
                allow_surplus=allow_surplus,
            )

        def done(result):
            _new_state, summary = result
            self._gusto_running = False
            text = gusto_sync.describe_result(summary)
            kind = "manual" if manual else f"month-end ({month_end})" if deadline else "weekly"
            _debug(f"Gusto sync ({kind}): {text}")
            # A weekly run only notifies about an error the first time it
            # appears; retries of the same failure stay quiet. Month-end
            # retries always notify: the cutoff is hours away.
            new_error = summary.get("error") and (
                manual or month_end == "cutoff" or summary["error"] != prior_error
            )
            if summary.get("busy") and not manual:
                pass
            elif new_error:
                rumps.notification(
                    "Gusto", "Needs your passkey" if summary.get("login_required") else "Push failed",
                    (f"Month-end hours are due by {gusto_sync._hour_label(gusto_sync.DEADLINE_HOUR)} today. "
                     if month_end == "cutoff" else "") + f"{text} Use Export/Invoice → Push to Gusto to retry.",
                )
            elif deadline:
                rumps.notification(
                    "Gusto",
                    "Month-end hours submitted" if month_end == "cutoff"
                    else "Month so far submitted (cutoff is tomorrow)",
                    text,
                )
            elif not manual and gusto_sync.held_needs_attention(summary.get("held")):
                rumps.notification(
                    "Gusto", f"{prefs.get('gusto_project') or ''}: over the monthly cap",
                    f"{text}. Move the extra hours to next month in Toggl, "
                    "or use Export/Invoice → Push surplus to Gusto.",
                )
            elif not manual and (summary.get("pushed") or summary.get("issues")):
                rumps.notification("Gusto", prefs.get('gusto_project') or "", text)
            if manual and self.dashboard is not None:
                self.dashboard.set_gusto_card({
                    "status": "error" if summary.get("error") else "success",
                    "title": "Gusto push failed" if summary.get("error") else "Pushed to Gusto",
                    "detail": text,
                    "issues": [issue["message"] for issue in summary.get("issues") or []],
                    "held": bool(summary.get("held")),
                })
            self._refresh_gusto_status()

        def failed(exc):
            self._gusto_running = False
            _debug(f"Gusto sync crashed: {exc}")
            if manual and self.dashboard is not None:
                self.dashboard.set_gusto_card({
                    "status": "error", "title": "Gusto push failed", "detail": str(exc),
                })
            self._refresh_gusto_status()

        run_in_background(work, done, failed, name="gusto-sync")

    def _dashboard_gusto_push(self):
        self._start_gusto_sync(manual=True)

    def _dashboard_gusto_push_surplus(self):
        self._start_gusto_sync(manual=True, allow_surplus=True)

    def _dashboard_gusto_dismiss(self):
        if self.dashboard is not None:
            self.dashboard.set_gusto_card(None)
            self.dashboard.refresh_contents()

    # --- Billing periods ---------------------------------------------------

    def _billing_card(self, prefs, project_name, cutoff=None, replace_last=False,
                      destination=None, note=""):
        """The "Mark billed" overlay's state: a preview plus the period history."""
        import billing_close
        import billing_log

        latest = billing_log.latest_period(project_name)
        view = billing_close.preview(prefs, project_name, cutoff=cutoff or None,
                                     replace_last=replace_last)
        start = billing_log.parse_ts(view["start"])
        card = dict(view)
        card["start_label"] = (start.strftime("%a %b %-d, %-I:%M %p") if billing_log.is_midday(start)
                               else start.strftime("%a %b %-d"))
        card["summary"] = billing_close.summary_line(view)
        card["destination"] = destination or view["destination"]
        card["note"] = note or ""
        card["can_replace"] = bool(latest and latest.get("start"))
        card["last_period"] = billing_log.describe_period(latest) if latest else ""
        card["history"] = [billing_log.describe_period(r)
                           for r in reversed(billing_log.periods(project_name)[-6:])]
        if view["over_cap_hours"] and (prefs.get("gusto_project") or "").strip() == project_name:
            card["gusto_note"] = (
                "Gusto stops at the cap. To put the extra hours in Gusto, use Export/Invoice \u2192 "
                "Push surplus to Gusto before the month's deadline; it sends every held hour, "
                "not only those up to this cutoff."
            )
        return card

    def _dashboard_billing_preview(self, payload):
        """Open the "Mark billed" overlay, or recompute it for an edited cutoff."""
        if self.dashboard is None:
            return
        import billing_close

        project_name = str(payload.get("project") or "")
        self._billing_request = request = object()

        def work():
            return self._billing_card(
                load_preferences(), project_name, cutoff=payload.get("cutoff"),
                replace_last=bool(payload.get("replace_last")),
                destination=payload.get("destination"), note=str(payload.get("note") or ""))

        def done(card):
            # Dismissed, or edited again, while this one was being worked out.
            if self._billing_request is not request:
                return
            self.dashboard.set_billing_card(card)
            self.dashboard.refresh_contents()

        def failed(exc):
            _debug(f"billing preview failed for {project_name}: {exc}")
            message = str(exc) if isinstance(exc, billing_close.CloseError) else f"Could not read the hours: {exc}"
            done({"project": project_name, "fatal": message})

        self._run_data_job(work, done, failed, name="billing-preview")

    def _dashboard_billing_confirm(self, payload):
        """Close the period: append it to the billing log and move the last billed date."""
        if self.dashboard is None or self._billing_closing:
            return  # a second click must not close the period twice
        import billing_close
        import billing_log

        project_name = str(payload.get("project") or "")
        self._billing_closing = True
        self._billing_request = None

        def work():
            prefs = load_preferences()
            record = billing_close.close(
                prefs, project_name, payload.get("cutoff") or None,
                destination=payload.get("destination") or None,
                note=str(payload.get("note") or ""),
                replace_last=bool(payload.get("replace_last")))
            save_preferences(prefs)
            return record

        def done(record):
            self._billing_closing = False
            self.dashboard.set_billing_card({
                "project": project_name, "done": True,
                "message": billing_log.describe_period(record),
            })
            self.dashboard.refresh_contents()
            self.update_display()

        def failed(exc):
            self._billing_closing = False
            if isinstance(exc, billing_close.CloseError):
                _debug(f"billing close refused for {project_name}: {exc}")
                self._dashboard_billing_preview(payload)
                return
            _debug(f"billing close failed for {project_name}: {exc}")
            self.dashboard.set_billing_card({"project": project_name, "fatal": f"Nothing was recorded: {exc}"})
            self.dashboard.refresh_contents()

        self._run_data_job(work, done, failed, name="billing-close")

    def _dashboard_billing_dismiss(self, _payload=None):
        self._billing_request = None
        if self.dashboard is not None:
            self.dashboard.set_billing_card(None)
            self.dashboard.refresh_contents()

    # --- Upwork push -------------------------------------------------------

    def _upwork_plans(self, fresh=False):
        """{project name: upwork_push.plan()} for every Upwork-linked project.

        fresh=False reads the day cache (0 Toggl calls; the dashboard keeps
        this week warm). fresh=True is for the extension's queue: past days
        are cached forever, so an entry added to one later would be missed;
        it costs 1 Toggl call, memoised for UPWORK_FRESH_SECONDS.
        """
        import time as _time
        from toggl_data import get_projects, get_entries_for_range, fetch_entries_fresh

        prefs = load_preferences()
        contracts = upwork_push.linked_contracts(prefs)
        if not contracts:
            return {}
        now = datetime.now().astimezone()
        with self._upwork_lock:
            if fresh:
                stamp, cached = self._upwork_fresh
                if cached is not None and _time.time() - stamp < UPWORK_FRESH_SECONDS:
                    entries = cached
                else:
                    entries = fetch_entries_fresh(*upwork_push.window_for(now))
                    self._upwork_fresh = (_time.time(), entries)
            else:
                entries = get_entries_for_range(*upwork_push.window_for(now))
        state = upwork_push.load_state()
        projects = get_projects() or {}
        plans = {}
        for name, contract in contracts.items():
            pid = next((p for p, info in projects.items() if (info or {}).get('name') == name), None)
            if pid is not None:
                plans[name] = upwork_push.plan(entries, pid, name, contract, state, now)
        return plans

    def _compute_upwork_status(self):
        """The Upwork sub-lines, badge and Push to Upwork row (worker thread)."""
        prefs = load_preferences()
        status = None
        if upwork_push.is_configured(prefs):
            try:
                state = upwork_push.load_state()
                status = upwork_push.status_view(prefs, state, self._upwork_plans())
                status['extension_folder'] = str(UPWORK_EXTENSION_DIR)
            except Exception as exc:
                _debug(f"Upwork status failed: {exc}")
        return status

    def _refresh_upwork_status(self):
        """Recompute the Upwork status in the background, then redraw."""
        if self.dashboard is None:
            return

        def done(status):
            self.dashboard.set_upwork_status(status)
            self.dashboard.refresh_contents()

        self._run_data_job(self._compute_upwork_status, done, None, name="upwork-status")

    def _start_upwork_bridge(self):
        """Serve the extension on 127.0.0.1. A busy port is logged, not fatal."""
        app = self

        class Handlers(upwork_bridge.BridgeHandlers):
            def token(self):
                state = upwork_push.load_state()
                if not state.get('bridge_token'):
                    upwork_push.ensure_token(state)
                    upwork_push.save_state(state)
                return state['bridge_token']

            def ping(self):
                state = upwork_push.load_state()
                first = upwork_push.pairing_state(state) != 'paired'
                last = state.get('extension_seen') or ''
                now = datetime.now().astimezone()
                if first or last[:16] != now.isoformat(timespec='minutes')[:16]:
                    state['extension_seen'] = now.isoformat(timespec='seconds')
                    upwork_push.save_state(state)
                if first:
                    on_main_thread(lambda: app._refresh_upwork_status())

            def hello(self):
                state = upwork_push.load_state()
                was = upwork_push.pairing_state(state)
                state['extension_unpaired_seen'] = datetime.now().astimezone().isoformat(timespec='seconds')
                upwork_push.save_state(state)
                if was != 'unpaired':
                    on_main_thread(lambda: app._refresh_upwork_status())

            def queue(self, contract):
                prefs = load_preferences()
                name = next((n for n, c in upwork_push.linked_contracts(prefs).items() if c == contract), None)
                if name is None:
                    return {'ok': True, 'contract': contract, 'project': None, 'entries': [],
                            'weeks': [], 'pending_minutes': 0, 'issues': []}
                plan = app._upwork_plans(fresh=True).get(name)
                if plan is None:
                    return {'ok': True, 'contract': contract, 'project': name, 'entries': [],
                            'weeks': [], 'pending_minutes': 0, 'issues': []}
                return upwork_push.queue_payload(plan, contract, name)

            def added(self, contract, key):
                prefs = load_preferences()
                name = next((n for n, c in upwork_push.linked_contracts(prefs).items() if c == contract), None)
                plan = app._upwork_plans(fresh=True).get(name) if name else None
                segment = next((s for s in upwork_push.pending(plan) if s['key'] == key), None) if plan else None
                if segment is None:
                    return False
                state = upwork_push.load_state()
                upwork_push.record_added(state, contract, name, segment)
                upwork_push.save_state(state)
                on_main_thread(lambda: app._refresh_upwork_status())
                return True

        try:
            state = upwork_push.load_state()
            if not state.get('bridge_token'):
                upwork_push.ensure_token(state)
                upwork_push.save_state(state)
            self._upwork_bridge = upwork_bridge.start(Handlers())
        except OSError as exc:
            _debug(f"Upwork bridge did not start: {exc}")

    def _dashboard_upwork_push(self, project_id):
        """Open the work diary in the Upwork browser on the first day with time to add."""
        from toggl_data import get_projects

        try:
            info = get_projects().get(str(project_id)) or {}
            name = info.get('name', '')
            prefs = load_preferences()
            contract = upwork_push.linked_contracts(prefs).get(name)
            if not contract:
                raise RuntimeError(f"No Upwork contract id configured for {name or project_id}")
            plan = self._upwork_plans().get(name)
            waiting = upwork_push.pending(plan) if plan else []
            day = datetime.fromisoformat(waiting[0]['date']).date() if waiting else datetime.now().date()
            url = build_work_diary_url(contract, day) + '#ft-push'
            subprocess.run(["open", "-a", upwork_push.browser_name(prefs), url], check=False)
        except Exception as exc:
            _debug(f"Upwork push open failed: {exc}")
            rumps.alert("Push to Upwork failed", str(exc))

    def _dashboard_upwork_setup_extensions(self):
        browser = upwork_push.browser_name(load_preferences())
        url = upwork_push.GECKO_DEBUG_URL if upwork_push.is_gecko(browser) else "chrome://extensions"
        subprocess.run(["open", "-a", browser, url], check=False)

    def _dashboard_upwork_setup_folder(self):
        subprocess.run(["open", str(UPWORK_EXTENSION_DIR)], check=False)

    @rumps.timer(60)
    def check_upwork_reminders(self, _):
        """Notify while Upwork time is waiting: Friday 4 PM and Sunday 6 PM
        before the Monday 12:00 UTC lock. Reads the day cache, which refetches
        today once its TTL is up, so it runs on a worker thread."""
        if self._upwork_check_running:
            return
        self._upwork_check_running = True

        def work():
            prefs = load_preferences()
            if not upwork_push.is_configured(prefs) or not prefs.get('upwork_reminders_enabled', True):
                return None
            now = datetime.now().astimezone()
            state = upwork_push.load_state()
            plans = self._upwork_plans()
            due = upwork_push.reminder_due(now, state, plans)
            if not due:
                return None
            week_iso, _slot, _minutes = due
            return week_iso, now, upwork_push.reminder_text(plans, week_iso)

        def done(reminder):
            self._upwork_check_running = False
            if reminder is None:
                return
            week_iso, now, text = reminder
            rumps.notification("Upwork", "Time to add before the weekly lock", text)
            state = upwork_push.load_state()
            upwork_push.mark_reminded(state, week_iso, now)
            upwork_push.save_state(state)

        def failed(exc):
            self._upwork_check_running = False
            _debug(f"Upwork reminder check failed: {exc}")

        self._run_data_job(work, done, failed, name="upwork-reminders")

    def _dashboard_settings_gusto_login(self):
        """Open the Gusto window and wait for a passkey login (worker thread)."""
        from background_work import run_in_background
        import gusto_client

        def done(result):
            prefs = load_preferences()
            prefs['gusto_company_slug'] = result["company_slug"]
            save_preferences(prefs)
            state = gusto_sync.load_state()
            state["login_required"] = False
            state["last_error"] = None
            gusto_sync.save_state(state)
            if self.dashboard is not None:
                self.dashboard.settings_ack({"type": "gusto_login", "ok": True,
                                             "company": result["company_slug"]})
            self._refresh_gusto_status(rerender=False)

        def failed(exc):
            if self.dashboard is not None:
                self.dashboard.settings_ack({"type": "gusto_login", "ok": False, "error": str(exc)})

        run_in_background(gusto_client.login, done, failed, name="gusto-login")

    def _dashboard_settings_gusto_preview(self):
        """Dry run of the next Push to Gusto for the Settings card: reads Gusto
        in its visible window, writes nothing (1 fresh Toggl call, like a push)."""
        from background_work import run_in_background

        def reply(ok, lines=None, error=""):
            if self.dashboard is not None:
                self.dashboard.settings_ack({"type": "gusto_preview", "ok": ok,
                                             "lines": lines or [], "error": error})

        prefs = load_preferences()
        if not gusto_sync.is_configured(prefs):
            return reply(False, error="Turn on Push hours to Gusto, pick a project and save first.")
        if self._gusto_running:
            return reply(False, error="A Gusto push is running. Try again when it finishes.")
        self._gusto_running = True
        state = gusto_sync.load_state()
        window = gusto_sync.default_window(prefs, state)

        def work():
            return gusto_sync.run_sync(prefs, state, dry_run=True, window=window)

        def done(result):
            self._gusto_running = False
            _state, summary = result
            if summary.get("error"):
                return reply(False, error=summary["error"])
            reply(True, lines=gusto_sync.preview_lines(summary))

        def failed(exc):
            self._gusto_running = False
            reply(False, error=str(exc))

        run_in_background(work, done, failed, name="gusto-preview")

    def _dashboard_assistant_ask(self, encoded_utterance):
        """Submit a natural-language command. Parsing happens on a worker."""
        if self.dashboard is not None:
            self.dashboard.assistant_ask(encoded_utterance)

    def _dashboard_assistant_apply(self, proposal_id, indices):
        """Apply a confirmed proposal, then pull fresh totals if anything landed."""
        if self.dashboard is None:
            return
        self.dashboard.assistant_apply(
            proposal_id, indices, on_written=lambda _count: self.update_display()
        )

    def _dashboard_assistant_clear(self):
        if self.dashboard is not None:
            self.dashboard.assistant_clear()

    def _dashboard_quit(self):
        """Called from dashboard Quit button."""
        if self.dashboard is not None:
            self.dashboard.hide()
        rumps.quit_application()

    def _dashboard_update_app(self):
        """Called from dashboard Update button."""
        if self.dashboard is not None:
            self.dashboard.hide()
        self.update_app(None)

    def _build_exportable_projects(self):
        """Return list of projects eligible for CSV export or Stripe invoicing."""
        from toggl_data import get_projects, get_effective_project_rate, compute_lbd_cap_fill_date, get_unbilled_start_day
        prefs = load_preferences()
        retainer_rates = prefs.get('retainer_hourly_rates', {})
        projects_config = prefs.get('projects', {})
        stripe_project_customers = prefs.get('stripe_project_customers', {})
        out = []
        try:
            projects = get_projects()
        except Exception as exc:
            _debug(f"_build_exportable_projects: get_projects failed: {exc}")
            return out
        for pid, info in projects.items():
            rate, _src = get_effective_project_rate(info, retainer_rates, projects_config)
            if rate is None or rate <= 0:
                continue
            name = info.get('name', 'Unknown')
            defn = projects_config.get(name, {})
            lbd = defn.get('last_billed_date') if defn.get('billing_type') == 'hourly_with_cap' else None
            cap_fill_date = ''
            unbilled_start = ''
            if lbd:
                try:
                    last_billed = datetime.strptime(lbd, '%Y-%m-%d').date()
                    unbilled_start = get_unbilled_start_day(name, last_billed).isoformat()
                    cap_fill_date = compute_lbd_cap_fill_date(
                        name, last_billed, defn.get('cap_hours', 0), projects
                    ) or ''
                except (TypeError, ValueError) as exc:
                    _debug(f"cap_fill_date compute failed for {name}: {exc}")
            out.append({
                'id': str(pid),
                'name': name,
                'last_billed_date': lbd or '',
                'unbilled_start': unbilled_start,
                'cap_fill_date': cap_fill_date,
                'stripe_customer_id': stripe_project_customers.get(name, ''),
            })
        out.sort(key=lambda p: p['name'].lower())
        return out

    def _build_dashboard_projects(self):
        """Return dashboard project capability data for CSV, Stripe, and Upwork actions."""
        from toggl_data import get_projects, get_effective_project_rate, compute_lbd_cap_fill_date, get_unbilled_start_day

        prefs = load_preferences()
        retainer_rates = prefs.get('retainer_hourly_rates', {})
        projects_config = prefs.get('projects', {})
        stripe_project_customers = prefs.get('stripe_project_customers', {})
        upwork_contracts = prefs.get('upwork_contracts', {})
        out = []
        try:
            projects = get_projects()
        except Exception as exc:
            _debug(f"_build_dashboard_projects: get_projects failed: {exc}")
            return out

        for pid, info in projects.items():
            rate, _src = get_effective_project_rate(info, retainer_rates, projects_config)
            name = info.get('name', 'Unknown')
            defn = projects_config.get(name, {})
            lbd = defn.get('last_billed_date') if defn.get('billing_type') == 'hourly_with_cap' else None
            cap_fill_date = ''
            unbilled_start = ''
            if lbd:
                try:
                    last_billed = datetime.strptime(lbd, '%Y-%m-%d').date()
                    unbilled_start = get_unbilled_start_day(name, last_billed).isoformat()
                    cap_fill_date = compute_lbd_cap_fill_date(
                        name, last_billed, defn.get('cap_hours', 0), projects
                    ) or ''
                except (TypeError, ValueError) as exc:
                    _debug(f"cap_fill_date compute failed for {name}: {exc}")

            can_bill = bool(rate and rate > 0)
            out.append({
                'id': str(pid),
                'name': name,
                'can_export': can_bill,
                'can_invoice': can_bill,
                'last_billed_date': lbd or '',
                'unbilled_start': unbilled_start,
                'cap_fill_date': cap_fill_date,
                'stripe_customer_id': stripe_project_customers.get(name, ''),
                'upwork_contract_id': upwork_contracts.get(name, ''),
            })

        out.sort(key=lambda p: p['name'].lower())
        return out

    def _dashboard_export_csv(self, project_id, start_iso, end_iso):
        """Export hours CSV for one project given explicit ISO dates from the dashboard."""
        from datetime import date as _date
        try:
            start_d = _date.fromisoformat(start_iso)
            end_d = _date.fromisoformat(end_iso)
        except ValueError as exc:
            _debug(f"Export failed: bad dates {start_iso}/{end_iso}: {exc}")
            rumps.alert("Export failed", f"Invalid date range: {start_iso} to {end_iso}")
            return
        self._run_export(project_id, start_d, end_d)

    def _set_invoice_state(self, status, title, detail, **extra):
        self.dashboard.set_stripe_invoice_state(
            {'status': status, 'title': title, 'detail': detail, **extra})
        self.dashboard.refresh_contents()

    def _invoice_project(self, project_id):
        """(project name, hourly rate) for an invoice, or RuntimeError. Worker thread."""
        from toggl_data import get_projects, get_effective_project_rate

        info = get_projects().get(str(project_id))
        if not info:
            raise RuntimeError(f"Unknown project id {project_id}")
        prefs = load_preferences()
        project_name = info.get('name', 'Unknown')
        rate, _ = get_effective_project_rate(
            info,
            prefs.get('retainer_hourly_rates', {}),
            prefs.get('projects', {}),
        )
        if not rate:
            raise RuntimeError(f"No billable rate configured for {project_name}")
        return project_name, rate

    def _dashboard_prepare_stripe_invoice(self, project_id, start_iso, end_iso):
        """Resolve customer mapping or prompt the dashboard to associate one before invoicing."""
        from datetime import date as _date
        from stripe_invoice import list_customers

        if self._invoice_running:
            return
        try:
            start_d = _date.fromisoformat(start_iso)
            end_d = _date.fromisoformat(end_iso)
        except ValueError as exc:
            self._set_invoice_state('error', 'Draft invoice failed',
                                    f"Invalid date range: {start_iso} to {end_iso}")
            _debug(f"Stripe invoice prepare failed: {exc}")
            return

        self._invoice_running = True
        self._set_invoice_state('working', 'Preparing invoice…', 'Looking up the project and customer')

        def work():
            project_name, _rate = self._invoice_project(project_id)
            customer_id = load_preferences().get('stripe_project_customers', {}).get(project_name, '')
            if customer_id:
                return project_name, customer_id, None, None
            try:
                customers = list_customers()
            except Exception as exc:
                return project_name, '', None, str(exc)
            if not customers:
                return project_name, '', None, 'No Stripe customers were found for the configured Stripe API key.'
            return project_name, '', customers, None

        def done(result):
            self._invoice_running = False
            project_name, customer_id, customers, lookup_error = result
            if customer_id:
                self._dashboard_create_stripe_invoice(project_id, start_iso, end_iso, customer_id)
            elif lookup_error:
                self._set_invoice_state('error', 'Stripe customer lookup failed', lookup_error)
            else:
                self._set_invoice_state(
                    'choose_customer', '', '',
                    project_id=str(project_id),
                    project_name=project_name,
                    start_iso=start_d.isoformat(),
                    end_iso=end_d.isoformat(),
                    date_range_label=f"{start_d.strftime('%b %-d, %Y')} to {end_d.strftime('%b %-d, %Y')}",
                    customers=customers,
                )

        def failed(exc):
            self._invoice_running = False
            _debug(f"Stripe invoice prepare failed: {exc}")
            self._set_invoice_state('error', 'Draft invoice failed', str(exc))

        self._run_data_job(work, done, failed, name="stripe-prepare")

    def _dashboard_create_stripe_invoice(self, project_id, start_iso, end_iso, customer_id=None):
        """Create a Stripe draft invoice for a project and explicit date range."""
        from datetime import date as _date
        from stripe_invoice import create_draft_invoice_for_project_range

        if self._invoice_running:
            return  # a second click must not create a second draft
        try:
            start_d = _date.fromisoformat(start_iso)
            end_d = _date.fromisoformat(end_iso)
        except ValueError as exc:
            self._set_invoice_state('error', 'Draft invoice failed',
                                    f"Invalid date range: {start_iso} to {end_iso}")
            _debug(f"Stripe invoice failed: {exc}")
            return

        self._invoice_running = True
        self._set_invoice_state('working', 'Creating draft invoice…',
                                f"{start_d.strftime('%b %-d')} to {end_d.strftime('%b %-d, %Y')}")

        def work():
            project_name, rate = self._invoice_project(project_id)
            chosen_customer_id = customer_id or load_preferences().get(
                'stripe_project_customers', {}).get(project_name, '')
            if not chosen_customer_id:
                raise RuntimeError(f"No Stripe customer configured for {project_name}")
            created = create_draft_invoice_for_project_range(
                project_id=project_id,
                project_name=project_name,
                customer_id=chosen_customer_id,
                hourly_rate=rate,
                start_d=start_d,
                end_d=end_d,
            )
            self._save_stripe_customer_mapping(project_name, chosen_customer_id)
            return project_name, created

        def done(result):
            self._invoice_running = False
            project_name, created = result
            self._set_invoice_state(
                'success', 'Draft invoice created',
                f"{project_name} · {created['date_range_label']} · "
                f"{created['total_hours']:.2f}h · ${created['amount_usd']:.2f}",
                summary=created['summary'],
                dashboard_url=created['dashboard_url'],
            )

        def failed(exc):
            self._invoice_running = False
            _debug(f"Stripe invoice failed: {exc}")
            self._set_invoice_state('error', 'Draft invoice failed', str(exc))

        self._run_data_job(work, done, failed, name="stripe-create")

    def _dashboard_open_stripe_invoice(self):
        """Open the dashboard URL from the current Stripe invoice success state."""
        state = self.dashboard.get_stripe_invoice_state()
        url = (state or {}).get('dashboard_url')
        if url:
            subprocess.run(["open", url], check=False)

    def _dashboard_dismiss_stripe_invoice(self):
        """Clear any active Stripe invoice status overlay in the dashboard."""
        self.dashboard.clear_stripe_invoice_state()
        self.dashboard.refresh_contents()

    def _dashboard_open_upwork_diary(self, project_id, entry_date_iso=None):
        """Open Upwork work diary for the mapped contract and selected date."""
        from datetime import date as _date
        from toggl_data import get_projects

        try:
            entry_date = _date.fromisoformat(entry_date_iso) if entry_date_iso else _date.today()
        except ValueError:
            entry_date = _date.today()

        try:
            info = get_projects().get(str(project_id))
            if not info:
                raise RuntimeError(f"Unknown project id {project_id}")

            prefs = load_preferences()
            project_name = info.get('name', 'Unknown')
            contract_id = prefs.get('upwork_contracts', {}).get(project_name, '')
            if not contract_id:
                raise RuntimeError(f"No Upwork contract id configured for {project_name}")

            url = build_work_diary_url(contract_id, entry_date)
            subprocess.run(["open", url], check=False)
        except Exception as exc:
            _debug(f"Upwork diary open failed: {exc}")
            rumps.alert("Open Upwork Diary failed", str(exc))

    def _dashboard_save_upwork_contract(self, project_id, contract_id, entry_date_iso=None):
        """Persist an Upwork contract id from the dashboard flow, then open the diary."""
        from toggl_data import get_projects

        normalized_contract_id = str(contract_id or "").strip()
        if not normalized_contract_id.isdigit():
            rumps.alert("Save Upwork Contract failed", "Contract id must contain digits only.")
            return

        try:
            info = get_projects().get(str(project_id))
            if not info:
                raise RuntimeError(f"Unknown project id {project_id}")

            prefs = load_preferences()
            project_name = info.get('name', 'Unknown')
            upwork_contracts = dict(prefs.get('upwork_contracts', {}))
            upwork_contracts[project_name] = normalized_contract_id
            prefs['upwork_contracts'] = upwork_contracts
            save_preferences(prefs)

            self.update_display()  # the project list picks up the new contract

            self._dashboard_open_upwork_diary(project_id, entry_date_iso)
        except Exception as exc:
            _debug(f"Upwork contract save failed: {exc}")
            rumps.alert("Save Upwork Contract failed", str(exc))

    def _dashboard_copy_text(self, encoded_text):
        """Copy arbitrary dashboard text to the macOS pasteboard."""
        text = unquote(str(encoded_text or ""))
        if not text:
            return
        pasteboard = NSPasteboard.generalPasteboard()
        pasteboard.clearContents()
        pasteboard.setString_forType_(text, NSPasteboardTypeString)

    def _dashboard_copy_diagnostics(self):
        """Serialize the (anonymized) projection diagnostics to the clipboard."""
        try:
            from diagnostics import diagnostics_json
            payload = diagnostics_json(anonymize=True)
        except Exception as exc:
            _debug(f"Copy diagnostics failed: {exc}")
            rumps.alert("Copy diagnostics failed", str(exc))
            return
        pasteboard = NSPasteboard.generalPasteboard()
        pasteboard.clearContents()
        pasteboard.setString_forType_(payload, NSPasteboardTypeString)
        try:
            rumps.notification(
                "Projection diagnostics copied",
                "Anonymized — safe to share",
                "Paste it wherever you're debugging the pace estimate.",
            )
        except Exception:
            pass

    def _save_stripe_customer_mapping(self, project_name, customer_id):
        """Persist a discovered Stripe customer mapping so future invoices skip re-selection."""
        prefs = load_preferences()
        stripe_project_customers = dict(prefs.get('stripe_project_customers', {}))
        if stripe_project_customers.get(project_name) == customer_id:
            return
        stripe_project_customers[project_name] = customer_id
        prefs['stripe_project_customers'] = stripe_project_customers
        save_preferences(prefs)

    def _fallback_export_csv(self, project_id):
        """Used by the rumps fallback menu when WebKit isn't available.

        Auto-resolves the range for hourly_with_cap+last_billed_date projects;
        otherwise prompts via the native NSAlert date dialog.
        """
        from toggl_data import get_projects
        from datetime import date as _date, timedelta as _td

        info = get_projects().get(str(project_id))
        if not info:
            rumps.alert("Export failed", f"Unknown project id {project_id}")
            return
        project_name = info.get('name', 'Unknown')

        prefs = load_preferences()
        projects_config = prefs.get('projects', {})
        defn = projects_config.get(project_name, {})

        start_d = end_d = None
        if defn.get('billing_type') == 'hourly_with_cap' and defn.get('last_billed_date'):
            try:
                from toggl_data import (compute_lbd_cap_fill_date, get_projects as _get_projects,
                                        get_unbilled_start_day)
                last_billed = datetime.strptime(defn['last_billed_date'], '%Y-%m-%d').date()
                start_d = get_unbilled_start_day(project_name, last_billed)
                cap_fill_iso = compute_lbd_cap_fill_date(
                    project_name, last_billed, defn.get('cap_hours', 0), _get_projects()
                )
                if cap_fill_iso:
                    end_d = datetime.strptime(cap_fill_iso, '%Y-%m-%d').date()
                else:
                    end_d = _date.today()
            except (TypeError, ValueError):
                pass

        if start_d is None:
            from hours_csv_export import previous_month_range
            from date_range_dialog import prompt_date_range
            default_start, default_end = previous_month_range()
            picked = prompt_date_range(
                default_start, default_end,
                message_text=f"Export hours: {project_name}",
            )
            if picked is None:
                return
            start_d, end_d = picked

        self._run_export(project_id, start_d, end_d)

    def _run_export(self, project_id, start_d, end_d):
        """Shared export pipeline used by both the dashboard and fallback paths."""
        from toggl_data import get_projects, get_effective_project_rate
        import hours_csv_export

        if self.dashboard is not None:
            self.dashboard.hide()

        def work():
            info = get_projects().get(str(project_id))
            if not info:
                raise RuntimeError(f"Unknown project id {project_id}")
            prefs = load_preferences()
            rate, _ = get_effective_project_rate(
                info,
                prefs.get('retainer_hourly_rates', {}),
                prefs.get('projects', {}),
            )
            if not rate:
                raise RuntimeError(f"No billable rate for {info.get('name')}")
            project_name = info.get('name', 'Unknown')
            return project_name, hours_csv_export.export_project_range(
                project_id, project_name, rate, start_d, end_d
            )

        def done(result):
            project_name, path = result
            subprocess.run(["open", "-R", str(path)], check=False)
            try:
                rumps.notification("Exported hours CSV", project_name, str(path))
            except Exception:
                pass

        def failed(exc):
            _debug(f"Export failed: {exc}")
            rumps.alert("Export failed", str(exc))

        self._run_data_job(work, done, failed, name="export-csv")

    def calculate_api_calls(self, force_refresh=False):
        from preferences import CACHE_DIR, load_preferences

        calls = 0
        now = datetime.now().timestamp()

        if not force_refresh:
            projects_cache = CACHE_DIR / "projects.json"
            if projects_cache.exists():
                prefs = load_preferences()
                cache_ttl = prefs.get('cache_ttl_projects', 86400)
                cache_age = now - projects_cache.stat().st_mtime
                if cache_age >= cache_ttl:
                    calls += 1
            else:
                calls += 1

        if force_refresh:
            calls += estimate_manual_refresh_entry_api_calls()
        else:
            today = datetime.now().date()
            today_cache = CACHE_DIR / f"daily_{today.isoformat()}.json"
            if today_cache.exists():
                prefs = load_preferences()
                cache_ttl = prefs.get('cache_ttl_today', 1800)
                cache_age = now - today_cache.stat().st_mtime
                if cache_age >= cache_ttl:
                    calls += 1
            else:
                calls += 1

        return calls

    def _compute_display_data(self):
        """Load everything the title and dashboard show. Safe off the main thread:
        it touches the data layer only, never AppKit."""
        next_refresh_calls = self.calculate_api_calls(force_refresh=True)
        daily, weekly, monthly = get_daily_earnings(), get_weekly_earnings(), get_monthly_earnings()
        extras = {}
        if self._dashboard_enabled and self.dashboard is not None:
            from pacing import warm_workday_calendar
            warm_workday_calendar(load_preferences())
            extras = {
                "projects": self._build_dashboard_projects(),
                "upwork_status": self._compute_upwork_status(),
            }
        return daily, weekly, monthly, next_refresh_calls, extras

    def update_display(self):
        """Something changed: reload the title and dashboard in the background.

        During a running refresh this waits and runs once it lands, since that
        refresh may have read the data before the change.
        """
        if self._refresh_in_flight:
            self._display_dirty = True
            return
        self.update_display_async()

    def update_display_async(self, force=False, prepare=None):
        """Load display data on a worker thread, then render on the main thread.

        `force` first invalidates the visible entry days and marks the days-off
        calendar stale (the manual Refresh). `prepare` is other work to do
        first on the worker (refresh projects, clear caches). A plain second
        request while one is running is dropped: the running one covers it; a
        `force` re-reads after it, and a `prepare` runs after it.
        """
        if self._refresh_in_flight:
            if prepare is not None:
                self._queued_prepare = prepare
            if force or prepare is not None:
                self._display_dirty = True
            return
        self._refresh_in_flight = True
        self._display_dirty = False
        if self._dashboard_enabled and self.dashboard is not None:
            self.dashboard.set_refreshing(True)

        def work():
            if force:
                force_refresh_entries()
                from calendar_days_off import mark_calendar_stale
                mark_calendar_stale()
            if prepare is not None:
                prepare()
            return self._compute_display_data()

        def finish(succeeded):
            self._refresh_in_flight = False
            if self._dashboard_enabled and self.dashboard is not None:
                self.dashboard.set_refreshing(False, push=False, succeeded=succeeded)

        def done(data):
            # Only a refresh the user asked for says "Refreshed!".
            finish(succeeded=force)
            self._apply_display_data(data)
            replay()

        def failed(exc):
            finish(succeeded=False)
            self._show_display_error(exc)
            replay()

        def replay():
            if self._display_dirty:
                queued, self._queued_prepare = self._queued_prepare, None
                self.update_display_async(prepare=queued)

        self._run_data_job(work, done, failed, name="dashboard-refresh")

    def _apply_display_data(self, data):
        """Render loaded data into the title and dashboard (main thread only)."""
        daily, weekly, monthly, next_refresh_calls, extras = data
        try:
            self.last_update = datetime.now()
            self.title = f"💰 ${daily['total']:.0f}"

            if self._dashboard_enabled and self.dashboard is not None:
                self.dashboard.set_last_updated(self.last_update)
                self.dashboard.set_rate_limited(is_rate_limited())
                self.dashboard.set_error_message(None)
                self.dashboard.set_exportable_projects(extras["projects"])
                self._refresh_gusto_status(rerender=False)
                self.dashboard.set_upwork_status(extras["upwork_status"])
                self.dashboard.update_data(daily, weekly, monthly)
            else:
                self._update_fallback_menu(daily, weekly, monthly, next_refresh_calls)

        except Exception as e:
            self._show_display_error(e)

    def _show_display_error(self, e):
        """Show a failed display update in the title and dashboard."""
        self.title = "💰 Error"
        _debug(f"Error updating display: {e}")
        if self._dashboard_enabled and self.dashboard is not None:
            self.dashboard.set_rate_limited(is_rate_limited())
            self.dashboard.set_error_message(str(e))
            self.dashboard.refresh_contents()
        else:
            self._show_fallback_error_menu(e)

    def _update_fallback_menu(self, daily, weekly, monthly, next_refresh_calls):
        """Render the legacy dropdown menu when the WebKit dashboard is unavailable."""
        menu_items = []

        if DASHBOARD_IMPORT_ERROR is not None:
            menu_items.extend([
                "⚠️ Rich dashboard unavailable",
                "  Using classic dropdown menu",
                rumps.separator,
            ])

        menu_items.extend([
            f"📅 TODAY - ${daily['total']:.2f} ({daily['hours']:.2f}h)",
            rumps.separator,
        ])

        all_daily_projects = daily.get('all_projects', daily.get('projects', []))
        if all_daily_projects:
            for project in all_daily_projects:
                if project.get('billable', True):
                    menu_items.append(
                        f"  {project['name']}: ${project['earnings']:.0f} ({project['hours']:.1f}h)"
                    )
                else:
                    menu_items.append(
                        f"  {project['name']}: {project.get('total_hours', project['hours']):.1f}h"
                    )
        else:
            menu_items.append("  No time logged today")

        menu_items.extend([
            rumps.separator,
            f"📊 This Week: ${weekly['total']:.2f}",
            rumps.separator,
            f"📊 THIS MONTH - ${monthly['total']:.2f}",
            rumps.separator,
        ])

        prefs = load_preferences()
        project_targets = prefs.get('project_targets', {})
        projects_config = prefs.get('projects', {})
        all_monthly_projects = monthly.get('all_projects', monthly.get('projects', []))

        if all_monthly_projects:
            projects_to_display = []
            for project in all_monthly_projects:
                is_billable = project.get('billable', True)
                has_target = project['name'] in project_targets
                has_def = project['name'] in projects_config
                if is_billable or has_target or has_def:
                    projects_to_display.append(project)

            if projects_to_display:
                menu_items.append("   Monthly Hours by Project:")
                for project in projects_to_display:
                    if project['hours'] <= 0:
                        continue

                    name = project['name']
                    is_billable = project.get('billable', True)
                    proj_def = projects_config.get(name, {})
                    billing_type = proj_def.get('billing_type')
                    hour_tracking = proj_def.get('hour_tracking')

                    carryover_balance = 0.0
                    prev_month_label = None
                    if (
                        billing_type == 'hourly_with_cap' or
                        (billing_type == 'fixed_monthly' and hour_tracking == 'required')
                    ):
                        carryover_balance, prev_month_label = get_previous_month_balance(name)

                    target = project_targets.get(name)
                    if not target and billing_type == 'fixed_monthly' and hour_tracking in ('required', 'soft'):
                        target = proj_def.get('target_hours')
                    elif not target and billing_type == 'hourly_with_cap':
                        target = proj_def.get('cap_hours')

                    if target:
                        effective_target = max(0.1, target - carryover_balance)
                        percentage = (project['hours'] / effective_target) * 100
                        progress_bar = create_progress_bar(percentage)
                        menu_items.append(
                            f"     {name}: {project['hours']:.1f}h / {effective_target:.1f}h ({percentage:.0f}%)"
                        )
                        menu_items.append(f"       {progress_bar}")
                        if carryover_balance != 0.0 and prev_month_label:
                            sign = "+" if carryover_balance > 0 else ""
                            menu_items.append(
                                f"       ↳ {sign}{carryover_balance:.1f}h carryover from {prev_month_label}"
                            )
                        cap_fill_date = project.get('cap_fill_date')
                        if billing_type == 'hourly_with_cap' and cap_fill_date:
                            fill_dt = datetime.strptime(cap_fill_date, '%Y-%m-%d')
                            menu_items.append(
                                f"       ↳ capped as of {fill_dt.strftime('%b %-d')}"
                            )
                    elif is_billable:
                        menu_items.append(
                            f"     {name}: {project['hours']:.1f}h (${project['earnings']:.0f})"
                        )
                menu_items.append(rumps.separator)

        projection = monthly.get('projection', {})
        if projection and projection.get('worked_days', 0) > 0:
            projected = projection['projected_earnings']
            worked = projection['worked_days']
            workable = projection['workable_days']
            vacation = projection['vacation_days']
            daily_avg = projection['daily_average']
            fixed_total = projection.get('fixed_monthly_total', 0)
            projected_variable = projection.get('projected_variable', 0)

            menu_items.append(f"📈 Month Projection: ${projected:.0f}")
            if fixed_total > 0:
                menu_items.append(f"   ${fixed_total:.0f} fixed + ${projected_variable:.0f} projected hourly")
            menu_items.append(f"   Worked {worked}/{workable} workable days")
            if vacation > 0:
                menu_items.append(f"   ({vacation} days off excluded)")
            if daily_avg > 0:
                menu_items.append(f"   Hourly daily average: ${daily_avg:.0f}")
            menu_items.append(rumps.separator)

        if is_rate_limited():
            menu_items.append("⚠️  Rate Limited (using cached data)")
            menu_items.append(rumps.separator)

        if self.last_update:
            menu_items.append(f"🕐 Last updated: {self.last_update.strftime('%I:%M %p')}")
            menu_items.append(rumps.separator)

        self.menu.clear()
        for item in menu_items:
            self.menu.add(item)

        self.menu.add(rumps.MenuItem(f"🔄 Refresh Now ({next_refresh_calls} API calls)", callback=self.refresh))
        self.menu.add(rumps.MenuItem("🔄 Refresh Projects (1 API call)", callback=self.refresh_projects))
        self.menu.add(rumps.separator)
        export_menu = self._build_export_fallback_menu()
        if export_menu is not None:
            self.menu.add(export_menu)
        self.menu.add(rumps.MenuItem("📋 View API Audit Log", callback=self.view_audit_log))
        self.menu.add(rumps.MenuItem("⚙️ Edit Preferences", callback=self.edit_preferences))
        self.menu.add(rumps.MenuItem("🆕 Update App", callback=self.update_app))
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("Quit", callback=rumps.quit_application))

    def _build_export_fallback_menu(self):
        """Build the rumps submenu used when WebKit dashboard is unavailable."""
        projects = self._build_exportable_projects()
        if not projects:
            return None
        parent = rumps.MenuItem("📤 Export Hours CSV")
        for p in projects:
            pid = p['id']
            name = p['name']
            item = rumps.MenuItem(
                name,
                callback=lambda _, pid=pid: self._fallback_export_csv(pid),
            )
            parent.add(item)
        return parent

    def _show_fallback_error_menu(self, error):
        """Show a usable dropdown menu when refresh fails in fallback mode."""
        self.menu.clear()
        self.menu.add(f"Error: {error}")
        self.menu.add(rumps.separator)

        if self.last_update:
            self.menu.add(f"Last successful update: {self.last_update.strftime('%I:%M %p')}")
            self.menu.add(rumps.separator)

        retry_calls = self.calculate_api_calls(force_refresh=True)
        self.menu.add(rumps.MenuItem(f"🔄 Retry ({retry_calls} API calls)", callback=self.refresh))
        self.menu.add(rumps.MenuItem("🔄 Refresh Projects (1 API call)", callback=self.refresh_projects))
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("📋 View API Audit Log", callback=self.view_audit_log))
        self.menu.add(rumps.MenuItem("⚙️ Edit Preferences", callback=self.edit_preferences))
        self.menu.add(rumps.MenuItem("🆕 Update App", callback=self.update_app))
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("Quit", callback=rumps.quit_application))

    @rumps.timer(1)
    def _setup_hook(self, timer):
        """One-shot timer to hook the status item after rumps finishes launching."""
        timer.stop()
        self._hook_status_item()
        self._start_data_change_observer()

    @rumps.timer(1800)
    def auto_refresh(self, _):
        self.update_display_async()

    @rumps.timer(60)
    def check_external_changes(self, _):
        """Catch a cache change whose notification never arrived.

        The distributed notification normally gets here first and this is a
        no-op; it exists so a dropped notification costs a minute of
        staleness rather than half an hour.
        """
        changed_at = marker_mtime()
        if changed_at > self._seen_data_change:
            _debug("picked up an external data change from the marker file")
            self.note_external_change()

    @rumps.timer(60)
    def check_billing_reminders(self, _):
        """Send due weekly billing reminders without touching external APIs."""
        prefs = load_preferences()
        reminders = prefs.get('billing_reminders', [])
        due_reminders = collect_due_reminders(
            reminders,
            state=self._billing_reminder_state,
        )
        if not due_reminders:
            return

        _debug(
            "Billing reminders due: "
            + ", ".join(reminder_key(reminder) for reminder in due_reminders)
        )
        delivered_on = datetime.now().date()
        delivered_any = False
        for reminder in due_reminders:
            try:
                title, subtitle, message = reminder_notification(reminder)
                _debug(
                    f"Calling notification for reminder {reminder_key(reminder)}: "
                    f"title={title!r}, subtitle={subtitle!r}, message={message!r}"
                )
                rumps.notification(title, subtitle, message)
                self._billing_reminder_state = mark_reminder_sent(
                    reminder,
                    delivered_on=delivered_on,
                    state=self._billing_reminder_state,
                )
                _debug(
                    f"Marked reminder sent for {reminder_key(reminder)} on "
                    f"{delivered_on.isoformat()}"
                )
                delivered_any = True
            except Exception as exc:
                _debug(f"Billing reminder failed: {exc}")

        if delivered_any:
            save_reminder_state(self._billing_reminder_state)
            _debug("Billing reminder state saved")

    @rumps.timer(60)
    def check_gusto_sync(self, _):
        """Start a due Gusto push: the month-end ones (the last business day and
        the one before it, from 13:00) take priority over the weekly one
        (Mondays from 09:00)."""
        if self._gusto_running:
            return
        try:
            prefs = load_preferences()
            if not gusto_sync.is_configured(prefs):
                return
            now = datetime.now()
            state = gusto_sync.load_state()
            if gusto_sync.deadline_push_due(now, state):
                self._start_gusto_sync(manual=False, deadline=True)
            elif gusto_sync.sync_due(now, state):
                self._start_gusto_sync(manual=False)
        except Exception as exc:
            _debug(f"Gusto schedule check failed: {exc}")

    def refresh(self, _):
        self.update_display_async(force=True)

    def refresh_projects(self, _):
        from toggl_data import get_projects
        cache_file = Path.home() / "Library" / "Caches" / "TogglMenuBar" / "projects.json"

        def prepare():
            cache_file.unlink(missing_ok=True)
            try:
                get_projects()
            except Exception:
                pass

        self.update_display_async(prepare=prepare)

    def edit_preferences(self, _):
        self.prefs_controller.show_window()

    def update_app(self, _):
        self.update_controller.show_and_run()

    @rumps.clicked("📋 View API Audit Log")
    def view_audit_log(self, _):
        log_path = Path.home() / "Library" / "Logs" / "toggl-api-audit.log"
        terminal_command = f"tail -f {log_path}"
        applescript = f'''
        tell application "Terminal"
            activate
            do script "{terminal_command}"
        end tell
        '''
        try:
            subprocess.run(["osascript", "-e", applescript], check=True)
        except subprocess.CalledProcessError:
            pass


if __name__ == "__main__":
    net_guard.forbid_on_main_thread(log=_debug)
    FreelanceTrackerApp().run()
