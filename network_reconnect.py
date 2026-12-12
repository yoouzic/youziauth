# Copyright (C) 2026 yoouzic
# SPDX-License-Identifier: GPL-3.0-only
"""Turn a burst of Windows link notifications into one wake-up for a monitor."""

from __future__ import annotations

import threading
from contextlib import contextmanager


# A Wi-Fi connection, IP assignment and Windows connectivity hint commonly arrive
# together. Don't extend the deadline on every event: a noisy adapter can't starve us.
SETTLE_SECONDS = 0.45


@contextmanager
def watch_reconnect(wake_event: threading.Event, *, changed: threading.Event | None = None):
    """Wake the existing loop only. No credentials or network work in callbacks."""
    from windows_network_events import watch_network_changes

    lock = threading.Lock()
    timer = None
    closed = False

    def wake():
        nonlocal timer
        with lock:
            timer = None
            if not closed:
                if changed is not None:
                    changed.set()
                wake_event.set()

    def notify():
        nonlocal timer
        with lock:
            if not closed and timer is None:
                timer = threading.Timer(SETTLE_SECONDS, wake)
                timer.daemon = True
                timer.start()

    with watch_network_changes(notify):
        try:
            yield
        finally:
            with lock:
                closed = True
                if timer is not None:
                    timer.cancel()
