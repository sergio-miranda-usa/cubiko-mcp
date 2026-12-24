"""A pretend Cubiko on a local TCP port, for trying the server without a machine.

The replies follow GRBL 1.1. The setting values are made up for testing: they are
not the Cubiko's real settings.
"""

import socketserver
import threading

BANNER = b"\r\nGrbl 1.1f ['$' for help]\r\n"
SETTINGS = {
    "0": "10", "1": "25", "10": "1", "13": "0", "20": "0", "21": "1", "22": "1", "30": "10000", "32": "0",
    "100": "800.000", "101": "800.000", "102": "800.000", "103": "100.000",
    "110": "2000.000", "111": "2000.000", "112": "800.000",
    "130": "145.000", "131": "110.000", "132": "40.000",
}  # fmt: skip


class Simulator(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.state = "Idle"
        self.alarm: int | None = None
        self.silent = False
        self.rejected: set[str] = set()
        self.leftover = b""
        self.received = bytearray()
        self.reports = 0

    @property
    def device(self) -> str:
        return f"socket://127.0.0.1:{self.server_address[1]}"

    def start(self) -> "Simulator":
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()
        return self

    def report(self) -> bytes:
        # Real GRBL only includes the work offset now and then.
        self.reports += 1
        extra = "|WCO:-100.000,-80.000,-20.000,0.000" if self.reports % 10 == 1 else ""
        return f"<{self.state}|MPos:-90.000,-75.000,-5.000,0.000|FS:0,0{extra}>\r\n".encode()

    def reply(self, command: str) -> bytes:
        if self.state not in ("Idle", "Alarm"):
            return b"error:8\r\n"
        if command in self.rejected:
            return b"error:2\r\n"
        if command == "$$":
            lines = [f"${key}={value}" for key, value in SETTINGS.items()]
        elif command == "$I":
            lines = ["[VER:SIMULATOR.1.1f:]", "[OPT:V,15,128]"]
        elif command == "$G":
            lines = ["[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]"]
        elif command == "$#":
            lines = ["[G54:-100.000,-80.000,-20.000,0.000]", "[TLO:0.000]", "[PRB:0.000,0.000,0.000,0.000:0]"]
        else:
            return b"error:3\r\n"
        return "".join(f"{line}\r\n" for line in [*lines, "ok"]).encode()


class _Handler(socketserver.BaseRequestHandler):
    server: Simulator

    def handle(self) -> None:
        self.request.sendall(BANNER)
        if self.server.alarm is not None:
            self.request.sendall(f"ALARM:{self.server.alarm}\r\n".encode())
        line = self.server.leftover
        while data := self.request.recv(256):
            self.server.received += data
            if self.server.silent:
                continue
            for value in data:
                byte = bytes([value])
                if byte == b"?":
                    self.request.sendall(self.server.report())
                elif byte == b"\n":
                    self.request.sendall(self.server.reply(line.decode("ascii", "replace").strip()))
                    line = b""
                else:
                    line += byte
