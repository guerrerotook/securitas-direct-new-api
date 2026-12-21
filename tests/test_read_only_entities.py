"""Read-only mode as the entities see it.

The API client is the guarantee (see test_client_read_only.py); these tests
cover what the user meets first: no arm buttons on the alarm, and a clear
"read-only mode" error from any arm/disarm/lock/capture call instead of a
request that the client would refuse anyway.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
)
from homeassistant.components.lock import LockEntityFeature
from homeassistant.exceptions import ServiceValidationError

from custom_components.securitas.alarm_control_panel import (
    AnnexVerisureOwaAlarmPanel,
    InteriorVerisureOwaAlarmPanel,
    PerimeterVerisureOwaAlarmPanel,
)
from custom_components.securitas.camera import VerisureCamera
from custom_components.securitas.const import CONF_READ_ONLY
from custom_components.securitas.coordinators import CameraCoordinator, CameraData
from custom_components.securitas.verisure_owa_api import Installation
from custom_components.securitas.verisure_owa_api.const import STD_DEFAULTS
from custom_components.securitas.verisure_owa_api.models import (
    CameraDevice,
    LockFeatures,
    SmartLock,
)
from tests import test_ha_platforms
from tests.conftest import make_installation
from tests.test_alarm_panel import make_alarm
from tests.test_ha_platforms import _drain_lock_tasks, make_lock

NO_FEATURES = AlarmControlPanelEntityFeature(0)


def _alarm_config(read_only: bool) -> dict:
    return {**STD_DEFAULTS, "scan_interval": 120, CONF_READ_ONLY: read_only}


# ── Alarm panel ──────────────────────────────────────────────────────────────


class TestAlarmFeatures:
    def test_combined_panel_offers_no_arm_modes(self):
        alarm = make_alarm(config=_alarm_config(True))

        assert alarm.supported_features == NO_FEATURES

    def test_combined_panel_still_offers_them_when_not_read_only(self):
        """Control for the test above: the default config has arm modes."""
        alarm = make_alarm(config=_alarm_config(False))

        assert alarm.supported_features != NO_FEATURES

    @pytest.mark.parametrize(
        "panel_cls",
        [
            InteriorVerisureOwaAlarmPanel,
            PerimeterVerisureOwaAlarmPanel,
            AnnexVerisureOwaAlarmPanel,
        ],
    )
    def test_sub_panels_offer_no_arm_modes(self, panel_cls):
        alarm = make_alarm(
            config=_alarm_config(True), has_peri=True, panel_cls=panel_cls
        )

        assert alarm.supported_features == NO_FEATURES
        # The cached value HA compares with the entity registry, too.
        assert alarm._attr_supported_features == NO_FEATURES

    @pytest.mark.parametrize(
        "panel_cls", [InteriorVerisureOwaAlarmPanel, PerimeterVerisureOwaAlarmPanel]
    )
    def test_sub_panels_still_offer_them_when_not_read_only(self, panel_cls):
        alarm = make_alarm(
            config=_alarm_config(False), has_peri=True, panel_cls=panel_cls
        )

        assert alarm.supported_features != NO_FEATURES


class TestAlarmServices:
    async def test_arming_is_refused(self):
        alarm = make_alarm(config=_alarm_config(True))

        with pytest.raises(ServiceValidationError) as err:
            await alarm.async_alarm_arm_away()

        assert err.value.translation_key == "read_only_mode"
        alarm.client.arm_alarm.assert_not_called()

    async def test_disarming_is_refused(self):
        alarm = make_alarm(config=_alarm_config(True))
        alarm._state = AlarmControlPanelState.ARMED_AWAY

        with pytest.raises(ServiceValidationError) as err:
            await alarm.async_alarm_disarm()

        assert err.value.translation_key == "read_only_mode"
        alarm.client.disarm_alarm.assert_not_called()
        assert alarm._state == AlarmControlPanelState.ARMED_AWAY

    async def test_force_arming_is_refused(self):
        alarm = make_alarm(config=_alarm_config(True))

        with pytest.raises(ServiceValidationError) as err:
            await alarm.async_force_arm()

        assert err.value.translation_key == "read_only_mode"
        alarm.client.arm_alarm.assert_not_called()

    async def test_read_only_is_refused_before_the_pin_is_checked(self):
        """The read-only error wins over a wrong PIN: the PIN is not the issue."""
        alarm = make_alarm(config=_alarm_config(True), code="1234")

        with pytest.raises(ServiceValidationError) as err:
            await alarm.async_alarm_disarm("0000")

        assert err.value.translation_key == "read_only_mode"


# ── Lock ─────────────────────────────────────────────────────────────────────


def _lock(*, read_only: bool, with_latch: bool = False):
    lock_config = (
        SmartLock(
            location="Front door",
            features=LockFeatures(hold_back_latch_time=3, calibration_type=0),
        )
        if with_latch
        else None
    )
    return make_lock(
        config={"scan_interval": 120, CONF_READ_ONLY: read_only},
        lock_config=lock_config,
    )


class TestLock:
    @pytest.mark.parametrize("method", ["async_lock", "async_unlock", "async_open"])
    async def test_lock_actions_are_refused(self, method):
        lock = _lock(read_only=True)

        with pytest.raises(ServiceValidationError) as err:
            await getattr(lock, method)()

        assert err.value.translation_key == "read_only_mode"
        lock.client.change_lock_mode.assert_not_called()

    async def test_lock_on_arm_does_not_fire(self):
        """The integration's own auto-lock would be refused by the client; in
        read-only mode it does not try, so no "auto-lock failed" appears."""
        # Its helpers only; importing the class by name would re-run its tests.
        helpers = test_ha_platforms.TestVerisureLockAutoLockOnArm()
        lock = make_lock(
            initial_status="1",
            poll_status="2",
            config={"scan_interval": 120, CONF_READ_ONLY: True},
        )
        lock._client.change_lock_mode = AsyncMock(return_value=MagicMock())
        lock._lock_on_arm_circuits = ["interior"]
        coord = helpers._make_alarm_coord(helpers._state())
        lock._alarm_coordinator = coord
        lock._handle_alarm_coordinator_update()  # baseline

        coord.alarm_state = helpers._state(i="TOTAL")
        lock._handle_alarm_coordinator_update()
        await _drain_lock_tasks(lock)

        lock._client.change_lock_mode.assert_not_called()

    def test_lock_with_a_latch_offers_no_open_feature(self):
        assert _lock(read_only=True, with_latch=True).supported_features == (
            LockEntityFeature(0)
        )

    def test_lock_with_a_latch_still_offers_it_when_not_read_only(self):
        """Control for the test above."""
        assert _lock(read_only=False, with_latch=True).supported_features == (
            LockEntityFeature.OPEN
        )


# ── Cameras ──────────────────────────────────────────────────────────────────


def _camera(*, read_only: bool) -> VerisureCamera:
    coordinator = MagicMock(spec=CameraCoordinator)
    coordinator.data = CameraData(thumbnails={}, full_images={})
    coordinator.config_entry = None
    hub = MagicMock()
    hub.hass = None
    hub.capture_image = AsyncMock()
    return VerisureCamera(
        coordinator,
        hub,
        Installation(number="2654190", panel="SDVECU", alias="Casa"),
        CameraDevice(
            id="11",
            code=10,
            zone_id="QR10",
            name="Salon",
            device_type="QR",
            serial_number="36NEYYER",
        ),
        read_only=read_only,
    )


class TestCamera:
    async def test_capturing_a_new_picture_is_refused(self):
        camera = _camera(read_only=True)

        with pytest.raises(ServiceValidationError) as err:
            await camera.async_manual_capture()

        assert err.value.translation_key == "read_only_mode"
        camera._client.capture_image.assert_not_called()

    async def test_discovery_adds_no_capture_button(self):
        """The capture button only triggers a capture: it has no use here."""
        from custom_components.securitas import _discover_cameras

        hub = MagicMock()
        hub.get_camera_devices = AsyncMock(
            return_value=[
                CameraDevice(
                    id="11",
                    code=10,
                    zone_id="QR10",
                    name="Salon",
                    device_type="QR",
                    serial_number="36NEYYER",
                )
            ]
        )
        hub.hass = None
        camera_add = MagicMock()
        button_add = MagicMock()
        entry_data = {
            "camera_add_entities": camera_add,
            "button_add_entities": button_add,
            "config": {CONF_READ_ONLY: True},
        }

        with patch("custom_components.securitas.discovery.CameraCoordinator"):
            await _discover_cameras(
                MagicMock(), hub, make_installation(), entry_data, MagicMock()
            )

        camera_add.assert_called_once()
        button_add.assert_not_called()
