from datetime import datetime, timedelta, timezone

from error_tracker import ScanErrorTracker


class FakeScanError(Exception):
    pass


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 7, 6, hour, minute, tzinfo=timezone.utc)


def test_record_scan_failure_sends_no_alert_on_first_error():
    tracker = ScanErrorTracker(summary_window_hours=24, outage_threshold_hours=8)

    alerts = tracker.record_scan_failure("3X Long Labubu", FakeScanError("503 Service Unavailable"), now=_utc(1))

    assert alerts == []


def test_record_scan_failure_sends_outage_alert_after_threshold():
    tracker = ScanErrorTracker(summary_window_hours=24, outage_threshold_hours=8)

    tracker.record_scan_failure("3X Long Labubu", FakeScanError("503 Service Unavailable"), now=_utc(1))
    alerts_before = tracker.record_scan_failure(
        "3X Long Labubu",
        FakeScanError("503 Service Unavailable"),
        now=_utc(8, 59),
    )
    alerts_after = tracker.record_scan_failure(
        "3X Long Labubu",
        FakeScanError("503 Service Unavailable"),
        now=_utc(9, 1),
    )

    assert alerts_before == []
    assert len(alerts_after) == 1
    assert "Scan outage ongoing for 3X Long Labubu" in alerts_after[0]
    assert "error(s) over" in alerts_after[0]


def test_record_scan_failure_sends_daily_summary_once_window_passes():
    tracker = ScanErrorTracker(summary_window_hours=24, outage_threshold_hours=48)

    tracker.record_scan_failure("3X Long Labubu", FakeScanError("503 Service Unavailable"), now=_utc(0, 5))
    tracker.record_scan_failure("3X Long Labubu", FakeScanError("503 Service Unavailable"), now=_utc(10, 20))

    next_day = _utc(0, 6) + timedelta(days=1)
    alerts = tracker.record_scan_failure("3X Long Labubu", FakeScanError("503 Service Unavailable"), now=next_day)

    assert len(alerts) == 1
    assert "Daily scan error summary for 3X Long Labubu" in alerts[0]
    assert "2 error(s)" in alerts[0]
    assert "UTC hours:" in alerts[0]
