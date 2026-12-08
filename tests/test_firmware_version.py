"""验证 dp_102 经真实 MQTT 分发更新设备版本，且仅消费 version。

运行 scripts/test -q tests/test_firmware_version.py；依赖 HA pytest fixtures。
真实 device registry，平台启动和网络被隔离；不能验证设备固件的发布或上报行为。
N passed/退出码 0 表示本文件用例通过；用 -x -vv 定位失败断言和设备 ID。
"""

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_HOST
from homeassistant.helpers import device_registry as dr

from custom_components.terramow import async_unload_entry
from custom_components.terramow.lawn_mower import MqttMessage


async def deliver(hass, mower, payload):
    """使用生产 MQTT 分发入口，等待 add_job 排队回调完成。"""
    mower.on_mqtt_message(
        None, None, MqttMessage("data_point/102/robot", payload.encode(), True)
    )
    await hass.async_block_till_done()


def device(hass, mower):
    """按既有 stable_id 读取设备，禁止另建基于版本或地址的身份。"""
    return dr.async_get(hass).async_get_device(
        {("TerraMowLawnMower", mower.basic_data.stable_id)}
    )


async def test_mqtt_version_before_entity_registration(hass, registered_mower):
    """早于实体注册的首次版本创建关联设备；后续实体注册与重复报告复用 ID。"""
    entry, mower = await registered_mower()
    assert device(hass, mower) is None
    await deliver(hass, mower, '{"version":" 1.2.3 "}')
    first = device(hass, mower)
    assert first is not None
    assert first.sw_version == "1.2.3"
    assert entry.entry_id in first.config_entries
    registered = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **mower.device_info
    )
    assert registered.id == first.id
    for version in ("1.2.4", "1.2.4", "1.0-beta+vendor"):
        await deliver(hass, mower, json.dumps({"version": version}))
        assert device(hass, mower).id == first.id
        assert device(hass, mower).sw_version == version
        assert mower.device_info["sw_version"] == version
    assert len(dr.async_get(hass).devices) == 1


async def test_existing_device_attributes_are_preserved(hass, registered_mower):
    """已有设备只更新软件版本，保留名称、型号、厂商、区域和稳定身份。"""
    entry, mower = await registered_mower()
    registry = dr.async_get(hass)
    original = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=mower.device_info["identifiers"],
        name="Original",
        manufacturer="TerraMow",
        model="Model X",
        sw_version="old",
    )
    await deliver(hass, mower, '{"version":"new"}')
    updated = device(hass, mower)
    assert updated.id == original.id
    assert updated.name == "Original"
    assert updated.manufacturer == "TerraMow"
    assert updated.model == "Model X"
    assert updated.sw_version == "new"
    assert updated.identifiers == original.identifiers


@pytest.mark.parametrize(
    "payload",
    [
        "broken",
        "[]",
        "null",
        "{}",
        '{"version":null}',
        '{"version":123}',
        '{"version":true}',
        '{"version":""}',
        '{"version":"   "}',
    ],
)
async def test_bad_version_keeps_previous_value(hass, registered_mower, payload):
    """非法输入既不建伪版本，也不覆盖本轮缓存或 registry 已知版本。"""
    _, mower = await registered_mower()
    await deliver(hass, mower, payload)
    assert device(hass, mower) is None
    assert "sw_version" not in mower.device_info
    await deliver(hass, mower, '{"version":"1.2.3"}')
    await deliver(hass, mower, payload)
    assert device(hass, mower).sw_version == "1.2.3"
    assert mower.device_info["sw_version"] == "1.2.3"


async def test_only_version_is_retained_or_logged(hass, registered_mower, caplog):
    """有效或损坏的报告含敏感哨兵时，仅 version 可见，完整报文不进入日志和状态。"""
    caplog.set_level(logging.DEBUG, logger="custom_components.terramow")
    _, mower = await registered_mower()
    sentinel = "DP102_PRIVATE_SENTINEL"
    await deliver(
        hass, mower, json.dumps({"version": "1.2.3", "private": {"value": sentinel}})
    )
    await deliver(hass, mower, '{"private":"' + sentinel + '"')
    assert device(hass, mower).sw_version == "1.2.3"
    assert mower.basic_data.firmware_version is None
    assert sentinel not in caplog.text
    assert sentinel not in repr(vars(mower))
    assert sentinel not in repr(device(hass, mower))
    assert sentinel not in repr(mower.extra_state_attributes)


@pytest.mark.parametrize("firmware_first", [True, False])
async def test_release_version_and_compatibility_cache_are_independent(
    hass, registered_mower, firmware_first
):
    """dp_102 与 dp_127 任意顺序上报，设备发布版本与兼容字典互不覆盖。"""
    _, mower = await registered_mower()
    compatibility = {"overall": 100, "module": {"home_assistant": 3}}
    if firmware_first:
        await deliver(hass, mower, '{"version":"1.2.3"}')
    await mower.on_compatibility_info(json.dumps(compatibility))
    if not firmware_first:
        await deliver(hass, mower, '{"version":"1.2.3"}')
    assert mower.basic_data.firmware_version == compatibility
    assert device(hass, mower).sw_version == "1.2.3"


async def test_reload_and_address_change_keep_device_version(hass, registered_mower):
    """地址变化仍用稳定身份；重载尚无新版本时 device_info 省略 sw_version。"""
    entry, old = await registered_mower()
    await deliver(hass, old, '{"version":"1.2.3"}')
    original = device(hass, old)
    with patch.object(
        hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=True)
    ):
        assert await async_unload_entry(hass, entry)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_HOST: "192.0.2.118"}
    )
    _, new = await registered_mower(entry=entry)
    assert "sw_version" not in new.device_info
    registered = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **new.device_info
    )
    assert registered.id == original.id
    assert registered.sw_version == "1.2.3"
    await deliver(hass, new, '{"version":"1.2.4"}')
    assert device(hass, new).id == original.id
    assert device(hass, new).sw_version == "1.2.4"
    assert len(dr.async_get(hass).devices) == 1


@pytest.mark.parametrize("reload", [False, True])
async def test_old_version_callback_cannot_write_registry(
    hass, registered_mower, reload
):
    """旧回调在卸载及同 ID 重载后都不能重建或覆盖设备版本。"""
    entry, old = await registered_mower()
    await deliver(hass, old, '{"version":"1.2.3"}')
    old.on_mqtt_message(
        None, None, MqttMessage("data_point/102/robot", b'{"version":"stale"}', False)
    )
    with patch.object(
        hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=True)
    ):
        assert await async_unload_entry(hass, entry)
    if reload:
        _, new = await registered_mower(entry=entry)
    await hass.async_block_till_done()
    assert device(hass, old).sw_version == "1.2.3"
    if reload:
        await deliver(hass, new, '{"version":"new"}')
        await old.on_firmware_info('{"version":"stale"}')
        assert device(hass, new).sw_version == "new"


async def test_versions_are_entry_scoped(hass, registered_mower):
    """两个条目各自更新版本，无交叉写入；卸载不删除历史软件版本。"""
    first_entry, first = await registered_mower("192.0.2.1")
    _, second = await registered_mower("192.0.2.2")
    await deliver(hass, first, '{"version":"first"}')
    await deliver(hass, second, '{"version":"second"}')
    assert device(hass, first).sw_version == "first"
    assert device(hass, second).sw_version == "second"
    assert len(dr.async_get(hass).devices) == 2
    with patch.object(
        hass.config_entries, "async_unload_platforms", new=AsyncMock(return_value=True)
    ):
        assert await async_unload_entry(hass, first_entry)
    assert device(hass, first).sw_version == "first"
    assert device(hass, second).sw_version == "second"


async def test_device_registry_error_is_exposed(hass, registered_mower):
    """输入解析成功后的 registry 异常向调用方暴露，不吞掉也不自动重试。"""
    _, mower = await registered_mower()
    with (
        patch.object(
            type(dr.async_get(hass)),
            "async_get_or_create",
            side_effect=RuntimeError("registry failed"),
        ),
        pytest.raises(RuntimeError, match="registry failed"),
    ):
        await mower.on_firmware_info('{"version":"1.2.3"}')
