"""Base Verisure OWA alarm panel: coordinator integration, arm/disarm
flow, force-arm context, and arming-exception notifications.

Sub-panels (Combined, Interior, Perimeter, Annex) live in _panels.py and
inherit the bulk of their behaviour from BaseVerisureOwaAlarmPanel here.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import uuid
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any, Literal

import homeassistant.components.alarm_control_panel as alarm
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature,  # type: ignore[attr-defined]
    CodeFormat,  # type: ignore[attr-defined]
)
from homeassistant.components.alarm_control_panel.const import AlarmControlPanelState
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceNotFound,
    ServiceValidationError,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .. import (
    CONF_CODE_ARM_REQUIRED,
    CONF_FORCE_ARM_NOTIFICATIONS,
    CONF_NOTIFY_GROUP,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    VerisureHub,
    _async_notify,
    _notify,
)
from ..const import (
    CIRCUIT_ANNEX,
    CIRCUIT_INTERIOR,
    CIRCUIT_PERIMETER,
    CONF_AUTO_FORCE_ARM,
    CONF_AUTO_FORCE_ARM_ACTIVE,
    CONF_CODE_HASH,
    CONF_CODE_IS_NUMERIC,
    CONF_OPERATION_POLL_TIMEOUT,
    CONF_READ_ONLY,
    CONF_UNSUPPORTED_COMMANDS,
    DEFAULT_AUTO_FORCE_ARM,
    DEFAULT_OPERATION_POLL_TIMEOUT,
    MORE_INFO_ELEMENT,
    PROJECT_URL,
)
from ..coordinators import (
    AlarmCoordinator,
    AlarmStatusData,
    ForceArmAlert,
    InstallationOperation,
    OperationKind,
)
from ..entity import VerisureEntity, read_only_error
from ..events import (
    ARMING_EXCEPTION_DISMISSED_EVENT_TYPE,
    ARMING_EXCEPTION_EVENT_TYPE,
    DISMISSAL_REASON_INTEGRATION_RELOAD,
    DISMISSAL_REASON_USER_ARM,
    DISMISSAL_REASON_USER_DISARM,
    FORCE_ARM_EXPIRED_EVENT_TYPE,
    DismissalReason,
    fire_event,
    inject_ha_event,
)
from ..notification_translations import (
    get_exception_status_label,
    get_notification_strings,
)
from ..pin_crypto import verify_pin
from ..verisure_owa_api import (
    PROTO_DISARMED,
    PROTO_TO_STATE,
    STATE_LABELS,
    STATE_TO_COMMAND,
    ArmingExceptionError,
    Installation,
    OperationStatus,
    VerisureOwaError,
    VerisureOwaState,
    is_proto_letter,
)
from ..verisure_owa_api.command_resolver import (
    ALARM_STATE_TO_PROTO,
    PROTO_TO_ALARM_STATE,
    AlarmState,
    AnnexMode,
    CommandResolver,
    CommandStep,
    InteriorMode,
    PerimeterMode,
)
from ..verisure_owa_api.exceptions import OperationTimeoutError
from ..verisure_owa_api.models import ActivityCategory, ActivityException

# Map HA alarm state names to config keys
HA_STATE_TO_CONF_KEY: dict[str, str] = {
    AlarmControlPanelState.ARMED_HOME: "map_home",
    AlarmControlPanelState.ARMED_AWAY: "map_away",
    AlarmControlPanelState.ARMED_NIGHT: "map_night",
    AlarmControlPanelState.ARMED_CUSTOM_BYPASS: "map_custom",
    AlarmControlPanelState.ARMED_VACATION: "map_vacation",
}

_LOGGER = logging.getLogger(__name__)

# The all-axes-off target. A transition to this state is a full disarm, which
# is unconditional (DARM* commands clear their axis regardless of the current
# state) and therefore safe to issue even when the current state is unknown.
_FULLY_DISARMED = PROTO_TO_ALARM_STATE[PROTO_DISARMED]


class _UnrecognisedStateError(VerisureOwaError):
    """A transition refused because the alarm reports a state code this
    integration doesn't model."""

    def __init__(self, proto_code: str) -> None:
        super().__init__(
            f"Alarm is in unknown state '{proto_code}'. "
            f"Please open an issue at {PROJECT_URL}/issues "
            "including this state code."
        )
        self.proto_code = proto_code


def _cancel_timer(unsub: Callable[[], None] | None) -> None:
    """Cancel a pending ``async_call_later`` timer, if any."""
    if unsub is not None:
        unsub()


def _modelled_state(proto_code: str | None) -> AlarmState | None:
    """The AlarmState a proto code stands for, or None if it is missing or
    one we don't model (e.g. 'N' after a central-station reset)."""
    if proto_code is None:
        return None
    return PROTO_TO_ALARM_STATE.get(proto_code)


def _group_arm_exceptions(exceptions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group raw exception dicts by (alias, device_type) when statuses differ.

    Two entries with the same ``(alias, device_type)`` and different statuses
    (e.g. a QR camera reporting both ``battery_low`` and ``supervision``) are
    merged into one entry. Entries with the same ``(alias, device_type)`` and
    the same status — or with no status — are kept separate because the API
    sends no zone id and identical entries more likely represent two sensors
    that share a name.
    """
    grouped: list[dict[str, Any]] = []
    for exc in exceptions:
        alias = str(exc.get("alias") or "unknown")
        device_type = str(exc.get("deviceType") or exc.get("device_type") or "")
        raw_val = exc.get("status")
        raw_status = "" if raw_val is None else str(raw_val).strip()
        if not raw_status:
            grouped.append({"alias": alias, "device_type": device_type, "statuses": []})
            continue
        status_key = ActivityException(status=raw_status).status_key
        for entry in grouped:
            if (
                entry["alias"] == alias
                and entry["device_type"] == device_type
                and entry["statuses"]
                and status_key not in entry["statuses"]
            ):
                entry["statuses"].append(status_key)
                break
        else:
            grouped.append(
                {
                    "alias": alias,
                    "device_type": device_type,
                    "statuses": [status_key],
                }
            )
    return grouped


def _has_non_open_exceptions(grouped: list[dict[str, Any]]) -> bool:
    """Return True iff any grouped exception carries a status other than 'open'."""
    return any(
        status != "open" for entry in grouped for status in entry.get("statuses", [])
    )


def _format_exception_lines(
    hass: HomeAssistant,
    raw_exceptions: list[dict[str, Any]],
    fallback_zones: list[str],
) -> tuple[list[str], bool]:
    """Format exception lines for notifications and report if any are non-open."""
    if raw_exceptions:
        grouped = _group_arm_exceptions(raw_exceptions)
        non_open = _has_non_open_exceptions(grouped)
        lines: list[str] = []
        for entry in grouped:
            alias = entry["alias"]
            statuses = entry["statuses"]
            if non_open and statuses:
                labels = ", ".join(
                    get_exception_status_label(hass, status) for status in statuses
                )
                lines.append(f"{alias} ({labels})")
            else:
                lines.append(alias)
        return lines, non_open

    return [str(zone) for zone in fallback_zones], False


# A generous multiple of the poll timeout: an arm makes several confirmation
# polls (see _execute_transition's retries and the resolver's steps).
_MAX_POLLS_PER_OPERATION = 12


def _read_auto_force_active_for_installation(
    config: Mapping[str, Any], installation_number: str
) -> bool:
    """Read this installation's server-side auto-force-arm active flag."""
    raw = config.get(CONF_AUTO_FORCE_ARM_ACTIVE)
    if isinstance(raw, dict):
        return bool(raw.get(installation_number, False))
    if isinstance(raw, bool):
        return raw
    return False


def _to_activity_exception(exc: dict[str, Any]) -> ActivityException:
    """Build an ActivityException safely from a raw exception dict."""
    raw_val = exc.get("status")
    raw_status = "" if raw_val is None else str(raw_val).strip()
    alias = str(exc.get("alias") or "")
    device_type = str(exc.get("deviceType") or exc.get("device_type") or "")
    return ActivityException(status=raw_status, device_type=device_type, alias=alias)


def _read_unsupported_for_installation(
    config: Mapping[str, Any], installation_number: str
) -> list[str]:
    """Pull this installation's persisted unsupported-commands list.

    ``config[CONF_UNSUPPORTED_COMMANDS]`` may be in one of three shapes:

    - **Missing / empty** — return ``[]``.
    - **Dict** (current format, keyed by ``installation.number`` as str) —
      return that installation's slot, or ``[]`` if it has none.
    - **List** (v5.0.1-pre legacy format, a single flat list applied to
      every installation on the entry) — return the list verbatim. Each
      installation reading the legacy format sees the same rejections;
      they get re-keyed under their own slot by ``_persist_unsupported``
      on the next write.
    """
    raw = config.get(CONF_UNSUPPORTED_COMMANDS)
    if isinstance(raw, dict):
        return list(raw.get(installation_number, []))
    if isinstance(raw, list):
        return list(raw)
    return []


def build_partial_disarm_target(current: AlarmState, circuits: list[str]) -> AlarmState:
    """Build an AlarmState that disarms ``circuits`` and keeps the rest.

    Unknown circuit names are silently ignored — the caller validates
    against ``LOCK_CIRCUITS``.
    """
    return AlarmState(
        interior=(
            InteriorMode.OFF if CIRCUIT_INTERIOR in circuits else current.interior
        ),
        perimeter=(
            PerimeterMode.OFF if CIRCUIT_PERIMETER in circuits else current.perimeter
        ),
        annex=(AnnexMode.OFF if CIRCUIT_ANNEX in circuits else current.annex),
    )


def armed_circuits(state: AlarmState) -> set[str]:
    """Return the set of circuit labels currently armed (mode != OFF)."""
    armed: set[str] = set()
    if state.interior != InteriorMode.OFF:
        armed.add(CIRCUIT_INTERIOR)
    if state.perimeter != PerimeterMode.OFF:
        armed.add(CIRCUIT_PERIMETER)
    if state.annex != AnnexMode.OFF:
        armed.add(CIRCUIT_ANNEX)
    return armed


class BaseVerisureOwaAlarmPanel(  # type: ignore[override]
    VerisureEntity,
    CoordinatorEntity[AlarmCoordinator],
    alarm.AlarmControlPanelEntity,
):
    """Representation of a Verisure alarm status."""

    _attr_has_entity_name = False
    # The combined Main panel exposes a user-editable mapping per HA alarm
    # state, so a panel-rejected command is a config issue — the rejection
    # notification points the user at the mappings UI. Sub-panels override
    # this to False (no mapping; the right action is to drop the feature).
    _is_mappable: bool = True

    def __init__(
        self,
        installation: Installation,
        client: VerisureHub,
        coordinator: AlarmCoordinator,
        config: Mapping[str, Any],
    ) -> None:
        """Initialize the Verisure alarm panel.

        ``config`` is this entry's settings: the hub is shared by every entry
        signed in to the same account, so its own ``config`` is that of
        whichever entry signed in first (#643).
        """
        CoordinatorEntity.__init__(self, coordinator)  # type: ignore[arg-type]
        VerisureEntity.__init__(self, installation, client)
        self._config = config
        self._device: str = installation.address
        self._attr_name = installation.alias
        self._attr_unique_id: str | None = f"v4_securitas_direct.{installation.number}"
        self._time: datetime.datetime = datetime.datetime.now()
        self._message: str = ""
        self._attr_extra_state_attributes: dict[str, Any] = {}
        # Use one integration-wide extension of HA's native alarm More Info
        # control. The custom element composes the stock control and adds the
        # Verisure force-arm exception UI only while an exception is active.
        self._attr_extra_state_attributes["custom_ui_more_info"] = MORE_INFO_ELEMENT
        # Advertise the auto-force-arm gate and active toggle to the frontend.
        # ``auto_force_arm_enabled`` is static per config (an options change
        # reloads the entry); ``auto_force_arm_active`` is updated in place via
        # ``verisure_owa.set_auto_force_arm`` without reloading.
        self._attr_extra_state_attributes["auto_force_arm_enabled"] = bool(
            self._config.get(CONF_AUTO_FORCE_ARM, DEFAULT_AUTO_FORCE_ARM)
        )
        self._auto_force_active: bool = _read_auto_force_active_for_installation(
            config, installation.number
        )
        self._attr_extra_state_attributes["auto_force_arm_active"] = (
            self._auto_force_active
        )
        self._has_peri = coordinator.has_peri
        self._has_annex = coordinator.has_annex
        self._last_proto_code: str | None = None
        # Last proto code we warned about; dedupes the per-poll spam.
        self._last_unmapped_logged: str | None = None
        self._resolver = CommandResolver(
            has_peri=self._has_peri,
            unsupported=_read_unsupported_for_installation(config, installation.number),
        )

        # Build outgoing map: HA state -> API command string
        # Build incoming map: protomResponse code -> HA state
        # Build state map: HA state -> VerisureOwaState (for resolver)
        self._command_map: dict[str, str] = {}
        self._status_map: dict[str, str] = {}
        self._securitas_state_map: dict[str, VerisureOwaState] = {}

        for ha_state, conf_key in HA_STATE_TO_CONF_KEY.items():
            sec_state_str = self._config.get(conf_key)
            if not sec_state_str:
                continue
            sec_state = VerisureOwaState(sec_state_str)
            if sec_state == VerisureOwaState.NOT_USED:
                continue
            # Annex-bearing targets reach the panel via the multi-step
            # CommandResolver (ARMANNEX1/DARMANNEX1 + interior/peri commands)
            # rather than the flat STATE_TO_COMMAND wire mapping. The map is
            # only consulted for supported_features membership, so an empty
            # placeholder for annex targets is enough.
            self._command_map[ha_state] = STATE_TO_COMMAND.get(sec_state, "")
            self._securitas_state_map[ha_state] = sec_state
            for code, proto_state in PROTO_TO_STATE.items():
                if proto_state == sec_state and code not in self._status_map:
                    self._status_map[code] = ha_state
                    break
        scan_seconds = self._config.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        # _update_interval is also used as the retention window for force-arm
        # context, so keep it at DEFAULT_SCAN_INTERVAL when polling is off.
        self._update_interval: timedelta = timedelta(
            seconds=scan_seconds if scan_seconds > 0 else DEFAULT_SCAN_INTERVAL
        )
        # Read-only mode: no arm modes offered, every action refused.
        self._read_only: bool = bool(self._config.get(CONF_READ_ONLY, False))
        self._code_hash: str | None = self._config.get(CONF_CODE_HASH, None)
        self._attr_code_format: CodeFormat | None = None
        if self._code_hash:
            is_numeric = self._config.get(CONF_CODE_IS_NUMERIC, False)
            self._attr_code_format = (
                CodeFormat.NUMBER if is_numeric else CodeFormat.TEXT
            )
        self._attr_code_arm_required: bool = (
            self._config.get(CONF_CODE_ARM_REQUIRED, False)
            if self._code_hash
            else False
        )

        self._last_arm_result: OperationStatus | None = None
        # Counts arm presses on this panel; a waiting arm that is no longer
        # the latest press has been overtaken and is dropped.
        self._arm_presses = 0

        # Arming-exception context: stored when arming is blocked by sensors
        # (e.g. an open window).  ``allow_forcing`` controls whether it can be
        # consumed by force-arm; non-forceable Spanish panels still retain the
        # context long enough to show the affected sensor names and dismiss the
        # warning cleanly.
        self._force_context: dict[str, Any] | None = None
        self._force_arm_expiry_unsub: Callable[[], None] | None = None
        self._last_handled_event_id: str | None = None

    @property
    def _auto_force_is_active(self) -> bool:
        """True iff both the installation gate and the active toggle are on."""
        return (
            bool(self._config.get(CONF_AUTO_FORCE_ARM, DEFAULT_AUTO_FORCE_ARM))
            and self._auto_force_active
        )

    def _set_auto_force_active_local(self, enabled: bool) -> None:
        """Update this panel's in-memory active flag and push HA state."""
        self._auto_force_active = enabled
        self._attr_extra_state_attributes["auto_force_arm_active"] = enabled
        if self.hass is not None:
            self.async_write_ha_state()

    async def async_set_auto_force_arm(self, enabled: bool) -> None:
        """Turn server-side auto-force-arm on or off for this installation.

        Persists to ``entry.data[CONF_AUTO_FORCE_ARM_ACTIVE]`` (outside
        ``_OPTIONS_MANAGED_FIELDS`` so it does not reload the config entry)
        and updates every sibling panel on the installation in place.
        """
        enabled = bool(enabled)
        if enabled and not self._config.get(
            CONF_AUTO_FORCE_ARM, DEFAULT_AUTO_FORCE_ARM
        ):
            raise ServiceValidationError(
                "Auto-force-arm is disabled in integration settings"
            )
        entry = self.coordinator.config_entry
        installation_num = self._installation.number
        if entry is not None:
            existing = entry.data.get(CONF_AUTO_FORCE_ARM_ACTIVE)
            current_map: dict[str, bool] = (
                {str(k): bool(v) for k, v in existing.items()}
                if isinstance(existing, dict)
                else {}
            )
            if current_map.get(installation_num) != enabled:
                new_map = {**current_map, installation_num: enabled}
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, CONF_AUTO_FORCE_ARM_ACTIVE: new_map},
                )
        if isinstance(self._config, dict):
            raw_cfg = self._config.get(CONF_AUTO_FORCE_ARM_ACTIVE)
            cfg_map = (
                {str(k): bool(v) for k, v in raw_cfg.items()}
                if isinstance(raw_cfg, dict)
                else {}
            )
            cfg_map[installation_num] = enabled
            self._config[CONF_AUTO_FORCE_ARM_ACTIVE] = cfg_map
        for panel in self._siblings_on_installation():
            panel._set_auto_force_active_local(enabled)  # pylint: disable=protected-access

    async def async_added_to_hass(self) -> None:
        """Register event listeners when added to HA."""
        await super().async_added_to_hass()
        if self._notifications_enabled:
            self._register_arming_exception_handler()
            self.async_on_remove(
                self.hass.bus.async_listen(
                    "mobile_app_notification_action",
                    self._handle_mobile_action,
                )
            )

    @callback
    def _handle_mobile_action(self, event: Event) -> None:
        """Handle Force Arm / Cancel taps from mobile notification.

        The action names retain the SECURITAS_ prefix for the v5 deprecation
        window: this integration both sends them (see _async_notify_arm_exceptions)
        and listens for them here, but a user could have a custom automation
        hooked to mobile_app_notification_action matching these strings.
        Renamed to VERISURE_OWA_FORCE_ARM_<num> in v6 with release-note
        guidance for affected users.
        """
        action = event.data.get("action")
        num = self.installation.number
        if action == f"SECURITAS_FORCE_ARM_{num}":
            self.hass.async_create_task(self._async_force_arm_from_notification())
        elif action == f"SECURITAS_CANCEL_FORCE_ARM_{num}":
            self.hass.async_create_task(self.async_force_arm_cancel())

    async def _async_force_arm_from_notification(self) -> None:
        """Force-arm for the phone notification's button. No screen shows a
        refused arm there, so the refusal is sent as the Arming failed
        notification instead."""
        try:
            await self.async_force_arm()
        except HomeAssistantError as err:
            _notify(
                self.hass,
                f"arm_failed_{self.installation.number}",
                "arm_failed",
                {"error": str(err)},
            )

    async def async_will_remove_from_hass(self) -> None:
        """Unregister event listeners when removed from HA."""
        # Reload-path safety net: if context is still alive at teardown,
        # the new entity created post-reload would start fresh with no
        # context. Fire dismissed event so user automations see the loss.
        if self._force_context is not None:
            self._fire_arming_exception_dismissed_event(
                reason=DISMISSAL_REASON_INTEGRATION_RELOAD,
                new_mode=None,
            )
        # Cancel the timers to avoid late callbacks on a torn-down entity.
        self._cancel_force_arm_expiry()
        await super().async_will_remove_from_hass()

    @property
    def _operation(self) -> InstallationOperation:
        return self.coordinator.operation

    @property
    def _operation_in_progress(self) -> bool:
        """True while this panel takes part in the installation's running operation."""
        return self in self._operation.panels

    @property
    def _poll_timeout(self) -> float:
        """Seconds to wait for the panel to answer one command or check.

        Passed with each call: the shared client's own is another entry's.
        """
        return float(
            self._config.get(
                CONF_OPERATION_POLL_TIMEOUT, DEFAULT_OPERATION_POLL_TIMEOUT
            )
        )

    def _operation_wait_limit(self) -> float:
        """Seconds to wait for a running operation before treating it as stuck."""
        return _MAX_POLLS_PER_OPERATION * self._poll_timeout

    def _repeats_running(self, kind: OperationKind, mode: str | None = None) -> bool:
        """True when the running operation is ``kind`` (for ``mode``, an arm's
        mode) on this same panel: pressing it again is a repeat press."""
        operation = self._operation
        return (
            operation.running
            and operation.kind == kind
            and operation.mode == mode
            and self in operation.panels
        )

    def _ignores_repeat_arm(self, mode: str) -> bool:
        """True, logging why, when an arm to ``mode`` repeats the running one."""
        if not self._repeats_running("arm", mode):
            return False
        _LOGGER.debug(
            "Arm ignored for %s: an arm to %s is already in progress",
            self.installation.number,
            mode,
        )
        return True

    async def _wait_until_idle(
        self,
        *,
        duplicate_of: OperationKind | None = None,
        disarm: bool = False,
    ) -> bool:
        """Wait until the installation runs no operation.

        Returns False instead, at once, when the running operation is
        ``duplicate_of`` on this same panel (see _repeats_running).
        Raises the translated ``operation_in_progress`` error after
        _operation_wait_limit().
        """
        operation = self._operation
        wait_limit = self._operation_wait_limit()
        try:
            async with asyncio.timeout(wait_limit):
                while operation.running:
                    if duplicate_of is not None and self._repeats_running(duplicate_of):
                        return False
                    await operation.wait_idle(disarm=disarm)
        except TimeoutError as err:
            _LOGGER.warning(
                "%s gave up waiting %.0f s for a running %s to finish",
                self.installation.number,
                wait_limit,
                operation.kind,
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="operation_in_progress",
            ) from err
        return True

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from coordinator."""
        if self._operation_in_progress:
            return  # Skip stale updates during arm/disarm
        if self.coordinator.data is not None:
            self._update_from_coordinator(self.coordinator.data)
        self.async_write_ha_state()

    def _update_from_coordinator(self, data: AlarmStatusData) -> None:
        """Update internal state from coordinator data."""
        # Refresh resolver capabilities — they may have been populated late
        # (e.g. transient API error at startup, retry succeeds on first refresh).
        self._resolver.update_capabilities(has_peri=self.coordinator.has_peri)
        status = data.status
        if not status.status:
            return
        # status.status is the proto code like "D", "T", etc.
        proto_code = status.status
        # Store any well-formed proto code (single uppercase letter), even ones
        # we don't yet model — this keeps _last_proto_code truthful so the next
        # arm/disarm refuses cleanly instead of acting on a stale cached state.
        if is_proto_letter(proto_code):
            self._last_proto_code = proto_code
            # A fresh authoritative status (a real proto letter) reconciles
            # any provisional (accepted-but-unconfirmed) arm/disarm — gated on
            # is_proto_letter so an error/placeholder status doesn't clear it,
            # mirroring the axis sub-panel override. (#508)
            self._reconcile_provisional(proto_code)
        if proto_code == PROTO_DISARMED:
            self._state = AlarmControlPanelState.DISARMED
            self._last_unmapped_logged = None
        elif proto_code in self._status_map:
            self._state = self._status_map[proto_code]
            self._last_unmapped_logged = None
        else:
            self._state = AlarmControlPanelState.ARMED_CUSTOM_BYPASS
            self._log_unmapped_proto_code(proto_code)

    def _log_unmapped_proto_code(self, proto_code: str) -> None:
        """Warn that the panel reported a state HA can't represent.

        Distinguishes two cases so the user (or a maintainer reading logs)
        knows whether to fix their config or file a bug:

        - Code is in PROTO_TO_STATE but no HA button maps to that state
          (the user just needs to bind a button in options).
        - Code isn't in PROTO_TO_STATE at all — the integration doesn't
          know this state, please report.

        Deduped per entity: we only re-log when the unmapped code changes,
        so a panel sitting in the unmapped state doesn't spam every poll.
        """
        if self._last_unmapped_logged == proto_code:
            return
        self._last_unmapped_logged = proto_code
        sec_state = PROTO_TO_STATE.get(proto_code)
        if sec_state is not None:
            label = STATE_LABELS.get(sec_state, sec_state.value)
            _LOGGER.warning(
                "[%s installation=%s] Unmapped alarm state: Verisure reports "
                "'%s' (proto code '%s'). None of the buttons on the main "
                "control panel are mapped to it. Map a button in Settings → "
                "Devices & services → Verisure OWA → Configure → Alarm State "
                "Mappings, or HA will keep showing this as 'armed_custom_bypass'.",
                self.entity_id,
                self.installation.number,
                label,
                proto_code,
            )
        else:
            _LOGGER.warning(
                "[%s installation=%s] Unmapped alarm state: Verisure proto "
                "code '%s' is not recognised by this integration. Please "
                "report at %s.",
                self.entity_id,
                self.installation.number,
                proto_code,
                PROJECT_URL,
            )

    def _store_operation_status_metadata(self, status: OperationStatus | None) -> bool:
        """Store message + response_data on this entity from an operation status.

        Returns True if ``status.protom_response`` is a non-empty string and the
        caller should derive ``_state`` from it.  Returns False to short-circuit
        (no status, no message attribute, or empty protom_response).

        Also updates ``_last_proto_code`` when protom_response has the proto-code
        shape (single uppercase letter).  Periodic polling uses xSStatus which
        returns values like "ARMED_TOTAL" instead of proto codes; those must not
        overwrite the last proto code or the resolver's state-based command
        selection will break.
        """
        if status is None or not hasattr(status, "message"):
            return False
        self._message = status.message
        self._attr_extra_state_attributes["message"] = status.message
        self._attr_extra_state_attributes["response_data"] = status.protom_response_date
        if not status.protom_response:
            _LOGGER.debug(
                "[%s] Received empty protomResponse"
                " (operation_status: %s, message: %s, status: %s,"
                " protomResponseDate: %s), ignoring",
                self.entity_id,
                status.operation_status,
                status.message,
                status.status,
                status.protom_response_date,
            )
            return False
        if is_proto_letter(status.protom_response):
            self._last_proto_code = status.protom_response
        return True

    def update_status_alarm(self, status: OperationStatus | None = None) -> None:
        """Update alarm status, from last alarm setting register or EST."""
        if not self._store_operation_status_metadata(status):
            return
        assert status is not None  # narrowed by _store_operation_status_metadata
        if status.protom_response == PROTO_DISARMED:
            self._state = AlarmControlPanelState.DISARMED
            self._last_unmapped_logged = None
        elif status.protom_response in self._status_map:
            self._state = self._status_map[status.protom_response]
            self._last_unmapped_logged = None
        else:
            self._state = AlarmControlPanelState.ARMED_CUSTOM_BYPASS
            self._log_unmapped_proto_code(status.protom_response)

    def _check_code_for_arm_if_required(self, code: str | None) -> bool:
        """Check the code only if arming requires a code and a PIN is configured."""
        if not self._code_hash or not self.code_arm_required:
            return True
        return self._check_code(code)

    def _check_code(self, code: str | None) -> bool:
        """Check that the code entered in the panel matches the configured PIN hash."""
        result: bool = not self._code_hash or verify_pin(code, self._code_hash)
        if not result:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_pin_code",
                translation_placeholders={
                    "entity_id": self.entity_id,
                },
            )
        return result

    def _build_operation_status(self, result: OperationStatus) -> OperationStatus:
        """Build OperationStatus from an arm/disarm result."""
        return OperationStatus(
            operation_status=getattr(result, "operation_status", ""),
            message=getattr(result, "message", ""),
            protom_response=result.protom_response,
        )

    def _handle_arm_disarm_error(
        self, err: VerisureOwaError, translation_key: str
    ) -> None:
        """Handle errors from arm or disarm operations."""
        if getattr(err, "http_status", None) == 403:
            self._set_waf_blocked(True)
        else:
            _notify(
                self.hass,
                f"{translation_key}_{self.installation.number}",
                translation_key,
                {"error": err.message},
            )

    async def _async_arm(
        self, state: AlarmControlPanelState, code: str | None = None
    ) -> None:
        """Arm the alarm in the specified mode."""
        if self._read_only:
            raise read_only_error(self.entity_id)
        if not self._check_code_for_arm_if_required(code):
            return
        # An ignored repeat press must leave the running arm's Force Arm
        # prompt in place, so it is caught before the dismissal.
        if self._ignores_repeat_arm(state):
            return
        await self._dismiss_pending_force_context_on_siblings(
            reason=DISMISSAL_REASON_USER_ARM,
            new_mode=state,
        )
        await self.set_arm_state(state)

    async def _execute_transition(
        self,
        target: AlarmState,
        **force_params: str,
    ) -> OperationStatus:
        """Execute a state transition, retrying once if state was stale.

        Plans from ``_planning_proto_code()``. After executing the resolved
        command sequence, checks whether the panel's actual state matches the
        target.  If not (the planned-from code was stale), records the real
        response and retries with the corrected current state.

        When the panel's current state is unknown (no poll seen yet, or a
        proto code we don't model like 'N' after a central-station reset), a
        *full disarm* is still issued unconditionally — DARM1/DARM1DARMPERI
        clear any armed state, so we don't need to read the current one
        (#550).  This is not the #441 silent no-op: we send the disarm rather
        than letting the resolver compute nothing off a state it can't read.
        Any other transition needs a known current state to plan, so it is
        refused with the actual code surfaced for reporting. A full disarm is
        also sent unconditionally while the confirmed state is provisional (a
        command the panel accepted but never confirmed). An arm first asks
        the panel for its state (``_confirm_state_with_panel``); an axis
        sub-panel's disarm plans from the provisional state, adjusted by
        ``_unconfirmed_planning_state``.
        """
        proto_code = self._planning_proto_code()
        current = _modelled_state(proto_code)
        provisional = self.coordinator.confirmed_is_provisional
        if target == _FULLY_DISARMED and (current is None or provisional):
            return await self._disarm_circuits_unconditional(
                self._full_disarm_circuits(), **force_params
            )
        if current is None:
            if proto_code is None:
                raise VerisureOwaError(
                    "Alarm state not yet known. "
                    "Please wait for the first status poll and try again."
                )
            raise _UnrecognisedStateError(proto_code)

        assert proto_code is not None  # current is modelled, so it has a code
        if provisional:
            current = self._unconfirmed_planning_state(current, target)

        result: OperationStatus | None = None

        for attempt in range(2):
            steps = self._resolver.resolve(current, target)

            if not steps:
                # Resolver says we're already in the target state.
                return OperationStatus(protom_response=proto_code)

            for step in steps:
                result = await self._execute_step(step, **force_params)

            assert result is not None

            # Check whether we actually reached the target state.
            actual_proto = result.protom_response
            if actual_proto and actual_proto in PROTO_TO_ALARM_STATE:
                actual_state = PROTO_TO_ALARM_STATE[actual_proto]
                if actual_state == target:
                    return result

                if attempt == 0:
                    _LOGGER.warning(
                        "State mismatch: expected %s, got %s (proto %s). "
                        "Retrying with corrected state.",
                        target,
                        actual_state,
                        actual_proto,
                    )
                    proto_code = actual_proto
                    current = actual_state
                    self._last_proto_code = actual_proto
                    continue

            # No proto code to compare, or second attempt — accept as-is.
            return result

        assert result is not None
        return result

    def _unconfirmed_planning_state(  # pylint: disable=unused-argument
        self, current: AlarmState, target: AlarmState
    ) -> AlarmState:
        """The state to plan ``target`` from while ``current`` is provisional.

        This base version is not reached with an unconfirmed state; axis
        sub-panels override it so a disarm is sent again rather than skipped.
        """
        return current

    def _planning_proto_code(self) -> str | None:
        """The proto code transitions are planned from: the installation's
        confirmed code, which a command on any panel updates, or this panel's
        own last code while nothing has been confirmed."""
        confirmed = self.coordinator.confirmed_proto_code
        return self._last_proto_code if confirmed is None else confirmed

    def _planning_state(self) -> AlarmState | None:
        """``_planning_proto_code()`` as an AlarmState, or None if unreadable."""
        return _modelled_state(self._planning_proto_code())

    def _confirmed_alarm_state(self) -> AlarmState | None:
        """The installation's latest known state (coordinator's
        ``confirmed_proto_code``), or None if unreadable or not yet confirmed
        by the panel."""
        if self.coordinator.confirmed_is_provisional:
            return None
        return _modelled_state(self.coordinator.confirmed_proto_code)

    def _full_disarm_circuits(self) -> set[str]:
        """Circuits to clear for a full disarm when the current state is unreadable.

        The combined Main panel owns every axis the installation supports, so
        it disarms all of them.  Axis sub-panels override this to touch only
        their own axis — the other axes' real state is unknown, so it must be
        left alone rather than blindly cleared (#550).

        Reads the *live* coordinator capabilities rather than the entity's
        ``self._has_peri`` / ``self._has_annex``, which are frozen at __init__:
        capability detection can lag (a transient error at startup leaves them
        False until a later refresh), and a stale ``has_annex`` here would drop
        ``DARMANNEX1`` and silently leave the annex armed.  The known-state path
        avoids this by reading the live joint state; this mirrors it.
        """
        circuits = {CIRCUIT_INTERIOR}
        if self.coordinator.has_peri:
            circuits.add(CIRCUIT_PERIMETER)
        if self.coordinator.has_annex:
            circuits.add(CIRCUIT_ANNEX)
        return circuits

    async def _disarm_circuits_unconditional(
        self, circuits: set[str], **force_params: str
    ) -> OperationStatus:
        """Disarm the requested circuits without a known current state (#550).

        Disarm commands are unconditional, so this clears the requested
        circuits regardless of what state the panel is actually in.  Reuses
        ``_execute_step`` for the same unsupported-command fallback the normal
        path gets.  Returns the last command's OperationStatus, or a synthetic
        disarmed status if nothing needed sending.
        """
        steps = self._resolver.resolve_disarm_only(
            interior=CIRCUIT_INTERIOR in circuits,
            perimeter=CIRCUIT_PERIMETER in circuits,
            annex=CIRCUIT_ANNEX in circuits,
        )
        result: OperationStatus | None = None
        for step in steps:
            result = await self._execute_step(step, **force_params)
        if result is None:
            # No axis needed disarming — report the disarmed state.
            return OperationStatus(protom_response=PROTO_DISARMED)
        return result

    async def _execute_step(
        self,
        step: CommandStep,
        **force_params: str,
    ) -> OperationStatus:
        """Execute a single command step, trying alternatives on failure."""
        last_err: VerisureOwaError | None = None
        forced_arm_rejected = False

        for command in step.commands:
            if command in self._resolver.unsupported:
                continue

            try:
                _LOGGER.info("Sending command: %s", command)
                if "+" in command:
                    # Multi-step: split and execute sequentially
                    sub_commands = command.split("+")
                    result: OperationStatus | None = None
                    for sub_cmd in sub_commands:
                        _LOGGER.info("Sending sub-command: %s", sub_cmd)
                        result = await self._send_single_command(
                            sub_cmd, **force_params
                        )
                        self._last_arm_result = result
                    assert result is not None
                    return result
                result = await self._send_single_command(command, **force_params)
                self._last_arm_result = result
                return result
            except ArmingExceptionError:
                raise  # Arming exceptions need special handling upstream
            except VerisureOwaError as err:
                if err.http_status == 403:
                    _notify(
                        self.hass,
                        f"rate_limited_{self.installation.number}",
                        "rate_limited",
                    )
                    raise
                if err.http_status == 409:
                    raise  # Server busy — don't try alternatives
                if err.http_status in (400, 404):
                    if force_params and not command.startswith("D"):
                        # Rejecting a forced arm command must not blacklist the
                        # plain command in unsupported_commands, but still try
                        # remaining alternatives (e.g. ARMINTEXT1 -> ARM1PERI1).
                        # Disarm steps never carry force params on the wire, so
                        # they keep their existing blacklist + fallback path.
                        _LOGGER.info(
                            "Forced command %s rejected by panel (status %s),"
                            " trying next alternative without blacklisting: %s",
                            command,
                            err.http_status,
                            err.log_detail(),
                        )
                        forced_arm_rejected = True
                    else:
                        # The Verisure OWA API uses two HTTP statuses for
                        # "this command is not in the panel's enum":
                        #   - 400 BAD_USER_INPUT — surfaced when the panel's
                        #     ArmCodeRequest / DisarmCodeRequest enum doesn't
                        #     include the requested code at all (the GraphQL
                        #     server validates the variable up front).
                        #   - 404 "Requested data not found" — surfaced by the
                        #     panel itself when it doesn't recognise the
                        #     compound disarm command (e.g. Spanish panels that
                        #     don't accept DARM1DARMPERI from night+perimeter).
                        # Both are permanent panel-side rejections of *this*
                        # specific command. Mark unsupported, persist, and try
                        # the next alternative in the step.
                        #
                        # We deliberately do NOT blacklist for other 4xx
                        # (401 auth-blip, 422 validation hiccup, 429 rate-limit,
                        # 451 legal-block, etc.) — those are transient or
                        # environmental and persisting them would permanently
                        # disable an arming mode the user actually has, just
                        # because the panel was briefly unreachable. Propagate
                        # the error so the caller sees the transient failure
                        # without polluting unsupported_commands.
                        _LOGGER.info(
                            "Command %s not supported by panel (status %s),"
                            " trying next alternative: %s",
                            command,
                            err.http_status,
                            err.log_detail(),
                        )
                        self._resolver.mark_unsupported(command)
                        self._persist_unsupported()
                else:
                    # Any other 4xx (transient auth, rate-limit, etc.) or
                    # 5xx server error — not a "command not valid" case.
                    # Don't blacklist; don't try alternatives (they'll
                    # likely also fail the same way).
                    raise
                last_err = err

        if last_err and last_err.http_status in (400, 404):
            if forced_arm_rejected:
                raise last_err
            # Sub-panels have no user-editable mapping — point the user at
            # the auto-disabled feature; mappable Main panel still points
            # them at the mappings UI.
            key = (
                "unsupported_alarm_mode"
                if self._is_mappable
                else "unsupported_alarm_mode_subpanel"
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=key,
                translation_placeholders={"tried": ", ".join(step.commands)},
            ) from last_err
        if last_err:
            raise last_err
        # All step.commands were already in resolver.unsupported (e.g. a
        # second click on a mode whose only command we rejected last time).
        # On sub-panels this normally shouldn't happen — the button should
        # already be hidden by supported_features — but if the UI still
        # offered it, surface the same "disabled on this sub-panel" message
        # rather than pointing at the (missing) mappings UI.
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=(
                "no_supported_command"
                if self._is_mappable
                else "unsupported_alarm_mode_subpanel"
            ),
            translation_placeholders={"tried": ", ".join(step.commands)},
        )

    async def _send_single_command(
        self,
        command: str,
        **force_params: str,
    ) -> OperationStatus:
        """Send a single arm or disarm command to the API, recording the state
        the panel confirms so a transition cut short between its commands
        leaves the real state behind."""
        sent = False

        def _mark_sent() -> None:
            nonlocal sent
            sent = True

        try:
            if command.startswith("D"):
                result = await self.client.disarm_alarm(
                    self.installation,
                    command,
                    on_start=_mark_sent,
                    poll_timeout=self._poll_timeout,
                )
            else:
                result = await self.client.arm_alarm(
                    self.installation,
                    command,
                    on_start=_mark_sent,
                    poll_timeout=self._poll_timeout,
                    **force_params,
                )
        except asyncio.CancelledError:
            # Once sent, the panel may have accepted the command before its
            # confirmation was cancelled, so its state is no longer known.
            if sent:
                self.coordinator.mark_confirmed_provisional(
                    self.coordinator.possible_proto_codes | {None}
                )
            raise
        if is_proto_letter(result.protom_response):
            self.coordinator.record_confirmed_proto_code(result.protom_response)
        return result

    def _persist_unsupported(self) -> None:
        """Write the resolver's unsupported set to entry.data and refresh state.

        Persisting means the resolver starts pre-loaded on the next setup, so
        a sub-panel mode disabled by a 400 stays disabled across HA restarts.
        Writing to entry.data via async_update_entry also triggers the update
        listener; CONF_UNSUPPORTED_COMMANDS isn't options-managed so the
        listener no-ops there.

        Persisted shape is ``{<installation.number>: [<commands>...]}`` so
        a legacy entry that covers multiple installations (no
        ``CONF_INSTALLATION`` set, so ``_fetch_and_cache_installations``
        returns them all) doesn't cross-contaminate sibling panels: each
        panel reads only its own slot at setup, and persisting only
        rewrites its own slot. The legacy flat-list format is migrated
        on first write — the existing list is associated with THIS
        installation's slot, since the legacy resolver-init read it for
        this installation.

        The entity registry's cached ``supported_features`` is normally
        refreshed from inside ``_async_write_ha_state``, but empirically
        that path doesn't always propagate the change to the entity
        registry for sub-panels (the Main panel's registry does update —
        sub-panels' don't). Update the registry explicitly so the
        frontend's now-unreachable button drops out of the card.
        """
        entry = self.coordinator.config_entry
        if entry is None:
            return
        installation_num = self._installation.number
        existing = entry.data.get(CONF_UNSUPPORTED_COMMANDS)
        if isinstance(existing, dict):
            current_map: dict[str, list[str]] = {
                k: list(v) for k, v in existing.items()
            }
        elif isinstance(existing, list):
            # Legacy flat-list format from v5.0.1-pre. The bare list was
            # applied to every installation's resolver on read; migrate
            # by attributing it to THIS installation's slot. Siblings that
            # also need it will repopulate their own slot the next time
            # they hit a rejection.
            current_map = {installation_num: list(existing)}
        else:
            current_map = {}
        new_list = sorted(self._resolver.unsupported)
        if current_map.get(installation_num) == new_list:
            return
        new_map = {**current_map, installation_num: new_list}
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_UNSUPPORTED_COMMANDS: new_map}
        )
        self._recompute_supported_features()
        self._force_registry_supported_features()
        self.async_write_ha_state()

    def _force_registry_supported_features(self) -> None:
        """Push the current ``supported_features`` value into the entity registry.

        HA's auto-update path inside ``_async_write_ha_state`` should do this,
        but for sub-panels it doesn't fire reliably — leaving the persisted
        registry value stale and the rejected button still rendering on the
        card. Updating the registry directly keeps the two in sync.
        """
        from homeassistant.helpers import entity_registry as er

        if not self.entity_id:
            return
        registry = er.async_get(self.hass)
        if registry.async_get(self.entity_id) is None:
            return
        registry.async_update_entity(
            self.entity_id,
            supported_features=int(self.supported_features),
        )

    def _recompute_supported_features(self) -> None:
        """Override in sub-panels to refresh ``_attr_supported_features`` from
        the resolver. No-op on the Combined Main panel where features are
        driven by the user's state mapping rather than panel capabilities.
        """

    async def async_manual_refresh(self) -> None:
        """Full alarm-status refresh via CheckAlarm + poll.

        Authoritative round-trip with the panel, not just a lightweight
        xSStatus read.  Backs both the `verisure_owa.refresh_alarm`
        entity service and the deprecated VerisureRefreshButton.
        """
        try:
            alarm_status = await self._client.refresh_alarm_status(
                self._installation, poll_timeout=self._poll_timeout
            )
            self._client.client.protom_response = alarm_status.protom_response
            _LOGGER.info(
                "Status of the Alarm via API: %s installation id: %s",
                alarm_status.protom_response,
                self._installation.number,
            )
            # As for a poll: an answer read while a command runs may predate
            # that command's result, but is still the latest code seen.
            if is_proto_letter(alarm_status.protom_response):
                if self.coordinator.operation.running:
                    self.coordinator.track_unrecognised_code(
                        alarm_status.protom_response
                    )
                else:
                    self._apply_panel_answer(alarm_status)
            self._set_refresh_failed(False)
            self.async_write_ha_state()
            self.async_schedule_update_ha_state(force_refresh=True)
        except OperationTimeoutError as err:
            _LOGGER.warning("Refresh timed out for %s", self._installation.number)
            self._set_refresh_failed(True)
            self.async_write_ha_state()
            await inject_ha_event(
                self.hass,
                self._installation,
                category=ActivityCategory.COMMUNICATION_FAILED,
                alias=f"Refresh timed out: {err}",
                context=self._context,
            )
        except VerisureOwaError as err:
            _LOGGER.error(
                "Error refreshing alarm status for %s: %s",
                self._installation.number,
                err.log_detail(),
            )
            if getattr(err, "http_status", None) == 403:
                await _async_notify(
                    self.hass,
                    f"rate_limited_{self._installation.number}",
                    "rate_limited",
                )
                self._set_waf_blocked(True)
                self.async_write_ha_state()
            await inject_ha_event(
                self.hass,
                self._installation,
                category=ActivityCategory.COMMUNICATION_FAILED,
                alias=f"Refresh failed: {err}",
                context=self._context,
            )

    def _set_refresh_failed(self, failed: bool) -> None:
        """Track whether the last manual refresh timed out."""
        if failed:
            self._attr_extra_state_attributes["refresh_failed"] = True
        else:
            self._attr_extra_state_attributes.pop("refresh_failed", None)

    @property
    def _operation_unconfirmed_notification_id(self) -> str:
        """Per-installation id for the accepted-but-unconfirmed notification."""
        return f"{DOMAIN}.operation_unconfirmed_{self.installation.number}"

    def _get_force_arm_alert(self) -> ForceArmAlert | None:
        """Return the installation's ForceArmAlert if present (ignores mock attrs)."""
        alert = getattr(self.coordinator, "force_arm_alert", None)
        return alert if isinstance(alert, ForceArmAlert) else None

    def _alert_axes(self, target: AlarmState) -> frozenset[str]:
        """Return the circuit axes requested ON in ``target``."""
        axes: set[str] = set()
        if target.interior != InteriorMode.OFF:
            axes.add(CIRCUIT_INTERIOR)
        if target.perimeter != PerimeterMode.OFF:
            axes.add(CIRCUIT_PERIMETER)
        if target.annex != AnnexMode.OFF:
            axes.add(CIRCUIT_ANNEX)
        return (
            frozenset(axes)
            if axes
            else frozenset({CIRCUIT_INTERIOR, CIRCUIT_PERIMETER, CIRCUIT_ANNEX})
        )

    def _command_axes(self) -> frozenset[str]:
        """Return the circuit axes controlled by this panel."""
        return frozenset({CIRCUIT_INTERIOR, CIRCUIT_PERIMETER, CIRCUIT_ANNEX})

    def _axes_cover_alert(self, axes: frozenset[str], alert: ForceArmAlert) -> bool:
        """Return True when ``axes`` overlap the axes ``alert`` is about."""
        return bool(axes & alert.panel._alert_axes(alert.target))  # pylint: disable=protected-access

    def _classify_target_in(
        self,
        target: AlarmState,
        reported: AlarmState,
        before: AlarmState | None = None,
    ) -> str:
        """Classify how completely ``reported`` matches the axes requested in ``target``."""
        requested: list[tuple[Any, Any, Any]] = []
        if target.interior != InteriorMode.OFF:
            requested.append(
                (
                    reported.interior,
                    InteriorMode.OFF,
                    None if before is None else before.interior,
                )
            )
        if target.perimeter != PerimeterMode.OFF:
            requested.append(
                (
                    reported.perimeter,
                    PerimeterMode.OFF,
                    None if before is None else before.perimeter,
                )
            )
        if target.annex != AnnexMode.OFF:
            requested.append(
                (
                    reported.annex,
                    AnnexMode.OFF,
                    None if before is None else before.annex,
                )
            )
        if not requested:
            return "not_armed"
        all_match = (
            target.interior in (InteriorMode.OFF, reported.interior)
            and target.perimeter in (PerimeterMode.OFF, reported.perimeter)
            and target.annex in (AnnexMode.OFF, reported.annex)
        )
        if all_match:
            return "armed"
        if any(
            got != off and (prev is None or got != prev) for got, off, prev in requested
        ):
            return "partial"
        return "not_armed"

    def _classify_force_arm_outcome(
        self,
        target: AlarmState,
        proto_code: str | None,
        before: AlarmState | None = None,
    ) -> Literal["armed", "partial", "not_armed", "unknown"]:
        """Classify a reconciled panel proto code for a pending forced arm."""
        if not proto_code or proto_code == PROTO_DISARMED:
            return "not_armed"
        reported = PROTO_TO_ALARM_STATE.get(proto_code)
        if reported is None:
            return "armed" if target not in ALARM_STATE_TO_PROTO else "unknown"
        outcome = self._classify_target_in(target, reported, before)
        if outcome == "armed":
            return "armed"
        if outcome == "partial":
            return "partial"
        return "not_armed"

    def _pop_provisional_attr_on_siblings(self) -> bool:
        """Pop ``state_provisional`` on every sibling panel; return True if any had it."""
        had_provisional = False
        for panel in self._siblings_on_installation():
            if panel._attr_extra_state_attributes.pop("state_provisional", None):  # pylint: disable=protected-access
                had_provisional = True
                if panel is not self and panel.hass is not None:
                    panel.async_write_ha_state()
        return had_provisional

    async def _async_send_mobile_notification(
        self,
        service_data: dict[str, Any],
    ) -> None:
        """Send a mobile notify call, logging a warning if the service is missing."""
        notify_group = self._config.get(CONF_NOTIFY_GROUP)
        if not notify_group:
            return
        try:
            await self.hass.services.async_call(
                domain="notify",
                service=notify_group,
                service_data=service_data,
            )
        except ServiceNotFound:
            _LOGGER.warning(
                "Notify service notify.%s not found for installation %s",
                notify_group,
                self.installation.number,
            )

    def _schedule_clear_unconfirmed_mobile(self) -> None:
        """Clear any pending unconfirmed mobile push notification if configured."""
        if not self._config.get(CONF_NOTIFY_GROUP):
            return
        self.hass.async_create_task(
            self._async_send_mobile_notification(
                {
                    "message": "clear_notification",
                    "data": {"tag": self._operation_unconfirmed_notification_id},
                }
            )
        )

    def _dismiss_force_arm_alert(
        self,
        *,
        dismiss_persistent: bool = True,
        clear_provisional: bool = False,
        clear_mobile: bool = True,
    ) -> None:
        """Clear the installation's shared ForceArmAlert and its notifications."""
        alert = self._get_force_arm_alert()
        if alert is not None:
            self.coordinator.force_arm_alert = None
        had_provisional = (
            self._pop_provisional_attr_on_siblings() if clear_provisional else False
        )
        if (
            self.hass is not None
            and dismiss_persistent
            and (alert is not None or had_provisional)
        ):
            self.hass.async_create_task(
                self.hass.services.async_call(
                    domain="persistent_notification",
                    service="dismiss",
                    service_data={
                        "notification_id": self._operation_unconfirmed_notification_id
                    },
                )
            )
        if (
            self.hass is not None
            and clear_mobile
            and alert is not None
            and alert.mobile_notified
        ):
            self._schedule_clear_unconfirmed_mobile()

    def _resolve_force_arm_alert(self, proto_code: str) -> bool:
        """Reconcile any active ForceArmAlert against ``proto_code``."""
        alert = self._get_force_arm_alert()
        if alert is None:
            return False
        outcome = alert.panel._classify_force_arm_outcome(  # pylint: disable=protected-access
            alert.target, proto_code, alert.before
        )
        if alert.kind != "unconfirmed":
            if outcome == alert.kind:
                return False
            self._dismiss_force_arm_alert(
                dismiss_persistent=True, clear_provisional=True
            )
            return True
        clear_mobile = alert.mobile_notified
        self._pop_provisional_attr_on_siblings()
        if outcome == "armed":
            self.coordinator.force_arm_alert = None
            self.hass.async_create_task(
                self._async_reconcile_unconfirmed_force_arm(
                    alert.bypassed, outcome="armed", clear_mobile=clear_mobile
                )
            )
        elif outcome in ("partial", "not_armed"):
            alert.kind = outcome
            alert.mobile_notified = bool(self._config.get(CONF_NOTIFY_GROUP))
            self.hass.async_create_task(
                self._async_reconcile_unconfirmed_force_arm(
                    alert.bypassed, outcome=outcome, clear_mobile=clear_mobile
                )
            )
        else:
            self.coordinator.force_arm_alert = None
            self.hass.async_create_task(
                self.hass.services.async_call(
                    domain="persistent_notification",
                    service="dismiss",
                    service_data={
                        "notification_id": self._operation_unconfirmed_notification_id
                    },
                )
            )
            if clear_mobile:
                self._schedule_clear_unconfirmed_mobile()
        return True

    def _finish_force_arm_alert_after_command(
        self,
        proto_code: str | None,
        *,
        axes: frozenset[str] | None = None,
    ) -> None:
        """Dismiss the alert if ``axes`` cover it; otherwise reconcile against ``proto_code``."""
        cmd_axes = self._command_axes() if axes is None else axes
        alert = self._get_force_arm_alert()
        if alert is None or self._axes_cover_alert(cmd_axes, alert):
            self._dismiss_force_arm_alert(
                dismiss_persistent=True, clear_provisional=True
            )
        elif proto_code and is_proto_letter(proto_code):
            self._resolve_force_arm_alert(proto_code)

    def _reconcile_force_arm_alert_on_last_result(self, answered: bool) -> None:
        """Reconcile any active ForceArmAlert against ``_last_arm_result`` when answered."""
        if (
            answered
            and self._last_arm_result is not None
            and is_proto_letter(self._last_arm_result.protom_response)
        ):
            self._resolve_force_arm_alert(self._last_arm_result.protom_response)

    def _set_state_provisional(self, provisional: bool) -> None:
        """Flag the entity state as provisional (accepted-but-unconfirmed).

        Clearing an ordinary provisional flag dismisses the persistent
        notification. Force-arm alerts are managed via the shared
        ``coordinator.force_arm_alert`` record.
        """
        if provisional:
            self._attr_extra_state_attributes["state_provisional"] = True
        elif self._attr_extra_state_attributes.pop("state_provisional", None):
            self.hass.async_create_task(
                self.hass.services.async_call(
                    domain="persistent_notification",
                    service="dismiss",
                    service_data={
                        "notification_id": self._operation_unconfirmed_notification_id
                    },
                )
            )

    def _reconcile_provisional(self, proto_code: str | None = None) -> None:
        """Clear provisional state once an authoritative status is applied.

        Reconciles any active ForceArmAlert across the installation, keeping
        ``not_armed`` / ``partial`` alerts visible while they remain accurate.
        """
        if proto_code is not None and self._resolve_force_arm_alert(proto_code):
            return
        if self._get_force_arm_alert() is not None:
            if self._attr_extra_state_attributes.get("state_provisional"):
                self._attr_extra_state_attributes.pop("state_provisional", None)
        elif self._pop_provisional_attr_on_siblings():
            self.hass.async_create_task(
                self.hass.services.async_call(
                    domain="persistent_notification",
                    service="dismiss",
                    service_data={
                        "notification_id": self._operation_unconfirmed_notification_id
                    },
                )
            )

    def _optimistic_status(self, target: AlarmState) -> OperationStatus:
        """Build an OperationStatus reflecting the *intended* target state.

        Used when a command was accepted (res: OK) but the confirmation poll
        timed out: we optimistically show the target (the fail-safe direction)
        and let the coordinator reconcile. Falls back to the code transitions
        are planned from, then disarmed, if the target has no proto letter.
        """
        proto = (
            ALARM_STATE_TO_PROTO.get(target)
            or self._planning_proto_code()
            or PROTO_DISARMED
        )
        return OperationStatus(protom_response=proto)

    def _notify_operation_unconfirmed(self, translation_key: str) -> None:
        """Raise the accepted-but-unconfirmed persistent notification."""
        timeout = self._config.get(
            CONF_OPERATION_POLL_TIMEOUT, DEFAULT_OPERATION_POLL_TIMEOUT
        )
        _notify(
            self.hass,
            f"operation_unconfirmed_{self.installation.number}",
            translation_key,
            {
                "installation": self.installation.alias,
                "timeout": str(int(timeout)),
            },
        )

    async def _handle_operation_timeout(
        self,
        err: OperationTimeoutError,
        *,
        verb: str,
        target: AlarmState,
        notify: bool = True,
    ) -> None:
        """Handle an accepted-but-unconfirmed arm/disarm (poll timed out, #508).

        The command was accepted (``res: OK``) but the confirmation poll didn't
        resolve within ``poll_timeout``. Reflect the target optimistically
        (the fail-safe direction) and let the coordinator's ``xSStatus`` read
        reconcile — never roll back or report a failure.
        """
        self._set_waf_blocked(False)
        self._dismiss_force_arm_alert(
            dismiss_persistent=False,
            clear_provisional=True,
            clear_mobile=notify,
        )
        self._set_state_provisional(True)
        earlier = self.coordinator.possible_proto_codes
        if target not in ALARM_STATE_TO_PROTO:
            # The optimistic code falls back to an earlier one, so the state
            # the command may have reached is recorded as unknown.
            earlier |= {None}
        optimistic = self._optimistic_status(target)
        self.update_status_alarm(optimistic)
        self.coordinator.record_confirmed_proto_code(
            optimistic.protom_response, optimistic=True
        )
        self.coordinator.mark_confirmed_provisional(earlier)
        _LOGGER.warning(
            "%s not confirmed within timeout for %s; state provisional, "
            "awaiting reconciliation: %s",
            verb.capitalize(),
            self.installation.number,
            err.log_detail(),
        )
        if notify:
            self._notify_operation_unconfirmed(f"{verb}_unconfirmed")
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    def _set_waf_blocked(self, blocked: bool) -> None:
        """Track WAF rate-limit state for the alarm card."""
        if blocked:
            self._attr_extra_state_attributes["waf_blocked"] = True
        else:
            if self._attr_extra_state_attributes.pop("waf_blocked", None):
                # Dismiss the rate-limited persistent notification — must match
                # the ID created by the `rate_limited` _notify call.
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        domain="persistent_notification",
                        service="dismiss",
                        service_data={
                            "notification_id": (
                                f"{DOMAIN}.rate_limited_{self.installation.number}"
                            ),
                        },
                    )
                )

    def _resolve_target_state(self, ha_state: str) -> AlarmState:
        """Override in each subclass: map an HA state name to a target AlarmState."""
        raise NotImplementedError

    def _extract_state(self, joint_state: AlarmState) -> AlarmControlPanelState | None:
        """Override in each subclass: pick the HA state to display for this axis."""
        raise NotImplementedError

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        """Send disarm command."""
        if self._read_only:
            raise read_only_error(self.entity_id)
        if not self._check_code(code):
            return
        # Capture the calling user's context up-front — HA expires
        # `self._context` ~1 s after async_set_context, and waiting for a
        # running operation plus the disarm transition and state writes below
        # take longer.
        user_context = self._context
        if not await self._wait_until_idle(duplicate_of="disarm", disarm=True):
            _LOGGER.debug(
                "Disarm ignored for %s: a disarm is already in progress",
                self.installation.number,
            )
            return
        # Declared before the try so it is always bound in the except handlers
        # (pyright reportPossiblyUnbound); it is always set before the awaited
        # transition that can raise OperationTimeoutError.
        target: AlarmState | None = None
        self._operation.begin("disarm", [self])
        try:
            await self._dismiss_pending_force_context_on_siblings(
                reason=DISMISSAL_REASON_USER_DISARM,
                new_mode="disarmed",
            )
            self._force_state(AlarmControlPanelState.DISARMING)
            target = self._resolve_target_state("disarmed")
            result = await self._execute_transition(target)
            self._set_waf_blocked(False)
            self._finish_force_arm_alert_after_command(result.protom_response)
            self.update_status_alarm(result)
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
            await inject_ha_event(
                self.hass,
                self._installation,
                category=ActivityCategory.DISARMED,
                alias="Disarmed",
                context=user_context,
            )
        except OperationTimeoutError as err:
            assert target is not None  # set before the transition that raised
            await self._handle_operation_timeout(err, verb="disarm", target=target)
        except VerisureOwaError as err:
            self._state = self._last_state
            _LOGGER.error(
                "Disarm failed for %s: %s", self.installation.number, err.log_detail()
            )
            self._handle_arm_disarm_error(err, "disarm_failed")
            self.async_write_ha_state()
            await inject_ha_event(
                self.hass,
                self._installation,
                category=ActivityCategory.COMMUNICATION_FAILED,
                alias=f"Disarm failed: {err}",
                context=user_context,
            )
        except HomeAssistantError:
            self._state = self._last_state
            self.async_write_ha_state()
            raise
        finally:
            self._operation.end()

    async def _confirm_state_with_panel(self) -> bool:
        """Ask the panel for its state, when the last command was accepted but
        never confirmed, so an arm plans from what is really armed.

        Returns True when a pending unconfirmed forced arm was just confirmed
        as fully armed by the panel's answer.
        """
        try:
            status = await self._client.refresh_alarm_status(
                self._installation, poll_timeout=self._poll_timeout
            )
        except OperationTimeoutError as err:
            # Not this arm's own timeout: the arm was never sent.
            raise VerisureOwaError(
                f"Could not read the alarm state before arming: {err.message}"
            ) from err
        if not is_proto_letter(status.protom_response):
            raise VerisureOwaError("The panel did not report its state before arming")
        confirmed_prior_force = False
        alert = self._get_force_arm_alert()
        if alert is not None and alert.kind == "unconfirmed":
            outcome = alert.panel._classify_force_arm_outcome(  # pylint: disable=protected-access
                alert.target, status.protom_response, alert.before
            )
            if outcome == "armed":
                confirmed_prior_force = True
            elif self._axes_cover_alert(self._command_axes(), alert):
                self._dismiss_force_arm_alert(
                    dismiss_persistent=True, clear_provisional=True
                )
        # Show the answer in place of what was shown before Arming, then Arming
        # again: a failed arm rolls back to the state saved by _force_state,
        # which must be the answer, not the guess.
        self._state = self._last_state
        self._apply_panel_answer(status)
        self._force_state(AlarmControlPanelState.ARMING)
        return confirmed_prior_force

    def _apply_panel_answer(self, status: OperationStatus) -> None:
        """Take the panel's answer to a status check as the installation's
        confirmed state, and show it."""
        self.coordinator.record_confirmed_proto_code(status.protom_response)
        self._reconcile_provisional(status.protom_response)
        self._show_state_check_answer(status)

    def _show_state_check_answer(self, status: OperationStatus) -> None:
        """Show the panel's answer to a status check."""
        self.update_status_alarm(status)

    async def set_arm_state(
        self,
        mode: str,
        *,
        force_arming_remote_id: str | None = None,
        suid: str | None = None,
        bypassed_exceptions: list[dict[str, Any]] | None = None,
    ) -> None:
        """Set the arm state using the command resolver.

        When server-side auto-force-arm is active and a plain arm hits a
        forceable ``ArmingExceptionError``, this method retries once with the
        exception's ``reference_id`` and ``suid`` inside the same operation
        lock (unless another command is already waiting), emits
        ``verisure_owa_arming_exception`` with ``auto_forced=True`` and
        ``allow_forcing=False``, and sends the "force-armed" confirmation.
        """
        # Capture the calling user's context up-front — HA expires
        # `self._context` ~1 s after async_set_context, and waiting for a
        # running operation plus the arm transition and state writes below
        # take longer than that.
        user_context = self._context
        # Checked at press time (again here for direct callers), before the
        # press takes a number: an ignored repeat must not cancel an arm waiting on this panel. A
        # force-arm is never a repeat: it may arrive while the arm it
        # completes is still finishing, and then waits for it.
        if not force_arming_remote_id and not suid and self._ignores_repeat_arm(mode):
            return
        self._arm_presses += 1
        press = self._arm_presses
        await self._wait_until_idle()
        if press != self._arm_presses:
            _LOGGER.debug(
                "Arm to %s dropped for %s: a later arm was pressed on this panel",
                mode,
                self.installation.number,
            )
            return
        self._last_arm_result = OperationStatus()

        force_params: dict[str, str] = {}
        if force_arming_remote_id:
            force_params["force_arming_remote_id"] = force_arming_remote_id
        if suid:
            force_params["suid"] = suid

        # Declared before the try so it is always bound in the except handlers
        # (pyright reportPossiblyUnbound); it is always set before the awaited
        # transition that can raise OperationTimeoutError.
        target: AlarmState | None = None
        before_state: AlarmState | None = None
        first_exc: ArmingExceptionError | None = None
        first_rejection_time: str | None = None
        retry_started_time: str | None = (
            datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if force_params
            else None
        )
        pre_force_result: OperationStatus | None = self._last_arm_result
        armed_with_exceptions = bool(force_params)
        effective_bypassed = bypassed_exceptions
        auto_forced = False
        confirmed_prior_force = False
        self._operation.begin("arm", [self], mode)
        try:
            self._force_state(AlarmControlPanelState.ARMING)
            if self.coordinator.confirmed_is_provisional:
                confirmed_prior_force = await self._confirm_state_with_panel()
            before_state = self._planning_state()
            target = self._resolve_target_state(mode)
            pre_transition_result = self._last_arm_result
            try:
                try:
                    result = await self._execute_transition(target, **force_params)
                except ArmingExceptionError as exc:
                    if (
                        not force_params
                        and exc.allow_forcing
                        and self._auto_force_is_active
                    ):
                        if (
                            self._operation.has_disarm_waiters
                            or press != self._arm_presses
                        ):
                            _LOGGER.debug(
                                "Auto-force retry skipped for %s: a disarm or newer arm is waiting",
                                self.installation.number,
                            )
                            raise
                        _LOGGER.info(
                            "Auto-force-arming %s: overriding exceptions %s",
                            self.installation.number,
                            [e.get("alias") for e in exc.exceptions],
                        )
                        first_exc = exc
                        first_rejection_time = datetime.datetime.now().strftime(
                            "%Y-%m-%d %H:%M:%S"
                        )
                        retry_force_params: dict[str, str] = {}
                        if exc.reference_id:
                            retry_force_params["force_arming_remote_id"] = (
                                exc.reference_id
                            )
                        if exc.suid:
                            retry_force_params["suid"] = exc.suid
                        pre_force_result = self._last_arm_result
                        armed_with_exceptions = True
                        effective_bypassed = list(exc.exceptions)
                        auto_forced = True
                        retry_started_time = first_rejection_time
                        result = await self._execute_transition(
                            target, **retry_force_params
                        )
                    else:
                        raise
            except _UnrecognisedStateError as err:
                _LOGGER.warning(
                    "Arm refused for %s: the alarm reports state code '%s', "
                    "which this integration doesn't recognise",
                    self.installation.number,
                    err.proto_code,
                )
                await self._add_arm_failed_activity(err, user_context)
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="arm_refused_unknown_state",
                    translation_placeholders={
                        "installation": self.installation.alias,
                        "code": err.proto_code,
                    },
                ) from err
            self._set_waf_blocked(False)
            self._finish_force_arm_alert_after_command(result.protom_response)
            self.update_status_alarm(result)
            # A plain arm (or server-side auto-force) that succeeds while a
            # force context is still pending (the user retried after closing the
            # sensor, or the panel now accepts it) leaves nothing to force past
            # — the panel is armed. Clear it before the state write so stale
            # exception attributes don't linger on the entity.
            self._clear_stale_force_context()
            self.async_write_ha_state()
            await self.coordinator.async_request_refresh()
            # If _confirm_state_with_panel already confirmed a prior forced arm
            # and we sent no command, don't bury its bypassed sensors under a
            # plain Armed timeline entry.
            if confirmed_prior_force and self._last_arm_result is pre_transition_result:
                return
            # Force-arm (after exceptions) keeps a different category so the
            # bypassed-zones state is visible in the timeline.
            forced_excs: list[ActivityException] | None = None
            if armed_with_exceptions and effective_bypassed:
                forced_excs = [_to_activity_exception(e) for e in effective_bypassed]
            await inject_ha_event(
                self.hass,
                self._installation,
                category=(
                    ActivityCategory.ARMED_WITH_EXCEPTIONS
                    if armed_with_exceptions
                    else ActivityCategory.ARMED
                ),
                alias=("Armed with exceptions" if armed_with_exceptions else "Armed"),
                context=user_context,
                exceptions=forced_excs,
                auto_forced=auto_forced,
                rejection_time=first_rejection_time,
            )
            # Notify automations and confirm a successful auto-forced arm —
            # the event always fires (with auto_forced=True and
            # allow_forcing=False, no force context stored), while the built-in
            # confirmation notification stays gated by the notifications toggle.
            if auto_forced and first_exc is not None:
                self._fire_arming_exception_event(first_exc, mode, auto_forced=True)
            if auto_forced and self._notifications_enabled:
                self._notify_force_armed(effective_bypassed or [])
        except OperationTimeoutError as err:
            assert target is not None  # set before the transition that raised
            # Drop any stale force context (e.g. an earlier Away blocked while
            # this Home queued) before _handle_operation_timeout writes state,
            # so a later Force Arm tap cannot send the wrong mode.
            self._clear_stale_force_context()
            send_unconfirmed_force_notify = auto_forced and self._notifications_enabled
            await self._handle_operation_timeout(
                err,
                verb="arm",
                target=target,
                notify=not send_unconfirmed_force_notify,
            )
            if send_unconfirmed_force_notify:
                self.coordinator.force_arm_alert = ForceArmAlert(
                    target=target,
                    panel=self,
                    bypassed=list(effective_bypassed or []),
                    mobile_notified=bool(self._config.get(CONF_NOTIFY_GROUP)),
                    kind="unconfirmed",
                    before=before_state,
                )
            if armed_with_exceptions:
                timeout_excs = (
                    [_to_activity_exception(e) for e in effective_bypassed]
                    if effective_bypassed
                    else None
                )
                await inject_ha_event(
                    self.hass,
                    self._installation,
                    category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
                    alias="Armed with exceptions (unconfirmed)",
                    context=user_context,
                    exceptions=timeout_excs,
                    unconfirmed=True,
                    auto_forced=auto_forced,
                    rejection_time=first_rejection_time,
                    event_time=retry_started_time,
                    unconfirmed_until=datetime.datetime.now().strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                )
            if auto_forced and first_exc is not None:
                self._fire_arming_exception_event(
                    first_exc, mode, auto_forced=True, unconfirmed=True
                )
            if send_unconfirmed_force_notify:
                self._notify_force_armed(effective_bypassed or [], unconfirmed=True)
        except ArmingExceptionError as exc:
            # If a forced sub-command already succeeded before a later command
            # hit another exception (e.g. ARM1 forced past Window, then PERI1
            # blocked by Garden), keep the already-bypassed sensors visible in
            # the context, event, and activity entry.
            reported_exc = exc
            if (
                armed_with_exceptions
                and effective_bypassed
                and self._last_arm_result is not pre_force_result
                and self._last_arm_result is not None
                and self._last_arm_result.protom_response
            ):
                merged = [
                    *effective_bypassed,
                    *[e for e in exc.exceptions if e not in effective_bypassed],
                ]
                reported_exc = ArmingExceptionError(
                    exc.reference_id,
                    exc.suid,
                    merged,
                    allow_forcing=exc.allow_forcing,
                )
            self._set_force_context(reported_exc, mode)
            answered = self._show_last_arm_result()
            self._reconcile_force_arm_alert_on_last_result(answered)
            self._fire_arming_exception_event(reported_exc, mode)
            self.async_write_ha_state()
            if answered:
                await self.coordinator.async_request_refresh()
            # Surface the rejection in the activity timeline as well — the
            # polled record (~60 s later) will be a 5802; this gives the
            # user immediate feedback with the offending zones.
            await inject_ha_event(
                self.hass,
                self._installation,
                category=ActivityCategory.ARMING_FAILED,
                alias="Arming failed",
                context=user_context,
                exceptions=[_to_activity_exception(e) for e in reported_exc.exceptions],
                auto_forced=auto_forced,
                rejection_time=first_rejection_time,
            )
        except VerisureOwaError as err:
            if first_exc is not None and self._last_arm_result is pre_force_result:
                self._set_force_context(first_exc, mode)
                answered = self._show_last_arm_result()
                self._reconcile_force_arm_alert_on_last_result(answered)
                _LOGGER.error(
                    "Arm failed for %s: %s", self.installation.number, err.log_detail()
                )
                self._handle_arm_disarm_error(err, "arm_failed")
                self._fire_arming_exception_event(first_exc, mode)
                self.async_write_ha_state()
                if answered:
                    await self.coordinator.async_request_refresh()
                await self._add_arm_failed_activity(
                    err,
                    user_context,
                    exceptions=[
                        _to_activity_exception(e) for e in first_exc.exceptions
                    ],
                    auto_forced=auto_forced,
                    rejection_time=first_rejection_time,
                )
            elif first_exc is not None:
                assert target is not None
                await self._async_report_partial_auto_force_failure(
                    first_exc,
                    mode,
                    err,
                    user_context,
                    first_rejection_time,
                    target=target,
                    before=before_state,
                )
            else:
                answered = self._show_last_arm_result()
                _LOGGER.error(
                    "Arm failed for %s: %s", self.installation.number, err.log_detail()
                )
                self._handle_arm_disarm_error(err, "arm_failed")
                self._reconcile_force_arm_alert_on_last_result(answered)
                self.async_write_ha_state()
                if answered:
                    await self.coordinator.async_request_refresh()
                await self._add_arm_failed_activity(err, user_context)
        except HomeAssistantError as err:
            if first_exc is not None and self._last_arm_result is pre_force_result:
                self._set_force_context(first_exc, mode)
                answered = self._show_last_arm_result()
                self._reconcile_force_arm_alert_on_last_result(answered)
                self._fire_arming_exception_event(first_exc, mode)
                self.async_write_ha_state()
                if answered:
                    await self.coordinator.async_request_refresh()
                await self._add_arm_failed_activity(
                    err,
                    user_context,
                    exceptions=[
                        _to_activity_exception(e) for e in first_exc.exceptions
                    ],
                    auto_forced=auto_forced,
                    rejection_time=first_rejection_time,
                )
            elif first_exc is not None:
                assert target is not None
                await self._async_report_partial_auto_force_failure(
                    first_exc,
                    mode,
                    err,
                    user_context,
                    first_rejection_time,
                    target=target,
                    before=before_state,
                )
            else:
                answered = self._show_last_arm_result()
                self._reconcile_force_arm_alert_on_last_result(answered)
                self.async_write_ha_state()
                if answered:
                    await self.coordinator.async_request_refresh()
            raise
        finally:
            self._operation.end()

    async def _async_report_partial_auto_force_failure(
        self,
        first_exc: ArmingExceptionError,
        mode: str,
        err: VerisureOwaError | HomeAssistantError,
        user_context: Context | None,
        first_rejection_time: str | None,
        *,
        target: AlarmState,
        before: AlarmState | None,
    ) -> None:
        """Report bypassed sensors when a forced first command succeeded and the next failed."""
        answered = self._show_last_arm_result()
        detail = err.log_detail() if isinstance(err, VerisureOwaError) else err
        _LOGGER.error("Arm failed for %s: %s", self.installation.number, detail)
        if isinstance(err, VerisureOwaError):
            self._handle_arm_disarm_error(err, "arm_failed")
        notify_group = bool(self._config.get(CONF_NOTIFY_GROUP))
        if self._notifications_enabled:
            prior = self._get_force_arm_alert()
            self._dismiss_force_arm_alert(
                dismiss_persistent=False,
                clear_provisional=True,
                clear_mobile=bool(
                    prior is not None and prior.mobile_notified and not notify_group
                ),
            )
        elif answered:
            self._finish_force_arm_alert_after_command(
                self._last_arm_result.protom_response
                if self._last_arm_result is not None
                else None
            )
        self._fire_arming_exception_event(first_exc, mode, auto_forced=True)
        self.async_write_ha_state()
        if answered:
            await self.coordinator.async_request_refresh()
        await self._add_arm_failed_activity(
            err,
            user_context,
            exceptions=[_to_activity_exception(e) for e in first_exc.exceptions],
            auto_forced=True,
            rejection_time=first_rejection_time,
        )
        if self._notifications_enabled:
            self.coordinator.force_arm_alert = ForceArmAlert(
                target=target,
                panel=self,
                bypassed=list(first_exc.exceptions),
                mobile_notified=notify_group,
                kind="partial",
                before=before,
            )
            self._notify_force_armed(first_exc.exceptions, partial=True)

    async def _add_arm_failed_activity(
        self,
        err: VerisureOwaError | HomeAssistantError,
        context: Context | None,
        exceptions: list[ActivityException] | None = None,
        *,
        auto_forced: bool = False,
        rejection_time: str | None = None,
    ) -> None:
        """Add an "Arm failed" entry to the activity log."""
        await inject_ha_event(
            self.hass,
            self._installation,
            category=ActivityCategory.ARMING_FAILED,
            alias=f"Arm failed: {err}",
            context=context,
            exceptions=exceptions,
            auto_forced=auto_forced,
            rejection_time=rejection_time,
        )

    def _show_last_arm_result(self) -> bool:
        """Show the state the arm's last answered command reached, or the
        state from before the arm when none answered. True when one did."""
        result = self._last_arm_result
        if result is not None and result.protom_response:
            self.update_status_alarm(result)
            return True
        self._state = self._last_state
        return False

    def _set_force_context(self, exc: ArmingExceptionError, mode: str) -> None:
        """Store sensor-warning and optional force-arm context."""
        self._force_context = {
            "reference_id": exc.reference_id,
            "suid": exc.suid,
            "mode": mode,
            "exceptions": exc.exceptions,
            "allow_forcing": exc.allow_forcing,
            "created_at": datetime.datetime.now(),
        }
        grouped = _group_arm_exceptions(exc.exceptions)
        self._attr_extra_state_attributes["arm_exceptions"] = [
            entry["alias"] for entry in grouped
        ]
        self._attr_extra_state_attributes["arm_exception_details"] = grouped
        self._attr_extra_state_attributes["arm_exception_active"] = True
        self._attr_extra_state_attributes["force_arm_available"] = exc.allow_forcing
        self._schedule_force_arm_expiry()

    def _fire_arming_exception_event(
        self,
        exc: ArmingExceptionError,
        mode: str,
        *,
        auto_forced: bool = False,
        unconfirmed: bool = False,
    ) -> None:
        """Fire the arming-exception event under both ``verisure_owa_*`` and ``securitas_*``.

        ``fire_event`` emits both names with identical payloads. User
        automations listening to either name continue to work; docs
        recommend the ``verisure_owa_arming_exception`` form.

        When ``auto_forced`` is True, the payload marks ``auto_forced: True``
        and sets ``allow_forcing: False`` so automations cannot trigger a
        second force-arm. ``unconfirmed`` marks a forced retry that timed out.
        """
        zones = [entry["alias"] for entry in _group_arm_exceptions(exc.exceptions)]
        payload: dict[str, Any] = {
            "entity_id": self.entity_id,
            "mode": mode,
            "zones": zones,
            "allow_forcing": False if auto_forced else exc.allow_forcing,
            "details": {
                "installation": self.installation.number,
                "exceptions": exc.exceptions,
            },
            "_event_id": str(uuid.uuid4()),
        }
        if auto_forced:
            payload["auto_forced"] = True
        if unconfirmed:
            payload["unconfirmed"] = True
        fire_event(self.hass, "arming_exception", payload)

    def _fire_force_arm_expired_event(self) -> None:
        """Fire force_arm_expired event under both ``verisure_owa_*`` and ``securitas_*``.

        Must be called BEFORE the context is wiped — derives the payload from
        the still-live _force_context snapshot.
        """
        assert self._force_context is not None, (
            "_fire_force_arm_expired_event called without a force_context"
        )
        exceptions = self._force_context.get("exceptions", [])
        zones = [entry["alias"] for entry in _group_arm_exceptions(exceptions)]
        payload = {
            "entity_id": self.entity_id,
            "mode": self._force_context["mode"],
            "zones": zones,
            "details": {
                "installation": self.installation.number,
                "exceptions": exceptions,
            },
            "_event_id": str(uuid.uuid4()),
        }
        fire_event(self.hass, "force_arm_expired", payload)

    def _fire_arming_exception_dismissed_event(
        self, *, reason: DismissalReason, new_mode: str | None
    ) -> None:
        """Fire the verisure_owa_arming_exception_dismissed event.

        Caller is the panel that HELD the dismissed context (so payload
        entity_id is self.entity_id), even if the action that triggered
        the dismissal originated on a sibling panel.

        ``new_mode`` is None when the dismissal is triggered by entity
        teardown (reason="integration_reload") — at that point there is
        no new mode being targeted, the entity is simply being removed.
        """
        payload = {
            "entity_id": self.entity_id,
            "reason": reason,
            "new_mode": new_mode,
            "details": {"installation": self.installation.number},
            "_event_id": str(uuid.uuid4()),
        }
        fire_event(self.hass, "arming_exception_dismissed", payload)

    _FORCE_ARM_TTL = datetime.timedelta(seconds=180)

    def _schedule_force_arm_expiry(self) -> None:
        """Schedule the TTL-driven expiry callback.

        Replaces the previous coordinator-update-driven TTL check, which
        was unreliable: HA's DataUpdateCoordinator does not call its
        listeners on consecutive failures, so a sustained API outage
        starting before the TTL would miss the expiry event entirely.
        """
        self._cancel_force_arm_expiry()
        self._force_arm_expiry_unsub = async_call_later(
            self.hass,
            self._FORCE_ARM_TTL,
            self._async_handle_force_arm_expiry,
        )

    def _cancel_force_arm_expiry(self) -> None:
        """Cancel any pending expiry timer (no-op if not scheduled)."""
        _cancel_timer(self._force_arm_expiry_unsub)
        self._force_arm_expiry_unsub = None

    async def _async_handle_force_arm_expiry(self, _now: datetime.datetime) -> None:
        """Timer callback: fire expired event + side effects if context still alive.

        The timer fires exactly _FORCE_ARM_TTL after _set_force_context,
        independent of coordinator state. If the context was already cleared
        by the canonical resolution paths (force_arm, force_arm_cancel,
        dismissal), this callback no-ops.
        """
        self._force_arm_expiry_unsub = None
        if self._force_context is None:
            return
        if self._force_context.get("allow_forcing", True):
            self._fire_force_arm_expired_event()
            if self._notifications_enabled:
                self._notify_force_arm_expired()
        elif self._notifications_enabled:
            # A non-forceable open-sensor warning has no force-arm window to
            # expire.  Quietly dismiss the stale prompt when its context TTL
            # elapses instead of replacing it with a misleading expiry notice.
            self._dismiss_arming_exception_notification()
        self._wipe_force_arm_state()
        self.async_write_ha_state()

    def _clear_stale_force_context(self) -> None:
        """Clear any pending force context and dismiss its prompt notification."""
        if self._force_context is not None:
            if self._notifications_enabled:
                self._dismiss_arming_exception_notification()
            self._clear_force_context()

    def _clear_force_context(self) -> None:
        """Cancel any pending TTL timer and wipe force-arm context attributes.

        TTL-driven expiry is handled by ``_async_handle_force_arm_expiry``
        scheduled in ``_set_force_context``; this method just performs the
        unconditional wipe used by the canonical resolution paths
        (force_arm, force_arm_cancel, sibling dismissal).
        """
        self._cancel_force_arm_expiry()
        self._wipe_force_arm_state()

    def _wipe_force_arm_state(self) -> None:
        """Clear the in-memory force-arm context dict and its public attributes.

        Shared by the timer expiry path and the canonical-resolution clear
        path so both stay in lock-step when new force-arm-related entity
        attributes get added.
        """
        self._force_context = None
        self._attr_extra_state_attributes.pop("arm_exceptions", None)
        self._attr_extra_state_attributes.pop("arm_exception_details", None)
        self._attr_extra_state_attributes.pop("arm_exception_active", None)
        self._attr_extra_state_attributes.pop("force_arm_available", None)

    def _notify_force_armed(
        self,
        bypassed: list[dict[str, Any]],
        *,
        unconfirmed: bool = False,
        partial: bool = False,
    ) -> None:
        """Schedule the "force-armed" (or unconfirmed/partial) notification."""
        self.hass.async_create_task(
            self._async_notify_force_armed(
                bypassed, unconfirmed=unconfirmed, partial=partial
            )
        )

    async def _async_reconcile_unconfirmed_force_arm(
        self,
        bypassed: list[dict[str, Any]],
        *,
        outcome: Literal["armed", "partial", "not_armed"],
        clear_mobile: bool,
    ) -> None:
        """Replace an unconfirmed auto-force alert based on the reconciled panel state."""
        notification_id = self._operation_unconfirmed_notification_id
        if outcome == "armed":
            # Create the confirmed persistent alert before touching mobile
            # services so a missing notify.<group> never drops confirmation.
            await self._async_notify_force_armed(
                bypassed, unconfirmed=False, send_mobile=False
            )
            await self.hass.services.async_call(
                domain="persistent_notification",
                service="dismiss",
                service_data={"notification_id": notification_id},
            )
            if clear_mobile:
                await self._async_send_mobile_notification(
                    {
                        "message": "clear_notification",
                        "data": {"tag": notification_id},
                    }
                )
            _, _, title, _, mobile_message = self._build_force_armed_strings(
                bypassed, unconfirmed=False, partial=False
            )
            await self._async_send_mobile_notification(
                {
                    "title": title,
                    "message": mobile_message,
                    "data": {"tag": self._force_armed_notification_id},
                }
            )
            return

        if outcome == "partial":
            await self._async_notify_force_armed(
                bypassed, partial=True, notification_id=notification_id
            )
            return

        entry = get_notification_strings(self.hass, "force_arm_not_armed")
        title = entry.get("title", "")
        await self.hass.services.async_call(
            domain="persistent_notification",
            service="create",
            service_data={
                "title": title,
                "message": entry.get("message", ""),
                "notification_id": notification_id,
            },
        )
        await self._async_send_mobile_notification(
            {
                "title": title,
                "message": entry.get("mobile_message", ""),
                "data": {"tag": notification_id},
            }
        )

    def _build_force_armed_strings(
        self,
        bypassed: list[dict[str, Any]],
        *,
        unconfirmed: bool,
        partial: bool,
    ) -> tuple[str, str, str, str, str]:
        """Return ``(key, sensor_list, title, persistent_message, mobile_message)``."""
        items, non_open = _format_exception_lines(self.hass, bypassed, [])
        if items:
            sensor_list = "\n".join(f"- {z}" for z in items)
            short_details = ", ".join(items)
        else:
            sensor_list = "- (unknown sensor)"
            short_details = "open sensor"

        if unconfirmed:
            key = (
                "force_arm_unconfirmed_exceptions"
                if non_open
                else "force_arm_unconfirmed"
            )
        elif partial:
            key = "force_arm_partial_exceptions" if non_open else "force_arm_partial"
        else:
            key = (
                "armed_with_sensor_exceptions" if non_open else "armed_with_exceptions"
            )
        entry = get_notification_strings(self.hass, key)
        title = entry.get("title", "")
        persistent_message = entry.get("message", "").replace(
            "{sensor_list}", sensor_list
        )
        mobile_message = entry.get("mobile_message", "").replace(
            "{sensor_list}", short_details
        )
        return key, sensor_list, title, persistent_message, mobile_message

    async def _async_notify_force_armed(
        self,
        bypassed: list[dict[str, Any]],
        *,
        unconfirmed: bool = False,
        partial: bool = False,
        notification_id: str | None = None,
        send_mobile: bool = True,
    ) -> None:
        """Send the persistent + mobile "force-armed" notification.

        The counterpart to the arm-exception prompt: an auto-forced arm
        suppresses the prompt and sends this instead so the user learns their
        alarm armed (or was sent unconfirmed / partly armed) past exceptions.
        """
        _, _, title, persistent_message, mobile_message = (
            self._build_force_armed_strings(
                bypassed, unconfirmed=unconfirmed, partial=partial
            )
        )
        target_id = notification_id or (
            self._operation_unconfirmed_notification_id
            if unconfirmed or partial
            else self._force_armed_notification_id
        )
        await self.hass.services.async_call(
            domain="persistent_notification",
            service="create",
            service_data={
                "title": title,
                "message": persistent_message,
                "notification_id": target_id,
            },
        )
        if send_mobile:
            await self._async_send_mobile_notification(
                {
                    "title": title,
                    "message": mobile_message,
                    "data": {"tag": target_id},
                }
            )

    @property
    def _force_armed_notification_id(self) -> str:
        """Per-installation id for the force-armed confirmation.

        Distinct from the arm-exception prompt id, and fixed so a later
        force-arm replaces this card rather than stacking a new one.
        """
        return f"{DOMAIN}.force_armed_{self.installation.number}"

    def _notify_force_arm_expired(self) -> None:
        """Update the persistent notification to indicate force-arm expired."""
        _notify(
            self.hass,
            f"arming_exception_{self.installation.number}",
            "force_arm_expired",
        )

    @property
    def _arming_exception_notification_id(self) -> str:
        """Return a per-installation persistent-notification ID."""
        return f"{DOMAIN}.arming_exception_{self.installation.number}"

    def _siblings_on_installation(self) -> list[BaseVerisureOwaAlarmPanel]:
        """Return all alarm panels (combined + sub-panels) for this installation.

        Walks ``hass.data[DOMAIN]`` config-entry buckets — each entry's
        ``combined_alarm_panels`` and ``axis_alarm_panels`` are populated by
        ``alarm_control_panel.__init__.async_setup_entry``.

        Always includes ``self``. Returns ``[self]`` if entry data is missing
        (defensive — early registration paths or test scaffolding may not
        have populated the buckets yet).
        """
        inst_num = self.installation.number
        siblings: list[BaseVerisureOwaAlarmPanel] = []
        domain_data = self.hass.data.get(DOMAIN, {})
        for entry_data in domain_data.values():
            if not isinstance(entry_data, dict):
                continue
            combined = entry_data.get("combined_alarm_panels", {}).get(inst_num)
            if combined is not None:
                siblings.append(combined)
            axis_panels = entry_data.get("axis_alarm_panels", {}).get(inst_num, {})
            siblings.extend(axis_panels.values())
        if self not in siblings:
            siblings.append(self)
        return siblings

    async def _dismiss_pending_force_context_on_siblings(
        self, *, reason: DismissalReason, new_mode: str
    ) -> None:
        """For every panel on this installation that has an active force-arm
        context, fire the dismissed event and clear the context.

        Called from the regular arm/disarm entry points (`_async_arm`,
        `async_alarm_disarm`) BEFORE the new operation dispatches, so the
        user sees stale notifications vanish immediately even if the new
        operation fails.

        Each panel that held a context is attributed in its own dismissed
        event with its own entity_id; typically only zero or one panel
        holds context at any time.
        """
        for panel in self._siblings_on_installation():
            if panel._force_context is None:  # pylint: disable=protected-access
                continue
            # Fire the public event first (panel attribution), then wipe
            # the panel's context. The integration's own dismissed-event
            # handler clears the shared notification.
            panel._fire_arming_exception_dismissed_event(  # pylint: disable=protected-access
                reason=reason,
                new_mode=new_mode,
            )
            panel._clear_force_context()  # pylint: disable=protected-access
            # Push the wiped `force_arm_available` / `arm_exceptions`
            # attributes to HA's state machine on every cleared panel.
            # `self` will be re-written by the caller's downstream
            # `set_arm_state` / disarm flow, but siblings have no other
            # path to refresh and would otherwise display stale
            # attributes until the next coordinator update.
            panel.async_write_ha_state()

    @property
    def _notifications_enabled(self) -> bool:
        """Return True if the built-in force-arm notification handler is active."""
        return self._config.get(CONF_FORCE_ARM_NOTIFICATIONS, True)

    def _register_arming_exception_handler(self) -> None:
        """Register event listeners for built-in arming exception notifications.

        Listens to:
        - ``verisure_owa_arming_exception`` (canonical) — sends initial
          persistent + mobile notifications with action buttons.
        - ``securitas_arming_exception`` — deprecated alias of the above,
          removed in v6.0.0. Deduplicated via _event_id so the handler
          fires at most once per arming exception even though both events
          carry the same payload.
        - ``verisure_owa_force_arm_expired`` — replaces the mobile
          notification with a button-less informational card on TTL
          expiry. The persistent side is updated directly by
          `_async_handle_force_arm_expiry` (the TTL timer callback),
          which fires the event AND calls `_notify_force_arm_expired()`
          in the same tick.
        - ``verisure_owa_arming_exception_dismissed`` — clears the shared
          installation-scoped persistent + mobile notifications when the
          stale force-arm context is dismissed (e.g. by a new arm/disarm
          on this or a sibling panel). Does NOT use the `_last_handled_event_id`
          dedup slot — dismissed events have unique `_event_id`s by
          construction and must not clobber the dedup slot used by
          arming-exception/expiry events.
        """

        @callback
        def _handle_arming_exception_event(event: Event) -> None:
            """Handle arming exception event for this entity."""
            if event.data.get("entity_id") != self.entity_id:
                return
            if event.data.get("auto_forced"):
                return
            eid = event.data.get("_event_id")
            if eid is not None and eid == self._last_handled_event_id:
                return
            self._last_handled_event_id = eid
            self._notify_arm_exceptions_from_event(event)

        @callback
        def _handle_force_arm_expired_event(event: Event) -> None:
            """Handle force-arm-expired event for this entity."""
            if event.data.get("entity_id") != self.entity_id:
                return
            eid = event.data.get("_event_id")
            # Reuse the same dedup slot — the same event_id can only ever
            # describe one transition, never both an arming exception AND
            # an expiry, so collisions are not possible in practice.
            if eid is not None and eid == self._last_handled_event_id:
                return
            self._last_handled_event_id = eid
            self._notify_force_arm_expired_mobile_from_event(event)

        @callback
        def _handle_arming_exception_dismissed_event(event: Event) -> None:
            """Handle dismissed event for this entity by clearing notifications."""
            if event.data.get("entity_id") != self.entity_id:
                return
            # The notifications-enabled gate lives in async_added_to_hass at
            # registration time; if we got here, the toggle was True. But the
            # config can change at runtime via the options flow, so re-check
            # before doing the dismiss work.
            if not self._notifications_enabled:
                return
            self._dismiss_arming_exception_notification()

        # Subscribe only to the verisure_owa_* form — fire_event always
        # emits both names, so a single listener catches every emission
        # the integration itself produces. A user-fired securitas_*
        # event won't trigger this listener; user-facing code should fire
        # the verisure_owa_* form.
        for event_type, handler in (
            (ARMING_EXCEPTION_EVENT_TYPE, _handle_arming_exception_event),
            (FORCE_ARM_EXPIRED_EVENT_TYPE, _handle_force_arm_expired_event),
            (
                ARMING_EXCEPTION_DISMISSED_EVENT_TYPE,
                _handle_arming_exception_dismissed_event,
            ),
        ):
            self.async_on_remove(self.hass.bus.async_listen(event_type, handler))

    def _notify_arm_exceptions_from_event(self, event: Event) -> None:
        """Send notifications about arming exceptions from event data."""
        self.hass.async_create_task(self._async_notify_arm_exceptions(event))

    async def _async_notify_arm_exceptions(self, event: Event) -> None:
        """Send translated persistent + mobile notifications for an arming exception."""
        raw_exceptions = (event.data.get("details") or {}).get("exceptions") or []
        fallback_zones = event.data.get("zones", [])
        items, non_open = _format_exception_lines(
            self.hass, raw_exceptions, fallback_zones
        )
        if items:
            sensor_list = "\n".join(f"- {z}" for z in items)
            short_details = ", ".join(items)
        else:
            sensor_list = "- (unknown sensor)"
            short_details = "open sensor"

        allow_forcing = event.data.get("allow_forcing", True)
        if non_open:
            translation_key = (
                "arm_blocked_exceptions"
                if allow_forcing
                else "arm_blocked_exceptions_no_force"
            )
        else:
            translation_key = (
                "arm_blocked_open_sensors"
                if allow_forcing
                else "arm_blocked_open_sensors_no_force"
            )
        entry = get_notification_strings(self.hass, translation_key)
        title = entry.get("title", "")
        persistent_message = entry.get("message", "").replace(
            "{sensor_list}", sensor_list
        )
        mobile_message = entry.get("mobile_message", "").replace(
            "{sensor_list}", short_details
        )
        force_arm_label = entry.get("force_arm_action", "")
        cancel_label = entry.get("cancel_action", "")

        await self.hass.services.async_call(
            domain="persistent_notification",
            service="create",
            service_data={
                "title": title,
                "message": persistent_message,
                "notification_id": self._arming_exception_notification_id,
            },
        )

        notify_group = self._config.get(CONF_NOTIFY_GROUP)
        if notify_group:
            notification_data: dict[str, Any] = {
                "tag": self._arming_exception_notification_id,
            }
            if allow_forcing:
                notification_data["actions"] = [
                    {
                        "action": f"SECURITAS_FORCE_ARM_{self.installation.number}",
                        "title": force_arm_label,
                    },
                    {
                        "action": (
                            f"SECURITAS_CANCEL_FORCE_ARM_{self.installation.number}"
                        ),
                        "title": cancel_label,
                    },
                ]
            await self.hass.services.async_call(
                domain="notify",
                service=notify_group,
                service_data={
                    "title": title,
                    "message": mobile_message,
                    "data": notification_data,
                },
            )

    async def _async_notify_force_arm_expired_mobile(self, event: Event) -> None:
        """Replace the mobile arming-exception notification with a button-less
        informational card when the force-arm window expires.

        Same `tag` as the original notification (so iOS/Android updates the
        existing card in place rather than stacking a new one). No `actions`
        array — the buttons are removed.

        No-ops when notifications are disabled or no notify_group is configured.
        Per-entity scoped: ignores events whose entity_id is not ours.
        """
        if event.data.get("entity_id") != self.entity_id:
            return
        if not self._notifications_enabled:
            return
        notify_group = self._config.get(CONF_NOTIFY_GROUP)
        if not notify_group:
            return

        entry = get_notification_strings(self.hass, "force_arm_expired")
        title = entry.get("title", "")
        # Fall back to message if mobile_message is missing — defensive against
        # partial translation data; existing tests assert mobile_message is
        # present in every locale we ship, but a future locale might lag.
        mobile_message = entry.get("mobile_message") or entry.get("message", "")

        await self.hass.services.async_call(
            domain="notify",
            service=notify_group,
            service_data={
                "title": title,
                "message": mobile_message,
                "data": {
                    "tag": self._arming_exception_notification_id,
                },
            },
        )

    def _notify_force_arm_expired_mobile_from_event(self, event: Event) -> None:
        """Schedule the async expiry-mobile-notify on the HA loop."""
        self.hass.async_create_task(self._async_notify_force_arm_expired_mobile(event))

    def _dismiss_arming_exception_notification(self) -> None:
        """Dismiss the persistent and mobile arming-exception notifications."""
        self.hass.async_create_task(
            self.hass.services.async_call(
                domain="persistent_notification",
                service="dismiss",
                service_data={
                    "notification_id": self._arming_exception_notification_id
                },
            )
        )
        # Clear mobile notification if notify group is configured
        notify_group = self._config.get(CONF_NOTIFY_GROUP)
        if notify_group:
            self.hass.async_create_task(
                self.hass.services.async_call(
                    domain="notify",
                    service=notify_group,
                    service_data={
                        "message": "clear_notification",
                        "data": {
                            "tag": self._arming_exception_notification_id,
                        },
                    },
                )
            )

    async def async_force_arm_cancel(self) -> None:
        """Cancel a pending force-arm context.

        Called by the verisure_owa.force_arm_cancel service. Clears the stored
        exception context and dismisses the arming-exception notification.
        """
        if self._force_context is None:
            _LOGGER.warning(
                "force_arm_cancel called for %s but no force context available",
                self.installation.number,
            )
            return
        _LOGGER.info("Arming-exception prompt cancelled by user")
        self._clear_force_context()
        if self._notifications_enabled:
            self._dismiss_arming_exception_notification()
        self.async_write_ha_state()

    async def async_force_arm(self, code: str | None = None) -> None:
        """Force-arm using stored exception context.

        Called by the verisure_owa.force_arm service. Re-arms in the same mode
        that previously failed, passing the stored referenceId and suid to
        override non-blocking exceptions.

        The presence of self._force_context is itself proof that a PIN-
        authenticated arm reached the server within the last scan_interval
        — set_arm_state can only populate the context after _async_arm
        passes _check_code_for_arm_if_required.  So we don't re-prompt for
        the PIN on this second-half completion (which would also break the
        mobile-notification tap flow, since notifications can't carry a PIN).

        If a service caller passes ``code`` explicitly (defence-in-depth for
        paranoid automations) we still validate it against the configured PIN.
        """
        if self._read_only:
            raise read_only_error(self.entity_id)
        if self._force_context is None:
            _LOGGER.warning(
                "force_arm called for %s but no force context available",
                self.installation.number,
            )
            return
        if not self._force_context.get("allow_forcing", True):
            _LOGGER.warning(
                "force_arm called for %s but the panel did not allow forcing",
                self.installation.number,
            )
            return
        if code is not None:
            self._check_code(code)
        mode = self._force_context["mode"]
        ref_id = self._force_context["reference_id"]
        suid = self._force_context["suid"]
        # Capture exceptions before _clear_force_context wipes the context —
        # set_arm_state's success path uses these to populate the injected
        # `armed_with_exceptions` event with the bypassed-zone list.
        bypassed = list(self._force_context.get("exceptions", []))
        _LOGGER.info(
            "Force-arming: overriding previous exceptions %s",
            [e.get("alias") for e in bypassed],
        )
        self._clear_force_context()
        if self._notifications_enabled:
            self._dismiss_arming_exception_notification()
        await self.set_arm_state(
            mode,
            force_arming_remote_id=ref_id,
            suid=suid,
            bypassed_exceptions=bypassed,
        )

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        """Send arm home command."""
        await self._async_arm(AlarmControlPanelState.ARMED_HOME, code)

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        """Send arm away command."""
        await self._async_arm(AlarmControlPanelState.ARMED_AWAY, code)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        """Send arm night command."""
        await self._async_arm(AlarmControlPanelState.ARMED_NIGHT, code)

    async def async_alarm_arm_custom_bypass(self, code: str | None = None) -> None:
        """Send arm perimeter command."""
        await self._async_arm(AlarmControlPanelState.ARMED_CUSTOM_BYPASS, code)

    async def async_alarm_arm_vacation(self, code: str | None = None) -> None:
        """Send arm vacation command."""
        await self._async_arm(AlarmControlPanelState.ARMED_VACATION, code)

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:  # type: ignore[override]
        """Return the state of the alarm."""
        if self._state is None:
            return None
        if isinstance(self._state, AlarmControlPanelState):
            return self._state
        # Fallback for any string state values
        try:
            return AlarmControlPanelState(self._state)
        except ValueError:
            return None

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:  # type: ignore[override]
        """Return the list of supported features."""
        features = AlarmControlPanelEntityFeature(0)
        if self._read_only:
            return features
        if AlarmControlPanelState.ARMED_HOME in self._command_map:
            features |= AlarmControlPanelEntityFeature.ARM_HOME
        if AlarmControlPanelState.ARMED_AWAY in self._command_map:
            features |= AlarmControlPanelEntityFeature.ARM_AWAY
        if AlarmControlPanelState.ARMED_NIGHT in self._command_map:
            features |= AlarmControlPanelEntityFeature.ARM_NIGHT
        if AlarmControlPanelState.ARMED_CUSTOM_BYPASS in self._command_map:
            features |= AlarmControlPanelEntityFeature.ARM_CUSTOM_BYPASS
        if AlarmControlPanelState.ARMED_VACATION in self._command_map:
            features |= AlarmControlPanelEntityFeature.ARM_VACATION
        return features
