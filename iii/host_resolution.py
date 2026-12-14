"""Resolve the aircraft's ``.local`` name, falling back to its last known address.

mDNS does not always answer right after the Pi boots: the lab access point has
been seen dropping multicast toward the ground computer while the Pi itself was
reachable. Every successful resolution of a ``.local`` name is therefore
remembered in a local record, and when the name does not resolve after a short
retry, commands use the remembered address instead and print one note saying so.

SSH host-key checking stays strict: SSH connects to the remembered address with
``HostKeyAlias=<the .local name>``, so the address must present the key already
known for that name. Names that are not ``.local`` (plain hostnames, IP
addresses) are left to SSH and the operating system unchanged.

The Pi answers to two names. ``iii.local`` is Avahi's host name on every
interface the Pi has; it is never a default: commands take the host from
``--host`` or the stored host (``iii host set``, :mod:`iii.stored_host`). On the
workstation USB Ethernet cable it also publishes ``iii-wired.local``
(:data:`WIRED_HOST`) with that link's one address, ``10.42.0.15``: pass
``--host iii-wired.local`` to make a command take the cable, for example while
the Pi is also on Wi-Fi. It is resolved and remembered like any other
``.local`` name; SSH knows the Pi's host key under each name separately.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Sequence, TextIO
from urllib.parse import urlsplit, urlunsplit


WIRED_HOST = "iii-wired.local"
RECORD_SCHEMA = "iii.host-addresses/v1"
RESOLVE_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 1.5
LOOKUP_TIMEOUT_SECONDS = 4.0
HOST_UNRESOLVED = "III_HOST_UNRESOLVED"


class HostResolutionError(RuntimeError):
    """A ``.local`` name did not resolve and no address is remembered for it."""

    code = HOST_UNRESOLVED

    def __init__(self, host: str):
        self.host = host
        super().__init__(
            f"{host} did not resolve (mDNS) and this computer has no last known "
            f"address for it. Retry once the Pi has finished booting (for example "
            f"'iii host inspect --host {host}'; a successful lookup is remembered), "
            "or pass the Pi's IPv4 address with --host <address> (on the workstation "
            f"USB Ethernet cable: --host {WIRED_HOST} or 10.42.0.15)."
        )


@dataclass(frozen=True)
class ResolvedHost:
    """How to reach ``host``: by its name, or by a remembered address."""

    host: str
    fallback_address: str | None = None
    addresses: tuple[str, ...] = ()

    @property
    def address(self) -> str:
        """Where to connect: the remembered address on fallback, else the name."""

        return self.fallback_address or self.host

    def ssh_options(self) -> list[str]:
        """SSH options that connect to the fallback address under the name's host key."""

        if self.fallback_address is None:
            return []
        return [
            "-o",
            f"HostName={self.fallback_address}",
            "-o",
            f"HostKeyAlias={self.host}",
        ]


def is_mdns_name(host: str) -> bool:
    return host.rstrip(".").lower().endswith(".local")


def _canonical(host: str) -> str:
    return host.rstrip(".").lower()


def record_path(environment: Mapping[str, str] | None = None) -> Path:
    """The local record of last known addresses (see docs/local-record-registry.md)."""

    env = os.environ if environment is None else environment
    explicit = env.get("III_HOST_ADDRESS_RECORD")
    if explicit:
        return Path(explicit).expanduser()
    registry = env.get("III_REGISTRY_ROOT")
    if registry:
        return Path(registry).expanduser() / "host-addresses.json"
    xdg_state = env.get("XDG_STATE_HOME")
    base = Path(xdg_state).expanduser() if xdg_state else Path.home() / ".local" / "state"
    return base / "iii" / "host-addresses.json"


def _read_record(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    hosts = value.get("hosts") if isinstance(value, dict) else None
    return hosts if isinstance(hosts, dict) else {}


def remembered_address(host: str, *, path: Path | None = None) -> str | None:
    entry = _read_record(path or record_path()).get(_canonical(host))
    address = entry.get("address") if isinstance(entry, dict) else None
    try:
        return str(ipaddress.ip_address(address)) if isinstance(address, str) else None
    except ValueError:
        return None


def remember(host: str, address: str, *, path: Path | None = None) -> None:
    """Record the address a ``.local`` name resolved to; never fails the command."""

    if not is_mdns_name(host):
        return
    target = path or record_path()
    try:
        hosts = _read_record(target)
        current = hosts.get(_canonical(host))
        if isinstance(current, dict) and current.get("address") == address:
            return
        hosts[_canonical(host)] = {
            "address": address,
            "resolved_at": datetime.now(timezone.utc).isoformat(),
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=target.parent, prefix=".host-addresses-",
            suffix=".tmp", delete=False,
        ) as handle:
            json.dump({"schema": RECORD_SCHEMA, "hosts": hosts}, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(handle.name, target)
    except OSError:
        return


def _getaddrinfo(host: str) -> list[str]:
    return list(dict.fromkeys(
        item[4][0]
        for item in socket.getaddrinfo(host, 22, socket.AF_INET, socket.SOCK_STREAM)
    ))


def lookup_ipv4(host: str, *, timeout: float = LOOKUP_TIMEOUT_SECONDS) -> list[str]:
    """IPv4 addresses of ``host``, bounded in time; [] when it does not resolve."""

    outcome: list[list[str]] = []

    def run() -> None:
        try:
            outcome.append(_getaddrinfo(host))
        except (OSError, UnicodeError):
            outcome.append([])

    # getaddrinfo cannot be cancelled; a daemon thread bounds the wait.
    worker = threading.Thread(target=run, name=f"resolve-{host}", daemon=True)
    worker.start()
    worker.join(timeout)
    return outcome[0] if outcome else []


# Resolutions made by this process: one lookup and at most one note per name.
_resolved: dict[str, ResolvedHost] = {}
_lookup: Callable[[str], list[str]] = lookup_ipv4
_sleep: Callable[[float], None] = time.sleep


def reset() -> None:
    _resolved.clear()


def resolve(host: str, *, note: TextIO | None = None) -> ResolvedHost:
    """Resolve a ``.local`` name, remembering it, or fall back to its last known address.

    Raises :class:`HostResolutionError` when the name does not resolve and no
    address is remembered. Other names are returned unchanged without a lookup.
    """

    if not host or not is_mdns_name(host):
        return ResolvedHost(host)
    key = _canonical(host)
    cached = _resolved.get(key)
    if cached is not None:
        return cached
    addresses: list[str] = []
    for attempt in range(RESOLVE_ATTEMPTS):
        if attempt:
            _sleep(RETRY_DELAY_SECONDS)
        addresses = _lookup(host)
        if addresses:
            break
    if addresses:
        remember(host, addresses[0])
        resolved = ResolvedHost(host, addresses=tuple(addresses))
    else:
        address = remembered_address(host)
        if address is None:
            raise HostResolutionError(host)
        resolved = ResolvedHost(host, address)
        stream = sys.stderr if note is None else note
        stream.write(
            f"Note: {host} did not resolve; using {address}, its last known address.\n"
        )
        stream.flush()
    _resolved[key] = resolved
    return resolved


def ssh_options(host: str) -> list[str]:
    """Extra SSH options for ``host`` (empty unless a remembered address is used)."""

    return resolve(host).ssh_options()


def ssh_options_for_target(target: str) -> list[str]:
    """``ssh_options`` for a ``user@host`` SSH destination."""

    return ssh_options(target.rsplit("@", 1)[-1])


def with_ssh_options(options: Sequence[str], host: str) -> list[str]:
    """Prepend the fallback options unless ``options`` already choose a HostName."""

    if any(str(option).startswith("HostName=") for option in options):
        return list(options)
    return [*ssh_options(host), *options]


def connect_address(host: str) -> str:
    """The name, or its remembered address when the name does not resolve (HTTP)."""

    return resolve(host).address


def http_url(url: str) -> str:
    """Replace an unresolvable ``.local`` host in ``url`` with its last known address."""

    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return url
    if not host or not is_mdns_name(host):
        return url
    address = connect_address(host)
    if address == host:
        return url
    netloc = address if parts.port is None else f"{address}:{parts.port}"
    if parts.username or parts.password:
        netloc = parts.netloc.rsplit("@", 1)[0] + "@" + netloc
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
