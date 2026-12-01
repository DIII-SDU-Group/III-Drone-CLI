import argparse
import io

from iii import rosbag_files, runtime_routing
from iii.result import Outcome
from iii.rosbag_files import Recording

NOW = 1796131500.0  # 2026-12-01 13:25 UTC


class _Stream(io.StringIO):
    def isatty(self):
        return False


def _args(tmp_path, *, remote=True, **overrides):
    environment = {"III_GC_INSTALL_ROOT": str(tmp_path / "gc")} if remote else {}
    values = dict(latest=False, name=None, since=None, repull=False, dest=str(tmp_path / "rosbags"),
                  runtime_host="pi.example", _iii_environment=environment,
                  _iii_progress_stream=_Stream())
    values.update(overrides)
    return argparse.Namespace(**values)


def _recording(name, *, start_ns, size=1000, finished=True, modified=NOW - 3600):
    files = (("metadata.yaml", 100), (f"{name}_0.mcap", size - 100)) if finished else ((f"{name}_0.mcap", size),)
    return Recording(name=name, files=files, size=size, modified=modified, finished=finished,
                     start_ns=start_ns, duration_ns=36_000_000_000 if finished else 0,
                     messages=10 if finished else 0, topic_count=2 if finished else 0)


OLD = _recording("inspection_20261130_083145", start_ns=1796027506_000_000_000)
HOVER = _recording("opti_track_hover_20261201_132302", start_ns=1796131383_000_000_000)
LIVE = _recording("opti_track_cycle_20261201_132400", start_ns=0, finished=False, modified=NOW - 5)
CUT = _recording("opti_track_maneuvers_20261201_120000", start_ns=0, finished=False, modified=NOW - 7200)


def _write_copy(directory, recording):
    path = directory / recording.name
    path.mkdir(parents=True)
    for name, size in recording.files:
        (path / name).write_bytes(b"\0" * size)
    return path


def test_states_from_metadata_and_growth():
    assert HOVER.state(NOW) == "finished"
    assert LIVE.state(NOW) == "recording"
    assert CUT.state(NOW) == "incomplete"
    assert LIVE.started is not None  # from its name


def test_a_local_copy_counts_only_when_every_file_matches(tmp_path):
    directory = tmp_path / "rosbags"
    path = _write_copy(directory, HOVER)
    assert rosbag_files.local_copy(HOVER, directory) == path
    (path / f"{HOVER.name}_0.mcap").write_bytes(b"\0" * 5)
    assert rosbag_files.local_copy(HOVER, directory) is None


def test_selection_skips_unfinished_and_pulled_recordings(tmp_path):
    directory = tmp_path / "rosbags"
    _write_copy(directory, OLD)
    to_pull, skipped, notes = rosbag_files._selection(_args(tmp_path), [OLD, HOVER, LIVE, CUT], directory, NOW)
    assert [r.name for r in to_pull] == [HOVER.name]
    assert [r.name for r, _ in skipped] == [OLD.name]
    assert notes == []
    to_pull, _, notes = rosbag_files._selection(_args(tmp_path, name=[LIVE.name]), [HOVER, LIVE], directory, NOW)
    assert to_pull == [] and notes == [f"{LIVE.name} is recording; it is not pulled"]
    to_pull, _, _ = rosbag_files._selection(_args(tmp_path, latest=True), [OLD, HOVER], directory, NOW)
    assert [r.name for r in to_pull] == [HOVER.name]
    to_pull, _, _ = rosbag_files._selection(_args(tmp_path, since="2026-12-01"), [OLD, HOVER], directory, NOW)
    assert [r.name for r in to_pull] == [HOVER.name]


def _fake_host(monkeypatch, recordings, *, damage=()):
    copied = []
    monkeypatch.setattr(rosbag_files, "read_recordings", lambda args, detail="": (list(recordings), NOW))

    def copy(args, recording, target, on_bytes):
        copied.append(recording.name)
        target.mkdir(parents=True, exist_ok=True)
        for name, size in recording.files:
            (target / name).write_bytes(b"\0" * (size - (1 if recording.name in damage else 0)))
        on_bytes(recording.size)

    monkeypatch.setattr(rosbag_files, "copy_recording", copy)
    return copied


def test_pull_copies_missing_recordings_and_reports_progress(monkeypatch, tmp_path):
    copied = _fake_host(monkeypatch, [OLD, HOVER, LIVE])
    args = _args(tmp_path)
    result = rosbag_files.pull(args)
    assert result.outcome is Outcome.SUCCESS, result.render_human()
    assert copied == [OLD.name, HOVER.name]
    directory = tmp_path / "rosbags"
    assert rosbag_files.local_copy(HOVER, directory) is not None
    assert not list(directory.glob(".*.part"))
    progress = args._iii_progress_stream.getvalue()
    assert "Pulling 2 recordings" in progress and "36 s of recording" in progress
    assert result.render_human().splitlines()[-1].startswith("Result: OK — iii rosbag pull on pi.example")
    again = rosbag_files.pull(_args(tmp_path))
    assert again.code == "III_ROSBAG_UP_TO_DATE"


def test_a_copy_that_does_not_match_is_not_kept(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [HOVER], damage=(HOVER.name,))
    result = rosbag_files.pull(_args(tmp_path))
    assert result.outcome is Outcome.FAILED
    assert "does not match" in result.findings[0].message
    assert not (tmp_path / "rosbags" / HOVER.name).exists()


def test_pull_is_refused_on_the_host_itself(tmp_path):
    result = rosbag_files.pull(_args(tmp_path, remote=False))
    assert result.outcome is Outcome.USAGE_ERROR


def test_list_marks_what_is_here_and_what_is_still_recording(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [OLD, HOVER, LIVE, CUT])
    _write_copy(tmp_path / "rosbags", OLD)
    human = rosbag_files.list_recordings(_args(tmp_path)).render_human()
    lines = human.splitlines()
    header = next(line for line in lines if line.startswith("NAME"))
    for column in ("STARTED (UTC)", "LENGTH", "SIZE", "STATE"):
        assert column in header
    assert any(line.startswith(OLD.name) and line.endswith("yes") for line in lines)
    assert any(line.startswith(LIVE.name) and "recording" in line for line in lines)
    assert any(line.startswith(CUT.name) and "incomplete" in line for line in lines)
    assert "1 finished recording (0.0 MB) not on this computer yet." in human
    assert "iii rosbag pull" in human


def test_list_info_and_pull_run_here_while_recorder_commands_go_to_the_host():
    for action in ("list", "info", "pull"):
        assert not runtime_routing.is_runtime_path(("rosbag", action))
    for action in ("status", "start", "stop", "delete", "clear"):
        assert runtime_routing.is_runtime_path(("rosbag", action))
