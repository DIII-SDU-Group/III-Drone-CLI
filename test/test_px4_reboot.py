"""`iii px4 reboot`: every refusal, --force, --restart-iii, the wait and its output."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest

from iii import px4_reboot
from iii.result import Outcome
from iii.runtime_api_client import RuntimeApiError

III = {"code": "III_RUNNING", "reason": "III's flight stack is running (2: a, b); a PX4 reboot drops its "
       "uXRCE-DDS link and III's PX4 modes",
       "resolve": "stop III first ('iii system stop'), or pass --restart-iii", "overridable": False}
UNKNOWN = {"code": "VEHICLE_STATE_UNKNOWN", "reason": "PX4 has not reported its armed state yet",
           "resolve": "wait, or pass --force", "overridable": True}
REFUSALS = {
    "VEHICLE_ARMED": "PX4 reports the aircraft armed",
    "VEHICLE_NOT_LANDED": "PX4 reports the aircraft not landed (in air)",
    "PX4_LINK_DOWN": "the Pi's PX4 link has no heartbeat from PX4",
    "MISSION_ACTIVE": "mission m1 is active",
    "CUSTOM_OPERATION_ACTIVE": "a custom operation is active",
    "PX4_LOG_DOWNLOADING": "PX4 log still downloading: a.ulg",
    "PX4_PARAMETER_BASELINE_APPLYING": "'iii px4 param-baseline' is writing PX4 parameters",
    "LIFECYCLE_BUSY": "the system daemon is running `start`",
    "PX4_REBOOT_RUNNING": "a flight controller reboot is already running (returning)",
}


class FakeApi:
    """The Runtime API's reboot endpoints and lifecycle commands."""

    def __init__(self, refusals=(), running=(), *, stages=("sending", "returning", "parameters", "done"),
                 final=None):
        self.refusals = list(refusals)
        self.running = list(running)
        self.stages = list(stages)
        self.final = final or {"state": "done", "id": 1, "seconds": 12.4, "heartbeat_after_seconds": 9.8,
                               "clock": {"source": "onboard computer", "detail": "PX4 is 0.4 s behind of UTC"}}
        self.calls = []
        self.commands = []
        self.command_replies = {}
        self.post_refusals = None

    def _blocking(self, refusals, force):
        return [item for item in refusals if not (force and item["overridable"])]

    def px4_reboot_state(self):
        self.calls.append("state")
        return {"allowed": not self.refusals, "refusals": list(self.refusals),
                "iii_running": list(self.running), "px4_reboot": {"state": "idle", "active": False}}

    def px4_reboot(self, *, force=False):
        self.calls.append(("reboot", force))
        refusals = self.post_refusals if self.post_refusals is not None else [
            item for item in self.refusals if item["code"] != "III_RUNNING" or self.running]
        remaining = self._blocking(refusals, force)
        if remaining:
            return {"accepted": False, "message": "; ".join(i["reason"] for i in remaining), "refusals": refusals}
        return {"accepted": True, "refusals": refusals, "px4_reboot": {"state": "sending", "id": 1, "active": True}}

    def px4_reboot_status(self):
        self.calls.append("status")
        if len(self.stages) > 1:
            return {"px4_reboot": {"state": self.stages.pop(0), "id": 1, "active": True}}
        return {"px4_reboot": dict(self.final)}

    def command(self, command_id, parameters):
        self.commands.append((command_id, parameters))
        if command_id == "runtime.stop":
            self.running = []
            self.refusals = [item for item in self.refusals if item["code"] != "III_RUNNING"]
        return self.command_replies.get(command_id, {"accepted": True, "result": {"daemon": {"success": True}}})


def _args(**overrides):
    values = {"host": "iii.local", "force": False, "restart_iii": False, "timeout": 30.0,
              "_iii_dry_run": False, "_iii_progress_stream": io.StringIO()}
    return SimpleNamespace(**{**values, **overrides})


@pytest.fixture
def api(monkeypatch):
    holder = {"api": FakeApi()}
    monkeypatch.setattr(px4_reboot, "_api", lambda args, timeout: holder["api"])
    return holder


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _run(args):
    clock = Clock()
    return px4_reboot.reboot(args, clock=clock, sleep=clock.sleep)


@pytest.mark.parametrize("code, reason", sorted(REFUSALS.items()))
def test_every_refusal_exits_rejected_with_its_reason_and_how_to_resolve_it(api, code, reason):
    api["api"] = FakeApi([{"code": code, "reason": reason, "resolve": "do this first", "overridable": False}])
    result = _run(_args(force=True, restart_iii=True))
    assert result.outcome is Outcome.REJECTED and result.outcome.exit_code == 20
    assert result.code == "III_PX4_REBOOT_REFUSED"
    assert reason in result.summary
    assert result.findings[0].message == f"{reason}. To resolve: do this first"
    assert result.payload["blocking"] == [code]
    assert all(call == "state" for call in api["api"].calls)
    assert api["api"].commands == []


def test_iii_running_refuses_and_names_restart_iii(api):
    api["api"] = FakeApi([III], running=["a", "b"])
    result = _run(_args())
    assert result.outcome is Outcome.REJECTED
    assert "--restart-iii" in result.findings[0].message
    commands = [action.command for action in result.next_actions]
    assert ("iii", "px4", "reboot", "--host", "iii.local", "--restart-iii") in commands
    assert ("iii", "system", "stop") in commands
    assert api["api"].commands == []


def test_force_proceeds_only_past_an_unread_vehicle_state(api):
    api["api"] = FakeApi([UNKNOWN])
    refused = _run(_args())
    assert refused.outcome is Outcome.REJECTED
    assert ("iii", "px4", "reboot", "--host", "iii.local", "--force") in [a.command for a in refused.next_actions]

    api["api"] = FakeApi([UNKNOWN])
    forced = _run(_args(force=True))
    assert forced.outcome is Outcome.WARNING and forced.code == "III_PX4_REBOOTED"
    assert ("reboot", True) in api["api"].calls
    assert any(f.code == "III_PX4_REBOOT_FORCED" for f in forced.findings)

    api["api"] = FakeApi([{**UNKNOWN, "code": "VEHICLE_ARMED", "overridable": False}])
    assert _run(_args(force=True)).outcome is Outcome.REJECTED


def test_a_clean_reboot_waits_for_px4_and_reports_how_long_it_took(api):
    args = _args()
    result = _run(args)
    assert result.outcome is Outcome.SUCCESS and result.code == "III_PX4_REBOOTED"
    assert "heartbeat after 9.8 s, parameters readable after 12.4 s" in result.summary
    assert result.payload["reboot"]["state"] == "done"
    assert any(f.code == "III_PX4_REBOOT_CLOCK" and "onboard computer" in f.message for f in result.findings)
    output = args._iii_progress_stream.getvalue()
    assert "Rebooting the flight controller through iii.local." in output
    assert "waiting for its heartbeat ..." in output
    assert "waiting for its parameters ..." in output
    assert "PX4 is back: heartbeat after 9.8 s, parameters after 12.4 s." in output
    assert api["api"].commands == []


def test_restart_iii_stops_reboots_and_starts_again(api):
    api["api"] = FakeApi([III], running=["a", "b"])
    args = _args(restart_iii=True)
    result = _run(args)
    assert result.outcome is Outcome.SUCCESS
    assert [command for command, _ in api["api"].commands] == ["runtime.stop", "runtime.start"]
    assert api["api"].commands[0][1]["reason"] == "iii px4 reboot --restart-iii"
    assert "started again" in result.summary and result.payload["iii_restarted"] is True
    output = args._iii_progress_stream.getvalue()
    assert output.index("Stopping III") < output.index("PX4 is back") < output.index("Starting III")


def test_restart_iii_reports_a_start_that_fails_after_the_reboot(api):
    api["api"] = FakeApi([III], running=["a"])
    api["api"].command_replies["runtime.start"] = {"accepted": False, "message": "PX4 parameters differ"}
    result = _run(_args(restart_iii=True))
    assert result.outcome is Outcome.PARTIAL and result.code == "III_PX4_REBOOT_III_START_FAILED"
    assert "PX4 parameters differ" in result.findings[-1].message
    assert ("iii", "system", "start") in [a.command for a in result.next_actions]


def test_restart_iii_starts_iii_again_when_the_pi_refuses_after_the_stop(api):
    api["api"] = FakeApi([III], running=["a"])
    api["api"].post_refusals = [{"code": "MISSION_ACTIVE", "reason": "mission m1 is active", "resolve": None,
                                 "overridable": False}]
    result = _run(_args(restart_iii=True))
    assert result.outcome is Outcome.REJECTED
    assert [command for command, _ in api["api"].commands] == ["runtime.stop", "runtime.start"]
    assert "started again" in result.findings[-1].message


def test_restart_iii_starts_iii_again_when_px4_refuses_and_its_link_never_drops(api):
    api["api"] = FakeApi([III], running=["a"], final={
        "state": "failed", "id": 1, "link_dropped_after_seconds": None,
        "error": "PX4 did not take the reboot: COMMAND_DENIED"})
    result = _run(_args(restart_iii=True))
    assert result.outcome is Outcome.FAILED and result.code == "III_PX4_REBOOT_FAILED"
    assert [command for command, _ in api["api"].commands] == ["runtime.stop", "runtime.start"]
    assert result.payload["iii_restarted"] is True
    assert "never dropped, so III was started again" in result.findings[-1].message


def test_restart_iii_leaves_iii_stopped_when_px4_went_away_and_did_not_return(api):
    api["api"] = FakeApi([III], running=["a"], final={
        "state": "failed", "id": 1, "link_dropped_after_seconds": 1.2,
        "error": "PX4's heartbeat did not return within 120 s"})
    result = _run(_args(restart_iii=True))
    assert result.outcome is Outcome.FAILED
    assert [command for command, _ in api["api"].commands] == ["runtime.stop"]
    assert "stays stopped" in result.findings[-1].message


def test_a_stop_that_fails_reboots_nothing(api):
    api["api"] = FakeApi([III], running=["a"])
    api["api"].command_replies["runtime.stop"] = {"accepted": False, "message": "vehicle is armed"}
    result = _run(_args(restart_iii=True))
    assert result.outcome is Outcome.FAILED and result.code == "III_PX4_REBOOT_III_STOP_FAILED"
    assert not any(isinstance(call, tuple) for call in api["api"].calls)


def test_a_px4_that_does_not_come_back_fails(api):
    api["api"] = FakeApi(final={"state": "failed", "id": 1, "error": "PX4's heartbeat did not return within 120 s"})
    result = _run(_args())
    assert result.outcome is Outcome.FAILED and result.code == "III_PX4_REBOOT_FAILED"
    assert "heartbeat did not return" in result.summary


def test_the_wait_has_a_timeout(api):
    api["api"] = FakeApi(stages=["returning"] * 1000)
    result = _run(_args(timeout=5.0))
    assert result.outcome is Outcome.FAILED
    assert "within 5 s" in result.summary


def test_dry_run_sends_nothing(api):
    api["api"] = FakeApi([III], running=["a"])
    result = _run(_args(_iii_dry_run=True, restart_iii=True))
    assert result.outcome is Outcome.SUCCESS and result.code == "III_PX4_REBOOT_PLAN"
    assert result.payload["steps"] == ["stop III", "reboot the flight controller", "wait for PX4", "start III"]
    assert api["api"].calls == ["state"] and api["api"].commands == []


def test_an_unreachable_pi_fails_and_says_where_the_reboot_goes(monkeypatch):
    class Down:
        def px4_reboot_state(self):
            raise RuntimeApiError("Runtime API unavailable at http://iii.local:8765: timed out")

    monkeypatch.setattr(px4_reboot, "_api", lambda args, timeout: Down())
    result = _run(_args())
    assert result.outcome is Outcome.FAILED and result.code == "III_PX4_REBOOT_UNAVAILABLE"
    assert "system daemon" in result.findings[0].message


def test_the_command_is_registered_with_its_options():
    import argparse

    from iii import px4

    parser = argparse.ArgumentParser()
    px4.initialize(parser)
    args = parser.parse_args(["reboot", "--host", "10.0.0.5", "--force", "--restart-iii", "--timeout", "60"])
    assert args.func is px4_reboot.reboot
    assert (args.host, args.force, args.restart_iii, args.timeout) == ("10.0.0.5", True, True, 60.0)
    assert args._iii_direct_mutation is True
