"""Bluetooth Low Energy link to BLE OBD adapters (e.g. OBDLink CX, Vgate iCar Pro BLE).

BLE adapters don't show up as a serial port. They expose a GATT service with
one characteristic that *notifies* (adapter -> Mac) and one you *write* to
(Mac -> adapter). :class:`BLELink` wraps that in a blocking byte stream, and
``open_mechanic.serial_handlers.protocol_ble`` turns it into a pyserial port,
so python-obd talks to ``ble://...`` exactly like to a USB adapter.

The characteristics are picked automatically (first service that has both a
notify and a write characteristic, preferring the common 0xFFF0 service), so no
UUIDs need to be configured. Requires ``pip install -e ".[ble]"`` (bleak).
On macOS the terminal app needs Bluetooth permission (System Settings ->
Privacy & Security -> Bluetooth).
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import re
import threading
from collections.abc import Iterable
from typing import Any

logger = logging.getLogger(__name__)

NAME_HINTS: tuple[str, ...] = (
    "OBD",
    "OBDLINK",
    "VLINK",
    "V-LINK",
    "VGATE",
    "ICAR",
    "ELM",
    "VEEPEAK",
    "KONNWEI",
)
PREFERRED_SERVICE = "0000fff0-0000-1000-8000-00805f9b34fb"
_ADDRESS_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$|^[0-9A-Fa-f-]{36}$")


class BLEError(OSError):
    """Raised when the BLE adapter cannot be found or used."""


def _load_bleak() -> Any:
    try:
        return importlib.import_module("bleak")
    except ImportError as exc:
        raise BLEError("Bluetooth LE braucht das Paket 'bleak': pip install -e \".[ble]\"") from exc


def looks_like_address(target: str) -> bool:
    return bool(_ADDRESS_RE.match(target))


def name_matches(name: str | None, target: str) -> bool:
    if not name:
        return False
    upper = name.upper()
    if target:
        return target.upper() in upper
    return any(hint in upper for hint in NAME_HINTS)


def choose_characteristics(services: Iterable[Any]) -> tuple[Any, Any]:
    """Return (notify_characteristic, write_characteristic) from the GATT table."""
    candidates: list[tuple[bool, Any, Any]] = []
    for service in services:
        notify = write = None
        for char in service.characteristics:
            props = set(char.properties)
            if notify is None and props & {"notify", "indicate"}:
                notify = char
            if write is None and props & {"write", "write-without-response"}:
                write = char
        if notify is not None and write is not None:
            preferred = str(service.uuid).lower() == PREFERRED_SERVICE
            candidates.append((preferred, notify, write))
    if not candidates:
        raise BLEError("Kein passender BLE-Dienst (notify + write) auf dem Adapter gefunden.")
    candidates.sort(key=lambda item: not item[0])
    return candidates[0][1], candidates[0][2]


class BLELink:
    """Blocking byte stream over a BLE notify/write characteristic pair."""

    def __init__(self, target: str, scan_timeout: float = 10.0) -> None:
        self.target = target.strip()
        self.scan_timeout = scan_timeout
        self._bleak = _load_bleak()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._buffer = bytearray()
        self._cond = threading.Condition()
        self._client: Any = None
        self._write_char: Any = None
        self._notify_char: Any = None
        self._write_response = True
        self.device_name: str | None = None

    # --- lifecycle --------------------------------------------------------------------
    def _run(self, coro: Any, timeout: float | None = None) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def open(self) -> None:
        self._thread.start()
        try:
            self._run(self._connect(), timeout=self.scan_timeout + 30)
        except Exception:
            self._stop_loop()
            raise

    async def _connect(self) -> None:
        if looks_like_address(self.target):
            device: Any = self.target
            self.device_name = self.target
        else:
            device = await self._bleak.BleakScanner.find_device_by_filter(
                lambda dev, adv: name_matches(
                    dev.name or getattr(adv, "local_name", None), self.target
                ),
                timeout=self.scan_timeout,
            )
            if device is None:
                wanted = f"'{self.target}'" if self.target else "OBD-Adapter"
                raise BLEError(f"Kein BLE-Gerät {wanted} gefunden (Zündung an? Bluetooth an?).")
            self.device_name = device.name
        self._client = self._bleak.BleakClient(device)
        await self._client.connect()
        self._notify_char, self._write_char = choose_characteristics(self._client.services)
        self._write_response = "write" in set(self._write_char.properties)
        await self._client.start_notify(self._notify_char, self._on_notify)
        logger.info("BLE verbunden mit %s", self.device_name)

    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        with self._cond:
            self._buffer.extend(data)
            self._cond.notify_all()

    def close(self) -> None:
        if self._client is not None:
            try:
                self._run(self._disconnect(), timeout=10)
            except Exception as exc:  # pragma: no cover - best effort on shutdown
                logger.debug("BLE disconnect failed: %s", exc)
            self._client = None
        self._stop_loop()

    async def _disconnect(self) -> None:
        try:
            await self._client.stop_notify(self._notify_char)
        finally:
            await self._client.disconnect()

    def _stop_loop(self) -> None:
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)

    # --- stream -----------------------------------------------------------------------
    def write(self, data: bytes) -> int:
        size = getattr(self._write_char, "max_write_without_response_size", 20) or 20
        for start in range(0, len(data), size):
            chunk = data[start : start + size]
            self._run(
                self._client.write_gatt_char(
                    self._write_char, chunk, response=self._write_response
                ),
                timeout=10,
            )
        return len(data)

    @property
    def in_waiting(self) -> int:
        with self._cond:
            return len(self._buffer)

    def read(self, size: int, timeout: float | None) -> bytes:
        with self._cond:
            self._cond.wait_for(lambda: len(self._buffer) >= size, timeout=timeout)
            chunk = bytes(self._buffer[:size])
            del self._buffer[:size]
            return chunk

    def reset_input(self) -> None:
        with self._cond:
            self._buffer.clear()


def discover_devices(timeout: float = 8.0) -> list[tuple[str, str, bool]]:
    """(name, address, looks_like_obd) for nearby BLE devices - for `open-mechanic ble-scan`."""
    bleak = _load_bleak()
    devices = asyncio.run(bleak.BleakScanner.discover(timeout=timeout))
    found = [(dev.name or "?", dev.address, name_matches(dev.name, "")) for dev in devices]
    return sorted(found, key=lambda item: (not item[2], item[0]))
