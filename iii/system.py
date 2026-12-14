"""System-management command wiring for the III CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
from typing import TYPE_CHECKING
from urllib.request import urlopen

from .runtime_api_client import RuntimeApiClient, RuntimeApiError
from .tmux_handler import TmuxHandler

if TYPE_CHECKING:
    from .system_client import DaemonClient

RUNTIME_BOOT = "runtime.boot"
RUNTIME_START = "runtime.start"
RUNTIME_STOP = "runtime.stop"
RUNTIME_RESTART = "runtime.restart"
RUNTIME_SHUTDOWN = "runtime.shutdown"
RUNTIME_STATUS = "runtime.status"
RUNTIME_LIST_ENTITIES = "runtime.list_entities"
RUNTIME_LIST_SERVICES = "runtime.list_services"
RUNTIME_SERVICE_START = "runtime.service.start"
RUNTIME_SERVICE_STOP = "runtime.service.stop"
RUNTIME_SERVICE_RESTART = "runtime.service.restart"


def _configuration() -> str | None:
    """Return the active execution boundary without caching process state."""

    return os.getenv("CLI_CONFIGURATION")


def _profile_name() -> str:
    return os.environ.get("III_SYSTEM_PROFILE", "sim")


def _requested_profile(args) -> str:
    """Resolve this command only; never mutate process-global target state."""
    return getattr(args, "profile", None) or _profile_name()


def _session_name() -> str:
    return f"iii_{_profile_name()}"


def _sim_mission_catalog_preflight() -> dict[str, object]:
    from .mission_preflight import ensure_sim_mission_catalog

    return ensure_sim_mission_catalog()


def _local_client() -> "DaemonClient":
    # The local daemon backend belongs to III-Drone-Runtime and is unavailable
    # in the intentionally ROS-free GC controller/runtime environments.  Keep
    # it lazy so remote and GC commands can still share the complete parser.
    from .system_client import DaemonClient

    return DaemonClient()


def _host_forward(command: str, args: list[str]) -> bool:
    # Docker is an optional dependency outside the host wrapper. Keep it lazy so
    # local and remote CLI invocations do not require the Docker SDK.
    from .container_manager import ContainerManager

    container_manager = ContainerManager()
    return container_manager.execute_cli(command, args)


FORCE_HELP = (
    "Override only a vehicle state PX4 has not reported (no PX4 link): on real and opti_track this "
    "command is refused while PX4 reports the aircraft armed or in the air, and --force never "
    "overrides that."
)


def _daemon_refused(exc: Exception) -> bool:
    """A refusal by the daemon (in flight, the authority in use, a PX4 log download): printed, exit 1."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict) or not getattr(exc, "code", None):
        return False
    print(str(exc))
    for refusal in response.get("refusals") or []:
        if refusal.get("code") in (response.get("blocking") or []) and refusal.get("resolve"):
            print(f"  {refusal.get('code')}: {refusal.get('resolve')}")
    if response.get("overridable"):
        print("Pass --force to override a vehicle state PX4 has not reported (never an armed or flying aircraft).")
    return True


def _forced(args) -> dict:
    """``force`` for the daemon client, only when set (an older client takes none)."""
    return {"force": True} if getattr(args, "force", False) else {}


def _remote_runtime_client() -> "RuntimeApiClient":
    return RuntimeApiClient.from_env()


def _remote_command(command_id: str, parameters: dict | None = None) -> dict:
    try:
        return _remote_runtime_client().command(command_id, parameters or {})
    except RuntimeApiError as exc:
        print(f"Runtime API error: {exc}")
        exit(1)


def _remote_followed(args, command_id: str, parameters: dict | None = None) -> dict:
    """A Runtime API lifecycle command while its operation's steps print live.

    The Runtime API names the daemon's operation after the request id.
    """
    from uuid import uuid4

    from .lifecycle_progress import following

    try:
        client = _remote_runtime_client()
        fetch = getattr(client, "lifecycle_progress", None)
        if not callable(fetch):
            return client.command(command_id, parameters or {})
        request_id = f"cli-{uuid4()}"
        with following(fetch, request_id, _progress_stream(args)):
            return client.command(command_id, parameters or {}, request_id=request_id)
    except RuntimeApiError as exc:
        print(f"Runtime API error: {exc}")
        exit(1)


def _remote_log_tail(source_id: str, *, lines: int = 200) -> dict:
    try:
        return _remote_runtime_client().log_tail(source_id, lines=lines)
    except RuntimeApiError as exc:
        print(f"Runtime API error: {exc}")
        exit(1)


def _remote_daemon_result(response: dict) -> dict:
    result = response.get("result") or {}
    daemon = result.get("daemon")
    return daemon if isinstance(daemon, dict) else result


def _print_remote_rejection(response: dict) -> None:
    rejection = response.get("rejection") or {}
    message = (
        rejection.get("message")
        or response.get("message")
        or "Remote runtime command rejected."
    )
    print(message)


def _exit_remote_response(
    response: dict, *, operation: str | None = None, success_message: str | None = None
) -> None:
    if not response.get("accepted"):
        _print_remote_rejection(response)
        exit(1)
    daemon_result = _remote_daemon_result(response)
    if operation is not None:
        _print_result_summary(daemon_result, operation=operation)
    if success_message:
        print(success_message)
    exit(0)


# Profiles whose flying PX4 is the physical flight controller; mirrors
# iii_drone_contracts.px4_parameters.CHECKED_PROFILES, which the system Python
# on the Pi cannot import.
_PX4_CHECKED_PROFILES = ("real", "opti_track")
_PX4_BASELINE_SETTLE_SECONDS = 30.0


def _px4_baseline_gate(profile: str) -> None:
    """Refuse a local boot or start against a wrongly configured flight controller.

    On real and opti_track the flight controller must carry the profile's PX4
    baseline. The Runtime API on this host owns the MAVLink link and judges it,
    as it does for boots and starts requested through the API.
    """

    if profile not in _PX4_CHECKED_PROFILES:
        return
    hint = f"iii px4 param-baseline --profile {profile}"
    port = os.environ.get("III_RUNTIME_API_PORT", "8765")
    client = RuntimeApiClient(base_url=f"http://localhost:{port}", timeout_seconds=30.0)
    # A freshly restarted Runtime API needs a few seconds to listen and to
    # connect to PX4; wait that out before judging.
    deadline = time.monotonic() + _PX4_BASELINE_SETTLE_SECONDS
    while True:
        try:
            state = client.px4_parameter_baseline()
            failure = None
        except RuntimeApiError as exc:
            state, failure = {}, str(exc)
        settled = failure is None and (
            state.get("profile") != profile
            or not state.get("applicable")
            or state.get("checked")
        )
        if settled or time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    if failure is not None:
        print(
            f"PX4 parameters could not be checked against the {profile} baseline: {failure}. "
            f"Run `{hint}`."
        )
        exit(1)
    if state.get("profile") != profile:
        print(
            f"PX4 parameters could not be checked against the {profile} baseline: the "
            f"Runtime API on this host runs profile {state.get('profile')}."
        )
        exit(1)
    if state.get("rejection"):
        print(state["rejection"])
        exit(1)


def _progress_stream(args):
    """Where the live steps go (stderr in human output; none with --json)."""
    return getattr(args, "_iii_progress_stream", None)


def _lifecycle_call(client, method_name: str, operation_id: str, *args, **kwargs):
    """A daemon lifecycle call under the CLI's own operation id (when the client takes one)."""
    import inspect

    method = getattr(client, method_name)
    try:
        parameters = inspect.signature(method).parameters.values()
        accepts = any(p.kind is inspect.Parameter.VAR_KEYWORD or p.name == "operation_id" for p in parameters)
    except (TypeError, ValueError):
        accepts = False
    if accepts:
        kwargs.update({"operation_id": operation_id, "source": "cli"})
    return method(*args, **kwargs)


def _run_followed(args, client, method_name: str, *call_args, **call_kwargs):
    """Run a daemon lifecycle command while printing its operation's steps live."""
    from .lifecycle_progress import following, new_operation_id

    operation_id = new_operation_id()
    fetch = getattr(client, "lifecycle_progress", None)
    with following(fetch if callable(fetch) else None, operation_id, _progress_stream(args)):
        return _lifecycle_call(client, method_name, operation_id, *call_args, **call_kwargs)


def _open_booted_layout(client, *, attach: bool) -> bool | None:
    """Open the booted system's tmux layout when it is not running.

    The boot creates it after the daemon answers; a boot whose answer this
    client missed (it gave up, or was interrupted) left III running without
    it. None: the daemon reports no booted system (or cannot tell); else
    whether the layout runs (and, with ``attach``, the attach succeeded).
    """
    try:
        snapshot = client.runtime_status()
    except Exception:  # noqa: BLE001 - only a recovery
        return None
    spec = snapshot.get("tmux") if isinstance(snapshot, dict) else None
    if not (isinstance(snapshot, dict) and snapshot.get("booted") and isinstance(spec, dict)):
        return None
    tmux_handler = TmuxHandler()
    if tmux_handler.session_running(spec["session_name"]):
        return tmux_handler.attach(spec["session_name"]) if attach else True
    print("III is booted without its tmux session; opening it.")
    return tmux_handler.start(spec, attach=attach)


def _filter_args(parts: list[str]) -> list[str]:
    return [part for part in parts if part]


def _ensure_local_daemon() -> "DaemonClient":
    client = _local_client()
    client.ensure_running()
    return client


def _local_autoboot(client) -> dict | None:
    """The local daemon's auto-boot state, or None (an older daemon, no answer)."""
    try:
        result = client._request({"command": "autoboot"}, timeout_sec=10.0)
    except Exception:  # noqa: BLE001 - only a note
        return None
    autoboot = result.get("autoboot") if isinstance(result, dict) else None
    return autoboot if isinstance(autoboot, dict) else None


def _systemd_service_name() -> str:
    return os.environ.get("III_SYSTEMD_DAEMON_SERVICE", "iii-system-daemon.service")


def _systemctl_command(*args: str) -> list[str]:
    command = ["systemctl", *args]
    if os.geteuid() != 0:
        command = ["sudo", "-n", *command]
    return command


def _journalctl_command(*args: str) -> list[str]:
    return ["journalctl", *args]


def SelectNodesCompleter(**kwargs):
    del kwargs
    try:
        from iii_drone_supervision.system_spec import get_system_profile

        return list(
            get_system_profile(_profile_name())
            .build_supervision_config()["managed_nodes"]
            .keys()
        )
    except Exception:
        return []


def SelectServicesCompleter(**kwargs):
    del kwargs
    try:
        from iii_drone_supervision.system_spec import get_system_profile

        return list(get_system_profile(_profile_name()).service_map().keys())
    except Exception:
        return []


def _select_log_file(log_dir: str, *, history: bool) -> Path | None:
    directory = Path(log_dir)
    preferred = directory / ("process.log" if history else "current.log")
    if preferred.exists():
        return preferred
    candidates = [path for path in directory.glob("*.log") if path.is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime_ns)


def _tail_latest_log(
    log_dir: str, follow: bool, history: bool = False, lines: int = 200
) -> int:
    directory = Path(log_dir)
    while True:
        target = _select_log_file(str(directory), history=history)
        if target is not None:
            return _tail_file(target, follow, lines=lines)
        if not follow:
            print(f"No log files found in {directory}")
            return 1
        print(f"Waiting for log files in {directory} ...")
        time.sleep(1.0)


def _tail_file(path: str | Path, follow: bool, lines: int = 200) -> int:
    target = str(path)
    cmd = (
        ["tail", "-F", target] if follow else ["tail", "-n", str(max(1, lines)), target]
    )
    return subprocess.run(cmd, check=False).returncode


def _scope_text(select_nodes: list[str], include_dependencies: bool) -> str:
    if not select_nodes:
        return "all managed nodes"
    scope = ", ".join(select_nodes)
    if include_dependencies:
        scope += " with dependencies"
    return scope


def _print_managed_summary(result: dict, *, operation: str) -> None:
    managed_nodes = result.get("managed_nodes", [])
    if not managed_nodes:
        print("Managed nodes: none changed")
        return

    labels = {
        "start": {"active": "active", "config": "configured"},
        "stop": {"active": "inactive", "config": "unconfigured"},
        "restart": {"active": "active", "config": "configured"},
        "shutdown": {"active": "inactive", "config": "unconfigured"},
    }[operation]
    grouped: dict[str, list[str]] = {}
    for managed_node in managed_nodes:
        label = labels.get(
            managed_node.get("transition"), managed_node.get("transition", "changed")
        )
        grouped.setdefault(label, [])
        node_id = managed_node.get("key", "<unknown>")
        if node_id not in grouped[label]:
            grouped[label].append(node_id)

    print("Managed nodes:")
    for label, node_ids in sorted(grouped.items()):
        print(f"  {label}: {', '.join(sorted(node_ids))}")


def _print_services_summary(services: dict | None) -> None:
    if not services:
        return

    print("Services:")
    for service_id, state in sorted(services.items()):
        if not state.get("success", True):
            print(f"  {service_id}: failed - {state.get('error', 'unknown error')}")
            continue

        if "alive" in state or "ready" in state or "state" in state:
            detail = _service_text(state)
            if state.get("pid"):
                detail += f", pid={state['pid']}"
            print(f"  {service_id}: {detail}")
            continue

        if state.get("already_running"):
            print(f"  {service_id}: already running")
        elif state.get("already_stopped"):
            print(f"  {service_id}: already stopped")
        else:
            print(f"  {service_id}: ok")


def _print_blocked_summary(blocked_nodes: dict | None) -> None:
    if not blocked_nodes:
        return

    print("Blocked nodes:")
    for node_id, service_errors in sorted(blocked_nodes.items()):
        reasons = ", ".join(
            f"{service_id}: {reason}"
            for service_id, reason in sorted(service_errors.items())
        )
        print(f"  {node_id}: {reasons}")


def _print_result_summary(result: dict, *, operation: str) -> None:
    if result.get("services"):
        _print_services_summary(result.get("services"))
    _print_managed_summary(result, operation=operation)
    _print_blocked_summary(result.get("blocked_nodes"))
    _print_degraded_entities(result.get("degraded_entities"))


def _print_degraded_entities(degraded: dict | None) -> None:
    """Optional entities the last start left down; their capability's missions are refused."""
    if not degraded:
        return
    print("\nDEGRADED - running without these optional entities (missions needing them are refused):")
    for key, entry in sorted(degraded.items()):
        capability = entry.get("capability") or "optional"
        print(f"  {key} ({capability}): {entry.get('reason', 'unknown reason')}")


RECOVERY_STATE_LABELS = {
    "pending": "RECOVERING",
    "recovering": "RECOVERING (attempt running)",
    "failed": "FAILED",
    "ok": "recovered",
}


def _print_recovery(recovery: dict | None) -> None:
    """Entities that went down on their own and the daemon's automatic recovery of each."""
    if not recovery:
        return
    print("\nRecovery (entities that went down on their own; the daemon brings them back):")
    for key, entry in sorted(recovery.items()):
        state = entry.get("state", "unknown")
        label = RECOVERY_STATE_LABELS.get(state, state)
        line = f"  {key}: {label}"
        if state == "pending" and entry.get("next_attempt"):
            line += (f" - attempt {entry['next_attempt']} of {entry.get('max_attempts')} in "
                     f"{entry.get('next_attempt_in_s')} s")
        elif state in ("recovering", "failed"):
            line += f" - attempt {entry.get('attempt')} of {entry.get('max_attempts')}"
        elif state == "ok" and entry.get("recovered_s_ago") is not None:
            line += f" {entry['recovered_s_ago']:.0f} s ago by attempt {entry.get('attempt')}"
        print(line)
        print(f"    why: {entry.get('reason') or 'unknown'}")
        if entry.get("last_result") and state != "ok":
            print(f"    last: {entry['last_result']}")
        if state == "failed":
            print(f"    restart it with: iii system restart --select-nodes {key}")


def _service_text(service: dict) -> str:
    """A service's state, honestly: starting is not an error, exited is (lifecycle_text)."""
    from .lifecycle_progress import text

    return text.service_state_text(service)


def _print_service_states(services: dict) -> None:
    from .lifecycle_progress import text

    for key, state in sorted(services.items()):
        label, detail, failed = text.service_state(state)
        line = f"  {key}: {label.replace('_', ' ').upper() if failed else label.replace('_', ' ')} " \
               f"(starts={state['starts']}, exits={state['exits']}"
        if state.get("restarts"):
            line += f", automatic restarts={state['restarts']}"
        print(line + ")")
        if detail:
            # Carries the service's own status too (the pose relay: "not calibrated: ...").
            print(f"    {detail}")
        elif state.get("detail"):
            # The service's own status (the pose relay: "forwarding: ok").
            print(f"    {state['detail']}")
        if state.get("gave_up"):
            print(f"    GAVE UP after {state.get('max_restarts')} automatic restarts in a row "
                  f"(last: {state.get('last_failure')}); start it with: iii system service start {key}")
        elif state.get("escalated"):
            print(f"    ERROR: {state.get('consecutive_restarts')} automatic restarts in a row "
                  f"(last: {state.get('last_failure')}); it keeps restarting")


def _print_arming(arming: dict | None) -> None:
    """III's arming authority: PX4 registration and the active holds."""
    if not isinstance(arming, dict):
        return
    authority = arming.get("authority")
    print("\nArming authority:")
    if not isinstance(authority, dict):
        print(f"  {arming.get('detail') or 'no status'}")
        return
    registered = "registered with PX4" if authority.get("px4_registered") else "NOT registered with PX4"
    print(f"  {registered} ({authority.get('px4_detail', '')}); status {authority.get('status_age_s')} s old")
    if arming.get("detail") and not authority.get("px4_registered"):
        print(f"  {arming['detail']}")
    holds = authority.get("holds") or []
    if not holds:
        print("  holds: none (PX4 may arm as far as III is concerned)")
        return
    verdict = "PX4 denies arming" if authority.get("arming_denied") else "not reported to PX4 yet"
    print(f"  holds ({verdict}):")
    for hold in holds:
        told = "" if hold.get("reported_to_px4") else " (not reported to PX4 yet)"
        print(f"    {hold.get('owner')}: {hold.get('reason')} - expires in {hold.get('expires_in_s')} s "
              f"unless refreshed{told}")


def _software_line(software: dict | None) -> str | None:
    """One line on the software the flights record (the deployment stamp)."""
    if not isinstance(software, dict) or not software.get("summary"):
        return None
    line = f"Software: {software['summary']}"
    deployed_from = software.get("deployed_from") or {}
    if software.get("deployed_at"):
        line += f", deployed {software['deployed_at']}" + (
            f" from {deployed_from.get('host')}" if isinstance(deployed_from, dict) and deployed_from.get("host") else "")
    if software.get("build"):
        line += f"; install built from {software['build']}"
    return line


def _autoboot_line(autoboot: dict | None) -> str | None:
    """One line on the daemon's auto-boot (docs: "Auto-boot"), or None without one."""
    if not isinstance(autoboot, dict) or "enabled" not in autoboot:
        return None
    switch = "on" if autoboot.get("enabled") else "off"
    detail = autoboot.get("detail") or autoboot.get("state")
    return f"Auto-boot: {switch} - {detail}"


# Setup drift (docs/supervision-and-process-management.md, "Setup drift"): the
# system daemon and the Runtime API keep the environment and the Python code
# they started with, and every process the daemon launches inherits that
# environment. Both report whether the setup files and their code on disk
# still match their start. A local `iii system boot` on a development host
# restarts a stale one while III is down; on a provisioned Pi it is reported.
SETUP_DRIFT_RESTART_TIMEOUT_S = 30.0
SETUP_DRIFT_NAMES = 5
RUNTIME_API_SERVICE_DEFAULT = "iii-runtime-api.service"
# The state of a process whose answer carries no setup_drift: it started from
# code older than the check, so its setup is unknown and likely old.
PREDATES = "predates"


def _setup_drift_of(answer: dict | None) -> dict | None:
    """The setup drift in a ping, status or /health answer; ``predates`` for an answer without one."""
    if not isinstance(answer, dict):
        return None
    drift = answer.get("setup_drift")
    return drift if isinstance(drift, dict) else {"state": PREDATES}


def _stale(drift) -> bool:
    return isinstance(drift, dict) and drift.get("state") in ("changed", PREDATES)


def _setup_drift_line(drift, process: str = "System daemon") -> str | None:
    """One line on a process whose setup or code is older than the files on disk, or None."""
    if not _stale(drift):
        return None
    if drift.get("state") == PREDATES:
        line = (f"{process} setup: STALE - it runs code from before the setup drift check, so its "
                "environment and code may be older than the setup on disk")
    else:
        changed = [str(name) for name in drift.get("changed") or []]
        names = ", ".join(changed[:SETUP_DRIFT_NAMES])
        if len(changed) > SETUP_DRIFT_NAMES:
            names += f" and {len(changed) - SETUP_DRIFT_NAMES} more"
        line = (f"{process} setup: STALE - started {drift.get('started_at') or 'earlier'}; changed since: "
                f"{names or 'unknown inputs'}. It still runs the old environment and code")
    if process == "System daemon":
        line += ", and so does every process it starts"
    ports = ((drift.get("environment") or {}).get("debug_ports")) or []
    if ports:
        line += f" ({len(ports)} *_DEBUG_PORT variables: Python debugger listeners)"
    return line + "."


def _setup_drift_hint(*, provisioned: bool, booted: bool, process: str = "system daemon") -> str:
    if provisioned:
        command = '"iii system daemon restart"' if process == "system daemon" else '"iii api restart"'
        return (f"Restart the {process} while the aircraft is disarmed on the ground: {command} "
                "(iii deploy dev and iii host provision restart it too).")
    if booted:
        return (f'III is booted: "iii system shutdown", then "iii system boot" restarts the {process} '
                "before booting.")
    return f'"iii system boot" restarts the {process} before booting.'


def _daemon_ping(client) -> dict | None:
    """The daemon's ``ping`` answer (booted, auto-boot, setup drift), or None."""
    try:
        result = client._request({"command": "ping"}, timeout_sec=5.0)
    except Exception:  # noqa: BLE001  # silent: no answer, nothing to compare
        return None
    return result if isinstance(result, dict) else None


def _runtime_api_service() -> str:
    return os.environ.get("III_RUNTIME_API_SERVICE", RUNTIME_API_SERVICE_DEFAULT)


def _runtime_api_health(timeout: float = 2.0) -> dict | None:
    """This host's Runtime API ``/health`` (with its setup drift), or None when it does not answer."""
    port = os.environ.get("III_RUNTIME_API_PORT", "8765")
    try:
        with urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):  # silent: no Runtime API on this host, nothing to compare
        return None
    return body if isinstance(body, dict) else None


def _wait_until(probe, timeout_s: float):
    """``probe()`` until it returns something, for at most ``timeout_s``; its last answer."""
    deadline = time.monotonic() + timeout_s
    while True:
        answer = probe()
        if answer is not None or time.monotonic() >= deadline:
            return answer
        time.sleep(0.5)


def _restart_unit(service: str) -> bool:
    completed = subprocess.run(_systemctl_command("restart", service), check=False)
    if completed.returncode != 0:
        print(f"Restarting {service} failed (exit status {completed.returncode}).")
        return False
    return True


def _refresh_stale_daemon(client) -> dict:
    """Restart an idle system daemon whose setup is stale; its new ``ping``, or exit 1."""
    refusal = _daemon_stop_refusal("daemon_restart", force=False)
    if refusal is not None:
        print(refusal)
        exit(1)
    print("Restarting the system daemon (III is down) so it takes the current setup ...", flush=True)
    if not _restart_unit(_systemd_service_name()):
        print('Restart it: "iii system daemon restart", then "iii system boot".')
        exit(1)
    ping = _wait_until(lambda: _daemon_ping(client), SETUP_DRIFT_RESTART_TIMEOUT_S)
    if ping is None:
        print(f"The system daemon did not answer within {SETUP_DRIFT_RESTART_TIMEOUT_S:.0f} s of its restart.")
        exit(1)
    drift = _setup_drift_of(ping)
    if _stale(drift):
        # A file that changed again meanwhile: booting beats a restart loop.
        print(_setup_drift_line(drift))
        print("Still stale after the restart (a setup file or the code changed meanwhile); booting anyway.")
    else:
        print("System daemon restarted with the current setup.")
    return ping


def _refresh_stale_runtime_api(*, provisioned: bool, booted: bool) -> None:
    """Restart this host's Runtime API before a local boot when its setup is stale (development hosts)."""
    drift = _setup_drift_of(_runtime_api_health())
    if not _stale(drift):
        return
    print(_setup_drift_line(drift, "Runtime API"))
    if provisioned or booted:
        print(_setup_drift_hint(provisioned=provisioned, booted=booted, process="Runtime API"))
        return
    print("Restarting the Runtime API so it takes the current setup ...", flush=True)
    if not _restart_unit(_runtime_api_service()):
        print('Restart it: "iii api restart".')
        return
    health = _wait_until(_runtime_api_health, SETUP_DRIFT_RESTART_TIMEOUT_S)
    if health is None:
        print(f"The Runtime API did not answer within {SETUP_DRIFT_RESTART_TIMEOUT_S:.0f} s of its restart.")
    elif _stale(_setup_drift_of(health)):
        print("The Runtime API is still stale after the restart (a setup file or the code changed meanwhile).")
    else:
        print("Runtime API restarted with the current setup.")


def _refresh_stale_setup(client) -> None:
    """Before a local boot: the system daemon and the Runtime API take the current setup.

    On a development host (no provisioned profile) a stale daemon is
    restarted while III is down: nothing runs on it then, and the boot that
    follows launches every process from the restarted daemon. A booted daemon
    is left alone (the boot does nothing on it) and a provisioned Pi's is
    only reported: deploy and provision restart it there.
    """
    ping = _daemon_ping(client)
    if ping is None:
        return
    provisioned = bool((ping.get("autoboot") or {}).get("provisioned_profile"))
    booted = bool(ping.get("booted"))
    drift = _setup_drift_of(ping)
    if _stale(drift):
        print(_setup_drift_line(drift))
        if provisioned or booted:
            print(_setup_drift_hint(provisioned=provisioned, booted=booted))
        else:
            ping = _refresh_stale_daemon(client)
            booted = bool(ping.get("booted"))
    _refresh_stale_runtime_api(provisioned=provisioned, booted=booted)


def _warn_setup_drift(client) -> None:
    """Before a local start: say so when the daemon the stack starts from runs a stale setup."""
    ping = _daemon_ping(client)
    line = _setup_drift_line(_setup_drift_of(ping))
    if line:
        print(line)
        print(_setup_drift_hint(provisioned=bool((ping.get("autoboot") or {}).get("provisioned_profile")),
                                booted=bool(ping.get("booted"))))


def _print_setup_drift(result: dict, runtime_api: dict | None = None) -> None:
    """The daemon's and this host's Runtime API's setup drift, and the daemon's debugger ports."""
    provisioned = bool((result.get("autoboot") or {}).get("provisioned_profile"))
    booted = bool(result.get("booted"))
    daemon_drift = _setup_drift_of(result)
    for process, drift in (("System daemon", daemon_drift), ("Runtime API", _setup_drift_of(runtime_api))):
        line = _setup_drift_line(drift, process)
        if line:
            print(line)
            hint_process = "system daemon" if process == "System daemon" else process
            print("  " + _setup_drift_hint(provisioned=provisioned, booted=booted, process=hint_process))
    ports = (daemon_drift.get("environment") or {}).get("debug_ports") if daemon_drift else None
    if ports and not _stale(daemon_drift):
        print(f"Python debugger listeners: on ({len(ports)} *_DEBUG_PORT variables, III_PYTHON_DEBUG=1).")


def _print_status_result(result: dict, runtime: dict | None = None, runtime_api: dict | None = None) -> None:
    print(f"Booted: {result['booted']}")
    print(f"Profile: {result.get('profile')}")
    autoboot = _autoboot_line(result.get("autoboot"))
    if autoboot:
        print(autoboot)
    software = _software_line(result.get("software"))
    if software:
        print(software)
    _print_setup_drift(result, runtime_api)
    from .lifecycle_progress import text as lifecycle_text

    operation = lifecycle_text.operation_status_line(result.get("lifecycle_operation"))
    if operation:
        print(operation)
    if result.get("session_id"):
        print(f"Log session: {result['session_id']} ({result.get('session_dir')})")
    print("\nManaged nodes:")
    for key, state in sorted(result["managed_nodes"].items()):
        print(f"  {key}: {state}")
    _print_recovery(result.get("recovery"))
    _print_degraded_entities(result.get("degraded_entities"))
    services = result.get("services", {})
    boot = {key: state for key, state in services.items() if state.get("scope") == "boot"}
    stack = {key: state for key, state in services.items() if state.get("scope") != "boot"}
    if boot:
        print("\nBoot entities (run while III is booted; start/stop leave them alone):")
        _print_service_states(boot)
    print("\nServices:")
    _print_service_states(stack)
    _print_arming(result.get("arming"))
    from .viz import status_line

    visualization = status_line(result.get("visualization"))
    if visualization:
        print(f"\n{visualization}")
    print("\nProcesses:")
    for key, state in sorted(result["processes"].items()):
        alive = "alive" if state["alive"] else "dead"
        starts = state.get("start_count", state.get("starts", "unknown"))
        exits = state.get("exit_count", state.get("exits", "unknown"))
        print(
            f"  {key}: {alive} (starts={starts}, exits={exits})"
        )


def start(args):
    if _configuration() == "host":
        success = _host_forward(
            "/home/iii/.local/bin/iii system start",
            _filter_args(
                [
                    "--skip-activate" if args.skip_activate else "",
                    "--include-dependencies" if args.include_dependencies else "",
                    "--select-nodes" if args.select_nodes else "",
                    *args.select_nodes,
                ]
            ),
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        response = _remote_followed(
            args,
            RUNTIME_START,
            {
                "activate": not args.skip_activate,
                "select_nodes": args.select_nodes,
                "include_dependencies": args.include_dependencies,
            },
        )
        _exit_remote_response(
            response, operation="start", success_message="System start complete."
        )

    client = _local_client()
    if not client.ping():
        print('System daemon not running. Use "iii system boot" first.')
        exit(1)
    _warn_setup_drift(client)
    _px4_baseline_gate(_profile_name())
    target = "configured" if args.skip_activate else "active"
    print(
        f"Starting system: target={target}, scope={_scope_text(args.select_nodes, args.include_dependencies)} ...",
        flush=True,
    )
    try:
        result = _run_followed(
            args,
            client,
            "start",
            activate=not args.skip_activate,
            select_nodes=args.select_nodes,
            include_dependencies=args.include_dependencies,
        )
    except RuntimeError as exc:
        if str(exc) == "System is not booted.":
            print('System is not booted. Use "iii system boot" first.')
            note = _autoboot_line(_local_autoboot(client))
            if note:
                print(note)
            exit(1)
        raise
    _print_result_summary(result, operation="start")
    if not result["success"] and result.get("error"):
        print(result["error"])
    elif result.get("warning"):
        print(result["warning"])
    elif result["success"]:
        print("System start complete.")
    exit(0 if result["success"] else 1)


def stop(args):
    if _configuration() == "host":
        success = _host_forward(
            "/home/iii/.local/bin/iii system stop",
            _filter_args(
                [
                    "--force" if getattr(args, "force", False) else "",
                    "--skip-cleanup" if args.skip_cleanup else "",
                    "--include-dependencies" if args.include_dependencies else "",
                    "--select-nodes" if args.select_nodes else "",
                    *args.select_nodes,
                ]
            ),
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        response = _remote_followed(
            args,
            RUNTIME_STOP,
            {
                "cleanup": not args.skip_cleanup,
                "select_nodes": args.select_nodes,
                "include_dependencies": args.include_dependencies,
                **_forced(args),
            },
        )
        _exit_remote_response(
            response, operation="stop", success_message="System stop complete."
        )

    client = _local_client()
    if not client.ping():
        print('System daemon not running. Use "iii system boot" first.')
        exit(1)
    target = "inactive" if args.skip_cleanup else "unconfigured"
    print(
        f"Stopping system: target={target}, scope={_scope_text(args.select_nodes, args.include_dependencies)} ...",
        flush=True,
    )
    try:
        result = _run_followed(
            args,
            client,
            "stop",
            cleanup=not args.skip_cleanup,
            select_nodes=args.select_nodes,
            include_dependencies=args.include_dependencies,
            **_forced(args),
        )
    except RuntimeError as exc:
        if _daemon_refused(exc):
            exit(1)
        raise
    _print_result_summary(result, operation="stop")
    if not result["success"] and result.get("error"):
        print(result["error"])
    elif result["success"]:
        print("System stop complete.")
    exit(0 if result["success"] else 1)


def restart(args):
    if _configuration() == "host":
        success = _host_forward(
            "/home/iii/.local/bin/iii system restart",
            _filter_args(
                [
                    "--force" if getattr(args, "force", False) else "",
                    "--cold" if args.cold else "",
                    "--include-dependencies" if args.include_dependencies else "",
                    "--select-nodes" if args.select_nodes else "",
                    *args.select_nodes,
                ]
            ),
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        response = _remote_followed(
            args,
            RUNTIME_RESTART,
            {
                "cold": args.cold,
                "select_nodes": args.select_nodes,
                "include_dependencies": args.include_dependencies,
                **_forced(args),
            },
        )
        _exit_remote_response(
            response, operation="restart", success_message="System restart complete."
        )

    client = _local_client()
    if not client.ping():
        print('System daemon not running. Use "iii system boot" first.')
        exit(1)
    mode = "cold" if args.cold else "warm"
    print(
        f"Restarting system: mode={mode}, scope={_scope_text(args.select_nodes, args.include_dependencies)} ...",
        flush=True,
    )
    try:
        result = _run_followed(
            args,
            client,
            "restart",
            cold=args.cold,
            select_nodes=args.select_nodes,
            include_dependencies=args.include_dependencies,
            **_forced(args),
        )
    except RuntimeError as exc:
        if _daemon_refused(exc):
            exit(1)
        raise
    summary_operation = (
        "stop"
        if (
            not result["success"]
            and result.get("error", "").startswith("System stop failed")
        )
        else "restart"
    )
    _print_result_summary(result, operation=summary_operation)
    if not result["success"] and result.get("error"):
        print(result["error"])
    elif result.get("warning"):
        print(result["warning"])
    elif result["success"]:
        print("System restart complete.")
    exit(0 if result["success"] else 1)


def status(args):
    if _configuration() == "host":
        success = _host_forward(
            "/home/iii/.local/bin/iii system status",
            _filter_args(["--watch" if args.watch else ""]),
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        while True:
            response = _remote_command(RUNTIME_STATUS)
            if not response.get("accepted"):
                _print_remote_rejection(response)
                exit(1)
            _print_status_result(_remote_daemon_result(response), response.get("result") or {})
            if not args.watch:
                exit(0)
            time.sleep(1.0)
            print("\033[2J\033[H", end="")

    client = _local_client()
    if not client.ping():
        print("System daemon not running.")
        exit(1)

    while True:
        result = client.status()
        _print_status_result(result, runtime_api=_runtime_api_health(timeout=1.0))
        if not args.watch:
            exit(0)
        time.sleep(1.0)
        print("\033[2J\033[H", end="")


def shutdown(args):
    if _configuration() == "host":
        success = _host_forward(
            "/home/iii/.local/bin/iii system shutdown",
            _filter_args(
                [
                    "--force" if getattr(args, "force", False) else "",
                    "--keep-session" if args.keep_session else "",
                    "--include-dependencies" if args.include_dependencies else "",
                    "--select-nodes" if args.select_nodes else "",
                    *args.select_nodes,
                ]
            ),
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        response = _remote_followed(
            args,
            RUNTIME_SHUTDOWN,
            {
                "select_nodes": args.select_nodes,
                "include_dependencies": args.include_dependencies,
                **_forced(args),
            },
        )
        _exit_remote_response(
            response, success_message="System runtime shutdown complete."
        )

    client = _local_client()
    if not client.ping():
        print("System daemon not running.")
        exit(1)
    try:
        print(
            f"Shutting down system runtime: scope={_scope_text(args.select_nodes, args.include_dependencies)} ...",
            flush=True,
        )
        result = _run_followed(
            args,
            client,
            "shutdown",
            select_nodes=args.select_nodes,
            include_dependencies=args.include_dependencies,
            **_forced(args),
        )
    except RuntimeError as exc:
        if _daemon_refused(exc):
            exit(1)
        if str(exc) != "System is not booted.":
            raise
        result = {"success": True, "message": "System runtime is not booted."}
        print(result["message"])
    if not result["success"] and result.get("error"):
        print(result["error"])
    elif result["success"] and not result.get("message"):
        print("System runtime shutdown complete.")
    if result["success"]:
        autoboot = _local_autoboot(client)
        if autoboot is not None and autoboot.get("provisioned_profile"):
            print("III stays down, also through daemon restarts and deployments, "
                  'until "iii system boot" or a power cycle (an OS reboot clears the hold).')
    should_kill_session = (
        result["success"] and not args.keep_session and not args.select_nodes
    )
    if should_kill_session:
        TmuxHandler().kill_session(_session_name())
    exit(0 if result["success"] else 1)


def boot(args):
    profile = _requested_profile(args)
    if _configuration() == "host":
        success = _host_forward(
            "/home/iii/.local/bin/iii system boot",
            _filter_args(["--attach" if args.attach else "", "--profile", profile]),
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        response = _remote_followed(args, RUNTIME_BOOT, {"profile": profile})
        message = "System boot request accepted."
        if args.attach:
            message += (
                " Use an explicit SSH workflow to attach to the remote tmux session."
            )
        _exit_remote_response(response, success_message=message)

    if profile == "sim":
        from .mission_preflight import MissionPreflightError

        try:
            preflight = _sim_mission_catalog_preflight()
        except MissionPreflightError as exc:
            print(f"Mission catalog preflight failed: {exc}")
            exit(1)
        action = "rebuilt and verified" if preflight["rebuilt"] else "verified"
        print(f"Mission catalog {action}: {preflight['catalog_hash']}")

    _px4_baseline_gate(profile)
    client = _ensure_local_daemon()
    _refresh_stale_setup(client)
    try:
        response = _run_followed(args, client, "boot", profile)
    except RuntimeError as exc:
        # Daemon-side policy and configuration rejections are operator-facing
        # failures, not CLI implementation errors. Preserve the exact reason in
        # both human and structured transcript output.
        print(str(exc))
        # A boot that went on in the daemon still gets its layout.
        _open_booted_layout(client, attach=False)
        exit(1)
    tmux_handler = TmuxHandler()
    session_spec = response["tmux"]
    session_running = tmux_handler.session_running(session_spec["session_name"])
    if response.get("booted") and session_running and args.attach:
        success = tmux_handler.attach(session_spec["session_name"])
        exit(0 if success else 1)
    if response.get("booted") and session_running:
        print(
            'System already booted. Use "iii system attach" to attach to the tmux session.'
        )
        exit(0)
    if response.get("booted") and "boot_entities" not in response:
        # Booted before this command, e.g. by the daemon's auto-boot.
        print("System already booted; opening its tmux session.")
    if session_running:
        tmux_handler.kill_session(session_spec["session_name"])
    if not tmux_handler.session_running(session_spec["session_name"]):
        success = tmux_handler.start(session_spec, attach=args.attach)
        exit(0 if success else 1)
    exit(1)


def progress(args):
    """``iii system progress``: the running or latest lifecycle operation, step by step."""
    import sys

    follow = bool(getattr(args, "follow", False))
    operation_id = getattr(args, "operation", None)
    if _configuration() == "host":
        success = _host_forward(
            "/home/iii/.local/bin/iii system progress",
            _filter_args(["--follow" if follow else "", *(["--operation", operation_id] if operation_id else [])]),
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        fetch = _remote_runtime_client().lifecycle_progress
    else:
        client = _local_client()
        if not client.ping():
            print("System daemon not running.")
            exit(1)
        fetch = client.lifecycle_progress
    from .lifecycle_progress import show

    try:
        operation = show(fetch, sys.stdout, operation_id=operation_id, follow=follow)
    except (RuntimeError, RuntimeApiError) as exc:
        print(f"The lifecycle progress could not be read: {exc}")
        exit(1)
    exit(1 if follow and operation and operation.get("state") == "failed" else 0)


def autoboot(args):
    """``iii system autoboot [on|off|status]``: the daemon's auto-boot switch."""
    action = getattr(args, "autoboot_action", None) or "status"
    if _configuration() == "host":
        success = _host_forward("/home/iii/.local/bin/iii system autoboot", [action])
        exit(0 if success else 1)
    if _configuration() == "remote":
        if action != "status":
            print(
                "The auto-boot switch is set on the runtime host: run `iii system autoboot "
                f"{action}` there (a ground computer routes it over SSH)."
            )
            exit(1)
        response = _remote_command(RUNTIME_STATUS)
        if not response.get("accepted"):
            _print_remote_rejection(response)
            exit(1)
        line = _autoboot_line(_remote_daemon_result(response).get("autoboot"))
        print(line or "The runtime's system daemon reports no auto-boot.")
        exit(0 if line else 1)

    client = _local_client()
    if not client.ping():
        print("System daemon not running.")
        exit(1)
    request: dict = {"command": "autoboot"}
    if action in ("on", "off"):
        request["enabled"] = action == "on"
    try:
        result = client._request(request, timeout_sec=10.0)
    except RuntimeError as exc:
        print(str(exc))
        exit(1)
    state = result.get("autoboot") or {}
    print(_autoboot_line(state) or "The system daemon reports no auto-boot.")
    if action == "on":
        print("It takes effect at the next daemon start; boot now with \"iii system boot\".")
    elif action == "off":
        print("III is not booted at the next daemon start; a pending retry was cancelled.")
    if state.get("operator_shutdown") and state.get("enabled"):
        print('An operator shutdown holds III down until "iii system boot" or a power cycle.')
    exit(0)


def attach(args):
    del args
    if _configuration() == "host":
        success = _host_forward("/home/iii/.local/bin/iii system attach", [])
        exit(0 if success else 1)
    if _configuration() == "remote":
        print(
            "Remote tmux attach is no longer forwarded through runtime-control commands. Use an explicit SSH workflow."
        )
        exit(1)

    tmux_handler = TmuxHandler()
    if not tmux_handler.session_running(_session_name()):
        opened = _open_booted_layout(_local_client(), attach=True)
        if opened is not None:
            exit(0 if opened else 1)
    success = tmux_handler.attach(_session_name())
    exit(0 if success else 1)


def list_nodes(args):
    del args
    if _configuration() == "host":
        success = _host_forward("/home/iii/.local/bin/iii system list-nodes", [])
        exit(0 if success else 1)
    if _configuration() == "remote":
        response = _remote_command(RUNTIME_LIST_ENTITIES)
        if not response.get("accepted"):
            _print_remote_rejection(response)
            exit(1)
        for node in _remote_daemon_result(response).get("managed_nodes", []):
            print(node)
        exit(0)

    client = _local_client()
    if not client.ping():
        print("System daemon not running.")
        exit(1)
    for node in client.list_nodes():
        print(node)
    exit(0)


def list_services(args):
    del args
    if _configuration() == "host":
        success = _host_forward("/home/iii/.local/bin/iii system list-services", [])
        exit(0 if success else 1)
    if _configuration() == "remote":
        response = _remote_command(RUNTIME_LIST_SERVICES)
        if not response.get("accepted"):
            _print_remote_rejection(response)
            exit(1)
        for service_id in _remote_daemon_result(response).get("services", []):
            print(service_id)
        exit(0)

    client = _local_client()
    if not client.ping():
        print("System daemon not running.")
        exit(1)
    for service_id in client.list_services():
        print(service_id)
    exit(0)


def service(args):
    if _configuration() == "host":
        forwarded_args = [args.service_action]
        if getattr(args, "service_id", None):
            forwarded_args.append(args.service_id)
        if getattr(args, "force", False):
            forwarded_args.append("--force")
        success = _host_forward(
            "/home/iii/.local/bin/iii system service", forwarded_args
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        if args.service_action == "list":
            list_services(args)
        command_id = {
            "start": RUNTIME_SERVICE_START,
            "stop": RUNTIME_SERVICE_STOP,
            "restart": RUNTIME_SERVICE_RESTART,
        }[args.service_action]
        response = _remote_followed(
            args,
            command_id,
            {"service_id": args.service_id, **(_forced(args) if args.service_action != "start" else {})},
        )
        if not response.get("accepted"):
            _print_remote_rejection(response)
            exit(1)
        result = _remote_daemon_result(response)
        print(f"{args.service_id}: {_service_text(result)}")
        if result.get("error"):
            print(result["error"])
        exit(0 if result.get("success", False) else 1)

    client = _local_client()
    if not client.ping():
        print('System daemon not running. Use "iii system boot" first.')
        exit(1)

    if args.service_action == "list":
        for service_id in client.list_services():
            print(service_id)
        exit(0)

    method = {
        "start": client.service_start,
        "stop": client.service_stop,
        "restart": client.service_restart,
    }[args.service_action]
    service_verbs = {
        "start": "Starting",
        "stop": "Stopping",
        "restart": "Restarting",
    }
    print(
        f"{service_verbs[args.service_action]} service {args.service_id} ...",
        flush=True,
    )
    del method
    try:
        result = _run_followed(
            args, client, f"service_{args.service_action}", args.service_id,
            **(_forced(args) if args.service_action != "start" else {}),
        )
    except RuntimeError as exc:
        if _daemon_refused(exc):
            exit(1)
        raise
    print(f"{args.service_id}: {_service_text(result)}")
    if result.get("error"):
        print(result["error"])
    exit(0 if result.get("success", False) else 1)


def daemon(args):
    service_name = _systemd_service_name()

    if _configuration() == "host":
        forwarded_args = [args.daemon_action]
        if getattr(args, "follow", False):
            forwarded_args.append("--follow")
        if getattr(args, "force", False):
            forwarded_args.append("--force")
        success = _host_forward(
            "/home/iii/.local/bin/iii system daemon", forwarded_args
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        print(
            "Remote daemon systemd control is not forwarded over SSH. Use the runtime API service locally or an explicit SSH workflow."
        )
        exit(1)

    if args.daemon_action in {"stop", "restart"}:
        refusal = _daemon_stop_refusal(f"daemon_{args.daemon_action}", force=bool(getattr(args, "force", False)))
        if refusal is not None:
            print(refusal)
            exit(1)

    if args.daemon_action in {"start", "stop", "restart", "status"}:
        result = subprocess.run(
            _systemctl_command(args.daemon_action, service_name),
            check=False,
        )
        exit(result.returncode)

    if args.daemon_action == "logs":
        command = _journalctl_command("-u", service_name)
        if args.follow:
            command.append("-f")
        result = subprocess.run(command, check=False)
        exit(result.returncode)

    raise RuntimeError(f"Unknown daemon action: {args.daemon_action}")


def _daemon_stop_refusal(operation: str, *, force: bool) -> str | None:
    """Why the daemon must not stop now (refused in flight), or None.

    systemd stops the daemon, so the daemon is asked first (``lifecycle_check``):
    on real and opti_track it refuses while PX4 reports the aircraft armed or
    in the air; ``--force`` overrides only a state PX4 has not reported. A
    daemon that is not running has nothing to protect; one that does not
    answer leaves the state unknown, which --force overrides.
    """
    client = _local_client()
    if not client.socket_path.exists():
        return None
    from .lifecycle_progress import new_operation_id

    try:
        # Announced: the daemon logs who asks for its stop and the flight it
        # closes names them (docs/flight-data.md "Requests").
        client.lifecycle_check(operation, force=force, announce=True, operation_id=new_operation_id())
    except ConnectionRefusedError:
        return None
    except RuntimeError as exc:
        response = getattr(exc, "response", None)
        if isinstance(response, dict) and getattr(exc, "code", None):
            lines = [str(exc)]
            if response.get("overridable"):
                lines.append("Pass --force to override a vehicle state PX4 has not reported "
                             "(never an armed or flying aircraft).")
            return "\n".join(lines)
        if force:
            return None
        return (f"The system daemon did not answer the in-flight check ({exc}), so the aircraft's state is "
                "unknown. Pass --force when you know the aircraft is disarmed on the ground.")
    except OSError as exc:
        if force:
            return None
        return (f"The system daemon could not be asked ({exc}), so the aircraft's state is unknown. "
                "Pass --force when you know the aircraft is disarmed on the ground.")
    return None


def kill_session(args):
    del args
    if _configuration() == "host":
        success = _host_forward("/home/iii/.local/bin/iii system kill-session", [])
        exit(0 if success else 1)
    if _configuration() == "remote":
        print(
            "Remote tmux session control is not forwarded through runtime-control commands. Use an explicit SSH workflow."
        )
        exit(1)

    # The daemon refuses while the newest PX4 log downloads; killing the
    # session would cut it. A daemon that is not running has nothing to refuse.
    client = _local_client()
    if client.ping():
        try:
            client._request({"command": "kill_session"}, timeout_sec=10.0)
        except RuntimeError as exc:
            print(str(exc))
            exit(1)
    success = TmuxHandler().kill_session(_session_name())
    exit(0 if success else 1)


def logs(args):
    follow = getattr(args, "follow", False)
    history = getattr(args, "history", False)
    lines = getattr(args, "lines", 200)
    if _configuration() == "host":
        success = _host_forward(
            f"/home/iii/.local/bin/iii system logs {args.entity_id}",
            _filter_args(
                [
                    "--follow" if follow else "",
                    "--history" if history else "",
                    "--lines",
                    str(lines),
                ]
            ),
        )
        exit(0 if success else 1)
    if _configuration() == "remote":
        seen = 0
        while True:
            response = _remote_log_tail(args.entity_id, lines=lines)
            rows = response.get("lines", [])
            new_rows = rows[seen:] if seen <= len(rows) else rows
            for row in new_rows:
                print(f"[{row.get('source_id', args.entity_id)}] {row.get('line', '')}")
            seen = len(rows)
            if not follow:
                exit(0)
            time.sleep(1.0)

    client = _local_client()
    if not client.ping():
        print("System daemon not running.")
        exit(1)
    if args.entity_id == "daemon":
        exit(_tail_file(client.daemon_log, follow, lines=lines))
    exit(
        _tail_latest_log(
            client.log_dir(args.entity_id),
            follow,
            history=history,
            lines=lines,
        )
    )


def initialize(parser):
    subparsers = parser.add_subparsers(
        dest="action",
        title="Actions",
        description="Available actions for system management",
    )

    start_parser = subparsers.add_parser("start", help="Starts the system")
    start_parser.set_defaults(func=start)
    start_parser.add_argument(
        "--skip-activate",
        action="store_true",
        help="Will only configure the system without activating it.",
    )
    start_parser.add_argument(
        "--select-nodes",
        nargs="+",
        default=[],
        help="Start the specified nodes.",
    ).completer = SelectNodesCompleter
    start_parser.add_argument(
        "--include-dependencies",
        action="store_true",
        help="Will also start selected nodes dependencies.",
    )

    stop_parser = subparsers.add_parser("stop", help="Stops the system")
    stop_parser.set_defaults(func=stop)
    stop_parser.add_argument(
        "--skip-cleanup",
        action="store_true",
        help="Will only deactivate the system without cleaning it up.",
    )
    stop_parser.add_argument(
        "--select-nodes",
        nargs="+",
        default=[],
        help="Stop the specified nodes.",
    ).completer = SelectNodesCompleter
    stop_parser.add_argument(
        "--include-dependencies",
        action="store_true",
        help="Will also stop selected nodes dependencies.",
    )
    stop_parser.add_argument("--force", action="store_true", help=FORCE_HELP)

    restart_parser = subparsers.add_parser("restart", help="Restarts the system")
    restart_parser.set_defaults(func=restart)
    restart_parser.add_argument(
        "--cold",
        action="store_true",
        help="Cleanup before starting again.",
    )
    restart_parser.add_argument(
        "--select-nodes",
        nargs="+",
        default=[],
        help="Restart the specified nodes.",
    ).completer = SelectNodesCompleter
    restart_parser.add_argument(
        "--include-dependencies",
        action="store_true",
        help="Will also restart selected nodes dependencies.",
    )
    restart_parser.add_argument("--force", action="store_true", help=FORCE_HELP)

    status_parser = subparsers.add_parser("status", help="Displays the system status")
    status_parser.set_defaults(func=status)
    status_parser.add_argument(
        "--watch", action="store_true", help="Refresh status continuously."
    )

    shutdown_parser = subparsers.add_parser(
        "shutdown", help="Shuts down the system runtime"
    )
    shutdown_parser.set_defaults(func=shutdown)
    shutdown_parser.add_argument(
        "--keep-session",
        action="store_true",
        help="Keep the tmux session after shutting down the full system runtime.",
    )
    shutdown_parser.add_argument(
        "--select-nodes",
        nargs="+",
        default=[],
        help="Shutdown the specified nodes.",
    ).completer = SelectNodesCompleter
    shutdown_parser.add_argument(
        "--include-dependencies",
        action="store_true",
        help="Will also shutdown selected nodes dependencies.",
    )
    shutdown_parser.add_argument("--force", action="store_true", help=FORCE_HELP)

    boot_parser = subparsers.add_parser("boot", help="Boots the system")
    boot_parser.set_defaults(func=boot)
    boot_parser.add_argument(
        "--attach",
        action="store_true",
        help="Attach to the tmux session after booting.",
    )
    boot_parser.add_argument(
        "--profile",
        choices=("sim", "real", "opti_track", "hil"),
        help="explicit cold runtime profile for this boot only",
    )

    progress_parser = subparsers.add_parser(
        "progress",
        help="Shows the running or latest lifecycle operation step by step (also one the GUI started)",
        description=(
            "Every boot, start, stop, restart, shutdown and service command is one operation of steps "
            "in the system daemon: shutting entities down, the boot-level entities starting and "
            "becoming ready, each node's lifecycle transitions, the result. This shows the running "
            "operation, else the latest; --follow follows it to its end."
        ),
    )
    progress_parser.set_defaults(func=progress)
    progress_parser.add_argument("--follow", action="store_true", help="Follow it until it ends.")
    progress_parser.add_argument("--operation", default=None, metavar="ID", help="This operation instead.")

    autoboot_parser = subparsers.add_parser(
        "autoboot",
        help="Shows or switches auto-boot: the daemon boots III (never the stack) when it starts",
        description=(
            "On a provisioned Pi (real, opti_track, hil) the system daemon boots III whenever it "
            "starts: power-on, a daemon restart, iii deploy dev, iii host provision. It never "
            "starts the stack. An explicit iii system shutdown holds III down through daemon "
            "restarts, deployments and provisioning until the next iii system boot or a power "
            "cycle: an OS reboot clears the hold. The switch is kept on the Pi and takes effect "
            "at the next daemon start."
        ),
    )
    # A persisted switch read at the next daemon start, no operation plan.
    autoboot_parser.set_defaults(func=autoboot, _iii_mutating=False)
    autoboot_parser.add_argument(
        "autoboot_action",
        nargs="?",
        choices=("on", "off", "status"),
        default="status",
        help="on (the default), off, or status (show it)",
    )

    attach_parser = subparsers.add_parser(
        "attach", help="Attaches to the system tmux session"
    )
    attach_parser.set_defaults(func=attach)

    list_nodes_parser = subparsers.add_parser(
        "list-nodes", help="Lists all managed nodes in the system"
    )
    list_nodes_parser.set_defaults(func=list_nodes)

    list_services_parser = subparsers.add_parser(
        "list-services", help="Lists all daemon-managed services"
    )
    list_services_parser.set_defaults(func=list_services)

    service_parser = subparsers.add_parser(
        "service", help="Controls daemon-managed services"
    )
    service_subparsers = service_parser.add_subparsers(
        dest="service_action", required=True
    )

    service_list_parser = service_subparsers.add_parser(
        "list", help="Lists daemon-managed services"
    )
    service_list_parser.set_defaults(func=service)

    for action in ("start", "stop", "restart"):
        service_action_parser = service_subparsers.add_parser(
            action, help=f"{action.capitalize()} a service"
        )
        service_action_parser.set_defaults(func=service)
        service_action_parser.add_argument(
            "service_id",
            help="Service identifier from the system specification.",
        ).completer = SelectServicesCompleter
        if action != "start":
            service_action_parser.add_argument("--force", action="store_true", help=FORCE_HELP)

    daemon_parser = subparsers.add_parser(
        "daemon", help="Controls the systemd-owned III daemon"
    )
    daemon_subparsers = daemon_parser.add_subparsers(
        dest="daemon_action", required=True
    )

    daemon_help = {
        "start": "Start the daemon",
        "stop": "Stop the daemon",
        "restart": "Restart the daemon",
        "status": "Show daemon status",
    }
    for action, help_text in daemon_help.items():
        daemon_action_parser = daemon_subparsers.add_parser(action, help=help_text)
        daemon_action_parser.set_defaults(func=daemon)
        if action in ("stop", "restart"):
            daemon_action_parser.add_argument("--force", action="store_true", help=FORCE_HELP)

    daemon_logs_parser = daemon_subparsers.add_parser(
        "logs", help="Shows daemon journal logs"
    )
    daemon_logs_parser.set_defaults(func=daemon)
    daemon_logs_parser.add_argument(
        "--follow", action="store_true", help="Follow daemon journal logs."
    )

    kill_session_parser = subparsers.add_parser(
        "kill-session", help="Kills the system tmux session"
    )
    kill_session_parser.set_defaults(func=kill_session)

    logs_parser = subparsers.add_parser("logs", help="Tails logs for a system entity")
    logs_parser.set_defaults(func=logs)
    logs_parser.add_argument(
        "entity_id", help="Entity identifier from the system specification."
    )
    logs_parser.add_argument(
        "--follow", action="store_true", help="Follow the latest log file."
    )
    logs_parser.add_argument(
        "--history",
        action="store_true",
        help="Show the accumulated process history instead of the current process run.",
    )
    logs_parser.add_argument(
        "--lines",
        type=int,
        default=200,
        help="Number of trailing log lines to print when not following.",
    )
