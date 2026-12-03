"""``iii flight-data status|list|info|pull|clear``: flights and what they left.

One record per flight (see docs/flight-data.md and ``flight_data``): a flight
runs from III boot, or the previous cut, to the next cut (disarmed with no
mission running and not perched on a cable). ``status`` asks the Runtime API
for the system daemon's flight data state (the open flight, recording, PX4 log
download, auto stop, storage). ``list``, ``info``, ``pull`` and ``clear`` read
the flights with a short Python helper on the runtime host, or here for SIM.
A flight without a takeoff is "not flown": kept, marked, and skipped by
``--latest``.
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Sequence

import yaml

from . import flight_data
from .flight_data import SSH_OPTIONS, Progress, _bar, _duration, _mb
from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiClient, RuntimeApiError

# argv: list <root> prints the flights as one JSON document;
# timeline <root> <path> prints one flight's record and timeline;
# delete <root> <path>... deletes closed flights.
HOST_HELPER = r'''
import json, os, re, shutil, sys, time
mode, root = sys.argv[1], os.path.realpath(sys.argv[2])
try:
    import yaml
except ImportError:
    yaml = None
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def load(path):
    if yaml is None or not os.path.isfile(path):
        return {}
    try:
        with open(path) as stream:
            data = yaml.safe_load(stream) or {}
    except Exception as exc:
        return {"_error": str(exc)}
    return {k: v for k, v in data.items()} if isinstance(data, dict) else {}


def plain(value):
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def walk(path):
    files, partial = [], False
    for directory, _, names in os.walk(path):
        for name in sorted(names):
            full = os.path.join(directory, name)
            try:
                size = os.stat(full).st_size
            except OSError:
                continue
            if name.endswith((".part", ".part.cancelled")):
                partial = True
                continue
            files.append([os.path.relpath(full, path), size])
    return sorted(files), partial


def flights():
    found = []
    for profile in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        base = os.path.join(root, profile)
        if profile.startswith(".") or not os.path.isdir(base):
            continue
        records = []
        for date in sorted(os.listdir(base)):
            day = os.path.join(base, date)
            if not DATE.match(date) or not os.path.isdir(day):
                continue
            for name in sorted(os.listdir(day)):
                path = os.path.join(day, name)
                if os.path.isfile(os.path.join(path, "flight.yaml")):
                    records.append(f"{profile}/{date}/{name}")
        # Only the newest flight without an end can be the open one.
        newest_open = records[-1] if records and not load(os.path.join(root, records[-1], "flight.yaml")).get("ended_at") else None
        for record in records:
            found.append((record, record == newest_open))
        if os.path.isdir(os.path.join(base, "unknown", "px4")):
            found.append((f"{profile}/unknown", False))
    return found


def describe(rel, is_open):
    path = os.path.join(root, rel)
    files, partial = walk(path)
    return {"path": rel, "open": is_open, "meta": plain(load(os.path.join(path, "flight.yaml"))),
            "files": files, "size": sum(size for _, size in files), "partial": partial}


if mode == "list":
    print(json.dumps({"now": time.time(), "flights": [describe(rel, is_open) for rel, is_open in flights()]}))
elif mode == "timeline":
    rel = sys.argv[3]
    path = os.path.join(root, rel)
    events = []
    try:
        with open(os.path.join(path, "timeline.jsonl")) as stream:
            for line in stream:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    print(json.dumps({"meta": plain(load(os.path.join(path, "flight.yaml"))), "events": events[-20000:]}))
elif mode == "delete":
    known = dict(flights())
    deleted, refused, freed = [], [], 0
    for rel in sys.argv[3:]:
        path = os.path.realpath(os.path.join(root, rel))
        if rel not in known or not path.startswith(root + os.sep):
            refused.append([rel, "no such flight"])
            continue
        if known[rel]:
            refused.append([rel, "it is the open flight"])
            continue
        record = describe(rel, False)
        if record["partial"]:
            refused.append([rel, "a PX4 log is still downloading into it"])
            continue
        shutil.rmtree(path)
        deleted.append(rel)
        freed += record["size"]
        day = os.path.dirname(path)
        if DATE.match(os.path.basename(day)) and os.path.isdir(day) and not os.listdir(day):
            os.rmdir(day)
    print(json.dumps({"deleted": deleted, "refused": refused, "freed": freed,
                      "free": shutil.disk_usage(root).free if os.path.isdir(root) else 0}))
'''


@dataclass(frozen=True)
class Flight:
    path: str
    open: bool
    files: tuple[tuple[str, int], ...]
    size: int
    partial: bool
    meta: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)

    @staticmethod
    def from_json(value: dict[str, Any]) -> "Flight":
        return Flight(
            path=str(value["path"]), open=bool(value.get("open")),
            files=tuple((str(n), int(s)) for n, s in value.get("files", [])), size=int(value.get("size", 0)),
            partial=bool(value.get("partial")), meta=dict(value.get("meta") or {}),
        )

    @property
    def profile(self) -> str:
        return self.path.split("/", 1)[0]

    @property
    def id(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def unknown(self) -> bool:
        """The PX4 logs no flight claims (``<profile>/unknown``)."""
        return self.id == "unknown"

    @property
    def started(self) -> datetime | None:
        return parse_time(self.meta.get("started_at")) or parse_id(self.id)

    @property
    def ended(self) -> datetime | None:
        return parse_time(self.meta.get("ended_at"))

    @property
    def state(self) -> str:
        if self.unknown:
            return "-"
        if self.open:
            return "open"
        return "closed" if self.ended else "cut off"

    @property
    def takeoffs(self) -> int:
        return int(self.meta.get("takeoffs") or 0)

    @property
    def flown(self) -> bool:
        """A takeoff happened (an open flight counts once it has taken off)."""
        return bool(self.meta.get("flown")) or self.takeoffs > 0

    @property
    def px4_logs(self) -> list[dict[str, Any]]:
        return [dict(entry) for entry in (self.meta.get("px4_logs") or []) if isinstance(entry, dict)]

    @property
    def px4_downloading(self) -> bool:
        return self.partial or any(e.get("state") in ("pending", "downloading") for e in self.px4_logs)

    def length(self, now: float) -> float | None:
        if self.started is None:
            return None
        end = self.ended.timestamp() if self.ended else (now if self.open else None)
        return None if end is None else max(0.0, end - self.started.timestamp())


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_id(value: str) -> datetime | None:
    try:
        return datetime.strptime(value[:20], "%Y-%m-%d_%H-%M-%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _order(flight: Flight) -> tuple[datetime, str]:
    return (flight.started or datetime.min.replace(tzinfo=timezone.utc), flight.path)


class HostError(RuntimeError):
    """The runtime host could not be read, changed or copied from."""


# --------------------------------------------------------------- the host


def _root(args: argparse.Namespace) -> str:
    if flight_data.remote(args):
        return flight_data.REMOTE_ROOT
    local = flight_data.local_root(args)
    return str(local) if local is not None else flight_data.REMOTE_ROOT


def _run_helper(args: argparse.Namespace, helper_args: Sequence[str], what: str) -> dict[str, Any]:
    if flight_data.remote(args):
        command = ["ssh", "-T", *SSH_OPTIONS, f"iii@{flight_data.host(args)}", "python3 - " + shlex.join(helper_args)]
    else:
        command = [sys.executable or "python3", "-", *helper_args]
    try:
        completed = subprocess.run(command, input=HOST_HELPER, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise HostError(f"{what} on {flight_data.where(args)} timed out") from exc
    for line in reversed(completed.stdout.splitlines()):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    stderr = [l for l in completed.stderr.splitlines() if l.strip() and "setlocale" not in l]
    raise HostError(f"{what} on {flight_data.where(args)} failed"
                    + (f": {stderr[-1]}" if stderr else f" (exit status {completed.returncode})"))


def read_flights(args: argparse.Namespace) -> tuple[list[Flight], float]:
    data = _run_helper(args, ["list", _root(args)], "reading the flights")
    return sorted((Flight.from_json(f) for f in data.get("flights", [])), key=_order), \
        float(data.get("now", time.time()))


def read_timeline(args: argparse.Namespace, flight: Flight) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = _run_helper(args, ["timeline", _root(args), flight.path], "reading the timeline")
    return dict(data.get("meta") or {}), [e for e in data.get("events", []) if isinstance(e, dict)]


def delete_on_host(args: argparse.Namespace, paths: Sequence[str]) -> dict[str, Any]:
    return _run_helper(args, ["delete", _root(args), *paths], "deleting flights")


def _renamed_from(flight_dir: Path) -> set[str]:
    """The earlier ids of a flight: its timeline's ``flight_renamed`` events."""
    try:
        lines = (flight_dir / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    origins = set()
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "flight_renamed" and event.get("previous_id"):
            origins.add(str(event["previous_id"]))
    return origins


def _local_bags(flight_dir: Path) -> set[tuple[str, int]]:
    return {(p.relative_to(flight_dir).as_posix(), p.stat().st_size) for p in flight_dir.glob("rosbag*/*.mcap")}


def stale_renamed_copies(flights: list[Flight], root: Path) -> list[tuple[Path, Flight]]:
    """Copies here of flights the host has renamed (re-dated) since they were pulled.

    A copy is the same flight as a host flight when both come from the same
    earlier id (``flight_renamed``), follow the same flight (``previous``) and
    hold the same bag files; the host no longer has the copy's path.
    """
    on_host = {f.path for f in flights}
    renamed = []
    for flight in flights:
        if flight.unknown or flight.open:
            continue
        origins = _renamed_from(root / flight.path)
        if origins:
            bags = {(name, size) for name, size in flight.files if name.startswith("rosbag") and name.endswith(".mcap")}
            renamed.append((flight, origins, bags))
    stale = []
    for record in sorted(root.glob("*/*/*/flight.yaml")):
        local = record.parent
        if local.relative_to(root).as_posix() in on_host:
            continue
        try:
            meta = yaml.safe_load(record.read_text(encoding="utf-8")) or {}
            bags = _local_bags(local)
        except (OSError, yaml.YAMLError):
            continue
        origins = _renamed_from(local) | {local.name}
        for flight, host_origins, host_bags in renamed:
            if (flight.profile == local.parts[-3] and origins & host_origins
                    and meta.get("previous") == flight.meta.get("previous") and bags == host_bags):
                stale.append((local, flight))
                break
    return stale


def _same_file(a: Path, b: Path) -> bool:
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        with a.open("rb") as first, b.open("rb") as second:
            while True:
                left, right = first.read(1 << 20), second.read(1 << 20)
                if left != right:
                    return False
                if not left:
                    return True
    except OSError:
        return False


def stale_renamed_logs(flights: list[Flight], root: Path) -> list[tuple[Path, str]]:
    """PX4 logs here under a name the host renamed (to the log's creation time):
    the same file is here under its host name too."""
    stale = []
    for flight in flights:
        here = root / flight.path
        host = {name for name, _ in flight.files if name.startswith("px4/") and name.endswith(".ulg")}
        if not host or not (here / "px4").is_dir():
            continue
        for local in sorted((here / "px4").rglob("*.ulg")):
            name = local.relative_to(here).as_posix()
            if name in host:
                continue
            twin = next((other for other in sorted(host) if _same_file(local, here / other)), None)
            if twin is not None:
                stale.append((local, twin.split("/", 1)[1]))
    return stale


def drop_stale_copies(flights: list[Flight], root: Path) -> list[str]:
    """Delete stale copies of flights and PX4 logs the host renamed; one line per copy."""
    lines = []
    for local, flight in stale_renamed_copies(flights, root):
        shutil.rmtree(local)
        with contextlib.suppress(OSError):
            local.parent.rmdir()  # an emptied date folder
        lines.append(f"removed {local.relative_to(root).as_posix()}: the host renamed it to {flight.id}")
    for local, name in stale_renamed_logs(flights, root):
        local.unlink()
        lines.append(f"removed {local.relative_to(root).as_posix()}: the host renamed it to {name}")
    return lines


def local_copy(flight: Flight, root: Path | None) -> Path | None:
    """The complete copy of ``flight`` in the mirror at ``root``, if there is one."""
    path = None if root is None else root / flight.path
    if path is None or not path.is_dir():
        return None
    local = {str(p.relative_to(path)): p.stat().st_size for p in path.rglob("*")
             if p.is_file() and not p.name.endswith((".part", ".part.cancelled"))}
    return path if local == dict(flight.files) else None


# ---------------------------------------------------------------- timeline


@dataclass(frozen=True)
class Segment:
    kind: str
    start: datetime | None
    end: datetime | None
    detail: str = ""


def segments(meta: dict[str, Any], events: Sequence[dict[str, Any]]) -> list[Segment]:
    """Ground before the first arm, each airborne stretch, each mission run, each custom operation."""
    started = parse_time(meta.get("started_at"))
    ended = parse_time(meta.get("ended_at"))
    out: list[Segment] = []
    first_arm = next((parse_time(e.get("t")) for e in events if e.get("event") == "armed"), None)
    out.append(Segment("ground", started, first_arm or ended,
                       "before the first arm" if first_arm else "never armed"))
    open_since: dict[str, tuple[datetime | None, str]] = {}
    for event in events:
        name, when = str(event.get("event")), parse_time(event.get("t"))
        if name == "takeoff":
            open_since["air"] = (when, "")
        elif name == "landed" and "air" in open_since:
            out.append(Segment("airborne", open_since.pop("air")[0], when))
        elif name == "mission_started":
            open_since["mission"] = (when, str(event.get("mission_id") or "?"))
        elif name == "mission_ended" and "mission" in open_since:
            since, mission = open_since.pop("mission")
            result = f" ({event['result']})" if event.get("result") else ""
            out.append(Segment("mission", since, when, mission + result))
        elif name == "custom_operation_started":
            open_since["custom"] = (when, str(event.get("operation_id") or ""))
        elif name == "custom_operation_ended" and "custom" in open_since:
            since, operation = open_since.pop("custom")
            out.append(Segment("custom operation", since, when, operation))
        elif name == "cut_held":
            out.append(Segment("held open", when, None, str(event.get("reason") or "").replace("_", " ")))
        elif name in ("px4_log_staged", "px4_log_download_failed"):
            what = "staged" if name == "px4_log_staged" else f"failed: {event.get('error')}"
            out.append(Segment("PX4 log", when, None, f"{event.get('file')} {what}"))
        elif name == "px4_log_started_before_flight":
            out.append(Segment("PX4 log", parse_time(event.get("log_start") or event.get("px4_boot")), None,
                               "started before this flight (PX4 booted before III)"))
        elif name == "auto_stop":
            out.append(Segment("auto stop", when, None, f"stopped {len(event.get('stopped') or [])} nodes"))
        elif name == "error":
            out.append(Segment("error", when, None, str(event.get("detail") or "")))
    for key, (since, detail) in open_since.items():
        label = {"air": "airborne", "mission": "mission", "custom": "custom operation"}[key]
        out.append(Segment(label, since, None, (detail + " ").strip() + " (no end recorded)"))
    return sorted(out, key=lambda s: s.start or datetime.min.replace(tzinfo=timezone.utc))


# ------------------------------------------------------------- formatting


def _size(size: float) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else _mb(size)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _clock(value: datetime | None) -> str:
    return value.strftime("%H:%M:%S") if value else "-"


def _table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]) - 1)]
    return [("  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[-1]).rstrip()
            for row in rows]


def _px4_cell(flight: Flight) -> str:
    logs = flight.px4_logs
    staged = sum(1 for e in logs if e.get("state") == "staged")
    if flight.px4_downloading:
        return f"{staged} + downloading"
    return str(staged) if logs else "-"


def _result(outcome: Outcome, code: str, summary: str, *, action: str, args: argparse.Namespace,
            display: str = "", findings: Sequence[Finding] = (), next_actions: Sequence[NextAction] = (),
            payload: dict[str, Any] | None = None, terminal: str = "Nothing was changed.") -> CommandResult:
    return CommandResult(
        command=f"iii flight-data {action}", outcome=outcome, summary=summary, code=code,
        target=flight_data.host(args) if flight_data.remote(args) else None, findings=tuple(findings),
        next_actions=tuple(next_actions), terminal_reason=None if next_actions else terminal,
        payload_schema="iii.flight-data/v2", payload={"display": display, **(payload or {})},
    )


def _unavailable(action: str, args: argparse.Namespace, exc: Exception) -> CommandResult:
    return _result(Outcome.FAILED, "III_FLIGHT_DATA_HOST_UNAVAILABLE",
                   f"The flights on {flight_data.where(args)} could not be read.", action=action, args=args,
                   findings=(Finding("III_FLIGHT_DATA_HOST_UNAVAILABLE", str(exc)),),
                   next_actions=(NextAction(("iii", "host", "inspect", "--host", flight_data.host(args)),
                                            "Check the host is reachable."),))


# ---------------------------------------------------------------- selection


def resolve(flights: Sequence[Flight], name: str) -> tuple[Flight | None, str]:
    name = name.strip("/")
    if name == "latest":
        flown = [f for f in flights if f.flown and not f.unknown]
        return (flown[-1], "") if flown else (None, "no flown flight yet")
    for match in ([f for f in flights if f.path == name], [f for f in flights if f.id == name]):
        if len(match) == 1:
            return match[0], ""
        if match:
            return None, f"{name} is ambiguous: " + ", ".join(f.path for f in match)
    return None, f"no flight named {name}"


def _filtered(args: argparse.Namespace, flights: Sequence[Flight]) -> list[Flight]:
    chosen = sorted(flights, key=_order)
    since = parse_time(getattr(args, "since", None))
    if since is not None:
        chosen = [f for f in chosen if f.started is not None and f.started >= since]
    before = parse_time(getattr(args, "before", None))
    if before is not None:
        chosen = [f for f in chosen if f.started is not None and f.started < before]
    return chosen


# ---------------------------------------------------------------- commands


def _api(args: argparse.Namespace) -> RuntimeApiClient:
    env = flight_data.environment(args)
    port = env.get("III_RUNTIME_API_PORT", "8765")
    if flight_data.remote(args):
        return RuntimeApiClient(base_url=f"http://{flight_data.host(args)}:{port}", timeout_seconds=6.0)
    return RuntimeApiClient(base_url=env.get("III_RUNTIME_API_URL") or f"http://127.0.0.1:{port}",
                            timeout_seconds=6.0)


def px4_log_line(px4_log: dict[str, Any]) -> str:
    state = str(px4_log.get("state") or "unknown")
    if state in ("downloading", "backfilling", "draining") and px4_log.get("file"):
        progress = float(px4_log.get("progress") or 0.0)
        eta = px4_log.get("eta_seconds")
        line = (f"{state.replace('_', ' ')} {px4_log['file']} {_bar(progress, 16)} {progress * 100:3.0f}%"
                + (f", {_duration(float(eta))} left" if eta is not None else ""))
        if px4_log.get("blocking"):
            line += " (III commands wait for it)"
    else:
        line = str(px4_log.get("detail") or state.replace("_", " "))
    if px4_log.get("pending_count"):
        line += f"; {px4_log['pending_count']} older log(s) to back-fill"
    return line


def render_status(state: dict[str, Any], now: float) -> tuple[str, list[str], list[str]]:
    lines: list[str] = []
    problems: list[str] = []
    flight = state.get("flight") or {}
    if flight:
        since = parse_time(flight.get("started_at"))
        vehicle = ("armed" if flight.get("armed") else "disarmed") + (", in the air" if flight.get("in_air") else "")
        if flight.get("mission_active"):
            vehicle += f", mission {flight.get('mission_id') or ''}".rstrip()
        if flight.get("cut_hold"):
            vehicle += f"; held open ({str(flight['cut_hold']).replace('_', ' ')})"
        lines += [
            f"Flight:      {flight.get('id')} since {_clock(since)} UTC"
            + (f" ({_duration(now - since.timestamp())})" if since else "")
            + ("; clock not synchronized yet, renamed once it is" if flight.get("clock_synchronized") is False else ""),
            f"Vehicle:     {vehicle}",
            f"So far:      {_plural(int(flight.get('takeoffs') or 0), 'takeoff')}, "
            f"{_duration(float(flight.get('airborne_seconds') or 0))} airborne"
            + (f", missions {', '.join(flight.get('missions') or [])}" if flight.get("missions") else ""),
        ]
    else:
        lines.append("Flight:      none open")
    last_flight = state.get("last_flight") or {}
    if last_flight:
        started, ended = parse_time(last_flight.get("started_at")), parse_time(last_flight.get("ended_at"))
        span = f"{_clock(started)}-{_clock(ended)} UTC" if started and ended else f"from {_clock(started)} UTC, cut off"
        if last_flight.get("flown"):
            what = (f"flown, {_plural(int(last_flight.get('takeoffs') or 0), 'takeoff')}, "
                    f"{_duration(float(last_flight.get('airborne_seconds') or 0))} airborne")
            if last_flight.get("missions"):
                what += f", missions {', '.join(last_flight['missions'])}"
        else:
            what = "not flown"
        logs = last_flight.get("px4_logs") or []
        staged = sum(1 for entry in logs if entry.get("state") == "staged")
        what += f"; PX4 logs {staged}" + (f" + {len(logs) - staged} downloading" if len(logs) > staged else "")
        lines.append(f"Last flight: {last_flight.get('id')} {span}: {what}")
    recording = state.get("recording") or {}
    lines.append("Recording:   " + (f"active, {_size(int(recording.get('size_bytes') or 0))}, "
                                    f"{recording.get('topic_count') or 0} topics" if recording.get("active") else "off"))
    if recording.get("error"):
        problems.append(f"recording: {recording['error']}")
    link = state.get("px4_link") or {}
    lines.append("PX4 link:    " + ("connected" if link.get("connected") else f"not connected {link.get('error') or ''}".rstrip()))
    px4_log = state.get("px4_log") or {}
    lines.append(f"PX4 logs:    {px4_log_line(px4_log)}")
    if px4_log.get("last_staged"):
        last = px4_log["last_staged"]
        where = last.get("flight_id") or "unknown/px4 (no flight)"
        lines.append(f"             last staged {last.get('file')} into {where}")
    if px4_log.get("last_error"):
        problems.append(f"PX4 log download: {px4_log['last_error']}")
    auto = state.get("auto_stop") or {}
    if auto:
        last = auto.get("last") or {}
        lines.append("Auto stop:   " + ("on" if auto.get("enabled") else "off")
                     + (f"; last {last.get('result')} at {last.get('at')}" if last else ""))
    storage = state.get("storage") or {}
    if storage:
        lines.append(f"Storage:     {_size(int(storage.get('used_bytes') or 0))} of "
                     f"{_size(int(storage.get('budget_bytes') or 0))}; {_size(int(storage.get('free_bytes') or 0))} free")
    summary = (f"Flight {flight.get('id')} open" if flight else "No flight open")
    if px4_log.get("blocking"):
        summary += "; a PX4 log is downloading"
    return summary + ".", lines + [f"Problem:     {p}" for p in problems], problems


def status(args: argparse.Namespace, *, clock: Callable[[], float] = time.time) -> CommandResult:
    try:
        state = _api(args).flight_data_status()
    except (RuntimeApiError, OSError, ValueError) as exc:
        state = {"available": False, "error": str(exc)}
    if not isinstance(state, dict) or state.get("available") is False:
        detail = str((state or {}).get("error") if isinstance(state, dict) else state)
        return _result(Outcome.FAILED, "III_FLIGHT_DATA_STATUS_UNAVAILABLE",
                       "The flight data state could not be read from the Runtime API.", action="status", args=args,
                       findings=(Finding("III_FLIGHT_DATA_STATUS_UNAVAILABLE", detail),),
                       next_actions=(NextAction(("iii", "system", "status"), "Check the runtime."),))
    summary, lines, problems = render_status(state, clock())
    return _result(Outcome.WARNING if problems else Outcome.SUCCESS, "III_FLIGHT_DATA_STATUS", summary,
                   action="status", args=args, display="\n".join(lines),
                   findings=tuple(Finding("III_FLIGHT_DATA_PROBLEM", p, severity="warning") for p in problems),
                   next_actions=(NextAction(("iii", "flight-data", "list"), "See the flights."),),
                   payload={"state": state})


def list_flights(args: argparse.Namespace) -> CommandResult:
    try:
        flights, now = read_flights(args)
    except HostError as exc:
        return _unavailable("list", args, exc)
    root = flight_data.local_root(args) if flight_data.remote(args) else None
    shown = [f for f in _filtered(args, flights) if not (getattr(args, "flown", False) and not f.flown)]
    profiles = sorted({f.profile for f in shown})
    several = len(profiles) > 1
    rows = [["FLIGHT", *(["PROFILE"] if several else []), "LENGTH", "FLOWN", "AIRBORNE", "MISSIONS", "PX4 LOGS",
             "SIZE", "STATE", "ON THIS COMPUTER" if root is not None else ""]]
    missing: list[Flight] = []
    for flight in shown:
        here = local_copy(flight, root) if root is not None else None
        if root is not None and here is None and not flight.open:
            missing.append(flight)
        length = flight.length(now)
        rows.append([
            "(unattributed PX4 logs)" if flight.unknown else flight.id, *([flight.profile] if several else []),
            _duration(length) if length is not None else "-",
            "-" if flight.unknown else ("yes" if flight.flown else ("so far no" if flight.open else "not flown")),
            _duration(float(flight.meta.get("airborne_seconds") or 0)) if flight.flown else "-",
            ", ".join(flight.meta.get("missions") or []) or "-", _px4_cell(flight), _size(flight.size), flight.state,
            ("yes" if here else ("partly" if (root / flight.path).is_dir() else "-")) if root is not None else "",
        ])
    lines = _table(rows) if shown else ["No flights." if not flights else "No flight matches the selection."]
    actions: list[NextAction] = []
    if missing:
        lines += ["", f"{_plural(len(missing), 'flight')} ({_size(sum(f.size for f in missing))}) not complete "
                      "on this computer yet."]
        actions.append(NextAction(("iii", "flight-data", "pull"), "Pull the flights not here yet."))
    if any(f.px4_downloading for f in shown):
        lines.append("A PX4 log is still downloading into a flight on the host; pull again once it is staged.")
    if any(f.state == "cut off" for f in shown):
        lines.append("'cut off': the flight never recorded its end (power loss, crash or daemon restart).")
    flown = [f for f in shown if f.flown and not f.unknown]
    summary = (f"{_plural(len(flown), 'flown flight')} and {len([f for f in shown if not f.flown and not f.unknown])} "
               f"not flown on {flight_data.where(args)}"
               + (f" ({', '.join(profiles)}, {_size(sum(f.size for f in shown))})" if profiles else ""))
    return _result(Outcome.SUCCESS, "III_FLIGHT_DATA_LIST", summary + ".", action="list", args=args,
                   display="\n".join(lines), next_actions=actions,
                   payload={"flights": [{"path": f.path, "id": f.id, "profile": f.profile, "state": f.state,
                                         "flown": f.flown, "size": f.size, "px4_logs": f.px4_logs,
                                         "px4_downloading": f.px4_downloading,
                                         "started": f.started.isoformat() if f.started else None,
                                         "missions": f.meta.get("missions") or []} for f in shown]})


def info(args: argparse.Namespace) -> CommandResult:
    try:
        flights, now = read_flights(args)
        flight, problem = resolve(flights, args.name)
        meta, events = read_timeline(args, flight) if flight is not None else ({}, [])
    except HostError as exc:
        return _unavailable("info", args, exc)
    if flight is None:
        return _result(Outcome.REJECTED, "III_FLIGHT_DATA_NOT_FOUND", problem[:1].upper() + problem[1:] + ".",
                       action="info", args=args,
                       next_actions=(NextAction(("iii", "flight-data", "list"), "See the flights."),))
    meta = meta or flight.meta
    length = flight.length(now)
    lines = [
        f"Flight:    {flight.id} ({flight.profile}, {flight.state}"
        + (", not flown" if not flight.flown and not flight.open else "") + ")",
        f"Started:   {meta.get('started_at') or '-'} ({meta.get('start_reason') or '-'})",
        f"Ended:     {meta.get('ended_at') or '-'}" + (f" ({meta['end_reason']})" if meta.get("end_reason") else ""),
        f"Length:    {_duration(length) if length is not None else '-'}; "
        f"{_plural(flight.takeoffs, 'takeoff')}, {_duration(float(meta.get('airborne_seconds') or 0))} airborne",
        f"Missions:  {', '.join(meta.get('missions') or []) or 'none'}",
        "PX4 logs:  " + (", ".join(f"{e.get('file')} ({e.get('state')})" for e in flight.px4_logs) or "none")
        + (" — still downloading on the host" if flight.px4_downloading else ""),
        f"Rosbag:    {_size(int((meta.get('rosbag') or {}).get('size_bytes') or 0))}, "
        f"{(meta.get('rosbag') or {}).get('topic_count') or '?'} topics",
        f"Size:      {_size(flight.size)} in {_plural(len(flight.files), 'file')}",
        f"Source:    {meta.get('source') or '-'}",
    ]
    if flight_data.remote(args):
        here = local_copy(flight, flight_data.local_root(args))
        lines.append(f"Here:      {flight_data.shown(here) if here else 'not complete on this computer'}")
    rows = [["SEGMENT", "FROM", "TO", "LENGTH", "DETAIL"]]
    for segment in segments(meta, events):
        length_s = (segment.end - segment.start).total_seconds() if segment.start and segment.end else None
        rows.append([segment.kind, _clock(segment.start), _clock(segment.end),
                     _duration(length_s) if length_s is not None else "-", segment.detail])
    lines += ["", "Timeline (UTC):", *("  " + line for line in _table(rows))]
    return _result(Outcome.SUCCESS, "III_FLIGHT_DATA_INFO", f"Flight {flight.id} ({flight.profile}).", action="info",
                   args=args, display="\n".join(lines),
                   payload={"flight": {"path": flight.path, "meta": meta, "events": len(events),
                                       "segments": [{"kind": s.kind, "start": s.start.isoformat() if s.start else None,
                                                     "end": s.end.isoformat() if s.end else None, "detail": s.detail}
                                                    for s in segments(meta, events)]}})


def copy_flight(args: argparse.Namespace, flight: Flight, target: Path, on_bytes: Callable[[int], None]) -> None:
    try:
        flight_data.rsync(f"iii@{flight_data.host(args)}", f"{flight_data.REMOTE_ROOT}/{flight.path}/", target, on_bytes)
    except flight_data.CopyError as exc:
        raise HostError(str(exc)) from None


def select_for_pull(args: argparse.Namespace, flights: list[Flight], root: Path) -> tuple[list[Flight], list[Flight], list[str]]:
    notes: list[str] = []
    chosen = [f for f in _filtered(args, flights) if not f.open]
    if not getattr(args, "all", False):
        chosen = [f for f in chosen if f.flown or f.unknown]
    if getattr(args, "name", None):
        named = []
        for name in args.name:
            flight, problem = resolve(flights, name)
            if flight is None:
                notes.append(problem)
            elif flight.open:
                notes.append(f"{flight.id} is the open flight; it is pulled once it has closed")
            elif flight not in named:
                named.append(flight)
        chosen = named
    if getattr(args, "latest", False):
        flown = [f for f in chosen if f.flown and not f.unknown]
        chosen = flown[-1:]
    to_pull = [f for f in chosen if getattr(args, "repull", False) or local_copy(f, root) is None]
    return to_pull, [f for f in chosen if f not in to_pull], notes


def pull(args: argparse.Namespace, *, clock: Callable[[], float] = time.monotonic) -> CommandResult:
    if not flight_data.remote(args):
        here = flight_data.local_root(args)
        return _result(Outcome.SUCCESS, "III_FLIGHT_DATA_ALREADY_HERE",
                       f"The flights are already on this computer ({flight_data.shown(here) if here else 'flight-data/'}).",
                       action="pull", args=args,
                       next_actions=(NextAction(("iii", "flight-data", "list"), "See the flights."),))
    root = flight_data.local_root(args)
    if root is None:
        return _result(Outcome.USAGE_ERROR, "III_FLIGHT_DATA_NO_WORKSPACE", "No III workspace found for flight-data/.",
                       action="pull", args=args,
                       findings=(Finding("III_FLIGHT_DATA_NO_WORKSPACE", "run the command inside the workspace, or give --dest"),),
                       next_actions=(NextAction(("iii", "flight-data", "pull", "--help"), "See the options."),))
    try:
        flights, _ = read_flights(args)
    except HostError as exc:
        return _unavailable("pull", args, exc)
    to_pull, skipped, notes = select_for_pull(args, flights, root)
    findings = [Finding("III_FLIGHT_DATA_NOT_PULLED", note, severity="warning") for note in notes]
    shown = flight_data.shown(root)
    if not to_pull:
        removed = drop_stale_copies(flights, root)
        findings += [Finding("III_FLIGHT_DATA_STALE_COPY_REMOVED", line, severity="info") for line in removed]
        summary = (f"Nothing to pull: the {_plural(len(skipped), 'selected flight')} "
                   f"{'is' if len(skipped) == 1 else 'are'} already in {shown}."
                   if skipped else "No closed flight matches the selection.")
        return _result(Outcome.WARNING if notes else Outcome.SUCCESS, "III_FLIGHT_DATA_UP_TO_DATE", summary,
                       action="pull", args=args, findings=findings, terminal="Use --repull to copy a flight again.")
    progress = Progress(getattr(args, "_iii_progress_stream", None), clock=clock)
    progress.line(f"Pulling {_plural(len(to_pull), 'flight')} ({_size(sum(f.size for f in to_pull))}) from "
                  f"{flight_data.host(args)} into {shown}" + (f"; {len(skipped)} already there" if skipped else "") + ".")
    started = clock()
    pulled: list[Flight] = []
    failed: list[tuple[Flight, str]] = []
    width = len(str(len(to_pull)))
    try:
        for index, flight in enumerate(to_pull, start=1):
            label = "unattributed PX4 logs" if flight.unknown else flight.id
            prefix = f"  [{index:>{width}}/{len(to_pull)}] {flight.profile}/{label}"
            began = clock()

            def report(done: int, flight=flight, prefix=prefix, began=began) -> None:
                elapsed = clock() - began
                fraction = done / flight.size if flight.size else 1.0
                rate = done / elapsed if elapsed > 0.5 else 0.0
                progress.update(f"{prefix} {_bar(fraction)} {fraction * 100:3.0f}%  "
                                f"{done / 1e6:6.1f}/{flight.size / 1e6:.1f} MB  {rate / 1e6:5.1f} MB/s")

            try:
                report(0)
                copy_flight(args, flight, root / flight.path, report)
            except (HostError, OSError) as exc:
                failed.append((flight, str(exc)))
                progress.line(f"{prefix}  FAILED: {exc}")
                continue
            pulled.append(flight)
            note = "  (a PX4 log is still downloading on the host; pull again later)" if flight.px4_downloading else ""
            progress.line(f"{prefix}  {_size(flight.size):>9} in {_duration(clock() - began)}{note}")
    except KeyboardInterrupt:
        progress.line("  Interrupted; the flight in progress is partly copied and completes next time.")
        return _result(Outcome.INTERRUPTED, "III_FLIGHT_DATA_PULL_INTERRUPTED", "The pull was interrupted.",
                       action="pull", args=args, next_actions=(NextAction(("iii", "flight-data", "pull"), "Pull the rest."),))
    findings += [Finding("III_FLIGHT_DATA_PULL_FAILED", f"{f.path}: {why}") for f, why in failed]
    removed = drop_stale_copies(flights, root)
    for line in removed:
        progress.line(f"  {line}")
    findings += [Finding("III_FLIGHT_DATA_STALE_COPY_REMOVED", line, severity="info") for line in removed]
    findings += [Finding("III_FLIGHT_DATA_PX4_LOG_PENDING", f"{f.id}: a PX4 log is still downloading on the host",
                         severity="warning") for f in pulled if f.px4_downloading]
    summary = (f"Pulled {_plural(len(pulled), 'flight')} ({_size(sum(f.size for f in pulled))}) into {shown} "
               f"in {_duration(clock() - started)}" + (f"; {len(skipped)} were already there" if skipped else "") + ".")
    if failed and pulled:
        outcome, code = Outcome.PARTIAL, "III_FLIGHT_DATA_PULL_PARTIAL"
    elif failed:
        outcome, code, summary = Outcome.FAILED, "III_FLIGHT_DATA_PULL_FAILED", f"No flight was pulled from {flight_data.host(args)}."
    else:
        outcome = Outcome.WARNING if (notes or any(f.px4_downloading for f in pulled)) else Outcome.SUCCESS
        code = "III_FLIGHT_DATA_PULLED"
    return _result(outcome, code, summary, action="pull", args=args, findings=findings,
                   next_actions=(NextAction(("iii", "flight-data", "pull"), "Retry."),) if failed else (),
                   terminal="The flights are on this computer; the host keeps its copies.",
                   payload={"destination": str(root), "pulled": [f.path for f in pulled],
                            "skipped": [f.path for f in skipped], "removed": removed,
                            "failed": [{"path": f.path, "error": why} for f, why in failed]})


# ------------------------------------------------------------------- clear


def _doomed(args: argparse.Namespace, flights: list[Flight]) -> tuple[list[Flight], list[str]]:
    notes: list[str] = []
    chosen = _filtered(args, flights)
    if getattr(args, "not_flown", False):
        chosen = [f for f in chosen if not f.flown and not f.unknown]
    kept = [f for f in chosen if f.open or f.partial]
    notes += [f"{f.id} is {'the open flight' if f.open else 'still receiving a PX4 log'}; it is kept" for f in kept]
    return [f for f in chosen if f not in kept], notes


def plan_clear(args: argparse.Namespace) -> dict[str, Any]:
    stream = getattr(args, "_iii_progress_stream", None) or sys.stderr
    try:
        flights, _ = read_flights(args)
    except HostError as exc:
        raise RuntimeError(str(exc)) from None
    doomed, notes = _doomed(args, flights)
    for note in notes:
        print(f"Note: {note}.", file=stream)
    if not doomed:
        raise RuntimeError("no flight to delete" + (f" ({'; '.join(notes)})" if notes else ""))
    root = flight_data.local_root(args) if flight_data.remote(args) else None
    unpulled = [f for f in doomed if root is None or local_copy(f, root) is None]
    rows = [["FLIGHT", "FLOWN", "SIZE", "ON THIS COMPUTER"]] + [
        [f.path, "-" if f.unknown else ("yes" if f.flown else "not flown"), _size(f.size),
         ("NO" if f in unpulled else "yes") if root is not None else "unknown"] for f in doomed]
    lines = [f"To delete on {flight_data.where(args)}: {_plural(len(doomed), 'flight')} "
             f"({_size(sum(f.size for f in doomed))}).", *("  " + line for line in _table(rows))]
    if root is None:
        lines.append("WARNING: this cannot tell which flights were pulled; run it from the ground computer to check. "
                     "Deleted flight data cannot be recovered.")
    elif unpulled:
        lines.append(f"WARNING: {_plural(len(unpulled), 'flight')} ({_size(sum(f.size for f in unpulled))}) "
                     f"{'is' if len(unpulled) == 1 else 'are'} NOT complete on this computer and will be lost for good. "
                     "Pull first with 'iii flight-data pull' to keep them.")
    else:
        lines.append(f"Every one of them is in {flight_data.shown(root)}.")
    print("\n".join(lines), file=stream, flush=True)
    return {"schema": "iii.flight-data-deletion/v2", "host": flight_data.where(args), "paths": [f.path for f in doomed],
            "unpulled": [f.path for f in unpulled] if root is not None else None,
            "size": sum(f.size for f in doomed)}


def clear(args: argparse.Namespace) -> CommandResult:
    plan = dict(args._iii_retained_plan["preflight"])
    try:
        outcome_data = delete_on_host(args, list(plan["paths"]))
    except HostError as exc:
        return _result(Outcome.FAILED, "III_FLIGHT_DATA_DELETE_FAILED", f"No flight was deleted on {flight_data.where(args)}.",
                       action="clear", args=args, findings=(Finding("III_FLIGHT_DATA_DELETE_FAILED", str(exc)),),
                       next_actions=(NextAction(("iii", "flight-data", "list"), "See what is there."),))
    deleted = list(outcome_data.get("deleted", []))
    refused = [(str(p), str(why)) for p, why in outcome_data.get("refused", [])]
    summary = (f"Deleted {_plural(len(deleted), 'flight')} ({_size(int(outcome_data.get('freed', 0)))}) on "
               f"{flight_data.where(args)}; {_size(int(outcome_data.get('free', 0)))} free.")
    if refused and deleted:
        outcome, code = Outcome.PARTIAL, "III_FLIGHT_DATA_DELETE_PARTIAL"
    elif refused:
        outcome, code, summary = Outcome.FAILED, "III_FLIGHT_DATA_DELETE_FAILED", f"No flight was deleted on {flight_data.where(args)}."
    else:
        outcome, code = Outcome.SUCCESS, "III_FLIGHT_DATA_CLEARED"
    return _result(outcome, code, summary, action="clear", args=args,
                   findings=[Finding("III_FLIGHT_DATA_KEPT", f"{p}: {why}", severity="warning") for p, why in refused],
                   terminal="The deleted flights are gone from the host.",
                   payload={"deleted": deleted, "refused": [list(r) for r in refused]})


def initialize(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="flight_data_action", required=True)

    def mirror(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--dest", default=None, help="the flight data mirror (default: flight-data/ in the workspace)")

    def window(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--since", help="only flights started on or after this UTC date or time (YYYY-MM-DD)")

    status_parser = subparsers.add_parser(
        "status", help="the open flight, recording, PX4 link, PX4 log download, auto stop and storage")
    status_parser.set_defaults(func=status, _iii_mutating=False)

    list_parser = subparsers.add_parser(
        "list", help="the flights: length, flown or not, airborne time, missions, PX4 logs, size, here or not")
    list_parser.set_defaults(func=list_flights, _iii_mutating=False)
    window(list_parser)
    list_parser.add_argument("--flown", action="store_true", help="only flights with a takeoff")
    mirror(list_parser)

    info_parser = subparsers.add_parser("info", help="one flight: its record and its timeline as segments")
    info_parser.set_defaults(func=info, _iii_mutating=False)
    info_parser.add_argument("name", nargs="?", default="latest",
                             help="the flight id or path, or 'latest' (default: the newest flown flight)")
    mirror(info_parser)

    pull_parser = subparsers.add_parser(
        "pull", help="copy closed flights to the same path under flight-data/ here (default: every flown one not here)")
    pull_parser.set_defaults(func=pull, _iii_mutating=False)
    pull_parser.add_argument("--latest", action="store_true", help="only the newest flown flight")
    pull_parser.add_argument("--name", action="append", help="a flight by id or path (repeatable)")
    pull_parser.add_argument("--all", action="store_true", help="include flights that were not flown")
    window(pull_parser)
    pull_parser.add_argument("--repull", action="store_true", help="copy selected flights again even if here")
    mirror(pull_parser)

    clear_parser = subparsers.add_parser(
        "clear", help="delete closed flights on the host (or a selection), after a confirmation naming any not here")
    clear_parser.set_defaults(func=clear, _iii_mutating=True, _iii_plan_provider=plan_clear)
    window(clear_parser)
    clear_parser.add_argument("--before", help="only flights started before this UTC date or time (YYYY-MM-DD)")
    clear_parser.add_argument("--not-flown", action="store_true", help="only flights that were not flown")
    mirror(clear_parser)
