"""Top-level ``iii`` command dispatcher using the universal result contract."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from importlib import import_module
from io import StringIO
import os
import sys
from typing import Mapping, Sequence, TextIO

import argcomplete

from . import runtime_routing, stored_host
from .result import CommandResult, Finding, Outcome
from .runner import (
    ParserSignal,
    ResultArgumentParser,
    add_universal_help,
    extract_universal_options,
    inventory_parser,
    invoke,
    parser_result,
    render,
)


def live_output_command(path: tuple[str, ...], args: argparse.Namespace) -> bool:
    """Commands whose output is the stream itself: logs and watched status.

    They write straight to the terminal (the system tmux panes run them);
    capturing their output would show nothing until they end, which a
    followed log never does.
    """
    if path == ("system", "logs"):
        return True
    if path == ("system", "status"):
        return bool(getattr(args, "watch", False))
    if path == ("system", "progress"):
        return bool(getattr(args, "follow", False))
    if path in {("system", "daemon", "logs"), ("api", "logs")}:
        return bool(getattr(args, "follow", False))
    if path == ("payload", "gripper", "open"):
        # The bench override's warning and typed confirmation, at a terminal
        # (routed: ssh -tt to the runtime host).
        return bool(getattr(args, "bench", False))
    return False


# Lifecycle commands routed to a runtime host report the runtime's progress
# (nodes and services coming up, what start is waiting for) while they run.
ROUTED_PROGRESS_COMMANDS = {
    ("system", "boot"),
    ("system", "start"),
    ("system", "stop"),
    ("system", "restart"),
    ("system", "shutdown"),
    ("system", "service", "start"),
    ("system", "service", "stop"),
    ("system", "service", "restart"),
}


# Commands that stream their progress to the terminal while they run.
PROGRESS_STREAM_COMMANDS = {
    # Each lifecycle command's daemon operation, step by step (lifecycle_progress).
    ("system", "boot"),
    ("system", "start"),
    ("system", "stop"),
    ("system", "restart"),
    ("system", "shutdown"),
    ("system", "service", "start"),
    ("system", "service", "stop"),
    ("system", "service", "restart"),
    ("deploy", "dev"),
    ("deploy", "build"),
    ("deploy", "missions"),
    ("host", "provision"),
    ("host", "set"),
    ("host", "clear"),
    ("host", "image", "write"),
    ("opti-track", "calibrate"),
    ("flight-data", "pull"),
    ("px4", "reboot"),
    ("flight-data", "clear"),
    ("viz", "open"),
    ("viz", "play"),
    ("gc", "start"),
    ("gc", "restart"),
    ("gc", "stop"),
}


def build_parser() -> argparse.ArgumentParser:
    parser = ResultArgumentParser(prog="iii")
    add_universal_help(parser)
    subparsers = parser.add_subparsers(dest="subcommand")

    system = import_module("iii.system")
    parser_system = subparsers.add_parser(
        "system", help="Commands for system management"
    )
    system.initialize(parser_system)

    parser_config = subparsers.add_parser(
        "config", help="Inspect, compare and adopt the runtime's configuration parameters"
    )
    config_commands = parser_config.add_subparsers(dest="config_command")
    parser_config_sim = config_commands.add_parser(
        "sim", help="inspect and recover this clone's living simulation configuration"
    )
    import_module("iii.config_sim").initialize(parser_config_sim)
    parser_config_sync = config_commands.add_parser(
        "sync", help="compare or set a profile's living parameters to the tracked default"
    )
    import_module("iii.config_sync").initialize(parser_config_sync)
    # Read-only status, diff, get, history and snapshot list/pull, and adopt
    # (writes this checkout's tracked default only).
    import_module("iii.config_inspect").initialize(config_commands)
    import_module("iii.config_adopt").initialize(config_commands)

    parser_opti_track = subparsers.add_parser(
        "opti-track", help="OptiTrack lab tools (opti_track profile)"
    )
    import_module("iii.opti_track").initialize(parser_opti_track)

    deploy = import_module("iii.deploy")
    parser_deploy = subparsers.add_parser(
        "deploy", help="Commands for deploying parts of the system"
    )
    deploy.initialize(parser_deploy)

    mission = import_module("iii.mission")
    parser_mission = subparsers.add_parser(
        "mission", help="Commands for installed mission catalogs"
    )
    mission.initialize(parser_mission)

    parser_overview = subparsers.add_parser(
        "overview", help="Show or clear the stored powerline and pylon overviews"
    )
    import_module("iii.overview").initialize(parser_overview)

    host = import_module("iii.host")
    parser_host = subparsers.add_parser(
        "host", help="Store this computer's runtime host (set, show, clear); provision and maintain III hosts"
    )
    host.initialize(parser_host)

    qgc = import_module("iii.qgc")
    parser_qgc = subparsers.add_parser(
        "qgc", help="Manage the pinned host QGroundControl user service"
    )
    qgc.initialize(parser_qgc)

    parser_gc = subparsers.add_parser(
        "gc", help="Start, stop, and inspect the ground-control GUI"
    )
    import_module("iii.gc").initialize(parser_gc)

    api = import_module("iii.api")
    parser_api = subparsers.add_parser(
        "api", help="Manage the local III Runtime API system service"
    )
    api.initialize(parser_api)


    parser_flight_data = subparsers.add_parser(
        "flight-data", help="Flights: rosbag, III logs and PX4 logs per flight; status, list, info, pull, clear"
    )
    import_module("iii.flight_data_commands").initialize(parser_flight_data)

    parser_viz = subparsers.add_parser(
        "viz", help="Live visualization over Wi-Fi (start/stop/status on the Pi, open RViz here) and bag playback"
    )
    import_module("iii.viz").initialize(parser_viz)

    px4 = import_module("iii.px4")
    parser_px4 = subparsers.add_parser(
        "px4", help="Inspect the Pi-side PX4 network link"
    )
    px4.initialize(parser_px4)

    parser_payload = subparsers.add_parser(
        "payload", help="Close or open the charger gripper on the runtime host (open --bench: bench override)"
    )
    import_module("iii.payload").initialize(parser_payload)

    runtime_routing.add_host_arguments(parser)
    inventory_parser(parser)
    return parser


def _subparser(
    parser: argparse.ArgumentParser, argv: Sequence[str]
) -> tuple[argparse.ArgumentParser, tuple[str, ...]]:
    current = parser
    path: list[str] = []
    for token in argv:
        selected = None
        for action in current._actions:
            if (
                isinstance(action, argparse._SubParsersAction)
                and token in action.choices
            ):
                selected = action.choices[token]
                break
        if selected is None:
            if token.startswith("-"):
                continue
            break
        current = selected
        path.append(token)
    return current, tuple(path)


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin: TextIO | None = None,
    environment: Mapping[str, str] | None = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    input_stream = sys.stdin if stdin is None else stdin
    env = os.environ if environment is None else environment

    try:
        options, parser_argv = extract_universal_options(raw_argv)
    except ParserSignal as exc:
        result = parser_result(
            argv=raw_argv, help_text="Run 'iii --help' for usage.", error=exc.message
        )
        return render(
            result,
            output=(
                "json"
                if "--json" in raw_argv or "--output=json" in raw_argv
                else "human"
            ),
            stdout=out,
            stderr=err,
        )

    parser = build_parser()
    selected_parser, path = _subparser(parser, parser_argv)
    parser_stdout = StringIO()
    parser_stderr = StringIO()
    try:
        with redirect_stdout(parser_stdout), redirect_stderr(parser_stderr):
            argcomplete.autocomplete(parser)
            args = parser.parse_args(parser_argv)
    except ParserSignal as exc:
        help_text = parser_stdout.getvalue() or selected_parser.format_help()
        error = None if exc.status == 0 else exc.message
        result = parser_result(
            argv=parser_argv, help_text=help_text, error=error, path=path
        )
        return render(
            result,
            output=options.output,
            stdout=out,
            stderr=err,
            diagnostics=parser_stderr.getvalue(),
        )

    spec = getattr(args, "_iii_command_spec", None)
    if spec is None:
        result = parser_result(
            argv=parser_argv,
            help_text=selected_parser.format_help(),
            error=None,
            path=path,
        )
        return render(result, output=options.output, stdout=out, stderr=err)

    # The parser's command spec is authoritative.  A root option with a value
    # (for example ``--host iii.local``) can precede the command, where the
    # lightweight help-path scanner cannot identify its subparser.
    path = spec.path

    # The host: --host, else this computer's stored host (iii host set), else
    # none (the local runtime; commands that need a Pi refuse).
    runtime_host = getattr(args, "runtime_host", None)
    runtime_command = (
        runtime_routing.is_runtime_path(path)
        or tuple(path[:2]) in runtime_routing.LOCAL_RUNTIME_PATHS
    )
    host_command = bool(getattr(args, "_iii_needs_host", False))
    selection: stored_host.HostSelection | None = None
    if runtime_host is not None and not (runtime_command or host_command):
        result = parser_result(
            argv=parser_argv,
            help_text=selected_parser.format_help(),
            error=f"iii {' '.join(path)} does not act on a runtime host and takes no --host.",
            path=path,
        )
        return render(result, output=options.output, stdout=out, stderr=err)
    if runtime_command or host_command:
        explicit = getattr(args, "host", None) if host_command else None
        try:
            selection = stored_host.select(explicit or runtime_host, env)
        except stored_host.StoredHostError as exc:
            if explicit or runtime_host:
                result = parser_result(
                    argv=parser_argv,
                    help_text=selected_parser.format_help(),
                    error=f"--host: {exc}",
                    path=path,
                )
                return render(result, output=options.output, stdout=out, stderr=err)
            result = runtime_routing.rejection(
                path, runtime_routing.RuntimeRoutingError("III_HOST_INVALID", str(exc))
            )
            return render(result, output=options.output, stdout=out, stderr=err)
        setattr(args, "_iii_host_selection", selection)
        if host_command:
            if selection.host is None and getattr(args, "_iii_needs_host") == "required":
                result = stored_host.not_set_result(path, selection)
                return render(result, output=options.output, stdout=out, stderr=err)
            args.host = selection.host
        elif selection.host is not None:
            args.runtime_host = selection.host
            try:
                env = runtime_routing.with_runtime_host(env, selection.host)
            except runtime_routing.RuntimeRoutingError as exc:
                result = runtime_routing.rejection(path, exc, selection)
                return render(result, output=options.output, stdout=out, stderr=err)

    if (
        path == ("api", "logs")
        and getattr(args, "follow", False)
        and options.output == "json"
    ):
        result = parser_result(
            argv=parser_argv,
            help_text=selected_parser.format_help(),
            error="iii api logs --follow streams live output and cannot use --json.",
            path=path,
        )
        return render(result, output=options.output, stdout=out, stderr=err)

    if path[:1] == ("payload",):
        # The gripper bench override needs an operator at a terminal, here
        # and on the runtime host it is routed to.
        payload = import_module("iii.payload")
        refusal = payload.preflight_refusal(path, args, options, input_stream, env)
        if refusal is not None:
            return render(refusal, output=options.output, stdout=out, stderr=err)
        parser_argv = payload.forwarded_argv(path, args, parser_argv)

    try:
        route = runtime_routing.prepare_route(path, args, env)
    except runtime_routing.RuntimeRoutingError as exc:
        result = _with_host_source(runtime_routing.rejection(path, exc, selection), selection)
        return render(result, output=options.output, stdout=out, stderr=err)

    invoke_environment = env
    if route is not None:
        args.target = route.target_host
        if getattr(args, "profile", None) is None:
            # The profile provisioned on the runtime host (sim in the devcontainer).
            args.profile = route.profile

        live = options.output == "human" and live_output_command(tuple(path), args)
        interactive = tuple(path) == ("system", "attach") or live
        if interactive:
            tty = bool(getattr(input_stream, "isatty", lambda: False)())
            return route.execute(
                parser_argv,
                output=options.output,
                mutating=spec.mutating,
                tty=tty,
                stream=live,
                stdout_stream=out,
                stderr_stream=err,
                stdin_stream=input_stream,
            )

        original_spec = spec
        spec = replace(
            original_spec,
            plan_provider=(
                runtime_routing.add_route_preflight(route)
                if original_spec.mutating
                else None
            ),
        )
        setattr(args, "_iii_command_spec", spec)
        setattr(
            args,
            "func",
            lambda _args: route.execute(
                parser_argv,
                output=options.output,
                mutating=spec.mutating,
                stdout_stream=out,
                stderr_stream=err,
                progress=(
                    err
                    if options.output == "human"
                    and tuple(path) in ROUTED_PROGRESS_COMMANDS
                    else None
                ),
            ),
        )
        if tuple(path) == ("config", "sync"):
            # The Pi compares with this checkout's tracked default, sent along.
            provider, action = import_module("iii.config_sync").routed(
                route,
                parser_argv,
                args,
                output=options.output,
                stdout_stream=out,
                stderr_stream=err,
            )
            spec = replace(spec, plan_provider=provider)
            setattr(args, "_iii_command_spec", spec)
            setattr(args, "func", action)
        native_environment = dict(env)
        native_environment["CLI_CONFIGURATION"] = "host"
        invoke_environment = native_environment

    # Direct attended deployment progress must bypass invoke()'s diagnostic
    # capture so the operator sees stage updates while commands are running.
    # JSON stdout remains a single machine-readable result.
    setattr(
        args,
        "_iii_progress_stream",
        err
        if options.output == "human" and spec.path in PROGRESS_STREAM_COMMANDS
        else None,
    )
    result, diagnostics = invoke(
        args=args,
        spec=spec,
        argv=parser_argv,
        options=options,
        environment=invoke_environment,
        input_stream=input_stream,
        error_stream=err,
        live_output=options.output == "human" and live_output_command(tuple(spec.path), args),
    )
    result = _with_host_source(result, selection)
    return render(
        result, output=options.output, stdout=out, stderr=err, diagnostics=diagnostics
    )


def _with_host_source(
    result: CommandResult, selection: stored_host.HostSelection | None
) -> CommandResult:
    """Say which host a command that did not succeed used, and where it came from."""

    if selection is None or result.outcome is Outcome.SUCCESS:
        return result
    if result.code == stored_host.HOST_NOT_SET:
        return result  # its own message says that no host is set
    if any(finding.code == stored_host.HOST_SOURCE for finding in result.findings):
        return result
    if selection.host is None:
        message = (
            "No host was used: no --host was given and this computer stores none "
            "('iii host set <host>' stores one)."
        )
    elif selection.source == stored_host.SOURCE_STORED:
        message = (
            f"Host {selection.host} is this computer's stored host "
            f"({stored_host.shown_path(selection.file) if selection.file else 'iii host show'}); "
            "--host overrides it for one command, 'iii host set' changes it."
        )
    else:
        message = f"Host {selection.host} came from --host."
    return replace(
        result,
        findings=(*result.findings, Finding(stored_host.HOST_SOURCE, message, severity="info")),
    )


if __name__ == "__main__":
    raise SystemExit(main())
