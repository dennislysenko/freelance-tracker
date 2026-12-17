"""Keep the network off the app's main thread.

The main thread draws the menu bar and the popover, so one slow request there
freezes the whole app (a calendar download inside the icon's click handler did
exactly that). The menu bar app calls `forbid_on_main_thread()` at startup:

- The data layer asks `network_allowed()` and, on the main thread, serves
  whatever is cached instead of fetching (toggl_data, calendar_days_off).
- As a backstop, any `requests` call made on the main thread is refused with
  `MainThreadNetworkError` and logged with its stack. It is a
  `RequestException`, so callers' network-failure handling applies.

Work that needs the network runs through `background_work.run_in_background`.
Other processes (the MCP server, the CLI, tests) never turn this on.
"""

from __future__ import annotations

import threading
import traceback

import requests

_forbidden = False


class MainThreadNetworkError(requests.exceptions.ConnectionError):
    """A network request was attempted on the app's main thread."""


def network_allowed():
    """False only on the main thread of a process that forbade it."""
    return not (_forbidden and threading.current_thread() is threading.main_thread())


def forbid_on_main_thread(log=None):
    """Refuse `requests` calls on this process's main thread from now on."""
    global _forbidden
    _forbidden = True
    original = requests.Session.request
    if getattr(original, "_main_thread_guard", False):
        return

    def request(self, method, url, *args, **kwargs):
        if not network_allowed():
            host = url.split("/")[2] if "://" in str(url) else "?"
            if log is not None:  # host only: calendar URLs carry a secret
                log(f"BLOCKED network call on the main thread: {method.upper()} {host}\n"
                    + "".join(traceback.format_stack(limit=12)))
            raise MainThreadNetworkError(f"network call to {host} on the main thread")
        return original(self, method, url, *args, **kwargs)

    request._main_thread_guard = True
    requests.Session.request = request
