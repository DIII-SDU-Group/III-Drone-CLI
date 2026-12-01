import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
import time

import pytest

from iii import px4_log, vehicle_gate
from iii.px4_log import LogEntry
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


ENTRIES = [
    LogEntry(0, "2026-11-30T10:07:46Z", 300),  # PX4 reuses ids: id 0 is recent
    LogEntry(3, "2026-10-08T13:20:12Z", 100),
    LogEntry(9, "2026-10-08T17:54:06Z", 200),
]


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


def test_a_log_is_present_by_size_and_date(tmp_path, copenhagen):
    entry = LogEntry(27, "2026-11-30T10:24:16Z", 37421056)
    qgc = (tmp_path / "log_27_2026-11-30-11-24-16.ulg", 37421056, px4_log._name_date("log_27_2026-11-30-11-24-16.ulg"))
    other_day = (tmp_path / "2026-10-01_10-00-00Z.ulg", 37421056, px4_log._name_date("2026-10-01_10-00-00Z.ulg"))
    undated = (tmp_path / "flight.ulg", 37421056, None)
    wrong_size = (tmp_path / "x.ulg", 5, None)
    assert px4_log.already_pulled(entry, [qgc]) == qgc[0]
    assert px4_log.already_pulled(entry, [other_day]) is None
    assert px4_log.already_pulled(entry, [undated]) == undated[0]
    assert px4_log.already_pulled(entry, [wrong_size]) is None


def test_file_names_sort_by_date_and_survive_a_missing_date():
    assert LogEntry(33, "2026-11-30T17:03:28Z", 1).file_name == "2026-11-30_17-03-28Z.ulg"
    assert LogEntry(4, "1970-01-01T00:00:00Z", 512).file_name == "log_id4_512.ulg"


def test_latest_is_the_newest_by_date_not_the_highest_id(tmp_path):
    to_pull, skipped, problems = px4_log._selection(_args(tmp_path, latest=True), list(ENTRIES), [])
    assert [e.id for e in to_pull] == [0]
    assert not skipped and not problems


def test_selection_by_id_since_and_existing_logs(tmp_path):
    present = [(tmp_path / "a.ulg", 200, None)]
    to_pull, skipped, problems = px4_log._selection(_args(tmp_path, id=[9, 3, 42]), list(ENTRIES), present)
    assert [e.id for e in to_pull] == [3]  # oldest first
    assert [e.id for e, _ in skipped] == [9]
    assert problems == ["PX4 has no log 42"]
    to_pull, _, _ = px4_log._selection(_args(tmp_path, since="2026-11-01"), list(ENTRIES), [])
    assert [e.id for e in to_pull] == [0]
    to_pull, skipped, _ = px4_log._selection(_args(tmp_path, id=[9], repull=True), list(ENTRIES), present)
    assert [e.id for e in to_pull] == [9] and not skipped


def _fake_pi(monkeypatch, entries, *, damaged_ids=(), helper_error_ids=()):
    calls = {"removed": [], "helper": []}
    contents = {e.id: bytes([e.id % 251]) * e.size for e in entries}
    monkeypatch.setattr(vehicle_gate, "evaluate",
                        lambda *a, **k: vehicle_gate.RestartGate(True, "opti_track", "the aircraft is disarmed and landed"))
    monkeypatch.setattr(px4_log, "fetch_entries", lambda args: list(entries))

    def run_helper(args, helper_args):
        calls["helper"].append(list(helper_args))
        log_id = int(helper_args[1])
        if log_id in helper_error_ids:
            yield {"event": "error", "message": "TIMEOUT"}
            return
        for fraction in (0.0, 0.5, 1.0):
            yield {"event": "progress", "fraction": fraction}
        data = contents[log_id]
        yield {"event": "pulled", "id": log_id, "path": f"/staging/log_{log_id}.ulg",
               "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def copy_from_pi(args, remote_path, destination, on_bytes):
        log_id = int(remote_path.rsplit("_", 1)[1].split(".")[0])
        data = contents[log_id]
        if log_id in damaged_ids:
            data = data[:-1] + b"x"
        destination.write_bytes(data)
        on_bytes(len(data))
        return hashlib.sha256(data).hexdigest()

    monkeypatch.setattr(px4_log, "run_helper", run_helper)
    monkeypatch.setattr(px4_log, "copy_from_pi", copy_from_pi)
    monkeypatch.setattr(px4_log, "remove_on_pi", lambda args, path: calls["removed"].append(path))
    return calls


def test_pull_fetches_missing_logs_verifies_and_cleans_up(monkeypatch, tmp_path):
    calls = _fake_pi(monkeypatch, ENTRIES)
    destination = tmp_path / "px4-logs"
    destination.mkdir()
    (destination / "log_9_2026-10-08-19-54-06.ulg").write_bytes(b"\0" * 200)  # pulled by QGroundControl
    args = _args(tmp_path)
    result = px4_log.pull_logs(args)
    assert result.outcome is Outcome.SUCCESS, result.render_human()
    assert sorted(p.name for p in destination.iterdir()) == [
        "2026-10-08_13-20-12Z.ulg", "2026-11-30_10-07-46Z.ulg", "log_9_2026-10-08-19-54-06.ulg"]
    assert not list(destination.glob("*.part"))
    assert calls["removed"] == ["/staging/log_3.ulg", "/staging/log_0.ulg"]
    assert "Pulled 2 logs (0.0 MB) into" in result.summary and "1 were already there" in result.summary
    progress = args._iii_progress_stream.getvalue()
    assert "Pulling 2 logs" in progress and "1 already there" in progress
    assert "PX4 → Pi" in progress
    assert "→ 2026-11-30_10-07-46Z.ulg" in progress
    assert result.render_human().splitlines()[-1].startswith("Result: OK — iii px4 log pull on pi.example")


def test_a_damaged_copy_is_discarded_and_reported(monkeypatch, tmp_path):
    calls = _fake_pi(monkeypatch, ENTRIES, damaged_ids=(3,))
    result = px4_log.pull_logs(_args(tmp_path))
    assert result.outcome is Outcome.PARTIAL
    assert any("arrived damaged" in f.message for f in result.findings)
    destination = tmp_path / "px4-logs"
    assert not (destination / "2026-10-08_13-20-12Z.ulg").exists()
    assert not list(destination.glob("*.part"))
    assert "/staging/log_3.ulg" in calls["removed"]
    assert result.next_actions[0].command[:4] == ("iii", "px4", "log", "pull")


def test_every_log_failing_is_a_failure(monkeypatch, tmp_path):
    _fake_pi(monkeypatch, ENTRIES[:1], helper_error_ids=(0,))
    result = px4_log.pull_logs(_args(tmp_path))
    assert result.outcome is Outcome.FAILED
    assert "TIMEOUT" in result.findings[0].message


def test_nothing_to_pull_when_everything_is_here(monkeypatch, tmp_path):
    calls = _fake_pi(monkeypatch, ENTRIES[1:2])
    destination = tmp_path / "px4-logs"
    destination.mkdir()
    (destination / "2026-10-08_13-20-12Z.ulg").write_bytes(b"\0" * 100)
    result = px4_log.pull_logs(_args(tmp_path))
    assert result.outcome is Outcome.SUCCESS
    assert result.summary == "Nothing to pull: the 1 selected logs are already in " + px4_log._shown_path(destination) + "."
    assert calls["helper"] == []


def test_pull_refuses_unless_the_aircraft_is_disarmed_and_landed(monkeypatch, tmp_path):
    monkeypatch.setattr(vehicle_gate, "evaluate",
                        lambda *a, **k: vehicle_gate.RestartGate(False, "opti_track", "the aircraft is armed"))
    monkeypatch.setattr(px4_log, "fetch_entries", lambda args: pytest.fail("must not reach PX4"))
    result = px4_log.pull_logs(_args(tmp_path))
    assert result.outcome is Outcome.REJECTED
    assert "armed" in result.render_human()


def test_list_marks_what_is_on_this_computer(monkeypatch, tmp_path):
    monkeypatch.setattr(px4_log, "fetch_entries", lambda args: list(ENTRIES))
    destination = tmp_path / "px4-logs"
    destination.mkdir()
    (destination / "2026-10-08_17-54-06Z.ulg").write_bytes(b"\0" * 200)
    result = px4_log.list_logs(_args(tmp_path, command="list"))
    human = result.render_human()
    lines = human.splitlines()
    assert lines[0].startswith("PX4 on pi.example has 3 logs")
    rows = [line for line in lines if line.strip().startswith(("0 ", "3 ", "9 "))]
    assert [row.split()[0] for row in rows] == ["3", "9", "0"]  # by date
    assert rows[1].endswith("2026-10-08_17-54-06Z.ulg") and rows[0].endswith("-")
    assert "2 logs (0.0 MB) are not on this computer yet" in human
    assert "iii px4 log pull --host pi.example" in human


def test_unreachable_pi_is_reported_with_a_next_step(monkeypatch, tmp_path):
    def fail(args):
        raise px4_log.PiError("ssh: connect to host pi.example port 22: No route to host")
    monkeypatch.setattr(px4_log, "fetch_entries", fail)
    result = px4_log.list_logs(_args(tmp_path, command="list"))
    assert result.outcome is Outcome.FAILED
    assert "No route to host" in result.findings[0].message
    assert result.next_actions[0].command == ("iii", "px4", "inspect", "--host", "pi.example")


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
    monkeypatch.setattr(px4_log, "fetch_entries", lambda args: list(ENTRIES))
    _vehicle(monkeypatch, {"enabled": True, "source": "unsynchronized",
                           "detail": "PX4 is 17 h 20 min behind of UTC; the onboard clock is not a UTC source yet"})
    human = px4_log.list_logs(_args(tmp_path, command="list")).render_human()
    assert "Notes:" in human and "17 h 20 min behind" in human
    assert "[III_PX4_CLOCK_UNSYNCHRONIZED]" in human


def test_list_is_quiet_when_px4_keeps_utc_or_the_api_is_older(monkeypatch, tmp_path):
    monkeypatch.setattr(px4_log, "fetch_entries", lambda args: list(ENTRIES))
    _vehicle(monkeypatch, {"enabled": True, "source": "in sync", "detail": "PX4 is 0.2 s ahead of UTC"})
    assert "Notes:" not in px4_log.list_logs(_args(tmp_path, command="list")).render_human()
    _vehicle(monkeypatch, None)
    assert "Notes:" not in px4_log.list_logs(_args(tmp_path, command="list")).render_human()
