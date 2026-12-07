"""``iii deploy build``: the cross-build of ``iii deploy dev --build`` without deploying.

The cross-build runner (``developer_deploy._run``) is faked; it writes the
console log and colcon's events.log the real script would, so the live
progress and the result read recorded-looking output. No real build runs.
"""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from iii import developer_deploy, host_resolution, vehicle_gate
from iii.__main__ import build_parser, main
from iii.runner import inventory_parser


QUEUED = """\
[0.000213] (dynmsg) JobQueued: {'identifier': 'dynmsg', 'dependencies': OrderedDict()}
[0.000268] (iii_drone_interfaces) JobQueued: {'identifier': 'iii_drone_interfaces', 'dependencies': OrderedDict()}
[0.000394] (iii_drone_core) JobQueued: {'identifier': 'iii_drone_core', 'dependencies': OrderedDict({'iii_drone_interfaces': '/home/iii/ws/install'})}
[0.000406] (iii_drone_mission) JobQueued: {'identifier': 'iii_drone_mission', 'dependencies': OrderedDict({'dynmsg': '/home/iii/ws/install', 'iii_drone_interfaces': '/home/iii/ws/install', 'iii_drone_core': '/home/iii/ws/install'})}
"""

WORK = """\
[0.000484] (iii_drone_interfaces) JobStarted: {'identifier': 'iii_drone_interfaces'}
[0.016880] (dynmsg) JobStarted: {'identifier': 'dynmsg'}
[0.300000] (dynmsg) StdoutLine: {'line': b'[100%] Built target dynmsg\\n'}
[0.485919] (dynmsg) JobEnded: {'identifier': 'dynmsg', 'rc': 0}
[2.100000] (iii_drone_interfaces) StdoutLine: {'line': b'[  3%] Generating C code for ROS interfaces\\n'}
[86.00000] (iii_drone_interfaces) JobEnded: {'identifier': 'iii_drone_interfaces', 'rc': 0}
[86.10000] (iii_drone_core) JobStarted: {'identifier': 'iii_drone_core'}
[88.277092] (iii_drone_core) StdoutLine: {'line': b'[ 20%] Building CXX object CMakeFiles/iii_drone_lib.dir/src/perception/single_line.cpp.o\\n'}
"""

CONSOLE_OK = """\
Cross-building ARM64 runtime with iii-arm64-cross-builder:p1 (at most 4 CPUs, 7g memory)
Starting >>> iii_drone_interfaces
Starting >>> dynmsg
Finished <<< dynmsg [0.47s]
Finished <<< iii_drone_interfaces [1min 26s]
Starting >>> iii_drone_core
Finished <<< iii_drone_core [1min 48s]
Starting >>> iii_drone_mission
Finished <<< iii_drone_mission [3min 44s]

Summary: 4 packages finished [7min 2s]
Building Micro XRCE-DDS Agent
[100%] Built target MicroXRCEAgent
-- Up-to-date: /home/iii/ws/install/lib/libmicroxrcedds_agent.so.2.4.3
Relocating install metadata
ARM64 install ready: /tmp/arm64-cross/install
"""

CONSOLE_FAILED = """\
Cross-building ARM64 runtime with iii-arm64-cross-builder:p1 (at most 4 CPUs, 7g memory)
Starting >>> iii_drone_interfaces
Starting >>> dynmsg
Finished <<< dynmsg [0.47s]
Finished <<< iii_drone_interfaces [1min 26s]
Starting >>> iii_drone_core
--- stderr: iii_drone_core
/home/iii/ws/src/III-Drone-Core/src/perception/powerline.cpp:42:5: error: 'Foo' was not declared in this scope
---
Failed   <<< iii_drone_core [12.3s, exited with code 2]
Aborted  <<< iii_drone_mission [3.1s]

Summary: 2 packages finished [1min 40s]
  1 package failed: iii_drone_core
"""


def _workspace(tmp_path: Path) -> Path:
    for relative in ("deployment", "scripts/build", "src/pkg", "setup", "tools", "cc_ws"):
        (tmp_path / relative).mkdir(parents=True, exist_ok=True)
    return tmp_path


@pytest.fixture
def no_pi(monkeypatch):
    """Any Pi contact (gate, name resolution, SSH/rsync, socket probe) fails the test."""

    def forbidden(*_args, **_kwargs):
        raise AssertionError("iii deploy build must not contact the Pi")

    monkeypatch.setattr(vehicle_gate, "evaluate", forbidden)
    monkeypatch.setattr(host_resolution, "resolve", forbidden)
    monkeypatch.setattr(developer_deploy, "_reachable_canonical_peer", forbidden)
    monkeypatch.setattr(developer_deploy, "_remote_command", forbidden)
    monkeypatch.setattr(developer_deploy, "socket", SimpleNamespace(create_connection=forbidden))


class FakeCrossBuild:
    """Records every command and plays a recorded cross-build into its logs."""

    def __init__(self, cross_output: Path, *, console: str, returncode: int = 0, install: bool = True):
        self.cross_output = cross_output
        self.console = console
        self.returncode = returncode
        self.install = install
        self.calls: list[list[str]] = []
        self.builds = 0

    def __call__(self, command, *, dry_run, monitor=None, log_path=None, **_kwargs):
        self.calls.append(list(command))
        if command[0].endswith("cross_compile_arm64.sh"):
            self.builds += 1
            build = self.cross_output / "log" / f"build_2026-12-07_10-00-{self.builds:02d}"
            build.mkdir(parents=True)
            (build / "events.log").write_text(QUEUED + WORK, encoding="utf-8")
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            Path(log_path).write_text(self.console, encoding="utf-8")
            if self.install and self.returncode == 0:
                (self.cross_output / "install").mkdir(parents=True, exist_ok=True)
                (self.cross_output / "install" / "setup.bash").write_text("# test\n", encoding="utf-8")
        if monitor is not None:
            monitor.poll()
            monitor.close(self.returncode)
        return {
            "command": list(command),
            "returncode": self.returncode if command[0].endswith("cross_compile_arm64.sh") else 0,
            "stdout": "",
            "stderr": "cross-build failed" if self.returncode else "",
            "log": str(log_path),
            "interrupted": False,
        }


def _environment(tmp_path: Path) -> dict[str, str]:
    return {
        "III_DEVELOPER_DEPLOY_RECEIPTS": str(tmp_path / "receipts"),
        "III_CROSS_OUTPUT_DIR": str(tmp_path / "cross-output"),
    }


def test_deploy_build_is_a_read_only_command_in_the_operation_model():
    spec = inventory_parser(build_parser())[("deploy", "build")]
    assert spec.mutating is False
    assert spec.direct_mutation is False


def test_deploy_build_refuses_operation_controls():
    stdout = StringIO()
    status = main(["deploy", "build", "--dry-run", "--json"], stdout=stdout, stderr=StringIO())
    assert status != 0
    assert json.loads(stdout.getvalue())["code"] == "III_OPERATION_NOT_MUTATING"


def test_deploy_build_runs_the_same_cross_build_as_deploy_dev_build(monkeypatch, tmp_path):
    workspace = _workspace(tmp_path / "workspace")
    environment = _environment(tmp_path)
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    fake = FakeCrossBuild(tmp_path / "cross-output", console=CONSOLE_OK)
    monkeypatch.setattr(developer_deploy, "_run", fake)

    developer_deploy.deploy(SimpleNamespace(
        host="10.42.0.14", user="iii", remote_workspace="/home/iii/ws", path=["src"],
        mirror=False, build=True, restart=False, _iii_dry_run=False,
        _iii_environment=environment,
    ))
    dev_build = next(call for call in fake.calls if call[0].endswith("cross_compile_arm64.sh"))

    fake.calls.clear()
    with monkeypatch.context() as isolated:
        isolated.setattr(vehicle_gate, "evaluate", lambda *a, **k: pytest.fail("gate evaluated"))
        result = developer_deploy.build(
            SimpleNamespace(parallel_workers=None, _iii_environment=environment)
        )

    assert result.code == "III_DEVELOPER_BUILD_COMPLETED"
    assert fake.calls == [dev_build]
    assert dev_build == [
        str(workspace / "scripts/build/cross_compile_arm64.sh"),
        "--workspace", str(workspace),
        "--output-dir", str((tmp_path / "cross-output").resolve()),
    ]


def test_parallel_workers_is_passed_to_the_cross_build_script(monkeypatch, tmp_path, no_pi):
    workspace = _workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    fake = FakeCrossBuild(tmp_path / "cross-output", console=CONSOLE_OK)
    monkeypatch.setattr(developer_deploy, "_run", fake)

    result = developer_deploy.build(
        SimpleNamespace(parallel_workers=3, _iii_environment=_environment(tmp_path))
    )

    assert result.code == "III_DEVELOPER_BUILD_COMPLETED"
    assert fake.calls[0][-2:] == ["--parallel-workers", "3"]


def test_deploy_build_reports_packages_duration_and_the_sync_next(monkeypatch, tmp_path, no_pi):
    workspace = _workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    fake = FakeCrossBuild(tmp_path / "cross-output", console=CONSOLE_OK)
    monkeypatch.setattr(developer_deploy, "_run", fake)
    stdout, stderr = StringIO(), StringIO()

    status = main(["deploy", "build"], stdout=stdout, stderr=stderr, environment=_environment(tmp_path))

    assert status == 0
    # One command, and it is the local cross-build: no ssh, rsync or restart.
    assert len(fake.calls) == 1
    assert fake.calls[0][0].endswith("scripts/build/cross_compile_arm64.sh")
    assert not any(call[0] in {"ssh", "rsync", "scp"} for call in fake.calls)

    progress = stderr.getvalue().splitlines()
    assert progress[0].startswith("deploy build: workspace=")
    assert "nothing is sent to the Pi" in progress[0]
    assert any(line.startswith("[start] cross-build log=") for line in progress)
    assert "  [3/4] iii_drone_core rebuilt (1 min 48 s)" in progress
    assert any(line.startswith("[done] cross-build — ") for line in progress)

    output = stdout.getvalue()
    assert "ARM64 runtime cross-built on this computer in " in output
    assert ": 2 of 4 packages rebuilt, 2 up to date. Nothing was sent to the Pi." in output
    assert "rebuilt: iii_drone_core, iii_drone_interfaces" in output
    assert "Micro XRCE-DDS agent: up to date" in output
    assert f"Install tree: {(tmp_path / 'cross-output').resolve() / 'install'}" in output
    assert "\nNext:\n  iii deploy dev --host iii.local --build (changes the system)\n" in output
    assert output.rstrip().splitlines()[-1] == "Result: OK — iii deploy build"
    # The timing record that later estimates (also those of deploy dev --build) use.
    assert (tmp_path / "receipts" / "cross-build-timings.json").is_file()


def test_deploy_build_json_payload_carries_the_totals(monkeypatch, tmp_path, no_pi):
    workspace = _workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    monkeypatch.setattr(
        developer_deploy, "_run", FakeCrossBuild(tmp_path / "cross-output", console=CONSOLE_OK)
    )
    stdout, stderr = StringIO(), StringIO()

    status = main(
        ["deploy", "build", "--json"], stdout=stdout, stderr=stderr, environment=_environment(tmp_path)
    )

    assert status == 0
    assert stderr.getvalue() == ""
    result = json.loads(stdout.getvalue())
    assert result["code"] == "III_DEVELOPER_BUILD_COMPLETED"
    assert result["payload"]["totals"]["cross_build"]["packages_rebuilt"] == [
        "iii_drone_core",
        "iii_drone_interfaces",
    ]
    assert result["next_actions"][0]["command"] == ["iii", "deploy", "dev", "--host", "iii.local", "--build"]


def test_deploy_build_failure_names_the_failed_packages_and_the_log(monkeypatch, tmp_path, no_pi):
    workspace = _workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    fake = FakeCrossBuild(tmp_path / "cross-output", console=CONSOLE_FAILED, returncode=1)
    monkeypatch.setattr(developer_deploy, "_run", fake)
    stdout, stderr = StringIO(), StringIO()

    status = main(["deploy", "build"], stdout=stdout, stderr=stderr, environment=_environment(tmp_path))

    assert status != 0
    assert len(fake.calls) == 1
    output = stdout.getvalue()
    log_dir = (tmp_path / "cross-output").resolve() / "log" / "build_2026-12-07_10-00-01"
    assert (
        f"package iii_drone_core failed; log: {log_dir / 'iii_drone_core' / 'stdout_stderr.log'}"
        in output
    )
    receipts_logs = tmp_path / "receipts" / "logs"
    assert "cross-build exited 1: " in output
    assert f"; log: {receipts_logs}" in output
    assert "Nothing was sent to the Pi." in output
    assert "\nNext:\n  iii deploy build\n" in output
    assert output.rstrip().splitlines()[-1] == "Result: FAILED — iii deploy build · exit 30"
    assert "  [FAILED] iii_drone_core after 12 s (exited with code 2)" in stderr.getvalue().splitlines()


def test_deploy_build_without_an_install_tree_fails_validation(monkeypatch, tmp_path, no_pi):
    workspace = _workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)
    monkeypatch.setattr(
        developer_deploy,
        "_run",
        FakeCrossBuild(tmp_path / "cross-output", console=CONSOLE_OK, install=False),
    )

    result = developer_deploy.build(
        SimpleNamespace(parallel_workers=None, _iii_environment=_environment(tmp_path))
    )

    assert result.code == "III_DEVELOPER_BUILD_FAILED"
    assert any(
        "cross-build output validation exited 31" in finding.message
        and "missing" in finding.message
        for finding in result.findings
    )


def test_interrupted_deploy_build_is_reported(monkeypatch, tmp_path, no_pi):
    workspace = _workspace(tmp_path / "workspace")
    monkeypatch.setattr(developer_deploy, "_workspace", lambda: workspace)

    def interrupted(command, *, log_path=None, monitor=None, **_kwargs):
        if monitor is not None:
            monitor.close(130)
        return {
            "command": list(command), "returncode": 130, "stdout": "", "stderr": "",
            "log": str(log_path), "interrupted": True,
        }

    monkeypatch.setattr(developer_deploy, "_run", interrupted)
    result = developer_deploy.build(
        SimpleNamespace(parallel_workers=None, _iii_environment=_environment(tmp_path))
    )

    assert result.code == "III_DEVELOPER_BUILD_INTERRUPTED"
    assert result.exit_code != 0
