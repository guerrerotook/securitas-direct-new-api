"""Record Home Assistant's reports of the integration using a deprecated name.

HA logs a warning when the integration uses a name HA has deprecated: an alias
or constant, or, from HA 2026.12, DeviceInfo (a dataclass since 2026.11) read
or written like a dict. From integration code HA only logs these reports, so
conftest.py installs this handler and fails any test during which one arrives.

This module must not import the integration: conftest.py installs the handler
before the integration's first import, so an import-time report is caught.
"""

import logging
import re
import sys

# The domain on its own: not part of securitas_direct or my-securitas.
_NAMES_INTEGRATION = re.compile(r"(?<![\w-])securitas(?![\w-])")


def _integration_on_stack() -> bool:
    frame = sys._getframe()
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module == "custom_components.securitas" or module.startswith(
            "custom_components.securitas."
        ):
            return True
        frame = frame.f_back
    return False


class HaDeprecationReports(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.reports: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if not (
            record.name == "homeassistant" or record.name.startswith("homeassistant.")
        ):
            return
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            message = f"{record.msg} {record.args!r}"
        # A report made with no HA frame helper set up does not name the
        # integration, so the call stack is checked as well.
        if "deprecat" in message.lower() and (
            _NAMES_INTEGRATION.search(message) or _integration_on_stack()
        ):
            self.reports.append(f"{record.name}: {message}")

    def drain(self) -> list[str]:
        """Return and clear the reports, taking the lock emit() runs under."""
        self.acquire()
        try:
            reports, self.reports = self.reports, []
        finally:
            self.release()
        return reports
