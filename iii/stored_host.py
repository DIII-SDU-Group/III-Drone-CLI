"""This computer's stored default host (``iii host set|show|clear``).

Every command that reaches a runtime host (the Pi) takes it from, in order:

1. ``--host`` on the command line, for that command only;
2. the host stored on this computer with ``iii host set <host>``, which
   ``iii host provision`` also stores for the host it provisioned;
3. nothing: runtime commands then act on the local runtime (this checkout's
   SIM devcontainer), and commands that need a Pi refuse and say so.

The stored host lives in ``$XDG_CONFIG_HOME/iii/host.json`` (by default
``~/.config/iii/host.json``) and changes only through ``iii host set``,
``iii host clear`` and a successful ``iii host provision``. It is never read
by a command routed from a ground computer to the runtime host, which acts on
its own runtime.

The host's profile (sim, hil, real, opti_track) is not stored here: it is the
profile provisioned on the host itself (``III_SYSTEM_PROFILE`` in its
``/etc/iii/runtime.env``), read where a command needs it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import argparse
import tempfile
from typing import Any, Mapping, Sequence

from .result import NESTED_OUTPUT_ENV, CommandResult, Finding, NextAction, Outcome


SCHEMA = "iii.stored-host/v1"
FILE_NAME = "host.json"
SOURCE_OPTION = "--host"
SOURCE_STORED = "stored"
SOURCE_NONE = "none"
HOST_SOURCE = "III_HOST_SOURCE"
HOST_NOT_SET = "III_HOST_NOT_SET"


class StoredHostError(ValueError):
    """A host that cannot be stored or a stored host file that cannot be read."""


def _default_config_home() -> Path:
    return Path.home() / ".config"


def path(environment: Mapping[str, str] | None = None) -> Path:
    """Where this computer stores its default host."""

    env = os.environ if environment is None else environment
    explicit = env.get("III_STORED_HOST_FILE")
    if explicit:
        return Path(explicit).expanduser()
    xdg = env.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "iii" / FILE_NAME
    home = env.get("HOME")
    base = Path(home).expanduser() / ".config" if home else _default_config_home()
    return base / "iii" / FILE_NAME


def shown_path(file: Path) -> str:
    try:
        return "~/" + str(file.relative_to(Path.home()))
    except ValueError:
        return str(file)


def validate(host: str) -> str:
    """A hostname or IPv4 address, as ``--host`` accepts it."""

    value = (host or "").strip()
    if not value or not value[0].isalnum() or not all(
        character.isascii() and (character.isalnum() or character in ".-")
        for character in value
    ):
        raise StoredHostError(
            f"{host!r} is not a hostname or IPv4 address (letters, digits, '.' and '-' only)."
        )
    return value


@dataclass(frozen=True)
class StoredHost:
    host: str
    set_by: str
    set_at: str
    file: Path

    def as_dict(self) -> dict[str, Any]:
        return {"host": self.host, "set_by": self.set_by, "set_at": self.set_at, "file": str(self.file)}


def read(environment: Mapping[str, str] | None = None) -> StoredHost | None:
    """The stored host, or None when none is stored.

    A file that exists but cannot be used is an error, never silently "no host".
    """

    file = path(environment)
    try:
        text = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StoredHostError(f"the stored host file {file} cannot be read: {exc}") from exc
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise StoredHostError(
            f"the stored host file {file} is not valid JSON ({exc}); run 'iii host set <host>' "
            "or 'iii host clear'."
        ) from exc
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        raise StoredHostError(
            f"the stored host file {file} has an unknown format; run 'iii host set <host>' "
            "or 'iii host clear'."
        )
    try:
        host = validate(str(value.get("host") or ""))
    except StoredHostError as exc:
        raise StoredHostError(f"the stored host file {file} holds an invalid host: {exc}") from exc
    return StoredHost(host, str(value.get("set_by") or "unknown"), str(value.get("set_at") or ""), file)


def write(
    host: str, *, set_by: str, environment: Mapping[str, str] | None = None
) -> tuple[StoredHost, StoredHost | None]:
    """Store ``host``; return it and the host it replaced (None when there was none)."""

    host = validate(host)
    file = path(environment)
    try:
        previous = read(environment)
    except StoredHostError:
        previous = None
    stored = StoredHost(host, set_by, datetime.now(timezone.utc).isoformat(timespec="seconds"), file)
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=file.parent, prefix=".host-", suffix=".tmp", delete=False
        ) as handle:
            json.dump(
                {"schema": SCHEMA, "host": host, "set_by": set_by, "set_at": stored.set_at},
                handle,
                indent=2,
                sort_keys=True,
            )
            handle.write("\n")
        os.replace(handle.name, file)
    except OSError as exc:
        raise StoredHostError(f"the stored host file {file} cannot be written: {exc}") from exc
    return stored, previous


def clear(environment: Mapping[str, str] | None = None) -> StoredHost | None:
    """Remove the stored host; return the one removed (None when none was stored)."""

    file = path(environment)
    try:
        previous = read(environment)
    except StoredHostError:
        previous = None
    try:
        file.unlink()
    except FileNotFoundError:
        return previous
    except OSError as exc:
        raise StoredHostError(f"the stored host file {file} cannot be removed: {exc}") from exc
    return previous


@dataclass(frozen=True)
class HostSelection:
    """The host a command acts on and where it came from."""

    host: str | None
    source: str  # SOURCE_OPTION, SOURCE_STORED or SOURCE_NONE
    file: Path | None = None

    @property
    def origin(self) -> str:
        """Where the host came from, in a few words."""

        if self.source == SOURCE_OPTION:
            return "from --host"
        if self.source == SOURCE_STORED:
            return "stored host"
        return "no --host and no stored host"

    def describe(self) -> str:
        """The host and where it came from, for messages."""

        if self.host is None:
            return "no host is set (no --host and no stored host)"
        if self.source == SOURCE_STORED and self.file is not None:
            return f"{self.host} (stored host, {shown_path(self.file)})"
        return f"{self.host} ({self.origin})"

    def as_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "source": self.source,
            "file": None if self.file is None else str(self.file),
        }


def nested(environment: Mapping[str, str]) -> bool:
    """A command routed here from a ground computer acts on this host's own runtime."""

    return environment.get(NESTED_OUTPUT_ENV) == "1"


def select(explicit: str | None, environment: Mapping[str, str]) -> HostSelection:
    """``--host`` first, else the stored host, else none.

    Raises :class:`StoredHostError` when ``--host`` is malformed or the stored
    host file exists but cannot be used.
    """

    if explicit:
        return HostSelection(validate(explicit), SOURCE_OPTION)
    if nested(environment):
        return HostSelection(None, SOURCE_NONE)
    stored = read(environment)
    if stored is not None:
        return HostSelection(stored.host, SOURCE_STORED, stored.file)
    return HostSelection(None, SOURCE_NONE, path(environment))


HOST_OPTION_HELP = (
    "the Pi's hostname or IPv4 address for this command only (default: this "
    "computer's stored host, 'iii host set'; iii-wired.local or 10.42.0.15 name "
    "it on the workstation USB Ethernet cable)"
)


def add_host_option(
    parser: argparse.ArgumentParser, help: str = HOST_OPTION_HELP, *, required: bool = True
) -> None:
    """``--host`` for a command that acts on a Pi; it defaults to the stored host.

    ``required``: the command refuses when no host is set; otherwise it runs
    with ``args.host`` None (for example over a USB link instead of the Pi).
    """

    parser.add_argument("--host", default=None, help=help)
    parser.set_defaults(_iii_needs_host="required" if required else "optional")


def not_set_result(path: Sequence[str], selection: HostSelection) -> CommandResult:
    command = "iii " + " ".join(path)
    return CommandResult(
        command=command,
        outcome=Outcome.REJECTED,
        summary=f"{command} needs a host, and none is set.",
        code=HOST_NOT_SET,
        findings=(
            Finding(
                HOST_NOT_SET,
                f"{command} acts on a Pi, and {selection.describe()}: store the Pi's "
                "host on this computer with 'iii host set <host>' (iii host provision "
                "stores the host it provisions), or pass --host <host> for this command."
                + (f" The stored host file is {selection.file}." if selection.file else ""),
                field="host",
            ),
        ),
        next_actions=(
            NextAction(("iii", "host", "set", "--help"), "Store the Pi's host for every command."),
            NextAction(("iii", *path, "--help"), "Review the command's --host option."),
        ),
    )
