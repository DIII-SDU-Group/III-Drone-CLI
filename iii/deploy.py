"""Developer-first deployment commands for the research aircraft."""

from __future__ import annotations

import argparse

from . import deploy_missions, developer_deploy


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def initialize(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="deploy_command")

    developer_parser = subparsers.add_parser(
        "dev",
        help="synchronize an editable workspace directly over ordinary SSH and rsync",
    )
    developer_parser.add_argument("--host", default="iii.local", help="Pi hostname or IP")
    developer_parser.add_argument("--user", default="iii", help="interactive SSH user")
    developer_parser.add_argument(
        "--remote-workspace", default="/home/iii/ws", help="editable remote workspace"
    )
    developer_parser.add_argument(
        "--path",
        action="append",
        default=[],
        help=(
            "workspace-relative path to synchronize (repeatable; defaults to clean source "
            "components plus setup, scripts, tools, and deployment)"
        ),
    )
    developer_parser.add_argument(
        "--mirror",
        action="store_true",
        help="delete remote files absent from each selected local path",
    )
    developer_parser.add_argument(
        "--build",
        action="store_true",
        help=(
            "cross-build the ARM64 runtime and Micro XRCE-DDS agent on this workstation "
            "(as iii deploy build does) and synchronize the install tree "
            "(the Pi is never used as a compiler)"
        ),
    )
    developer_parser.add_argument(
        "--restart",
        action="store_true",
        help=(
            "accepted for compatibility: every deployment restarts the system "
            "daemon and the Runtime API"
        ),
    )
    developer_parser.add_argument(
        "--parameters",
        choices=("keep", "defaults"),
        default="keep",
        help=(
            "what happens to the living parameters of the Pi's profile: keep (default) "
            "leaves tuned values and only adds new parameters at the next start; "
            "defaults sets them to this checkout's tracked default after saving the "
            "replaced set as a snapshot"
        ),
    )
    developer_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "proceed although the session to the Pi does not run over Ethernet or the "
            "aircraft's disarmed and landed state cannot be read (never overrides an armed "
            "or flying aircraft)"
        ),
    )
    developer_parser.set_defaults(
        func=developer_deploy.deploy,
        _iii_mutating=False,
        _iii_direct_mutation=True,
    )

    build_parser = subparsers.add_parser(
        "build",
        help=(
            "cross-build the Pi's ARM64 runtime and Micro XRCE-DDS agent on this "
            "computer without deploying it"
        ),
        description=(
            "Run the cross-build of `iii deploy dev --build` alone: the same script "
            "(scripts/build/cross_compile_arm64.sh), builder image, CPU and memory "
            "caps, output (.cache/iii/arm64-cross, or III_CROSS_OUTPUT_DIR) and ccache. "
            "It changes only that local cache: no SSH, no rsync, no Pi contact and no "
            "restart. A later `iii deploy dev --build` finds the packages up to date "
            "and only synchronizes."
        ),
    )
    build_parser.add_argument(
        "--parallel-workers",
        type=_positive_int,
        default=None,
        metavar="N",
        help=(
            "colcon packages built at once (passed to the cross-build script; "
            "default: III_CROSS_PARALLEL_WORKERS or 2)"
        ),
    )
    build_parser.set_defaults(func=developer_deploy.build, _iii_mutating=False)

    status_parser = subparsers.add_parser(
        "status", help="inspect editable-workspace runtime services over ordinary SSH"
    )
    status_parser.add_argument("--host", default="iii.local", help="Pi hostname or IP")
    status_parser.add_argument("--user", default="iii", help="interactive SSH user")
    status_parser.set_defaults(func=developer_deploy.status, _iii_mutating=False)

    deploy_missions.initialize(subparsers)
