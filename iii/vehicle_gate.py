"""Vehicle-state gate for operations that restart the Pi's runtime services.

Provisioning and deployment restart the system daemon and the Runtime API,
which stops a running aircraft system. They are therefore allowed only while
the aircraft is provably disarmed and landed, as the Runtime API requires for
its own lifecycle commands (iii_drone_runtime.api.safety), and never while it
may hang on the cable:

- a Pi without a provisioned profile has no runtime to interrupt;
- the cable hold (Supervision's ``cable_hold`` rule): a perched aircraft hangs
  disarmed under the power line, held only by the magnetic gripper, and PX4
  reports it disarmed and landed. While the gripper reports CLOSED, Core
  reports the aircraft on the cable or a cable mission mode runs, nothing is
  restarted, whatever the profile and whatever ``--force`` says. The hold is
  read from the Runtime API (``GET /cli/cable-hold``); when that does not
  answer, from the system daemon over SSH (its ``runtime_status``), and when
  the daemon cannot report it either (an older daemon, its ROS inputs down),
  from the gripper status topic on the Pi;
- the HIL profile flies the workstation's simulated PX4, so its vehicle state
  is not gated; its cable hold is, when it can be read;
- real and opti_track need the Runtime API's live vehicle state, and a cable
  hold that can be read: when neither the Runtime API nor the system daemon
  nor the gripper topic reports it, the restart is refused even with
  ``--force`` (``iii system boot`` brings them up so the gripper can be read).

``--force`` overrides only a vehicle state that cannot be read (flight
controller unpowered, MAVLink link not set up, Runtime API down), and only
while the gripper is known OPEN (a fresh board frame) with no cable hold; on
opti_track, which runs no gripper, a readable hold without evidence suffices.
A vehicle reported armed or in flight, and the cable hold, are never
overridden.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import shlex
import subprocess
from typing import Any, Mapping, Sequence

from . import host_resolution
from .host_clock import vehicle_refusal
from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiClient, RuntimeApiError

GATE_REJECTED = "III_VEHICLE_GATE_REJECTED"
# The cable hold's code (Supervision's cable_hold.CABLE_HOLD_CODE); the GC
# environment cannot import Supervision.
CABLE_HOLD = "III_CABLE_HOLD"
CABLE_HOLD_UNREADABLE = "III_CABLE_HOLD_UNREADABLE"
VIRTUAL_PROFILES = frozenset({"hil"})
GATED_PROFILES = frozenset({"real", "opti_track"})
# Profiles whose runtime runs no charger gripper (the lab's flight basics):
# their gripper never reports, so --force cannot wait for it to read OPEN.
GRIPPERLESS_PROFILES = frozenset({"opti_track"})
_RUNTIME_ENV = "/etc/iii/runtime.env"
_REMOTE_WORKSPACE = "/home/iii/ws"
_SETUP_SCRIPTS = {"hil": "setup_hil.bash", "real": "setup_real.bash", "opti_track": "setup_opti_track.bash"}
_NEVER_OVERRIDABLE = frozenset({"vehicle is armed", "vehicle is in flight"})
# Supervision's cable_hold: GRIPPER_STATUS_MAX_AGE_S and the never-overridden wording.
GRIPPER_STATUS_MAX_AGE_S = 2.5
_HOLD_TAIL = (
    "the aircraft may be hanging on the cable; nothing that restarts or reboots onboard software "
    "runs now, and --force does not override this"
)
_BRING_UP = (
    "Bring the system daemon and the Runtime API up on the Pi ('iii system boot') so the gripper can be "
    "read, then try again"
)
DAEMON_PROBE_TIMEOUT_SECONDS = 45.0

# Runs on the Pi (system Python, stdlib only for the daemon; rclpy when the
# profile's setup was sourced): the system daemon's cable hold from its
# runtime_status, and the gripper status topic when the daemon cannot report
# the hold. Prints one JSON object.
_DAEMON_HOLD_PROBE = r"""
import json, os, socket, time

def socket_path():
    path = os.environ.get("III_SYSTEM_DAEMON_SOCKET")
    if not path:
        try:
            with open("/etc/iii/runtime.env", encoding="utf-8") as handle:
                for line in handle:
                    key, _, value = line.strip().partition("=")
                    if key == "III_SYSTEM_DAEMON_SOCKET" and value.startswith("/"):
                        path = value
        except OSError:
            pass
    return path or "/run/iii/system_manager.sock"

def ask(path, command):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5.0)
        client.connect(path)
        client.sendall((json.dumps({"command": command, "daemon_timeout_sec": 5}) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.decode("utf-8"))

def gripper_topic(timeout=4.0):
    try:
        import rclpy
        from rclpy.qos import QoSProfile, ReliabilityPolicy
        from iii_drone_interfaces.msg import GripperStatus
    except Exception as exc:
        return {"status": None, "error": "ROS is not available here: %s" % exc}
    frames = []
    try:
        rclpy.init(args=["--ros-args", "--disable-external-lib-logs"])
        node = rclpy.create_node("iii_cable_hold_probe_%d" % os.getpid())
        node.create_subscription(
            GripperStatus, "/payload/charger_gripper/gripper_status",
            lambda message: frames.append((int(message.gripper_status), time.monotonic())),
            QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not frames:
            rclpy.spin_once(node, timeout_sec=0.2)
        node.destroy_node()
        rclpy.shutdown()
    except Exception as exc:
        return {"status": None, "error": "reading the gripper status failed: %s" % exc}
    if not frames:
        return {"status": None, "error": "no gripper status within %.0f s" % timeout}
    status, received = frames[-1]
    return {"status": status, "age_s": round(time.monotonic() - received, 2)}

result = {"daemon": "absent"}
path = socket_path()
if os.path.exists(path):
    try:
        reply = ask(path, "runtime_status")
        hold = (reply.get("result") or {}).get("cable_hold") if reply.get("ok") else None
        result = {"daemon": "up", "cable_hold": hold}
    except Exception as exc:
        result = {"daemon": "error", "error": str(exc)}
hold = result.get("cable_hold")
if not isinstance(hold, dict) or (hold.get("available") is False and hold.get("held") is not True):
    result["gripper_topic"] = gripper_topic()
print(json.dumps(result))
""".strip()


@dataclass(frozen=True)
class CableHold:
    """The cable hold as read for the gate (not the rule itself)."""

    readable: bool
    held: bool = False
    reason: str | None = None
    gripper_known_open: bool = False
    source: str | None = None
    detail: str | None = None
    resolve: str | None = None
    status: Mapping[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "readable": self.readable,
            "held": self.held,
            "reason": self.reason,
            "gripper_known_open": self.gripper_known_open,
            "source": self.source,
            "detail": self.detail,
            "status": dict(self.status) if isinstance(self.status, Mapping) else None,
        }


@dataclass(frozen=True)
class RestartGate:
    allowed: bool
    profile: str | None
    reason: str
    forced: bool = False
    # --force may get past this refusal (a vehicle state that cannot be read
    # while the gripper is known open). The reasons in _NEVER_OVERRIDABLE never
    # are, whatever this says.
    overridable: bool = True
    cable_hold: CableHold | None = None
    code: str = GATE_REJECTED

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "provisioned_profile": self.profile,
            "reason": self.reason,
            "forced": self.forced,
            "overridable": self.overridable and self.reason not in _NEVER_OVERRIDABLE,
            "code": self.code,
            "cable_hold": self.cable_hold.as_dict() if self.cable_hold is not None else None,
        }


def provisioned_profile(
    target: str, *, ssh_options: Sequence[str] = ()
) -> tuple[str | None, str | None]:
    """The Pi's provisioned profile ('' when never provisioned) and an SSH error."""

    try:
        completed = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                *ssh_options,
                target,
                f"sed -n 's/^III_SYSTEM_PROFILE=//p' {_RUNTIME_ENV} 2>/dev/null | head -n 1",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if completed.returncode != 0:
        detail = completed.stderr.strip().splitlines()
        return None, detail[-1] if detail else f"ssh exited {completed.returncode}"
    return completed.stdout.strip(), None


# -- reading the cable hold --------------------------------------------------------------


def parse_cable_hold(state: Any, *, source: str) -> CableHold:
    """A ``cable_hold.describe`` object (Runtime API or system daemon) as read."""

    if not isinstance(state, Mapping) or not ("held" in state or "reason" in state):
        return CableHold(False, source=source, detail=f"the {_label(source)} reported no cable hold")
    reason = state.get("reason")
    held = state.get("held") is True or (isinstance(reason, str) and bool(reason.strip()))
    if held:
        return CableHold(
            True, held=True, reason=str(reason or f"Cable hold: {_HOLD_TAIL}"), source=source,
            resolve=state.get("resolve") if isinstance(state.get("resolve"), str) else None, status=state,
        )
    if state.get("available") is False:
        error = state.get("error") or "it cannot read its inputs"
        return CableHold(False, source=source, detail=f"the {_label(source)} cannot read the cable hold: {error}",
                         status=state)
    return CableHold(True, gripper_known_open=state.get("gripper_known_open") is True, source=source, status=state)


def gripper_topic_hold(reading: Any) -> CableHold:
    """The gripper status read on the Pi's topic: only a fresh frame counts."""

    if not isinstance(reading, Mapping):
        return CableHold(False, source="gripper_topic", detail="the gripper status topic was not read")
    status, age = reading.get("status"), reading.get("age_s")
    fresh = isinstance(age, (int, float)) and 0.0 <= float(age) <= GRIPPER_STATUS_MAX_AGE_S
    if status == 1 and fresh:
        return CableHold(True, held=True, source="gripper_topic", status=reading,
                         reason=f"Cable hold: the gripper reports CLOSED (latched): {_HOLD_TAIL}")
    if status == 0 and fresh:
        # An open gripper holds nothing: whatever else, the aircraft cannot
        # hang on it.
        return CableHold(True, gripper_known_open=True, source="gripper_topic", status=reading)
    detail = reading.get("error") or f"the gripper status {status!r} is {age!r} s old"
    return CableHold(False, source="gripper_topic", detail=f"the gripper status topic: {detail}", status=reading)


def runtime_cable_hold(host: str, port: str) -> CableHold:
    try:
        state = RuntimeApiClient(base_url=f"http://{host}:{port}", timeout_seconds=6.0).cable_hold()
    except RuntimeApiError as exc:
        return CableHold(False, source="runtime_api", detail=f"the Runtime API did not report the cable hold: {exc}")
    return parse_cable_hold(state, source="runtime_api")


def daemon_probe_command(target: str, *, ssh_options: Sequence[str] = (), profile: str | None = None) -> list[str]:
    setup = _SETUP_SCRIPTS.get(profile or "")
    program = (
        (f"source {shlex.quote(_REMOTE_WORKSPACE + '/setup/' + setup)} >/dev/null 2>&1; " if setup else "")
        + "exec python3 -c " + shlex.quote(_DAEMON_HOLD_PROBE)
    )
    return [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *ssh_options, target,
        "bash -lc " + shlex.quote(program),
    ]


def daemon_cable_hold(target: str, *, ssh_options: Sequence[str] = (), profile: str | None = None) -> CableHold:
    """The system daemon's cable hold over SSH, else the gripper status topic."""

    try:
        completed = subprocess.run(
            daemon_probe_command(target, ssh_options=ssh_options, profile=profile),
            check=False, capture_output=True, text=True, timeout=DAEMON_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CableHold(False, source="system_daemon", detail=f"the system daemon could not be asked over SSH: {exc}")
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    try:
        reply = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        reply = None
    if not isinstance(reply, dict):
        detail = (completed.stderr.strip().splitlines() or [f"ssh exited {completed.returncode}"])[-1]
        return CableHold(False, source="system_daemon", detail=f"the system daemon could not be asked over SSH: {detail}")
    hold = parse_cable_hold(reply.get("cable_hold"), source="system_daemon")
    if hold.readable:
        return hold
    daemon = reply.get("daemon")
    why = {
        "absent": "the system daemon is not running",
        "error": f"the system daemon did not answer ({reply.get('error')})",
    }.get(str(daemon), hold.detail or "the system daemon reported no cable hold")
    topic = gripper_topic_hold(reply.get("gripper_topic"))
    if topic.readable:
        return topic
    return CableHold(False, source="system_daemon", detail=f"{why}; {topic.detail}", status=reply)


def read_cable_hold(
    api_host: str,
    port: str,
    *,
    target: str | None,
    ssh_options: Sequence[str] = (),
    profile: str | None = None,
) -> CableHold:
    """The Runtime API's cable hold, else the system daemon's (over SSH)."""

    runtime = runtime_cable_hold(api_host, port)
    if runtime.readable or target is None:
        return runtime
    daemon = daemon_cable_hold(target, ssh_options=ssh_options, profile=profile)
    if daemon.readable:
        return daemon
    return CableHold(False, source=None, detail=f"{runtime.detail}; {daemon.detail}")


# -- the gate ----------------------------------------------------------------------------


def _label(source: str | None) -> str:
    return {"runtime_api": "Runtime API", "system_daemon": "system daemon",
            "gripper_topic": "gripper status topic"}.get(source or "", source or "Pi")


def _held(profile: str | None, hold: CableHold) -> RestartGate:
    return RestartGate(False, profile, hold.reason or f"Cable hold: {_HOLD_TAIL}", overridable=False,
                       cable_hold=hold, code=CABLE_HOLD)


def _hold_unreadable(profile: str | None, hold: CableHold) -> RestartGate:
    return RestartGate(
        False, profile,
        f"the gripper and the cable hold could not be read ({hold.detail}), so the aircraft may be hanging on "
        "the cable unseen; --force does not override this",
        overridable=False, cable_hold=hold, code=CABLE_HOLD_UNREADABLE,
    )


def _unreadable(
    profile: str | None, reason: str, force: bool, hold: CableHold, *, needs_open_gripper: bool = True
) -> RestartGate:
    """A refusal ``--force`` may override: only with a readable hold, no
    cable evidence and (for an unread vehicle state) the gripper known open."""

    if hold.held:
        return _held(profile, hold)
    if not hold.readable:
        return _hold_unreadable(profile, hold)
    gripper_ok = (not needs_open_gripper) or hold.gripper_known_open or profile in GRIPPERLESS_PROFILES
    if not gripper_ok:
        return RestartGate(
            False, profile,
            f"{reason}; --force overrides an unreadable vehicle state only while the gripper reports OPEN in a "
            f"fresh frame, and it does not ({_gripper_text(hold)})",
            overridable=False, cable_hold=hold,
        )
    if force:
        return RestartGate(True, profile, f"{reason}; overridden by --force", forced=True, cable_hold=hold)
    return RestartGate(False, profile, reason, cable_hold=hold)


def _gripper_text(hold: CableHold) -> str:
    inputs = (hold.status or {}).get("inputs") if isinstance(hold.status, Mapping) else None
    label = inputs.get("gripper_status_label") if isinstance(inputs, Mapping) else None
    age = inputs.get("gripper_status_age_s") if isinstance(inputs, Mapping) else None
    if label in (None, "unknown"):
        return "its status is unknown" + (f", last frame {age:.1f} s ago" if isinstance(age, (int, float)) else "")
    return f"it reports {str(label).upper()}"


def evaluate(
    host: str,
    user: str,
    *,
    force: bool = False,
    ssh_options: Sequence[str] = (),
    api_host: str | None = None,
) -> RestartGate:
    if api_host is None:
        # A remembered address stands in for an unresolvable .local name.
        api_host = host_resolution.connect_address(host)
    ssh_options = host_resolution.with_ssh_options(ssh_options, host)
    target = f"{user}@{host}"
    port = os.environ.get("III_RUNTIME_API_PORT", "8765")
    api = api_host or host
    profile, ssh_error = provisioned_profile(target, ssh_options=ssh_options)
    if profile is None:
        # Nothing over SSH: only the Runtime API can report the hold.
        hold = read_cable_hold(api, port, target=None)
        return _unreadable(None, f"the Pi could not be queried over SSH: {ssh_error}", force, hold)
    if not profile:
        return RestartGate(True, None, "the Pi has no provisioned runtime profile")
    if profile in VIRTUAL_PROFILES:
        hold = read_cable_hold(api, port, target=target, ssh_options=ssh_options, profile=profile)
        if hold.held:
            return _held(profile, hold)
        if not hold.readable:
            return RestartGate(
                True, profile,
                f"profile {profile} flies the simulated PX4; its cable hold could not be read ({hold.detail})",
                cable_hold=hold,
            )
        return RestartGate(True, profile, f"profile {profile} flies the simulated PX4 and is not on the cable",
                           cable_hold=hold)
    if profile not in GATED_PROFILES:
        hold = read_cable_hold(api, port, target=target, ssh_options=ssh_options, profile=profile)
        return _unreadable(profile, f"the Pi's profile {profile!r} is unknown", force, hold)
    vehicle_error: str | None = None
    refusal: str | None = None
    try:
        vehicle = RuntimeApiClient(base_url=f"http://{api}:{port}", timeout_seconds=8.0).vehicle_status()
    except RuntimeApiError as exc:
        vehicle_error = f"the Runtime API's vehicle state could not be read: {exc}"
    else:
        refusal = vehicle_refusal(vehicle)
        if refusal in _NEVER_OVERRIDABLE:
            return RestartGate(False, profile, refusal, overridable=False)
    hold = read_cable_hold(api, port, target=target, ssh_options=ssh_options, profile=profile)
    if hold.held:
        return _held(profile, hold)
    if not hold.readable:
        return _hold_unreadable(profile, hold)
    if vehicle_error is not None:
        return _unreadable(profile, vehicle_error, force, hold)
    if refusal is not None:
        return _unreadable(profile, refusal, force, hold)
    downloading = px4_log_download_refusal(api, port)
    if downloading is not None:
        # The aircraft is disarmed, landed and off the cable: --force only
        # cuts the download.
        return _unreadable(profile, downloading, force, hold, needs_open_gripper=False)
    return RestartGate(True, profile, "the aircraft is disarmed and landed and not on the cable", cable_hold=hold)


def px4_log_download_refusal(host: str, port: str) -> str | None:
    """Why to wait: the system daemon is downloading PX4 logs ('iii flight-data pull').

    A restart would cut that download (and stop III's arming check that holds
    the aircraft on the ground meanwhile). An older API without flight data,
    or one that does not answer, does not block.
    """
    try:
        state = RuntimeApiClient(base_url=f"http://{host}:{port}", timeout_seconds=4.0).flight_data_status()
    except Exception:  # never let this check break the gate itself
        return None
    px4_log = state.get("px4_log") if isinstance(state, dict) else None
    if not isinstance(px4_log, dict) or not px4_log.get("blocking"):
        return None
    progress = float(px4_log.get("progress") or 0.0)
    eta = px4_log.get("eta_seconds")
    return (f"the PX4 log {px4_log.get('file') or ''} is downloading ({progress * 100:.0f}%"
            + (f", about {int(eta)} s left" if eta is not None else "") + "); wait for it or check "
            "'iii flight-data status'")


def rejection(command: str, gate: RestartGate, *, target: str) -> CommandResult:
    host = target.rsplit("@", 1)[-1]
    if gate.code == CABLE_HOLD:
        resolve = gate.cable_hold.resolve if gate.cable_hold is not None else None
        return _rejection(
            command, gate, target=target,
            summary="The aircraft may be hanging on the cable; nothing was changed and no service was restarted.",
            finding=Finding(CABLE_HOLD, gate.reason + (f". To resolve: {resolve}" if resolve else "")),
            next_actions=(NextAction(("iii", "system", "status", "--host", host), "See the system on the Pi."),),
        )
    if gate.code == CABLE_HOLD_UNREADABLE:
        return _rejection(
            command, gate, target=target,
            summary="The gripper could not be read, so the aircraft may be on the cable; nothing was changed "
                    "and no service was restarted.",
            finding=Finding(CABLE_HOLD_UNREADABLE, f"{gate.reason}. {_BRING_UP}."),
            next_actions=(
                NextAction(("iii", "system", "boot", "--host", host), "Bring the system up so the gripper is read.",
                           mutating=True),
                NextAction(("iii", "system", "status", "--host", host), "See the system on the Pi."),
            ),
        )
    overridable = gate.overridable and gate.reason not in _NEVER_OVERRIDABLE
    downloading = gate.reason.startswith("the PX4 log ")
    if downloading:
        tail = ". --force cuts the download (its logs stay on PX4; pull them again later)."
    elif overridable:
        tail = (". Power the flight controller and check its MAVLink link, or pass --force when you know the "
                "aircraft is disarmed on the ground and the gripper reports OPEN.")
    elif gate.reason in _NEVER_OVERRIDABLE:
        tail = ". --force does not override an armed or flying aircraft."
    else:
        tail = ". --force does not override this."
    return _rejection(
        command, gate, target=target,
        summary=(
            "A PX4 log is downloading on the Pi; nothing was changed and no service was restarted."
            if downloading else
            "The aircraft is not provably disarmed and landed; nothing was changed "
            "and no service was restarted."
        ),
        finding=Finding(GATE_REJECTED, gate.reason + tail),
        next_actions=(
            NextAction(
                ("iii", "px4", "inspect", "--host", host),
                "Inspect the Pi-side PX4 link.",
            ),
        ),
    )


def _rejection(
    command: str, gate: RestartGate, *, target: str, summary: str, finding: Finding,
    next_actions: tuple[NextAction, ...],
) -> CommandResult:
    return CommandResult(
        command=command,
        outcome=Outcome.REJECTED,
        summary=summary,
        code=GATE_REJECTED,
        target=target,
        profile=gate.profile,
        findings=(finding,),
        payload_schema="iii.vehicle-gate/v1",
        payload=gate.as_dict(),
        next_actions=next_actions,
    )
