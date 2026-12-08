"""Device registry lookups without the deprecated global async_get_device."""

import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.terramow as terramow
from custom_components.terramow import (
    TerraMowBasicData,
    async_get_entry_device,
    async_setup_entry,
)
from custom_components.terramow.const import DOMAIN
from custom_components.terramow.lawn_mower import TerraMowLawnMowerEntity

HOST = "192.0.2.40"
OLD_ID = ("TerraMowLanwMower", HOST)
NEW_ID = ("TerraMowLawnMower", HOST)
INTEGRATION_DIR = Path(terramow.__file__).resolve().parent


@pytest.fixture(autouse=True)
def forbid_global_lookup() -> Iterator[None]:
    """Fail if the integration uses the lookup that HA 2027.8 removes.

    Older Home Assistant versions call it internally, so only calls made from
    the integration's own code are rejected.
    """
    original = dr.DeviceRegistry.async_get_device

    def guarded(self, *args, **kwargs):
        caller = Path(sys._getframe(1).f_code.co_filename).resolve()
        if INTEGRATION_DIR in caller.parents:
            raise AssertionError("deprecated async_get_device called")
        return original(self, *args, **kwargs)

    with patch.object(dr.DeviceRegistry, "async_get_device", guarded):
        yield


def _entry(hass, host: str = HOST) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: host, CONF_PASSWORD: "secret"},
        unique_id=host,
    )
    entry.add_to_hass(hass)
    return entry


async def _setup(hass, entry: MockConfigEntry) -> None:
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", new=AsyncMock()
    ):
        assert await async_setup_entry(hass, entry)


async def test_lookup_is_scoped_to_config_entry(hass) -> None:
    """A device with the same identifier in another entry is not returned."""
    entry = _entry(hass)
    other = _entry(hass, "192.0.2.41")
    devices = dr.async_get(hass)
    other_device = devices.async_get_or_create(
        config_entry_id=other.entry_id, identifiers={NEW_ID}
    )

    assert async_get_entry_device(hass, entry.entry_id, NEW_ID) is None
    assert async_get_entry_device(hass, other.entry_id, NEW_ID) == other_device


async def test_setup_migrates_misspelled_identifier(hass) -> None:
    """Setup renames the legacy identifier of the entry's device."""
    entry = _entry(hass)
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={OLD_ID}
    )

    await _setup(hass, entry)

    assert devices.async_get(device.id).identifiers == {NEW_ID}
    assert hass.data[DOMAIN][entry.entry_id].config_entry_id == entry.entry_id


async def test_setup_keeps_legacy_device_when_new_one_exists(hass, caplog) -> None:
    """Setup does not migrate onto an identifier the entry already uses."""
    entry = _entry(hass)
    devices = dr.async_get(hass)
    legacy = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={OLD_ID}
    )
    current = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={NEW_ID}
    )

    await _setup(hass, entry)

    assert devices.async_get(legacy.id).identifiers == {OLD_ID}
    assert devices.async_get(current.id).identifiers == {NEW_ID}
    assert "Cannot migrate device" in caplog.text


async def test_setup_ignores_legacy_device_of_other_entry(hass) -> None:
    """Another entry's legacy device is left to that entry's own setup."""
    entry = _entry(hass)
    other = _entry(hass, "192.0.2.41")
    devices = dr.async_get(hass)
    foreign = devices.async_get_or_create(
        config_entry_id=other.entry_id, identifiers={OLD_ID}
    )

    await _setup(hass, entry)

    assert devices.async_get(foreign.id).identifiers == {OLD_ID}


async def test_model_name_updates_entry_device(hass) -> None:
    """A reported model name is written to the entry's device."""
    entry = _entry(hass)
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={NEW_ID}
    )
    mower = TerraMowLawnMowerEntity(
        TerraMowBasicData(HOST, "secret", config_entry_id=entry.entry_id), hass
    )

    await mower._async_update_device_model("TerraMow S1200")

    assert devices.async_get(device.id).model == "TerraMow S1200"


async def test_model_name_without_device_is_logged(hass, caplog) -> None:
    """Without a registered device the model update is skipped with a warning."""
    caplog.set_level(logging.WARNING, logger="custom_components.terramow")
    entry = _entry(hass)
    mower = TerraMowLawnMowerEntity(
        TerraMowBasicData(HOST, "secret", config_entry_id=entry.entry_id), hass
    )

    await mower._async_update_device_model("TerraMow S1200")

    assert "Device not found in registry for update" in caplog.text
    assert "Error updating device registry" not in caplog.text
