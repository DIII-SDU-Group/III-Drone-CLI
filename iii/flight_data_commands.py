"""``iii flight-data status|list|info|pull|px4-logs|clear``: flights and what they left.

One record per flight (see docs/flight-data.md and ``flight_data``): a flight
runs from III boot, or the previous cut, to the next cut (disarmed with no
mission running and not perched on a cable). ``status`` asks the Runtime API
for the system daemon's flight data state (the open flight, recording, PX4
logs, storage). ``list``, ``info``, ``pull`` and ``clear`` read the flights
with a short Python helper on the runtime host, or here for SIM. A flight
without a takeoff is "not flown": kept, marked, and skipped by ``--latest``.

PX4's SD card is the store for PX4 logs: at each cut the daemon only lists
them, and each flight names its log(s) ``on_px4``. ``pull`` first has the
daemon download the selected flights' logs onto the runtime host (refused
unless the aircraft is disarmed and landed; III's arming authority has PX4
deny arming meanwhile), then copies the flights here and ends with a report: the
rosbag, the III logs and each PX4 log of every flight, OK or WARN. The daemon
downloads only into its own profile's flights: the PX4 logs of another
profile's flights (an OptiTrack session on a Pi now provisioned for ``real``)
are not requested and are reported as not downloaded, with the reason; the
flights themselves are copied all the same.

A PX4 log that ended outside every flight (a pilot-only flight while III was
not booted) is pulled only by name: ``pull --px4-log latest|latest-flown|<id>|
<UTC time>`` has the daemon download it, under the same gate and arming lock,
into ``<profile>/px4-only/<UTC close time>Z.ulg`` on the host, then copies it
to the same path here (never overwriting a file here: one already here is
compared by size and checksum) and notes each copied log as pulled on the
host. ``px4-logs`` lists PX4's logs with the flight each belongs to.

The runtime host is reached by name; an unresolvable ``.local`` name uses its
last known address (``iii.host_resolution``) with SSH host-key checking kept
strict.
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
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
from .flight_data import Progress, _bar, _duration, _mb
from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiClient, RuntimeApiError

# The host's record that a flight was pulled (iii_drone_supervision retention).
PULLED_MARKER = ".pulled.json"
# <profile>/px4-only: PX4 logs of no flight, pulled on request (--px4-log).
PX4_ONLY = "px4-only"

# argv: list <root> prints the flights as one JSON document;
# timeline <root> <path> prints one flight's record and timeline;
# delete <root> <path>... deletes closed flights;
# mark_pulled <root> <path>=<fingerprint>... writes .pulled.json into each
# flight whose files still have that fingerprint (the copy here matches);
# hash <root> <path> <name>... prints the SHA-256 of those files of a flight
# (or of <profile>/px4-only);
# mark_px4_only <root> <profile>/px4-only <name>=<size>... adds each PX4 log
# of no flight still at that size to px4-only/.pulled.json (the copy here
# matches), keeping the notes of logs still there at their noted size.
HOST_HELPER = r'''
import hashlib, json, os, re, shutil, sys, time
mode, root = sys.argv[1], os.path.realpath(sys.argv[2])
try:
    import yaml
except ImportError:
    yaml = None
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MARKER = ".pulled.json"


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
            if name in (MARKER, MARKER + ".tmp"):
                continue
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
        if os.path.isdir(os.path.join(base, "px4-only")):
            found.append((f"{profile}/px4-only", False))
    return found


def pulled_files(path):
    try:
        with open(os.path.join(path, MARKER)) as stream:
            return sorted([str(name), int(size)] for name, size in json.load(stream)["files"])
    except Exception:
        return None


def describe(rel, is_open):
    path = os.path.join(root, rel)
    files, partial = walk(path)
    record = {"path": rel, "open": is_open, "meta": plain(load(os.path.join(path, "flight.yaml"))),
              "files": files, "size": sum(size for _, size in files), "partial": partial,
              "pulled": pulled_files(path) == files}
    if rel.endswith("/px4-only"):
        # One note per log: pulled while every log is noted at its size.
        marked = pulled_files(path) or []
        record["marked"] = [entry for entry in marked if entry in files]
        record["pulled"] = all(entry in marked for entry in files)
    return record


def inside(rel, *names):
    path = os.path.realpath(os.path.join(root, rel, *names))
    return path if path.startswith(root + os.sep) else None


def fingerprint(files):
    return hashlib.sha256(json.dumps(files, separators=(",", ":")).encode()).hexdigest()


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
elif mode == "mark_pulled":
    known = dict(flights())
    marked, refused = [], []
    for item in sys.argv[3:]:
        rel, _, wanted = item.rpartition("=")
        path = os.path.realpath(os.path.join(root, rel))
        if rel not in known or not path.startswith(root + os.sep):
            refused.append([rel, "no such flight"])
            continue
        if known[rel]:
            refused.append([rel, "it is the open flight"])
            continue
        files, partial = walk(path)
        if partial:
            refused.append([rel, "a PX4 log is still downloading into it"])
            continue
        if fingerprint(files) != wanted:
            refused.append([rel, "it changed on the host since the copy here"])
            continue
        temporary = os.path.join(path, MARKER + ".tmp")
        with open(temporary, "w") as stream:
            json.dump({"pulled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "files": files}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, os.path.join(path, MARKER))
        marked.append(rel)
    print(json.dumps({"marked": marked, "refused": refused}))
elif mode == "hash":
    rel, hashes = sys.argv[3], {}
    for name in sys.argv[4:]:
        path = inside(rel, name)
        if path is None or not os.path.isfile(path):
            continue
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
        hashes[name] = digest.hexdigest()
    print(json.dumps({"hashes": hashes}))
elif mode == "mark_px4_only":
    rel = sys.argv[3]
    directory = inside(rel)
    if not rel.endswith("/px4-only") or directory is None or not os.path.isdir(directory):
        print(json.dumps({"marked": [], "refused": [[rel, "no PX4 logs of no flight there"]]}))
        sys.exit(0)
    files = dict((name, size) for name, size in walk(directory)[0])
    kept = [[name, size] for name, size in (pulled_files(directory) or []) if files.get(name) == size]
    marked, refused = [], []
    for item in sys.argv[4:]:
        name, _, size = item.rpartition("=")
        if files.get(name) != int(size):
            refused.append([name, "it changed on the host since the copy here" if name in files else "not on the host"])
            continue
        marked.append(name)
        if [name, int(size)] not in kept:
            kept.append([name, int(size)])
    temporary = os.path.join(directory, MARKER + ".tmp")
    with open(temporary, "w") as stream:
        json.dump({"pulled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "files": sorted(kept)}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, os.path.join(directory, MARKER))
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    print(json.dumps({"marked": marked, "refused": refused}))
'''


@dataclass(frozen=True)
class Flight:
    path: str
    open: bool
    files: tuple[tuple[str, int], ...]
    size: int
    partial: bool
    meta: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)
    # The host's .pulled.json lists the flight's files as they are now: its
    # retention may delete it (aircraft profiles never delete unpulled flights).
    pulled: bool = field(default=False, compare=False, hash=False)
    # px4-only: the logs the host's .pulled.json notes at their present size.
    marked: tuple[tuple[str, int], ...] = field(default=(), compare=False, hash=False)

    @staticmethod
    def from_json(value: dict[str, Any]) -> "Flight":
        return Flight(
            path=str(value["path"]), open=bool(value.get("open")),
            files=tuple((str(n), int(s)) for n, s in value.get("files", [])), size=int(value.get("size", 0)),
            partial=bool(value.get("partial")), meta=dict(value.get("meta") or {}),
            pulled=bool(value.get("pulled")),
            marked=tuple((str(n), int(s)) for n, s in value.get("marked", []) or []),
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
    def px4_only(self) -> bool:
        """The PX4 logs of no flight pulled on request (``<profile>/px4-only``, ``--px4-log``)."""
        return self.id == PX4_ONLY

    @property
    def pseudo(self) -> bool:
        """Not a flight: a folder of PX4 logs (``unknown``, ``px4-only``)."""
        return self.unknown or self.px4_only

    @property
    def label(self) -> str:
        if self.unknown:
            return "unattributed PX4 logs"
        if self.px4_only:
            return "px4-only: PX4 logs of no flight"
        return self.id

    @property
    def started(self) -> datetime | None:
        return parse_time(self.meta.get("started_at")) or parse_id(self.id)

    @property
    def ended(self) -> datetime | None:
        return parse_time(self.meta.get("ended_at"))

    @property
    def state(self) -> str:
        if self.pseudo:
            return "-"
        if self.open:
            return "open"
        if self.ended:
            return "closed"
        if self.ended_by_power_off:
            return "ended by power-off"
        return "cut off (repaired)" if self.meta.get("cut_off_repaired") else "cut off"

    @property
    def ended_by_power_off(self) -> bool:
        """Not flown and disarmed when the aircraft was switched off: nothing is missing (INFO)."""
        return bool(self.meta.get("cut_off")) and self.meta.get("cut_off_kind") == "ended_by_power_off"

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
        """A PX4 log is downloading into the flight on the host right now."""
        return self.partial or any(e.get("state") == "downloading" for e in self.px4_logs)

    @property
    def px4_on_px4(self) -> list[dict[str, Any]]:
        """The flight's PX4 logs still only on PX4 (not downloaded to the host yet)."""
        return [e for e in self.px4_logs if px4_state(e) in ("on PX4", "downloading")]

    @property
    def px4_listing_pending(self) -> bool:
        """Cut moments ago: the disarm closed a PX4 log the daemon has not listed yet.

        Every cut is a disarm, and a disarm closes a PX4 log; the daemon notes
        it in the flight a few seconds later (after PX4 lists it as closed).
        """
        return self.meta.get("end_reason") == "cut" and not self.px4_logs

    def px4_listing_pending_since(self, last_listed: datetime | None) -> bool:
        """``px4_listing_pending``, unless the daemon has listed PX4's logs since the flight ended.

        A flight that ended before the daemon's last listing (``px4_log.last_listed_at``)
        and still has no PX4 log has none to wait for (a cut long ago).
        """
        if not self.px4_listing_pending:
            return False
        return last_listed is None or self.ended is None or self.ended >= last_listed

    def length(self, now: float) -> float | None:
        if self.started is None:
            return None
        end = self.ended.timestamp() if self.ended else (now if self.open else None)
        return None if end is None else max(0.0, end - self.started.timestamp())


def px4_state(entry: dict[str, Any]) -> str:
    """A flight.yaml PX4 log state for people: on PX4, downloading, pulled, missing."""
    state = str(entry.get("state") or "")
    return {"on_px4": "on PX4", "pending": "on PX4", "staged": "pulled"}.get(state, state or "unknown")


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
        command = ["ssh", "-T", *flight_data.ssh_options(args), f"iii@{flight_data.host(args)}",
                   "python3 - " + shlex.join(helper_args)]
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


def files_fingerprint(files: Sequence[tuple[str, int]]) -> str:
    """The host helper's fingerprint of a flight's files (sorted [name, size] pairs)."""
    listed = sorted([str(name), int(size)] for name, size in files)
    return hashlib.sha256(json.dumps(listed, separators=(",", ":")).encode()).hexdigest()


def mark_pulled_on_host(args: argparse.Namespace, copies: Sequence[tuple[Flight, Path]]) -> dict[str, Any]:
    """Tell the host these flights are pulled: each copy here is fingerprinted and
    the host writes ``.pulled.json`` only where its files still match."""
    items = []
    for flight, here in copies:
        files = [(str(p.relative_to(here)), p.stat().st_size) for p in here.rglob("*")
                 if p.is_file() and not p.name.endswith((".part", ".part.cancelled")) and p.name != PULLED_MARKER]
        items.append(f"{flight.path}={files_fingerprint(files)}")
    if not items:
        return {"marked": [], "refused": []}
    return _run_helper(args, ["mark_pulled", _root(args), *items], "marking the flights pulled")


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
        if flight.pseudo or flight.open:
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
    """The complete copy of ``flight`` in the mirror at ``root``, if there is one.

    ``px4-only`` is complete once every log the host has is here at its size;
    logs here that the host no longer has (its retention deleted them once
    pulled, or they were fetched by hand) do not matter.
    """
    path = None if root is None else root / flight.path
    if path is None or not path.is_dir():
        return None
    if flight.px4_only:
        for name, size in flight.files:
            try:
                if (path / name).stat().st_size != size:
                    return None
            except OSError:
                return None
        return path
    local = {str(p.relative_to(path)): p.stat().st_size for p in path.rglob("*")
             if p.is_file() and not p.name.endswith((".part", ".part.cancelled")) and p.name != PULLED_MARKER}
    return path if local == dict(flight.files) else None


# ---------------------------------------------------------------- timeline


@dataclass(frozen=True)
class Segment:
    kind: str
    start: datetime | None
    end: datetime | None
    detail: str = ""
    event: str = ""  # the timeline event of an instant (end None)


def _seconds(value: Any) -> str:
    try:
        return _duration(float(value))
    except (TypeError, ValueError):
        return "?"


def _tries(event: dict[str, Any]) -> str:
    tries = int(event.get("tries") or 1)
    return f" after {tries} tries" if tries > 1 else ""


def _reason(event: dict[str, Any]) -> str:
    return f" ({event['reason']})" if event.get("reason") else ""


def _px4_reboot_note(name: str, event: dict[str, Any]) -> str:
    if name == "px4_reboot":
        detail = "reboot requested (iii px4 reboot)"
        if event.get("forced"):
            detail += ", forced"
        if event.get("overridden"):
            detail += ", overriding " + ", ".join(str(o) for o in event["overridden"])
        return detail
    if name == "px4_reboot_completed":
        detail = f"rebooted (planned) in {_seconds(event.get('seconds'))}"
        if event.get("heartbeat_after_seconds") is not None:
            detail += f"; heartbeat back after {_seconds(event['heartbeat_after_seconds'])}"
        return detail
    return f"reboot failed after {_seconds(event.get('seconds'))}: {event.get('error') or 'no error given'}"


def _px4_listing_note(event: dict[str, Any]) -> str:
    if event.get("result") == "failed":
        return f"log listing failed{_tries(event)}{_reason(event)}: {event.get('error') or 'no error given'}"
    detail = f"logs listed{_tries(event)}{_reason(event)}"
    if event.get("logs") is not None:
        detail += f": {event['logs']} on PX4, {int(event.get('new') or 0)} new"
    if event.get("sd_card_error"):
        detail += f"; SD card not read: {event['sd_card_error']}"
    return detail


def _px4_sd_card_note(event: dict[str, Any]) -> str:
    if event.get("result") == "failed":
        return f"SD card read failed{_tries(event)}{_reason(event)}: {event.get('error') or 'no error given'}"
    return f"SD card read{_tries(event)}{_reason(event)}"


def _px4_log_note(name: str, event: dict[str, Any]) -> str:
    file = event.get("file")
    if name == "px4_log_download_failed":
        return f"{file} download failed: {event.get('error')}"
    if name == "px4_log_torn":
        return (f"{file} torn ({event.get('found_size')} of {event.get('size')} bytes), deleted; "
                f"on PX4 again as {event.get('listed_as')}")
    if name == "px4_log_renamed":
        return f"{file} renamed from {event.get('renamed_from')}"
    return f"{file} " + {"px4_log_listed": "on PX4", "px4_log_pulled": "pulled", "px4_log_staged": "pulled",
                         "px4_log_missing": "missing (PX4 no longer has it)",
                         "px4_log_download_started": "downloading"}[name]


PX4_LOG_EVENTS = ("px4_log_listed", "px4_log_pulled", "px4_log_staged", "px4_log_missing", "px4_log_download_started",
                  "px4_log_download_failed", "px4_log_torn", "px4_log_renamed")


def event_note(event: dict[str, Any]) -> tuple[str, str] | None:
    """An instant on the timeline as (kind, detail); None for events shown otherwise.

    ``flight_opened`` and ``flight_closed`` are the record's start and end;
    takeoffs, landings, missions and custom operations are segments;
    ``node_started`` and ``node_stopped`` are grouped by ``segments``.
    """
    name = str(event.get("event"))
    if name in ("armed", "disarmed"):
        return "vehicle", name
    if name in ("gripper_closed", "gripper_opened"):
        return "gripper", name.split("_", 1)[1]
    if name == "cut_held":
        return "held open", str(event.get("reason") or "").replace("_", " ")
    if name in PX4_LOG_EVENTS:
        return "PX4 log", _px4_log_note(name, event)
    if name in ("px4_reboot", "px4_reboot_completed", "px4_reboot_failed"):
        return "PX4", _px4_reboot_note(name, event)
    if name == "px4_log_listing":
        return "PX4", _px4_listing_note(event)
    if name == "px4_sd_card":
        return "PX4", _px4_sd_card_note(event)
    if name == "px4_clock_set":
        detail = str(event.get("detail") or "")
        detail = detail[4:] if detail.startswith("PX4 ") else detail
        return "PX4", detail or f"clock set ({event.get('offset_seconds')} s off UTC)"
    if name == "clock_unsynchronized":
        return "clock", "onboard clock not synchronized" + (f": {event['detail']}" if event.get("detail") else "")
    if name == "clock_synchronized":
        corrected = float(event.get("corrected_seconds") or 0.0)
        return "clock", "onboard clock synchronized" + (
            f"; times before corrected by {_duration(abs(corrected))}" if corrected else "")
    if name == "flight_renamed":
        return "flight", f"renamed from {event.get('previous_id')} (clock step)"
    if name == "recording_started":
        return "rosbag", f"{event.get('bag') or 'rosbag'} recording started"
    if name == "recording_stopped":
        return "rosbag", f"{event.get('bag') or 'rosbag'} recording stopped" + (
            f": {event['error']}" if event.get("error") else "")
    if name == "recording_dropped":
        return "rosbag", f"{event.get('bag') or 'rosbag'} dropped" + _reason(event)
    if name == "error":
        return "error", str(event.get("detail") or "")
    if name == "mission_start_cancelled":
        return "mission", (f"start of {event.get('mission_id') or 'the selected mission'} cancelled: PX4 left the "
                           f"mission mode after {float(event.get('elapsed_s') or 0.0):.1f} s of the hold "
                           f"(now {event.get('px4_mode') or 'unknown'}); no mission started")
    if name in ("system_request", "system_request_result"):
        return _request_note(name, event)
    return _record_note(name, event)


def _request_note(name: str, event: dict[str, Any]) -> tuple[str, str]:
    """``system_request`` and ``system_request_result``: who asked for what (docs/flight-data.md "Requests")."""
    command = event.get("command")
    outcome = event.get("outcome")
    if name == "system_request":
        requester = event.get("requester") if isinstance(event.get("requester"), dict) else {}
        by = event.get("by") or requester.get("kind") or "an unknown requester"
        detail = f"{command} {outcome} by {by}"
    else:
        detail = f"{command} {outcome}"
        if event.get("seconds") is not None:
            detail += f" after {event['seconds']} s"
    if event.get("operation_id"):
        detail += f" (operation {event['operation_id']})"
    if event.get("error"):
        detail += f": {event['error']}"
    return "request", detail


def _change_text(change: dict[str, Any]) -> str:
    result = str(change.get("result") or "").replace("_", " ")
    return f"{change.get('name')} {change.get('old')!r} -> {change.get('new')!r} ({result})"


def _record_note(name: str, event: dict[str, Any]) -> tuple[str, str] | None:
    """Instants of what every flight records (docs/flight-data.md "What a flight records")."""
    if name == "processes_running":
        processes = [str(p.get("name")) for p in event.get("processes") or [] if isinstance(p, dict)]
        return "processes", (f"{len(processes)} running: {', '.join(processes)}" if processes else "none running yet")
    if name == "process_started":
        return "processes", f"{event.get('node')} process started (pid {event.get('pid')})"
    if name == "parameters_recorded":
        pending = event.get("pending_boot") or []
        return "parameters", (f"{event.get('values')} parameters of {event.get('parameter_set')} "
                              f"(revision {event.get('revision')})" + (f"; {len(pending)} boot-only pending" if pending else ""))
    if name == "parameters_pending_at_boot":
        return "parameters", "booted with boot-only values pending: " + ", ".join(event.get("names") or [])
    if name == "parameter_updated":
        changes = [_change_text(change) for change in event.get("changes") or [] if isinstance(change, dict)]
        more = f" and {event['more_changes']} more" if event.get("more_changes") else ""
        return "parameters", (f"{event.get('kind')} by {event.get('source')}: " + "; ".join(changes[:3])
                              + (f" and {len(changes) - 3} more" if len(changes) > 3 else "") + more
                              + (f" ({event['reason']})" if event.get("reason") else ""))
    if name == "parameter_set_changed":
        return "parameters", f"active set {event.get('previous')} -> {event.get('parameter_set')}"
    if name == "mission_content_recorded":
        return "mission", f"{event.get('mission_id')}: {len(event.get('files') or [])} files copied to {event.get('folder')}"
    if name == "operator_command":
        verdict = "accepted" if event.get("accepted") else "refused"
        return "command", (f"{event.get('command')} {verdict} ({event.get('source')})"
                           + (f": {event['reason']}" if event.get("reason") else ""))
    if name == "operator_command_result":
        return "command", f"{event.get('command')} {event.get('status')}" + (
            f": {event['message']}" if event.get("message") else "")
    if name == "recording_unhealthy":
        return "recording", "not healthy, arming held: " + "; ".join(event.get("reasons") or [])
    if name == "recording_healthy":
        return "recording", "healthy again, arming hold released"
    return None


def _nodes_note(name: str, reason: str, nodes: Sequence[str]) -> str:
    verb = "started" if name == "node_started" else "stopped"
    who = ", ".join(nodes) if len(nodes) <= 3 else f"{len(nodes)} nodes"
    return f"{who} {verb}" + (f" ({reason})" if reason else "")


def segments(meta: dict[str, Any], events: Sequence[dict[str, Any]]) -> list[Segment]:
    """Ground before the first arm, each airborne stretch, each mission run, each custom operation.

    Plus the other events as instants (``event_note``); consecutive node
    starts or stops for the same reason are one instant.
    """
    started = parse_time(meta.get("started_at"))
    ended = parse_time(meta.get("ended_at"))
    out: list[Segment] = []
    first_arm = next((parse_time(e.get("t")) for e in events if e.get("event") == "armed"), None)
    out.append(Segment("ground", started, first_arm or ended,
                       "before the first arm" if first_arm else "never armed"))
    open_since: dict[str, tuple[datetime | None, str]] = {}
    nodes: list[Any] = []  # [event name, reason, first time, [node, ...]] of the open group

    def close_nodes() -> None:
        if nodes:
            name, reason, when, names = nodes
            out.append(Segment("nodes", when, None, _nodes_note(name, reason, names), name))
            nodes.clear()

    for event in events:
        name, when = str(event.get("event")), parse_time(event.get("t"))
        if name in ("node_started", "node_stopped"):
            reason = str(event.get("reason") or "")
            if not nodes or nodes[0] != name or nodes[1] != reason:
                close_nodes()
                nodes.extend([name, reason, when, []])
            nodes[3].append(str(event.get("node") or "?"))
            continue
        close_nodes()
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
        elif name == "px4_log_started_before_flight":
            out.append(Segment("PX4 log", parse_time(event.get("log_start") or event.get("px4_boot")), None,
                               "started before this flight (PX4 booted before III)", name))
        else:
            note = event_note(event)
            if note is not None:
                out.append(Segment(note[0], when, None, note[1], name))
    close_nodes()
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


def px4_counts(logs: Sequence[dict[str, Any]]) -> str:
    """'1 pulled, 1 on PX4, 1 missing' (in that order); '-' without logs."""
    counts: dict[str, int] = {}
    for entry in logs:
        state = px4_state(entry)
        counts[state] = counts.get(state, 0) + 1
    order = ["pulled", "downloading", "on PX4", "missing"]
    parts = [f"{counts[state]} {state}" for state in order + sorted(set(counts) - set(order)) if counts.get(state)]
    return ", ".join(parts) or "-"


def _px4_cell(flight: Flight) -> str:
    return px4_counts(flight.px4_logs)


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
                   next_actions=(NextAction(("iii", "host", "inspect", *flight_data.host_arguments(args)),
                                            "Check the host is reachable."),))


# ---------------------------------------------------------------- selection


def resolve(flights: Sequence[Flight], name: str) -> tuple[Flight | None, str]:
    name = name.strip("/")
    if name == "latest":
        flown = [f for f in flights if f.flown and not f.pseudo]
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
        return RuntimeApiClient(base_url=f"http://{flight_data.api_address(args)}:{port}", timeout_seconds=6.0)
    return RuntimeApiClient(base_url=env.get("III_RUNTIME_API_URL") or f"http://127.0.0.1:{port}",
                            timeout_seconds=6.0)


def px4_log_line(px4_log: dict[str, Any]) -> str:
    """What the daemon is doing with PX4's logs right now."""
    state = str(px4_log.get("state") or "unknown")
    if state == "downloading" and px4_log.get("file"):
        progress = float(px4_log.get("progress") or 0.0)
        eta = px4_log.get("eta_seconds")
        line = (f"downloading {px4_log['file']} {_bar(progress, 16)} {progress * 100:3.0f}%"
                + (f", {_duration(float(eta))} left" if eta is not None else ""))
    else:
        line = str(px4_log.get("detail") or state.replace("_", " "))
    return line


def px4_request_line(request: dict[str, Any]) -> str:
    total = request.get("total")
    done = int(request.get("done") or 0)
    files = f"{done}/{total} log(s)" if total is not None else "listing"
    line = f"download request {request.get('id')}: {request.get('state')}, {files}"
    if request.get("error"):
        line += f": {request['error']}"
    return line


def sd_card_line(sd_card: dict[str, Any] | None) -> str:
    if not sd_card:
        return "not read yet"
    parts = []
    if sd_card.get("free_bytes") is not None:
        parts.append(f"{_size(int(sd_card['free_bytes']))} free"
                     + (f" of {_size(int(sd_card['total_bytes']))}" if sd_card.get("total_bytes") else ""))
    else:
        parts.append("free space unknown")
    dirs_max = sd_card.get("dirs_max")
    if dirs_max is not None:
        parts.append(f"SDLOG_DIRS_MAX {dirs_max}" + (" (no limit)" if dirs_max == 0 else ""))
    if sd_card.get("log_count") is not None:
        parts.append(f"{sd_card['log_count']} logs ({_size(int(sd_card.get('listed_bytes') or 0))})")
    line = "; ".join(parts)
    if sd_card.get("error"):
        line += f" ({sd_card['error']})"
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
        what += f"; PX4 logs: {px4_counts(last_flight.get('px4_logs') or [])}"
        lines.append(f"Last flight: {last_flight.get('id')} {span}: {what}")
    recording = state.get("recording") or {}
    lines.append("Recording:   " + (f"active, {_size(int(recording.get('size_bytes') or 0))}, "
                                    f"{recording.get('topic_count') or 0} topics" if recording.get("active") else "off"))
    if recording.get("error") and not recording.get("blocked"):  # the storage warning says why
        problems.append(f"recording: {recording['error']}")
    health = state.get("recording_health") or {}
    if health:
        if health.get("healthy"):
            lines.append("Health:      recording healthy")
        else:
            held = " (arming held)" if health.get("arming_held") else ""
            lines.append("Health:      recording NOT healthy" + held + ": " + "; ".join(health.get("reasons") or []))
            problems.append("recording not healthy" + held + ": " + "; ".join(health.get("reasons") or []))
    parameters = state.get("parameters") or {}
    if parameters:
        if parameters.get("recorded"):
            pending = parameters.get("pending_boot") or []
            lines.append(f"Parameters:  set {parameters.get('parameter_set')} (revision {parameters.get('revision')}), "
                         f"{_plural(int(parameters.get('updates') or 0), 'update')} this flight"
                         + (f"; {len(pending)} boot-only pending" if pending else ""))
        elif state.get("flight"):
            lines.append("Parameters:  not recorded yet (no active set from the configuration server)")
            problems.append("the open flight has no parameter record yet: is the configuration server running?")
    software = state.get("software") or {}
    if software:
        lines.append(f"Software:    {software.get('summary') or 'unknown'}"
                     + (f", deployed {software['deployed_at']}" if software.get("deployed_at") else ""))
    resources = state.get("resources") or {}
    if resources.get("running"):
        lines.append(f"Resources:   {resources.get('samples') or 0} samples, monitor "
                     f"{resources.get('monitor_ms')} ms per sample, {resources.get('processes') or 0} processes")
    link = state.get("px4_link") or {}
    lines.append("PX4 link:    " + ("connected" if link.get("connected") else f"not connected {link.get('error') or ''}".rstrip()))
    px4_log = state.get("px4_log") or {}
    pending = px4_log.get("pending_count")
    held = ("not listed yet" if pending is None else
            f"{pending} on PX4 not pulled yet ({_size(int(px4_log.get('pending_bytes') or 0))})")
    if px4_log.get("missing_count"):
        held += f", {px4_log['missing_count']} missing"
    if px4_log.get("unattributed_count"):
        held += (f"; {px4_log['unattributed_count']} log(s) of no flight not pulled "
                 "('iii flight-data px4-logs')")
    lines.append(f"PX4 logs:    {held}")
    lines.append(f"             {px4_log_line(px4_log)}")
    request = px4_log.get("request") or {}
    if request:
        lines.append(f"             {px4_request_line(request)}")
        if request.get("state") == "failed" and request.get("error"):
            problems.append(f"PX4 log download: {request['error']}")
    if px4_log.get("last_pulled"):
        last = px4_log["last_pulled"]
        lines.append(f"             last pulled {last.get('file')} into {last.get('flight_id') or 'no flight'}")
    if px4_log.get("blocking"):
        lines.append("Arming:      denied by III's arming authority until the PX4 log download ends")
    lines.append(f"PX4 SD card: {sd_card_line(px4_log.get('sd_card'))}")
    if px4_log.get("warning"):
        problems.append(str(px4_log["warning"]))
    if px4_log.get("missing_count"):
        problems.append(f"{px4_log['missing_count']} PX4 log(s) are missing: PX4 no longer has them and they "
                        "were never pulled")
    if px4_log.get("last_error"):
        problems.append(f"PX4 logs: {px4_log['last_error']}")
    storage = state.get("storage") or {}
    if storage:
        lines.append(f"Storage:     {_size(int(storage.get('used_bytes') or 0))} of "
                     f"{_size(int(storage.get('budget_bytes') or 0))}; {_size(int(storage.get('free_bytes') or 0))} free"
                     + (f"; recording stops below {_size(int(storage['hard_floor_bytes']))} free"
                        if storage.get("hard_floor_bytes") else ""))
        if storage.get("keeps_unpulled") is not None:
            lines.append("Retention:   " + ("never deletes a flight not pulled" if storage.get("keeps_unpulled")
                                            else "size budget only (nothing to pull here)")
                         + (f"; {storage.get('unpulled_kept_count')} unpulled flight(s) "
                            f"({_size(int(storage.get('unpulled_kept_bytes') or 0))}) kept over the limits"
                            if storage.get("unpulled_kept_count") else ""))
        if storage.get("warning"):
            problems.append(str(storage["warning"]))
    summary = (f"Flight {flight.get('id')} open" if flight else "No flight open")
    if storage.get("recording_blocked"):
        summary += "; recording stopped: free space below the hard floor"
    if px4_log.get("blocking"):
        summary += "; a PX4 log is downloading (arming refused)"
    elif pending:
        summary += f"; {pending} PX4 log(s) on PX4 not pulled yet"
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
             "SIZE", "STATE", *(["ON THIS COMPUTER", "HOST MAY DELETE"] if root is not None else [""])]]
    missing: list[Flight] = []
    for flight in shown:
        here = local_copy(flight, root) if root is not None else None
        if root is not None and here is None and not flight.open:
            missing.append(flight)
        length = flight.length(now)
        rows.append([
            f"({flight.label})" if flight.pseudo else flight.id, *([flight.profile] if several else []),
            _duration(length) if length is not None else "-",
            "-" if flight.pseudo else ("yes" if flight.flown else ("so far no" if flight.open else "not flown")),
            _duration(float(flight.meta.get("airborne_seconds") or 0)) if flight.flown else "-",
            ", ".join(flight.meta.get("missions") or []) or "-", _px4_cell(flight), _size(flight.size), flight.state,
            *([("yes" if here else ("partly" if (root / flight.path).is_dir() else "-")),
               "-" if flight.open else ("yes (pulled)" if flight.pulled else "no (not pulled)")]
              if root is not None else [""]),
        ])
    lines = _table(rows) if shown else ["No flights." if not flights else "No flight matches the selection."]
    actions: list[NextAction] = []
    if missing:
        lines += ["", f"{_plural(len(missing), 'flight')} ({_size(sum(f.size for f in missing))}) not complete "
                      "on this computer yet."]
        actions.append(NextAction(("iii", "flight-data", "pull"), "Pull the flights not here yet."))
    if any(f.px4_on_px4 for f in shown if not f.open):
        lines.append("'on PX4': the PX4 log is still on PX4's SD card; 'iii flight-data pull' downloads it.")
    if any(px4_state(e) == "missing" for f in shown for e in f.px4_logs):
        lines.append("'missing': PX4 no longer has the log (rotated away) and it was never pulled.")
    if any(f.state.startswith("cut off") for f in shown):
        lines.append("'cut off': the flight never recorded its end (power loss, crash or daemon restart); "
                     "'(repaired)': its last bag file was closed at the next start.")
    if any(f.state == "ended by power-off" for f in shown):
        lines.append("'ended by power-off': not flown and disarmed when the aircraft was switched off; "
                     "nothing is missing ('iii flight-data cut' closes a flight before switching off).")
    flown = [f for f in shown if f.flown and not f.pseudo]
    summary = (f"{_plural(len(flown), 'flown flight')} and {len([f for f in shown if not f.flown and not f.pseudo])} "
               f"not flown on {flight_data.where(args)}"
               + (f" ({', '.join(profiles)}, {_size(sum(f.size for f in shown))})" if profiles else ""))
    return _result(Outcome.SUCCESS, "III_FLIGHT_DATA_LIST", summary + ".", action="list", args=args,
                   display="\n".join(lines), next_actions=actions,
                   payload={"flights": [{"path": f.path, "id": f.id, "profile": f.profile, "state": f.state,
                                         "flown": f.flown, "size": f.size, "px4_logs": f.px4_logs,
                                         "px4_on_px4": len(f.px4_on_px4),
                                         "started": f.started.isoformat() if f.started else None,
                                         "missions": f.meta.get("missions") or [],
                                         "pulled": f.pulled} for f in shown]})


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
        "PX4 logs:  " + (", ".join(f"{e.get('file')} ({px4_state(e)})" for e in flight.px4_logs) or "none"),
        f"Rosbag:    {_size(int((meta.get('rosbag') or {}).get('size_bytes') or 0))}, "
        f"{(meta.get('rosbag') or {}).get('topic_count') or '?'} topics",
        f"Size:      {_size(flight.size)} in {_plural(len(flight.files), 'file')}",
        f"Source:    {meta.get('source') or '-'}",
    ]
    if flight_data.remote(args):
        here = local_copy(flight, flight_data.local_root(args))
        lines.append(f"Here:      {flight_data.shown(here) if here else 'not complete on this computer'}")
    rows = [["SEGMENT", "FROM", "TO", "LENGTH", "DETAIL"]]
    timeline = segments(meta, events)
    for segment in timeline:
        length_s = (segment.end - segment.start).total_seconds() if segment.start and segment.end else None
        rows.append([segment.kind, _clock(segment.start), _clock(segment.end),
                     _duration(length_s) if length_s is not None else "-", segment.detail])
    lines += ["", "Timeline (UTC):", *("  " + line for line in _table(rows))]
    return _result(Outcome.SUCCESS, "III_FLIGHT_DATA_INFO", f"Flight {flight.id} ({flight.profile}).", action="info",
                   args=args, display="\n".join(lines),
                   payload={"flight": {"path": flight.path, "meta": meta, "events": len(events),
                                       "segments": [{"kind": s.kind, "start": s.start.isoformat() if s.start else None,
                                                     "end": s.end.isoformat() if s.end else None, "detail": s.detail,
                                                     **({"event": s.event} if s.event else {})}
                                                    for s in timeline]}})


def copy_flight(args: argparse.Namespace, flight: Flight, target: Path, on_bytes: Callable[[int], None]) -> None:
    try:
        flight_data.rsync(f"iii@{flight_data.host(args)}", f"{flight_data.REMOTE_ROOT}/{flight.path}/", target, on_bytes,
                          ssh_options=flight_data.ssh_options(args))
    except flight_data.CopyError as exc:
        raise HostError(str(exc)) from None


def select_for_pull(args: argparse.Namespace, flights: list[Flight], root: Path) -> tuple[list[Flight], list[Flight], list[str]]:
    notes: list[str] = []
    chosen = selected_flights(args, flights, notes)
    to_pull = [f for f in chosen if getattr(args, "repull", False) or local_copy(f, root) is None]
    return to_pull, [f for f in chosen if f not in to_pull], notes


def selected_flights(args: argparse.Namespace, flights: list[Flight], notes: list[str]) -> list[Flight]:
    """The closed flights a pull selects (default: every flown one; --all: every one)."""
    chosen = [f for f in _filtered(args, flights) if not f.open]
    if not getattr(args, "all", False):
        chosen = [f for f in chosen if f.flown or f.pseudo]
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
        flown = [f for f in chosen if f.flown and not f.pseudo]
        chosen = flown[-1:]
    return chosen


# ------------------------------------------------------------ PX4 log download

PX4_POLL_SECONDS = 1.0
# Give up following the download when the Runtime API stays unreadable this long.
PX4_STATUS_LOST_SECONDS = 60.0


@dataclass
class Px4Download:
    """How the daemon's download of PX4 logs onto the runtime host went."""

    outcome: str  # none | skipped | refused | done | failed | unavailable | interrupted
    detail: str = ""
    request: dict[str, Any] | None = None
    # The daemon's refusal code (PX4_LOG_ARMING_CHECK_NOT_RUNNING, PX4_LOG_SELECTION_FAILED, ...).
    code: str | None = None
    # The selected flights whose PX4 logs were not requested or the daemon
    # skipped: {flight path: why} (another profile's flight, no such flight).
    skipped: dict[str, str] = field(default_factory=dict)


# Refusals that need III booted (and PX4 on its DDS agent): III's arming
# authority holds the aircraft on the ground while a PX4 log downloads.
ARMING_CHECK_CODES = ("PX4_LOG_ARMING_CHECK_NOT_RUNNING", "PX4_LOG_ARMING_CHECK_NOT_CONFIRMED")
SELECTION_CODE = "PX4_LOG_SELECTION_FAILED"
PX4_LOG_TOLERANCE_SECONDS = 60.0


def px4_log_selectors(args: argparse.Namespace) -> list[dict[str, Any]]:
    """``--px4-log`` as the daemon's selectors; ValueError when one is not understood."""
    tolerance = float(getattr(args, "px4_log_tolerance", None) or PX4_LOG_TOLERANCE_SECONDS)
    if tolerance < 0:
        raise ValueError("--px4-log-tolerance must not be negative")
    selectors: list[dict[str, Any]] = []
    for text in getattr(args, "px4_log", None) or []:
        value = str(text).strip()
        if value == "latest":
            selector: dict[str, Any] = {"kind": "latest"}
        elif value in ("latest-flown", "latest_flown"):
            selector = {"kind": "latest_flown"}
        elif value.isdigit():
            selector = {"kind": "id", "id": int(value)}
        else:
            when = parse_log_time(value)
            if when is None:
                raise ValueError(f"--px4-log {value}: not latest, latest-flown, a PX4 log id or a UTC time "
                                 "(2026-12-04T14:06:04Z or 2026-12-04_14-06-04Z)")
            selector = {"kind": "time", "time": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "tolerance_seconds": tolerance}
        if selector not in selectors:
            selectors.append(selector)
    return selectors


def parse_log_time(value: str) -> datetime | None:
    """A UTC time as ``2026-12-04T14:06:04Z``, ``2026-12-04 14:06:04`` or a log name ``2026-12-04_14-06-04Z[.ulg]``."""
    text = value.strip()
    text = text[:-4] if text.endswith(".ulg") else text
    parsed = parse_id(text if text.endswith("Z") else text + "Z") if "_" in text else None
    if parsed is None:
        parsed = parse_time(text.replace(" ", "T", 1))
    return parsed.astimezone(timezone.utc) if parsed is not None else None


def _selector_text(selectors: Sequence[dict[str, Any]]) -> str:
    def one(selector: dict[str, Any]) -> str:
        if selector["kind"] == "id":
            return f"id {selector['id']}"
        if selector["kind"] == "time":
            return f"the one closed nearest {selector['time']}"
        return str(selector["kind"]).replace("_", "-")
    return ", ".join(one(selector) for selector in selectors)


def follow_px4_request(api: RuntimeApiClient, request: dict[str, Any], progress: Progress, *,
                       clock: Callable[[], float] = time.monotonic,
                       sleep: Callable[[float], None] = time.sleep) -> Px4Download:
    """Follow a daemon PX4 log request (``px4_log.request``) until it ends."""
    request_id = request.get("id")
    last_read = clock()
    try:
        while True:
            sleep(PX4_POLL_SECONDS)
            try:
                state = api.flight_data_status()
                current = ((state or {}).get("px4_log") or {})
            except (RuntimeApiError, OSError, ValueError):
                current = {}
            found = current.get("request") or {}
            if found.get("id") != request_id:
                if clock() - last_read > PX4_STATUS_LOST_SECONDS:
                    return Px4Download("unavailable", "the PX4 log request could no longer be followed; "
                                       "'iii flight-data status' shows it", request)
                continue
            last_read = clock()
            request = found
            line = f"  PX4 logs {int(found.get('done') or 0)}/{found.get('total') if found.get('total') is not None else '?'}"
            if current.get("state") == "downloading" and current.get("file"):
                fraction = float(current.get("progress") or 0.0)
                eta = current.get("eta_seconds")
                line += (f"  {current['file']} {_bar(fraction)} {fraction * 100:3.0f}%  "
                         f"of {_size(int(current.get('size_bytes') or 0))}"
                         + (f", {_duration(float(eta))} left" if eta is not None else ""))
            else:
                line += f"  {found.get('detail') or current.get('detail') or ''}"
            progress.update(line)
            if found.get("state") in ("done", "failed"):
                progress.line(f"  PX4 logs: {found.get('detail') or found.get('state')}")
                if found.get("state") == "failed" and found.get("refused"):
                    # Stopped before any log because the aircraft armed, the
                    # arming lock could not hold or a named log was not found,
                    # after the daemon accepted it: a refusal like the up-front
                    # one, so nothing is copied.
                    return Px4Download("refused", str(found.get("detail") or found.get("error") or "refused"),
                                       found, found.get("code"))
                return Px4Download(str(found["state"]), str(found.get("error") or found.get("detail") or ""), found)
    except KeyboardInterrupt:
        progress.line("  Interrupted: the PX4 log request goes on on the runtime host ('iii flight-data status').")
        return Px4Download("interrupted", "interrupted", request)


def daemon_px4_state(args: argparse.Namespace, api: RuntimeApiClient) -> tuple[str, datetime | None]:
    """The daemon's runtime profile (its PX4 logs are the only ones it downloads) and its last PX4 log listing.

    From its flight data status, which reports the profile provisioned on the
    runtime host ("" when it does not: the daemon then skips what it cannot serve).
    """
    try:
        state = api.flight_data_status()
    except (RuntimeApiError, OSError, ValueError):
        state = {}
    state = state if isinstance(state, dict) else {}
    profile = str(state.get("profile") or "")
    return profile, parse_time((state.get("px4_log") or {}).get("last_listed_at"))


def _other_profile_reason(profile: str, flight: Flight) -> str:
    return (f"a flight of the {flight.profile} profile; the runtime host runs {profile} and downloads only "
            f"{profile} flights' PX4 logs")


def download_px4_logs(args: argparse.Namespace, flights: Sequence[Flight], progress: Progress, *,
                      selectors: Sequence[dict[str, Any]] = (),
                      clock: Callable[[], float] = time.monotonic,
                      sleep: Callable[[float], None] = time.sleep) -> Px4Download:
    """Have the daemon download the flights' PX4 logs still on PX4 and the PX4 logs named, and follow it.

    Only the flights of the daemon's profile are requested: the daemon
    downloads into its own profile's flights. The others' PX4 logs stay on
    PX4 and are reported as skipped with the reason (``Px4Download.skipped``).
    """
    candidates = [f for f in flights if not f.pseudo and (f.px4_on_px4 or f.px4_listing_pending)]
    if not candidates and not selectors:
        return Px4Download("none")
    api = _api(args)
    profile, last_listed = daemon_px4_state(args, api)
    ours = [f for f in candidates if not profile or f.profile == profile]
    skipped = {f.path: _other_profile_reason(profile, f) for f in candidates if f not in ours and f.px4_on_px4}
    # A flight cut moments ago has no PX4 log noted yet: the daemon lists PX4
    # first, notes it and downloads it with the others.
    served = [f for f in ours if f.px4_on_px4 or f.px4_listing_pending_since(last_listed)]
    if skipped:
        others = [f for f in candidates if f.path in skipped]
        progress.line(f"Not downloading {_plural(sum(len(f.px4_on_px4) for f in others), 'PX4 log')} of "
                      f"{_plural(len(others), 'flight')} of "
                      f"{', '.join(sorted({f.profile for f in others}))}: {flight_data.where(args)} runs {profile} "
                      f"and downloads only {profile} flights' PX4 logs.")
    wanted = [f.id for f in served]
    if not wanted and not selectors:
        return Px4Download("none", skipped=skipped)
    if getattr(args, "skip_px4_download", False):
        return Px4Download("skipped", "--skip-px4-download: the PX4 logs stay on PX4", skipped=skipped)
    count = sum(len(f.px4_on_px4) for f in served)
    pending = sum(1 for f in served if not f.px4_on_px4)
    parts = []
    if count:
        parts.append(f"{_plural(count, 'PX4 log')} of {_plural(len(served) - pending, 'flight')}")
    if pending:
        parts.append(f"the PX4 log of {_plural(pending, 'flight')} that just ended")
    if selectors:
        parts.append(f"the PX4 log(s) named ({_selector_text(selectors)})")
    progress.line(f"Downloading {' and '.join(parts)} from PX4 onto {flight_data.where(args)} "
                  "(arming is refused meanwhile).")
    try:
        reply = (api.flight_data_px4_download(wanted, px4_logs=list(selectors)) if selectors
                 else api.flight_data_px4_download(wanted))
    except (RuntimeApiError, OSError, ValueError) as exc:
        return Px4Download("unavailable", f"the Runtime API could not be asked to download the PX4 logs: {exc}",
                           skipped=skipped)
    if not isinstance(reply, dict) or not reply.get("ok"):
        error = (reply or {}).get("error") if isinstance(reply, dict) else reply
        code = (reply or {}).get("code") if isinstance(reply, dict) else None
        return Px4Download("refused", str(error or "refused"), None, code, skipped=skipped)
    result = reply.get("result") or {}
    by_id = {f.id: f for f in served}
    for item in result.get("skipped") or []:
        if isinstance(item, dict) and item.get("flight_id") in by_id:
            skipped[by_id[item["flight_id"]].path] = str(item.get("detail") or item.get("reason") or "skipped")
    if any(isinstance(item, dict) for item in result.get("skipped") or []):
        progress.line("  Skipped by the runtime host: " + "; ".join(
            f"{item.get('flight_id')} ({item.get('detail') or item.get('reason')})"
            for item in result["skipped"] if isinstance(item, dict)))
    request = result.get("request")
    if not request:
        return Px4Download("none", str(result.get("detail") or ""), skipped=skipped)
    download = follow_px4_request(api, request, progress, clock=clock, sleep=sleep)
    download.skipped = skipped
    return download


# ----------------------------------------------------------------- the report

REPORT_EDGE_SECONDS = 30.0
BAG_GAP_SECONDS = 2.0


@dataclass(frozen=True)
class ReportLine:
    flight: str
    part: str
    ok: bool
    text: str
    # A missing or broken part of the record: FAIL instead of WARN.
    failed: bool = False

    @property
    def result(self) -> str:
        return "OK" if self.ok else ("FAIL" if self.failed else "WARN")

    def as_dict(self) -> dict[str, Any]:
        return {"flight": self.flight, "part": self.part, "result": self.result, "text": self.text}


def profile_topics(profile: str, environment: dict[str, str] | None = None) -> list[str] | None:
    """The topics a profile's recording manifest lists; None when it records every topic."""
    root = flight_data.workspace_root(environment)
    if root is None:
        return None
    path = root / "src" / "III-Drone-Supervision" / "config" / "recording" / f"{profile}.yaml"
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(document, dict) or document.get("all_topics"):
        return None
    return [str(topic) for topic in document.get("topics") or []]


def _bag_info(bag: Path) -> dict[str, Any]:
    info = yaml.safe_load((bag / "metadata.yaml").read_text(encoding="utf-8"))
    info = (info or {}).get("rosbag2_bagfile_information")
    if not isinstance(info, dict):
        raise ValueError("no rosbag2_bagfile_information")
    return info


def _storage_has_data(folder: Path) -> bool:
    """A rosbag2 storage file with data directly in ``folder``."""
    try:
        return any(f.suffix in (".mcap", ".db3") and f.is_file() and f.stat().st_size > 0 for f in folder.iterdir())
    except OSError:  # silent: unreadable folder; judged as holding no data
        return False


def _live_recording_has_data(bag: Path) -> bool:
    """The boot's recording writes ``bag``'s data in ``<profile>/.recording/<recording>/`` (its
    ``owner.json`` names the bag folder relative to the profile) until a split or the stop moves it in."""
    profile_root = bag.parent.parent.parent
    try:
        folders = [d for d in (profile_root / ".recording").iterdir() if d.is_dir()]
    except OSError:  # silent: no live recording here (a pulled copy, or none running)
        return False
    for folder in folders:
        try:
            owner = json.loads((folder / "owner.json").read_text(encoding="utf-8"))
            if (profile_root / str(owner["target"])).resolve() != bag.resolve():
                continue
            if any(f.suffix in (".mcap", ".db3") and f.is_file() and f.stat().st_size > 0
                   for f in folder.rglob("*")):
                return True
        except (OSError, ValueError, KeyError, TypeError):  # silent: not this flight's recording
            continue
    return False


def rosbag_report(flight: Flight, here: Path, topics_listed: list[str] | None) -> tuple[bool, str]:
    meta = flight.meta
    bags = sorted((d for d in here.glob("rosbag*") if d.is_dir()), key=lambda d: (len(d.name), d.name))
    if not bags:
        return False, "no rosbag"
    problems: list[str] = []
    spans: list[tuple[float, float, str]] = []
    topics: set[str] = set()
    messages = 0
    recording: list[str] = []
    for bag in bags:
        try:
            info = _bag_info(bag)
        except (OSError, ValueError, TypeError, yaml.YAMLError):
            # The open flight's last bag is still being recorded: its metadata.yaml is written
            # when the recording splits or stops. Only data so far tells whether it records:
            # in the bag folder itself (`ros2 bag record`), or in the boot's live recording
            # whose owner.json names this bag folder (docs/flight-data.md "Recording").
            if flight.open and bag == bags[-1] and (_storage_has_data(bag) or _live_recording_has_data(bag)):
                recording.append(bag.name)
                continue
            problems.append(f"{bag.name} has no readable metadata.yaml")
            continue
        files = list(info.get("relative_file_paths") or [])
        broken = [name for name in files if not (bag / name).is_file() or (bag / name).stat().st_size == 0]
        if broken:
            problems.append(f"{bag.name}: {', '.join(broken)} missing or empty")
        try:
            start = int(info["starting_time"]["nanoseconds_since_epoch"]) / 1e9
            duration = int(info["duration"]["nanoseconds"]) / 1e9
            spans.append((start, start + duration, bag.name))
        except (KeyError, TypeError, ValueError):
            problems.append(f"{bag.name}: no start time or duration")
        messages += int(info.get("message_count") or 0)
        for entry in info.get("topics_with_message_count") or []:
            try:
                if int(entry.get("message_count") or 0) > 0:
                    topics.add(str(entry["topic_metadata"]["name"]))
            except (KeyError, TypeError, AttributeError):
                continue
    if spans and messages == 0:
        problems.append("no messages")
    # Bags recorded before a clock step keep the stale clock: rosbag.clock_offsets
    # names the seconds to add (docs/flight-data.md "Flights"); the recording
    # split at the step continues in the next bag, which is no restart.
    offsets = dict(((meta.get("rosbag") or {}).get("clock_offsets") or {}))
    spans = sorted((start + float(offsets.get(name) or 0.0), end + float(offsets.get(name) or 0.0), name)
                   for start, end, name in spans)
    for (_, end, first), (start, _, second) in zip(spans, spans[1:]):
        if start - end > BAG_GAP_SECONDS:
            problems.append(f"gap of {_duration(start - end)} between {first} and {second}")
    restarts = len(bags) - 1 - sum(1 for name in offsets if name != bags[-1].name)
    if restarts > 0:
        problems.append(f"{len(bags)} bags (the recorder restarted)")
    corrected = bool(meta.get("clock_corrected_seconds")) and not offsets
    note = ""
    if flight.ended_by_power_off:
        note = "ended by power-off (not flown, disarmed)"
    elif meta.get("cut_off") or (not meta.get("ended_at") and not flight.open):
        problems.append("cut off (repaired)" if meta.get("cut_off_repaired")
                        else "cut off (power loss, crash or daemon restart)")
    elif spans and not corrected:
        flight_start, flight_end = parse_time(meta.get("started_at")), parse_time(meta.get("ended_at"))
        if flight_start and spans[0][0] - flight_start.timestamp() > REPORT_EDGE_SECONDS:
            problems.append(f"starts {_duration(spans[0][0] - flight_start.timestamp())} after the flight")
        if flight_end and flight_end.timestamp() - spans[-1][1] > REPORT_EDGE_SECONDS:
            problems.append(f"ends {_duration(flight_end.timestamp() - spans[-1][1])} before the flight ended")
    duration = sum(end - start for start, end, _ in spans)
    text = f"{_duration(duration)}, {_plural(len(topics), 'topic')}"
    if topics_listed:
        absent = [topic for topic in topics_listed if topic not in topics]
        text = f"{_duration(duration)}, {len(topics_listed) - len(absent)}/{len(topics_listed)} listed topics"
        if absent and flight.flown:
            problems.append(f"no messages on {', '.join(absent[:4])}" + (f" and {len(absent) - 4} more"
                                                                          if len(absent) > 4 else ""))
    text += f", {_plural(len(bags), 'bag')}"
    if offsets:
        text += f" ({', '.join(sorted(offsets))} re-dated by its clock offset)"
    if note:
        text += f", {note}"
    if recording:
        text += f" ({', '.join(recording)} recording: the open flight)"
    if problems:
        return False, text + "; " + "; ".join(problems)
    return True, text + ", readable"


def logs_report(here: Path, *, open_flight: bool = False) -> tuple[bool, str]:
    logs = here / "logs"
    nodes = sorted(p.parent.name for p in logs.glob("*/output.log")
                   if p.parent.name != "journal" and p.stat().st_size > 0) if logs.is_dir() else []
    journal = sorted(p.name for p in (logs / "journal").glob("*.log")) if (logs / "journal").is_dir() else []
    # The copy creates the folder; it stays empty when the services logged
    # nothing during the flight (a short one, e.g. cut by the operator).
    quiet = not journal and (logs / "journal").is_dir()
    problems = []
    if not nodes:
        problems.append("no node output")
    # The journal is copied when the flight closes.
    if not journal and not open_flight and not quiet:
        problems.append("no journal copy")
    text = f"{_plural(len(nodes), 'node log')}, " + (
        f"journal ({', '.join(journal)})" if journal else
        "journal copied when the flight closes" if open_flight else
        "journal copied (the services logged nothing during the flight)" if quiet else "no journal")
    return (False, text + "; " + "; ".join(problems)) if problems else (True, text)


def px4_report(flight: Flight, here: Path, skipped: str | None = None) -> list[tuple[bool, str]]:
    """OK or WARN per PX4 log of the flight; ``skipped``: why its logs on PX4 were not downloaded."""
    if flight.unknown:
        logs = sorted(here.glob("px4/**/*.ulg"))
        return [(True, f"{_plural(len(logs), 'PX4 log')} no flight claims")]
    if flight.px4_only:
        return [(ok, text) for _, ok, text in px4_only_lines(flight, here, {}, {})]
    if not flight.px4_logs:
        if flight.flown:
            return [(False, "no PX4 log listed for this flight (PX4's logs not listed yet?)")]
        return [(True, "none (not flown)")]
    out = []
    for entry in flight.px4_logs:
        name, state, size = str(entry.get("file")), px4_state(entry), int(entry.get("size") or 0)
        if state == "pulled":
            local = here / "px4" / name
            if local.is_file() and (not size or local.stat().st_size == size):
                out.append((True, f"{name} pulled ({_size(size or local.stat().st_size)})"))
            else:
                out.append((False, f"{name} is on the runtime host but not complete here"))
        elif state == "missing":
            out.append((False, f"{name} missing: PX4 no longer has it and it was never pulled"))
        elif state == "downloading":
            out.append((False, f"{name} still downloading on the runtime host"))
        elif skipped:
            out.append((False, f"{name} on PX4 ({_size(size)}), not downloaded: {skipped}"))
        else:
            out.append((False, f"{name} still on PX4 ({_size(size)}); pull again once disarmed and landed"))
    return out


def _item_note(item: dict[str, Any]) -> str:
    """'id 3, latest-flown: a flight in it' for a request's file item."""
    parts = []
    if item.get("id") is not None:
        parts.append(f"id {item['id']}")
    if item.get("selector"):
        parts.append(str(item["selector"]))
    note = ", ".join(parts)
    if item.get("flown") is True:
        note += ": a flight in it"
    elif item.get("flown") is False:
        note += ": no flight in it"
    return f" ({note})" if note else ""


def px4_only_lines(flight: Flight, here: Path, items: dict[str, dict[str, Any]],
                   conflicts: dict[str, str], *, touched: set[str] | None = None) -> list[tuple[str, bool, str]]:
    """(file, ok, text) per PX4 log of no flight: here at the host's size, or why not.

    ``items``: the request's file items by file; ``conflicts``: logs here that
    differ from the host's (kept here, not noted as pulled); ``touched``: show
    only these and the named ones, and count the rest.
    """
    out = []
    quiet = 0
    for name, size in sorted(flight.files, reverse=True):
        if not name.endswith(".ulg"):
            continue
        item = items.get(name) or {}
        if touched is not None and name not in touched and not item and name not in conflicts:
            quiet += 1
            continue
        note = _item_note(item)
        local = here / name
        if name in conflicts:
            out.append((name, False, f"{name}{note} differs from the copy here ({conflicts[name]}); the copy here "
                                     "is kept and the host's is not noted as pulled"))
        elif local.is_file() and local.stat().st_size == size:
            what = "already here" if item.get("already_here") else "pulled"
            out.append((name, True, f"{name}{note} {what} ({_size(size)})"))
        else:
            out.append((name, False, f"{name}{note} is on the runtime host but not complete here"))
    if quiet:
        out.append(("", True, f"{_plural(quiet, 'more PX4 log')} of no flight already here"))
    if not out:
        out.append(("", True, "no PX4 log of no flight on the runtime host"))
    return out


def record_report(label: str, here: Path, *, open_flight: bool = False) -> list[ReportLine]:
    """The record's own parts (software, parameters, missions, resources, logs,
    message definitions): ``iii_drone_contracts.flight_record``."""
    try:
        from iii_drone_contracts import flight_record
    except ImportError as exc:  # an older installed contracts package
        return [ReportLine(label, "record", False, f"cannot verify the record ({exc}); reinstall the CLI")]
    checks = flight_record.verify_flight(here, open_flight=open_flight)
    return [ReportLine(label, check.part, check.level == flight_record.OK, check.text,
                       failed=check.level == flight_record.FAIL)
            for check in checks if check.part != "record" or check.level != flight_record.OK]


def flight_report(flight: Flight, here: Path, topics_listed: list[str] | None,
                  skipped: str | None = None) -> list[ReportLine]:
    label = flight.label
    lines: list[ReportLine] = []
    if not flight.pseudo:
        lines.append(ReportLine(label, "rosbag", *rosbag_report(flight, here, topics_listed)))
        lines.append(ReportLine(label, "III logs", *logs_report(here, open_flight=flight.open)))
    lines += [ReportLine(label, "PX4 log", ok, text) for ok, text in px4_report(flight, here, skipped)]
    if not flight.pseudo:
        lines += record_report(label, here, open_flight=flight.open)
    return lines


def render_report(lines: Sequence[ReportLine]) -> list[str]:
    out = ["Report:"]
    current = None
    for line in lines:
        if line.flight != current:
            current = line.flight
            out.append(f"  {current}")
        out.append(f"    {line.part:<9} {line.result:<4}  {line.text}")
    return out


# ------------------------------------------------------------------- pull


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def host_hashes(args: argparse.Namespace, flight: Flight, names: Sequence[str]) -> dict[str, str]:
    """The SHA-256 of these files of ``flight`` on the host."""
    if not names:
        return {}
    reply = _run_helper(args, ["hash", _root(args), flight.path, *names], "reading the PX4 logs' checksums")
    return {str(name): str(digest) for name, digest in (reply.get("hashes") or {}).items()}


def mark_px4_only_on_host(args: argparse.Namespace, flight: Flight, files: Sequence[tuple[str, int]]) -> dict[str, Any]:
    """Note these PX4 logs of no flight as pulled on the host (each still at that size there)."""
    if not files:
        return {"marked": [], "refused": []}
    return _run_helper(args, ["mark_px4_only", _root(args), flight.path, *(f"{name}={size}" for name, size in files)],
                       "marking the PX4 logs of no flight pulled")


def px4_only_copy(args: argparse.Namespace, flight: Flight, target: Path, on_bytes: Callable[[int], None]) -> None:
    """Copy the host's PX4 logs of no flight that are not here; never touches a file already here."""
    try:
        flight_data.rsync(f"iii@{flight_data.host(args)}", f"{flight_data.REMOTE_ROOT}/{flight.path}/", target, on_bytes,
                          ssh_options=flight_data.ssh_options(args), extra_args=("--ignore-existing",))
    except flight_data.CopyError as exc:
        raise HostError(str(exc)) from None


def px4_only_verify(args: argparse.Namespace, flight: Flight, here: Path,
                    copied: set[str]) -> tuple[list[tuple[str, int]], dict[str, str]]:
    """The PX4 logs of no flight here that are the host's (to note as pulled) and those that differ.

    A log copied now is the host's; one that was here already (fetched by
    hand, or an earlier pull) is compared by size, then by SHA-256 unless the
    host noted it as pulled at that size before.
    """
    same: list[tuple[str, int]] = []
    conflicts: dict[str, str] = {}
    to_hash: list[tuple[str, int]] = []
    for name, size in flight.files:
        local = here / name
        try:
            local_size = local.stat().st_size
        except OSError:
            continue  # not here (the copy failed)
        if local_size != size:
            conflicts[name] = f"{_size(local_size)} here, {_size(size)} on the host"
        elif name in copied or (name, size) in flight.marked:
            same.append((name, size))
        else:
            to_hash.append((name, size))
    hashes = host_hashes(args, flight, [name for name, _ in to_hash]) if to_hash else {}
    for name, size in to_hash:
        if hashes.get(name) == _sha256(here / name):
            same.append((name, size))
        else:
            conflicts[name] = "same size, different content" if name in hashes else "the host's checksum was not read"
    return same, conflicts


def pull(args: argparse.Namespace, *, clock: Callable[[], float] = time.monotonic,
         sleep: Callable[[float], None] = time.sleep) -> CommandResult:
    remote = flight_data.remote(args)
    root = flight_data.local_root(args) if remote else (flight_data.local_root(args) or Path(_root(args)))
    if root is None:
        return _result(Outcome.USAGE_ERROR, "III_FLIGHT_DATA_NO_WORKSPACE", "No III workspace found for flight-data/.",
                       action="pull", args=args,
                       findings=(Finding("III_FLIGHT_DATA_NO_WORKSPACE", "run the command inside the workspace, or give --dest"),),
                       next_actions=(NextAction(("iii", "flight-data", "pull", "--help"), "See the options."),))
    try:
        selectors = px4_log_selectors(args)
    except ValueError as exc:
        return _result(Outcome.USAGE_ERROR, "III_FLIGHT_DATA_PX4_LOG_SELECTOR", f"{exc}.", action="pull", args=args,
                       findings=(Finding("III_FLIGHT_DATA_PX4_LOG_SELECTOR", str(exc)),),
                       next_actions=(NextAction(("iii", "flight-data", "px4-logs"), "List PX4's logs by id and time."),))
    try:
        flights, _ = read_flights(args)
    except HostError as exc:
        return _unavailable("pull", args, exc)
    cut_findings: list[Finding] = []
    if offer_cut(args, flights, cut_findings):
        try:  # the cut closed the newest flight: it is the one to pull
            flights, _ = read_flights(args)
        except HostError as exc:
            return _unavailable("pull", args, exc)
    notes: list[str] = []
    # --px4-log alone pulls only the logs it names (and the flights they end in).
    flight_selection = any(getattr(args, name, None) for name in ("latest", "name", "all", "since"))
    chosen = selected_flights(args, flights, notes) if flight_selection or not selectors else []
    findings = cut_findings + [Finding("III_FLIGHT_DATA_NOT_PULLED", note, severity="warning") for note in notes]
    progress = Progress(getattr(args, "_iii_progress_stream", None), clock=clock)

    # 1. PX4's logs onto the runtime host (the daemon), then the copy.
    download = download_px4_logs(args, chosen, progress, selectors=selectors, clock=clock, sleep=sleep)
    if download.outcome == "refused":
        return _refused_pull(args, download)
    if download.outcome == "interrupted":
        return _result(Outcome.INTERRUPTED, "III_FLIGHT_DATA_PULL_INTERRUPTED",
                       "The pull was interrupted while PX4's logs downloaded on the runtime host.",
                       action="pull", args=args,
                       next_actions=(NextAction(("iii", "flight-data", "pull", *_pull_selection(args)),
                                                "Pull again once the download is done."),))
    if download.outcome in ("failed", "unavailable"):
        findings.append(Finding("III_FLIGHT_DATA_PX4_DOWNLOAD_FAILED", f"PX4 log download: {download.detail}",
                                severity="warning"))
    elif download.outcome == "skipped":
        findings.append(Finding("III_FLIGHT_DATA_PX4_DOWNLOAD_SKIPPED", download.detail, severity="warning"))
    findings += skipped_findings(chosen, download.skipped)
    items = [item for item in ((download.request or {}).get("files") or []) if isinstance(item, dict)]
    if download.outcome not in ("none", "skipped"):
        try:  # the flights again: their PX4 logs and files changed
            flights, _ = read_flights(args)
        except HostError as exc:
            return _unavailable("pull", args, exc)
        by_path = {f.path: f for f in flights}
        chosen = [by_path.get(f.path, f) for f in chosen]
        # The flights and the px4-only folder the named logs went into.
        profile = str((download.request or {}).get("profile") or "")
        for item in items:
            if item.get("state") != "pulled" or not item.get("file"):
                continue
            if item.get("flight_id"):
                found = [f for f in flights if f.id == item["flight_id"] and not f.pseudo
                         and (not profile or f.profile == profile)]
            else:
                found = [f for f in flights if f.px4_only and (not profile or f.profile == profile)]
            chosen += [f for f in found[:1] if f not in chosen]
    named_px4_only = {str(item["file"]): item for item in items if item.get("px4_only") and item.get("file")}

    # 2. The copy here (SIM: the flights are already here).
    pulled: list[Flight] = []
    failed: list[tuple[Flight, str]] = []
    removed: list[str] = []
    copied_logs: dict[str, set[str]] = {}
    started = clock()
    to_pull = [f for f in chosen if remote and (getattr(args, "repull", False) or local_copy(f, root) is None)]
    skipped = [f for f in chosen if f not in to_pull]
    shown = flight_data.shown(root)
    if to_pull:
        progress.line(f"Pulling {_plural(len(to_pull), 'flight')} ({_size(sum(f.size for f in to_pull))}) from "
                      f"{flight_data.host(args)} into {shown}" + (f"; {len(skipped)} already there" if skipped else "")
                      + ".")
    width = len(str(len(to_pull)))
    try:
        for index, flight in enumerate(to_pull, start=1):
            prefix = f"  [{index:>{width}}/{len(to_pull)}] {flight.profile}/{flight.label}"
            began = clock()
            target = root / flight.path
            missing = [(n, size) for n, size in flight.files if not (target / n).exists()] if flight.px4_only else []
            total = sum(size for _, size in missing) if flight.px4_only else flight.size

            def report(done: int, total=total, prefix=prefix, began=began) -> None:
                elapsed = clock() - began
                fraction = min(1.0, done / total) if total else 1.0
                rate = done / elapsed if elapsed > 0.5 else 0.0
                progress.update(f"{prefix} {_bar(fraction)} {fraction * 100:3.0f}%  "
                                f"{done / 1e6:6.1f}/{total / 1e6:.1f} MB  {rate / 1e6:5.1f} MB/s")

            try:
                report(0)
                if flight.px4_only:
                    px4_only_copy(args, flight, target, report)
                    copied_logs[flight.path] = {n for n, size in missing if (target / n).is_file()
                                                and (target / n).stat().st_size == size}
                else:
                    copy_flight(args, flight, target, report)
            except (HostError, OSError) as exc:
                failed.append((flight, str(exc)))
                progress.line(f"{prefix}  FAILED: {exc}")
                continue
            pulled.append(flight)
            progress.line(f"{prefix}  {_size(total):>9} in {_duration(clock() - began)}")
    except KeyboardInterrupt:
        progress.line("  Interrupted; the flight in progress is partly copied and completes next time.")
        return _result(Outcome.INTERRUPTED, "III_FLIGHT_DATA_PULL_INTERRUPTED", "The pull was interrupted.",
                       action="pull", args=args, next_actions=(NextAction(("iii", "flight-data", "pull"), "Pull the rest."),))
    findings += [Finding("III_FLIGHT_DATA_PULL_FAILED", f"{f.path}: {why}") for f, why in failed]
    marked: list[str] = []
    conflicts: dict[str, dict[str, str]] = {}
    if remote:
        # The host's retention deletes only flights (and PX4 logs of no flight) it knows were pulled.
        failed_now = {f.path for f, _ in failed}
        copies = [(f, here) for f in chosen if f.path not in failed_now and not f.px4_only
                  for here in [local_copy(f, root)] if here is not None]
        try:
            reply = mark_pulled_on_host(args, copies)
        except HostError as exc:
            reply = {"marked": [], "refused": [[f.path, str(exc)] for f, _ in copies]}
        marked = [str(path) for path in reply.get("marked") or []]
        refused_marks = [(str(path), str(why)) for path, why in reply.get("refused") or []]
        for flight in [f for f in chosen if f.px4_only and f.path not in failed_now]:
            try:
                same, conflicts[flight.path] = px4_only_verify(args, flight, root / flight.path,
                                                               copied_logs.get(flight.path, set()))
                new_marks = [(name, size) for name, size in same if (name, size) not in flight.marked]
                reply = mark_px4_only_on_host(args, flight, new_marks)
            except (HostError, OSError) as exc:
                refused_marks.append((flight.path, str(exc)))
                continue
            marked += [f"{flight.path}/{name}" for name in reply.get("marked") or []]
            refused_marks += [(f"{flight.path}/{name}", str(why)) for name, why in reply.get("refused") or []]
        if marked:
            progress.line(f"  {flight_data.host(args)} notes {_plural(len(marked), 'flight or PX4 log')} as pulled: its "
                          "retention may delete them when storage is short.")
        findings += [Finding("III_FLIGHT_DATA_NOT_MARKED_PULLED",
                             f"{path}: not noted as pulled on {flight_data.host(args)} ({why}); its retention keeps "
                             "it until a pull matches it", severity="warning") for path, why in refused_marks]
        removed = drop_stale_copies(flights, root)
        for line in removed:
            progress.line(f"  {line}")
        findings += [Finding("III_FLIGHT_DATA_STALE_COPY_REMOVED", line, severity="info") for line in removed]

    # 3. The report: every part of every selected flight here.
    failed_paths = {f.path for f, _ in failed}
    topics_cache: dict[str, list[str] | None] = {}
    report: list[ReportLine] = []
    for flight in chosen:
        if flight.path in failed_paths:
            report.append(ReportLine(flight.label, "copy", False, "not copied (see the problems)"))
            continue
        if flight.px4_only:
            notes_by_file = {name: {**item, "already_here": name not in copied_logs.get(flight.path, set())}
                             for name, item in named_px4_only.items()}
            touched = set(copied_logs.get(flight.path, set())) | set(named_px4_only)
            report += [ReportLine(flight.label, "PX4 log", ok, text) for _, ok, text in px4_only_lines(
                flight, root / flight.path, notes_by_file, conflicts.get(flight.path, {}),
                touched=touched if remote else None)]
            continue
        if flight.profile not in topics_cache:
            topics_cache[flight.profile] = profile_topics(flight.profile, flight_data.environment(args))
        report += flight_report(flight, root / flight.path, topics_cache[flight.profile],
                                download.skipped.get(flight.path))
    for item in items:
        if item.get("state") == "failed":
            what = item.get("file") or item.get("selector") or "PX4 log"
            report.append(ReportLine("PX4 logs named", "PX4 log", False, f"{what}{_item_note(item) if item.get('file') else ''}: "
                                                                         f"{item.get('error')}"))
    warnings = [line for line in report if not line.ok]
    display = "\n".join(render_report(report)) if report else ""
    failures = [line for line in warnings if line.failed]
    if failures:
        findings.append(Finding("III_FLIGHT_DATA_RECORD_INCOMPLETE",
                                f"{_plural(len(failures), 'part')} of the selected flight records missing or broken "
                                "(FAIL in the report): " + "; ".join(f"{line.flight} {line.part}" for line in failures[:6]),
                                severity="error"))
    if warnings:
        findings.append(Finding("III_FLIGHT_DATA_INCOMPLETE",
                                f"{_plural(len(warnings), 'part')} of the selected flights missing, cut off or "
                                "still on PX4 (WARN or FAIL in the report)", severity="warning"))
    not_pulled = [f for f in flights if not f.pseudo and not f.open and local_copy(f, root) is None
                  and f not in chosen]
    if not_pulled:
        findings.append(Finding(
            "III_FLIGHT_DATA_NOT_PULLED_ON_HOST",
            f"{_plural(len(not_pulled), 'closed flight')} on the host not here "
            f"({_plural(sum(1 for f in not_pulled if not f.flown), 'not flown')}: they hold operator commands and "
            "parameter changes too): pull them with 'iii flight-data pull --all'", severity="warning"))

    pulled_flights = [f for f in pulled if not f.px4_only]
    pulled_logs = [(name, size) for f in pulled if f.px4_only for name, size in f.files
                   if name in copied_logs.get(f.path, set())]
    what = [_plural(len(pulled_flights), "flight")] if pulled_flights or not pulled_logs else []
    if pulled_logs:
        what.append(_plural(len(pulled_logs), "PX4 log") + " of no flight")
    if not chosen:
        summary = "No closed flight matches the selection." if not selectors else "No PX4 log was pulled."
    elif remote:
        summary = (f"Pulled {' and '.join(what)} "
                   f"({_size(sum(f.size for f in pulled_flights) + sum(size for _, size in pulled_logs))}) "
                   f"into {shown} in {_duration(clock() - started)}" + (f"; {len(skipped)} already there" if skipped else "")
                   + ".")
    else:
        summary = f"The flights are on this computer ({shown}); {_plural(len(chosen), 'flight')} checked."
    if remote and chosen and not to_pull and not failed:
        code_override = "III_FLIGHT_DATA_UP_TO_DATE"
        if selectors and not flight_selection:
            summary = f"Nothing to copy: the PX4 log(s) named are already in {shown}."
        else:
            summary = (f"Nothing to copy: the {_plural(len(skipped), 'selected flight')} "
                       f"{'is' if len(skipped) == 1 else 'are'} already in {shown}.")
    else:
        code_override = None
    if failed and pulled:
        outcome, code = Outcome.PARTIAL, "III_FLIGHT_DATA_PULL_PARTIAL"
    elif failed:
        outcome, code, summary = Outcome.FAILED, "III_FLIGHT_DATA_PULL_FAILED", f"No flight was pulled from {flight_data.host(args)}."
    else:
        outcome = Outcome.WARNING if (notes or warnings or download.outcome in ("failed", "unavailable", "skipped")) \
            else Outcome.SUCCESS
        code = code_override or ("III_FLIGHT_DATA_PULLED" if remote else "III_FLIGHT_DATA_ALREADY_HERE")
    actions: tuple[NextAction, ...] = ()
    if failed:
        actions = (NextAction(("iii", "flight-data", "pull"), "Retry."),)
    elif any("still on PX4" in line.text for line in warnings):
        actions = (NextAction(("iii", "flight-data", "pull", *_pull_selection(args)),
                              "Pull again (disarmed and landed) to download the PX4 logs still on PX4."),)
    elif any(line.flight == "PX4 logs named" for line in warnings):
        actions = (NextAction(("iii", "flight-data", "px4-logs"), "List PX4's logs and name one by id."),)
    return _result(outcome, code, summary, action="pull", args=args, findings=findings, display=display,
                   next_actions=actions,
                   terminal="The flights are on this computer; the host keeps its copies.",
                   payload={"destination": str(root), "pulled": [f.path for f in pulled], "marked_pulled": marked,
                            "skipped": [f.path for f in skipped], "removed": removed,
                            "failed": [{"path": f.path, "error": why} for f, why in failed],
                            "px4_download": {"outcome": download.outcome, "detail": download.detail,
                                             "code": download.code, "request": download.request,
                                             "skipped": dict(download.skipped)},
                            "px4_logs": [{key: item.get(key) for key in (
                                "id", "file", "size", "listed", "selector", "flight_id", "px4_only", "state",
                                "already", "flown", "pulled_as", "error")} for item in items],
                            "px4_only_conflicts": [{"path": path, "file": name, "reason": why}
                                                   for path, found in conflicts.items() for name, why in found.items()],
                            "report": [line.as_dict() for line in report]})


def verify(args: argparse.Namespace) -> CommandResult:
    """``iii flight-data verify [<flight>|--all|--since]``: is each record complete?

    Each selected flight's copy here is checked part by part
    (``iii_drone_contracts.flight_record``: software, parameters, PX4
    parameters, message definitions, missions, resources, logs, plus the
    rosbag and PX4 log report of ``pull``). A flight on the host that is not
    here is reported, flown or not. Any FAIL fails the command.
    """
    try:
        flights, _now = read_flights(args)
    except HostError as exc:
        return _unavailable("verify", args, exc)
    root = flight_data.local_root(args)
    if root is None:
        return _result(Outcome.USAGE_ERROR, "III_FLIGHT_DATA_NO_WORKSPACE", "No III workspace found for flight-data/.",
                       action="verify", args=args)
    real = [f for f in flights if not f.pseudo]
    if getattr(args, "all", False) or getattr(args, "since", None):
        chosen = _filtered(args, real)
    else:
        flight, problem = resolve(real, args.name)
        if flight is None:
            return _result(Outcome.REJECTED, "III_FLIGHT_DATA_NOT_FOUND", problem[:1].upper() + problem[1:] + ".",
                           action="verify", args=args,
                           next_actions=(NextAction(("iii", "flight-data", "list"), "See the flights."),))
        chosen = [flight]
    remote = flight_data.remote(args)
    report: list[ReportLine] = []
    topics_cache: dict[str, list[str] | None] = {}
    missing_here = []
    for flight in chosen:
        here = (root / flight.path) if not remote else local_copy(flight, root)
        if here is None or not here.is_dir():
            if flight.open:
                report.append(ReportLine(flight.label, "copy", False, "the open flight: verified once it has closed "
                                                                      "and is pulled"))
            else:
                missing_here.append(flight)
                report.append(ReportLine(flight.label, "copy", False,
                                         f"not pulled here ({'flown' if flight.flown else 'not flown'}"
                                         f"{', cut off' if flight.state == 'cut off' else ''}): "
                                         "'iii flight-data pull --all'", failed=True))
            continue
        if flight.profile not in topics_cache:
            topics_cache[flight.profile] = profile_topics(flight.profile, flight_data.environment(args))
        report += flight_report(flight, here, topics_cache[flight.profile])
    failures = [line for line in report if line.failed]
    warnings = [line for line in report if not line.ok and not line.failed]
    findings = []
    if failures:
        findings.append(Finding("III_FLIGHT_DATA_RECORD_INCOMPLETE",
                                f"{_plural(len(failures), 'part')} missing or broken: "
                                + "; ".join(f"{line.flight} {line.part}" for line in failures[:8]), severity="error"))
    if warnings:
        findings.append(Finding("III_FLIGHT_DATA_RECORD_WARNINGS", f"{_plural(len(warnings), 'part')} with a warning",
                                severity="warning"))
    outcome = Outcome.FAILED if failures else Outcome.WARNING if warnings else Outcome.SUCCESS
    summary = (f"{_plural(len(chosen), 'flight record')} verified: "
               + ("complete." if outcome == Outcome.SUCCESS else
                  f"{len(failures)} FAIL, {len(warnings)} WARN."))
    actions = (NextAction(("iii", "flight-data", "pull", "--all"), "Pull the flights not here."),) if missing_here else ()
    return _result(outcome, "III_FLIGHT_DATA_VERIFIED" if outcome == Outcome.SUCCESS else "III_FLIGHT_DATA_VERIFY_FAILED"
                   if failures else "III_FLIGHT_DATA_VERIFY_WARNINGS", summary, action="verify", args=args,
                   findings=findings, display="\n".join(render_report(report)), next_actions=actions,
                   payload={"flights": [f.path for f in chosen], "report": [line.as_dict() for line in report]})


def skipped_findings(flights: Sequence[Flight], skipped: dict[str, str]) -> list[Finding]:
    """One warning per reason the PX4 logs of selected flights were not downloaded."""
    by_reason: dict[str, list[Flight]] = {}
    for flight in flights:
        if flight.path in skipped and flight.px4_on_px4:
            by_reason.setdefault(skipped[flight.path], []).append(flight)
    findings = []
    for reason, group in by_reason.items():
        profile = group[0].profile
        text = (f"{_plural(sum(len(f.px4_on_px4) for f in group), 'PX4 log')} of {_plural(len(group), 'flight')} "
                f"({', '.join(f.id for f in group)}) stay on PX4: {reason}")
        if reason.startswith(f"a flight of the {profile} profile"):
            text += (f". A pull while the runtime host runs {profile} ('iii host provision --profile {profile}') "
                     "downloads them into their flights")
        findings.append(Finding("III_FLIGHT_DATA_PX4_LOGS_SKIPPED", text, severity="warning"))
    return findings


def _refusal_next_action(args: argparse.Namespace, download: Px4Download) -> NextAction:
    """How to proceed after a request-level refusal, by its actual reason."""
    detail = download.detail.lower()
    again = ("iii", "flight-data", "pull", *_pull_selection(args))
    if download.code == "PX4_LOG_DOWNLOAD_BUSY" or "another px4 log download" in detail:
        return NextAction(("iii", "flight-data", "status"), "Wait for the running PX4 log download, then pull again.")
    if "link" in detail:
        return NextAction(again, "Pull again once the PX4 link is connected ('iii flight-data status').")
    if "clock" in detail:
        return NextAction(again, "Pull again once the onboard clock is synchronized ('iii flight-data status').")
    if "armed" in detail or "landed" in detail:
        return NextAction(again, "Pull again once the aircraft is disarmed and landed.")
    return NextAction(again, "Pull again.")


def _refused_pull(args: argparse.Namespace, download: Px4Download) -> CommandResult:
    """The daemon refused the download: nothing is copied; say how to proceed."""
    payload = {"px4_download": {"outcome": download.outcome, "detail": download.detail, "code": download.code,
                                "skipped": dict(download.skipped)}}
    if download.code in ARMING_CHECK_CODES:
        return _result(Outcome.REJECTED, "III_FLIGHT_DATA_PX4_DOWNLOAD_NEEDS_III",
                       f"PX4 log download refused: {download.detail}. Nothing was pulled.",
                       action="pull", args=args,
                       findings=(Finding("III_FLIGHT_DATA_PX4_DOWNLOAD_NEEDS_III", download.detail),),
                       next_actions=(NextAction(("iii", "system", "boot"), "Boot III (its arming authority)."),
                                     NextAction(("iii", "system", "status"),
                                                "Check that the arming authority is registered with PX4."),
                                     NextAction(("iii", "flight-data", "pull", *_pull_selection(args)),
                                                "Pull again.")),
                       payload=payload)
    if download.code == SELECTION_CODE:
        return _result(Outcome.REJECTED, "III_FLIGHT_DATA_PX4_LOG_NOT_FOUND",
                       f"PX4 log not pulled: {download.detail}. Nothing was pulled.",
                       action="pull", args=args,
                       findings=(Finding("III_FLIGHT_DATA_PX4_LOG_NOT_FOUND", download.detail),),
                       next_actions=(NextAction(("iii", "flight-data", "px4-logs"), "List PX4's logs by id and time."),),
                       payload=payload)
    return _result(Outcome.REJECTED, "III_FLIGHT_DATA_PX4_DOWNLOAD_REFUSED",
                   f"PX4 log download refused: {download.detail}. Nothing was pulled.",
                   action="pull", args=args,
                   findings=(Finding("III_FLIGHT_DATA_PX4_DOWNLOAD_REFUSED",
                                     f"the runtime host refused the whole download: {download.detail}"),),
                   next_actions=(_refusal_next_action(args, download),
                                 NextAction(("iii", "flight-data", "pull", *_pull_selection(args),
                                             "--skip-px4-download"),
                                            "Copy the flights now and leave their PX4 logs on PX4.")),
                   payload=payload)


def _pull_selection(args: argparse.Namespace) -> tuple[str, ...]:
    selection: list[str] = []
    if getattr(args, "latest", False):
        selection.append("--latest")
    if getattr(args, "all", False):
        selection.append("--all")
    for name in getattr(args, "name", None) or []:
        selection += ["--name", name]
    if getattr(args, "since", None):
        selection += ["--since", args.since]
    for value in getattr(args, "px4_log", None) or []:
        selection += ["--px4-log", str(value)]
    return tuple(selection)


# ----------------------------------------------------------------- px4-logs


PX4_LOGS_SHOWN = 20


def _here(row: dict[str, Any], root: Path | None, profile: str) -> str:
    """Whether the mirror here has a listed PX4 log at PX4's size."""
    if root is None:
        return "-"
    candidates = []
    if row.get("on_host"):
        candidates.append(root / profile / str(row["on_host"]))
    candidates.append(root / profile / PX4_ONLY / str(row.get("file")))
    for path in candidates:
        try:
            if path.stat().st_size == int(row.get("size") or -1):
                return "yes"
        except (OSError, ValueError):
            continue
    return "no"


def px4_logs(args: argparse.Namespace, *, clock: Callable[[], float] = time.monotonic,
             sleep: Callable[[float], None] = time.sleep) -> CommandResult:
    """``iii flight-data px4-logs``: PX4's logs, the flight each ends in (or none), on the host, here."""
    progress = Progress(getattr(args, "_iii_progress_stream", None), clock=clock)
    progress.line(f"Listing PX4's logs through {flight_data.where(args)} (nothing is downloaded).")
    api = _api(args)
    try:
        reply = api.flight_data_px4_download([], list_logs=True)
    except (RuntimeApiError, OSError, ValueError) as exc:
        reply = {"ok": False, "error": f"the Runtime API could not be asked: {exc}"}
    listing = None
    if isinstance(reply, dict) and reply.get("ok") and (reply.get("result") or {}).get("request"):
        listing = follow_px4_request(api, reply["result"]["request"], progress, clock=clock, sleep=sleep)
    if listing is None or listing.outcome != "done":
        detail = (listing.detail if listing is not None else
                  str((reply or {}).get("error") if isinstance(reply, dict) else reply) or "no reply")
        return _result(Outcome.INTERRUPTED if listing is not None and listing.outcome == "interrupted"
                       else Outcome.REJECTED, "III_FLIGHT_DATA_PX4_LOGS_UNAVAILABLE",
                       f"PX4's logs could not be listed: {detail}.", action="px4-logs", args=args,
                       findings=(Finding("III_FLIGHT_DATA_PX4_LOGS_UNAVAILABLE",
                                         "PX4's logs are listed only while the PX4 link is up, the aircraft is "
                                         f"disarmed and the onboard clock is trusted: {detail}"),),
                       next_actions=(NextAction(("iii", "flight-data", "status"), "See the PX4 link and logs."),))
    request = listing.request or {}
    rows = [row for row in request.get("listed") or [] if isinstance(row, dict)]
    profile = str(request.get("profile") or "")
    root = flight_data.local_root(args) if flight_data.remote(args) else None
    limit = int(getattr(args, "limit", PX4_LOGS_SHOWN) or 0)
    shown_rows = rows[:limit] if limit > 0 else rows
    table = [["ID", "CLOSED (UTC)", "SIZE", "FLIGHT", "ON HOST", "HERE"]]
    out = []
    for row in shown_rows:
        if row.get("flight_id"):
            flight = str(row["flight_id"]) + (" (open)" if row.get("flight_open") else "")
        else:
            flight = "no flight"
        if not row.get("closed"):
            host = "being written"
        elif row.get("on_host"):
            host = "px4-only" if str(row["on_host"]).startswith(PX4_ONLY + "/") else "yes"
        else:
            host = {"missing": "missing"}.get(str(row.get("flight_state") or ""), "no")
        here = _here(row, root, profile)
        listed = parse_time(row.get("listed"))
        table.append([str(row.get("id")), listed.strftime("%Y-%m-%d %H:%M:%S") if listed else "undated",
                      _size(int(row.get("size") or 0)), flight, host, here])
        out.append({**row, "here": here == "yes" if root is not None else None})
    lines = _table(table) if shown_rows else ["PX4 lists no log."]
    if limit > 0 and len(rows) > limit:
        lines.append(f"... {len(rows) - limit} older log(s); --limit 0 shows every one.")
    no_flight = [row for row in rows if not row.get("flight_id") and row.get("closed")]
    not_here = [row for row in no_flight if _here(row, root, profile) == "no"] if root is not None else []
    lines += ["", "'no flight': the log ended while III was not booted (or before this tree existed); "
                  "'iii flight-data pull --px4-log <id>' pulls it into flight-data/<profile>/px4-only/."]
    actions: list[NextAction] = []
    if not_here:
        actions.append(NextAction(("iii", "flight-data", "pull", "--px4-log", str(not_here[0].get("id"))),
                                  f"Pull the newest log of no flight not here yet (id {not_here[0].get('id')})."))
    actions.append(NextAction(("iii", "flight-data", "pull", "--px4-log", "latest-flown"),
                              "Pull the newest log that holds a flight."))
    summary = (f"PX4 lists {_plural(len(rows), 'log')} ({_size(sum(int(r.get('size') or 0) for r in rows))}); "
               f"{len(no_flight)} of no flight" + (f", {len(not_here)} of them not here" if root is not None else "")
               + ".")
    return _result(Outcome.SUCCESS, "III_FLIGHT_DATA_PX4_LOGS", summary, action="px4-logs", args=args,
                   display="\n".join(lines), next_actions=actions,
                   payload={"profile": profile, "logs": out, "count": len(rows)})


# ------------------------------------------------------------------- clear


def _doomed(args: argparse.Namespace, flights: list[Flight]) -> tuple[list[Flight], list[str]]:
    notes: list[str] = []
    chosen = _filtered(args, flights)
    if getattr(args, "not_flown", False):
        chosen = [f for f in chosen if not f.flown and not f.pseudo]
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
        [f.path, "-" if f.pseudo else ("yes" if f.flown else "not flown"), _size(f.size),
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


def cut(args: argparse.Namespace) -> CommandResult:
    """``iii flight-data cut [--note]``: close the open flight cleanly and open the next.

    For a battery swap or before switching the aircraft off: the bag is split
    and its metadata written, PX4's logs listed, the journal and the
    operator's commands copied, so the record is complete (not cut off).
    Refused while PX4 reports the aircraft armed or in the air, or a mission
    or custom operation is active.
    """
    note = getattr(args, "note", None)
    try:
        reply = _api(args).flight_data_cut(note)
    except (RuntimeApiError, OSError, ValueError) as exc:
        return _result(Outcome.FAILED, "III_FLIGHT_DATA_CUT_UNAVAILABLE",
                       f"The flight cut could not be requested on {flight_data.where(args)}.", action="cut",
                       args=args, findings=(Finding("III_FLIGHT_DATA_CUT_UNAVAILABLE", str(exc)),),
                       next_actions=(NextAction(("iii", "flight-data", "status"), "Check the flight data state."),))
    if not isinstance(reply, dict) or not reply.get("ok"):
        detail = str((reply or {}).get("error") if isinstance(reply, dict) else reply)
        return _result(Outcome.REJECTED, str((reply or {}).get("code") or "FLIGHT_CUT_REFUSED"),
                       f"The flight was not cut: {detail}.", action="cut", args=args,
                       findings=(Finding("III_FLIGHT_DATA_CUT_REFUSED", detail),),
                       next_actions=(NextAction(("iii", "flight-data", "status"), "See the open flight."),))
    result = reply.get("result") or {}
    closed, opened = result.get("closed"), result.get("opened")
    lines = [f"Flight {closed} closed" + (f"; flight {opened} is open." if opened else ".")]
    if result.get("note"):
        lines.append(str(result["note"]))
    if result.get("bags_needing_reindex"):
        lines.append(f"Its bag metadata is still being written ({', '.join(result['bags_needing_reindex'])}).")
    return _result(Outcome.SUCCESS, "III_FLIGHT_DATA_CUT", f"Flight {closed} closed cleanly.", action="cut",
                   args=args, display="\n".join(lines),
                   next_actions=(NextAction(("iii", "flight-data", "pull", "--latest"), "Pull it."),),
                   payload={"closed": closed, "opened": opened})


def _ask(args: argparse.Namespace, question: str) -> bool | None:
    """A yes/no from the operator at a terminal; None when nobody can answer."""
    answer = getattr(args, "_iii_answer", None)  # tests
    if answer is not None:
        return bool(answer)
    stream = sys.stdin
    if getattr(args, "output", "human") == "json" or getattr(args, "non_interactive", False) \
            or not bool(getattr(stream, "isatty", lambda: False)()):
        return None
    sys.stderr.write(f"{question} [y/N] ")
    sys.stderr.flush()
    return stream.readline().strip().lower() in ("y", "yes")


def offer_cut(args: argparse.Namespace, flights: Sequence[Flight], findings: list[Finding]) -> bool:
    """``pull --latest`` while the newest flight is open with a takeoff: cut it first (asked, or --cut).

    True when it was cut (the flights must be read again).
    """
    if not getattr(args, "latest", False) or getattr(args, "no_cut", False):
        return False
    open_flights = [f for f in flights if f.open and not f.pseudo]
    if not open_flights or open_flights[-1].takeoffs <= 0:
        return False
    newest = open_flights[-1]
    wanted = True if getattr(args, "cut", False) else _ask(
        args, f"The newest flight {newest.id} ({_plural(newest.takeoffs, 'takeoff')}) is still open. "
              "Cut it now and pull it?")
    if not wanted:
        findings.append(Finding("III_FLIGHT_DATA_OPEN_FLIGHT",
                                f"the newest flight {newest.id} is still open ({_plural(newest.takeoffs, 'takeoff')}): "
                                "it is pulled once it has closed; 'iii flight-data cut' or 'pull --latest --cut' "
                                "closes it now", severity="warning"))
        return False
    try:
        reply = _api(args).flight_data_cut("iii flight-data pull --latest")
    except (RuntimeApiError, OSError, ValueError) as exc:
        reply = {"ok": False, "error": str(exc)}
    if not isinstance(reply, dict) or not reply.get("ok"):
        detail = str((reply or {}).get("error") if isinstance(reply, dict) else reply)
        findings.append(Finding("III_FLIGHT_DATA_CUT_REFUSED", f"the open flight {newest.id} was not cut: {detail}",
                                severity="warning"))
        return False
    return True


def initialize(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="flight_data_action", required=True)

    def mirror(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--dest", default=None, help="the flight data mirror (default: flight-data/ in the workspace)")

    def window(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--since", help="only flights started on or after this UTC date or time (YYYY-MM-DD)")

    status_parser = subparsers.add_parser(
        "status", help="the open flight, recording, PX4 link, PX4 logs (on PX4, downloading, missing) and storage")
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
        "pull", help="download the flights' PX4 logs onto the host, copy closed flights here (default: every flown "
                     "one) and report each flight's rosbag, III logs and PX4 logs")
    pull_parser.set_defaults(func=pull, _iii_mutating=False)
    pull_parser.add_argument("--latest", action="store_true", help="only the newest flown flight")
    pull_parser.add_argument("--name", action="append", help="a flight by id or path (repeatable)")
    pull_parser.add_argument("--all", action="store_true",
                             help="every closed flight, flown or not (the end of the day)")
    window(pull_parser)
    pull_parser.add_argument("--repull", action="store_true", help="copy selected flights again even if here")
    cutting = pull_parser.add_mutually_exclusive_group()
    cutting.add_argument("--cut", action="store_true",
                         help="with --latest: cut the newest flight first when it is still open with a takeoff "
                              "(without asking; for scripts)")
    cutting.add_argument("--no-cut", action="store_true",
                         help="with --latest: never cut the open flight (and do not ask)")
    pull_parser.add_argument("--skip-px4-download", action="store_true",
                             help="copy without downloading PX4 logs still on PX4 first (e.g. while flying)")
    pull_parser.add_argument(
        "--px4-log", action="append", metavar="latest|latest-flown|ID|UTC-TIME",
        help="also pull this PX4 log, also one of no flight (flown while III was not booted) into "
             "flight-data/<profile>/px4-only/<UTC close time>Z.ulg (repeatable): 'latest' (the newest PX4 lists), "
             "'latest-flown' (the newest that holds a flight: walks back, downloading one at a time), a PX4 log id "
             "('iii flight-data px4-logs'), or a UTC time (2026-12-04T14:06:04Z or 2026-12-04_14-06-04Z; the log "
             "closed nearest it, refused when ambiguous). Alone it pulls only the logs named. Needs III booted: "
             "its arming authority has PX4 deny arming while a log downloads")
    pull_parser.add_argument("--px4-log-tolerance", type=float, default=PX4_LOG_TOLERANCE_SECONDS, metavar="SECONDS",
                             help="how far a --px4-log UTC time may be from the log's close time (default: 60)")
    mirror(pull_parser)

    verify_parser = subparsers.add_parser(
        "verify", help="check that flight records here are complete and self-describing: software, parameters, "
                       "PX4 parameters, message definitions, missions, resources, every process's log, rosbag, "
                       "PX4 logs; flights on the host not pulled here are reported (any FAIL fails)")
    verify_parser.set_defaults(func=verify, _iii_mutating=False)
    verify_parser.add_argument("name", nargs="?", default="latest",
                               help="the flight id or path, or 'latest' (default: the newest flown flight)")
    verify_parser.add_argument("--all", action="store_true", help="every flight on the host, flown or not")
    window(verify_parser)
    mirror(verify_parser)

    px4_logs_parser = subparsers.add_parser(
        "px4-logs", help="PX4's logs: id, close time, size, the flight each belongs to (or 'no flight'), whether "
                         "the host and this computer have it; lists only, downloads nothing")
    px4_logs_parser.set_defaults(func=px4_logs, _iii_mutating=False)
    px4_logs_parser.add_argument("--limit", type=int, default=PX4_LOGS_SHOWN,
                                 help=f"the newest this many (default: {PX4_LOGS_SHOWN}; 0: every one)")
    mirror(px4_logs_parser)

    cut_parser = subparsers.add_parser(
        "cut", help="close the open flight cleanly and open the next (before a battery swap or switching the "
                    "aircraft off): bag finalized, PX4 logs listed, events copied; refused while armed")
    cut_parser.set_defaults(func=cut, _iii_mutating=False)
    cut_parser.add_argument("--note", help="why (into the closed flight's timeline)")

    clear_parser = subparsers.add_parser(
        "clear", help="delete closed flights on the host (or a selection), after a confirmation naming any not here")
    clear_parser.set_defaults(func=clear, _iii_mutating=True, _iii_plan_provider=plan_clear)
    window(clear_parser)
    clear_parser.add_argument("--before", help="only flights started before this UTC date or time (YYYY-MM-DD)")
    clear_parser.add_argument("--not-flown", action="store_true", help="only flights that were not flown")
    mirror(clear_parser)
