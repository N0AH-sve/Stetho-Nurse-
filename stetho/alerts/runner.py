"""Runs the alerts in a thread of their own: a slow channel must not slow down the readings."""

import logging
import threading
from datetime import UTC, datetime

from stetho.alerts.engine import Alerts
from stetho.errors import summarise_error
from stetho.probe import ProbeReport

_LOG = logging.getLogger(__name__)


class AlertRunner:
    def __init__(self, alerts: Alerts) -> None:
        self._alerts = alerts
        self._latest: ProbeReport | None = None
        self._lock = threading.Lock()
        self._wake = threading.Event()

    def notify(self, report: ProbeReport) -> None:
        """Called by the probe. Only the latest reading counts: the others are not waited for."""
        with self._lock:
            self._latest = report
        self._wake.set()

    def run_once(self) -> None:
        """Follow the latest reading, if there is one that was not followed yet."""
        with self._lock:
            report, self._latest = self._latest, None
        if report is None:
            return
        try:
            self._alerts.run_pass(report, datetime.now(UTC))
        except Exception as error:  # noqa: BLE001 - monitoring must go on
            summary = summarise_error(error)
            calls = "".join(f"\n  {call}" for call in summary.calls)
            _LOG.error("alert pass failed: %s%s", summary.error_type, calls)

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            if self._wake.wait(1):
                self._wake.clear()
                self.run_once()
