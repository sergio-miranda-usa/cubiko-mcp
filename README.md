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

### 1. Prepare the SD card

In Raspberry Pi Imager, choose the current **Raspberry Pi OS Lite**, based on Debian Trixie, not the Legacy one:

| Board | Image |
| --- | --- |
| Pi 3, 4, 5, Zero 2 W | 64-bit |
| Pi 2 Model B | 32-bit. This board has no built-in Wi-Fi, so use Ethernet or a USB adapter |

In Imager's settings, create your user, add your Wi-Fi if you need it, and turn on SSH.

### 2. Run the installer

Connect the Cubiko's USB cable and switch it on. Download [`install.sh`](install.sh) to your computer, then run this there, with your Pi's user and host name:

```bash
scp install.sh USER@PI: && ssh -t USER@PI sudo bash install.sh
```

If GitHub allows it, the installer downloads the server without any key. If the repo is private, it shows you a read-only key and the GitHub page to paste it into. Leave **Allow write access** unticked there. Everything else is automatic.

You can run the installer again at any time. It keeps an existing account, key, token and settings, and adds only what is missing. It never opens the connection to the Cubiko. It sets up:

- a `cubiko` account with the server in `/opt/cubiko`
- the settings in `/etc/cubiko-mcp.env`, readable only by root, with a random access token and the Cubiko's USB device
- a service that starts on every boot

### 3. Check the connection

Do this while the machine is idle, with no job running and the emergency stop within reach. Opening USB may make the controller restart, which would end a running job.

```bash
sudo cubiko-check
```

It connects once, prints the status, firmware and settings, and disconnects. Nothing should move.

After that, the service does not contact the Cubiko until Claude first uses a tool. It then keeps the USB connection, so stop it with `sudo systemctl stop cubiko-mcp` before running another check or using another program such as UGS. Logs are in `journalctl -u cubiko-mcp`.

## Connect Claude Code

The installer ends by printing these two commands with your details filled in. Run them on your computer:

```bash
ssh -fN -L 8765:127.0.0.1:8765 USER@PI
claude mcp add --transport http cubiko http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer YOUR_TOKEN"
```

The first opens a tunnel in the background and is needed again after your computer restarts. The second is needed once.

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

While the machine is idle, run this on the Pi:

```bash
sudo bash /opt/cubiko/app/install.sh
```

## Develop without a machine

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/cubiko-mcp simulate
```

`simulate` prints a `CUBIKO_DEVICE` value to use in place of the USB device. The simulator's settings are invented and are not the Cubiko's real values.
