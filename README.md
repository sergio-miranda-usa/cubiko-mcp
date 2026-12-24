# cubiko-mcp

An MCP server that lets Claude read and calibrate a Genmitsu Cubiko CNC router. It is made to run on a Raspberry Pi connected to the Cubiko by USB.

It cannot start the spindle, send free-form G-code or run jobs. Everything it can write to the machine is listed in `Query`, `COMMANDS` and `STOP_BYTES` in [`machine.py`](src/cubiko_mcp/machine.py).

**Status:** reading, homing and the 5 mm movement test work on a real Cubiko (firmware V44.20250807). The caliper checks, probing, surface map and setting changes have only been tested on a simulator so far.

## Safety

- **The physical emergency stop is the real stop.** Someone must be next to it for every movement. A stop sent through Claude travels over the network and can be late.
- You approve every routine in Claude Code, in a prompt that lists each step. The server refuses steps that are not word for word its own plan. A plan runs once.
- Nothing moves until the USB line test has passed, the approval test has run, and the machine has been homed since it was last connected or reset.
- Moves stay inside the smaller of the machine's own travel and SainSmart's 145 x 110 x 40 mm, at up to 300 mm/min (100 for Z). Homing uses the machine's own speeds.
- The USB link has no error checking of its own, so the server tests it before each routine, asks for every answer twice, and stops a move that leaves its path or goes too fast. A garbled move can still go a few millimetres off before it stops.
- The reported position is checked during and after each move. A wrong position, a lost connection, an alarm or a restart ends the routine. The machine has no position sensors, so it cannot tell when a motor skipped steps. Watch it.

The approval prompt is Claude Code's own, which it shows on every call, in every permission mode, [also over Remote Control](https://code.claude.com/docs/en/mcp#require-approval-for-a-specific-tool). Other clients are refused, but by name only. Any program that has the access token could claim to be Claude Code, so keep the token private, and don't approve shell commands that contact this server directly.

## Tools

| Tool | What it does |
| --- | --- |
| `get_status`, `get_settings`, `get_firmware_info`, `get_active_modes`, `get_offsets` | Read the machine |
| `backup_settings` | Saves all settings to a dated file on the Pi |
| `test_connection` | Sends 600 read-only questions and checks every answer |
| `check_limit_switches` | Watches the X, Y and Z limit switches while you press them by hand |
| `check_probe_clip` | Watches the probe clip while you touch it to the tool |
| `plan_...` | Works out a routine and shows its steps. Moves nothing |
| `run_plan` | Runs the last plan. **Asks you first** |
| `enter_reading` | Takes your caliper reading and makes the next move. **Asks you first** |
| `stop` | Stops the machine |

The routines are homing, a 5 mm movement test, moving over a point, distance and backlash checks, Z probe, surface map, steps per mm correction, soft limits, and undoing a setting change.

## First calibration session

Check that the power adapter is plugged in, the power switch is on and the emergency stop is released. The controller also runs from USB alone, and then counts moves while the motors stand still. Clear the bed, take the tool out, close the enclosure and stand by the emergency stop. Then ask Claude to:

1. Test the connection and back up the settings.
2. Run the approval test. It sends nothing to the machine. **If no prompt appears, stop there.**
3. Home the machine.
4. Run the movement test, and watch that each axis moves about 5 mm the right way.
5. Check the distance of X, Y and Z with a caliper.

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
- a rule that keeps ModemManager from using the Cubiko's USB port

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
curl -fsSL https://raw.githubusercontent.com/sergio-miranda-usa/cubiko-mcp/main/install.sh | sudo bash
```

Then restart Claude Code, so that it sees new tools.

## Develop without a machine

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/cubiko-mcp simulate
```

`simulate` prints a `CUBIKO_DEVICE` value to use in place of the USB device. The simulator copies the settings of one real Cubiko and moves faster than the real machine.
