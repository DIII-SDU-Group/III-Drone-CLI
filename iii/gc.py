"""Ground-control GUI lifecycle through the installed launcher.

``iii gc start|stop|restart|status|logs`` runs the launcher that
``scripts/install_gc.py`` installs. The launcher owns the Compose project, its
identity checks (``~/.config/iii-ground-control.env``) and its logs; this
command runs it and reports the result and the GUI address. ``start``,
``restart`` and ``status`` also compare the GUI's aircraft pin with the
aircraft's live identity (:mod:`iii.gc_pin`) and say how to fix a mismatch,
which the GUI would otherwise only report when the aircraft is selected.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
from typing import Any, Mapping, Sequence
from urllib.error import URLError
from urllib.request import urlopen

from . import gc_pin
from .qgc import _install_root
from .result import CommandResult, Finding, NextAction, Outcome

SCHEMA = "iii.ground-control/v1"
LAUNCHER = Path("workspace/scripts/workspace/iii_ground_control.sh")
INSTALL_COMMAND = ("python3", "scripts/install_gc.py", "--profile", "deploy")
# Lines of launcher output kept in a failure finding.
FAILURE_TAIL_LINES = 12


def _environment(args: argparse.Namespace) -> Mapping[str, str]:
    return getattr(args, "_iii_environment", os.environ)


def launcher_path(environment: Mapping[str, str]) -> Path:
    return _install_root(environment) / LAUNCHER


def gui_url(environment: Mapping[str, str]) -> str:
    return f"http://127.0.0.1:{environment.get('III_GC_FRONTEND_PORT', '5173')}"


# Actions that compare the GUI's aircraft pin with the live aircraft.
PIN_CHECK_ACTIONS = frozenset({"start", "restart", "status"})


def gui_running(environment: Mapping[str, str]) -> bool:
    """Whether this computer's GC proxy answers its health check."""

    port = environment.get("III_GC_PROXY_PORT")
    if not port:
        path = gc_pin.pin_file(environment)
        try:
            port = gc_pin.read_pin(path).get("III_GC_PROXY_PORT") if path.is_file() else None
        except (OSError, UnicodeError):
            port = None
    try:
        with urlopen(f"http://127.0.0.1:{port or '8780'}/health", timeout=2.0) as response:
            return response.status == 200
    except (URLError, OSError, ValueError):
        return False


def restart_if_running(environment: Mapping[str, str], stream: Any) -> tuple[str, str]:
    """Restart a running GUI through the installed launcher so it rereads its pin.

    Returns ``(status, detail)``: ``not_running``, ``not_installed`` (running,
    but not from this computer's install), ``restarted`` or ``failed``.
    """

    if not gui_running(environment):
        return "not_running", ""
    launcher = launcher_path(environment)
    if not launcher.is_file():
        return "not_installed", f"no launcher at {launcher}"
    try:
        returncode, output = _run(["bash", str(launcher), "restart"], environment, stream)
    except OSError as exc:
        return "failed", str(exc)
    if returncode != 0:
        return "failed", _tail(output) or f"launcher exit status {returncode}"
    return "restarted", ""


def _run(
    command: Sequence[str], environment: Mapping[str, str], stream: Any
) -> tuple[int, str]:
    """Run the launcher, echoing its output to the progress stream."""

    process = subprocess.Popen(
        list(command),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=dict(environment),
    )
    lines: list[str] = []
    assert process.stdout is not None
    for line in process.stdout:
        lines.append(line)
        if stream is not None:
            stream.write(line)
            stream.flush()
    return process.wait(), "".join(lines)


def _tail(output: str) -> str:
    lines = [line for line in output.strip().splitlines() if line.strip()]
    return "\n".join(lines[-FAILURE_TAIL_LINES:])


def _result(
    action: str,
    outcome: Outcome,
    code: str,
    summary: str,
    payload: dict[str, Any],
    findings: tuple[Finding, ...] = (),
    next_actions: tuple[NextAction, ...] = (),
) -> CommandResult:
    return CommandResult(
        command=f"iii gc {action}",
        outcome=outcome,
        summary=summary,
        code=code,
        findings=findings,
        payload_schema=SCHEMA,
        payload=payload,
        next_actions=next_actions
        or (NextAction(("iii", "gc", "status"), "Show the ground-control containers."),),
    )


def lifecycle(args: argparse.Namespace) -> CommandResult:
    action = args.gc_action
    environment = _environment(args)
    launcher = launcher_path(environment)
    url = gui_url(environment)
    payload: dict[str, Any] = {"action": action, "launcher": str(launcher), "url": url}
    if not launcher.is_file():
        return _result(
            action,
            Outcome.REJECTED,
            "III_GC_NOT_INSTALLED",
            "The ground-control GUI is not installed on this computer.",
            payload,
            (Finding("III_GC_NOT_INSTALLED", f"no launcher at {launcher}", field="launcher"),),
            (NextAction(INSTALL_COMMAND, "Install the ground-control stack from the checkout.", mutating=True),),
        )
    command = ["bash", str(launcher), action]
    if action == "logs":
        command += ["--tail", str(args.tail)]
    if getattr(args, "_iii_dry_run", False):
        return _result(
            action,
            Outcome.SUCCESS,
            "III_GC_DRY_RUN",
            f"Dry run: would run {' '.join(command)}.",
            {**payload, "command": command},
        )
    stream = getattr(args, "_iii_progress_stream", None) if action in {"start", "restart", "stop"} else None
    try:
        returncode, output = _run(command, environment, stream)
    except OSError as exc:
        return _result(
            action,
            Outcome.FAILED,
            "III_GC_LAUNCHER_FAILED",
            f"The ground-control launcher could not run: {exc}",
            payload,
            (Finding("III_GC_LAUNCHER_FAILED", str(exc), field="launcher"),),
        )
    payload["exit_code"] = returncode
    # A pin that differs from the live aircraft is reported here, not only
    # later in the browser when the aircraft is selected.
    pin_findings = gc_pin.check_live_identity(environment) if action in PIN_CHECK_ACTIONS else ()
    mismatch = any(finding.severity == "warning" for finding in pin_findings)
    if returncode != 0:
        return _result(
            action,
            Outcome.FAILED,
            "III_GC_LAUNCHER_FAILED",
            f"Ground-control {action} failed (launcher exit status {returncode}).",
            {**payload, "display": "" if stream is not None else output},
            (Finding("III_GC_LAUNCHER_FAILED", _tail(output) or f"exit status {returncode}"), *pin_findings),
            (NextAction(("iii", "gc", "logs"), "Show the ground-control container logs."),),
        )
    if action in {"start", "restart"}:
        return _result(
            action,
            Outcome.WARNING if mismatch else Outcome.SUCCESS,
            "III_GC_STARTED",
            f"Ground control is ready: {url}"
            + (", but it will refuse the aircraft until its pin is fixed (see below)." if mismatch else ""),
            payload,
            pin_findings,
            next_actions=(
                NextAction(("iii", "gc", "stop"), "Stop the ground-control GUI.", mutating=True),
            ),
        )
    if action == "stop":
        return _result(action, Outcome.SUCCESS, "III_GC_STOPPED", "Ground control stopped.", payload)
    summary = (
        f"Ground-control containers (GUI at {url}):" if action == "status" else "Ground-control logs:"
    )
    return _result(
        action,
        Outcome.WARNING if mismatch else Outcome.SUCCESS,
        f"III_GC_{action.upper()}",
        summary,
        {**payload, "display": output},
        pin_findings,
    )


def initialize(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="gc_action", required=True)
    for action, help_text in (
        ("start", "start the ground-control GUI and print its address"),
        ("stop", "stop the ground-control GUI (its logs are saved first)"),
        ("restart", "restart the ground-control GUI"),
        ("status", "show the ground-control containers"),
        ("logs", "show the ground-control container logs"),
    ):
        action_parser = subparsers.add_parser(action, help=help_text)
        mutating = action in {"start", "stop", "restart"}
        if action == "logs":
            action_parser.add_argument("--tail", type=int, default=200, help="lines per container (default 200)")
        action_parser.set_defaults(
            func=lifecycle,
            _iii_mutating=False,
            _iii_direct_mutation=mutating,
        )
