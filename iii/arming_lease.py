"""A lease hold at III's arming authority for an operation the CLI runs (arming audit D4).

``iii deploy dev``, ``iii deploy missions`` and ``iii host provision`` take
it right after their vehicle gate passes and renew it before every later
stage, so arming stays held while the Pi is half-synchronized; the restart of
the system daemon and the Runtime API ends it together with the arming
authority (nothing holds arming while III is down, D5). ``iii config sync``
takes it around its file write. The Runtime API's ``POST /cli/arming/hold``
places it (an operation hold of its own, ``runtime_api/cli/<name>/<n>``),
and it ends at its lease if the CLI dies (D7).

A hold that cannot be placed never stops the operation (the vehicle gate has
already decided; III may be shut down), but it is never silent either:
``note()`` says what happened and the command reports it.
"""

from __future__ import annotations

import os
from typing import Any, Callable

from .runtime_api_client import RuntimeApiClient, RuntimeApiError

DEPLOY_LEASE_S = 300.0


def lease_client(api_host: str) -> RuntimeApiClient:
    """The Pi's Runtime API, as the vehicle gate reads it."""
    port = os.environ.get("III_RUNTIME_API_PORT", "8765")
    return RuntimeApiClient(base_url=f"http://{api_host}:{port}", timeout_seconds=8.0)


def for_host(api_host: str, *, name: str, reason: str, lease_s: float = DEPLOY_LEASE_S) -> "ArmingLease":
    """A lease at ``api_host``'s Runtime API (looked up at each call, so tests can replace it)."""
    return ArmingLease(lambda: lease_client(api_host), name=name, reason=reason, lease_s=lease_s)


class ArmingLease:
    def __init__(self, client: Callable[[], Any], *, name: str, reason: str, lease_s: float = DEPLOY_LEASE_S):
        self._client = client
        self.name = name
        self.reason = reason
        self.lease_s = lease_s
        self.owner: str | None = None
        self.held = False
        self.authority: bool | None = None
        self.detail = "not asked"

    def _ask(self, **body: Any) -> dict[str, Any] | None:
        try:
            return self._client().arming_hold(**body)
        except RuntimeApiError as exc:
            self.held = False
            self.detail = (
                "the Runtime API has no arming hold (an older runtime); arming is not held"
                if "HTTP 404" in str(exc)
                else f"the Runtime API could not be asked ({exc}); arming is not held"
            )
            return None
        except Exception as exc:  # noqa: BLE001 - a hold never stops the operation
            self.held = False
            self.detail = f"the arming hold failed ({exc}); arming is not held"
            return None

    def _note_reply(self, reply: dict[str, Any] | None) -> None:
        if reply is None:
            return
        self.authority = reply.get("authority")
        self.held = bool(reply.get("held"))
        self.owner = reply.get("owner") if self.held else None
        if self.held:
            self.detail = f"arming held at the arming authority ({self.owner})"
        elif self.authority is False:
            self.detail = (
                f"no arming authority answers ({reply.get('detail') or 'III shut down'}), so arming is not "
                "held; nothing holds arming while III is down"
            )
        else:
            self.detail = str(reply.get("detail") or "arming is not held")

    def take(self, reason: str | None = None) -> "ArmingLease":
        """Place the hold, or renew it with this stage's reason."""
        if reason:
            self.reason = reason
        self._note_reply(self._ask(hold=True, name=self.name, reason=self.reason, lease_s=self.lease_s,
                                   owner=self.owner))
        return self

    renew = take

    def release(self) -> None:
        if self.owner is None:
            return
        owner, self.owner = self.owner, None
        self.held = False
        if self._ask(hold=False, owner=owner) is not None:
            self.detail = "released"

    def forget(self) -> None:
        """The restart began: the hold ends with the Runtime API and the authority."""
        if self.owner is not None:
            self.detail = "held until the restart of the system daemon and the Runtime API ended it"
        self.owner = None
        self.held = False

    def note(self) -> dict[str, Any]:
        return {"authority": self.authority, "held": self.held, "owner": self.owner, "detail": self.detail}


ARMING_HOLD_FINDING = "III_ARMING_HOLD"


def findings(note: dict[str, Any] | None) -> tuple[Any, ...]:
    """A warning when arming was not held (the payload's ``arming_hold`` always says what happened)."""
    from .result import Finding

    if not note or note.get("held") or note.get("owner") or "ended it" in str(note.get("detail", "")):
        return ()
    return (Finding(ARMING_HOLD_FINDING, f"arming hold: {note.get('detail')}", severity="warning"),)
