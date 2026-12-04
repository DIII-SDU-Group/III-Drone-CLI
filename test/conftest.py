import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_ROOT = PACKAGE_ROOT.parents[1] / "src/III-Drone-Contracts"

for package_path in (PACKAGE_ROOT, CONTRACTS_ROOT):
    if str(package_path) not in sys.path:
        sys.path.insert(0, str(package_path))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _vehicle_gate_allows(monkeypatch):
    """Unit tests have no Pi; tests of the gate itself replace this."""

    from iii import vehicle_gate

    monkeypatch.setattr(
        vehicle_gate,
        "evaluate",
        lambda *args, **kwargs: vehicle_gate.RestartGate(True, "hil", "test gate"),
    )


@pytest.fixture(autouse=True)
def _no_local_daemon_for_the_cable_hold(monkeypatch, tmp_path):
    """Unit tests have no Pi daemon: the cable hold check finds none running.
    Tests of the check itself pass their own daemon client."""

    from types import SimpleNamespace

    from iii import cable_hold_check

    monkeypatch.setattr(
        cable_hold_check,
        "_daemon_client",
        lambda: SimpleNamespace(socket_path=tmp_path / "no-system-daemon.sock"),
    )


@pytest.fixture(autouse=True)
def _host_names_resolve(monkeypatch, tmp_path):
    """Unit tests have no mDNS: .local names resolve, the record stays private."""

    from iii import host_resolution

    host_resolution.reset()
    monkeypatch.setenv("III_HOST_ADDRESS_RECORD", str(tmp_path / "host-addresses.json"))
    monkeypatch.setattr(host_resolution, "_lookup", lambda host: ["192.0.2.10"])
    monkeypatch.setattr(host_resolution, "_sleep", lambda seconds: None)
    yield
    host_resolution.reset()


@pytest.fixture(autouse=True)
def _private_ground_control_pin(monkeypatch, tmp_path):
    """Never read or update the real ~/.config/iii-ground-control.env."""

    monkeypatch.setenv("III_GC_ENV_FILE", str(tmp_path / "no-ground-control.env"))
