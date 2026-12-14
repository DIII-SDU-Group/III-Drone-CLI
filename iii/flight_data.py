"""The flight data tree: on the runtime host, and mirrored on this computer.

The system daemon on the runtime host keeps one record per flight in
``/home/iii/ws/flight-data/<profile>/<UTC date>/<UTC start>Z/``: ``flight.yaml``,
``timeline.jsonl``, ``rosbag/``, ``px4/`` and ``logs/`` (see
docs/flight-data.md). Pulling copies a flight to the same path under
``flight-data/`` in the workspace here (untracked), so this computer holds a
mirror of the host's tree. In SIM the devcontainer's workspace is the
checkout, so the flights are already here.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import shlex
from typing import Callable, Sequence, TextIO

from . import host_resolution

REMOTE_ROOT = "/home/iii/ws/flight-data"
LOCAL_DIRECTORY = "flight-data"
SSH_OPTIONS = (
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=5",
    "-o", "ServerAliveCountMax=3",
)


class CopyError(RuntimeError):
    """An rsync copy from the runtime host failed."""


# ---------------------------------------------------------------- formatting


def _mb(size: float) -> str:
    return f"{size / 1e6:.1f} MB"


def _duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def _bar(fraction: float, width: int = 24) -> str:
    filled = int(round(max(0.0, min(1.0, fraction)) * width))
    return "█" * filled + "░" * (width - filled)


class Progress:
    """Live progress on a terminal; periodic lines when not on a terminal."""

    def __init__(self, stream: TextIO | None, *, clock: Callable[[], float] = time.monotonic):
        self.stream = stream
        self.tty = bool(stream is not None and getattr(stream, "isatty", lambda: False)())
        self.clock = clock
        self._width = 0
        self._last_plain = 0.0

    def line(self, text: str) -> None:
        if self.stream is None:
            return
        self._clear()
        self.stream.write(text + "\n")
        self.stream.flush()

    def update(self, text: str, *, force: bool = False) -> None:
        if self.stream is None:
            return
        if self.tty:
            self.stream.write("\r" + text.ljust(self._width))
            self._width = len(text)
            self.stream.flush()
            return
        now = self.clock()
        if force or now - self._last_plain >= 5.0:
            self.stream.write(text + "\n")
            self.stream.flush()
            self._last_plain = now

    def _clear(self) -> None:
        if self.tty and self._width:
            self.stream.write("\r" + " " * self._width + "\r")
            self._width = 0


def _stage_line(prefix: str, stage: str, done: float, total: float, started: float, now: float) -> str:
    fraction = done / total if total else 1.0
    elapsed = now - started
    rate = done / elapsed if elapsed > 0.2 else 0.0
    # The first second is mostly start-up delay; an estimate from it misleads.
    settled = elapsed >= 1.0 and fraction >= 0.02 and rate > 0
    eta = f"{_duration((total - done) / rate)} left" if settled else "estimating"
    return (
        f"{prefix} {stage:<11} {_bar(fraction)} {fraction * 100:3.0f}%  "
        f"{done / 1e6:5.1f}/{total / 1e6:.1f} MB  {rate / 1e3:5.0f} kB/s  {eta}"
    )


# ------------------------------------------------------------ local storage


def workspace_root(environment: dict[str, str] | None = None) -> Path | None:
    """The III workspace: the current directory's, else the installed checkout."""
    env = os.environ if environment is None else environment
    current = Path.cwd().resolve()
    for candidate in (current, *current.parents):
        if (candidate / "deps" / "submodule-lock.txt").is_file() and (
            candidate / "tools" / "III-Drone-CLI"
        ).is_dir():
            return candidate
    install_root = env.get("III_GC_INSTALL_ROOT")
    if install_root:
        try:
            manifest = json.loads((Path(install_root) / "install.json").read_text(encoding="utf-8"))
            checkout = Path(manifest["checkout"]["checkout"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if checkout.is_dir():
            return checkout
    return None


# ------------------------------------------------------------- where it is


def environment(args: argparse.Namespace) -> dict[str, str]:
    value = getattr(args, "_iii_environment", None)
    return dict(os.environ if value is None else value)


def remote(args: argparse.Namespace) -> bool:
    """The flights are on another host: a ground computer serving a Pi.

    From a ground computer (the native GC install) the runtime host is the
    selected one (--host, else the stored host, iii host set); with none, the
    SIM devcontainer writes into this checkout.
    """
    return bool(environment(args).get("III_GC_INSTALL_ROOT")) and bool(getattr(args, "runtime_host", None))


def host(args: argparse.Namespace) -> str:
    """The selected runtime host (--host, else the stored host)."""
    return str(getattr(args, "runtime_host", None) or "")


def host_arguments(args: argparse.Namespace) -> tuple[str, ...]:
    """``--host`` for a suggested command when a host is selected."""
    selected = host(args)
    return ("--host", selected) if selected else ()


def ssh_options(args: argparse.Namespace) -> list[str]:
    """SSH options for the runtime host: an unresolvable ``.local`` name uses its
    last known address, host-key checking stays strict (``iii.host_resolution``)."""
    return [*SSH_OPTIONS, *host_resolution.ssh_options(host(args))]


def api_address(args: argparse.Namespace) -> str:
    """The runtime host for HTTP: the name, or its last known address when it does not resolve."""
    return host_resolution.connect_address(host(args))


def where(args: argparse.Namespace) -> str:
    return host(args) if remote(args) else "this computer"


def local_root(args: argparse.Namespace) -> Path | None:
    """The tree here: ``--dest``, else ``flight-data/`` in the workspace."""
    if getattr(args, "dest", None):
        return Path(args.dest).expanduser().resolve()
    root = workspace_root(environment(args))
    if root is None and Path(REMOTE_ROOT).is_dir():
        return Path(REMOTE_ROOT)  # on the runtime host itself
    return None if root is None else root / LOCAL_DIRECTORY


def shown(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd())) + "/"
    except ValueError:
        return str(path) + "/"


_PROGRESS = re.compile(r"^\s*([\d,]+)\s+(\d+)%\s+(\S+)\s+(\d+:\d+:\d+)")


def rsync(ssh_target: str, remote_path: str, target: Path, on_bytes: Callable[[int], None],
          ssh_options: Sequence[str] = SSH_OPTIONS, extra_args: Sequence[str] = ()) -> None:
    """Copy ``remote_path`` (a directory when it ends in '/') to ``target``, in place.

    Files still being written on the host (``*.part``) and the host's pulled
    marker (``.pulled.json``) are left out. ``extra_args`` go to rsync (e.g.
    ``--ignore-existing``: never touch a file already here).
    """
    target.mkdir(parents=True, exist_ok=True)
    command = [
        "rsync", "-a", "--partial", "--info=progress2", "--no-inc-recursive", "--exclude=*.part",
        "--exclude=*.part.cancelled", "--exclude=.pulled.json*", *extra_args, "-e", shlex.join(["ssh", *ssh_options]),
        f"{ssh_target}:{remote_path}",
        str(target) + "/",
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
