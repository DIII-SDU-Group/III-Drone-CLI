"""The ground-control GUI's aircraft pin (``~/.config/iii-ground-control.env``).

The GUI accepts only the aircraft whose runtime identity matches
``III_GC_EXPECTED_PROFILE``, ``III_GC_EXPECTED_RUNTIME_ID`` and
``III_GC_EXPECTED_SYSTEM_ID`` in that file (the launcher sources it; the GC
proxy enforces it). Re-provisioning the Pi with another profile changes its
live profile, so:

- ``iii host provision`` moves the profile pin along for the same aircraft
  (:func:`update_profile`), and
- ``iii gc start|restart|status`` compare the pin with the aircraft's live
  identity (:func:`check_live_identity`) and name the fix.

Neither ever creates the file, changes the pinned runtime or system id, or
loosens the GUI's identity check.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any, Mapping

from . import host_resolution, stored_host
from .result import Finding
from .runtime_api_client import RuntimeApiClient

PIN_FILE_ENV = "III_GC_ENV_FILE"
PROFILE_KEY = "III_GC_EXPECTED_PROFILE"
RUNTIME_ID_KEY = "III_GC_EXPECTED_RUNTIME_ID"
SYSTEM_ID_KEY = "III_GC_EXPECTED_SYSTEM_ID"
# Pi runtime profiles (`iii host provision --profile`); a pin to anything else
# (sim, or none) is not an aircraft pin and is left alone.
AIRCRAFT_PROFILES = ("real", "opti_track", "hil")
PIN_UPDATED = "III_GC_PIN_UPDATED"
PIN_MISMATCH = "III_GC_PIN_MISMATCH"
PIN_UNCHECKED = "III_GC_PIN_UNCHECKED"
# A quick look only: the GUI commands must not wait long for an absent aircraft.
IDENTITY_TIMEOUT_SECONDS = 2.0
LOOKUP_TIMEOUT_SECONDS = 2.0

_ASSIGNMENT = re.compile(
    r"^(?P<lead>[ \t]*(?:export[ \t]+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>[^\r\n]*)"
)


def pin_file(environment: Mapping[str, str]) -> Path:
    """The pin file the launcher reads: ``III_GC_ENV_FILE`` or the default."""

    override = environment.get(PIN_FILE_ENV)
    if override:
        return Path(override).expanduser()
    home = Path(environment.get("HOME") or str(Path.home())).expanduser()
    return home / ".config" / "iii-ground-control.env"


def _value(raw: str) -> str:
    """The value of a shell/Compose ``KEY=value`` assignment (quotes and comment removed)."""

    raw = raw.strip()
    if len(raw) >= 2 and raw[0] in "'\"":
        end = raw.find(raw[0], 1)
        if end > 0:
            return raw[1:end]
    return re.split(r"[ \t]+#", raw, maxsplit=1)[0].strip()


def read_pin(path: Path) -> dict[str, str]:
    """Every ``KEY=value`` in the file; the last assignment of a key wins, as in bash."""

    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _ASSIGNMENT.match(line)
        if match:
            values[match["key"]] = _value(match["value"])
    return values


@dataclass(frozen=True)
class PinUpdate:
    # absent, unpinned, other_aircraft, unchanged, updated, would_update
    status: str
    path: Path
    previous: str | None = None
    profile: str | None = None

    @property
    def changed(self) -> bool:
        return self.status in {"updated", "would_update"}


def _write_atomically(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` in one rename, keeping its mode and owner."""

    original = path.stat()
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
        delete=False, newline="",
    )
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(handle.name, stat.S_IMODE(original.st_mode))
        try:
            os.chown(handle.name, original.st_uid, original.st_gid)
        except PermissionError:
            pass
        os.replace(handle.name, path)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise


def update_profile(
    path: Path, *, profile: str, runtime_id: str, system_id: str, dry_run: bool = False
) -> PinUpdate:
    """Pin ``profile`` for this aircraft, if the file pins the same aircraft to another one.

    Only the ``III_GC_EXPECTED_PROFILE`` assignment changes; every other line,
    the file's mode and its owner stay as they are. A missing file, a file
    without an aircraft profile pin, or a pin for another runtime or system id
    is left untouched.
    """

    if not path.is_file():
        return PinUpdate("absent", path)
    target = path.resolve()
    with target.open(encoding="utf-8", newline="") as handle:
        text = handle.read()  # line endings kept as they are
    pin = read_pin(target)
    previous = pin.get(PROFILE_KEY)
    if previous not in AIRCRAFT_PROFILES:
        return PinUpdate("unpinned", path, previous, profile)
    if pin.get(RUNTIME_ID_KEY) != runtime_id or pin.get(SYSTEM_ID_KEY) != system_id:
        return PinUpdate("other_aircraft", path, previous, profile)
    if previous == profile:
        return PinUpdate("unchanged", path, previous, profile)
    if dry_run:
        return PinUpdate("would_update", path, previous, profile)
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        match = _ASSIGNMENT.match(line)
        if not match or match["key"] != PROFILE_KEY:
            continue
        raw = match["value"]
        old = _value(raw)
        start = raw.find(old) if old else len(raw) - len(raw.lstrip())
        replaced = raw[:start] + profile + raw[start + len(old):]
        lines[index] = line[: match.start("value")] + replaced + line[match.end("value"):]
    _write_atomically(target, "".join(lines))
    return PinUpdate("updated", path, previous, profile)


def _identity_address(host: str) -> str | None:
    """Where to reach ``host`` quickly: its address now, else its last known one."""

    if not host_resolution.is_mdns_name(host):
        return host
    addresses = host_resolution.lookup_ipv4(host, timeout=LOOKUP_TIMEOUT_SECONDS)
    if addresses:
        return addresses[0]
    return host_resolution.remembered_address(host)


def _live_identity(host: str, port: str) -> dict[str, Any]:
    """The aircraft runtime's public ``/identity`` (the GC proxy reads the same)."""

    address = _identity_address(host)
    if address is None:
        raise host_resolution.HostResolutionError(host)
    if ":" in address:
        address = f"[{address}]"
    return RuntimeApiClient(
        base_url=f"http://{address}:{port}", timeout_seconds=IDENTITY_TIMEOUT_SECONDS
    ).identity()


def check_live_identity(environment: Mapping[str, str]) -> tuple[Finding, ...]:
    """Compare the GUI's aircraft pin with the aircraft's live identity.

    Returns a warning naming the exact fix when they differ, a note when the
    aircraft cannot be reached, and nothing without an aircraft pin.
    """

    path = pin_file(environment)
    try:
        pin = read_pin(path) if path.is_file() else {}
    except (OSError, UnicodeError):
        return ()
    profile = pin.get(PROFILE_KEY)
    if profile not in AIRCRAFT_PROFILES:
        return ()
    # The aircraft is this computer's stored host (iii host set); without one
    # there is no aircraft to compare with.
    try:
        stored = stored_host.read(environment)
    except stored_host.StoredHostError as exc:
        return (
            Finding(
                PIN_UNCHECKED,
                f"The GUI pin ({PROFILE_KEY}={profile} in {path}) was not compared with the "
                f"aircraft: {exc}",
                severity="info",
            ),
        )
    if stored is None:
        return (
            Finding(
                PIN_UNCHECKED,
                f"The GUI pin ({PROFILE_KEY}={profile} in {path}) was not compared with an "
                f"aircraft: no host is set on this computer ('iii host set <host>' stores the "
                f"aircraft's host, {stored_host.path(environment)}).",
                severity="info",
            ),
        )
    host = stored.host
    port = environment.get("III_RUNTIME_API_PORT") or "8765"
    try:
        identity = _live_identity(host, port)
    except Exception as exc:  # an absent aircraft must not fail a GUI command
        return (
            Finding(
                PIN_UNCHECKED,
                f"The GUI pin ({PROFILE_KEY}={profile} in {path}) was not compared with the "
                f"aircraft: its Runtime API at {host}:{port} did not answer ({exc}).",
                severity="info",
            ),
        )
    live = {
        PROFILE_KEY: identity.get("profile"),
        RUNTIME_ID_KEY: identity.get("runtime_id"),
        SYSTEM_ID_KEY: identity.get("host_label"),
    }
    differences = [
        (key, pin.get(key), value)
        for key, value in live.items()
        if pin.get(key) and value and pin.get(key) != value
    ]
    if not differences:
        return ()
    described = "; ".join(
        f"{key} is {pinned!r} but the aircraft reports {value!r}" for key, pinned, value in differences
    )
    edits = " and ".join(f"{key}={value}" for key, _, value in differences)
    message = (
        f"The GUI will refuse the aircraft at {host}: {described} (pinned in {path}). "
        f"If this is the intended aircraft, set {edits} in {path} and run 'iii gc restart'"
    )
    live_profile = live[PROFILE_KEY]
    # Provisioning moves only the profile pin, and only for the same aircraft.
    if [key for key, _, _ in differences] == [PROFILE_KEY] and live_profile in AIRCRAFT_PROFILES:
        message += (
            f", or rerun 'iii host provision --host {host} --profile {live_profile}' from this "
            "computer, which updates the profile pin"
        )
    return (Finding(PIN_MISMATCH, message + ".", severity="warning", field=PROFILE_KEY),)
