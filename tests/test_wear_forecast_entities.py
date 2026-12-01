"""维护预测接入测试：真实 DP 处理、实体通知、稳定身份及清理，不连接设备。

运行 scripts/test tests/test_wear_forecast_entities.py -v；依赖项目 HA 测试插件。
冻结时间并替换连接边界，断言实体状态和 Store 往返；不验证长期预测准确度。
退出码 0 和 passed 数量仅表示本次执行范围；失败用 -vv --tb=long 定位。
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_HOST, CONF_PASSWORD, EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import EVENT_HOMEASSISTANT_FINAL_WRITE
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.terramow import TerraMowBasicData, async_remove_entry
from custom_components.terramow.const import CONF_IDENTITY_KEY, DOMAIN
from custom_components.terramow.lawn_mower import TerraMowLawnMowerEntity
from custom_components.terramow.sensor import (
    BaseStationWearForecastSensor,
    BladeWearForecastSensor,
)
from custom_components.terramow.sensor import (
    async_setup_entry as setup_sensors,
)
from custom_components.terramow.wear_forecast import WearForecastHistory, wear_store

START = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.fixture
async def mower(hass, freezer):
    """只替换 MQTT 边界；处理器、预测状态、dispatcher 与 Store 保持真实。"""
    freezer.move_to(START)
    entity = TerraMowLawnMowerEntity(
        TerraMowBasicData("192.0.2.116", "", identity_key="wear-mower"), hass
    )
    entity.schedule_update_ha_state = MagicMock()
    entity.mqtt_connected = True
    entity.register_all_callbacks()
    yield entity
    await entity.async_will_remove_from_hass()


@pytest.mark.parametrize(
    "sensor_type,handler,key,cycle",
    [
        (BladeWearForecastSensor, "on_blade_time", "blade_service_forecast", 14400),
        (
            BaseStationWearForecastSensor,
            "on_base_station_time",
            "base_station_service_forecast",
            43200,
        ),
    ],
)
async def test_sensor_contract_updates_after_parsing_and_unsubscribes(
    hass, mower, freezer, sensor_type, handler, key, cycle
):
    """实体读取已解析的新值、即时写 HA 状态；移除后不接收旧通知。"""
    sensor = sensor_type(mower.basic_data, hass)
    sensor.entity_id = f"sensor.{key}"
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    await component.async_add_entities([sensor])
    assert sensor.unique_id == f"lawn_mower.terramow@wear-mower.{key}"
    assert sensor.device_info["identifiers"] == {("TerraMowLawnMower", "wear-mower")}
    assert sensor.device_class is SensorDeviceClass.TIMESTAMP
    assert sensor.entity_category is EntityCategory.DIAGNOSTIC
    assert sensor.translation_key == key
    assert not sensor.should_poll and sensor.available
    sensor.async_write_ha_state()
    assert hass.states.get(sensor.entity_id).state == "unknown"
    await getattr(mower, handler)(json.dumps({"int_value": 600}))
    await hass.async_block_till_done()
    freezer.move_to(START + timedelta(days=4))
    await getattr(mower, handler)(json.dumps({"int_value": 1800}))
    await hass.async_block_till_done()
    state = hass.states.get(sensor.entity_id)
    expected = (
        "2026-12-17T00:00:00+00:00" if cycle == 14400 else "2027-03-23T00:00:00+00:00"
    )
    assert state.state == expected
    assert state.attributes["used_minutes"] == 1800
    assert state.attributes["recommended_cycle"] == cycle
    assert state.attributes["observed_since"] == START.isoformat()
    assert state.attributes["observed_from_minutes"] == 600
    await sensor.async_remove(force_remove=True)
    with patch.object(sensor, "async_write_ha_state") as stale:
        await getattr(mower, handler)(json.dumps({"int_value": 0}))
        await hass.async_block_till_done()
    stale.assert_not_called()


async def test_platform_registers_both_forecasts(hass, mower):
    """通过真实平台装载入口注册两个新实体，同时保留原剩余时间实体。"""
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: mower.host, CONF_PASSWORD: ""}
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = mower.basic_data
    add = MagicMock()
    await setup_sensors(hass, entry, add)
    entities = add.call_args.args[0]
    assert (
        len(
            [
                e
                for e in entities
                if isinstance(
                    e, (BladeWearForecastSensor, BaseStationWearForecastSensor)
                )
            ]
        )
        == 2
    )
    assert (
        len(
            [
                e
                for e in entities
                if e.translation_key
                in ("remaining_blade_time", "remaining_base_station_time")
            ]
        )
        == 2
    )


@pytest.mark.parametrize(
    "handler,key",
    [("on_blade_time", "blade"), ("on_base_station_time", "base_station")],
)
async def test_bad_reports_invalidate_prediction_without_device_writes(
    hass, mower, freezer, handler, key
):
    """坏 JSON 与非对象输入只让预测未知，不清历史、不发任何设备命令。"""
    await getattr(mower, handler)('{"int_value":600}')
    freezer.move_to(START + timedelta(days=2))
    await getattr(mower, handler)('{"int_value":1200}')
    assert mower.wear_history.forecast(key, 14400) is not None
    with patch.object(mower, "publish_data_point") as publish:
        for payload in ("broken", "[]", '{"int_value":true}', "{}"):
            await getattr(mower, handler)(payload)
            assert mower.wear_history.forecast(key, 14400) is None
            assert mower.wear_history.window(key)["observed_from_minutes"] == 600
    publish.assert_not_called()


async def _connection_state(hass, sensor, expected, target, *args):
    """等待目标状态事件；HA 的 block_till_done 不保证清空多层 call_soon 队列。"""
    changed = asyncio.Event()

    @callback
    def on_state(event):
        state = event.data["new_state"]
        if state is not None and state.state == expected:
            changed.set()

    remove = async_track_state_change_event(hass, [sensor.entity_id], on_state)
    try:
        await hass.async_add_executor_job(target, *args)
        await asyncio.wait_for(changed.wait(), timeout=1)
    finally:
        remove()


async def test_connection_transition_and_worker_thread_ordering(hass, mower, freezer):
    """断线撤销当前值，重连未知；线程通知先于其后 DP 处理，不能清掉首报。"""
    sensor = BladeWearForecastSensor(mower.basic_data, hass)
    sensor.entity_id = "sensor.reconnect_forecast"
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    await component.async_add_entities([sensor])
    await mower.on_blade_time('{"int_value":600}')
    freezer.move_to(START + timedelta(days=2))
    await mower.on_blade_time('{"int_value":1200}')
    await hass.async_block_till_done()
    assert hass.states.get(sensor.entity_id).state != "unknown"
    await _connection_state(
        hass, sensor, "unavailable", mower.on_mqtt_disconnect, None, None, 0
    )
    assert hass.states.get(sensor.entity_id).state == "unavailable"
    with (
        patch.object(mower, "_request_compatibility_info"),
        patch.object(mower.schedule, "request_refresh"),
    ):
        await _connection_state(
            hass, sensor, "unknown", mower.on_mqtt_connect, None, None, None, 0
        )
    assert hass.states.get(sensor.entity_id).state == "unknown"
    await mower.on_blade_time('{"int_value":1200}')
    await hass.async_block_till_done()
    assert mower.wear_history.forecast("blade", 14400) is not None
    await sensor.async_remove(force_remove=True)


async def test_entity_can_be_created_before_mower(hass):
    """平台并行建立时不访问不存在的割草机；之后有状态通知即可正常刷新。"""
    basic = TerraMowBasicData("192.0.2.119", "")
    sensor = BladeWearForecastSensor(basic, hass)
    assert sensor.native_value is None and not sensor.available
    assert sensor.extra_state_attributes == {}


@pytest.mark.parametrize(
    "stamp",
    [START.isoformat(), "2026-02-30T00:00:00+00:00", "2026-11-01T00:00:00+25:00"],
)
async def test_startup_restores_before_starting_mqtt(hass, stamp):
    """启动前恢复合法历史；坏刀片日期不能阻断基站恢复、实体添加和 MQTT 启动。"""
    from custom_components.terramow.lawn_mower import async_setup_entry

    await wear_store(hass, "startup").async_save(
        {
            "counters": {
                "blade": {
                    "observed_since": stamp,
                    "observed_from_minutes": 600,
                    "last_minutes": 1200,
                },
                "base_station": {
                    "observed_since": START.isoformat(),
                    "observed_from_minutes": 600,
                    "last_minutes": 1200,
                },
            }
        }
    )
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.0.2.120"})
    basic = TerraMowBasicData("192.0.2.120", "", identity_key="startup")
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = basic
    observed = []

    def start(entity):
        observed.append(
            (
                entity.wear_history.window("blade"),
                entity.wear_history.window("base_station"),
            )
        )

    add = MagicMock()
    with patch.object(TerraMowLawnMowerEntity, "start_mqtt_client", start):
        await async_setup_entry(hass, entry, add)
    add.assert_called_once_with([basic.lawn_mower])
    expected = {"observed_since": START.isoformat(), "observed_from_minutes": 600}
    assert observed == [(expected if stamp == START.isoformat() else {}, expected)]
    await basic.lawn_mower.async_will_remove_from_hass()


async def test_address_reconfigure_preserves_store_and_entity_identity(hass, mower):
    """真实地址重配置流程保持稳定身份，新接入对象沿用原历史和两个实体 ID。"""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=mower.host,
        data={
            CONF_HOST: mower.host,
            CONF_PASSWORD: "",
            CONF_IDENTITY_KEY: "wear-mower",
        },
    )
    entry.add_to_hass(hass)
    await mower.on_blade_time('{"int_value":600}')
    await mower.wear_history.async_close()
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    with (
        patch(
            "custom_components.terramow.config_flow.validate_input",
            new=AsyncMock(return_value={"title": "TerraMow"}),
        ),
        patch.object(hass.config_entries, "async_reload", new=AsyncMock()),
    ):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.0.2.121", CONF_PASSWORD: ""}
        )
    basic = TerraMowBasicData(
        entry.data[CONF_HOST], "", identity_key=entry.data[CONF_IDENTITY_KEY]
    )
    fresh = TerraMowLawnMowerEntity(basic, hass)
    await fresh.wear_history.async_restore()
    assert fresh.host != mower.host
    assert fresh.wear_history.window("blade") == mower.wear_history.window("blade")
    for cls in (BladeWearForecastSensor, BaseStationWearForecastSensor):
        assert cls(basic, hass).unique_id == cls(mower.basic_data, hass).unique_id
    await fresh.async_will_remove_from_hass()


async def test_entry_removal_cleans_only_this_device(hass, mower):
    """删除配置项只清理所属设备 Store，不破坏其他设备。"""
    await mower.on_blade_time('{"int_value":600}')
    await mower.wear_history.async_close()
    await wear_store(hass, "other").async_save({"counters": {}})
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: mower.host, CONF_IDENTITY_KEY: "wear-mower"}
    )
    await async_remove_entry(hass, entry)
    assert await wear_store(hass, "wear-mower").async_load() is None
    assert await wear_store(hass, "other").async_load() == {"counters": {}}


async def test_unload_closes_history_and_ignores_queued_samples(hass, mower):
    """卸载提交未到防抖期限的窗口，旧回调不能修改已关闭历史或再次保存。"""
    await mower.on_blade_time('{"int_value":600}')
    await mower.async_will_remove_from_hass()
    await mower.on_blade_time('{"int_value":0}')
    restored = WearForecastHistory(hass, "wear-mower")
    await restored.async_restore()
    assert restored.window("blade")["observed_from_minutes"] == 600
    await restored.async_close()


async def test_cleanup_runs_when_forecast_close_fails(mower):
    """即使异常退出预测关闭步骤，MQTT 任务和日程清理仍必须执行。"""
    cancelled = asyncio.Event()

    async def connection():
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    task = asyncio.create_task(connection())
    await asyncio.sleep(0)
    mower._mqtt_task = task
    with (
        patch.object(
            mower.wear_history, "async_close", side_effect=RuntimeError("close failed")
        ),
        patch.object(
            mower.schedule.history, "async_flush", new_callable=AsyncMock
        ) as flush,
    ):
        with pytest.raises(RuntimeError, match="close failed"):
            await mower.async_will_remove_from_hass()
    assert cancelled.is_set()
    flush.assert_awaited_once()


async def test_normal_shutdown_flushes_pending_observation(hass):
    """正常 HA final-write 必须提交尚未到防抖期限的数据。"""
    history = WearForecastHistory(hass, "shutdown")
    history.note_sample("blade", {"int_value": 600})
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    restored = WearForecastHistory(hass, "shutdown")
    await restored.async_restore()
    assert restored.window("blade")["observed_from_minutes"] == 600
    await restored.async_close()
    await history.async_close()
