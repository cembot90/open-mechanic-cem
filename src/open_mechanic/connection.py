from __future__ import annotations

# pyright: reportMissingTypeStubs=false
import enum
import glob
import json
import logging
import os
import platform
import re
import socket
import time
from typing import cast

import obd
import serial
from dotenv import load_dotenv
from serial.tools import list_ports

from open_mechanic.local_store import LOCAL_DATA_DIR
from open_mechanic.simulator import is_sim_port, open_simulator

_ = load_dotenv()

# Make ble://... URLs (Bluetooth LE adapters) available to pyserial / python-obd.
if "open_mechanic.serial_handlers" not in serial.protocol_handler_packages:
    serial.protocol_handler_packages.append("open_mechanic.serial_handlers")
BLE_PORT_KEYWORD = "ble"

logger = logging.getLogger(__name__)


# Well-known default addresses of Wi-Fi ELM327 adapters. Most clones create their own
# access point (e.g. "WiFi_OBDII") and listen for raw TCP on one of these.
WIFI_ADAPTER_ADDRESSES: list[tuple[str, int]] = [
    ("192.168.0.10", 35000),
    ("192.168.4.1", 35000),
    ("192.168.1.10", 35000),
    ("192.168.0.74", 23),
]
WIFI_PORT_KEYWORD = "wifi"
_NETWORK_SCHEMES = ("socket://", "rfc2217://")
_HOST_PORT_RE = re.compile(r"^[A-Za-z0-9.\-]+:\d{1,5}$")


PROTOCOL_CACHE_PATH = LOCAL_DATA_DIR / "adapter_protocols.json"


def _load_protocol_cache() -> dict[str, str]:
    try:
        payload = json.loads(PROTOCOL_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {str(k): str(v) for k, v in payload.items()} if isinstance(payload, dict) else {}


def cached_protocol(port: str) -> str | None:
    """Protocol id that worked last time on *port* - skips the slow auto-detection."""
    return _load_protocol_cache().get(port)


def remember_protocol(port: str, protocol_id: str) -> None:
    cache = _load_protocol_cache()
    if cache.get(port) == protocol_id:
        return
    cache[port] = protocol_id
    try:
        PROTOCOL_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        PROTOCOL_CACHE_PATH.write_text(json.dumps(cache, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        logger.debug("Could not store protocol cache: %s", exc)


class ConnectionStatus(enum.Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    FAILED = "failed"


def get_default_port() -> str:
    system_name = platform.system()
    if system_name == "Linux":
        return "/dev/ttyUSB0"

    if system_name == "Darwin":
        cu_matches = glob.glob("/dev/cu.usbserial-*")
        if cu_matches:
            return cu_matches[0]

        tty_matches = glob.glob("/dev/tty.usbserial-*")
        if tty_matches:
            return tty_matches[0]

        return "/dev/cu.usbserial-0"

    if system_name == "Windows":
        return "COM3"

    return "/dev/ttyUSB0"


def is_network_port(port: str) -> bool:
    """Return True if *port* is a network URL (Wi-Fi adapter) rather than a serial device."""
    return port.lower().startswith(_NETWORK_SCHEMES)


def normalize_port(port: str) -> str:
    """Turn user-friendly port values into something python-obd/pyserial can open.

    ``192.168.0.10:35000`` becomes ``socket://192.168.0.10:35000``. Serial device
    paths, COM ports and existing URLs are returned unchanged.
    """
    cleaned = port.strip()
    if cleaned.lower() == BLE_PORT_KEYWORD:
        return "ble://"
    if _HOST_PORT_RE.match(cleaned) and not cleaned.upper().startswith("COM"):
        return f"socket://{cleaned}"
    return cleaned


def probe_wifi_adapters(
    addresses: list[tuple[str, int]] | None = None,
    timeout: float = 0.5,
) -> list[str]:
    """Return ``socket://`` URLs for Wi-Fi ELM327 adapters that accept a TCP connection.

    Only opens and immediately closes a TCP socket — nothing is sent to the car.
    """
    found: list[str] = []
    for host, port in addresses if addresses is not None else WIFI_ADAPTER_ADDRESSES:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                found.append(f"socket://{host}:{port}")
        except OSError:
            continue
    return found


def scan_ports() -> list[str]:
    system_name = platform.system()
    ports: list[str] = []

    if system_name == "Linux":
        ports = glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")
    elif system_name == "Darwin":
        # FTDI (OBDLink EX/SX) and Apple's built-in CH34x driver -> cu.usbserial-*
        # Older WCH CH340 driver -> cu.wchusbserial*, Silicon Labs CP210x -> cu.SLAB_USBtoUART*
        # CDC-ACM adapters -> cu.usbmodem*
        ports = (
            glob.glob("/dev/cu.usbserial-*")
            + glob.glob("/dev/tty.usbserial-*")
            + glob.glob("/dev/cu.wchusbserial*")
            + glob.glob("/dev/cu.SLAB_USBtoUART*")
            + glob.glob("/dev/cu.usbmodem*")
            + glob.glob("/dev/cu.OBD*")  # classic Bluetooth SPP adapters (e.g. OBDLink MX+)
        )
    elif system_name == "Windows":
        ports = [port.device for port in list_ports.comports()]

    return sorted(ports)


class OBDConnection:
    def __init__(
        self,
        port: str | None = None,
        baudrate: int | None = None,
        protocol: str | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
    ) -> None:
        # Port: explicit arg > OBD_PORT env var > detected USB adapter > Wi-Fi probe.
        # "wifi" (arg or env) skips USB detection and probes Wi-Fi adapters directly.
        # The Wi-Fi probe runs lazily in connect() so constructing this object never
        # touches the network.
        requested_port = port or os.getenv("OBD_PORT") or None
        resolved_port: str | None
        if requested_port is not None and requested_port.strip().lower() == WIFI_PORT_KEYWORD:
            resolved_port = None
        elif requested_port is not None:
            resolved_port = normalize_port(requested_port)
        else:
            scanned_ports = scan_ports()
            resolved_port = scanned_ports[0] if scanned_ports else None

        # Protocol: explicit arg > OBD_PROTOCOL env var > None (auto-detect)
        # Common values: "6" = ISO 15765-4 CAN 11/500 (most modern cars)
        # Auto-detect works but can be slow (~30s). Set OBD_PROTOCOL=6 in .env
        # to connect instantly if your car uses CAN.
        env_protocol = os.getenv("OBD_PROTOCOL")
        resolved_protocol = protocol or env_protocol or None

        self._connection: obd.OBD | None = None
        self._status: ConnectionStatus = ConnectionStatus.DISCONNECTED
        self._port: str | None = resolved_port
        self._baudrate: int | None = baudrate
        self._protocol: str | None = resolved_protocol
        self._timeout: float = timeout
        self._max_retries: int = max_retries
        self._platform: str = platform.system()

    def _resolve_port(self) -> str:
        if self._port is None:
            wifi_ports = probe_wifi_adapters()
            if wifi_ports:
                logger.info("Found Wi-Fi OBD adapter at %s", wifi_ports[0])
                self._port = wifi_ports[0]
            else:
                self._port = get_default_port()
        return self._port

    def connect(self) -> bool:
        self._status = ConnectionStatus.CONNECTING
        port = self._resolve_port()
        if is_sim_port(port):
            # The simulator mimics the python-obd surface open-mechanic uses.
            self._connection = cast(obd.OBD, open_simulator(port))
            self._status = ConnectionStatus.CONNECTED
            logger.info("Connected to simulated vehicle %s", port)
            return True
        cached = None if self._protocol is not None else cached_protocol(port)
        if cached is not None:
            logger.info("Trying remembered protocol %s for %s", cached, port)
            if self._connect_with(port, cached, retries=1):
                return True
        if not self._connect_with(port, self._protocol, retries=self._max_retries):
            return False
        if self._protocol is None and self._connection is not None:
            protocol_id = getattr(self._connection, "protocol_id", lambda: None)()
            if protocol_id:
                remember_protocol(port, str(protocol_id))
        return True

    def _connect_with(self, port: str, protocol: str | None, retries: int) -> bool:
        self._status = ConnectionStatus.CONNECTING
        for attempt in range(1, retries + 1):
            logger.info(
                "Connecting to OBD adapter on %s (attempt %s/%s)",
                port,
                attempt,
                retries,
            )
            try:
                connection = obd.OBD(
                    portstr=port,
                    baudrate=self._baudrate or 0,
                    protocol=protocol,
                    timeout=self._timeout,
                    check_voltage=False,
                )
                if connection.is_connected():
                    self._connection = connection
                    self._status = ConnectionStatus.CONNECTED
                    protocol_name = connection.protocol_name()
                    logger.info(
                        "Connected to OBD adapter on %s using protocol %s",
                        port,
                        protocol_name,
                    )
                    return True

                logger.warning("Connection attempt %s failed: adapter not connected", attempt)
            except Exception as exc:
                logger.warning("Connection attempt %s failed with error: %s", attempt, exc)

            self._connection = None

            if attempt < retries:
                if attempt == 1:
                    delay_seconds = 0.5
                elif attempt == 2:
                    delay_seconds = 1.0
                else:
                    delay_seconds = 2.0
                logger.warning("Retrying OBD connection in %.1f seconds", delay_seconds)
                time.sleep(delay_seconds)

        self._status = ConnectionStatus.FAILED
        logger.error(
            "Failed to connect to OBD adapter on %s after %s attempts",
            port,
            retries,
        )
        return False

    def disconnect(self) -> None:
        if self._connection is not None:
            self._connection.close()
            logger.info("Disconnected OBD adapter on %s", self._port)

        self._status = ConnectionStatus.DISCONNECTED
        self._connection = None

    def is_connected(self) -> bool:
        return (
            self._status == ConnectionStatus.CONNECTED
            and self._connection is not None
            and self._connection.is_connected()
        )

    def get_status(self) -> ConnectionStatus:
        return self._status

    def get_port(self) -> str:
        return self._port if self._port is not None else get_default_port()

    def is_network(self) -> bool:
        return self._port is not None and is_network_port(self._port)

    def get_connection(self) -> obd.OBD | None:
        return self._connection

    def __enter__(self) -> OBDConnection:
        _ = self.connect()
        return self

    def __exit__(self, *args: object) -> None:
        self.disconnect()
