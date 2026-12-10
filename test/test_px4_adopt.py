"""`iii px4 param-baseline --adopt`: the flight controller's values into the baseline files.

The flight controller is a fake behind the Pi's Runtime API client or the USB
link; the baseline files are temporary copies of the workspace's. The
workspace's own deployment/px4 must not change.
"""

from __future__ import annotations

import hashlib
from io import StringIO
import json
from pathlib import Path
import shutil
import struct
from types import SimpleNamespace

import pytest

from iii import px4_adopt, px4_baseline
from iii.__main__ import main
from iii.result import Outcome
from iii.runtime_api_client import RuntimeApiError
from iii_drone_contracts.px4_parameters import (
    ADOPTED_HEADING,
    BaselineError,
    parse_baseline,
)

ROOT = Path(__file__).resolve().parents[3]
REAL_PX4 = ROOT / "deployment/px4"
TODAY = "2026-12-07"


def _f32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


def _tree_digest(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


@pytest.fixture(scope="module", autouse=True)
def _the_workspaces_baselines_never_change():
    before = _tree_digest(REAL_PX4)
    yield
    assert _tree_digest(REAL_PX4) == before


@pytest.fixture
def workspace(monkeypatch, tmp_path: Path):
    """A copy of the workspace's baseline files and snapshots directory."""

    target = tmp_path / "ws"
    shutil.copytree(REAL_PX4 / "parameters", target / "deployment/px4/parameters")
    (target / "deployment/px4/snapshots").mkdir()
    monkeypatch.chdir(target)
    monkeypatch.setattr(px4_adopt, "PI_RUNTIME_ENV", tmp_path / "no-runtime.env")
    monkeypatch.setattr(px4_adopt, "_today", lambda: TODAY)
    monkeypatch.setenv("III_OPERATION_STATE_DIR", str(tmp_path / "operations"))
    return target


def _file(workspace: Path, profile: str) -> Path:
    return workspace / f"deployment/px4/parameters/{profile}.params"


def _px4_values(profile: str) -> dict[str, int | float]:
    """The baseline's values as PX4 holds them: float32, plus parameters outside it."""

    values = {
        name: (_f32(value) if isinstance(value, float) else value)
        for name, value in parse_baseline((REAL_PX4 / f"parameters/{profile}.params").read_text()).items()
    }
    values.update({"THR_MDL_FAC": _f32(0.3), "CAL_ACC0_ID": 1310988, "SENS_BOARD_X_OFF": _f32(1e-06)})
    return values


# New motors: hover thrust and the PWM maximum change (shared by real and
# opti_track), and the outdoor speed limit (real only by design).
NEW_MOTORS = {
    "MPC_THR_HOVER": _f32(0.62),
    **{f"PWM_MAIN_MAX{n}": 1950 for n in range(1, 5)},
    "MPC_XY_VEL_MAX": _f32(4.0),
}


class _Pi:
    """The Pi's Runtime API client in front of a flight controller."""

    def __init__(self, values, *, profile="real", applicable=True, unlisted=(), missing_endpoint=False):
        self.values = dict(values)
        self.profile, self.applicable = profile, applicable
        self.unlisted = set(unlisted)
        self.missing_endpoint = missing_endpoint
        self.reads: list[list[str] | None] = []
        self.applied = 0

    def px4_parameter_baseline(self):
        return {"profile": self.profile, "applicable": self.applicable, "checked": True,
                "ros_domain_id": 42, "mismatches": []}

    def px4_parameters(self, names=None):
        if self.missing_endpoint:
            raise RuntimeApiError("Runtime API request failed with HTTP 404: Not Found")
        self.reads.append(None if names is None else list(names))
        chosen = [name for name in self.values if name not in self.unlisted] if names is None else names
        response = {
            "profile": self.profile, "applicable": self.applicable, "read": True,
            "complete": names is None,
            "parameters": [
                {"name": name, "type": 9 if isinstance(self.values[name], float) else 6,
                 "value": self.values[name]}
                for name in chosen if name in self.values
            ],
            "missing": [name for name in chosen if name not in self.values],
        }
        # Through JSON, as the Runtime API answers.
        return json.loads(json.dumps(response))

    def apply_px4_parameter_baseline(self):
        self.applied += 1
        raise AssertionError("--adopt must never write to the flight controller")


class _Link:
    """The flight controller's USB port."""

    def __init__(self, values, *, unlisted=()):
        self.values, self.unlisted = dict(values), set(unlisted)
        self.writes, self.reboots, self.closed = [], 0, 0

    def read_all_parameters(self):
        return {name: value for name, value in self.values.items() if name not in self.unlisted}

    def read_parameters(self, names):
        return {name: self.values.get(name) for name in names}

    def write_parameter(self, name, value):
        self.writes.append((name, value))

    def reboot(self):
        self.reboots += 1

    def vehicle_state(self):
        raise AssertionError("--adopt needs no vehicle state")

    def close(self):
        self.closed += 1


def _through_pi(monkeypatch, pi):
    monkeypatch.setattr(px4_baseline, "_api", lambda args, timeout: pi)
    monkeypatch.setattr(px4_baseline.glob, "glob", lambda _pattern: pytest.fail("USB must not be used"))


def _over_usb(monkeypatch, link, *, pi_error="Runtime API unavailable at http://pi.local:8765"):
    class Down:
        def px4_parameter_baseline(self):
            raise RuntimeApiError(pi_error)

    monkeypatch.setattr(px4_baseline, "_api", lambda args, timeout: Down())
    monkeypatch.setattr(px4_baseline.glob, "glob", lambda _pattern: ["/dev/serial/by-id/usb-PX4"])
    monkeypatch.setattr(px4_baseline, "_connect_usb", lambda _device: link)


def _iii(*argv, stdin=""):
    out, err = StringIO(), StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=StringIO(stdin))
    return code, out.getvalue(), err.getvalue()


def _json(*argv, stdin=""):
    code, out, _ = _iii(*argv, "--json", stdin=stdin)
    return code, json.loads(out)


# --- The shared rule and the plan -----------------------------------------------


def _texts(workspace: Path) -> dict[str, str]:
    return {profile: _file(workspace, profile).read_text() for profile in ("real", "opti_track", "hil")}


def test_a_value_both_aircraft_baselines_share_is_adopted_into_both(workspace):
    adoption = px4_adopt.plan_adoption("real", _texts(workspace), {**_px4_values("real"), **NEW_MOTORS})
    changes = {item["name"]: item for item in adoption["changes"]}
    assert set(changes) == set(NEW_MOTORS)
    # Same value in both before adoption: both files.
    assert changes["MPC_THR_HOVER"]["write"] == {"real": "0.62", "opti_track": "0.62"}
    assert changes["MPC_THR_HOVER"]["baseline"] == "0.45"
    assert changes["PWM_MAIN_MAX1"]["write"] == {"real": "1950", "opti_track": "1950"}
    # Different by design (5.0 outdoors, 1.5 in the cage): the named profile only.
    assert changes["MPC_XY_VEL_MAX"]["write"] == {"real": "4.0"}
    assert adoption["added"] == [] and adoption["warnings"] == []


def test_opti_track_adopts_into_real_only_what_they_share(workspace):
    values = {**_px4_values("opti_track"), "MPC_THR_HOVER": _f32(0.62), "EKF2_EV_DELAY": _f32(12.5)}
    adoption = px4_adopt.plan_adoption("opti_track", _texts(workspace), values)
    changes = {item["name"]: item["write"] for item in adoption["changes"]}
    assert changes == {
        "MPC_THR_HOVER": {"opti_track": "0.62", "real": "0.62"},
        # Measured in the lab; real holds 0.0 (no external vision outdoors).
        "EKF2_EV_DELAY": {"opti_track": "12.5"},
    }


def test_hil_is_never_shared(workspace):
    values = {**_px4_values("hil"), "MAV_2_UDP_PRT": 14600}
    adoption = px4_adopt.plan_adoption("hil", _texts(workspace), values)
    assert adoption["changes"] == [
        {"name": "MAV_2_UDP_PRT", "baseline": "14542", "flight_controller": "14600",
         "write": {"hil": "14600"}}
    ]


def test_the_stack_domain_is_not_adopted(workspace):
    values = {**_px4_values("real"), "UXRCE_DDS_DOM_ID": 17}
    adoption = px4_adopt.plan_adoption("real", _texts(workspace), values)
    assert adoption["changes"] == []
    assert "follows the Pi's provisioned ROS domain" in adoption["notes"][0]


def test_added_parameters_are_typed_and_checked(workspace):
    texts = _texts(workspace)
    values = _px4_values("real")
    adoption = px4_adopt.plan_adoption("real", texts, values, ["THR_MDL_FAC", "CAL_ACC0_ID"])
    assert adoption["added"] == [
        {"name": "THR_MDL_FAC", "text": "0.3", "type": 9},
        {"name": "CAL_ACC0_ID", "text": "1310988", "type": 6},
    ]
    with pytest.raises(BaselineError, match="the flight controller has no parameter NO_SUCH_PARAM"):
        px4_adopt.plan_adoption("real", texts, values, ["NO_SUCH_PARAM"])
    with pytest.raises(BaselineError, match="MPC_THR_HOVER is already in the real baseline"):
        px4_adopt.plan_adoption("real", texts, values, ["MPC_THR_HOVER"])
    # opti_track only: real must hold every parameter opti_track sets.
    lab = px4_adopt.plan_adoption("opti_track", texts, _px4_values("opti_track"), ["THR_MDL_FAC"])
    assert "added to opti_track only" in lab["warnings"][0]


def test_a_baseline_parameter_the_flight_controller_lacks_is_refused(workspace):
    values = _px4_values("real")
    del values["SENS_EN_INA226"]
    with pytest.raises(BaselineError, match="did not return SENS_EN_INA226 of the real baseline"):
        px4_adopt.plan_adoption("real", _texts(workspace), values)


def test_an_integer_row_cannot_take_a_fractional_value(workspace):
    values = {**_px4_values("real"), "FD_FAIL_P": 60.5}
    with pytest.raises(BaselineError, match="FD_FAIL_P is 60.5 on the flight controller.*TYPE column"):
        px4_adopt.plan_adoption("real", _texts(workspace), values)


def test_snapshots_are_named_by_profile_and_date_and_never_overwritten(tmp_path):
    assert px4_adopt.free_snapshot_path(tmp_path, "real-2026-12-07") == tmp_path / "real-2026-12-07.params"
    (tmp_path / "real-2026-12-07.params").write_text("x")
    assert px4_adopt.free_snapshot_path(tmp_path, "real-2026-12-07") == tmp_path / "real-2026-12-07-2.params"
    (tmp_path / "real-2026-12-07-2.params").write_text("x")
    assert px4_adopt.free_snapshot_path(tmp_path, "real-2026-12-07") == tmp_path / "real-2026-12-07-3.params"


# --- The read paths ---------------------------------------------------------------


def _args(**overrides):
    values = {"profile": "real", "host": "pi.local", "usb_device": None, "ros_domain_id": None,
              "adopt": True, "add": None, "snapshot": False}
    return SimpleNamespace(**{**values, **overrides})


def test_the_pi_reads_the_baseline_by_name_and_everything_for_a_snapshot(monkeypatch, workspace):
    values = {**_px4_values("real"), **NEW_MOTORS}
    pi = _Pi(values, unlisted={"SENS_EN_INA226"})
    _through_pi(monkeypatch, pi)
    plan = px4_adopt.plan(_args())
    assert plan["path"] == "pi" and plan["host"] == "pi.local"
    assert pi.reads == [list(parse_baseline(_file(workspace, "real").read_text()))]
    assert {item["name"] for item in plan["changes"]} == set(NEW_MOTORS)

    pi.reads.clear()
    plan = px4_adopt.plan(_args(snapshot=True))
    # Every listed parameter, then the unlisted baseline one by name.
    assert pi.reads == [None, ["SENS_EN_INA226"]]
    assert plan["snapshot"] == {"path": f"deployment/px4/snapshots/real-{TODAY}.params",
                                "stem": f"real-{TODAY}", "parameters": len(values)}
    assert plan["read"] == dict(sorted(values.items()))
    assert pi.applied == 0


def test_an_old_runtime_api_without_the_read_names_the_deploy(monkeypatch, workspace):
    _through_pi(monkeypatch, _Pi(_px4_values("real"), missing_endpoint=True))
    with pytest.raises(RuntimeError, match="cannot read parameters yet.*iii deploy dev"):
        px4_adopt.plan(_args())


def test_a_pi_on_another_profile_is_not_used_and_usb_reads_instead(monkeypatch, workspace):
    link = _Link({**_px4_values("real"), **NEW_MOTORS}, unlisted={"SENS_EN_INA226"})
    _over_usb(monkeypatch, link)
    plan = px4_adopt.plan(_args(snapshot=True, add=["THR_MDL_FAC"]))
    assert plan["path"] == "usb" and plan["device"] == "/dev/serial/by-id/usb-PX4"
    assert "SENS_EN_INA226" in plan["read"] and plan["added"][0]["name"] == "THR_MDL_FAC"
    assert link.writes == [] and link.reboots == 0 and link.closed == 1

    class OtherProfile(_Pi):
        pass

    monkeypatch.setattr(px4_baseline, "_api", lambda args, timeout: OtherProfile({}, profile="hil"))
    link = _Link(_px4_values("real"))
    monkeypatch.setattr(px4_baseline, "_connect_usb", lambda _device: link)
    assert px4_adopt.plan(_args())["path"] == "usb"


def test_no_path_names_both_reasons(monkeypatch, workspace):
    _over_usb(monkeypatch, None)
    monkeypatch.setattr(px4_baseline.glob, "glob", lambda _pattern: [])
    with pytest.raises(RuntimeError, match="no path to the flight controller. Pi: Runtime API unavailable"):
        px4_adopt.plan(_args())


def test_the_pis_own_cli_refuses(monkeypatch, workspace, tmp_path):
    marker = tmp_path / "runtime.env"
    marker.write_text("III_SYSTEM_PROFILE=real\n")
    monkeypatch.setattr(px4_adopt, "PI_RUNTIME_ENV", marker)
    with pytest.raises(RuntimeError, match="this computer is the Pi.*workstation or laptop checkout"):
        px4_adopt.plan(_args())


def test_add_and_snapshot_need_adopt(monkeypatch, workspace):
    with pytest.raises(RuntimeError, match="--add and --snapshot work with --adopt only"):
        px4_baseline.plan(_args(adopt=False, snapshot=True))
    with pytest.raises(RuntimeError, match="--adopt never writes"):
        px4_adopt.plan(_args(ros_domain_id=7))


# --- End to end through the CLI ------------------------------------------------


ADOPT = ("px4", "param-baseline", "--profile", "real", "--adopt", "--host", "pi.local")


def _changed_lines(before: str, after: str) -> list[tuple[str, str]]:
    old, new = before.splitlines(), after.splitlines()
    assert len(old) == len(new)
    return [(a, b) for a, b in zip(old, new) if a != b]


def test_dry_run_then_confirm_through_the_pi(monkeypatch, workspace, capsys):
    pi = _Pi({**_px4_values("real"), **NEW_MOTORS})
    _through_pi(monkeypatch, pi)
    before = _texts(workspace)

    code, out, _ = _iii(*ADOPT, "--dry-run", "--operation-id", "iii-adopt-test")
    shown = capsys.readouterr().err
    assert code == 0
    assert "MPC_THR_HOVER:  0.45 → 0.62  (also opti_track)" in shown
    assert "PWM_MAIN_MAX1:  1980 → 1950  (also opti_track)" in shown
    assert "MPC_XY_VEL_MAX: 5.0 → 4.0\n" in shown
    assert "Nothing is written to the flight controller." in shown
    assert ("iii px4 param-baseline --profile real --adopt --host pi.local "
            "--operation-id iii-adopt-test --confirm --non-interactive") in out
    assert _texts(workspace) == before

    code, result = _json(*ADOPT, "--operation-id", "iii-adopt-test", "--confirm", "--non-interactive")
    assert code == 0 and result["code"] == "III_PX4_BASELINE_ADOPTED", result
    assert result["summary"] == (
        "6 flight controller values adopted into the real baseline (5 also into opti_track). "
        "Nothing was written to the flight controller."
    )
    after = _texts(workspace)
    assert _changed_lines(before["real"], after["real"]) == [
        ("1\t1\tPWM_MAIN_MAX1\t1980\t6", "1\t1\tPWM_MAIN_MAX1\t1950\t6"),
        ("1\t1\tPWM_MAIN_MAX2\t1980\t6", "1\t1\tPWM_MAIN_MAX2\t1950\t6"),
        ("1\t1\tPWM_MAIN_MAX3\t1980\t6", "1\t1\tPWM_MAIN_MAX3\t1950\t6"),
        ("1\t1\tPWM_MAIN_MAX4\t1980\t6", "1\t1\tPWM_MAIN_MAX4\t1950\t6"),
        ("1\t1\tMPC_XY_VEL_MAX\t5.0\t9", "1\t1\tMPC_XY_VEL_MAX\t4.0\t9"),
        ("1\t1\tMPC_THR_HOVER\t0.45\t9", "1\t1\tMPC_THR_HOVER\t0.62\t9"),
    ]
    assert [new.split("\t")[2:4] for _, new in _changed_lines(before["opti_track"], after["opti_track"])] == [
        ["PWM_MAIN_MAX1", "1950"], ["PWM_MAIN_MAX2", "1950"], ["PWM_MAIN_MAX3", "1950"],
        ["PWM_MAIN_MAX4", "1950"], ["MPC_THR_HOVER", "0.62"]]
    assert after["hil"] == before["hil"]
    assert [action["command"][:2] for action in result["next_actions"]] == [
        ["git", "diff"], ["python3", "-m"], ["git", "add"], ["git", "commit"], ["iii", "deploy"]]
    assert result["next_actions"][1]["command"] == [
        "python3", "-m", "pytest", "scripts/workspace/test_px4_baselines.py"]
    assert result["payload"]["written"] == [
        "deployment/px4/parameters/real.params", "deployment/px4/parameters/opti_track.params"]
    assert pi.applied == 0
    # The confirmed plan is done; running it again repeats nothing.
    code, again = _json(*ADOPT, "--operation-id", "iii-adopt-test", "--confirm", "--non-interactive")
    assert again["code"] == "III_OPERATION_ALREADY_COMPLETE"
    assert _texts(workspace) == after


def test_a_retained_plan_is_refused_when_the_flight_controller_changed(monkeypatch, workspace, capsys):
    pi = _Pi({**_px4_values("real"), **NEW_MOTORS})
    _through_pi(monkeypatch, pi)
    before = _texts(workspace)
    code, _, _ = _iii(*ADOPT, "--dry-run", "--operation-id", "iii-adopt-stale")
    assert code == 0
    pi.values["MPC_THR_HOVER"] = _f32(0.64)
    code, result = _json(*ADOPT, "--operation-id", "iii-adopt-stale", "--confirm", "--non-interactive")
    assert result["outcome"] == "rejected"
    assert ("the flight controller's values changed since plan iii-adopt-stale was made: "
            "MPC_THR_HOVER was 0.62, now 0.64") in result["findings"][0]["message"]
    assert _texts(workspace) == before


def test_a_retained_plan_is_refused_when_a_baseline_file_changed(monkeypatch, workspace):
    _through_pi(monkeypatch, _Pi({**_px4_values("real"), **NEW_MOTORS}))
    _iii(*ADOPT, "--dry-run", "--operation-id", "iii-adopt-edited")
    path = _file(workspace, "opti_track")
    path.write_text(path.read_text() + "# edited by hand\n")
    code, result = _json(*ADOPT, "--operation-id", "iii-adopt-edited", "--confirm", "--non-interactive")
    assert result["outcome"] == "rejected"
    assert "opti_track.params changed since plan iii-adopt-edited was made" in result["findings"][0]["message"]


def test_interactive_confirmation_over_usb_with_add_and_snapshot(monkeypatch, workspace, capsys):
    values = {**_px4_values("real"), **NEW_MOTORS}
    link = _Link(values, unlisted={"SENS_EN_INA226"})
    _over_usb(monkeypatch, link)
    (workspace / f"deployment/px4/snapshots/real-{TODAY}.params").write_text("earlier\n")
    before = _texts(workspace)

    code, out, _ = _iii(*ADOPT, "--add", "THR_MDL_FAC", "--snapshot", stdin="n\n")
    assert code != 0 and "cancelled" in out.lower()
    assert _texts(workspace) == before

    code, out, _ = _iii(*ADOPT, "--add", "THR_MDL_FAC", "--snapshot", stdin="y\n")
    shown = capsys.readouterr().err
    assert code == 0, out
    assert "+ THR_MDL_FAC: 0.3 (REAL32)" in shown
    assert f"real-{TODAY}-2.params" in shown
    real = _file(workspace, "real").read_text()
    heading = ADOPTED_HEADING.format(date=TODAY)
    assert real.endswith(f"\n\n{heading}\n1\t1\tTHR_MDL_FAC\t0.3\t9\n")
    # --add touches the named profile only.
    assert "THR_MDL_FAC" not in _file(workspace, "opti_track").read_text()
    # The earlier snapshot of the day is kept; this one takes the next name.
    snapshots = workspace / "deployment/px4/snapshots"
    assert (snapshots / f"real-{TODAY}.params").read_text() == "earlier\n"
    snapshot = (snapshots / f"real-{TODAY}-2.params").read_text()
    assert snapshot.startswith(f"# PX4 parameter snapshot: the real flight controller on {TODAY}, complete\n")
    assert "\n# MAV ID\tCOMPONENT ID\tPARAM NAME\tVALUE\tTYPE\n1\t1\t" in snapshot
    assert parse_baseline(snapshot) == {name: pytest.approx(value) for name, value in values.items()}
    assert "1\t1\tSENS_BOARD_X_OFF\t1e-06\t9\n" in snapshot and "\tMPC_THR_HOVER\t0.62\t9\n" in snapshot
    rows = [line.split("\t")[2] for line in snapshot.splitlines() if not line.startswith("#")]
    assert rows == sorted(rows)
    assert "Next:" in out and "git diff deployment/px4" in out
    assert "Result: OK" in out
    assert link.writes == [] and link.reboots == 0

    # A second add on the same date goes into the same section.
    link.values["MOT_SLEW_MAX"] = _f32(0.5)
    code, _, _ = _iii(*ADOPT, "--add", "MOT_SLEW_MAX", stdin="y\n")
    assert code == 0
    real = _file(workspace, "real").read_text()
    assert real.count(heading) == 1
    assert real.endswith(f"{heading}\n1\t1\tTHR_MDL_FAC\t0.3\t9\n1\t1\tMOT_SLEW_MAX\t0.5\t9\n")


def test_nothing_to_adopt_changes_nothing_and_asks_nothing(monkeypatch, workspace, capsys):
    _through_pi(monkeypatch, _Pi(_px4_values("real")))
    before = _texts(workspace)
    code, out, _ = _iii(*ADOPT, stdin="")
    assert code == 0
    assert "The real baseline already holds the flight controller's values; nothing was changed." in out
    assert "[y/N]" not in capsys.readouterr().err + out
    assert _texts(workspace) == before


def test_unknown_or_present_add_names_are_refused_before_anything_changes(monkeypatch, workspace):
    _through_pi(monkeypatch, _Pi({**_px4_values("real"), **NEW_MOTORS}))
    before = _texts(workspace)
    code, result = _json(*ADOPT, "--add", "NO_SUCH_PARAM", "--confirm", "--non-interactive")
    assert result["outcome"] == "rejected"
    assert "the flight controller has no parameter NO_SUCH_PARAM" in result["findings"][0]["message"]
    code, result = _json(*ADOPT, "--add", "MPC_THR_HOVER", "--confirm", "--non-interactive")
    assert "MPC_THR_HOVER is already in the real baseline" in result["findings"][0]["message"]
    assert _texts(workspace) == before


def test_the_help_says_it_only_reads_the_flight_controller():
    code, out, _ = _iii("px4", "param-baseline", "--help")
    flat = " ".join(out.split())
    assert "never writes to it and never reboots it" in flat
    assert "Affects the named profile only" in flat
    assert "--snapshot" in flat and "--add NAME" in flat
