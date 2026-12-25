import pytest

from cubiko_mcp.config import MachineConfig
from cubiko_mcp.machine import Machine
from cubiko_mcp.routines import Planner, Runner
from cubiko_mcp.simulator import Simulator


@pytest.fixture
def simulator():
    with Simulator().start() as sim:
        yield sim
        sim.shutdown()


@pytest.fixture
def machine(simulator):
    machine = Machine(MachineConfig(simulator.device, 115200), timeout=0.5, settle=0.2, poll=0.01)
    yield machine
    machine.close()


@pytest.fixture
def runner(machine, tmp_path):
    runner = Runner(machine, tmp_path, lambda: {"file": "backup"})
    runner.approval_tested = True
    return runner


@pytest.fixture
def planner(machine, runner):
    return Planner(machine, runner)


@pytest.fixture
def homed(machine, simulator, planner, runner):
    """A machine that has been homed and has passed its first small moves."""
    machine.test_link(rounds=6)
    runner.run(runner.propose(planner.home()))
    runner.run(runner.propose(planner.test_movement()))
    simulator.commands.clear()
    return planner
