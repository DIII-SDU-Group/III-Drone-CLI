"""HTTP client for remote runtime-control commands served by iii-runtime-api."""

from __future__ import annotations

import json
import os
from typing import Any, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from . import host_resolution


class RuntimeApiError(RuntimeError):
    """Raised when the remote runtime API cannot serve a CLI request."""


class RuntimeApiClient:
    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float = 210.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    @classmethod
    def from_env(cls, *, endpoint: str | None = None) -> "RuntimeApiClient":
        if endpoint is not None:
            # "local": this computer's runtime; "stored": the aircraft this
            # ground computer stores (iii host set). Never a built-in name.
            if endpoint == "local":
                host = "localhost"
            elif endpoint == "stored":
                from .stored_host import _shared as stored_host

                resolution = stored_host.resolve()
                if not resolution["host"]:
                    raise RuntimeApiError(stored_host.describe(resolution))
                host = resolution["host"]
            else:
                raise RuntimeApiError("runtime endpoint is unsupported (local or stored)")
            port = os.environ.get("III_RUNTIME_API_PORT", "8765")
            base_url = f"http://{host}:{port}"
        else:
            base_url = os.environ.get("III_RUNTIME_API_URL")
        if not base_url:
            host = (
                os.environ.get("III_RUNTIME_API_HOST")
                or os.environ.get("III_SSH_HOST")
                or "localhost"
            )
            port = os.environ.get("III_RUNTIME_API_PORT", "8765")
            base_url = f"http://{host}:{port}"
        # A cold system start may consume the supervisor's 120-second external
        # service gate followed by its 60-second lifecycle discovery gate. The
        # client must not report failure while that bounded operation is still
        # progressing on the aircraft.
        timeout = float(os.environ.get("III_RUNTIME_API_CLI_TIMEOUT_SEC", "210"))
        try:
            # An unresolvable .local name uses its last known address.
            base_url = host_resolution.http_url(base_url)
        except host_resolution.HostResolutionError as exc:
            raise RuntimeApiError(str(exc)) from exc
        return cls(base_url=base_url, timeout_seconds=timeout)

    def command(
        self, command_id: str, parameters: dict[str, Any] | None = None, *, request_id: str | None = None
    ) -> dict[str, Any]:
        """Run a runtime command; a lifecycle command's operation id is ``request_id``."""
        return self._request(
            "POST",
            "/cli/commands",
            {
                "request_id": request_id or f"cli-{uuid4()}",
                "command_id": command_id,
                "client_label": "remote-cli",
                "parameters": parameters or {},
            },
        )

    def lifecycle_progress(
        self, operation_id: str | None = None, *, since: int = 0, wait_sec: float = 0.0
    ) -> dict[str, Any]:
        """The system daemon's lifecycle operation, step by step (a bounded long poll)."""
        query = [("since", str(int(since))), ("wait_sec", f"{float(wait_sec):g}")]
        if operation_id:
            query.append(("operation_id", operation_id))
        return self._request("GET", f"/cli/system/lifecycle?{urlencode(query)}")

    def identity(self) -> dict[str, Any]:
        """Return the remote runtime identity through its public endpoint."""

        return self._request("GET", "/identity")

    def vehicle_status(self) -> dict[str, Any]:
        """Return the read-only vehicle safety state."""

        return self._request("GET", "/cli/vehicle/status")

    def overviews(self) -> dict[str, Any]:
        """The stored powerline and pylon overviews (capture records, validity, reasons)."""

        return self._request("GET", "/cli/overviews")

    def flight_data_status(self) -> dict[str, Any]:
        """Return the system daemon's flight data state (open flight, PX4 log download, ...)."""

        return self._request("GET", "/cli/flight-data/status")

    def flight_data_px4_download(
        self, flights: list[str], *, px4_logs: list[dict[str, Any]] | None = None, list_logs: bool = False,
    ) -> dict[str, Any]:
        """Ask the system daemon to download these flights' PX4 logs still on PX4.

        ``px4_logs`` also names PX4 logs, also of no flight (selectors:
        ``{"kind": "latest" | "latest_flown"}``, ``{"kind": "id", "id": n}``,
        ``{"kind": "time", "time": ISO, "tolerance_seconds": s}``);
        ``list_logs`` only lists PX4's logs (``request['listed']``). The
        daemon's answer as-is: ``{"ok": true, "result": {"request": ...}}`` or
        ``{"ok": false, "code", "error"}`` (refused unless the aircraft is
        disarmed and landed, and for a download unless III's arming authority
        runs and is registered with PX4). ``flight_data_status()['px4_log']['request']`` follows it.
        """

        body: dict[str, Any] = {"flights": list(flights)}
        if px4_logs:
            body["px4_logs"] = list(px4_logs)
        if list_logs:
            body["list"] = True
        return self._request("POST", "/cli/flight-data/px4-download", body)

    def flight_data_cut(self, note: str | None = None) -> dict[str, Any]:
        """Cut the open flight (``iii flight-data cut``): ``{"ok": true, "result": {"closed", "opened"}}``
        or ``{"ok": false, "code", "error"}`` (refused while armed, in the air or during a mission)."""

        body: dict[str, Any] = {"note": note} if note else {}
        return self._request("POST", "/cli/flight-data/cut", body)

    def px4_parameter_baseline(self) -> dict[str, Any]:
        """Compare the flight controller's parameters with the profile's baseline."""

        return self._request("GET", "/cli/px4/parameter-baseline")

    def px4_parameters(self, names: Sequence[str] | None = None) -> dict[str, Any]:
        """Read the flight controller's parameters through the Pi; nothing is written.

        With names those parameters, otherwise every parameter PX4 lists.
        """

        query = f"?{urlencode([('name', name) for name in names])}" if names else ""
        return self._request("GET", f"/cli/px4/parameters{query}")

    def apply_px4_parameter_baseline(self) -> dict[str, Any]:
        """Write the baseline through the Pi and reboot the flight controller."""

        return self._request("POST", "/cli/px4/parameter-baseline/apply", {})

    def px4_reboot_state(self) -> dict[str, Any]:
        """Every reason the flight controller may not reboot now; nothing is sent."""

        return self._request("GET", "/cli/px4/reboot")

    def px4_reboot(self, *, force: bool = False) -> dict[str, Any]:
        """Reboot the flight controller through the Pi's PX4 link, unless refused."""

        return self._request("POST", "/cli/px4/reboot", {"force": bool(force)})

    def px4_reboot_status(self) -> dict[str, Any]:
        """The running or last flight controller reboot (``{"px4_reboot": ...}``)."""

        return self._request("GET", "/cli/px4/reboot/status")

    def log_tail(self, source_id: str, *, lines: int = 200) -> dict[str, Any]:
        query = urlencode({"lines": lines})
        return self._request("GET", f"/cli/logs/{quote(source_id)}/tail?{query}")

    def configuration_journal(
        self,
        *,
        expected_profile: str,
        session_id: str | None,
        after_sequence: int,
        limit: int = 250,
    ) -> dict[str, Any]:
        query = urlencode(
            {
                "expected_profile": expected_profile,
                "after_sequence": after_sequence,
                "limit": limit,
                **({"session_id": session_id} if session_id is not None else {}),
            }
        )
        return self._request("GET", f"/cli/configuration/journal?{query}")

    def configuration_state(self) -> dict[str, Any]:
        """Return the configuration mirror state."""

        return self._request("GET", "/cli/configuration/state")

    def configuration_snapshots(self) -> dict[str, Any]:
        """The running profile's parameter sets (``{"snapshots": [SnapshotSummary]}``)."""

        return self._request("GET", "/configuration/snapshots")

    def configuration_snapshot_download(self, snapshot_id: str) -> dict[str, Any]:
        """One of the running profile's sets; the runtime checks its SHA-256. Read-only."""

        return self._request(
            "GET", f"/configuration/snapshots/{quote(snapshot_id, safe='/')}/download"
        )

    def configuration_sync_defaults(self, body: dict[str, Any]) -> dict[str, Any]:
        """Write the living default set through the configuration server (``iii config sync``).

        ``{"accepted", "message", "overridable", "result"}``; see the Runtime
        API's ``POST /cli/configuration/sync-defaults``.
        """

        return self._request("POST", "/cli/configuration/sync-defaults", body)

    def arming_hold(
        self,
        *,
        hold: bool,
        name: str | None = None,
        reason: str | None = None,
        lease_s: float | None = None,
        owner: str | None = None,
    ) -> dict[str, Any]:
        """A lease hold at III's arming authority (``POST /cli/arming/hold``).

        ``hold`` with ``name``, ``reason`` and ``lease_s`` places one (or
        renews ``owner``); ``hold=False`` with ``owner`` releases it.
        ``{"authority", "held", "owner", "lease_s", "detail"}``; nothing is
        held when the authority is unreachable (III shut down).
        """

        body: dict[str, Any] = {"hold": bool(hold)}
        for key, value in (("name", name), ("reason", reason), ("lease_s", lease_s), ("owner", owner)):
            if value is not None:
                body[key] = value
        return self._request("POST", "/cli/arming/hold", body)

    def configuration_living_set(
        self, runtime_profile: str | None = None, reference: str | None = None
    ) -> dict[str, Any]:
        """A profile's living set from the runtime host's disk (``ConfigurationLivingSet``).

        Any profile, also while the system is stopped; read-only.
        """

        query = urlencode(
            {
                **({"runtime_profile": runtime_profile} if runtime_profile else {}),
                **({"reference": reference} if reference else {}),
            }
        )
        return self._request(
            "GET", "/cli/configuration/living-set" + (f"?{query}" if query else "")
        )

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if method != "GET":
            # Who asks (docs/flight-data.md "Requests"): the Runtime API logs it
            # with its decision and passes it on to the system daemon.
            headers.update(self._requester_header())
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                response_body = response.read().decode("utf-8")
        except HTTPError as exc:
            raise RuntimeApiError(self._http_error_message(exc)) from exc
        except URLError as exc:
            raise RuntimeApiError(
                f"Runtime API unavailable at {self.base_url}: {exc.reason}"
            ) from exc
        except OSError as exc:
            raise RuntimeApiError(
                f"Runtime API unavailable at {self.base_url}: {exc}"
            ) from exc

        if not response_body:
            return {}
        try:
            return json.loads(response_body)
        except json.JSONDecodeError as exc:
            raise RuntimeApiError(
                f"Runtime API returned invalid JSON from {self.base_url}{path}"
            ) from exc

    def _requester_header(self) -> dict[str, str]:
        cached = getattr(self, "_requester_cache", None)
        if cached is None:
            from . import requester

            cached = requester.header()
            self._requester_cache = cached
        return cached

    def _http_error_message(self, exc: HTTPError) -> str:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except Exception:
            payload = {}
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, str):
            return f"Runtime API request failed with HTTP {exc.code}: {detail}"
        return f"Runtime API request failed with HTTP {exc.code}"
