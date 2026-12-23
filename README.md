# cwastro

The software for the computer that runs the EQ6-R imaging rig: a ZWO ASIAIR
Pro (a Raspberry Pi 4 Model B, 4 GB, on ZWO's power board) rebuilt with an
open stack in place of ZWO's closed app, so it can be reached over SSH and
driven from scripts.

Status (2026-11-26): built and bench-tested indoors. Both cameras take
frames, the filter wheel moves, the 12 V outputs switch, the mount connects
and moves, the plate solver solves a 2019 frame from this scope and camera,
and PHD2 loops the guide camera. Nothing has been tested under the sky.

## Hardware

- ZWO ASIAIR Pro: Raspberry Pi 4 Model B Rev 1.4, 12 V input (2 A
  minimum), four switched 12 V outputs (3 A each).
- Boots from a 32 GB microSD. Image ZWO's original card before writing over
  it (the licence file lives on its boot partition); restoring that image
  brings the ASIAIR back.
- Attached gear: ZWO ASI1600MM Pro with the ZWO EFW (8 slots), ZWO
  ASI120MC-S guide camera on a 162 mm guide scope, Sky-Watcher EQ6-R Pro,
  Astro-Tech AT72EDII (430 mm).
- Filter slots: 1 L, 2 R, 3 G, 4 B, 5 OIII, 6 SII, 7 Hα, 8 empty. INDI's
  slot names are still its defaults, so frame headers name the wrong
  filters.
- **One of the Pi's two black USB 2.0 ports is dead** (the kernel's
  `1-1.4`). Use the other black port, the blue ports, or the hub on the back
  of the ASI1600.
- The EQ6-R has no USB port. It is reached through the SynScan hand
  controller in PC Direct Mode (its USB socket, a Prolific serial port, 9600
  baud) or with a USB EQDIR cable in the HAND CONTROL socket.

## What is on the box

- Raspberry Pi OS Lite (trixie, 64-bit), hostname `cwastro`, user `cwage`,
  SSH by key only, Ethernet and Wi-Fi by DHCP.
- INDI 2.2.5, built from source: `indi_asi_ccd` (both cameras),
  `indi_asi_wheel`, `indi_eqmod_telescope`, `indi_asi_power` (the 12 V
  outputs, through `pigpiod`). `indiserver` starts at boot on port 7624,
  with no authentication.
- PHD2 2.6.14, built from source, running at boot on a virtual display
  (`:99`) and driven through its server on port 4400. Its window can be seen
  over VNC on localhost:5900, reached through an SSH tunnel.
- astrometry.net with the Tycho-2 index files.

## Layout

- `cloud-init/`: first-boot setup copied to the card's boot partition
  (user, keys, hostname, a network self-report for when the box is not
  reachable). `user-data.example` is the template; the real `user-data`,
  with your SSH keys in it, is not tracked.
- `provision/`: `card.py` writes and verifies a card from the workstation
  without sudo; `write-bootfs.sh` copies the first-boot files;
  `install-indi.sh`, `install-phd2.sh` and `install-tools.sh` run on the Pi,
  in that order; `install-network.sh` after Wi-Fi is joined.
- `systemd/`: `pigpiod`, `indiserver`, `xvfb`, `phd2`, `x11vnc`, and
  `wifi-watchdog` (a service and a one-minute timer).
- `config/`: PHD2's equipment profile; a journald drop-in that keeps the
  system log across reboots.
- `tools/`: scripts that run on the Pi.
  - `startup.py`: connect every device after a boot and report the rig's
    state. INDI starts its drivers at boot but leaves devices disconnected.
    It also sends the mount the time and checks the mount's sidereal time
    against the true one (`--clock` does only that, at any time). It
    switches on the cooler's 12 V output before the camera connects, and
    unparks the mount (which connects parked after `endnight.py`) once its
    clock checks out.
  - `indi.py`: read and set INDI properties, take frames to a folder.
  - `flats.py`: flats and dark-flats, with the exposure found per filter.
  - `solve.sh`: plate-solve a main-camera frame.
  - [nbsolve.py](tools/nbsolve.py) tests how short a narrowband GoTo
    exposure can be on [previously captured data](#narrowband-solve-trials).
  - `phd2.py`: PHD2 from the command line (state, connect, loop, guide,
    guiding statistics, dither).
  - `stars.py`: find stars in a frame and measure their width (half-flux
    diameter and FWHM) and shape. numpy only.
  - `focus_page.py`: a live focus page for a phone. The focuser here is
    turned by hand, so the Pi reads a small box round a bright star and
    serves the star enlarged with its half-flux diameter as a big number
    that falls as focus improves. `--simulate FRAME.fits` runs it with no
    hardware.
  - `focuswatch.py`: measures every new sub in a folder and raises an alert
    when the stars have grown soft against the night's best through the same
    filter, so you know when to go out and refocus. Alerts go to an ntfy
    topic when `NTFY_TOPIC` is set in `~/.config/cwastro/env` on the box
    (not tracked here; on ntfy.sh the topic name is the secret).
    `--test-alert` sends one test page.
  - `polar_page.py`: polar alignment by plate solving, as a phone page on
    port 8081. Three frames with RA turned between them give the RA axis;
    after that every solve shows the altitude and azimuth error live while
    the bolts are turned. Polaris does not have to be in view.
  - `goto.py`: slew to a J2000 position, plate-solve a short frame, sync and
    slew again until the target is centred. It solves through the filter in
    place (10 s at gain 200 through narrowband), so it never moves the wheel
    unless `--solve-slot` asks it to.
  - `capture.py`: a run of frames with the main camera into
    `~/frames/<evening>/NAME/`, until a time or a count, or until the file
    `~/frames/STOP` appears. One log line per frame in the folder's
    `capture.log`. `--dither N` has PHD2 dither before every Nth frame and
    waits for guiding to settle, so the sensor's fixed pattern does not stack
    up on the same pixels.
  - `blocks.sh`: `capture.py` through a list of filter blocks, each until its
    own end time. Dithers every 2nd frame unless `DITHER` says otherwise.
  - `darks.sh`: darks with the scope capped, after the sensor has settled at
    the set point.
  - `filter_survey.sh` and `filter_compare.py`: a few frames through every
    filter, then sky level, star width and star colour compared between
    slots (how slots 5 and 6 were told apart).
  - `live_view.py`: each new frame as it lands, stretched and measured, as a
    page on port 8083.
  - `endnight.py`: ends the night on the box itself, so a dropped network
    cannot stop it: ends the capture run after the frame in hand, stops
    PHD2, parks the mount, warms the camera in steps and switches the cooler
    off. `--at HH:MM` waits until then; start it as a user unit
    (`systemd-run --user --unit=endnight ~/cwastro/tools/endnight.py --at
    05:00`), which needs linger on (`sudo loginctl enable-linger cwage`).

## Offline recovery tests

From the repository root, use Python 3.10 or newer with NumPy and Astropy.

```sh
python3 -B -m unittest discover -s tests -p test_rig_recovery.py
```

The tests use an in-memory INDI property store and a simulated clock.
They check retries, reconnects and driver restarts on a stuck wheel, cooler
power before camera connection, the mount clock check and GoTo exposure
selection. A failed solve must restore the original filter and gain.
The simulated driver records restart requests and the tests block real
subprocesses. The suite requires no running services or hardware.

## Rebuilding from scratch

1. On the workstation: copy `cloud-init/user-data.example` to
   `cloud-init/user-data` and add your SSH public keys. Then
   `provision/card.py flash /dev/sdX IMAGE.img.xz` with a Raspberry Pi OS
   Lite arm64 image, and `provision/write-bootfs.sh` on the mounted boot
   partition.
2. Boot the Pi on Ethernet; it sets itself up from `cloud-init/`.
3. Copy this repo to `~/cwastro` on the Pi and run `install-indi.sh` (about
   45 minutes), `install-phd2.sh` (about 20) and `install-tools.sh`.
4. Join Wi-Fi by hand: `sudo nmcli device wifi connect SSID --ask`, then
   run `install-network.sh`: the journal kept on the card (200 MB cap),
   NetworkManager retrying forever with power saving off, and the Wi-Fi
   watchdog (`tools/wifi-watchdog.sh`, installed as
   `/usr/local/sbin/cwastro-wifi-watchdog`).

## Things learned the hard way

- The 12 V outputs are off after every boot. `ASI Power` port index 0-3 is
  the output marked 1-4; set its device type before switching it on.
- Always shut down with `sudo systemctl poweroff` before cutting power.
- INDI builds with warnings as errors, and gcc 14 trips one: build with
  `-DFIX_WARNINGS=OFF`.
- The hand controller's USB link needs a good cable; an intermittent one
  looks like a dead port.
- EQMod's sidereal time can be wrong when it connects although its UTC
  reads right: 3.4 h fast on 2026-12-11, 320 s fast on 2026-12-19. The Pi
  has no clock battery, boots on the time it shut down, and NTP corrects it
  some seconds after INDI has started. Re-sending the time puts it right;
  `startup.py` does that and checks it.
- `pgrep -f NAME` matches any process whose command line contains NAME,
  including the SSH session's shell that started the script: match the
  interpreter and the script exactly, as `endnight.py` does.
- User units die with the SSH session unless linger is on for the user.
- The Wi-Fi can drop and stay down for hours while the box goes on imaging
  (twice on 2026-12-19; back only after a power cycle). `install-network.sh`
  sets NetworkManager to retry forever with power saving off, and the
  watchdog reconnects, cycles the radio and reloads the driver when the
  router stops answering (never a reboot: that would end a capture run).
  Anything that must happen at night has to run on the box itself.
- Raspberry Pi OS keeps the journal in memory only
  (`40-rpi-volatile-storage.conf`), so a reboot erases the evidence of what
  went wrong; `config/journald-persistent.conf` overrides it. After
  restarting journald, `journalctl --flush` moves it onto the card.
- The ASI1600's cooler switch (`CCD_COOLER`) may be missing from INDI. A
  `CCD_TEMPERATURE` set point runs the cooler without it, and `endnight.py`
  then judges the cooler by output 1 and its power. Switch output 1 on
  before the camera connects (`startup.py` does): connected the other way
  round on 2026-12-19, a -10 C set point ran on past -19 C until the camera
  was reconnected. The cooler can then start by itself: the driver's saved
  config (`~/.indi/ZWO CCD ASI1600MM Pro_config.xml`) holds `CCD_COOLER`
  On and applies it whenever the camera connects, toward a set point that
  INDI does not show.
- The filter wheel's housing is not sealed, and on a frosty night its
  carousel freezes: on 2026-12-19/20, at about 0 C, moves first slowed
  (12 s) and then failed altogether, and neither a reconnect nor a fresh
  driver freed it. Warm, it moves in 2-5 s. On cold nights set the filter
  at dusk and leave it: `goto.py` solves through it, and `indi.set_filter`
  leaves a wheel that is already at the slot alone. A move that fails is
  sent again, then the driver is reconnected, then restarted.

## Narrowband solve trials

Run from the repository root on a machine with NumPy, Astropy, the
astrometry.net `solve-field` command and the same indexes used by GoTo.
Pass a dark followed by any number of linear monochrome lights. Append
`@SECONDS` to simulate a shorter exposure. All paths are read-only.

```sh
python3 tools/nbsolve.py dark.fits light.fits light.fits@10 light.fits@5
```

The tool takes the median dark level as a pedestal and checks image size
and any shared gain, offset and binning metadata. Lights need `EXPTIME`
in seconds, `OBJCTRA` in hours and `OBJCTDEC` in degrees. The tool bins
the frame like GoTo, uses the header position as a solve hint and tries
a blind solve if needed. It prints the sky level above the pedestal,
elapsed time and offset from the hint. Exit status 1 means at least one
trial failed to solve. No INDI connection or site coordinates are needed.

The defaults model 16-bit ASI1600 data at gain 200. Adjust `--scale`
(arcseconds per input pixel), `--adu-per-electron` and `--read-noise`
(RMS electrons) for other setups. At exposure fraction *k*, scaling the
pixels above the pedestal retains *k*² of the input variance. The
simulation adds Gaussian noise to bring the estimated shot variance to
*k* of the original and the read variance back to its original level.
Keep the same input order and `--seed` for repeatability. Saturated stars
and trailing cannot be undone. Confirm the margin on actual short exposures.

The synthetic tests use a known sky projection in place of the external
solver. They need no indexes.

```sh
python3 -B -m unittest discover -s tests -p test_nbsolve.py
```

## Scope

This is one person's rig, written down so it can be rebuilt. The user name
(`cwage`), the hostname and the device names are hard-coded for it. First
light was 2026-12-11: polar alignment by plate solving, GoTo, guiding at
about 1″ RMS and a night of narrowband frames.

## Licence

MIT; see `LICENSE`. The scripts here build INDI, PHD2 and astrometry.net,
which carry their own licences, and include none of their code.
