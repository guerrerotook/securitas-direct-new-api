"""Read-only mode: the GraphQL operations a read-only client may send.

A client built with ``read_only=True`` sends only the operations in
``READ_ONLY_ALLOWED_OPERATIONS`` and refuses every other one before it reaches
the transport. It is an allowlist on purpose: an operation added later is
blocked in read-only mode until someone decides it only reads.

``READ_ONLY_BLOCKED_OPERATIONS`` is not consulted by the guard. It records the
operations that were looked at and deliberately left out, so the test that
requires every operation to be classified can tell "decided" from "new".
"""

from __future__ import annotations

from typing import Any

from .exceptions import ReadOnlyModeError

READ_ONLY_ALLOWED_OPERATIONS: frozenset[str] = frozenset(
    {
        # Authentication and session.
        "mkLoginToken",
        "RefreshLogin",
        "mkSendOTP",
        "mkValidateDevice",
        "Logout",
        # Installation and service catalog.
        "mkInstallationList",
        "Srv",
        # Alarm state. CheckAlarm asks the panel to report its current state;
        # it changes nothing.
        "Status",
        "CheckAlarm",
        "CheckAlarmStatus",
        "xSGetExceptions",
        # Activity timeline.
        "ActV2Timeline",
        # Devices, cameras (stored images only) and smart-lock state.
        "xSDeviceList",
        "mkGetThumbnail",
        "mkGetPhotoImages",
        "xSGetLockCurrentMode",
        "xSGetSmartlockConfig",
        "xSGetDanalockConfig",
        "xSGetDanalockConfigStatus",
        # Comfort sensors.
        "Sentinel",
        "AirQuality",
    }
)

READ_ONLY_BLOCKED_OPERATIONS: frozenset[str] = frozenset(
    {
        # Arm and disarm, with the polls that follow them.
        "xSArmPanel",
        "ArmStatus",
        "xSDisarmPanel",
        "DisarmStatus",
        # Smart-lock lock/unlock, with its poll.
        "xSChangeSmartlockMode",
        "xSChangeSmartlockModeStatus",
        # Asks the cameras to take new pictures, with its poll.
        "RequestImages",
        "RequestImagesStatus",
    }
)


def check_read_only(operation: str, content: dict[str, Any]) -> None:
    """Raise ReadOnlyModeError unless the request only reads.

    Checks both the caller's operation label and the operationName in the
    body, since the body is what the server executes.
    """
    for name in (operation, content.get("operationName", operation)):
        if name not in READ_ONLY_ALLOWED_OPERATIONS:
            raise ReadOnlyModeError(str(name))
