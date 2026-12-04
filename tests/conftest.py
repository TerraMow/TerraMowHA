"""Shared fixtures for TerraMow tests."""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.terramow import async_setup_entry
from custom_components.terramow.const import DOMAIN
from custom_components.terramow.lawn_mower import TerraMowLawnMowerEntity

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow Home Assistant to discover integrations from this repository."""
    yield


@pytest.fixture
def registered_mower(hass):
    """建立真实配置条目和运行绑定；只隔离平台启动，不建立网络连接。"""

    async def create(host="192.0.2.117", *, entry=None):
        if entry is None:
            entry = MockConfigEntry(
                domain=DOMAIN,
                title=f"Mower {host}",
                unique_id=host,
                data={CONF_HOST: host, CONF_PASSWORD: ""},
            )
            entry.add_to_hass(hass)
        with patch.object(
            hass.config_entries, "async_forward_entry_setups", new=AsyncMock()
        ):
            assert await async_setup_entry(hass, entry)
        mower = TerraMowLawnMowerEntity(hass.data[DOMAIN][entry.entry_id], hass)
        mower.register_all_callbacks()
        return entry, mower

    return create
