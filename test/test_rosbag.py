import json

from iii.__main__ import main
from iii import rosbag
from iii.result import Outcome


class _Writer:
    def __init__(self):
        self.value = ""

    def write(self, value):
        self.value += value

    def flush(self):
        pass


NOW = 1796131500.0  # 2026-12-01 13:25:00 UTC

RECORDING = {
    "recording": True, "segment": "opti-track-hover",
    "recording_id": "2026-12-01/opti-track-hover/2026-12-01_13-22-00Z",
    "output_dir": "/home/iii/ws/flight-data/opti_track/rosbags/2026-12-01/opti-track-hover/2026-12-01_13-22-00Z",
    "artifact_root": "/home/iii/ws/flight-data/opti_track/rosbags", "pid": 4242,
    "started_at": "2026-12-01T13:22:00Z", "start_reason": "mission_started",
    "flight_id": "2026-12-01_13-21-30Z", "airborne": True, "mission_active": True,
    "mission_id": "opti-track-hover", "custom_operation_active": False,
    "topics": ["/a", "/b", "/c"], "size_bytes": 12_300_000, "free_space_bytes": 25_300_000_000,
    "error": "", "message": "",
}

IDLE = {**RECORDING, "recording": False, "segment": "", "recording_id": "", "started_at": "",
        "start_reason": "", "airborne": False, "mission_active": False, "mission_id": "",
        "topics": [], "size_bytes": 0}


def test_status_shows_segment_age_reason_and_flight(monkeypatch):
    monkeypatch.setattr(rosbag, "query_status", lambda args: {"available": True, "status": RECORDING})
    result = rosbag.status(None, clock=lambda: NOW)
    assert result.outcome is Outcome.SUCCESS
    assert result.summary == "Recording segment opti-track-hover for 3 min 0 s."
    display = result.payload["display"]
    assert "recording segment opti-track-hover (started by mission started)" in display
    assert "2026-12-01/opti-track-hover/2026-12-01_13-22-00Z" in display
    assert "Flight:     2026-12-01_13-21-30Z" in display
    assert "airborne; mission opti-track-hover; no custom operation" in display
    assert "Topics:     3" in display and "12.3 MB; 25.3 GB free" in display


def test_status_idle_and_recorder_error(monkeypatch):
    monkeypatch.setattr(rosbag, "query_status",
                        lambda args: {"available": True, "status": {**IDLE, "error": "ros2 bag exited (status 1)"}})
    result = rosbag.status(None, clock=lambda: NOW)
    assert result.outcome is Outcome.WARNING
    assert result.summary == "Not recording: on the ground; no mission; no custom operation."
    assert "ros2 bag exited" in result.findings[0].message


def test_status_without_recorder_fails(monkeypatch):
    monkeypatch.setattr(rosbag, "query_status",
                        lambda args: {"available": False, "detail": "/mission/rosbag_recorder/recording_status is not offered"})
    result = rosbag.status(None)
    assert result.outcome is Outcome.FAILED
    assert result.code == "III_ROSBAG_RECORDER_UNAVAILABLE"


def test_start_and_stop_are_gone():
    for action in ("start", "stop"):
        stdout = _Writer()
        assert main(["rosbag", action, "--json"], stdout=stdout) == 64
        assert json.loads(stdout.value)["outcome"] == "usage_error"
