# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lennox Matzerath (GamingonTour1)

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import aiohttp
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import CoreState, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    GroupAlarmApiError,
    GroupAlarmAuthError,
    GroupAlarmRateLimitError,
)
from .const import DOMAIN, EVENT_AUTH_FAILED, EVENT_NEW_ALARM, EVENT_OWN_FEEDBACK
from .utils import (
    alarm_age_seconds,
    alarm_keyword,
    find_what3words,
    is_alarm_active,
    is_duplicate_alarm,
    merge_feedback,
)

_LOGGER = logging.getLogger(__name__)

COMMENT_DELAY_SECONDS = 3

# Organizations, user and appointments change rarely; refresh them on this
# interval instead of on every (possibly very short) alarm poll.
SLOW_REFRESH_INTERVAL = timedelta(minutes=10)

# When the slow refresh fails, try again after this delay instead of waiting
# for the full SLOW_REFRESH_INTERVAL (and instead of retrying on every poll).
# Doubles with every failure in a row, up to SLOW_REFRESH_INTERVAL.
SLOW_REFRESH_RETRY = timedelta(minutes=1)

MIN_SCAN_INTERVAL = 1

# A new alarm waits at most this long for its details (feedback of all members).
# After that it is reported with the data of the alarm list.
DETAIL_WAIT_SECONDS = 3

# After errors both alarm paths slow down (doubling each time) up to this many
# seconds, and go back to normal speed with the first success. A Retry-After
# header of the server is honoured up to MAX_RETRY_AFTER.
MAX_BACKOFF = 60
MAX_RETRY_AFTER = 300

# Short outages do not make the entities unavailable: an organization keeps its
# last data for this many seconds (or three scan intervals, if longer).
GRACE_SECONDS = 120

# GroupAlarm has to reject the token this many times in a row before a new
# login is requested. A single HTTP 401 is only an error like any other.
AUTH_FAILURES_MAX = 5

# Survives setup retries, which create a new coordinator every time.
DATA_AUTH_FAILURES = f"{DOMAIN}_auth_failures"


def backoff_seconds(base: float, failures: int, err: Exception | None = None) -> float:
    """Pause after `failures` errors in a row (0 = no pause)."""

    if failures <= 0:
        return 0.0

    delay = min(base * 2 ** (failures - 1), MAX_BACKOFF)

    if isinstance(err, GroupAlarmRateLimitError) and err.retry_after:
        delay = max(delay, min(err.retry_after, MAX_RETRY_AFTER))

    return delay

# The app device used for feedback is looked up again after this time, so a
# new phone is picked up without reloading the integration.
DEVICE_ID_TTL = timedelta(hours=1)

# Results of async_send_alarm_feedback (also returned by the action).
RESULT_SENT = "sent"
RESULT_ALREADY_ANSWERED = "already_answered"
RESULT_ALARM_CLOSED = "alarm_closed"
RESULT_ERROR = "error"

# Remember this many alarm IDs to fire the new-alarm event only once.
KNOWN_ALARMS_MAX = 200

# The known alarm IDs are stored, so an alarm that started while Home Assistant
# or the integration was restarting is still reported, and none is reported
# twice. An unknown alarm that is older than this is not news any more.
STORAGE_VERSION = 1
RESTART_ALARM_MAX_AGE = 900

# Automations attach their triggers while Home Assistant reports "started".
# Events of alarms from before that wait this much longer.
STARTED_DELAY_SECONDS = 5


def known_alarms_store(hass, entry_id: str) -> Store:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.known_alarms")


def _is_old_news(alarm: dict) -> bool:
    age = alarm_age_seconds(alarm)
    return age is not None and age > RESTART_ALARM_MAX_AGE

# GroupAlarm can create the same alarm twice. The entities only show the latest
# one, so the own answer is also looked up for other running alarms that
# started within this time, at most OTHER_ALARMS_MAX per organization.
OTHER_ALARMS_MAX_AGE = 3600
OTHER_ALARMS_MAX = 3


def alarm_groups(alarm_resources) -> list[str]:
    """Names of the alarmed scenarios (alarm groups)."""

    if not isinstance(alarm_resources, dict):
        return []

    return [
        s.get("name")
        for s in alarm_resources.get("scenarios") or []
        if isinstance(s, dict) and s.get("name")
    ]


class GroupAlarmCoordinator(DataUpdateCoordinator):

    def __init__(
        self,
        hass,
        api,
        hub_name: str,
        orgs: list[int],
        enable_appointments: bool,
        scan_interval: int = 30,
        appointment_lookahead_days: int = 30,
        alarmed_scan_interval: int = 0,
        config_entry=None,
    ):

        super().__init__(
            hass,
            logger=_LOGGER,
            config_entry=config_entry,
            name=hub_name,
            update_interval=timedelta(
                seconds=max(int(scan_interval), MIN_SCAN_INTERVAL)
            ),
        )

        self.api = api
        self.hub_name = hub_name
        self.orgs = orgs
        self.enable_appointments = enable_appointments

        self.scan_interval = scan_interval
        self.lookahead_days = appointment_lookahead_days

        self.org_info = {}
        self.user_id = None
        self.device_id = None
        self._device_id_fetched = None
        self._auth_failed_reported = False
        self.last_success: datetime | None = None
        self.last_error: str | None = None

        self._organizations = []
        self._appointments = {}
        self._alarm_cache = {}
        self._last_slow_refresh = None
        self._slow_task: asyncio.Task | None = None
        self._slow_failures = 0
        self._update_lock = asyncio.Lock()
        self._detail_error_logged: set[int] = set()
        # Details that take longer than DETAIL_WAIT_SECONDS: {org: (alarm, task)}.
        self._detail_tasks: dict[int, tuple[int, asyncio.Task]] = {}
        # Organizations whose alarm details were refused with HTTP 429.
        self._detail_limits: dict[int, GroupAlarmRateLimitError] = {}
        self._org_error_logged: set[int] = set()

        # New-alarm detection shared by both alarm paths.
        self._known_alarm_ids: list[int] = []
        self._known_seeded = False
        # IDs in the last alarm list of each organization (missing = never loaded).
        self._listed_ids: dict[int, set[int]] = {}
        # IDs in the last answer of the second path.
        self._alarmed_ids: set[int] = set()
        # Organizations whose known alarms were stored before this start.
        self._stored_orgs: set[int] = set()
        self._store = (
            known_alarms_store(hass, config_entry.entry_id) if config_entry else None
        )
        self._stored_data: dict | None = None
        # Events wait here until the entities exist and automations can run.
        self._hold_events = False
        self._held_events: list[dict] = []
        self._closed = False

        # Last successful poll per organization, and those without usable data.
        self._org_success: dict[int, datetime] = {}
        self._unavailable_orgs: set[int] = set()

        # Own answers: alarms whose answer is settled (nothing left to report).
        self._own_feedback_done: list[int] = []
        self._own_feedback_seeded = False
        # Alarms whose answer was still unknown at the start (may be an old one).
        self._own_feedback_unknown: set[int] = set()
        self._other_alarms_task: asyncio.Task | None = None
        # Feedback of duplicates of the latest alarm: {org: {alarm: feedback}}.
        self._duplicate_feedback: dict[int, dict[int, list]] = {}

        # Second alarm path (GET /alarms/alarmed).
        self._alarmed_seeded = False
        self.alarmed_scan_interval = max(int(alarmed_scan_interval or 0), 0)
        self._alarmed_unsub = None
        self._alarmed_running = False
        self._alarmed_failures = 0
        self._alarmed_pause_until = None
        self._list_failures = 0
        self.alarmed_stats = {
            "enabled": self.alarmed_scan_interval > 0,
            "interval": self.alarmed_scan_interval,
            "polls": 0,
            "errors": 0,
            "last_error": None,
            "last_success": None,
            "detections": 0,
            "last_detection": None,
        }
        self.list_stats = {"detections": 0, "last_detection": None}

    def _create_background_task(self, target, name: str) -> asyncio.Task:
        name = f"GroupAlarm {self.hub_name} {name}"
        if self.config_entry:
            return self.config_entry.async_create_background_task(
                self.hass, target, name=name
            )
        return self.hass.async_create_background_task(target, name=name)

    # ------------------------------------------------------------------
    # Availability per organization
    # ------------------------------------------------------------------

    def is_org_available(self, org_id: int) -> bool:
        return self.data is not None and org_id not in self._unavailable_orgs

    def _update_unavailable_orgs(self, now: datetime) -> bool:
        """Mark organizations without recent data. Returns True on a change."""

        grace = timedelta(seconds=max(GRACE_SECONDS, 3 * int(self.scan_interval)))
        unavailable = {
            org_id
            for org_id in self.orgs
            if (last := self._org_success.get(org_id)) is None or now - last > grace
        }
        changed = unavailable != self._unavailable_orgs
        self._unavailable_orgs = unavailable
        return changed

    # ------------------------------------------------------------------
    # Known alarms across restarts
    # ------------------------------------------------------------------

    async def async_load_known_alarms(self) -> None:
        """Load the alarm IDs known before the start and hold back events."""

        self._hold_events = True

        try:
            data = await self._store.async_load()
            known = [int(i) for i in data["alarm_ids"]] if data else []
            orgs = {int(i) for i in data["organizations"]} if data else set()
        except Exception as err:  # alarms matter more than this file
            _LOGGER.warning("Loading the known GroupAlarm alarms failed: %s", err)
            return

        self._known_alarm_ids = known
        self._stored_orgs = orgs
        self._stored_data = data

    def _known_alarms_data(self) -> dict:
        # An event that is still waiting must be repeated after another restart.
        held = {event["alarm_id"] for event in self._held_events}
        return {
            "alarm_ids": [i for i in self._known_alarm_ids if i not in held],
            "organizations": sorted(
                org_id
                for org_id in self.orgs
                if org_id in self._listed_ids or org_id in self._stored_orgs
            ),
        }

    @callback
    def _async_schedule_save(self) -> None:
        data = self._known_alarms_data()
        if self._store and not self._closed and data != self._stored_data:
            self._stored_data = data
            self._store.async_delay_save(self._known_alarms_data, 1)

    async def async_save_known_alarms(self) -> None:
        """Save at once and stop detecting alarms (the integration is unloaded).

        The next coordinator continues with the saved alarms. A request that is
        still running must not report the same alarm as well.
        """

        self._closed = True

        if self._store:
            await self._store.async_save(self._known_alarms_data())

    @callback
    def async_release_events(self):
        """Fire held events as soon as automations can react to them."""

        if self.hass.state is CoreState.running:
            self._async_fire_held_events()
            return lambda: None

        unsubs = []

        @callback
        def started(_hass) -> None:
            unsubs.append(
                async_call_later(
                    self.hass, STARTED_DELAY_SECONDS, self._async_fire_held_events
                )
            )

        unsubs.append(async_at_started(self.hass, started))

        @callback
        def cancel() -> None:
            for unsub in unsubs:
                unsub()

        return cancel

    @callback
    def _async_fire_held_events(self, _now=None) -> None:
        self._hold_events = False
        held, self._held_events = self._held_events, []

        for event in held:
            alarm = self.get_alarm_by_id(event["alarm_id"])
            if alarm is None or is_alarm_active(alarm):
                self.hass.bus.async_fire(EVENT_NEW_ALARM, event)

        self._async_schedule_save()

    # ------------------------------------------------------------------
    # New-alarm event
    # ------------------------------------------------------------------

    def _seed_known_alarms(self, alarm_ids) -> None:
        for alarm_id in alarm_ids:
            if alarm_id and alarm_id not in self._known_alarm_ids:
                self._known_alarm_ids.append(alarm_id)
        self._known_seeded = True

    def _trim_known_alarms(self) -> None:
        """Forget the oldest alarms, but none that GroupAlarm still reports."""

        excess = len(self._known_alarm_ids) - KNOWN_ALARMS_MAX
        if excess <= 0:
            return

        reported = self._alarmed_ids.union(*self._listed_ids.values())
        for alarm_id in self._known_alarm_ids[:-1]:
            if excess and alarm_id not in reported:
                self._known_alarm_ids.remove(alarm_id)
                excess -= 1

    @callback
    def _async_handle_new_alarm(self, alarm: dict, source: str) -> bool:
        """Fire EVENT_NEW_ALARM once per alarm, whichever path sees it first.

        Returns True when the alarm was new.
        """

        alarm_id = alarm.get("id")
        org_id = alarm.get("organizationID")

        if self._closed or not alarm_id or alarm_id in self._known_alarm_ids:
            return False

        self._known_alarm_ids.append(alarm_id)
        self._trim_known_alarms()

        if not is_alarm_active(alarm):
            # Seen for the first time but already closed (e.g. HA was down).
            return False

        stats = self.alarmed_stats if source == "alarmed" else self.list_stats
        stats["detections"] += 1
        stats["last_detection"] = datetime.now(UTC).isoformat()

        org = self.org_info.get(org_id, {})

        event = {
            "alarm_id": alarm_id,
            "organization_id": org_id,
            "organization_name": org.get("name"),
            "keyword": alarm_keyword(alarm),
            "message": alarm.get("message"),
            "what3words": find_what3words(alarm.get("message")),
            "alarm_groups": alarm_groups(alarm.get("alarmResources")),
            "start_date": alarm.get("startDate"),
            "source": source,
        }

        if self._hold_events:
            self._held_events.append(event)
        else:
            self.hass.bus.async_fire(EVENT_NEW_ALARM, event)

        self._async_schedule_save()

        _LOGGER.info(
            "New GroupAlarm alarm %s for organization %s (detected via %s)",
            alarm_id,
            org_id,
            source,
        )

        return True

    # ------------------------------------------------------------------
    # Own-feedback event
    # ------------------------------------------------------------------

    @callback
    def _async_handle_own_feedback(
        self, org_id: int, alarm: dict, latest: bool, silent: bool = False
    ) -> None:
        """Fire EVENT_OWN_FEEDBACK once per running alarm that was answered."""

        alarm_id = alarm.get("id")
        own = alarm.get("selfFeedback") or {}

        if own.get("state") == "UNKNOWN":
            if silent:
                self._own_feedback_unknown.add(alarm_id)
        elif alarm_id in self._own_feedback_unknown:
            self._own_feedback_unknown.discard(alarm_id)
            silent = True

        if (
            not alarm_id
            or alarm_id in self._own_feedback_done
            or own.get("state") != "RESPONDED"
        ):
            return

        self._own_feedback_done.append(alarm_id)
        del self._own_feedback_done[:-KNOWN_ALARMS_MAX]

        if silent or not is_alarm_active(alarm):
            return

        self.hass.bus.async_fire(
            EVENT_OWN_FEEDBACK,
            {
                "alarm_id": alarm_id,
                "organization_id": org_id,
                "organization_name": self.org_info.get(org_id, {}).get("name"),
                "response": bool(own.get("feedback")),
                "keyword": alarm_keyword(alarm),
                "message": alarm.get("message"),
                "start_date": alarm.get("startDate"),
                "latest": latest,
            },
        )

    @callback
    def _async_check_own_feedback(self, organizations: dict) -> None:
        """Look for own answers on the latest and on other running alarms."""

        silent = not self._own_feedback_seeded
        self._own_feedback_seeded = True
        others = []

        for org_id, org_data in organizations.items():
            latest = org_data.get("latest_alarm")
            if latest:
                self._async_handle_own_feedback(
                    org_id, latest, latest=True, silent=silent
                )

            # Duplicates of the latest alarm are loaded as long as they run,
            # because their answers count, too. Others only until answered.
            duplicates = self._duplicate_ids(org_data)
            self._duplicate_feedback[org_id] = {
                alarm_id: feedback
                for alarm_id, feedback in self._duplicate_feedback.get(
                    org_id, {}
                ).items()
                if alarm_id in duplicates
            }

            candidates = [
                (org_id, alarm["id"])
                for alarm in (org_data.get("alarms") or [])[1:]
                if isinstance(alarm, dict)
                and alarm.get("id")
                and (
                    alarm["id"] in duplicates
                    or alarm["id"] not in self._own_feedback_done
                )
                and is_alarm_active(alarm)
                and (age := alarm_age_seconds(alarm)) is not None
                and age <= OTHER_ALARMS_MAX_AGE
            ]
            candidates.sort(key=lambda item: item[1] not in duplicates)
            others.extend(candidates[:OTHER_ALARMS_MAX])

        if not others or (
            self._other_alarms_task and not self._other_alarms_task.done()
        ):
            return

        # In the background: extra requests must never delay a new alarm.
        self._other_alarms_task = self._create_background_task(
            self._async_check_other_alarms(others, silent),
            "other running alarms",
        )

    async def _async_check_other_alarms(
        self, others: list[tuple[int, int]], silent: bool
    ) -> None:
        """Load running alarms that are not the latest one of their organization."""

        for org_id, alarm_id in others:
            try:
                alarm = await self._async_get_details(alarm_id)
                own = self._build_self_feedback(alarm)
            except Exception as err:  # never affects the entities
                # Token errors and rate limits are handled by the normal polling.
                _LOGGER.debug(
                    "Loading details of GroupAlarm alarm %s failed: %s",
                    alarm_id,
                    str(err) or err.__class__.__name__,
                )
                if isinstance(err, (GroupAlarmAuthError, GroupAlarmRateLimitError)):
                    return
                continue

            self._async_handle_own_feedback(
                org_id,
                {**alarm, "id": alarm_id, "selfFeedback": own},
                latest=False,
                silent=silent,
            )
            self._async_store_duplicate_feedback(org_id, alarm_id, alarm)

    @staticmethod
    def _duplicate_ids(org_data: dict) -> set[int]:
        """IDs of alarms that are the latest alarm, triggered another time."""

        alarms = [a for a in org_data.get("alarms") or [] if isinstance(a, dict)]
        return {
            alarm["id"]
            for alarm in alarms[1:]
            if alarm.get("id") and is_duplicate_alarm(alarms[0], alarm)
        }

    @callback
    def _async_store_duplicate_feedback(
        self, org_id: int, alarm_id: int, alarm: dict
    ) -> None:
        """Keep the answers of a duplicate and show them if they changed."""

        org_data = (self.data or {}).get("organizations", {}).get(org_id) or {}
        feedback = alarm.get("feedback")

        if (
            self._closed
            or not isinstance(feedback, list)
            or alarm_id not in self._duplicate_ids(org_data)
        ):
            return

        stored = self._duplicate_feedback.setdefault(org_id, {})
        if stored.get(alarm_id) != feedback:
            stored[alarm_id] = feedback
            self.async_update_listeners()

    def combined_feedback(self, org_id: int) -> list[dict]:
        """Feedback of the latest alarm and its duplicates, once per member."""

        org_data = self.data["organizations"].get(org_id) or {}
        latest = org_data.get("latest_alarm") or {}
        duplicates = self._duplicate_ids(org_data)

        return merge_feedback(
            latest.get("feedback"),
            *(
                feedback
                for alarm_id, feedback in self._duplicate_feedback.get(
                    org_id, {}
                ).items()
                if alarm_id in duplicates
            ),
        )

    # ------------------------------------------------------------------
    # Second alarm path: GET /alarms/alarmed
    # ------------------------------------------------------------------

    @callback
    def async_start_alarmed_polling(self) -> None:
        if self.alarmed_scan_interval <= 0 or self._alarmed_unsub:
            return

        self._alarmed_unsub = async_track_time_interval(
            self.hass,
            self._async_poll_alarmed,
            timedelta(seconds=self.alarmed_scan_interval),
            name=f"GroupAlarm {self.hub_name} alarmed poll",
            cancel_on_shutdown=True,
        )

    @callback
    def async_stop_alarmed_polling(self) -> None:
        if self._alarmed_unsub:
            self._alarmed_unsub()
            self._alarmed_unsub = None

    async def _async_poll_alarmed(self, _now=None) -> None:
        """Poll the alarms of the token owner across all organizations.

        Runs next to the normal per-organization polling. A new alarm of a
        selected organization fires the event at once and triggers an
        immediate refresh of all entities.
        """

        if (
            self._alarmed_running
            or not self._known_seeded
            or self._auth_failed_reported
            or (
                self._alarmed_pause_until is not None
                and datetime.now(UTC) < self._alarmed_pause_until
            )
        ):
            # While the token is rejected only the normal polling keeps
            # trying; this path continues as soon as that one succeeds.
            return

        self._alarmed_running = True
        stats = self.alarmed_stats

        try:
            alarms = await self.api.get_alarmed_alarms()
        except Exception as err:  # never affects the entities
            stats["errors"] += 1
            stats["last_error"] = str(err)
            self._alarmed_failures += 1
            self._alarmed_pause_until = datetime.now(UTC) + timedelta(
                seconds=backoff_seconds(
                    max(self.alarmed_scan_interval, 1), self._alarmed_failures, err
                )
            )
            _LOGGER.debug("GroupAlarm alarmed poll failed: %s", err)
            return
        finally:
            self._alarmed_running = False
            stats["polls"] += 1

        stats["last_success"] = datetime.now(UTC).isoformat()
        self._alarmed_failures = 0
        self._alarmed_pause_until = None

        new = False
        first = not self._alarmed_seeded
        self._alarmed_seeded = True
        self._alarmed_ids = {
            alarm["id"] for alarm in alarms if isinstance(alarm, dict) and alarm.get("id")
        }

        for alarm in alarms:
            if (
                not isinstance(alarm, dict)
                or alarm.get("organizationID") not in self.orgs
                # Without a first alarm list nobody knows which ones are new.
                or alarm["organizationID"] not in self._listed_ids
            ):
                continue

            if first and _is_old_news(alarm):
                # Never closed and too old for the alarm list: not a new alarm.
                self._seed_known_alarms([alarm.get("id")])
                continue

            if self._async_handle_new_alarm(alarm, "alarmed"):
                new = True

        if new:
            # Not async_request_refresh(): its debouncer can delay the update
            # by up to 10 s, which is far too long right after a new alarm.
            await self.async_refresh()

    async def async_get_device_id(self) -> int:
        """Return the app device ID used to send alarm feedback.

        GroupAlarm requires a deviceID for every feedback. We use the main
        device of the token owner and fall back to the first active device.
        """

        now = datetime.now(UTC)

        if (
            self.device_id
            and self._device_id_fetched
            and now - self._device_id_fetched < DEVICE_ID_TTL
        ):
            return self.device_id

        device = None

        try:
            device = await self.api.get_main_device()
        except Exception as err:
            _LOGGER.debug("No main device found: %s", err)

        if not device or not device.get("id"):

            if not self.user_id:
                user = await self.api.get_user()
                self.user_id = user["id"]

            devices = await self.api.get_devices(self.user_id)
            active = [d for d in devices if d.get("active")] or devices
            device = active[0] if active else None

        if not device or not device.get("id"):
            raise Exception(
                "No GroupAlarm app device found for this account - "
                "the GroupAlarm app must be installed on at least one phone"
            )

        self.device_id = int(device["id"])
        self._device_id_fetched = now
        return self.device_id

    @callback
    def async_invalidate_device_id(self) -> None:
        """Look up the app device again on the next feedback."""

        self.device_id = None
        self._device_id_fetched = None

    def get_latest_alarm_summary(self, org_id: int) -> dict | None:
        """Latest alarm as reported by the alarm list (fresh on every poll)."""

        org_data = (self.data or {}).get("organizations", {}).get(int(org_id))

        if not org_data or not org_data.get("alarms"):
            return None

        return org_data["alarms"][0]

    def is_org_alarm_active(self, org_id: int) -> bool:
        return is_alarm_active(self.get_latest_alarm_summary(org_id))

    def get_latest_alarm_id(self, org_id: int) -> int | None:
        alarm = self.get_latest_alarm_summary(org_id)
        return alarm.get("id") if alarm else None

    def get_alarm_by_id(self, alarm_id: int) -> dict | None:
        for org_data in (self.data or {}).get("organizations", {}).values():
            for alarm in org_data.get("alarms") or []:
                if alarm.get("id") == alarm_id:
                    return alarm
        return None

    async def async_send_alarm_feedback(
        self,
        alarm_id: int,
        response: bool,
        comment: str | None = None,
        distance: int | None = None,
        duration: int | None = None,
    ) -> dict:
        """Send feedback and return what happened.

        The result dict has "result" (sent, already_answered, alarm_closed,
        error), "success" and a human readable "message".
        """

        result = {
            "alarm_id": alarm_id,
            "response": bool(response),
        }

        known = self.get_alarm_by_id(alarm_id)

        if known and not is_alarm_active(known):
            return {
                **result,
                "success": False,
                "result": RESULT_ALARM_CLOSED,
                "message": "Alarm is already closed",
            }

        try:
            device_id = await self.async_get_device_id()

            await self.api.send_alarm_feedback(
                alarm_id=alarm_id,
                device_id=device_id,
                response=response,
                distance=distance,
                duration=duration,
            )
        except Exception as err:
            status = err.status if isinstance(err, GroupAlarmApiError) else None

            if status is not None and status != 409:
                # The device may be gone (e.g. new phone): look it up again.
                self.async_invalidate_device_id()

            if status == 409:
                await self._async_refresh_alarm(alarm_id)
                return {
                    **result,
                    "success": False,
                    "result": RESULT_ALREADY_ANSWERED,
                    "message": "Feedback was already given and cannot be changed",
                }

            # After a timeout, a lost connection or a server error the feedback
            # may have been stored nevertheless: look before reporting an error.
            stored = None
            if isinstance(err, (TimeoutError, aiohttp.ClientError)) or (
                status is not None and status >= 500
            ):
                stored = await self._async_get_stored_answer(alarm_id)

            if stored is None:
                return {
                    **result,
                    "success": False,
                    "result": RESULT_ERROR,
                    "message": str(err) or err.__class__.__name__,
                }

            if stored is not bool(response):
                await self._async_refresh_alarm(alarm_id)
                return {
                    **result,
                    "success": False,
                    "result": RESULT_ALREADY_ANSWERED,
                    "message": "Feedback was already given and cannot be changed",
                }

        # Certainly given now and not before the start.
        self._own_feedback_unknown.discard(alarm_id)

        if comment:
            # GroupAlarm accepts a comment right after the feedback with 200,
            # but drops it if the feedback is not stored yet. Wait briefly.
            await asyncio.sleep(COMMENT_DELAY_SECONDS)
            try:
                await self.api.send_alarm_comment(
                    alarm_id=alarm_id,
                    device_id=device_id,
                    comment=comment,
                )
            except Exception as err:  # feedback itself already succeeded
                _LOGGER.warning("Sending GroupAlarm comment failed: %s", err)

        await self._async_refresh_alarm(alarm_id)

        return {
            **result,
            "success": True,
            "result": RESULT_SENT,
            "message": "Feedback sent",
        }

    async def _async_refresh_alarm(self, alarm_id: int) -> None:
        """Refresh with fresh alarm details, so selfFeedback is up to date."""

        for cached in self._alarm_cache.values():
            if cached["id"] == alarm_id:
                cached["stale"] = True

        for org_id, (loading_id, task) in list(self._detail_tasks.items()):
            if loading_id == alarm_id:
                # Requested before the change, so its answer may be outdated.
                del self._detail_tasks[org_id]
                task.cancel()

        await self.async_refresh()

    async def _async_get_stored_answer(self, alarm_id: int) -> bool | None:
        """Own answer GroupAlarm has stored for an alarm, None without one."""

        await asyncio.sleep(COMMENT_DELAY_SECONDS)

        try:
            own = self._build_self_feedback(await self._async_get_details(alarm_id))
        except Exception as err:
            _LOGGER.debug("Checking the feedback of alarm %s failed: %s", alarm_id, err)
            return None

        return bool(own["feedback"]) if own["state"] == "RESPONDED" else None

    async def _async_get_details(self, alarm_id: int) -> dict:
        """Details of an alarm, an error if they are of no or another alarm."""

        alarm = await self.api.get_alarm(alarm_id)
        if not isinstance(alarm, dict) or alarm.get("id") != alarm_id:
            raise ValueError("GroupAlarm returned no details of this alarm")
        return alarm

    def _build_self_feedback(self, alarm: dict):
        """Berechnet eigenes Feedback aus Alarmdaten"""

        if not alarm:
            return {
                "feedback": False,
                "state": "NO_ALARM",
                "responseTime": None,
                "duration": None,
                "comment": None,
            }

        feedback_list = alarm.get("feedback")
        user_id = self.user_id

        if not user_id or not isinstance(feedback_list, list):
            return {
                "feedback": False,
                "state": "UNKNOWN",
                "responseTime": None,
                "duration": None,
                "comment": None,
            }

        for entry in feedback_list:
            if isinstance(entry, dict) and entry.get("userID") == user_id:
                return {
                    "feedback": entry.get("feedback", False),
                    "state": entry.get("state", "UNKNOWN"),
                    "responseTime": entry.get("responseTime"),
                    "duration": entry.get("userDuration"),
                    "comment": entry.get("userComment"),
                }

        return {
            "feedback": False,
            "state": "NOT_ALARMED",
            "responseTime": None,
            "duration": None,
            "comment": None,
        }

    def _slow_refresh_due(self, now: datetime) -> bool:
        return (
            self._last_slow_refresh is None
            or now - self._last_slow_refresh >= SLOW_REFRESH_INTERVAL
        )

    async def _async_load_account(self) -> None:
        """Load the organizations and the own user."""

        organizations = await self.api.get_organizations()
        if not organizations:
            raise ValueError("GroupAlarm returned no organizations")

        user = await self.api.get_user()

        self._organizations = organizations
        self.user_id = user["id"]

        for org in self._organizations:
            self.org_info[org["id"]] = org

    @callback
    def _async_start_slow_refresh(self, now: datetime) -> None:
        """Refresh rarely changing data in the background.

        Runs after the alarms and apart from them: neither its duration nor its
        errors (not even a rejected token) can affect the alarm polling.
        """

        if not self._slow_refresh_due(now) or (
            self._slow_task and not self._slow_task.done()
        ):
            return

        # The first update has just loaded the account itself.
        account = self._last_slow_refresh is not None

        if not account and not self.enable_appointments:
            self._last_slow_refresh = now
            return

        self._slow_task = self._create_background_task(
            self._async_refresh_slow_data(now, account),
            "organizations and appointments",
        )

    async def _async_refresh_slow_data(self, now: datetime, account: bool) -> None:
        """Refresh organizations, user and appointments, keeping old data on errors."""

        errors = []

        if account:
            try:
                await self._async_load_account()
            except Exception as err:
                errors.append(err)

        limited = any(isinstance(err, GroupAlarmRateLimitError) for err in errors)

        if self.enable_appointments and not limited:
            errors.extend(await self._async_refresh_appointments(now))

        if not errors:
            self._slow_failures = 0
            self._last_slow_refresh = now
            return

        self._slow_failures += 1
        _LOGGER.log(
            logging.WARNING if self._slow_failures == 1 else logging.DEBUG,
            "Refreshing GroupAlarm organizations/appointments failed, "
            "keeping previous data: %s",
            "; ".join(str(err) or err.__class__.__name__ for err in errors),
        )

        delay = min(
            SLOW_REFRESH_RETRY * 2 ** min(self._slow_failures - 1, 10),
            SLOW_REFRESH_INTERVAL,
        )
        for err in errors:
            if isinstance(err, GroupAlarmRateLimitError) and err.retry_after:
                delay = max(
                    delay, timedelta(seconds=min(err.retry_after, MAX_RETRY_AFTER))
                )
        self._last_slow_refresh = now - SLOW_REFRESH_INTERVAL + delay

    async def _async_refresh_appointments(self, now: datetime) -> list[Exception]:
        """Load the appointments per organization. Returns the errors."""

        start = now.isoformat()
        end = (now + timedelta(days=self.lookahead_days)).isoformat()
        errors = []

        # Organizations with an error keep their previous appointments.
        for org_id in self.orgs:
            try:
                self._appointments[org_id] = await self._async_fetch_appointments(
                    org_id, start, end
                )
            except Exception as err:
                errors.append(err)
                if isinstance(err, GroupAlarmRateLimitError):
                    break

        if self.data is not None:
            self.data["appointments"] = dict(self._appointments)
            self.async_update_listeners()

        return errors

    async def _async_fetch_appointments(self, org_id: int, start: str, end: str):

        appointments = await self.api.get_appointments(
            start=start,
            end=end,
            org_id=org_id,
        )

        previous = {
            (a.get("id"), a.get("startDate")): a
            for a in self._appointments.get(org_id, [])
        }
        cleaned = []

        for a in appointments:

            try:
                # Without a timestamp GroupAlarm returns the first occurrence of
                # a recurring appointment, with the answers given for that one.
                full = await self.api.get_appointment(
                    a["id"], a.get("startDate") if a.get("recurrence") else None
                )

                participants = full.get("participants", [])

                is_participant = False
                feedback_value = None

                for p in participants:
                    if p.get("userID") == self.user_id:
                        is_participant = True
                        feedback_value = p.get("feedback", 0)
                        break

                if not is_participant:
                    continue

                if feedback_value == 2:
                    continue

                name = a.get("name", "")

                a["display_name"] = (
                    f"[?] {name}" if feedback_value == 0 else name
                )

                cleaned.append(a)

            except (GroupAlarmAuthError, GroupAlarmRateLimitError):
                # Affects all appointments: keep the previous ones and retry.
                raise
            except Exception as err:
                if not isinstance(a, dict):
                    continue
                _LOGGER.debug("Loading appointment %s failed: %s", a.get("id"), err)
                if known := previous.get((a.get("id"), a.get("startDate"))):
                    cleaned.append(known)
                continue

        return cleaned

    async def _async_fetch_latest_alarm(self, org_id: int, alarms: list, now: datetime):
        """Return the latest alarm with details, reusing the cache when possible.

        Details (incl. feedback of all members) are only fetched again when a
        new alarm appears, while the alarm is active, when the alarm list
        reports a changed end date, or on the slow refresh.
        """

        if not alarms:
            self._alarm_cache.pop(org_id, None)
            return None

        alarm_id = alarms[0].get("id")
        cached = self._alarm_cache.get(org_id)

        if (
            cached
            and cached["id"] == alarm_id
            and not cached.get("stale")
            # The cached details may still be from while the alarm was running
            # (no endDate yet). Refetch as soon as the list reports another end
            # date, otherwise the alarm would look active until the cache expires.
            and cached.get("list_end_date") == alarms[0].get("endDate")
            and not is_alarm_active(alarms[0])
            and now - cached["fetched"] < SLOW_REFRESH_INTERVAL
        ):
            return cached["alarm"]

        try:
            latest_alarm = await self._async_get_details(alarm_id)
        except Exception as err:
            # The alarm list was fine, so the token is, too: do not hold back
            # the alarm because its details could not be loaded. Use the
            # previous details of this alarm or else its list entry, and try
            # again on the next poll (later if GroupAlarm asks to slow down).
            if isinstance(err, GroupAlarmRateLimitError):
                self._detail_limits[org_id] = err
            _LOGGER.log(
                logging.DEBUG
                if alarm_id in self._detail_error_logged
                else logging.WARNING,
                "Loading details of GroupAlarm alarm %s failed: %s",
                alarm_id,
                str(err) or err.__class__.__name__,
            )
            self._detail_error_logged.add(alarm_id)

            if cached and cached["id"] == alarm_id:
                return cached["alarm"]

            return self._alarm_from_list(alarms[0])

        self._detail_error_logged.discard(alarm_id)
        latest_alarm["selfFeedback"] = self._build_self_feedback(latest_alarm)
        latest_alarm["detailsLoaded"] = (
            latest_alarm["selfFeedback"]["state"] != "UNKNOWN"
        )

        self._alarm_cache[org_id] = {
            "id": alarm_id,
            "alarm": latest_alarm,
            "list_end_date": alarms[0].get("endDate"),
            "fetched": now,
        }

        return latest_alarm

    def _alarm_from_list(self, alarm: dict) -> dict:
        """Entry of the alarm list in place of the details.

        Without a feedback list the own answer is UNKNOWN. detailsLoaded tells
        automations to wait for it instead of taking it as an answer.
        """

        alarm = {"feedback": None, **alarm, "detailsLoaded": False}
        alarm["selfFeedback"] = self._build_self_feedback(alarm)
        return alarm

    async def _async_load_latest_alarm(
        self, org_id: int, alarms: list, now: datetime
    ) -> dict | None:
        """Details of the latest alarm, or what is known while they are slow.

        Slow details are loaded in the background. They must not hold back this
        alarm, the other organizations or the next poll.
        """

        alarm_id = alarms[0].get("id") if alarms else None
        loading_id, task = self._detail_tasks.get(org_id, (None, None))

        if task and loading_id != alarm_id:
            del self._detail_tasks[org_id]
            task.cancel()
            task = None

        if task is None:
            task = self._create_background_task(
                self._async_fetch_latest_alarm(org_id, alarms, now),
                f"details of alarm {alarm_id}",
            )
            # Known from the start, so a new own answer can discard it.
            self._detail_tasks[org_id] = (alarm_id, task)
            await asyncio.wait({task}, timeout=DETAIL_WAIT_SECONDS)

            if not task.done():
                task.add_done_callback(
                    lambda done: self._async_details_loaded(org_id, alarm_id, done)
                )
            elif self._detail_tasks.get(org_id) == (alarm_id, task):
                del self._detail_tasks[org_id]
                if not task.cancelled():
                    return task.result()

        return self._latest_alarm_so_far(org_id, alarms)

    def _latest_alarm_so_far(self, org_id: int, alarms: list) -> dict | None:
        """Loaded details of the latest alarm, else its entry in the list."""

        if not alarms:
            return None

        cached = self._alarm_cache.get(org_id)
        if cached and cached["id"] == alarms[0].get("id"):
            return cached["alarm"]

        return self._alarm_from_list(alarms[0])

    @callback
    def _async_details_loaded(
        self, org_id: int, alarm_id: int, task: asyncio.Task
    ) -> None:
        """Show details that arrived after the update of their organization."""

        if self._detail_tasks.get(org_id) != (alarm_id, task):
            return

        del self._detail_tasks[org_id]

        if task.cancelled() or task.exception() or self._closed:
            return

        if alarm_id is None or self.get_latest_alarm_id(org_id) != alarm_id:
            return

        org_data = {
            **self.data["organizations"][org_id],
            "latest_alarm": task.result(),
        }
        self.data = {
            **self.data,
            "organizations": {**self.data["organizations"], org_id: org_data},
        }
        self.async_update_listeners()
        self._async_check_own_feedback({org_id: org_data})

    async def _async_fetch_org(self, org_id: int, now: datetime) -> dict:
        alarms = await self.api.get_alarms(org_id)
        org_data = {
            "alarms": alarms,
            "latest_alarm": await self._async_load_latest_alarm(org_id, alarms, now),
        }

        if (
            self.data is not None
            and alarms
            and alarms[0].get("id") != self.get_latest_alarm_id(org_id)
        ):
            # Another alarm than before: show it at once, without waiting for
            # the other organizations.
            self._async_publish_org(org_id, org_data)

        return org_data

    @callback
    def _async_publish_org(self, org_id: int, org_data: dict) -> None:
        """Show the data of one organization while the update still runs."""

        now = datetime.now(UTC)
        self._org_success[org_id] = now
        self._update_unavailable_orgs(now)
        self.data = {
            **self.data,
            "organizations": {**self.data["organizations"], org_id: org_data},
        }
        self.async_update_listeners()
        self._detect_new_alarms_from_lists({org_id: org_data})

    def _detect_new_alarms_from_lists(self, organizations: dict) -> None:
        """First path: new alarm IDs in the per-organization alarm lists."""

        for org_id, org_data in organizations.items():
            alarms = org_data.get("alarms") or []
            previous = self._listed_ids.get(org_id)
            self._listed_ids[org_id] = {alarm.get("id") for alarm in alarms}

            latest = dict(org_data.get("latest_alarm") or (alarms[0] if alarms else {}))
            latest.setdefault("organizationID", org_id)

            if previous is None:
                # Do not fire for alarms that already existed at startup, except
                # for those that started since the known alarms were stored.
                missed = [
                    alarm
                    for alarm in alarms
                    if org_id in self._stored_orgs
                    and alarm.get("id") not in self._known_alarm_ids
                    and not _is_old_news(alarm)
                ]
                self._seed_known_alarms(
                    alarm.get("id") for alarm in alarms if alarm not in missed
                )
                for alarm in reversed(missed):
                    self._async_handle_new_alarm(
                        latest
                        if alarm is alarms[0]
                        else {"organizationID": org_id, **alarm},
                        "alarm_list",
                    )
                continue

            if not alarms:
                continue

            # Several alarms may have started since the last poll. Only look at
            # those above the first one of the previous list: an old alarm can
            # move up into the list when another one is deleted. An alarm that
            # only the second path has seen so far must not end the search.
            newer = []
            for alarm in alarms:
                if alarm.get("id") in previous:
                    break
                newer.append(alarm)

            for alarm in reversed(newer[1:]):
                self._async_handle_new_alarm(
                    {"organizationID": org_id, **alarm}, "alarm_list"
                )

            self._async_handle_new_alarm(latest, "alarm_list")

    async def _async_update_data(self):
        """Fetch data from GroupAlarm.

        Alarms are polled on every update (1 request per organization while
        idle, 2 while an alarm is new or active). Organizations, the user and
        appointments are refreshed only every SLOW_REFRESH_INTERVAL, in the
        background, so that a short scan interval does not flood the API.
        """

        # The alarmed path and the feedback refresh at once, possibly while a
        # scheduled poll is still running. One at a time, so an older answer
        # can never overwrite a newer one.
        async with self._update_lock:
            return await self._async_update_data_locked()

    async def _async_update_data_locked(self):
        try:
            now = datetime.now(UTC)

            if self.user_id is None:
                # Without the own user the own answer to an alarm is unknown.
                await self._async_load_account()

            result = {"organizations": {}}

            # Always poll the selected organizations, even if the (rarely
            # refreshed) organization list is incomplete.
            org_ids = list(self.orgs)

            # Query the organizations in parallel (shorter reaction time with
            # several organizations, and one slow organization does not delay
            # the others). An error of one organization does not affect the
            # others; it is only raised when none of them could be loaded.
            fetched = await asyncio.gather(
                *(self._async_fetch_org(org_id, now) for org_id in org_ids),
                return_exceptions=True,
            )

            errors = {}
            loaded = {}

            for org_id, item in zip(org_ids, fetched, strict=True):
                if isinstance(item, Exception):
                    errors[org_id] = item
                elif isinstance(item, BaseException):
                    raise item
                else:
                    # Slow details may have arrived in the meantime.
                    item["latest_alarm"] = self._latest_alarm_so_far(
                        org_id, item["alarms"]
                    )
                    loaded[org_id] = item

            if errors and not loaded:
                raise next(
                    (e for e in errors.values() if isinstance(e, GroupAlarmAuthError)),
                    next(iter(errors.values())),
                )

            for org_id in loaded:
                self._org_success[org_id] = now
            self._update_unavailable_orgs(now)

            previous = (self.data or {}).get("organizations", {})
            for org_id in org_ids:
                if org_id in loaded:
                    result["organizations"][org_id] = loaded[org_id]
                elif org_id in previous:
                    result["organizations"][org_id] = previous[org_id]

            self._log_org_errors(errors)

            self._detect_new_alarms_from_lists(loaded)
            self._async_check_own_feedback(loaded)
            self._async_schedule_save()

            self._async_auth_ok()
            self.last_success = datetime.now(UTC)
            self.last_error = (
                "; ".join(
                    f"{self.org_info.get(org_id, {}).get('name') or org_id}: "
                    f"{str(err) or err.__class__.__name__}"
                    for org_id, err in errors.items()
                )
                or None
            )

            # Only a rate limit slows down the organizations that still work.
            limit = next(
                (
                    e
                    for e in (*errors.values(), *self._detail_limits.values())
                    if isinstance(e, GroupAlarmRateLimitError)
                ),
                None,
            )
            self._detail_limits = {}
            self._list_failures = self._list_failures + 1 if limit else 0
            base = max(int(self.scan_interval), MIN_SCAN_INTERVAL)
            self.update_interval = timedelta(
                seconds=max(base, backoff_seconds(base, self._list_failures, limit))
            )

            self._async_start_slow_refresh(now)
            result["appointments"] = dict(self._appointments)

            return result

        except Exception as err:
            auth = isinstance(err, GroupAlarmAuthError)
            self.last_error = "auth" if auth else str(err) or err.__class__.__name__

            if auth and self._count_auth_failure() >= AUTH_FAILURES_MAX:
                if self.data is None:
                    # During setup Home Assistant itself requests the new login.
                    self._async_report_auth_failed()
                    raise ConfigEntryAuthFailed(
                        "GroupAlarm rejected the API token, please re-authenticate"
                    ) from err

                # Request a new login, but keep trying: if the token is
                # accepted again, everything continues without the user.
                self._async_report_auth_failed(start_reauth=True)

            self._list_failures += 1
            base = max(int(self.scan_interval), MIN_SCAN_INTERVAL)
            self.update_interval = timedelta(
                seconds=max(base, backoff_seconds(base, self._list_failures, err))
            )

            if self._update_unavailable_orgs(datetime.now(UTC)) and self.data:
                # Home Assistant only reports the first failed update.
                self.async_update_listeners()

            if auth:
                raise UpdateFailed("GroupAlarm rejected the API token") from err
            raise UpdateFailed(self.last_error) from err

    def _log_org_errors(self, errors: dict) -> None:
        """Log once when an organization starts failing while others work."""

        for org_id, err in errors.items():
            if org_id not in self._org_error_logged:
                _LOGGER.warning(
                    "Loading GroupAlarm organization %s failed: %s",
                    org_id,
                    str(err) or err.__class__.__name__,
                )
        self._org_error_logged = set(errors)

    # ------------------------------------------------------------------
    # Rejected token
    # ------------------------------------------------------------------

    def _count_auth_failure(self) -> int:
        failures = self.hass.data.setdefault(DATA_AUTH_FAILURES, {})
        key = self.config_entry.entry_id if self.config_entry else self.hub_name
        failures[key] = failures.get(key, 0) + 1
        return failures[key]

    @callback
    def _async_auth_ok(self) -> None:
        """The token works (again): forget rejections and the login request."""

        entry = self.config_entry
        key = entry.entry_id if entry else self.hub_name
        self.hass.data.get(DATA_AUTH_FAILURES, {}).pop(key, None)

        if self._auth_failed_reported and entry is not None:
            for flow in list(entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})):
                self.hass.config_entries.flow.async_abort(flow["flow_id"])

        self._auth_failed_reported = False
        self._async_clear_auth_issue()

    @callback
    def _async_report_auth_failed(self, start_reauth: bool = False) -> None:
        """Fire EVENT_AUTH_FAILED once until the token works again."""

        if self._auth_failed_reported:
            return

        self._auth_failed_reported = True

        entry = self.config_entry
        if entry is not None:
            if start_reauth:
                entry.async_start_reauth(self.hass)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"auth_failed_{entry.entry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="auth_failed",
                translation_placeholders={"title": entry.title},
            )
        self.hass.bus.async_fire(
            EVENT_AUTH_FAILED,
            {
                "entry_id": entry.entry_id if entry else None,
                "title": entry.title if entry else self.hub_name,
            },
        )

    @callback
    def _async_clear_auth_issue(self) -> None:
        """Remove the repair issue once the token works again."""

        entry = self.config_entry
        if entry is not None:
            ir.async_delete_issue(self.hass, DOMAIN, f"auth_failed_{entry.entry_id}")
