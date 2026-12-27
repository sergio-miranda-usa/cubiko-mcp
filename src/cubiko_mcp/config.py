"""Settings, read from CUBIKO_* environment variables."""

import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

MIN_TOKEN_LENGTH = 32


class ConfigError(ValueError):
    """The configuration is missing something or is unsafe."""


@dataclass(frozen=True)
class MachineConfig:
    device: str
    baud: int


@dataclass(frozen=True)
class ServerConfig:
    machine: MachineConfig
    host: str
    port: int
    token: str
    state_dir: Path
    inbox: Path  # where the user copies big job files
    monitor_port: int | None  # None is headless


def _integer(env: Mapping[str, str], name: str, default: int) -> int:
    value = env.get(name, "").strip() or str(default)
    try:
        return int(value)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {value!r}") from None


def load_machine(env: Mapping[str, str] = os.environ) -> MachineConfig:
    device = env.get("CUBIKO_DEVICE", "").strip()
    if not device:
        raise ConfigError("CUBIKO_DEVICE is not set. Run `cubiko-mcp ports` to list serial devices.")
    return MachineConfig(device=device, baud=_integer(env, "CUBIKO_BAUD", 115200))


def load_server(env: Mapping[str, str] = os.environ) -> ServerConfig:
    host = env.get("CUBIKO_HOST", "").strip() or "127.0.0.1"
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ConfigError(
            f"CUBIKO_HOST must be a loopback address such as 127.0.0.1, got {host!r}. "
            "Reach the server from another computer through an SSH tunnel."
        )
    token = env.get("CUBIKO_TOKEN", "").strip()
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(
            f"CUBIKO_TOKEN must be at least {MIN_TOKEN_LENGTH} characters. Create one with `openssl rand -hex 32`."
        )
    monitor = env.get("CUBIKO_MONITOR", "").strip() or "0"
    if monitor not in ("0", "1"):
        raise ConfigError(f"CUBIKO_MONITOR must be 0 (headless) or 1 (with a screen), got {monitor!r}")
    port, monitor_port = _integer(env, "CUBIKO_PORT", 8765), _integer(env, "CUBIKO_MONITOR_PORT", 8766)
    if monitor == "1" and port == monitor_port:
        raise ConfigError("CUBIKO_PORT and CUBIKO_MONITOR_PORT must differ.")
    # systemd sets STATE_DIRECTORY from the unit's StateDirectory= line.
    state = env.get("CUBIKO_STATE_DIR") or env.get("STATE_DIRECTORY") or "./cubiko-state"
    return ServerConfig(
        machine=load_machine(env),
        host=host,
        port=port,
        token=token,
        state_dir=Path(state),
        inbox=Path(env.get("CUBIKO_INBOX", "").strip() or "/srv/cubiko-jobs"),
        monitor_port=monitor_port if monitor == "1" else None,
    )
