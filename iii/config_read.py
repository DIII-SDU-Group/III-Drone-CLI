"""Reading parameters for ``iii config status|diff|get|history|snapshot|adopt``.

Two sides are read, and nothing is written to either:

- the runtime host (the Pi, or the devcontainer for SIM) through its Runtime
  API: the configuration server for the profile it runs (live values, pending
  boot-only values, the journal, the snapshots; always on while III is
  booted, also with the stack stopped), otherwise the profile's living set on
  the host's disk (``/cli/configuration/living-set``), which also works for
  the other profile of a family and while III is shut down;
- this checkout: the tracked defaults, the parameter manifest and the
  runtime-profile to parameter-family mapping (``profiles.json``).

From a ground computer the runtime host is the one ``--host`` names, else the
stored host (``iii host set``), as for ``iii flight-data``; with neither, and on
the runtime host itself, it is the local Runtime API.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import yaml

from . import flight_data
from .config_sync import (
    PROFILES,
    ROS_SCOPE,
    SOURCE_PARAMETER_SETS,
    SOURCE_PROFILES,
    _same,
)
from .config_sync import _workspace as _sync_workspace
from .runtime_api_client import RuntimeApiClient, RuntimeApiError

CONFIGURATION_PACKAGE = "src/III-Drone-Configuration"
SOURCE_MANIFEST = f"{CONFIGURATION_PACKAGE}/config/parameters/parameter_manifest.yaml"
SOURCE_CONTRACT = f"{CONFIGURATION_PACKAGE}/config/configuration_contract"
DEFAULT_SET = "tracked/default.yaml"
SERVER = "configuration server"
LIVING = "living set"
_READ_TIMEOUT_SECONDS = 20.0


class ConfigReadError(RuntimeError):
    """The parameters cannot be read as requested."""


# --- This checkout ---------------------------------------------------------------


def environment(args: argparse.Namespace) -> Mapping[str, str]:
    value = getattr(args, "_iii_environment", None)
    return os.environ if value is None else value


def workspace(args: argparse.Namespace) -> Path:
    found = _sync_workspace(environment(args))
    if found is None:
        raise ConfigReadError(
            f"run this command from the III workspace ({SOURCE_PARAMETER_SETS} not found)"
        )
    return found


def profile_families(root: Path) -> dict[str, str]:
    """Runtime profile -> parameter family (the tracked default it draws from)."""

    try:
        document = json.loads((root / SOURCE_PROFILES).read_text(encoding="utf-8"))
        return {
            str(entry["runtime_profile"]): str(entry["parameter_profile"])
            for entry in document["profiles"]
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ConfigReadError(f"{SOURCE_PROFILES} cannot be read: {exc}") from None


def family(root: Path, profile: str) -> str:
    families = profile_families(root)
    if profile not in families:
        raise ConfigReadError(f"runtime profile {profile} is not declared in {SOURCE_PROFILES}")
    return families[profile]


def family_partners(root: Path, profile: str) -> list[str]:
    """The other runtime profiles that share this profile's tracked default."""

    families = profile_families(root)
    return sorted(name for name, fam in families.items() if fam == families.get(profile) and name != profile)


def tracked_default_path(root: Path, parameter_family: str) -> Path:
    return root / SOURCE_PARAMETER_SETS / parameter_family / "tracked" / "default.yaml"


def set_values(text: str, label: str) -> dict[str, Any]:
    """The ``/**`` ros__parameters of a parameter set file."""

    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigReadError(f"{label} is not YAML: {exc}") from None
    scope = document.get(ROS_SCOPE) if isinstance(document, dict) else None
    values = scope.get("ros__parameters") if isinstance(scope, dict) else None
    if not isinstance(values, dict):
        raise ConfigReadError(f"{label} has no '{ROS_SCOPE}' ros__parameters mapping")
    return dict(values)


def tracked_default(root: Path, profile: str) -> tuple[Path, dict[str, Any]]:
    path = tracked_default_path(root, family(root, profile))
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigReadError(f"the tracked default {path} cannot be read: {exc}") from None
    return path, set_values(text, str(path))


def flatten_schema(raw: Any, prefix: str = "") -> dict[str, dict[str, Any]]:
    flat: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return flat
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        name = f"{prefix}/{key}"
        if "type" in value and "value" in value:
            flat[name] = value
        else:
            flat.update(flatten_schema(value, name))
    return flat


def schema(root: Path) -> dict[str, dict[str, Any]]:
    """The checkout's parameter manifest, one entry per parameter name."""

    path = root / SOURCE_MANIFEST
    try:
        return flatten_schema(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigReadError(f"the parameter manifest {path} cannot be read: {exc}") from None


def boot_only(entry: Mapping[str, Any] | None) -> str | None:
    """``runtime`` (constant: a system restart), ``node`` (static) or None (live)."""

    if not entry:
        return None
    if entry.get("constant") is True:
        return "runtime"
    if entry.get("static") is True:
        return "node"
    return None


def relative(root: Path, path: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


# --- Selection and display --------------------------------------------------------


def group(name: str) -> str:
    """A parameter's node namespace: its name without the last component."""

    return name.rsplit("/", 1)[0] or "/"


def selected(name: str, parameters: Sequence[str], nodes: Sequence[str]) -> bool:
    """Whether --parameter/--node select ``name`` (either matches; none given: all)."""

    if not parameters and not nodes:
        return True
    return named(name, parameters) or any(
        fnmatch.fnmatchcase(group(name), pattern)
        or fnmatch.fnmatchcase(group(name).lstrip("/"), pattern.lstrip("/"))
        for pattern in nodes
    )


def named(name: str, parameters: Sequence[str]) -> bool:
    """Whether a --parameter name or glob matches ``name``."""

    return any(fnmatch.fnmatchcase(name, pattern) for pattern in parameters)


def shown(value: Any) -> str:
    if value is None:
        return "absent"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value) if math.isfinite(value) else str(value)
    if isinstance(value, list):
        return "[" + ", ".join(shown(item) for item in value) + "]"
    return str(value)


def table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    rows = [list(row) for row in rows]
    widths = [max(len(str(item)) for item in column) for column in zip(headers, *rows)]
    lines = ["  " + "  ".join(f"{h:<{w}}" for h, w in zip(headers, widths)).rstrip()]
    lines += ["  " + "  ".join(f"{str(c):<{w}}" for c, w in zip(row, widths)).rstrip() for row in rows]
    return lines


# --- The runtime host --------------------------------------------------------------


def client(args: argparse.Namespace, *, timeout: float = _READ_TIMEOUT_SECONDS) -> RuntimeApiClient:
    """The runtime host's Runtime API, routed as ``iii flight-data`` routes it."""

    env = environment(args)
    port = env.get("III_RUNTIME_API_PORT", "8765")
    explicit = getattr(args, "runtime_host", None)
    if explicit or flight_data.remote(args):
        return RuntimeApiClient(base_url=f"http://{flight_data.api_address(args)}:{port}", timeout_seconds=timeout)
    return RuntimeApiClient(
        base_url=env.get("III_RUNTIME_API_URL") or f"http://127.0.0.1:{port}", timeout_seconds=timeout
    )


def where(args: argparse.Namespace) -> str:
    if getattr(args, "runtime_host", None) or flight_data.remote(args):
        return flight_data.host(args)
    return "this computer"


def _http_status(error: RuntimeApiError) -> int | None:
    text = str(error)
    marker = "HTTP "
    if marker not in text:
        return None
    digits = text.split(marker, 1)[1][:3]
    return int(digits) if digits.isdigit() else None


def _content(text: str, digest: str | None, label: str) -> str:
    if digest is None or hashlib.sha256(text.encode("utf-8")).hexdigest() != digest:
        raise ConfigReadError(f"{label} does not match its SHA-256; nothing was used")
    return text


@dataclass
class ProfileRead:
    """A profile's parameters on the runtime host."""

    profile: str
    source: str
    values: dict[str, Any]
    active_set: str | None
    default_set: str | None
    sets: list[str]
    # None when unknown (the configuration server does not run the profile).
    pending: dict[str, Any] | None
    boot_only: dict[str, str]
    running_profile: str | None
    note: str | None = None
    status: dict[str, Any] = field(default_factory=dict)

    def snapshots(self) -> list[str]:
        return [item for item in self.sets if item.startswith("snapshots/")]


class Runtime:
    """The runtime host's configuration, read once per command."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.where = where(args)
        selection = getattr(args, "_iii_host_selection", None)
        # The host and where it came from (--host or the stored host), for errors.
        self.described = (
            selection.describe()
            if selection is not None and selection.host is not None
            else f"{self.where} (no --host and no stored host)"
        )
        self._client: RuntimeApiClient | None = None
        self._state: dict[str, Any] | None = None
        self._state_problem: str | None = None
        self._state_read = False

    @property
    def api(self) -> RuntimeApiClient:
        if self._client is None:
            self._client = client(self.args)
        return self._client

    def server(self) -> tuple[dict[str, Any] | None, str | None]:
        """The configuration server's manifest and status, or why it cannot be used."""

        if not self._state_read:
            self._state_read = True
            try:
                state = self.api.configuration_state()
                self._state = state.get("manifest") if isinstance(state, dict) else None
                if not isinstance(self._state, dict):
                    self._state_problem = "the Runtime API returned no configuration manifest"
                    self._state = None
            except RuntimeApiError as exc:
                code = _http_status(exc)
                if code is None:
                    raise ConfigReadError(f"the runtime host {self.described} cannot be reached: {exc}") from None
                self._state_problem = (
                    "the configuration server is not running (III is shut down, or the server is "
                    "starting or restarting)"
                    if code == 503
                    else str(exc)
                )
        return self._state, self._state_problem

    def running_profile(self) -> str | None:
        manifest, _ = self.server()
        if manifest is None:
            return None
        return (manifest.get("status") or {}).get("tuning_runtime_profile")

    def living(self, profile: str | None, reference: str | None = None) -> dict[str, Any]:
        try:
            living = self.api.configuration_living_set(profile, reference)
        except RuntimeApiError as exc:
            code = _http_status(exc)
            if code == 404 and "has no parameter set" not in str(exc):
                raise ConfigReadError(
                    f"the Runtime API on {self.where} cannot read living sets from disk yet; "
                    "deploy this workspace to it (iii deploy dev --build)"
                ) from None
            if code is None:
                raise ConfigReadError(f"the runtime host {self.described} cannot be reached: {exc}") from None
            raise ConfigReadError(f"{profile or 'the host'}: {exc}") from None
        if living.get("exists") and living.get("content") is not None:
            _content(living["content"], living.get("content_sha256"), f"{living.get('runtime_profile')} set {living.get('reference')}")
        return living

    def default_profile(self) -> str:
        """The profile when none is named: the one provisioned on the host, else what it runs."""

        args, env = self.args, environment(self.args)
        # The running profile is the one the host's configuration server runs,
        # which is the profile provisioned on it; with III shut down, the
        # Runtime API reports the provisioned one (host_profile).
        chosen = getattr(args, "profile", None) or self.running_profile()
        if not chosen:
            try:
                chosen = self.living(None).get("host_profile")
            except ConfigReadError:
                chosen = None
        if not chosen and not getattr(args, "runtime_host", None):
            # This computer's own runtime (on the Pi itself or in the devcontainer).
            chosen = env.get("III_SYSTEM_PROFILE")
        if chosen not in PROFILES:
            raise ConfigReadError(
                f"the runtime host {self.described} reports no runtime profile; name one "
                "with --profile sim|hil|real|opti_track"
            )
        return str(chosen)

    def read(self, profile: str, local_schema: Mapping[str, Mapping[str, Any]]) -> ProfileRead:
        """The profile's values: live from its configuration server, else its living set."""

        manifest, problem = self.server()
        running = self.running_profile()
        if manifest is not None and running == profile:
            status = dict(manifest.get("status") or {})
            pending = dict(status.get("pending_boot_values") or {})
            values: dict[str, Any] = {}
            restart: dict[str, str] = {}
            for node in manifest.get("nodes") or []:
                for grp in node.get("groups") or []:
                    for parameter in grp.get("parameters") or []:
                        name = parameter["name"]
                        # A boot-only value applied but not yet booted is the
                        # one the next start uses.
                        values[name] = pending.get(name, parameter.get("current_value"))
                        if parameter.get("restart_required", "none") != "none":
                            restart[name] = parameter["restart_required"]
            return ProfileRead(
                profile=profile,
                source=SERVER,
                values=values,
                active_set=status.get("loaded_snapshot_id"),
                default_set=status.get("default_snapshot_id"),
                sets=sorted(item["snapshot_id"] for item in manifest.get("available_snapshots") or []),
                pending=pending,
                boot_only=restart,
                running_profile=running,
                status=status,
            )
        living = self.living(profile)
        if not living.get("exists"):
            raise ConfigReadError(
                f"{profile} has no living parameter set on {self.where} yet (it has never been started)"
            )
        values = set_values(living["content"], f"{profile} living set {living['reference']}")
        why = (
            f"the configuration server runs {running}" if running else (problem or "the configuration server cannot be used")
        )
        return ProfileRead(
            profile=profile,
            source=LIVING,
            values=values,
            active_set=living.get("active_set"),
            default_set=living.get("default_set") or DEFAULT_SET,
            sets=list(living.get("sets") or []),
            pending=None,
            boot_only={
                name: kind for name in values if (kind := boot_only(local_schema.get(name)))
            },
            running_profile=running,
            note=f"Read {profile}'s living set {living.get('active_set')} from {self.where}'s disk: {why}.",
        )

    def snapshot(self, profile: str, snapshot_id: str) -> tuple[str, str]:
        """A set of the profile on the runtime host: its text and SHA-256 (checked)."""

        if self.running_profile() == profile:
            try:
                download = self.api.configuration_snapshot_download(snapshot_id)
            except RuntimeApiError as exc:
                raise ConfigReadError(f"{profile} snapshot {snapshot_id}: {exc}") from None
            text = _content(str(download.get("content", "")), download.get("content_sha256"), f"snapshot {snapshot_id}")
            return text, str(download["content_sha256"])
        living = self.living(profile, snapshot_id)
        return str(living["content"]), str(living["content_sha256"])

    def journal(self, profile: str) -> list[dict[str, Any]]:
        """Every entry of the profile's current tuning session (its configuration server only)."""

        manifest, problem = self.server()
        running = self.running_profile()
        if manifest is None or running != profile:
            raise ConfigReadError(
                f"the journal is read from the configuration server running {profile}; "
                + (f"it runs {running}" if running else (problem or "it cannot be used"))
            )
        entries: list[dict[str, Any]] = []
        after = 0
        session_id = None
        while True:
            try:
                batch = self.api.configuration_journal(
                    expected_profile=profile, session_id=session_id, after_sequence=after, limit=250
                )
            except RuntimeApiError as exc:
                raise ConfigReadError(f"the {profile} journal cannot be read: {exc}") from None
            session = batch.get("session") or {}
            session_id = session.get("session_id")
            entries.extend(batch.get("entries") or [])
            after = int(batch.get("through_sequence") or after)
            if batch.get("complete", True) or not batch.get("entries") or session_id is None:
                return entries


def changes(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The committed parameter changes of journal entries, oldest first."""

    result: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("kind") not in {"committed", "recovered-commit"}:
            continue
        plan = (entry.get("body") or {}).get("plan") or {}
        previous = dict(plan.get("previous_persisted_values") or {})
        previous_active = dict(plan.get("previous_active_values") or {})
        for edit in plan.get("edits") or []:
            name = edit.get("name")
            result.append(
                {
                    "name": name,
                    "value": edit.get("value"),
                    "previous": previous.get(name, previous_active.get(name)),
                    "timestamp": entry.get("timestamp"),
                    "operator": plan.get("operator_id"),
                    "revision": entry.get("revision"),
                    "restart_required": edit.get("restart_required", "none"),
                }
            )
    return result


def last_changed(entries: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """When each parameter last changed, from the journal."""

    return {item["name"]: str(item["timestamp"]) for item in changes(entries)}


def differences(
    values: Mapping[str, Any],
    against: Mapping[str, Any],
    names: Iterable[str],
) -> list[str]:
    return [
        name
        for name in sorted(set(names))
        if name not in values or name not in against or not _same(values[name], against[name])
    ]
