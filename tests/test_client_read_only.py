"""Tests for the client's read-only mode — the API-level guard.

One client serves every installation of an account, so read-only mode is
kept per installation. For an installation marked read-only, the client
refuses, before anything reaches the transport, every GraphQL operation that
is not on the read-only allowlist. These tests pin that guarantee: arm/disarm
never leave the client, reads still do, other installations are unaffected,
and every operation the client knows is classified one way or the other so a
new one cannot slip past the guard unnoticed.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.securitas.verisure_owa_api.client import VerisureOwaClient
from custom_components.securitas.verisure_owa_api.exceptions import (
    ReadOnlyModeError,
    VerisureOwaError,
)
from custom_components.securitas.verisure_owa_api.http_transport import (
    HttpTransport,
)
from custom_components.securitas.verisure_owa_api.read_only import (
    READ_ONLY_ALLOWED_OPERATIONS,
    READ_ONLY_BLOCKED_OPERATIONS,
)
from tests.test_client_alarm import (
    _make_installation,
    _pre_auth,
    arm_submit_response,
    disarm_submit_response,
    general_status_response,
)

CLIENT_PACKAGE = Path("custom_components/securitas/verisure_owa_api")


def _make_client(transport) -> VerisureOwaClient:
    c = VerisureOwaClient(
        transport=transport,
        country="ES",
        language="es",
        username="test@example.com",
        password="test-password",
        device_id="test-device-id",
        uuid="test-uuid",
        id_device_indigitall="test-indigitall",
        poll_delay=0.0,
        poll_timeout=2.0,
    )
    _pre_auth(c)
    return c


# The config entries that ask for read-only mode (set_read_only's owner).
ENTRY_A = "entry-a"
ENTRY_B = "entry-b"


def _body(operation: str) -> dict:
    return {"operationName": operation, "variables": {}, "query": ""}


@pytest.fixture
def read_only_client(transport):
    """An authenticated client with installation 123456 marked read-only."""
    c = _make_client(transport)
    c.set_read_only(_make_installation().number, True, owner=ENTRY_A)
    return c


@pytest.fixture
def transport():
    """A mocked transport whose execute() records every request sent."""
    mock = MagicMock(spec=HttpTransport)
    mock.execute = AsyncMock()
    return mock


class TestReadOnlyGuard:
    async def test_arm_is_refused_before_reaching_the_transport(
        self, read_only_client, transport
    ):
        transport.execute.return_value = arm_submit_response()

        with pytest.raises(ReadOnlyModeError):
            await read_only_client.arm(_make_installation(), "ARM1")

        transport.execute.assert_not_called()

    async def test_disarm_is_refused_before_reaching_the_transport(
        self, read_only_client, transport
    ):
        transport.execute.return_value = disarm_submit_response()

        with pytest.raises(ReadOnlyModeError):
            await read_only_client.disarm(_make_installation(), "DARM1")

        transport.execute.assert_not_called()

    async def test_reading_the_status_still_works(self, read_only_client, transport):
        transport.execute.return_value = general_status_response(status="ARMED")

        result = await read_only_client.get_general_status(_make_installation())

        assert result.status == "ARMED"
        transport.execute.assert_called_once()

    async def test_the_operation_name_in_the_body_is_checked_too(
        self, read_only_client, transport
    ):
        """A body naming a write operation is refused even under a read label."""
        with pytest.raises(ReadOnlyModeError):
            await read_only_client._send(
                _body("xSDisarmPanel"), "Status", installation=_make_installation()
            )

        transport.execute.assert_not_called()

    async def test_an_unknown_operation_is_refused(self, read_only_client, transport):
        """Allowlist, not denylist: an operation nobody classified is blocked."""
        with pytest.raises(ReadOnlyModeError):
            await read_only_client._send(
                _body("xSSomethingNew"),
                "xSSomethingNew",
                installation=_make_installation(),
            )

        transport.execute.assert_not_called()

    async def test_a_write_naming_no_installation_is_refused(
        self, read_only_client, transport
    ):
        """Fail closed: a write that does not say which installation it is for
        could be for the read-only one."""
        with pytest.raises(ReadOnlyModeError):
            await read_only_client._send(_body("xSArmPanel"), "xSArmPanel")

        transport.execute.assert_not_called()

    async def test_signing_in_still_works(self, read_only_client, transport):
        transport.execute.return_value = {}

        await read_only_client._send(_body("RefreshLogin"), "RefreshLogin")

        transport.execute.assert_called_once()

    async def test_another_installation_of_the_account_can_still_arm(
        self, read_only_client, transport
    ):
        transport.execute.return_value = arm_submit_response()

        await read_only_client._send(
            _body("xSArmPanel"),
            "xSArmPanel",
            installation=_make_installation(number="999999"),
        )

        transport.execute.assert_called_once()

    async def test_turning_read_only_off_lets_writes_through_again(
        self, read_only_client, transport
    ):
        installation = _make_installation()
        read_only_client.set_read_only(installation.number, False, owner=ENTRY_A)
        transport.execute.return_value = arm_submit_response()

        await read_only_client._send(
            _body("xSArmPanel"), "xSArmPanel", installation=installation
        )

        transport.execute.assert_called_once()

    @pytest.mark.parametrize(
        "operation",
        [
            "ArmStatus",
            "DisarmStatus",
            "xSChangeSmartlockModeStatus",
            "RequestImagesStatus",
        ],
    )
    async def test_the_poll_for_a_command_already_sent_still_works(
        self, read_only_client, transport, operation
    ):
        """A poll only reads the result of a command sent before read-only.

        Refusing it would report a failed arm for an alarm that may still arm.
        """
        transport.execute.return_value = {}

        await read_only_client._send(
            _body(operation), operation, installation=_make_installation()
        )

        transport.execute.assert_called_once()


class TestReadOnlyHolders:
    """Read-only lasts while any config entry for the installation asks for it."""

    @pytest.fixture
    def client(self, transport):
        return _make_client(transport)

    async def _arm(self, client: VerisureOwaClient) -> None:
        await client._send(
            _body("xSArmPanel"), "xSArmPanel", installation=_make_installation()
        )

    async def test_a_second_entry_asking_for_read_write_does_not_lift_it(
        self, client, transport
    ):
        number = _make_installation().number
        client.set_read_only(number, True, owner=ENTRY_A)
        client.set_read_only(number, False, owner=ENTRY_B)

        assert client.read_only_installations == frozenset({number})
        with pytest.raises(ReadOnlyModeError):
            await self._arm(client)
        transport.execute.assert_not_called()

    async def test_it_lasts_until_the_last_entry_asking_lets_go(
        self, client, transport
    ):
        number = _make_installation().number
        client.set_read_only(number, True, owner=ENTRY_A)
        client.set_read_only(number, True, owner=ENTRY_B)

        client.set_read_only(number, False, owner=ENTRY_A)
        with pytest.raises(ReadOnlyModeError):
            await self._arm(client)

        client.set_read_only(number, False, owner=ENTRY_B)
        transport.execute.return_value = arm_submit_response()
        await self._arm(client)
        transport.execute.assert_called_once()

    async def test_releasing_an_entry_drops_its_hold_on_every_installation(
        self, client
    ):
        client.set_read_only("111", True, owner=ENTRY_A)
        client.set_read_only("222", True, owner=ENTRY_A)
        client.set_read_only("222", True, owner=ENTRY_B)

        client.release_read_only(ENTRY_A)

        assert client.read_only_installations == frozenset({"222"})

    async def test_stopping_on_an_installation_nobody_holds_changes_nothing(
        self, client
    ):
        client.set_read_only("111", True, owner=ENTRY_A)

        client.set_read_only("222", False, owner=ENTRY_A)

        assert client.read_only_installations == frozenset({"111"})

    async def test_releasing_an_entry_that_holds_nothing_changes_nothing(self, client):
        client.set_read_only("111", True, owner=ENTRY_A)

        client.release_read_only(ENTRY_B)

        assert client.read_only_installations == frozenset({"111"})

    def test_read_only_error_is_a_verisure_error(self):
        """Callers that already handle VerisureOwaError keep working."""
        assert issubclass(ReadOnlyModeError, VerisureOwaError)


class TestDefaultIsReadWrite:
    async def test_a_new_client_has_no_read_only_installation(self, transport):
        assert _make_client(transport).read_only_installations == frozenset()

    async def test_a_new_client_can_arm(self, transport):
        c = _make_client(transport)
        transport.execute.return_value = arm_submit_response()

        await c._send(_body("xSArmPanel"), "xSArmPanel")

        transport.execute.assert_called_once()


def _operations_in_client_source() -> set[str]:
    """Every GraphQL operation name the client package can send."""
    patterns = (
        r'"operationName":\s*"([A-Za-z0-9_]+)"',
        r'(?:submit_op|status_op)="([A-Za-z0-9_]+)"',
        r"^\s*(?:query|mutation)\s+([A-Za-z0-9_]+)\s*[({]",
    )
    found: set[str] = set()
    for path in CLIENT_PACKAGE.rglob("*.py"):
        if "examples" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in patterns:
            found.update(re.findall(pattern, text, flags=re.MULTILINE))
    return found


class TestClassification:
    def test_the_scan_finds_the_operations_we_know_about(self):
        """Guard the guard: if the scan breaks, the next test proves nothing."""
        found = _operations_in_client_source()

        assert {"xSArmPanel", "xSDisarmPanel", "Status", "RefreshLogin"} <= found

    def test_every_client_operation_is_classified(self):
        """A new operation must be put in the allowed or the blocked set.

        Fails after an upstream change adds an operation: decide whether it
        only reads (allowed) or acts on the installation (blocked).
        """
        classified = READ_ONLY_ALLOWED_OPERATIONS | READ_ONLY_BLOCKED_OPERATIONS

        unclassified = _operations_in_client_source() - classified

        assert not unclassified, f"Classify for read-only mode: {sorted(unclassified)}"

    def test_no_operation_is_both_allowed_and_blocked(self):
        assert not READ_ONLY_ALLOWED_OPERATIONS & READ_ONLY_BLOCKED_OPERATIONS

    @pytest.mark.parametrize(
        "operation",
        [
            "xSArmPanel",
            "xSDisarmPanel",
            "xSChangeSmartlockMode",
            "RequestImages",
        ],
    )
    def test_operations_that_act_on_the_installation_are_blocked(self, operation):
        assert operation in READ_ONLY_BLOCKED_OPERATIONS
