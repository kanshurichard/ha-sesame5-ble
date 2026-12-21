"""Tests for post-unlock/lock history sync decoupling, security, and edge cases."""

from __future__ import annotations

import asyncio
import struct
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import tests  # Preload HA stubs
from custom_components.sesame5_ble.const import (
    HistoryTagType,
    HistoryType,
    ItemCode,
    OpCode,
    PacketType,
    ProductModel,
    ResultCode,
    SIGNAL_SESAME_HISTORY_UPDATE,
)
from custom_components.sesame5_ble.coordinator import Sesame5Coordinator, Sesame5State
from custom_components.sesame5_ble.device import STATE_READY, Sesame5Device
from custom_components.sesame5_ble.helpers import Sesame5HistoryRecord
from custom_components.sesame5_ble.sensor import (
    Sesame5LastOperationSensor,
    Sesame5LastOperationTimeSensor,
)


def _make_history_resp(record_id: int, hist_type: int, timestamp: int, tag_type: int | None = None) -> bytes:
    """Build ItemCode.HISTORY response payload (excluding leading result byte)."""
    if tag_type == HistoryTagType.OPEN_SENSOR.value:
        tag = struct.pack(
            "<BB16sHHBB", 0, HistoryTagType.OPEN_SENSOR.value, b"\x99" * 16, 3000, 3000, 0x5B, 0xFF
        )
        return struct.pack("<iBI7s", record_id, 0, timestamp, b"\x00" * 7) + tag
    if tag_type is not None:
        tag = struct.pack("<BB16s", 0, tag_type, b"\x11" * 16)
        return struct.pack("<iBI7s", record_id, hist_type, timestamp, b"\x00" * 7) + tag
    return struct.pack("<iBI7sB", record_id, hist_type, timestamp, b"\x00" * 7, 0)


class TestHistorySyncRobustness(unittest.IsolatedAsyncioTestCase):
    """Verify decoupled history handling prevents delays, stale data, and spoofing."""

    async def asyncSetUp(self):
        self.hass = MagicMock()
        self.hass.loop = asyncio.get_running_loop()
        self.hass.async_create_task = asyncio.create_task
        self.device = Sesame5Device(
            "AA:BB:CC:DD:EE:10",
            b"\x00" * 16,
            self.hass,
            model_id=ProductModel.SESAME_5.value,
        )
        self.device._client = MagicMock(is_connected=True)
        self.device._state = STATE_READY

    async def asyncTearDown(self):
        self.device._clear_history_state_wait()
        await self.device.disconnect()

    async def test_seen_history_resolves_pending_state_immediately(self):
        """Replays 21:13:50 -> 21:13:52 log: cached matching history releases state wait immediately."""
        now_ts = int(time.time()) + 16  # Simulate real lock running 16s ahead
        os_close_resp = _make_history_resp(200, 0, now_ts, HistoryTagType.OPEN_SENSOR.value)

        updates = []
        self.device.add_update_callback(lambda: updates.append((self.device.mech_status.is_locked() if self.device.mech_status else None, self.device.history)))

        # 1. History arrives first while lock is still reporting unlocked
        self.device._last_known_locked = False
        self.device._receive_history(os_close_resp)
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0][1].operation_key, "door_close_autolock")

        # 2. Mechanical status confirms locked=True -> starts wait, then same cached history returns
        with patch.object(self.device, "request_history", new_callable=AsyncMock):
            status_locked = struct.pack("<HhhB", 3000, -32768, -86, 0x12)
            await self.device._handle_publish(ItemCode.MECH_STATUS.value, status_locked)
        self.assertIsNotNone(self.device._history_state_timer)
        self.assertTrue(self.device.is_history_hidden)

        # Same record returns immediately from lock -> must clear wait and publish locked + history!
        self.device._receive_history(os_close_resp)
        self.assertIsNone(self.device._history_state_timer)
        self.assertFalse(self.device.is_history_hidden)
        self.assertEqual(len(updates), 2)
        self.assertTrue(updates[1][0])
        self.assertEqual(updates[1][1].operation_key, "door_close_autolock")

    async def test_reconnect_with_seen_history_unhides_history(self):
        """After disconnect during pending wait, reconnect fetching the same record restores visibility."""
        now_ts = int(time.time())
        unlock_resp = _make_history_resp(201, HistoryType.BLE_UNLOCK.value, now_ts, HistoryTagType.PASSWORD.value)

        self.device._receive_history(unlock_resp)
        self.device._start_history_state_wait("lock")
        self.assertTrue(self.device.is_history_hidden)

        # Disconnect resets timer, reconnect fetches same cached record with pending=None
        self.device._reset_session_state()
        self.device._state = STATE_READY
        self.device._receive_history(unlock_resp)
        self.assertFalse(self.device.is_history_hidden)
        self.assertIsNotNone(self.device.history)
        self.assertEqual(self.device.history.operation_key, "passcode_unlock")

    async def test_restore_entity_does_not_resurrect_stale_value_when_hidden(self):
        """When history_hidden=True, operation and time sensors return None instead of old restored data."""
        entry = MagicMock(data={"address": "AA:BB:CC:DD:EE:10"}, options={})
        coord = Sesame5Coordinator(self.hass, entry, self.device)
        coord.data = None

        op_sensor = Sesame5LastOperationSensor(coord, entry)
        time_sensor = Sesame5LastOperationTimeSensor(coord, entry)

        stale_op = MagicMock(state="door_close_autolock", attributes={"source": "auto"})
        stale_ts = MagicMock(state="2026-12-19T13:04:20+00:00")
        op_sensor.async_get_last_state = AsyncMock(return_value=stale_op)
        time_sensor.async_get_last_state = AsyncMock(return_value=stale_ts)

        await op_sensor.async_added_to_hass()
        await time_sensor.async_added_to_hass()
        self.assertEqual(op_sensor.native_value, "door_close_autolock")
        self.assertIsNotNone(time_sensor.native_value)

        # Now hide history during a state transition -> must NOT return stale pre-restart values!
        coord.data = Sesame5State(mech_status=None, mech_settings=None, history=None, history_hidden=True)
        op_sensor._handle_coordinator_update()
        time_sensor._handle_coordinator_update()
        self.assertIsNone(op_sensor.native_value)
        self.assertIsNone(time_sensor.native_value)

        # Even if hidden flag later clears with history still None, stale value stays cleared
        coord.data = Sesame5State(mech_status=None, mech_settings=None, history=None, history_hidden=False)
        self.assertIsNone(op_sensor.native_value)
        self.assertIsNone(time_sensor.native_value)

    async def test_request_history_followup_when_called_mid_flight(self):
        """A state-change request_history() arriving during an in-flight poll triggers one follow-up fetch."""
        calls = 0
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def _mock_send(item_code, payload, is_encrypted=True):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_entered.set()
                await release_first.wait()
            return ResultCode.SUCCESS, _make_history_resp(300 + calls, HistoryType.MANUAL_UNLOCKED.value, int(time.time()))

        with patch.object(self.device, "send_command", new=_mock_send):
            t1 = asyncio.create_task(self.device.request_history())
            await first_entered.wait()
            # State change calls request_history while t1 is still in flight
            await self.device.request_history()
            release_first.set()
            await t1

        self.assertEqual(calls, 2)
        self.assertEqual(self.device.history.record_id, 302)

    async def test_matches_pending_state_with_large_clock_drift_via_record_id(self):
        """A newer record_id satisfies pending state even when lock clock drifted >120s ahead."""
        old_ts = int(time.time()) + 300
        self.device._receive_history(_make_history_resp(500, HistoryType.MANUAL_LOCKED.value, old_ts))
        self.device._start_history_state_wait("unlock")
        self.device._receive_history(
            _make_history_resp(501, HistoryType.BLE_UNLOCK.value, old_ts + 5, HistoryTagType.FINGERPRINT.value)
        )
        self.assertFalse(self.device.is_history_hidden)
        self.assertIsNone(self.device._history_state_timer)
        self.assertEqual(self.device.history.operation_key, "fingerprint_unlock")

    async def test_rejects_unencrypted_history_and_status_frames(self):
        """_on_notify drops plaintext HISTORY responses and MECH_STATUS while accepting INITIAL/LOGIN."""
        fake_hist_resp = _make_history_resp(999, HistoryType.BLE_UNLOCK.value, int(time.time()), HistoryTagType.PASSWORD.value)
        plaintext_hist_packet = (
            bytes([PacketType.BEGINNING | PacketType.PLAINTEXT_END, OpCode.RESPONSE.value, ItemCode.HISTORY.value, ResultCode.SUCCESS.value])
            + fake_hist_resp
        )
        # Send chunked via _rx_buffer mock returning complete unencrypted frame directly
        with patch.object(self.device._rx_buffer, "feed", return_value=(False, plaintext_hist_packet[1:])):
            await self.device._on_notify(MagicMock(), bytearray(plaintext_hist_packet))
        self.assertIsNone(self.device.history)

        # Plaintext INITIAL publish is still accepted
        initial_raw = bytes([OpCode.PUBLISH.value, ItemCode.INITIAL.value]) + b"\x01\x02\x03\x04"
        with patch.object(self.device._rx_buffer, "feed", return_value=(False, initial_raw)):
            await self.device._on_notify(MagicMock(), bytearray(b"\x03" + initial_raw))
        self.assertEqual(self.device._session_token, b"\x01\x02\x03\x04")

        # Plaintext LOGIN response is still accepted
        login_raw = bytes([OpCode.RESPONSE.value, ItemCode.LOGIN.value, ResultCode.SUCCESS.value])
        with patch.object(self.device._rx_buffer, "feed", return_value=(False, login_raw)):
            await self.device._on_notify(MagicMock(), bytearray(b"\x03" + login_raw))
        self.assertTrue(self.device._logged_in.is_set())

        # Plaintext credential list boundary markers (*_FIRST/*_LAST) sent by Touch 2 Pro firmware are accepted
        for marker in (
            ItemCode.SSM_OS3_PASSCODE_FIRST,
            ItemCode.SSM_OS3_PASSCODE_LAST,
            ItemCode.FINGERPRINT_FIRST,
            ItemCode.FINGERPRINT_LAST,
            ItemCode.CARD_FIRST,
            ItemCode.CARD_LAST,
        ):
            marker_raw = bytes([OpCode.PUBLISH.value, marker.value])
            with patch.object(self.device._rx_buffer, "feed", return_value=(False, marker_raw)):
                await self.device._on_notify(MagicMock(), bytearray(b"\x03" + marker_raw))
        self.assertTrue(self.device._passcodes_received.is_set())
        self.assertTrue(self.device._fingerprints_received.is_set())
        self.assertTrue(self.device._cards_received.is_set())

        # Plaintext MECH_STATUS publish must still be dropped
        status_raw = bytes([OpCode.PUBLISH.value, ItemCode.MECH_STATUS.value]) + struct.pack("<HhhB", 3000, 0, 10, 0x12)
        with patch.object(self.device._rx_buffer, "feed", return_value=(False, status_raw)):
            await self.device._on_notify(MagicMock(), bytearray(b"\x03" + status_raw))
        self.assertIsNone(self.device.mech_status)

    async def test_rapid_unlock_then_lock_still_broadcasts_password_unlock(self):
        """Password unlock arriving while pending=='lock' still broadcasts SIGNAL_SESAME_HISTORY_UPDATE."""
        entry = MagicMock(data={"address": "AA:BB:CC:DD:EE:10"}, options={})
        coord = Sesame5Coordinator(self.hass, entry, self.device)

        dispatched = []
        with patch(
            "custom_components.sesame5_ble.coordinator.async_dispatcher_send",
            side_effect=lambda h, sig, payload: dispatched.append((sig, payload)),
        ):
            self.device._start_history_state_wait("lock")
            self.device._receive_history(
                _make_history_resp(600, HistoryType.BLE_UNLOCK.value, int(time.time()), HistoryTagType.PASSWORD.value)
            )
            self.assertTrue(self.device.is_history_hidden)
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0][0], SIGNAL_SESAME_HISTORY_UPDATE)
            self.assertEqual(dispatched[0][1]["history"].operation_key, "passcode_unlock")

        await coord.shutdown()

    async def test_handle_response_parses_late_history_without_waiter(self):
        """ItemCode.HISTORY SUCCESS arriving with no pending future is still parsed."""
        resp_data = _make_history_resp(700, HistoryType.MANUAL_UNLOCKED.value, int(time.time()))
        await self.device._handle_response(ItemCode.HISTORY.value, ResultCode.SUCCESS.value, resp_data)
        self.assertIsNotNone(self.device.history)
        self.assertEqual(self.device.history.record_id, 700)
        self.assertEqual(self.device.history.operation_key, "manual_unlock")

    async def test_bounded_retry_when_old_record_returned(self):
        """If first reply during pending wait is the old record, device schedules a bounded retry."""
        now_ts = int(time.time())
        old_lock = _make_history_resp(800, HistoryType.MANUAL_LOCKED.value, now_ts - 10)
        new_unlock = _make_history_resp(801, HistoryType.MANUAL_UNLOCKED.value, now_ts)

        self.device._receive_history(old_lock)
        self.device._start_history_state_wait("unlock")
        self.assertEqual(self.device._history_retries_remaining, 2)

        with patch("custom_components.sesame5_ble.device.HISTORY_RETRY_DELAY", 0.02):
            with patch.object(self.device, "request_history", new_callable=AsyncMock) as mock_req:
                # Receiving old record schedules 1 retry
                self.device._receive_history(old_lock)
                self.assertEqual(self.device._history_retries_remaining, 1)
                await asyncio.sleep(0.05)
                mock_req.assert_awaited_once()

        # New unlock resolves immediately and cancels any wait timer
        self.device._receive_history(new_unlock)
        self.assertFalse(self.device.is_history_hidden)
        self.assertIsNone(self.device._history_state_timer)
        self.assertEqual(self.device.history.operation_key, "manual_unlock")


if __name__ == "__main__":
    unittest.main()
