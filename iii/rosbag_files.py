"""``iii rosbag list|info|pull``: the runtime host's recordings, seen from here.

Recordings live on the runtime host (the aircraft's Pi) under
``/home/iii/ws/runtime_logs/rosbags``, one directory per run, named after the
mission and its start time (``opti_track_hover_20261201_132302``). A finished
recording has ``metadata.yaml`` (rosbag2 writes it when the recording closes)
and its ``.mcap`` files; one without it is still recording, or was cut off.

``list`` and ``info`` read the recordings and their metadata with a short
Python helper on the host; ``pull`` copies finished recordings into
``rosbags/`` in the workspace (untracked) with rsync, shows progress, and keeps
a copy only when every file matches the host's size. A recording counts as
pulled when a directory of the same name here holds the same files with the
same sizes. From a ground computer the host is reached over SSH; on the host
itself (or in the devcontainer) the commands read the local directory.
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
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Sequence

from .px4_log import SSH_OPTIONS, Progress, _bar, _duration, _mb, workspace_root
from .result import CommandResult, Finding, NextAction, Outcome

ROSBAG_ROOT = "/home/iii/ws/runtime_logs/rosbags"
LOCAL_DIRECTORY = "rosbags"
# A recording without metadata.yaml that changed this recently is taken to be
# still recording; an older one was cut off (power loss, crash).
ACTIVE_WITHIN_S = 120.0

# Prints one JSON document describing the recordings under argv[1]; with
# argv[2] = name, also the per-topic message counts of that recording.
HOST_HELPER = r'''
import json, os, sys, time
root = sys.argv[1]
detail = sys.argv[2] if len(sys.argv) > 2 else ""
try:
    import yaml
except ImportError:
    yaml = None
recordings = []
names = sorted(os.listdir(root)) if os.path.isdir(root) else []
for name in names:
    path = os.path.join(root, name)
    if not os.path.isdir(path) or (detail and name != detail):
        continue
    files = []
    newest = 0.0
    for entry in sorted(os.listdir(path)):
        full = os.path.join(path, entry)
        if os.path.isfile(full):
            stat = os.stat(full)
            files.append([entry, stat.st_size])
            newest = max(newest, stat.st_mtime)
    record = {"name": name, "files": files, "size": sum(size for _, size in files),
              "modified": newest or os.stat(path).st_mtime, "finished": False}
    metadata = os.path.join(path, "metadata.yaml")
    if os.path.isfile(metadata) and yaml is not None:
        try:
            info = (yaml.safe_load(open(metadata)) or {}).get("rosbag2_bagfile_information", {})
            record["finished"] = True
            record["start_ns"] = int((info.get("starting_time") or {}).get("nanoseconds_since_epoch", 0))
            record["duration_ns"] = int((info.get("duration") or {}).get("nanoseconds", 0))
            record["messages"] = int(info.get("message_count", 0))
            topics = info.get("topics_with_message_count") or []
            record["topic_count"] = len(topics)
            if detail:
                record["topics"] = sorted(
                    ([t["topic_metadata"]["name"], t["topic_metadata"]["type"], int(t.get("message_count", 0))]
                     for t in topics), key=lambda row: row[0])
        except Exception as exc:
            record["metadata_error"] = str(exc)
    recordings.append(record)
print(json.dumps({"root": root, "now": time.time(), "recordings": recordings}))
'''


@dataclass(frozen=True)
class Recording:
    name: str
    files: tuple[tuple[str, int], ...]
    size: int
    modified: float
    finished: bool
    start_ns: int = 0
    duration_ns: int = 0
    messages: int = 0
    topic_count: int = 0
    topics: tuple[tuple[str, str, int], ...] = ()

    @staticmethod
    def from_json(value: dict[str, Any]) -> "Recording":
        return Recording(
            name=str(value["name"]),
            files=tuple((str(name), int(size)) for name, size in value.get("files", [])),
            size=int(value.get("size", 0)),
            modified=float(value.get("modified", 0.0)),
            finished=bool(value.get("finished")),
            start_ns=int(value.get("start_ns", 0)),
            duration_ns=int(value.get("duration_ns", 0)),
            messages=int(value.get("messages", 0)),
            topic_count=int(value.get("topic_count", 0)),
            topics=tuple((str(t[0]), str(t[1]), int(t[2])) for t in value.get("topics", [])),
        )

    @property
    def started(self) -> datetime | None:
        if self.start_ns:
            return datetime.fromtimestamp(self.start_ns / 1e9, timezone.utc)
        # Names end in the start time: <mission>_YYYYMMDD_HHMMSS (host local time).
        match = re.search(r"_(\d{8})_(\d{6})$", self.name)
        if match:
            try:
                return datetime.strptime(match[1] + match[2], "%Y%m%d%H%M%S").astimezone(timezone.utc)
            except ValueError:
                return None
        return None

    def state(self, now: float) -> str:
        if self.finished:
            return "finished"
        return "recording" if now - self.modified < ACTIVE_WITHIN_S else "incomplete"


class HostError(RuntimeError):
    """The runtime host could not be read or copied from."""


# --------------------------------------------------------------- the host


def _environment(args: argparse.Namespace) -> dict[str, str]:
    return dict(getattr(args, "_iii_environment", None) or os.environ)


def _remote(args: argparse.Namespace) -> bool:
    """From a ground computer (the native GC install) the host is remote."""
    return bool(_environment(args).get("III_GC_INSTALL_ROOT"))


def _host(args: argparse.Namespace) -> str:
    env = _environment(args)
    return (
        getattr(args, "runtime_host", None)
        or env.get("III_SSH_HOST")
        or env.get("III_RUNTIME_HOST")
        or "iii.local"
    )


def _ssh(args: argparse.Namespace, remote: str) -> list[str]:
    return ["ssh", "-T", *SSH_OPTIONS, f"iii@{_host(args)}", remote]


def read_recordings(args: argparse.Namespace, detail: str = "") -> tuple[list[Recording], float]:
    helper_args = [ROSBAG_ROOT, *([detail] if detail else [])]
    if _remote(args):
        command = _ssh(args, "python3 - " + shlex.join(helper_args))
    else:
        command = ["python3", "-", *helper_args]
    try:
        completed = subprocess.run(command, input=HOST_HELPER, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise HostError(f"reading the recordings on {_host(args)} timed out") from exc
    for line in reversed(completed.stdout.splitlines()):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        return [Recording.from_json(r) for r in data.get("recordings", [])], float(data.get("now", time.time()))
    stderr = "\n".join(l for l in completed.stderr.splitlines() if "setlocale" not in l).strip()
    raise HostError(
        f"the recordings on {_host(args)} could not be read"
        + (f": {stderr.splitlines()[-1]}" if stderr else f" (exit status {completed.returncode})")
    )


# ----------------------------------------------------------- local copies


def destination(args: argparse.Namespace) -> Path | None:
    if getattr(args, "dest", None):
        return Path(args.dest).expanduser().resolve()
    root = workspace_root(_environment(args))
    return None if root is None else root / LOCAL_DIRECTORY


def local_copy(recording: Recording, directory: Path | None) -> Path | None:
    """The complete local copy of ``recording``, if there is one."""
    if directory is None:
        return None
    path = directory / recording.name
    if not path.is_dir():
        return None
    local = {entry.name: entry.stat().st_size for entry in path.iterdir() if entry.is_file()}
    return path if local == dict(recording.files) else None


# ------------------------------------------------------------- formatting


def _when(recording: Recording) -> str:
    started = recording.started
    return started.strftime("%Y-%m-%d %H:%M:%S") if started else "-"


def _length(recording: Recording) -> str:
    return _duration(recording.duration_ns / 1e9) if recording.finished else "-"


def _table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]) - 1)]
    return [
        ("  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[-1]).rstrip()
        for row in rows
    ]


def _shown(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd())) + "/"
    except ValueError:
        return str(path) + "/"


def _result(outcome: Outcome, code: str, summary: str, *, action: str, args: argparse.Namespace,
            display: str = "", findings: Sequence[Finding] = (), next_actions: Sequence[NextAction] = (),
            payload: dict[str, Any] | None = None, terminal: str = "Nothing was changed.") -> CommandResult:
    return CommandResult(
        command=f"iii rosbag {action}",
        outcome=outcome,
        summary=summary,
        code=code,
        target=_host(args) if _remote(args) else None,
        findings=tuple(findings),
        next_actions=tuple(next_actions),
        terminal_reason=None if next_actions else terminal,
        payload_schema="iii.rosbag-files/v1",
        payload={"display": display, **(payload or {})},
    )


def _host_unavailable(action: str, args: argparse.Namespace, exc: Exception) -> CommandResult:
    return _result(
        Outcome.FAILED, "III_ROSBAG_HOST_UNAVAILABLE",
        f"The recordings on {_host(args)} could not be read.", action=action, args=args,
        findings=(Finding("III_ROSBAG_HOST_UNAVAILABLE", str(exc)),),
        next_actions=(NextAction(("iii", "host", "inspect", "--host", _host(args)), "Check the host is reachable."),),
    )


# --------------------------------------------------------------- commands


def list_recordings(args: argparse.Namespace) -> CommandResult:
    try:
        recordings, now = read_recordings(args)
    except HostError as exc:
        return _host_unavailable("list", args, exc)
    directory = destination(args) if _remote(args) else None
    rows = [["NAME", "STARTED (UTC)", "LENGTH", "SIZE", "STATE", "ON THIS COMPUTER"]]
    missing: list[Recording] = []
    for recording in sorted(recordings, key=lambda r: (r.started or datetime.min.replace(tzinfo=timezone.utc), r.name)):
        here = local_copy(recording, directory)
        if here is None and recording.finished:
            missing.append(recording)
        rows.append([
            recording.name, _when(recording), _length(recording), _mb(recording.size),
            recording.state(now), ("yes" if here else "-") if _remote(args) else "",
        ])
    total = sum(r.size for r in recordings)
    where = _host(args) if _remote(args) else "this host"
    lines = _table(rows) if recordings else ["No recordings."]
    actions: list[NextAction] = []
    if _remote(args) and missing:
        lines += ["", f"{len(missing)} finished recording{'s' if len(missing) != 1 else ''} "
                      f"({_mb(sum(r.size for r in missing))}) not on this computer yet."]
        actions.append(NextAction(("iii", "rosbag", "pull"), "Pull every finished recording not on this computer."))
    if any(r.state(now) == "recording" for r in recordings):
        lines.append("A recording is in progress; it is pulled once it has finished.")
    if any(r.state(now) == "incomplete" for r in recordings):
        lines.append("'incomplete': no metadata.yaml and no longer growing; the recording was cut off.")
    summary = f"{len(recordings)} recording{'s' if len(recordings) != 1 else ''} on {where} ({_mb(total)})"
    if _remote(args) and directory is not None:
        summary += f"; {len(recordings) - len(missing) - sum(1 for r in recordings if not r.finished)} already in {_shown(directory)}"
    return _result(
        Outcome.SUCCESS, "III_ROSBAG_LIST", summary + ".", action="list", args=args,
        display="\n".join(lines), next_actions=actions,
        payload={"root": ROSBAG_ROOT, "recordings": [
            {"name": r.name, "size": r.size, "state": r.state(now), "started": r.started.isoformat() if r.started else None,
             "duration_s": r.duration_ns / 1e9 if r.finished else None, "messages": r.messages,
             "local": str(local_copy(r, directory)) if local_copy(r, directory) else None}
            for r in recordings
        ]},
    )


def info(args: argparse.Namespace) -> CommandResult:
    name = args.name
    try:
        recordings, now = read_recordings(args, detail=name)
    except HostError as exc:
        return _host_unavailable("info", args, exc)
    if not recordings:
        return _result(
            Outcome.REJECTED, "III_ROSBAG_NOT_FOUND", f"No recording named {name}.", action="info", args=args,
            next_actions=(NextAction(("iii", "rosbag", "list"), "See the recordings."),),
        )
    recording = recordings[0]
    lines = [
        f"State:     {recording.state(now)}",
        f"Started:   {_when(recording)} UTC",
        f"Length:    {_length(recording)}",
        f"Size:      {_mb(recording.size)} in {len(recording.files)} file{'s' if len(recording.files) != 1 else ''}",
    ]
    if recording.finished:
        lines.append(f"Messages:  {recording.messages} on {recording.topic_count} topics")
        if recording.topics:
            seconds = max(recording.duration_ns / 1e9, 1e-9)
            rows = [["TOPIC", "TYPE", "MESSAGES", "RATE"]] + [
                [topic, kind, str(count), f"{count / seconds:.1f} Hz"]
                for topic, kind, count in recording.topics
            ]
            lines += ["", *_table(rows)]
    return _result(
        Outcome.SUCCESS, "III_ROSBAG_INFO", f"Recording {recording.name}.", action="info", args=args,
        display="\n".join(lines),
        payload={"recording": {"name": recording.name, "state": recording.state(now),
                               "files": [list(f) for f in recording.files],
                               "topics": [list(t) for t in recording.topics]}},
    )


_PROGRESS = re.compile(r"^\s*([\d,]+)\s+(\d+)%\s+(\S+)\s+(\d+:\d+:\d+)")


def copy_recording(args: argparse.Namespace, recording: Recording, target: Path,
                   on_bytes: Callable[[int], None]) -> None:
    """rsync one recording into ``target`` (a staging directory), reporting bytes."""
    target.mkdir(parents=True, exist_ok=True)
    source = f"iii@{_host(args)}:{ROSBAG_ROOT}/{recording.name}/"
    command = [
        "rsync", "-a", "--partial", "--info=progress2", "--no-inc-recursive",
        "-e", "ssh " + " ".join(SSH_OPTIONS), source, str(target) + "/",
    ]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    errors: list[bytes] = []
    reader = threading.Thread(target=lambda: errors.append(process.stderr.read()), daemon=True)
    reader.start()
    buffer = b""
    try:
        while True:
            chunk = process.stdout.read1(4096) if hasattr(process.stdout, "read1") else process.stdout.read(4096)
            if not chunk:
                break
            buffer += chunk
            *parts, buffer = re.split(rb"[\r\n]", buffer)
            for part in parts:
                match = _PROGRESS.match(part.decode("utf-8", errors="replace"))
                if match:
                    on_bytes(int(match[1].replace(",", "")))
        returncode = process.wait()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    reader.join(timeout=5)
    if returncode:
        detail = b"".join(errors).decode("utf-8", errors="replace").strip().splitlines()
        detail = [line for line in detail if "setlocale" not in line]
        raise HostError(f"rsync exited with status {returncode}" + (f": {detail[-1]}" if detail else ""))


def _selection(args: argparse.Namespace, recordings: list[Recording], directory: Path,
               now: float) -> tuple[list[Recording], list[tuple[Recording, Path]], list[str]]:
    notes: list[str] = []
    chosen = sorted(recordings, key=lambda r: (r.started or datetime.min.replace(tzinfo=timezone.utc), r.name))
    if args.name:
        known = {r.name for r in chosen}
        notes += [f"no recording named {name}" for name in args.name if name not in known]
        chosen = [r for r in chosen if r.name in set(args.name)]
    if args.since:
        since = datetime.fromisoformat(args.since)
        since = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
        chosen = [r for r in chosen if r.started is not None and r.started >= since]
    unfinished = [r for r in chosen if not r.finished]
    notes += [f"{r.name} is {r.state(now)}; it is not pulled" for r in unfinished if args.name or args.latest]
    chosen = [r for r in chosen if r.finished]
    if args.latest:
        chosen = chosen[-1:]
    to_pull: list[Recording] = []
    skipped: list[tuple[Recording, Path]] = []
    for recording in chosen:
        here = local_copy(recording, directory)
        if here is not None and not args.repull:
            skipped.append((recording, here))
        else:
            to_pull.append(recording)
    return to_pull, skipped, notes


def pull(args: argparse.Namespace, *, clock: Callable[[], float] = time.monotonic) -> CommandResult:
    if not _remote(args):
        return _result(
            Outcome.USAGE_ERROR, "III_ROSBAG_PULL_LOCAL",
            "Pull recordings from the ground computer; on the runtime host they are already here.",
            action="pull", args=args,
            next_actions=(NextAction(("iii", "rosbag", "list"), "See the recordings on this host."),),
        )
    directory = destination(args)
    if directory is None:
        return _result(
            Outcome.USAGE_ERROR, "III_ROSBAG_NO_WORKSPACE", "No III workspace found for rosbags/.",
            action="pull", args=args,
            findings=(Finding("III_ROSBAG_NO_WORKSPACE", "run the command inside the workspace, or give --dest"),),
            next_actions=(NextAction(("iii", "rosbag", "pull", "--help"), "See the options."),),
        )
    try:
        recordings, now = read_recordings(args)
    except HostError as exc:
        return _host_unavailable("pull", args, exc)
    directory.mkdir(parents=True, exist_ok=True)
    to_pull, skipped, notes = _selection(args, recordings, directory, now)
    findings = [Finding("III_ROSBAG_NOT_PULLED", note, severity="warning") for note in notes]
    shown = _shown(directory)
    if not to_pull:
        summary = (f"Nothing to pull: the {len(skipped)} selected recordings are already in {shown}."
                   if skipped else "No finished recording matches the selection.")
        return _result(Outcome.WARNING if notes else Outcome.SUCCESS, "III_ROSBAG_UP_TO_DATE", summary,
                       action="pull", args=args, findings=findings,
                       terminal="Use --repull to fetch a recording again.")

    progress = Progress(getattr(args, "_iii_progress_stream", None), clock=clock)
    total = sum(r.size for r in to_pull)
    progress.line(
        f"Pulling {len(to_pull)} recording{'s' if len(to_pull) != 1 else ''} ({_mb(total)}) from "
        f"{_host(args)} into {shown}" + (f"; {len(skipped)} already there" if skipped else "") + "."
    )
    started = clock()
    pulled: list[tuple[Recording, float]] = []
    failed: list[tuple[Recording, str]] = []
    width = len(str(len(to_pull)))
    try:
        for index, recording in enumerate(to_pull, start=1):
            prefix = f"  [{index:>{width}}/{len(to_pull)}] {recording.name}"
            staging = directory / f".{recording.name}.part"
            began = clock()

            def report(done: int, recording=recording, prefix=prefix, began=began) -> None:
                elapsed = clock() - began
                rate = done / elapsed if elapsed > 0.5 else 0.0
                fraction = done / recording.size if recording.size else 1.0
                eta = f"{_duration((recording.size - done) / rate)} left" if rate > 0 and elapsed >= 1.0 else "estimating"
                progress.update(f"{prefix} {_bar(fraction)} {fraction * 100:3.0f}%  "
                                f"{done / 1e6:6.1f}/{recording.size / 1e6:.1f} MB  {rate / 1e6:5.1f} MB/s  {eta}")

            try:
                report(0)
                copy_recording(args, recording, staging, report)
                local = {e.name: e.stat().st_size for e in staging.iterdir() if e.is_file()}
                if local != dict(recording.files):
                    raise HostError("the copy does not match the host's files")
                final = directory / recording.name
                if final.exists():
                    shutil.rmtree(final)
                staging.rename(final)
            except (HostError, OSError) as exc:
                failed.append((recording, str(exc)))
                progress.line(f"{prefix}  FAILED: {exc}")
                continue
            seconds = clock() - began
            pulled.append((recording, seconds))
            progress.line(f"{prefix}  {_mb(recording.size):>9} in {_duration(seconds)}  ({_length(recording)} of recording)")
    except KeyboardInterrupt:
        progress.line("  Interrupted; the recording in progress stays as a partial copy and resumes next time.")
        return _result(
            Outcome.INTERRUPTED, "III_ROSBAG_PULL_INTERRUPTED",
            f"Pulled {len(pulled)} of {len(to_pull)} recordings before the interruption.", action="pull", args=args,
            next_actions=(NextAction(("iii", "rosbag", "pull"), "Pull the rest; finished ones are skipped."),),
        )

    elapsed = clock() - started
    pulled_size = sum(r.size for r, _ in pulled)
    findings += [Finding("III_ROSBAG_PULL_FAILED", f"{r.name}: {why}") for r, why in failed]
    summary = (f"Pulled {len(pulled)} recording{'s' if len(pulled) != 1 else ''} ({_mb(pulled_size)}) into {shown} "
               f"in {_duration(elapsed)}" + (f"; {len(skipped)} were already there" if skipped else "") + ".")
    if failed and pulled:
        outcome, code = Outcome.PARTIAL, "III_ROSBAG_PULL_PARTIAL"
    elif failed:
        outcome, code, summary = Outcome.FAILED, "III_ROSBAG_PULL_FAILED", f"No recording was pulled from {_host(args)}."
    else:
        outcome, code = (Outcome.WARNING if notes else Outcome.SUCCESS), "III_ROSBAG_PULLED"
    return _result(
        outcome, code, summary, action="pull", args=args, findings=findings,
        next_actions=(NextAction(("iii", "rosbag", "pull"), "Retry; pulled recordings are skipped."),) if failed else (),
        terminal="The recordings are on this computer; the host keeps its copies.",
        payload={"destination": str(directory),
                 "pulled": [r.name for r, _ in pulled],
                 "skipped": [r.name for r, _ in skipped],
                 "failed": [{"name": r.name, "error": why} for r, why in failed]},
    )
