"""Shared base entity for Verisure OWA integration."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from . import DOMAIN
from .const import READ_ONLY_MODE_ERROR
from .verisure_owa_api.models import CameraDevice, Installation

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .hub import VerisureHub
    from .verisure_owa_api.models import SmartLock


# `via_device` (the identifier-tuple form) is deprecated in HA 2026.8 and
# removed in 2027.8; its replacement is `via_device_id`, the parent device's
# registry id.  But `via_device_id` is only accepted by
# `async_get_or_create` — into which HA unpacks DeviceInfo — from 2026.8 on;
# on the older cores we still support (>= 2025.2) it raises TypeError.  Probe
# the real signature so one build works on both: the kwargs that method
# accepts are exactly what gates whether `via_device_id` is usable.
_SUPPORTS_VIA_DEVICE_ID: bool = (
    "via_device_id"
    in inspect.signature(dr.DeviceRegistry.async_get_or_create).parameters
)


def _installation_link(
    installation: Installation,
    hass: HomeAssistant | None,
    config_entry_id: str | None,
) -> dict[str, Any]:
    """Return the DeviceInfo field that points a child at its installation.

    `via_device_id` when the core accepts it (HA 2026.8 or newer) and the parent
    is found in the registry for this config entry; otherwise `via_device`,
    which links the child exactly as before (first setup, no `hass` or
    config-entry context, or HA < 2026.8).

    Returned as keyword arguments because DeviceInfo is a dict on older cores
    and a dataclass on newer ones, where setting a field by key is deprecated
    (reported from HA 2026.12).
    """
    parent = (DOMAIN, f"v4_securitas_direct.{installation.number}")
    if _SUPPORTS_VIA_DEVICE_ID and hass is not None and config_entry_id is not None:
        get_device_id = getattr(dr, "async_get_device_id_by_identifier", None)
        if get_device_id is not None:
            try:
                return {
                    "via_device_id": get_device_id(
                        hass,
                        parent,
                        config_entry_id=config_entry_id,
                    )
                }
            except ValueError:
                pass
    return {"via_device": parent}


def read_only_error(entity_id: str | None) -> ServiceValidationError:
    """The error an entity raises for an action refused in read-only mode."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=READ_ONLY_MODE_ERROR,
        translation_placeholders={"entity_id": entity_id or ""},
    )


def securitas_device_info(installation: Installation) -> DeviceInfo:
    """Build DeviceInfo that groups entities under the installation device."""
    return DeviceInfo(
        identifiers={(DOMAIN, f"v4_securitas_direct.{installation.number}")},
        manufacturer="Verisure",
        model=installation.panel,
        name=installation.alias,
        hw_version=installation.type,
    )


def camera_device_info(
    installation: Installation,
    camera_device: CameraDevice,
    hass: HomeAssistant | None = None,
    *,
    config_entry_id: str | None = None,
) -> DeviceInfo:
    """Build DeviceInfo for a per-camera child device."""
    return DeviceInfo(
        identifiers={
            (
                DOMAIN,
                f"v4_securitas_direct.{installation.number}_camera_{camera_device.zone_id}",
            )
        },
        name=camera_device.name,
        manufacturer="Verisure",
        model="Camera",
        **_installation_link(installation, hass, config_entry_id),
    )


def lock_device_info(
    installation: Installation,
    device_id: str,
    name: str | None,
    lock_config: SmartLock | None,
    hass: HomeAssistant | None = None,
    *,
    config_entry_id: str | None = None,
) -> DeviceInfo:
    """Build DeviceInfo for a per-lock child device linked to the installation."""
    return DeviceInfo(
        identifiers={
            (DOMAIN, f"v4_securitas_direct.{installation.number}_lock_{device_id}")
        },
        name=name,
        manufacturer="Verisure",
        model=lock_config.family if lock_config and lock_config.family else None,
        serial_number=(
            lock_config.serial_number
            if lock_config and lock_config.serial_number
            else None
        ),
        **_installation_link(installation, hass, config_entry_id),
    )


class VerisureEntity(Entity):
    """Base class for Verisure OWA entities."""

    _attr_has_entity_name = False

    def __init__(
        self,
        installation: Installation,
        client: VerisureHub,
    ) -> None:
        """Initialize common entity attributes."""
        self._installation = installation
        self._client = client
        self._attr_device_info = securitas_device_info(installation)
        self._state: str | None = None
        self._last_state: str | None = None

    @property
    def installation(self) -> Installation:
        """Return the installation."""
        return self._installation

    @property
    def client(self) -> VerisureHub:
        """Return the client hub."""
        return self._client

    def _force_state(self, state: str | None) -> None:
        """Force entity state and schedule HA update."""
        self._last_state = self._state
        self._state = state
        if self.hass is not None:
            self.async_write_ha_state()
