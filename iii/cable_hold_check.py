"""The cable hold before a Pi service stop or restart (runs on the runtime host).

``iii system daemon stop|restart`` restarts the system daemon, and with it
every III node (the gripper node among them); ``iii api stop|restart`` the
Runtime API. Neither goes through the daemon's own command gate, so both read
the daemon's cable hold (Supervision's ``cable_hold`` rule, ``cable_hold`` in
its ``runtime_status``) first and are refused while the aircraft may hang on
the cable. ``--force`` does not exist for them and nothing overrides it.

- the daemon is not running (no socket, or nobody answers on it): allowed,
  there is nothing to read and nothing of III runs;
- the daemon reports the hold: refused (``III_CABLE_HOLD``);
- the daemon answers but cannot report the hold (an older daemon, its ROS
  inputs down, no answer in time): refused on real and opti_track
  (``III_CABLE_HOLD_UNREADABLE``), allowed on the virtual sim and hil.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any, Callable, Mapping

CABLE_HOLD = "III_CABLE_HOLD"
CABLE_HOLD_UNREADABLE = "III_CABLE_HOLD_UNREADABLE"
VIRTUAL_PROFILES = frozenset({"sim", "hil"})


@dataclass(frozen=True)
class HoldCheck:
    allowed: bool
    code: str | None = None
    message: str | None = None
    cable_hold: Mapping[str, Any] | None = None


def _daemon_client() -> Any:
    from .system_client import DaemonClient

    return DaemonClient()


def check(
    action: str,
    *,
    profile: str | None = None,
    client_factory: Callable[[], Any] | None = None,
) -> HoldCheck:
    """Whether ``action`` (e.g. "restart the system daemon") may run now."""

    profile = (profile if profile is not None else os.environ.get("III_SYSTEM_PROFILE", "")).strip().lower()
    try:
        client = (client_factory or _daemon_client)()
    except Exception as exc:
        return _unreadable(action, profile, f"the system daemon client is unavailable here: {exc}")
    socket_path = getattr(client, "socket_path", None)
    if socket_path is not None and not os.path.exists(str(socket_path)):
        return HoldCheck(True)
    try:
        status = client.runtime_status()
    except (ConnectionRefusedError, FileNotFoundError):
        # A socket left behind by a daemon that is gone.
        return HoldCheck(True)
    except Exception as exc:
        return _unreadable(action, profile, f"the system daemon did not report the cable hold: {exc}")
    hold = status.get("cable_hold") if isinstance(status, Mapping) else None
    if not isinstance(hold, Mapping):
        return _unreadable(action, profile, "the system daemon does not report the cable hold (an older daemon)")
    reason = hold.get("reason")
    if hold.get("held") is True or (isinstance(reason, str) and reason.strip()):
        resolve = hold.get("resolve")
        message = (f"Refused to {action}. {reason or 'Cable hold'}"
                   + (f". To resolve: {resolve}" if isinstance(resolve, str) and resolve else ""))
        return HoldCheck(False, CABLE_HOLD, message, hold)
    if hold.get("available") is False:
        return _unreadable(action, profile,
                           f"the system daemon cannot read the cable hold: {hold.get('error') or 'inputs down'}", hold)
    return HoldCheck(True, cable_hold=hold)


def _unreadable(action: str, profile: str, detail: str, hold: Mapping[str, Any] | None = None) -> HoldCheck:
    if profile in VIRTUAL_PROFILES:
        return HoldCheck(True, cable_hold=hold)
    return HoldCheck(
        False,
        CABLE_HOLD_UNREADABLE,
        f"Refused to {action}: {detail}, so the aircraft may be hanging on the cable unseen; nothing that "
        "restarts onboard software runs until the hold can be read. Check the system daemon "
        "('iii system daemon status', 'iii system status').",
        hold,
    )
