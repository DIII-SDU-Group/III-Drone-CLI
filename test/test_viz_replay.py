"""iii viz play's terminal UI and replay session command, against a fake player."""

from __future__ import annotations

import json
import subprocess

import pytest

from iii import viz_replay
from iii.viz_replay import Event, PlaybackTui


class FakePlayer:
    """Applies the session's commands the way replay_session.py does and reports its status."""

    def __init__(self, duration=100.0, start=0.0):
        self.t, self.start, self.duration = start, start, duration
        self.rate, self.state, self.loop = 1.0, "playing", False
        self.received: list[str] = []

    def apply(self, command: str) -> None:
        self.received.append(command)
        name, *rest = command.split()
        if name == "toggle":
            self.state = "playing" if self.state != "playing" else "paused"
        elif name == "step":
            self.t = min(max(self.start, self.t + float(rest[0])), self.duration)
        elif name == "seek":
            self.t = min(max(self.start, float(rest[0])), self.duration)
        elif name == "rate":
            self.rate = float(rest[0])
        elif name == "loop":
            self.loop = rest[0] == "on"
        elif name == "restart":
            self.t, self.state = self.start, "playing"

    def status(self) -> dict:
        return {"t": self.t, "duration": self.duration, "rate": self.rate, "state": self.state, "loop": self.loop}


EVENTS = [Event("armed", 505.0), Event("takeoff", 519.4), Event("mission_started", 532.8, "approach"),
          Event("landed", 577.2)]


def drive(keys, player=None, events=EVENTS):
    player = player or FakePlayer(duration=580.0)
    tui = PlaybackTui(events)
    tui.update(player.status())
    for key in keys:
        command = tui.handle_key(key)
        if command == "quit":
            return tui, player, True
        if command:
            player.apply(command)
            tui.update(player.status())
    return tui, player, False


def test_keys_map_to_session_commands():
    tui = PlaybackTui(EVENTS)
    assert tui.handle_key(" ") == "toggle"
    assert tui.handle_key("r") == "restart"
    assert tui.handle_key("LEFT") == tui.handle_key("h") == "step -10"
    assert tui.handle_key("RIGHT") == tui.handle_key("l") == "step 10"
    assert tui.handle_key("o") == "loop on"
    assert tui.handle_key("q") == "quit" and tui.handle_key("\x03") == "quit"
    assert tui.handle_key("x") is None and tui.handle_key("0") is None


def test_play_pause_seek_and_restart_against_a_fake_player():
    _, player, _ = drive([" ", "l", "l", "h"], FakePlayer(duration=100.0, start=10.0))
    assert player.state == "paused" and player.t == 20.0
    _, player, _ = drive(["h", "h"], FakePlayer(duration=100.0, start=10.0))
    assert player.t == 10.0  # clamped to the window start
    _, player, _ = drive(["l"] * 20 + ["r"], FakePlayer(duration=100.0))
    assert player.t == 0.0 and player.state == "playing" and player.received[-1] == "restart"


def test_rate_steps_and_loop_toggle():
    _, player, _ = drive(["+", "+", "+", "+", "+"])
    assert player.rate == 8.0  # 1 -> 2 -> 4 -> 8, then stays
    _, player, _ = drive(["-", "-", "-", "-"])
    assert player.rate == 0.125
    _, player, _ = drive(["-", "="])
    assert player.rate == 1.0
    _, player, _ = drive(["o", "o", "o"])
    assert player.loop is True and player.received == ["loop on", "loop off", "loop on"]


def test_jumps_to_timeline_events():
    tui, player, _ = drive(["2"])
    assert player.t == 519.4 and "takeoff" in tui.message
    tui, player, _ = drive(["n", "n"], FakePlayer(duration=580.0, start=0.0))
    assert player.t == 519.4  # armed, then takeoff
    tui, player, _ = drive(["4", "p"])
    assert player.t == 532.8
    tui, player, _ = drive(["9"])
    assert player.received == [] and "no event 9" in tui.message
    tui, player, _ = drive(["4", "n"])
    assert player.received == ["seek 577.2"] and tui.message == "no further event"


def test_quit_and_the_status_line():
    tui, player, quit_ = drive([" ", "q", " "])
    assert quit_ and player.received == ["toggle"]
    line = tui.render()
    assert "[  paused]" in line and "rate 1x" in line and "loop off" in line and "next: armed" in line


def test_arrow_keys_are_parsed_from_escape_sequences():
    assert viz_replay.parse_key("\x1b[C\x1b[D +q") == ["RIGHT", "LEFT", " ", "+", "q"]
    assert viz_replay.parse_key("\x1b[A\x1b[B") == ["UP", "DOWN"]


def test_timeline_events_inside_the_bag(tmp_path):
    lines = [
        {"t": "2026-12-08T14:44:56.277Z", "event": "armed"},
        {"t": "2026-12-08T14:44:59.322Z", "event": "takeoff"},
        {"t": "2026-12-08T14:44:49.386Z", "event": "node_started", "node": "x"},
        {"t": "2026-12-08T14:45:12.715Z", "event": "mission_started", "mission_id": "powerline-approach"},
        {"t": "2026-12-08T15:45:12.715Z", "event": "landed"},  # after the bag
    ]
    (tmp_path / "timeline.jsonl").write_text("\n".join(json.dumps(line) for line in lines) + "\nnot json\n")
    events = viz_replay.timeline_events(tmp_path, 1796740579.910608195, 577.3)
    assert [(e.name, e.t) for e in events] == [("armed", 516.4), ("takeoff", 519.4), ("mission_started", 532.8)]
    assert events[2].label == "mission_started powerline-approach @ 532.8 s"
    assert viz_replay.timeline_events(tmp_path / "missing", 0.0, 1.0) == []


def test_the_session_command_is_valid_bash_and_restarts_a_previous_session():
    command = viz_replay.session_command(
        container="abc", workspace_in_container="/home/iii/ws",
        session_script="/home/iii/ws/src/III-Drone-Supervision/iii_drone_supervision/visualization/replay_session.py",
        domain=44, bag="/home/iii/ws/flight-data/real/x/rosbag", topics=["/tf", "/sensor/mmwave/points"],
        start=470, end=None, rate=1.0, loop=False, interactive=True, rviz="/home/iii/ws/r.rviz",
        site="/home/iii/ws/deployment/sites/hca/powerline_truth.yaml", profile="real", overview_dir="",
        datum="auto", x_env={"DISPLAY": ":0"},
    )
    assert command[:3] == ["docker", "exec", "-i"] and "DISPLAY=:0" in command
    script = command[-1]
    assert subprocess.run(["bash", "-n", "-c", script]).returncode == 0
    assert script.index(viz_replay.PID_FILE) < script.index("exec setsid")  # the previous session goes first
    assert f"export {viz_replay.SESSION_MARKER}" in script
    assert "ROS_DOMAIN_ID=44" in script and "ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST" in script
    assert "--start 470" in script and "--interactive" in script and "--topics /tf /sensor/mmwave/points" in script


@pytest.mark.parametrize("rate,key,expected", [(1.0, "+", "rate 2"), (0.5, "-", "rate 0.25"), (3.0, "+", "rate 4"),
                                               (3.0, "-", "rate 2")])
def test_rate_steps_from_any_rate(rate, key, expected):
    tui = PlaybackTui([])
    tui.update({"rate": rate})
    assert tui.handle_key(key) == expected
