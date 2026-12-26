import threading
import time

import pytest

from cubiko_mcp.limits import LimitError, envelope_from_settings
from cubiko_mcp.machine import COMMANDS, MachineError, Stopped
from cubiko_mcp.routines import PLAN_LIFETIME, Read, distance_result
from cubiko_mcp.simulator import SETTINGS, Refused


def start(runner, plan):
    """Propose a plan and run it, as run_plan does after the user approves."""
    return runner.run(runner.propose(plan))


def read_all(runner, result, readings):
    for reading in readings:
        result = runner.reading(reading, result["next_moves"])
    return result


def probe_ready(machine, simulator):
    machine.status()
    toggle = threading.Timer(0.1, lambda: setattr(simulator, "clip", True))
    release = threading.Timer(0.3, lambda: setattr(simulator, "clip", False))
    toggle.start(), release.start()
    assert machine.watch_probe(2)["works"]


def in_background(action):
    outcome = {}

    def run():
        try:
            outcome["result"] = action()
        except Exception as error:
            outcome["error"] = error

    thread = threading.Thread(target=run)
    thread.start()
    return thread, outcome


def wait_for(condition):
    deadline = time.monotonic() + 3
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.002)


def moves(simulator):
    return [c for c in simulator.commands if c.startswith(("$J", "$H", "G91"))]


# What must be true before anything moves


def test_homing_needs_the_connection_test(planner, simulator):
    with pytest.raises(MachineError, match="test_connection"):
        planner.home()
    assert not moves(simulator)


def test_homing_needs_the_approval_test(machine, planner, runner, simulator):
    machine.test_link(rounds=3)
    runner.approval_tested = False
    with pytest.raises(MachineError, match="plan_approval_test"):
        planner.home()
    simulator.received.clear()
    start(runner, planner.approval_test())
    assert not simulator.received
    planner.home()


def test_only_the_last_plan_runs_and_only_once_and_word_for_word(homed, runner, simulator, monkeypatch):
    first, second = runner.propose(homed.move_to(10, 10)), runner.propose(homed.move_to(20, 20))
    changed = {**second, "steps": ["1. Move to X20.0 Y20.0"]}
    for wrong in (first, changed, {**second, "notes": []}):
        with pytest.raises(MachineError, match="word for word"):
            runner.run(wrong)
    assert not moves(simulator)
    runner.run(second)
    with pytest.raises(MachineError, match="only once"):
        runner.run(second)
    late = homed.move_to(30, 30)
    shown = runner.propose(late)
    monkeypatch.setattr("cubiko_mcp.routines.time.monotonic", lambda: late.made_at + PLAN_LIFETIME + 1)
    with pytest.raises(MachineError, match="30 minutes"):
        runner.run(shown)


def test_one_garbled_answer_fails_the_connection_test(machine, planner, simulator):
    simulator.garbled = {20}
    result = machine.test_link(rounds=30)
    assert not result["passed"] and result["fault_count"] == 1
    with pytest.raises(MachineError, match="test_connection"):
        planner.home()


def test_nothing_moves_before_homing(machine, planner, simulator):
    machine.test_link(rounds=3)
    # The controller says Idle at zero, which on this firmware does not mean homed.
    for plan in (planner.test_movement, lambda: planner.move_to(10, 10), lambda: planner.distance("X", 50)):
        with pytest.raises(MachineError, match="homed first"):
            plan()
    assert not moves(simulator)


def test_small_test_moves_come_first(machine, planner, runner, simulator):
    machine.test_link(rounds=3)
    start(runner, planner.home())
    with pytest.raises(MachineError, match="test_movement"):
        planner.move_to(50, 50)
    simulator.commands.clear()
    start(runner, planner.test_movement())
    assert moves(simulator) == [
        "$J=G90G21G53X5.000F300", "$J=G90G21G53X0.000F300",
        "$J=G90G21G53Y5.000F300", "$J=G90G21G53Y0.000F300",
        "$J=G90G21G53Z-5.000F100", "$J=G90G21G53Z0.000F100",
    ]  # fmt: skip


@pytest.mark.parametrize("change", [{"$22": "0"}, {"$21": "0"}, {"$23": "0"}, {"$13": "1"}])
def test_unexpected_setup_is_refused(change):
    settings = {f"${key}": value for key, value in SETTINGS.items()} | change
    with pytest.raises(LimitError):
        envelope_from_settings(settings, "VMZ0L,35,254")


def test_firmware_without_a_zero_corner_is_refused():
    with pytest.raises(LimitError, match="homed corner"):
        envelope_from_settings({f"${key}": value for key, value in SETTINGS.items()}, "V,15,128")


def test_homing_that_does_not_end_at_zero_stays_locked(machine, planner, runner, simulator):
    machine.test_link(rounds=3)
    simulator.home_position = -1.0
    with pytest.raises(MachineError, match="instead of zero"):
        start(runner, planner.home())
    with pytest.raises(MachineError, match="homed first"):
        planner.test_movement()


@pytest.mark.parametrize("target", [(146, 10), (10, 111), (-1, 10)])
def test_moves_outside_the_range_are_refused_when_planned(homed, simulator, target):
    with pytest.raises(MachineError, match="outside the allowed range"):
        homed.move_to(*target)
    assert not moves(simulator)


def test_a_running_spindle_blocks_movement(homed, simulator):
    simulator.spindle = 5000
    with pytest.raises(MachineError, match="spindle is on"):
        homed.move_to(10, 10)


def test_movement_from_the_panel_means_homing_again(homed, simulator):
    simulator.position["X"] = 30.0
    with pytest.raises(MachineError, match="Home it again"):
        homed.move_to(10, 10)


def test_a_plan_for_another_position_is_refused(homed, runner, simulator):
    first, second = homed.move_to(10, 10), homed.move_to(50, 50)
    start(runner, first)
    simulator.commands.clear()
    with pytest.raises(MachineError, match="no longer where it was"):
        start(runner, second)
    assert not moves(simulator)


@pytest.mark.parametrize("line", ["M3S0", "M3", "M4S100", "$J=G91X1F100", "G0X10", "G1X5F100", "G90G21G94G53G1X5.000Y5.000Z5.000F100", "$J=G90G21G53X1.000F3000", "$X", "$100=1", "$21=0"])
def test_no_other_line_can_be_sent(machine, simulator, line):
    machine.status()
    for kind in COMMANDS:
        with pytest.raises(ValueError):
            machine._send_command(kind, line)
    assert not simulator.commands


# Routines


def test_the_plan_lists_every_move_that_is_made(homed, runner, simulator):
    plan = homed.distance("X", 100)
    shown = plan.shown()
    assert "2. Move to X5.0 at 300 mm/min" in shown["steps"] and "spindle stays off" in str(shown["notes"])
    result = start(runner, plan)
    assert result["next_moves"] == ["Move to X105.0 at 300 mm/min"]
    with pytest.raises(MachineError, match="come next"):
        runner.reading(20.0, ["Move to X50.0 at 300 mm/min"])
    result = read_all(runner, result, (20.0, 119.0, 20.0, 119.02, 20.0, 119.01))
    assert len(moves(simulator)) == sum(not isinstance(step, Read) for step in plan.steps)
    assert result["finished"] and result["correction_suggested"]
    assert result["measured_mm"] == 99.01


def test_correction_is_saved_read_back_and_undone(homed, machine, runner, simulator):
    runner.distance_results["X"] = distance_result(100, [0, 99, 0, 99, 0, 99])
    plan = homed.steps_correction("X")
    assert "from 800.000 to 808.081" in str(plan.shown())
    start(runner, plan)
    assert simulator.settings["100"] == "808.081"
    with pytest.raises(MachineError, match="homed first"):
        homed.move_to(10, 10)
    start(runner, homed.undo())
    assert simulator.settings["100"] == "800.000"
    with pytest.raises(MachineError, match="has not changed"):
        homed.undo()


def test_a_setting_that_does_not_stick_is_reported(homed, runner, simulator):
    simulator.ignore_settings = True
    with pytest.raises(MachineError, match="did not read back"):
        start(runner, homed.soft_limits(True))


def test_a_setting_changed_since_approval_is_left_alone(homed, runner, simulator):
    plan = homed.soft_limits(True)
    simulator.settings["20"] = "1"
    with pytest.raises(MachineError, match="as approved"):
        start(runner, plan)


@pytest.mark.parametrize(("far", "suggested"), [(100.04, False), (99.5, True), (97.0, False)])
def test_only_believable_errors_are_corrected(far, suggested):
    assert distance_result(100, [0, far] * 3)["correction_suggested"] is suggested


def test_scattered_readings_are_not_corrected():
    assert not distance_result(100, [0, 99, 0, 100.5, 0, 99.6])["correction_suggested"]


def test_backlash_and_z_direction(homed, runner, simulator):
    result = read_all(runner, start(runner, homed.backlash("Z")), (10.0, 10.1) * 3)
    assert result["backlash_mm"] == 0.1
    assert simulator.position["Z"] == -10.0


def test_probe_sets_the_work_zero(homed, machine, runner, simulator):
    with pytest.raises(MachineError, match="check_probe_clip"):
        homed.probe(10, 25)
    probe_ready(machine, simulator)
    result = start(runner, homed.probe(10, 25))
    assert result["contact_machine_z"] == pytest.approx(-20.0)
    assert result["first_touch_machine_z"] == pytest.approx(-20.0)
    assert result["touches_differ_by_mm"] == pytest.approx(0.0)
    assert simulator.work_z == -30.0
    assert not simulator.relative
    assert simulator.motion == "G0"
    assert simulator.position["Z"] == 0.0


def test_axis_words_are_refused_after_g80(simulator):
    """GRBL's strict rule, seen on a real Cubiko: error 31 for G10 while G80 is active."""
    simulator.reply("G80G90")
    with pytest.raises(Refused) as refused:
        simulator.reply("G10L2P1Z-36.631")
    assert refused.value.code == 31


def test_probe_sets_the_work_zero_when_g80_was_left_active(homed, machine, runner, simulator):
    simulator.motion = "G80"  # version 0.4.0 left it like this
    machine.set_z_zero(-36.631)
    assert simulator.work_z == -36.631
    simulator.motion = "G80"
    probe_ready(machine, simulator)
    start(runner, homed.probe(0, 25))
    assert simulator.work_z == -20.0


def test_surface_map(homed, machine, runner, simulator, tmp_path):
    simulator.tilt = 0.01
    probe_ready(machine, simulator)
    with pytest.raises(MachineError, match="probe_z"):
        homed.surface_map((10, 60), (10, 60), 3, 3)
    start(runner, homed.probe(0, 25))
    result = start(runner, homed.surface_map((10, 60), (10, 60), 3, 3))
    assert len(result["points"]) == 9
    assert result["height_range_mm"] == pytest.approx(0.5)
    assert simulator.motion == "G0"
    assert len(list(tmp_path.glob("surface-maps/*.json"))) == 1


def test_too_many_points_are_refused(homed, machine, runner, simulator):
    probe_ready(machine, simulator)
    runner.surface = -20.0
    homed.surface_map((10, 60), (10, 60), 4, 3)
    with pytest.raises(MachineError, match="at most"):
        homed.surface_map((10, 60), (10, 60), 4, 4)


# Faults


def test_probe_without_contact(homed, machine, runner, simulator):
    probe_ready(machine, simulator)
    simulator.surface = None
    with pytest.raises(MachineError, match="alarm 5"):
        start(runner, homed.probe(10, 25))
    with pytest.raises(MachineError):
        homed.move_to(10, 10)
    # Homing clears the alarm and any leftover relative mode.
    start(runner, homed.home())
    assert not simulator.relative
    start(runner, homed.move_to(10, 10))


def test_probe_already_touching(homed, machine, runner, simulator):
    probe_ready(machine, simulator)
    plan = homed.probe(10, 25)
    simulator.clip = True
    with pytest.raises(MachineError, match="already shows contact"):
        start(runner, plan)


def test_touching_something_while_travelling_stops_the_move(homed, runner, simulator):
    simulator.speed = 20
    thread, outcome = in_background(lambda: start(runner, homed.move_to(100, 0)))
    wait_for(lambda: simulator.position["X"] > 10)
    simulator.clip = True
    thread.join(5)
    assert "touched something" in str(outcome["error"])
    assert simulator.position["X"] < 60


def test_wrong_position_and_wrong_direction(homed, runner, simulator):
    plan = homed.move_to(50, 50)
    simulator.lost_mm = 0.3
    with pytest.raises(MachineError, match="was sent to"):
        start(runner, plan)
    simulator.lost_mm = 0.0
    start(runner, homed.home())
    simulator.speed = 20
    simulator.wrong_way = True
    with pytest.raises(MachineError, match="left the approved path"):
        start(runner, homed.move_to(50, 50))
    assert simulator.position["X"] > -15


def test_lost_position_reports_stop_the_move(homed, runner, simulator):
    simulator.speed = 5
    simulator.mute_status_in = "Jog"
    with pytest.raises(MachineError, match="stopped reporting"):
        start(runner, homed.move_to(140, 0))
    assert b"\x85" in simulator.received
    assert simulator.position["X"] < 100


def test_restart_during_a_move(homed, runner, simulator):
    simulator.restart_during = "Jog"
    with pytest.raises(MachineError, match="restarted"):
        start(runner, homed.move_to(50, 50))
    simulator.restart_during = None
    with pytest.raises(MachineError, match="homed first"):
        homed.move_to(10, 10)


def test_failed_homing(machine, planner, runner, simulator):
    machine.test_link(rounds=3)
    simulator.home_alarm = 9
    with pytest.raises(MachineError, match="no limit switch"):
        start(runner, planner.home())


def test_limit_switches_pressed_by_hand(machine, simulator):
    machine.status()
    for delay, pressed in ((0.05, "X"), (0.15, ""), (0.25, "Z"), (0.35, "")):
        threading.Timer(delay, lambda pressed=pressed: setattr(simulator, "switches", pressed)).start()
    result = machine.watch_limit_switches(0.6)
    assert result == {"working": ["X", "Z"], "never_pressed": ["Y"], "always_pressed": []}


def test_failed_homing_and_its_plan_mention_motor_power(machine, planner, runner, simulator):
    machine.test_link(rounds=3)
    simulator.home_alarm = 9
    plan = planner.home()
    assert "power switch is on" in str(plan.shown())
    with pytest.raises(MachineError, match="motors have no power"):
        start(runner, plan)


# A garbled USB line


def once(change, after=0):
    """Apply a change to one line only."""
    seen = []

    def alter(line):
        changed = change(line)
        if changed != line:
            seen.append(line)
            if len(seen) == after + 1:
                return changed
        return line

    return alter


@pytest.mark.parametrize(
    ("right", "wrong", "message"),
    [
        ("X20.000", "X90.000", "left the approved path"),
        ("X20.000", "Y20.000", "left the approved path"),
        ("F300", "F700", "faster than approved"),
        ("X20.000", "X10.000", "was sent to"),
        ("$J=", "$j_", "rejected"),
    ],
)
def test_a_garbled_move_is_caught(homed, runner, simulator, right, wrong, message):
    simulator.speed = 10
    simulator.alter_command = lambda command: command.replace(right, wrong)
    with pytest.raises(MachineError, match=message):
        start(runner, homed.move_to(20, 0))
    assert max(simulator.position.values()) < 45
    assert simulator.state == "Idle"


def test_one_garbled_report_does_not_end_a_good_move(homed, runner, simulator):
    simulator.speed = 10
    plan = homed.move_to(20, 0)
    for change in (("<Jog|MPos:", "<Jog|MPos:9"), ("<Jog|MPos", "<Jog|MPxs"), ("<Jog|", "<J#g|"), ("FS:300", "FS:3000")):
        simulator.alter_report = once(lambda line, change=change: line.replace(*change), after=3)
        assert start(runner, plan)["finished"]
        start(runner, homed.move_to(0, 0))
        plan = homed.move_to(20, 0)


def test_reports_that_stay_garbled_stop_the_move(homed, runner, simulator):
    simulator.speed = 5
    simulator.alter_report = lambda line: line.replace("<Jog|MPos", "<Jog|MPxs")
    with pytest.raises(MachineError, match="stopped reporting"):
        start(runner, homed.move_to(140, 0))
    assert simulator.position["X"] < 100 and simulator.state == "Idle"


def test_an_unexpected_error_while_watching_still_stops_the_move(homed, machine, runner, simulator, monkeypatch):
    simulator.speed = 5
    monkeypatch.setattr(machine, "_problem", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        start(runner, homed.move_to(140, 0))
    assert simulator.position["X"] < 60 and simulator.state == "Idle"


def test_a_garbled_line_test_blocks_the_routine(homed, runner, simulator):
    plan = homed.move_to(20, 0)
    simulator.garbled = {8}
    with pytest.raises(MachineError, match="nothing was moved.*instead of"):
        start(runner, plan)
    assert not moves(simulator)


def test_a_garbled_setting_change_is_noticed(homed, runner, simulator):
    simulator.alter_command = lambda command: command.replace("$20=1", "$21=0")
    with pytest.raises(MachineError, match=r"Other settings changed.*\$21"):
        start(runner, homed.soft_limits(True))


def test_a_garbled_answer_is_asked_again(machine, simulator):
    machine.status()
    simulator.garbled = {1}
    assert machine.firmware()["info"]["OPT"] == "VMZ0L,35,254"


# Stopping


def test_stop_during_a_move_keeps_the_position(homed, machine, runner, simulator):
    simulator.speed = 5
    thread, outcome = in_background(lambda: start(runner, homed.move_to(140, 100)))
    wait_for(lambda: simulator.position["X"] > 5)
    assert machine.status()["during_a_move"]
    assert machine.stop() == "Stop sent to the machine."
    thread.join(5)
    assert isinstance(outcome["error"], Stopped)
    stopped_at = dict(simulator.position)
    time.sleep(0.1)
    assert simulator.position == stopped_at and stopped_at["X"] < 100
    assert b"\x18" not in simulator.received
    # A new approval may move it again without homing.
    simulator.speed = 200
    start(runner, homed.move_to(10, 10))


@pytest.mark.parametrize("routine", ["home", "probe"])
def test_stop_during_homing_or_probing_resets(homed, machine, runner, simulator, routine):
    if routine == "home":
        start(runner, homed.move_to(140, 100))
        plan = homed.home()
    else:
        probe_ready(machine, simulator)
        plan = homed.probe(10, 25)
    simulator.speed = 5
    thread, outcome = in_background(lambda: start(runner, plan))
    wait_for(lambda: simulator.state in ("Home", "Run"))
    machine.stop()
    thread.join(5)
    assert isinstance(outcome["error"], MachineError)
    assert b"\x18" in simulator.received
    assert simulator.state in ("Alarm", "Idle")
    with pytest.raises(MachineError):
        homed.move_to(10, 10)


def test_stop_between_readings_ends_the_check(homed, machine, runner, simulator):
    result = start(runner, homed.distance("X", 100))
    machine.stop()
    simulator.commands.clear()
    with pytest.raises(Stopped):
        runner.reading(20.0, result["next_moves"])
    assert not moves(simulator)
    with pytest.raises(MachineError, match="No routine is waiting"):
        runner.next_moves()


def test_two_routines_cannot_run_together(homed, runner, simulator):
    simulator.speed = 5
    second = homed.move_to(0, 100)
    thread, outcome = in_background(lambda: start(runner, homed.move_to(100, 0)))
    wait_for(lambda: simulator.position["X"] > 5)
    with pytest.raises(MachineError, match="Another routine"):
        start(runner, second)
    simulator.speed = 200
    thread.join(5)
    assert outcome["result"]["finished"]


def test_stop_ends_a_job_started_elsewhere(machine, simulator):
    machine.status()
    simulator.state = "Run"
    threading.Timer(0.05, lambda: setattr(simulator, "state", "Idle")).start()
    assert "reset" in machine.stop()
    assert b"\x18" in simulator.received
