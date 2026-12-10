import json
from argparse import Namespace
from io import StringIO

import iii.mission as mission
from iii.__main__ import main
from iii.result import Outcome


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def command(self, command_id, parameters):
        self.calls.append((command_id, parameters))
        return self.response


def _catalog():
    return {
        "schema": "iii.mission-catalog/v1",
        "catalog_hash": "sha256:" + "a" * 64,
        "scope": "local",
        "active_profile": "sim",
        "entries": [
            {"id": "inspection-production", "classification": "production", "available": True},
            {
                "id": "flight-test",
                "classification": "test",
                "available": False,
                "unavailable_reason": "incompatible with profile sim",
            },
        ],
    }


def test_list_and_show_use_runtime_commands_and_never_emit_absolute_paths(monkeypatch):
    client = FakeClient({"accepted": True, "result": {"catalog": _catalog()}})
    monkeypatch.setattr(mission, "_client", lambda: client)
    listed = mission.list_entries(Namespace(all=True))
    assert listed.outcome is Outcome.SUCCESS
    # list also asks for the status, to mark the selected mission.
    assert client.calls == [(mission.LIST_COMMAND, {"all": True}), (mission.STATUS_COMMAND, {})]
    assert "unavailable: incompatible" in listed.payload["display"]
    assert "/home/" not in str(listed.payload)

    client.response = {
        "accepted": True,
        "result": {"entry": _catalog()["entries"][0], "catalog_hash": "sha256:" + "a" * 64},
    }
    shown = mission.show(Namespace(catalog_id="inspection-production"))
    assert shown.code == "III_MISSION_CATALOG_SHOW"
    assert client.calls[-1] == (
        mission.SHOW_COMMAND,
        {"catalog_id": "inspection-production", "all": True},
    )


def test_status_reports_installed_identity(monkeypatch):
    specification = {
        "catalog_id": "inspection-production",
        "catalog_hash": "sha256:" + "a" * 64,
        "entry_hash": "sha256:" + "b" * 64,
        "default_catalog_id": "inspection-production",
        "active_profile": "real",
        "classification": "production",
        "temporary_override": False,
        "catalog_ready": True,
    }
    client = FakeClient({"accepted": True, "result": {"status": {"specification": specification}}})
    monkeypatch.setattr(mission, "_client", lambda: client)
    result = mission.status(Namespace())
    assert result.outcome is Outcome.SUCCESS
    assert result.payload["status"]["specification"]["catalog_id"] == "inspection-production"


def test_selection_is_explicit_and_preserves_experimental_warning(monkeypatch):
    response = {
        "accepted": True,
        "result": {
            "message": "selected",
            "active_catalog_id": "reach-charge-leave-experimental",
            "active_entry_hash": "sha256:" + "b" * 64,
            "temporary_override": True,
            "warning": "EXPERIMENTAL mission selected for this runtime session",
        },
    }
    client = FakeClient(response)
    monkeypatch.setattr(mission, "_client", lambda: client)
    selected = mission.select(Namespace(catalog_id="reach-charge-leave-experimental", default=False))
    assert selected.outcome is Outcome.WARNING
    assert selected.findings[0].code == "III_MISSION_EXPERIMENTAL_WARNING"
    assert client.calls == [
        (
            mission.SELECT_COMMAND,
            {"default": False, "catalog_id": "reach-charge-leave-experimental"},
        )
    ]
    assert mission.select(Namespace(catalog_id=None, default=False)).outcome is Outcome.REJECTED
    assert mission.select(Namespace(catalog_id="id", default=True)).outcome is Outcome.REJECTED


def test_default_selection_and_runtime_rejection(monkeypatch):
    client = FakeClient(
        {
            "accepted": True,
            "result": {
                "message": "restored default",
                "active_catalog_id": "inspection-production",
                "active_entry_hash": "sha256:" + "b" * 64,
                "temporary_override": False,
                "warning": None,
            },
        }
    )
    monkeypatch.setattr(mission, "_client", lambda: client)
    selected = mission.select(Namespace(catalog_id=None, default=True))
    assert selected.outcome is Outcome.SUCCESS
    assert client.calls[-1] == (mission.SELECT_COMMAND, {"default": True})

    client.response = {"accepted": False, "rejection": {"message": "vehicle is not confirmed disarmed"}}
    rejected = mission.select(Namespace(catalog_id="inspection-production", default=False))
    assert rejected.outcome is Outcome.REJECTED
    assert "disarmed" in rejected.findings[0].message


def test_absolute_runtime_path_is_fail_closed(monkeypatch):
    client = FakeClient({"accepted": True, "result": {"entry": {"id": "bad", "source": "/tmp/bad.yaml"}}})
    monkeypatch.setattr(mission, "_client", lambda: client)
    result = mission.show(Namespace(catalog_id="bad"))
    assert result.code == "III_MISSION_CATALOG_PATH_LEAK"
    assert result.outcome is Outcome.REJECTED


def test_ros_graph_names_are_not_misclassified_as_filesystem_paths(monkeypatch):
    client = FakeClient(
        {
            "accepted": True,
            "result": {
                "status": {
                    "specification": {"catalog_ready": True},
                    "latest": {
                        "intents": [
                            {
                                "service_name": "/mission/inspection_demo/trigger_recharge_now"
                            }
                        ]
                    },
                }
            },
        }
    )
    monkeypatch.setattr(mission, "_client", lambda: client)

    result = mission.status(Namespace())

    assert result.code == "III_MISSION_CATALOG_STATUS"
    assert result.outcome is Outcome.SUCCESS


def test_parser_routes_read_only_and_retains_selection_before_mutation(monkeypatch, tmp_path):
    client = FakeClient({"accepted": True, "result": {"catalog": _catalog()}})
    monkeypatch.setattr(mission, "_client", lambda: client)
    stdout = StringIO()
    assert main(["mission", "list", "--all", "--json"], stdout=stdout, stderr=StringIO()) == 0
    payload = json.loads(stdout.getvalue())
    assert payload["code"] == "III_MISSION_CATALOG_LIST"
    # list also asks for the status, to mark the selected mission.
    assert client.calls == [(mission.LIST_COMMAND, {"all": True}), (mission.STATUS_COMMAND, {})]

    monkeypatch.setenv("III_OPERATION_STATE_DIR", str(tmp_path / "operations"))
    client.calls.clear()
    stdout = StringIO()
    status = main(
        ["mission", "select", "inspection-production", "--non-interactive", "--json"],
        stdout=stdout,
        stderr=StringIO(),
    )
    planned = json.loads(stdout.getvalue())
    assert status == Outcome.REJECTED.exit_code
    assert planned["code"] == "III_REQUIRED_INPUT"
    assert planned["operation"]["state"] == "planned"
    assert client.calls == []

    operation_id = planned["operation"]["id"]
    client.response = {
        "accepted": True,
        "result": {
            "message": "selected",
            "active_catalog_id": "inspection-production",
            "active_entry_hash": "sha256:" + "b" * 64,
            "temporary_override": False,
            "warning": None,
        },
    }
    stdout = StringIO()
    status = main(
        [
            "mission", "select", "inspection-production",
            "--operation-id", operation_id, "--confirm", "--non-interactive", "--json",
        ],
        stdout=stdout,
        stderr=StringIO(),
    )
    applied = json.loads(stdout.getvalue())
    assert status == 0
    assert applied["code"] == "III_MISSION_CATALOG_SELECTED"
    assert client.calls == [
        (mission.SELECT_COMMAND, {"default": False, "catalog_id": "inspection-production"})
    ]


class RoutingClient:
    """Answers each mission command with its own response."""

    def __init__(self, responses):
        self.responses = responses

    def command(self, command_id, parameters):
        return self.responses[command_id]


def _opti_track_catalog():
    return {
        "active_profile": "opti_track",
        "profiles": {"opti_track": {"default_entry_id": "opti-track-hover"}},
        "entries": [
            {"id": "opti-track-cycle", "classification": "experimental", "available": True},
            {"id": "opti-track-hover", "classification": "production", "available": True},
            {"id": "opti-track-mode-loop", "classification": "experimental", "available": True},
        ],
    }


def _status(catalog_id):
    return {"accepted": True, "result": {"status": {
        "active_spec_id": catalog_id,
        "specification": {"catalog_id": catalog_id, "default_catalog_id": "opti-track-hover"},
    }}}


def test_list_marks_the_selected_and_the_default_mission_in_aligned_columns(monkeypatch):
    monkeypatch.setattr(mission, "_client", lambda: RoutingClient({
        mission.LIST_COMMAND: {"accepted": True, "result": {"catalog": _opti_track_catalog()}},
        mission.STATUS_COMMAND: _status("opti-track-cycle"),
    }))
    listed = mission.list_entries(Namespace(all=False))
    lines = listed.payload["display"].splitlines()
    table = lines[:4]
    assert table[0].split() == ["CATALOG", "ID", "CLASS", "AVAILABILITY"]
    # Columns start at the same offset on every row.
    for column in ("CLASS", "AVAILABILITY"):
        offset = table[0].index(column)
        assert all(row[offset - 2:offset] == "  " and row[offset] != " " for row in table[1:])
    assert table[1].startswith("*") and "opti-track-cycle" in table[1] and table[1].endswith("selected")
    assert table[2].endswith("profile default") and not table[2].startswith("*")
    assert listed.summary == "3 missions for profile opti_track; selected: opti-track-cycle."
    assert listed.payload["selected"] == "opti-track-cycle"
    assert listed.payload["default"] == "opti-track-hover"
    assert "iii mission select <CATALOG ID>" in listed.payload["display"]


def test_list_says_when_the_selected_mission_is_the_default(monkeypatch):
    monkeypatch.setattr(mission, "_client", lambda: RoutingClient({
        mission.LIST_COMMAND: {"accepted": True, "result": {"catalog": _opti_track_catalog()}},
        mission.STATUS_COMMAND: _status("opti-track-hover"),
    }))
    listed = mission.list_entries(Namespace(all=False))
    assert listed.summary.endswith("selected: opti-track-hover (the profile default).")
    row = [line for line in listed.payload["display"].splitlines() if "opti-track-hover" in line][0]
    assert row.startswith("*") and row.endswith("selected, profile default")


def test_list_still_lists_when_the_status_is_refused(monkeypatch):
    monkeypatch.setattr(mission, "_client", lambda: RoutingClient({
        mission.LIST_COMMAND: {"accepted": True, "result": {"catalog": _opti_track_catalog()}},
        mission.STATUS_COMMAND: {"accepted": False, "message": "mission executor unavailable"},
    }))
    listed = mission.list_entries(Namespace(all=False))
    assert listed.outcome is Outcome.SUCCESS
    assert "The selected mission is unknown: mission executor unavailable." in listed.payload["display"]
    assert "profile default" in listed.payload["display"]
    assert not any(line.startswith("*") for line in listed.payload["display"].splitlines())


def test_abbreviated_routing_options_are_not_forwarded_or_shown():
    from iii.runtime_routing import _strip_host

    assert _strip_host(["--host", "iii.local", "mission", "list"]) == ["mission", "list"]
    assert _strip_host(["--ho=pi", "system", "status", "--hos", "pi"]) == ["system", "status"]
    assert _strip_host(["system", "start", "--confirm"]) == ["system", "start", "--confirm"]


def test_status_shows_the_selection_stored_on_the_vehicle_and_its_last_refusal(monkeypatch):
    specification = {
        "catalog_id": "inspection-production",
        "default_catalog_id": "inspection-production",
        "catalog_ready": True,
        "selection_source": "fallback",
        "selection_note": "the stored mission selection field-hover changed since it was selected",
        "selection_persisted": True,
        "last_selection_refusal": "mission selection refused: PX4 reports the vehicle armed",
        "last_selection_refusal_at": "2026-12-09T12:00:00Z",
    }
    client = FakeClient({"accepted": True, "result": {"status": {"specification": specification}}})
    monkeypatch.setattr(mission, "_client", lambda: client)
    result = mission.status(Namespace())
    # A fallback needs the operator's attention.
    assert result.outcome is Outcome.WARNING
    display = result.payload["display"]
    assert "Selection: the profile default: the stored selection could not be restored" in display
    assert "Selection note: the stored mission selection field-hover changed" in display
    assert "Last refused selection (2026-12-09T12:00:00Z): mission selection refused" in display

    specification.update(selection_source="restored", selection_note=None, last_selection_refusal=None)
    result = mission.status(Namespace())
    assert result.outcome is Outcome.SUCCESS
    assert "restored from the vehicle's store at start" in result.payload["display"]


def test_select_default_is_the_documented_reset(monkeypatch):
    from iii.__main__ import build_parser

    parser = build_parser()
    arguments = parser.parse_args(["mission", "select", "--default"])
    assert arguments.default is True and arguments.catalog_id is None
    assert arguments.func is mission.select
