"""Five-hour UTC cadence for GitHub's hourly schedule; manual runs always proceed."""
import os
from datetime import datetime, timezone


def is_due(event_name, now=None):
    if event_name != "schedule":
        return True
    now = now or datetime.now(timezone.utc)
    return int(now.timestamp() // 3600) % 5 == 0


if __name__ == "__main__":
    print("due=" + str(is_due(os.environ.get("EVENT_NAME", ""))).lower())
