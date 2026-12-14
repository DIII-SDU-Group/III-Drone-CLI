"""``iii payload gripper``: close, open through the node's gate, and the bench override.

A perched aircraft hangs disarmed under a power line held only by the magnetic
charger gripper. The charger/gripper node refuses OPEN unless the board
already reports OPEN or PX4 reports the aircraft armed and airborne with
upward thrust; CLOSE (which only arms the magnetic gripper: it latches when a
conducting cable enters) is always accepted.

- ``iii payload gripper close`` calls the node's ``GripperCommand`` CLOSE.
- ``iii payload gripper open`` calls ``GripperCommand`` OPEN through the
  node's gate and prints its refusal reason.
- ``iii payload gripper open --bench`` is the bench override: one OPEN of the
  gripper of an aircraft disarmed on a stand on the ground (props off, a test
  conductor latched, a person holding it), through the node's
  ``/payload/charger_gripper/bench_open`` service. It exists only here, for an
  operator at a terminal: it is refused for ``--json``, ``--non-interactive``,
  ``--confirm``, a standard input that is not a terminal, and an agent tool
  (``III_AGENT_TOOL``, which the MCP sets). The Runtime API has no endpoint for
  it and the GUI and the MCP never call it. Before asking, it checks on the
  runtime host and refuses with the reason when any check fails or cannot be
  read:

  - PX4 reports the aircraft disarmed and landed, fresh and agreed by its
    sources (the local Runtime API's ``GET /cli/vehicle/status``);
  - Core's combined drone awareness (fresh) reports the aircraft on the
    ground (not on the cable);
  - no mission is active and no cable mission mode (``reach_cable``,
    ``cable_charging``, ``leave_cable``) is active or runs its tree
    (``/mission/status``, fresh);
  - the open flight (the system daemon's flight data, ``GET
    /cli/flight-data/status``) has no cut hold, mission or custom operation
    active and PX4 not armed or in air;
  - the flight-data timelines show no cable landing since the last ground
    disarm (``cable_landing_verdict``).

  It then prints a BENCH OVERRIDE warning naming the risk, asks for the
  service's exact confirmation phrase (``GripperBenchOpen.CONFIRMATION``),
  repeats every check and calls the service once. One invocation is one
  OPEN; there is no persistent bench mode. The node applies its own checks
  again and logs the request with ``requested_by`` (the operator's
  ``user@host``); the CLI logs a warning to ``/rosout`` too.

Everything here runs on the runtime host (the Pi), where ROS and the Runtime
API are local: from a ground computer, ``iii payload ...`` is routed there over
SSH like ``iii system ...`` (the bench override with a terminal, ``ssh -tt``).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import re
import socket
import sys
import time
from typing import Any, Callable, Mapping, Sequence, TextIO

from .result import CommandResult, Finding, NextAction, Outcome

GRIPPER_COMMAND_SERVICE = "/payload/charger_gripper/gripper_command"
BENCH_OPEN_SERVICE = "/payload/charger_gripper/bench_open"
MISSION_STATUS_TOPIC = "/mission/status"
CABLE_MISSION_MODES = frozenset({"reach_cable", "cable_charging", "leave_cable"})
AGENT_TOOL_ENV = "III_AGENT_TOOL"
MISSION_STATUS_MAX_AGE_S = 5.0
MISSION_STATUS_WAIT_S = 3.0
SERVICE_TIMEOUT_S = 5.0
API_TIMEOUT_S = 5.0
# Flights before the open one that the cable-landing check reads at most.
HISTORY_FLIGHTS = 50
FRESH_START_REASONS = frozenset({"iii_boot", "daemon_start"})
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

BANNER_RULE = "!" * 78
BENCH_WARNING = (
    BANNER_RULE,
    "!!  BENCH OVERRIDE: open the gripper of a DISARMED aircraft ON THE GROUND",
    BANNER_RULE,
    "This sends one OPEN to the charger/gripper past its in-flight safety gate.",
    "IF THE AIRCRAFT IS HANGING ON A CABLE, IT WILL FALL.",
    "Go on only if ALL of these are true:",
    "  - the aircraft is disarmed and stands on a stand on the ground,",
    "  - the propellers are off,",
    "  - the gripper is latched on a test conductor (a bench wire, not a power line),",
    "  - a person (the test conductor) holds the aircraft.",
    BANNER_RULE,
)


# ---------------------------------------------------------------- service answers


@dataclass(frozen=True)
class ServiceAnswer:
    code: int
    name: str
    message: str


GRIPPER_COMMAND_NAMES = {0: "SUCCESS", 1: "INVALID_COMMAND", 2: "ERROR", 3: "TIMEOUT", 4: "REFUSED"}
BENCH_OPEN_NAMES = {0: "SUCCESS", 2: "ERROR", 4: "REFUSED"}


class PayloadUnavailable(RuntimeError):
    """ROS, the interfaces or the node's service is not available here."""


class RosPayloadClient:
    """The CLI's own short-lived ROS node on the runtime host."""

    def __init__(self) -> None:
        try:
            import rclpy
            from rclpy.node import Node
        except ImportError as exc:  # a ground computer without ROS
            raise PayloadUnavailable(
                f"ROS 2 is not available here ({exc}); run on the runtime host, or from a ground "
                "computer through the installed iii (its stored host, 'iii host set', or --host)"
            ) from exc
        self._rclpy = rclpy
        self._owns_context = not rclpy.ok()
        if self._owns_context:
            rclpy.init(args=None)
        self.node = Node(f"iii_cli_payload_{os.getpid()}")

    def _interfaces(self) -> Any:
        # The charger/gripper driver's interfaces (src/magnetic-charger-gripper-ros2).
        try:
            from magnetic_charger_gripper_interfaces import srv
        except ImportError as exc:
            raise PayloadUnavailable(f"magnetic_charger_gripper_interfaces is not available here: {exc}") from exc
        return srv

    def _call(self, service_type: Any, name: str, request: Any, timeout: float) -> Any:
        client = self.node.create_client(service_type, name)
        try:
            if not client.wait_for_service(timeout_sec=min(timeout, 5.0)):
                raise PayloadUnavailable(f"the service {name} is not available (is III running?)")
            future = client.call_async(request)
            self._rclpy.spin_until_future_complete(self.node, future, timeout_sec=timeout)
            if not future.done():
                raise PayloadUnavailable(f"{name} did not answer within {timeout:g} s")
            result = future.result()
            if result is None:
                raise PayloadUnavailable(f"{name} failed: {future.exception()}")
            return result
        finally:
            self.node.destroy_client(client)

    def gripper_command(self, command: str, timeout: float = SERVICE_TIMEOUT_S) -> ServiceAnswer:
        srv = self._interfaces()
        request = srv.GripperCommand.Request()
        request.gripper_command = (
            srv.GripperCommand.Request.GRIPPER_COMMAND_OPEN
            if command == "open"
            else srv.GripperCommand.Request.GRIPPER_COMMAND_CLOSE
        )
        response = self._call(srv.GripperCommand, GRIPPER_COMMAND_SERVICE, request, timeout)
        code = int(response.gripper_command_response)
        return ServiceAnswer(code, GRIPPER_COMMAND_NAMES.get(code, f"RESPONSE_{code}"),
                             str(getattr(response, "message", "") or ""))

    def bench_confirmation(self) -> str:
        srv = self._interfaces()
        service = getattr(srv, "GripperBenchOpen", None)
        phrase = getattr(getattr(service, "Request", None), "CONFIRMATION", None)
        if not isinstance(phrase, str) or not phrase:
            raise PayloadUnavailable(
                "this workspace's magnetic_charger_gripper_interfaces has no GripperBenchOpen service; build and "
                "deploy the interfaces that define it"
            )
        return phrase

    def bench_open(self, confirmation: str, requested_by: str, timeout: float = SERVICE_TIMEOUT_S) -> ServiceAnswer:
        srv = self._interfaces()
        request = srv.GripperBenchOpen.Request()
        request.confirmation = confirmation
        request.requested_by = requested_by
        response = self._call(srv.GripperBenchOpen, BENCH_OPEN_SERVICE, request, timeout)
        code = int(response.response)
        return ServiceAnswer(code, BENCH_OPEN_NAMES.get(code, f"RESPONSE_{code}"),
                             str(getattr(response, "message", "") or ""))

    def mission_status(self, timeout: float = MISSION_STATUS_WAIT_S) -> dict[str, Any] | None:
        """The newest ``/mission/status`` (2 Hz, transient local), or None."""
        from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy

        try:
            from iii_drone_interfaces.msg import MissionModeStatus
        except ImportError as exc:
            raise PayloadUnavailable(f"iii_drone_interfaces is not available here: {exc}") from exc
        qos = QoSProfile(
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
            history=HistoryPolicy.KEEP_LAST,
            depth=1,
        )
        messages: list[Any] = []
        subscription = self.node.create_subscription(MissionModeStatus, MISSION_STATUS_TOPIC, messages.append, qos)
        clock = self.node.get_clock()
        deadline = clock.now().nanoseconds + int(timeout * 1e9)
        try:
            while not messages and clock.now().nanoseconds < deadline and self._rclpy.ok():
                self._rclpy.spin_once(self.node, timeout_sec=0.1)
        finally:
            self.node.destroy_subscription(subscription)
        if not messages:
            return None
        message = messages[-1]
        stamp = getattr(message, "stamp", None)
        stamp_ns = int(getattr(stamp, "sec", 0)) * 1_000_000_000 + int(getattr(stamp, "nanosec", 0))
        # Only a wall-clock stamp is comparable with this node's clock; a SIM
        # executor stamps in simulation time (seconds since the sim started).
        wall_clock = stamp_ns > 1_000_000_000 * 1_000_000_000
        age = (clock.now().nanoseconds - stamp_ns) / 1e9 if wall_clock else None
        return {
            "mission_active": bool(getattr(message, "mission_active", False)),
            "mission_state_label": str(getattr(message, "mission_state_label", "") or ""),
            "modes": [
                {
                    "mode_key": str(getattr(mode, "mode_key", "") or ""),
                    "active": bool(getattr(mode, "active", False)),
                    "tree_running": bool(getattr(mode, "tree_running", False)),
                }
                for mode in getattr(message, "modes", [])
            ],
            "stamp_age_s": age,
        }

    def log_warning(self, text: str) -> None:
        self.node.get_logger().warning(text)

    def close(self) -> None:
        try:
            self.node.destroy_node()
        finally:
            if self._owns_context and self._rclpy.ok():
                self._rclpy.shutdown()


# --------------------------------------------------------------------- checks


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def vehicle_check(vehicle: Any) -> Check:
    """PX4: disarmed and landed, known, fresh and agreed (the lifecycle gate's rule)."""
    from .host_clock import vehicle_refusal

    refusal = vehicle_refusal(vehicle)
    if refusal is None:
        return Check("px4", True, "PX4 reports the aircraft disarmed and landed (fresh)")
    return Check("px4", False, f"PX4: {refusal}")


def awareness_check(vehicle: Any) -> Check:
    """Core's combined drone awareness: fresh and on the ground."""
    latest = vehicle.get("latest") if isinstance(vehicle, Mapping) else None
    awareness = latest.get("combined_drone_awareness") if isinstance(latest, Mapping) else None
    if not isinstance(awareness, Mapping):
        return Check("core", False, "Core's combined drone awareness is not reported by the Runtime API")
    location = str(awareness.get("drone_location") or "unknown")
    freshness = str(awareness.get("freshness") or "unknown")
    if freshness != "fresh":
        detail = awareness.get("degraded_reason")
        return Check("core", False, f"Core's combined drone awareness is {freshness}" + (f": {detail}" if detail else ""))
    if awareness.get("on_cable") is True or location == "on_cable":
        return Check("core", False, "Core reports the aircraft ON THE CABLE")
    if location != "on_ground":
        return Check("core", False, f"Core reports the aircraft's location as {location.replace('_', ' ')}, not on the ground")
    return Check("core", True, "Core reports the aircraft on the ground")


def mission_check(mission: Mapping[str, Any] | None) -> Check:
    """No mission and no cable mission mode active, from a fresh /mission/status."""
    if mission is None:
        return Check("mission", False, f"no {MISSION_STATUS_TOPIC} was received (is the mission executor running?)")
    age = mission.get("stamp_age_s")
    if isinstance(age, (int, float)) and age > MISSION_STATUS_MAX_AGE_S:
        return Check("mission", False, f"{MISSION_STATUS_TOPIC} is {age:.0f} s old")
    running = [
        str(mode.get("mode_key"))
        for mode in mission.get("modes") or ()
        if isinstance(mode, Mapping) and (mode.get("active") is True or mode.get("tree_running") is True)
    ]
    cable = [key for key in running if key in CABLE_MISSION_MODES]
    if cable:
        return Check("mission", False, f"the cable mission mode {', '.join(cable)} is active")
    if mission.get("mission_active") is True:
        label = mission.get("mission_state_label") or "active"
        return Check("mission", False, f"a mission is active ({label})")
    return Check("mission", True, "no mission and no cable mission mode is active")


def flight_state_check(status: Any) -> Check:
    """The system daemon's open flight: no hold, mission, custom operation or flight."""
    if not isinstance(status, Mapping):
        return Check("flight", False, "the system daemon's flight data state is unreadable")
    if status.get("available") is False:
        return Check("flight", False, f"the system daemon's flight data state is unavailable: {status.get('error') or 'no answer'}")
    flight = status.get("flight")
    if not isinstance(flight, Mapping) or not flight.get("dir"):
        return Check("flight", False, "the system daemon has no open flight (is III booted?), so its timeline cannot be read")
    problems = []
    if flight.get("cut_hold"):
        problems.append(f"the open flight is held open ({flight['cut_hold']})")
    if flight.get("mission_active") is True:
        problems.append("the flight data reports a mission active")
    if flight.get("custom_operation_active") is True:
        problems.append("the flight data reports a custom operation active")
    if flight.get("armed") is True:
        problems.append("the flight data reports PX4 armed")
    if flight.get("in_air") is True:
        problems.append("the flight data reports PX4 in air")
    if problems:
        return Check("flight", False, "; ".join(problems))
    return Check("flight", True, f"open flight {flight.get('id')}: no hold, mission or custom operation")


# --------------------------------------------------------- cable landing history


@dataclass(frozen=True)
class FlightHistory:
    id: str
    start_reason: str | None
    previous: str | None
    events: tuple[Mapping[str, Any], ...] = ()
    error: str | None = None


def _read_yaml(path: Path) -> dict[str, Any]:
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a mapping")
    return data


def _start_key(meta: Mapping[str, Any], name: str) -> datetime:
    """The flight's recorded start (UTC), else the start in its folder name."""
    value = meta.get("started_at")
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    for text, parse in (
        (str(value or ""), lambda t: datetime.fromisoformat(t.replace("Z", "+00:00"))),
        (name.split("_")[0] + "_" + name.split("_")[1] if name.count("_") >= 1 else name,
         lambda t: datetime.strptime(t, "%Y-%m-%d_%H-%M-%SZ")),
    ):
        try:
            parsed = parse(text)
        except (ValueError, IndexError):
            continue
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


def flight_history(open_dir: Path, *, limit: int = HISTORY_FLIGHTS) -> tuple[list[FlightHistory], str | None]:
    """The open flight and up to ``limit - 1`` flights before it, oldest first.

    Flights are ordered by their recorded start (a renamed flight keeps its
    place). Returns the flights and an error when the open flight is not
    among them.
    """
    open_dir = Path(open_dir)
    root = open_dir.parent.parent
    if not open_dir.is_dir():
        return [], f"the open flight's folder {open_dir} is not on this host (run this on the runtime host)"
    folders: list[tuple[datetime, str, Path, dict[str, Any] | None, str | None]] = []
    for day in sorted(root.iterdir()):
        if not day.is_dir() or not _DATE.match(day.name):
            continue
        for folder in sorted(day.iterdir()):
            record = folder / "flight.yaml"
            if not record.is_file():
                continue
            try:
                meta: dict[str, Any] | None = _read_yaml(record)
                error = None
            except Exception as exc:  # noqa: BLE001 - an unreadable record is reported
                meta, error = None, f"{record}: {exc}"
            folders.append((_start_key(meta or {}, folder.name), folder.name, folder, meta, error))
    folders.sort(key=lambda item: (item[0], item[1]))
    resolved = open_dir.resolve()
    index = next((i for i, item in enumerate(folders) if item[2].resolve() == resolved), None)
    if index is None:
        return [], f"the open flight {open_dir.name} is not among the flights under {root}"
    window = folders[max(0, index - limit + 1): index + 1]
    flights: list[FlightHistory] = []
    for _started_at, name, folder, meta, error in window:
        events: list[Mapping[str, Any]] = []
        if error is None:
            try:
                with (folder / "timeline.jsonl").open(encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            value = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(value, dict):
                            events.append(value)
            except OSError as exc:
                error = f"{folder / 'timeline.jsonl'}: {exc}"
        meta = meta or {}
        flights.append(FlightHistory(
            id=str(meta.get("id") or name),
            start_reason=str(meta["start_reason"]) if meta.get("start_reason") else None,
            previous=str(meta["previous"]) if meta.get("previous") else None,
            events=tuple(events),
            error=error,
        ))
    return flights, None


@dataclass
class _Tracker:
    armed: bool | None = None
    in_air: bool | None = None
    latched: bool | None = None
    # True: the gripper latched while armed or in air since the last ground
    # disarm; False: a ground disarm since; None: unknown.
    cable_landing: bool | None = None
    landing: str = ""
    ground_disarm: str = ""
    notes: list[str] = field(default_factory=list)


def cable_landing_verdict(flights: Sequence[FlightHistory]) -> Check:
    """No cable landing since the last ground disarm, from the flight timelines.

    The system daemon writes ``armed``/``disarmed``, ``takeoff``/``landed`` and
    ``gripper_closed``/``gripper_opened`` (the board's status; the magnetic
    gripper reports CLOSED only when latched on a conductor). Read in order
    across the flights:

    - a cable landing is a ``gripper_closed`` while armed or in air;
    - a ground disarm is a ``disarmed`` while the gripper is known not
      latched; it clears any earlier cable landing. A disarm with the
      gripper latched (perched) or unknown clears nothing;
    - a flight opened by a cut continues the previous one's state. One
      opened by III boot or a daemon start starts the daemon's knowledge
      afresh: it reports a latched gripper there as ``gripper_closed``
      (``initial``), so until then the gripper counts as not latched; the
      armed and in-air state and an earlier cable landing carry over;
    - the history starts unknown unless the oldest flight read has no
      previous flight at all; an unreadable timeline makes it unknown again.

    Allowed only when the result is "no cable landing" (a ground disarm since
    the last one, or no flight before at all).
    """
    if not flights:
        return Check("history", False, "no flight-data timeline could be read")
    tracker = _Tracker(cable_landing=False if flights[0].previous is None else None)
    for flight in flights:
        if flight.error is not None:
            tracker = _Tracker()
            tracker.notes.append(f"flight {flight.id} is unreadable ({flight.error})")
            continue
        if flight.start_reason in FRESH_START_REASONS:
            tracker.latched = False
        for event in flight.events:
            name = event.get("event")
            when = f"{event.get('t') or '?'} (flight {flight.id})"
            if name == "gripper_closed":
                tracker.latched = True
                if tracker.armed is True or tracker.in_air is True:
                    tracker.cable_landing = True
                    tracker.landing = when
            elif name == "gripper_opened":
                tracker.latched = False
            elif name == "armed":
                tracker.armed = True
            elif name == "takeoff":
                tracker.in_air = True
            elif name == "landed":
                tracker.in_air = False
            elif name == "disarmed":
                tracker.armed = False
                tracker.in_air = False
                if tracker.latched is False:
                    tracker.cable_landing = False
                    tracker.ground_disarm = when
    first = flights[0].id
    if tracker.cable_landing is True:
        return Check(
            "history", False,
            f"a cable landing: the gripper latched while the aircraft was armed or in the air at "
            f"{tracker.landing}, and no disarm with the gripper open has been recorded since",
        )
    if tracker.cable_landing is None:
        detail = (
            f"no disarm with the gripper open is recorded in the {len(flights)} flight(s) read (back to {first}), "
            "so a cable landing cannot be ruled out"
        )
        if tracker.notes:
            detail += "; " + "; ".join(tracker.notes)
        return Check("history", False, detail)
    since = f"the last ground disarm at {tracker.ground_disarm}" if tracker.ground_disarm else f"the first flight ({first})"
    return Check("history", True, f"no cable landing since {since}")


# ------------------------------------------------------------------- the runner


@dataclass
class Dependencies:
    """What the commands touch, injectable for tests."""

    ros: Callable[[], Any] = RosPayloadClient
    api: Callable[[], Any] | None = None
    stdin: TextIO | None = None
    out: TextIO | None = None
    environment: Mapping[str, str] | None = None
    read_line: Callable[[], str] | None = None
    history: Callable[[Path], tuple[list[FlightHistory], str | None]] = flight_history

    def runtime_api(self) -> Any:
        if self.api is not None:
            return self.api()
        from .runtime_api_client import RuntimeApiClient

        client = RuntimeApiClient.from_env(endpoint="local")
        client.timeout_seconds = API_TIMEOUT_S
        return client

    @property
    def input_stream(self) -> TextIO:
        return self.stdin if self.stdin is not None else sys.stdin

    @property
    def output(self) -> TextIO:
        return self.out if self.out is not None else sys.stdout

    @property
    def env(self) -> Mapping[str, str]:
        return self.environment if self.environment is not None else os.environ

    def line(self) -> str:
        if self.read_line is not None:
            return self.read_line()
        # input() honours the universal --non-interactive policy.
        import builtins

        return builtins.input()


def _deps(args: argparse.Namespace) -> Dependencies:
    deps = getattr(args, "_iii_payload_deps", None)
    return deps if isinstance(deps, Dependencies) else Dependencies()


def _result(
    command: str,
    outcome: Outcome,
    code: str,
    summary: str,
    *,
    findings: Sequence[Finding] = (),
    payload: Mapping[str, Any] | None = None,
    next_actions: Sequence[NextAction] = (),
    terminal: str | None = None,
) -> CommandResult:
    return CommandResult(
        command=command,
        outcome=outcome,
        summary=summary,
        code=code,
        findings=tuple(findings),
        payload_schema="iii.payload-gripper/v1",
        payload=dict(payload or {}),
        next_actions=tuple(next_actions),
        terminal_reason=terminal or (None if next_actions else "The gripper command finished."),
    )


_STATUS_ACTION = NextAction(("iii", "system", "status"), "See what the runtime on the aircraft is doing.")


def _unavailable(command: str, exc: Exception) -> CommandResult:
    return _result(
        command, Outcome.FAILED, "III_PAYLOAD_UNAVAILABLE", f"Nothing was sent: {exc}",
        findings=(Finding("III_PAYLOAD_UNAVAILABLE", str(exc)),), next_actions=(_STATUS_ACTION,),
    )


def _record(deps: Dependencies, action: str, outcome: str, **fields: Any) -> None:
    """The gripper command, named to the system daemon for the flight record
    (docs/flight-data.md "Requests"): the node's service has no caller identity."""
    if deps.ros is not RosPayloadClient:
        return  # a test's ROS stand-in: there is no aircraft to record for
    from . import requester

    requester.record(action, outcome, **fields)


def _gripper_command(args: argparse.Namespace, command: str) -> CommandResult:
    deps = _deps(args)
    identity = f"iii payload gripper {command}"
    try:
        ros = deps.ros()
    except PayloadUnavailable as exc:
        return _unavailable(identity, exc)
    operation_id = f"cli-gripper-{os.getpid()}-{int(time.time())}"
    _record(deps, f"payload.gripper.{command}", "started", operation_id=operation_id)
    try:
        answer = ros.gripper_command(command)
    except PayloadUnavailable as exc:
        _record(deps, f"payload.gripper.{command}", "failed", operation_id=operation_id, error=str(exc))
        return _unavailable(identity, exc)
    finally:
        ros.close()
    _record(deps, f"payload.gripper.{command}", "succeeded" if answer.name == "SUCCESS" else "failed",
            operation_id=operation_id,
            error=None if answer.name == "SUCCESS" else f"{answer.name}: {answer.message or 'no reason given'}")
    payload = {"command": command, "response": answer.code, "response_name": answer.name, "message": answer.message}
    if answer.name == "SUCCESS":
        summary = (
            "The gripper is commanded CLOSE: the magnetic gripper is armed and latches when a conducting "
            "cable enters; the board keeps reporting OPEN until then."
            if command == "close"
            else "The charger/gripper node accepted OPEN."
        )
        return _result(identity, Outcome.SUCCESS, f"III_PAYLOAD_GRIPPER_{command.upper()}", summary, payload=payload,
                       terminal="The node accepted the command; the board reports the gripper's state.")
    reason = answer.message or "no reason given"
    if answer.name == "REFUSED":
        return _result(
            identity, Outcome.REJECTED, "III_PAYLOAD_GRIPPER_REFUSED",
            f"The charger/gripper node refused {command.upper()}: {reason}",
            findings=(Finding("III_PAYLOAD_GRIPPER_REFUSED", reason),), payload=payload,
            # Never a pointer to the bench override: a refused Open may be an
            # aircraft hanging on the cable.
            next_actions=(_STATUS_ACTION,),
        )
    return _result(
        identity, Outcome.FAILED, "III_PAYLOAD_GRIPPER_FAILED",
        f"The charger/gripper node answered {answer.name} to {command.upper()}: {reason}",
        findings=(Finding("III_PAYLOAD_GRIPPER_FAILED", f"{answer.name}: {reason}"),), payload=payload,
        next_actions=(_STATUS_ACTION,),
    )


def close(args: argparse.Namespace) -> CommandResult:
    return _gripper_command(args, "close")


def open_(args: argparse.Namespace) -> CommandResult:
    if getattr(args, "bench", False):
        return bench_open(args)
    return _gripper_command(args, "open")


# ------------------------------------------------------------- the bench override


BENCH = "iii payload gripper open --bench"
NOT_INTERACTIVE = "III_PAYLOAD_BENCH_NOT_INTERACTIVE"


def operator_identity(environment: Mapping[str, str] | None = None) -> str:
    env = os.environ if environment is None else environment
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        user = env.get("USER") or "unknown"
    return f"{user}@{socket.gethostname()}"


def interactive_refusals(
    *,
    stdin: Any,
    environment: Mapping[str, str],
    output: str = "human",
    non_interactive: bool = False,
    confirm: bool = False,
) -> list[str]:
    """Why the bench override cannot run here: it needs an operator at a terminal."""
    reasons = []
    agent = environment.get(AGENT_TOOL_ENV)
    if agent:
        reasons.append(f"it was invoked by an agent tool ({AGENT_TOOL_ENV}={agent})")
    if output == "json":
        reasons.append("--json output has no operator to confirm")
    if non_interactive:
        reasons.append("--non-interactive cannot type the confirmation")
    if confirm:
        reasons.append("--confirm/--yes cannot stand in for the typed confirmation")
    if not bool(getattr(stdin, "isatty", lambda: False)()):
        reasons.append("standard input is not a terminal")
    return reasons


def _not_interactive(reasons: Sequence[str]) -> CommandResult:
    return _result(
        BENCH, Outcome.REJECTED, NOT_INTERACTIVE,
        "The bench override needs an operator at a terminal; nothing was sent.",
        findings=tuple(Finding(NOT_INTERACTIVE, reason, field="argv") for reason in reasons),
        terminal="The bench override is only for an operator typing its confirmation at a terminal.",
    )


def preflight_refusal(
    path: Sequence[str],
    args: argparse.Namespace,
    options: Any,
    stdin: Any,
    environment: Mapping[str, str],
) -> CommandResult | None:
    """Refusals before routing (``iii.__main__``), on the ground computer and the Pi."""
    if tuple(path[:1]) != ("payload",):
        return None
    if getattr(options, "dry_run", False):
        return _result(
            "iii " + " ".join(path), Outcome.USAGE_ERROR, "III_PAYLOAD_NO_DRY_RUN",
            "Gripper commands have no --dry-run; nothing was sent.",
            findings=(Finding("III_PAYLOAD_NO_DRY_RUN", "remove --dry-run", field="argv"),),
            next_actions=(NextAction(("iii", "payload", "gripper", "--help"), "See the gripper commands."),),
        )
    if tuple(path) == ("payload", "gripper", "open") and getattr(args, "bench", False):
        reasons = interactive_refusals(
            stdin=stdin,
            environment=environment,
            output=getattr(options, "output", "human"),
            non_interactive=bool(getattr(options, "non_interactive", False)),
            confirm=bool(getattr(options, "confirm", False)),
        )
        if reasons:
            return _not_interactive(reasons)
        if not getattr(args, "requested_by", None):
            args.requested_by = operator_identity(environment)
    return None


def forwarded_argv(path: Sequence[str], args: argparse.Namespace, argv: Sequence[str]) -> list[str]:
    """The routed argv: the bench override names the operator on the Pi."""
    forwarded = list(argv)
    if (
        tuple(path) == ("payload", "gripper", "open")
        and getattr(args, "bench", False)
        and getattr(args, "requested_by", None)
        and not any(token == "--requested-by" or token.startswith("--requested-by=") for token in forwarded)
    ):
        forwarded.extend(("--requested-by", str(args.requested_by)))
    return forwarded


def _requested_by(args: argparse.Namespace, environment: Mapping[str, str]) -> str:
    operator = str(getattr(args, "requested_by", None) or operator_identity(environment))
    local = operator_identity(environment)
    connection = (environment.get("SSH_CONNECTION") or "").split()
    via = f" via ssh from {connection[0]} as {local}" if connection else (f" as {local}" if local != operator else "")
    return (operator + via)[:200]


def bench_checks(deps: Dependencies, ros: Any) -> list[Check]:
    """Every check before the bench override; none may be skipped."""
    checks: list[Check] = []
    try:
        api = deps.runtime_api()
    except Exception as exc:  # noqa: BLE001
        api, api_error = None, str(exc)
    else:
        api_error = None
    vehicle: Any = None
    if api is not None:
        try:
            vehicle = api.vehicle_status()
        except Exception as exc:  # noqa: BLE001
            api_error = str(exc)
    if vehicle is None:
        reason = f"the Runtime API's vehicle state could not be read: {api_error}"
        checks.append(Check("px4", False, reason))
        checks.append(Check("core", False, reason))
    else:
        checks.append(vehicle_check(vehicle))
        checks.append(awareness_check(vehicle))
    try:
        checks.append(mission_check(ros.mission_status()))
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("mission", False, f"{MISSION_STATUS_TOPIC} could not be read: {exc}"))
    status: Any = None
    status_error = None
    if api is not None:
        try:
            status = api.flight_data_status()
        except Exception as exc:  # noqa: BLE001
            status_error = str(exc)
    if status is None:
        reason = f"the system daemon's flight data could not be read: {status_error or api_error}"
        checks.append(Check("flight", False, reason))
        checks.append(Check("history", False, reason))
        return checks
    checks.append(flight_state_check(status))
    flight = status.get("flight") if isinstance(status, Mapping) else None
    directory = flight.get("dir") if isinstance(flight, Mapping) else None
    if not directory:
        checks.append(Check("history", False, "no open flight, so no timeline to read"))
        return checks
    try:
        flights, error = deps.history(Path(str(directory)))
    except Exception as exc:  # noqa: BLE001
        flights, error = [], str(exc)
    checks.append(Check("history", False, error) if error else cable_landing_verdict(flights))
    return checks


def _print(deps: Dependencies, *lines: str) -> None:
    stream = deps.output
    for line in lines:
        stream.write(line + "\n")
    stream.flush()


def _check_lines(checks: Sequence[Check]) -> list[str]:
    return [f"  [{'ok' if check.ok else 'REFUSED'}] {check.detail}" for check in checks]


def _refused_by_checks(checks: Sequence[Check], payload: Mapping[str, Any], *, after_confirmation: bool) -> CommandResult:
    failed = [check for check in checks if not check.ok]
    when = "after the confirmation " if after_confirmation else ""
    return _result(
        BENCH, Outcome.REJECTED, "III_PAYLOAD_BENCH_REFUSED",
        f"BENCH OVERRIDE refused {when}on the runtime host; nothing was sent.",
        findings=tuple(Finding("III_PAYLOAD_BENCH_REFUSED", f"{check.name}: {check.detail}") for check in failed),
        payload=payload,
        next_actions=(NextAction(("iii", "flight-data", "status"), "See the open flight and the PX4 link."), _STATUS_ACTION),
    )


def bench_open(args: argparse.Namespace) -> CommandResult:
    deps = _deps(args)
    env = deps.env
    reasons = interactive_refusals(stdin=deps.input_stream, environment=env)
    if reasons:
        return _not_interactive(reasons)
    requested_by = _requested_by(args, env)
    try:
        ros = deps.ros()
    except PayloadUnavailable as exc:
        return _unavailable(BENCH, exc)
    try:
        return _bench_open(deps, ros, requested_by)
    finally:
        ros.close()


def _bench_open(deps: Dependencies, ros: Any, requested_by: str) -> CommandResult:
    payload: dict[str, Any] = {"requested_by": requested_by}
    try:
        phrase = ros.bench_confirmation()
    except PayloadUnavailable as exc:
        return _unavailable(BENCH, exc)
    _print(deps, "BENCH OVERRIDE: checking the aircraft on the runtime host ...")
    checks = bench_checks(deps, ros)
    payload["checks"] = [check.__dict__ for check in checks]
    _print(deps, *_check_lines(checks))
    if not all(check.ok for check in checks):
        return _refused_by_checks(checks, payload, after_confirmation=False)

    _print(deps, "", *BENCH_WARNING, f"Requested by: {requested_by}", "",
           "Type this sentence exactly to send ONE OPEN (anything else cancels):", f"  {phrase}")
    deps.output.write("> ")
    deps.output.flush()
    try:
        typed = deps.line()
    except EOFError:
        typed = ""
    if typed.strip() != phrase:
        return _result(
            BENCH, Outcome.CANCELLED, "III_PAYLOAD_BENCH_CANCELLED",
            "The confirmation did not match; nothing was sent.", payload=payload,
            terminal="The operator did not type the confirmation; the gripper was not commanded.",
        )

    # The state may have changed while the operator read and typed.
    checks = bench_checks(deps, ros)
    payload["checks"] = [check.__dict__ for check in checks]
    if not all(check.ok for check in checks):
        _print(deps, *_check_lines(checks))
        return _refused_by_checks(checks, payload, after_confirmation=True)

    banner = f"BENCH OVERRIDE: {requested_by} sends ONE gripper OPEN through {BENCH_OPEN_SERVICE}"
    _print(deps, "", banner)
    try:
        ros.log_warning(banner)
    except Exception:  # noqa: BLE001 - the node logs the request itself
        pass
    operation_id = f"cli-bench-{os.getpid()}-{int(time.time())}"
    _record(deps, "payload.gripper.bench_open", "started", operation_id=operation_id,
            arguments={"requested_by": requested_by})
    try:
        answer = ros.bench_open(phrase, requested_by)
    except PayloadUnavailable as exc:
        _record(deps, "payload.gripper.bench_open", "failed", operation_id=operation_id, error=str(exc))
        return _unavailable(BENCH, exc)
    _record(deps, "payload.gripper.bench_open", "succeeded" if answer.name == "SUCCESS" else "failed",
            operation_id=operation_id,
            error=None if answer.name == "SUCCESS" else f"{answer.name}: {answer.message or 'no reason given'}")
    payload.update({"response": answer.code, "response_name": answer.name, "message": answer.message})
    try:
        ros.log_warning(f"BENCH OVERRIDE result: {answer.name}" + (f": {answer.message}" if answer.message else ""))
    except Exception:  # noqa: BLE001
        pass
    if answer.name == "SUCCESS":
        return _result(
            BENCH, Outcome.SUCCESS, "III_PAYLOAD_BENCH_OPENED",
            "BENCH OVERRIDE: the charger/gripper node sent one OPEN. Nothing stays overridden; the next "
            "Open goes through the in-flight gate again." + (f" Node: {answer.message}" if answer.message else ""),
            payload=payload,
            terminal="One OPEN was sent; there is no persistent bench mode.",
        )
    reason = answer.message or "no reason given"
    if answer.name == "REFUSED":
        return _result(
            BENCH, Outcome.REJECTED, "III_PAYLOAD_BENCH_NODE_REFUSED",
            f"BENCH OVERRIDE refused by the charger/gripper node: {reason}",
            findings=(Finding("III_PAYLOAD_BENCH_NODE_REFUSED", reason),), payload=payload,
            next_actions=(_STATUS_ACTION,),
        )
    return _result(
        BENCH, Outcome.FAILED, "III_PAYLOAD_BENCH_FAILED",
        f"BENCH OVERRIDE: the charger/gripper node answered {answer.name}: {reason}",
        findings=(Finding("III_PAYLOAD_BENCH_FAILED", f"{answer.name}: {reason}"),), payload=payload,
        next_actions=(_STATUS_ACTION,),
    )


# ------------------------------------------------------------------------ parser


def initialize(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="payload_command")
    gripper = commands.add_parser(
        "gripper",
        help="close (arm) or open the charger gripper on the runtime host",
        description=(
            "Command the magnetic charger gripper through the charger/gripper node on the runtime host. "
            "Close arms it (it latches when a conducting cable enters); Open goes through the node's gate, "
            "which refuses it unless the aircraft flies with upward thrust (or the board already reports "
            "OPEN). From a ground computer the command runs on the stored host ('iii host set') or the one --host names, with the profile provisioned on it."
        ),
    )
    actions = gripper.add_subparsers(dest="gripper_command")
    close_parser = actions.add_parser(
        "close", help="arm the magnetic gripper (always accepted)",
        description="Send CLOSE: the magnetic gripper is armed and latches when a conducting cable enters.",
    )
    close_parser.set_defaults(func=close, _iii_mutating=False, _iii_direct_mutation=True)
    open_parser = actions.add_parser(
        "open", help="open through the node's in-flight gate; --bench: the interactive bench override",
        description=(
            "Send OPEN through the charger/gripper node's gate, which refuses it unless the aircraft flies "
            "with upward thrust; the refusal reason is printed. --bench is the bench override for an "
            "aircraft DISARMED ON A STAND ON THE GROUND (props off, a test conductor latched, a person "
            "holding it): after checks on the runtime host (PX4 disarmed and landed, Core on the ground, no "
            "mission or cable mission mode, no cable landing since the last ground disarm) it asks the "
            "operator to type the service's confirmation sentence and sends exactly one OPEN. It needs a "
            "terminal and refuses --json, --non-interactive, --confirm and agent tools. IF THE AIRCRAFT IS "
            "HANGING ON A CABLE, IT WILL FALL."
        ),
    )
    open_parser.add_argument(
        "--bench", action="store_true",
        help="bench override: one OPEN of a disarmed aircraft on a stand on the ground, typed confirmation",
    )
    open_parser.add_argument("--requested-by", dest="requested_by", default=None, help=argparse.SUPPRESS)
    open_parser.set_defaults(func=open_, _iii_mutating=False, _iii_direct_mutation=True)
