import argparse
import subprocess
import sys

from iii.__main__ import build_parser, live_output_command
from iii.runner import CommandSpec, UniversalOptions, invoke


def _print_from_a_child(_args):
    subprocess.run([sys.executable, "-c", "print('live line', flush=True)"], check=True)


def _run(monkeypatch, tmp_path, *, live_output):
    monkeypatch.setenv("CLI_CONFIGURATION", "dev")
    monkeypatch.setenv("III_OPERATION_STATE_DIR", str(tmp_path))
    return invoke(
        args=argparse.Namespace(func=_print_from_a_child),
        spec=CommandSpec(("system", "logs"), mutating=False),
        argv=["system", "logs", "tf"],
        options=UniversalOptions(output="human"),
        live_output=live_output,
    )


def test_a_live_command_writes_to_the_terminal_as_it_runs(monkeypatch, tmp_path, capfd):
    result, _ = _run(monkeypatch, tmp_path, live_output=True)
    assert "live line" in capfd.readouterr().out
    assert "live line" not in str(result.payload.get("display", ""))


def test_other_commands_keep_their_output_in_the_transcript(monkeypatch, tmp_path, capfd):
    result, _ = _run(monkeypatch, tmp_path, live_output=False)
    assert "live line" not in capfd.readouterr().out
    assert "live line" in str(result.payload.get("display", ""))


def test_logs_and_watched_status_are_live():
    parser = build_parser()

    def live(*argv):
        args = parser.parse_args(list(argv))
        return live_output_command(args._iii_command_spec.path, args)

    assert live("system", "logs", "maneuver_controller", "--follow")
    assert live("system", "logs", "maneuver_controller")
    assert live("system", "status", "--watch")
    assert not live("system", "status")
    assert live("system", "daemon", "logs", "--follow")
    assert not live("system", "daemon", "logs")
    assert not live("system", "start")
