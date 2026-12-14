"""``iii viz play``: the replay session in the devcontainer and its terminal control.

The CLI starts ``iii_drone_supervision/visualization/replay_session.py`` (from
the checkout) in the devcontainer with ``docker exec -i``: it plays one bag
folder on its own clock, with the ground layers (true structure, stored
overviews) and RViz. The session reads one
command per line on stdin and prints ``STATUS {json}`` lines. On a terminal,
``PlaybackTui`` turns keys into those commands and draws a status line;
docs/live-visualization.md, "Replaying a pulled flight".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import select
import shlex
import sys
import threading
from typing import Any, Callable, Mapping, Sequence

import yaml

SESSION_RELATIVE = Path("src/III-Drone-Supervision/iii_drone_supervision/visualization/replay_session.py")
SITE_RELATIVE = Path("deployment/sites/hca/powerline_truth.yaml")
RUN_DIR = "/tmp/iii-viz/replay"
PID_FILE = f"{RUN_DIR}.pid"
SESSION_MARKER = "III_VIZ_REPLAY_SESSION=1"
# Timeline events worth jumping to (flight_data recorder, timeline.jsonl).
EVENTS = ("armed", "takeoff", "mission_started", "mission_ended", "custom_operation_started",
          "custom_operation_ended", "gripper_closed", "gripper_opened", "landed", "disarmed", "error")
# What the ground layers need besides the profiles' topics.
GROUND_LAYER_TOPICS = ("/fmu/out/vehicle_local_position", "/fmu/out/vehicle_land_detected")
RATE_STEPS = (0.125, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0)
SEEK_STEP_S = 10.0


# ------------------------------------------------------------------ events


@dataclass(frozen=True)
class Event:
    name: str
    t: float          # seconds into the bag
    detail: str = ""

    @property
    def label(self) -> str:
        return f"{self.name}{' ' + self.detail if self.detail else ''} @ {self.t:.1f} s"


def _iso_seconds(text: str) -> float | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def bag_window(folder: Path) -> tuple[float, float]:
    """(start UNIX seconds, duration seconds) of a bag folder."""
    info = (yaml.safe_load((folder / "metadata.yaml").read_text(encoding="utf-8")) or {}).get(
        "rosbag2_bagfile_information") or {}
    start = ((info.get("starting_time") or {}).get("nanoseconds_since_epoch") or 0) * 1e-9
    duration = ((info.get("duration") or {}).get("nanoseconds") or 0) * 1e-9
    return start, duration


def timeline_events(flight: Path, bag_start: float, duration: float) -> list[Event]:
    """The flight's timeline events that fall inside the bag, in order."""
    path = flight / "timeline.jsonl"
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("event") not in EVENTS:
            continue
        stamp = _iso_seconds(entry.get("t", ""))
        if stamp is None or not 0.0 <= stamp - bag_start <= duration:
            continue
        detail = str(entry.get("mission_id") or entry.get("operation") or entry.get("message") or "")[:40]
        events.append(Event(entry["event"], round(stamp - bag_start, 1), detail))
    return events


# --------------------------------------------------------------------- TUI


KEY_HELP = ("space play/pause  r restart  ←/→ or h/l seek ±10 s  +/- rate  = rate 1  "
            "o loop  n/p next/previous event  1-9 event  q quit")


class PlaybackTui:
    """Keys -> session commands, and the status line. Terminal-free, so it can be tested."""

    def __init__(self, events: Sequence[Event]) -> None:
        self.events = list(events)
        self.status: dict[str, Any] = {"t": 0.0, "duration": 0.0, "rate": 1.0, "state": "starting", "loop": False}
        self.message = ""

    def update(self, status: Mapping[str, Any]) -> None:
        self.status.update(status)

    def _rate(self, direction: int) -> str:
        rate = float(self.status.get("rate", 1.0))
        if direction == 0:
            return "rate 1"
        steps = [r for r in RATE_STEPS if (r > rate + 1e-9 if direction > 0 else r < rate - 1e-9)]
        if not steps:
            return f"rate {rate:g}"
        return f"rate {min(steps) if direction > 0 else max(steps):g}"

    def _event(self, direction: int) -> str | None:
        t = float(self.status.get("t", 0.0))
        if direction > 0:
            later = [e for e in self.events if e.t > t + 0.5]
            target = later[0] if later else None
        else:
            earlier = [e for e in self.events if e.t < t - 1.5]
            target = earlier[-1] if earlier else None
        if target is None:
            self.message = "no further event"
            return None
        self.message = f"-> {target.label}"
        return f"seek {target.t:g}"

    def handle_key(self, key: str) -> str | None:
        """The session command for a key, ``quit``, or None."""
        if key in ("q", "Q", "\x03"):
            return "quit"
        if key == " ":
            return "toggle"
        if key in ("r", "R"):
            return "restart"
        if key in ("h", "LEFT"):
            return f"step {-SEEK_STEP_S:g}"
        if key in ("l", "RIGHT"):
            return f"step {SEEK_STEP_S:g}"
        if key in ("+", "UP"):
            return self._rate(+1)
        if key in ("-", "DOWN"):
            return self._rate(-1)
        if key == "=":
            return self._rate(0)
        if key in ("o", "O"):
            return f"loop {'off' if self.status.get('loop') else 'on'}"
        if key == "n":
            return self._event(+1)
        if key == "p":
            return self._event(-1)
        if key.isdigit() and key != "0":
            index = int(key) - 1
            if index < len(self.events):
                self.message = f"-> {self.events[index].label}"
                return f"seek {self.events[index].t:g}"
            self.message = f"no event {key}"
        return None

    def render(self) -> str:
        s = self.status
        t = float(s.get("t", 0.0))
        upcoming = [e for e in self.events if e.t > t + 0.5]
        nxt = f"  next: {upcoming[0].label}" if upcoming else ""
        line = (f"[{s.get('state', '?'):>8}] {t:7.1f} / {float(s.get('duration', 0.0)):.1f} s  "
                f"rate {float(s.get('rate', 1.0)):g}x  loop {'on' if s.get('loop') else 'off'}{nxt}")
        return line + (f"  | {self.message}" if self.message else "")


def parse_key(data: str) -> list[str]:
    """Raw terminal input -> keys (arrow escape sequences named)."""
    arrows = {"\x1b[A": "UP", "\x1b[B": "DOWN", "\x1b[C": "RIGHT", "\x1b[D": "LEFT"}
    keys, i = [], 0
    while i < len(data):
        if data.startswith("\x1b[", i) and i + 2 < len(data):
            keys.append(arrows.get(data[i:i + 3], ""))
            i += 3
        else:
            keys.append(data[i])
            i += 1
    return [k for k in keys if k]


def _columns(stream) -> int:
    try:
        columns = os.get_terminal_size(stream.fileno()).columns
        return columns if columns >= 40 else 160
    except (OSError, ValueError, AttributeError):
        return 120


def run_tui(process, tui: PlaybackTui, *, out=sys.stdout, stdin=sys.stdin) -> int:  # pragma: no cover - terminal
    """Drive the session from the keyboard until quit or the session ends."""
    import termios
    import tty

    lines: list[str] = []
    done = threading.Event()

    def reader() -> None:
        for raw in process.stdout:
            line = raw.rstrip("\n")
            if line.startswith("STATUS "):
                try:
                    tui.update(json.loads(line[7:]))
                except ValueError:
                    pass
            else:
                lines.append(line)
        done.set()

    threading.Thread(target=reader, daemon=True).start()
    fd = stdin.fileno()
    saved = termios.tcgetattr(fd)
    shown = 0
    try:
        tty.setcbreak(fd)
        while not done.is_set():
            while shown < len(lines):
                out.write("\r\x1b[K" + lines[shown] + "\n")
                shown += 1
            out.write("\r\x1b[K" + tui.render()[: max(20, _columns(out) - 1)])
            out.flush()
            ready, _, _ = select.select([fd], [], [], 0.2)
            if not ready:
                continue
            for key in parse_key(os.read(fd, 32).decode(errors="ignore")):
                command = tui.handle_key(key)
                if command is None:
                    continue
                try:
                    process.stdin.write(command + "\n")
                    process.stdin.flush()
                except (BrokenPipeError, ValueError):
                    pass
                if command == "quit":
                    out.write("\r\x1b[KStopping...\n")
                    out.flush()
                    process.stdin.close()
                    return process.wait()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        out.write("\n")
    return process.wait()


# --------------------------------------------------------- session command


def session_command(
    *,
    container: str,
    workspace_in_container: str,
    session_script: str,
    domain: int,
    bag: str,
    topics: Sequence[str],
    start: float,
    end: float | None,
    rate: float,
    loop: bool,
    delay: float = 3.0,
    interactive: bool,
    rviz: str,
    site: str,
    profile: str,
    overview_dir: str,
    datum: str,
    x_env: Mapping[str, str],
) -> list[str]:
    """``docker exec -i`` of the session; a previous session in the container is stopped first."""
    arguments = ["--bag", bag, "--start", f"{start:g}", "--rate", f"{rate:g}", "--delay", f"{delay:g}",
                 "--run-dir", RUN_DIR,
                 "--datum", datum, "--profile", profile]
    if end is not None:
        arguments += ["--end", f"{end:g}"]
    if loop:
        arguments.append("--loop")
    if interactive:
        arguments.append("--interactive")
    if rviz:
        arguments += ["--rviz", rviz]
    if site:
        arguments += ["--site", site]
    if overview_dir:
        arguments += ["--overview-dir", overview_dir]
    arguments += ["--topics", *topics]
    exports = {"ROS_DOMAIN_ID": str(domain), "ROS_AUTOMATIC_DISCOVERY_RANGE": "LOCALHOST",
               "ROS_STATIC_PEERS": "", "RMW_IMPLEMENTATION": "rmw_fastrtps_cpp"}
    # Restart: the previous session stops its children on SIGINT; whatever is
    # left (an abrupt end) carries the session's marker in its environment.
    stop_previous = (
        f"if [ -r {PID_FILE} ]; then pg=$(cat {PID_FILE}); kill -INT $pg 2>/dev/null; "
        f"for i in $(seq 50); do kill -0 $pg 2>/dev/null || break; sleep 0.2; done; rm -f {PID_FILE}; fi; "
        f"for p in /proc/[0-9]*; do [ \"${{p#/proc/}}\" = \"$$\" ] && continue; "
        f"tr '\\0' '\\n' 2>/dev/null < $p/environ | grep -qx {SESSION_MARKER} && kill -KILL ${{p#/proc/}} 2>/dev/null; "
        f"done; "
    )
    script = (
        f"source {workspace_in_container}/setup/setup_dev.bash >/dev/null 2>&1; "
        + "export " + " ".join(f"{k}={shlex.quote(v)}" for k, v in exports.items()) + "; "
        + stop_previous
        + f"export {SESSION_MARKER}; mkdir -p {RUN_DIR}; rm -rf {RUN_DIR}/*; "
        + f"exec setsid -w bash -c 'echo $$ > {PID_FILE}; exec nice -n 10 python3 \"$@\"' session "
        + shlex.join([session_script, *arguments])
    )
    command = ["docker", "exec", "-i", "--user", "iii", "--workdir", "/home/iii/ws"]
    for key, value in x_env.items():
        command += ["-e", f"{key}={value}"]
    return command + [container, "bash", "-lc", script]
