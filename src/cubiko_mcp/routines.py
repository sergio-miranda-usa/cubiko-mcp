"""Plans, the calibration routines, and the runner for both routines and jobs.

A routine is built as a `Plan`: a fixed list of steps that is shown to the user
and then run exactly as shown. Building a plan never moves the machine. `Runner`
runs a plan the user has approved, and pauses where the user has to take a reading.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .limits import SAFE_Z, XY_FEED, Z_FEED, Envelope, LimitError
from .machine import Machine, MachineError, Stopped

log = logging.getLogger(__name__)

FIRST_TOUCH_FEED = 50
SLOW_TOUCH_FEED = 20
BACK_OFF = 1.0
TEST_DISTANCE = 5.0
OVERRUN = 2.0  # how far past a point to go so it is always approached from the same side
CLEARANCE = 2.0  # above the surface when travelling between map points
MAX_MAP_POINTS = 12
MAX_SECONDS = 240  # some clients give up on a tool call that is silent for five minutes
PLAN_LIFETIME = 30 * 60
CALIPER_ERROR = 0.05
LARGEST_CORRECTION = 0.02
MOVING = ("home", "test", "move", "distance", "backlash", "probe", "map", "job")
STEPS_SETTING = {"X": "$100", "Y": "$101", "Z": "$102"}


@dataclass(frozen=True)
class Nothing:
    def __str__(self) -> str:
        return "Do nothing. No command is sent to the Cubiko"


@dataclass(frozen=True)
class Home:
    def __str__(self) -> str:
        return "Home: Z rises to its switch first, then X and Y go to theirs"


@dataclass(frozen=True)
class Move:
    target: dict[str, float]

    def __str__(self) -> str:
        feed = Z_FEED if "Z" in self.target else XY_FEED
        return f"Move to {_place(self.target)} at {feed} mm/min"


@dataclass(frozen=True)
class Read:
    """Wait for the user to type a measurement."""

    place: str

    def __str__(self) -> str:
        return f"Wait while you measure at {self.place}"


@dataclass(frozen=True)
class Touch:
    depth: float

    def __str__(self) -> str:
        return (
            f"Lower Z by up to {self.depth:g} mm at {FIRST_TOUCH_FEED} mm/min until the clip touches, "
            f"lift {BACK_OFF:g} mm, touch again at {SLOW_TOUCH_FEED} mm/min, then lift back up"
        )


@dataclass(frozen=True)
class SetZero:
    thickness: float

    def __str__(self) -> str:
        return f"Set the Z work zero (G54) {self.thickness:g} mm below the point of contact"


@dataclass(frozen=True)
class MapPoint:
    x: float
    y: float
    travel_z: float
    depth: float

    def __str__(self) -> str:
        return f"{_place({'X': self.x, 'Y': self.y})}: touch down up to {self.depth:g} mm at {SLOW_TOUCH_FEED} mm/min, lift"


@dataclass(frozen=True)
class ChangeSetting:
    setting: str
    old: str
    new: str
    meaning: str

    def __str__(self) -> str:
        return f"Change {self.setting} ({self.meaning}) from {self.old} to {self.new}"


Step = Nothing | Home | Move | Read | Touch | SetZero | MapPoint | ChangeSetting


@dataclass(frozen=True)
class Plan:
    kind: str
    title: str
    steps: tuple[Step, ...]
    warnings: tuple[str, ...] = ()
    start: dict[str, float] | None = None
    seconds: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)
    made_at: float = field(default_factory=time.monotonic, compare=False)

    def shown(self) -> dict[str, Any]:
        """What the user is asked to approve."""
        notes = []
        if self.start is not None:
            notes.append(f"The machine is at {_place(self.start)}. Z0 is the top and negative Z is lower.")
        if self.seconds:
            spindle = "" if self.kind == "job" and not self.details["air"] else " The spindle stays off."
            long = self.seconds >= 600
            time_needed = f"{self.seconds / 60:.0f} minutes" if long else f"{max(1, round(self.seconds / 5) * 5)} seconds"
            notes.append(f"About {time_needed} of movement.{spindle}")
        return {
            "title": self.title,
            "steps": [f"{number}. {step}" for number, step in enumerate(self.steps, 1)],
            "notes": [*notes, *self.warnings],
        }


def _place(position: dict[str, float]) -> str:
    return " ".join(f"{axis}{value + 0.0:.1f}" for axis, value in position.items())


class _Path:
    """Collects steps while checking every position against the allowed range."""

    def __init__(self, start: dict[str, float], envelope: Envelope) -> None:
        self.start = start
        self.steps: list[Step] = []
        self.seconds = 0.0
        self._at = dict(start)
        self._envelope = envelope

    def move(self, **target: float) -> None:
        self._go(target)
        self.steps.append(Move(target))

    def _go(self, target: dict[str, float]) -> None:
        try:
            self._envelope.check(target)
        except LimitError as error:
            raise MachineError(str(error)) from error
        for axis, value in target.items():
            self.seconds += abs(value - self._at[axis]) / (Z_FEED if axis == "Z" else XY_FEED) * 60
        self._at.update(target)

    def raise_z(self) -> None:
        if self._at["Z"] < SAFE_Z - 0.01:
            self.move(Z=SAFE_Z)

    def touch(self, depth: float) -> None:
        top = self._at["Z"]
        self._go({"Z": round(top - depth, 3)})
        self._go({"Z": top})
        self.seconds += depth / FIRST_TOUCH_FEED * 60
        self.steps.append(Touch(depth))

    def map_point(self, x: float, y: float, travel_z: float, depth: float) -> None:
        self._go({"X": x, "Y": y})
        self._go({"Z": round(travel_z - depth, 3)})
        self._go({"Z": travel_z})
        self.seconds += CLEARANCE / SLOW_TOUCH_FEED * 60
        self.steps.append(MapPoint(x, y, travel_z, depth))

    def plan(self, kind: str, title: str, *warnings: str, **details: Any) -> Plan:
        if self.seconds > MAX_SECONDS:
            raise MachineError(f"This would take about {self.seconds:.0f} seconds. The limit is {MAX_SECONDS}.")
        return Plan(kind, title, tuple(self.steps), warnings, self.start, self.seconds, details)


CLEAR = "Keep your hands out and the enclosure closed while it moves. Keep the emergency stop within reach."


class Planner:
    """Builds plans. Reads the machine but never moves it."""

    def __init__(self, machine: Machine, runner: "Runner") -> None:
        self._machine = machine
        self._runner = runner

    def ready_position(self) -> dict[str, float]:
        """Where the machine is, if it is homed and has passed its first small moves."""
        start = self._machine.position()
        if not self._machine.motion_tested:
            raise MachineError("Run test_movement first. It proves each axis with one small move.")
        return start

    def _path(self, *, tested: bool = True) -> _Path:
        start = self.ready_position() if tested else self._machine.position()
        return _Path(start, self._machine.envelope)

    def approval_test(self) -> Plan:
        return Plan(
            "approval",
            "Test that you are asked for approval",
            (Nothing(),),
            ("If you can read this in an approval prompt, prompts reach you here.",),
        )

    def home(self) -> Plan:
        if not self._runner.approval_tested:
            raise MachineError("Run plan_approval_test first, to prove that approval prompts reach the user.")
        state = self._machine.check_can_home()
        warnings = [
            "The machine moves up to its full travel to find its switches.",
            "The motors need their own power, and this server can't tell whether they have it. Check that the power "
            "adapter is plugged in, the power switch is on and the emergency stop is released.",
            "Clear the bed and remove any clamps or cables in the way.",
            "Use the emergency stop at once if an axis reaches its end and keeps pushing.",
            CLEAR,
        ]
        if state == "Alarm":
            warnings.insert(0, "The machine is in an alarm. Its controller is reset first.")
        return Plan("home", "Home the Cubiko", (Home(),), tuple(warnings))

    def test_movement(self) -> Plan:
        path = self._path(tested=False)
        if any(abs(value) > 0.05 for value in path.start.values()):
            raise MachineError("Home the machine first. This test starts from the homed corner.")
        for axis, sign in (("X", 1), ("Y", 1), ("Z", -1)):
            path.move(**{axis: sign * TEST_DISTANCE})
            path.move(**{axis: 0.0})
        return path.plan("test", "Move each axis 5 mm and back", "Watch that the right axis moves by about 5 mm.", CLEAR)

    def move_to(self, x: float, y: float) -> Plan:
        path = self._path()
        path.raise_z()
        path.move(X=round(x, 3), Y=round(y, 3))
        return path.plan("move", "Move over a point with Z at the top", CLEAR)

    def distance(self, axis: str, distance: float) -> Plan:
        sign = -1 if axis == "Z" else 1
        path = self._path()
        path.raise_z()
        near, far = sign * TEST_DISTANCE, sign * (TEST_DISTANCE + distance)
        for _ in range(3):
            path.move(**{axis: near - sign * OVERRUN})
            path.move(**{axis: near})
            path.steps.append(Read(_place({axis: near})))
            path.move(**{axis: far})
            path.steps.append(Read(_place({axis: far})))
        warnings = ["It waits for your reading at every stop and does not move until you send it.", CLEAR]
        if axis == "Z":
            warnings.insert(0, f"Remove the tool. Z goes down to {far:g}.")
        return path.plan("distance", f"Check {axis} distance: {distance:g} mm, three times", *warnings, axis=axis, distance=distance)

    def backlash(self, axis: str) -> Plan:
        sign = -1 if axis == "Z" else 1
        path = self._path()
        path.raise_z()
        point = sign * 10.0
        for _ in range(3):
            for side in (-1, 1):
                path.move(**{axis: point + side * 3.0})
                path.move(**{axis: point})
                path.steps.append(Read(_place({axis: point})))
        warnings = ["It waits for your reading at every stop and does not move until you send it.", CLEAR]
        if axis == "Z":
            warnings.insert(0, "Remove the tool. Z goes down to -13.")
        return path.plan("backlash", f"Check {axis} backlash, three times", *warnings, axis=axis)

    def probe(self, plate_thickness: float, max_depth: float) -> Plan:
        path = self._path()
        self._machine.check_can_probe()
        path.touch(max_depth)
        path.steps.append(SetZero(plate_thickness))
        return path.plan(
            "probe",
            "Touch off Z with the probe clip",
            f"The plate must be under the tool, with the clip attached, and be {plate_thickness:g} mm thick (0 for no plate).",
            "If the clip comes off, the tool pushes into the plate until you stop it.",
            CLEAR,
        )

    def surface_map(self, x: tuple[float, float], y: tuple[float, float], columns: int, rows: int) -> Plan:
        if columns * rows > MAX_MAP_POINTS:
            raise MachineError(f"Use at most {MAX_MAP_POINTS} points.")
        if x[0] >= x[1] or y[0] >= y[1]:
            raise MachineError("The first X and Y must be smaller than the second.")
        path = self._path()
        self._machine.check_can_probe()
        surface = self._runner.surface
        if surface is None:
            raise MachineError("Run probe_z on this stock first, so the travel height is known.")
        travel = round(min(surface + CLEARANCE, SAFE_Z), 3)
        depth = 2 * CLEARANCE
        path.raise_z()
        path.move(X=round(x[0], 3), Y=round(y[0], 3))
        path.move(Z=travel)
        for row in range(rows):
            # Go back and forth, so that each travel move is short.
            order = range(columns) if row % 2 == 0 else reversed(range(columns))
            for column in order:
                path.map_point(
                    round(x[0] + (x[1] - x[0]) * column / (columns - 1), 3),
                    round(y[0] + (y[1] - y[0]) * row / (rows - 1), 3),
                    travel,
                    depth,
                )
        path.move(Z=SAFE_Z)
        return path.plan(
            "map",
            f"Map the surface at {columns * rows} points",
            f"It travels at Z{travel:g}, {CLEARANCE:g} mm above the last surface found. Clamps must be outside this area.",
            "The clip must be on the bare metal stock itself, with the plate removed.",
            CLEAR,
        )

    def steps_correction(self, axis: str) -> Plan:
        result = self._runner.distance_results.get(axis)
        if result is None:
            raise MachineError(f"Run a distance check on {axis} first.")
        if not result["correction_suggested"]:
            raise MachineError(f"The last {axis} check does not support a change: {result['conclusion']}")
        name = STEPS_SETTING[axis]
        old = self._setting(name)
        new = f"{float(old) * result['commanded_mm'] / result['measured_mm']:.3f}"
        step = ChangeSetting(name, old, new, f"{axis} steps per mm")
        return Plan(
            "setting",
            f"Correct the {axis} steps per mm",
            (step,),
            (
                f"Three checks of {result['commanded_mm']:g} mm measured {result['measured_mm']:g} mm on average.",
                "Nothing moves. All settings are backed up first and this can be undone.",
                "The machine must be homed again afterwards.",
            ),
        )

    def soft_limits(self, enabled: bool) -> Plan:
        if enabled:
            self._machine.position()  # must be homed
        note = "With soft limits on, the panel's own Probe ends in an alarm on this machine." if enabled else ""
        return self._change("$20", "1" if enabled else "0", "soft limits", note=note)

    def undo(self) -> Plan:
        change = self._runner.last_change()
        return self._change(change["setting"], change["old"], change["meaning"], undo=True)

    def _change(self, setting: str, new: str, meaning: str, undo: bool = False, note: str = "") -> Plan:
        old = self._setting(setting)
        if float(old) == float(new):
            raise MachineError(f"{setting} is already {old}.")
        return Plan(
            "undo" if undo else "setting",
            "Undo the last setting change" if undo else "Change a setting",
            (ChangeSetting(setting, old, new, meaning),),
            ("Nothing moves. All settings are backed up first.", *([note] if note else [])),
        )

    def _setting(self, name: str) -> str:
        for item in self._machine.settings():
            if item["setting"] == name:
                return item["value"]
        raise MachineError(f"The machine did not report {name}.")


class Runner:
    """Runs approved plans, one at a time."""

    def __init__(self, machine: Machine, state_dir: Path, backup: Callable[[], Any]) -> None:
        self._machine = machine
        self._changes = state_dir / "setting-changes.json"
        self._maps = state_dir / "surface-maps"
        self._backup = backup
        self._busy = threading.Lock()
        self._plan: Plan | None = None
        self._next = 0
        self._readings: list[float] = []
        self._proposed: Plan | None = None
        self.approval_tested = False
        self.surface: float | None = None  # machine Z of the stock, from the last probe
        self.distance_results: dict[str, dict[str, Any]] = {}
        self.air_runs: set[str] = set()  # jobs that finished an air run
        self.job: dict[str, Any] | None = None  # the last job that was started
        self._job_thread: threading.Thread | None = None
        self.on_event: Callable[..., None] = lambda event, **data: None  # for the audit log

    def propose(self, plan: Plan) -> dict[str, Any]:
        """Remember a plan, so that this plan and no other can be approved next."""
        self._proposed = plan
        return plan.shown()

    def run(self, shown: dict[str, Any]) -> dict[str, Any]:
        """Run the proposed plan, if it is word for word what the user was shown and approved."""

        def begin() -> dict[str, Any]:
            if self.job and self.job["state"] == "running":
                raise MachineError("A job is running. Wait until it ends, or stop it.")
            plan = self._proposed
            if plan is None:
                raise MachineError("There is no plan to run. Make one first. A plan can be run only once.")
            if shown != plan.shown():
                raise MachineError("This is not word for word the last plan that was made, so nothing was done.")
            self._proposed = None
            if time.monotonic() - plan.made_at > PLAN_LIFETIME:
                raise MachineError("This plan is over 30 minutes old. Make a new one.")
            return self._begin(plan)

        return self._exclusively(begin)

    def next_moves(self) -> list[str]:
        """What the machine will do once it gets the reading it is waiting for."""
        if self._plan is None:
            raise MachineError("No routine is waiting for a reading.")
        following = []
        for step in self._plan.steps[self._next + 1 :]:
            if isinstance(step, Read):
                break
            following.append(str(step))
        return following

    def reading(self, value: float, next_moves: list[str]) -> dict[str, Any]:
        def resume() -> dict[str, Any]:
            if next_moves != self.next_moves():
                raise MachineError("These are not the moves that come next. Use next_moves from the last result.")
            self._readings.append(value)
            self._next += 1
            return self._continue()

        return self._exclusively(resume)

    def last_change(self) -> dict[str, str]:
        changes = self._load_changes()
        if not changes:
            raise MachineError("This server has not changed any setting that could be undone.")
        return changes[-1]

    def _exclusively(self, action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        if not self._busy.acquire(blocking=False):
            raise MachineError("Another routine is running.")
        try:
            return action()
        finally:
            self._busy.release()

    def _begin(self, plan: Plan) -> dict[str, Any]:
        self._machine.clear_stop()
        if plan.start is not None and self._machine.position() != plan.start:
            raise MachineError("The machine is no longer where it was when this was planned. Make a new plan.")
        if plan.kind in MOVING:
            if plan.kind == "job" and not plan.details["air"]:
                self._machine.check_link(300)  # a full test before the spindle starts
            else:
                self._machine.check_link()
        if plan.kind == "job":
            return self._start_job(plan)
        self._plan, self._next, self._readings = plan, 0, []
        return self._continue()

    def _start_job(self, plan: Plan) -> dict[str, Any]:
        """Start a job in the background, because it can take longer than a tool call may."""
        if self._machine.work_zero() != plan.details["zero"]:
            raise MachineError("The work zero has changed since this was planned. Make a new plan.")
        for step in plan.steps[:-1]:
            self._do(step, plan)
        lines = plan.steps[-1].lines  # type: ignore[union-attr]
        job: dict[str, Any] = {
            "title": plan.title, "state": "running", "done": 0, "total": len(lines), "resent": 0,
            "seconds": plan.seconds, "started_at": time.monotonic(),
        }  # fmt: skip
        self.job = job
        self.on_event("job_started", title=plan.title, file_and_place=plan.details["key"], zero=plan.details["zero"])

        def work() -> None:
            try:
                self._machine.run_job(lines, lambda done, resent: job.update(done=done, resent=resent))
                if plan.details["air"]:
                    self.air_runs.add(plan.details["key"])
                job["state"] = "finished"
            except Stopped as error:
                job.update(state="stopped", error=f"{error} Home the machine before moving it again.")
            except Exception as error:
                log.exception("The job failed")
                job.update(state="failed", error=str(error))
            finally:
                job["ended_at"] = time.monotonic()
                self.on_event("job_ended", title=plan.title, **{k: job[k] for k in ("state", "done", "total", "resent", "error") if k in job})

        self._job_thread = threading.Thread(target=work, daemon=True, name="job")
        self._job_thread.start()
        return {
            "started": plan.title,
            "note": "It is running now. Follow it with get_job_progress. To stop it, call stop.",
        }

    def wait_for_job(self, seconds: float) -> None:
        if self._job_thread:
            self._job_thread.join(seconds)

    def _continue(self) -> dict[str, Any]:
        try:
            return self._advance()
        except BaseException:
            self._plan = None  # A routine that failed or was stopped can't be continued.
            raise

    def _advance(self) -> dict[str, Any]:
        plan = self._plan
        assert plan is not None
        results: dict[str, Any] = {"routine": plan.title}
        points = []
        while self._next < len(plan.steps):
            step = plan.steps[self._next]
            if isinstance(step, Read):
                return {
                    **results,
                    "finished": False,
                    "waiting_for_reading_at": step.place,
                    "reading": f"{len(self._readings) + 1} of {sum(isinstance(s, Read) for s in plan.steps)}",
                    "next_moves": self.next_moves(),
                }
            if isinstance(step, MapPoint):
                points.append(self._map_point(step))
            else:
                results |= self._do(step, plan)
            self._next += 1
        self._plan = None
        if plan.kind == "approval":
            self.approval_tested = True
        elif plan.kind == "test":
            self._machine.note_motion_tested()
        elif plan.kind == "distance":
            result = distance_result(plan.details["distance"], self._readings)
            self.distance_results[plan.details["axis"]] = result
            results |= result
        elif plan.kind == "backlash":
            results |= backlash_result(self._readings)
        elif plan.kind == "map":
            results |= self._save_map(points)
        return {**results, "finished": True}

    def _do(self, step: Step, plan: Plan) -> dict[str, Any]:
        machine = self._machine
        if isinstance(step, Nothing):
            return {}
        if isinstance(step, Home):
            self.surface = None  # the stock or tool may have changed
            return {"position": machine.home()}
        if isinstance(step, Move):
            return {"position": machine.move(step.target)}
        if isinstance(step, Touch):
            first, self._contact = self._touch_twice(step.depth)
            return {
                "contact_machine_z": self._contact,
                "first_touch_machine_z": first,
                "touches_differ_by_mm": round(abs(first - self._contact), 3),
            }
        if isinstance(step, SetZero):
            self.surface = round(self._contact - step.thickness, 3)
            previous = machine.set_z_zero(self.surface)
            return {"z_work_zero": self.surface, "previous_z_work_zero": previous}
        if isinstance(step, ChangeSetting):
            return self._change_setting(step, undo=plan.kind == "undo")
        raise TypeError(f"Unknown step {step!r}")

    def _touch_twice(self, depth: float) -> tuple[float, float]:
        """Return the machine Z of a quick and then a slow touch."""
        machine = self._machine
        top = machine.position()["Z"]
        first = machine.probe_down(depth, FIRST_TOUCH_FEED)
        lifted = machine.move({"Z": min(first + BACK_OFF, top)}, may_touch=True)["Z"]
        # Never lower than the approved depth.
        second_depth = round(min(lifted - first + 0.5, lifted - (top - depth)), 3)
        second = machine.probe_down(second_depth, SLOW_TOUCH_FEED)
        machine.move({"Z": top}, may_touch=True)
        if abs(first - second) > 0.1:
            raise MachineError(f"The two touches disagree (Z{first:g} and Z{second:g}), so no zero was set.")
        return first, second

    def _map_point(self, step: MapPoint) -> dict[str, float]:
        machine = self._machine
        machine.move({"X": step.x, "Y": step.y})
        contact = machine.probe_down(step.depth, SLOW_TOUCH_FEED)
        machine.move({"Z": step.travel_z}, may_touch=True)
        return {"x": step.x, "y": step.y, "z": contact}

    def _change_setting(self, step: ChangeSetting, *, undo: bool) -> dict[str, Any]:
        backup = self._backup()
        changes = self._load_changes()
        if not undo:
            # Recorded before the change, so that it can be undone even if the connection drops.
            record = {"setting": step.setting, "old": step.old, "new": step.new, "meaning": step.meaning}
            self._save_changes([*changes, record])
        previous = self._machine.write_setting(step.setting, step.new, expected=step.old)
        if undo:
            self._save_changes(changes[:-1])
        if step.setting != "$20":
            self.surface = None
            self.distance_results.clear()
        return {"setting": step.setting, "old": previous, "new": step.new, "backup": backup}

    def _load_changes(self) -> list[dict[str, str]]:
        try:
            return json.loads(self._changes.read_text("utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as error:
            raise MachineError(f"Could not read {self._changes}: {error}") from error

    def _save_changes(self, changes: list[dict[str, str]]) -> None:
        _write_json(self._changes, changes)

    def _save_map(self, points: list[dict[str, float]]) -> dict[str, Any]:
        heights = [point["z"] for point in points]
        path = self._maps / f"map-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}.json"
        result: dict[str, Any] = {"points": points, "height_range_mm": round(max(heights) - min(heights), 3)}
        try:
            _write_json(path, result)
        except MachineError as error:
            return {**result, "not_saved": str(error)}
        return {**result, "file": str(path)}


def _write_json(path: Path, content: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(content, indent=2), "utf-8")
        temporary.replace(path)
    except OSError as error:
        raise MachineError(f"Could not write {path}: {error}") from error


def distance_result(commanded: float, readings: list[float]) -> dict[str, Any]:
    distances = [abs(far - near) for near, far in zip(readings[::2], readings[1::2], strict=True)]
    measured = sum(distances) / len(distances)
    spread = max(distances) - min(distances)
    error = measured - commanded
    uncertainty = max(spread, CALIPER_ERROR)
    if abs(error) <= uncertainty:
        suggested, conclusion = False, "The error is within what a caliper can measure. No change is needed."
    elif abs(error) > commanded * LARGEST_CORRECTION:
        suggested, conclusion = False, "The error is over 2%. Look for a reading mistake or a mechanical problem."
    else:
        suggested, conclusion = True, "The error is larger than the measuring error, so a small correction is reasonable."
    return {
        "commanded_mm": commanded,
        "distances_mm": [round(value, 3) for value in distances],
        "measured_mm": round(measured, 4),
        "error_mm": round(error, 3),
        "spread_mm": round(spread, 3),
        "correction_suggested": suggested,
        "conclusion": conclusion,
    }


def backlash_result(readings: list[float]) -> dict[str, Any]:
    gaps = [abs(b - a) for a, b in zip(readings[::2], readings[1::2], strict=True)]
    return {
        "gaps_mm": [round(gap, 3) for gap in gaps],
        "backlash_mm": round(sum(gaps) / len(gaps), 3),
        "note": f"Caliper readings are only good to about {CALIPER_ERROR} mm. Nothing was changed.",
    }
