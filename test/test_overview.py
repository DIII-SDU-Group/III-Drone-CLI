from argparse import Namespace
from datetime import datetime, timezone

import iii.overview as overview
from iii.result import Outcome
from iii.runtime_api_client import RuntimeApiError

NOW = datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc)


class FakeClient:
    def __init__(self, overviews=None, responses=None):
        self._overviews = overviews or {}
        self.responses = responses or {}
        self.calls = []

    def overviews(self):
        if isinstance(self._overviews, Exception):
            raise self._overviews
        return self._overviews

    def command(self, command_id, parameters):
        self.calls.append((command_id, parameters))
        return self.responses.get(command_id, {"accepted": True, "result": {}})


def _capture(captured_at, fix="RTK fixed"):
    return {"captured_at": captured_at, "profile": "real", "gnss_fix": fix, "gnss_eph_m": 0.014, "gnss_epv_m": 0.021, "flight_id": "2026-12-04T09-58-01Z"}


def _body(powerline_at="2026-12-04T22:00:00+00:00", pylon_at=("2026-12-04T22:10:00+00:00", "2026-12-04T22:20:00+00:00")):
    return {
        "powerline": {"valid": True, "capture": _capture(powerline_at), "degraded_reason": None},
        "pylons": {"valid": True, "pylon_count": 2, "pylon_ids": [1, 2], "captures": [_capture(at) for at in pylon_at]},
        "capture_max_age_s": 43200.0,
        "mission_overview_rejections": [],
    }


def test_status_shows_capture_time_and_gnss_quality(monkeypatch):
    monkeypatch.setattr(overview, "_client", lambda: FakeClient(_body()))
    result = overview.status(Namespace(), now=NOW)
    assert result.outcome is Outcome.SUCCESS
    display = result.payload["display"]
    assert "Powerline overview: usable" in display
    assert "captured 2026-12-04T22:00:00+00:00 (60 min ago); real; RTK fixed, eph 0.01 m, epv 0.02 m" in display
    assert "endpoint 2: captured 2026-12-04T22:20:00+00:00 (40 min ago)" in display


def test_status_warns_about_overviews_from_an_earlier_base_session(monkeypatch):
    monkeypatch.setattr(overview, "_client", lambda: FakeClient(_body(powerline_at="2026-12-04T09:00:00+00:00")))
    result = overview.status(Namespace(), now=NOW)
    assert result.outcome is Outcome.WARNING
    messages = [finding.message for finding in result.findings]
    assert messages[0].startswith("the powerline overview is 14.0 h old (older than 12.0 h).")
    assert "Captured in an earlier base session? Recapture" in messages[0]


def test_status_reports_an_unreachable_runtime(monkeypatch):
    monkeypatch.setattr(overview, "_client", lambda: FakeClient(RuntimeApiError("connection refused")))
    result = overview.status(Namespace(), now=NOW)
    assert result.outcome is Outcome.REJECTED
    assert result.findings[0].message == "connection refused"


def test_clear_all_clears_both_and_stops_at_a_refusal(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(overview, "_client", lambda: client)
    result = overview.clear(Namespace(target="all"))
    assert result.outcome is Outcome.SUCCESS
    assert [call[0] for call in client.calls] == ["powerline.overview.clear", "pylon.overview.clear"]

    refusing = FakeClient(responses={
        "pylon.overview.clear": {"accepted": False, "rejection": {"message": "pylon overview commands are disabled in Mission mode"}},
    })
    monkeypatch.setattr(overview, "_client", lambda: refusing)
    result = overview.clear(Namespace(target="all"))
    assert result.outcome is Outcome.PARTIAL
    assert result.findings[0].message == "pylon overview commands are disabled in Mission mode"
    assert "Cleared: the powerline overview" in result.summary
