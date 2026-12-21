import base64
import datetime
import functools
import gzip
import hashlib
import io
import json
import logging
import typing

from django.conf import settings
from google.oauth2 import service_account
from googleapiclient.discovery import build as google_build
from googleapiclient.errors import HttpError as GoogleHttpError

from apps.common.models import Event
from apps.project.models import Deadline
from main import config
from main.logging import log_extra
from utils.common import reverse_admin_panel

if typing.TYPE_CHECKING:
    from googleapiclient._apis.calendar.v3.schemas import (  # type: ignore[reportMissingModuleSource]
        Event as CalendarEvent,
    )

logger = logging.getLogger(__name__)


GoogleCalendarShareRoleType = typing.Literal["owner", "reader", "writer", "freeBusyReader"]


class GoogleCalendarInitialisationError(Exception): ...


CALENDAR_FALLBACK_COLOR_ID = "8"  # #e1e1e1
CALENDAR_COLOR_ID_MAPPING = {
    # Events - type
    (Event, Event.Type.HOLIDAY): "10",  # #51b749
    (Event, Event.Type.RETREAT): "3",  # #dbadff
    (Event, Event.Type.MISC): "8",  # #e1e1e1
    # Deadlines - is_external
    (Deadline, True): "11",  # #dc2127
    (Deadline, False): "4",  # #ff887c
}


CALENDAR_FALLBACK_EMOJI = "❓"
CALENDAR_EMOJI_MAPPING = {
    # Events - type
    (Event, Event.Type.HOLIDAY): "🏖️",
    (Event, Event.Type.RETREAT): "🎉",
    (Event, Event.Type.MISC): "💼",
    # Deadlines - is_external
    (Deadline, True): "🎯",
    (Deadline, False): "📌",
}


GOOGLE_EVENT_GONE_STATUSES = (404, 410)
GOOGLE_EVENT_ID_TAKEN_STATUS = 409

GOOGLE_CALENDAR_EVENT_ID_PREFIX = "timur"
GOOGLE_CALENDAR_EVENT_ID_ENVIRONMENT_LENGTH = 8
# Google event ids use the base32hex characters `a-v` and `0-9` only
GOOGLE_CALENDAR_EVENT_ID_KINDS: dict[type[Event] | type[Deadline], str] = {
    Event: "event",
    Deadline: "deadline",
}


def google_calendar_environment_id() -> str:
    """
    A short id of this environment: the start of the lowercase base32hex SHA-256 of `APP_DOMAIN`
    """
    digest = hashlib.sha256(settings.APP_DOMAIN.geturl().encode()).digest()
    return base64.b32hexencode(digest).decode().lower().rstrip("=")[:GOOGLE_CALENDAR_EVENT_ID_ENVIRONMENT_LENGTH]


def google_calendar_row_event_id(model: type[Event] | type[Deadline], pk: int) -> str:
    """
    The Google Calendar event id of a row, e.g. `timur0123abcddeadline42`: the same for every insert of the row, so
    Google recognises a repeated insert. The environment id keeps apart environments that share a calendar and hold
    the same pks, e.g. ones restored from one dump. A pk belongs to one row (a restore keeps the row's pk)
    """
    return f"{GOOGLE_CALENDAR_EVENT_ID_PREFIX}{google_calendar_environment_id()}{GOOGLE_CALENDAR_EVENT_ID_KINDS[model]}{pk}"


class GoogleServiceAccount:
    def __init__(self):
        # Create a Google Calendar service
        self.service_account = self._load_service_account()

    @staticmethod
    @functools.cache
    def _load_service_account():
        logger.info("Loading GOOGLE_CREDENTIALS_B64_GZ")
        assert config.GOOGLE_CREDENTIALS_B64_GZ is not None  # TODO: Better error handling
        gzipped_bytes = base64.b64decode(config.GOOGLE_CREDENTIALS_B64_GZ)
        with gzip.GzipFile(fileobj=io.BytesIO(gzipped_bytes)) as f:
            json_bytes = f.read()
            service_account_key = json.loads(json_bytes.decode("utf-8"))

        credentials = service_account.Credentials.from_service_account_info(
            service_account_key,
            scopes=["https://www.googleapis.com/auth/calendar"],
        )

        # Create a Google Calendar service
        return google_build("calendar", "v3", credentials=credentials)

    def list_calendar(self):
        calendar_list = self.service_account.calendarList().list().execute()
        return calendar_list.get("items", [])

    def delete_calendar(self, calendar_id) -> bool:
        try:
            self.service_account.calendars().delete(calendarId=calendar_id).execute()
            logger.info("Calendar with ID '%s' has been deleted", calendar_id)
            return True
        except Exception:
            logger.error(
                "Failed to delete calendar",
                exc_info=True,
                extra=log_extra({"calendar ID": calendar_id}),
            )
        return False

    def create_calendar(self):
        calendar = {
            "summary": f"Timur - {config.APP_ENVIRONMENT}",
            "timeZone": config.TIME_ZONE,
        }
        return (
            self.service_account.calendars()
            .insert(
                body=calendar,  # type: ignore[reportArgumentType]
            )
            .execute()
        )

    def share_calendar(
        self,
        calendar_id: str,
        email: str,
        role: GoogleCalendarShareRoleType,
    ) -> bool:
        rule = {
            "scope": {
                "type": "user",
                "value": email,
            },
            "role": role,
        }

        try:
            created_rule = (
                self.service_account.acl()
                .insert(
                    calendarId=calendar_id,
                    body=rule,  # type: ignore[reportArgumentType]
                )
                .execute()
            )
            logger.info("Shared calendar with %s as %s Rule ID: %s", email, role, created_rule.get("id"))
            return True
        except Exception:
            logger.error(
                "Error sharing calendar",
                extra=log_extra({"email": email, "role": role}),
                exc_info=True,
            )
        return False


class GoogleCalendar:
    def __init__(self):
        if config.GOOGLE_CALENDAR_ID is None:
            raise GoogleCalendarInitialisationError("GOOGLE_CALENDAR_ID is not defined")
        self.calendar_id = config.GOOGLE_CALENDAR_ID

        try:
            self.service = GoogleServiceAccount().service_account
        except Exception as e:
            raise GoogleCalendarInitialisationError("GOOGLE_CREDENTIALS_B64_GZ is not defined or invalid") from e

    @staticmethod
    def _generate_google_calendar_event_data(event: Event | Deadline) -> "CalendarEvent":
        # NOTE: Google calendar will create event till end_date - 1 day
        end_date = event.end_date + datetime.timedelta(days=1)

        # Allowed attributes https://developers.google.com/calendar/api/v3/reference/events
        if isinstance(event, Event):
            map_key = (Event, event.type)
            emoji_icon = CALENDAR_EMOJI_MAPPING.get(map_key, CALENDAR_FALLBACK_EMOJI)
            color_id = CALENDAR_COLOR_ID_MAPPING.get(map_key, CALENDAR_FALLBACK_COLOR_ID)

            name = f"{emoji_icon} {event.name}"
            start_date = event.start_date
        else:
            map_key = (Deadline, event.is_external)
            emoji_icon = CALENDAR_EMOJI_MAPPING.get(map_key, CALENDAR_FALLBACK_EMOJI)
            color_id = CALENDAR_COLOR_ID_MAPPING.get(map_key, CALENDAR_FALLBACK_COLOR_ID)

            name = f"{emoji_icon} {event.display_name}"
            start_date = event.end_date  # NOTE: Range creates noise in the calendar

        description = ""
        if event.description:
            description += event.description + "\n\n"

        admin_panel_edit_url = reverse_admin_panel(event, _type="change", absolute=True)
        description += f'Need to make changes to this event? <a href="{admin_panel_edit_url}">Click here to update it</a>'

        payload: CalendarEvent = {
            "summary": name,
            "colorId": color_id,
            "description": description,
            "start": {
                "date": start_date.isoformat(),
            },
            "end": {
                "date": end_date.isoformat(),
            },
            "reminders": {"useDefault": True},
            # TODO: "eventType": "birthday|default"
        }

        if config.GOOGLE_CALENDAR_INCLUDE_DEBUG_IN_EVENT:
            description = "\n".join(
                [
                    description,
                    "\n---------------",
                    "For debugging:",
                    ("```\n" + json.dumps(payload) + "\n```"),
                ],
            )

        payload["description"] = description

        return payload

    # Add an event to Google Calendar
    def add_event(self, timur_obj: Event | Deadline):
        TimurModel = type(timur_obj)
        try:
            calendar_event_data: CalendarEvent = self._generate_google_calendar_event_data(timur_obj)

            calendar_event = (
                self.service.events()
                .insert(
                    calendarId=self.calendar_id,
                    body=calendar_event_data,
                )
                .execute()
            )
            timur_obj.google_calendar_sync_status = TimurModel.GoogleCalendarSyncStatus.SUCCESS
            timur_obj.google_calendar_event_id = calendar_event.get("id")
            timur_obj.google_calendar_html_link = calendar_event.get("htmlLink")
        except Exception:
            timur_obj.google_calendar_sync_status = timur_obj.GoogleCalendarSyncStatus.FAILURE
            logger.error(
                "Failed to add google calendar event",
                exc_info=True,
                extra=log_extra({"event_id": timur_obj.pk}),
            )
        timur_obj.save(
            update_fields=(
                "google_calendar_sync_status",
                "google_calendar_event_id",
                "google_calendar_html_link",
            ),
        )

    # Update an event in Google Calendar
    def update_event(
        self,
        timur_obj: Event | Deadline,
    ):
        TimurModel = type(timur_obj)
        try:
            calendar_event_data = (
                self.service.events()
                .get(
                    calendarId=self.calendar_id,
                    eventId=timur_obj.google_calendar_event_id,
                )
                .execute()
            )

            # Update event details
            calendar_event_data.update(
                self._generate_google_calendar_event_data(timur_obj),
            )

            updated_event = (
                self.service.events()
                .update(
                    calendarId=self.calendar_id,
                    eventId=timur_obj.google_calendar_event_id,
                    body=calendar_event_data,
                )
                .execute()
            )

            if updated_event.get("status") == "cancelled":
                # NOTE: Someone deleted the event from the calendar?
                self.add_event(timur_obj)
                return

            timur_obj.google_calendar_sync_status = TimurModel.GoogleCalendarSyncStatus.SUCCESS
            timur_obj.google_calendar_html_link = updated_event.get("htmlLink")
            assert timur_obj.google_calendar_html_link == updated_event.get("htmlLink")
            logger.info("Event updated: %s", timur_obj.google_calendar_html_link)
        except GoogleHttpError as e:
            logger.error(
                "Failed to update google calendar event [404]",
                exc_info=True,
                extra=log_extra({"event_id": timur_obj.pk}),
            )
            # NOTE: Maybe someone delete or calendar was change, trying creating new one (Auto heal)
            if e.status_code == 404:
                self.add_event(timur_obj)
                return
        except Exception:
            timur_obj.google_calendar_sync_status = TimurModel.GoogleCalendarSyncStatus.FAILURE
            logger.error(
                "Failed to update google calendar event",
                exc_info=True,
                extra=log_extra({"event_id": timur_obj.pk}),
            )
        timur_obj.save(update_fields=("google_calendar_sync_status", "google_calendar_html_link"))

    def insert_remote_event(self, timur_obj: Event | Deadline) -> "CalendarEvent":
        """
        Create the Google Calendar event of the row, with the row's own event id, and return it. Saves nothing.

        Google refuses an event id it already holds (409), also the id of a deleted event. That event is the row's: an
        earlier insert whose answer was lost, or the event of a row deleted and restored with its pk. It is updated
        and confirmed instead, so a repeated insert never makes a second event. An id that Google holds but no longer
        serves gets an event with an id from Google
        """
        event_id = google_calendar_row_event_id(type(timur_obj), timur_obj.pk)
        calendar_event_data = self._generate_google_calendar_event_data(timur_obj)
        try:
            return (
                self.service.events()
                .insert(
                    calendarId=self.calendar_id,
                    body={**calendar_event_data, "id": event_id},
                )
                .execute()
            )
        except GoogleHttpError as error:
            if error.status_code != GOOGLE_EVENT_ID_TAKEN_STATUS:
                raise
        try:
            return (
                self.service.events()
                .update(
                    calendarId=self.calendar_id,
                    eventId=event_id,
                    body={**calendar_event_data, "id": event_id, "status": "confirmed"},
                )
                .execute()
            )
        except GoogleHttpError as error:
            if error.status_code not in GOOGLE_EVENT_GONE_STATUSES:
                raise
        logger.warning("Google calendar event %s is taken but gone, creating one with an id from Google", event_id)
        return (
            self.service.events()
            .insert(
                calendarId=self.calendar_id,
                body=calendar_event_data,
            )
            .execute()
        )

    def update_remote_event(self, timur_obj: Event | Deadline) -> "CalendarEvent | None":
        """
        Update the row's Google Calendar event and return it, or None when the event is gone: deleted or cancelled in
        the calendar. Saves nothing
        """
        try:
            calendar_event_data = (
                self.service.events()
                .get(
                    calendarId=self.calendar_id,
                    eventId=timur_obj.google_calendar_event_id,
                )
                .execute()
            )
            calendar_event_data.update(self._generate_google_calendar_event_data(timur_obj))
            updated_event = (
                self.service.events()
                .update(
                    calendarId=self.calendar_id,
                    eventId=timur_obj.google_calendar_event_id,
                    body=calendar_event_data,
                )
                .execute()
            )
        except GoogleHttpError as error:
            if error.status_code in GOOGLE_EVENT_GONE_STATUSES:
                return None
            raise
        if updated_event.get("status") == "cancelled":
            return None
        return updated_event

    def delete_event_by_id(self, google_calendar_event_id: str):
        self.service.events().delete(
            calendarId=self.calendar_id,
            eventId=google_calendar_event_id,
        ).execute()
        logger.info("Event with ID '%s' has been deleted", google_calendar_event_id)

    # Delete an event from Google Calendar
    def delete_event(self, timur_obj: Event | Deadline):
        try:
            self.delete_event_by_id(timur_obj.google_calendar_event_id)  # type: ignore[reportArgumentType]
            timur_obj.google_calendar_event_id = None
            timur_obj.save(update_fields=("google_calendar_event_id",))
        except GoogleHttpError:
            logger.error(
                "Failed to delete Event",
                exc_info=True,
                extra=log_extra({"event_id": timur_obj.pk, "g_event_id": timur_obj.google_calendar_event_id}),
            )
