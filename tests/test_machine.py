import os
import threading
import tty

import pytest

from cubiko_mcp import cli
from cubiko_mcp.config import MachineConfig
from cubiko_mcp.machine import CommandRejected, Machine, MachineError, Query


def test_reads_everything(machine):
    status = machine.status()
    assert status["state"] == "Idle"
    assert status["work_position"] == {"X": 0.0, "Y": 0.0, "Z": 0.0, "A": 0.0}
    # The next report has no offset in it, so the remembered one is used.
    assert machine.status()["work_position"] == status["work_position"]
    assert {"$100", "$130"} <= {s["setting"] for s in machine.settings()}
    assert "G21" in machine.modes()["active_modes"]
    assert "G54" in machine.offsets()["offsets"]
    firmware = machine.firmware()
    assert firmware["info"]["VER"].startswith("SIMULATOR")
    assert firmware["controller_reset_when_connected"] is True


def test_only_known_queries_reach_the_machine(machine, simulator):
    machine.status(), machine.settings(), machine.firmware(), machine.modes(), machine.offsets()
    sent = bytes(simulator.received).replace(b"?", b"").split(b"\n")
    assert set(sent) == {b"$$", b"$I", b"$G", b"$#", b""}


def test_the_query_list_has_not_grown():
    # Queries are sent without approval, so each one must be read-only.
    assert {q.value for q in Query} == {b"?", b"$$\n", b"$I\n", b"$G\n", b"$#\n"}


@pytest.mark.parametrize("command", [b"$H\n", b"$X\n", b"$J=G91X1F100\n", b"$100=1\n", b"\x18", "G0 X1"])
def test_anything_else_is_refused(machine, simulator, command):
    machine.status()
    simulator.received.clear()
    with pytest.raises(TypeError):
        machine._send(command)
    assert not simulator.received


def test_running_job_only_gets_a_status_query(machine, simulator):
    simulator.state = "Run"
    assert machine.status()["state"] == "Run"
    with pytest.raises(MachineError, match="state Run"):
        machine.settings()
    assert set(simulator.received) == set(b"?")


def test_alarm_is_explained_and_settings_still_readable(machine, simulator):
    simulator.state, simulator.alarm = "Alarm", 1
    assert machine.status()["last_alarm"]["code"] == 1
    assert machine.settings()


def test_silent_machine_then_recovery(machine, simulator):
    simulator.silent = True
    with pytest.raises(MachineError, match="No answer"):
        machine.status()
    simulator.silent = False
    assert machine.status()["state"] == "Idle"


def test_rejected_command_is_named_and_others_still_work(machine, simulator):
    simulator.rejected = {"$I"}
    with pytest.raises(CommandRejected, match=r"rejected \$I with error 2"):
        machine.firmware()
    assert machine.settings()
    assert "< error:2" in machine.transcript


def test_leftover_bytes_only_spoil_a_throwaway_command(machine, simulator):
    simulator.leftover = b"X"
    result = machine.test_link(rounds=6)
    assert result["passed"] and "rejected $G" in result["first_command_after_connecting"]
    assert machine.firmware()["info"]
    assert list(machine.transcript).count("> $I") == 4  # two in the test, then answered and confirmed


def test_a_later_rejection_fails_the_connection_test(machine, simulator):
    assert "first_command_after_connecting" not in machine.test_link(rounds=3)
    simulator.rejected = {"$G"}
    result = machine.test_link(rounds=3)
    assert not result["passed"] and result["faults"][0].startswith("Round 1: The machine rejected $G")


def test_check_prints_everything_it_could_read(simulator, monkeypatch, capsys):
    simulator.rejected = {"$I"}
    monkeypatch.setenv("CUBIKO_DEVICE", simulator.device)
    with pytest.raises(SystemExit, match="could not read: firmware"):
        cli._check()
    output = capsys.readouterr().out
    assert "firmware: FAILED: The machine rejected $I" in output
    assert "offsets: {" in output and "< $130=152.000" in output


def test_missing_device():
    with pytest.raises(MachineError, match="could not open"):
        Machine(MachineConfig("/dev/does-not-exist", 115200)).status()


def test_real_serial_device_path():
    """The USB code path, using a pseudo-terminal in place of the CH340 port."""
    controller, device = os.openpty()
    tty.setraw(controller), tty.setraw(device)

    def answer():
        try:
            while data := os.read(controller, 64):
                for _ in range(data.count(b"?")):
                    os.write(controller, b"<Idle|MPos:0.000,0.000,0.000,0.000|FS:0,0>\r\n")
        except OSError:
            pass

    threading.Thread(target=answer, daemon=True).start()
    machine = Machine(MachineConfig(os.ttyname(device), 115200), timeout=1, settle=0.1)
    try:
        assert machine.status()["state"] == "Idle"
        assert machine._reset_on_connect is False
    finally:
        machine.close()
        os.close(device), os.close(controller)
