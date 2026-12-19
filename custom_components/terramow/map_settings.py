"""Map-level mowing settings edited through DP120.

Thorough corner cutting and the high-grass edge trim mode belong to a map and
live in its ``mow_param`` object. They are changed with DP120 map edit
commands (docs/en/developers/map_edit.md). A change counts as done only when
the mower has accepted the request and a fresh snapshot of the same map shows
the new value.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import DOMAIN

if TYPE_CHECKING:
    from . import TerraMowBasicData
    from .lawn_mower import TerraMowLawnMowerEntity

_LOGGER = logging.getLogger(__name__)

MAP_EDIT_DP = 120
# Waiting for the DP120 reply, and then for a fresh map snapshot.
MAP_EDIT_REPLY_TIMEOUT = 5.0
MAP_EDIT_VERIFY_TIMEOUT = 15.0
# DP120 reply code that may accompany an applied setting.
MAP_EDIT_CODE_MAP_NOT_SENT = 203

COMMAND_THOROUGH_CORNER_CUTTING = "MAP_EDIT_COMMAND_SET_THOROUGH_CORNER_CUTTING"
COMMAND_HIGH_GRASS_EDGE_TRIM_MODE = "MAP_EDIT_COMMAND_SET_HIGH_GRASS_EDGE_TRIM_MODE"

# DP127 module feature versions that use the map-level DP120 interface.
FEATURE_THOROUGH_CORNER_CUTTING = "thorough_corner_cutting"
FEATURE_HIGH_GRASS_EDGE_TRIM = "high_grass_edge_trim"
MAP_LEVEL_FEATURE_VERSIONS = {
    FEATURE_THOROUGH_CORNER_CUTTING: 2,
    FEATURE_HIGH_GRASS_EDGE_TRIM: 3,
}

# HA option -> device enum, in display order.
HIGH_GRASS_EDGE_TRIM_MODES = {
    "disabled": "HIGH_GRASS_EDGE_TRIM_DISABLED",
    "standard": "HIGH_GRASS_EDGE_TRIM_STANDARD",
    "enhanced": "HIGH_GRASS_EDGE_TRIM_ENHANCED",
}
_DEVICE_TO_OPTION = {
    device: option for option, device in HIGH_GRASS_EDGE_TRIM_MODES.items()
}


def feature_version(basic_data: TerraMowBasicData, feature: str) -> int | None:
    """Return a DP127 module feature version, or None if not reported."""
    info = basic_data.firmware_version
    module = info.get("module") if isinstance(info, dict) else None
    value = module.get(feature) if isinstance(module, dict) else None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def supports_map_level(basic_data: TerraMowBasicData, feature: str) -> bool:
    """Whether the firmware edits this setting per map through DP120."""
    version = feature_version(basic_data, feature)
    return version is not None and version >= MAP_LEVEL_FEATURE_VERSIONS[feature]


def _mow_param(map_info: dict[str, Any]) -> dict[str, Any] | None:
    mow_param = map_info.get("mow_param")
    return mow_param if isinstance(mow_param, dict) else None


def read_thorough_corner_cutting(map_info: dict[str, Any]) -> bool | None:
    """The map's corner cutting setting; protobuf JSON omits a false value."""
    mow_param = _mow_param(map_info)
    if mow_param is None:
        return None
    value = mow_param.get("enable_thorough_corner_cutting", False)
    return value if isinstance(value, bool) else None


def read_high_grass_edge_trim_mode(map_info: dict[str, Any]) -> str | None:
    """The map's edge trim mode as an HA option; an omitted mode is disabled."""
    mow_param = _mow_param(map_info)
    if mow_param is None:
        return None
    trim = mow_param.get("high_grass_edge_trim_mode")
    if trim is None:
        return "disabled"
    if not isinstance(trim, dict):
        return None
    return _DEVICE_TO_OPTION.get(trim.get("mode", "HIGH_GRASS_EDGE_TRIM_DISABLED"))


def _same_map(map_info: dict[str, Any], map_id: Any) -> bool:
    return map_info.get("id") is not None and str(map_info.get("id")) == str(map_id)


class MapEditor:
    """Sends DP120 map edits one at a time and confirms them.

    A reply is matched by its ``seq`` and judged by ``code``; retained replies
    and replies to other requests are ignored. Success additionally needs a
    map snapshot that arrived after the request, for the same map, showing the
    requested value. Code 203 is verified the same way, because the setting
    may have been applied before map delivery failed.
    """

    def __init__(self, mower: TerraMowLawnMowerEntity) -> None:
        self._mower = mower
        self._replies: dict[int, asyncio.Future[int]] = {}
        self._lock = asyncio.Lock()
        self._snapshots = 0
        self._snapshot_event = asyncio.Event()

    def register_callbacks(self) -> None:
        """Listen for DP120 replies and map snapshots."""
        self._mower.register_callback(MAP_EDIT_DP, self.on_reply)
        self._mower.register_map_callback(self._on_map_snapshot)

    async def on_reply(self, payload: str, retained: bool = False) -> None:
        """Resolve the request whose seq the reply carries."""
        if retained:
            return
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        seq = data.get("seq")
        code = data.get("code", 0)
        if type(seq) is not int or seq <= 0 or type(code) is not int:
            return
        reply = self._replies.get(seq)
        if reply is not None and not reply.done():
            reply.set_result(code)

    async def _on_map_snapshot(self, _map_info: dict[str, Any]) -> None:
        self._snapshots += 1
        self._snapshot_event.set()

    async def async_apply(
        self,
        *,
        command: str,
        param_field: str,
        param: dict[str, Any],
        map_id: Any,
        read: Callable[[dict[str, Any]], Any],
        expected: Any,
    ) -> None:
        """Send one map edit and wait until it is confirmed, or raise."""
        mower = self._mower
        client = mower.mqtt_client
        if client is None or not client.is_connected():
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_connected"
            )
        if self._lock.locked():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="map_edit_busy"
            )
        async with self._lock:
            seq = mower.get_cmd_seq() or mower.get_cmd_seq()
            reply: asyncio.Future[int] = mower.hass.loop.create_future()
            self._replies[seq] = reply
            snapshots_before = self._snapshots
            try:
                info = mower.publish_data_point(
                    MAP_EDIT_DP,
                    {
                        "seq": seq,
                        "map_id": map_id,
                        "command": command,
                        param_field: param,
                    },
                )
                if info is None or info.rc != 0:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="not_connected"
                    )
                try:
                    code = await asyncio.wait_for(reply, MAP_EDIT_REPLY_TIMEOUT)
                except TimeoutError as err:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="map_edit_no_reply"
                    ) from err
            finally:
                self._replies.pop(seq, None)
                if not reply.done():
                    reply.cancel()
            if code not in (0, MAP_EDIT_CODE_MAP_NOT_SENT):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="map_edit_failed",
                    translation_placeholders={"code": str(code)},
                )
            verified = await self._async_verify(
                snapshots_before, map_id, read, expected
            )
            if verified is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="map_edit_not_confirmed",
                    translation_placeholders={"code": str(code)},
                )
            if not verified:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="map_edit_not_applied",
                    translation_placeholders={"code": str(code)},
                )

    async def _async_verify(
        self,
        snapshots_before: int,
        map_id: Any,
        read: Callable[[dict[str, Any]], Any],
        expected: Any,
    ) -> bool | None:
        """True when a fresh snapshot of the map shows the value.

        False when fresh snapshots of the map arrived but none showed it, and
        None when no fresh snapshot of the map arrived in time.
        """
        seen = snapshots_before
        saw_map = False
        try:
            async with asyncio.timeout(MAP_EDIT_VERIFY_TIMEOUT):
                while True:
                    self._snapshot_event.clear()
                    if self._snapshots > seen:
                        seen = self._snapshots
                        map_info = self._mower.map_info
                        if _same_map(map_info, map_id):
                            saw_map = True
                            if read(map_info) == expected:
                                return True
                    await self._snapshot_event.wait()
        except TimeoutError:
            return False if saw_map else None


class _MapSettingEntity:
    """Shared state for the map-level setting entities."""

    _attr_has_entity_name = True
    _attr_entity_category: EntityCategory | None = EntityCategory.CONFIG
    _attr_should_poll = False
    _feature: str
    _key: str

    basic_data: TerraMowBasicData
    hass: HomeAssistant

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={("TerraMowLawnMower", self.basic_data.stable_id)}
        )

    @property
    def unique_id(self) -> str:
        return f"lawn_mower.terramow@{self.basic_data.stable_id}.{self._key}"

    @property
    def _mower(self) -> TerraMowLawnMowerEntity | None:
        mower: TerraMowLawnMowerEntity | None = self.basic_data.lawn_mower
        return mower

    def _map_info(self) -> dict[str, Any]:
        mower = self._mower
        return mower.map_info if mower is not None else {}

    def _setting_available(self) -> bool:
        mower = self._mower
        return (
            mower is not None
            and bool(mower.mqtt_connected)
            and supports_map_level(self.basic_data, self._feature)
            and self._map_info().get("id") is not None
            and _mow_param(self._map_info()) is not None
        )

    def _target_map_id(self) -> Any:
        """The current map's ID, checked before any request is sent."""
        if not supports_map_level(self.basic_data, self._feature):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="map_edit_unsupported"
            )
        map_info = self._map_info()
        if map_info.get("id") is None or _mow_param(map_info) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="map_edit_no_map"
            )
        return map_info["id"]

    def _editor(self) -> MapEditor:
        mower = self._mower
        if mower is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_connected"
            )
        return mower.map_editor


class TerraMowThoroughCornerCuttingSwitch(_MapSettingEntity, SwitchEntity):
    """Thorough corner cutting for the current map."""

    _attr_translation_key = "thorough_corner_cutting"
    _attr_icon = "mdi:vector-square"
    _feature = FEATURE_THOROUGH_CORNER_CUTTING
    _key = "thorough_corner_cutting"

    def __init__(self, basic_data: TerraMowBasicData, hass: HomeAssistant) -> None:
        self.basic_data = basic_data
        self.hass = hass

    async def async_added_to_hass(self) -> None:
        """Refresh on map snapshots and connection changes."""
        await super().async_added_to_hass()
        _follow_map_and_connection(self)

    @property
    def available(self) -> bool:
        return self._setting_available()

    @property
    def is_on(self) -> bool | None:
        return read_thorough_corner_cutting(self._map_info())

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set(False)

    async def _async_set(self, enabled: bool) -> None:
        map_id = self._target_map_id()
        await self._editor().async_apply(
            command=COMMAND_THOROUGH_CORNER_CUTTING,
            param_field="set_thorough_corner_cutting_param",
            param={"enable_thorough_corner_cutting": enabled},
            map_id=map_id,
            read=read_thorough_corner_cutting,
            expected=enabled,
        )
        self.async_write_ha_state()


class TerraMowHighGrassEdgeTrimSelect(_MapSettingEntity, SelectEntity):
    """High-grass edge trim mode for the current map."""

    _attr_translation_key = "high_grass_edge_trim_mode"
    _attr_icon = "mdi:grass"
    _attr_options = list(HIGH_GRASS_EDGE_TRIM_MODES)
    _feature = FEATURE_HIGH_GRASS_EDGE_TRIM
    _key = "high_grass_edge_trim_mode"

    def __init__(self, basic_data: TerraMowBasicData, hass: HomeAssistant) -> None:
        self.basic_data = basic_data
        self.hass = hass

    async def async_added_to_hass(self) -> None:
        """Refresh on map snapshots and connection changes."""
        await super().async_added_to_hass()
        _follow_map_and_connection(self)

    @property
    def available(self) -> bool:
        return self._setting_available()

    @property
    def current_option(self) -> str | None:
        return read_high_grass_edge_trim_mode(self._map_info())

    async def async_select_option(self, option: str) -> None:
        if option not in HIGH_GRASS_EDGE_TRIM_MODES:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="map_edit_invalid_option",
                translation_placeholders={"option": option},
            )
        map_id = self._target_map_id()
        await self._editor().async_apply(
            command=COMMAND_HIGH_GRASS_EDGE_TRIM_MODE,
            param_field="set_high_grass_edge_trim_mode_param",
            param={
                "high_grass_edge_trim_mode": {
                    "mode": HIGH_GRASS_EDGE_TRIM_MODES[option]
                }
            },
            map_id=map_id,
            read=read_high_grass_edge_trim_mode,
            expected=option,
        )
        self.async_write_ha_state()


def _follow_map_and_connection(
    entity: TerraMowThoroughCornerCuttingSwitch | TerraMowHighGrassEdgeTrimSelect,
) -> None:
    """Write the entity's state on map snapshots and connection changes."""

    async def on_map(_map_info: dict[str, Any]) -> None:
        entity.async_write_ha_state()

    mower = entity.basic_data.lawn_mower
    if mower is not None:
        entity.async_on_remove(mower.register_map_callback(on_map))
    entity.async_on_remove(
        async_dispatcher_connect(
            entity.hass,
            f"terramow_{entity.basic_data.host}_map_status",
            entity.async_write_ha_state,
        )
    )
