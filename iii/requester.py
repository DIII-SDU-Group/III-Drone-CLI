"""This CLI process as the requester of what it asks for (docs/flight-data.md "Requests").

``iii_drone_contracts.requester`` loaded by file (standard library only), so
the CLI names itself also where the Contracts package (pydantic) is not
importable. The Runtime API gets it in the ``X-III-Requester`` header; the
system daemon in each state-changing request (the daemon client adds it).
An MCP tool's CLI commands name the tool (``III_AGENT_TOOL`` and the
``III_REQUESTER_*`` variables the MCP server sets).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

NAME = "iii_drone_contracts.requester"


def _load() -> ModuleType | None:
    module = sys.modules.get(NAME)
    if module is not None:
        return module
    relative = Path("iii_drone_contracts") / "requester.py"
    candidates = [Path(entry or ".") / relative for entry in sys.path]
    try:
        spec = importlib.util.find_spec("iii_drone_contracts")
    except (ImportError, ValueError):  # silent: not installed; the paths stand in
        spec = None
    for location in (spec.submodule_search_locations or []) if spec is not None else []:
        candidates.append(Path(location) / "requester.py")
    candidates.append(Path(__file__).resolve().parents[3] / "src" / "III-Drone-Contracts" / relative)
    path = next((candidate for candidate in candidates if candidate.is_file()), None)
    if path is None:
        return None
    loaded = importlib.util.spec_from_file_location(NAME, path)
    if loaded is None or loaded.loader is None:
        return None
    module = importlib.util.module_from_spec(loaded)
    sys.modules[NAME] = module
    try:
        loaded.loader.exec_module(module)
    except Exception:  # silent: an unreadable module leaves the requests unattributed
        sys.modules.pop(NAME, None)
        return None
    return module


module = _load()


def this_process(kind: str | None = None, **fields: Any) -> dict | None:
    """This process as a requester (its kind from its command line and environment)."""
    if module is None:
        return None
    try:
        return module.for_process(kind, **fields)
    except Exception:  # silent: attribution never fails a command
        return None


def header(kind: str | None = None) -> dict[str, str]:
    """``{"X-III-Requester": <json>}`` for a Runtime API request ({} when unavailable)."""
    found = this_process(kind)
    if module is None or not found:
        return {}
    return {module.HEADER: module.encode(found)}


def record(action: str, outcome: str, *, arguments: dict | None = None, operation_id: str | None = None,
           error: str | None = None, timeout_sec: float = 1.0) -> None:
    """Name an action this CLI takes past the daemon (a ROS service call on the runtime
    host) to the local system daemon, which logs it and records it in the open flight.

    Never fails the command: no daemon here (a ground computer), an older
    daemon or a busy one are skipped.
    """
    try:
        from .system_client import DaemonClient

        client = DaemonClient()
        if not client.socket_path.exists():
            return
        client.record_request(action, outcome=outcome, arguments=arguments, operation_id=operation_id,
                              error=error, timeout_sec=timeout_sec)
    except Exception:  # silent: attribution never fails a command
        return
