"""The .local name falls back to its last known address when mDNS does not answer."""

from __future__ import annotations

from io import StringIO
import json
import os
from pathlib import Path
import subprocess

import pytest

from iii import host_resolution, runtime_routing
from iii.__main__ import main


PI = "iii.local"
REMEMBERED = "192.168.10.71"


def _record() -> Path:
    return Path(os.environ["III_HOST_ADDRESS_RECORD"])


def _lookup(monkeypatch, answers):
    """Lookups answer from ``answers`` in turn; the last answer repeats."""

    calls = []

    def lookup(host):
        calls.append(host)
        return list(answers[min(len(calls), len(answers)) - 1])

    monkeypatch.setattr(host_resolution, "_lookup", lookup)
    return calls


def test_a_resolved_name_is_remembered_and_used_unchanged(monkeypatch):
    calls = _lookup(monkeypatch, [["192.168.10.80"]])
    note = StringIO()

    resolved = host_resolution.resolve(PI, note=note)

    assert resolved.fallback_address is None
    assert resolved.ssh_options() == []
    assert resolved.address == PI
    assert note.getvalue() == ""
    record = json.loads(_record().read_text(encoding="utf-8"))
    assert record["schema"] == host_resolution.RECORD_SCHEMA
    assert record["hosts"][PI]["address"] == "192.168.10.80"
    # One lookup per process and name.
    host_resolution.resolve(PI)
    assert calls == [PI]


def test_a_retry_that_resolves_needs_no_fallback(monkeypatch):
    calls = _lookup(monkeypatch, [[], ["192.168.10.80"]])

    resolved = host_resolution.resolve(PI, note=StringIO())

    assert calls == [PI, PI]
    assert resolved.fallback_address is None
    assert host_resolution.remembered_address(PI) == "192.168.10.80"


def test_an_unresolved_name_uses_its_last_known_address_with_strict_host_key(monkeypatch):
    host_resolution.remember(PI, REMEMBERED)
    calls = _lookup(monkeypatch, [[]])
    note = StringIO()

    resolved = host_resolution.resolve(PI, note=note)

    assert calls == [PI] * host_resolution.RESOLVE_ATTEMPTS
    assert resolved.fallback_address == REMEMBERED
    assert resolved.address == REMEMBERED
    assert resolved.ssh_options() == [
        "-o", f"HostName={REMEMBERED}", "-o", f"HostKeyAlias={PI}",
    ]
    assert note.getvalue() == (
        f"Note: {PI} did not resolve; using {REMEMBERED}, its last known address.\n"
    )
    assert not any("StrictHostKeyChecking" in option for option in resolved.ssh_options())
    # The note is printed once per process.
    host_resolution.resolve(PI, note=note)
    assert note.getvalue().count("Note:") == 1


def test_an_unresolved_name_without_a_remembered_address_is_an_actionable_error(monkeypatch):
    _lookup(monkeypatch, [[]])

    with pytest.raises(host_resolution.HostResolutionError) as raised:
        host_resolution.resolve(PI)

    message = str(raised.value)
    assert "iii host inspect --host iii.local" in message
    assert "--host <address>" in message
    # Over the workstation cable the Pi has a second, link-scoped name.
    assert "--host iii-wired.local or 10.42.0.15" in message


def test_the_wired_name_is_resolved_and_remembered_like_any_local_name(monkeypatch):
    assert not hasattr(host_resolution, "DEFAULT_HOST")  # no built-in default host
    assert host_resolution.WIRED_HOST == "iii-wired.local"
    _lookup(monkeypatch, [["10.42.0.15"]])

    resolved = host_resolution.resolve(host_resolution.WIRED_HOST)

    assert resolved.fallback_address is None
    assert resolved.addresses == ("10.42.0.15",)
    assert host_resolution.remembered_address("iii-wired.local", path=_record()) == "10.42.0.15"


def test_names_other_than_local_are_never_looked_up(monkeypatch):
    calls = _lookup(monkeypatch, [[]])

    for host in ("10.42.0.14", "pi-lab", "localhost"):
        assert host_resolution.resolve(host).ssh_options() == []
    assert calls == []


def test_http_urls_use_the_last_known_address(monkeypatch):
    host_resolution.remember(PI, REMEMBERED)
    _lookup(monkeypatch, [[]])

    assert host_resolution.http_url("http://iii.local:8765/x") == f"http://{REMEMBERED}:8765/x"
    assert host_resolution.http_url("http://localhost:8765") == "http://localhost:8765"


def test_existing_host_name_options_are_kept(monkeypatch):
    host_resolution.remember(PI, REMEMBERED)
    _lookup(monkeypatch, [[]])

    chosen = ["-o", "HostName=10.0.0.2", "-o", "HostKeyAlias=iii.local"]
    assert host_resolution.with_ssh_options(chosen, PI) == chosen
    assert host_resolution.with_ssh_options(["-o", "BatchMode=yes"], PI) == [
        "-o", f"HostName={REMEMBERED}", "-o", f"HostKeyAlias={PI}", "-o", "BatchMode=yes",
    ]


def _inspect(monkeypatch):
    commands = []

    def run(command, **_kwargs):
        commands.append(list(command))
        return subprocess.CompletedProcess(command, 0, "iii\n", "")

    monkeypatch.setattr("iii.host.subprocess.run", run)
    stdout, stderr = StringIO(), StringIO()
    status = main(["host", "inspect", "--host", PI, "--json"], stdout=stdout, stderr=stderr)
    return status, json.loads(stdout.getvalue()), stderr.getvalue(), commands


def test_host_inspect_remembers_a_resolved_name(monkeypatch):
    _lookup(monkeypatch, [["192.168.10.80"]])

    status, result, stderr, commands = _inspect(monkeypatch)

    assert status == 0, result
    assert commands[0][:2] == ["ssh", "iii@iii.local"]
    assert "Note:" not in stderr
    assert host_resolution.remembered_address(PI) == "192.168.10.80"


def test_host_inspect_falls_back_with_a_note_and_host_key_alias(monkeypatch):
    host_resolution.remember(PI, REMEMBERED)
    _lookup(monkeypatch, [[]])

    status, result, stderr, commands = _inspect(monkeypatch)

    assert status == 0, result
    assert commands[0][:6] == [
        "ssh", "-o", f"HostName={REMEMBERED}", "-o", f"HostKeyAlias={PI}", "iii@iii.local",
    ]
    assert f"Note: {PI} did not resolve; using {REMEMBERED}, its last known address." in stderr


def test_host_inspect_without_a_remembered_address_is_refused(monkeypatch):
    _lookup(monkeypatch, [[]])

    status, result, _stderr, commands = _inspect(monkeypatch)

    assert status != 0
    assert result["code"] == host_resolution.HOST_UNRESOLVED
    assert "iii host inspect" in result["findings"][0]["message"]
    assert commands == []


def _native_install(tmp_path: Path) -> dict[str, str]:
    from iii import stored_host

    root = tmp_path / "gc"
    root.mkdir()
    config = tmp_path / "config"
    # This computer's stored host is the Pi's .local name (iii host set iii.local).
    stored_host.write(PI, set_by="test", environment={"XDG_CONFIG_HOME": str(config)})
    (root / "install.json").write_text(json.dumps({
        "schema": "iii.gc-install/v1",
        "profile": "deploy",
        "checkout": {
            "checkout": "/work/iii-checkout",
            "revision": "b" * 40,
            "content_sha256": {runtime_routing.CLI_TREE_RELATIVE: "a" * 64},
        },
    }), encoding="utf-8")
    return {
        "III_GC_INSTALL_ROOT": str(root),
        "III_GC_INSTALL_PROFILE": "deploy",
        "XDG_CONFIG_HOME": str(config),
    }


def test_routed_commands_reach_the_last_known_address(monkeypatch, tmp_path):
    host_resolution.remember(PI, REMEMBERED)
    _lookup(monkeypatch, [[]])
    calls = []

    def run(command, **_kwargs):
        calls.append(list(command))
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 0, json.dumps({"sha256": "a" * 64, "profile": "real"}), "")
        return subprocess.CompletedProcess(command, 0, '{"code":"III_RUNTIME_STATUS"}', "")

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout, stderr = StringIO(), StringIO()
    monkeypatch.setattr("sys.stderr", stderr)
    assert main(
        ["system", "status", "--json"], stdout=stdout, stderr=stderr,
        environment=_native_install(tmp_path),
    ) == 0
    assert len(calls) == 2
    for command in calls:
        assert command[0] == "ssh"
        alias = command.index(f"HostKeyAlias={PI}")
        assert command[alias - 2:alias] == [f"HostName={REMEMBERED}", "-o"]
        assert "iii@iii.local" in command
    assert stderr.getvalue().count("did not resolve; using") == 1


def test_routed_commands_without_a_remembered_address_are_refused(monkeypatch, tmp_path):
    _lookup(monkeypatch, [[]])
    calls = []
    monkeypatch.setattr(
        runtime_routing.subprocess, "run", lambda command, **_kwargs: calls.append(command)
    )
    stdout = StringIO()
    status = main(
        ["system", "status", "--json"], stdout=stdout, stderr=StringIO(),
        environment=_native_install(tmp_path),
    )
    result = json.loads(stdout.getvalue())
    assert status != 0
    assert result["code"] == host_resolution.HOST_UNRESOLVED
    assert calls == []
