"""Job files, and the plans for running them."""

import hashlib
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .gcode import AIR_DEPTH, MAX_BYTES, XY_LIMIT, GcodeError, Line, Program, Spindle, place, read_program, run_time
from .limits import SAFE_Z, Z_FEED
from .machine import Machine, MachineError
from .routines import CLEAR, Move, Plan, Planner, Runner

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,50}\.(nc|gcode|ngc|tap)")
MAX_MINUTES = 180
BED_ALLOWANCE = 0.1  # how far below the stock a job may cut


@dataclass(frozen=True)
class RunLines:
    lines: tuple[Line, ...]
    text: str

    def __str__(self) -> str:
        return self.text


class JobStore:
    """Job files on the Pi. They are added but never changed or deleted."""

    def __init__(self, directory: Path, inbox: Path | None = None) -> None:
        self._directory = directory
        self._inbox = inbox  # where the user copies files that are too big to send through a chat

    def save(self, name: str, gcode: str) -> dict[str, Any]:
        path = self._path(name)
        summary = describe(self._parse(gcode))
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8", newline="") as file:
                try:
                    file.write(gcode)
                    file.flush()
                except OSError:
                    path.unlink(missing_ok=True)  # half a job must not be left behind
                    raise
        except FileExistsError:
            raise MachineError(f"There is already a job called {name}. Choose another name.") from None
        except OSError as error:
            raise MachineError(f"Could not save the job: {error}") from error
        return {"saved": name, **summary}

    def bring_in(self, name: str) -> dict[str, Any]:
        """Check a file that the user copied to the inbox, and save it as a job."""
        self._path(name)
        if self._inbox is None:
            raise MachineError("This server has no folder for copied files.")
        try:
            # The folder can hold anything, so take plain files only, and nothing that a link points to.
            handle = os.open(self._inbox / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with open(handle, "rb") as file:
                if not stat.S_ISREG(os.fstat(handle).st_mode):
                    raise MachineError(f"{name} in {self._inbox} is not a plain file.")
                data = file.read(MAX_BYTES + 1)
            text = data.decode("utf-8")
        except FileNotFoundError:
            raise MachineError(f"There is no {name} in {self._inbox} on the Pi. Copy it there first.") from None
        except ValueError:
            raise MachineError(f"{name} is not a text file.") from None
        except OSError as error:
            raise MachineError(f"Could not read {name} in {self._inbox}: {error}") from error
        return self.save(name, text)

    def names(self) -> list[str]:
        return self._list(self._directory)

    def waiting(self) -> list[str]:
        """Files in the inbox that are not jobs yet."""
        return sorted(set(self._list(self._inbox)) - set(self.names())) if self._inbox else []

    @staticmethod
    def _list(directory: Path) -> list[str]:
        try:
            return sorted(path.name for path in directory.glob("*") if NAME.fullmatch(path.name))
        except OSError:
            return []

    def load(self, name: str) -> tuple[str, Program]:
        try:
            text = self._path(name).read_text("utf-8")
        except FileNotFoundError:
            raise MachineError(f"There is no job called {name}. Use list_jobs.") from None
        except (OSError, ValueError) as error:
            raise MachineError(f"Could not read {name}: {error}") from error
        return text, self._parse(text)

    def _path(self, name: str) -> Path:
        if not NAME.fullmatch(name):
            raise MachineError("Use a job name such as square.nc, with letters, digits, - and _ only.")
        return self._directory / name

    @staticmethod
    def _parse(text: str) -> Program:
        try:
            return read_program(text)
        except GcodeError as error:
            raise MachineError(f"This job can't be run. {error}.") from error


def describe(program: Program) -> dict[str, Any]:
    feeds = [move.feed for move in program.moves if move.feed is not None]
    return {
        "moves": len(program.moves),
        "extent_mm": {axis: [round(value, 3) for value in ends] for axis, ends in program.extent().items()},
        "cutting_feeds_mm_min": [round(min(feeds)), round(max(feeds))] if feeds else [],
        "spindle_rpm": program.top_speed,
        "ignored": program.ignored,
        "reasons_it_cannot_cut": program.not_for_cutting[:5],
    }


class JobPlanner:
    def __init__(self, machine: Machine, planner: Planner, runner: Runner, store: JobStore) -> None:
        self._machine = machine
        self._planner = planner
        self._runner = runner
        self._store = store

    def air_run(self, name: str) -> Plan:
        return self._plan(name, air=True, thickness=0.0)

    def cut(self, name: str, stock_thickness: float) -> Plan:
        return self._plan(name, air=False, thickness=stock_thickness)

    def _plan(self, name: str, *, air: bool, thickness: float) -> Plan:
        text, program = self._store.load(name)
        start = self._planner.ready_position()
        zero = self._machine.work_zero()
        # Tied to the file and to its place on the bed.
        key = f"{hashlib.sha256(text.encode()).hexdigest()} {zero['X']:.3f} {zero['Y']:.3f}"
        source = "" if air else self._check_cut(name, program, zero, thickness, key)
        try:
            lines = place(program, zero, start, self._machine.envelope, air=air)
        except GcodeError as error:
            raise MachineError(f"{name} does not fit where the work zero is now. {error}") from error
        targets = [line.target for line in lines if line.target]
        reach = {axis: (min(t[axis] for t in targets), max(t[axis] for t in targets)) for axis in "XYZ"}
        seconds = run_time(lines, {**start, "Z": SAFE_Z})
        if seconds > MAX_MINUTES * 60:
            raise MachineError(f"This would take about {seconds / 60:.0f} minutes. The limit is {MAX_MINUTES} for now.")
        steps: list[Any] = []
        if start["Z"] < SAFE_Z - 0.01:
            steps.append(Move({"Z": SAFE_Z}))
            seconds += (SAFE_Z - start["Z"]) / Z_FEED * 60
        speeds = sorted({line.feed for line in lines if line.feed})
        what = f"{len(targets)} moves within " + ", ".join(f"{a} {lo:.1f} to {hi:.1f}" for a, (lo, hi) in reach.items())
        what += f", at up to {speeds[-1]} mm/min"
        extent = program.extent()
        zero_note = "Job zero is at machine " + " ".join(f"{axis}{zero[axis]:g}" for axis in ("XY" if air else "XYZ"))
        if air:
            steps.append(RunLines(lines, f"Follow {name} in the air with the spindle off: {what}. Then raise Z to the top"))
            warnings = [
                "TAKE THE BIT OUT. This is a rehearsal: the job is lifted to just below the top, "
                f"never lower than Z-{AIR_DEPTH:g}, and played at travel speed (up to {XY_LIMIT} mm/min).",
                "Watch that it stays over your material and clear of the clamps.",
            ]
        else:
            speed = program.top_speed
            steps.append(
                RunLines(lines, f"Start the spindle ({speed} rpm) and cut {name}: {what}. Then raise Z and stop the spindle")
            )
            lowest = -extent["Z"][0]
            warnings = [
                f"THIS CUTS. The deepest cut is {lowest:g} mm into the material, which you measured as {thickness:g} mm thick.",
                f"The Z zero was set {source}. Was that with this bit, on this material? If not, say no.",
                "Is the material clamped down, and are the clamps outside the area above? Take the probe clip off the bit.",
                "Close the hood, wear eye protection, and stay next to the emergency stop until the spindle has stopped.",
            ]
        warnings += [
            f"{zero_note}. The numbers above are machine positions from the front left corner.",
            "It runs until it ends, even if the chat or the Mac disconnects. Stop it with the emergency stop. "
            "Don't use the panel while it runs.",
            CLEAR,
        ]
        if program.ignored:
            warnings.append("Left out of the job: " + ", ".join(program.ignored) + ".")
        details = {"key": key, "air": air, "zero": zero, "name": name}
        return Plan("job", f"{'Air run' if air else 'Cut'}: {name}", tuple(steps), tuple(warnings), start, seconds, details)

    def _check_cut(self, name: str, program: Program, zero: dict[str, float], thickness: float, key: str) -> str:
        """Refuse a cut that is not safe to run. Returns how the Z zero was set."""
        if program.not_for_cutting:
            raise MachineError(f"{name} is not safe to cut: " + "; ".join(program.not_for_cutting[:5]) + ".")
        if program.top_speed == 0:
            raise MachineError(f"{name} never starts the spindle.")
        settings = {item["setting"]: item["value"] for item in self._machine.settings()}
        slowest, fastest = float(settings["$31"]), float(settings["$30"])
        for step in program.steps:
            if isinstance(step, Spindle) and step.rpm and not slowest <= step.rpm <= fastest:
                raise MachineError(f"Line {step.source}: {step.rpm} rpm is outside this spindle's {slowest:g} to {fastest:g}.")
        if settings["$32"] != "0":
            raise MachineError("Laser mode ($32) is on. Turn it off before cutting.")
        lowest, highest = program.extent()["Z"]
        if lowest < -(thickness + BED_ALLOWANCE):
            raise MachineError(f"{name} goes {-lowest:g} mm deep, but the material is only {thickness:g} mm thick.")
        if highest <= 0:
            raise MachineError(f"{name} never lifts above the material.")
        source = self._machine.z_zero_source()
        if key not in self._runner.air_runs:
            raise MachineError(
                "Do an air run of this job first. It is needed once for each file and place on the bed, "
                "and again after the server restarts."
            )
        return source


def progress(job: dict[str, Any] | None) -> dict[str, Any]:
    """What get_job_progress returns."""
    if job is None:
        return {"state": "none", "note": "No job has been started since the server started."}
    shown = {key: job[key] for key in ("title", "state", "error") if key in job}
    end = job.get("ended_at") or time.monotonic()
    return {
        **shown,
        "lines_accepted": job["done"],
        "lines_total": job["total"],
        "lines_sent_again": job["resent"],
        "minutes_elapsed": round((end - job["started_at"]) / 60, 1),
        "minutes_expected": round(job["seconds"] / 60, 1),
    }
