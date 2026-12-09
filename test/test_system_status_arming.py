"""`iii system status`: boot-level entities and the arming authority."""

from iii import system

BASE = {
    "booted": True,
    "profile": "real",
    "managed_nodes": {"mission_executor": "active"},
    "processes": {},
    "services": {
        "micro_ros_agent": {"alive": True, "ready": True, "starts": 1, "exits": 0, "reason": "ready",
                            "scope": "boot", "restarts": 0},
        "arming_authority": {"alive": True, "ready": True, "starts": 2, "exits": 1, "reason": "ready",
                             "scope": "boot", "restarts": 1},
        "opti_track_pose_relay": {"alive": True, "ready": False, "starts": 1, "exits": 0, "scope": "boot",
                                  "restarts": 0,
                                  "reason": "waiting for topic(s): /opti_track/pose_relay/fresh; "
                                            "opti_track_pose_relay: not calibrated: no calibration file at "
                                            "/cal/calibration.yaml; pose stream: ok",
                                  "detail": "not calibrated: no calibration file at /cal/calibration.yaml; "
                                            "pose stream: ok"},
        "visualization_bridge": {"alive": False, "ready": False, "starts": 0, "exits": 0,
                                 "reason": "service process is not running", "scope": "start"},
    },
}


def test_status_lists_boot_entities_and_the_active_holds(capsys):
    arming = {
        "client_running": True,
        "detail": "registered with PX4",
        "authority": {
            "status_age_s": 0.4,
            "px4_registered": True,
            "px4_detail": "registered with PX4",
            "arming_denied": True,
            "holds": [{"owner": "system_daemon/px4_log_download", "reason": "PX4 log download running",
                       "expires_in_s": 8.2, "reported_to_px4": True}],
        },
    }
    system._print_status_result({**BASE, "arming": arming})
    out = capsys.readouterr().out
    boot = out.index("Boot entities")
    services = out.index("\nServices:")
    assert boot < out.index("arming_authority: ready (starts=2, exits=1, automatic restarts=1)") < services
    # The pose relay is a boot-level entity and says why it does not forward.
    assert boot < out.index("opti_track_pose_relay: starting (starts=1, exits=0)") < services
    assert "opti_track_pose_relay: not calibrated: no calibration file at /cal/calibration.yaml" in out
    # Not started with the stack stopped: stopped, never "dead".
    assert out.index("visualization_bridge: stopped") > services
    assert "dead" not in out
    assert "Arming authority:\n  registered with PX4" in out
    assert "holds (PX4 denies arming):" in out
    assert "system_daemon/px4_log_download: PX4 log download running - expires in 8.2 s" in out


def test_status_shows_a_ready_relays_own_status(capsys):
    relay = {"alive": True, "ready": True, "starts": 1, "exits": 0, "scope": "boot", "reason": "ready",
             "detail": "forwarding: ok"}
    system._print_status_result({**BASE, "services": {"opti_track_pose_relay": relay}})
    out = capsys.readouterr().out
    assert "opti_track_pose_relay: ready (starts=1, exits=0)\n    forwarding: ok" in out


def test_status_says_when_the_authority_is_not_registered_or_silent(capsys):
    arming = {"client_running": True, "detail": "not registered with PX4: waiting for PX4 on the DDS agent",
              "authority": {"status_age_s": 0.2, "px4_registered": False,
                            "px4_detail": "waiting for PX4 on the DDS agent", "holds": []}}
    system._print_status_result({**BASE, "arming": arming})
    out = capsys.readouterr().out
    assert "NOT registered with PX4 (waiting for PX4 on the DDS agent)" in out
    assert "holds: none" in out
    system._print_status_result({**BASE, "arming": {"client_running": True, "authority": None,
                                                     "detail": "no status from III's arming authority"}})
    assert "no status from III's arming authority" in capsys.readouterr().out
    # An older daemon: no arming object, nothing printed about it.
    system._print_status_result(BASE)
    assert "Arming authority" not in capsys.readouterr().out
