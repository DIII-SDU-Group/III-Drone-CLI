import argparse
import io

from iii import opti_track
from iii.result import Outcome
from iii.runtime_api_client import RuntimeApiError


class _Client:
    def __init__(self, states=(), responses=None, error=None):
        self.states = list(states)
        self.responses = responses or {}
        self.error = error
        self.commands = []

    def vehicle_status(self):
        if self.error:
            raise self.error
        state = self.states.pop(0) if len(self.states) > 1 else (self.states[0] if self.states else None)
        return {"external_vision": {"calibration": state}}

    def command(self, command_id, payload):
        if self.error:
            raise self.error
        self.commands.append(command_id)
        return self.responses.get(command_id, {"accepted": True, "result": {"relay": "calibration-1-100"}})


def _args(**values):
    defaults = {"host": "iii.local", "status": False, "cancel": False, "no_wait": False}
    return argparse.Namespace(**{**defaults, **values})


def _run(monkeypatch, client, **values):
    monkeypatch.setattr(opti_track, "_client", lambda args: client)
    monkeypatch.setattr(opti_track.time, "sleep", lambda seconds: None)
    return opti_track.calibrate(_args(**values))


COLLECTING = {"state": "collecting", "session_id": "calibration-1-100", "progress": 0.5, "elapsed_s": 12.0,
              "hint": "rotate about more axes: roll it left and right"}
SUCCEEDED = {"state": "succeeded", "session_id": "calibration-1-100", "progress": 1.0,
             "result_roll_deg": 0.5, "result_pitch_deg": -0.3, "result_yaw_deg": 89.6,
             "residual_deg": 1.1, "uncertainty_deg": 0.3, "persist_message": "saved"}


def test_start_follows_the_session_and_rings_the_bell_when_it_succeeds(monkeypatch):
    client = _Client([{"state": "idle"}, COLLECTING, SUCCEEDED])
    stream = io.StringIO()

    result = _run(monkeypatch, client, _iii_progress_stream=stream)

    assert client.commands == [opti_track.START]
    assert result.outcome == Outcome.SUCCESS
    assert result.code == "III_OPTI_TRACK_CALIBRATION_SUCCEEDED"
    assert "yaw 89.6 deg" in result.summary
    output = stream.getvalue()
    assert "50%" in output and "roll it left and right" in output
    assert output.endswith("\a")


def test_a_failed_session_is_a_failure_with_the_relay_message(monkeypatch):
    failed = {**COLLECTING, "state": "failed", "message": "timed out before the fit was good enough"}
    result = _run(monkeypatch, _Client([COLLECTING, failed]))
    assert result.outcome == Outcome.FAILED
    assert result.findings[0].message == "timed out before the fit was good enough"


def test_a_previous_session_is_not_taken_for_the_new_one(monkeypatch):
    old = {**SUCCEEDED, "session_id": "calibration-0-50"}
    new_failed = {**COLLECTING, "state": "failed", "message": "aircraft armed"}
    result = _run(monkeypatch, _Client([old, new_failed]))
    assert result.code == "III_OPTI_TRACK_CALIBRATION_FAILED"


def test_a_refused_start_is_a_rejection(monkeypatch):
    client = _Client(responses={opti_track.START: {
        "accepted": False, "message": "rejected", "rejection": {"message": "no OptiTrack pose of rigid body 10"}}})
    result = _run(monkeypatch, client)
    assert result.outcome == Outcome.REJECTED
    assert "no OptiTrack pose" in result.findings[0].message


def test_no_wait_returns_after_the_start(monkeypatch):
    client = _Client()
    result = _run(monkeypatch, client, no_wait=True)
    assert result.code == "III_OPTI_TRACK_CALIBRATION_STARTED"
    assert result.payload["session_id"] == "calibration-1-100"


def test_ctrl_c_cancels_the_running_session(monkeypatch):
    client = _Client([COLLECTING])
    monkeypatch.setattr(opti_track, "watch", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    result = _run(monkeypatch, client)
    assert client.commands == [opti_track.START, opti_track.CANCEL]
    assert result.outcome == Outcome.INTERRUPTED


def test_status_and_cancel(monkeypatch):
    applied = {"state": "succeeded", "message": "calibration complete",
               "applied_roll_deg": 0.5, "applied_pitch_deg": -0.3, "applied_yaw_deg": 89.6}
    status = _run(monkeypatch, _Client([applied]), status=True)
    assert status.code == "III_OPTI_TRACK_CALIBRATION_STATUS"
    assert "yaw 89.6 deg" in status.summary

    client = _Client()
    cancelled = _run(monkeypatch, client, cancel=True)
    assert client.commands == [opti_track.CANCEL]
    assert cancelled.code == "III_OPTI_TRACK_CALIBRATION_CANCELLED"


def test_outside_opti_track_and_unreachable_runtime(monkeypatch):
    missing = _run(monkeypatch, _Client([None]), status=True)
    assert missing.code == "III_OPTI_TRACK_CALIBRATION_UNAVAILABLE"

    unreachable = _run(monkeypatch, _Client(error=RuntimeApiError("connection refused")))
    assert unreachable.outcome == Outcome.FAILED
    assert "connection refused" in unreachable.findings[0].message


def test_dry_run_calls_nothing(monkeypatch):
    client = _Client()
    result = _run(monkeypatch, client, _iii_dry_run=True)
    assert client.commands == []
    assert result.code == "III_OPTI_TRACK_CALIBRATION_DRY_RUN"


def test_the_command_is_registered():
    from iii.__main__ import build_parser

    args = build_parser().parse_args(["opti-track", "calibrate", "--status", "--host", "10.0.0.5"])
    assert args.func is opti_track.calibrate
    assert args.status and args.host == "10.0.0.5"
