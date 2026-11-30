"""The deprecation guard records only HA's reports that blame this integration."""

import logging
import threading

import pytest
from homeassistant.components.climate import ClimateEntity
from homeassistant.helpers import deprecation, frame
from homeassistant.loader import async_get_integration

from tests.ha_deprecation_guard import HaDeprecationReports

_FRAME_REPORT = "Detected that custom integration '%s' uses a deprecated name"
_DEPRECATION_REPORT = "The deprecated function old was called from %s. Use new instead"
_OLD_DEPRECATION_REPORT = "old was called from %s, this is a deprecated function"
_PHRASINGS = [_FRAME_REPORT, _DEPRECATION_REPORT, _OLD_DEPRECATION_REPORT]


def _record(name: str, msg: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord(name, logging.WARNING, __file__, 1, msg, args, None)


@pytest.fixture
def guard(monkeypatch):
    """A guard that alone sees the reports HA makes during the test.

    The reports these tests make on purpose must not reach the suite-wide guard.
    """
    # HA logs each call site's report once per process.
    monkeypatch.setattr(frame, "_REPORTED_INTEGRATIONS", set())
    guard = HaDeprecationReports()
    loggers = [
        logging.getLogger(name) for name in ("homeassistant", "custom_components")
    ]
    for logger in loggers:
        monkeypatch.setattr(logger, "propagate", False)
        logger.addHandler(guard)
    yield guard
    for logger in loggers:
        logger.removeHandler(guard)


def _run_as(module: str, filename: str, code: str, **names: object) -> None:
    """Run `code` as module `module`; HA finds the integration from `filename`."""
    exec(compile(code, filename, "exec"), {"__name__": module, **names})


# ── HA's real reports ─────────────────────────────────────────────────────────


async def test_records_a_report_usage_ha_attributes_to_the_integration(hass, guard):
    _run_as(
        "tests.not_the_integration",
        "/config/custom_components/securitas/guard_a.py",
        "report_usage('uses a deprecated name (guard a)')",
        report_usage=frame.report_usage,
    )
    [report] = guard.drain()
    assert "custom integration 'securitas'" in report


async def test_ignores_a_report_usage_ha_attributes_to_another_integration(hass, guard):
    """Integration code on the stack does not matter when HA names the culprit."""
    await async_get_integration(hass, "light")
    _run_as(
        "custom_components.securitas.entity",
        "<guard_b>",
        "report_usage('uses a deprecated name (guard b)', integration_domain='light')",
        report_usage=frame.report_usage,
    )
    assert guard.drain() == []


def _deprecated_ha_function():
    def old() -> None:
        pass

    old.__module__ = "homeassistant.helpers.guard_test"
    return deprecation.deprecated_function("new")(old)


def test_records_a_deprecated_call_ha_attributes_to_the_integration(guard):
    _run_as(
        "tests.not_the_integration",
        "/config/custom_components/securitas/guard_c.py",
        "old()",
        old=_deprecated_ha_function(),
    )
    [report] = guard.drain()
    assert "was called from securitas" in report


def test_ignores_a_deprecated_call_ha_attributes_to_another_integration(guard):
    _run_as(
        "custom_components.securitas.entity",
        "/config/custom_components/other/guard_d.py",
        "old()",
        old=_deprecated_ha_function(),
    )
    assert guard.drain() == []


@pytest.mark.skipif(
    not hasattr(deprecation, "migrate_deprecated_entity_members"),
    reason="this HA deprecates no entity members",
)
def test_records_an_entity_class_providing_a_deprecated_member(guard):
    """HA logs this report on the logger of the integration's own module."""
    _run_as(
        "custom_components.securitas.guard_e",
        "<guard_e>",
        "class Thermostat(ClimateEntity):\n    _attr_temperature_unit = 'C'\n",
        ClimateEntity=ClimateEntity,
    )
    [report] = guard.drain()
    assert "provides the deprecated _attr_temperature_unit" in report


def test_a_mapping_style_ha_warning_missing_its_key_does_not_raise(monkeypatch):
    """The caller logging a malformed warning sees no error from the guard.

    The logger does not propagate: pytest's own log capture raises on a
    malformed message.
    """
    guard = HaDeprecationReports()
    logger = logging.getLogger("homeassistant.guard_test.malformed")
    monkeypatch.setattr(logger, "propagate", False)
    logger.addHandler(guard)
    try:
        logger.warning(
            "Detected that custom integration 'securitas' uses a deprecated %(what)s",
            {"other": "name"},
        )
    finally:
        logger.removeHandler(guard)
    assert len(guard.drain()) == 1


# ── How a report names the integration ────────────────────────────────────────


@pytest.mark.parametrize("phrasing", _PHRASINGS)
def test_records_a_report_naming_the_integration(phrasing):
    guard = HaDeprecationReports()
    guard.handle(_record("homeassistant.helpers.frame", phrasing, "securitas"))
    assert len(guard.drain()) == 1


def test_records_a_report_naming_the_integration_as_a_core_one():
    guard = HaDeprecationReports()
    guard.handle(
        _record(
            "homeassistant.helpers.frame",
            "Detected that integration 'securitas' uses a deprecated name",
        )
    )
    assert len(guard.drain()) == 1


@pytest.mark.parametrize("phrasing", _PHRASINGS)
@pytest.mark.parametrize(
    "other", ["securitas_direct", "securitas-direct", "my_securitas"]
)
def test_ignores_a_report_naming_an_integration_with_a_longer_name(phrasing, other):
    guard = HaDeprecationReports()
    guard.handle(_record("homeassistant.helpers.frame", phrasing, other))
    assert guard.drain() == []


def test_a_named_integration_outranks_integration_code_on_the_stack():
    guard = HaDeprecationReports()
    _handle_from_module(
        "custom_components.securitas.entity",
        guard,
        _record("homeassistant.helpers.frame", _FRAME_REPORT, "light"),
    )
    assert guard.drain() == []


class _UnformattableRecord(logging.LogRecord):
    def getMessage(self) -> str:
        pytest.fail("a warning from outside HA was formatted")


def test_a_warning_from_another_library_is_never_formatted():
    guard = HaDeprecationReports()
    guard.handle(
        _UnformattableRecord(
            "unrelated_library", logging.WARNING, __file__, 1, "x", (), None
        )
    )
    assert guard.drain() == []


def test_a_malformed_ha_report_naming_the_integration_is_still_recorded():
    guard = HaDeprecationReports()
    guard.handle(
        _record(
            "homeassistant.helpers.frame",
            "Detected that custom integration 'securitas' uses a deprecated %s %s",
            "name",
        )
    )
    assert len(guard.drain()) == 1


def test_drain_waits_for_a_report_being_recorded_and_keeps_it():
    """A report being recorded while the suite drains is returned exactly once."""
    paused = threading.Event()
    resume = threading.Event()

    class _PausingRecord(logging.LogRecord):
        def getMessage(self) -> str:
            paused.set()
            resume.wait(5)
            return super().getMessage()

    guard = HaDeprecationReports()
    record = _PausingRecord(
        "homeassistant.helpers.frame",
        logging.WARNING,
        __file__,
        1,
        _FRAME_REPORT,
        ("securitas",),
        None,
    )
    recorder = threading.Thread(target=guard.handle, args=(record,))
    recorder.start()
    assert paused.wait(5)
    first: list[str] = []
    drainer = threading.Thread(target=lambda: first.extend(guard.drain()))
    drainer.start()
    drainer.join(0.1)
    drain_finished_while_paused = not drainer.is_alive()
    resume.set()
    recorder.join(5)
    drainer.join(5)
    assert not drain_finished_while_paused
    assert first + guard.drain() == [
        "homeassistant.helpers.frame: Detected that custom integration "
        "'securitas' uses a deprecated name"
    ]


# ── Reports that name no integration ──────────────────────────────────────────


def _handle_from_module(
    module: str, guard: HaDeprecationReports, record: logging.LogRecord | None = None
) -> None:
    """Hand `guard` a report from code whose module is `module`."""
    if record is None:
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
