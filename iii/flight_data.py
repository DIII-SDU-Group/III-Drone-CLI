"""The flight data tree, on the runtime host and mirrored on this computer.

The runtime host keeps everything a flight leaves behind in
``/home/iii/ws/flight-data/<profile>/`` (``rosbags/``, ``px4-logs/``, later
``logs/``): the flight recorder writes its rosbags there and the Runtime API
stages each PX4 log there when the aircraft disarms. The profile is the
runtime's own, so data from different profiles never mixes. Pulling copies
files to the same relative path under ``flight-data/`` in the workspace here
(untracked), so this computer holds a mirror of the host's tree.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import threading
from typing import Callable

from .px4_log import SSH_OPTIONS, workspace_root

REMOTE_ROOT = "/home/iii/ws/flight-data"
LOCAL_DIRECTORY = "flight-data"


class CopyError(RuntimeError):
    """An rsync copy from the runtime host failed."""


def local_root(args: argparse.Namespace) -> Path | None:
    """The mirror here: ``--dest``, else ``flight-data/`` in the workspace."""
    if getattr(args, "dest", None):
        return Path(args.dest).expanduser().resolve()
    environment = getattr(args, "_iii_environment", None)
    root = workspace_root(dict(os.environ if environment is None else environment))
    return None if root is None else root / LOCAL_DIRECTORY


def shown(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd())) + "/"
    except ValueError:
        return str(path) + "/"


_PROGRESS = re.compile(r"^\s*([\d,]+)\s+(\d+)%\s+(\S+)\s+(\d+:\d+:\d+)")


def rsync(ssh_target: str, remote_path: str, target: Path, on_bytes: Callable[[int], None]) -> None:
    """Copy ``remote_path`` (a file, or a directory when it ends in '/') to ``target``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "rsync", "-a", "--partial", "--info=progress2", "--no-inc-recursive",
        "-e", "ssh " + " ".join(SSH_OPTIONS), f"{ssh_target}:{remote_path}",
        str(target) + ("/" if remote_path.endswith("/") else ""),
    ]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    errors: list[bytes] = []
    reader = threading.Thread(target=lambda: errors.append(process.stderr.read()), daemon=True)
    reader.start()
    buffer = b""
    try:
        while True:
            chunk = process.stdout.read1(4096) if hasattr(process.stdout, "read1") else process.stdout.read(4096)
            if not chunk:
                break
            buffer += chunk
            *parts, buffer = re.split(rb"[\r\n]", buffer)
            for part in parts:
                match = _PROGRESS.match(part.decode("utf-8", errors="replace"))
                if match:
                    on_bytes(int(match[1].replace(",", "")))
        returncode = process.wait()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    reader.join(timeout=5)
    if returncode:
        detail = b"".join(errors).decode("utf-8", errors="replace").strip().splitlines()
        detail = [line for line in detail if "setlocale" not in line]
        raise CopyError(f"rsync exited with status {returncode}" + (f": {detail[-1]}" if detail else ""))
