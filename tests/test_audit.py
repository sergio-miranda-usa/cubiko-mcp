import json
import time

import pytest

from cubiko_mcp import cli
from cubiko_mcp.audit import AuditLog, files, read, verify


@pytest.fixture
def folder(tmp_path):
    return tmp_path / "audit"


def fill(folder, *events):
    log = AuditLog(folder)
    for event in events:
        log.record(event)
    log.close()


def test_records_continue_across_restarts(folder):
    fill(folder, "a", "b")
    fill(folder, "c")
    assert [(entry["seq"], entry["event"]) for entry in read(folder)] == [(1, "a"), (2, "b"), (3, "c")]
    assert len(files(folder)) == 2
    assert verify(folder) | {"last_fingerprint": ""} == {"intact": True, "records": 3, "last_fingerprint": "", "problems": []}


@pytest.mark.parametrize(
    "tamper",
    [
        lambda lines: [lines[0].replace(b'"a"', b'"x"'), *lines[1:]],
        lambda lines: [lines[0], *lines[2:]],
        lambda lines: lines[1:],
        lambda lines: [lines[0], lines[0], *lines[1:]],
        lambda lines: [lines[0], b"garbage", *lines[1:]],
    ],
)
def test_changes_are_noticed(folder, tamper):
    fill(folder, "a", "b", "c")
    path = files(folder)[0]
    path.write_bytes(b"\n".join(tamper(path.read_bytes().split(b"\n"))))
    assert not verify(folder)["intact"]


def test_a_missing_file_is_noticed(folder):
    for event in "abc":
        fill(folder, event)
    files(folder)[1].unlink()
    assert not verify(folder)["intact"]


def test_a_power_cut_while_writing(folder):
    fill(folder, "a", "b")
    with files(folder)[0].open("ab") as file:
        file.write(b'{"seq": 3, "ti')
    fill(folder, "c")
    assert verify(folder)["intact"]
    assert [entry["seq"] for entry in read(folder)] == [1, 2, 3]


def test_a_disk_that_fails_and_recovers(folder, monkeypatch):
    log = AuditLog(folder)
    real = AuditLog._write.__globals__["os"].fsync
    broken = True

    def fsync(handle):
        if broken:
            raise OSError("No space left on device")
        real(handle)

    monkeypatch.setattr("cubiko_mcp.audit.os.fsync", fsync)
    log.record("a")
    deadline = time.monotonic() + 3
    while not log.problem and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "No space" in log.problem
    broken = False
    log.record("b")
    log.close()
    assert log.problem is None
    assert [entry["event"] for entry in read(folder)] == ["a", "b"] and verify(folder)["intact"]


def test_what_is_logged_of_the_machine(folder, machine, simulator):
    log = AuditLog(folder)
    machine.observer = log.machine_line
    machine.test_link(rounds=30)
    machine.status()
    machine.modes()
    simulator.position = {"X": 1.0, "Y": 0.0, "Z": 0.0}
    machine.status()
    log.close()
    texts = [(entry["event"], entry.get("text", "")) for entry in read(folder)]
    assert ("machine_note", "Connection test: 60 questions, 0 faults.") in texts
    # The questions of the test are left out, so $G was logged once when connecting and twice for modes().
    assert texts.count(("machine_sent", "$G")) == 3
    assert not any(text == "?" for _, text in texts)
    assert sum(event == "machine_status" for event, _ in texts) == 1  # nothing but the position changed


def test_long_arguments_are_logged_as_a_fingerprint(folder):
    log = AuditLog(folder)
    call = log.call_started("save_job", {"name": "a.nc", "gcode": "G0 X1\n" * 1000}, "claude-code 2")
    log.call_ended(call, None)
    log.close()
    called, ended = read(folder)
    assert called["arguments"]["name"] == "a.nc" and called["arguments"]["gcode"]["characters"] == 6000
    assert ended["ok"] and ended["call"] == called["call"]


def test_the_log_command(folder, monkeypatch, capsys):
    fill(folder, "server_started")
    monkeypatch.setattr("sys.argv", ["cubiko-mcp", "log", "--dir", str(folder)])
    cli.main()
    assert "server_started" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["cubiko-mcp", "log", "--dir", str(folder), "--verify"])
    with pytest.raises(SystemExit) as ended:
        cli.main()
    assert ended.value.code == 0 and json.loads(capsys.readouterr().out)["intact"]
