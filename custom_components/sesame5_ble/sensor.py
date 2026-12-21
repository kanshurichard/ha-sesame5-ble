# Copyright (c) 2026 kanshurichard
# Portions based on ha-sesame-ble (Copyright (c) 2026 ngoc-minh-do) and gomalock (Copyright (c) 2026 meronepy).
# Licensed under the MIT License. See LICENSE and NOTICE in the repository root for details.

"""Sensor entities for Sesame 5 BLE integration."""

from __future__ import annotations

from datetime import datetime, timezone
import inspect
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import DEGREE, PERCENTAGE, EntityCategory, UnitOfElectricPotential
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MODEL_ID, LOCK_MODELS, TOUCH_MODELS
from .coordinator import Sesame5Coordinator
from .helpers import OPERATION_KEYS, Sesame5HistoryRecord, get_device_info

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
    coordinator = entry.runtime_data
    model_id = entry.data.get(CONF_MODEL_ID)
    is_keypad = coordinator.device.is_keypad or (model_id is not None and model_id in TOUCH_MODELS)

    entities: list[SensorEntity] = [
        Sesame5BatterySensor(coordinator, entry),
        Sesame5VoltageSensor(coordinator, entry),
    ]

    if not is_keypad:
        entities.extend(
            [
                Sesame5PositionSensor(coordinator, entry),
                Sesame5LastOperationSensor(coordinator, entry),
                Sesame5LastOperationTimeSensor(coordinator, entry),
                Sesame5LastUnlockOperationSensor(coordinator, entry),
                Sesame5LastUnlockTimeSensor(coordinator, entry),
                Sesame5LastLockOperationSensor(coordinator, entry),
                Sesame5LastLockTimeSensor(coordinator, entry),
            ]
        )
    else:
        entities.extend(
            [
                SesameTouchPasswordCountSensor(coordinator, entry),
                SesameTouchFingerprintCountSensor(coordinator, entry),
                SesameTouchCardCountSensor(coordinator, entry),
            ]
        )

    async_add_entities(entities)


class Sesame5BatterySensor(CoordinatorEntity[Sesame5Coordinator], SensorEntity):
    """Battery percentage sensor for Sesame 5."""

    _attr_has_entity_name = True
    _attr_translation_key = "battery"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_battery"
        self._attr_device_info = get_device_info(coordinator, entry)

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        if not data or not data.mech_status:
            return None
        return data.mech_status.battery_percentage


class Sesame5VoltageSensor(CoordinatorEntity[Sesame5Coordinator], SensorEntity):
    """Battery voltage sensor for Sesame 5."""

    _attr_has_entity_name = True
    _attr_translation_key = "voltage"
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_voltage"
        self._attr_device_info = get_device_info(coordinator, entry)

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        if not data or not data.mech_status:
            return None
        return data.mech_status.battery_voltage


class Sesame5PositionSensor(CoordinatorEntity[Sesame5Coordinator], SensorEntity):
    """Thumb turn position angle sensor for Sesame 5."""

    _attr_has_entity_name = True
    _attr_translation_key = "angle"
    _attr_native_unit_of_measurement = DEGREE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_angle"
        self._attr_device_info = get_device_info(coordinator, entry)

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        if not data or not data.mech_status:
            return None
        return data.mech_status.position


_LEGACY_STATE_MAP: dict[str, str] | None = None

_ACCESSORY_TO_KEY: dict[str, str] = {
    "FINGERPRINT": "fingerprint_unlock",
    "PASSWORD": "passcode_unlock",
    "NFC_CARD": "nfc_card_unlock",
    "FACE": "face_unlock",
    "PALM_VEIN": "palm_vein_unlock",
    "TOUCH_LOCK": "touch_lock",
    "TOUCH_PRO_LOCK": "touch_lock",
}


def _load_legacy_state_map() -> dict[str, str]:
    """Build reverse translation map from zh-Hans.json for pre-enum upgrades."""
    global _LEGACY_STATE_MAP
    if _LEGACY_STATE_MAP is not None:
        return _LEGACY_STATE_MAP

    reverse_map: dict[str, str] = {}
    zh_path = Path(__file__).parent / "translations" / "zh-Hans.json"
    try:
        doc = json.loads(zh_path.read_text(encoding="utf-8"))
        states = doc.get("entity", {}).get("sensor", {}).get("last_operation", {}).get("state", {})
        for op_key, label in states.items():
            if op_key in OPERATION_KEYS and isinstance(label, str) and label:
                reverse_map[label] = op_key
    except Exception:
        pass
    _LEGACY_STATE_MAP = reverse_map
    return reverse_map


def _infer_legacy_operation_key(
    raw_state: str, attrs: dict[str, Any], legacy_map: dict[str, str]
) -> str | None:
    """Resolve canonical operation_key from restored state or legacy pre-enum state."""
    if raw_state in OPERATION_KEYS:
        return raw_state

    if raw_state in legacy_map:
        return legacy_map[raw_state]
    for label, op_key in legacy_map.items():
        if raw_state.startswith(f"{label} ("):
            return op_key

    acc = attrs.get("accessory_type")
    action = attrs.get("action")
    source = attrs.get("source")
    if acc in _ACCESSORY_TO_KEY:
        return _ACCESSORY_TO_KEY[acc]
    if acc in ("REMOTE", "REMOTE_NANO"):
        return "remote_unlock" if action == "unlock" else "remote_lock"
    if acc == "OPEN_SENSOR":
        return "door_close_autolock" if action == "lock" else "door_open"

    if source == "inside":
        if action == "unlock":
            return "manual_unlock"
        if action == "lock":
            return "manual_lock"
        return "manual_turn"
    if source == "auto":
        return "autolock"
    if source == "app":
        return "ble_unlock" if action == "unlock" else "ble_lock"
    return None


class _BaseOperationSensor(CoordinatorEntity[Sesame5Coordinator], RestoreEntity, SensorEntity):
    """Shared base for localized operation enum sensors backed by history records."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(OPERATION_KEYS)
    _history_attr: str
    _uid_suffix: str

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_{self._uid_suffix}"
        self._attr_device_info = get_device_info(coordinator, entry)
        self._restored_value: str | None = None
        self._restored_attrs: dict[str, Any] = {}

    def _get_record(self) -> Sesame5HistoryRecord | None:
        data = self.coordinator.data
        if not data:
            return None
        return getattr(data, self._history_attr, None)

    def _is_hidden(self) -> bool:
        data = self.coordinator.data
        return (
            self._history_attr == "history"
            and data is not None
            and getattr(data, "history_hidden", False) is True
        )

    def _handle_coordinator_update(self) -> None:
        if self._get_record() is not None or self._is_hidden():
            self._restored_value = None
            self._restored_attrs = {}
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> str | None:
        hist = self._get_record()
        if hist:
            return hist.operation_key
        if self._is_hidden():
            return None
        return self._restored_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        hist = self._get_record()
        if hist:
            return {
                "source": hist.source,
                "action": hist.action,
                "tag": hist.tag_name,
                "accessory_type": hist.history_tag_type.name if hist.history_tag_type else None,
                "record_id": hist.record_id,
                "timestamp": hist.iso_timestamp,
            }
        if self._is_hidden():
            return {}
        return self._restored_attrs

    async def async_added_to_hass(self) -> None:
        """Restore previous enum state after Home Assistant restart."""
        await super().async_added_to_hass()
        if not self._get_record() and not self._is_hidden():
            last_state = await self.async_get_last_state()
            if last_state and last_state.state not in (None, "unknown", "unavailable"):
                attrs = dict(last_state.attributes)
                legacy_map = _LEGACY_STATE_MAP
                if legacy_map is None:
                    executor = getattr(self.hass, "async_add_executor_job", None) if self.hass else None
                    if callable(executor):
                        res = executor(_load_legacy_state_map)
                        if inspect.isawaitable(res):
                            legacy_map = await res
                    if legacy_map is None:
                        legacy_map = _load_legacy_state_map()
                restored_key = _infer_legacy_operation_key(last_state.state, attrs, legacy_map)
                if restored_key in OPERATION_KEYS:
                    self._restored_value = restored_key
                    self._restored_attrs = attrs


class Sesame5LastOperationSensor(_BaseOperationSensor):
    """Sensor displaying the last lock/unlock operation method (e.g. inside, fingerprint, auto-lock)."""

    _attr_translation_key = "last_operation"
    _attr_icon = "mdi:lock-open-check"
    _history_attr = "history"
    _uid_suffix = "last_operation"


class Sesame5LastOperationTimeSensor(CoordinatorEntity[Sesame5Coordinator], RestoreEntity, SensorEntity):
    """Sensor displaying the timestamp of the last lock/unlock operation."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_operation_time"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_last_operation_time"
        self._attr_device_info = get_device_info(coordinator, entry)
        self._restored_value: datetime | None = None

    def _is_hidden(self) -> bool:
        data = self.coordinator.data
        return data is not None and getattr(data, "history_hidden", False) is True

    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data
        if (data and data.history and data.history.timestamp > 0) or self._is_hidden():
            self._restored_value = None
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> datetime | None:
        data = self.coordinator.data
        if data and data.history and data.history.timestamp > 0:
            return datetime.fromtimestamp(data.history.timestamp, tz=timezone.utc)
        if self._is_hidden():
            return None
        return self._restored_value

    async def async_added_to_hass(self) -> None:
        """Restore previous timestamp after Home Assistant restart."""
        await super().async_added_to_hass()
        if not (self.coordinator.data and self.coordinator.data.history) and not self._is_hidden():
            last_state = await self.async_get_last_state()
            if last_state and last_state.state not in (None, "unknown", "unavailable"):
                try:
                    self._restored_value = datetime.fromisoformat(last_state.state.replace("Z", "+00:00"))
                except Exception:
                    pass


class Sesame5LastUnlockOperationSensor(_BaseOperationSensor):
    """Sensor displaying the last unlock operation method (e.g. fingerprint, passcode, manual)."""

    _attr_translation_key = "last_unlock_operation"
    _attr_icon = "mdi:lock-open"
    _history_attr = "last_unlock_history"
    _uid_suffix = "last_unlock_operation"


class Sesame5LastUnlockTimeSensor(CoordinatorEntity[Sesame5Coordinator], RestoreEntity, SensorEntity):
    """Sensor displaying the timestamp of the last unlock operation."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_unlock_time"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_last_unlock_time"
        self._attr_device_info = get_device_info(coordinator, entry)
        self._restored_value: datetime | None = None

    @property
    def native_value(self) -> datetime | None:
        data = self.coordinator.data
        if data and data.last_unlock_history and data.last_unlock_history.timestamp > 0:
            return datetime.fromtimestamp(data.last_unlock_history.timestamp, tz=timezone.utc)
        return self._restored_value

    async def async_added_to_hass(self) -> None:
        """Restore previous timestamp after Home Assistant restart."""
        await super().async_added_to_hass()
        if not (self.coordinator.data and self.coordinator.data.last_unlock_history):
            last_state = await self.async_get_last_state()
            if last_state and last_state.state not in (None, "unknown", "unavailable"):
                try:
                    self._restored_value = datetime.fromisoformat(last_state.state.replace("Z", "+00:00"))
                except Exception:
                    pass


class Sesame5LastLockOperationSensor(_BaseOperationSensor):
    """Sensor displaying the last lock operation method (e.g. autolock, manual lock, door-close auto-lock)."""

    _attr_translation_key = "last_lock_operation"
    _attr_icon = "mdi:lock"
    _history_attr = "last_lock_history"
    _uid_suffix = "last_lock_operation"


class Sesame5LastLockTimeSensor(CoordinatorEntity[Sesame5Coordinator], RestoreEntity, SensorEntity):
    """Sensor displaying the timestamp of the last lock operation."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_lock_time"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_last_lock_time"
        self._attr_device_info = get_device_info(coordinator, entry)
        self._restored_value: datetime | None = None

    @property
    def native_value(self) -> datetime | None:
        data = self.coordinator.data
        if data and data.last_lock_history and data.last_lock_history.timestamp > 0:
            return datetime.fromtimestamp(data.last_lock_history.timestamp, tz=timezone.utc)
        return self._restored_value

    async def async_added_to_hass(self) -> None:
        """Restore previous timestamp after Home Assistant restart."""
        await super().async_added_to_hass()
        if not (self.coordinator.data and self.coordinator.data.last_lock_history):
            last_state = await self.async_get_last_state()
            if last_state and last_state.state not in (None, "unknown", "unavailable"):
                try:
                    self._restored_value = datetime.fromisoformat(last_state.state.replace("Z", "+00:00"))
                except Exception:
                    pass


class SesameTouchPasswordCountSensor(CoordinatorEntity[Sesame5Coordinator], SensorEntity):
    """Number of registered passwords on Sesame Touch."""

    _attr_has_entity_name = True
    _attr_translation_key = "password_count"
    _attr_icon = "mdi:numeric"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_password_count"
        self._attr_device_info = get_device_info(coordinator, entry)

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        if not data:
            return None
        return data.passcode_count


class SesameTouchFingerprintCountSensor(CoordinatorEntity[Sesame5Coordinator], SensorEntity):
    """Number of registered fingerprints on Sesame Touch."""

    _attr_has_entity_name = True
    _attr_translation_key = "fingerprint_count"
    _attr_icon = "mdi:fingerprint"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_fingerprint_count"
        self._attr_device_info = get_device_info(coordinator, entry)

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        if not data:
            return None
        return data.fingerprint_count


class SesameTouchCardCountSensor(CoordinatorEntity[Sesame5Coordinator], SensorEntity):
    """Number of registered cards on Sesame Touch."""

    _attr_has_entity_name = True
    _attr_translation_key = "card_count"
    _attr_icon = "mdi:smart-card"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: Sesame5Coordinator, entry: Sesame5ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_card_count"
        self._attr_device_info = get_device_info(coordinator, entry)

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        if not data:
            return None
        return data.card_count
