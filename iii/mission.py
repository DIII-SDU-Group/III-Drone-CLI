"""Installed mission-catalog inspection and maintenance-safe selection."""

from __future__ import annotations

import argparse
import json
from typing import Any, Mapping

from .result import CommandResult, Finding, Outcome
from .runtime_api_client import RuntimeApiClient, RuntimeApiError


STATUS_COMMAND = "mission.catalog.status"
LIST_COMMAND = "mission.catalog.list"
SHOW_COMMAND = "mission.catalog.show"
SELECT_COMMAND = "mission.catalog.select"


def _client() -> RuntimeApiClient:
    return RuntimeApiClient.from_env()


def _call(
    command: str,
    command_id: str,
    parameters: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, CommandResult | None]:
    try:
        response = _client().command(command_id, dict(parameters))
    except RuntimeApiError as exc:
        return None, _rejected(command, "III_MISSION_RUNTIME_UNAVAILABLE", str(exc))
    if not response.get("accepted", False):
        rejection = response.get("rejection") if isinstance(response.get("rejection"), dict) else {}
        message = str(rejection.get("message") or response.get("message") or "mission catalog command rejected")
        return None, _rejected(command, "III_MISSION_CATALOG_REJECTED", message)
    result = response.get("result")
    if not isinstance(result, dict):
        return None, _rejected(
            command,
            "III_MISSION_CATALOG_INVALID_RESPONSE",
            "runtime API omitted the mission catalog result",
        )
    violation = _absolute_path_violation(result)
    if violation:
        return None, _rejected(command, "III_MISSION_CATALOG_PATH_LEAK", violation)
    return result, None


def _rejected(command: str, code: str, message: str) -> CommandResult:
    return CommandResult(
        command=command,
        outcome=Outcome.REJECTED,
        summary="The mission catalog operation was refused.",
        code=code,
        findings=(Finding(code, message),),
        terminal_reason="No mission catalog state was changed.",
    )


_ROS_GRAPH_NAME_FIELDS = {
    "service_name",
    "topic",
    "topic_name",
    "node_name",
    "node_namespace",
    "namespace",
}


def _absolute_path_violation(
    value: Any,
    *,
    location: str = "result",
    field_name: str | None = None,
) -> str | None:
    if isinstance(value, dict):
        for key, child in value.items():
            violation = _absolute_path_violation(
                child,
                location=f"{location}.{key}",
                field_name=str(key),
            )
            if violation:
                return violation
    elif isinstance(value, list):
        for index, child in enumerate(value):
            violation = _absolute_path_violation(
                child,
                location=f"{location}[{index}]",
                field_name=field_name,
            )
            if violation:
                return violation
    elif (
        isinstance(value, str)
        and field_name not in _ROS_GRAPH_NAME_FIELDS
        and (value.startswith(("/", "file://")) or ":\\" in value)
    ):
        return f"runtime response exposed a forbidden filesystem path at {location}"
    return None


def status(args: argparse.Namespace) -> CommandResult:
    command = "iii mission status"
    result, failure = _call(command, STATUS_COMMAND, {})
    if failure:
        return failure
    assert result is not None
    state = result.get("status") if isinstance(result.get("status"), dict) else {}
    specification = state.get("specification") if isinstance(state.get("specification"), dict) else {}
    selection = _selection_lines(specification)
    display = "\n".join(
        (
            f"Catalog: {specification.get('catalog_id') or 'unavailable'}",
            f"Catalog hash: {specification.get('catalog_hash') or 'unavailable'}",
            f"Entry hash: {specification.get('entry_hash') or 'unavailable'}",
            f"Default: {specification.get('default_catalog_id') or 'unavailable'}",
            f"Profile: {specification.get('active_profile') or 'unknown'}",
            f"Classification: {specification.get('classification') or 'unknown'}",
            f"Temporary override: {bool(specification.get('temporary_override'))}",
            f"Catalog ready: {bool(specification.get('catalog_ready'))}",
            *selection,
        )
    )
    attention = specification.get("selection_source") == "fallback" or specification.get("selection_persisted") is False
    return CommandResult(
        command=command,
        outcome=Outcome.SUCCESS if specification.get("catalog_ready") and not attention else Outcome.WARNING,
        summary="Mission catalog runtime status returned.",
        code="III_MISSION_CATALOG_STATUS",
        terminal_reason="Nothing was changed.",
        payload_schema="iii.mission-catalog-status/v1",
        payload={"status": state, "display": display},
    )


_SELECTION_SOURCES = {
    "default": "the profile default (nothing stored on the vehicle)",
    "selected": "selected by an operator; stored on the vehicle",
    "restored": "restored from the vehicle's store at start",
    "fallback": "the profile default: the stored selection could not be restored",
}


def _selection_lines(specification: Mapping[str, Any]) -> tuple[str, ...]:
    """The selection as drone state: where it came from, why it fell back, the last refusal."""

    source = str(specification.get("selection_source") or "unknown")
    lines = [f"Selection: {_SELECTION_SOURCES.get(source, 'unknown (an older mission executor)')}"]
    if specification.get("selection_note"):
        lines.append(f"Selection note: {specification['selection_note']}")
    if specification.get("selection_persisted") is False:
        lines.append("Stored: NO - the selection does not survive a restart of the mission executor")
    if specification.get("last_selection_refusal"):
        when = specification.get("last_selection_refusal_at")
        lines.append(
            f"Last refused selection{f' ({when})' if when else ''}: {specification['last_selection_refusal']}"
        )
    return tuple(lines)


def _selected_mission(command: str) -> tuple[str | None, str | None, str | None]:
    """The selected mission, the profile's default, and why they are unknown."""
    result, failure = _call(command, STATUS_COMMAND, {})
    if failure is not None or result is None:
        reason = failure.findings[0].message if failure is not None and failure.findings else "no answer"
        return None, None, reason
    state = result.get("status") if isinstance(result.get("status"), dict) else {}
    specification = state.get("specification") if isinstance(state.get("specification"), dict) else {}
    selected = specification.get("catalog_id") or state.get("active_spec_id")
    return (
        str(selected) if selected else None,
        str(specification["default_catalog_id"]) if specification.get("default_catalog_id") else None,
        None,
    )


def _table(rows: list[list[str]]) -> list[str]:
    """Rows padded to aligned columns; the last column is not padded."""
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]) - 1)]
    return [
        ("  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[-1]).rstrip()
        for row in rows
    ]


def list_entries(args: argparse.Namespace) -> CommandResult:
    command = "iii mission list" + (" --all" if args.all else "")
    result, failure = _call(command, LIST_COMMAND, {"all": bool(args.all)})
    if failure:
        return failure
    assert result is not None
    catalog = result.get("catalog") if isinstance(result.get("catalog"), dict) else {}
    entries = [e for e in (catalog.get("entries") if isinstance(catalog.get("entries"), list) else []) if isinstance(e, dict)]
    profile = catalog.get("active_profile")
    profiles = catalog.get("profiles") if isinstance(catalog.get("profiles"), dict) else {}
    default = (profiles.get(profile) or {}).get("default_entry_id") if isinstance(profiles.get(profile), dict) else None
    selected, status_default, unknown = _selected_mission("iii mission status")
    default = default or status_default

    rows = [["", "CATALOG ID", "CLASS", "AVAILABILITY", ""]]
    for entry in entries:
        catalog_id = str(entry.get("id", "<invalid>"))
        availability = (
            "available"
            if entry.get("available", True)
            else f"unavailable: {entry.get('unavailable_reason', 'incompatible')}"
        )
        notes = [note for note, on in (("selected", catalog_id == selected), ("profile default", catalog_id == default)) if on]
        rows.append([
            "*" if catalog_id == selected else "",
            catalog_id,
            str(entry.get("classification", "unknown")),
            availability,
            ", ".join(notes),
        ])
    lines = _table(rows) if entries else ["No mission catalog entries are available."]
    if entries:
        lines.append("")
        if selected:
            lines.append(
                "* selected: stored on the vehicle; it starts from the GUI, or airborne from the RC "
                "switch's Mission position."
            )
        else:
            lines.append(f"The selected mission is unknown: {unknown}.")
        lines.append(
            "Select another with: iii mission select <CATALOG ID>   "
            "(iii mission select --default resets to the profile default)"
        )

    where = f" for profile {profile}" if profile else ""
    summary = f"{len(entries)} mission{'s' if len(entries) != 1 else ''}{where}"
    if selected:
        summary += f"; selected: {selected}" + (" (the profile default)" if selected == default else "")
    summary += "."
    return CommandResult(
        command=command,
        outcome=Outcome.SUCCESS,
        summary=summary,
        code="III_MISSION_CATALOG_LIST",
        terminal_reason="Nothing was changed.",
        payload_schema="iii.mission-catalog-list/v1",
        payload={
            "catalog": catalog,
            "selected": selected,
            "default": default,
            "display": "\n".join(lines),
        },
    )


def show(args: argparse.Namespace) -> CommandResult:
    command = f"iii mission show {args.catalog_id}"
    result, failure = _call(command, SHOW_COMMAND, {"catalog_id": args.catalog_id, "all": True})
    if failure:
        return failure
    assert result is not None
    return CommandResult(
        command=command,
        outcome=Outcome.SUCCESS,
        summary=f"Mission catalog entry {args.catalog_id} returned.",
        code="III_MISSION_CATALOG_SHOW",
        terminal_reason="Nothing was changed.",
        payload_schema="iii.mission-catalog-entry/v1",
        payload={**result, "display": json.dumps(result, indent=2, sort_keys=True)},
    )


def select(args: argparse.Namespace) -> CommandResult:
    command = "iii mission select --default" if args.default else f"iii mission select {args.catalog_id or ''}".rstrip()
    if bool(args.default) == bool(args.catalog_id):
        return _rejected(
            command,
            "III_MISSION_CATALOG_SELECTION_REQUIRED",
            "select exactly one catalog ID or --default",
        )
    result, failure = _call(
        command,
        SELECT_COMMAND,
        {"default": bool(args.default), **({"catalog_id": args.catalog_id} if args.catalog_id else {})},
    )
    if failure:
        return failure
    assert result is not None
    warning = result.get("warning")
    display = "\n".join(
        line for line in (
            f"Active catalog: {result.get('active_catalog_id')}",
            f"Entry hash: {result.get('active_entry_hash')}",
            f"Temporary override: {bool(result.get('temporary_override'))}",
            f"WARNING: {warning}" if warning else "",
        ) if line
    )
    return CommandResult(
        command=command,
        outcome=Outcome.WARNING if warning else Outcome.SUCCESS,
        summary=str(result.get("message") or "Mission catalog selection completed."),
        code="III_MISSION_CATALOG_SELECTED",
        terminal_reason="The runtime completed and reported the transactional catalog selection.",
        findings=(
            (Finding("III_MISSION_EXPERIMENTAL_WARNING", str(warning), severity="warning"),)
            if warning
            else ()
        ),
        payload_schema="iii.mission-catalog-selection/v1",
        payload={**result, "display": display},
    )


def initialize(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="mission_action")

    status_parser = actions.add_parser("status", help="Show active installed mission catalog identity")
    status_parser.set_defaults(func=status, _iii_mutating=False)

    list_parser = actions.add_parser("list", help="List installed mission catalog entries")
    list_parser.add_argument(
        "--all",
        action="store_true",
        help="Include incompatible classified local entries with reasons",
    )
    list_parser.set_defaults(func=list_entries, _iii_mutating=False)

    show_parser = actions.add_parser("show", help="Show one installed mission catalog entry")
    show_parser.add_argument("catalog_id")
    show_parser.set_defaults(func=show, _iii_mutating=False)

    select_parser = actions.add_parser(
        "select",
        help="Select an installed mission catalog entry; the selection is stored on the vehicle",
    )
    select_parser.add_argument(
        "catalog_id", nargs="?",
        help="the mission's catalog ID, as listed by 'iii mission list' (e.g. opti-track-hover)",
    )
    select_parser.add_argument(
        "--default",
        action="store_true",
        help="Reset to the profile default (clears the selection stored on the vehicle)",
    )
    select_parser.set_defaults(func=select, _iii_mutating=True)
