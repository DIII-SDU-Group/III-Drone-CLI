"""The gate that protects provisioning and deployment restarts."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from iii import vehicle_gate
from iii.runtime_api_client import RuntimeApiError
from iii.vehicle_gate import evaluate as real_evaluate

SAFE = {"armed": False, "in_air": False, "source_availability": "available", "freshness": "fresh"}


ETHERNET = {
    "client": "10.42.0.1",
    "route": "10.42.0.1 dev enx806d97376322 src 10.42.0.51 uid 1000 \\    cache",
    "dev": "enx806d97376322",
    "present": "1",
    "type": "1",
    "devtype": "",
    "device": "/sys/devices/platform/axi/1000120000.pcie/usb2/2-2/2-2.1/2-2.1:1.0",
    "driver": "ax88179_178a",
}
ONBOARD = {**ETHERNET, "route": "10.41.10.2 dev eth0 src 10.41.10.1", "dev": "eth0",
           "device": "/sys/devices/platform/axi/1f00100000.ethernet", "driver": "macb"}
WIFI = {
    "client": "192.168.1.20",
    "route": "192.168.1.20 dev wlan0 src 192.168.1.71 uid 1000",
    "dev": "wlan0",
    "present": "1",
    "type": "1",
    "wireless": "1",
    "devtype": "wlan",
    "device": "/sys/devices/platform/axi/mmc1:0001:1",
    "driver": "brcmfmac",
}
GADGET = {**ETHERNET, "route": "10.55.0.2 dev usb0 src 10.55.0.1", "dev": "usb0", "devtype": "gadget",
          "device": "/sys/devices/platform/soc/fe980000.usb/gadget.0", "driver": ""}
LOOPBACK = {"client": "127.0.0.1", "route": "local 127.0.0.1 dev lo src 127.0.0.1 uid 1000",
            "dev": "lo", "present": "1", "type": "772"}
UNREADABLE = {"client": "10.42.0.1", "route": "sh: 1: ip: not found", "dev": ""}


def _gate(monkeypatch, *, profile, vehicle=None, api_error=None, ssh_error=None, force=False,
          link=ETHERNET):
    monkeypatch.setattr(
        vehicle_gate,
        "query_pi",
        lambda target, **_kwargs: vehicle_gate.PiQuery(
            profile, None if profile is None else vehicle_gate.classify_link(link), ssh_error
        ),
    )

    class Client:
        def __init__(self, **_kwargs):
            pass

        def vehicle_status(self):
            if api_error is not None:
                raise RuntimeApiError(api_error)
            return vehicle

    monkeypatch.setattr(vehicle_gate, "RuntimeApiClient", Client)
    return real_evaluate("pi.local", "iii", force=force)


def test_an_unprovisioned_pi_and_the_virtual_hil_profile_pass(monkeypatch):
    assert _gate(monkeypatch, profile="").allowed
    assert _gate(monkeypatch, profile="hil").allowed


@pytest.mark.parametrize("profile", ["real", "opti_track"])
def test_aircraft_profiles_need_a_disarmed_landed_vehicle(monkeypatch, profile):
    assert _gate(monkeypatch, profile=profile, vehicle=SAFE).allowed
    armed = _gate(monkeypatch, profile=profile, vehicle={**SAFE, "armed": True})
    assert not armed.allowed and armed.reason == "vehicle is armed"
    flying = _gate(monkeypatch, profile=profile, vehicle={**SAFE, "in_air": True})
    assert not flying.allowed and flying.reason == "vehicle is in flight"


def test_force_overrides_only_an_unreadable_vehicle_state(monkeypatch):
    unreadable = {"api_error": "connection refused"}
    blocked = _gate(monkeypatch, profile="real", **unreadable)
    assert not blocked.allowed and "could not be read" in blocked.reason
    forced = _gate(monkeypatch, profile="real", force=True, **unreadable)
    assert forced.allowed and forced.forced

    stale = {**SAFE, "freshness": "stale"}
    assert not _gate(monkeypatch, profile="opti_track", vehicle=stale).allowed
    assert _gate(monkeypatch, profile="opti_track", vehicle=stale, force=True).forced

    for unsafe in ({**SAFE, "armed": True}, {**SAFE, "in_air": True}):
        assert not _gate(monkeypatch, profile="real", vehicle=unsafe, force=True).allowed


def test_an_unreachable_pi_blocks_unless_forced(monkeypatch):
    assert not _gate(monkeypatch, profile=None, ssh_error="timed out").allowed
    assert _gate(monkeypatch, profile=None, ssh_error="timed out", force=True).forced


@pytest.mark.parametrize("profile", ["real", "opti_track", "hil"])
def test_a_perched_aircraft_may_be_deployed_and_provisioned(monkeypatch, profile):
    # Hanging disarmed on the cable: PX4 reports it disarmed and landed, the
    # gripper reports CLOSED and Core reports it on the cable. Restarting the
    # gripper node is allowed (it adopts the board's state on start-up), so
    # only the disarmed-and-landed rule decides, with --force as before.
    perched = {**SAFE, "latest": {"armed": False, "in_air": False, "drone_location": "on_cable",
                                  "gripper_latched": True}}
    gate = _gate(monkeypatch, profile=profile, vehicle=perched)
    assert gate.allowed and not gate.forced
    assert not hasattr(vehicle_gate, "read_cable_hold") and not hasattr(vehicle_gate, "CABLE_HOLD")
    # An unreadable vehicle state is overridden by --force, whatever the gripper.
    assert _gate(monkeypatch, profile="real", api_error="connection refused", force=True).forced


def test_the_rejection_says_whether_force_applies():
    armed = vehicle_gate.rejection(
        "iii deploy dev",
        vehicle_gate.RestartGate(False, "real", "vehicle is armed"),
        target="iii@pi.local",
    )
    assert "--force does not override" in armed.findings[0].message
    unknown = vehicle_gate.rejection(
        "iii host provision",
        vehicle_gate.RestartGate(False, "real", "vehicle state unknown"),
        target="iii@pi.local",
    )
    assert "pass --force" in unknown.findings[0].message


def test_an_unresolved_name_is_gated_at_its_last_known_address(monkeypatch):
    from iii import host_resolution

    host_resolution.remember("pi.local", "192.168.10.71")
    monkeypatch.setattr(host_resolution, "_lookup", lambda host: [])
    seen = {}

    def profile(target, *, ssh_options=()):
        seen["ssh"] = (target, list(ssh_options))
        return vehicle_gate.PiQuery("real", vehicle_gate.classify_link(ETHERNET))

    class Client:
        def __init__(self, *, base_url, **_kwargs):
            seen.setdefault("api", []).append(base_url)

        def vehicle_status(self):
            return SAFE

        def flight_data_status(self):
            return {}

    monkeypatch.setattr(vehicle_gate, "query_pi", profile)
    monkeypatch.setattr(vehicle_gate, "RuntimeApiClient", Client)
    assert real_evaluate("pi.local", "iii").allowed
    assert seen["ssh"] == (
        "iii@pi.local",
        ["-o", "HostName=192.168.10.71", "-o", "HostKeyAlias=pi.local"],
    )
    assert seen["api"][0] == "http://192.168.10.71:8765"


def test_the_link_is_classified_from_the_pis_own_facts():
    usb = vehicle_gate.classify_link(ETHERNET)
    assert (usb.kind, usb.interface, usb.wired) == ("ethernet", "enx806d97376322", True)
    assert usb.detail == "USB Ethernet adapter, driver ax88179_178a"
    assert usb.route == "10.42.0.1 dev enx806d97376322 src 10.42.0.51 uid 1000 cache"
    assert vehicle_gate.classify_link(ONBOARD).detail == "Ethernet, driver macb"
    assert vehicle_gate.classify_link(GADGET).kind == "usb-gadget"
    assert vehicle_gate.classify_link(LOOPBACK).kind == "loopback"
    # The Pi's own address routes over lo: the CLI on the Pi itself.
    own = {"client": "10.42.0.15", "route": "local 10.42.0.15 dev lo src 10.42.0.15", "dev": "lo",
           "present": "1", "type": "772"}
    assert vehicle_gate.classify_link(own).wired
    wifi = vehicle_gate.classify_link(WIFI)
    assert (wifi.kind, wifi.wired, wifi.describe()) == ("wireless", False, "wlan0 (Wi-Fi)")
    # A wl* name is wireless even without the sysfs marker.
    assert vehicle_gate.classify_link({**ETHERNET, "dev": "wlx00c0ca", "device": ""}).kind == "wireless"
    assert vehicle_gate.classify_link({**ETHERNET, "dev": "wwan0", "type": "65534"}).kind == "wireless"
    tunnel = vehicle_gate.classify_link({**ETHERNET, "dev": "tailscale0", "type": "65534", "device": ""})
    assert tunnel.kind == "virtual" and not tunnel.wired
    bridge = vehicle_gate.classify_link({**ETHERNET, "dev": "br0", "devtype": "bridge", "device": ""})
    assert bridge.kind == "virtual" and not bridge.wired
    for facts in (UNREADABLE, {**ETHERNET, "client": ""}, {**ETHERNET, "present": ""}):
        unknown = vehicle_gate.classify_link(facts)
        assert unknown.kind == "unknown" and not unknown.wired


def test_the_pi_query_is_one_ssh_round_trip(monkeypatch):
    calls = []
    output = "profile=real\n" + "".join(f"{key}={value}\n" for key, value in ETHERNET.items())

    def run(command, **_kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    monkeypatch.setattr(vehicle_gate.subprocess, "run", run)
    query = vehicle_gate.query_pi("iii@pi.local", ssh_options=("-o", "HostName=10.42.0.15"))
    assert len(calls) == 1 and calls[0][-1] == vehicle_gate.PI_QUERY
    assert "SSH_CONNECTION" in calls[0][-1] and "ip -o route get" in calls[0][-1]
    assert query.profile == "real" and query.link.interface == "enx806d97376322"

    monkeypatch.setattr(
        vehicle_gate.subprocess, "run",
        lambda command, **_kwargs: SimpleNamespace(returncode=0, stdout="profile=\nclient=10.0.0.1\n", stderr=""),
    )
    unprovisioned = vehicle_gate.query_pi("iii@pi.local")
    assert unprovisioned.profile == "" and unprovisioned.link.kind == "unknown"


@pytest.mark.parametrize("profile", ["real", "opti_track"])
def test_aircraft_profiles_need_an_ethernet_session(monkeypatch, profile):
    for link in (ETHERNET, ONBOARD, GADGET, LOOPBACK):
        gate = _gate(monkeypatch, profile=profile, vehicle=SAFE, link=link)
        assert gate.allowed and not gate.forced and gate.ethernet_required
    wifi = _gate(monkeypatch, profile=profile, vehicle=SAFE, link=WIFI)
    assert not wifi.allowed
    assert wifi.reason == "the session to the Pi runs over wlan0 (Wi-Fi), not Ethernet"
    assert wifi.as_dict()["link"]["kind"] == "wireless"
    assert wifi.as_dict()["link"]["ethernet"] is False

    unreadable = _gate(monkeypatch, profile=profile, vehicle=SAFE, link=UNREADABLE)
    assert not unreadable.allowed and "not known to run over Ethernet" in unreadable.reason
    assert _gate(monkeypatch, profile=profile, vehicle=SAFE, link=UNREADABLE, force=True).forced


def test_force_over_wifi_is_allowed_with_a_warning(monkeypatch):
    gate = _gate(monkeypatch, profile="real", vehicle=SAFE, link=WIFI, force=True)
    assert gate.allowed and gate.forced
    assert gate.problems == ("the session to the Pi runs over wlan0 (Wi-Fi), not Ethernet",)
    findings = {finding.code: finding for finding in vehicle_gate.gate_findings(gate)}
    assert findings[vehicle_gate.GATE_FORCED].severity == "warning"
    assert "wlan0 (Wi-Fi)" in findings[vehicle_gate.GATE_FORCED].message
    assert findings[vehicle_gate.GATE_LINK].message == "session to the Pi: wlan0 (Wi-Fi), not Ethernet"
    # The JSON form gives the same findings.
    assert vehicle_gate.gate_findings(gate.as_dict()) == vehicle_gate.gate_findings(gate)


def test_force_never_overrides_an_armed_aircraft_over_any_link(monkeypatch):
    for link in (ETHERNET, WIFI, UNREADABLE):
        for unsafe, reason in (({**SAFE, "armed": True}, "vehicle is armed"),
                               ({**SAFE, "in_air": True}, "vehicle is in flight")):
            gate = _gate(monkeypatch, profile="real", vehicle=unsafe, link=link, force=True)
            assert not gate.allowed and not gate.forced and gate.reason == reason
            result = vehicle_gate.rejection("iii deploy dev", gate, target="iii@pi.local")
            assert "--force does not override" in result.findings[0].message


def test_wifi_and_an_unreadable_vehicle_are_both_named(monkeypatch):
    gate = _gate(monkeypatch, profile="opti_track", api_error="connection refused", link=WIFI)
    assert not gate.allowed and len(gate.problems) == 2
    result = vehicle_gate.rejection("iii host provision", gate, target="iii@pi.local")
    assert result.summary.startswith("The session to the Pi does not run over Ethernet and")
    messages = [finding.message for finding in result.findings]
    assert "wlan0 (Wi-Fi), not Ethernet" in messages[0] and "pass --force" in messages[0]
    assert "could not be read" in messages[1]
    assert result.to_dict()["payload"]["link"]["interface"] == "wlan0"
    forced = _gate(monkeypatch, profile="opti_track", api_error="connection refused", link=WIFI, force=True)
    assert forced.allowed and forced.forced and len(forced.problems) == 2


def test_a_wifi_refusal_names_the_interface_and_the_remedy(monkeypatch):
    gate = _gate(monkeypatch, profile="real", vehicle=SAFE, link=WIFI)
    result = vehicle_gate.rejection("iii deploy dev", gate, target="iii@pi.local")
    assert result.summary.startswith("The session to the Pi does not run over Ethernet")
    assert result.findings[0].code == vehicle_gate.GATE_REJECTED
    assert "wlan0 (Wi-Fi)" in result.findings[0].message
    assert "--force" in result.findings[0].message


@pytest.mark.parametrize("profile", ["", "hil"])
def test_virtual_and_unprovisioned_pis_are_exempt_from_the_ethernet_rule(monkeypatch, profile):
    for link in (WIFI, UNREADABLE):
        gate = _gate(monkeypatch, profile=profile, link=link)
        assert gate.allowed and not gate.forced and not gate.ethernet_required
        assert gate.as_dict()["link"]["ethernet"] is False


def test_an_unknown_profile_also_needs_ethernet(monkeypatch):
    gate = _gate(monkeypatch, profile="lab2", link=WIFI)
    assert not gate.allowed and gate.ethernet_required and len(gate.problems) == 2
