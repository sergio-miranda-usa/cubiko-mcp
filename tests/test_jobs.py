import threading
import time

import pytest

from cubiko_mcp.jobs import JobPlanner, JobStore
from cubiko_mcp.machine import MachineError
from test_routines import probe_ready, start

SQUARE = """G21 G90
G0 Z5
M3 S8000
G0 X10 Y10
G1 Z-0.5 F100
G1 X30 F400
G1 Y30
G2 X10 Y30 I-10 J0
G1 Y10
G0 Z5
M5
M30
"""


@pytest.fixture
def jobs(homed, machine, runner, simulator, tmp_path):
    store = JobStore(tmp_path / "jobs")
    store.save("square.nc", SQUARE)
    simulator.panel_zero = {"X": 20.0, "Y": 5.0, "Z": -30.0}
    simulator.speed = 100
    return JobPlanner(machine, homed, runner, store)


def launch(runner, plan):
    assert "started" in runner.run(runner.propose(plan))


def finish(runner):
    deadline = time.monotonic() + 30
    while runner.job["state"] == "running":
        assert time.monotonic() < deadline, "the job never ended"
        time.sleep(0.01)
    return runner.job


def wait_for(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.001)


@pytest.fixture
def ready(jobs, runner, simulator):
    """A job that has had its air run."""
    launch(runner, jobs.air_run("square.nc"))
    assert finish(runner)["state"] == "finished", runner.job
    simulator.path.clear()
    simulator.commands.clear()
    return jobs


def ended_safely(simulator):
    time.sleep(0.05)
    return simulator.spindle == 0 and simulator.state in ("Idle", "Alarm")


def test_air_run_then_cut(jobs, runner, simulator):
    with pytest.raises(MachineError, match="air run of this job first"):
        jobs.cut("square.nc", 10)
    plan = jobs.air_run("square.nc")
    assert "TAKE THE BIT OUT" in str(plan.shown()) and "spindle stays off" in str(plan.shown())
    launch(runner, plan)
    assert finish(runner)["state"] == "finished", runner.job
    assert min(z for _, _, z in simulator.path) == pytest.approx(-5.5)
    assert not any(c.startswith("M3") for c in simulator.commands)

    simulator.path.clear()
    plan = jobs.cut("square.nc", 10)
    shown = str(plan.shown())
    assert "THIS CUTS" in shown and "0.5 mm" in shown and "8000 rpm" in shown and "spindle stays off" not in shown
    launch(runner, plan)
    assert finish(runner)["state"] == "finished", runner.job
    xs, ys, zs = zip(*simulator.path, strict=True)
    assert min(zs) == pytest.approx(-30.5)
    cutting = [(x, y) for x, y, z in simulator.path if z < -30.4]
    assert min(x for x, _ in cutting) == pytest.approx(30, abs=0.01) and max(xs) == pytest.approx(50, abs=0.01)
    assert max(ys) < 45.2
    assert simulator.position["Z"] == 0.0 and simulator.spindle == 0


def test_cuts_that_are_refused(ready, jobs, machine, simulator, tmp_path):
    with pytest.raises(MachineError, match="only 0.3 mm thick"):
        ready.cut("square.nc", 0.3)
    simulator.settings["30"] = "7000"
    with pytest.raises(MachineError, match="outside this spindle"):
        ready.cut("square.nc", 10)
    simulator.settings["30"] = "10000"
    simulator.panel_zero = {"X": 21.0, "Y": 5.0, "Z": -30.0}
    with pytest.raises(MachineError, match="air run"):
        ready.cut("square.nc", 10)
    simulator.panel_zero = {"X": 20.0, "Y": 5.0, "Z": 0.0}
    with pytest.raises(MachineError, match="not set"):
        ready.cut("square.nc", 10)
    simulator.panel_zero = {"X": 120.0, "Y": 5.0, "Z": -30.0}
    with pytest.raises(MachineError, match="does not fit"):
        ready.air_run("square.nc")


def probe(homed, machine, runner, simulator):
    """Find bare metal at Z-20 with the clip, as the user would."""
    simulator.panel_zero = {"X": 0.0, "Y": 0.0, "Z": 0.0}
    probe_ready(machine, simulator)
    start(runner, homed.probe(0, 25))
    assert simulator.work_z == -20.0


def test_a_probed_height_can_be_used_until_it_is_in_doubt(jobs, homed, machine, runner, simulator):
    probe(homed, machine, runner, simulator)
    simulator.surface = None  # the clip is off
    start(runner, homed.home())  # homing again keeps it
    launch(runner, jobs.air_run("square.nc"))
    assert finish(runner)["state"] == "finished", runner.job
    plan = jobs.cut("square.nc", 10)
    assert "set by the Z probe" in str(plan.shown())
    launch(runner, plan)
    assert finish(runner)["state"] == "finished", runner.job
    assert min(z for _, _, z in simulator.path) == pytest.approx(-20.5)
    jobs.cut("square.nc", 10)  # and another on the same piece

    simulator.speed = 20
    launch(runner, jobs.cut("square.nc", 10))
    wait_for(lambda: simulator.position["Z"] < -20.4)
    machine.stop()
    assert finish(runner)["state"] == "stopped"
    machine.test_link(rounds=6)
    start(runner, homed.home())
    start(runner, homed.test_movement())
    with pytest.raises(MachineError, match="old one"):
        jobs.cut("square.nc", 10)


def test_an_old_probed_height_is_refused_when_the_panel_height_is_lost(ready, simulator):
    simulator.panel_zero["Z"], simulator.work_z = 7.0, -37.0  # wood touched from the panel, over an old probe
    assert "from the Cubiko's panel" in str(ready.cut("square.nc", 10).shown())
    simulator.panel_zero["Z"] = 0.0
    with pytest.raises(MachineError, match="Z-37.*old one.*Set the height again.*panel.*plan_z_probe"):
        ready.cut("square.nc", 10)


def test_a_panel_height_replaces_the_probed_one(jobs, homed, machine, runner, simulator):
    probe(homed, machine, runner, simulator)
    launch(runner, jobs.air_run("square.nc"))
    assert finish(runner)["state"] == "finished", runner.job
    simulator.panel_zero["Z"] = 5.0
    jobs.cut("square.nc", 10)
    simulator.panel_zero["Z"] = 0.0
    with pytest.raises(MachineError, match="old one"):
        jobs.cut("square.nc", 10)


def test_a_zero_changed_after_approval_is_refused(ready, runner, simulator):
    plan = ready.cut("square.nc", 10)
    simulator.panel_zero = {"X": 20.0, "Y": 5.0, "Z": -32.0}
    with pytest.raises(MachineError, match="work zero has changed"):
        launch(runner, plan)
    assert not any("G53G1" in c for c in simulator.commands)


def test_job_names_and_files(tmp_path):
    store = JobStore(tmp_path / "jobs")
    for name in ("../x.nc", "x", "a/b.nc", ".nc", "x.sh"):
        with pytest.raises(MachineError, match="job name"):
            store.save(name, SQUARE)
    with pytest.raises(MachineError, match="G92"):
        store.save("bad.nc", "G92 X0")
    store.save("a.nc", SQUARE)
    with pytest.raises(MachineError, match="already"):
        store.save("a.nc", SQUARE)
    with pytest.raises(MachineError, match="no job"):
        store.load("b.nc")
    assert store.names() == ["a.nc"]


def test_copied_files_are_imported(tmp_path):
    inbox = tmp_path / "inbox"
    store = JobStore(tmp_path / "jobs", inbox)
    assert store.waiting() == []
    with pytest.raises(MachineError, match="Copy it there first"):
        store.bring_in("coin.nc")
    inbox.mkdir()
    text = SQUARE.replace("\n", "\r\n")
    (inbox / "coin.nc").write_bytes(text.encode())
    assert store.waiting() == ["coin.nc"]
    assert store.bring_in("coin.nc")["saved"] == "coin.nc"
    assert (store.names(), store.waiting()) == (["coin.nc"], [])
    assert (tmp_path / "jobs" / "coin.nc").read_bytes() == text.encode()

    (tmp_path / "secret.nc").write_text(SQUARE)
    (inbox / "link.nc").symlink_to(tmp_path / "secret.nc")
    (inbox / "folder.nc").mkdir()
    (inbox / "photo.nc").write_bytes(b"\xff\xd8\x00")
    (inbox / "bad.nc").write_text("G92 X0")
    for name in ("link.nc", "folder.nc", "photo.nc", "bad.nc", "../secret.nc"):
        with pytest.raises(MachineError):
            store.bring_in(name)
    assert store.names() == ["coin.nc"]


def test_a_job_that_takes_too_long_is_refused(jobs, tmp_path):
    lines = "\n".join(f"X{10 + i % 2 * 90} Y10" for i in range(400))
    JobStore(tmp_path / "jobs").save("long.nc", "G0 X10 Y10 Z5\nG1 F100\n" + lines)
    jobs.air_run("long.nc")  # an air run goes at travel speed
    JobStore(tmp_path / "jobs").save("longer.nc", "G0 X10 Y10 Z5\nG1 F1000\n" + "\n".join([lines] * 6))
    with pytest.raises(MachineError, match="The limit is 180"):
        jobs.air_run("longer.nc")


def test_a_long_job_does_not_use_up_the_homing(jobs, homed, machine, runner, simulator, monkeypatch):
    """The limit for sitting unused counts from the end of a job, also for a probed height."""
    probe(homed, machine, runner, simulator)
    monkeypatch.setattr("cubiko_mcp.machine.HOMING_IDLE_LIMIT", 1.0)
    simulator.speed = 10
    for plan in (jobs.air_run, lambda name: jobs.cut(name, 10)):
        launch(runner, plan("square.nc"))
        assert finish(runner)["state"] == "finished", runner.job
        assert runner.job["ended_at"] - runner.job["started_at"] > 1.0
    jobs.cut("square.nc", 10)
    time.sleep(1.1)
    with pytest.raises(MachineError, match="sat unused"):
        jobs.cut("square.nc", 10)


# Faults while cutting


def cut(ready, runner, simulator, speed=20):
    simulator.speed = speed
    launch(runner, ready.cut("square.nc", 10))


def test_stop_during_a_cut(ready, runner, machine, simulator):
    cut(ready, runner, simulator)
    wait_for(lambda: simulator.position["Z"] < -30.4)
    with pytest.raises(MachineError, match="job is running"):
        runner.run({})
    assert machine.status()["during_a_move"]
    machine.stop()
    assert finish(runner)["state"] == "stopped"
    assert ended_safely(simulator)
    with pytest.raises(MachineError, match="homed first|state Alarm"):
        ready.cut("square.nc", 10)


def test_closing_the_server_stops_the_cut(ready, runner, machine, simulator):
    cut(ready, runner, simulator)
    wait_for(lambda: simulator.position["Z"] < -30.4)
    machine.close()
    assert finish(runner)["state"] == "stopped"
    assert ended_safely(simulator)


def test_losing_the_connection_stops_the_cut(ready, runner, machine, simulator):
    cut(ready, runner, simulator)
    wait_for(lambda: simulator.position["Z"] < -30.4)
    machine._port._socket.close()
    assert finish(runner)["state"] == "failed"
    wait_for(lambda: b"\x18" in simulator.received)
    assert ended_safely(simulator)


def first(change):
    """Apply a change to the first line it fits, and only once."""
    done = threading.Event()

    def alter(line):
        changed = change(line)
        if changed == line or done.is_set():
            return line
        done.set()
        return changed

    return alter


@pytest.mark.parametrize(
    ("right", "wrong", "message"),
    [
        ("X50.000Y15.000Z-30.500", "X90.000Y15.000Z-30.500", "left the approved path"),
        ("X50.000Y15.000Z-30.500", "X50.000Y75.000Z-30.500", "left the approved path"),
        ("X50.000Y15.000Z-30.500", "X50.000Y15.000Z-35.500", "left the approved path"),
        ("Z-30.500F400", "Z-30.500F900", "faster than approved"),
        ("M3S8000", "M3S800", "800 rpm instead of 8000"),
    ],
)
def test_a_garbled_line_stops_the_cut(ready, runner, simulator, right, wrong, message):
    simulator.alter_command = first(lambda command: command.replace(right, wrong))
    cut(ready, runner, simulator, speed=5)
    job = finish(runner)
    assert job["state"] == "failed" and message in job["error"], job
    assert ended_safely(simulator)
    assert min(z for _, _, z in simulator.path or [(0, 0, 0)]) > -31.2
    assert max(y for _, y, _ in simulator.path or [(0, 0, 0)]) < 47


def test_a_rejected_line_is_sent_again(ready, runner, simulator):
    simulator.alter_command = first(lambda command: command.replace("X50.000Y15.000Z-30.500", "X50.0#0Y15.000Z-30.500"))
    cut(ready, runner, simulator, speed=100)
    assert finish(runner)["state"] == "finished", runner.job
    assert runner.job["resent"] == 1
    assert max(x for x, _, _ in simulator.path) == pytest.approx(50, abs=0.01)


@pytest.mark.parametrize("answer", ["o", "xk", "error:2#", None])
def test_a_garbled_or_missing_answer_does_not_spoil_the_cut(ready, runner, simulator, answer):
    seen = []

    def alter(ok):
        seen.append(ok)
        return answer if len(seen) in (1, 5, 8) else ok

    simulator.alter_answer = alter
    cut(ready, runner, simulator, speed=100)
    assert finish(runner)["state"] == "finished", runner.job
    assert min(z for _, _, z in simulator.path) == pytest.approx(-30.5)


def test_a_line_that_is_never_accepted_stops_the_cut(ready, runner, simulator):
    simulator.alter_command = lambda command: command.replace("X50.000Y15.000Z-30.500", "X50.000Y15.000Z-30.5#0")
    cut(ready, runner, simulator)
    assert "did not accept" in finish(runner)["error"]
    assert ended_safely(simulator)


def test_one_garbled_report_is_forgiven_but_silence_is_not(ready, runner, simulator):
    simulator.alter_report = first(lambda line: line.replace("<Run|MPos:", "<Run|MPos:9"))
    cut(ready, runner, simulator, speed=100)
    assert finish(runner)["state"] == "finished", runner.job
    simulator.alter_report = None
    simulator.speed = 5
    simulator.mute_status_in = "Run"
    launch(runner, ready.cut("square.nc", 10))
    job = finish(runner)
    assert "stopped reporting" in job["error"]
    assert ended_safely(simulator)


def test_a_spindle_that_does_not_start_stops_the_job_at_the_top(ready, runner, simulator):
    simulator.spindle_works = False
    cut(ready, runner, simulator)
    assert "0 rpm instead of 8000" in finish(runner)["error"]
    assert not simulator.path


def test_pausing_on_the_panel_is_allowed(ready, runner, machine, simulator):
    cut(ready, runner, simulator)
    wait_for(lambda: simulator.position["Z"] < -30.4)
    simulator.paused = True
    time.sleep(2)  # longer than the limit for silence
    assert machine.status()["state"] == "Hold" and runner.job["state"] == "running"
    simulator.paused = False
    assert finish(runner)["state"] == "finished", runner.job


def test_a_restart_or_alarm_ends_the_job(ready, runner, simulator):
    simulator.restart_during = "Run"
    cut(ready, runner, simulator)
    assert "restarted" in finish(runner)["error"]
    with pytest.raises(MachineError, match="homed first"):
        ready.air_run("square.nc")


def test_a_long_curve_runs_smoothly(jobs, runner, simulator, tmp_path):
    """Hundreds of short lines, so that the machine always has some waiting."""
    circles = "G0 X30 Y30 Z5\n" + "G2 X30 Y30 I10 J0 F500\n" * 3
    JobStore(tmp_path / "jobs").save("circles.nc", circles)
    plan = jobs.air_run("circles.nc")
    assert len(plan.steps[-1].lines) > 200
    launch(runner, plan)
    assert finish(runner)["state"] == "finished", runner.job
