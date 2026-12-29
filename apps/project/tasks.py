import logging

from apps.common.tasks import delete_from_google_calendar
from apps.project.models import Deadline

logger = logging.getLogger(__name__)


def delete_deadline_from_google_calendar(deadline: Deadline):
    return delete_from_google_calendar(deadline)
