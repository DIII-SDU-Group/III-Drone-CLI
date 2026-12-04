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
