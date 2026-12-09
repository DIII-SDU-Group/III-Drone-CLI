"""``iii viz``: live visualization over Wi-Fi and bag playback.

docs/live-visualization.md. On the runtime host (routed there like ``iii
system``): ``start <profile>``, ``stop`` and ``status`` of the system daemon's
forwarding service, off by default. On the ground computer: ``open
<profile>`` starts RViz in this checkout's devcontainer in the visualization
domain, and ``play <flight>`` replays a pulled flight's bag into a
laptop-local domain with the perception layers, the site's true structure
and the stored overviews, under a terminal UI (``viz_replay.py``).

The profiles are ``config/visualization/*.yaml`` in III-Drone-Supervision,
loaded from the checkout.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import importlib
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence

import yaml

from .result import CommandResult, Finding, NextAction, Outcome


CONTAINER_WORKSPACE = "/home/iii/ws"
CONTAINER_USER = "iii"
SUPERVISION_RELATIVE = Path("src/III-Drone-Supervision")
XAUTHORITY_RELATIVE = Path(".cache/iii/viz/Xauthority")
RVIZ_LOG_DIR = "/tmp/iii-viz"

Runner = Callable[..., subprocess.CompletedProcess]

# Opens the X display without creating a window: RViz would fail the same way.
_X_CHECK = (
    "import ctypes, sys\n"
    "x = ctypes.CDLL('libX11.so.6'); x.XOpenDisplay.restype = ctypes.c_void_p\n"
    "d = x.XOpenDisplay(None)\n"
    "sys.exit(0 if d else 3)\n"
)


def _env(args: argparse.Namespace) -> dict[str, str]:
    value = getattr(args, "_iii_environment", None)
    return dict(os.environ if value is None else value)


def _result(
    action: str,
    outcome: Outcome,
    code: str,
    summary: str,
    *,
    display: str = "",
    findings: Sequence[Finding] = (),
    next_actions: Sequence[NextAction] = (),
    payload: Mapping[str, Any] | None = None,
    terminal: str = "Nothing else to do.",
) -> CommandResult:
    return CommandResult(
        command=f"iii viz {action}",
        outcome=outcome,
        summary=summary,
        code=code,
        findings=tuple(findings),
        next_actions=tuple(next_actions),
        terminal_reason=None if next_actions else terminal,
        payload_schema="iii.viz/v1",
        payload={"display": display, **(payload or {})},
    )


# ------------------------------------------------------------- profiles


def _profiles_module(workspace: Path | None):
    """iii_drone_supervision.visualization.profiles, from the checkout when known."""
    if workspace is not None:
        source = str(workspace / SUPERVISION_RELATIVE)
        if source not in sys.path:
            sys.path.insert(0, source)
    return importlib.import_module("iii_drone_supervision.visualization.profiles")


def _workspace(env: Mapping[str, str]) -> Path | None:
    from .flight_data import workspace_root

    return workspace_root(dict(env))


# ------------------------------------------------------------ runtime host


def _daemon():
    from .system_client import DaemonClient

    return DaemonClient()


def _format_status(status: Mapping[str, Any]) -> str:
    domains = f"domain {status.get('stack_domain')} -> {status.get('viz_domain')}"
    if not status.get("forwarding"):
        known = ", ".join(status.get("available_profiles") or []) or "none"
        return f"Visualization forwarding: off ({domains}; profiles: {known})"
    lines = [
        f"Visualization forwarding: ON, profile {status.get('profile')} ({domains}), "
        f"since {status.get('since')}"
    ]
    if status.get("alive") is False:
        lines.append(f"  the bridge is restarting (exits {status.get('exits')})")
    for topic in status.get("topics") or []:
        limit = f"  at most {topic['max_rate_hz']:g} Hz" if topic.get("max_rate_hz") else ""
        lines.append(f"  {topic['name']}{limit}")
    lines.append("Stop it before flight: iii viz stop")
    return "\n".join(lines)


def status_line(visualization: Any) -> str | None:
    """``iii system status``'s line about forwarding; None when not reported."""
    if not isinstance(visualization, Mapping) or "forwarding" not in visualization:
        return None
    if not visualization.get("forwarding"):
        return "Visualization forwarding: off"
    return (
        f"Visualization forwarding: ON, profile {visualization.get('profile')} to domain "
        f"{visualization.get('viz_domain')} - stop it before flight (iii viz stop)"
    )


def _daemon_call(action: str, request: dict, client_factory=_daemon) -> CommandResult:
    client = client_factory()
    if not client.ping():
        return _result(
            action, Outcome.REJECTED, "III_VIZ_DAEMON_UNAVAILABLE",
            "The system daemon is not running here.",
            findings=(Finding("III_VIZ_DAEMON_UNAVAILABLE", "iii viz runs in the system daemon"),),
            next_actions=(NextAction(("iii", "system", "boot"), "Start the system daemon first."),),
        )
    try:
        result = client._request(request, timeout_sec=30.0)
    except RuntimeError as exc:
        if str(exc).startswith("Unknown command: viz_"):
            return _result(
                action, Outcome.REJECTED, "III_VIZ_DAEMON_OUTDATED",
                "The running system daemon predates iii viz.",
                findings=(Finding("III_VIZ_DAEMON_OUTDATED", str(exc)),),
                next_actions=(
                    NextAction(("iii", "deploy", "dev"),
                               "Pi: deploy (it restarts the daemon) while the aircraft is disarmed and landed."),
                    NextAction(("iii", "system", "daemon", "restart"), "SIM: restart the system daemon."),
                ),
            )
        code = getattr(exc, "code", None) or "III_VIZ_FAILED"
        return _result(
            action, Outcome.REJECTED if getattr(exc, "code", None) else Outcome.FAILED,
            f"III_{code}" if not str(code).startswith("III_") else str(code),
            f"iii viz {action} was refused: {exc}",
            findings=(Finding(str(code), str(exc)),),
            next_actions=(NextAction(("iii", "viz", "status"), "See what is forwarded and the profiles."),),
        )
    return _ok(action, result)


def _ok(action: str, result: Mapping[str, Any]) -> CommandResult:
    if action == "start":
        summary = (
            f"Forwarding profile {result.get('profile')} is already on."
            if result.get("already_running")
            else f"Forwarding profile {result.get('profile')} into domain {result.get('viz_domain')}."
        )
        next_actions = (
            NextAction(("iii", "viz", "open", str(result.get("profile"))), "Open RViz on the ground computer."),
            NextAction(("iii", "viz", "stop"), "Stop forwarding before flight."),
        )
        return _result(action, Outcome.SUCCESS, "III_VIZ_STARTED", summary, display=_format_status(result),
                       next_actions=next_actions, payload={"visualization": dict(result)})
    if action == "stop":
        summary = (
            "Visualization forwarding was already off."
            if result.get("already_stopped")
            else f"Stopped forwarding profile {result.get('stopped_profile')}."
        )
        return _result(action, Outcome.SUCCESS, "III_VIZ_STOPPED", summary, display=_format_status(result),
                       payload={"visualization": dict(result)}, terminal="Forwarding is off.")
    summary = (
        f"Forwarding profile {result.get('profile')}." if result.get("forwarding") else "Forwarding is off."
    )
    return _result(action, Outcome.SUCCESS, "III_VIZ_STATUS", summary, display=_format_status(result),
                   payload={"visualization": dict(result)}, terminal="Status only.")


def start(args: argparse.Namespace) -> CommandResult:
    return _daemon_call("start", {"command": "viz_start", "profile": args.viz_profile})


def stop(args: argparse.Namespace) -> CommandResult:
    return _daemon_call("stop", {"command": "viz_stop"})


def status(args: argparse.Namespace) -> CommandResult:
    return _daemon_call("status", {"command": "viz_status"})


# ---------------------------------------------------------- ground computer


class VizError(RuntimeError):
    def __init__(self, code: str, message: str, *, next_actions: Sequence[NextAction] = ()):
        super().__init__(message)
        self.code = code
        self.next_actions = tuple(next_actions)


def _run(command: Sequence[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(list(command), check=False, text=True, capture_output=True, **kwargs)


def container_id(workspace: Path, runner: Runner = _run) -> str:
    try:
        completed = runner(
            ["docker", "ps", "--filter", f"label=devcontainer.local_folder={workspace}", "--format", "{{.ID}}"]
        )
    except FileNotFoundError as exc:
        raise VizError(
            "III_VIZ_DOCKER_UNAVAILABLE",
            "docker is not available here: iii viz open and play run on the ground computer, "
            "not inside the devcontainer",
        ) from exc
    ids = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
    if completed.returncode or len(ids) != 1:
        raise VizError(
            "III_VIZ_CONTAINER_UNAVAILABLE",
            f"expected one running devcontainer for {workspace}, found {len(ids)}"
            + (f" ({completed.stderr.strip()})" if completed.returncode and completed.stderr else ""),
            next_actions=(NextAction(("./iii-dev", "container", "up"), "Start the workspace devcontainer."),),
        )
    return ids[0]


def container_path(workspace: Path, path: Path) -> str:
    relative = None
    for inside, root in ((Path(os.path.abspath(path)), Path(os.path.abspath(workspace))),
                         (path.resolve(), workspace.resolve())):
        try:
            relative = inside.relative_to(root)
            break
        except ValueError:
            continue
    if relative is None:
        raise VizError(
            "III_VIZ_OUTSIDE_WORKSPACE",
            f"{path} is outside the checkout {workspace}; the devcontainer sees only the checkout",
        )
    return f"{CONTAINER_WORKSPACE}/{relative.as_posix()}"


def _x_environment(workspace: Path, env: Mapping[str, str]) -> dict[str, str]:
    """DISPLAY and this session's X cookie for the container.

    The container's own XAUTHORITY is a copy from the session it was created
    in, so the current cookie goes through the checkout mount.
    """
    display = env.get("DISPLAY", "")
    if not display:
        raise VizError("III_VIZ_NO_DISPLAY", "DISPLAY is not set: run iii viz from the laptop's desktop session")
    x_env = {"DISPLAY": display, "QT_X11_NO_MITSHM": "1"}
    source = env.get("XAUTHORITY", "")
    if source and os.access(source, os.R_OK):
        target = workspace / XAUTHORITY_RELATIVE
        target.parent.mkdir(parents=True, exist_ok=True)
        data = Path(source).read_bytes()
        target.touch(mode=0o600, exist_ok=True)
        os.chmod(target, 0o600)
        target.write_bytes(data)
        x_env["XAUTHORITY"] = f"{CONTAINER_WORKSPACE}/{XAUTHORITY_RELATIVE.as_posix()}"
    return x_env


def _exec(container: str, script: str, x_env: Mapping[str, str], *, detach: bool = False,
          interactive: bool = False) -> list[str]:
    command = ["docker", "exec"]
    if detach:
        command.append("-d")
    if interactive:
        command.append("-i")
    command += ["--user", CONTAINER_USER, "--workdir", CONTAINER_WORKSPACE]
    for key, value in x_env.items():
        command += ["-e", f"{key}={value}"]
    setup = f"source {CONTAINER_WORKSPACE}/setup/setup_dev.bash >/dev/null 2>&1; "
    return command + [container, "bash", "-lc", setup + script]


def _ros_exports(domain: int, discovery: str, peer: str | None) -> str:
    exports = {
        "ROS_DOMAIN_ID": str(domain),
        "ROS_AUTOMATIC_DISCOVERY_RANGE": discovery,
        "RMW_IMPLEMENTATION": "rmw_fastrtps_cpp",
    }
    exports["ROS_STATIC_PEERS"] = peer or ""
    return "export " + " ".join(f"{key}={shlex.quote(value)}" for key, value in exports.items()) + "; "


def _check_display(container: str, x_env: Mapping[str, str], runner: Runner) -> None:
    script = "command -v rviz2 >/dev/null || exit 4; exec python3 -c " + shlex.quote(_X_CHECK)
    completed = runner(_exec(container, script, x_env))
    if completed.returncode == 4:
        raise VizError("III_VIZ_RVIZ_MISSING", "rviz2 is not installed in the devcontainer")
    if completed.returncode:
        raise VizError(
            "III_VIZ_DISPLAY_UNAVAILABLE",
            f"the devcontainer cannot open the X display {x_env.get('DISPLAY')} "
            f"(status {completed.returncode}); run from the laptop's desktop session",
        )


def launch_rviz(
    container: str,
    rviz_config: str,
    profile_name: str,
    x_env: Mapping[str, str],
    *,
    domain: int,
    discovery: str,
    peer: str | None,
    sim_time: bool,
    runner: Runner = _run,
) -> str:
    """Start RViz detached in the container; returns its log path there."""
    _check_display(container, x_env, runner)
    log = f"{RVIZ_LOG_DIR}/rviz-{profile_name}-{'play' if sim_time else 'live'}.log"
    arguments = ["rviz2", "-d", rviz_config]
    if sim_time:
        arguments += ["--ros-args", "-p", "use_sim_time:=true"]
    script = (
        _ros_exports(domain, discovery, peer)
        + f"mkdir -p {RVIZ_LOG_DIR}; exec {shlex.join(arguments)} > {shlex.quote(log)} 2>&1"
    )
    completed = runner(_exec(container, script, x_env, detach=True))
    if completed.returncode:
        raise VizError("III_VIZ_RVIZ_FAILED", f"RViz did not start: {(completed.stderr or '').strip()}")
    return log


GROUND_LAYERS_RELATIVE = Path("src/III-Drone-Supervision/iii_drone_supervision/visualization/ground_layers_node.py")


def launch_ground_layers(
    container: str,
    mount: Path,
    workspace: Path,
    *,
    domain: int,
    discovery: str,
    peer: str | None,
    profile: str,
    runner: Runner = _run,
) -> str | None:
    """Start (or restart) the live ground layers detached in the container; returns its log, or None without a site."""
    from . import viz_replay

    site = workspace / viz_replay.SITE_RELATIVE
    if not site.is_file():
        return None
    log = f"{RVIZ_LOG_DIR}/ground-layers-live.log"
    pid = f"{RVIZ_LOG_DIR}/ground-layers-live.pid"
    arguments = ["python3", container_path(mount, workspace / GROUND_LAYERS_RELATIVE), "--ros-args",
                 "-p", f"site_file:={container_path(mount, site)}", "-p", f"profile:={profile}",
                 "-p", "datum_offset:=auto"]
    overviews = workspace / "flight-data" / profile / "overviews"
    if overviews.is_dir():
        arguments += ["-p", f"overview_dir:={container_path(mount, overviews)}"]
    script = (
        _ros_exports(domain, discovery, peer)
        + f"mkdir -p {RVIZ_LOG_DIR}; [ -r {pid} ] && kill $(cat {pid}) 2>/dev/null; echo $$ > {pid}; "
        + f"exec {shlex.join(arguments)} > {shlex.quote(log)} 2>&1"
    )
    completed = runner(_exec(container, script, {}, detach=True))
    if completed.returncode:
        raise VizError("III_VIZ_GROUND_LAYERS_FAILED", f"the ground layers did not start: {(completed.stderr or '').strip()}")
    return log


def _peer_address(args: argparse.Namespace, env: Mapping[str, str]) -> tuple[str | None, str]:
    """The runtime host's IPv4 address for unicast discovery, and a note."""
    if getattr(args, "peer", None):
        return args.peer, f"unicast discovery to {args.peer}"
    host = getattr(args, "runtime_host", None)
    if not host:
        # No --host and no stored host: the local runtime, the SIM devcontainer.
        return None, "SIM (no --host and no stored host): the bridge runs in this devcontainer"
    from . import host_resolution

    try:
        resolved = host_resolution.resolve(host)
    except host_resolution.HostResolutionError:
        return None, f"multicast discovery only ({host} does not resolve)"
    if resolved.fallback_address:
        return resolved.fallback_address, f"unicast discovery to {host} ({resolved.fallback_address}, last known)"
    if resolved.addresses:
        return resolved.addresses[0], f"unicast discovery to {host} ({resolved.addresses[0]})"
    addresses = host_resolution.lookup_ipv4(host)
    if addresses:
        return addresses[0], f"unicast discovery to {host} ({addresses[0]})"
    return None, f"multicast discovery only ({host} does not resolve)"


# ------------------------------------------------------------ data check
#
# RViz lists a topic as soon as discovery sees its publisher, but the data
# itself may never arrive: a firewall on the laptop (ufw) that drops inbound
# UDP from the Pi lets the laptop's own discovery out and keeps the Pi's
# traffic out (2026-12-03). After RViz starts, ``iii viz open`` subscribes
# in the visualization domain with the same discovery settings and waits for
# one message of the profile's topics.

DEFAULT_CHECK_TIMEOUT_SEC = 10.0
PROBE_MARKER = "III_VIZ_PROBE "

# Runs in the devcontainer: one participant in the visualization domain that
# subscribes to the profile's topics with their QoS (serialized, never
# decoded) until a message arrives or the time is up, then prints one JSON line.
_PROBE = r"""
import json, sys, time
topics, timeout = json.loads(sys.argv[1]), float(sys.argv[2])
import rclpy
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
from rosidl_runtime_py.utilities import get_message
rclpy.init()
node = rclpy.create_node("iii_viz_data_check")
received, unsubscribed = {}, []
def count(name):
    return lambda message: received.__setitem__(name, received.get(name, 0) + 1)
for topic in topics:
    try:
        message_type = get_message(topic["type"])
    except Exception:
        unsubscribed.append(topic["name"])
        continue
    reliable = topic["reliability"] == "reliable"
    latched = topic["durability"] == "transient_local"
    qos = QoSProfile(
        history=HistoryPolicy.KEEP_LAST, depth=topic["depth"],
        reliability=ReliabilityPolicy.RELIABLE if reliable else ReliabilityPolicy.BEST_EFFORT,
        durability=DurabilityPolicy.TRANSIENT_LOCAL if latched else DurabilityPolicy.VOLATILE,
    )
    node.create_subscription(message_type, topic["name"], count(topic["name"]), qos, raw=True)
discovered = set()
def discover():
    for topic in topics:
        if topic["name"] not in discovered and node.count_publishers(topic["name"]) > 0:
            discovered.add(topic["name"])
start = time.monotonic()
while time.monotonic() - start < timeout and not received:
    rclpy.spin_once(node, timeout_sec=0.1)
    discover()
discover()
print("III_VIZ_PROBE " + json.dumps({
    "discovered": sorted(discovered), "received": received, "unsubscribed": unsubscribed,
    "waited_sec": round(time.monotonic() - start, 1),
}), flush=True)
node.destroy_node()
rclpy.try_shutdown()
"""


def fastdds_port_range(domain: int) -> tuple[int, int]:
    """The UDP ports Fast DDS uses in a domain: 7400 + 250 * domain, 250 ports.

    The RTPS port mapping (PB 7400, DG 250): discovery multicast d0 = 0,
    discovery unicast d1 = 10 and user unicast d3 = 11 plus 2 per
    participant all fall in the domain's block of 250.
    """
    if not 0 <= domain <= 231:  # the block must end below UDP port 65536
        raise ValueError(f"domain {domain} has no Fast DDS port block (0..231)")
    first = 7400 + 250 * domain
    return first, first + 249


def firewall_argv(domain: int, network: str | None) -> tuple[str, ...]:
    """The ufw rule that lets the runtime host's visualization traffic in (for the operator to run)."""
    first, last = fastdds_port_range(domain)
    return ("sudo", "ufw", "allow", "proto", "udp", "from", network or "<network>/24", "to", "any",
            "port", f"{first}:{last}", "comment", f"iii viz domain {domain}")


def firewall_command(domain: int, network: str | None) -> str:
    return shlex.join(firewall_argv(domain, network))


def parse_route_source(route_output: str) -> tuple[str | None, str | None]:
    """(source address, device) from ``ip -o -4 route get <peer>``."""
    words = route_output.split()
    source = device = None
    for key, value in zip(words, words[1:]):
        if key == "src" and source is None:
            source = value
        elif key == "dev" and device is None:
            device = value
    return source, device


def network_of(address: str, addr_output: str) -> str:
    """The network (CIDR) of ``address`` from ``ip -o -4 addr show``; /24 when not listed."""
    import ipaddress

    for word in addr_output.split():
        if "/" in word and word.split("/", 1)[0] == address:
            try:
                return str(ipaddress.ip_interface(word).network)
            except ValueError:
                break
    return str(ipaddress.ip_network(f"{address}/24", strict=False))


def local_network(peer: str | None, runner: Runner = _run) -> tuple[str | None, str | None]:
    """This computer's address and network on the interface that reaches ``peer``."""
    if not peer:
        return None, None
    try:
        route = runner(["ip", "-o", "-4", "route", "get", peer])
        source, device = parse_route_source(route.stdout or "") if not route.returncode else (None, None)
        if not source:
            return None, None
        addresses = runner(["ip", "-o", "-4", "addr", "show"] + (["dev", device] if device else []))
        return source, network_of(source, "" if addresses.returncode else (addresses.stdout or ""))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, None


def ufw_enabled(runner: Runner = _run, config: Path = Path("/etc/ufw/ufw.conf")) -> bool | None:
    """Whether ufw filters here (its service is active and it is enabled); None when unknown. No root."""
    try:
        active = runner(["systemctl", "is-active", "ufw"])
    except (OSError, subprocess.SubprocessError):
        return None
    if (active.stdout or "").strip() != "active":
        return False if (active.stdout or "").strip() else None
    try:
        settings = config.read_text(encoding="utf-8")
    except OSError:
        return True  # the service runs; whether it filters is not readable
    for line in settings.splitlines():
        if line.strip().startswith("ENABLED="):
            return line.split("=", 1)[1].strip().strip("'\"").lower() == "yes"
    return True


def probe_topics(profile) -> list[dict[str, Any]]:
    return [
        {"name": topic.name, "type": topic.type, "reliability": topic.qos.reliability,
         "durability": topic.qos.durability, "depth": topic.qos.depth}
        for topic in profile.topics
    ]


def parse_probe_output(output: str) -> dict[str, Any] | None:
    import json

    for line in reversed((output or "").splitlines()):
        if line.startswith(PROBE_MARKER):
            try:
                value = json.loads(line[len(PROBE_MARKER):])
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


def run_probe(
    container: str,
    topics: Sequence[Mapping[str, Any]],
    *,
    domain: int,
    peer: str | None,
    timeout: float,
    runner: Runner = _run,
) -> tuple[dict[str, Any] | None, str]:
    """Runs the data check in the container; (its report or None, the reason when None)."""
    import json

    script = (
        _ros_exports(domain, "SUBNET", peer)
        + "exec python3 -c " + shlex.quote(_PROBE) + " "
        + shlex.quote(json.dumps(list(topics))) + " " + shlex.quote(f"{timeout:g}")
    )
    try:
        completed = runner(_exec(container, script, {}), timeout=timeout + 30)
    except subprocess.TimeoutExpired:
        return None, f"the check did not finish within {timeout + 30:g} s"
    report = parse_probe_output(completed.stdout or "")
    if report is None:
        tail = " ".join(((completed.stderr or "") + (completed.stdout or "")).strip().splitlines()[-3:])
        return None, f"the check ended with status {completed.returncode}" + (f": {tail}" if tail else "")
    return report, ""


def assess_data_check(
    report: Mapping[str, Any] | None,
    *,
    profile_name: str,
    domain: int,
    peer: str | None,
    network: str | None,
    ufw: bool | None,
    timeout: float,
    failure: str = "",
) -> dict[str, Any]:
    """What the data check means: status, outcome, code, a line, findings and next steps.

    ``status`` is ``data`` (a message arrived), ``no_data`` (the profile's
    topics are discovered, nothing arrives: inbound UDP from the runtime host
    is likely blocked), ``nothing_discovered`` or ``check_failed``.
    """
    first, last = fastdds_port_range(domain)
    ports = f"UDP {first}-{last}"
    remote = peer is not None
    command = firewall_command(domain, network) if remote else None
    base = {"domain": domain, "port_range": [first, last], "peer": peer, "network": network,
            "ufw_enabled": ufw, "firewall_command": command, "timeout_sec": timeout}
    status_action = NextAction(("iii", "viz", "status"), "See whether and what the Pi forwards.")
    start = NextAction(("iii", "viz", "start", profile_name), "Forward the profile on the Pi.")
    allow_reason = (f"accept the Pi's visualization traffic (domain {domain}, {ports}) from "
                    f"{network or 'the Pi network'}; run it yourself, once per network.")
    allow = NextAction(firewall_argv(domain, network), allow_reason[0].upper() + allow_reason[1:],
                       mutating=True) if remote else None

    def verdict(status: str, code: str, line: str, message: str, actions: Sequence[NextAction]) -> dict:
        return {**base, "status": status, "outcome": Outcome.WARNING, "code": code, "line": line,
                "findings": (Finding(code, message, severity="warning"),), "next_actions": tuple(actions)}

    if report is None:
        message = f"Could not check that data arrives: {failure or 'no report'}."
        return {**verdict("check_failed", "III_VIZ_CHECK_FAILED", "Data check: not done", message, ()),
                "firewall_command": None}
    discovered = list(report.get("discovered") or [])
    received = {str(k): int(v) for k, v in (report.get("received") or {}).items()}
    base.update(discovered=discovered, received=received, waited_sec=report.get("waited_sec"))
    if received:
        return {**base, "firewall_command": None, "status": "data", "outcome": Outcome.SUCCESS,
                "code": "III_VIZ_OPENED",
                "line": f"Data check: messages arrive in domain {domain} ({', '.join(sorted(received))})",
                "findings": (), "next_actions": (NextAction(("iii", "viz", "stop"), "Stop forwarding before flight."),)}
    if discovered:
        line = (f"Data check: {len(discovered)} of the profile's topics discovered, "
                f"no message within {timeout:g} s")
        seen = f"The profile's topics are discovered ({len(discovered)}) but no message arrived within {timeout:g} s"
        if not remote:
            message = f"{seen}: check that the stack publishes them (iii system status)."
            return verdict("no_data", "III_VIZ_NO_DATA", line, message, (status_action,))
        if ufw is False:
            message = (f"{seen}: ufw is not active here, so check other firewalls on this computer "
                       f"({ports} from {peer}) and that the stack publishes the topics on the Pi "
                       "(iii system status).")
            return verdict("no_data", "III_VIZ_NO_DATA", line, message, (status_action,))
        message = (f"{seen}: inbound UDP from the Pi ({peer}) is likely blocked on this computer"
                   + (" (ufw is active)" if ufw else "")
                   + f". Allow the visualization domain {domain}'s ports ({ports}) from "
                   f"{network or 'the Pi network'} (Next).")
        return verdict("no_data", "III_VIZ_NO_DATA", line, message, (allow, status_action))
    line = f"Data check: no topic of the profile discovered within {timeout:g} s"
    if not remote:
        message = f"No topic of the profile was discovered in domain {domain}: forwarding is off."
        return verdict("nothing_discovered", "III_VIZ_NOTHING_DISCOVERED", line, message, (start, status_action))
    message = (f"No topic of the profile was discovered in domain {domain} within {timeout:g} s: forwarding "
               f"is off on the Pi, this computer is not on the Pi's network, {peer} is not the Pi's address "
               "(--peer), or the Pi's visualization domain differs (III_VIZ_DOMAIN_ID, iii viz status)"
               + (f"; ufw is active here and may also drop the Pi's discovery ({ports})." if ufw else "."))
    actions = [status_action, start]
    if ufw and allow is not None:
        actions.append(replace(allow, reason=f"If forwarding is on: {allow_reason}"))
    return verdict("nothing_discovered", "III_VIZ_NOTHING_DISCOVERED", line, message, actions)


def _failure(action: str, exc: VizError) -> CommandResult:
    return _result(
        action, Outcome.REJECTED, exc.code, f"iii viz {action}: {exc}",
        findings=(Finding(exc.code, str(exc)),),
        next_actions=exc.next_actions or (NextAction(("iii", "viz", action, "--help"), "See the options."),),
    )


def _host_profile(args: argparse.Namespace, env: Mapping[str, str], runner: Runner) -> str:
    """The runtime host's profile: provisioned on the selected host, else SIM."""
    from . import runtime_routing

    host = getattr(args, "runtime_host", None)
    if not host:
        return "sim"
    selection = getattr(args, "_iii_host_selection", None)
    where = selection.describe() if selection is not None and selection.host else host
    try:
        return runtime_routing.provisioned_profile(
            runner(runtime_routing.provisioned_profile_command(host, env), timeout=30), where
        )
    except subprocess.TimeoutExpired:
        raise VizError("III_VIZ_HOST_PROFILE_UNAVAILABLE",
                       f"the profile provisioned on the runtime host {where} could not be read in 30 s") from None
    except runtime_routing.RuntimeRoutingError as exc:
        raise VizError("III_VIZ_HOST_PROFILE_UNAVAILABLE", str(exc)) from None


def _ground_setup(action: str, profile_name: str, env: Mapping[str, str]):
    workspace = _workspace(env)
    if workspace is None:
        raise VizError("III_VIZ_NO_WORKSPACE", "no III checkout found (run inside it or install the GC from it)")
    module = _profiles_module(workspace)
    directory = workspace / SUPERVISION_RELATIVE / "config" / "visualization"
    try:
        profile = module.load_profile(profile_name, directory)
    except module.ProfileError as exc:
        raise VizError("III_VIZ_PROFILE_INVALID", str(exc)) from exc
    return workspace, module, profile


def open_(args: argparse.Namespace, *, runner: Runner = _run) -> CommandResult:
    env = _env(args)
    progress = getattr(args, "_iii_progress_stream", None)
    try:
        workspace, module, profile = _ground_setup("open", args.viz_profile, env)
        domain = module.viz_domain_id(env)
        mount = mount_root(workspace)
        container = container_id(mount, runner)
        x_env = _x_environment(mount, env)
        peer, discovery_note = _peer_address(args, env)
        ground_log = None
        if any(topic in getattr(module, "GROUND_LAYER_TOPICS", ()) for _, topic in module.rviz_topics(profile.rviz)):
            ground_log = launch_ground_layers(container, mount, workspace, domain=domain, discovery="SUBNET",
                                              peer=peer, profile=_host_profile(args, env, runner), runner=runner)
        log = launch_rviz(
            container, container_path(mount, profile.rviz), profile.name, x_env,
            domain=domain, discovery="SUBNET", peer=peer, sim_time=False, runner=runner,
        )
    except VizError as exc:
        return _failure("open", exc)
    lines = [
        f"RViz: profile {profile.name}, visualization domain {domain}, {discovery_note}",
        f"  configuration {profile.rviz}",
        f"  log in the devcontainer: {log}",
    ]
    if ground_log:
        lines.append(f"  ground layers (true structure, stored overviews): log {ground_log}")
    payload: dict[str, Any] = {"profile": profile.name, "domain": domain, "peer": peer,
                               "container": container, "log": log}
    if getattr(args, "no_check", False):
        lines.append("Nothing shows until the Pi forwards it: iii viz start " + profile.name)
        payload["data_check"] = {"status": "skipped"}
        return _result(
            "open", Outcome.SUCCESS, "III_VIZ_OPENED", f"RViz opened for profile {profile.name}.",
            display="\n".join(lines),
            next_actions=(NextAction(("iii", "viz", "start", profile.name), "Forward the profile on the Pi."),),
            payload=payload,
        )
    timeout = float(getattr(args, "check_timeout", None) or DEFAULT_CHECK_TIMEOUT_SEC)
    if progress is not None:
        progress.write(f"RViz started; checking that the profile's data arrives (up to {timeout:g} s)...\n")
        progress.flush()
    report, failure = run_probe(container, probe_topics(profile), domain=domain, peer=peer,
                                timeout=timeout, runner=runner)
    network = None
    ufw = None
    if report is not None and not report.get("received") and peer is not None:
        _source, network = local_network(peer, runner)
        ufw = ufw_enabled(runner)
    check = assess_data_check(report, profile_name=profile.name, domain=domain, peer=peer, network=network,
                              ufw=ufw, timeout=timeout, failure=failure)
    lines.append(check["line"])
    payload["data_check"] = {key: value for key, value in check.items()
                             if key not in {"outcome", "code", "line", "findings", "next_actions"}}
    if check["status"] == "data":
        summary = f"RViz opened for profile {profile.name}; data arrives."
    elif check["status"] == "check_failed":
        summary = f"RViz opened for profile {profile.name}; whether data arrives was not checked."
    else:
        summary = f"RViz opened for profile {profile.name}, but no data arrives."
    return _result(
        "open", check["outcome"], check["code"], summary, display="\n".join(lines),
        findings=check["findings"], next_actions=check["next_actions"], payload=payload,
        terminal="RViz shows the forwarded topics.",
    )


# ------------------------------------------------------------------ play


def _flight_dirs(root: Path) -> list[Path]:
    return sorted(
        path.parent for path in root.glob("*/*/*/flight.yaml") if path.parent.parent.name != "unknown"
    )


def _read_yaml(path: Path) -> dict:
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    return value if isinstance(value, dict) else {}


def resolve_flight(name: str, workspace: Path) -> Path:
    """A flight folder (or a bag folder) from a path, a flight id or ``latest``."""
    candidate = Path(name).expanduser()
    if not candidate.is_absolute():
        for base in (Path.cwd(), workspace):
            if (base / candidate).is_dir():
                return (base / candidate).resolve()
    elif candidate.is_dir():
        return candidate.resolve()
    root = workspace / "flight-data"
    flights = _flight_dirs(root)
    if name == "latest":
        flown = [path for path in flights if _read_yaml(path / "flight.yaml").get("flown")]
        if not flown:
            raise VizError("III_VIZ_FLIGHT_NOT_FOUND", f"no flown flight under {root}; pull one first")
        return max(flown, key=lambda path: path.name)
    matches = [path for path in flights if path.name == name]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise VizError("III_VIZ_FLIGHT_AMBIGUOUS",
                       f"{name} is in several profiles: {', '.join(str(m) for m in matches)}; give the path")
    raise VizError(
        "III_VIZ_FLIGHT_NOT_FOUND", f"no flight {name!r} under {root}",
        next_actions=(NextAction(("iii", "flight-data", "pull", name), "Pull the flight to this computer."),),
    )


def bag_folders(flight: Path) -> tuple[list[Path], list[str]]:
    """The flight's bag folders in recording order, and notes on unusable ones."""
    if (flight / "metadata.yaml").is_file() or any(flight.glob("*.mcap")):
        candidates = [flight]
    else:
        listed = (_read_yaml(flight / "flight.yaml").get("rosbag") or {}).get("directories")
        if isinstance(listed, list) and listed:
            candidates = [flight / str(name) for name in listed]
        else:
            candidates = [path for path in flight.glob("rosbag*") if path.is_dir()]
            candidates.sort(key=lambda path: (len(path.name), path.name))  # rosbag, rosbag_2, ..., rosbag_10
    usable, notes = [], []
    for folder in candidates:
        if not folder.is_dir():
            notes.append(f"{folder.name}: missing")
        elif not (folder / "metadata.yaml").is_file():
            notes.append(f"{folder.name}: no metadata.yaml (ros2 bag reindex {folder})")
        else:
            usable.append(folder)
    return usable, notes


def bag_topics(folder: Path) -> list[str]:
    info = _read_yaml(folder / "metadata.yaml").get("rosbag2_bagfile_information") or {}
    names = []
    for entry in info.get("topics_with_message_count") or []:
        metadata = (entry or {}).get("topic_metadata") or {}
        if metadata.get("name") and entry.get("message_count", 0):
            names.append(str(metadata["name"]))
    return names


def mount_root(workspace: Path) -> Path:
    """The checkout the devcontainer mounts: the main one when ``workspace`` is a git worktree inside it."""
    git = workspace / ".git"
    if git.is_file():
        text = git.read_text(encoding="utf-8").strip()
        if text.startswith("gitdir:"):
            gitdir = Path(text.split(":", 1)[1].strip())
            gitdir = gitdir if gitdir.is_absolute() else (workspace / gitdir).resolve()
            if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                main = gitdir.parent.parent.parent
                if workspace.resolve().is_relative_to(main.resolve()):
                    return main
    return workspace


def _replay_view(module, workspace: Path, profile_name: str | None):
    """(topics, RViz configuration) of the replay: one profile's, or every profile's with the replay view."""
    directory = workspace / SUPERVISION_RELATIVE / "config" / "visualization"
    if profile_name:
        try:
            profile = module.load_profile(profile_name, directory)
        except module.ProfileError as exc:
            raise VizError("III_VIZ_PROFILE_INVALID", str(exc)) from exc
        return list(profile.topic_names), profile.rviz, profile.name
    topics: list[str] = []
    for name in module.available_profiles(directory):
        topics += [t for t in module.load_profile(name, directory).topic_names if t not in topics]
    rviz = directory / "rviz" / "replay.rviz"
    return topics, rviz, "replay"


def _profile_from_path(flight: Path) -> str:
    """``real`` for flight-data/real/<date>/<flight>; "" when the path says nothing."""
    parts = flight.resolve().parts
    return parts[parts.index("flight-data") + 1] if "flight-data" in parts[:-1] else ""


def _overview_dir(args, flight: Path, workspace: Path) -> Path | None:
    if getattr(args, "overviews", None):
        path = Path(args.overviews).expanduser().resolve()
        if not path.is_dir():
            raise VizError("III_VIZ_OVERVIEWS_NOT_FOUND", f"{path} is not a directory")
        return path
    profile = _read_yaml(flight / "flight.yaml").get("profile") or _profile_from_path(flight) or "real"
    for candidate in (flight / "overviews", flight.parent.parent / "overviews",
                      workspace / "flight-data" / str(profile) / "overviews"):
        if (candidate / "powerline_overview.yaml").is_file() or (candidate / "pylon_overview.yaml").is_file():
            return candidate
    return None


def play(args: argparse.Namespace, *, runner: Runner = _run, popen=subprocess.Popen,
         interactive: bool | None = None, tui_runner=None) -> CommandResult:
    """Replay a pulled flight: one bag folder per session, TUI-controlled on a terminal."""
    from . import viz_replay

    env = _env(args)
    progress = getattr(args, "_iii_progress_stream", None)
    if interactive is None:
        # The CLI captures stdout; the UI draws on the progress stream (the terminal's stderr).
        stdin = sys.__stdin__
        interactive = bool(not getattr(args, "no_tui", False) and progress is not None and stdin is not None
                           and stdin.isatty() and hasattr(progress, "isatty") and progress.isatty())
    try:
        workspace = _workspace(env)
        if workspace is None:
            raise VizError("III_VIZ_NO_WORKSPACE", "no III checkout found (run inside it or install the GC from it)")
        module = _profiles_module(workspace)
        view_topics, rviz_file, view_name = _replay_view(module, workspace, getattr(args, "viz_profile", None))
        domain = module.playback_domain_id(env)
        mount = mount_root(workspace)
        flight = resolve_flight(args.flight, workspace)
        folders, notes = bag_folders(flight)
        if getattr(args, "bag", None):
            folders = [folder for folder in folders if folder.name == args.bag]
            if not folders:
                raise VizError("III_VIZ_BAG_NOT_FOUND", f"{flight} has no usable bag folder {args.bag!r}")
        wanted = list(view_topics) + list(viz_replay.GROUND_LAYER_TOPICS)
        bags = []
        for folder in folders:
            present = set(bag_topics(folder))
            topics = [name for name in wanted if name in present]
            if topics:
                bags.append((folder, topics))
            else:
                notes.append(f"{folder.name}: none of the {view_name} topics")
        if not bags:
            raise VizError("III_VIZ_NOTHING_TO_PLAY",
                           f"no bag of {flight} holds {view_name} topics" + (f" ({'; '.join(notes)})" if notes else ""))
        if interactive:
            if len(bags) > 1:
                notes.append("one bag folder per session: playing " + bags[0][0].name + "; others: "
                             + ", ".join(folder.name for folder, _ in bags[1:]) + " (--bag)")
            bags = bags[:1]
        flight_dir = flight if (flight / "flight.yaml").is_file() else flight.parent
        flight_profile = str(_read_yaml(flight_dir / "flight.yaml").get("profile") or _profile_from_path(flight_dir))
        site = None if getattr(args, "no_truth", False) else Path(getattr(args, "site", None) or
                                                                  workspace / viz_replay.SITE_RELATIVE)
        if site is not None and not site.is_file():
            notes.append(f"no site file {site}: the true structure is not shown")
            site = None
        overview_dir = _overview_dir(args, flight_dir, workspace)
        # Everything the session reads must be inside the mounted checkout.
        inside = {
            "bags": [container_path(mount, folder) for folder, _ in bags],
            "session": container_path(mount, workspace / viz_replay.SESSION_RELATIVE),
            "rviz": container_path(mount, rviz_file),
            "site": container_path(mount, site) if site else "",
            "overviews": container_path(mount, overview_dir) if overview_dir else "",
        }
        container = container_id(mount, runner)
        rviz = not getattr(args, "no_rviz", False)
        x_env = _x_environment(mount, env) if rviz else {}
        if rviz and not interactive:
            # Headless playback: RViz detached, so it stays open when playback ends.
            launch_rviz(container, container_path(mount, rviz_file), view_name, x_env,
                        domain=domain, discovery="LOCALHOST", peer=None, sim_time=True, runner=runner)
    except VizError as exc:
        return _failure("play", exc)

    def say(text: str) -> None:
        if progress is not None:
            progress.write(text + "\n")
            progress.flush()

    bag_start, duration = viz_replay.bag_window(bags[0][0])
    events = viz_replay.timeline_events(flight_dir, bag_start, duration)
    say(f"Replaying {flight} ({view_name} view) into local domain {domain}")
    for note in notes:
        say(f"  note: {note}")
    if site is not None:
        say(f"  true structure: {site}" + (f" (profile {flight_profile})" if flight_profile else ""))
    say(f"  stored overviews: {overview_dir or 'none found (--overviews DIR)'}")
    if events:
        say("  events: " + "  ".join(f"[{i}] {e.label}" for i, e in enumerate(events[:9], start=1)))
    output: list[str] = []
    returncode = 0
    interrupted = False
    start = float(getattr(args, "start", None) or 0.0)
    for (folder, topics), bag_path in zip(bags, inside["bags"]):
        command = viz_replay.session_command(
            container=container, workspace_in_container=CONTAINER_WORKSPACE, session_script=inside["session"],
            domain=domain, bag=bag_path, topics=topics, start=start,
            end=getattr(args, "end", None), rate=float(getattr(args, "rate", 1.0) or 1.0),
            loop=bool(getattr(args, "loop", False)), delay=float(getattr(args, "delay", 3.0) or 0.0),
            interactive=interactive, rviz=inside["rviz"] if rviz and interactive else "",
            site=inside["site"], profile=flight_profile, overview_dir=inside["overviews"],
            datum=str(getattr(args, "datum_offset", None) or "auto"), x_env=x_env if interactive else {},
        )
        process = popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                        bufsize=1)
        if interactive:
            say(viz_replay.KEY_HELP)
            if tui_runner is None:
                returncode = viz_replay.run_tui(process, viz_replay.PlaybackTui(events), out=progress,
                                                stdin=sys.__stdin__)
            else:
                returncode = tui_runner(process, viz_replay.PlaybackTui(events))
            break
        try:
            assert process.stdout is not None
            for line in process.stdout:
                output.append(line)
                if not line.startswith("STATUS "):
                    say(line.rstrip())
            returncode = process.wait()
        except KeyboardInterrupt:
            interrupted = True
            if process.stdin is not None:
                process.stdin.close()
            try:
                returncode = process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                returncode = process.wait()
            break
        finally:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
        if returncode:
            break
    payload = {"flight": str(flight), "profile": view_name, "domain": domain,
               "bags": [str(folder) for folder, _ in bags], "skipped": notes,
               "site": str(site) if site else None, "overviews": str(overview_dir) if overview_dir else None,
               "events": [e.__dict__ for e in events]}
    display = "".join(line for line in output[-40:] if not line.startswith("STATUS ")) if progress is None else ""
    if interrupted or returncode == 130:
        return _result("play", Outcome.INTERRUPTED, "III_VIZ_PLAY_INTERRUPTED", "Playback stopped.",
                       display=display, payload=payload, terminal="Stopped by the operator.")
    if returncode:
        return _result("play", Outcome.FAILED, "III_VIZ_PLAY_FAILED",
                       f"Playback failed with status {returncode}.", display=display, payload=payload,
                       findings=(Finding("III_VIZ_PLAY_FAILED", "see the session's output and /tmp/iii-viz/replay/logs "
                                         "in the devcontainer"),),
                       terminal="Check the bag with ros2 bag info.")
    findings = tuple(Finding("III_VIZ_BAG_SKIPPED", note, severity="warning") for note in notes
                     if note.endswith("missing") or "metadata.yaml" in note)
    summary = (f"Replayed {len(bags)} bag folder(s) of {flight.name}"
               + ("; quit." if interactive else ("; RViz stays open." if rviz else ".")))
    return _result("play", Outcome.WARNING if findings else Outcome.SUCCESS, "III_VIZ_PLAYED", summary,
                   display=display, findings=findings, payload=payload, terminal="Playback finished.")


# ---------------------------------------------------------------- parser


def initialize(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="viz_action", required=True)

    start_parser = subparsers.add_parser(
        "start", help="forward a visualization profile's topics to the visualization domain (runtime host)"
    )
    start_parser.add_argument("viz_profile", metavar="profile", help="flight, perception or powerline")
    start_parser.set_defaults(func=start, _iii_mutating=False)

    stop_parser = subparsers.add_parser("stop", help="stop forwarding (do this before flight)")
    stop_parser.set_defaults(func=stop, _iii_mutating=False)

    status_parser = subparsers.add_parser("status", help="whether and what the runtime host forwards")
    status_parser.set_defaults(func=status, _iii_mutating=False)

    open_parser = subparsers.add_parser(
        "open", help="open RViz for a profile in the visualization domain (ground computer devcontainer)"
    )
    open_parser.add_argument("viz_profile", metavar="profile", help="flight, perception or powerline")
    open_parser.add_argument(
        "--peer", default=None,
        help="the runtime host's IPv4 address for unicast discovery (default: the runtime host's address)",
    )
    open_parser.add_argument(
        "--check-timeout", type=float, default=DEFAULT_CHECK_TIMEOUT_SEC,
        help=f"seconds to wait for the profile's data to arrive (default {DEFAULT_CHECK_TIMEOUT_SEC:g})",
    )
    open_parser.add_argument(
        "--no-check", action="store_true", help="do not check that data arrives after RViz starts",
    )
    open_parser.set_defaults(func=open_, _iii_mutating=False)

    play_parser = subparsers.add_parser(
        "play",
        help="replay a pulled flight locally (no network): RViz with the perception layers, the true structure "
             "and the stored overviews; a terminal UI controls playback",
    )
    play_parser.add_argument("flight", help="flight id, `latest`, or a flight or bag folder in the checkout")
    play_parser.add_argument(
        "--profile", dest="viz_profile", default=None,
        help="only this visualization profile's topics and RViz view (flight, perception or powerline); "
             "default: every profile's topics with the replay view",
    )
    play_parser.add_argument("--rate", type=float, default=1.0, help="playback rate (default 1.0)")
    play_parser.add_argument("--loop", action="store_true", help="replay in a loop")
    play_parser.add_argument("--start", type=float, default=0.0, help="start, seconds into the bag (default 0)")
    play_parser.add_argument("--end", type=float, default=None, help="end, seconds into the bag (default: its end)")
    play_parser.add_argument(
        "--delay", type=float, default=3.0,
        help="seconds to wait before playback starts so that RViz discovers the player (default 3)",
    )
    play_parser.add_argument("--bag", default=None, help="only this bag folder of the flight (e.g. rosbag_2)")
    play_parser.add_argument("--no-rviz", action="store_true", help="replay only; do not open RViz")
    play_parser.add_argument("--no-tui", action="store_true",
                             help="no terminal UI: play once to the end (also when not on a terminal)")
    play_parser.add_argument("--site", default=None,
                             help="site file of the true structure (default deployment/sites/hca/powerline_truth.yaml)")
    play_parser.add_argument("--no-truth", action="store_true", help="do not show the true structure")
    play_parser.add_argument("--overviews", default=None,
                             help="directory with stored powerline_overview.yaml / pylon_overview.yaml "
                                  "(default: <flight>/overviews or flight-data/<profile>/overviews)")
    play_parser.add_argument("--datum-offset", default="auto",
                             help="metres added to the site's altitudes, or `auto` (from the aircraft on the "
                                  "ground before takeoff; default)")
    play_parser.set_defaults(func=play, _iii_mutating=False)
