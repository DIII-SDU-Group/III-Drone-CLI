"""Live progress of a lifecycle command: the system daemon's operation, step by step.

``iii system boot|start|stop|restart|shutdown`` and ``iii system service
start|stop|restart`` give the daemon their own operation id and follow that
operation (``lifecycle_progress``) while the command runs, printing each step
as it changes with the shared renderer
(``iii_drone_contracts.lifecycle_text``), the same steps the GUI shows. A
ground computer that routes the command to the Pi streams these lines as they
come. ``iii system progress`` shows (``--follow``: follows) the running or
latest operation, also one the GUI started.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import threading
from typing import Any, Callable, Iterator, TextIO
import uuid

FOLLOW_WAIT_SEC = 10.0
FINAL_LINES_WAIT_SEC = 5.0


def _load_text():
    """``iii_drone_contracts.lifecycle_text`` without the Contracts package (pydantic)."""
    import importlib.util
    import sys

    name = "iii_drone_contracts.lifecycle_text"
    if name in sys.modules:
        return sys.modules[name]
    relative = Path("iii_drone_contracts") / "lifecycle_text.py"
    candidates = [Path(entry or ".") / relative for entry in sys.path]
    candidates.append(Path(__file__).resolve().parents[3] / "src" / "III-Drone-Contracts" / relative)
    file = next((candidate for candidate in candidates if candidate.is_file()), None)
    if file is None:
        raise ImportError(
            "iii_drone_contracts/lifecycle_text.py (src/III-Drone-Contracts) is not on the Python path"
        )
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


text = _load_text()


def new_operation_id() -> str:
    return uuid.uuid4().hex


def _follow_operation():
    from .system_client import RUNTIME_PACKAGE  # noqa: F401 - puts the Runtime package on the path
    from iii_drone_runtime.daemon.progress import follow_operation

    return follow_operation


class _Printer:
    def __init__(self, stream: TextIO):
        self._stream = stream
        self._printer = text.OperationPrinter()
        self._lock = threading.Lock()
        self.last: dict | None = None

    def __call__(self, operation: dict) -> None:
        with self._lock:
            self.last = operation
            lines = self._printer.lines(operation)
            for line in lines:
                self._stream.write(line + "\n")
            if lines:
                self._stream.flush()

    @property
    def finished(self) -> bool:
        return self._printer.finished


@contextmanager
def following(
    fetch: Callable[..., dict] | None,
    operation_id: str,
    stream: TextIO | None,
) -> Iterator[_Printer | None]:
    """Print the operation's steps to ``stream`` while the block runs the command.

    ``fetch`` is the daemon client's ``lifecycle_progress`` (or the Runtime
    API's); without a stream (``--json``) or a fetch nothing is followed.
    After the block, the outcome is printed once the operation has ended.
    """
    if stream is None or fetch is None:
        yield None
        return
    printer = _Printer(stream)
    stop = threading.Event()
    follow = _follow_operation()
    thread = threading.Thread(
        target=lambda: follow(fetch, operation_id, on_operation=printer, stop=stop, wait_sec=FOLLOW_WAIT_SEC),
        name="lifecycle-progress",
        daemon=True,
    )
    thread.start()
    try:
        yield printer
    finally:
        # The operation has ended with the command: its last snapshot comes at once.
        thread.join(timeout=FINAL_LINES_WAIT_SEC)
        stop.set()
        if not printer.finished:
            try:
                reply = fetch(operation_id, since=0, wait_sec=0.0)
            except Exception:  # noqa: BLE001 - an older daemon or a daemon that went away
                reply = None
            if isinstance(reply, dict) and isinstance(reply.get("operation"), dict):
                printer(reply["operation"])


def show(
    fetch: Callable[..., dict],
    stream: TextIO,
    *,
    operation_id: str | None = None,
    follow: bool = False,
) -> dict | None:
    """``iii system progress``: the running or latest operation (``follow``: until it ends)."""
    reply = fetch(operation_id, since=0, wait_sec=0.0)
    operation = reply.get("operation") if isinstance(reply, dict) else None
    if not isinstance(operation, dict):
        stream.write("No lifecycle operation since the system daemon started.\n")
        return None
    printer = _Printer(stream)
    printer(operation)
    if follow and not text.is_final(operation):
        last = _follow_operation()(fetch, operation["id"], on_operation=printer, wait_sec=FOLLOW_WAIT_SEC)
        return last or operation
    if not follow and not text.is_final(operation):
        stream.write("  (running; iii system progress --follow follows it)\n")
    return operation


def outcome_summary(operation: dict | None) -> dict[str, Any] | None:
    """The operation in a command's structured result (``--json``)."""
    if not isinstance(operation, dict):
        return None
    return {
        "id": operation.get("id"),
        "title": operation.get("title"),
        "state": operation.get("state"),
        "elapsed_s": operation.get("elapsed_s"),
        "error": operation.get("error"),
        "warnings": operation.get("warnings") or [],
        "steps": [
            {key: step.get(key) for key in ("phase", "label", "state", "detail", "elapsed_s")}
            for step in operation.get("steps") or []
            if isinstance(step, dict)
        ],
    }
