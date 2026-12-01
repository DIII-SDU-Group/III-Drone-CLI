"""``iii rosbag``: the flight recorder's state and its recordings.

Recording is automatic: the runtime's flight recorder records every flight,
one recording per segment (manual flight, a mission, a custom operation), so
there is no start or stop. ``status`` asks the recorder what it is doing; it
runs on the runtime host (from a ground computer the CLI routes it there). The
recordings themselves are handled by ``rosbag_files``.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import subprocess
import time
from typing import Any, Mapping

from . import rosbag_files
from .px4_log import _duration
from .result import CommandResult, Finding, NextAction, Outcome

STATUS_SERVICE = "/mission/rosbag_recorder/recording_status"
STATUS_TIMEOUT_S = 5.0

# Prints one JSON document: the recorder's status response, or why there is none.
STATUS_HELPER = r'''
import json, sys
import rclpy
from rclpy.node import Node
from iii_drone_interfaces.srv import GetRosbagRecordingStatus
service, timeout = sys.argv[1], float(sys.argv[2])
rclpy.init()
node = Node("iii_cli_rosbag_status")
client = node.create_client(GetRosbagRecordingStatus, service)
if not client.wait_for_service(timeout_sec=timeout):
    print(json.dumps({"available": False, "detail": f"{service} is not offered"}))
else:
    future = client.call_async(GetRosbagRecordingStatus.Request())
    rclpy.spin_until_future_complete(node, future, timeout_sec=timeout)
    response = future.result()
    if response is None:
        print(json.dumps({"available": False, "detail": f"{service} did not answer within {timeout:.0f} s"}))
    else:
        fields = {name: getattr(response, name) for name in response.get_fields_and_field_types()}
        fields["topics"] = list(fields.get("topics") or [])
        print(json.dumps({"available": True, "status": fields}))
node.destroy_node()
rclpy.shutdown()
'''


def _environment(args: argparse.Namespace) -> Mapping[str, str]:
    return getattr(args, "_iii_environment", None) or os.environ


def query_status(args: argparse.Namespace) -> dict[str, Any]:
    """The recorder's status service, called from this host."""
    command = ["python3", "-", STATUS_SERVICE, str(STATUS_TIMEOUT_S)]
    try:
        completed = subprocess.run(
            command, input=STATUS_HELPER, capture_output=True, text=True,
            env=dict(_environment(args)), timeout=STATUS_TIMEOUT_S * 3,
        )
    except subprocess.TimeoutExpired:
        return {"available": False, "detail": "the status query timed out"}
    for line in reversed(completed.stdout.splitlines()):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    stderr = [line for line in completed.stderr.splitlines() if line.strip()]
    return {"available": False, "detail": stderr[-1] if stderr else f"exit status {completed.returncode}"}


def _size(value: int) -> str:
    return f"{value / 1e9:.1f} GB" if value >= 1e9 else f"{value / 1e6:.1f} MB"


def _reason(value: str) -> str:
    return value.replace("_", " ") if value else "-"


def _age(started_at: str, now: float) -> float | None:
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return max(0.0, now - started.timestamp())


def _vehicle(status: Mapping[str, Any]) -> str:
    parts = ["airborne" if status.get("airborne") else "on the ground"]
    parts.append(f"mission {status.get('mission_id') or 'active'}" if status.get("mission_active") else "no mission")
    parts.append("custom operation active" if status.get("custom_operation_active") else "no custom operation")
    return "; ".join(parts)


def render_status(status: Mapping[str, Any], now: float) -> tuple[str, str, list[str]]:
    """Summary, display and problems for the recorder's status response."""
    lines: list[str] = []
    if status.get("recording"):
        age = _age(str(status.get("started_at") or ""), now)
        segment = status.get("segment") or "-"
        summary = f"Recording segment {segment}" + (f" for {_duration(age)}" if age is not None else "") + "."
        lines += [
            f"Recorder:   recording segment {segment} (started by {_reason(str(status.get('start_reason') or ''))})",
            f"Recording:  {status.get('recording_id') or '-'}",
            f"Started:    {status.get('started_at') or '-'}" + (f", {_duration(age)} ago" if age is not None else ""),
            f"Flight:     {status.get('flight_id') or '-'}",
            f"Vehicle:    {_vehicle(status)}",
            f"Topics:     {len(status.get('topics') or [])}",
            f"Size:       {_size(int(status.get('size_bytes') or 0))}; "
            f"{_size(int(status.get('free_space_bytes') or 0))} free",
        ]
    else:
        summary = "Not recording: " + _vehicle(status) + "."
        lines += [
            "Recorder:   idle; it records when airborne, during a mission and during a custom operation",
            f"Vehicle:    {_vehicle(status)}",
            f"Free space: {_size(int(status.get('free_space_bytes') or 0))}",
        ]
    if status.get("artifact_root"):
        lines.append(f"Stored in:  {status['artifact_root']}")
    problems = [str(status["error"])] if status.get("error") else []
    if problems:
        lines.append(f"Error:      {problems[0]}")
    return summary, "\n".join(lines), problems


def status(args: argparse.Namespace, *, clock=time.time) -> CommandResult:
    answer = query_status(args)
    actions = (NextAction(("iii", "rosbag", "list"), "See the recordings."),)
    if not answer.get("available"):
        detail = str(answer.get("detail") or "no answer")
        return CommandResult(
            command="iii rosbag status",
            outcome=Outcome.FAILED,
            summary="The flight recorder does not answer; flights are not being recorded.",
            code="III_ROSBAG_RECORDER_UNAVAILABLE",
            findings=(Finding("III_ROSBAG_RECORDER_UNAVAILABLE", detail),),
            next_actions=(NextAction(("iii", "system", "status"), "Check that the runtime and its recorder run."),),
            payload_schema="iii.rosbag-status/v2",
            payload={"available": False, "detail": detail},
        )
    response = dict(answer.get("status") or {})
    summary, display, problems = render_status(response, clock())
    return CommandResult(
        command="iii rosbag status",
        outcome=Outcome.WARNING if problems else Outcome.SUCCESS,
        summary=summary,
        code="III_ROSBAG_RECORDER_ERROR" if problems else "III_ROSBAG_STATUS",
        findings=tuple(Finding("III_ROSBAG_RECORDER_ERROR", problem, severity="warning") for problem in problems),
        next_actions=actions,
        payload_schema="iii.rosbag-status/v2",
        payload={"available": True, "status": response, "display": display},
    )


def initialize(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="rosbag_action", required=True)
    status_parser = subparsers.add_parser(
        "status", help="the flight recorder: recording or idle, segment, since when and why, size, free space"
    )
    status_parser.set_defaults(func=status, _iii_mutating=False)

    # The rest run here and reach the runtime host over SSH from a ground
    # computer (see rosbag_files), so they can compare with this computer.
    def filters(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--segment", action="append",
                         help="only this segment: manual, custom-operation or a mission id (repeatable)")
        sub.add_argument("--since", help="only recordings started on or after this UTC date or time (YYYY-MM-DD)")

    def where(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--dest", default=None,
                         help="the flight data mirror (default: flight-data/ in the workspace)")

    list_parser = subparsers.add_parser(
        "list", help="the host's recordings by flight: segment, length, size, state, and whether they are here"
    )
    list_parser.set_defaults(func=rosbag_files.list_recordings, _iii_mutating=False)
    filters(list_parser)
    where(list_parser)

    info_parser = subparsers.add_parser("info", help="one recording: segment, flight, why it started and ended, topics")
    info_parser.set_defaults(func=rosbag_files.info, _iii_mutating=False)
    info_parser.add_argument("name", help="the recording, as 'iii rosbag list' shows it, or its full id")
    where(info_parser)

    pull_parser = subparsers.add_parser(
        "pull",
        help="copy finished recordings to the same path under flight-data/ here (default: every one not here yet)",
    )
    pull_parser.set_defaults(func=rosbag_files.pull, _iii_mutating=False)
    pull_parser.add_argument("--latest", action="store_true",
                             help="only the newest flight: all its segments (manual, mission, custom operation)")
    pull_parser.add_argument("--name", action="append", help="a recording by name or id (repeatable)")
    filters(pull_parser)
    pull_parser.add_argument("--repull", action="store_true", help="copy selected recordings again even if already here")
    where(pull_parser)

    delete_parser = subparsers.add_parser(
        "delete", help="delete recordings on the host, after a confirmation that names any not pulled yet"
    )
    delete_parser.set_defaults(func=rosbag_files.delete, _iii_mutating=True,
                               _iii_plan_provider=rosbag_files.plan_deletion)
    delete_parser.add_argument("names", nargs="+", metavar="name", help="a recording by name or id")
    where(delete_parser)

    clear_parser = subparsers.add_parser(
        "clear", help="delete every finished recording on the host (or a selection), after a confirmation"
    )
    clear_parser.set_defaults(func=rosbag_files.delete, _iii_mutating=True,
                              _iii_plan_provider=rosbag_files.plan_deletion)
    filters(clear_parser)
    clear_parser.add_argument("--before", help="only recordings started before this UTC date or time (YYYY-MM-DD)")
    where(clear_parser)
