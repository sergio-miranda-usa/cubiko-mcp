import asyncio
import contextlib
import json
import socket
import threading
import time

import httpx2
import pytest
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import Implementation

from cubiko_mcp.config import ConfigError, load_server
from cubiko_mcp.server import build_app

TOKEN = "t" * 32


def env(**changes):
    base = {"CUBIKO_DEVICE": "/dev/x", "CUBIKO_TOKEN": TOKEN}
    return {**base, **changes}


@pytest.mark.parametrize(
    "changes",
    [
        {"CUBIKO_HOST": "0.0.0.0"},
        {"CUBIKO_HOST": "192.168.1.5"},
        {"CUBIKO_HOST": "cubiko-pi.local"},
        {"CUBIKO_TOKEN": ""},
        {"CUBIKO_TOKEN": "short"},
        {"CUBIKO_DEVICE": ""},
        {"CUBIKO_PORT": "abc"},
    ],
)
def test_unsafe_or_broken_config_is_refused(changes):
    with pytest.raises(ConfigError):
        load_server(env(**changes))


@pytest.fixture
def url(machine, simulator, tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = load_server(env(CUBIKO_PORT=str(port), CUBIKO_STATE_DIR=str(tmp_path)))
    server = uvicorn.Server(uvicorn.Config(build_app(config, machine), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(5)


@pytest.mark.parametrize("header", [None, "Bearer wrong", TOKEN])
def test_requests_without_the_token_are_rejected(url, simulator, header):
    headers = {"Authorization": header} if header else {}
    assert httpx2.post(url, json={}, headers=headers).status_code == 401
    assert not simulator.received


def test_other_host_names_are_rejected(url):
    headers = {"Authorization": f"Bearer {TOKEN}", "Host": "evil.example"}
    assert httpx2.post(url, json={}, headers=headers).status_code == 421


def test_tools_end_to_end(url, simulator, tmp_path):
    async def run():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                assert not simulator.received  # listing tools must not touch the machine
                status = await client.call_tool("get_status", {})
                backup = await client.call_tool("backup_settings", {})
                simulator.state = "Run"
                busy = await client.call_tool("get_settings", {})
                return tools, status, backup, busy

    tools, status, backup, busy = asyncio.run(run())
    acting = {name for name, tool in tools.items() if not tool.annotations.read_only_hint}
    assert acting == {"run_plan", "enter_reading", "stop", "backup_settings", "save_job"}
    asking = {name for name, tool in tools.items() if (tool.meta or {}).get("anthropic/requiresUserInteraction") is True}
    assert asking == {"run_plan", "enter_reading"}
    assert status.structured_content["state"] == "Idle"
    assert not backup.is_error
    saved = list((tmp_path / "settings-backups").glob("*.json"))
    assert len(saved) == 1
    assert len(json.loads(saved[0].read_text())["settings"]) == backup.structured_content["settings_saved"]
    assert busy.is_error and "state Run" in busy.content[0].text


@contextlib.asynccontextmanager
async def connected(url, *, name="claude-code", version="2.1.358", mode="auto"):
    info = Implementation(name=name, version=version)
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}, timeout=30) as http:
        async with Client(streamable_http_client(url, http_client=http), client_info=info, mode=mode) as client:
            yield client


async def plan_and_run(client, tool, **arguments):
    plan = await client.call_tool(tool, arguments)
    assert not plan.is_error, plan.content
    return await client.call_tool("run_plan", plan.structured_content)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_calibration_end_to_end(url, simulator, mode):
    async def run():
        async with connected(url, mode=mode) as client:
            assert (await client.call_tool("test_connection", {})).structured_content["passed"]
            for tool in ("plan_approval_test", "plan_homing", "plan_movement_test"):
                assert not simulator.commands or not any("$J" in c for c in simulator.commands)
                result = await plan_and_run(client, tool)
                assert result.structured_content["finished"], result.content

    asyncio.run(run())
    assert "$H" in simulator.commands


@pytest.mark.parametrize(("name", "version"), [("other", "9.0.0"), ("claude-code", "2.1.200"), ("claude-code", "x")])
def test_clients_not_known_to_ask_are_refused(url, simulator, name, version):
    async def run():
        async with connected(url, name=name, version=version) as client:
            return await plan_and_run(client, "plan_approval_test")

    result = asyncio.run(run())
    assert result.is_error and "not known to show the user" in result.content[0].text


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_interrupting_the_call_stops_the_machine(url, simulator, mode):
    async def run():
        async with connected(url, mode=mode) as client:
            await client.call_tool("test_connection", {})
            for tool in ("plan_approval_test", "plan_homing", "plan_movement_test"):
                await plan_and_run(client, tool)
            simulator.speed = 2
            move = asyncio.create_task(plan_and_run(client, "plan_move", x=140, y=0))
            while simulator.position["X"] < 2:
                await asyncio.sleep(0.01)
            move.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await move
            await asyncio.sleep(1)

    asyncio.run(run())
    assert simulator.state == "Idle" and simulator.position["X"] < 60
    assert b"\x85" in simulator.received


def test_a_job_end_to_end(url, simulator):
    async def run():
        async with connected(url) as client:
            await client.call_tool("test_connection", {})
            for tool in ("plan_approval_test", "plan_homing", "plan_movement_test"):
                await plan_and_run(client, tool)
            job = "G21 G90\nG0 Z5\nM3 S8000\nG0 X10 Y10\nG1 Z-0.3 F100\nG1 X30 F300\nG0 Z5\nM5\nM30\n"
            saved = await client.call_tool("save_job", {"name": "line.nc", "gcode": job})
            assert not saved.is_error, saved.content
            result = await plan_and_run(client, "plan_air_run", name="line.nc")
            assert "started" in result.structured_content, result.content
            for _ in range(200):
                progress = (await client.call_tool("get_job_progress", {})).structured_content
                if progress["state"] != "running":
                    return progress
                await asyncio.sleep(0.05)

    assert asyncio.run(run())["state"] == "finished"
    assert simulator.spindle == 0 and not any(c.startswith("M3") for c in simulator.commands)
