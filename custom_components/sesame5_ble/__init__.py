# Copyright (c) 2026 kanshurichard
# Portions based on ha-sesame-ble (Copyright (c) 2026 ngoc-minh-do) and gomalock (Copyright (c) 2026 meronepy).
# Licensed under the MIT License. See LICENSE and NOTICE in the repository root for details.

"""The Sesame 5 BLE integration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.const import ATTR_ENTITY_ID, CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.helpers.service import async_register_admin_service

try:
    from homeassistant.core import CoreState
except ImportError:
    CoreState = None  # type: ignore[misc, assignment]

try:
    from homeassistant.core import SupportsResponse

    SUPPORTS_RESPONSE_OPTIONAL = SupportsResponse.OPTIONAL
except ImportError:
    SUPPORTS_RESPONSE_OPTIONAL = None

from .const import (
    ATTR_DURATION,
    ATTR_INDEX,
    ATTR_NAME,
    ATTR_ONE_TIME,
    ATTR_PASSCODE,
    BOT_MODELS,
    BOT_SCRIPT_INDEX_MAX,
    BOT_SCRIPT_INDEX_MIN,
    CONF_HISTORY_TAG,
    CONF_MODEL_ID,
    CONF_SECRET_KEY,
    DEFAULT_HISTORY_TAG,
    DOMAIN,
    SERVICE_ADD_PASSCODE,
    SERVICE_CLICK,
    SERVICE_DELETE_PASSCODE,
    SERVICE_GET_PASSCODES,
    TOUCH_MODELS,
)
from .coordinator import Sesame5Coordinator
from .device import Sesame5Device

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    Sesame5ConfigEntry = ConfigEntry[Sesame5Coordinator]
else:
    Sesame5ConfigEntry = Any

LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.LOCK,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
]


def _get_entry_platforms(entry: ConfigEntry) -> list[Platform]:
    """Return platforms to setup for a given config entry."""
    model_id = entry.data.get(CONF_MODEL_ID)
    if model_id is not None and model_id in TOUCH_MODELS:
        return [Platform.SENSOR, Platform.BINARY_SENSOR]
    if model_id is not None and model_id in BOT_MODELS:
        return [Platform.BUTTON, Platform.SENSOR, Platform.BINARY_SENSOR]
    return PLATFORMS


def _resolve_device_ids(hass: HomeAssistant, raw_device_id: Any, entity_ids: Any) -> list[str]:
    """Resolve a device_id field (str or list) plus entity_id target(s) into a deduped device id list."""
    device_ids: list[str] = []
    if raw_device_id:
        if isinstance(raw_device_id, (list, tuple, set)):
            device_ids.extend(str(d) for d in raw_device_id if d)
        else:
            device_ids.append(str(raw_device_id))

    if entity_ids:
        ent_reg = er.async_get(hass)
        for entity_id in entity_ids:
            entity_entry = ent_reg.async_get(entity_id)
            if entity_entry and entity_entry.device_id:
                device_ids.append(entity_entry.device_id)

    seen: set[str] = set()
    unique: list[str] = []
    for device_id in device_ids:
        if device_id not in seen:
            seen.add(device_id)
            unique.append(device_id)
    return unique


def _get_coordinators_from_call(hass: HomeAssistant, call: ServiceCall) -> list[Sesame5Coordinator]:
    """Extract target keypad Sesame5Coordinator instances from service call targets."""
    target_coordinators: list[Sesame5Coordinator] = []
    seen_addresses: set[str] = set()
    matched_non_keypad = False

    def _add_if_keypad(coord: Sesame5Coordinator) -> None:
        nonlocal matched_non_keypad
        if not coord.device.is_keypad:
            matched_non_keypad = True
            return
        key = coord.address.upper()
        if key not in seen_addresses:
            seen_addresses.add(key)
            target_coordinators.append(coord)

    raw_device_id = call.data.get("device_id")
    raw_address = call.data.get("address")
    entity_ids = call.data.get(ATTR_ENTITY_ID)
    address = str(raw_address).strip().lower() if raw_address else ""

    if address:
        for entry in hass.config_entries.async_entries(DOMAIN):
            if hasattr(entry, "runtime_data") and entry.runtime_data:
                coord = entry.runtime_data
                if coord.address.strip().lower() == address:
                    _add_if_keypad(coord)
        if not target_coordinators and matched_non_keypad:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="target_not_keypad",
            )
        return target_coordinators

    device_ids = _resolve_device_ids(hass, raw_device_id, entity_ids)
    if device_ids:
        dev_reg = dr.async_get(hass)
        for device_id in device_ids:
            device_entry = dev_reg.async_get(device_id)
            if device_entry:
                for config_entry_id in device_entry.config_entries:
                    entry = hass.config_entries.async_get_entry(config_entry_id)
                    if entry and entry.domain == DOMAIN and hasattr(entry, "runtime_data") and entry.runtime_data:
                        _add_if_keypad(entry.runtime_data)
        if not target_coordinators and matched_non_keypad:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="target_not_keypad",
            )
        return target_coordinators

    # Fallback: auto-select only when exactly one keypad exists
    keypad_coords: list[Sesame5Coordinator] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if hasattr(entry, "runtime_data") and entry.runtime_data:
            coord = entry.runtime_data
            if coord.device.is_keypad:
                keypad_coords.append(coord)

    if len(keypad_coords) == 1:
        return keypad_coords
    if len(keypad_coords) > 1:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="multiple_keypads_unspecified",
        )
    return []


def _get_bot_coordinators_from_call(hass: HomeAssistant, call: ServiceCall) -> list[Sesame5Coordinator]:
    """Extract target Bot Sesame5Coordinator instances from service call targets."""
    target_coordinators: list[Sesame5Coordinator] = []
    seen_addresses: set[str] = set()
    matched_non_bot = False

    def _add_if_bot(coord: Sesame5Coordinator) -> None:
        nonlocal matched_non_bot
        if not coord.device.is_bot:
            matched_non_bot = True
            return
        key = coord.address.upper()
        if key not in seen_addresses:
            seen_addresses.add(key)
            target_coordinators.append(coord)

    raw_device_id = call.data.get("device_id")
    raw_address = call.data.get("address")
    entity_ids = call.data.get(ATTR_ENTITY_ID)
    address = str(raw_address).strip().lower() if raw_address else ""

    if address:
        for entry in hass.config_entries.async_entries(DOMAIN):
            if hasattr(entry, "runtime_data") and entry.runtime_data:
                coord = entry.runtime_data
                if coord.address.strip().lower() == address:
                    _add_if_bot(coord)
        if not target_coordinators and matched_non_bot:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="target_not_bot",
            )
        return target_coordinators

    device_ids = _resolve_device_ids(hass, raw_device_id, entity_ids)
    if device_ids:
        dev_reg = dr.async_get(hass)
        for device_id in device_ids:
            device_entry = dev_reg.async_get(device_id)
            if device_entry:
                for config_entry_id in device_entry.config_entries:
                    entry = hass.config_entries.async_get_entry(config_entry_id)
                    if entry and entry.domain == DOMAIN and hasattr(entry, "runtime_data") and entry.runtime_data:
                        _add_if_bot(entry.runtime_data)
        if not target_coordinators and matched_non_bot:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="target_not_bot",
            )
        return target_coordinators

    # Fallback: auto-select only when exactly one Bot exists
    bot_coords: list[Sesame5Coordinator] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if hasattr(entry, "runtime_data") and entry.runtime_data:
            coord = entry.runtime_data
            if coord.device.is_bot:
                bot_coords.append(coord)

    if len(bot_coords) == 1:
        return bot_coords
    if len(bot_coords) > 1:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="multiple_bots_unspecified",
        )
    return []


def _async_register_services(hass: HomeAssistant) -> None:
    """Register admin-only keypad/Bot services once."""
    if not hass.services.has_service(DOMAIN, SERVICE_ADD_PASSCODE):

        async def _handle_add_passcode(call: ServiceCall) -> None:
            coordinators = _get_coordinators_from_call(hass, call)
            if not coordinators:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="keypad_not_found",
                )

            passcode = str(call.data[ATTR_PASSCODE]).strip()
            name = str(call.data.get(ATTR_NAME, "HA Temp")).strip()
            duration = call.data.get(ATTR_DURATION)
            one_time = bool(call.data.get(ATTR_ONE_TIME, False))

            for coord in coordinators:
                await coord.async_add_passcode(
                    passcode=passcode,
                    name=name,
                    duration=duration,
                    one_time=one_time,
                )

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_ADD_PASSCODE,
            _handle_add_passcode,
            schema=vol.Schema(
                {
                    vol.Optional("device_id"): vol.Any(cv.string, [cv.string]),
                    vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
                    vol.Optional("address"): cv.string,
                    vol.Required(ATTR_PASSCODE): cv.string,
                    vol.Optional(ATTR_NAME, default="HA Temp"): cv.string,
                    vol.Optional(ATTR_DURATION): vol.All(vol.Coerce(int), vol.Range(min=1, max=31536000)),
                    vol.Optional(ATTR_ONE_TIME, default=False): cv.boolean,
                }
            ),
        )

    if not hass.services.has_service(DOMAIN, SERVICE_DELETE_PASSCODE):

        async def _handle_delete_passcode(call: ServiceCall) -> None:
            coordinators = _get_coordinators_from_call(hass, call)
            if not coordinators:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="keypad_not_found",
                )

            raw_passcode = call.data.get(ATTR_PASSCODE)
            raw_name = call.data.get(ATTR_NAME)
            target_passcode = str(raw_passcode).strip() if raw_passcode is not None else ""
            target_name = str(raw_name).strip() if raw_name is not None else ""
            if not target_passcode and not target_name:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="missing_delete_target",
                )

            for coord in coordinators:
                await coord.async_delete_passcode(
                    passcode=target_passcode or None,
                    name=target_name or None,
                )

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_DELETE_PASSCODE,
            _handle_delete_passcode,
            schema=vol.Schema(
                {
                    vol.Optional("device_id"): vol.Any(cv.string, [cv.string]),
                    vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
                    vol.Optional("address"): cv.string,
                    vol.Optional(ATTR_PASSCODE): cv.string,
                    vol.Optional(ATTR_NAME): cv.string,
                }
            ),
        )

    if not hass.services.has_service(DOMAIN, SERVICE_GET_PASSCODES):

        async def _handle_get_passcodes(call: ServiceCall) -> ServiceResponse:
            coordinators = _get_coordinators_from_call(hass, call)
            if not coordinators:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="keypad_not_found",
                )

            results: dict[str, Any] = {}
            for coord in coordinators:
                passcodes = await coord.async_get_passcodes()
                results[coord.address] = [
                    {
                        "type": record.get("type"),
                        "name": record.get("name"),
                    }
                    for record in passcodes
                ]
            return {"devices": results}

        kwargs: dict[str, Any] = {
            "schema": vol.Schema(
                {
                    vol.Optional("device_id"): vol.Any(cv.string, [cv.string]),
                    vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
                    vol.Optional("address"): cv.string,
                }
            )
        }
        if SUPPORTS_RESPONSE_OPTIONAL is not None:
            kwargs["supports_response"] = SUPPORTS_RESPONSE_OPTIONAL

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_GET_PASSCODES,
            _handle_get_passcodes,
            **kwargs,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_CLICK):

        async def _handle_click(call: ServiceCall) -> None:
            coordinators = _get_bot_coordinators_from_call(hass, call)
            if not coordinators:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="bot_not_found",
                )

            index = call.data.get(ATTR_INDEX, BOT_SCRIPT_INDEX_MIN)

            for coord in coordinators:
                await coord.click(index=index)

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_CLICK,
            _handle_click,
            schema=vol.Schema(
                {
                    vol.Optional("device_id"): vol.Any(cv.string, [cv.string]),
                    vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
                    vol.Optional("address"): cv.string,
                    vol.Optional(ATTR_INDEX, default=BOT_SCRIPT_INDEX_MIN): vol.All(
                        vol.Coerce(int), vol.Range(min=BOT_SCRIPT_INDEX_MIN, max=BOT_SCRIPT_INDEX_MAX)
                    ),
                }
            ),
        )


async def async_setup_entry(hass: HomeAssistant, entry: Sesame5ConfigEntry) -> bool:
    """Set up Sesame 5 BLE from a config entry."""
    address = entry.data[CONF_ADDRESS]
    secret_key_hex = entry.data[CONF_SECRET_KEY]
    history_tag = entry.options.get(
        CONF_HISTORY_TAG,
        entry.data.get(CONF_HISTORY_TAG, DEFAULT_HISTORY_TAG),
    )
    model_id = entry.data.get(CONF_MODEL_ID)

    try:
        secret_key_bytes = bytes.fromhex(secret_key_hex)
    except ValueError:
        LOGGER.error("[%s] Invalid hex secret key in configuration", address)
        return False

    device = Sesame5Device(
        address=address,
        secret_key=secret_key_bytes,
        hass=hass,
        history_tag=history_tag,
        model_id=model_id,
    )

    coordinator = Sesame5Coordinator(hass, entry, device)
    entry.runtime_data = coordinator

    async def _update_options(hass: HomeAssistant, updated_entry: ConfigEntry) -> None:
        coordinator.apply_options_update()

    entry.async_on_unload(entry.add_update_listener(_update_options))

    is_starting = CoreState is not None and getattr(hass, "state", None) in (
        CoreState.not_running,
        CoreState.starting,
    )
    if is_starting:
        # Defer BLE connection & handshake to background so HA bootstrap is never blocked.
        coordinator.start_periodic_refresh()
        platforms = _get_entry_platforms(entry)
        await hass.config_entries.async_forward_entry_setups(entry, platforms)
        _async_register_services(hass)

        if callable(getattr(type(entry), "async_create_background_task", None)):
            entry.async_create_background_task(
                hass,
                coordinator.async_startup_refresh(),
                f"sesame5_ble_startup_{address}",
            )
        else:
            coordinator._safe_create_task(coordinator.async_startup_refresh())
        return True

    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:
        LOGGER.warning("[%s] Initial connection to Sesame device failed: %s (will retry)", address, err)
        await coordinator.shutdown()
        raise ConfigEntryNotReady from err

    coordinator.start_periodic_refresh()
    platforms = _get_entry_platforms(entry)
    await hass.config_entries.async_forward_entry_setups(entry, platforms)
    _async_register_services(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: Sesame5ConfigEntry) -> bool:
    """Unload a config entry."""
    platforms = _get_entry_platforms(entry)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, platforms)
    if unload_ok and entry.runtime_data:
        await entry.runtime_data.shutdown()

    if unload_ok:
        loaded_entries = [
            e
            for e in hass.config_entries.async_loaded_entries(DOMAIN)
            if e.entry_id != entry.entry_id
        ]
        if not loaded_entries:
            for service_name in (
                SERVICE_ADD_PASSCODE,
                SERVICE_DELETE_PASSCODE,
                SERVICE_GET_PASSCODES,
                SERVICE_CLICK,
            ):
                if hass.services.has_service(DOMAIN, service_name):
                    hass.services.async_remove(DOMAIN, service_name)
            if isinstance(getattr(hass, "data", None), dict):
                hass.data.pop(DOMAIN, None)

    return unload_ok
