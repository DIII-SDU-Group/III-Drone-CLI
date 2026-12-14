"""Stored powerline and pylon overviews on the runtime host.

The overviews are captured from the GUI's Perception page (powerline
overview and the two pylon endpoints). They are stored in WGS84 per runtime
profile and projected into the current PX4 EKF origin's world frame on every
read. With RTK they are only valid for the base session they were captured
in: recapture them after any base move or re-survey, and at the start of
every session.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from typing import Any

from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiClient, RuntimeApiError


CLEAR_COMMANDS = {
    "powerline": ("powerline.overview.clear", "the powerline overview"),
    "pylons": ("pylon.overview.clear", "both pylon endpoints"),
}

RECAPTURE_HINT = (
    "Captured in an earlier base session? Recapture the power-line overview and both "
    "pylons after any RTK base move or re-survey, and at the start of every session."
)


def _client() -> RuntimeApiClient:
    return RuntimeApiClient.from_env()


def _age_seconds(captured_at: Any, now: datetime | None = None) -> float | None:
    if not isinstance(captured_at, str) or not captured_at:
        return None
    try:
        captured = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if captured.tzinfo is None:
        captured = captured.replace(tzinfo=timezone.utc)
    return max(0.0, ((now or datetime.now(timezone.utc)) - captured).total_seconds())


def _age_text(seconds: float | None) -> str:
    if seconds is None:
        return "unknown age"
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 90 * 60:
        return f"{seconds / 60:.0f} min"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} d"


def _metres(value: Any) -> str:
    return f"{value:.2f} m" if isinstance(value, (int, float)) else "?"


def _capture_text(capture: Any, now: datetime | None = None) -> str:
    if not isinstance(capture, dict) or not capture.get("captured_at"):
        return "no capture record"
    parts = [
        f"captured {capture['captured_at']} ({_age_text(_age_seconds(capture['captured_at'], now))} ago)",
        str(capture.get("profile") or "unknown profile"),
        f"{capture.get('gnss_fix') or 'unknown fix'}, eph {_metres(capture.get('gnss_eph_m'))}, "
        f"epv {_metres(capture.get('gnss_epv_m'))}",
    ]
    if capture.get("flight_id"):
        parts.append(f"flight {capture['flight_id']}")
    return "; ".join(parts)


def status(args: argparse.Namespace, *, now: datetime | None = None) -> CommandResult:
    del args
    command = "iii overview status"
    try:
        body = _client().overviews()
    except RuntimeApiError as exc:
        return CommandResult(
            command=command,
            outcome=Outcome.REJECTED,
            summary="The stored overviews could not be read.",
            code="III_OVERVIEW_RUNTIME_UNAVAILABLE",
            findings=(Finding("III_OVERVIEW_RUNTIME_UNAVAILABLE", str(exc)),),
            terminal_reason="Nothing was changed.",
        )
    powerline = body.get("powerline") if isinstance(body.get("powerline"), dict) else {}
    pylons = body.get("pylons") if isinstance(body.get("pylons"), dict) else {}
    max_age = float(body.get("capture_max_age_s") or 12 * 3600)

    lines = [
        "Powerline overview: " + ("usable" if powerline.get("valid") else "not usable"),
        f"  {_capture_text(powerline.get('capture'), now)}",
    ]
    if powerline.get("degraded_reason"):
        lines.append(f"  {powerline['degraded_reason']}")
    lines.append(
        f"Pylon endpoints: {pylons.get('pylon_count', 0)}/2 "
        + ("usable" if pylons.get("valid") else "not usable")
    )
    pylon_ids = pylons.get("pylon_ids") if isinstance(pylons.get("pylon_ids"), list) else []
    captures = pylons.get("captures") if isinstance(pylons.get("captures"), list) else []
    for index, capture in enumerate(captures):
        slot = pylon_ids[index] if index < len(pylon_ids) else index + 1
        lines.append(f"  endpoint {slot}: {_capture_text(capture, now)}")
    if pylons.get("degraded_reason") and not pylons.get("valid"):
        lines.append(f"  {pylons['degraded_reason']}")

    old = []
    powerline_age = _age_seconds((powerline.get("capture") or {}).get("captured_at"), now)
    if powerline_age is not None and powerline_age > max_age:
        old.append(f"the powerline overview is {_age_text(powerline_age)} old")
    for index, capture in enumerate(captures):
        age = _age_seconds((capture or {}).get("captured_at"), now)
        if age is not None and age > max_age:
            slot = pylon_ids[index] if index < len(pylon_ids) else index + 1
            old.append(f"pylon endpoint {slot} is {_age_text(age)} old")
    findings = tuple(
        Finding("III_OVERVIEW_OLD", f"{item} (older than {_age_text(max_age)}). {RECAPTURE_HINT}", severity="warning")
        for item in old
    ) + tuple(
        Finding("III_OVERVIEW_REJECTION", str(reason), severity="warning")
        for reason in body.get("mission_overview_rejections") or []
    )
    usable = bool(powerline.get("valid")) and bool(pylons.get("valid"))
    return CommandResult(
        command=command,
        outcome=Outcome.SUCCESS if usable and not old else Outcome.WARNING,
        summary=(
            "The stored overviews are usable."
            if usable and not old
            else "The stored overviews need attention."
        ),
        code="III_OVERVIEW_STATUS",
        findings=findings,
        terminal_reason="Nothing was changed.",
        payload_schema="iii.overview-status/v1",
        payload={"overviews": body, "display": "\n".join(lines)},
    )


def clear(args: argparse.Namespace) -> CommandResult:
    targets = ["powerline", "pylons"] if args.target == "all" else [args.target]
    command = f"iii overview clear {args.target}"
    client = _client()
    cleared: list[str] = []
    for target in targets:
        command_id, label = CLEAR_COMMANDS[target]
        try:
            response = client.command(command_id, {})
        except RuntimeApiError as exc:
            message = str(exc)
        else:
            if response.get("accepted", False):
                cleared.append(label)
                continue
            rejection = response.get("rejection") if isinstance(response.get("rejection"), dict) else {}
            message = str(rejection.get("message") or response.get("message") or "the runtime refused")
        return CommandResult(
            command=command,
            outcome=Outcome.PARTIAL if cleared else Outcome.REJECTED,
            summary=f"Clearing {label} was refused." + (f" Cleared: {', '.join(cleared)}." if cleared else ""),
            code="III_OVERVIEW_CLEAR_REJECTED",
            findings=(Finding("III_OVERVIEW_CLEAR_REJECTED", message),),
            terminal_reason="The refused overview is unchanged.",
        )
    return CommandResult(
        command=command,
        outcome=Outcome.SUCCESS,
        summary=f"Cleared {' and '.join(cleared)} (memory, file and backup).",
        code="III_OVERVIEW_CLEARED",
        next_actions=(
            NextAction(
                command=("iii", "overview", "status"),
                reason="Capture the overviews again from the GUI's Perception page (RTK fixed on the real profile).",
            ),
        ),
        payload_schema="iii.overview-clear/v1",
        payload={"cleared": cleared},
    )


def initialize(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="overview_action")

    status_parser = actions.add_parser(
        "status", help="Show the stored powerline and pylon overviews with their capture time and GNSS quality"
    )
    status_parser.set_defaults(func=status, _iii_mutating=False)

    clear_parser = actions.add_parser(
        "clear", help="Remove stored overviews of the runtime profile (memory, file and backup)"
    )
    clear_parser.add_argument("target", choices=("powerline", "pylons", "all"))
    clear_parser.set_defaults(func=clear, _iii_mutating=True)
