import argparse
import io
import json
import subprocess
import sys

import pytest

from iii import flight_data_commands, px4_log, rosbag_files, runtime_routing, session_logs
from iii.result import Outcome
from iii.rosbag_files import Recording
from iii.session_logs import Session

NOW = 1796131500.0  # 2026-12-01 13:25 UTC


class _Stream(io.StringIO):
    def isatty(self):
        return False


def _args(tmp_path, **overrides):
    values = dict(latest=False, name=None, since=None, before=None, repull=False, dest=str(tmp_path / "mirror"),
                  runtime_host="pi.example", _iii_environment={"III_GC_INSTALL_ROOT": str(tmp_path / "gc")},
                  _iii_progress_stream=_Stream(), logs_action="list")
    values.update(overrides)
    return argparse.Namespace(**values)


def _session(leaf, *, ended=True, flights=(), modified=NOW - 3600, profile="opti_track"):
    meta = {"started_at": f"{leaf[:10]}T{leaf[11:13]}:{leaf[14:16]}:{leaf[17:19]}Z"}
    if ended:
        meta.update(ended_at=f"{leaf[:10]}T{leaf[11:13]}:{int(leaf[14:16]) + 5:02d}:{leaf[17:19]}Z",
                    end_reason="auto stop: disarmed")
    files = (("session.yaml", 50), ("mission_executor/process.log", 400), ("journal/runtime_api.log", 550))
    return Session(id=f"{profile}/logs/{leaf[:10]}/{leaf}", files=files, size=1000, modified=modified,
                   meta=meta, flights=tuple(flights))


EARLY = _session("2026-12-01_12-00-00Z", flights=("2026-12-01_12-01-10Z",))
LATE = _session("2026-12-01_13-20-00Z", flights=("2026-12-01_13-21-30Z",))
RUNNING = _session("2026-12-01_13-24-00Z", ended=False, modified=NOW - 10)


def _write_copy(root, session):
    for name, size in session.files:
        path = root / session.id / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\0" * size)


def test_names_state_and_length():
    assert LATE.profile == "opti_track" and LATE.name == "2026-12-01/2026-12-01_13-20-00Z"
    assert LATE.state(NOW) == "ended" and RUNNING.state(NOW) == "running"
    cut = _session("2026-12-01_11-00-00Z", ended=False)
    assert cut.state(NOW) == "cut off"
    assert session_logs._length(LATE, NOW) == "5 min 0 s"
    assert session_logs.resolve([EARLY, LATE], "2026-12-01_13-20-00Z")[0] is LATE
    assert session_logs.resolve([EARLY, LATE], LATE.id)[0] is LATE


def test_a_session_is_here_when_every_nested_file_matches(tmp_path):
    root = tmp_path / "mirror"
    _write_copy(root, LATE)
    assert session_logs.local_copy(LATE, root) == root / LATE.id
    (root / LATE.id / "mission_executor" / "process.log").write_bytes(b"\0")
    assert session_logs.local_copy(LATE, root) is None


def test_the_session_of_a_flight():
    assert session_logs.session_of_flight([EARLY, LATE], "2026-12-01_13-21-30Z") is LATE
    unlisted = _session("2026-12-01_14-00-00Z")
    assert session_logs.session_of_flight([unlisted], "2026-12-01_14-02-00Z") is unlisted  # by time


def _fake_host(monkeypatch, sessions):
    copied = []
    monkeypatch.setattr(session_logs, "read_sessions", lambda args: (list(sessions), NOW))

    def copy(args, session, target, on_bytes):
        copied.append(session.id)
        for name, size in session.files:
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            (target / name).write_bytes(b"\0" * size)
        on_bytes(session.size)

    monkeypatch.setattr(session_logs, "copy_session", copy)
    return copied


def test_pull_mirrors_sessions_including_a_running_one(monkeypatch, tmp_path):
    copied = _fake_host(monkeypatch, [EARLY, LATE, RUNNING])
    _write_copy(tmp_path / "mirror", EARLY)
    args = _args(tmp_path)
    result = session_logs.pull(args)
    assert result.outcome is Outcome.SUCCESS, result.render_human()
    assert copied == [LATE.id, RUNNING.id]
    assert "running: a snapshot" in args._iii_progress_stream.getvalue()
    assert session_logs.pull(_args(tmp_path, latest=True)).code == "III_LOGS_UP_TO_DATE"


def test_list_shows_sessions_and_what_is_here(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [EARLY, LATE, RUNNING])
    _write_copy(tmp_path / "mirror", EARLY)
    human = session_logs.list_sessions(_args(tmp_path)).render_human()
    rows = [line for line in human.splitlines() if line.startswith("2026-")]
    assert rows[0].endswith("yes") and "auto stop: disarmed" in rows[0]
    assert "running" in rows[2]
    assert "2 sessions (0.0 MB) not on this computer yet" in human


def test_clear_keeps_the_running_session_and_warns_about_unpulled(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [EARLY, LATE, RUNNING])
    _write_copy(tmp_path / "mirror", EARLY)
    args = _args(tmp_path, logs_action="clear")
    plan = session_logs.plan_deletion(args)
    assert plan["ids"] == [EARLY.id, LATE.id] and plan["unpulled"] == [LATE.id]
    shown = args._iii_progress_stream.getvalue()
    assert "is running; it is kept" in shown and "NOT on this computer" in shown


def test_the_host_helper_lists_and_deletes_sessions(tmp_path):
    pytest.importorskip("yaml")
    root = tmp_path / "flight-data"
    done = root / "opti_track" / "logs" / "2026-12-01" / "2026-12-01_12-00-00Z"
    live = root / "opti_track" / "logs" / "2026-12-02" / "2026-12-02_08-00-00Z"
    for session in (done, live):
        (session / "mission_executor").mkdir(parents=True)
        (session / "mission_executor" / "process.log").write_text("x" * 10)
    (done / "session.yaml").write_text("started_at: '2026-12-01T12:00:00Z'\nended_at: '2026-12-01T12:05:00Z'\n")
    (done / "flights.txt").write_text("2026-12-01_12-01-10Z\n")
    (root / "opti_track" / "logs" / "ground").mkdir()  # the ground computer's own logs are not sessions here
    (root / "opti_track" / "rosbags" / "2026-12-01").mkdir(parents=True)

    def helper(*argv):
        out = subprocess.run([sys.executable, "-", *argv], input=session_logs.HOST_HELPER,
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out.splitlines()[-1])

    listed = {s["id"]: s for s in helper("list", str(root))["sessions"]}
    assert set(listed) == {"opti_track/logs/2026-12-01/2026-12-01_12-00-00Z",
                           "opti_track/logs/2026-12-02/2026-12-02_08-00-00Z"}
    first = listed["opti_track/logs/2026-12-01/2026-12-01_12-00-00Z"]
    assert first["flights"] == ["2026-12-01_12-01-10Z"] and first["session"]["ended_at"] == "2026-12-01T12:05:00Z"
    assert ["mission_executor/process.log", 10] in first["files"]
    outcome = helper("delete", str(root), "300", *listed)
    assert outcome["deleted"] == ["opti_track/logs/2026-12-01/2026-12-01_12-00-00Z"]
    assert outcome["refused"] == [["opti_track/logs/2026-12-02/2026-12-02_08-00-00Z", "it is running"]]
    assert not (root / "opti_track" / "logs" / "2026-12-01").exists()


def test_logs_and_flight_data_run_here():
    for path in (("logs", "list"), ("logs", "pull"), ("logs", "clear"), ("flight-data", "pull")):
        assert not runtime_routing.is_runtime_path(path)


# ------------------------------------------------------------ flight-data


def _recording(name, flight, start_ns):
    return Recording(id=f"opti_track/rosbags/{name}", files=(("metadata.yaml", 10),), size=10, modified=NOW - 3600,
                     finished=True, start_ns=start_ns, duration_ns=10, meta={"segment": name.split("/")[1],
                                                                            "flight_id": flight})


FLIGHT = [
    _recording("2026-12-01/manual/2026-12-01_13-21-30Z", "2026-12-01_13-21-30Z", 1796131290_000_000_000),
    _recording("2026-12-01/opti-track-hover/2026-12-01_13-22-00Z", "2026-12-01_13-21-30Z", 1796131320_000_000_000),
]
LOGS = [
    px4_log.StagedLog("opti_track/px4-logs/2026-12-01/2026-12-01_12-00-40Z.ulg", 100, 0.0),
    px4_log.StagedLog("opti_track/px4-logs/2026-12-01/2026-12-01_13-21-05Z.ulg", 300, 0.0),
]


def test_the_newest_flight_has_its_recordings_px4_log_and_session():
    flight, log, session = flight_data_commands._latest_flight(FLIGHT, LOGS, [EARLY, LATE])
    assert [r.id for r in flight] == [r.id for r in FLIGHT]
    assert log is LOGS[1] and session is LATE


def test_pull_latest_selects_exactly_that_flight(monkeypatch, tmp_path):
    monkeypatch.setattr(flight_data_commands, "_read_all", lambda args: (FLIGHT, LOGS, [EARLY, LATE], NOW))
    calls = {}

    def fake(kind):
        def pull(args):
            calls[kind] = list(args.name)
            return session_logs._result(Outcome.SUCCESS, "OK", f"{kind} ok.", action="pull", args=args)
        return pull

    monkeypatch.setattr(rosbag_files, "pull", fake("bags"))
    monkeypatch.setattr(px4_log, "pull_logs", fake("px4"))
    monkeypatch.setattr(session_logs, "pull", fake("sessions"))
    result = flight_data_commands.pull(_args(tmp_path, latest=True))
    assert result.outcome is Outcome.SUCCESS, result.render_human()
    assert calls == {"bags": [r.id for r in FLIGHT], "px4": [LOGS[1].path], "sessions": [LATE.id]}
    assert "Pulled the newest flight" in result.summary


def test_flight_data_list_counts_per_profile_and_kind(monkeypatch, tmp_path):
    monkeypatch.setattr(flight_data_commands, "_read_all", lambda args: (FLIGHT, LOGS, [EARLY, LATE], NOW))
    human = flight_data_commands.list_all(_args(tmp_path)).render_human()
    assert "opti_track  rosbags" in human and "px4-logs" in human
    assert "Newest flight: 2026-12-01_13-21-30Z (opti_track): 2 recordings (manual, opti-track-hover)" in human
    assert "PX4 log 2026-12-01_13-21-05Z.ulg, session 2026-12-01_13-20-00Z" in human
