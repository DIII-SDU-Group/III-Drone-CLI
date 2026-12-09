"""iii payload gripper: close, open through the node's gate, and the bench override.

No ROS here: the ROS client, the Runtime API and the flight history are fakes.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess

import pytest
import yaml

from iii import payload, runtime_routing
from iii.__main__ import main
from iii.payload import Check, Dependencies, FlightHistory, ServiceAnswer, cable_landing_verdict

PHRASE = "BENCH OPEN: the aircraft is disarmed on the ground"
EXPECTED_HASH = "a" * 64


class TTY(io.StringIO):
    def isatty(self):
        return True


class Pipe(io.StringIO):
    def isatty(self):
        return False


class FakeRos:
    def __init__(self, *, gripper=None, bench=None, mission=None, phrase=PHRASE):
        self.gripper = gripper or ServiceAnswer(0, "SUCCESS", "")
        self.bench = bench or ServiceAnswer(0, "SUCCESS", "OPEN sent (bench override)")
        self.missions = list(mission) if isinstance(mission, list) else None
        self.mission = mission if not isinstance(mission, list) else None
        self.phrase = phrase
        self.gripper_calls = []
        self.bench_calls = []
        self.warnings = []
        self.closed = False

    def gripper_command(self, command, timeout=5.0):
        self.gripper_calls.append(command)
        if isinstance(self.gripper, Exception):
            raise self.gripper
        return self.gripper

    def bench_confirmation(self):
        if isinstance(self.phrase, Exception):
            raise self.phrase
        return self.phrase

    def bench_open(self, confirmation, requested_by, timeout=5.0):
        self.bench_calls.append((confirmation, requested_by))
        if isinstance(self.bench, Exception):
            raise self.bench
        return self.bench

    def mission_status(self, timeout=3.0):
        if self.missions is not None:
            return self.missions.pop(0) if len(self.missions) > 1 else self.missions[0]
        return self.mission

    def log_warning(self, text):
        self.warnings.append(text)

    def close(self):
        self.closed = True


IDLE_MISSION = {
    "mission_active": False,
    "mission_state_label": "idle",
    "modes": [{"mode_key": "reach_cable", "active": False, "tree_running": False}],
    "stamp_age_s": 0.3,
}


def field(value):
    return {"value": value, "freshness": "fresh", "source_availability": "available", "disagreement": False}


def vehicle(*, armed=False, in_air=False, location="on_ground", awareness_freshness="fresh", on_cable=False):
    return {
        "freshness": "fresh",
        "telemetry_fields": {"armed": field(armed), "in_air": field(in_air)},
        "armed": armed,
        "in_air": in_air,
        "latest": {
            "combined_drone_awareness": {
                "freshness": awareness_freshness,
                "drone_location": location,
                "on_cable": on_cable,
                "degraded_reason": None,
            }
        },
    }


def flight_status(**flight):
    base = {
        "id": "2026-12-04_09-00-00Z",
        "dir": "/flights/real/2026-12-04/2026-12-04_09-00-00Z",
        "armed": False,
        "in_air": False,
        "mission_active": False,
        "custom_operation_active": False,
        "gripper_closed": True,
        "cut_hold": None,
    }
    base.update(flight)
    return {"profile": "real", "flight": base}


class FakeApi:
    def __init__(self, vehicles, status):
        self.vehicles = list(vehicles) if isinstance(vehicles, list) else [vehicles]
        self.status = status

    def vehicle_status(self):
        value = self.vehicles.pop(0) if len(self.vehicles) > 1 else self.vehicles[0]
        if isinstance(value, Exception):
            raise value
        return value

    def flight_data_status(self):
        if isinstance(self.status, Exception):
            raise self.status
        return self.status


GROUND_HISTORY = [
    FlightHistory("f1", "iii_boot", None, (
        {"t": "08:00", "event": "flight_opened", "reason": "iii_boot"},
        {"t": "08:01", "event": "armed"},
        {"t": "08:02", "event": "takeoff"},
        {"t": "08:05", "event": "landed"},
        {"t": "08:06", "event": "disarmed"},
    )),
    FlightHistory("f2", "cut", "f1", (
        {"t": "08:10", "event": "gripper_closed"},
    )),
]


def deps(*, ros=None, api=None, history=None, typed=PHRASE, stdin=None, environment=None):
    ros = ros or FakeRos(mission=IDLE_MISSION)
    api = api or FakeApi(vehicle(), flight_status())
    lines = list(typed) if isinstance(typed, list) else [typed]
    out = io.StringIO()

    def read_line():
        value = lines.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    built = Dependencies(
        ros=lambda: ros,
        api=lambda: api,
        stdin=stdin if stdin is not None else TTY(),
        out=out,
        environment=environment if environment is not None else {"USER": "ffn"},
        read_line=read_line,
        history=lambda directory: (history if history is not None else GROUND_HISTORY, None),
    )
    return built, ros, out


def namespace(**values):
    import argparse

    return argparse.Namespace(**{"bench": True, "requested_by": "ffn@field-laptop", **values})


def run_bench(built):
    args = namespace(_iii_payload_deps=built)
    return payload.open_(args)


# ------------------------------------------------------------ bench override


def test_bench_open_checks_warns_asks_and_sends_one_open():
    built, ros, out = deps()

    result = run_bench(built)

    assert result.code == "III_PAYLOAD_BENCH_OPENED", result
    assert len(ros.bench_calls) == 1
    confirmation, requested_by = ros.bench_calls[0]
    assert confirmation == PHRASE
    assert requested_by.startswith("ffn@field-laptop")
    assert ros.gripper_calls == []
    text = out.getvalue()
    assert "BENCH OVERRIDE: open the gripper of a DISARMED aircraft ON THE GROUND" in text
    assert "IF THE AIRCRAFT IS HANGING ON A CABLE, IT WILL FALL." in text
    assert "props" in text.lower() or "propellers are off" in text
    assert PHRASE in text
    assert text.index("[ok] PX4 reports") < text.index("IT WILL FALL")
    assert any(
        w.startswith("BENCH OVERRIDE: ffn@field-laptop") and "sends ONE gripper OPEN through /payload/charger_gripper/bench_open" in w
        for w in ros.warnings
    )
    assert any("result: SUCCESS" in w for w in ros.warnings)
    assert ros.closed is True
    assert "no persistent bench mode" in result.terminal_reason


def test_bench_open_names_the_ssh_peer_and_local_account():
    built, ros, _out = deps(environment={"SSH_CONNECTION": "10.0.0.5 50000 10.0.0.9 22", "USER": "iii"})

    run_bench(built)

    requested_by = ros.bench_calls[0][1]
    assert requested_by.startswith("ffn@field-laptop via ssh from 10.0.0.5 as ")


@pytest.mark.parametrize("typed", ["bench open", "BENCH OPEN", "y", "", EOFError()])
def test_anything_but_the_exact_phrase_cancels(typed):
    built, ros, _out = deps(typed=typed)

    result = run_bench(built)

    assert result.code == "III_PAYLOAD_BENCH_CANCELLED"
    assert ros.bench_calls == []


@pytest.mark.parametrize(
    "api, ros, history, failed",
    [
        (FakeApi(vehicle(armed=True), flight_status()), None, None, "px4"),
        (FakeApi(vehicle(in_air=True), flight_status()), None, None, "px4"),
        (FakeApi({"freshness": "stale", "telemetry_fields": {"armed": {**field(False), "freshness": "stale"}, "in_air": field(False)}}, flight_status()), None, None, "px4"),
        (FakeApi(RuntimeError("Runtime API unavailable"), flight_status()), None, None, "px4"),
        (FakeApi(vehicle(location="on_cable", on_cable=True), flight_status()), None, None, "core"),
        (FakeApi(vehicle(location="unknown"), flight_status()), None, None, "core"),
        (FakeApi(vehicle(awareness_freshness="stale"), flight_status()), None, None, "core"),
        (None, FakeRos(mission=None), None, "mission"),
        (None, FakeRos(mission={**IDLE_MISSION, "modes": [{"mode_key": "cable_charging", "active": True, "tree_running": False}]}), None, "mission"),
        (None, FakeRos(mission={**IDLE_MISSION, "modes": [{"mode_key": "leave_cable", "active": False, "tree_running": True}]}), None, "mission"),
        (None, FakeRos(mission={**IDLE_MISSION, "mission_active": True}), None, "mission"),
        (None, FakeRos(mission={**IDLE_MISSION, "stamp_age_s": 30.0}), None, "mission"),
        (FakeApi(vehicle(), flight_status(cut_hold="gripper_on_cable")), None, None, "flight"),
        (FakeApi(vehicle(), flight_status(custom_operation_active=True)), None, None, "flight"),
        (FakeApi(vehicle(), {"available": False, "error": "daemon down"}), None, None, "flight"),
        (FakeApi(vehicle(), {"profile": "real", "flight": None}), None, None, "history"),
        (None, None, [FlightHistory("f1", "iii_boot", None, ({"event": "armed"}, {"event": "takeoff"}, {"event": "gripper_closed"}, {"event": "disarmed"}))], "history"),
        (None, None, [FlightHistory("f9", "cut", "f8", ())], "history"),
    ],
)
def test_every_failed_check_refuses_before_asking(api, ros, history, failed):
    built, fake_ros, out = deps(api=api, ros=ros, history=history, typed=[AssertionError("asked")])

    result = run_bench(built)

    assert result.code == "III_PAYLOAD_BENCH_REFUSED", result
    assert any(f.message.startswith(f"{failed}: ") for f in result.findings), result.findings
    assert fake_ros.bench_calls == []
    assert "IT WILL FALL" not in out.getvalue()
    assert "[REFUSED]" in out.getvalue()


def test_the_checks_run_again_after_the_confirmation():
    api = FakeApi([vehicle(), vehicle(armed=True)], flight_status())
    built, ros, _out = deps(api=api)

    result = run_bench(built)

    assert result.code == "III_PAYLOAD_BENCH_REFUSED"
    assert "after the confirmation" in result.summary
    assert ros.bench_calls == []


def test_the_nodes_refusal_and_error_are_reported():
    built, ros, _out = deps(ros=FakeRos(mission=IDLE_MISSION, bench=ServiceAnswer(4, "REFUSED", "Core reports the aircraft on the cable")))
    result = run_bench(built)
    assert result.code == "III_PAYLOAD_BENCH_NODE_REFUSED"
    assert "Core reports the aircraft on the cable" in result.summary
    assert len(ros.bench_calls) == 1

    built, _ros, _out = deps(ros=FakeRos(mission=IDLE_MISSION, bench=ServiceAnswer(2, "ERROR", "no fresh frame from the board")))
    result = run_bench(built)
    assert result.code == "III_PAYLOAD_BENCH_FAILED"
    assert "no fresh frame" in result.summary


def test_an_unavailable_service_or_interface_sends_nothing():
    built, _ros, _out = deps(ros=FakeRos(mission=IDLE_MISSION, phrase=payload.PayloadUnavailable("no GripperBenchOpen")))
    assert run_bench(built).code == "III_PAYLOAD_UNAVAILABLE"

    built, _ros, _out = deps(ros=FakeRos(mission=IDLE_MISSION, bench=payload.PayloadUnavailable("service not available")))
    assert run_bench(built).code == "III_PAYLOAD_UNAVAILABLE"


@pytest.mark.parametrize(
    "stdin, environment, reason",
    [
        (Pipe(), {}, "standard input is not a terminal"),
        (TTY(), {"III_AGENT_TOOL": "iii-drone-mcp"}, "agent tool"),
    ],
)
def test_the_bench_command_itself_refuses_without_an_operator(stdin, environment, reason):
    built, ros, _out = deps(stdin=stdin, environment=environment, typed=[AssertionError("asked")])

    result = run_bench(built)

    assert result.code == payload.NOT_INTERACTIVE
    assert any(reason in f.message for f in result.findings)
    assert ros.bench_calls == []


# ------------------------------------------------------- through iii's main


@pytest.mark.parametrize(
    "argv, stdin, environment, reason",
    [
        (["payload", "gripper", "open", "--bench"], Pipe(), {}, "standard input is not a terminal"),
        (["payload", "gripper", "open", "--bench", "--non-interactive"], TTY(), {}, "--non-interactive"),
        (["payload", "gripper", "open", "--bench", "--confirm", "--non-interactive"], TTY(), {}, "--confirm"),
        (["payload", "gripper", "open", "--bench", "--yes"], TTY(), {}, "--confirm"),
        (["payload", "gripper", "open", "--bench", "--json"], TTY(), {}, "--json"),
        (["payload", "gripper", "open", "--bench"], TTY(), {"III_AGENT_TOOL": "iii-drone-mcp"}, "agent tool"),
    ],
)
def test_main_refuses_the_bench_override_without_an_operator(monkeypatch, argv, stdin, environment, reason):
    monkeypatch.setattr(payload, "_deps", lambda args: pytest.fail("the command must not run"))
    stdout = io.StringIO()

    code = main(argv, stdout=stdout, stderr=io.StringIO(), stdin=stdin, environment=environment)

    assert code == 20
    assert reason in stdout.getvalue()
    assert payload.NOT_INTERACTIVE in stdout.getvalue()


def test_main_refuses_a_dry_run(monkeypatch):
    monkeypatch.setattr(payload, "_deps", lambda args: pytest.fail("the command must not run"))
    stdout = io.StringIO()

    code = main(["payload", "gripper", "close", "--dry-run"], stdout=stdout, stdin=TTY(), environment={})

    assert code == 64
    assert "III_PAYLOAD_NO_DRY_RUN" in stdout.getvalue()


def test_main_runs_the_bench_override_live_at_a_terminal(monkeypatch):
    built, ros, out = deps()
    monkeypatch.setattr(payload, "_deps", lambda args: built)
    stdout = io.StringIO()

    code = main(["payload", "gripper", "open", "--bench"], stdout=stdout, stderr=io.StringIO(), stdin=TTY(), environment={"USER": "ffn"})

    assert code == 0, stdout.getvalue()
    assert "BENCH OVERRIDE: the charger/gripper node sent one OPEN" in stdout.getvalue()
    assert len(ros.bench_calls) == 1
    assert ros.bench_calls[0][1].split(" ")[0].count("@") == 1


def test_main_close_reports_the_armed_gripper(monkeypatch):
    built, ros, _out = deps()
    monkeypatch.setattr(payload, "_deps", lambda args: built)
    stdout = io.StringIO()

    code = main(["payload", "gripper", "close"], stdout=stdout, stdin=Pipe(), environment={})

    assert code == 0
    assert ros.gripper_calls == ["close"]
    assert "latches when a conducting cable enters" in stdout.getvalue()


# --------------------------------------------------------- plain open / close


def _plain(command, answer):
    ros = FakeRos(gripper=answer)
    built = Dependencies(ros=lambda: ros, api=lambda: None, stdin=Pipe(), out=io.StringIO(), environment={})
    import argparse

    args = argparse.Namespace(bench=False, requested_by=None, _iii_payload_deps=built)
    result = payload.open_(args) if command == "open" else payload.close(args)
    return result, ros


def test_plain_open_prints_the_nodes_refusal_and_points_at_the_bench_override():
    result, ros = _plain("open", ServiceAnswer(4, "REFUSED", "PX4 reports the aircraft disarmed"))

    assert ros.gripper_calls == ["open"]
    assert ros.bench_calls == []
    assert result.code == "III_PAYLOAD_GRIPPER_REFUSED"
    assert result.summary == "The charger/gripper node refused OPEN: PX4 reports the aircraft disarmed"
    # A refused Open may be an aircraft on the cable: never a pointer to the bench override.
    assert all("--bench" not in action.command for action in result.next_actions)
    assert result.payload["response_name"] == "REFUSED"


def test_plain_open_success_and_board_error():
    result, _ros = _plain("open", ServiceAnswer(0, "SUCCESS", ""))
    assert result.code == "III_PAYLOAD_GRIPPER_OPEN"

    result, _ros = _plain("open", ServiceAnswer(2, "ERROR", "no fresh frame from the charger/gripper board"))
    assert result.code == "III_PAYLOAD_GRIPPER_FAILED"
    assert "ERROR" in result.summary and "no fresh frame" in result.summary


def test_close_is_sent_and_an_unavailable_service_is_a_failure():
    result, ros = _plain("close", ServiceAnswer(0, "SUCCESS", ""))
    assert result.code == "III_PAYLOAD_GRIPPER_CLOSE"
    assert ros.gripper_calls == ["close"]
    assert ros.closed is True

    result, _ros = _plain("close", payload.PayloadUnavailable("the service is not available (is III running?)"))
    assert result.code == "III_PAYLOAD_UNAVAILABLE"
    assert "Nothing was sent" in result.summary


def test_ros_missing_on_a_ground_computer_is_reported():
    def no_ros():
        raise payload.PayloadUnavailable("ROS 2 is not available here")

    import argparse

    built = Dependencies(ros=no_ros, stdin=Pipe(), out=io.StringIO(), environment={})
    result = payload.close(argparse.Namespace(_iii_payload_deps=built))

    assert result.code == "III_PAYLOAD_UNAVAILABLE"


# -------------------------------------------------------------------- routing


def _native_install(tmp_path, **environment):
    root = tmp_path / "gc"
    root.mkdir()
    manifest = {
        "schema": "iii.gc-install/v1",
        "profile": "deploy",
        "checkout": {
            "checkout": "/work/iii-checkout",
            "revision": "b" * 40,
            "content_sha256": {runtime_routing.CLI_TREE_RELATIVE: EXPECTED_HASH},
        },
    }
    (root / "install.json").write_text(json.dumps(manifest), encoding="utf-8")
    from iii import stored_host

    env = {"III_GC_INSTALL_ROOT": str(root), "III_GC_INSTALL_PROFILE": "deploy",
           "XDG_CONFIG_HOME": str(tmp_path / "config"), **environment}
    stored_host.write("pi.example", set_by="test", environment=env)
    return env


def _route(monkeypatch, calls, code=0, stdout="", profile="real"):
    def run(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"sha256": EXPECTED_HASH, "profile": profile}), ""
            )
        return subprocess.CompletedProcess(command, code, stdout, "")

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)


def test_bench_override_is_routed_to_the_pi_with_a_terminal_and_the_operator(monkeypatch, tmp_path):
    environment = _native_install(tmp_path, USER="ffn")
    calls = []
    _route(monkeypatch, calls, code=0)

    code = main(["payload", "gripper", "open", "--bench"], stdin=TTY(), stdout=io.StringIO(), environment=environment)

    assert code == 0
    command, options = calls[1]
    assert command[0] == "ssh" and command[1] == "-tt"
    assert "capture_output" not in options
    remote = command[-1]
    assert "setup_real.bash" in remote
    assert "bin/iii payload gripper open --bench --requested-by" in remote
    assert "--non-interactive" not in remote
    assert "--confirm" not in remote


def test_routed_bench_override_without_a_terminal_never_reaches_the_pi(monkeypatch, tmp_path):
    environment = _native_install(tmp_path)
    calls = []
    _route(monkeypatch, calls)

    code = main(["payload", "gripper", "open", "--bench"], stdin=Pipe(), stdout=io.StringIO(), environment=environment)

    assert code == 20
    assert calls == []


def test_close_is_routed_captured_without_confirmation_flags(monkeypatch, tmp_path):
    environment = _native_install(tmp_path)
    calls = []
    _route(monkeypatch, calls, stdout="The gripper is commanded CLOSE.\n", profile="opti_track")

    code = main(["payload", "gripper", "close"], stdin=Pipe(), stdout=io.StringIO(), environment=environment)

    assert code == 0
    command, options = calls[1]
    assert command[1] == "-T"
    assert options.get("capture_output") is True
    assert "bin/iii payload gripper close" in command[-1]
    assert "--non-interactive" not in command[-1]


# ------------------------------------------------------ cable landing history


def H(fid, reason, previous, *events):
    return FlightHistory(fid, reason, previous, tuple({"t": f"t{i}", "event": e} for i, e in enumerate(events)))


@pytest.mark.parametrize(
    "flights, ok, words",
    [
        # Flown and landed on the ground, gripper never latched: clear.
        ([H("a", "iii_boot", None, "armed", "takeoff", "landed", "disarmed")], True, "ground disarm"),
        # First flight ever, nothing happened: clear.
        ([H("a", "iii_boot", None)], True, "first flight"),
        # Latched in flight, disarmed latched (perched): a cable landing.
        ([H("a", "iii_boot", None, "armed", "takeoff", "gripper_closed", "disarmed")], False, "cable landing"),
        # The perch cut the flight; the next flight (cut) carries it.
        ([H("a", "iii_boot", None, "armed", "takeoff", "gripper_closed", "landed", "disarmed"), H("b", "cut", "a")], False, "cable landing"),
        # Daemon restarted while perched: the fresh flight re-announces the latch; the landing carries over.
        ([H("a", "iii_boot", None, "armed", "takeoff", "gripper_closed", "disarmed"), H("b", "daemon_start", "a", "gripper_closed")], False, "cable landing"),
        # III booted again while perched, no gripper frame yet: still the landing.
        ([H("a", "iii_boot", None, "armed", "takeoff", "gripper_closed", "disarmed"), H("b", "iii_boot", "a")], False, "cable landing"),
        # Took off from the cable, opened in flight, landed on the ground: clear.
        ([H("a", "iii_boot", None, "armed", "takeoff", "gripper_closed", "disarmed", "armed", "gripper_opened", "landed", "disarmed")], True, "ground disarm"),
        # Landed back on the ground still latched (disarm latched): not cleared.
        ([H("a", "iii_boot", None, "armed", "takeoff", "gripper_closed", "landed", "disarmed"), H("b", "cut", "a", "armed", "disarmed")], False, "cable landing"),
        # Bench: ground disarm, then a test conductor latched while disarmed: clear.
        ([H("a", "iii_boot", None, "armed", "takeoff", "landed", "disarmed"), H("b", "cut", "a", "gripper_closed")], True, "ground disarm"),
        # Bench, fresh boot with the test conductor latched: clear when the history before is clear.
        ([H("a", "iii_boot", "z", "armed", "disarmed"), H("b", "iii_boot", "a", "gripper_closed")], True, "ground disarm"),
        # History before the window unknown and no ground disarm in it: unknown.
        ([H("a", "cut", "z", "gripper_closed")], False, "cannot be ruled out"),
        # A disarm with the gripper state unknown (history starts mid-flight) is no ground disarm.
        ([H("a", "cut", "z", "disarmed")], False, "cannot be ruled out"),
        # Latched while armed on the bench (not in air) still counts: armed is enough.
        ([H("a", "iii_boot", None, "armed", "gripper_closed", "disarmed")], False, "cable landing"),
    ],
)
def test_cable_landing_verdict(flights, ok, words):
    verdict = cable_landing_verdict(flights)

    assert verdict.ok is ok, verdict.detail
    assert words in verdict.detail


def test_an_unreadable_flight_makes_the_history_unknown_again():
    flights = [
        H("a", "iii_boot", None, "armed", "takeoff", "landed", "disarmed"),
        FlightHistory("b", "cut", "a", (), error="timeline.jsonl: permission denied"),
        H("c", "cut", "b", "gripper_closed"),
    ]

    verdict = cable_landing_verdict(flights)

    assert verdict.ok is False
    assert "flight b is unreadable" in verdict.detail


def test_no_history_is_refused():
    assert cable_landing_verdict([]).ok is False


def _flight(root: Path, fid: str, started: str, previous, events, reason="cut"):
    folder = root / fid[:10] / fid
    folder.mkdir(parents=True)
    (folder / "flight.yaml").write_text(
        yaml.safe_dump({"id": fid, "started_at": started, "start_reason": reason, "previous": previous}),
        encoding="utf-8",
    )
    (folder / "timeline.jsonl").write_text(
        "".join(json.dumps({"t": started, "event": e}) + "\n" for e in events) + "not json\n",
        encoding="utf-8",
    )
    return folder


def test_flight_history_reads_the_open_flight_and_those_before_it_in_start_order(tmp_path):
    root = tmp_path / "real"
    _flight(root, "2026-12-03_10-00-00Z", "2026-12-03T10:00:00Z", None, ["armed", "disarmed"], reason="iii_boot")
    # Renamed after a clock step: its id sorts after, its start before.
    _flight(root, "2026-12-04_09-30-00Z", "2026-12-04T08:00:00Z", "2026-12-03_10-00-00Z", ["armed"])
    open_dir = _flight(root, "2026-12-04_09-00-00Z", "2026-12-04T09:00:00Z", "2026-12-04_09-30-00Z", ["gripper_closed"])
    _flight(root, "2026-12-04_10-00-00Z", "2026-12-04T10:00:00Z", "2026-12-04_09-00-00Z", [])
    (root / "unknown" / "px4").mkdir(parents=True)

    flights, error = payload.flight_history(open_dir)

    assert error is None
    assert [flight.id for flight in flights] == ["2026-12-03_10-00-00Z", "2026-12-04_09-30-00Z", "2026-12-04_09-00-00Z"]
    assert flights[0].previous is None and flights[0].start_reason == "iii_boot"
    assert [event["event"] for event in flights[2].events] == ["gripper_closed"]

    limited, _ = payload.flight_history(open_dir, limit=2)
    assert [flight.id for flight in limited] == ["2026-12-04_09-30-00Z", "2026-12-04_09-00-00Z"]


def test_flight_history_errors(tmp_path):
    flights, error = payload.flight_history(tmp_path / "real" / "2026-12-04" / "missing")
    assert flights == [] and "not on this host" in error

    root = tmp_path / "real"
    folder = _flight(root, "2026-12-04_09-00-00Z", "2026-12-04T09:00:00Z", None, [])
    (folder / "flight.yaml").write_text("{not: [valid", encoding="utf-8")
    flights, error = payload.flight_history(folder)
    assert error is None
    assert flights[0].error is not None
    assert cable_landing_verdict(flights).ok is False


# ------------------------------------------------------------- single checks


def test_mission_check_accepts_an_idle_executor():
    assert payload.mission_check(IDLE_MISSION) == Check("mission", True, "no mission and no cable mission mode is active")


def test_flight_state_check_names_every_problem():
    check = payload.flight_state_check(flight_status(cut_hold="mission", mission_active=True, armed=True))

    assert check.ok is False
    assert "held open (mission)" in check.detail
    assert "mission active" in check.detail
    assert "PX4 armed" in check.detail


@pytest.mark.parametrize("command, expected", [("open", 0), ("close", 1)])
def test_the_cli_never_sends_the_guis_operator_override(command, expected):
    """iii payload gripper open|close meet the node's gate: the request leaves
    GripperCommand.operator_override false (the GUI's alone)."""
    from types import SimpleNamespace

    sent = []

    class Request:
        GRIPPER_COMMAND_OPEN, GRIPPER_COMMAND_CLOSE = 0, 1

        def __init__(self):
            self.gripper_command = None
            self.operator_override = False

    service = SimpleNamespace(Request=Request)
    client = payload.RosPayloadClient.__new__(payload.RosPayloadClient)
    client._interfaces = lambda: SimpleNamespace(GripperCommand=service)
    client._call = lambda kind, name, request, timeout: (
        sent.append((name, request)) or SimpleNamespace(gripper_command_response=4, message="OPEN refused: x"))
    answer = client.gripper_command(command)
    assert answer.code == 4 and answer.message == "OPEN refused: x"
    [(name, request)] = sent
    assert name == "/payload/charger_gripper/gripper_command"
    assert request.gripper_command == expected and request.operator_override is False
