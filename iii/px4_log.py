"""``iii px4 log list|pull``: PX4 flight logs, staged on the aircraft's Pi.

The Runtime API on the Pi stages PX4's logs by itself: each log as soon as
PX4 closes it at disarm, and every older log PX4 still holds that is not
staged yet, filed by profile from the flight recorder's evidence (or under
``unknown``). They land in the Pi's flight data tree,
``flight-data/<profile>/px4-logs/<UTC date>/<UTC start>Z.ulg`` (see
``flight_data``). ``list`` shows the staged logs and ``pull`` copies them with
rsync to the same path under ``flight-data/`` in the workspace (untracked);
neither talks to PX4. A log counts as pulled when the file here has the same
size. Log names are PX4's clock, in UTC.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time
from typing import Any, Callable, Sequence, TextIO

from .runtime_api_client import RuntimeApiClient, RuntimeApiError
from .result import CommandResult, Finding, NextAction, Outcome


SSH_OPTIONS = (
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=3",
)
NOISE = ("warning: setlocale:",)
LOG_DIRECTORY = "px4-logs"


class PiError(RuntimeError):
    """The Pi could not be read or copied from."""


# ---------------------------------------------------------------- formatting


def _mb(size: float) -> str:
    return f"{size / 1e6:.1f} MB"


def _duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def _bar(fraction: float, width: int = 24) -> str:
    filled = int(round(max(0.0, min(1.0, fraction)) * width))
    return "█" * filled + "░" * (width - filled)


class Progress:
    """Live progress on a terminal; periodic lines when not on a terminal."""

    def __init__(self, stream: TextIO | None, *, clock: Callable[[], float] = time.monotonic):
        self.stream = stream
        self.tty = bool(stream is not None and getattr(stream, "isatty", lambda: False)())
        self.clock = clock
        self._width = 0
        self._last_plain = 0.0

    def line(self, text: str) -> None:
        if self.stream is None:
            return
        self._clear()
        self.stream.write(text + "\n")
        self.stream.flush()

    def update(self, text: str, *, force: bool = False) -> None:
        if self.stream is None:
            return
        if self.tty:
            self.stream.write("\r" + text.ljust(self._width))
            self._width = len(text)
            self.stream.flush()
            return
        now = self.clock()
        if force or now - self._last_plain >= 5.0:
            self.stream.write(text + "\n")
            self.stream.flush()
            self._last_plain = now

    def _clear(self) -> None:
        if self.tty and self._width:
            self.stream.write("\r" + " " * self._width + "\r")
            self._width = 0


def _stage_line(prefix: str, stage: str, done: float, total: float, started: float, now: float) -> str:
    fraction = done / total if total else 1.0
    elapsed = now - started
    rate = done / elapsed if elapsed > 0.2 else 0.0
    # The first second is mostly start-up delay; an estimate from it misleads.
    settled = elapsed >= 1.0 and fraction >= 0.02 and rate > 0
    eta = f"{_duration((total - done) / rate)} left" if settled else "estimating"
    return (
        f"{prefix} {stage:<11} {_bar(fraction)} {fraction * 100:3.0f}%  "
        f"{done / 1e6:5.1f}/{total / 1e6:.1f} MB  {rate / 1e3:5.0f} kB/s  {eta}"
    )


# ------------------------------------------------------------ local storage


def workspace_root(environment: dict[str, str] | None = None) -> Path | None:
    """The III workspace: the current directory's, else the installed checkout."""
    env = os.environ if environment is None else environment
    current = Path.cwd().resolve()
    for candidate in (current, *current.parents):
        if (candidate / "deps" / "submodule-lock.txt").is_file() and (
            candidate / "tools" / "III-Drone-CLI"
        ).is_dir():
            return candidate
    install_root = env.get("III_GC_INSTALL_ROOT")
    if install_root:
        try:
            manifest = json.loads((Path(install_root) / "install.json").read_text(encoding="utf-8"))
            checkout = Path(manifest["checkout"]["checkout"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if checkout.is_dir():
            return checkout
    return None


_OWN_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})Z\.ulg$")
_QGC_NAME = re.compile(r"^log_\d+_(\d{4})-(\d{1,2})-(\d{1,2})-(\d{1,2})-(\d{1,2})-(\d{1,2})\.ulg$")


def _name_date(name: str) -> datetime | None:
    own = _OWN_NAME.match(name)
    if own:
        return datetime.fromisoformat(f"{own[1]}T{own[2]}:{own[3]}:{own[4]}+00:00")
    qgc = _QGC_NAME.match(name)
    if qgc:
        # QGroundControl names logs in the ground computer's local time.
        try:
            return datetime(*(int(part) for part in qgc.groups())).astimezone(timezone.utc)
        except ValueError:
            return None
    return None


# ------------------------------------------------------------------ the Pi


def _ssh(args: argparse.Namespace, remote: str) -> list[str]:
    return ["ssh", "-T", *SSH_OPTIONS, f"{args.user}@{args.host}", remote]


def _clean_stderr(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if line.strip() and not any(n in line for n in NOISE)
    )


# --------------------------------------------------------------- commands


def _result(outcome: Outcome, code: str, summary: str, *, args: argparse.Namespace,
            display: str = "", findings: Sequence[Finding] = (),
            next_actions: Sequence[NextAction] = (), payload: dict[str, Any] | None = None,
            terminal: str | None = None) -> CommandResult:
    return CommandResult(
        command=f"iii px4 log {args.px4_log_command}",
        outcome=outcome,
        summary=summary,
        code=code,
        target=args.host,
        findings=tuple(findings),
        next_actions=tuple(next_actions),
        terminal_reason=terminal if not next_actions else None,
        payload_schema="iii.px4-log/v1",
        payload={"display": display, **(payload or {})},
    )


def px4_clock_note(args: argparse.Namespace) -> Finding | None:
    """A note when PX4's clock is not on UTC, from the Runtime API's clock keeper.

    Log dates are PX4's clock. Without GPS the Runtime API keeps it on UTC
    (iii_drone_runtime.api.px4_clock); an older API reports nothing here.
    """
    port = os.environ.get("III_RUNTIME_API_PORT", "8765")
    try:
        vehicle = RuntimeApiClient(base_url=f"http://{args.host}:{port}", timeout_seconds=4.0).vehicle_status()
    except (RuntimeApiError, OSError, ValueError):
        return None
    latest = vehicle.get("latest") if isinstance(vehicle, dict) else None
    clock = ((latest or {}).get("command_transport") or {}).get("px4_clock")
    if not isinstance(clock, dict) or not clock.get("enabled") or clock.get("source") != "unsynchronized":
        return None
    return Finding(
        "III_PX4_CLOCK_UNSYNCHRONIZED",
        f"{clock.get('detail')}: dates of logs recorded since PX4 lost its time are off by as much",
        severity="info",
    )


def _pi_unavailable(args: argparse.Namespace, exc: Exception) -> CommandResult:
    return _result(
        Outcome.FAILED, "III_PX4_LOG_PI_UNAVAILABLE",
        f"PX4's logs could not be read through {args.host}.", args=args,
        findings=(Finding("III_PX4_LOG_PI_UNAVAILABLE", str(exc)),),
        next_actions=(NextAction(("iii", "px4", "inspect", "--host", args.host),
                                 "Check the Pi's link to PX4."),),
    )


# ------------------------------------------------------------ staged logs


@dataclass(frozen=True)
class StagedLog:
    """A log in the Pi's flight data tree: <profile>/px4-logs/<date>/<name>.ulg."""

    path: str
    size: int
    modified: float

    @property
    def profile(self) -> str:
        return self.path.split("/", 1)[0]

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def staging(self) -> bool:
        return self.path.endswith(".part")

    @property
    def when(self) -> datetime | None:
        return _name_date(self.name)


def _flight_data():
    from . import flight_data  # flight_data imports this module

    return flight_data


def read_staged(args: argparse.Namespace) -> list[StagedLog]:
    """The logs staged in the Pi's flight data tree, oldest first."""
    root = _flight_data().REMOTE_ROOT
    remote = (f"find {shlex.quote(root)} -mindepth 4 -path '*/px4-logs/*' "
              r"\( -name '*.ulg' -o -name '*.ulg.part' \) -printf '%P\t%s\t%T@\n' 2>/dev/null; true")
    try:
        completed = subprocess.run(_ssh(args, remote), capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise PiError(f"reading the staged logs on {args.host} timed out") from exc
    if completed.returncode:
        raise PiError(f"reading the staged logs on {args.host} failed: "
                      f"{_clean_stderr(completed.stderr) or f'ssh exited {completed.returncode}'}")
    logs = []
    for line in completed.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].split("/")[1:2] == [LOG_DIRECTORY]:
            logs.append(StagedLog(parts[0], int(parts[1]), float(parts[2])))
    return sorted(logs, key=lambda log: (log.when or datetime.min.replace(tzinfo=timezone.utc), log.path))


def _here(log: StagedLog, root: Path | None) -> Path | None:
    if root is None:
        return None
    path = root / log.path
    return path if path.is_file() and path.stat().st_size == log.size else None


def list_logs(args: argparse.Namespace) -> CommandResult:
    root = _flight_data().local_root(args)
    try:
        logs = read_staged(args)
    except PiError as exc:
        return _pi_unavailable(args, exc)
    finished = [log for log in logs if not log.staging]
    profiles = sorted({log.profile for log in logs})
    rows = [["LOG (UTC)", *(["PROFILE"] if len(profiles) > 1 else []), "SIZE", "ON THIS COMPUTER"]]
    missing: list[StagedLog] = []
    for log in logs:
        here = _here(log, root)
        if here is None and not log.staging:
            missing.append(log)
        rows.append([
            log.name.removesuffix(".part").removesuffix(".ulg"), *([log.profile] if len(profiles) > 1 else []),
            _mb(log.size), "staging now" if log.staging else ("yes" if here else "-"),
        ])
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]) - 1)]
    lines = [("  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[-1]).rstrip()
             for row in rows] if logs else ["No PX4 log is staged on the Pi yet."]
    actions: list[NextAction] = []
    if missing:
        lines += ["", f"{len(missing)} log{'s' if len(missing) != 1 else ''} ({_mb(sum(l.size for l in missing))}) "
                      "not on this computer yet."]
        actions.append(NextAction(("iii", "px4", "log", "pull", "--host", args.host),
                                  "Pull every staged log not on this computer yet."))
    lines.append("The Runtime API on the Pi stages each PX4 log at disarm, and older ones while disarmed.")
    where = _shown_path(root) if root else "(no workspace here: give --dest)"
    summary = (f"{len(finished)} PX4 log{'s' if len(finished) != 1 else ''} staged on {args.host}"
               + (f" ({', '.join(profiles)}, {_mb(sum(l.size for l in finished))})" if profiles else "")
               + f"; {len(finished) - len(missing)} already in {where}.")
    note = px4_clock_note(args)
    return _result(
        Outcome.SUCCESS, "III_PX4_LOG_LIST", summary, args=args, display="\n".join(lines),
        findings=(note,) if note else (), next_actions=actions,
        terminal="Every staged log is already on this computer.",
        payload={
            "destination": str(root) if root else None,
            "logs": [{"path": log.path, "size": log.size, "staging": log.staging,
                      "local": (lambda p: str(p) if p else None)(_here(log, root))} for log in logs],
        },
    )


_STAGED_PATH = re.compile(r"^[A-Za-z0-9_-]+/px4-logs/(\d{4}-\d{2}-\d{2}|undated)/[A-Za-z0-9_.-]+\.ulg$")


def delete_staged(args: argparse.Namespace, paths: Sequence[str]) -> list[str]:
    """Delete finished staged logs on the Pi (paths below flight-data/); the deleted ones."""
    paths = [path for path in paths if _STAGED_PATH.match(path)]
    if not paths:
        return []
    root = _flight_data().REMOTE_ROOT
    targets = " ".join(shlex.quote(f"{root}/{path}") for path in paths)
    folders = " ".join(sorted({shlex.quote(f"{root}/{path.rsplit('/', 1)[0]}") for path in paths}))
    remote = f"rm -f -- {targets} && rmdir --ignore-fail-on-non-empty -- {folders}"
    completed = subprocess.run(_ssh(args, remote), capture_output=True, text=True, timeout=60)
    if completed.returncode:
        raise PiError(f"deleting staged logs on {args.host} failed: {_clean_stderr(completed.stderr)}")
    return list(paths)


def _since(value: str) -> datetime:
    since = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return since if since.tzinfo else since.replace(tzinfo=timezone.utc)


def copy_staged(args: argparse.Namespace, log: StagedLog, target: Path, on_bytes: Callable[[int], None]) -> None:
    flight_data = _flight_data()
    try:
        flight_data.rsync(f"{args.user}@{args.host}", f"{flight_data.REMOTE_ROOT}/{log.path}", target, on_bytes)
    except flight_data.CopyError as exc:
        raise PiError(str(exc)) from None


def pull_logs(args: argparse.Namespace, *, clock: Callable[[], float] = time.monotonic) -> CommandResult:
    root = _flight_data().local_root(args)
    if root is None:
        return _result(
            Outcome.USAGE_ERROR, "III_PX4_LOG_NO_WORKSPACE", "No III workspace found for flight-data/.", args=args,
            findings=(Finding("III_PX4_LOG_NO_WORKSPACE", "run the command inside the workspace, or give --dest"),),
            next_actions=(NextAction(("iii", "px4", "log", "pull", "--help"), "See the options."),),
        )
    progress = Progress(getattr(args, "_iii_progress_stream", None), clock=clock)
    try:
        logs = [log for log in read_staged(args) if not log.staging]
    except PiError as exc:
        return _pi_unavailable(args, exc)
    notes: list[str] = []
    if getattr(args, "name", None):
        wanted = set(args.name)
        known = {log.path for log in logs} | {log.name.removesuffix(".ulg") for log in logs} | {log.name for log in logs}
        notes = [f"no staged log named {name}" for name in args.name if name not in known]
        logs = [log for log in logs if {log.path, log.name, log.name.removesuffix(".ulg")} & wanted]
    if args.since:
        since = _since(args.since)
        logs = [log for log in logs if log.when is not None and log.when >= since]
    if args.latest:
        logs = logs[-1:]
    to_pull = [log for log in logs if args.repull or _here(log, root) is None]
    skipped = [log for log in logs if log not in to_pull]
    shown = _shown_path(root)
    if not to_pull:
        summary = (f"Nothing to pull: the {len(skipped)} selected logs are already in {shown}."
                   if skipped else "No staged PX4 log matches the selection.")
        return _result(Outcome.WARNING if notes else Outcome.SUCCESS, "III_PX4_LOG_UP_TO_DATE", summary, args=args,
                       findings=[Finding("III_PX4_LOG_NOT_FOUND", note, severity="warning") for note in notes],
                       terminal="Use --repull to copy a log again.",
                       payload={"pulled": [], "skipped": [log.path for log in skipped]})

    total = sum(log.size for log in to_pull)
    progress.line(f"Pulling {len(to_pull)} log{'s' if len(to_pull) != 1 else ''} ({_mb(total)}) from "
                  f"{args.host} into {shown}" + (f"; {len(skipped)} already there" if skipped else "") + ".")
    started = clock()
    pulled: list[tuple[StagedLog, Path]] = []
    failed: list[tuple[StagedLog, str]] = []
    width = len(str(len(to_pull)))
    try:
        for index, log in enumerate(to_pull, start=1):
            prefix = f"  [{index:>{width}}/{len(to_pull)}] {log.profile}/{log.name}"
            target = root / log.path
            partial = target.with_name(target.name + ".part")
            began = clock()
            try:
                copy_staged(args, log, partial, lambda done, log=log, prefix=prefix, began=began: progress.update(
                    _stage_line(prefix, "Pi → here", done, log.size, began, clock())))
                if partial.stat().st_size != log.size:
                    raise PiError("the copy does not match the Pi's size")
                partial.replace(target)
            except (PiError, OSError) as exc:
                partial.unlink(missing_ok=True)
                failed.append((log, str(exc)))
                progress.line(f"{prefix}  FAILED: {exc}")
                continue
            pulled.append((log, target))
            progress.line(f"{prefix}  {_mb(log.size):>9} in {_duration(clock() - began)}")
    except KeyboardInterrupt:
        progress.line("  Interrupted; the log in progress was discarded.")
        return _result(
            Outcome.INTERRUPTED, "III_PX4_LOG_PULL_INTERRUPTED",
            f"Pulled {len(pulled)} of {len(to_pull)} logs before the interruption.", args=args,
            next_actions=(NextAction(("iii", "px4", "log", "pull", "--host", args.host),
                                     "Pull the remaining logs; finished ones are skipped."),),
            payload={"pulled": [str(p) for _, p in pulled]},
        )
    summary = (f"Pulled {len(pulled)} log{'s' if len(pulled) != 1 else ''} ({_mb(sum(l.size for l, _ in pulled))}) "
               f"into {shown} in {_duration(clock() - started)}"
               + (f"; {len(skipped)} were already there" if skipped else "") + ".")
    findings = [Finding("III_PX4_LOG_NOT_FOUND", note, severity="warning") for note in notes]
    findings += [Finding("III_PX4_LOG_PULL_FAILED", f"{log.path}: {why}") for log, why in failed]
    if failed and pulled:
        outcome, code = Outcome.PARTIAL, "III_PX4_LOG_PULL_PARTIAL"
    elif failed:
        outcome, code, summary = Outcome.FAILED, "III_PX4_LOG_PULL_FAILED", f"No log was pulled from {args.host}."
    else:
        outcome, code = (Outcome.WARNING if notes else Outcome.SUCCESS), "III_PX4_LOG_PULLED"
    return _result(
        outcome, code, summary, args=args, findings=findings,
        next_actions=(NextAction(("iii", "px4", "log", "pull", "--host", args.host),
                                 "Retry; logs already pulled are skipped."),) if failed else (),
        terminal="The logs are on this computer; the Pi keeps its copies.",
        payload={"destination": str(root), "pulled": [str(p) for _, p in pulled],
                 "skipped": [log.path for log in skipped],
                 "failed": [{"path": log.path, "error": why} for log, why in failed]},
    )


def _shown_path(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd())) + "/"
    except ValueError:
        return str(path) + "/"


def initialize(subparsers: Any) -> None:
    log_parser = subparsers.add_parser(
        "log", help="PX4 flight logs, staged on the Pi by the runtime: list them and pull them here"
    )
    log_commands = log_parser.add_subparsers(dest="px4_log_command")

    def common(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--host", default="iii.local", help="the aircraft's Pi (default: iii.local)")
        parser.add_argument("--user", default="iii")

    def mirror(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--dest", default=None,
                            help="the flight data mirror (default: flight-data/ in the workspace)")

    def selection(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--latest", action="store_true", help="only the newest log")
        parser.add_argument("--since", help="only logs from this UTC date or time on (YYYY-MM-DD)")
        parser.add_argument("--repull", action="store_true", help="copy selected logs again even if already here")

    list_parser = log_commands.add_parser(
        "list", help="the logs staged on the Pi and which are already on this computer"
    )
    common(list_parser)
    mirror(list_parser)
    list_parser.set_defaults(func=list_logs, _iii_mutating=False)

    pull_parser = log_commands.add_parser(
        "pull", help="copy staged logs to the same path under flight-data/ here (default: every one not here yet)",
    )
    common(pull_parser)
    mirror(pull_parser)
    selection(pull_parser)
    pull_parser.add_argument("--name", action="append", help="a staged log by name (as 'list' shows it) or path (repeatable)")
    pull_parser.set_defaults(func=pull_logs, _iii_mutating=False)
