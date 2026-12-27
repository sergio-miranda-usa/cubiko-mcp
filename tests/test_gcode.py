import math
from pathlib import Path

import pytest

from cubiko_mcp.gcode import TOP, Dwell, GcodeError, Line, PathFollower, Spindle, place, read_program, run_time
from cubiko_mcp.limits import Envelope

ENVELOPE = Envelope(low={"X": 0.0, "Y": 0.0, "Z": -38.0}, high={"X": 145.0, "Y": 110.0, "Z": 0.0})
START = {"X": 0.0, "Y": 0.0, "Z": 0.0}
ZERO = {"X": 5.0, "Y": 5.0, "Z": -30.0}


def points(text):
    return [(round(m.x, 3), round(m.y, 3), m.z) for m in read_program(text).moves]


def test_usual_program():
    program = read_program(
        "%\n(made by CAM)\nN10 G21 G90 G17\nT1 M6\nG0 Z5 ; lift\nM3 S9000\nG4 P2\ng0x10y10\nG1Z-.5F100\nX20\nM9\nG0 Z5\nM5\nM30\nG0 X99"
    )
    assert [(m.x, m.y, m.z, m.feed) for m in program.moves] == [
        (10, 10, TOP, None), (10, 10, 5, None), (10, 10, -0.5, 100), (20, 10, -0.5, 100), (20, 10, 5, None)
    ]  # fmt: skip
    assert [s for s in program.steps if isinstance(s, Spindle | Dwell)] == [
        Spindle(9000, 6), Dwell(2, 7), Spindle(0, 13)
    ]  # fmt: skip
    assert not program.not_for_cutting and len(program.ignored) == 2


def test_inches_and_relative_moves():
    assert points("G20 G0 X1 Y1\nG91 G1 X1 F10")[-1] == (50.8, 25.4, TOP)
    assert points("G0 X10 Y10\nG0 Z5\nG91\nG1 X-2 Z-1 F50\nG90 X1")[-2:] == [(8, 10, 4), (1, 10, 4)]


@pytest.mark.parametrize(
    ("arc", "middle", "length"),
    [
        ("G2 X20 Y10 I5 J0", (15, 15), 5 * math.pi),
        ("G3 X20 Y10 I5 J0", (15, 5), 5 * math.pi),
        ("G2 X10 Y10 I5 J0", (20, 10), 10 * math.pi),
        ("G2 X15 Y15 R5", (11.464, 13.536), 2.5 * math.pi),
        ("G3 X15 Y15 R5", (13.536, 11.464), 2.5 * math.pi),
        ("G2 X15 Y15 R-5", (6.464, 18.536), 7.5 * math.pi),
        ("G3 X15 Y15 R-5", (18.536, 6.464), 7.5 * math.pi),
    ],
)
def test_arcs(arc, middle, length):
    path = points(f"G0 X10 Y10\nG0 Z5\nG1 Z1 F100\n{arc}")[2:]
    travelled = sum(math.dist(a[:2], b[:2]) for a, b in zip(path, path[1:], strict=False))
    assert travelled == pytest.approx(length, rel=0.01)
    assert min(math.dist(p[:2], middle) for p in path) < 0.6
    assert path[-1][:2] == ((20, 10) if "X20" in arc else (10, 10) if "X10" in arc else (15, 15))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("G0 X1", "both X and Y"),
        ("G1 X1 Y1", "no feed"),
        ("X1 Y1", "how to move"),
        ("G1 Z-1 F10\nX1 Y1", "before it says"),
        ("G0 X1 Y1\nG92 X0", "changes the zero"),
        ("G10 L2 P1 Z0", "stored zero"),
        ("G28", "stored place"),
        ("G55", "G55 is not supported"),
        ("G18", "XY plane"),
        ("G43 H1", "H is not supported|tool length"),
        ("G38.2 Z-5 F10", "G38.2 is not supported"),
        ("G0 X1 Y1\nM0", "pauses"),
        ("M4 S100", "M4"),
        ("G0 X1 Y1\nT2 M6", "tool changes"),
        ("T1\nG0 X1 Y1\nT2", "more than one tool"),
        ("M3", "without a speed"),
        ("G0 X1 X2 Y1", "twice"),
        ("G0 G1 X1 Y1 F10", "contradict"),
        ("G20 G21", "contradict"),
        ("$H", "can't be read"),
        ("G0 X1 Y1 !", "can't be read"),
        ("G0 X1..2 Y1", "can't be read"),
        ("G0 X1 Y1 A5", "A is not supported"),
        ("G4 P60", "G4 needs"),
        ("G0 X1 Y1\nG53 X5", "G53 is only"),
        ("G0 X1 Y1 Z1\nG2 X5 Y5 I1 F10", "not on its circle"),
        ("G0 X1 Y1 Z1\nG2 X50 Y5 R1 F10", "too small"),
        ("G21\nM30", "no movement"),
        ("G0 X1 Y1\n" + "(x)" * 3_400_000, "larger than"),
    ],
)
def test_anything_unusual_is_refused(text, message):
    with pytest.raises(GcodeError, match=message):
        read_program(text)


def test_unsafe_cuts_are_noticed():
    dive = read_program("M3 S5000\nG0 X1 Y1\nG0 Z-1")
    assert "rapid move" in dive.not_for_cutting[0]
    assert "spindle off" in read_program("G0 X1 Y1 Z5\nG1 Z-1 F50").not_for_cutting[0]
    assert "rapid move" in read_program("M3 S5000\nG0 X1 Y1 Z5\nG1 Z-1 F50\nG0 X5").not_for_cutting[0]
    assert not read_program("M3 S5000\nG0 X1 Y1 Z5\nG1 Z-1 F50\nG0 Z5").not_for_cutting


JOB = read_program("G0 Z5\nM3 S5000\nG0 X10 Y10\nG1 Z-1 F2000\nG1 X20 F5000\nG0 Z5")


@pytest.mark.parametrize(("name", "depth"), [("first-cut", 0.3), ("manger", 0.5), ("ornament", 0.5)])
def test_the_example_jobs_can_be_cut(name, depth):
    program = read_program((Path(__file__).parent.parent / f"examples/{name}.nc").read_text())
    assert not program.not_for_cutting and program.extent()["Z"][0] == -depth
    assert place(program, {"X": 0.0, "Y": 0.0, "Z": -25.0}, START, ENVELOPE, air=False)


def test_every_line_is_complete_and_in_machine_coordinates():
    lines = place(JOB, ZERO, START, ENVELOPE, air=False)
    assert [line.text for line in lines] == [
        "M3S5000",
        "G4P3.000",
        "G90G21G94G53G1X15.000Y15.000Z0.000F1000",
        "G90G21G94G53G1X15.000Y15.000Z-25.000F300",
        "G90G21G94G53G1X15.000Y15.000Z-31.000F300",
        "G90G21G94G53G1X25.000Y15.000Z-31.000F1000",
        "G90G21G94G53G1X25.000Y15.000Z-25.000F300",
        "G90G21G94G53G1X25.000Y15.000Z0.000F300",
        "M5",
    ]


def test_air_run_stays_at_the_top_whatever_the_z_zero_is():
    for z in (-30.0, 0.0, 12.0):
        lines = place(JOB, {**ZERO, "Z": z}, START, ENVELOPE, air=True)
        assert min(line.target["Z"] for line in lines if line.target) == -6.0
        assert not any(line.kind == "spindle" for line in lines)
    deep = read_program("M3 S5000\nG0 X10 Y10 Z5\nG1 Z-30 F50\nG0 Z5")
    assert min(line.target["Z"] for line in place(deep, ZERO, START, ENVELOPE, air=True)) == -15.0


@pytest.mark.parametrize("move", ["G1 X200 F10", "G1 X-6 F10", "G1 Y120 F10", "G1 Z-9 F10", "G0 Z31", "G2 X10 Y10 I-9 F10"])
def test_jobs_outside_the_range_are_refused(move):
    program = read_program(f"G0 X10 Y10 Z5\nG1 Z1 F10\n{move}")
    with pytest.raises(GcodeError, match="Line 3.*outside the allowed range"):
        place(program, ZERO, START, ENVELOPE, air=False)


def test_following_a_path():
    lines = [line for line in place(JOB, ZERO, START, ENVELOPE, air=False) if line.target]
    follower = PathFollower(START)
    follower.add(lines[0])
    assert not follower.problem({"X": 7.0, "Y": 7.0, "Z": 0.0}, 1000)
    assert "left the approved path" in follower.problem({"X": 7.0, "Y": 7.3, "Z": 0.0}, 1000)
    assert "faster" in follower.problem({"X": 7.0, "Y": 7.0, "Z": 0.0}, 2000)
    for line in lines[1:3]:
        follower.add(line)
    assert not follower.problem({"X": 15.0, "Y": 15.0, "Z": -31.0}, 100)
    assert follower.problem({"X": 7.0, "Y": 7.0, "Z": 0.0}, 100)  # no way back


def test_run_time_counts_slowing_down():
    def seconds(text):
        lines = place(read_program(text), {**ZERO, "X": 0.0, "Y": 0.0}, START, ENVELOPE, air=False)
        return run_time(lines, START)

    # 100 mm at 600 mm/min takes 10 s, and 0.2 s more to speed up and slow down at 50 mm/s2.
    near, far = (seconds(f"G0 X0 Y0 Z1\nG1 F600 X{x}\nG1 X0") for x in (50, 100))
    assert far - near == pytest.approx(10.0, abs=0.01)
    assert run_time((Line("cut", "", 1, {**START, "X": 100.0}, 600),), START) == pytest.approx(10.2, abs=0.01)
    # The same length in a straight run of short moves takes as long. A zigzag of them takes far longer.
    straight = "\n".join(f"X{x / 5}" for x in range(1, 501))
    zigzag = "\n".join(f"X{x / 5} Y{x % 2 / 5}" for x in range(1, 501))
    one = seconds("G0 X0 Y0 Z1\nG1 F600 X100")
    assert seconds("G0 X0 Y0 Z1\nG1 F600\n" + straight) == pytest.approx(one, abs=0.5)
    assert seconds("G0 X0 Y0 Z1\nG1 F600\n" + zigzag) > one * 2


def test_a_relief_sized_job_is_read():
    rows = "\n".join(f"X{10 + i % 200 / 10:.3f} Y{10 + i // 200 / 10:.3f} Z-{i % 7 / 10:.3f}" for i in range(60_000))
    program = read_program("G0 X10 Y10 Z5\nM3 S9000\nG1 F800\n" + rows + "\nG0 Z5\nM5")
    assert len(place(program, ZERO, START, ENVELOPE, air=False)) > 59_000
