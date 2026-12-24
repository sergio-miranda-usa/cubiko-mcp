"""The serial connection to the Cubiko.

`Query` lists every byte sequence this server can send. All of them ask for
information. Nothing here can move the machine, start the spindle, clear an
alarm or change a setting, and `_send` refuses anything that is not a `Query`.
"""

import logging
import threading
import time
from collections import deque
from enum import Enum
from typing import Any

import serial

from . import grbl
from .config import MachineConfig

log = logging.getLogger(__name__)


class Query(Enum):
    STATUS = b"?"
    SETTINGS = b"$$\n"
    FIRMWARE = b"$I\n"
    MODES = b"$G\n"
    OFFSETS = b"$#\n"


class MachineError(RuntimeError):
    """The machine could not be read. The message is safe to show to the user."""


class CommandRejected(MachineError):
    """The machine answered a query with an error."""


class Machine:
    def __init__(self, config: MachineConfig, *, timeout: float = 3.0, settle: float = 2.0) -> None:
        self._config = config
        self._timeout = timeout
        self._settle = settle
        self._lock = threading.Lock()
        self._port: serial.SerialBase | None = None
        self._buffer = b""
        self._offset: dict[str, float] | None = None
        self._last_alarm: dict[str, Any] | None = None
        self._banner: str | None = None
        self._reset_on_connect = False
        # The latest raw traffic, for diagnosing a machine that answers unexpectedly.
        self.transcript: deque[str] = deque(maxlen=500)

    def close(self) -> None:
        with self._lock:
            self._drop()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._guarded(self._status)

    def settings(self) -> list[dict[str, Any]]:
        with self._lock:
            lines = self._guarded(lambda: self._idle_query(Query.SETTINGS))
        settings = grbl.parse_settings(lines)
        if not settings:
            raise MachineError("The machine answered but sent no settings.")
        return settings

    def firmware(self) -> dict[str, Any]:
        with self._lock:
            lines = self._guarded(lambda: self._idle_query(Query.FIRMWARE))
            return {
                "info": grbl.parse_bracketed(lines),
                "raw": lines,
                "startup_banner": self._banner,
                "controller_reset_when_connected": self._reset_on_connect,
            }

    def modes(self) -> dict[str, Any]:
        with self._lock:
            lines = self._guarded(lambda: self._idle_query(Query.MODES))
        return {"active_modes": grbl.parse_bracketed(lines).get("GC", "").split(), "raw": lines}

    def offsets(self) -> dict[str, Any]:
        with self._lock:
            lines = self._guarded(lambda: self._idle_query(Query.OFFSETS))
        return {"offsets": grbl.parse_bracketed(lines), "raw": lines}

    # Everything below runs with the lock held.

    def _guarded(self, action: Any) -> Any:
        try:
            self._connect()
            return action()
        except (serial.SerialException, OSError) as error:
            self._drop()
            raise MachineError(
                f"Lost or could not open the connection to {self._config.device}: {error}. "
                "Check the USB cable and power, and that no other program is using the machine."
            ) from error

    def _drop(self) -> None:
        if self._port is not None:
            try:
                self._port.close()
            except (serial.SerialException, OSError):
                log.debug("Closing the port failed", exc_info=True)
        self._port = None
        self._buffer = b""
        self._offset = None

    def _connect(self) -> None:
        if self._port is not None:
            return
        port = serial.serial_for_url(
            self._config.device, baudrate=self._config.baud, timeout=0.05, write_timeout=2.0, do_not_open=True
        )
        if "://" not in self._config.device:
            port.exclusive = True
            # Leave the reset lines alone as far as the operating system allows.
            port.dtr = False
            port.rts = False
        port.open()
        self._port = port
        self._banner = None
        self._reset_on_connect = False
        # Some controllers restart when USB serial opens. Wait for a banner before asking anything.
        deadline = time.monotonic() + self._settle
        while time.monotonic() < deadline:
            self._read_line(deadline)
        log.info("Connected to %s (controller reset: %s)", self._config.device, self._reset_on_connect)

    def _send(self, query: Query) -> None:
        if not isinstance(query, Query):
            raise TypeError("Only read-only queries can be sent to the machine")
        assert self._port is not None
        self.transcript.append(f"> {query.value.decode().strip()}")
        self._port.write(query.value)

    def _read_line(self, deadline: float) -> str | None:
        """Return the next line, or None at the deadline. Notes alarms and banners on the way."""
        assert self._port is not None
        while b"\n" not in self._buffer:
            if time.monotonic() >= deadline:
                return None
            self._buffer += self._port.read(256 if self._port.in_waiting > 1 else 1)
        raw, self._buffer = self._buffer.split(b"\n", 1)
        line = raw.decode("ascii", errors="backslashreplace").strip()
        self.transcript.append(f"< {line}")
        if line.startswith("Grbl "):
            self._banner = line
            self._reset_on_connect = True
            self._offset = None
        code = grbl.parse_code(line)
        if code and code[0] == "alarm":
            self._last_alarm = {"code": code[1], "meaning": code[2], "seen_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        return line

    def _status(self) -> dict[str, Any]:
        self._send(Query.STATUS)
        deadline = time.monotonic() + self._timeout
        while (line := self._read_line(deadline)) is not None:
            report = grbl.parse_status(line)
            if report is None:
                continue
            self._offset = report.get("work_offset") or self._offset
            grbl.fill_positions(report, self._offset)
            if report["state"] == "Alarm" and self._last_alarm:
                report["last_alarm"] = self._last_alarm
            return report
        self._drop()
        raise MachineError(
            f"No answer from {self._config.device}. Check that the Cubiko is on, its emergency stop is "
            "released, and CUBIKO_DEVICE and CUBIKO_BAUD are right."
        )

    def _idle_query(self, query: Query) -> list[str]:
        # GRBL only reports these while idle or in alarm, and a running job should not be interrupted.
        state = self._status()["state"]
        if state not in ("Idle", "Alarm"):
            raise MachineError(f"The machine is in state {state}. Try again when it is idle.")
        try:
            return self._ask(query)
        except CommandRejected:
            # Bytes left on the line from before we connected would spoil the first command.
            # The error clears them, so the same query again shows whether it is really refused.
            log.info("%s was rejected, asking once more", query.name)
            return self._ask(query)

    def _ask(self, query: Query) -> list[str]:
        self._send(query)
        deadline = time.monotonic() + self._timeout
        lines: list[str] = []
        while (line := self._read_line(deadline)) is not None:
            if line == "ok":
                return lines
            code = grbl.parse_code(line)
            if code and code[0] == "error":
                raise CommandRejected(
                    f"The machine rejected {query.value.decode().strip()} with error {code[1]}: {code[2]}"
                )
            if line and grbl.parse_status(line) is None:
                lines.append(line)
        self._drop()
        raise MachineError("The machine stopped answering part way through a reply.")
