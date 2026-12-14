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
             "residual_deg": 1.1, "uncertainty_deg": 0.3, "persisted": True,
             "persist_message": "saved to /cal/calibration.yaml; the relay is forwarding with roll 0.50, "
                                "pitch -0.30, yaw 89.60 deg from /cal/calibration.yaml"}


def test_start_follows_the_session_and_rings_the_bell_when_it_succeeds(monkeypatch):
    client = _Client([{"state": "idle"}, COLLECTING, SUCCEEDED])
    stream = io.StringIO()

    result = _run(monkeypatch, client, _iii_progress_stream=stream)

    assert client.commands == [opti_track.START]
    assert result.outcome == Outcome.SUCCESS
    assert result.code == "III_OPTI_TRACK_CALIBRATION_SUCCEEDED"
    assert "yaw 89.6 deg" in result.summary
    assert "saved to /cal/calibration.yaml; the relay is forwarding" in result.summary
    output = stream.getvalue()
    assert "50%" in output and "roll it left and right" in output
    assert output.endswith("\a")


def test_a_success_is_reported_once_it_is_saved(monkeypatch):
    saving = {**SUCCEEDED, "persisted": None, "persist_message": "saving the calibration"}
    client = _Client([COLLECTING, saving, saving, SUCCEEDED])
    result = _run(monkeypatch, client)
    assert result.code == "III_OPTI_TRACK_CALIBRATION_SUCCEEDED"
    assert client.states == [SUCCEEDED]  # it waited through both "saving" answers

    unsaved = {**SUCCEEDED, "persisted": False,
               "persist_message": "the calibration was not saved: the pose relay reads /a, but the runtime would write /b"}
    result = _run(monkeypatch, _Client([COLLECTING, unsaved]))
    assert result.outcome == Outcome.FAILED
    assert result.code == "III_OPTI_TRACK_CALIBRATION_NOT_SAVED"
    assert "the runtime would write /b" in result.summary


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
    applied = {"state": "succeeded", "message": "calibration complete", "calibrated": True,
               "calibration_file": "/cal/calibration.yaml", "calibration_source": "calibration",
               "calibrated_at": "2026-12-09T12:00:00+00:00",
               "applied_roll_deg": 0.5, "applied_pitch_deg": -0.3, "applied_yaw_deg": 89.6}
    status = _run(monkeypatch, _Client([applied]), status=True)
    assert status.code == "III_OPTI_TRACK_CALIBRATION_STATUS"
    assert ("The relay forwards to PX4 with roll 0.5, pitch -0.3, yaw 89.6 deg from /cal/calibration.yaml "
            "(calibration, 2026-12-09T12:00:00+00:00).") in status.summary

    uncalibrated = {"state": "idle", "message": "no calibration has run", "calibrated": False,
                    "calibration_message": "no calibration file at /cal/calibration.yaml"}
    status = _run(monkeypatch, _Client([uncalibrated]), status=True)
    assert ("The relay forwards NOTHING to PX4: not calibrated: no calibration file at /cal/calibration.yaml."
            in status.summary)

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


def _import(monkeypatch, client, **values):
    monkeypatch.setattr(opti_track, "_client", lambda args: client)
    return opti_track.import_calibration(argparse.Namespace(host="iii.local", **values))


def test_the_import_reports_what_the_runtime_did(monkeypatch):
    done = {"accepted": True, "message": "imported roll 1.10, pitch -0.20, yaw 88.47 deg for rigid body 10",
            "result": {"import": {"calibration_file": "/cal/calibration.yaml"}}}
    client = _Client(responses={opti_track.IMPORT: done})
    result = _import(monkeypatch, client)
    assert client.commands == [opti_track.IMPORT]
    assert result.outcome == Outcome.SUCCESS and result.code == "III_OPTI_TRACK_IMPORT_DONE"
    assert result.command == "iii opti-track import-calibration"
    assert "yaw 88.47 deg" in result.summary
    assert result.payload["import"]["calibration_file"] == "/cal/calibration.yaml"

    zero = {"accepted": False, "message": "rejected", "rejection": {
        "message": "nothing imported: the legacy alignment in /x is zero, so the aircraft was never calibrated; "
                   "calibration needed: iii opti-track calibrate", "details": {"roll_deg": 0.0}}}
    result = _import(monkeypatch, _Client(responses={opti_track.IMPORT: zero}))
    assert result.outcome == Outcome.REJECTED and result.code == "III_OPTI_TRACK_IMPORT_REFUSED"
    assert "calibration needed" in result.findings[0].message

    dry = _Client()
    assert _import(monkeypatch, dry, _iii_dry_run=True).code == "III_OPTI_TRACK_IMPORT_DRY_RUN"
    assert dry.commands == []


def test_the_import_command_is_registered():
    from iii.__main__ import build_parser

    args = build_parser().parse_args(["opti-track", "import-calibration", "--host", "10.42.0.15"])
    assert args.func is opti_track.import_calibration
    assert args.host == "10.42.0.15"
