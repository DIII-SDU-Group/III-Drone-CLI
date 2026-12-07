"""Read-only ``iii config`` commands: status, diff, get, history, snapshot list/pull.

None of them writes to the runtime host. ``snapshot pull`` writes new files on
this computer only and never replaces one. See ``config_read`` for where the
values come from.
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

from . import config_read as read
from .config_sync import PROFILES
from .result import CommandResult, Finding, NextAction, Outcome

SNAPSHOT_DIRECTORY = "config-snapshots"


def _result(
    command: str,
    code: str,
    summary: str,
    payload: Mapping[str, Any],
    lines: Sequence[str],
    *,
    outcome: Outcome = Outcome.SUCCESS,
    profile: str | None = None,
    target: str | None = None,
    findings: Sequence[Finding] = (),
    actions: Sequence[NextAction] = (),
) -> CommandResult:
    return CommandResult(
        command=command,
        outcome=outcome,
        summary=summary,
        code=code,
        target=target,
        profile=profile,
        findings=tuple(findings),
        payload_schema=f"iii.{command.replace('iii ', '').replace(' ', '-')}/v1",
        payload={**payload, "display": "\n".join(lines)},
        next_actions=tuple(actions),
        terminal_reason=None if actions else "Nothing on the runtime host was changed.",
    )


def _refused(command: str, code: str, error: Exception, args: argparse.Namespace) -> CommandResult:
    return CommandResult(
        command=command,
        outcome=Outcome.REJECTED,
        summary=f"{command} could not read the parameters; nothing was changed.",
        code=code,
        target=getattr(args, "runtime_host", None),
        profile=getattr(args, "profile", None),
        findings=(Finding(code, str(error)),),
        next_actions=(NextAction(tuple(command.split()) + ("--help",), "See what the command needs."),),
    )


def _guarded(command: str, code: str) -> Callable[[Callable[[argparse.Namespace], CommandResult]], Callable[[argparse.Namespace], CommandResult]]:
    def wrap(function: Callable[[argparse.Namespace], CommandResult]) -> Callable[[argparse.Namespace], CommandResult]:
        def run(args: argparse.Namespace) -> CommandResult:
            try:
                return function(args)
            except (read.ConfigReadError, OSError, ValueError) as exc:
                return _refused(command, code, exc, args)

        run.__name__ = function.__name__
        run.__doc__ = function.__doc__
        return run

    return wrap


def _target(runtime: read.Runtime) -> str | None:
    return None if runtime.where == "this computer" else runtime.where


def _host(runtime: read.Runtime) -> tuple[str, ...]:
    """``--host`` for a suggested command when this one named the runtime host."""

    return ("--host", runtime.where) if getattr(runtime.args, "runtime_host", None) else ()


def _against_label(profile_read: read.ProfileRead) -> str:
    return "live" if profile_read.source == read.SERVER else f"living set {profile_read.active_set}"


# --- status ----------------------------------------------------------------------


@_guarded("iii config status", "III_CONFIG_STATUS_REJECTED")
def status(args: argparse.Namespace) -> CommandResult:
    runtime = read.Runtime(args)
    root = read.workspace(args)
    profile = runtime.default_profile()
    schema = read.schema(root)
    pi = runtime.read(profile, schema)
    parameter_family = read.family(root, profile)
    partners = read.family_partners(root, profile)
    tracked_path, tracked = read.tracked_default(root, profile)
    differing = read.differences(pi.values, tracked, set(pi.values) | set(tracked))
    try:
        last = (read.changes(runtime.journal(profile)) or [None])[-1]
        journal_problem = None
    except read.ConfigReadError as exc:
        last, journal_problem = None, str(exc)
    lines = [f"Profile {profile} on {runtime.where} ({'live from its configuration server' if pi.source == read.SERVER else 'its living set on disk'})"]
    lines.append(
        f"  Tracked default:   {parameter_family} ({read.relative(root, tracked_path)})"
        + (f", shared with {', '.join(partners)}" if partners else "")
    )
    lines.append(f"  Active set:        {pi.active_set or 'unknown'}")
    lines.append(f"  Default set:       {pi.default_set or 'unknown'}")
    lines.append(f"  Snapshots:         {len(pi.snapshots())}")
    lines.append(f"  Differ from the tracked default: {len(differing)} of {len(set(pi.values) | set(tracked))}")
    if pi.pending is None:
        lines.append("  Boot-only changes pending a restart: unknown (the configuration server does not run this profile)")
    else:
        lines.append(f"  Boot-only changes pending a restart: {len(pi.pending)}")
        lines += [f"    {name} = {read.shown(value)}" for name, value in sorted(pi.pending.items())]
    if last is not None:
        lines.append(
            f"  Last applied change: {last['timestamp']} from {last['operator']} (revision {last['revision']}): "
            f"{last['name']} {read.shown(last['previous'])} -> {read.shown(last['value'])}"
        )
    else:
        lines.append(f"  Last applied change: {'none in the journal' if journal_problem is None else 'unknown: ' + journal_problem}")
    if pi.note:
        lines.append(pi.note)
    actions = [
        NextAction(("iii", "config", "diff", "--profile", profile, *_host(runtime)), "List the values that differ from the tracked default."),
    ]
    if pi.pending:
        actions.append(
            NextAction(("iii", "system", "restart"), "Boot-only values take effect at the next start.", mutating=True)
        )
    return _result(
        "iii config status",
        "III_CONFIG_STATUS",
        f"{profile} on {runtime.where}: {len(differing)} value{'s differ' if len(differing) != 1 else ' differs'} from the "
        f"{parameter_family} tracked default"
        + (f"; {len(pi.pending)} boot-only change{'s' if len(pi.pending) != 1 else ''} pending a restart" if pi.pending else "")
        + ".",
        {
            "profile": profile,
            "host": runtime.where,
            "source": pi.source,
            "running_profile": pi.running_profile,
            "parameter_family": parameter_family,
            "shared_with": partners,
            "tracked_default": read.relative(root, tracked_path),
            "active_set": pi.active_set,
            "default_set": pi.default_set,
            "snapshots": pi.snapshots(),
            "differing": differing,
            "pending_boot_values": pi.pending,
            "last_change": last,
            "journal_problem": journal_problem,
        },
        lines,
        profile=profile,
        target=_target(runtime),
        actions=actions,
    )


# --- diff ------------------------------------------------------------------------


def _against(
    args: argparse.Namespace, runtime: read.Runtime, root: Path, profile: str, schema: Mapping[str, Any]
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """The values to compare with, their label and where they came from."""

    choice = getattr(args, "against", None) or "tracked"
    if choice == "tracked":
        path, values = read.tracked_default(root, profile)
        return values, f"tracked {read.family(root, profile)}", {"against": "tracked", "path": read.relative(root, path)}
    kind, _, value = choice.partition(":")
    if kind == "snapshot" and value:
        text, digest = runtime.snapshot(profile, value)
        return read.set_values(text, f"snapshot {value}"), f"snapshot {value}", {"against": choice, "sha256": digest}
    if kind == "file" and value:
        path = Path(value).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise read.ConfigReadError(f"{path} cannot be read: {exc}") from None
        return read.set_values(text, str(path)), str(path), {
            "against": choice, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    if kind == "profile" and value in PROFILES:
        other = runtime.read(value, schema)
        return other.values, f"{value} ({_against_label(other)})", {"against": choice, "source": other.source}
    raise read.ConfigReadError(
        f"--against {choice!r}: use tracked, snapshot:<id>, file:<path> or profile:sim|hil|real|opti_track"
    )


@_guarded("iii config diff", "III_CONFIG_DIFF_REJECTED")
def diff(args: argparse.Namespace) -> CommandResult:
    runtime = read.Runtime(args)
    root = read.workspace(args)
    profile = runtime.default_profile()
    schema = read.schema(root)
    pi = runtime.read(profile, schema)
    against, label, origin = _against(args, runtime, root, profile, schema)
    names = [
        name for name in sorted(set(pi.values) | set(against))
        if read.selected(name, args.parameter, args.node)
    ]
    if (args.parameter or args.node) and not names:
        raise read.ConfigReadError("--parameter/--node select no parameter")
    differing = read.differences(pi.values, against, names)
    try:
        when = read.last_changed(runtime.journal(profile))
    except read.ConfigReadError:
        when = {}
    rows = [
        {
            "name": name,
            "pi": pi.values.get(name),
            "against": against.get(name),
            "on_pi": name in pi.values,
            "in_against": name in against,
            "last_changed": when.get(name),
            "boot_only": pi.boot_only.get(name) or read.boot_only(schema.get(name)),
        }
        for name in differing
    ]
    lines: list[str] = []
    if rows:
        lines += read.table(
            ("PARAMETER", f"{profile.upper()} ({_against_label(pi)})", label.upper(), "LAST CHANGED", "BOOT-ONLY"),
            (
                (
                    row["name"],
                    read.shown(row["pi"]) if row["on_pi"] else "absent",
                    read.shown(row["against"]) if row["in_against"] else "absent",
                    row["last_changed"] or "-",
                    {"runtime": "restart", "node": "node restart"}.get(row["boot_only"] or "", "-"),
                )
                for row in rows
            ),
        )
    if pi.note:
        lines.append(pi.note)
    summary = (
        f"{len(rows)} of {len(names)} {profile} parameters on {runtime.where} differ from {label}."
        if rows
        else f"The {len(names)} {profile} parameters on {runtime.where} match {label}."
    )
    actions = []
    if rows and origin["against"] == "tracked":
        actions.append(
            NextAction(
                ("iii", "config", "adopt", "--profile", profile, *_host(runtime), "--dry-run"),
                "Take the Pi's values into the tracked default of this checkout (writes no Pi).",
            )
        )
        actions.append(
            NextAction(
                ("iii", "config", "sync", "--profile", profile, *_host(runtime), "--dry-run"),
                "Or set the Pi's living values to the tracked default.",
            )
        )
    return _result(
        "iii config diff",
        "III_CONFIG_DIFF",
        summary,
        {"profile": profile, "host": runtime.where, "source": pi.source, **origin, "label": label,
         "compared": len(names), "differences": rows},
        lines,
        profile=profile,
        target=_target(runtime),
        actions=actions,
    )


# --- get -------------------------------------------------------------------------


@_guarded("iii config get", "III_CONFIG_GET_REJECTED")
def get(args: argparse.Namespace) -> CommandResult:
    runtime = read.Runtime(args)
    root = read.workspace(args)
    profile = runtime.default_profile()
    schema = read.schema(root)
    pi = runtime.read(profile, schema)
    try:
        _, tracked = read.tracked_default(root, profile)
    except read.ConfigReadError:
        tracked = {}
    unmatched = [pattern for pattern in args.names if not any(read.named(n, [pattern]) for n in pi.values)]
    if unmatched:
        raise read.ConfigReadError(f"no {profile} parameter on {runtime.where} matches {', '.join(unmatched)}")
    names = [name for name in sorted(pi.values) if read.named(name, args.names)]
    rows = [
        {"name": name, "value": pi.values[name], "tracked": tracked.get(name),
         "boot_only": pi.boot_only.get(name), "pending": name in (pi.pending or {})}
        for name in names
    ]
    lines = read.table(
        ("PARAMETER", "VALUE", "TRACKED DEFAULT", "BOOT-ONLY"),
        (
            (row["name"], read.shown(row["value"]) + (" (pending restart)" if row["pending"] else ""),
             read.shown(row["tracked"]) if row["name"] in tracked else "absent",
             {"runtime": "restart", "node": "node restart"}.get(row["boot_only"] or "", "-"))
            for row in rows
        ),
    )
    if pi.note:
        lines.append(pi.note)
    return _result(
        "iii config get",
        "III_CONFIG_GET",
        f"{len(rows)} {profile} parameter{'s' if len(rows) != 1 else ''} on {runtime.where}.",
        {"profile": profile, "host": runtime.where, "source": pi.source, "parameters": rows},
        lines,
        profile=profile,
        target=_target(runtime),
    )


# --- history ---------------------------------------------------------------------


@_guarded("iii config history", "III_CONFIG_HISTORY_REJECTED")
def history(args: argparse.Namespace) -> CommandResult:
    runtime = read.Runtime(args)
    profile = runtime.default_profile()
    entries = [item for item in read.changes(runtime.journal(profile))
               if read.selected(item["name"], args.parameter, ())]
    lines = read.table(
        ("WHEN", "PARAMETER", "CHANGE", "FROM", "REVISION"),
        (
            (str(item["timestamp"]), item["name"],
             f"{read.shown(item['previous'])} -> {read.shown(item['value'])}"
             + (" (boot-only)" if item["restart_required"] != "none" else ""),
             str(item["operator"]), str(item["revision"]))
            for item in entries
        ),
    ) if entries else ["  The journal of the current tuning session holds no change" + (" of these parameters." if args.parameter else ".")]
    return _result(
        "iii config history",
        "III_CONFIG_HISTORY",
        f"{len(entries)} change{'s' if len(entries) != 1 else ''} to {profile} parameters in the journal on {runtime.where}.",
        {"profile": profile, "host": runtime.where, "changes": entries},
        lines,
        profile=profile,
        target=_target(runtime),
    )


# --- snapshot list / pull ---------------------------------------------------------


@_guarded("iii config snapshot list", "III_CONFIG_SNAPSHOT_LIST_REJECTED")
def snapshot_list(args: argparse.Namespace) -> CommandResult:
    runtime = read.Runtime(args)
    root = read.workspace(args)
    profile = runtime.default_profile()
    pi = runtime.read(profile, read.schema(root))
    rows = [
        {"id": item, "active": item == pi.active_set, "default": item == pi.default_set}
        for item in pi.sets
    ]
    lines = read.table(
        ("SET", "ACTIVE", "DEFAULT"),
        ((row["id"], "yes" if row["active"] else "", "yes" if row["default"] else "") for row in rows),
    ) if rows else ["  No parameter sets."]
    if pi.note:
        lines.append(pi.note)
    return _result(
        "iii config snapshot list",
        "III_CONFIG_SNAPSHOT_LIST",
        f"{profile} on {runtime.where} has {len(pi.snapshots())} snapshot{'s' if len(pi.snapshots()) != 1 else ''} "
        f"and {len(rows) - len(pi.snapshots())} tracked set{'s' if len(rows) - len(pi.snapshots()) != 1 else ''}.",
        {"profile": profile, "host": runtime.where, "source": pi.source, "sets": rows},
        lines,
        profile=profile,
        target=_target(runtime),
        actions=(NextAction(("iii", "config", "snapshot", "pull", "--profile", profile, *_host(runtime), "--all"),
                            "Copy them to this computer (existing files are never replaced)."),),
    )


def pull_path(destination: Path, snapshot_id: str) -> Path:
    """Where a pulled set goes: its reference below the destination (``snapshots/x.yaml``)."""

    reference = PurePosixPath(snapshot_id)
    if reference.is_absolute() or any(part in {"", ".", ".."} for part in reference.parts) or not reference.parts:
        raise read.ConfigReadError(f"not a parameter set reference: {snapshot_id!r}")
    if len(reference.parts) == 1:
        reference = PurePosixPath("snapshots") / reference
    return destination.joinpath(*reference.parts)


def store(path: Path, data: bytes) -> str:
    """``pulled``, ``identical`` (left alone) or ``kept`` (differs: never replaced)."""

    if path.exists() or path.is_symlink():
        if not path.is_symlink() and path.is_file() and path.read_bytes() == data:
            return "identical"
        return "kept"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return store(path, data)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
    return "pulled"


@_guarded("iii config snapshot pull", "III_CONFIG_SNAPSHOT_PULL_REJECTED")
def snapshot_pull(args: argparse.Namespace) -> CommandResult:
    if bool(args.ids) == bool(args.all):
        raise read.ConfigReadError("name the snapshots to pull, or --all")
    runtime = read.Runtime(args)
    root = read.workspace(args)
    profile = runtime.default_profile()
    destination = (
        Path(args.dest).expanduser().resolve() if args.dest else root / SNAPSHOT_DIRECTORY / profile
    )
    available = runtime.read(profile, read.schema(root)).sets
    wanted = available if args.all else list(dict.fromkeys(
        str(pull_path(PurePosixPath(), snapshot_id)) for snapshot_id in args.ids))
    unknown = [snapshot_id for snapshot_id in wanted if snapshot_id not in available]
    if unknown:
        raise read.ConfigReadError(
            f"{profile} on {runtime.where} has no set {', '.join(unknown)} "
            f"(iii config snapshot list --profile {profile})"
        )
    outcome: dict[str, list[str]] = {"pulled": [], "identical": [], "kept": []}
    files: list[dict[str, Any]] = []
    for snapshot_id in wanted:
        text, digest = runtime.snapshot(profile, snapshot_id)
        path = pull_path(destination, snapshot_id)
        state = store(path, text.encode("utf-8"))
        outcome[state].append(snapshot_id)
        files.append({"id": snapshot_id, "path": str(path), "sha256": digest, "state": state})
    lines = [f"  {item['state']:<9}  {item['id']}  ->  {item['path']}" for item in files] or ["  No parameter sets."]
    findings = tuple(
        Finding(
            "III_CONFIG_SNAPSHOT_KEPT",
            f"{item['path']} exists and differs from {item['id']} on {runtime.where}; it was kept. "
            "Move it away or pull into another --dest.",
            severity="warning",
        )
        for item in files if item["state"] == "kept"
    )
    return _result(
        "iii config snapshot pull",
        "III_CONFIG_SNAPSHOT_PULLED",
        f"{len(outcome['pulled'])} {profile} set{'s' if len(outcome['pulled']) != 1 else ''} pulled to {destination}"
        + (f"; {len(outcome['identical'])} already identical" if outcome["identical"] else "")
        + (f"; {len(outcome['kept'])} differing file{'s' if len(outcome['kept']) != 1 else ''} kept" if outcome["kept"] else "")
        + ".",
        {"profile": profile, "host": runtime.where, "destination": str(destination), "files": files, **outcome},
        lines,
        outcome=Outcome.WARNING if outcome["kept"] else Outcome.SUCCESS,
        profile=profile,
        target=_target(runtime),
        findings=findings,
        actions=(
            NextAction(("iii", "config", "diff", "--profile", profile, *_host(runtime), "--against", f"file:{files[0]['path']}"),
                       "Compare the Pi's values with a pulled set."),
        ) if files else (),
    )


# --- Parsers -----------------------------------------------------------------------


def _profile_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--profile",
        choices=PROFILES,
        help="runtime profile (default: the runtime target, else the profile the runtime host runs)",
    )


def _filters(parser: argparse.ArgumentParser, *, nodes: bool = True) -> None:
    parser.add_argument(
        "--parameter", action="append", default=[], metavar="GLOB",
        help="only parameters whose name matches (repeatable; * matches across /)",
    )
    if nodes:
        parser.add_argument(
            "--node", action="append", default=[], metavar="GLOB",
            help="only parameters in a matching node namespace, e.g. /opti_track/pose_relay (repeatable)",
        )


def initialize(config_commands: argparse._SubParsersAction) -> None:
    status_parser = config_commands.add_parser(
        "status", help="summary of a profile's parameters on the runtime host (read-only)",
        description=(
            "The active and default set, the number of snapshots, how many values differ from "
            "this checkout's tracked default, boot-only changes pending a restart, the last "
            "applied change (journal) and which tracked default the profile draws from "
            "(profiles.json). Reads the runtime host's Runtime API; writes nothing."
        ),
    )
    _profile_argument(status_parser)
    status_parser.set_defaults(func=status, _iii_mutating=False)

    diff_parser = config_commands.add_parser(
        "diff", help="the values on the runtime host that differ from a reference (read-only)",
        description=(
            "Name, value on the runtime host, the value it is compared with, when it last "
            "changed (journal) and whether it is boot-only. --against tracked (the default) is "
            "this checkout's tracked default, as iii config sync compares; snapshot:<id> a set "
            "on the runtime host; file:<path> a pulled set; profile:<other> another profile's "
            "living set on the runtime host. Writes nothing."
        ),
    )
    _profile_argument(diff_parser)
    diff_parser.add_argument("--against", default="tracked",
                             metavar="tracked|snapshot:<id>|file:<path>|profile:<other>")
    _filters(diff_parser)
    diff_parser.set_defaults(func=diff, _iii_mutating=False)

    get_parser = config_commands.add_parser(
        "get", help="parameter values on the runtime host (read-only)",
        description="Values of the named parameters (names or globs) on the runtime host. Writes nothing.",
    )
    get_parser.add_argument("names", nargs="+", metavar="NAME|GLOB")
    _profile_argument(get_parser)
    get_parser.set_defaults(func=get, _iii_mutating=False)

    history_parser = config_commands.add_parser(
        "history", help="what changed, when and from where (journal, read-only)",
        description=(
            "The committed parameter changes of the profile's current tuning session, from its "
            "configuration server's journal: old and new value, time, origin and revision."
        ),
    )
    _profile_argument(history_parser)
    _filters(history_parser, nodes=False)
    history_parser.set_defaults(func=history, _iii_mutating=False)

    snapshot_parser = config_commands.add_parser(
        "snapshot", help="list the runtime host's parameter sets or pull copies here"
    )
    snapshot_commands = snapshot_parser.add_subparsers(dest="config_snapshot_command")
    list_parser = snapshot_commands.add_parser(
        "list", help="the profile's parameter sets on the runtime host (read-only)"
    )
    _profile_argument(list_parser)
    list_parser.set_defaults(func=snapshot_list, _iii_mutating=False)
    pull_parser = snapshot_commands.add_parser(
        "pull", help="copy parameter sets from the runtime host to this computer",
        description=(
            f"Download sets through the runtime's read-only download, which checks their SHA-256, "
            f"into --dest (default {SNAPSHOT_DIRECTORY}/<profile>/ in the workspace), keeping their "
            "reference path (snapshots/<name>.yaml). An existing identical file is skipped; an "
            "existing different file is never replaced. Nothing on the runtime host changes."
        ),
    )
    pull_parser.add_argument("ids", nargs="*", metavar="ID", help="set references, e.g. snapshots/lab.yaml")
    pull_parser.add_argument("--all", action="store_true", help="every set of the profile")
    pull_parser.add_argument("--dest", metavar="DIR")
    _profile_argument(pull_parser)
    pull_parser.set_defaults(func=snapshot_pull, _iii_mutating=False)
