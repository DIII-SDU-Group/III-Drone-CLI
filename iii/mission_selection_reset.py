"""Reset the mission selection stored on the Pi to the profile default.

The mission selection is drone state: the mission executor stores the
operator's selection on the vehicle (``<state dir>/selection.json``; the state
directory is ``III_MISSION_STATE_DIR``, else ``~iii/.local/state/iii/mission``;
docs/mission-and-behavior-layer.md, "Mission selection") and restores it at
every start. Besides ``iii mission select --default``, only ``iii deploy dev``
and ``iii host provision`` reset it: both run :func:`remote_command` on the Pi
before they restart the system daemon, so the restarted runtime starts the
profile default.

The command reads ``III_MISSION_STATE_DIR`` from ``/etc/iii/runtime.env`` (the
environment the services run with), removes the file as the ``iii`` user and
syncs the directory. Nothing stored, or no ``iii`` user yet (a first
provisioning), is not an error.
"""

from __future__ import annotations

import shlex

STAGE = "mission selection reset"
ACTIVITY = "resetting the mission selection stored on the Pi to the profile default"
STATE_FILE = "selection.json"
RUNTIME_USER = "iii"
RUNTIME_ENV = "/etc/iii/runtime.env"


def remote_script(runtime_env: str = RUNTIME_ENV) -> str:
    """The shell script run on the Pi (POSIX sh); ``runtime_env`` for tests."""

    env = shlex.quote(runtime_env)
    return (
        "set -e; "
        'dir=""; '
        f"if [ -r {env} ]; then "
        f"dir=$(sed -n 's/^III_MISSION_STATE_DIR=//p' {env} | tail -n 1 | tr -d \"\\\"'\"); "
        "fi; "
        'if [ -z "$dir" ]; then '
        f"home=$(getent passwd {RUNTIME_USER} | cut -d: -f6); "
        'if [ -z "$home" ]; then '
        f"echo 'mission selection: no {RUNTIME_USER} user yet, nothing stored'; exit 0; "
        "fi; "
        'dir="$home/.local/state/iii/mission"; '
        "fi; "
        f'file="$dir/{STATE_FILE}"; '
        'if [ ! -e "$file" ]; then '
        "echo 'mission selection: already the profile default (nothing stored)'; exit 0; "
        "fi; "
        f'if [ "$(id -un)" = {RUNTIME_USER} ]; then rm -f -- "$file"; '
        f'else sudo -n -u {RUNTIME_USER} rm -f -- "$file"; fi; '
        'sync -f "$dir" 2>/dev/null || sync; '
        'echo "mission selection: reset to the profile default (removed $file)"'
    )


def remote_command() -> str:
    """The SSH command line that resets the stored selection on the Pi."""

    return "sh -c " + shlex.quote(remote_script())
