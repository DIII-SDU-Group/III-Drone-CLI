"""``iii rosbag list|info|pull|delete|clear``: the runtime host's recordings.

The flight recorder on the runtime host (the aircraft's Pi) records every
flight by itself, one recording per segment: ``manual`` flight, a mission
(named by its catalog id) or ``custom-operation``. A new recording opens at
every segment change. Recordings live in the host's flight data tree (see
``flight_data``) under
``flight-data/<profile>/rosbags/<UTC date>/<segment>/<UTC start>Z/``; a
recording's id is its path below ``flight-data/``
(``opti_track/rosbags/2026-12-01/opti-track-hover/2026-12-01_14-15-02Z``), and
the part after ``rosbags/``, or its last part alone, names it too.
``segment.yaml`` beside the bag says why it started and ended and which flight
it belongs to. A finished recording has ``metadata.yaml`` (rosbag2 writes it
when the recording closes); one without it is still recording, or was cut off.

``list``, ``info`` and ``pull`` read the recordings with a short Python helper
on the host; ``pull`` copies finished recordings to the same path under
``flight-data/`` in the workspace (untracked) with rsync, shows progress, and
keeps a copy only when every file matches the host's size. A recording counts
as pulled when that directory holds the same files with the same sizes.
``delete`` and ``clear`` remove recordings on the host after a confirmation
that names every recording not on this computer yet; the active recording is
never deleted. From a ground computer the host is reached over SSH; on the
host itself (or in the devcontainer) the commands read the local tree.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Sequence

from . import flight_data
from .px4_log import SSH_OPTIONS, Progress, _bar, _duration, _mb
from .result import CommandResult, Finding, NextAction, Outcome

ROOT = flight_data.REMOTE_ROOT
# A recording without metadata.yaml that changed this recently is taken to be
# still recording; an older one was cut off (power loss, crash).
ACTIVE_WITHIN_S = 120.0

# argv (root = the flight data tree):
# list <root> [<id>] prints one JSON document describing the recordings
# (with <id>, only that one, with its per-topic message counts);
# delete <root> <active_within_s> <id>... deletes recordings that are not
# active and prints what it did.
HOST_HELPER = r'''
import json, os, shutil, sys, time
mode, root = sys.argv[1], os.path.realpath(sys.argv[2])
try:
    import yaml
except ImportError:
    yaml = None
BAG_FILES = (".mcap", ".db3")


def is_recording(path):
    try:
        names = os.listdir(path)
    except OSError:
        return False
    return any(n in ("metadata.yaml", "segment.yaml") or n.endswith(BAG_FILES) for n in names)


def recordings():
    # <profile>/rosbags/<date>/<segment>/<start>/.
    found = []
    def visit(path, depth):
        for name in sorted(os.listdir(path)):
            full = os.path.join(path, name)
            if not os.path.isdir(full) or name.startswith("."):
                continue
            if is_recording(full):
                found.append(os.path.relpath(full, root))
            elif depth < 3:
                visit(full, depth + 1)
    for profile in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        bags = os.path.join(root, profile, "rosbags")
        if os.path.isdir(bags):
            visit(bags, 1)
    return found


def load(path):
    if yaml is None or not os.path.isfile(path):
        return None
    with open(path) as stream:
        return yaml.safe_load(stream) or {}


def describe(rid, detail):
    path = os.path.join(root, rid)
    files, newest = [], 0.0
    for entry in sorted(os.listdir(path)):
        full = os.path.join(path, entry)
        if os.path.isfile(full):
            stat = os.stat(full)
            files.append([entry, stat.st_size])
            newest = max(newest, stat.st_mtime)
    record = {"id": rid, "files": files, "size": sum(size for _, size in files),
              "modified": newest or os.stat(path).st_mtime, "finished": False}
    try:
        segment = load(os.path.join(path, "segment.yaml"))
        if segment is not None:
            record["segment"] = {k: (v if isinstance(v, (str, int, float, bool)) or v is None else str(v))
                                 for k, v in segment.items() if k != "topics"}
    except Exception as exc:
        record["segment_error"] = str(exc)
    try:
        metadata = load(os.path.join(path, "metadata.yaml"))
        if metadata is not None:
            info = metadata.get("rosbag2_bagfile_information", {})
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
    return record


if mode == "list":
    detail = sys.argv[3] if len(sys.argv) > 3 else ""
    ids = [r for r in recordings() if not detail or r == detail]
    print(json.dumps({"root": root, "now": time.time(), "recordings": [describe(r, detail) for r in ids]}))
elif mode == "delete":
    active_within, wanted = float(sys.argv[3]), sys.argv[4:]
    known, now = set(recordings()), time.time()
    deleted, refused, freed = [], [], 0
    for rid in wanted:
        path = os.path.realpath(os.path.join(root, rid))
        if rid not in known or not path.startswith(root + os.sep):
            refused.append([rid, "no such recording"])
            continue
        record = describe(rid, "")
        if not record["finished"] and now - record["modified"] < active_within:
            refused.append([rid, "it is recording"])
            continue
        shutil.rmtree(path)
        deleted.append(rid)
        freed += record["size"]
        # Empty date and segment folders go too; <profile>/rosbags stays.
        parent = os.path.dirname(path)
        while os.path.relpath(parent, root).count(os.sep) >= 2 and not os.listdir(parent):
            os.rmdir(parent)
            parent = os.path.dirname(parent)
    usage = shutil.disk_usage(root) if os.path.isdir(root) else None
    print(json.dumps({"deleted": deleted, "refused": refused, "freed": freed,
                      "free": usage.free if usage else 0}))
'''


@dataclass(frozen=True)
class Recording:
    id: str
    files: tuple[tuple[str, int], ...]
    size: int
    modified: float
    finished: bool
    start_ns: int = 0
    duration_ns: int = 0
    messages: int = 0
    topic_count: int = 0
    topics: tuple[tuple[str, str, int], ...] = ()
    meta: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)

    @staticmethod
    def from_json(value: dict[str, Any]) -> "Recording":
        return Recording(
            id=str(value["id"]),
            files=tuple((str(name), int(size)) for name, size in value.get("files", [])),
            size=int(value.get("size", 0)),
            modified=float(value.get("modified", 0.0)),
            finished=bool(value.get("finished")),
            start_ns=int(value.get("start_ns", 0)),
            duration_ns=int(value.get("duration_ns", 0)),
            messages=int(value.get("messages", 0)),
            topic_count=int(value.get("topic_count", 0)),
            topics=tuple((str(t[0]), str(t[1]), int(t[2])) for t in value.get("topics", [])),
            meta=dict(value.get("segment") or {}),
        )

    @property
    def profile(self) -> str:
        return self.id.split("/", 1)[0]

    @property
    def name(self) -> str:
        """The id below ``<profile>/rosbags/``: <date>/<segment>/<start>Z."""
        return self.id.split("/", 2)[-1]

    @property
    def leaf(self) -> str:
        return self.id.rsplit("/", 1)[-1]

    @property
    def segment(self) -> str:
        if self.meta.get("segment"):
            return str(self.meta["segment"])
        parts = self.name.split("/")
        return parts[1] if len(parts) == 3 else "-"

    @property
    def flight(self) -> str:
        return str(self.meta.get("flight_id") or "")

    @property
    def started(self) -> datetime | None:
        if self.start_ns:
            return datetime.fromtimestamp(self.start_ns / 1e9, timezone.utc)
        started_at = str(self.meta.get("started_at") or "")
        if started_at:
            try:
                return datetime.fromisoformat(started_at.replace("Z", "+00:00")).astimezone(timezone.utc)
            except ValueError:
                pass
        # Leaf names are the UTC start: 2026-12-01_14-15-02Z (maybe with _2).
        match = re.match(r"^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})Z", self.leaf)
        if match:
            return datetime.fromisoformat(f"{match[1]}T{match[2]}:{match[3]}:{match[4]}+00:00")
        # Recordings from before segments: <mission>_YYYYMMDD_HHMMSS (host local time).
        match = re.search(r"_(\d{8})_(\d{6})$", self.leaf)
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
    """The runtime host could not be read, changed or copied from."""


def _order(recording: Recording) -> tuple[datetime, str]:
    return (recording.started or datetime.min.replace(tzinfo=timezone.utc), recording.id)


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


def _where(args: argparse.Namespace) -> str:
    return _host(args) if _remote(args) else "this host"


def _ssh(args: argparse.Namespace, remote: str) -> list[str]:
    return ["ssh", "-T", *SSH_OPTIONS, f"iii@{_host(args)}", remote]


def _run_helper(args: argparse.Namespace, helper_args: Sequence[str], what: str) -> dict[str, Any]:
    if _remote(args):
        command = _ssh(args, "python3 - " + shlex.join(helper_args))
    else:
        command = ["python3", "-", *helper_args]
    try:
        completed = subprocess.run(command, input=HOST_HELPER, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise HostError(f"{what} on {_host(args)} timed out") from exc
    for line in reversed(completed.stdout.splitlines()):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    stderr = "\n".join(l for l in completed.stderr.splitlines() if "setlocale" not in l).strip()
    raise HostError(
        f"{what} on {_host(args)} failed"
        + (f": {stderr.splitlines()[-1]}" if stderr else f" (exit status {completed.returncode})")
    )


def read_recordings(args: argparse.Namespace, detail: str = "") -> tuple[list[Recording], float]:
    data = _run_helper(args, ["list", ROOT, *([detail] if detail else [])], "reading the recordings")
    return [Recording.from_json(r) for r in data.get("recordings", [])], float(data.get("now", time.time()))


def delete_on_host(args: argparse.Namespace, ids: Sequence[str]) -> dict[str, Any]:
    return _run_helper(args, ["delete", ROOT, str(ACTIVE_WITHIN_S), *ids], "deleting the recordings")


# ----------------------------------------------------------- local copies


def local_copy(recording: Recording, root: Path | None) -> Path | None:
    """The complete copy of ``recording`` in the mirror at ``root``, if there is one."""
    path = None if root is None else root / recording.id
    if path is None or not path.is_dir():
        return None
    local = {entry.name: entry.stat().st_size for entry in path.iterdir() if entry.is_file()}
    return path if local == dict(recording.files) else None


# ------------------------------------------------------------- formatting


def _when(recording: Recording) -> str:
    started = recording.started
    return started.strftime("%Y-%m-%d %H:%M:%S") if started else "-"


def _length(recording: Recording) -> str:
    return _duration(recording.duration_ns / 1e9) if recording.finished else "-"


def _size(size: float) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else _mb(size)


def _ended_by(recording: Recording) -> str:
    return str(recording.meta.get("end_reason") or "-").replace("_", " ")


def _table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]) - 1)]
    return [
        ("  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[-1]).rstrip()
        for row in rows
    ]


_shown = flight_data.shown


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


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
        payload_schema="iii.rosbag-files/v2",
        payload={"display": display, **(payload or {})},
    )


def _host_unavailable(action: str, args: argparse.Namespace, exc: Exception) -> CommandResult:
    return _result(
        Outcome.FAILED, "III_ROSBAG_HOST_UNAVAILABLE",
        f"The recordings on {_host(args)} could not be read.", action=action, args=args,
        findings=(Finding("III_ROSBAG_HOST_UNAVAILABLE", str(exc)),),
        next_actions=(NextAction(("iii", "host", "inspect", "--host", _host(args)), "Check the host is reachable."),),
    )


# --------------------------------------------------------------- selection


def resolve(recordings: Sequence[Recording], name: str) -> tuple[Recording | None, str]:
    """A recording by id or by leaf name; the reason when there is none."""
    name = name.strip("/")
    for recording in recordings:
        if recording.id == name:
            return recording, ""
    named = [r for r in recordings if r.name == name]
    if len(named) == 1:
        return named[0], ""
    matches = [r for r in recordings if r.leaf == name]
    if len(matches) == 1:
        return matches[0], ""
    if matches:
        return None, f"{name} is ambiguous: " + ", ".join(r.id for r in matches)
    return None, f"no recording named {name}"


def _since(value: str) -> datetime:
    since = datetime.fromisoformat(value)
    return since if since.tzinfo else since.replace(tzinfo=timezone.utc)


def _filtered(args: argparse.Namespace, recordings: Sequence[Recording]) -> list[Recording]:
    chosen = sorted(recordings, key=_order)
    segments = set(getattr(args, "segment", None) or ())
    if segments:
        chosen = [r for r in chosen if r.segment in segments]
    if getattr(args, "since", None):
        since = _since(args.since)
        chosen = [r for r in chosen if r.started is not None and r.started >= since]
    return chosen


def latest_flight(recordings: Sequence[Recording]) -> list[Recording]:
    """Every recording of the newest flight: its manual, mission and custom segments."""
    finished = [r for r in sorted(recordings, key=_order) if r.finished]
    if not finished:
        return []
    newest = finished[-1]
    if not newest.flight:
        return [newest]
    return [r for r in sorted(recordings, key=_order) if r.flight == newest.flight]


# --------------------------------------------------------------- commands


def list_recordings(args: argparse.Namespace) -> CommandResult:
    try:
        recordings, now = read_recordings(args)
    except HostError as exc:
        return _host_unavailable("list", args, exc)
    root = flight_data.local_root(args) if _remote(args) else None
    shown = _filtered(args, recordings)
    profiles = sorted({r.profile for r in shown})
    several = len(profiles) > 1
    headers = ["RECORDING", *(["PROFILE"] if several else []), "SEGMENT", "LENGTH", "SIZE", "STATE", "ENDED BY"]
    rows = [headers + (["ON THIS COMPUTER"] if _remote(args) else [""])]
    flights: list[str] = []
    missing: list[Recording] = []
    for recording in shown:
        here = local_copy(recording, root)
        if here is None and recording.finished:
            missing.append(recording)
        flights.append(recording.flight or recording.id)
        rows.append([
            recording.leaf, *([recording.profile] if several else []), recording.segment, _length(recording), _size(recording.size),
            recording.state(now), _ended_by(recording), ("yes" if here else "-") if _remote(args) else "",
        ])
    lines: list[str] = []
    if shown:
        table = _table(rows)
        lines.append(table[0])
        # A blank line between flights: each flight's segments stay together.
        for index, line in enumerate(table[1:]):
            if index and flights[index] != flights[index - 1]:
                lines.append("")
            lines.append(line)
    else:
        lines.append("No recordings." if not recordings else "No recording matches the selection.")
    actions: list[NextAction] = []
    if _remote(args) and missing:
        lines += ["", f"{_plural(len(missing), 'finished recording')} ({_size(sum(r.size for r in missing))}) "
                      "not on this computer yet."]
        actions.append(NextAction(("iii", "rosbag", "pull"), "Pull every finished recording not on this computer."))
    if any(r.state(now) == "recording" for r in shown):
        lines.append("A recording is in progress; it is pulled once it has finished.")
    if any(r.state(now) == "incomplete" for r in shown):
        lines.append("'incomplete': no metadata.yaml and no longer growing; the recording was cut off.")
    total = sum(r.size for r in shown)
    summary = f"{_plural(len(shown), 'recording')} on {_where(args)}"
    summary += f" ({', '.join(profiles)}, {_size(total)})" if profiles else ""
    if root is not None:
        pulled = sum(1 for r in shown if r.finished) - len(missing)
        summary += f"; {pulled} already in {_shown(root)}"
    return _result(
        Outcome.SUCCESS, "III_ROSBAG_LIST", summary + ".", action="list", args=args,
        display="\n".join(lines), next_actions=actions,
        payload={"root": ROOT, "recordings": [
            {"id": r.id, "profile": r.profile, "segment": r.segment, "flight_id": r.flight, "size": r.size, "state": r.state(now),
             "started": r.started.isoformat() if r.started else None,
             "duration_s": r.duration_ns / 1e9 if r.finished else None, "messages": r.messages,
             "end_reason": r.meta.get("end_reason"),
             "local": str(local_copy(r, root)) if local_copy(r, root) else None}
            for r in shown
        ]},
    )


def info(args: argparse.Namespace) -> CommandResult:
    try:
        recordings, now = read_recordings(args)
        recording, problem = resolve(recordings, args.name)
        if recording is not None:
            detailed, now = read_recordings(args, detail=recording.id)
            recording = detailed[0] if detailed else recording
    except HostError as exc:
        return _host_unavailable("info", args, exc)
    if recording is None:
        return _result(
            Outcome.REJECTED, "III_ROSBAG_NOT_FOUND", problem[:1].upper() + problem[1:] + ".", action="info", args=args,
            next_actions=(NextAction(("iii", "rosbag", "list"), "See the recordings."),),
        )
    meta = recording.meta
    lines = [
        f"Recording: {recording.name}",
        f"Profile:   {recording.profile}",
        f"Segment:   {recording.segment}" + (f" (mission {meta['mission_id']})" if meta.get("mission_id") else ""),
        f"Flight:    {recording.flight or '-'}",
        f"State:     {recording.state(now)}",
        f"Started:   {_when(recording)} UTC" + (f", {str(meta['start_reason']).replace('_', ' ')}"
                                                if meta.get("start_reason") else ""),
    ]
    if meta.get("ended_at") or meta.get("end_reason"):
        lines.append(f"Ended:     {meta.get('ended_at') or '-'}, {_ended_by(recording)}")
    lines += [
        f"Length:    {_length(recording)}",
        f"Size:      {_size(recording.size)} in {_plural(len(recording.files), 'file')}",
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
    here = local_copy(recording, flight_data.local_root(args)) if _remote(args) else None
    if _remote(args):
        lines.insert(5, f"Here:      {_shown(here) if here else 'not on this computer'}")
    return _result(
        Outcome.SUCCESS, "III_ROSBAG_INFO", f"Recording {recording.id}.", action="info", args=args,
        display="\n".join(lines),
        payload={"recording": {"id": recording.id, "segment": recording.segment, "state": recording.state(now),
                               "segment_info": meta,
                               "files": [list(f) for f in recording.files],
                               "topics": [list(t) for t in recording.topics]}},
    )


def copy_recording(args: argparse.Namespace, recording: Recording, target: Path,
                   on_bytes: Callable[[int], None]) -> None:
    """rsync one recording into ``target`` (a staging directory), reporting bytes."""
    try:
        flight_data.rsync(f"iii@{_host(args)}", f"{ROOT}/{recording.id}/", target, on_bytes)
    except flight_data.CopyError as exc:
        raise HostError(str(exc)) from None


def _selection(args: argparse.Namespace, recordings: list[Recording], root: Path,
               now: float) -> tuple[list[Recording], list[tuple[Recording, Path]], list[str]]:
    notes: list[str] = []
    chosen = _filtered(args, recordings)
    if args.name:
        named: list[Recording] = []
        for name in args.name:
            recording, problem = resolve(recordings, name)
            if recording is None:
                notes.append(problem)
            elif recording not in named:
                named.append(recording)
        chosen = [r for r in chosen if r in named]
    if args.latest:
        chosen = latest_flight(chosen)
    unfinished = [r for r in chosen if not r.finished]
    notes += [f"{r.id} is {r.state(now)}; it is not pulled" for r in unfinished if args.name or args.latest]
    chosen = [r for r in chosen if r.finished]
    to_pull: list[Recording] = []
    skipped: list[tuple[Recording, Path]] = []
    for recording in chosen:
        here = local_copy(recording, root)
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
    root = flight_data.local_root(args)
    if root is None:
        return _result(
            Outcome.USAGE_ERROR, "III_ROSBAG_NO_WORKSPACE", "No III workspace found for flight-data/.",
            action="pull", args=args,
            findings=(Finding("III_ROSBAG_NO_WORKSPACE", "run the command inside the workspace, or give --dest"),),
            next_actions=(NextAction(("iii", "rosbag", "pull", "--help"), "See the options."),),
        )
    try:
        recordings, now = read_recordings(args)
    except HostError as exc:
        return _host_unavailable("pull", args, exc)
    to_pull, skipped, notes = _selection(args, recordings, root, now)
    findings = [Finding("III_ROSBAG_NOT_PULLED", note, severity="warning") for note in notes]
    shown = _shown(root)
    if not to_pull:
        summary = (f"Nothing to pull: the {_plural(len(skipped), 'selected recording')} "
                   f"{'is' if len(skipped) == 1 else 'are'} already in {shown}."
                   if skipped else "No finished recording matches the selection.")
        return _result(Outcome.WARNING if notes else Outcome.SUCCESS, "III_ROSBAG_UP_TO_DATE", summary,
                       action="pull", args=args, findings=findings,
                       terminal="Use --repull to fetch a recording again.")

    progress = Progress(getattr(args, "_iii_progress_stream", None), clock=clock)
    total = sum(r.size for r in to_pull)
    progress.line(
        f"Pulling {_plural(len(to_pull), 'recording')} ({_size(total)}) from "
        f"{_host(args)} into {shown}" + (f"; {len(skipped)} already there" if skipped else "") + "."
    )
    started = clock()
    pulled: list[tuple[Recording, float]] = []
    failed: list[tuple[Recording, str]] = []
    width = len(str(len(to_pull)))
    try:
        for index, recording in enumerate(to_pull, start=1):
            prefix = f"  [{index:>{width}}/{len(to_pull)}] {recording.profile}/{recording.segment}/{recording.leaf}"
            final = root / recording.id
            began = clock()
            staging = final.with_name(f".{final.name}.part")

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
                if final.exists():
                    shutil.rmtree(final)
                staging.rename(final)
            except (HostError, OSError) as exc:
                failed.append((recording, str(exc)))
                progress.line(f"{prefix}  FAILED: {exc}")
                continue
            seconds = clock() - began
            pulled.append((recording, seconds))
            progress.line(f"{prefix}  {_size(recording.size):>9} in {_duration(seconds)}  ({_length(recording)} of recording)")
    except KeyboardInterrupt:
        progress.line("  Interrupted; the recording in progress stays as a partial copy and resumes next time.")
        return _result(
            Outcome.INTERRUPTED, "III_ROSBAG_PULL_INTERRUPTED",
            f"Pulled {len(pulled)} of {len(to_pull)} recordings before the interruption.", action="pull", args=args,
            next_actions=(NextAction(("iii", "rosbag", "pull"), "Pull the rest; finished ones are skipped."),),
        )

    elapsed = clock() - started
    pulled_size = sum(r.size for r, _ in pulled)
    findings += [Finding("III_ROSBAG_PULL_FAILED", f"{r.id}: {why}") for r, why in failed]
    summary = (f"Pulled {_plural(len(pulled), 'recording')} ({_size(pulled_size)}) into {shown} "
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
        payload={"destination": str(root),
                 "pulled": [r.id for r, _ in pulled],
                 "skipped": [r.id for r, _ in skipped],
                 "failed": [{"id": r.id, "error": why} for r, why in failed]},
    )


# ------------------------------------------------------- delete and clear


def _doomed(args: argparse.Namespace, recordings: list[Recording], now: float) -> tuple[list[Recording], list[str]]:
    """What delete or clear would remove; notes on what it leaves."""
    notes: list[str] = []
    if args.rosbag_action == "delete":
        chosen: list[Recording] = []
        for name in args.names:
            recording, problem = resolve(recordings, name)
            if recording is None:
                notes.append(problem)
            elif recording not in chosen:
                chosen.append(recording)
    else:
        chosen = _filtered(args, recordings)
        if getattr(args, "before", None):
            before = _since(args.before)
            chosen = [r for r in chosen if r.started is not None and r.started < before]
    active = [r for r in chosen if r.state(now) == "recording"]
    notes += [f"{r.id} is recording; it is kept" for r in active]
    return [r for r in chosen if r not in active], notes


def plan_deletion(args: argparse.Namespace) -> dict[str, Any]:
    """Show what would be deleted, warn about unpulled recordings; the runner then asks."""
    stream = getattr(args, "_iii_progress_stream", None) or sys.stderr
    try:
        recordings, now = read_recordings(args)
    except HostError as exc:
        raise RuntimeError(str(exc)) from None
    doomed, notes = _doomed(args, recordings, now)
    for note in notes:
        print(f"Note: {note}.", file=stream)
    if not doomed:
        raise RuntimeError("no recording to delete" + (f" ({'; '.join(notes)})" if notes else ""))
    root = flight_data.local_root(args) if _remote(args) else None
    unpulled = [r for r in doomed if root is None or local_copy(r, root) is None]
    rows = [["RECORDING", "SEGMENT", "SIZE", "STATE", "ON THIS COMPUTER"]] + [
        [r.id, r.segment, _size(r.size), r.state(now),
         ("NO" if r in unpulled else "yes") if root is not None else "unknown"]
        for r in doomed
    ]
    lines = [f"To delete on {_where(args)}: {_plural(len(doomed), 'recording')} "
             f"({_size(sum(r.size for r in doomed))}).", *("  " + line for line in _table(rows))]
    if root is None:
        lines.append("WARNING: this cannot tell which recordings were pulled; run it from the ground "
                     "computer to check. Deleted recordings cannot be recovered.")
    elif unpulled:
        lines.append(f"WARNING: {_plural(len(unpulled), 'recording')} ({_size(sum(r.size for r in unpulled))}) "
                     f"{'is' if len(unpulled) == 1 else 'are'} NOT on this computer and will be lost for good. "
                     "Pull first with 'iii rosbag pull' to keep them.")
    else:
        lines.append(f"Every one of them is in {_shown(root)}.")
    print("\n".join(lines), file=stream, flush=True)
    return {
        "schema": "iii.rosbag-deletion/v1",
        "host": _where(args),
        "ids": [r.id for r in doomed],
        "unpulled": [r.id for r in unpulled] if root is not None else None,
        "size": sum(r.size for r in doomed),
    }


def delete(args: argparse.Namespace) -> CommandResult:
    action = args.rosbag_action
    retained = dict(args._iii_retained_plan["preflight"])
    ids = list(retained["ids"])
    try:
        outcome_data = delete_on_host(args, ids)
    except HostError as exc:
        return _result(
            Outcome.FAILED, "III_ROSBAG_DELETE_FAILED", f"No recording was deleted on {_where(args)}.",
            action=action, args=args, findings=(Finding("III_ROSBAG_DELETE_FAILED", str(exc)),),
            next_actions=(NextAction(("iii", "rosbag", "list"), "See what is there."),),
        )
    deleted = list(outcome_data.get("deleted", []))
    refused = [(str(rid), str(why)) for rid, why in outcome_data.get("refused", [])]
    findings = [Finding("III_ROSBAG_KEPT", f"{rid}: {why}", severity="warning") for rid, why in refused]
    unpulled = set(retained.get("unpulled") or ())
    lost = [rid for rid in deleted if rid in unpulled]
    if lost:
        findings.append(Finding("III_ROSBAG_DELETED_UNPULLED",
                                f"{_plural(len(lost), 'recording')} deleted without a copy here: " + ", ".join(lost),
                                severity="info"))
    summary = (f"Deleted {_plural(len(deleted), 'recording')} ({_size(int(outcome_data.get('freed', 0)))}) "
               f"on {_where(args)}; {_size(int(outcome_data.get('free', 0)))} free.")
    if refused and deleted:
        outcome, code = Outcome.PARTIAL, "III_ROSBAG_DELETE_PARTIAL"
    elif refused:
        outcome, code, summary = Outcome.FAILED, "III_ROSBAG_DELETE_FAILED", f"No recording was deleted on {_where(args)}."
    else:
        outcome, code = Outcome.SUCCESS, "III_ROSBAG_DELETED"
    return _result(
        outcome, code, summary, action=action, args=args, findings=findings,
        terminal="The deleted recordings are gone from the host.",
        payload={"deleted": deleted, "refused": [list(r) for r in refused]},
    )
