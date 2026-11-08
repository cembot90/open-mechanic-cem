"""A tiny ELM327 emulator speaking the real text protocol over TCP.

This is what a Wi-Fi OBD dongle does: open a TCP port, accept AT commands
and OBD requests terminated by ``\\r`` and answer with hex lines followed by
the ``>`` prompt. Responses use CAN 11-bit framing with headers (ATH1),
including ISO-TP multi-frame messages for long PIDs, so python-obd's real
parsers are exercised end to end - no mocks between socket and decoder.

The fake car is a warm diesel with a loaded particulate filter.
"""

from __future__ import annotations

import socket
import threading


def _u16(value: int) -> list[int]:
    return [(value >> 8) & 0xFF, value & 0xFF]


# Mode 01 PID -> data bytes (after 0x41 PID)
MODE01: dict[int, list[int]] = {
    0x01: [0x81, 0x07, 0x65, 0x00],  # MIL on, 1 DTC
    0x04: [0x66],  # engine load 40 %
    0x05: [88 + 40],  # coolant 88 degC
    0x0B: [160],  # intake pressure kPa
    0x0C: _u16(2500 * 4),  # rpm
    0x0D: [0],  # speed
    0x0F: [24 + 40],  # intake temp
    0x10: _u16(2500),  # MAF 25 g/s
    0x11: [0x26],  # throttle
    0x33: [99],  # baro
    0x42: _u16(14100),  # module voltage 14.1 V
    0x51: [0x04],  # fuel type diesel
    0x70: [0x03, *_u16(180 * 32), *_u16(176 * 32), 0, 0, 0, 0, 0],  # boost cmd/actual A
    0x7A: [0x07, *_u16(2050), *_u16(12150), *_u16(10100)],  # DPF delta/in/out (0.01 kPa)
    0x7C: [0x03, *_u16((360 + 40) * 10), *_u16((340 + 40) * 10), 0, 0, 0, 0],  # DPF temps
    0x8B: [0x0F, 0x00, 219, *_u16(0), *_u16(95)],  # aftertreatment: trigger ~86 %, 95 km
    0xA6: [0x00, 0x1C, 0x99, 0x94],  # odometer 187 432.4 km
}
DTC_STORED = [0x20, 0x02]  # P2002

# Mode 22 (manufacturer specific) PID -> data bytes, e.g. a soot mass of 0x1234/100 = 46.6 g
MODE22: dict[str, list[int]] = {"F40C": [0x12, 0x34]}

# Mode 06 MID -> 9-byte test blocks (MID, TID, UAS id, value, min, max); UAS 0x01 = raw count
MODE06: dict[int, list[int]] = {
    0x21: [0x21, 0x80, 0x01, *_u16(31), *_u16(0), *_u16(60)],  # catalyst B1: ok
    0xB0: [0xB0, 0x80, 0x01, *_u16(92), *_u16(0), *_u16(100)],  # PM filter B1: near limit
}


def _bitmask(base: int, table: dict[int, list[int]] = MODE01) -> list[int]:
    bits = 0
    for pid in table:
        if base < pid <= base + 32:
            bits |= 1 << (32 - (pid - base))
    if any(pid > base + 32 for pid in table):
        bits |= 1  # next bitmask PID supported
    return [(bits >> shift) & 0xFF for shift in (24, 16, 8, 0)]


def _frames(payload: list[int]) -> list[str]:
    """ISO-TP framing on CAN id 7E8."""
    if len(payload) <= 7:
        return ["7E8 " + " ".join(f"{b:02X}" for b in [len(payload), *payload])]
    first = [0x10 | (len(payload) >> 8), len(payload) & 0xFF, *payload[:6]]
    lines = ["7E8 " + " ".join(f"{b:02X}" for b in first)]
    rest, seq = payload[6:], 1
    while rest:
        chunk, rest = rest[:7], rest[7:]
        lines.append("7E8 " + " ".join(f"{b:02X}" for b in [0x20 | (seq & 0x0F), *chunk]))
        seq += 1
    return lines


def respond(command: str) -> list[str]:
    cmd = command.strip().upper().replace(" ", "")
    if cmd.startswith("AT"):
        if cmd == "ATZ":
            return ["ELM327 v1.5"]
        if cmd == "ATRV":
            return ["14.2V"]
        if cmd == "ATDPN":
            return ["A6"]
        return ["OK"]
    if len(cmd) % 2 == 1:  # python-obd "fast" mode appends the expected frame count
        cmd = cmd[:-1]
    if cmd.startswith("01") and len(cmd) == 4:
        pid = int(cmd[2:], 16)
        if pid % 0x20 == 0:
            return _frames([0x41, pid, *_bitmask(pid)])
        if pid in MODE01:
            return _frames([0x41, pid, *MODE01[pid]])
        return ["NO DATA"]
    if cmd.startswith("06") and len(cmd) == 4:
        mid = int(cmd[2:], 16)
        if mid % 0x20 == 0:
            return _frames([0x46, mid, *_bitmask(mid, MODE06)])
        if mid in MODE06:
            return _frames([0x46, *MODE06[mid]])
        return ["NO DATA"]
    if cmd.startswith("22") and cmd[2:] in MODE22:
        pid = cmd[2:]
        return _frames([0x62, int(pid[:2], 16), int(pid[2:], 16), *MODE22[pid]])
    if cmd == "03":
        return _frames([0x43, 0x01, *DTC_STORED])
    if cmd == "07":
        return _frames([0x47, 0x00])
    return ["NO DATA"]


class FakeELM327Server:
    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port: int = self._sock.getsockname()[1]
        self.commands: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> FakeELM327Server:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._stop.set()
        self._sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        buffer = b""
        last = ""
        with conn:
            while not self._stop.is_set():
                try:
                    data = conn.recv(1024)
                except OSError:
                    return
                if not data:
                    return
                buffer += data
                while b"\r" in buffer:
                    raw, buffer = buffer.split(b"\r", 1)
                    command = raw.decode(errors="ignore").strip()
                    if command == "" and last:
                        command = last  # empty CR repeats the previous command
                    if not command or command.startswith("\x7f"):
                        conn.sendall(b"?\r\r>")
                        continue
                    last = command
                    self.commands.append(command)
                    reply = "\r".join(respond(command)) + "\r\r>"
                    conn.sendall(reply.encode())
