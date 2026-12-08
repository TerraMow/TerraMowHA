"""在 HA 事件循环中同步条目级修复提示，不保存重复的告警状态。"""

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import (
    BASE_STATION_MAINTENANCE_CYCLE_MINUTES,
    BASE_STATION_TIME_DP,
    BLADE_MAINTENANCE_CYCLE_MINUTES,
    BLADE_TIME_DP,
    DOMAIN,
    CompatibilityStatus,
)

_COMPATIBILITY_ISSUES = {
    CompatibilityStatus.UPGRADE_REQUIRED: (
        ir.IssueSeverity.ERROR,
        "firmware_upgrade_required",
    ),
    CompatibilityStatus.INCOMPATIBLE: (
        ir.IssueSeverity.ERROR,
        "firmware_incompatible",
    ),
    CompatibilityStatus.DOWNGRADE_RECOMMENDED: (
        ir.IssueSeverity.WARNING,
        "firmware_integration_update_recommended",
    ),
}
_MAINTENANCE_ISSUES = {
    BLADE_TIME_DP: ("blade_maintenance", BLADE_MAINTENANCE_CYCLE_MINUTES),
    BASE_STATION_TIME_DP: (
        "base_station_maintenance",
        BASE_STATION_MAINTENANCE_CYCLE_MINUTES,
    ),
}


@callback
def async_update_compatibility_issue(
    hass: HomeAssistant, entry_id: str, status: str, *, device_name: str
) -> None:
    """消费既有检查器结果；同一条目固定 ID 使严重级别和文案原位更新。"""
    issue_id = f"firmware_compatibility_{entry_id}"
    if status == CompatibilityStatus.COMPATIBLE:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    severity, translation_key = _COMPATIBILITY_ISSUES[status]
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=severity,
        translation_key=translation_key,
        translation_placeholders={"device_name": device_name},
    )


@callback
def async_update_maintenance_issue(
    hass: HomeAssistant,
    entry_id: str,
    *,
    dp_id: int,
    used_minutes: int,
    device_name: str,
) -> None:
    """同步已经校验的非负分钟数；达到周期告警，设备报告低值才解除。"""
    kind, cycle_minutes = _MAINTENANCE_ISSUES[dp_id]
    issue_id = f"{kind}_{entry_id}"
    if used_minutes < cycle_minutes:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=f"{kind}_due",
        translation_placeholders={
            "device_name": device_name,
            "used_minutes": str(used_minutes),
            "cycle_minutes": str(cycle_minutes),
        },
    )


@callback
def async_delete_entry_issues(hass: HomeAssistant, entry_id: str) -> None:
    """成功卸载后幂等清理本条目的三种提示，不影响其他条目。"""
    for kind in (
        "firmware_compatibility",
        "blade_maintenance",
        "base_station_maintenance",
    ):
        ir.async_delete_issue(hass, DOMAIN, f"{kind}_{entry_id}")
