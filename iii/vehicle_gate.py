"""Vehicle-state and session-link gate for operations that restart the Pi's runtime services.

Provisioning and deployment (``iii host provision``, ``iii deploy dev``,
``iii deploy missions``) restart the system daemon and the Runtime API, which
stops a running aircraft system. They are therefore allowed only while the
aircraft is provably disarmed and landed, as the Runtime API requires for its
own lifecycle commands (iii_drone_runtime.api.safety), and only while the SSH
session to the Pi runs over a wired link:

- a Pi without a provisioned profile has no runtime to interrupt;
- the HIL profile flies the workstation's simulated PX4 without a propulsion
  battery, so neither rule applies to it;
- real, opti_track and an unknown profile need the Runtime API's live vehicle
  state and an Ethernet session.

The session link is decided on the Pi, in the same SSH round trip that reads
its profile: the client address of the session (``SSH_CONNECTION``) and
``ip -o route get <client>`` give the interface the Pi answers on. Ethernet is
a physical, non-wireless interface (an onboard or USB Ethernet adapter, or the
USB-gadget link); loopback (the CLI on the Pi itself) counts as wired. Wi-Fi,
cellular, tunnels, bridges and a route that cannot be read do not.

``--force`` overrides a session that is not Ethernet, a vehicle state that
cannot be read (flight controller unpowered, MAVLink link not set up, Runtime
API down), an unknown profile, an unreachable Pi and a PX4 log download. A
vehicle reported armed or in flight is never overridden.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import subprocess
from typing import Any, Mapping, Sequence

from . import host_resolution
from .host_clock import vehicle_refusal
from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiClient, RuntimeApiError

GATE_REJECTED = "III_VEHICLE_GATE_REJECTED"
GATE_FORCED = "III_VEHICLE_GATE_FORCED"
GATE_LINK = "III_VEHICLE_GATE_LINK"
VIRTUAL_PROFILES = frozenset({"hil"})
GATED_PROFILES = frozenset({"real", "opti_track"})
_RUNTIME_ENV = "/etc/iii/runtime.env"
_NEVER_OVERRIDABLE = frozenset({"vehicle is armed", "vehicle is in flight"})
# Link kinds a restart may run over without --force.
WIRED_KINDS = frozenset({"ethernet", "usb-gadget", "loopback"})
_GADGET_DRIVERS = frozenset({"g_ether", "g_multi", "usb_f_ecm", "usb_f_rndis", "usb_f_ncm", "usb_f_eem"})

# One SSH round trip: the profile and the facts about the session's link,
# as key=value lines. The Pi's own routing table decides the interface.
PI_QUERY = r"""printf 'profile=%s\n' "$(sed -n 's/^III_SYSTEM_PROFILE=//p' """ + _RUNTIME_ENV + r""" 2>/dev/null | head -n 1)"
client=${SSH_CONNECTION%% *}
printf 'client=%s\n' "$client"
route=$(ip -o route get "$client" 2>&1 | head -n 1)
printf 'route=%s\n' "$route"
dev=$(printf '%s\n' "$route" | sed -n 's/.* dev \([^ ]*\).*/\1/p')
printf 'dev=%s\n' "$dev"
n="/sys/class/net/$dev"
if [ -n "$dev" ] && [ -e "$n" ]; then
  printf 'present=1\ntype=%s\n' "$(cat "$n/type" 2>/dev/null)"
  if [ -e "$n/wireless" ] || [ -e "$n/phy80211" ]; then echo wireless=1; fi
  printf 'devtype=%s\n' "$(sed -n 's/^DEVTYPE=//p' "$n/uevent" 2>/dev/null)"
  if [ -e "$n/device" ]; then
    printf 'device=%s\n' "$(readlink -f "$n/device")"
    driver=$(readlink -f "$n/device/driver" 2>/dev/null)
    printf 'driver=%s\n' "${driver##*/}"
  fi
fi
"""


@dataclass(frozen=True)
class SessionLink:
    """The Pi-side interface an SSH session to the Pi runs over."""

    kind: str  # ethernet, usb-gadget, loopback, wireless, virtual or unknown
    interface: str | None
    detail: str
    client: str | None = None
    route: str | None = None

    @property
    def wired(self) -> bool:
        return self.kind in WIRED_KINDS

    def describe(self) -> str:
        if self.interface is None:
            return self.detail
        return f"{self.interface} ({self.detail})"

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "interface": self.interface,
            "detail": self.detail,
            "ethernet": self.wired,
            "client": self.client,
            "route": self.route,
        }


def classify_link(facts: Mapping[str, str]) -> SessionLink:
    """Classify the Pi's facts about a session (see PI_QUERY)."""

    client = facts.get("client") or None
    # ip -o folds the route's continuation lines into "\" separators.
    route = " ".join((facts.get("route") or "").replace("\\", " ").split()) or None
    dev = facts.get("dev") or None

    def link(kind: str, detail: str) -> SessionLink:
        return SessionLink(kind, dev, detail, client=client, route=route)

    if client in {"127.0.0.1", "::1"} or dev == "lo" or facts.get("type") == "772":
        return link("loopback", "loopback: the command runs on the Pi itself")
    if client is None:
        return link("unknown", "the Pi did not report the session's client address (SSH_CONNECTION)")
    if dev is None:
        return link("unknown", f"the Pi's route to {client} could not be read: {route or 'no output'}")
    if not facts.get("present"):
        return link("unknown", f"the Pi has no interface {dev} in /sys/class/net")
    devtype = facts.get("devtype") or ""
    if facts.get("wireless") or dev.startswith("wl") or devtype == "wlan":
        return link("wireless", "Wi-Fi")
    if dev.startswith("ww") or devtype == "wwan":
        return link("wireless", "cellular")
    device = facts.get("device") or ""
    driver = facts.get("driver") or ""
    if (
        devtype == "gadget"
        or device.rsplit("/", 1)[-1].startswith("gadget")
        or driver in _GADGET_DRIVERS
    ):
        return link("usb-gadget", "USB-gadget Ethernet")
    if facts.get("type") != "1":
        return link("virtual", f"not an Ethernet device (link type {facts.get('type') or 'unknown'})")
    if not device:
        return link("virtual", f"virtual {devtype or 'interface'}, not a physical Ethernet port")
    via = f", driver {driver}" if driver else ""
    if "/usb" in device:
        return link("ethernet", f"USB Ethernet adapter{via}")
    return link("ethernet", f"Ethernet{via}")


@dataclass(frozen=True)
class PiQuery:
    profile: str | None  # '' when never provisioned, None when SSH failed
    link: SessionLink | None
    error: str | None = None


def query_pi(target: str, *, ssh_options: Sequence[str] = ()) -> PiQuery:
    """The Pi's provisioned profile and the link of this SSH session, in one round trip."""

    try:
        completed = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                *ssh_options,
                target,
                PI_QUERY,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return PiQuery(None, None, str(exc))
    if completed.returncode != 0:
        detail = completed.stderr.strip().splitlines()
        return PiQuery(None, None, detail[-1] if detail else f"ssh exited {completed.returncode}")
    facts: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() not in facts:
            facts[key.strip()] = value.strip()
    return PiQuery(facts.get("profile", ""), classify_link(facts))


@dataclass(frozen=True)
class RestartGate:
    allowed: bool
    profile: str | None
    reason: str
    forced: bool = False
    link: SessionLink | None = None
    ethernet_required: bool = False
    # What blocks the restart (refused) or what --force overrode (forced).
    problems: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "provisioned_profile": self.profile,
            "reason": self.reason,
            "forced": self.forced,
            "ethernet_required": self.ethernet_required,
            "link": self.link.as_dict() if self.link is not None else None,
            "problems": list(self.problems),
        }


def link_problem(link: SessionLink | None) -> str:
    if link is None or link.kind == "unknown":
        detail = link.detail if link is not None else "the Pi was not queried"
        return f"the session to the Pi is not known to run over Ethernet: {detail}"
    return f"the session to the Pi runs over {link.describe()}, not Ethernet"


def _blocked(
    profile: str | None,
    problems: Sequence[str],
    force: bool,
    *,
    link: SessionLink | None = None,
    ethernet_required: bool = False,
) -> RestartGate:
    reason = "; ".join(problems)
    if force:
        return RestartGate(
            True, profile, f"{reason}; overridden by --force", forced=True, link=link,
            ethernet_required=ethernet_required, problems=tuple(problems),
        )
    return RestartGate(
        False, profile, reason, link=link, ethernet_required=ethernet_required,
        problems=tuple(problems),
    )


def evaluate(
    host: str,
    user: str,
    *,
    force: bool = False,
    ssh_options: Sequence[str] = (),
    api_host: str | None = None,
) -> RestartGate:
    if api_host is None:
        # A remembered address stands in for an unresolvable .local name.
        api_host = host_resolution.connect_address(host)
    ssh_options = host_resolution.with_ssh_options(ssh_options, host)
    query = query_pi(f"{user}@{host}", ssh_options=ssh_options)
    profile, link = query.profile, query.link
    if profile is None:
        return _blocked(None, [f"the Pi could not be queried over SSH: {query.error}"], force)
    if not profile:
        return RestartGate(True, None, "the Pi has no provisioned runtime profile", link=link)
    if profile in VIRTUAL_PROFILES:
        return RestartGate(
            True, profile, f"profile {profile} flies the simulated PX4", link=link
        )
    problems: list[str] = []
    if profile not in GATED_PROFILES:
        problems.append(f"the Pi's profile {profile!r} is unknown")
    else:
        port = os.environ.get("III_RUNTIME_API_PORT", "8765")
        try:
            vehicle = RuntimeApiClient(
                base_url=f"http://{api_host or host}:{port}", timeout_seconds=8.0
            ).vehicle_status()
        except RuntimeApiError as exc:
            problems.append(f"the Runtime API's vehicle state could not be read: {exc}")
        else:
            refusal = vehicle_refusal(vehicle) or px4_log_download_refusal(api_host or host, port)
            if refusal in _NEVER_OVERRIDABLE:
                return RestartGate(
                    False, profile, refusal, link=link, ethernet_required=True,
                    problems=(refusal,),
                )
            if refusal is not None:
                problems.append(refusal)
    if link is None or not link.wired:
        problems.insert(0, link_problem(link))
    if problems:
        return _blocked(profile, problems, force, link=link, ethernet_required=True)
    return RestartGate(
        True,
        profile,
        f"the aircraft is disarmed and landed and the session runs over {link.describe()}",
        link=link,
        ethernet_required=True,
    )


def gate_findings(gate: RestartGate | Mapping[str, Any] | None) -> tuple[Finding, ...]:
    """What a completed command reports about its gate: the link, and any --force override."""

    if gate is None:
        return ()
    data = gate.as_dict() if isinstance(gate, RestartGate) else gate
    findings: list[Finding] = []
    link = data.get("link")
    if isinstance(link, Mapping):
        described = (
            f"{link['interface']} ({link['detail']})" if link.get("interface") else str(link.get("detail"))
        )
        findings.append(
            Finding(
                GATE_LINK,
                f"session to the Pi: {described}"
                + ("" if link.get("ethernet") else ", not Ethernet"),
                severity="info",
            )
        )
    if data.get("forced"):
        overridden = data.get("problems") or [data.get("reason")]
        findings.append(
            Finding(
                GATE_FORCED,
                "--force overrode: " + "; ".join(str(item) for item in overridden),
                severity="warning",
            )
        )
    return tuple(findings)


def forced(gate: RestartGate | Mapping[str, Any] | None) -> bool:
    if gate is None:
        return False
    return bool(gate.forced if isinstance(gate, RestartGate) else gate.get("forced"))


def px4_log_download_refusal(host: str, port: str) -> str | None:
    """Why to wait: the system daemon is downloading PX4 logs ('iii flight-data pull').

    A restart would cut that download (and stop III's arming authority, which
    holds the aircraft on the ground meanwhile). An older API without flight data,
    or one that does not answer, does not block.
    """
    try:
        state = RuntimeApiClient(base_url=f"http://{host}:{port}", timeout_seconds=4.0).flight_data_status()
    except Exception:  # never let this check break the gate itself
        return None
    px4_log = state.get("px4_log") if isinstance(state, dict) else None
    if not isinstance(px4_log, dict) or not px4_log.get("blocking"):
        return None
    progress = float(px4_log.get("progress") or 0.0)
    eta = px4_log.get("eta_seconds")
    return (f"the PX4 log {px4_log.get('file') or ''} is downloading ({progress * 100:.0f}%"
            + (f", about {int(eta)} s left" if eta is not None else "") + "); wait for it or check "
            "'iii flight-data status'")


def _hint(problem: str) -> str:
    if problem in _NEVER_OVERRIDABLE:
        return ". --force does not override an armed or flying aircraft."
    if problem.startswith("the PX4 log "):
        return ". --force cuts the download (its logs stay on PX4; pull them again later)."
    if problem.startswith("the session to the Pi "):
        return (
            ". Connect this computer to the Pi by Ethernet (or its USB-gadget link) and use "
            "the Pi's address on that link, or pass --force to restart over this link."
        )
    return (
        ". Power the flight controller and check its MAVLink link, or pass "
        "--force when you know the aircraft is disarmed on the ground."
    )


def rejection(command: str, gate: RestartGate, *, target: str) -> CommandResult:
    problems = gate.problems or (gate.reason,)
    if any(problem in _NEVER_OVERRIDABLE for problem in problems):
        summary = (
            "The aircraft is not provably disarmed and landed; nothing was changed "
            "and no service was restarted."
        )
    elif all(problem.startswith("the session to the Pi ") for problem in problems):
        summary = (
            "The session to the Pi does not run over Ethernet; nothing was changed "
            "and no service was restarted."
        )
    elif all(problem.startswith("the PX4 log ") for problem in problems):
        summary = "A PX4 log is downloading on the Pi; nothing was changed and no service was restarted."
    elif any(problem.startswith("the session to the Pi ") for problem in problems):
        summary = (
            "The session to the Pi does not run over Ethernet and the aircraft is not provably "
            "disarmed and landed; nothing was changed and no service was restarted."
        )
    else:
        summary = (
            "The aircraft is not provably disarmed and landed; nothing was changed "
            "and no service was restarted."
        )
    findings = tuple(Finding(GATE_REJECTED, problem + _hint(problem)) for problem in problems)
    host = target.rsplit("@", 1)[-1]
    link_only = all(problem.startswith("the session to the Pi ") for problem in problems)
    return CommandResult(
        command=command,
        outcome=Outcome.REJECTED,
        summary=summary,
        code=GATE_REJECTED,
        target=target,
        profile=gate.profile,
        findings=findings + tuple(f for f in gate_findings(gate) if f.code == GATE_LINK),
        payload_schema="iii.vehicle-gate/v1",
        payload=gate.as_dict(),
        next_actions=(
            NextAction(
                ("iii", "host", "inspect", "--host", host),
                "See the Pi's network interfaces and addresses.",
            )
            if link_only
            else NextAction(("iii", "px4", "inspect", "--host", host), "Inspect the Pi-side PX4 link."),
        ),
    )
