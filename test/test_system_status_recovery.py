"""`iii system status`: entities in automatic recovery and services that keep failing."""

from iii import system

BASE = {
    "booted": True,
    "profile": "real",
    "managed_nodes": {"cable_camera": "inactive", "tf": "inactive", "mission_executor": "active"},
    "processes": {},
    "services": {},
}


def test_status_shows_each_entity_in_automatic_recovery_with_its_reason(capsys):
    recovery = {
        "cable_camera": {
            "state": "pending", "attempt": 1, "max_attempts": 5, "next_attempt": 2, "next_attempt_in_s": 3.6,
            "reason": "topic /sensor/cable_camera/image_raw silent 3.4 s (limit 2 s), pid 9 alive",
            "last_result": "attempt 1 failed: its activation failed (its log has the cause)",
        },
        "tf": {
            "state": "failed", "attempt": 5, "max_attempts": 5, "reason": "process killed by SIGKILL",
            "last_result": "attempt 5 failed: its process did not come back",
        },
        "mission_executor": {"state": "ok", "attempt": 1, "max_attempts": 5, "recovered_s_ago": 12.0,
                             "reason": "process exited with rc 1"},
    }
    system._print_status_result({**BASE, "recovery": recovery})
    out = capsys.readouterr().out

    assert "Recovery (entities that went down on their own" in out
    assert "  cable_camera: RECOVERING - attempt 2 of 5 in 3.6 s" in out
    assert "    why: topic /sensor/cable_camera/image_raw silent 3.4 s (limit 2 s), pid 9 alive" in out
    assert "    last: attempt 1 failed: its activation failed" in out
    assert "  tf: FAILED - attempt 5 of 5" in out
    assert "    restart it with: iii system restart --select-nodes tf" in out
    assert "  mission_executor: recovered 12 s ago by attempt 1" in out


def test_status_without_recovery_has_no_recovery_section(capsys):
    system._print_status_result(BASE)
    assert "Recovery" not in capsys.readouterr().out


def test_status_shows_a_service_that_gave_up_or_keeps_failing(capsys):
    services = {
        "opti_track_pose_relay": {"alive": False, "ready": False, "starts": 6, "exits": 6, "scope": "start",
                                  "state": "exited", "state_detail": "exited with return code 1", "restarts": 5,
                                  "gave_up": True, "max_restarts": 5, "last_failure": "exited with return code 1"},
        "arming_authority": {"alive": True, "ready": True, "starts": 7, "exits": 6, "scope": "boot",
                             "state": "ready", "restarts": 6, "escalated": True, "consecutive_restarts": 6,
                             "last_failure": "exited with return code 2"},
    }
    system._print_status_result({**BASE, "services": services})
    out = capsys.readouterr().out
    assert ("GAVE UP after 5 automatic restarts in a row (last: exited with return code 1); start it with: "
            "iii system service start opti_track_pose_relay") in out
    assert "ERROR: 6 automatic restarts in a row (last: exited with return code 2); it keeps restarting" in out
