"""A pretend Cubiko on a local TCP port, for trying the server without a machine.

It follows GRBL 1.1 and copies the settings and build options read from a real
Cubiko (firmware V44.20250807). It homes, jogs, probes and runs jobs, in fast time,
and tests can make it misbehave. It can't show how the real machine's mechanics behave.
"""

import re
import socketserver
import threading
import time
from collections.abc import Callable
from typing import Any

BANNER = b"\r\nGrbl 1.1f ['$' for help]\r\n"
SETTINGS = {
    "0": "10", "1": "255", "2": "0", "3": "0", "4": "0", "5": "1", "6": "1", "10": "3", "11": "0.010",
    "12": "0.002", "13": "0", "20": "0", "21": "1", "22": "1", "23": "3", "24": "50.000", "25": "200.000",
    "26": "250", "27": "1.000", "30": "10000", "31": "0", "32": "0", "40": "0", "41": "0", "42": "0",
    "43": "148.000", "44": "109.000", "45": "2.000", "46": "1.000",
    "100": "800.000", "101": "800.000", "102": "800.000", "103": "177.777",
    "110": "2000.000", "111": "2000.000", "112": "2000.000", "113": "2000.000",
    "120": "50.000", "121": "50.000", "122": "50.000", "123": "50.000",
    "130": "152.000", "131": "113.000", "132": "39.000", "133": "9999.000",
}  # fmt: skip
AXES = "XYZ"
PLANNER_BLOCKS = 35
JOB_LINE = re.compile(r"(?:[GXYZF]-?\d+(?:\.\d+)?)+")


class Refused(ValueError):
    """A command that GRBL answers with a certain error number."""

    def __init__(self, code: int = 3) -> None:
        super().__init__(code)
        self.code = code


class Simulator(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int = 0, speed: float = 200.0) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.speed = speed  # how many times faster than the real machine
        self.settings = dict(SETTINGS)
        self.state = "Idle"
        self.position = {"X": 0.0, "Y": 0.0, "Z": 0.0}
        self.work_z = 0.0
        self.panel_zero = {"X": 0.0, "Y": 0.0, "Z": 0.0}  # G92
        self.path: list[tuple[float, float, float]] = []  # where a job really went
        self.paused = False
        self.relative = False
        self.motion = "G0"
        self.probe_result = "0.000,0.000,0.000,0.000:0"
        self.surface: float | None = -20.0  # machine Z where the tool touches metal
        self.tilt = 0.0  # how much the surface rises per mm of X
        self.switches = ""  # limit switches pressed by hand
        self.clip = False  # held against the tool by hand
        self.spindle = 0
        self.feed = 0.0
        self.reports = 0
        self.received = bytearray()
        self.commands: list[str] = []
        # Faults
        self.alarm: int | None = None
        self.silent = False
        self.mute_status_in: str | None = None  # stop answering `?` in this state
        self.rejected: set[str] = set()
        self.garbled: set[int] = set()  # answers to spoil, counted from now
        self.leftover = b""
        self.alter_command: Callable[[str], str] | None = None  # garbles what the machine receives
        self.alter_report: Callable[[str], str] | None = None  # garbles status reports
        self.alter_answer: Callable[[str], str | None] | None = None  # garbles or drops answers to job lines
        self.spindle_works = True
        self.lost_mm = 0.0  # end each jog this far short
        self.wrong_way = False
        self.home_position = 0.0
        self.home_alarm: int | None = None
        self.ignore_settings = False
        self.restart_during: str | None = None
        self._cancel = threading.Event()
        self._reset = threading.Event()

    @property
    def device(self) -> str:
        return f"socket://127.0.0.1:{self.server_address[1]}"

    def start(self) -> "Simulator":
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()
        return self

    @property
    def touching(self) -> bool:
        if self.clip:
            return True
        return self.surface is not None and self.position["Z"] <= self.surface + self.tilt * self.position["X"] + 1e-9

    def report(self) -> bytes:
        # Real GRBL only includes the work offset now and then.
        self.reports += 1
        position = self.position  # replaced as a whole while moving, so one report never mixes two moments
        x, y, z = (position[axis] for axis in AXES)
        pressed = ("P" if self.touching else "") + self.switches
        pins = f"|Pn:{pressed}" if pressed else ""
        a, b, c = (value for value in self.offset().values())
        extra = f"|WCO:{a:.3f},{b:.3f},{c:.3f},0.000" if self.reports % 10 == 1 else ""
        state = "Hold:0" if self.paused and self.state == "Run" else self.state
        report = f"<{state}|MPos:{x:.3f},{y:.3f},{z:.3f},0.000|Bf:35,254|FS:{self.feed:g},{self.spindle}{pins}{extra}>"
        return (self.alter_report(report) if self.alter_report else report).encode() + b"\r\n"

    def offset(self) -> dict[str, float]:
        return {**self.panel_zero, "Z": self.panel_zero["Z"] + self.work_z}

    def reply(self, command: str) -> list[str]:
        """Answer a command that finishes at once."""
        if command == "$$":
            return [f"${key}={value}" for key, value in self.settings.items()]
        if command == "$I":
            return ["[VER:SIMULATOR.1.1f:]", "[OPT:VMZ0L,35,254]"]
        if command == "$G":
            return [f"[GC:{self.motion} G54 G17 G21 {'G91' if self.relative else 'G90'} G94 M5 M9 T0 F0 S0]"]
        if command == "$#":
            panel = ",".join(f"{self.panel_zero[axis]:.3f}" for axis in AXES)
            return [f"[G54:0.000,0.000,{self.work_z:.3f},0.000]", f"[G92:{panel},0.000]", "[TLO:0.000]", f"[PRB:{self.probe_result}]"]
        if match := re.fullmatch(r"(G0|G80)G90", command):
            self.motion = match[1]
            self.relative = False
            return []
        if match := re.fullmatch(r"G10L2P1Z(-?[\d.]+)", command):
            if self.motion == "G80":
                raise Refused(31)  # GRBL allows no axis words at all in this mode
            self.work_z = float(match[1])
            return []
        if match := re.fullmatch(r"\$(\d+)=([\d.]+)", command):
            if match[1] not in self.settings:
                raise Refused
            if not self.ignore_settings:
                self.settings[match[1]] = match[2]
            return []
        raise Refused


class _Handler(socketserver.BaseRequestHandler):
    server: Simulator

    def setup(self) -> None:
        self._send_lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._blocks: list[tuple[dict[str, float], float]] = []  # accepted moves
        self._held: str | None = None  # a job line that has not been accepted yet
        self._working = False

    def send(self, data: bytes) -> None:
        try:
            with self._send_lock:
                self.request.sendall(data)
        except OSError:
            pass

    def handle(self) -> None:
        sim = self.server
        self.send(BANNER)
        if sim.alarm is not None:
            self.send(f"ALARM:{sim.alarm}\r\n".encode())
        line = sim.leftover
        while data := self._receive():
            sim.received += data
            if sim.silent:
                continue
            for value in data:
                byte = bytes([value])
                if byte == b"?":
                    if sim.state != sim.mute_status_in:
                        self.send(sim.report())
                elif byte == b"\x85":
                    sim._cancel.set()
                elif byte == b"\x18":
                    self._reset()
                elif byte == b"\n":
                    self._command(line.decode("ascii", "replace").strip())
                    line = b""
                else:
                    line += byte

    def _receive(self) -> bytes:
        try:
            return self.request.recv(256)
        except OSError:
            return b""

    def _reset(self) -> None:
        sim = self.server
        sim.relative = False
        sim.motion = "G0"
        if sim.state in ("Jog", "Run", "Home"):
            sim._reset.set()  # the moving thread raises the alarm
            return
        sim.state = "Idle"
        sim.spindle = 0
        self.send(BANNER)

    def _command(self, command: str) -> None:
        sim = self.server
        sim.commands.append(command)
        if sim.alter_command:
            command = sim.alter_command(command)
        if command in sim.rejected:
            self.send(b"error:2\r\n")
            return
        if JOB_LINE.fullmatch(command) and "G53G1" in command or re.fullmatch(r"M3S\d+|M5|G4P[\d.]+", command):
            if sim.state not in ("Idle", "Run"):
                self.send(b"error:9\r\n")
                return
            with self._queue_lock:
                self._held = command
                if self._working:
                    return
                self._working = True
                sim._reset.clear()
            threading.Thread(target=self._work, daemon=True).start()
            return
        if sim.state not in ("Idle", "Alarm"):
            self.send(b"error:8\r\n")
            return
        if command == "$H" or (command.startswith(("$J=", "G91G21G38.2")) and sim.state == "Idle"):
            action: Any = self._home if command == "$H" else self._jog if command.startswith("$J=") else self._probe
            sim._cancel.clear()
            sim._reset.clear()
            sim.state = {self._home: "Home", self._jog: "Jog", self._probe: "Run"}[action]
            threading.Thread(target=action, args=(command,), daemon=True).start()
            return
        try:
            lines = sim.reply(command)
        except Refused as error:
            self.send(f"error:{error.code}\r\n".encode())
            return
        sim.garbled = {count - 1 for count in sim.garbled}
        if -1 in sim.garbled and lines:
            lines[0] = lines[0][:-3] + "]"
        self.send("".join(f"{line}\r\n" for line in [*lines, "ok"]).encode())

    def _work(self) -> None:
        """Run job lines like GRBL: moves are accepted until the planner is full, other lines once it is empty."""
        sim = self.server
        at = dict(sim.position)  # the end of the last accepted move
        while True:
            with self._queue_lock:
                line = self._held
                moving = line is not None and line.startswith("G90")
                if line is not None and (len(self._blocks) < PLANNER_BLOCKS if moving else not self._blocks):
                    self._held = None
                else:
                    line = None
                    if not self._blocks:
                        sim.state, self._working = "Idle", False
                        return
            if line is None:
                target, feed = self._blocks[0]
                sim.state = "Run"
                if self._travel(target, feed) != "arrived":
                    self._blocks.clear()
                    self._held, self._working = None, False
                    sim.spindle = 0
                    return
                self._blocks.pop(0)
                # A short wait, so that the next line can arrive before this looks idle.
                deadline = time.monotonic() + 0.02
                while not self._blocks and self._held is None and time.monotonic() < deadline:
                    time.sleep(0.001)
                continue
            if moving:
                words = {letter: float(value) for letter, value in re.findall(r"([XYZF])(-?[\d.]+)", line)}
                sim.motion = "G1"
                at = {axis: words.get(axis, at[axis]) for axis in AXES}
                self._blocks.append((dict(at), words.get("F", 100.0)))
            elif line.startswith("G4"):
                time.sleep(float(line[3:]) / sim.speed)
            elif sim.spindle_works or line == "M5":
                sim.spindle = int(line[3:] or 0)
            answer = sim.alter_answer("ok") if sim.alter_answer else "ok"
            if answer is not None:
                self.send(f"{answer}\r\n".encode())

    def _travel(self, target: dict[str, float], feed: float, *, until_touch: bool = False) -> str:
        """Move in small steps. Returns why it ended."""
        self.server.feed = feed
        try:
            return self._step(target, feed, until_touch)
        finally:
            self.server.feed = 0.0

    def _step(self, target: dict[str, float], feed: float, until_touch: bool) -> str:
        sim = self.server
        start, begun = dict(sim.position), time.monotonic()
        length = max(abs(target[axis] - start[axis]) for axis in target)
        while True:
            if sim.restart_during == sim.state:
                sim.state = "Idle"
                self.send(BANNER)
                return "restart"
            if sim._reset.is_set():
                sim.state = "Alarm"
                self.send(b"ALARM:3\r\n" + BANNER)
                return "reset"
            if sim._cancel.is_set() and sim.state == "Jog":
                return "cancel"
            if sim.paused and sim.state == "Run":
                begun += 0.002
                time.sleep(0.002)
                continue
            done = 1.0 if not length else min(1.0, (time.monotonic() - begun) * feed / 60 * sim.speed / length)
            here = {axis: start[axis] + (goal - start[axis]) * done for axis, goal in target.items()}
            sim.position = {**sim.position, **here}
            if sim.state == "Run":
                sim.path.append(tuple(sim.position[axis] for axis in AXES))
            if until_touch and sim.touching:
                if not sim.clip and sim.surface is not None:
                    sim.position["Z"] = min(start["Z"], sim.surface + sim.tilt * sim.position["X"])
                return "touch"
            if done == 1.0:
                return "arrived"
            time.sleep(0.002)

    def _home(self, _: str) -> None:
        sim = self.server
        ended = self._travel({"Z": 0.0}, 200)
        if ended == "arrived":
            ended = self._travel({"X": 0.0, "Y": 0.0}, 200)
        if ended != "arrived":
            return
        if sim.home_alarm is not None:
            sim.state = "Alarm"
            self.send(f"ALARM:{sim.home_alarm}\r\n".encode())
            return
        sim.position = dict.fromkeys(AXES, sim.home_position)
        sim.state = "Idle"
        self.send(b"ok\r\n")

    def _jog(self, command: str) -> None:
        sim = self.server
        target = {axis: float(value) for axis, value in re.findall(r"([XYZ])(-?[\d.]+)", command)}
        feed = float(command.rsplit("F", 1)[1])
        self.send(b"ok\r\n")
        for axis in target:
            if sim.wrong_way:
                target[axis] = 2 * sim.position[axis] - target[axis]
            target[axis] -= sim.lost_mm
        if self._travel(target, feed) in ("arrived", "cancel"):
            sim.state = "Idle"

    def _probe(self, command: str) -> None:
        sim = self.server
        sim.relative = True
        sim.motion = "G38.2"
        match = re.fullmatch(r"G91G21G38\.2Z(-[\d.]+)F(\d+)", command)
        assert match
        ended = self._travel({"Z": sim.position["Z"] + float(match[1])}, float(match[2]), until_touch=True)
        if ended == "arrived":
            sim.state = "Alarm"
            self.send(b"ALARM:5\r\n")
        elif ended == "touch":
            x, y, z = (sim.position[axis] for axis in AXES)
            sim.probe_result = f"{x:.3f},{y:.3f},{z:.3f},0.000:1"
            sim.position["Z"] -= 0.004  # it takes a moment to stop
            sim.state = "Idle"
            self.send(f"[PRB:{sim.probe_result}]\r\nok\r\n".encode())
