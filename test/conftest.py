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
def _pi_boots(monkeypatch):
    """Unit tests have no Pi: provisioning reads no boot state; tests of the wait replace this."""

    from iii import host

    monkeypatch.setattr(host, "_boot_wait", lambda *args, **kwargs: (None, False))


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


@pytest.fixture(autouse=True)
def _private_stored_host(monkeypatch, tmp_path):
    """Never read or write the real ~/.config/iii/host.json (iii host set)."""

    from iii import stored_host

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setattr(stored_host, "_default_config_home", lambda: tmp_path / "home-config")


@pytest.fixture(autouse=True)
def _no_gui_restart(monkeypatch):
    """Never restart this computer's running ground-control GUI from a test."""

    from iii import host

    monkeypatch.setattr(host, "_restart_gui_for_host", lambda environment, stream: ("not_running", ""))
