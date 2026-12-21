# Copyright (c) 2026 kanshurichard
# Portions based on ha-sesame-ble (Copyright (c) 2026 ngoc-minh-do) and gomalock (Copyright (c) 2026 meronepy).
# Licensed under the MIT License. See LICENSE and NOTICE in the repository root for details.

"""Button entities for Sesame 5 BLE integration."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MODEL_ID, TOUCH_MODELS
from .coordinator import Sesame5Coordinator
from .helpers import get_device_info

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    Sesame5ConfigEntry = ConfigEntry[Sesame5Coordinator]
else:
    Sesame5ConfigEntry = Any


async def async_setup_entry(
    hass: HomeAssistant,
    entry: Sesame5ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up button entities for Sesame 5 BLE locks."""
    coordinator = entry.runtime_data
    model_id = entry.data.get(CONF_MODEL_ID)
    is_keypad = coordinator.device.is_keypad or (model_id is not None and model_id in TOUCH_MODELS)
    if is_keypad:
        return

    async_add_entities([Sesame5SyncTimeButton(coordinator, entry)])


class Sesame5SyncTimeButton(CoordinatorEntity[Sesame5Coordinator], ButtonEntity):
    """Button entity to manually synchronize the Sesame lock RTC clock."""

    _attr_has_entity_name = True
    _attr_translation_key = "sync_time"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_sync_time"
        self._attr_device_info = get_device_info(coordinator, entry)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose clock offset and sync metadata for diagnostics."""
        attrs: dict[str, Any] = {
            "fallback_interval_days": self.coordinator.time_sync_interval_days,
        }
        data = self.coordinator.data
        if data is None:
            return attrs
        if data.clock_offset is not None:
            attrs["clock_offset_seconds"] = round(data.clock_offset, 2)
        if data.last_time_check is not None:
            attrs["last_time_check"] = datetime.fromtimestamp(
                data.last_time_check, tz=timezone.utc
            ).isoformat()
        if data.last_time_sync is not None:
            attrs["last_time_sync"] = datetime.fromtimestamp(
                data.last_time_sync, tz=timezone.utc
            ).isoformat()
        if data.last_sync_previous_offset is not None:
            attrs["last_sync_previous_offset_seconds"] = round(data.last_sync_previous_offset, 2)
        if data.last_sync_reason is not None:
            attrs["last_sync_reason"] = data.last_sync_reason
        return attrs

    async def async_press(self) -> None:
        """Send current HA UTC Unix timestamp to the lock."""
        await self.coordinator.async_sync_time(reason="button")
