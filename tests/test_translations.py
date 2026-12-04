"""校验全部语言的文案结构、占位符及 HA 实际加载的修复提示。

依赖项目 pytest/HA fixtures；运行 scripts/test -q tests/test_translations.py。
使用本地翻译文件和 HA 翻译加载器，不请求网络。结构一致不代表母语质量已审定。
N passed 且退出码 0 表示收集用例均通过；用 -x -vv 定位 locale、文案键或占位符。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from homeassistant.helpers.translation import async_get_translations

TRANSLATIONS_DIR = (
    Path(__file__).parents[1] / "custom_components" / "terramow" / "translations"
)
PLACEHOLDER_PATTERN = re.compile(r"\{[^}]+\}|%[a-zA-Z]")
EXPECTED_LOCALES = set(
    "cs da de en es fi fr hr hu it lt nl nn pl sk sl sv zh-CN zh-Hans".split()
)


def _leaf_values(value: Any, path: tuple[str, ...] = ()) -> dict[tuple[str, ...], str]:
    """返回嵌套文案对象中的叶子值，便于比较键集合和占位符。"""
    if isinstance(value, dict):
        result: dict[tuple[str, ...], str] = {}
        for key, child in value.items():
            result.update(_leaf_values(child, (*path, key)))
        return result
    if isinstance(value, str):
        return {path: value}
    raise AssertionError(f"Unexpected translation value at {'.'.join(path)}")


def test_all_translation_files_match_english_keys_and_placeholders() -> None:
    """所有语言必须覆盖同一组文案键，并保留格式化占位符。"""
    english = json.loads((TRANSLATIONS_DIR / "en.json").read_text())
    english_values = _leaf_values(english)
    translation_files = sorted(TRANSLATIONS_DIR.glob("*.json"))
    assert EXPECTED_LOCALES == {path.stem for path in translation_files}

    for translation_file in translation_files:
        values = _leaf_values(json.loads(translation_file.read_text()))
        assert set(values) == set(english_values), translation_file.name
        assert all(value.strip() for value in values.values()), translation_file.name
        for path, english_value in english_values.items():
            assert set(PLACEHOLDER_PATTERN.findall(values[path])) == set(
                PLACEHOLDER_PATTERN.findall(english_value)
            ), f"{translation_file.name}: {'.'.join(path)}"


def test_english_entity_terms_match_translation_source() -> None:
    """英文实体源文案与英文翻译必须保持同一套术语。"""
    strings = json.loads((TRANSLATIONS_DIR.parent / "strings.json").read_text())
    english = json.loads((TRANSLATIONS_DIR / "en.json").read_text())

    source_terms = _leaf_values(strings["entity"])
    english_terms = _leaf_values(english["entity"])
    for path, value in source_terms.items():
        assert english_terms[path] == value, ".".join(path)


ISSUE_KEYS = {
    "firmware_upgrade_required",
    "firmware_incompatible",
    "firmware_integration_update_recommended",
    "blade_maintenance_due",
    "base_station_maintenance_due",
}


def test_issue_source_matches_english_and_all_locales() -> None:
    """五组提示的英文源完全一致，其余语言必须提供本地译文。"""
    source = json.loads((TRANSLATIONS_DIR.parent / "strings.json").read_text())[
        "issues"
    ]
    english = json.loads((TRANSLATIONS_DIR / "en.json").read_text())["issues"]
    assert set(source) == ISSUE_KEYS
    assert source == english
    for locale in EXPECTED_LOCALES:
        issues = json.loads((TRANSLATIONS_DIR / f"{locale}.json").read_text())["issues"]
        assert set(issues) == ISSUE_KEYS
        for key in ISSUE_KEYS:
            assert set(issues[key]) == {"title", "description"}
            if locale != "en":
                assert issues[key]["description"] != english[key]["description"]
    assert (TRANSLATIONS_DIR / "zh-CN.json").is_symlink()


@pytest.mark.parametrize("locale", sorted(EXPECTED_LOCALES))
async def test_ha_loads_localized_issues(hass, locale) -> None:
    """使用 HA 实际加载所有语言，五条提示标题和描述均须匹配本地文件，拒绝英文回退。"""
    expected = json.loads((TRANSLATIONS_DIR / f"{locale}.json").read_text())["issues"]
    translations = await async_get_translations(hass, locale, "issues", {"terramow"})
    for key in ISSUE_KEYS:
        for field in ("title", "description"):
            assert (
                translations[f"component.terramow.issues.{key}.{field}"]
                == expected[key][field]
            )
