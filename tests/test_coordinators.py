"""Tests for DataUpdateCoordinators — alarm, sentinel, lock, camera."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.securitas.api_queue import ApiQueue
from custom_components.securitas.const import DOMAIN, PROJECT_URL
from custom_components.securitas.coordinators import (
    _ACTIVITY_SEEN_IDS_LIMIT,
    _MAX_FULL_IMAGE_ATTEMPTS,
    _MAX_FULL_IMAGE_PHOTOS_TRACKED,
    ActivityCoordinator,
    ActivityData,
    AlarmCoordinator,
    AlarmStatusData,
    CameraCoordinator,
    CameraData,
    InstallationOperation,
    LockCoordinator,
    LockData,
    SentinelCoordinator,
    SentinelData,
    _handle_session_expired,
)
from custom_components.securitas.verisure_owa_api.client import (
    VerisureOwaClient,
)
from custom_components.securitas.verisure_owa_api.exceptions import (
    AuthenticationError,
    SessionExpiredError,
    VerisureOwaError,
    WAFBlockedError,
)
from custom_components.securitas.verisure_owa_api.http_transport import HttpTransport
from custom_components.securitas.verisure_owa_api.models import (
    ActivityCategory,
    ActivityEvent,
    AirQuality,
    CameraDevice,
    Installation,
    Sentinel,
    Service,
    SmartLockMode,
    SStatus,
    ThumbnailResponse,
)

from .conftest import (
    LOGIN_SERVER_FAULTS,
    LOGIN_WRONG_PASSWORD,
    login_error_reply,
    make_installation,
)

# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_hass() -> MagicMock:
    """Create a minimal mock HomeAssistant instance.

    Its Repairs registry is a mock: every alarm poll with a proto code keeps
    the unrecognised-state issue in step, and the real registry needs a
    running Home Assistant (tests of the issue itself use the ``hass``
    fixture)."""
    hass = MagicMock(spec=HomeAssistant)
    hass.data = {ir.DATA_REGISTRY: MagicMock()}

    def _close_coro(coro: Coroutine[Any, Any, Any]) -> None:
        coro.close()

    hass.async_create_task.side_effect = _close_coro
    return hass


def _make_client() -> AsyncMock:
    """Create a mock VerisureOwaClient with async methods.

    Defaults to a password-bearing account so the relogin path is exercised;
    refresh-token-only tests override ``client.password = ""``.
    """
    client = AsyncMock(spec=VerisureOwaClient)
    client.protom_response = ""
    client.password = "test-password"
    client.password_kept = False
    return client


def _make_queue() -> AsyncMock:
    """Create a mock ApiQueue whose submit awaits the async function."""
    queue = AsyncMock(spec=ApiQueue)

    async def _submit(fn, *a, **kw):
        return await fn(*a)

    queue.submit = AsyncMock(side_effect=_submit)
    return queue


def _make_installation() -> Installation:
    return make_installation()


# ── InstallationOperation ────────────────────────────────────────────────────


class TestInstallationOperation:
    """Tests for InstallationOperation, the one command an installation runs."""

    def test_starts_idle(self):
        operation = InstallationOperation()

        assert operation.running is False
        assert operation.kind is None
        assert operation.panels == frozenset()
        assert operation.mode is None

    def test_begin_records_the_operation(self):
        operation = InstallationOperation()
        main, interior = object(), object()

        operation.begin("arm", (p for p in [main, interior, main]), "armed_away")

        assert operation.running is True
        assert operation.kind == "arm"
        assert operation.panels == frozenset({main, interior})
        assert operation.mode == "armed_away"

    def test_begin_without_a_mode_records_none(self):
        operation = InstallationOperation()
        panel = object()

        operation.begin("partial_disarm", [panel])

        assert operation.kind == "partial_disarm"
        assert operation.panels == frozenset({panel})
        assert operation.mode is None

    def test_end_clears_the_operation(self):
        operation = InstallationOperation()
        operation.begin("arm", [object()], "armed_home")

        operation.end()

        assert operation.running is False
        assert operation.kind is None
        assert operation.panels == frozenset()
        assert operation.mode is None

    def test_begin_while_running_is_refused_and_keeps_the_running_one(self):
        operation = InstallationOperation()
        panel = object()
        operation.begin("arm", [panel], "armed_away")

        with pytest.raises(AssertionError, match="operation already running"):
            operation.begin("disarm", [object()])

        assert operation.kind == "arm"
        assert operation.panels == frozenset({panel})
        assert operation.mode == "armed_away"

    def test_begin_after_end_starts_a_new_operation(self):
        operation = InstallationOperation()
        operation.begin("arm", [object()], "armed_away")
        operation.end()
        panel = object()

        operation.begin("disarm", [panel])

        assert operation.running is True
        assert operation.kind == "disarm"
        assert operation.panels == frozenset({panel})
        assert operation.mode is None

    @pytest.mark.asyncio
    async def test_wait_idle_returns_at_once_when_idle(self):
        await asyncio.wait_for(InstallationOperation().wait_idle(), timeout=1)

    @pytest.mark.asyncio
    async def test_end_wakes_every_waiter(self):
        operation = InstallationOperation()
        operation.begin("arm", [object()], "armed_away")
        waiters = [asyncio.create_task(operation.wait_idle()) for _ in range(3)]
        await asyncio.sleep(0)
        assert not any(w.done() for w in waiters)

        operation.end()

        await asyncio.wait_for(asyncio.gather(*waiters), timeout=1)

    def test_each_alarm_coordinator_has_its_own(self):
        """Two installations never wait for each other's commands."""
        first, second = (
            AlarmCoordinator(
                _make_hass(),
                _make_client(),
                _make_queue(),
                _make_installation(),
                update_interval=timedelta(seconds=30),
            )
            for _ in range(2)
        )
        first.operation.begin("arm", [object()], "armed_away")

        assert isinstance(first.operation, InstallationOperation)
        assert second.operation.running is False


# ── AlarmCoordinator ─────────────────────────────────────────────────────────


class TestAlarmCoordinator:
    """Tests for AlarmCoordinator."""

    def _make_coordinator(
        self,
        hass: MagicMock,
        client: AsyncMock,
        queue: AsyncMock,
        installation: Installation,
    ) -> AlarmCoordinator:
        return AlarmCoordinator(
            hass,
            client,
            queue,
            installation,
            update_interval=timedelta(seconds=30),
        )

    @pytest.mark.asyncio
    async def test_successful_update(self):
        """Successful update returns AlarmStatusData with status and protom_response."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        status = SStatus(status="0", timestamp_update="2024-01-01", wifi_connected=True)
        client.get_general_status.return_value = status
        client.protom_response = "D"

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert isinstance(result, AlarmStatusData)
        assert result.status is status
        assert result.protom_response == "D"
        queue.submit.assert_called_once()

    @pytest.mark.asyncio
    async def test_poll_records_confirmed_proto_code(self):
        """A poll carrying a proto letter becomes the installation's
        confirmed state; one that doesn't leaves it alone."""
        client = _make_client()
        coord = self._make_coordinator(
            _make_hass(), client, _make_queue(), _make_installation()
        )
        assert coord.confirmed_proto_code is None

        client.get_general_status.return_value = SStatus(status="T")
        await coord._async_update_data()
        assert coord.confirmed_proto_code == "T"

        client.get_general_status.return_value = SStatus(status="0")
        await coord._async_update_data()
        assert coord.confirmed_proto_code == "T"

    @pytest.mark.asyncio
    async def test_poll_during_operation_leaves_confirmed_proto_code(self):
        """A poll landing while a panel command runs may predate the command's
        result, so it doesn't overwrite the confirmed state; the next poll
        after the command does."""
        client = _make_client()
        coord = self._make_coordinator(
            _make_hass(), client, _make_queue(), _make_installation()
        )
        panel = object()
        coord.record_confirmed_proto_code("T")

        coord.operation.begin("arm", [panel])
        client.get_general_status.return_value = SStatus(status="D")
        await coord._async_update_data()
        assert coord.confirmed_proto_code == "T"

        coord.operation.end()
        await coord._async_update_data()
        assert coord.confirmed_proto_code == "D"

    @pytest.mark.asyncio
    async def test_timed_out_result_stays_provisional_until_confirmed(self):
        """A code marked provisional (a command accepted but not confirmed)
        stays so until a real command result or a poll allowed to record
        replaces it."""
        client = _make_client()
        coord = self._make_coordinator(
            _make_hass(), client, _make_queue(), _make_installation()
        )
        coord.record_confirmed_proto_code("D")
        assert coord.confirmed_is_provisional is False
        coord.mark_confirmed_provisional({"D"})
        assert coord.confirmed_is_provisional is True
        coord.record_confirmed_proto_code("T")
        assert coord.confirmed_is_provisional is False

        coord.mark_confirmed_provisional({"D"})
        panel = object()
        coord.operation.begin("arm", [panel])
        client.get_general_status.return_value = SStatus(status="D")
        await coord._async_update_data()
        assert coord.confirmed_is_provisional is True  # poll held back
        coord.operation.end()
        client.get_general_status.return_value = SStatus(status="0")
        await coord._async_update_data()
        assert coord.confirmed_is_provisional is True  # not a proto code
        client.get_general_status.return_value = SStatus(status="D")
        await coord._async_update_data()
        assert coord.confirmed_is_provisional is False
        assert coord.confirmed_proto_code == "D"

    @pytest.mark.asyncio
    async def test_possible_codes_keep_every_unconfirmed_state_until_a_poll(self):
        """While the recorded code is provisional, the installation may be in
        the last confirmed state or any unconfirmed command's; a poll makes
        the polled code the only one again."""
        client = _make_client()
        coord = self._make_coordinator(
            _make_hass(), client, _make_queue(), _make_installation()
        )
        assert coord.possible_proto_codes == {None}
        coord.record_confirmed_proto_code("E")
        assert coord.possible_proto_codes == {"E"}

        for optimistic in ("A", "E"):  # an arm, then a disarm, both timed out
            earlier = coord.possible_proto_codes
            coord.record_confirmed_proto_code(optimistic)
            coord.mark_confirmed_provisional(earlier)
        assert coord.confirmed_proto_code == "E"
        assert coord.possible_proto_codes == {"E", "A"}

        client.get_general_status.return_value = SStatus(status="T")
        await coord._async_update_data()
        assert coord.confirmed_is_provisional is False
        assert coord.possible_proto_codes == {"T"}

    @staticmethod
    def _unknown_state_issue(hass: HomeAssistant) -> ir.IssueEntry | None:
        return ir.async_get(hass).async_get_issue(DOMAIN, "unknown_alarm_state_123456")

    @pytest.mark.asyncio
    async def test_polled_unrecognised_code_raises_repairs_issue_until_known(
        self, hass: HomeAssistant
    ):
        """A poll reporting a code this integration doesn't model raises a
        Repairs issue naming the code and installation; the next poll with a
        known code removes it."""
        client = _make_client()
        coord = self._make_coordinator(
            hass, client, _make_queue(), _make_installation()
        )

        client.get_general_status.return_value = SStatus(status="N")
        await coord._async_update_data()

        issue = self._unknown_state_issue(hass)
        assert issue is not None
        assert issue.translation_key == "unknown_alarm_state"
        assert issue.translation_placeholders == {
            "code": "N",
            "installation": "Home",
            "url": f"{PROJECT_URL}/issues",
        }
        assert issue.severity == ir.IssueSeverity.WARNING
        assert issue.is_fixable is False
        assert issue.is_persistent is False

        client.get_general_status.return_value = SStatus(status="D")
        await coord._async_update_data()
        assert self._unknown_state_issue(hass) is None

    @pytest.mark.asyncio
    async def test_poll_during_operation_still_moves_the_repairs_issue(
        self, hass: HomeAssistant
    ):
        """A poll held back from the confirmed state while a command runs still
        decides the issue: it follows the latest code seen."""
        client = _make_client()
        coord = self._make_coordinator(
            hass, client, _make_queue(), _make_installation()
        )
        coord.operation.begin("arm", [object()], "armed_away")

        client.get_general_status.return_value = SStatus(status="N")
        await coord._async_update_data()
        assert coord.confirmed_proto_code is None
        assert self._unknown_state_issue(hass) is not None

        client.get_general_status.return_value = SStatus(status="T")
        await coord._async_update_data()
        assert self._unknown_state_issue(hass) is None

    @pytest.mark.asyncio
    async def test_recorded_unrecognised_code_raises_repairs_issue_until_known(
        self, hass: HomeAssistant
    ):
        """A command answer or the status check before an arm recording an
        unmodelled code raises the issue; recording a known code clears it."""
        coord = self._make_coordinator(
            hass, _make_client(), _make_queue(), _make_installation()
        )

        coord.record_confirmed_proto_code("N")
        issue = self._unknown_state_issue(hass)
        assert issue is not None
        assert (issue.translation_placeholders or {})["code"] == "N"

        coord.record_confirmed_proto_code("Z")
        issue = self._unknown_state_issue(hass)
        assert issue is not None
        assert (issue.translation_placeholders or {})["code"] == "Z"

        coord.record_confirmed_proto_code("T")
        assert self._unknown_state_issue(hass) is None

    @pytest.mark.asyncio
    async def test_a_coordinator_clears_an_issue_another_one_raised(
        self, hass: HomeAssistant
    ):
        """Another coordinator for the installation can leave the issue behind
        (a second entry's, or one that never shut down, e.g. after a crash);
        this one's first known code still clears it."""
        client = _make_client()
        installation = _make_installation()
        old = self._make_coordinator(hass, client, _make_queue(), installation)
        old.record_confirmed_proto_code("N")
        assert self._unknown_state_issue(hass) is not None

        new = self._make_coordinator(hass, client, _make_queue(), installation)
        client.get_general_status.return_value = SStatus(status="D")
        await new._async_update_data()

        assert self._unknown_state_issue(hass) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first", "kept"), [("without_panels", True), ("with_panels", False)]
    )
    async def test_shutdown_keeps_the_issue_while_another_entry_runs_the_panels(
        self, hass: HomeAssistant, first: str, kept: bool
    ):
        """An installation added twice has an alarm coordinator per entry but
        one issue, and only the entry running the alarm panels keeps polling
        (the other's coordinator has no entities listening). Unloading the
        other entry (its data is gone from hass.data by the time its
        coordinators shut down) leaves the issue to it; unloading the entry
        running the panels takes the issue away, as does unloading the last.
        Another installation's panels do not keep it."""
        client = _make_client()
        installation = _make_installation()
        with_panels = self._make_coordinator(hass, client, _make_queue(), installation)
        without_panels = self._make_coordinator(
            hass, client, _make_queue(), installation
        )
        elsewhere = self._make_coordinator(
            hass, client, _make_queue(), make_installation(number="654321")
        )
        hass.data[DOMAIN] = {
            "with_panels": {
                "alarm_coordinator": with_panels,
                "combined_alarm_panels": {"123456": MagicMock(coordinator=with_panels)},
            },
            "without_panels": {"alarm_coordinator": without_panels},
            "elsewhere": {
                "alarm_coordinator": elsewhere,
                "combined_alarm_panels": {"654321": MagicMock(coordinator=elsewhere)},
            },
            "sessions": {},
        }
        coordinators = {"with_panels": with_panels, "without_panels": without_panels}
        with_panels.record_confirmed_proto_code("N")
        assert self._unknown_state_issue(hass) is not None

        hass.data[DOMAIN].pop(first)
        await coordinators.pop(first).async_shutdown()
        assert (self._unknown_state_issue(hass) is not None) is kept

        ((last_id, last),) = coordinators.items()
        last.record_confirmed_proto_code("N")
        hass.data[DOMAIN].pop(last_id)
        await last.async_shutdown()
        assert self._unknown_state_issue(hass) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", ["X", "E", "D"])
    async def test_recognised_code_raises_no_repairs_issue(
        self, hass: HomeAssistant, code: str
    ):
        """A code the integration models is not this issue, even one no
        button on the Main panel is mapped to (that stays a log warning)."""
        client = _make_client()
        coord = self._make_coordinator(
            hass, client, _make_queue(), _make_installation()
        )

        client.get_general_status.return_value = SStatus(status=code)
        await coord._async_update_data()
        coord.record_confirmed_proto_code(code)

        assert self._unknown_state_issue(hass) is None

    @pytest.mark.asyncio
    async def test_status_without_a_proto_code_leaves_the_repairs_issue(
        self, hass: HomeAssistant
    ):
        """A status that is not a proto code says nothing about the state, so
        it neither raises nor clears the issue."""
        client = _make_client()
        coord = self._make_coordinator(
            hass, client, _make_queue(), _make_installation()
        )

        client.get_general_status.return_value = SStatus(status="0")
        await coord._async_update_data()
        assert self._unknown_state_issue(hass) is None

        coord.record_confirmed_proto_code("N")
        await coord._async_update_data()
        assert self._unknown_state_issue(hass) is not None

    @pytest.mark.asyncio
    async def test_waf_blocked_raises_update_failed(self):
        """WAFBlockedError raises UpdateFailed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_general_status.side_effect = WAFBlockedError("blocked")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fault", [*LOGIN_SERVER_FAULTS, "wrong-password"])
    async def test_sign_in_server_fault_is_retried_not_reauth(self, fault):
        """The client's sign-in, answered with a server fault, fails the poll
        as a passing fault; a wrong password still asks to sign in again."""
        reply = login_error_reply(
            LOGIN_WRONG_PASSWORD
            if fault == "wrong-password"
            else LOGIN_SERVER_FAULTS[fault]
        )
        transport = AsyncMock(spec=HttpTransport)
        transport.execute.return_value = reply
        signing_in = VerisureOwaClient(
            transport=transport,
            country="ES",
            language="es",
            username="test@example.com",
            password="secret",
            device_id="dev",
            uuid="uuid",
            id_device_indigitall="",
        )
        with pytest.raises(VerisureOwaError) as caught:
            await signing_in.login()
        client = _make_client()
        client.get_general_status.side_effect = caught.value

        coord = self._make_coordinator(
            _make_hass(), client, _make_queue(), _make_installation()
        )
        expected = ConfigEntryAuthFailed if fault == "wrong-password" else UpdateFailed
        with pytest.raises(expected):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_session_expired_genuine_login_failure_raises_auth_failed(self):
        """A genuine auth failure on relogin raises ConfigEntryAuthFailed (reauth)."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_general_status.side_effect = SessionExpiredError("expired")
        client.login.side_effect = AuthenticationError("credentials rejected")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()
        client.login.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_session_expired_rejected_password_is_dropped(self):
        """The password the relogin used is dropped once Verisure rejects it,
        so the next poll does not spend another sign-in on it."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        rejection = AuthenticationError("credentials rejected")
        client.get_general_status.side_effect = SessionExpiredError("expired")
        client.login.side_effect = rejection

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()
        client.forget_rejected_password.assert_called_once_with(
            rejection, "test-password", kept=False
        )

    @pytest.mark.asyncio
    async def test_session_expired_rejection_names_the_password_sent(self):
        """The rejection is of the password the relogin sent, not one put in
        place while it waited for Verisure's answer."""
        hass = _make_hass()
        client = _make_client()
        client.password = "old-password"
        client.password_kept = True
        rejection = AuthenticationError("credentials rejected")

        async def rejected_after_swap():
            client.password = "new-password"
            client.password_kept = False
            raise rejection

        client.get_general_status.side_effect = SessionExpiredError("expired")
        client.login.side_effect = rejected_after_swap

        coord = self._make_coordinator(
            hass, client, _make_queue(), _make_installation()
        )
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()
        client.forget_rejected_password.assert_called_once_with(
            rejection, "old-password", kept=True
        )

    @pytest.mark.asyncio
    async def test_concurrent_session_expired_relogins_spend_one_sign_in(self):
        """Coordinators sharing the client relogin one at a time, so a
        password Verisure rejects is sent once, not once per coordinator."""
        client = _make_client()
        client.renewal_lock = asyncio.Lock()

        async def rejected():
            await asyncio.sleep(0)
            raise AuthenticationError("credentials rejected")

        client.login.side_effect = rejected
        client.forget_rejected_password = MagicMock(
            side_effect=lambda *_args, **_kwargs: setattr(client, "password", "")
        )

        results = await asyncio.gather(
            _handle_session_expired(client, SessionExpiredError("expired")),
            _handle_session_expired(client, SessionExpiredError("expired")),
            return_exceptions=True,
        )

        client.login.assert_awaited_once()
        assert sorted(type(r).__name__ for r in results) == [
            "ConfigEntryAuthFailed",
            "UpdateFailed",
        ]

    @pytest.mark.asyncio
    async def test_session_expired_transient_login_failure_raises_update_failed(self):
        """A transient server error on relogin raises UpdateFailed, NOT reauth,
        and records the failure on the client for visibility."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_general_status.side_effect = SessionExpiredError("expired")
        client.login.side_effect = VerisureOwaError(
            "server crash", http_status=500
        )  # any non-genuine (transient) error -> retry, not reauth

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()
        client.login.assert_awaited_once()
        client.record_auth_recovery_failure.assert_called_once()

    @pytest.mark.asyncio
    async def test_session_expired_retry_succeeds(self):
        """SessionExpiredError retries login; if login succeeds, retries the API call."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        status = SStatus(status="0")
        client.get_general_status.side_effect = [
            SessionExpiredError("expired"),
            status,
        ]
        client.login.return_value = None
        client.protom_response = "T"

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert result.status is status
        assert result.protom_response == "T"
        client.login.assert_awaited_once()
        assert queue.submit.call_count == 2

    @pytest.mark.asyncio
    async def test_generic_error_raises_update_failed(self):
        """Generic VerisureOwaError raises UpdateFailed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_general_status.side_effect = VerisureOwaError("some error")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_waf_block_on_retry_keeps_dedicated_message(self):
        """WAFBlockedError on the post-relogin retry preserves the
        'WAF blocked' diagnostic instead of the generic update-failed one."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_general_status.side_effect = [
            SessionExpiredError("expired"),
            WAFBlockedError("blocked on retry"),
        ]
        client.login.return_value = None

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed) as exc_info:
            await coord._async_update_data()

        assert "WAF blocked" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_2026_06_02_outage_signals_do_not_force_reauth(self):
        """Replay the production outage: a 403 'try again later' on the fetch,
        then a transient xSRefreshLogin JS-crash on relogin. Must be UpdateFailed
        (retry), never ConfigEntryAuthFailed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_general_status.side_effect = SessionExpiredError(
            "Invalid session. Please, try again later.", http_status=403
        )
        js_crash = VerisureOwaError(
            "Cannot read properties of undefined (reading 'it')"
        )
        js_crash.response_body = {
            "errors": [
                {"message": "Cannot read properties of undefined (reading 'it')"}
            ],
            "data": {"xSRefreshLogin": None},
        }
        client.login.side_effect = js_crash

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()
        client.record_auth_recovery_failure.assert_called_once()

    @pytest.mark.asyncio
    async def test_outage_then_recovery_succeeds(self):
        """After a transient relogin failure, the next poll recovers cleanly."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        status = SStatus(status="0")
        client.get_general_status.side_effect = [
            SessionExpiredError("expired"),  # poll 1: triggers recovery
            status,  # poll 1 retry after successful login
        ]
        client.login.return_value = None  # login succeeds this time

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert result.status is status
        client.login.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_session_expired_login_timeout_raises_update_failed(self):
        """A raw asyncio.TimeoutError from relogin is treated as transient
        (UpdateFailed + recorded), not an uncaught traceback or reauth."""

        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_general_status.side_effect = SessionExpiredError("expired")
        client.login.side_effect = TimeoutError()

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()
        client.record_auth_recovery_failure.assert_called_once()

    @pytest.mark.asyncio
    async def test_persistent_session_expired_without_password_does_not_reauth(self):
        """Repro of the 2026-07-21 reauth: a 403 'Invalid session, try again
        later' survives the client's own refresh+retry, and with no stored
        password login() can only raise 'no password available'. That must be
        treated as transient (retry), never turned into a reauth prompt."""
        hass = _make_hass()
        client = _make_client()
        client.password = ""  # refresh-token-only account (v5.1.0+)
        queue = _make_queue()
        installation = _make_installation()

        expired = SessionExpiredError(
            "Invalid session. Please, try again later.", http_status=403
        )
        client.get_general_status.side_effect = expired
        # A password-less relogin can only ever fail this way:
        client.login.side_effect = AuthenticationError(
            "Cannot login: no password available (refresh token rejected)."
        )

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed) as exc_info:
            await coord._async_update_data()
        client.login.assert_not_awaited()
        # The original server error is preserved for diagnostics and chaining,
        # not replaced by a fabricated one.
        client.record_auth_recovery_failure.assert_called_once_with(expired)
        assert exc_info.value.__cause__ is expired

    @pytest.mark.asyncio
    async def test_genuine_dead_token_on_fetch_triggers_reauth(self):
        """A genuinely dead refresh token (err 60067) surfaces as a genuine auth
        error straight out of the fetch (via _ensure_auth), not as a
        SessionExpiredError. It must prompt reauth, not be swallowed as a
        transient UpdateFailed."""
        hass = _make_hass()
        client = _make_client()
        client.password = ""
        queue = _make_queue()
        installation = _make_installation()

        dead = VerisureOwaError("Invalid Session")
        dead.response_body = {"errors": [{"data": {"err": "60067"}}]}
        client.get_general_status.side_effect = dead

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_authentication_error_on_fetch_triggers_reauth(self):
        """An AuthenticationError reaching the fetch (a dead refresh token the
        password-less client could not recover) prompts reauth rather than being
        wrapped as a transient UpdateFailed."""
        hass = _make_hass()
        client = _make_client()
        client.password = ""
        queue = _make_queue()
        installation = _make_installation()

        client.get_general_status.side_effect = AuthenticationError(
            "Cannot login: no password available (refresh token rejected)."
        )

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()


# ── SentinelCoordinator ──────────────────────────────────────────────────────


class TestSentinelCoordinator:
    """Tests for SentinelCoordinator."""

    def _make_coordinator(
        self,
        hass: MagicMock,
        client: AsyncMock,
        queue: AsyncMock,
        installation: Installation,
        service: Service | None = None,
        zone: str = "1",
    ) -> SentinelCoordinator:
        if service is None:
            service = Service(id=1, active=True)
        return SentinelCoordinator(
            hass,
            client,
            queue,
            installation,
            service=service,
            zone=zone,
        )

    @pytest.mark.asyncio
    async def test_successful_update_both(self):
        """Successful update with both sentinel and air quality data."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        sentinel = Sentinel(
            alias="Living Room", air_quality="good", humidity=50, temperature=22
        )
        air_quality = AirQuality(value=42, status_current=1)
        client.get_sentinel_data.return_value = sentinel
        client.get_air_quality_data.return_value = air_quality

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert isinstance(result, SentinelData)
        assert result.sentinel is sentinel
        assert result.air_quality is air_quality

    @pytest.mark.asyncio
    async def test_fetches_run_concurrently(self):
        """Sentinel and air-quality fetches dispatch concurrently, not serially."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        sentinel_obj = Sentinel(
            alias="Living Room", air_quality="good", humidity=50, temperature=22
        )
        air_quality_obj = AirQuality(value=42, status_current=1)
        air_quality_started = asyncio.Event()

        async def slow_sentinel(*_args, **_kwargs):
            # Sentinel can't return until air-quality has also started — only
            # possible if both are dispatched concurrently.
            await air_quality_started.wait()
            return sentinel_obj

        async def air_quality(*_args, **_kwargs):
            air_quality_started.set()
            return air_quality_obj

        client.get_sentinel_data.side_effect = slow_sentinel
        client.get_air_quality_data.side_effect = air_quality

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await asyncio.wait_for(coord._async_update_data(), timeout=1.0)

        assert result.sentinel is sentinel_obj
        assert result.air_quality is air_quality_obj

    @pytest.mark.asyncio
    async def test_air_quality_none_is_ok(self):
        """Air quality returning None still gives valid SentinelData."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        sentinel = Sentinel(
            alias="Living Room", air_quality="good", humidity=50, temperature=22
        )
        client.get_sentinel_data.return_value = sentinel
        client.get_air_quality_data.return_value = None

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert result.sentinel is sentinel
        assert result.air_quality is None

    @pytest.mark.asyncio
    async def test_session_expired_retries(self):
        """SessionExpiredError retries login then retries the data fetch."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        sentinel = Sentinel(
            alias="Living Room", air_quality="good", humidity=50, temperature=22
        )
        client.get_sentinel_data.side_effect = [
            SessionExpiredError("expired"),
            sentinel,
        ]
        client.get_air_quality_data.return_value = None
        client.login.return_value = None

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert result.sentinel is sentinel
        client.login.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_waf_blocked_raises_update_failed(self):
        """WAFBlockedError raises UpdateFailed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_sentinel_data.side_effect = WAFBlockedError("blocked")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_generic_error_raises_update_failed(self):
        """Generic VerisureOwaError raises UpdateFailed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_sentinel_data.side_effect = VerisureOwaError("error")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()


# ── LockCoordinator ──────────────────────────────────────────────────────────


class TestLockCoordinator:
    """Tests for LockCoordinator."""

    def _make_coordinator(
        self,
        hass: MagicMock,
        client: AsyncMock,
        queue: AsyncMock,
        installation: Installation,
    ) -> LockCoordinator:
        return LockCoordinator(
            hass,
            client,
            queue,
            installation,
            update_interval=timedelta(seconds=60),
        )

    @pytest.mark.asyncio
    async def test_successful_update(self):
        """Successful update returns LockData with modes list."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        modes = [
            SmartLockMode(lock_status="locked", device_id="lock1"),
            SmartLockMode(lock_status="unlocked", device_id="lock2"),
        ]
        client.get_lock_modes.return_value = modes

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert isinstance(result, LockData)
        assert result.modes == modes

    @pytest.mark.asyncio
    async def test_waf_blocked_raises_update_failed(self):
        """WAFBlockedError raises UpdateFailed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_lock_modes.side_effect = WAFBlockedError("blocked")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_session_expired_retries_login_then_auth_failed(self):
        """SessionExpiredError retries login; genuine auth failure raises ConfigEntryAuthFailed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_lock_modes.side_effect = SessionExpiredError("expired")
        client.login.side_effect = AuthenticationError("credentials rejected")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_generic_error_raises_update_failed(self):
        """Generic VerisureOwaError raises UpdateFailed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_lock_modes.side_effect = VerisureOwaError("error")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()


# ── CameraCoordinator ────────────────────────────────────────────────────────


class TestCameraCoordinator:
    """Tests for CameraCoordinator."""

    def _make_cameras(self, count: int = 2) -> list[CameraDevice]:
        return [
            CameraDevice(
                id=f"cam{i}",
                zone_id=f"zone{i}",
                device_type="QR",
                name=f"Camera {i}",
            )
            for i in range(count)
        ]

    def _make_coordinator(
        self,
        hass: MagicMock,
        client: AsyncMock,
        queue: AsyncMock,
        installation: Installation,
        cameras: list[CameraDevice] | None = None,
    ) -> CameraCoordinator:
        if cameras is None:
            cameras = self._make_cameras()
        return CameraCoordinator(
            hass,
            client,
            queue,
            installation,
            cameras=cameras,
        )

    def _make_full_image_coordinator(self) -> tuple[CameraCoordinator, AsyncMock]:
        client = _make_client()
        coord = self._make_coordinator(
            _make_hass(),
            client,
            _make_queue(),
            _make_installation(),
            self._make_cameras(1),
        )
        return coord, client

    @staticmethod
    def _make_photo(
        id_signal: str, timestamp: str = "2026-05-16 19:00:00"
    ) -> ThumbnailResponse:
        return ThumbnailResponse(
            id_signal=id_signal,
            signal_type="16",
            image="b64",
            timestamp=timestamp,
        )

    @staticmethod
    async def _poll(coord: CameraCoordinator) -> CameraData:
        coord.data = await coord._async_update_data()
        return coord.data

    @pytest.mark.asyncio
    async def test_successful_update(self):
        """Successful update returns CameraData with thumbnails."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        cameras = self._make_cameras(2)

        thumb0 = ThumbnailResponse(image="base64data0")
        thumb1 = ThumbnailResponse(image="base64data1")
        client.get_thumbnail.side_effect = [thumb0, thumb1]

        coord = self._make_coordinator(hass, client, queue, installation, cameras)
        result = await coord._async_update_data()

        assert isinstance(result, CameraData)
        assert result.thumbnails["zone0"] is thumb0
        assert result.thumbnails["zone1"] is thumb1
        assert result.full_images == {}

    @pytest.mark.asyncio
    async def test_single_camera_failure_doesnt_fail_update(self):
        """Single camera failure doesn't fail the whole update."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        cameras = self._make_cameras(2)

        thumb1 = ThumbnailResponse(image="base64data1")
        client.get_thumbnail.side_effect = [
            VerisureOwaError("camera error"),
            thumb1,
        ]

        coord = self._make_coordinator(hass, client, queue, installation, cameras)
        result = await coord._async_update_data()

        # First camera failed, second succeeded
        assert "zone0" not in result.thumbnails
        assert result.thumbnails["zone1"] is thumb1

    @pytest.mark.asyncio
    async def test_previous_thumbnail_preserved_on_failure(self):
        """Previous thumbnail is preserved when a camera fails on refresh."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        cameras = self._make_cameras(2)

        thumb0 = ThumbnailResponse(image="base64data0")
        thumb1 = ThumbnailResponse(image="base64data1")
        client.get_thumbnail.side_effect = [thumb0, thumb1]

        coord = self._make_coordinator(hass, client, queue, installation, cameras)
        # First fetch — both succeed
        result1 = await coord._async_update_data()
        assert result1.thumbnails["zone0"] is thumb0

        # Store result as current data (simulating what HA does)
        coord.data = result1

        # Second fetch — first camera fails, second succeeds
        thumb1_new = ThumbnailResponse(image="base64data1_new")
        client.get_thumbnail.side_effect = [
            VerisureOwaError("camera error"),
            thumb1_new,
        ]

        result2 = await coord._async_update_data()

        # First camera: previous thumbnail preserved
        assert result2.thumbnails["zone0"] is thumb0
        # Second camera: updated
        assert result2.thumbnails["zone1"] is thumb1_new

    @pytest.mark.asyncio
    async def test_full_images_preserved_across_refreshes(self):
        """Full images from previous data are preserved across refreshes."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        cameras = self._make_cameras(1)

        thumb = ThumbnailResponse(image="base64data")
        client.get_thumbnail.return_value = thumb

        coord = self._make_coordinator(hass, client, queue, installation, cameras)
        result1 = await coord._async_update_data()

        # Simulate that full_images was populated externally
        result1.full_images["zone0"] = b"full-image-bytes"
        coord.data = result1

        # Next refresh
        thumb_new = ThumbnailResponse(image="base64data_new")
        client.get_thumbnail.return_value = thumb_new

        result2 = await coord._async_update_data()
        assert result2.full_images["zone0"] == b"full-image-bytes"
        assert result2.thumbnails["zone0"] is thumb_new

    @pytest.mark.asyncio
    async def test_old_photo_fetched_on_first_poll_after_restart(self):
        """A restart empties memory, so an old photo's full image is fetched again."""
        coord, client = self._make_full_image_coordinator()
        client.get_thumbnail.return_value = self._make_photo("sig")
        client.get_full_image.return_value = b"\xff\xd8full"

        result = await self._poll(coord)

        assert result.full_images["zone0"] == b"\xff\xd8full"
        assert result.full_image_signals["zone0"] == "sig"

    @pytest.mark.asyncio
    async def test_held_full_image_is_not_fetched_again(self):
        """Once the latest photo's full image is held, polls make no more requests."""
        coord, client = self._make_full_image_coordinator()
        client.get_thumbnail.return_value = self._make_photo("sig")
        client.get_full_image.return_value = b"\xff\xd8full"

        await self._poll(coord)
        await self._poll(coord)

        assert client.get_full_image.await_count == 1

    @pytest.mark.asyncio
    async def test_failed_full_image_fetch_is_retried_on_next_poll(self):
        """One failed fetch doesn't leave the entity without a full image for good."""
        coord, client = self._make_full_image_coordinator()
        client.get_thumbnail.return_value = self._make_photo("sig")
        client.get_full_image.side_effect = [None, b"\xff\xd8full"]

        await self._poll(coord)
        result = await self._poll(coord)

        assert result.full_images["zone0"] == b"\xff\xd8full"

    @pytest.mark.asyncio
    async def test_unavailable_full_image_stops_being_requested(self):
        """A photo Verisure won't supply stops being requested once its attempts run out."""
        coord, client = self._make_full_image_coordinator()
        client.get_thumbnail.return_value = self._make_photo("sig")
        client.get_full_image.return_value = None

        for _ in range(_MAX_FULL_IMAGE_ATTEMPTS * 2):
            await self._poll(coord)

        assert client.get_full_image.await_count == _MAX_FULL_IMAGE_ATTEMPTS

    @pytest.mark.asyncio
    async def test_new_photo_gets_its_own_fetch_attempts(self):
        """Giving up on one photo doesn't stop the next photo being fetched."""
        coord, client = self._make_full_image_coordinator()
        client.get_thumbnail.return_value = self._make_photo("first")
        client.get_full_image.return_value = None
        for _ in range(_MAX_FULL_IMAGE_ATTEMPTS):
            await self._poll(coord)

        client.get_thumbnail.return_value = self._make_photo("second")
        client.get_full_image.return_value = b"\xff\xd8second"
        result = await self._poll(coord)

        assert result.full_images["zone0"] == b"\xff\xd8second"
        assert result.full_image_signals["zone0"] == "second"

    @pytest.mark.asyncio
    async def test_failed_fetch_keeps_previous_image_marked_as_previous_photo(self):
        """The old image stays labelled as the old photo, so it isn't taken for the new one."""
        coord, client = self._make_full_image_coordinator()
        client.get_thumbnail.return_value = self._make_photo("first")
        client.get_full_image.return_value = b"\xff\xd8first"
        await self._poll(coord)

        client.get_thumbnail.return_value = self._make_photo("second")
        client.get_full_image.return_value = None
        result = await self._poll(coord)

        assert result.full_images["zone0"] == b"\xff\xd8first"
        assert result.full_image_signals["zone0"] == "first"

    @pytest.mark.asyncio
    async def test_kept_capture_thumbnail_retries_its_full_image(self):
        """A capture whose background download failed is retried while the server lags."""
        coord, client = self._make_full_image_coordinator()
        captured = self._make_photo("captured", "2026-05-16 20:00:00")
        coord.data = CameraData(thumbnails={"zone0": captured})
        client.get_thumbnail.return_value = self._make_photo("older")
        client.get_full_image.return_value = b"\xff\xd8captured"

        result = await self._poll(coord)

        assert result.thumbnails["zone0"] is captured
        assert result.full_images["zone0"] == b"\xff\xd8captured"
        assert result.full_image_signals["zone0"] == "captured"

    @pytest.mark.asyncio
    async def test_capture_finished_during_full_image_download_survives(self):
        """The poll's older photo must not replace a capture published mid-download."""
        coord, client = self._make_full_image_coordinator()
        older = self._make_photo("older")
        captured = self._make_photo("captured", "2026-05-16 20:00:00")
        coord.data = CameraData(thumbnails={"zone0": older})
        client.get_thumbnail.return_value = older

        async def _capture_lands(*_args: Any) -> bytes:
            coord.data = CameraData(
                thumbnails={"zone0": captured},
                full_images={"zone0": b"\xff\xd8captured"},
                full_image_signals={"zone0": "captured"},
            )
            return b"\xff\xd8older"

        client.get_full_image.side_effect = _capture_lands

        result = await coord._async_update_data()

        assert result.thumbnails["zone0"] is captured
        assert result.full_images["zone0"] == b"\xff\xd8captured"
        assert result.full_image_signals["zone0"] == "captured"

    @pytest.mark.asyncio
    async def test_download_of_superseded_photo_is_not_stored(self):
        """With only the capture's thumbnail in, the older download still can't be held."""
        coord, client = self._make_full_image_coordinator()
        older = self._make_photo("older")
        captured = self._make_photo("captured", "2026-05-16 20:00:00")
        coord.data = CameraData(thumbnails={"zone0": older})
        client.get_thumbnail.return_value = older

        async def _thumbnail_lands(*_args: Any) -> bytes:
            coord.data = CameraData(thumbnails={"zone0": captured})
            return b"\xff\xd8older"

        client.get_full_image.side_effect = _thumbnail_lands

        result = await coord._async_update_data()

        assert result.thumbnails["zone0"] is captured
        assert result.full_images == {}
        assert result.full_image_signals == {}

    @pytest.mark.asyncio
    async def test_capture_on_another_zone_during_download_survives(self):
        """A download for one zone is kept and doesn't undo a capture on another."""
        client = _make_client()
        coord = self._make_coordinator(
            _make_hass(),
            client,
            _make_queue(),
            _make_installation(),
            self._make_cameras(2),
        )
        older = self._make_photo("older")
        captured = self._make_photo("captured", "2026-05-16 20:00:00")
        coord.data = CameraData(
            thumbnails={"zone0": older, "zone1": older},
            full_images={"zone1": b"\xff\xd8older"},
            full_image_signals={"zone1": "older"},
        )
        client.get_thumbnail.return_value = older

        async def _capture_lands(*_args: Any) -> bytes:
            coord.data = CameraData(
                thumbnails={"zone0": older, "zone1": captured},
                full_images={"zone1": b"\xff\xd8captured"},
                full_image_signals={"zone1": "captured"},
            )
            return b"\xff\xd8older"

        client.get_full_image.side_effect = _capture_lands

        result = await coord._async_update_data()

        assert result.full_images == {
            "zone0": b"\xff\xd8older",
            "zone1": b"\xff\xd8captured",
        }
        assert result.full_image_signals == {"zone0": "older", "zone1": "captured"}
        assert result.thumbnails["zone1"] is captured

    @pytest.mark.asyncio
    async def test_full_image_stored_during_another_zones_download_is_not_refetched(
        self,
    ):
        """A zone's full image arriving mid-loop costs it no request and no attempt."""
        client = _make_client()
        coord = self._make_coordinator(
            _make_hass(),
            client,
            _make_queue(),
            _make_installation(),
            self._make_cameras(2),
        )
        photo0 = self._make_photo("photo0")
        photo1 = self._make_photo("photo1")
        coord.data = CameraData(thumbnails={"zone0": photo0, "zone1": photo1})
        client.get_thumbnail.side_effect = [photo0, photo1]

        async def _capture_stores_zone1(*_args: Any) -> bytes:
            coord.data = CameraData(
                thumbnails={"zone0": photo0, "zone1": photo1},
                full_images={"zone1": b"\xff\xd8photo1"},
                full_image_signals={"zone1": "photo1"},
            )
            return b"\xff\xd8photo0"

        client.get_full_image.side_effect = _capture_stores_zone1

        result = await coord._async_update_data()

        requested = [call.args[1] for call in client.get_full_image.await_args_list]
        assert requested == ["photo0"]
        assert coord._full_image_attempts == {"zone0": {"photo0": 1}}
        assert result.full_images == {
            "zone0": b"\xff\xd8photo0",
            "zone1": b"\xff\xd8photo1",
        }
        assert result.full_image_signals == {"zone0": "photo0", "zone1": "photo1"}

    @pytest.mark.asyncio
    async def test_newer_thumbnail_published_during_another_zones_download_is_used(
        self,
    ):
        """A zone's download goes to the photo that is latest when the loop reaches it."""
        client = _make_client()
        coord = self._make_coordinator(
            _make_hass(),
            client,
            _make_queue(),
            _make_installation(),
            self._make_cameras(2),
        )
        photo0 = self._make_photo("photo0")
        older = self._make_photo("older")
        captured = self._make_photo("captured", "2026-05-16 20:00:00")
        coord.data = CameraData(thumbnails={"zone0": photo0, "zone1": older})
        client.get_thumbnail.side_effect = [photo0, older]

        async def _capture_publishes_zone1(_inst: Any, id_signal: str, _type: Any):
            if id_signal == "photo0":
                coord.data = CameraData(thumbnails={"zone0": photo0, "zone1": captured})
            return b"\xff\xd8" + id_signal.encode()

        client.get_full_image.side_effect = _capture_publishes_zone1

        result = await coord._async_update_data()

        requested = [call.args[1] for call in client.get_full_image.await_args_list]
        assert requested == ["photo0", "captured"]
        assert coord._full_image_attempts == {
            "zone0": {"photo0": 1},
            "zone1": {"captured": 1},
        }
        assert result.thumbnails["zone1"] is captured
        assert result.full_images == {
            "zone0": b"\xff\xd8photo0",
            "zone1": b"\xff\xd8captured",
        }
        assert result.full_image_signals == {"zone0": "photo0", "zone1": "captured"}

    @pytest.mark.asyncio
    async def test_capture_survives_when_that_zone_has_no_fetched_thumbnail(self):
        """A zone the poll got nothing for keeps a thumbnail published mid-poll."""
        coord, client = self._make_full_image_coordinator()
        captured = self._make_photo("captured")
        coord.data = CameraData()

        async def _capture_lands_then_fail(*_args: Any) -> ThumbnailResponse:
            coord.data = CameraData(thumbnails={"zone0": captured})
            raise VerisureOwaError("camera error")

        client.get_thumbnail.side_effect = _capture_lands_then_fail
        client.get_full_image.return_value = None

        result = await coord._async_update_data()

        assert result.thumbnails["zone0"] is captured

    @pytest.mark.asyncio
    async def test_thumbnail_without_signal_type_spends_no_attempts(self):
        """Polls that can't request the photo leave its attempts for when they can."""
        coord, client = self._make_full_image_coordinator()
        client.get_thumbnail.return_value = ThumbnailResponse(
            id_signal="sig", signal_type=None, image="b64"
        )
        for _ in range(_MAX_FULL_IMAGE_ATTEMPTS):
            await self._poll(coord)

        client.get_thumbnail.return_value = self._make_photo("sig")
        client.get_full_image.return_value = b"\xff\xd8full"
        result = await self._poll(coord)

        assert result.full_images["zone0"] == b"\xff\xd8full"
        client.get_full_image.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_returning_photo_keeps_its_attempt_count(self):
        """Responses alternating between two photos stay within each photo's limit."""
        coord, client = self._make_full_image_coordinator()
        client.get_full_image.return_value = None

        for signal in ["a", "b"] * 5:
            client.get_thumbnail.return_value = self._make_photo(signal)
            await self._poll(coord)

        requested = Counter(
            call.args[1] for call in client.get_full_image.await_args_list
        )
        assert requested == {
            "a": _MAX_FULL_IMAGE_ATTEMPTS,
            "b": _MAX_FULL_IMAGE_ATTEMPTS,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("newer_photos", "first_photo_requests"),
        [
            pytest.param(
                _MAX_FULL_IMAGE_PHOTOS_TRACKED - 1,
                _MAX_FULL_IMAGE_ATTEMPTS,
                id="still remembered at the limit",
            ),
            pytest.param(
                _MAX_FULL_IMAGE_PHOTOS_TRACKED,
                _MAX_FULL_IMAGE_ATTEMPTS + 1,
                id="oldest forgotten past the limit",
            ),
        ],
    )
    async def test_attempt_record_forgets_the_oldest_photo(
        self, newer_photos: int, first_photo_requests: int
    ):
        """Each zone remembers a limited number of photos, dropping the oldest first."""
        coord, client = self._make_full_image_coordinator()
        client.get_full_image.return_value = None
        client.get_thumbnail.return_value = self._make_photo("first")
        for _ in range(_MAX_FULL_IMAGE_ATTEMPTS):
            await self._poll(coord)
        for number in range(newer_photos):
            client.get_thumbnail.return_value = self._make_photo(f"newer{number}")
            await self._poll(coord)
        assert len(coord._full_image_attempts["zone0"]) <= (
            _MAX_FULL_IMAGE_PHOTOS_TRACKED
        )

        client.get_thumbnail.return_value = self._make_photo("first")
        await self._poll(coord)

        requested = Counter(
            call.args[1] for call in client.get_full_image.await_args_list
        )
        assert requested["first"] == first_photo_requests

    @pytest.mark.asyncio
    async def test_giving_up_on_a_photo_is_logged(self, caplog):
        """Support relies on debug logs, so the refusal names the zone and the photo."""
        coord, client = self._make_full_image_coordinator()
        client.get_thumbnail.return_value = self._make_photo("sig")
        client.get_full_image.return_value = None

        with caplog.at_level(
            logging.DEBUG, logger="custom_components.securitas.coordinators"
        ):
            for _ in range(_MAX_FULL_IMAGE_ATTEMPTS):
                await self._poll(coord)
            assert "Giving up" not in caplog.text

            await self._poll(coord)

        refusals = [r for r in caplog.records if "Giving up" in r.getMessage()]
        assert len(refusals) == 1
        assert refusals[0].levelno == logging.DEBUG
        assert "zone0" in refusals[0].getMessage()
        assert "sig" in refusals[0].getMessage()

    @pytest.mark.asyncio
    async def test_session_expired_retries(self):
        """SessionExpiredError retries login then retries."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        cameras = self._make_cameras(1)

        thumb = ThumbnailResponse(image="data")
        # First call to get_thumbnail raises SessionExpiredError
        # The whole _async_update_data is retried after login
        client.get_thumbnail.side_effect = [
            SessionExpiredError("expired"),
            thumb,
        ]
        client.login.return_value = None

        coord = self._make_coordinator(hass, client, queue, installation, cameras)
        result = await coord._async_update_data()

        assert result.thumbnails["zone0"] is thumb
        client.login.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_waf_blocked_raises_update_failed(self):
        """WAFBlockedError raises UpdateFailed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        cameras = self._make_cameras(1)

        client.get_thumbnail.side_effect = WAFBlockedError("blocked")

        coord = self._make_coordinator(hass, client, queue, installation, cameras)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_genuine_auth_failure_triggers_reauth(self):
        """A genuine auth failure (dead refresh token) from a thumbnail fetch
        must propagate to reauth, not be swallowed as a per-camera skip."""
        hass = _make_hass()
        client = _make_client()
        client.password = ""
        queue = _make_queue()
        installation = _make_installation()
        cameras = self._make_cameras(2)

        client.get_thumbnail.side_effect = AuthenticationError(
            "Cannot login: no password available (refresh token rejected)."
        )

        coord = self._make_coordinator(hass, client, queue, installation, cameras)
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_concurrent_capture_thumbnail_not_overwritten_by_older_poll(self):
        """Race: a capture flow runs DURING a long-running periodic poll.

        Timeline:
            T0  poll starts, snapshots self.data
            T1  capture flow finishes, calls async_set_updated_data() with
                a fresh thumbnail (timestamp 20:50:04) — self.data updated
            T2  poll's _fetch_thumbnails finally returns; its thumbnail for
                the same zone is OLDER (timestamp 20:42:00) because the
                CDN was lagging at the moment the poll's get_thumbnail ran
            T3  poll computes new CameraData and writes it back —
                overwriting the capture's fresh thumbnail with the stale
                fetched one.

        With the fix in place, the poll's write merges per-zone: a fetched
        thumbnail strictly older than what's currently in self.data is
        dropped in favour of the existing one, and a full image already held
        for it is kept, not fetched again.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        cameras = self._make_cameras(1)

        # Pre-existing baseline so the poll's "previous" snapshot isn't empty.
        baseline_thumb = ThumbnailResponse(
            id_signal="baseline", image="b64-old", timestamp="2026-05-16 19:00:00"
        )
        coord = self._make_coordinator(hass, client, queue, installation, cameras)
        coord.data = CameraData(thumbnails={"zone0": baseline_thumb}, full_images={})

        # Capture-stored thumbnail (the user just clicked capture):
        capture_thumb = ThumbnailResponse(
            id_signal="from-capture",
            signal_type="16",
            image="b64-fresh",
            timestamp="2026-05-16 20:50:04",
        )
        capture_full = b"\xff\xd8fresh"

        # Poll's fetched thumbnail is OLDER than capture-stored (CDN lag):
        stale_fetched = ThumbnailResponse(
            id_signal="stale-from-cdn",
            image="b64-stale",
            timestamp="2026-05-16 20:42:00",
        )

        async def _slow_get_thumbnail(*_args, **_kwargs):
            # Simulate the poll's get_thumbnail taking long enough for a
            # capture to land while we're awaiting.
            coord.data = CameraData(
                thumbnails={"zone0": capture_thumb},
                full_images={"zone0": capture_full},
                full_image_signals={"zone0": "from-capture"},
            )
            return stale_fetched

        client.get_thumbnail.side_effect = _slow_get_thumbnail

        result = await coord._async_update_data()

        # The capture-stored thumbnail must win — it's strictly newer.
        assert result.thumbnails["zone0"] is capture_thumb, (
            f"poll overwrote capture-stored fresh thumbnail with stale fetched one "
            f"(got id_signal={result.thumbnails['zone0'].id_signal})"
        )
        # And its corresponding full image must be preserved, not refetched.
        assert result.full_images.get("zone0") == capture_full
        assert result.full_image_signals.get("zone0") == "from-capture"
        client.get_full_image.assert_not_awaited()


# ── TestCoordinatorCapabilities ──────────────────────────────────────────────


class TestCoordinatorCapabilities:
    """AlarmCoordinator exposes has_peri / has_annex / capabilities to entities."""

    def _make_coordinator(
        self,
        hass: MagicMock,
        client: AsyncMock,
        queue: AsyncMock,
        installation: Installation,
    ) -> AlarmCoordinator:
        return AlarmCoordinator(
            hass,
            client,
            queue,
            installation,
            update_interval=timedelta(seconds=30),
        )

    def test_has_peri_starts_false(self):
        """has_peri property defaults to False before first refresh."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        coord = self._make_coordinator(hass, client, queue, installation)
        assert coord.has_peri is False

    def test_has_annex_starts_false(self):
        """has_annex property defaults to False before first refresh."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        coord = self._make_coordinator(hass, client, queue, installation)
        assert coord.has_annex is False

    def test_capabilities_starts_empty(self):
        """capabilities property defaults to empty frozenset before first refresh."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        coord = self._make_coordinator(hass, client, queue, installation)
        assert coord.capabilities == frozenset()

    @pytest.mark.asyncio
    async def test_populate_capabilities_sets_has_peri_from_service_attribute(self):
        """_populate_capabilities sets has_peri=True when services include PERI attr."""
        from unittest.mock import MagicMock as _MM

        from custom_components.securitas.verisure_owa_api.models import (
            Attribute,
        )

        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        installation.alarm_partitions = []

        peri_svc = _MM()
        peri_svc.attributes = [Attribute(name="PERI", value="PERIMETRAL")]
        peri_svc.request = "SCH"
        peri_svc.active = False

        client.get_services = AsyncMock(return_value=[peri_svc])
        client.get_supported_commands = MagicMock(return_value=frozenset())

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._populate_capabilities()

        assert coord.has_peri is True
        assert coord.has_annex is False

    @pytest.mark.asyncio
    async def test_populate_capabilities_sets_has_annex_from_capabilities(self):
        """_populate_capabilities sets has_annex=True when ARMANNEX+DARMANNEX present."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_services = AsyncMock(return_value=[])
        client.get_supported_commands = MagicMock(
            return_value=frozenset({"ARMANNEX", "DARMANNEX"})
        )

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._populate_capabilities()

        assert coord.has_annex is True

    @pytest.mark.asyncio
    async def test_populate_capabilities_only_runs_once(self):
        """_populate_capabilities is idempotent — second call is a no-op."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_services = AsyncMock(return_value=[])
        client.get_supported_commands = MagicMock(return_value=frozenset())

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._populate_capabilities()
        await coord._populate_capabilities()

        # get_services should have been called exactly once
        client.get_services.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_populate_capabilities_survives_api_error_and_retries(self):
        """get_services failure must NOT permanently lock _capabilities_populated.

        Otherwise a one-off network error at startup would freeze
        has_peri/has_annex to False for the coordinator lifetime, hiding
        capability-gated sub-panels until the integration is reloaded.
        The next refresh should retry, succeed, and populate properly.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_services = AsyncMock(
            side_effect=VerisureOwaError("service fetch failed")
        )
        client.get_supported_commands = MagicMock(return_value=frozenset())

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._populate_capabilities()

        # First attempt failed: stayed unpopulated so we can retry next refresh
        assert coord.has_peri is False
        assert coord.has_annex is False
        assert coord._capabilities_populated is False

        # Simulate the API recovering on next refresh
        client.get_services = AsyncMock(return_value=[])
        client.get_supported_commands = MagicMock(
            return_value=frozenset(["ARM", "PERI", "ARMANNEX", "DARMANNEX"])
        )
        await coord._populate_capabilities()

        assert coord.has_peri is True
        assert coord.has_annex is True
        assert coord._capabilities_populated is True

    def test_populate_capabilities_from_data_sets_values(self):
        """The sync path used by async_setup_entry populates from given data."""
        from unittest.mock import MagicMock as _MM

        from custom_components.securitas.verisure_owa_api.models import (
            Attribute,
        )

        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        # Create a coordinator without setup, then call populate_capabilities_from_data
        coord = self._make_coordinator(hass, client, queue, installation)

        # Build test data: a PERI service and annex capabilities
        peri_svc = _MM()
        peri_svc.attributes = [Attribute(name="PERI", value="PERIMETRAL")]
        peri_svc.request = "SCH"
        peri_svc.active = False
        services = [peri_svc]

        capabilities = frozenset({"ARMANNEX", "DARMANNEX"})

        # Call the sync path directly
        coord.populate_capabilities_from_data(services, capabilities)

        # Assert: capabilities are set from the provided data
        assert coord.has_peri is True
        assert coord.has_annex is True
        assert coord.capabilities == capabilities
        assert coord._capabilities_populated is True

    @pytest.mark.asyncio
    async def test_async_update_data_skips_api_call_when_pre_populated(self):
        """If populate_capabilities_from_data ran first, _populate_capabilities is a no-op."""
        from unittest.mock import MagicMock as _MM

        from custom_components.securitas.verisure_owa_api.models import (
            Attribute,
        )

        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        # Client should NOT be called
        client.get_services = AsyncMock(return_value=[])
        client.get_supported_commands = MagicMock(return_value=frozenset())

        coord = self._make_coordinator(hass, client, queue, installation)

        # Pre-populate with fixed values
        peri_svc = _MM()
        peri_svc.attributes = [Attribute(name="PERI", value="PERIMETRAL")]
        services = [peri_svc]
        capabilities = frozenset({"ARMANNEX"})
        coord.populate_capabilities_from_data(services, capabilities)

        # Now trigger _populate_capabilities via _async_update_data
        await coord._async_update_data()

        # Assert: client.get_services was NOT called (no redundant API hit)
        client.get_services.assert_not_awaited()


# ── ActivityCoordinator ──────────────────────────────────────────────────────


def _make_event(id_signal: str, **overrides) -> ActivityEvent:
    """Factory for ActivityEvent test instances."""
    base = {
        "alias": "Armed",
        "type": 701,
        "signal_type": 701,
        "id_signal": id_signal,
        "time": "2026-05-05 15:00:00",
        "img": 0,
        "source": "Web",
    }
    base.update(overrides)
    return ActivityEvent.model_validate(base)


class TestActivityCoordinator:
    """Tests for ActivityCoordinator."""

    def _make_coordinator(
        self,
        hass: MagicMock,
        client: AsyncMock,
        queue: AsyncMock,
        installation: Installation,
    ) -> ActivityCoordinator:
        return ActivityCoordinator(hass, client, queue, installation)

    @pytest.mark.asyncio
    async def test_first_refresh_is_silent(self):
        """First poll establishes the baseline — no events are flagged as new."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        events = [_make_event("999"), _make_event("998"), _make_event("997")]
        client.get_activity.return_value = events

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert isinstance(result, ActivityData)
        assert result.events == events
        assert result.new_events == []

    @pytest.mark.asyncio
    async def test_polled_echoes_no_longer_dropped_without_injected_match(self):
        """Polled entries are never dropped now — dedup is mark-not-remove and
        only fires when a matching injected event exists.

        With no injected events to pair against, every polled entry (including
        the old Android + null-user echoes that the previous filter dropped)
        survives and stays un-flagged.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        ha_armed = _make_event("999", type=701, source="Android", verisure_user=None)
        ha_disarmed = _make_event("998", type=720, source="Android", verisure_user=None)
        mobile_armed = _make_event(
            "997", type=701, source="Android", verisure_user="Luci"
        )
        system_alarm = _make_event("996", type=13, source=None, verisure_user=None)
        web_arm = _make_event("995", type=701, source="Web", verisure_user="Clinton")

        client.get_activity.return_value = [
            ha_armed,
            ha_disarmed,
            mobile_armed,
            system_alarm,
            web_arm,
        ]

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        ids = [e.id_signal for e in result.events]
        # Nothing is dropped, and with no injected events nothing is flagged.
        assert {"999", "998", "997", "996", "995"} <= set(ids)
        assert all(e.duplicate_of is None for e in result.events)

    @pytest.mark.asyncio
    async def test_polled_ha_echo_passes_through_for_unknown_categories(self):
        """If an HA-shaped polled entry has a category we DON'T inject for
        (e.g. an unmapped type code), keep it — that's our signal to add a
        mapping.  Avoids silently dropping events we don't yet understand.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        # Type 99999 isn't in the category map → category=UNKNOWN.
        unknown_polled = _make_event(
            "999", type=99999, source="Android", verisure_user=None
        )
        # Type 13 (alarm) isn't in our injectable set either.
        alarm_polled = _make_event("998", type=13, source="Android", verisure_user=None)

        client.get_activity.return_value = [unknown_polled, alarm_polled]

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        ids = [e.id_signal for e in result.events]
        assert "999" in ids
        assert "998" in ids

    @pytest.mark.asyncio
    async def test_does_not_filter_mobile_app_action_with_home_assistant_account(self):
        """Verisure account named 'Home Assistant' still has verisure_user
        populated — only the absence of verisure_user marks an HA echo.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        mobile_event = _make_event(
            "999",
            type=701,
            source="Android",
            verisure_user="Home Assistant",
        )
        client.get_activity.return_value = [mobile_event]

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert mobile_event in result.events

    @pytest.mark.asyncio
    async def test_empty_result(self):
        """No events fetched yields empty data with empty new_events."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert result.events == []
        assert result.new_events == []

    @pytest.mark.asyncio
    async def test_second_refresh_with_no_new_entries_yields_empty_new(self):
        """When no events are added between polls, new_events is empty."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        events = [_make_event("999"), _make_event("998")]
        client.get_activity.return_value = events

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline
        result = await coord._async_update_data()

        assert result.new_events == []

    @pytest.mark.asyncio
    async def test_second_refresh_returns_only_new_entries(self):
        """Only entries whose ids haven't been seen before are flagged as new."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        first_batch = [_make_event("999"), _make_event("998")]
        new_event = _make_event("1000", alias="Disarmed", type=720, signal_type=720)
        second_batch = [new_event, *first_batch]
        client.get_activity.side_effect = [first_batch, second_batch]

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline
        result = await coord._async_update_data()

        assert result.new_events == [new_event]

    @pytest.mark.asyncio
    async def test_new_remote_events_suppressed_when_background_polling_off(self):
        """With background polling disabled (update_interval=None), a refresh
        must not flag remote events as new.

        On-demand refreshes are card-driven, so opening the card after a long
        gap would otherwise fire a burst of stale verisure_owa_activity bus
        events for every remote entry since the last refresh. The events still
        appear in the timeline; they just don't fire on the bus. HA-injected
        events fire live via inject_event, independent of this path.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        first_batch = [_make_event("999"), _make_event("998")]
        new_event = _make_event("1000", alias="Disarmed", type=720, signal_type=720)
        second_batch = [new_event, *first_batch]
        client.get_activity.side_effect = [first_batch, second_batch]

        coord = ActivityCoordinator(
            hass, client, queue, installation, update_interval=None
        )
        await coord._async_update_data()  # baseline
        result = await coord._async_update_data()

        # The new remote event is shown in the timeline...
        assert any(e.id_signal == "1000" for e in result.events)
        # ...but is NOT fired on the bus.
        assert result.new_events == []

    @pytest.mark.asyncio
    async def test_polled_echo_paired_with_injected_is_marked_duplicate(self):
        """A polled echo of an HA action (same category, within the match
        window) is tagged duplicate_of the injected event — kept in the
        timeline but not fired on the bus. Pairing is by category + time, so
        it works even when the echo carries a named verisure_user (the
        Verisure account the integration logs in as)."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        injected = _make_event(
            "ha-x",
            category=ActivityCategory.DISARMED,
            time="2026-05-21 17:06:00",
            injected=True,
            source="Home Assistant",
            verisure_user="clinton",
        )
        coord.inject_event(injected)

        echo = _make_event(
            "859",
            category=ActivityCategory.DISARMED,
            time="2026-05-21 17:05:58",
            source="Android",
            verisure_user="Home Assistant",
        )
        client.get_activity.return_value = [echo]
        result = await coord._async_update_data()

        paired = next(e for e in result.events if e.id_signal == "859")
        assert paired.duplicate_of == "ha-x"
        # Both rows are kept in the timeline.
        assert any(e.id_signal == "ha-x" for e in result.events)
        # The echo does NOT fire on the bus.
        assert all(e.id_signal != "859" for e in result.new_events)

    @pytest.mark.asyncio
    async def test_polled_echo_outside_window_not_marked(self):
        """An echo more than the match window from the injected event is left
        alone — treated as a genuine separate event."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        coord.inject_event(
            _make_event(
                "ha-x",
                category=ActivityCategory.DISARMED,
                time="2026-05-21 17:06:00",
                injected=True,
            )
        )

        # 20s earlier — outside the 15s window.
        echo = _make_event(
            "859", category=ActivityCategory.DISARMED, time="2026-05-21 17:05:40"
        )
        client.get_activity.return_value = [echo]
        result = await coord._async_update_data()

        paired = next(e for e in result.events if e.id_signal == "859")
        assert paired.duplicate_of is None
        assert any(e.id_signal == "859" for e in result.new_events)

    @pytest.mark.asyncio
    async def test_polled_event_different_category_not_marked(self):
        """An echo of a different category isn't paired even when close in time."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        coord.inject_event(
            _make_event(
                "ha-x",
                category=ActivityCategory.DISARMED,
                time="2026-05-21 17:06:00",
                injected=True,
            )
        )

        echo = _make_event(
            "859", category=ActivityCategory.ARMED, time="2026-05-21 17:05:58"
        )
        client.get_activity.return_value = [echo]
        result = await coord._async_update_data()

        paired = next(e for e in result.events if e.id_signal == "859")
        assert paired.duplicate_of is None

    @pytest.mark.asyncio
    async def test_duplicate_pairing_is_one_to_one(self):
        """Two HA actions and their two echoes pair up by category — each echo
        matched to its own injected event, not cross-paired."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        coord.inject_event(
            _make_event(
                "ha-armed",
                category=ActivityCategory.ARMED,
                time="2026-05-21 17:05:10",
                injected=True,
            )
        )
        coord.inject_event(
            _make_event(
                "ha-disarmed",
                category=ActivityCategory.DISARMED,
                time="2026-05-21 17:06:00",
                injected=True,
            )
        )

        armed_echo = _make_event(
            "801", category=ActivityCategory.ARMED, time="2026-05-21 17:05:07"
        )
        disarmed_echo = _make_event(
            "859", category=ActivityCategory.DISARMED, time="2026-05-21 17:05:58"
        )
        client.get_activity.return_value = [disarmed_echo, armed_echo]
        result = await coord._async_update_data()

        by_id = {e.id_signal: e for e in result.events}
        assert by_id["801"].duplicate_of == "ha-armed"
        assert by_id["859"].duplicate_of == "ha-disarmed"

    @pytest.mark.asyncio
    async def test_auto_forced_arm_pairs_earlier_polled_arming_failed_echo(self):
        """An auto-forced arm pairs both its armed echo and the earlier ARMING_FAILED echo."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        # Slow 25 s retry: rejection was at 17:05:00, retry finished at 17:05:25.
        coord.inject_event(
            _make_event(
                "ha-auto",
                category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
                time="2026-05-21 17:05:25",
                injected=True,
                auto_forced=True,
                rejection_time="2026-05-21 17:05:00",
            )
        )

        armed_echo = _make_event(
            "902",
            category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
            time="2026-05-21 17:05:24",
        )
        failed_echo = _make_event(
            "901",
            category=ActivityCategory.ARMING_FAILED,
            time="2026-05-21 17:05:02",
        )
        client.get_activity.return_value = [armed_echo, failed_echo]
        result = await coord._async_update_data()

        by_id = {e.id_signal: e for e in result.events}
        assert by_id["902"].duplicate_of == "ha-auto"
        assert by_id["901"].duplicate_of == "ha-auto"
        assert result.new_events == []

    @pytest.mark.asyncio
    async def test_auto_forced_arm_timeout_unconfirmed_also_pairs_arming_failed_echo(
        self,
    ):
        """Timed-out auto-forced arm also suppresses the panel's earlier ARMING_FAILED echo."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        coord.inject_event(
            _make_event(
                "ha-auto",
                category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
                time="2026-05-21 17:05:25",
                injected=True,
                unconfirmed=True,
                auto_forced=True,
                rejection_time="2026-05-21 17:05:00",
            )
        )
        failed_echo = _make_event(
            "901",
            category=ActivityCategory.ARMING_FAILED,
            time="2026-05-21 17:05:02",
        )
        client.get_activity.return_value = [failed_echo]
        result = await coord._async_update_data()

        by_id = {e.id_signal: e for e in result.events}
        assert by_id["901"].duplicate_of == "ha-auto"
        assert result.new_events == []

    @pytest.mark.asyncio
    async def test_auto_forced_arm_does_not_swallow_unrelated_arming_failed(self):
        """A polled ARMING_FAILED outside the window around rejection_time is not suppressed."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        coord.inject_event(
            _make_event(
                "ha-auto",
                category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
                time="2026-05-21 17:05:25",
                injected=True,
                auto_forced=True,
                rejection_time="2026-05-21 17:05:00",
            )
        )
        unrelated_fail = _make_event(
            "901",
            category=ActivityCategory.ARMING_FAILED,
            time="2026-05-21 17:04:30",
        )
        client.get_activity.return_value = [unrelated_fail]
        result = await coord._async_update_data()

        by_id = {e.id_signal: e for e in result.events}
        assert by_id["901"].duplicate_of is None
        assert any(e.id_signal == "901" for e in result.new_events)

    @pytest.mark.asyncio
    async def test_manual_armed_with_exceptions_does_not_pair_arming_failed(self):
        """Manual force-arm (auto_forced=False) does not suppress a polled ARMING_FAILED."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        coord.inject_event(
            _make_event(
                "ha-manual",
                category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
                time="2026-05-21 17:05:10",
                injected=True,
                auto_forced=False,
            )
        )
        failed_echo = _make_event(
            "901",
            category=ActivityCategory.ARMING_FAILED,
            time="2026-05-21 17:05:08",
        )
        client.get_activity.return_value = [failed_echo]
        result = await coord._async_update_data()

        by_id = {e.id_signal: e for e in result.events}
        assert by_id["901"].duplicate_of is None

    @pytest.mark.asyncio
    async def test_explicit_injected_arming_failed_claims_own_echo_before_auto_forced(
        self,
    ):
        """Same-category pairing runs before auto-forced ARMING_FAILED pairing."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        coord.inject_event(
            _make_event(
                "ha-fail",
                category=ActivityCategory.ARMING_FAILED,
                time="2026-05-21 17:05:00",
                injected=True,
            )
        )
        coord.inject_event(
            _make_event(
                "ha-auto",
                category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
                time="2026-05-21 17:05:12",
                injected=True,
                auto_forced=True,
                rejection_time="2026-05-21 17:05:08",
            )
        )
        fail_1 = _make_event(
            "900",
            category=ActivityCategory.ARMING_FAILED,
            time="2026-05-21 17:05:01",
        )
        fail_2 = _make_event(
            "901",
            category=ActivityCategory.ARMING_FAILED,
            time="2026-05-21 17:05:09",
        )
        client.get_activity.return_value = [fail_1, fail_2]
        result = await coord._async_update_data()

        by_id = {e.id_signal: e for e in result.events}
        assert by_id["900"].duplicate_of == "ha-fail"
        assert by_id["901"].duplicate_of == "ha-auto"

    @pytest.mark.asyncio
    async def test_auto_forced_arming_failed_pairs_both_polled_arming_failed_records(
        self,
    ):
        """When the forced retry is also refused, both polled ARMING_FAILED rows fold under one event."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        coord.inject_event(
            _make_event(
                "ha-fail",
                category=ActivityCategory.ARMING_FAILED,
                time="2026-05-21 17:05:06",
                injected=True,
                auto_forced=True,
                rejection_time="2026-05-21 17:05:00",
            )
        )
        fail_1 = _make_event(
            "901",
            category=ActivityCategory.ARMING_FAILED,
            time="2026-05-21 17:05:01",
        )
        fail_2 = _make_event(
            "902",
            category=ActivityCategory.ARMING_FAILED,
            time="2026-05-21 17:05:07",
        )
        client.get_activity.return_value = [fail_1, fail_2]
        result = await coord._async_update_data()

        by_id = {e.id_signal: e for e in result.events}
        assert by_id["901"].duplicate_of == "ha-fail"
        assert by_id["902"].duplicate_of == "ha-fail"
        assert result.new_events == []

    @pytest.mark.asyncio
    async def test_unconfirmed_event_pairs_polled_echo_within_timeout_window(self):
        """Unconfirmed forced arm pairs a polled echo up to unconfirmed_until + window, not beyond."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # baseline

        coord.inject_event(
            _make_event(
                "ha-unconf",
                category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
                time="2026-05-21 17:05:00",
                injected=True,
                unconfirmed=True,
                unconfirmed_until="2026-05-21 17:07:00",
            )
        )
        echo_in_window = _make_event(
            "902",
            category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
            time="2026-05-21 17:06:10",
        )
        echo_past_window = _make_event(
            "903",
            category=ActivityCategory.ARMED_WITH_EXCEPTIONS,
            time="2026-05-21 17:07:30",
        )
        client.get_activity.return_value = [echo_in_window, echo_past_window]
        result = await coord._async_update_data()

        by_id = {e.id_signal: e for e in result.events}
        assert by_id["902"].duplicate_of == "ha-unconf"
        assert by_id["903"].duplicate_of is None
        assert [e.id_signal for e in result.new_events] == ["903"]

    @pytest.mark.asyncio
    async def test_third_refresh_flags_only_unseen_ids(self):
        """Seen ids accumulate across polls — events from earlier polls aren't re-fired."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        ev_a = _make_event("100")
        ev_b = _make_event("200")
        ev_c = _make_event("300")
        client.get_activity.side_effect = [
            [ev_a],
            [ev_b, ev_a],
            [ev_c, ev_b, ev_a],
        ]

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()
        result_2 = await coord._async_update_data()
        result_3 = await coord._async_update_data()

        assert result_2.new_events == [ev_b]
        assert result_3.new_events == [ev_c]

    @pytest.mark.asyncio
    async def test_id_signal_compared_as_set_not_numeric(self):
        """Events compare by string id, not numeric — id sizes vary by source."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        # The "web" source generates 9-digit ids while panel events use 11-digit
        # ones. A naive numeric watermark would mis-flag events.
        big = _make_event("16326008557")
        small_but_newer = _make_event("824172340")
        client.get_activity.side_effect = [
            [big],
            [small_but_newer, big],
        ]

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()
        result = await coord._async_update_data()

        # Even though `824172340` is numerically smaller than `16326008557`,
        # it's a new event because no earlier poll returned its id.
        assert result.new_events == [small_but_newer]

    @pytest.mark.asyncio
    async def test_waf_blocked_raises_update_failed(self):
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.side_effect = WAFBlockedError("blocked")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    @pytest.mark.asyncio
    async def test_session_expired_retries_login_then_auth_failed(self):
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.side_effect = SessionExpiredError("expired")
        client.login.side_effect = AuthenticationError("credentials rejected")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(ConfigEntryAuthFailed):
            await coord._async_update_data()

        client.login.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_session_expired_retry_succeeds(self):
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        events = [_make_event("999")]
        client.get_activity.side_effect = [
            SessionExpiredError("expired"),
            events,
        ]
        client.login.return_value = None

        coord = self._make_coordinator(hass, client, queue, installation)
        result = await coord._async_update_data()

        assert result.events == events
        client.login.assert_awaited_once()
        assert queue.submit.call_count == 2

    @pytest.mark.asyncio
    async def test_generic_error_raises_update_failed(self):
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.side_effect = VerisureOwaError("boom")

        coord = self._make_coordinator(hass, client, queue, installation)
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    # ── async_manual_refresh ─────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_scheduled_refresh_uses_background_priority(self):
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        client.get_activity.return_value = []

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()

        priority = queue.submit.call_args.kwargs["priority"]
        assert priority == ApiQueue.BACKGROUND

    # ── Persistence ──────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_persisted_injected_events_round_trip(self):
        """Injected events round-trip through Store across a coordinator restart."""
        hass = _make_hass()
        # Make hass.async_create_task actually schedule the coroutine
        hass.async_create_task = lambda coro: asyncio.create_task(coro)
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        from custom_components.securitas.coordinators import ActivityCoordinator

        # Patch Store with an in-memory stub for both coordinator instances
        stub: dict = {"data": None}

        class _StubStore:
            def __init__(self, *_a, **_k):
                pass

            async def async_load(self):
                return stub["data"]

            async def async_save(self, data):
                stub["data"] = data

        import custom_components.securitas.coordinators as cm

        original_store = cm.Store
        cm.Store = _StubStore  # type: ignore[assignment]
        try:
            client.get_activity.return_value = []
            coord = ActivityCoordinator(hass, client, queue, installation)
            await coord.async_load_persisted()  # nothing to load yet

            event = _make_event("ha-1", alias="Armed")
            coord.inject_event(event)
            # Allow the scheduled save task to run
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert stub["data"] is not None
            assert len(stub["data"]["events"]) == 1

            # Simulate a restart — fresh coordinator, then load
            coord2 = ActivityCoordinator(hass, client, queue, installation)
            assert coord2._injected == []
            await coord2.async_load_persisted()
            assert len(coord2._injected) == 1
            assert coord2._injected[0].id_signal == "ha-1"
            assert coord2._injected[0].alias == "Armed"
        finally:
            cm.Store = original_store

    @pytest.mark.asyncio
    async def test_first_poll_after_restore_does_not_refire_polled_history(self):
        """After restoring persisted injected events, the first poll must
        still establish the polled-event baseline silently — otherwise up
        to 30 historical polled rows would fire as `verisure_owa_activity`
        bus events on every HA restart.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        from custom_components.securitas.coordinators import ActivityCoordinator

        # Persisted store contains one injected event from a prior run
        persisted_event = _make_event("ha-1", alias="Armed by Clinton")

        class _StubStore:
            def __init__(self, *_a, **_k):
                pass

            async def async_load(self):
                return {"events": [persisted_event.model_dump()]}

            async def async_save(self, _data):
                pass

        import custom_components.securitas.coordinators as cm

        original_store = cm.Store
        cm.Store = _StubStore  # type: ignore[assignment]
        try:
            # First poll returns historical polled events the user has
            # already seen in the previous HA session (or via the panel).
            client.get_activity.return_value = [
                _make_event(f"polled-{i}") for i in range(5)
            ]
            coord = ActivityCoordinator(hass, client, queue, installation)
            await coord.async_load_persisted()

            result = await coord._async_update_data()

            # Polled events are baselined silently — no new_events on first
            # poll, even though the persisted injected event seeded state.
            assert result.new_events == []
        finally:
            cm.Store = original_store

    @pytest.mark.asyncio
    async def test_first_poll_loads_persisted_before_baselining(self):
        """If `_async_update_data` runs before any external load (e.g. the
        coordinator's eager-refresh background task wins the race against
        the sensor's `async_added_to_hass`), it must still fold restored
        injected events into the first-poll baseline — otherwise the next
        poll would treat them as new and re-fire them on the bus.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        from custom_components.securitas.coordinators import ActivityCoordinator

        persisted_event = _make_event(
            "ha-1", time="2026-05-05 14:00:00", alias="Armed by Clinton"
        )

        class _StubStore:
            def __init__(self, *_a, **_k):
                pass

            async def async_load(self):
                return {"events": [persisted_event.model_dump()]}

            async def async_save(self, _data):
                pass

        import custom_components.securitas.coordinators as cm

        original_store = cm.Store
        cm.Store = _StubStore  # type: ignore[assignment]
        try:
            polled_event = _make_event("polled-1", time="2026-05-05 13:00:00")
            client.get_activity.return_value = [polled_event]

            coord = ActivityCoordinator(hass, client, queue, installation)
            # No external async_load_persisted() call — simulate the race.
            first = await coord._async_update_data()

            # Restored injected event surfaced on the first poll.
            assert {e.id_signal for e in first.events} == {"ha-1", "polled-1"}
            # Silent first poll: no bus fires.
            assert first.new_events == []

            # A subsequent poll with the same data must NOT refire the
            # restored injected event.
            second = await coord._async_update_data()
            assert second.new_events == []
        finally:
            cm.Store = original_store

    @pytest.mark.asyncio
    async def test_async_load_persisted_is_idempotent(self):
        """Calling load multiple times doesn't repeat I/O after the first call.

        The first call loads from the primary store (1 async_load call total).
        Subsequent calls are no-ops.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        from custom_components.securitas.coordinators import ActivityCoordinator

        load_calls = 0

        class _StubStore:
            def __init__(self, *_a, **_k):
                pass

            async def async_load(self):
                nonlocal load_calls
                load_calls += 1
                return None

            async def async_save(self, _data):
                pass

        import custom_components.securitas.coordinators as cm

        original_store = cm.Store
        cm.Store = _StubStore  # type: ignore[assignment]
        try:
            coord = ActivityCoordinator(hass, client, queue, installation)
            await coord.async_load_persisted()
            await coord.async_load_persisted()
            await coord.async_load_persisted()
            # First call: primary store = 1 async_load call.
            # Subsequent calls are short-circuited by _persisted_loaded = True.
            assert load_calls == 1
        finally:
            cm.Store = original_store

    @pytest.mark.asyncio
    async def test_manual_refresh_uses_foreground_priority_then_resets(self):
        """Card-driven refresh runs at FOREGROUND; subsequent scheduled poll
        falls back to BACKGROUND."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()
        client.get_activity.return_value = []

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord.async_manual_refresh()

        manual_priority = queue.submit.call_args_list[0].kwargs["priority"]
        assert manual_priority == ApiQueue.FOREGROUND

        # The override is one-shot — the next scheduled refresh is BACKGROUND
        await coord._async_update_data()
        next_priority = queue.submit.call_args_list[-1].kwargs["priority"]
        assert next_priority == ApiQueue.BACKGROUND

    # ── inject_event ─────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_inject_event_appears_in_data(self):
        """Synthetic events injected by HA show up in coordinator.data."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()  # establish baseline

        injected = _make_event("ha-abc", alias="Armed", verisure_user="Clinton")
        coord.inject_event(injected)

        # inject_event calls async_set_updated_data internally so coord.data
        # IS populated even when tests bypass async_refresh.
        assert injected in coord.data.events
        assert injected in coord.data.new_events

    @pytest.mark.asyncio
    async def test_inject_event_fires_even_when_background_polling_off(self):
        """HA-injected events fire live regardless of the polling setting.

        Suppressing remote bus events when polling is off must not also mute
        HA-originated events — those still flow through inject_event, which is
        independent of the polled-refresh path.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = ActivityCoordinator(
            hass, client, queue, installation, update_interval=None
        )
        await coord._async_update_data()  # establish baseline

        injected = _make_event("ha-abc", alias="Armed", verisure_user="Clinton")
        coord.inject_event(injected)

        assert injected in coord.data.new_events

    @pytest.mark.asyncio
    async def test_inject_event_survives_next_poll(self):
        """Injected events persist across polls — they're stored separately."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        polled = _make_event("100", verisure_user="Luci")
        client.get_activity.return_value = [polled]
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()

        injected = _make_event("ha-abc", alias="Armed", verisure_user="Clinton")
        coord.inject_event(injected)

        # Next poll returns only the original polled event
        result = await coord._async_update_data()

        # Both are still visible
        ids = {e.id_signal for e in result.events}
        assert ids == {"ha-abc", "100"}

    @pytest.mark.asyncio
    async def test_merged_events_are_chronologically_ordered(self):
        """A polled event with a newer timestamp than an existing injected
        event should appear above it in the merged list — otherwise the
        sensor's `events[0]` (and the card's first row) goes stale.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()

        # Inject a HA-side action at 14:00.
        injected = _make_event("ha-1", time="2026-05-05 14:00:00", alias="Armed")
        coord.inject_event(injected)

        # Next poll returns: a NEWER event (15:00) and an OLDER one (13:00).
        newer = _make_event("polled-new", time="2026-05-05 15:00:00")
        older = _make_event("polled-old", time="2026-05-05 13:00:00")
        client.get_activity.return_value = [newer, older]
        result = await coord._async_update_data()

        ids = [e.id_signal for e in result.events]
        assert ids == ["polled-new", "ha-1", "polled-old"]

    @pytest.mark.asyncio
    async def test_injected_events_persist_across_polls(self):
        """Injected events stay in the merged list across subsequent polls."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()

        injected = _make_event("ha-auto", alias="Armed")
        coord.inject_event(injected)

        assert injected in coord.data.events

        result = await coord._async_update_data()
        assert any(e.id_signal == "ha-auto" for e in result.events)

    @pytest.mark.asyncio
    async def test_injected_event_does_not_re_fire_on_next_poll(self):
        """A just-injected event is not in next poll's `new_events`."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        client.get_activity.return_value = []
        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()

        coord.inject_event(_make_event("ha-abc", alias="Armed"))

        result = await coord._async_update_data()

        assert all(e.id_signal != "ha-abc" for e in result.new_events)

    @pytest.mark.asyncio
    async def test_injected_events_beyond_window_do_not_fire_on_short_poll(self):
        """#639: a full injected store never replays when a poll comes back short.

        Thirty injected events plus sixteen newer polled ones overflow the
        thirty-row view, so the oldest injected rows are hidden. When a poll
        returns nothing they come back into view and must not fire.
        """
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        coord = self._make_coordinator(hass, client, queue, installation)
        coord._injected = [
            _make_event(f"ha-{i:02}", time=f"2026-09-01 10:00:{59 - i:02}")
            for i in range(30)
        ]
        polled = [
            _make_event(str(1000 + i), time=f"2026-10-01 10:00:{59 - i:02}")
            for i in range(16)
        ]
        client.get_activity.side_effect = [polled, []]

        await coord._async_update_data()
        result = await coord._async_update_data()

        assert result.new_events == []

    @pytest.mark.asyncio
    async def test_polled_events_do_not_re_fire_after_a_short_poll(self):
        """#639: entries missing from one poll don't fire when they reappear."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        ev_a = _make_event("100", time="2026-10-01 10:00:01")
        ev_b = _make_event("200", time="2026-10-01 10:00:02")
        ev_new = _make_event("300", time="2026-10-01 10:00:03")
        client.get_activity.side_effect = [
            [ev_b, ev_a],
            [],
            [ev_new, ev_b, ev_a],
        ]

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()
        await coord._async_update_data()
        result = await coord._async_update_data()

        assert result.new_events == [ev_new]

    @pytest.mark.asyncio
    async def test_seen_ids_stay_bounded_without_forgetting_rows_in_view(self):
        """The seen-id memory is capped, but a row still polled is never dropped."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        kept = _make_event("1", time="2026-10-01 00:00:00")
        client.get_activity.side_effect = [[kept]] + [
            [_make_event(str(1000 + i), time="2026-10-02 00:00:00"), kept]
            for i in range(600)
        ]

        coord = self._make_coordinator(hass, client, queue, installation)
        fired: list[str] = []
        for _ in range(601):
            result = await coord._async_update_data()
            fired += [ev.id_signal for ev in result.new_events]

        assert "1" not in fired
        assert len(fired) == 600
        assert coord._seen_ids is not None
        assert len(coord._seen_ids) <= _ACTIVITY_SEEN_IDS_LIMIT

    @pytest.mark.asyncio
    async def test_injections_between_polls_do_not_forget_a_polled_row(self):
        """More injections than the seen-id limit never evict a row still polled."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        kept = _make_event("1", time="2026-10-06 12:01:00")
        client.get_activity.side_effect = [[kept], [kept]]

        coord = self._make_coordinator(hass, client, queue, installation)
        coord.async_set_updated_data(await coord._async_update_data())
        for i in range(_ACTIVITY_SEEN_IDS_LIMIT):
            coord.inject_event(_make_event(f"ha-{i}", time="2026-10-06 12:00:00"))
        result = await coord._async_update_data()

        assert result.new_events == []

    @pytest.mark.asyncio
    async def test_fetch_larger_than_seen_id_limit_does_not_re_fire(self):
        """A fetch with more rows than the seen-id limit remembers all of them."""
        hass = _make_hass()
        client = _make_client()
        queue = _make_queue()
        installation = _make_installation()

        rows = [
            _make_event(
                str(1000 + i), time=f"2026-10-01 {23 - i // 60:02}:{59 - i % 60:02}:00"
            )
            for i in range(_ACTIVITY_SEEN_IDS_LIMIT + 100)
        ]
        client.get_activity.side_effect = [rows, rows]

        coord = self._make_coordinator(hass, client, queue, installation)
        await coord._async_update_data()
        result = await coord._async_update_data()

        assert result.new_events == []
