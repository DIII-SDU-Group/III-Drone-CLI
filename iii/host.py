"""Straightforward developer-host provisioning and removable-media helpers."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Mapping, Sequence, TextIO

from . import arming_lease, gc, gc_pin, host_resolution, mission_selection_reset, runtime_boot, stored_host, vehicle_gate
from .flight_data import Progress, _duration
from .result import CommandResult, Finding, NextAction, Outcome


# Provisioning defaults mirrored from deployment/ansible/vars. The flight
# controller's UXRCE_DDS_DOM_ID must equal the provisioned stack domain.
STACK_ROS_DOMAIN_DEFAULT = 42
# The OptiTrack lab gateway publishes motion capture in ROS domain 0
# (docs/opti-track-lab-readiness.md). The opti_track pose relay bridges it into
# the stack domain, so the two must differ.
OPTI_TRACK_LAB_ROS_DOMAIN = 0
# A preview never reads or writes the Wi-Fi secret; it shows this instead.
WIFI_VARIABLES_PREVIEW = "@<private 0600 Wi-Fi variables file>"
WIFI_INPUT_INVALID = "III_DEVELOPER_HOST_WIFI_INPUT_INVALID"
WIFI_REQUIRED = "III_DEVELOPER_HOST_WIFI_REQUIRED"
# The playbook runs minutes before it restarts the daemon (more with --full).
PROVISION_ARMING_LEASE_S = 900.0
# real and opti_track each keep their own Wi-Fi client on the Pi, in a root-only
# slot file; provisioning activates the slot of the provisioned profile. These
# mirror iii_wifi_slot_* in deployment/ansible/vars.
WIFI_SLOT_PROFILES = ("real", "opti_track")
WIFI_SLOT_DIRECTORY = "/etc/iii/wifi"
WIFI_ACTIVE_FILE = "/etc/netplan/85-iii-wifi.yaml"
# The direct workstation link: any USB Ethernet adapter on the Pi (Ubuntu names
# them enx<MAC>), exactly one static IPv4 address, no DHCP, with the ground
# computer's shared connection (10.42.0.1) as default route and DNS server.
# These mirror iii_workstation_* in deployment/ansible/vars, which provisioning
# writes to /etc/netplan/70-iii-workstation.yaml.
WORKSTATION_INTERFACE_NAME = "enx*"
WORKSTATION_HOST_ADDRESS = "10.42.0.15"
WORKSTATION_PREFIX_LENGTH = 24
WORKSTATION_GATEWAY = "10.42.0.1"
WORKSTATION_ROUTE_METRIC = 100
# Published by the Pi (iii-wired-mdns.service) on that link only.
WIRED_MDNS_NAME = host_resolution.WIRED_HOST
ROS_DOMAIN_INVALID = "III_DEVELOPER_HOST_ROS_DOMAIN_INVALID"
RIGID_BODY_INVALID = "III_DEVELOPER_HOST_RIGID_BODY_INVALID"
# The Runtime API identity provisioning writes (III_RUNTIME_API_ID and
# III_RUNTIME_API_SYSTEM_ID); the GUI pins it in ~/.config/iii-ground-control.env.
RUNTIME_ENV_TEMPLATE = "deployment/ansible/roles/runtime_control_plane/templates/runtime.env.j2"
GC_PIN_RESTART_FAILED = "III_GC_PIN_RESTART_FAILED"
STORED_HOST_UPDATED = "III_STORED_HOST_UPDATED"
STORED_HOST_INVALID = "III_STORED_HOST_INVALID"
GUI_HOST_UPDATED = "III_GC_HOST_UPDATED"


class WifiInputError(ValueError):
    """A Wi-Fi provisioning input is unusable. Messages never contain secrets."""


@dataclass(frozen=True)
class WifiRequest:
    ssid: str
    # None only for a preview, which never asks for or reads the secret.
    passphrase: str | None
    regulatory_domain: str
    # The network does not broadcast its SSID; the Pi probes for it by name.
    hidden: bool = False


def _rigid_body_id(value: str) -> int:
    try:
        rigid_body_id = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a Motive rigid-body ID: {value!r}") from None
    if not 0 <= rigid_body_id <= 999999:
        raise argparse.ArgumentTypeError(f"a Motive rigid-body ID is a non-negative integer, got {value}")
    return rigid_body_id


def _ros_domain_id(value: str) -> int:
    try:
        domain = int(value, 10)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid ROS domain ID: {value!r}") from None
    # 0..101 is the portable ROS 2 domain range on Linux.
    if not 0 <= domain <= 101:
        raise argparse.ArgumentTypeError("the ROS domain ID must be within 0..101")
    return domain


def _validate_wifi_ssid(ssid: str) -> str:
    if not 1 <= len(ssid.encode("utf-8")) <= 32:
        raise WifiInputError("the Wi-Fi SSID must be 1 to 32 bytes long")
    if any(ord(character) < 32 or ord(character) == 127 for character in ssid):
        raise WifiInputError("the Wi-Fi SSID must not contain control characters")
    return ssid


def _validate_wifi_passphrase(passphrase: str) -> str:
    """Accept a WPA2 passphrase or a raw 64-digit hexadecimal PSK."""

    if re.fullmatch(r"[0-9A-Fa-f]{64}", passphrase):
        return passphrase
    if 8 <= len(passphrase) <= 63 and all(32 <= ord(c) <= 126 for c in passphrase):
        return passphrase
    raise WifiInputError(
        "the Wi-Fi passphrase must be 8 to 63 printable ASCII characters "
        "or a 64-digit hexadecimal PSK"
    )


def _read_wifi_passphrase_file(path: Path, workspace: Path) -> str:
    resolved = path.expanduser().resolve()
    if resolved == workspace or workspace in resolved.parents:
        raise WifiInputError(
            "keep the Wi-Fi passphrase file outside the III checkout so it can never be committed"
        )
    try:
        status = resolved.stat()
    except OSError as exc:
        raise WifiInputError(
            f"cannot read the Wi-Fi passphrase file {resolved}: {exc.strerror}"
        ) from None
    if not stat.S_ISREG(status.st_mode):
        raise WifiInputError(f"the Wi-Fi passphrase file {resolved} is not a regular file")
    if status.st_mode & 0o077:
        raise WifiInputError(
            f"restrict the Wi-Fi passphrase file to its owner first: chmod 600 {resolved}"
        )
    try:
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise WifiInputError(
            f"cannot read the Wi-Fi passphrase file {resolved} as UTF-8 text"
        ) from None
    # Only the first line counts; strip its line terminator, nothing else.
    first_line = text.split("\n", 1)[0]
    return first_line[:-1] if first_line.endswith("\r") else first_line


def _wifi_request(
    args: argparse.Namespace, workspace: Path, *, dry_run: bool
) -> WifiRequest | None:
    ssid = getattr(args, "wifi_ssid", None)
    psk_file = getattr(args, "wifi_psk_file", None)
    country = getattr(args, "wifi_country", None)
    hidden = bool(getattr(args, "wifi_hidden", False))
    if ssid is None:
        if psk_file is not None or country is not None or hidden:
            raise WifiInputError(
                "--wifi-psk-file, --wifi-country and --wifi-hidden need --wifi-ssid"
            )
        return None
    ssid = _validate_wifi_ssid(ssid)
    regulatory_domain = ""
    if country is not None:
        if not re.fullmatch(r"[A-Za-z]{2}", country):
            raise WifiInputError("--wifi-country must be a two-letter ISO 3166 country code")
        regulatory_domain = country.upper()
    if psk_file is not None:
        passphrase = _read_wifi_passphrase_file(psk_file, workspace)
    elif dry_run:
        return WifiRequest(ssid, None, regulatory_domain, hidden)
    else:
        # Under --non-interactive the runner turns this prompt into a typed
        # required-input result instead of blocking.
        passphrase = getpass.getpass(f"Wi-Fi passphrase for {ssid!r}: ")
    return WifiRequest(ssid, _validate_wifi_passphrase(passphrase), regulatory_domain, hidden)


def _write_wifi_variables(directory: Path, request: WifiRequest) -> Path:
    """Write the Wi-Fi extra-vars owner-only, so the secret is never in argv."""

    path = directory / "wifi.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(
            {
                "iii_wifi_ssid": request.ssid,
                "iii_wifi_psk": request.passphrase,
                "iii_wifi_regulatory_domain": request.regulatory_domain,
                "iii_wifi_hidden": request.hidden,
            },
            stream,
        )
    return path


def _provision_input_error(code: str, message: str, field: str) -> CommandResult:
    return CommandResult(
        command="iii host provision",
        outcome=Outcome.USAGE_ERROR,
        summary="Developer host provisioning input is invalid; nothing was run.",
        code=code,
        findings=(Finding(code, message, field=field),),
        next_actions=(
            NextAction(("iii", "host", "provision", "--help"), "Review the provisioning options."),
        ),
    )


def _wifi_slot_problem(target: str, profile: str) -> str | None:
    """Why the Pi has no stored Wi-Fi client for this profile, or None.

    A client that was provisioned for the same profile before slots existed is
    still the active netplan file; provisioning adopts it as the slot.
    """

    slot = f"{WIFI_SLOT_DIRECTORY}/{profile}.yaml"
    script = (
        f"sudo -n test -s {shlex.quote(slot)} && echo III_WIFI_SLOT_PRESENT && exit 0; "
        "provisioned=$(sed -n 's/^III_SYSTEM_PROFILE=//p' /etc/iii/runtime.env 2>/dev/null | head -n 1); "
        f'[ "$provisioned" = {shlex.quote(profile)} ] && sudo -n test -s {WIFI_ACTIVE_FILE} '
        "&& echo III_WIFI_SLOT_PRESENT; exit 0"
    )
    completed = subprocess.run(
        ["ssh", *host_resolution.ssh_options_for_target(target), target, script],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip().splitlines()
        return "the Pi could not be queried for its stored Wi-Fi client" + (
            f": {detail[-1]}" if detail else ""
        )
    if "III_WIFI_SLOT_PRESENT" in completed.stdout:
        return None
    return (
        f"profile {profile} needs a Wi-Fi client and the Pi has none stored for it; "
        "pass --wifi-ssid (with --wifi-psk-file) once, later runs reuse it"
    )


def _developer_first_boot_user_data() -> str:
    """Create the one-time cloud-init account used for every later online update."""

    key_paths = (
        Path.home() / ".ssh/id_ed25519.pub",
        Path.home() / ".ssh/id_rsa.pub",
    )
    public_key = next(
        (path.read_text(encoding="utf-8").strip() for path in key_paths if path.is_file()),
        None,
    )
    if not public_key:
        raise ValueError("no local SSH public key is available for first boot")
    return "\n".join(
        (
            "#cloud-config",
            "hostname: iii",
            "manage_etc_hosts: true",
            "ssh_pwauth: true",
            "users:",
            "  - name: iii",
            "    groups: [adm, dialout, render, sudo, video]",
            "    shell: /bin/bash",
            "    sudo: ALL=(ALL) NOPASSWD:ALL",
            "    lock_passwd: false",
            "    plain_text_passwd: iii",
            "    ssh_authorized_keys:",
            f"      - {public_key}",
            "runcmd:",
            "  - [systemctl, enable, ssh]",
            "",
        )
    )


def _developer_first_boot_network() -> str:
    """cloud-init network-config for the workstation link: one static address.

    The same link as provisioning's 70-iii-workstation.yaml (same netplan ID),
    which takes it over from cloud-init on the first `iii host provision`.
    """

    return f"""version: 2
ethernets:
  workstation-usb-ethernet:
    match:
      name: "{WORKSTATION_INTERFACE_NAME}"
    addresses: [{WORKSTATION_HOST_ADDRESS}/{WORKSTATION_PREFIX_LENGTH}]
    dhcp4: false
    link-local: []
    routes:
      - to: default
        via: {WORKSTATION_GATEWAY}
        metric: {WORKSTATION_ROUTE_METRIC}
    nameservers:
      addresses: [{WORKSTATION_GATEWAY}]
    optional: true
"""


def _seed_first_boot(device: Path, *, dry_run: bool) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="iii-first-boot-") as directory:
        seed = Path(directory)
        user_data = seed / "user-data"
        network_config = seed / "network-config"
        user_data.write_text(_developer_first_boot_user_data(), encoding="utf-8")
        network_config.write_text(_developer_first_boot_network(), encoding="utf-8")
        user_data.chmod(0o644)
        network_config.chmod(0o644)
        mountpoint = seed / "system-boot"
        command = [
            "bash",
            "-lc",
            "set -euo pipefail; "
            f"sudo partprobe {shlex.quote(str(device))}; sudo udevadm settle; "
            f"boot_partition=$(lsblk -nrpo PATH,PARTLABEL,TYPE {shlex.quote(str(device))} "
            "| awk '$3 == \"part\" && $2 == \"system-boot\" {print $1; exit}'); "
            f"if [ -z \"$boot_partition\" ]; then boot_partition=$(lsblk -nrpo PATH,TYPE {shlex.quote(str(device))} "
            "| awk '$2 == \"part\" {print $1; exit}'); fi; "
            "test -n \"$boot_partition\"; "
            "existing_mount=$(findmnt -nr -S \"$boot_partition\" -o TARGET || true); "
            f"if [ -n \"$existing_mount\" ]; then mountpoint=\"$existing_mount\"; else mkdir -p {shlex.quote(str(mountpoint))}; mountpoint={shlex.quote(str(mountpoint))}; sudo mount \"$boot_partition\" \"$mountpoint\"; trap 'sudo umount \"$mountpoint\"' EXIT; fi; "
            f"sudo install -m 0644 {shlex.quote(str(user_data))} \"$mountpoint\"/user-data; "
            f"sudo install -m 0644 {shlex.quote(str(network_config))} \"$mountpoint\"/network-config; "
            "sync",
        ]
        return _run(command, dry_run=dry_run)


def _workspace() -> Path:
    current = Path.cwd().resolve()
    for candidate in (current, *current.parents):
        if (candidate / "deployment/ansible/playbooks/aircraft-converge.yml").is_file():
            return candidate
    raise ValueError("run this command from the III workspace")


def _run(
    command: Sequence[str],
    *,
    dry_run: bool,
    environment: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
) -> dict[str, Any]:
    if dry_run:
        return {"command": list(command), "returncode": None, "stdout": "", "stderr": ""}
    child_environment = os.environ.copy()
    if environment is not None:
        child_environment.update(environment)
    if stream is not None:
        # Long writes (dd status=progress) report on stderr: pass it through live.
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, env=child_environment)
        errors: list[str] = []
        while True:
            chunk = process.stderr.read(256)
            if not chunk:
                break
            errors.append(chunk)
            stream.write(chunk)
            stream.flush()
        stdout = process.stdout.read()
        return {"command": list(command), "returncode": process.wait(), "stdout": stdout,
                "stderr": "".join(errors)}
    completed = subprocess.run(
        command, check=False, text=True, capture_output=True, env=child_environment
    )
    return {
        "command": list(command),
        "returncode": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
    }


# The playbook's last task prints this when it deferred a Wi-Fi switch until
# after the run (network_baseline): provisioning arrived over the Wi-Fi it changes.
_NETWORK_SWITCH_DEFERRED = re.compile(
    r"III_NETWORK_SWITCH_DEFERRED delay_seconds=(\d+) wifi=(true|false) workstation=(true|false)"
)
_ANSIBLE_PLAY = re.compile(r"^PLAY \[(.*)\]")
_ANSIBLE_TASK = re.compile(r"^(?:TASK|RUNNING HANDLER) \[(.*)\]")


def _ansible_control_directory() -> Path:
    """A fresh, run-private directory for Ansible's SSH ControlMaster sockets.

    ansible.cfg keeps SSH masters alive (ControlPersist) in ~/.ansible/cp by
    default; a master left by an interrupted run, or by a run that switched the
    Pi's network, stays bound to a dead address and a later run multiplexing
    through it hangs. A socket path must stay under 108 bytes, so a long TMPDIR
    falls back to /tmp.
    """
    parent = tempfile.gettempdir()
    if len(parent) > 40 and os.access("/tmp", os.W_OK):
        parent = "/tmp"
    return Path(tempfile.mkdtemp(prefix="iii-ansible-cp-", dir=parent))


def _close_ansible_control_directory(directory: Path) -> None:
    """Stop the SSH masters this run left behind, then remove their directory."""

    for entry in sorted(directory.iterdir()) if directory.is_dir() else ():
        try:
            if not stat.S_ISSOCK(entry.lstat().st_mode):
                continue
            subprocess.run(
                ["ssh", "-o", f"ControlPath={entry}", "-O", "exit", "iii-ansible-control"],
                check=False, capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    shutil.rmtree(directory, ignore_errors=True)


def _run_ansible(
    command: Sequence[str],
    *,
    environment: Mapping[str, str],
    stream: TextIO | None,
    clock=time.monotonic,
) -> dict[str, Any]:
    """Run ansible-playbook and show the current task, changes and failures as it goes.

    The full output is kept for the result; the terminal shows one live line
    with the task and its elapsed time (so a slow apt step is visibly alive),
    a line per change and per failure, and a summary at the end.
    """
    child_environment = os.environ.copy()
    child_environment.update(environment)
    child_environment.update({"ANSIBLE_NOCOLOR": "1", "ANSIBLE_FORCE_COLOR": "0", "PYTHONUNBUFFERED": "1"})
    control_directory = _ansible_control_directory()
    child_environment["ANSIBLE_SSH_CONTROL_PATH_DIR"] = str(control_directory)
    progress = Progress(stream, clock=clock)
    try:
        process = subprocess.Popen(
            list(command), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env=child_environment, bufsize=1,
        )
    except BaseException:
        _close_ansible_control_directory(control_directory)
        raise
    output: list[str] = []
    state = {"task": "starting", "since": clock(), "tasks": 0, "changed": 0, "failed": 0}
    durations: dict[str, float] = {}
    started = clock()
    lock = threading.Lock()

    def read() -> None:
        for line in process.stdout:
            output.append(line)
            text = line.rstrip()
            with lock:
                play = _ANSIBLE_PLAY.match(text)
                task = _ANSIBLE_TASK.match(text)
                if play:
                    progress.line(f"Play: {play[1] or 'aircraft'}")
                elif task:
                    _record_task_duration(durations, state, clock())
                    state.update(task=task[1], since=clock(), tasks=state["tasks"] + 1)
                elif text.startswith("changed:"):
                    state["changed"] += 1
                    progress.line(f"  changed: {state['task']}")
                elif text.startswith(("fatal:", "failed:")) or "UNREACHABLE!" in text:
                    state["failed"] += 1
                    progress.line(f"  FAILED: {state['task']}: {text[:240]}")

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        while process.poll() is None:
            with lock:
                progress.update(f"  [{state['tasks']:>3}] {state['task']} ({_duration(clock() - state['since'])}; "
                                f"{_duration(clock() - started)} in all)")
            time.sleep(1.0)
    finally:
        if process.poll() is None:
            process.kill()
        returncode = process.wait()
        reader.join(timeout=5)
        _close_ansible_control_directory(control_directory)
    with lock:
        _record_task_duration(durations, state, clock())
    progress.line(f"Provisioning {'finished' if returncode == 0 else 'stopped'} after {_duration(clock() - started)}: "
                  f"{state['tasks']} tasks, {state['changed']} changed, {state['failed']} failed.")
    slowest = _slowest_tasks(durations)
    if slowest:
        progress.line(f"  Slowest: {slowest}")
    return {"command": list(command), "returncode": returncode, "stdout": "".join(output), "stderr": ""}


def _record_task_duration(durations: dict[str, float], state: Mapping[str, Any], now: float) -> None:
    """Add the time since the current task started to its total (looped tasks add up)."""

    if state["tasks"]:
        durations[state["task"]] = durations.get(state["task"], 0.0) + max(0.0, now - state["since"])


def _slowest_tasks(durations: Mapping[str, float], count: int = 3, minimum: float = 1.0) -> str:
    """The tasks that took longest, for the run summary: where a slow run spent its time."""

    ranked = sorted(
        ((seconds, task) for task, seconds in durations.items() if seconds >= minimum),
        key=lambda entry: -entry[0],
    )[:count]
    return "; ".join(f"{task} {_duration(seconds)}" for seconds, task in ranked)


def _direct_result(
    *,
    command: str,
    target: str | None,
    result: Mapping[str, Any],
    success: str,
    failure: str,
    dry_run: bool = False,
    notes: Sequence[Finding] = (),
    gate: vehicle_gate.RestartGate | None = None,
    boot: runtime_boot.BootReport | None = None,
    boot_failed: bool = False,
    mission_selection: Mapping[str, Any] | None = None,
) -> CommandResult:
    failed = result["returncode"] not in {0, None}
    preview = dry_run and not failed
    host = target.rsplit("@", 1)[-1] if target else None
    forced = vehicle_gate.forced(gate)
    payload: dict[str, Any] = {"command": dict(result)}
    if mission_selection is not None:
        payload["mission_selection_reset"] = dict(mission_selection)
    if gate is not None:
        payload["vehicle_gate"] = gate.as_dict()
    if boot is not None:
        payload["boot"] = boot.as_dict()
    return CommandResult(
        command=command,
        outcome=Outcome.FAILED if failed else Outcome.WARNING if forced or boot_failed else Outcome.SUCCESS,
        summary=(
            failure
            if failed
            else f"{command} preview completed; no host command was run."
            if preview
            else success + (" The restart gate was overridden by --force." if forced else "")
        ),
        code=(
            "III_DEVELOPER_HOST_FAILED"
            if failed
            else "III_DEVELOPER_HOST_PREVIEW"
            if preview
            else "III_DEVELOPER_HOST_COMPLETED"
        ),
        target=target,
        findings=(
            (Finding("III_DEVELOPER_HOST_FAILED", result["stderr"] or "remote command failed"),)
            if failed
            else tuple(notes)
        )
        + vehicle_gate.gate_findings(gate),
        payload_schema="iii.developer-host-command/v1",
        payload=payload,
        next_actions=(
            *(runtime_boot.next_actions(boot, host) if not failed and host else ()),
            NextAction(
                ("iii", "host", "inspect", *(("--host", host) if host else ())),
                "Inspect the developer host.",
            ),
        ),
    )


def _reset_mission_selection(
    args: argparse.Namespace, target: str, *, dry_run: bool
) -> dict[str, Any]:
    """Reset the mission selection stored on the Pi to the profile default.

    Provisioning, like ``iii deploy dev``, resets it before the daemon
    restarts (docs/mission-and-behavior-layer.md, "Mission selection").
    """

    options = () if dry_run else tuple(host_resolution.ssh_options(args.host))
    command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *options, target,
               mission_selection_reset.remote_command()]
    if dry_run:
        return {"command": command, "returncode": None, "stdout": "", "stderr": ""}
    try:
        completed = subprocess.run(command, check=False, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"command": command, "returncode": 255, "stdout": "",
                "stderr": f"the mission selection could not be reset: {exc}"}
    return {"command": command, "returncode": completed.returncode,
            "stdout": completed.stdout, "stderr": completed.stderr}


def _announce_restart(args: argparse.Namespace, target: str) -> dict[str, Any]:
    """Tell the Pi's daemon that provisioning restarts it; never fails the provisioning."""

    command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               *host_resolution.ssh_options(args.host), target,
               runtime_boot.announce_command("provision", window_s=runtime_boot.PROVISION_ANNOUNCE_WINDOW_S)]
    try:
        completed = subprocess.run(command, check=False, capture_output=True, text=True, timeout=30)
    except Exception as exc:  # noqa: BLE001 - an announcement never fails the provisioning
        return {"command": command, "returncode": 255, "stdout": "", "stderr": f"not announced: {exc}"}
    return {"command": command, "returncode": completed.returncode,
            "stdout": completed.stdout, "stderr": completed.stderr}


def _boot_wait(args: argparse.Namespace, target: str) -> tuple[runtime_boot.BootReport | None, bool]:
    """Wait for the restarted daemon's auto-boot: (report, whether III failed to boot)."""

    command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               *host_resolution.ssh_options(args.host), target, runtime_boot.wait_command()]
    try:
        completed = subprocess.run(command, check=False, capture_output=True, text=True,
                                   timeout=runtime_boot.WAIT_SECONDS + 60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return runtime_boot.BootReport("unknown", None, f"the boot state could not be read: {exc}"), True
    report = runtime_boot.parse(completed.stdout)
    if report is None:
        detail = (completed.stderr.strip().splitlines() or [f"ssh exited {completed.returncode}"])[-1]
        return runtime_boot.BootReport("unknown", None, f"the boot state could not be read: {detail}"), True
    return report, completed.returncode != 0


def inspect(args: argparse.Namespace) -> CommandResult:
    target = f"{args.user}@{args.host}"
    result = _run(
        [
            "ssh",
            *host_resolution.ssh_options(args.host),
            target,
            "hostname; id; systemctl is-active iii-system-daemon.service iii-runtime-api.service; ip -brief address",
        ],
        dry_run=False,
    )
    return _direct_result(
        command="iii host inspect",
        target=target,
        result=result,
        success="Developer host inspection completed.",
        failure="Developer host inspection could not contact or query the Pi.",
    )


def provision(args: argparse.Namespace) -> CommandResult:
    root = _workspace()
    binary = shutil.which("ansible-playbook")
    dry_run = bool(getattr(args, "_iii_dry_run", False))
    if binary is None and not dry_run:
        return CommandResult(
            command="iii host provision",
            outcome=Outcome.REJECTED,
            summary="Developer host provisioning needs ansible-playbook on this computer.",
            code="III_DEVELOPER_HOST_ANSIBLE_MISSING",
            findings=(Finding("III_DEVELOPER_HOST_ANSIBLE_MISSING", "install ansible-core locally"),),
            next_actions=(
                NextAction(("python3", "-m", "pip", "install", "ansible-core"), "Install the lightweight provisioning controller."),
            ),
        )
    ros_domain_id = getattr(args, "ros_domain_id", STACK_ROS_DOMAIN_DEFAULT)
    if args.profile == "opti_track" and ros_domain_id == OPTI_TRACK_LAB_ROS_DOMAIN:
        return _provision_input_error(
            ROS_DOMAIN_INVALID,
            "opti_track needs a stack ROS domain other than the OptiTrack lab domain "
            f"{OPTI_TRACK_LAB_ROS_DOMAIN}; the pose relay bridges between the two.",
            "ros_domain_id",
        )
    rigid_body_id = getattr(args, "opti_track_rigid_body_id", None)
    if rigid_body_id is not None and args.profile != "opti_track":
        return _provision_input_error(
            RIGID_BODY_INVALID,
            "--opti-track-rigid-body-id applies to the opti_track profile only.",
            "opti_track_rigid_body_id",
        )
    try:
        wifi = _wifi_request(args, root, dry_run=dry_run)
    except WifiInputError as exc:
        return _provision_input_error(WIFI_INPUT_INVALID, str(exc), "wifi")
    target = f"{args.user}@{args.host}"
    slot_profile = args.profile in WIFI_SLOT_PROFILES
    if slot_profile and getattr(args, "remove_wifi", False):
        return _provision_input_error(
            WIFI_INPUT_INVALID,
            f"profile {args.profile} requires a Wi-Fi client; --remove-wifi applies to hil only. "
            "Replace the stored client with --wifi-ssid instead.",
            "wifi",
        )
    gate: vehicle_gate.RestartGate | None = None
    if not dry_run:
        # Provisioning restarts the daemon and the Runtime API.
        gate = vehicle_gate.evaluate(
            args.host, args.user, force=bool(getattr(args, "force", False))
        )
        if not gate.allowed:
            return vehicle_gate.rejection("iii host provision", gate, target=target)
        if slot_profile and wifi is None:
            problem = _wifi_slot_problem(target, args.profile)
            if problem is not None:
                return _provision_input_error(WIFI_REQUIRED, problem, "wifi")
    lease: arming_lease.ArmingLease | None = None
    if not dry_run:
        # Arming is held from right after the gate; the playbook's restart of
        # the daemon and the Runtime API ends the hold with the arming
        # authority (arming audit D4), and the lease bounds it otherwise.
        lease = arming_lease.for_host(
            host_resolution.connect_address(args.host) or args.host,
            name="host_provision", reason="iii host provision: converging the Pi before its restart",
            lease_s=PROVISION_ARMING_LEASE_S,
        ).take()
    command = [
        binary or "ansible-playbook",
        "-i",
        f"{args.host},",
        "-u",
        args.user,
        "--become",
        str(root / "deployment/ansible/playbooks/aircraft-converge.yml"),
        "-e",
        f"iii_profile={args.profile}",
        "-e",
        f"iii_ros_domain_id={ros_domain_id}",
    ]
    if not dry_run:
        # A remembered address replaces an unresolvable .local name; SSH checks
        # it against the name's known host key.
        resolved = host_resolution.resolve(args.host)
        if resolved.fallback_address is not None:
            command.extend((
                "-e",
                json.dumps({
                    "ansible_host": resolved.fallback_address,
                    "ansible_ssh_extra_args": f"-o HostKeyAlias={resolved.host}",
                }),
            ))
    if rigid_body_id is not None:
        # Kept on the Pi (/etc/iii/opti_track.env) for later runs.
        command.extend(("-e", f"iii_opti_track_rigid_body_id={rigid_body_id}"))
    if getattr(args, "remove_wifi", False):
        command.extend(("-e", "iii_wifi_remove=true"))
    full = bool(getattr(args, "full", False))
    if full:
        # Default runs skip package work the Pi provably has (roles/apt_baseline);
        # --full refreshes the package sources and indexes and checks every package.
        command.extend(("-e", "iii_provision_full=true"))
    environment = {"ANSIBLE_CONFIG": str(root / "deployment/ansible/ansible.cfg")}
    stream = getattr(args, "_iii_progress_stream", None)

    def run(full_command: Sequence[str]) -> dict[str, Any]:
        if dry_run:
            return _run(full_command, dry_run=True)
        return _run_ansible(full_command, environment=environment, stream=stream)

    # Provisioning resets the mission selection stored on the vehicle to the
    # profile default before Ansible restarts the daemon; without the reset it
    # does not go on.
    if stream is not None and not dry_run:
        stream.write("Resetting the mission selection stored on the Pi to the profile default ...\n")
        stream.flush()
    selection_reset = _reset_mission_selection(args, target, dry_run=dry_run)
    if selection_reset["returncode"] not in {0, None}:
        if lease is not None:
            lease.release()
        return _direct_result(
            command="iii host provision",
            target=target,
            result=selection_reset,
            success="",
            failure=(
                "Developer host provisioning stopped before Ansible: the mission selection stored on "
                "the Pi could not be reset to the profile default."
            ),
            dry_run=dry_run,
            gate=gate,
            mission_selection=selection_reset,
        )

    if not dry_run:
        # Who restarts the daemon (the playbook does, minutes later): in its
        # log and the flight it closes (docs/flight-data.md "Requests").
        _announce_restart(args, target)

    result: dict[str, Any] | None = None
    lease_note = lease.note() if lease is not None else None
    try:
        if wifi is None:
            result = run(command)
        elif dry_run or wifi.passphrase is None:
            result = _run([*command, "-e", WIFI_VARIABLES_PREVIEW], dry_run=True)
        else:
            # The secret travels only in an owner-only file that is deleted after
            # the run; the retained command shows its path, never its content.
            with tempfile.TemporaryDirectory(prefix="iii-wifi-") as private:
                variables = _write_wifi_variables(Path(private), wifi)
                result = run([*command, "-e", f"@{variables}"])
    finally:
        if lease is not None:
            if result is not None and result.get("returncode") == 0:
                lease.forget()  # the restart ended it
            else:
                lease.release()
    success = (
        f"Developer host provisioning{' (full run)' if full else ''} completed; the system "
        "daemon and the Runtime API were restarted and the mission selection was reset to the "
        "profile default."
    )
    notes: tuple[Finding, ...] = ()
    switch = _deferred_network_switch(args, wifi, result)
    if switch is not None:
        success = f"{success} {switch}"
        notes = (Finding("III_DEVELOPER_HOST_NETWORK_SWITCH_DEFERRED", switch, severity="info"),)
    if result["returncode"] in {0, None}:
        notes += _follow_gc_pin(args, root, dry_run=dry_run, stream=stream)
        host_notes = _store_provisioned_host(args, dry_run=dry_run)
        notes += host_notes
        gui_restarted = any("was restarted" in note.message for note in notes)
        if host_notes and not dry_run and not gui_restarted:
            follow = _gui_follows_host(getattr(args, "_iii_environment", os.environ), stream)
            notes += (follow,) if follow is not None else ()
    boot, boot_failed = None, False
    if result["returncode"] == 0 and not dry_run and switch is None:
        # The restarted daemon boots III by itself (auto-boot, never the stack).
        # After a deferred Wi-Fi switch the Pi is about to leave this network:
        # `iii system status` shows the boot once reconnected.
        if stream is not None:
            stream.write("Waiting for the system daemon to boot III ...\n")
            stream.flush()
        boot, boot_failed = _boot_wait(args, target)
        notes += runtime_boot.findings(boot)
        success += runtime_boot.summary(boot)
    if lease_note is not None:
        notes += arming_lease.findings(lease_note)
    return _direct_result(
        command="iii host provision",
        target=target,
        result=result,
        success=success,
        notes=notes,
        failure="Developer host provisioning stopped; inspect the plain Ansible output.",
        dry_run=dry_run,
        gate=gate,
        boot=boot,
        boot_failed=boot_failed,
        mission_selection=selection_reset,
    )


def _store_provisioned_host(args: argparse.Namespace, *, dry_run: bool) -> tuple[Finding, ...]:
    """Store the host just provisioned as this computer's default host."""

    environment = getattr(args, "_iii_environment", os.environ)
    try:
        current = stored_host.read(environment)
    except stored_host.StoredHostError:
        current = None
    if dry_run:
        if current is not None and current.host == args.host:
            return ()
        return (
            Finding(
                STORED_HOST_UPDATED,
                f"Would store {args.host} as this computer's host (now "
                f"{current.host if current else 'none'}).",
                severity="info",
            ),
        )
    try:
        stored, previous = stored_host.write(args.host, set_by="iii host provision", environment=environment)
    except stored_host.StoredHostError as exc:
        return (
            Finding(
                STORED_HOST_UPDATED,
                f"{args.host} could not be stored as this computer's host ({exc}); run "
                f"'iii host set {args.host}'.",
                severity="warning",
            ),
        )
    if previous is not None and previous.host == stored.host:
        return ()
    return (
        Finding(
            STORED_HOST_UPDATED,
            f"Stored {stored.host} as this computer's host (was "
            f"{previous.host if previous else 'none'}); commands without --host now act on it.",
            severity="info",
        ),
    )


def _restart_gui_for_host(environment: Mapping[str, str], stream: TextIO | None) -> tuple[str, str]:
    """Restart a running GUI so that it acts on the new stored host."""

    return gc.restart_if_running(environment, stream)


def _gui_follows_host(environment: Mapping[str, str], stream: TextIO | None) -> Finding | None:
    """The ground-control GUI reads the stored host when it starts: restart a running one."""

    status, detail = _restart_gui_for_host(environment, stream)
    if status == "restarted":
        return Finding(GUI_HOST_UPDATED, "The running ground-control GUI was restarted to use it.", severity="info")
    if status in {"failed", "not_installed"}:
        return Finding(
            GUI_HOST_UPDATED,
            f"The running ground-control GUI still uses the previous host and could not be "
            f"restarted ({detail}); run 'iii gc restart'.",
            severity="warning",
        )
    return None


def _selection_message() -> str:
    return (
        "Commands without --host act on this host; --host overrides it for one command. "
        "Its profile is the one provisioned on it (iii host provision --profile)."
    )


def set_host(args: argparse.Namespace) -> CommandResult:
    environment = getattr(args, "_iii_environment", os.environ)
    try:
        stored, previous = stored_host.write(args.host, set_by="iii host set", environment=environment)
    except stored_host.StoredHostError as exc:
        return CommandResult(
            command="iii host set",
            outcome=Outcome.USAGE_ERROR if "is not a hostname" in str(exc) else Outcome.FAILED,
            summary="The host was not stored.",
            code=STORED_HOST_INVALID,
            findings=(Finding(STORED_HOST_INVALID, str(exc), field="host"),),
            next_actions=(NextAction(("iii", "host", "set", "--help"), "Review the host argument."),),
        )
    unchanged = previous is not None and previous.host == stored.host
    change = (
        "unchanged" if unchanged
        else f"was {previous.host}" if previous is not None else "none was stored"
    )
    follow = None if unchanged else _gui_follows_host(environment, getattr(args, "_iii_progress_stream", None))
    return CommandResult(
        command="iii host set",
        outcome=Outcome.WARNING if follow is not None and follow.severity == "warning" else Outcome.SUCCESS,
        summary=f"This computer's host is now {stored.host} ({change}).",
        code=STORED_HOST_UPDATED,
        target=stored.host,
        findings=(follow,) if follow is not None else (),
        payload_schema=stored_host.SCHEMA,
        payload={
            **stored.as_dict(),
            "previous": None if previous is None else previous.host,
            "display": f"Stored in {stored.file}. {_selection_message()}",
        },
        next_actions=(NextAction(("iii", "host", "inspect"), f"Check that {stored.host} answers."),),
    )


def show_host(args: argparse.Namespace) -> CommandResult:
    environment = getattr(args, "_iii_environment", os.environ)
    try:
        stored = stored_host.read(environment)
    except stored_host.StoredHostError as exc:
        return CommandResult(
            command="iii host show",
            outcome=Outcome.FAILED,
            summary="The stored host cannot be read.",
            code=STORED_HOST_INVALID,
            findings=(Finding(STORED_HOST_INVALID, str(exc), field="host"),),
            next_actions=(
                NextAction(("iii", "host", "set", "--help"), "Store a host again."),
                NextAction(("iii", "host", "clear"), "Remove the stored host file."),
            ),
        )
    if stored is None:
        file = stored_host.path(environment)
        return CommandResult(
            command="iii host show",
            outcome=Outcome.SUCCESS,
            summary="No host is stored on this computer.",
            code="III_STORED_HOST_NONE",
            payload_schema=stored_host.SCHEMA,
            payload={
                "host": None,
                "file": str(file),
                "display": (
                    "Without --host, runtime commands (system, mission, config, flight-data, "
                    "viz, ...) act on the local runtime, this checkout's SIM devcontainer (a "
                    "deploy install refuses them), and commands that need a Pi (deploy, px4, "
                    "host inspect, ...) refuse. 'iii host set <host>' stores one in "
                    f"{file}; 'iii host provision' stores the host it provisions."
                ),
            },
            next_actions=(NextAction(("iii", "host", "set", "--help"), "Store the aircraft's host."),),
        )
    return CommandResult(
        command="iii host show",
        outcome=Outcome.SUCCESS,
        summary=f"This computer's host is {stored.host}.",
        code="III_STORED_HOST",
        target=stored.host,
        payload_schema=stored_host.SCHEMA,
        payload={
            **stored.as_dict(),
            "display": (
                f"Set by {stored.set_by} at {stored.set_at or 'an unknown time'}; stored in "
                f"{stored.file}. {_selection_message()}"
            ),
        },
        next_actions=(NextAction(("iii", "host", "inspect"), f"Check that {stored.host} answers."),),
    )


def clear_host(args: argparse.Namespace) -> CommandResult:
    environment = getattr(args, "_iii_environment", os.environ)
    try:
        previous = stored_host.clear(environment)
    except stored_host.StoredHostError as exc:
        return CommandResult(
            command="iii host clear",
            outcome=Outcome.FAILED,
            summary="The stored host was not removed.",
            code=STORED_HOST_INVALID,
            findings=(Finding(STORED_HOST_INVALID, str(exc)),),
            terminal_reason="The stored host file could not be removed.",
        )
    follow = (
        None if previous is None
        else _gui_follows_host(environment, getattr(args, "_iii_progress_stream", None))
    )
    return CommandResult(
        command="iii host clear",
        outcome=Outcome.WARNING if follow is not None and follow.severity == "warning" else Outcome.SUCCESS,
        findings=(follow,) if follow is not None else (),
        summary=(
            f"Cleared this computer's host (was {previous.host})."
            if previous is not None
            else "No host was stored; nothing changed."
        ),
        code="III_STORED_HOST_CLEARED",
        payload_schema=stored_host.SCHEMA,
        payload={
            "previous": None if previous is None else previous.host,
            "display": (
                "Without --host, runtime commands now act on the local runtime, this checkout's "
                "SIM devcontainer (a deploy install refuses them), and commands that need a Pi "
                "refuse."
            ),
        },
        terminal_reason="No host is stored on this computer.",
    )


def _provisioned_identity(root: Path) -> tuple[str, str] | None:
    """The runtime and system id provisioning gives the Pi, from the checkout's template."""

    values: dict[str, str] = {}
    try:
        lines = (root / RUNTIME_ENV_TEMPLATE).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key.strip() in {"III_RUNTIME_API_ID", "III_RUNTIME_API_SYSTEM_ID"}:
            values[key.strip()] = value.strip()
    runtime_id = values.get("III_RUNTIME_API_ID")
    system_id = values.get("III_RUNTIME_API_SYSTEM_ID")
    if not runtime_id or not system_id or "{" in runtime_id + system_id:
        return None
    return runtime_id, system_id


def _follow_gc_pin(
    args: argparse.Namespace, root: Path, *, dry_run: bool, stream: TextIO | None
) -> tuple[Finding, ...]:
    """Move this computer's GUI profile pin to the provisioned profile.

    Only when ~/.config/iii-ground-control.env pins this same aircraft (runtime
    and system id) to another aircraft profile; the ids and every other line
    are kept, a missing file is never created. A running GUI is restarted so
    that it rereads the pin.
    """

    environment = getattr(args, "_iii_environment", os.environ)
    path = gc_pin.pin_file(environment)
    if not path.is_file():
        return ()
    identity = _provisioned_identity(root)
    if identity is None:
        return ()
    try:
        update = gc_pin.update_profile(
            path, profile=args.profile, runtime_id=identity[0], system_id=identity[1], dry_run=dry_run
        )
    except (OSError, UnicodeError) as exc:
        return (
            Finding(
                gc_pin.PIN_UPDATED,
                f"The ground-control GUI pin in {path} could not be updated to profile "
                f"{args.profile!r} ({exc}); set {gc_pin.PROFILE_KEY}={args.profile} there and run "
                "'iii gc restart'.",
                severity="warning",
            ),
        )
    if not update.changed:
        return ()
    change = f"{gc_pin.PROFILE_KEY} from {update.previous!r} to {args.profile!r} in {path}"
    if dry_run:
        return (
            Finding(
                gc_pin.PIN_UPDATED,
                f"Would update the ground-control GUI pin: {change} (same runtime and system id).",
                severity="info",
            ),
        )
    note = f"Updated the ground-control GUI pin for this aircraft: {change}; its runtime and system id are unchanged."
    status, detail = gc.restart_if_running(environment, stream)
    if status == "restarted":
        return (Finding(gc_pin.PIN_UPDATED, f"{note} The running GUI was restarted to apply it.", severity="info"),)
    if status == "not_running":
        return (Finding(gc_pin.PIN_UPDATED, f"{note} The GUI is not running; 'iii gc start' uses it.", severity="info"),)
    return (
        Finding(gc_pin.PIN_UPDATED, note, severity="info"),
        Finding(
            GC_PIN_RESTART_FAILED,
            f"The running GUI still expects profile {update.previous!r} and could not be restarted "
            f"({detail}); run 'iii gc restart'.",
            severity="warning",
        ),
    )


def _deferred_network_switch(
    args: argparse.Namespace, wifi: WifiRequest | None, result: Mapping[str, Any]
) -> str | None:
    """What a successful run that deferred the Pi's network switch means for the user.

    Provisioning defers a Wi-Fi change while it runs over that Wi-Fi, and a
    workstation USB Ethernet link change always (deployment/ansible
    roles/network_baseline); the Pi applies it after the run.
    """

    if result.get("returncode") != 0:
        return None
    match = _NETWORK_SWITCH_DEFERRED.search(result.get("stdout") or "")
    if match is None:
        return None
    delay = int(match[1])
    wifi_switch, workstation = match[2] == "true", match[3] == "true"
    name = args.host if str(args.host).endswith(".local") else "iii.local"
    parts: list[str] = []
    if wifi_switch and getattr(args, "remove_wifi", False):
        parts.append(
            f"The Pi leaves its Wi-Fi network about {delay} s after this run; reach it "
            f"over the workstation USB Ethernet link at {WIRED_MDNS_NAME}."
        )
    elif wifi_switch:
        network = (
            f"Wi-Fi network {wifi.ssid!r}" if wifi is not None
            else "this profile's stored Wi-Fi network"
        )
        parts.append(
            f"The Pi switches to {network} about {delay} s after this run: connect this "
            f"computer to that network and find the Pi at {name} or in that network's "
            "client list (the remembered fallback address belongs to the old network)."
        )
    if workstation:
        parts.append(
            f"About {delay} s after this run the Pi's workstation USB Ethernet link keeps "
            f"exactly one address, {WORKSTATION_HOST_ADDRESS} (a DHCP address it held is "
            f"dropped); on that cable it is {WIRED_MDNS_NAME}, and iii.local resolves to it."
        )
    return " ".join(parts) or None


def image_write(args: argparse.Namespace) -> CommandResult:
    image = args.image.expanduser().resolve()
    device = Path(args.device).resolve()
    if not image.is_file() or not str(device).startswith("/dev/"):
        return CommandResult(
            command="iii host image write",
            outcome=Outcome.USAGE_ERROR,
            summary="Supply an existing image and an explicit block device.",
            code="III_DEVELOPER_HOST_IMAGE_USAGE_ERROR",
            findings=(Finding("III_DEVELOPER_HOST_IMAGE_USAGE_ERROR", "image or device is invalid"),),
            next_actions=(NextAction(("iii", "host", "image", "write", "--help"), "Review image-writing arguments."),),
        )
    if image.suffix == ".xz":
        command = [
            "bash",
            "-lc",
            f"xz --decompress --stdout {shlex.quote(str(image))} | sudo dd of={shlex.quote(str(device))} bs=16M status=progress conv=fsync",
        ]
    else:
        command = ["sudo", "dd", f"if={image}", f"of={device}", "bs=16M", "status=progress", "conv=fsync"]
    dry_run = bool(getattr(args, "_iii_dry_run", False))
    result = _run(command, dry_run=dry_run, stream=getattr(args, "_iii_progress_stream", None))
    if result["returncode"] in {0, None} and args.developer_first_boot:
        result = _seed_first_boot(device, dry_run=dry_run)
    return _direct_result(
        command="iii host image write",
        target=None,
        result=result,
        success="Developer image write completed.",
        failure="Developer image write failed.",
        dry_run=dry_run,
    )


def initialize(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="host_command")
    set_parser = subparsers.add_parser(
        "set",
        help="store this computer's default host for every command that acts on a runtime host",
        description=(
            "Store the host (the Pi's hostname or IPv4 address) that every command acting on a "
            "runtime host uses when it is given no --host: system, mission, config, flight-data, "
            "viz, payload, overview, api, deploy, px4, opti-track and host inspect/provision/"
            "clock. --host still overrides it for one command. The host's profile is never "
            "stored: it is the profile provisioned on the host (iii host provision --profile). "
            "The host is stored in $XDG_CONFIG_HOME/iii/host.json (~/.config/iii/host.json) "
            "and changes only through iii host set, iii host clear and iii host provision."
        ),
    )
    set_parser.add_argument("host", help="the Pi's hostname or IPv4 address, e.g. 10.42.0.15 or iii.local")
    set_parser.set_defaults(func=set_host, _iii_mutating=False)
    show_parser = subparsers.add_parser("show", help="show this computer's stored host")
    show_parser.set_defaults(func=show_host, _iii_mutating=False)
    clear_parser = subparsers.add_parser(
        "clear",
        help="remove the stored host: runtime commands then act on the local SIM devcontainer",
    )
    clear_parser.set_defaults(func=clear_host, _iii_mutating=False)
    inspect_parser = subparsers.add_parser("inspect", help="inspect the Pi over ordinary SSH")
    stored_host.add_host_option(inspect_parser)
    inspect_parser.add_argument("--user", default="iii")
    inspect_parser.set_defaults(func=inspect, _iii_mutating=False)

    provision_parser = subparsers.add_parser(
        "provision", help="run the writable developer-host Ansible playbook"
    )
    stored_host.add_host_option(provision_parser)
    provision_parser.add_argument("--user", default="iii")
    provision_parser.add_argument("--profile", choices=("real", "opti_track", "hil"), default="real")
    provision_parser.add_argument(
        "--ros-domain-id",
        type=_ros_domain_id,
        default=STACK_ROS_DOMAIN_DEFAULT,
        metavar="N",
        help=(
            "ROS 2 domain of the aircraft stack (default: %(default)s); the flight "
            "controller's UXRCE_DDS_DOM_ID must equal it"
        ),
    )
    provision_parser.add_argument(
        "--opti-track-rigid-body-id",
        type=_rigid_body_id,
        metavar="ID",
        help=(
            "opti_track only: the aircraft's Motive rigid-body ID, whose pose the lab gateway "
            "publishes on /body_splitter/body_<ID>/pose. Stored on the Pi (/etc/iii/opti_track.env) "
            "for the OptiTrack pose relay; give it once, later runs keep it. opti_track provisioning "
            "is refused while the Pi has none"
        ),
    )
    wifi_group = provision_parser.add_argument_group(
        "optional Wi-Fi client",
        "Join a Wi-Fi network (for example the OptiTrack lab) in addition to the PX4 "
        "and workstation links; Wi-Fi then owns the default route while associated. "
        "The passphrase is read from --wifi-psk-file or prompted for, kept only on "
        "the Pi, and never passed on a command line. real and opti_track require a "
        "Wi-Fi client and each keep their own on the Pi: give it once, and later "
        "provisioning of that profile activates it again. For hil the client is "
        "optional and, without these options, left unchanged.",
    )
    wifi_choice = wifi_group.add_mutually_exclusive_group()
    wifi_choice.add_argument("--wifi-ssid", metavar="SSID", help="Wi-Fi network name to join")
    wifi_choice.add_argument(
        "--remove-wifi",
        action="store_true",
        help="remove the active Wi-Fi client from the Pi (hil only)",
    )
    wifi_group.add_argument(
        "--wifi-psk-file",
        type=Path,
        metavar="PATH",
        help=(
            "owner-only (chmod 600) file outside the checkout whose first line is the "
            "WPA2 passphrase or 64-digit hexadecimal PSK"
        ),
    )
    wifi_group.add_argument(
        "--wifi-country",
        metavar="CC",
        help="two-letter Wi-Fi regulatory domain, for example DK",
    )
    wifi_group.add_argument(
        "--wifi-hidden",
        action="store_true",
        help="the network does not broadcast its SSID (for example the OptiTrack lab)",
    )
    provision_parser.add_argument(
        "--full",
        action="store_true",
        help=(
            "run every package step: refresh the Ubuntu universe and ROS package sources, "
            "update the apt indexes and check every package (default: skip the package "
            "work the Pi provably has already)"
        ),
    )
    provision_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "proceed although the session to the Pi does not run over Ethernet or the "
            "aircraft's disarmed and landed state cannot be read (never overrides an armed "
            "or flying aircraft)"
        ),
    )
    provision_parser.set_defaults(func=provision, _iii_mutating=False, _iii_direct_mutation=True)

    clock_parser = subparsers.add_parser(
        "clock", help="settle an aircraft's onboard clock from this ground computer"
    )
    from . import host_clock

    host_clock.initialize(clock_parser)

    image_parser = subparsers.add_parser("image", help="write a selected image directly to removable media")
    image_commands = image_parser.add_subparsers(dest="host_image_command")
    write_parser = image_commands.add_parser("write", help="write an image to an explicit block device")
    write_parser.add_argument("--image", type=Path, required=True)
    write_parser.add_argument("--device", required=True)
    write_parser.add_argument(
        "--developer-first-boot",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="seed normal iii SSH, sudo, and workstation-link access after this one flash",
    )
    write_parser.set_defaults(func=image_write, _iii_mutating=False, _iii_direct_mutation=True)
