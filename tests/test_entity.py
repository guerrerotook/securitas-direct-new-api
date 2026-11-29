"""Tests for the shared entity helpers in entity.py."""

from homeassistant.helpers import device_registry as dr

from custom_components.securitas import DOMAIN
from custom_components.securitas import entity as entity_mod
from custom_components.securitas.entity import camera_device_info, lock_device_info
from custom_components.securitas.verisure_owa_api.models import (
    CameraDevice,
    Installation,
)
from tests.ha_harness import MockConfigEntry, device_info_fields


def _make_installation():
    return Installation(
        number="100001",
        alias="Home",
        panel="SDVFAST",
        type="PLUS",
        address="123 St",
    )


def _make_camera_device():
    return CameraDevice(
        id="c1",
        code=1,
        zone_id="YR08",
        name="Hall",
        device_type="YR",
        serial_number="sn",
    )


def _register_installation_device(hass) -> tuple[dr.DeviceEntry, str]:
    """Register the installation parent device in the real registry."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "v4_securitas_direct.100001")},
        manufacturer="Verisure",
    )
    return device, entry.entry_id


def test_securitas_device_info_uses_v5_schema():
    from custom_components.securitas.entity import securitas_device_info

    inst = _make_installation()
    info = device_info_fields(securitas_device_info(inst))
    assert (DOMAIN, "v4_securitas_direct.100001") in info["identifiers"]
    assert info["manufacturer"] == "Verisure"


def test_camera_device_info_uses_v5_schema():
    inst = _make_installation()
    cam = _make_camera_device()
    info = device_info_fields(camera_device_info(inst, cam))
    assert (DOMAIN, "v4_securitas_direct.100001_camera_YR08") in info["identifiers"]
    assert info["via_device"] == (DOMAIN, "v4_securitas_direct.100001")
    assert info["manufacturer"] == "Verisure"


def test_camera_device_info_uses_via_device_when_id_unsupported(monkeypatch):
    """On HA < 2026.8 (no via_device_id), the parent link stays via_device."""
    monkeypatch.setattr(entity_mod, "_SUPPORTS_VIA_DEVICE_ID", False)
    info = device_info_fields(
        camera_device_info(_make_installation(), _make_camera_device())
    )
    assert info["via_device"] == (DOMAIN, "v4_securitas_direct.100001")
    assert "via_device_id" not in info


async def test_camera_device_info_uses_via_device_id_when_supported(hass, monkeypatch):
    """On HA >= 2026.8, link the child by the parent's registry id."""
    monkeypatch.setattr(entity_mod, "_SUPPORTS_VIA_DEVICE_ID", True)
    parent, entry_id = _register_installation_device(hass)

    def get_device_id(_hass, identifier, *, config_entry_id):
        assert identifier == (DOMAIN, "v4_securitas_direct.100001")
        assert config_entry_id == entry_id
        return parent.id

    monkeypatch.setattr(
        entity_mod.dr,
        "async_get_device_id_by_identifier",
        get_device_id,
        raising=False,
    )
    info = device_info_fields(
        camera_device_info(
            _make_installation(),
            _make_camera_device(),
            hass,
            config_entry_id=entry_id,
        )
    )
    assert info["via_device_id"] == parent.id
    assert "via_device" not in info


async def test_camera_device_info_falls_back_when_parent_missing(hass, monkeypatch):
    """via_device_id supported but the parent isn't registered yet → keep
    via_device so HA links it exactly as before (no first-setup regression)."""
    monkeypatch.setattr(entity_mod, "_SUPPORTS_VIA_DEVICE_ID", True)

    def get_missing_device_id(_hass, _identifier, *, config_entry_id):
        raise ValueError

    monkeypatch.setattr(
        entity_mod.dr,
        "async_get_device_id_by_identifier",
        get_missing_device_id,
        raising=False,
    )
    info = device_info_fields(
        camera_device_info(
            _make_installation(),
            _make_camera_device(),
            hass,
            config_entry_id="missing-entry",
        )
    )
    assert info["via_device"] == (DOMAIN, "v4_securitas_direct.100001")
    assert "via_device_id" not in info


def test_camera_device_info_without_hass_uses_via_device(monkeypatch):
    """No hass (can't resolve the registry) → keep via_device even on new HA."""
    monkeypatch.setattr(entity_mod, "_SUPPORTS_VIA_DEVICE_ID", True)
    info = device_info_fields(
        camera_device_info(_make_installation(), _make_camera_device(), None)
    )
    assert info["via_device"] == (DOMAIN, "v4_securitas_direct.100001")
    assert "via_device_id" not in info


# HA 2026.12 reports a DeviceInfo read or written like a dict with this.
_DEVICE_INFO_AS_DICT = "as device infos are dataclasses"


def _build_child_device_infos(hass, config_entry_id) -> list:
    """Build the camera and lock child-device DeviceInfo."""
    return [
        camera_device_info(
            _make_installation(),
            _make_camera_device(),
            hass,
            config_entry_id=config_entry_id,
        ),
        lock_device_info(
            _make_installation(),
            "01",
            "Front door",
            None,
            hass,
            config_entry_id=config_entry_id,
        ),
    ]


def test_child_device_info_without_hass_is_not_used_as_a_dict(caplog):
    _build_child_device_infos(None, None)
    assert _DEVICE_INFO_AS_DICT not in caplog.text


async def test_child_device_info_linked_by_parent_id_is_not_used_as_a_dict(
    hass, caplog
):
    parent, entry_id = _register_installation_device(hass)
    infos = _build_child_device_infos(hass, entry_id)
    if entity_mod._SUPPORTS_VIA_DEVICE_ID:
        for info in infos:
            assert device_info_fields(info)["via_device_id"] == parent.id
    assert _DEVICE_INFO_AS_DICT not in caplog.text
