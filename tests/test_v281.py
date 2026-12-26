"""Tests for v2.8.1: short outages, rejected tokens, late alarms, lost answers."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.groupalarm.api import GroupAlarmApiError, GroupAlarmAuthError

from .test_v230 import API, ORG, OTHER_ORG, USER, make_alarm, setup, tick

SENSOR = "sensor.feuerwehr_rodenberg_latest_alarm"
OTHER_SENSOR = "sensor.andere_latest_alarm"
REACHABLE = "binary_sensor.jannis_api_reachable"
NEW = "groupalarm_new_alarm"


def failing(api, name, error, when=lambda *a: True):
    """Let an API method fail; returns a function that repairs it."""
    original = getattr(api, name)

    async def method(*args, **kwargs):
        if when(*args):
            raise error
        return await original(*args, **kwargs)

    setattr(api, name, method)
    return lambda: setattr(api, name, original)


def add_alarm(api, alarm):
    api.org_alarms = [alarm] + api.org_alarms
    api.alarmed = [alarm] + api.alarmed


def expire(coordinator, *org_ids):
    for org_id in org_ids or list(coordinator._org_success):
        coordinator._org_success[org_id] -= timedelta(seconds=300)


async def setup_two(hass):
    entry = MockConfigEntry(
        domain="groupalarm",
        data={"api_token": "t", "hub_name": "Jannis"},
        options={"organizations": [ORG, OTHER_ORG], "enable_appointments": False,
                 "scan_interval": 15, "alarmed_scan_interval": 3},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.groupalarm.GroupAlarmAPI", API):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, API.inst, hass.data["groupalarm"][entry.entry_id]


async def test_alarm_during_short_outage_changes_the_state_directly(hass):
    entry, api = await setup(hass, scan=15)
    states = async_capture_events(hass, "state_changed")
    repair = failing(api, "get_alarms", TimeoutError())
    await tick(hass, 16)
    assert hass.states.get(SENSOR).state == "100"
    assert hass.states.get(REACHABLE).state == "off"

    repair()
    add_alarm(api, make_alarm(200))
    await tick(hass, 60)
    assert hass.states.get(REACHABLE).state == "on"
    changes = [
        (e.data["old_state"].state, e.data["new_state"].state)
        for e in states
        if e.data["entity_id"] == SENSOR
    ]
    assert changes == [("100", "200")]


async def test_long_outage_makes_entities_unavailable(hass):
    entry, api = await setup(hass, scan=15)
    failing(api, "get_alarms", TimeoutError())
    await tick(hass, 16)
    expire(hass.data["groupalarm"][entry.entry_id])
    await tick(hass, 61)
    assert hass.states.get(SENSOR).state == "unavailable"
    assert hass.states.get("binary_sensor.feuerwehr_rodenberg_active").state == "unavailable"


async def test_one_failing_organization_does_not_affect_the_other(hass):
    entry, api, coordinator = await setup_two(hass)
    events = async_capture_events(hass, NEW)
    failing(api, "get_alarms", GroupAlarmApiError(500, "x"), lambda org, *a: org == OTHER_ORG)
    await tick(hass, 16)
    expire(coordinator, OTHER_ORG)
    add_alarm(api, make_alarm(200))
    await tick(hass, 32)
    assert hass.states.get(SENSOR).state == "200"
    assert hass.states.get(OTHER_SENSOR).state == "unavailable"
    assert hass.states.get(REACHABLE).state == "on"
    assert "Andere" in hass.states.get(REACHABLE).attributes["last_error"]
    assert len(events) == 1


async def test_setup_with_one_failing_organization(hass):
    """Alarms that already run when an organization is first loaded are not new."""
    error = GroupAlarmApiError(500, "x")
    original = API.get_alarms
    broken = True

    async def get_alarms(self, org_id, limit=10):
        if org_id == ORG and broken:
            raise error
        return await original(self, org_id, limit)

    events = async_capture_events(hass, NEW)
    with patch.object(API, "get_alarms", get_alarms):
        entry, api, coordinator = await setup_two(hass)
        assert hass.states.get(SENSOR).state == "unavailable"
        add_alarm(api, make_alarm(150))
        await tick(hass, 4)
        broken = False
        await tick(hass, 20)
        assert hass.states.get(SENSOR).state == "150"
        assert events == []
        add_alarm(api, make_alarm(200))
        await tick(hass, 40)
    assert [e.data["alarm_id"] for e in events] == [200]


async def test_empty_organization_list_does_not_stop_polling(hass):
    entry, api = await setup(hass, scan=15)

    async def nothing():
        return []

    api.get_organizations = nothing
    hass.data["groupalarm"][entry.entry_id]._last_slow_refresh -= timedelta(hours=1)
    await tick(hass, 16)
    assert hass.states.get(SENSOR).state == "100"
    add_alarm(api, make_alarm(200))
    await tick(hass, 32)
    assert hass.states.get(SENSOR).state == "200"


async def test_single_401_recovers_without_new_login(hass):
    entry, api = await setup(hass, scan=15)
    auth = async_capture_events(hass, "groupalarm_auth_failed")
    repair = failing(api, "get_alarms", GroupAlarmAuthError())
    await tick(hass, 16)
    repair()
    add_alarm(api, make_alarm(200))
    await tick(hass, 60)
    assert hass.states.get(SENSOR).state == "200"
    assert auth == []
    assert hass.config_entries.flow.async_progress_by_handler("groupalarm") == []


async def test_accepted_token_ends_the_login_request(hass):
    entry, api = await setup(hass, scan=15)
    repair = failing(api, "get_alarms", GroupAlarmAuthError())
    for _ in range(7):
        await tick(hass, 61)
    assert len(hass.config_entries.flow.async_progress_by_handler("groupalarm")) == 1

    repair()
    add_alarm(api, make_alarm(200))
    await tick(hass, 61)
    assert hass.states.get(SENSOR).state == "200"
    assert hass.config_entries.flow.async_progress_by_handler("groupalarm") == []


async def test_rejected_token_during_setup(hass):
    async def denied(self):
        raise GroupAlarmAuthError

    entry = MockConfigEntry(
        domain="groupalarm", data={"api_token": "t", "hub_name": "Jannis"},
        options={"organizations": [ORG]},
    )
    entry.add_to_hass(hass)
    auth = async_capture_events(hass, "groupalarm_auth_failed")
    with patch("custom_components.groupalarm.GroupAlarmAPI", API), patch.object(
        API, "get_organizations", denied
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        for _ in range(4):
            await tick(hass, 200)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(auth) == 1
    assert len(hass.config_entries.flow.async_progress_by_handler("groupalarm")) == 1


async def test_older_alarm_is_reported_after_the_newer_one(hass):
    entry, api = await setup(hass, scan=15)
    events = async_capture_events(hass, NEW)
    newer, older = make_alarm(201), make_alarm(200)
    api.org_alarms = [newer, older] + api.org_alarms
    api.alarmed = [newer] + api.alarmed
    await tick(hass, 4)
    await tick(hass, 40)
    assert sorted(e.data["alarm_id"] for e in events) == [200, 201]


async def test_event_without_details_does_not_break_detection(hass):
    entry, api = await setup(hass, scan=15)
    events = async_capture_events(hass, NEW)
    alarm = make_alarm(200)
    alarm.update(event="text", message=None, alarmResources=None)
    add_alarm(api, alarm)
    await tick(hass, 4)
    assert events[0].data["keyword"] is None
    assert hass.states.get(SENSOR).state == "200"


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(None, "error"), (True, "sent"), (False, "already_answered")],
)
async def test_lost_answer_is_checked(hass, stored, expected):
    entry, api = await setup(hass, scan=15)
    add_alarm(api, make_alarm(200))
    await tick(hass, 16)

    async def timeout(**kw):
        if stored is not None:
            api.org_alarms[0]["feedback"] = [
                {"userID": USER, "feedback": stored, "state": "RESPONDED"}
            ]
        raise TimeoutError

    api.send_alarm_feedback = timeout
    with patch("custom_components.groupalarm.coordinator.COMMENT_DELAY_SECONDS", 0):
        result = await hass.data["groupalarm"][entry.entry_id].async_send_alarm_feedback(200, True)
    assert result["result"] == expected
    assert result["success"] is (expected == "sent")


async def test_already_answered_updates_the_sensor(hass):
    entry, api = await setup(hass, scan=15)
    add_alarm(api, make_alarm(200))
    await tick(hass, 16)
    api.org_alarms[0]["feedback"][0]["state"] = "RESPONDED"
    api.feedback_error = GroupAlarmApiError(409, "x")
    await hass.data["groupalarm"][entry.entry_id].async_send_alarm_feedback(200, True)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).attributes["selfFeedback"]["state"] == "RESPONDED"
