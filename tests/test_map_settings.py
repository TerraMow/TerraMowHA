"""Map-level mowing settings: DP120 edits confirmed by fresh map snapshots."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_PASSWORD, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.terramow import TerraMowBasicData
from custom_components.terramow.const import DOMAIN
from custom_components.terramow.lawn_mower import TerraMowLawnMowerEntity
from custom_components.terramow.map_settings import (
    COMMAND_HIGH_GRASS_EDGE_TRIM_MODE,
    COMMAND_THOROUGH_CORNER_CUTTING,
    TerraMowHighGrassEdgeTrimSelect,
    TerraMowThoroughCornerCuttingSwitch,
    feature_version,
    read_high_grass_edge_trim_mode,
    read_thorough_corner_cutting,
)
from custom_components.terramow.select import async_setup_entry as setup_select
from custom_components.terramow.switch import async_setup_entry as setup_switch

FIRMWARE = {"module": {"thorough_corner_cutting": 2, "high_grass_edge_trim": 3}}
STANDARD = "HIGH_GRASS_EDGE_TRIM_STANDARD"


def _map(map_id=1, corner=None, mode=None, mow_param=True) -> dict:
    data = {"id": map_id, "name": "Lawn", "map_state": "MAP_STATE_COMPLETE"}
    if mow_param:
        data["mow_param"] = {}
        if corner is not None:
            data["mow_param"]["enable_thorough_corner_cutting"] = corner
        if mode is not None:
            data["mow_param"]["high_grass_edge_trim_mode"] = {"mode": mode}
    return data


def _applied(map_info: dict, request: dict) -> dict:
    """The map as the mower would report it after applying the request."""
    new = json.loads(json.dumps(map_info))
    mow_param = new.setdefault("mow_param", {})
    if request["command"] == COMMAND_THOROUGH_CORNER_CUTTING:
        value = request["set_thorough_corner_cutting_param"][
            "enable_thorough_corner_cutting"
        ]
        mow_param["enable_thorough_corner_cutting"] = value
    else:
        mode = request["set_high_grass_edge_trim_mode_param"][
            "high_grass_edge_trim_mode"
        ]["mode"]
        mow_param["high_grass_edge_trim_mode"] = {"mode": mode}
    return new


@pytest.fixture
def mower(hass: HomeAssistant) -> TerraMowLawnMowerEntity:
    basic_data = TerraMowBasicData("192.0.2.51", "")
    basic_data.firmware_version = json.loads(json.dumps(FIRMWARE))
    entity = TerraMowLawnMowerEntity(basic_data, hass)
    entity.schedule_update_ha_state = MagicMock()
    entity.mqtt_connected = True
    entity.mqtt_client = MagicMock()
    entity.mqtt_client.is_connected.return_value = True
    entity.register_all_callbacks()
    entity._update_map_info(_map(corner=False, mode=STANDARD))
    # How the simulated mower answers a DP120 request.
    entity.requests = []
    entity.reply_code = 0  # None: no reply at all
    entity.apply_edit = True  # change the map before sending the snapshot
    entity.send_snapshot = True

    def publish(topic: str, payload: str) -> SimpleNamespace:
        data = json.loads(payload)
        if topic == "data_point/120/app":
            entity.requests.append(data)
            hass.async_create_task(_answer(entity, data))
        return SimpleNamespace(rc=0)

    entity.mqtt_client.publish.side_effect = publish
    return entity


async def _answer(mower: TerraMowLawnMowerEntity, request: dict) -> None:
    if mower.reply_code is None:
        return
    await mower.map_editor.on_reply(
        json.dumps({"seq": request["seq"], "code": mower.reply_code})
    )
    if mower.send_snapshot:
        current = mower.map_info
        mower._update_map_info(
            _applied(current, request) if mower.apply_edit else dict(current)
        )


async def _entity(hass: HomeAssistant, entity_class, mower):
    entity = entity_class(mower.basic_data, hass)
    entity.entity_id = f"x.{entity_class.__name__.lower()}"
    entity.async_write_ha_state = callback(MagicMock())
    await entity.async_added_to_hass()
    return entity


@pytest.fixture
def short_timeouts():
    with (
        patch("custom_components.terramow.map_settings.MAP_EDIT_REPLY_TIMEOUT", 0.05),
        patch("custom_components.terramow.map_settings.MAP_EDIT_VERIFY_TIMEOUT", 0.1),
    ):
        yield


# --------------------------------------------------------------------------
# Registration and state
# --------------------------------------------------------------------------


async def test_entities_are_registered(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: mower.host, CONF_PASSWORD: ""}
    )
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = mower.basic_data
    switches, selects = MagicMock(), MagicMock()
    # Without a map, the zone select set up alongside writes no state yet.
    mower._map_info = {}

    await setup_switch(hass, entry, switches)
    await setup_select(hass, entry, selects)

    (switch,) = [
        e
        for e in switches.call_args.args[0]
        if isinstance(e, TerraMowThoroughCornerCuttingSwitch)
    ]
    (select,) = [
        e
        for e in selects.call_args.args[0]
        if isinstance(e, TerraMowHighGrassEdgeTrimSelect)
    ]
    stable_id = mower.basic_data.stable_id
    assert (
        switch.unique_id == f"lawn_mower.terramow@{stable_id}.thorough_corner_cutting"
    )
    assert switch.translation_key == "thorough_corner_cutting"
    assert switch.entity_category is EntityCategory.CONFIG
    assert select.unique_id == (
        f"lawn_mower.terramow@{stable_id}.high_grass_edge_trim_mode"
    )
    assert select.options == ["disabled", "standard", "enhanced"]
    assert select.device_info["identifiers"] == {("TerraMowLawnMower", stable_id)}


async def test_state_follows_map_snapshots_and_map_switches(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)
    select = await _entity(hass, TerraMowHighGrassEdgeTrimSelect, mower)
    assert switch.available and select.available
    assert switch.is_on is False
    assert select.current_option == "standard"

    # A change made outside HA arrives as a new snapshot of the map.
    mower._update_map_info(_map(corner=True, mode="HIGH_GRASS_EDGE_TRIM_ENHANCED"))
    await hass.async_block_till_done()
    assert switch.is_on is True
    assert select.current_option == "enhanced"
    switch.async_write_ha_state.assert_called()

    # Switching to another map shows that map's settings; protobuf JSON omits
    # false and the default (disabled) mode.
    mower._update_map_info(_map(map_id=2))
    await hass.async_block_till_done()
    assert switch.is_on is False
    assert select.current_option == "disabled"


async def test_map_without_settings_is_unavailable(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)
    mower._map_info = _map(mow_param=False)
    assert not switch.available
    assert switch.is_on is None

    with pytest.raises(ServiceValidationError) as err:
        await switch.async_turn_on()
    assert err.value.translation_key == "map_edit_no_map"
    assert mower.requests == []


async def test_disconnected_is_unavailable_and_sends_nothing(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    select = await _entity(hass, TerraMowHighGrassEdgeTrimSelect, mower)
    mower.mqtt_connected = False
    mower.mqtt_client.is_connected.return_value = False
    assert not select.available

    with pytest.raises(HomeAssistantError) as err:
        await select.async_select_option("enhanced")
    assert err.value.translation_key == "not_connected"
    assert mower.requests == []


@pytest.mark.parametrize(
    "module",
    [
        {},  # not reported
        {"thorough_corner_cutting": 1, "high_grass_edge_trim": 2},  # DP150 only
        {"thorough_corner_cutting": 0, "high_grass_edge_trim": 0},
    ],
)
async def test_unsupported_firmware_is_unavailable(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity, module
) -> None:
    mower.basic_data.firmware_version = {"module": module}
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)
    select = await _entity(hass, TerraMowHighGrassEdgeTrimSelect, mower)
    assert not switch.available
    assert not select.available

    for action in (switch.async_turn_on(), select.async_select_option("enhanced")):
        with pytest.raises(ServiceValidationError) as err:
            await action
        assert err.value.translation_key == "map_edit_unsupported"
    assert mower.requests == []


def test_feature_version_parsing() -> None:
    data = TerraMowBasicData("192.0.2.52", "")
    assert feature_version(data, "thorough_corner_cutting") is None
    data.firmware_version = {"module": {"a": "3", "b": True, "c": "x", "d": 2}}
    assert feature_version(data, "a") == 3
    assert feature_version(data, "b") is None
    assert feature_version(data, "c") is None
    assert feature_version(data, "d") == 2
    data.firmware_version = {"module": "broken"}
    assert feature_version(data, "a") is None


def test_readers_handle_odd_map_data() -> None:
    assert (
        read_thorough_corner_cutting(
            {"mow_param": {"enable_thorough_corner_cutting": "yes"}}
        )
        is None
    )
    assert (
        read_high_grass_edge_trim_mode(
            {"mow_param": {"high_grass_edge_trim_mode": "x"}}
        )
        is None
    )
    assert (
        read_high_grass_edge_trim_mode({"mow_param": {"high_grass_edge_trim_mode": {}}})
        == "disabled"
    )
    assert (
        read_high_grass_edge_trim_mode(
            {"mow_param": {"high_grass_edge_trim_mode": {"mode": "NEW"}}}
        )
        is None
    )


def test_http_map_body_keeps_mow_param(mower: TerraMowLawnMowerEntity) -> None:
    info = mower._build_map_info_from_map_data(
        {"id": 7, "mow_param": {"enable_thorough_corner_cutting": True}}
    )
    assert info["mow_param"] == {"enable_thorough_corner_cutting": True}


# --------------------------------------------------------------------------
# Edits
# --------------------------------------------------------------------------


async def test_switch_on_and_off_are_sent_and_confirmed(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)

    await switch.async_turn_on()
    assert switch.is_on is True
    await switch.async_turn_off()
    assert switch.is_on is False

    on, off = mower.requests
    assert on["command"] == COMMAND_THOROUGH_CORNER_CUTTING
    assert on["map_id"] == 1
    assert on["set_thorough_corner_cutting_param"] == {
        "enable_thorough_corner_cutting": True
    }
    assert off["set_thorough_corner_cutting_param"] == {
        "enable_thorough_corner_cutting": False
    }
    assert on["seq"] and off["seq"] and on["seq"] != off["seq"]
    assert set(on) == {"seq", "map_id", "command", "set_thorough_corner_cutting_param"}


@pytest.mark.parametrize(
    ("option", "mode"),
    [
        ("disabled", "HIGH_GRASS_EDGE_TRIM_DISABLED"),
        ("standard", "HIGH_GRASS_EDGE_TRIM_STANDARD"),
        ("enhanced", "HIGH_GRASS_EDGE_TRIM_ENHANCED"),
    ],
)
async def test_every_mode_is_sent_and_confirmed(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity, option, mode
) -> None:
    select = await _entity(hass, TerraMowHighGrassEdgeTrimSelect, mower)

    await select.async_select_option(option)

    (request,) = mower.requests
    assert request["command"] == COMMAND_HIGH_GRASS_EDGE_TRIM_MODE
    assert request["set_high_grass_edge_trim_mode_param"] == {
        "high_grass_edge_trim_mode": {"mode": mode}
    }
    assert select.current_option == option


async def test_invalid_option_sends_nothing(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    select = await _entity(hass, TerraMowHighGrassEdgeTrimSelect, mower)
    with pytest.raises(ServiceValidationError) as err:
        await select.async_select_option("turbo")
    assert err.value.translation_key == "map_edit_invalid_option"
    assert mower.requests == []


async def test_edit_targets_the_current_map(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    mower._update_map_info(_map(map_id=2, corner=False))
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)

    await switch.async_turn_on()

    assert mower.requests[0]["map_id"] == 2


async def test_snapshot_of_another_map_does_not_confirm(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity, short_timeouts
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)

    async def answer_with_other_map(request: dict) -> None:
        await mower.map_editor.on_reply(json.dumps({"seq": request["seq"]}))
        mower._update_map_info(_map(map_id=9, corner=True))

    mower.mqtt_client.publish.side_effect = lambda topic, payload: (
        hass.async_create_task(answer_with_other_map(json.loads(payload)))
        and SimpleNamespace(rc=0)
    )
    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()
    assert err.value.translation_key == "map_edit_not_confirmed"


async def test_unrelated_and_retained_replies_are_ignored(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)

    async def answer(request: dict) -> None:
        seq = request["seq"]
        editor = mower.map_editor
        await editor.on_reply(json.dumps({"seq": seq + 1, "code": 201}))
        await editor.on_reply(json.dumps({"seq": seq, "code": 201}), retained=True)
        await editor.on_reply(json.dumps({"code": 201}))  # no seq
        await editor.on_reply(json.dumps({"seq": seq, "code": "201"}))
        await editor.on_reply("not json")
        await editor.on_reply("[]")
        # The real reply: code omitted means success.
        await editor.on_reply(json.dumps({"seq": seq}))
        mower._update_map_info(_applied(mower.map_info, request))

    mower.mqtt_client.publish.side_effect = lambda topic, payload: (
        hass.async_create_task(answer(json.loads(payload))) and SimpleNamespace(rc=0)
    )
    await switch.async_turn_on()
    assert switch.is_on is True


async def test_retained_flag_reaches_the_reply_handler(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity, short_timeouts
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)

    def publish(topic: str, payload: str) -> SimpleNamespace:
        seq = json.loads(payload)["seq"]
        message = SimpleNamespace(
            topic="data_point/120/robot",
            payload=json.dumps({"seq": seq}).encode(),
            retain=True,
        )
        mower.on_mqtt_message(None, None, message)
        return SimpleNamespace(rc=0)

    mower.mqtt_client.publish.side_effect = publish
    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()
    assert err.value.translation_key == "map_edit_no_reply"


async def test_rejected_edit_raises_with_the_code(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)
    mower.reply_code = 201

    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()
    assert err.value.translation_key == "map_edit_failed"
    assert err.value.translation_placeholders == {"code": "201"}


async def test_no_reply_times_out(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity, short_timeouts
) -> None:
    select = await _entity(hass, TerraMowHighGrassEdgeTrimSelect, mower)
    mower.reply_code = None

    with pytest.raises(HomeAssistantError) as err:
        await select.async_select_option("enhanced")
    assert err.value.translation_key == "map_edit_no_reply"
    assert mower.map_editor._replies == {}


async def test_code_203_with_the_setting_applied_succeeds(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)
    mower.reply_code = 203

    await switch.async_turn_on()
    assert switch.is_on is True


async def test_code_203_without_the_setting_applied_fails(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity, short_timeouts
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)
    mower.reply_code = 203
    mower.apply_edit = False  # a fresh snapshot still shows the old value

    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()
    assert err.value.translation_key == "map_edit_not_applied"
    assert err.value.translation_placeholders == {"code": "203"}


async def test_success_without_fresh_snapshot_is_not_confirmed(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity, short_timeouts
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)
    mower.send_snapshot = False

    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()
    assert err.value.translation_key == "map_edit_not_confirmed"
    assert switch.is_on is False


async def test_failed_publish_raises(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)
    mower.mqtt_client.publish.side_effect = None
    mower.mqtt_client.publish.return_value = SimpleNamespace(rc=4)

    with pytest.raises(HomeAssistantError) as err:
        await switch.async_turn_on()
    assert err.value.translation_key == "not_connected"


async def test_second_edit_while_one_is_pending_is_rejected(
    hass: HomeAssistant, mower: TerraMowLawnMowerEntity, short_timeouts
) -> None:
    switch = await _entity(hass, TerraMowThoroughCornerCuttingSwitch, mower)
    select = await _entity(hass, TerraMowHighGrassEdgeTrimSelect, mower)
    mower.reply_code = None
    first = hass.async_create_task(switch.async_turn_on())
    await asyncio.sleep(0)

    with pytest.raises(ServiceValidationError) as err:
        await select.async_select_option("enhanced")
    assert err.value.translation_key == "map_edit_busy"
    with pytest.raises(HomeAssistantError):
        await first


async def test_entity_without_mower(hass: HomeAssistant) -> None:
    basic_data = TerraMowBasicData("192.0.2.53", "")
    basic_data.firmware_version = FIRMWARE
    switch = TerraMowThoroughCornerCuttingSwitch(basic_data, hass)
    switch.entity_id = "switch.x"
    switch.async_write_ha_state = callback(MagicMock())
    await switch.async_added_to_hass()
    assert not switch.available
    assert switch.is_on is None
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_on()
    with pytest.raises(HomeAssistantError):
        switch._editor()
