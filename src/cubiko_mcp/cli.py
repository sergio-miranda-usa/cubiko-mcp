"""Command line entry point."""

import argparse
import json
import sys
from pathlib import Path

from serial.tools import list_ports

from .config import ConfigError, load_machine, load_server
from .machine import Machine, MachineError
from .server import serve
from .simulator import Simulator


def _ports() -> None:
    by_id = {link.resolve(): link for link in Path("/dev/serial/by-id").glob("*")}
    ports = list_ports.comports()
    if not ports:
        print("No serial devices found. Check the USB cable and that the Cubiko is on.")
    for port in ports:
        print(f"{by_id.get(Path(port.device).resolve(), port.device)}  ({port.description})")


def _check() -> None:
    machine = Machine(load_machine())
    reads = {
        "status": machine.status,
        "firmware": machine.firmware,
        "settings": machine.settings,
        "active modes": machine.modes,
        "offsets": machine.offsets,
    }
    failed = []
    try:
        # One rejected command must not hide the answers to the others.
        for name, read in reads.items():
            try:
                result = json.dumps(read())
            except MachineError as error:
                failed.append(name)
                result = f"FAILED: {error}"
            print(f"{name}: {result}", flush=True)
    finally:
        machine.close()
        print("\nRaw traffic (> sent, < received):")
        print("\n".join(machine.transcript))
    if failed:
        sys.exit(f"\ncubiko-mcp: could not read: {', '.join(failed)}. Everything else worked.")


def _simulate(port: int) -> None:
    with Simulator(port) as simulator:
        print(f"Simulated Cubiko ready. Set CUBIKO_DEVICE={simulator.device}", flush=True)
        simulator.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(prog="cubiko-mcp", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the MCP server")
    commands.add_parser("ports", help="list serial devices, without opening them")
    commands.add_parser("check", help="connect once, print status, firmware and settings, then disconnect")
    simulate = commands.add_parser("simulate", help="run a pretend Cubiko for testing")
    simulate.add_argument("--port", type=int, default=9999)
    args = parser.parse_args()
    try:
        if args.command == "serve":
            serve(load_server())
        elif args.command == "ports":
            _ports()
        elif args.command == "check":
            _check()
        else:
            _simulate(args.port)
    except (ConfigError, MachineError) as error:
        sys.exit(f"cubiko-mcp: {error}")
    except KeyboardInterrupt:
        pass
