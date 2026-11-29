"""The deprecation guard records only HA's reports that blame this integration."""

import logging
import threading

from tests.ha_deprecation_guard import HaDeprecationReports

_FRAME_REPORT = "Detected that custom integration '%s' %s"


def _record(name: str, msg: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord(name, logging.WARNING, __file__, 1, msg, args, None)


def test_records_a_report_naming_the_integration():
    guard = HaDeprecationReports()
    guard.handle(
        _record(
            "homeassistant.helpers.frame",
            _FRAME_REPORT,
            "securitas",
            "uses a deprecated name",
        )
    )
    assert guard.drain() == [
        "homeassistant.helpers.frame: Detected that custom integration "
        "'securitas' uses a deprecated name"
    ]


def test_ignores_a_report_naming_an_integration_with_a_longer_name():
    guard = HaDeprecationReports()
    for other in ("securitas_direct", "securitas-direct", "my_securitas"):
        guard.handle(
            _record(
                "homeassistant.helpers.frame",
                _FRAME_REPORT,
                other,
                "uses a deprecated name",
            )
        )
    assert guard.drain() == []


def test_a_malformed_warning_from_another_library_does_not_raise():
    guard = HaDeprecationReports()
    guard.handle(_record("unrelated_library", "lookup %s %s", "one"))
    assert guard.drain() == []


def test_a_malformed_ha_report_naming_the_integration_is_still_recorded():
    guard = HaDeprecationReports()
    guard.handle(
        _record("homeassistant.helpers.frame", "deprecated %s %s", "securitas")
    )
    assert len(guard.drain()) == 1


def test_drain_waits_for_a_report_being_recorded():
    """A report added while the fixture drains is kept, not lost."""
    guard = HaDeprecationReports()
    guard.acquire()  # held by handle() while a report is recorded
    drained = threading.Event()
    worker = threading.Thread(target=lambda: (guard.drain(), drained.set()))
    worker.start()
    try:
        assert not drained.wait(0.2)
    finally:
        guard.release()
    worker.join(2)
    assert drained.is_set()


def _handle_from_module(module: str, guard: HaDeprecationReports) -> None:
    """Emit an unattributed report from code whose module is `module`."""
    record = _record("homeassistant.helpers.device_registry", "deprecated dict use")
    exec("guard.handle(record)", {"__name__": module, "guard": guard, "record": record})


def test_records_an_unattributed_report_made_from_integration_code():
    guard = HaDeprecationReports()
    _handle_from_module("custom_components.securitas.entity", guard)
    assert len(guard.drain()) == 1


def test_ignores_an_unattributed_report_made_from_a_similarly_named_integration():
    guard = HaDeprecationReports()
    _handle_from_module("custom_components.securitas_direct.entity", guard)
    assert guard.drain() == []
