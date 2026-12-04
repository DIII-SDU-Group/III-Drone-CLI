"""OptiTrack body-alignment calibration from the command line (opti_track profile).

``iii opti-track calibrate`` starts the pose relay's calibration through the
Runtime API, shows its progress and the next hand motion while the operator
moves the aircraft, and ends with a terminal bell when the fit is good enough
(or failed). The relay applies the result at once and the runtime saves it to
the opti_track parameters.
"""

from __future__ import annotations

import argparse
import os
import time
from typing import Any, Callable

from . import host_resolution
from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiClient, RuntimeApiError

SCHEMA = "iii.opti-track-calibration/v1"
START = "opti_track.calibration.start"
CANCEL = "opti_track.calibration.cancel"
TERMINAL_STATES = {"succeeded", "failed", "cancelled"}
POLL_INTERVAL_S = 0.5
# The relay ends a session at its own timeout; this only bounds a lost Runtime API.
WAIT_LIMIT_S = 600.0


def _client(args: argparse.Namespace) -> RuntimeApiClient:
    port = os.environ.get("III_RUNTIME_API_PORT", "8765")
    return RuntimeApiClient(base_url=f"http://{host_resolution.connect_address(args.host)}:{port}", timeout_seconds=20.0)


def calibration_state(client: RuntimeApiClient) -> dict[str, Any] | None:
    vehicle = client.vehicle_status()
    vision = vehicle.get("external_vision") if isinstance(vehicle, dict) else None
    calibration = vision.get("calibration") if isinstance(vision, dict) else None
    return calibration if isinstance(calibration, dict) else None


def _alignment(state: dict[str, Any], prefix: str) -> str:
    values = [state.get(f"{prefix}_{axis}_deg") for axis in ("roll", "pitch", "yaw")]
    if any(not isinstance(value, (int, float)) for value in values):
        return "unknown"
    return f"roll {values[0]:.1f}, pitch {values[1]:.1f}, yaw {values[2]:.1f} deg"


def progress_line(state: dict[str, Any]) -> str:
    progress = state.get("progress") or 0.0
    filled = int(round(progress * 20))
    bar = "#" * filled + "-" * (20 - filled)
    elapsed = state.get("elapsed_s")
    clock = f" {elapsed:.0f}s" if isinstance(elapsed, (int, float)) else ""
    return f"[{bar}] {progress * 100:3.0f}%{clock}  {state.get('hint') or state.get('message') or ''}"


def _result(outcome: Outcome, code: str, summary: str, payload: dict[str, Any], detail: str | None = None) -> CommandResult:
    return CommandResult(
        command="iii opti-track calibrate",
        outcome=outcome,
        summary=summary,
        code=code,
        profile="opti_track",
        findings=(Finding(code, detail),) if detail else (),
        payload_schema=SCHEMA,
        payload=payload,
        next_actions=(
            NextAction(("iii", "opti-track", "calibrate", "--status"), "Show the calibration status."),
        ),
    )


def _finished(state: dict[str, Any]) -> CommandResult:
    payload = {"calibration": state}
    if state.get("state") == "succeeded":
        saved = state.get("persist_message") or "saving to the opti_track parameters"
        return _result(
            Outcome.SUCCESS,
            "III_OPTI_TRACK_CALIBRATION_SUCCEEDED",
            f"Calibration complete: {_alignment(state, 'result')} applied "
            f"(residual {state.get('residual_deg') or 0:.2f} deg, uncertainty "
            f"{state.get('uncertainty_deg') or 0:.2f} deg). {saved}.",
            payload,
        )
    if state.get("state") == "cancelled":
        return _result(Outcome.CANCELLED, "III_OPTI_TRACK_CALIBRATION_CANCELLED",
                       "The calibration was cancelled; the previous alignment stays applied.", payload)
    return _result(Outcome.FAILED, "III_OPTI_TRACK_CALIBRATION_FAILED",
                   "The calibration failed; the previous alignment stays applied.", payload,
                   str(state.get("message") or "no result"))


def watch(
    client: RuntimeApiClient,
    session_id: str | None,
    *,
    stream: Any,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> CommandResult:
    """Show progress until the session ends, then ring the bell."""

    deadline = clock() + WAIT_LIMIT_S
    last_line = ""
    while clock() < deadline:
        state = calibration_state(client) or {}
        if session_id and state.get("session_id") not in {None, session_id}:
            sleep(POLL_INTERVAL_S)
            continue
        if state.get("state") in TERMINAL_STATES:
            if stream is not None:
                stream.write("\r" + " " * len(last_line) + "\r\a")
                stream.flush()
            return _finished(state)
        if stream is not None and state.get("state") == "collecting":
            line = progress_line(state)
            stream.write("\r" + line.ljust(len(last_line)))
            stream.flush()
            last_line = line
        sleep(POLL_INTERVAL_S)
    return _result(Outcome.FAILED, "III_OPTI_TRACK_CALIBRATION_LOST",
                   "No end of the calibration was reported.", {"session_id": session_id},
                   "check the Runtime API and the pose relay, then iii opti-track calibrate --status")


def calibrate(args: argparse.Namespace) -> CommandResult:
    client = _client(args)
    stream = getattr(args, "_iii_progress_stream", None)
    if getattr(args, "_iii_dry_run", False):
        action = "show the status" if args.status else "cancel" if args.cancel else "start"
        return _result(Outcome.SUCCESS, "III_OPTI_TRACK_CALIBRATION_DRY_RUN",
                       f"Dry run: would {action} the calibration on {args.host}.", {"host": args.host})
    try:
        if args.status:
            state = calibration_state(client)
            if state is None:
                return _result(Outcome.FAILED, "III_OPTI_TRACK_CALIBRATION_UNAVAILABLE",
                               "The runtime reports no OptiTrack calibration (is it the opti_track profile?).", {})
            summary = f"Calibration {state.get('state')}: {state.get('message') or ''}".strip()
            summary += f" Applied alignment: {_alignment(state, 'applied')}."
            return _result(Outcome.SUCCESS, "III_OPTI_TRACK_CALIBRATION_STATUS", summary, {"calibration": state})
        if args.cancel:
            response = client.command(CANCEL, {})
            if not response.get("accepted"):
                message = (response.get("rejection") or {}).get("message") or response.get("message")
                return _result(Outcome.REJECTED, "III_OPTI_TRACK_CALIBRATION_REJECTED",
                               "The calibration was not cancelled.", {"response": response}, str(message))
            return _result(Outcome.SUCCESS, "III_OPTI_TRACK_CALIBRATION_CANCELLED",
                           "The calibration was cancelled; the previous alignment stays applied.", {"response": response})
        response = client.command(START, {})
        if not response.get("accepted"):
            message = (response.get("rejection") or {}).get("message") or response.get("message")
            return _result(Outcome.REJECTED, "III_OPTI_TRACK_CALIBRATION_REJECTED",
                           "The calibration was not started.", {"response": response}, str(message))
        session_id = (response.get("result") or {}).get("relay") or response.get("message")
        if args.no_wait:
            return _result(Outcome.SUCCESS, "III_OPTI_TRACK_CALIBRATION_STARTED",
                           f"Calibration {session_id} started; move the aircraft by hand.", {"session_id": session_id})
        if stream is not None:
            stream.write(
                "Move the aircraft by hand in the cage: turn it, tilt it nose up and down, and roll it left and\n"
                "right, keeping the markers visible. Ctrl-C cancels.\n"
            )
            stream.flush()
        try:
            return watch(client, session_id, stream=stream)
        except KeyboardInterrupt:
            client.command(CANCEL, {})
            return _result(Outcome.INTERRUPTED, "III_OPTI_TRACK_CALIBRATION_CANCELLED",
                           "The calibration was cancelled; the previous alignment stays applied.",
                           {"session_id": session_id})
    except RuntimeApiError as exc:
        return _result(Outcome.FAILED, "III_OPTI_TRACK_CALIBRATION_UNAVAILABLE",
                       "The Runtime API could not be reached.", {}, str(exc))


def initialize(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="opti_track_command", required=True)
    calibrate_parser = commands.add_parser(
        "calibrate",
        help="calibrate the alignment between the OptiTrack rigid body and the flight controller",
        description=(
            "Start the pose relay's body-alignment calibration (opti_track profile, aircraft "
            "disarmed), show its progress and the next hand motion while you move the aircraft "
            "in the cage, and ring the terminal bell when it ends. The relay applies the result "
            "at once and the runtime saves it to the opti_track parameters. --status shows the "
            "last session, --cancel stops a running one."
        ),
    )
    calibrate_parser.add_argument("--host", default="iii.local", help="Pi hostname or IP")
    choice = calibrate_parser.add_mutually_exclusive_group()
    choice.add_argument("--status", action="store_true", help="show the calibration status and exit")
    choice.add_argument("--cancel", action="store_true", help="cancel the running calibration")
    choice.add_argument("--no-wait", action="store_true", help="start and return without following it")
    calibrate_parser.set_defaults(func=calibrate, _iii_mutating=False, _iii_direct_mutation=True)
