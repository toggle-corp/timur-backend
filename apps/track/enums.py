import datetime
import logging
from enum import Enum

import strawberry
from django.utils import timezone

from apps.common.models import Event
from utils.strawberry.enums import get_enum_name_from_django_field

from .models import ChangeBatch, ChangeBatchItem, Contract, TimeEntry

TimeEntryTypeEnum = strawberry.enum(TimeEntry.Type, name="TimeEntryTypeEnum")
TimeEntryStatusEnum = strawberry.enum(TimeEntry.Status, name="TimeEntryStatusEnum")
ChangeBatchKindEnum = strawberry.enum(ChangeBatch.Kind, name="ChangeBatchKindEnum")
ChangeBatchStateEnum = strawberry.enum(ChangeBatch.State, name="ChangeBatchStateEnum")
ChangeBatchAuthMethodEnum = strawberry.enum(ChangeBatch.AuthMethod, name="ChangeBatchAuthMethodEnum")
ChangeBatchItemActionEnum = strawberry.enum(ChangeBatchItem.Action, name="ChangeBatchItemActionEnum")
ContractKindEnum = strawberry.enum(Contract.Kind, name="ContractKindEnum")
ContractStatusEnum = strawberry.enum(Contract.Status, name="ContractStatusEnum")


logger = logging.getLogger(__name__)


@strawberry.enum
class TimeEntryDateFilterEnum(Enum):
    LAST_WORKING_DAY = 1
    TODAY = 2

    @classmethod
    def resolve_value(cls, value: "TimeEntryDateFilterEnum") -> datetime.date:
        now_date = timezone.now().date()
        if value == TimeEntryDateFilterEnum.TODAY:
            return now_date
        if value == TimeEntryDateFilterEnum.LAST_WORKING_DAY:
            return Event.get_last_working_date(now_date=now_date, offset_count=1)
        return None


enum_map = {
    get_enum_name_from_django_field(field): enum
    for field, enum in (
        (TimeEntry.type, TimeEntryTypeEnum),
        (TimeEntry.status, TimeEntryStatusEnum),
        (ChangeBatch.kind, ChangeBatchKindEnum),
        (ChangeBatch.state, ChangeBatchStateEnum),
        (ChangeBatch.auth_method, ChangeBatchAuthMethodEnum),
        (ChangeBatch.applied_auth_method, ChangeBatchAuthMethodEnum),
        (ChangeBatchItem.kind, ChangeBatchKindEnum),
        (ChangeBatchItem.action, ChangeBatchItemActionEnum),
        (Contract.kind, ContractKindEnum),
        (Contract.status, ContractStatusEnum),
    )
}


@strawberry.enum
class TimeEntryAggregateGroupByEnum(Enum):
    USER = "user"
    DEPARTMENT = strawberry.enum_value("department", description="Department of the user")
    PROJECT = strawberry.enum_value("project", description="Project of the task's contract")
    CONTRACT = strawberry.enum_value("contract", description="Contract of the task")
    BILLED_CONTRACT = strawberry.enum_value(
        "billed_contract",
        description="Contract the client is billed for: the entry's billed contract, else the contract of the task",
    )
    TASK = "task"
    CLIENT = strawberry.enum_value("client", description="Client of the project")
    DATE = "date"
    WEEK = strawberry.enum_value("week", description="Monday of the ISO week")
    MONTH = strawberry.enum_value("month", description="First day of the month")
    YEAR = "year"
    WEEKDAY = strawberry.enum_value("weekday", description="ISO weekday: 1 (Monday) to 7 (Sunday)")
    TYPE = "type"
    STATUS = "status"
    IS_BILLABLE = "is_billable"


@strawberry.enum
class TimeEntryAggregateOrderFieldEnum(Enum):
    KEYS = strawberry.enum_value("keys", description="Group keys, in groupBy order")
    ENTRY_COUNT = "entry_count"
    TOTAL_MINUTES = "total_minutes"
    ADJUSTED_MINUTES = "adjusted_minutes"
    BILLABLE_MINUTES = "billable_minutes"
    USER_COUNT = "user_count"
    PROJECT_COUNT = "project_count"
    DAY_COUNT = "day_count"
