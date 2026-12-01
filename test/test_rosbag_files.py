import argparse
import io
import json

import pytest

from iii import rosbag_files, runtime_routing
from iii.__main__ import main
from iii.result import Outcome
from iii.rosbag_files import Recording

NOW = 1796131500.0  # 2026-12-01 13:25 UTC


class _Stream(io.StringIO):
    def isatty(self):
        return False


def _args(tmp_path, *, remote=True, **overrides):
    environment = {"III_GC_INSTALL_ROOT": str(tmp_path / "gc")} if remote else {}
    values = dict(latest=False, name=None, since=None, segment=None, repull=False, dest=str(tmp_path / "rosbags"),
                  runtime_host="pi.example", _iii_environment=environment,
                  _iii_progress_stream=_Stream())
    values.update(overrides)
    return argparse.Namespace(**values)


def _recording(name, *, start_ns=0, size=1000, finished=True, modified=NOW - 3600, flight="", end="",
               profile="opti_track"):
    rid = f"{profile}/rosbags/{name}"
    leaf = rid.rsplit("/", 1)[-1]
    files = (("metadata.yaml", 100), (f"{leaf}_0.mcap", size - 200), ("segment.yaml", 100)) if finished else (
        (f"{leaf}_0.mcap", size - 100), ("segment.yaml", 100))
    parts = name.split("/")
    meta = {"segment": parts[1], "flight_id": flight, "end_reason": end}
    return Recording(id=rid, files=files, size=size, modified=modified, finished=finished,
                     start_ns=start_ns, duration_ns=36_000_000_000 if finished else 0,
                     messages=10 if finished else 0, topic_count=2 if finished else 0, meta=meta)


FLIGHT_1 = "2026-11-30_08-31-40Z"
FLIGHT_2 = "2026-12-01_13-21-30Z"
OLD = _recording("2026-11-30/manual/2026-11-30_08-31-40Z", start_ns=1796027500_000_000_000, flight=FLIGHT_1,
                 end="landed")
TAKEOFF = _recording("2026-12-01/manual/2026-12-01_13-21-30Z", start_ns=1796131290_000_000_000, flight=FLIGHT_2,
                     end="mission_started")
HOVER = _recording("2026-12-01/opti-track-hover/2026-12-01_13-22-00Z", start_ns=1796131320_000_000_000,
                   flight=FLIGHT_2, end="mission_ended")
LANDING = _recording("2026-12-01/manual/2026-12-01_13-23-10Z", start_ns=1796131390_000_000_000, flight=FLIGHT_2,
                     end="landed")
LIVE = _recording("2026-12-01/manual/2026-12-01_13-24-50Z", finished=False, modified=NOW - 5, flight="x")
CUT = _recording("2026-12-01/manual/2026-12-01_12-00-00Z", finished=False, modified=NOW - 7200)
SIM = _recording("2026-11-28/manual/2026-11-28_09-00-00Z", start_ns=1795856400_000_000_000, profile="sim")


def _write_copy(directory, recording):
    path = directory / recording.id
    path.mkdir(parents=True)
    for name, size in recording.files:
        (path / name).write_bytes(b"\0" * size)
    return path


def test_identity_state_and_start_from_the_layout():
    assert HOVER.leaf == "2026-12-01_13-22-00Z" and HOVER.segment == "opti-track-hover"
    assert HOVER.profile == "opti_track" and HOVER.name == "2026-12-01/opti-track-hover/2026-12-01_13-22-00Z"
    assert HOVER.state(NOW) == "finished"
    assert LIVE.state(NOW) == "recording"
    assert CUT.state(NOW) == "incomplete"
    assert CUT.started.isoformat() == "2026-12-01T12:00:00+00:00"  # from its leaf name, UTC


def test_names_resolve_by_id_or_leaf():
    recordings = [OLD, TAKEOFF, HOVER]
    assert rosbag_files.resolve(recordings, HOVER.id)[0] is HOVER
    assert rosbag_files.resolve(recordings, HOVER.name)[0] is HOVER
    assert rosbag_files.resolve(recordings, "2026-12-01_13-22-00Z")[0] is HOVER
    assert rosbag_files.resolve(recordings, "nope") == (None, "no recording named nope")
    twin = _recording("2026-12-01/manual/2026-12-01_13-22-00Z")
    assert twin.segment == "manual"
    found, problem = rosbag_files.resolve([HOVER, twin], "2026-12-01_13-22-00Z")
    assert found is None and "ambiguous" in problem


def test_a_local_copy_counts_only_when_every_file_matches(tmp_path):
    directory = tmp_path / "rosbags"
    path = _write_copy(directory, HOVER)
    assert path == directory / "opti_track" / "rosbags" / "2026-12-01" / "opti-track-hover" / "2026-12-01_13-22-00Z"
    assert rosbag_files.local_copy(HOVER, directory) == path
    (path / "metadata.yaml").write_bytes(b"\0" * 5)
    assert rosbag_files.local_copy(HOVER, directory) is None


def test_latest_is_every_segment_of_the_newest_flight(tmp_path):
    directory = tmp_path / "rosbags"
    everything = [OLD, TAKEOFF, HOVER, LANDING, CUT]
    to_pull, _, notes = rosbag_files._selection(_args(tmp_path, latest=True), everything, directory, NOW)
    assert [r.id for r in to_pull] == [TAKEOFF.id, HOVER.id, LANDING.id]
    assert notes == []


def test_selection_by_segment_name_and_date(tmp_path):
    directory = tmp_path / "rosbags"
    _write_copy(directory, OLD)
    everything = [OLD, TAKEOFF, HOVER, LANDING, LIVE, CUT]
    to_pull, skipped, notes = rosbag_files._selection(_args(tmp_path), everything, directory, NOW)
    assert [r.id for r in to_pull] == [TAKEOFF.id, HOVER.id, LANDING.id]
    assert [r.id for r, _ in skipped] == [OLD.id]
    to_pull, _, _ = rosbag_files._selection(_args(tmp_path, segment=["opti-track-hover"]), everything, directory, NOW)
    assert [r.id for r in to_pull] == [HOVER.id]
    to_pull, _, notes = rosbag_files._selection(_args(tmp_path, name=[LIVE.leaf]), everything, directory, NOW)
    assert to_pull == [] and notes == [f"{LIVE.id} is recording; it is not pulled"]
    to_pull, _, _ = rosbag_files._selection(_args(tmp_path, since="2026-12-01T13:22"), everything, directory, NOW)
    assert [r.id for r in to_pull] == [HOVER.id, LANDING.id]


def _fake_host(monkeypatch, recordings, *, damage=()):
    copied = []
    monkeypatch.setattr(rosbag_files, "read_recordings", lambda args, detail="": (list(recordings), NOW))

    def copy(args, recording, target, on_bytes):
        copied.append(recording.id)
        target.mkdir(parents=True, exist_ok=True)
        for name, size in recording.files:
            (target / name).write_bytes(b"\0" * (size - (1 if recording.id in damage else 0)))
        on_bytes(recording.size)

    monkeypatch.setattr(rosbag_files, "copy_recording", copy)
    return copied


def test_pull_copies_into_the_date_and_segment_layout(monkeypatch, tmp_path):
    copied = _fake_host(monkeypatch, [OLD, HOVER, LIVE])
    args = _args(tmp_path)
    result = rosbag_files.pull(args)
    assert result.outcome is Outcome.SUCCESS, result.render_human()
    assert copied == [OLD.id, HOVER.id]
    directory = tmp_path / "rosbags"
    assert rosbag_files.local_copy(HOVER, directory) == directory / HOVER.id
    assert not list(directory.rglob(".*.part"))
    progress = args._iii_progress_stream.getvalue()
    assert "Pulling 2 recordings" in progress and "36 s of recording" in progress
    assert "opti-track-hover/2026-12-01_13-22-00Z" in progress
    assert result.render_human().splitlines()[-1].startswith("Result: OK — iii rosbag pull on pi.example")
    again = rosbag_files.pull(_args(tmp_path))
    assert again.code == "III_ROSBAG_UP_TO_DATE"


def test_a_copy_that_does_not_match_is_not_kept(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [HOVER], damage=(HOVER.id,))
    result = rosbag_files.pull(_args(tmp_path))
    assert result.outcome is Outcome.FAILED
    assert "does not match" in result.findings[0].message
    assert not (tmp_path / "rosbags" / HOVER.id).exists()


def test_pull_is_refused_on_the_host_itself(tmp_path):
    result = rosbag_files.pull(_args(tmp_path, remote=False))
    assert result.outcome is Outcome.USAGE_ERROR


def test_list_groups_flights_and_marks_what_is_here(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [OLD, TAKEOFF, HOVER, LANDING, LIVE, CUT])
    _write_copy(tmp_path / "rosbags", OLD)
    human = rosbag_files.list_recordings(_args(tmp_path)).render_human()
    lines = human.splitlines()
    header = next(line for line in lines if line.startswith("RECORDING"))
    for column in ("SEGMENT", "LENGTH", "SIZE", "STATE", "ENDED BY", "ON THIS COMPUTER"):
        assert column in header
    rows = lines[lines.index(header) + 1:]
    assert rows[0].startswith(OLD.leaf) and rows[0].endswith("yes") and "landed" in rows[0]
    assert rows[1] == ""  # the next flight
    hover = next(line for line in rows if line.startswith(HOVER.leaf))
    assert "opti-track-hover" in hover and "mission ended" in hover
    assert any(line.startswith(LIVE.leaf) and "recording" in line for line in rows)
    assert any(line.startswith(CUT.leaf) and "incomplete" in line for line in rows)
    assert "3 finished recordings (0.0 MB) not on this computer yet." in human
    assert "PROFILE" not in header and "(opti_track, " in human
    assert "iii rosbag pull" in human
    only = rosbag_files.list_recordings(_args(tmp_path, segment=["opti-track-hover"]))
    assert [r["id"] for r in only.payload["recordings"]] == [HOVER.id]


def _clear_args(tmp_path, **overrides):
    return _args(tmp_path, rosbag_action="clear", before=None, **overrides)


def test_clear_plan_warns_about_recordings_not_pulled_and_keeps_the_active_one(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [OLD, HOVER, LIVE])
    _write_copy(tmp_path / "rosbags", OLD)
    args = _clear_args(tmp_path)
    plan = rosbag_files.plan_deletion(args)
    assert plan["ids"] == [OLD.id, HOVER.id]
    assert plan["unpulled"] == [HOVER.id]
    shown = args._iii_progress_stream.getvalue()
    assert f"{LIVE.id} is recording; it is kept" in shown
    assert "WARNING: 1 recording (0.0 MB) is NOT on this computer and will be lost for good" in shown
    assert "iii rosbag pull" in shown


def test_clear_plan_on_the_host_cannot_tell_what_was_pulled(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [OLD])
    args = _clear_args(tmp_path, remote=False)
    plan = rosbag_files.plan_deletion(args)
    assert plan["unpulled"] is None
    assert "cannot tell which recordings were pulled" in args._iii_progress_stream.getvalue()


def test_nothing_to_delete_is_refused_before_asking(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [LIVE])
    with pytest.raises(RuntimeError, match="no recording to delete"):
        rosbag_files.plan_deletion(_clear_args(tmp_path))


class _Writer:
    def __init__(self):
        self.value = ""

    def write(self, value):
        self.value += value

    def flush(self):
        pass


def test_delete_asks_then_deletes_exactly_the_planned_recordings(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [OLD, HOVER])
    calls = []

    def delete_on_host(args, ids):
        calls.append(list(ids))
        return {"deleted": list(ids), "refused": [], "freed": 2000, "free": 25_000_000_000}

    monkeypatch.setattr(rosbag_files, "delete_on_host", delete_on_host)
    environment = {"III_OPERATION_STATE_DIR": str(tmp_path / "operations")}
    stdout, stderr = _Writer(), _Writer()
    main(["rosbag", "delete", HOVER.leaf, "--dest", str(tmp_path / "rosbags")],
         stdout=stdout, stderr=stderr, stdin=io.StringIO("n\n"), environment=environment)
    assert "cancelled" in stdout.value and calls == []
    # The list and the warning come before the question.
    assert stderr.value.index("cannot tell which recordings were pulled") < stderr.value.index("Run iii rosbag delete?")
    stdout = _Writer()
    status = main(["rosbag", "delete", HOVER.leaf, "--dest", str(tmp_path / "rosbags"), "--yes",
                   "--non-interactive", "--json"], stdout=stdout, stderr=_Writer(), environment=environment)
    result = json.loads(stdout.value)
    assert status == 0, result
    assert calls == [[HOVER.id]]
    assert result["code"] == "III_ROSBAG_DELETED"
    assert result["summary"].startswith("Deleted 1 recording (0.0 MB) on this host")


def test_recordings_are_handled_here_while_status_goes_to_the_host():
    for action in ("list", "info", "pull", "delete", "clear"):
        assert not runtime_routing.is_runtime_path(("rosbag", action))
    assert runtime_routing.is_runtime_path(("rosbag", "status"))


HELPER_LAYOUT = {
    "opti_track/rosbags/2026-12-01/manual/2026-12-01_13-21-30Z": {"metadata.yaml": "rosbag2_bagfile_information:\n  message_count: 3\n",
                                               "segment.yaml": "segment: manual\nflight_id: F\nend_reason: landed\n",
                                               "a_0.mcap": "x" * 50},
    "opti_track/rosbags/2026-12-01/opti-track-hover/2026-12-01_13-22-00Z": {"a_0.mcap": "x" * 10,
                                                                           "segment.yaml": "segment: x\n"},
    "sim/rosbags/2026-11-28/manual/2026-11-28_09-00-00Z": {"metadata.yaml": "rosbag2_bagfile_information: {}\n"},
}


def test_the_host_helper_reads_and_deletes_the_nested_layout(tmp_path):
    pytest.importorskip("yaml")
    import subprocess
    import sys
    import os
    root = tmp_path / "rosbags"
    for rid, files in HELPER_LAYOUT.items():
        (root / rid).mkdir(parents=True)
        for name, text in files.items():
            (root / rid / name).write_text(text)
    old = NOW - 3600
    for path in root.rglob("*"):
        os.utime(path, (old, old))

    def helper(*argv):
        out = subprocess.run([sys.executable, "-", *argv], input=rosbag_files.HOST_HELPER,
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out.splitlines()[-1])

    (root / "opti_track" / "px4-logs" / "2026-12-01").mkdir(parents=True)  # not a recording
    listed = {r["id"]: r for r in helper("list", str(root))["recordings"]}
    assert set(listed) == set(HELPER_LAYOUT)
    manual = listed["opti_track/rosbags/2026-12-01/manual/2026-12-01_13-21-30Z"]
    assert manual["finished"] and manual["messages"] == 3 and manual["segment"]["end_reason"] == "landed"
    assert not listed["opti_track/rosbags/2026-12-01/opti-track-hover/2026-12-01_13-22-00Z"]["finished"]
    outcome = helper("delete", str(root), "120", "opti_track/rosbags/2026-12-01/manual/2026-12-01_13-21-30Z",
                     "../outside", "opti_track/rosbags/2026-12-01/opti-track-hover/2026-12-01_13-22-00Z")
    assert outcome["deleted"] == ["opti_track/rosbags/2026-12-01/manual/2026-12-01_13-21-30Z",
                                  "opti_track/rosbags/2026-12-01/opti-track-hover/2026-12-01_13-22-00Z"]
    assert outcome["refused"] == [["../outside", "no such recording"]]
    # Empty date and segment folders are removed; the profile's rosbags/ stays.
    assert sorted(p.name for p in (root / "opti_track" / "rosbags").iterdir()) == []
    live = root / "opti_track" / "rosbags" / "2026-12-02" / "manual" / "live"
    live.mkdir(parents=True)
    (live / "a_0.mcap").write_text("x")
    assert helper("delete", str(root), "120", "opti_track/rosbags/2026-12-02/manual/live")["refused"] == [
        ["opti_track/rosbags/2026-12-02/manual/live", "it is recording"]]


def test_several_profiles_are_shown_and_mirrored_side_by_side(monkeypatch, tmp_path):
    copied = _fake_host(monkeypatch, [SIM, HOVER])
    human = rosbag_files.list_recordings(_args(tmp_path)).render_human()
    header = next(line for line in human.splitlines() if line.startswith("RECORDING"))
    assert "PROFILE" in header and "(opti_track, sim, " in human
    result = rosbag_files.pull(_args(tmp_path))
    assert result.outcome is Outcome.SUCCESS and copied == [SIM.id, HOVER.id]
    assert (tmp_path / "rosbags" / "sim" / "rosbags" / SIM.name).is_dir()
    assert (tmp_path / "rosbags" / "opti_track" / "rosbags" / HOVER.name).is_dir()
