"""Parsing for the GRBL 1.1 text protocol. No I/O happens here."""

import re
from typing import Any

SETTING_NAMES = {
    "0": "Step pulse time (microseconds)",
    "1": "Step idle delay (milliseconds)",
    "2": "Step pulse invert mask",
    "3": "Step direction invert mask",
    "4": "Invert step enable pin",
    "5": "Invert limit pins",
    "6": "Invert probe pin",
    "10": "Status report options mask",
    "11": "Junction deviation (mm)",
    "12": "Arc tolerance (mm)",
    "13": "Report in inches",
    "20": "Soft limits enable",
    "21": "Hard limits enable",
    "22": "Homing cycle enable",
    "23": "Homing direction invert mask",
    "24": "Homing locate feed rate (mm/min)",
    "25": "Homing search seek rate (mm/min)",
    "26": "Homing switch debounce delay (milliseconds)",
    "27": "Homing switch pull-off distance (mm)",
    "30": "Maximum spindle speed (RPM)",
    "31": "Minimum spindle speed (RPM)",
    "32": "Laser mode enable",
}
for _base, _label in (
    (100, "steps per mm"),
    (110, "maximum rate (mm/min)"),
    (120, "acceleration (mm/sec^2)"),
    (130, "maximum travel (mm)"),
):
    for _offset, _axis in enumerate("XYZA"):
        SETTING_NAMES[str(_base + _offset)] = f"{_axis}-axis {_label}"

ALARMS = {
    1: "Hard limit triggered. Position is probably lost, so home the machine again.",
    2: "A move would have gone past the machine's travel limits.",
    3: "Reset while moving. Position is probably lost, so home the machine again.",
    4: "Probe was not in the expected state before probing started.",
    5: "Probe did not make contact within its search distance.",
    6: "Homing failed: it was reset part way through.",
    7: "Homing failed: the safety door was opened.",
    8: "Homing failed: pull-off did not clear the limit switch.",
    9: "Homing failed: no limit switch was found within the search distance. If nothing moved, the motors have no "
    "power: check the power adapter, the power switch and the emergency stop. The controller can't tell.",
}

ERRORS = {
    1: "The command did not start with a letter GRBL expects.",
    2: "A number was missing or badly written. Some firmware also answers this to a command it does not know.",
    3: "The command was not recognised or is not supported.",
    5: "Homing is not enabled in the settings.",
    7: "Reading saved settings failed, so defaults were restored.",
    8: "This can only be read while the machine is idle.",
    9: "Commands are locked out by an alarm.",
}

_STATUS = re.compile(r"^<([^|>]+)(?:\|([^>]*))?>$")
_SETTING = re.compile(r"^\$(\w+)=([^\s(]*)")
_BRACKET = re.compile(r"^\[([A-Za-z0-9]+):(.*)\]$")
_CODE = re.compile(r"^(ALARM|error):(\d+)$")


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _axes(text: str) -> dict[str, float] | None:
    values = [_number(part) for part in text.split(",")]
    if any(value is None for value in values):
        return None
    return dict(zip("XYZABC", values, strict=False))  # type: ignore[arg-type]


def parse_status(line: str) -> dict[str, Any] | None:
    """Parse a `<Idle|MPos:...|FS:...>` report, or return None if it is not one."""
    match = _STATUS.match(line)
    if not match:
        return None
    state, _, substate = match[1].partition(":")
    report: dict[str, Any] = {"state": state, "raw": line}
    if substate:
        report["substate"] = substate
    for field in (match[2] or "").split("|"):
        key, _, value = field.partition(":")
        numbers = [_number(part) for part in value.split(",")]
        if key == "MPos":
            report["machine_position"] = _axes(value)
        elif key == "WPos":
            report["work_position"] = _axes(value)
        elif key == "WCO":
            report["work_offset"] = _axes(value)
        elif key == "FS" and len(numbers) == 2:
            report["feed_rate"], report["spindle_speed"] = numbers
        elif key == "F":
            report["feed_rate"] = numbers[0]
        elif key == "Pn":
            report["active_input_pins"] = value
        elif key == "Ov" and len(numbers) == 3:
            report["override_percent"] = dict(zip(("feed", "rapid", "spindle"), numbers, strict=True))
        elif key == "A":
            report["accessories_on"] = value
    return report


def fill_positions(report: dict[str, Any], offset: dict[str, float] | None) -> None:
    """GRBL reports one position plus an occasional offset. Work out the other position."""
    machine, work = report.get("machine_position"), report.get("work_position")
    if not offset:
        return
    if machine and not work:
        report["work_position"] = {a: round(v - offset.get(a, 0.0), 4) for a, v in machine.items()}
    elif work and not machine:
        report["machine_position"] = {a: round(v + offset.get(a, 0.0), 4) for a, v in work.items()}


def parse_settings(lines: list[str]) -> list[dict[str, Any]]:
    """Parse `$$` output. Settings this server has no name for are kept, without a name."""
    settings = []
    for line in lines:
        match = _SETTING.match(line)
        if match:
            settings.append(
                {"setting": f"${match[1]}", "value": match[2], "name": SETTING_NAMES.get(match[1])}
            )
    return settings


def parse_bracketed(lines: list[str]) -> dict[str, str]:
    """Parse `[KEY:value]` lines, as sent for `$I`, `$G` and `$#`."""
    return {match[1]: match[2] for line in lines if (match := _BRACKET.match(line))}


def parse_code(line: str) -> tuple[str, int, str] | None:
    """Parse `ALARM:n` or `error:n` into (kind, code, meaning)."""
    match = _CODE.match(line)
    if not match:
        return None
    kind, code = match[1].lower(), int(match[2])
    table = ALARMS if kind == "alarm" else ERRORS
    return kind, code, table.get(code, "See SainSmart's GRBL code list for the meaning.")
