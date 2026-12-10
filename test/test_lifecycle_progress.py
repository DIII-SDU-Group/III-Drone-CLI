"""The CLI prints each lifecycle command's daemon operation live, from the shared stream.

Items 8 and 9 of the 2026-12-08 field follow-ups. ``iii system boot|start|stop|
restart|shutdown`` and ``iii system service ...`` give the daemon their own
operation id and print its steps with ``iii_drone_contracts.lifecycle_text``,
the renderer every text client shares; starting states are not errors.
"""

import importlib
import io
import threading
import time
from types import SimpleNamespace

import pytest

from iii.lifecycle_progress import following, show, text


def _step(step_id, label, state, detail=None, elapsed=None, phase="Start"):
    return {"id": f"{phase}/{step_id}", "label": label, "phase": phase, "state": state, "detail": detail,
            "elapsed_s": elapsed}


def _operation(state, steps, *, op_id="op", elapsed=1.0, error=None, warnings=(), title="Start"):
    return {"id": op_id, "command": "start", "title": title, "state": state, "source": "cli", "steps": steps,
            "elapsed_s": elapsed, "error": error, "warnings": list(warnings), "seq": 1}


# -- the shared renderer ------------------------------------------------------------------


def test_the_renderer_prints_each_step_change_and_the_outcome():
    clock = {"now": 0.0}
    printer = text.OperationPrinter(clock=lambda: clock["now"], detail_interval_s=5.0, heartbeat_s=15.0)
    lines = printer.lines(_operation("running", [
        _step("service:micro_ros_agent", "DDS agent (micro_ros_agent)", "running",
              "waiting for topic(s): /fmu/out/vehicle_status (1 s of 60 s)"),
        _step("tf", "tf", "pending"),
    ]))
    assert lines[0] == "Start (requested from cli):"
    assert lines[1] == ("  [   1.0 s] Start: DDS agent (micro_ros_agent) - running: waiting for topic(s): "
                        "/fmu/out/vehicle_status (1 s of 60 s)")
    assert len(lines) == 2  # a pending step is not printed
    # A running step's new detail: not more often than every 5 s.
    clock["now"] = 1.0
    assert printer.lines(_operation("running", [
        _step("service:micro_ros_agent", "DDS agent (micro_ros_agent)", "running", "waiting (2 s of 60 s)"),
        _step("tf", "tf", "pending")])) == []
    clock["now"] = 20.0
    lines = printer.lines(_operation("succeeded", [
        _step("service:micro_ros_agent", "DDS agent (micro_ros_agent)", "done", "ready", 2.0),
        _step("tf", "tf", "done", "active", 0.8),
    ], elapsed=9.2))
    assert lines == [
        "  [   9.2 s] Start: DDS agent (micro_ros_agent) - done: ready (2.0 s)",
        "  [   9.2 s] Start: tf - done: active (0.8 s)",
        "Start succeeded in 9.2 s.",
    ]
    assert printer.finished and printer.lines(_operation("succeeded", [])) == []


def test_a_failed_operation_names_its_failed_steps_and_what_still_comes_up():
    printer = text.OperationPrinter()
    lines = printer.lines(_operation("failed", [
        _step("tf", "tf", "failed", "activate failed: timed out", 30.0),
        _step("service:micro_ros_agent", "DDS agent (micro_ros_agent)", "waiting", "waiting for topic(s)", 20.0),
    ], error="System start failed", warnings=["mapper is degraded"]))
    assert "Start FAILED after 1.0 s: System start failed" in lines
    assert "  failed: Start: tf - FAILED: activate failed: timed out (30.0 s)" in lines
    assert any(line.startswith("  still coming up: Start: DDS agent") for line in lines)
    assert "  warning: mapper is degraded" in lines


def test_a_heartbeat_says_what_is_still_running():
    clock = {"now": 0.0}
    printer = text.OperationPrinter(clock=lambda: clock["now"], heartbeat_s=15.0)
    operation = _operation("running", [_step("lifecycle_services", "Node lifecycle services", "running", "waiting")])
    printer.lines(operation)
    clock["now"] = 16.0
    assert printer.lines(operation) == ["  [   1.0 s] still running: Node lifecycle services"]


def test_a_service_starting_is_not_an_error_and_an_exited_one_is():
    assert text.service_state_text({"state": "starting", "state_detail": "waiting for /fmu (3 s of 60 s)"}) == (
        "starting (waiting for /fmu (3 s of 60 s))")
    assert text.service_state({"state": "exited", "state_detail": "exited with return code 1"})[2] is True
    assert text.service_state({"state": "not_ready", "state_detail": "late"})[2] is True
    # An older daemon without a state: alive and not ready is starting, never "not running".
    assert text.service_state({"alive": True, "ready": False, "reason": "waiting"}) == ("starting", "waiting", False)
    assert text.service_state({"alive": False, "ready": False, "exits": 0}) == ("stopped", None, False)


# -- following a local command ---------------------------------------------------------------


class _Daemon:
    """A daemon whose start runs while its operation advances, step by step."""

    def __init__(self):
        self.started = threading.Event()
        self.snapshots = []
        self.operation_id = None
        self.kwargs = None
        self._lock = threading.Lock()
        self._state = None

    def ping(self):
        return True

    def _set(self, operation):
        with self._lock:
            self._state = operation

    def lifecycle_progress(self, operation_id=None, *, since=0, wait_sec=0.0):
        deadline = time.monotonic() + min(wait_sec, 0.2)
        while True:
            with self._lock:
                operation = self._state
            if operation is not None and operation.get("seq", 0) > since:
                return {"operation": operation, "events": [{"seq": operation["seq"]}], "seq": operation["seq"]}
            if time.monotonic() >= deadline:
                return {"operation": operation, "events": [], "seq": since}
            time.sleep(0.01)

    def start(self, *, activate, select_nodes, include_dependencies, **progress):
        self.kwargs = progress
        op_id = progress["operation_id"]
        self._set({**_operation("running", [_step("tf", "tf", "running", "configuring")], op_id=op_id), "seq": 1})
        time.sleep(0.2)
        self._set({**_operation("running", [_step("tf", "tf", "running", "activating")], op_id=op_id), "seq": 2})
        time.sleep(0.2)
        self._set({**_operation("succeeded", [_step("tf", "tf", "done", "active", 0.4)], op_id=op_id,
                                elapsed=0.5), "seq": 3})
        return {"success": True, "managed_nodes": [{"key": "tf", "transition": "active"}]}


class _TimedStream(io.StringIO):
    def __init__(self):
        super().__init__()
        self.stamps = []

    def write(self, value):
        self.stamps.append((time.monotonic(), value))
        return super().write(value)


def test_iii_system_start_prints_its_operations_steps_while_it_runs(monkeypatch, capsys):
    monkeypatch.setenv("CLI_CONFIGURATION", "dev")
    system = importlib.import_module("iii.system")
    daemon = _Daemon()
    monkeypatch.setattr(system, "_local_client", lambda: daemon)
    monkeypatch.setattr(system, "_px4_baseline_gate", lambda profile: None)
    stream = _TimedStream()
    args = SimpleNamespace(select_nodes=[], include_dependencies=False, skip_activate=False,
                           _iii_progress_stream=stream)
    started = time.monotonic()
    with pytest.raises(SystemExit) as exc_info:
        system.start(args)
    returned = time.monotonic()
    assert exc_info.value.code == 0
    printed = stream.getvalue()
    assert "Start (requested from cli):" in printed
    assert "Start: tf - running: configuring" in printed
    assert "Start: tf - done: active (0.4 s)" in printed
    assert "Start succeeded in 0.5 s." in printed
    # Live: the first step was printed while the command still ran.
    first = next(at for at, value in stream.stamps if "configuring" in value)
    assert first - started < returned - started - 0.2
    # The CLI named the operation it followed.
    assert daemon.kwargs["source"] == "cli" and len(daemon.kwargs["operation_id"]) == 32
    assert "System start complete." in capsys.readouterr().out


def test_json_output_does_not_follow(monkeypatch):
    calls = []

    def fetch(*args, **kwargs):
        calls.append(args)
        return {}

    with following(fetch, "op", None):
        pass
    assert calls == []


def test_an_older_client_without_progress_still_runs_the_command(monkeypatch, capsys):
    monkeypatch.setenv("CLI_CONFIGURATION", "dev")
    system = importlib.import_module("iii.system")

    class _Old:
        def ping(self):
            return True

        def boot(self, profile):
            return {"booted": True, "tmux": {"session_name": "iii_sim"}, "boot_entities": {}}

    called = []
    monkeypatch.setattr(system, "_ensure_local_daemon", lambda: _Old())
    monkeypatch.setattr(system, "_px4_baseline_gate", lambda profile: None)
    monkeypatch.setattr(system, "TmuxHandler", lambda: SimpleNamespace(
        session_running=lambda name: False, kill_session=lambda name: None,
        start=lambda spec, attach=False: called.append(spec) or True))
    args = SimpleNamespace(profile="real", attach=False, _iii_progress_stream=io.StringIO())
    with pytest.raises(SystemExit) as exc_info:
        system.boot(args)
    assert exc_info.value.code == 0 and called


# -- iii system progress ---------------------------------------------------------------------


def test_iii_system_progress_shows_the_latest_operation_and_follows_a_running_one():
    finished = _operation("succeeded", [_step("tf", "tf", "done", "active", 0.4)], title="Restart (cold)")
    stream = io.StringIO()
    show(lambda *a, **k: {"operation": finished, "events": [], "seq": 3}, stream)
    assert "Restart (cold) succeeded in 1.0 s." in stream.getvalue()

    replies = [
        {"operation": _operation("running", [_step("tf", "tf", "running", "activating")], title="Restart (cold)"),
         "events": [{"seq": 1}], "seq": 1},
        {"operation": {**finished, "seq": 2}, "events": [{"seq": 2}], "seq": 2},
    ]
    stream = io.StringIO()
    last = show(lambda *a, **k: replies.pop(0) if len(replies) > 1 else replies[0], stream, follow=True)
    assert last["state"] == "succeeded"
    assert "Start: tf - running: activating" in stream.getvalue()
    assert "Restart (cold) succeeded" in stream.getvalue()

    stream = io.StringIO()
    assert show(lambda *a, **k: {"operation": None, "events": [], "seq": 0}, stream) is None
    assert "No lifecycle operation" in stream.getvalue()
