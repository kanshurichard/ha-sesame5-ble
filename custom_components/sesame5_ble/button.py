# Copyright (c) 2026 kanshurichard
# Portions based on ha-sesame-ble (Copyright (c) 2026 ngoc-minh-do) and gomalock (Copyright (c) 2026 meronepy).
# Licensed under the MIT License. See LICENSE and NOTICE in the repository root for details.

"""Button entity for Sesame Bot (Bot 2 / Bot 3) BLE integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import BOT_MODELS, CONF_MODEL_ID
from .coordinator import Sesame5Coordinator
from .helpers import get_device_info

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    Sesame5ConfigEntry = ConfigEntry[Sesame5Coordinator]
else:
    Sesame5ConfigEntry = Any

LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: Sesame5ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Sesame Bot button platform."""
    coordinator: Sesame5Coordinator = entry.runtime_data
    model_id = entry.data.get(CONF_MODEL_ID)
    if model_id is not None and model_id not in BOT_MODELS:
        LOGGER.debug(
            "[%s] Device (model %s) is not a Bot, skipping button entity",
            entry.title,
            model_id,
        )
        return

    async_add_entities([Sesame5BleBotButton(coordinator, entry)])


class Sesame5BleBotButton(CoordinatorEntity[Sesame5Coordinator], ButtonEntity):
    """Representation of a Sesame Bot click button.

    Runs the Bot's pre-programmed script slot 0. To run a different slot
    (0-9), call the `sesame5_ble.click` service with the `index` field.
    """

    _attr_has_entity_name = True
    _attr_name = None  # Primary device entity inherits device name

    def __init__(
        self,
        coordinator: Sesame5Coordinator,
        entry: Sesame5ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_click"
        self._attr_device_info = get_device_info(coordinator, entry)

    async def async_press(self) -> None:
        """Run the Bot's script slot 0."""
        await self.coordinator.click()
