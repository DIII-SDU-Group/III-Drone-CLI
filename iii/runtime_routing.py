"""Fail-closed routing for native GC commands that control an III runtime.

The runtime host is the one ``--host`` names, else this computer's stored host
(``iii host set``, :mod:`iii.stored_host`), else none: the local runtime, this
checkout's SIM devcontainer. Its profile is never chosen here: on a Pi it is
the profile provisioned in the Pi's ``/etc/iii/runtime.env``
(``III_SYSTEM_PROFILE``, written by ``iii host provision --profile``), read in
the same SSH call that checks the Pi's CLI checkout; the devcontainer is SIM.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import shlex
import subprocess
import threading
import time
from typing import Any, Mapping, Sequence, TextIO
from urllib.parse import urlsplit

from . import host_resolution, stored_host
from .result import NESTED_OUTPUT_ENV, CommandResult, Finding, NextAction, Outcome


PROFILES = ("sim", "hil", "real", "opti_track")
# The profiles a Pi can be provisioned with (iii host provision --profile).
PROVISIONED_PROFILES = ("hil", "real", "opti_track")
ALLOWED_PROFILES = {"dev": {"sim", "hil"}, "deploy": {"real", "opti_track"}}
RUNTIME_ENV = "/etc/iii/runtime.env"
# payload: the gripper commands run on the runtime host, beside its ROS graph.
RUNTIME_PATHS = {"system", "mission", "api", "flight-data", "viz", "payload", "overview"}
# `iii config` commands that run here and read the runtime host through its
# Runtime API (the selected host, else the local one); adopt writes this
# checkout only.
CONFIG_API_PATHS = {
    ("config", "status"),
    ("config", "diff"),
    ("config", "get"),
    ("config", "history"),
    ("config", "snapshot"),
    ("config", "adopt"),
}
CONFIG_RUNTIME_PATHS = {("config", "sim"), ("config", "sync"), *CONFIG_API_PATHS}
CLI_TREE_RELATIVE = "tools/III-Drone-CLI"
REMOTE_WORKSPACE = "/home/iii/ws"
REMOTE_CLI = f"{REMOTE_WORKSPACE}/{CLI_TREE_RELATIVE}/bin/iii"

# Remote routes must never hang indefinitely on an unreachable or wedged peer.
# SSH itself bounds connection setup and detects a dead link; the captured
# subprocess calls are additionally bounded end to end. A lifecycle command
# such as a cold ``system boot`` may legitimately wait for the supervisor's
# bounded service and discovery gates, so its default is deliberately generous.
DEFAULT_SSH_CONNECT_TIMEOUT_SEC = 10
DEFAULT_SSH_SERVER_ALIVE_INTERVAL_SEC = 5
DEFAULT_SSH_SERVER_ALIVE_COUNT_MAX = 3
DEFAULT_IDENTITY_TIMEOUT_SEC = 30.0
DEFAULT_COMMAND_TIMEOUT_SEC = 300.0

_TREE_IDENTITY_SCRIPT = r"""
import hashlib, json, os, sys
root = sys.argv[1]
profile = None
try:
    for line in open(sys.argv[2], encoding='utf-8'):
        key, _, value = line.strip().partition('=')
        if key == 'III_SYSTEM_PROFILE':
            profile = value.strip() or None
except OSError:
    pass
records = []
for directory, subdirectories, filenames in os.walk(root):
    subdirectories[:] = [name for name in subdirectories if name not in {'.git', '__pycache__', 'node_modules', 'dist', 'build', '.pytest_cache'} and not name.endswith('.egg-info')]
    for filename in filenames:
        if filename in {'.git', '.package-lock.json'} or filename.endswith('.pyc'):
            continue
        path = os.path.join(directory, filename)
        if os.path.isfile(path):
            relative = os.path.relpath(path, root).replace(os.sep, '/')
            digest = hashlib.sha256(open(path, 'rb').read()).hexdigest()
            records.append({'path': relative, 'sha256': digest})
records.sort(key=lambda item: item['path'])
encoded = json.dumps(records, sort_keys=True, separators=(',', ':')).encode()
print(json.dumps({'sha256': hashlib.sha256(encoded).hexdigest(), 'profile': profile}))
""".strip()

# Lifecycle commands (boot, start, stop, restart, shutdown) are single
# blocking daemon calls on the runtime host and print their result only at
# the end, which can take minutes. While one runs, the ground computer polls
# the daemon's non-blocking readiness snapshot over a second connection and
# reports each change, so the operator sees what the runtime is waiting for.
PROGRESS_POLL_INTERVAL_SEC = 3.0
PROGRESS_HEARTBEAT_SEC = 15.0
PROGRESS_PROBE_TIMEOUT_SEC = 10.0

_STATUS_PROBE_SCRIPT = r"""
import json
try:
    from iii_drone_runtime.daemon.client import DaemonClient
    client = DaemonClient()
    if not client.socket_path.exists():
        print(json.dumps({"daemon": "absent"}))
    else:
        print(json.dumps({"daemon": "up", "status": client.runtime_status()}))
except Exception as exc:
    print(json.dumps({"daemon": "error", "error": str(exc)}))
""".strip()


def _operator_stderr(text: str) -> str:
    """Remote stderr without shell noise that says nothing about the command.

    The ground computer forwards its locale over SSH; a runtime host without
    that locale makes every login shell warn about it. The raw stream stays in
    the retained result.
    """
    kept = [
        line
        for line in text.splitlines(keepends=True)
        if "warning: setlocale:" not in line
    ]
    return "".join(kept)


def _status_lines(status: Mapping[str, Any]) -> dict[str, str]:
    """One readable state per node and service of a runtime snapshot."""
    lines: dict[str, str] = {}
    for name, state in sorted((status.get("managed_nodes") or {}).items()):
        lines[name] = str(state)
    for name, service in sorted((status.get("services") or {}).items()):
        if service.get("ready"):
            text = "ready"
        elif service.get("alive"):
            reason = service.get("reason")
            text = f"running, not ready yet ({reason})" if reason else "running, not ready yet"
        else:
            text = "not running"
        if service.get("exits"):
            text += f", restarted {service['exits']}x"
        lines[name] = text
    return lines


def _waiting_on(lines: Mapping[str, str]) -> list[str]:
    return [
        f"{name}: {state}"
        for name, state in lines.items()
        if not (state == "active" or state.startswith("ready"))
    ]


_PROGRESS_ACTIONS = {
    ("system", "boot"): "boot the runtime",
    ("system", "start"): "start the runtime",
    ("system", "stop"): "stop the runtime",
    ("system", "restart"): "restart the runtime",
    ("system", "shutdown"): "shut the runtime down",
}


def _change_report(
    previous: Mapping[str, str], current: Mapping[str, str], nodes: Mapping[str, Any]
) -> list[str]:
    """Lines describing what changed since the last snapshot.

    Managed nodes that changed state are grouped into one line per state,
    with a count of active nodes; services get one line each, with the reason
    when one is not ready.
    """
    reports: list[str] = []
    changed_nodes: dict[str, list[str]] = {}
    for name in nodes:
        if previous.get(name) != current.get(name):
            changed_nodes.setdefault(current[name], []).append(name)
    if changed_nodes:
        active = sum(1 for name in nodes if current.get(name) == "active")
        for state, names in sorted(changed_nodes.items()):
            reports.append(
                f"nodes {state}: {', '.join(sorted(names))} "
                f"({active} of {len(nodes)} active)"
            )
    for name, text in current.items():
        if name not in nodes and previous.get(name) != text:
            reports.append(f"{name}: {text}")
    return reports


class RuntimeRoutingError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


HOST_HELP = (
    "the runtime host (hostname or IPv4 address) for this command only; default: "
    "this computer's stored host ('iii host set'), else the local SIM devcontainer"
)


def add_host_arguments(parser: argparse.ArgumentParser) -> None:
    """Accept --host before, between, or after runtime subcommands."""

    parser.add_argument(
        "--host",
        dest="runtime_host",
        default=None,
        metavar="HOST",
        help=HOST_HELP,
    )

    def visit(current: argparse.ArgumentParser, path: tuple[str, ...]) -> None:
        if path and (path[0] in RUNTIME_PATHS or path[:2] in CONFIG_RUNTIME_PATHS):
            current.add_argument(
                "--host",
                dest="runtime_host",
                default=argparse.SUPPRESS,
                metavar="HOST",
                help=HOST_HELP,
            )
        for action in current._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():
                    visit(child, (*path, name))

    visit(parser, ())


# Runtime commands that run on the ground computer and reach the runtime host
# themselves (over SSH), so they can compare with and copy to this computer.
LOCAL_RUNTIME_PATHS = {
    *((("flight-data", action) for action in ("status", "list", "info", "pull", "clear"))),
    # RViz and bag playback run in this computer's devcontainer; `viz open`
    # reads the runtime host only to reach it (--host) for discovery.
    ("viz", "open"),
    ("viz", "play"),
    *CONFIG_API_PATHS,
}


def is_runtime_path(path: Sequence[str]) -> bool:
    return bool(path) and tuple(path[:2]) not in LOCAL_RUNTIME_PATHS and (
        path[0] in RUNTIME_PATHS or tuple(path[:2]) in CONFIG_RUNTIME_PATHS
    )


def _load_install(environment: Mapping[str, str]) -> tuple[Path, dict[str, Any]] | None:
    configured = environment.get("III_GC_INSTALL_ROOT")
    if not configured:
        return None
    root = Path(configured).expanduser()
    manifest_path = root / "install.json"
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeRoutingError(
            "III_GC_INSTALL_IDENTITY_UNAVAILABLE",
            f"native GC install metadata is missing or invalid at {manifest_path}: {exc}",
        ) from exc
    if not isinstance(value, dict) or value.get("schema") != "iii.gc-install/v1":
        raise RuntimeRoutingError(
            "III_GC_INSTALL_IDENTITY_UNAVAILABLE",
            f"native GC install metadata has an unsupported schema: {manifest_path}",
        )
    profile = value.get("profile")
    if profile not in ALLOWED_PROFILES:
        raise RuntimeRoutingError(
            "III_GC_INSTALL_PROFILE_INVALID",
            f"native GC install profile must be dev or deploy, got {profile!r}",
        )
    environment_profile = environment.get("III_GC_INSTALL_PROFILE")
    if environment_profile and environment_profile != profile:
        raise RuntimeRoutingError(
            "III_GC_INSTALL_PROFILE_CONFLICT",
            "III_GC_INSTALL_PROFILE conflicts with install.json; reinstall or correct the wrapper environment.",
        )
    checkout = value.get("checkout")
    content_hashes = (
        checkout.get("content_sha256") if isinstance(checkout, dict) else None
    )
    cli_hash = (
        content_hashes.get(CLI_TREE_RELATIVE)
        if isinstance(content_hashes, dict)
        else None
    )
    if (
        not isinstance(cli_hash, str)
        or len(cli_hash) != 64
        or any(character not in "0123456789abcdef" for character in cli_hash.lower())
    ):
        raise RuntimeRoutingError(
            "III_GC_INSTALL_IDENTITY_UNAVAILABLE",
            "install.json does not contain the checkout-bound III CLI content hash.",
        )
    return root, value


def host_arguments(selection: stored_host.HostSelection | None) -> tuple[str, ...]:
    """``--host`` for a suggested command: only when this one was given it."""

    if selection is not None and selection.source == stored_host.SOURCE_OPTION and selection.host:
        return ("--host", selection.host)
    return ()


def with_runtime_host(environment: Mapping[str, str], host: str) -> dict[str, str]:
    """Give an explicit command argument precedence over inherited target aliases."""
    if not host or not host[0].isalnum() or not all(
        character.isascii() and (character.isalnum() or character in ".-")
        for character in host
    ):
        raise RuntimeRoutingError(
            "III_RUNTIME_HOST_INVALID", "--host must be a hostname or IPv4 address."
        )
    selected = dict(environment)
    selected.update({
        "III_HIL_PI_ENDPOINT": host,
        "III_SSH_HOST": host,
        "III_RUNTIME_HOST": host,
        "III_RUNTIME_API_HOST": host,
        "III_RUNTIME_API_URL": f"http://{host}:8765",
    })
    selected.pop("III_HIL_PI_ADDRESS", None)
    return selected


def _json_object(output: str, description: str) -> dict[str, Any]:
    try:
        value = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeRoutingError(
            "III_RUNTIME_IDENTITY_INVALID",
            f"{description} returned invalid identity JSON: {exc}",
        ) from exc
    if not isinstance(value, dict):
        raise RuntimeRoutingError(
            "III_RUNTIME_IDENTITY_INVALID",
            f"{description} returned a non-object identity response.",
        )
    return value


def _run(command: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(command), check=False, text=True, **kwargs)


def _positive_number(
    environment: Mapping[str, str], key: str, default: float, *, allow_zero: bool = False
) -> float:
    raw = environment.get(key, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if value != value or value < 0 or (value == 0 and not allow_zero):
        raise RuntimeRoutingError(
            "III_RUNTIME_ROUTE_CONFIG_INVALID",
            f"{key} must be a {'non-negative' if allow_zero else 'positive'} number of seconds, got {raw!r}.",
        )
    return value


@dataclass(frozen=True)
class RouteTimeouts:
    """Bounded transport policy for routed runtime commands."""

    ssh_connect_timeout: int = DEFAULT_SSH_CONNECT_TIMEOUT_SEC
    ssh_server_alive_interval: int = DEFAULT_SSH_SERVER_ALIVE_INTERVAL_SEC
    ssh_server_alive_count_max: int = DEFAULT_SSH_SERVER_ALIVE_COUNT_MAX
    identity_timeout: float = DEFAULT_IDENTITY_TIMEOUT_SEC
    # ``None`` disables the end-to-end bound (III_RUNTIME_ROUTE_COMMAND_TIMEOUT_SEC=0).
    command_timeout: float | None = DEFAULT_COMMAND_TIMEOUT_SEC

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> "RouteTimeouts":
        command_timeout = _positive_number(
            environment,
            "III_RUNTIME_ROUTE_COMMAND_TIMEOUT_SEC",
            DEFAULT_COMMAND_TIMEOUT_SEC,
            allow_zero=True,
        )
        return cls(
            ssh_connect_timeout=max(
                1,
                round(
                    _positive_number(
                        environment,
                        "III_SSH_CONNECT_TIMEOUT_SEC",
                        DEFAULT_SSH_CONNECT_TIMEOUT_SEC,
                    )
                ),
            ),
            ssh_server_alive_interval=max(
                1,
                round(
                    _positive_number(
                        environment,
                        "III_SSH_SERVER_ALIVE_INTERVAL_SEC",
                        DEFAULT_SSH_SERVER_ALIVE_INTERVAL_SEC,
                    )
                ),
            ),
            ssh_server_alive_count_max=max(
                1,
                round(
                    _positive_number(
                        environment,
                        "III_SSH_SERVER_ALIVE_COUNT_MAX",
                        DEFAULT_SSH_SERVER_ALIVE_COUNT_MAX,
                    )
                ),
            ),
            identity_timeout=_positive_number(
                environment,
                "III_RUNTIME_ROUTE_IDENTITY_TIMEOUT_SEC",
                DEFAULT_IDENTITY_TIMEOUT_SEC,
            ),
            command_timeout=command_timeout or None,
        )

    def ssh_options(self) -> list[str]:
        # BatchMode: never block on a password or host-key prompt; the route
        # is always established non-interactively by the identity check first.
        return [
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={self.ssh_connect_timeout}",
            "-o",
            f"ServerAliveInterval={self.ssh_server_alive_interval}",
            "-o",
            f"ServerAliveCountMax={self.ssh_server_alive_count_max}",
        ]


def _captured_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _describe_timeout(route: str, endpoint: str, user: str, seconds: float) -> str:
    if route == "ssh":
        return f"ssh to {user}@{endpoint} did not complete within {seconds:g} s"
    return f"docker exec in {endpoint} did not complete within {seconds:g} s"


@dataclass(frozen=True)
class RuntimeRoute:
    install_root: Path
    install_profile: str
    # The runtime profile: the one provisioned on the Pi, or sim in the devcontainer.
    profile: str
    route: str
    endpoint: str
    target_host: str
    user: str
    checkout: str
    expected_cli_hash: str
    observed_cli_hash: str
    timeouts: RouteTimeouts = RouteTimeouts()
    # HostName/HostKeyAlias when an unresolvable .local name uses its last
    # known address (iii.host_resolution); empty otherwise.
    ssh_host_options: tuple[str, ...] = ()
    # Where the host came from (--host, stored, none: the devcontainer).
    selection: stored_host.HostSelection = stored_host.HostSelection(None, stored_host.SOURCE_NONE)

    @property
    def where(self) -> str:
        """The runtime host, its profile and where both came from, in words."""

        if self.route == "container":
            return f"{self.target_host} (sim; this checkout's devcontainer, no --host and no stored host)"
        return f"{self.target_host} ({self.profile} as provisioned there; {self.selection.origin})"

    @property
    def plan(self) -> dict[str, Any]:
        return {
            "schema": "iii.runtime-route/v2",
            "runtime_profile": self.profile,
            "profile_source": "devcontainer" if self.route == "container" else "provisioned",
            "host_source": self.selection.source,
            "route": self.route,
            "target_host": self.target_host,
            "checkout": self.checkout,
            "checkout_cli_sha256": self.expected_cli_hash,
            "observed_cli_sha256": self.observed_cli_hash,
        }

    def _command(
        self, argv: Sequence[str], *, output: str, mutating: bool
    ) -> list[str]:
        forwarded = _strip_host(argv)
        if output == "json":
            forwarded.append("--json")
        if mutating:
            # The native host's retained plan already captured the confirmation.
            # Avoid prompting twice; the runtime CLI still records its own plan.
            forwarded.extend(("--confirm", "--non-interactive"))
        return forwarded

    def _execution_command(self, child_args: Sequence[str], *, tty: bool) -> list[str]:
        return self._remote_command(shlex.join([REMOTE_CLI, *child_args]), tty=tty)

    def _status_probe_command(self) -> list[str]:
        runtime_source = f"{REMOTE_WORKSPACE}/src/III-Drone-Runtime"
        return self._remote_command(
            f"env PYTHONPATH={shlex.quote(runtime_source)}:\"${{PYTHONPATH:-}}\" "
            + shlex.join(["python3", "-c", _STATUS_PROBE_SCRIPT]),
            tty=False,
        )

    def _remote_command(self, program: str, *, tty: bool) -> list[str]:
        """Run ``program`` (a shell command) in the runtime's environment."""
        if self.route == "container":
            setup_and_exec = (
                f"source {shlex.quote(REMOTE_WORKSPACE + '/setup/setup_dev.bash')}; "
                "unset III_GC_INSTALL_ROOT III_GC_INSTALL_PROFILE; "
                "export CLI_CONFIGURATION=dev III_SYSTEM_PROFILE=sim III_ENVIRONMENT_PROFILE=dev; "
                f"export {NESTED_OUTPUT_ENV}=1; "
                f"exec {program}"
            )
            return [
                "docker",
                "exec",
                *(["-i"] if tty else []),
                *(["-t"] if tty else []),
                "--user",
                "iii",
                "--workdir",
                REMOTE_WORKSPACE,
                self.endpoint,
                "env",
                "-u",
                "III_GC_INSTALL_ROOT",
                "-u",
                "III_GC_INSTALL_PROFILE",
                "bash",
                "-lc",
                setup_and_exec,
            ]

        setup_profile = {
            "hil": "setup_hil.bash",
            "real": "setup_real.bash",
            "opti_track": "setup_opti_track.bash",
        }[self.profile]
        profile_path = f"{REMOTE_WORKSPACE}/setup/{setup_profile}"
        setup_and_exec = (
            "unset III_GC_INSTALL_ROOT III_GC_INSTALL_PROFILE "
            "III_RUNTIME_API_URL III_RUNTIME_API_HOST; "
            f"source {shlex.quote(profile_path)}; "
            "export CLI_CONFIGURATION=dev; "
            f"export III_SYSTEM_PROFILE={shlex.quote(self.profile)}; "
            f"export III_ENVIRONMENT_PROFILE={shlex.quote(self.profile)}; "
            f"export {NESTED_OUTPUT_ENV}=1; "
            f"exec {program}"
        )
        return [
            "ssh",
            "-tt" if tty else "-T",
            *self.timeouts.ssh_options(),
            *self.ssh_host_options,
            f"{self.user}@{self.endpoint}",
            "bash -lc " + shlex.quote(setup_and_exec),
        ]

    def execute(
        self,
        argv: Sequence[str],
        *,
        output: str,
        mutating: bool,
        tty: bool = False,
        stream: bool = False,
        stdout_stream=None,
        stderr_stream=None,
        stdin_stream=None,
        extra_arguments: Sequence[str] = (),
        input_text: str | None = None,
        progress: TextIO | None = None,
    ) -> CommandResult | int:
        child_args = [
            *self._command(argv, output=output, mutating=mutating),
            *extra_arguments,
        ]
        command = self._execution_command(child_args, tty=tty)
        if tty or stream:
            return _run(
                command,
                stdin=stdin_stream,
                stdout=stdout_stream,
                stderr=stderr_stream,
            ).returncode
        # Interactive/streaming commands (attach, logs --follow) are
        # intentionally unbounded end to end; SSH keepalives still detect a
        # dead link. Captured commands are bounded so a wedged route fails.
        try:
            run_kwargs = {
                "capture_output": True,
                "timeout": self.timeouts.command_timeout,
                **({} if input_text is None else {"input": input_text}),
            }
            if progress is None:
                completed = _run(command, **run_kwargs)
            else:
                completed = self._run_with_progress(command, argv, progress, run_kwargs)
        except subprocess.TimeoutExpired as exc:
            return self._timeout_result(argv, exc)
        if completed.stderr and stderr_stream is not None:
            shown = completed.stderr if output == "json" else _operator_stderr(completed.stderr)
            if shown:
                stderr_stream.write(shown)
        # The runtime host's own output is the result's display: the caller
        # captures this process's stdout while the command runs, so writing it
        # here would be swallowed (routed failures then showed only an exit
        # status).
        remote_output = output == "human" and bool((completed.stdout or "").strip())
        display = completed.stdout.rstrip() if remote_output else ""
        remote_result: dict[str, Any] | None = None
        if output == "json" and completed.stdout:
            try:
                value = json.loads(completed.stdout)
                if isinstance(value, dict):
                    remote_result = value
            except json.JSONDecodeError:
                remote_result = None
        route_payload: dict[str, Any] = {
            **self.plan,
            "exit_status": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        }
        if remote_result is not None:
            route_payload["runtime_result"] = remote_result
        command = "iii " + " ".join(_strip_host(argv))
        where = self.where
        if completed.returncode == Outcome.WARNING.exit_code:
            # The runtime host completed the command with a warning (for
            # example an experimental mission selected): its own output
            # carries the warning, so this is not a failure.
            return CommandResult(
                command=command,
                outcome=Outcome.WARNING,
                summary=f"{command} completed on {where} with a warning.",
                code="III_RUNTIME_ROUTE_COMPLETED_WITH_WARNING",
                target=self.target_host,
                profile=self.profile,
                findings=(
                    Finding(
                        "III_RUNTIME_ROUTE_COMPLETED_WITH_WARNING",
                        f"the command completed on {self.target_host} with a warning"
                        + ("; its output is shown above" if remote_output else ""),
                    ),
                ),
                payload_schema="iii.runtime-route-result/v1",
                payload={**route_payload, "display": display},
                show_summary=not remote_output,
                terminal_reason="The command completed on the runtime host with a warning.",
            )
        if completed.returncode:
            if remote_output:
                message = (
                    f"the command failed on {self.target_host} with exit status "
                    f"{completed.returncode}; its output is shown above"
                )
            else:
                detail = _operator_stderr(completed.stderr or "").strip().splitlines()
                message = (
                    f"the command failed on {self.target_host} with exit status "
                    f"{completed.returncode}"
                    + (f": {' / '.join(detail[-3:])}" if detail else " and printed nothing")
                )
            return CommandResult(
                command=command,
                outcome=Outcome.FAILED,
                summary=f"{command} failed on {where}.",
                code="III_RUNTIME_ROUTE_FAILED",
                target=self.target_host,
                profile=self.profile,
                findings=(Finding("III_RUNTIME_ROUTE_FAILED", message),),
                payload_schema="iii.runtime-route-result/v1",
                payload={**route_payload, "display": display},
                show_summary=not remote_output,
                # With the runtime host's output on screen, its own findings
                # and next steps explain the failure.
                next_actions=() if remote_output else (
                    NextAction(
                        ("iii", "system", "status", *host_arguments(self.selection)),
                        "See what the runtime on the aircraft is doing before retrying.",
                        target=self.target_host,
                        profile=self.profile,
                    ),
                ),
                terminal_reason="The command failed on the runtime host; its exit status and output were retained.",
            )
        return CommandResult(
            command=command,
            outcome=Outcome.SUCCESS,
            summary=f"{command} completed on {where}.",
            code="III_RUNTIME_ROUTE_COMPLETED",
            target=self.target_host,
            profile=self.profile,
            payload_schema="iii.runtime-route-result/v1",
            payload={**route_payload, "display": display},
            show_summary=not remote_output,
            terminal_reason="The command completed on the runtime host.",
        )

    def _run_with_progress(
        self,
        command: Sequence[str],
        argv: Sequence[str],
        progress: TextIO,
        run_kwargs: Mapping[str, Any],
    ) -> subprocess.CompletedProcess[str]:
        """Run ``command`` captured while reporting the runtime's progress."""
        outcome: dict[str, Any] = {}

        def worker() -> None:
            try:
                outcome["completed"] = _run(command, **run_kwargs)
            except BaseException as exc:  # re-raised in the caller's thread
                outcome["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        started = time.monotonic()
        operation = " ".join(_strip_host(argv))

        def say(text: str) -> None:
            elapsed = time.monotonic() - started
            progress.write(f"  [{elapsed:4.0f} s] {text}\n")
            progress.flush()

        action = _PROGRESS_ACTIONS.get(tuple(operation.split()[:2]), operation)
        progress.write(f"Waiting for {self.where} to {action}:\n")
        progress.flush()
        thread.start()
        previous: dict[str, str] = {}
        daemon_state = ""
        last_report = started
        while True:
            thread.join(PROGRESS_POLL_INTERVAL_SEC)
            if not thread.is_alive():
                break
            snapshot = self._probe_status()
            reported = False
            state = snapshot.get("daemon", "error")
            if state != "up":
                if state != daemon_state:
                    say(
                        "system daemon not running yet"
                        if state == "absent"
                        else f"runtime status unavailable: {snapshot.get('error', 'no answer')}"
                    )
                    reported = True
            else:
                if daemon_state != "up":
                    say("system daemon answering")
                    reported = True
                status = snapshot.get("status") or {}
                nodes = status.get("managed_nodes") or {}
                lines = _status_lines(status)
                for text in _change_report(previous, lines, nodes):
                    say(text)
                    reported = True
                previous = lines
            daemon_state = state
            now = time.monotonic()
            if reported:
                last_report = now
            elif now - last_report >= PROGRESS_HEARTBEAT_SEC:
                waiting = _waiting_on(previous) if daemon_state == "up" else []
                if waiting:
                    say("still waiting on " + "; ".join(waiting))
                elif daemon_state == "up" and previous:
                    say("all nodes and services ready; waiting for the command to return")
                else:
                    say("still working")
                last_report = now
        if "error" in outcome:
            raise outcome["error"]
        say("finished")
        return outcome["completed"]

    def _probe_status(self) -> dict[str, Any]:
        try:
            completed = _run(
                self._status_probe_command(),
                capture_output=True,
                timeout=PROGRESS_PROBE_TIMEOUT_SEC,
            )
        except subprocess.TimeoutExpired:
            return {"daemon": "error", "error": "status probe timed out"}
        for line in reversed((completed.stdout or "").splitlines()):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
        return {"daemon": "error", "error": f"status probe exited with status {completed.returncode}"}

    def _timeout_result(
        self, argv: Sequence[str], exc: subprocess.TimeoutExpired
    ) -> CommandResult:
        message = (
            _describe_timeout(self.route, self.endpoint, self.user, float(exc.timeout))
            + "; the local transport was terminated and the remote command may "
            "still be running. Inspect the runtime before retrying "
            "(III_RUNTIME_ROUTE_COMMAND_TIMEOUT_SEC adjusts this bound)."
        )
        return CommandResult(
            command="iii " + " ".join(argv),
            outcome=Outcome.FAILED,
            summary=f"The command on {self.where} timed out.",
            code="III_RUNTIME_ROUTE_TIMEOUT",
            target=self.target_host,
            profile=self.profile,
            findings=(Finding("III_RUNTIME_ROUTE_TIMEOUT", message),),
            payload_schema="iii.runtime-route-result/v1",
            payload={
                **self.plan,
                "exit_status": None,
                "timeout_seconds": float(exc.timeout),
                "stdout": _captured_text(exc.stdout),
                "stderr": _captured_text(exc.stderr),
                "display": "",
            },
            terminal_reason="The routed runtime command exceeded its transport deadline.",
        )


def _routing_option(name: str) -> bool:
    """--host, also abbreviated as argparse accepts it."""
    return len(name) >= len("--ho") and "--host".startswith(name)


def _strip_host(argv: Sequence[str]) -> list[str]:
    """The command line for the runtime host, which acts on its own runtime."""
    result: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        name, separator, _value = token.partition("=")
        if token.startswith("--") and _routing_option(name):
            index += 1 if separator else 2
            continue
        result.append(token)
        index += 1
    return result


def _verify_identity(
    *,
    route: str,
    endpoint: str,
    user: str,
    expected: str,
    where: str,
    timeouts: RouteTimeouts = RouteTimeouts(),
    ssh_host_options: Sequence[str] = (),
) -> tuple[str, str | None]:
    """The runtime host's CLI checkout hash and the profile provisioned on it.

    One call answers both; the profile is ``III_SYSTEM_PROFILE`` in the host's
    ``/etc/iii/runtime.env`` (None where there is none, as in the devcontainer).
    """

    identity = [
        "python3",
        "-c",
        _TREE_IDENTITY_SCRIPT,
        f"{REMOTE_WORKSPACE}/{CLI_TREE_RELATIVE}",
        RUNTIME_ENV,
    ]
    if route == "container":
        command = [
            "docker",
            "exec",
            "--user",
            "iii",
            "--workdir",
            REMOTE_WORKSPACE,
            endpoint,
            *identity,
        ]
    else:
        command = [
            "ssh",
            "-T",
            *timeouts.ssh_options(),
            *ssh_host_options,
            f"{user}@{endpoint}",
            shlex.join(identity),
        ]
    try:
        completed = _run(
            command, capture_output=True, timeout=timeouts.identity_timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeRoutingError(
            "III_RUNTIME_ROUTE_TIMEOUT",
            f"could not reach the runtime host {where}: "
            + _describe_timeout(route, endpoint, user, float(exc.timeout))
            + " (III_RUNTIME_ROUTE_IDENTITY_TIMEOUT_SEC adjusts this bound).",
        ) from exc
    if completed.returncode:
        detail = (
            _operator_stderr(completed.stderr or "").strip()
            or f"identity check exited with status {completed.returncode}"
        )
        raise RuntimeRoutingError(
            "III_RUNTIME_IDENTITY_UNVERIFIABLE",
            f"could not reach the runtime host {where} or verify its III CLI checkout: {detail}",
        )
    response = _json_object(completed.stdout, "selected runtime")
    observed = response.get("sha256")
    if not isinstance(observed, str) or observed.lower() != expected.lower():
        raise RuntimeRoutingError(
            "III_RUNTIME_CHECKOUT_MISMATCH",
            f"the III CLI on the runtime host {where} does not match this computer's "
            f"installed checkout (expected {expected}, observed {observed!r}); deploy this "
            "checkout to it (iii deploy dev) or reinstall this computer's CLI from the "
            "checkout the host runs.",
        )
    profile = response.get("profile")
    return observed, (str(profile) if profile else None)


PROVISIONED_PROFILE_SCRIPT = (
    f"sed -n 's/^III_SYSTEM_PROFILE=//p' {RUNTIME_ENV} 2>/dev/null | head -n 1"
)


def provisioned_profile_command(host: str, environment: Mapping[str, str]) -> list[str]:
    """A read-only SSH command that prints the profile provisioned on ``host``."""

    try:
        options = host_resolution.ssh_options(host)
    except host_resolution.HostResolutionError as exc:
        raise RuntimeRoutingError(exc.code, str(exc)) from exc
    user = environment.get("III_SSH_USER") or "iii"
    return [
        "ssh",
        "-T",
        *RouteTimeouts.from_environment(environment).ssh_options(),
        *options,
        f"{user}@{host}",
        PROVISIONED_PROFILE_SCRIPT,
    ]


def provisioned_profile(completed: subprocess.CompletedProcess[str], where: str) -> str:
    """The profile from :func:`provisioned_profile_command`'s output, or why there is none."""

    if completed.returncode:
        detail = _operator_stderr(completed.stderr or "").strip().splitlines()
        raise RuntimeRoutingError(
            "III_RUNTIME_IDENTITY_UNVERIFIABLE",
            f"the profile provisioned on the runtime host {where} could not be read: "
            + (detail[-1] if detail else f"ssh exited {completed.returncode}"),
        )
    lines = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
    profile = lines[-1] if lines else ""
    if profile not in PROVISIONED_PROFILES:
        raise RuntimeRoutingError(
            "III_HOST_NOT_PROVISIONED",
            f"the runtime host {where} has no provisioned profile ({RUNTIME_ENV} names "
            f"{profile or 'none'}); provision it with 'iii host provision --profile "
            "real|opti_track|hil'.",
        )
    return profile


def _devcontainer(checkout: str, selection: stored_host.HostSelection) -> str:
    completed = _run(
        [
            "docker",
            "ps",
            "--filter",
            f"label=devcontainer.local_folder={checkout}",
            "--format",
            "{{.ID}}",
        ],
        capture_output=True,
    )
    if completed.returncode:
        raise RuntimeRoutingError(
            "III_RUNTIME_CONTAINER_LOOKUP_FAILED",
            f"{selection.describe()}, so this command acts on this checkout's SIM "
            "devcontainer, but Docker could not be asked for it: "
            + (completed.stderr.strip() or "docker ps failed."),
        )
    containers = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if len(containers) != 1:
        raise RuntimeRoutingError(
            "III_RUNTIME_CONTAINER_UNAVAILABLE",
            f"{selection.describe()}, so this command acts on this checkout's SIM "
            f"devcontainer, and {len(containers)} running devcontainers are labeled for "
            f"checkout {checkout} (expected one). Start the SIM devcontainer, or store "
            "the aircraft's host with 'iii host set <host>' (or pass --host <host>).",
        )
    return containers[0]


def prepare_route(
    path: Sequence[str],
    args: argparse.Namespace,
    environment: Mapping[str, str],
) -> RuntimeRoute | None:
    if not is_runtime_path(path):
        return None
    install = _load_install(environment)
    if install is None:
        # Existing direct local and HTTP remote consumers retain their current
        # command paths unless they are using the native GC install wrapper.
        return None
    install_root, metadata = install
    install_profile = str(metadata["profile"])
    allowed = ALLOWED_PROFILES[install_profile]
    selection = getattr(args, "_iii_host_selection", None)
    if selection is None:
        try:
            selection = stored_host.select(getattr(args, "runtime_host", None), environment)
        except stored_host.StoredHostError as exc:
            raise RuntimeRoutingError("III_HOST_INVALID", str(exc)) from exc
    timeouts = RouteTimeouts.from_environment(environment)
    checkout = metadata["checkout"].get("checkout", "")
    expected_hash = metadata["checkout"]["content_sha256"][CLI_TREE_RELATIVE]
    if selection.host is None:
        if "sim" not in allowed:
            raise RuntimeRoutingError(
                "III_HOST_NOT_SET",
                f"{selection.describe()}. Without a host this command acts on this "
                f"checkout's SIM devcontainer, which a native {install_profile} install "
                "does not control. Store the aircraft's host with 'iii host set <host>' "
                "(or pass --host <host>); 'iii host show' shows what is stored.",
            )
        route, user = "container", "iii"
        endpoint = _devcontainer(str(checkout), selection)
        host = f"devcontainer:{endpoint}"
        ssh_host_options: tuple[str, ...] = ()
        where = f"{host} (this checkout's SIM devcontainer; {selection.describe()})"
    else:
        route = "ssh"
        user, endpoint = environment.get("III_SSH_USER") or "iii", selection.host
        host = f"{user}@{endpoint}"
        where = selection.describe()
        try:
            ssh_host_options = tuple(host_resolution.ssh_options(endpoint))
        except host_resolution.HostResolutionError as exc:
            raise RuntimeRoutingError(exc.code, f"runtime host {where}: {exc}") from exc
    observed_hash, provisioned = _verify_identity(
        route=route,
        endpoint=endpoint,
        user=user,
        expected=expected_hash,
        where=where,
        timeouts=timeouts,
        ssh_host_options=ssh_host_options,
    )
    if route == "container":
        profile = "sim"
    elif provisioned is None:
        raise RuntimeRoutingError(
            "III_HOST_NOT_PROVISIONED",
            f"the runtime host {where} has no provisioned profile ({RUNTIME_ENV} on it "
            "names no III_SYSTEM_PROFILE). Provision it with 'iii host provision --host "
            f"{endpoint} --profile real|opti_track|hil'.",
        )
    elif provisioned not in PROVISIONED_PROFILES:
        raise RuntimeRoutingError(
            "III_HOST_PROFILE_INVALID",
            f"the runtime host {where} is provisioned with the unknown profile "
            f"{provisioned!r} ({RUNTIME_ENV}); provision it again with 'iii host provision "
            f"--host {endpoint} --profile real|opti_track|hil'.",
        )
    else:
        profile = provisioned
    if profile not in allowed:
        raise RuntimeRoutingError(
            "III_RUNTIME_PROFILE_NOT_ALLOWED",
            f"the runtime host {where} is provisioned as {profile}, which a native "
            f"{install_profile} install does not control (it controls "
            f"{' and '.join(sorted(allowed))}). Select another host with --host or "
            "'iii host set', or install this computer's CLI with the matching profile "
            "(python3 scripts/install_gc.py --profile "
            f"{'deploy' if profile in ALLOWED_PROFILES['deploy'] else 'dev'}).",
        )
    return RuntimeRoute(
        install_root=install_root,
        install_profile=install_profile,
        profile=profile,
        route=route,
        endpoint=endpoint,
        target_host=host,
        user=user,
        checkout=str(checkout),
        expected_cli_hash=expected_hash,
        observed_cli_hash=observed_hash,
        timeouts=timeouts,
        ssh_host_options=ssh_host_options,
        selection=selection,
    )


def rejection(
    command_path: Sequence[str],
    error: RuntimeRoutingError,
    selection: stored_host.HostSelection | None = None,
) -> CommandResult:
    command = "iii " + " ".join(command_path)
    actions: list[NextAction] = []
    if error.code in {"III_HOST_NOT_SET", "III_HOST_INVALID"} or (
        selection is not None and selection.source == stored_host.SOURCE_STORED
    ):
        actions.append(NextAction(("iii", "host", "show"), "See the host this computer has stored."))
    if error.code == "III_HOST_NOT_SET":
        actions.append(
            NextAction(("iii", "host", "set", "--help"), "Store the aircraft's host for every command.")
        )
    actions.append(
        NextAction(
            ("iii", *command_path, "--help"),
            "Review the command and its --host option before retrying.",
        )
    )
    return CommandResult(
        command=command,
        outcome=Outcome.REJECTED,
        summary=(
            "No runtime host is set for this command."
            if error.code == "III_HOST_NOT_SET"
            else "The runtime host could not be used for this command."
        ),
        code=error.code,
        findings=(Finding(error.code, str(error), field="host"),),
        next_actions=tuple(actions),
        target=None if selection is None else selection.host,
    )


def add_route_preflight(route: RuntimeRoute):
    return lambda _args: route.plan
