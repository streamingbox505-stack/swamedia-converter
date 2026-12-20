from datetime import datetime, timedelta, timezone
from swamedia.schedule import is_due


def test_schedule_runs_every_five_hours_across_midnight():
    start = datetime(2026, 12, 20, tzinfo=timezone.utc)
    due = [start + timedelta(hours=i) for i in range(72)
           if is_due("schedule", start + timedelta(hours=i))]
    assert len(due) >= 14
    assert all(b - a == timedelta(hours=5) for a, b in zip(due, due[1:]))
    assert any(a.date() != b.date() for a, b in zip(due, due[1:]))


def test_manual_runs_do_not_wait_for_schedule():
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    for i in range(5):
        assert is_due("workflow_dispatch", now + timedelta(hours=i))
