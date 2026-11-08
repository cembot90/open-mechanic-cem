"""pyserial handler for ``ble://<name-or-address>`` URLs.

``ble://`` (empty) connects to the first device whose name looks like an OBD
adapter; ``ble://OBDLink CX`` matches by name; a MAC address or a macOS device
UUID connects directly.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote, urlsplit

from serial.serialutil import PortNotOpenError, SerialBase, SerialException

from open_mechanic.ble import BLEError, BLELink


class Serial(SerialBase):  # type: ignore[misc]
    link_factory: Any = BLELink
    is_open: bool
    _link: Any

    def open(self) -> None:
        if self._port is None:
            raise SerialException("Port must be configured before it can be used.")
        if self.is_open:
            raise SerialException("Port is already open.")
        target = self.from_url(self.portstr)
        link = self.link_factory(target)
        try:
            link.open()
        except BLEError as exc:
            raise SerialException(str(exc)) from exc
        self._link = link
        self.is_open = True

    def from_url(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme != "ble":
            raise SerialException(f"expected ble://<name or address>, got {url!r}")
        return unquote(parts.netloc + parts.path).strip("/")

    def _reconfigure_port(self) -> None:
        """Baudrate and framing are meaningless over BLE."""

    def close(self) -> None:
        if self.is_open:
            self._link.close()
            self.is_open = False

    def _require_open(self) -> None:
        if not self.is_open:
            raise PortNotOpenError()

    @property
    def in_waiting(self) -> int:
        self._require_open()
        return int(self._link.in_waiting)

    def read(self, size: int = 1) -> bytes:
        self._require_open()
        return bytes(self._link.read(size, self._timeout))

    def write(self, data: Any) -> int:
        self._require_open()
        return int(self._link.write(bytes(data)))

    def reset_input_buffer(self) -> None:
        self._require_open()
        self._link.reset_input()

    def reset_output_buffer(self) -> None:
        self._require_open()

    def flush(self) -> None:
        self._require_open()
