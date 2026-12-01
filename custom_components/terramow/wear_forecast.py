"""维护计数的实测速率预测与本地历史；不拥有设备连接或发送命令。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, Literal, TypeGuard

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)
CounterKey = Literal["blade", "base_station"]
_COUNTER_KEYS: tuple[CounterKey, ...] = ("blade", "base_station")
_MIN_WINDOW_SECONDS = 24 * 3600
_SAVE_DELAY = 30.0


def wear_store(hass: HomeAssistant, stable_id: str) -> Store[dict[str, Any]]:
    """沿用设备稳定身份分区，地址重配置后仍读取原观察记录。"""
    digest = sha256(stable_id.encode()).hexdigest()
    return Store(hass, 1, f"terramow.wear_forecast.{digest}")


def _is_minutes(value: Any) -> TypeGuard[int]:
    """设备输入和本地存储都不能把 bool、负数或缺字段解释为计数。"""
    return type(value) is int and value >= 0


@dataclass(frozen=True)
class _Observation:
    """保留最早起点，以最后有效计数识别任何已观察到的回退。"""

    since: datetime
    from_minutes: int
    last_minutes: int


class WearForecastHistory:
    """单台设备的两条观察记录；调用方在启动接收报告前恢复，并在卸载时关闭。

    采样与序列化只在 HA 事件循环执行；Store 负责磁盘写入同步。
    恢复的历史不充当当前连接报告，避免重连时直接展示旧推算。
    """

    def __init__(self, hass: HomeAssistant, stable_id: str) -> None:
        self._store = wear_store(hass, stable_id)
        self._observations: dict[CounterKey, _Observation] = {}
        self._current: dict[CounterKey, int] = {}
        self._closed = False

    async def async_restore(self) -> None:
        """首次连接前恢复合法条目；单个坏记录不影响另一计数器。"""
        try:
            data = await self._store.async_load()
        except (HomeAssistantError, OSError) as err:
            _LOGGER.warning("无法恢复维护观察记录：%s", err)
            return
        if not isinstance(data, dict) or not isinstance(data.get("counters"), dict):
            return
        for key in _COUNTER_KEYS:
            value = data["counters"].get(key)
            if not isinstance(value, dict):
                continue
            stamp = value.get("observed_since")
            first, last = value.get("observed_from_minutes"), value.get("last_minutes")
            if (
                not isinstance(stamp, str)
                or not _is_minutes(first)
                or not _is_minutes(last)
            ):
                continue
            try:
                since = dt_util.parse_datetime(stamp)
                if since is None or since.tzinfo is None or last < first:
                    continue
                since = dt_util.as_utc(since)
            except (ValueError, OverflowError):
                # 非法日期、时区或 UTC 换算溢出只跳过本条，保留其他计数器恢复流程。
                continue
            self._observations[key] = _Observation(since, first, last)

    def note_sample(self, key: CounterKey, payload: Any) -> None:
        """接受已解析报告；每次回退重建窗口，增长时保留最早样本。"""
        if self._closed:
            return
        value = payload.get("int_value") if isinstance(payload, dict) else None
        if not _is_minutes(value):
            self.invalidate_current(key)
            return
        self._current[key] = value
        previous = self._observations.get(key)
        if previous is None or value < previous.last_minutes:
            self._observations[key] = _Observation(dt_util.utcnow(), value, value)
        elif value == previous.last_minutes:
            return
        else:
            self._observations[key] = replace(previous, last_minutes=value)
        # 最低 HA 版本可在执行器线程调用 data_func，只交付独立快照，不跨线程读状态。
        snapshot = self._serialize()
        self._store.async_delay_save(lambda: snapshot, _SAVE_DELAY)

    def invalidate_current(self, key: CounterKey) -> None:
        """报告无效时只撤销当前输入，不能把坏消息当作维护清零。"""
        self._current.pop(key, None)

    def clear_current(self) -> None:
        """连接切换后重新等待报告，保留可跨连接使用的历史起点。"""
        self._current.clear()

    def used_minutes(self, key: CounterKey) -> int | None:
        """仅返回本连接已接受的报告，不以磁盘计数填补未知值。"""
        return self._current.get(key)

    def window(self, key: CounterKey) -> dict[str, Any]:
        """让用户看到估算依据；无起点时不伪造时间或零值。"""
        observation = self._observations.get(key)
        if observation is None:
            return {}
        return {
            "observed_since": observation.since.isoformat(),
            "observed_from_minutes": observation.from_minutes,
        }

    def forecast(self, key: CounterKey, cycle_minutes: int) -> datetime | None:
        """按观测到的日历时间与使用增量外推；证据不足或到期均返回未知。"""
        observation, used = self._observations.get(key), self.used_minutes(key)
        if observation is None or used is None:
            return None
        now = dt_util.utcnow()
        elapsed = (now - observation.since).total_seconds()
        advanced, remaining = used - observation.from_minutes, cycle_minutes - used
        if elapsed < _MIN_WINDOW_SECONDS or advanced <= 0 or remaining <= 0:
            return None
        try:
            return now + timedelta(seconds=remaining * elapsed / advanced)
        except OverflowError:
            # 极低使用速率可能超出 datetime 范围，不能截断成一个看似有效的日期。
            return None

    def _serialize(self) -> dict[str, Any]:
        """在事件循环中制作只含基本类型的快照，交由 Store 安全写盘。"""
        return {
            "counters": {
                key: {
                    "observed_since": value.since.isoformat(),
                    "observed_from_minutes": value.from_minutes,
                    "last_minutes": value.last_minutes,
                }
                for key, value in self._observations.items()
            }
        }

    async def async_close(self) -> None:
        """先关闭采样再落盘，防止排队回调在卸载期间重建保存定时器。"""
        if self._closed:
            return
        self._closed = True
        self.clear_current()
        try:
            await self._store.async_save(self._serialize())
        except (HomeAssistantError, OSError) as err:
            # 本地历史失败不应阻止设备接入资源的其他清理；不声称记录已可靠落盘。
            _LOGGER.warning("无法保存维护观察记录：%s", err)
