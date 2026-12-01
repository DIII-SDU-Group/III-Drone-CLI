"""``iii px4 log``: list PX4 flight logs and pull them through the aircraft's Pi.

PX4 sends its logs over the Pi's Ethernet MAVLink link far faster than over
the telemetry radio (about 850 kB/s measured, against a few kB/s), and the Pi
passes them on over Wi-Fi, so no USB cable is needed. A short helper runs on
the Pi with the workspace's Python: it shares the Runtime API's MAVSDK server
(gRPC port 50051) when that runs, so the API keeps its PX4 link, and starts its
own server on the MAVLink port otherwise. It downloads one log into a staging
directory on the Pi; this computer then copies it over SSH, verifies size and
SHA-256, and removes the staged copy.

Pulled logs go to ``px4-logs/`` in the workspace (untracked). A log counts as
already pulled when a ``.ulg`` file there has exactly its size and, when the
file name carries a date (``2026-11-30_17-03-28Z.ulg`` from this command or
QGroundControl's ``log_27_2026-11-30-11-24-16.ulg``), a date within a day.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time
from typing import Any, Callable, Iterator, Sequence, TextIO

from . import vehicle_gate
from .runtime_api_client import RuntimeApiClient, RuntimeApiError
from .result import CommandResult, Finding, NextAction, Outcome


PI_PYTHON = "/home/iii/ws/.venv/bin/python"
PI_STAGING = "/home/iii/.cache/iii/px4-log-pull"
LOG_DIRECTORY = "px4-logs"
# Measured on 2026-12-01, for estimates only: PX4 -> Pi at about 850 kB/s
# (29.7 MB in 34 s), plus a fixed 3 s per log for SSH, the helper and MAVSDK.
EXPECTED_RATE_BPS = 850_000.0
PER_LOG_OVERHEAD_S = 3.0


def _estimate(entries: Sequence["LogEntry"]) -> float:
    return sum(entry.size for entry in entries) / EXPECTED_RATE_BPS + PER_LOG_OVERHEAD_S * len(entries)
SSH_OPTIONS = (
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=3",
)
COPY_CHUNK = 256 * 1024
NOISE = ("warning: setlocale:", "FutureWarning", "mavsdk-grpc", "import mavsdk_grpc",
         "pin 'mavsdk<4'", "migration.html", "from mavsdk import", "native MAVSDK binding")

# Runs on the Pi: ``python - list`` or ``python - pull <id> <staging dir>``.
# Prints one JSON event per line.
PI_HELPER = r'''
import asyncio, hashlib, json, os, socket, sys, time, warnings
warnings.filterwarnings("ignore")

SERVER_PORT = 50051

def emit(**event):
    print(json.dumps(event), flush=True)

def shared_server():
    try:
        with socket.create_connection(("127.0.0.1", SERVER_PORT), timeout=1):
            return True
    except OSError:
        return False

async def connect():
    from mavsdk import System
    if shared_server():
        drone = System(mavsdk_server_address="127.0.0.1", port=SERVER_PORT)
        await drone.connect()
        return drone, True
    drone = System(port=50061)
    await drone.connect(system_address="udpin://0.0.0.0:14540")
    async def connected():
        async for state in drone.core.connection_state():
            if state.is_connected:
                return
    await asyncio.wait_for(connected(), 15)
    return drone, False

async def main():
    mode = sys.argv[1]
    drone, shared = await connect()
    entries = await asyncio.wait_for(drone.log_files.get_entries(), 30)
    if mode == "list":
        emit(event="entries", shared=shared,
             entries=[{"id": e.id, "date": e.date, "size": e.size_bytes} for e in entries])
        return
    wanted, staging = int(sys.argv[2]), sys.argv[3]
    entry = next((e for e in entries if e.id == wanted), None)
    if entry is None:
        emit(event="error", message=f"PX4 has no log {wanted}")
        sys.exit(3)
    os.makedirs(staging, exist_ok=True)
    path = os.path.join(staging, f"log_{entry.id}.ulg")
    emit(event="start", id=entry.id, size=entry.size_bytes, shared=shared)
    last = 0.0
    async for progress in drone.log_files.download_log_file(entry, path):
        now = time.monotonic()
        if now - last >= 0.25 or progress.progress >= 1.0:
            emit(event="progress", fraction=progress.progress)
            last = now
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    emit(event="pulled", id=entry.id, path=path, size=os.path.getsize(path),
         sha256=digest.hexdigest())

try:
    asyncio.run(main())
except SystemExit:
    raise
except BaseException as exc:
    emit(event="error", message=f"{type(exc).__name__}: {exc}")
    sys.exit(2)
'''


@dataclass(frozen=True)
class LogEntry:
    id: int
    date: str
    size: int

    @property
    def when(self) -> datetime | None:
        try:
            value = datetime.fromisoformat(self.date.replace("Z", "+00:00"))
        except ValueError:
            return None
        return None if value.year < 2000 else value.astimezone(timezone.utc)

    @property
    def file_name(self) -> str:
        when = self.when
        if when is None:
            return f"log_id{self.id}_{self.size}.ulg"
        return when.strftime("%Y-%m-%d_%H-%M-%SZ") + ".ulg"

    @property
    def label(self) -> str:
        when = self.when
        return when.strftime("%Y-%m-%d %H:%M:%S") if when else f"(no date, id {self.id})"


class PiError(RuntimeError):
    """The Pi-side helper or copy failed."""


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


def local_logs(directory: Path) -> list[tuple[Path, int, datetime | None]]:
    if not directory.is_dir():
        return []
    return [
        (path, path.stat().st_size, _name_date(path.name))
        for path in sorted(directory.glob("*.ulg"))
        if path.is_file()
    ]


def already_pulled(entry: LogEntry, local: Sequence[tuple[Path, int, datetime | None]]) -> Path | None:
    for path, size, when in local:
        if size != entry.size:
            continue
        if when is None or entry.when is None or abs(when - entry.when) <= timedelta(days=1):
            return path
    return None


# ------------------------------------------------------------------ the Pi


def _ssh(args: argparse.Namespace, remote: str) -> list[str]:
    return ["ssh", "-T", *SSH_OPTIONS, f"{args.user}@{args.host}", remote]


def _clean_stderr(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if line.strip() and not any(n in line for n in NOISE)
    )


def run_helper(args: argparse.Namespace, helper_args: Sequence[str]) -> Iterator[dict[str, Any]]:
    """Run the Pi helper and yield its JSON events as they arrive."""
    remote = f"{PI_PYTHON} -u - " + shlex.join(list(helper_args))
    process = subprocess.Popen(
        _ssh(args, remote),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    errors: list[str] = []
    reader = threading.Thread(target=lambda: errors.append(process.stderr.read()), daemon=True)
    reader.start()
    try:
        process.stdin.write(PI_HELPER)
        process.stdin.close()
        for line in process.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                yield event
        returncode = process.wait()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    reader.join(timeout=5)
    if returncode:
        detail = _clean_stderr("".join(errors))
        raise PiError(
            f"the helper on {args.host} exited with status {returncode}"
            + (f": {detail.splitlines()[-1]}" if detail else "")
        )


def copy_from_pi(
    args: argparse.Namespace, remote_path: str, destination: Path, on_bytes: Callable[[int], None]
) -> str:
    """Copy a staged log to ``destination``; return its SHA-256."""
    process = subprocess.Popen(
        _ssh(args, "cat -- " + shlex.quote(remote_path)),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    digest = hashlib.sha256()
    copied = 0
    try:
        with destination.open("wb") as output:
            while True:
                chunk = process.stdout.read(COPY_CHUNK)
                if not chunk:
                    break
                output.write(chunk)
                digest.update(chunk)
                copied += len(chunk)
                on_bytes(copied)
        stderr = process.stderr.read().decode("utf-8", errors="replace")
        if process.wait():
            raise PiError(f"copying {remote_path} failed: {_clean_stderr(stderr) or 'ssh error'}")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    return digest.hexdigest()


def remove_on_pi(args: argparse.Namespace, remote_path: str) -> None:
    subprocess.run(_ssh(args, "rm -f -- " + shlex.quote(remote_path)),
                   capture_output=True, timeout=30, check=False)


def fetch_entries(args: argparse.Namespace) -> list[LogEntry]:
    for event in run_helper(args, ["list"]):
        if event.get("event") == "entries":
            return sorted(
                (LogEntry(int(e["id"]), str(e["date"]), int(e["size"])) for e in event["entries"]),
                key=lambda entry: entry.id,
            )
        if event.get("event") == "error":
            raise PiError(str(event.get("message")))
    raise PiError(f"the helper on {args.host} returned no log list")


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


def _destination(args: argparse.Namespace) -> Path | None:
    if args.dest:
        return Path(args.dest).expanduser().resolve()
    root = workspace_root(getattr(args, "_iii_environment", None))
    return None if root is None else root / LOG_DIRECTORY


def _pi_unavailable(args: argparse.Namespace, exc: Exception) -> CommandResult:
    return _result(
        Outcome.FAILED, "III_PX4_LOG_PI_UNAVAILABLE",
        f"PX4's logs could not be read through {args.host}.", args=args,
        findings=(Finding("III_PX4_LOG_PI_UNAVAILABLE", str(exc)),),
        next_actions=(NextAction(("iii", "px4", "inspect", "--host", args.host),
                                 "Check the Pi's link to PX4."),),
    )


def _no_destination(args: argparse.Namespace) -> CommandResult:
    return _result(
        Outcome.USAGE_ERROR, "III_PX4_LOG_NO_WORKSPACE",
        "No III workspace found for px4-logs/.", args=args,
        findings=(Finding("III_PX4_LOG_NO_WORKSPACE",
                          "run the command inside the workspace, or give --dest"),),
        next_actions=(NextAction(("iii", "px4", "log", args.px4_log_command, "--help"),
                                 "See the options."),),
    )


def list_logs(args: argparse.Namespace) -> CommandResult:
    destination = _destination(args)
    try:
        entries = fetch_entries(args)
    except PiError as exc:
        return _pi_unavailable(args, exc)
    local = local_logs(destination) if destination else []
    rows = [f"  {'id':>4}  {'date (UTC)':<19}  {'size':>9}  on this computer"]
    missing: list[LogEntry] = []
    for entry in sorted(entries, key=_chronological):
        present = already_pulled(entry, local)
        if present is None:
            missing.append(entry)
        rows.append(
            f"  {entry.id:>4}  {entry.label:<19}  {_mb(entry.size):>9}  "
            + (present.name if present else "-")
        )
    total = sum(entry.size for entry in entries)
    missing_size = sum(entry.size for entry in missing)
    where = _shown_path(destination) if destination else "(no workspace: --dest not given)"
    display = "\n".join(rows)
    summary = (
        f"PX4 on {args.host} has {len(entries)} logs ({_mb(total)}); "
        f"{len(entries) - len(missing)} are already in {where}."
    )
    actions: list[NextAction] = []
    if missing:
        display += (
            f"\n\n{len(missing)} logs ({_mb(missing_size)}) are not on this computer yet; "
            f"pulling them takes about {_duration(_estimate(missing))}."
        )
        actions.append(NextAction(("iii", "px4", "log", "pull", "--host", args.host),
                                  "Pull every log that is not on this computer yet."))
    note = px4_clock_note(args)
    return _result(
        Outcome.SUCCESS, "III_PX4_LOG_LIST", summary, args=args, display=display,
        findings=(note,) if note else (),
        next_actions=actions, terminal="Every log on PX4 is already on this computer.",
        payload={
            "destination": str(destination) if destination else None,
            "entries": [
                {"id": e.id, "date": e.date, "size": e.size,
                 "local": (lambda p: str(p) if p else None)(already_pulled(e, local))}
                for e in entries
            ],
        },
    )


def _selection(args: argparse.Namespace, entries: list[LogEntry],
               local: list[tuple[Path, int, datetime | None]]) -> tuple[list[LogEntry], list[tuple[LogEntry, Path]], list[str]]:
    problems: list[str] = []
    chosen = list(entries)
    if args.id:
        known = {entry.id for entry in entries}
        problems.extend(f"PX4 has no log {wanted}" for wanted in args.id if wanted not in known)
        chosen = [entry for entry in entries if entry.id in set(args.id)]
    if args.since:
        since = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc) if "T" not in args.since \
            else datetime.fromisoformat(args.since.replace("Z", "+00:00"))
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        chosen = [entry for entry in chosen if entry.when is not None and entry.when >= since]
    # PX4 reuses ids, so they are not in date order; pull oldest first.
    chosen.sort(key=_chronological)
    if args.latest:
        chosen = chosen[-1:]
    to_pull: list[LogEntry] = []
    skipped: list[tuple[LogEntry, Path]] = []
    for entry in chosen:
        present = already_pulled(entry, local)
        if present is not None and not args.repull:
            skipped.append((entry, present))
        else:
            to_pull.append(entry)
    return to_pull, skipped, problems


def _chronological(entry: LogEntry) -> tuple[int, datetime, int]:
    when = entry.when
    return (0, datetime.min.replace(tzinfo=timezone.utc), entry.id) if when is None else (1, when, entry.id)


def _pull_one(args: argparse.Namespace, entry: LogEntry, destination: Path, prefix: str,
              progress: Progress, clock: Callable[[], float]) -> tuple[Path, float]:
    started = clock()
    staged: dict[str, Any] = {}
    stage_started = clock()
    progress.update(_stage_line(prefix, "PX4 → Pi", 0, entry.size, stage_started, clock()), force=True)
    for event in run_helper(args, ["pull", str(entry.id), PI_STAGING]):
        kind = event.get("event")
        if kind == "progress":
            done = float(event.get("fraction", 0.0)) * entry.size
            progress.update(_stage_line(prefix, "PX4 → Pi", done, entry.size, stage_started, clock()))
        elif kind == "pulled":
            staged = event
        elif kind == "error":
            raise PiError(str(event.get("message")))
    if not staged:
        raise PiError(f"the Pi reported no finished download of log {entry.id}")
    remote_path = str(staged["path"])
    size = int(staged["size"])
    target = destination / entry.file_name
    partial = target.with_name(target.name + ".part")
    try:
        copy_started = clock()
        digest = copy_from_pi(
            args, remote_path, partial,
            lambda copied: progress.update(_stage_line(prefix, "Pi → here", copied, size, copy_started, clock())),
        )
        if partial.stat().st_size != size or digest != staged.get("sha256"):
            raise PiError(f"log {entry.id} arrived damaged (size or SHA-256 differs from the Pi's copy)")
        if size != entry.size:
            raise PiError(f"log {entry.id} is {size} bytes, PX4 listed {entry.size}")
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
        remove_on_pi(args, remote_path)
    return target, clock() - started


def pull_logs(args: argparse.Namespace, *, clock: Callable[[], float] = time.monotonic) -> CommandResult:
    destination = _destination(args)
    if destination is None:
        return _no_destination(args)
    progress = Progress(getattr(args, "_iii_progress_stream", None), clock=clock)

    gate = vehicle_gate.evaluate(args.host, args.user, force=args.force, ssh_options=SSH_OPTIONS)
    if not gate.allowed:
        return vehicle_gate.rejection("iii px4 log pull", gate, target=args.host)

    try:
        entries = fetch_entries(args)
    except PiError as exc:
        return _pi_unavailable(args, exc)
    destination.mkdir(parents=True, exist_ok=True)
    to_pull, skipped, problems = _selection(args, entries, local_logs(destination))
    findings = [Finding("III_PX4_LOG_NOT_FOUND", problem, severity="warning") for problem in problems]
    shown = _shown_path(destination)

    if not to_pull:
        summary = (
            f"Nothing to pull: the {len(skipped)} selected logs are already in {shown}."
            if skipped else "No PX4 log matches the selection."
        )
        return _result(Outcome.WARNING if problems else Outcome.SUCCESS, "III_PX4_LOG_UP_TO_DATE",
                       summary, args=args, findings=findings,
                       terminal="Use --repull to fetch a log again.",
                       payload={"pulled": [], "skipped": [str(p) for _, p in skipped]})

    total = sum(entry.size for entry in to_pull)
    progress.line(
        f"Pulling {len(to_pull)} log{'s' if len(to_pull) != 1 else ''} ({_mb(total)}) from PX4 "
        f"through {args.host} into {shown}"
        + (f"; {len(skipped)} already there" if skipped else "")
        + f". About {_duration(_estimate(to_pull))}."
    )
    started = clock()
    pulled: list[tuple[LogEntry, Path, float]] = []
    failed: list[tuple[LogEntry, str]] = []
    width = len(str(len(to_pull)))
    try:
        for index, entry in enumerate(to_pull, start=1):
            prefix = f"  [{index:>{width}}/{len(to_pull)}] {entry.label}"
            try:
                path, seconds = _pull_one(args, entry, destination, prefix, progress, clock)
            except (PiError, OSError) as exc:
                failed.append((entry, str(exc)))
                progress.line(f"{prefix}  FAILED: {exc}")
                continue
            pulled.append((entry, path, seconds))
            progress.line(
                f"{prefix}  {_mb(entry.size):>9} in {_duration(seconds)} "
                f"({entry.size / max(seconds, 0.001) / 1e3:.0f} kB/s) → {path.name}"
            )
    except KeyboardInterrupt:
        progress.line("  Interrupted; the log in progress was discarded.")
        return _result(
            Outcome.INTERRUPTED, "III_PX4_LOG_PULL_INTERRUPTED",
            f"Pulled {len(pulled)} of {len(to_pull)} logs before the interruption.", args=args,
            next_actions=(NextAction(("iii", "px4", "log", "pull", "--host", args.host),
                                     "Pull the remaining logs; finished ones are skipped."),),
            payload={"pulled": [str(p) for _, p, _ in pulled]},
        )

    elapsed = clock() - started
    pulled_size = sum(entry.size for entry, _, _ in pulled)
    summary = (
        f"Pulled {len(pulled)} log{'s' if len(pulled) != 1 else ''} ({_mb(pulled_size)}) into "
        f"{shown} in {_duration(elapsed)}"
        + (f"; {len(skipped)} were already there" if skipped else "")
        + "."
    )
    findings += [Finding("III_PX4_LOG_PULL_FAILED", f"log {e.id} ({e.label}): {why}") for e, why in failed]
    if failed and pulled:
        outcome, code = Outcome.PARTIAL, "III_PX4_LOG_PULL_PARTIAL"
    elif failed:
        outcome, code = Outcome.FAILED, "III_PX4_LOG_PULL_FAILED"
        summary = f"No log was pulled from {args.host}."
    else:
        outcome, code = (Outcome.WARNING if problems else Outcome.SUCCESS), "III_PX4_LOG_PULLED"
    actions = ()
    if failed:
        actions = (NextAction(("iii", "px4", "log", "pull", "--host", args.host),
                              "Retry; logs already pulled are skipped."),)
    return _result(
        outcome, code, summary, args=args, findings=findings, next_actions=actions,
        terminal="The logs are on this computer and their staged copies were removed from the Pi.",
        payload={
            "destination": str(destination),
            "pulled": [{"id": e.id, "date": e.date, "size": e.size, "path": str(p)} for e, p, _ in pulled],
            "skipped": [{"id": e.id, "path": str(p)} for e, p in skipped],
            "failed": [{"id": e.id, "error": why} for e, why in failed],
        },
    )


def _shown_path(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd())) + "/"
    except ValueError:
        return str(path) + "/"


def initialize(subparsers: Any) -> None:
    log_parser = subparsers.add_parser(
        "log", help="list PX4 flight logs and pull them through the aircraft's Pi"
    )
    log_commands = log_parser.add_subparsers(dest="px4_log_command")

    def common(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--host", default="iii.local", help="the aircraft's Pi (default: iii.local)")
        parser.add_argument("--user", default="iii")
        parser.add_argument("--dest", default=None,
                            help="directory for the logs (default: px4-logs/ in the workspace)")

    list_parser = log_commands.add_parser(
        "list", help="list PX4's logs and which are already on this computer"
    )
    common(list_parser)
    list_parser.set_defaults(func=list_logs, _iii_mutating=False)

    pull_parser = log_commands.add_parser(
        "pull",
        help="copy PX4's logs to px4-logs/ (default: every log not pulled yet)",
    )
    common(pull_parser)
    pull_parser.add_argument("--latest", action="store_true", help="only the newest log")
    pull_parser.add_argument("--id", type=int, action="append", help="a log id from 'list' (repeatable)")
    pull_parser.add_argument("--since", help="only logs from this UTC date on (YYYY-MM-DD)")
    pull_parser.add_argument("--repull", action="store_true",
                             help="fetch selected logs again even if already on this computer")
    pull_parser.add_argument(
        "--force", action="store_true",
        help="pull although the aircraft's disarmed and landed state cannot be read "
             "(never while it is armed or flying)",
    )
    pull_parser.set_defaults(func=pull_logs, _iii_mutating=False)
