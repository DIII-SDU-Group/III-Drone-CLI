"""The GUI's aircraft pin follows `iii host provision`; `iii gc` reports a stale one."""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import stat

import pytest

from iii import gc, gc_pin
from iii.__main__ import main
from iii.result import Outcome


PIN = (
    "# OptiTrack lab ground computer (opti_track profile).\n"
    "III_GC_EXPECTED_RUNTIME_ID=iii-runtime\n"
    "III_GC_EXPECTED_SYSTEM_ID=iii-drone\n"
    "III_GC_EXPECTED_PROFILE=opti_track\n"
    "\n"
    "III_GC_PROXY_PORT=8780\n"
    "III_GC_PROXY_CORS_ORIGINS=http://127.0.0.1:5173\n"
)


def _pin(tmp_path: Path, text: str = PIN, mode: int = 0o640) -> Path:
    path = tmp_path / "home/.config/iii-ground-control.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _workspace(monkeypatch, tmp_path: Path, *, runtime_id="iii-runtime", system_id="iii-drone") -> Path:
    workspace = tmp_path / "workspace"
    (workspace / "deployment/ansible/playbooks").mkdir(parents=True)
    (workspace / "deployment/ansible/playbooks/aircraft-converge.yml").write_text("---\n", encoding="utf-8")
    (workspace / "deployment/ansible/ansible.cfg").write_text("[defaults]\n", encoding="utf-8")
    template = workspace / "deployment/ansible/roles/runtime_control_plane/templates/runtime.env.j2"
    template.parent.mkdir(parents=True)
    template.write_text(
        "III_SYSTEM_PROFILE={{ iii_profile }}\n"
        f"III_RUNTIME_API_ID={runtime_id}\n"
        "III_RUNTIME_API_PROFILE={{ iii_profile }}\n"
        f"III_RUNTIME_API_SYSTEM_ID={system_id}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(workspace)
    return workspace


class _Completed:
    returncode = 0
    stdout = "III_WIFI_SLOT_PRESENT\nPLAY RECAP\n"
    stderr = ""


def _provision(monkeypatch, pin: Path, profile: str, *extra: str, gui: str = "not_running"):
    """Run `iii host provision` against fake Ansible/SSH; returns (status, result, restarts)."""

    from iii import host, stored_host

    # This computer already stores the host, so provisioning leaves it alone.
    stored_host.write("iii.local", set_by="test")
    monkeypatch.setenv("III_GC_ENV_FILE", str(pin))
    monkeypatch.setattr("iii.host.shutil.which", lambda _: "/usr/bin/ansible-playbook")
    monkeypatch.setattr("iii.host.subprocess.run", lambda *a, **k: _Completed())
    monkeypatch.setattr(
        "iii.host._run_ansible",
        lambda command, *, environment, stream: {
            "command": list(command), "returncode": 0, "stdout": "ok\n", "stderr": "",
        },
    )
    restarts: list[str] = []

    def restart(environment, stream):
        restarts.append(environment.get("III_GC_ENV_FILE", ""))
        return {"not_running": ("not_running", ""), "restarted": ("restarted", ""),
                "failed": ("failed", "Ground-control startup failed: Docker is not installed.")}[gui]

    monkeypatch.setattr(host.gc, "restart_if_running", restart)
    output = io.StringIO()
    status = main(["host", "provision", "--host", "iii.local", "--profile", profile, *extra, "--json"], stdout=output)
    return status, json.loads(output.getvalue()), restarts


def test_provisioning_another_profile_moves_the_pin_and_keeps_everything_else(monkeypatch, tmp_path):
    _workspace(monkeypatch, tmp_path)
    pin = _pin(tmp_path)

    status, result, restarts = _provision(monkeypatch, pin, "real")

    assert status == 0, result
    assert pin.read_text(encoding="utf-8") == PIN.replace(
        "III_GC_EXPECTED_PROFILE=opti_track", "III_GC_EXPECTED_PROFILE=real"
    )
    assert stat.S_IMODE(pin.stat().st_mode) == 0o640
    assert [(f["code"], f["severity"]) for f in result["findings"]] == [("III_GC_PIN_UPDATED", "info")]
    message = result["findings"][0]["message"]
    assert f"III_GC_EXPECTED_PROFILE from 'opti_track' to 'real' in {pin}" in message
    assert "runtime and system id are unchanged" in message
    assert "'iii gc start' uses it" in message
    assert restarts == [str(pin)]
    assert not [p for p in pin.parent.iterdir() if p.name != pin.name]  # no temporary file left


def test_a_running_gui_is_restarted_after_the_pin_moves(monkeypatch, tmp_path):
    _workspace(monkeypatch, tmp_path)
    pin = _pin(tmp_path)

    status, result, _ = _provision(monkeypatch, pin, "real", gui="restarted")

    assert status == 0
    assert "The running GUI was restarted to apply it." in result["findings"][0]["message"]


def test_a_failed_gui_restart_says_to_restart_it(monkeypatch, tmp_path):
    _workspace(monkeypatch, tmp_path)
    pin = _pin(tmp_path)

    status, result, _ = _provision(monkeypatch, pin, "real", gui="failed")

    assert status == 0
    assert [(f["code"], f["severity"]) for f in result["findings"]] == [
        ("III_GC_PIN_UPDATED", "info"), ("III_GC_PIN_RESTART_FAILED", "warning"),
    ]
    assert "still expects profile 'opti_track'" in result["findings"][1]["message"]
    assert "run 'iii gc restart'" in result["findings"][1]["message"]
    assert "III_GC_EXPECTED_PROFILE=real" in pin.read_text(encoding="utf-8")


def test_an_unchanged_pin_is_left_alone(monkeypatch, tmp_path):
    _workspace(monkeypatch, tmp_path)
    pin = _pin(tmp_path)
    before = pin.stat()

    status, result, restarts = _provision(monkeypatch, pin, "opti_track")

    assert status == 0
    assert result["findings"] == []
    assert pin.read_text(encoding="utf-8") == PIN
    assert pin.stat().st_ino == before.st_ino and pin.stat().st_mtime_ns == before.st_mtime_ns
    assert restarts == []


def test_an_absent_pin_file_is_not_created(monkeypatch, tmp_path):
    _workspace(monkeypatch, tmp_path)
    pin = tmp_path / "home/.config/iii-ground-control.env"

    status, result, restarts = _provision(monkeypatch, pin, "real")

    assert status == 0
    assert result["findings"] == []
    assert not pin.exists()
    assert restarts == []


@pytest.mark.parametrize(
    "line, replacement",
    [
        ("III_GC_EXPECTED_RUNTIME_ID=iii-runtime", "III_GC_EXPECTED_RUNTIME_ID=other-runtime"),
        ("III_GC_EXPECTED_SYSTEM_ID=iii-drone", "III_GC_EXPECTED_SYSTEM_ID=other-drone"),
        ("III_GC_EXPECTED_SYSTEM_ID=iii-drone\n", ""),
    ],
)
def test_a_pin_for_another_aircraft_is_left_alone(monkeypatch, tmp_path, line, replacement):
    _workspace(monkeypatch, tmp_path)
    text = PIN.replace(line, replacement)
    pin = _pin(tmp_path, text)

    status, result, restarts = _provision(monkeypatch, pin, "real")

    assert status == 0
    assert result["findings"] == []
    assert pin.read_text(encoding="utf-8") == text
    assert restarts == []


def test_a_sim_or_missing_profile_pin_is_not_an_aircraft_pin(monkeypatch, tmp_path):
    _workspace(monkeypatch, tmp_path)
    for text in (PIN.replace("=opti_track", "=sim"), PIN.replace("III_GC_EXPECTED_PROFILE=opti_track\n", "")):
        pin = _pin(tmp_path, text)
        status, result, _ = _provision(monkeypatch, pin, "real")
        assert status == 0 and result["findings"] == []
        assert pin.read_text(encoding="utf-8") == text


def test_a_preview_names_the_change_without_writing_it(monkeypatch, tmp_path):
    _workspace(monkeypatch, tmp_path)
    pin = _pin(tmp_path)

    status, result, restarts = _provision(monkeypatch, pin, "hil", "--dry-run")

    assert status == 0, result
    assert result["code"] == "III_DEVELOPER_HOST_PREVIEW"
    assert result["findings"][0]["message"].startswith(
        "Would update the ground-control GUI pin: III_GC_EXPECTED_PROFILE from 'opti_track' to 'hil'"
    )
    assert pin.read_text(encoding="utf-8") == PIN
    assert restarts == []


def test_the_update_keeps_quotes_comments_export_symlinks_and_mode(tmp_path):
    text = (
        "export III_GC_EXPECTED_RUNTIME_ID='iii-runtime'\n"
        'III_GC_EXPECTED_SYSTEM_ID="iii-drone"  # the lab quad\n'
        'export III_GC_EXPECTED_PROFILE="opti_track" # changed by provisioning\r\n'
        "III_GC_FRONTEND_PORT=5173"
    )
    real = _pin(tmp_path, text, mode=0o600)
    link = tmp_path / "link.env"
    link.symlink_to(real)

    update = gc_pin.update_profile(link, profile="real", runtime_id="iii-runtime", system_id="iii-drone")

    assert update.status == "updated" and update.previous == "opti_track"
    assert link.is_symlink()
    assert real.read_bytes().decode() == text.replace('"opti_track"', '"real"')
    assert stat.S_IMODE(real.stat().st_mode) == 0o600
    assert gc_pin.read_pin(real)["III_GC_EXPECTED_PROFILE"] == "real"


def test_the_provisioned_identity_is_read_from_the_checkouts_template():
    from iii.host import _provisioned_identity

    workspace = Path(__file__).resolve().parents[3]
    if not (workspace / "deployment/ansible").is_dir():
        pytest.skip("not inside the III workspace")
    assert _provisioned_identity(workspace) == ("iii-runtime", "iii-drone")


# --- iii gc start/restart/status: a stale pin is reported with its fix ---


def _launcher(root: Path) -> None:
    path = root / gc.LAUNCHER
    path.parent.mkdir(parents=True)
    path.write_text('#!/usr/bin/env bash\necho "launcher $*"\n')


def _gc_args(root: Path, pin: Path, action: str, *, host: str | None = "iii.local") -> argparse.Namespace:
    from iii import stored_host

    environment = {
        "III_GC_INSTALL_ROOT": str(root), "PATH": "/usr/bin:/bin", "HOME": str(root),
        "III_GC_ENV_FILE": str(pin),
    }
    if host is not None:
        # The aircraft is this computer's stored host (iii host set).
        stored_host.write(host, set_by="test", environment=environment)
    return argparse.Namespace(gc_action=action, _iii_environment=environment)


def _live(monkeypatch, identity):
    calls = []

    def live_identity(host, port):
        calls.append((host, port))
        if isinstance(identity, Exception):
            raise identity
        return identity

    monkeypatch.setattr(gc_pin, "_live_identity", live_identity)
    return calls


REAL = {"runtime_id": "iii-runtime", "host_label": "iii-drone", "profile": "real"}


@pytest.mark.parametrize("action", ["status", "start", "restart"])
def test_gc_says_plainly_when_the_pin_differs_from_the_aircraft(monkeypatch, tmp_path, action):
    _launcher(tmp_path)
    pin = _pin(tmp_path)
    calls = _live(monkeypatch, REAL)

    result = gc.lifecycle(_gc_args(tmp_path, pin, action))

    assert calls == [("iii.local", "8765")]
    assert result.outcome == Outcome.WARNING
    assert [(f.code, f.severity) for f in result.findings] == [("III_GC_PIN_MISMATCH", "warning")]
    assert result.findings[0].message == (
        "The GUI will refuse the aircraft at iii.local: III_GC_EXPECTED_PROFILE is 'opti_track' but "
        f"the aircraft reports 'real' (pinned in {pin}). If this is the intended aircraft, set "
        f"III_GC_EXPECTED_PROFILE=real in {pin} and run 'iii gc restart', or rerun "
        "'iii host provision --host iii.local --profile real' from this computer, which updates "
        "the profile pin."
    )
    if action != "status":
        assert "it will refuse the aircraft until its pin is fixed" in result.summary
    assert "Warnings:" in result.render_human()


def test_gc_status_names_only_the_id_edit_for_another_aircraft(monkeypatch, tmp_path):
    _launcher(tmp_path)
    pin = _pin(tmp_path)
    _live(monkeypatch, {**REAL, "profile": "opti_track", "host_label": "other-drone"})

    result = gc.lifecycle(_gc_args(tmp_path, pin, "status"))

    message = result.findings[0].message
    assert "III_GC_EXPECTED_SYSTEM_ID is 'iii-drone' but the aircraft reports 'other-drone'" in message
    assert "set III_GC_EXPECTED_SYSTEM_ID=other-drone in" in message
    assert "iii host provision" not in message


def test_gc_status_is_quiet_when_the_pin_matches(monkeypatch, tmp_path):
    _launcher(tmp_path)
    pin = _pin(tmp_path, PIN.replace("=opti_track", "=real"))
    _live(monkeypatch, REAL)

    result = gc.lifecycle(_gc_args(tmp_path, pin, "status"))

    assert result.outcome == Outcome.SUCCESS
    assert result.findings == ()


def test_gc_status_notes_an_unreachable_aircraft_without_failing(monkeypatch, tmp_path):
    _launcher(tmp_path)
    pin = _pin(tmp_path)
    _live(monkeypatch, RuntimeError("Runtime API unavailable"))

    result = gc.lifecycle(_gc_args(tmp_path, pin, "status"))

    assert result.outcome == Outcome.SUCCESS
    assert [(f.code, f.severity) for f in result.findings] == [("III_GC_PIN_UNCHECKED", "info")]


def test_gc_compares_the_pin_with_the_stored_host_and_says_when_none_is_set(monkeypatch, tmp_path):
    _launcher(tmp_path)
    pin = _pin(tmp_path, PIN.replace("=opti_track", "=real"))
    calls = _live(monkeypatch, REAL)

    gc.lifecycle(_gc_args(tmp_path, pin, "status", host="10.42.0.15"))
    assert calls == [("10.42.0.15", "8765")]

    calls.clear()
    (tmp_path / ".config/iii/host.json").unlink()
    result = gc.lifecycle(_gc_args(tmp_path, pin, "status", host=None))
    assert calls == []
    assert [(f.code, f.severity) for f in result.findings] == [("III_GC_PIN_UNCHECKED", "info")]
    assert "no host is set on this computer" in result.findings[0].message


def test_gc_does_not_look_for_an_aircraft_without_an_aircraft_pin(monkeypatch, tmp_path):
    _launcher(tmp_path)
    calls = _live(monkeypatch, REAL)

    absent = gc.lifecycle(_gc_args(tmp_path, tmp_path / "absent.env", "status"))
    sim = gc.lifecycle(_gc_args(tmp_path, _pin(tmp_path, PIN.replace("=opti_track", "=sim")), "start"))
    stop = gc.lifecycle(_gc_args(tmp_path, _pin(tmp_path), "stop"))

    assert calls == []
    assert absent.findings == sim.findings == stop.findings == ()


def test_the_running_gui_is_found_by_the_proxy_port_in_the_pin_file(monkeypatch, tmp_path):
    pin = _pin(tmp_path, PIN.replace("III_GC_PROXY_PORT=8780", "III_GC_PROXY_PORT=8790"))
    urls = []

    def urlopen(url, timeout):
        urls.append(url)
        raise OSError("connection refused")

    monkeypatch.setattr(gc, "urlopen", urlopen)
    environment = {"III_GC_ENV_FILE": str(pin), "III_GC_INSTALL_ROOT": str(tmp_path)}

    assert gc.restart_if_running(environment, None) == ("not_running", "")
    assert urls == ["http://127.0.0.1:8790/health"]
