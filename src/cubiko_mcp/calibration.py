"""The MCP tools for calibration.

The `plan_` tools work out what a routine would do and move nothing. `run_plan` and
`enter_reading` are the only tools that move the machine or change a setting. They
are marked `requiresUserInteraction`, which makes Claude Code show its approval
prompt on every call, in every permission mode, also over Remote Control. The prompt
shows a tool's arguments, so the steps are passed as arguments, and the server
refuses them unless they match its own plan word for word.

The prompt is the client's job. A client that ignores the marking could skip it, so
clients other than a recent Claude Code are refused.
"""

import re
from collections.abc import Callable
from typing import Annotated, Any, Literal

import anyio
import anyio.to_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from .machine import Machine, MachineError
from .routines import Plan, Planner, Runner

CHECK = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
STOP = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
ACT = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
ASK_USER = {"anthropic/requiresUserInteraction": True}
OLDEST_CLAUDE_CODE = (2, 1, 246)  # from here on the prompt never offers "don't ask again"

Axis = Literal["X", "Y", "Z"]


def read(action: Callable[[], Any]) -> Any:
    try:
        return action()
    except MachineError as error:
        raise ToolError(str(error)) from error


def check_client(name: str, version: str) -> None:
    """Refuse clients that are not known to ask the user."""
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    if name != "claude-code" or not match or tuple(map(int, match.groups())) < OLDEST_CLAUDE_CODE:
        oldest = ".".join(map(str, OLDEST_CLAUDE_CODE))
        raise ToolError(
            f"This client ({name} {version}) is not known to show the user an approval prompt, so nothing was done. "
            f"Use Claude Code {oldest} or later."
        )


def add_calibration_tools(mcp: MCPServer, machine: Machine, planner: Planner, runner: Runner) -> None:
    def propose(make: Callable[[], Plan]) -> dict[str, Any]:
        return read(lambda: runner.propose(make()))

    async def attended(ctx: Context, action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Run something that moves the machine, and stop the machine if the request is cancelled."""
        params = ctx.session.client_params
        client = params.client_info if params else None
        check_client(client.name if client else "unknown", client.version if client else "")
        try:
            return await anyio.to_thread.run_sync(lambda: read(action), abandon_on_cancel=True)
        except anyio.get_cancelled_exc_class():
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(machine.stop)
            raise

    # The only two tools that act

    @mcp.tool(annotations=ACT, meta=ASK_USER)
    async def run_plan(title: str, steps: list[str], notes: list[str], ctx: Context) -> dict[str, Any]:
        """Run the last plan made with a plan_ tool. Pass its title, steps and notes exactly as they came back: the user
        reads them in the approval prompt, and any difference is refused. First show the steps to the user in the chat.
        Each plan runs once. If the user says no, don't try again unless they ask."""
        return await attended(ctx, lambda: runner.run({"title": title, "steps": steps, "notes": notes}))

    @mcp.tool(annotations=ACT, meta=ASK_USER)
    async def enter_reading(
        reading_mm: Annotated[float, Field(ge=0, le=500)], next_moves: list[str], ctx: Context
    ) -> dict[str, Any]:
        """Give a check the caliper reading it is waiting for, and go on with its next moves. Ask the user for the
        reading and to take the caliper and their hands out. Never guess a reading. Pass next_moves exactly as they
        came back in the last result. The user confirms each one, because the machine moves right after."""
        return await attended(ctx, lambda: runner.reading(reading_mm, next_moves))

    # Stop and checks

    @mcp.tool(annotations=STOP)
    def stop() -> dict[str, str]:
        """Stop the machine now. Needs no approval. The physical emergency stop is still the only real stop."""
        return {"result": read(machine.stop)}

    @mcp.tool(annotations=CHECK)
    def test_connection() -> dict[str, Any]:
        """Send several hundred read-only questions and check every answer. Needed once before homing. Moves nothing."""
        return read(machine.test_link)

    @mcp.tool(annotations=CHECK)
    def check_probe_clip() -> dict[str, Any]:
        """Watch the probe input for up to 45 seconds. Before calling, ask the user to touch the clip to the tool
        and then take it off again. Needed within 10 minutes before planning a probe. Moves nothing."""
        return read(lambda: machine.watch_probe(45))

    @mcp.tool(annotations=CHECK)
    def check_limit_switches() -> dict[str, Any]:
        """Watch the X, Y and Z limit switches for up to 60 seconds. Before calling, ask the user to press and release
        one switch per axis by hand. Moves nothing. A press raises an alarm on the machine, which is expected and is
        cleared when homing starts. Use it when homing does not find a switch although the axis moved."""
        return read(lambda: machine.watch_limit_switches(60))

    # Plans. None of these moves the machine.

    @mcp.tool(annotations=CHECK)
    def plan_approval_test() -> dict[str, Any]:
        """Plan a harmless test of the approval prompt. Run it with run_plan before homing, then ask the user whether
        they saw a prompt and answered it. If they did not, stop: nothing may be moved from this session."""
        return propose(planner.approval_test)

    @mcp.tool(annotations=CHECK)
    def plan_homing() -> dict[str, Any]:
        """Plan homing all axes. Needed before any other movement, and again after an alarm, restart or reset."""
        return propose(planner.home)

    @mcp.tool(annotations=CHECK)
    def plan_movement_test() -> dict[str, Any]:
        """Plan moving each axis 5 mm and back, right after homing. Afterwards, ask the user whether each axis really
        moved that far."""
        return propose(planner.test_movement)

    @mcp.tool(annotations=CHECK)
    def plan_move(x: float, y: float) -> dict[str, Any]:
        """Plan raising Z to the top, then moving over a point, in mm from the homed corner. Use it to get above the
        probe plate."""
        return propose(lambda: planner.move_to(x, y))

    @mcp.tool(annotations=CHECK)
    def plan_distance_check(axis: Axis, distance_mm: Annotated[float, Field(ge=10, le=130)]) -> dict[str, Any]:
        """Plan checking that an axis moves the distance it should. It goes between two points three times and waits at
        each for the user to measure with a caliper, from any fixed part to the moving part. Longer distances give a
        better result: up to 130 mm for X, 100 for Y and 30 for Z."""
        return propose(lambda: planner.distance(axis, distance_mm))

    @mcp.tool(annotations=CHECK)
    def plan_backlash_check(axis: Axis) -> dict[str, Any]:
        """Plan measuring the slack in an axis, by reaching one point from both sides three times. The user measures
        with a caliper at each stop. It only reports a number."""
        return propose(lambda: planner.backlash(axis))

    @mcp.tool(annotations=CHECK)
    def plan_z_probe(
        plate_thickness_mm: Annotated[float, Field(ge=0, le=25)], max_depth_mm: Annotated[float, Field(ge=1, le=38)]
    ) -> dict[str, Any]:
        """Plan finding the top of the stock at the current X and Y with the probe clip, and setting the Z work zero
        there. Ask the user for the plate thickness, or use 0 when the tool touches metal stock directly. Set
        max_depth_mm just past where contact is expected. Run check_probe_clip first."""
        return propose(lambda: planner.probe(plate_thickness_mm, max_depth_mm))

    @mcp.tool(annotations=CHECK)
    def plan_surface_map(
        x_from: float,
        x_to: float,
        y_from: float,
        y_to: float,
        columns: Annotated[int, Field(ge=2, le=6)],
        rows: Annotated[int, Field(ge=2, le=6)],
    ) -> dict[str, Any]:
        """Plan measuring how flat a piece of metal stock is, at up to 12 points. The map is saved on the Pi and not
        applied to jobs. The stock must conduct and have the clip attached. Probe Z on the same stock first."""
        return propose(lambda: planner.surface_map((x_from, x_to), (y_from, y_to), columns, rows))

    @mcp.tool(annotations=CHECK)
    def plan_steps_correction(axis: Axis) -> dict[str, Any]:
        """Plan correcting an axis's steps per mm from its last distance check. The server works out the value, and
        refuses if the error is too small to measure or over 2%. Home again afterwards."""
        return propose(lambda: planner.steps_correction(axis))

    @mcp.tool(annotations=CHECK)
    def plan_soft_limits(enabled: bool) -> dict[str, Any]:
        """Plan turning the controller's own travel limits ($20) on or off. They are only right while the machine is
        homed, so tell the user to home before every job once they are on."""
        return propose(lambda: planner.soft_limits(enabled))

    @mcp.tool(annotations=CHECK)
    def plan_undo_setting() -> dict[str, Any]:
        """Plan putting back the old value of the last setting this server changed."""
        return propose(planner.undo)
