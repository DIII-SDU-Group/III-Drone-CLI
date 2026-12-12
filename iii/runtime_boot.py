"""After a restart of the Pi's system daemon: wait for its auto-boot and report it.

``iii deploy dev``, ``iii deploy missions`` and ``iii host provision`` restart
the system daemon, which then boots III by itself on a provisioned Pi (never
starting the stack; docs/supervision-and-process-management.md, "Auto-boot").
They wait over SSH until the daemon's auto-boot has settled and report the
outcome:

- ``booted``: III runs, the stack is stopped (``iii system start`` next);
- ``held``: the operator shut III down earlier in this OS boot, so it stays
  down until ``iii system boot`` (a power cycle clears the hold); ``off``: ``iii system autoboot off``; neither is a failure;
- ``failed`` (every attempt failed), a wait that never settled, or no daemon
  answering: the command fails with the reason.

The wait is a self-contained Python script on the Pi that talks to the
daemon's socket (``ping`` carries ``autoboot``), so it needs neither the CLI
nor a sourced environment there.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import shlex
from typing import Any, Mapping

from .result import Finding, NextAction

WAIT_SECONDS = 180.0
# The wait's exit status when III is not booted for a reason that is a failure.
NOT_BOOTED_EXIT = 3

_WAIT_SCRIPT = r"""
import json, os, socket, sys, time
timeout = float(sys.argv[1])
env = {}
try:
    with open("/etc/iii/runtime.env", encoding="utf-8") as stream:
        for line in stream:
            key, sep, value = line.strip().partition("=")
            if sep:
                env[key] = value.strip().strip("'\"")
except OSError:
    pass
path = env.get("III_SYSTEM_DAEMON_SOCKET") or os.path.join(
    env.get("III_SYSTEM_RUNTIME_DIR") or "/run/iii", "system_manager.sock")
if not all(os.path.exists(item) for item in ("/home/iii/ws/install/setup.bash", "/home/iii/ws/.venv/bin/python")):
    print(json.dumps({"booted": None, "autoboot": {"state": "not_deployed", "settled": True,
          "detail": "the workspace is not deployed on the Pi yet, so the system daemon does not run; "
                    "deploy it with iii deploy dev --build"}}))
    sys.exit(0)
deadline = time.monotonic() + timeout
report = {"booted": None, "autoboot": {"state": "no_daemon", "detail": "the system daemon did not answer on " + path}}
while True:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5.0)
            client.connect(path)
            client.sendall(b'{"command": "ping"}\n')
            data = b""
            while not data.endswith(b"\n"):
                chunk = client.recv(65536)
                if not chunk:
                    break
                data += chunk
        result = json.loads(data.decode("utf-8") or "{}").get("result") or {}
        report = {"booted": result.get("booted"), "autoboot": result.get("autoboot")}
        if not isinstance(report["autoboot"], dict):
            report["autoboot"] = {"state": "unsupported", "settled": True,
                                  "detail": "the Pi's system daemon has no auto-boot (an older runtime)"}
        if report["autoboot"].get("settled"):
            break
    except (OSError, ValueError) as exc:
        report = {"booted": None, "autoboot": {"state": "no_daemon",
                  "detail": "the system daemon did not answer on " + path + ": " + str(exc)}}
    if time.monotonic() >= deadline:
        report["autoboot"] = dict(report["autoboot"], timed_out=True)
        break
    time.sleep(1.0)
print(json.dumps(report))
auto = report["autoboot"]
if report["booted"] is not True and (auto.get("timed_out") or auto.get("state") in ("failed", "no_daemon")):
    reason = auto.get("detail") or auto.get("state")
    if auto.get("timed_out"):
        reason = "auto-boot did not settle within %.0f s (%s: %s)" % (timeout, auto.get("state"), reason)
    print("III did not boot after the restart: " + str(reason), file=sys.stderr)
    sys.exit(3)
""".strip()


_ANNOUNCE_SCRIPT = r"""
import json, os, socket, sys
request = json.loads(sys.argv[1])
env = {}
try:
    with open("/etc/iii/runtime.env", encoding="utf-8") as stream:
        for line in stream:
            key, sep, value = line.strip().partition("=")
            if sep:
                env[key] = value.strip().strip("'\"")
except OSError:
    pass
path = env.get("III_SYSTEM_DAEMON_SOCKET") or os.path.join(
    env.get("III_SYSTEM_RUNTIME_DIR") or "/run/iii", "system_manager.sock")
try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5.0)
        client.connect(path)
        client.sendall((json.dumps(request) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data.decode("utf-8") or "{}")
    print("daemon restart announced" if reply.get("ok") else "daemon restart announcement: " + str(reply.get("error")))
except (OSError, ValueError) as exc:
    print("daemon restart not announced (no daemon answered on " + path + "): " + str(exc))
""".strip()
# An announcement older than this names nobody when the daemon stops; Ansible
# runs minutes before it restarts the daemon (more with --full).
ANNOUNCE_WINDOW_S = 120.0
PROVISION_ANNOUNCE_WINDOW_S = 1800.0


def announce_command(kind: str, *, operation: str = "daemon_restart", window_s: float = ANNOUNCE_WINDOW_S,
                     operation_id: str | None = None) -> str:
    """The remote shell command that tells the Pi's daemon who restarts it next.

    ``iii deploy dev``, ``iii deploy missions`` and ``iii host provision``
    restart the daemon through systemd; announced first, the daemon logs the
    requester (``kind``: ``deploy`` or ``provision``, this computer's user,
    host, pid and command line) and the flight it closes names them
    (docs/flight-data.md "Requests"). It never fails the deployment: a daemon
    that does not answer is only reported.
    """
    import uuid

    from . import requester

    request: dict[str, Any] = {
        "command": "lifecycle_check", "operation": operation, "announce": True, "force": True,
        "window_s": float(window_s), "operation_id": operation_id or f"{kind}-{uuid.uuid4().hex[:12]}",
    }
    found = requester.this_process(kind)
    if found:
        request["requester"] = found
    return f"python3 -c {shlex.quote(_ANNOUNCE_SCRIPT)} {shlex.quote(json.dumps(request))} || true"


def wait_command(timeout_seconds: float = WAIT_SECONDS) -> str:
    """The remote shell command that waits for the auto-boot and prints its report."""
    return f"python3 -c {shlex.quote(_WAIT_SCRIPT)} {timeout_seconds:.0f}"


@dataclass(frozen=True)
class BootReport:
    state: str
    booted: bool | None
    detail: str
    profile: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"state": self.state, "booted": self.booted, "detail": self.detail, "profile": self.profile}


def parse(stdout: str) -> BootReport | None:
    """The wait's report, from the last JSON line of its output."""
    for line in reversed((stdout or "").strip().splitlines()):
        try:
            document = json.loads(line)
        except ValueError:
            continue
        if not isinstance(document, dict):
            continue
        auto = document.get("autoboot") if isinstance(document.get("autoboot"), dict) else {}
        state = str(auto.get("state") or "unknown")
        if auto.get("timed_out"):
            state = "timed_out"
        return BootReport(
            state=state,
            booted=document.get("booted") if isinstance(document.get("booted"), bool) else None,
            detail=str(auto.get("detail") or ""),
            profile=auto.get("provisioned_profile"),
        )
    return None


def from_results(results: Any, stage: str = "boot") -> BootReport | None:
    """The report of the ``boot`` stage among a command's stage results."""
    for entry in reversed(list(results or ())):
        if isinstance(entry, Mapping) and entry.get("stage") == stage:
            return parse(str(entry.get("stdout") or ""))
    return None


def findings(report: BootReport | None) -> tuple[Finding, ...]:
    if report is None:
        return ()
    if report.booted:
        return (Finding(
            "III_RUNTIME_BOOTED",
            f"III booted{f' (profile {report.profile})' if report.profile else ''} after the restart; "
            "the stack is stopped until iii system start.",
            severity="info",
        ),)
    if report.state == "held":
        return (Finding("III_RUNTIME_HELD_DOWN", report.detail, severity="warning"),)
    if report.state == "off":
        return (Finding("III_RUNTIME_AUTOBOOT_OFF", report.detail, severity="info"),)
    if report.state == "not_deployed":
        return (Finding("III_RUNTIME_NOT_DEPLOYED", report.detail, severity="info"),)
    if report.state in ("failed", "timed_out", "no_daemon"):
        return (Finding("III_RUNTIME_NOT_BOOTED", report.detail or report.state, severity="error"),)
    return (Finding("III_RUNTIME_NOT_BOOTED", report.detail or f"auto-boot {report.state}", severity="info"),)


def summary(report: BootReport | None) -> str:
    """One sentence for a command's summary."""
    if report is None:
        return ""
    if report.booted:
        return " III is booted with the stack stopped."
    if report.state == "held":
        return " III stays shut down (operator shutdown in this OS boot); boot it with iii system boot."
    if report.state == "off":
        return " Auto-boot is off on the Pi; III is not booted."
    if report.state == "not_deployed":
        return " The workspace is not deployed on the Pi yet, so III does not run."
    return " III is not booted."


def next_actions(report: BootReport | None, host: str) -> tuple[NextAction, ...]:
    if report is None:
        return ()
    if report.booted:
        return (NextAction(("iii", "system", "start", "--host", host),
                           "Start the stack on the booted runtime.", mutating=True),)
    if report.state == "not_deployed":
        return (NextAction(("iii", "deploy", "dev", "--host", host, "--build"),
                           "Deploy the workspace; III boots after it.", mutating=True),)
    return (
        NextAction(("iii", "system", "status", "--host", host), "See why III is not booted (auto-boot)."),
        NextAction(("iii", "system", "boot", "--host", host), "Boot III.", mutating=True),
    )


# -- the deploy's parameter sync: a fresh vehicle reading before writing -----------

# One bounded wait for the DDS agent and a fresh vehicle reading after the
# restart. The Runtime API answers and reads PX4 within a few seconds of its
# restart (the CLI's PX4 baseline check allows it 30 s to settle), and PX4's
# uXRCE-DDS client finds the restarted agent within about 10 s; 45 s covers both
# with margin while keeping a deployment that cannot read the vehicle short.
VEHICLE_WAIT_SECONDS = 45.0
GATED_PROFILES = ("real", "opti_track")
AGENT = "micro_ros_agent"

SYNC = "sync"  # a fresh disarmed-and-landed reading: sync without --force
FORCE = "force"  # no fresh reading within the bound: sync with --force
BLOCK = "block"  # a fresh armed or flying reading: no sync


@dataclass(frozen=True)
class ParameterGate:
    decision: str
    reason: str
    waited_seconds: float = 0.0
    reading: str | None = None

    @property
    def force(self) -> bool:
        return self.decision == FORCE

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "waited_seconds": round(self.waited_seconds, 1),
            "reading": self.reading,
        }


def _evidence(vehicle: Mapping[str, Any], name: str) -> tuple[Any, bool]:
    """(value, fresh) of the vehicle's armed or in_air evidence."""
    fields = vehicle.get("telemetry_fields")
    evidence = fields.get(name) if isinstance(fields, Mapping) else None
    if isinstance(evidence, Mapping):
        return evidence.get("value"), evidence.get("freshness") == "fresh"
    return vehicle.get(name), vehicle.get("freshness") == "fresh"


def describe_reading(vehicle: Any) -> str:
    if not isinstance(vehicle, Mapping):
        return "no vehicle reading"
    parts = []
    for name in ("armed", "in_air"):
        value, fresh = _evidence(vehicle, name)
        parts.append(f"{name}={value} ({'fresh' if fresh else 'not fresh'})")
    return ", ".join(parts)


def fresh_flight_report(vehicle: Any) -> str | None:
    """'vehicle is armed' / 'vehicle is in flight' for a fresh such reading, else None."""
    if not isinstance(vehicle, Mapping):
        return None
    for name, text in (("armed", "vehicle is armed"), ("in_air", "vehicle is in flight")):
        value, fresh = _evidence(vehicle, name)
        if value is True and fresh:
            return text
    return None


def _agent_ready(status: Any) -> tuple[bool, str]:
    result = status.get("result") if isinstance(status, Mapping) else None
    result = result if isinstance(result, Mapping) else {}
    daemon = result.get("daemon") if isinstance(result.get("daemon"), Mapping) else result
    agent = (daemon.get("services") or {}).get(AGENT) if isinstance(daemon, Mapping) else None
    if not isinstance(agent, Mapping):
        return False, f"{AGENT} not reported"
    if agent.get("ready"):
        return True, f"{AGENT} ready"
    # Starting is not an error: the daemon's state (lifecycle_text).
    from .lifecycle_progress import text

    return False, f"{AGENT} {text.service_state_text(agent)}"


def wait_for_parameter_gate(
    client: Any,
    *,
    booted: bool,
    timeout_seconds: float = VEHICLE_WAIT_SECONDS,
    poll_seconds: float = 1.0,
    clock: Any = None,
    sleep: Any = None,
    progress: Any = None,
) -> ParameterGate:
    """Wait (bounded) for the DDS agent and a fresh vehicle reading through the Runtime API.

    A fresh armed or flying reading blocks at once; a fresh disarmed-and-landed
    reading with the agent ready (when III is booted) syncs without --force;
    no such reading within the bound syncs with --force (``iii config sync
    --force`` still refuses a known-armed reading).
    """
    import time

    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    from .host_clock import vehicle_refusal
    from .runtime_api_client import RuntimeApiError

    started = clock()
    deadline = started + timeout_seconds
    last_note = None
    waiting_on = "no reading yet"
    reading = None
    while True:
        try:
            vehicle = client.vehicle_status()
            vehicle_error = None
        except RuntimeApiError as exc:
            vehicle, vehicle_error = None, f"the Runtime API's vehicle state could not be read: {exc}"
        reading = describe_reading(vehicle) if vehicle is not None else None
        flying = fresh_flight_report(vehicle)
        if flying is not None:
            return ParameterGate(BLOCK, flying, clock() - started, reading)
        if booted:
            try:
                agent_ready, agent_note = _agent_ready(client.command("runtime.status", {}))
            except RuntimeApiError as exc:
                agent_ready, agent_note = False, f"runtime status could not be read: {exc}"
        else:
            agent_ready, agent_note = True, "III is not booted, so the agent is not waited for"
        refusal = vehicle_error or vehicle_refusal(vehicle)
        if agent_ready and refusal is None:
            return ParameterGate(SYNC, "PX4 reports the aircraft disarmed and landed", clock() - started, reading)
        waiting_on = "; ".join(item for item in (None if agent_ready else agent_note, refusal) if item)
        if progress is not None and waiting_on != last_note:
            progress.write(f"[wait] parameter sync: waiting for {waiting_on}\n")
            progress.flush()
            last_note = waiting_on
        if clock() >= deadline:
            return ParameterGate(
                FORCE,
                f"no fresh vehicle reading within {timeout_seconds:.0f} s ({waiting_on})",
                clock() - started,
                reading,
            )
        sleep(min(poll_seconds, max(0.0, deadline - clock())))
