"""The CLI names itself as the requester of what it asks for (docs/flight-data.md "Requests")."""

import json
import os
import shlex
from types import SimpleNamespace

from iii import requester, runtime_api_client, runtime_boot, system


def test_this_process_is_a_cli_requester_and_an_mcp_tool_is_named():
    found = requester.this_process(argv=["/home/iii/.local/bin/iii", "system", "shutdown"], environ={})
    assert found["kind"] == "cli" and found["pid"] == os.getpid()
    assert found["command_line"] == "/home/iii/.local/bin/iii system shutdown"
    environ = {"III_AGENT_TOOL": "iii-drone-mcp", "III_REQUESTER_TOOL": "system", "III_REQUESTER_CALL": "mcp-3"}
    found = requester.this_process(argv=["/home/iii/.local/bin/iii", "system", "shutdown"], environ=environ)
    assert (found["kind"], found["tool"], found["call_id"]) == ("mcp", "system", "mcp-3")


def test_runtime_api_posts_carry_the_requester_header_and_gets_do_not(monkeypatch):
    sent = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(request, timeout):
        sent.append(request)
        return Response()

    monkeypatch.setattr(runtime_api_client, "urlopen", fake_urlopen)
    client = runtime_api_client.RuntimeApiClient(base_url="http://pi:8765")
    client.command("runtime.shutdown", {}, request_id="cli-1")
    client.identity()
    post, get = sent
    header = post.get_header("X-iii-requester")
    claimed = json.loads(header)
    assert claimed["pid"] == os.getpid() and claimed["kind"] in ("cli", "script", "mcp")
    assert get.get_header("X-iii-requester") is None


def test_a_deploy_announces_the_daemon_restart_with_its_requester():
    command = runtime_boot.announce_command("deploy", operation_id="deploy-1")
    parts = shlex.split(command)
    assert parts[:2] == ["python3", "-c"] and parts[-2:] == ["||", "true"]
    request = json.loads(parts[3])
    assert request["command"] == "lifecycle_check" and request["operation"] == "daemon_restart"
    assert request["announce"] is True and request["operation_id"] == "deploy-1"
    assert request["requester"]["kind"] == "deploy" and request["requester"]["pid"] == os.getpid()
    assert request["window_s"] == runtime_boot.ANNOUNCE_WINDOW_S
    provision = json.loads(shlex.split(runtime_boot.announce_command(
        "provision", window_s=runtime_boot.PROVISION_ANNOUNCE_WINDOW_S))[3])
    assert provision["requester"]["kind"] == "provision" and provision["window_s"] == 1800.0


def test_the_daemons_own_stop_is_announced(monkeypatch):
    calls = []

    class Client:
        socket_path = SimpleNamespace(exists=lambda: True)

        def lifecycle_check(self, operation, force=False, **fields):
            calls.append((operation, force, fields))
            return {"allowed": True}

    monkeypatch.setattr(system, "_local_client", lambda: Client())
    assert system._daemon_stop_refusal("daemon_restart", force=False) is None
    (operation, force, fields), = calls
    assert operation == "daemon_restart" and fields["announce"] is True and fields["operation_id"]


def test_flight_data_info_shows_who_asked():
    from iii import flight_data_commands as fdc

    started = {"event": "system_request", "command": "shutdown", "outcome": "started", "operation_id": "op-1",
               "by": "cli iii@int1 pid 4242 \"iii system shutdown\"", "requester": {"kind": "cli"}}
    assert fdc.event_note(started) == (
        "request", "shutdown started by cli iii@int1 pid 4242 \"iii system shutdown\" (operation op-1)")
    ended = {"event": "system_request_result", "command": "px4", "outcome": "failed", "seconds": 1.2,
             "operation_id": "mcp-1", "error": "denied"}
    assert fdc.event_note(ended) == ("request", "px4 failed after 1.2 s (operation mcp-1): denied")
