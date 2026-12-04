"""`iii px4 reboot`: reboot the flight controller through the Pi, only when it is safe.

The Pi's system daemon owns the PX4 link (``iii-px4-link`` mavsdk_server) and
sends the reboot through it; this command asks the Pi's Runtime API (``--host``,
the ``.local`` fallback of ``iii.host_resolution``), which adds its own
vehicle check. It is refused (exit 20) unless, read on the Pi right before
the reboot:

- PX4 reports the aircraft disarmed and landed (``--force`` proceeds only when
  that state cannot be read, never when it reads armed or in flight);
- no mission and no custom operation is active;
- the aircraft may not hang on the cable (the cable hold: the gripper reports
  CLOSED, Core reports it on the cable or a cable mission mode runs). Neither
  ``--force`` nor ``--restart-iii`` gets past it, and III is not stopped;
- no PX4 log downloads and no ``iii px4 param-baseline`` write runs;
- no lifecycle command (boot, start, stop, ...) runs on the system daemon;
- III's flight stack is stopped. A reboot drops PX4's uXRCE-DDS link and
  III's PX4 modes, so III must be stopped first (``iii system stop``), or
  ``--restart-iii`` stops it, reboots and starts it again (``iii system
  start``, with its own checks).

It then waits until PX4's heartbeat is back and its parameters answer through
the link, and says how long that took. ``--dry-run`` only reports whether a
reboot would go ahead.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any, Callable

from . import host_resolution
from .flight_data import Progress
from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiClient, RuntimeApiError

COMMAND = "iii px4 reboot"
SCHEMA = "iii.px4-reboot/v1"
REFUSED = "III_PX4_REBOOT_REFUSED"
III_RUNNING = "III_RUNNING"
DEFAULT_TIMEOUT_SECONDS = 180.0
POLL_SECONDS = 1.0
# A lifecycle command routed through the Runtime API may take this long.
LIFECYCLE_TIMEOUT_SECONDS = 240.0
START_RETRY_SECONDS = 30.0
_STAGES = {
    "sending": "Sending the reboot to PX4",
    "rebooting": "Reboot sent; waiting for PX4's link to drop",
    "returning": "PX4's link dropped; waiting for its heartbeat",
    "parameters": "PX4's heartbeat is back; waiting for its parameters",
}


def _api(args: argparse.Namespace, *, timeout: float) -> RuntimeApiClient:
    port = os.environ.get("III_RUNTIME_API_PORT", "8765")
    return RuntimeApiClient(
        base_url=f"http://{host_resolution.connect_address(args.host)}:{port}", timeout_seconds=timeout
    )


def _blocking(refusals: list[dict[str, Any]], args: argparse.Namespace) -> list[dict[str, Any]]:
    """The refusals this invocation cannot get past."""
    return [
        item for item in refusals
        if not (args.force and item.get("overridable"))
        and not (args.restart_iii and item.get("code") == III_RUNNING)
    ]


def _payload(args: argparse.Namespace, **extra: Any) -> dict[str, Any]:
    return {"host": args.host, "force": bool(args.force), "restart_iii": bool(args.restart_iii), **extra}


def _result(
    args: argparse.Namespace,
    outcome: Outcome,
    code: str,
    summary: str,
    payload: dict[str, Any],
    *,
    findings: tuple[Finding, ...] = (),
    next_actions: tuple[NextAction, ...] = (),
) -> CommandResult:
    return CommandResult(
        command=COMMAND,
        outcome=outcome,
        summary=summary,
        code=code,
        target=args.host,
        findings=findings,
        payload_schema=SCHEMA,
        payload=payload,
        next_actions=next_actions or (
            NextAction(("iii", "px4", "inspect", "--host", args.host), "Inspect the Pi-side PX4 link."),
        ),
    )


def _refusal_actions(args: argparse.Namespace, blocking: list[dict[str, Any]]) -> tuple[NextAction, ...]:
    codes = {item.get("code") for item in blocking}
    actions: list[NextAction] = []
    if III_RUNNING in codes:
        actions.append(NextAction(("iii", "px4", "reboot", "--host", args.host, "--restart-iii"),
                                  "Stop III, reboot the flight controller and start III again.", mutating=True))
        actions.append(NextAction(("iii", "system", "stop"), "Stop III first, then reboot.", mutating=True))
    if "PX4_LOG_DOWNLOADING" in codes:
        actions.append(NextAction(("iii", "flight-data", "status"), "Follow the PX4 log download."))
    if "VEHICLE_STATE_UNKNOWN" in codes and not args.force:
        actions.append(NextAction(("iii", "px4", "reboot", "--host", args.host, "--force"),
                                  "Only when you know the aircraft is disarmed on the ground.", mutating=True))
    if codes & {"LIFECYCLE_BUSY", "MISSION_ACTIVE", "CUSTOM_OPERATION_ACTIVE"}:
        actions.append(NextAction(("iii", "system", "status"), "See what the system is doing."))
    actions.append(NextAction(("iii", "px4", "inspect", "--host", args.host), "Inspect the Pi-side PX4 link."))
    return tuple(actions)


def _refused(args: argparse.Namespace, state: dict[str, Any], blocking: list[dict[str, Any]], *,
             note: str | None = None) -> CommandResult:
    findings = tuple(
        Finding(REFUSED, str(item.get("reason")) + (f". To resolve: {item['resolve']}" if item.get("resolve") else ""))
        for item in blocking
    )
    if note:
        findings += (Finding("III_PX4_REBOOT_III_STATE", note, severity="warning"),)
    return _result(
        args, Outcome.REJECTED, REFUSED,
        "The flight controller was not rebooted: " + "; ".join(str(item.get("reason")) for item in blocking) + ".",
        _payload(args, refusals=state.get("refusals") or [], blocking=[item.get("code") for item in blocking],
                 iii_running=state.get("iii_running") or []),
        findings=findings,
        next_actions=_refusal_actions(args, blocking),
    )


def _unavailable(args: argparse.Namespace, error: str, payload: dict[str, Any] | None = None) -> CommandResult:
    return _result(
        args, Outcome.FAILED, "III_PX4_REBOOT_UNAVAILABLE",
        f"The Pi could not be asked to reboot the flight controller: {error}",
        payload or _payload(args),
        findings=(Finding("III_PX4_REBOOT_UNAVAILABLE",
                          f"{error}. The reboot goes through the Pi's Runtime API and system daemon, which own "
                          "the PX4 link; check them ('iii api status', 'iii system daemon status')."),),
    )


def _lifecycle(client: RuntimeApiClient, command_id: str, parameters: dict[str, Any]) -> str | None:
    """Run ``runtime.stop``/``runtime.start`` through the Runtime API; the failure or None."""
    try:
        response = client.command(command_id, parameters)
    except RuntimeApiError as exc:
        return str(exc)
    if not response.get("accepted"):
        rejection = response.get("rejection") or {}
        return str(rejection.get("message") or response.get("message") or "rejected")
    result = response.get("result") or {}
    daemon = result.get("daemon") if isinstance(result.get("daemon"), dict) else result
    if isinstance(daemon, dict) and daemon.get("success") is False:
        return str(daemon.get("error") or "the system daemon reported a failure")
    return None


def _stop_iii(client: RuntimeApiClient) -> str | None:
    return _lifecycle(client, "runtime.stop",
                      {"cleanup": True, "select_nodes": [], "include_dependencies": False,
                       "reason": "iii px4 reboot --restart-iii"})


def _start_iii(
    client: RuntimeApiClient,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    """Start III again; retried while the Runtime API's vehicle state catches
    up with the rebooted PX4 (unknown or stale for a few seconds)."""
    deadline = clock() + START_RETRY_SECONDS
    while True:
        failure = _lifecycle(client, "runtime.start",
                             {"activate": True, "select_nodes": [], "include_dependencies": False})
        if failure is None or "vehicle state" not in failure or clock() >= deadline:
            return failure
        sleep(2.0)


def _follow(
    client: RuntimeApiClient,
    reboot_id: Any,
    progress: Progress,
    *,
    timeout: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """Poll the reboot until it is done or failed, with a line per stage."""
    began = clock()
    shown: str | None = None
    status: dict[str, Any] = {}
    last_error: str | None = None
    while True:
        try:
            status = client.px4_reboot_status().get("px4_reboot") or {}
            last_error = None
        except RuntimeApiError as exc:
            last_error = str(exc)
        same = reboot_id is None or status.get("id") == reboot_id
        state = str(status.get("state") or "") if same else ""
        if state in ("done", "failed"):
            return status
        if state in _STAGES and state != shown:
            shown = state
            progress.line(f"  [{clock() - began:5.1f} s] {_STAGES[state]} ...")
        elapsed = clock() - began
        if elapsed >= timeout:
            return {**status, "state": "timeout",
                    "error": f"no end of the reboot reported within {timeout:.0f} s"
                    + (f" (last error: {last_error})" if last_error else "")}
        label = _STAGES.get(shown or "", "Waiting for the Pi")
        progress.update(f"  {label}: {elapsed:5.1f} s")
        sleep(POLL_SECONDS)


def _clock_line(clock: dict[str, Any] | None) -> str | None:
    if not isinstance(clock, dict):
        return None
    if clock.get("error"):
        return f"PX4 clock check failed: {clock['error']}"
    if clock.get("source") == "not managed":
        return None
    detail = clock.get("detail") or ""
    return f"PX4 clock: {clock.get('source')}" + (f" ({detail})" if detail else "")


def reboot(
    args: argparse.Namespace,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> CommandResult:
    stream = getattr(args, "_iii_progress_stream", None)
    progress = Progress(stream if stream is not None else sys.stderr, clock=clock)
    timeout = float(getattr(args, "timeout", None) or DEFAULT_TIMEOUT_SECONDS)
    try:
        client = _api(args, timeout=20.0)
        lifecycle_client = _api(args, timeout=LIFECYCLE_TIMEOUT_SECONDS)
    except host_resolution.HostResolutionError as exc:
        return _unavailable(args, str(exc))
    try:
        state = client.px4_reboot_state()
    except RuntimeApiError as exc:
        return _unavailable(args, str(exc))
    refusals = list(state.get("refusals") or [])
    blocking = _blocking(refusals, args)
    if blocking:
        return _refused(args, state, blocking)
    running = list(state.get("iii_running") or [])
    restart = bool(running) and bool(args.restart_iii)
    overridden = [item for item in refusals if item.get("overridable") and args.force]
    if getattr(args, "_iii_dry_run", False):
        steps = (["stop III"] if restart else []) + ["reboot the flight controller", "wait for PX4"] + (
            ["start III"] if restart else [])
        return _result(
            args, Outcome.SUCCESS, "III_PX4_REBOOT_PLAN",
            "A flight controller reboot would go ahead now: " + ", ".join(steps) + ". Nothing was sent.",
            _payload(args, refusals=refusals, iii_running=running, steps=steps, dry_run=True),
            findings=tuple(Finding("III_PX4_REBOOT_FORCED", f"--force overrides: {item.get('reason')}",
                                   severity="warning") for item in overridden),
            next_actions=(NextAction(("iii", "px4", "reboot", "--host", args.host,
                                      *(("--force",) if args.force else ()),
                                      *(("--restart-iii",) if restart else ())),
                                     "Reboot the flight controller.", mutating=True),),
        )

    progress.line(f"Rebooting the flight controller through {args.host}"
                  + (f"; III is running ({len(running)} entities) and is stopped first" if restart else "") + ".")
    stopped = False
    if restart:
        progress.line("  Stopping III (iii system stop) ...")
        failure = _stop_iii(lifecycle_client)
        if failure is not None:
            return _result(
                args, Outcome.FAILED, "III_PX4_REBOOT_III_STOP_FAILED",
                f"III could not be stopped, so the flight controller was not rebooted: {failure}",
                _payload(args, refusals=refusals, iii_running=running),
                findings=(Finding("III_PX4_REBOOT_III_STOP_FAILED", failure),),
                next_actions=(NextAction(("iii", "system", "status"), "See what state III is in."),),
            )
        stopped = True
        progress.line("  III stopped.")

    try:
        reply = client.px4_reboot(force=bool(args.force))
    except RuntimeApiError as exc:
        reply = {"accepted": False, "message": str(exc), "refusals": [
            {"code": "III_PX4_REBOOT_UNAVAILABLE", "reason": str(exc), "resolve": None, "overridable": False}]}
    if not reply.get("accepted"):
        remaining = _blocking(list(reply.get("refusals") or []), args) or [
            {"code": REFUSED, "reason": str(reply.get("message") or "refused"), "resolve": None}]
        note = None
        if stopped:
            failure = _start_iii(lifecycle_client, clock=clock, sleep=sleep)
            note = ("III was stopped for the reboot and started again." if failure is None else
                    f"III was stopped for the reboot and could not be started again: {failure}. "
                    "Start it with 'iii system start'.")
        return _refused(args, reply, remaining, note=note)

    reboot_id = (reply.get("px4_reboot") or {}).get("id")
    status = _follow(client, reboot_id, progress, timeout=timeout, clock=clock, sleep=sleep)
    payload = _payload(args, refusals=refusals, iii_running=running, reboot=status,
                       overridden=[item.get("code") for item in overridden])
    findings: list[Finding] = [Finding("III_PX4_REBOOT_FORCED", f"--force overrode: {item.get('reason')}",
                                       severity="warning") for item in overridden]
    if status.get("state") != "done":
        error = str(status.get("error") or "the flight controller reboot did not complete")
        findings.append(Finding("III_PX4_REBOOT_FAILED", error))
        if stopped and status.get("state") == "failed" and status.get("link_dropped_after_seconds") is None:
            # PX4's link never dropped (SITL, for one, refuses every reboot):
            # PX4 never went away, so III goes back to how it was.
            failure = _start_iii(lifecycle_client, clock=clock, sleep=sleep)
            payload["iii_restarted"] = failure is None
            findings.append(Finding(
                "III_PX4_REBOOT_III_STATE",
                "PX4's link never dropped, so III was started again." if failure is None else
                f"PX4's link never dropped, but III could not be started again: {failure}. "
                "Start it with 'iii system start'.", severity="warning"))
        elif stopped:
            findings.append(Finding("III_PX4_REBOOT_III_STATE",
                                    "III was stopped for the reboot and stays stopped; start it with "
                                    "'iii system start' once PX4 is back.", severity="warning"))
        return _result(
            args, Outcome.FAILED, "III_PX4_REBOOT_FAILED",
            f"The flight controller reboot did not complete: {error}",
            payload, findings=tuple(findings),
            next_actions=(
                NextAction(("iii", "px4", "inspect", "--host", args.host), "Inspect the Pi-side PX4 link."),
                NextAction(("iii", "flight-data", "status"), "See the PX4 link as the system daemon sees it."),
            ),
        )
    seconds = float(status.get("seconds") or 0.0)
    heartbeat = status.get("heartbeat_after_seconds")
    progress.line(f"  PX4 is back: heartbeat after {heartbeat if heartbeat is not None else '?'} s, "
                  f"parameters after {seconds:.1f} s.")
    clock_line = _clock_line(status.get("clock"))
    if clock_line:
        findings.append(Finding("III_PX4_REBOOT_CLOCK", clock_line, severity="info"))
    summary = (f"The flight controller rebooted and is back: heartbeat after "
               f"{heartbeat if heartbeat is not None else '?'} s, parameters readable after {seconds:.1f} s.")
    if stopped:
        progress.line("  Starting III (iii system start) ...")
        failure = _start_iii(lifecycle_client, clock=clock, sleep=sleep)
        payload["iii_restarted"] = failure is None
        if failure is not None:
            findings.append(Finding("III_PX4_REBOOT_III_START_FAILED",
                                    f"III did not start again after the reboot: {failure}"))
            return _result(
                args, Outcome.PARTIAL, "III_PX4_REBOOT_III_START_FAILED",
                summary + " III did not start again.", payload, findings=tuple(findings),
                next_actions=(NextAction(("iii", "system", "start"), "Start III.", mutating=True),
                              NextAction(("iii", "system", "status"), "See what state III is in.")),
            )
        progress.line("  III started.")
        summary += " III was stopped for it and started again."
    return _result(
        args, Outcome.WARNING if overridden else Outcome.SUCCESS, "III_PX4_REBOOTED", summary, payload,
        findings=tuple(findings),
        next_actions=(NextAction(("iii", "px4", "inspect", "--host", args.host), "Inspect the Pi-side PX4 link."),),
    )


def initialize(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "reboot",
        help="reboot the flight controller through the Pi, only while it is safe",
        description=(
            "Reboot the flight controller (PX4) through the Pi's PX4 link and wait until its heartbeat and "
            "parameters are back. Refused unless PX4 reports the aircraft disarmed and landed, it may not hang on "
            "the cable (never overridable), no mission or custom operation is active, no PX4 log downloads, no parameter baseline is being written, no "
            "lifecycle command runs and III's flight stack is stopped. --dry-run only reports whether it "
            "would go ahead."
        ),
    )
    parser.add_argument("--host", default="iii.local", help="Pi hostname or IP")
    parser.add_argument(
        "--force", action="store_true",
        help="proceed when PX4's armed/landed state cannot be read; never overrides an armed or flying aircraft",
    )
    parser.add_argument(
        "--restart-iii", action="store_true",
        help="when III's flight stack runs: stop it, reboot, then start it again",
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, metavar="SECONDS",
        help=f"how long to wait for PX4 to come back (default {DEFAULT_TIMEOUT_SECONDS:.0f})",
    )
    parser.set_defaults(func=reboot, _iii_mutating=False, _iii_direct_mutation=True)
