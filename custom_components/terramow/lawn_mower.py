import asyncio
import contextlib
import gzip
import json
import logging
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Any

import aiomqtt
from homeassistant.components.lawn_mower import LawnMowerEntity
from homeassistant.components.lawn_mower.const import (
    LawnMowerActivity,
    LawnMowerEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.core import callback as hass_callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import TerraMowBasicData, async_get_entry_device
from .const import (
    BASE_STATION_TIME_DP,
    BLADE_TIME_DP,
    COMPATIBILITY_INFO_DP,
    DOMAIN,
    FIRMWARE_INFO_DP,
    MAP_INFO_TOPIC,
    MAP_META_TOPIC,
    MODEL_NAME_TOPIC,
    MQTT_PORT,
    MQTT_RECONNECT_BASE_DELAY,
    MQTT_RECONNECT_MAX_DELAY,
    MQTT_USERNAME,
    PATH_HISTORY_META_TOPIC,
    PATH_META_TOPIC,
    POSE_TOPIC,
    CompatibilityStatus,
)
from .feedback import TerraMowFeedback
from .issues import async_update_compatibility_issue, async_update_maintenance_issue
from .map_settings import MapEditor
from .mqtt_connection import MqttConnection
from .schedule import TerraMowSchedule
from .wear_forecast import WearForecastHistory

_LOGGER = logging.getLogger(__name__)

# 定义正则表达式模式
TOPIC_PATTERN = re.compile(r"^data_point/(\d+)/robot$")

# paho-style result codes reported by MqttClient.publish() and subscribe().
MQTT_ERR_SUCCESS = 0
MQTT_ERR_NO_CONN = 4


class MqttMessage:
    """Topic, payload and retain flag in the shape on_mqtt_message reads."""

    __slots__ = ("payload", "retain", "topic")

    def __init__(self, topic: str, payload: bytes, retain: bool) -> None:
        self.topic = topic
        self.payload = payload
        self.retain = retain

    @classmethod
    def from_aiomqtt(cls, message: aiomqtt.Message) -> "MqttMessage":
        """Normalize an aiomqtt message (Topic object, typed payload)."""
        payload = message.payload
        if isinstance(payload, bytes | bytearray):
            data = bytes(payload)
        elif payload is None:
            data = b""
        else:
            data = str(payload).encode()
        return cls(str(message.topic), data, bool(message.retain))


class MqttResult:
    """The rc attribute callers read from paho's MQTTMessageInfo."""

    __slots__ = ("rc",)

    def __init__(self, rc: int) -> None:
        self.rc = rc


class MqttClient:
    """Synchronous facade over the live MQTT connection.

    Keeps the paho calls the integration already makes, is_connected(),
    publish() returning an object with rc, and subscribe(), so
    publish_data_point, the command path in feedback.py and the schedule work
    unchanged. Operations run on the event loop and belong to their
    connection, which cancels any still pending when it closes. A call from a
    worker thread is checked again once it reaches the event loop and dropped
    if its connection has been retired by then.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._connection: MqttConnection | None = None

    def attach(self, connection: MqttConnection | None) -> None:
        """Set (or clear, with None) the connection operations run on."""
        self._connection = connection

    @property
    def connection(self) -> MqttConnection | None:
        """The attached connection, if any."""
        return self._connection

    def is_connected(self) -> bool:
        """Return whether a ready MQTT session is available."""
        connection = self._connection
        return connection is not None and connection.accepting

    def publish(self, topic: str, payload: str, qos: int = 0) -> MqttResult:
        """Send a message; rc is non-zero when there is no connection."""
        return self._submit(
            lambda client: client.publish(topic, payload, qos=qos), topic
        )

    def subscribe(self, topic: str, qos: int = 0) -> MqttResult:
        """Subscribe to a topic; rc is non-zero when there is no connection."""
        return self._submit(lambda client: client.subscribe(topic, qos=qos), topic)

    def _submit(
        self,
        operation: Callable[[aiomqtt.Client], Awaitable[Any]],
        topic: str,
    ) -> MqttResult:
        connection = self._connection
        if connection is None or not connection.accepting:
            return MqttResult(MQTT_ERR_NO_CONN)
        hass = self._hass
        try:
            running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is hass.loop:
            connection.start_operation(operation, topic)
        else:
            hass.loop.call_soon_threadsafe(
                self._start_from_thread, connection, operation, topic
            )
        return MqttResult(MQTT_ERR_SUCCESS)

    def _start_from_thread(
        self,
        connection: MqttConnection,
        operation: Callable[[aiomqtt.Client], Awaitable[Any]],
        topic: str,
    ) -> None:
        """Start a worker-thread submission, unless its connection retired."""
        if self._connection is not connection or not connection.start_operation(
            operation, topic
        ):
            _LOGGER.debug("Dropped MQTT operation on %s: connection closed", topic)


class Mission(Enum):
    MISSION_IDLE = "MISSION_IDLE"
    MISSION_RECHARGE = "MISSION_RECHARGE"
    MISSION_GLOBAL_CLEAN = "MISSION_GLOBAL_CLEAN"
    MISSION_BUILD_MAP = "MISSION_BUILD_MAP"
    MISSION_BUILD_MAP_AND_CLEAN = "MISSION_BUILD_MAP_AND_CLEAN"
    MISSION_TEMPORARY_CLEAN = "MISSION_TEMPORARY_CLEAN"
    MISSION_BACK_TO_STARTING_POINT = "MISSION_BACK_TO_STARTING_POINT"
    MISSION_REMOTE_CONTROL_CLEAN = "MISSION_REMOTE_CONTROL_CLEAN"
    MISSION_SCHEDULE_GLOBAL_CLEAN = "MISSION_SCHEDULE_GLOBAL_CLEAN"
    MISSION_SCHEDULE_BUILD_MAP_AND_CLEAN = "MISSION_SCHEDULE_BUILD_MAP_AND_CLEAN"
    MISSION_SELECT_REGION_CLEAN = "MISSION_SELECT_REGION_CLEAN"
    MISSION_CREATE_CUSTOM_PASSAGE = "MISSION_CREATE_CUSTOM_PASSAGE"
    MISSION_BACKUP_MAP = "MISSION_BACKUP_MAP"
    MISSION_RELOCATE_BASE_STATION = "MISSION_RELOCATE_BASE_STATION"
    MISSION_USER_AUTO_CALIBRATION = "MISSION_USER_AUTO_CALIBRATION"
    MISSION_RESTORE_BACKUP_MAP = "MISSION_RESTORE_BACKUP_MAP"
    MISSION_SCHEDULE_SELECT_REGION_CLEAN = "MISSION_SCHEDULE_SELECT_REGION_CLEAN"
    MISSION_DRAW_REGION_CLEAN = "MISSION_DRAW_REGION_CLEAN"
    MISSION_EDGE_TRIM_CLEAN = "MISSION_EDGE_TRIM_CLEAN"
    MISSION_UPDATE_BACKUP_MAP = "MISSION_UPDATE_BACKUP_MAP"


class SubMission(Enum):
    SUB_MISSION_IDLE = "SUB_MISSION_IDLE"
    SUB_MISSION_RELOCATION = "SUB_MISSION_RELOCATION"
    SUB_MISSION_RETURN_TO_BASE = "SUB_MISSION_RETURN_TO_BASE"
    SUB_MISSION_OUT_OF_STATION = "SUB_MISSION_OUT_OF_STATION"
    SUB_MISSION_REMOTE_CONTROL = "SUB_MISSION_REMOTE_CONTROL"
    SUB_MISSION_SAVING_MAP = "SUB_MISSION_SAVING_MAP"
    SUB_MISSION_SETTING_BLADE_HEIGHT = "SUB_MISSION_SETTING_BLADE_HEIGHT"
    SUB_MISSION_CHARGING = "SUB_MISSION_CHARGING"
    SUB_MISSION_REMOTE_CONTROL_CLEAN = "SUB_MISSION_REMOTE_CONTROL_CLEAN"
    SUB_MISSION_DEFOGGING = "SUB_MISSION_DEFOGGING"
    SUB_MISSION_WAIT_FOR_DAYLIGHT = "SUB_MISSION_WAIT_FOR_DAYLIGHT"
    SUB_MISSION_COOLING_DOWN_MOTOR = "SUB_MISSION_COOLING_DOWN_MOTOR"
    SUB_MISSION_WAIT_FOR_RAIN_TO_STOP = "SUB_MISSION_WAIT_FOR_RAIN_TO_STOP"
    SUB_MISSION_FLEXIBLE_STATION_WAIT = "SUB_MISSION_FLEXIBLE_STATION_WAIT"


class MissionState(Enum):
    MISSION_STATE_IDLE = "MISSION_STATE_IDLE"
    MISSION_STATE_RUNNING = "MISSION_STATE_RUNNING"
    MISSION_STATE_PAUSE = "MISSION_STATE_PAUSE"
    MISSION_STATE_ABORT = "MISSION_STATE_ABORT"
    MISSION_STATE_COMPLETE = "MISSION_STATE_COMPLETE"


class PowerMode(Enum):
    POWER_MODE_RUNNING = "POWER_MODE_RUNNING"
    POWER_MODE_STANDBY = "POWER_MODE_STANDBY"
    POWER_MODE_HIBERNATE = "POWER_MODE_HIBERNATE"


class BackToStationReason(Enum):
    BACK_TO_STATION_REASON_NONE = "BACK_TO_STATION_REASON_NONE"
    BACK_TO_STATION_REASON_LOW_BATTERY = "BACK_TO_STATION_REASON_LOW_BATTERY"
    BACK_TO_STATION_REASON_RAINING = "BACK_TO_STATION_REASON_RAINING"
    BACK_TO_STATION_REASON_MOW_MOTOR_OVERHEAT = (
        "BACK_TO_STATION_REASON_MOW_MOTOR_OVERHEAT"
    )
    BACK_TO_STATION_REASON_WHEEL_OVERHEAT = "BACK_TO_STATION_REASON_WHEEL_OVERHEAT"
    BACK_TO_STATION_REASON_NIGHT_TIME = "BACK_TO_STATION_REASON_NIGHT_TIME"


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the TerraMow entity."""
    # 从 hass.data 获取数据而不是 config_entry.runtime_data
    basic_data = hass.data[DOMAIN][config_entry.entry_id]

    # 创建实体
    entity = TerraMowLawnMowerEntity(basic_data, hass)

    # 历史先于 MQTT 接收恢复，避免旧记录覆盖先到的新样本。
    await entity.wear_history.async_restore()

    # 添加实体
    async_add_entities([entity])

    # 启动 MQTT 客户端
    entity.start_mqtt_client()


class TerraMowLawnMowerEntity(LawnMowerEntity):
    _attr_has_entity_name = True
    # 使用默认图标
    _attr_icon = "mdi:robot-mower"
    _attr_translation_key = "lawn_mower"

    def __init__(
        self,
        basic_data: TerraMowBasicData,
        hass: HomeAssistant,
    ) -> None:
        """Initialize a lawn mower."""
        super().__init__()
        self.basic_data = basic_data
        self.host = self.basic_data.host
        self.password = self.basic_data.password
        self.hass = hass
        self._activity = LawnMowerActivity.DOCKED  # 默认状态
        self.mqtt_client: MqttClient | None = None
        self.mqtt_connected = False
        self._mqtt_task: asyncio.Task | None = None
        self.callbacks: dict[
            int, list[Callable]
        ] = {}  # 存储 dp_id 和对应的回调函数列表
        self.map_callbacks: list[Callable] = []  # 存储地图信息回调函数
        self.pose_callbacks: list[Callable] = []  # 存储姿态回调函数
        self.path_callbacks: list[Callable] = []  # 存储路径数据回调函数
        self.history_path_callbacks: list[Callable] = []  # 存储历史路径数据回调函数
        self._map_info: dict[str, Any] = {}  # 存储当前地图信息
        self._map_meta: dict[str, Any] = {}  # 存储地图元信息
        self._path_meta: dict[str, Any] = {}  # 存储路径元信息
        self._history_path_meta: dict[str, Any] = {}  # 存储历史路径元信息
        self._map_data: dict[str, Any] = {}  # 存储HTTP拉取的地图数据
        self._path_data: dict[str, Any] = {}  # 存储HTTP拉取的路径数据
        self._history_path_data: dict[str, Any] = {}  # 存储HTTP拉取的历史路径数据
        self._pose: dict[str, Any] = {}  # 存储实时姿态
        self._pending_map_meta: dict[str, Any] | None = None
        self._pending_path_meta: dict[str, Any] | None = None
        self._pending_history_path_meta: dict[str, Any] | None = None
        self._map_retry_meta: dict[str, Any] | None = None
        self._path_retry_meta: dict[str, Any] | None = None
        self._history_path_retry_meta: dict[str, Any] | None = None
        self._map_retry_count = 0
        self._path_retry_count = 0
        self._history_path_retry_count = 0
        self._map_retry_task: asyncio.Task | None = None
        self._path_retry_task: asyncio.Task | None = None
        self._history_path_retry_task: asyncio.Task | None = None
        self._map_no_seq_last_fetch = 0.0
        self._path_no_seq_last_fetch = 0.0
        self._history_path_no_seq_last_fetch = 0.0
        self._no_seq_min_interval = 5.0
        self._map_seq = -1
        self._path_seq = -1
        self._history_path_seq = -1
        self._map_etag: str | None = None
        self._path_etag: str | None = None
        self._history_path_etag: str | None = None
        self._fetching_map = False
        self._fetching_path = False
        self._fetching_history_path = False
        self._global_params: dict[str, Any] = {}  # 存储dp_155全局作业参数
        self._map_status: dict[str, Any] = {}  # 存储dp_117地图状态
        self._current_work_data: dict[str, Any] = {}  # 存储dp_113当前作业数据
        self._work_mode: dict[str, Any] = {}  # 存储dp_154工作模式
        self._statistics_data: dict[str, Any] = {}  # 存储dp_124作业统计数据
        self._base_station_time: dict[str, Any] = {}  # 存储dp_125基站使用时间
        self._blade_time: dict[str, Any] = {}  # 存储dp_126刀盘使用时间
        # dp_102 仅保留发布版本；basic_data.firmware_version 继续专属 dp_127。
        self._firmware_version: str | None = None
        # Resets waiting for the counter (dp_125/dp_126) to report zero.
        self._counter_reset_waiters: dict[int, asyncio.Future[None]] = {}
        self._schedule_data: dict[str, Any] = {}  # 存储dp_138即将到来的预约
        self._battery_status: dict[str, Any] = {}  # Store dp_108 battery status
        self._battery_status_fresh = False
        self._device_model: str = "TerraMow S1200"  # 默认型号名称，保持向后兼容
        self.basic_data.lawn_mower = self
        self.mission_signal = f"terramow_{self.host}_mission"
        self.map_status_signal = f"terramow_{self.host}_map_status"
        self.current_work_data_signal = f"terramow_{self.host}_current_work_data"
        self.work_mode_signal = f"terramow_{self.host}_work_mode"
        self.battery_status_signal = f"terramow_{self.host}_battery_status"

        # 机器人状态
        self.mission = Mission.MISSION_IDLE
        self.sub_mission = SubMission.SUB_MISSION_IDLE
        self.mission_state = MissionState.MISSION_STATE_IDLE
        self.has_error = False
        self.back_to_station_reason = BackToStationReason.BACK_TO_STATION_REASON_NONE
        self.feedback = TerraMowFeedback(self)
        self.schedule = TerraMowSchedule(self)
        # DP120 map edits (map-level mowing settings).
        self.map_editor = MapEditor(self)
        # 两个预测实体共享观察记录；实体禁用后设备采样仍继续。
        self.wear_history = WearForecastHistory(hass, basic_data.stable_id)
        self.wear_forecast_signal = f"terramow_{basic_data.stable_id}_wear_forecast"

        self.cmd_seq = random.randint(0, 0xFFFFFFFF)  # 生成随机的指令序号
        self._seq_lock = threading.Lock()  # MQTT 线程和 HA 控制服务共用序号。

        self._last_control_time = time.monotonic()
        self._control_interval = 1.0  # 控制间隔时间

        self._has_returning = hasattr(LawnMowerActivity, "RETURNING")
        if not self._has_returning:
            _LOGGER.info("LawnMowerActivity.RETURNING not available in this HA version")

        _LOGGER.info("TerraMowLawnMowerEntity created with host %s", self.host)
        _LOGGER.debug("Initialization params: host=%s", self.host)
        _LOGGER.debug(
            "Initial state: activity=%s, mission=%s, sub_mission=%s",
            self._activity,
            self.mission,
            self.sub_mission,
        )

    @property
    def device_info(self) -> DeviceInfo:
        """返回稳定设备身份；未知版本时省略该键，避免重载清空历史版本。"""
        info = DeviceInfo(
            identifiers={
                ("TerraMowLawnMower", self.basic_data.stable_id)
            },  # Corrected typo in identifier
            name="TerraMow",
            manufacturer="TerraMow",
            model=self.device_model,
        )
        if self._firmware_version is not None:
            info["sw_version"] = self._firmware_version
        return info

    def _active_config_entry(self) -> ConfigEntry | None:
        """在事件循环写 registry 前核对运行实例，拒绝卸载后和重载前的旧回调。"""
        entry_id = self.basic_data.config_entry_id
        if (
            entry_id is None
            or self.hass.data.get(DOMAIN, {}).get(entry_id) is not self.basic_data
        ):
            return None
        return self.hass.config_entries.async_get_entry(entry_id)

    @property
    def device_model(self) -> str:
        """返回设备型号"""
        return self._device_model

    @device_model.setter
    def device_model(self, model_name: str) -> None:
        """更新设备型号"""
        self._device_model = model_name

    def _can_accept_command(self):
        """Check if control commands can be accepted"""
        now = time.monotonic()
        if now - self._last_control_time < self._control_interval:
            _LOGGER.info("Request too quick, skip it")
            return False
        self._last_control_time = now
        return True

    def _get_mow_missions(self):
        """Get the list of mowing missions"""
        return [
            Mission.MISSION_GLOBAL_CLEAN,
            Mission.MISSION_BUILD_MAP,
            Mission.MISSION_BUILD_MAP_AND_CLEAN,
            Mission.MISSION_TEMPORARY_CLEAN,
            Mission.MISSION_SELECT_REGION_CLEAN,
            Mission.MISSION_DRAW_REGION_CLEAN,
            Mission.MISSION_EDGE_TRIM_CLEAN,
            Mission.MISSION_SCHEDULE_GLOBAL_CLEAN,
            Mission.MISSION_SCHEDULE_BUILD_MAP_AND_CLEAN,
            Mission.MISSION_SCHEDULE_SELECT_REGION_CLEAN,
        ]

    def _get_recharge_missions(self):
        """Get the list of recharging missions"""
        return [Mission.MISSION_RECHARGE, Mission.MISSION_BACK_TO_STARTING_POINT]

    @property
    def unique_id(self):
        """Return a unique ID for this entity."""
        return f"lawn_mower.terramow@{self.basic_data.stable_id}"

    @property
    def available(self) -> bool:
        """Available only while the MQTT session is connected.

        A mower that cannot be reached (powered off, out of Wi-Fi range) is
        unavailable, as the other TerraMow entities are; ``error`` is kept for
        faults that the robot itself reports.
        """
        return self.mqtt_connected

    @property
    def activity(self) -> LawnMowerActivity:
        """Return the current activity of the lawn mower."""
        return self._activity

    @activity.setter
    def activity(self, value: LawnMowerActivity):
        """Set the current activity of the lawn mower."""
        old_activity = self._activity
        self._activity = value
        _LOGGER.info("Activity changed from %s to %s", old_activity, value)
        _LOGGER.debug(
            "State change details: mission=%s, sub_mission=%s, mission_state=%s, has_error=%s",
            self.mission,
            self.sub_mission,
            self.mission_state,
            self.has_error,
        )
        self.schedule_update_ha_state()

    @property
    def supported_features(self) -> LawnMowerEntityFeature:
        """Flag lawn mower features that are supported."""
        return (
            LawnMowerEntityFeature.START_MOWING
            | LawnMowerEntityFeature.PAUSE
            | LawnMowerEntityFeature.DOCK
        )

    def start_mqtt_client(self) -> None:
        """Start the MQTT connection task on the event loop."""
        _LOGGER.info("Starting MQTT client, connecting to %s:%d", self.host, MQTT_PORT)
        _LOGGER.debug("MQTT connection params: username=%s", MQTT_USERNAME)

        self.mqtt_client = MqttClient(self.hass)

        # 先注册回调，避免重连后立即到达的 retained 快照被丢弃。
        self.register_all_callbacks()
        self._mqtt_task = self.hass.async_create_background_task(
            self.mqtt_loop(), f"terramow_mqtt_{self.host}"
        )

        _LOGGER.debug("MQTT client startup completed")

    def register_all_callbacks(self):
        """Register all callbacks for data points."""
        self.feedback.register_callbacks()
        self.map_editor.register_callbacks()
        self.register_callback(107, self.on_mission_status)
        self.register_callback(155, self.on_global_params)
        self.register_callback(117, self.on_map_status)
        self.register_callback(113, self.on_current_work_data)
        self.register_callback(154, self.on_work_mode)
        self.register_callback(124, self.on_statistics_data)
        self.register_callback(BASE_STATION_TIME_DP, self.on_base_station_time)
        self.register_callback(BLADE_TIME_DP, self.on_blade_time)
        self.register_callback(138, self.on_schedule_data)
        self.register_callback(122, self.schedule.on_reply)
        self.register_callback(108, self.on_battery_status)
        self.register_callback(COMPATIBILITY_INFO_DP, self.on_compatibility_info)
        self.register_callback(FIRMWARE_INFO_DP, self.on_firmware_info)

    def update_activity_from_state(self):
        """Update activity based on current mission state."""
        last_activity = self.activity

        if self.has_error or self.feedback.active_errors:
            self.activity = LawnMowerActivity.ERROR
        elif self.mission_state == MissionState.MISSION_STATE_RUNNING:
            if self.mission in self._get_mow_missions():
                if self.sub_mission == SubMission.SUB_MISSION_FLEXIBLE_STATION_WAIT:
                    # 基站中等待，等效于暂停
                    self.activity = LawnMowerActivity.PAUSED
                elif self.sub_mission == SubMission.SUB_MISSION_SAVING_MAP:
                    # 正在保存地图，等效于结束
                    self.activity = LawnMowerActivity.DOCKED
                else:
                    self.activity = LawnMowerActivity.MOWING
            elif self.mission in self._get_recharge_missions():
                if self._has_returning:
                    self.activity = LawnMowerActivity.RETURNING
                else:
                    # 旧版本的HA没有RETURNING状态，使用DOCKED替代
                    self.activity = LawnMowerActivity.DOCKED
            else:
                self.activity = LawnMowerActivity.DOCKED
        elif self.mission_state == MissionState.MISSION_STATE_PAUSE:
            self.activity = LawnMowerActivity.PAUSED
        else:
            self.activity = LawnMowerActivity.DOCKED

        if last_activity != self.activity:
            self.schedule_update_ha_state()

    async def on_global_params(self, payload: str):
        """Handle global parameter updates (dp_155)."""
        _LOGGER.debug("Raw global params payload: %s", payload)
        try:
            data = json.loads(payload)
            old_params = self._global_params
            self._global_params = data
            _LOGGER.info("Global parameters updated: %s", data)

            # 检查主方向模式是否有变化，通知模式选择器
            self._notify_mode_selector_if_changed(old_params, data)

        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_155: %s", payload)

    def _notify_mode_selector_if_changed(
        self, old_params: dict, new_params: dict
    ) -> None:
        """如果主方向模式有变化，通知模式选择器"""
        try:
            old_mode = (
                old_params.get("main_direction_angle_config", {}).get("mode")
                if old_params
                else None
            )
            new_mode = new_params.get("main_direction_angle_config", {}).get("mode")

            if new_mode and old_mode != new_mode:
                _LOGGER.debug(
                    "Main direction mode changed from %s to %s, notifying mode selector",
                    old_mode,
                    new_mode,
                )

                # 通过Home Assistant事件通知模式选择器
                self.hass.bus.fire(
                    f"{DOMAIN}_device_mode_confirmed",
                    {
                        "device_host": self.host,
                        "confirmed_mode": new_mode,
                        "old_mode": old_mode,
                        "source": "device_feedback",
                    },
                )

        except Exception as e:
            _LOGGER.warning("Error notifying mode selector: %s", e)

    async def on_map_status(self, payload: str):
        """Handle map status updates (dp_117)."""
        _LOGGER.debug("Raw map status payload: %s", payload)
        try:
            data = json.loads(payload)
            if not isinstance(data, dict):
                _LOGGER.error("Invalid object payload for dp_117: %s", payload)
                return
            self._map_status = data
            _LOGGER.info("Map status updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_117: %s", payload)
            return

        # 缓存先更新，再让所有地图诊断实体读取同一轮上报。
        async_dispatcher_send(self.hass, self.map_status_signal)

    async def on_current_work_data(self, payload: str):
        """Handle current work data updates (dp_113)."""
        _LOGGER.debug("Raw current work data payload: %s", payload)
        try:
            data = json.loads(payload)
            if not isinstance(data, dict):
                _LOGGER.error("Invalid object payload for dp_113: %s", payload)
                return
            self._current_work_data = data
            _LOGGER.info("Current work data updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_113: %s", payload)
            return

        # 先保存本轮数据，再通知诊断实体读取更新后的作业进度。
        async_dispatcher_send(self.hass, self.current_work_data_signal)

    async def on_work_mode(self, payload: str):
        """Handle work mode updates (dp_154)."""
        _LOGGER.debug("Raw work mode payload: %s", payload)
        try:
            data = json.loads(payload)
            if not isinstance(data, dict):
                _LOGGER.error("Invalid object payload for dp_154: %s", payload)
                return
            self._work_mode = data
            _LOGGER.info("Work mode updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_154: %s", payload)
            return

        # 工作模式决定进度是否展示，缓存更新后立即通知依赖它的实体。
        async_dispatcher_send(self.hass, self.work_mode_signal)

    async def on_statistics_data(self, payload: str):
        """Handle statistics data updates (dp_124)."""
        _LOGGER.debug("Raw statistics data payload: %s", payload)
        try:
            data = json.loads(payload)
            self._statistics_data = data
            _LOGGER.info("Statistics data updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_124: %s", payload)

    async def on_base_station_time(self, payload: str):
        """接收 dp_125；合法计数依次更新缓存、预测、重置确认及到期提示。"""
        _LOGGER.debug("Raw base station time payload: %s", payload)
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_125: %s", payload)
            self.wear_history.invalidate_current("base_station")
            async_dispatcher_send(self.hass, self.wear_forecast_signal)
            return
        used_minutes = data.get("int_value") if isinstance(data, dict) else None
        if type(used_minutes) is not int or used_minutes < 0:
            # 无效报告只撤销预测输入；保留有效计数、提示和重置等待者。
            self.wear_history.invalidate_current("base_station")
            async_dispatcher_send(self.hass, self.wear_forecast_signal)
            return
        self._base_station_time = data
        _LOGGER.info("Base station time updated: %s", data)
        # 先更新预测输入，再通知实体；计数回退只更新观察窗口，不发送重置命令。
        self.wear_history.note_sample("base_station", data)
        self._confirm_counter_reset(BASE_STATION_TIME_DP, data)
        async_dispatcher_send(self.hass, self.wear_forecast_signal)
        if entry := self._active_config_entry():
            async_update_maintenance_issue(
                self.hass,
                entry.entry_id,
                dp_id=BASE_STATION_TIME_DP,
                used_minutes=used_minutes,
                device_name=entry.title,
            )

    async def on_blade_time(self, payload: str):
        """接收 dp_126；只用非负整数确认清零并同步刀盘维护提示。"""
        _LOGGER.debug("Raw blade time payload: %s", payload)
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_126: %s", payload)
            self.wear_history.invalidate_current("blade")
            async_dispatcher_send(self.hass, self.wear_forecast_signal)
            return
        used_minutes = data.get("int_value") if isinstance(data, dict) else None
        if type(used_minutes) is not int or used_minutes < 0:
            # bool 是 int 子类，不能将 false 当零报告而提前确认重置。
            self.wear_history.invalidate_current("blade")
            async_dispatcher_send(self.hass, self.wear_forecast_signal)
            return
        self._blade_time = data
        _LOGGER.info("Blade time updated: %s", data)
        # 先更新预测输入，再通知实体；计数回退只更新观察窗口，不发送重置命令。
        self.wear_history.note_sample("blade", data)
        self._confirm_counter_reset(BLADE_TIME_DP, data)
        async_dispatcher_send(self.hass, self.wear_forecast_signal)
        if entry := self._active_config_entry():
            async_update_maintenance_issue(
                self.hass,
                entry.entry_id,
                dp_id=BLADE_TIME_DP,
                used_minutes=used_minutes,
                device_name=entry.title,
            )

    async def on_schedule_data(self, payload: str):
        """Handle schedule data updates (dp_138)."""
        _LOGGER.debug("Raw schedule data payload: %s", payload)
        try:
            data = json.loads(payload)
            self._schedule_data = data
            _LOGGER.info("Schedule data updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_138: %s", payload)

    async def on_battery_status(self, payload: str):
        """保存 dp_108 电池状态，并通知依赖该数据的实体。"""
        _LOGGER.debug("Raw battery status payload: %s", payload)
        try:
            data = json.loads(payload)
            if not isinstance(data, dict):
                return
            self._battery_status = data
            self._battery_status_fresh = True
            async_dispatcher_send(self.hass, self.battery_status_signal)
            _LOGGER.info("Battery status updated: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload for dp_108: %s", payload)

    async def on_mission_status(self, payload: str):
        """Handle mission status updates."""
        _LOGGER.debug("Raw mission status payload: %s", payload)
        try:
            data = json.loads(payload)
            _LOGGER.info("Received mission status: %s", data)
        except json.JSONDecodeError:
            _LOGGER.error("Invalid JSON payload: %s", payload)
            return

        # Define a mapping from field names to enum classes
        enum_mapping = {
            "mission": Mission,
            "sub_mission": SubMission,
            "state": MissionState,
            "power_mode": PowerMode,
            "back_to_station_reason": BackToStationReason,
        }

        # Convert enum strings to enum members
        for key, enum_class in enum_mapping.items():
            if key in data:
                old_value = data[key]
                try:
                    data[key] = enum_class(data[key])
                    _LOGGER.debug("Converted %s: %s -> %s", key, old_value, data[key])
                except (ValueError, KeyError) as e:
                    _LOGGER.error(
                        "Invalid value for %s: %s (error: %s)", key, data[key], e
                    )
                    data[key] = None

        # Store old values for logging
        old_mission = self.mission
        old_sub_mission = self.sub_mission
        old_mission_state = self.mission_state
        old_has_error = self.has_error

        self.mission = data.get("mission", self.mission)
        self.sub_mission = data.get("sub_mission", self.sub_mission)
        self.mission_state = data.get("state", self.mission_state)
        self.has_error = data.get("has_error", self.has_error)
        self.back_to_station_reason = data.get(
            "back_to_station_reason", self.back_to_station_reason
        )

        _LOGGER.debug(
            "Mission state updated: mission=%s->%s, sub_mission=%s->%s, state=%s->%s, error=%s->%s",
            old_mission,
            self.mission,
            old_sub_mission,
            self.sub_mission,
            old_mission_state,
            self.mission_state,
            old_has_error,
            self.has_error,
        )

        self.update_activity_from_state()
        # 先解析并保存 dp_107，再通知诊断传感器读取同一份最新状态。
        async_dispatcher_send(self.hass, self.mission_signal)

    async def on_compatibility_info(self, payload: str):
        """接收 dp_127，复用兼容判断并同步提示；异常结构不破坏诊断缓存。"""
        _LOGGER.debug("Raw compatibility info payload: %s", payload)
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.error("Failed to parse compatibility info JSON: %s", payload)
            return

        _LOGGER.info("Received version compatibility info: %s", data)
        compatibility_status = self.basic_data.check_version_compatibility(data)
        self.basic_data.compatibility_status = compatibility_status
        # 检查器仍消费所有可解析输入；诊断读者只接受对象和对象型 module。
        if isinstance(data, dict) and isinstance(data.get("module", {}), dict):
            self.basic_data.firmware_version = data

        message = self.basic_data.get_compatibility_message()
        if compatibility_status == CompatibilityStatus.COMPATIBLE:
            _LOGGER.info("Version compatibility check: %s", message)
        else:
            _LOGGER.warning("Version compatibility check: %s", message)
        if compatibility_status == CompatibilityStatus.INCOMPATIBLE:
            _LOGGER.error(
                "Version completely incompatible, recommend checking firmware and plugin versions"
            )
        # registry 异常必须暴露；不得被输入解析的异常处理吞掉。
        if entry := self._active_config_entry():
            async_update_compatibility_issue(
                self.hass,
                entry.entry_id,
                compatibility_status,
                device_name=entry.title,
            )

    async def on_firmware_info(self, payload: str) -> None:
        """接收 dp_102，仅保存有效发布版本；不保存或记录其他报文字段。"""
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            _LOGGER.warning("Invalid JSON for dp_102 firmware version")
            return
        version = data.get("version") if isinstance(data, dict) else None
        if not isinstance(version, str) or not version.strip():
            _LOGGER.debug("Missing or invalid dp_102 firmware version")
            return
        self._firmware_version = version.strip()
        if entry := self._active_config_entry():
            # 报告可能早于实体设备注册，使用原有稳定标识创建或复用同一设备。
            dr.async_get(self.hass).async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={("TerraMowLawnMower", self.basic_data.stable_id)},
                sw_version=self._firmware_version,
            )

    def subscription_topics(self) -> list[str]:
        """Topics every MQTT session subscribes to before it is ready."""
        return [
            *(f"data_point/{dp_id}/robot" for dp_id in range(201)),
            # 订阅地图信息主题（旧固件兼容）
            MAP_INFO_TOPIC,
            # 订阅地图/路径元数据与姿态
            MAP_META_TOPIC,
            PATH_META_TOPIC,
            PATH_HISTORY_META_TOPIC,
            POSE_TOPIC,
            # 订阅设备型号主题
            MODEL_NAME_TOPIC,
        ]

    async def mqtt_loop(self) -> None:
        """MQTT main loop with auto-reconnect.

        Runs as a background task on the event loop for the lifetime of the
        entity. Each connection attempt is owned by an MqttConnection, so every
        way out of an attempt (failure, timeout, lost connection, unload)
        releases it through the same close path. A session is ready once all
        subscriptions are acknowledged; only then does on_mqtt_connect run and
        request the schedule and compatibility data.

        Uses exponential backoff and throttled logging so an unreachable mower
        (asleep, docked, or after a DHCP IP change) does not flood the log with
        an ERROR every few seconds or hammer the network.
        """
        facade = self.mqtt_client
        assert facade is not None
        consecutive_failures = 0
        while True:
            connection = MqttConnection(
                hostname=self.host,
                port=MQTT_PORT,
                username=MQTT_USERNAME,
                password=self.password,
                keepalive=60,
                logger=_LOGGER.getChild("mqtt"),
            )
            ready = False
            error: Exception | None = None
            try:
                _LOGGER.info("Attempting to connect to MQTT Broker %s", self.host)
                client = await connection.async_open()
                await connection.async_subscribe(self.subscription_topics())
                _LOGGER.info("Connected to MQTT Broker")
                consecutive_failures = 0
                facade.attach(connection)
                ready = True
                self.on_mqtt_connect(facade, None, None, 0)
                async for message in client.messages:
                    self.on_mqtt_message(None, None, MqttMessage.from_aiomqtt(message))
            except asyncio.CancelledError:
                await self._async_close_connection(connection)
                if ready:
                    # Shutdown is an expected disconnect, as paho reported it.
                    self.on_mqtt_disconnect(None, None, 0)
                raise
            except Exception as err:  # reconnect on any failure
                error = err
            await self._async_close_connection(connection)
            if ready:
                # A lost session reconnects after the base delay, like paho's
                # loop_forever() did; on_mqtt_disconnect marks it unavailable.
                _LOGGER.warning(
                    "MQTT connection lost: %s", error or "closed by the broker"
                )
                self.on_mqtt_disconnect(None, None, 1)
            else:
                consecutive_failures += 1
                # 第一次失败用 WARNING 提醒一次，之后降到 DEBUG，避免刷屏。
                if consecutive_failures == 1:
                    _LOGGER.warning(
                        "Cannot reach TerraMow MQTT broker at %s:%d (%s); "
                        "will keep retrying with backoff",
                        self.host,
                        MQTT_PORT,
                        error,
                    )
                else:
                    _LOGGER.debug(
                        "MQTT connection still failing (attempt %d): %s",
                        consecutive_failures,
                        error,
                    )
                # The entity is already unavailable: mqtt_connected is False
                # until a session is ready.
            # 指数退避，封顶 MQTT_RECONNECT_MAX_DELAY。
            await asyncio.sleep(
                min(
                    MQTT_RECONNECT_BASE_DELAY * (2 ** max(consecutive_failures - 1, 0)),
                    MQTT_RECONNECT_MAX_DELAY,
                )
            )

    async def _async_close_connection(self, connection: MqttConnection) -> None:
        """Retire a connection: stop new operations, then close it."""
        facade = self.mqtt_client
        if facade is not None and facade.connection is connection:
            facade.attach(None)
        await connection.async_close()

    @hass_callback
    def _reset_wear_current(self) -> None:
        """在 HA 事件循环撤销旧连接读数，随后刷新在线/未知状态。"""
        self.wear_history.clear_current()
        async_dispatcher_send(self.hass, self.wear_forecast_signal)

    def on_mqtt_connect(self, client, _userdata, _flags, rc):  # type: ignore[misc]
        """Callback when connected to MQTT Broker."""
        # 主循环在 HA 事件循环调用；也允许线程投递，先更新可用性再通知实体。
        self.mqtt_connected = rc == 0
        # 直接投递，避免旧版 HA 的二次调度使计数首报先处理、再被清理。
        self.hass.loop.call_soon_threadsafe(self._reset_wear_current)
        self.hass.add_job(self.feedback.reset_fault_snapshot)
        self.hass.add_job(self.schedule.reset_connection)
        if rc == 0:
            # 新连接重新等待地图和电池报告；保留旧电池属性供已有实体使用。
            self._map_status = {}
            self._battery_status_fresh = False
            self.hass.add_job(async_dispatcher_send, self.hass, self.map_status_signal)
            # mqtt_loop has already subscribed to subscription_topics() and
            # received every SUBACK before calling this.
            _LOGGER.info("MQTT connected")
            # Read DP122 after subscribing to replies, without waiting for DP127.
            self.hass.add_job(self.schedule.request_refresh)

            # 主动请求版本兼容性信息
            self._request_compatibility_info()

            self.update_activity_from_state()
        else:
            self._map_status = {}
            self._battery_status_fresh = False
            self.hass.add_job(async_dispatcher_send, self.hass, self.map_status_signal)
            _LOGGER.error(f"MQTT connection failed with code {rc}")
            # Unavailable, not ERROR: the robot reported no fault.
            self.schedule_update_ha_state()

    def on_mqtt_disconnect(self, _client, _userdata, rc):  # type: ignore[misc]
        """Callback when disconnected from MQTT Broker."""
        self.mqtt_connected = False
        # 断线清理也直接投递，不能延后到下一连接的计数首报之后。
        self.hass.loop.call_soon_threadsafe(self._reset_wear_current)
        # 地图缓存清空；电池报告仅标为过期，避免改变已有电池属性。
        self._map_status = {}
        self._battery_status_fresh = False
        # 兼容事件循环和线程入口，统一交给 HA 事件循环刷新实体可用性。
        self.hass.add_job(async_dispatcher_send, self.hass, self.map_status_signal)
        self.hass.add_job(self.feedback.disconnected)
        self.hass.add_job(self.schedule.reset_connection)
        if rc != 0:
            _LOGGER.warning(f"Unexpected MQTT disconnection: {rc}")
            # 断开连接后自动重连。Unavailable, not ERROR: the robot reported
            # no fault, and the activity is recomputed on reconnect.
            self.schedule_update_ha_state()

    def on_mqtt_message(self, _client, _userdata, msg):  # type: ignore[misc]
        """Callback when a message is received."""
        topic = msg.topic
        payload = msg.payload.decode()

        if topic != POSE_TOPIC:
            # metadata 包含 HTTP 凭据；通用接收日志只记录主题。
            _LOGGER.debug("Received MQTT message: topic=%s", topic)

        # 处理地图元信息
        if topic == MAP_META_TOPIC:
            try:
                meta = json.loads(payload)
                self._map_meta = meta
                self.hass.add_job(self._async_handle_map_meta, meta)
            except json.JSONDecodeError:
                _LOGGER.error("Failed to parse map meta JSON: %s", payload[:200])
            except Exception as e:
                _LOGGER.error("Error handling map meta: %s", e)
            return

        # 处理路径元信息
        if topic == PATH_META_TOPIC:
            try:
                meta = json.loads(payload)
                self._path_meta = meta
                self.hass.add_job(self._async_handle_path_meta, meta)
            except json.JSONDecodeError:
                _LOGGER.error("Failed to parse path meta JSON: %s", payload[:200])
            except Exception as e:
                _LOGGER.error("Error handling path meta: %s", e)
            return

        # 处理历史路径元信息
        if topic == PATH_HISTORY_META_TOPIC:
            try:
                meta = json.loads(payload)
                self._history_path_meta = meta
                self.hass.add_job(self._async_handle_history_path_meta, meta)
            except json.JSONDecodeError:
                _LOGGER.error(
                    "Failed to parse history path meta JSON: %s", payload[:200]
                )
            except Exception as e:
                _LOGGER.error("Error handling history path meta: %s", e)
            return

        # 处理实时姿态
        if topic == POSE_TOPIC:
            try:
                pose = json.loads(payload)
                self._pose = pose
                for callback in tuple(self.pose_callbacks):
                    self.hass.add_job(callback, pose)
            except json.JSONDecodeError:
                _LOGGER.error("Failed to parse pose JSON: %s", payload[:200])
            except Exception as e:
                _LOGGER.error("Error handling pose: %s", e)
            return

        # 处理地图信息主题
        if topic == MAP_INFO_TOPIC:
            _LOGGER.info("Received map info message, size: %d bytes", len(payload))
            self._handle_map_info(payload)
            return

        # 处理设备型号主题
        if topic == MODEL_NAME_TOPIC:
            _LOGGER.info("Received device model message: %s", payload)
            self._handle_model_name(payload)
            return

        # 使用正则表达式解析 data_point topic
        match = TOPIC_PATTERN.fullmatch(topic)
        if not match:
            _LOGGER.warning("Invalid topic format: %s", topic)
            return

        try:
            dp_id = int(match.group(1))
            _LOGGER.debug("Parsed dp_id: %d from topic: %s", dp_id, topic)
        except ValueError:
            _LOGGER.warning("Invalid dp_id in topic: %s", topic)
            return

        # 调用对应的回调函数
        callbacks = self.callbacks.get(dp_id)
        if callbacks:
            _LOGGER.debug("Calling %d callbacks for dp_id %d", len(callbacks), dp_id)
            for callback in tuple(callbacks):
                if dp_id in (114, 115, 120, 122, 123):
                    self.hass.add_job(callback, payload, bool(msg.retain))
                else:
                    self.hass.add_job(callback, payload)
        else:
            _LOGGER.debug("No callback registered for dp_id: %d", dp_id)

    def register_callback(self, dp_id: int, callback: Callable):
        """注册数据点回调，并返回实体卸载时使用的注销函数。"""
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        if dp_id not in self.callbacks:
            self.callbacks[dp_id] = []
        callbacks = self.callbacks[dp_id]
        callbacks.append(callback)
        _LOGGER.info(f"Callback registered for dp_id: {dp_id}")

        def unsubscribe() -> None:
            if callback in callbacks:
                callbacks.remove(callback)
            if not callbacks and self.callbacks.get(dp_id) is callbacks:
                self.callbacks.pop(dp_id, None)

        return unsubscribe

    @staticmethod
    def _unsubscribe_stream_callback(callbacks: list[Callable], callback: Callable):
        """注销流回调；已排队的任务仍由接收实体检查自身状态。"""

        def unsubscribe() -> None:
            if callback in callbacks:
                callbacks.remove(callback)

        return unsubscribe

    def register_map_callback(self, callback: Callable):
        """注册地图回调，并返回注销函数。"""
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        self.map_callbacks.append(callback)
        _LOGGER.info("Map callback registered")
        # 如果已有地图数据，立即触发回调
        if self._map_info:
            self.hass.add_job(callback, self._map_info)
        return self._unsubscribe_stream_callback(self.map_callbacks, callback)

    def register_pose_callback(self, callback: Callable):
        """注册姿态回调，并返回注销函数。"""
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        self.pose_callbacks.append(callback)
        _LOGGER.info("Pose callback registered")
        if self._pose:
            self.hass.add_job(callback, self._pose)
        return self._unsubscribe_stream_callback(self.pose_callbacks, callback)

    def register_path_callback(self, callback: Callable):
        """注册实时路径回调，并返回注销函数。"""
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        self.path_callbacks.append(callback)
        _LOGGER.info("Path callback registered")
        if self._path_data:
            self.hass.add_job(callback, self._path_data)
        return self._unsubscribe_stream_callback(self.path_callbacks, callback)

    def register_history_path_callback(self, callback: Callable):
        """注册历史路径回调，并返回注销函数。"""
        if not callable(callback):
            raise ValueError("Callback must be a callable function.")
        self.history_path_callbacks.append(callback)
        _LOGGER.info("History path callback registered")
        if self._history_path_data:
            self.hass.add_job(callback, self._history_path_data)
        return self._unsubscribe_stream_callback(self.history_path_callbacks, callback)

    def _update_map_info(self, map_info: dict[str, Any]) -> None:
        """Update map info and notify callbacks."""
        self._map_info = map_info
        _LOGGER.info(
            "Map info updated: id=%s, name=%s, state=%s",
            map_info.get("id"),
            map_info.get("name"),
            map_info.get("map_state"),
        )
        for callback in tuple(self.map_callbacks):
            self.hass.add_job(callback, map_info)

    def _get_map_field(self, data: dict[str, Any], *keys: str) -> Any | None:
        """从可能的字段名中取值"""
        for key in keys:
            if key in data:
                return data.get(key)
        return None

    def _build_map_info_from_map_data(
        self, map_data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """根据 HTTP map 数据构建/补全 map_info"""
        if not isinstance(map_data, dict):
            return None
        base = dict(self._map_info) if self._map_info else {}
        current_id = base.get("id")
        new_id = self._get_map_field(map_data, "id", "map_id", "mapId")
        if new_id is not None and new_id != current_id:
            base = {}
        mapped = {
            "id": new_id,
            "name": self._get_map_field(map_data, "name", "map_name", "mapName"),
            "map_state": self._get_map_field(
                map_data, "map_state", "mapState", "state"
            ),
            "regions": map_data.get("regions"),
            "clean_info": self._get_map_field(map_data, "clean_info", "cleanInfo"),
            "total_area": self._get_map_field(map_data, "total_area", "totalArea"),
            "sub_regions": self._get_map_field(map_data, "sub_regions", "subRegions"),
            # Map-level mowing settings (DP120), as in the legacy map topic.
            "mow_param": self._get_map_field(map_data, "mow_param", "mowParam"),
        }
        for key, value in mapped.items():
            if value is not None:
                base[key] = value
        if not base:
            return None
        if "map_state" not in base:
            base["map_state"] = "unknown"
        return base

    def _get_meta_seq(self, meta: dict[str, Any], label: str, warn: bool = True) -> int:
        """解析 meta 中的 seq"""
        try:
            return int(meta.get("seq", -1))
        except (ValueError, TypeError):
            if warn:
                _LOGGER.warning("Invalid %s meta seq: %s", label, meta.get("seq"))
            return -1

    def _should_replace_pending(
        self, pending_meta: dict[str, Any] | None, seq: int, label: str
    ) -> bool:
        """是否用新的 meta 替换缓存的 pending meta"""
        if pending_meta is None:
            return True
        pending_seq = self._get_meta_seq(pending_meta, label, warn=False)
        if seq == -1:
            return pending_seq == -1
        if pending_seq == -1:
            return True
        return seq > pending_seq

    def _get_retry_delay(self, count: int) -> float:
        """获取重试延迟（秒）"""
        delays = [2.0, 5.0, 10.0, 30.0]
        if count < len(delays):
            return delays[count]
        return delays[-1]

    def _reset_map_retry(self) -> None:
        """清理地图拉取重试状态"""
        self._map_retry_meta = None
        self._map_retry_count = 0
        if self._map_retry_task and not self._map_retry_task.done():
            self._map_retry_task.cancel()
        self._map_retry_task = None

    def _reset_path_retry(self) -> None:
        """清理路径拉取重试状态"""
        self._path_retry_meta = None
        self._path_retry_count = 0
        if self._path_retry_task and not self._path_retry_task.done():
            self._path_retry_task.cancel()
        self._path_retry_task = None

    def _reset_history_path_retry(self) -> None:
        """清理历史路径拉取重试状态"""
        self._history_path_retry_meta = None
        self._history_path_retry_count = 0
        if self._history_path_retry_task and not self._history_path_retry_task.done():
            self._history_path_retry_task.cancel()
        self._history_path_retry_task = None

    def _reset_pending_meta(self) -> None:
        """清理 pending meta"""
        self._pending_map_meta = None
        self._pending_path_meta = None
        self._pending_history_path_meta = None

    def _schedule_map_retry(self, meta: dict[str, Any]) -> None:
        """安排地图拉取重试"""
        self._map_retry_meta = meta
        if self._map_retry_task and not self._map_retry_task.done():
            return
        delay = self._get_retry_delay(self._map_retry_count)
        self._map_retry_count += 1
        self._map_retry_task = self.hass.async_create_task(self._async_retry_map(delay))

    def _schedule_path_retry(self, meta: dict[str, Any]) -> None:
        """安排路径拉取重试"""
        self._path_retry_meta = meta
        if self._path_retry_task and not self._path_retry_task.done():
            return
        delay = self._get_retry_delay(self._path_retry_count)
        self._path_retry_count += 1
        self._path_retry_task = self.hass.async_create_task(
            self._async_retry_path(delay)
        )

    def _schedule_history_path_retry(self, meta: dict[str, Any]) -> None:
        """安排历史路径拉取重试"""
        self._history_path_retry_meta = meta
        if self._history_path_retry_task and not self._history_path_retry_task.done():
            return
        delay = self._get_retry_delay(self._history_path_retry_count)
        self._history_path_retry_count += 1
        self._history_path_retry_task = self.hass.async_create_task(
            self._async_retry_history_path(delay)
        )

    async def _async_retry_map(self, delay: float) -> None:
        """延迟重试地图拉取"""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._map_retry_task = None
        meta = self._map_retry_meta
        if meta:
            await self._async_handle_map_meta(meta)

    async def _async_retry_path(self, delay: float) -> None:
        """延迟重试路径拉取"""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._path_retry_task = None
        meta = self._path_retry_meta
        if meta:
            await self._async_handle_path_meta(meta)

    async def _async_retry_history_path(self, delay: float) -> None:
        """延迟重试历史路径拉取"""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._history_path_retry_task = None
        meta = self._history_path_retry_meta
        if meta:
            await self._async_handle_history_path_meta(meta)

    def _handle_map_info(self, payload: str):
        """Handle map info message."""
        try:
            map_info = json.loads(payload)
            self._update_map_info(map_info)

        except json.JSONDecodeError:
            _LOGGER.error("Failed to parse map info JSON: %s", payload[:200])
        except Exception as e:
            _LOGGER.error("Error handling map info: %s", e)

    async def _async_handle_map_meta(self, meta: dict[str, Any]) -> None:
        """Handle map meta message and fetch map data via HTTP."""
        seq = self._get_meta_seq(meta, "map")

        if seq != -1 and seq <= self._map_seq:
            return
        if seq != -1 and seq > self._map_seq:
            self._reset_map_retry()
        if seq == -1:
            now = time.monotonic()
            if (now - self._map_no_seq_last_fetch) < self._no_seq_min_interval:
                return
        if self._fetching_map:
            if self._should_replace_pending(self._pending_map_meta, seq, "map"):
                self._pending_map_meta = meta
            return

        self._fetching_map = True
        try:
            data, etag, ok, _not_modified = await self._async_fetch_json(
                meta, self._map_etag
            )
            if ok:
                if seq != -1:
                    self._map_seq = seq
                else:
                    self._map_no_seq_last_fetch = time.monotonic()
                self._reset_map_retry()
            if etag:
                self._map_etag = etag
            if data is not None:
                self._map_data = data
                map_info = self._build_map_info_from_map_data(data)
                if map_info is not None:
                    self._update_map_info(map_info)
            if not ok:
                self._schedule_map_retry(meta)
        except Exception as e:
            _LOGGER.error("Failed to fetch map data: %s", e)
            self._schedule_map_retry(meta)
        finally:
            self._fetching_map = False
            pending_meta = self._pending_map_meta
            self._pending_map_meta = None
            if pending_meta:
                pending_seq = self._get_meta_seq(pending_meta, "map", warn=False)
                if pending_seq == -1 or pending_seq > self._map_seq:
                    self.hass.async_create_task(
                        self._async_handle_map_meta(pending_meta)
                    )

    async def _async_handle_path_meta(self, meta: dict[str, Any]) -> None:
        """Handle path meta message and fetch path data via HTTP."""
        seq = self._get_meta_seq(meta, "path")

        # When a new mowing session starts, the device republishes path meta
        # with seq counted from 0 again. Without this reset, the new meta is
        # discarded by the seq <= _path_seq guard and the path stays hidden
        # until the integration is reloaded. Treat a backward seq as a reset.
        if seq != -1 and self._path_seq != -1 and seq < self._path_seq:
            _LOGGER.info(
                "Path seq went backward (%d -> %d); treating as new session",
                self._path_seq,
                seq,
            )
            self._path_seq = -1
            self._path_etag = None
        if seq != -1 and seq <= self._path_seq:
            return
        if seq != -1 and seq > self._path_seq:
            self._reset_path_retry()
        if seq == -1:
            now = time.monotonic()
            if (now - self._path_no_seq_last_fetch) < self._no_seq_min_interval:
                return
        if self._fetching_path:
            if self._should_replace_pending(self._pending_path_meta, seq, "path"):
                self._pending_path_meta = meta
            return

        self._fetching_path = True
        try:
            data, etag, ok, _not_modified = await self._async_fetch_json(
                meta, self._path_etag
            )
            if ok:
                if seq != -1:
                    self._path_seq = seq
                else:
                    self._path_no_seq_last_fetch = time.monotonic()
                self._reset_path_retry()
            if etag:
                self._path_etag = etag
            if data is not None:
                self._path_data = data
                for callback in tuple(self.path_callbacks):
                    self.hass.async_create_task(callback(data))
            if not ok:
                self._schedule_path_retry(meta)
        except Exception as e:
            _LOGGER.error("Failed to fetch path data: %s", e)
            self._schedule_path_retry(meta)
        finally:
            self._fetching_path = False
            pending_meta = self._pending_path_meta
            self._pending_path_meta = None
            if pending_meta:
                pending_seq = self._get_meta_seq(pending_meta, "path", warn=False)
                if pending_seq == -1 or pending_seq > self._path_seq:
                    self.hass.async_create_task(
                        self._async_handle_path_meta(pending_meta)
                    )

    async def _async_handle_history_path_meta(self, meta: dict[str, Any]) -> None:
        """Handle history path meta message and fetch history path data via HTTP."""
        seq = self._get_meta_seq(meta, "history path")

        # Same session-reset handling as _async_handle_path_meta: a new mowing
        # session republishes meta with a seq starting from 0, which would
        # otherwise be dropped by the seq guard.
        if seq != -1 and self._history_path_seq != -1 and seq < self._history_path_seq:
            _LOGGER.info(
                "History path seq went backward (%d -> %d); treating as new session",
                self._history_path_seq,
                seq,
            )
            self._history_path_seq = -1
            self._history_path_etag = None
        if seq != -1 and seq <= self._history_path_seq:
            return
        if seq != -1 and seq > self._history_path_seq:
            self._reset_history_path_retry()
        if seq == -1:
            now = time.monotonic()
            if (now - self._history_path_no_seq_last_fetch) < self._no_seq_min_interval:
                return
        if self._fetching_history_path:
            if self._should_replace_pending(
                self._pending_history_path_meta, seq, "history path"
            ):
                self._pending_history_path_meta = meta
            return

        self._fetching_history_path = True
        try:
            data, etag, ok, _not_modified = await self._async_fetch_json(
                meta, self._history_path_etag
            )
            if ok:
                if seq != -1:
                    self._history_path_seq = seq
                else:
                    self._history_path_no_seq_last_fetch = time.monotonic()
                self._reset_history_path_retry()
            if etag:
                self._history_path_etag = etag
            if data is not None:
                self._history_path_data = data
                for callback in tuple(self.history_path_callbacks):
                    self.hass.async_create_task(callback(data))
            if not ok:
                self._schedule_history_path_retry(meta)
        except Exception as e:
            _LOGGER.error("Failed to fetch history path data: %s", e)
            self._schedule_history_path_retry(meta)
        finally:
            self._fetching_history_path = False
            pending_meta = self._pending_history_path_meta
            self._pending_history_path_meta = None
            if pending_meta:
                pending_seq = self._get_meta_seq(
                    pending_meta, "history path", warn=False
                )
                if pending_seq == -1 or pending_seq > self._history_path_seq:
                    self.hass.async_create_task(
                        self._async_handle_history_path_meta(pending_meta)
                    )

    async def _async_fetch_json(
        self,
        meta: dict[str, Any],
        etag: str | None,
    ) -> tuple[dict[str, Any] | None, str | None, bool, bool]:
        """Fetch JSON data via HTTP using meta info."""
        http_port = meta.get("http_port")
        http_path = meta.get("http_path")
        token = meta.get("token")
        if not http_port or not http_path or not token:
            _LOGGER.warning("Incomplete meta for HTTP fetch: %s", meta)
            return None, etag, False, False

        url = f"http://{self.host}:{http_port}{http_path}"
        headers = {"Authorization": f"Bearer {token}"}
        if etag:
            headers["If-None-Match"] = etag

        session = async_get_clientsession(self.hass)
        async with session.get(url, headers=headers, timeout=10) as resp:
            if resp.status == 304:
                return None, etag, True, True
            if resp.status >= 400:
                _LOGGER.error("HTTP fetch failed: %s status=%d", url, resp.status)
                return None, etag, False, False
            new_etag = resp.headers.get("ETag") or etag
            raw = await resp.read()
            # 手动处理 gzip 压缩：协议要求 Content-Encoding: gzip
            if raw[:2] == b"\x1f\x8b":
                raw = await self.hass.async_add_executor_job(gzip.decompress, raw)
            text = raw.decode("utf-8")
            data = json.loads(text)
            return data, new_etag, True, False

    async def _async_update_device_model(self, model_name: str):
        """异步更新设备注册表中的模型信息."""
        try:
            device_registry = dr.async_get(self.hass)
            device_identifier = ("TerraMowLawnMower", self.basic_data.stable_id)
            entry_id = self.basic_data.config_entry_id

            # 查找设备并更新模型信息
            device_entry = (
                async_get_entry_device(self.hass, entry_id, device_identifier)
                if entry_id is not None
                else None
            )
            if device_entry:
                device_registry.async_update_device(device_entry.id, model=model_name)
                _LOGGER.info("Device registry updated with new model: %s", model_name)
            else:
                _LOGGER.warning("Device not found in registry for update")
        except Exception as e:
            _LOGGER.error("Error updating device registry: %s", e)

    def _handle_model_name(self, payload: str):
        """Handle device model name message."""
        try:
            # payload 直接是型号名称字符串
            model_name = payload.strip()
            if model_name:
                old_model = self.device_model
                self.device_model = model_name
                _LOGGER.info("Device model updated: %s -> %s", old_model, model_name)

                # 使用 hass.add_job 调度异步设备注册表更新操作到主事件循环
                self.hass.add_job(self._async_update_device_model, model_name)

                # 触发实体状态更新
                self.schedule_update_ha_state()
            else:
                _LOGGER.warning("Received empty model name, keeping default")
        except Exception as e:
            _LOGGER.error("Error handling model name: %s", e)

    @property
    def map_info(self) -> dict:
        """Get current map info."""
        return self._map_info

    @property
    def map_data(self) -> dict:
        """Get HTTP-fetched map data."""
        return self._map_data

    @property
    def path_data(self) -> dict:
        """Get HTTP-fetched path data."""
        return self._path_data

    @property
    def history_path_data(self) -> dict:
        """Get HTTP-fetched history path data."""
        return self._history_path_data

    @property
    def pose(self) -> dict:
        """Get current pose data."""
        return self._pose

    @property
    def global_params(self) -> dict:
        """Get current global parameters from dp_155."""
        return self._global_params

    @property
    def map_status(self) -> dict:
        """Get current map status from dp_117."""
        return self._map_status

    @property
    def current_work_data(self) -> dict:
        """Get current work data from dp_113."""
        return self._current_work_data

    @property
    def work_mode(self) -> dict:
        """Get current work mode from dp_154."""
        return self._work_mode

    @property
    def statistics_data(self) -> dict:
        """Get statistics data from dp_124."""
        return self._statistics_data

    @property
    def base_station_time(self) -> dict:
        """Get base station time from dp_125."""
        return self._base_station_time

    @property
    def blade_time(self) -> dict:
        """Get blade time from dp_126."""
        return self._blade_time

    @property
    def schedule_data(self) -> dict:
        """Get schedule data from dp_138."""
        return self._schedule_data

    @property
    def battery_status(self) -> dict:
        """Get current battery status from dp_108."""
        return self._battery_status

    @property
    def battery_status_fresh(self) -> bool:
        """本次连接是否已经收到新的电池状态报告。"""
        return self._battery_status_fresh

    @property
    def compatibility_status(self) -> str:
        """Return current compatibility status."""
        return self.basic_data.compatibility_status

    @property
    def compatibility_message(self) -> str:
        """Return current compatibility message."""
        return self.basic_data.get_compatibility_message()

    @property
    def firmware_version_info(self) -> dict:
        """Return firmware version information."""
        return self.basic_data.firmware_version or {}

    def publish_data_point(self, dp_id: int, data: dict):
        """Publish data to a specific data point."""
        topic = f"data_point/{dp_id}/app"
        _LOGGER.info(f"Publishing data to topic {topic}: {data}")
        payload = json.dumps(data)
        if self.mqtt_client:
            return self.mqtt_client.publish(topic, payload)
        else:
            _LOGGER.error("MQTT client is not initialized")

    def get_cmd_seq(self):
        """Generate a new command sequence number."""
        with self._seq_lock:
            self.cmd_seq = (self.cmd_seq + 1) & 0xFFFFFFFF
            return self.cmd_seq

    @property
    def extra_state_attributes(self) -> dict:
        """保留任务返回原因，并展示当前故障，供自动化判断是否需要人工处理。"""
        reason = self.back_to_station_reason
        return {
            "back_to_station_reason": reason.value if reason is not None else None,
            "active_faults": list((self.feedback.active_errors or {}).values()),
        }

    async def async_start_mowing(self) -> None:
        """按当前任务选择启动或恢复，并把设备的拒绝反馈给服务调用方。"""
        if self.mission in self._get_mow_missions():
            if (
                self.sub_mission == SubMission.SUB_MISSION_FLEXIBLE_STATION_WAIT
                or self.mission_state == MissionState.MISSION_STATE_PAUSE
            ):
                await self.feedback.async_send_command(106, {})
            elif self.mission_state != MissionState.MISSION_STATE_RUNNING:
                from homeassistant.exceptions import ServiceValidationError

                raise ServiceValidationError(
                    "TerraMow cannot resume the current mission"
                )
            # 已在割草时保持幂等，不发送重复启动。
            return
        await self.feedback.async_send_command(
            103,
            {
                "mode": "START_MODE_GLOBAL_CLEAN",
                "global_clean": {"restart": False},
            },
        )

    async def async_pause(self) -> None:
        """暂停运行中的任务，等待设备确认；已暂停时保持幂等。"""
        if self.mission_state == MissionState.MISSION_STATE_RUNNING:
            if self.sub_mission != SubMission.SUB_MISSION_FLEXIBLE_STATION_WAIT:
                await self.feedback.async_send_command(105, {})

    async def async_dock(self) -> None:
        """回基站或恢复回充，使用与割草相同的回复确认机制。"""
        if self.mission in self._get_recharge_missions():
            if self.mission_state == MissionState.MISSION_STATE_PAUSE:
                await self.feedback.async_send_command(106, {})
            return
        await self.feedback.async_send_command(103, {"mode": "START_MODE_RETURN"})

    def _confirm_counter_reset(self, dp_id: int, data: Any) -> None:
        """Complete a pending reset once the counter reports zero."""
        waiter = self._counter_reset_waiters.get(dp_id)
        if (
            waiter is not None
            and not waiter.done()
            and isinstance(data, dict)
            and data.get("int_value") == 0
        ):
            waiter.set_result(None)

    async def async_reset_counter(self, dp_id: int) -> None:
        """Reset a maintenance counter and wait until the mower reports zero.

        dp_125 and dp_126 have no command reply (no seq/ret): the device resets
        its counter when it receives zero and then reports the new value. That
        report is the confirmation; without it within the reply timeout the
        reset counts as failed.
        """
        from homeassistant.exceptions import HomeAssistantError

        from .feedback import COMMAND_REPLY_TIMEOUT

        client = self.mqtt_client
        if client is None or not client.is_connected():
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_connected"
            )
        waiter: asyncio.Future[None] = self.hass.loop.create_future()
        self._counter_reset_waiters[dp_id] = waiter
        try:
            info = self.publish_data_point(dp_id, {"int_value": 0})
            if info is None or info.rc != 0:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="not_connected"
                )
            try:
                await asyncio.wait_for(waiter, COMMAND_REPLY_TIMEOUT)
            except TimeoutError as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="reset_not_confirmed",
                ) from err
        finally:
            if self._counter_reset_waiters.get(dp_id) is waiter:
                del self._counter_reset_waiters[dp_id]
            if not waiter.done():
                waiter.cancel()

    async def async_reset_blade_time(self) -> None:
        """Reset the blade usage counter (dp_126)."""
        await self.async_reset_counter(BLADE_TIME_DP)

    async def async_reset_base_station_time(self) -> None:
        """Reset the base station usage counter (dp_125)."""
        await self.async_reset_counter(BASE_STATION_TIME_DP)

    @property
    def zone_ids(self) -> set[int]:
        """IDs of the zones (sub-regions) on the current map."""
        ids: set[int] = set()
        for region in self._map_info.get("regions") or []:
            if not isinstance(region, dict):
                continue
            for zone in region.get("sub_regions") or []:
                if isinstance(zone, dict) and isinstance(zone.get("id"), int):
                    ids.add(zone["id"])
        return ids

    async def async_start_select_region(self, region_ids: list[int]) -> None:
        """Start mowing the given zones, after checking them against the map.

        Uses the same dp_103 command as the zone select, with every ID in one
        request, and waits for the device to confirm it.
        """
        from homeassistant.exceptions import ServiceValidationError

        known = self.zone_ids
        if not known:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_zones"
            )
        unknown = sorted(set(region_ids) - known)
        if unknown:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_zones",
                translation_placeholders={
                    "zone_ids": ", ".join(str(zone_id) for zone_id in unknown)
                },
            )
        await self.feedback.async_send_command(
            103,
            {
                "mode": "START_MODE_SELECT_REGION_CLEAN",
                "select_region_clean": {"region_ids": list(dict.fromkeys(region_ids))},
            },
        )

    async def async_will_remove_from_hass(self):
        """卸载时先封闭预测采样，再完成连接与日程历史收尾。"""
        # 先关闭预测采样，已排队的报告也不能在保存期间重开定时器。
        try:
            await self.wear_history.async_close()
        finally:
            _LOGGER.info("Stopping MQTT client")
            self.feedback.disconnected()
            self.schedule.reset_connection()
            self._reset_map_retry()
            self._reset_path_retry()
            self._reset_history_path_retry()
            self._reset_pending_meta()
            task = self._mqtt_task
            self._mqtt_task = None
            if task is not None:
                # 取消后等待连接关闭，释放待处理操作和套接字，
                # 避免重载/重配置残留半开连接或仍在重连的任务。
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await self.schedule.history.async_flush()

    def _request_compatibility_info(self):
        """Request version compatibility information."""
        try:
            _LOGGER.info("Requesting version compatibility information")
            # 发送空的请求来获取兼容性信息
            request_data = {"seq": self.get_cmd_seq()}
            self.publish_data_point(COMPATIBILITY_INFO_DP, request_data)
        except Exception as e:
            _LOGGER.error("Failed to request version compatibility information: %s", e)
