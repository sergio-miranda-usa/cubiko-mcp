# cubiko-mcp

An MCP server that lets Claude read and calibrate a Genmitsu Cubiko CNC router, and run G-code jobs on it. It is made to run on a Raspberry Pi connected to the Cubiko by USB.

It never passes on G-code as it was written. A job is checked, turned into plain straight lines, and refused if it contains anything the server does not know. Everything it can write to the machine is listed in `Query`, `COMMANDS` and `STOP_BYTES` in [`machine.py`](src/cubiko_mcp/machine.py).

**Status:** reading, homing and the 5 mm movement test work on a real Cubiko (firmware V44.20250807). So does the Z probe, from version 0.4.1, on a bare copper board with the Cubiko's Height Map Alignment Cable. The caliper checks, surface map and steps per mm changes have only been tested on a simulator so far. **Jobs are new.** Two small ones have been cut on a real machine. The first came out about 2 mm deep instead of 0.3, although the controller reported the right height, and the cause was not proven. The second, after setting Z zero by touching the wood, came out shallow as planned.

New here? The [setup guide](docs/setup-guide.md) goes from an empty Raspberry Pi to a first cut, step by step.

## Safety

- **The physical emergency stop is the real stop.** Someone must be next to it for every movement. A stop sent through Claude travels over the network and can be late.
- You approve every routine in Claude Code, in a prompt that lists each step. The server refuses steps that are not word for word its own plan. A plan runs once.
- Nothing moves until the USB line test has passed, the approval test has run, and the machine has been homed since it was last connected or reset.
- Moves stay inside the smaller of the machine's own travel and SainSmart's 145 x 110 x 40 mm, at up to 300 mm/min (100 for Z). Homing uses the machine's own speeds.
- The USB link has no error checking of its own, so the server tests it before each routine, asks for every answer twice, and stops a move that leaves its path or goes too fast. A garbled move can still go a few millimetres off before it stops.
- The reported position is checked during and after each move. A wrong position, a lost connection, an alarm or a restart ends the routine. The machine has no position sensors, so it cannot tell when a motor skipped steps or the bed is stuck. Watch and listen.
- **Look under the bed before homing.** Clamp screws that are too long stick out below it and drag on the base. Ours jammed the bed, and homing kept pushing until the emergency stop was pressed.

The approval prompt is Claude Code's own, which it shows on every call, in every permission mode, [also over Remote Control](https://code.claude.com/docs/en/mcp#require-approval-for-a-specific-tool). Other clients are refused, but by name only. Any program that has the access token could claim to be Claude Code, so keep the token private, and don't approve shell commands that contact this server directly.

## Tools

| Tool | What it does |
| --- | --- |
| `get_status`, `get_settings`, `get_firmware_info`, `get_active_modes`, `get_offsets` | Read the machine |
| `backup_settings` | Saves all settings to a dated file on the Pi |
| `test_connection` | Sends 600 read-only questions and checks every answer |
| `check_limit_switches` | Watches the X, Y and Z limit switches while you press them by hand |
| `check_probe_clip` | Watches the probe clip while you touch it to the bare metal and take it away |
| `plan_...` | Works out a routine and shows its steps. Moves nothing |
| `run_plan` | Runs the last plan. **Asks you first** |
| `enter_reading` | Takes your caliper reading and makes the next move. **Asks you first** |
| `save_job`, `list_jobs`, `check_job` | Save a G-code job on the Pi, list them, or read one's size, depth and speeds |
| `import_job` | Checks and saves a big job file that you copied to the Pi |
| `plan_air_run`, `plan_cut` | Work out a rehearsal or a real cut of a saved job. Move nothing |
| `get_job_progress` | Shows how far a job is, or why it ended |
| `stop` | Stops the machine |

The calibration routines are homing, a 5 mm movement test, moving over a point, distance and backlash checks, Z probe, surface map, steps per mm correction, soft limits, and undoing a setting change.

## First calibration session

Check that the power adapter is plugged in, the power switch is on and the emergency stop is released. The controller also runs from USB alone, and then counts moves while the motors stand still. Clear the bed, check that no clamp screw sticks out under it, take the tool out, close the enclosure and stand by the emergency stop. Then ask Claude to:

1. Test the connection and back up the settings.
2. Run the approval test. It sends nothing to the machine. **If no prompt appears, stop there.**
3. Home the machine.
4. Run the movement test, and watch that each axis moves about 5 mm the right way.
5. Check the distance of X, Y and Z with a caliper.

Homing from the Cubiko's own panel doesn't count. The server has to home the machine itself.

## Z probe

`plan_z_probe` finds the top of bare metal and saves it as the Z work zero. It needs the Cubiko's Height Map Alignment Cable, whose clip and fork are the two ends of one circuit. The [setup guide](docs/setup-guide.md#part-6-probe-bare-metal) has the steps. On the real machine, the two touches came out at Z-37.061 and Z-37.063.

- If the clip comes off, the bit pushes into the metal until you stop it. Take the clip off the bit before homing and before the spindle runs.
- The probe goes down at most 38 mm.
- The zero stays stored after the Cubiko is switched off. Probe again after changing the bit or the material. If you later set a height from the panel and lose it, the machine falls back to this old zero. **From version 0.4.2, a cut is refused unless the height was set from the panel, or probed since the server started and not in doubt since,** for example after a stop, a restart or a long break. Still compare the gap from the bit to the material with `get_offsets` before every cut.

## Soft limits and the panel's own Probe

On the machine this was built with, the panel's **Prepare > Probe** ends in an alarm while soft limits (`$20`) are on, and works with them off. The likely reason is that its second dip aims past the end of travel. If you use that probe, leave soft limits off. The controller then no longer refuses moves past its travel, so the server checks every move and job itself, but the app and panel may not.

That probe also needs at least 15 mm of bit showing. It stores its result as a `G92` zero, which jobs here take into account. A restart or a stop during a job clears it.

A later try ended in an alarm with soft limits off, and the cause is not known yet. For cutting, set the Z zero by touching the material instead.

## Jobs

One file, one tool, up to 10 MB, 300,000 moves and 3 hours. Accepted: G0 to G3, G4, G17, G20, G21, G54, G90, G91, G94, F, S, M3, M5, M30. Z0 is the top of the material. There are [examples](examples/README.md) to start with.

1. Home the machine and do the movement test. The job goes where the machine's X and Y work zero is, which is the front left corner of travel unless you set another.
2. **Air run.** Take the bit out. The spindle stays off, and the job is played just below the top of the machine at travel speed. Watch that it stays over your material and clear of the clamps.
3. Fit the bit, clamp the material down, measure its thickness, and set the Z zero on it, for example by [touching it from the panel](docs/setup-guide.md#3-set-the-height-by-touching-the-wood). Remove the probe clip if you used one. Home again.
4. **Cut.** The server refuses it without an air run of the same file at the same X and Y zero. It also checks the depth against the thickness, the spindle speed, and the travel.

Cut something shallow in scrap first. The machine cannot tell that a bit slid in its collet, that Z slipped or that the wood lifted, so tighten the bit well, clamp the wood so that it cannot lift, and measure the gap from the bit to the wood before and after the cut.

### Big files, such as reliefs

New in version 0.5.0, and only tested on the simulator, with files of up to 1.1 MB and 67,000 moves. A chat can't carry a file of more than about 60 kB, so copy it to the Pi and ask Claude to import it (`import_job`):

```bash
scp coin.nc USER@PI:/srv/cubiko-jobs/
```

- **Expect a long run.** Our made-up 50 mm coin relief came to 150 to 490 kB and an estimated 35 to 70 minutes, and a 90 mm one to 1.1 MB and 2 hours 15 minutes. A finer picture takes more. The air run takes about as long as the cut.
- **Stay with it the whole time**, next to the emergency stop.
- After the air run, look at `lines_sent_again` in the job's progress. It should be 0 or close to it. More means a poor USB connection, so fix that before cutting.
- A stopped job can't be continued from where it was. Write down the Z zero first, so that you can set the same height again and run the whole job once more over what is already cut.

### How it runs

- Travel is at most 1000 mm/min, and 300 for Z. Before cutting, the full USB test has to pass, and the spindle has to report its speed.
- Every line names a complete position, so a line that was garbled can be sent again safely. If the machine leaves the path by more than 0.1 mm, goes too fast, changes its spindle speed or stops reporting, it is stopped. At 1000 mm/min it can still travel a few millimetres before that takes effect.
- **A job goes on if the chat, the Mac or the tunnel disconnects.** If the Pi itself loses power or the USB cable comes out, the Cubiko finishes the few lines it has and may be left standing still **with the spindle on**. Use the emergency stop.
- After a stop, set the Z zero again and home before the next job.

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
- a service that starts on every boot, without a screen unless you ask for one
- the `cubiko-log` and `cubiko-check` commands
- the folder `/srv/cubiko-jobs` for big job files, which belongs to the user who ran the installer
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

## The screen

The server runs without a screen by default. If your Pi has a desktop, you can add one by running the installer with `--ui`:

```bash
curl -fsSL https://raw.githubusercontent.com/sergio-miranda-usa/cubiko-mcp/main/install.sh | sudo bash -s -- --ui
```

Then open `http://127.0.0.1:8766/` in the Pi's browser. The installer also adds **Cubiko monitor** to the desktop menu, which should be under Accessories, though we didn't find it on our Pi. The screen shows the machine's status and position, the running job, the requests from Claude, and the lines sent to the Cubiko with its answers. Later updates keep your choice. `--headless` in place of `--ui` turns it off again.

![The screen during an air run on the simulator](docs/monitor.png)

- It is for looking only. It has no buttons, so **it can't stop the machine**.
- It never contacts the Cubiko itself. While a move or job runs the status is live. Otherwise it is the last one the server read, with its age.
- It listens on the Pi only and needs no token, so anyone logged in on the Pi can read it. To see it from your own computer, add `-L 8766:127.0.0.1:8766` to the tunnel command.

## The audit log

With or without the screen, the server logs what happens in `/var/lib/cubiko/audit`. To read it on the Pi:

```bash
sudo cubiko-log                # the last 100 records
sudo cubiko-log --lines 0      # everything
sudo cubiko-log --verify       # check that no record was changed or removed
```

It holds, with times in UTC:

- every request, with the program that sent it, its arguments and how it ended. For `run_plan` that is the text you were asked to approve
- every line sent to the Cubiko and every line it answered, including stops and alarms
- the start and end of each job, and of the server
- requests with a missing or wrong token

Left out: the constant position checks, except changes of state and one every 10 seconds during a job, and the hundreds of questions of a connection test, except its result. Texts over 2,000 characters, such as larger job files, are logged as a fingerprint. The access token is never logged. `cubiko-check` works outside the server and is not logged.

The log shows which program asked, not which person, and that a plan was run, not who tapped approve. Each record holds a fingerprint of the one before it, so `--verify` finds changed, inserted or missing records. It can't notice that the very last ones were cut off, or that someone with administrator rights rebuilt the whole log. For that, keep a copy somewhere else.

If the log can't be written, for example because the disk is full, the server refuses to run any plan. A job that is already running goes on. Old files are never deleted: expect a few megabytes on a busy day, and 5 to 25 more for each run of a big relief.

## Ports and security

| Port | Listens on | Open it? |
| --- | --- | --- |
| 22 (SSH) | The Pi | Home network only. Never forward it from your router |
| 8765 (MCP) | 127.0.0.1 on the Pi | No. The server refuses to start on any other kind of address |
| 8766 (screen, if you turn it on) | 127.0.0.1 on the Pi | No |

- Every request needs the token as well as the tunnel.
- Use SSH keys, and once they work set `PasswordAuthentication no` in the Pi's SSH configuration.
- Claude on the web, on phones and in cloud sessions cannot reach this server. That is deliberate.

## Update

While the machine is idle and no job is running, run this on the Pi. From version 0.4.0, restarting the server is meant to stop a running job, which has only been tested on the simulator. **Versions 0.3.0 and 0.3.1 leave the job running.**

```bash
curl -fsSL https://raw.githubusercontent.com/sergio-miranda-usa/cubiko-mcp/main/install.sh | sudo bash
```

Then start a new Claude Code session, so that it sees new tools, and run the connection test, approval test, homing and movement test again.

## Develop without a machine

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/cubiko-mcp simulate
```

`simulate` prints a `CUBIKO_DEVICE` value to use in place of the USB device. The simulator copies the settings of one real Cubiko and moves faster than the real machine.

## License

[MIT](LICENSE)
