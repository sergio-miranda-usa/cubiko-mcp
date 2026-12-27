"""The MCP tools for calibration and jobs.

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

from . import jobs
from .audit import AuditLog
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


SAVE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


def add_acting_tools(
    mcp: MCPServer, machine: Machine, planner: Planner, runner: Runner, store: jobs.JobStore, audit: AuditLog
) -> None:
    job_planner = jobs.JobPlanner(machine, planner, runner, store)

    def propose(make: Callable[[], Plan]) -> dict[str, Any]:
        return read(lambda: runner.propose(make()))

    async def attended(ctx: Context, action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Run something that moves the machine, and stop the machine if the request is cancelled."""
        params = ctx.session.client_params
        client = params.client_info if params else None
        check_client(client.name if client else "unknown", client.version if client else "")
        if audit.problem:
            raise ToolError(f"Nothing was done, because the audit log can't be written: {audit.problem}")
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
        """Watch the probe input for up to 45 seconds. Needed within 10 minutes before planning a probe. Moves
        nothing. The cable's clip and its fork are the two ends of one circuit. With the fork on the bare metal being
        probed (such as the copper board), ask the user first to do one of these: touch the clip to the metal and take
        it away, or put the clip on the bit, bridge bit and metal with a metal tool and take the tool away."""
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
        there. The controller keeps that zero after it is switched off, so probe again after changing the bit or the
        stock. Ask the user for the plate thickness, or use 0 when the tool touches metal stock directly. Set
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
        homed, so the user must home before every job once they are on. On this machine the panel's own Probe ends in
        an alarm while they are on, so leave them off if the user probes from the panel."""
        return propose(lambda: planner.soft_limits(enabled))

    # Jobs

    @mcp.tool(annotations=SAVE)
    def save_job(name: str, gcode: str) -> dict[str, Any]:
        """Check a G-code job and save it on the Pi, such as square.nc. Moves nothing. For files
        over about 60 kB, such as reliefs, use import_job instead. Accepted: G0 to G3,
        G4, G17, G20, G21, G54, G90, G91, G94, F, S, M3, M5, M30, one tool. Z0 is the top of the stock and cuts are
        negative. Start with a safe height such as G0 Z5, start the spindle before cutting, and lift at the end.
        For a first cut, write a small shallow engraving. Show the user what the job does."""
        return read(lambda: store.save(name, gcode))

    @mcp.tool(annotations=SAVE)
    def import_job(name: str) -> dict[str, Any]:
        """Check and save a big G-code job, up to 10 MB, that was copied to the folder /srv/cubiko-jobs on the Pi, for
        example with `scp coin.nc USER@PI:/srv/cubiko-jobs/`. Moves nothing. The same rules as save_job apply."""
        return read(lambda: store.bring_in(name))

    @mcp.tool(annotations=CHECK)
    def list_jobs() -> dict[str, Any]:
        """List the jobs saved on the Pi, and copied files that still need import_job."""
        return {"jobs": store.names(), "waiting_for_import": store.waiting()}

    @mcp.tool(annotations=CHECK)
    def check_job(name: str) -> dict[str, Any]:
        """Read a saved job and report its size, depth, feeds and spindle speed. Does not contact the machine."""
        return read(lambda: jobs.describe(store.load(name)[1]))

    @mcp.tool(annotations=CHECK)
    def plan_air_run(name: str) -> dict[str, Any]:
        """Plan a rehearsal of a job with the spindle off and no bit, lifted to just below the top of the machine.
        Needed before the job can be cut. The Z zero does not matter for it. The job goes where the X and Y work zero is."""
        return propose(lambda: job_planner.air_run(name))

    @mcp.tool(annotations=CHECK)
    def plan_cut(name: str, stock_thickness_mm: Annotated[float, Field(gt=0, le=35)]) -> dict[str, Any]:
        """Plan cutting a job for real, with the spindle on. Ask the user for the measured thickness of the material, and
        whether Z was zeroed with this bit on this material. Never guess either. Needs an air run first."""
        return propose(lambda: job_planner.cut(name, stock_thickness_mm))

    @mcp.tool(annotations=CHECK)
    def get_job_progress() -> dict[str, Any]:
        """See how far the last started job is, and why it ended. A paused machine shows state Hold in get_status."""
        return jobs.progress(runner.job)

    @mcp.tool(annotations=CHECK)
    def plan_undo_setting() -> dict[str, Any]:
        """Plan putting back the old value of the last setting this server changed."""
        return propose(planner.undo)
