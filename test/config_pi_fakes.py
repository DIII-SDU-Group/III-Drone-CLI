"""A fake Pi behind the Runtime API client for the ``iii config`` tests.

The Pi holds living sets per runtime profile on its disk and may run a
configuration server for one profile. Its answers have the Runtime API's
shapes (the Contracts models, through JSON). The workspace is a temporary copy
of the Configuration package's config tree and Python package; the real
repository files must not change (``real_configuration_unchanged``).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil

import pytest
import yaml

from iii import config_adopt, config_read
from iii.runtime_api_client import RuntimeApiError

REPOSITORY = Path(__file__).resolve().parents[3]
CONFIGURATION = REPOSITORY / "src/III-Drone-Configuration"
REAL_DEFAULT = CONFIGURATION / "config/parameter_sets/real/tracked/default.yaml"
# A group of live float parameters, 0.0 in both tracked defaults, that the
# fake Pi holds differently.
PID_GAINS = {
    "/control/maneuver_controller/cable_landing_line_pid_along_kp": 1.25,
    "/control/maneuver_controller/cable_landing_line_pid_along_ki": 0.5,
    "/control/maneuver_controller/cable_landing_line_pid_along_kd": 0.75,
}
STICK = "/mission/manual_stick_input_threshold"
GRIPPER = "/payload/charger_gripper/gripper_command_interface"


def tree_digest(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


@pytest.fixture(scope="module", autouse=True)
def real_configuration_unchanged():
    """The repository's Configuration package and .gitignore never change in these tests."""

    before = tree_digest(CONFIGURATION / "config"), tree_digest(CONFIGURATION / "iii_drone_configuration")
    yield
    after = tree_digest(CONFIGURATION / "config"), tree_digest(CONFIGURATION / "iii_drone_configuration")
    assert after == before


def make_workspace(tmp_path: Path) -> Path:
    """A workspace holding a copy of the Configuration package's config and code."""

    root = tmp_path / "ws"
    target = root / "src/III-Drone-Configuration"
    shutil.copytree(CONFIGURATION / "config", target / "config")
    shutil.copytree(
        CONFIGURATION / "iii_drone_configuration",
        target / "iii_drone_configuration",
        ignore=shutil.ignore_patterns("__pycache__", "*.so"),
    )
    (target / "CMakeLists.txt").write_text((CONFIGURATION / "CMakeLists.txt").read_text())
    return root


def values_of(text: str) -> dict:
    return yaml.safe_load(text)["/**"]["ros__parameters"]


def set_text(values: dict) -> str:
    return yaml.safe_dump({"/**": {"ros__parameters": values}}, sort_keys=False)


class FakePi:
    """The Pi's Runtime API: living sets on disk, a configuration server for one profile."""

    def __init__(self, *, running: str | None = "opti_track", living_route: bool = True):
        base = values_of(REAL_DEFAULT.read_text())
        self.running = running
        self.living_route = living_route
        self.living: dict[str, dict[str, str]] = {
            "opti_track": {
                "tracked/default.yaml": set_text({**base, **PID_GAINS, STICK: 0.4}),
                "snapshots/lab-2026-12-01.yaml": set_text({**base, STICK: 0.45}),
            },
            "real": {"tracked/default.yaml": set_text(base)},
        }
        self.active = {"opti_track": "tracked/default.yaml", "real": "tracked/default.yaml"}
        self.pending: dict[str, object] = {}
        self.journal_entries: list[dict] = []
        self.calls: list[str] = []

    # What the configuration server reads.
    def values(self, profile: str) -> dict:
        return values_of(self.living[profile][self.active[profile]])

    def set(self, profile: str, reference: str, **values) -> None:
        current = values_of(self.living[profile].get(reference) or self.living[profile]["tracked/default.yaml"])
        current.update(values)
        self.living[profile][reference] = set_text(current)

    def configuration_state(self) -> dict:
        self.calls.append("state")
        if self.running is None:
            raise RuntimeApiError("Runtime API request failed with HTTP 503: configuration server service unavailable")
        from iii_drone_contracts import (
            ConfigurationManifest, ConfigurationStatus, ParameterDefinition, ParameterGroup,
            ParameterNode, ParameterValueType, RestartRequired, SnapshotSummary,
        )

        manifest_schema = config_read.schema(REPOSITORY)
        kinds = {"float": ParameterValueType.FLOAT, "int": ParameterValueType.INTEGER,
                 "bool": ParameterValueType.BOOL, "string": ParameterValueType.STRING,
                 "float_array": ParameterValueType.FLOAT_ARRAY}
        values = self.values(self.running)
        # A parameter this checkout's manifest lacks (the Pi runs another schema).
        manifest_schema = {name: manifest_schema.get(name, {"type": "int"}) for name in values}
        parameters = [
            ParameterDefinition(
                node_id="configuration", group_id=config_read.group(name).lstrip("/"), name=name,
                value_type=kinds[manifest_schema[name]["type"]], current_value=value,
                restart_required=(RestartRequired.RUNTIME if manifest_schema[name].get("constant")
                                  else RestartRequired.NONE),
                constant=bool(manifest_schema[name].get("constant")),
            )
            for name, value in values.items()
        ]
        active = self.active[self.running]
        status = ConfigurationStatus(
            configuration_server_available=True, loaded_snapshot_id=active,
            default_snapshot_id="tracked/default.yaml", pending_restart=bool(self.pending),
            pending_boot_values=dict(self.pending), tuning_runtime_profile=self.running,
            tuning_session_id="a" * 64 if self.journal_entries else None,
        )
        manifest = ConfigurationManifest(
            nodes=[ParameterNode(node_id="configuration", label="Configuration",
                                 groups=[ParameterGroup(group_id="all", label="All", node_id="configuration",
                                                        parameters=parameters)])],
            available_snapshots=[SnapshotSummary(snapshot_id=item, label=item)
                                 for item in sorted(self.living[self.running])],
            status=status,
        )
        state = {"status": {}, "manifest": manifest.model_dump(mode="json")}
        return json.loads(json.dumps(state))

    def configuration_snapshot_download(self, snapshot_id: str) -> dict:
        self.calls.append(f"download {snapshot_id}")
        content = self.living[self.running][snapshot_id]
        return {"snapshot_id": snapshot_id, "content_type": "application/x-yaml", "content": content,
                "content_sha256": hashlib.sha256(content.encode()).hexdigest(), "download_supported": True}

    def configuration_living_set(self, runtime_profile=None, reference=None) -> dict:
        self.calls.append(f"living {runtime_profile} {reference}")
        if not self.living_route:
            raise RuntimeApiError("Runtime API request failed with HTTP 404: Not Found")
        from iii_drone_contracts import ConfigurationLivingSet

        profile = runtime_profile or "real"
        sets = self.living.get(profile, {})
        active = self.active.get(profile, "tracked/default.yaml")
        chosen = reference or active
        if reference and chosen not in sets:
            raise RuntimeApiError(f"Runtime API request failed with HTTP 404: {profile} has no parameter set {chosen}")
        content = sets.get(chosen)
        living = ConfigurationLivingSet(
            runtime_profile=profile, host_profile="real", exists=content is not None, active_set=active,
            sets=sorted(sets), reference=chosen, content=content,
            content_sha256=hashlib.sha256(content.encode()).hexdigest() if content is not None else None,
        )
        return json.loads(living.model_dump_json())

    def configuration_journal(self, *, expected_profile, session_id, after_sequence, limit=250) -> dict:
        self.calls.append("journal")
        if expected_profile != self.running:
            raise RuntimeApiError("Runtime API request failed with HTTP 409: configuration journal profile mismatch")
        entries = self.journal_entries[after_sequence: after_sequence + limit]
        through = after_sequence + len(entries)
        return {
            "schema": "iii.configuration-journal-batch/v1",
            "session": {"session_id": "a" * 64} if self.journal_entries else None,
            "baseline_values": {}, "after_sequence": after_sequence, "through_sequence": through,
            "head_sequence": len(self.journal_entries), "head_checksum": None, "entries": entries,
            "complete": through == len(self.journal_entries),
        }

    def commit(self, timestamp: str, operator: str, edits: dict, previous: dict) -> None:
        """A committed transaction in the journal, as the tuning WAL records it."""

        self.journal_entries.append({
            "schema": "iii.configuration-tuning-wal-entry/v1",
            "sequence": len(self.journal_entries) + 1, "kind": "committed", "timestamp": timestamp,
            "revision": len(self.journal_entries) + 1, "transaction_id": f"t{len(self.journal_entries)}",
            "body": {"plan": {
                "operator_id": operator,
                "edits": [{"name": name, "node_id": "configuration", "value": value,
                           "restart_required": "runtime" if "cable_landing_line_pid_along" in name else "none"}
                          for name, value in edits.items()],
                "previous_persisted_values": previous,
            }, "result": {}},
        })


@pytest.fixture
def pi(monkeypatch) -> FakePi:
    fake = FakePi()
    monkeypatch.setattr(config_read, "client", lambda args, timeout=20.0: fake)
    return fake


@pytest.fixture
def workspace(monkeypatch, tmp_path) -> Path:
    root = make_workspace(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setattr(config_adopt, "PI_RUNTIME_ENV", tmp_path / "no-runtime.env")
    return root


def environment(root: Path) -> dict[str, str]:
    return {
        "WORKSPACE_DIR": str(root),
        "III_OPERATION_STATE_DIR": str(root / ".iii/operations"),
        "PATH": "/usr/bin:/bin",
    }
