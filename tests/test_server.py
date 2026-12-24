import asyncio
import json
import socket
import threading
import time

import httpx2
import pytest
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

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
                tools = {tool.name for tool in (await client.list_tools()).tools}
                assert not simulator.received  # listing tools must not touch the machine
                status = await client.call_tool("get_status", {})
                backup = await client.call_tool("backup_settings", {})
                simulator.state = "Run"
                busy = await client.call_tool("get_settings", {})
                return tools, status, backup, busy

    tools, status, backup, busy = asyncio.run(run())
    assert tools == {
        "get_status", "get_settings", "get_firmware_info", "get_active_modes", "get_offsets", "backup_settings",
    }  # fmt: skip
    assert status.structured_content["state"] == "Idle"
    assert not backup.is_error
    saved = list((tmp_path / "settings-backups").glob("*.json"))
    assert len(saved) == 1
    assert len(json.loads(saved[0].read_text())["settings"]) == backup.structured_content["settings_saved"]
    assert busy.is_error and "state Run" in busy.content[0].text
