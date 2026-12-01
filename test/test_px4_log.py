import argparse
from datetime import datetime, timezone
import io
import json
import time

import pytest

from iii import px4_log
from iii.result import Outcome


class _Stream(io.StringIO):
    def __init__(self, tty=False):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


def _args(tmp_path, command="pull", **overrides):
    values = dict(
        host="pi.example", user="iii", dest=str(tmp_path / "px4-logs"), latest=False,
        id=None, since=None, repull=False, force=False, px4_log_command=command,
        _iii_progress_stream=_Stream(),
    )
    values.update(overrides)
    return argparse.Namespace(**values)




@pytest.fixture
def copenhagen(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Copenhagen")
    time.tzset()
    yield
    monkeypatch.delenv("TZ")
    time.tzset()


def test_own_and_qgroundcontrol_names_carry_dates(copenhagen):
    assert px4_log._name_date("2026-11-30_17-03-28Z.ulg") == datetime(2026, 11, 30, 17, 3, 28, tzinfo=timezone.utc)
    # QGroundControl writes the ground computer's local time (CET = UTC+1).
    assert px4_log._name_date("log_27_2026-11-30-11-24-16.ulg") == datetime(2026, 11, 30, 10, 24, 16, tzinfo=timezone.utc)
    assert px4_log._name_date("flight.ulg") is None


STAGED = [
    px4_log.StagedLog("opti_track/px4-logs/2026-10-08/2026-10-08_13-20-12Z.ulg", 100, 0.0),
    px4_log.StagedLog("opti_track/px4-logs/2026-11-30/2026-11-30_10-07-46Z.ulg", 300, 0.0),
    px4_log.StagedLog("opti_track/px4-logs/2026-12-01/2026-12-01_13-37-22Z.ulg.part", 40, 0.0),
]


def _staged_pi(monkeypatch, staged=STAGED, *, damaged=()):
    copied = []
    monkeypatch.setattr(px4_log, "read_staged", lambda args: list(staged))

    def copy_staged(args, log, target, on_bytes):
        copied.append(log.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\0" * (log.size - (1 if log.path in damaged else 0)))
        on_bytes(log.size)

    monkeypatch.setattr(px4_log, "copy_staged", copy_staged)
    return copied


def _here(tmp_path, log):
    path = tmp_path / "px4-logs" / log.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * log.size)
    return path


def test_list_shows_the_staged_logs_and_what_is_here(monkeypatch, tmp_path):
    _staged_pi(monkeypatch)
    _here(tmp_path, STAGED[0])
    result = px4_log.list_logs(_args(tmp_path, command="list"))
    human = result.render_human()
    assert result.summary.startswith("2 PX4 logs staged on pi.example (opti_track, 0.0 MB); 1 already in")
    rows = [line for line in human.splitlines() if line.startswith("2026-")]
    assert rows[0].startswith("2026-10-08_13-20-12Z") and rows[0].endswith("yes")
    assert rows[1].endswith("-") and rows[2].endswith("staging now")
    assert "1 log (0.0 MB) not on this computer yet." in human
    assert "iii px4 log pull --host pi.example" in human


def test_pull_mirrors_the_staged_tree(monkeypatch, tmp_path):
    copied = _staged_pi(monkeypatch)
    _here(tmp_path, STAGED[0])
    args = _args(tmp_path)
    result = px4_log.pull_logs(args)
    assert result.outcome is Outcome.SUCCESS, result.render_human()
    assert copied == [STAGED[1].path]  # not the one here, not the one being staged
    assert (tmp_path / "px4-logs" / STAGED[1].path).stat().st_size == 300
    assert not list((tmp_path / "px4-logs").rglob("*.part"))
    assert "Pulled 1 log (0.0 MB) into" in result.summary and "1 were already there" in result.summary
    assert "Pi → here" in args._iii_progress_stream.getvalue()
    assert px4_log.pull_logs(_args(tmp_path)).code == "III_PX4_LOG_UP_TO_DATE"
    assert px4_log.pull_logs(_args(tmp_path, latest=True, repull=True)).code == "III_PX4_LOG_PULLED"


def test_a_copy_of_the_wrong_size_is_discarded(monkeypatch, tmp_path):
    _staged_pi(monkeypatch, STAGED[:1], damaged=(STAGED[0].path,))
    result = px4_log.pull_logs(_args(tmp_path))
    assert result.outcome is Outcome.FAILED
    assert not (tmp_path / "px4-logs" / STAGED[0].path).exists()


def test_unreachable_pi_is_reported_with_a_next_step(monkeypatch, tmp_path):
    def fail(args):
        raise px4_log.PiError("ssh: connect to host pi.example port 22: No route to host")
    monkeypatch.setattr(px4_log, "read_staged", fail)
    result = px4_log.list_logs(_args(tmp_path, command="list"))
    assert result.outcome is Outcome.FAILED
    assert "No route to host" in result.findings[0].message


def test_workspace_from_the_installed_checkout(monkeypatch, tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    install = tmp_path / "gc"
    install.mkdir()
    (install / "install.json").write_text(json.dumps({"checkout": {"checkout": str(checkout)}}))
    monkeypatch.chdir(tmp_path)
    assert px4_log.workspace_root({"III_GC_INSTALL_ROOT": str(install)}) == checkout
    assert px4_log.workspace_root({}) is None


def test_terminal_progress_updates_in_place_and_estimates_only_when_settled():
    stream = _Stream(tty=True)
    progress = px4_log.Progress(stream)
    early = px4_log._stage_line("  [1/1] x", "PX4 → Pi", 1000, 1_000_000, 0.0, 0.5)
    progress.update(early)
    later = px4_log._stage_line("  [1/1] x", "PX4 → Pi", 500_000, 1_000_000, 0.0, 2.0)
    progress.update(later)
    progress.line("done")
    assert "estimating" in early and "2 s left" in later
    assert stream.getvalue().count("\r") >= 3 and stream.getvalue().endswith("done\n")


def _vehicle(monkeypatch, clock):
    from iii import runtime_api_client

    monkeypatch.setattr(
        runtime_api_client.RuntimeApiClient, "vehicle_status",
        lambda self: {"latest": {"command_transport": {"px4_clock": clock}}},
    )


def test_list_notes_an_unsynchronized_px4_clock(monkeypatch, tmp_path):
    _staged_pi(monkeypatch)
    _vehicle(monkeypatch, {"enabled": True, "source": "unsynchronized",
                           "detail": "PX4 is 17 h 20 min behind of UTC; the onboard clock is not a UTC source yet"})
    human = px4_log.list_logs(_args(tmp_path, command="list")).render_human()
    assert "Notes:" in human and "17 h 20 min behind" in human
    assert "[III_PX4_CLOCK_UNSYNCHRONIZED]" in human


def test_list_is_quiet_when_px4_keeps_utc_or_the_api_is_older(monkeypatch, tmp_path):
    _staged_pi(monkeypatch)
    _vehicle(monkeypatch, {"enabled": True, "source": "in sync", "detail": "PX4 is 0.2 s ahead of UTC"})
    assert "Notes:" not in px4_log.list_logs(_args(tmp_path, command="list")).render_human()
    _vehicle(monkeypatch, None)
    assert "Notes:" not in px4_log.list_logs(_args(tmp_path, command="list")).render_human()


