"""The gate that protects provisioning and deployment restarts."""

from __future__ import annotations

import json
import os
import socketserver
import subprocess
import sys
import threading

import pytest

from iii import vehicle_gate
from iii.runtime_api_client import RuntimeApiError
from iii.vehicle_gate import CableHold
from iii.vehicle_gate import evaluate as real_evaluate

SAFE = {"armed": False, "in_air": False, "source_availability": "available", "freshness": "fresh"}
HOLD_REASON = (
    "Cable hold: the gripper reports CLOSED (latched): the aircraft may be hanging on the cable; nothing that "
    "restarts or reboots onboard software runs now, and --force does not override this"
)


def _described(*, held=False, known_open=False, label="unknown", reason=None, available=True):
    return {
        "code": "III_CABLE_HOLD", "held": held, "reason": reason if reason is not None else (HOLD_REASON if held else None),
        "resolve": "leave the cable first" if held else None, "gripper_known_open": known_open,
        "gripper_closed": held, "max_gripper_status_age_s": 2.5, "available": available,
        "inputs": {"gripper_status": None, "gripper_status_label": label, "gripper_status_age_s": 0.4,
                   "on_cable": None, "active_mission_mode": None},
        "source": "runtime_api",
    }


# What the last _gate() asked: the Runtime API and the daemon probe.
CALLS: dict = {}
CLEAR_OPEN = _described(known_open=True, label="open")
CLEAR_UNKNOWN = _described()
HELD = _described(held=True, label="closed")


def _gate(
    monkeypatch, *, profile, vehicle=None, api_error=None, ssh_error=None, force=False, hold=CLEAR_OPEN,
    hold_error=None, daemon=None, downloading=False,
):
    monkeypatch.setattr(
        vehicle_gate, "provisioned_profile", lambda target, **_kwargs: (profile, ssh_error)
    )
    calls = {"vehicle": 0, "hold": 0, "daemon": []}

    class Client:
        def __init__(self, **_kwargs):
            pass

        def vehicle_status(self):
            calls["vehicle"] += 1
            if api_error is not None:
                raise RuntimeApiError(api_error)
            return vehicle

        def cable_hold(self):
            calls["hold"] += 1
            if api_error is not None or hold_error is not None:
                raise RuntimeApiError(api_error or hold_error)
            return hold

        def flight_data_status(self):
            return {"px4_log": {"blocking": True, "file": "a.ulg", "progress": 0.4}} if downloading else {}

    def daemon_hold(target, *, ssh_options=(), profile=None):
        calls["daemon"].append((target, profile))
        if daemon is None:
            return CableHold(False, source="system_daemon", detail="the system daemon is not running; "
                             "the gripper status topic: no gripper status within 4 s")
        return daemon

    monkeypatch.setattr(vehicle_gate, "RuntimeApiClient", Client)
    monkeypatch.setattr(vehicle_gate, "daemon_cable_hold", daemon_hold)
    gate = real_evaluate("pi.local", "iii", force=force)
    CALLS.clear()
    CALLS.update(calls)
    return gate


# -- profiles and the vehicle ---------------------------------------------------------------


def test_an_unprovisioned_pi_passes_without_reading_anything(monkeypatch):
    gate = _gate(monkeypatch, profile="")
    assert gate.allowed and CALLS["hold"] == 0 and CALLS["daemon"] == []


def test_hil_reads_the_hold_and_passes_when_clear_or_unreadable(monkeypatch):
    assert _gate(monkeypatch, profile="hil", hold=CLEAR_UNKNOWN).allowed
    unreadable = _gate(monkeypatch, profile="hil", hold_error="connection refused")
    assert unreadable.allowed and "could not be read" in unreadable.reason
    assert CALLS["daemon"] == [("iii@pi.local", "hil")]
    held = _gate(monkeypatch, profile="hil", hold=HELD, force=True)
    assert not held.allowed and held.code == vehicle_gate.CABLE_HOLD and not held.overridable


@pytest.mark.parametrize("profile", ["real", "opti_track"])
def test_aircraft_profiles_need_a_disarmed_landed_vehicle(monkeypatch, profile):
    allowed = _gate(monkeypatch, profile=profile, vehicle=SAFE)
    assert allowed.allowed and allowed.reason == "the aircraft is disarmed and landed and not on the cable"
    armed = _gate(monkeypatch, profile=profile, vehicle={**SAFE, "armed": True})
    assert not armed.allowed and armed.reason == "vehicle is armed"
    flying = _gate(monkeypatch, profile=profile, vehicle={**SAFE, "in_air": True})
    assert not flying.allowed and flying.reason == "vehicle is in flight"
    for unsafe in ({**SAFE, "armed": True}, {**SAFE, "in_air": True}):
        assert not _gate(monkeypatch, profile=profile, vehicle=unsafe, force=True).allowed


# -- the cable hold ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile", ["real", "opti_track", "hil", "bench"])
@pytest.mark.parametrize("force", [False, True])
def test_a_held_aircraft_is_never_restarted(monkeypatch, profile, force):
    gate = _gate(monkeypatch, profile=profile, vehicle=SAFE, hold=HELD, force=force)
    assert not gate.allowed and not gate.forced
    assert gate.code == vehicle_gate.CABLE_HOLD and gate.overridable is False
    assert gate.reason == HOLD_REASON
    assert gate.as_dict()["cable_hold"]["held"] is True and gate.as_dict()["overridable"] is False


@pytest.mark.parametrize("force", [False, True])
def test_a_hold_is_refused_even_when_the_vehicle_state_is_unreadable(monkeypatch, force):
    # The Runtime API is down: the daemon reports the hold over SSH.
    daemon = CableHold(True, held=True, reason=HOLD_REASON, source="system_daemon")
    gate = _gate(monkeypatch, profile="real", api_error="connection refused", daemon=daemon, force=force)
    assert not gate.allowed and gate.code == vehicle_gate.CABLE_HOLD


@pytest.mark.parametrize("profile", ["real", "opti_track"])
@pytest.mark.parametrize("force", [False, True])
def test_an_unreadable_hold_is_refused_even_forced(monkeypatch, profile, force):
    gate = _gate(monkeypatch, profile=profile, vehicle=SAFE, hold_error="HTTP 404", force=force)
    assert not gate.allowed and gate.code == vehicle_gate.CABLE_HOLD_UNREADABLE and not gate.overridable
    assert "HTTP 404" in gate.reason and "system daemon is not running" in gate.reason
    assert CALLS["daemon"] == [("iii@pi.local", profile)]


def test_the_daemon_stands_in_for_a_runtime_api_that_cannot_report_the_hold(monkeypatch):
    daemon = CableHold(True, gripper_known_open=True, source="system_daemon")
    gate = _gate(monkeypatch, profile="real", vehicle=SAFE, hold_error="HTTP 404", daemon=daemon)
    assert gate.allowed and gate.cable_hold.source == "system_daemon"


# -- --force -----------------------------------------------------------------------------------


def test_force_overrides_an_unreadable_vehicle_only_while_the_gripper_is_known_open(monkeypatch):
    unreadable = {"api_error": "connection refused"}
    # Runtime API down, the daemon reports the gripper OPEN in a fresh frame.
    daemon_open = CableHold(True, gripper_known_open=True, source="system_daemon")
    blocked = _gate(monkeypatch, profile="real", daemon=daemon_open, **unreadable)
    assert not blocked.allowed and "could not be read" in blocked.reason and blocked.overridable
    forced = _gate(monkeypatch, profile="real", force=True, daemon=daemon_open, **unreadable)
    assert forced.allowed and forced.forced and "overridden by --force" in forced.reason

    # The gripper is not known open: --force does not help.
    daemon_unknown = CableHold(True, source="system_daemon", status=CLEAR_UNKNOWN)
    for force in (False, True):
        refused = _gate(monkeypatch, profile="real", force=force, daemon=daemon_unknown, **unreadable)
        assert not refused.allowed and not refused.overridable
        assert "only while the gripper reports OPEN" in refused.reason and "its status is unknown" in refused.reason

    # Neither the Runtime API nor the daemon can report the gripper.
    refused = _gate(monkeypatch, profile="real", force=True, **unreadable)
    assert not refused.allowed and refused.code == vehicle_gate.CABLE_HOLD_UNREADABLE


def test_force_on_a_stale_vehicle_needs_the_gripper_open_too(monkeypatch):
    stale = {**SAFE, "freshness": "stale"}
    assert not _gate(monkeypatch, profile="real", vehicle=stale).allowed
    assert _gate(monkeypatch, profile="real", vehicle=stale, force=True, hold=CLEAR_OPEN).forced
    refused = _gate(monkeypatch, profile="real", vehicle=stale, force=True, hold=CLEAR_UNKNOWN)
    assert not refused.allowed and "only while the gripper reports OPEN" in refused.reason


def test_opti_track_runs_no_gripper_so_a_readable_clear_hold_lets_force_through(monkeypatch):
    stale = {**SAFE, "freshness": "stale"}
    forced = _gate(monkeypatch, profile="opti_track", vehicle=stale, force=True, hold=CLEAR_UNKNOWN)
    assert forced.allowed and forced.forced
    # Not when nothing can report the hold.
    refused = _gate(monkeypatch, profile="opti_track", api_error="down", force=True)
    assert not refused.allowed and refused.code == vehicle_gate.CABLE_HOLD_UNREADABLE


def test_force_cuts_a_px4_log_download_without_the_gripper_rule(monkeypatch):
    refused = _gate(monkeypatch, profile="real", vehicle=SAFE, hold=CLEAR_UNKNOWN, downloading=True)
    assert not refused.allowed and refused.reason.startswith("the PX4 log a.ulg is downloading")
    assert _gate(monkeypatch, profile="real", vehicle=SAFE, hold=CLEAR_UNKNOWN, downloading=True, force=True).forced


def test_an_unreachable_pi_blocks_unless_forced_with_the_gripper_known_open(monkeypatch):
    blocked = _gate(monkeypatch, profile=None, ssh_error="timed out")
    assert not blocked.allowed and CALLS["daemon"] == []
    assert _gate(monkeypatch, profile=None, ssh_error="timed out", force=True).forced
    unknown = _gate(monkeypatch, profile=None, ssh_error="timed out", force=True, hold=CLEAR_UNKNOWN)
    assert not unknown.allowed
    held = _gate(monkeypatch, profile=None, ssh_error="timed out", force=True, hold=HELD)
    assert not held.allowed and held.code == vehicle_gate.CABLE_HOLD
    nothing = _gate(monkeypatch, profile=None, ssh_error="timed out", force=True, hold_error="down")
    assert not nothing.allowed and nothing.code == vehicle_gate.CABLE_HOLD_UNREADABLE


def test_an_unknown_profile_is_treated_like_an_aircraft_with_a_gripper(monkeypatch):
    assert not _gate(monkeypatch, profile="bench", hold=CLEAR_OPEN).allowed
    assert _gate(monkeypatch, profile="bench", hold=CLEAR_OPEN, force=True).forced
    assert not _gate(monkeypatch, profile="bench", hold=CLEAR_UNKNOWN, force=True).allowed


# -- parsing the hold ---------------------------------------------------------------------------


def test_parsing_a_described_hold():
    held = vehicle_gate.parse_cable_hold(HELD, source="runtime_api")
    assert held.readable and held.held and held.reason == HOLD_REASON and held.resolve == "leave the cable first"
    clear = vehicle_gate.parse_cable_hold(CLEAR_OPEN, source="runtime_api")
    assert clear.readable and not clear.held and clear.gripper_known_open
    # A daemon whose inputs are down cannot report it; one whose reading failed holds.
    down = vehicle_gate.parse_cable_hold({**CLEAR_UNKNOWN, "available": False, "error": "inputs down"},
                                         source="system_daemon")
    assert not down.readable and "inputs down" in down.detail
    failed = vehicle_gate.parse_cable_hold({**HELD, "available": False}, source="system_daemon")
    assert failed.readable and failed.held
    for nothing in (None, {}, {"code": "x"}, "held"):
        assert not vehicle_gate.parse_cable_hold(nothing, source="runtime_api").readable
    # A reason alone is a hold, whatever held says.
    assert vehicle_gate.parse_cable_hold({"held": False, "reason": "Cable hold: x"}, source="runtime_api").held


@pytest.mark.parametrize("reading, readable, held, known_open", [
    ({"status": 1, "age_s": 0.3}, True, True, False),
    ({"status": 0, "age_s": 0.3}, True, False, True),
    ({"status": 0, "age_s": 2.6}, False, False, False),
    ({"status": 1, "age_s": 9.0}, False, False, False),
    ({"status": None, "error": "no gripper status within 4 s"}, False, False, False),
    ({"status": 7, "age_s": 0.1}, False, False, False),
    (None, False, False, False),
])
def test_the_gripper_topic_reading_counts_only_a_fresh_frame(reading, readable, held, known_open):
    hold = vehicle_gate.gripper_topic_hold(reading)
    assert (hold.readable, hold.held, hold.gripper_known_open) == (readable, held, known_open)
    if held:
        assert "--force does not override this" in hold.reason


# -- the daemon over SSH ------------------------------------------------------------------------


def _probe(monkeypatch, stdout="", stderr="", returncode=0, raises=None):
    seen = {}

    def run(command, **kwargs):
        seen["command"] = command
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    monkeypatch.setattr(vehicle_gate.subprocess, "run", run)
    hold = vehicle_gate.daemon_cable_hold("iii@pi.local", ssh_options=("-o", "HostName=10.0.0.2"), profile="real")
    SEEN.clear()
    SEEN.update(seen)
    return hold


SEEN: dict = {}


def test_the_daemon_probe_reads_the_daemons_hold(monkeypatch):
    hold = _probe(monkeypatch, json.dumps({"daemon": "up", "cable_hold": {**HELD, "source": "system_daemon"}}))
    assert hold.readable and hold.held and hold.source == "system_daemon"
    command = SEEN["command"]
    assert command[:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    assert command[5:8] == ["-o", "HostName=10.0.0.2", "iii@pi.local"]
    assert command[8].startswith("bash -lc ") and "setup_real.bash" in command[8] and "python3 -c" in command[8]


def test_the_daemon_probe_falls_back_to_the_gripper_topic(monkeypatch):
    absent_open = _probe(monkeypatch, json.dumps({"daemon": "absent", "gripper_topic": {"status": 0, "age_s": 0.2}}))
    assert absent_open.readable and absent_open.gripper_known_open and absent_open.source == "gripper_topic"
    old = _probe(monkeypatch, json.dumps({"daemon": "up", "cable_hold": None,
                                          "gripper_topic": {"status": 1, "age_s": 0.9}}))
    assert old.held and old.source == "gripper_topic"
    nothing = _probe(monkeypatch, json.dumps({"daemon": "absent",
                                              "gripper_topic": {"status": None, "error": "no gripper status within 4 s"}}))
    assert not nothing.readable
    assert "the system daemon is not running" in nothing.detail and "no gripper status" in nothing.detail
    error = _probe(monkeypatch, json.dumps({"daemon": "error", "error": "timed out"}))
    assert not error.readable and "did not answer (timed out)" in error.detail


def test_a_failed_ssh_probe_is_unreadable(monkeypatch):
    assert not _probe(monkeypatch, "", "Permission denied (publickey).", 255).readable
    assert "Permission denied" in _probe(monkeypatch, "", "Permission denied (publickey).", 255).detail
    assert not _probe(monkeypatch, "not json").readable
    assert not _probe(monkeypatch, raises=subprocess.TimeoutExpired("ssh", 45)).readable


class _Daemon(socketserver.StreamRequestHandler):
    reply: dict = {}

    def handle(self):
        request = json.loads(self.rfile.readline().decode("utf-8"))
        assert request["command"] == "runtime_status"
        self.wfile.write((json.dumps(self.reply) + "\n").encode("utf-8"))


def _run_probe(tmp_path, reply):
    socket_path = tmp_path / "daemon.sock"
    handler = type("Handler", (_Daemon,), {"reply": reply})
    server = socketserver.ThreadingUnixStreamServer(str(socket_path), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {**os.environ, "III_SYSTEM_DAEMON_SOCKET": str(socket_path), "PYTHONPATH": ""}
        completed = subprocess.run([sys.executable, "-I", "-c", vehicle_gate._DAEMON_HOLD_PROBE],
                                   capture_output=True, text=True, env=env, timeout=30)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1.0)
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_the_probe_script_asks_the_daemon_over_its_socket(tmp_path):
    reply = _run_probe(tmp_path, {"ok": True, "result": {"booted": True, "cable_hold": HELD}})
    assert reply == {"daemon": "up", "cable_hold": HELD}


def test_the_probe_script_reads_the_gripper_topic_when_the_daemon_cannot(tmp_path):
    reply = _run_probe(tmp_path, {"ok": True, "result": {"booted": True}})
    assert reply["daemon"] == "up" and reply["cable_hold"] is None
    # No ROS in an isolated interpreter (or no gripper publisher): unknown.
    assert reply["gripper_topic"]["status"] is None and reply["gripper_topic"]["error"]


def test_the_probe_script_without_a_daemon(tmp_path):
    env = {**os.environ, "III_SYSTEM_DAEMON_SOCKET": str(tmp_path / "absent.sock")}
    completed = subprocess.run([sys.executable, "-I", "-c", vehicle_gate._DAEMON_HOLD_PROBE],
                               capture_output=True, text=True, env=env, timeout=30)
    reply = json.loads(completed.stdout.strip().splitlines()[-1])
    assert reply["daemon"] == "absent" and reply["gripper_topic"]["status"] is None


# -- the rejection ------------------------------------------------------------------------------


def test_the_rejection_says_whether_force_applies():
    armed = vehicle_gate.rejection(
        "iii deploy dev",
        vehicle_gate.RestartGate(False, "real", "vehicle is armed"),
        target="iii@pi.local",
    )
    assert "--force does not override" in armed.findings[0].message
    unknown = vehicle_gate.rejection(
        "iii host provision",
        vehicle_gate.RestartGate(False, "real", "vehicle state unknown"),
        target="iii@pi.local",
    )
    assert "pass --force" in unknown.findings[0].message and "gripper reports OPEN" in unknown.findings[0].message
    gripper = vehicle_gate.rejection(
        "iii deploy dev",
        vehicle_gate.RestartGate(False, "real", "vehicle state unknown; --force overrides ...", overridable=False),
        target="iii@pi.local",
    )
    assert gripper.findings[0].message.endswith("--force does not override this.")


def test_the_rejection_of_a_hold_names_the_cable_and_what_resolves_it():
    hold = CableHold(True, held=True, reason=HOLD_REASON, source="runtime_api", resolve="leave the cable first")
    gate = vehicle_gate.RestartGate(False, "real", HOLD_REASON, overridable=False, cable_hold=hold,
                                    code=vehicle_gate.CABLE_HOLD)
    result = vehicle_gate.rejection("iii deploy dev", gate, target="iii@pi.local")
    assert result.code == vehicle_gate.GATE_REJECTED
    assert result.summary.startswith("The aircraft may be hanging on the cable")
    assert result.findings[0].code == "III_CABLE_HOLD"
    assert result.findings[0].message == HOLD_REASON + ". To resolve: leave the cable first"
    assert result.payload["cable_hold"]["held"] is True and result.payload["overridable"] is False

    unreadable = vehicle_gate.RestartGate(False, "real", "the gripper and the cable hold could not be read (x)",
                                          overridable=False, code=vehicle_gate.CABLE_HOLD_UNREADABLE)
    result = vehicle_gate.rejection("iii host provision", unreadable, target="iii@pi.local")
    assert result.findings[0].code == "III_CABLE_HOLD_UNREADABLE"
    assert "iii system boot" in result.findings[0].message
    assert ("iii", "system", "boot", "--host", "pi.local") in [action.command for action in result.next_actions]


def test_an_unresolved_name_is_gated_at_its_last_known_address(monkeypatch):
    from iii import host_resolution

    host_resolution.remember("pi.local", "192.168.10.71")
    monkeypatch.setattr(host_resolution, "_lookup", lambda host: [])
    seen = {}

    def profile(target, *, ssh_options=()):
        seen["ssh"] = (target, list(ssh_options))
        return "real", None

    class Client:
        def __init__(self, *, base_url, **_kwargs):
            seen.setdefault("api", []).append(base_url)

        def vehicle_status(self):
            return SAFE

        def cable_hold(self):
            return CLEAR_OPEN

        def flight_data_status(self):
            return {}

    monkeypatch.setattr(vehicle_gate, "provisioned_profile", profile)
    monkeypatch.setattr(vehicle_gate, "RuntimeApiClient", Client)
    assert real_evaluate("pi.local", "iii").allowed
    assert seen["ssh"] == (
        "iii@pi.local",
        ["-o", "HostName=192.168.10.71", "-o", "HostKeyAlias=pi.local"],
    )
    assert set(seen["api"]) == {"http://192.168.10.71:8765"}
