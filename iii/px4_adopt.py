"""`iii px4 param-baseline --adopt`: take the flight controller's values into a baseline.

When the flight controller changes on purpose (new motors: hover thrust, PWM
and ESC values), its values become the profile's baseline without editing the
files by hand. The command reads the flight controller over the same path as
the apply (the Pi's Runtime API when the Pi runs the profile, otherwise the
flight controller's USB port), shows what differs from the baseline file and,
after confirmation, writes the values into the baseline files of this
workspace checkout, in place: only the VALUE field of existing rows changes.

It only reads the flight controller. It never writes a parameter to it and
never reboots it, so it needs no disarmed or landed state.

real and opti_track are the same aircraft: a parameter both baselines hold
with the same value is adopted into both. One whose value differs between
them (transport, estimator, failsafes and speed limits differ by design) is
adopted into the named profile only. hil shares nothing with them.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import sys
import textwrap
from typing import Any, Mapping, Sequence

from . import px4_baseline as baseline_command
from .operation import OperationStore, default_state_root
from .px4_mavlink import MavlinkError
from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiError

SCHEMA = "iii.px4-parameter-adopt/v1"
COMMAND = baseline_command.COMMAND
# Present on a provisioned Pi only; its CLI does not adopt.
PI_RUNTIME_ENV = Path("/etc/iii/runtime.env")
# Reading every parameter (about 1200) through the Pi takes a while.
_READ_TIMEOUT_SECONDS = 150.0
_NAME = re.compile(r"[A-Za-z0-9_]{1,16}")
# Changed values named in the refusal of a stale plan.
_SHOWN_CHANGES = 8

Number = int | float


def refuse_on_the_pi() -> None:
    if PI_RUNTIME_ENV.exists():
        raise RuntimeError(
            "--adopt writes the baseline files of the workspace checkout it runs in, and "
            f"this computer is the Pi ({PI_RUNTIME_ENV} exists). Adopt from the workstation "
            "or laptop checkout (`iii px4 param-baseline --profile <profile> --adopt --host "
            "<pi>`), commit it there and deploy it with `iii deploy dev`"
        )


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _shown(value: Number | None) -> str:
    from iii_drone_contracts.px4_parameters import float32_text

    if value is None:
        return "absent"
    return float32_text(value) if isinstance(value, float) else str(value)


# --- Reading the flight controller -------------------------------------------


def _reading(args: argparse.Namespace, response: Mapping[str, Any]) -> dict[str, Number]:
    from iii_drone_contracts.px4_parameters import Px4ParameterReading

    reading = Px4ParameterReading.model_validate(response)
    if reading.profile != args.profile or not reading.applicable:
        raise RuntimeError(
            f"the Pi no longer reads the {args.profile} flight controller (it runs "
            f"{reading.profile}"
            f"{'' if reading.applicable else ' against a PX4 that is not the flight controller'})"
        )
    if not reading.read:
        raise RuntimeError(
            f"the Pi could not read the flight controller's parameters: {reading.detail}"
        )
    return reading.values()


def _through_pi(
    args: argparse.Namespace, names: Sequence[str], everything: bool
) -> dict[str, Number]:
    client = baseline_command._api(args, timeout=_READ_TIMEOUT_SECONDS)
    values: dict[str, Number] = {}
    try:
        if everything:
            values.update(_reading(args, client.px4_parameters(None)))
        # PX4 lists only the parameters its modules use; the others are read by name.
        missing = [name for name in names if name not in values]
        if missing:
            values.update(_reading(args, client.px4_parameters(missing)))
    except RuntimeApiError as exc:
        hint = (
            "; this Runtime API cannot read parameters yet: deploy the workspace to the Pi "
            "(`iii deploy dev`) or read over USB"
            if "HTTP 404" in str(exc)
            else ""
        )
        raise RuntimeError(
            f"the Pi at {args.host} could not read the flight controller's parameters: "
            f"{exc}{hint}"
        ) from None
    return values


def read_flight_controller(
    args: argparse.Namespace, names: Sequence[str], *, everything: bool
) -> tuple[dict[str, Number], dict[str, Any]]:
    """The flight controller's values and where they were read; nothing is written.

    ``names`` are read in any case; ``everything`` reads every parameter PX4
    lists as well. The path is the apply's: the Pi when it runs the profile
    with a live MAVLink link, otherwise USB.
    """

    pi_state, pi_problem = baseline_command._pi_state(args)
    if pi_problem is None and pi_state is not None:
        return _through_pi(args, names, everything), {"path": "pi", "host": args.host}
    device = baseline_command._usb_device(args)
    if device is None:
        raise RuntimeError(
            f"no path to the flight controller. Pi: {pi_problem}. "
            f"USB: no device matches {baseline_command._USB_GLOB}; connect the flight "
            "controller's USB port to this computer or pass --usb-device"
        )
    try:
        link = baseline_command._connect_usb(device)
    except MavlinkError as exc:
        raise RuntimeError(
            f"no path to the flight controller. Pi: {pi_problem}. USB {device}: {exc}"
        ) from None
    try:
        values: dict[str, Number] = dict(link.read_all_parameters()) if everything else {}
        missing = [name for name in names if name not in values]
        if missing:
            values.update(
                {name: value for name, value in link.read_parameters(missing).items()
                 if value is not None}
            )
    except MavlinkError as exc:
        raise RuntimeError(f"reading the flight controller over USB {device} failed: {exc}") from None
    finally:
        link.close()
    return values, {"path": "usb", "device": device, "pi_unavailable": pi_problem}


# --- What adopting changes ----------------------------------------------------


def plan_adoption(
    profile: str,
    texts: Mapping[str, str],
    values: Mapping[str, Number],
    additions: Sequence[str] = (),
) -> dict[str, Any]:
    """What adopting the flight controller's values changes in the baseline files.

    ``texts`` holds the profile's baseline file and, for real and opti_track,
    the other aircraft profile's. Each change carries the VALUE field to write
    per file (``write``): the named profile's, and the other aircraft
    profile's when it held the same value before adoption.
    """

    from iii_drone_contracts.px4_parameters import (
        SAME_AIRCRAFT,
        STACK_DOMAIN_PARAMETER,
        BaselineError,
        baseline_rows,
        format_value,
        parameter_kind,
        values_match,
    )

    rows = baseline_rows(texts[profile])
    partner = SAME_AIRCRAFT.get(profile)
    partner_rows = baseline_rows(texts[partner]) if partner else {}
    unreadable = [name for name in rows if values.get(name) is None]
    if unreadable:
        raise BaselineError(
            f"the flight controller did not return {', '.join(unreadable)} of the {profile} "
            "baseline (PX4 has no such parameter, or it did not answer)"
        )
    changes: list[dict[str, Any]] = []
    notes: list[str] = []
    warnings: list[str] = []
    for name, row in rows.items():
        actual = values[name]
        if values_match(row.value, actual):
            continue
        if name == STACK_DOMAIN_PARAMETER:
            notes.append(
                f"{name} is {_shown(actual)} on the flight controller and {row.text} in the "
                "file; it follows the Pi's provisioned ROS domain and is not adopted."
            )
            continue
        try:
            write = {profile: format_value(actual, row.kind, previous=row.text)}
            other = partner_rows.get(name)
            if partner and other is not None and values_match(other.value, row.value):
                write[partner] = format_value(actual, other.kind, previous=other.text)
        except BaselineError as exc:
            raise BaselineError(
                f"{name} is {_shown(actual)} on the flight controller: {exc}; correct its "
                "TYPE column"
            ) from None
        changes.append(
            {"name": name, "baseline": row.text, "flight_controller": write[profile],
             "write": write}
        )
    added: list[dict[str, Any]] = []
    for name in additions:
        if name in rows:
            raise BaselineError(
                f"{name} is already in the {profile} baseline; --adopt takes its value "
                "without --add"
            )
        value = values.get(name)
        if value is None:
            raise BaselineError(f"the flight controller has no parameter {name}")
        kind = parameter_kind(value)
        text = format_value(value, kind)
        added.append({"name": name, "text": text, "type": int(kind)})
        other = partner_rows.get(name)
        if profile == "opti_track" and other is None:
            warnings.append(
                f"{name} is added to opti_track only. real must hold every parameter "
                "opti_track sets, so that applying real undoes the lab's value: add it to "
                "real as well, with its outdoor value."
            )
        elif other is not None and not values_match(other.value, value):
            warnings.append(
                f"{name} is {text} in {profile} but {other.text} in {partner}. Parameters "
                "both aircraft baselines hold must be equal unless they differ by design "
                "(DIFFER_BY_DESIGN in scripts/workspace/test_px4_baselines.py)."
            )
    return {"changes": changes, "added": added, "notes": notes, "warnings": warnings}


def _additions(args: argparse.Namespace, rows: Mapping[str, Any]) -> list[str]:
    from iii_drone_contracts.px4_parameters import BaselineError

    additions = list(dict.fromkeys(args.add or []))
    invalid = [name for name in additions if not _NAME.fullmatch(name)]
    if invalid:
        raise BaselineError(f"invalid PX4 parameter name {invalid[0]!r}")
    present = [name for name in additions if name in rows]
    if present:
        raise BaselineError(
            f"{', '.join(present)} {'is' if len(present) == 1 else 'are'} already in the "
            f"{args.profile} baseline; --adopt takes {'its' if len(present) == 1 else 'their'} "
            "value without --add"
        )
    return additions


def snapshot_stem(profile: str, date: str) -> str:
    return f"{profile}-{date}"


def free_snapshot_path(directory: Path, stem: str) -> Path:
    """``<stem>.params``, or the first free ``<stem>-2.params``, ``-3``, ...; never an existing file."""

    candidate = directory / f"{stem}.params"
    suffix = 2
    while candidate.exists():
        candidate = directory / f"{stem}-{suffix}.params"
        suffix += 1
    return candidate


# --- Plan ---------------------------------------------------------------------


def _retained(args: argparse.Namespace) -> tuple[dict[str, Any] | None, str | None]:
    """The preflight of the retained plan this run names, and that operation's state."""

    identifier = getattr(args, "_iii_operation_id", None)
    if not identifier:
        return None, None
    try:
        store = OperationStore(default_state_root(getattr(args, "_iii_environment", None)))
        stored = store.load_plan(identifier)
        state = store.load_state(identifier) if stored else None
    except Exception:
        # The runner reports an unusable operation ID itself.
        return None, None
    pinned = (stored or {}).get("preflight")
    if not isinstance(pinned, dict) or pinned.get("schema") != SCHEMA:
        return None, None
    return pinned, (state or {}).get("state")


def _refuse_a_stale_plan(args: argparse.Namespace, preflight: Mapping[str, Any]) -> None:
    """A retained plan pins the values it read: refuse if the flight controller changed since."""

    identifier = getattr(args, "_iii_operation_id", None)
    pinned, _ = _retained(args)
    if pinned is None:
        return
    if pinned.get("profile") != preflight["profile"]:
        return
    if pinned.get("path") != preflight["path"]:
        raise RuntimeError(
            f"plan {identifier} read the flight controller through "
            f"{pinned.get('path')}, this run through {preflight['path']}. Nothing was "
            "changed; run the dry-run again"
        )
    then, now = pinned.get("read") or {}, preflight["read"]
    changed = [name for name in sorted(set(then) | set(now)) if then.get(name) != now.get(name)]
    if changed:
        shown = ", ".join(
            f"{name} was {_shown(then.get(name))}, now {_shown(now.get(name))}"
            for name in changed[:_SHOWN_CHANGES]
        )
        more = f" and {len(changed) - _SHOWN_CHANGES} more" if len(changed) > _SHOWN_CHANGES else ""
        raise RuntimeError(
            f"the flight controller's values changed since plan {identifier} was made: "
            f"{shown}{more}. Nothing was changed; run the dry-run again and review the new "
            "difference"
        )
    for profile, entry in (pinned.get("baseline_files") or {}).items():
        current = preflight["baseline_files"].get(profile)
        if current is None or current.get("sha256") != entry.get("sha256"):
            raise RuntimeError(
                f"{entry.get('path')} changed since plan {identifier} was made. Nothing was "
                "changed; run the dry-run again"
            )


def _show(preflight: Mapping[str, Any], source: Mapping[str, Any]) -> None:
    """The difference, before the runner asks for confirmation."""

    from iii_drone_contracts.px4_parameters import type_name

    profile = preflight["profile"]
    where = f"the Pi at {source['host']}" if source["path"] == "pi" else f"USB {source['device']}"
    lines: list[str] = []
    if source.get("pi_unavailable"):
        lines.append(f"Read over USB; the Pi cannot be used: {source['pi_unavailable']}.")
    changes = preflight["changes"]
    if changes:
        lines.append(
            f"Flight controller values to adopt into the {profile} baseline (read through {where}):"
        )
        width = max(len(item["name"]) for item in changes) + 1
        for item in changes:
            also = [other for other in item["write"] if other != profile]
            lines.append(
                f"  {item['name'] + ':':<{width}} {item['baseline']} → "
                f"{item['flight_controller']}"
                + (f"  (also {', '.join(also)})" if also else "")
            )
    else:
        lines.append(
            f"The {profile} baseline already holds the flight controller's values "
            f"(read through {where})."
        )
    if preflight["added"]:
        lines.append(f"Parameters to add to the {profile} baseline only (--add):")
        lines += [
            f"  + {item['name']}: {item['text']} ({type_name(item['type'])})"
            for item in preflight["added"]
        ]
    lines += [f"Note: {note}" for note in preflight["notes"]]
    lines += [f"Warning: {warning}" for warning in preflight["warnings"]]
    if preflight["snapshot"]:
        lines.append(
            f"Snapshot of all {preflight['snapshot']['parameters']} parameters: "
            f"{preflight['snapshot']['path']}"
        )
    lines.append("Nothing is written to the flight controller.")
    print("\n".join(lines), file=sys.stderr, flush=True)


def plan(args: argparse.Namespace) -> dict[str, Any]:
    """Read the flight controller and work out what adopting its values changes."""

    refuse_on_the_pi()
    if getattr(args, "ros_domain_id", None) is not None:
        raise RuntimeError(
            "--ros-domain-id is for writing the baseline to the flight controller; "
            "--adopt never writes to it"
        )
    pinned, state = _retained(args)
    if pinned is not None and state == "completed":
        # Already written: the runner reports it done and repeats nothing.
        return pinned
    from iii_drone_contracts.px4_parameters import (
        ADOPTED_HEADING,
        BASELINE_FILES,
        SAME_AIRCRAFT,
        SNAPSHOT_DIRECTORY,
        baseline_rows,
    )

    directory = baseline_command._baseline_directory()
    workspace = directory.parents[2]
    profiles = [args.profile] + ([SAME_AIRCRAFT[args.profile]] if args.profile in SAME_AIRCRAFT else [])
    paths = {profile: directory / BASELINE_FILES[profile] for profile in profiles}
    texts = {profile: path.read_text(encoding="utf-8") for profile, path in paths.items()}
    rows = baseline_rows(texts[args.profile])
    additions = _additions(args, rows)
    values, source = read_flight_controller(
        args, [*rows, *additions], everything=bool(args.snapshot or additions)
    )
    adoption = plan_adoption(args.profile, texts, values, additions)
    date = _today()
    snapshot = None
    if args.snapshot:
        stem = snapshot_stem(args.profile, date)
        path = free_snapshot_path(workspace / SNAPSHOT_DIRECTORY, stem)
        snapshot = {
            "path": str(path.relative_to(workspace)),
            "stem": stem,
            "parameters": len(values),
        }
    preflight: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": "adopt",
        "profile": args.profile,
        "path": source["path"],
        **({"host": source["host"]} if source["path"] == "pi" else {"device": source["device"]}),
        "baseline_files": {
            profile: {"path": str(paths[profile].relative_to(workspace)),
                      "sha256": _digest(texts[profile])}
            for profile in profiles
        },
        # The exact values read: a retained plan is refused once they change.
        "read": {name: values[name] for name in (sorted(values) if args.snapshot else [*rows, *additions])},
        "changes": adoption["changes"],
        "added": adoption["added"],
        "added_heading": ADOPTED_HEADING.format(date=date) if additions else None,
        "notes": adoption["notes"],
        "warnings": adoption["warnings"],
        "snapshot": snapshot,
        "writes_to_flight_controller": False,
    }
    _refuse_a_stale_plan(args, preflight)
    _show(preflight, source)
    if not (adoption["changes"] or adoption["added"] or snapshot):
        preflight["no_change"] = {
            "code": "III_PX4_BASELINE_ADOPT_NOTHING",
            "summary": (
                f"The {args.profile} baseline already holds the flight controller's values; "
                "nothing was changed."
            ),
        }
    return preflight


# --- Apply --------------------------------------------------------------------


def _replace(path: Path, text: str) -> None:
    """Write a file whole or not at all, keeping its permissions."""

    temporary = path.with_name(f".{path.name}.adopt-{os.getpid()}")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.chmod(temporary, path.stat().st_mode & 0o7777)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _write_snapshot(payload: Mapping[str, Any], workspace: Path) -> str:
    from iii_drone_contracts.px4_parameters import BASELINE_FILES, snapshot_text

    profile = payload["profile"]
    planned = workspace / payload["snapshot"]["path"]
    values = payload["read"]
    date = payload["snapshot"]["stem"][len(profile) + 1:]
    through = (
        f"through the Pi's MAVLink link ({payload['host']})"
        if payload["path"] == "pi"
        else "over its USB port from the ground computer"
    )
    written = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    description = [
        f"PX4 parameter snapshot: the {profile} flight controller on {date}, complete",
        "",
        *textwrap.wrap(
            f"All {len(values)} parameters of the flight controller, read {through} "
            f"and written {written} by `iii px4 param-baseline --profile {profile} --adopt "
            f"--snapshot`, when the {profile} baseline "
            f"(../parameters/{BASELINE_FILES[profile]}) took the flight controller's values.",
            width=76,
        ),
        "",
        *textwrap.wrap(
            "This file is a reference, not a baseline: nothing applies it and the Pi does "
            "not check the flight controller against it.",
            width=76,
        ),
    ]
    text = snapshot_text(description, values)
    while True:
        path = free_snapshot_path(planned.parent, payload["snapshot"]["stem"])
        try:
            # Exclusive: a snapshot is never overwritten.
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(text)
        except FileExistsError:
            continue
        return str(path.relative_to(workspace))


def apply(args: argparse.Namespace, payload: dict[str, Any]) -> CommandResult:
    """Write the retained plan into the baseline files; nothing reaches the flight controller."""

    from iii_drone_contracts.px4_parameters import (
        BaselineError,
        append_rows,
        parameter_row,
        set_values,
    )

    profile = payload["profile"]
    written: list[str] = []
    snapshot: str | None = None
    try:
        refuse_on_the_pi()
        workspace = baseline_command._baseline_directory().parents[2]
        planned = payload["baseline_files"]
        texts: dict[str, str] = {}
        for name, entry in planned.items():
            text = (workspace / entry["path"]).read_text(encoding="utf-8")
            if _digest(text) != entry["sha256"]:
                raise RuntimeError(
                    f"{entry['path']} changed since the plan was made; nothing was changed. "
                    "Run the dry-run again"
                )
            texts[name] = text
        updated = dict(texts)
        for name in planned:
            values = {
                item["name"]: item["write"][name] for item in payload["changes"] if name in item["write"]
            }
            if values:
                updated[name] = set_values(updated[name], values)
        if payload["added"]:
            updated[profile] = append_rows(
                updated[profile],
                [parameter_row(item["name"], item["text"], item["type"]) for item in payload["added"]],
                payload["added_heading"],
            )
        if payload.get("snapshot"):
            snapshot = _write_snapshot(payload, workspace)
        # The named profile first (a retained plan's keys come back sorted).
        for name in sorted(updated, key=lambda other: other != profile):
            if updated[name] != texts[name]:
                _replace(workspace / planned[name]["path"], updated[name])
                written.append(planned[name]["path"])
    except (OSError, RuntimeError, BaselineError) as exc:
        return CommandResult(
            command=COMMAND,
            outcome=Outcome.FAILED,
            summary=(
                "The flight controller's values could not be adopted"
                + (f"; written so far: {', '.join(([snapshot] if snapshot else []) + written)}"
                   if snapshot or written else "; no file was changed")
                + ". Nothing was written to the flight controller."
            ),
            code="III_PX4_BASELINE_ADOPT_FAILED",
            target=_target(args, payload),
            profile=profile,
            findings=(Finding("III_PX4_BASELINE_ADOPT_FAILED", str(exc)),),
            payload_schema=SCHEMA,
            payload=_result_payload(payload, written, snapshot),
            next_actions=(
                NextAction(("git", "status", "deployment/px4"), "See which baseline files changed."),
            ),
        )
    return _adopted(args, payload, written, snapshot)


def _target(args: argparse.Namespace, payload: Mapping[str, Any]) -> str | None:
    return args.host if payload.get("path") == "pi" else payload.get("device")


def _result_payload(
    payload: Mapping[str, Any], written: list[str], snapshot: str | None
) -> dict[str, Any]:
    # The values read are in the retained plan; the result names what was written.
    result = {key: value for key, value in payload.items() if key != "read"}
    result["parameters_read"] = len(payload.get("read") or {})
    result["written"] = written
    result["snapshot_written"] = snapshot
    return result


def _adopted(
    args: argparse.Namespace,
    payload: Mapping[str, Any],
    written: list[str],
    snapshot: str | None,
) -> CommandResult:
    from iii_drone_contracts.px4_parameters import CHECKED_PROFILES, SAME_AIRCRAFT

    profile = payload["profile"]
    changes, added = payload["changes"], payload["added"]
    parts: list[str] = []
    if changes:
        shared = sum(1 for item in changes if len(item["write"]) > 1)
        parts.append(
            f"{len(changes)} flight controller value{'s' if len(changes) != 1 else ''} adopted "
            f"into the {profile} baseline"
            + (f" ({shared} also into {SAME_AIRCRAFT[profile]})" if shared else "")
        )
    if added:
        parts.append(
            f"{len(added)} parameter{'s' if len(added) != 1 else ''} added to the {profile} "
            "baseline"
        )
    if snapshot:
        parts.append(f"all {len(payload['read'])} parameters saved to {snapshot}")
    if not parts:
        parts.append(f"the {profile} baseline already holds the flight controller's values")
    summary = "; ".join(parts) + ". Nothing was written to the flight controller."
    findings = tuple(
        Finding("III_PX4_BASELINE_ADOPT_NOTE", note, severity="info") for note in payload["notes"]
    ) + tuple(
        Finding("III_PX4_BASELINE_ADOPT_WARNING", warning, severity="warning")
        for warning in payload["warnings"]
    )
    actions = [
        NextAction(("git", "diff", "deployment/px4"), "Review the adopted values.",
                   prerequisites=("Run from the workspace root.",)),
        NextAction(
            ("python3", "-m", "pytest", "scripts/workspace/test_px4_baselines.py"),
            "Check the baselines' design and safety rules.",
        ),
        NextAction(("git", "add", "deployment/px4"),
                   "Stage the baseline files" + (" and the snapshot." if snapshot else ".")),
        NextAction(
            ("git", "commit", "-m", f"PX4 baselines: adopt the flight controller values ({profile})"),
            "Commit it; nothing is committed automatically.",
            mutating=True,
        ),
    ]
    if profile in CHECKED_PROFILES:
        actions.append(
            NextAction(
                ("iii", "deploy", "dev", *baseline_command._host_arguments(args)),
                "The Pi checks the flight controller against its own copy of the baseline "
                "before every boot and start: deploy the adopted baseline to it.",
                mutating=True,
            )
        )
    return CommandResult(
        command=COMMAND,
        outcome=Outcome.WARNING if payload["warnings"] else Outcome.SUCCESS,
        summary=summary[0].upper() + summary[1:],
        code="III_PX4_BASELINE_ADOPTED",
        target=_target(args, payload),
        profile=profile,
        findings=findings,
        payload_schema=SCHEMA,
        payload=_result_payload(payload, written, snapshot),
        next_actions=tuple(actions),
    )
