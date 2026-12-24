# cubiko-mcp

An MCP server that lets Claude read a Genmitsu Cubiko CNC router. It is made to run on a Raspberry Pi connected to the Cubiko by USB.

**This version is read-only.** It cannot move the machine, run the spindle, clear alarms, change settings or send jobs. Every byte it can send is listed in the `Query` class in [`machine.py`](src/cubiko_mcp/machine.py), and all five entries only ask for information.

It has been tested against a simulator, not yet against a real Cubiko. The connection details come from SainSmart's manual: GRBL 1.1 over USB serial at 115200 baud.

## Tools

| Tool | What it reads |
| --- | --- |
| `get_status` | State, position, feed rate, spindle speed, alarms. Works during a job |
| `get_settings` | All saved GRBL settings |
| `get_firmware_info` | Firmware version, and whether connecting made the controller restart |
| `get_active_modes` | Active G-code modes, such as units |
| `get_offsets` | Work zeros, tool length offset, last probe result |
| `backup_settings` | Saves all settings to a dated file on the Pi. Changes nothing on the machine |

All except `get_status` need the machine to be idle or in alarm.

## Install on the Pi

These steps are for a Raspberry Pi 2 Model B. For a newer board, read [the differences](#using-a-newer-pi-instead) first.

In Raspberry Pi Imager, choose **Raspberry Pi OS Lite (32-bit)**, the current version based on Debian Trixie, not the Legacy one. In its settings, set the hostname to `cubiko-pi`, create your user, and turn on SSH. A Pi 2 has no built-in Wi-Fi, so connect it to your router by Ethernet or add a USB Wi-Fi adapter.

### 1. Create the account and its GitHub key

```bash
sudo apt update && sudo apt install -y git python3-venv
sudo useradd --system --create-home --home-dir /opt/cubiko --groups dialout cubiko
sudo -H -u cubiko mkdir -m 700 /opt/cubiko/.ssh
sudo -H -u cubiko ssh-keygen -t ed25519 -N "" -C cubiko-pi -f /opt/cubiko/.ssh/id_ed25519
sudo cat /opt/cubiko/.ssh/id_ed25519.pub
```

On GitHub, open this repo's **Settings > Deploy keys > Add deploy key**. Paste the line printed above and leave **Allow write access** unticked.

### 2. Install the server

One of the prebuilt packages for 32-bit boards comes from [piwheels](https://www.piwheels.org). Check that your Pi is set up to use it:

```bash
cat /etc/pip.conf
```

It should contain the lines below. If the file is missing, create it with `sudo nano /etc/pip.conf`:

```ini
[global]
extra-index-url=https://www.piwheels.org/simple
```

Then install the server. The first command asks you to confirm GitHub's host key. Compare it with [GitHub's published fingerprints](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints) before typing `yes`.

```bash
sudo -H -u cubiko git clone git@github.com:sergio-miranda-usa/cubiko-mcp.git /opt/cubiko/app
sudo -H -u cubiko python3 -m venv /opt/cubiko/venv
sudo -H -u cubiko /opt/cubiko/venv/bin/pip install --only-binary cffi,cryptography,pydantic-core,rpds-py /opt/cubiko/app
```

`--only-binary` makes the install stop with an error if a prebuilt package is missing, instead of compiling it for a long time on the Pi.

### 3. Configure it

Connect the Cubiko's USB cable and switch the machine on. List the serial devices, which does not open them:

```bash
sudo -u cubiko /opt/cubiko/venv/bin/cubiko-mcp ports
openssl rand -hex 32
sudo install -m 600 /opt/cubiko/app/deploy/cubiko-mcp.env.example /etc/cubiko-mcp.env
sudo nano /etc/cubiko-mcp.env
```

Set `CUBIKO_DEVICE` to the `/dev/serial/by-id/...` name and `CUBIKO_TOKEN` to the random value.

### 4. Check the connection

Do this while the machine is idle, with no job running and the emergency stop within reach. Opening USB may make the controller restart, which would end a running job.

```bash
sudo -u cubiko env CUBIKO_DEVICE=/dev/serial/by-id/YOUR_DEVICE /opt/cubiko/venv/bin/cubiko-mcp check
```

It connects once, prints the status, firmware and settings, and disconnects. Nothing should move.

### 5. Start it on every boot

```bash
sudo cp /opt/cubiko/app/deploy/cubiko-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now cubiko-mcp
systemctl status cubiko-mcp
```

The service does not contact the Cubiko until Claude first uses a tool. It then keeps the USB connection, so stop it with `sudo systemctl stop cubiko-mcp` before using another program such as UGS. Logs are in `journalctl -u cubiko-mcp`.

### Using a newer Pi instead

On a Pi 3, 4, 5 or Zero 2 W, choose **Raspberry Pi OS Lite (64-bit)** and skip the piwheels check in step 2. Everything else is the same.

## Connect Claude Code

On your computer, open a tunnel and leave it running:

```bash
ssh -N -L 8765:127.0.0.1:8765 YOUR_PI_USER@cubiko-pi.local
```

In another terminal, add the server with the token from step 3:

```bash
claude mcp add --transport http cubiko http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer YOUR_TOKEN"
```

Then ask Claude for the Cubiko's status.

## Ports and security

| Port | Listens on | Open it? |
| --- | --- | --- |
| 22 (SSH) | The Pi | Home network only. Never forward it from your router |
| 8765 (MCP) | 127.0.0.1 on the Pi | No. The server refuses to start on any other kind of address |

- Every request needs the token as well as the tunnel.
- Use SSH keys, and once they work set `PasswordAuthentication no` in the Pi's SSH configuration.
- Claude on the web, on phones and in cloud sessions cannot reach this server. That is deliberate.

## Update

```bash
sudo -H -u cubiko git -C /opt/cubiko/app pull --ff-only
sudo -H -u cubiko /opt/cubiko/venv/bin/pip install --upgrade --only-binary cffi,cryptography,pydantic-core,rpds-py /opt/cubiko/app
sudo systemctl restart cubiko-mcp
```

Restart only while the machine is idle.

## Develop without a machine

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/cubiko-mcp simulate
```

`simulate` prints a `CUBIKO_DEVICE` value to use in place of the USB device. The simulator's settings are invented and are not the Cubiko's real values.
