"""刀片与基站维护日期预测的接入、连接时序及存储生命周期回归。

测试目的与覆盖范围：
    验证 DP125（基站计数）、DP126（刀片计数）接入共享观察历史后，两个
    timestamp 实体能够及时输出日期、当前计数和观察窗口，并正确处理以下情况：
    - 平台注册、稳定设备身份、实体早于割草机对象创建，以及移除后的订阅清理。
    - 合法计数、坏 JSON 和非对象输入；无效报告撤销当前预测但不清空观察历史，
      也不发送维护重置命令。
    - 断线不可用、重连等待首报，以及连接后立即排队的双计数器首报。
    - MQTT 启动前恢复历史、单项坏日期隔离、地址重配置后沿用历史及实体身份。
    - 删除配置项时只清理所属设备，卸载时拒绝迟到采样，正常关闭时提交待保存
      数据，以及预测关闭异常时继续清理连接任务和日程历史。

连接首报回归的关键约束：
    恢复充分历史后，连续提交连接通知和 DP125/DP126 各一份有效首报，提交期间
    不等待连接状态通知、不清空任务队列。参数化覆盖两种报告顺序、首次连接与
    立即重连，以及事件循环、工作线程和 MQTT 主循环三种入口，共 12 个组合。
    主循环用预置消息立即出队的迭代器，保证结果不依赖消息库恰好让出执行权。
    提交完毕后等待全部清理与采样通知，再断言两个实体的最终日期、当前计数和
    历史起点，防止短暂出现日期后又被延迟清理覆盖，却被误判为通过。

测试方式与验证边界：
    使用 HA 测试插件提供的 hass、freezer、MockConfigEntry 和临时存储；冻结
    时间并替换连接、网络校验等边界，保留真实 DP 处理、历史计算、dispatcher、
    实体状态机及 Store 读写。首报测试不替换 HA 调度器或计数处理协程。
    本文件验证接入行为与异步顺序；预测算法边界见 test_wear_forecast.py，
    MQTT 握手及连接资源释放见 test_mqtt_connection.py，不以本文件结果推断
    网络协议兼容性或长期预测准确度。

依赖与运行方式（从仓库根目录执行）：
    按 .github/workflows/tests.yml 配置 HA、Python 和测试插件版本，分别验证
    HA 2025.3.4 / Python 3.13 与 HA 2026.7.2 / Python 3.14。
    已准备项目开发环境时运行：
        scripts/test tests/test_wear_forecast_entities.py -v
    已激活对应版本测试环境时，也可直接运行：
        python -m pytest tests/test_wear_forecast_entities.py -v
    只运行连接首报回归：
        python -m pytest tests/test_wear_forecast_entities.py -k immediately_queued -v

结果解释与失败定位：
    PASSED 表示对应参数组合的断言通过；退出码 0 表示本次所选范围全部通过，
    passed 数量按实际收集和筛选结果统计，不能等同于全仓库或两版本均已通过。
    断言失败时追加 -vv --tb=long，结合参数标识和 traceback 定位具体场景；
    首报问题先检查最终实体是否为 unknown、当前计数是否被清理以及通知顺序。
    若在导入、语法检查或 fixture 初始化阶段失败，先按报错文件与行号检查源码
    和依赖版本；用例尚未执行，不能把此类错误当作行为缺陷复现或回归通过。
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_HOST, CONF_PASSWORD, EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import EVENT_HOMEASSISTANT_FINAL_WRITE
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.terramow import TerraMowBasicData, async_remove_entry
from custom_components.terramow.const import CONF_IDENTITY_KEY, DOMAIN
from custom_components.terramow.lawn_mower import (
    MqttClient,
    MqttMessage,
    TerraMowLawnMowerEntity,
)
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
    """断线撤销当前值，等待重连通知后保持未知，直至收到有效报告。"""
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


@pytest.mark.parametrize("delivery", ["event_loop", "worker_thread", "mqtt_loop"])
@pytest.mark.parametrize("reconnect", [False, True], ids=["startup", "reconnect"])
@pytest.mark.parametrize("dp_order", [(125, 126), (126, 125)])
async def test_connection_preserves_immediately_queued_first_counter_reports(
    hass, mower, freezer, delivery, reconnect, dp_order
):
    """恢复充分历史；连接后不等待通知，各发一次首报，延迟清理不能覆盖新值。"""
    await wear_store(hass, "wear-mower").async_save(
        {
            "counters": {
                key: {
                    "observed_since": START.isoformat(),
                    "observed_from_minutes": 600,
                    "last_minutes": 1200,
                }
                for key in ("blade", "base_station")
            }
        }
    )
    await mower.wear_history.async_restore()
    freezer.move_to(START + timedelta(days=4))
    mower.mqtt_connected = reconnect
    if reconnect:
        # 旧连接已有可用读数；本次连接必须先撤销它们，再接受 1800 分钟首报。
        await mower.on_blade_time('{"int_value":1200}')
        await mower.on_base_station_time('{"int_value":1200}')
    sensors = [
        BladeWearForecastSensor(mower.basic_data, hass),
        BaseStationWearForecastSensor(mower.basic_data, hass),
    ]
    for sensor in sensors:
        sensor.entity_id = f"sensor.queued_{sensor._counter_key}_forecast"
    component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    await component.async_add_entities(sensors)
    await hass.async_block_till_done()

    processed = asyncio.Event()
    snapshots = []

    @callback
    def on_forecast():
        """等全部清理和采样通知完成，避免短暂出现日期就提前判定通过。"""
        snapshots.append(
            tuple(
                mower.wear_history.used_minutes(key)
                for key in ("blade", "base_station")
            )
        )
        if len(snapshots) == 3 + int(reconnect):
            processed.set()

    remove = async_dispatcher_connect(hass, mower.wear_forecast_signal, on_forecast)
    messages = [
        MqttMessage(f"data_point/{dp}/robot", b'{"int_value":1800}', True)
        for dp in dp_order
    ]

    def deliver():
        """同一调用序列连续提交连接和首报，中间不等待连接状态或清空任务。"""
        if reconnect:
            mower.on_mqtt_disconnect(None, None, 0)
        mower.on_mqtt_connect(None, None, None, 0)
        for message in messages:
            mower.on_mqtt_message(None, None, message)

    async def queued_messages():
        """预置首报立即出队，刻意不依赖消息迭代器让出事件循环来保证顺序。"""
        for message in messages:
            yield message
        await asyncio.Future()

    connection = SimpleNamespace(
        async_open=AsyncMock(return_value=SimpleNamespace(messages=queued_messages())),
        async_subscribe=AsyncMock(),
        async_close=AsyncMock(),
    )
    try:
        with (
            patch.object(mower, "_request_compatibility_info"),
            patch.object(mower.schedule, "request_refresh"),
            patch(
                "custom_components.terramow.lawn_mower.MqttConnection",
                return_value=connection,
            ),
        ):
            if delivery == "mqtt_loop":
                if reconnect:
                    mower.on_mqtt_disconnect(None, None, 0)
                mower.mqtt_client = MqttClient(hass)
                mower._mqtt_task = hass.async_create_background_task(
                    mower.mqtt_loop(), "queued_counter_reports"
                )
            elif delivery == "worker_thread":
                await hass.async_add_executor_job(deliver)
            else:
                deliver()
            # 提交完成后才等待；预测通知包含连接清理和两个实际 DP 处理结果。
            await asyncio.wait_for(processed.wait(), timeout=1)
            await hass.async_block_till_done()

        for sensor, expected in zip(
            sensors,
            ("2026-12-17T00:00:00+00:00", "2027-03-23T00:00:00+00:00"),
            strict=True,
        ):
            state = hass.states.get(sensor.entity_id)
            assert state.state == expected
            assert state.attributes["used_minutes"] == 1800
            assert state.attributes["observed_since"] == START.isoformat()
            assert state.attributes["observed_from_minutes"] == 600
        assert snapshots[0] == (None, None)
        assert snapshots[-1] == (1800, 1800)
    finally:
        remove()
        for sensor in sensors:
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
