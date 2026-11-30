"""One import path for the HA test helpers, on old and new HA."""

from typing import Any

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )

try:
    from homeassistant.helpers.typing import Undefined
except ImportError:  # HA before 2026.12
    from homeassistant.helpers.typing import UNDEFINED as Undefined

__all__ = [
    "MockConfigEntry",
    "Undefined",
    "async_fire_time_changed",
    "device_info_fields",
]


def device_info_fields(info: Any) -> dict[str, Any]:
    """Return the fields a DeviceInfo sets, without HA's deprecated dict access.

    DeviceInfo is a dict on older cores and a dataclass from HA 2026.11.
    """
    as_dict = getattr(info, "as_dict", None)
    return as_dict() if as_dict is not None else dict(info)
