"""Where the machine may go, and how fast. No I/O happens here."""

from dataclasses import dataclass

# SainSmart's manual gives a work area of 145 x 110 x 40 mm.
MANUAL_TRAVEL = {"X": 145.0, "Y": 110.0, "Z": 40.0}
XY_FEED = 300  # mm/min
Z_FEED = 100
SAFE_Z = 0.0  # the homed height, at the top
END_MARGIN = 1.0


class LimitError(ValueError):
    """A move or the machine's setup is outside what this server allows."""


@dataclass(frozen=True)
class Envelope:
    """The allowed range of each axis, in machine coordinates."""

    low: dict[str, float]
    high: dict[str, float]

    def check(self, position: dict[str, float]) -> None:
        for axis, value in position.items():
            # Homing can leave an axis a few microns to either side of zero.
            if not self.low[axis] - 0.05 <= value <= self.high[axis] + 0.05:
                raise LimitError(
                    f"{axis}{value:g} is outside the allowed range of {self.low[axis]:g} to {self.high[axis]:g} mm."
                )


def envelope_from_settings(settings: dict[str, str], build_options: str) -> Envelope:
    """Work out the travel range after homing, or refuse a machine that is not set up as expected."""
    codes = build_options.split(",")[0]
    if "Z" not in codes or "C" in codes:
        raise LimitError(f"This firmware's build options ({build_options}) don't put zero at the homed corner.")
    try:
        if settings["$22"] != "1" or settings["$21"] != "1":
            raise LimitError("Homing ($22) and limit switches ($21) must both be on.")
        if settings["$13"] != "0":
            raise LimitError("The machine reports in inches ($13). Millimetres are needed.")
        directions = int(settings["$23"])
        travel = {axis: float(settings[f"$13{index}"]) for index, axis in enumerate("XYZ")}
    except KeyError as error:
        raise LimitError(f"The machine did not report setting {error}.") from None
    if directions & 0b111 != 0b011:
        raise LimitError(f"Homing directions ($23={directions}) are not the ones this server was built for (3).")
    size = {axis: min(MANUAL_TRAVEL[axis], travel[axis] - END_MARGIN) for axis in "XYZ"}
    return Envelope(low={"X": 0.0, "Y": 0.0, "Z": -size["Z"]}, high={"X": size["X"], "Y": size["Y"], "Z": SAFE_Z})
