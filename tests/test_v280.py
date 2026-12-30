"""Tests for v2.8.0: own answers on the latest and on other running alarms."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.groupalarm.api import GroupAlarmApiError, GroupAlarmRateLimitError
from custom_components.groupalarm.utils import alarm_age_seconds

from .test_v230 import ORG, USER, make_alarm, setup, tick

EVENT = "groupalarm_own_feedback"


def running(alarm_id, state="WAITING", feedback=False, age=5, **kw):
    alarm = make_alarm(alarm_id, self_state=state, **kw)
    start = datetime.now(UTC) - timedelta(seconds=age)
    alarm["startDate"] = start.isoformat().replace("+00:00", "Z")
    alarm["feedback"][0]["feedback"] = feedback
    return alarm


def answer(api, alarm_id, feedback):
    for alarm in api.org_alarms:
        if alarm["id"] == alarm_id:
            alarm["feedback"] = [
                {"userID": USER, "feedback": feedback, "state": "RESPONDED"}
            ]


def track_details(api):
    """Record which alarm details are requested."""
    calls = []
    original = api.get_alarm

    async def get_alarm(alarm_id):
        calls.append(alarm_id)
        return await original(alarm_id)

    api.get_alarm = get_alarm
    return calls


async def start_double(hass):
    events = async_capture_events(hass, EVENT)
    entry, api = await setup(hass, alarmed=0, scan=5)
    api.org_alarms = [running(201), running(200)] + api.org_alarms
    await tick(hass, 6)
    assert events == []
    return entry, api, events


@pytest.mark.parametrize("feedback", [True, False])
async def test_answer_on_the_older_alarm(hass, feedback):
    entry, api, events = await start_double(hass)

    answer(api, 200, feedback)
    await tick(hass, 12)

    assert len(events) == 1
    data = events[0].data
    assert data["alarm_id"] == 200
    assert data["response"] is feedback
    assert data["latest"] is False
    assert data["organization_id"] == ORG
    assert data["organization_name"] == "Feuerwehr Rodenberg"
    assert data["keyword"] == "T-VUK1"
    assert data["message"]
    # The entities still show the latest, unanswered alarm.
    state = hass.states.get("sensor.feuerwehr_rodenberg_latest_alarm")
    assert state.state == "201"
    assert state.attributes["selfFeedback"]["state"] == "WAITING"

    # Only once. The duplicate is still loaded for the combined feedback.
    calls = track_details(api)
    await tick(hass, 18)
    await tick(hass, 24)
    assert len(events) == 1
    assert set(calls) == {201, 200}


async def test_answer_on_the_latest_alarm(hass):
    entry, api, events = await start_double(hass)

    answer(api, 201, True)
    await tick(hass, 12)

    assert [(e.data["alarm_id"], e.data["response"], e.data["latest"]) for e in events] == [
        (201, True, True)
    ]


async def test_older_alarm_already_answered_when_first_seen(hass):
    events = async_capture_events(hass, EVENT)
    entry, api = await setup(hass, alarmed=0, scan=5)
    api.org_alarms = [running(201), running(200, "RESPONDED", False)] + api.org_alarms
    await tick(hass, 6)
    assert [(e.data["alarm_id"], e.data["response"]) for e in events] == [(200, False)]


async def test_single_alarm_needs_no_extra_request(hass):
    entry, api = await setup(hass, alarmed=0, scan=5)
    api.org_alarms = [running(200)] + api.org_alarms
    calls = track_details(api)
    await tick(hass, 6)
    await tick(hass, 12)
    assert set(calls) == {200}


async def test_old_and_closed_alarms_are_not_requested(hass):
    entry, api = await setup(hass, alarmed=0, scan=5)
    api.org_alarms = [
        running(203),
        running(202, end="2026-12-15T17:05:00Z"),
        running(201, age=4000),
        {**running(199), "startDate": None},
    ] + api.org_alarms
    calls = track_details(api)
    await tick(hass, 6)
    assert set(calls) == {203}


async def test_at_most_three_other_alarms(hass):
    entry, api = await setup(hass, alarmed=0, scan=5)
    api.org_alarms = [running(i) for i in range(210, 200, -1)] + api.org_alarms
    calls = track_details(api)
    await tick(hass, 6)
    assert set(calls) == {210, 209, 208, 207}


@pytest.mark.parametrize(
    "error", [GroupAlarmApiError(500, "kaputt"), GroupAlarmRateLimitError("x"), TimeoutError()]
)
async def test_errors_never_affect_the_entities(hass, error):
    entry, api, events = await start_double(hass)
    original = api.get_alarm

    async def get_alarm(alarm_id):
        if alarm_id == 200:
            raise error
        return await original(alarm_id)

    api.get_alarm = get_alarm
    answer(api, 200, True)
    await tick(hass, 12)
    assert events == []
    assert hass.states.get("sensor.feuerwehr_rodenberg_latest_alarm").state == "201"

    # Found as soon as the request works again.
    api.get_alarm = original
    await tick(hass, 18)
    assert [e.data["alarm_id"] for e in events] == [200]


async def test_slow_request_does_not_delay_a_new_alarm(hass):
    entry, api, events = await start_double(hass)
    new = async_capture_events(hass, "groupalarm_new_alarm")
    original = api.get_alarm
    release = asyncio.Event()

    async def get_alarm(alarm_id):
        if alarm_id == 200:
            await release.wait()
        return await original(alarm_id)

    api.get_alarm = get_alarm
    coordinator = hass.data["groupalarm"][entry.entry_id]
    await coordinator.async_refresh()
    api.org_alarms = [running(300)] + api.org_alarms
    await asyncio.wait_for(coordinator.async_refresh(), 1)
    await hass.async_block_till_done()
    assert [e.data["alarm_id"] for e in new] == [300]
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_no_event_for_answers_from_before_the_start(hass):
    from unittest.mock import patch

    from .test_v230 import API

    class Started(API):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.org_alarms = [
                running(201, "RESPONDED", True),
                running(200, "RESPONDED", True),
            ]

    events = async_capture_events(hass, EVENT)
    with patch("tests.test_v230.API", Started):
        await setup(hass, alarmed=0, scan=5)
    await tick(hass, 6)
    assert events == []


async def test_unload_cancels_a_running_check(hass):
    entry, api, events = await start_double(hass)

    async def get_alarm(alarm_id):
        await asyncio.Event().wait()

    coordinator = hass.data["groupalarm"][entry.entry_id]
    original = api.get_alarm
    api.get_alarm = lambda i: get_alarm(i) if i == 200 else original(i)
    await coordinator.async_refresh()
    task = coordinator._other_alarms_task
    assert not task.done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert task.cancelled()


def test_alarm_age():
    assert 4 < alarm_age_seconds(running(1)) < 7
    assert alarm_age_seconds({"startDate": "quatsch"}) is None
    assert alarm_age_seconds({"startDate": None}) is None
    assert alarm_age_seconds({}) is None
    assert alarm_age_seconds(None) is None
