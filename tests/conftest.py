import pytest

from cubiko_mcp.config import MachineConfig
from cubiko_mcp.machine import Machine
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
