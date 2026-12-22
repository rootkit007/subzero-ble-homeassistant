"""Tests for GATT connect error handling."""

from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from bleak.exc import BleakError
except ModuleNotFoundError:  # pragma: no cover
    _exc = types.ModuleType("bleak.exc")

    class BleakError(Exception):
        """Stand-in when bleak is not installed."""

    _exc.BleakError = BleakError
    sys.modules.setdefault("bleak", types.ModuleType("bleak"))
    sys.modules["bleak.exc"] = _exc

if "bleak_retry_connector" not in sys.modules:
    try:
        import bleak_retry_connector  # noqa: F401
    except ModuleNotFoundError:
        _brc = types.ModuleType("bleak_retry_connector")

        class BleakClientWithServiceCache:
            """Stand-in when bleak-retry-connector is not installed."""

        async def establish_connection(*_args: object, **_kwargs: object):
            raise AssertionError("establish_connection should be patched")

        _brc.BleakClientWithServiceCache = BleakClientWithServiceCache
        _brc.establish_connection = establish_connection
        sys.modules["bleak_retry_connector"] = _brc

try:
    from custom_components.subzero_ble.client import (
        SubZeroBleClient,
        SubZeroInvalidPin,
    )
except ModuleNotFoundError:
    # Allow `python3 -m unittest` without Home Assistant installed.
    _pkg_dir = Path(__file__).resolve().parents[1] / "custom_components" / "subzero_ble"
    _parent = types.ModuleType("custom_components")
    _parent.__path__ = [str(_pkg_dir.parent)]
    sys.modules.setdefault("custom_components", _parent)
    _pkg = types.ModuleType("custom_components.subzero_ble")
    _pkg.__path__ = [str(_pkg_dir)]
    sys.modules["custom_components.subzero_ble"] = _pkg
    from custom_components.subzero_ble.client import (
        SubZeroBleClient,
        SubZeroInvalidPin,
    )

from custom_components.subzero_ble.const import CHAR_D5_UUID, CHAR_D7_UUID

ADDRESS = "00:06:80:2D:15:F5"
PIN = "123456"


def _ble_device() -> SimpleNamespace:
    return SimpleNamespace(name="SZG DEU2450C", address=ADDRESS, rssi=None)


def _connected_gatt_client() -> MagicMock:
    client = MagicMock()
    client.is_connected = True
    client.services = []
    client.mtu_size = 23
    return client


def _char(uuid: str) -> SimpleNamespace:
    return SimpleNamespace(
        uuid=uuid,
        properties=["read", "write", "indicate"],
        handle=1,
        descriptors=[],
    )


def _gatt_with_channels(*uuids: str) -> MagicMock:
    client = _connected_gatt_client()
    client.services = [
        SimpleNamespace(characteristics=[_char(uuid) for uuid in uuids])
    ]
    return client


class RequireConnectedTests(unittest.TestCase):
    def test_require_connected_raises_bleak_error_when_link_dropped(self) -> None:
        """A drop during settle used to surface as AssertionError with no message."""
        client = SubZeroBleClient(_ble_device(), pin=PIN)

        with self.assertRaisesRegex(BleakError, "Sub-Zero disconnected"):
            client._require_connected()

        gatt = _connected_gatt_client()
        gatt.is_connected = False
        client._client = gatt
        with self.assertRaisesRegex(BleakError, "Sub-Zero disconnected"):
            client._require_connected()


class ConnectSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_ensure_paired_after_disconnect_is_bleak_error(self) -> None:
        """Pairing after an unexpected drop must not raise a bare AssertionError."""
        client = SubZeroBleClient(_ble_device(), pin=PIN)

        with self.assertRaisesRegex(BleakError, "Sub-Zero disconnected"):
            await client._ensure_paired()

    async def test_connect_drop_during_settle_is_bleak_error(self) -> None:
        """If the fridge drops the link during LINK_SETTLE, report a disconnect."""
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        gatt = _connected_gatt_client()

        async def drop_during_settle(_seconds: float) -> None:
            client._disconnected(gatt)

        with (
            patch(
                "custom_components.subzero_ble.client.establish_connection",
                new=AsyncMock(return_value=gatt),
            ),
            patch(
                "custom_components.subzero_ble.client.asyncio.sleep",
                new=drop_during_settle,
            ),
            self.assertLogs(
                "custom_components.subzero_ble.client", level="WARNING"
            ) as logs,
        ):
            with self.assertRaisesRegex(BleakError, "Sub-Zero disconnected"):
                await client._connect_and_setup()
        self.assertTrue(
            any("Disconnected from Sub-Zero" in line for line in logs.output)
        )


class WriteDisplayPinTests(unittest.IsolatedAsyncioTestCase):
    def _client_with_channels(self, *uuids: str) -> SubZeroBleClient:
        client = SubZeroBleClient(_ble_device())
        client._client = _gatt_with_channels(*uuids)
        return client

    async def test_d7_accepted_skips_d5(self) -> None:
        """Unauthenticated D7 is enough; do not touch encrypted D5."""
        client = self._client_with_channels(CHAR_D7_UUID, CHAR_D5_UUID)
        with patch.object(
            client, "_try_display_pin_on_channel", new_callable=AsyncMock
        ) as mock_try:
            mock_try.return_value = "accepted"
            await client._write_display_pin(20)
        self.assertEqual(mock_try.await_count, 1)
        self.assertEqual(
            str(mock_try.await_args.args[0].uuid).lower(), CHAR_D7_UUID
        )

    async def test_d7_rejected_falls_through_to_d5(self) -> None:
        """If D7 does not accept the verb, try control channel D5."""
        client = self._client_with_channels(CHAR_D7_UUID, CHAR_D5_UUID)
        with patch.object(
            client, "_try_display_pin_on_channel", new_callable=AsyncMock
        ) as mock_try:
            mock_try.side_effect = ["rejected", "accepted"]
            await client._write_display_pin(20)
        self.assertEqual(mock_try.await_count, 2)
        self.assertEqual(
            [str(call.args[0].uuid).lower() for call in mock_try.await_args_list],
            [CHAR_D7_UUID, CHAR_D5_UUID],
        )

    async def test_d7_not_paired_falls_through_to_d5(self) -> None:
        """A D7 write error must not skip the D5 attempt."""
        client = self._client_with_channels(CHAR_D7_UUID, CHAR_D5_UUID)
        with patch.object(
            client, "_try_display_pin_on_channel", new_callable=AsyncMock
        ) as mock_try:
            mock_try.side_effect = [
                BleakError("[org.bluez.Error.NotPermitted] Not paired"),
                "accepted",
            ]
            await client._write_display_pin(20)
        self.assertEqual(mock_try.await_count, 2)

    async def test_missing_d7_uses_d5(self) -> None:
        """Fridge-pattern GATT without D7 still shows the PIN on D5."""
        client = self._client_with_channels(CHAR_D5_UUID)
        with patch.object(
            client, "_try_display_pin_on_channel", new_callable=AsyncMock
        ) as mock_try:
            mock_try.return_value = "accepted"
            await client._write_display_pin(20)
        self.assertEqual(mock_try.await_count, 1)
        self.assertEqual(
            str(mock_try.await_args.args[0].uuid).lower(), CHAR_D5_UUID
        )

    async def test_d7_no_ack_then_d5_not_paired_raises(self) -> None:
        """IT30CI unpaired: D7 silent, D5 Not paired — raise the D5 error."""
        client = self._client_with_channels(CHAR_D7_UUID, CHAR_D5_UUID)
        not_paired = BleakError("[org.bluez.Error.NotPermitted] Not paired")
        with patch.object(
            client, "_try_display_pin_on_channel", new_callable=AsyncMock
        ) as mock_try:
            mock_try.side_effect = ["wrote", not_paired]
            with self.assertRaisesRegex(BleakError, "Not paired"):
                await client._write_display_pin(20)

    async def test_neither_channel_in_gatt_table(self) -> None:
        client = self._client_with_channels()
        with self.assertRaisesRegex(BleakError, "D7 and D5 are not in the GATT table"):
            await client._write_display_pin(20)


class StaleGattClientTests(unittest.IsolatedAsyncioTestCase):
    """Issue #36: indications from a replaced GATT client doubled every fragment."""

    async def test_indications_from_replaced_client_are_ignored(self) -> None:
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        d7 = _char(CHAR_D7_UUID)
        old_gatt = _gatt_with_channels(CHAR_D7_UUID)
        new_gatt = _gatt_with_channels(CHAR_D7_UUID)
        handlers = []
        for gatt in (old_gatt, new_gatt):
            gatt.start_notify = AsyncMock(
                side_effect=lambda _char, cb: handlers.append(cb)
            )
            client._client = gatt
            client._subscribed.clear()
            await client._subscribe(d7)
        old_handler, new_handler = handlers

        loop = asyncio.get_running_loop()
        client._response_future = loop.create_future()
        client._expect_uuid = CHAR_D7_UUID.lower()
        # BlueZ delivers each fragment to both clients, old one first.
        for fragment in (b'{"status":0,"resp":{"ref_set', b'_temp":38}}\n'):
            old_handler(d7, bytearray(fragment))
            new_handler(d7, bytearray(fragment))
        raw = await asyncio.wait_for(client._response_future, timeout=1)

        self.assertEqual(raw, b'{"status":0,"resp":{"ref_set_temp":38}}')

    async def test_connect_and_setup_closes_leftover_client(self) -> None:
        """A connected client with no poll channel must not stay subscribed."""
        client = SubZeroBleClient(_ble_device())
        leftover = _connected_gatt_client()
        leftover.disconnect = AsyncMock()
        leftover.stop_notify = AsyncMock()
        client._client = leftover
        client._subscribed.add(CHAR_D7_UUID.lower())
        fresh = _connected_gatt_client()
        fresh.services = [
            SimpleNamespace(uuid="svc", characteristics=[_char(CHAR_D7_UUID)])
        ]
        fresh.start_notify = AsyncMock()

        with (
            patch(
                "custom_components.subzero_ble.client.establish_connection",
                new=AsyncMock(return_value=fresh),
            ),
            patch(
                "custom_components.subzero_ble.client.asyncio.sleep",
                new=AsyncMock(),
            ),
        ):
            await client._connect_and_setup()

        # Subscriptions are kept across the close so a reused client
        # object is not re-subscribed; the fresh client's subscribe bumps
        # the handler generation, dropping the leftover's watchers.
        leftover.stop_notify.assert_not_awaited()
        leftover.disconnect.assert_awaited_once()
        self.assertIs(client._client, fresh)
        self.assertEqual(client._poll_channel.uuid, CHAR_D7_UUID)

    async def test_many_replaced_clients_warn_once_each(self) -> None:
        """Issue #41: three stale clients tripled every fragment.

        Superseded handler generations are now dropped silently before
        the identity check, so no stale-client warnings are expected.
        """
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        d7 = _char(CHAR_D7_UUID)
        handlers = []
        for _ in range(4):
            gatt = _gatt_with_channels(CHAR_D7_UUID)
            gatt.start_notify = AsyncMock(
                side_effect=lambda _char, cb: handlers.append(cb)
            )
            client._client = gatt
            client._subscribed.clear()
            await client._subscribe(d7)

        loop = asyncio.get_running_loop()
        client._response_future = loop.create_future()
        client._expect_uuid = CHAR_D7_UUID.lower()
        for fragment in (b'{"status":0,', b'"resp":{"ref_set', b'_temp":38}}\n'):
            for handler in handlers:
                handler(d7, bytearray(fragment))
        raw = await asyncio.wait_for(client._response_future, timeout=1)

        self.assertEqual(raw, b'{"status":0,"resp":{"ref_set_temp":38}}')
        self.assertEqual(client._dropped_duplicate_indications, 0)


class ConnectTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_timeout_has_a_message(self) -> None:
        """Issue #41: a connect timeout used to log an empty error."""
        client = SubZeroBleClient(_ble_device(), pin=PIN)

        async def hang(*_args: object, **_kwargs: object) -> None:
            await asyncio.sleep(10)

        with (
            patch(
                "custom_components.subzero_ble.client.establish_connection",
                new=hang,
            ),
            patch("custom_components.subzero_ble.client.CONNECT_TIMEOUT", 0.01),
        ):
            with self.assertRaisesRegex(
                BleakError, f"Timed out after 0s connecting to Sub-Zero {ADDRESS}"
            ):
                await client._connect_and_setup()


class DuplicateIndicationTests(unittest.IsolatedAsyncioTestCase):
    """BlueZ delivering each fragment twice must not splice the frame."""

    async def test_consecutive_duplicate_fragments_are_dropped(self) -> None:
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        d7 = _char(CHAR_D7_UUID)
        loop = asyncio.get_running_loop()
        client._response_future = loop.create_future()
        client._expect_uuid = CHAR_D7_UUID.lower()
        with self.assertLogs(
            "custom_components.subzero_ble.client", level="WARNING"
        ):
            for fragment in (
                b'{"status":0,"resp":{"wash_cycle_on":true,',
                b'"wash_time_remaining":42}}\n',
            ):
                client._notification_handler(d7, bytearray(fragment))
                client._notification_handler(d7, bytearray(fragment))
        raw = await asyncio.wait_for(client._response_future, timeout=1)
        self.assertEqual(
            raw,
            b'{"status":0,"resp":{"wash_cycle_on":true,'
            b'"wash_time_remaining":42}}',
        )
        self.assertEqual(client._dropped_duplicate_indications, 2)

    async def test_repeat_after_window_is_kept(self) -> None:
        """An identical fragment later is payload content, not a copy."""
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        d7 = _char(CHAR_D7_UUID)
        fragment = b'{"status":0,"resp":{"a":'
        loop = asyncio.get_running_loop()
        client._response_future = loop.create_future()
        client._expect_uuid = CHAR_D7_UUID.lower()
        client._notification_handler(d7, bytearray(fragment))
        # Age the last-accepted stamp past the dedupe window.
        uuid = CHAR_D7_UUID.lower()
        data, stamp = client._last_indication[uuid]
        client._last_indication[uuid] = (data, stamp - 10)
        client._notification_handler(d7, bytearray(fragment))
        client._notification_handler(d7, bytearray(b"1}}\n"))
        raw = await asyncio.wait_for(client._response_future, timeout=1)
        self.assertEqual(raw, fragment + fragment + b"1}}")
        self.assertEqual(client._dropped_duplicate_indications, 0)


class StrictPollParseTests(unittest.TestCase):
    """A garbled/empty poll response is a failure, not empty success."""

    def setUp(self) -> None:
        self.client = SubZeroBleClient(_ble_device(), pin=PIN)

    def test_garbled_poll_raises(self) -> None:
        with self.assertRaisesRegex(BleakError, "could not be decoded"):
            self.client._parse_payload(
                b'{},"service_mode":0,"time":"2026-12-20"', strict=True
            )

    def test_empty_poll_raises(self) -> None:
        with self.assertRaisesRegex(BleakError, "no state fields"):
            self.client._parse_payload(b'{"status":0,"resp":{}}', strict=True)

    def test_error_status_poll_raises(self) -> None:
        with self.assertRaisesRegex(BleakError, "returned status 1"):
            self.client._parse_payload(
                b'{"status":1,"resp":{}}', strict=True
            )

    def test_invalid_pin_poll_raises_invalid_pin(self) -> None:
        with self.assertRaises(SubZeroInvalidPin):
            self.client._parse_payload(
                b'{"status":302,"resp":{"lockout_duration":30}}',
                strict=True,
            )


class BufferResyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_overflow_keeps_newest_frame_start(self) -> None:
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        d7 = _char(CHAR_D7_UUID)
        loop = asyncio.get_running_loop()
        client._response_future = loop.create_future()
        client._expect_uuid = CHAR_D7_UUID.lower()
        frame = b'{"status":0,"resp":{"wash_cycle_on":true}}\n'
        with (
            patch(
                "custom_components.subzero_ble.client.MAX_FRAME_BYTES",
                len(frame) + 8,
            ),
            self.assertLogs(
                "custom_components.subzero_ble.client", level="WARNING"
            ),
        ):
            client._notification_handler(d7, bytearray(b"x" * 64 + frame))
        raw = await asyncio.wait_for(client._response_future, timeout=1)
        self.assertEqual(raw, frame.rstrip(b"\n"))


class ResubscribeTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_client_object_is_not_resubscribed_after_drop(self) -> None:
        """Re-running start_notify on a cached client stacks BlueZ watchers."""
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        d7 = _char(CHAR_D7_UUID)
        gatt = _gatt_with_channels(CHAR_D7_UUID)
        gatt.start_notify = AsyncMock()
        client._client = gatt
        await client._subscribe(d7)
        # Unexpected drop, then the same cached client object reconnects.
        client._disconnected(gatt)
        client._client = gatt
        await client._subscribe(d7)
        gatt.start_notify.assert_awaited_once()

    async def test_new_client_object_subscribes_afresh(self) -> None:
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        d7 = _char(CHAR_D7_UUID)
        first = _gatt_with_channels(CHAR_D7_UUID)
        first.start_notify = AsyncMock()
        client._client = first
        await client._subscribe(d7)
        client._disconnected(first)
        second = _gatt_with_channels(CHAR_D7_UUID)
        second.start_notify = AsyncMock()
        client._client = second
        await client._subscribe(d7)
        second.start_notify.assert_awaited_once()


class WatcherStackingTests(unittest.IsolatedAsyncioTestCase):
    async def test_superseded_watcher_on_same_client_is_ignored(self) -> None:
        """Stacked watchers on a reused client object: only newest feeds."""
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        d7 = _char(CHAR_D7_UUID)
        gatt = _gatt_with_channels(CHAR_D7_UUID)
        handlers = []
        gatt.start_notify = AsyncMock(
            side_effect=lambda _char, cb: handlers.append(cb)
        )
        client._client = gatt
        await client._subscribe(d7)
        # Deliberate full disconnect forgets the record; reconnecting the
        # same object subscribes again, stacking a second watcher.
        client._subscribed.clear()
        client._subscribed_client = None
        await client._subscribe(d7)
        old_handler, new_handler = handlers

        loop = asyncio.get_running_loop()
        client._response_future = loop.create_future()
        client._expect_uuid = CHAR_D7_UUID.lower()
        for fragment in (b'{"status":0,"resp":{"a":', b"1}}\n"):
            old_handler(d7, bytearray(fragment))
            new_handler(d7, bytearray(fragment))
        raw = await asyncio.wait_for(client._response_future, timeout=1)
        self.assertEqual(raw, b'{"status":0,"resp":{"a":1}}')
        # Dropped by generation, not by duplicate suppression.
        self.assertEqual(client._dropped_duplicate_indications, 0)

    async def test_keep_subscriptions_disconnect_does_not_resubscribe(self) -> None:
        """Encrypt-reconnect cycle must not stack another watcher."""
        client = SubZeroBleClient(_ble_device(), pin=PIN)
        d7 = _char(CHAR_D7_UUID)
        gatt = _gatt_with_channels(CHAR_D7_UUID)
        gatt.start_notify = AsyncMock()
        gatt.stop_notify = AsyncMock()
        gatt.disconnect = AsyncMock()
        client._client = gatt
        await client._subscribe(d7)
        await client._disconnect_unlocked(keep_subscriptions=True)
        gatt.stop_notify.assert_not_awaited()
        gatt.disconnect.assert_awaited_once()
        # Same cached client object reconnects.
        client._client = gatt
        await client._subscribe(d7)
        gatt.start_notify.assert_awaited_once()


class EmptyGattConnectTests(unittest.IsolatedAsyncioTestCase):
    """Connected with zero GATT services must retry, not proceed.

    Dec 22, 2026: BlueZ service cache empty + marginal link (-95 dBm);
    establish_connection reported Connected with no characteristics, the
    client burned its pairing/encrypt reconnects, then failed at
    poll-channel select with "Discovered characteristics: []".
    """

    def _empty_client(self) -> MagicMock:
        gatt = _connected_gatt_client()
        gatt.disconnect = AsyncMock()
        gatt.stop_notify = AsyncMock()
        return gatt

    async def test_empty_gatt_then_good_gatt_recovers(self) -> None:
        client = SubZeroBleClient(_ble_device())
        empty = self._empty_client()
        fresh = _connected_gatt_client()
        fresh.services = [
            SimpleNamespace(uuid="svc", characteristics=[_char(CHAR_D7_UUID)])
        ]
        fresh.start_notify = AsyncMock()
        establish = AsyncMock(side_effect=[empty, fresh])
        with (
            patch(
                "custom_components.subzero_ble.client.establish_connection",
                new=establish,
            ),
            patch(
                "custom_components.subzero_ble.client.asyncio.sleep",
                new=AsyncMock(),
            ),
        ):
            await client._connect_and_setup()
        self.assertEqual(establish.await_count, 2)
        empty.disconnect.assert_awaited_once()
        self.assertIs(client._client, fresh)
        self.assertEqual(client._poll_channel.uuid, CHAR_D7_UUID)

    async def test_empty_gatt_exhausts_attempts(self) -> None:
        client = SubZeroBleClient(_ble_device())
        establish = AsyncMock(side_effect=lambda *a, **k: self._empty_client())
        with (
            patch(
                "custom_components.subzero_ble.client.establish_connection",
                new=establish,
            ),
            patch(
                "custom_components.subzero_ble.client.asyncio.sleep",
                new=AsyncMock(),
            ),
            patch(
                "custom_components.subzero_ble.client.EMPTY_GATT_CONNECT_ATTEMPTS",
                3,
            ),
        ):
            with self.assertRaisesRegex(BleakError, "no Sub-Zero characteristics"):
                await client._connect_and_setup()
        self.assertEqual(establish.await_count, 3)
