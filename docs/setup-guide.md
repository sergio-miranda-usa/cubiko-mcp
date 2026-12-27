# Control a Genmitsu Cubiko by chatting with Claude

This guide takes you from a Cubiko and a Raspberry Pi to a machine that homes itself, makes small test moves and engraves small jobs in wood when you ask Claude to. You approve every routine and job.

It describes one working setup as of December 26, 2026, with server versions 0.2.2 to 0.4.1. It has been done on **one machine** (firmware V44.20250807), so go slowly and compare what you see with what is written here.

**Cutting is new.** We have cut two small jobs in wood. The first came out about 2 mm deep instead of 0.3 mm, and the cause wasn't proven. The second came out shallow, as planned, after we set the height by touching the wood. Start with scrap and shallow cuts.

## Safety rules

Follow these for every movement, however small.

1. **Take the bit out and clear the bed**, including clamps and cables, for homing and all first moves.
2. **Stand at the emergency stop**, with the hood closed and your hands out. Someone must be there every time.
3. **Read each approval prompt before you approve it.** The machine starts moving as soon as you do.
4. **Use the emergency stop or the power switch to stop it, not chat.** A stop through Claude can come late, or not at all.
5. **If a move fails, don't just try again.** Note the alarm and what you saw, and find the cause first.
6. **For cutting, close the hood, wear safety glasses, and keep your hands out until the spindle has stopped.** A job keeps running if the chat, the Mac or the tunnel disconnects. If the Pi or the USB cable fails, the spindle may stay on, so use the emergency stop.
7. **Treat jobs as experimental**, and don't let Claude work around a prompt or contact the server from a shell command.
8. **Look under the bed before you home.** Clamp screws that are too long stick out below the bed and drag on the base.

**Screws under the bed jammed our machine.** Homing sounded labored from the start and the bed didn't move, but the machine kept pushing until the emergency stop was pressed. It can't sense this. Shorter screws fixed it. Check again each time you move a clamp.

Stop it at once if it sounds labored, if the bed doesn't move when it should, if Z goes down during homing, or if anything reaches its end and keeps pushing.

## How it fits together

```
You, chatting with Claude Code on your Mac
      |
      |  SSH tunnel over your home network (port 8765 on the Mac)
      v
Raspberry Pi, running the cubiko-mcp server
      |
      |  USB cable
      v
Cubiko
```

- **The server** turns Claude's requests into the machine's own commands (GRBL, a common CNC protocol). It offers a fixed list of tools and can't send free-form commands.
- **The tunnel** is needed because the server only answers on the Pi itself. Claude on the web, on a phone or in the cloud can't reach it directly.
- **The access token** is a password that the installer creates on the Pi. Claude Code sends it with every request.

The code is at <https://github.com/sergio-miranda-usa/cubiko-mcp>. The repo is public, so you don't need a GitHub account or key to install it. It has the [MIT license](https://github.com/sergio-miranda-usa/cubiko-mcp/blob/main/LICENSE), so you may use, change and share it.

## What you need

| Item | Notes |
| --- | --- |
| Genmitsu Cubiko | With its power adapter and USB cable (A to B) |
| Raspberry Pi 5 | The only board this was tested on. A Pi 2 might work, but was never tried with the server |
| A good Pi 5 power supply | A bad one made our Pi 5 look broken |
| SD card | For the Pi's operating system |
| Mac on the same network | Other computers with SSH and Claude Code may work, but weren't tried |
| Claude account | Pro, Max, Ultra, Team, Enterprise or Console. [The free plan doesn't include Claude Code](https://code.claude.com/docs/en/setup) |
| Claude Code 2.1.246 or later | The server refuses to move the machine for older versions |
| Digital calipers | Only for the later calibration steps |
| Height Map Alignment Cable | Only for the Z probe and surface map, on bare metal. Ours didn't come with the machine |

## Part 1: Set up the Pi

1. In [Raspberry Pi Imager](https://www.raspberrypi.com/software/), choose your board and the current **Raspberry Pi OS Lite (64-bit)**, based on Debian Trixie. Don't choose the Legacy version. The desktop version is fine if you want a screen.
2. In Imager's settings, choose a host name, user name and password, add your Wi-Fi, and **turn on SSH**.
3. Write the card, put it in the Pi and start it.
4. From Terminal on your Mac, log in. Use your own names wherever this guide says `PI_USER` and `PI_HOST`:

   ```bash
   ssh PI_USER@PI_HOST.local
   ```

5. On a Pi 5, check the power supply:

   ```bash
   vcgencmd get_throttled
   ```

   `throttled=0x0` means it has seen no low power since it started. Anything else points to the power supply.

6. Type `exit` to go back to your Mac.

**If you use a Pi 2:** it needs the 32-bit image, and Ethernet or a USB Wi-Fi adapter. The packages exist for it, but the install was never run on one.

## Part 2: Install the server

1. **Plug in the Cubiko's power adapter and turn on its own power switch.** A lit display doesn't prove the switch is on, because USB alone lights it.
2. Connect the Cubiko to the Pi by USB, directly and not through a hub. Push both plugs in firmly and keep the cable away from the power cord.
3. On your Mac, run:

   ```bash
   ssh -t PI_USER@PI_HOST.local 'curl -fsSL https://raw.githubusercontent.com/sergio-miranda-usa/cubiko-mcp/main/install.sh | sudo bash'
   ```

   This runs a script from the internet as administrator on your Pi. [Read it first](https://github.com/sergio-miranda-usa/cubiko-mcp/blob/main/install.sh) if you want to know what it does. It always installs the latest version, which may be newer than this guide.

4. Wait for **Installed. The server is running and starts on every boot.** It also shows the USB device it found. If it says the Cubiko was not found, check the cable and power, then run it again. Running it again is safe.
5. Keep the last command it prints, which starts with `claude mcp add`. You need it in Part 3. **It contains your access token, so don't photograph it, paste it into a chat or share it.**

### Check the connection

Do this while the Cubiko is idle, with the bed clear and the emergency stop in reach, because connecting may restart its controller. Nothing should move.

```bash
ssh -t PI_USER@PI_HOST.local sudo cubiko-check
```

It prints the status, firmware and settings. Compare the firmware with V44.20250807. If yours is different, you are the first to try it, so take extra care.

## Part 3: Connect Claude Code on the Mac

1. If you don't have Claude Code, [install it](https://code.claude.com/docs/en/setup) and sign in by running `claude`. Check the version with `claude --version`, and update with `claude update` if it is older than 2.1.246.
2. Open the tunnel:

   ```bash
   ssh -fN -L 8765:127.0.0.1:8765 PI_USER@PI_HOST.local
   ```

3. Add the server, using the token from the installer's last line:

   ```bash
   claude mcp add --scope user --transport http cubiko http://127.0.0.1:8765/mcp --header "Authorization: Bearer YOUR_TOKEN"
   ```

   The installer prints this without `--scope user`. Add it, or the Cubiko is only available in the folder where you ran the command.

4. Start `claude` and ask: **"What's the status of my Cubiko?"** It should say the machine is idle.

Open the tunnel before you start Claude Code. If a session was already open, start a new one. The tunnel must be opened again after the Mac restarts. The `claude mcp add` step is needed only once.

## Part 4: First session at the machine

Ask Claude for these one at a time, in this order. The tool names are there so you can check that Claude uses the right one.

| Step | Ask Claude to | Tools | Moves? |
| --- | --- | --- | --- |
| 1 | Test the USB connection three times | `test_connection` | No |
| 2 | Back up the machine's settings | `backup_settings` | No |
| 3 | Run the approval test | `plan_approval_test`, `run_plan` | No |
| 4 | Home the machine | `plan_homing`, `run_plan` | **Yes** |
| 5 | Move each axis 5 mm and back | `plan_movement_test`, `run_plan` | **Yes** |

**Step 1.** Each run sends 600 questions. All three should pass with no faults. If one doesn't, see Troubleshooting and don't go on.

**Step 3.** A prompt titled **Test that you are asked for approval** should appear. Its only step is to do nothing. Approve it. **If no prompt appears, stop here and move nothing.** The prompt is what keeps you in control.

**Before step 4, check at the machine:**

- [ ] The power adapter is in, the Cubiko's **own power switch is on**, and the emergency stop is released
- [ ] The bit is out and the bed is clear
- [ ] No clamp screw sticks out under the bed
- [ ] The hood is closed
- [ ] You are at the emergency stop, with your hands out

**Step 4.** Z rises to the top first. Then X and Y move together to the front left corner, as you face the machine, and stop. It should end at X0 Y0 Z0 with no alarm. If it was already in that corner, it barely moves.

Homing from the Cubiko's own panel doesn't count. The server has to home the machine itself.

**Step 5.** Do this straight after homing. The server asks for it again after each restart. Watch for:

- X: 5 mm to the right, then back
- Y: 5 mm toward the back, then forward
- Z: 5 mm down, then back up, more slowly

The Cubiko only counts the steps it sends and can't tell if a motor missed some, so your eyes are the real check.

**Soft limits are optional.** `plan_soft_limits` changes setting `$20` from 0 to 1, so that the controller itself should refuse moves past the end of its travel (152 x 113 x 39 mm on our machine). The server keeps its own moves inside a slightly smaller area. Ask Claude to read the settings back afterwards. To undo it, ask Claude to turn soft limits off.

**Leave them off if you use the panel's own Probe** (Prepare > Probe). On our machine it ended in an alarm with soft limits on, and worked once they were off. The likely reason is that its second dip aims past the end of travel.

With soft limits on, home the machine before every job, including jobs you start from the app or the panel. The limits are only right after homing.

## Part 5: Cut a job

A job is one G-code file for one tool, up to 10 MB and 3 hours. Start with a small one. You can ask Claude to write one, or start with an [example](https://github.com/sergio-miranda-usa/cubiko-mcp/tree/main/examples). The README lists the [G-code it accepts](https://github.com/sergio-miranda-usa/cubiko-mcp#jobs). Do Part 4 first.

### 1. Save the job and do the air run

1. Ask Claude to save the job (`save_job`) and to show you its size, depth and speeds.
2. Take the bit out, close the hood, and ask for the air run (`plan_air_run`). The machine follows the job just below the top of its travel, with the spindle off. It moves faster than the earlier tests.
3. Watch that it stays over the place where your material will be, and clear of the clamps.

The server refuses to cut a file until its air run has finished. It asks for a new one if the file or its X and Y position changes, or after the server restarts.

### 2. Fit the bit and clamp the wood

1. Tighten the collet nut firmly, with about 15 mm of the bit showing.
2. **Draw a pen line on the bit right at the nut.** If the line moves later, the bit has slipped.
3. Measure the thickness of the wood. Clamp it so that it can't slide, rock or lift, with the clamps low and well away from the job. **Then look from below:** no clamp screw may stick out under the bed.

### 3. Set the height by touching the wood

This is the way that worked for us. It uses the machine's own panel, the clamped wood and a sheet of paper. The spindle stays off the whole time.

1. Ask Claude to home the machine, then to move over a clear spot on the wood (`plan_move`). The bit stays at the top.
2. Tell Claude to send nothing until you are done.
3. On the panel, open the screen for moving the axes. **Up** and **down** move the highlight, and **OK** selects.
4. Highlight **Step** and press **OK** until it shows **1**. Avoid **xC**, which is probably continuous movement.
5. Highlight **Z/A** and press **OK**. Now **left lowers Z and right raises it**. Press **OK** again to leave.
6. Lower Z in steps of **1** until the bit is about 4 mm above the wood.
7. Lay the paper under the bit. Change to steps of **0.1**, and lower Z until the paper just drags when you pull it.
8. Press **Z0** only. **Don't press X0Y0**, which would move the job.
9. Raise Z by 5 mm and take the paper out.
10. Close the hood and ask Claude to home again. The server needs that after the panel has moved the machine. Homing keeps the height you set.

**The height is lost when the Cubiko is switched off or reset, and after a stop during a job.** It is also wrong once you change or move the bit or the wood. Set it again each time. If an older height from the Z probe is still stored, the server refuses to cut with it (see Part 6).

**Don't rely on the panel's own Probe** (Prepare > Probe) for cutting. It worked for us at first, but we used it for the cut that came out too deep, and a later try ended in an alarm without the machine seeing any contact. We haven't found out why. The maker recommends a [Z-probe offset calibration](https://docs.sainsmart.com/article/rq5p035gyo-z-probe-offset-calibration-guide) for a new machine. We haven't done it yet.

### 4. Check the gap, then cut

1. With Z at the top, measure from the tip of the bit to the wood, and ask Claude for the stored Z zero (`get_offsets`). If the zero is at Z-23.9, the gap should be about 23.9 mm. If they differ by more than 0.5 mm, don't cut.
2. Ask Claude to test the USB connection. Don't cut if it reports a fault.
3. Ask for the cut (`plan_cut`) and give the thickness you measured. Read the depth and the area in the prompt.
4. Close the hood, put your safety glasses on, stand at the emergency stop, and approve. The spindle starts first.
5. While it runs, leave the panel alone. You can ask Claude how far it is (`get_job_progress`).
6. Afterwards, wait until the spindle has stopped. Check the pen line and measure the gap again. If either changed, the bit slid or Z slipped. Find out why before the next cut.

**Another job on the same wood.** Taking the bit out for its air run loses the height you set. We once left the bit in, because its tip stayed about 20 mm above the wood. The prompt still tells you to take it out, so only do this if you have measured the gap. An air run goes down as far as the job's highest and lowest points are apart, but never below Z-15.

**A big job, such as a relief.** This needs version 0.5.0 or later, and has only been tested on the simulator. A chat can't carry a file of more than about 60 kB, so copy it to the Pi from your Mac, then ask Claude to import it (`import_job`):

```bash
scp coin.nc PI_USER@PI_HOST.local:/srv/cubiko-jobs/
```

We estimate 35 to 70 minutes for a 50 mm coin, and the air run takes about as long as the cut. Stay at the emergency stop the whole time. After the air run, ask Claude how many lines were sent again. If it is more than a few, fix the USB connection before you cut. Write down the Z zero before you start: a stopped job can't be continued, only run again from the beginning at the same height.

## Part 6: Probe bare metal

The Z probe finds the top of bare metal by touching it with the bit. It doesn't work on wood. It needs version 0.4.1 or later and the Cubiko's Height Map Alignment Cable. The cable's clip and fork are the two ends of one circuit, so the machine sees a contact when the bit touches the metal.

1. Clamp the metal, such as a copper-clad board, and check under the bed for screws. Fit the bit. Keep the clip off the bit and the cable clear of everything that moves.
2. With the hood closed, ask Claude to home the machine and do the movement test. This is the exception to taking the bit out, so first check that the tip is well above the board and clamps everywhere it will pass. The test lowers Z by 5 mm.
3. Ask Claude to move over a clear spot on the board (`plan_move`), with Z at the top.
4. Measure the gap from the tip to the metal. The probe goes down at most 38 mm. Ours was about 37 mm.
5. Put the fork on the bare metal and the clip on the bit. Check that the cable can't catch on anything.
6. Ask Claude to check the clip (`check_probe_clip`). While it watches, touch a metal tool, such as a wrench, to both the bit and the metal, then take it away. Nothing moves. The check counts for 10 minutes.
7. Take the tool and your hands out, close the hood and stand at the emergency stop. Ask for the probe (`plan_z_probe`) with a plate thickness of 0 and a depth just past the gap you measured. **If the clip comes off, the bit pushes into the metal until you press the emergency stop.**
8. The bit touches twice and goes back to the top. Claude reports both touches. Ours were 0.002 mm apart.
9. **Take the clip off the bit** before homing again and before the spindle runs.

**This height stays stored when the Cubiko is switched off**, unlike one set from the panel. It is wrong for any other bit or material, so set a new one each time either changes.

**It can also come back.** A height set from the panel sits on top of the stored one. When the panel's height is lost, for example at a power-off or a stop, the machine falls back to the old probed height, and a cut could go far too deep. From version 0.4.2, the server refuses such a cut and tells you to set the height again. Earlier versions don't notice. Either way, compare the gap with `get_offsets` before every cut (Part 5, step 4).

For the same reason, a probed height only counts until the server restarts, the machine is stopped or restarted, the panel moves it, or it sits unused for about 30 minutes. After that, probe again. Homing right after the probe keeps it.

Two probes of the same board on one day differed by 0.43 mm. The long clamp screws may have been lifting the bed the first time, but that isn't proven.

## Everyday use

**Starting a session**

1. Turn on the Cubiko's power switch. The Pi can stay on.
2. Open the tunnel if the Mac has restarted (Part 3, step 2).
3. Ask Claude to test the connection and home the machine, after the safety checks above.

**When you have to home again.** The server stops trusting the position after about 30 minutes without use, and after an alarm, a restart, or a stop during homing. It will refuse to move until you home. Homing from the panel doesn't count.

**Updating the server.** While the Cubiko is idle, run the install command from Part 2 again, and press Enter if it asks about a running job. Then **start a new Claude Code session**, or it won't see new tools. The server has restarted, so repeat the connection test, approval test, homing and movement test. The update keeps your token and your screen setting.

**Never update or restart the Pi during a job.** Versions 0.3.0 and 0.3.1 leave the job running when the server stops. Version 0.4.0 and later are meant to stop it, but that has only been tested on the simulator.

**Chatting from a Claude project instead of Terminal.** This works too, but the project chat runs in the cloud and can't reach the Pi itself. It hands the work to a Claude Code session on your Mac. The Mac must be awake with the Claude app open and the tunnel up. Start a new session on the Mac after each server update. Set up Part 3 first, and make sure the approval test prompt appears there too.

**Seeing what it does on the Pi's screen.** The server runs without a screen unless you ask for one. If your Pi has a desktop, run the install command from Part 2 with `sudo bash -s -- --ui` in place of `sudo bash`. Then open `http://127.0.0.1:8766/` in the Pi's browser. The desktop menu should also have **Cubiko monitor** under Accessories, but we didn't find it on our Pi. The screen shows the status, Claude's requests, and the commands and replies. It is for looking only and can't stop the machine. This needs version 0.4.0 or later.

**Looking back.** From version 0.4.0, the server logs every request, command and reply. Read the log with `ssh -t PI_USER@PI_HOST.local sudo cubiko-log`, and add `--verify` to check that nobody changed it. The README explains [what it holds](https://github.com/sergio-miranda-usa/cubiko-mcp#the-audit-log).

**Replacing the token**, for example if it was in a photo:

1. Run these from your Mac. The second prints a new token at the end:

   ```bash
   ssh -t PI_USER@PI_HOST.local "sudo sed -i '/^CUBIKO_TOKEN=/d' /etc/cubiko-mcp.env"
   ssh -t PI_USER@PI_HOST.local 'curl -fsSL https://raw.githubusercontent.com/sergio-miranda-usa/cubiko-mcp/main/install.sh | sudo bash'
   ```

2. Run `claude mcp remove --scope user cubiko`, then repeat Part 3, step 3 with the new token.

We have replaced our token once.

**Security.** Keep SSH on your home network and never forward it, or port 8765, from your router.

## Troubleshooting

| What you see | Likely cause and fix |
| --- | --- |
| Homing ends in **alarm 9** and nothing moved, though the display is lit and shows Idle | **The motors have no power.** USB alone runs the display and controller, which then counts moves that never happen. Unplug USB from the Cubiko: if the display goes dark, main power isn't on. Check the Cubiko's own power switch first, then the adapter |
| The panel's Probe ends in an alarm after it pressed the button | Soft limits may be on. If they are off, we don't know the cause yet. Set the height by touching the wood instead (Part 5) |
| The panel's Probe goes to the bottom without pressing the button | The bit is too short. At least 15 mm must show |
| A cut is much deeper than planned | Stop cutting. Check the pen line on the bit, the gap at the top before and after homing, and whether the wood can lift. The server can't notice any of these |
| "The Z work zero is not set" | The height was lost, for example because the Cubiko was switched off. Set it again (Part 5) |
| "The height stored in the Cubiko is an old one" | The server can't tell that the height belongs to this bit and material. Touch the material from the panel again (Part 5) or probe again (Part 6), then home and plan the cut again |
| Homing sounds labored, or the bed doesn't move | **Press the emergency stop.** It ended in alarm 6 for us. A clamp screw may stick out under the bed and drag on the base. Look from below, fit shorter screws, then home again |
| "Run check_probe_clip first" | The clip check is older than 10 minutes, or never saw the circuit both closed and open. Repeat it (Part 6) |
| The Z probe ends with error 31 | Version 0.4.0 can't save the height it found. Update the server and probe again |
| Homing fails, but the axis did move | A limit switch may not be working. Ask Claude to run `check_limit_switches`, and press each switch by hand when asked |
| A connection test reports a fault | The USB line garbled a reply. Push both plugs in, remove any hub, move the cable away from the power cord, or try a short shielded cable. Test until several runs in a row are clean |
| "The machine must be homed first", or "moved, restarted or sat unused" | Normal after a break. Do the safety checks and home again |
| Claude can't reach the Cubiko tools | Usually the tunnel. Open it again (Part 3, step 2), then start a new Claude Code session. A session that started before the tunnel doesn't find it later |
| The tunnel command says the port is in use | It is probably already open. Try asking Claude for the status. If that fails, close the old tunnel with `pkill -f 8765:127.0.0.1:8765` and open it again |
| New tools are missing after an update | Start a new Claude Code session |
| "This client is not known to show the user an approval prompt" | Update Claude Code, and use Claude Code, not another app |
| Connection refused when you SSH to the Pi | SSH is off. On the Pi, run `sudo raspi-config nonint do_ssh 0` |
| The Mac can't find `PI_HOST.local` | This can happen after the Pi restarts. Run `hostname -I` on the Pi and use the first address in place of `PI_HOST.local`, also for the tunnel |
| The Pi 5 won't start or is unreliable | Try another power supply first |

Server logs are on the Pi: `sudo journalctl -u cubiko-mcp -n 50`.

**About USB faults:** we saw one garbled reply in a 600-question test on the first day. Twice, a command was rejected with error 2 right after connecting. That is probably a stray character at the start, but it isn't proven. Version 0.3.1 and later check for it separately, and seven tests in a row on 0.4.0 and 0.4.1 had no faults. A fault later in a session means a bad connection: don't cut until several tests in a row are clean. GRBL's USB link has no error checking. During a job, the server sends an unclear line again and stops the machine if it leaves its path.

## What works and what doesn't yet

| Feature | Status |
| --- | --- |
| Reading status and settings, backing up settings | Works on the real machine |
| Approval prompts | Work, through a Claude project and a Mac session |
| Homing | Works on the real machine, many times. It can't sense a jammed bed |
| 5 mm test on X, Y and Z | Works on the real machine, judged by eye |
| Soft limits | Can be turned on and off. Leave them off if you use the panel's Probe. Not tested with an out-of-range move |
| The panel's own Probe | Unreliable for us. Worked with soft limits off and at least 15 mm of bit showing, then ended in an alarm |
| Setting the height by touching the wood | Works, and gave the better cut |
| Distance and backlash checks | Built, simulator only. Need calipers |
| Clip check and Z probe | Work on the real machine from 0.4.1, on a copper board with the Height Map Alignment Cable |
| Surface map | Built, simulator only |
| Refusing a cut with an old height | New in 0.4.2, simulator only |
| Steps per mm correction, undoing a setting | Built, simulator only |
| Air run | Works on the real machine |
| Sending jobs, running the spindle, cutting | Two small jobs cut in wood with 0.3.0. One came out too deep, cause not proven. The other came out as planned, and the bit didn't slip |
| Screen on the Pi | Works on a real Pi 5 at its address. We didn't find it in the desktop menu |
| Audit log | Built. Nobody has read it with `cubiko-log` on a real Pi yet |
| Stopping a job when the server stops | Built in 0.4.0, simulator only |
| Big files, such as reliefs | New in 0.5.0, simulator only |
| More than one tool, pausing from chat | Not built |
| Reopening the tunnel after a Mac restart | Not automated |

## What to do next

These are the remaining calibration steps, in the recommended order. None has been run on a real machine, so treat each as a first try.

1. **X and Y distance:** 100 mm on X and 80 mm on Y, with calipers (`plan_distance_check`). A ruler isn't accurate enough.
2. **X and Y backlash**, with calipers (`plan_backlash_check`).
3. **Z distance (25 mm) and backlash**, with calipers.
4. **Surface map** of a bare metal board (`plan_surface_map`), right after probing it (Part 6). The cable moves with the machine, so check that it has room over the whole area.

Keep the bit out for steps 1 to 3. Only step 4 needs it in. Take your hands and calipers out and close the hood before you approve each reading, because the machine moves right after. We don't know yet whether opening the hood blocks movement, so never rely on it to.

## References

- [cubiko-mcp README](https://github.com/sergio-miranda-usa/cubiko-mcp#readme): the current commands and tools. If it disagrees with this guide, follow the README.
- [Cubiko manual (PDF)](https://genmitsu.s3.us-east-1.amazonaws.com/101-60-CUBK/Cubiko_Instruction_EN_DE_JP_250427.pdf)
- [Claude Code setup](https://code.claude.com/docs/en/setup)
