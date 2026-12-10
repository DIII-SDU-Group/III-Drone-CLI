"""`iii config adopt`: values from the Pi into a temporary checkout's tracked default.

The Pi is a fake behind the Runtime API client; the checkout is a temporary
copy of the Configuration package. The repository's own files must not change
(``real_configuration_unchanged``).
"""

from __future__ import annotations

from io import StringIO
import json
from pathlib import Path
import re

import pytest
import yaml

from iii import config_adopt
from iii.__main__ import main

from config_pi_fakes import (  # noqa: F401 - fixtures
    PID_GAINS,
    CONFIGURATION,
    GRIPPER,
    STICK,
    environment,
    pi,
    real_configuration_unchanged,
    workspace,
)

REAL = "src/III-Drone-Configuration/config/parameter_sets/real/tracked/default.yaml"
SIM = "src/III-Drone-Configuration/config/parameter_sets/sim/tracked/default.yaml"
MANIFEST = "src/III-Drone-Configuration/config/configuration_contract/package-manifest.json"
KP = "/control/maneuver_controller/cable_landing_line_pid_along_kp"
ADOPT_GAINS = ("config", "adopt", "--profile", "opti_track", "--host", "iii.local",
               "--parameter", "/control/maneuver_controller/cable_landing_line_pid_along_k*")


def _iii(root: Path, *argv: str, stdin: str = "") -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=StringIO(stdin), environment=environment(root))
    return code, out.getvalue(), err.getvalue()


def _json(root: Path, *argv: str) -> tuple[int, dict]:
    code, out, _ = _iii(root, *argv, "--json")
    return code, json.loads(out)


def _changed(before: str, after: str) -> list[tuple[str, str]]:
    old, new = before.splitlines(), after.splitlines()
    assert len(old) == len(new)
    return [(a, b) for a, b in zip(old, new) if a != b]


def _texts(root: Path) -> dict[str, str]:
    return {path: (root / path).read_text() for path in (REAL, SIM, MANIFEST)}


# --- The in-place writer -------------------------------------------------------------


SAMPLE = """\
/**:
  ros__parameters:
    # Leading comment stays.
    /a/float: 0.0  # inline comment stays
    /a/int: 50
    /a/written: 10.4310
    /a/list:
    - 0.0
    - -1.57079632679
    - 0.13
    /a/flow: [1.0, 2.0]
    /a/text: raw
    /a/flag: true
other:
  ros__parameters:
    /a/float: 7.0
"""


def test_the_writer_changes_only_the_values():
    result = config_adopt.write_values(
        SAMPLE, {"/a/float": 1.25, "/a/int": 60, "/a/list": [0.5, -1.0, 2.0], "/a/flow": [3.0],
                 "/a/text": "with: colon", "/a/flag": False},
    )
    assert result == """\
/**:
  ros__parameters:
    # Leading comment stays.
    /a/float: 1.25  # inline comment stays
    /a/int: 60
    /a/written: 10.4310
    /a/list:
    - 0.5
    - -1.0
    - 2.0
    /a/flow: [3.0]
    /a/text: "with: colon"
    /a/flag: false
other:
  ros__parameters:
    /a/float: 7.0
"""
    # A list may change length; floats stay floats when YAML reads them back.
    longer = config_adopt.write_values(SAMPLE, {"/a/list": [1.0, 2.0, 3.0, 4.0], "/a/float": 1e-05})
    values = yaml.safe_load(longer)["/**"]["ros__parameters"]
    assert values["/a/list"] == [1.0, 2.0, 3.0, 4.0] and values["/a/float"] == 1e-05
    assert "    /a/float: 1.0e-05  # inline comment stays\n" in longer
    with pytest.raises(config_adopt.AdoptError, match="not in the tracked default's ros__parameters: /a/none"):
        config_adopt.write_values(SAMPLE, {"/a/none": 1})
    with pytest.raises(config_adopt.AdoptError, match="is a list in the tracked default"):
        config_adopt.write_values(SAMPLE, {"/a/list": 1.0})


def test_float_and_scalar_text():
    assert [config_adopt.float_text(v) for v in (0.0, 90.0, -0.5, 1e-05, 1.5e16, 0.0872665)] == [
        "0.0", "90.0", "-0.5", "1.0e-05", "1.5e+16", "0.0872665"]
    for value in (1e-05, 1.5e16, 3.0):
        assert yaml.safe_load(config_adopt.float_text(value)) == value
        assert isinstance(yaml.safe_load(config_adopt.float_text(value)), float)
    assert config_adopt.scalar_text("raw") == "raw"
    assert config_adopt.scalar_text("true") == '"true"'
    assert config_adopt.scalar_text("10") == '"10"'


def test_the_real_tracked_default_keeps_everything_but_the_values(workspace):
    text = (workspace / REAL).read_text()
    adopted = [-0.04, -0.2, 0.04, -1.5, 0.0, 1.5]
    result = config_adopt.write_values(
        text, {**PID_GAINS, "/tf/drone_to_mmwave": adopted},
    )
    # The radar transform is tuned in the tracked default; only its items that
    # differ change, each written as the source writes it.
    lines = text.splitlines()
    start = lines.index("    /tf/drone_to_mmwave:") + 1
    radar = [
        (old, f"    - {config_adopt.float_text(new)}")
        for old, new in zip(lines[start:start + len(adopted)], adopted)
        if yaml.safe_load(old.strip()[2:]) != new
    ]
    # In file order: the gains come before the radar transform.
    assert _changed(text, result) == [
        ("    /control/maneuver_controller/cable_landing_line_pid_along_kp: 0.0", "    /control/maneuver_controller/cable_landing_line_pid_along_kp: 1.25"),
        ("    /control/maneuver_controller/cable_landing_line_pid_along_ki: 0.0", "    /control/maneuver_controller/cable_landing_line_pid_along_ki: 0.5"),
        ("    /control/maneuver_controller/cable_landing_line_pid_along_kd: 0.0", "    /control/maneuver_controller/cable_landing_line_pid_along_kd: 0.75"),
        *radar,
    ]


# --- Types, ranges, refusals ----------------------------------------------------------


def test_type_range_and_option_refusals():
    entry = {"type": "float", "value": 0.0, "min": -90.0, "max": 90.0, "constant": True}
    assert config_adopt.coerce("p", 3, entry) == 3.0
    with pytest.raises(config_adopt.AdoptError, match="p is 91.0, above the manifest's maximum 90.0"):
        config_adopt.coerce("p", 91.0, entry)
    with pytest.raises(config_adopt.AdoptError, match="below the manifest's minimum -90.0"):
        config_adopt.coerce("p", -90.5, entry)
    with pytest.raises(config_adopt.AdoptError, match="not of the manifest's type float"):
        config_adopt.coerce("p", "1.0", entry)
    with pytest.raises(config_adopt.AdoptError, match="not of the manifest's type int"):
        config_adopt.coerce("q", 1.5, {"type": "int", "value": 1})
    with pytest.raises(config_adopt.AdoptError, match="not of the manifest's type bool"):
        config_adopt.coerce("q", 1, {"type": "bool", "value": True})
    with pytest.raises(config_adopt.AdoptError, match="not one of the manifest's options"):
        config_adopt.coerce("q", "i2c", {"type": "string", "value": "serial", "options": ["serial", "mock"]})
    assert config_adopt.coerce("l", [0, 1.5], {"type": "float_array", "value": []}) == [0.0, 1.5]
    assert config_adopt.coerce("b", [True, False], {"type": "bool_array", "value": []}) == [True, False]
    with pytest.raises(config_adopt.AdoptError, match="not of the manifest's type bool_array"):
        config_adopt.coerce("b", [True, 1], {"type": "bool_array", "value": []})


def test_out_of_range_unknown_and_read_only_values_are_refused_before_anything_changes(pi, workspace):
    before = _texts(workspace)
    pi.set("opti_track", "tracked/default.yaml", **{KP: 200.0})
    code, result = _json(workspace, *ADOPT_GAINS, "--confirm", "--non-interactive")
    assert result["outcome"] == "rejected"
    assert f"{KP} is 200.0, above the manifest's maximum 5.0" in result["findings"][0]["message"]

    pi.set("opti_track", "tracked/default.yaml", **{KP: 1.25, "/retired/parameter": 3})
    code, result = _json(workspace, "config", "adopt", "--profile", "opti_track", "--host", "iii.local",
                         "--parameter", "/retired/*", "--confirm", "--non-interactive")
    assert "/retired/parameter is not in the tracked default and the parameter manifest" in result["findings"][0]["message"]

    code, result = _json(workspace, "config", "adopt", "--profile", "opti_track", "--host", "iii.local",
                         "--parameter", "/no/such/*", "--confirm", "--non-interactive")
    assert "--parameter /no/such/* matches no parameter" in result["findings"][0]["message"]

    pi.set("opti_track", "tracked/default.yaml", **{GRIPPER: "i2c"})
    code, result = _json(workspace, "config", "adopt", "--profile", "opti_track", "--host", "iii.local",
                         "--parameter", GRIPPER, "--confirm", "--non-interactive")
    assert "not one of the manifest's options" in result["findings"][0]["message"]

    # A read-only manifest entry is refused.
    manifest = workspace / "src/III-Drone-Configuration/config/parameters/parameter_manifest.yaml"
    manifest.write_text(manifest.read_text().replace(
        "    cable_landing_line_pid_along_kp:\n      type: float\n",
        "    cable_landing_line_pid_along_kp:\n      readonly: true\n      type: float\n"))
    code, result = _json(workspace, *ADOPT_GAINS, "--confirm", "--non-interactive")
    assert f"{KP} is read-only in the parameter manifest" in result["findings"][0]["message"]
    assert {path: text for path, text in _texts(workspace).items()} == before


# --- The manifest hashes ----------------------------------------------------------------


def test_regenerated_hashes_are_what_the_package_validation_accepts(workspace):
    text = (workspace / REAL).read_text()
    manifest_text = (workspace / MANIFEST).read_text()
    assert config_adopt.contract_check(workspace)["manifest_id"] == json.loads(manifest_text)["manifest_id"]

    new = config_adopt.write_values(text, PID_GAINS)
    (workspace / REAL).write_text(new)
    # The tracked default alone changed: the package refuses its stale hash.
    with pytest.raises(config_adopt.AdoptError, match="configuration artifact hash mismatch: tracked_defaults/real/default.yaml"):
        config_adopt.contract_check(workspace)

    regenerated, identity = config_adopt.regenerate_manifest(manifest_text, "real", new.encode())
    (workspace / MANIFEST).write_text(regenerated)
    checked = config_adopt.contract_check(workspace)
    assert checked["manifest_id"] == identity["manifest_id_after"] == json.loads(regenerated)["manifest_id"]
    assert "tracked_defaults/real/default.yaml" in checked["verified"]
    # Only the real default's two hashes and the manifest_id changed.
    changed = _changed(manifest_text, regenerated)
    assert [line.strip()[:14] for _, line in changed] == ['"manifest_id":', '"sha256": "' + identity["tracked_sha256_after"][:3],
                                                          '"sha256": "' + identity["tracked_sha256_after"][:3]]
    # The package's own test helper computes the same manifest_id.
    import hashlib
    value = json.loads(regenerated)
    assert hashlib.sha256(json.dumps({k: v for k, v in value.items() if k != "manifest_id"},
                                     sort_keys=True, separators=(",", ":")).encode()).hexdigest() == value["manifest_id"]

    # A tracked value outside the schema is refused by the same check.
    (workspace / REAL).write_text(text.replace("cable_landing_line_pid_along_ki: 0.0", "cable_landing_line_pid_along_ki: 95.0"))
    broken, _ = config_adopt.regenerate_manifest(manifest_text, "real", (workspace / REAL).read_bytes())
    (workspace / MANIFEST).write_text(broken)
    with pytest.raises(config_adopt.AdoptError, match="value is above maximum"):
        config_adopt.contract_check(workspace)


def test_the_capture_layout_is_the_cmake_one():
    cmake = (CONFIGURATION / "CMakeLists.txt").read_text()
    pairs = re.findall(
        r'configure_file\(\s*"\$\{PROJECT_SOURCE_DIR\}/([^"]+)"\s*"\$\{III_CONFIGURATION_CONTRACT_BUILD_DIR\}/([^"]+)"',
        cmake,
    )
    assert {installed: source for source, installed in pairs} == config_adopt.CAPTURE_LAYOUT


# --- A parameter group, end to end -------------------------------------------------------------


def test_a_parameter_group_is_adopted_into_the_real_default(pi, workspace, capsys):
    before = _texts(workspace)
    code, out, _ = _iii(workspace, *ADOPT_GAINS, "--dry-run", "--operation-id", "iii-adopt-calibration")
    err = capsys.readouterr().err
    assert code == 0, out
    flat = " ".join(err.split())
    assert f"Values to adopt from opti_track's live values on iii.local into {REAL}:" in err
    assert f"{KP} 0.0 1.25 -" in flat  # live: no restart needed
    assert "real also draws from the real tracked default and gets these values too" in flat
    # real still holds 0.0 on the Pi: named by --parameter, so adopted with a warning.
    assert "Warning: " + KP + ": real holds 0.0 on iii.local, not the adopted 1.25; adopted because --parameter names it" in err
    assert "Nothing is written to the Pi and nothing is committed." in err
    assert ("iii config adopt --profile opti_track --host iii.local --parameter "
            "'/control/maneuver_controller/cable_landing_line_pid_along_k*' --operation-id iii-adopt-calibration --confirm --non-interactive") in out
    assert _texts(workspace) == before

    code, result = _json(workspace, *ADOPT_GAINS, "--operation-id", "iii-adopt-calibration", "--confirm",
                         "--non-interactive")
    assert code == 0 and result["code"] == "III_CONFIG_ADOPTED", result
    assert len([f for f in result["findings"] if f["severity"] == "warning"]) == 3
    after = _texts(workspace)
    assert _changed(before[REAL], after[REAL]) == [
        ("    /control/maneuver_controller/cable_landing_line_pid_along_kp: 0.0", "    /control/maneuver_controller/cable_landing_line_pid_along_kp: 1.25"),
        ("    /control/maneuver_controller/cable_landing_line_pid_along_ki: 0.0", "    /control/maneuver_controller/cable_landing_line_pid_along_ki: 0.5"),
        ("    /control/maneuver_controller/cable_landing_line_pid_along_kd: 0.0", "    /control/maneuver_controller/cable_landing_line_pid_along_kd: 0.75"),
    ]
    assert after[SIM] == before[SIM]
    assert result["payload"]["written"] == [REAL, MANIFEST]
    assert result["payload"]["contract_check"]["manifest_id"] == json.loads(after[MANIFEST])["manifest_id"]
    # Still valid for the package: the check on the written files.
    assert config_adopt.contract_check(workspace)["manifest_id"] == json.loads(after[MANIFEST])["manifest_id"]
    assert [action["command"][:4] for action in result["next_actions"]] == [
        ["git", "-C", "src/III-Drone-Configuration", "diff"],
        ["colcon", "test", "--base-paths", "src"],
        ["git", "-C", "src/III-Drone-Configuration", "commit"],
        ["./scripts/git/update_submodule_lock.sh"],
        ["iii", "deploy", "dev", "--host"],
        ["iii", "config", "sync", "--profile"],
    ]
    assert result["next_actions"][5]["command"][4] == "real"
    assert "Nothing was written to the Pi and nothing was committed." in result["summary"]
    # Nothing on the Pi changed and nothing was committed.
    assert pi.values("opti_track")[KP] == 1.25 and pi.values("real")[KP] == 0.0

    code, again = _json(workspace, *ADOPT_GAINS, "--operation-id", "iii-adopt-calibration", "--confirm",
                        "--non-interactive")
    assert again["code"] == "III_OPERATION_ALREADY_COMPLETE"
    assert _texts(workspace) == after
    # Now the default holds them: nothing to adopt.
    code, result = _json(workspace, *ADOPT_GAINS, "--confirm", "--non-interactive")
    assert result["code"] == "III_CONFIG_ADOPT_NOTHING"


def test_adopt_from_a_snapshot_on_the_pi_and_from_a_pulled_file(pi, workspace, tmp_path):
    pi.set("opti_track", "snapshots/lab-2026-12-01.yaml", **{KP: 2.5})
    code, result = _json(workspace, *ADOPT_GAINS, "--from", "snapshot:snapshots/lab-2026-12-01.yaml",
                         "--confirm", "--non-interactive")
    assert code == 0, result
    assert [item["name"] for item in result["payload"]["changes"]] == [KP]
    assert yaml.safe_load((workspace / REAL).read_text())["/**"]["ros__parameters"][KP] == 2.5
    assert result["payload"]["source"]["from"] == "snapshot"

    pulled = tmp_path / "pulled.yaml"
    pulled.write_text(pi.living["opti_track"]["tracked/default.yaml"])
    code, result = _json(workspace, *ADOPT_GAINS, "--from", f"file:{pulled}", "--confirm", "--non-interactive")
    assert code == 0, result
    values = yaml.safe_load((workspace / REAL).read_text())["/**"]["ros__parameters"]
    assert {name: values[name] for name in PID_GAINS} == PID_GAINS
    assert config_adopt.contract_check(workspace)["manifest_id"] == json.loads((workspace / MANIFEST).read_text())["manifest_id"]


# --- The retained plan --------------------------------------------------------------------


def test_a_retained_plan_is_refused_when_the_values_changed(pi, workspace):
    before = _texts(workspace)
    code, _, _ = _iii(workspace, *ADOPT_GAINS, "--dry-run", "--operation-id", "iii-adopt-stale")
    assert code == 0
    pi.set("opti_track", "tracked/default.yaml", **{KP: 1.5})
    code, result = _json(workspace, *ADOPT_GAINS, "--operation-id", "iii-adopt-stale", "--confirm", "--non-interactive")
    assert result["outcome"] == "rejected"
    assert (f"the values read changed since plan iii-adopt-stale was made: {KP} was 1.25, now 1.5"
            in result["findings"][0]["message"])
    assert _texts(workspace) == before


def test_a_retained_plan_is_refused_when_the_tracked_default_changed(pi, workspace):
    _iii(workspace, *ADOPT_GAINS, "--dry-run", "--operation-id", "iii-adopt-edited")
    path = workspace / REAL
    path.write_text(path.read_text() + "# edited by hand\n")
    edited = _texts(workspace)
    code, result = _json(workspace, *ADOPT_GAINS, "--operation-id", "iii-adopt-edited", "--confirm", "--non-interactive")
    assert result["outcome"] == "rejected"
    assert "real/tracked/default.yaml changed since plan iii-adopt-edited was made" in result["findings"][0]["message"]
    assert _texts(workspace) == edited


# --- The shared default ----------------------------------------------------------------------


def test_a_value_the_other_profile_holds_differently_needs_parameter(pi, workspace):
    before = _texts(workspace)
    # Selected by --node only: real holds 0.0 on the Pi, so it is refused.
    code, result = _json(workspace, "config", "adopt", "--profile", "opti_track", "--host", "iii.local",
                         "--node", "/control/maneuver_controller", "--confirm", "--non-interactive")
    assert result["outcome"] == "rejected"
    message = result["findings"][0]["message"]
    assert f"{KP}: real holds 0.0 on iii.local, not the adopted 1.25; name it with --parameter" in message
    assert _texts(workspace) == before

    # real holds the same value: no conflict, adopted without naming it.
    for name, value in PID_GAINS.items():
        pi.set("real", "tracked/default.yaml", **{name: value})
    code, result = _json(workspace, "config", "adopt", "--profile", "opti_track", "--host", "iii.local",
                         "--node", "/control/maneuver_controller", "--confirm", "--non-interactive")
    assert code == 0 and result["code"] == "III_CONFIG_ADOPTED", result
    assert result["payload"]["conflicts"] == [] and result["payload"]["partners"] == ["real"]


def test_a_partner_that_cannot_be_read_is_noted(pi, workspace):
    pi.living.pop("real")
    code, result = _json(workspace, *ADOPT_GAINS, "--confirm", "--non-interactive")
    assert code == 0, result
    assert any("real's values on iii.local could not be compared" in item["message"] for item in result["findings"])
    # sim and hil share sim: hil is the partner there.
    from iii import config_read
    assert config_read.family_partners(workspace, "hil") == ["sim"]
    assert config_read.family_partners(workspace, "real") == ["opti_track"]


def test_no_filter_adopts_every_differing_value(pi, workspace):
    for name, value in PID_GAINS.items():
        pi.set("real", "tracked/default.yaml", **{name: value})
    pi.set("real", "tracked/default.yaml", **{STICK: 0.4})
    code, result = _json(workspace, "config", "adopt", "--profile", "opti_track", "--host", "iii.local",
                         "--confirm", "--non-interactive")
    assert code == 0, result
    assert sorted(item["name"] for item in result["payload"]["changes"]) == sorted([*PID_GAINS, STICK])
    assert result["payload"]["parameters_read"] == len(pi.values("opti_track"))


def test_adopt_refuses_on_the_pi(pi, workspace, tmp_path, monkeypatch):
    marker = tmp_path / "runtime.env"
    marker.write_text("III_SYSTEM_PROFILE=real\n")
    monkeypatch.setattr(config_adopt, "PI_RUNTIME_ENV", marker)
    code, result = _json(workspace, *ADOPT_GAINS, "--confirm", "--non-interactive")
    assert "this computer is the Pi" in result["findings"][0]["message"]


def test_the_help_says_it_writes_no_pi():
    out = StringIO()
    main(["config", "adopt", "--help"], stdout=out, stderr=StringIO())
    flat = " ".join(out.getvalue().split())
    assert "Nothing is written to the Pi and nothing is committed" in flat
    assert "real and opti_track share real, sim and hil share sim" in flat

