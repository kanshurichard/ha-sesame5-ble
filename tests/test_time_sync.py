from __future__ import annotations

import asyncio
import json
from pathlib import Path
import struct
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.sesame5_ble.button import Sesame5SyncTimeButton
from custom_components.sesame5_ble.const import (
    CONF_ADDRESS,
    CONF_MODEL_ID,
    CONF_READ_ONLY,
    CONF_TIME_SYNC_INTERVAL_DAYS,
    DEFAULT_TIME_SYNC_INTERVAL_DAYS,
    DOMAIN,
    ItemCode,
    ProductModel,
    ResultCode,
    SERVICE_SYNC_TIME,
    TIME_SYNC_MIN_VALID_EPOCH,
)
from custom_components.sesame5_ble.coordinator import Sesame5Coordinator
from custom_components.sesame5_ble.device import Sesame5Device, STATE_READY
from custom_components.sesame5_ble import _get_lock_coordinators_from_call
from homeassistant.exceptions import HomeAssistantError


class _FakeEntry:
    def __init__(self, data=None, options=None, entry_id="entry-1"):
        self.data = data or {
            CONF_ADDRESS: "AA:BB:CC:DD:EE:01",
            CONF_MODEL_ID: ProductModel.SESAME_5.value,
        }
        self.options = options or {}
        self.entry_id = entry_id
        self.domain = DOMAIN
        self.runtime_data = None


def _make_hass(loop):
    hass = MagicMock()
    hass.loop = loop
    hass.data = {}
    hass.async_create_task = lambda coro: loop.create_task(coro)
    return hass


class TestTimeSync(unittest.IsolatedAsyncioTestCase):
    async def test_login_response_parses_rtc_and_offset(self):
        loop = asyncio.get_running_loop()
        hass = _make_hass(loop)
        dev = Sesame5Device(
            "AA:BB:CC:DD:EE:01",
            bytes(16),
            hass,
            model_id=ProductModel.SESAME_5.value,
        )
        now = 1797735125.0
        rtc_ts = int(now + 63)  # lock is +63s ahead
        with patch("custom_components.sesame5_ble.device.time.time", return_value=now):
            await dev._handle_response(
                ItemCode.LOGIN.value,
                ResultCode.SUCCESS.value,
                struct.pack("<I", rtc_ts),
            )

        self.assertTrue(dev._logged_in.is_set())
        self.assertEqual(dev.last_rtc_timestamp, rtc_ts)
        self.assertAlmostEqual(dev.last_rtc_offset, 63.0, places=2)
        self.assertEqual(dev.last_time_check_at, now)

    async def test_sync_time_sends_4byte_le_unix_timestamp_encrypted(self):
        loop = asyncio.get_running_loop()
        hass = _make_hass(loop)
        dev = Sesame5Device(
            "AA:BB:CC:DD:EE:01",
            bytes(16),
            hass,
            model_id=ProductModel.SESAME_5.value,
        )
        dev._state = STATE_READY
        dev.send_command = AsyncMock(return_value=(ResultCode.SUCCESS, b""))

        target_ts = 1797735062
        synced = await dev.sync_time(target_ts)

        self.assertEqual(synced, target_ts)
        dev.send_command.assert_awaited_once_with(
            ItemCode.TIME,
            struct.pack("<I", target_ts),
            is_encrypted=True,
        )
        self.assertEqual(dev.last_rtc_timestamp, target_ts)
        self.assertEqual(dev.last_rtc_offset, 0.0)
        self.assertEqual(dev.last_time_sync_at, float(target_ts))

    async def test_sync_time_rejects_keypad_and_invalid_clock(self):
        loop = asyncio.get_running_loop()
        hass = _make_hass(loop)
        keypad = Sesame5Device(
            "AA:BB:CC:DD:EE:02",
            bytes(16),
            hass,
            model_id=ProductModel.SESAME_TOUCH_2_PRO.value,
        )
        with self.assertRaises(RuntimeError):
            await keypad.sync_time(1797735062)

        lock = Sesame5Device(
            "AA:BB:CC:DD:EE:01",
            bytes(16),
            hass,
            model_id=ProductModel.SESAME_5.value,
        )
        with self.assertRaises(ValueError):
            await lock.sync_time(TIME_SYNC_MIN_VALID_EPOCH - 10)

    async def test_coordinator_auto_syncs_on_large_drift_and_skips_small(self):
        loop = asyncio.get_running_loop()
        hass = _make_hass(loop)
        entry = _FakeEntry()
        dev = Sesame5Device(
            "AA:BB:CC:DD:EE:01",
            bytes(16),
            hass,
            model_id=ProductModel.SESAME_5.value,
        )
        dev._state = STATE_READY
        dev.send_command = AsyncMock(return_value=(ResultCode.SUCCESS, b""))
        coord = Sesame5Coordinator(hass, entry, dev)
        coord._ensure_connected = AsyncMock()
        coord.async_set_updated_data = MagicMock()

        try:
            with patch("custom_components.sesame5_ble.coordinator.async_call_later", return_value=lambda: None):
                # Small drift (3s) should NOT auto-sync
                dev._last_rtc_offset = 3.0
                dev._last_time_check_at = time.time()
                await coord._async_check_time_drift_after_auth()
                dev.send_command.assert_not_awaited()

                # Large drift (+18s) SHOULD auto-sync
                dev._last_rtc_offset = 18.0
                await coord._async_check_time_drift_after_auth()
                dev.send_command.assert_awaited_once()
                args, kwargs = dev.send_command.await_args
                self.assertEqual(args[0], ItemCode.TIME)
                self.assertEqual(len(args[1]), 4)
                self.assertTrue(kwargs.get("is_encrypted"))
        finally:
            await coord.shutdown()

    async def test_coordinator_read_only_allows_auto_and_manual_time_sync(self):
        loop = asyncio.get_running_loop()
        hass = _make_hass(loop)
        entry = _FakeEntry(options={CONF_READ_ONLY: True})
        dev = Sesame5Device(
            "AA:BB:CC:DD:EE:01",
            bytes(16),
            hass,
            model_id=ProductModel.SESAME_5.value,
        )
        dev._state = STATE_READY
        dev.send_command = AsyncMock(return_value=(ResultCode.SUCCESS, b""))
        coord = Sesame5Coordinator(hass, entry, dev)
        coord._ensure_connected = AsyncMock()
        coord.async_set_updated_data = MagicMock()

        try:
            with patch("custom_components.sesame5_ble.coordinator.async_call_later", return_value=lambda: None):
                dev._last_rtc_offset = 60.0
                await coord._async_check_time_drift_after_auth()
                self.assertEqual(dev.send_command.await_count, 1)
                self.assertEqual(dev.send_command.await_args.args[0], ItemCode.TIME)

                await coord.async_sync_time()
                self.assertEqual(dev.send_command.await_count, 2)
                self.assertEqual(dev.send_command.await_args.args[0], ItemCode.TIME)
        finally:
            await coord.shutdown()

    async def test_fallback_timer_chunks_7_days_and_resets_on_login_check(self):
        loop = asyncio.get_running_loop()
        hass = _make_hass(loop)
        entry = _FakeEntry(options={CONF_TIME_SYNC_INTERVAL_DAYS: DEFAULT_TIME_SYNC_INTERVAL_DAYS})
        dev = Sesame5Device(
            "AA:BB:CC:DD:EE:01",
            bytes(16),
            hass,
            model_id=ProductModel.SESAME_5.value,
        )
        dev.send_command = AsyncMock(return_value=(ResultCode.SUCCESS, b""))
        coord = Sesame5Coordinator(hass, entry, dev)
        coord._ensure_connected = AsyncMock()
        coord.async_set_updated_data = MagicMock()

        scheduled: list[tuple[float, object]] = []

        def fake_call_later(_hass, delay, cb):
            scheduled.append((delay, cb))
            return lambda: None

        try:
            with patch("custom_components.sesame5_ble.coordinator.async_call_later", side_effect=fake_call_later):
                coord._reset_time_sync_timer()
                self.assertEqual(len(scheduled), 1)
                self.assertEqual(scheduled[0][0], 86400.0)
                first_deadline = coord._time_sync_deadline

                # Firing before deadline should only reschedule next chunk, not write TIME
                _, cb = scheduled[-1]
                cb(None)
                self.assertEqual(len(scheduled), 2)
                dev.send_command.assert_not_awaited()

                # Simulate LOGIN time read -> resets deadline forward
                dev._last_time_check_at = time.time()
                dev._last_rtc_offset = 0.0
                coord._on_device_auth()
                await asyncio.sleep(0)
                self.assertGreaterEqual(coord._time_sync_deadline, first_deadline)

                # Simulate deadline elapsed -> triggers forced sync
                coord._time_sync_deadline = time.monotonic() - 1.0
                _, cb = scheduled[-1]
                cb(None)
                await asyncio.sleep(0.05)
                dev.send_command.assert_awaited_once()
                self.assertEqual(dev.send_command.await_args.args[0], ItemCode.TIME)
        finally:
            await coord.shutdown()

    async def test_fallback_timer_disabled_when_interval_zero(self):
        loop = asyncio.get_running_loop()
        hass = _make_hass(loop)
        entry = _FakeEntry(options={CONF_TIME_SYNC_INTERVAL_DAYS: 0})
        dev = Sesame5Device(
            "AA:BB:CC:DD:EE:01",
            bytes(16),
            hass,
            model_id=ProductModel.SESAME_5.value,
        )
        coord = Sesame5Coordinator(hass, entry, dev)
        try:
            with patch("custom_components.sesame5_ble.coordinator.async_call_later") as mock_later:
                coord._reset_time_sync_timer()
                mock_later.assert_not_called()
                self.assertIsNone(coord._time_sync_deadline)
        finally:
            await coord.shutdown()

    async def test_button_press_and_lock_service_target_resolution(self):
        loop = asyncio.get_running_loop()
        hass = _make_hass(loop)

        lock_entry = _FakeEntry(
            data={CONF_ADDRESS: "AA:BB:CC:DD:EE:01", CONF_MODEL_ID: ProductModel.SESAME_5.value},
            entry_id="lock-1",
        )
        keypad_entry = _FakeEntry(
            data={CONF_ADDRESS: "AA:BB:CC:DD:EE:02", CONF_MODEL_ID: ProductModel.SESAME_TOUCH_2_PRO.value},
            entry_id="kp-1",
        )
        lock_dev = Sesame5Device("AA:BB:CC:DD:EE:01", bytes(16), hass, model_id=ProductModel.SESAME_5.value)
        kp_dev = Sesame5Device("AA:BB:CC:DD:EE:02", bytes(16), hass, model_id=ProductModel.SESAME_TOUCH_2_PRO.value)
        lock_coord = Sesame5Coordinator(hass, lock_entry, lock_dev)
        kp_coord = Sesame5Coordinator(hass, keypad_entry, kp_dev)
        lock_entry.runtime_data = lock_coord
        keypad_entry.runtime_data = kp_coord
        lock_coord.async_sync_time = AsyncMock(return_value=1797735062)
        lock_coord.data = MagicMock(
            clock_offset=0.0,
            last_time_check=1797735062.0,
            last_time_sync=1797735062.0,
            last_sync_previous_offset=-15.25,
            last_sync_reason="button",
        )
        hass.config_entries.async_entries = lambda domain: [lock_entry, keypad_entry]

        try:
            btn = Sesame5SyncTimeButton(lock_coord, lock_entry)
            await btn.async_press()
            lock_coord.async_sync_time.assert_awaited_once_with(reason="button")
            attrs = btn.extra_state_attributes
            self.assertEqual(attrs["last_sync_previous_offset_seconds"], -15.25)
            self.assertEqual(attrs["last_sync_reason"], "button")

            # Unspecified target auto-selects the single lock (ignores keypad)
            call_empty = MagicMock(data={})
            self.assertEqual(_get_lock_coordinators_from_call(hass, call_empty), [lock_coord])

            # Targeting keypad raises translated target_not_lock
            call_kp = MagicMock(data={"address": "AA:BB:CC:DD:EE:02"})
            with self.assertRaises(HomeAssistantError) as ctx:
                _get_lock_coordinators_from_call(hass, call_kp)
            self.assertEqual(ctx.exception.translation_key, "target_not_lock")
        finally:
            await lock_coord.shutdown()
            await kp_coord.shutdown()

    def test_translations_contain_all_time_sync_keys(self):
        base = Path(__file__).resolve().parent.parent / "custom_components" / "sesame5_ble"
        for rel in ("strings.json", "translations/en.json", "translations/zh-Hans.json", "translations/ja.json"):
            data = json.loads((base / rel).read_text(encoding="utf-8"))
            self.assertIn("time_sync_interval_days", data["options"]["step"]["init"]["data"])
            self.assertIn("sync_time", data["entity"]["button"])
            self.assertIn(SERVICE_SYNC_TIME, data["services"])
            for exc_key in (
                "target_not_lock",
                "multiple_locks_unspecified",
                "lock_not_found",
                "invalid_system_time",
            ):
                self.assertIn(exc_key, data["exceptions"])


if __name__ == "__main__":
    unittest.main()
