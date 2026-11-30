"""Tests frigate diagnostics."""

from typing import Any

from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from custom_components.frigate.diagnostics import get_redacted_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from . import TEST_CONFIG, TEST_STATS, setup_mock_frigate_config_entry


async def test_diagnostics(hass: HomeAssistant, hass_client: Any) -> None:
    """Test the diagnostics."""
    config_entry: ConfigEntry = await setup_mock_frigate_config_entry(hass)
    diagnostics = await get_diagnostics_for_config_entry(
        hass, hass_client, config_entry
    )

    assert diagnostics["frigate_config"] == get_redacted_data(TEST_CONFIG)
    assert diagnostics["frigate_stats"] == get_redacted_data(TEST_STATS)
