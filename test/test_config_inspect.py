"""`iii config status|diff|get|history|snapshot`: read-only, against a fake Pi."""

from __future__ import annotations

from io import StringIO
import json
from pathlib import Path

import pytest

from iii import config_inspect, runtime_routing
from iii.__main__ import build_parser, main
from iii.runner import inventory_parser

from config_pi_fakes import values_of
from config_pi_fakes import (  # noqa: F401 - fixtures
    PID_GAINS,
    STICK,
    environment,
    pi,
    real_configuration_unchanged,
    tree_digest,
    workspace,
)

KP = "/control/maneuver_controller/cable_landing_line_pid_along_kp"


def _iii(root: Path, *argv: str) -> tuple[int, dict]:
    out, err = StringIO(), StringIO()
    code = main([*argv, "--json"], stdout=out, stderr=err, environment=environment(root))
    return code, json.loads(out.getvalue())


def _human(root: Path, *argv: str) -> tuple[int, str]:
    out, err = StringIO(), StringIO()
    code = main(list(argv), stdout=out, stderr=err, environment=environment(root))
    return code, out.getvalue() + err.getvalue()


def test_the_commands_run_here_and_read_the_runtime_host():
    specs = inventory_parser(build_parser())
    for path in (("config", "status"), ("config", "diff"), ("config", "get"), ("config", "history"),
                 ("config", "snapshot", "list"), ("config", "snapshot", "pull")):
        assert specs[path].mutating is False, path
        assert not runtime_routing.is_runtime_path(path)
        assert path[:2] in runtime_routing.LOCAL_RUNTIME_PATHS
    assert specs[("config", "adopt")].mutating is True
    assert runtime_routing.is_runtime_path(("config", "sync"))


def test_sync_is_unchanged_and_names_diff_and_adopt(workspace):
    code, out = _human(workspace, "config", "sync", "--help")
    flat = " ".join(out.split())
    assert code == 0
    assert "iii config diff lists the differences" in flat and "iii config adopt goes the other way" in flat
    assert "--mode {keep,defaults}" in flat


def test_status_summarizes_the_profile(pi, workspace):
    pi.pending = {KP: 1.5}
    pi.commit("2026-12-07T10:00:00Z", "gc-browser", {STICK: 0.4}, {STICK: 0.35})
    pi.commit("2026-12-07T10:05:00Z", "remote-cli", {KP: 1.5}, {KP: 1.25})
    code, result = _iii(workspace, "config", "status", "--profile", "opti_track", "--host", "iii.local")
    assert code == 0, result
    payload = result["payload"]
    assert result["code"] == "III_CONFIG_STATUS"
    assert payload["parameter_family"] == "real" and payload["shared_with"] == ["real"]
    assert payload["source"] == "configuration server"
    assert payload["active_set"] == payload["default_set"] == "tracked/default.yaml"
    assert payload["snapshots"] == ["snapshots/lab-2026-12-01.yaml"]
    # The pending roll is the value the next start uses.
    assert sorted(payload["differing"]) == sorted([*PID_GAINS, STICK])
    assert payload["pending_boot_values"] == {KP: 1.5}
    assert payload["last_change"]["name"] == KP and payload["last_change"]["operator"] == "remote-cli"
    assert result["summary"] == (
        "opti_track on iii.local: 4 values differ from the real tracked default; "
        "1 boot-only change pending a restart."
    )
    code, text = _human(workspace, "config", "status", "--profile", "opti_track", "--host", "iii.local")
    assert "Tracked default:   real (src/III-Drone-Configuration/config/parameter_sets/real/tracked/default.yaml), shared with real" in text
    assert "Last applied change: 2026-12-07T10:05:00Z from remote-cli (revision 2): " + KP + " 1.25 -> 1.5" in text


def test_status_of_a_profile_the_server_does_not_run_reads_its_living_set(pi, workspace):
    pi.running = None
    code, result = _iii(workspace, "config", "status", "--profile", "real", "--host", "iii.local")
    assert code == 0, result
    payload = result["payload"]
    assert payload["source"] == "living set" and payload["differing"] == []
    assert payload["pending_boot_values"] is None
    assert "configuration server is not running" in payload["journal_problem"]


def test_status_without_a_profile_uses_what_the_pi_runs(pi, workspace):
    code, result = _iii(workspace, "config", "status", "--host", "iii.local")
    assert result["context"]["profile"] == "opti_track"


def test_an_old_runtime_api_without_the_living_set_route_names_the_deploy(pi, workspace):
    pi.running, pi.living_route = None, False
    code, result = _iii(workspace, "config", "status", "--profile", "real", "--host", "iii.local")
    assert result["outcome"] == "rejected"
    assert "cannot read living sets from disk yet; deploy this workspace" in result["findings"][0]["message"]


def test_diff_against_the_tracked_default_with_filters(pi, workspace):
    pi.commit("2026-12-07T10:00:00Z", "gc-browser", {STICK: 0.4}, {STICK: 0.35})
    code, result = _iii(workspace, "config", "diff", "--profile", "opti_track", "--host", "iii.local")
    assert code == 0, result
    rows = {row["name"]: row for row in result["payload"]["differences"]}
    assert set(rows) == {*PID_GAINS, STICK}
    assert rows[KP]["pi"] == 1.25 and rows[KP]["against"] == 0.0 and rows[KP]["boot_only"] is None
    assert rows[STICK]["last_changed"] == "2026-12-07T10:00:00Z" and rows[STICK]["boot_only"] is None
    assert result["payload"]["path"] == "src/III-Drone-Configuration/config/parameter_sets/real/tracked/default.yaml"
    assert [action["command"][:3] for action in result["next_actions"]] == [
        ["iii", "config", "adopt"], ["iii", "config", "sync"]]

    code, result = _iii(workspace, "config", "diff", "--profile", "opti_track", "--host", "iii.local",
                        "--node", "control/maneuver_controller")
    assert {row["name"] for row in result["payload"]["differences"]} == set(PID_GAINS)
    code, result = _iii(workspace, "config", "diff", "--profile", "opti_track", "--host", "iii.local",
                        "--parameter", "*_along_kd")
    assert [row["name"] for row in result["payload"]["differences"]] == ["/control/maneuver_controller/cable_landing_line_pid_along_kd"]

    code, text = _human(workspace, "config", "diff", "--profile", "opti_track", "--host", "iii.local",
                        "--parameter", KP)
    assert "PARAMETER" in text and "TRACKED REAL" in text
    row = next(line.split() for line in text.splitlines() if line.strip().startswith(KP))
    assert row[:3] == [KP, "1.25", "0.0"] and row[-1] == "-"  # live: no restart


def test_diff_against_a_snapshot_a_file_and_the_other_profile(pi, workspace, tmp_path):
    code, result = _iii(workspace, "config", "diff", "--profile", "opti_track", "--host", "iii.local",
                        "--against", "snapshot:snapshots/lab-2026-12-01.yaml")
    assert code == 0, result
    assert {row["name"] for row in result["payload"]["differences"]} == {*PID_GAINS, STICK}
    assert "download snapshots/lab-2026-12-01.yaml" in pi.calls

    code, result = _iii(workspace, "config", "diff", "--profile", "opti_track", "--host", "iii.local",
                        "--against", "profile:real")
    assert result["payload"]["source"] == "living set"
    assert {row["name"] for row in result["payload"]["differences"]} == {*PID_GAINS, STICK}
    assert "living real None" in pi.calls

    pulled = tmp_path / "lab.yaml"
    pulled.write_text(pi.living["opti_track"]["tracked/default.yaml"])
    code, result = _iii(workspace, "config", "diff", "--profile", "opti_track", "--host", "iii.local",
                        "--against", f"file:{pulled}")
    assert result["payload"]["differences"] == []
    count = len(values_of(pulled.read_text()))
    assert result["summary"].startswith(f"The {count} opti_track parameters on iii.local match ")

    code, result = _iii(workspace, "config", "diff", "--profile", "opti_track", "--host", "iii.local",
                        "--against", "branch:main")
    assert result["outcome"] == "rejected" and "use tracked, snapshot:<id>" in result["findings"][0]["message"]


def test_get_names_and_globs(pi, workspace):
    code, result = _iii(workspace, "config", "get", "/control/maneuver_controller/cable_landing_line_pid_along_k*", STICK,
                        "--profile", "opti_track", "--host", "iii.local")
    assert code == 0, result
    values = {row["name"]: (row["value"], row["tracked"]) for row in result["payload"]["parameters"]}
    assert values == {**{name: (value, 0.0) for name, value in PID_GAINS.items()}, STICK: (0.4, 0.35)}
    code, result = _iii(workspace, "config", "get", "/no/such/*", "--profile", "opti_track", "--host", "iii.local")
    assert result["outcome"] == "rejected" and "matches /no/such/*" in result["findings"][0]["message"]


def test_history_reads_the_journal(pi, workspace):
    pi.commit("2026-12-07T10:00:00Z", "gc-browser", {STICK: 0.4}, {STICK: 0.35})
    pi.commit("2026-12-07T10:05:00Z", "remote-cli", {KP: 1.25}, {KP: 0.0})
    code, result = _iii(workspace, "config", "history", "--profile", "opti_track", "--host", "iii.local")
    assert code == 0, result
    assert [(item["name"], item["previous"], item["value"], item["operator"]) for item in result["payload"]["changes"]] == [
        (STICK, 0.35, 0.4, "gc-browser"), (KP, 0.0, 1.25, "remote-cli")]
    code, result = _iii(workspace, "config", "history", "--profile", "opti_track", "--host", "iii.local",
                        "--parameter", "*cable_landing_line_pid_along*")
    assert [item["name"] for item in result["payload"]["changes"]] == [KP]
    code, text = _human(workspace, "config", "history", "--profile", "opti_track", "--host", "iii.local")
    assert "0.0 -> 1.25 (boot-only)" in text and "remote-cli" in text
    # The journal belongs to the server's profile.
    code, result = _iii(workspace, "config", "history", "--profile", "real", "--host", "iii.local")
    assert result["outcome"] == "rejected" and "it runs opti_track" in result["findings"][0]["message"]


def test_snapshot_list(pi, workspace):
    code, result = _iii(workspace, "config", "snapshot", "list", "--profile", "opti_track", "--host", "iii.local")
    assert code == 0, result
    assert result["payload"]["sets"] == [
        {"id": "snapshots/lab-2026-12-01.yaml", "active": False, "default": False},
        {"id": "tracked/default.yaml", "active": True, "default": True},
    ]
    assert result["summary"] == "opti_track on iii.local has 1 snapshot and 1 tracked set."


def test_snapshot_pull_names_skips_identical_and_never_replaces(pi, workspace):
    destination = workspace / "config-snapshots/opti_track"
    code, result = _iii(workspace, "config", "snapshot", "pull", "--all", "--profile", "opti_track", "--host", "iii.local")
    assert code == 0, result
    assert result["payload"]["pulled"] == ["snapshots/lab-2026-12-01.yaml", "tracked/default.yaml"]
    lab = destination / "snapshots/lab-2026-12-01.yaml"
    assert lab.read_text() == pi.living["opti_track"]["snapshots/lab-2026-12-01.yaml"]
    assert (destination / "tracked/default.yaml").is_file()

    # Again: identical files are skipped.
    code, result = _iii(workspace, "config", "snapshot", "pull", "--all", "--profile", "opti_track", "--host", "iii.local")
    assert result["payload"]["identical"] == ["snapshots/lab-2026-12-01.yaml", "tracked/default.yaml"]
    assert result["payload"]["pulled"] == []

    # The Pi's set changed: the different local file is kept, not replaced.
    pi.set("opti_track", "snapshots/lab-2026-12-01.yaml", **{STICK: 0.5})
    before = lab.read_bytes()
    code, result = _iii(workspace, "config", "snapshot", "pull", "lab-2026-12-01.yaml",
                        "--profile", "opti_track", "--host", "iii.local")
    assert result["outcome"] == "warning" and result["payload"]["kept"] == ["snapshots/lab-2026-12-01.yaml"]
    assert "was kept" in result["findings"][0]["message"]
    assert lab.read_bytes() == before

    # Another profile's sets come from its living tree; --dest elsewhere.
    elsewhere = workspace.parent / "elsewhere"
    code, result = _iii(workspace, "config", "snapshot", "pull", "tracked/default.yaml", "--dest", str(elsewhere),
                        "--profile", "real", "--host", "iii.local")
    assert code == 0 and (elsewhere / "tracked/default.yaml").read_text() == pi.living["real"]["tracked/default.yaml"]
    assert "living real tracked/default.yaml" in pi.calls

    code, result = _iii(workspace, "config", "snapshot", "pull", "snapshots/none.yaml",
                        "--profile", "opti_track", "--host", "iii.local")
    assert result["outcome"] == "rejected" and "has no set snapshots/none.yaml" in result["findings"][0]["message"]
    code, result = _iii(workspace, "config", "snapshot", "pull", "--profile", "opti_track", "--host", "iii.local")
    assert "name the snapshots to pull, or --all" in result["findings"][0]["message"]


def test_pull_paths_keep_the_reference(tmp_path):
    assert config_inspect.pull_path(tmp_path, "snapshots/a.yaml") == tmp_path / "snapshots/a.yaml"
    assert config_inspect.pull_path(tmp_path, "a.yaml") == tmp_path / "snapshots/a.yaml"
    assert config_inspect.pull_path(tmp_path, "tracked/default.yaml") == tmp_path / "tracked/default.yaml"
    for bad in ("../a.yaml", "/etc/a.yaml"):
        with pytest.raises(Exception, match="not a parameter set reference"):
            config_inspect.pull_path(tmp_path, bad)
    target = tmp_path / "x.yaml"
    assert config_inspect.store(target, b"a") == "pulled"
    assert config_inspect.store(target, b"a") == "identical"
    assert config_inspect.store(target, b"b") == "kept" and target.read_bytes() == b"a"


def test_read_only_commands_write_nothing_on_the_pi_or_in_the_checkout(pi, workspace):
    before = tree_digest(workspace / "src")
    living = json.dumps(pi.living, sort_keys=True)
    for argv in (("status",), ("diff",), ("get", KP), ("history",), ("snapshot", "list")):
        code, result = _iii(workspace, "config", *argv, "--profile", "opti_track", "--host", "iii.local")
        assert code == 0, (argv, result)
    assert tree_digest(workspace / "src") == before
    assert json.dumps(pi.living, sort_keys=True) == living
    code, result = _iii(workspace, "config", "status", "--profile", "opti_track", "--dry-run")
    assert result["code"] == "III_OPERATION_NOT_MUTATING"
