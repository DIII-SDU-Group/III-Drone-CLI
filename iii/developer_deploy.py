"""Direct, attended development deployment for the research aircraft.

This is deliberately a normal SSH/rsync workflow.  It is not a release
transport, receiver protocol, authorization token, or qualification gate.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
from time import monotonic, sleep as _sleep, time_ns
from typing import Any, Mapping, Sequence

from . import deploy_progress, host_resolution, mission_selection_reset, runtime_boot, vehicle_gate
from . import arming_lease
from .result import CommandResult, Finding, NextAction, Outcome
from .runtime_api_client import RuntimeApiClient


def _workspace() -> Path:
    current = Path.cwd().resolve()
    for candidate in (current, *current.parents):
        if (candidate / "deployment").is_dir() and (candidate / "src").is_dir():
            return candidate
    raise ValueError("run this command from the III workspace or one of its children")


def _dirty_source_components(workspace: Path) -> frozenset[str]:
    """Return direct ``src`` children with local changes in the workspace.

    A plain developer deployment is intentionally convenient, but it must not
    send an unrelated local experiment simply because it shares this workspace.
    Explicit ``--path`` remains the escape hatch for deploying a work-in-
    progress component on purpose.
    """

    completed = subprocess.run(
        [
            "git",
            "-C",
            str(workspace),
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--ignore-submodules=none",
        ],
        check=False,
        text=True,
        capture_output=True,
    )
    if completed.returncode:
        # A copied or freshly-created developer workspace may not have Git
        # metadata.  It remains deployable; there simply are no repository
        # changes available to exclude automatically.
        return frozenset()

    dirty: set[str] = set()
    for line in completed.stdout.splitlines():
        if len(line) < 4:
            continue
        paths = line[3:].split(" -> ")
        for path in paths:
            parts = Path(path).parts
            if len(parts) >= 2 and parts[0] == "src":
                dirty.add(parts[1])
    return frozenset(dirty)


def _default_source_paths(
    workspace: Path, *, include_dirty: bool = False
) -> tuple[Path, ...]:
    dirty_components = frozenset() if include_dirty else _dirty_source_components(workspace)
    # Keep workspace-owned operational scripts on the same direct-deploy road
    # as setup, tools, and deployment.  HIL/field drivers live here and must
    # not silently remain stale on the Pi when ``iii deploy dev --build`` is
    # used.
    sources = [
        workspace / relative
        for relative in ("setup", "scripts", "tools", "deployment")
    ]
    source_root = workspace / "src"
    sources.extend(
        component
        for component in sorted(source_root.iterdir())
        if component.name not in dirty_components and component.name != ".git"
    )
    return tuple(sources)


def _source_paths(
    workspace: Path, requested: Sequence[str], *, include_dirty: bool = False
) -> tuple[Path, ...]:
    if not requested:
        return _default_source_paths(workspace, include_dirty=include_dirty)

    raw_paths = tuple(requested)
    resolved: list[Path] = []
    for raw in raw_paths:
        candidate = (workspace / raw).resolve()
        try:
            candidate.relative_to(workspace)
        except ValueError as exc:
            raise ValueError(f"--path must remain inside {workspace}: {raw}") from exc
        if not candidate.exists():
            raise ValueError(f"deployment path does not exist: {raw}")
        # The host's flight data is the only copy of unpulled flights; a
        # mirrored sync would replace it with this computer's.
        if candidate == workspace / "flight-data" or (workspace / "flight-data") in candidate.parents:
            raise ValueError(f"flight data is never deployed: {raw}")
        resolved.append(candidate)
    return tuple(resolved)


def _workspace_version(workspace: Path) -> dict[str, Any]:
    """The tree being built or deployed (``iii_drone_contracts.software_version``).

    A dirty tree is normal in the field: recorded, never refused.
    """
    if not (workspace / ".git").exists():
        return {"available": False, "error": f"{workspace} is not a git workspace"}
    try:
        from iii_drone_contracts.software_version import workspace_version
    except ImportError as exc:
        return {"available": False, "error": f"the installed iii_drone_contracts cannot read it ({exc}); "
                                             "reinstall the CLI"}
    try:
        return workspace_version(workspace)
    except Exception as exc:  # a version that cannot be read never stops a deployment
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}


BUILD_STAMP_NAME = "iii-build-stamp.json"
DEPLOYMENT_STAMP = ".iii-deployment"


def _write_build_stamp(cross_install: Path, version: Mapping[str, Any]) -> None:
    """``install/iii-build-stamp.json``: the tree the install was cross-built from.

    It travels with the install (the install sync), so the Pi's flights name
    what was built even when a later deployment synchronized another tree.
    """
    stamp = {
        "schema": "iii.build-stamp/v1",
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "built_on": os.uname().nodename,
        "version": dict(version),
    }
    path = cross_install / BUILD_STAMP_NAME
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(stamp, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


# Runs on the Pi with its python3: merges the deployment into the stamp the
# system daemon copies into every flight (docs/flight-data.md "Software").
_STAMP_MAIN = r"""
def _main():
    import base64, json, os, sys
    workspace, payload = sys.argv[1], sys.argv[2]
    deployment = json.loads(base64.b64decode(payload).decode("utf-8"))
    directory = os.path.join(workspace, ".iii-deployment")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "stamp.json")
    try:
        with open(path, encoding="utf-8") as stream:
            previous = json.load(stream)
    except (OSError, ValueError):
        previous = {}
    stamp = merge_stamp(previous, deployment)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(stamp, indent=1, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    with open(os.path.join(directory, "history.jsonl"), "a", encoding="utf-8") as stream:
        stream.write(json.dumps(deployment, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    print("deployment stamp:", stamp["deployment"]["version"].get("describe") or "unknown")

_main()
"""


def _deployment_stamp_command(remote_workspace: str, deployment: Mapping[str, Any]) -> str:
    """The Pi-side command writing ``<workspace>/.iii-deployment/stamp.json``."""
    import base64
    import inspect

    from iii_drone_contracts import software_version

    script = (
        f"from typing import Any, Mapping\nSTAMP_SCHEMA = {software_version.STAMP_SCHEMA!r}\n"
        + inspect.getsource(software_version.merge_stamp)
        + _STAMP_MAIN
    )
    payload = base64.b64encode(json.dumps(deployment, sort_keys=True).encode("utf-8")).decode("ascii")
    return shlex.join(["python3", "-c", script, remote_workspace, payload])


def _cross_output_dir(environment: Mapping[str, str], workspace: Path) -> Path:
    configured = environment.get("III_CROSS_OUTPUT_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return workspace / ".cache" / "iii" / "arm64-cross"


def _receipt_root(environment: Mapping[str, str], workspace: Path) -> Path:
    configured = environment.get("III_DEVELOPER_DEPLOY_RECEIPTS")
    if configured:
        return Path(configured).expanduser().resolve()
    state_home = Path(environment.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return state_home / "iii" / "developer-deployments"


def _write_receipt(
    root: Path, receipt: Mapping[str, Any]
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    stamp = str(receipt.get("receipt_id") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ"))
    destination = root / f"developer-deploy-{stamp}.json"
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=root,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    except BaseException:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return destination


class _Progress:
    """Best-effort stream for progress written outside a running child."""

    def __init__(self, stream: Any):
        self.stream = stream
        self.enabled = stream is not None

    @property
    def raw_stream(self) -> Any:
        return self.stream if self.enabled else None

    def disable(self) -> None:
        self.enabled = False

    def write(self, value: str) -> None:
        if not self.enabled:
            return
        try:
            self.stream.write(value)
            self.flush()
        except (OSError, ValueError):
            self.disable()

    def flush(self) -> None:
        if not self.enabled:
            return
        try:
            self.stream.flush()
        except (OSError, ValueError):
            self.disable()


def _tail(path: Path, limit: int = 4000, *, start_offset: int = 0) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(start_offset, size - limit))
            text = stream.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    # rsync redraws its progress with carriage returns; the diagnostic keeps
    # only the last drawing of each line (the log keeps everything).
    return re.sub(r"[^\n]*\r(?!\n)", "", text)


def _process_group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stop_process_group(child: subprocess.Popen[Any]) -> None:
    """Stop only the isolated session created for this command and reap it."""

    try:
        previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:
        previous_sigint = None
    process_group = child.pid
    try:
        try:
            os.killpg(process_group, signal.SIGTERM)
        except ProcessLookupError:
            pass
        cleanup_deadline = monotonic() + 1.5
        while _process_group_exists(process_group) and monotonic() < cleanup_deadline:
            child.poll()  # Reap an exited direct child while descendants settle.
            _sleep(0.05)
        if _process_group_exists(process_group):
            try:
                os.killpg(process_group, signal.SIGKILL)
            except ProcessLookupError:
                pass
            kill_deadline = monotonic() + 0.5
            while _process_group_exists(process_group) and monotonic() < kill_deadline:
                child.poll()
                _sleep(0.02)
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
    finally:
        if previous_sigint is not None:
            signal.signal(signal.SIGINT, previous_sigint)


def _run(
    command: Sequence[str],
    *,
    dry_run: bool,
    stage: str,
    log_root: Path,
    log_path: Path | None = None,
    append_log: bool = False,
    progress: Any = None,
    heartbeat_seconds: float = 20.0,
    timeout_seconds: float | None = None,
    monitor: Any = None,
) -> dict[str, Any]:
    """Run one command with its output in a log file.

    ``progress`` receives a plain heartbeat line every 20 s; ``monitor`` (see
    ``iii.deploy_progress``) is polled while the command runs to read its log
    and is closed once after it ended. A failing monitor is dropped, never the
    command.
    """

    if dry_run:
        return {"command": list(command), "returncode": None, "stdout": "", "stderr": ""}
    log_root.mkdir(parents=True, exist_ok=True)
    log_path = log_path or log_root / f"command-{time_ns()}.log"
    started = monotonic()
    interrupted = False
    timed_out = False
    with log_path.open("ab" if append_log else "wb") as log:
        command_log_start = log.tell()
        progress_error = None
        deferred_sigint = False
        previous_sigint = None
        sigint_handler_may_be_installed = False
        child: subprocess.Popen[Any] | None = None

        def defer_sigint(_signum: int, _frame: Any) -> None:
            nonlocal deferred_sigint
            deferred_sigint = True

        try:
            try:
                previous_sigint = signal.getsignal(signal.SIGINT)
                sigint_handler_may_be_installed = True
                signal.signal(signal.SIGINT, defer_sigint)
            except ValueError:
                # Signal handlers can only be installed from the main thread;
                # the CLI invokes deployment there.
                sigint_handler_may_be_installed = False
            try:
                child = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as exc:
                if deferred_sigint:
                    raise KeyboardInterrupt() from exc
                diagnostic = f"could not start command: {exc}"
                log.write((diagnostic + "\n").encode("utf-8", errors="replace"))
                return {
                    "command": list(command),
                    "returncode": 127,
                    "stdout": "",
                    "stderr": diagnostic,
                    "log": str(log_path),
                    "interrupted": False,
                }
            finally:
                if sigint_handler_may_be_installed:
                    signal.signal(signal.SIGINT, previous_sigint)
                    sigint_handler_may_be_installed = False

            # Popen has returned and child is now registered for cleanup. A
            # launch-window Ctrl-C is replayed only inside this owned region.
            if deferred_sigint:
                raise KeyboardInterrupt()

            def poll_monitor() -> None:
                nonlocal monitor
                if monitor is None:
                    return
                try:
                    monitor.poll()
                except Exception:  # noqa: BLE001 - progress never fails a deployment
                    monitor = None

            while child.poll() is None:
                if timeout_seconds is not None and monotonic() - started >= timeout_seconds:
                    timed_out = True
                    _stop_process_group(child)
                    returncode = 124
                    break
                _sleep(min(0.25, heartbeat_seconds))
                poll_monitor()
                elapsed = monotonic() - started
                if child.poll() is None and progress is not None and elapsed >= heartbeat_seconds:
                    progress.write(f"  … {stage} still running ({int(elapsed)}s elapsed)\n")
                    progress.flush()
                    heartbeat_seconds += 20.0
            if not timed_out:
                returncode = child.returncode
        except KeyboardInterrupt:
            interrupted = True
            if child is not None:
                _stop_process_group(child)
            returncode = 130
        except (OSError, ValueError) as exc:
            progress_error = f"progress stream failed: {exc}"
            if child is not None:
                _stop_process_group(child)
            returncode = 125
        finally:
            if sigint_handler_may_be_installed:
                signal.signal(signal.SIGINT, previous_sigint)
            log.flush()
            if monitor is not None:
                try:
                    monitor.close(returncode if child is not None else None)
                except Exception:  # noqa: BLE001 - progress never fails a deployment
                    pass
    diagnostic = _tail(log_path, start_offset=command_log_start)
    if progress_error:
        diagnostic = f"{diagnostic.rstrip()}\n{progress_error}".lstrip()
    return {
        "command": list(command),
        "returncode": returncode,
        "stdout": "",
        "stderr": diagnostic,
        "log": str(log_path),
        "interrupted": interrupted,
        "timed_out": timed_out,
        "elapsed_seconds": round(monotonic() - started, 3),
        **({"progress_error": progress_error} if progress_error else {}),
    }


def _run_status(command: Sequence[str]) -> dict[str, Any]:
    """Capture read-only status output with its historical stream semantics."""

    completed = subprocess.run(command, check=False, text=True, capture_output=True)
    return {
        "command": list(command),
        "returncode": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
    }


def _reachable_canonical_peer(
    host: str,
    *,
    dry_run: bool,
    run_lookup: Any,
    note: Any = None,
) -> str | None:
    """Resolve and probe one IPv4 peer for the canonical multi-homed Pi name.

    When mDNS does not answer, a short retry follows and then the address the
    name last resolved to; the reachable peer is remembered for that purpose.
    """

    if dry_run or host.lower().rstrip(".") != "iii.local":
        return None
    resolver = (
        "import json,socket,sys; "
        "print(json.dumps(list(dict.fromkeys(item[4][0] for item in "
        "socket.getaddrinfo(sys.argv[1],22,socket.AF_INET,socket.SOCK_STREAM)))))"
    )
    completed = run_lookup(
        [sys.executable, "-c", resolver, host],
        "Pi peer DNS lookup",
        timeout_seconds=8.0,
    )
    if completed.get("interrupted"):
        return None
    if completed.get("returncode") != 0:
        if completed.get("timed_out"):
            completed["stderr"] = "IPv4 lookup exceeded the 8-second timeout"
        reason = completed.get("stderr", "").strip()
        try:
            resolved = host_resolution.resolve(host, note=note)
        except host_resolution.HostResolutionError as exc:
            raise ValueError(
                f"Could not resolve {host} to IPv4 addresses: {reason or 'lookup failed'}. {exc}"
            ) from exc
        # The lookup stage stays in the receipt, marked as recovered.
        if resolved.fallback_address is not None:
            completed["recovered"] = (
                f"used {resolved.fallback_address}, the last known address of {host}"
            )
            return resolved.fallback_address
        completed["recovered"] = f"a retried lookup resolved {host}"
        candidates = list(resolved.addresses)
    else:
        try:
            candidates = json.loads(Path(completed["log"]).read_text(encoding="utf-8"))
        except (KeyError, OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Could not read IPv4 addresses for {host}: {exc}") from exc
    attempted: set[str] = set()
    for peer in candidates:
        if not isinstance(peer, str) or peer in attempted:
            continue
        attempted.add(peer)
        try:
            with socket.create_connection((peer, 22), timeout=0.75):
                host_resolution.remember(host, peer)
                return peer
        except OSError:
            continue
    raise ValueError(f"No reachable IPv4 address for {host} on SSH port 22")


def _deploy_ssh_options(host: str, peer: str | None) -> tuple[str, ...]:
    options = ["-o", "ConnectTimeout=8", "-o", "ConnectionAttempts=1"]
    if peer is not None:
        options.extend(["-o", f"HostName={peer}", "-o", f"HostKeyAlias={host}"])
    return tuple(options)


def _remote_command(
    target: str, command: str, *, ssh_options: Sequence[str] = ()
) -> list[str]:
    return ["ssh", *ssh_options, target, command]


PARAMETER_SETS_SOURCE = "src/III-Drone-Configuration/config/parameter_sets"

# What the live line says while a stage runs.
_STAGE_ACTIVITY = {
    "Pi peer DNS lookup": "looking up the Pi's addresses",
    "Pi workspace setup": "preparing the Pi workspace",
    "Pi CLI install": "installing the iii CLI on the Pi",
    "deployment stamp": "writing the deployment stamp on the Pi",
    mission_selection_reset.STAGE: mission_selection_reset.ACTIVITY,
    "restart": "restarting the PX4 link, the system daemon and the Runtime API",
    "boot": "waiting for the system daemon to boot III",
    "parameter sync": "setting the Pi's living parameters to the tracked default",
}


def _parameter_sync_command(remote_workspace: str, *, force: bool = False) -> str:
    """Set the provisioned profile's living parameters to the tracked default on the Pi.

    ``force`` only when no fresh vehicle reading arrived after the restart
    (``runtime_boot.wait_for_parameter_gate``); ``iii config sync --force``
    still refuses an aircraft reported armed or in flight.
    """

    workspace = shlex.quote(remote_workspace)
    return "bash -lc " + shlex.quote(
        "set -e; "
        "profile=$(sed -n 's/^III_SYSTEM_PROFILE=//p' /etc/iii/runtime.env | head -n 1); "
        'test -n "$profile" || { echo "the Pi has no provisioned runtime profile" >&2; exit 1; }; '
        f'source {workspace}/setup/setup_"$profile".bash; '
        "export CLI_CONFIGURATION=dev; "
        f'exec {workspace}/tools/III-Drone-CLI/bin/iii config sync --profile "$profile" '
        "--mode defaults " + ("--force " if force else "") + "--confirm --non-interactive"
    )


def _pi_cli_install_command(remote_workspace: str) -> str:
    """Build an idempotent Pi-side CLI install and PATH verification."""

    source = f"{remote_workspace}/tools/III-Drone-CLI/bin/iii"
    quoted_source = shlex.quote(source)
    return (
        "set -e; "
        f"if [ ! -f {quoted_source} ] || [ ! -x {quoted_source} ]; then "
        f"printf '%s\\n' {shlex.quote(f'III CLI source is missing or not executable: {source}')} >&2; "
        "exit 31; fi; "
        'mkdir -p -- "$HOME/.local/bin"; '
        f"sudo ln -sfnT -- {quoted_source} /usr/local/bin/iii; "
        f'ln -sfnT -- {quoted_source} "$HOME/.local/bin/iii"; '
        "test \"$(command -v iii)\" = /usr/local/bin/iii; "
        "iii --help >/dev/null"
    )


def _arming_stage(state: dict[str, Any], stage: str) -> None:
    """The arming lease follows the stages: renewed before each, ended by the restart (D4)."""

    lease = state.get("arming_lease")
    if lease is None:
        return
    if stage == "restart":
        # The restart stops the Runtime API and the arming authority: the
        # hold ends with them (nothing holds arming while III is down).
        lease.forget()
    elif lease.owner is not None:
        lease.renew(f"iii deploy dev: {stage}")
    state["arming_hold"] = lease.note()


def _take_arming_lease(state: dict[str, Any], api_host: str, progress: Any) -> None:
    """Hold arming from right after the vehicle gate until the restart (arming audit D4)."""

    lease = arming_lease.for_host(
        api_host, name="deploy_dev", reason="iii deploy dev: synchronizing the Pi before its restart",
    ).take()
    state["arming_lease"] = lease
    state["arming_hold"] = lease.note()
    if progress is not None:
        progress.write(f"[{'done' if lease.held else 'note'}] arming hold: {lease.detail}\n")
        progress.flush()


def _stage_runner(
    *,
    state: dict[str, Any],
    progress: _Progress,
    view: Any,
    logs: Path,
    dry_run: bool,
) -> Any:
    """One stage at a time: its log, live progress, ``[start]``/``[done]`` lines, result.

    Shared by ``iii deploy dev`` and ``iii deploy build`` so both show the same
    progress and record the same per-stage results in ``state["results"]``.
    """

    def run_stage(
        command: Sequence[str],
        stage: str,
        *,
        timeout_seconds: float | None = None,
        monitor_factory: Any = None,
    ) -> dict[str, Any]:
        _arming_stage(state, stage)
        log_path = logs / f"command-{time_ns()}.log"
        state.update(
            current_stage=stage,
            current_command=list(command),
            current_log=str(log_path),
        )
        if progress is not None and not dry_run:
            progress.write(f"[start] {stage} log={log_path}\n")
            progress.flush()
        monitor = None
        if not dry_run:
            view.enabled = view.enabled and progress.enabled
            monitor = (
                monitor_factory(view, log_path)
                if monitor_factory is not None
                else deploy_progress.StageMonitor(view, _STAGE_ACTIVITY.get(stage, stage))
            )
        stage_started = monotonic()
        result = _run(
            command,
            dry_run=dry_run,
            stage=stage,
            log_root=logs,
            log_path=log_path,
            # A terminal shows the live line instead of the plain heartbeat.
            progress=progress.raw_stream if not dry_run and not view.live else None,
            timeout_seconds=timeout_seconds,
            monitor=monitor,
        )
        elapsed = monotonic() - stage_started
        result.setdefault("stage", stage)
        result.setdefault("elapsed_seconds", round(elapsed, 3))
        detail = None
        if monitor is not None:
            try:
                summary = monitor.summary()
                detail = monitor.done_detail()
            except Exception:  # noqa: BLE001 - progress never fails a deployment
                summary = None
            if summary is not None:
                result["progress"] = summary
        try:
            state["results"].append(result)
        finally:
            # List append is atomic. Clear the active marker even if Ctrl-C
            # lands immediately after it, so the receipt cannot repeat the
            # completed command as a second interrupted command.
            state.update(current_command=[], current_log=None)
        if result.get("progress_error"):
            progress.disable()
        if progress is not None and not dry_run:
            status = "interrupted" if result.get("interrupted") else (
                "done" if result["returncode"] == 0 else "fail"
            )
            progress.write(
                f"[{status}] {stage} \u2014 {deploy_progress.short_duration(elapsed)}"
                + (f", {detail}" if detail and status == "done" else "")
                + "\n"
            )
            if status == "fail":
                reason = result.get("stderr", "").strip().splitlines()
                progress.write(
                    f"  exit={result['returncode']} command={shlex.join(command)}"
                    + (f"; log={result['log']}" if result.get("log") else "")
                    + (f"; detail={reason[-1]}" if reason else "")
                    + "\n"
                )
            progress.flush()
        state.update(current_stage=None, current_command=[], current_log=None)
        return result

    return run_stage


def _cross_build_command(
    workspace: Path, cross_output: Path, *, parallel_workers: int | None = None
) -> list[str]:
    """The ARM64 cross-build of ``iii deploy dev --build`` and ``iii deploy build``."""

    command = [
        str(workspace / "scripts" / "build" / "cross_compile_arm64.sh"),
        "--workspace",
        str(workspace),
        "--output-dir",
        str(cross_output),
    ]
    if parallel_workers is not None:
        command.extend(("--parallel-workers", str(parallel_workers)))
    return command


def _cross_build(
    run_stage: Any,
    *,
    environment: Mapping[str, str],
    workspace: Path,
    cross_output: Path,
    results: list[dict[str, Any]],
    dry_run: bool,
    parallel_workers: int | None = None,
    version: Mapping[str, Any] | None = None,
) -> bool:
    """Cross-build the Pi's ARM64 runtime and Micro XRCE-DDS agent on this computer.

    The one build path of ``iii deploy dev --build`` and ``iii deploy build``:
    the same script, builder image, resource caps, output and ccache
    directories, and live progress. True when the install tree is ready; a
    failure is the last entry of ``results``.
    """

    cross_install = cross_output / "install"
    command = _cross_build_command(
        workspace, cross_output, parallel_workers=parallel_workers
    )
    receipt_root = _receipt_root(environment, workspace)

    def cross_build_monitor(view: Any, log_path: Path) -> Any:
        return deploy_progress.CrossBuildMonitor(
            view,
            "cross-build",
            log_path,
            0,
            colcon_log_root=cross_output / "log",
            timings_path=receipt_root / deploy_progress.TIMINGS_FILENAME,
        )

    run_stage(command, "cross-build", monitor_factory=cross_build_monitor)
    if results[-1]["returncode"] not in {0, None}:
        return False
    if not dry_run and not (cross_install / "setup.bash").is_file():
        results.append({
            "command": command,
            "returncode": 31,
            "stdout": "",
            "stderr": f"cross-build output is missing {cross_install / 'setup.bash'}",
            "stage": "cross-build output validation",
        })
        return False
    if not dry_run:
        _write_build_stamp(cross_install, version if version is not None else _workspace_version(workspace))
    return True


def deploy(args: argparse.Namespace) -> CommandResult:
    state: dict[str, Any] = {"results": []}
    setattr(args, "_iii_deploy_state", state)
    try:
        return _deploy(args, state)
    except KeyboardInterrupt:
        try:
            previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
        except ValueError:
            previous_sigint = None
        try:
            return _interrupted_result(args, state)
        finally:
            if previous_sigint is not None:
                signal.signal(signal.SIGINT, previous_sigint)
    finally:
        # A deploy that ended before its restart releases its arming hold
        # (the restart itself ends it with the Runtime API).
        lease = state.get("arming_lease")
        if lease is not None and lease.owner is not None:
            lease.release()
        delattr(args, "_iii_deploy_state")


def _interrupted_result(
    args: argparse.Namespace, state: dict[str, Any]
) -> CommandResult:
    workspace = state.get("workspace")
    if workspace is None:
        try:
            workspace = _workspace()
        except ValueError:
            workspace = Path.cwd().resolve()
    target = state.get("target", f"{args.user}@{args.host}")
    remote_workspace = state.get(
        "remote_workspace", args.remote_workspace.rstrip("/")
    )
    sources = state.get("sources", ())
    results = state.setdefault("results", [])
    stage = state.get("current_stage") or "between deployment stages"
    interrupted_result = {
        "command": state.get("current_command", []),
        "returncode": 130,
        "stdout": "",
        "stderr": f"interrupted during {stage}",
        "log": state.get("current_log"),
        "interrupted": True,
        "stage": stage,
    }
    if (
        not results
        or not results[-1].get("interrupted")
        or results[-1].get("stage") != stage
    ):
        results.append(interrupted_result)
    return _result(
        args,
        workspace,
        target,
        remote_workspace,
        sources,
        bool(getattr(args, "_iii_dry_run", False)),
        results,
        cross_install=state.get("cross_install"),
        interrupted_stage=stage,
    )


def _deploy(args: argparse.Namespace, state: dict[str, Any]) -> CommandResult:
    """Synchronize an editable workspace using ordinary SSH and rsync."""

    environment = getattr(args, "_iii_environment", os.environ)
    dry_run = bool(getattr(args, "_iii_dry_run", False))
    workspace = _workspace()
    state["workspace"] = workspace
    try:
        sources = _source_paths(workspace, args.path, include_dirty=bool(args.build))
        if getattr(args, "parameters", "keep") == "defaults":
            # The Pi sets its living parameters from this source default, so
            # it travels even when the configuration component is left out.
            tracked = workspace / PARAMETER_SETS_SOURCE
            if not any(tracked == source or source in tracked.parents for source in sources):
                sources = (*sources, tracked)
    except ValueError as exc:
        return CommandResult(
            command="iii deploy dev",
            outcome=Outcome.USAGE_ERROR,
            summary="The requested developer deployment paths are invalid.",
            code="III_DEVELOPER_DEPLOY_USAGE_ERROR",
            findings=(Finding("III_DEVELOPER_DEPLOY_USAGE_ERROR", str(exc), field="path"),),
        )

    target = f"{args.user}@{args.host}"
    remote_workspace = args.remote_workspace.rstrip("/")
    state.update(target=target, remote_workspace=remote_workspace, sources=sources)
    # The tree this deployment sends (and builds), read before anything runs:
    # the Pi's flights record it (docs/flight-data.md "Software").
    version = _workspace_version(workspace) if not dry_run else {"available": False, "error": "dry run"}
    state["version"] = version
    if not remote_workspace.startswith("/"):
        return CommandResult(
            command="iii deploy dev",
            outcome=Outcome.USAGE_ERROR,
            summary="The remote workspace must be an absolute path.",
            code="III_DEVELOPER_DEPLOY_USAGE_ERROR",
            findings=(
                Finding(
                    "III_DEVELOPER_DEPLOY_USAGE_ERROR",
                    "--remote-workspace must be absolute",
                    field="remote_workspace",
                ),
            ),
        )

    progress_stream = getattr(args, "_iii_progress_stream", None)
    progress = _Progress(progress_stream)
    if progress is not None:
        progress.write(
            f"deploy dev{' preview' if dry_run else ''}: target={target} workspace={workspace} plan="
            f"{len(sources)} source paths"
            f"{' + cross-build/install' if args.build else ''}"
            " + Pi CLI installation + restart\n"
        )
        progress.flush()
    logs = _receipt_root(environment, workspace) / "logs"
    # One live line on a terminal; plain event lines otherwise; nothing for JSON.
    view = deploy_progress.LiveView(None if dry_run else progress_stream)
    state.update(started=monotonic(), view=view)

    run_stage = _stage_runner(
        state=state, progress=progress, view=view, logs=logs, dry_run=dry_run
    )

    results: list[dict[str, Any]] = state["results"]
    cross_install: Path | None = None
    state["cross_install"] = None
    peer: str | None = None
    if not dry_run and args.host.lower().rstrip(".") == "iii.local":
        if progress is not None:
            progress.write("[start] Pi peer selection host=iii.local\n")
            progress.flush()
        state["current_stage"] = "Pi peer selection"

        def run_peer_lookup(
            command: Sequence[str], stage: str, **kwargs: Any
        ) -> dict[str, Any]:
            result = run_stage(command, stage, **kwargs)
            # Keep the receipt stage accurate through the socket probe. Preserve
            # the DNS stage if Ctrl-C stopped the resolver child.
            state["current_stage"] = (
                stage if result.get("interrupted") else "Pi peer selection"
            )
            return result

        try:
            peer = _reachable_canonical_peer(
                args.host,
                dry_run=dry_run,
                run_lookup=run_peer_lookup,
                note=progress.raw_stream,
            )
            if results and results[-1].get("interrupted"):
                return _result(
                    args, workspace, target, remote_workspace, sources, dry_run, results
                )
        except KeyboardInterrupt:
            raise
        except ValueError as exc:
            if not results or results[-1].get("returncode") in {0, None}:
                results.append({
                    "command": ["probe", "iii.local:22"],
                    "returncode": 1,
                    "stdout": "",
                    "stderr": str(exc),
                    "stage": "Pi peer selection",
                })
            else:
                # The failed lookup's receipt carries the actionable reason;
                # a retry that resolved no reachable peer did not recover it.
                results[-1]["stderr"] = str(exc)
                results[-1].pop("recovered", None)
            state["current_stage"] = None
            if progress is not None:
                progress.write(f"[fail] Pi peer selection: {exc}\n")
                progress.flush()
            return _result(
                args, workspace, target, remote_workspace, sources, dry_run, results
            )
        state["current_stage"] = None
        if progress is not None:
            progress.write(f"[done] Pi peer selection peer={peer}\n")
            progress.flush()
    if peer is None and not dry_run:
        # Another .local name: its last known address when it does not resolve.
        peer = host_resolution.resolve(args.host, note=progress.raw_stream).fallback_address
    ssh_options = _deploy_ssh_options(args.host, peer)
    rsync_ssh = "--rsh=" + shlex.join(["ssh", *ssh_options])

    def gate_rejection(stage: str) -> CommandResult | None:
        """Deployment replaces the runtime's files and restarts its services."""

        if dry_run:
            return None
        state["current_stage"] = stage
        gate = vehicle_gate.evaluate(
            args.host,
            args.user,
            force=bool(getattr(args, "force", False)),
            ssh_options=ssh_options,
            api_host=peer,
        )
        state.update(
            current_stage=None,
            vehicle_gate=gate.as_dict(),
            vehicle_gate_at=datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        )
        if progress is not None:
            progress.write(
                f"[{'done' if gate.allowed else 'fail'}] {stage}: {gate.reason}\n"
            )
            progress.flush()
        if gate.allowed:
            return None
        return vehicle_gate.rejection("iii deploy dev", gate, target=target)

    rejected = gate_rejection("vehicle gate")
    if rejected is not None:
        return rejected
    if not args.build and not dry_run:
        # Right after the gate (with --build, after the gate that follows the
        # cross-build, before the Pi is touched).
        _take_arming_lease(state, peer or args.host, progress)
    if args.build:
        cross_output = _cross_output_dir(environment, workspace)
        cross_install = cross_output / "install"
        state["cross_install"] = cross_install
        if not _cross_build(
            run_stage,
            environment=environment,
            workspace=workspace,
            cross_output=cross_output,
            results=results,
            dry_run=dry_run,
            version=version,
        ):
            return _result(
                args,
                workspace,
                target,
                remote_workspace,
                sources,
                dry_run,
                results,
                cross_install=cross_install,
            )

    setup = _remote_command(
        target, f"mkdir -p -- {shlex.quote(remote_workspace)}", ssh_options=ssh_options
    )
    run_stage(setup, "Pi workspace setup")
    if results[-1]["returncode"] not in {0, None}:
        return _result(
            args,
            workspace,
            target,
            remote_workspace,
            sources,
            dry_run,
            results,
            cross_install=cross_install,
        )

    if args.build:
        # The build took minutes; judge the aircraft again before touching the Pi.
        rejected = gate_rejection("vehicle gate before synchronization")
        if rejected is not None:
            return rejected
        if not dry_run:
            _take_arming_lease(state, peer or args.host, progress)

    _arming_stage(state, "source sync")
    source_log = logs / f"source-sync-{time_ns()}.log"
    state.update(
        current_stage="source sync",
        current_command=[],
        current_log=str(source_log),
    )
    if progress_stream is not None and not dry_run:
        progress.write(f"[start] source sync ({len(sources)} paths) log={source_log}\n")
        progress.flush()
    synced = 0
    source_totals = deploy_progress.SyncTotals()
    source_started = monotonic()
    for source in sources:
        relative = source.relative_to(workspace).as_posix()
        destination = f"{target}:{remote_workspace}/{relative}"
        command = ["rsync", "-az", "--itemize-changes"]
        if args.mirror:
            command.append("--delete")
        command.append(rsync_ssh)
        command.append("--info=progress2")
        command.extend(
            [
            "--exclude=.git",
            "--exclude=__pycache__",
            "--exclude=.pytest_cache",
            "--exclude=*.pyc",
            "--exclude=build",
            "--exclude=install",
            "--exclude=log",
            ]
        )
        if source.is_dir():
            command.extend([f"{source}/", f"{destination}/"])
        else:
            command.extend([str(source), destination])
        state.update(current_command=list(command), current_log=str(source_log))
        source_monitor = None
        if not dry_run:
            source_monitor = deploy_progress.RsyncMonitor(
                view,
                "source sync",
                source_log,
                deploy_progress.file_size(source_log),
                label=f"{synced + 1}/{len(sources)} {relative}",
                totals=source_totals,
                stage_started=source_started,
            )
        source_result = _run(
            command,
            dry_run=dry_run,
            stage="source sync",
            log_root=logs,
            log_path=source_log,
            append_log=True,
            progress=progress.raw_stream if not dry_run and not view.live else None,
            monitor=source_monitor,
        )
        source_result.setdefault("stage", "source sync")
        if source_monitor is not None:
            source_result["progress"] = source_monitor.summary()
        try:
            results.append(source_result)
        finally:
            state.update(current_command=[], current_log=None)
        if source_result.get("progress_error"):
            progress.disable()
        if results[-1]["returncode"] not in {0, None}:
            if progress_stream is not None and not dry_run:
                failure = results[-1]
                reason = failure.get("stderr", "").strip().splitlines()
                label = "interrupted" if failure.get("interrupted") else "fail"
                progress.write(
                    f"[{label}] source sync ({synced}/{len(sources)} paths)\n"
                    f"  exit={failure['returncode']} command={shlex.join(command)}"
                    + (f"; log={failure['log']}" if failure.get("log") else "")
                    + (f"; detail={reason[-1]}" if reason else "")
                    + "\n"
                )
                progress.flush()
            return _result(
                args,
                workspace,
                target,
                remote_workspace,
                sources,
                dry_run,
                results,
                cross_install=cross_install,
            )
        synced += 1
        if (
            progress is not None
            and not dry_run
            and not view.live
            and synced % 5 == 0
            and synced < len(sources)
        ):
            progress.write(f"[progress] source sync ({synced}/{len(sources)} paths)\n")
            progress.flush()

    if progress is not None and not dry_run:
        progress.write(
            f"[done] source sync ({synced}/{len(sources)} paths) \u2014 "
            f"{deploy_progress.short_duration(monotonic() - source_started)}, "
            f"{source_totals.describe()}\n"
        )
        progress.flush()
    state.update(current_stage=None, current_command=[], current_log=None)

    if cross_install is not None:
        install_command = ["rsync", "-az", "--delete", "--itemize-changes"]
        install_command.append(rsync_ssh)
        install_command.append("--info=progress2")
        install_command.extend(
            [
                "--exclude=__pycache__",
                "--exclude=*.pyc",
                f"{cross_install}/",
                f"{target}:{remote_workspace}/install/",
            ]
        )
        run_stage(
            install_command,
            "install sync",
            monitor_factory=lambda view, log_path: deploy_progress.RsyncMonitor(
                view, "install sync", log_path, 0
            ),
        )
        if results[-1]["returncode"] not in {0, None}:
            return _result(
                args,
                workspace,
                target,
                remote_workspace,
                sources,
                dry_run,
                results,
                cross_install=cross_install,
            )

    run_stage(
        _remote_command(
            target, _pi_cli_install_command(remote_workspace), ssh_options=ssh_options
        ),
        "Pi CLI install",
    )
    if results[-1]["returncode"] not in {0, None}:
        return _result(
            args,
            workspace,
            target,
            remote_workspace,
            sources,
            dry_run,
            results,
            cross_install=cross_install,
        )

    # The deployment stamp, before the restart: the restarted daemon copies it
    # into every flight. A failure is reported; the deployment goes on.
    synced = [source.relative_to(workspace).as_posix() for source in sources]
    excluded = sorted(
        f"src/{name}" for name in _dirty_source_components(workspace)
        if not any(path == f"src/{name}" for path in synced)
    ) if not args.path and not args.build and (workspace / ".git").exists() else []
    try:
        from iii_drone_contracts.software_version import deployment_record

        deployment = deployment_record(
            version,
            deployed_at=datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            host=os.uname().nodename,
            user=os.environ.get("USER"),
            synced_paths=synced + (["install"] if cross_install is not None else []),
            excluded_dirty=excluded,
            built=cross_install is not None,
        )
        stamp_command = _deployment_stamp_command(remote_workspace, deployment)
    except ImportError as exc:
        stamp_command = "printf '%s\\n' " + shlex.quote(
            f"no deployment stamp: the installed iii_drone_contracts is too old ({exc}); reinstall the CLI"
        ) + " >&2; exit 32"
    run_stage(_remote_command(target, stamp_command, ssh_options=ssh_options), "deployment stamp")

    # A deployment resets the mission selection stored on the vehicle to the
    # profile default (docs/mission-and-behavior-layer.md, "Mission
    # selection"), before the restart: the restarted runtime starts the
    # default. A failure is reported; the deployment goes on.
    run_stage(
        _remote_command(target, mission_selection_reset.remote_command(), ssh_options=ssh_options),
        mission_selection_reset.STAGE,
    )

    # Every deployment ends with freshly started services, so the Pi never
    # runs a mix of old processes and new files. The PX4 link
    # (iii-px4-link.service, docs/flight-data.md) goes first: the daemon and
    # the Runtime API are its clients.
    if True:
        restart_command = (
            "set -e; "
            # Who restarts the daemon, in its log and the flight it closes.
            f"{runtime_boot.announce_command('deploy')}; "
            f"sudo install -m 0644 {shlex.quote(remote_workspace)}/deployment/systemd/iii-px4-link.service "
            "/etc/systemd/system/iii-px4-link.service; "
            f"sudo install -m 0644 {shlex.quote(remote_workspace)}/deployment/systemd/iii-system-daemon.service "
            "/etc/systemd/system/iii-system-daemon.service; "
            f"sudo install -m 0644 {shlex.quote(remote_workspace)}/deployment/systemd/iii-runtime-api.service "
            "/etc/systemd/system/iii-runtime-api.service; "
            "sudo systemctl daemon-reload; "
            "sudo systemctl restart iii-px4-link.service; "
            "sudo systemctl restart iii-system-daemon.service iii-runtime-api.service"
        )
        run_stage(
            _remote_command(target, restart_command, ssh_options=ssh_options), "restart"
        )

    if results[-1]["returncode"] in {0, None}:
        # The restarted daemon boots III by itself on a provisioned Pi
        # (auto-boot, never the stack); wait until that has settled.
        run_stage(
            _remote_command(target, runtime_boot.wait_command(), ssh_options=ssh_options), "boot"
        )

    if getattr(args, "parameters", "keep") == "defaults" and results[-1]["returncode"] in {0, None}:
        # A fresh vehicle reading decides how the sync runs (see
        # _parameter_gate); it snapshots what it replaces.
        parameter_gate = _parameter_gate(
            args, state, peer=peer, dry_run=dry_run, progress=progress
        )
        state["parameter_gate"] = parameter_gate.as_dict()
        if parameter_gate.decision != runtime_boot.BLOCK:
            run_stage(
                _remote_command(
                    target,
                    _parameter_sync_command(remote_workspace, force=parameter_gate.force),
                    ssh_options=ssh_options,
                ),
                "parameter sync",
            )

    state["current_stage"] = "final receipt"
    return _result(
        args,
        workspace,
        target,
        remote_workspace,
        sources,
        dry_run,
        results,
        cross_install=cross_install,
    )


def _parameter_gate(
    args: argparse.Namespace,
    state: dict[str, Any],
    *,
    peer: str | None,
    dry_run: bool,
    progress: Any = None,
) -> runtime_boot.ParameterGate:
    """How the parameter sync after the restart runs: without --force, with it, or not at all.

    On ``real`` and ``opti_track`` it waits (bounded) for the DDS agent and a
    fresh vehicle reading through the Pi's Runtime API, the source of the
    vehicle gate and of ``iii config sync``. Virtual profiles fly a simulated
    PX4: the sync's own gate passes them without a reading.
    """

    profile = ((state.get("vehicle_gate") or {}).get("provisioned_profile"))
    if dry_run:
        return runtime_boot.ParameterGate(runtime_boot.SYNC, "preview: no vehicle reading was taken")
    if profile not in runtime_boot.GATED_PROFILES:
        return runtime_boot.ParameterGate(
            runtime_boot.SYNC, f"profile {profile} flies no physical aircraft; no vehicle reading is needed"
        )
    boot = runtime_boot.from_results(state.get("results"))
    api_host = peer or host_resolution.connect_address(args.host)
    port = os.environ.get("III_RUNTIME_API_PORT", "8765")
    client = RuntimeApiClient(base_url=f"http://{api_host}:{port}", timeout_seconds=8.0)
    state["current_stage"] = "vehicle reading"
    if progress is not None:
        progress.write(
            f"[start] vehicle reading: waiting up to {runtime_boot.VEHICLE_WAIT_SECONDS:.0f} s for "
            "the DDS agent and a fresh vehicle reading\n"
        )
        progress.flush()
    gate = runtime_boot.wait_for_parameter_gate(
        client, booted=bool(boot and boot.booted), progress=progress
    )
    if gate.force:
        gate = runtime_boot.ParameterGate(
            gate.decision,
            f"{gate.reason}; the deploy's own disarmed-and-landed check from "
            f"{state.get('vehicle_gate_at') or 'before the restart'} stands, so the sync ran with --force",
            gate.waited_seconds,
            gate.reading,
        )
    state["current_stage"] = None
    if progress is not None:
        verdict = {runtime_boot.SYNC: "done", runtime_boot.FORCE: "done", runtime_boot.BLOCK: "fail"}
        progress.write(f"[{verdict[gate.decision]}] vehicle reading: {gate.reason}\n")
        progress.flush()
    return gate


def build(args: argparse.Namespace) -> CommandResult:
    """Cross-build the Pi's ARM64 runtime on this computer without deploying it.

    The same cross-build as ``iii deploy dev --build`` (``_cross_build``), into
    the same local output and cache: no SSH, no rsync, no Pi contact, no
    restart and so no vehicle gate. A later ``iii deploy dev --build`` finds
    the packages up to date and only synchronizes.
    """

    environment = getattr(args, "_iii_environment", os.environ)
    try:
        workspace = _workspace()
    except ValueError as exc:
        return CommandResult(
            command="iii deploy build",
            outcome=Outcome.USAGE_ERROR,
            summary="The ARM64 cross-build needs the III workspace.",
            code="III_DEVELOPER_BUILD_USAGE_ERROR",
            findings=(Finding("III_DEVELOPER_BUILD_USAGE_ERROR", str(exc), field="cwd"),),
            next_actions=(
                NextAction(("iii", "deploy", "build", "--help"), "Inspect the build options."),
            ),
        )
    cross_output = _cross_output_dir(environment, workspace)
    progress_stream = getattr(args, "_iii_progress_stream", None)
    progress = _Progress(progress_stream)
    progress.write(
        f"deploy build: workspace={workspace} output={cross_output} "
        "plan=ARM64 cross-build on this computer (nothing is sent to the Pi)\n"
    )
    view = deploy_progress.LiveView(progress_stream)
    state: dict[str, Any] = {"results": [], "started": monotonic(), "view": view}
    run_stage = _stage_runner(
        state=state,
        progress=progress,
        view=view,
        logs=_receipt_root(environment, workspace) / "logs",
        dry_run=False,
    )
    try:
        _cross_build(
            run_stage,
            environment=environment,
            workspace=workspace,
            cross_output=cross_output,
            results=state["results"],
            dry_run=False,
            parallel_workers=getattr(args, "parallel_workers", None),
            version=_workspace_version(workspace),
        )
    except KeyboardInterrupt:
        results = state["results"]
        if not results or not results[-1].get("interrupted"):
            stage = state.get("current_stage") or "cross-build"
            results.append({
                "command": state.get("current_command") or [],
                "returncode": 130,
                "stdout": "",
                "stderr": f"interrupted during {stage}",
                "log": state.get("current_log"),
                "interrupted": True,
                "stage": stage,
            })
    return _build_result(state, workspace, cross_output)


def _build_result(
    state: Mapping[str, Any], workspace: Path, cross_output: Path
) -> CommandResult:
    results: Sequence[Mapping[str, Any]] = state["results"]
    failed = next(
        (entry for entry in results if entry.get("interrupted")),
        next((entry for entry in results if entry["returncode"] not in {0, None}), None),
    )
    interrupted = bool(failed and failed.get("interrupted"))
    totals = _totals(state, results)
    seconds = totals.get("seconds")
    took = deploy_progress.short_duration(seconds) if seconds is not None else "an unknown time"
    cross = next((entry for entry in results if entry.get("stage") == "cross-build"), {})
    progress = cross.get("progress") if isinstance(cross.get("progress"), Mapping) else {}
    log = cross.get("log")
    install = cross_output / "install"
    payload = {
        "workspace": str(workspace),
        "cross_output": str(cross_output),
        "cross_install": str(install),
        "log": log,
        "commands": list(results),
        "totals": totals,
    }
    lines: list[str] = []
    if failed is None:
        tally = _package_tally(totals.get("cross_build"))
        rebuilt = progress.get("packages_rebuilt")
        lines.append(
            f"Packages: {tally}" + (f" (rebuilt: {', '.join(rebuilt)})" if rebuilt else "")
            if tally
            else "Packages: rebuilt or up to date was not reported; see the log."
        )
        agent = progress.get("agent_rebuilt")
        if agent is not None:
            lines.append(f"Micro XRCE-DDS agent: {'rebuilt' if agent else 'up to date'}")
        lines.append(f"Install tree: {install}")
        if log:
            lines.append(f"Log: {log}")
        payload["display"] = "\n".join(lines)
        return CommandResult(
            command="iii deploy build",
            outcome=Outcome.SUCCESS,
            summary=(
                f"ARM64 runtime cross-built on this computer in {took}"
                + (f": {tally}" if tally else "")
                + ". Nothing was sent to the Pi."
            ),
            code="III_DEVELOPER_BUILD_COMPLETED",
            evidence=(log,) if log else (),
            payload_schema="iii.developer-build/v1",
            payload=payload,
            next_actions=(
                NextAction(
                    ("iii", "deploy", "dev", "--build"),
                    "Synchronize this build to the stored host's Pi (give another Pi with --host); "
                    "its cross-build finds the packages up to date and only the sync runs.",
                    mutating=True,
                ),
            ),
        )

    code = "III_DEVELOPER_BUILD_INTERRUPTED" if interrupted else "III_DEVELOPER_BUILD_FAILED"
    findings: list[Finding] = []
    log_dir = progress.get("log_dir")
    for package in progress.get("packages_failed") or ():
        package_log = (
            Path(log_dir) / package / "stdout_stderr.log"
            if log_dir
            else cross_output / "log" / "latest_build" / package / "stdout_stderr.log"
        )
        findings.append(Finding(code, f"package {package} failed; log: {package_log}"))
    detail = " ".join(str(failed.get("stderr", "")).strip().splitlines()[-1:])
    status = "was interrupted" if interrupted else f"exited {failed['returncode']}"
    findings.append(
        Finding(
            code,
            f"{failed.get('stage') or 'cross-build'} {status}: {shlex.join(failed['command'])}"
            + (f"; log: {failed['log']}" if failed.get("log") else "")
            + (f"; detail: {detail}" if detail else ""),
        )
    )
    return CommandResult(
        command="iii deploy build",
        outcome=Outcome.INTERRUPTED if interrupted else Outcome.FAILED,
        summary=(
            f"The ARM64 cross-build {'was interrupted' if interrupted else 'failed'} "
            f"after {took}. Nothing was sent to the Pi."
        ),
        code=code,
        findings=tuple(findings),
        evidence=(failed["log"],) if failed.get("log") else (),
        payload_schema="iii.developer-build/v1",
        payload=payload,
        next_actions=(
            NextAction(
                ("iii", "deploy", "build"),
                "Cross-build again"
                + (" after fixing the failed packages." if progress.get("packages_failed") else "."),
            ),
        ),
    )


def status(args: argparse.Namespace) -> CommandResult:
    """Inspect the ordinary systemd services over the developer SSH account."""

    target = f"{args.user}@{args.host}"
    result = _run_status(
        _remote_command(
            target,
            "systemctl is-active iii-system-daemon.service iii-runtime-api.service",
            ssh_options=host_resolution.ssh_options(args.host),
        )
    )
    active = result["returncode"] == 0
    return CommandResult(
        command="iii deploy status",
        outcome=Outcome.SUCCESS if active else Outcome.WARNING,
        summary=(
            "The editable-workspace runtime services are active."
            if active
            else "One or more editable-workspace runtime services are inactive."
        ),
        code="III_DEVELOPER_DEPLOY_STATUS_ACTIVE" if active else "III_DEVELOPER_DEPLOY_STATUS_INACTIVE",
        target=target,
        payload_schema="iii.developer-deploy-status/v1",
        payload={"command": result},
        next_actions=(
            NextAction(
                ("iii", "deploy", "dev", "--host", args.host, "--build", "--restart"),
                "Synchronize, build, and restart the editable workspace.",
                target=target,
                mutating=True,
            ),
        ),
    )


def _totals(
    state: Mapping[str, Any] | None, results: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Total time, packages rebuilt vs up to date, and what was synchronized."""

    started = (state or {}).get("started")
    totals: dict[str, Any] = {
        "seconds": round(monotonic() - started, 3) if started is not None else None,
        "stage_seconds": {},
    }
    synced = {"bytes": 0, "files": 0, "deleted": 0}
    measured = False
    for entry in results:
        stage = entry.get("stage")
        if stage and entry.get("elapsed_seconds") is not None:
            totals["stage_seconds"][stage] = round(
                totals["stage_seconds"].get(stage, 0.0) + float(entry["elapsed_seconds"]), 3
            )
        progress = entry.get("progress")
        if not isinstance(progress, Mapping):
            continue
        if stage == "cross-build":
            totals["cross_build"] = {
                key: progress.get(key)
                for key in (
                    "packages_total",
                    "packages_rebuilt",
                    "packages_up_to_date",
                    "packages_failed",
                    "agent_rebuilt",
                )
            }
        elif stage in {"source sync", "install sync"}:
            measured = True
            for key in synced:
                synced[key] += int(progress.get(key) or 0)
    if measured:
        totals["synced"] = synced
    return totals


def _package_tally(build: Mapping[str, Any] | None) -> str | None:
    """"8 of 16 packages rebuilt, 8 up to date" from the cross-build's progress."""

    if not build or build.get("packages_rebuilt") is None:
        return None
    rebuilt = len(build["packages_rebuilt"])
    up_to_date = len(build.get("packages_up_to_date") or ())
    return f"{rebuilt} of {rebuilt + up_to_date} packages rebuilt, {up_to_date} up to date"


def _totals_line(totals: Mapping[str, Any], *, failed: Mapping[str, Any] | None, interrupted: bool) -> str:
    seconds = totals.get("seconds")
    took = deploy_progress.short_duration(seconds) if seconds is not None else "an unknown time"
    stages = totals.get("stage_seconds") or {}
    if failed is not None:
        where = failed.get("stage") or "a deployment stage"
        verb = "interrupted" if interrupted else "stopped"
        return f"Deployment {verb} after {took}, during {where}."
    parts = []
    if "cross-build" in stages:
        text = f"cross-build {deploy_progress.short_duration(stages['cross-build'])}"
        tally = _package_tally(totals.get("cross_build"))
        if tally:
            text += f" ({tally})"
        parts.append(text)
    synced = totals.get("synced")
    if synced:
        sync = deploy_progress.SyncTotals(
            transferred=synced["bytes"], files=synced["files"], deleted=synced["deleted"]
        )
        parts.append(f"synced {sync.describe()}")
    if "restart" in stages:
        parts.append(f"restart {deploy_progress.short_duration(stages['restart'])}")
    return f"Deployment finished in {took}" + (f": {'; '.join(parts)}." if parts else ".")


def _result(
    args: argparse.Namespace,
    workspace: Path,
    target: str,
    remote_workspace: str,
    sources: Sequence[Path],
    dry_run: bool,
    results: Sequence[Mapping[str, Any]],
    *,
    cross_install: Path | None = None,
    interrupted_stage: str | None = None,
) -> CommandResult:
    state = getattr(args, "_iii_deploy_state", None)
    if state is not None:
        state["current_stage"] = "final receipt"
    failed = next(
        (entry for entry in results if entry.get("interrupted")),
        next(
            (
                entry
                for entry in results
                if entry["returncode"] not in {0, None} and not entry.get("recovered")
            ),
            None,
        ),
    )
    interrupted = bool(failed and failed.get("interrupted"))
    if interrupted_stage is None and interrupted:
        interrupted_stage = failed.get("stage")
        if interrupted_stage is None and state is not None:
            interrupted_stage = state.get("current_stage")
    if state is not None:
        receipt_id = state.setdefault(
            "receipt_id",
            f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')}-{os.getpid()}",
        )
    else:
        receipt_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')}-{os.getpid()}"
    receipt = {
        "schema": "iii.developer-deploy-receipt/v1",
        "receipt_id": receipt_id,
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "dry_run": dry_run,
        "workspace": str(workspace),
        "target": target,
        "remote_workspace": remote_workspace,
        "paths": [str(path.relative_to(workspace)) for path in sources],
        "mirror": bool(args.mirror),
        "build": bool(args.build),
        "cross_build": bool(args.build),
        "cross_install": str(cross_install) if cross_install is not None else None,
        "restart": True,
        "vehicle_gate": (state or {}).get("vehicle_gate"),
        "arming_hold": (state or {}).get("arming_hold"),
        "boot": _boot_dict(results, dry_run),
        "parameter_gate": (state or {}).get("parameter_gate"),
        "interrupted_stage": interrupted_stage,
        "commands": list(results),
    }
    totals = _totals(state, results)
    receipt["totals"] = totals
    view = (state or {}).get("view")
    if view is not None and not dry_run:
        view.line(_totals_line(totals, failed=failed, interrupted=interrupted))
    receipt_path = _write_receipt(
        _receipt_root(getattr(args, "_iii_environment", os.environ), workspace), receipt
    )
    next_action = NextAction(
        ("iii", "deploy", "dev", "--host", args.host),
        "Synchronize the next editable change directly to the Pi.",
        target=target,
        mutating=True,
    )
    gate = (state or {}).get("vehicle_gate")
    gate_findings = vehicle_gate.gate_findings(gate)
    boot = None if dry_run else runtime_boot.from_results(results)
    parameter_gate = (state or {}).get("parameter_gate")
    arming_hold = (state or {}).get("arming_hold")
    gate_findings = (
        gate_findings
        + arming_lease.findings(arming_hold)
        + runtime_boot.findings(boot)
        + _parameter_gate_findings(parameter_gate)
    )
    payload = {
        "receipt": str(receipt_path),
        "commands": list(results),
        "totals": totals,
        "vehicle_gate": gate,
        "boot": boot.as_dict() if boot is not None else None,
        "parameter_gate": parameter_gate,
    }
    host = target.rsplit("@", 1)[-1]
    follow_up = runtime_boot.next_actions(boot, host)
    blocked = isinstance(parameter_gate, Mapping) and parameter_gate.get("decision") == runtime_boot.BLOCK
    if blocked:
        follow_up = (
            NextAction(
                ("iii", "config", "sync", "--host", host, "--mode", "defaults"),
                "Set the living parameters to the tracked default once the aircraft is disarmed and landed.",
                mutating=True,
            ),
            *follow_up,
        )
    if failed is not None:
        failure_detail = " ".join(failed.get("stderr", "").strip().splitlines()[-1:])
        command_status = (
            "was interrupted" if interrupted else f"exited {failed['returncode']}"
        )
        return CommandResult(
            command="iii deploy dev",
            outcome=Outcome.INTERRUPTED if interrupted else Outcome.FAILED,
            summary=(
                "The direct developer deployment was interrupted and its child command was stopped."
                if interrupted
                else "The direct developer deployment stopped at a failed command."
            ),
            code="III_DEVELOPER_DEPLOY_INTERRUPTED" if interrupted else "III_DEVELOPER_DEPLOY_FAILED",
            target=target,
            findings=(
                Finding(
                    "III_DEVELOPER_DEPLOY_INTERRUPTED" if interrupted else "III_DEVELOPER_DEPLOY_FAILED",
                    f"command {command_status}: {' '.join(failed['command'])}"
                    + (f"; log: {failed['log']}" if failed.get("log") else "")
                    + (f"; detail: {failure_detail}" if failure_detail else ""),
                ),
                *gate_findings,
            ),
            evidence=(str(receipt_path),),
            payload_schema="iii.developer-deploy-receipt/v1",
            payload=payload,
            next_actions=(*follow_up, next_action),
        )
    forced = vehicle_gate.forced(gate)
    return CommandResult(
        command="iii deploy dev",
        outcome=Outcome.WARNING if forced or blocked else Outcome.SUCCESS,
        summary=(
            "Developer deployment preview completed; no remote command was run."
            if dry_run
            else (
                "ARM64 runtime cross-built on the workstation and synchronized directly over SSH."
                if args.build
                else "Developer workspace synchronized directly over SSH."
            )
            + (" The restart gate was overridden by --force." if forced else "")
            + runtime_boot.summary(boot)
            + (" The parameter sync was blocked: the code is deployed, the living parameters "
               "were not written." if blocked else "")
        ),
        code="III_DEVELOPER_DEPLOY_PREVIEW" if dry_run else "III_DEVELOPER_DEPLOY_COMPLETED",
        target=target,
        findings=gate_findings,
        evidence=(str(receipt_path),),
        payload_schema="iii.developer-deploy-receipt/v1",
        payload=payload,
        next_actions=(*follow_up, next_action),
    )


def _boot_dict(results: Sequence[Mapping[str, Any]], dry_run: bool) -> dict[str, Any] | None:
    report = None if dry_run else runtime_boot.from_results(results)
    return report.as_dict() if report is not None else None


def _parameter_gate_findings(parameter_gate: Any) -> tuple[Finding, ...]:
    """What the parameter sync after the restart was based on."""

    if not isinstance(parameter_gate, Mapping):
        return ()
    decision = parameter_gate.get("decision")
    reading = parameter_gate.get("reading")
    reason = str(parameter_gate.get("reason") or "")
    if decision == runtime_boot.BLOCK:
        return (Finding(
            "III_DEVELOPER_DEPLOY_PARAMETERS_BLOCKED",
            f"The parameter sync was not run: {reason} ({reading}). The code is deployed; "
            "set the parameters with iii config sync --mode defaults once the aircraft is "
            "disarmed and landed.",
            severity="warning",
        ),)
    if decision == runtime_boot.FORCE:
        return (Finding("III_DEVELOPER_DEPLOY_PARAMETERS_FORCED", reason, severity="warning"),)
    return (Finding(
        "III_DEVELOPER_DEPLOY_PARAMETERS_CHECKED",
        f"The parameter sync ran without --force: {reason}"
        + (f" ({reading})" if reading else "") + ".",
        severity="info",
    ),)
