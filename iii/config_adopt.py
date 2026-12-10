"""``iii config adopt``: take values from the Pi into this checkout's tracked default.

The values are read from the Pi (its live set, a snapshot on it) or from a
pulled set file, compared with the tracked default the profile draws from
(``profiles.json``: real and opti_track share ``real``, sim and hil share
``sim``) and, after confirmation, written into
``src/III-Drone-Configuration/config/parameter_sets/<family>/tracked/default.yaml``
in place: only the values change; comments, order and formatting stay. The
Configuration package manifest's hashes (artifact and tracked-set SHA-256 and
``manifest_id``) are then regenerated and the package's own contract check
(``load_installed_contract`` on the build-captured layout, and the tracked
defaults' schema validation) proves the result.

Only this checkout's two files are written. Nothing is written to the Pi and
nothing is committed: the result lists the review, test, commit and lock steps.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Mapping, Sequence

import yaml

from . import config_read as read
from .config_sync import PROFILES, _same
from .operation import OperationStore, default_state_root
from .result import CommandResult, Finding, NextAction, Outcome

SCHEMA = "iii.config-adopt/v1"
COMMAND = "iii config adopt"
# Present on a provisioned Pi only: its checkout is overwritten by deployments.
PI_RUNTIME_ENV = Path("/etc/iii/runtime.env")
PACKAGE_MANIFEST = f"{read.SOURCE_CONTRACT}/package-manifest.json"
# The build-captured contract layout (CMakeLists.txt configure_file): the
# installed path -> its source below the Configuration package.
CAPTURE_LAYOUT = {
    "package-manifest.json": "config/configuration_contract/package-manifest.json",
    "configuration-package.schema.json": "config/configuration_contract/configuration-package.schema.json",
    "profiles.json": "config/configuration_contract/profiles.json",
    "migrations.json": "config/configuration_contract/migrations.json",
    "schema/parameter_manifest.yaml": "config/parameters/parameter_manifest.yaml",
    "tracked_defaults/real/default.yaml": "config/parameter_sets/real/tracked/default.yaml",
    "tracked_defaults/sim/default.yaml": "config/parameter_sets/sim/tracked/default.yaml",
}
_SHOWN_CHANGES = 8


class AdoptError(ValueError):
    """The values cannot be adopted as requested; nothing was written."""


def refuse_on_the_pi() -> None:
    if PI_RUNTIME_ENV.exists():
        raise AdoptError(
            "adopt writes the tracked default of the workspace checkout it runs in, and this "
            f"computer is the Pi ({PI_RUNTIME_ENV} exists), whose checkout deployments overwrite. "
            "Adopt from the workstation or laptop checkout with --host <pi>"
        )


def _digest(data: str | bytes) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


# --- Values: type, range, text ------------------------------------------------------


def float_text(value: float) -> str:
    """A float as YAML reads it back as a float: ``1.0e-05``, not ``1e-05``."""

    if not math.isfinite(value):
        raise AdoptError(f"{value} is not a finite number")
    text = repr(float(value))
    if "e" in text:
        mantissa, exponent = text.split("e")
        if "." not in mantissa:
            mantissa += ".0"
        if exponent[0] not in "+-":
            exponent = "+" + exponent
        return f"{mantissa}e{exponent}"
    return text if "." in text else text + ".0"


def scalar_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return float_text(value)
    if isinstance(value, str):
        try:
            plain = yaml.safe_load(f"k: {value}") == {"k": value}
        except yaml.YAMLError:
            plain = False
        if plain and value == value.strip() and value and " #" not in value:
            return value
        return json.dumps(value, ensure_ascii=False)
    raise AdoptError(f"{value!r} is not a parameter value")


def coerce(name: str, value: Any, entry: Mapping[str, Any]) -> Any:
    """The value as the manifest's type, or why it cannot be adopted."""

    kind = str(entry.get("type"))

    def number(item: Any) -> bool:
        return isinstance(item, (int, float)) and not isinstance(item, bool)

    if kind == "float" and number(value):
        result: Any = float(value)
    elif kind == "int" and isinstance(value, int) and not isinstance(value, bool):
        result = value
    elif kind == "bool" and isinstance(value, bool):
        result = value
    elif kind == "string" and isinstance(value, str):
        result = value
    elif kind == "float_array" and isinstance(value, list) and all(number(item) for item in value):
        result = [float(item) for item in value]
    elif kind in {"int_array", "integer_array"} and isinstance(value, list) and all(
        isinstance(item, int) and not isinstance(item, bool) for item in value
    ):
        result = list(value)
    elif kind == "string_array" and isinstance(value, list) and all(isinstance(item, str) for item in value):
        result = list(value)
    elif kind == "bool_array" and isinstance(value, list) and all(isinstance(item, bool) for item in value):
        result = list(value)
    else:
        raise AdoptError(f"{name} is {read.shown(value)}, which is not of the manifest's type {kind}")
    if isinstance(result, float) and not math.isfinite(result):
        raise AdoptError(f"{name} is {result}, which is not a finite number")
    options = entry.get("options")
    if isinstance(options, list) and result not in options:
        raise AdoptError(f"{name} is {read.shown(result)}, which is not one of the manifest's options {options}")
    if number(result):
        for bound, compare, word in (("min", float.__lt__, "below"), ("max", float.__gt__, "above")):
            limit = entry.get(bound)
            # An expression bound is checked with the whole set by the contract check.
            if number(limit) and compare(float(result), float(limit)):
                raise AdoptError(
                    f"{name} is {read.shown(result)}, {word} the manifest's {bound}imum {read.shown(limit)}"
                )
    return result


# --- The in-place writer -------------------------------------------------------------


_KEY = re.compile(r"^(?P<indent> +)(?P<key>/[^\s:]+):(?P<rest>.*)$")
_ITEM = re.compile(r"^(?P<indent> *)- (?P<item>.*)$")
_COMMENT = re.compile(r"\s+#.*$")


def _split_comment(rest: str) -> tuple[str, str]:
    stripped = rest.strip()
    if stripped.startswith(("'", '"')):
        quote = stripped[0]
        end = stripped.find(quote, 1)
        if end > 0:
            head = rest[: rest.index(stripped) + end + 1]
            return head, rest[len(head):]
        return rest, ""
    match = _COMMENT.search(rest)
    return (rest[: match.start()], rest[match.start():]) if match else (rest, "")


def _parameter_block(lines: Sequence[str]) -> tuple[int, int, int]:
    """First and end line of the ``/**`` ros__parameters entries, and their indent."""

    start = next(
        (index for index, line in enumerate(lines) if re.match(r"""^(['"]?)/\*\*\1:\s*(#.*)?$""", line)),
        None,
    )
    if start is None:
        raise AdoptError("the tracked default has no '/**' section")
    index = start + 1
    while index < len(lines) and (not lines[index].strip() or lines[index].lstrip().startswith("#")):
        index += 1
    match = re.match(r"^(?P<indent> +)ros__parameters:\s*(#.*)?$", lines[index]) if index < len(lines) else None
    if match is None:
        raise AdoptError("the tracked default's '/**' section has no ros__parameters")
    parent = len(match["indent"])
    first = index + 1
    end = first
    indent = None
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line.lstrip().startswith("#"):
            width = len(line) - len(line.lstrip(" "))
            if width <= parent and not _ITEM.match(line):
                break
            if indent is None and _KEY.match(line):
                indent = width
        end += 1
    if indent is None:
        raise AdoptError("the tracked default's ros__parameters are empty")
    return first, end, indent


def write_values(text: str, values: Mapping[str, Any]) -> str:
    """``text`` with these parameters' values replaced, and nothing else.

    Comments, order, indentation and the style of every other line stay. A
    list keeps its block (``- item``) or flow (``[a, b]``) style; floats are
    written so that YAML reads them back as floats.
    """

    lines = text.splitlines(keepends=True)
    first, end, indent = _parameter_block([line.rstrip("\n") for line in lines])
    output = lines[:first]
    found: set[str] = set()
    index = first
    while index < end:
        line = lines[index]
        bare = line.rstrip("\n")
        newline = line[len(bare):]
        match = _KEY.match(bare)
        if not match or len(match["indent"]) != indent:
            output.append(line)
            index += 1
            continue
        name = match["key"]
        value_part, comment = _split_comment(match["rest"])
        items_end = index + 1
        if not value_part.strip():
            while items_end < end:
                item = _ITEM.match(lines[items_end].rstrip("\n"))
                if not item or len(item["indent"]) < indent:
                    break
                items_end += 1
        if name not in values:
            output.extend(lines[index:items_end])
            index = items_end
            continue
        found.add(name)
        value = values[name]
        prefix = f"{match['indent']}{name}:"
        if isinstance(value, list):
            if value_part.strip().startswith("[") or not value:
                flow = "[" + ", ".join(scalar_text(item) for item in value) + "]"
                output.append(f"{prefix} {flow}{comment}{newline}")
            else:
                if items_end == index + 1:
                    raise AdoptError(f"{name} is not a list in the tracked default")
                item_indent = _ITEM.match(lines[index + 1].rstrip("\n"))["indent"]
                output.append(f"{prefix}{comment}{newline}")
                output.extend(f"{item_indent}- {scalar_text(item)}\n" for item in value)
        else:
            if not value_part.strip():
                raise AdoptError(f"{name} is a list in the tracked default")
            output.append(f"{prefix} {scalar_text(value)}{comment}{newline}")
        index = items_end
    output.extend(lines[end:])
    missing = sorted(set(values) - found)
    if missing:
        raise AdoptError(f"not in the tracked default's ros__parameters: {', '.join(missing)}")
    result = "".join(output)
    expected = yaml.safe_load(text)
    expected["/**"]["ros__parameters"].update(values)
    if yaml.safe_load(result) != expected:
        raise AdoptError("rewriting the tracked default would change more than the adopted values")
    return result


# --- The package manifest -----------------------------------------------------------


def _manifest_identity(value: Mapping[str, Any]) -> str:
    """``installed_contracts._identity`` of the manifest without its ``manifest_id``."""

    content = {key: item for key, item in value.items() if key != "manifest_id"}
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def regenerate_manifest(manifest_text: str, parameter_family: str, tracked: bytes) -> tuple[str, dict[str, str]]:
    """The package manifest with the tracked default's SHA-256 and a new ``manifest_id``."""

    value = json.loads(manifest_text)
    if json.dumps(value, indent=2, ensure_ascii=False) + "\n" != manifest_text:
        raise AdoptError(f"{PACKAGE_MANIFEST} is not in its generated JSON format; nothing was written")
    if value.get("manifest_id") != _manifest_identity(value):
        raise AdoptError(f"{PACKAGE_MANIFEST}'s manifest_id does not match its content; fix it first")
    artifact = f"tracked_defaults/{parameter_family}/default.yaml"
    digest = _digest(tracked)
    rows = [row for row in value.get("artifacts", []) if row.get("path") == artifact]
    sets = [row for row in value.get("tracked_sets", []) if row.get("path") == artifact]
    if len(rows) != 1 or not sets:
        raise AdoptError(f"{PACKAGE_MANIFEST} does not list {artifact} exactly once")
    before = {"manifest_id": value["manifest_id"], "sha256": rows[0]["sha256"]}
    for row in (*rows, *sets):
        row["sha256"] = digest
    value["manifest_id"] = _manifest_identity(value)
    text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    return text, {
        "manifest_id_before": before["manifest_id"],
        "manifest_id_after": value["manifest_id"],
        "tracked_sha256_before": before["sha256"],
        "tracked_sha256_after": digest,
    }


_CHECK = r"""
import json, shutil, sys
from pathlib import Path
package, layout, overrides, root = Path(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3]), Path(sys.argv[4])
for installed, source in layout.items():
    target = root / installed
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(overrides.get(installed) or package / source, target)
from iii_drone_configuration.installed_contracts import load_installed_contract
from iii_drone_configuration import reconciliation
result = load_installed_contract(root)
for descriptor in result.contract.profiles:
    reconciliation._contract_inputs(result.contract, descriptor.runtime_profile)
print(json.dumps({"manifest_id": result.contract.manifest_id, "verified": list(result.verified_artifacts)}))
"""


def contract_check(workspace: Path, overrides: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The Configuration package's own check of its contract, on the captured layout.

    The checkout's ``iii_drone_configuration`` authenticates the bundle CMake
    captures (``load_installed_contract``: artifact SHA-256s, tracked sets and
    ``manifest_id``) and validates every profile's tracked default against the
    schema (types, ranges, expressions), as an installation does. ``overrides``
    replaces captured files (installed path -> file) to check a candidate.
    """

    package = workspace / read.CONFIGURATION_PACKAGE
    with tempfile.TemporaryDirectory(prefix="iii-config-adopt-") as temporary:
        root = Path(temporary) / "configuration_contract"
        environment = {
            key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}
        }
        environment["PYTHONPATH"] = str(package)
        completed = subprocess.run(
            [sys.executable, "-s", "-c", _CHECK, str(package), json.dumps(CAPTURE_LAYOUT),
             json.dumps(dict(overrides or {})), str(root)],
            capture_output=True, text=True, cwd=temporary, env=environment, timeout=120, check=False,
        )
    if completed.returncode:
        detail = (completed.stderr.strip().splitlines() or ["no output"])[-1]
        raise AdoptError(f"the Configuration contract check refused the result: {detail}")
    return json.loads(completed.stdout.strip().splitlines()[-1])


def candidate(
    workspace: Path, parameter_family: str, tracked_text: str, manifest_text: str, values: Mapping[str, Any]
) -> tuple[str, str, dict[str, str]]:
    """The new tracked default and package manifest texts, checked; nothing is written."""

    new_tracked = write_values(tracked_text, values)
    new_manifest, identity = regenerate_manifest(manifest_text, parameter_family, new_tracked.encode("utf-8"))
    with tempfile.TemporaryDirectory(prefix="iii-config-candidate-") as temporary:
        tracked_file = Path(temporary) / "default.yaml"
        manifest_file = Path(temporary) / "package-manifest.json"
        tracked_file.write_text(new_tracked, encoding="utf-8")
        manifest_file.write_text(new_manifest, encoding="utf-8")
        checked = contract_check(
            workspace,
            {f"tracked_defaults/{parameter_family}/default.yaml": str(tracked_file),
             "package-manifest.json": str(manifest_file)},
        )
    if checked["manifest_id"] != identity["manifest_id_after"]:
        raise AdoptError("the contract check authenticated another manifest_id than the one written")
    return new_tracked, new_manifest, identity


# --- Reading the source ---------------------------------------------------------------


def _source(args: argparse.Namespace, runtime: read.Runtime, profile: str, schema: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    choice = args.source or "live"
    if choice == "live":
        pi = runtime.read(profile, schema)
        return pi.values, {"from": "live", "host": runtime.where, "read_from": pi.source,
                           "set": pi.active_set, "note": pi.note}
    kind, _, value = choice.partition(":")
    if kind == "snapshot" and value:
        text, digest = runtime.snapshot(profile, value)
        return read.set_values(text, f"snapshot {value}"), {"from": "snapshot", "id": value,
                                                             "host": runtime.where, "sha256": digest}
    if kind == "file" and value:
        path = Path(value).expanduser().resolve()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise AdoptError(f"{path} cannot be read: {exc}") from None
        return read.set_values(text, str(path)), {"from": "file", "path": str(path), "sha256": _digest(text)}
    raise AdoptError(f"--from {choice!r}: use live, snapshot:<id> or file:<path>")


def _partner_values(runtime: read.Runtime, partners: Sequence[str], schema: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    values: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    for partner in partners:
        try:
            values[partner] = runtime.read(partner, schema).values
        except read.ConfigReadError as exc:
            notes.append(f"{partner}'s values on {runtime.where} could not be compared: {exc}.")
    return values, notes


# --- Plan --------------------------------------------------------------------------------


def _retained(args: argparse.Namespace) -> tuple[dict[str, Any] | None, str | None]:
    identifier = getattr(args, "_iii_operation_id", None)
    if not identifier:
        return None, None
    try:
        store = OperationStore(default_state_root(getattr(args, "_iii_environment", None)))
        stored = store.load_plan(identifier)
        state = store.load_state(identifier) if stored else None
    except Exception:
        return None, None
    pinned = (stored or {}).get("preflight")
    if not isinstance(pinned, dict) or pinned.get("schema") != SCHEMA:
        return None, None
    return pinned, (state or {}).get("state")


def _refuse_a_stale_plan(args: argparse.Namespace, preflight: Mapping[str, Any]) -> None:
    """A retained plan pins the values read and the files: refuse when either changed."""

    identifier = getattr(args, "_iii_operation_id", None)
    pinned, _ = _retained(args)
    if pinned is None or pinned.get("profile") != preflight["profile"]:
        return
    if pinned.get("source", {}).get("from") != preflight["source"].get("from"):
        raise AdoptError(f"plan {identifier} read another source; nothing was changed. Run the dry-run again")
    then, now = pinned.get("read") or {}, preflight["read"]
    changed = [name for name in sorted(set(then) | set(now))
               if name not in then or name not in now or not _same(then[name], now[name])]
    if changed:
        shown = ", ".join(
            f"{name} was {read.shown(then.get(name))}, now {read.shown(now.get(name))}"
            for name in changed[:_SHOWN_CHANGES]
        )
        more = f" and {len(changed) - _SHOWN_CHANGES} more" if len(changed) > _SHOWN_CHANGES else ""
        raise AdoptError(
            f"the values read changed since plan {identifier} was made: {shown}{more}. Nothing was "
            "changed; run the dry-run again and review the new difference"
        )
    for key, entry in (pinned.get("files") or {}).items():
        current = preflight["files"].get(key) or {}
        if current.get("sha256") != entry.get("sha256"):
            raise AdoptError(
                f"{entry.get('path')} changed since plan {identifier} was made. Nothing was changed; "
                "run the dry-run again"
            )


def _profile(args: argparse.Namespace, runtime: read.Runtime) -> str:
    profile = runtime.default_profile()
    if profile not in PROFILES:
        raise AdoptError("select the runtime profile with --profile")
    return profile


def _show(preflight: Mapping[str, Any]) -> None:
    profile, family = preflight["profile"], preflight["parameter_family"]
    source = preflight["source"]
    origin = {
        "live": (f"{profile}'s live values on {source.get('host')}" if source.get("read_from") == read.SERVER
                 else f"{profile}'s living set on {source.get('host')}"),
        "snapshot": f"{profile} snapshot {source.get('id')} on {source.get('host')}",
        "file": f"{source.get('path')}",
    }[source["from"]]
    lines: list[str] = []
    if source.get("note"):
        lines.append(source["note"])
    changes = preflight["changes"]
    if changes:
        lines.append(f"Values to adopt from {origin} into {preflight['files']['tracked_default']['path']}:")
        lines += read.table(
            ("PARAMETER", "TRACKED", "ADOPTED", "BOOT-ONLY"),
            ((item["name"], read.shown(item["tracked"]), item["text"],
              "restart" if item["boot_only"] else "-") for item in changes),
        )
    else:
        lines.append(f"The {family} tracked default already holds {origin}.")
    for partner in preflight["partners"]:
        lines.append(
            f"{partner} also draws from the {family} tracked default and gets these values too "
            f"(a fresh living set, or iii config sync --profile {partner} --mode defaults)."
        )
    lines += [f"Note: {note}" for note in preflight["notes"]]
    lines += [f"Warning: {warning}" for warning in preflight["warnings"]]
    if changes:
        lines.append(
            f"The package manifest's hashes are regenerated (manifest_id "
            f"{preflight['manifest']['manifest_id_before'][:12]} -> {preflight['manifest']['manifest_id_after'][:12]}); "
            "the Configuration contract check accepts the result."
        )
    lines.append("Nothing is written to the Pi and nothing is committed.")
    print("\n".join(lines), file=sys.stderr, flush=True)


def plan(args: argparse.Namespace) -> dict[str, Any]:
    """Read the source and work out what adopting it changes; nothing is written."""

    refuse_on_the_pi()
    pinned, state = _retained(args)
    if pinned is not None and state == "completed":
        return pinned
    root = read.workspace(args)
    runtime = read.Runtime(args)
    profile = _profile(args, runtime)
    parameter_family = read.family(root, profile)
    partners = read.family_partners(root, profile)
    schema = read.schema(root)
    tracked_path = read.tracked_default_path(root, parameter_family)
    manifest_path = root / PACKAGE_MANIFEST
    tracked_text = tracked_path.read_text(encoding="utf-8")
    manifest_text = manifest_path.read_text(encoding="utf-8")
    tracked = read.set_values(tracked_text, str(tracked_path))
    values, source = _source(args, runtime, profile, schema)

    patterns, nodes = list(args.parameter), list(args.node)
    for pattern in patterns:
        if not any(read.named(name, [pattern]) for name in set(values) | set(tracked)):
            raise AdoptError(f"--parameter {pattern} matches no parameter of the source or the tracked default")
    considered = sorted(name for name in values if read.selected(name, patterns, nodes))
    if (patterns or nodes) and not considered:
        raise AdoptError("--parameter/--node select no parameter of the source")
    differing = [name for name in considered if name not in tracked or not _same(values[name], tracked[name])]
    refusals: list[str] = []
    changes: list[dict[str, Any]] = []
    for name in differing:
        entry = schema.get(name)
        if name not in tracked or entry is None:
            where = " and ".join(
                part for part, absent in (("the tracked default", name not in tracked),
                                          ("the parameter manifest", entry is None)) if absent
            )
            refusals.append(f"{name} is not in {where}")
            continue
        if entry.get("readonly") or entry.get("read_only"):
            refusals.append(f"{name} is read-only in the parameter manifest")
            continue
        try:
            value = coerce(name, values[name], entry)
        except AdoptError as exc:
            refusals.append(str(exc))
            continue
        changes.append({
            "name": name,
            "tracked": tracked[name],
            "value": value,
            "text": read.shown(value) if isinstance(value, list) else scalar_text(value),
            "boot_only": read.boot_only(entry) is not None,
            "named": read.named(name, patterns),
        })

    notes: list[str] = []
    warnings: list[str] = []
    partner_values, partner_notes = _partner_values(runtime, partners, schema) if changes else ({}, [])
    notes += partner_notes
    conflicts: list[dict[str, Any]] = []
    for item in changes:
        for partner, held in partner_values.items():
            if item["name"] in held and not _same(held[item["name"]], item["value"]):
                conflicts.append({"name": item["name"], "partner": partner, "partner_value": held[item["name"]]})
                text = (
                    f"{item['name']}: {partner} holds {read.shown(held[item['name']])} on {runtime.where}, "
                    f"not the adopted {item['text']}"
                )
                if item["named"]:
                    warnings.append(text + f"; adopted because --parameter names it ({partner}'s living value stays until it is synchronized)")
                else:
                    refusals.append(text + "; name it with --parameter to adopt it into the shared default anyway")
    if refusals:
        raise AdoptError("; ".join(refusals))

    preflight: dict[str, Any] = {
        "schema": SCHEMA,
        "profile": profile,
        "parameter_family": parameter_family,
        "partners": partners,
        "source": source,
        "parameters": patterns,
        "nodes": nodes,
        # The exact values read: a retained plan is refused once they change.
        "read": {name: values[name] for name in considered},
        "files": {
            "tracked_default": {"path": read.relative(root, tracked_path), "sha256": _digest(tracked_text)},
            "package_manifest": {"path": PACKAGE_MANIFEST, "sha256": _digest(manifest_text)},
        },
        "changes": changes,
        "conflicts": conflicts,
        "notes": notes,
        "warnings": warnings,
        "manifest": None,
        "writes_to_the_pi": False,
    }
    if changes:
        _, _, identity = candidate(
            root, parameter_family, tracked_text, manifest_text, {item["name"]: item["value"] for item in changes}
        )
        preflight["manifest"] = identity
    _refuse_a_stale_plan(args, preflight)
    _show(preflight)
    if not changes:
        preflight["no_change"] = {
            "code": "III_CONFIG_ADOPT_NOTHING",
            "summary": f"The {parameter_family} tracked default already holds these {profile} values; nothing was changed.",
        }
    return preflight


# --- Apply ---------------------------------------------------------------------------


def _replace(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.adopt-{os.getpid()}")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.chmod(temporary, path.stat().st_mode & 0o7777)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def apply(args: argparse.Namespace) -> CommandResult:
    """Write the retained plan into the tracked default and the package manifest."""

    payload = dict(args._iii_retained_plan["preflight"])
    written: list[str] = []
    try:
        refuse_on_the_pi()
        root = read.workspace(args)
        files = payload["files"]
        texts: dict[str, str] = {}
        for key, entry in files.items():
            text = (root / entry["path"]).read_text(encoding="utf-8")
            if _digest(text) != entry["sha256"]:
                raise AdoptError(f"{entry['path']} changed since the plan was made; nothing was changed. Run the dry-run again")
            texts[key] = text
        new_tracked, new_manifest, identity = candidate(
            root, payload["parameter_family"], texts["tracked_default"], texts["package_manifest"],
            {item["name"]: item["value"] for item in payload["changes"]},
        )
        if identity != payload["manifest"]:
            raise AdoptError("the regenerated manifest differs from the plan's; nothing was changed")
        _replace(root / files["tracked_default"]["path"], new_tracked)
        written.append(files["tracked_default"]["path"])
        _replace(root / files["package_manifest"]["path"], new_manifest)
        written.append(files["package_manifest"]["path"])
        checked = contract_check(root)
    except (OSError, AdoptError, read.ConfigReadError) as exc:
        return CommandResult(
            command=COMMAND,
            outcome=Outcome.FAILED if written else Outcome.REJECTED,
            summary="The values could not be adopted"
            + (f"; written so far: {', '.join(written)}" if written else "; no file was changed")
            + ". Nothing was written to the Pi.",
            code="III_CONFIG_ADOPT_FAILED",
            profile=payload.get("profile"),
            findings=(Finding("III_CONFIG_ADOPT_FAILED", str(exc)),),
            payload_schema=SCHEMA,
            payload={**_result_payload(payload), "written": written},
            next_actions=(NextAction(("git", "-C", read.CONFIGURATION_PACKAGE, "status"),
                                     "See which files changed."),),
        )
    return _adopted(args, payload, written, checked)


def _result_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in payload.items() if key != "read"}
    result["parameters_read"] = len(payload.get("read") or {})
    return result


def _adopted(args: argparse.Namespace, payload: Mapping[str, Any], written: list[str], checked: Mapping[str, Any]) -> CommandResult:
    profile, family = payload["profile"], payload["parameter_family"]
    changes = payload["changes"]
    partners = payload["partners"]
    host = payload["source"].get("host")
    summary = (
        f"{len(changes)} {profile} value{'s' if len(changes) != 1 else ''} adopted into the {family} tracked default"
        + (f" (shared with {', '.join(partners)})" if partners else "")
        + f"; package manifest regenerated (manifest_id {checked['manifest_id'][:12]}) and accepted by the "
        "Configuration contract check. Nothing was written to the Pi and nothing was committed."
    )
    findings = tuple(
        Finding("III_CONFIG_ADOPT_NOTE", note, severity="info") for note in payload["notes"]
    ) + tuple(
        Finding("III_CONFIG_ADOPT_WARNING", warning, severity="warning") for warning in payload["warnings"]
    )
    package = read.CONFIGURATION_PACKAGE
    actions = [
        NextAction(("git", "-C", package, "diff"), "Review the adopted values and the regenerated hashes.",
                   prerequisites=("Run from the workspace root.",)),
        NextAction(
            ("colcon", "test", "--base-paths", "src", "--packages-select", "iii_drone_configuration",
             "--ctest-args", "--output-on-failure"),
            "Run the Configuration package's tests (some pin tracked default values).",
            prerequisites=("In the devcontainer, after colcon build --packages-select iii_drone_configuration.",),
        ),
        NextAction(("git", "-C", package, "commit", "-am", f"{family} tracked default: adopt {profile} values"),
                   "Commit it in the Configuration repository; nothing is committed automatically.", mutating=True),
        NextAction(("./scripts/git/update_submodule_lock.sh",),
                   "Bump the Configuration gitlink and its lock line in the workspace, then commit both.",
                   mutating=True),
    ]
    if host and host != "this computer":
        actions.append(NextAction(("iii", "deploy", "dev", "--host", host, "--build"),
                                  "Later: install the new tracked default on the Pi.", mutating=True))
    for partner in partners:
        actions.append(NextAction(
            ("iii", "config", "sync", "--profile", partner, "--dry-run") + (("--host", host) if host and host != "this computer" else ()),
            f"Then {partner}, which shares the default, can take the values (--mode defaults); "
            f"{profile} already has them.",
        ))
    return CommandResult(
        command=COMMAND,
        # The warnings were shown with the plan that was confirmed: the
        # operation is complete, and its retained plan is not run again.
        outcome=Outcome.SUCCESS,
        summary=summary,
        code="III_CONFIG_ADOPTED",
        profile=profile,
        findings=findings,
        payload_schema=SCHEMA,
        payload={**_result_payload(payload), "written": written, "contract_check": dict(checked)},
        next_actions=tuple(actions),
    )


def initialize(config_commands: argparse._SubParsersAction) -> None:
    parser = config_commands.add_parser(
        "adopt",
        help="take values from the Pi into this checkout's tracked default (writes no Pi)",
        description=(
            "Read the Pi's live values (--from live, the default), a snapshot on the Pi "
            "(snapshot:<id>) or a pulled set (file:<path>), compare them with the tracked default "
            "the profile draws from (real and opti_track share real, sim and hil share sim; "
            "profiles.json) and, after confirmation, write the differing values into "
            "src/III-Drone-Configuration/config/parameter_sets/<family>/tracked/default.yaml in "
            "place (only the values change) and regenerate the package manifest's hashes. "
            "--parameter/--node limit it (none: every differing value). A value the other "
            "profile of the family holds differently on the Pi is adopted only when --parameter "
            "names it. Parameters missing from the tracked default or the manifest, read-only "
            "ones and values outside the manifest's type or range are refused. Nothing is "
            "written to the Pi and nothing is committed. --dry-run retains the plan."
        ),
    )
    parser.add_argument("--profile", choices=PROFILES,
                        help="runtime profile (default: the profile the runtime host runs, as provisioned on it)")
    parser.add_argument("--from", dest="source", default="live", metavar="live|snapshot:<id>|file:<path>")
    parser.add_argument("--parameter", action="append", default=[], metavar="GLOB",
                        help="adopt only matching parameters (repeatable; * matches across /)")
    parser.add_argument("--node", action="append", default=[], metavar="GLOB",
                        help="adopt only parameters in a matching node namespace (repeatable)")
    parser.set_defaults(func=apply, _iii_mutating=True, _iii_plan_provider=plan)
