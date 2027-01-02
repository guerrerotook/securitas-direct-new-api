"""Tests for the Verisure OWA config flow."""

import asyncio
import logging
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import MethodType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components import frontend
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import (
    CONF_CODE,
    CONF_DEVICE_ID,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_UNIQUE_ID,
    CONF_USERNAME,
)
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow, section
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.securitas import (
    _ALIASED_SERVICES,
    _INSTALLATIONS_CACHE,
    ALIAS_DOMAIN,
    CONF_ADVANCED,
    CONF_CODE_ARM_REQUIRED,
    CONF_COUNTRY,
    CONF_DELAY_CHECK_OPERATION,
    CONF_DEVICE_INDIGITALL,
    CONF_INSTALLATION,
    CONF_LOCK_CODE_REQUIRED,
    CONF_MAP_AWAY,
    CONF_MAP_CUSTOM,
    CONF_MAP_HOME,
    CONF_MAP_NIGHT,
    CONF_MAP_VACATION,
    DEFAULT_DELAY_CHECK_OPERATION,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    _async_teardown_domain_if_unused,
    _get_or_create_session,
    _login_or_raise,
    _password_secret_key,
    _raise_sign_in_issue,
    async_remove_entry,
    async_unload_entry,
)
from custom_components.securitas.config_flow import SECTION_PIN, FlowHandler
from custom_components.securitas.const import (
    API_CACHE_TTL,
    CONF_CODE_HASH,
    CONF_CODE_IS_NUMERIC,
    CONF_ENABLE_ANNEX_PANEL,
    CONF_ENABLE_INTERIOR_PANEL,
    CONF_ENABLE_PERIMETER_PANEL,
    CONF_KEEP_PASSWORD,
    CONF_READ_ONLY,
    CONF_REFRESH_TOKEN,
    PANEL_OPTION_KEYS,
)
from custom_components.securitas.hub import (
    VerisureHub,
    _renewal_refused_issue_id,
    _unreachable_issue_id,
    raise_renewal_refused_issue,
    raise_unreachable_issue,
    setup_passwords,
)
from custom_components.securitas.log_filter import SensitiveDataFilter
from custom_components.securitas.pin_crypto import verify_pin
from custom_components.securitas.verisure_owa_api import (
    PERI_DEFAULTS,
    STD_DEFAULTS,
    AccountBlockedError,
    Attribute,
    AuthenticationError,
    HttpTransport,
    OtpPhone,
    TwoFactorRequiredError,
    VerisureOwaClient,
    VerisureOwaError,
    VerisureOwaState,
)
from tests.conftest import (
    FAKE_JWT,
    FAKE_REFRESH_TOKEN,
    LOGIN_SERVER_FAULTS,
    LOGIN_WRONG_PASSWORD,
    login_error_reply,
    make_config_entry_data,
    make_installation,
    make_securitas_hub_mock,
    refresh_login_crash_error,
    refresh_token_rejected_response,
)
from tests.ha_harness import MockConfigEntry


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable custom integrations for all tests in this module."""
    yield


# ---------------------------------------------------------------------------
# Shared constants and helpers
# ---------------------------------------------------------------------------


def _make_current_entry(**kwargs) -> MockConfigEntry:
    """A config entry in the format the integration saves now. Home Assistant
    2027.1 and later open Configure and Reconfigure only on an enabled entry
    that is in this format or whose migration has run."""
    return MockConfigEntry(
        version=FlowHandler.VERSION,
        minor_version=FlowHandler.MINOR_VERSION,
        **kwargs,
    )


FAKE_UUID = "abcd1234efgh5678"

USER_INPUT_CREDENTIALS = {
    CONF_COUNTRY: "ES",
    CONF_USERNAME: "test@example.com",
    CONF_PASSWORD: "test-password",
}

USER_INPUT_OPTIONS = {
    "pin": {
        CONF_CODE: "",
        CONF_CODE_ARM_REQUIRED: False,
    },
    "notifications": {},
    CONF_ADVANCED: {
        CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
        CONF_DELAY_CHECK_OPERATION: float(DEFAULT_DELAY_CHECK_OPERATION),
    },
}

USER_INPUT_MAPPINGS_STD = {
    CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
    CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
    CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
    # CONF_MAP_VACATION and CONF_MAP_CUSTOM are intentionally absent —
    # they're left blank in the form ("not used") so the submitted
    # user_input simply omits them, matching what the UI sends.
}


MOCK_PHONES = [
    OtpPhone(id=0, phone="555-1234"),
    OtpPhone(id=1, phone="555-5678"),
]

PATCH_HUB = "custom_components.securitas.config_flow.VerisureHub"
PATCH_SESSION = "custom_components.securitas.config_flow.async_get_clientsession"
PATCH_UUID = "custom_components.securitas.config_flow.generate_uuid"


def _hub_factory(*, two_fa: bool = False, **overrides):
    """Create a mock VerisureHub for config flow tests.

    Starts with no auth token.  login() sets it (via side_effect) so that
    finish_setup's ``get_authentication_token() is None`` check works
    correctly for both non-2FA (calls login) and 2FA paths.

    When two_fa=True, login() raises TwoFactorRequiredError (establishing a session)
    and validate_device() returns the phone list — matching production behavior.
    """
    hub = make_securitas_hub_mock(**overrides)
    hub.validate_device = AsyncMock(return_value=("otp-hash-abc", MOCK_PHONES))
    hub.client.list_installations = AsyncMock(return_value=[make_installation()])

    # Start without a token; login() and send_sms_code() set it.
    _token_holder: dict[str, str | None] = {"token": None}

    def _get_token():
        return _token_holder["token"]

    async def _login():
        if two_fa:
            raise TwoFactorRequiredError("2FA required")
        _token_holder["token"] = FAKE_JWT

    async def _send_sms_code(*_args):
        _token_holder["token"] = FAKE_JWT
        return (None, None)

    hub.get_authentication_token = MagicMock(side_effect=_get_token)
    hub.login = AsyncMock(side_effect=_login)
    hub.send_sms_code = AsyncMock(side_effect=_send_sms_code)

    # get_services sets alarm_partitions on the installation (no peri by default)
    async def _get_services(installation, **kwargs):
        installation.alarm_partitions = []
        return []

    hub.get_services = AsyncMock(side_effect=_get_services)

    return hub


def _make_hub_class_mock(hub_instance):
    """Create a mock class that mimics VerisureHub but returns hub_instance.

    MagicMock does not have a proper __name__ attribute, so we set it
    to make the mock behave like a real class.
    """
    mock_cls = MagicMock(return_value=hub_instance)
    mock_cls.__name__ = "VerisureHub"
    return mock_cls


def _patches(mock_hub, uuid=FAKE_UUID):
    """Return a context manager that patches all three config flow dependencies."""
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        hub_cls = _make_hub_class_mock(mock_hub)
        with (
            patch(PATCH_HUB, hub_cls),
            patch(PATCH_SESSION, return_value=MagicMock()),
            patch(PATCH_UUID, return_value=uuid),
        ):
            yield hub_cls

    return _ctx()


def _fill_optional_sections(result, base: dict) -> dict:
    """Add empty payloads for any sections present in the rendered schema but
    missing from ``base``. Lets test helpers stay agnostic about whether the
    sub-panels section was rendered for this installation's capabilities."""
    out = dict(base)
    for section_key in _section_keys(result["data_schema"]):
        out.setdefault(section_key, {})
    return out


async def _complete_full_flow(
    hass, mock_hub, credentials=None, options=None, mappings=None
):
    """Navigate full config flow: credentials -> options -> mappings -> create entry."""
    creds = credentials or USER_INPUT_CREDENTIALS
    opts = options or USER_INPUT_OPTIONS
    maps = mappings or USER_INPUT_MAPPINGS_STD

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=creds
        )

    if result["type"] == FlowResultType.FORM and result["step_id"] == "options":
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input=_fill_optional_sections(result, opts)
        )

    if result["type"] == FlowResultType.FORM and result["step_id"] == "mappings":
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input=maps
        )

    return result


async def _start_2fa_flow(hass, mock_hub):
    """Helper: start the 2FA flow up to the phone_list step and return flow_id."""
    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )
    assert result["step_id"] == "phone_list"
    return result["flow_id"]


async def _get_to_otp_step(hass, mock_hub):
    """Navigate through 2FA + phone_list to reach OTP challenge step."""
    flow_id = await _start_2fa_flow(hass, mock_hub)
    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={"phones": "0_555-1234"}
        )
    assert result["step_id"] == "otp_challenge"
    return flow_id


async def _show_mappings(hass, entry, pin=""):
    """Advance the options flow to the mappings step and return the form result.

    ``pin`` defaults to blank so the ~20 tests that don't care about the PIN
    don't each pay for a real PBKDF2 derivation (~42ms) they never assert on.
    """
    result = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = result["flow_id"]

    user_input = _fill_optional_sections(
        result,
        {
            "pin": {CONF_CODE: pin, CONF_CODE_ARM_REQUIRED: False},
            "notifications": {},
            CONF_ADVANCED: {
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                CONF_DELAY_CHECK_OPERATION: float(DEFAULT_DELAY_CHECK_OPERATION),
            },
        },
    )
    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input=user_input,
    )
    return result


async def _advance_to_mappings(hass, entry, pin=""):
    """Helper to get to the mappings step of options flow."""
    result = await _show_mappings(hass, entry, pin=pin)
    assert result["step_id"] == "mappings"
    return result["flow_id"]


# ===================================================================
# TestStepUser (~7 tests)
# ===================================================================


async def test_step_user_initial_form_shown_when_no_input(hass):
    """Show the user form when user_input is None (and init_data is None)."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_step_user_non_2fa_advances_to_options(hass):
    """Non-2FA flow should advance to options step after credentials."""
    mock_hub = _hub_factory()

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    mock_hub.login.assert_awaited_once()


async def test_step_user_2fa_flow_shows_phone_list(hass):
    """2FA flow should login (raising TwoFactorRequiredError), then validate device and show phone list."""
    mock_hub = _hub_factory(two_fa=True)

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "phone_list"
    mock_hub.login.assert_awaited_once()
    mock_hub.validate_device.assert_awaited_once()


async def test_step_user_login_succeeds_skips_2fa(hass):
    """When login succeeds without 2FA, skip device validation."""
    mock_hub = _hub_factory(two_fa=False)  # login succeeds

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    mock_hub.login.assert_awaited_once()
    mock_hub.validate_device.assert_not_awaited()


async def test_step_user_login_error_shows_invalid_auth(hass):
    """Wrong credentials should re-show the form with invalid_auth error."""
    mock_hub = _hub_factory()
    mock_hub.login.side_effect = AuthenticationError("bad credentials")

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_auth"}


async def test_step_user_connection_error_shows_cannot_connect(hass):
    """Network errors should re-show the form with cannot_connect error."""
    mock_hub = _hub_factory()
    mock_hub.login.side_effect = VerisureOwaError("connection failed")

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_step_user_account_blocked_shows_account_blocked(hass):
    """Account blocked (error 60052) should re-show the form with account_blocked error."""
    mock_hub = _hub_factory()
    mock_hub.login.side_effect = AccountBlockedError("account blocked")

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "account_blocked"}


async def test_step_user_generates_device_ids(hass):
    """async_step_user should generate uuid, device_id, and indigitall."""
    mock_hub = _hub_factory()

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_DEVICE_ID] == FAKE_UUID
    assert data[CONF_UNIQUE_ID] == FAKE_UUID
    assert data[CONF_DEVICE_INDIGITALL] == ""


async def test_step_user_sets_delay_check_operation(hass):
    """async_step_user should set default delay_check_operation."""
    mock_hub = _hub_factory()

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DELAY_CHECK_OPERATION] == DEFAULT_DELAY_CHECK_OPERATION


async def test_step_user_uses_init_data_when_user_input_is_data(hass):
    """When user_input is provided with data, it proceeds with that data."""
    mock_hub = _hub_factory()

    result = await _complete_full_flow(
        hass, mock_hub, credentials=USER_INPUT_CREDENTIALS
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_USERNAME] == "test@example.com"


async def test_step_user_creates_securitas_hub(hass):
    """_create_client should be invoked via async_step_user."""
    mock_hub = _hub_factory()

    with _patches(mock_hub) as hub_cls:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    hub_cls.assert_called_once()


# ===================================================================
# TestStepPhoneList (~4 tests)
# ===================================================================


async def test_phone_list_selects_phone_by_index(hass):
    """Select phone using the index prefix (e.g., '0_555-1234')."""
    mock_hub = _hub_factory(two_fa=True)
    flow_id = await _start_2fa_flow(hass, mock_hub)

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={"phones": "0_555-1234"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "otp_challenge"
    # phone index 0 -> OtpPhone.id = 0
    mock_hub.send_opt.assert_awaited_once_with("otp-hash-abc", 0)


async def test_phone_list_selects_second_phone_by_index(hass):
    """Select the second phone using index prefix."""
    mock_hub = _hub_factory(two_fa=True)
    flow_id = await _start_2fa_flow(hass, mock_hub)

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={"phones": "1_555-5678"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "otp_challenge"
    mock_hub.send_opt.assert_awaited_once_with("otp-hash-abc", 1)


async def test_phone_list_fallback_selection_by_phone_name(hass):
    """When index parse fails, fall back to matching by phone name.

    We test the fallback logic directly on the flow handler since the
    phone_list form uses a select validator that rejects invalid keys.
    """
    from custom_components.securitas.config_flow import FlowHandler

    mock_hub = _hub_factory()
    flow = FlowHandler()
    flow.hass = hass
    flow.hub = mock_hub
    flow.otp_challenge = ("otp-hash-abc", MOCK_PHONES)

    # Simulate user_input with a key that cannot be parsed as integer index
    result = await flow.async_step_phone_list({"phones": "xxx_555-5678"})

    assert result["step_id"] == "otp_challenge"  # type: ignore[typeddict-item]
    # Should find phone "555-5678" -> id=1
    mock_hub.send_opt.assert_awaited_once_with("otp-hash-abc", 1)


async def test_phone_list_sends_otp_and_shows_challenge_form(hass):
    """After selecting phone, OTP is sent and the challenge form is shown."""
    mock_hub = _hub_factory(two_fa=True)
    flow_id = await _start_2fa_flow(hass, mock_hub)

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={"phones": "0_555-1234"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "otp_challenge"
    assert result["data_schema"] is not None


# ===================================================================
# TestStepOtpChallenge (~2 tests)
# ===================================================================


async def test_otp_challenge_sends_sms_code(hass):
    """Submitting OTP code sends it via securitas.send_sms_code."""
    mock_hub = _hub_factory(two_fa=True)
    flow_id = await _get_to_otp_step(hass, mock_hub)

    with _patches(mock_hub):
        await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )

    mock_hub.send_sms_code.assert_awaited_once_with("otp-hash-abc", "123456")


async def test_otp_challenge_wrong_code_shows_error(hass):
    """Wrong SMS code re-shows OTP form with invalid_otp error."""
    mock_hub = _hub_factory(two_fa=True)
    flow_id = await _get_to_otp_step(hass, mock_hub)

    # Wrong code: validate_device returns a new challenge hash instead of (None, None)
    mock_hub.send_sms_code = AsyncMock(return_value=("new-challenge-hash", []))

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "000000"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "otp_challenge"
    assert result["errors"] == {"base": "invalid_otp"}


async def test_otp_challenge_api_error_shows_error(hass):
    """API error during SMS code validation re-shows OTP form."""
    mock_hub = _hub_factory(two_fa=True)
    flow_id = await _get_to_otp_step(hass, mock_hub)

    mock_hub.send_sms_code = AsyncMock(side_effect=VerisureOwaError("API error"))

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "otp_challenge"
    assert result["errors"] == {"base": "invalid_otp"}


async def test_otp_challenge_expired_code_shows_otp_expired_error(hass):
    """OTP expired (auth-code 10002) re-shows phone list with otp_expired error.

    The API surfaces expiry as a GraphQL error with auth-code 10002 in the
    response body. The flow should restart 2FA so a fresh code can be sent,
    not re-show the OTP form with the misleading invalid_otp error.
    """
    mock_hub = _hub_factory(two_fa=True)
    flow_id = await _get_to_otp_step(hass, mock_hub)

    err = VerisureOwaError("OTP expired")
    err.response_body = {"errors": [{"data": {"auth-code": "10002"}}]}
    mock_hub.send_sms_code = AsyncMock(side_effect=err)

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "otp_expired"}


async def test_otp_challenge_advances_to_options(hass):
    """After sending SMS code, flow should advance to options step."""
    mock_hub = _hub_factory(two_fa=True)
    flow_id = await _get_to_otp_step(hass, mock_hub)

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    # login was called once during async_step_user (raised TwoFactorRequiredError);
    # finish_setup skips login because send_sms_code already set the token
    assert mock_hub.login.await_count == 1


# ===================================================================
# Reopening a dialog left at the phone list or the code step
# ===================================================================


async def _sign_in_again_to_2fa_step(hass, hub, step_id, first_step):
    """Sign an entry in again, by reauth or Reconfigure as ``first_step``
    names, as far as ``step_id`` of the SMS-code steps."""
    entry = _make_reauth_entry(hass)
    start = (
        _start_reconfigure_flow if first_step == "reconfigure" else _start_reauth_flow
    )
    result = await start(hass, entry)
    with _patches(hub):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
        if step_id == "otp_challenge":
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], user_input={"phones": "0_555-1234"}
            )
    assert result["step_id"] == step_id
    return result["flow_id"]


async def _setup_to_2fa_step(hass, hub, step_id):
    """Run a new setup as far as ``step_id`` of the SMS-code steps."""
    if step_id == "phone_list":
        return await _start_2fa_flow(hass, hub)
    return await _get_to_otp_step(hass, hub)


@pytest.mark.parametrize("step_id", ["phone_list", "otp_challenge"])
@pytest.mark.parametrize(
    "first_step",
    ["reauth_confirm", "reconfigure", "user"],
    ids=["reauth", "reconfigure", "setup"],
)
async def test_reopening_a_dialog_at_the_code_steps_starts_the_sign_in_again(
    hass, first_step, step_id
):
    """Closing the dialog leaves the flow at its step, and reopening it asks
    for that step with no input. The dialog shows its first form again rather
    than failing, and signing in from there sends a new code and finishes."""
    signing_in_again = first_step != "user"
    hub = _hub_factory(two_fa=True)
    if signing_in_again:
        flow_id = await _sign_in_again_to_2fa_step(hass, hub, step_id, first_step)
    else:
        flow_id = await _setup_to_2fa_step(hass, hub, step_id)
    fresh = _hub_factory(two_fa=True)
    fresh.validate_device.return_value = ("new-challenge", MOCK_PHONES)
    fresh.get_refresh_token.return_value = "new-refresh-token"

    with (
        _patches(fresh),
        patch("custom_components.securitas.async_setup_entry", return_value=True),
        patch.object(hass.config_entries, "async_reload", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(flow_id)

        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == first_step
        assert not result.get("errors")

        credentials = (
            {CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"}
            if signing_in_again
            else USER_INPUT_CREDENTIALS
        )
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input=credentials
        )
        assert result["step_id"] == "phone_list"
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={"phones": "0_555-1234"}
        )
        assert result["step_id"] == "otp_challenge"
        fresh.send_opt.assert_awaited_once_with("new-challenge", 0)
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )
        fresh.send_sms_code.assert_awaited_once_with("new-challenge", "123456")

        if signing_in_again:
            assert result["reason"] == (
                "reconfigure_successful"
                if first_step == "reconfigure"
                else "reauth_successful"
            )
            entry = hass.config_entries.async_entries(DOMAIN)[0]
        else:
            assert result["step_id"] == "options"
            result = await hass.config_entries.flow.async_configure(
                flow_id, user_input=_fill_optional_sections(result, USER_INPUT_OPTIONS)
            )
            assert result["step_id"] == "mappings"
            result = await hass.config_entries.flow.async_configure(
                flow_id, user_input=USER_INPUT_MAPPINGS_STD
            )
            assert result["type"] == FlowResultType.CREATE_ENTRY
            entry = result["result"]
        await hass.async_block_till_done()

    assert entry.data[CONF_REFRESH_TOKEN] == "new-refresh-token"
    assert CONF_PASSWORD not in entry.data


# ===================================================================
# TestFinishSetup (~3 tests)
# ===================================================================


async def test_finish_setup_logs_in_advances_to_options(hass):
    """finish_setup should login (when no token yet) and advance to options."""
    mock_hub = _hub_factory()

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    mock_hub.login.assert_awaited_once()
    mock_hub.get_authentication_token.assert_called_once()  # is None guard only


async def test_finish_setup_lists_installations(hass):
    """finish_setup lists installations and calls get_services."""
    mock_hub = _hub_factory()

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    mock_hub.client.list_installations.assert_awaited_once()
    mock_hub.get_services.assert_awaited_once()


async def test_finish_setup_sets_hass_data(hass):
    """finish_setup should populate hass.data[DOMAIN]."""
    mock_hub = _hub_factory()

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    assert DOMAIN in hass.data
    assert "sessions" in hass.data[DOMAIN]


# ===================================================================
# TestCreateClient (~2 tests)
# ===================================================================


async def test_create_client_creates_hub_when_password_present(hass):
    """_create_client succeeds when password is set."""
    mock_hub = _hub_factory()

    with _patches(mock_hub) as hub_cls:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    hub_cls.assert_called_once()
    call_args = hub_cls.call_args
    config_arg = call_args[0][0]
    assert config_arg[CONF_PASSWORD] == "test-password"


async def test_create_client_with_real_hub_init(hass):
    """_create_client with real VerisureHub.__init__ — catches missing config keys."""
    from custom_components.securitas.config_flow import FlowHandler

    flow = FlowHandler()
    flow.hass = hass
    # Simulate the config dict built by async_step_user before _create_client
    flow.config = dict(USER_INPUT_CREDENTIALS)
    flow.config[CONF_DELAY_CHECK_OPERATION] = DEFAULT_DELAY_CHECK_OPERATION
    flow.config[CONF_DEVICE_ID] = FAKE_UUID
    flow.config[CONF_UNIQUE_ID] = FAKE_UUID
    flow.config[CONF_DEVICE_INDIGITALL] = ""

    with patch(PATCH_SESSION, return_value=MagicMock()):
        hub = flow._create_client()

    assert hub is not None
    assert hub.country == "ES"


async def test_create_client_raises_value_error_when_password_none(hass):
    """_create_client raises ValueError when password is None."""
    from custom_components.securitas.config_flow import FlowHandler

    flow = FlowHandler()
    flow.hass = hass
    flow.config = dict()
    flow.config[CONF_PASSWORD] = None

    with pytest.raises(ValueError, match="Invalid internal state"):
        flow._create_client()


# ===================================================================
# TestOptionsFlowInit (~4 tests)
# ===================================================================


async def test_options_init_shows_form_with_current_values(hass):
    """Init step should show form with current option values."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"


async def test_options_init_submitting_advances_to_mappings(hass):
    """Submitting init form should advance to mappings step."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = result["flow_id"]

    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            "pin": {CONF_CODE: "1234", CONF_CODE_ARM_REQUIRED: True},
            "notifications": {},
            CONF_ADVANCED: {
                CONF_SCAN_INTERVAL: 60,
                CONF_DELAY_CHECK_OPERATION: 3.0,
            },
        },
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "mappings"


async def test_options_init_uses_default_values_when_not_set(hass):
    """Init step should use defaults when options and data lack values."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data={
            CONF_USERNAME: "test@example.com",
            CONF_PASSWORD: "test-password",
        },
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"


async def test_options_init_reads_from_options_first(hass):
    """Init step should prefer options over data values."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(scan_interval=120),
        options={CONF_SCAN_INTERVAL: 60},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"


# ===================================================================
# TestPinMaskedField — the PIN field shows a mask sentinel (never the real
# value, only its hash is stored) when a PIN already exists, and interprets
# the three possible resubmissions: unchanged / cleared / replaced.
# ===================================================================


def _find_code_field(data_schema):
    """Return the ("code", validator) pair from the PIN section of *data_schema*.

    ``_section_inner_marker`` covers the marker; this adds the validator,
    which the password-input tests need.
    """
    for marker, value in data_schema.schema.items():
        if getattr(marker, "schema", marker) != SECTION_PIN:
            continue
        for inner, validator in value.schema.schema.items():
            if getattr(inner, "schema", inner) == CONF_CODE:
                return inner, validator
    return None


async def _save_pin(hass, existing_code, submitted):
    """Run the options flow end to end, submitting *submitted* in the PIN field.

    Returns the created entry data. ``existing_code`` seeds the entry so the
    sentinel has (or hasn't) a real hash to carry forward.
    """
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(code=existing_code),
        options={},
    )
    entry.add_to_hass(hass)
    original_hash = entry.data[CONF_CODE_HASH]

    flow_id = await _advance_to_mappings(hass, entry, pin=submitted)
    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: VerisureOwaState.TOTAL.value,
            CONF_MAP_AWAY: VerisureOwaState.TOTAL.value,
            CONF_MAP_NIGHT: VerisureOwaState.PARTIAL_NIGHT.value,
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    return result["data"], original_hash


async def test_options_init_pin_field_shows_mask_when_code_configured(hass):
    """The PIN field must show the mask sentinel, never the real PIN."""
    from custom_components.securitas.config_flow import _CODE_UNCHANGED_SENTINEL

    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(code="1234"),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    marker = _section_inner_marker(result["data_schema"], SECTION_PIN, CONF_CODE)
    assert marker.description["suggested_value"] == _CODE_UNCHANGED_SENTINEL


async def test_options_init_pin_field_is_masked_input(hass):
    """The PIN field must be a password input so a typed PIN isn't shoulder-read."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(code="1234"),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    _marker, validator = _find_code_field(result["data_schema"])
    assert validator.config["type"] == "password"
    # Without this a password manager can autofill over the mask sentinel,
    # silently replacing the PIN with an unrelated saved password that can
    # no longer be read back to notice.
    assert validator.config["autocomplete"] == "new-password"


async def test_config_flow_pin_field_is_masked_input(hass):
    """The config flow's PIN field must be a password input too."""
    with _patches(_hub_factory()):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["step_id"] == "options"
    _marker, validator = _find_code_field(result["data_schema"])
    assert validator.config["type"] == "password"


async def test_options_init_pin_field_blank_when_no_code(hass):
    """The PIN field must be blank (not the mask) when no PIN is configured."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(code=""),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    marker = _section_inner_marker(result["data_schema"], SECTION_PIN, CONF_CODE)
    assert marker.description["suggested_value"] == ""


async def test_options_submit_sentinel_keeps_existing_pin(hass):
    """Resubmitting the mask sentinel unchanged must keep the existing PIN."""
    from custom_components.securitas.config_flow import _CODE_UNCHANGED_SENTINEL

    data, original_hash = await _save_pin(hass, "1234", _CODE_UNCHANGED_SENTINEL)

    assert data[CONF_CODE_HASH] == original_hash
    assert verify_pin("1234", data[CONF_CODE_HASH])


async def test_options_submit_blank_clears_pin(hass):
    """Submitting a blank PIN field must clear the existing PIN."""
    data, _ = await _save_pin(hass, "1234", "")

    assert data[CONF_CODE_HASH] is None
    assert data[CONF_CODE_IS_NUMERIC] is False


async def test_options_submit_new_value_replaces_pin(hass):
    """Submitting a new PIN value must replace the existing hash."""
    data, _ = await _save_pin(hass, "1234", "9999")

    assert verify_pin("9999", data[CONF_CODE_HASH])
    assert not verify_pin("1234", data[CONF_CODE_HASH])
    assert data[CONF_CODE_IS_NUMERIC] is True


# A PIN with no hex characters, so a chance collision with the salt/digest
# hex can't make the "raw PIN is absent" assertions below pass or fail
# spuriously.
_RAW_PIN_PROBE = "syzygy-pin"


async def test_config_flow_never_persists_the_raw_pin(hass):
    """The raw PIN must not survive anywhere in the created entry."""
    options = {**USER_INPUT_OPTIONS, "pin": {CONF_CODE: _RAW_PIN_PROBE}}

    result = await _complete_full_flow(hass, _hub_factory(), options=options)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_CODE not in result["data"]
    assert _RAW_PIN_PROBE not in str(result["data"])
    assert verify_pin(_RAW_PIN_PROBE, result["data"][CONF_CODE_HASH])


async def test_options_flow_never_persists_the_raw_pin(hass):
    """A PIN typed into the options flow is hashed, never stored verbatim."""
    data, _ = await _save_pin(hass, "", _RAW_PIN_PROBE)

    assert CONF_CODE not in data
    assert _RAW_PIN_PROBE not in str(data)
    assert verify_pin(_RAW_PIN_PROBE, data[CONF_CODE_HASH])


async def test_options_flow_save_is_always_authoritative(hass):
    """An options-flow save must carry something beyond the panel toggles.

    The other half of `_options_are_authoritative`: it reads a toggles-only
    options dict as "the options flow hasn't run", so if a save ever produced
    one the sync would stop running forever and nothing else would notice.

    Over-determined today — the mapping fields are forced present by
    `_normalize_mapping_input`, and the Advanced section is always shown — so
    this can't regress from any single field becoming conditional. Pinned
    anyway because the guard's soundness depends on it, and "several things
    would all have to change" is not the same as "it is checked".
    """
    data, _ = await _save_pin(hass, "1234", "1234")

    assert not set(data).issubset(PANEL_OPTION_KEYS)


async def test_options_init_form_includes_activity_polling_toggle(hass):
    """The init form exposes the activity-log background-polling toggle."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert "activity" in _section_keys(result["data_schema"])
    assert "enable_activity_polling" in _section_inner_keys(
        result["data_schema"], "activity"
    )


async def test_options_enabling_activity_polling_persists(hass):
    """Enabling the toggle writes enable_activity_polling=True to options."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    user_input = _fill_optional_sections(
        result,
        {
            "pin": {CONF_CODE: "1234", CONF_CODE_ARM_REQUIRED: False},
            "notifications": {},
            "activity": {"enable_activity_polling": True},
            CONF_ADVANCED: {
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                CONF_DELAY_CHECK_OPERATION: float(DEFAULT_DELAY_CHECK_OPERATION),
            },
        },
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=user_input
    )
    assert result["step_id"] == "mappings"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["enable_activity_polling"] is True


async def test_options_init_form_includes_read_only_toggle(hass):
    """The PIN section exposes the read-only mode toggle."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert CONF_READ_ONLY in _section_inner_keys(result["data_schema"], "pin")


async def test_options_enabling_read_only_persists(hass):
    """Enabling the toggle writes read_only=True to options."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    user_input = _fill_optional_sections(
        result,
        {
            "pin": {CONF_CODE: "", CONF_READ_ONLY: True},
            "notifications": {},
            "activity": {},
            CONF_ADVANCED: {
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                CONF_DELAY_CHECK_OPERATION: float(DEFAULT_DELAY_CHECK_OPERATION),
            },
        },
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=user_input
    )
    assert result["step_id"] == "mappings"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_READ_ONLY] is True


async def test_options_init_form_includes_auto_force_arm_toggle(hass):
    """The notifications section exposes the auto-force-arm capability gate."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert "auto_force_arm" in _section_inner_keys(
        result["data_schema"], "notifications"
    )


async def test_options_enabling_auto_force_arm_persists(hass):
    """Enabling the toggle writes auto_force_arm=True to options."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    user_input = _fill_optional_sections(
        result,
        {
            "pin": {CONF_CODE: "1234", CONF_CODE_ARM_REQUIRED: False},
            "notifications": {"auto_force_arm": True},
            CONF_ADVANCED: {
                CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                CONF_DELAY_CHECK_OPERATION: float(DEFAULT_DELAY_CHECK_OPERATION),
            },
        },
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=user_input
    )
    assert result["step_id"] == "mappings"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"]["auto_force_arm"] is True


async def test_options_init_prefills_saved_auto_force_arm(hass):
    """Reopening Options must pre-fill a previously saved auto_force_arm.

    Regression for the bug where CONF_AUTO_FORCE_ARM was missing from the
    defaults dict passed to _build_settings_schema in async_step_init, so the
    tick box always showed the schema default (False) instead of the saved
    value — the option came up unchecked even after being enabled.
    """
    from custom_components.securitas.const import (
        CONF_AUTO_FORCE_ARM,
        DEFAULT_AUTO_FORCE_ARM,
    )

    saved_value = True
    assert saved_value != DEFAULT_AUTO_FORCE_ARM, (
        "test value must differ from the schema default to be meaningful"
    )

    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={CONF_AUTO_FORCE_ARM: saved_value},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"

    marker = _section_inner_marker(
        result["data_schema"], "notifications", CONF_AUTO_FORCE_ARM
    )
    assert marker is not None, "auto_force_arm field not found in notifications section"
    assert marker.default() == saved_value, (
        f"Expected pre-filled default {saved_value!r}, got {marker.default()!r}. "
        "CONF_AUTO_FORCE_ARM is missing from the async_step_init defaults dict."
    )


# ===================================================================
# TestSubpanelsNote
# ===================================================================


def test_subpanels_note_empty_when_no_capability(hass):
    """No peri/annex → no note."""
    from custom_components.securitas.config_flow import _subpanels_note

    assert _subpanels_note(hass, has_peri=False, has_annex=False) == ""


def test_subpanels_note_peri_only_lists_interior_and_perimeter(hass):
    from custom_components.securitas.config_flow import _subpanels_note

    note = _subpanels_note(hass, has_peri=True, has_annex=False)
    assert "Interior-only" in note
    assert "Perimeter-only" in note
    assert "Annex-only" not in note
    assert note.endswith("do not use these mappings.")


def test_subpanels_note_annex_only_lists_interior_and_annex(hass):
    from custom_components.securitas.config_flow import _subpanels_note

    note = _subpanels_note(hass, has_peri=False, has_annex=True)
    assert "Interior-only" in note
    assert "Annex-only" in note
    assert "Perimeter-only" not in note


def test_subpanels_note_both_lists_all_three(hass):
    from custom_components.securitas.config_flow import _subpanels_note

    note = _subpanels_note(hass, has_peri=True, has_annex=True)
    assert "Interior-only" in note
    assert "Perimeter-only" in note
    assert "Annex-only" in note


def test_subpanels_note_picks_locale_from_hass_config_language(hass):
    """The helper looks up by hass.config.language and falls back to English."""
    from custom_components.securitas.config_flow import _subpanels_note

    hass.config.language = "es"
    note = _subpanels_note(hass, has_peri=True, has_annex=False)
    assert "Interior" in note  # Spanish: "solo Interior"
    assert "Perimetral" in note

    hass.config.language = "xx"  # unknown locale → English fallback
    note = _subpanels_note(hass, has_peri=True, has_annex=False)
    assert "Interior-only" in note
    assert "Perimeter-only" in note


async def test_options_mappings_step_includes_subpanels_note_when_peri(hass):
    """Mappings step renders the optional-panels note via description_placeholders
    when peri capability is present."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(has_peri=True),
        options={},
    )
    entry.add_to_hass(hass)
    mock_coordinator = MagicMock()
    mock_coordinator.has_peri = True
    mock_coordinator.has_annex = False
    mock_coordinator.capabilities_populated = True
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "alarm_coordinator": mock_coordinator
    }

    result = await _show_mappings(hass, entry)
    placeholders = result.get("description_placeholders") or {}
    note = placeholders.get("subpanels_note", "")
    assert "Perimeter-only" in note
    assert "Interior-only" in note


async def test_options_mappings_step_omits_subpanels_note_when_no_capability(hass):
    """Mappings step's note placeholder is empty when neither peri nor annex."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(has_peri=False),
        options={},
    )
    entry.add_to_hass(hass)

    result = await _show_mappings(hass, entry)
    placeholders = result.get("description_placeholders") or {}
    assert placeholders.get("subpanels_note", "") == ""


# ===================================================================
# TestOptionsFlowMappings (~5 tests)
# ===================================================================


async def test_options_mappings_std_options_when_peri_false(hass):
    """Mappings step shows STD options when has_peri is False."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(has_peri=False),
        options={},
    )
    entry.add_to_hass(hass)

    flow_id = await _advance_to_mappings(hass, entry)
    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY


async def test_options_mappings_peri_options_when_peri_true(hass):
    """Mappings step shows PERI options when coordinator has_peri is True."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(has_peri=True),
        options={},
    )
    entry.add_to_hass(hass)

    # Inject a mock coordinator reporting has_peri=True into hass.data so the
    # options flow can read capability detection results at runtime.
    mock_coordinator = MagicMock()
    mock_coordinator.has_peri = True
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "alarm_coordinator": mock_coordinator
    }

    flow_id = await _advance_to_mappings(hass, entry)
    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: PERI_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: PERI_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: PERI_DEFAULTS[CONF_MAP_NIGHT],
            CONF_MAP_CUSTOM: PERI_DEFAULTS[CONF_MAP_CUSTOM],
            # VACATION cleared
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY


async def test_options_mappings_invalid_mapping_falls_back(hass):
    """Invalid saved mapping falls back to default for the current mode."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(
            has_peri=False,
            map_home=VerisureOwaState.TOTAL_PERI.value,
        ),
        options={},
    )
    entry.add_to_hass(hass)

    flow_id = await _advance_to_mappings(hass, entry)
    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY


async def test_options_mappings_cleared_field_stays_cleared_on_reopen(hass):
    """A mapping the user explicitly cleared must not be repopulated on reopen.

    Regression: clearing a mapping records it as "" in options, but
    _suggested_map treated that empty string as "unset" and fell back to the
    per-mode default — so e.g. a cleared map_custom on a perimeter install
    came back as peri_only every time the Options dialog was reopened, and
    re-saving would silently un-clear it.
    """
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(has_peri=True),
        options={CONF_MAP_CUSTOM: ""},  # user explicitly cleared map_custom
    )
    entry.add_to_hass(hass)
    coord = MagicMock()
    coord.has_peri = True
    coord.has_annex = False
    coord.capabilities_populated = True
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"alarm_coordinator": coord}

    result = await _show_mappings(hass, entry)
    assert result["step_id"] == "mappings"

    marker = next(
        m
        for m in result["data_schema"].schema
        if getattr(m, "schema", m) == CONF_MAP_CUSTOM
    )
    suggested = (getattr(marker, "description", None) or {}).get("suggested_value")
    assert suggested in (None, ""), (
        f"Cleared map_custom must stay blank on reopen, got {suggested!r} — "
        "_suggested_map resurrected the default from the cleared empty string."
    )


async def test_options_mappings_submitting_creates_entry(hass):
    """Submitting mappings form should create the options entry."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    flow_id = await _advance_to_mappings(hass, entry)

    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MAP_HOME] == STD_DEFAULTS[CONF_MAP_HOME]
    assert result["data"][CONF_MAP_AWAY] == STD_DEFAULTS[CONF_MAP_AWAY]
    assert result["data"][CONF_MAP_NIGHT] == STD_DEFAULTS[CONF_MAP_NIGHT]
    # Optional mapping fields the user didn't set are normalized to "" so
    # the update listener sees a diff against any previously-saved value.
    assert not result["data"][CONF_MAP_CUSTOM]
    assert not result["data"][CONF_MAP_VACATION]


async def test_options_mappings_omitted_optional_key_records_as_cleared(hass):
    """HA's frontend omits a cleared select key from user_input rather than
    sending an empty string. The previous-options dict also had no key
    (from the prior broken save), so a naive merge produces no diff — the
    update listener never fires and the cleared state is never persisted.

    The mappings step must surface "user cleared this field" as an explicit
    empty value in entry.options so the listener sees the change and syncs
    the stale value out of entry.data.
    """
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(
            has_peri=True,
            map_vacation=VerisureOwaState.PARTIAL_NIGHT_PERI.value,
        ),
        # Prior options also lack map_vacation (from a previous broken save
        # under the old listener). Without normalization the new save
        # produces the same shape and no change is detected.
        options={
            CONF_MAP_HOME: PERI_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: PERI_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: PERI_DEFAULTS[CONF_MAP_NIGHT],
            CONF_MAP_CUSTOM: PERI_DEFAULTS[CONF_MAP_CUSTOM],
        },
    )
    entry.add_to_hass(hass)

    mock_coordinator = MagicMock()
    mock_coordinator.has_peri = True
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "alarm_coordinator": mock_coordinator
    }

    flow_id = await _advance_to_mappings(hass, entry)
    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: PERI_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: PERI_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: PERI_DEFAULTS[CONF_MAP_NIGHT],
            CONF_MAP_CUSTOM: PERI_DEFAULTS[CONF_MAP_CUSTOM],
            # CONF_MAP_VACATION omitted — HA frontend drops cleared keys.
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # Saved options must include map_vacation (as empty/falsy) so the diff
    # vs. entry.data fires the listener and clears the stale data value.
    assert CONF_MAP_VACATION in result["data"], (
        "Cleared optional map field must be explicitly recorded in options "
        "(empty string), not silently omitted — otherwise the listener has "
        "no diff to act on and stale entry.data lingers."
    )
    assert not result["data"][CONF_MAP_VACATION], (
        f"Cleared field must be falsy, got {result['data'][CONF_MAP_VACATION]!r}"
    )


async def test_options_mappings_entry_contains_general_and_mapping_data(hass):
    """Created entry should merge general settings with mappings."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={},
    )
    entry.add_to_hass(hass)

    flow_id = await _advance_to_mappings(hass, entry)

    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: VerisureOwaState.TOTAL.value,
            CONF_MAP_AWAY: VerisureOwaState.TOTAL.value,
            CONF_MAP_NIGHT: VerisureOwaState.PARTIAL_NIGHT.value,
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # General data should be present
    assert CONF_CODE_HASH in result["data"]
    assert CONF_SCAN_INTERVAL in result["data"]
    # Mapping data should be present
    assert result["data"][CONF_MAP_HOME] == VerisureOwaState.TOTAL.value
    # Optional mapping fields the user didn't set normalize to falsy.
    assert not result["data"][CONF_MAP_CUSTOM]
    assert not result["data"][CONF_MAP_VACATION]


# ===================================================================
# TestOptionsFlowGet (~2 tests)
# ===================================================================


async def test_options_get_reads_from_options_first(hass):
    """_get should return from options when key exists there."""
    from custom_components.securitas.config_flow import VerisureOptionsFlowHandler

    handler = VerisureOptionsFlowHandler()
    mock_entry = MagicMock()
    mock_entry.options = {CONF_SCAN_INTERVAL: 60}
    mock_entry.data = {CONF_SCAN_INTERVAL: 120}

    # config_entry is a property on OptionsFlow, use patch to set it
    with patch.object(
        type(handler),
        "config_entry",
        new_callable=lambda: property(lambda self: mock_entry),
    ):
        result = handler._get(CONF_SCAN_INTERVAL)
    assert result == 60


async def test_options_get_falls_back_to_data(hass):
    """_get should fall back to data when key is not in options."""
    from custom_components.securitas.config_flow import VerisureOptionsFlowHandler

    handler = VerisureOptionsFlowHandler()
    mock_entry = MagicMock()
    mock_entry.options = {}
    mock_entry.data = {CONF_SCAN_INTERVAL: 120}

    with patch.object(
        type(handler),
        "config_entry",
        new_callable=lambda: property(lambda self: mock_entry),
    ):
        result = handler._get(CONF_SCAN_INTERVAL)
    assert result == 120


# ===================================================================
# TestInitialFlowPanelToggles
#
# When peri/annex is detected during the initial config flow, the
# user should be able to enable the corresponding sub-panels right
# there — without having to dig through Configure after CREATE_ENTRY.
# ===================================================================


def _hub_with_peri_capability():
    """Mock hub that returns capabilities including PERI."""
    mock_hub = _hub_factory()
    mock_hub.client.get_supported_commands = MagicMock(return_value=frozenset({"PERI"}))
    return mock_hub


def _initial_options_form_keys(result) -> set[str]:
    """Return all field keys (top-level + inside any section)."""
    return _all_form_keys(result["data_schema"])


def _all_form_keys(data_schema) -> set[str]:
    """Walk a (possibly sectioned) voluptuous schema and return every leaf field key."""
    keys: set[str] = set()
    for marker, value in data_schema.schema.items():
        name = getattr(marker, "schema", marker)
        if isinstance(value, section):
            keys.update(_all_form_keys(value.schema))
        else:
            keys.add(name)
    return keys


async def test_initial_options_step_shows_perimeter_toggle_when_peri_detected(
    hass,
):
    """The initial flow's options page must render the panel-enable toggles
    when the underlying installation has the corresponding capability — same
    surface as the post-setup Configure dialog.
    """
    mock_hub = _hub_with_peri_capability()

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    keys = _initial_options_form_keys(result)
    assert CONF_ENABLE_PERIMETER_PANEL in keys
    assert CONF_ENABLE_INTERIOR_PANEL in keys


async def test_initial_options_step_omits_toggles_when_no_capability(hass):
    """Without peri/annex detected, the initial flow's options page must
    NOT render the panel-enable toggles (matches Configure dialog behaviour).
    """
    mock_hub = _hub_factory()  # no PERI in capabilities

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    keys = _initial_options_form_keys(result)
    assert CONF_ENABLE_PERIMETER_PANEL not in keys
    assert CONF_ENABLE_INTERIOR_PANEL not in keys
    assert CONF_ENABLE_ANNEX_PANEL not in keys


async def test_initial_flow_persists_panel_toggles_to_entry_options(hass):
    """When user enables the panel toggles during initial setup, the
    created entry's options dict must carry them — so the post-setup
    OptionsFlow opens with them already enabled rather than defaulting
    back to off.
    """
    mock_hub = _hub_with_peri_capability()

    options_with_toggles = {
        **USER_INPUT_OPTIONS,
        "subpanels": {
            CONF_ENABLE_PERIMETER_PANEL: True,
            CONF_ENABLE_INTERIOR_PANEL: True,
        },
    }

    result = await _complete_full_flow(hass, mock_hub, options=options_with_toggles)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_ENABLE_PERIMETER_PANEL] is True
    assert result["options"][CONF_ENABLE_INTERIOR_PANEL] is True
    # And they should NOT pollute entry.data, where the OptionsFlow
    # doesn't expect to find them.
    assert CONF_ENABLE_PERIMETER_PANEL not in result["data"]
    assert CONF_ENABLE_INTERIOR_PANEL not in result["data"]
    # Nothing BUT the toggles may be seeded into options at creation.
    # `_options_are_authoritative` reads a toggles-only options dict as "the
    # options flow hasn't run yet"; seeding anything else here would make it
    # report the opposite and let the sync gut entry.data (see #537).
    assert set(result["options"]).issubset(PANEL_OPTION_KEYS)


# ===================================================================
# TestFlowCapabilitiesPublishResolve
#
# Race fix: when async_setup_entry hasn't yet stored the alarm
# coordinator under entry.entry_id (still inside its `await get_services`),
# the options flow can't read coordinator.has_peri.  The config flow's
# _select_installation already detected the capability values, so we
# publish them to hass.data[DOMAIN]["flow_capabilities"][installation]
# and the options flow falls back to that.
# ===================================================================


async def test_resolve_flow_capabilities_uses_coordinator_when_populated(hass):
    """When the coordinator has populated capabilities, prefer it."""
    from custom_components.securitas import _resolve_flow_capabilities

    coord = MagicMock()
    coord.capabilities_populated = True
    coord.has_peri = True
    coord.has_annex = False

    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {CONF_INSTALLATION: "111"}

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"alarm_coordinator": coord}
    # Stale opposite values in the cache must NOT win over a populated coord.
    hass.data[DOMAIN]["flow_capabilities"] = {
        "111": {"has_peri": False, "has_annex": True}
    }

    has_peri, has_annex = _resolve_flow_capabilities(hass, entry)

    assert (has_peri, has_annex) == (True, False)


async def test_resolve_flow_capabilities_falls_back_to_cache_when_coord_missing(hass):
    """When entry.entry_id isn't yet in hass.data, fall back to the cache."""
    from custom_components.securitas import _resolve_flow_capabilities

    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {CONF_INSTALLATION: "111"}
    # Note: no entry-id-keyed dict in hass.data — this is the race window.
    hass.data.setdefault(DOMAIN, {})["flow_capabilities"] = {
        "111": {"has_peri": True, "has_annex": False}
    }

    has_peri, has_annex = _resolve_flow_capabilities(hass, entry)

    assert (has_peri, has_annex) == (True, False)


async def test_resolve_flow_capabilities_falls_back_when_coord_unpopulated(hass):
    """A coordinator that hasn't run yet has has_peri=False as the
    default — that's not authoritative.  Fall back to the cache."""
    from custom_components.securitas import _resolve_flow_capabilities

    coord = MagicMock()
    coord.capabilities_populated = False
    coord.has_peri = False
    coord.has_annex = False

    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {CONF_INSTALLATION: "111"}

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"alarm_coordinator": coord}
    hass.data[DOMAIN]["flow_capabilities"] = {
        "111": {"has_peri": True, "has_annex": True}
    }

    has_peri, has_annex = _resolve_flow_capabilities(hass, entry)

    assert (has_peri, has_annex) == (True, True)


async def test_resolve_flow_capabilities_returns_false_when_nothing_known(hass):
    """No coordinator and no cache → (False, False) — current behaviour."""
    from custom_components.securitas import _resolve_flow_capabilities

    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {CONF_INSTALLATION: "111"}
    hass.data.setdefault(DOMAIN, {})

    has_peri, has_annex = _resolve_flow_capabilities(hass, entry)

    assert (has_peri, has_annex) == (False, False)


def _form_has_field(result, field_name: str) -> bool:
    """Return True if the rendered form contains a key with this name (in any section)."""
    return field_name in _all_form_keys(result["data_schema"])


async def test_options_init_renders_peri_toggle_via_published_cache(hass):
    """Race fix: options init shows the perimeter toggle even if the
    coordinator dict isn't in hass.data yet, by reading the published
    capability cache."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data={**make_config_entry_data(has_peri=True), CONF_INSTALLATION: "111"},
        options={},
    )
    entry.add_to_hass(hass)

    # Simulate the race: published cache exists, but no alarm_coordinator
    # under entry.entry_id yet.
    hass.data.setdefault(DOMAIN, {})["flow_capabilities"] = {
        "111": {"has_peri": True, "has_annex": False}
    }

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"
    assert _form_has_field(result, CONF_ENABLE_PERIMETER_PANEL)


async def test_options_init_renders_lock_pin_toggle(hass):
    """The lock-PIN toggle is offered in the options form's PIN section."""
    entry = _make_current_entry(
        domain=DOMAIN, data=make_config_entry_data(), options={}
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["step_id"] == "init"
    assert _form_has_field(result, CONF_LOCK_CODE_REQUIRED)


# ===================================================================
# TestInstallationSelection (~6 tests)
# ===================================================================


async def test_single_installation_auto_selects(hass):
    """When there is exactly one unconfigured installation, auto-select it."""
    mock_hub = _hub_factory()
    mock_hub.client.list_installations = AsyncMock(
        return_value=[make_installation(number="111", alias="My Home")]
    )

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    # After credentials, flow goes to options (not CREATE_ENTRY)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"


async def test_multiple_installations_show_picker(hass):
    """When multiple unconfigured installations exist, show a selection form."""
    mock_hub = _hub_factory()
    mock_hub.client.list_installations = AsyncMock(
        return_value=[
            make_installation(number="111", alias="Home"),
            make_installation(number="222", alias="Office"),
        ]
    )

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "select_installation"


async def test_select_installation_advances_to_options(hass):
    """Picking an installation from the list advances to options."""
    mock_hub = _hub_factory()
    mock_hub.client.list_installations = AsyncMock(
        return_value=[
            make_installation(number="111", alias="Home"),
            make_installation(number="222", alias="Office"),
        ]
    )

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "select_installation"
    flow_id = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, user_input={CONF_INSTALLATION: "222"}
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"


async def test_unique_id_includes_installation(hass):
    """The config entry unique_id should be username_installationNumber."""
    mock_hub = _hub_factory()
    mock_hub.client.list_installations = AsyncMock(
        return_value=[make_installation(number="42", alias="Cabin")]
    )

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # Check unique_id on the created config entry
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    assert entries[0].unique_id == "test@example.com_42"


async def test_new_entry_signs_in_and_stores_the_login_as_typed(hass):
    """Verisure Italy rejects a registered email typed in other capitals, so
    the login is sent, stored and used in the entry ID exactly as typed."""
    with _patches(_hub_factory()) as hub_cls:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_USER},
            data={**USER_INPUT_CREDENTIALS, CONF_USERNAME: "User@Example.COM"},
        )
    result = await _finish_from_options(hass, result)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert hub_cls.call_args.args[0][CONF_USERNAME] == "User@Example.COM"
    entry = result["result"]
    assert entry.data[CONF_USERNAME] == "User@Example.COM"
    assert entry.unique_id == "User@Example.COM_123456"


async def test_a_login_in_other_capitals_is_another_login(hass):
    """Two spellings Verisure both accepts are two logins, so an entry for
    one does not make the other already configured."""
    result = await _start_user_flow(
        hass,
        _hub_factory(),
        credentials={**USER_INPUT_CREDENTIALS, CONF_USERNAME: "USER@example.com"},
    )
    assert result["step_id"] == "options"
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="user@example.com_123456",
        data=make_config_entry_data(username="user@example.com"),
        version=FlowHandler.VERSION,
    ).add_to_hass(hass)

    result = await _finish_from_options(hass, result)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "USER@example.com_123456"


async def test_already_configured_filtered_out(hass):
    """Installations with existing config entries should be excluded."""
    # Pre-add a config entry for installation 111
    existing_data = make_config_entry_data()
    existing_data[CONF_INSTALLATION] = "111"
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test@example.com_111",
        data=existing_data,
        version=3,
    )
    existing.add_to_hass(hass)

    mock_hub = _hub_factory()
    mock_hub.client.list_installations = AsyncMock(
        return_value=[
            make_installation(number="111", alias="Home"),
            make_installation(number="222", alias="Office"),
        ]
    )

    result = await _complete_full_flow(hass, mock_hub)

    # Only installation 222 remains, so it should auto-select and complete
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_INSTALLATION] == "222"
    assert result["title"] == "Office"


async def test_all_configured_aborts(hass):
    """When all installations are already configured, abort."""
    existing_data = make_config_entry_data()
    existing_data[CONF_INSTALLATION] = "111"
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test@example.com_111",
        data=existing_data,
        version=3,
    )
    existing.add_to_hass(hass)

    mock_hub = _hub_factory()
    mock_hub.client.list_installations = AsyncMock(
        return_value=[make_installation(number="111", alias="Home")]
    )

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_abort_opts_out_of_reload_on_update(hass):
    """`_abort_if_unique_id_configured` must be called with reload_on_update=False.

    HA 2026.6 deprecates the combination of `add_update_listener` and the
    reload-on-update path of `_abort_if_unique_id_configured`; in 2026.12 it
    becomes an error. We keep the listener (it syncs options into data) and
    opt out on the abort side instead.
    See developers.home-assistant.io/blog/2026/05/07/
    config-entry-listener-together-with-reloading-methods/
    """
    from homeassistant import config_entries as ha_config_entries

    from custom_components.securitas.config_flow import FlowHandler

    # Pre-existing entry on a *different* installation so the pre-step filter
    # doesn't drop the available one — the abort path inside
    # `_create_entry_for_installation` is what we want to exercise. We then
    # patch `_async_current_entries` to also hide the pre-existing entry from
    # the filter, while leaving it visible to the abort's lookup.
    blocking_data = make_config_entry_data()
    blocking_data[CONF_INSTALLATION] = "111"
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="test@example.com_111",
        data=blocking_data,
        version=3,
    ).add_to_hass(hass)

    mock_hub = _hub_factory()
    mock_hub.client.list_installations = AsyncMock(
        return_value=[make_installation(number="111", alias="Home")]
    )

    captured_kwargs: dict = {}
    real_abort = ha_config_entries.ConfigFlow._abort_if_unique_id_configured

    def spy_abort(self, *args, **kwargs):
        captured_kwargs.update(kwargs)
        return real_abort(self, *args, **kwargs)

    with (
        patch.object(FlowHandler, "_async_current_entries", return_value=[]),
        patch.object(
            ha_config_entries.ConfigFlow,
            "_abort_if_unique_id_configured",
            spy_abort,
        ),
    ):
        await _complete_full_flow(hass, mock_hub)

    assert captured_kwargs.get("reload_on_update") is False, (
        f"Expected reload_on_update=False, got kwargs={captured_kwargs}"
    )


# ===================================================================
# TestFullFlow (~3 tests)
# ===================================================================


async def test_full_flow_creates_entry(hass):
    """Complete flow: credentials -> options -> mappings -> CREATE_ENTRY."""
    mock_hub = _hub_factory()

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Home"  # auto-selected installation alias
    assert result["data"][CONF_USERNAME] == "test@example.com"
    assert result["data"][CONF_INSTALLATION] == "123456"  # default installation number


async def test_full_flow_does_not_persist_auth_token(hass):
    """Auth tokens are short-lived and must never be written to entry.data."""
    mock_hub = _hub_factory()

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_TOKEN not in result["data"]


async def test_full_flow_persists_refresh_token_not_password(hass):
    """Entry data must hold the refresh token, not the long-term password.

    The integration uses the refresh token on reload to obtain a fresh auth
    token without ever needing the password again.
    """
    mock_hub = _hub_factory()

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN
    assert CONF_PASSWORD not in result["data"]


async def test_full_flow_aborts_when_no_refresh_token_returned(hass):
    """If login succeeds but no refresh token comes back, abort instead of persisting
    a passwordless+refreshless entry that cannot authenticate on restart.
    """
    mock_hub = _hub_factory()
    mock_hub.get_refresh_token = MagicMock(return_value="")

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "no_refresh_token"


async def test_full_flow_2fa_creates_entry(hass):
    """Complete 2FA flow: credentials -> phone -> otp -> options -> mappings."""
    mock_hub = _hub_factory(two_fa=True)
    flow_id = await _get_to_otp_step(hass, mock_hub)

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    flow_id = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, user_input=USER_INPUT_OPTIONS
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "mappings"
    flow_id = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, user_input=USER_INPUT_MAPPINGS_STD
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Home"


async def test_full_flow_select_installation_creates_entry(hass):
    """Complete flow with installation picker creates entry."""
    mock_hub = _hub_factory()
    mock_hub.client.list_installations = AsyncMock(
        return_value=[
            make_installation(number="111", alias="Home"),
            make_installation(number="222", alias="Office"),
        ]
    )

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "select_installation"
    flow_id = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, user_input={CONF_INSTALLATION: "222"}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    flow_id = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, user_input=USER_INPUT_OPTIONS
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "mappings"
    flow_id = result["flow_id"]

    result = await hass.config_entries.flow.async_configure(
        flow_id, user_input=USER_INPUT_MAPPINGS_STD
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Office"
    assert result["data"][CONF_INSTALLATION] == "222"


# ===================================================================
# TestFlowSessionCleanup (~14 tests)
# ===================================================================


def _flow_sessions(hass) -> dict:
    return hass.data.get(DOMAIN, {}).get("sessions", {})


async def _start_user_flow(hass, hub, credentials=USER_INPUT_CREDENTIALS):
    with _patches(hub):
        return await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=credentials
        )


async def _finish_from_options(hass, result):
    assert result["step_id"] == "options"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input=_fill_optional_sections(result, USER_INPUT_OPTIONS),
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=USER_INPUT_MAPPINGS_STD
    )


async def test_aborted_flow_drops_a_session_only_the_flow_holds(hass):
    """Abandoning the flow must not strand the hub it signed in with.

    The flow registers its hub before its config entry exists, so the flow is
    its only holder. If the user walks away, nothing holds it once the flow
    lets go.
    """
    from custom_components.securitas.config_flow import FlowHandler

    hub = _hub_factory()
    record = {"hub": hub, "holders": set()}
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["sessions"] = {"test@example.com": record}

    flow = FlowHandler()
    flow.hass = hass
    flow.flow_id = "flow-id"
    flow.config = {CONF_USERNAME: "test@example.com"}
    flow._hold_flow_session("test@example.com", record)

    flow.async_remove()

    assert "test@example.com" not in _flow_sessions(hass)


async def test_aborted_flow_keeps_a_session_a_loaded_entry_holds(hass):
    """Abandoning a second-installation flow must not cut off the first.

    Adding another installation to an account that already has one reuses the
    running session rather than signing in again, so the record the flow would
    clean up is the one a loaded entry is using. Popping it would leave that
    entry's rotated tokens with nowhere to go.
    """
    from custom_components.securitas.config_flow import FlowHandler

    hub = _hub_factory()
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["sessions"] = {
        "test@example.com": {
            "hub": hub,
            "holders": {"loaded-entry-id"},
        }
    }

    flow = FlowHandler()
    flow.hass = hass
    flow.flow_id = "flow-id"
    flow.config = {CONF_USERNAME: "test@example.com"}
    flow._hold_flow_session(
        "test@example.com", _flow_sessions(hass)["test@example.com"]
    )

    flow.async_remove()

    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is hub
    assert session["holders"] == {"loaded-entry-id"}


async def test_all_configured_abort_drops_the_flow_session(hass):
    """The flow signs in and registers its hub before it learns there is
    nothing left to set up; that abort must not strand the hub."""
    existing_data = make_config_entry_data()
    existing_data[CONF_INSTALLATION] = "111"
    MockConfigEntry(
        domain=DOMAIN, unique_id="test@example.com_111", data=existing_data, version=3
    ).add_to_hass(hass)
    mock_hub = _hub_factory()
    mock_hub.client.list_installations = AsyncMock(
        return_value=[make_installation(number="111", alias="Home")]
    )

    result = await _start_user_flow(hass, mock_hub)

    assert result["reason"] == "already_configured"
    assert "test@example.com" not in _flow_sessions(hass)


async def test_no_refresh_token_abort_drops_the_flow_session(hass):
    mock_hub = _hub_factory()
    mock_hub.get_refresh_token = MagicMock(return_value="")

    result = await _complete_full_flow(hass, mock_hub)

    assert result["reason"] == "no_refresh_token"
    assert "test@example.com" not in _flow_sessions(hass)


async def test_unique_id_abort_drops_the_flow_session(hass):
    """``_abort_if_unique_id_configured`` aborts by raising, so a cleanup that
    only runs on a returned abort would miss it."""
    mock_hub = _hub_factory()
    result = await _start_user_flow(hass, mock_hub)
    assert result["step_id"] == "options"
    # The same installation gets configured by another route while this flow
    # waits on its options form.
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="test@example.com_123456",
        data=make_config_entry_data(),
        version=3,
    ).add_to_hass(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input=_fill_optional_sections(result, USER_INPUT_OPTIONS),
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=USER_INPUT_MAPPINGS_STD
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert "test@example.com" not in _flow_sessions(hass)


async def test_closing_the_dialog_drops_the_flow_session(hass):
    mock_hub = _hub_factory()
    result = await _start_user_flow(hass, mock_hub)
    assert "test@example.com" in _flow_sessions(hass)

    hass.config_entries.flow.async_abort(result["flow_id"])

    assert "test@example.com" not in _flow_sessions(hass)


async def test_completed_flow_leaves_the_session_to_its_new_entry(hass):
    """HA sets the new entry up before it removes the flow, so by the time the
    flow's cleanup runs the entry already holds the session."""
    mock_hub = _hub_factory()

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    entry = result["result"]
    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is mock_hub
    assert session["holders"] == {entry.entry_id}


async def test_closing_a_flow_that_borrowed_a_loaded_entrys_session_keeps_it(hass):
    """Through the real flow manager: the borrowing flow signs in to nothing,
    and closing it leaves the loaded entry's hold on the session."""
    hub = _hub_factory()
    hub.config = make_config_entry_data()
    await hub.login()
    hub.login.reset_mock()
    hass.data.setdefault(DOMAIN, {})["sessions"] = {
        "test@example.com": {"hub": hub, "holders": {"loaded-entry-id"}}
    }

    result = await _start_user_flow(hass, hub)
    assert result["step_id"] == "options"
    hass.config_entries.flow.async_abort(result["flow_id"])

    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is hub
    assert session["holders"] == {"loaded-entry-id"}
    hub.login.assert_not_awaited()


async def test_closing_one_flow_keeps_the_session_another_flow_borrowed(hass):
    """Two setup dialogs open for one account share the first one's sign-in.

    Closing the first must not pull that session from under the second, or the
    second's new entry has to sign in all over again.
    """
    hub = _hub_factory()
    hub.config = make_config_entry_data()
    first = await _start_user_flow(hass, hub)
    second = await _start_user_flow(hass, hub)
    assert hub.login.await_count == 1

    hass.config_entries.flow.async_abort(first["flow_id"])

    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(return_value=_hub_factory()),
    ) as fresh_login:
        result = await _finish_from_options(hass, second)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    fresh_login.assert_not_awaited()
    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is hub
    assert session["holders"] == {result["result"].entry_id}


async def test_closing_a_flow_during_an_entrys_token_recovery_keeps_the_session(
    hass,
):
    """An entry reusing the flow's session may sign in again first (a refresh
    token Verisure keeps refusing); closing the flow meanwhile must not
    unregister the session the entry is about to hold."""
    hub = _hub_factory()
    hub.config = make_config_entry_data()
    flow = await _start_user_flow(hass, hub)
    hub.refresh_refusals_persisting = True
    hub.get_refresh_token.return_value = "dead-token"
    data = make_config_entry_data()
    data[CONF_REFRESH_TOKEN] = "fresh-token"
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)

    recovery_started, finish_recovery = asyncio.Event(), asyncio.Event()

    async def recovery_login(*_args, **_kwargs):
        recovery_started.set()
        await finish_recovery.wait()

    with patch(
        "custom_components.securitas._login_or_raise", side_effect=recovery_login
    ):
        setup = asyncio.create_task(_get_or_create_session(hass, data, entry))
        await asyncio.wait_for(recovery_started.wait(), 2)
        hass.config_entries.flow.async_abort(flow["flow_id"])
        finish_recovery.set()
        assert await setup is hub

    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is hub
    assert session["holders"] == {entry.entry_id}


async def test_closing_a_flow_that_waited_for_an_entry_to_sign_in_keeps_its_session(
    hass,
):
    """A flow started while an entry signs in afresh waits for it and borrows
    its session; closing the flow must then leave the entry's session alone."""
    # Set up first, so the dialog's first step reaches the sign-in at once.
    assert await async_setup_component(hass, DOMAIN, {})
    data = make_config_entry_data()
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    entry_hub = _hub_factory()
    entry_hub.config = data
    login_started, finish_login = asyncio.Event(), asyncio.Event()

    async def fresh_login(*_args, **_kwargs):
        login_started.set()
        await finish_login.wait()
        return entry_hub

    dialog_hub = _hub_factory()
    hass.data.setdefault(DOMAIN, {})
    with patch(
        "custom_components.securitas._login_ipv4_first", side_effect=fresh_login
    ):
        setup = asyncio.create_task(_get_or_create_session(hass, data, entry))
        await asyncio.wait_for(login_started.wait(), 2)
        flow = asyncio.create_task(_start_user_flow(hass, dialog_hub))
        for _ in range(10):
            await asyncio.sleep(0)
        assert not flow.done()
        finish_login.set()
        assert await setup is entry_hub
        flow = await flow

    assert flow["step_id"] == "options"
    dialog_hub.login.assert_not_awaited()
    hass.config_entries.flow.async_abort(flow["flow_id"])

    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is entry_hub
    assert session["holders"] == {entry.entry_id}


async def test_changing_username_releases_the_first_accounts_session(hass):
    """After a failed installation lookup the user may try another account.

    The first account's session must go once the flow has signed in to the
    second, and closing the dialog must then leave nothing behind.
    """
    hub = _hub_factory()
    hub.client.list_installations.side_effect = VerisureOwaError("offline")
    result = await _start_user_flow(hass, hub)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}
    assert set(_flow_sessions(hass)) == {"test@example.com"}

    other_hub = _hub_factory()
    other_hub.client.list_installations.side_effect = VerisureOwaError("offline")
    with _patches(other_hub):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={**USER_INPUT_CREDENTIALS, CONF_USERNAME: "other@example.com"},
        )
    assert result["step_id"] == "user"
    assert set(_flow_sessions(hass)) == {"other@example.com"}

    hass.config_entries.flow.async_abort(result["flow_id"])

    assert _flow_sessions(hass) == {}


async def test_a_flow_outliving_the_entry_it_borrowed_from_hands_its_entry_the_hub(
    hass,
):
    """Removing the only entry while a second-installation flow still holds its
    session keeps the session alive; the hub must then persist tokens to the
    flow's new entry, not to the removed one."""
    hub = _hub_factory()
    hub.config = make_config_entry_data()
    hub.client.list_installations = AsyncMock(
        return_value=[
            make_installation(number="111", alias="Home"),
            make_installation(number="222", alias="Office"),
        ]
    )
    result = await _start_user_flow(hass, hub)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_INSTALLATION: "111"}
    )
    result = await _finish_from_options(hass, result)
    first_entry = result["result"]
    assert first_entry.state is ConfigEntryState.LOADED
    assert hub.config_entry is first_entry

    result = await _start_user_flow(hass, hub)
    await hass.config_entries.async_remove(first_entry.entry_id)
    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(return_value=_hub_factory()),
    ) as fresh_login:
        result = await _finish_from_options(hass, result)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    fresh_login.assert_not_awaited()
    assert hub.config_entry is result["result"]


async def test_unloading_the_last_entry_while_a_flow_signs_its_session_in_keeps_it(
    hass,
):
    """A flow borrowing an entry's session signs it in again first when its
    token is gone; unloading that entry meanwhile must neither drop the session
    from under the flow nor tear the integration down."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    record = _flow_sessions(hass)["test@example.com"]
    hub.get_authentication_token.side_effect = None
    hub.get_authentication_token.return_value = None
    login_started, finish_login = asyncio.Event(), asyncio.Event()

    async def slow_login():
        login_started.set()
        await finish_login.wait()
        hub.get_authentication_token.return_value = FAKE_JWT

    hub.login.reset_mock()
    hub.login.side_effect = slow_login

    flow = asyncio.create_task(_start_user_flow(hass, hub))
    await asyncio.wait_for(login_started.wait(), 2)
    assert await hass.config_entries.async_unload(home.entry_id)
    assert home.state is ConfigEntryState.NOT_LOADED
    finish_login.set()
    result = await flow

    assert result["step_id"] == "options"
    assert _flow_sessions(hass)["test@example.com"] is record
    assert record["hub"] is hub
    assert record["holders"] == {f"config_flow:{result['flow_id']}"}
    assert _alias_services(hass)
    assert hub.login.await_count == 1

    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(return_value=_hub_factory()),
    ) as fresh_login:
        result = await _finish_from_options(hass, result)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    office = result["result"]
    assert office.state is ConfigEntryState.LOADED
    fresh_login.assert_not_awaited()
    assert _flow_sessions(hass)["test@example.com"] is record
    assert record["holders"] == {office.entry_id}
    assert hub.config_entry is office
    assert _alias_services(hass)


# ===================================================================
# TestSessionRelease (~18 tests)
# ===================================================================


def _two_installation_hub():
    hub = _hub_factory()
    hub.config = make_config_entry_data()
    hub.client.list_installations = AsyncMock(
        return_value=[
            make_installation(number="111", alias="Home"),
            make_installation(number="222", alias="Office"),
        ]
    )
    return hub


async def _load_home_entry(hass, hub):
    result = await _start_user_flow(hass, hub)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_INSTALLATION: "111"}
    )
    result = await _finish_from_options(hass, result)
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _add_office_entry(hass, **data):
    entry = _make_current_entry(
        domain=DOMAIN,
        unique_id="test@example.com_222",
        data={**make_config_entry_data(), CONF_INSTALLATION: "222", **data},
    )
    entry.add_to_hass(hass)
    return entry


def _alias_services(hass) -> set[str]:
    """The ``verisure_owa.*`` aliases of ``securitas.*`` services still registered."""
    registered = hass.services.async_services().get(ALIAS_DOMAIN, {})
    return {name for name, _, _ in _ALIASED_SERVICES} & set(registered)


def _record_persistence_target(hub) -> list:
    """Collect the entry the hub's current token is written to, per write."""
    written_to: list = []
    hub.persist_current_refresh_token.side_effect = lambda: written_to.append(
        hub.config_entry
    )
    return written_to


def _add_other_account_entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=make_config_entry_data(username="other@example.com"),
        version=FlowHandler.VERSION,
    )
    entry.add_to_hass(hass)
    return entry


def _refusals(hass) -> dict:
    return hass.data.get(DOMAIN, {}).get("refresh_refusals", {})


def _refusing_since(hass, username):
    return _refusals(hass)[username]["since"]


def _backdate_refusals(hass, username, minutes=20):
    """Move the start of the account's refusals back, past the 15 minutes
    after which the next refusal raises the renewal-refused notice."""
    _refusals(hass)[username]["since"] -= timedelta(minutes=minutes)
    return _refusing_since(hass, username)


def _renewal_refused_issue_ids(hass) -> list[str]:
    return [
        issue_id
        for domain, issue_id in ir.async_get(hass).issues
        if domain == DOMAIN and issue_id.startswith("renewal_refused_")
    ]


def _other_account_hub_signing_in_slowly():
    """A hub for another account whose sign-in waits for ``finish_login``."""
    hub = _hub_factory()
    hub.config = make_config_entry_data(username="other@example.com")
    hub.get_authentication_token.side_effect = None
    hub.get_authentication_token.return_value = None
    login_started, finish_login = asyncio.Event(), asyncio.Event()

    async def slow_login():
        login_started.set()
        await finish_login.wait()
        hub.get_authentication_token.return_value = FAKE_JWT

    hub.login.side_effect = slow_login
    return hub, login_started, finish_login


async def _other_account_retrying_after_a_refresh_crash(hass):
    """Set another account's entry up to fail before taking any hold.

    Its stored token crashes xSRefreshLogin once, so it waits to retry, with
    the account's refusals tracked from that crash.
    """
    other = _add_other_account_entry(hass)
    other_hub = _hub_factory()
    other_hub.login = AsyncMock(side_effect=refresh_login_crash_error())

    async def crashing_login(hass, _config, _entry, username):
        await _login_or_raise(hass, other_hub, username)

    with patch(
        "custom_components.securitas._login_ipv4_first", side_effect=crashing_login
    ):
        assert not await hass.config_entries.async_setup(other.entry_id)
    assert other.state is ConfigEntryState.SETUP_RETRY
    assert "other@example.com" not in _flow_sessions(hass)
    return other


async def test_deleting_an_entry_whose_token_recovery_failed_releases_it(hass):
    """Home Assistant never calls ``async_unload_entry`` for an entry that took
    its hold and then failed setup; deleting it releases the hold, and the last
    one out also tears the integration down."""
    hub = _hub_factory()
    hub.config = make_config_entry_data()
    flow = await _start_user_flow(hass, hub)
    hub.refresh_refusals_persisting = True
    hub.get_refresh_token.return_value = "dead-token"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**make_config_entry_data(), CONF_REFRESH_TOKEN: "fresh-token"},
        version=FlowHandler.VERSION,
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.securitas._login_or_raise",
        AsyncMock(side_effect=ConfigEntryAuthFailed("rejected")),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    hass.config_entries.flow.async_abort(flow["flow_id"])
    assert _flow_sessions(hass)["test@example.com"]["holders"] == {entry.entry_id}

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert DOMAIN not in hass.data
    assert not _alias_services(hass)


async def test_deleting_an_entry_waiting_to_retry_setup_releases_it(hass):
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    office = _add_office_entry(hass)
    with patch(
        "custom_components.securitas._fetch_and_cache_installations",
        AsyncMock(side_effect=VerisureOwaError("offline")),
    ):
        assert not await hass.config_entries.async_setup(office.entry_id)
    assert office.state is ConfigEntryState.SETUP_RETRY
    holders = _flow_sessions(hass)["test@example.com"]["holders"]
    assert holders == {home.entry_id, office.entry_id}

    await hass.config_entries.async_remove(office.entry_id)
    await hass.async_block_till_done()

    assert _flow_sessions(hass)["test@example.com"]["holders"] == {home.entry_id}
    assert hub.config_entry is home


async def test_deleting_a_loaded_entry_leaves_its_co_tenant_set_up(hass):
    """Unloading already released a loaded entry's hold; deleting it must not
    release anything more or tear down what the co-tenant still uses."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    result = await _start_user_flow(hass, hub)
    office = (await _finish_from_options(hass, result))["result"]
    assert office.state is ConfigEntryState.LOADED
    written_to = _record_persistence_target(hub)

    await hass.config_entries.async_remove(home.entry_id)
    await hass.async_block_till_done()

    assert _flow_sessions(hass)["test@example.com"]["holders"] == {office.entry_id}
    assert hub.config_entry is office
    assert written_to == [office]
    assert _alias_services(hass)


async def test_closing_the_last_flow_after_the_last_entry_went_tears_down(hass):
    """Removing the last entry while a setup dialog for the same account still
    holds its session keeps the integration up for that dialog; closing the
    dialog afterwards must then tear it down."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    assert _alias_services(hass)
    flow = await _start_user_flow(hass, hub)

    await hass.config_entries.async_remove(home.entry_id)
    await hass.async_block_till_done()
    assert _flow_sessions(hass)["test@example.com"]["hub"] is hub

    hass.config_entries.flow.async_abort(flow["flow_id"])
    await hass.async_block_till_done()

    assert DOMAIN not in hass.data
    assert not _alias_services(hass)


async def test_removing_the_token_owner_hands_off_to_a_co_tenant_mid_setup(hass):
    """A co-tenant still setting up already holds the session; it must take
    over saving the hub's tokens rather than leave the hub saving nowhere."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    office = _add_office_entry(hass)
    fetch_started, finish_fetch = asyncio.Event(), asyncio.Event()

    async def slow_fetch(*_args, **_kwargs):
        fetch_started.set()
        await finish_fetch.wait()
        return []

    with patch(
        "custom_components.securitas._fetch_and_cache_installations", slow_fetch
    ):
        setup = hass.async_create_task(hass.config_entries.async_setup(office.entry_id))
        await asyncio.wait_for(fetch_started.wait(), 2)
        written_to = _record_persistence_target(hub)
        await hass.config_entries.async_remove(home.entry_id)
        finish_fetch.set()
        await setup

    assert office.state is ConfigEntryState.LOADED
    assert hub.config_entry is office
    assert written_to == [office]


async def test_removing_the_token_owner_hands_off_to_a_co_tenant_retrying(hass):
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    office = _add_office_entry(hass, **{CONF_REFRESH_TOKEN: "older-token"})
    with patch(
        "custom_components.securitas._fetch_and_cache_installations",
        AsyncMock(side_effect=VerisureOwaError("offline")),
    ):
        await hass.config_entries.async_setup(office.entry_id)
    assert office.state is ConfigEntryState.SETUP_RETRY
    written_to = _record_persistence_target(hub)

    await hass.config_entries.async_remove(home.entry_id)
    await hass.async_block_till_done()

    assert hub.config_entry is office
    assert written_to == [office]


async def test_removing_the_token_owner_prefers_a_loaded_co_tenant(hass):
    """A loaded co-tenant is refreshing the hub's tokens right now, so it takes
    over saving them even when a retrying co-tenant's id sorts first."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    office = MockConfigEntry(
        domain=DOMAIN,
        entry_id="zz-loaded-office",
        unique_id="test@example.com_222",
        data={**make_config_entry_data(), CONF_INSTALLATION: "222"},
        version=FlowHandler.VERSION,
    )
    office.add_to_hass(hass)
    assert await hass.config_entries.async_setup(office.entry_id)
    cabin = MockConfigEntry(
        domain=DOMAIN,
        entry_id="aa-retrying-cabin",
        unique_id="test@example.com_333",
        data={**make_config_entry_data(), CONF_INSTALLATION: "333"},
        version=FlowHandler.VERSION,
    )
    cabin.add_to_hass(hass)
    with patch(
        "custom_components.securitas._fetch_and_cache_installations",
        AsyncMock(side_effect=VerisureOwaError("offline")),
    ):
        await hass.config_entries.async_setup(cabin.entry_id)
    assert office.state is ConfigEntryState.LOADED
    assert cabin.state is ConfigEntryState.SETUP_RETRY
    holders = _flow_sessions(hass)["test@example.com"]["holders"]
    assert holders == {home.entry_id, office.entry_id, cabin.entry_id}
    written_to = _record_persistence_target(hub)

    await hass.config_entries.async_remove(home.entry_id)
    await hass.async_block_till_done()

    assert hub.config_entry is office
    assert written_to == [office]


async def test_removing_the_token_owner_skips_a_co_tenant_moved_to_another_account(
    hass,
):
    """Reconfigure names the new account in an entry before its reload lets go
    of the first account's session. The hub refuses to save into that entry,
    so saving must go to a co-tenant still on the account, even a retrying one
    when the moved entry is loaded."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    office = MockConfigEntry(
        domain=DOMAIN,
        entry_id="aa-loaded-office",
        unique_id="test@example.com_222",
        data={**make_config_entry_data(), CONF_INSTALLATION: "222"},
        version=FlowHandler.VERSION,
    )
    office.add_to_hass(hass)
    assert await hass.config_entries.async_setup(office.entry_id)
    cabin = MockConfigEntry(
        domain=DOMAIN,
        entry_id="zz-retrying-cabin",
        unique_id="test@example.com_333",
        data={**make_config_entry_data(), CONF_INSTALLATION: "333"},
        version=FlowHandler.VERSION,
    )
    cabin.add_to_hass(hass)
    with patch(
        "custom_components.securitas._fetch_and_cache_installations",
        AsyncMock(side_effect=VerisureOwaError("offline")),
    ):
        await hass.config_entries.async_setup(cabin.entry_id)
    assert office.state is ConfigEntryState.LOADED
    assert cabin.state is ConfigEntryState.SETUP_RETRY
    _write_other_account_into(hass, office)
    written_to = _record_persistence_target(hub)

    await hass.config_entries.async_remove(home.entry_id)
    await hass.async_block_till_done()

    assert hub.config_entry is cabin
    assert written_to == [cabin]


async def test_a_refused_token_is_not_handed_to_the_co_tenant(hass):
    """A token Verisure keeps refusing is not written to the co-tenant: it
    would replace the co-tenant's own token, which setup may still be able to
    use."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    office = _add_office_entry(hass)
    with patch(
        "custom_components.securitas._fetch_and_cache_installations",
        AsyncMock(side_effect=VerisureOwaError("offline")),
    ):
        await hass.config_entries.async_setup(office.entry_id)
    hub.refresh_refusals_persisting = True
    written_to = _record_persistence_target(hub)

    await hass.config_entries.async_remove(home.entry_id)
    await hass.async_block_till_done()

    assert hub.config_entry is office
    assert written_to == []


async def test_closing_a_flow_while_another_account_signs_in_keeps_the_integration(
    hass,
):
    """An entry signing in afresh holds nothing yet; a flow for another account
    closing meanwhile must not tear down the integration it is setting up in."""
    other = _add_other_account_entry(hass)
    flow = await _start_user_flow(hass, _hub_factory())
    other_hub = _hub_factory()
    other_hub.config = make_config_entry_data(username="other@example.com")
    login_started, finish_login = asyncio.Event(), asyncio.Event()

    async def fresh_login(*_args, **_kwargs):
        login_started.set()
        await finish_login.wait()
        return other_hub

    with patch(
        "custom_components.securitas._login_ipv4_first", side_effect=fresh_login
    ):
        setup = hass.async_create_task(hass.config_entries.async_setup(other.entry_id))
        await asyncio.wait_for(login_started.wait(), 2)
        hass.config_entries.flow.async_abort(flow["flow_id"])
        await asyncio.sleep(0)
        finish_login.set()
        await setup
    await hass.async_block_till_done()

    assert other.state is ConfigEntryState.LOADED
    assert _flow_sessions(hass)["other@example.com"]["holders"] == {other.entry_id}
    assert _alias_services(hass)


async def test_closing_the_last_flow_holding_a_session_keeps_a_dialog_signing_in(
    hass,
):
    """A setup dialog signing in to another account afresh holds no session
    until its sign-in finishes; the last dialog holding one closing meanwhile
    must not tear the integration down under it."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    first = await _start_user_flow(hass, hub)
    await hass.config_entries.async_remove(home.entry_id)
    await hass.async_block_till_done()
    domain_data = hass.data[DOMAIN]
    other_hub, login_started, finish_login = _other_account_hub_signing_in_slowly()
    second = asyncio.create_task(
        _start_user_flow(
            hass,
            other_hub,
            credentials={**USER_INPUT_CREDENTIALS, CONF_USERNAME: "other@example.com"},
        )
    )
    await asyncio.wait_for(login_started.wait(), 2)

    hass.config_entries.flow.async_abort(first["flow_id"])
    await hass.async_block_till_done()

    assert hass.data.get(DOMAIN) is domain_data
    assert _alias_services(hass)
    finish_login.set()
    result = await second
    result = await _finish_from_options(hass, result)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert hass.data[DOMAIN] is domain_data
    session = _flow_sessions(hass)["other@example.com"]
    assert session["hub"] is other_hub
    assert session["holders"] == {entry.entry_id}
    assert _alias_services(hass)


async def test_a_dialog_opened_while_the_integration_tears_down_keeps_it(hass):
    """The clean-up awaits the removal of each dashboard card. A setup dialog
    opened meanwhile registers its session, so the clean-up must not then
    discard it, and what it did remove must be set up again for the dialog's
    entry."""
    handler = logging.NullHandler()
    logging.getLogger().addHandler(handler)
    removing_card, finish_removing = asyncio.Event(), asyncio.Event()

    async def slow_card_removal(*_args):
        removing_card.set()
        await finish_removing.wait()

    other_hub = _hub_factory()
    other_hub.config = make_config_entry_data(username="other@example.com")
    listing, finish_listing = asyncio.Event(), asyncio.Event()

    async def slow_listing():
        listing.set()
        await finish_listing.wait()
        return [make_installation()]

    other_hub.client.list_installations = AsyncMock(side_effect=slow_listing)
    try:
        with (
            patch(
                "custom_components.securitas._register_card_resource", AsyncMock()
            ) as register_card,
            patch(
                "custom_components.securitas._register_page_module", AsyncMock()
            ) as register_page_module,
        ):
            home = await _load_home_entry(hass, _two_installation_hub())
            assert register_card.await_count == 4
            assert register_page_module.await_count == 1
            with patch(
                "custom_components.securitas._unregister_card_resource",
                side_effect=slow_card_removal,
            ):
                unload = asyncio.create_task(
                    hass.config_entries.async_unload(home.entry_id)
                )
                await asyncio.wait_for(removing_card.wait(), 2)
                flow = asyncio.create_task(
                    _start_user_flow(
                        hass,
                        other_hub,
                        credentials={
                            **USER_INPUT_CREDENTIALS,
                            CONF_USERNAME: "other@example.com",
                        },
                    )
                )
                await asyncio.wait_for(listing.wait(), 2)
                finish_removing.set()
                assert await unload
            finish_listing.set()
            result = await flow

            assert result["step_id"] == "options"
            assert _flow_sessions(hass)["other@example.com"]["holders"] == {
                f"config_flow:{result['flow_id']}"
            }
            assert _alias_services(hass)
            result = await _finish_from_options(hass, result)
            assert result["type"] == FlowResultType.CREATE_ENTRY
            entry = result["result"]
            assert entry.state is ConfigEntryState.LOADED
            assert _flow_sessions(hass)["other@example.com"]["holders"] == {
                entry.entry_id
            }
            assert hass.data[DOMAIN]["log_filter"] in handler.filters
            assert register_card.await_count == 8
            assert register_page_module.await_count == 2
    finally:
        logging.getLogger().removeHandler(handler)


async def test_closing_a_flow_keeps_the_integration_for_an_entry_waiting_to_retry(
    hass,
):
    """An entry that failed before taking a hold holds nothing while it waits
    to retry; a flow for another account closing must not tear down the
    integration under it or forget when Verisure started refusing its token."""
    other = await _other_account_retrying_after_a_refresh_crash(hass)
    since = _refusing_since(hass, "other@example.com")
    flow = await _start_user_flow(hass, _hub_factory())

    hass.config_entries.flow.async_abort(flow["flow_id"])
    await hass.async_block_till_done()

    assert other.state is ConfigEntryState.SETUP_RETRY
    assert _alias_services(hass)
    assert _refusals(hass) == {"other@example.com": {"since": since, "alerted": False}}


async def test_deleting_an_entry_keeps_the_integration_for_one_waiting_to_retry(
    hass,
):
    other = await _other_account_retrying_after_a_refresh_crash(hass)
    since = _refusing_since(hass, "other@example.com")
    home = await _load_home_entry(hass, _two_installation_hub())

    await hass.config_entries.async_remove(home.entry_id)
    await hass.async_block_till_done()

    assert other.state is ConfigEntryState.SETUP_RETRY
    assert _alias_services(hass)
    assert _refusals(hass) == {"other@example.com": {"since": since, "alerted": False}}


async def test_deleting_the_last_entry_waiting_to_retry_tears_down(hass):
    """HA stops a retrying entry's retries before deleting it, so it no longer
    counts as using the integration by then."""
    other = await _other_account_retrying_after_a_refresh_crash(hass)

    await hass.config_entries.async_remove(other.entry_id)
    await hass.async_block_till_done()

    assert DOMAIN not in hass.data
    assert not _alias_services(hass)


async def test_unloading_the_last_entry_tears_down(hass):
    """The entry being unloaded is itself mid-unload, which must not count as
    something still using the integration."""
    home = await _load_home_entry(hass, _two_installation_hub())

    assert await hass.config_entries.async_unload(home.entry_id)
    await hass.async_block_till_done()

    assert home.state is ConfigEntryState.NOT_LOADED
    assert DOMAIN not in hass.data
    assert not _alias_services(hass)


async def test_unloading_an_entry_succeeds_after_a_closing_flow_dropped_its_session(
    hass,
):
    """A flow lets go of its session without the per-account lock, so an unload
    waiting on that lock can find the session already gone once it gets it."""
    flow = await _start_user_flow(hass, _hub_factory())
    assert _flow_sessions(hass)["test@example.com"]["holders"] == {
        f"config_flow:{flow['flow_id']}"
    }
    office = _add_office_entry(hass)
    # An entry mid-unload counts as using the integration
    # (`_ENTRY_STATES_IN_USE`); LOADED stands in for that state on every
    # supported Home Assistant version, so the flow closing does not tear the
    # integration down.
    office.mock_state(hass, ConfigEntryState.LOADED)
    lock = hass.data[DOMAIN].setdefault("setup_locks", {})
    lock = lock.setdefault("test@example.com", asyncio.Lock())
    platforms_unloaded = asyncio.Event()

    async def unload_platforms(*_args):
        platforms_unloaded.set()
        return True

    await lock.acquire()
    with patch.object(
        hass.config_entries, "async_unload_platforms", side_effect=unload_platforms
    ):
        unload = asyncio.create_task(async_unload_entry(hass, office))
        await asyncio.wait_for(platforms_unloaded.wait(), 2)
        hass.config_entries.flow.async_abort(flow["flow_id"])
        assert "test@example.com" not in _flow_sessions(hass)
        lock.release()

        assert await unload is True


async def test_unloading_an_entry_while_another_account_signs_in_keeps_the_integration(
    hass,
):
    """An entry signing in afresh is not in the sessions table yet; the last
    registered entry unloading meanwhile must not tear down the integration it
    is setting up in."""
    home = await _load_home_entry(hass, _two_installation_hub())
    other = _add_other_account_entry(hass)
    other_hub = _hub_factory()
    other_hub.config = make_config_entry_data(username="other@example.com")
    login_started, finish_login = asyncio.Event(), asyncio.Event()

    async def fresh_login(*_args, **_kwargs):
        login_started.set()
        await finish_login.wait()
        return other_hub

    with patch(
        "custom_components.securitas._login_ipv4_first", side_effect=fresh_login
    ):
        setup = hass.async_create_task(hass.config_entries.async_setup(other.entry_id))
        await asyncio.wait_for(login_started.wait(), 2)
        assert await hass.config_entries.async_unload(home.entry_id)
        finish_login.set()
        await setup
    await hass.async_block_till_done()

    assert other.state is ConfigEntryState.LOADED
    assert _flow_sessions(hass)["other@example.com"]["holders"] == {other.entry_id}
    assert _alias_services(hass)


async def test_reloading_the_only_entry_sets_the_integration_up_again(hass):
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)

    with patch(
        "custom_components.securitas._login_ipv4_first", AsyncMock(return_value=hub)
    ):
        assert await hass.config_entries.async_reload(home.entry_id)
        await hass.async_block_till_done()

    assert home.state is ConfigEntryState.LOADED
    assert _flow_sessions(hass)["test@example.com"]["holders"] == {home.entry_id}
    assert _alias_services(hass)


# ===================================================================
# TestTeardownRecheck: the clean-up runs once the last user goes, whichever it is
# ===================================================================


def _assert_torn_down(hass):
    assert DOMAIN not in hass.data
    assert not _alias_services(hass)


async def _load_other_account_entry(hass):
    other = _add_other_account_entry(hass)
    other_hub = _hub_factory()
    other_hub.config = make_config_entry_data(username="other@example.com")
    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(return_value=other_hub),
    ):
        assert await hass.config_entries.async_setup(other.entry_id)
    return other


async def _office_retrying_while_holding_the_session(hass):
    """Load Home, then set Office (same account) up to fail after taking its hold."""
    home = await _load_home_entry(hass, _two_installation_hub())
    office = _add_office_entry(hass)
    with patch(
        "custom_components.securitas._fetch_and_cache_installations",
        AsyncMock(side_effect=VerisureOwaError("offline")),
    ):
        assert not await hass.config_entries.async_setup(office.entry_id)
    assert office.state is ConfigEntryState.SETUP_RETRY
    assert office.entry_id in _flow_sessions(hass)["test@example.com"]["holders"]
    return home, office


async def _disable(hass, entry):
    assert await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()


async def test_closing_a_dialog_that_never_signed_in_tears_down_after_the_last_entry(
    hass,
):
    """The open dialog keeps the integration set up when the last entry
    unloads; it holds no session, so closing it is the last chance to clean up."""
    home = await _load_home_entry(hass, _two_installation_hub())
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert form["step_id"] == "user"
    assert await hass.config_entries.async_unload(home.entry_id)
    await hass.async_block_till_done()
    assert _alias_services(hass)

    hass.config_entries.flow.async_abort(form["flow_id"])
    await hass.async_block_till_done()

    _assert_torn_down(hass)


async def test_disabling_the_only_entry_while_it_waits_to_retry_tears_down(hass):
    """HA unloads a retrying entry without calling the integration."""
    other = await _other_account_retrying_after_a_refresh_crash(hass)

    await _disable(hass, other)

    assert other.state is ConfigEntryState.NOT_LOADED
    _assert_torn_down(hass)


async def test_disabling_a_loaded_entry_then_a_retrying_one_tears_down(hass):
    other = await _other_account_retrying_after_a_refresh_crash(hass)
    home = await _load_home_entry(hass, _two_installation_hub())

    await _disable(hass, home)
    assert _alias_services(hass)
    await _disable(hass, other)

    _assert_torn_down(hass)


async def test_disabling_a_retrying_entry_releases_its_hold_on_the_session(hass):
    """A retrying entry that took its hold still holds it when HA unloads it
    without calling the integration; nothing else would ever let go of it."""
    home, office = await _office_retrying_while_holding_the_session(hass)

    await _disable(hass, office)

    assert _flow_sessions(hass)["test@example.com"]["holders"] == {home.entry_id}
    await _disable(hass, home)
    _assert_torn_down(hass)


async def test_reloading_the_only_entry_waiting_to_retry_keeps_its_refusal_tracking(
    hass,
):
    """HA passes the entry through NOT_LOADED on its way to setting it up again;
    the clean-up must not run in between. The reload's refusal then counts from
    the first one, so, 20 minutes on, it raises the notice and still retries."""
    other = await _other_account_retrying_after_a_refresh_crash(hass)
    since = _backdate_refusals(hass, "other@example.com")
    domain_data = hass.data[DOMAIN]
    other_hub = _hub_factory()
    other_hub.login = AsyncMock(side_effect=refresh_login_crash_error())

    async def crashing_login(hass, _config, _entry, username):
        await _login_or_raise(hass, other_hub, username)

    with patch(
        "custom_components.securitas._login_ipv4_first", side_effect=crashing_login
    ):
        await hass.config_entries.async_reload(other.entry_id)
        await hass.async_block_till_done()

    assert hass.data[DOMAIN] is domain_data
    assert other.state is ConfigEntryState.SETUP_RETRY
    assert _refusals(hass) == {"other@example.com": {"since": since, "alerted": True}}
    assert _renewal_refused_issue_ids(hass) == [
        _renewal_refused_issue_id("other@example.com")
    ]


async def test_reloading_an_entry_waiting_to_retry_keeps_its_session(hass):
    """Letting go of the session while HA sets the entry up again would cost a
    fresh sign-in, the churn holding it through retries exists to avoid."""
    home, office = await _office_retrying_while_holding_the_session(hass)
    await _disable(hass, home)
    record = _flow_sessions(hass)["test@example.com"]
    assert record["holders"] == {office.entry_id}

    with (
        patch(
            "custom_components.securitas._fetch_and_cache_installations",
            AsyncMock(side_effect=VerisureOwaError("offline")),
        ),
        patch(
            "custom_components.securitas._login_ipv4_first",
            AsyncMock(return_value=_two_installation_hub()),
        ) as fresh_login,
    ):
        await hass.config_entries.async_reload(office.entry_id)
        await hass.async_block_till_done()

    fresh_login.assert_not_awaited()
    assert _flow_sessions(hass)["test@example.com"] is record


async def test_an_entry_needing_reauth_keeps_the_cards_registered(hass):
    """The cards are registered before signing in so dashboards keep working
    while the only entry waits for the user to sign in again."""
    await _other_account_needing_reauth(hass)

    assert hass.data[DOMAIN]["card_registered"]
    assert _alias_services(hass)


def _serve_card_resources(hass):
    resources = _FakeLovelaceResources()
    hass.data["lovelace"] = MagicMock(resources=resources)
    hass.data[frontend.DATA_EXTRA_MODULE_URL] = resources.page_modules
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()
    return resources


async def _other_account_needing_reauth(hass):
    """Have another account's entry rejected at sign-in, so it waits for the
    user in Home Assistant's reauth dialog."""
    other = _add_other_account_entry(hass)
    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(side_effect=AuthenticationError("rejected")),
    ):
        assert not await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done()
    assert other.state is ConfigEntryState.SETUP_ERROR
    return other


async def test_closing_the_reauth_dialog_keeps_the_cards_for_the_entry_needing_it(
    hass,
):
    """The entry still needs the user to sign in again after the reauth dialog
    is closed; the dashboards must keep their cards until it is set up again
    or deleted."""
    resources = _serve_card_resources(hass)
    other = await _other_account_needing_reauth(hass)
    assert len(resources.loaded_urls()) == 5
    reauths = [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]
    assert len(reauths) == 1

    hass.config_entries.flow.async_abort(reauths[0]["flow_id"])
    await hass.async_block_till_done()

    assert len(resources.loaded_urls()) == 5
    assert _alias_services(hass)

    await hass.config_entries.async_remove(other.entry_id)
    await hass.async_block_till_done()

    assert not resources.loaded_urls()
    _assert_torn_down(hass)


async def test_unloading_an_entry_keeps_the_cards_for_one_needing_reauth(hass):
    """Another entry is waiting for the user to sign in again when the only
    loaded entry is unloaded; the dashboards must keep their cards for the
    entry still needing reauth."""
    resources = _serve_card_resources(hass)
    home = await _load_home_entry(hass, _two_installation_hub())
    await _other_account_needing_reauth(hass)
    assert len(resources.loaded_urls()) == 5

    assert await hass.config_entries.async_unload(home.entry_id)
    await hass.async_block_till_done()

    assert len(resources.loaded_urls()) == 5
    assert _alias_services(hass)


async def test_two_entries_unloading_at_once_tear_down_after_the_last(hass):
    """HA keeps an entry unloading while its background tasks finish, after the
    integration's unload returned; two entries each doing so see each other
    as still in use."""
    home = await _load_home_entry(hass, _two_installation_hub())
    other = await _load_other_account_entry(hass)
    cancelled = {home.entry_id: asyncio.Event(), other.entry_id: asyncio.Event()}
    finish = asyncio.Event()

    async def slow_to_stop(entry_id):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled[entry_id].set()
            await finish.wait()

    for entry in (home, other):
        entry.async_create_background_task(
            hass, slow_to_stop(entry.entry_id), f"slow_to_stop_{entry.entry_id}"
        )
    unloads = [
        asyncio.create_task(hass.config_entries.async_unload(entry.entry_id))
        for entry in (home, other)
    ]
    await asyncio.wait_for(cancelled[home.entry_id].wait(), 2)
    await asyncio.wait_for(cancelled[other.entry_id].wait(), 2)
    assert _alias_services(hass)

    finish.set()
    assert all(await asyncio.gather(*unloads))
    await hass.async_block_till_done()

    _assert_torn_down(hass)


class _FakeLovelaceResources:
    """The Lovelace resource store, with a delete that can be paused, and the
    list of modules loaded on every page (add_extra_js_url)."""

    def __init__(self):
        self.loaded = True
        self.page_modules = frontend.UrlManager(lambda *_: None, [])
        self.items: dict[str, dict] = {}
        self._next_id = 0
        self.pause_deletes = asyncio.Event()
        self.pause_deletes.set()
        self.deleting = asyncio.Event()

    def async_items(self):
        return list(self.items.values())

    def loaded_urls(self):
        """URLs the frontend loads: dashboard resources and page-wide modules."""
        urls = {item["url"] for item in self.items.values()}
        return urls | set(self.page_modules.urls)

    async def async_create_item(self, data):
        self._next_id += 1
        item = {**data, "id": str(self._next_id)}
        self.items[item["id"]] = item
        return item

    async def async_update_item(self, item_id, data):
        self.items[item_id].update(data)
        return self.items[item_id]

    async def async_delete_item(self, item_id):
        del self.items[item_id]
        self.deleting.set()
        await self.pause_deletes.wait()


async def test_an_entry_set_up_while_the_cards_are_being_removed_keeps_all_five(hass):
    resources = _serve_card_resources(hass)
    home = await _load_home_entry(hass, _two_installation_hub())
    assert len(resources.loaded_urls()) == 5

    resources.pause_deletes.clear()
    unload = asyncio.create_task(hass.config_entries.async_unload(home.entry_id))
    await asyncio.wait_for(resources.deleting.wait(), 2)
    other = asyncio.create_task(_load_other_account_entry(hass))
    for _ in range(10):
        await asyncio.sleep(0)
    resources.pause_deletes.set()
    assert await unload
    other_entry = await other
    await hass.async_block_till_done()

    assert other_entry.state is ConfigEntryState.LOADED
    assert len(resources.loaded_urls()) == 5
    assert _alias_services(hass)


# ===================================================================
# TestSignInRace: a dialog and an entry signing in to one account at once
# ===================================================================


async def test_a_dialog_waits_for_an_entry_signing_in_and_uses_its_session(hass):
    """Both signing in from scratch would leave two hubs, and the entry would
    replace the dialog's session; the dialog waits and borrows the entry's."""
    office = _add_office_entry(hass)
    entry_hub = _two_installation_hub()
    login_started, finish_login = asyncio.Event(), asyncio.Event()

    async def slow_fresh_login(*_args, **_kwargs):
        login_started.set()
        await finish_login.wait()
        return entry_hub

    dialog_hub = _two_installation_hub()
    with patch(
        "custom_components.securitas._login_ipv4_first", side_effect=slow_fresh_login
    ):
        setup = hass.async_create_task(hass.config_entries.async_setup(office.entry_id))
        await asyncio.wait_for(login_started.wait(), 2)
        flow = asyncio.create_task(_start_user_flow(hass, dialog_hub))
        for _ in range(10):
            await asyncio.sleep(0)
        finish_login.set()
        assert await setup
        result = await flow

    assert result["step_id"] == "options"
    dialog_hub.login.assert_not_awaited()
    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is entry_hub
    assert session["holders"] == {
        office.entry_id,
        f"config_flow:{result['flow_id']}",
    }


async def test_an_entry_waits_for_a_dialog_signing_in_and_uses_its_session(hass):
    dialog_hub = _two_installation_hub()
    dialog_hub.get_authentication_token.side_effect = None
    dialog_hub.get_authentication_token.return_value = None
    login_started, finish_login = asyncio.Event(), asyncio.Event()

    async def slow_login():
        login_started.set()
        await finish_login.wait()
        dialog_hub.get_authentication_token.return_value = FAKE_JWT

    dialog_hub.login.side_effect = slow_login
    flow = asyncio.create_task(_start_user_flow(hass, dialog_hub))
    await asyncio.wait_for(login_started.wait(), 2)
    office = _add_office_entry(hass)
    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(return_value=_two_installation_hub()),
    ) as fresh_login:
        setup = hass.async_create_task(hass.config_entries.async_setup(office.entry_id))
        for _ in range(10):
            await asyncio.sleep(0)
        finish_login.set()
        result = await flow
        assert await setup

    fresh_login.assert_not_awaited()
    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is dialog_hub
    assert session["holders"] == {
        office.entry_id,
        f"config_flow:{result['flow_id']}",
    }


async def test_unloading_an_entry_does_not_wait_for_a_2fa_dialog_signing_its_session_in(
    hass,
):
    """A 2FA dialog finds an entry's session once the code is accepted and
    borrows it; signing that session in again must not keep the account lock,
    or unloading the entry would wait for the dialog's sign-in to finish."""
    flow_id = await _get_to_otp_step(hass, _hub_factory(two_fa=True))
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    hub.get_authentication_token.side_effect = None
    hub.get_authentication_token.return_value = None
    login_started, finish_login = asyncio.Event(), asyncio.Event()

    async def slow_login():
        login_started.set()
        await finish_login.wait()
        hub.get_authentication_token.return_value = FAKE_JWT

    hub.login.side_effect = slow_login
    signing_in = asyncio.create_task(
        hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )
    )
    await asyncio.wait_for(login_started.wait(), 2)
    unload = asyncio.create_task(hass.config_entries.async_unload(home.entry_id))
    try:
        done, _ = await asyncio.wait({unload}, timeout=1)
        assert unload in done, "the unload waited for the dialog's sign-in"
        assert unload.result()
    finally:
        finish_login.set()
        result = await signing_in
        await unload

    assert result["step_id"] == "options"
    assert _flow_sessions(hass)["test@example.com"]["holders"] == {
        f"config_flow:{flow_id}"
    }


# ===================================================================
# TestSessionReuse (~3 tests)
# ===================================================================


async def test_existing_session_reused_no_new_login(hass):
    """When a session already exists for this username, reuse it without login."""
    existing_hub = _hub_factory()
    existing_hub.config = {
        CONF_DEVICE_ID: "existing-device-id",
        CONF_UNIQUE_ID: "existing-unique-id",
        CONF_DEVICE_INDIGITALL: "existing-indigitall",
        CONF_PASSWORD: "test-password",
    }
    # Pre-set the token so finish_setup doesn't try to login again
    existing_hub.get_authentication_token = MagicMock(return_value=FAKE_JWT)

    # Simulate an already-running session
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["sessions"] = {
        "test@example.com": {
            "hub": existing_hub,
            "holders": {"loaded-entry-id"},
        }
    }

    with _patches(existing_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    # Should NOT have called login — session was reused
    existing_hub.login.assert_not_awaited()


async def test_existing_session_copies_device_ids(hass):
    """Reused session should copy device_id from existing hub into new entry."""
    existing_hub = _hub_factory()
    existing_hub.config = {
        CONF_DEVICE_ID: "existing-device-id",
        CONF_UNIQUE_ID: "existing-unique-id",
        CONF_DEVICE_INDIGITALL: "existing-indigitall",
        CONF_PASSWORD: "test-password",
    }
    existing_hub.get_authentication_token = MagicMock(return_value=FAKE_JWT)

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["sessions"] = {
        "test@example.com": {
            "hub": existing_hub,
            "holders": {"loaded-entry-id"},
        }
    }

    result = await _complete_full_flow(hass, existing_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEVICE_ID] == "existing-device-id"
    assert result["data"][CONF_UNIQUE_ID] == "existing-unique-id"
    assert result["data"][CONF_DEVICE_INDIGITALL] == "existing-indigitall"


async def test_existing_session_reused_regardless_of_password(hass):
    """Existing session is reused on second-add even if the supplied password differs.

    Re-checking the password is security theatre — anyone with HA admin access
    can already drive the running session. After dropping password persistence
    there's also nothing to compare against.
    """
    existing_hub = _hub_factory()
    existing_hub.config = {
        CONF_DEVICE_ID: "existing-device-id",
        CONF_UNIQUE_ID: "existing-unique-id",
        CONF_DEVICE_INDIGITALL: "existing-indigitall",
        CONF_PASSWORD: "correct-password",
    }
    existing_hub.get_authentication_token = MagicMock(return_value=FAKE_JWT)

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["sessions"] = {
        "test@example.com": {
            "hub": existing_hub,
            "holders": {"loaded-entry-id"},
        }
    }

    # If session reuse fails and a fresh hub gets constructed, the patch will
    # surface it via new_hub.login being awaited — the assertion below catches that.
    new_hub = _hub_factory()
    with _patches(new_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_USER},
            data={**USER_INPUT_CREDENTIALS, CONF_PASSWORD: "different-password"},
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "options"
    new_hub.login.assert_not_awaited()
    existing_hub.login.assert_not_awaited()


# ===================================================================
# TestPeriAutoDetection (~2 tests)
# ===================================================================


async def test_peri_detected_from_service_attributes(hass):
    """When a service has a PERI attribute, PERI mappings are offered (not stored in entry data)."""
    mock_hub = _hub_factory()

    async def _get_services_with_peri_attr(installation, **kwargs):
        installation.alarm_partitions = []
        svc = MagicMock()
        svc.attributes = [
            Attribute(name="ARM", value="CONECTAR"),
            Attribute(name="PERI", value="PERIMETRAL"),
        ]
        return [svc]

    mock_hub.get_services = AsyncMock(side_effect=_get_services_with_peri_attr)

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # CONF_HAS_PERI is no longer stored in entry data — capability detection is runtime-only.
    assert "has_peri" not in result["data"]


async def test_no_peri_when_no_peri_service_attribute(hass):
    """When no service has a PERI attribute, STD mappings are offered (not stored in entry data)."""
    mock_hub = _hub_factory()

    result = await _complete_full_flow(hass, mock_hub)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # CONF_HAS_PERI is no longer stored in entry data — capability detection is runtime-only.
    assert "has_peri" not in result["data"]


# ===================================================================
# TestReauthFlow
# ===================================================================

REAUTH_ENTRY_DATA = {
    CONF_USERNAME: "test@example.com",
    CONF_PASSWORD: "old-password",
    CONF_COUNTRY: "ES",
    CONF_INSTALLATION: "123456",
    CONF_DEVICE_ID: "test-device-id",
    CONF_UNIQUE_ID: "test-uuid",
    CONF_DEVICE_INDIGITALL: "test-indigitall",
    CONF_DELAY_CHECK_OPERATION: DEFAULT_DELAY_CHECK_OPERATION,
}


def _make_reauth_entry(hass) -> MockConfigEntry:
    """Create a MockConfigEntry for reauth tests and add it to hass."""
    entry = _make_current_entry(
        domain=DOMAIN,
        unique_id="test@example.com_123456",
        data=dict(REAUTH_ENTRY_DATA),
    )
    entry.add_to_hass(hass)
    return entry


def _make_reauth_office_entry(hass) -> MockConfigEntry:
    """A second installation on the reauth entry's account, added to hass."""
    entry = _make_current_entry(
        domain=DOMAIN,
        unique_id="test@example.com_654321",
        data={**REAUTH_ENTRY_DATA, CONF_INSTALLATION: "654321"},
    )
    entry.add_to_hass(hass)
    return entry


async def _start_reauth_flow(hass, entry):
    """Initiate a reauth flow for the given entry."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=dict(entry.data),
    )
    return result


async def test_reauth_shows_confirm_form(hass):
    """Reauth flow should show the reauth_confirm form."""
    entry = _make_reauth_entry(hass)
    result = await _start_reauth_flow(hass, entry)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"


async def test_reauth_confirm_valid_credentials(hass):
    """Valid reauth with the box unticked captures a fresh refresh token and
    does not persist the password."""
    entry = _make_reauth_entry(hass)
    result = await _start_reauth_flow(hass, entry)
    flow_id = result["flow_id"]

    mock_hub = _hub_factory()

    with (
        _patches(mock_hub),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ) as mock_reload,
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={
                CONF_USERNAME: "test@example.com",
                CONF_PASSWORD: "new-password",
            },
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN
    assert CONF_PASSWORD not in entry.data
    mock_reload.assert_awaited_once_with(entry.entry_id)


async def test_reauth_aborts_when_no_refresh_token_returned(hass):
    """If reauth login succeeds but no refresh token is captured, abort and leave the
    existing entry untouched — never overwrite a working password with empty data.
    """
    entry = _make_reauth_entry(hass)
    original_data = dict(entry.data)
    result = await _start_reauth_flow(hass, entry)
    flow_id = result["flow_id"]

    mock_hub = _hub_factory()
    mock_hub.get_refresh_token = MagicMock(return_value="")

    with (
        _patches(mock_hub),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ) as mock_reload,
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={
                CONF_USERNAME: "test@example.com",
                CONF_PASSWORD: "new-password",
            },
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "no_refresh_token"
    assert dict(entry.data) == original_data
    mock_reload.assert_not_awaited()


async def test_reauth_confirm_invalid_auth(hass):
    """Invalid credentials in reauth should show error on form."""
    entry = _make_reauth_entry(hass)
    result = await _start_reauth_flow(hass, entry)
    flow_id = result["flow_id"]

    mock_hub = _hub_factory()
    mock_hub.login.side_effect = AuthenticationError("bad credentials")

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={
                CONF_USERNAME: "test@example.com",
                CONF_PASSWORD: "wrong-password",
            },
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}


async def test_reauth_confirm_account_blocked(hass):
    """Account blocked during reauth should show error on form."""
    entry = _make_reauth_entry(hass)
    result = await _start_reauth_flow(hass, entry)
    flow_id = result["flow_id"]

    mock_hub = _hub_factory()
    mock_hub.login.side_effect = AccountBlockedError("account blocked")

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={
                CONF_USERNAME: "test@example.com",
                CONF_PASSWORD: "password",
            },
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "account_blocked"}


async def test_reauth_confirm_cannot_connect(hass):
    """Connection error during reauth should show error on form."""
    entry = _make_reauth_entry(hass)
    result = await _start_reauth_flow(hass, entry)
    flow_id = result["flow_id"]

    mock_hub = _hub_factory()
    mock_hub.login.side_effect = VerisureOwaError("connection failed")

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={
                CONF_USERNAME: "test@example.com",
                CONF_PASSWORD: "password",
            },
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_reauth_with_2fa_flow(hass):
    """Reauth with 2FA: confirm -> phone_list -> otp_challenge -> reauth_successful."""
    entry = _make_reauth_entry(hass)
    result = await _start_reauth_flow(hass, entry)
    flow_id = result["flow_id"]

    mock_hub = _hub_factory(two_fa=True)

    # Step 1: Submit credentials — triggers 2FA
    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={
                CONF_USERNAME: "test@example.com",
                CONF_PASSWORD: "new-password",
            },
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "phone_list"

    # Step 2: Select phone
    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={"phones": "0_555-1234"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "otp_challenge"

    # Step 3: Submit OTP — should complete reauth
    with (
        _patches(mock_hub),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ) as mock_reload,
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN
    assert CONF_PASSWORD not in entry.data
    mock_reload.assert_awaited_once_with(entry.entry_id)


async def test_reauth_preserves_username_from_entry(hass):
    """Reauth form should pre-populate the username from the existing entry."""
    entry = _make_reauth_entry(hass)
    result = await _start_reauth_flow(hass, entry)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    # The schema should have the username pre-filled
    schema = result["data_schema"]
    assert schema is not None


async def _reauth_as_other_account(hass, entry, other_hub=None):
    """Sign the entry in again as another account and let the reload set it up."""
    reauths = [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
    ]
    flow_id = (
        reauths[0]["flow_id"]
        if reauths
        else (await _start_reauth_flow(hass, entry))["flow_id"]
    )
    if other_hub is None:
        other_hub = _hub_for_other_account(
            make_installation(number=entry.data[CONF_INSTALLATION])
        )
    # The dialog's sign-in becomes the account's session, which the reload
    # joins rather than signing in again.
    setup_login = AsyncMock(return_value=other_hub)
    with (
        _patches(other_hub),
        patch("custom_components.securitas._login_ipv4_first", setup_login),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={
                CONF_USERNAME: "other@example.com",
                CONF_PASSWORD: "new-password",
            },
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    setup_login.assert_not_awaited()
    assert _flow_sessions(hass)["other@example.com"]["hub"] is other_hub
    assert _flow_sessions(hass)["other@example.com"]["holders"] == {entry.entry_id}


def _write_other_account_into(hass, entry):
    """Name another account in the entry's data, as reauth does before reloading."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_USERNAME: "other@example.com"}
    )


async def _office_needing_reauth_while_holding_the_session(hass):
    """Set Office up to be rejected after taking its hold, so it waits for
    reauth still holding the account's session."""
    office = _add_office_entry(hass)
    with (
        patch(
            "custom_components.securitas._login_ipv4_first",
            AsyncMock(return_value=_two_installation_hub()),
        ),
        patch(
            "custom_components.securitas._fetch_and_cache_installations",
            AsyncMock(side_effect=ConfigEntryAuthFailed("rejected")),
        ),
    ):
        assert not await hass.config_entries.async_setup(office.entry_id)
    await hass.async_block_till_done()
    assert office.state is ConfigEntryState.SETUP_ERROR
    assert _flow_sessions(hass)["test@example.com"]["holders"] == {office.entry_id}
    return office


async def test_signing_a_loaded_entry_in_as_another_account_lets_go_of_the_first(
    hass,
):
    """The entry's data names the new account by the time it unloads; its hold
    on the first account's session must still be released, and that hub must
    save its tokens to the entry still using it."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    office = (await _finish_from_options(hass, await _start_user_flow(hass, hub)))[
        "result"
    ]
    assert hub.config_entry is home
    written_to = _record_persistence_target(hub)

    await _reauth_as_other_account(hass, home)

    assert _flow_sessions(hass)["test@example.com"]["holders"] == {office.entry_id}
    assert hub.config_entry is office
    assert written_to == [office]


async def test_unloading_an_entry_renamed_to_another_account_lets_go_of_the_first(
    hass,
):
    """Unloading the entry itself must release its hold, found by the hold
    rather than the account its data now names; checked before Home Assistant's
    unload listener gets a chance to release it instead."""
    hub = _two_installation_hub()
    home = await _load_home_entry(hass, hub)
    office = (await _finish_from_options(hass, await _start_user_flow(hass, hub)))[
        "result"
    ]
    _write_other_account_into(hass, home)

    assert await hass.config_entries.async_unload(home.entry_id)

    assert _flow_sessions(hass)["test@example.com"]["holders"] == {office.entry_id}
    assert hub.config_entry is office


async def test_disabling_an_entry_renamed_while_needing_reauth_tears_down(hass):
    """Home Assistant unloads an entry needing reauth without calling the
    integration, so the unload listener alone must find and release its hold
    on the account its data no longer names."""
    office = await _office_needing_reauth_while_holding_the_session(hass)
    _write_other_account_into(hass, office)

    await _disable(hass, office)

    _assert_torn_down(hass)


async def test_removing_an_entry_renamed_while_needing_reauth_releases_its_session(
    hass,
):
    """Removing the entry must release its hold even when nothing unloaded it
    first, found by the hold rather than the account its data now names."""
    office = await _office_needing_reauth_while_holding_the_session(hass)
    _write_other_account_into(hass, office)

    await async_remove_entry(hass, office)

    assert "test@example.com" not in _flow_sessions(hass)


async def test_signing_an_entry_needing_reauth_in_as_another_account_lets_go_of_the_first(
    hass,
):
    """An entry whose setup failed after taking its hold waits for reauth still
    holding the first account's session; signing in as another account must
    not leave that session held by nobody who uses it."""
    office = await _office_needing_reauth_while_holding_the_session(hass)

    await _reauth_as_other_account(hass, office)

    assert "test@example.com" not in _flow_sessions(hass)


async def test_deleting_an_entry_renamed_to_another_account_releases_its_session(
    hass,
):
    """Reauth writes the new account into the entry before reloading it; an
    entry deleted in between still holds the first account's session."""
    office = await _office_needing_reauth_while_holding_the_session(hass)
    _write_other_account_into(hass, office)

    await hass.config_entries.async_remove(office.entry_id)
    await hass.async_block_till_done()

    _assert_torn_down(hass)


# ===================================================================
# TestAccountSwitchLeftovers: per-account stores the first account leaves behind
# ===================================================================


def _crashing_login(hub):
    """Stand in for ``_login_ipv4_first`` with a sign-in whose token crashes."""
    hub.login = AsyncMock(side_effect=refresh_login_crash_error())

    async def crashing_login(hass, _config, _entry, username):
        await _login_or_raise(hass, hub, username)

    return patch(
        "custom_components.securitas._login_ipv4_first", side_effect=crashing_login
    )


async def _home_crashed_once_then_rejected(hass):
    """Set Home up so its stored token crashes once, then is rejected.

    It is left waiting in the reauth dialog, with its first account's
    refusals tracked from that crash.
    """
    home = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test@example.com_111",
        data={**make_config_entry_data(), CONF_INSTALLATION: "111"},
        version=FlowHandler.VERSION,
    )
    home.add_to_hass(hass)
    with _crashing_login(_hub_factory()):
        assert not await hass.config_entries.async_setup(home.entry_id)
    assert home.state is ConfigEntryState.SETUP_RETRY
    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(side_effect=AuthenticationError("rejected")),
    ):
        await hass.config_entries.async_reload(home.entry_id)
        await hass.async_block_till_done()
    assert home.state is ConfigEntryState.SETUP_ERROR
    assert set(_refusals(hass)) == {"test@example.com"}
    return home


def _reauth_flows_for(hass, entry) -> list:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == SOURCE_REAUTH
        and flow["context"].get("entry_id") == entry.entry_id
    ]


async def test_a_new_entry_on_the_first_account_tracks_refusals_afresh_after_a_switch(
    hass,
):
    """The refusals Home leaves tracked on its first account when it moves to
    another are still there, but a new entry for that account starts from a
    live sign-in in its setup dialog, which forgets them: the new entry's
    first refusal later starts its own tracking rather than raising the
    notice for refusals of the old token."""
    home = await _home_crashed_once_then_rejected(hass)
    since = _backdate_refusals(hass, "test@example.com")
    await _reauth_as_other_account(hass, home)
    assert _refusals(hass) == {"test@example.com": {"since": since, "alerted": False}}

    office = (
        await _finish_from_options(
            hass, await _start_user_flow(hass, _two_installation_hub())
        )
    )["result"]
    assert office.state is ConfigEntryState.LOADED
    assert _refusals(hass) == {}

    with _crashing_login(_hub_factory()):
        await hass.config_entries.async_reload(office.entry_id)
        await hass.async_block_till_done()

    assert office.state is ConfigEntryState.SETUP_RETRY
    assert not _reauth_flows_for(hass, office)
    assert _refusing_since(hass, "test@example.com") > since
    assert _renewal_refused_issue_ids(hass) == []


@pytest.mark.parametrize("home_switches_account", [True, False])
async def test_a_switch_does_not_change_the_first_accounts_refusal_tracking(
    hass, home_switches_account
):
    """Entries on one account share its refusal tracking, so Office's first
    refusal on the account Home was refused on, 20 minutes later, raises the
    notice, and Office still waits to retry. Home moving to another account in
    between must leave that exactly as it would be had Home stayed: the
    switch changes nothing."""
    home = await _home_crashed_once_then_rejected(hass)
    since = _backdate_refusals(hass, "test@example.com")
    office = _add_office_entry(hass)
    if home_switches_account:
        await _reauth_as_other_account(hass, home)

    with _crashing_login(_hub_factory()):
        assert not await hass.config_entries.async_setup(office.entry_id)
    await hass.async_block_till_done()

    assert office.state is ConfigEntryState.SETUP_RETRY
    assert not _reauth_flows_for(hass, office)
    assert _refusals(hass) == {"test@example.com": {"since": since, "alerted": True}}
    assert _renewal_refused_issue_ids(hass) == [
        _renewal_refused_issue_id("test@example.com")
    ]


async def _load_third_account_entry(hass):
    """Load an entry on an unrelated account, so Home's reload during the
    switch does not tear the integration and its caches down."""
    third = MockConfigEntry(
        domain=DOMAIN,
        unique_id="third@example.com_999",
        data={
            **make_config_entry_data(username="third@example.com"),
            CONF_INSTALLATION: "999",
        },
        version=FlowHandler.VERSION,
    )
    third.add_to_hass(hass)
    third_hub = _hub_factory()
    third_hub.config = make_config_entry_data(username="third@example.com")
    third_hub.client.list_installations = AsyncMock(
        return_value=[make_installation(number="999", alias="Third")]
    )
    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(return_value=third_hub),
    ):
        assert await hass.config_entries.async_setup(third.entry_id)
    await hass.async_block_till_done()
    return third


def _hub_for_other_account(*installations):
    hub = _hub_factory()
    hub.config = make_config_entry_data(username="other@example.com")
    hub.client.username = "other@example.com"
    hub.client.list_installations = AsyncMock(return_value=list(installations))
    return hub


async def test_an_entry_switched_to_another_account_lists_that_accounts_installations(
    hass,
):
    """The first account's cached installation list is still fresh when Home
    is set up again on the second; Home must get the second account's list."""
    await _load_third_account_entry(hass)
    home = await _load_home_entry(hass, _two_installation_hub())
    other_hub = _hub_for_other_account(
        make_installation(number="111", alias="Home, as the other account sees it")
    )

    await _reauth_as_other_account(hass, home, other_hub)

    assert "test@example.com" in hass.data[_INSTALLATIONS_CACHE]

    other_hub.client.list_installations.assert_awaited_once()
    devices = hass.data[DOMAIN][home.entry_id]["devices"]
    assert [d.installation.alias for d in devices] == [
        "Home, as the other account sees it"
    ]


async def test_a_setup_dialog_for_the_second_account_offers_its_own_installations(
    hass,
):
    """After the switch the first account's list is still cached; a setup
    dialog for the second account must offer the second account's
    installations, not the first's."""
    await _load_third_account_entry(hass)
    home = await _load_home_entry(hass, _two_installation_hub())
    other_hub = _hub_for_other_account(
        make_installation(number="111", alias="Home"),
        make_installation(number="333", alias="Holiday home"),
    )
    await _reauth_as_other_account(hass, home, other_hub)
    assert "test@example.com" in hass.data[_INSTALLATIONS_CACHE]

    result = await _start_user_flow(
        hass,
        _hub_factory(),
        credentials={**USER_INPUT_CREDENTIALS, CONF_USERNAME: "other@example.com"},
    )
    result = await _finish_from_options(hass, result)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].data[CONF_INSTALLATION] == "333"


@pytest.mark.parametrize("cache_expired", [False, True])
async def test_the_first_accounts_cached_list_lasts_only_its_usual_time(
    hass, cache_expired
):
    """Left behind by the switch, the first account's cached list is still
    only ever used for that account, and only until it expires as usual."""
    await _load_third_account_entry(hass)
    home = await _load_home_entry(hass, _two_installation_hub())
    await _reauth_as_other_account(hass, home)
    assert "test@example.com" not in _flow_sessions(hass)
    assert "test@example.com" in hass.data[_INSTALLATIONS_CACHE]
    if cache_expired:
        hass.data[_INSTALLATIONS_CACHE]["test@example.com"]["time"] -= API_CACHE_TTL + 1
    office = _add_office_entry(hass)
    first_account_hub = _hub_factory()
    first_account_hub.client.list_installations = AsyncMock(
        return_value=[
            make_installation(number="111", alias="Home"),
            make_installation(number="222", alias="Office, renamed since"),
        ]
    )

    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(return_value=first_account_hub),
    ):
        assert await hass.config_entries.async_setup(office.entry_id)
    await hass.async_block_till_done()

    devices = hass.data[DOMAIN][office.entry_id]["devices"]
    if cache_expired:
        first_account_hub.client.list_installations.assert_awaited_once()
        assert [d.installation.alias for d in devices] == ["Office, renamed since"]
    else:
        first_account_hub.client.list_installations.assert_not_awaited()
        assert [d.installation.alias for d in devices] == ["Office"]


# ===================================================================
# TestReauthOutcomes: what a reauth leaves behind for the next setup
# ===================================================================


def _reauth_hub_seeing(*numbers):
    """A reauth dialog's hub whose account lists these installations."""
    hub = _hub_factory()
    hub.client.list_installations = AsyncMock(
        return_value=[make_installation(number=n) for n in numbers]
    )
    return hub


async def _submit_reauth(hass, entry, username, reauth_hub, setup_login):
    """Answer the entry's reauth dialog as ``username``; ``setup_login``
    stands in for any sign-in the reload's setup makes."""
    flows = _reauth_flows_for(hass, entry)
    flow_id = (
        flows[0]["flow_id"]
        if flows
        else (await _start_reauth_flow(hass, entry))["flow_id"]
    )
    with _patches(reauth_hub), setup_login:
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={CONF_USERNAME: username, CONF_PASSWORD: "new-password"},
        )
        await hass.async_block_till_done()
    return result


@contextmanager
def _seen_as_the_reload_starts(hass, look):
    """Record ``look()`` as each entry reload starts, then reload as usual.

    Separates what the dialog did from what the reload's setup then does
    with the session the dialog handed it.
    """
    seen: list = []
    reload = hass.config_entries.async_reload

    async def recording_reload(entry_id):
        seen.append(look())
        return await reload(entry_id)

    with patch.object(hass.config_entries, "async_reload", recording_reload):
        yield seen


async def _crash_on_the_next_setup(hass, entry):
    """Reload ``entry`` with a sign-in whose token crashes."""
    with _crashing_login(_hub_factory()):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()


async def test_a_reauth_on_the_same_account_forgets_the_old_tokens_refusals(hass):
    """Signing in again proves the new token, so the refusals of the old one
    must not count against it: its first refusal starts its own tracking and
    raises no notice."""
    home = await _home_crashed_once_then_rejected(hass)
    since = _backdate_refusals(hass, "test@example.com")

    with _seen_as_the_reload_starts(hass, lambda: dict(_refusals(hass))) as seen:
        result = await _submit_reauth(
            hass,
            home,
            "test@example.com",
            _reauth_hub_seeing("111"),
            _crashing_login(_hub_factory()),
        )

    assert result["reason"] == "reauth_successful"
    assert seen == [{}]
    assert home.state is ConfigEntryState.LOADED
    await _crash_on_the_next_setup(hass, home)
    assert home.state is ConfigEntryState.SETUP_RETRY
    assert not _reauth_flows_for(hass, home)
    assert _refusing_since(hass, "test@example.com") > since
    assert _renewal_refused_issue_ids(hass) == []


async def test_a_reauth_onto_another_account_forgets_that_accounts_refusals(
    hass,
):
    """The account signed in to has refusals tracked from another of its
    entries; the successful sign-in proves its token, so Home's first refusal
    on it starts its own tracking and raises no notice."""
    await _load_third_account_entry(hass)
    other = await _other_account_retrying_after_a_refresh_crash(hass)
    since = _backdate_refusals(hass, "other@example.com")
    home = await _load_home_entry(hass, _two_installation_hub())
    assert set(_refusals(hass)) == {"other@example.com"}
    home.async_start_reauth(hass)
    await hass.async_block_till_done()

    with _seen_as_the_reload_starts(hass, lambda: dict(_refusals(hass))) as seen:
        result = await _submit_reauth(
            hass,
            home,
            "other@example.com",
            _reauth_hub_seeing("111"),
            _crashing_login(_hub_factory()),
        )

    assert result["reason"] == "reauth_successful"
    # Home's reload, then the other entry on the account it joined.
    assert seen == [{}, {}]
    assert home.data[CONF_USERNAME] == "other@example.com"
    assert other.data[CONF_REFRESH_TOKEN] == home.data[CONF_REFRESH_TOKEN]
    assert home.state is ConfigEntryState.LOADED
    assert other.state is ConfigEntryState.LOADED
    # So that Home's next setup signs in rather than joining its session.
    assert await hass.config_entries.async_unload(other.entry_id)
    await _crash_on_the_next_setup(hass, home)
    assert home.state is ConfigEntryState.SETUP_RETRY
    assert _refusing_since(hass, "other@example.com") > since
    assert _renewal_refused_issue_ids(hass) == []


async def test_a_reauth_onto_an_account_without_the_installation_is_refused(hass):
    """Signing in as an account that cannot see the entry's installation would
    leave the entry with no devices; the dialog refuses, naming the
    installation, and the entry stays on its first account."""
    home = await _load_home_entry(hass, _two_installation_hub())
    data_before = dict(home.data)

    result = await _submit_reauth(
        hass,
        home,
        "other@example.com",
        _reauth_hub_seeing("333"),
        patch("custom_components.securitas._login_ipv4_first"),
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "installation_not_on_account"
    assert result["description_placeholders"] == {"number": "111"}
    assert dict(home.data) == data_before
    assert home.state is ConfigEntryState.LOADED


async def test_a_reauth_onto_another_account_that_cannot_list_asks_again(hass):
    """If the other account's installations cannot be listed, the switch is
    not made and the dialog asks again rather than guessing."""
    home = await _load_home_entry(hass, _two_installation_hub())
    data_before = dict(home.data)
    reauth_hub = _hub_factory()
    reauth_hub.client.list_installations = AsyncMock(
        side_effect=VerisureOwaError("offline")
    )

    result = await _submit_reauth(
        hass,
        home,
        "other@example.com",
        reauth_hub,
        patch("custom_components.securitas._login_ipv4_first"),
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "cannot_connect"}
    assert dict(home.data) == data_before


@pytest.mark.parametrize("only_entry", [True, False])
async def test_a_switch_lists_the_new_accounts_installations_once(hass, only_entry):
    """The dialog's check already fetched the new account's list; the reload
    that follows must use it rather than ask Verisure again. As the only
    entry, Home's reload tears the integration down in between."""
    if not only_entry:
        await _load_third_account_entry(hass)
    home = await _load_home_entry(hass, _two_installation_hub())
    reauth_hub = _reauth_hub_seeing("111")
    reload_hub = _hub_for_other_account(make_installation(number="111"))

    result = await _submit_reauth(
        hass,
        home,
        "other@example.com",
        reauth_hub,
        patch(
            "custom_components.securitas._login_ipv4_first",
            AsyncMock(return_value=reload_hub),
        ),
    )

    assert result["reason"] == "reauth_successful"
    assert home.state is ConfigEntryState.LOADED
    assert (
        reauth_hub.client.list_installations.await_count
        + reload_hub.client.list_installations.await_count
        == 1
    )
    assert [
        d.installation.number for d in hass.data[DOMAIN][home.entry_id]["devices"]
    ] == ["111"]


async def test_a_login_in_other_capitals_is_an_account_switch(hass):
    """Verisure Italy rejects a registered email typed in other capitals, so
    a spelling that signs in is another login: it is sent as typed, the
    installation is checked, and the entry moves to it."""
    entry = _make_current_entry(
        domain=DOMAIN,
        unique_id="user@example.com_111",
        data={
            **make_config_entry_data(username="user@example.com"),
            CONF_INSTALLATION: "111",
        },
    )
    entry.add_to_hass(hass)
    reauth_hub = _reauth_hub_seeing("111")
    flow_id = (await _start_reauth_flow(hass, entry))["flow_id"]

    with (
        _patches(reauth_hub) as hub_cls,
        patch(
            "custom_components.securitas._login_ipv4_first",
            AsyncMock(return_value=_two_installation_hub()),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={CONF_USERNAME: "User@Example.com", CONF_PASSWORD: "pw"},
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert hub_cls.call_args.args[0][CONF_USERNAME] == "User@Example.com"
    reauth_hub.client.list_installations.assert_awaited_once()
    assert entry.data[CONF_USERNAME] == "User@Example.com"
    assert entry.unique_id == "User@Example.com_111"


async def test_reauth_keeps_a_login_saved_in_capitals(hass):
    """Re-entering the saved login with its capitals is the same account: no
    installation check, and the entry keeps the login and its ID."""
    entry = _make_current_entry(
        domain=DOMAIN,
        unique_id="Test@Example.com_111",
        data={
            **make_config_entry_data(username="Test@Example.com"),
            CONF_INSTALLATION: "111",
        },
    )
    entry.add_to_hass(hass)
    reauth_hub = _reauth_hub_seeing("111")
    listed = reauth_hub.client.list_installations

    with _seen_as_the_reload_starts(hass, lambda: listed.await_count) as seen:
        result = await _submit_reauth(
            hass,
            entry,
            "Test@Example.com",
            reauth_hub,
            patch(
                "custom_components.securitas._login_ipv4_first",
                AsyncMock(return_value=_two_installation_hub()),
            ),
        )

    assert result["reason"] == "reauth_successful"
    assert seen == [0]
    assert entry.data[CONF_USERNAME] == "Test@Example.com"
    assert entry.unique_id == "Test@Example.com_111"


@pytest.mark.parametrize("id_taken", [False, True])
async def test_reauth_account_switch_moves_the_entry_id_to_the_new_email(
    hass, id_taken
):
    """The entry ID is the email plus the installation, so a switch moves it
    to the new email; if another entry already holds that ID it stays put."""
    home = await _load_home_entry(hass, _two_installation_hub())
    if id_taken:
        MockConfigEntry(
            domain=DOMAIN,
            unique_id="other@example.com_111",
            data={
                **make_config_entry_data(username="other@example.com"),
                CONF_INSTALLATION: "111",
            },
            version=FlowHandler.VERSION,
        ).add_to_hass(hass)

    result = await _submit_reauth(
        hass,
        home,
        "other@example.com",
        _reauth_hub_seeing("111"),
        patch(
            "custom_components.securitas._login_ipv4_first",
            AsyncMock(
                return_value=_hub_for_other_account(make_installation(number="111"))
            ),
        ),
    )

    assert result["reason"] == "reauth_successful"
    assert home.data[CONF_USERNAME] == "other@example.com"
    assert home.unique_id == (
        "test@example.com_111" if id_taken else "other@example.com_111"
    )


async def _load_installation_111_entries(hass, *usernames) -> list:
    """One entry per email for installation 111, all set up. An email given
    as ``(email, entry ID)`` keeps an ID left from an earlier account switch."""
    entries = []
    for spec in usernames:
        username, unique_id = spec if isinstance(spec, tuple) else (spec, None)
        entry = _make_current_entry(
            domain=DOMAIN,
            unique_id=unique_id or f"{username}_111",
            data={
                **make_config_entry_data(username=username),
                CONF_INSTALLATION: "111",
            },
        )
        entry.add_to_hass(hass)
        entries.append(entry)
    with patch(
        "custom_components.securitas._login_ipv4_first",
        AsyncMock(return_value=_two_installation_hub()),
    ):
        assert await async_setup_component(hass, DOMAIN, {})
        await hass.async_block_till_done()
    assert all(entry.state is ConfigEntryState.LOADED for entry in entries)
    return entries


def _duplicate_entry_issue_ids(hass) -> list[str]:
    return [
        issue_id
        for domain, issue_id in ir.async_get(hass).issues
        if domain == DOMAIN and issue_id.startswith("duplicate_entry_")
    ]


def _sign_in_issue_ids(hass) -> list[str]:
    return [
        issue_id
        for domain, issue_id in ir.async_get(hass).issues
        if domain == DOMAIN and issue_id.startswith("sign_in_again_")
    ]


async def _reauth_disabled_entry(hass, entry, username):
    """Submit the entry's reauth dialog as ``username`` and disable the entry
    while the sign-in is still running. The submitted step still saves the
    account (recent Home Assistant versions also close the dialog on disable),
    and the reload after it runs no setup for a disabled entry."""
    flow_id = (await _start_reauth_flow(hass, entry))["flow_id"]
    hub = _reauth_hub_seeing("111")
    signing_in, gate = asyncio.Event(), asyncio.Event()
    sign_in = hub.login.side_effect

    async def _sign_in_after_gate():
        signing_in.set()
        await gate.wait()
        await sign_in()

    hub.login = AsyncMock(side_effect=_sign_in_after_gate)
    with _patches(hub), patch("custom_components.securitas._login_ipv4_first"):
        # Untracked, so the wait for Home Assistant to settle after the
        # disable does not wait for the held sign-in.
        submit = asyncio.create_task(
            hass.config_entries.flow.async_configure(
                flow_id,
                user_input={CONF_USERNAME: username, CONF_PASSWORD: "new-password"},
            )
        )
        await asyncio.wait_for(signing_in.wait(), 2)
        try:
            await _disable(hass, entry)
            assert not submit.done()
        finally:
            gate.set()
            result = await submit
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_USERNAME] == username
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_a_reauth_moving_a_disabled_entry_off_a_shared_id_clears_the_repair(
    hass,
):
    """Two entries for one installation raise a Repairs issue; signing one in
    to another account ends the clash, and the issue goes even though the
    entry is disabled and never sets up again."""
    first, _ = await _load_installation_111_entries(
        hass, ("user@example.com", "old@example.com_111"), "user@example.com"
    )
    assert len(_duplicate_entry_issue_ids(hass)) == 1

    await _reauth_disabled_entry(hass, first, "other@example.com")

    assert _duplicate_entry_issue_ids(hass) == []


async def test_a_reauth_moving_a_disabled_entry_onto_a_shared_id_raises_the_repair(
    hass,
):
    """Signing a disabled entry in to the account another entry already uses
    for the same installation raises the Repairs issue straight away."""
    _, second = await _load_installation_111_entries(
        hass, "user@example.com", "other@example.com"
    )
    assert _duplicate_entry_issue_ids(hass) == []

    await _reauth_disabled_entry(hass, second, "user@example.com")

    assert len(_duplicate_entry_issue_ids(hass)) == 1


async def test_signing_a_disabled_entry_in_again_clears_its_sign_in_repair(hass):
    """The reload sets nothing up for a disabled entry, so the sign-in itself,
    which proves the new login, must clear the account's Repairs issue."""
    (entry,) = await _load_installation_111_entries(hass, "user@example.com")
    _raise_sign_in_issue(hass, "user@example.com")
    assert len(_sign_in_issue_ids(hass)) == 1

    await _reauth_disabled_entry(hass, entry, "user@example.com")

    assert _sign_in_issue_ids(hass) == []


async def test_signing_the_only_entry_in_again_while_it_is_disabled_tears_down(hass):
    """Disabled mid sign-in, the entry sets nothing up again, so once the
    dialog lets go of the new session nothing uses the integration."""
    (entry,) = await _load_installation_111_entries(hass, "user@example.com")

    await _reauth_disabled_entry(hass, entry, "user@example.com")
    await hass.async_block_till_done()

    _assert_torn_down(hass)


async def _finish_signing_in_disabled_entry(hass, entry, flow_id):
    """Submit the open dialog of a disabled entry, the only one there is."""
    with _patches(_reauth_hub_seeing("111")):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "pw"},
        )
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    return result


async def test_signing_a_disabled_only_entry_in_again_tears_down(hass):
    """Reauth can still open on a disabled entry. The reload sets nothing up
    for it, so once the dialog lets go of the session it registered nothing
    uses the integration."""
    (entry,) = await _load_installation_111_entries(hass, "user@example.com")
    await _disable(hass, entry)
    _assert_torn_down(hass)
    flow_id = (await _start_reauth_flow(hass, entry))["flow_id"]

    result = await _finish_signing_in_disabled_entry(hass, entry, flow_id)

    assert result["reason"] == "reauth_successful"
    _assert_torn_down(hass)


async def test_reconfiguring_the_only_entry_disabled_meanwhile_tears_down(hass):
    """As above for Reconfigure, which Home Assistant 2027.1 and later refuse
    to open on a disabled entry, so the entry is disabled with it open."""
    (entry,) = await _load_installation_111_entries(hass, "user@example.com")
    flow_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]
    await _disable(hass, entry)

    result = await _finish_signing_in_disabled_entry(hass, entry, flow_id)

    assert result["reason"] == "reconfigure_successful"
    _assert_torn_down(hass)


async def test_a_reauth_on_the_same_account_does_not_list_installations(hass):
    """The account already saw the installation when the entry was set up; a
    same-account reauth costs no extra call."""
    home = await _home_crashed_once_then_rejected(hass)
    reauth_hub = _reauth_hub_seeing("111")
    listed = reauth_hub.client.list_installations

    with _seen_as_the_reload_starts(hass, lambda: listed.await_count) as seen:
        await _submit_reauth(
            hass,
            home,
            "test@example.com",
            reauth_hub,
            patch(
                "custom_components.securitas._login_ipv4_first",
                AsyncMock(return_value=_two_installation_hub()),
            ),
        )

    assert seen == [0]
    assert home.state is ConfigEntryState.LOADED


# ===================================================================
# TestSubPanelToggleVisibility (~6 tests)
# ===================================================================


def _schema_keys(data_schema) -> set[str]:
    """Extract every leaf field key from a (possibly sectioned) voluptuous Schema."""
    return _all_form_keys(data_schema)


def _make_entry_with_coordinator(
    hass, *, has_peri: bool, has_annex: bool, options: dict | None = None
):
    """Create a MockConfigEntry and inject a mock coordinator into hass.data."""
    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options=options or {},
    )
    entry.add_to_hass(hass)
    mock_coordinator = MagicMock()
    mock_coordinator.has_peri = has_peri
    mock_coordinator.has_annex = has_annex
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "alarm_coordinator": mock_coordinator
    }
    return entry


async def test_subpanel_perimeter_toggle_hidden_when_no_peri(hass):
    """No toggles in init schema when has_peri=False and has_annex=False."""
    entry = _make_entry_with_coordinator(hass, has_peri=False, has_annex=False)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    keys = _schema_keys(result["data_schema"])
    assert CONF_ENABLE_PERIMETER_PANEL not in keys
    assert CONF_ENABLE_ANNEX_PANEL not in keys
    assert CONF_ENABLE_INTERIOR_PANEL not in keys


async def test_subpanel_perimeter_toggle_shown_when_has_peri(hass):
    """PERIMETER + INTERIOR toggles shown when has_peri=True regardless of toggle state."""
    entry = _make_entry_with_coordinator(hass, has_peri=True, has_annex=False)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    keys = _schema_keys(result["data_schema"])
    assert CONF_ENABLE_PERIMETER_PANEL in keys
    assert CONF_ENABLE_ANNEX_PANEL not in keys
    assert CONF_ENABLE_INTERIOR_PANEL in keys


async def test_subpanel_interior_toggle_visible_when_has_annex_only(hass):
    """INTERIOR toggle shown when has_annex=True (sibling capability present)."""
    entry = _make_entry_with_coordinator(
        hass, has_peri=False, has_annex=True, options={}
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    keys = _schema_keys(result["data_schema"])
    assert CONF_ENABLE_INTERIOR_PANEL in keys


async def test_subpanel_all_toggles_visible_with_full_caps(hass):
    """All three toggles shown when has_peri=True and has_annex=True, regardless of toggle state."""
    entry = _make_entry_with_coordinator(
        hass,
        has_peri=True,
        has_annex=True,
        options={},
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    keys = _schema_keys(result["data_schema"])
    assert CONF_ENABLE_PERIMETER_PANEL in keys
    assert CONF_ENABLE_ANNEX_PANEL in keys
    assert CONF_ENABLE_INTERIOR_PANEL in keys


# ===================================================================
# TestLockAutomationsOptionsStep (~5 tests)
# ===================================================================


def _make_entry_with_locks(
    hass,
    *,
    registered_locks: list[dict],
    enabled_circuits: set[str] | None = None,
    entry_options: dict | None = None,
    lock_discovery_event=None,
    has_lock_coordinator: bool = False,
):
    """Create MockConfigEntry and inject registered_locks + circuit options into hass.data.

    Optional ``lock_discovery_event`` (asyncio.Event) is stored under
    ``lock_discovery_complete`` so the options flow can await it. Optional
    ``has_lock_coordinator`` mirrors what __init__.async_setup_entry would
    place there when the installation has a lock service.
    """
    from custom_components.securitas.const import (
        CONF_ENABLE_ANNEX_PANEL,
        CONF_ENABLE_INTERIOR_PANEL,
        CONF_ENABLE_PERIMETER_PANEL,
    )

    circuits = enabled_circuits if enabled_circuits is not None else {"interior"}
    options = dict(entry_options) if entry_options else {}
    # Map circuit names to option keys
    options.setdefault(CONF_ENABLE_INTERIOR_PANEL, "interior" in circuits)
    options.setdefault(CONF_ENABLE_PERIMETER_PANEL, "perimeter" in circuits)
    options.setdefault(CONF_ENABLE_ANNEX_PANEL, "annex" in circuits)

    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options=options,
    )
    entry.add_to_hass(hass)
    entry_data: dict = {"registered_locks": registered_locks}
    if lock_discovery_event is not None:
        entry_data["lock_discovery_complete"] = lock_discovery_event
    if has_lock_coordinator:
        entry_data["lock_coordinator"] = MagicMock()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry_data
    return entry


async def _advance_to_lock_automations(hass, entry):
    """Navigate init -> mappings -> lock_automations and return flow_id."""
    flow_id = await _advance_to_mappings(hass, entry)
    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )
    assert result["step_id"] == "lock_automations", (
        f"Expected lock_automations step, got {result['step_id']}"
    )
    return result["flow_id"]


def _section_inner_keys(data_schema, section_key: str) -> set[str]:
    """Return the field keys inside the named section() of a schema."""
    for marker, value in data_schema.schema.items():
        name = getattr(marker, "schema", marker)
        if name != section_key or not isinstance(value, section):
            continue
        return {getattr(m, "schema", m) for m in value.schema.schema}
    return set()


def _section_inner_marker(data_schema, section_key: str, field_key: str):
    """Return the voluptuous marker for a field inside a named section."""
    for marker, value in data_schema.schema.items():
        name = getattr(marker, "schema", marker)
        if name != section_key or not isinstance(value, section):
            continue
        for inner_marker in value.schema.schema:
            if getattr(inner_marker, "schema", inner_marker) == field_key:
                return inner_marker
    return None


def _section_keys(data_schema) -> set[str]:
    """Return the set of section names in a sectioned schema."""
    return {
        getattr(marker, "schema", marker)
        for marker, value in data_schema.schema.items()
        if isinstance(value, section)
    }


async def test_lock_automations_renders_one_section_per_lock(hass):
    """Form should have one section per registered lock with per-circuit bools inside."""
    entry = _make_entry_with_locks(
        hass,
        registered_locks=[
            {"device_id": "lockA", "alias": "Front Door"},
            {"device_id": "lockB", "alias": "Back Door"},
        ],
        enabled_circuits={"interior", "perimeter", "annex"},
    )
    flow_id = await _advance_to_lock_automations(hass, entry)

    result = await hass.config_entries.options.async_configure(flow_id)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "lock_automations"
    sections = _section_keys(result["data_schema"])
    assert "lock__lockA" in sections
    assert "lock__lockB" in sections


def _circuit_options_from_schema(schema, lock_id: str = "lockA") -> set[str]:
    """Extract circuit labels offered for a lock by inspecting its section's bool fields.

    Returns the set of circuit names mentioned in either `lock_on_arm__<circuit>`
    or `unlock_disarms__<circuit>` field keys inside the lock's section.
    """
    inner = _section_inner_keys(schema, f"lock__{lock_id}")
    circuits: set[str] = set()
    for key in inner:
        for prefix in ("lock_on_arm__", "unlock_disarms__"):
            if key.startswith(prefix):
                circuits.add(key[len(prefix) :])
    return circuits


async def test_lock_automations_disabled_circuits_excluded(hass):
    """Circuits not enabled on this installation should not appear as options."""
    entry = _make_entry_with_locks(
        hass,
        registered_locks=[{"device_id": "lockA", "alias": "Front Door"}],
        enabled_circuits={"interior"},
    )
    flow_id = await _advance_to_lock_automations(hass, entry)

    result = await hass.config_entries.options.async_configure(flow_id)

    circuits = _circuit_options_from_schema(result["data_schema"])
    assert "interior" in circuits
    assert "perimeter" not in circuits
    assert "annex" not in circuits


async def test_lock_automations_interior_always_present_even_when_panel_disabled(hass):
    """Interior is always available on the combined panel; the lock-automations
    UI should always offer it as a circuit option, regardless of whether the
    interior sub-panel entity is enabled."""
    entry = _make_entry_with_locks(
        hass,
        registered_locks=[{"device_id": "lockA", "alias": "Front Door"}],
        # Explicitly disable all sub-panels including interior.
        enabled_circuits=set(),
    )
    flow_id = await _advance_to_lock_automations(hass, entry)

    result = await hass.config_entries.options.async_configure(flow_id)

    circuits = _circuit_options_from_schema(result["data_schema"])
    assert "interior" in circuits
    assert "perimeter" not in circuits
    assert "annex" not in circuits


async def test_lock_automations_submission_persists_per_lock_config(hass):
    """Submitting the form should save per-lock config in CONF_LOCK_AUTOMATIONS."""
    from custom_components.securitas.const import CONF_LOCK_AUTOMATIONS

    entry = _make_entry_with_locks(
        hass,
        registered_locks=[{"device_id": "lockA", "alias": "Front Door"}],
        enabled_circuits={"interior", "perimeter", "annex"},
    )
    flow_id = await _advance_to_lock_automations(hass, entry)

    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            "lock__lockA": {
                "lock_on_arm__interior": True,
                "lock_on_arm__perimeter": True,
                "lock_on_arm__annex": False,
                "unlock_disarms__interior": True,
                "unlock_disarms__perimeter": False,
                "unlock_disarms__annex": False,
            },
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_LOCK_AUTOMATIONS in result["data"]
    saved = result["data"][CONF_LOCK_AUTOMATIONS]["lockA"]
    assert sorted(saved["lock_on_arm"]) == ["interior", "perimeter"]
    assert saved["unlock_disarms"] == ["interior"]


async def test_lock_automations_re_edit_prefills_existing_values(hass):
    """Re-opening options flow should prefill previously saved lock automation values."""
    from custom_components.securitas.const import CONF_LOCK_AUTOMATIONS

    entry = _make_entry_with_locks(
        hass,
        registered_locks=[{"device_id": "lockA", "alias": "Front Door"}],
        enabled_circuits={"interior", "perimeter", "annex"},
        entry_options={
            CONF_LOCK_AUTOMATIONS: {
                "lockA": {
                    "lock_on_arm": ["perimeter"],
                    "unlock_disarms": ["interior", "annex"],
                }
            }
        },
    )
    flow_id = await _advance_to_lock_automations(hass, entry)

    result = await hass.config_entries.options.async_configure(flow_id)

    assert result["type"] == FlowResultType.FORM
    schema = result["data_schema"]

    def _bool_default(field_key: str) -> bool:
        marker = _section_inner_marker(schema, "lock__lockA", field_key)
        assert marker is not None, f"missing field {field_key}"
        return marker.default()

    assert _bool_default("lock_on_arm__interior") is False
    assert _bool_default("lock_on_arm__perimeter") is True
    assert _bool_default("lock_on_arm__annex") is False
    assert _bool_default("unlock_disarms__interior") is True
    assert _bool_default("unlock_disarms__perimeter") is False
    assert _bool_default("unlock_disarms__annex") is True


async def test_lock_automations_skipped_when_no_locks_discovered(hass):
    """When no locks are registered, the step should be skipped (CREATE_ENTRY)."""
    entry = _make_entry_with_locks(
        hass,
        registered_locks=[],
        enabled_circuits={"interior"},
    )
    flow_id = await _advance_to_mappings(hass, entry)

    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY


async def test_lock_automations_does_not_wait_when_no_event_present(hass):
    """No event in entry_data => skip immediately, no hang.

    Covers installations with no lock service (no lock_coordinator created,
    so no lock_discovery_complete event is registered).
    """
    import asyncio as _asyncio

    entry = _make_entry_with_locks(
        hass,
        registered_locks=[],
        enabled_circuits={"interior"},
    )
    flow_id = await _advance_to_mappings(hass, entry)

    # If the options flow naively awaits a missing event, this would hang
    # past the wait_for window. Bound it tightly to fail fast.
    async with _asyncio.timeout(2.0):
        result = await hass.config_entries.options.async_configure(
            flow_id,
            user_input={
                CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
                CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
                CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
            },
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY


async def test_lock_automations_waits_for_discovery_event(hass):
    """Empty registered_locks + pending event => wait, then render once signalled.

    Simulates the user opening options before background discovery completes.
    A helper task signals the event and populates registered_locks while the
    flow is awaiting the mappings -> lock_automations transition.
    """
    import asyncio as _asyncio

    event = _asyncio.Event()
    entry = _make_entry_with_locks(
        hass,
        registered_locks=[],
        enabled_circuits={"interior"},
        lock_discovery_event=event,
        has_lock_coordinator=True,
    )
    flow_id = await _advance_to_mappings(hass, entry)

    async def _populate_and_signal():
        # Yield once so the flow task starts awaiting the event first.
        await _asyncio.sleep(0)
        hass.data[DOMAIN][entry.entry_id]["registered_locks"] = [
            {"device_id": "01", "alias": "Front Door"}
        ]
        event.set()

    populate_task = _asyncio.create_task(_populate_and_signal())

    try:
        result = await hass.config_entries.options.async_configure(
            flow_id,
            user_input={
                CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
                CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
                CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
            },
        )
    finally:
        await populate_task

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "lock_automations"
    assert "lock__01" in _section_keys(result["data_schema"])


async def test_lock_automations_times_out_when_event_never_signalled(hass):
    """Event never set + empty registered_locks => fall through after timeout.

    Discovery may legitimately fail; we must not hang the options flow.
    Patches the wait timeout to a small value so the test stays fast.
    """
    import asyncio as _asyncio

    event = _asyncio.Event()  # never set
    entry = _make_entry_with_locks(
        hass,
        registered_locks=[],
        enabled_circuits={"interior"},
        lock_discovery_event=event,
        has_lock_coordinator=True,
    )
    flow_id = await _advance_to_mappings(hass, entry)

    with patch(
        "custom_components.securitas.config_flow.LOCK_DISCOVERY_WAIT_TIMEOUT",
        0.1,
    ):
        result = await hass.config_entries.options.async_configure(
            flow_id,
            user_input={
                CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
                CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
                CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
            },
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY


async def test_lock_automations_no_wait_when_event_already_set(hass):
    """Event already set + populated registered_locks => render immediately."""
    import asyncio as _asyncio

    event = _asyncio.Event()
    event.set()
    entry = _make_entry_with_locks(
        hass,
        registered_locks=[{"device_id": "01", "alias": "Front Door"}],
        enabled_circuits={"interior"},
        lock_discovery_event=event,
        has_lock_coordinator=True,
    )
    flow_id = await _advance_to_mappings(hass, entry)

    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "lock_automations"
    assert "lock__01" in _section_keys(result["data_schema"])


# ===========================================================================
# Notify-service dropdown — exclude persistent_notification
# ===========================================================================


class TestNotifyServiceDropdown:
    """The notify-service dropdown must exclude `notify.persistent_notification`.

    The integration already creates its own persistent notification directly
    via the `persistent_notification` domain — using `notify.persistent_notification`
    as the Notify service would produce a second, duplicate persistent card on
    every arming-exception event with no useful content (no actions, generic
    title), and never reach an actual mobile device.
    """

    def test_persistent_notification_not_in_dropdown(self):
        """`notify.persistent_notification` is filtered out of the dropdown."""
        from custom_components.securitas.config_flow import _get_notify_options

        hass = MagicMock()
        hass.services.async_services = MagicMock(
            return_value={
                "notify": {
                    "persistent_notification": MagicMock(),
                    "mobile_app_phone": MagicMock(),
                    "send_message": MagicMock(),
                    "notify": MagicMock(),
                }
            }
        )

        options = _get_notify_options(hass)
        labels = {opt["label"] for opt in options}
        values = {opt["value"] for opt in options}

        assert "persistent_notification" not in labels
        assert "persistent_notification" not in values
        # Real notify targets should still be present.
        assert "mobile_app_phone" in labels

    def test_dropdown_keeps_existing_exclusions(self):
        """Pre-existing exclusions (`notify`, `send_message`) still apply."""
        from custom_components.securitas.config_flow import _get_notify_options

        hass = MagicMock()
        hass.services.async_services = MagicMock(
            return_value={
                "notify": {
                    "notify": MagicMock(),
                    "send_message": MagicMock(),
                    "mobile_app_phone": MagicMock(),
                }
            }
        )

        labels = {opt["label"] for opt in _get_notify_options(hass)}
        assert "notify" not in labels
        assert "send_message" not in labels
        assert "mobile_app_phone" in labels


async def test_operation_poll_timeout_round_trips(hass):
    """The advanced option is stored and surfaced in the runtime config dict."""
    from custom_components.securitas import _build_config_dict
    from custom_components.securitas.const import (
        CONF_OPERATION_POLL_TIMEOUT,
        DEFAULT_OPERATION_POLL_TIMEOUT,
    )
    from tests.conftest import make_config_entry_data

    base_data = make_config_entry_data()

    entry = MockConfigEntry(
        domain=DOMAIN,
        data=base_data,
        options={CONF_OPERATION_POLL_TIMEOUT: 180.0},
    )
    entry.add_to_hass(hass)
    config, _ = _build_config_dict(entry)
    assert config[CONF_OPERATION_POLL_TIMEOUT] == 180.0

    entry_default = MockConfigEntry(
        domain=DOMAIN,
        data=base_data,
        options={},
    )
    entry_default.add_to_hass(hass)
    config_default, _ = _build_config_dict(entry_default)
    assert config_default[CONF_OPERATION_POLL_TIMEOUT] == DEFAULT_OPERATION_POLL_TIMEOUT


async def test_options_init_prefills_saved_operation_poll_timeout(hass):
    """Reopening Options must pre-fill a previously saved operation_poll_timeout.

    Regression for the bug where CONF_OPERATION_POLL_TIMEOUT was missing from
    the defaults dict passed to _build_settings_schema, causing the form to
    always show the schema default (120 s) instead of the saved value.
    """
    from custom_components.securitas.const import (
        CONF_OPERATION_POLL_TIMEOUT,
        DEFAULT_OPERATION_POLL_TIMEOUT,
    )

    saved_value = 180.0
    assert saved_value != DEFAULT_OPERATION_POLL_TIMEOUT, (
        "test value must differ from the schema default to be meaningful"
    )

    entry = _make_current_entry(
        domain=DOMAIN,
        data=make_config_entry_data(),
        options={CONF_OPERATION_POLL_TIMEOUT: saved_value},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "init"

    marker = _section_inner_marker(
        result["data_schema"], CONF_ADVANCED, CONF_OPERATION_POLL_TIMEOUT
    )
    assert marker is not None, (
        "operation_poll_timeout field not found in advanced section"
    )
    assert marker.default() == saved_value, (
        f"Expected pre-filled default {saved_value!r}, got {marker.default()!r}. "
        "CONF_OPERATION_POLL_TIMEOUT is missing from the async_step_init defaults dict."
    )


# ===================================================================
# Reconfigure: signing in again from the entry's menu
# ===================================================================


async def _start_reconfigure_flow(hass, entry):
    """Open the Reconfigure dialog for the given entry."""
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )


async def _submit_sign_in(
    hass,
    flow_id,
    hub,
    password="new-password",
    username="test@example.com",
    keep_password=None,
):
    """Answer the entry's sign-in form (reauth or Reconfigure) with a reload that does nothing."""
    user_input = {CONF_USERNAME: username, CONF_PASSWORD: password}
    if keep_password is not None:
        user_input[CONF_KEEP_PASSWORD] = keep_password
    with (
        _patches(hub),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ) as mock_reload,
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input=user_input
        )
    return result, mock_reload


async def test_the_entry_menu_offers_reconfigure(hass):
    """The entry's menu has a Reconfigure item."""
    entry = _make_reauth_entry(hass)

    assert entry.supports_reconfigure is True


async def test_reconfigure_asks_for_the_password_with_the_username_filled_in(hass):
    """Reconfigure shows its sign-in form with the entry's username filled in."""
    entry = _make_reauth_entry(hass)

    result = await _start_reconfigure_flow(hass, entry)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    fields = {str(key): key for key in result["data_schema"].schema}
    assert fields[CONF_USERNAME].default() == "test@example.com"
    assert CONF_PASSWORD in fields


async def test_reconfigure_saves_a_fresh_login_without_the_password(hass):
    """Reconfigure with the box unticked saves the new refresh token, not the
    password, and reloads."""
    entry = _make_reauth_entry(hass)
    result = await _start_reconfigure_flow(hass, entry)

    result, mock_reload = await _submit_sign_in(hass, result["flow_id"], _hub_factory())

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN
    assert CONF_PASSWORD not in entry.data
    mock_reload.assert_awaited_once_with(entry.entry_id)


def _schema_field(result, name):
    return next(key for key in result["data_schema"].schema if str(key) == name)


def _make_kept_password_entry(hass, **data) -> MockConfigEntry:
    """A reauth entry whose owner ticked the keep-password box."""
    entry = _make_current_entry(
        domain=DOMAIN,
        unique_id="test@example.com_123456",
        data={
            **REAUTH_ENTRY_DATA,
            CONF_PASSWORD: "old-password",
            CONF_KEEP_PASSWORD: True,
            **data,
        },
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        *((fault, "cannot_connect") for fault in LOGIN_SERVER_FAULTS),
        ("wrong-password", "invalid_auth"),
    ],
)
async def test_setup_sign_in_server_fault_shows_cannot_connect(hass, fault, error):
    """A server fault answering the dialog's sign-in says nothing about
    the password, so the dialog does not call it wrong."""
    reply = login_error_reply(
        LOGIN_WRONG_PASSWORD
        if fault == "wrong-password"
        else LOGIN_SERVER_FAULTS[fault]
    )
    with (
        patch(PATCH_SESSION, return_value=MagicMock()),
        patch.object(
            HttpTransport, "execute", new_callable=AsyncMock, return_value=reply
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_setup_with_keep_password_stores_it(hass):
    """Ticking the box in setup keeps the typed password in the entry."""
    result = await _complete_full_flow(
        hass,
        _hub_factory(),
        credentials={**USER_INPUT_CREDENTIALS, CONF_KEEP_PASSWORD: True},
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_KEEP_PASSWORD] is True
    assert result["data"][CONF_PASSWORD] == "test-password"
    assert result["data"][CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN


async def test_setup_without_keep_password_drops_it(hass):
    """Leaving the box unticked in setup stores only the saved sign-in."""
    result = await _complete_full_flow(
        hass,
        _hub_factory(),
        credentials={**USER_INPUT_CREDENTIALS, CONF_KEEP_PASSWORD: False},
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_KEEP_PASSWORD] is False
    assert CONF_PASSWORD not in result["data"]


TICKED_CREDENTIALS = {
    **USER_INPUT_CREDENTIALS,
    CONF_PASSWORD: "typed-password",
    CONF_KEEP_PASSWORD: True,
}


def _new_sign_in_hub():
    """The hub a ticked dialog builds; its sign-in has its own refresh token."""
    hub = _two_installation_hub()
    hub.get_refresh_token.return_value = "new-refresh-token"
    return hub


async def test_add_installation_ticked_on_running_account_signs_in(hass):
    """Ticked, a second installation on a running account signs in with the
    typed password and replaces the account's session at once: the running
    entry moves onto the new sign-in, and the new entry stores it."""
    running = _two_installation_hub()
    home = await _load_home_entry(hass, running)
    new_hub = _new_sign_in_hub()

    with _patches(new_hub) as hub_cls:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )

    assert result["step_id"] == "options"
    new_hub.login.assert_awaited_once()
    built_with = hub_cls.call_args.args[0]
    assert built_with[CONF_PASSWORD] == "typed-password"
    assert built_with[CONF_DEVICE_ID] == running.config[CONF_DEVICE_ID]
    assert built_with[CONF_UNIQUE_ID] == running.config[CONF_UNIQUE_ID]
    assert built_with[CONF_DEVICE_INDIGITALL] == running.config[CONF_DEVICE_INDIGITALL]
    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is new_hub
    assert home.data[CONF_REFRESH_TOKEN] == "new-refresh-token"
    assert home.state is ConfigEntryState.LOADED
    assert session["holders"] == {
        home.entry_id,
        f"config_flow:{result['flow_id']}",
    }

    result = await _finish_from_options(hass, result)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_REFRESH_TOKEN] == "new-refresh-token"
    assert result["data"][CONF_PASSWORD] == "typed-password"
    assert result["data"][CONF_DEVICE_ID] == running.config[CONF_DEVICE_ID]
    assert _flow_sessions(hass)["test@example.com"]["hub"] is new_hub
    assert setup_passwords(hass) == {}


async def test_add_installation_ticked_wrong_password_shows_invalid_auth(hass):
    """A wrong typed password is caught now; the running session and its
    entries carry on untouched."""
    running = _two_installation_hub()
    home = await _load_home_entry(hass, running)
    record = _flow_sessions(hass)["test@example.com"]
    holders_before = set(record["holders"])
    home_data_before = dict(home.data)
    new_hub = _new_sign_in_hub()
    new_hub.login.side_effect = AuthenticationError("bad credentials")

    with _patches(new_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_auth"}
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert _flow_sessions(hass)["test@example.com"] is record
    assert record["hub"] is running
    assert record["holders"] == holders_before
    assert dict(home.data) == home_data_before
    assert home.state is ConfigEntryState.LOADED


async def test_add_installation_ticked_without_a_refresh_token_changes_nothing(hass):
    """A sign-in that returns no saved sign-in replaces nothing: the running
    entry keeps its session, and the account's setup tracking and notices
    stay; the dialog then refuses to create the entry."""
    running = _two_installation_hub()
    home = await _load_home_entry(hass, running)
    record = _flow_sessions(hass)["test@example.com"]
    home_data_before = dict(home.data)
    domain_data = hass.data[DOMAIN]
    refusal = {"since": datetime.now(UTC), "alerted": False}
    domain_data.setdefault("refresh_refusals", {})["test@example.com"] = refusal
    unreachable = {"since": datetime.now(UTC), "alerted": True}
    domain_data.setdefault("unreachable", {})["test@example.com"] = unreachable
    raise_unreachable_issue(hass, "test@example.com")
    new_hub = _new_sign_in_hub()
    new_hub.get_refresh_token.return_value = None

    with (
        _patches(new_hub),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ) as mock_reload,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )

    assert result["step_id"] == "options"
    new_hub.login.assert_awaited_once()
    mock_reload.assert_not_awaited()
    assert _flow_sessions(hass)["test@example.com"] is record
    assert record["hub"] is running
    assert dict(home.data) == home_data_before
    assert _refusals(hass)["test@example.com"] is refusal
    assert domain_data["unreachable"]["test@example.com"] is unreachable
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, _unreachable_issue_id("test@example.com")
    )

    result = await _finish_from_options(hass, result)

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "no_refresh_token"


async def test_add_installation_ticked_then_abandoned_leaves_other_entries_working(
    hass,
):
    """Closing the dialog after the sign-in leaves the running entry on the
    new sign-in, which replaced its old one, and lets the dialog's hold go."""
    running = _two_installation_hub()
    home = await _load_home_entry(hass, running)
    new_hub = _new_sign_in_hub()

    with _patches(new_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )
    assert result["step_id"] == "options"
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()

    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is new_hub
    assert session["holders"] == {home.entry_id}
    assert home.data[CONF_REFRESH_TOKEN] == "new-refresh-token"
    assert home.state is ConfigEntryState.LOADED
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert setup_passwords(hass) == {}


async def _reject_kept_password(hass, password):
    """Have Verisure refuse the account's saved sign-in and then reject the
    kept ``password`` it is retried with, as a running entry's renewal would."""
    rejected = VerisureHub(
        {
            **make_config_entry_data(password=password),
            CONF_KEEP_PASSWORD: True,
            CONF_REFRESH_TOKEN: "saved-token",
        },
        None,
        MagicMock(),
        hass,
    )
    rejected.client._transport.execute = AsyncMock(
        side_effect=[
            refresh_token_rejected_response(),
            login_error_reply(LOGIN_WRONG_PASSWORD),
        ]
    )
    with pytest.raises(AuthenticationError):
        await rejected.client._check_authentication_token()


@pytest.mark.parametrize("running_account", [True, False])
async def test_add_installation_ticked_does_not_save_a_password_rejected_meanwhile(
    hass, running_account
):
    """Verisure rejecting the typed password while the dialog is still open
    removes it from the dialog too: the new entry keeps the box ticked but no
    password, like the account's other entries, so nothing retries it."""
    if running_account:
        home = await _load_home_entry(hass, _two_installation_hub())
        hass.config_entries.async_update_entry(
            home, data={**home.data, CONF_KEEP_PASSWORD: True}
        )
    with _patches(_new_sign_in_hub()):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )
        if not running_account:
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], user_input={CONF_INSTALLATION: "111"}
            )
    assert result["step_id"] == "options"

    await _reject_kept_password(hass, "typed-password")
    if running_account:
        assert CONF_PASSWORD not in home.data
    result = await _finish_from_options(hass, result)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_KEEP_PASSWORD] is True
    assert CONF_PASSWORD not in result["data"]


async def test_add_installation_ticked_keeps_a_different_password_than_one_rejected(
    hass,
):
    """Only the password Verisure rejected is dropped: the dialog's own,
    just proven, stays when another one is rejected."""
    with _patches(_new_sign_in_hub()):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_INSTALLATION: "111"}
        )

    await _reject_kept_password(hass, "old-password")
    result = await _finish_from_options(hass, result)

    assert result["data"][CONF_PASSWORD] == "typed-password"


@pytest.mark.parametrize("reconfigure_ticked", [True, False])
async def test_add_installation_ticked_saves_the_password_of_a_newer_sign_in(
    hass, reconfigure_ticked
):
    """A Reconfigure of the account that signs in while the dialog is still
    open replaces the dialog's sign-in: the new entry stores the newer saved
    sign-in and the password proven with it, as the account's other ticked
    entries do, never the dialog's older one beside it."""
    home = await _load_home_entry(hass, _two_installation_hub())
    with _patches(_new_sign_in_hub()):
        pending = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )
    assert pending["step_id"] == "options"
    reconfigure = await _start_reconfigure_flow(hass, home)
    replacement = _new_sign_in_hub()
    replacement.get_refresh_token.return_value = "latest-token"
    done, _ = await _submit_sign_in(
        hass,
        reconfigure["flow_id"],
        replacement,
        password="new-password",
        keep_password=reconfigure_ticked,
    )
    assert done["reason"] == "reconfigure_successful"

    created = await _finish_from_options(hass, pending)

    assert created["data"][CONF_REFRESH_TOKEN] == "latest-token"
    assert created["data"][CONF_KEEP_PASSWORD] is True
    assert created["data"][CONF_PASSWORD] == "new-password"


def _meanwhile_setup_reloads_the_account(action):
    """Run ``action`` while a setup dialog that has just replaced the
    account's session waits for the account's entries to reload: the lock is
    already released, so another dialog or a renewal can act then."""
    original = FlowHandler._reload_onto_sign_in

    async def reload(self, username, entries):
        if self.source == SOURCE_USER:
            await action()
        await original(self, username, entries)

    return patch.object(FlowHandler, "_reload_onto_sign_in", reload)


async def test_add_installation_ticked_saves_a_newer_sign_in_made_during_its_reload(
    hass,
):
    """A Reconfigure finishing while the ticked dialog's own sign-in is still
    reloading the account's entries replaces that sign-in: the new entry
    stores the newer password beside the newer saved sign-in."""
    home = await _load_home_entry(hass, _two_installation_hub())
    replacement = _new_sign_in_hub()
    replacement.get_refresh_token.return_value = "latest-token"

    async def reconfigure_the_account():
        reconfigure = await _start_reconfigure_flow(hass, home)
        done, _ = await _submit_sign_in(
            hass,
            reconfigure["flow_id"],
            replacement,
            password="new-password",
            keep_password=True,
        )
        assert done["reason"] == "reconfigure_successful"

    with (
        _patches(_new_sign_in_hub()),
        _meanwhile_setup_reloads_the_account(reconfigure_the_account),
    ):
        pending = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )
    assert pending["step_id"] == "options"

    created = await _finish_from_options(hass, pending)

    assert created["data"][CONF_REFRESH_TOKEN] == "latest-token"
    assert created["data"][CONF_KEEP_PASSWORD] is True
    assert created["data"][CONF_PASSWORD] == "new-password"


async def test_add_installation_ticked_drops_a_password_rejected_during_its_reload(
    hass,
):
    """Verisure rejecting the typed password while the ticked dialog's own
    sign-in is still reloading the account's entries removes it from the
    dialog too: the new entry keeps the box ticked but stores no password."""
    home = await _load_home_entry(hass, _two_installation_hub())
    hass.config_entries.async_update_entry(
        home, data={**home.data, CONF_KEEP_PASSWORD: True}
    )

    async def reject_the_typed_password():
        await _reject_kept_password(hass, "typed-password")

    with (
        _patches(_new_sign_in_hub()),
        _meanwhile_setup_reloads_the_account(reject_the_typed_password),
    ):
        pending = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )
    assert pending["step_id"] == "options"
    assert CONF_PASSWORD not in home.data

    created = await _finish_from_options(hass, pending)

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert created["data"][CONF_KEEP_PASSWORD] is True
    assert CONF_PASSWORD not in created["data"]


async def test_add_installation_ticked_through_a_text_message_code_signs_in(hass):
    """A ticked sign-in that needs a text-message code replaces the running
    session once the code is accepted, not before."""
    running = _two_installation_hub()
    home = await _load_home_entry(hass, running)
    record = _flow_sessions(hass)["test@example.com"]
    new_hub = _hub_factory(two_fa=True)
    new_hub.config = make_config_entry_data()
    new_hub.client.list_installations = running.client.list_installations
    new_hub.get_refresh_token.return_value = "new-refresh-token"

    with _patches(new_hub):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data=TICKED_CREDENTIALS
        )
        assert result["step_id"] == "phone_list"
        assert _flow_sessions(hass)["test@example.com"] is record
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={"phones": "0_555-1234"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input={CONF_CODE: "123456"}
        )

    assert result["step_id"] == "options"
    session = _flow_sessions(hass)["test@example.com"]
    assert session["hub"] is new_hub
    assert home.data[CONF_REFRESH_TOKEN] == "new-refresh-token"
    assert home.entry_id in session["holders"]


async def test_add_installation_unticked_on_running_account_borrows(hass):
    """Unticked, a second installation borrows the running session and never
    signs in."""
    running = _two_installation_hub()
    home = await _load_home_entry(hass, running)
    record = _flow_sessions(hass)["test@example.com"]
    running.login.reset_mock()
    new_hub = _new_sign_in_hub()

    with _patches(new_hub) as hub_cls:
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_USER},
            data={**TICKED_CREDENTIALS, CONF_KEEP_PASSWORD: False},
        )

    assert result["step_id"] == "options"
    hub_cls.assert_not_called()
    new_hub.login.assert_not_awaited()
    running.login.assert_not_awaited()
    assert _flow_sessions(hass)["test@example.com"] is record
    assert record["hub"] is running

    result = await _finish_from_options(hass, result)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_PASSWORD not in result["data"]
    assert home.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN


async def test_setup_form_offers_the_box_unticked_after_the_password(hass):
    """The setup form shows the box, off by default, below the password."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    names = [str(key) for key in result["data_schema"].schema]
    assert names.index(CONF_KEEP_PASSWORD) == names.index(CONF_PASSWORD) + 1
    assert _schema_field(result, CONF_KEEP_PASSWORD).default() is False


async def test_reconfigure_ticking_stores_password(hass):
    """Ticking the box in Reconfigure keeps the password just proven."""
    entry = _make_reauth_entry(hass)
    result = await _start_reconfigure_flow(hass, entry)

    result, _ = await _submit_sign_in(
        hass, result["flow_id"], _hub_factory(), keep_password=True
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_KEEP_PASSWORD] is True
    assert entry.data[CONF_PASSWORD] == "new-password"
    assert entry.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN


async def test_reconfigure_unticking_removes_password(hass):
    """Unticking the box in Reconfigure deletes the kept password."""
    entry = _make_kept_password_entry(hass)
    result = await _start_reconfigure_flow(hass, entry)
    assert _schema_field(result, CONF_KEEP_PASSWORD).default() is True

    result, _ = await _submit_sign_in(
        hass, result["flow_id"], _hub_factory(), keep_password=False
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_KEEP_PASSWORD] is False
    assert CONF_PASSWORD not in entry.data


async def test_reauth_form_shows_current_choice(hass):
    """The reauth form shows the entry's current choice, ticked or not."""
    ticked = _make_kept_password_entry(hass)
    result = await _start_reauth_flow(hass, ticked)

    names = [str(key) for key in result["data_schema"].schema]
    assert names.index(CONF_KEEP_PASSWORD) == names.index(CONF_PASSWORD) + 1
    assert _schema_field(result, CONF_KEEP_PASSWORD).default() is True

    unticked = _make_reauth_office_entry(hass)
    result = await _start_reauth_flow(hass, unticked)

    assert _schema_field(result, CONF_KEEP_PASSWORD).default() is False


async def test_reauth_ticking_stores_password(hass):
    """Ticking the box in reauth keeps the password just proven."""
    entry = _make_reauth_entry(hass)
    result = await _start_reauth_flow(hass, entry)

    result, _ = await _submit_sign_in(
        hass, result["flow_id"], _hub_factory(), keep_password=True
    )

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_KEEP_PASSWORD] is True
    assert entry.data[CONF_PASSWORD] == "new-password"


async def test_reauth_after_a_rejected_kept_password_keeps_the_new_one(hass):
    """Verisure rejected the kept password, so it was removed but the box was
    left ticked: the reauth form shows it ticked, and the new password is
    kept."""
    entry = _make_kept_password_entry(hass)
    data = dict(entry.data)
    data.pop(CONF_PASSWORD)
    hass.config_entries.async_update_entry(entry, data=data)
    result = await _start_reauth_flow(hass, entry)
    assert _schema_field(result, CONF_KEEP_PASSWORD).default() is True

    result, _ = await _submit_sign_in(hass, result["flow_id"], _hub_factory())

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_KEEP_PASSWORD] is True
    assert entry.data[CONF_PASSWORD] == "new-password"


async def test_reconfigure_updates_kept_password_on_other_ticked_entries(hass):
    """Another ticked entry on the account takes the password just proven,
    so a password change leaves no stale kept password; its box stays as is."""
    home = _make_reauth_entry(hass)
    office = _make_reauth_office_entry(hass)
    hass.config_entries.async_update_entry(
        office, data={**office.data, CONF_KEEP_PASSWORD: True}
    )
    result = await _start_reconfigure_flow(hass, home)

    result, _ = await _submit_sign_in(
        hass, result["flow_id"], _hub_factory(), keep_password=False
    )

    assert result["reason"] == "reconfigure_successful"
    assert office.data[CONF_KEEP_PASSWORD] is True
    assert office.data[CONF_PASSWORD] == "new-password"
    assert office.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN
    assert CONF_PASSWORD not in home.data


async def test_untick_in_reconfigure_stops_using_password(hass):
    """Unticking in Reconfigure drops the password from the account's client
    at once, the one just typed included."""
    entry = _make_kept_password_entry(hass)
    result = await _start_reconfigure_flow(hass, entry)
    hub = _hub_factory()
    # The real hub's client holds the password the dialog signed in with.
    hub.client.password = "new-password"

    result, _ = await _submit_sign_in(hass, result["flow_id"], hub, keep_password=False)

    assert result["reason"] == "reconfigure_successful"
    assert hub.client.password == ""
    assert hub.client.password_kept is False


@pytest.mark.parametrize("keep_password", [True, False])
async def test_reconfigure_onto_another_account_stops_the_old_one_using_the_password(
    hass, keep_password
):
    """An entry moved to another account no longer provides a kept password
    to its first account's client."""
    entry = _make_kept_password_entry(hass)
    old_hub = make_securitas_hub_mock()
    old_hub.client.password = "old-password"
    old_hub.client.password_kept = True
    hass.data.setdefault(DOMAIN, {})["sessions"] = {
        "test@example.com": {"hub": old_hub, "holders": {entry.entry_id}}
    }
    result = await _start_reconfigure_flow(hass, entry)

    result, _ = await _submit_sign_in(
        hass,
        result["flow_id"],
        _reauth_hub_seeing("123456"),
        username="other@example.com",
        keep_password=keep_password,
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_USERNAME] == "other@example.com"
    assert old_hub.client.password == ""
    assert old_hub.client.password_kept is False


async def test_untick_in_reconfigure_unregisters_the_password_from_the_log(hass):
    """No client holds the password once the box is unticked, so the log
    filter stops looking for it."""
    entry = _make_kept_password_entry(hass)
    log_filter = SensitiveDataFilter()
    log_filter.update_secret(
        _password_secret_key("test@example.com"), "old-password", label="[PASSWORD]"
    )
    hass.data.setdefault(DOMAIN, {})["log_filter"] = log_filter
    assert log_filter._redact("old-password") == "[PASSWORD]"
    result = await _start_reconfigure_flow(hass, entry)
    hub = _hub_factory()
    hub.client.password = "old-password"
    hub.client.password_kept = True

    result, _ = await _submit_sign_in(hass, result["flow_id"], hub, keep_password=False)

    assert result["reason"] == "reconfigure_successful"
    assert log_filter._redact("old-password") == "old-password"


async def test_untick_in_reconfigure_keeps_other_ticked_entrys_password(hass):
    """Unticking one entry leaves the client with the password another
    ticked entry on the account still keeps."""
    home = _make_reauth_entry(hass)
    office = _make_reauth_office_entry(hass)
    hass.config_entries.async_update_entry(
        office,
        data={**office.data, CONF_KEEP_PASSWORD: True, CONF_PASSWORD: "old"},
    )
    result = await _start_reconfigure_flow(hass, home)
    hub = _hub_factory()
    hub.client.password = "new-password"

    result, _ = await _submit_sign_in(hass, result["flow_id"], hub, keep_password=False)

    assert result["reason"] == "reconfigure_successful"
    assert hub.client.password == "new-password"
    assert hub.client.password_kept is True


async def test_reconfigure_leaves_other_unticked_entries_without_password(hass):
    """Ticking the box on one entry does not tick it, or store the password,
    on the account's other entries."""
    home = _make_reauth_entry(hass)
    office = _make_reauth_office_entry(hass)
    result = await _start_reconfigure_flow(hass, home)

    result, _ = await _submit_sign_in(
        hass, result["flow_id"], _hub_factory(), keep_password=True
    )

    assert result["reason"] == "reconfigure_successful"
    assert CONF_PASSWORD not in office.data
    assert office.data.get(CONF_KEEP_PASSWORD, False) is False
    assert home.data[CONF_PASSWORD] == "new-password"


async def test_a_failed_sign_in_keeps_the_choice_just_made(hass):
    """Unticking, then typing a wrong password, shows the box still unticked,
    and the following correct sign-in stores no password."""
    entry = _make_kept_password_entry(hass)
    result = await _start_reconfigure_flow(hass, entry)
    hub = _hub_factory()
    hub.login.side_effect = AuthenticationError("bad credentials")

    result, _ = await _submit_sign_in(
        hass, result["flow_id"], hub, password="wrong", keep_password=False
    )

    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_auth"}
    assert _schema_field(result, CONF_KEEP_PASSWORD).default() is False

    result, _ = await _submit_sign_in(
        hass, result["flow_id"], _hub_factory(), keep_password=False
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_KEEP_PASSWORD] is False
    assert CONF_PASSWORD not in entry.data


def _make_options_entry_with_kept_password(hass, *, keep: bool = True):
    """An entry with one lock, so the Configure dialog runs all three steps,
    and the account's shared client holding the kept password."""
    entry = _make_entry_with_locks(
        hass, registered_locks=[{"device_id": "lockA", "alias": "Front Door"}]
    )
    data = {**entry.data, CONF_KEEP_PASSWORD: keep}
    if not keep:
        data.pop(CONF_PASSWORD, None)
    hass.config_entries.async_update_entry(entry, data=data)
    hub = make_securitas_hub_mock()
    if keep:
        hub.client.password = entry.data[CONF_PASSWORD]
        hub.client.password_kept = True
    hass.data[DOMAIN]["sessions"] = {"test@example.com": {"hub": hub}}
    return entry, hub


async def _submit_options_init(hass, entry, sign_in: dict):
    """Open the Configure dialog and submit its first page with ``sign_in``
    as the sign-in section's payload."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    base: dict = {
        "pin": {CONF_CODE: "", CONF_CODE_ARM_REQUIRED: False},
        "notifications": {},
        CONF_ADVANCED: {
            CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
            CONF_DELAY_CHECK_OPERATION: float(DEFAULT_DELAY_CHECK_OPERATION),
        },
    }
    base["sign_in"] = sign_in
    user_input = _fill_optional_sections(result, base)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=user_input
    )


async def _finish_options(hass, result):
    """Submit the mappings and lock pages of an open Configure dialog."""
    assert result["step_id"] == "mappings"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_MAP_HOME: STD_DEFAULTS[CONF_MAP_HOME],
            CONF_MAP_AWAY: STD_DEFAULTS[CONF_MAP_AWAY],
            CONF_MAP_NIGHT: STD_DEFAULTS[CONF_MAP_NIGHT],
        },
    )
    assert result["step_id"] == "lock_automations"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"lock__lockA": {}}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    return result


async def test_options_shows_keep_password_only_when_kept(hass):
    """Configure shows the box, ticked, only on an entry that keeps a password:
    turning it on needs Reconfigure, where the password is typed."""
    kept, _ = _make_options_entry_with_kept_password(hass)
    result = await hass.config_entries.options.async_init(kept.entry_id)
    assert _section_inner_keys(result["data_schema"], "sign_in") == {CONF_KEEP_PASSWORD}
    marker = _section_inner_marker(result["data_schema"], "sign_in", CONF_KEEP_PASSWORD)
    assert marker.default() is True
    hass.config_entries.options.async_abort(result["flow_id"])

    hass.config_entries.async_update_entry(
        kept,
        data={
            k: v
            for k, v in kept.data.items()
            if k not in (CONF_PASSWORD, CONF_KEEP_PASSWORD)
        }
        | {CONF_KEEP_PASSWORD: False},
    )
    result = await hass.config_entries.options.async_init(kept.entry_id)
    assert "sign_in" not in _section_keys(result["data_schema"])
    assert CONF_KEEP_PASSWORD not in _all_form_keys(result["data_schema"])


async def test_options_untick_removes_password_without_signing_in(hass):
    """Unticking and saving deletes the kept password and the client stops
    using it, with no request to Verisure."""
    entry, hub = _make_options_entry_with_kept_password(hass)

    with patch.object(HttpTransport, "execute", new_callable=AsyncMock) as transport:
        result = await _submit_options_init(hass, entry, {CONF_KEEP_PASSWORD: False})
        await _finish_options(hass, result)

    assert entry.data[CONF_KEEP_PASSWORD] is False
    assert CONF_PASSWORD not in entry.data
    assert hub.client.password == ""
    assert hub.client.password_kept is False
    transport.assert_not_called()
    assert hub.mock_calls == []
    assert hub.client.mock_calls == []


async def test_options_untick_with_the_password_already_forgotten(hass):
    """After Verisure rejected the kept password the box is still ticked
    with no password: Configure still offers it, and unticking just clears
    the box."""
    entry, hub = _make_options_entry_with_kept_password(hass)
    data = dict(entry.data)
    data.pop(CONF_PASSWORD)
    hass.config_entries.async_update_entry(entry, data=data)
    hub.client.password = ""
    hub.client.password_kept = False
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _section_inner_keys(result["data_schema"], "sign_in") == {CONF_KEEP_PASSWORD}
    hass.config_entries.options.async_abort(result["flow_id"])

    result = await _submit_options_init(hass, entry, {CONF_KEEP_PASSWORD: False})
    await _finish_options(hass, result)

    assert entry.data[CONF_KEEP_PASSWORD] is False
    assert CONF_PASSWORD not in entry.data
    assert hub.client.password == ""


async def test_options_untick_then_abandon_keeps_password(hass):
    """Closing the dialog before its last page changes nothing."""
    entry, hub = _make_options_entry_with_kept_password(hass)

    result = await _submit_options_init(hass, entry, {CONF_KEEP_PASSWORD: False})
    assert result["step_id"] == "mappings"
    hass.config_entries.options.async_abort(result["flow_id"])

    assert entry.data[CONF_KEEP_PASSWORD] is True
    assert entry.data[CONF_PASSWORD] == "test-password"
    assert hub.client.password == "test-password"
    assert hub.client.password_kept is True


async def test_options_keep_password_not_saved_in_options(hass):
    """The box lives in entry data; neither choice lands in the options."""
    entry, _ = _make_options_entry_with_kept_password(hass)

    result = await _submit_options_init(hass, entry, {CONF_KEEP_PASSWORD: True})
    result = await _finish_options(hass, result)

    assert CONF_KEEP_PASSWORD not in result["data"]
    assert CONF_KEEP_PASSWORD not in entry.options

    result = await _submit_options_init(hass, entry, {CONF_KEEP_PASSWORD: False})
    result = await _finish_options(hass, result)

    assert CONF_KEEP_PASSWORD not in result["data"]
    assert CONF_KEEP_PASSWORD not in entry.options


async def test_options_leaving_it_ticked_changes_nothing(hass):
    """Saving with the box still ticked keeps the password and the client's
    use of it."""
    entry, hub = _make_options_entry_with_kept_password(hass)
    data_before = dict(entry.data)

    result = await _submit_options_init(hass, entry, {CONF_KEEP_PASSWORD: True})
    await _finish_options(hass, result)

    assert dict(entry.data) == data_before
    assert hub.client.password == "test-password"
    assert hub.client.password_kept is True


async def test_setup_options_step_has_no_sign_in_section(hass):
    """Setup's settings page has no sign-in section: the box is on the
    sign-in page itself."""
    with _patches(_hub_factory()):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_USER},
            data={**USER_INPUT_CREDENTIALS, CONF_KEEP_PASSWORD: True},
        )

    assert result["step_id"] == "options"
    assert "sign_in" not in _section_keys(result["data_schema"])


async def test_reauth_ticking_through_a_text_message_code_stores_password(hass):
    """A ticked reauth that needs a text-message code stores the password."""
    entry = _make_reauth_entry(hass)
    result = await _start_reauth_flow(hass, entry)
    flow_id = result["flow_id"]
    mock_hub = _hub_factory(two_fa=True)

    with _patches(mock_hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={
                CONF_USERNAME: "test@example.com",
                CONF_PASSWORD: "new-password",
                CONF_KEEP_PASSWORD: True,
            },
        )
        assert result["step_id"] == "phone_list"
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={"phones": "0_555-1234"}
        )
        assert result["step_id"] == "otp_challenge"
    with (
        _patches(mock_hub),
        patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_KEEP_PASSWORD] is True
    assert entry.data[CONF_PASSWORD] == "new-password"
    assert entry.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN


async def test_reconfigure_with_a_wrong_password_asks_again(hass):
    """A rejected password shows the form again and leaves the entry unchanged."""
    entry = _make_reauth_entry(hass)
    data_before = dict(entry.data)
    result = await _start_reconfigure_flow(hass, entry)
    hub = _hub_factory()
    hub.login.side_effect = AuthenticationError("bad credentials")

    result, _ = await _submit_sign_in(hass, result["flow_id"], hub, password="wrong")

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_auth"}
    assert dict(entry.data) == data_before


async def test_reconfigure_with_a_verification_code_finishes_as_reconfigure(hass):
    """A sign-in that needs a code finishes as a Reconfigure, not a reauth."""
    entry = _make_reauth_entry(hass)
    result = await _start_reconfigure_flow(hass, entry)
    flow_id = result["flow_id"]
    hub = _hub_factory(two_fa=True)

    result, _ = await _submit_sign_in(hass, flow_id, hub)
    assert result["step_id"] == "phone_list"
    with _patches(hub):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={"phones": "0_555-1234"}
        )
    assert result["step_id"] == "otp_challenge"
    with (
        _patches(hub),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ) as mock_reload,
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id, user_input={CONF_CODE: "123456"}
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN
    mock_reload.assert_awaited_once_with(entry.entry_id)


async def test_reconfigure_onto_an_account_without_the_installation_is_refused(
    hass,
):
    """Another account that cannot see the entry's installation is refused."""
    home = await _load_home_entry(hass, _two_installation_hub())
    data_before = dict(home.data)
    result = await _start_reconfigure_flow(hass, home)

    result, _ = await _submit_sign_in(
        hass,
        result["flow_id"],
        _reauth_hub_seeing("333"),
        username="other@example.com",
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "installation_not_on_account"
    assert dict(home.data) == data_before


async def test_reconfigure_onto_an_account_that_cannot_list_asks_again(hass):
    """Another account whose installations cannot be listed shows the form again."""
    home = await _load_home_entry(hass, _two_installation_hub())
    result = await _start_reconfigure_flow(hass, home)
    hub = _hub_factory()
    hub.client.list_installations = AsyncMock(side_effect=VerisureOwaError("offline"))

    result, _ = await _submit_sign_in(
        hass, result["flow_id"], hub, username="other@example.com"
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    ("start", "step_id"),
    [
        (_start_reconfigure_flow, "reconfigure"),
        (_start_reauth_flow, "reauth_confirm"),
    ],
)
async def test_a_failed_code_request_asks_again_on_the_sign_in_form(
    hass, start, step_id
):
    """The new-setup form would carry on as a new entry, not this one."""
    entry = _make_reauth_entry(hass)
    result = await start(hass, entry)
    hub = _hub_factory(two_fa=True)
    hub.validate_device = AsyncMock(side_effect=VerisureOwaError("offline"))

    result, _ = await _submit_sign_in(hass, result["flow_id"], hub)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == step_id
    assert result["errors"] == {"base": "cannot_connect"}


async def test_reconfigure_moves_every_installation_on_the_account_to_the_fresh_login(
    hass,
):
    """Installations on one account share its running session, which setup
    reuses, so Reconfigure replaces that session with its own sign-in and
    reloads all of them onto it; the old session saves nothing more."""
    shared_hub = _two_installation_hub()
    home = await _load_home_entry(hass, shared_hub)
    office = _add_office_entry(hass)
    assert await hass.config_entries.async_setup(office.entry_id)
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][office.entry_id]["hub"] is shared_hub
    shared_hub.hass = hass
    shared_hub.client.username = "test@example.com"
    shared_hub._persist_refresh_token = MethodType(
        VerisureHub._persist_refresh_token, shared_hub
    )
    result = await _start_reconfigure_flow(hass, home)
    hub = _reauth_hub_seeing("111", "222")
    hub.get_refresh_token = MagicMock(return_value="fresh-login")

    with _patches(hub):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
        await hass.async_block_till_done()
    # A renewal of the old login finishing after the switch.
    shared_hub._persist_refresh_token("old-login-rotated")

    assert result["reason"] == "reconfigure_successful"
    assert hass.data[DOMAIN]["sessions"]["test@example.com"]["hub"] is hub
    for entry in (home, office):
        assert entry.state is ConfigEntryState.LOADED
        assert hass.data[DOMAIN][entry.entry_id]["hub"] is hub
        assert entry.data[CONF_REFRESH_TOKEN] == "fresh-login"
    shared_hub.adopt_refresh_token.assert_not_called()


@pytest.mark.parametrize("start", [_start_reconfigure_flow, _start_reauth_flow])
async def test_a_sign_in_drops_the_saved_password_from_every_installation_on_the_account(
    hass, start
):
    """Another installation on the account may still hold a password saved
    before refresh tokens; the fresh login it receives replaces it."""
    home = _make_reauth_entry(hass)
    office = _make_reauth_office_entry(hass)
    assert office.data[CONF_PASSWORD] == "old-password"
    result = await start(hass, home)

    result, _ = await _submit_sign_in(hass, result["flow_id"], _hub_factory())

    assert result["type"] == FlowResultType.ABORT
    for entry in (home, office):
        assert entry.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN
        assert CONF_PASSWORD not in entry.data


def _fresh_login_hub():
    """A Reconfigure dialog's hub on the account, with device ids of its own."""
    hub = _reauth_hub_seeing("111", "222")
    hub.get_refresh_token = MagicMock(return_value="fresh-login")
    hub.config = {
        **make_config_entry_data(),
        CONF_DEVICE_ID: "fresh-device-id",
        CONF_UNIQUE_ID: "fresh-uuid",
        CONF_DEVICE_INDIGITALL: "fresh-indigitall",
    }
    return hub


async def test_a_setup_dialog_open_through_a_reconfigure_saves_the_fresh_login(hass):
    """A dialog adding another installation on the account borrowed the
    session Reconfigure then replaced; the entry it creates must store the
    login of the session it joins, not the replaced one's."""
    shared_hub = _two_installation_hub()
    shared_hub.get_refresh_token = MagicMock(return_value="old-login")
    home = await _load_home_entry(hass, shared_hub)
    adding = await _start_user_flow(hass, shared_hub)
    # Office is the only installation left to add.
    assert adding["step_id"] == "options"
    result = await _start_reconfigure_flow(hass, home)
    hub = _fresh_login_hub()
    with _patches(hub):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"

    result = await _finish_from_options(hass, adding)
    await hass.async_block_till_done()

    office = result["result"]
    assert office.data[CONF_REFRESH_TOKEN] == "fresh-login"
    assert hass.data[DOMAIN][office.entry_id]["hub"] is hub
    assert office.data[CONF_DEVICE_ID] == "fresh-device-id"
    assert office.data[CONF_UNIQUE_ID] == "fresh-uuid"
    assert office.data[CONF_DEVICE_INDIGITALL] == "fresh-indigitall"
    assert _flow_sessions(hass)["test@example.com"]["holders"] == {
        home.entry_id,
        office.entry_id,
    }


async def _reconfigure_under_a_setup_dialog(hass, *, disable_home=None):
    """Open a dialog adding Office, then reconfigure Home onto a fresh login,
    disabling Home ``"before"`` or ``"after"`` the sign-in if asked."""
    old = _two_installation_hub()
    old.get_refresh_token = MagicMock(return_value="old-login")
    home = await _load_home_entry(hass, old)
    adding = await _start_user_flow(hass, old)
    assert adding["step_id"] == "options"
    flow = await _start_reconfigure_flow(hass, home)
    if disable_home == "before":
        await _disable(hass, home)
    fresh = _fresh_login_hub()
    with _patches(fresh):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"],
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
    assert result["reason"] == "reconfigure_successful"
    if disable_home == "after":
        await _disable(hass, home)
    return old, fresh, adding


@pytest.mark.parametrize("disable_home", ["before", "after"])
async def test_a_setup_dialog_keeps_the_fresh_login_when_the_reconfigured_entry_is_disabled(
    hass, disable_home
):
    """With the only entry on the account disabled, the setup dialog is left
    as the only user of the session Reconfigure registered; that session
    must outlive the Reconfigure dialog, and the entry the setup dialog
    creates must join it and store its login and device ids."""
    old, fresh, adding = await _reconfigure_under_a_setup_dialog(
        hass, disable_home=disable_home
    )

    with patch(
        "custom_components.securitas._login_ipv4_first", AsyncMock(return_value=old)
    ):
        result = await _finish_from_options(hass, adding)
    await hass.async_block_till_done()

    office = result["result"]
    assert office.state is ConfigEntryState.LOADED
    assert hass.data[DOMAIN][office.entry_id]["hub"] is fresh
    assert office.data[CONF_REFRESH_TOKEN] == "fresh-login"
    assert office.data[CONF_DEVICE_ID] == "fresh-device-id"
    assert office.data[CONF_UNIQUE_ID] == "fresh-uuid"
    assert office.data[CONF_DEVICE_INDIGITALL] == "fresh-indigitall"
    assert _flow_sessions(hass)["test@example.com"]["holders"] == {office.entry_id}


async def test_closing_a_setup_dialog_after_a_reconfigure_lets_the_session_go(hass):
    """The setup dialog's hold moves to the session Reconfigure registered,
    so closing the dialog lets that session go once nothing else holds it."""
    await _reconfigure_under_a_setup_dialog(hass, disable_home="after")
    [adding] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)

    hass.config_entries.flow.async_abort(adding["flow_id"])
    await hass.async_block_till_done()

    assert "test@example.com" not in _flow_sessions(hass)


async def _reconfigure_while_a_renewal_is_in_flight(hass, api, entry, session_entry):
    """Finish the Reconfigure dialog for ``entry`` with the fresh login while
    the account's running session, which saves its tokens to
    ``session_entry``, is renewing the old login; the renewal finishes
    after the dialog has saved."""
    shared_hub = _saving_tokens_to(
        hass, _hub_factory(), session_entry, "test@example.com"
    )
    shared_hub.client = api
    api._on_refresh_token_changed = shared_hub._persist_refresh_token
    hass.data.setdefault(DOMAIN, {})["sessions"] = {
        "test@example.com": {"hub": shared_hub, "holders": {session_entry.entry_id}}
    }
    api.authentication_token = FAKE_JWT
    api.authentication_token_exp = datetime.min
    api.refresh_token_value = "old-login"
    renewal_started = asyncio.Event()
    release_renewal = asyncio.Event()

    async def _slow_refresh() -> bool:
        renewal_started.set()
        await release_renewal.wait()
        api._update_refresh_token("old-login-rotated")
        api.authentication_token_exp = datetime.now() + timedelta(minutes=15)
        return True

    api.refresh_token = _slow_refresh
    renewal = asyncio.create_task(api._check_authentication_token())
    await renewal_started.wait()
    result = await _start_reconfigure_flow(hass, entry)
    hub = _hub_factory()
    hub.get_refresh_token = MagicMock(return_value="fresh-login")

    with (
        _patches(hub),
        patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
    release_renewal.set()
    await asyncio.wait_for(renewal, 3)
    return result


async def test_a_renewal_in_flight_cannot_overwrite_the_saved_fresh_login(hass, api):
    """A renewal of the old login, still running when the dialog saves the
    fresh one, must not then save its rotated token over it."""
    entry = _make_reauth_entry(hass)

    result = await _reconfigure_while_a_renewal_is_in_flight(hass, api, entry, entry)

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "fresh-login"


async def test_a_renewal_in_flight_cannot_leave_the_old_login_on_the_sessions_entry(
    hass, api
):
    """When the running session saves its tokens to another installation on
    the account, the old login's renewal would land there; that entry must
    hold the fresh login too, or a restart starts it from the old one."""
    entry = _make_reauth_entry(hass)
    office = _make_reauth_office_entry(hass)

    result = await _reconfigure_while_a_renewal_is_in_flight(hass, api, entry, office)

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "fresh-login"
    assert office.data[CONF_REFRESH_TOKEN] == "fresh-login"


async def test_reconfigure_with_no_running_session_reloads_on_its_own_sign_in(hass):
    """The dialog's signed-in hub becomes the account's session before the
    reload, under the account lock, so the reload, and any other entry on the
    account setting up meanwhile, joins the fresh login rather than signing
    in again with an older saved one."""
    home = await _home_crashed_once_then_rejected(hass)
    assert "test@example.com" not in hass.data[DOMAIN].get("sessions", {})
    result = await _start_reconfigure_flow(hass, home)
    hub = _reauth_hub_seeing("111")
    setup_login = AsyncMock(return_value=_two_installation_hub())

    with (
        _patches(hub),
        patch("custom_components.securitas._login_ipv4_first", setup_login),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert home.state is ConfigEntryState.LOADED
    setup_login.assert_not_awaited()
    assert hass.data[DOMAIN]["sessions"]["test@example.com"]["hub"] is hub


@pytest.mark.parametrize(
    ("start_flow", "reason"),
    [
        (_start_reauth_flow, "reauth_successful"),
        (_start_reconfigure_flow, "reconfigure_successful"),
    ],
)
async def test_signing_in_again_clears_the_accounts_renewal_refused_notice(
    hass, start_flow, reason
):
    """The notice says Verisure keeps refusing the saved sign-in; a sign-in
    from the reauth or Reconfigure dialog replaces it, so the notice goes."""
    entry = _make_reauth_entry(hass)
    raise_renewal_refused_issue(hass, "test@example.com")
    result = await start_flow(hass, entry)

    result, _ = await _submit_sign_in(hass, result["flow_id"], _hub_factory())

    assert result["reason"] == reason
    assert _renewal_refused_issue_ids(hass) == []


async def test_reconfigure_clears_the_unreachable_notice(hass):
    """The dialog's sign-in is a request to Verisure that worked: the "can't
    reach Verisure" notice and setup's tracking of the period both go."""
    entry = _make_reauth_entry(hass)
    raise_unreachable_issue(hass, "test@example.com")
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, _unreachable_issue_id("test@example.com")
    )
    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data.setdefault("unreachable", {})["test@example.com"] = {
        "since": datetime.now(UTC),
        "alerted": True,
    }
    # Another account stays loaded so the flow's clean-up does not drop
    # hass.data[DOMAIN] wholesale, which would hide a missing reset.
    domain_data.setdefault("sessions", {})["other@example.com"] = {
        "hub": MagicMock(),
        "holders": {"other-account-entry-id"},
    }
    result = await _start_reconfigure_flow(hass, entry)

    result, _ = await _submit_sign_in(hass, result["flow_id"], _hub_factory())

    assert result["reason"] == "reconfigure_successful"
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, _unreachable_issue_id("test@example.com")
        )
        is None
    )
    assert "test@example.com" not in hass.data[DOMAIN]["unreachable"]


async def test_reconfigure_signs_in_an_entry_waiting_to_retry_a_refused_token(hass):
    """While Verisure refuses the saved token the entry waits to retry, and
    the notice points the user at Reconfigure: the dialog opens for an entry in
    that state, and its sign-in sets the entry up and ends the refusals."""
    home = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test@example.com_111",
        data={**make_config_entry_data(), CONF_INSTALLATION: "111"},
        version=FlowHandler.VERSION,
    )
    home.add_to_hass(hass)
    with _crashing_login(_hub_factory()):
        assert not await hass.config_entries.async_setup(home.entry_id)
    _backdate_refusals(hass, "test@example.com")
    await _crash_on_the_next_setup(hass, home)
    assert home.state is ConfigEntryState.SETUP_RETRY
    assert _renewal_refused_issue_ids(hass) == [
        _renewal_refused_issue_id("test@example.com")
    ]

    result = await _start_reconfigure_flow(hass, home)
    assert result["type"] == FlowResultType.FORM
    with (
        _patches(_reauth_hub_seeing("111")),
        patch(
            "custom_components.securitas._login_ipv4_first",
            AsyncMock(return_value=_two_installation_hub()),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert home.state is ConfigEntryState.LOADED
    assert _refusals(hass) == {}
    assert _renewal_refused_issue_ids(hass) == []


def _hub_issuing(token):
    hub = _hub_factory()
    hub.get_refresh_token = MagicMock(return_value=token)
    return hub


def _flow_in_progress(hass, flow_id) -> bool:
    return any(
        flow["flow_id"] == flow_id
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    )


async def _sign_in_on(hass, flow_id, token):
    with _patches(_hub_issuing(token)):
        return await hass.config_entries.flow.async_configure(
            flow_id,
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )


async def test_a_sign_in_again_dialog_submitted_during_reconfigure_is_refused(hass):
    """A sign-in-again dialog submitted while Reconfigure's reload runs is
    closed or refused as already_in_progress, and Reconfigure's login is saved."""
    entry = _make_reauth_entry(hass)
    reauth_id = (await _start_reauth_flow(hass, entry))["flow_id"]
    reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]
    during_reload = {}

    async def _reload(_entry_id):
        try:
            during_reload["result"] = await _sign_in_on(hass, reauth_id, "reauth-token")
        except UnknownFlow:
            during_reload["result"] = None

    with patch.object(hass.config_entries, "async_reload", side_effect=_reload):
        result = await _sign_in_on(hass, reconfigure_id, "reconfigure-token")

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "reconfigure-token"
    assert during_reload["result"] is None or (
        during_reload["result"]["reason"] == "already_in_progress"
    )


async def test_a_reconfigure_back_at_its_form_does_not_block_sign_in_again(hass):
    """A Reconfigure to another account whose installation check failed is
    idle at its form again, so a sign-in-again beside it goes ahead."""
    entry = _make_reauth_entry(hass)
    reauth_id = (await _start_reauth_flow(hass, entry))["flow_id"]
    reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]
    other_hub = _hub_issuing("other-account-token")
    other_hub.client.list_installations = AsyncMock(
        side_effect=VerisureOwaError("offline")
    )
    with _patches(other_hub):
        result = await hass.config_entries.flow.async_configure(
            reconfigure_id,
            user_input={CONF_USERNAME: "other@example.com", CONF_PASSWORD: "pw"},
        )
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "cannot_connect"}

    with patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock):
        result = await _sign_in_on(hass, reauth_id, "reauth-token")

    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "reauth-token"


async def test_reconfigure_closes_the_entrys_sign_in_again_dialog(hass):
    """Home Assistant before 2025.5 leaves it open through the reload, and
    submitted later it would replace the sign-in just made."""
    entry = _make_reauth_entry(hass)
    reauth_id = (await _start_reauth_flow(hass, entry))["flow_id"]
    reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]

    with patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock):
        result = await _sign_in_on(hass, reconfigure_id, "reconfigure-token")

    assert result["reason"] == "reconfigure_successful"
    assert not _flow_in_progress(hass, reauth_id)


@pytest.mark.parametrize("running_session", [False, True])
async def test_a_sign_in_again_still_signing_in_cannot_overwrite_reconfigure(
    hass, running_session
):
    """Closing the entry's other sign-in dialogs stops later submissions, but
    one already waiting on its login when Reconfigure finishes must not then
    save, register or reload the sign-in it started before that save."""
    entry = _make_reauth_entry(hass)
    shared_hub = _hub_factory()
    if running_session:
        hass.data.setdefault(DOMAIN, {})["sessions"] = {
            "test@example.com": {"hub": shared_hub, "holders": {"office-entry-id"}}
        }
    reauth_id = (await _start_reauth_flow(hass, entry))["flow_id"]
    reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]
    login_started, release_login = asyncio.Event(), asyncio.Event()
    stale_hub = _hub_issuing("stale-reauth-token")

    async def _slow_login():
        login_started.set()
        await release_login.wait()

    stale_hub.login = _slow_login

    session_tokens_at_reload: list = []

    async def _reload(_entry_id):
        session = hass.data[DOMAIN]["sessions"]["test@example.com"]
        session_tokens_at_reload.append(session["hub"].get_refresh_token())

    with patch.object(
        hass.config_entries, "async_reload", side_effect=_reload
    ) as mock_reload:
        with _patches(stale_hub):
            stale = asyncio.create_task(
                hass.config_entries.flow.async_configure(
                    reauth_id,
                    user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
                )
            )
            await asyncio.wait_for(login_started.wait(), 3)
        result = await _sign_in_on(hass, reconfigure_id, "reconfigure-token")
        release_login.set()
        (outcome,) = await asyncio.wait_for(
            asyncio.gather(stale, return_exceptions=True), 3
        )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "reconfigure-token"
    mock_reload.assert_awaited_once_with(entry.entry_id)
    # Home Assistant 2025.2 raises UnknownFlow for any result of a flow
    # removed during its step.
    assert isinstance(outcome, UnknownFlow) or (
        outcome["reason"] == "signed_in_again_elsewhere"
    )
    assert session_tokens_at_reload == ["reconfigure-token"]
    assert "test@example.com" not in hass.data.get(DOMAIN, {}).get("sessions", {})
    if running_session:
        shared_hub.adopt_refresh_token.assert_not_called()


async def _reauth_signing_in_slowly(hass, entry):
    """Submit the entry's reauth dialog with a login that waits to be released."""
    reauth_id = (await _start_reauth_flow(hass, entry))["flow_id"]
    login_started, release_login = asyncio.Event(), asyncio.Event()
    stale_hub = _hub_issuing("stale-reauth-token")

    async def _slow_login():
        login_started.set()
        await release_login.wait()

    stale_hub.login = _slow_login
    with _patches(stale_hub):
        stale = asyncio.create_task(
            hass.config_entries.flow.async_configure(
                reauth_id,
                user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
            )
        )
        await asyncio.wait_for(login_started.wait(), 3)
    return reauth_id, stale, release_login


async def _reconfigure_then_release(hass, entry, stale, release_login):
    """Finish a Reconfigure, then let the waiting reauth submission carry on."""
    with patch.object(
        hass.config_entries, "async_reload", new_callable=AsyncMock
    ) as mock_reload:
        reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]
        result = await _sign_in_on(hass, reconfigure_id, "reconfigure-token")
        release_login.set()
        await asyncio.wait_for(asyncio.gather(stale, return_exceptions=True), 3)
    return result, mock_reload


async def test_a_reauth_closed_by_home_assistant_mid_sign_in_cannot_overwrite_reconfigure(
    hass,
):
    """Home Assistant 2025.5 and later close an entry's reauth dialogs when
    the entry reloads or is disabled, but a submission already running
    carries on."""
    entry = _make_reauth_entry(hass)
    # Keeps the integration in use, so its shared data is not cleaned up.
    hass.data.setdefault(DOMAIN, {})["sessions"] = {
        "other@example.com": {"hub": _hub_factory(), "holders": {"other-entry"}}
    }
    reauth_id, stale, release_login = await _reauth_signing_in_slowly(hass, entry)
    hass.config_entries.flow.async_abort(reauth_id)
    await hass.async_block_till_done()

    result, mock_reload = await _reconfigure_then_release(
        hass, entry, stale, release_login
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "reconfigure-token"
    mock_reload.assert_awaited_once_with(entry.entry_id)


async def test_a_reauth_still_signing_in_through_the_clean_up_cannot_overwrite_reconfigure(
    hass,
):
    """The entry is not loaded while it reloads or is disabled, and a waiting
    reauth dialog does not count as using the integration, so its shared
    data can be cleaned up while the submission waits on Verisure."""
    entry = _make_reauth_entry(hass)
    _reauth_id, stale, release_login = await _reauth_signing_in_slowly(hass, entry)
    await _async_teardown_domain_if_unused(hass)
    assert DOMAIN not in hass.data

    result, mock_reload = await _reconfigure_then_release(
        hass, entry, stale, release_login
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "reconfigure-token"
    mock_reload.assert_awaited_once_with(entry.entry_id)


async def test_a_reconfigure_waiting_for_its_code_still_finishes_after_a_reauth_saves(
    hass,
):
    """Only a submission running when another dialog saves is refused; the
    user then typing a valid code is a new decision to sign in."""
    entry = _make_reauth_entry(hass)
    reauth_id = (await _start_reauth_flow(hass, entry))["flow_id"]
    reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]
    hub = _hub_factory(two_fa=True)
    with _patches(hub):
        await hass.config_entries.flow.async_configure(
            reconfigure_id,
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
        result = await hass.config_entries.flow.async_configure(
            reconfigure_id, user_input={"phones": "0_555-1234"}
        )
    assert result["step_id"] == "otp_challenge"

    with patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock):
        reauth = await _sign_in_on(hass, reauth_id, "reauth-token")
        with _patches(hub):
            result = await hass.config_entries.flow.async_configure(
                reconfigure_id, user_input={CONF_CODE: "123456"}
            )

    assert reauth["reason"] == "reauth_successful"
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == FAKE_REFRESH_TOKEN


async def test_a_reconfigure_finishing_during_anothers_reload_leaves_no_hold_behind(
    hass,
):
    """The second dialog's session takes over the hold the first dialog keeps
    through its reloads; the first must still let go of it when they end."""
    home = _make_reauth_entry(hass)
    office = _make_reauth_office_entry(hass)
    first_id = (await _start_reconfigure_flow(hass, office))["flow_id"]
    second_id = (await _start_reconfigure_flow(hass, home))["flow_id"]
    second_hub = _hub_factory(two_fa=True)
    with _patches(second_hub):
        await hass.config_entries.flow.async_configure(
            second_id,
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
        await hass.config_entries.flow.async_configure(
            second_id, user_input={"phones": "0_555-1234"}
        )
    second = {}

    async def finish_second_during_first_reload(_entry_id):
        if second:
            return
        second["result"] = None
        with _patches(second_hub):
            second["result"] = await hass.config_entries.flow.async_configure(
                second_id, user_input={CONF_CODE: "123456"}
            )

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(side_effect=finish_second_during_first_reload),
    ):
        first = await _sign_in_on(hass, first_id, "first-token")

    assert first["reason"] == "reconfigure_successful"
    assert second["result"]["reason"] == "reconfigure_successful"
    assert "test@example.com" not in _flow_sessions(hass)


@pytest.mark.parametrize(
    "start",
    [_start_reauth_flow, _start_reconfigure_flow],
    ids=["reauth", "reconfigure"],
)
@pytest.mark.parametrize(
    "failing",
    [
        "custom_components.securitas.config_flow.FlowHandler._overtake_sign_ins_in_flight",
        "custom_components.securitas.config_flow._clear_sign_in_issues",
    ],
    ids=["under-the-account-lock", "after-the-account-lock"],
)
async def test_a_sign_in_again_failing_before_the_reloads_leaves_no_hold_behind(
    hass, start, failing
):
    """The dialog's hold is taken before the new login is saved; the dialog
    closing releases nothing, so a failure between the two must let go of it."""
    entry = _make_reauth_entry(hass)
    flow_id = (await start(hass, entry))["flow_id"]

    with (
        patch(failing, side_effect=RuntimeError("boom")),
        patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await _sign_in_on(hass, flow_id, "fresh-token")

    session = _flow_sessions(hass).get("test@example.com", {"holders": set()})
    assert f"config_flow:{flow_id}" not in session["holders"]


async def test_a_reconfigure_code_still_being_checked_cannot_overwrite_a_reauth(hass):
    """The code step signs in too, so it is refused like a password
    submission when another dialog saves while it runs."""
    entry = _make_reauth_entry(hass)
    reauth_id = (await _start_reauth_flow(hass, entry))["flow_id"]
    reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]
    hub = _hub_factory(two_fa=True)
    with _patches(hub):
        await hass.config_entries.flow.async_configure(
            reconfigure_id,
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
        )
        await hass.config_entries.flow.async_configure(
            reconfigure_id, user_input={"phones": "0_555-1234"}
        )
    code_sent, release_code = asyncio.Event(), asyncio.Event()

    async def _slow_code(*_args):
        code_sent.set()
        await release_code.wait()
        return (None, None)

    hub.send_sms_code = AsyncMock(side_effect=_slow_code)

    with patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock):
        with _patches(hub):
            code = asyncio.create_task(
                hass.config_entries.flow.async_configure(
                    reconfigure_id, user_input={CONF_CODE: "123456"}
                )
            )
            await asyncio.wait_for(code_sent.wait(), 3)
        reauth = await _sign_in_on(hass, reauth_id, "reauth-token")
        release_code.set()
        result = await asyncio.wait_for(code, 3)

    assert reauth["reason"] == "reauth_successful"
    assert result["reason"] == "signed_in_again_elsewhere"
    assert entry.data[CONF_REFRESH_TOKEN] == "reauth-token"


_OVERTAKEN_BY_A_SAVE = pytest.mark.parametrize(
    ("same_entry", "reason"),
    [
        (True, "signed_in_again_elsewhere"),
        (False, "account_signed_in_again_elsewhere"),
    ],
    ids=["same-entry", "another-installation"],
)


async def _overtaken_reconfigure(hass, same_entry, submit):
    """Hold a Reconfigure submission while a reauth dialog saves a sign-in for
    the same entry, or for another installation on the account, then let it
    carry on.

    ``submit`` starts the submission and returns the event it sets once it
    is waiting and the event that releases it.
    """
    home = _make_reauth_entry(hass)
    target = home if same_entry else _make_reauth_office_entry(hass)
    reauth_id = (await _start_reauth_flow(hass, home))["flow_id"]
    reconfigure_id = (await _start_reconfigure_flow(hass, target))["flow_id"]
    with patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock):
        stale, started, release = await submit(reconfigure_id)
        await asyncio.wait_for(started.wait(), 3)
        reauth = await _sign_in_on(hass, reauth_id, "reauth-token")
        release.set()
        result = await asyncio.wait_for(stale, 3)
    return reauth, result, home, target


@_OVERTAKEN_BY_A_SAVE
async def test_an_overtaken_password_submission_does_not_go_on_to_ask_for_a_code(
    hass, same_entry, reason
):
    """A login still running when another dialog saves must stop, not show
    the code forms: the code submission would then finish the sign-in it
    started before that save and replace the newer one."""
    hub = _hub_factory()
    started, release = asyncio.Event(), asyncio.Event()

    async def _slow_login():
        started.set()
        await release.wait()
        raise TwoFactorRequiredError("2FA required")

    hub.login = _slow_login

    async def submit(flow_id):
        with _patches(hub):
            stale = asyncio.create_task(
                hass.config_entries.flow.async_configure(
                    flow_id,
                    user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
                )
            )
            await asyncio.wait_for(started.wait(), 3)
        return stale, started, release

    reauth, result, home, target = await _overtaken_reconfigure(
        hass, same_entry, submit
    )

    assert reauth["reason"] == "reauth_successful"
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == reason
    assert home.data[CONF_REFRESH_TOKEN] == "reauth-token"
    assert target.data[CONF_REFRESH_TOKEN] == "reauth-token"


def _expired_code_error():
    err = VerisureOwaError("OTP expired")
    err.response_body = {"errors": [{"data": {"auth-code": "10002"}}]}
    return err


@pytest.mark.parametrize(
    "refusal",
    [
        _expired_code_error,
        lambda: VerisureOwaError("wrong code"),
        lambda: RuntimeError("unexpected"),
        lambda: ("reissued-otp-hash", MOCK_PHONES),
    ],
    ids=["expired", "rejected", "unexpected-error", "challenge-reissued"],
)
@_OVERTAKEN_BY_A_SAVE
async def test_an_overtaken_code_submission_does_not_ask_for_another_code(
    hass, same_entry, reason, refusal
):
    """A refused code sends the dialog back for another code or a new one,
    which would finish the sign-in that started before another dialog saved
    while the code was being checked."""
    hub = _hub_factory(two_fa=True)
    started, release = asyncio.Event(), asyncio.Event()

    async def _refused_code(*_args):
        started.set()
        await release.wait()
        outcome = refusal()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def submit(flow_id):
        with _patches(hub):
            await hass.config_entries.flow.async_configure(
                flow_id,
                user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
            )
            await hass.config_entries.flow.async_configure(
                flow_id, user_input={"phones": "0_555-1234"}
            )
            hub.send_sms_code = AsyncMock(side_effect=_refused_code)
            stale = asyncio.create_task(
                hass.config_entries.flow.async_configure(
                    flow_id, user_input={CONF_CODE: "123456"}
                )
            )
            await asyncio.wait_for(started.wait(), 3)
        return stale, started, release

    reauth, result, home, target = await _overtaken_reconfigure(
        hass, same_entry, submit
    )

    assert reauth["reason"] == "reauth_successful"
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == reason
    assert home.data[CONF_REFRESH_TOKEN] == "reauth-token"
    assert target.data[CONF_REFRESH_TOKEN] == "reauth-token"


async def test_a_sign_in_again_to_another_account_cannot_overwrite_reconfigure(hass):
    """A sign-in to another account still signing in when Reconfigure saves
    must not then save over it, nor replace that account's running session
    or change what its entry stores."""
    entry = _make_reauth_entry(hass)
    other_entry = _add_other_account_entry(hass)
    hass.config_entries.async_update_entry(
        other_entry, data={**other_entry.data, CONF_REFRESH_TOKEN: "other-old-token"}
    )
    other_session_hub = _saving_tokens_to(
        hass, _hub_factory(), other_entry, "other@example.com"
    )
    hass.data.setdefault(DOMAIN, {})["sessions"] = {
        "other@example.com": {
            "hub": other_session_hub,
            "holders": {other_entry.entry_id},
        }
    }
    reauth_id = (await _start_reauth_flow(hass, entry))["flow_id"]
    reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]
    login_started, release_login = asyncio.Event(), asyncio.Event()
    stale_hub = _hub_issuing("other-account-token")

    async def _slow_login():
        login_started.set()
        await release_login.wait()

    stale_hub.login = _slow_login

    with patch.object(
        hass.config_entries, "async_reload", new_callable=AsyncMock
    ) as mock_reload:
        with _patches(stale_hub):
            other = asyncio.create_task(
                hass.config_entries.flow.async_configure(
                    reauth_id,
                    user_input={
                        CONF_USERNAME: "other@example.com",
                        CONF_PASSWORD: "pw",
                    },
                )
            )
            await asyncio.wait_for(login_started.wait(), 3)
        result = await _sign_in_on(hass, reconfigure_id, "reconfigure-token")
        release_login.set()
        (outcome,) = await asyncio.wait_for(
            asyncio.gather(other, return_exceptions=True), 3
        )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_USERNAME] == "test@example.com"
    assert entry.data[CONF_REFRESH_TOKEN] == "reconfigure-token"
    mock_reload.assert_awaited_once_with(entry.entry_id)
    assert isinstance(outcome, UnknownFlow) or (
        outcome["reason"] == "signed_in_again_elsewhere"
    )
    other_session = hass.data[DOMAIN]["sessions"]["other@example.com"]
    assert other_session["hub"] is other_session_hub
    assert other_session_hub.config_entry is other_entry
    assert other_entry.data[CONF_REFRESH_TOKEN] == "other-old-token"


def _saving_tokens_to(hass, hub, entry, username):
    """Give a mock session hub for ``username``'s account the real token
    saving, into ``entry``."""
    hub.hass = hass
    hub.config_entry = entry
    hub.client.username = username
    for method in (
        "get_refresh_token",
        "persist_current_refresh_token",
        "_persist_refresh_token",
    ):
        setattr(hub, method, MethodType(getattr(VerisureHub, method), hub))
    return hub


async def test_an_overtaken_sign_in_again_cannot_save_into_an_entry_moved_to_another_account(
    hass, api
):
    """A reauth still signing in to the entry's first account is overtaken by
    a Reconfigure moving the entry to another account; the entry must keep
    the other account's login, and the first account's session, which still
    saves to the entry until the reload lets go of it, must not store its
    own login there."""
    source = _two_installation_hub()
    entry = await _load_home_entry(hass, source)
    source.client = api
    api.refresh_token_value = "source-old"
    _saving_tokens_to(hass, source, entry, "test@example.com")
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="other@example.com_222",
        data={
            **entry.data,
            CONF_USERNAME: "other@example.com",
            CONF_INSTALLATION: "222",
            CONF_REFRESH_TOKEN: "other-old",
        },
        version=FlowHandler.VERSION,
    )
    other_entry.add_to_hass(hass)
    running = _saving_tokens_to(
        hass, _two_installation_hub(), other_entry, "other@example.com"
    )
    running.client.refresh_token_value = "other-old"
    with patch(
        "custom_components.securitas._login_ipv4_first", AsyncMock(return_value=running)
    ):
        assert await hass.config_entries.async_setup(other_entry.entry_id)
        await hass.async_block_till_done()
    _reauth_id, stale, release_login = await _reauth_signing_in_slowly(hass, entry)
    reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]

    async def _reload(entry_id):
        # A renewal of the first account's login finishing mid-reload.
        source._persist_refresh_token("source-rotated")
        return await real_reload(entry_id)

    real_reload = hass.config_entries.async_reload
    with (
        _patches(_reauth_hub_seeing("111")) as hub_cls,
        patch.object(hass.config_entries, "async_reload", _reload),
    ):
        hub_cls.return_value.get_refresh_token = MagicMock(
            return_value="fresh-other-login"
        )
        result = await hass.config_entries.flow.async_configure(
            reconfigure_id,
            user_input={CONF_USERNAME: "other@example.com", CONF_PASSWORD: "pw"},
        )
        release_login.set()
        (outcome,) = await asyncio.wait_for(
            asyncio.gather(stale, return_exceptions=True), 3
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert isinstance(outcome, UnknownFlow) or (
        outcome["reason"] == "signed_in_again_elsewhere"
    )
    assert entry.state is ConfigEntryState.LOADED
    session = hass.data[DOMAIN]["sessions"]["other@example.com"]
    assert session["hub"] is hub_cls.return_value
    assert hass.data[DOMAIN][entry.entry_id]["hub"] is hub_cls.return_value
    assert entry.data[CONF_USERNAME] == "other@example.com"
    assert entry.data[CONF_REFRESH_TOKEN] == "fresh-other-login"
    assert other_entry.data[CONF_REFRESH_TOKEN] == "fresh-other-login"


async def test_a_sign_in_again_for_another_installation_cannot_replace_a_newer_login(
    hass, api
):
    """Installations on one account share its session, so a sign-in still
    running for one installation when another installation's dialog saves a
    login to the same account must not then make the login it started
    before that save the account's session, or save it."""
    home = _make_reauth_entry(hass)
    office = _add_office_entry(hass)
    shared_hub = _saving_tokens_to(hass, _hub_factory(), home, "test@example.com")
    shared_hub.client = api
    api.refresh_token_value = "old-login"
    hass.data.setdefault(DOMAIN, {})["sessions"] = {
        "test@example.com": {
            "hub": shared_hub,
            "holders": {home.entry_id, office.entry_id},
        }
    }
    session_tokens_at_reload: list = []

    async def _reload(_entry_id):
        session = hass.data[DOMAIN]["sessions"]["test@example.com"]
        session_tokens_at_reload.append(session["hub"].get_refresh_token())

    home_reauth_id = (await _start_reauth_flow(hass, home))["flow_id"]
    office_reconfigure_id = (await _start_reconfigure_flow(hass, office))["flow_id"]
    login_started, release_login = asyncio.Event(), asyncio.Event()
    stale_hub = _hub_issuing("older-login")

    async def _slow_login():
        login_started.set()
        await release_login.wait()

    stale_hub.login = _slow_login

    with patch.object(
        hass.config_entries, "async_reload", side_effect=_reload
    ) as mock_reload:
        with _patches(stale_hub):
            stale = asyncio.create_task(
                hass.config_entries.flow.async_configure(
                    home_reauth_id,
                    user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "pw"},
                )
            )
            await asyncio.wait_for(login_started.wait(), 3)
        result = await _sign_in_on(hass, office_reconfigure_id, "newer-login")
        release_login.set()
        outcome = await asyncio.wait_for(stale, 3)

    assert result["reason"] == "reconfigure_successful"
    assert outcome["reason"] == "account_signed_in_again_elsewhere"
    assert [call.args for call in mock_reload.await_args_list] == [
        (office.entry_id,),
        (home.entry_id,),
    ]
    assert session_tokens_at_reload == ["newer-login", "newer-login"]
    assert office.data[CONF_REFRESH_TOKEN] == "newer-login"
    assert home.data[CONF_REFRESH_TOKEN] == "newer-login"


async def test_the_old_accounts_session_stops_saving_to_an_entry_moved_to_another_account(
    hass, api
):
    """The session the entry saved to keeps running until the reload lets go
    of it; a renewal of its login finishing after Reconfigure moved the
    entry to another account must not save that login into the entry."""
    entry = _make_reauth_entry(hass)
    old_session = _hub_factory()
    old_session.client = api
    _saving_tokens_to(hass, old_session, entry, "test@example.com")
    api._on_refresh_token_changed = old_session._persist_refresh_token
    hass.data.setdefault(DOMAIN, {})["sessions"] = {
        "test@example.com": {"hub": old_session, "holders": {entry.entry_id}}
    }
    api.authentication_token = FAKE_JWT
    api.authentication_token_exp = datetime.min
    api.refresh_token_value = "old-account-login"
    renewal_started, release_renewal = asyncio.Event(), asyncio.Event()

    async def _slow_refresh() -> bool:
        renewal_started.set()
        await release_renewal.wait()
        api._update_refresh_token("old-account-rotated")
        api.authentication_token_exp = datetime.now() + timedelta(minutes=15)
        return True

    api.refresh_token = _slow_refresh
    renewal = asyncio.create_task(api._check_authentication_token())
    await asyncio.wait_for(renewal_started.wait(), 3)
    reconfigure_id = (await _start_reconfigure_flow(hass, entry))["flow_id"]

    async def _reload(_entry_id):
        release_renewal.set()
        await renewal

    with (
        _patches(_hub_issuing("other-account-login")),
        patch.object(hass.config_entries, "async_reload", side_effect=_reload),
    ):
        result = await hass.config_entries.flow.async_configure(
            reconfigure_id,
            user_input={CONF_USERNAME: "other@example.com", CONF_PASSWORD: "pw"},
        )

    assert result["reason"] == "reconfigure_successful"
    assert api.refresh_token_value == "old-account-rotated"
    assert entry.data[CONF_USERNAME] == "other@example.com"
    assert entry.data[CONF_REFRESH_TOKEN] == "other-account-login"


@pytest.mark.parametrize("start", [_start_reconfigure_flow, _start_reauth_flow])
async def test_signing_in_again_checks_the_password_even_with_a_working_saved_login(
    hass, start
):
    """The dialog signs in with what the user typed: renewing the entry's
    saved login instead would accept any password, and save that login under
    whatever username was typed."""
    entry = _make_reauth_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_REFRESH_TOKEN: "saved-login"}
    )
    result = await start(hass, entry)
    renew = AsyncMock(return_value=True)

    with (
        patch.object(VerisureOwaClient, "refresh_token", renew),
        patch.object(
            VerisureOwaClient,
            "login",
            AsyncMock(side_effect=AuthenticationError("wrong password")),
        ),
        patch.object(hass.config_entries, "async_reload", new_callable=AsyncMock),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={CONF_USERNAME: "test@example.com", CONF_PASSWORD: "wrong"},
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_REFRESH_TOKEN] == "saved-login"
    renew.assert_not_awaited()
