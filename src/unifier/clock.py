"""Local-timezone ISO-8601 timestamp helpers."""

import datetime as dt


def now_iso() -> str:
    """Return the current local time with its explicit UTC offset."""
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")
