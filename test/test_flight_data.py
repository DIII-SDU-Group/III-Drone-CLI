import argparse
import io
import json
import subprocess
import sys

import pytest

from iii import flight_data, flight_data_commands as fdc, runtime_routing, vehicle_gate
from iii.flight_data_commands import Flight
from iii.result import Outcome

NOW = 1796220000.0  # 2026-12-02 14:00 UTC


class _Stream(io.StringIO):
    def isatty(self):
        return False


def _args(tmp_path, *, remote=True, **overrides):
    environment = {"III_GC_INSTALL_ROOT": str(tmp_path / "gc")} if remote else {}
    values = dict(latest=False, name=None, since=None, before=None, repull=False, all=False, flown=False,
                  not_flown=False, dest=str(tmp_path / "mirror"), runtime_host="pi.example", runtime_target=None,
                  _iii_environment=environment, _iii_progress_stream=_Stream())
    values.update(overrides)
    return argparse.Namespace(**values)


def _flight(fid, *, flown=True, ended=True, open_=False, missions=(), px4=(("a.ulg", "staged"),), partial=False,
            profile="opti_track"):
    meta = {"id": fid, "started_at": f"{fid[:10]}T{fid[11:13]}:{fid[14:16]}:{fid[17:19]}Z",
            "takeoffs": 1 if flown else 0, "flown": flown, "airborne_seconds": 300.0 if flown else 0.0,
            "missions": list(missions), "px4_logs": [{"file": f, "size": 10, "state": s} for f, s in px4]}
    if ended:
        meta.update(ended_at=f"{fid[:10]}T{int(fid[11:13]) + 1:02d}:{fid[14:16]}:{fid[17:19]}Z", end_reason="cut")
    files = (("flight.yaml", 100), ("timeline.jsonl", 100), ("rosbag/metadata.yaml", 50), ("px4/a.ulg", 750))
    return Flight(path=f"{profile}/{fid[:10]}/{fid}", open=open_, files=files, size=1000, partial=partial, meta=meta)


EARLY = _flight("2026-12-02_10-00-00Z", missions=("opti-track-hover",))
IDLE = _flight("2026-12-02_11-00-00Z", flown=False, px4=())
LATE = _flight("2026-12-02_12-00-00Z", missions=("opti-track-maneuvers",), px4=(("b.ulg", "downloading"),),
               partial=True)
OPEN = _flight("2026-12-02_13-00-00Z", flown=False, ended=False, open_=True, px4=())


def _write(root, flight):
    for name, size in flight.files:
        path = root / flight.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\0" * size)


def _fake_host(monkeypatch, flights):
    copied = []
    monkeypatch.setattr(fdc, "read_flights", lambda args: (list(flights), NOW))

    def copy(args, flight, target, on_bytes):
        copied.append(flight.path)
        for name, size in flight.files:
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            (target / name).write_bytes(b"\0" * size)
        on_bytes(flight.size)

    monkeypatch.setattr(fdc, "copy_flight", copy)
    return copied


def test_flight_states():
    assert EARLY.state == "closed" and EARLY.flown
    assert not IDLE.flown and OPEN.state == "open"
    assert LATE.px4_downloading and not EARLY.px4_downloading
    cut = _flight("2026-12-02_09-00-00Z", ended=False)
    assert cut.state == "cut off"


def test_latest_is_the_newest_flown_flight():
    assert fdc.resolve([EARLY, IDLE, LATE, OPEN], "latest")[0] is LATE
    assert fdc.resolve([EARLY, IDLE], "latest")[0] is EARLY
    assert fdc.resolve([IDLE], "latest") == (None, "no flown flight yet")
    assert fdc.resolve([EARLY, LATE], "2026-12-02_10-00-00Z")[0] is EARLY


def test_segments_from_the_timeline():
    meta = {"started_at": "2026-12-02T10:00:00Z", "ended_at": "2026-12-02T10:20:00Z"}
    events = [
        {"t": "2026-12-02T10:05:00Z", "event": "armed"},
        {"t": "2026-12-02T10:05:10Z", "event": "takeoff"},
        {"t": "2026-12-02T10:06:00Z", "event": "mission_started", "mission_id": "opti-track-hover"},
        {"t": "2026-12-02T10:09:00Z", "event": "mission_ended", "mission_id": "opti-track-hover", "result": "done"},
        {"t": "2026-12-02T10:10:00Z", "event": "landed"},
        {"t": "2026-12-02T10:10:05Z", "event": "disarmed"},
        {"t": "2026-12-02T10:11:00Z", "event": "px4_log_staged", "file": "2026-12-02_10-05-00Z.ulg"},
    ]
    kinds = [(s.kind, s.detail) for s in fdc.segments(meta, events)]
    assert kinds[0] == ("ground", "before the first arm")
    assert ("airborne", "") in kinds and ("mission", "opti-track-hover (done)") in kinds
    assert ("PX4 log", "2026-12-02_10-05-00Z.ulg staged") in kinds
    ground = fdc.segments(meta, [])[0]
    assert ground.detail == "never armed"


def test_list_marks_not_flown_and_downloading(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [EARLY, IDLE, LATE, OPEN])
    _write(tmp_path / "mirror", EARLY)
    result = fdc.list_flights(_args(tmp_path))
    human = result.render_human()
    rows = {line.split()[0]: line for line in human.splitlines() if line.startswith("2026-")}
    assert "not flown" in rows[IDLE.id] and rows[EARLY.id].endswith("yes")
    assert "0 + downloading" in rows[LATE.id] and "so far no" in rows[OPEN.id]
    assert "still downloading" in human
    assert result.summary.startswith("2 flown flights and 2 not flown on pi.example")


def test_pull_takes_closed_flown_flights_and_says_what_is_pending(monkeypatch, tmp_path):
    copied = _fake_host(monkeypatch, [EARLY, IDLE, LATE, OPEN])
    result = fdc.pull(_args(tmp_path))
    assert copied == [EARLY.path, LATE.path]  # not flown and open are left
    assert result.outcome is Outcome.WARNING
    assert any(f.code == "III_FLIGHT_DATA_PX4_LOG_PENDING" for f in result.findings)
    copied.clear()
    assert fdc.pull(_args(tmp_path, all=True)).code == "III_FLIGHT_DATA_PULLED"
    assert copied == [IDLE.path]
    copied.clear()
    fdc.pull(_args(tmp_path, latest=True, repull=True))
    assert copied == [LATE.path]


def test_pull_removes_copies_of_flights_the_host_renamed(monkeypatch, tmp_path):
    renamed_event = json.dumps({"event": "flight_renamed", "previous_id": "2026-10-12_07-37-38Z_2"}) + "\n"
    current = Flight(
        path="opti_track/2026-12-03/2026-12-03_14-12-32Z", open=False, size=1000, partial=False,
        files=(("flight.yaml", 100), ("rosbag/rosbag_0.mcap", 900)),
        meta={"id": "2026-12-03_14-12-32Z", "started_at": "2026-12-03T14:12:32Z", "ended_at": "2026-12-03T14:14:46Z",
              "previous": "2026-12-03_14-01-24Z", "flown": True, "takeoffs": 1},
    )
    copied = _fake_host(monkeypatch, [current])
    mirror = tmp_path / "mirror"

    def local(fid, *, previous="2026-12-03_14-01-24Z", bag=900, renamed=True):
        directory = mirror / "opti_track" / fid[:10] / fid
        (directory / "rosbag").mkdir(parents=True)
        (directory / "rosbag" / "rosbag_0.mcap").write_bytes(b"\0" * bag)
        (directory / "flight.yaml").write_text(f"id: {fid}\nprevious: {previous}\n")
        (directory / "timeline.jsonl").write_text(renamed_event if renamed else "")
        return directory

    stale = local("2026-12-03_14-12-16Z")  # pulled under the estimated name
    other = local("2026-12-04_08-00-00Z", bag=500)  # same stale origin, another flight
    retired = local("2026-11-30_09-00-00Z", renamed=False)  # the host's retention removed it

    def copy(args, flight, target, on_bytes):
        copied.append(flight.path)
        target.mkdir(parents=True, exist_ok=True)
        (target / "flight.yaml").write_text("id: x\n" + "\0" * 94)
        (target / "timeline.jsonl").write_text(renamed_event)
        (target / "rosbag").mkdir(exist_ok=True)
        (target / "rosbag" / "rosbag_0.mcap").write_bytes(b"\0" * 900)

    monkeypatch.setattr(fdc, "copy_flight", copy)
    result = fdc.pull(_args(tmp_path))

    assert copied == [current.path]
    assert not stale.exists() and other.exists() and retired.exists()
    assert result.payload["removed"] == [
        "removed opti_track/2026-12-03/2026-12-03_14-12-16Z: the host renamed it to 2026-12-03_14-12-32Z"]
    # Nothing left to pull: a stale copy is still removed.
    stale = local("2026-12-03_14-12-16Z")
    fdc.pull(_args(tmp_path))
    assert not stale.exists()


def test_pull_removes_a_px4_log_the_host_renamed(monkeypatch, tmp_path):
    flight = Flight(path="opti_track/unknown", open=False, size=30, partial=False,
                    files=(("px4/2026-12-01_15-30-11Z.ulg", 10), ("px4/2026-12-01_14-00-00Z.ulg", 10)), meta={})
    _fake_host(monkeypatch, [flight])
    px4 = tmp_path / "mirror" / "opti_track" / "unknown" / "px4"
    px4.mkdir(parents=True)
    (px4 / "2026-12-01_15-47-56Z.ulg").write_bytes(b"\0" * 10)  # pulled under PX4's listed name
    (px4 / "2026-12-01_09-00-00Z.ulg").write_bytes(b"\1" * 10)  # the host's retention removed it

    result = fdc.pull(_args(tmp_path, all=True, repull=True))

    assert sorted(p.name for p in px4.iterdir()) == [
        "2026-12-01_09-00-00Z.ulg", "2026-12-01_14-00-00Z.ulg", "2026-12-01_15-30-11Z.ulg"]
    assert result.payload["removed"] == [
        "removed opti_track/unknown/px4/2026-12-01_15-47-56Z.ulg: the host renamed it to 2026-12-01_14-00-00Z.ulg"]


def test_sim_flights_are_already_here(tmp_path):
    result = fdc.pull(_args(tmp_path, runtime_target="sim"))
    assert result.code == "III_FLIGHT_DATA_ALREADY_HERE"
    assert not flight_data.remote(_args(tmp_path, runtime_target="sim"))
    assert flight_data.remote(_args(tmp_path))


def test_clear_keeps_open_and_downloading_and_warns(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [EARLY, IDLE, LATE, OPEN])
    _write(tmp_path / "mirror", EARLY)
    args = _args(tmp_path)
    plan = fdc.plan_clear(args)
    assert plan["paths"] == [EARLY.path, IDLE.path] and plan["unpulled"] == [IDLE.path]
    shown = args._iii_progress_stream.getvalue()
    assert "the open flight; it is kept" in shown and "still receiving a PX4 log" in shown
    assert "NOT complete on this computer" in shown
    assert fdc.plan_clear(_args(tmp_path, not_flown=True))["paths"] == [IDLE.path]


def test_status_shows_the_download_and_the_flight():
    state = {
        "flight": {"id": "2026-12-02_13-00-00Z", "started_at": "2026-12-02T13:00:00Z", "armed": False,
                   "in_air": False, "takeoffs": 0, "airborne_seconds": 0, "missions": []},
        "recording": {"active": True, "size_bytes": 2_000_000, "topic_count": 31},
        "px4_link": {"connected": True},
        "px4_log": {"state": "downloading", "blocking": True, "file": "2026-12-02_12-01-00Z.ulg", "progress": 0.4,
                    "eta_seconds": 20, "pending_count": 3},
        "auto_stop": {"enabled": True, "last": None},
        "storage": {"used_bytes": 5e9, "budget_bytes": 40e9, "free_bytes": 70e9},
    }
    state["last_flight"] = {"id": "2026-12-02_12-00-00Z", "started_at": "2026-12-02T12:00:00Z",
                            "ended_at": "2026-12-02T12:59:00Z", "end_reason": "cut", "flown": True, "takeoffs": 1,
                            "airborne_seconds": 25, "missions": [],
                            "px4_logs": [{"file": "2026-12-02_12-01-00Z.ulg", "size": 10, "state": "downloading"}]}
    state["flight"]["clock_synchronized"] = False
    summary, lines, problems = fdc.render_status(state, NOW)
    text = "\n".join(lines)
    assert summary == "Flight 2026-12-02_13-00-00Z open; a PX4 log is downloading."
    assert ("Last flight: 2026-12-02_12-00-00Z 12:00:00-12:59:00 UTC: flown, 1 takeoff, 25 s airborne; "
            "PX4 logs 0 + 1 downloading") in text
    assert "clock not synchronized yet" in text
    assert "downloading 2026-12-02_12-01-00Z.ulg" in text and "40%" in text and "20 s left" in text
    assert "III commands wait for it" in text and "3 older log(s) to back-fill" in text
    assert "5.0 GB of 40.0 GB" in text and problems == []


def test_status_names_where_the_last_log_was_staged():
    state = {"px4_log": {"state": "idle", "last_staged": {"file": "a.ulg", "flight_id": None}}}
    _, lines, _ = fdc.render_status(state, NOW)
    assert "last staged a.ulg into unknown/px4 (no flight)" in "\n".join(lines)
    state["px4_log"]["last_staged"]["flight_id"] = "2026-12-02_12-00-00Z"
    _, lines, _ = fdc.render_status(state, NOW)
    assert "last staged a.ulg into 2026-12-02_12-00-00Z" in "\n".join(lines)


def test_the_vehicle_gate_waits_for_the_px4_log(monkeypatch):
    class Client:
        def __init__(self, **kwargs):
            pass

        def flight_data_status(self):
            return {"px4_log": {"blocking": True, "file": "x.ulg", "progress": 0.5, "eta_seconds": 12}}

    monkeypatch.setattr(vehicle_gate, "RuntimeApiClient", Client)
    reason = vehicle_gate.px4_log_download_refusal("pi.example", "8765")
    assert "x.ulg is downloading (50%, about 12 s left)" in reason
    result = vehicle_gate.rejection("iii deploy dev", vehicle_gate.RestartGate(False, "opti_track", reason),
                                    target="iii@pi.example")
    assert result.summary.startswith("A PX4 log is downloading")


def test_flight_data_runs_here():
    for action in ("status", "list", "info", "pull", "clear"):
        assert not runtime_routing.is_runtime_path(("flight-data", action))


def test_the_host_helper_reads_and_deletes_flights(tmp_path):
    pytest.importorskip("yaml")
    root = tmp_path / "flight-data"
    old = root / "opti_track" / "2026-12-02" / "2026-12-02_10-00-00Z"
    current = root / "opti_track" / "2026-12-02" / "2026-12-02_11-00-00Z"
    for flight, ended in ((old, True), (current, False)):
        (flight / "rosbag").mkdir(parents=True)
        (flight / "rosbag" / "a_0.mcap").write_text("x" * 10)
        (flight / "flight.yaml").write_text("started_at: '2026-12-02T10:00:00Z'\nflown: true\n"
                                            + ("ended_at: '2026-12-02T10:30:00Z'\n" if ended else ""))
    (old / "timeline.jsonl").write_text('{"t": "2026-12-02T10:01:00Z", "event": "armed"}\nnot json\n')
    (current / "px4").mkdir()
    (current / "px4" / "b.ulg.part").write_text("x")
    (root / "opti_track" / "unknown" / "px4").mkdir(parents=True)

    def helper(*argv):
        out = subprocess.run([sys.executable, "-", *argv], input=fdc.HOST_HELPER, capture_output=True,
                             text=True, check=True).stdout
        return json.loads(out.splitlines()[-1])

    listed = {f["path"]: f for f in helper("list", str(root))["flights"]}
    assert set(listed) == {"opti_track/2026-12-02/2026-12-02_10-00-00Z",
                           "opti_track/2026-12-02/2026-12-02_11-00-00Z", "opti_track/unknown"}
    assert listed["opti_track/2026-12-02/2026-12-02_11-00-00Z"]["open"]
    assert listed["opti_track/2026-12-02/2026-12-02_11-00-00Z"]["partial"]
    assert ["rosbag/a_0.mcap", 10] in listed["opti_track/2026-12-02/2026-12-02_10-00-00Z"]["files"]
    timeline = helper("timeline", str(root), "opti_track/2026-12-02/2026-12-02_10-00-00Z")
    assert timeline["events"] == [{"t": "2026-12-02T10:01:00Z", "event": "armed"}]
    outcome = helper("delete", str(root), *listed)
    assert outcome["deleted"] == ["opti_track/2026-12-02/2026-12-02_10-00-00Z", "opti_track/unknown"]
    assert outcome["refused"] == [["opti_track/2026-12-02/2026-12-02_11-00-00Z", "it is the open flight"]]
