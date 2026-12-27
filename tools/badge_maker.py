#!/usr/bin/env python3
"""Makes jobs for folded pocket badges in two-color engraving plastic.

    python tools/badge_maker.py badge --above "ROBOTICS CLUB" --above "SPRINGFIELD" \
        --beside 2025 2026 --name "ALEX SAMPLE" --below "MENTOR" --out out/badge
    python tools/badge_maker.py depth-test --out out/depth-test
    python tools/badge_maker.py trial --width 76 --height 45 --angle 90 --above "ROBOTICS CLUB" \
        --name "ALEX SAMPLE" --below "MENTOR" --out out/trial

`badge` writes the lettering (.nc), the outline (-cutout.nc) and a preview (.svg).
The lettering is for a 0.5 mm flat end mill, the outline for a 1/16" one. Set the height again after changing the bit.
`trial` is for a flat piece of scrap, such as the back of an old badge, and a V bit. It writes a depth test for the
front edge (-test.nc), and the lettering for the rest of the piece once for each depth (-1.nc to -6.nc).
Positions count from the machine's front left corner, and Z0 is the top of the plastic.
The badge lies sideways on the bed, with the top of the text to the left.
Each job is read back with the server's own parser, and the preview is drawn from what that returns.
"""

import argparse
import math
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cubiko_mcp.gcode import Program, place, read_program, run_time  # noqa: E402
from cubiko_mcp.limits import MANUAL_TRAVEL, Envelope  # noqa: E402

Point = tuple[float, float]
Path_ = list[Point]

BIT = 0.5  # a flat end mill, which is also the thickness of a stroke
OUTLINE_BIT = 1.588  # 1/16 inch. The small one is too short and weak to cut through the sheet
RPM = 10000
FEED = 300
OUTLINE_FEED = 500
PLUNGE = 100
DEEPEST_PASS = 0.2  # for the lettering
CLEARANCE = 1.0
MAX_MINUTES = 60
MARGIN = 4.0  # between the text and the sides
FOLD_ROOM = 6.0  # kept free of text below the top of the face, where the plastic curves
BOTTOM_ROOM = 3.6
LINE_GAP = 1.6
SMALL, LARGE, LOWER = 4.0, 5.6, 3.4  # height of the capitals: lines above, name, lines below. Long lines get smaller
SMALLEST = 2.6
BOLD = 0.16  # how far the name's extra passes lie from the middle of the stroke
BED = {"X": MANUAL_TRAVEL["X"] / 2, "Y": MANUAL_TRAVEL["Y"] / 2}  # the middle of the travel


class BadgeError(ValueError):
    """The badge can't be made as asked."""


class TooLong(BadgeError):
    """A line of text doesn't fit."""


@dataclass(frozen=True)
class Bit:
    """A flat end mill, or a V bit if it has an angle. The tip is the width at the very end, in mm."""

    tip: float = BIT
    angle: float = 0.0

    def width(self, depth: float) -> float:
        """How wide a stroke is at the surface."""
        return self.tip + 2 * depth * math.tan(math.radians(self.angle / 2))

    def __str__(self) -> str:
        return f"{self.angle:g} degree V" if self.angle else f"{self.tip:g} mm flat end mill"


FLAT = Bit()


@dataclass(frozen=True)
class Shape:
    """Sizes in mm. The back is what is left of the length."""

    width: float = 76.2
    face: float = 50.8
    length: float = 107.95
    emblem: float = 17.0


# --- Lettering -----------------------------------------------------------------------------------
# Single-stroke capitals, drawn for this tool. A capital is 1 high. An item is a point, or an arc given
# as (center x, center y, radius x, radius y, first angle, last angle).

_O = [(0.31, 0.69, 0.31, 0.31, 90, 180), (0.31, 0.31, 0.31, 0.31, 180, 360), (0.31, 0.69, 0.31, 0.31, 0, 90)]
_P = [(0, 0), (0, 1), (0.32, 1), (0.32, 0.73, 0.25, 0.27, 90, -90), (0, 0.46)]
GLYPHS: dict[str, tuple[float, list[list[tuple[float, ...]]]]] = {
    "A": (0.66, [[(0, 0), (0.33, 1), (0.66, 0)], [(0.11, 0.33), (0.55, 0.33)]]),
    "B": (0.58, [[(0, 0), (0, 1), (0.32, 1), (0.32, 0.76, 0.22, 0.24, 90, -90), (0, 0.52)],
                 [(0.32, 0.52), (0.32, 0.26, 0.26, 0.26, 90, -90), (0, 0)]]),
    "C": (0.6, [[(0.31, 0.69, 0.31, 0.31, 15, 180), (0.31, 0.31, 0.31, 0.31, 180, 345)]]),
    "D": (0.6, [[(0, 0), (0, 1), (0.28, 1), (0.28, 0.68, 0.32, 0.32, 90, 0), (0.28, 0.32, 0.32, 0.32, 0, -90), (0, 0)]]),
    "E": (0.5, [[(0.5, 1), (0, 1), (0, 0), (0.5, 0)], [(0, 0.52), (0.42, 0.52)]]),
    "F": (0.5, [[(0.5, 1), (0, 1), (0, 0)], [(0, 0.52), (0.42, 0.52)]]),
    "G": (0.62, [[(0.31, 0.69, 0.31, 0.31, 15, 180), (0.31, 0.31, 0.31, 0.31, 180, 360), (0.62, 0.46), (0.36, 0.46)]]),
    "H": (0.58, [[(0, 1), (0, 0)], [(0, 0.52), (0.58, 0.52)], [(0.58, 1), (0.58, 0)]]),
    "I": (0.0, [[(0, 1), (0, 0)]]),
    "J": (0.42, [[(0.42, 1), (0.21, 0.22, 0.21, 0.22, 0, -170)]]),
    "K": (0.56, [[(0, 1), (0, 0)], [(0.54, 1), (0, 0.36)], [(0.19, 0.585), (0.56, 0)]]),
    "L": (0.46, [[(0, 1), (0, 0), (0.46, 0)]]),
    "M": (0.72, [[(0, 0), (0, 1), (0.36, 0.1), (0.72, 1), (0.72, 0)]]),
    "N": (0.6, [[(0, 0), (0, 1), (0.6, 0), (0.6, 1)]]),
    "O": (0.62, [_O]),
    "P": (0.57, [_P]),
    "Q": (0.64, [_O, [(0.4, 0.22), (0.64, -0.04)]]),
    "R": (0.58, [_P, [(0.3, 0.46), (0.58, 0)]]),
    "S": (0.56, [[(0.28, 0.75, 0.26, 0.25, 20, 270), (0.28, 0.25, 0.28, 0.25, 90, -160)]]),
    "T": (0.56, [[(0, 1), (0.56, 1)], [(0.28, 1), (0.28, 0)]]),
    "U": (0.58, [[(0, 1), (0.29, 0.29, 0.29, 0.29, 180, 360), (0.58, 1)]]),
    "V": (0.62, [[(0, 1), (0.31, 0), (0.62, 1)]]),
    "W": (0.88, [[(0, 1), (0.22, 0), (0.44, 1), (0.66, 0), (0.88, 1)]]),
    "X": (0.58, [[(0, 1), (0.58, 0)], [(0.58, 1), (0, 0)]]),
    "Y": (0.6, [[(0, 1), (0.3, 0.48), (0.6, 1)], [(0.3, 0.48), (0.3, 0)]]),
    "Z": (0.54, [[(0, 1), (0.54, 1), (0, 0), (0.54, 0)]]),
    "0": (0.52, [[(0.26, 0.74, 0.26, 0.26, 90, 180), (0.26, 0.26, 0.26, 0.26, 180, 360), (0.26, 0.74, 0.26, 0.26, 0, 90)]]),
    "1": (0.2, [[(0, 0.8), (0.2, 1), (0.2, 0)]]),
    "2": (0.52, [[(0.26, 0.74, 0.26, 0.26, 165, -35), (0, 0), (0.52, 0)]]),
    "3": (0.52, [[(0.25, 0.76, 0.24, 0.24, 150, -90), (0.25, 0.26, 0.27, 0.26, 90, -150)]]),
    "4": (0.54, [[(0.4, 0), (0.4, 1), (0, 0.3), (0.54, 0.3)]]),
    "5": (0.52, [[(0.47, 1), (0.07, 1), (0.04, 0.53), (0.25, 0.32, 0.27, 0.32, 125, -150)]]),
    "6": (0.52, [[(0.38, 1), (0.26, 0.3, 0.26, 0.3, 165, 525)]]),
    "7": (0.52, [[(0, 1), (0.52, 1), (0.16, 0)]]),
    "8": (0.52, [[(0.26, 0.76, 0.22, 0.24, -90, 270), (0.26, 0.26, 0.26, 0.26, 90, -270)]]),
    "9": (0.52, [[(0.14, 0), (0.26, 0.7, 0.26, 0.3, -15, 345)]]),
    ".": (0.0, [[(0, 0)]]),
    ",": (0.06, [[(0.06, 0.03), (0, -0.16)]]),
    ":": (0.0, [[(0, 0.1)], [(0, 0.62)]]),
    "-": (0.3, [[(0, 0.46), (0.3, 0.46)]]),
    "'": (0.0, [[(0, 1), (0, 0.8)]]),
    "/": (0.42, [[(0, 0), (0.42, 1)]]),
    "+": (0.44, [[(0, 0.46), (0.44, 0.46)], [(0.22, 0.24), (0.22, 0.68)]]),
    "!": (0.0, [[(0, 1), (0, 0.32)], [(0, 0)]]),
    "(": (0.18, [[(0.6, 0.5, 0.6, 0.62, 130, 230)]]),
    ")": (0.18, [[(-0.42, 0.5, 0.6, 0.62, 50, -50)]]),
    "#": (0.62, [[(0.14, 0), (0.24, 1)], [(0.38, 0), (0.48, 1)], [(0.02, 0.68), (0.62, 0.68)], [(0, 0.32), (0.6, 0.32)]]),
    "&": (0.62, [[(0.62, 0), (0.12, 0.66), (0.28, 0.8, 0.2, 0.2, 215, -35), (0.1, 0.44),
                  (0.25, 0.25, 0.25, 0.25, 130, 320), (0.6, 0.44)]]),
}  # fmt: skip
# Drawn around the middle of the letter, above it. The cedilla hangs below.
ACCENTS: dict[str, list[list[Point]]] = {
    "\u0300": [[(-0.1, 1.38), (0.06, 1.22)]],
    "\u0301": [[(0.1, 1.38), (-0.06, 1.22)]],
    "\u0302": [[(-0.13, 1.22), (0, 1.38), (0.13, 1.22)]],
    "\u0303": [[(-0.18, 1.24), (-0.08, 1.33), (0.08, 1.25), (0.18, 1.34)]],
    "\u0308": [[(-0.14, 1.28)], [(0.14, 1.28)]],
    "\u0327": [[(0, 0), (0.03, -0.16), (-0.08, -0.2)]],
}
SPACE = 0.3
TRACKING = 0.15


def _trace(items: list[tuple[float, ...]]) -> Path_:
    points: Path_ = []
    for item in items:
        if len(item) == 2:
            new = [(float(item[0]), float(item[1]))]
        else:
            cx, cy, rx, ry, first, last = item
            count = max(2, math.ceil(abs(last - first) / 12))
            angles = [math.radians(first + (last - first) * i / count) for i in range(count + 1)]
            new = [(cx + rx * math.cos(a), cy + ry * math.sin(a)) for a in angles]
        for point in new:
            if not points or math.dist(point, points[-1]) > 1e-6:
                points.append(point)
    return points


def letter(text: str, height: float, stroke: float, widest: float) -> tuple[float, list[Path_]]:
    """The strokes of one line, from (0, 0) at the bottom left. Returns its finished width as well.

    Height and width include the thickness of the stroke. A line that is too long gets narrower letters, down to 85%.
    """
    tall = height - stroke
    pieces: list[tuple[float, list[Path_]]] = []
    letters = unicodedata.normalize("NFD", " ".join(text.upper().split()))
    for char in letters:
        if char in ACCENTS and pieces and pieces[-1][1]:
            width, paths = pieces[-1]
            paths.extend([[(x + width / 2, y) for x, y in path] for path in ACCENTS[char]])
        elif char == " ":
            pieces.append((SPACE, []))
        elif char in GLYPHS:
            width, items = GLYPHS[char]
            pieces.append((width, [_trace(path) for path in items]))
        else:
            raise BadgeError(f"There is no letter for {unicodedata.normalize('NFC', char)!r} in {text!r}.")
    if not any(paths for _, paths in pieces):
        raise BadgeError("There is an empty line of text.")
    gaps = (len(pieces) - 1) * (stroke + TRACKING * tall) + stroke
    drawn = sum(width for width, _ in pieces) * tall
    squeeze = min(1.0, (widest - gaps) / drawn) if drawn else 1.0
    if squeeze < 0.85 or gaps + drawn * squeeze > widest + 1e-6:
        raise TooLong(f"{text!r} is too long for a line. Shorten it or split it over two lines.")
    strokes, x = [], stroke / 2
    for width, paths in pieces:
        strokes += [[(x + px * tall * squeeze, stroke / 2 + py * tall) for px, py in path] for path in paths]
        x += width * tall * squeeze + stroke + TRACKING * tall
    return gaps + drawn * squeeze, strokes


def bold(path: Path_) -> Path_:
    """Follow a stroke four times, a little to each side, without lifting the bit."""
    out: Path_ = []
    for index, (dx, dy) in enumerate(((BOLD, 0), (0, BOLD), (-BOLD, 0), (0, -BOLD))):
        moved = [(x + dx, y + dy) for x, y in path]
        out += moved if index % 2 == 0 else moved[::-1]
    return out


def fit(texts: list[str], height: float, stroke: float, widest: float) -> float:
    """The largest height, up to the given one, at which every line fits."""
    while True:
        try:
            for text in texts:
                letter(text, height, stroke, widest)
            return height
        except TooLong:
            if height - 0.1 < SMALLEST:
                raise
            height = round(height - 0.1, 1)


def lay_out(
    above: list[str], beside: list[str], name: str, below: list[str], shape: Shape,
    *, thick: float = BIT, top: float = FOLD_ROOM, bottom: float = BOTTOM_ROOM,
) -> tuple[list[Path_], Point]:  # fmt: skip
    """All strokes on an upright badge, from the bottom left corner of its face, and the middle of the emblem.

    `thick` is the width of a stroke. `top` and `bottom` are kept free of text.
    """
    widest = shape.width - 2 * MARGIN
    strong = thick + 2 * BOLD
    small, large, lower = fit(above, SMALL, thick, widest), fit([name], LARGE, strong, widest), fit(below, LOWER, thick, widest)
    strokes: list[Path_] = []

    def line(text: str, height: float, bottom: float, middle: float = shape.width / 2, room: float = widest) -> None:
        heavy = text is name
        width, paths = letter(text, height, strong if heavy else thick, room)
        placed = [[(middle - width / 2 + x, bottom + y) for x, y in path] for path in paths]
        strokes.extend(bold(path) for path in placed) if heavy else strokes.extend(placed)

    top = shape.face - top
    for index, text in enumerate(above):
        top -= small + (LINE_GAP if index else 0)
        line(text, small, top)
    for text in reversed(below):
        line(text, lower, bottom)
        bottom += lower + LINE_GAP + 0.6
    line(name, large, bottom)
    bottom += large
    needed = shape.emblem + 2 if shape.emblem else small + 2 * LINE_GAP if beside else LINE_GAP
    if top - bottom < needed:
        raise BadgeError(f"Only {top - bottom:.1f} mm is left above the name, and {needed:g} is needed. Use fewer lines or a smaller emblem.")
    center = (shape.width / 2, (top + bottom) / 2)
    if beside:
        side = center[0] - shape.emblem / 2 - 2 - MARGIN
        height = fit(beside, small, thick, side)
        for text, middle in zip(beside, (MARGIN + side / 2, shape.width - MARGIN - side / 2), strict=True):
            line(text, height, center[1] - height / 2, middle, side)
    return strokes, center


# --- Jobs ----------------------------------------------------------------------------------------


def to_bed(point: Point, shape: Shape) -> Point:
    """From an upright badge to the bed: turned a quarter to the left, in the middle of the travel."""
    u, v = point
    return BED["X"] + shape.length / 2 - v, BED["Y"] - shape.width / 2 + u


def from_bed(point: Point, shape: Shape) -> Point:
    x, y = point
    return y - BED["Y"] + shape.width / 2, BED["X"] + shape.length / 2 - x


def _begin(title: str, bit: str) -> list[str]:
    return [f"({title})", f"(Bit: {bit}. Z0 is the top of the plastic.)", "G21 G90 G17", "G0 Z5", f"M3 S{RPM}"]


def _cut(path: Path_, depth: float) -> list[str]:
    """Follow a stroke, and back again a little deeper if one pass would be too much for the small bit."""
    passes = math.ceil(depth / DEEPEST_PASS - 1e-9)
    lines = [f"G0 X{path[0][0]:.2f} Y{path[0][1]:.2f}", f"G0 Z{CLEARANCE:g}"]
    for index in range(1, passes + 1):
        lines.append(f"G1 Z{-depth * index / passes:g} F{PLUNGE}")
        lines += [f"G1 X{x:.2f} Y{y:.2f}" + (f" F{FEED}" if n == 0 else "") for n, (x, y) in enumerate(path[1:])]
        path = path[::-1]
    return [*lines, f"G0 Z{CLEARANCE:g}"]


def _end() -> list[str]:
    return ["G0 Z5", "M5", "M30", ""]


def lettering_job(strokes: list[Path_], shape: Shape, depth: float) -> str:
    lines = _begin(f"Badge lettering, {depth:g} mm deep", str(FLAT))
    for path in strokes:
        lines += _cut([to_bed(point, shape) for point in path], depth)
    return "\n".join(lines + _end())


def outline(shape: Shape, out: float = 0.0) -> Path_:
    """The flat badge, clockwise. The back's corners are rounder, so that they slide into a pocket."""
    w, h = shape.width, shape.length
    corners = ((w - 1, 1, 1, 0, -90), (1, 1, 1, -90, -180), (4, h - 4, 4, 180, 90), (w - 4, h - 4, 4, 90, 0))
    path = [p for cx, cy, r, a, b in corners for p in _trace([(cx, cy, r + out, r + out, a, b)])]
    # Start in the middle of a side: a mark there is easy to sand.
    return [(w + out, h / 2), *path, (w + out, h / 2)]


def cutout_job(shape: Shape, thickness: float, step: float = 0.35) -> str:
    """Goes 0.05 mm below the plastic, into the board under it."""
    depth = thickness + 0.05
    passes = math.ceil(depth / step)
    path = [to_bed(point, shape) for point in outline(shape, OUTLINE_BIT / 2)]
    lines = _begin(f"Badge outline, {depth:g} mm deep in {passes} passes", "1/16 inch flat end mill") + [f"G0 X{path[0][0]:.2f} Y{path[0][1]:.2f}", "G0 Z1"]
    for index in range(1, passes + 1):
        lines.append(f"G1 Z{-depth * index / passes:.3f} F{PLUNGE}")
        lines += [f"G1 X{x:.2f} Y{y:.2f}" + (f" F{OUTLINE_FEED}" if n == 0 else "") for n, (x, y) in enumerate(path[1:])]
    return "\n".join(lines + _end())


TEST_DEPTHS = (0.10, 0.15, 0.20, 0.25, 0.30, 0.40)


def depth_test_job() -> str:
    """Six numbered rows in the middle of the bed, 1 at the top. The numbers are cut at the last depth."""
    lines = _begin("Depth test: " + ", ".join(f"{n} is {d:.2f}" for n, d in enumerate(TEST_DEPTHS, 1)), str(FLAT))
    left, top, tall = BED["X"] - 25, BED["Y"] + 20, 3.4
    for index, depth in enumerate(TEST_DEPTHS):
        bottom = top - 7 * index - tall
        for text, x, at in ((str(index + 1), 0.0, TEST_DEPTHS[-1]), ("BADGE", 8.0, depth)):
            for path in letter(text, tall, BIT, 50)[1]:
                lines += _cut([(left + x + px, bottom + py) for px, py in path], at)
        lines += _cut([(left + 32, bottom + tall / 2), (left + 50, bottom + tall / 2)], depth)
    return "\n".join(lines + _end())


def on_piece(point: Point, shape: Shape) -> Point:
    """From a flat piece, which lies upright in the middle of the travel, to the bed."""
    return BED["X"] - shape.width / 2 + point[0], BED["Y"] - shape.face / 2 + point[1]


TRIAL_MARGIN = 4.0
TRIAL_STRIP = 6.0  # height of the depth test along the front edge


def trial_test_job(shape: Shape, bit: Bit) -> str:
    """A number and a line at each depth, side by side, 1 on the left. The numbers are cut at their own depth."""
    lines = _begin("Depth test: " + ", ".join(f"{n} is {d:.2f}" for n, d in enumerate(TEST_DEPTHS, 1)), str(bit))
    cell = (shape.width - 2 * TRIAL_MARGIN) / len(TEST_DEPTHS)
    tall = 3.6
    for index, depth in enumerate(TEST_DEPTHS):
        left = TRIAL_MARGIN + cell * index
        _, paths = letter(f"{index + 1}E", tall, bit.width(depth), cell)
        paths = [[(x, y + TRIAL_STRIP - tall) for x, y in path] for path in paths]
        paths.append([(bit.width(depth) / 2, 0.5), (cell - 3, 0.5)])
        for path in paths:
            lines += _cut([on_piece((left + x, TRIAL_MARGIN + y), shape) for x, y in path], depth)
    return "\n".join(lines + _end())


def trial_job(strokes: list[Path_], shape: Shape, bit: Bit, depth: float) -> str:
    lines = _begin(f"Trial lettering, {depth:g} mm deep", str(bit))
    for path in strokes:
        lines += _cut([on_piece(point, shape) for point in path], depth)
    return "\n".join(lines + _end())


def check(text: str) -> tuple[Program, float]:
    """Read a job as the server does. Returns it with the minutes it takes."""
    program = read_program(text)
    if program.not_for_cutting:
        raise BadgeError("; ".join(program.not_for_cutting))
    envelope = Envelope({"X": 0.0, "Y": 0.0, "Z": -MANUAL_TRAVEL["Z"]}, {"X": MANUAL_TRAVEL["X"], "Y": MANUAL_TRAVEL["Y"], "Z": 0.0})
    # The Z zero is a typical one. The server uses the real one and checks again.
    lines = place(program, {"X": 0, "Y": 0, "Z": -30}, {"X": 0, "Y": 0, "Z": 0}, envelope, air=False)
    minutes = run_time(lines, {"X": 0, "Y": 0, "Z": 0}) / 60
    if minutes > MAX_MINUTES:
        raise BadgeError(f"This would take {minutes:.0f} minutes. The limit is {MAX_MINUTES}.")
    return program, minutes


# --- Preview -------------------------------------------------------------------------------------


def cuts(program: Program) -> list[Path_]:
    """The paths on which the bit is in the material."""
    paths: list[Path_] = []
    down = False
    for move in program.moves:
        if move.z >= 0:
            down = False
        elif down:
            paths[-1].append((move.x, move.y))
        else:
            paths.append([(move.x, move.y)])
            down = True
    return paths


def depths(program: Program) -> list[float]:
    """The depth of each of those paths."""
    found: list[float] = []
    down = False
    for move in program.moves:
        if move.z >= 0:
            down = False
        elif down:
            found[-1] = max(found[-1], -move.z)
        else:
            found.append(-move.z)
            down = True
    return found


def _d(path: Path_, close: bool = False) -> str:
    if len(path) == 1:
        path = path * 2
    return "M" + "L".join(f"{x:.2f} {y:.2f}" for x, y in path) + ("Z" if close else "")


def _strokes(paths: list[Path_], color: str, width: float = BIT) -> str:
    return (f'<path d="{"".join(_d(path) for path in paths)}" fill="none" stroke="{color}" stroke-width="{width:.3f}" '
            'stroke-linecap="round" stroke-linejoin="round"/>')  # fmt: skip


def _text(x: float, y: float, text: str, size: float = 3.6, anchor: str = "middle", color: str = "#333") -> str:
    return f'<text x="{x:g}" y="{y:g}" font-size="{size:g}" text-anchor="{anchor}" fill="{color}">{escape(text)}</text>'


def _svg(width: float, height: float, body: list[str]) -> str:
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:g} {height:g}" width="{width * 6:g}" height="{height * 6:g}" '
        'font-family="Helvetica, Arial, sans-serif">',
        f'<rect width="{width:g}" height="{height:g}" fill="#f4f4f2"/>', *body, "</svg>", "",
    ])  # fmt: skip


def badge_preview(program: Program, shape: Shape, emblem_at: Point, color: str, letters: str) -> str:
    """Left: folded, from the front. Right: flat on the bed, seen from above with the front of the machine at the bottom."""
    face, w, back = shape.face, shape.width, shape.length - shape.face
    lip = max(0.0, back - face)
    upright = [[from_bed(point, shape) for point in path] for path in cuts(program)]
    left, top = 8.0, 25.0
    body = [
        _text(left + w / 2, 13, "Folded, from the front", 4.6),
        f'<g transform="translate({left} {top})">',
        f'<path d="M0 {face - 2}V{face + lip - 4}a4 4 0 0 0 4 4H{w - 4}a4 4 0 0 0 4 -4V{face - 2}Z" fill="{letters}" stroke="#bbb" stroke-width=".2"/>',
        f'<rect width="{w}" height="{face}" rx=".8" fill="{color}"/>',
        f'<rect width="{w}" height="3" rx=".8" fill="#fff" opacity=".12"/>',
        f'<g transform="translate(0 {face}) scale(1 -1)">{_strokes(upright, letters)}</g>',
    ]
    if shape.emblem:
        x, y, r = emblem_at[0], face - emblem_at[1], shape.emblem / 2
        body += [f'<circle cx="{x}" cy="{y}" r="{r}" fill="none" stroke="{letters}" stroke-width=".3" stroke-dasharray="1.2 1"/>',
                 _text(x, y, "emblem", 2.6, color=letters), _text(x, y + 3.2, f"{shape.emblem:g} mm", 2.6, color=letters)]  # fmt: skip
    body.append("</g>")
    body.append(_text(left + w / 2, top + face + lip + 7, f'{w / 25.4:.2f}" wide, {face / 25.4:.2f}" front, {back / 25.4:.2f}" back'))
    body.append(_text(left + w / 2, top + face + lip + 12, "The emblem is not engraved", 3))
    bx, by = MANUAL_TRAVEL["X"], MANUAL_TRAVEL["Y"]
    fold = BED["X"] + shape.length / 2 - face
    y0, y1 = BED["Y"] - w / 2, BED["Y"] + w / 2
    body += [
        _text(94 + bx / 2, 13, "Flat, on the Cubiko's bed", 4.6),
        f'<g transform="translate(94 {18 + by}) scale(1 -1)">',
        f'<rect width="{bx}" height="{by}" fill="#fff" stroke="#999" stroke-width=".3"/>',
        f'<path d="{_d([to_bed(point, shape) for point in outline(shape)], True)}" fill="{color}"/>',
        _strokes(cuts(program), letters),
        f'<path d="M{fold} {y0}V{y1}" stroke="{letters}" stroke-width=".4" stroke-dasharray="2 1.5"/>',
        "</g>",
        _text(94 + fold - 3, 18 + by - BED["Y"], "fold here, by hand", 3.2, "end", letters),
        _text(94, 18 + by + 5, "front left corner (0, 0)", 3, "start"),
        _text(94 + bx, 18 + by + 5, f"{bx:g} x {by:g} mm of travel", 3, "end"),
    ]
    return _svg(94 + bx + 8, by + 30, body)


def test_preview(program: Program, color: str, letters: str) -> str:
    left, top, w, h = BED["X"] - 30, BED["Y"] + 26, 60.0, 52.0
    body = [f'<g transform="translate({6 - left} {12 + top}) scale(1 -1)">',
            f'<rect x="{left}" y="{top - h}" width="{w}" height="{h}" fill="{color}"/>', _strokes(cuts(program), letters), "</g>",
            _text(36, 8, "Depth test on scrap, at least 60 x 52 mm", 3.6)]  # fmt: skip
    for index, depth in enumerate(TEST_DEPTHS):
        body.append(_text(69, 12 + 6 + 7 * index + 2.9, f"{depth:.2f} mm", 3.6, "start"))
    return _svg(88, 70, body)


def trial_preview(tested: Program, lettered: Program, shape: Shape, bit: Bit, color: str, letters: str) -> str:
    """The piece as it lies on the bed, front edge at the bottom. Strokes are as wide as at the surface."""
    left, front = on_piece((0, 0), shape)
    w, h = shape.width, shape.face
    x0, y0 = 10 - left, 16 + front + h
    body = [_text(10 + w / 2, 10, f"Trial on a flat piece, {w:g} x {h:g} mm", 4),
            f'<g transform="translate({x0:g} {y0:g}) scale(1 -1)">',
            f'<rect x="{left:g}" y="{front:g}" width="{w:g}" height="{h:g}" rx="1" fill="{color}"/>']  # fmt: skip
    for program in (tested, lettered):
        body += [_strokes([path], letters, bit.width(depth)) for path, depth in zip(cuts(program), depths(program), strict=True)]
    body.append("</g>")
    cell = (w - 2 * TRIAL_MARGIN) / len(TEST_DEPTHS)
    body += [_text(10 + TRIAL_MARGIN + cell * n + 3.5, 16 + h + 5, f"{d:.2f}", 3) for n, d in enumerate(TEST_DEPTHS)]
    body.append(_text(10 + w / 2, 16 + h + 10, f"depth in mm, lettering shown at {max(depths(lettered)):.2f}", 3))
    return _svg(w + 20, h + 30, body)


def _report(path: Path, text: str) -> Program:
    program, minutes = check(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    ends = ", ".join(f"{axis} {low:g} to {high:g}" for axis, (low, high) in program.extent().items())
    print(f"{path}: {ends}, about {minutes:.0f} min, {len(text) / 1000:.1f} kB")
    return program


def _trial(options: argparse.Namespace) -> str:
    if not 10 <= options.angle <= 120 or not 0 <= options.tip <= 1:
        raise BadgeError("The angle goes from 10 to 120 degrees, and the tip up to 1 mm.")
    out: Path = options.out
    bit = Bit(options.tip, options.angle)
    shape = Shape(options.width, options.height, options.height, 0)
    tested = _report(out.with_name(out.name + "-test.nc"), trial_test_job(shape, bit))
    made: dict[float, Program] = {}
    for number, depth in enumerate(TEST_DEPTHS, 1):
        try:
            strokes, _ = lay_out(options.above, options.beside, options.name, options.below, shape, thick=bit.width(depth),
                                 top=TRIAL_MARGIN, bottom=TRIAL_MARGIN + TRIAL_STRIP + 2.5)  # fmt: skip
        except BadgeError as error:
            print(f"No lettering for depth {number}, {depth:.2f} mm: {error}")
            continue
        made[depth] = _report(out.with_name(f"{out.name}-{number}.nc"), trial_job(strokes, shape, bit, depth))
    if not made:
        raise BadgeError("The text doesn't fit on this piece at any depth.")
    shown = min(made, key=lambda depth: abs(depth - 0.2))
    return trial_preview(tested, made[shown], shape, bit, options.color, options.letters)


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Makes jobs for folded pocket badges in two-color engraving plastic.")
    commands = parser.add_subparsers(dest="command", required=True)
    size = Shape()
    badge = commands.add_parser("badge", help="lettering, outline and preview of one badge")
    trial = commands.add_parser("trial", help="depth test and lettering for a V bit on a flat piece of scrap")
    for command in (badge, trial):
        command.add_argument("--above", action="append", default=[], help="a line above the emblem, can be repeated")
        command.add_argument("--beside", nargs=2, default=[], metavar=("LEFT", "RIGHT"), help="short texts left and right of the emblem")
        command.add_argument("--name", required=True)
        command.add_argument("--below", action="append", default=[], help="a line below the name, can be repeated")
    trial.add_argument("--width", type=float, default=76.0, help="of the piece in mm (default: %(default)s)")
    trial.add_argument("--height", type=float, default=45.0, help="of its flat part in mm (default: %(default)s)")
    trial.add_argument("--angle", type=float, default=90.0, help="of the V bit in degrees (default: %(default)s)")
    trial.add_argument("--tip", type=float, default=0.1, help="width of its tip in mm (default: %(default)s)")
    badge.add_argument("--width", type=float, default=size.width, help="mm (default: %(default)s)")
    badge.add_argument("--face", type=float, default=size.face, help="height of the front in mm (default: %(default)s)")
    badge.add_argument("--length", type=float, default=size.length, help="before folding, in mm (default: %(default)s)")
    badge.add_argument("--emblem", type=float, default=size.emblem, help="diameter in mm, 0 for none (default: %(default)s)")
    badge.add_argument("--depth", type=float, default=0.2, help="of the lettering in mm (default: %(default)s)")
    badge.add_argument("--thickness", type=float, default=1.6, help="of the plastic in mm, as measured (default: %(default)s)")
    test = commands.add_parser("depth-test", help="six shallow depths on a piece of scrap")
    for command in (badge, test, trial):
        command.add_argument("--out", type=Path, required=True, help="path and name of the files, without an extension")
        command.add_argument("--color", default="#c8191e", help="of the plastic in the preview")
        command.add_argument("--letters", default="#f7f3e8", help="color of the letters in the preview")
    options = parser.parse_args(arguments)
    out: Path = options.out
    try:
        if options.command == "depth-test":
            program = _report(out.with_name(out.name + ".nc"), depth_test_job())
            preview = test_preview(program, options.color, options.letters)
        elif options.command == "trial":
            preview = _trial(options)
        else:
            if not 0 < options.depth <= 0.5 or not 0.5 <= options.thickness <= 2:
                raise BadgeError("The depth goes up to 0.5 mm, and the thickness from 0.5 to 2 mm.")
            shape = Shape(options.width, options.face, options.length, options.emblem)
            strokes, middle = lay_out(options.above, options.beside, options.name, options.below, shape)
            program = _report(out.with_name(out.name + ".nc"), lettering_job(strokes, shape, options.depth))
            _report(out.with_name(out.name + "-cutout.nc"), cutout_job(shape, options.thickness))
            preview = badge_preview(program, shape, middle, options.color, options.letters)
    except ValueError as error:
        sys.exit(f"Not made: {error}")
    out.with_name(out.name + ".svg").write_text(preview, encoding="utf-8")


if __name__ == "__main__":
    main()
