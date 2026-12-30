# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lennox Matzerath (GamingonTour1)

import re
from datetime import UTC, datetime


def is_alarm_active(alarm: dict | None) -> bool:
    """An alarm is active while it has no endDate or the endDate is in the future."""

    if not alarm:
        return False

    end_date = alarm.get("endDate")

    if not end_date:
        return True

    try:
        end_dt = datetime.fromisoformat(end_date.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return False

    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=UTC)

    return datetime.now(UTC) < end_dt


def alarm_keyword(alarm: dict | None) -> str | None:
    """Name of the event (keyword), None if there is none."""

    event = (alarm or {}).get("event")
    return event.get("name") if isinstance(event, dict) else None


def _parse_time(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None

    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def alarm_age_seconds(alarm: dict | None) -> float | None:
    """Seconds since the alarm started, None without a readable startDate."""

    start = _parse_time((alarm or {}).get("startDate"))
    return (datetime.now(UTC) - start).total_seconds() if start else None


# The control centre can trigger the same alarm twice. Both have the same
# keyword and text (apart from the time) and start within this many seconds.
DUPLICATE_MAX_SECONDS = 60
_DATE_TIME = re.compile(r"\d{1,2}\.\d{1,2}\.\d{2,4}(?:,?\s+\d{1,2}:\d{2}(?::\d{2})?)?")


def _alarm_text(alarm: dict) -> str:
    return " ".join(_DATE_TIME.sub("", str(alarm.get("message") or "")).split())


def is_duplicate_alarm(alarm: dict, other: dict) -> bool:
    """Whether both alarms are the same alarm that was triggered twice."""

    start = _parse_time(alarm.get("startDate"))
    other_start = _parse_time(other.get("startDate"))

    return (
        start is not None
        and other_start is not None
        and abs((start - other_start).total_seconds()) <= DUPLICATE_MAX_SECONDS
        and alarm_keyword(alarm) == alarm_keyword(other)
        and _alarm_text(alarm) == _alarm_text(other)
    )


def merge_feedback(*feedback_lists) -> list[dict]:
    """Join the feedback of several alarms, with one entry per member.

    An answer beats an open entry, and the later of two answers counts.
    """

    ranks = {"RESPONDED": 2, "WAITING": 1}
    oldest = datetime.min.replace(tzinfo=UTC)
    members: dict = {}
    unknown = []

    for feedback in feedback_lists:
        for entry in feedback if isinstance(feedback, list) else []:
            user_id = entry.get("userID")
            if user_id is None:
                unknown.append(entry)
                continue

            rank = (
                ranks.get(entry.get("state"), 0),
                _parse_time(entry.get("responseTime")) or oldest,
            )
            if user_id not in members or rank > members[user_id][0]:
                members[user_id] = (rank, entry)

    return [entry for _, entry in members.values()] + unknown


# what3words addresses: three words joined by dots, e.g. ///tisch.lampe.wald
# or "W3W: tisch.lampe.wald". Without a marker, every word needs at least
# 3 letters and the match must not be part of a URL, e-mail or domain.
_W3W_LETTERS = r"[^\W\d_]"
_W3W_WORD = rf"{_W3W_LETTERS}{{2,}}"
_W3W_MARKED = re.compile(
    rf"(?:///|\bw3w\b\s*:?\s*(?:///)?|\bwhat3words\b\s*:?\s*(?:///)?)"
    rf"\s*({_W3W_WORD}\.{_W3W_WORD}\.{_W3W_WORD})(?!\w|\.\w)",
    re.IGNORECASE,
)
_W3W_PLAIN = re.compile(
    rf"(?<![\w./@:-])({_W3W_LETTERS}{{3,}}\.{_W3W_LETTERS}{{3,}}\.{_W3W_LETTERS}{{3,}})(?![\w@]|\.\w)",
)
_TLDS = {"com", "net", "org", "info", "html", "php", "www", "gov", "edu", "jpg", "png", "pdf", "gif"}


def find_what3words(text: str | None) -> str | None:
    """Return the first what3words address in an alarm text (lower case)."""

    if not text:
        return None

    match = _W3W_MARKED.search(text)

    if not match:
        for candidate in _W3W_PLAIN.finditer(text):
            words = candidate.group(1).lower().split(".")
            if words[0] == "www" or words[-1] in _TLDS:
                continue
            match = candidate
            break

    if not match:
        return None

    return match.group(1).lower()


def what3words_url(address: str | None) -> str | None:
    return f"https://w3w.co/{address}" if address else None
