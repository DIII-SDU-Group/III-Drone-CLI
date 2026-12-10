from __future__ import annotations

import hashlib
from io import StringIO
import json
from pathlib import Path
import subprocess

import pytest
import yaml

from iii import config_sync, runtime_routing
from iii.__main__ import build_parser, main
from iii.runner import inventory_parser
from iii.runtime_api_client import RuntimeApiError

BATTERY = "/inspection_demo/battery_voltage_threshold_v"
# A boot-only (constant) parameter: pending until its node starts.
QUEUE_SIZE = "/control/maneuver_controller/maneuver_queue_size"
STICK = "/mission/manual_stick_input_threshold"
REPOSITORY = Path(__file__).resolve().parents[3]


def _contract() -> Path:
    from iii_drone_configuration import resolve_installed_contract_root

    return resolve_installed_contract_root()


def _installed_default(family: str) -> dict:
    from iii_drone_configuration import load_installed_contract

    root = _contract()
    contract = load_installed_contract(root).contract
    return yaml.safe_load((root / contract.default_set(family).path).read_text(encoding="utf-8"))


def _workspace(tmp_path: Path, family: str = "real") -> Path:
    """A workspace whose source tracked default is the installed one."""

    workspace = tmp_path / "workspace"
    default = workspace / config_sync.SOURCE_PARAMETER_SETS / family / "tracked/default.yaml"
    default.parent.mkdir(parents=True)
    default.write_text(yaml.safe_dump(_installed_default(family), sort_keys=False))
    profiles = workspace / config_sync.SOURCE_PROFILES
    profiles.parent.mkdir(parents=True)
    profiles.write_text((REPOSITORY / config_sync.SOURCE_PROFILES).read_text(encoding="utf-8"))
    return workspace


def _environment(workspace: Path) -> dict[str, str]:
    return {
        "CLI_CONFIGURATION": "dev",
        "WORKSPACE_DIR": str(workspace),
        "III_CONFIGURATION_CONTRACT_ROOT": str(_contract()),
        "CONFIG_BASE_DIR": str(workspace / ".config"),
        "III_OPERATIONS_ROOT": str(workspace / ".iii/operations"),
        "III_OPERATION_STATE_DIR": str(workspace / ".iii/operations"),
    }


def _seed(workspace: Path, profile: str = "opti_track") -> Path:
    """The living set a first start of the profile leaves behind."""

    from iii_drone_configuration import load_installed_contract, reconcile_simulation_startup

    contract = load_installed_contract(_contract()).contract
    living = workspace / ".config/iii_drone"
    result = reconcile_simulation_startup(
        immutable_root=_contract(),
        writable_state_root=living,
        operations_root=workspace / ".iii/operations",
        runtime_profile=profile,
        target_id=profile,
        release_id=contract.manifest_id,
    )
    assert result.status == "complete"
    return living / "parameter_sets" / profile / "tracked/default.yaml"


def _values(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["/**"]["ros__parameters"]


def _set(path: Path, **values) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["/**"]["ros__parameters"].update(values)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def _invoke(argv: list[str], environment: dict[str, str]) -> tuple[int, dict, str]:
    stdout, stderr = StringIO(), StringIO()
    status = main([*argv, "--json"], stdout=stdout, stderr=stderr, environment=environment)
    return status, json.loads(stdout.getvalue()), stderr.getvalue()


DISARMED = {"source_availability": "available", "freshness": "fresh", "armed": False, "in_air": False}
ARMED = {**DISARMED, "armed": True}
UNKNOWN = {"source_availability": "unavailable", "freshness": "unknown", "armed": None, "in_air": None}


class _Api:
    """This host's Runtime API: the vehicle state and the configuration server."""

    def __init__(self):
        self.vehicle = DISARMED
        self.server_profile = None
        self.revision = 3
        self.bodies = []
        self.reply = None
        self.authority = False  # III shut down: no arming authority
        self.holds = []  # (hold, the living default's bytes at that moment)
        self.watch = None

    def vehicle_status(self):
        if isinstance(self.vehicle, Exception):
            raise self.vehicle
        self.vehicle_reads = getattr(self, "vehicle_reads", 0) + 1
        return self.vehicle

    def configuration_state(self):
        if self.server_profile is None:
            raise RuntimeApiError("Runtime API request failed with HTTP 503: unavailable")
        return {"status": {}, "manifest": {"status": {
            "tuning_runtime_profile": self.server_profile, "tuning_revision": self.revision}}}

    def arming_hold(self, *, hold, name=None, reason=None, lease_s=None, owner=None):
        if isinstance(self.authority, Exception):
            raise self.authority
        self.holds.append((hold, self.watch.read_bytes() if self.watch else None))
        self.hold_requests = getattr(self, "hold_requests", []) + [
            {"hold": hold, "name": name, "reason": reason, "lease_s": lease_s, "owner": owner}]
        held = bool(hold and self.authority)
        return {"authority": self.authority, "held": held,
                "owner": "runtime_api/cli/config_sync/1" if held else None,
                "detail": "held" if held else "III's arming authority has not reported"}

    def configuration_sync_defaults(self, body):
        self.bodies.append(body)
        if self.reply is not None:
            return self.reply(body)
        return {"accepted": True, "message": None, "overridable": None, "result": _server_result(body)}


def _server_result(body, **overrides):
    names = [edit["name"] for edit in body["edits"]]
    result = {
        "schema": "iii.configuration-default-sync-result/v1", "ok": True, "status": "committed",
        "reason": None, "runtime_profile": body["runtime_profile"], "set": "tracked/default.yaml",
        "snapshot": "snapshots/pre_sync_20261209T101500Z.yaml", "selected": True,
        "live": [name for name in names if name != QUEUE_SIZE],
        "pending": [name for name in names if name == QUEUE_SIZE], "not_running": [],
        "restored": None, "revision": body["expected_revision"] + 1, "transaction": None,
    }
    result.update(overrides)
    return result


# The real one; the autouse fixture below replaces it for the other tests.
REAL_BOOTED_PROFILE = config_sync.booted_profile

@pytest.fixture(autouse=True)
def api(monkeypatch, tmp_path):
    fake = _Api()
    monkeypatch.setattr(config_sync, "runtime_api", lambda environment: fake)
    monkeypatch.setattr(config_sync, "RUNTIME_ENV", tmp_path / "no-runtime.env")
    # A booted III's server that does not answer is not waited for here.
    monkeypatch.setattr(config_sync, "SERVER_READY_WAIT_SECONDS", 0.0)
    # III is booted exactly while its (always-on) configuration server runs.
    monkeypatch.setattr(
        config_sync,
        "booted_profile",
        lambda: (fake.server_profile is not None, fake.server_profile),
    )
    return fake


def test_sync_is_a_mutating_runtime_command():
    spec = inventory_parser(build_parser())[("config", "sync")]
    assert spec.mutating is True
    assert runtime_routing.is_runtime_path(("config", "sync"))
    assert runtime_routing.is_runtime_path(("config", "sim", "inspect"))


def test_keep_mode_reports_the_drift_and_writes_nothing(tmp_path, capsys):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    tuned = _values(living)[STICK] + 0.05
    _set(living, **{STICK: tuned})
    before = living.read_bytes()

    status, result, _ = _invoke(
        ["config", "sync", "--profile", "opti_track", "--confirm"], _environment(workspace)
    )

    assert status == 0, result
    assert result["code"] == "III_CONFIG_SYNC_UNCHANGED"
    assert [item["name"] for item in result["payload"]["drift"]] == [STICK]
    assert result["payload"]["changes"] == []
    assert living.read_bytes() == before
    assert not (living.parent.parent / "snapshots").exists()
    assert "Mode keep: nothing is written" in capsys.readouterr().err


def test_dry_run_of_defaults_lists_the_changes_without_writing(tmp_path):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{STICK: _values(living)[STICK] + 0.05})
    before = living.read_bytes()

    status, result, _ = _invoke(
        ["config", "sync", "--profile", "opti_track", "--mode", "defaults", "--dry-run"],
        _environment(workspace),
    )

    assert status == 0, result
    assert result["code"] == "III_OPERATION_PLAN_READY"
    changes = result["payload"]["plan"]["preflight"]["changes"]
    assert [item["name"] for item in changes] == [STICK]
    assert living.read_bytes() == before


def test_defaults_mode_snapshots_the_replaced_set_then_writes_the_default(tmp_path):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    default = _values(living)[STICK]
    _set(living, **{STICK: default + 0.05, BATTERY: 21.0})
    tuned = living.read_bytes()

    status, result, _ = _invoke(
        ["config", "sync", "--profile", "opti_track", "--mode", "defaults", "--confirm"],
        _environment(workspace),
    )

    assert status == 0, result
    assert result["code"] == "III_CONFIG_SYNC_APPLIED"
    assert sorted(result["payload"]["result"]["written"]) == sorted([STICK, BATTERY])
    values = _values(living)
    assert values[STICK] == pytest.approx(default)
    assert values == _installed_default("real")["/**"]["ros__parameters"]
    # Never overwrite: the tuned set is kept, byte for byte, as a snapshot.
    snapshots = list((living.parent.parent / "snapshots").glob("pre_sync_*.yaml"))
    assert [str(path) for path in snapshots] == result["payload"]["result"]["snapshots"]
    assert snapshots[0].read_bytes() == tuned

    # A second run has nothing to write and adds no snapshot.
    status, result, _ = _invoke(
        ["config", "sync", "--profile", "opti_track", "--mode", "defaults", "--confirm"],
        _environment(workspace),
    )
    assert result["code"] == "III_CONFIG_SYNC_UNCHANGED"
    assert len(list((living.parent.parent / "snapshots").glob("*.yaml"))) == 1


def test_a_parameter_list_limits_what_is_written(tmp_path):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    tuned_stick = _values(living)[STICK] + 0.05
    _set(living, **{STICK: tuned_stick, BATTERY: 21.0})

    status, result, _ = _invoke(
        ["config", "sync", "--profile", "opti_track", "--mode", "defaults",
         "--parameter", BATTERY, "--confirm"],
        _environment(workspace),
    )

    assert status == 0, result
    assert result["payload"]["result"]["written"] == [BATTERY]
    values = _values(living)
    assert values[BATTERY] == _installed_default("real")["/**"]["ros__parameters"][BATTERY]
    assert values[STICK] == pytest.approx(tuned_stick)  # the field tune stays


def test_an_edited_checkout_default_is_applied_without_a_build(tmp_path):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    source = workspace / config_sync.SOURCE_PARAMETER_SETS / "real/tracked/default.yaml"
    _set(source, **{QUEUE_SIZE: 10})

    status, result, _ = _invoke(
        ["config", "sync", "--profile", "opti_track", "--mode", "defaults", "--confirm"],
        _environment(workspace),
    )

    assert status == 0, result
    assert result["payload"]["default_source"] == str(source)
    assert _values(living)[QUEUE_SIZE] == 10


def test_an_active_snapshot_set_is_left_in_place_and_the_default_is_selected(tmp_path):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    field = living.parent.parent / "snapshots/field.yaml"
    field.parent.mkdir()
    field.write_bytes(living.read_bytes())
    _set(field, **{BATTERY: 21.0})
    selector = workspace / ".config/iii_drone/profiles/opti_track.yaml"
    selector.write_text("version: 1\nactive_parameter_set: snapshots/field.yaml\n")
    field_bytes = field.read_bytes()

    status, result, _ = _invoke(
        ["config", "sync", "--profile", "opti_track", "--mode", "defaults", "--confirm"],
        _environment(workspace),
    )

    assert status == 0, result
    assert field.read_bytes() == field_bytes
    assert yaml.safe_load(selector.read_text())["active_parameter_set"] == "tracked/default.yaml"
    assert _values(living)[BATTERY] == _installed_default("real")["/**"]["ros__parameters"][BATTERY]
    assert len(list(field.parent.glob("pre_sync_*.yaml"))) == 1


def _sync(workspace, *extra):
    return _invoke(
        ["config", "sync", "--profile", "opti_track", "--mode", "defaults", *extra, "--confirm"],
        _environment(workspace),
    )


def test_a_running_server_writes_through_the_runtime_api_not_the_files(tmp_path, api, capsys):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0, QUEUE_SIZE: 7})
    before = living.read_bytes()
    api.server_profile = "opti_track"
    default = _installed_default("real")

    status, result, _ = _sync(workspace)

    assert status == 0, result
    assert result["code"] == "III_CONFIG_SYNC_APPLIED"
    [body] = api.bodies
    assert body["runtime_profile"] == "opti_track"
    assert body["expected_revision"] == 3
    assert body["expected_default_sha256"] == hashlib.sha256(before).hexdigest()
    assert body["force"] is False
    assert sorted(edit["name"] for edit in body["edits"]) == sorted([BATTERY, QUEUE_SIZE])
    assert {edit["name"]: edit["value"] for edit in body["edits"]}[BATTERY] == (
        default["/**"]["ros__parameters"][BATTERY]
    )
    # A complete sync also takes the default's other sections.
    assert body["sections"] == {key: value for key, value in default.items() if key != "/**"}
    # The server writes; this command does not touch the files.
    assert living.read_bytes() == before
    assert not (living.parent.parent / "snapshots").exists()
    outcome = result["payload"]["result"]
    assert outcome["write_path"] == "server"
    assert outcome["pending"] == [QUEUE_SIZE] and outcome["live"] == [BATTERY]
    assert outcome["snapshots"] == ["snapshots/pre_sync_20261209T101500Z.yaml"]
    assert "1 applied live, 1 boot-only pending" in result["summary"]
    assert "Written through the configuration server (III is booted)" in capsys.readouterr().err


def test_a_parameter_subset_goes_through_the_server_alone(tmp_path, api):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0, STICK: _values(living)[STICK] + 0.05})
    api.server_profile = "opti_track"

    status, result, _ = _sync(workspace, "--parameter", BATTERY)

    assert status == 0, result
    [body] = api.bodies
    assert [edit["name"] for edit in body["edits"]] == [BATTERY]
    assert body["sections"] is None  # the replaced default keeps its sections


def test_a_server_running_another_profile_leaves_this_profile_to_the_files(tmp_path, api):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0})
    api.server_profile = "real"

    status, result, _ = _sync(workspace)

    assert status == 0, result
    assert api.bodies == []
    assert result["payload"]["result"]["write_path"] == "file"
    assert _values(living)[BATTERY] == _installed_default("real")["/**"]["ros__parameters"][BATTERY]


def test_a_running_server_the_api_cannot_reach_is_never_written_underneath(
    tmp_path, api, monkeypatch
):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0})
    before = living.read_bytes()
    # Booted, but the API answers 503 (the server is starting or restarting).
    monkeypatch.setattr(config_sync, "booted_profile", lambda: (True, "opti_track"))

    status, result, _ = _sync(workspace)

    assert status != 0
    text = json.dumps(result)
    assert "could not reach the server" in text and "III is booted" in text
    assert living.read_bytes() == before and api.bodies == []


@pytest.mark.parametrize(
    ("status_", "restored", "code", "outcome"),
    [
        ("rejected", None, "III_CONFIG_SYNC_REJECTED", "rejected"),
        ("aborted", True, "III_CONFIG_SYNC_REJECTED", "rejected"),
        ("aborted", False, "III_CONFIG_SYNC_PARTIAL", "partial"),
        ("divergent", True, "III_CONFIG_SYNC_PARTIAL", "partial"),
    ],
)
def test_a_failed_server_sync_reports_what_stands(tmp_path, api, status_, restored, code, outcome):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0, QUEUE_SIZE: 7})
    api.server_profile = "opti_track"
    api.reply = lambda body: {"accepted": True, "message": None, "overridable": None, "result": _server_result(
        body, ok=False, status=status_, restored=restored, reason="/control/maneuver_controller rejected update",
        snapshot=None if restored else "snapshots/pre_sync_20261209T101500Z.yaml", selected=False,
    )}

    status, result, _ = _sync(workspace)

    assert status != 0
    assert result["code"] == code and result["outcome"] == outcome
    text = json.dumps(result)
    assert "rejected update" in text
    if status_ == "divergent":
        assert "III_CONFIG_SYNC_DIVERGENT" in text
    if restored is False:
        assert "pre_sync_20261209T101500Z" in text and "III_CONFIG_SYNC_NOT_RESTORED" in text
    assert result["payload"]["result"]["written"] == []


@pytest.mark.parametrize("server", [False, True])
def test_an_armed_aircraft_is_refused_even_with_force(tmp_path, api, server):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0})
    before = living.read_bytes()
    api.vehicle = ARMED
    api.server_profile = "opti_track" if server else None

    status, result, _ = _sync(workspace, "--force")

    assert status != 0
    assert result["code"] == "III_CONFIG_SYNC_VEHICLE_GATE"
    assert "vehicle is armed" in result["findings"][0]["message"]
    assert "--force does not override" in result["findings"][0]["message"]
    assert living.read_bytes() == before and api.bodies == []


@pytest.mark.parametrize("vehicle", [UNKNOWN, RuntimeApiError("Runtime API unavailable")])
def test_an_unknown_vehicle_state_needs_force(tmp_path, api, vehicle):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0})
    before = living.read_bytes()
    api.vehicle = vehicle

    status, result, _ = _sync(workspace)
    assert status != 0 and result["code"] == "III_CONFIG_SYNC_VEHICLE_GATE"
    assert "--force when you know" in result["findings"][0]["message"]
    assert living.read_bytes() == before

    status, result, _ = _sync(workspace, "--force")
    assert status == 0, result
    assert result["payload"]["vehicle_gate"]["forced"] is True
    assert _values(living)[BATTERY] != 21.0


def test_force_reaches_the_server_route(tmp_path, api):
    workspace = _workspace(tmp_path)
    _set(_seed(workspace), **{BATTERY: 21.0})
    api.vehicle = UNKNOWN
    api.server_profile = "opti_track"

    status, result, _ = _sync(workspace, "--force")

    assert status == 0, result
    assert api.bodies[0]["force"] is True


def test_the_routes_own_gate_refusal_is_reported(tmp_path, api):
    workspace = _workspace(tmp_path)
    _set(_seed(workspace), **{BATTERY: 21.0})
    api.server_profile = "opti_track"
    api.reply = lambda body: {"accepted": False, "message": "vehicle is armed", "overridable": False, "result": None}

    status, result, _ = _sync(workspace)

    assert status != 0 and result["code"] == "III_CONFIG_SYNC_VEHICLE_GATE"
    assert "vehicle is armed" in result["findings"][0]["message"]


def test_a_virtual_host_is_not_gated(tmp_path, api, monkeypatch):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0})
    runtime_env = tmp_path / "runtime.env"
    runtime_env.write_text("III_SYSTEM_PROFILE=hil\n")
    monkeypatch.setattr(config_sync, "RUNTIME_ENV", runtime_env)
    api.vehicle = ARMED  # the simulated PX4's state is not consulted

    status, result, _ = _sync(workspace)

    assert status == 0, result
    assert result["payload"]["vehicle_gate"]["host_profile"] == "hil"
    assert getattr(api, "vehicle_reads", 0) == 0


def test_a_disarmed_aircraft_is_written_and_the_gate_recorded(tmp_path, api):
    workspace = _workspace(tmp_path)
    _set(_seed(workspace), **{BATTERY: 21.0})

    status, result, _ = _sync(workspace)

    assert status == 0, result
    gate = result["payload"]["vehicle_gate"]
    assert gate["allowed"] is True and gate["forced"] is False
    assert gate["host_profile"] == "opti_track"


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [("/no/such_parameter", "not in the tracked default"),],
)
def test_an_unknown_parameter_is_refused_before_anything_is_planned(tmp_path, parameter, expected):
    workspace = _workspace(tmp_path)
    _seed(workspace)

    status, result, _ = _invoke(
        ["config", "sync", "--profile", "opti_track", "--mode", "defaults",
         "--parameter", parameter, "--dry-run"],
        _environment(workspace),
    )

    assert status != 0
    assert expected in json.dumps(result)


def test_a_default_newer_than_the_installed_schema_is_reported_and_left_out(tmp_path):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    source = workspace / config_sync.SOURCE_PARAMETER_SETS / "real/tracked/default.yaml"
    _set(source, **{"/mission/not_built_yet": 1.0, BATTERY: 21.5})

    status, result, _ = _invoke(
        ["config", "sync", "--profile", "opti_track", "--mode", "defaults", "--confirm"],
        _environment(workspace),
    )

    assert status == 0, result
    assert result["payload"]["not_in_installed_schema"] == ["/mission/not_built_yet"]
    assert result["payload"]["result"]["written"] == [BATTERY]
    assert "/mission/not_built_yet" not in _values(living)


def test_ground_computer_sends_its_tracked_default_to_the_pi(monkeypatch, tmp_path):
    workspace = _workspace(tmp_path)
    root = tmp_path / "gc"
    root.mkdir()
    expected_hash = "a" * 64
    (root / "install.json").write_text(
        json.dumps(
            {
                "schema": "iii.gc-install/v1",
                "profile": "deploy",
                "checkout": {
                    "checkout": str(workspace),
                    "revision": "b" * 40,
                    "content_sha256": {runtime_routing.CLI_TREE_RELATIVE: expected_hash},
                },
            }
        ),
        encoding="utf-8",
    )
    environment = {
        "III_GC_INSTALL_ROOT": str(root),
        "III_GC_INSTALL_PROFILE": "deploy",
        "WORKSPACE_DIR": str(workspace),
        "III_OPERATION_STATE_DIR": str(tmp_path / "operations"),
    }
    preview = {
        "schema": config_sync.SCHEMA, "profile": "opti_track", "mode": "defaults",
        "parameters": [], "active_set": "tracked/default.yaml", "living_exists": True,
        "target_set": "tracked/default.yaml", "default_source": "the sender's checkout",
        "drift": [{"name": BATTERY, "living": 14.0, "default": 22.6}],
        "changes": [{"name": BATTERY, "living": 14.0, "default": 22.6}],
        "not_in_installed_schema": [],
    }
    calls = []

    def run(command, **kwargs):
        calls.append((list(command), kwargs))
        if len(calls) == 1:
            # The Pi is provisioned real; --profile names opti_track's living set.
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"sha256": expected_hash, "profile": "real"}), ""
            )
        if "--dry-run" in command[-1]:
            body = {"code": "III_OPERATION_PLAN_READY", "payload": {"plan": {"preflight": preview}}}
        else:
            body = {"code": "III_CONFIG_SYNC_APPLIED"}
        return subprocess.CompletedProcess(command, 0, json.dumps(body), "")

    monkeypatch.setattr(runtime_routing.subprocess, "run", run)
    stdout, stderr = StringIO(), StringIO()

    status = main(
        ["config", "sync", "--host", "pi.example", "--profile", "opti_track",
         "--mode", "defaults", "--confirm", "--json"],
        stdout=stdout, stderr=stderr, environment=environment,
    )

    assert status == 0, stdout.getvalue()
    sent = (workspace / config_sync.SOURCE_PARAMETER_SETS / "real/tracked/default.yaml").read_text()
    (_identity, _), (preview_command, preview_kwargs), (apply_command, apply_kwargs) = calls
    assert "iii@pi.example" in preview_command
    # The Pi compares with this checkout's default, sent on standard input.
    assert preview_kwargs["input"] == sent and apply_kwargs["input"] == sent
    assert "--defaults-stdin" in preview_command[-1] and "--dry-run" in preview_command[-1]
    assert "--defaults-stdin" in apply_command[-1] and "--confirm" in apply_command[-1]
    assert "--dry-run" not in apply_command[-1]
    assert "--host" not in apply_command[-1]
    # The Pi runs its provisioned profile's setup; --profile only selects the set.
    assert "setup/setup_real.bash" in apply_command[-1]
    assert "--profile opti_track" in apply_command[-1]
    assert BATTERY in stderr.getvalue()
    result = json.loads(stdout.getvalue())
    assert result["payload"]["runtime_result"]["code"] == "III_CONFIG_SYNC_APPLIED"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ("Runtime API request failed with HTTP 409: the configuration server runs profile real", "III_CONFIG_SYNC_REJECTED"),
        ("Runtime API unavailable at http://127.0.0.1:8765: timed out", "III_CONFIG_SYNC_UNKNOWN"),
    ],
)
def test_an_unanswered_server_sync_is_reported_as_unknown(tmp_path, api, error, code):
    workspace = _workspace(tmp_path)
    _set(_seed(workspace), **{BATTERY: 21.0})
    api.server_profile = "opti_track"

    def fail(body):
        raise RuntimeApiError(error)

    api.reply = fail

    status, result, _ = _sync(workspace)

    assert status != 0 and result["code"] == code


# --- The arming hold ------------------------------------------------------------------


def test_the_file_write_is_held_at_a_running_arming_authority(tmp_path, api):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0})
    before = living.read_bytes()
    api.authority = True
    api.watch = living

    status, result, _ = _sync(workspace)

    assert status == 0, result
    # Held before the file changed, released after it was written.
    (hold, at_hold), (release, at_release) = api.holds
    assert (hold, release) == (True, False)
    assert at_hold == before and at_release != before
    assert result["payload"]["arming_hold"]["held"] is True
    assert "arming held at the arming authority" in result["summary"]
    # One lease of its own, released with its owner.
    assert api.hold_requests[0]["name"] == "config_sync" and api.hold_requests[0]["lease_s"] == 60.0
    assert api.hold_requests[1] == {"hold": False, "name": None, "reason": None, "lease_s": None,
                                    "owner": "runtime_api/cli/config_sync/1"}


def test_with_iii_shut_down_the_file_write_proceeds_without_a_hold(tmp_path, api):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0})

    status, result, _ = _sync(workspace)

    assert status == 0, result
    assert [hold for hold, _ in api.holds] == [True]  # asked; nothing to release
    assert result["payload"]["arming_hold"] == {
        "authority": False,
        "held": False,
        "owner": None,
        "detail": "no arming authority answers (III's arming authority has not reported), so arming is not "
                  "held; nothing holds arming while III is down",
    }
    assert "nothing holds arming while III is down" in result["summary"]


def test_an_older_runtime_without_the_hold_still_writes_and_says_so(tmp_path, api):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0})
    api.authority = RuntimeApiError("Runtime API request failed with HTTP 404: Not Found")

    status, result, _ = _sync(workspace)

    assert status == 0, result
    assert "has no arming hold (an older runtime)" in result["payload"]["arming_hold"]["detail"]


def test_the_hold_is_released_when_the_file_write_fails(tmp_path, api, monkeypatch):
    workspace = _workspace(tmp_path)
    _set(_seed(workspace), **{BATTERY: 21.0})
    api.authority = True

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(config_sync, "write_defaults", broken)

    status, result, _ = _sync(workspace)

    assert status != 0 and "disk full" in json.dumps(result)
    assert [hold for hold, _ in api.holds] == [True, False]


def test_the_server_path_leaves_the_hold_to_the_runtime_route(tmp_path, api):
    workspace = _workspace(tmp_path)
    _set(_seed(workspace), **{BATTERY: 21.0})
    api.server_profile = "opti_track"
    api.authority = True

    status, result, _ = _sync(workspace)

    assert status == 0, result
    assert api.holds == [] and len(api.bodies) == 1


def test_with_the_stack_stopped_the_booted_server_persists_values_for_the_nodes_start(
    tmp_path, api, capsys
):
    # III booted, stack stopped: the always-on server takes the sync; no
    # managed node runs, so runtime-changeable values are persisted for the
    # nodes' start instead of applied live.
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0, QUEUE_SIZE: 7})
    before = living.read_bytes()
    api.server_profile = "opti_track"
    api.reply = lambda body: {"accepted": True, "message": None, "overridable": None, "result": _server_result(
        body, live=[], not_running=[BATTERY],
    )}

    status, result, _ = _sync(workspace)

    assert status == 0, result
    assert len(api.bodies) == 1 and living.read_bytes() == before
    outcome = result["payload"]["result"]
    assert outcome["write_path"] == "server" and outcome["not_running"] == [BATTERY]
    assert "0 applied live, 1 boot-only pending until III restarts, 1 saved" in result["summary"]
    assert "no running node declares them" in result["summary"]
    assert "Written through the configuration server (III is booted)" in capsys.readouterr().err


def test_the_files_are_written_only_when_iii_is_shut_down(tmp_path, api, monkeypatch):
    workspace = _workspace(tmp_path)
    living = _seed(workspace)
    _set(living, **{BATTERY: 21.0})
    # The daemon reports III shut down; the API is never asked for a server.
    monkeypatch.setattr(config_sync, "booted_profile", lambda: (False, None))
    api.configuration_state = lambda: pytest.fail("no server is asked while III is shut down")

    status, result, _ = _sync(workspace)

    assert status == 0, result
    assert result["payload"]["result"]["write_path"] == "file"
    assert "III is shut down" in result["summary"]
    assert _values(living)[BATTERY] == _installed_default("real")["/**"]["ros__parameters"][BATTERY]


def test_booted_state_comes_from_the_daemon_and_falls_back_to_the_server_process(monkeypatch):
    import iii.system_client as system_client

    booted_profile = REAL_BOOTED_PROFILE

    class _Daemon:
        status = {"booted": True, "profile": "opti_track"}

        def runtime_status(self):
            if isinstance(self.status, Exception):
                raise self.status
            return self.status

    monkeypatch.setattr(system_client, "DaemonClient", _Daemon)
    assert booted_profile() == (True, "opti_track")
    _Daemon.status = {"booted": False, "profile": "opti_track"}
    assert booted_profile() == (False, None)

    # No daemon to ask: a running configuration server process means booted.
    _Daemon.status = ConnectionRefusedError("no daemon socket")
    monkeypatch.setattr(config_sync, "server_process_running", lambda: True)
    assert booted_profile() == (True, None)
    monkeypatch.setattr(config_sync, "server_process_running", lambda: False)
    assert booted_profile() == (False, None)
