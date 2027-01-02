"""Constants for the Verisure OWA integration."""

import hashlib
import json
from pathlib import Path

from homeassistant.const import Platform

DOMAIN = "securitas"
SIGNAL_CAMERA_STATE = f"{DOMAIN}_camera_state"  # state-only update, no token rotation
PROJECT_URL = "https://github.com/guerrerotook/securitas-direct-new-api"


def _file_hash(path: Path) -> str:
    """Return a short content hash for cache-busting."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def _integration_version() -> str:
    """Read the integration version from manifest.json.

    Bundled into card URLs so every release shifts the cache key even
    when a card's bytes are unchanged — protects against
    browser/Lovelace-resource caches that latched the previous URL.
    """
    with open(Path(__file__).parent / "manifest.json", encoding="utf-8") as f:
        return json.load(f)["version"]


_WWW = Path(__file__).parent / "www"
_VERSION = _integration_version()


def _card_url(filename: str) -> str:
    return f"/verisure-owa-panel/{filename}?v={_file_hash(_WWW / filename)}-{_VERSION}"


CARD_BASE_URL = "/verisure-owa-panel/verisure-owa-alarm-card.js"
CARD_URL = _card_url("verisure-owa-alarm-card.js")
# Lightweight chip/badge/Tile-feature module — registered as its own resource
# so the always-visible alarm elements render without first downloading the
# heavy alarm-card bundle.
CHIP_CARD_BASE_URL = "/verisure-owa-panel/verisure-owa-alarm-chip.js"
CHIP_CARD_URL = _card_url("verisure-owa-alarm-chip.js")
CAMERA_CARD_BASE_URL = "/verisure-owa-panel/verisure-owa-camera-card.js"
CAMERA_CARD_URL = _card_url("verisure-owa-camera-card.js")
ACTIVITY_LOG_CARD_BASE_URL = "/verisure-owa-panel/verisure-owa-activity-log-card.js"
ACTIVITY_LOG_CARD_URL = _card_url("verisure-owa-activity-log-card.js")
# Loaded on every page via add_extra_js_url, not as a Lovelace resource: HA
# loads resources only on dashboards, and More Info opens from any page.
MORE_INFO_BASE_URL = "/verisure-owa-panel/verisure-owa-more-info.js"
MORE_INFO_MODULE_URL = _card_url("verisure-owa-more-info.js")
MORE_INFO_ELEMENT = "more-info-verisure-owa-alarm"

CONF_ADVANCED = "advanced"
CONF_COUNTRY = "country"
CONF_REFRESH_TOKEN = "refresh_token"
# True when the owner chose to store the password, unencrypted, in entry data.
CONF_KEEP_PASSWORD = "keep_password"
CONF_CODE_ARM_REQUIRED = "code_arm_required"
# The alarm/lock PIN is persisted hashed (see pin_crypto.hash_pin), never as
# plain text — CONF_CODE (homeassistant.const) is only used as the config-
# flow/options-flow form field name for the raw user-entered value, which is
# hashed before being written to entry.data/entry.options under these keys.
CONF_CODE_HASH = "code_hash"
# isdigit()-ness of the raw PIN, captured at hash time — needed for
# code_format (NUMBER vs TEXT) since that can no longer be derived from the
# (irreversible) hash itself.
CONF_CODE_IS_NUMERIC = "code_is_numeric"
CONF_DEVICE_INDIGITALL = "idDeviceIndigitall"
CONF_ENTRY_ID = "entry_id"
CONF_DELAY_CHECK_OPERATION = "delay_check_operation"
CONF_OPERATION_POLL_TIMEOUT = "operation_poll_timeout"
CONF_MAP_HOME = "map_home"
CONF_MAP_AWAY = "map_away"
CONF_MAP_NIGHT = "map_night"
CONF_MAP_CUSTOM = "map_custom"
CONF_MAP_VACATION = "map_vacation"
CONF_NOTIFY_GROUP = "notify_group"
CONF_FORCE_ARM_NOTIFICATIONS = "force_arm_notifications"
# Gate for server-side auto-force-arm per installation. Off by default:
# force-arming bypasses open doors/windows, low battery, and supervision
# warnings, and some panels don't support it at all, so the option must be
# opted into per installation. When on, the alarm entity advertises
# `auto_force_arm_enabled` and offers the shared toggle backed by
# CONF_AUTO_FORCE_ARM_ACTIVE.
CONF_AUTO_FORCE_ARM = "auto_force_arm"
# Runtime-toggled server-side auto-force-arm active state per installation
# (data-only map ``{<installation.number>: bool}``, not options-managed so
# toggling via ``verisure_owa.set_auto_force_arm`` persists across restarts
# without reloading the config entry).
CONF_AUTO_FORCE_ARM_ACTIVE = "auto_force_arm_active"
CONF_INSTALLATION = "installation"
CONF_ENABLE_INTERIOR_PANEL = "enable_interior_panel"
CONF_ENABLE_PERIMETER_PANEL = "enable_perimeter_panel"
CONF_ENABLE_ANNEX_PANEL = "enable_annex_panel"
# The sub-panel toggles, which are the *only* options-managed keys the config
# flow seeds into entry.options when it creates the entry (everything else
# starts life in entry.data). Lives here rather than in config_flow so
# __init__ can read it without importing config_flow, which imports __init__.
PANEL_OPTION_KEYS: tuple[str, ...] = (
    CONF_ENABLE_PERIMETER_PANEL,
    CONF_ENABLE_INTERIOR_PANEL,
    CONF_ENABLE_ANNEX_PANEL,
)
# Opt-in to continuous background polling of the activity timeline. When off
# (the default) the ActivityCoordinator runs on-demand only — the activity-log
# card drives refreshes while it's on screen, so the integration makes no
# per-minute API calls when nobody's viewing it. When on, the coordinator polls
# every _DEFAULT_ACTIVITY_INTERVAL, which also keeps verisure_owa_activity event
# automations firing even with no card open.
CONF_ENABLE_ACTIVITY_POLLING = "enable_activity_polling"
# Read-only mode: the integration reports the alarm state but cannot arm,
# disarm, lock or take pictures. Enforced at the API client (an allowlist of
# read operations), and reflected in the entities.
CONF_READ_ONLY = "read_only"
# Translation key of the error an action refused in read-only mode raises.
READ_ONLY_MODE_ERROR = "read_only_mode"
# Persisted list of API command strings (e.g. "ARMNIGHT1") the panel has
# already rejected at runtime. Hydrated into the CommandResolver on setup
# so a sub-panel mode disabled by a 400 response stays disabled across
# HA restarts — otherwise the user would re-encounter the same failure
# until they manually edited storage.
CONF_UNSUPPORTED_COMMANDS = "unsupported_commands"

DEFAULT_SCAN_INTERVAL = 120
DEFAULT_CODE_ARM_REQUIRED = False
DEFAULT_ENABLE_ACTIVITY_POLLING = False
DEFAULT_READ_ONLY = False
DEFAULT_FORCE_ARM_NOTIFICATIONS = True
DEFAULT_AUTO_FORCE_ARM = False
DEFAULT_DELAY_CHECK_OPERATION = 2
# Wall-clock seconds to wait for an arm/disarm confirmation poll to leave
# the WAIT state before treating the operation as accepted-but-unconfirmed.
# Raised from the legacy hard-coded 60 s — the IT (SDVECU) backend routinely
# stays on `alarm-manager.processing.request` longer than that (issue #508).
DEFAULT_OPERATION_POLL_TIMEOUT = 120.0
DEFAULT_CODE = ""
DEFAULT_COUNTRY = "ES"
API_CACHE_TTL = 60  # seconds — sensor data changes hourly at most

COUNTRY_CODES: list[str] = ["AR", "BR", "CL", "ES", "FR", "GB", "IE", "IT", "PE", "PT"]

PLATFORMS = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.SENSOR,
    Platform.LOCK,
]

SENTINEL_SERVICE_NAMES: frozenset[str] = frozenset({"CONFORT", "COMFORTO", "COMFORT"})

# Lock automations (issue #449) — per-lock auto-lock-on-arm and
# auto-disarm-on-unlock configuration.
CONF_LOCK_AUTOMATIONS = "lock_automations"
# Reuse the alarm's local PIN (CONF_CODE) to gate lock/unlock/open on smart
# locks. No effect when CONF_CODE is empty.
CONF_LOCK_CODE_REQUIRED = "lock_code_required"
DEFAULT_LOCK_CODE_REQUIRED = False
CIRCUIT_INTERIOR = "interior"
CIRCUIT_PERIMETER = "perimeter"
CIRCUIT_ANNEX = "annex"
LOCK_CIRCUITS: tuple[str, ...] = (CIRCUIT_INTERIOR, CIRCUIT_PERIMETER, CIRCUIT_ANNEX)
