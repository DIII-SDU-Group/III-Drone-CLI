"""Recognizable live progress for ``iii deploy dev``.

The deployment's commands keep writing their full raw output to the log files
next to the deployment receipt.  This module reads those logs while the
commands run and turns them into what an operator can recognize:

* the ARM64 cross-build's phases (starting the builder, the colcon packages,
  the Micro XRCE-DDS agent, finishing the install tree), packages done/total,
  the packages building right now with their elapsed time and make/CMake
  percentage, an estimate of the remaining time from earlier builds, a line
  per finished package and a clear failure line with the package's log;
* rsync's transfer (``--info=progress2`` and ``--itemize-changes``);
* a generic elapsed-time line for every other stage.

On a terminal one live line is redrawn in place; elsewhere only the event
lines are written.  The parsers are pure (fed text and a clock) so recorded
output can test them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from time import monotonic
from typing import Any, Callable, Iterable, Mapping, TextIO

from .flight_data import _duration

TIMINGS_FILENAME = "cross-build-timings.json"
TIMINGS_SCHEMA = "iii.cross-build-timings/v1"

# Lines that ``scripts/build/cross_compile_arm64.sh`` prints between phases.
AGENT_MARKER = "Building Micro XRCE-DDS Agent"
RELOCATE_MARKER = "Relocating install metadata"
READY_MARKER = "ARM64 install ready"

PREPARING = "starting the builder"
BUILDING = "building packages"
AGENT = "Micro XRCE-DDS agent"
FINISHING = "finishing the install tree"
DONE = "install tree ready"


# ------------------------------------------------------------------ formatting


def short_duration(seconds: float) -> str:
    """Seconds with one decimal below ten, else the CLI's usual duration."""

    if seconds < 10:
        return f"{max(0.0, seconds):.1f} s"
    return _duration(seconds)


def size(value: float) -> str:
    if value >= 1e9:
        return f"{value / 1e9:.2f} GB"
    if value >= 1e6:
        return f"{value / 1e6:.1f} MB"
    if value >= 1e3:
        return f"{value / 1e3:.0f} kB"
    return f"{int(value)} B"


def count(value: int, noun: str) -> str:
    return f"{value:,} {noun}{'' if value == 1 else 's'}"


# ---------------------------------------------------------------- output view


class LiveView:
    """One redrawn line on a terminal plus ordinary lines; quiet elsewhere.

    ``update`` only draws on a terminal.  ``line`` always writes (when there
    is a stream), clearing the live line first.  A failing stream disables the
    view; progress is never a reason for a deployment to fail.
    """

    def __init__(self, stream: TextIO | None, *, live: bool | None = None, width: int | None = None):
        self.stream = stream
        self.enabled = stream is not None
        if live is None:
            try:
                live = bool(stream is not None and stream.isatty())
            except (AttributeError, OSError, ValueError):
                live = False
        self.live = bool(live and self.enabled)
        self._width = width
        self._shown = 0

    def _columns(self) -> int:
        if self._width is not None:
            return self._width
        try:
            return os.get_terminal_size(self.stream.fileno()).columns
        except (AttributeError, OSError, ValueError):
            return shutil.get_terminal_size((100, 24)).columns

    def _write(self, text: str) -> None:
        if not self.enabled:
            return
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError):
            self.enabled = False

    def update(self, text: str) -> None:
        if not (self.enabled and self.live):
            return
        limit = max(20, self._columns() - 1)
        if len(text) > limit:
            text = text[: limit - 1] + "…"
        self._write("\r" + text.ljust(self._shown))
        self._shown = len(text)

    def clear(self) -> None:
        if self._shown and self.enabled:
            self._write("\r" + " " * self._shown + "\r")
        self._shown = 0

    def line(self, text: str) -> None:
        self.clear()
        self._write(text + "\n")


# ------------------------------------------------------------------ log input


class LogFollower:
    """Read a growing log from an offset, returning complete lines.

    With ``carriage_returns`` a ``\\r`` also ends a segment (rsync redraws its
    progress with it).
    """

    def __init__(self, path: Path | str, start_offset: int = 0, *, carriage_returns: bool = False):
        self.path = Path(path)
        self.offset = start_offset
        self.carriage_returns = carriage_returns
        self._partial = ""

    def read(self, *, final: bool = False) -> list[str]:
        try:
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                data = stream.read()
        except OSError:
            data = b""
        self.offset += len(data)
        text = self._partial + data.decode("utf-8", errors="replace")
        pattern = r"\r\n|\r|\n" if self.carriage_returns else r"\n"
        pieces = re.split(pattern, text)
        self._partial = pieces.pop()
        if final and self._partial:
            pieces.append(self._partial)
            self._partial = ""
        return pieces


def file_size(path: Path | str) -> int:
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


# -------------------------------------------------------------- colcon parsing


_STARTING = re.compile(r"^Starting >>> (\S+)")
_FINISHED = re.compile(r"^Finished <<< (\S+) \[([^\]]+)\]")
_FAILED = re.compile(r"^(Failed|Aborted)\s+<<< (\S+) \[([^\]]*)\]")
_STDERR_HEADER = re.compile(r"^--- stderr: (\S+)")
_SUMMARY = re.compile(r"^Summary: (.*)$")
_COLCON_DURATION = re.compile(r"^(?:(\d+)h\s*)?(?:(\d+)min\s*)?(?:([\d.]+)s)?$")
_EVENT = re.compile(r"^\[([\d.]+)\] \(([^)]*)\) (\w+): (.*)$")
_EVENT_LINE = re.compile(r"""^\{'line': b(['"])(.*)$""")
_DEPENDENCIES = re.compile(r"'dependencies': OrderedDict\(\{?(.*?)\}?\)\}$")
_DEPENDENCY_NAME = re.compile(r"'([^']+)': '|\('([^']+)', '")
_JOB_ENDED_RC = re.compile(r"'rc': (-?\d+)")
_MAKE_PERCENT = re.compile(r"^\[\s*(\d{1,3})%\]")
# Output that means a package did real work rather than finding itself up to date.
_COMPILE_WORK = re.compile(
    r"^\[\s*\d{1,3}%\] (?:Building|Linking|Generating)\b|^copying \S+ -> |^byte-compiling "
)
_ERROR = re.compile(r"(?i)(?<![-\w])error\b|\*\*\*|undefined reference")


def colcon_duration(text: str) -> float | None:
    """``1min 26s`` / ``0.47s`` / ``12.3s, exited with code 2`` -> seconds."""

    head = text.split(",", 1)[0].strip()
    match = _COLCON_DURATION.match(head)
    if match is None or not any(match.groups()):
        return None
    hours, minutes, seconds = match.groups()
    return int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0)


def make_percentage(line: str) -> int | None:
    """``[ 45%] Building CXX object ...`` -> 45."""

    match = _MAKE_PERCENT.match(line)
    if match is None:
        return None
    value = int(match[1])
    return value if 0 <= value <= 100 else None


def is_compile_work(line: str) -> bool:
    return bool(_COMPILE_WORK.search(line))


def error_lines(lines: Iterable[str], limit: int = 5) -> list[str]:
    found = []
    for line in lines:
        text = line.strip()
        if text and _ERROR.search(text) and not text.startswith(("--", "CMake Warning", "CMake Deprecation")):
            found.append(text[:240])
            if len(found) >= limit:
                break
    return found


@dataclass(frozen=True)
class ColconEvent:
    """One parsed line of colcon's ``events.log``."""

    time: float
    package: str
    kind: str
    dependencies: tuple[str, ...] = ()
    line: str | None = None
    returncode: int | None = None


def parse_colcon_event(text: str) -> ColconEvent | None:
    match = _EVENT.match(text)
    if match is None:
        return None
    stamp, package, kind, body = match.groups()
    event = ColconEvent(time=float(stamp), package=package, kind=kind)
    if kind == "JobQueued":
        deps = _DEPENDENCIES.search(body)
        names = tuple(a or b for a, b in _DEPENDENCY_NAME.findall(deps[1])) if deps else ()
        return ColconEvent(event.time, package, kind, dependencies=names)
    if kind in {"StdoutLine", "StderrLine"}:
        line = _EVENT_LINE.match(body)
        # The bytes literal's start is plain text; percentages and work markers
        # live there, so it is not unescaped.
        return ColconEvent(event.time, package, kind, line=line[2] if line else None)
    if kind == "JobEnded":
        rc = _JOB_ENDED_RC.search(body)
        return ColconEvent(event.time, package, kind, returncode=int(rc[1]) if rc else None)
    return event


def timings_from_colcon_events(lines: Iterable[str]) -> dict[str, tuple[float, bool]]:
    """Per-package (seconds, rebuilt) of one finished colcon build's events.log."""

    started: dict[str, float] = {}
    worked: set[str] = set()
    result: dict[str, tuple[float, bool]] = {}
    for text in lines:
        event = parse_colcon_event(text)
        if event is None:
            continue
        if event.kind == "JobStarted":
            started[event.package] = event.time
        elif event.kind == "StdoutLine" and event.line and is_compile_work(event.line):
            worked.add(event.package)
        elif event.kind == "JobEnded" and event.package in started and event.returncode == 0:
            result[event.package] = (event.time - started[event.package], event.package in worked)
    return result


# ------------------------------------------------------------ timing records


def load_timings(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": TIMINGS_SCHEMA, "packages": {}}
    if not isinstance(data, dict) or not isinstance(data.get("packages"), dict):
        return {"schema": TIMINGS_SCHEMA, "packages": {}}
    return data


def save_timings(path: Path, data: Mapping[str, Any]) -> None:
    """Atomically replace the timing record; a failure only loses estimates."""

    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(dict(data), indent=2, sort_keys=True) + "\n")
        os.replace(temporary, path)
    except OSError:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def seed_timings(colcon_log_root: Path, *, newest: int = 3) -> dict[str, Any]:
    """Estimates from the cross-builder's own earlier colcon logs, when no record exists."""

    packages: dict[str, dict[str, float]] = {}
    try:
        builds = sorted(
            (path for path in colcon_log_root.glob("build_*") if (path / "events.log").is_file()),
            key=lambda path: path.name,
            reverse=True,
        )[:newest]
    except OSError:
        builds = []
    for build in builds:
        try:
            with (build / "events.log").open(encoding="utf-8", errors="replace") as stream:
                timings = timings_from_colcon_events(stream)
        except OSError:
            continue
        for name, (seconds, rebuilt) in timings.items():
            key = "rebuilt_seconds" if rebuilt else "up_to_date_seconds"
            packages.setdefault(name, {}).setdefault(key, round(seconds, 2))
    return {"schema": TIMINGS_SCHEMA, "packages": packages}


# ------------------------------------------------------- cross-build tracking


@dataclass
class _Package:
    started: float
    percent: int | None = None
    worked: bool = False


@dataclass
class CrossBuildState:
    """Fed the cross-build's console log and colcon's events.log, line by line."""

    started: float
    timings: Mapping[str, Any] = field(default_factory=dict)
    log_dir: Path | None = None
    colcon_log_root: Path | None = None

    def __post_init__(self) -> None:
        self.phase = PREPARING
        self.phase_since = self.started
        self.phase_seconds: dict[str, float] = {}
        self.queued: dict[str, tuple[str, ...]] = {}
        self.running: dict[str, _Package] = {}
        self.worked: set[str] = set()
        self.percent: dict[str, int] = {}
        self.finished: dict[str, tuple[float, bool | None]] = {}
        self.failed: dict[str, str] = {}
        self.aborted: set[str] = set()
        self.stderr: dict[str, list[str]] = {}
        self._stderr_package: str | None = None
        self.colcon_summary: str | None = None
        self.agent_percent: int | None = None
        self.agent_worked = False
        self.other_errors: list[str] = []
        self.recent: list[str] = []
        self.events_seen = False
        self.output: list[str] = []

    # ---------------------------------------------------------------- feeding

    def _enter(self, phase: str, now: float) -> None:
        if phase == self.phase:
            return
        seconds = now - self.phase_since
        self.phase_seconds[self.phase] = seconds
        if self.phase == PREPARING:
            self.output.append(f"  builder started ({short_duration(seconds)})")
        elif self.phase == BUILDING:
            self.output.append(f"  packages: {self._package_tally()} ({short_duration(seconds)})")
        elif self.phase == AGENT:
            state = "rebuilt" if self.agent_worked else "up to date"
            self.output.append(f"  Micro XRCE-DDS agent: {state} ({short_duration(seconds)})")
        elif self.phase == FINISHING:
            self.output.append(f"  install tree relocated for the Pi ({short_duration(seconds)})")
        self.phase = phase
        self.phase_since = now

    def console_line(self, raw: str, now: float) -> None:
        text = raw.rstrip("\r\n")
        header = _STDERR_HEADER.match(text)
        if header:
            self._stderr_package = header[1]
            return
        if self._stderr_package is not None:
            if text == "---":
                self._stderr_package = None
                return
            if not (_STARTING.match(text) or _FINISHED.match(text) or _FAILED.match(text) or _SUMMARY.match(text)):
                block = self.stderr.setdefault(self._stderr_package, [])
                if len(block) < 400:
                    block.append(text)
                return
            self._stderr_package = None

        starting = _STARTING.match(text)
        if starting:
            self._enter(BUILDING, now)
            self.running[starting[1]] = _Package(started=now)
            return
        finished = _FINISHED.match(text)
        if finished:
            self._finish_package(finished[1], finished[2], now)
            return
        failed = _FAILED.match(text)
        if failed:
            self._fail_package(failed[2], failed[1], failed[3], now)
            return
        summary = _SUMMARY.match(text)
        if summary:
            self.colcon_summary = summary[1]
            self._enter(AGENT, now)
            return
        if text.strip() == AGENT_MARKER:
            self._enter(AGENT, now)
            return
        if text.strip() == RELOCATE_MARKER:
            self._enter(FINISHING, now)
            return
        if text.strip().startswith(READY_MARKER):
            self._enter(DONE, now)
            return
        if self.phase == AGENT:
            percent = make_percentage(text)
            if percent is not None:
                self.agent_percent = percent
            if is_compile_work(text):
                self.agent_worked = True
        if self.phase != BUILDING:
            if len(self.other_errors) < 5:
                self.other_errors.extend(error_lines([text]))
            if text.strip():
                self.recent = [*self.recent[-2:], text.strip()[:240]]

    def event_line(self, raw: str, now: float) -> None:
        event = parse_colcon_event(raw.rstrip("\r\n"))
        if event is None:
            return
        self.events_seen = True
        if event.kind == "JobQueued":
            self.queued[event.package] = event.dependencies
        elif event.kind == "StdoutLine" and event.line:
            percent = make_percentage(event.line)
            if percent is not None:
                self.percent[event.package] = percent
            if is_compile_work(event.line):
                self.worked.add(event.package)

    def _finish_package(self, name: str, reported: str, now: float) -> None:
        package = self.running.pop(name, None)
        seconds = colcon_duration(reported)
        if seconds is None:
            seconds = now - package.started if package else 0.0
        rebuilt: bool | None = name in self.worked if self.events_seen else None
        self.finished[name] = (seconds, rebuilt)
        state = "finished" if rebuilt is None else ("rebuilt" if rebuilt else "up to date")
        self.output.append(f"  [{self._done_count():>{len(self._total_text())}}/{self._total_text()}] "
                           f"{name} {state} ({short_duration(seconds)})")

    def _fail_package(self, name: str, kind: str, reported: str, now: float) -> None:
        package = self.running.pop(name, None)
        seconds = colcon_duration(reported)
        if seconds is None:
            seconds = now - package.started if package else 0.0
        if kind == "Aborted":
            self.aborted.add(name)
            self.output.append(f"  [aborted] {name} after {short_duration(seconds)}")
            return
        reason = reported.split(",", 1)[1].strip() if "," in reported else "failed"
        self.failed[name] = reason
        log = self.package_log(name)
        self.output.append(f"  [FAILED] {name} after {short_duration(seconds)} ({reason})")
        self.output.append(f"      log: {log}")
        for line in self.first_errors(name):
            self.output.append(f"      {line}")

    def package_log(self, name: str) -> Path:
        if self.log_dir is not None:
            return self.log_dir / name / "stdout_stderr.log"
        root = self.colcon_log_root or Path("log")
        return root / "latest_build" / name / "stdout_stderr.log"

    def first_errors(self, name: str) -> list[str]:
        block = self.stderr.get(name, [])
        found = error_lines(block)
        if not found:
            try:
                path = self.package_log(name).with_name("stderr.log")
                found = error_lines(path.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                found = []
        if not found:
            found = [line.strip()[:240] for line in block if line.strip()][-3:]
        return found

    def finish(self, returncode: int | None, now: float) -> None:
        if returncode == 0:
            self._enter(DONE, now)
            return
        if returncode in {None, 130}:
            return
        if self.failed:
            return
        self.output.append(f"  [FAILED] cross-build while {self.phase} (exit {returncode})")
        for line in self.other_errors[:5] or self.recent:
            self.output.append(f"      {line}")

    def drain(self) -> list[str]:
        lines, self.output = self.output, []
        return lines

    # ------------------------------------------------------------- reporting

    def _done_count(self) -> int:
        return len(self.finished) + len(self.failed) + len(self.aborted)

    def _total_text(self) -> str:
        return str(len(self.queued)) if self.queued else "?"

    def _package_tally(self) -> str:
        if self.failed:
            return f"{count(len(self.failed), 'package')} failed: {', '.join(sorted(self.failed))}"
        rebuilt = self.rebuilt_packages()
        if self.events_seen:
            return (f"{len(rebuilt)} of {len(self.finished)} rebuilt, "
                    f"{len(self.finished) - len(rebuilt)} up to date")
        return f"{count(len(self.finished), 'package')} finished"

    def rebuilt_packages(self) -> list[str]:
        return sorted(name for name, (_seconds, rebuilt) in self.finished.items() if rebuilt)

    def _history(self, name: str) -> Mapping[str, Any]:
        value = (self.timings.get("packages") or {}).get(name)
        return value if isinstance(value, Mapping) else {}

    def _will_rebuild(self, name: str, predicted: Mapping[str, bool]) -> bool:
        return any(
            dep in self.worked or predicted.get(dep, False)
            for dep in self.queued.get(name, ())
        )

    def remaining_seconds(self, now: float) -> float | None:
        """Critical path through the unfinished packages from earlier durations."""

        if not self.queued or self.phase not in {BUILDING, PREPARING}:
            return None
        done = set(self.finished)
        finish: dict[str, float] = {}
        predicted: dict[str, bool] = {}
        pending = [name for name in self.queued if name not in done]
        # Dependencies first: repeat until every pending package is placed.
        for _ in range(len(pending) + 1):
            progressed = False
            for name in pending:
                if name in finish:
                    continue
                deps = [dep for dep in self.queued.get(name, ()) if dep in self.queued and dep not in done]
                if any(dep not in finish for dep in deps):
                    continue
                history = self._history(name)
                rebuilt_s = history.get("rebuilt_seconds")
                quick_s = history.get("up_to_date_seconds")
                if name in self.running:
                    elapsed = now - self.running[name].started
                    working = name in self.worked or (
                        quick_s is not None and elapsed > 3 * float(quick_s) + 5
                    )
                    base = rebuilt_s if working or quick_s is None else quick_s
                    if base is None:
                        return None
                    left = float(base) - elapsed
                    percent = self.percent.get(name)
                    if left <= 0 and percent and percent >= 5:
                        left = elapsed * (100 - percent) / percent
                    finish[name] = max(left, 1.0)
                    predicted[name] = working
                else:
                    rebuild = self._will_rebuild(name, predicted)
                    base = rebuilt_s if rebuild else quick_s
                    if base is None:
                        base = quick_s if rebuild else rebuilt_s
                    if base is None:
                        return None
                    start = max((finish[dep] for dep in deps), default=0.0)
                    finish[name] = start + float(base)
                    predicted[name] = rebuild
                progressed = True
            if not progressed:
                break
        if len(finish) != len(pending):
            return None
        agent = self.timings.get("agent") if isinstance(self.timings.get("agent"), Mapping) else {}
        tail = float(agent.get("up_to_date_seconds") or 0.0) + float(self.timings.get("finishing_seconds") or 0.0)
        return max(finish.values(), default=0.0) + tail

    def live_text(self, now: float) -> str:
        in_all = _duration(now - self.started)
        phase_elapsed = short_duration(now - self.phase_since)
        if self.phase == BUILDING:
            parts = [f"  building {self._done_count()}/{self._total_text()}"]
            running = sorted(self.running.items(), key=lambda item: item[1].started)[:3]
            for name, package in running:
                percent = self.percent.get(name)
                parts.append(f"{name} {_duration(now - package.started)}"
                             + (f" {percent}%" if percent is not None else ""))
            if len(self.running) > 3:
                parts.append(f"+{len(self.running) - 3} more")
            remaining = self.remaining_seconds(now)
            if remaining is not None:
                parts.append(f"about {_duration(remaining)} left")
            parts.append(f"{in_all} in all")
            return " · ".join(parts)
        if self.phase == AGENT:
            percent = f" {self.agent_percent}%" if self.agent_percent is not None else ""
            return f"  {AGENT}{percent} ({phase_elapsed}; {in_all} in all)"
        return f"  {self.phase} ({phase_elapsed}; {in_all} in all)"

    def summary(self) -> dict[str, Any]:
        rebuilt = self.rebuilt_packages()
        return {
            "packages_total": len(self.queued) or None,
            "packages_finished": len(self.finished),
            "packages_rebuilt": rebuilt if self.events_seen else None,
            "packages_up_to_date": (
                sorted(name for name, (_s, flag) in self.finished.items() if flag is False)
                if self.events_seen else None
            ),
            "packages_failed": sorted(self.failed),
            "package_seconds": {name: round(seconds, 2) for name, (seconds, _r) in self.finished.items()},
            "agent_rebuilt": self.agent_worked if AGENT in self.phase_seconds else None,
            "phase_seconds": {name: round(seconds, 2) for name, seconds in self.phase_seconds.items()},
            "colcon_summary": self.colcon_summary,
            "log_dir": str(self.log_dir) if self.log_dir else None,
        }

    def done_detail(self) -> str | None:
        if not self.finished and not self.failed:
            return None
        if self.events_seen and not self.failed:
            return f"{len(self.rebuilt_packages())} of {len(self.finished)} packages rebuilt"
        return self._package_tally()

    def updated_timings(self) -> dict[str, Any]:
        """The timing record after this successful build."""

        packages = {
            name: dict(value)
            for name, value in (self.timings.get("packages") or {}).items()
            if isinstance(value, Mapping)
        }
        if self.events_seen:
            for name, (seconds, rebuilt) in self.finished.items():
                key = "rebuilt_seconds" if rebuilt else "up_to_date_seconds"
                packages.setdefault(name, {})[key] = round(seconds, 2)
        agent = dict(self.timings.get("agent") or {}) if isinstance(self.timings.get("agent"), Mapping) else {}
        if AGENT in self.phase_seconds:
            agent["rebuilt_seconds" if self.agent_worked else "up_to_date_seconds"] = round(
                self.phase_seconds[AGENT], 2
            )
        record: dict[str, Any] = {
            "schema": TIMINGS_SCHEMA,
            "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "packages": packages,
            "agent": agent,
        }
        if FINISHING in self.phase_seconds:
            record["finishing_seconds"] = round(self.phase_seconds[FINISHING], 2)
        return record


# ------------------------------------------------------------- rsync tracking


_RSYNC_PROGRESS = re.compile(
    r"^\s*([\d,]+)\s+(\d{1,3})%\s+(\S+/s)\s+(\d+:\d{2}:\d{2})"
    r"(?:\s+\(xfr#(\d+),\s*(ir|to)-chk=(\d+)/(\d+)\))?"
)
_ITEMIZED_FILE = re.compile(r"^[<>ch][f]\S{9}\s")
_ITEMIZED_DELETE = re.compile(r"^\*deleting\s")


@dataclass(frozen=True)
class RsyncProgress:
    transferred: int
    percent: int
    rate: str
    files: int | None
    scan_complete: bool
    remaining: int | None
    total: int | None


def parse_rsync_progress(segment: str) -> RsyncProgress | None:
    match = _RSYNC_PROGRESS.match(segment)
    if match is None:
        return None
    transferred, percent, rate, _time, xfr, kind, remaining, total = match.groups()
    return RsyncProgress(
        transferred=int(transferred.replace(",", "")),
        percent=int(percent),
        rate=rate,
        files=int(xfr) if xfr else None,
        scan_complete=kind == "to",
        remaining=int(remaining) if remaining else None,
        total=int(total) if total else None,
    )


@dataclass
class RsyncState:
    """One rsync run: bytes and files from progress2 and the itemized changes."""

    transferred: int = 0
    files: int = 0
    deleted: int = 0
    percent: int | None = None
    rate: str | None = None
    progress_files: int = 0

    def feed(self, segment: str) -> None:
        progress = parse_rsync_progress(segment)
        if progress is not None:
            self.transferred = max(self.transferred, progress.transferred)
            self.rate = progress.rate
            if progress.files is not None:
                self.progress_files = max(self.progress_files, progress.files)
            self.percent = progress.percent if progress.scan_complete else None
            return
        if _ITEMIZED_FILE.match(segment):
            self.files += 1
        elif _ITEMIZED_DELETE.match(segment):
            self.deleted += 1

    @property
    def changed_files(self) -> int:
        return max(self.files, self.progress_files)


@dataclass
class SyncTotals:
    """Several rsync runs (the per-path source sync) added up."""

    transferred: int = 0
    files: int = 0
    deleted: int = 0

    def add(self, state: RsyncState) -> None:
        self.transferred += state.transferred
        self.files += state.changed_files
        self.deleted += state.deleted

    def describe(self, current: RsyncState | None = None) -> str:
        transferred = self.transferred + (current.transferred if current else 0)
        files = self.files + (current.changed_files if current else 0)
        deleted = self.deleted + (current.deleted if current else 0)
        text = f"{count(files, 'file')} changed, {size(transferred)}"
        if deleted:
            text += f", {deleted:,} deleted"
        return text

    def as_dict(self) -> dict[str, int]:
        return {"bytes": self.transferred, "files": self.files, "deleted": self.deleted}


# --------------------------------------------------------------- stage monitors


class StageMonitor:
    """A stage's live line: its name and elapsed time.

    ``_run`` calls ``poll`` while the command runs and ``close`` once after it
    ended.  Subclasses read the command's log for more.
    """

    def __init__(self, view: LiveView, stage: str, *, clock: Callable[[], float] = monotonic):
        self.view = view
        self.stage = stage
        self.clock = clock
        self.started = clock()

    def poll(self) -> None:
        self.view.update(self.live_text(self.clock()))

    def live_text(self, now: float) -> str:
        return f"  {self.stage} ({_duration(now - self.started)})"

    def close(self, returncode: int | None) -> None:
        self.view.clear()

    def summary(self) -> dict[str, Any] | None:
        return None

    def done_detail(self) -> str | None:
        return None


class RsyncMonitor(StageMonitor):
    """rsync's transferred files and bytes as a live line."""

    def __init__(
        self,
        view: LiveView,
        stage: str,
        log_path: Path,
        start_offset: int,
        *,
        label: str | None = None,
        totals: SyncTotals | None = None,
        clock: Callable[[], float] = monotonic,
        stage_started: float | None = None,
    ):
        super().__init__(view, stage, clock=clock)
        if stage_started is not None:
            self.started = stage_started
        self.follower = LogFollower(log_path, start_offset, carriage_returns=True)
        self.state = RsyncState()
        self.label = label
        self.totals = totals

    def _read(self, *, final: bool = False) -> None:
        for segment in self.follower.read(final=final):
            self.state.feed(segment)

    def poll(self) -> None:
        self._read()
        super().poll()

    def live_text(self, now: float) -> str:
        parts = [f"  {self.stage}"]
        if self.label:
            parts.append(self.label)
        if self.totals is None and self.state.percent is not None:
            parts.append(f"{self.state.percent}%")
        totals = self.totals or SyncTotals()
        parts.append(totals.describe(self.state))
        if self.state.rate:
            parts.append(self.state.rate)
        parts.append(_duration(now - self.started))
        return " · ".join(parts)

    def close(self, returncode: int | None) -> None:
        self._read(final=True)
        if self.totals is not None:
            self.totals.add(self.state)
        super().close(returncode)

    def summary(self) -> dict[str, Any]:
        return {"bytes": self.state.transferred, "files": self.state.changed_files, "deleted": self.state.deleted}

    def done_detail(self) -> str | None:
        totals = SyncTotals()
        totals.add(self.state)
        return totals.describe()


class CrossBuildMonitor(StageMonitor):
    """The cross-build's phases and packages, from its console log and colcon's events.log."""

    def __init__(
        self,
        view: LiveView,
        stage: str,
        log_path: Path,
        start_offset: int,
        *,
        colcon_log_root: Path,
        timings_path: Path | None,
        clock: Callable[[], float] = monotonic,
    ):
        super().__init__(view, stage, clock=clock)
        self.console = LogFollower(log_path, start_offset)
        self.colcon_log_root = colcon_log_root
        self.timings_path = timings_path
        timings = load_timings(timings_path) if timings_path is not None else {"packages": {}}
        if not timings.get("packages"):
            seeded = seed_timings(colcon_log_root)
            timings = {**timings, "packages": seeded["packages"]}
        self.state = CrossBuildState(started=self.started, timings=timings, colcon_log_root=colcon_log_root)
        try:
            self._existing = {path.name for path in colcon_log_root.glob("build_*")}
        except OSError:
            self._existing = set()
        self.events: LogFollower | None = None

    def _find_log_dir(self) -> None:
        if self.events is not None:
            return
        try:
            fresh = sorted(
                path for path in self.colcon_log_root.glob("build_*") if path.name not in self._existing
            )
        except OSError:
            return
        if fresh:
            self.state.log_dir = fresh[-1]
            self.events = LogFollower(fresh[-1] / "events.log")

    def _read(self, *, final: bool = False) -> None:
        now = self.clock()
        self._find_log_dir()
        # Events first: a package's work lines arrive before colcon reports it finished.
        if self.events is not None:
            for line in self.events.read(final=final):
                self.state.event_line(line, now)
        for line in self.console.read(final=final):
            self.state.console_line(line, now)
        for line in self.state.drain():
            self.view.line(line)

    def poll(self) -> None:
        self._read()
        self.view.update(self.state.live_text(self.clock()))

    def close(self, returncode: int | None) -> None:
        self._read(final=True)
        self.state.finish(returncode, self.clock())
        for line in self.state.drain():
            self.view.line(line)
        self.view.clear()
        if returncode == 0 and self.timings_path is not None:
            save_timings(self.timings_path, self.state.updated_timings())

    def summary(self) -> dict[str, Any]:
        return self.state.summary()

    def done_detail(self) -> str | None:
        return self.state.done_detail()
