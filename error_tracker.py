from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import re


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_hour_ranges(hours: set[int]) -> str:
    if not hours:
        return "none"
    ordered = sorted(h for h in hours if 0 <= h <= 23)
    if not ordered:
        return "none"

    ranges = []
    start = ordered[0]
    prev = ordered[0]
    for hour in ordered[1:]:
        if hour == prev + 1:
            prev = hour
            continue
        ranges.append((start, prev))
        start = prev = hour
    ranges.append((start, prev))

    parts = []
    for start_hour, end_hour in ranges:
        if start_hour == end_hour:
            parts.append(f"{start_hour:02d}")
        else:
            parts.append(f"{start_hour:02d}-{end_hour:02d}")
    return ", ".join(parts)


def _normalize_error_message(error: Exception) -> str:
    raw = f"{type(error).__name__}: {error}"
    raw = re.sub(r"https?://\\S+", "<url>", raw)
    raw = re.sub(r"\b\d{6,}\b", "<num>", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw[:300]


def _format_ts(dt: datetime) -> str:
    return _ensure_utc(dt).strftime("%Y-%m-%d %H:%M UTC")


@dataclass
class _ScanErrorState:
    source_name: str
    error_key: str
    first_seen: datetime
    last_seen: datetime
    latest_error: str
    total_count: int = 0
    period_start: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    period_count: int = 0
    period_hours: set[int] = field(default_factory=set)
    outage_alert_sent: bool = False


class ScanErrorTracker:
    def __init__(self, summary_window_hours: float = 24.0, outage_threshold_hours: float = 8.0):
        self.summary_window = timedelta(hours=max(1.0, float(summary_window_hours)))
        self.outage_threshold = timedelta(hours=max(0.0, float(outage_threshold_hours)))
        self._states: dict[str, _ScanErrorState] = {}

    def _build_state_key(self, source_name: str, error: Exception) -> str:
        return f"{source_name}|{_normalize_error_message(error)}"

    def _daily_summary_message(self, state: _ScanErrorState, now: datetime) -> str:
        duration = now - state.period_start
        return (
            f"Daily scan error summary for {state.source_name}: "
            f"{state.period_count} error(s) over {duration.total_seconds() / 3600:.1f}h. "
            f"UTC hours: {_format_hour_ranges(state.period_hours)}. "
            f"First: {_format_ts(state.period_start)}. Last: {_format_ts(state.last_seen)}. "
            f"Latest: {state.latest_error}"
        )

    def _outage_message(self, state: _ScanErrorState) -> str:
        duration = state.last_seen - state.first_seen
        return (
            f"Scan outage ongoing for {state.source_name}: {state.total_count} error(s) over "
            f"{duration.total_seconds() / 3600:.1f}h (from {_format_ts(state.first_seen)} to {_format_ts(state.last_seen)}). "
            f"UTC hours: {_format_hour_ranges(state.period_hours)}. "
            f"Latest: {state.latest_error}"
        )

    def record_scan_failure(self, source_name: str, error: Exception, now: datetime | None = None) -> list[str]:
        current = _ensure_utc(now or datetime.now(timezone.utc))
        key = self._build_state_key(source_name, error)
        latest_error = _normalize_error_message(error)
        alerts: list[str] = []

        state = self._states.get(key)
        if not state:
            self._states[key] = _ScanErrorState(
                source_name=source_name,
                error_key=key,
                first_seen=current,
                last_seen=current,
                latest_error=latest_error,
                total_count=1,
                period_start=current,
                period_count=1,
                period_hours={current.hour},
            )
            return alerts

        if current - state.period_start >= self.summary_window:
            alerts.append(self._daily_summary_message(state, current))
            state.period_start = current
            state.period_count = 0
            state.period_hours = set()

        state.last_seen = current
        state.latest_error = latest_error
        state.total_count += 1
        state.period_count += 1
        state.period_hours.add(current.hour)

        if not state.outage_alert_sent and current - state.first_seen >= self.outage_threshold:
            alerts.append(self._outage_message(state))
            state.outage_alert_sent = True

        return alerts
