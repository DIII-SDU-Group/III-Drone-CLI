"""``iii flight-data verify``, the record lines of the pull report, the
deployment and build stamps and the software line of ``iii system status``."""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path

from iii import developer_deploy, flight_data_commands as fdc, system
from iii.result import Outcome

from test_flight_data import NOW, _args, _complete_flight, _mcap


def _verify(tmp_path, flights, **overrides):
    return fdc.verify(_args(tmp_path, **overrides))


def test_verify_passes_a_complete_record(monkeypatch, tmp_path):
    flight = _complete_flight(tmp_path / "mirror", "2026-12-02_10-00-00Z")
    monkeypatch.setattr(fdc, "read_flights", lambda args: ([flight], NOW))
    monkeypatch.setattr(fdc, "profile_topics", lambda profile, env=None: ["/tf", "/mission/status"])
    result = fdc.verify(_args(tmp_path, name="latest"))
    assert result.outcome is Outcome.SUCCESS, result.render_human()
    human = result.render_human()
    for part in ("software", "parameters", "PX4 parameters", "bag definitions", "missions", "resources", "logs",
                 "runtime"):
        assert f"    {part}" in human


def test_verify_fails_loudly_on_a_record_without_the_new_parts(monkeypatch, tmp_path):
    flight = _complete_flight(tmp_path / "mirror", "2026-12-02_10-00-00Z")
    here = tmp_path / "mirror" / flight.path
    (here / "resources.jsonl").unlink()
    (here / "parameters" / "active.yaml").unlink()
    meta = json.loads((here / "flight.yaml").read_text())
    meta.pop("software")
    (here / "flight.yaml").write_text(json.dumps(meta))
    flight = fdc.Flight(path=flight.path, open=False,
                        files=tuple(sorted((str(p.relative_to(here)), p.stat().st_size) for p in here.rglob("*") if p.is_file())),
                        size=flight.size, partial=False, meta=meta)
    monkeypatch.setattr(fdc, "read_flights", lambda args: ([flight], NOW))
    monkeypatch.setattr(fdc, "profile_topics", lambda profile, env=None: ["/tf", "/mission/status"])
    result = fdc.verify(_args(tmp_path, name="latest"))
    assert result.outcome is Outcome.FAILED
    human = result.render_human()
    assert "software  FAIL  no software version recorded" in human
    assert "parameters FAIL  no parameters/active.yaml" in human
    assert "resources FAIL  no resources.jsonl" in human


def test_verify_reports_flights_on_the_host_that_are_not_here(monkeypatch, tmp_path):
    here = _complete_flight(tmp_path / "mirror", "2026-12-02_10-00-00Z")
    elsewhere = _complete_flight(tmp_path / "host", "2026-12-02_11-00-00Z")
    elsewhere.meta.update(flown=False, takeoffs=0)
    monkeypatch.setattr(fdc, "read_flights", lambda args: ([here, elsewhere], NOW))
    monkeypatch.setattr(fdc, "profile_topics", lambda profile, env=None: ["/tf", "/mission/status"])
    result = fdc.verify(_args(tmp_path, name="latest", all=True))
    assert result.outcome is Outcome.FAILED
    assert "not pulled here (not flown)" in result.render_human()
    assert ("iii", "flight-data", "pull", "--all") in [action.command for action in result.next_actions]


def test_a_topic_without_a_definition_fails_unless_the_side_file_has_it(monkeypatch, tmp_path):
    flight = _complete_flight(tmp_path / "mirror", "2026-12-02_10-00-00Z")
    here = tmp_path / "mirror" / flight.path
    (here / "rosbag" / "rosbag_0.mcap").write_bytes(_mcap(["/tf", "/a/_action/feedback"], undefined={"/a/_action/feedback"}))
    from iii_drone_contracts import flight_record

    checks = {check.part: check for check in flight_record.verify_flight(here)}
    assert checks["bag definitions"].level == flight_record.FAIL
    assert "/a/_action/feedback" in checks["bag definitions"].text
    (here / "rosbag_definitions.json").write_text(json.dumps({"types": {"pkg/msg/T2": "uint8 x\n"}}))
    checks = {check.part: check for check in flight_record.verify_flight(here)}
    assert checks["bag definitions"].level == flight_record.OK
    assert "1 topic(s) defined only in rosbag_definitions.json" in checks["bag definitions"].text


def test_recording_health_names_every_reason():
    from iii_drone_contracts.flight_record import recording_health

    assert recording_health({"booted": False}) == []
    healthy = {"booted": True, "flight": "f", "recording": {"active": True, "subscribed": ["/x"]},
               "free_bytes": 50e9, "required_topics": {"/x": 0.1}}
    assert recording_health(healthy) == []
    reasons = recording_health({"booted": True, "flight": None, "recording": {"active": False},
                                "free_bytes": 1e9, "required_topics": {"/x": None, "/y": 9.0}})
    assert reasons == ["no open flight record", "the rosbag recorder is not running", "1.0 GB free for flight data, "
                       "below 5.0 GB", "no message on /x", "no message on /y for 9 s"]
    unsubscribed = dict(healthy, recording={"active": True, "subscribed": []})
    assert recording_health(unsubscribed) == ["the recorder has not subscribed to /x"]


# -- the stamps -------------------------------------------------------------------


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_the_deployment_stamp_merges_each_deployment_on_the_host(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "src" / "pkg").mkdir(parents=True)
    (workspace / "src" / "pkg" / "a.py").write_text("x = 1\n")
    _git(workspace, "init", "-q")
    _git(workspace, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(workspace, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c")
    (workspace / "src" / "pkg" / "a.py").write_text("x = 2\n")  # dirty: recorded, never refused
    version = developer_deploy._workspace_version(workspace)
    assert version["dirty"] and version["dirty_paths"] == ["src/pkg/a.py"] and version["diff_sha256"]
    from iii_drone_contracts.software_version import deployment_record

    host = tmp_path / "pi"
    for when, paths in (("2026-12-09T10:00:00Z", ["setup", "src/pkg"]), ("2026-12-09T11:00:00Z", ["setup"])):
        record = deployment_record(version, deployed_at=when, host="laptop", user="ffn", synced_paths=paths)
        subprocess.run(shlex.split(developer_deploy._deployment_stamp_command(str(host), record)), check=True,
                       capture_output=True)
    stamp = json.loads((host / ".iii-deployment" / "stamp.json").read_text())
    assert stamp["deployment"]["deployed_at"] == "2026-12-09T11:00:00Z"
    assert stamp["previous_deployed_at"] == "2026-12-09T10:00:00Z"
    assert stamp["components"]["src/pkg"]["dirty_paths"] == ["src/pkg/a.py"]
    assert stamp["components"]["src/pkg"]["deployed_at"] == "2026-12-09T10:00:00Z"
    assert len((host / ".iii-deployment" / "history.jsonl").read_text().splitlines()) == 2


def test_the_build_stamp_travels_with_the_install(tmp_path):
    install = tmp_path / "install"
    install.mkdir()
    developer_deploy._write_build_stamp(install, {"commit": "c" * 40, "describe": "ccc"})
    stamp = json.loads((install / developer_deploy.BUILD_STAMP_NAME).read_text())
    assert stamp["version"]["describe"] == "ccc" and stamp["built_at"] and stamp["built_on"]


def test_a_workspace_without_git_is_unknown_not_refused(tmp_path):
    version = developer_deploy._workspace_version(tmp_path)
    assert version["available"] is False and "not a git workspace" in version["error"]


def test_system_status_shows_the_software():
    line = system._software_line({"summary": "abc1234-dirty (1 dirty path, diff 12)", "deployed_at": "2026-12-09T10:00:00Z",
                                  "deployed_from": {"host": "laptop"}, "build": "abc1234"})
    assert line == ("Software: abc1234-dirty (1 dirty path, diff 12), deployed 2026-12-09T10:00:00Z from laptop; "
                    "install built from abc1234")
    assert system._software_line(None) is None
