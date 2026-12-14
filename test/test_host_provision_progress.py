import io
import stat

from iii import host


class _Stream(io.StringIO):
    def isatty(self):
        return False


def test_provision_shows_tasks_changes_and_failures_as_they_happen(tmp_path):
    playbook = tmp_path / "ansible-playbook"
    playbook.write_text(
        "#!/bin/sh\n"
        "echo 'PLAY [Converge the aircraft] ***'\n"
        "echo 'TASK [apt_baseline : Update apt] ***'\n"
        "echo 'changed: [iii.local]'\n"
        "echo 'TASK [runtime_control_plane : Render runtime.env] ***'\n"
        "echo 'ok: [iii.local]'\n"
        "echo 'TASK [runtime_control_plane : Restart the daemon] ***'\n"
        "echo 'fatal: [iii.local]: FAILED! => {\"msg\": \"unit not found\"}'\n"
        "exit 2\n"
    )
    playbook.chmod(playbook.stat().st_mode | stat.S_IEXEC)
    stream = _Stream()
    result = host._run_ansible([str(playbook)], environment={}, stream=stream)
    shown = stream.getvalue()
    assert result["returncode"] == 2 and "unit not found" in result["stdout"]
    assert "Play: Converge the aircraft" in shown
    assert "changed: apt_baseline : Update apt" in shown
    assert "FAILED: runtime_control_plane : Restart the daemon" in shown
    assert "Provisioning stopped after" in shown and "3 tasks, 1 changed, 1 failed" in shown


def test_the_summary_names_the_slowest_tasks_and_adds_up_repeated_ones():
    durations: dict[str, float] = {}
    for task, since, now in (
        ("apt_baseline : Refresh Ubuntu and ROS package indexes", 0.0, 42.0),
        ("identity : Create hardware-access groups", 42.0, 42.4),
        ("runtime_control_plane : Restart the system daemon and the Runtime API", 42.4, 50.4),
        ("network_baseline : Install the direct PX4 Ethernet link", 50.4, 52.4),
        ("network_baseline : Install the direct PX4 Ethernet link", 60.0, 61.5),
    ):
        host._record_task_duration(durations, {"task": task, "since": since, "tasks": 1}, now)
    # Nothing is recorded before the first task starts.
    host._record_task_duration(durations, {"task": "starting", "since": 0.0, "tasks": 0}, 99.0)
    assert "starting" not in durations
    assert host._slowest_tasks(durations) == (
        "apt_baseline : Refresh Ubuntu and ROS package indexes 42 s; "
        "runtime_control_plane : Restart the system daemon and the Runtime API 8 s; "
        "network_baseline : Install the direct PX4 Ethernet link 4 s"
    )
    # Sub-second tasks are not worth naming.
    assert host._slowest_tasks({"identity : Create hardware-access groups": 0.4}) == ""
