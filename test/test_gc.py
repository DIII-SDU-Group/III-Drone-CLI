import argparse
import io
import stat

from iii import gc
from iii.result import Outcome


def _launcher(root, body):
    path = root / gc.LAUNCHER
    path.parent.mkdir(parents=True)
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _args(root, action, **values):
    environment = {"III_GC_INSTALL_ROOT": str(root), "PATH": "/usr/bin:/bin", "HOME": str(root)}
    return argparse.Namespace(gc_action=action, _iii_environment=environment, **values)


def test_start_runs_the_launcher_streams_its_output_and_reports_the_address(tmp_path):
    _launcher(tmp_path, 'echo "launcher $*"\necho "Ground control ready: http://127.0.0.1:5173"\n')
    stream = io.StringIO()

    result = gc.lifecycle(_args(tmp_path, "start", _iii_progress_stream=stream))

    assert result.outcome == Outcome.SUCCESS
    assert result.code == "III_GC_STARTED"
    assert result.summary == "Ground control is ready: http://127.0.0.1:5173"
    assert "launcher start" in stream.getvalue()


def test_the_frontend_port_follows_the_environment(tmp_path):
    _launcher(tmp_path, "exit 0\n")
    args = _args(tmp_path, "start")
    args._iii_environment["III_GC_FRONTEND_PORT"] = "6000"
    assert gc.lifecycle(args).payload["url"] == "http://127.0.0.1:6000"


def test_a_failed_start_carries_the_launchers_reason(tmp_path):
    _launcher(tmp_path, 'echo "Ground-control startup failed: Docker is not installed." >&2\nexit 2\n')

    result = gc.lifecycle(_args(tmp_path, "start"))

    assert result.outcome == Outcome.FAILED
    assert result.code == "III_GC_LAUNCHER_FAILED"
    assert "Docker is not installed" in result.findings[0].message
    assert result.next_actions[0].command == ("iii", "gc", "logs")


def test_status_and_logs_show_the_launcher_output(tmp_path):
    _launcher(tmp_path, 'echo "output for $*"\n')

    status = gc.lifecycle(_args(tmp_path, "status"))
    logs = gc.lifecycle(_args(tmp_path, "logs", tail=50))

    assert status.payload["display"].strip() == "output for status"
    assert "http://127.0.0.1:5173" in status.summary
    assert logs.payload["display"].strip() == "output for logs --tail 50"


def test_stop(tmp_path):
    _launcher(tmp_path, "exit 0\n")
    assert gc.lifecycle(_args(tmp_path, "stop")).code == "III_GC_STOPPED"


def test_a_missing_install_points_to_the_installer(tmp_path):
    result = gc.lifecycle(_args(tmp_path, "start"))
    assert result.outcome == Outcome.REJECTED
    assert result.code == "III_GC_NOT_INSTALLED"
    assert result.next_actions[0].command == gc.INSTALL_COMMAND


def test_dry_run_runs_nothing(tmp_path):
    marker = tmp_path / "ran"
    _launcher(tmp_path, f"touch {marker}\n")
    result = gc.lifecycle(_args(tmp_path, "start", _iii_dry_run=True))
    assert result.code == "III_GC_DRY_RUN"
    assert not marker.exists()


def test_the_commands_are_registered_without_a_confirmation_prompt():
    from iii.__main__ import build_parser
    from iii.runner import inventory_parser

    inventory = inventory_parser(build_parser())
    for action in ("start", "stop", "restart", "status", "logs"):
        spec = inventory[("gc", action)]
        assert not spec.mutating
        assert spec.direct_mutation == (action in {"start", "stop", "restart"})
