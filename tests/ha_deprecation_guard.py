"""Record Home Assistant's reports of the integration using a deprecated name.

HA logs a warning when the integration uses a name HA has deprecated: an alias
or constant, or, from HA 2026.12, DeviceInfo (a dataclass since 2026.11) read
or written like a dict. From integration code HA only logs these reports, so
conftest.py installs this handler and fails any test during which one arrives.

This module must not import the integration: conftest.py installs the handler
before the integration's first import, so a report made while conftest.py or a
collected test file first imports a module is caught too.
"""

import logging
import os
import re
import sys

import homeassistant

_HA_SOURCE = os.path.dirname(homeassistant.__file__) + os.sep

# How HA names the integration it blames: frame.report_usage writes
# "integration 'x'" (or "custom integration 'x'"), helpers/deprecation.py
# writes "was <verb> from x." (HA 2025.2: "was <verb> from x,").
_BLAMED_INTEGRATION = re.compile(
    r"\bintegration '([\w-]+)'|\bwas \w+ from ([\w-]+)[.,]"
)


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


def _from_ha(record: logging.LogRecord) -> bool:
    # Some reports go to the logger of the module at fault, the integration's
    # own, but are still logged by HA's code.
    return (
        record.name == "homeassistant"
        or record.name.startswith("homeassistant.")
        or record.pathname.startswith(_HA_SOURCE)
    )


class HaDeprecationReports(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.reports: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if not _from_ha(record):
            return
        try:
            message = record.getMessage()
        except Exception:  # a bad warning must not break the code under test
            message = f"{record.msg} {record.args!r}"
        if "deprecat" not in message.lower():
            return
        if named := _BLAMED_INTEGRATION.search(message):
            ours = (named[1] or named[2]) == "securitas"
        else:
            # A report HA could not attribute, for example one made with no
            # HA frame helper set up.
            ours = _integration_on_stack()
        if ours:
            self.reports.append(f"{record.name}: {message}")

    def drain(self) -> list[str]:
        """Return and clear the reports, under the lock emit() runs under."""
        with self.lock:
            reports, self.reports = self.reports, []
        return reports
