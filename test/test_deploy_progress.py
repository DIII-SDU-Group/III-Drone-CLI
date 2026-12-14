"""Live progress of ``iii deploy dev``: parsers and rendering from recorded output.

The samples are trimmed from a real ``iii deploy dev --build`` on 2026-12-03
(the cross-build console log, colcon's events.log) and a real
``rsync --itemize-changes --info=progress2`` run.
"""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from iii import deploy_progress as dp
from iii import developer_deploy


# The cross-build's console log (scripts/build/cross_compile_arm64.sh output).
CONSOLE = """\
Cross-building ARM64 runtime with iii-arm64-cross-builder:p1
Starting >>> iii_drone_interfaces
Starting >>> dynmsg
Finished <<< dynmsg [0.47s]
[Processing: iii_drone_interfaces]
Finished <<< iii_drone_interfaces [1min 26s]
Starting >>> iii_drone_core
[Processing: iii_drone_core]
Finished <<< iii_drone_core [1min 48s]
Starting >>> iii_drone_mission
--- stderr: iii_drone_mission
-- GLOB mismatch!
CMake Deprecation Warning at /opt/iii/sysroot/opt/ros/jazzy/share/tl_expected/cmake/tl_expectedConfig.cmake:37 (message):
  Package 'tl_expected' is deprecated
---
Finished <<< iii_drone_mission [3min 44s]

Summary: 4 packages finished [7min 2s]
  1 package had stderr output: iii_drone_mission
Building Micro XRCE-DDS Agent
-- Configuring done (0.0s)
-- Generating done (0.0s)
[ 50%] Built target microxrcedds_agent
[100%] Built target MicroXRCEAgent
-- Install configuration: "Release"
-- Up-to-date: /home/iii/ws/install/lib/libmicroxrcedds_agent.so.2.4.3
Relocating install metadata
ARM64 install ready: /home/ffn/Workspace/III-Drone-ros2-ws/.cache/iii/arm64-cross/install
"""

QUEUED = """\
[0.000213] (dynmsg) JobQueued: {'identifier': 'dynmsg', 'dependencies': OrderedDict()}
[0.000268] (iii_drone_interfaces) JobQueued: {'identifier': 'iii_drone_interfaces', 'dependencies': OrderedDict()}
[0.000394] (iii_drone_core) JobQueued: {'identifier': 'iii_drone_core', 'dependencies': OrderedDict({'iii_drone_interfaces': '/home/iii/ws/install'})}
[0.000406] (iii_drone_mission) JobQueued: {'identifier': 'iii_drone_mission', 'dependencies': OrderedDict({'dynmsg': '/home/iii/ws/install', 'iii_drone_interfaces': '/home/iii/ws/install', 'iii_drone_core': '/home/iii/ws/install'})}
"""

INTERFACES_WORK = """\
[0.000484] (iii_drone_interfaces) JobStarted: {'identifier': 'iii_drone_interfaces'}
[0.016880] (dynmsg) JobStarted: {'identifier': 'dynmsg'}
[0.300000] (dynmsg) StdoutLine: {'line': b'[100%] Built target dynmsg\\n'}
[0.485919] (dynmsg) JobEnded: {'identifier': 'dynmsg', 'rc': 0}
[2.100000] (iii_drone_interfaces) StdoutLine: {'line': b'[  3%] Generating C code for ROS interfaces\\n'}
[86.00000] (iii_drone_interfaces) JobEnded: {'identifier': 'iii_drone_interfaces', 'rc': 0}
"""

CORE_WORK = """\
[86.10000] (iii_drone_core) JobStarted: {'identifier': 'iii_drone_core'}
[88.158843] (iii_drone_core) StdoutLine: {'line': b'[ 19%] Building CXX object CMakeFiles/iii_drone_lib.dir/src/utils/math.cpp.o\\n'}
[88.277092] (iii_drone_core) StdoutLine: {'line': b'[ 20%] Building CXX object CMakeFiles/iii_drone_lib.dir/src/perception/single_line.cpp.o\\n'}
[120.0000] (iii_drone_core) StdoutLine: {'line': b'[ 45%] Building CXX object CMakeFiles/iii_drone_lib.dir/src/perception/powerline.cpp.o\\n'}
"""

# A real rsync push renders sent files as "<f"; progress2 redraws with \r.
RSYNC = (
    ".d..t...... ./\n"
    "<f+++++++++ f1\n"
    "\r         32,768   0%    0.00kB/s    0:00:00  "
    "\r        200,000   2%  159.48MB/s    0:00:00 (xfr#1, ir-chk=41/43)\n"
    "<f..t...... f10\n"
    "\r        400,000   4%  350.22MB/s    0:00:00 (xfr#2, to-chk=40/43)\n"
    "*deleting   stale.so\n"
    "<f+++++++++ f11\n"
    "\r        600,000   7%    5.01MB/s    0:00:00 (xfr#3, to-chk=39/43)\n"
)


class Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def _feed(state: dp.CrossBuildState, text: str, now: float, *, events: bool = False) -> None:
    for line in text.splitlines():
        (state.event_line if events else state.console_line)(line, now)


# ------------------------------------------------------------------- parsers


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("0.47s", 0.47),
        ("1min 26s", 86.0),
        ("1h 2min 3s", 3723.0),
        ("12.3s, exited with code 2", 12.3),
        ("nonsense", None),
    ],
)
def test_colcon_durations(text, seconds):
    assert dp.colcon_duration(text) == seconds


def test_make_percentages_and_work_markers():
    assert dp.make_percentage("[ 45%] Building CXX object CMakeFiles/x.dir/a.cpp.o") == 45
    assert dp.make_percentage("[100%] Built target MicroXRCEAgent") == 100
    assert dp.make_percentage("-- Configuring done") is None
    assert dp.is_compile_work("[ 20%] Building CXX object CMakeFiles/lib.dir/a.cpp.o")
    assert dp.is_compile_work("[ 54%] Linking CXX shared module x.so")
    assert dp.is_compile_work("copying pkg/a.py -> /out/build/pkg/build/lib/pkg")
    assert not dp.is_compile_work("[ 41%] Built target behaviortree_cpp")
    assert not dp.is_compile_work("-- Up-to-date: /home/iii/ws/install/lib/x.so")


def test_colcon_events_are_parsed():
    queued = [dp.parse_colcon_event(line) for line in QUEUED.splitlines()]
    assert queued[0].dependencies == ()
    assert queued[3].package == "iii_drone_mission"
    assert queued[3].dependencies == ("dynmsg", "iii_drone_interfaces", "iii_drone_core")
    older = dp.parse_colcon_event(
        "[0.1] (b) JobQueued: {'identifier': 'b', 'dependencies': OrderedDict([('a', '/ws/install')])}"
    )
    assert older.dependencies == ("a",)
    line = dp.parse_colcon_event(CORE_WORK.splitlines()[3])
    assert line.kind == "StdoutLine" and dp.make_percentage(line.line) == 45
    ended = dp.parse_colcon_event(INTERFACES_WORK.splitlines()[3])
    assert ended.kind == "JobEnded" and ended.returncode == 0
    assert dp.parse_colcon_event("not an event") is None


def test_timings_from_a_finished_events_log():
    timings = dp.timings_from_colcon_events((QUEUED + INTERFACES_WORK).splitlines())
    assert timings["dynmsg"] == pytest.approx((0.469, False), abs=1e-3)
    assert timings["iii_drone_interfaces"][1] is True
    assert timings["iii_drone_interfaces"][0] == pytest.approx(85.9995, abs=1e-3)


def test_rsync_progress2_and_itemized_changes():
    progress = dp.parse_rsync_progress("        600,000   7%    5.01MB/s    0:00:00 (xfr#3, to-chk=39/43)")
    assert progress == dp.RsyncProgress(600000, 7, "5.01MB/s", 3, True, 39, 43)
    scanning = dp.parse_rsync_progress("        200,000   2%  159.48MB/s    0:00:00 (xfr#1, ir-chk=41/43)")
    assert scanning.scan_complete is False
    assert dp.parse_rsync_progress("<f+++++++++ f1") is None

    state = dp.RsyncState()
    for segment in RSYNC.replace("\r", "\n").splitlines():
        state.feed(segment)
    assert (state.transferred, state.files, state.deleted) == (600000, 3, 1)
    assert state.percent == 7 and state.rate == "5.01MB/s"


def test_log_follower_returns_complete_lines_and_rsync_segments(tmp_path):
    path = tmp_path / "log"
    path.write_bytes(b"old\n")
    follower = dp.LogFollower(path, dp.file_size(path), carriage_returns=True)
    with path.open("ab") as stream:
        stream.write(b"<f+++++++++ a\n\r  1,000  10%  1.00MB/s  0:00:01 (xfr#1, to-chk=9/10)\r  2,0")
    assert follower.read() == ["<f+++++++++ a", "", "  1,000  10%  1.00MB/s  0:00:01 (xfr#1, to-chk=9/10)"]
    with path.open("ab") as stream:
        stream.write(b"00  20%")
    assert follower.read() == []
    assert follower.read(final=True) == ["  2,000  20%"]


def test_diagnostic_tail_keeps_only_the_last_progress_drawing(tmp_path):
    path = tmp_path / "log"
    path.write_text("<f+++++++++ a\r  1  1%\r  2  100%\nrsync error: some files vanished\n", encoding="utf-8")
    assert developer_deploy._tail(path) == "  2  100%\nrsync error: some files vanished\n"


# ------------------------------------------------------- cross-build tracking


def test_cross_build_replay_reports_phases_packages_and_summary():
    state = dp.CrossBuildState(started=0.0, log_dir=Path("/ws/.cache/iii/arm64-cross/log/build_x"))
    _feed(state, QUEUED, 1.0, events=True)
    lines = CONSOLE.splitlines()
    _feed(state, "\n".join(lines[:3]), 2.0)  # banner, two packages started
    _feed(state, INTERFACES_WORK, 2.0, events=True)
    assert state.live_text(30.0) == "  building 0/4 · iii_drone_interfaces 28 s 3% · dynmsg 28 s 100% · 30 s in all"
    _feed(state, "\n".join(lines[3:7]), 88.0)
    _feed(state, CORE_WORK, 120.0, events=True)
    live = state.live_text(150.0)
    assert "building 2/4" in live and "iii_drone_core 1 min 2 s 45%" in live and "2 min 30 s in all" in live
    _feed(state, "\n".join(lines[7:24]), 420.0)
    assert state.live_text(425.0) == "  Micro XRCE-DDS agent 100% (5.0 s; 7 min 5 s in all)"
    _feed(state, "\n".join(lines[24:]), 430.0)
    state.finish(0, 431.0)

    assert state.drain() == [
        "  builder started (2.0 s)",
        "  [1/4] dynmsg up to date (0.5 s)",
        "  [2/4] iii_drone_interfaces rebuilt (1 min 26 s)",
        "  [3/4] iii_drone_core rebuilt (1 min 48 s)",
        "  [4/4] iii_drone_mission up to date (3 min 44 s)",
        "  packages: 2 of 4 rebuilt, 2 up to date (6 min 58 s)",
        "  Micro XRCE-DDS agent: up to date (10 s)",
        "  install tree relocated for the Pi (0.0 s)",
    ]
    summary = state.summary()
    assert summary["packages_total"] == 4
    assert summary["packages_rebuilt"] == ["iii_drone_core", "iii_drone_interfaces"]
    assert summary["packages_up_to_date"] == ["dynmsg", "iii_drone_mission"]
    assert summary["colcon_summary"] == "4 packages finished [7min 2s]"
    assert summary["agent_rebuilt"] is False
    assert state.done_detail() == "2 of 4 packages rebuilt"
    record = state.updated_timings()
    assert record["packages"]["iii_drone_core"] == {"rebuilt_seconds": 108.0}
    assert record["packages"]["dynmsg"] == {"up_to_date_seconds": 0.47}
    assert record["agent"] == {"up_to_date_seconds": 10.0}


def test_estimate_follows_the_dependency_chain_from_earlier_builds():
    timings = {
        "packages": {
            "dynmsg": {"up_to_date_seconds": 0.5},
            "iii_drone_interfaces": {"rebuilt_seconds": 86.0, "up_to_date_seconds": 1.2},
            "iii_drone_core": {"rebuilt_seconds": 108.0, "up_to_date_seconds": 0.5},
            "iii_drone_mission": {"rebuilt_seconds": 224.0, "up_to_date_seconds": 0.5},
        },
        "agent": {"up_to_date_seconds": 4.0},
    }
    state = dp.CrossBuildState(started=0.0, timings=timings)
    _feed(state, QUEUED, 0.0, events=True)
    _feed(state, "Starting >>> iii_drone_interfaces\nStarting >>> dynmsg\nFinished <<< dynmsg [0.47s]", 1.0)
    # Interfaces does real work, so Core and Mission behind it will rebuild too.
    state.event_line("[2.0] (iii_drone_interfaces) StdoutLine: {'line': b'[  3%] Generating C code\\n'}", 2.0)
    assert state.remaining_seconds(41.0) == pytest.approx((86 - 40) + 108 + 224 + 4)
    assert "about 6 min 22 s left" in state.live_text(41.0)

    # Without work in its dependencies a package is expected to be up to date.
    quiet = dp.CrossBuildState(started=0.0, timings=timings)
    _feed(quiet, QUEUED, 0.0, events=True)
    _feed(quiet, "Starting >>> iii_drone_interfaces\nStarting >>> dynmsg\nFinished <<< dynmsg [0.47s]", 0.0)
    assert quiet.remaining_seconds(0.5) == pytest.approx(1.0 + 0.5 + 0.5 + 4)

    # A package without a history leaves the estimate out.
    unknown = dp.CrossBuildState(started=0.0, timings={"packages": {}})
    _feed(unknown, QUEUED, 0.0, events=True)
    _feed(unknown, "Starting >>> dynmsg", 0.0)
    assert unknown.remaining_seconds(1.0) is None
    assert "left" not in unknown.live_text(1.0)


def test_failed_package_names_its_log_and_first_errors(tmp_path):
    log_dir = tmp_path / "build_2026-12-03_17-53-05"
    state = dp.CrossBuildState(started=0.0, log_dir=log_dir)
    _feed(state, QUEUED, 0.0, events=True)
    _feed(
        state,
        """\
Starting >>> iii_drone_core
--- stderr: iii_drone_core
-- GLOB mismatch!
/home/iii/ws/src/III-Drone-Core/src/perception/powerline.cpp:42:5: error: 'Foo' was not declared in this scope
   42 |     Foo bar;
make[2]: *** [CMakeFiles/iii_drone_lib.dir/build.make:76: powerline.cpp.o] Error 1
---
Failed   <<< iii_drone_core [12.3s, exited with code 2]
Aborted  <<< iii_drone_mission [3.1s]

Summary: 2 packages finished [1min 40s]
  1 package failed: iii_drone_core
""",
        100.0,
    )
    state.finish(2, 101.0)
    lines = state.drain()
    assert "  [FAILED] iii_drone_core after 12 s (exited with code 2)" in lines
    assert f"      log: {log_dir / 'iii_drone_core' / 'stdout_stderr.log'}" in lines
    assert any("powerline.cpp:42:5: error: 'Foo' was not declared" in line for line in lines)
    assert any("make[2]: ***" in line for line in lines)
    assert not any("GLOB mismatch" in line for line in lines)
    assert "  [aborted] iii_drone_mission after 3.1 s" in lines
    assert state.summary()["packages_failed"] == ["iii_drone_core"]


def test_failure_before_colcon_shows_the_builder_output():
    state = dp.CrossBuildState(started=0.0)
    _feed(
        state,
        "cross-builder image is unavailable: iii-arm64-cross-builder:p1\n"
        "build it from the workspace root first:\n",
        1.0,
    )
    state.finish(30, 1.0)
    assert state.drain() == [
        "  [FAILED] cross-build while starting the builder (exit 30)",
        "      cross-builder image is unavailable: iii-arm64-cross-builder:p1",
        "      build it from the workspace root first:",
    ]


# ------------------------------------------------------------------ rendering


class Terminal(StringIO):
    def isatty(self):
        return True


def test_live_view_redraws_one_line_on_a_terminal_and_is_quiet_elsewhere():
    terminal = Terminal()
    view = dp.LiveView(terminal, width=40)
    view.update("  building 1/4 · iii_drone_core 12 s")
    view.update("  building 2/4")
    view.line("  [2/4] iii_drone_core rebuilt (1 min 48 s)")
    view.update("x" * 80)
    assert terminal.getvalue() == (
        "\r  building 1/4 · iii_drone_core 12 s"
        "\r  building 2/4" + " " * 22
        + "\r" + " " * 14 + "\r"
        + "  [2/4] iii_drone_core rebuilt (1 min 48 s)\n"
        + "\r" + "x" * 38 + "…"
    )

    plain = StringIO()
    quiet = dp.LiveView(plain)
    quiet.update("  building 1/4")
    quiet.line("  [1/4] dynmsg up to date (0.5 s)")
    assert plain.getvalue() == "  [1/4] dynmsg up to date (0.5 s)\n"
    assert dp.LiveView(None).live is False


def test_rsync_monitor_shows_files_bytes_and_percent(tmp_path):
    log = tmp_path / "install-sync.log"
    log.write_text("", encoding="utf-8")
    clock = Clock()
    terminal = Terminal()
    monitor = dp.RsyncMonitor(dp.LiveView(terminal, width=200), "install sync", log, 0, clock=clock)
    log.write_text(RSYNC, encoding="utf-8")
    clock.now += 4
    monitor.poll()
    assert terminal.getvalue().endswith(
        "\r  install sync · 7% · 3 files changed, 600 kB, 1 deleted · 5.01MB/s · 4 s"
    )
    monitor.close(0)
    assert monitor.summary() == {"bytes": 600000, "files": 3, "deleted": 1}
    assert monitor.done_detail() == "3 files changed, 600 kB, 1 deleted"


def test_cross_build_monitor_reads_logs_and_records_timings(tmp_path):
    colcon_logs = tmp_path / "arm64-cross" / "log"
    (colcon_logs / "build_2026-12-02_10-00-00").mkdir(parents=True)
    (colcon_logs / "build_2026-12-02_10-00-00" / "events.log").write_text(
        QUEUED + INTERFACES_WORK, encoding="utf-8"
    )
    console = tmp_path / "command.log"
    console.write_text("", encoding="utf-8")
    timings = tmp_path / "receipts" / dp.TIMINGS_FILENAME
    clock = Clock(0.0)
    output = StringIO()
    monitor = dp.CrossBuildMonitor(
        dp.LiveView(output), "cross-build", console, 0,
        colcon_log_root=colcon_logs, timings_path=timings, clock=clock,
    )
    # No record yet: the estimate starts from the builder's earlier colcon log.
    assert monitor.state.timings["packages"]["iii_drone_interfaces"]["rebuilt_seconds"] == pytest.approx(86.0, abs=0.01)

    fresh = colcon_logs / "build_2026-12-03_17-53-05"
    fresh.mkdir()
    (fresh / "events.log").write_text(QUEUED + INTERFACES_WORK + CORE_WORK, encoding="utf-8")
    console.write_text(CONSOLE, encoding="utf-8")
    clock.now = 431.0
    monitor.poll()
    monitor.close(0)

    rendered = output.getvalue().splitlines()
    assert "  [2/4] iii_drone_interfaces rebuilt (1 min 26 s)" in rendered
    assert "  packages: 2 of 4 rebuilt, 2 up to date (0.0 s)" in rendered
    assert monitor.state.log_dir == fresh
    record = json.loads(timings.read_text(encoding="utf-8"))
    assert record["schema"] == dp.TIMINGS_SCHEMA
    assert record["packages"]["iii_drone_mission"]["up_to_date_seconds"] == 224.0
    assert record["packages"]["iii_drone_interfaces"]["rebuilt_seconds"] == 86.0


# --------------------------------------------------------- deployment output


def _workspace(tmp_path: Path) -> Path:
    for relative in ("deployment", "scripts", "src/pkg", "setup", "tools"):
        (tmp_path / relative).mkdir(parents=True, exist_ok=True)
    return tmp_path


def test_deploy_build_prints_phases_packages_sync_and_totals(monkeypatch, tmp_path):
    workspace = _workspace(tmp_path / "workspace")
    receipts = tmp_path / "receipts"
    cross_output = tmp_path / "cross-output"
    (cross_output / "install").mkdir(parents=True)
    (cross_output / "install" / "setup.bash").write_text("# test\n", encoding="utf-8")
    (cross_output / "log").mkdir()
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)

    def fake_run(command, *, dry_run, monitor=None, log_path=None, **_kwargs):
        if command[0].endswith("cross_compile_arm64.sh"):
            build = cross_output / "log" / "build_2026-12-03_17-53-05"
            build.mkdir()
            (build / "events.log").write_text(QUEUED + INTERFACES_WORK + CORE_WORK, encoding="utf-8")
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            Path(log_path).write_text(CONSOLE, encoding="utf-8")
        elif command[0] == "rsync":
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            with Path(log_path).open("a", encoding="utf-8") as stream:
                stream.write(RSYNC)
        if monitor is not None:
            monitor.poll()
            monitor.close(0)
        return {"command": list(command), "returncode": 0, "stdout": "", "stderr": "", "log": str(log_path)}

    monkeypatch.setattr(developer_deploy, "_run", fake_run)
    progress = StringIO()
    args = SimpleNamespace(
        host="10.42.0.14", user="iii", remote_workspace="/home/iii/ws", path=["src"],
        mirror=False, build=True, restart=True, _iii_dry_run=False,
        _iii_progress_stream=progress,
        _iii_environment={
            "III_DEVELOPER_DEPLOY_RECEIPTS": str(receipts),
            "III_CROSS_OUTPUT_DIR": str(cross_output),
        },
    )
    monkeypatch.setattr(
        developer_deploy.vehicle_gate, "evaluate",
        lambda *a, **k: SimpleNamespace(allowed=True, reason="disarmed and landed", as_dict=lambda: {}),
    )
    result = developer_deploy.deploy(args)

    assert result.code == "III_DEVELOPER_DEPLOY_COMPLETED"
    lines = progress.getvalue().splitlines()
    assert "  [3/4] iii_drone_core rebuilt (1 min 48 s)" in lines
    assert any(line.startswith("[done] cross-build — ") and line.endswith(", 2 of 4 packages rebuilt")
               for line in lines)
    assert any(line.startswith("[done] source sync (1/1 paths) — ")
               and line.endswith("3 files changed, 600 kB, 1 deleted") for line in lines)
    assert any(line.startswith("[done] install sync — ") for line in lines)
    assert any(line.startswith("[done] restart — ") for line in lines)
    assert lines[-1].startswith("Deployment finished in ")
    assert "(2 of 4 packages rebuilt, 2 up to date)" in lines[-1]
    assert "synced 6 files changed, 1.2 MB, 2 deleted" in lines[-1]

    totals = result.payload["totals"]
    assert totals["cross_build"]["packages_rebuilt"] == ["iii_drone_core", "iii_drone_interfaces"]
    assert totals["synced"] == {"bytes": 1200000, "files": 6, "deleted": 2}
    receipt = json.loads(Path(result.payload["receipt"]).read_text(encoding="utf-8"))
    assert receipt["totals"]["synced"]["bytes"] == 1200000
    cross = next(entry for entry in receipt["commands"] if entry["stage"] == "cross-build")
    assert cross["progress"]["packages_total"] == 4
    assert (receipts / dp.TIMINGS_FILENAME).is_file()
    install = next(entry for entry in receipt["commands"] if entry["stage"] == "install sync")
    assert "--info=progress2" in install["command"]


def test_deploy_without_progress_stream_still_records_totals(monkeypatch, tmp_path):
    workspace = _workspace(tmp_path / "workspace")
    receipts = tmp_path / "receipts"
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)

    def fake_run(command, *, dry_run, monitor=None, log_path=None, **_kwargs):
        if command[0] == "rsync":
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            with Path(log_path).open("a", encoding="utf-8") as stream:
                stream.write(RSYNC)
        if monitor is not None:
            monitor.poll()
            monitor.close(0)
        return {"command": list(command), "returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(developer_deploy, "_run", fake_run)
    args = SimpleNamespace(
        host="10.42.0.14", user="iii", remote_workspace="/home/iii/ws", path=["src"],
        mirror=False, build=False, restart=True, _iii_dry_run=False,
        _iii_environment={"III_DEVELOPER_DEPLOY_RECEIPTS": str(receipts)},
    )
    result = developer_deploy.deploy(args)

    assert result.code == "III_DEVELOPER_DEPLOY_COMPLETED"
    assert result.payload["totals"]["synced"] == {"bytes": 600000, "files": 3, "deleted": 1}


def test_real_subprocess_feeds_the_monitor(tmp_path):
    import sys

    terminal = Terminal()
    view = dp.LiveView(terminal, width=200)
    log_path = tmp_path / "logs" / "rsync.log"
    log_path.parent.mkdir()
    log_path.write_text("", encoding="utf-8")
    monitor = dp.RsyncMonitor(view, "install sync", log_path, 0)
    script = "import sys,time; sys.stdout.write(sys.argv[1]); sys.stdout.flush(); time.sleep(.4)"
    result = developer_deploy._run(
        [sys.executable, "-c", script, RSYNC],
        dry_run=False,
        stage="install sync",
        log_root=log_path.parent,
        log_path=log_path,
        monitor=monitor,
    )

    assert result["returncode"] == 0
    assert "\r  install sync · 7% · 3 files changed, 600 kB, 1 deleted" in terminal.getvalue()
    assert terminal.getvalue().endswith("\r")  # the live line is cleared at the end
    assert log_path.read_bytes() == RSYNC.encode()  # raw output is kept
    assert result["elapsed_seconds"] >= 0.4


def test_a_failing_monitor_never_fails_the_command(tmp_path):
    import sys

    class Broken:
        def poll(self):
            raise RuntimeError("bad progress")

        def close(self, returncode):
            raise RuntimeError("bad progress")

    result = developer_deploy._run(
        [sys.executable, "-c", "import time; time.sleep(.3); print('ok')"],
        dry_run=False,
        stage="restart",
        log_root=tmp_path / "logs",
        monitor=Broken(),
    )
    assert result["returncode"] == 0
    assert "ok" in result["stderr"]
