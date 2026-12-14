import argparse
import io
import json
import subprocess
import sys

import pytest

from iii import flight_data, flight_data_commands as fdc, host_resolution, runtime_routing, vehicle_gate
from iii.flight_data_commands import Flight
from iii.result import Outcome

NOW = 1796220000.0  # 2026-12-02 14:00 UTC


class _Stream(io.StringIO):
    def isatty(self):
        return False


@pytest.fixture(autouse=True)
def _host_notes_pulls(monkeypatch):
    """The host notes every complete copy as pulled (no SSH in the tests)."""
    marks = []

    def mark(args, copies):
        marks.append([flight.path for flight, _ in copies])
        return {"marked": [flight.path for flight, _ in copies], "refused": []}

    monkeypatch.setattr(fdc, "mark_pulled_on_host", mark)
    return marks


def _args(tmp_path, *, remote=True, **overrides):
    environment = {"III_GC_INSTALL_ROOT": str(tmp_path / "gc")} if remote else {}
    values = dict(latest=False, name=None, since=None, before=None, repull=False, all=False, flown=False,
                  not_flown=False, dest=str(tmp_path / "mirror"), runtime_host="pi.example",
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


class _Api:
    """The Runtime API's flight data endpoints: a download request and the status that follows it."""

    def __init__(self, reply=None, states=(), *, profile="opti_track", last_listed_at=None):
        self.requests = []
        self.reply = reply or {"ok": True, "result": {"request": None, "detail": "nothing on PX4"}}
        self.states = list(states)
        # Before the request: the daemon's profile and last listing (the pull reads them first).
        self.before = {"profile": profile, "px4_log": {"last_listed_at": last_listed_at}}

    def flight_data_px4_download(self, flights):
        self.requests.append(list(flights))
        return self.reply

    def flight_data_status(self):
        if not self.requests:
            return self.before
        return self.states.pop(0) if len(self.states) > 1 else (self.states[0] if self.states else {})


def _fake_host(monkeypatch, flights, api=None):
    copied = []
    monkeypatch.setattr(fdc, "read_flights", lambda args: (list(flights), NOW))
    monkeypatch.setattr(fdc, "_api", lambda args: api or _Api())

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
    assert ("PX4 log", "2026-12-02_10-05-00Z.ulg pulled") in kinds
    ground = fdc.segments(meta, [])[0]
    assert ground.detail == "never armed"


# A flight with a planned PX4 reboot and the daemon's housekeeping, as Supervision writes it.
REBOOT_TIMELINE = [
    {"t": "2026-12-02T10:00:00.000Z", "event": "flight_opened", "reason": "daemon_start", "previous": None},
    {"t": "2026-12-02T10:00:00.100Z", "event": "clock_unsynchronized", "detail": "chrony: not synchronised"},
    {"t": "2026-12-02T10:00:01.000Z", "event": "recording_started", "bag": "rosbag"},
    {"t": "2026-12-02T10:00:30.000Z", "event": "clock_synchronized", "detail": "chrony: synchronised",
     "corrected_seconds": 75.0},
    {"t": "2026-12-02T10:00:31.000Z", "event": "flight_renamed", "previous_id": "2026-12-02_09-58-45Z"},
    {"t": "2026-12-02T10:01:00.000Z", "event": "node_started", "node": "micro_xrce_dds_agent", "reason": "system start"},
    {"t": "2026-12-02T10:01:00.100Z", "event": "node_started", "node": "mission_executor", "reason": "system start"},
    {"t": "2026-12-02T10:01:00.200Z", "event": "node_started", "node": "tf_publisher", "reason": "system start"},
    {"t": "2026-12-02T10:01:00.300Z", "event": "node_started", "node": "pl_mapper", "reason": "system start"},
    {"t": "2026-12-02T10:01:05.000Z", "event": "px4_clock_set", "set_at": "2026-12-02T10:01:05Z",
     "offset_seconds": -3.2, "detail": "PX4 clock set from the onboard computer (it was 3 s behind UTC; no GPS time)"},
    {"t": "2026-12-02T10:02:00.000Z", "event": "node_stopped", "node": "mission_executor", "reason": "system stop"},
    {"t": "2026-12-02T10:02:10.000Z", "event": "px4_reboot", "forced": False},
    {"t": "2026-12-02T10:02:51.000Z", "event": "px4_reboot_completed", "seconds": 41.2,
     "heartbeat_after_seconds": 18.4},
    {"t": "2026-12-02T10:03:00.000Z", "event": "px4_log_listing", "reason": "link connected", "result": "listed",
     "tries": 3, "logs": 12, "new": 1, "sd_card_error": "STORAGE_INFORMATION timed out"},
    {"t": "2026-12-02T10:03:01.000Z", "event": "px4_log_listed", "file": "2026-12-02_09-50-00Z.ulg", "size": 900,
     "listed": "2026-12-02T09:59:58Z"},
    {"t": "2026-12-02T10:03:30.000Z", "event": "px4_sd_card", "reason": "link connected", "result": "read",
     "tries": 2},
    {"t": "2026-12-02T10:04:00.000Z", "event": "px4_reboot", "forced": True, "overridden": ["px4_log_blocking"]},
    {"t": "2026-12-02T10:07:00.000Z", "event": "px4_reboot_failed", "seconds": 180.0,
     "error": "PX4's heartbeat did not return within 180 s of the reboot"},
    {"t": "2026-12-02T10:08:00.000Z", "event": "px4_log_listing", "reason": "cut", "result": "failed", "tries": 5,
     "error": "MAVLink timeout"},
    {"t": "2026-12-02T10:08:30.000Z", "event": "px4_sd_card", "reason": "cut", "result": "failed", "tries": 5,
     "error": "no STORAGE_INFORMATION"},
    {"t": "2026-12-02T10:09:00.000Z", "event": "armed"},
    {"t": "2026-12-02T10:09:05.000Z", "event": "gripper_closed"},
    {"t": "2026-12-02T10:09:06.000Z", "event": "gripper_opened"},
    {"t": "2026-12-02T10:09:10.000Z", "event": "disarmed"},
    {"t": "2026-12-02T10:09:11.000Z", "event": "recording_stopped", "bag": "rosbag"},
    {"t": "2026-12-02T10:09:11.000Z", "event": "flight_closed", "reason": "cut"},
]
REBOOT_NOTES = [
    ("clock", "onboard clock not synchronized: chrony: not synchronised"),
    ("rosbag", "rosbag recording started"),
    ("clock", "onboard clock synchronized; times before corrected by 1 min 15 s"),
    ("flight", "renamed from 2026-12-02_09-58-45Z (clock step)"),
    ("nodes", "4 nodes started (system start)"),
    ("PX4", "clock set from the onboard computer (it was 3 s behind UTC; no GPS time)"),
    ("nodes", "mission_executor stopped (system stop)"),
    ("PX4", "reboot requested (iii px4 reboot)"),
    ("PX4", "rebooted (planned) in 41 s; heartbeat back after 18 s"),
    ("PX4", "logs listed after 3 tries (link connected): 12 on PX4, 1 new; "
            "SD card not read: STORAGE_INFORMATION timed out"),
    ("PX4 log", "2026-12-02_09-50-00Z.ulg on PX4"),
    ("PX4", "SD card read after 2 tries (link connected)"),
    ("PX4", "reboot requested (iii px4 reboot), forced, overriding px4_log_blocking"),
    ("PX4", "reboot failed after 3 min 0 s: PX4's heartbeat did not return within 180 s of the reboot"),
    ("PX4", "log listing failed after 5 tries (cut): MAVLink timeout"),
    ("PX4", "SD card read failed after 5 tries (cut): no STORAGE_INFORMATION"),
    ("vehicle", "armed"),
    ("gripper", "closed"),
    ("gripper", "opened"),
    ("vehicle", "disarmed"),
    ("rosbag", "rosbag recording stopped"),
]


def test_every_timeline_event_is_shown_as_an_instant():
    meta = {"started_at": "2026-12-02T10:00:00Z", "ended_at": "2026-12-02T10:09:11Z"}
    timeline = fdc.segments(meta, REBOOT_TIMELINE)
    assert timeline[0] == fdc.Segment("ground", fdc.parse_time("2026-12-02T10:00:00Z"),
                                      fdc.parse_time("2026-12-02T10:09:00Z"), "before the first arm")
    assert [(s.kind, s.detail) for s in timeline[1:]] == REBOOT_NOTES
    assert all(s.end is None and s.event for s in timeline[1:])
    assert timeline[5].event == "node_started" and timeline[9].event == "px4_reboot_completed"
    # A single PX4 listing on the first try says nothing about tries.
    once = {"event": "px4_log_listing", "reason": "cut", "result": "listed", "tries": 1, "logs": 3, "new": 0}
    assert fdc.event_note(once) == ("PX4", "logs listed (cut): 3 on PX4, 0 new")
    assert fdc.event_note({"event": "px4_sd_card", "result": "read", "tries": 1}) == ("PX4", "SD card read")
    assert fdc.event_note({"event": "flight_opened", "reason": "cut"}) is None


def test_info_shows_the_reboot_and_the_listings(monkeypatch, tmp_path):
    flight = _flight("2026-12-02_10-00-00Z", flown=False)
    _fake_host(monkeypatch, [flight])
    meta = dict(flight.meta, ended_at="2026-12-02T10:09:11Z", start_reason="daemon_start")
    monkeypatch.setattr(fdc, "read_timeline", lambda args, f: (meta, REBOOT_TIMELINE))
    result = fdc.info(_args(tmp_path, name=flight.id))
    human = result.render_human()
    lines = [" ".join(line.split()) for line in human.splitlines()]
    assert "PX4 10:02:51 - - rebooted (planned) in 41 s; heartbeat back after 18 s" in lines
    assert any(line.startswith("PX4 10:03:00 - - logs listed after 3 tries (link connected)") for line in lines)
    assert "PX4 10:08:00 - - log listing failed after 5 tries (cut): MAVLink timeout" in lines
    assert "PX4 10:03:30 - - SD card read after 2 tries (link connected)" in lines
    assert "nodes 10:01:00 - - 4 nodes started (system start)" in lines
    segments = result.payload["flight"]["segments"]
    listing = next(s for s in segments if s.get("event") == "px4_log_listing")
    assert listing["end"] is None and "after 3 tries" in listing["detail"]
    assert "event" not in segments[0]


def test_list_marks_not_flown_and_downloading(monkeypatch, tmp_path):
    from dataclasses import replace

    _fake_host(monkeypatch, [replace(EARLY, pulled=True), IDLE, LATE, OPEN])
    _write(tmp_path / "mirror", EARLY)
    result = fdc.list_flights(_args(tmp_path))
    human = result.render_human()
    rows = {line.split()[0]: line for line in human.splitlines() if line.startswith("2026-")}
    assert "not flown" in rows[IDLE.id] and rows[EARLY.id].split()[-3:] == ["yes", "yes", "(pulled)"]
    assert rows[IDLE.id].endswith("no (not pulled)") and rows[OPEN.id].rstrip().endswith("-")
    assert [f["pulled"] for f in result.payload["flights"]] == [True, False, False, False]
    assert "1 downloading" in rows[LATE.id] and "1 pulled" in rows[EARLY.id] and "so far no" in rows[OPEN.id]
    assert result.summary.startswith("2 flown flights and 2 not flown on pi.example")


def test_pull_takes_closed_flown_flights_and_says_what_is_pending(monkeypatch, tmp_path):
    api = _Api()
    copied = _fake_host(monkeypatch, [EARLY, IDLE, LATE, OPEN], api)
    result = fdc.pull(_args(tmp_path), sleep=lambda s: None)
    assert copied == [EARLY.path, LATE.path]  # not flown and open are left
    assert api.requests == [[LATE.id]]  # only LATE has a log not on the host yet
    assert result.outcome is Outcome.WARNING
    assert any(f.code == "III_FLIGHT_DATA_INCOMPLETE" for f in result.findings)
    report = {(line["flight"], line["part"]): line for line in result.payload["report"]}
    assert report[(LATE.id, "PX4 log")]["result"] == "WARN"
    assert "still downloading" in report[(LATE.id, "PX4 log")]["text"]
    copied.clear()
    assert fdc.pull(_args(tmp_path, all=True), sleep=lambda s: None).code == "III_FLIGHT_DATA_PULLED"
    assert copied == [IDLE.path]
    copied.clear()
    fdc.pull(_args(tmp_path, latest=True, repull=True), sleep=lambda s: None)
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
    # No --host and no stored host: the SIM devcontainer writes into this checkout.
    result = fdc.pull(_args(tmp_path, runtime_host=None, remote=False))
    assert result.code == "III_FLIGHT_DATA_ALREADY_HERE"
    assert not flight_data.remote(_args(tmp_path, runtime_host=None))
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
                    "eta_seconds": 20, "pending_count": 3, "pending_bytes": 48_000_000, "missing_count": 0,
                    "request": {"id": "7-1", "state": "running", "done": 1, "total": 3},
                    "sd_card": {"dirs_max": 0, "free_bytes": 28e9, "total_bytes": 31e9, "log_count": 12,
                                "listed_bytes": 9e8}},
        "storage": {"used_bytes": 5e9, "budget_bytes": 40e9, "free_bytes": 70e9},
    }
    state["last_flight"] = {"id": "2026-12-02_12-00-00Z", "started_at": "2026-12-02T12:00:00Z",
                            "ended_at": "2026-12-02T12:59:00Z", "end_reason": "cut", "flown": True, "takeoffs": 1,
                            "airborne_seconds": 25, "missions": [],
                            "px4_logs": [{"file": "2026-12-02_12-01-00Z.ulg", "size": 10, "state": "downloading"},
                                         {"file": "2026-12-02_12-30-00Z.ulg", "size": 10, "state": "on_px4"}]}
    state["flight"]["clock_synchronized"] = False
    summary, lines, problems = fdc.render_status(state, NOW)
    text = "\n".join(lines)
    assert summary == "Flight 2026-12-02_13-00-00Z open; a PX4 log is downloading (arming refused)."
    assert ("Last flight: 2026-12-02_12-00-00Z 12:00:00-12:59:00 UTC: flown, 1 takeoff, 25 s airborne; "
            "PX4 logs: 1 downloading, 1 on PX4") in text
    assert "clock not synchronized yet" in text
    assert "3 on PX4 not pulled yet (48.0 MB)" in text
    assert "downloading 2026-12-02_12-01-00Z.ulg" in text and "40%" in text and "20 s left" in text
    assert "download request 7-1: running, 1/3 log(s)" in text
    assert "Arming:      denied by III's arming authority" in text
    assert "PX4 SD card: 28.0 GB free of 31.0 GB; SDLOG_DIRS_MAX 0 (no limit); 12 logs" in text
    assert "Auto stop" not in text
    assert "5.0 GB of 40.0 GB" in text and problems == []


def test_status_warns_about_rotation_and_missing_logs():
    state = {"px4_log": {"state": "idle", "pending_count": 2, "missing_count": 1,
                         "warning": "2 PX4 log(s) still on PX4 may be deleted at PX4's next boot",
                         "last_pulled": {"file": "a.ulg", "flight_id": "2026-12-02_12-00-00Z"}}}
    summary, lines, problems = fdc.render_status(state, NOW)
    assert "last pulled a.ulg into 2026-12-02_12-00-00Z" in "\n".join(lines)
    assert problems[0].startswith("2 PX4 log(s) still on PX4 may be deleted")
    assert any("missing" in problem for problem in problems)
    assert summary == "No flight open; 2 PX4 log(s) on PX4 not pulled yet."


def test_status_shows_the_storage_warning_and_the_hard_floor():
    state = {"px4_log": {"state": "idle"}, "recording": {
        "active": False, "blocked": True, "error": "recording stopped: 1.50 GB free"}, "storage": {
        "used_bytes": 30_000_000_000, "budget_bytes": 40_000_000_000, "free_bytes": 1_500_000_000,
        "hard_floor_bytes": 2_000_000_000, "keeps_unpulled": True, "unpulled_kept_count": 3,
        "unpulled_kept_bytes": 12_000_000_000, "recording_blocked": True, "warning_kind": "floor",
        "warning": "Recording stopped: 1.50 GB free on the flight data disk, below the hard floor of 2.0 GB"}}
    summary, lines, problems = fdc.render_status(state, NOW)
    text = "\n".join(lines)
    assert "recording stops below" in text and "never deletes a flight not pulled" in text
    assert "3 unpulled flight(s)" in text
    assert problems == [state["storage"]["warning"]]
    assert summary == "No flight open; recording stopped: free space below the hard floor."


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
    assert not listed["opti_track/2026-12-02/2026-12-02_10-00-00Z"]["pulled"]
    outcome = helper("delete", str(root), *listed)
    assert outcome["deleted"] == ["opti_track/2026-12-02/2026-12-02_10-00-00Z", "opti_track/unknown"]
    assert outcome["refused"] == [["opti_track/2026-12-02/2026-12-02_11-00-00Z", "it is the open flight"]]


def test_a_pull_notes_its_complete_copies_as_pulled_on_the_host(monkeypatch, tmp_path, _host_notes_pulls):
    copied = _fake_host(monkeypatch, [EARLY, IDLE, LATE, OPEN])
    result = fdc.pull(_args(tmp_path), sleep=lambda s: None)
    assert copied == [EARLY.path, LATE.path]
    assert _host_notes_pulls == [[EARLY.path, LATE.path]]
    assert result.payload["marked_pulled"] == [EARLY.path, LATE.path]

    # Already here: noted again (a flight pulled before the host kept notes).
    copied.clear()
    fdc.pull(_args(tmp_path), sleep=lambda s: None)
    assert copied == [] and _host_notes_pulls[-1] == [EARLY.path, LATE.path]


def test_a_refused_pulled_note_is_a_warning(monkeypatch, tmp_path):
    _fake_host(monkeypatch, [EARLY])
    monkeypatch.setattr(fdc, "mark_pulled_on_host", lambda args, copies: {
        "marked": [], "refused": [[EARLY.path, "it changed on the host since the copy here"]]})
    result = fdc.pull(_args(tmp_path), sleep=lambda s: None)
    finding = next(f for f in result.findings if f.code == "III_FLIGHT_DATA_NOT_MARKED_PULLED")
    assert "retention keeps it" in finding.message and finding.severity == "warning"


def test_the_host_helper_notes_a_pull_only_while_the_flight_matches_the_copy(tmp_path):
    pytest.importorskip("yaml")
    root = tmp_path / "flight-data"
    flight = root / "hil" / "2026-12-02" / "2026-12-02_10-00-00Z"
    (flight / "rosbag").mkdir(parents=True)
    (flight / "rosbag" / "a_0.mcap").write_text("x" * 10)
    (flight / "flight.yaml").write_text("started_at: '2026-12-02T10:00:00Z'\nended_at: '2026-12-02T10:30:00Z'\n")
    newer = root / "hil" / "2026-12-02" / "2026-12-02_11-00-00Z"  # the open flight
    newer.mkdir()
    (newer / "flight.yaml").write_text("started_at: '2026-12-02T11:00:00Z'\n")
    rel = "hil/2026-12-02/2026-12-02_10-00-00Z"
    args = _args(tmp_path, remote=False, dest=str(root))
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "rosbag").mkdir()
    (copy / "rosbag" / "a_0.mcap").write_text("x" * 5)  # not what the host has
    (copy / "flight.yaml").write_text((flight / "flight.yaml").read_text())
    listed = fdc.Flight(path=rel, open=False, files=(), size=0, partial=False)

    reply = _real_mark(args, [(listed, copy)])
    assert reply == {"marked": [], "refused": [[rel, "it changed on the host since the copy here"]]}
    assert not (flight / ".pulled.json").exists()

    (copy / "rosbag" / "a_0.mcap").write_text("x" * 10)
    reply = _real_mark(args, [(listed, copy), (fdc.Flight(path="hil/2026-12-02/2026-12-02_11-00-00Z", open=True,
                                                          files=(), size=0, partial=False), copy)])
    assert reply["marked"] == [rel]
    assert reply["refused"] == [["hil/2026-12-02/2026-12-02_11-00-00Z", "it is the open flight"]]
    marker = json.loads((flight / ".pulled.json").read_text())
    assert marker["files"] == [["flight.yaml", (flight / "flight.yaml").stat().st_size], ["rosbag/a_0.mcap", 10]]
    listed_now = {f.path: f for f in fdc.read_flights(args)[0]}
    assert listed_now[rel].pulled and ".pulled.json" not in dict(listed_now[rel].files)

    # The daemon's retention reads the same note.
    retention = pytest.importorskip("iii_drone_supervision.flight_data.retention")
    assert retention.is_pulled(flight)
    (flight / "px4").mkdir()
    (flight / "px4" / "late.ulg").write_text("x")
    assert not retention.is_pulled(flight)
    assert not {f.path: f for f in fdc.read_flights(args)[0]}[rel].pulled


_REAL_MARK = fdc.mark_pulled_on_host


def _real_mark(args, copies):
    return _REAL_MARK(args, copies)


def _mcap(topics, *, undefined=()):
    """A finalized MCAP file's frame: header, a summary with a schema and a
    channel per topic (no definition for ``undefined``), footer."""
    import struct

    def text(value):
        data = value.encode()
        return struct.pack("<I", len(data)) + data

    def record(opcode, body):
        return bytes([opcode]) + struct.pack("<Q", len(body)) + body

    magic = b"\x89MCAP0\r\n"
    head = magic + record(0x01, text("ros2") + text("test"))
    summary = b""
    for index, topic in enumerate(topics, start=1):
        data = b"" if topic in undefined else b"uint8 x\n"
        summary += record(0x03, struct.pack("<H", index) + text(f"pkg/msg/T{index}") + text("ros2msg")
                          + struct.pack("<I", len(data)) + data)
        summary += record(0x04, struct.pack("<HH", index, index) + text(topic) + text("cdr") + struct.pack("<I", 0))
    footer = record(0x02, struct.pack("<QQI", len(head), 0, 0))
    return head + summary + footer + magic


def _bag(directory, *, start_s, duration_s, topics):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "rosbag_0.mcap").write_bytes(_mcap(topics))
    info = {"rosbag2_bagfile_information": {
        "relative_file_paths": ["rosbag_0.mcap"], "message_count": 10 * len(topics),
        "starting_time": {"nanoseconds_since_epoch": int(start_s * 1e9)},
        "duration": {"nanoseconds": int(duration_s * 1e9)},
        "topics_with_message_count": [{"topic_metadata": {"name": t}, "message_count": 10} for t in topics],
    }}
    (directory / "metadata.yaml").write_text(json.dumps(info))


# A ULog's header, one parameter in its definitions, then its data section.
_ULOG = (b"ULog\x01\x12\x35\x01" + b"\0" * 8
         + bytes([18, 0, ord("P"), 13]) + b"int32_t A_BC" + b"\0" + (1).to_bytes(4, "little")
         + bytes([3, 0, ord("A")]) + b"\0\0\0")


def _complete_record(here, meta, start):
    """Every part a flight records beside the bag (iii_drone_contracts.flight_record)."""
    from datetime import datetime, timezone

    meta["profile"] = "opti_track"
    meta["software"] = {"source": "deploy_stamp", "summary": "abc1234 on main"}
    meta["runtime"] = {"daemon": {"pid": 9, "started_at": meta["started_at"]}, "setup_drift": {"state": "current"},
                       "environment": {"ROS_DOMAIN_ID": "0"}, "log_levels": {}, "log_level_default": "info"}
    (here / "flight.yaml").write_text(json.dumps(meta))
    (here / "processes.jsonl").write_text(json.dumps(
        {"name": "mission_executor", "pid": 1, "argv": ["ros2", "run", "iii_drone_mission", "mission_executor"]}) + "\n")
    (here / "parameters").mkdir()
    (here / "parameters" / "active.yaml").write_text(json.dumps({
        "values": {"/a": 1}, "parameter_count": 1, "parameter_set": "tracked/default.yaml",
        "source_file_sha256": "f" * 64, "revision": 2}))
    t = datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    (here / "timeline.jsonl").write_text(json.dumps(
        {"t": t, "event": "processes_running", "processes": [{"name": "mission_executor", "pid": 1}]}) + "\n")
    end = start + 600 if meta.get("ended_at") else start + 100
    (here / "resources.jsonl").write_text("".join(
        json.dumps({"t": datetime.fromtimestamp(second, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "cpu": {"total": 30.0}, "temp_c": 60.0, "monitor_ms": 2.0}) + "\n"
        for second in range(int(start), int(end))))


def _complete_flight(root, fid, *, px4_state="pulled", cut_off=False):
    from datetime import datetime, timezone

    start = datetime.strptime(fid, "%Y-%m-%d_%H-%M-%SZ").replace(tzinfo=timezone.utc).timestamp()
    meta = {"id": fid, "started_at": f"{fid[:10]}T{fid[11:13]}:{fid[14:16]}:{fid[17:19]}Z", "takeoffs": 1,
            "flown": True, "px4_logs": [{"file": "2026-12-02_10-00-05Z.ulg", "size": len(_ULOG), "state": px4_state}]}
    if cut_off:
        meta["cut_off"] = True
    else:
        meta.update(ended_at=f"{fid[:10]}T{fid[11:13]}:{int(fid[14:16]) + 10:02d}:{fid[17:19]}Z", end_reason="cut")
    here = root / "opti_track" / fid[:10] / fid
    _bag(here / "rosbag", start_s=start + 1, duration_s=598 if not cut_off else 100, topics=["/tf", "/mission/status"])
    for node in ("mission_executor", "tf"):
        (here / "logs" / node).mkdir(parents=True)
        (here / "logs" / node / "output.log").write_text("x\n")
    (here / "logs" / "journal").mkdir()
    (here / "logs" / "journal" / "system_daemon.log").write_text("x\n")
    if px4_state == "pulled":
        (here / "px4").mkdir()
        (here / "px4" / "2026-12-02_10-00-05Z.ulg").write_bytes(_ULOG)
    _complete_record(here, meta, start)
    files = tuple(sorted((str(p.relative_to(here)), p.stat().st_size) for p in here.rglob("*") if p.is_file()))
    return Flight(path=f"opti_track/{fid[:10]}/{fid}", open=False, files=files, size=sum(n for _, n in files),
                  partial=False, meta=meta)


def test_pull_downloads_the_px4_logs_first_then_reports_every_part(monkeypatch, tmp_path):
    mirror = tmp_path / "mirror"
    on_px4 = _complete_flight(tmp_path / "before", "2026-12-02_10-00-00Z", px4_state="on_px4")
    pulled = _complete_flight(mirror, "2026-12-02_10-00-00Z")  # as the host has it after the download
    reads = [[on_px4], [pulled]]
    monkeypatch.setattr(fdc, "read_flights", lambda args: (reads.pop(0) if len(reads) > 1 else reads[0], NOW))
    running = {"px4_log": {"state": "downloading", "file": "2026-12-02_10-00-05Z.ulg", "progress": 0.5,
                           "request": {"id": "9-1", "state": "running", "done": 0, "total": 1}}}
    done = {"px4_log": {"state": "idle", "request": {"id": "9-1", "state": "done", "done": 1, "total": 1,
                                                     "detail": "1 PX4 log(s) pulled"}}}
    api = _Api({"ok": True, "result": {"request": {"id": "9-1", "state": "queued"}}}, [running, done])
    monkeypatch.setattr(fdc, "_api", lambda args: api)
    monkeypatch.setattr(fdc, "copy_flight", lambda *a: pytest.fail("already complete here"))
    monkeypatch.setattr(fdc, "profile_topics", lambda profile, env=None: ["/tf", "/mission/status"])

    result = fdc.pull(_args(tmp_path, latest=True), sleep=lambda s: None)

    assert api.requests == [["2026-12-02_10-00-00Z"]]
    assert result.outcome is Outcome.SUCCESS, result.render_human()
    human = result.render_human()
    assert "rosbag    OK    9 min 58 s, 2/2 listed topics, 1 bag, readable" in human
    assert "III logs  OK    2 node logs, journal (system_daemon.log)" in human
    assert "PX4 log   OK    2026-12-02_10-00-05Z.ulg pulled" in human
    assert human.rstrip().splitlines()[-1].startswith("Result: OK")


def test_a_pull_is_refused_while_the_aircraft_is_armed(monkeypatch, tmp_path):
    flight = _complete_flight(tmp_path / "host", "2026-12-02_10-00-00Z", px4_state="on_px4")
    api = _Api({"ok": False, "code": "PX4_LOG_DOWNLOAD_REFUSED", "error": "the aircraft is armed"})
    copied = _fake_host(monkeypatch, [flight], api)

    result = fdc.pull(_args(tmp_path), sleep=lambda s: None)

    assert result.outcome is Outcome.REJECTED and copied == []
    assert result.summary == "PX4 log download refused: the aircraft is armed. Nothing was pulled."
    assert "--skip-px4-download" in result.render_human()
    # --skip-px4-download copies and reports the log as still on PX4.
    result = fdc.pull(_args(tmp_path, skip_px4_download=True), sleep=lambda s: None)
    assert copied == [flight.path] and api.requests == [[flight.id]]
    assert result.outcome is Outcome.WARNING
    assert any("still on PX4" in line["text"] for line in result.payload["report"])


def test_a_pull_the_daemon_stops_before_any_log_is_refused(monkeypatch, tmp_path):
    # Armed just after the daemon accepted the request: it stops before any log.
    flight = _complete_flight(tmp_path / "host", "2026-12-02_10-00-00Z", px4_state="on_px4")
    stopped = {"px4_log": {"state": "idle", "request": {
        "id": "9-1", "state": "failed", "done": 0, "total": 1, "refused": True,
        "detail": "the aircraft is armed", "error": "stopped: the aircraft is armed; the rest stays on PX4"}}}
    api = _Api({"ok": True, "result": {"request": {"id": "9-1", "state": "queued"}}}, [stopped])
    copied = _fake_host(monkeypatch, [flight], api)

    result = fdc.pull(_args(tmp_path), sleep=lambda s: None)

    assert result.outcome is Outcome.REJECTED and copied == []
    assert result.exit_code == 20
    assert result.summary == "PX4 log download refused: the aircraft is armed. Nothing was pulled."


def test_a_pull_right_after_a_cut_asks_for_the_log_not_listed_yet(monkeypatch, tmp_path):
    # Cut a moment ago: its PX4 log is not noted in the record yet; the daemon lists PX4 first.
    flight = _complete_flight(tmp_path / "host", "2026-12-02_10-00-00Z", px4_state="pulled")
    flight.meta["px4_logs"] = []
    assert flight.px4_listing_pending and not flight.px4_on_px4
    shutdown = _complete_flight(tmp_path / "other", "2026-12-02_11-00-00Z", px4_state="pulled")
    shutdown.meta["px4_logs"] = []
    shutdown.meta["end_reason"] = "shutdown"  # no disarm ended it: no PX4 log to wait for
    assert not shutdown.px4_listing_pending
    done = {"px4_log": {"state": "idle", "request": {"id": "9-1", "state": "done", "done": 1, "total": 1,
                                                     "detail": "1 PX4 log(s) pulled"}}}
    api = _Api({"ok": True, "result": {"request": {"id": "9-1", "state": "queued"}}}, [done])
    _fake_host(monkeypatch, [flight, shutdown], api)

    fdc.pull(_args(tmp_path, all=True), sleep=lambda s: None)

    assert api.requests == [[flight.id]]


def _profile_flight(root, profile, fid, *, px4_state="on_px4"):
    flight = _complete_flight(root, fid, px4_state=px4_state)
    return Flight(path=f"{profile}/{fid[:10]}/{fid}", open=False, files=flight.files, size=flight.size,
                  partial=False, meta=flight.meta)


def test_pull_all_requests_only_the_daemons_profile_and_reports_the_others_as_skipped(monkeypatch, tmp_path):
    # 2026-12-09: the Pi provisioned for real still holds the OptiTrack lab's flights of 2026-12-07.
    lab = _profile_flight(tmp_path / "host", "opti_track", "2026-12-07_15-45-18Z")
    field_flight = _profile_flight(tmp_path / "host", "real", "2026-12-08_15-18-05Z")
    done = {"px4_log": {"state": "idle", "request": {"id": "9-1", "state": "done", "done": 1, "total": 1,
                                                     "detail": "1 PX4 log(s) pulled"}}}
    api = _Api({"ok": True, "result": {"request": {"id": "9-1", "state": "queued"}}}, [done], profile="real")
    copied = _fake_host(monkeypatch, [lab, field_flight], api)

    result = fdc.pull(_args(tmp_path, all=True), sleep=lambda s: None)

    assert api.requests == [[field_flight.id]]  # never the other profile's flight
    assert copied == [lab.path, field_flight.path]  # both are copied
    report = {(line["flight"], line["part"]): line for line in result.payload["report"]}
    lab_line = report[(lab.id, "PX4 log")]
    assert lab_line["result"] == "WARN"
    assert lab_line["text"] == ("2026-12-02_10-00-05Z.ulg on PX4 (0.0 MB), not downloaded: a flight of the opti_track "
                                "profile; the runtime host runs real and downloads only real flights' PX4 logs")
    skipped = [f for f in result.findings if f.code == "III_FLIGHT_DATA_PX4_LOGS_SKIPPED"]
    assert len(skipped) == 1 and "1 PX4 log of 1 flight (2026-12-07_15-45-18Z) stay on PX4" in skipped[0].message
    assert "'iii host provision --profile opti_track'" in skipped[0].message
    assert result.payload["px4_download"]["skipped"] == {lab.path: lab_line["text"].split("not downloaded: ")[1]}
    # The pull goes on: the other flight's copy is noted as pulled like any other.
    assert set(result.payload["marked_pulled"]) == {lab.path, field_flight.path}


def test_pull_since_and_latest_skip_other_profiles_too(monkeypatch, tmp_path):
    lab = _profile_flight(tmp_path / "host", "opti_track", "2026-12-07_16-07-55Z")
    api = _Api(profile="real")
    _fake_host(monkeypatch, [lab], api)
    for selection in ({"since": "2026-12-07"}, {"latest": True}, {"name": [lab.id]}):
        result = fdc.pull(_args(tmp_path, **selection), sleep=lambda s: None)
        assert api.requests == [], selection  # nothing the daemon can serve: no request at all
        assert result.outcome is Outcome.WARNING
        assert "not downloaded: a flight of the opti_track profile" in result.render_human()
        # No vehicle-state advice: the aircraft's state is not why.
        assert not any("disarmed" in action.reason for action in result.next_actions)
        assert "disarmed" not in result.render_human()


def test_the_daemons_per_flight_skips_reach_the_report(monkeypatch, tmp_path):
    # The daemon's profile not readable: everything is asked for and the daemon skips what it cannot serve.
    lab = _profile_flight(tmp_path / "host", "opti_track", "2026-12-07_15-45-18Z")
    gone = _profile_flight(tmp_path / "host", "real", "2026-12-08_15-18-05Z")
    api = _Api({"ok": True, "result": {"request": None, "detail": "nothing", "skipped": [
        {"flight_id": lab.id, "reason": "other_profile", "profile": "opti_track",
         "detail": "a flight of the opti_track profile; this host runs real and downloads only real flights' PX4 logs"},
        {"flight_id": gone.id, "reason": "unknown", "detail": f"no flight {gone.id} on this host"}]}},
        profile="")
    _fake_host(monkeypatch, [lab, gone], api)

    result = fdc.pull(_args(tmp_path), sleep=lambda s: None)

    assert api.requests == [[lab.id, gone.id]]
    report = {(line["flight"], line["part"]): line["text"] for line in result.payload["report"]}
    assert report[(gone.id, "PX4 log")].endswith(f"not downloaded: no flight {gone.id} on this host")
    assert "this host runs real" in report[(lab.id, "PX4 log")]


def test_a_gate_refusal_names_its_own_reason(monkeypatch, tmp_path):
    flight = _profile_flight(tmp_path / "host", "real", "2026-12-08_15-18-05Z")
    for error, hint in (("the PX4 link is not connected", "PX4 link is connected"),
                        ("waiting for the onboard clock to synchronize", "onboard clock is synchronized"),
                        ("the aircraft is not landed (in air)", "disarmed and landed")):
        api = _Api({"ok": False, "code": "PX4_LOG_DOWNLOAD_REFUSED", "error": error}, profile="real")
        copied = _fake_host(monkeypatch, [flight], api)
        result = fdc.pull(_args(tmp_path, all=True), sleep=lambda s: None)
        assert result.outcome is Outcome.REJECTED and copied == []
        assert result.summary == f"PX4 log download refused: {error}. Nothing was pulled."
        assert [f.message for f in result.findings] == [f"the runtime host refused the whole download: {error}"]
        assert hint in result.next_actions[0].reason
        assert "disarmed" not in result.findings[0].message or "landed" in error


def test_a_flight_cut_before_the_last_listing_is_not_waited_for(monkeypatch, tmp_path):
    old = _profile_flight(tmp_path / "host", "real", "2026-10-12_07-39-20Z", px4_state="pulled")
    old.meta["px4_logs"] = []
    assert old.px4_listing_pending
    api = _Api(profile="real", last_listed_at="2026-12-09T09:15:00Z")
    _fake_host(monkeypatch, [old], api)
    fdc.pull(_args(tmp_path, all=True), sleep=lambda s: None)
    assert api.requests == []  # listed since it ended: no PX4 log to wait for
    api = _Api(profile="real", last_listed_at="2026-10-12T07:00:00Z")
    _fake_host(monkeypatch, [old], api)
    fdc.pull(_args(tmp_path, all=True), sleep=lambda s: None)
    assert api.requests == [[old.id]]


def test_the_report_warns_about_cut_off_missing_and_on_px4(tmp_path):
    flight = _complete_flight(tmp_path, "2026-12-02_10-00-00Z", px4_state="missing", cut_off=True)
    lines = fdc.flight_report(flight, tmp_path / flight.path, ["/tf", "/mission/status", "/fmu/out/vehicle_status_v1"])
    by_part = {line.part: line for line in lines}
    assert not by_part["rosbag"].ok and "cut off" in by_part["rosbag"].text
    assert "2/3 listed topics" in by_part["rosbag"].text and "/fmu/out/vehicle_status_v1" in by_part["rosbag"].text
    assert by_part["III logs"].ok
    assert not by_part["PX4 log"].ok and "missing" in by_part["PX4 log"].text
    # A second bag after a gap (the recorder restarted).
    here = tmp_path / flight.path
    _bag(here / "rosbag_2", start_s=parse_start(flight) + 300, duration_s=10, topics=["/tf"])
    ok, text = fdc.rosbag_report(flight, here, None)
    assert not ok and "2 bags" in text and "gap of" in text
    (here / "rosbag" / "metadata.yaml").unlink()
    ok, text = fdc.rosbag_report(flight, here, None)
    assert "rosbag has no readable metadata.yaml" in text


def test_the_open_flight_is_judged_on_what_exists_so_far(tmp_path):
    """Its bag has no metadata.yaml until the recorder stops, its journal is copied at the close:
    neither is a warning while it records (w7-final 10.1), both are once it has closed."""
    import dataclasses

    closed = _complete_flight(tmp_path, "2026-12-02_10-00-00Z")
    here = tmp_path / closed.path
    (here / "rosbag" / "metadata.yaml").unlink()
    for path in (here / "logs" / "journal").iterdir():
        path.unlink()
    open_flight = dataclasses.replace(closed, open=True)
    ok, text = fdc.rosbag_report(open_flight, here, None)
    assert ok and "rosbag recording: the open flight" in text, text
    ok, text = fdc.logs_report(here, open_flight=True)
    assert ok and "journal copied when the flight closes" in text, text
    # Closed, the same record is incomplete (no journal copy ran: no journal folder).
    (here / "logs" / "journal").rmdir()
    ok, text = fdc.rosbag_report(closed, here, None)
    assert not ok and "rosbag has no readable metadata.yaml" in text
    ok, text = fdc.logs_report(here)
    assert not ok and "no journal copy" in text
    # An open flight whose bag holds no data yet is not recording.
    (here / "rosbag" / "rosbag_0.mcap").write_bytes(b"")
    ok, text = fdc.rosbag_report(open_flight, here, None)
    assert not ok and "no readable metadata.yaml" in text


def test_the_open_flight_recorded_by_the_boot_recording_is_not_a_warning(tmp_path):
    """One recorder per boot (n1216): the open flight's bag folder stays empty while its data is
    written in ``<profile>/.recording/<recording>/``, whose owner.json names the folder (W7 n1216 10.1)."""
    import dataclasses
    import json

    closed = _complete_flight(tmp_path, "2026-12-02_10-00-00Z")
    here = tmp_path / closed.path
    bag = here / "rosbag"
    for path in list(bag.iterdir()):
        path.unlink()
    open_flight = dataclasses.replace(closed, open=True)
    profile_root = bag.parent.parent.parent
    live = profile_root / ".recording" / "2026-12-02_09-00-00Z"
    (live / "2026-12-02_09-00-00Z").mkdir(parents=True)
    owner = {"recording": "2026-12-02_09-00-00Z", "target": str(bag.relative_to(profile_root))}
    (live / "owner.json").write_text(json.dumps(owner))
    # Named by owner.json, but no data yet: not recording.
    ok, text = fdc.rosbag_report(open_flight, here, None)
    assert not ok and "no readable metadata.yaml" in text, text
    (live / "2026-12-02_09-00-00Z" / "2026-12-02_09-00-00Z_3.mcap").write_bytes(b"data")
    ok, text = fdc.rosbag_report(open_flight, here, None)
    assert ok and "rosbag recording: the open flight" in text, text
    # A live recording naming another flight's folder does not count.
    (live / "owner.json").write_text(json.dumps({**owner, "target": "2026-12-02/other/rosbag"}))
    ok, text = fdc.rosbag_report(open_flight, here, None)
    assert not ok and "no readable metadata.yaml" in text, text
    # Closed, an empty bag folder is a warning whatever the live folder holds.
    (live / "owner.json").write_text(json.dumps(owner))
    ok, text = fdc.rosbag_report(closed, here, None)
    assert not ok and "no readable metadata.yaml" in text, text


def parse_start(flight):
    return fdc.parse_time(flight.meta["started_at"]).timestamp()


def test_flight_data_uses_the_last_known_address_of_an_unresolvable_local_name(monkeypatch, tmp_path):
    monkeypatch.setattr(host_resolution, "resolve",
                        lambda host, note=None: host_resolution.ResolvedHost(host, "192.168.10.71"))
    args = _args(tmp_path, runtime_host="iii.local")
    options = flight_data.ssh_options(args)
    assert "HostName=192.168.10.71" in options and "HostKeyAlias=iii.local" in options
    assert "BatchMode=yes" in options
    assert fdc._api(args).base_url == "http://192.168.10.71:8765"

    commands = []

    class Done:
        stdout = json.dumps({"now": NOW, "flights": []})
        stderr = ""
        returncode = 0

    monkeypatch.setattr(fdc.subprocess, "run", lambda command, **kw: commands.append(command) or Done())
    fdc.read_flights(args)
    assert commands[0][:2] == ["ssh", "-T"] and "HostName=192.168.10.71" in commands[0]
    assert "iii@iii.local" in commands[0]  # the name: the host key stays the name's

    class Process:
        def __init__(self, command, **kw):
            commands.append(command)
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")

        def wait(self):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(flight_data.subprocess, "Popen", Process)
    flight_data.rsync("iii@iii.local", "/x/", tmp_path / "t", lambda n: None, ssh_options=options)
    shell = commands[-1][commands[-1].index("-e") + 1]
    assert "HostName=192.168.10.71" in shell and "HostKeyAlias=iii.local" in shell


# -- PX4 logs of no flight: --px4-log and px4-logs ---------------------------------------------

import hashlib  # noqa: E402

LOG_A = b"ULog-a" * 100   # 2026-12-04_14-06-04Z.ulg, fetched by hand earlier
LOG_B = b"ULog-b" * 300   # 2026-12-04_14-38-54Z.ulg, flown
LOG_C = b"ULog-c" * 50    # 2026-12-04_14-50-10Z.ulg, on the ground


class _NamedApi:
    """The Runtime API: a request naming PX4 logs (or only listing), and the status that follows it."""

    def __init__(self, reply, states=()):
        self.requests = []
        self.reply = reply
        self.states = list(states)

    def flight_data_px4_download(self, flights, px4_logs=None, list_logs=False):
        self.requests.append({"flights": list(flights), "px4_logs": px4_logs, "list_logs": list_logs})
        return self.reply

    def flight_data_status(self):
        if not self.requests:
            return {"profile": "real", "px4_log": {}}
        return self.states.pop(0) if len(self.states) > 1 else (self.states[0] if self.states else {})


def _px4_only(files, marked=()):
    return Flight(path="real/px4-only", open=False, files=tuple((n, len(d)) for n, d in files),
                  size=sum(len(d) for _, d in files), partial=False, marked=tuple(marked))


def _done_request(files, request_id="7-1", **extra):
    return {"px4_log": {"state": "idle", "request": {"id": request_id, "kind": "download", "profile": "real",
                                                     "state": "done", "done": len(files), "total": len(files),
                                                     "detail": f"{len(files)} PX4 log(s) pulled", "files": files,
                                                     **extra}}}


def _named_host(monkeypatch, tmp_path, host_files, api, *, hashes=None):
    """A host whose px4-only folder holds ``host_files`` once the download is done."""
    reads = [[], [_px4_only(host_files)]]
    monkeypatch.setattr(fdc, "read_flights", lambda args: (reads.pop(0) if len(reads) > 1 else reads[0], NOW))
    monkeypatch.setattr(fdc, "_api", lambda args: api)
    host = dict(host_files)
    copied, marks, hashed = [], [], []

    def copy(args, flight, target, on_bytes):
        target.mkdir(parents=True, exist_ok=True)
        for name, data in host.items():
            if not (target / name).exists():  # --ignore-existing
                (target / name).write_bytes(data)
                copied.append(name)
        on_bytes(sum(len(d) for d in host.values()))

    def host_hashes(args, flight, names):
        hashed.append(list(names))
        return {name: hashlib.sha256(host[name]).hexdigest() for name in names}

    def mark(args, flight, files):
        marks.append(list(files))
        return {"marked": [name for name, _ in files], "refused": []}

    monkeypatch.setattr(fdc, "px4_only_copy", copy)
    monkeypatch.setattr(fdc, "host_hashes", hashes or host_hashes)
    monkeypatch.setattr(fdc, "mark_px4_only_on_host", mark)
    monkeypatch.setattr(fdc, "copy_flight", lambda *a: pytest.fail("no flight is copied"))
    return copied, marks, hashed


def test_px4_log_selectors_from_the_command_line(tmp_path):
    args = _args(tmp_path, px4_log=["latest", "latest-flown", "12", "2026-12-04_14-06-04Z.ulg",
                                    "2026-12-04 14:06:04", "latest"], px4_log_tolerance=30.0)
    assert fdc.px4_log_selectors(args) == [
        {"kind": "latest"}, {"kind": "latest_flown"}, {"kind": "id", "id": 12},
        {"kind": "time", "time": "2026-12-04T14:06:04Z", "tolerance_seconds": 30.0}]
    with pytest.raises(ValueError, match="not latest, latest-flown"):
        fdc.px4_log_selectors(_args(tmp_path, px4_log=["yesterday"]))
    result = fdc.pull(_args(tmp_path, px4_log=["yesterday"]))
    assert result.outcome is Outcome.USAGE_ERROR and result.code == "III_FLIGHT_DATA_PX4_LOG_SELECTOR"


def test_pull_latest_flown_downloads_into_px4_only_copies_it_and_notes_it_pulled(monkeypatch, tmp_path):
    files = [
        {"flight_id": None, "file": "2026-12-04_14-50-10Z.ulg", "size": len(LOG_C), "id": 4, "selector":
         "latest-flown candidate", "px4_only": True, "state": "pulled", "flown": False,
         "pulled_as": "2026-12-04_14-50-10Z.ulg"},
        {"flight_id": None, "file": "2026-12-04_14-38-54Z.ulg", "size": len(LOG_B), "id": 3, "selector":
         "latest-flown", "px4_only": True, "state": "pulled", "flown": True, "pulled_as": "2026-12-04_14-38-54Z.ulg"},
    ]
    api = _NamedApi({"ok": True, "result": {"request": {"id": "7-1", "state": "queued"}}}, [_done_request(files)])
    host = [("2026-12-04_14-06-04Z.ulg", LOG_A), ("2026-12-04_14-38-54Z.ulg", LOG_B),
            ("2026-12-04_14-50-10Z.ulg", LOG_C)]
    copied, marks, hashed = _named_host(monkeypatch, tmp_path, host, api)
    mirror = tmp_path / "mirror" / "real" / "px4-only"
    mirror.mkdir(parents=True)
    (mirror / "2026-12-04_14-06-04Z.ulg").write_bytes(LOG_A)       # fetched by hand: identical
    (mirror / "2026-12-03_09-00-00Z.ulg").write_bytes(b"older")     # the host no longer has it

    result = fdc.pull(_args(tmp_path, px4_log=["latest-flown"]), sleep=lambda s: None)

    # Only the named log was asked for: no flight, no default selection.
    assert api.requests == [{"flights": [], "px4_logs": [{"kind": "latest_flown"}], "list_logs": False}]
    assert sorted(copied) == ["2026-12-04_14-38-54Z.ulg", "2026-12-04_14-50-10Z.ulg"]
    assert (mirror / "2026-12-04_14-38-54Z.ulg").read_bytes() == LOG_B
    assert (mirror / "2026-12-03_09-00-00Z.ulg").read_bytes() == b"older"
    # The one already here was compared by checksum, not copied again; all three are noted.
    assert hashed == [["2026-12-04_14-06-04Z.ulg"]]
    assert sorted(marks[0]) == sorted((n, len(d)) for n, d in host)
    assert result.outcome is Outcome.SUCCESS, result.render_human()
    human = result.render_human()
    assert "2026-12-04_14-38-54Z.ulg (id 3, latest-flown: a flight in it) pulled" in human
    assert "2026-12-04_14-50-10Z.ulg (id 4, latest-flown candidate: no flight in it) pulled" in human
    assert "2026-12-04_14-06-04Z.ulg" not in human  # untouched: counted, not listed
    assert "1 more PX4 log of no flight already here" in human
    assert result.summary.startswith("Pulled 2 PX4 logs of no flight")
    assert [item["file"] for item in result.payload["px4_logs"]] == [f["file"] for f in files]
    assert sorted(result.payload["marked_pulled"]) == sorted(f"real/px4-only/{n}" for n, _ in host)


def test_a_file_here_that_differs_from_the_hosts_is_kept_and_not_noted(monkeypatch, tmp_path):
    files = [{"flight_id": None, "file": "2026-12-04_14-06-04Z.ulg", "size": len(LOG_A), "id": 2,
              "selector": "time 2026-12-04T14:06:04Z", "px4_only": True, "state": "pulled",
              "pulled_as": "2026-12-04_14-06-04Z.ulg"}]
    api = _NamedApi({"ok": True, "result": {"request": {"id": "7-1", "state": "queued"}}}, [_done_request(files)])
    copied, marks, _ = _named_host(monkeypatch, tmp_path, [("2026-12-04_14-06-04Z.ulg", LOG_A)], api)
    mirror = tmp_path / "mirror" / "real" / "px4-only"
    mirror.mkdir(parents=True)
    other = bytes(reversed(LOG_A))
    (mirror / "2026-12-04_14-06-04Z.ulg").write_bytes(other)  # same size, another log

    result = fdc.pull(_args(tmp_path, px4_log=["2026-12-04T14:06:04Z"]), sleep=lambda s: None)

    assert copied == [] and (mirror / "2026-12-04_14-06-04Z.ulg").read_bytes() == other
    assert marks == [] or marks == [[]]
    assert result.outcome is Outcome.WARNING
    assert "differs from the copy here (same size, different content)" in result.render_human()
    assert result.payload["px4_only_conflicts"] == [{"path": "real/px4-only", "file": "2026-12-04_14-06-04Z.ulg",
                                                     "reason": "same size, different content"}]


def test_a_log_the_host_noted_as_pulled_is_not_checksummed_again(monkeypatch, tmp_path):
    api = _NamedApi({"ok": True, "result": {"request": None, "detail": "no PX4 log of these flights is still on PX4"}})
    flight = _px4_only([("2026-12-04_14-06-04Z.ulg", LOG_A)], marked=[("2026-12-04_14-06-04Z.ulg", len(LOG_A))])
    monkeypatch.setattr(fdc, "read_flights", lambda args: ([flight], NOW))
    monkeypatch.setattr(fdc, "_api", lambda args: api)
    monkeypatch.setattr(fdc, "host_hashes", lambda *a: pytest.fail("noted as pulled already"))
    monkeypatch.setattr(fdc, "mark_px4_only_on_host", lambda args, flight, files: {"marked": [], "refused": []})
    mirror = tmp_path / "mirror" / "real" / "px4-only"
    mirror.mkdir(parents=True)
    (mirror / "2026-12-04_14-06-04Z.ulg").write_bytes(LOG_A)
    assert fdc.local_copy(flight, tmp_path / "mirror") == mirror

    # A plain pull copies whatever px4-only holds (here already): nothing to copy.
    result = fdc.pull(_args(tmp_path), sleep=lambda s: None)
    assert result.code == "III_FLIGHT_DATA_UP_TO_DATE", result.render_human()


def test_without_iii_booted_the_pull_is_refused_with_how_to_proceed(monkeypatch, tmp_path):
    api = _NamedApi({"ok": False, "code": "PX4_LOG_ARMING_CHECK_NOT_RUNNING",
                     "error": "III's arming authority has not reported since the system daemon started"})
    copied, marks, _ = _named_host(monkeypatch, tmp_path, [], api)

    result = fdc.pull(_args(tmp_path, px4_log=["latest"]), sleep=lambda s: None)

    assert result.outcome is Outcome.REJECTED and result.code == "III_FLIGHT_DATA_PX4_DOWNLOAD_NEEDS_III"
    assert copied == [] and marks == []
    assert [action.command for action in result.next_actions][:2] == [("iii", "system", "boot"),
                                                                    ("iii", "system", "status")]
    assert result.next_actions[2].command == ("iii", "flight-data", "pull", "--px4-log", "latest")
    # The same when the arming authority runs but did not confirm the hold (after the daemon accepted).
    stopped = {"px4_log": {"state": "idle", "request": {
        "id": "7-2", "state": "failed", "refused": True, "code": "PX4_LOG_ARMING_CHECK_NOT_CONFIRMED",
        "detail": "III's arming authority did not confirm within 10 s", "files": []}}}
    api = _NamedApi({"ok": True, "result": {"request": {"id": "7-2", "state": "queued"}}}, [stopped])
    monkeypatch.setattr(fdc, "_api", lambda args: api)
    result = fdc.pull(_args(tmp_path, px4_log=["latest"]), sleep=lambda s: None)
    assert result.code == "III_FLIGHT_DATA_PX4_DOWNLOAD_NEEDS_III"
    assert "did not confirm within 10 s" in result.summary


def test_an_ambiguous_or_unknown_log_is_refused_and_points_at_the_listing(monkeypatch, tmp_path):
    stopped = {"px4_log": {"state": "idle", "request": {
        "id": "7-3", "state": "failed", "refused": True, "code": "PX4_LOG_SELECTION_FAILED", "files": [],
        "detail": "--px4-log time 2026-12-04T14:06:20Z is ambiguous: 2 PX4 logs closed within 60 s of it"}}}
    api = _NamedApi({"ok": True, "result": {"request": {"id": "7-3", "state": "queued"}}}, [stopped])
    copied, _, _ = _named_host(monkeypatch, tmp_path, [], api)
    result = fdc.pull(_args(tmp_path, px4_log=["2026-12-04T14:06:20Z"]), sleep=lambda s: None)
    assert result.outcome is Outcome.REJECTED and result.code == "III_FLIGHT_DATA_PX4_LOG_NOT_FOUND"
    assert "ambiguous" in result.summary and copied == []
    assert result.next_actions[0].command == ("iii", "flight-data", "px4-logs")


def test_latest_flown_without_a_flight_is_a_warning_in_the_report(monkeypatch, tmp_path):
    files = [{"flight_id": None, "file": "2026-12-04_14-50-10Z.ulg", "size": len(LOG_C), "id": 4, "selector":
              "latest-flown candidate", "px4_only": True, "state": "pulled", "flown": False},
             {"flight_id": None, "file": None, "size": None, "selector": "latest-flown", "state": "failed",
              "error": "none of the newest 1 closed PX4 log(s) holds a flight"}]
    api = _NamedApi({"ok": True, "result": {"request": {"id": "7-4", "state": "queued"}}},
                    [_done_request(files, "7-4", state="failed", error="latest-flown: none")])
    _named_host(monkeypatch, tmp_path, [("2026-12-04_14-50-10Z.ulg", LOG_C)], api)
    result = fdc.pull(_args(tmp_path, px4_log=["latest-flown"]), sleep=lambda s: None)
    assert result.outcome is Outcome.WARNING
    assert "latest-flown: none of the newest 1 closed PX4 log(s) holds a flight" in result.render_human()
    assert result.next_actions[0].command == ("iii", "flight-data", "px4-logs")


def test_px4_logs_lists_each_logs_flight_host_and_here(monkeypatch, tmp_path):
    listed = [
        {"id": 5, "file": "2026-12-08_12-40-00Z.ulg", "size": 1000, "listed": "2026-12-08T12:40:00Z",
         "closed": False, "flight_id": None, "flight_open": False, "flight_state": None, "on_host": None},
        {"id": 4, "file": "2026-12-04_14-50-10Z.ulg", "size": len(LOG_C), "listed": "2026-12-04T14:50:10Z",
         "closed": True, "flight_id": None, "flight_open": False, "flight_state": None, "on_host": None},
        {"id": 3, "file": "2026-12-04_14-38-54Z.ulg", "size": len(LOG_B), "listed": "2026-12-04T14:38:54Z",
         "closed": True, "flight_id": None, "flight_open": False, "flight_state": None,
         "on_host": "px4-only/2026-12-04_14-38-54Z.ulg"},
        {"id": 2, "file": "2026-12-04_14-06-04Z.ulg", "size": len(LOG_A), "listed": "2026-12-04T14:06:04Z",
         "closed": True, "flight_id": None, "flight_open": False, "flight_state": None, "on_host": None},
        {"id": 1, "file": "2026-12-04_10-20-00Z.ulg", "size": 7000, "listed": "2026-12-04T10:20:00Z",
         "closed": True, "flight_id": "2026-12-04_10-00-00Z", "flight_open": False, "flight_state": "on_px4",
         "on_host": None},
    ]
    done = {"px4_log": {"state": "idle", "blocking": False, "request": {
        "id": "8-1", "kind": "list", "profile": "real", "state": "done", "detail": "5 PX4 log(s) listed",
        "listed": listed}}}
    api = _NamedApi({"ok": True, "result": {"request": {"id": "8-1", "kind": "list", "state": "queued"}}}, [done])
    monkeypatch.setattr(fdc, "_api", lambda args: api)
    mirror = tmp_path / "mirror" / "real" / "px4-only"
    mirror.mkdir(parents=True)
    (mirror / "2026-12-04_14-06-04Z.ulg").write_bytes(LOG_A)   # fetched by hand
    (mirror / "2026-12-04_14-38-54Z.ulg").write_bytes(LOG_B)   # pulled

    result = fdc.px4_logs(_args(tmp_path, limit=20), sleep=lambda s: None)

    assert api.requests == [{"flights": [], "px4_logs": None, "list_logs": True}]
    assert result.outcome is Outcome.SUCCESS
    rows = {line.split()[0]: line.split() for line in result.payload["display"].splitlines()[1:6]}
    assert rows["5"][-3:] == ["being", "written", "no"]
    assert rows["4"][-4:] == ["no", "flight", "no", "no"]
    assert rows["3"][-4:] == ["no", "flight", "px4-only", "yes"]
    assert rows["2"][-4:] == ["no", "flight", "no", "yes"]
    assert rows["1"][-3:] == ["2026-12-04_10-00-00Z", "no", "no"]
    assert result.summary == "PX4 lists 5 logs (0.0 MB); 3 of no flight, 1 of them not here."
    assert result.next_actions[0].command == ("iii", "flight-data", "pull", "--px4-log", "4")
    assert [row["here"] for row in result.payload["logs"]] == [False, False, True, True, False]
    # Armed: refused like every listing.
    api = _NamedApi({"ok": False, "code": "PX4_LOG_DOWNLOAD_REFUSED",
                     "error": "PX4's logs are listed and downloaded only while the aircraft is disarmed"})
    monkeypatch.setattr(fdc, "_api", lambda args: api)
    result = fdc.px4_logs(_args(tmp_path, limit=20), sleep=lambda s: None)
    assert result.outcome is Outcome.REJECTED and "only while the aircraft is disarmed" in result.summary


def test_the_host_helper_lists_hashes_and_notes_px4_only_logs(tmp_path):
    pytest.importorskip("yaml")
    root = tmp_path / "flight-data"
    only = root / "real" / "px4-only"
    only.mkdir(parents=True)
    (only / "2026-12-04_14-06-04Z.ulg").write_bytes(LOG_A)
    (only / "2026-12-04_14-38-54Z.ulg").write_bytes(LOG_B)
    (only / "2026-12-04_14-50-10Z.ulg.part").write_bytes(b"x")
    args = _args(tmp_path, remote=False, dest=str(root))
    listed = {f.path: f for f in fdc.read_flights(args)[0]}
    flight = listed["real/px4-only"]
    assert flight.px4_only and flight.pseudo and flight.partial and not flight.pulled
    assert dict(flight.files) == {"2026-12-04_14-06-04Z.ulg": len(LOG_A), "2026-12-04_14-38-54Z.ulg": len(LOG_B)}
    assert fdc.host_hashes(args, flight, ["2026-12-04_14-06-04Z.ulg", "../../etc/passwd"]) == {
        "2026-12-04_14-06-04Z.ulg": hashlib.sha256(LOG_A).hexdigest()}

    reply = fdc.mark_px4_only_on_host(args, flight, [("2026-12-04_14-06-04Z.ulg", len(LOG_A)),
                                                     ("2026-12-04_14-38-54Z.ulg", 1)])
    assert reply == {"marked": ["2026-12-04_14-06-04Z.ulg"],
                     "refused": [["2026-12-04_14-38-54Z.ulg", "it changed on the host since the copy here"]]}
    reply = fdc.mark_px4_only_on_host(args, flight, [("2026-12-04_14-38-54Z.ulg", len(LOG_B))])
    assert reply["marked"] == ["2026-12-04_14-38-54Z.ulg"]
    marker = json.loads((only / ".pulled.json").read_text())
    assert marker["files"] == [["2026-12-04_14-06-04Z.ulg", len(LOG_A)], ["2026-12-04_14-38-54Z.ulg", len(LOG_B)]]
    flight = {f.path: f for f in fdc.read_flights(args)[0]}["real/px4-only"]
    assert flight.pulled and set(flight.marked) == set(flight.files)
    assert ".pulled.json" not in dict(flight.files)

    # The daemon's retention reads the same note, one log at a time.
    retention = pytest.importorskip("iii_drone_supervision.flight_data.retention")
    assert retention.px4_only_log_pulled(root / "real", only / "2026-12-04_14-06-04Z.ulg")
    (only / "2026-12-04_14-06-04Z.ulg").write_bytes(LOG_A + b"more")  # changed since
    assert not retention.px4_only_log_pulled(root / "real", only / "2026-12-04_14-06-04Z.ulg")
    assert retention.px4_only_log_pulled(root / "real", only / "2026-12-04_14-38-54Z.ulg")
    # A new note keeps the other logs' notes but drops the changed one.
    (only / "2026-12-04_15-00-00Z.ulg").write_bytes(LOG_C)
    flight = {f.path: f for f in fdc.read_flights(args)[0]}["real/px4-only"]
    fdc.mark_px4_only_on_host(args, flight, [("2026-12-04_15-00-00Z.ulg", len(LOG_C))])
    marker = json.loads((only / ".pulled.json").read_text())
    assert marker["files"] == [["2026-12-04_14-38-54Z.ulg", len(LOG_B)], ["2026-12-04_15-00-00Z.ulg", len(LOG_C)]]
    assert fdc.mark_px4_only_on_host(args, Flight(path="real/2026-12-04", open=False, files=(), size=0,
                                                  partial=False), [("x.ulg", 1)])["marked"] == []


def test_the_help_names_the_px4_log_options():
    import argparse as _argparse
    parser = _argparse.ArgumentParser()
    fdc.initialize(parser)
    args = parser.parse_args(["pull", "--px4-log", "latest-flown", "--px4-log", "12"])
    assert args.px4_log == ["latest-flown", "12"] and args.px4_log_tolerance == 60.0
    assert parser.parse_args(["px4-logs"]).limit == 20


def test_a_cancelled_mission_start_is_an_instant():
    note = fdc.event_note({"event": "mission_start_cancelled", "mission_id": "reach-charge-leave-experimental",
                           "elapsed_s": 0.6, "px4_nav_state": 2, "px4_mode": "Position"})
    assert note == ("mission", "start of reach-charge-leave-experimental cancelled: PX4 left the mission mode "
                               "after 0.6 s of the hold (now Position); no mission started")


# -- the operator's cut, power-off and clock offsets ---------------------------------------


class _CutApi(_Api):
    def __init__(self, cut_reply=None, after=None, **kwargs):
        super().__init__(**kwargs)
        self.cuts = []
        self.cut_reply = cut_reply or {"ok": True, "result": {"closed": OPEN_FLOWN.id, "opened": "2026-12-02_14-00-00Z"}}
        self.after = after

    def flight_data_cut(self, note=None):
        self.cuts.append(note)
        return self.cut_reply


OPEN_FLOWN = _flight("2026-12-02_13-00-00Z", flown=True, ended=False, open_=True, px4=())


def test_cut_asks_the_daemon_and_reports_both_flights(monkeypatch, tmp_path):
    api = _CutApi()
    monkeypatch.setattr(fdc, "_api", lambda args: api)
    result = fdc.cut(_args(tmp_path, note="battery swap"))
    assert api.cuts == ["battery swap"]
    assert result.outcome is Outcome.SUCCESS and result.payload["closed"] == OPEN_FLOWN.id
    assert "flight 2026-12-02_14-00-00Z is open" in result.payload["display"]
    refused = _CutApi({"ok": False, "code": "FLIGHT_CUT_REFUSED", "error": "the aircraft is armed: disarm first"})
    monkeypatch.setattr(fdc, "_api", lambda args: refused)
    result = fdc.cut(_args(tmp_path))
    assert result.outcome is Outcome.REJECTED and result.code == "FLIGHT_CUT_REFUSED"
    assert "armed" in result.summary


def test_pull_latest_cuts_the_open_flown_flight_when_asked(monkeypatch, tmp_path):
    closed = _flight(OPEN_FLOWN.id)
    reads = [[EARLY, OPEN_FLOWN], [EARLY, closed]]
    api = _CutApi()
    _fake_host(monkeypatch, [], api)
    monkeypatch.setattr(fdc, "read_flights", lambda args: (reads.pop(0) if len(reads) > 1 else reads[0], NOW))
    fdc.pull(_args(tmp_path, latest=True, cut=True), sleep=lambda s: None)
    assert api.cuts == ["iii flight-data pull --latest"]
    # The operator at a terminal says no: nothing is cut, the open flight is named.
    api = _CutApi()
    _fake_host(monkeypatch, [EARLY, OPEN_FLOWN], api)
    result = fdc.pull(_args(tmp_path, latest=True, _iii_answer=False), sleep=lambda s: None)
    assert api.cuts == [] and any(f.code == "III_FLIGHT_DATA_OPEN_FLIGHT" for f in result.findings)
    # A script (no terminal, no --cut) is never asked; --no-cut never cuts.
    result = fdc.pull(_args(tmp_path, latest=True), sleep=lambda s: None)
    assert api.cuts == [] and any(f.code == "III_FLIGHT_DATA_OPEN_FLIGHT" for f in result.findings)
    fdc.pull(_args(tmp_path, latest=True, no_cut=True, _iii_answer=True), sleep=lambda s: None)
    assert api.cuts == []
    # A not flown open flight needs no cut for --latest.
    _fake_host(monkeypatch, [EARLY, OPEN], api)
    fdc.pull(_args(tmp_path, latest=True, cut=True), sleep=lambda s: None)
    assert api.cuts == []


def test_a_not_flown_flight_ended_by_power_off_is_ok_and_a_repaired_cut_off_still_warns(tmp_path):
    flight = _complete_flight(tmp_path, "2026-12-02_10-00-00Z", cut_off=True)
    here = tmp_path / flight.path
    power_off = Flight(path=flight.path, open=False, files=flight.files, size=flight.size, partial=False,
                       meta={**flight.meta, "cut_off_kind": "ended_by_power_off", "takeoffs": 0, "flown": False})
    assert power_off.state == "ended by power-off"
    ok, text = fdc.rosbag_report(power_off, here, None)
    assert ok and "ended by power-off" in text, text
    repaired = Flight(path=flight.path, open=False, files=flight.files, size=flight.size, partial=False,
                      meta={**flight.meta, "cut_off_kind": "cut_off", "cut_off_repaired": True})
    assert repaired.state == "cut off (repaired)"
    ok, text = fdc.rosbag_report(repaired, here, None)
    assert not ok and "cut off (repaired)" in text


def test_a_bag_recorded_before_a_clock_step_is_placed_by_its_offset(tmp_path):
    flight = _complete_flight(tmp_path, "2026-12-02_10-00-00Z")
    here = tmp_path / flight.path
    # The recording split at the step: rosbag on the stale clock (60 days behind), rosbag_2 after it.
    stale = 60 * 86400.0
    (here / "rosbag").rename(here / "rosbag_2")
    _bag(here / "rosbag", start_s=parse_start(flight) + 1 - stale, duration_s=30, topics=["/tf"])
    meta = {**flight.meta, "clock_corrected_seconds": stale, "rosbag": {"clock_offsets": {"rosbag": stale}}}
    stepped = Flight(path=flight.path, open=False, files=flight.files, size=flight.size, partial=False, meta=meta)
    ok, text = fdc.rosbag_report(stepped, here, None)
    assert ok, text
    assert "re-dated by its clock offset" in text and "restarted" not in text


def test_a_quiet_journal_is_no_missing_copy(tmp_path):
    """A short flight (an operator cut seconds after the previous) whose services logged nothing."""
    flight = _complete_flight(tmp_path, "2026-12-02_10-00-00Z")
    here = tmp_path / flight.path
    for path in (here / "logs" / "journal").iterdir():
        path.unlink()
    ok, text = fdc.logs_report(here)
    assert ok and "the services logged nothing" in text, text
    (here / "logs" / "journal").rmdir()
    ok, text = fdc.logs_report(here)
    assert not ok and "no journal copy" in text
