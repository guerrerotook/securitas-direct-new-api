"""Read-only mode as the entities see it.

The API client is the guarantee (see test_client_read_only.py); these tests
cover what the user meets first: no arm buttons on the alarm, and a clear
"read-only mode" error from any disarm/lock/capture call instead of a request
that the client would refuse anyway. The last class runs the full stack with
two entries for one installation.
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
)
from homeassistant.components.lock import LockEntityFeature
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.securitas import (
    DOMAIN,
    _async_entry_unloaded,
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.securitas.alarm_control_panel import (
    AnnexVerisureOwaAlarmPanel,
    InteriorVerisureOwaAlarmPanel,
    PerimeterVerisureOwaAlarmPanel,
)
from custom_components.securitas.camera import VerisureCamera
from custom_components.securitas.config_flow import FlowHandler
from custom_components.securitas.const import CONF_INSTALLATION, CONF_READ_ONLY
from custom_components.securitas.coordinators import CameraCoordinator, CameraData
from custom_components.securitas.verisure_owa_api import Installation
from custom_components.securitas.verisure_owa_api.const import STD_DEFAULTS
from custom_components.securitas.verisure_owa_api.exceptions import ReadOnlyModeError
from custom_components.securitas.verisure_owa_api.models import (
    CameraDevice,
    LockFeatures,
    SmartLock,
)
from tests import test_ha_platforms
from tests.conftest import make_config_entry_data, make_installation
from tests.ha_harness import MockConfigEntry
from tests.mock_graphql import queue_standard_setup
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

    async def test_a_lock_unlocking_with_nothing_armed_gets_nothing_to_do(self):
        """With the circuits known to be disarmed, there is nothing to refuse.

        False would make every unlock warn "Auto-disarm failed".
        """
        alarm = make_alarm(config=_alarm_config(True))
        alarm.coordinator.record_confirmed_proto_code("D")

        assert await alarm.execute_partial_disarm(["interior"]) is None

        alarm.client.disarm_alarm.assert_not_called()

    async def test_a_lock_unlocking_with_the_circuit_armed_is_refused(self):
        alarm = make_alarm(config=_alarm_config(True))
        alarm.coordinator.record_confirmed_proto_code("T")

        assert await alarm.execute_partial_disarm(["interior"]) is False

        alarm.client.disarm_alarm.assert_not_called()

    async def test_a_lock_in_another_entry_cannot_disarm_it(self):
        """A lock's unlock-disarm reaches the panel through main_panel_for().

        With two entries for one installation, the lock may belong to the
        entry that is not read-only; the panel refuses it all the same. It
        reports a failed disarm (False), as the lock's callers expect, rather
        than raising into the unlock running beside it. Here the alarm state
        is not known yet, so the circuit may be armed.
        """
        alarm = make_alarm(config=_alarm_config(True))
        alarm._state = AlarmControlPanelState.ARMED_AWAY

        assert await alarm.execute_partial_disarm(["interior"]) is False

        alarm.client.disarm_alarm.assert_not_called()
        assert alarm._state == AlarmControlPanelState.ARMED_AWAY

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

    async def test_a_capture_the_client_refuses_raises_the_read_only_error(self):
        """Another entry may hold the installation read-only on the shared client.

        The camera's own option is off, so the client refuses the capture.
        Reporting success would let a script use an old picture as new.
        """
        camera = _camera(read_only=False)
        camera._client.capture_image.side_effect = ReadOnlyModeError("RequestImages")

        with (
            patch("custom_components.securitas.camera.inject_ha_event") as inject,
            pytest.raises(ServiceValidationError) as err,
        ):
            await camera.async_manual_capture()

        assert err.value.translation_key == "read_only_mode"
        inject.assert_not_called()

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


# ── Two entries for one installation (full stack, real client) ──────────────


class TestTwoEntriesForOneInstallation:
    """A duplicate entry for the installation cannot lift read-only mode."""

    NUMINST = "123456"

    @pytest.fixture
    async def setup_entry(self, hass, mock_server):
        """Set up entries through async_setup_entry; unload them afterwards."""
        loaded: list[MockConfigEntry] = []

        async def _setup(
            name: str, *, read_only: bool, fail: bool = False
        ) -> MockConfigEntry:
            """Set up an entry; with ``fail``, setup fails after taking its holds."""
            queue_standard_setup(mock_server, numinst=self.NUMINST)
            # As the config flow creates it: the option in data, no options
            # yet. Options would make the update listener resync and reload
            # the entry when setup saves the refresh token.
            data = make_config_entry_data(delay_check_operation=0)
            data[CONF_INSTALLATION] = self.NUMINST
            data[CONF_READ_ONLY] = read_only
            entry = MockConfigEntry(
                domain=DOMAIN,
                data=data,
                unique_id=name,
                version=FlowHandler.VERSION,
                minor_version=FlowHandler.MINOR_VERSION,
            )
            entry.add_to_hass(hass)
            with (
                patch(
                    "custom_components.securitas.async_get_clientsession",
                    return_value=mock_server.make_http_client(),
                ),
                patch(
                    "homeassistant.config_entries.ConfigEntries"
                    ".async_forward_entry_setups",
                    return_value=True,
                    side_effect=HomeAssistantError("platform failed") if fail else None,
                ),
            ):
                if fail:
                    with pytest.raises(HomeAssistantError):
                        await async_setup_entry(hass, entry)
                else:
                    assert await async_setup_entry(hass, entry) is True
            loaded.append(entry)
            return entry

        yield _setup

        # Run anything setup scheduled, such as a reload, while the test owns it.
        await hass.async_block_till_done()
        for entry in reversed(loaded):
            entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
            for key in (
                "alarm_coordinator",
                "sentinel_coordinator",
                "lock_coordinator",
                "activity_coordinator",
            ):
                if (coord := entry_data.get(key)) is not None:
                    with contextlib.suppress(Exception):
                        await coord.async_shutdown()
            with (
                contextlib.suppress(Exception),
                patch(
                    "homeassistant.config_entries.ConfigEntries.async_unload_platforms",
                    return_value=True,
                ),
            ):
                await async_unload_entry(hass, entry)

    def _client(self, hass, entry):
        return hass.data[DOMAIN][entry.entry_id]["hub"].client

    async def test_a_normal_entry_set_up_after_a_read_only_one_keeps_it(
        self, hass, setup_entry
    ):
        read_only = await setup_entry("read-only", read_only=True)
        normal = await setup_entry("normal", read_only=False)

        client = self._client(hass, normal)
        assert client is self._client(hass, read_only)
        assert client.read_only_installations == frozenset({self.NUMINST})

    async def test_unloading_the_read_only_entry_lifts_it(self, hass, setup_entry):
        read_only = await setup_entry("read-only", read_only=True)
        normal = await setup_entry("normal", read_only=False)
        client = self._client(hass, normal)

        with patch(
            "homeassistant.config_entries.ConfigEntries.async_unload_platforms",
            return_value=True,
        ):
            assert await async_unload_entry(hass, read_only) is True

        assert client.read_only_installations == frozenset()

    @pytest.mark.parametrize("cleanup", ["disable", "delete"])
    async def test_a_failed_read_only_entry_lets_go_once_disabled_or_deleted(
        self, hass, setup_entry, cleanup
    ):
        """A setup that fails after taking its hold is never unloaded.

        Home Assistant then cleans it up through _async_entry_unloaded (when
        it is disabled) or async_remove_entry (when it is deleted), which must
        drop the hold, or the normal entry stays unable to act.
        """
        normal = await setup_entry("normal", read_only=False)
        failed = await setup_entry("read-only", read_only=True, fail=True)
        client = self._client(hass, normal)
        assert client.read_only_installations == frozenset({self.NUMINST})

        if cleanup == "disable":
            await _async_entry_unloaded(hass, failed)
        else:
            await async_remove_entry(hass, failed)

        assert client.read_only_installations == frozenset()
