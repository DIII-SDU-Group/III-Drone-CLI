"""``iii flight-data list|pull|clear``: everything a flight leaves, at once.

The runtime host's flight data tree (see ``flight_data``) holds three kinds
per profile: rosbags (``iii rosbag``), staged PX4 logs (``iii px4 log``) and
session logs (``iii logs``). These commands handle all three together:
``list`` counts what is on the host and what is not here yet, ``pull``
mirrors all of it (``--latest``: the newest flight's recordings, its PX4 log
and the session that flew it), and ``clear`` deletes it on the host after one
confirmation that names everything not on this computer yet.
"""

from __future__ import annotations

import argparse
from datetime import timedelta
import sys
from typing import Any, Sequence

from . import flight_data, px4_log, rosbag_files, session_logs
from .result import CommandResult, Finding, NextAction, Outcome

_SEVERITY = [Outcome.SUCCESS, Outcome.WARNING, Outcome.PARTIAL, Outcome.FAILED]


def _host(args: argparse.Namespace) -> str:
    return rosbag_files._host(args)


def _parts(args: argparse.Namespace, **extra: Any) -> tuple[argparse.Namespace, argparse.Namespace, argparse.Namespace]:
    """Arguments for the rosbag, PX4 log and session log commands."""
    common = dict(dest=getattr(args, "dest", None), _iii_environment=getattr(args, "_iii_environment", None),
                  _iii_progress_stream=getattr(args, "_iii_progress_stream", None),
                  since=getattr(args, "since", None), repull=getattr(args, "repull", False), latest=False)
    common.update(extra)
    bags = argparse.Namespace(**common, runtime_host=_host(args), segment=None, name=None, before=getattr(args, "before", None),
                              rosbag_action=getattr(args, "flight_data_action", "list"))
    logs = argparse.Namespace(**common, host=_host(args), user="iii", name=None, px4_log_command="pull")
    sessions = argparse.Namespace(**common, runtime_host=_host(args), name=None, before=getattr(args, "before", None),
                                  logs_action="clear")
    return bags, logs, sessions


def _result(outcome: Outcome, code: str, summary: str, *, action: str, args: argparse.Namespace,
            display: str = "", findings: Sequence[Finding] = (), next_actions: Sequence[NextAction] = (),
            payload: dict[str, Any] | None = None, terminal: str = "Nothing was changed.") -> CommandResult:
    return CommandResult(
        command=f"iii flight-data {action}", outcome=outcome, summary=summary, code=code,
        target=_host(args) if rosbag_files._remote(args) else None, findings=tuple(findings),
        next_actions=tuple(next_actions), terminal_reason=None if next_actions else terminal,
        payload_schema="iii.flight-data/v1", payload={"display": display, **(payload or {})},
    )


def _unavailable(action: str, args: argparse.Namespace, exc: Exception) -> CommandResult:
    return _result(Outcome.FAILED, "III_FLIGHT_DATA_HOST_UNAVAILABLE",
                   f"The flight data on {_host(args)} could not be read.", action=action, args=args,
                   findings=(Finding("III_FLIGHT_DATA_HOST_UNAVAILABLE", str(exc)),),
                   next_actions=(NextAction(("iii", "host", "inspect", "--host", _host(args)),
                                            "Check the host is reachable."),))


def _read_all(args: argparse.Namespace):
    bags_args, logs_args, sessions_args = _parts(args)
    recordings, now = rosbag_files.read_recordings(bags_args)
    staged = [log for log in px4_log.read_staged(logs_args) if not log.staging]
    sessions, _ = session_logs.read_sessions(sessions_args)
    return recordings, staged, sessions, now


def _latest_flight(recordings, staged, sessions):
    """The newest flight's recordings, its PX4 log and its session."""
    flight = rosbag_files.latest_flight(recordings)
    if not flight:
        return [], None, None
    profile = flight[0].profile
    start = min((r.started for r in flight if r.started), default=None)
    log = None
    if start is not None:
        # PX4 logs from arming, a little before the recorder's takeoff.
        candidates = [l for l in staged if l.profile == profile and l.when and l.when <= start + timedelta(seconds=60)]
        log = candidates[-1] if candidates else None
    session = session_logs.session_of_flight([s for s in sessions if s.profile == profile], flight[-1].flight or "")
    return flight, log, session


def list_all(args: argparse.Namespace) -> CommandResult:
    try:
        recordings, staged, sessions, now = _read_all(args)
    except (rosbag_files.HostError, px4_log.PiError, session_logs.HostError) as exc:
        return _unavailable("list", args, exc)
    root = flight_data.local_root(args) if rosbag_files._remote(args) else None
    rows = [["PROFILE", "KIND", "ON THE HOST", "NOT HERE YET" if root is not None else ""]]
    missing_total = 0
    profiles = sorted({r.profile for r in recordings} | {l.profile for l in staged} | {s.profile for s in sessions})
    for profile in profiles:
        kinds = [
            ("rosbags", [r for r in recordings if r.profile == profile and r.finished],
             lambda r: rosbag_files.local_copy(r, root)),
            ("px4-logs", [l for l in staged if l.profile == profile], lambda l: px4_log._here(l, root)),
            ("logs", [s for s in sessions if s.profile == profile], lambda s: session_logs.local_copy(s, root)),
        ]
        for kind, items, here in kinds:
            if not items:
                continue
            missing = [item for item in items if here(item) is None] if root is not None else []
            missing_total += len(missing)
            rows.append([profile, kind, f"{len(items)} ({session_logs._size(sum(i.size for i in items))})",
                         f"{len(missing)} ({session_logs._size(sum(i.size for i in missing))})" if root is not None else ""])
    lines = session_logs._table(rows) if len(rows) > 1 else ["No flight data on the host."]
    flight, log, session = _latest_flight(recordings, staged, sessions)
    if flight:
        lines += ["", f"Newest flight: {flight[-1].flight or flight[-1].leaf} ({flight[0].profile}): "
                      f"{len(flight)} recording{'s' if len(flight) != 1 else ''} "
                      f"({', '.join(r.segment for r in flight)}), PX4 log {log.name if log else 'not staged'}, "
                      f"session {session.leaf if session else 'unknown'}."]
    actions = []
    if missing_total:
        actions.append(NextAction(("iii", "flight-data", "pull"), "Pull everything not on this computer yet."))
    summary = (f"Flight data on {rosbag_files._where(args)}: {len([r for r in recordings if r.finished])} recordings, "
               f"{len(staged)} PX4 logs, {len(sessions)} sessions"
               + (f"; {missing_total} not here yet." if root is not None else "."))
    return _result(Outcome.SUCCESS, "III_FLIGHT_DATA_LIST", summary, action="list", args=args,
                   display="\n".join(lines), next_actions=actions)


def pull(args: argparse.Namespace) -> CommandResult:
    if not rosbag_files._remote(args):
        return _result(Outcome.USAGE_ERROR, "III_FLIGHT_DATA_PULL_LOCAL",
                       "Pull flight data from the ground computer; on the runtime host it is already here.",
                       action="pull", args=args,
                       next_actions=(NextAction(("iii", "flight-data", "list"), "See the flight data on this host."),))
    bags_args, logs_args, sessions_args = _parts(args)
    notes: list[Finding] = []
    if args.latest:
        try:
            recordings, staged, sessions, _ = _read_all(args)
        except (rosbag_files.HostError, px4_log.PiError, session_logs.HostError) as exc:
            return _unavailable("pull", args, exc)
        flight, log, session = _latest_flight(recordings, staged, sessions)
        if not flight:
            return _result(Outcome.REJECTED, "III_FLIGHT_DATA_NO_FLIGHT", "No recorded flight on the host.",
                           action="pull", args=args,
                           next_actions=(NextAction(("iii", "flight-data", "list"), "See the flight data."),))
        bags_args.name = [r.id for r in flight]
        logs_args.name = [log.path] if log else []
        sessions_args.name = [session.id] if session else []
        for missing, what in ((log, "no staged PX4 log matches the flight"), (session, "no session log matches the flight")):
            if missing is None:
                notes.append(Finding("III_FLIGHT_DATA_INCOMPLETE", what, severity="warning"))
    results = [rosbag_files.pull(bags_args)]
    results.append(px4_log.pull_logs(logs_args) if logs_args.name != [] else None)
    results.append(session_logs.pull(sessions_args) if sessions_args.name != [] else None)
    done = [r for r in results if r is not None]
    worst = max((r.outcome for r in done), key=lambda o: _SEVERITY.index(o) if o in _SEVERITY else len(_SEVERITY))
    if notes and worst is Outcome.SUCCESS:
        worst = Outcome.WARNING
    lines = [f"{kind}: {r.summary}" for kind, r in zip(("Rosbags", "PX4 logs", "Session logs"), results) if r is not None]
    findings = notes + [f for r in done for f in r.findings]
    code = "III_FLIGHT_DATA_PULLED" if worst in (Outcome.SUCCESS, Outcome.WARNING) else "III_FLIGHT_DATA_PULL_FAILED"
    summary = ("Pulled the newest flight" if args.latest else "Pulled the flight data") + \
        f" from {_host(args)} into {flight_data.shown(flight_data.local_root(args))}." \
        if flight_data.local_root(args) else f"Pulled flight data from {_host(args)}."
    return _result(worst, code, summary, action="pull", args=args, display="\n".join(lines), findings=findings,
                   next_actions=(NextAction(("iii", "flight-data", "pull"), "Retry."),)
                   if worst in (Outcome.PARTIAL, Outcome.FAILED) else (),
                   terminal="The flight data is on this computer; the host keeps its copies.",
                   payload={"parts": [r.payload for r in done]})


# ---------------------------------------------------------------- clear


def plan_clear(args: argparse.Namespace) -> dict[str, Any]:
    stream = getattr(args, "_iii_progress_stream", None) or sys.stderr
    try:
        recordings, staged, sessions, now = _read_all(args)
    except (rosbag_files.HostError, px4_log.PiError, session_logs.HostError) as exc:
        raise RuntimeError(str(exc)) from None
    bags_args, logs_args, sessions_args = _parts(args)
    bags, bag_notes = rosbag_files._doomed(bags_args, recordings, now)
    logs = [l for l in staged if (not args.since or (l.when and l.when >= px4_log._since(args.since)))
            and (not args.before or (l.when and l.when < px4_log._since(args.before)))]
    doomed_sessions, session_notes = session_logs._doomed(sessions_args, sessions, now)
    for note in bag_notes + session_notes:
        print(f"Note: {note}.", file=stream)
    if not (bags or logs or doomed_sessions):
        raise RuntimeError("no flight data to delete")
    root = flight_data.local_root(args) if rosbag_files._remote(args) else None
    unpulled = (
        [r.id for r in bags if root is None or rosbag_files.local_copy(r, root) is None]
        + [l.path for l in logs if root is None or px4_log._here(l, root) is None]
        + [s.id for s in doomed_sessions if root is None or session_logs.local_copy(s, root) is None]
    )
    size = sum(r.size for r in bags) + sum(l.size for l in logs) + sum(s.size for s in doomed_sessions)
    lines = [f"To delete on {rosbag_files._where(args)} ({session_logs._size(size)}): "
             f"{len(bags)} recordings, {len(logs)} PX4 logs, {len(doomed_sessions)} sessions."]
    if root is None:
        lines.append("WARNING: this cannot tell what was pulled; run it from the ground computer to check. "
                     "Deleted flight data cannot be recovered.")
    elif unpulled:
        lines.append(f"WARNING: {len(unpulled)} of them are NOT on this computer and will be lost for good:")
        lines += [f"  {item}" for item in unpulled[:20]] + ([f"  ... and {len(unpulled) - 20} more"] if len(unpulled) > 20 else [])
        lines.append("Pull first with 'iii flight-data pull' to keep them.")
    else:
        lines.append(f"Every one of them is in {flight_data.shown(root)}.")
    print("\n".join(lines), file=stream, flush=True)
    return {"schema": "iii.flight-data-deletion/v1", "host": rosbag_files._where(args),
            "recordings": [r.id for r in bags], "px4_logs": [l.path for l in logs],
            "sessions": [s.id for s in doomed_sessions], "unpulled": unpulled if root is not None else None,
            "size": size}


def clear(args: argparse.Namespace) -> CommandResult:
    plan = dict(args._iii_retained_plan["preflight"])
    bags_args, logs_args, sessions_args = _parts(args)
    findings: list[Finding] = []
    deleted = {"recordings": [], "px4_logs": [], "sessions": []}
    try:
        if plan["recordings"]:
            outcome = rosbag_files.delete_on_host(bags_args, plan["recordings"])
            deleted["recordings"] = list(outcome.get("deleted", []))
            findings += [Finding("III_FLIGHT_DATA_KEPT", f"{i}: {why}", severity="warning")
                         for i, why in outcome.get("refused", [])]
        if plan["px4_logs"]:
            deleted["px4_logs"] = px4_log.delete_staged(logs_args, plan["px4_logs"])
        if plan["sessions"]:
            outcome = session_logs.delete_on_host(sessions_args, plan["sessions"])
            deleted["sessions"] = list(outcome.get("deleted", []))
            findings += [Finding("III_FLIGHT_DATA_KEPT", f"{i}: {why}", severity="warning")
                         for i, why in outcome.get("refused", [])]
    except (rosbag_files.HostError, px4_log.PiError, session_logs.HostError) as exc:
        findings.append(Finding("III_FLIGHT_DATA_DELETE_FAILED", str(exc)))
    count = sum(len(v) for v in deleted.values())
    failed = any(f.code == "III_FLIGHT_DATA_DELETE_FAILED" for f in findings)
    outcome = Outcome.FAILED if failed and not count else Outcome.PARTIAL if (failed or findings) else Outcome.SUCCESS
    summary = (f"Deleted {len(deleted['recordings'])} recordings, {len(deleted['px4_logs'])} PX4 logs and "
               f"{len(deleted['sessions'])} sessions on {rosbag_files._where(args)}.")
    return _result(outcome, "III_FLIGHT_DATA_CLEARED" if outcome is Outcome.SUCCESS else "III_FLIGHT_DATA_CLEAR_INCOMPLETE",
                   summary, action="clear", args=args, findings=findings,
                   terminal="The deleted flight data is gone from the host.", payload={"deleted": deleted})


def initialize(parser: argparse.ArgumentParser) -> None:
    subparsers = parser.add_subparsers(dest="flight_data_action", required=True)

    # --host and --runtime-target come from the runtime routing options.
    def common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--dest", default=None, help="the flight data mirror (default: flight-data/ in the workspace)")

    list_parser = subparsers.add_parser("list", help="rosbags, PX4 logs and session logs on the host, per profile, "
                                                     "and what is not here yet")
    list_parser.set_defaults(func=list_all, _iii_mutating=False)
    common(list_parser)

    pull_parser = subparsers.add_parser("pull", help="mirror the host's flight data here (rosbags, PX4 logs, sessions)")
    pull_parser.set_defaults(func=pull, _iii_mutating=False)
    pull_parser.add_argument("--latest", action="store_true",
                             help="only the newest flight: its recordings, its PX4 log and its session")
    pull_parser.add_argument("--since", help="only data from this UTC date or time on (YYYY-MM-DD)")
    pull_parser.add_argument("--repull", action="store_true", help="copy again even if already here")
    common(pull_parser)

    clear_parser = subparsers.add_parser("clear", help="delete the host's flight data (or a date range), after one "
                                                       "confirmation that names everything not here yet")
    clear_parser.set_defaults(func=clear, _iii_mutating=True, _iii_plan_provider=plan_clear)
    clear_parser.add_argument("--since", help="only data from this UTC date or time on (YYYY-MM-DD)")
    clear_parser.add_argument("--before", help="only data from before this UTC date or time (YYYY-MM-DD)")
    common(clear_parser)
