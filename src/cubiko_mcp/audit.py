"""The audit log: who asked for what, what was sent to the Cubiko, and what it answered.

One JSON object per line. Every record holds the SHA-256 of the line before it, also
across files, so `verify` notices a changed, removed or inserted line. Someone who can
write to the files could still rebuild the whole chain, so it is evidence and not proof.

Records are written by a thread of their own. A slow or full disk must never hold up
the code that watches a moving machine.
"""

import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
from collections import deque
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

from . import grbl

log = logging.getLogger(__name__)

LONGEST_TEXT = 2000  # longer arguments are logged as a fingerprint
LARGEST_FILE = 20_000_000
STATUS_INTERVAL = 10.0  # seconds between logged positions during a move
FILE_NAME = re.compile(r"audit-(\d{6})-\d{8}\.jsonl")
START = "0" * 64


def files(directory: Path) -> list[Path]:
    # Numbered, because a Pi without a network can start with a wrong date.
    return sorted(path for path in directory.glob("audit-*.jsonl") if FILE_NAME.fullmatch(path.name))


class AuditLog:
    def __init__(self, directory: Path) -> None:
        self.problem: str | None = None  # why nothing can be written, if so
        self.lines: deque[dict[str, Any]] = deque(maxlen=300)  # recent machine traffic, for the screen
        self.calls: deque[dict[str, Any]] = deque(maxlen=50)  # recent tool calls, for the screen
        self.clients: dict[str, str] = {}  # client and when it was last heard
        self.call_count = 0
        self.error_count = 0
        self._directory = directory
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=100_000)
        self._lost = 0
        self._quiet = False
        self._last_status: tuple[Any, ...] = ()
        self._status_at = 0.0
        self._last_refusal = 0.0
        self._file: BinaryIO | None = None
        self._day = ""
        self._sequence, self._previous = 0, START
        self._number: int | None = None
        try:
            self._resume()
            self._open()
        except OSError as error:
            self._failed(error)
        self._writer = threading.Thread(target=self._write_all, daemon=True, name="audit")
        self._writer.start()

    def record(self, event: str, **data: Any) -> None:
        """Log something. Never waits for the disk and never raises."""
        entry = {"time": _now(), "event": event, **data}
        try:
            self._queue.put_nowait(entry)
        except queue.Full:
            self._lost += 1

    def close(self) -> None:
        self._queue.put(None)
        self._writer.join(5)

    # What is logged

    def machine_line(self, kind: str, text: str) -> None:
        """Called for every line sent to or received from the machine, and for notes about the connection."""
        if kind == "quiet":
            # A connection test sends hundreds of questions. Only its result is logged.
            self._quiet = text == "on"
            return
        if kind == "sent" and text == "?":
            return
        if kind == "received":
            if not text:
                return
            status = grbl.parse_status(text)
            if status:
                kind = "status"
                seen = (status["state"], status.get("active_input_pins"))
                moving = status["state"] != "Idle"
                if seen == self._last_status and not (moving and time.monotonic() - self._status_at > STATUS_INTERVAL):
                    return
                self._last_status, self._status_at = seen, time.monotonic()
        if self._quiet and kind in ("sent", "received") and not text.startswith(("ALARM", "Grbl", "[MSG", "stop byte")):
            return
        self.lines.append({"time": _now(), "kind": kind, "text": text})
        self.record(f"machine_{kind}", text=text)

    def call_started(self, tool: str, arguments: dict[str, Any], client: str) -> dict[str, Any]:
        self.call_count += 1
        number = self.call_count
        self.clients[client] = _now()
        if len(self.clients) > 20:
            self.clients.pop(min(self.clients, key=self.clients.__getitem__))
        call = {"time": _now(), "tool": tool, "client": client, "state": "running", "began": time.monotonic(), "call": number}
        self.calls.append(call)
        self.record("tool_called", call=number, tool=tool, client=client, arguments=_shortened(arguments))
        return call

    def call_ended(self, call: dict[str, Any], error: str | None) -> None:
        seconds = round(time.monotonic() - call["began"], 2)
        call.update(state="error" if error else "ok", seconds=seconds)
        outcome: dict[str, Any] = {"ok": error is None}
        if error:
            self.error_count += 1
            call["error"] = outcome["error"] = error[:LONGEST_TEXT]
        self.record("tool_ended", call=call["call"], tool=call["tool"], seconds=seconds, **outcome)

    def request_refused(self, reason: str) -> None:
        if time.monotonic() - self._last_refusal > 5:  # someone guessing must not fill the disk
            self._last_refusal = time.monotonic()
            self.record("request_refused", reason=reason)

    # Everything below runs in the writer thread, or before it starts.

    def _resume(self) -> None:
        """Continue the numbering and the chain of the last file."""
        self._directory.mkdir(parents=True, exist_ok=True)
        self._number = 0
        for path in reversed(files(self._directory)):
            self._number = self._number or int(path.name[6:12])
            # A power cut can leave half a line at the end. It stays, and the chain goes on from the line before.
            whole = [line for line in path.read_bytes().split(b"\n")[:-1] if _parsed(line)]
            if whole:
                self._sequence, self._previous = _parsed(whole[-1])["seq"], _digest(whole[-1])
                return

    def _open(self) -> None:
        if self._number is None:
            self._resume()
        assert self._number is not None
        self._day = _now()[:10]
        path = self._directory / f"audit-{self._number + 1:06}-{self._day.replace('-', '')}.jsonl"
        self._file = path.open("xb", buffering=0)
        self._number += 1

    def _write_all(self) -> None:
        batch: list[dict[str, Any]] = []
        ending = False
        while not (ending and not batch):
            if not batch:
                entry = self._queue.get()
                batch = [entry] if entry else []
                ending = entry is None
            while len(batch) < 1000 and not ending and not self._queue.empty():
                entry = self._queue.get()
                if entry is None:
                    ending = True
                else:
                    batch.append(entry)
            if not batch:
                continue
            try:
                self._write(batch)
            except OSError as error:
                self._failed(error)
                if ending:
                    return
                time.sleep(1)
                continue
            batch = []
            self.problem = None
            if not ending:
                time.sleep(0.2)  # gather a few records, which is kinder to an SD card
        if self._file:
            self._file.close()

    def _write(self, batch: list[dict[str, Any]]) -> None:
        if self._file is None or self._day != _now()[:10] or self._file.tell() > LARGEST_FILE:
            if self._file:
                self._file.close()
                self._file = None
            self._open()
        assert self._file is not None
        if self._lost:
            batch.append({"time": _now(), "event": "records_lost", "count": self._lost})
            self._lost = 0
        sequence, previous, data = self._sequence, self._previous, b""
        for entry in batch:
            sequence += 1
            line = json.dumps({"seq": sequence, **entry, "prev": previous}, default=str).encode()
            previous = _digest(line)
            data += line + b"\n"
        good = self._file.tell()
        try:
            written = self._file.write(data)
            if written != len(data):
                raise OSError("the disk is full")
            os.fsync(self._file.fileno())
        except OSError:
            # Take back a half-written batch, so that it can be written again.
            self._file.seek(good)
            self._file.truncate(good)
            raise
        self._sequence, self._previous = sequence, previous

    def _failed(self, error: OSError) -> None:
        if self.problem is None:
            log.error("The audit log can't be written: %s", error)
        self.problem = str(error)


def verify(directory: Path) -> dict[str, Any]:
    """Check that no record was changed, removed or inserted."""
    problems: list[str] = []
    count, sequence, previous, number = 0, None, START, None
    for path in files(directory):
        this = int(path.name[6:12])
        if number is not None and this != number + 1:
            problems.append(f"A file is missing before {path.name}")
        number = this
        lines = path.read_bytes().split(b"\n")
        ending = lines.pop()  # empty, unless the power was cut while writing
        for line in lines:
            entry = _parsed(line)
            if not entry:
                problems.append(f"{path.name}: a line can't be read after record {sequence}")
                continue
            if sequence is None and entry["seq"] != 1:
                problems.append(f"The log starts at record {entry['seq']}. Earlier files are missing")
            elif entry["prev"] != previous or (sequence is not None and entry["seq"] != sequence + 1):
                problems.append(f"{path.name}: record {entry['seq']} does not follow the one before it")
            count, sequence, previous = count + 1, entry["seq"], _digest(line)
        if ending:
            log.info("%s ends in a half-written line, as after a power cut", path.name)
    return {"intact": not problems, "records": count, "last_fingerprint": previous, "problems": problems[:20]}


def read(directory: Path) -> Iterator[dict[str, Any]]:
    for path in files(directory):
        for line in path.read_bytes().split(b"\n"):
            entry = _parsed(line)
            if entry:
                yield entry


def as_text(entry: dict[str, Any]) -> str:
    rest = {key: value for key, value in entry.items() if key not in ("seq", "time", "event", "prev")}
    shown = rest["text"] if set(rest) == {"text"} else json.dumps(rest) if rest else ""
    return f"{entry['seq']:>7}  {entry['time']}  {entry['event']:<17} {shown}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _digest(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest()


def _parsed(line: bytes) -> dict[str, Any]:
    try:
        entry = json.loads(line)
    except ValueError:
        return {}
    return entry if isinstance(entry, dict) and "seq" in entry and "prev" in entry else {}


def _shortened(value: Any) -> Any:
    if isinstance(value, str) and len(value) > LONGEST_TEXT:
        return {"characters": len(value), "sha256": hashlib.sha256(value.encode()).hexdigest()}
    if isinstance(value, dict):
        return {key: _shortened(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shortened(item) for item in value]
    return value
