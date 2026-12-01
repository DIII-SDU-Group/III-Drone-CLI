"""``iii logs list|info|pull|delete|clear``: the runtime host's session logs.

Every III system run (a session, from system start to stop) logs into the
host's flight data tree (see ``flight_data``):
``flight-data/<profile>/logs/<UTC date>/<UTC start>Z/`` with ``session.yaml``
(profile, start, end and why), one folder per node (``process.log``,
``current.log``, ``ros/``), ``journal/`` (the Runtime API's and the system
daemon's journal, copied as it is written) and ``flights.txt`` (the flights
recorded in the session). A session is named by its path below ``logs/``
(``2026-12-01/2026-12-01_14-00-02Z``) or its last part alone; its id is the
path below ``flight-data/``.

``list`` and ``info`` read the sessions with a short Python helper on the
host; ``pull`` copies them with rsync to the same path under ``flight-data/``
here. The active session can be pulled too (a snapshot; a later pull brings
the rest). ``delete`` and ``clear`` remove sessions on the host after a
confirmation that names every session not on this computer yet; the active
session is never deleted.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import Any, Callable, Sequence

from . import flight_data
from .px4_log import SSH_OPTIONS, Progress, _bar, _duration, _mb
from .result import CommandResult, Finding, NextAction, Outcome

ROOT = flight_data.REMOTE_ROOT
# A session without an end that wrote this recently is taken to be running.
ACTIVE_WITHIN_S = 300.0

# argv (root = the flight data tree):
# list <root> prints one JSON document describing the sessions;
# delete <root> <active_within_s> <id>... deletes sessions that are not active.
HOST_HELPER = r'''
import json, os, re, shutil, sys, time
mode, root = sys.argv[1], os.path.realpath(sys.argv[2])
try:
    import yaml
except ImportError:
    yaml = None
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def sessions():
    found = []
    for profile in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        logs = os.path.join(root, profile, "logs")
        if not os.path.isdir(logs):
            continue
        for date in sorted(os.listdir(logs)):
            day = os.path.join(logs, date)
            if not DATE.match(date) or not os.path.isdir(day):
                continue
            for name in sorted(os.listdir(day)):
                if os.path.isdir(os.path.join(day, name)) and not name.startswith("."):
                    found.append(f"{profile}/logs/{date}/{name}")
    return found


def describe(sid):
    path = os.path.join(root, sid)
    files, newest = [], 0.0
    for directory, _, names in os.walk(path):
        for name in sorted(names):
            full = os.path.join(directory, name)
            try:
                stat = os.stat(full)
            except OSError:
                continue
            files.append([os.path.relpath(full, path), stat.st_size])
            newest = max(newest, stat.st_mtime)
    record = {"id": sid, "files": sorted(files), "size": sum(size for _, size in files),
              "modified": newest or os.stat(path).st_mtime, "session": {}, "flights": []}
    try:
        if yaml is not None and os.path.isfile(os.path.join(path, "session.yaml")):
            with open(os.path.join(path, "session.yaml")) as stream:
                data = yaml.safe_load(stream) or {}
            record["session"] = {k: (v if isinstance(v, (str, int, float, bool)) or v is None else str(v))
                                 for k, v in data.items()}
    except Exception as exc:
        record["session_error"] = str(exc)
    try:
        with open(os.path.join(path, "flights.txt")) as stream:
            record["flights"] = [line.strip() for line in stream if line.strip()]
    except OSError:
        pass
    return record


if mode == "list":
    print(json.dumps({"now": time.time(), "sessions": [describe(s) for s in sessions()]}))
elif mode == "delete":
    active_within, wanted = float(sys.argv[3]), sys.argv[4:]
    known, now = set(sessions()), time.time()
    deleted, refused, freed = [], [], 0
    for sid in wanted:
        path = os.path.realpath(os.path.join(root, sid))
        if sid not in known or not path.startswith(root + os.sep):
            refused.append([sid, "no such session"])
            continue
        record = describe(sid)
        if not record["session"].get("ended_at") and now - record["modified"] < active_within:
            refused.append([sid, "it is running"])
            continue
        shutil.rmtree(path)
        deleted.append(sid)
        freed += record["size"]
        day = os.path.dirname(path)
        if not os.listdir(day):
            os.rmdir(day)
    print(json.dumps({"deleted": deleted, "refused": refused, "freed": freed,
                      "free": shutil.disk_usage(root).free if os.path.isdir(root) else 0}))
'''


@dataclass(frozen=True)
class Session:
    id: str
    files: tuple[tuple[str, int], ...]
    size: int
    modified: float
    meta: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)
    flights: tuple[str, ...] = ()

    @staticmethod
    def from_json(value: dict[str, Any]) -> "Session":
        return Session(
            id=str(value["id"]),
            files=tuple((str(name), int(size)) for name, size in value.get("files", [])),
            size=int(value.get("size", 0)),
            modified=float(value.get("modified", 0.0)),
            meta=dict(value.get("session") or {}),
            flights=tuple(str(f) for f in value.get("flights", [])),
        )

    @property
    def profile(self) -> str:
        return self.id.split("/", 1)[0]

    @property
    def name(self) -> str:
        """The id below ``<profile>/logs/``: <date>/<start>Z."""
        return self.id.split("/", 2)[-1]

    @property
    def leaf(self) -> str:
        return self.id.rsplit("/", 1)[-1]

    @property
    def started(self) -> datetime | None:
        return _parse(self.meta.get("started_at")) or _parse_leaf(self.leaf)

    @property
    def ended(self) -> datetime | None:
        return _parse(self.meta.get("ended_at"))

    def state(self, now: float) -> str:
        if self.ended is not None:
            return "ended"
        return "running" if now - self.modified < ACTIVE_WITHIN_S else "cut off"


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse_leaf(leaf: str) -> datetime | None:
    try:
        return datetime.strptime(leaf[:20], "%Y-%m-%d_%H-%M-%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _order(session: Session) -> tuple[datetime, str]:
    return (session.started or datetime.min.replace(tzinfo=timezone.utc), session.id)


class HostError(RuntimeError):
    """The runtime host could not be read, changed or copied from."""


# --------------------------------------------------------------- the host


def _environment(args: argparse.Namespace) -> dict[str, str]:
    environment = getattr(args, "_iii_environment", None)
    return dict(os.environ if environment is None else environment)


def _remote(args: argparse.Namespace) -> bool:
    return bool(_environment(args).get("III_GC_INSTALL_ROOT"))


def _host(args: argparse.Namespace) -> str:
    env = _environment(args)
    return (getattr(args, "runtime_host", None) or env.get("III_SSH_HOST")
            or env.get("III_RUNTIME_HOST") or "iii.local")


def _where(args: argparse.Namespace) -> str:
    return _host(args) if _remote(args) else "this host"


def _run_helper(args: argparse.Namespace, helper_args: Sequence[str], what: str) -> dict[str, Any]:
    if _remote(args):
        command = ["ssh", "-T", *SSH_OPTIONS, f"iii@{_host(args)}", "python3 - " + shlex.join(helper_args)]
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
    stderr = [l for l in completed.stderr.splitlines() if l.strip() and "setlocale" not in l]
    raise HostError(f"{what} on {_host(args)} failed"
                    + (f": {stderr[-1]}" if stderr else f" (exit status {completed.returncode})"))


def read_sessions(args: argparse.Namespace) -> tuple[list[Session], float]:
    data = _run_helper(args, ["list", ROOT], "reading the session logs")
    return sorted((Session.from_json(s) for s in data.get("sessions", [])), key=_order), \
        float(data.get("now", time.time()))


def delete_on_host(args: argparse.Namespace, ids: Sequence[str]) -> dict[str, Any]:
    return _run_helper(args, ["delete", ROOT, str(ACTIVE_WITHIN_S), *ids], "deleting the session logs")


def local_copy(session: Session, root: Path | None) -> Path | None:
    """The complete copy of ``session`` in the mirror at ``root``, if there is one."""
    path = None if root is None else root / session.id
    if path is None or not path.is_dir():
        return None
    local = {str(p.relative_to(path)): p.stat().st_size for p in path.rglob("*") if p.is_file()}
    return path if local == dict(session.files) else None


# ------------------------------------------------------------- formatting


def _size(size: float) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else _mb(size)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _length(session: Session, now: float) -> str:
    started = session.started
    if started is None:
        return "-"
    end = session.ended.timestamp() if session.ended else (now if session.state(now) == "running" else session.modified)
    return _duration(max(0.0, end - started.timestamp()))


def _table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]) - 1)]
    return [("  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[-1]).rstrip()
            for row in rows]


def _result(outcome: Outcome, code: str, summary: str, *, action: str, args: argparse.Namespace,
            display: str = "", findings: Sequence[Finding] = (), next_actions: Sequence[NextAction] = (),
            payload: dict[str, Any] | None = None, terminal: str = "Nothing was changed.") -> CommandResult:
    return CommandResult(
        command=f"iii logs {action}", outcome=outcome, summary=summary, code=code,
        target=_host(args) if _remote(args) else None, findings=tuple(findings),
        next_actions=tuple(next_actions), terminal_reason=None if next_actions else terminal,
        payload_schema="iii.session-logs/v1", payload={"display": display, **(payload or {})},
    )


def _host_unavailable(action: str, args: argparse.Namespace, exc: Exception) -> CommandResult:
    return _result(
        Outcome.FAILED, "III_LOGS_HOST_UNAVAILABLE", f"The session logs on {_host(args)} could not be read.",
        action=action, args=args, findings=(Finding("III_LOGS_HOST_UNAVAILABLE", str(exc)),),
        next_actions=(NextAction(("iii", "host", "inspect", "--host", _host(args)), "Check the host is reachable."),),
    )


# --------------------------------------------------------------- selection


def resolve(sessions: Sequence[Session], name: str) -> tuple[Session | None, str]:
    name = name.strip("/")
    for match in ([s for s in sessions if s.id == name], [s for s in sessions if s.name == name],
                  [s for s in sessions if s.leaf == name]):
        if len(match) == 1:
            return match[0], ""
        if match:
            return None, f"{name} is ambiguous: " + ", ".join(s.id for s in match)
    return None, f"no session named {name}"


def _filtered(args: argparse.Namespace, sessions: Sequence[Session]) -> list[Session]:
    chosen = sorted(sessions, key=_order)
    if getattr(args, "since", None):
        since = _parse(args.since)
        chosen = [s for s in chosen if s.started is not None and since is not None and s.started >= since]
    if getattr(args, "before", None):
        before = _parse(args.before)
        chosen = [s for s in chosen if s.started is not None and before is not None and s.started < before]
    return chosen


def session_of_flight(sessions: Sequence[Session], flight_id: str) -> Session | None:
    """The session that recorded ``flight_id``: by its flights.txt, else by time."""
    for session in sessions:
        if flight_id in session.flights:
            return session
    when = _parse_leaf(flight_id)
    candidates = [s for s in sessions if when is not None and s.started is not None and s.started <= when
                  and (s.ended is None or s.ended >= when)]
    return candidates[-1] if candidates else None


# --------------------------------------------------------------- commands


def list_sessions(args: argparse.Namespace) -> CommandResult:
    try:
        sessions, now = read_sessions(args)
    except HostError as exc:
        return _host_unavailable("list", args, exc)
    root = flight_data.local_root(args) if _remote(args) else None
    shown = _filtered(args, sessions)
    profiles = sorted({s.profile for s in shown})
    several = len(profiles) > 1
    rows = [["SESSION", *(["PROFILE"] if several else []), "LENGTH", "SIZE", "FLIGHTS", "STATE", "ENDED BY",
             "ON THIS COMPUTER" if _remote(args) else ""]]
    missing: list[Session] = []
    for session in shown:
        here = local_copy(session, root)
        if here is None:
            missing.append(session)
        rows.append([
            session.leaf, *([session.profile] if several else []), _length(session, now), _size(session.size),
            str(len(session.flights)), session.state(now), str(session.meta.get("end_reason") or "-"),
            ("yes" if here else "-") if _remote(args) else "",
        ])
    lines = _table(rows) if shown else ["No session logs." if not sessions else "No session matches the selection."]
    actions: list[NextAction] = []
    if _remote(args) and missing:
        lines += ["", f"{_plural(len(missing), 'session')} ({_size(sum(s.size for s in missing))}) "
                      "not on this computer yet (or changed since)."]
        actions.append(NextAction(("iii", "logs", "pull"), "Pull every session not on this computer yet."))
    if any(s.state(now) == "cut off" for s in shown):
        lines.append("'cut off': the session never recorded its end (power loss or crash).")
    summary = f"{_plural(len(shown), 'session')} on {_where(args)}"
    summary += f" ({', '.join(profiles)}, {_size(sum(s.size for s in shown))})" if profiles else ""
    if root is not None:
        summary += f"; {len(shown) - len(missing)} already in {flight_data.shown(root)}"
    return _result(
        Outcome.SUCCESS, "III_LOGS_LIST", summary + ".", action="list", args=args, display="\n".join(lines),
        next_actions=actions,
        payload={"sessions": [{"id": s.id, "profile": s.profile, "state": s.state(now), "size": s.size,
                               "started": s.started.isoformat() if s.started else None,
                               "end_reason": s.meta.get("end_reason"), "flights": list(s.flights),
                               "local": str(local_copy(s, root)) if local_copy(s, root) else None}
                              for s in shown]},
    )


def info(args: argparse.Namespace) -> CommandResult:
    try:
        sessions, now = read_sessions(args)
    except HostError as exc:
        return _host_unavailable("info", args, exc)
    session, problem = resolve(sessions, args.name)
    if session is None:
        return _result(Outcome.REJECTED, "III_LOGS_NOT_FOUND", problem[:1].upper() + problem[1:] + ".",
                       action="info", args=args,
                       next_actions=(NextAction(("iii", "logs", "list"), "See the sessions."),))
    meta = session.meta
    lines = [
        f"Session:  {session.name}",
        f"Profile:  {session.profile}",
        f"State:    {session.state(now)}",
        f"Started:  {meta.get('started_at') or '-'}" + (f", {meta['start_reason']}" if meta.get("start_reason") else ""),
        f"Ended:    {meta.get('ended_at') or '-'}" + (f", {meta['end_reason']}" if meta.get("end_reason") else ""),
        f"Length:   {_length(session, now)}",
        f"Source:   {meta.get('source') or '-'}",
        f"Flights:  {', '.join(session.flights) or 'none'}",
        f"Size:     {_size(session.size)} in {_plural(len(session.files), 'file')}",
    ]
    if _remote(args):
        here = local_copy(session, flight_data.local_root(args))
        lines.append(f"Here:     {flight_data.shown(here) if here else 'not on this computer (or changed since)'}")
    groups: dict[str, list[int]] = {}
    for name, size in session.files:
        groups.setdefault(name.split("/", 1)[0] if "/" in name else ".", []).append(size)
    rows = [["FOLDER", "FILES", "SIZE"]] + [[group, str(len(sizes)), _size(sum(sizes))]
                                           for group, sizes in sorted(groups.items())]
    lines += ["", *_table(rows)]
    return _result(Outcome.SUCCESS, "III_LOGS_INFO", f"Session {session.name} ({session.profile}).",
                   action="info", args=args, display="\n".join(lines),
                   payload={"session": {"id": session.id, "meta": meta, "flights": list(session.flights),
                                        "files": [list(f) for f in session.files]}})


def copy_session(args: argparse.Namespace, session: Session, target: Path, on_bytes: Callable[[int], None]) -> None:
    try:
        flight_data.rsync(f"iii@{_host(args)}", f"{ROOT}/{session.id}/", target, on_bytes)
    except flight_data.CopyError as exc:
        raise HostError(str(exc)) from None


def select_for_pull(args: argparse.Namespace, sessions: list[Session], root: Path,
                    now: float) -> tuple[list[Session], list[Session], list[str]]:
    notes: list[str] = []
    chosen = _filtered(args, sessions)
    if getattr(args, "name", None):
        named = []
        for name in args.name:
            session, problem = resolve(sessions, name)
            if session is None:
                notes.append(problem)
            elif session not in named:
                named.append(session)
        chosen = [s for s in chosen if s in named]
    if getattr(args, "latest", False):
        chosen = chosen[-1:]
    to_pull = [s for s in chosen if getattr(args, "repull", False) or local_copy(s, root) is None]
    skipped = [s for s in chosen if s not in to_pull]
    return to_pull, skipped, notes


def pull_sessions(args: argparse.Namespace, sessions: list[Session], now: float, root: Path,
                  progress: Progress, clock: Callable[[], float]) -> tuple[list[Session], list[tuple[Session, str]]]:
    """Copy ``sessions`` into the mirror; the pulled ones and the failures."""
    pulled: list[Session] = []
    failed: list[tuple[Session, str]] = []
    width = len(str(len(sessions)))
    for index, session in enumerate(sessions, start=1):
        prefix = f"  [{index:>{width}}/{len(sessions)}] logs {session.profile}/{session.leaf}"
        target = root / session.id
        began = clock()

        def report(done: int, session=session, prefix=prefix, began=began) -> None:
            elapsed = clock() - began
            fraction = done / session.size if session.size else 1.0
            rate = done / elapsed if elapsed > 0.5 else 0.0
            progress.update(f"{prefix} {_bar(fraction)} {fraction * 100:3.0f}%  "
                            f"{done / 1e6:6.1f}/{session.size / 1e6:.1f} MB  {rate / 1e6:5.1f} MB/s")

        try:
            report(0)
            # rsync updates the mirror in place: a running session pulled
            # again only brings what was added.
            copy_session(args, session, target, report)
        except (HostError, OSError) as exc:
            failed.append((session, str(exc)))
            progress.line(f"{prefix}  FAILED: {exc}")
            continue
        pulled.append(session)
        note = " (running: a snapshot)" if session.state(now) == "running" else ""
        progress.line(f"{prefix}  {_size(session.size):>9} in {_duration(clock() - began)}{note}")
    return pulled, failed


def pull(args: argparse.Namespace, *, clock: Callable[[], float] = time.monotonic) -> CommandResult:
    if not _remote(args):
        return _result(Outcome.USAGE_ERROR, "III_LOGS_PULL_LOCAL",
                       "Pull session logs from the ground computer; on the runtime host they are already here.",
                       action="pull", args=args,
                       next_actions=(NextAction(("iii", "logs", "list"), "See the sessions on this host."),))
    root = flight_data.local_root(args)
    if root is None:
        return _result(Outcome.USAGE_ERROR, "III_LOGS_NO_WORKSPACE", "No III workspace found for flight-data/.",
                       action="pull", args=args,
                       findings=(Finding("III_LOGS_NO_WORKSPACE", "run the command inside the workspace, or give --dest"),),
                       next_actions=(NextAction(("iii", "logs", "pull", "--help"), "See the options."),))
    try:
        sessions, now = read_sessions(args)
    except HostError as exc:
        return _host_unavailable("pull", args, exc)
    to_pull, skipped, notes = select_for_pull(args, sessions, root, now)
    findings = [Finding("III_LOGS_NOT_PULLED", note, severity="warning") for note in notes]
    shown = flight_data.shown(root)
    if not to_pull:
        summary = (f"Nothing to pull: the {_plural(len(skipped), 'selected session')} "
                   f"{'is' if len(skipped) == 1 else 'are'} already in {shown}."
                   if skipped else "No session matches the selection.")
        return _result(Outcome.WARNING if notes else Outcome.SUCCESS, "III_LOGS_UP_TO_DATE", summary,
                       action="pull", args=args, findings=findings, terminal="Use --repull to copy a session again.")
    progress = Progress(getattr(args, "_iii_progress_stream", None), clock=clock)
    progress.line(f"Pulling {_plural(len(to_pull), 'session')} ({_size(sum(s.size for s in to_pull))}) from "
                  f"{_host(args)} into {shown}" + (f"; {len(skipped)} already there" if skipped else "") + ".")
    started = clock()
    try:
        pulled, failed = pull_sessions(args, to_pull, now, root, progress, clock)
    except KeyboardInterrupt:
        progress.line("  Interrupted; the session in progress stays partly copied and completes next time.")
        return _result(Outcome.INTERRUPTED, "III_LOGS_PULL_INTERRUPTED", "The pull was interrupted.",
                       action="pull", args=args,
                       next_actions=(NextAction(("iii", "logs", "pull"), "Pull the rest."),))
    findings += [Finding("III_LOGS_PULL_FAILED", f"{s.id}: {why}") for s, why in failed]
    summary = (f"Pulled {_plural(len(pulled), 'session')} ({_size(sum(s.size for s in pulled))}) into {shown} "
               f"in {_duration(clock() - started)}" + (f"; {len(skipped)} were already there" if skipped else "") + ".")
    if failed and pulled:
        outcome, code = Outcome.PARTIAL, "III_LOGS_PULL_PARTIAL"
    elif failed:
        outcome, code, summary = Outcome.FAILED, "III_LOGS_PULL_FAILED", f"No session was pulled from {_host(args)}."
    else:
        outcome, code = (Outcome.WARNING if notes else Outcome.SUCCESS), "III_LOGS_PULLED"
    return _result(outcome, code, summary, action="pull", args=args, findings=findings,
                   next_actions=(NextAction(("iii", "logs", "pull"), "Retry."),) if failed else (),
                   terminal="The session logs are on this computer; the host keeps its copies.",
                   payload={"destination": str(root), "pulled": [s.id for s in pulled],
                            "skipped": [s.id for s in skipped],
                            "failed": [{"id": s.id, "error": why} for s, why in failed]})


# ------------------------------------------------------- delete and clear


def _doomed(args: argparse.Namespace, sessions: list[Session], now: float) -> tuple[list[Session], list[str]]:
    notes: list[str] = []
    if args.logs_action == "delete":
        chosen: list[Session] = []
        for name in args.names:
            session, problem = resolve(sessions, name)
            if session is None:
                notes.append(problem)
            elif session not in chosen:
                chosen.append(session)
    else:
        chosen = _filtered(args, sessions)
    running = [s for s in chosen if s.state(now) == "running"]
    notes += [f"{s.id} is running; it is kept" for s in running]
    return [s for s in chosen if s not in running], notes


def plan_deletion(args: argparse.Namespace) -> dict[str, Any]:
    stream = getattr(args, "_iii_progress_stream", None) or sys.stderr
    try:
        sessions, now = read_sessions(args)
    except HostError as exc:
        raise RuntimeError(str(exc)) from None
    doomed, notes = _doomed(args, sessions, now)
    for note in notes:
        print(f"Note: {note}.", file=stream)
    if not doomed:
        raise RuntimeError("no session to delete" + (f" ({'; '.join(notes)})" if notes else ""))
    root = flight_data.local_root(args) if _remote(args) else None
    unpulled = [s for s in doomed if root is None or local_copy(s, root) is None]
    rows = [["SESSION", "SIZE", "STATE", "ON THIS COMPUTER"]] + [
        [s.id, _size(s.size), s.state(now), ("NO" if s in unpulled else "yes") if root is not None else "unknown"]
        for s in doomed]
    lines = [f"To delete on {_where(args)}: {_plural(len(doomed), 'session')} "
             f"({_size(sum(s.size for s in doomed))}).", *("  " + line for line in _table(rows))]
    if root is None:
        lines.append("WARNING: this cannot tell which sessions were pulled; run it from the ground computer "
                     "to check. Deleted logs cannot be recovered.")
    elif unpulled:
        lines.append(f"WARNING: {_plural(len(unpulled), 'session')} ({_size(sum(s.size for s in unpulled))}) "
                     f"{'is' if len(unpulled) == 1 else 'are'} NOT on this computer (or changed since) and will be "
                     "lost for good. Pull first with 'iii logs pull' to keep them.")
    else:
        lines.append(f"Every one of them is in {flight_data.shown(root)}.")
    print("\n".join(lines), file=stream, flush=True)
    return {"schema": "iii.session-logs-deletion/v1", "host": _where(args), "ids": [s.id for s in doomed],
            "unpulled": [s.id for s in unpulled] if root is not None else None,
            "size": sum(s.size for s in doomed)}


def delete(args: argparse.Namespace) -> CommandResult:
    action = args.logs_action
    retained = dict(args._iii_retained_plan["preflight"])
    try:
        outcome_data = delete_on_host(args, list(retained["ids"]))
    except HostError as exc:
        return _result(Outcome.FAILED, "III_LOGS_DELETE_FAILED", f"No session was deleted on {_where(args)}.",
                       action=action, args=args, findings=(Finding("III_LOGS_DELETE_FAILED", str(exc)),),
                       next_actions=(NextAction(("iii", "logs", "list"), "See what is there."),))
    deleted = list(outcome_data.get("deleted", []))
    refused = [(str(sid), str(why)) for sid, why in outcome_data.get("refused", [])]
    findings = [Finding("III_LOGS_KEPT", f"{sid}: {why}", severity="warning") for sid, why in refused]
    summary = (f"Deleted {_plural(len(deleted), 'session')} ({_size(int(outcome_data.get('freed', 0)))}) "
               f"on {_where(args)}; {_size(int(outcome_data.get('free', 0)))} free.")
    if refused and deleted:
        outcome, code = Outcome.PARTIAL, "III_LOGS_DELETE_PARTIAL"
    elif refused:
        outcome, code, summary = Outcome.FAILED, "III_LOGS_DELETE_FAILED", f"No session was deleted on {_where(args)}."
    else:
        outcome, code = Outcome.SUCCESS, "III_LOGS_DELETED"
    return _result(outcome, code, summary, action=action, args=args, findings=findings,
                   terminal="The deleted sessions are gone from the host.",
                   payload={"deleted": deleted, "refused": [list(r) for r in refused]})


def initialize(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="logs_action", required=True)

    def where(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--dest", default=None, help="the flight data mirror (default: flight-data/ in the workspace)")

    def window(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--since", help="only sessions started on or after this UTC date or time (YYYY-MM-DD)")

    list_parser = subparsers.add_parser("list", help="the host's sessions: length, size, flights, how they ended, "
                                                     "and whether they are here")
    list_parser.set_defaults(func=list_sessions, _iii_mutating=False)
    window(list_parser)
    where(list_parser)

    info_parser = subparsers.add_parser("info", help="one session: start, end, flights, and its log folders")
    info_parser.set_defaults(func=info, _iii_mutating=False)
    info_parser.add_argument("name", help="the session, as 'iii logs list' shows it, or its full id")
    where(info_parser)

    pull_parser = subparsers.add_parser("pull", help="copy sessions to the same path under flight-data/ here "
                                                     "(default: every one not here yet)")
    pull_parser.set_defaults(func=pull, _iii_mutating=False)
    pull_parser.add_argument("--latest", action="store_true", help="only the newest session")
    pull_parser.add_argument("--name", action="append", help="a session by name or id (repeatable)")
    window(pull_parser)
    pull_parser.add_argument("--repull", action="store_true", help="copy selected sessions again even if here")
    where(pull_parser)

    delete_parser = subparsers.add_parser("delete", help="delete sessions on the host, after a confirmation that "
                                                         "names any not pulled yet")
    delete_parser.set_defaults(func=delete, _iii_mutating=True, _iii_plan_provider=plan_deletion)
    delete_parser.add_argument("names", nargs="+", metavar="name", help="a session by name or id")
    where(delete_parser)

    clear_parser = subparsers.add_parser("clear", help="delete every ended session on the host (or a selection), "
                                                       "after a confirmation")
    clear_parser.set_defaults(func=delete, _iii_mutating=True, _iii_plan_provider=plan_deletion)
    window(clear_parser)
    clear_parser.add_argument("--before", help="only sessions started before this UTC date or time (YYYY-MM-DD)")
    where(clear_parser)
