# III CLI

The III CLI is a convenience layer for direct developer work on the aircraft.
It intentionally does not implement release bundles, signing, a receiver,
enrollment, replay nonces, or qualification gates.

The standalone workspace installer (`scripts/install_gc.py --profile dev` or
`--profile deploy`) also installs this CLI natively on a Linux x86_64 ground
computer. Its `~/.local/bin/iii` wrapper selects the installed checkout.

## The runtime host and its profile

Every command that acts on a runtime host takes it from `--host`, else from
the host this computer stores (`iii host set <host>`, `iii host show`,
`iii host clear`; `iii host provision` stores the host it provisions, in
`~/.config/iii/host.json`). With neither, runtime commands (system, mission,
config, flight-data, viz, payload, overview, api) act on the local runtime,
the checkout-labeled SIM devcontainer, and Pi-only commands (deploy, px4,
opti-track, host inspect/provision/clock sync) refuse. Runtime commands to a
Pi go over SSH after a CLI source-identity check that also reads the profile
provisioned on the Pi (`III_SYSTEM_PROFILE` in its `/etc/iii/runtime.env`);
the Pi then sources that profile's setup. No command selects the profile:
`iii host provision --profile` chooses it once. Refusals and failures say
which host was used and whether it came from `--host` or the stored host.
Inside the devcontainer or Pi, source the local `setup/` profile and run `iii`
directly without a remote hop. `iii qgc` operates the host-native
pinned QGroundControl service; `iii api` controls the selected runtime API
service, and `iii flight-data` shows the flights the selected runtime
records (rosbag, III logs and PX4 logs per flight) and pulls them here.

## Direct aircraft loop

```bash
iii host provision --host iii.local --profile real   # also stores iii.local
iii deploy dev --build --restart
iii host inspect
iii px4 inspect
```

When a `.local` host such as `iii.local` does not resolve (mDNS can be slow
right after the Pi boots), the Pi-facing commands retry once and then use the
address the name last resolved to, with one `Note:` line; SSH verifies that
address against the name's known host key (`HostKeyAlias`). Without a
remembered address they are refused with `III_HOST_UNRESOLVED`; pass the Pi's
IPv4 address with `--host`. See the workspace's
`docs/ground-computer-installation.md`.

There is no built-in default host: store one (`iii host set iii.local`, or a
`10.42.0.15` address) or pass `--host`. On the workstation USB Ethernet cable
the Pi also publishes `iii-wired.local` (that link only, address `10.42.0.15`);
`--host iii-wired.local` makes a command take the cable while the Pi is also
on Wi-Fi. See the workspace's `docs/host-provisioning.md`.

`iii deploy dev` uses normal SSH and rsync to synchronize the clean direct
children of `src/`, plus `setup/`, `scripts/`, `tools/`, and `deployment/`, into
`/home/iii/ws`. By default, source-only deploys leave dirty source components
local; `--build` includes all dirty source components to match the cross-built
install tree. Use
`--path src/<component>` to deliberately synchronize a work-in-progress
component. Add `--mirror` only when the remote workspace should exactly match
the selected local source. `--dry-run` previews a command without
connecting or copying.

Human `deploy dev` runs print the target, workspace, and plan first, followed
by a `[start]` and a `[done]`/`[fail]` line with the elapsed time for each
stage: the cross-build, Pi workspace setup, source sync, install sync, Pi CLI
installation, restart, and boot: the restarted system daemon boots III by
itself on a provisioned Pi (never the stack) and the deployment waits up to
180 s for that and reports it (booted, held down by an operator shutdown,
auto-boot off, or not booted with the reason, which fails the deployment).
With `--parameters defaults` a "vehicle reading" wait and the parameter sync
follow (the workspace's `docs/build-and-environments.md`). After syncing, deployment installs
`/usr/local/bin/iii` and `$HOME/.local/bin/iii` for the SSH login as links to
the workspace entry point (`/home/iii/.local/bin/iii` for the default account),
then verifies `iii --help` over SSH before any requested restart.

While a stage runs, a terminal shows one live line with what is happening and
for how long. During `--build` it names the cross-build's phase (starting the
builder, building packages, the Micro XRCE-DDS agent, finishing the install
tree); while colcon builds it shows packages done/total, the packages building
now with their elapsed time and make/CMake percentage, and an estimate of the
remaining time from earlier builds. Each finished package gets a line with its
duration and whether it was rebuilt or up to date; a failed package gets a
`[FAILED]` line with its colcon log and its first error lines. The syncs show
rsync's files, bytes, and rate (`--info=progress2`). The run ends with one
summary line, for example:

```text
[start] cross-build log=/home/ffn/.local/state/iii/developer-deployments/logs/command-….log
  builder started (3.0 s)
  [ 1/16] dynmsg up to date (0.5 s)
  …
  [13/16] iii_drone_core rebuilt (1 min 48 s)
  building 13/16 · iii_drone_mission 51 s 40% · about 2 min 55 s left · 4 min 10 s in all
```

```text
Deployment finished in 9 min 12 s: cross-build 7 min 20 s (8 of 16 packages rebuilt, 8 up to date); synced 1,268 files changed, 121.5 MB; restart 6.2 s.
```

When the progress stream (stderr) is not a terminal there is no live line:
the stage and package lines remain and a plain heartbeat follows every 20 s.
`--json` keeps stdout machine-readable and writes no progress; the receipt and
the JSON payload carry the same `totals` (time per stage, packages rebuilt and
up to date, bytes and files synced). The estimate uses
`cross-build-timings.json` beside the deployment receipts, which each
successful cross-build updates (the first one starts from the builder's own
colcon logs). Command output is kept unchanged in the deployment receipt's
adjacent `logs/` directory; failures show the command, log path, and a short
diagnostic tail.

`iii deploy build` runs that cross-build alone, without deploying: the same
`scripts/build/cross_compile_arm64.sh`, builder image, CPU and memory caps,
output (`.cache/iii/arm64-cross`, or `III_CROSS_OUTPUT_DIR`) and ccache, with
the same live progress, including the Micro XRCE-DDS agent. It changes only
that local cache: no SSH, rsync, Pi contact, restart or vehicle gate, and it
needs no environment profile. `--parallel-workers N` is passed to the script
(default `III_CROSS_PARALLEL_WORKERS` or 2). The result names the packages
rebuilt and up to date and the time taken, and its `Next:` is
`iii deploy dev --build`, whose cross-build then finds the
packages up to date and only synchronizes. A failure lists each failed
package with its colcon log and the cross-build log:

```text
ARM64 runtime cross-built on this computer in 7 min 20 s: 8 of 16 packages rebuilt, 8 up to date. Nothing was sent to the Pi.

Packages: 8 of 16 packages rebuilt, 8 up to date (rebuilt: iii_drone_core, …)
Micro XRCE-DDS agent: up to date
Install tree: /home/ffn/Workspace/III-Drone-ros2-ws/.cache/iii/arm64-cross/install
Log: /home/ffn/.local/state/iii/developer-deployments/logs/command-….log

Next:
  iii deploy dev --build (changes the system)
      Synchronize this build to the Pi (give another Pi with --host); its cross-build finds the packages up to date and only the sync runs.

Result: OK — iii deploy build
```

## Flight data

`iii flight-data status|list|info|pull|px4-logs|clear` reads the flights the
system daemon records on the runtime host (one per flight: rosbag, III logs,
PX4 logs) and copies them to `flight-data/<profile>/` here. `pull` first has
the daemon download the selected flights' PX4 logs still on PX4's SD card,
refused unless the aircraft is disarmed and landed and III's PX4 arming check
refuses arming meanwhile (III booted and started). The workspace's
`docs/flight-data.md` is the reference.

A PX4 log of a pilot-only flight (flown while III was not booted) belongs to
no flight and is pulled only by name:

```bash
iii flight-data px4-logs
iii flight-data pull --px4-log latest-flown
iii flight-data pull --px4-log 12 --px4-log 2026-12-04T14:06:04Z
```

`px4-logs` lists PX4's logs (id, close time, size, the flight each ends in or
`no flight`, on the host, here) without downloading anything. `--px4-log`
(repeatable) takes `latest`, `latest-flown` (the newest log holding a flight:
the daemon walks back, downloading one candidate at a time, at most 5), a log
id, or a UTC time (the log closed nearest it within `--px4-log-tolerance`,
default 60 s; refused when ambiguous). A log of no flight lands in
`flight-data/<profile>/px4-only/<UTC close time>Z.ulg` on the host and here; a
file already here is compared by checksum and never overwritten, and each
copied log is noted as pulled on the host so its retention may delete it.
Alone, `--px4-log` pulls only the logs named; with `--latest`, `--name`,
`--all` or `--since` the flights too. Without III booted and started the pull
is refused and names `iii system boot` and `iii system start`.

## Configuration parameters

`iii config status|diff|get|history|snapshot list|snapshot pull` read a
profile's parameters on the runtime host through its Runtime API (`--host`,
else the stored host, else the local API) and write nothing there; `snapshot
pull` creates new files under `config-snapshots/<profile>/` and never replaces
one. `iii config adopt` goes the other way from `iii config sync`: it takes
values from the Pi's live set, a snapshot on it or a pulled file into this
checkout's tracked default, in place, regenerates the Configuration package
manifest's hashes and checks them with the package's own contract check. It
writes nothing to the Pi and commits nothing:

```bash
iii config status --profile opti_track --host iii.local
iii config diff --profile opti_track --host iii.local --node /control/maneuver_controller
iii config adopt --profile opti_track --host iii.local \
  --parameter '/control/maneuver_controller/cable_landing_line_pid_along_k*' --dry-run
```

`iii config sync --profile P --mode defaults` writes this checkout's tracked
default into the runtime host's living default set (after saving the replaced
set as `snapshots/pre_sync_*.yaml`) and selects it. With the stack started it
goes through the configuration server like a GUI Apply: runtime-changeable
values apply at once, boot-only values when their node starts next; with III
shut down, or booted with the stack stopped (the state after every daemon
start on a Pi), it writes the files; a configured but inactive server refuses. On `real` and `opti_track` it is refused unless PX4
reports the aircraft disarmed; `--force` passes only a vehicle state that
cannot be read, never an armed one (section 7.1 of
`docs/configuration-system.md`).

The workspace's `docs/configuration-system.md` (section 7.2) describes the
sources, the shared `real`/`opti_track` and `sim`/`hil` defaults and the adopt
flow.

`iii host image write --image <image> --device /dev/<device>` writes a supplied
Pi image directly. It has no image signing or staging protocol.

`iii host provision --profile hil|real|opti_track` writes the aircraft
runtime environment, including the stack's ROS 2 domain (`--ros-domain-id`,
default 42; the flight controller's `UXRCE_DDS_DOM_ID` must equal it). For a
lab or field Wi-Fi network, add `--wifi-ssid <ssid>` and either
`--wifi-psk-file <owner-only file outside the checkout>` or the interactive
passphrase prompt, plus `--wifi-country <CC>` where needed. The passphrase
reaches Ansible only through a temporary owner-only variables file and is
stored only on the Pi. `real` and `opti_track` require a Wi-Fi client and each
keep their own on the Pi: give it once, and later provisioning of that profile
activates it again. For `hil` it is optional, and `--remove-wifi` removes it.

A run on an already provisioned Pi, such as a profile switch, skips the package
work the Pi provably has (every package installed, universe and the ROS source
configured); profile-dependent settings still converge. `--full` forces the
package-source refresh, an `apt update` and the install check over every
package. The run summary names the slowest tasks. See
`docs/host-provisioning.md` in the workspace.

`iii host provision`, `iii deploy dev` and `iii deploy missions` end by
restarting the system daemon and the Runtime API. On `real` and `opti_track`
they are refused unless the aircraft is provably disarmed and landed and the
SSH session to the Pi runs over Ethernet (a Pi on `hil` or without a profile
passes both). The Pi decides the link from the session's client address
(`SSH_CONNECTION`) and `ip -o route get <client>`: a physical non-wireless
interface (onboard, USB adapter or USB gadget) or loopback is Ethernet; Wi-Fi,
cellular, tunnels, bridges and an unreadable route are not, and the refusal
names the interface. `--force` proceeds over a non-Ethernet session and when
the vehicle state cannot be read, with a warning result (exit 10), never when
the aircraft is reported armed or in flight. The result and its JSON report
the link (`vehicle_gate.link`).

`iii px4 param-baseline --profile hil|real|opti_track --host <pi>` brings the
flight controller to the profile's PX4 baseline (the standalone parameter
file `deployment/px4/parameters/<profile>.params`): it shows
the differing parameters, writes them after confirmation, reboots the flight
controller and verifies. It goes through the Pi's MAVLink link when the Pi
runs the same profile, otherwise over the flight controller's USB port on this
computer, and refuses unless PX4 reports disarmed and landed. On `real` and
`opti_track`, `iii system boot` and `iii system start` are refused while the
flight controller differs from the baseline.

`iii px4 param-baseline --profile <profile> --adopt [--add NAME ...]
[--snapshot] --host <pi>` goes the other way: it reads the flight controller
over the same path (the Pi's `GET /cli/px4/parameters`, or USB), shows
`NAME: baseline → flight controller`, and after confirmation writes the flight
controller's values into the baseline files of this workspace checkout, in
place (only the value field; comments, order and types stay). It only reads
the flight controller: it never writes to it and never reboots it. A
parameter `real` and `opti_track` both hold with the same value is adopted
into both; `hil` is never shared. `--add NAME` appends a parameter the
baseline lacks (named profile only), `--snapshot` also saves every parameter
to `deployment/px4/snapshots/<profile>-<date>.params` (never overwritten).
`--dry-run` retains the plan with the exact values read; confirming it is
refused if they changed since. It never commits, and it refuses on the Pi's
own CLI. See `docs/px4-parameter-baselines.md` in the workspace.

`iii px4 reboot --host <pi>` reboots the flight controller through the Pi's
PX4 link (the system daemon sends it), for parameters that only take effect
after a reboot. It is refused (exit 20, with the reason and how to resolve it)
unless PX4 reports the aircraft disarmed and landed, no mission or custom
operation is active, no PX4 log downloads, no parameter baseline is being
written, no lifecycle command runs and III's flight stack is stopped.
`--force` proceeds only when the vehicle state cannot be read, never when
the aircraft is armed or in flight. `--restart-iii` stops III, reboots and
starts III again. The command waits until PX4's heartbeat and parameters are
back and reports how long that took; `--dry-run` only reports whether it
would go ahead. When `iii px4 param-baseline` writes parameters through the
Pi but may not reboot (for example, III is running), it names
`iii px4 reboot` as the next action.

`iii overview status` shows the stored powerline overview and pylon endpoints
of the runtime host's profile: whether each is usable now, its capture record
(UTC capture time and age, profile, RTK fix with eph/epv, flight) and why it is
not usable. It warns about a capture older than 12 h, which may come from an
earlier RTK base session. `iii overview clear powerline|pylons|all` removes them
(memory, file and backup). Both are routed to the runtime host like
`iii mission`. The workspace's `docs/field-inspection-operations.md` (Stored
overviews) has the capture procedure.

`iii payload gripper close|open [--bench]` commands the magnetic charger
gripper through the charger/gripper node on the runtime host (routed there
like `iii system`). `close` arms it (always accepted); `open` goes through the
node's gate, which refuses it unless the board already reports OPEN or PX4
reports the aircraft armed and airborne with upward thrust, and prints the
node's reason. Neither sets the operator override, which is the GUI's alone. `open --bench` is the bench override for an aircraft disarmed
on a stand on the ground (props off, a test conductor latched, a person
holding it): it needs an operator at a terminal (refused with `--json`,
`--non-interactive`, `--confirm`, a non-terminal stdin or `III_AGENT_TOOL`;
routed with `ssh -tt`), checks PX4 disarmed and landed, Core on the ground, no
mission or cable mission mode, the open flight and the flight-data timelines
(no cable landing since the last disarm with the gripper open), prints a
`BENCH OVERRIDE` warning, asks for the service's confirmation sentence typed
exactly, checks again and calls `/payload/charger_gripper/bench_open` once.
The workspace's `docs/ground-control-and-operator-tools.md` has the procedure
and `docs/charger-gripper-safety.md` the rules.

`iii host clock sync [--host <pi>] --confirm` runs on the ground computer
(ground control calls it for an aircraft whose clock is unsettled). It reads
the aircraft's profile from its runtime API (the provisioned one) and acts only
on `real` and `opti_track`. It refuses unless the runtime API shows the aircraft
disarmed and landed, steps a Pi that follows a time source, otherwise adds this ground
computer as a runtime-only chrony source on the Pi (its chrony must `allow` the
Pi), and exits 0 only once chrony reports `Leap status: Normal` within 0.1 s,
in at most 40 s.

The system, mission, and configuration commands remain available for normal
runtime inspection and development. PX4 inspection is read-only and uses the
profile provisioned on the Pi unless `--profile` selects one; for real and
OptiTrack it also requires a `/fmu/out/vehicle_status_v1` sample in the
provisioned ROS domain. Explicit PX4 firmware and parameter changes stay in
PX4 and QGroundControl tooling.

## License

MIT, see [LICENSE](LICENSE).
