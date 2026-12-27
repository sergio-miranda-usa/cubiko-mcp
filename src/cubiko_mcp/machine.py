"""The serial connection to the Cubiko.

`Query` lists the read-only requests. `COMMANDS` lists the shape of every other
line this server can send, and `STOP_BYTES` the bytes that stop the machine.
Nothing else can be written to the port. The "cut", "spindle" and "dwell" lines
are only sent as part of a job that `gcode.place` has built. Motion also has to
pass `_ready`, which refuses to move a machine that was not homed in this session
or has moved since.
"""

import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

import serial

from . import grbl
from .config import MachineConfig
from .gcode import Line, PathFollower
from .limits import XY_FEED, Z_FEED, Envelope, LimitError, envelope_from_settings

log = logging.getLogger(__name__)

POSITION_TOLERANCE = 0.02
CORRIDOR_MARGIN = 0.5
QUICK_LINK_ROUNDS = 60
HOMING_IDLE_LIMIT = 30 * 60
PROBE_CHECK_LIMIT = 10 * 60
MAX_SENDS = 3  # of one job line, when its answer is garbled or missing
STUCK_LIMIT = 15.0


class Query(Enum):
    STATUS = b"?"
    SETTINGS = b"$$\n"
    FIRMWARE = b"$I\n"
    MODES = b"$G\n"
    OFFSETS = b"$#\n"


COMMANDS = {
    "home": re.compile(r"\$H"),
    "jog": re.compile(r"\$J=G90G21G53(X\d{1,3}\.\d{3})?(Y\d{1,3}\.\d{3})?(Z-?\d{1,2}\.\d{3})?F\d{1,3}"),
    "probe": re.compile(r"G91G21G38\.2Z-\d{1,2}\.\d{3}F\d{1,2}"),
    # Ends probe mode. Not G80: GRBL refuses every axis word in that mode, even in G10. Moves nothing.
    "absolute": re.compile(r"G0G90"),
    "zero": re.compile(r"G10L2P1Z-?\d{1,2}\.\d{3}"),
    "setting": re.compile(r"\$(20=[01]|10[012]=\d{3,4}\.\d{3})"),
    "cut": re.compile(r"G90G21G94G53G1X\d{1,3}\.\d{3}Y\d{1,3}\.\d{3}Z(0\.000|-\d{1,2}\.\d{3})F\d{1,4}"),
    "spindle": re.compile(r"M3S[1-9]\d{0,4}|M5"),
    "dwell": re.compile(r"G4P\d{1,2}\.\d{3}"),
}
JOG_CANCEL = b"\x85"
RESET = b"\x18"
STOP_BYTES = (JOG_CANCEL, RESET)


class MachineError(RuntimeError):
    """The machine could not be read or moved. The message is safe to show to the user."""


class CommandRejected(MachineError):
    """The machine answered a line with an error."""


class Stopped(MachineError):
    """Someone asked for a stop."""


@dataclass
class _Session:
    """What is known since this connection opened. A reset, alarm or lost connection clears it."""

    envelope: Envelope | None = None
    position: dict[str, float] | None = None  # where the last action left the machine
    seen_at: float = 0.0
    link_tested: bool = False
    motion_tested: bool = False
    probe_checked_at: float | None = None
    probed_zero: float | None = None  # the Z zero that set_z_zero stored, while it can be trusted


class Machine:
    def __init__(
        self, config: MachineConfig, *, timeout: float = 3.0, settle: float = 2.0, poll: float = 0.1
    ) -> None:
        self._config = config
        self._timeout = timeout
        self._settle = settle
        self._poll = poll
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._phase: str | None = None
        self._halted = False
        self._port: serial.SerialBase | None = None
        self._buffer = b""
        self._offset: dict[str, float] | None = None
        self._last_alarm: dict[str, Any] | None = None
        self._banner: str | None = None
        self._reset_on_connect = False
        self._line_clear = False
        self._first_rejection: str | None = None
        self._last_message: dict[str, str] | None = None
        self._session = _Session()
        self._latest: dict[str, Any] | None = None
        # The latest raw traffic, for diagnosing a machine that answers unexpectedly.
        self.transcript: deque[str] = deque(maxlen=500)
        # Told about every line, for the audit log. It must not block or raise.
        self.observer: Callable[[str, str], None] = lambda kind, text: None
        self._latest_at = 0.0

    def last_known(self) -> dict[str, Any]:
        """The last status that was read, without contacting the machine or waiting for it."""
        latest = self._latest
        return {
            "connected": self._port is not None,
            "homed": self._session.envelope is not None,
            "status": latest,
            "status_age_seconds": round(time.monotonic() - self._latest_at, 1) if latest else None,
        }

    def close(self) -> None:
        if self._phase is not None:
            self.stop()  # Never leave a job running with nothing watching it.
        with self._lock:
            self._drop()

    # Reading

    def status(self) -> dict[str, Any]:
        if not self._lock.acquire(timeout=0.5):
            # A move is under way and is polling the status itself.
            return {**(self._latest or {}), "during_a_move": True}
        try:
            report = self._guarded(self._status)
            return {**report, "homed_this_session": self._session.envelope is not None}
        finally:
            self._lock.release()

    def settings(self) -> list[dict[str, Any]]:
        lines = self._locked(lambda: self._idle_query(Query.SETTINGS))
        settings = grbl.parse_settings(lines)
        if not settings:
            raise MachineError("The machine answered but sent no settings.")
        return settings

    def firmware(self) -> dict[str, Any]:
        lines = self._locked(lambda: self._idle_query(Query.FIRMWARE))
        return {
            "info": grbl.parse_bracketed(lines),
            "raw": lines,
            "startup_banner": self._banner,
            "controller_reset_when_connected": self._reset_on_connect,
        }

    def modes(self) -> dict[str, Any]:
        lines = self._locked(lambda: self._idle_query(Query.MODES))
        return {"active_modes": grbl.parse_bracketed(lines).get("GC", "").split(), "raw": lines}

    def offsets(self) -> dict[str, Any]:
        lines = self._locked(lambda: self._idle_query(Query.OFFSETS))
        return {"offsets": grbl.parse_bracketed(lines), "raw": lines}

    def test_link(self, rounds: int = 300) -> dict[str, Any]:
        """Ask the same read-only questions many times and compare every answer."""

        def test() -> dict[str, Any]:
            self._session.link_tested = False
            expected: dict[Query, list[str]] = {}
            faults = []
            if self._status()["state"] == "Idle":
                self._clear_line()
            self.observer("quiet", "on")
            for number in range(rounds):
                query = (Query.MODES, Query.OFFSETS, Query.FIRMWARE)[number % 3]
                try:
                    if self._status()["state"] != "Idle":
                        raise MachineError("The machine must stay idle during this test.")
                    answer = self._ask(query)
                except CommandRejected as error:
                    faults.append(f"Round {number + 1}: {error}")
                    continue
                usual = expected.setdefault(query, answer)
                if answer != usual:
                    sent = query.value.decode().strip()
                    faults.append(f"{sent} gave a different answer in round {number + 1}: {answer} instead of {usual}")
            self._session.link_tested = not faults
            self.observer("quiet", "off")
            self.observer("note", f"Connection test: {rounds * 2} questions, {len(faults)} faults. {' | '.join(faults[:10])}".strip())
            result = {"passed": not faults, "queries": rounds * 2, "faults": faults[:10], "fault_count": len(faults)}
            if self._first_rejection:
                # Not a fault of this test, but worth telling apart from noise.
                result["first_command_after_connecting"] = self._first_rejection
            return result

        try:
            return self._locked(test)
        finally:
            self.observer("quiet", "off")

    def check_link(self, rounds: int = QUICK_LINK_ROUNDS) -> None:
        """A quick connection test, run before each approved routine that moves the machine."""
        result = self.test_link(rounds)
        if not result["passed"]:
            raise MachineError(
                f"The USB connection garbled a reply, so nothing was moved: {result['faults'][0]}. Check the USB cable "
                "and run test_connection until it passes."
            )

    def watch_probe(self, seconds: float) -> dict[str, Any]:
        """Watch the probe input until it has been seen both open and touching."""

        def watch() -> dict[str, Any]:
            seen = set()
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                touching = "P" in self._status().get("active_input_pins", "")
                seen.add(touching)
                if seen == {True, False} and not touching:
                    self._session.probe_checked_at = time.monotonic()
                    break
                time.sleep(self._poll)
            works = seen == {True, False}
            return {"works": works, "saw_open": False in seen, "saw_touching": True in seen}

        return self._locked(watch)

    def watch_limit_switches(self, seconds: float) -> dict[str, Any]:
        """Watch the limit switch inputs while the user presses each switch by hand."""

        def watch() -> dict[str, Any]:
            opened, closed = set(), set()
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline and not opened & closed == set("XYZ"):
                pins = self._status().get("active_input_pins", "")
                closed |= set(pins) & set("XYZ")
                opened |= set("XYZ") - set(pins)
                time.sleep(self._poll)
            return {
                "working": sorted(opened & closed),
                "never_pressed": sorted(set("XYZ") - closed),
                "always_pressed": sorted(set("XYZ") - opened),
            }

        return self._locked(watch)

    # Moving. Callers must have the user's approval.

    @property
    def envelope(self) -> Envelope:
        if self._session.envelope is None:
            raise MachineError("The machine must be homed first. It has not been homed since it was connected or reset.")
        return self._session.envelope

    @property
    def motion_tested(self) -> bool:
        return self._session.motion_tested

    def note_motion_tested(self) -> None:
        self._session.motion_tested = True

    def position(self) -> dict[str, float]:
        """The position, only if the machine is ready to move."""
        return self._locked(self._ready)

    def check_can_home(self) -> str:
        """Return the current state if homing may start."""

        def check() -> str:
            state = self._status()["state"]
            if not self._session.link_tested:
                raise MachineError("Run test_connection first. It checks that no characters get lost on the USB line.")
            if state not in ("Idle", "Alarm"):
                raise MachineError(f"The machine is in state {state}. It must be idle before homing.")
            return state

        return self._locked(check)

    def check_can_probe(self) -> None:
        def check() -> None:
            self._ready()
            checked = self._session.probe_checked_at
            if checked is None or time.monotonic() - checked > PROBE_CHECK_LIMIT:
                raise MachineError("Run check_probe_clip first, to prove the probe clip works.")
            offsets = grbl.parse_bracketed(self._idle_query(Query.OFFSETS))
            modes = grbl.parse_bracketed(self._idle_query(Query.MODES)).get("GC", "").split()
            if "G54" not in modes or any(float(v) for v in offsets["G92"].split(",")) or float(offsets["TLO"]):
                raise MachineError("Probing needs work coordinates G54 with no G92 or tool length offset active.")

        self._locked(check)

    def clear_stop(self) -> None:
        """Allow motion again. Called once for each newly approved routine."""
        self._stop.clear()

    def home(self) -> dict[str, float]:
        def run() -> dict[str, float]:
            if self._status()["state"] == "Alarm":
                self._write_stop(RESET)
                self._drain(1.0)
            if self._session.envelope is None:
                # After an alarm, a restart, a stop or a long break. A height set from the panel may be lost, which
                # would bring an older probed one back.
                self._session.probed_zero = None
            self._session.envelope = None
            info = grbl.parse_bracketed(self._idle_query(Query.FIRMWARE))
            settings = {s["setting"]: s["value"] for s in grbl.parse_settings(self._idle_query(Query.SETTINGS))}
            try:
                envelope = envelope_from_settings(settings, info.get("OPT", ""))
            except LimitError as error:
                raise MachineError(str(error)) from error
            self._run("home", "$H", timeout=240)
            position = self._xyz(self._still_status())
            if any(abs(value) > 0.05 for value in position.values()):
                raise MachineError(
                    f"Homing finished, but the position is {position} instead of zero. The travel range can't be "
                    "trusted, so moves stay locked."
                )
            self._session.envelope = envelope
            self._remember(position)
            return position

        return self._locked(run)

    def move(self, target: dict[str, float], *, may_touch: bool = False) -> dict[str, float]:
        """Move in a straight line to a machine position. Stops if the clip touches, unless `may_touch`."""

        def run() -> dict[str, float]:
            start = self._ready()
            goal = {**start, **{axis: round(value, 3) for axis, value in target.items()}}
            try:
                self.envelope.check(goal)
            except LimitError as error:
                raise MachineError(str(error)) from error
            if goal == start:
                return start
            if (goal["X"], goal["Y"]) != (start["X"], start["Y"]) and goal["Z"] != start["Z"]:
                raise MachineError("Z and XY must be moved separately.")
            feed = Z_FEED if goal["Z"] != start["Z"] else XY_FEED
            words = "".join(f"{axis}{goal[axis]:.3f}" for axis in "XYZ" if goal[axis] != start[axis])
            longest = max(abs(goal[axis] - start[axis]) for axis in "XYZ")
            self._run(
                "jog",
                f"$J=G90G21G53{words}F{feed}",
                timeout=longest * 1.5 / feed * 60 + 10,
                corridor=(start, goal),
                may_touch=may_touch,
            )
            return self._arrived(goal)

        return self._locked(run)

    def work_zero(self) -> dict[str, float]:
        """Where job zero is in machine coordinates. Includes G92, which the panel's own probe uses."""

        def read() -> dict[str, float]:
            offsets = grbl.parse_bracketed(self._idle_query(Query.OFFSETS))
            modes = grbl.parse_bracketed(self._idle_query(Query.MODES)).get("GC", "").split()
            if "G54" not in modes:
                raise MachineError("Another work zero than G54 is active. Choose G54, or restart the Cubiko.")
            zero = dict.fromkeys("XYZ", 0.0)
            for name in ("G54", "G92"):
                for axis, value in zip("XYZ", offsets[name].split(","), strict=False):
                    zero[axis] += float(value)
            zero["Z"] += float(offsets["TLO"])
            # The controller also reports the sum now and then. Both must agree.
            for _ in range(60):
                reported = self._status().get("work_offset")
                if reported:
                    break
            else:
                raise MachineError("The machine did not report its work zero.")
            if any(abs(reported[axis] - zero[axis]) > 0.002 for axis in "XYZ"):
                raise MachineError(f"The machine's work zero is unclear: {zero} or {reported}. Try again.")
            return {axis: round(value, 3) for axis, value in zero.items()}

        return self._locked(read)

    def z_zero_source(self) -> str:
        """Say how the Z zero was set, and refuse one that is missing or left over.

        The panel stores it as G92, which a reset clears. The probe stores it as G54, which stays for good, so that an
        old one comes back when the panel's is lost.
        """

        def check() -> str:
            offsets = grbl.parse_bracketed(self._idle_query(Query.OFFSETS))
            stored, panel = (float(offsets[name].split(",")[2]) for name in ("G54", "G92"))
            again = (
                "Set the height again for this bit and material: touch the material from the Cubiko's panel and press "
                "Z0 only, or run check_probe_clip and plan_z_probe on bare metal. Then home the machine and plan the "
                "cut again."
            )
            if panel:
                self._session.probed_zero = None  # so that the probed one is not used again if this one is lost
                return "from the Cubiko's panel"
            if not stored:
                raise MachineError(f"The Z work zero is not set. {again}")
            probed = self._session.probed_zero
            if probed is None or abs(probed - stored) > 0.002:
                raise MachineError(
                    f"The height stored in the Cubiko (Z{stored:g}) is an old one, so cutting could go far too deep. It "
                    "was not probed since the server started, or the machine was stopped, restarted, moved or left "
                    f"unused after that. A height set from the panel may have been lost. {again}"
                )
            return "by the Z probe"

        return self._locked(check)

    def run_job(self, lines: tuple[Line, ...], progress: Callable[[int, int], None]) -> dict[str, float]:
        """Send a job one line at a time and watch it to the end.

        `progress` gets the number of lines accepted, and how often one had to be sent again.
        """

        def run() -> dict[str, float]:
            start = self._ready()
            goal = start
            for line in lines:
                if line.target:
                    goal = line.target
                    try:
                        self.envelope.check(goal)
                    except LimitError as error:
                        raise MachineError(str(error)) from error
            try:
                try:
                    self._stream(lines, start, progress)
                except (serial.SerialException, OSError):
                    raise
                except Exception:
                    if not self._halted:
                        self._halt("job")
                    raise
            except (serial.SerialException, OSError):
                # Also when the connection breaks while stopping.
                self._stop_after_losing_the_port()
                raise
            finally:
                self._phase = None
            return self._arrived(goal)

        return self._locked(run)

    def probe_down(self, depth: float, feed: int) -> float:
        """Move Z down until the clip touches. Returns the machine Z of the contact."""

        def run() -> float:
            start = self._ready()
            goal = {**start, "Z": round(start["Z"] - depth, 3)}
            try:
                self.envelope.check(goal)
            except LimitError as error:
                raise MachineError(str(error)) from error
            if "P" in self._status().get("active_input_pins", ""):
                raise MachineError("The probe already shows contact, so probing would not be safe.")
            replies = self._run(
                "probe",
                f"G91G21G38.2Z-{depth:.3f}F{feed}",
                timeout=depth * 1.5 / feed * 60 + 10,
                corridor=(start, goal),
                may_touch=True,
            )
            self._run("absolute", "G0G90", timeout=self._timeout)
            result = grbl.parse_bracketed(replies).get("PRB", "")
            values, _, success = result.partition(":")
            if success != "1":
                raise MachineError("The probe did not report a contact.")
            position = self._xyz(self._still_status())
            stored = grbl.parse_bracketed(self._idle_query(Query.OFFSETS)).get("PRB", "")
            if stored != result:
                raise MachineError(f"The probe result was garbled: {result!r}, then {stored!r}. Probe again.")
            contact = float(values.split(",")[2])
            if not contact - 0.5 <= position["Z"] <= contact + POSITION_TOLERANCE:
                self._session.envelope = None
                raise MachineError("The position after probing does not match the contact point. Home the machine again.")
            self._remember(position)
            return contact

        return self._locked(run)

    def set_z_zero(self, machine_z: float) -> float:
        """Set the G54 work zero for Z. Returns the previous value."""

        def run() -> float:
            previous = self._g54_z()
            self._session.probed_zero = None
            self._run("absolute", "G0G90", timeout=self._timeout)  # G10 is refused while G80 is active
            self._run("zero", f"G10L2P1Z{machine_z:.3f}", timeout=self._timeout)
            if abs(self._g54_z() - machine_z) > 0.002:
                raise MachineError("The Z work zero did not read back as it was set.")
            self._session.probed_zero = machine_z
            return previous

        return self._locked(run)

    def write_setting(self, setting: str, value: str, *, expected: str) -> str:
        """Change one allowed setting and read it back. Returns the previous value."""

        def run() -> str:
            before = self._all_settings()
            previous = before.get(setting)
            if previous != expected:
                raise MachineError(f"{setting} is now {previous}, not {expected} as approved. Make a new plan.")
            self._run("setting", f"{setting}={value}", timeout=self._timeout)
            after = self._all_settings()
            # A garbled command could change a different setting, so compare all of them.
            others = {name: (old, after.get(name)) for name, old in before.items() if after.get(name) != old}
            others.pop(setting, None)
            if others:
                raise MachineError(f"Other settings changed too (old, new): {others}. Put them back before moving.")
            if float(after[setting]) != float(value):
                raise MachineError(f"{setting} did not read back as {value}.")
            if setting != "$20":
                self._session.envelope = None  # Positions are scaled by steps per mm.
            return previous

        return self._locked(run)

    def stop(self) -> str:
        """Stop now. Works while another thread is moving the machine."""
        self._stop.set()
        phase = self._phase
        if phase is not None:
            self._write_stop(JOG_CANCEL if phase == "jog" else RESET)
            if self._lock.acquire(timeout=2.0):
                self._lock.release()
            else:
                self._write_stop(RESET)
            return "Stop sent to the machine."
        with self._lock:

            def halt() -> str:
                state = self._status()["state"]
                if state in ("Idle", "Alarm"):
                    return f"Nothing is moving. The machine is in state {state}."
                self._write_stop(RESET)
                self._session.envelope = None
                self._drain(1.0)
                return f"The machine was in state {state}. It was stopped with a reset, so home it before moving again."

            return self._guarded(halt)

    # Everything below runs with the lock held.

    def _locked(self, action: Callable[[], Any]) -> Any:
        if not self._lock.acquire(timeout=1.0):
            raise MachineError("Another request is using the machine. Use get_status or stop, or try again when it is done.")
        try:
            return self._guarded(action)
        finally:
            self._lock.release()

    def _guarded(self, action: Callable[[], Any]) -> Any:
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
            self.observer("note", "Connection closed")
            try:
                self._port.close()
            except (serial.SerialException, OSError):
                log.debug("Closing the port failed", exc_info=True)
        self._port = None
        self._buffer = b""
        self._offset = None
        self._session = _Session()

    def _connect(self) -> None:
        if self._port is not None:
            return
        self._open()
        # Some controllers restart when USB serial opens. Wait for a banner before asking anything.
        self._drain(self._settle)
        self._reset_on_connect = self._banner is not None
        log.info("Connected to %s (controller reset: %s)", self._config.device, self._reset_on_connect)

    def _open(self) -> None:
        port = serial.serial_for_url(
            self._config.device, baudrate=self._config.baud, timeout=0.02, write_timeout=2.0, do_not_open=True
        )
        if "://" not in self._config.device:
            port.exclusive = True
            # Leave the reset lines alone as far as the operating system allows.
            port.dtr = False
            port.rts = False
        port.open()
        self._port = port
        self._banner = None
        self._line_clear = False
        self._first_rejection = None
        self.observer("note", f"Connected to {self._config.device}")

    def _drain(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self._read_line(deadline)

    def _write(self, data: bytes, shown: str) -> None:
        assert self._port is not None
        self.transcript.append(f"> {shown}")
        self.observer("sent", shown)
        self._port.write(data)

    def _send(self, query: Query) -> None:
        if not isinstance(query, Query):
            raise TypeError("Only read-only queries can be sent this way")
        with self._write_lock:
            self._write(query.value, query.value.decode().strip())

    def _send_command(self, kind: str, line: str) -> None:
        if not COMMANDS[kind].fullmatch(line):
            raise ValueError(f"{line!r} is not an allowed {kind} command")
        with self._write_lock:
            # Checked under the same lock as stop(), so nothing can be sent after a stop.
            if self._stop.is_set():
                raise Stopped("Stopped before the next move.")
            self._phase = kind
            self._halted = False
            self._write(line.encode() + b"\n", line)

    def _write_stop(self, byte: bytes) -> None:
        if byte not in STOP_BYTES:
            raise ValueError("Not a stop byte")
        with self._write_lock:
            if self._port is not None:
                self._write(byte, f"stop byte 0x{byte[0]:02x}")

    def _read_line(self, deadline: float) -> str | None:
        """Return the next line, or None at the deadline. Notes alarms and restarts on the way."""
        assert self._port is not None
        while b"\n" not in self._buffer:
            if time.monotonic() >= deadline:
                return None
            self._buffer += self._port.read(256 if self._port.in_waiting > 1 else 1)
        raw, self._buffer = self._buffer.split(b"\n", 1)
        line = raw.decode("ascii", errors="backslashreplace").strip()
        self.transcript.append(f"< {line}")
        self.observer("received", line)
        if line.startswith("Grbl "):
            self._banner = line
            self._offset = None
            self._session.envelope = None
        if line.startswith("[MSG:"):
            # Newer firmware says here that the emergency stop is pressed or a limit switch is closed.
            self._last_message = {"text": line[5:].rstrip("]").strip(), "seen_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        code = grbl.parse_code(line)
        if code and code[0] == "alarm":
            self._session.envelope = None
            self._last_alarm = {"code": code[1], "meaning": code[2], "seen_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        return line

    def _note_status(self, line: str) -> dict[str, Any] | None:
        report = grbl.parse_status(line)
        if report is None:
            return None
        self._offset = report.get("work_offset") or self._offset
        grbl.fill_positions(report, self._offset)
        if report["state"] == "Alarm":
            self._session.envelope = None
            if self._last_alarm:
                report["last_alarm"] = self._last_alarm
        if self._last_message:
            report["last_message"] = self._last_message
        self._latest, self._latest_at = report, time.monotonic()
        return report

    def _status(self) -> dict[str, Any]:
        self._send(Query.STATUS)
        deadline = time.monotonic() + self._timeout
        while (line := self._read_line(deadline)) is not None:
            report = self._note_status(line)
            if report is not None:
                return report
        self._drop()
        raise MachineError(
            f"No answer from {self._config.device}. Check that the Cubiko is on, its emergency stop is "
            "released, and CUBIKO_DEVICE and CUBIKO_BAUD are right."
        )

    def _clear_line(self) -> None:
        """Use up any bytes that were on the line before we connected. Only while idle or in alarm.

        They would sit in front of the first command and spoil it. `$G` behind them can't do anything.
        """
        if self._line_clear:
            return
        try:
            self._ask(Query.MODES)
        except CommandRejected as error:
            self._first_rejection = str(error)
            log.warning("The first command after connecting was rejected: %s", error)
        self._line_clear = True

    def _idle_query(self, query: Query) -> list[str]:
        # GRBL only reports these while idle or in alarm, and a running job should not be interrupted.
        state = self._status()["state"]
        if state not in ("Idle", "Alarm"):
            raise MachineError(f"The machine is in state {state}. Try again when it is idle.")
        self._clear_line()
        try:
            answer = self._ask(query)
        except CommandRejected:
            # The same query again shows whether it is really refused.
            log.info("%s was rejected, asking once more", query.name)
            answer = self._ask(query)
        # GRBL has no checksums, so an answer only counts when it comes back the same twice.
        for _ in range(3):
            again = self._ask(query)
            if again == answer:
                return answer
            log.warning("%s gave two different answers", query.name)
            answer = again
        raise MachineError("The machine keeps giving different answers to the same question. Check the USB cable.")

    def _still_status(self) -> dict[str, Any]:
        """The status, once two reports in a row agree on the state and position."""
        report = self._status()
        for _ in range(5):
            again = self._status()
            if all(again.get(key) == report.get(key) for key in ("state", "machine_position")):
                return again
            report = again
        raise MachineError("The machine's position keeps changing between reports.")

    def _ask(self, query: Query) -> list[str]:
        self._send(query)
        deadline = time.monotonic() + self._timeout
        lines: list[str] = []
        while (line := self._read_line(deadline)) is not None:
            if line == "ok":
                return lines
            self._raise_if_rejected(line, query.value.decode().strip())
            if line and grbl.parse_status(line) is None:
                lines.append(line)
        self._drop()
        raise MachineError("The machine stopped answering part way through a reply.")

    @staticmethod
    def _raise_if_rejected(line: str, sent: str) -> None:
        code = grbl.parse_code(line)
        if code and code[0] == "error":
            raise CommandRejected(f"The machine rejected {sent} with error {code[1]}: {code[2]}")

    @staticmethod
    def _xyz(report: dict[str, Any]) -> dict[str, float]:
        position = report.get("machine_position")
        if not position or not {"X", "Y", "Z"} <= position.keys():
            raise MachineError("The machine did not report a position.")
        return {axis: position[axis] for axis in "XYZ"}

    def _remember(self, position: dict[str, float]) -> None:
        self._session.position = position
        self._session.seen_at = time.monotonic()

    def _ready(self) -> dict[str, float]:
        """Check that the machine can be moved, and return where it is."""
        report = self._still_status()
        if report["state"] != "Idle":
            raise MachineError(f"The machine is in state {report['state']}. It must be idle before it is moved.")
        _ = self.envelope  # raises if not homed
        position = self._xyz(report)
        known = self._session.position or {}
        moved = any(abs(position[axis] - known.get(axis, 1e9)) > POSITION_TOLERANCE for axis in "XYZ")
        if moved or time.monotonic() - self._session.seen_at > HOMING_IDLE_LIMIT:
            self._session.envelope = None
            raise MachineError("The machine moved, restarted or sat unused since the last step. Home it again.")
        if report.get("spindle_speed") or "S" in report.get("accessories_on", ""):
            raise MachineError("The spindle is on. Turn it off first.")
        self._session.seen_at = time.monotonic()
        return position

    def _arrived(self, goal: dict[str, float]) -> dict[str, float]:
        position = self._xyz(self._still_status())
        if any(abs(position[axis] - goal[axis]) > POSITION_TOLERANCE for axis in "XYZ"):
            self._session.envelope = None
            raise MachineError(f"The machine reports {position} but was sent to {goal}. Home it again.")
        self._remember(position)
        return position

    def _all_settings(self) -> dict[str, str]:
        return {item["setting"]: item["value"] for item in grbl.parse_settings(self._idle_query(Query.SETTINGS))}

    def _g54_z(self) -> float:
        return float(grbl.parse_bracketed(self._idle_query(Query.OFFSETS))["G54"].split(",")[2])

    def _run(
        self,
        kind: str,
        line: str,
        *,
        timeout: float,
        corridor: tuple[dict[str, float], dict[str, float]] | None = None,
        may_touch: bool = False,
    ) -> list[str]:
        """Send one command and watch it to the end. Any surprise stops the machine."""
        try:
            self._send_command(kind, line)
            try:
                return self._watch(kind, line, timeout, corridor, may_touch)
            except (serial.SerialException, OSError):
                raise
            except Exception:
                # Never leave a move unwatched, whatever went wrong while watching it.
                if self._moving_kind(kind) and not self._halted:
                    self._halt(kind)
                raise
        except (serial.SerialException, OSError):
            # The controller may still be moving. Try to stop it even if the port looks broken.
            try:
                self._write_stop(RESET)
            except (serial.SerialException, OSError):
                log.error("Could not send a stop after losing the connection")
            raise
        finally:
            self._phase = None

    @staticmethod
    def _moving_kind(kind: str) -> bool:
        return kind in ("home", "jog", "probe")

    def _watch(
        self,
        kind: str,
        line: str,
        timeout: float,
        corridor: tuple[dict[str, float], dict[str, float]] | None,
        may_touch: bool,
    ) -> list[str]:
        started = heard = time.monotonic()
        next_poll = started
        replies: list[str] = []
        acknowledged = False
        idle_reports = 0
        suspicions = 0
        moving = corridor is not None
        fastest = float(line.rsplit("F", 1)[1]) * 1.2 + 10 if moving else 0.0
        while True:
            now = time.monotonic()
            if self._stop.is_set():
                self._halt(kind)
                raise Stopped("Stopped on request.")
            if now - started > timeout:
                self._halt(kind)
                raise MachineError("The move took too long and was stopped.")
            if moving and now - heard > max(1.5, self._poll * 10):
                self._halt(kind)
                raise MachineError("The machine stopped reporting its position, so the move was stopped.")
            if moving and now >= next_poll:
                self._send(Query.STATUS)
                next_poll = now + self._poll
            reply = self._read_line(now + self._poll / 2)
            if reply is None:
                continue
            if reply.startswith("Grbl "):
                raise MachineError("The controller restarted during the move. Home the machine again.")
            code = grbl.parse_code(reply)
            if code and code[0] == "alarm":
                raise MachineError(f"The machine raised alarm {code[1]}: {code[2]}")
            self._raise_if_rejected(reply, line)
            if reply == "ok":
                acknowledged = True
                if kind != "jog":
                    return replies
                continue
            report = self._note_status(reply)
            if report is None:
                replies.append(reply)
                continue
            if corridor is None:
                continue
            if not report.get("machine_position"):
                continue  # Garbled. If this goes on, the silence limit above stops the move.
            heard = time.monotonic()
            problem = self._problem(report, corridor, fastest, may_touch)
            if problem:
                # One garbled report must not end a good move, so ask again at once and believe the second.
                suspicions += 1
                if suspicions == 2:
                    self._halt(kind)
                    self._session.envelope = None
                    raise MachineError(f"{problem}, so the move was stopped. Home the machine again.")
                next_poll = 0.0
                continue
            suspicions = 0
            # A report can cross with the acknowledgement, so wait for two idle ones after it.
            idle_reports = idle_reports + 1 if acknowledged and report["state"] == "Idle" else 0
            if idle_reports == 2:
                return replies

    def _stream(self, lines: tuple[Line, ...], start: dict[str, float], progress: Callable[[int, int], None]) -> None:
        """Send lines one by one, each after the last was accepted, while following the reported position.

        A line whose answer is garbled, missing or an error is sent again. That is safe: the machine does not
        act on a line it rejects, and a line that it did accept leads to where it already is.
        """
        follower = PathFollower(start)
        sent, sends, waiting, resent = 0, 0, False, 0
        sent_at = heard = moved = time.monotonic()
        next_poll = 0.0
        rpm = 0  # what the spindle should do, or -1 while that is changing
        proven = True  # whether the spindle was seen at its speed since it was started
        idle_reports = suspicions = 0
        last_position: dict[str, float] | None = None
        poll = self._poll / 2
        while True:
            now = time.monotonic()
            if self._stop.is_set():
                self._halt("job")
                raise Stopped("Stopped on request.")
            if now - heard > max(1.5, self._poll * 10):
                raise MachineError("The machine stopped reporting its position, so the job was stopped.")
            if not waiting and sent < len(lines) and (proven or lines[sent].kind != "cut"):
                line = lines[sent]
                if sends == MAX_SENDS:
                    raise MachineError(f"The machine did not accept {line.text} (line {line.source}), so the job was stopped.")
                resent += sends > 0
                if line.kind == "cut" and sends == 0:
                    follower.add(line)
                if line.kind == "spindle":
                    rpm = -1
                self._send_command(line.kind, line.text)
                sends, waiting, sent_at, idle_reports = sends + 1, True, now, 0
            if now >= next_poll:
                self._send(Query.STATUS)
                next_poll = now + poll
            reply = self._read_line(now + poll / 2)
            if not reply or self._stop.is_set():
                continue
            if reply.startswith("Grbl "):
                raise MachineError("The controller restarted during the job. Home the machine again.")
            code = grbl.parse_code(reply)
            if code and (code[0] == "alarm" or code[1] == 9):
                raise MachineError(f"The machine raised {code[0]} {code[1]}: {code[2]}")
            if reply == "ok":
                if waiting:
                    waiting, sends = False, 0
                    if lines[sent].kind == "spindle":
                        rpm = lines[sent].rpm
                        proven = rpm == 0
                    sent += 1
                    progress(sent, resent)
                continue
            report = self._note_status(reply)
            if report is None:
                if waiting and not any(mark in reply for mark in "<>|["):
                    log.warning("Answer to %s was %r, sending it again", lines[sent].text, reply)
                    waiting = False
                continue
            position = report.get("machine_position")
            if not position or not {"X", "Y", "Z"} <= position.keys():
                continue  # Garbled. If this goes on, the silence limit above stops the job.
            heard = time.monotonic()
            state = report["state"]
            paused = state in ("Hold", "Door")
            position = {axis: position[axis] for axis in "XYZ"}
            problem = follower.problem(position, report.get("feed_rate") or 0.0)
            if state not in ("Idle", "Run", "Hold", "Door"):
                problem = f"The machine went into state {state}"
            speed = report.get("spindle_speed", 0.0 if not proven else rpm)
            settling = waiting and lines[sent].kind == "dwell"  # it may take a moment to reach its speed
            if not problem and rpm >= 0 and not (paused or settling) and abs((speed or 0.0) - rpm) > rpm * 0.1:
                problem = f"The spindle reports {speed:g} rpm instead of {rpm}"
            if problem:
                # One garbled report must not end a good job, so ask again at once and believe the second.
                suspicions += 1
                if suspicions == 2:
                    raise MachineError(f"{problem}, so the job was stopped. Home the machine again.")
                next_poll = 0.0
                continue
            suspicions = 0
            proven = proven or (rpm > 0 and not (paused or settling))
            if position != last_position or paused:
                moved, last_position = heard, position
            elif heard - moved > STUCK_LIMIT:
                raise MachineError("The machine stopped moving during the job, so the job was stopped.")
            idle_reports = idle_reports + 1 if state == "Idle" else 0
            if idle_reports < 3:
                continue
            if waiting:
                # Idle with no answer means that the line or its answer was lost.
                patience = {"cut": 0.5, "spindle": 5.0, "dwell": lines[sent].seconds + 2.0}[lines[sent].kind]
                if heard - sent_at > patience:
                    log.warning("No answer to %s, sending it again", lines[sent].text)
                    waiting = False
            elif sent == len(lines):
                return

    def _stop_after_losing_the_port(self) -> None:
        """The controller finishes the lines it has and leaves the spindle on, so try hard to reach it again."""
        self._drop()
        for _ in range(10):
            try:
                self._open()
                self._write_stop(RESET)
                log.warning("Reached the machine again and sent a stop")
                return
            except (serial.SerialException, OSError):
                self._drop()
                time.sleep(self._timeout / 3)
        log.error("Could not send a stop after losing the connection")

    def _problem(
        self,
        report: dict[str, Any],
        corridor: tuple[dict[str, float], dict[str, float]],
        fastest: float,
        may_touch: bool,
    ) -> str | None:
        """Say what is wrong with a move, going by one status report."""
        position = self._xyz(report)
        low, high = corridor
        for axis in "XYZ":
            least, most = sorted((low[axis], high[axis]))
            if not least - CORRIDOR_MARGIN <= position[axis] <= most + CORRIDOR_MARGIN:
                return f"{axis} left the approved path at {position[axis]} mm"
        if (report.get("feed_rate") or 0.0) > fastest:
            return f"The machine moved at {report['feed_rate']:g} mm/min, faster than approved"
        if not may_touch and "P" in report.get("active_input_pins", ""):
            return "The probe clip touched something during a travel move"
        return None

    def _halt(self, kind: str) -> None:
        """Bring the machine to a stop. A cancelled jog keeps its position, a reset does not."""
        self._halted = True
        if kind == "jog":
            self._write_stop(JOG_CANCEL)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                self._send(Query.STATUS)
                reply = self._read_line(time.monotonic() + self._poll)
                report = self._note_status(reply) if reply else None
                if report and report["state"] == "Idle":
                    self._drain(self._poll * 2)
                    self._remember(self._xyz(self._status()))
                    return
        self._session.envelope = None
        for _ in range(3):
            self._write_stop(RESET)
            self._drain(1.0)
            if self._has_stopped():
                return
            log.warning("No sign that the machine has stopped, sending the stop again")

    def _has_stopped(self) -> bool:
        """Ask once or twice, without giving up the connection as `_status` does."""
        for _ in range(2):
            self._send(Query.STATUS)
            deadline = time.monotonic() + 0.3
            while (reply := self._read_line(deadline)) is not None:
                report = self._note_status(reply)
                if report:
                    return report["state"] in ("Idle", "Alarm") and not report.get("spindle_speed")
        return False
