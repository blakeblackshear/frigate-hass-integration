"""Test the frigate translations."""

from __future__ import annotations

from typing import Any

import pytest

import custom_components.frigate as frigate
from custom_components.frigate import _load_object_translations, get_object_name
from custom_components.frigate.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, translation

from . import (
    TEST_BINARY_SENSOR_FRONT_DOOR_ALL_OCCUPANCY_ENTITY_ID,
    TEST_BINARY_SENSOR_FRONT_DOOR_PERSON_OCCUPANCY_ENTITY_ID,
    TEST_SENSOR_FRONT_DOOR_PERSON_ENTITY_ID,
    TEST_SWITCH_FRONT_DOOR_DETECT_ENTITY_ID,
    setup_mock_frigate_config_entry,
)


def test_load_object_translations() -> None:
    """Test loading the English object name translations."""
    translations = _load_object_translations("en")

    assert translations["person"] == "Person"
    assert translations["traffic_light"] == "Traffic light"
    assert translations["all"] == "All"


def test_load_object_translations_language() -> None:
    """Test loading the object name translations of a language."""
    translations = _load_object_translations("zh-Hans")

    assert translations["person"] == "人员"
    assert translations["traffic_light"] == "交通灯"


def test_load_object_translations_unknown_language() -> None:
    """Test falling back to English for languages without object translations."""
    translations = _load_object_translations("zh-Hant")

    assert translations["person"] == "Person"


def test_load_object_translations_invalid_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Test that unreadable or unexpected translation files are ignored."""
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    (tmp_path / "list.json").write_text('["person"]', encoding="utf-8")
    (tmp_path / "mixed.json").write_text(
        '{"person": "Person", "count": 1}', encoding="utf-8"
    )
    monkeypatch.setattr(frigate, "OBJECT_TRANSLATIONS_DIR", tmp_path)

    assert _load_object_translations("bad") == {}
    assert _load_object_translations("list") == {}
    assert _load_object_translations("mixed") == {"person": "Person"}


def test_get_object_name() -> None:
    """Test resolving a tracked object name."""
    assert get_object_name({"person": "Human"}, "person") == "Human"
    assert get_object_name({}, "traffic_light") == "Traffic Light"


async def test_entity_names_are_translated(hass: HomeAssistant) -> None:
    """Test that entity names are translated, but entity IDs are not."""
    hass.config.language = "zh-Hans"
    await setup_mock_frigate_config_entry(hass)

    entity_state = hass.states.get(TEST_SENSOR_FRONT_DOOR_PERSON_ENTITY_ID)
    assert entity_state
    assert entity_state.name == "Front Doorbell 人员的数量"

    entity_state = hass.states.get(
        TEST_BINARY_SENSOR_FRONT_DOOR_PERSON_OCCUPANCY_ENTITY_ID
    )
    assert entity_state
    assert entity_state.name == "Front Doorbell 是否有人员"

    entity_state = hass.states.get(
        TEST_BINARY_SENSOR_FRONT_DOOR_ALL_OCCUPANCY_ENTITY_ID
    )
    assert entity_state
    assert entity_state.name == "Front Doorbell 是否有目标"

    entity_state = hass.states.get(TEST_SWITCH_FRONT_DOOR_DETECT_ENTITY_ID)
    assert entity_state
    assert entity_state.name == "Front Doorbell 目标检测"


async def test_all_entity_names_are_translated(hass: HomeAssistant) -> None:
    """Verify every non-camera entity resolves a translated name."""
    config_entry = await setup_mock_frigate_config_entry(hass)

    entity_registry = er.async_get(hass)
    for entry in er.async_entries_for_config_entry(
        entity_registry, config_entry.entry_id
    ):
        # Cameras are named after their device and have no separate name.
        if entry.domain == "camera":
            continue
        assert entry.original_name, f"{entry.entity_id} has no name"


async def test_entity_translations(hass: HomeAssistant) -> None:
    """Test the entity translation files."""
    translations = await translation.async_get_translations(
        hass, "en", "entity", {DOMAIN}
    )
    assert (
        translations[f"component.{DOMAIN}.entity.sensor.object_count.name"]
        == "{object} count"
    )
    assert translations[f"component.{DOMAIN}.entity.switch.detect.name"] == "Detect"
    assert translations[f"component.{DOMAIN}.entity.select.profile.name"] == "Profile"
    assert (
        translations[f"component.{DOMAIN}.entity.sensor.status.state.running"]
        == "Running"
    )

    translations = await translation.async_get_translations(
        hass, "zh-Hans", "entity", {DOMAIN}
    )
    assert (
        translations[f"component.{DOMAIN}.entity.sensor.object_count.name"]
        == "{object}的数量"
    )
    assert (
        translations[f"component.{DOMAIN}.entity.sensor.status.state.running"]
        == "运行中"
    )
    assert (
        translations[f"component.{DOMAIN}.entity.binary_sensor.occupancy.state.on"]
        == "是"
    )
    assert (
        translations[f"component.{DOMAIN}.entity.binary_sensor.occupancy_all.name"]
        == "是否有目标"
    )
    assert translations[f"component.{DOMAIN}.entity.select.profile.state.none"] == (
        "基础配置"
    )
