"""验证设备报告驱动的修复提示、计数确认与运行实例隔离。

依赖项目 pytest/HA fixtures；运行 scripts/test -q tests/test_issues.py。
使用真实 issue registry，隔离平台启动和 MQTT 发布；不验证设备实际上报时机。
N passed 且退出码 0 表示收集用例全部通过；断言失败用 -x -vv 定位用例及实际 registry。
"""

import asyncio
import json
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.terramow import async_unload_entry
from custom_components.terramow.button import TerraMowResetBladeButton
from custom_components.terramow.const import (
    BASE_STATION_MAINTENANCE_CYCLE_MINUTES,
    BLADE_MAINTENANCE_CYCLE_MINUTES,
    CURRENT_HA_VERSION,
    DOMAIN,
    MIN_REQUIRED_OVERALL_VERSION,
    CompatibilityStatus,
)
from custom_components.terramow.lawn_mower import MqttMessage
from custom_components.terramow.sensor import VersionCompatibilitySensor

STATES = (
    CompatibilityStatus.COMPATIBLE,
    CompatibilityStatus.UPGRADE_REQUIRED,
    CompatibilityStatus.DOWNGRADE_RECOMMENDED,
    CompatibilityStatus.INCOMPATIBLE,
)
EXPECTED = {
    STATES[1]: (ir.IssueSeverity.ERROR, "firmware_upgrade_required"),
    STATES[2]: (ir.IssueSeverity.WARNING, "firmware_integration_update_recommended"),
    STATES[3]: (ir.IssueSeverity.ERROR, "firmware_incompatible"),
}
COUNTERS = [
    (
        "on_blade_time",
        "_blade_time",
        "blade_maintenance",
        BLADE_MAINTENANCE_CYCLE_MINUTES,
        126,
    ),
    (
        "on_base_station_time",
        "_base_station_time",
        "base_station_maintenance",
        BASE_STATION_MAINTENANCE_CYCLE_MINUTES,
        125,
    ),
]


def report(*, overall=MIN_REQUIRED_OVERALL_VERSION, ha=CURRENT_HA_VERSION):
    """生成真实检查器的合法输入，阈值直接来自生产常量。"""
    return json.dumps({"overall": overall, "module": {"home_assistant": ha}})


def issue(hass, entry, kind="firmware_compatibility"):
    """按条目读取真实 registry，不能仅验证 API 被调用。"""
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}")


@pytest.mark.parametrize("before,after", list(product(STATES, repeat=2)))
async def test_all_compatibility_transitions(hass, registered_mower, before, after):
    """四种状态任意转换及重复报告，最多保留同一条提示且同步文案。"""
    entry, mower = await registered_mower()
    with patch.object(
        mower.basic_data,
        "check_version_compatibility",
        side_effect=[before, after, after],
    ):
        for state in (before, after, after):
            await mower.on_compatibility_info(report())
            current = issue(hass, entry)
            if state == STATES[0]:
                assert current is None
                assert len(ir.async_get(hass).issues) == 0
            else:
                assert current.severity == EXPECTED[state][0]
                assert current.translation_key == EXPECTED[state][1]
                assert current.translation_placeholders == {"device_name": entry.title}
                assert not current.is_fixable
                assert not current.is_persistent
                assert len(ir.async_get(hass).issues) == 1


@pytest.mark.parametrize(
    "payload,state",
    [
        (report(overall=MIN_REQUIRED_OVERALL_VERSION - 1), STATES[1]),
        (report(ha=CURRENT_HA_VERSION - 1), STATES[1]),
        (report(ha=CURRENT_HA_VERSION + 1), STATES[2]),
        (report(), STATES[0]),
    ],
)
async def test_real_compatibility_check(hass, registered_mower, payload, state):
    """复用真实兼容判断，分别覆盖 overall、HA 高低与正常值。"""
    entry, mower = await registered_mower()
    await mower.on_compatibility_info(payload)
    assert mower.basic_data.compatibility_status == state
    assert (issue(hass, entry) is None) == (state == STATES[0])
    if state != STATES[0]:
        assert issue(hass, entry).severity == EXPECTED[state][0]
        assert issue(hass, entry).translation_key == EXPECTED[state][1]


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "null",
        json.dumps({"overall": MIN_REQUIRED_OVERALL_VERSION, "module": None}),
    ],
)
@pytest.mark.parametrize("cached", [False, True])
async def test_invalid_structure_preserves_safe_diagnostics(
    hass, registered_mower, payload, cached
):
    """可解析异常仍产生 incompatible ERROR，但不能破坏诊断传感器缓存结构。"""
    entry, mower = await registered_mower()
    if cached:
        await mower.on_compatibility_info(report())
    previous = mower.basic_data.firmware_version
    await mower.on_compatibility_info(payload)
    assert mower.basic_data.compatibility_status == STATES[3]
    assert mower.basic_data.firmware_version is previous
    assert issue(hass, entry).translation_key == "firmware_incompatible"
    assert issue(hass, entry).severity == ir.IssueSeverity.ERROR
    assert VersionCompatibilitySensor(mower.basic_data, hass).extra_state_attributes


async def test_bad_json_keeps_compatibility_issue(hass, registered_mower):
    """不可解析报告没有新状态，保留既有提示及缓存。"""
    entry, mower = await registered_mower()
    await mower.on_compatibility_info(report(overall=0))
    previous = mower.basic_data.firmware_version
    await mower.on_compatibility_info("broken")
    assert mower.basic_data.firmware_version is previous
    assert mower.basic_data.compatibility_status == STATES[1]
    assert issue(hass, entry).severity == ir.IssueSeverity.ERROR


@pytest.mark.parametrize("handler,attribute,kind,cycle,dp", COUNTERS)
async def test_maintenance_boundaries_and_low_report(
    hass, registered_mower, handler, attribute, kind, cycle, dp
):
    """未创建维护传感器时，边界和重复值仍同步提示，任意合法低值均清除。"""
    entry, mower = await registered_mower()
    for used in (cycle - 1, cycle, cycle + 1, cycle + 1, cycle - 1, cycle, 0):
        await getattr(mower, handler)(json.dumps({"int_value": used}))
        assert getattr(mower, attribute) == {"int_value": used}
        current = issue(hass, entry, kind)
        if used < cycle:
            assert current is None
        else:
            assert current.severity == ir.IssueSeverity.WARNING
            assert current.translation_key == f"{kind}_due"
            assert current.translation_placeholders == {
                "device_name": entry.title,
                "used_minutes": str(used),
                "cycle_minutes": str(cycle),
            }
        assert len(ir.async_get(hass).issues) == (1 if used >= cycle else 0)


@pytest.mark.parametrize("handler,attribute,kind,cycle,dp", COUNTERS)
@pytest.mark.parametrize(
    "payload",
    [
        "broken",
        "[]",
        "null",
        "{}",
        '{"int_value":"0"}',
        '{"int_value":false}',
        '{"int_value":true}',
        '{"int_value":null}',
        '{"int_value":0.0}',
        '{"int_value":-1}',
    ],
)
async def test_bad_counters_keep_cache_issue_and_waiter(
    hass, registered_mower, handler, attribute, kind, cycle, dp, payload
):
    """无效值不是零：不覆盖缓存、不解除到期提示，也不能确认重置。"""
    entry, mower = await registered_mower()
    await getattr(mower, handler)(json.dumps({"int_value": cycle}))
    previous = getattr(mower, attribute)
    waiter = hass.loop.create_future()
    mower._counter_reset_waiters[dp] = waiter
    try:
        await getattr(mower, handler)(payload)
        assert getattr(mower, attribute) is previous
        assert issue(hass, entry, kind) is not None
        assert not waiter.done()
        await getattr(mower, handler)('{"int_value":0}')
        assert waiter.done()
        assert issue(hass, entry, kind) is None
    finally:
        if not waiter.done():
            waiter.cancel()
        mower._counter_reset_waiters.pop(dp)


async def test_button_waits_for_zero_before_clearing(hass, registered_mower):
    """实际按钮发送命令后提示保留；真实零报告到达才确认并清除刀盘提示。"""
    entry, mower = await registered_mower()
    await mower.on_blade_time(
        json.dumps({"int_value": BLADE_MAINTENANCE_CYCLE_MINUTES})
    )
    await mower.on_base_station_time(
        json.dumps({"int_value": BASE_STATION_MAINTENANCE_CYCLE_MINUTES})
    )
    await mower.on_compatibility_info(report(overall=0))
    mower.mqtt_client = MagicMock()
    mower.mqtt_client.is_connected.return_value = True
    sent = asyncio.Event()

    def publish(*args):
        sent.set()
        return SimpleNamespace(rc=0)

    mower.mqtt_client.publish.side_effect = publish
    task = hass.async_create_task(
        TerraMowResetBladeButton(mower.basic_data, hass).async_press()
    )
    try:
        await sent.wait()
        assert not task.done()
        assert issue(hass, entry, "blade_maintenance") is not None
        await mower.on_blade_time('{"int_value":0}')
        await task
        assert issue(hass, entry, "blade_maintenance") is None
        assert issue(hass, entry, "base_station_maintenance") is not None
        assert issue(hass, entry) is not None
    finally:
        if not task.done():
            task.cancel()


@pytest.mark.parametrize("unload_ok", [True, False])
async def test_unload_cleanup_is_entry_scoped(hass, registered_mower, unload_ok):
    """仅成功卸载清理本条目的三类提示，失败及其他条目均保留。"""
    entries = [await registered_mower(host) for host in ("192.0.2.1", "192.0.2.2")]
    for _entry, mower in entries:
        await mower.on_compatibility_info(report(overall=0))
        await mower.on_blade_time(
            json.dumps({"int_value": BLADE_MAINTENANCE_CYCLE_MINUTES})
        )
        await mower.on_base_station_time(
            json.dumps({"int_value": BASE_STATION_MAINTENANCE_CYCLE_MINUTES})
        )
    entry, mower = entries[0]
    with patch.object(
        hass.config_entries,
        "async_unload_platforms",
        new=AsyncMock(return_value=unload_ok),
    ):
        assert await async_unload_entry(hass, entry) is unload_ok
    assert (entry.entry_id not in hass.data[DOMAIN]) is unload_ok
    assert len(ir.async_get(hass).issues) == (3 if unload_ok else 6)
    for kind in (
        "firmware_compatibility",
        "blade_maintenance",
        "base_station_maintenance",
    ):
        assert (issue(hass, entry, kind) is None) is unload_ok
        assert issue(hass, entries[1][0], kind) is not None
    other_entry, other = entries[1]
    await other.on_compatibility_info(report())
    await other.on_blade_time('{"int_value":0}')
    assert issue(hass, other_entry) is None
    assert issue(hass, other_entry, "blade_maintenance") is None
    assert issue(hass, other_entry, "base_station_maintenance") is not None


@pytest.mark.parametrize("reload", [False, True])
async def test_queued_old_callbacks_do_not_recreate_issues(
    hass, registered_mower, reload
):
    """MQTT 已排队的旧对象回调在成功卸载或同 ID 重载后均无 registry 副作用。"""
    entry, old = await registered_mower()
    for dp, payload in [
        (127, report(overall=0)),
        (126, json.dumps({"int_value": BLADE_MAINTENANCE_CYCLE_MINUTES})),
        (125, json.dumps({"int_value": BASE_STATION_MAINTENANCE_CYCLE_MINUTES})),
    ]:
        old.on_mqtt_message(
            None, None, MqttMessage(f"data_point/{dp}/robot", payload.encode(), False)
        )
    with patch.object(
        hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=True)
    ):
        assert await async_unload_entry(hass, entry)
    if reload:
        _, new = await registered_mower(entry=entry)
    await hass.async_block_till_done()
    assert len(ir.async_get(hass).issues) == 0
    if reload:
        await new.on_compatibility_info(report(overall=0))
        assert issue(hass, entry) is not None


async def test_registry_failure_is_not_swallowed(hass, registered_mower):
    """registry 意外异常应向调用方暴露，不能误记为解析错误或成功。"""
    _, mower = await registered_mower()
    with (
        patch.object(
            ir, "async_create_issue", side_effect=RuntimeError("registry failed")
        ),
        pytest.raises(RuntimeError, match="registry failed"),
    ):
        await mower.on_compatibility_info(report(overall=0))
