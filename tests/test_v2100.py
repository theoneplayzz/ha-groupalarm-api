"""Tests for v2.10.0: answers of the same alarm triggered twice."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.groupalarm.utils import is_duplicate_alarm, merge_feedback

from .test_v230 import setup, tick
from .test_v280 import running, track_details

SENSOR = "sensor.feuerwehr_rodenberg_latest_alarm"


def entry(user, state="WAITING", feedback=False, time=None):
    return {"userID": user, "state": state, "feedback": feedback, "responseTime": time}


def test_merge_counts_each_member_once():
    merged = merge_feedback(
        [
            entry(1, "RESPONDED", True, "2026-12-30T01:45:00.000Z"),
            entry(2),
            entry(3, "RESPONDED", True, "2026-12-30T01:45:00.000Z"),
            entry(4, "UNAVAILABLE"),
        ],
        [
            entry(1, "RESPONDED", True, "2026-12-30T01:45:01.000Z"),
            entry(2, "RESPONDED", False, "2026-12-30T01:46:00.000Z"),
            entry(3, "RESPONDED", False, "2026-12-30T01:47:00.000Z"),
            entry(5),
        ],
        None,
    )
    assert {e["userID"]: (e["state"], e["feedback"]) for e in merged} == {
        1: ("RESPONDED", True),
        2: ("RESPONDED", False),
        3: ("RESPONDED", False),
        4: ("UNAVAILABLE", False),
        5: ("WAITING", False),
    }


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"message": "Tragehilfe\n30.12.2026 02:44:28"}, True),
        ({"message": "Tragehilfe 2. OG\n30.12.2026 02:44:28"}, False),
        ({"startDate": "2026-12-30T01:46:00Z"}, False),
        ({"startDate": None}, False),
        ({"event": {"name": "B-BMA1"}}, False),
    ],
)
def test_duplicate(change, expected):
    alarm = {
        "startDate": "2026-12-30T01:44:27Z",
        "event": {"name": "T-Trage1"},
        "message": "Tragehilfe\n30.12.2026 02:44:27",
    }
    assert is_duplicate_alarm(alarm, {**alarm, **change}) is expected


def summaries(hass):
    attributes = hass.states.get(SENSOR).attributes
    return attributes["feedbackSummary"], attributes["combinedFeedbackSummary"]


async def test_sensor_combines_both_alarms(hass):
    _, api = await setup(hass, alarmed=0, scan=5)
    new, old = running(201), running(200)
    old["startDate"] = new["startDate"]
    new["feedback"] = [entry(1, "RESPONDED", True), entry(2), entry(3)]
    old["feedback"] = [entry(1, "RESPONDED", True), entry(2, "RESPONDED", False), entry(3)]
    api.org_alarms = [new, old] + api.org_alarms
    await tick(hass, 6)

    assert summaries(hass) == (
        {"positive": 1, "negative": 0, "waiting": 2},
        {"positive": 1, "negative": 1, "waiting": 1},
    )

    # Later answers on the older alarm arrive as well.
    old["feedback"] = [*old["feedback"][:2], entry(3, "RESPONDED", True)]
    await tick(hass, 12)
    assert summaries(hass)[1] == {"positive": 2, "negative": 1, "waiting": 0}


async def test_other_alarm_is_not_combined(hass):
    _, api = await setup(hass, alarmed=0, scan=5)
    new, old = running(201), running(200)
    start = datetime.now(UTC) - timedelta(minutes=5)
    old["startDate"] = start.isoformat()
    old["feedback"] = [entry(1, "RESPONDED", True)]
    api.org_alarms = [new, old] + api.org_alarms
    calls = track_details(api)
    await tick(hass, 6)

    single, combined = summaries(hass)
    assert single == combined
    assert set(calls) == {201, 200}
