"""Combined and per-axis Verisure OWA alarm panels.

The Combined panel drives all three axes (interior/perimeter/annex) via
the user's HA-state mappings, while the sub-panels (Interior, Perimeter,
Annex) project the coordinator's joint state onto a single axis and
preserve the others when computing target states.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature,  # type: ignore[attr-defined]
)
from homeassistant.components.alarm_control_panel.const import AlarmControlPanelState
from homeassistant.exceptions import HomeAssistantError

from ..const import (
    CIRCUIT_ANNEX,
    CIRCUIT_INTERIOR,
    CIRCUIT_PERIMETER,
    DOMAIN,
)
from ..coordinators import AlarmStatusData
from ..verisure_owa_api import (
    OperationStatus,
    VerisureOwaError,
    VerisureOwaState,
    is_proto_letter,
)
from ..verisure_owa_api.command_resolver import (
    PROTO_TO_ALARM_STATE,
    VERISURE_OWA_STATE_TO_ALARM_STATE,
    AlarmState,
    AnnexMode,
    InteriorMode,
    PerimeterMode,
)
from ..verisure_owa_api.exceptions import OperationTimeoutError
from ._base import (
    BaseVerisureOwaAlarmPanel,
    _modelled_state,
    armed_circuits,
    build_partial_disarm_target,
)

_LOGGER = logging.getLogger(__name__)


class CombinedVerisureOwaAlarmPanel(BaseVerisureOwaAlarmPanel):
    """The household-intent panel — drives all three axes via the user's
    HA-state-to-VerisureOwaState mapping configured in options."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._attr_name = f"{self._installation.alias} Main"

    @property
    def suggested_object_id(self) -> str:
        """Force the entity_id slug to ``<alias>``, matching the v4 layout.

        With ``has_entity_name = False`` the default would slugify the friendly
        name ``<alias> Main`` and produce ``<alias>_main``, which breaks v4
        dashboards. Returning the bare installation alias here is what HA
        seeds the entity_id from on first registration.
        """
        return self._installation.alias

    def _resolve_target_state(self, ha_state: str) -> AlarmState:
        """Convert an HA alarm mode to an AlarmState using the verisure state map."""
        if ha_state == AlarmControlPanelState.DISARMED:
            return VERISURE_OWA_STATE_TO_ALARM_STATE[VerisureOwaState.DISARMED]
        securitas_state = self._securitas_state_map.get(ha_state)
        if securitas_state is None:
            raise VerisureOwaError(f"Unsupported alarm mode: {ha_state}")
        return VERISURE_OWA_STATE_TO_ALARM_STATE[securitas_state]

    def _extract_state(self, joint_state: AlarmState) -> AlarmControlPanelState | None:
        """For the combined panel, map joint state back to HA via user mappings."""
        for ha_state, sec_state in self._securitas_state_map.items():
            if VERISURE_OWA_STATE_TO_ALARM_STATE.get(sec_state) == joint_state:
                try:
                    return AlarmControlPanelState(ha_state)
                except ValueError:
                    return None
        return None

    async def execute_partial_disarm(self, circuits: list[str]) -> bool | None:
        """Disarm those of ``circuits`` that are armed, leaving others unchanged.

        Returns None at once when ``circuits`` is empty; otherwise waits first
        for any operation already running on any panel of the installation,
        then judges what is armed from the installation's latest
        known state (see ``_confirmed_alarm_state``).

        Returns:
            None  — nothing among ``circuits`` was armed; no command was sent.
            True  — the armed circuits were disarmed.
            False — the disarm failed, or the wait gave up.

        Drives the same optimistic-state lifecycle as a user-initiated disarm
        on each affected entity (this combined panel + any registered axis
        sub-panel for the circuits being disarmed): DISARMING during the
        transition, post-result state on success, rollback on failure.
        Concludes with a coordinator refresh so other observers don't have to
        wait for the next poll to see the change.

        When that state is unreadable or not yet confirmed by the panel (never
        polled, an unmodelled proto code like 'N' after a central-station
        reset, or an unconfirmed answer), every requested circuit is disarmed
        unconditionally rather than skipped, which would leave the door
        unlocked over an armed alarm (#550).

        In read-only mode it sends nothing: it returns None when the known
        state shows none of ``circuits`` armed, and False when one is armed or
        the state is not known. The caller may be a lock in another entry for
        the same installation, which finds this panel through
        ``main_panel_for()``.
        """
        if not circuits:
            return None
        try:
            await self._wait_until_idle(disarm=True)
        except HomeAssistantError:
            return False
        # target stays None when the state is unreadable or unconfirmed; the
        # circuits are then disarmed unconditionally.
        target: AlarmState | None = None
        current = self._confirmed_alarm_state()
        if current is not None:
            armed = armed_circuits(current)
            circuits = [c for c in circuits if c in armed]
            if not circuits:
                return None
            target = build_partial_disarm_target(current, circuits)
        if self._read_only:
            return False
        affected = [self, *self._affected_axis_subpanels(circuits)]

        # pylint: disable=protected-access
        switched: list[BaseVerisureOwaAlarmPanel] = []
        ok = False
        self._operation.begin("partial_disarm", affected)
        try:
            for entity in affected:
                switched.append(entity)
                entity._force_state(AlarmControlPanelState.DISARMING)
            if target is not None:
                result = await self._execute_transition(target)
            else:
                result = await self._disarm_circuits_unconditional(set(circuits))
            for entity in affected:
                entity.update_status_alarm(result)
            self._finish_force_arm_alert_after_command(  # type: ignore[attr-defined]
                result.protom_response, axes=frozenset(circuits)
            )
            ok = True
        except (VerisureOwaError, HomeAssistantError) as err:
            if isinstance(err, OperationTimeoutError):
                alert = self._get_force_arm_alert()  # type: ignore[attr-defined]
                if alert is not None and self._axes_cover_alert(  # type: ignore[attr-defined]
                    frozenset(circuits), alert
                ):
                    self._dismiss_force_arm_alert(  # type: ignore[attr-defined]
                        dismiss_persistent=True, clear_provisional=True
                    )
            # VerisureOwaError includes OperationTimeoutError (command accepted
            # but the confirmation poll didn't resolve): it is rolled back in
            # the `finally` below — unlike the user-facing arm/disarm paths,
            # which treat that as accepted-but-provisional. The rollback shows the circuits as
            # still-armed (the fail-safe direction) but reports failure to the
            # lock automation. (Provisional semantics for this multi-entity
            # path are a tracked #508 follow-up.) HomeAssistantError means every
            # disarm alternative was rejected by the panel — roll back too
            # rather than leave the entities stuck in DISARMING.
            detail = err.log_detail() if isinstance(err, VerisureOwaError) else err
            _LOGGER.error(
                "Partial disarm failed for %s circuits %s: %s",
                self._installation.number,
                circuits,
                detail,
            )
            return False
        finally:
            # Every exit that did not succeed (handled error, unforeseen error,
            # cancellation) shows the circuits as still armed. The operation
            # ends before any state write, which can raise: an operation left
            # running would hold every later command until the wait gives up.
            if not ok:
                for entity in switched:
                    entity._state = entity._last_state
            self._operation.end()
            for entity in switched:
                entity.async_write_ha_state()
        await self.coordinator.async_request_refresh()
        return True

    def _affected_axis_subpanels(
        self, circuits: list[str]
    ) -> list[BaseVerisureOwaAlarmPanel]:
        """Look up registered sub-panel entities matching the given circuits.

        Returns an empty list when there is no entry_data registration (test
        contexts) or when the circuits don't map to any active sub-panel.
        """
        if self.hass is None:
            return []
        entry_id = getattr(self.coordinator.config_entry, "entry_id", None)
        if entry_id is None:
            return []
        domain_data = self.hass.data.get(DOMAIN, {})
        entry_data = domain_data.get(entry_id)
        if not isinstance(entry_data, dict):
            return []
        axis_panels = entry_data.get("axis_alarm_panels", {}).get(
            self._installation.number, {}
        )
        return [axis_panels[c] for c in circuits if c in axis_panels]


# Per circuit: the AlarmState field it maps to, its off value, and the armed
# value a disarm is planned from when the axis may really be armed.
_AXIS_FIELDS: dict[str, tuple[str, Any, Any]] = {
    CIRCUIT_INTERIOR: ("interior", InteriorMode.OFF, InteriorMode.TOTAL),
    CIRCUIT_PERIMETER: ("perimeter", PerimeterMode.OFF, PerimeterMode.ON),
    CIRCUIT_ANNEX: ("annex", AnnexMode.OFF, AnnexMode.ON),
}


class _AxisSubPanelMixin:
    """Mixin that routes state updates through _extract_state(joint_state).

    Sub-panels override _extract_state() to project the coordinator's joint
    AlarmState onto a single axis.  The base-class _update_from_coordinator()
    and update_status_alarm() use _status_map (the combined-panel user-mapping)
    which is wrong for axis sub-panels.  This mixin replaces both paths.
    """

    # Sub-panels don't expose user-editable state mappings, so a
    # panel-rejected command can't be worked around in options — the
    # right action is to drop the feature and tell the user it's been
    # disabled. The Main panel keeps the default (True) and points users
    # at the mappings UI instead.
    _is_mappable: bool = False

    # Set by each concrete sub-panel to the circuit it drives.
    _AXIS: str

    def _full_disarm_circuits(self) -> set[str]:
        """A sub-panel only ever clears its own axis, even from an unknown
        state — the other axes' real state is unreadable, so they must be
        left untouched instead of blindly disarmed (#550)."""
        return {self._AXIS}

    def _unconfirmed_planning_state(
        self, current: AlarmState, target: AlarmState
    ) -> AlarmState:
        """Plan a disarm of this axis as if the axis were still armed, when
        any state the installation may really be in has it armed.

        The provisional state may show the axis off only because an earlier
        disarm was accepted but never confirmed; planning from it would send
        nothing. The resolver then sends the disarm again and keeps the
        other axes as they were. When every possible state has the axis off
        (say, only another axis's arm is unconfirmed), nothing is sent.
        """
        field, off, armed = _AXIS_FIELDS[self._AXIS]
        if getattr(target, field) != off or getattr(current, field) != off:
            return current
        possible = [
            _modelled_state(code)
            for code in self.coordinator.possible_proto_codes  # type: ignore[attr-defined]
        ]
        if all(
            state is not None and getattr(state, field) == off for state in possible
        ):
            return current
        return current.model_copy(update={field: armed})

    def _joint_state(self) -> AlarmState:
        """The installation's state the other axes are kept at when planning."""
        return self._planning_state() or self.coordinator.alarm_state  # type: ignore[attr-defined]

    @property
    def suggested_object_id(self) -> str:
        """Force the entity_id slug to ``<alias>_<circuit>`` on fresh installs.

        ``_SUFFIX`` is the *unique-id* suffix (``_interior`` / ``_perimeter``
        / ``_annex``) — kept as-is so existing registry entries keep the same
        unique_id. The *display* slug returned here uses a **space**
        separator (``"<alias> interior"``), not the unique-id underscore, for
        the HA 2026.5+ entity-registry path:

        HA 2026.5 unconditionally prepends the device name onto the
        registry's ``object_id_base`` for entities with
        ``has_entity_name=False``, then runs a strip-prefix heuristic to
        avoid doubling. That heuristic only recognises space/dash/colon as
        the separator following the matched prefix — an underscore between
        ``<alias>`` and ``_<circuit>`` is not stripped, so the device name
        ends up prepended twice and the entity_id comes out as
        ``alarm_control_panel.<alias>_<alias>_<circuit>`` (the
        "doubled-alias collision form"). Returning a space-separated value
        here keeps the heuristic happy and produces the canonical
        ``alarm_control_panel.<alias>_<circuit>`` after HA's own slugify
        pass. The same value still works on HA < 2026.5 (which never
        prepends the device name when ``has_entity_name=False``) because
        slugify maps space → ``_`` in either case.

        The ``_heal_subpanel_entity_id`` helper relocates already-broken
        entries on existing installs that got the underscore-form slug
        before this fix landed.
        """
        circuit = self._SUFFIX.lstrip("_")  # type: ignore[attr-defined]
        return f"{self._installation.alias} {circuit}"  # type: ignore[attr-defined]

    def _update_from_coordinator(self, data: AlarmStatusData) -> None:  # type: ignore[override]
        """Project the coordinator's joint state onto this panel's axis.

        Stores any well-formed proto code (single uppercase letter) so that the
        refuse-on-unknown-state gate in _execute_transition fires for codes we
        don't yet model.  For codes we do model, also project the coordinator's
        joint state onto this axis; unknown codes preserve the previous _state
        because coordinator.alarm_state defaults to all-OFF for them, which
        would otherwise make the sub-panel silently report DISARMED while the
        system is actually armed.
        """
        # Refresh resolver capabilities — they may have been populated late.
        self._resolver.update_capabilities(  # type: ignore[attr-defined]
            has_peri=self.coordinator.has_peri  # type: ignore[attr-defined]
        )
        status = data.status
        if not status.status:
            return
        proto_code = status.status
        if not is_proto_letter(proto_code):
            return
        self._last_proto_code = proto_code  # type: ignore[attr-defined]
        # Reconcile any provisional (accepted-but-unconfirmed) arm/disarm.
        # The base _update_from_coordinator does this, but this override
        # replaces it — so call it here too or sub-panels never clear. (#508)
        self._reconcile_provisional(proto_code)  # type: ignore[attr-defined]
        if proto_code not in PROTO_TO_ALARM_STATE:
            return
        joint = self.coordinator.alarm_state  # type: ignore[attr-defined]
        self._state = self._extract_state(joint)  # type: ignore[attr-defined]

    def update_status_alarm(  # type: ignore[override]
        self, status: OperationStatus | None = None
    ) -> None:
        """Update state after an arm/disarm operation using the joint-state projection."""
        if not self._store_operation_status_metadata(status):  # type: ignore[attr-defined]
            return
        assert status is not None  # narrowed by _store_operation_status_metadata
        # The coordinator hasn't refreshed yet at this point, so reconstruct the
        # AlarmState from the proto code; if unknown, fall back to the (stale)
        # coordinator joint state to preserve the most recent known projection.
        joint = PROTO_TO_ALARM_STATE.get(
            status.protom_response,
            self.coordinator.alarm_state,  # type: ignore[attr-defined]
        )
        self._state = self._extract_state(joint)  # type: ignore[attr-defined]

    def _alert_axes(self, target: AlarmState) -> frozenset[str]:
        """A sub-panel's force-arm alert covers only its own axis."""
        del target
        return frozenset({self._AXIS})

    def _command_axes(self) -> frozenset[str]:
        """A sub-panel's command covers only its own axis."""
        return frozenset({self._AXIS})

    def _classify_target_in(
        self,
        target: AlarmState,
        reported: AlarmState,
        before: AlarmState | None = None,
    ) -> str:
        """Classify whether this sub-panel's own axis reached ``target``."""
        field, off, _armed = _AXIS_FIELDS[self._AXIS]
        got = getattr(reported, field)
        want = getattr(target, field)
        if got == want:
            return "armed"
        prev = None if before is None else getattr(before, field)
        if got != off and (prev is None or got != prev):
            return "partial"
        return "not_armed"

    def _show_state_check_answer(self, status: OperationStatus) -> None:
        """Keep the display when the answer is a code we don't model, as a
        poll does: update_status_alarm's fallback (the last poll, or all off)
        could show an armed axis as disarmed."""
        if status.protom_response in PROTO_TO_ALARM_STATE:
            super()._show_state_check_answer(status)  # type: ignore[misc]
            return
        self._store_operation_status_metadata(status)  # type: ignore[attr-defined]

    async def async_added_to_hass(self) -> None:  # type: ignore[override]
        """Sync the entity registry with the resolver-hydrated feature set.

        On HA restart the resolver is rehydrated from the persisted
        ``unsupported_commands`` mapping, but no ``_persist_unsupported``
        call fires (no rejection happens — we just refuse to try the
        known-bad command). HA's auto-registry-update doesn't reliably
        propagate the new ``supported_features`` for sub-panels, so a
        previously-rejected button would reappear on the card without
        this explicit sync.

        Shared by all three sub-panels so the feature-drop is consistent
        regardless of which axis the rejection was on.
        """
        await super().async_added_to_hass()  # type: ignore[misc]
        self._force_registry_supported_features()  # type: ignore[attr-defined]


class InteriorVerisureOwaAlarmPanel(_AxisSubPanelMixin, BaseVerisureOwaAlarmPanel):
    """Sub-panel driving only the interior axis.

    Capabilities (ARMDAY, ARMNIGHT, ARM) gate which HA states are exposed.
    The perimeter and annex axes are preserved from the installation's latest
    known state (``_planning_state``) when computing target states.
    """

    _SUFFIX = "_interior"
    _AXIS = CIRCUIT_INTERIOR

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._attr_unique_id = f"{self._attr_unique_id}{self._SUFFIX}"
        self._attr_name = f"{self._installation.alias} Interior"
        # Seed _attr_supported_features so HA's cached_property mechanism
        # (and the entity registry's cached supported_features) start from
        # the current resolver state. The @property below stays authoritative
        # for live reads, but the cached_property is what HA's
        # __async_calculate_state compares against the registry — keeping
        # _attr in sync ensures the registry-update path sees the change.
        self._recompute_supported_features()

    def _compute_supported_features(self) -> AlarmControlPanelEntityFeature:
        """Build the current resolver-gated feature set for this sub-panel.

        Single source of truth shared by the live ``supported_features``
        @property (HA reads it on every state calculation) and
        ``_recompute_supported_features`` (which writes the value into
        ``_attr_supported_features`` for HA's cached_property + entity-
        registry path).

        We deliberately do NOT gate on the JWT capability set: empirically
        (Italian SDVECU OWNER) the JWT 'cap' claim can be both incomplete
        and wrong about which arming commands the panel accepts — e.g.
        claiming ARMNIGHT while the panel rejects ARMNIGHT1 with "not valid
        for Central Unit", and omitting ARMDAY while the panel happily
        accepts ARMDAY1. Instead start with all three interior modes and
        drop ones whose underlying command has been rejected at runtime;
        the rejection set is hydrated from persisted state on setup so a
        mode disabled once stays disabled across HA restarts.
        """
        if self._read_only:
            return AlarmControlPanelEntityFeature(0)
        features = AlarmControlPanelEntityFeature(0)
        if self._resolver.can_reach_interior(InteriorMode.DAY):
            features |= AlarmControlPanelEntityFeature.ARM_HOME
        if self._resolver.can_reach_interior(InteriorMode.NIGHT):
            features |= AlarmControlPanelEntityFeature.ARM_NIGHT
        if self._resolver.can_reach_interior(InteriorMode.TOTAL):
            features |= AlarmControlPanelEntityFeature.ARM_AWAY
        return features

    def _recompute_supported_features(self) -> None:
        self._attr_supported_features = self._compute_supported_features()

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:  # type: ignore[override]
        return self._compute_supported_features()

    def _resolve_target_state(self, ha_state: str) -> AlarmState:
        """Map an HA state to a target AlarmState that touches only the interior axis."""
        interior_target_map: dict[str, InteriorMode] = {
            AlarmControlPanelState.ARMED_HOME: InteriorMode.DAY,
            AlarmControlPanelState.ARMED_NIGHT: InteriorMode.NIGHT,
            AlarmControlPanelState.ARMED_AWAY: InteriorMode.TOTAL,
            AlarmControlPanelState.DISARMED: InteriorMode.OFF,
        }
        if ha_state not in interior_target_map:
            raise VerisureOwaError(
                f"Unsupported alarm mode for Interior panel: {ha_state}"
            )
        current = self._joint_state()
        return AlarmState(
            interior=interior_target_map[ha_state],
            perimeter=current.perimeter,
            annex=current.annex,
        )

    def _extract_state(self, joint_state: AlarmState) -> AlarmControlPanelState | None:
        """Project the joint state onto the interior axis only."""
        mapping = {
            InteriorMode.OFF: AlarmControlPanelState.DISARMED,
            InteriorMode.DAY: AlarmControlPanelState.ARMED_HOME,
            InteriorMode.NIGHT: AlarmControlPanelState.ARMED_NIGHT,
            InteriorMode.TOTAL: AlarmControlPanelState.ARMED_AWAY,
        }
        return mapping.get(joint_state.interior)


class PerimeterVerisureOwaAlarmPanel(_AxisSubPanelMixin, BaseVerisureOwaAlarmPanel):
    """Sub-panel driving only the perimeter axis.

    Perimeter is binary (ON/OFF). The interior and annex axes are preserved
    from the installation's latest known state when computing target states.
    """

    _SUFFIX = "_perimeter"
    _AXIS = CIRCUIT_PERIMETER

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._attr_unique_id = f"{self._attr_unique_id}{self._SUFFIX}"
        self._attr_name = f"{self._installation.alias} Perimeter"
        self._recompute_supported_features()

    def _compute_supported_features(self) -> AlarmControlPanelEntityFeature:
        """Return ``ARM_AWAY`` unless the resolver has marked ``PERI1`` unsupported.

        Perimeter is binary (ON/OFF) and ``PERI1`` is the only standalone
        arm-perimeter command, so a panel rejection makes the entire
        sub-panel button unreachable — drop ``ARM_AWAY`` rather than keep
        showing a button that will fail.
        """
        if self._read_only:
            return AlarmControlPanelEntityFeature(0)
        if self._resolver.can_reach_perimeter(PerimeterMode.ON):
            return AlarmControlPanelEntityFeature.ARM_AWAY
        return AlarmControlPanelEntityFeature(0)

    def _recompute_supported_features(self) -> None:
        self._attr_supported_features = self._compute_supported_features()

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:  # type: ignore[override]
        return self._compute_supported_features()

    def _resolve_target_state(self, ha_state: str) -> AlarmState:
        """Map an HA state to a target AlarmState that touches only the perimeter axis."""
        perimeter_target_map: dict[str, PerimeterMode] = {
            AlarmControlPanelState.ARMED_AWAY: PerimeterMode.ON,
            AlarmControlPanelState.DISARMED: PerimeterMode.OFF,
        }
        if ha_state not in perimeter_target_map:
            raise VerisureOwaError(
                f"Unsupported alarm mode for Perimeter panel: {ha_state}"
            )
        current = self._joint_state()
        return AlarmState(
            interior=current.interior,
            perimeter=perimeter_target_map[ha_state],
            annex=current.annex,
        )

    def _extract_state(self, joint_state: AlarmState) -> AlarmControlPanelState | None:
        """Project the joint state onto the perimeter axis only."""
        mapping = {
            PerimeterMode.OFF: AlarmControlPanelState.DISARMED,
            PerimeterMode.ON: AlarmControlPanelState.ARMED_AWAY,
        }
        return mapping.get(joint_state.perimeter)


class AnnexVerisureOwaAlarmPanel(_AxisSubPanelMixin, BaseVerisureOwaAlarmPanel):
    """Sub-panel driving only the annex axis.

    Annex is binary (ON/OFF). The interior and perimeter axes are preserved
    from the installation's latest known state when computing target states.
    """

    _SUFFIX = "_annex"
    _AXIS = CIRCUIT_ANNEX

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._attr_unique_id = f"{self._attr_unique_id}{self._SUFFIX}"
        self._attr_name = f"{self._installation.alias} Annex"
        self._recompute_supported_features()

    def _compute_supported_features(self) -> AlarmControlPanelEntityFeature:
        """Return ``ARM_AWAY`` unless the resolver has marked ``ARMANNEX1``
        unsupported. Mirrors the Perimeter sub-panel: annex is binary and
        ``ARMANNEX1`` is the only arm-annex wire command, so a panel
        rejection makes the button unreachable."""
        if self._read_only:
            return AlarmControlPanelEntityFeature(0)
        if self._resolver.can_reach_annex(AnnexMode.ON):
            return AlarmControlPanelEntityFeature.ARM_AWAY
        return AlarmControlPanelEntityFeature(0)

    def _recompute_supported_features(self) -> None:
        self._attr_supported_features = self._compute_supported_features()

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:  # type: ignore[override]
        return self._compute_supported_features()

    def _resolve_target_state(self, ha_state: str) -> AlarmState:
        """Map an HA state to a target AlarmState that touches only the annex axis."""
        annex_target_map: dict[str, AnnexMode] = {
            AlarmControlPanelState.ARMED_AWAY: AnnexMode.ON,
            AlarmControlPanelState.DISARMED: AnnexMode.OFF,
        }
        if ha_state not in annex_target_map:
            raise VerisureOwaError(
                f"Unsupported alarm mode for Annex panel: {ha_state}"
            )
        current = self._joint_state()
        return AlarmState(
            interior=current.interior,
            perimeter=current.perimeter,
            annex=annex_target_map[ha_state],
        )

    def _extract_state(self, joint_state: AlarmState) -> AlarmControlPanelState | None:
        """Project the joint state onto the annex axis only."""
        mapping = {
            AnnexMode.OFF: AlarmControlPanelState.DISARMED,
            AnnexMode.ON: AlarmControlPanelState.ARMED_AWAY,
        }
        return mapping.get(joint_state.annex)
