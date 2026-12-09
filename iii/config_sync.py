"""Bring a profile's living parameters in line with the tracked default.

A runtime keeps its own living parameter set per profile, and a start only
adds new parameters to it: values that already exist are kept, so a tuned
aircraft is never changed by a deployment. ``iii config sync`` shows how the
living set differs from the tracked default and, with ``--mode defaults``,
writes the default's values into it.

Nothing is ever overwritten without a copy: before the living default is
rewritten, the parameter set it replaces is saved as a snapshot beside it,
where the operator interface can load it again.

Two ways to write, chosen on the runtime host:

- III is booted with the profile: through the configuration server, which is
  always on while III is booted (a boot-level entity, also while the stack is
  stopped), via the local Runtime API's ``POST /cli/configuration/sync-defaults``
  and the server's durable batch (the GUI Apply's path). Runtime-changeable
  values apply live on the nodes that run; a value no running node declares
  (the stack is stopped) is persisted and set on its node when it starts;
  boot-only values are persisted and pending until III restarts. The
  server saves the replaced default as a snapshot, writes the living default
  set and selects it in one transaction, compensated on failure;
- III is shut down, or booted with another profile: the living files are
  written directly, since no server holds them.

Arming is held at III's arming authority while either writes: the Runtime
API's sync route holds it around the server's batch, and the file write asks
the Runtime API to hold it (``POST /cli/configuration/sync-hold``) when an
authority runs; with III shut down none runs and nothing is held.

Both are refused on an aircraft profile unless PX4 reports the aircraft
disarmed and landed; ``--force`` proceeds only when that state is unknown or
cannot be read, never for an aircraft reported armed or in flight.

The command runs on the runtime host against that host's living tree. From a
ground computer it is routed to the Pi, and the checkout's tracked default
travels with it, so an edited default needs no build to be applied.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence

import yaml

from .host_clock import vehicle_refusal
from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiClient, RuntimeApiError

SCHEMA = "iii.config-sync/v1"
MODES = ("keep", "defaults")
PROFILES = ("sim", "hil", "real", "opti_track")
DEFAULT_REFERENCE = "tracked/default.yaml"
SNAPSHOT_PREFIX = "pre_sync_"
SOURCE_PARAMETER_SETS = "src/III-Drone-Configuration/config/parameter_sets"
SOURCE_PROFILES = "src/III-Drone-Configuration/config/configuration_contract/profiles.json"
ROS_SCOPE = "/**"
COMMAND = "iii config sync"
VIRTUAL_PROFILES = frozenset({"sim", "hil"})
RUNTIME_ENV = Path("/etc/iii/runtime.env")
# The server's batch is bounded by its own 30 s transaction timeout.
SERVER_TIMEOUT_SECONDS = 90.0
# How long a booted III's configuration server may take to answer (it is
# loading after a boot or an automatic restart): its daemon readiness timeout.
SERVER_READY_WAIT_SECONDS = 60.0


class SyncError(ValueError):
    """The parameters cannot be compared or synchronized as requested."""


def _environment(args: argparse.Namespace) -> Mapping[str, str]:
    return getattr(args, "_iii_environment", os.environ)


def _workspace(environment: Mapping[str, str]) -> Path | None:
    configured = environment.get("WORKSPACE_DIR")
    candidates = [Path(configured)] if configured else []
    candidates.extend((Path.cwd(), *Path.cwd().parents))
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if (resolved / SOURCE_PARAMETER_SETS).is_dir():
            return resolved
    return None


def _contract_root(environment: Mapping[str, str]) -> Path:
    configured = environment.get("III_CONFIGURATION_CONTRACT_ROOT")
    if configured:
        return Path(configured).expanduser().absolute()
    from iii_drone_configuration import resolve_installed_contract_root

    return resolve_installed_contract_root()


def _living_root(environment: Mapping[str, str]) -> Path:
    base = Path(environment.get("CONFIG_BASE_DIR") or "~/.config").expanduser()
    return Path(environment.get("III_CONFIGURATION_STATE_ROOT") or base / "iii_drone").absolute()


def _set_path(environment: Mapping[str, str], scope: str, reference: str) -> Path:
    from iii_drone_configuration import schema_utils

    normalized = schema_utils.normalize_parameter_set_reference(reference, default_subdir="tracked")
    return _living_root(environment) / "parameter_sets" / scope / normalized


def _active_reference(environment: Mapping[str, str], scope: str) -> str:
    from iii_drone_configuration import schema_utils

    selector = _living_root(environment) / "profiles" / f"{scope}.yaml"
    if selector.is_file():
        reference = (yaml.safe_load(selector.read_text(encoding="utf-8")) or {}).get(
            schema_utils.PROFILE_SELECTOR_ACTIVE_FIELD
        )
        if isinstance(reference, str) and reference:
            return schema_utils.normalize_parameter_set_reference(
                reference, default_subdir="tracked"
            )
    return DEFAULT_REFERENCE


def parameter_family(profile: str, workspace: Path) -> str:
    """The parameter family (sim or real) a runtime profile draws its default from."""

    import json

    document = json.loads((workspace / SOURCE_PROFILES).read_text(encoding="utf-8"))
    for entry in document.get("profiles", []):
        if entry.get("runtime_profile") == profile:
            return str(entry["parameter_profile"])
    raise SyncError(f"runtime profile {profile} is not declared in {SOURCE_PROFILES}")


def source_default_path(profile: str, workspace: Path) -> Path:
    family = parameter_family(profile, workspace)
    return workspace / SOURCE_PARAMETER_SETS / family / "tracked" / "default.yaml"


def _parameters(document: Any, label: str) -> dict[str, Any]:
    scope = document.get(ROS_SCOPE) if isinstance(document, dict) else None
    values = scope.get("ros__parameters") if isinstance(scope, dict) else None
    if not isinstance(values, dict):
        raise SyncError(f"{label} has no '{ROS_SCOPE}' ros__parameters mapping")
    return dict(values)


def _load(path: Path, label: str) -> dict[str, Any]:
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SyncError(f"{label} {path} cannot be read: {exc}") from None
    _parameters(document, label)
    return document


def _default_document(
    args: argparse.Namespace, profile: str
) -> tuple[dict[str, Any], str]:
    """The tracked default to compare with, and where it came from."""

    cached = getattr(args, "_iii_sync_default", None)
    if cached is not None:
        return cached
    if getattr(args, "defaults_stdin", False):
        stream = getattr(args, "_iii_defaults_stream", None) or sys.stdin
        try:
            document = yaml.safe_load(stream.read())
        except yaml.YAMLError as exc:
            raise SyncError(f"the tracked default on standard input is not YAML: {exc}") from None
        _parameters(document, "the tracked default on standard input")
        result = (document, "the sender's checkout")
    else:
        workspace = _workspace(_environment(args))
        source = source_default_path(profile, workspace) if workspace is not None else None
        if source is not None and source.is_file():
            result = (_load(source, "tracked default"), str(source))
        else:
            from iii_drone_configuration import load_installed_contract

            root = _contract_root(_environment(args))
            contract = load_installed_contract(root).contract
            family = contract.profile(profile).parameter_profile
            installed = root / contract.default_set(family).path
            result = (_load(installed, "installed tracked default"), str(installed))
    setattr(args, "_iii_sync_default", result)
    return result


def _installed_schema(environment: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    from iii_drone_configuration import load_installed_contract, reconciliation

    root = _contract_root(environment)
    load_installed_contract(root)
    manifest = yaml.safe_load(
        (root / "schema" / "parameter_manifest.yaml").read_text(encoding="utf-8")
    )
    return reconciliation._flatten_schema(manifest)


def _selector_scope(environment: Mapping[str, str], profile: str) -> str:
    from iii_drone_configuration import load_installed_contract

    descriptor = load_installed_contract(_contract_root(environment)).contract.profile(profile)
    if not descriptor.bootable:
        raise SyncError(f"runtime profile {profile} is reserved and has no living parameters")
    return descriptor.selector_scope


def server_process_running() -> bool:
    """Whether a configuration server process runs on this host."""

    completed = subprocess.run(
        ["pgrep", "-f", "configuration_server"], check=False, capture_output=True, text=True
    )
    own = {str(os.getpid()), str(os.getppid())}
    return any(pid.strip() and pid.strip() not in own for pid in completed.stdout.splitlines())


def booted_profile() -> tuple[bool, str | None]:
    """``(booted, profile)``: whether III is booted on this host, and with which profile.

    The configuration server is a boot-level entity: it runs exactly while III
    is booted, holds the booted profile's living values and writes them back,
    so that profile's living set is written through it, never underneath it.
    The system daemon says whether III is booted. When the daemon cannot be
    asked, a running configuration server process counts as booted (profile
    unknown) and no process as shut down.
    """

    try:
        from .system_client import DaemonClient

        status = DaemonClient().runtime_status()
    except Exception:  # noqa: BLE001 - no daemon to ask
        return server_process_running(), None
    profile = status.get("profile") if isinstance(status, Mapping) else None
    booted = bool(status.get("booted")) if isinstance(status, Mapping) else False
    return booted, (str(profile) if booted and profile else None)


def runtime_api(environment: Mapping[str, str]) -> RuntimeApiClient:
    """This runtime host's own Runtime API."""

    port = environment.get("III_RUNTIME_API_PORT", "8765")
    return RuntimeApiClient(
        base_url=environment.get("III_RUNTIME_API_URL") or f"http://127.0.0.1:{port}",
        timeout_seconds=SERVER_TIMEOUT_SECONDS,
    )


def host_profile(environment: Mapping[str, str], profile: str) -> str:
    """The profile this host flies: provisioned, else the environment's, else the synced one."""

    try:
        for line in RUNTIME_ENV.read_text(encoding="utf-8").splitlines():
            if line.startswith("III_SYSTEM_PROFILE="):
                value = line.split("=", 1)[1].strip().strip("'\"")
                if value:
                    return value
    except OSError:
        pass
    return environment.get("III_SYSTEM_PROFILE") or profile


@dataclass(frozen=True)
class VehicleGate:
    allowed: bool
    profile: str
    reason: str
    overridable: bool = True
    forced: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "host_profile": self.profile,
            "reason": self.reason,
            "overridable": self.overridable,
            "forced": self.forced,
        }


def _armed_refusal(vehicle: Any) -> tuple[str | None, bool]:
    """Why the aircraft is not provably disarmed and landed, and whether --force may pass it."""

    if not isinstance(vehicle, Mapping):
        return "vehicle state unknown", True
    fields = vehicle.get("telemetry_fields")
    fields = fields if isinstance(fields, Mapping) else {}

    def reported(name: str) -> bool:
        evidence = fields.get(name)
        return vehicle.get(name) is True or (
            isinstance(evidence, Mapping) and evidence.get("value") is True
        )

    # Any report of an armed or flying aircraft, also a stale or disputed one,
    # is final.
    if reported("armed"):
        return "vehicle is armed", False
    if reported("in_air"):
        return "vehicle is in flight", False
    return vehicle_refusal(vehicle), True


def vehicle_gate(environment: Mapping[str, str], profile: str, *, force: bool) -> VehicleGate:
    """Whether the living parameters may be written: PX4 reports the aircraft disarmed.

    No Ethernet or other link requirement; the host's own Runtime API reports
    the vehicle state. Virtual profiles fly a simulated PX4 and pass.
    """

    flying = host_profile(environment, profile)
    if flying in VIRTUAL_PROFILES:
        return VehicleGate(True, flying, f"profile {flying} flies the simulated PX4")
    try:
        reason, overridable = _armed_refusal(runtime_api(environment).vehicle_status())
    except RuntimeApiError as exc:
        reason, overridable = f"the Runtime API's vehicle state could not be read: {exc}", True
    if reason is None:
        return VehicleGate(True, flying, "PX4 reports the aircraft disarmed and landed")
    if overridable and force:
        return VehicleGate(True, flying, f"{reason}; overridden by --force", forced=True)
    return VehicleGate(False, flying, reason, overridable=overridable)


def hold_arming(environment: Mapping[str, str], hold: bool) -> dict[str, Any]:
    """Hold or release arming at III's arming authority around the file write."""

    try:
        reply = runtime_api(environment).configuration_sync_hold(hold)
    except RuntimeApiError as exc:
        detail = (
            "the Runtime API has no sync hold (an older runtime)"
            if "HTTP 404" in str(exc)
            else f"the Runtime API could not be asked ({exc})"
        )
        return {"authority": None, "held": False, "detail": f"{detail}; no arming hold was placed"}
    held = bool(reply.get("held"))
    authority = reply.get("authority")
    if held:
        detail = "arming was held at the arming authority during the write"
    elif authority is False:
        detail = "no arming authority runs (III shut down), so no arming hold was needed"
    else:
        detail = "no arming hold was placed"
    return {"authority": authority, "held": held, "detail": detail}


def write_path(
    environment: Mapping[str, str], profile: str, *, clock=None, sleep=None
) -> tuple[str, dict[str, Any] | None]:
    """``("server", status)`` while III is booted with the profile (its always-on
    configuration server holds it, stack started or stopped), else
    ``("file", None)``: III shut down, or booted with another profile."""

    booted, booted_as = booted_profile()
    if not booted or (booted_as is not None and booted_as != profile):
        return "file", None
    # Right after a boot (an auto-boot at the daemon's start) or an automatic
    # restart the server takes a few seconds to load: wait for it, bounded.
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    deadline = clock() + SERVER_READY_WAIT_SECONDS
    while True:
        try:
            state = runtime_api(environment).configuration_state()
            break
        except RuntimeApiError as exc:
            if clock() >= deadline:
                raise SyncError(
                    "III is booted, so its configuration server holds the living parameters, but "
                    f"the local Runtime API could not reach the server within "
                    f"{SERVER_READY_WAIT_SECONDS:.0f} s ({exc}; it may be starting or restarting); "
                    "nothing was written. Retry when it answers, or shut III down "
                    "(iii system shutdown) to write the files directly"
                ) from None
            sleep(2.0)
    status = ((state.get("manifest") or {}).get("status") or {}) if isinstance(state, dict) else {}
    server_profile = status.get("tuning_runtime_profile")
    if not server_profile:
        raise SyncError("the configuration server does not say which profile it runs; nothing was written")
    return ("server" if server_profile == profile else "file"), status


def _same(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    return left == right


def evaluate(
    profile: str,
    default_document: Mapping[str, Any],
    *,
    mode: str,
    parameters: Sequence[str] = (),
    environment: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Compare the living set with the default and say what the mode would write."""

    if mode not in MODES:
        raise SyncError(f"unknown mode {mode!r}; use keep or defaults")
    scope = _selector_scope(environment, profile)
    reference = _active_reference(environment, scope)
    active = _set_path(environment, scope, reference)
    target = _set_path(environment, scope, DEFAULT_REFERENCE)
    defaults = _parameters(default_document, "the tracked default")
    schema = _installed_schema(environment)
    living_exists = active.is_file()
    target_sha256 = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
    living = _parameters(_load(active, "living parameter set"), "living parameter set") if living_exists else {}

    requested = list(dict.fromkeys(parameters))
    unknown_requested = sorted(name for name in requested if name not in defaults)
    if unknown_requested:
        raise SyncError(
            "not in the tracked default: " + ", ".join(unknown_requested)
        )
    # A default newer than the installed schema names parameters this runtime
    # does not know yet; they arrive with a build, not with a parameter sync.
    not_installed = sorted(name for name in defaults if name not in schema)
    blocked = sorted(name for name in requested if name in not_installed)
    if blocked:
        raise SyncError(
            "not in the runtime's installed parameter schema (deploy with --build first): "
            + ", ".join(blocked)
        )
    comparable = [name for name in sorted(defaults) if name in schema]
    drift = [
        {"name": name, "living": living.get(name), "default": defaults[name]}
        for name in comparable
        if name not in living or not _same(living[name], defaults[name])
    ]
    selected = set(requested) if requested else set(comparable)
    changes = [item for item in drift if item["name"] in selected] if mode == "defaults" else []
    return {
        "schema": SCHEMA,
        "profile": profile,
        "selector_scope": scope,
        "mode": mode,
        "parameters": requested,
        "active_set": reference,
        "active_path": str(active),
        "living_exists": living_exists,
        "target_set": DEFAULT_REFERENCE,
        "target_path": str(target),
        "target_sha256": target_sha256,
        "drift": drift,
        "changes": changes,
        "not_in_installed_schema": not_installed,
        "selects_default_set": mode == "defaults" and bool(changes) and reference != DEFAULT_REFERENCE,
    }


def show(plan: Mapping[str, Any], source: str, *, stream=None) -> None:
    """Show the comparison before the runner asks for confirmation."""

    stream = stream or sys.stderr
    drift = list(plan["drift"])
    changes = {item["name"] for item in plan["changes"]}
    profile = plan["profile"]
    lines: list[str] = []
    if not plan["living_exists"]:
        lines.append(
            f"Profile {profile} has no living parameter set yet; the next system start "
            "seeds it from the installed tracked default."
        )
    elif not drift:
        lines.append(f"Living {profile} parameters match the tracked default ({source}).")
    else:
        width = max(len(item["name"]) for item in drift)
        lines.append(
            f"Living {profile} parameters ({plan['active_set']}) that differ from the "
            f"tracked default ({source}); living -> default:"
        )
        for item in drift:
            mark = "write" if item["name"] in changes else "keep "
            living = "absent" if item["living"] is None else item["living"]
            lines.append(f"  {mark}  {item['name']:<{width}}  {living} -> {item['default']}")
        if plan["mode"] == "keep":
            lines.append("Mode keep: nothing is written. Use --mode defaults to write them.")
        else:
            lines.append(
                f"Mode defaults: {len(changes)} of {len(drift)} will be written to "
                f"{plan['target_set']}; the set it replaces is saved as a snapshot first."
            )
            if plan.get("write_path") == "server":
                lines.append(
                    "Written through the configuration server (III is booted): runtime-changeable "
                    "values apply now on the nodes that run, values no running node declares "
                    "when their node starts, boot-only values when III restarts."
                )
            elif plan.get("write_path") == "file":
                lines.append(
                    f"III is shut down or booted with another profile, so no configuration server "
                    f"holds {profile}: the living files are written directly; the values take "
                    "effect when III next boots and starts with this profile."
                )
    if plan["not_in_installed_schema"]:
        lines.append(
            "Not in this runtime's installed schema, left out (deploy with --build): "
            + ", ".join(plan["not_in_installed_schema"])
        )
    print("\n".join(lines), file=stream, flush=True)


def _profile(args: argparse.Namespace) -> str:
    profile = getattr(args, "profile", None) or _environment(args).get("III_SYSTEM_PROFILE")
    if profile not in PROFILES:
        raise SyncError("select the runtime profile with --profile sim|hil|real|opti_track")
    return profile


def plan(args: argparse.Namespace) -> dict[str, Any]:
    profile = _profile(args)
    document, source = _default_document(args, profile)
    result = evaluate(
        profile,
        document,
        mode=args.mode,
        parameters=getattr(args, "parameter", None) or (),
        environment=_environment(args),
    )
    result["default_source"] = source
    if result["mode"] == "defaults" and result["changes"]:
        result["write_path"] = write_path(_environment(args), profile)[0]
    show(result, source)
    return result


def _snapshot(path: Path, directory: Path, *, now: datetime) -> Path:
    """Copy a parameter set into the snapshot directory without replacing anything."""

    directory.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    data = path.read_bytes()
    for attempt in range(100):
        suffix = "" if attempt == 0 else f"_{attempt}"
        candidate = directory / f"{SNAPSHOT_PREFIX}{stamp}{suffix}.yaml"
        try:
            descriptor = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return candidate
    raise SyncError(f"no free snapshot name under {directory}")


def write_defaults(
    plan_: Mapping[str, Any],
    default_document: Mapping[str, Any],
    *,
    now: datetime | None = None,
    environment: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Snapshot what is replaced, then write the selected defaults and select the set."""

    from iii_drone_configuration import reconciliation, schema_utils

    scope = plan_["selector_scope"]
    active = Path(plan_["active_path"])
    target = Path(plan_["target_path"])
    schema = _installed_schema(environment)
    defaults = _parameters(default_document, "the tracked default")
    living_document = _load(active, "living parameter set")
    values = _parameters(living_document, "living parameter set")
    for item in plan_["changes"]:
        values[item["name"]] = defaults[item["name"]]
    valid, reasons = reconciliation._validate_candidates(values, schema)
    if not valid:
        raise SyncError("the resulting parameter set is invalid: " + "; ".join(reasons))

    # Never overwrite: the living default this writes over is copied first.
    # An active set other than the default is itself left in place.
    snapshot_directory = target.parent.parent / "snapshots"
    snapshots = (
        [str(_snapshot(target, snapshot_directory, now=now or datetime.now(timezone.utc)))]
        if target.is_file()
        else []
    )

    # A complete sync also takes the default's non-parameter sections (device
    # paths and the like); a partial one keeps those of the default it
    # replaces (the configuration server does the same).
    if not plan_["parameters"]:
        base = dict(default_document)
    elif target.is_file():
        base = _load(target, "living default set")
    else:
        base = living_document
    document = {key: value for key, value in base.items() if key != ROS_SCOPE}
    document = {ROS_SCOPE: {"ros__parameters": dict(sorted(values.items()))}, **document}
    schema_utils.save_parameter_file(target, document)
    if plan_["active_set"] != DEFAULT_REFERENCE:
        schema_utils.save_parameter_file(
            _living_root(environment) / "profiles" / f"{scope}.yaml",
            {"version": 1, schema_utils.PROFILE_SELECTOR_ACTIVE_FIELD: DEFAULT_REFERENCE},
        )
    return {
        "written": [item["name"] for item in plan_["changes"]],
        "snapshots": snapshots,
        "set": DEFAULT_REFERENCE,
        "path": str(target),
    }


def write_through_server(
    plan_: Mapping[str, Any],
    default_document: Mapping[str, Any],
    *,
    revision: int,
    force: bool,
    environment: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Have the running configuration server write the living default set.

    One durable batch on the server: live values applied and read back,
    boot-only values pending, the replaced default saved as a snapshot, the
    default set written and selected; compensated as a whole on failure.
    """

    defaults = _parameters(default_document, "the tracked default")
    body = {
        "runtime_profile": plan_["profile"],
        "edits": [
            {"name": item["name"], "value": defaults[item["name"]]} for item in plan_["changes"]
        ],
        "expected_revision": revision,
        "expected_default_sha256": plan_.get("target_sha256"),
        # A complete sync also takes the default's other sections; a partial
        # one keeps those of the default it replaces.
        "sections": None
        if plan_["parameters"]
        else {key: value for key, value in default_document.items() if key != ROS_SCOPE},
        "force": force,
    }
    return runtime_api(environment).configuration_sync_defaults(body)


def _result(
    outcome: Outcome,
    code: str,
    summary: str,
    payload: Mapping[str, Any],
    detail: str | None = None,
    *,
    findings: Sequence[Finding] = (),
    next_actions: Sequence[NextAction] = (),
) -> CommandResult:
    profile = payload.get("profile")
    return CommandResult(
        command=COMMAND,
        outcome=outcome,
        summary=summary,
        code=code,
        target=profile,
        profile=profile,
        findings=((Finding(code, detail),) if detail else ()) + tuple(findings),
        payload_schema=SCHEMA,
        payload=payload,
        next_actions=tuple(next_actions)
        or (
            NextAction(
                ("iii", "config", "sync", "--profile", str(profile), "--dry-run"),
                "Compare the living parameters with the tracked default.",
            ),
        ),
    )


def _gate_rejection(payload: Mapping[str, Any], reason: str, overridable: bool) -> CommandResult:
    advice = (
        ". Power the flight controller and check its MAVLink link, or pass --force when "
        "you know the aircraft is disarmed on the ground."
        if overridable
        else ". --force does not override an armed or flying aircraft."
    )
    return _result(
        Outcome.REJECTED,
        "III_CONFIG_SYNC_VEHICLE_GATE",
        "PX4 does not report the aircraft disarmed; no parameter was written.",
        payload,
        reason + advice,
    )


def _server_outcome(payload: dict[str, Any], reply: Mapping[str, Any]) -> CommandResult:
    profile = payload["profile"]
    if not reply.get("accepted"):
        return _gate_rejection(
            payload, str(reply.get("message") or "refused"), bool(reply.get("overridable"))
        )
    result = reply.get("result") or {}
    snapshot = result.get("snapshot")
    payload["result"] = {
        "written": [item["name"] for item in payload["changes"]] if result.get("ok") else [],
        "snapshots": [snapshot] if snapshot else [],
        "set": result.get("set", DEFAULT_REFERENCE),
        "write_path": "server",
        "live": list(result.get("live") or []),
        "pending": list(result.get("pending") or []),
        "not_running": list(result.get("not_running") or []),
        "revision": result.get("revision"),
        "server": dict(result),
    }
    if result.get("ok"):
        live, pending, idle = (
            len(payload["result"]["live"]),
            len(payload["result"]["pending"]),
            len(payload["result"]["not_running"]),
        )
        kept = (
            f"the replaced set is saved as {snapshot}"
            if snapshot
            else "there was no living default to replace"
        )
        return _result(
            Outcome.SUCCESS,
            "III_CONFIG_SYNC_APPLIED",
            f"{len(payload['changes'])} {profile} parameters were set to the tracked default "
            f"through the configuration server (revision {result.get('revision')}): {live} "
            f"applied live, {pending} boot-only pending until III restarts, {idle} saved "
            "and taken when their node starts (no running node declares them: the stack is "
            f"stopped or the node does not run); {kept}; {result.get('set')} is the active set.",
            payload,
        )
    reason = str(result.get("reason") or "the configuration server refused the sync")
    status_ = result.get("status")
    if status_ == "rejected" or (status_ == "aborted" and result.get("restored") is True):
        undone = (
            ""
            if status_ == "rejected"
            else " Every live value was set back and the living default set and selector "
            "were restored."
        )
        return _result(
            Outcome.REJECTED,
            "III_CONFIG_SYNC_REJECTED",
            "The parameters were not synchronized; nothing was changed." + undone,
            payload,
            reason,
        )
    # Part of the batch may stand: report exactly what is known.
    findings = []
    if status_ == "divergent":
        findings.append(
            Finding(
                "III_CONFIG_SYNC_DIVERGENT",
                "Setting the live values back failed; the configuration server holds a "
                "divergent fault, blocks further parameter writes and retries the exact "
                "prior values on its own.",
            )
        )
    if result.get("restored") is not True:
        findings.append(
            Finding(
                "III_CONFIG_SYNC_NOT_RESTORED",
                "The living default set or the selector may differ from before"
                + (f"; the replaced default is kept as {snapshot}" if snapshot else "")
                + ".",
            )
        )
    return _result(
        Outcome.PARTIAL,
        "III_CONFIG_SYNC_PARTIAL",
        "The sync failed part way and could not be fully undone; see the findings.",
        payload,
        reason,
        findings=findings,
        next_actions=(
            NextAction(
                ("iii", "config", "status", "--profile", str(profile)),
                "See the configuration session, pending values and the active set.",
            ),
        ),
    )


def apply(args: argparse.Namespace) -> CommandResult:
    payload = dict(args._iii_retained_plan["preflight"])
    profile = payload["profile"]
    environment = _environment(args)
    try:
        document, _source = _default_document(args, profile)
        writing = payload["mode"] == "defaults" and bool(payload["changes"])
        # The server's revision first, then the files: a GUI Apply in between
        # changes the revision and the server refuses the stale plan.
        path, server_status = write_path(environment, profile) if writing else ("file", None)
        if writing and path != payload.get("write_path", path):
            raise SyncError(
                "III was booted or shut down after planning; run the command again"
            )
        current = evaluate(
            profile,
            document,
            mode=payload["mode"],
            parameters=payload["parameters"],
            environment=environment,
        )
        if current["changes"] != payload["changes"] or current["target_sha256"] != payload.get(
            "target_sha256", current["target_sha256"]
        ):
            raise SyncError("the living parameters changed after planning; run the command again")
        if payload["mode"] == "keep" or not payload["changes"]:
            return _result(
                Outcome.SUCCESS,
                "III_CONFIG_SYNC_UNCHANGED",
                f"{len(payload['drift'])} living {profile} parameters differ from the tracked "
                "default; nothing was written.",
                payload,
            )
        if not payload["living_exists"]:
            raise SyncError(
                f"profile {profile} has no living parameter set; start the system once to seed it"
            )
        gate = vehicle_gate(environment, profile, force=bool(getattr(args, "force", False)))
        payload["vehicle_gate"] = gate.as_dict()
        if not gate.allowed:
            return _gate_rejection(payload, gate.reason, gate.overridable)
        payload["write_path"] = path
        if path == "server":
            try:
                reply = write_through_server(
                    payload,
                    document,
                    revision=int((server_status or {}).get("tuning_revision") or 0),
                    force=bool(getattr(args, "force", False)),
                    environment=environment,
                )
            except RuntimeApiError as exc:
                if any(f"HTTP {code}" in str(exc) for code in (400, 404, 409, 422, 503)):
                    raise SyncError(str(exc)) from None
                # Sent, but no answer: the server may have committed.
                return _result(
                    Outcome.FAILED,
                    "III_CONFIG_SYNC_UNKNOWN",
                    "The configuration server did not answer the sync; whether it was "
                    "applied is unknown.",
                    payload,
                    str(exc),
                    next_actions=(
                        NextAction(
                            ("iii", "config", "status", "--profile", str(profile)),
                            "See the configuration session's last result and the active set.",
                        ),
                    ),
                )
            return _server_outcome(payload, reply)
        hold = hold_arming(environment, True)
        try:
            payload["result"] = write_defaults(payload, document, environment=environment)
        finally:
            if hold["held"]:
                hold_arming(environment, False)
        payload["result"]["write_path"] = "file"
        payload["arming_hold"] = hold
    except Exception as exc:  # noqa: BLE001 - every refusal is a typed result
        return _result(
            Outcome.REJECTED,
            "III_CONFIG_SYNC_REJECTED",
            "The parameters were not synchronized.",
            payload,
            str(exc),
        )
    written = payload["result"]["written"]
    snapshots = payload["result"]["snapshots"]
    kept = (
        f"the replaced set is saved as snapshots/{Path(snapshots[0]).name}"
        if snapshots
        else f"the previously active set {payload['active_set']} is left in place"
    )
    return _result(
        Outcome.SUCCESS,
        "III_CONFIG_SYNC_APPLIED",
        f"{len(written)} {profile} parameters were set to the tracked default in the living "
        f"files (III is shut down or booted with another profile, so no configuration server "
        f"holds {profile}); {kept}; {payload['arming_hold']['detail']}. They take effect when "
        f"III next boots and starts {profile}.",
        payload,
    )


def routed(route: Any, argv: Sequence[str], args: argparse.Namespace, *, output: str,
           stdout_stream: Any, stderr_stream: Any) -> tuple[Any, Any]:
    """Plan provider and action for a sync that a ground computer routes to the Pi.

    The checkout's tracked default is sent on the remote command's standard
    input, so the Pi compares with it and nothing but the living set changes.
    """

    def default_text() -> str:
        workspace = _workspace(_environment(args))
        if workspace is None:
            raise SyncError("run this command from the III workspace (no tracked default found)")
        path = source_default_path(_profile(args), workspace)
        _load(path, "tracked default")
        return path.read_text(encoding="utf-8")

    def provider(_args: argparse.Namespace) -> dict[str, Any]:
        result = route.execute(
            argv,
            output="json",
            mutating=False,
            extra_arguments=("--defaults-stdin", "--dry-run"),
            input_text=default_text(),
        )
        payload = getattr(result, "payload", {}) or {}
        remote = payload.get("runtime_result") or {}
        preview = ((remote.get("payload") or {}).get("plan") or {}).get("preflight")
        if not isinstance(preview, dict):
            detail = remote.get("summary") or payload.get("stderr") or "no plan was returned"
            findings = [str(item.get("detail")) for item in remote.get("findings") or []]
            raise SyncError("; ".join([str(detail).strip(), *findings]))
        show(preview, str(preview.get("default_source")), stream=stderr_stream)
        return {**route.plan, "runtime_plan": preview}

    def action(_args: argparse.Namespace) -> Any:
        return route.execute(
            argv,
            output=output,
            mutating=True,
            extra_arguments=("--defaults-stdin",),
            input_text=default_text(),
            stdout_stream=stdout_stream,
        )

    return provider, action


def initialize(parser: argparse.ArgumentParser) -> None:
    parser.description = (
        "Compare a profile's living parameters with the tracked default. --mode keep "
        "(the default) writes nothing: a start already adds new parameters and keeps "
        "tuned values. --mode defaults writes the tracked default's values into the "
        "living default set and selects it, after saving the set it replaces as a "
        "snapshot. While III is booted with the profile (stack started or stopped), the "
        "write goes through its always-on configuration server like a GUI Apply: "
        "runtime-changeable values apply live on the nodes that run, values no running "
        "node declares when their node starts, boot-only values when III restarts. "
        "With III shut down (or booted with another profile) the living files are "
        "written directly. Refused on real and opti_track unless PX4 reports the "
        "aircraft disarmed; --force passes only a vehicle state that cannot be read. "
        "Run from the III workspace; from a ground computer the command "
        "runs on the Pi with this checkout's tracked default. "
        "--dry-run only shows the difference. iii config diff lists "
        "the differences (also against a snapshot or the other profile) without a plan, and "
        "iii config adopt goes the other way: it takes the Pi's values into this checkout's "
        "tracked default."
    )
    parser.add_argument("--profile", choices=PROFILES, help="runtime profile (default: the host's)")
    parser.add_argument("--mode", choices=MODES, default="keep")
    parser.add_argument(
        "--parameter",
        action="append",
        default=[],
        metavar="NAME",
        help="limit --mode defaults to this parameter (repeatable; default: every parameter)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "write although the vehicle state cannot be read (never for an aircraft "
            "reported armed or in flight)"
        ),
    )
    parser.add_argument(
        "--defaults-stdin",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.set_defaults(func=apply, _iii_mutating=True, _iii_plan_provider=plan)
