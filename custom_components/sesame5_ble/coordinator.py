# Copyright (c) 2026 kanshurichard
# Portions based on ha-sesame-ble (Copyright (c) 2026 ngoc-minh-do) and gomalock (Copyright (c) 2026 meronepy).
# Licensed under the MIT License. See LICENSE and NOTICE in the repository root for details.

"""DataUpdateCoordinator for Sesame 5 BLE integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
import logging
import time
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_CONNECTION_MODE,
    CONF_HISTORY_TAG,
    CONF_LINKED_LOCK,
    CONF_READ_ONLY,
    CONF_REFRESH_INTERVAL,
    CONF_TIME_SYNC_INTERVAL_DAYS,
    CONNECTION_MODE_POWER_SAVING,
    CONNECTION_MODE_REALTIME,
    DEFAULT_CONNECTION_MODE,
    DEFAULT_HISTORY_TAG,
    DEFAULT_LINKED_LOCK,
    DEFAULT_READ_ONLY,
    DEFAULT_REFRESH_INTERVAL,
    DEFAULT_TIME_SYNC_INTERVAL_DAYS,
    DOMAIN,
    POWER_SAVING_IDLE_TIMEOUT,
    SIGNAL_SESAME_HISTORY_UPDATE,
    TIME_SYNC_DRIFT_THRESHOLD,
    TIME_SYNC_MIN_VALID_EPOCH,
    TIME_SYNC_RETRY_DELAY,
)
from .device import Sesame5Device
from .helpers import (
    HistoryTagType,
    Sesame5HistoryRecord,
    Sesame5MechSetting,
    Sesame5MechStatus,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

LOGGER = logging.getLogger(__name__)


@dataclass
class Sesame5State:
    """Snapshot of Sesame 5 mechanical status and configuration."""

    mech_status: Sesame5MechStatus | None
    mech_settings: Sesame5MechSetting | None
    history: Sesame5HistoryRecord | None = None
    last_unlock_history: Sesame5HistoryRecord | None = None
    last_lock_history: Sesame5HistoryRecord | None = None
    passcode_count: int = 0
    fingerprint_count: int = 0
    card_count: int = 0
    door_open: bool | None = None
    history_hidden: bool = False
    clock_offset: float | None = None
    last_time_check: float | None = None
    last_time_sync: float | None = None
    last_sync_previous_offset: float | None = None
    last_sync_reason: str | None = None


class Sesame5Coordinator(DataUpdateCoordinator[Sesame5State]):
    """Coordinates BLE connection lifecycle, concurrency, and Home Assistant state synchronization."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device: Sesame5Device,
    ) -> None:
        self._device = device
        self._connection_lock = asyncio.Lock()
        self._temp_passcodes: dict[str, dict[str, Any]] = {}
        self._passcode_cache: list[dict[str, Any]] = []
        self._unsub_dispatcher: Callable[[], None] | None = None
        self._is_shutting_down = False
        self._reconnect_task: asyncio.Task[None] | None = None
        self._idle_disconnect_unsub: Callable[[], None] | None = None
        self._last_broadcast_history_key: tuple[int, int, str] | None = None
        self._time_sync_unsub: Callable[[], None] | None = None
        self._time_sync_deadline: float | None = None
        self._time_sync_task: Any = None
        self._time_sync_lock = asyncio.Lock()
        self._last_sync_previous_offset: float | None = None
        self._last_sync_reason: str | None = None

        super().__init__(
            hass,
            LOGGER,
            name=f"Sesame 5 BLE ({device.address})",
            config_entry=entry,
            update_interval=None,
        )

        self._device.add_update_callback(self._on_device_update)
        self._device.add_history_callback(self._on_history_event)
        if hasattr(self._device, "add_auth_callback"):
            self._device.add_auth_callback(self._on_device_auth)

        try:
            self._unsub_dispatcher = async_dispatcher_connect(
                hass,
                SIGNAL_SESAME_HISTORY_UPDATE,
                self._on_history_broadcast,
            )
        except Exception:
            self._unsub_dispatcher = None

    @property
    def address(self) -> str:
        return self._device.address

    @property
    def device(self) -> Sesame5Device:
        return self._device

    @property
    def connection_mode(self) -> str:
        """Return 'realtime' or 'power_saving'."""
        if self._device.is_keypad:
            return CONNECTION_MODE_POWER_SAVING
        if self.config_entry:
            return self.config_entry.options.get(
                CONF_CONNECTION_MODE,
                self.config_entry.data.get(CONF_CONNECTION_MODE, DEFAULT_CONNECTION_MODE),
            )
        return DEFAULT_CONNECTION_MODE

    @property
    def is_realtime_mode(self) -> bool:
        """Return True if persistent BLE long connection is enabled."""
        if self._device.is_keypad:
            return False
        return self.connection_mode == CONNECTION_MODE_REALTIME

    @property
    def linked_lock(self) -> str:
        """Return address of linked lock or 'auto'."""
        if self.config_entry:
            return self.config_entry.options.get(
                CONF_LINKED_LOCK,
                self.config_entry.data.get(CONF_LINKED_LOCK, DEFAULT_LINKED_LOCK),
            )
        return DEFAULT_LINKED_LOCK

    @property
    def history_tag(self) -> str:
        if self.config_entry:
            return self.config_entry.options.get(
                CONF_HISTORY_TAG,
                self.config_entry.data.get(CONF_HISTORY_TAG, DEFAULT_HISTORY_TAG),
            )
        return DEFAULT_HISTORY_TAG

    @property
    def read_only(self) -> bool:
        if self.config_entry:
            return bool(
                self.config_entry.options.get(
                    CONF_READ_ONLY,
                    self.config_entry.data.get(CONF_READ_ONLY, DEFAULT_READ_ONLY),
                )
            )
        return DEFAULT_READ_ONLY

    @property
    def time_sync_interval_days(self) -> int:
        """Return fallback forced time-sync interval in days (0 = disabled)."""
        if self._device.is_keypad:
            return 0
        raw = DEFAULT_TIME_SYNC_INTERVAL_DAYS
        if self.config_entry:
            raw = self.config_entry.options.get(
                CONF_TIME_SYNC_INTERVAL_DAYS,
                self.config_entry.data.get(
                    CONF_TIME_SYNC_INTERVAL_DAYS,
                    DEFAULT_TIME_SYNC_INTERVAL_DAYS,
                ),
            )
        try:
            days = int(raw)
        except (TypeError, ValueError):
            days = DEFAULT_TIME_SYNC_INTERVAL_DAYS
        return max(0, min(365, days))

    @property
    def _current_state(self) -> Sesame5State:
        raw_offset = getattr(self._device, "last_rtc_offset", None)
        raw_check = getattr(self._device, "last_time_check_at", None)
        raw_sync = getattr(self._device, "last_time_sync_at", None)
        return Sesame5State(
            mech_status=self._device.mech_status,
            mech_settings=self._device.mech_settings,
            history=self._device.history,
            last_unlock_history=self._device.last_unlock_history,
            last_lock_history=self._device.last_lock_history,
            passcode_count=self._device.passcode_count,
            fingerprint_count=self._device.fingerprint_count,
            card_count=self._device.card_count,
            door_open=self._device.door_open,
            history_hidden=getattr(self._device, "is_history_hidden", False) is True,
            clock_offset=float(raw_offset) if isinstance(raw_offset, (int, float)) and not isinstance(raw_offset, bool) else None,
            last_time_check=float(raw_check) if isinstance(raw_check, (int, float)) and not isinstance(raw_check, bool) else None,
            last_time_sync=float(raw_sync) if isinstance(raw_sync, (int, float)) and not isinstance(raw_sync, bool) else None,
            last_sync_previous_offset=self._last_sync_previous_offset,
            last_sync_reason=self._last_sync_reason,
        )

    async def _async_update_data(self) -> Sesame5State:
        """Fetch latest state from device via BLE."""
        try:
            await self._ensure_connected()
        except Exception as err:
            raise UpdateFailed(f"Unable to refresh Sesame 5 state: {err}") from err
        finally:
            if self._device.is_connected:
                self._schedule_power_saving_disconnect()
        return self._current_state

    async def async_startup_refresh(self) -> None:
        """Perform initial BLE sync in background on HA startup with retry backoff."""
        delays = (5, 10, 20)
        for attempt in range(len(delays) + 1):
            if self._is_shutting_down:
                return
            await self.async_refresh()
            if self.last_update_success:
                return
            if self.is_realtime_mode:
                self._trigger_reconnect()
                return
            if attempt < len(delays):
                delay = delays[attempt]
                LOGGER.debug(
                    "[%s] Background startup sync failed; retrying in %ds (attempt %d/%d)",
                    self.address,
                    delay,
                    attempt + 1,
                    len(delays),
                )
                await asyncio.sleep(delay)

    def _broadcast_history_once(self, hist: Sesame5HistoryRecord) -> None:
        """Broadcast a new lock history record once across HA integrations."""
        if self._device.is_keypad or not self._device.is_ready:
            return
        hist_key = (hist.record_id, hist.timestamp, hist.action)
        if hist_key == self._last_broadcast_history_key:
            return
        self._last_broadcast_history_key = hist_key
        try:
            async_dispatcher_send(
                self.hass,
                SIGNAL_SESAME_HISTORY_UPDATE,
                {"address": self.address, "history": hist},
            )
        except Exception:
            pass

    def _on_history_event(self, hist: Sesame5HistoryRecord) -> None:
        """Broadcast new lock operations immediately, even during state wait suppression."""
        self._broadcast_history_once(hist)

    def _on_device_auth(self) -> None:
        """Reset fallback timer on LOGIN RTC read and auto-sync if clock drift exceeds threshold."""
        if self._device.is_keypad or self._is_shutting_down:
            return
        raw_check = getattr(self._device, "last_time_check_at", None)
        if isinstance(raw_check, (int, float)) and not isinstance(raw_check, bool):
            self._reset_time_sync_timer()
        self._safe_create_task(self._async_check_time_drift_after_auth())

    async def _async_check_time_drift_after_auth(self) -> None:
        """Automatically sync lock RTC after LOGIN when drift exceeds threshold."""
        if self._device.is_keypad or self._is_shutting_down:
            return
        offset = getattr(self._device, "last_rtc_offset", None)
        if not isinstance(offset, (int, float)) or isinstance(offset, bool):
            return
        if abs(offset) <= TIME_SYNC_DRIFT_THRESHOLD:
            return
        if time.time() < TIME_SYNC_MIN_VALID_EPOCH:
            LOGGER.warning(
                "[%s] HA host clock appears unsynced; skipping automatic lock time sync",
                self.address,
            )
            return
        LOGGER.info(
            "[%s] Lock clock drift (%+.2fs) exceeds %.1fs threshold; syncing time",
            self.address,
            offset,
            TIME_SYNC_DRIFT_THRESHOLD,
        )
        try:
            await self.async_sync_time(reason="drift")
        except Exception as err:
            LOGGER.warning("[%s] Automatic lock time sync failed: %s", self.address, err)

    def _cancel_time_sync_timer(self) -> None:
        if self._time_sync_unsub:
            self._time_sync_unsub()
            self._time_sync_unsub = None
        self._time_sync_deadline = None

    def _reset_time_sync_timer(self, delay_seconds: float | None = None) -> None:
        """Schedule or reset the fallback forced time-sync timer (chunked at 24h max)."""
        if self._device.is_keypad or self._is_shutting_down:
            self._cancel_time_sync_timer()
            return
        days = self.time_sync_interval_days
        if days <= 0 and delay_seconds is None:
            self._cancel_time_sync_timer()
            return

        wait_s = float(days * 86400) if delay_seconds is None else float(delay_seconds)
        self._cancel_time_sync_timer()
        self._time_sync_deadline = time.monotonic() + wait_s

        def _schedule_next() -> None:
            if self._is_shutting_down or self._device.is_keypad:
                return
            if self._time_sync_deadline is None:
                return
            remaining = self._time_sync_deadline - time.monotonic()
            chunk = min(max(remaining, 0.0), 86400.0)
            try:
                self._time_sync_unsub = async_call_later(self.hass, chunk, _on_timer)
            except Exception:
                self._time_sync_unsub = None

        def _on_timer(now: Any) -> None:
            self._time_sync_unsub = None
            if self._is_shutting_down or self._device.is_keypad:
                return
            if self.time_sync_interval_days <= 0:
                return
            remaining = (self._time_sync_deadline or 0.0) - time.monotonic()
            if remaining > 1.0:
                _schedule_next()
                return
            if self._time_sync_task and not self._time_sync_task.done():
                return
            self._time_sync_task = self._safe_create_task(self._run_fallback_time_sync())

        loop = getattr(self.hass, "loop", None)
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if loop and isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
            if running_loop is loop:
                _schedule_next()
            else:
                loop.call_soon_threadsafe(_schedule_next)
        else:
            _schedule_next()

    async def _run_fallback_time_sync(self) -> None:
        """Execute forced fallback time sync after interval elapsed without RTC check or sync."""
        if self._is_shutting_down or self._device.is_keypad:
            return
        try:
            LOGGER.info(
                "[%s] No lock time check or sync within %d day(s); running fallback forced time sync",
                self.address,
                self.time_sync_interval_days,
            )
            await self.async_sync_time(reason="fallback")
        except Exception as err:
            retry_s = min(TIME_SYNC_RETRY_DELAY, float(max(self.time_sync_interval_days, 1) * 86400))
            LOGGER.warning(
                "[%s] Fallback time sync failed: %s (retrying in %.0fs)",
                self.address,
                err,
                retry_s,
            )
            self._reset_time_sync_timer(delay_seconds=retry_s)

    async def async_sync_time(self, reason: str = "manual") -> int:
        """Synchronize the lock internal clock to current HA UTC Unix timestamp."""
        if self._device.is_keypad:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="target_not_lock",
            )
        now_ts = int(time.time())
        if now_ts < TIME_SYNC_MIN_VALID_EPOCH:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="invalid_system_time",
            )
        async with self._time_sync_lock:
            try:
                await self._ensure_connected()
                raw_prev = getattr(self._device, "last_rtc_offset", None)
                prev_offset = (
                    float(raw_prev)
                    if isinstance(raw_prev, (int, float)) and not isinstance(raw_prev, bool)
                    else None
                )
                synced_ts = await self._device.sync_time()
                self._last_sync_previous_offset = prev_offset
                self._last_sync_reason = reason
                self._reset_time_sync_timer()
                self.async_set_updated_data(self._current_state)
                LOGGER.debug("[%s] Lock time sync finished (reason=%s, ts=%d)", self.address, reason, synced_ts)
                return synced_ts
            finally:
                self._schedule_power_saving_disconnect()

    def _on_device_update(self) -> None:
        """Callback from device when notification is processed or transport disconnects."""
        self.async_set_updated_data(self._current_state)
        if self._device.history:
            self._broadcast_history_once(self._device.history)

        # In realtime mode, auto-reconnect if connection drops
        if self.is_realtime_mode and not self._device.is_connected and not self._is_shutting_down:
            self._trigger_reconnect()

    def _safe_create_task(self, coro: Any) -> Any:
        """Create async task safely on HA event loop from any thread."""
        loop = getattr(self.hass, "loop", None)
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if loop and isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
            if running_loop is loop:
                if hasattr(self.hass, "async_create_task"):
                    return self.hass.async_create_task(coro)
                return asyncio.create_task(coro)
            return asyncio.run_coroutine_threadsafe(coro, loop)

        if hasattr(self.hass, "async_create_task"):
            return self.hass.async_create_task(coro)
        return asyncio.create_task(coro)

    def _trigger_reconnect(self) -> None:
        """Schedule reconnection loop for persistent connection."""
        if self._is_shutting_down or not self.is_realtime_mode:
            return
        if self._reconnect_task and not self._reconnect_task.done():
            return
        self._reconnect_task = self._safe_create_task(self._async_reconnect_loop())

    async def _async_reconnect_loop(self) -> None:
        """Keep-alive reconnect loop with exponential backoff for persistent connection."""
        delay = 3
        while not self._is_shutting_down and self.is_realtime_mode:
            if self._device.is_ready:
                break
            try:
                LOGGER.debug("[%s] Reconnecting persistent BLE connection...", self.address)
                async with self._connection_lock:
                    if not self._device.is_ready:
                        await self._device.authenticate()
                LOGGER.info("[%s] Persistent BLE connection re-established", self.address)
                break
            except Exception as err:
                LOGGER.debug("[%s] Persistent reconnect attempt failed: %s (retrying in %ds)", self.address, err, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    def _schedule_power_saving_disconnect(self, delay: float = POWER_SAVING_IDLE_TIMEOUT) -> None:
        """In power-saving mode, disconnect after a short idle timeout."""
        if self.is_realtime_mode or self._is_shutting_down:
            return
        if self._idle_disconnect_unsub:
            self._idle_disconnect_unsub()
            self._idle_disconnect_unsub = None

        def _do_disconnect(now: Any) -> None:
            self._idle_disconnect_unsub = None
            if not self.is_realtime_mode and self._device.is_connected:
                if getattr(self._device, "is_syncing", False) is True:
                    LOGGER.debug("[%s] Deferring power-saving disconnect while sync is active", self.address)
                    self._schedule_power_saving_disconnect(delay=5)
                    return
                LOGGER.debug("[%s] Power saving mode: disconnecting after %ss idle timeout", self.address, delay)
                self._safe_create_task(self._device.disconnect())

        def _schedule() -> None:
            try:
                self._idle_disconnect_unsub = async_call_later(self.hass, delay, _do_disconnect)
            except Exception:
                pass

        loop = getattr(self.hass, "loop", None)
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if loop and isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
            if running_loop is loop:
                _schedule()
            else:
                loop.call_soon_threadsafe(_schedule)
        else:
            _schedule()

    def _on_history_broadcast(self, data: Any) -> None:
        """Handle history record broadcast from any lock in HA to detect password unlock."""
        # Keypads only: Locks do not need to process one-time passcode cleanup
        if not self._device.is_keypad:
            return

        lock_address = None
        history: Sesame5HistoryRecord | None = None
        if isinstance(data, dict):
            lock_address = data.get("address")
            history = data.get("history")
        elif isinstance(data, Sesame5HistoryRecord):
            history = data

        if not history or history.action != "unlock" or history.history_tag_type != HistoryTagType.PASSWORD:
            return

        # Check lock binding
        linked = self.linked_lock
        if linked and linked != DEFAULT_LINKED_LOCK:
            if not lock_address or lock_address.strip().lower() != linked.strip().lower():
                LOGGER.debug(
                    "[%s] Ignoring unlock from %s because linked lock is %s",
                    self.address,
                    lock_address,
                    linked,
                )
                return

        LOGGER.info(
            "[%s] Detected password unlock event from lock %s (tag: %s), checking one-time passcodes",
            self.address,
            lock_address or "unknown",
            history.tag_name or "unknown",
        )
        self.handle_one_time_unlock(history.tag_name, event_timestamp=history.timestamp)

    def handle_one_time_unlock(
        self,
        tag_name: str | None = None,
        event_timestamp: int | None = None,
    ) -> None:
        """Auto-delete any registered one-time passcodes matching the unlock event."""
        def _is_eligible(info: dict[str, Any]) -> bool:
            if not info.get("one_time"):
                return False
            if event_timestamp is not None and event_timestamp > 0:
                created_at = info.get("created_at", 0)
                if created_at and created_at > event_timestamp + 60:
                    return False
            return True

        to_delete: list[str] = []
        for code, info in list(self._temp_passcodes.items()):
            if not _is_eligible(info):
                continue
            if tag_name:
                if info.get("name") == tag_name or code == tag_name:
                    to_delete.append(code)
            else:
                # If no tag name reported by lock history, auto-delete first active one-time passcode
                to_delete.append(code)
                break

        # Fallback: if tag_name did not match specific passcode name/code, auto-delete the first active one-time passcode
        if not to_delete and self._temp_passcodes:
            for code, info in list(self._temp_passcodes.items()):
                if _is_eligible(info):
                    to_delete.append(code)
                    break

        for code in to_delete:
            entry = self._temp_passcodes.get(code, {})
            code_name = entry.get("name", "unknown")
            LOGGER.info(
                "[%s] Auto-deleting one-time passcode '%s' after unlock",
                self.address,
                code_name,
            )

            async def _do_delete_one_time(target_code: str = code, target_name: str = code_name) -> None:
                try:
                    await self.async_delete_passcode(target_code)
                except Exception as err:
                    LOGGER.warning(
                        "[%s] Failed to auto-delete one-time passcode '%s': %s (Keypad may be asleep or unreachable via BLE)",
                        self.address,
                        target_name,
                        err,
                    )

            self._safe_create_task(_do_delete_one_time())

    async def _ensure_connected(self) -> None:
        """Ensure active and authenticated BLE connection to lock."""
        if self._idle_disconnect_unsub:
            self._idle_disconnect_unsub()
            self._idle_disconnect_unsub = None

        async with self._connection_lock:
            if self._device.is_ready:
                return

            LOGGER.debug("[%s] Coordinator establishing connection", self.address)
            await self._device.authenticate()

    async def lock(self, tag: str | None = None) -> None:
        """Lock the door."""
        if self.read_only:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="read_only_lock",
            )
        try:
            await self._ensure_connected()
            await self._device.lock(tag or self.history_tag)
        finally:
            self._schedule_power_saving_disconnect()

    async def unlock(self, tag: str | None = None) -> None:
        """Unlock the door."""
        if self.read_only:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="read_only_unlock",
            )
        try:
            await self._ensure_connected()
            await self._device.unlock(tag or self.history_tag)
        finally:
            self._schedule_power_saving_disconnect()

    async def toggle(self, tag: str | None = None) -> None:
        """Toggle lock state."""
        if self.read_only:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="read_only_operation",
            )
        try:
            await self._ensure_connected()
            await self._device.toggle(tag or self.history_tag)
        finally:
            self._schedule_power_saving_disconnect()

    async def async_add_passcode(
        self,
        passcode: str,
        name: str = "HA Temp",
        duration: int | None = None,
        one_time: bool = False,
    ) -> None:
        """Add a permanent, temporary, or one-time passcode to the keypad."""
        if self.read_only:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="read_only_add_passcode",
            )
        if duration is not None and duration < 0:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="invalid_duration",
            )

        try:
            await self._ensure_connected()
            await self._device.add_passcode(passcode, name)
        finally:
            self._schedule_power_saving_disconnect()

        # Cancel any previous timer for this passcode
        if passcode in self._temp_passcodes:
            old_unsub = self._temp_passcodes[passcode].get("unsub")
            if callable(old_unsub):
                old_unsub()

        unsub = None
        if duration and duration > 0:
            def _auto_delete_timer(now: Any) -> None:
                LOGGER.info(
                    "[%s] Temporary passcode '%s' expired (%ds), auto-deleting",
                    self.address,
                    name,
                    duration,
                )

                async def _do_delete_expired(target_code: str = passcode, target_name: str = name) -> None:
                    try:
                        await self.async_delete_passcode(target_code)
                    except Exception as err:
                        LOGGER.warning(
                            "[%s] Failed to auto-delete expired temporary passcode '%s': %s (Keypad may be asleep or unreachable via BLE)",
                            self.address,
                            target_name,
                            err,
                        )

                self._safe_create_task(_do_delete_expired())

            unsub = async_call_later(self.hass, duration, _auto_delete_timer)

        self._temp_passcodes[passcode] = {
            "name": name,
            "duration": duration,
            "one_time": one_time,
            "created_at": time.time(),
            "unsub": unsub,
        }
        LOGGER.info(
            "[%s] Passcode registered (name='%s', duration=%s, one_time=%s)",
            self.address,
            name,
            duration,
            one_time,
        )

    def _find_passcode_record_by_name(self, lookup_name: str) -> dict[str, Any] | None:
        """Find a cached credential record matching the given passcode name."""
        target = lookup_name.strip()
        dev_passcodes = getattr(self._device, "passcodes", None)
        sources: list[dict[str, Any]] = list(self._passcode_cache)
        if isinstance(dev_passcodes, list):
            sources.extend(dev_passcodes)

        for record in sources:
            if str(record.get("name", "")).strip() == target:
                return record
        return None

    def _cancel_temp_passcodes(self, code: str | None = None, name: str | None = None) -> str | None:
        """Cancel and remove matching temporary passcode entries, returning matched code if any."""
        matched_code: str | None = None
        for key, info in list(self._temp_passcodes.items()):
            if (code and key == code) or (name and str(info.get("name", "")).strip() == name.strip()):
                entry = self._temp_passcodes.pop(key)
                unsub = entry.get("unsub")
                if callable(unsub):
                    unsub()
                if matched_code is None:
                    matched_code = key
        return matched_code

    async def async_delete_passcode(
        self, passcode: str | None = None, name: str | None = None
    ) -> None:
        """Delete a passcode from the keypad by name or PIN digits and cancel timers."""
        if self.read_only:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="read_only_delete_passcode",
            )

        clean_passcode = str(passcode).strip() if passcode is not None else ""
        clean_name = str(name).strip() if name is not None else ""
        if not clean_passcode and not clean_name:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="missing_delete_target",
            )

        try:
            await self._ensure_connected()

            target_to_delete: str | None = None
            lookup_name = clean_name
            is_pin_digits = bool(
                not clean_name
                and clean_passcode.isdigit()
                and (
                    4 <= len(clean_passcode) <= 16
                    or (
                        len(clean_passcode) >= 8
                        and len(clean_passcode) % 2 == 0
                        and all(clean_passcode[i] == "0" for i in range(0, len(clean_passcode), 2))
                    )
                )
            )

            if not lookup_name and not is_pin_digits:
                lookup_name = clean_passcode

            if lookup_name:
                record = self._find_passcode_record_by_name(lookup_name)
                if record is None:
                    records = await self._device.request_passcodes()
                    self._passcode_cache = list(records)
                    record = self._find_passcode_record_by_name(lookup_name)

                if record is not None:
                    target_to_delete = (
                        record.get("id_hex")
                        or record.get("passcode_id")
                        or record.get("passcode")
                    )
                    if not target_to_delete:
                        raise HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key="passcode_missing_id",
                            translation_placeholders={"name": lookup_name},
                        )
                else:
                    matched_temp = self._cancel_temp_passcodes(name=lookup_name)
                    if matched_temp:
                        target_to_delete = matched_temp
                    else:
                        raise HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key="passcode_not_found",
                            translation_placeholders={"name": lookup_name},
                        )
            else:
                target_to_delete = clean_passcode

            # Cancel any matching timers (by PIN digits or by name)
            self._cancel_temp_passcodes(code=target_to_delete, name=lookup_name or None)
            if target_to_delete and all(
                c in "0123456789abcdefABCDEF" for c in target_to_delete
            ) and len(target_to_delete) >= 8 and len(target_to_delete) % 2 == 0 and all(
                target_to_delete[i] == "0" for i in range(0, len(target_to_delete), 2)
            ):
                decoded_digits = "".join(str(b) for b in bytes.fromhex(target_to_delete))
                self._cancel_temp_passcodes(code=decoded_digits)

            await self._device.delete_passcode(target_to_delete)

            # Evict deleted record from internal cache
            if self._passcode_cache:
                self._passcode_cache = [
                    r
                    for r in self._passcode_cache
                    if (r.get("id_hex") or r.get("passcode_id")) != target_to_delete
                    and (not lookup_name or str(r.get("name", "")).strip() != lookup_name)
                ]
        finally:
            self._schedule_power_saving_disconnect()

    async def async_get_passcodes(self) -> list[dict[str, Any]]:
        """Return list of passcodes (type and name only; IDs stay internal to coordinator)."""
        try:
            await self._ensure_connected()
            records = await self._device.request_passcodes()
            self._passcode_cache = list(records)
            return [
                {
                    "type": record.get("type"),
                    "name": record.get("name"),
                }
                for record in records
            ]
        finally:
            self._schedule_power_saving_disconnect()

    def start_periodic_refresh(self) -> None:
        """Configure periodic status polling if in power-saving mode and arm fallback time sync."""
        self._reset_time_sync_timer()
        if not self.config_entry or self.is_realtime_mode or self._device.is_keypad:
            self.update_interval = None
            return

        interval_minutes = self.config_entry.options.get(
            CONF_REFRESH_INTERVAL,
            self.config_entry.data.get(CONF_REFRESH_INTERVAL, DEFAULT_REFRESH_INTERVAL),
        )

        if interval_minutes and interval_minutes > 0:
            self.update_interval = timedelta(minutes=interval_minutes)
            LOGGER.info("[%s] Periodic refresh set to every %d minutes (Power-Saving Mode)", self.address, interval_minutes)
        else:
            self.update_interval = None
            LOGGER.info("[%s] Periodic refresh disabled (On-demand only)", self.address)

    def restart_periodic_refresh(self) -> None:
        """Restart periodic timer after option change."""
        self.start_periodic_refresh()

    def apply_options_update(self) -> None:
        """Apply updated connection mode and options from options flow."""
        LOGGER.info(
            "[%s] Applying updated options: mode=%s, read_only=%s, time_sync_interval_days=%d",
            self.address,
            self.connection_mode,
            self.read_only,
            self.time_sync_interval_days,
        )
        self._reset_time_sync_timer()
        if self.is_realtime_mode:
            if self._idle_disconnect_unsub:
                self._idle_disconnect_unsub()
                self._idle_disconnect_unsub = None
            self.update_interval = None
            if not self._device.is_ready:
                self._trigger_reconnect()
        else:
            if self._reconnect_task and not self._reconnect_task.done():
                self._reconnect_task.cancel()
            self.start_periodic_refresh()
            self._schedule_power_saving_disconnect(delay=3)

    async def shutdown(self) -> None:
        """Disconnect BLE device cleanly and cancel timers."""
        self._is_shutting_down = True

        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()

        if self._idle_disconnect_unsub:
            self._idle_disconnect_unsub()
            self._idle_disconnect_unsub = None

        self._cancel_time_sync_timer()
        if self._time_sync_task and not self._time_sync_task.done():
            self._time_sync_task.cancel()

        if self._unsub_dispatcher:
            self._unsub_dispatcher()
            self._unsub_dispatcher = None

        for code, info in list(self._temp_passcodes.items()):
            unsub = info.get("unsub")
            if callable(unsub):
                unsub()
        self._temp_passcodes.clear()

        self._device.remove_update_callback(self._on_device_update)
        self._device.remove_history_callback(self._on_history_event)
        if hasattr(self._device, "remove_auth_callback"):
            self._device.remove_auth_callback(self._on_device_auth)
        await self._device.disconnect()
