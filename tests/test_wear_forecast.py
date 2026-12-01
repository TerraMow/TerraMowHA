"""验证实测速率预测及本地观察历史，不连接设备。

依赖项目 pytest/HA 测试环境，运行：scripts/test tests/test_wear_forecast.py -v。
冻结 UTC 时间并输入生产计数处理器；Store 用例经过保存和新实例恢复。
passed 为实际通过的参数化用例数，退出码 0 表示本次范围通过；失败时用
scripts/test tests/test_wear_forecast.py::用例名 -vv --tb=long 定位断言/导入错误。
这些测试验证处理规则和恢复边界，不证明长期使用速率或维护日期的准确度。
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.terramow.wear_forecast import WearForecastHistory, wear_store

START = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.fixture
async def history(hass, freezer):
    """真实预测对象使用冻结时钟；结束时关闭 Store，避免待写任务泄漏。"""
    freezer.move_to(START)
    value = WearForecastHistory(hass, "mower-a")
    await value.async_restore()
    yield value
    await value.async_close()


@pytest.mark.parametrize("key,cycle", [("blade", 14400), ("base_station", 43200)])
async def test_forecast_uses_observed_rate(history, freezer, key, cycle):
    """无样本不猜测；四天增长 1200 分钟，使用实际周期计算精确 UTC 日期。"""
    assert history.forecast(key, cycle) is None
    assert history.window(key) == {}
    history.note_sample(key, {"int_value": 600})
    freezer.move_to(START + timedelta(days=4))
    history.note_sample(key, {"int_value": 1800})
    expected = (
        datetime(2026, 12, 17, tzinfo=UTC)
        if key == "blade"
        else datetime(2027, 3, 23, tzinfo=UTC)
    )
    assert history.forecast(key, cycle) == expected
    assert history.window(key) == {
        "observed_since": START.isoformat(),
        "observed_from_minutes": 600,
    }


@pytest.mark.parametrize(
    "age,used,expected",
    [
        (86399, 1200, False),
        (86400, 1200, True),
        (172800, 600, False),
        (172800, 14400, False),
        (172800, 14401, False),
        (-1, 1200, False),
    ],
)
async def test_forecast_boundaries(history, freezer, age, used, expected):
    """24 小时边界、未增长、到期和时间回退均不能伪造预测。"""
    history.note_sample("blade", {"int_value": 600})
    freezer.move_to(START + timedelta(seconds=age))
    history.note_sample("blade", {"int_value": used})
    assert (history.forecast("blade", 14400) is not None) is expected


@pytest.mark.parametrize(
    "first,last,reset", [(600, 900, 0), (100, 900, 200), (0, 900, 0), (100, 14400, 200)]
)
async def test_any_counter_rollback_restarts_observation(
    history, freezer, first, last, reset
):
    """与上一有效值比较，不能漏掉仍高于或等于原起点的回退。"""
    history.note_sample("blade", {"int_value": first})
    history.note_sample("base_station", {"int_value": 100})
    freezer.move_to(START + timedelta(days=2))
    history.note_sample("blade", {"int_value": last})
    history.note_sample("base_station", {"int_value": 500})
    station = history.window("base_station")
    history.note_sample("blade", {"int_value": reset})
    assert history.forecast("blade", 14400) is None
    assert history.window("blade") == {
        "observed_since": (START + timedelta(days=2)).isoformat(),
        "observed_from_minutes": reset,
    }
    assert history.window("base_station") == station
    assert history.forecast("base_station", 43200) is not None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        [],
        None,
        {"int_value": True},
        {"int_value": -1},
        {"int_value": 1.5},
        {"int_value": "600"},
    ],
)
async def test_invalid_input_does_not_reset_history(history, freezer, payload):
    """不可信输入只使当前预测失效，不把缺字段等同清零或覆盖合法起点。"""
    history.note_sample("blade", {"int_value": 600})
    freezer.move_to(START + timedelta(days=2))
    history.note_sample("blade", {"int_value": 1200})
    window = history.window("blade")
    history.note_sample("blade", payload)
    assert history.used_minutes("blade") is None
    assert history.forecast("blade", 14400) is None
    assert history.window("blade") == window


async def test_repeated_sample_preserves_anchor_without_extra_save(history, freezer):
    """合法相邻重复仍可预测，但不能刷新起点或反复安排磁盘写入。"""
    history.note_sample("blade", {"int_value": 600})
    freezer.move_to(START + timedelta(days=2))
    history.note_sample("blade", {"int_value": 1200})
    with patch.object(history._store, "async_delay_save") as save:
        history.note_sample("blade", {"int_value": 1200})
    save.assert_not_called()
    assert history.forecast("blade", 14400) is not None
    assert history.window("blade")["observed_from_minutes"] == 600


async def test_pending_save_uses_detached_snapshot(history):
    """执行器取保存数据时不遍历仍在变化的运行时字典。"""
    with patch.object(history._store, "async_delay_save") as save:
        history.note_sample("blade", {"int_value": 100})
        first_snapshot = save.call_args.args[0]
        history.note_sample("base_station", {"int_value": 200})
    assert first_snapshot() == {
        "counters": {
            "blade": {
                "observed_since": START.isoformat(),
                "observed_from_minutes": 100,
                "last_minutes": 100,
            }
        }
    }


async def test_restart_restores_anchor_but_requires_current_report(
    hass, history, freezer
):
    """保存后用新实例加载；历史不冒充当前报告，并跨重启识别部分回退。"""
    history.note_sample("blade", {"int_value": 100})
    freezer.move_to(START + timedelta(days=2))
    history.note_sample("blade", {"int_value": 900})
    await history.async_close()
    restored = WearForecastHistory(hass, "mower-a")
    await restored.async_restore()
    assert restored.window("blade") == history.window("blade")
    assert restored.forecast("blade", 14400) is None
    restored.note_sample("blade", {"int_value": 900})
    assert restored.forecast("blade", 14400) is not None
    restored.note_sample("blade", {"int_value": 200})
    assert restored.window("blade")["observed_from_minutes"] == 200
    assert restored.forecast("blade", 14400) is None
    await restored.async_close()


async def test_records_are_isolated_and_current_can_be_invalidated(
    hass, history, freezer
):
    """不同稳定身份不共享 Store；连接变化只清当前值，不删除历史。"""
    history.note_sample("blade", {"int_value": 100})
    history.note_sample("base_station", {"int_value": 100})
    freezer.move_to(START + timedelta(days=2))
    history.note_sample("blade", {"int_value": 900})
    await history.async_close()
    other = WearForecastHistory(hass, "mower-b")
    await other.async_restore()
    assert other.window("blade") == {}
    other.note_sample("blade", {"int_value": 0})
    other.clear_current()
    assert other.used_minutes("blade") is None
    assert other.window("blade")["observed_from_minutes"] == 0
    await other.async_close()


@pytest.mark.parametrize(
    "bad", [None, [], {"counters": []}, {"counters": {"blade": []}}]
)
async def test_broken_store_does_not_prevent_observation(hass, bad):
    """错误顶层或记录结构按无历史处理，合法新样本仍可建立起点。"""
    await wear_store(hass, "bad").async_save(bad)
    restored = WearForecastHistory(hass, "bad")
    await restored.async_restore()
    assert restored.window("blade") == {}
    restored.note_sample("blade", {"int_value": 0})
    assert restored.window("blade")["observed_from_minutes"] == 0
    await restored.async_close()


@pytest.mark.parametrize(
    "field,value",
    [
        ("observed_since", "bad"),
        ("observed_since", "2026-02-30T00:00:00+00:00"),
        ("observed_since", "2026-11-01T00:00:00+25:00"),
        ("observed_since", "0001-01-01T00:00:00+01:00"),
        ("observed_since", "9999-12-31T23:59:59-01:00"),
        ("observed_since", "2026-11-01T00:00:00"),
        ("observed_since", None),
        ("observed_from_minutes", True),
        ("observed_from_minutes", -1),
        ("last_minutes", 0),
        ("last_minutes", False),
    ],
)
async def test_restore_skips_invalid_record_without_losing_other_counter(
    hass, field, value
):
    """逐条校验时间与计数，不让坏刀片记录丢掉合法基站记录。"""
    record = {
        "observed_since": START.isoformat(),
        "observed_from_minutes": 100,
        "last_minutes": 900,
    }
    bad = {**record, field: value}
    await wear_store(hass, "partial").async_save(
        {"counters": {"blade": bad, "base_station": record, "unknown": record}}
    )
    restored = WearForecastHistory(hass, "partial")
    await restored.async_restore()
    assert restored.window("blade") == {}
    assert restored.window("base_station")["observed_from_minutes"] == 100
    await restored.async_close()


async def test_storage_errors_do_not_block_close_or_new_observation(hass, caplog):
    """确定的读写异常记录日志；关闭后不能重新安排预测保存。"""
    restored = WearForecastHistory(hass, "errors")
    with patch.object(
        restored._store, "async_load", side_effect=HomeAssistantError("read failed")
    ):
        await restored.async_restore()
    restored.note_sample("blade", {"int_value": 0})
    with patch.object(
        restored._store, "async_save", side_effect=OSError("write failed")
    ):
        await restored.async_close()
    assert "read failed" in caplog.text and "write failed" in caplog.text
    window = restored.window("blade")
    restored.note_sample("blade", {"int_value": 100})
    assert restored.window("blade") == window
    with patch.object(restored._store, "async_save", new_callable=AsyncMock) as save:
        await restored.async_close()
    save.assert_not_awaited()


async def test_forecast_outside_datetime_range_is_unknown(history, freezer):
    """极长观察窗口及极小增长不能使 datetime 溢出中断实体更新。"""
    history.note_sample("blade", {"int_value": 0})
    freezer.move_to(datetime(9998, 1, 1, tzinfo=UTC))
    history.note_sample("blade", {"int_value": 1})
    assert history.forecast("blade", 14400) is None
