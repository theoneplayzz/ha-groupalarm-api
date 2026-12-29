"""Tests for v2.9.0: appointments apart from alarms, restarts, slow details."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.groupalarm.api import (
    GroupAlarmAPI,
    GroupAlarmApiError,
    GroupAlarmAuthError,
    GroupAlarmRateLimitError,
)

from .test_v230 import API, ORG, OTHER_ORG, USER, make_alarm, tick

NEW = "groupalarm_new_alarm"
SENSOR = "sensor.feuerwehr_rodenberg_latest_alarm"
CALENDAR = "calendar.groupalarm_jannis"
WAIT = "custom_components.groupalarm.coordinator.DETAIL_WAIT_SECONDS"
CLOSED = "2026-12-01T10:00:00Z"


def appointment(appointment_id, name, **kw):
    start = datetime.now(UTC) + timedelta(days=1)
    return {
        "id": appointment_id, "name": name, "description": "",
        "startDate": start.isoformat(), "endDate": (start + timedelta(hours=1)).isoformat(), **kw,
    }


class Server(API):
    """The server state survives a restart of the integration."""

    alarms = []
    alarmed_alarms = []
    calls = []
    appointments = {}
    wait = None  # {"alarm"/"appointments"/org_id: Event}
    fail = None  # {method: error}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        Server.inst = self

    async def _call(self, name, *args):
        Server.calls.append((name, *args))
        if name in Server.wait:
            await Server.wait[name].wait()
        if name in Server.fail:
            raise Server.fail[name]

    async def get_user(self):
        await self._call("user")
        return {"id": USER}

    async def get_alarms(self, org_id, limit=10):
        await self._call(f"alarms_{org_id}")
        # The list has no answers of the members, only the details do.
        return [
            {k: v for k, v in a.items() if k != "feedback"}
            for a in Server.alarms if a["organizationID"] == org_id
        ]

    async def get_alarmed_alarms(self, limit=5):
        await self._call("alarmed")
        return [dict(a) for a in Server.alarmed_alarms]

    async def get_alarm(self, alarm_id):
        await self._call("alarm", alarm_id)
        return next(dict(a) for a in Server.alarms if a["id"] == alarm_id)

    async def get_appointments(self, start, end, org_id=None):
        await self._call("appointments", org_id)
        return [dict(a) for a in Server.appointments.get(org_id, [])]

    async def get_appointment(self, appointment_id, timestamp=None):
        await self._call("appointment", appointment_id, timestamp)
        return {"participants": [{"userID": USER, "feedback": 1}]}


@pytest.fixture(autouse=True)
def server():
    Server.alarms = [make_alarm(100, end=CLOSED)]
    Server.alarmed_alarms = []
    Server.calls, Server.appointments, Server.wait, Server.fail = [], {}, {}, {}
    with patch("custom_components.groupalarm.GroupAlarmAPI", Server):
        yield Server


async def start(hass, appointments=False, orgs=(ORG,), alarmed=0):
    entry = MockConfigEntry(
        domain="groupalarm", data={"api_token": "t", "hub_name": "Jannis"},
        options={"organizations": list(orgs), "enable_appointments": appointments,
                 "scan_interval": 5, "alarmed_scan_interval": alarmed},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def running(alarm_id, minutes=1, **kw):
    started = datetime.now(UTC) - timedelta(minutes=minutes)
    return {**make_alarm(alarm_id, **kw), "startDate": started.isoformat()}


def ids(events):
    return [e.data["alarm_id"] for e in events]


# --- G1: appointments apart from alarms ---------------------------------------


@pytest.mark.parametrize(
    "error", [GroupAlarmAuthError(), GroupAlarmApiError(500, "x"), TimeoutError()]
)
async def test_appointment_errors_do_not_stop_setup_or_alarms(hass, server, error):
    server.fail["appointments"] = error
    auth = async_capture_events(hass, "groupalarm_auth_failed")
    new = async_capture_events(hass, NEW)
    entry = await start(hass, appointments=True)
    coordinator = hass.data["groupalarm"][entry.entry_id]
    for i in range(8):
        coordinator._last_slow_refresh = None
        await tick(hass, 6 * (i + 1))
    assert hass.states.get(SENSOR).state == "100"
    server.alarms = [running(200), *server.alarms]
    await tick(hass, 60)
    assert hass.states.get(SENSOR).state == "200"
    assert ids(new) == [200]
    assert auth == []
    assert hass.states.get(CALENDAR).state == "off"


async def test_user_before_alarms_and_alarms_before_appointments(hass, server):
    server.alarms = [running(200), *server.alarms]
    await start(hass, appointments=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    names = [c[0] for c in server.calls]
    assert names.index("user") < names.index(f"alarms_{ORG}") < names.index("appointments")
    assert hass.states.get(SENSOR).attributes["selfFeedback"]["state"] == "WAITING"


async def test_hanging_appointments_do_not_delay_an_alarm(hass, server):
    server.wait["appointments"] = asyncio.Event()
    entry = await start(hass, appointments=True)
    server.alarms = [running(200), *server.alarms]
    await asyncio.wait_for(hass.data["groupalarm"][entry.entry_id].async_refresh(), 1)
    assert hass.states.get(SENSOR).state == "200"
    server.appointments = {ORG: [appointment(1, "Übung")]}
    server.wait["appointments"].set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(CALENDAR).attributes["message"] == "Übung"


async def test_appointment_errors_keep_the_previous_ones(hass, server):
    server.appointments = {ORG: [appointment(1, "Übung")]}
    entry = await start(hass, appointments=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = hass.data["groupalarm"][entry.entry_id]
    for i, name in enumerate(("appointments", "appointment")):
        for j, error in enumerate((GroupAlarmApiError(500, "x"), GroupAlarmAuthError())):
            server.fail = {name: error}
            coordinator._last_slow_refresh -= timedelta(hours=1)
            await tick(hass, 6 + 6 * (2 * i + j))
            assert hass.states.get(CALENDAR).attributes["message"] == "Übung"
    server.fail = {}
    server.appointments = {}
    coordinator._last_slow_refresh -= timedelta(hours=1)
    await tick(hass, 60)
    assert "message" not in hass.states.get(CALENDAR).attributes


async def test_appointment_retries_slow_down(hass, server):
    server.fail["appointments"] = GroupAlarmRateLimitError("", 240)
    entry = await start(hass, appointments=True, orgs=(ORG, OTHER_ORG))
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = hass.data["groupalarm"][entry.entry_id]
    assert [c for c in server.calls if c[0] == "appointments"] == [("appointments", ORG)]
    assert not coordinator._slow_refresh_due(datetime.now(UTC) + timedelta(seconds=230))
    assert coordinator._slow_refresh_due(datetime.now(UTC) + timedelta(seconds=245))
    assert coordinator.update_interval == timedelta(seconds=5)


# --- G2: alarms around a restart ----------------------------------------------


async def test_alarm_during_a_reload_is_reported_once(hass, server):
    events = async_capture_events(hass, NEW)
    entry = await start(hass, alarmed=2)
    assert await hass.config_entries.async_unload(entry.entry_id)
    server.alarms = [running(201), running(200), *server.alarms]
    server.alarmed_alarms = server.alarms[:2]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ids(events) == [200, 201]
    await tick(hass, 6)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await tick(hass, 12)
    assert ids(events) == [200, 201]


async def test_reported_and_old_alarms_are_not_reported_after_a_restart(hass, server):
    events = async_capture_events(hass, NEW)
    entry = await start(hass, alarmed=2)
    server.alarms = [running(200), *server.alarms]
    await tick(hass, 6)
    assert ids(events) == [200]
    # 50 was never closed: it moves up into the list or shows up in /alarmed only.
    server.alarms.append(running(50, minutes=5000))
    server.alarmed_alarms = [running(200), running(40, minutes=5000)]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await tick(hass, 12)
    await tick(hass, 18)
    assert ids(events) == [200]


async def test_events_wait_until_home_assistant_has_started(hass, server, hass_storage):
    events = async_capture_events(hass, NEW)
    entry = await start(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    server.alarms = [running(201), running(200), *server.alarms]
    hass.set_state(CoreState.starting)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert events == []
    coordinator = hass.data["groupalarm"][entry.entry_id]
    # Still waiting: must be reported after another restart, too.
    assert 200 not in coordinator._known_alarms_data()["alarm_ids"]

    server.alarms[1]["endDate"] = CLOSED
    await coordinator.async_refresh()
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await tick(hass, 7)
    assert ids(events) == [201]  # 200 is over by now
    assert {200, 201} <= set(coordinator._known_alarms_data()["alarm_ids"])


async def test_unload_while_waiting_for_the_start(hass, server):
    events = async_capture_events(hass, NEW)
    entry = await start(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    server.alarms = [running(200), *server.alarms]
    hass.set_state(CoreState.starting)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await tick(hass, 7)
    assert events == []
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ids(events) == [200]


async def test_new_organization_and_broken_file_stay_silent(hass, server):
    events = async_capture_events(hass, NEW)
    entry = await start(hass)
    server.alarms.append(running(300, org=OTHER_ORG))
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "organizations": [ORG, OTHER_ORG]}
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.andere_latest_alarm").state == "300"
    assert events == []

    server.alarms = [running(200), *server.alarms]
    with patch("homeassistant.helpers.storage.Store.async_load", return_value={"x": 1}):
        assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "200"
    assert events == []


async def test_running_request_of_the_old_coordinator_is_ignored(hass, server):
    events = async_capture_events(hass, NEW)
    entry = await start(hass, alarmed=2)
    old = hass.data["groupalarm"][entry.entry_id]
    server.wait["alarmed"] = asyncio.Event()
    poll = hass.async_create_task(old._async_poll_alarmed())
    await asyncio.sleep(0)
    server.alarms = [running(200), *server.alarms]
    server.alarmed_alarms = server.alarms[:1]
    assert await hass.config_entries.async_reload(entry.entry_id)
    server.wait["alarmed"].set()
    await poll
    await hass.async_block_till_done()
    assert ids(events) == [200]


async def test_file_is_removed_with_the_entry(hass, hass_storage):
    entry = await start(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    key = f"groupalarm.{entry.entry_id}.known_alarms"
    assert hass_storage[key]["data"] == {"alarm_ids": [100], "organizations": [ORG]}
    await hass.config_entries.async_remove(entry.entry_id)
    assert key not in hass_storage


# --- G3: slow or refused details ----------------------------------------------


@pytest.mark.parametrize("error", [GroupAlarmAuthError(), GroupAlarmRateLimitError("", 120)])
async def test_refused_details_do_not_hold_back_the_alarm(hass, server, error):
    events = async_capture_events(hass, NEW)
    auth = async_capture_events(hass, "groupalarm_auth_failed")
    entry = await start(hass)
    server.fail["alarm"] = error
    server.alarms = [running(200), *server.alarms]
    await tick(hass, 6)
    assert ids(events) == [200]
    state = hass.states.get(SENSOR)
    assert state.state == "200"
    assert state.attributes["selfFeedback"]["state"] == "UNKNOWN"
    assert state.attributes["detailsLoaded"] is False
    assert auth == []

    server.fail = {}
    await hass.data["groupalarm"][entry.entry_id].async_refresh()
    state = hass.states.get(SENSOR)
    assert state.attributes["selfFeedback"]["state"] == "WAITING"
    assert state.attributes["detailsLoaded"] is True


async def test_slow_details_follow_later(hass, server):
    events = async_capture_events(hass, NEW)
    entry = await start(hass)
    coordinator = hass.data["groupalarm"][entry.entry_id]
    states = async_capture_events(hass, "state_changed")
    server.wait["alarm"] = asyncio.Event()
    server.alarms = [running(200, self_state="NOT_ALARMED"), *server.alarms]
    with patch(WAIT, 0.05):
        await asyncio.wait_for(coordinator.async_refresh(), 1)
        assert ids(events) == [200]
        assert hass.states.get(SENSOR).attributes["detailsLoaded"] is False
        # The next poll neither waits nor asks again, and sees the next alarm.
        await asyncio.wait_for(coordinator.async_refresh(), 0.04)
        assert server.calls.count(("alarm", 200)) == 1
        server.wait["alarm"].set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(SENSOR).attributes["detailsLoaded"] is True
        server.wait["alarm"] = asyncio.Event()
        await coordinator.async_refresh()  # known details stay while they reload
        assert hass.states.get(SENSOR).attributes["detailsLoaded"] is True
        server.alarms = [running(201), *server.alarms]
        await asyncio.wait_for(coordinator.async_refresh(), 1)
        assert ids(events) == [200, 201]
        assert hass.states.get(SENSOR).attributes["selfFeedback"]["state"] == "UNKNOWN"
        server.wait["alarm"].set()
        await hass.async_block_till_done(wait_background_tasks=True)
    seen = [
        (e.data["new_state"].state, e.data["new_state"].attributes["selfFeedback"]["state"])
        for e in states if e.data["entity_id"] == SENSOR
    ]
    assert seen == [
        ("200", "UNKNOWN"), ("200", "NOT_ALARMED"), ("201", "UNKNOWN"), ("201", "WAITING"),
    ]


async def test_slow_details_do_not_delay_the_setup(hass, server):
    new = async_capture_events(hass, NEW)
    own = async_capture_events(hass, "groupalarm_own_feedback")
    entry = await start(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    server.wait["alarm"] = asyncio.Event()
    server.alarms = [running(200, self_state="RESPONDED"), *server.alarms]
    with patch(WAIT, 0.05):
        assert await asyncio.wait_for(hass.config_entries.async_setup(entry.entry_id), 2)
    assert ids(new) == [200]
    server.wait["alarm"].set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR).attributes["selfFeedback"]["state"] == "RESPONDED"
    assert own == []  # may have been answered before the start


async def test_answer_during_slow_details(hass, server):
    server.alarms = [running(200), *server.alarms]
    entry = await start(hass)
    coordinator = hass.data["groupalarm"][entry.entry_id]
    with patch(WAIT, 0.05):
        server.wait["alarm"] = old = asyncio.Event()
        await coordinator.async_refresh()
        server.alarms[0] = {**running(200, self_state="RESPONDED")}
        server.wait = {}
        await coordinator._async_refresh_alarm(200)
        old.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR).attributes["selfFeedback"]["state"] == "RESPONDED"


async def test_answer_while_details_are_awaited(hass, server):
    """The answer is given within the first seconds of a slow request."""
    entry = await start(hass)
    coordinator = hass.data["groupalarm"][entry.entry_id]
    server.alarms = [running(200), *server.alarms]
    original = server.get_alarm

    async def stale(self, alarm_id):
        alarm = next(dict(a) for a in server.alarms if a["id"] == alarm_id)
        await slow.wait()
        return alarm

    slow = asyncio.Event()
    with patch(WAIT, 0.1):
        with patch.object(server, "get_alarm", stale):
            poll = hass.async_create_task(coordinator.async_refresh())
            await asyncio.sleep(0.03)
        assert server.get_alarm is original
        server.alarms[0] = running(200, self_state="RESPONDED")
        await coordinator._async_refresh_alarm(200)
        await poll
        slow.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR).attributes["selfFeedback"]["state"] == "RESPONDED"


async def test_late_rate_limit_slows_down(hass, server):
    entry = await start(hass)
    coordinator = hass.data["groupalarm"][entry.entry_id]
    server.wait["alarm"] = asyncio.Event()
    server.fail["alarm"] = GroupAlarmRateLimitError("", 120)
    server.alarms = [running(200), *server.alarms]
    with patch(WAIT, 0.05):
        await coordinator.async_refresh()
        assert coordinator.update_interval == timedelta(seconds=5)
        server.wait["alarm"].set()
        await hass.async_block_till_done(wait_background_tasks=True)
        server.fail = {}
        await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=120)
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=5)


@pytest.mark.parametrize("details", [{}, {"id": 999, "feedback": []}, {"error": "x"}])
async def test_useless_details_do_not_swallow_the_alarm(hass, server, details):
    events = async_capture_events(hass, NEW)
    await start(hass)
    server.alarms = [running(200), *server.alarms]
    with patch.object(server, "get_alarm", return_value=details):
        await tick(hass, 6)
    assert ids(events) == [200]
    state = hass.states.get(SENSOR)
    assert (state.state, state.attributes["detailsLoaded"]) == ("200", False)


@pytest.mark.parametrize("feedback", [{}, {"feedback": None}])
async def test_details_without_answers_are_not_an_answer(hass, server, feedback):
    await start(hass)
    server.alarms = [running(200), *server.alarms]
    with patch.object(server, "get_alarm", return_value={"id": 200, **feedback}):
        await tick(hass, 6)
    state = hass.states.get(SENSOR)
    assert state.attributes["selfFeedback"]["state"] == "UNKNOWN"
    assert state.attributes["detailsLoaded"] is False


async def test_reported_alarms_are_never_forgotten(hass, server):
    entry = await start(hass)
    coordinator = hass.data["groupalarm"][entry.entry_id]
    coordinator._alarmed_ids = {7}
    coordinator._seed_known_alarms([7])
    for alarm_id in range(1000, 1300):
        coordinator._async_handle_new_alarm(running(alarm_id), "alarmed")
    assert len(coordinator._known_alarm_ids) == 200
    assert {7, 100, 1299} <= set(coordinator._known_alarm_ids)


async def test_quick_details_never_show_an_unknown_answer(hass, server):
    await start(hass)
    states = async_capture_events(hass, "state_changed")
    server.alarms = [running(200), *server.alarms]
    await tick(hass, 6)
    seen = [
        e.data["new_state"].attributes["selfFeedback"]["state"]
        for e in states if e.data["entity_id"] == SENSOR
    ]
    assert seen == ["WAITING"]


async def test_hanging_organization_does_not_delay_the_other(hass, server):
    events = async_capture_events(hass, NEW)
    entry = await start(hass, orgs=(ORG, OTHER_ORG))
    server.wait[f"alarms_{OTHER_ORG}"] = asyncio.Event()
    server.alarms = [running(200), *server.alarms]
    refresh = hass.async_create_task(hass.data["groupalarm"][entry.entry_id].async_refresh())
    for _ in range(10):
        await asyncio.sleep(0)
    assert not refresh.done()
    assert hass.states.get(SENSOR).state == "200"
    assert ids(events) == [200]
    server.wait[f"alarms_{OTHER_ORG}"].set()
    await refresh
    assert ids(events) == [200]


# --- G6: small things ---------------------------------------------------------


async def test_recurring_appointments_use_their_own_occurrence(hass, server):
    weekly = appointment(2, "Dienst", recurrence={"frequency": "weekly"})
    server.appointments = {ORG: [appointment(1, "Übung"), weekly]}
    await start(hass, appointments=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [c for c in server.calls if c[0] == "appointment"] == [
        ("appointment", 1, None), ("appointment", 2, weekly["startDate"]),
    ]


async def test_timestamp_parameter(hass, aioclient_mock):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    aioclient_mock.get("https://app.groupalarm.com/api/v1/appointment/7", json={"id": 7})
    api = GroupAlarmAPI(async_get_clientsession(hass), "t")
    await api.get_appointment(7)
    await api.get_appointment(7, "2027-01-01T18:00:00+01:00")
    urls = [str(call[1]) for call in aioclient_mock.mock_calls]
    assert urls[0].endswith("/appointment/7")
    assert aioclient_mock.mock_calls[1][1].query["timestamp"] == "2027-01-01T18:00:00+01:00"


async def test_diagnostics_hide_the_own_comment(hass, server):
    from custom_components.groupalarm.diagnostics import async_get_config_entry_diagnostics

    alarm = running(200, self_state="RESPONDED")
    alarm["feedback"][0]["userComment"] = "geheim"
    server.alarms = [alarm]
    entry = await start(hass)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert "geheim" not in str(diag)
    assert diag["organizations"][ORG]["latest_details"]["selfFeedback"]["state"] == "RESPONDED"




@pytest.mark.parametrize("answer", ["null", '"x"'])
async def test_no_appointment_list_is_an_error(hass, aioclient_mock, answer):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    aioclient_mock.get(
        "https://app.groupalarm.com/api/v1/appointments/calendar", text=answer,
        headers={"Content-Type": "application/json"},
    )
    api = GroupAlarmAPI(async_get_clientsession(hass), "t")
    with pytest.raises(ValueError):
        await api.get_appointments("a", "b", 1)
