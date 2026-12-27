"""Reading G-code jobs. No I/O happens here.

A job is never passed on as it was written. `read_program` accepts a small, common
part of G-code and refuses everything else. `place` then turns it into plain
straight lines in machine coordinates, each complete in itself. A line that gets
lost or garbled on the way can therefore not change what the next ones mean, and
sending one twice does no harm.
"""

import math
import re
from dataclasses import dataclass, field

from .limits import SAFE_Z, Envelope, LimitError

MAX_BYTES = 10_000_000
MAX_MOVES = 300_000
XY_LIMIT = 1000  # mm/min, also used for travel
Z_LIMIT = 300
MAX_DWELL = 10.0
SPIN_UP = 3.0
ARC_ERROR = 0.01  # mm between an arc and the straight lines that replace it
ACCELERATION = 50.0  # mm/s2 on every axis, $120 to $122 on the real machine. Only used to estimate the time
JUNCTION = 0.01  # $11, how closely corners are followed. It decides how much the machine slows down in them
LINE_SECONDS = 0.01  # sending one line and getting its answer over USB
AIR_DEPTH = 15.0  # how far below the top an air run may go
TOP = math.inf  # stands for the top of the machine, wherever that is in job coordinates

_WORD = re.compile(r"([A-Z])([+-]?(?:\d+\.?\d*|\.\d+))")
_MODES = {0: "motion", 1: "motion", 2: "motion", 3: "motion", 4: "once", 17: "plane", 20: "units", 21: "units",
          40: "radius", 49: "length", 53: "once", 54: "zero", 61: "path", 64: "path", 80: "motion", 90: "distance",
          91: "distance", 91.1: "arc", 94: "feed"}  # fmt: skip
_WHY_NOT = {
    10: "it changes a stored zero", 18: "only the XY plane is supported", 19: "only the XY plane is supported",
    28: "it moves to a stored place. Turn off G28 in your CAM program", 30: "it moves to a stored place",
    43: "tool length offsets are not supported", 92: "it changes the zero",
}  # fmt: skip


class GcodeError(ValueError):
    """The job contains something this server does not run."""


@dataclass(frozen=True)
class Move:
    """A straight line to a point in job coordinates."""

    x: float
    y: float
    z: float
    feed: float | None  # None is a rapid move
    source: int


@dataclass(frozen=True)
class Spindle:
    rpm: int
    source: int


@dataclass(frozen=True)
class Dwell:
    seconds: float
    source: int


@dataclass
class Program:
    steps: list[Move | Spindle | Dwell] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    not_for_cutting: list[str] = field(default_factory=list)

    @property
    def moves(self) -> list[Move]:
        return [step for step in self.steps if isinstance(step, Move)]

    @property
    def top_speed(self) -> int:
        return max((step.rpm for step in self.steps if isinstance(step, Spindle)), default=0)

    def extent(self) -> dict[str, tuple[float, float]]:
        """The lowest and highest job coordinate of each axis."""
        heights = [move.z for move in self.moves if move.z != TOP] or [0.0]
        xs, ys = [move.x for move in self.moves], [move.y for move in self.moves]
        return {"X": (min(xs), max(xs)), "Y": (min(ys), max(ys)), "Z": (min(heights), max(heights))}


@dataclass(frozen=True)
class Line:
    """One line to send, and what should be true once it is done."""

    kind: str  # cut, spindle or dwell
    text: str
    source: int
    target: dict[str, float] | None = None
    feed: int = 0
    rpm: int = 0
    seconds: float = 0.0


def read_program(text: str) -> Program:
    if len(text.encode()) > MAX_BYTES:
        raise GcodeError(f"The job is larger than {MAX_BYTES // 1_000_000} MB, which is the limit for now.")
    reader = _Reader()
    for number, line in enumerate(text.splitlines(), 1):
        try:
            if reader.line(line, number):
                break
        except GcodeError as error:
            raise GcodeError(f"Line {number} ({line.strip()[:60]}): {error}") from None
    if not reader.program.moves:
        raise GcodeError("The job contains no movement in X and Y.")
    return reader.program


class _Reader:
    def __init__(self) -> None:
        self.program = Program()
        self._x: float | None = None  # unknown until the job says where to go
        self._y: float | None = None
        self._z = TOP
        self._pending_z = False  # Z was set before X and Y were known
        self._motion: int | None = None
        self._feed: float | None = None
        self._speed = 0
        self._spinning = False
        self._scale = 1.0
        self._relative = False
        self._tool: float | None = None

    def line(self, raw: str, number: int) -> bool:
        """Read one line. Returns True at the end of the program."""
        self._number = number
        text = re.sub(r"\([^()]*\)", "", raw.split(";", 1)[0]).upper()
        text = re.sub(r"\s+", "", text)
        if text in ("", "%") or re.fullmatch(r"O\d+", text):
            return False
        if _WORD.sub("", text):
            raise GcodeError("this can't be read as G-code")
        words = [(letter, float(value)) for letter, value in _WORD.findall(text)]
        codes = [value for letter, value in words if letter == "G"]
        self._check_codes(codes)
        functions = [value for letter, value in words if letter == "M"]
        values: dict[str, float] = {}
        for letter, value in words:
            if letter in "GMN":
                continue
            if letter not in "XYZIJRFSPT":
                raise GcodeError(f"{letter} is not supported")
            if letter in values:
                raise GcodeError(f"{letter} appears twice")
            values[letter] = value
        # Units and distance mode count for the whole line.
        self._scale = 25.4 if 20 in codes else 1.0 if 21 in codes else self._scale
        self._relative = 91 in codes or (self._relative and 90 not in codes)
        for letter in "XYZIJRF":
            if letter in values:
                values[letter] *= self._scale
        if "F" in values:
            if values["F"] < 1:
                raise GcodeError("the feed must be at least 1 mm/min")
            self._feed = values.pop("F")
        speed_changed = "S" in values
        if speed_changed:
            self._speed = round(values.pop("S"))
        if "T" in values:
            tool = values.pop("T")
            if self._tool not in (None, tool):
                raise GcodeError("the job uses more than one tool. Save one file per tool")
            self._tool = tool
        ended = self._functions(functions, speed_changed)
        self._movement(codes, values)
        return ended

    def _check_codes(self, codes: list[float]) -> None:
        groups = []
        for code in codes:
            if code not in _MODES:
                raise GcodeError(f"G{code:g} is not supported" + (f": {_WHY_NOT[int(code)]}" if code in _WHY_NOT else ""))
            groups.append(_MODES[code] if code not in (4, 53) else str(code))
        if len(groups) != len(set(groups)):
            raise GcodeError("two commands on this line contradict each other")

    def _functions(self, functions: list[float], speed_changed: bool) -> bool:
        ended = False
        if len(functions) != len(set(functions)) or {3, 5} <= set(functions):
            raise GcodeError("two M commands on this line contradict each other")
        for code in sorted(functions):
            if code == 3:
                self._spinning = True
                speed_changed = True
            elif code == 5:
                self._spinning = speed_changed = False
                self.program.steps.append(Spindle(0, self._number))
            elif code in (2, 30):
                ended = True
            elif code == 6 and not self.program.steps:
                self.program.ignored.append("the tool change at the start (M6)")
            elif code in (7, 8, 9):
                if "coolant (M7 to M9)" not in self.program.ignored:
                    self.program.ignored.append("coolant (M7 to M9)")
            elif code == 6:
                raise GcodeError("tool changes are not supported. Save one file per tool")
            elif code in (0, 1):
                raise GcodeError("pauses are not supported")
            else:
                raise GcodeError(f"M{code:g} is not supported")
        if self._spinning and speed_changed:
            if self._speed <= 0:
                raise GcodeError("the spindle is started without a speed (S)")
            self.program.steps.append(Spindle(self._speed, self._number))
        return ended

    def _movement(self, codes: list[float], values: dict[str, float]) -> None:
        for code in codes:
            if _MODES[code] == "motion":
                self._motion = None if code == 80 else int(code)
        if 4 in codes:
            if set(values) != {"P"} or not 0 <= values["P"] <= MAX_DWELL:
                raise GcodeError(f"G4 needs only P, from 0 to {MAX_DWELL:g} seconds")
            self.program.steps.append(Dwell(values["P"], self._number))
            return
        if not values:
            if 53 in codes:
                raise GcodeError("G53 needs a move")
            return
        if 53 in codes:
            # Post-processors use this to lift the tool out of the way. The server's own top does the same.
            if self._motion != 0 or set(values) != {"Z"} or self._relative:
                raise GcodeError("G53 is only supported as G53 G0 Z, to lift the tool")
            self._go(self._x, self._y, TOP, None)
            return
        if self._motion is None:
            raise GcodeError("there is no G0, G1, G2 or G3 to say how to move")
        x, y, z = (self._target(axis, at, values) for axis, at in (("X", self._x), ("Y", self._y), ("Z", self._z)))
        if self._motion in (0, 1):
            if set(values) - set("XYZ"):
                raise GcodeError("a straight move only takes X, Y and Z")
            assert z is not None
            self._go(x, y, z, None if self._motion == 0 else self._needed_feed())
            return
        self._arc(x, y, z, values)

    def _target(self, axis: str, at: float | None, values: dict[str, float]) -> float | None:
        if axis not in values:
            return at
        if not self._relative:
            return values[axis]
        if at is None or at == TOP:
            raise GcodeError(f"a relative {axis} move needs a known starting point")
        return at + values[axis]

    def _needed_feed(self) -> float:
        if self._feed is None:
            raise GcodeError("there is no feed (F) for this move")
        return self._feed

    def _go(self, x: float | None, y: float | None, z: float, feed: float | None) -> None:
        if x is None and y is None:
            if feed is not None and z <= 0:
                raise GcodeError("the job cuts before it says where X and Y are")
            self._z, self._pending_z = z, True
            return
        if x is None or y is None:
            raise GcodeError("the first move must give both X and Y")
        before = (self._x, self._y, self._z)
        if self._pending_z or self._x is None:
            # Travel to the first point at the top, then come down.
            self._add(x, y, TOP, None)
            before, self._pending_z = (x, y, TOP), False
        self._x, self._y, self._z = x, y, z
        if (x, y, z) == before:
            return
        problems = self.program.not_for_cutting
        if feed is None and z < 0 and (z < before[2] or (x, y) != before[:2]):
            problems.append(f"line {self._number} is a rapid move (G0) below the top of the stock")
        if z < 0 and not self._spinning:
            problems.append(f"line {self._number} goes into the stock with the spindle off")
        self._add(x, y, z, feed)

    def _add(self, x: float, y: float, z: float, feed: float | None) -> None:
        if len(self.program.steps) >= MAX_MOVES:
            raise GcodeError(f"the job has more than {MAX_MOVES} moves")
        self.program.steps.append(Move(x, y, z, feed, self._number))

    def _arc(self, x: float | None, y: float | None, z: float | None, values: dict[str, float]) -> None:
        x0, y0, z0 = self._x, self._y, self._z
        if x0 is None or y0 is None or z0 == TOP or self._pending_z:
            raise GcodeError("an arc needs a known starting point")
        assert x is not None and y is not None and z is not None
        feed = self._needed_feed()
        if not {"X", "Y"} & set(values) and "R" in values:
            raise GcodeError("an arc with R needs X or Y")
        clockwise = self._motion == 2
        if "R" in values:
            if set(values) & set("IJP"):
                raise GcodeError("an arc takes either R or I and J")
            cx, cy = _center(x0, y0, x, y, values["R"], clockwise)
        elif {"I", "J"} & set(values) and "P" not in values:
            cx, cy = x0 + values.get("I", 0.0), y0 + values.get("J", 0.0)
        else:
            raise GcodeError("an arc needs R or I and J")
        radius, end = math.hypot(x0 - cx, y0 - cy), math.hypot(x - cx, y - cy)
        if radius < 0.001 or abs(radius - end) > max(0.005, 0.001 * radius):
            raise GcodeError("the arc's end is not on its circle")
        first = math.atan2(y0 - cy, x0 - cx)
        sweep = math.atan2(y - cy, x - cx) - first
        if clockwise:
            sweep = sweep - 2 * math.pi if sweep >= -1e-6 else sweep
            sweep = sweep + 2 * math.pi if sweep < -2 * math.pi - 1e-6 else sweep
        else:
            sweep = sweep + 2 * math.pi if sweep <= 1e-6 else sweep
            sweep = sweep - 2 * math.pi if sweep > 2 * math.pi + 1e-6 else sweep
        step = 2 * math.acos(1 - min(ARC_ERROR / radius, 0.5))
        pieces = max(1, math.ceil(abs(sweep) / step))
        for piece in range(1, pieces):
            angle = first + sweep * piece / pieces
            self._go(cx + radius * math.cos(angle), cy + radius * math.sin(angle), z0 + (z - z0) * piece / pieces, feed)
        self._go(x, y, z, feed)


def _center(x0: float, y0: float, x: float, y: float, radius: float, clockwise: bool) -> tuple[float, float]:
    chord = math.hypot(x - x0, y - y0)
    if chord < 0.001:
        raise GcodeError("a full circle needs I and J")
    if chord > 2 * abs(radius) + 0.005:
        raise GcodeError("the arc's radius is too small to reach its end")
    height = math.sqrt(max(0.0, radius**2 - (chord / 2) ** 2))
    side = height if clockwise == (radius < 0) else -height
    return (x0 + x) / 2 - side * (y - y0) / chord, (y0 + y) / 2 + side * (x - x0) / chord


def place(
    program: Program, zero: dict[str, float], start: dict[str, float], envelope: Envelope, *, air: bool
) -> tuple[Line, ...]:
    """Turn a job into lines to send, in machine coordinates. Starts and ends at the top, with the spindle off.

    An air run ignores the Z zero. It plays the job right below the top of the machine, at travel speed.
    """
    lines: list[Line] = []
    at = {**start, "Z": SAFE_Z}
    highest = program.extent()["Z"][1]

    def go(target: dict[str, float], feed: float | None, source: int) -> None:
        nonlocal at
        target = {axis: round(value, 3) + 0.0 for axis, value in target.items()}
        try:
            envelope.check(target)
        except LimitError as error:
            raise GcodeError(f"Line {source}: in machine coordinates, {error}") from None
        target = {"X": max(target["X"], 0.0), "Y": max(target["Y"], 0.0), "Z": min(target["Z"], SAFE_Z)}
        if target == at:
            return
        length = math.dist(tuple(at.values()), tuple(target.values()))
        vertical = abs(target["Z"] - at["Z"]) / length
        speed = min(XY_LIMIT if feed is None or air else feed, XY_LIMIT, Z_LIMIT / vertical if vertical else XY_LIMIT)
        speed = max(1, int(speed))
        words = "".join(f"{axis}{target[axis]:.3f}" for axis in "XYZ")
        lines.append(Line("cut", f"G90G21G94G53G1{words}F{speed}", source, target, speed, rpm))
        at = target

    def spin(speed: int, source: int) -> None:
        nonlocal rpm
        if air or speed == rpm:
            return
        rpm = speed
        lines.append(Line("spindle", f"M3S{speed}" if speed else "M5", source, rpm=rpm))
        if speed:
            lines.append(Line("dwell", f"G4P{SPIN_UP:.3f}", source, rpm=rpm, seconds=SPIN_UP))

    rpm = 0
    source = 0
    for step in program.steps:
        source = step.source
        if isinstance(step, Spindle):
            spin(step.rpm, source)
        elif isinstance(step, Dwell):
            lines.append(Line("dwell", f"G4P{step.seconds:.3f}", source, rpm=rpm, seconds=step.seconds))
        else:
            if step.z == TOP:
                z = SAFE_Z
            else:
                z = max(step.z - highest, -AIR_DEPTH) if air else step.z + zero["Z"]
            go({"X": step.x + zero["X"], "Y": step.y + zero["Y"], "Z": z}, step.feed, source)
    go({**at, "Z": SAFE_Z}, None, source)
    if not air:
        rpm = 0
        lines.append(Line("spindle", "M5", source))
    return tuple(lines)


def run_time(lines: tuple[Line, ...], start: dict[str, float]) -> float:
    """Estimate how many seconds a job takes, with the slowing down in corners that GRBL plans.

    A relief is thousands of tiny moves that never reach their full speed, so length divided by speed is far too low.
    """
    total = sum(line.seconds for line in lines if line.target is None)
    points = [tuple(start[axis] for axis in "XYZ")] + [tuple(line.target.values()) for line in lines if line.target]
    feeds = [line.feed / 60 for line in lines if line.target]
    lengths = [math.dist(a, b) for a, b in zip(points, points[1:], strict=False)]
    moves = [
        (tuple((q - p) / length for p, q in zip(a, b, strict=True)), length, feed)
        for a, b, length, feed in zip(points, points[1:], lengths, feeds, strict=False)
        if length
    ]
    if not moves:
        return total
    limits = [_along(direction) for direction, _, _ in moves]
    # The speed at each corner: what the corner allows, and what can be reached and braked from around it.
    corners = [0.0] * (len(moves) + 1)
    for index in range(1, len(moves)):
        (before, _, feed_before), (after, _, feed_after) = moves[index - 1], moves[index]
        corners[index] = min(_corner_speed(before, after), feed_before, feed_after)
    for index in range(len(moves) - 1, -1, -1):
        corners[index] = min(corners[index], math.sqrt(corners[index + 1] ** 2 + 2 * limits[index] * moves[index][1]))
    for index, (_, length, _) in enumerate(moves):
        corners[index + 1] = min(corners[index + 1], math.sqrt(corners[index] ** 2 + 2 * limits[index] * length))
    for index, (_, length, feed) in enumerate(moves):
        enter, leave, limit = corners[index], corners[index + 1], limits[index]
        top = min(feed, math.sqrt((enter**2 + leave**2) / 2 + limit * length))
        steady = max(0.0, length - (2 * top**2 - enter**2 - leave**2) / (2 * limit))
        total += max((2 * top - enter - leave) / limit + steady / top, LINE_SECONDS)
    return total


def _along(direction: tuple[float, ...]) -> float:
    """The acceleration in a direction, when every axis has its own limit."""
    return ACCELERATION / max(abs(part) for part in direction)


def _corner_speed(before: tuple[float, ...], after: tuple[float, ...]) -> float:
    """GRBL's junction deviation."""
    cosine = -sum(p * q for p, q in zip(before, after, strict=True))
    if cosine > 0.999999:
        return 0.0  # straight back
    if cosine < -0.999999:
        return math.inf  # straight on
    change = [q - p for p, q in zip(before, after, strict=True)]
    size = math.hypot(*change)
    half = math.sqrt((1 - cosine) / 2)
    return math.sqrt(_along(tuple(part / size for part in change)) * JUNCTION * half / (1 - half))


class PathFollower:
    """Knows which lines the machine may be working on, and tells whether a reported position fits them."""

    TOLERANCE = 0.1
    BUFFERED = 50  # GRBL plans up to 35 lines ahead, and prepares a few more

    def __init__(self, start: dict[str, float]) -> None:
        self._points = [tuple(start[axis] for axis in "XYZ")]
        self._feeds: list[int] = []
        self._at = 0

    def add(self, line: Line) -> None:
        assert line.target is not None
        self._points.append(tuple(line.target[axis] for axis in "XYZ"))
        self._feeds.append(line.feed)
        self._at = max(self._at, len(self._feeds) - self.BUFFERED)

    def problem(self, position: dict[str, float], feed: float) -> str | None:
        point = tuple(position[axis] for axis in "XYZ")
        if not self._feeds:
            if math.dist(point, self._points[0]) > self.TOLERANCE:
                return "The machine moved before the job began"
            return None
        for index in range(self._at, len(self._feeds)):
            if _distance(point, self._points[index], self._points[index + 1]) <= self.TOLERANCE:
                self._at = index
                break
        else:
            return "The machine left the approved path at " + " ".join(f"{a}{v:g}" for a, v in position.items())
        if feed > max(self._feeds[self._at :]) * 1.2 + 10:
            return f"The machine moved at {feed:g} mm/min, faster than approved"
        return None


def _distance(point: tuple[float, ...], a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """From a point to the straight line between two others."""
    along = [q - p for p, q in zip(a, b, strict=True)]
    square = sum(v * v for v in along)
    share = 0.0 if not square else sum((p - q) * v for p, q, v in zip(point, a, along, strict=True)) / square
    share = min(1.0, max(0.0, share))
    return math.dist(point, [p + v * share for p, v in zip(a, along, strict=True)])
