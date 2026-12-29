import datetime
import re
import typing

from rest_framework import serializers

from apps.common.models import Event
from apps.common.serializers import TempClientIdMixin
from apps.project.models import Deadline, Project
from apps.standup.models import Quote
from apps.user.models import User
from utils.strawberry.serializers import (
    CustomCharField,
    IntegerIDField,
    StringIDField,
    TimeDurationField,
)
from utils.ulid import validate_ulid

from .models import Contract, Task, TimeEntry

if typing.TYPE_CHECKING:
    from django.db import models

# Context key of the related rows a batch loads for all its items, by serializer class and field name
BATCH_RELATED_ROWS = "batch_related_rows"

ID_RE = re.compile(r"[0-9]{1,18}")

# Bounds of the estimated hours of a task or a contract that a batch sets
MAX_ESTIMATED_HOURS = 1_000_000
ESTIMATED_HOURS_KWARGS = {"min_value": 0, "max_value": MAX_ESTIMATED_HOURS}
# No epic is null, never an empty string
EPIC_CODE_KWARGS = {"allow_blank": False}
# No slug is null, never an empty string
SLUG_KWARGS = {"allow_blank": False, "required": False}


def parse_id(value) -> int | None:
    """
    The positive id in an `ID` input, or None. Only ASCII digits count: `int()` also reads other Unicode digits,
    underscores, signs and surrounding spaces
    """
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        return None
    return int(value) or None


class BatchPrimaryKeyRelatedField(serializers.PrimaryKeyRelatedField):
    """
    Reads the related row from the rows the batch loaded for all its items, when the context holds them. A value that
    isn't loaded, e.g. an invalid id, is read as by `PrimaryKeyRelatedField`, with the same errors. A string id must
    be ASCII digits (see `parse_id`)
    """

    def to_pk(self, data) -> typing.Any:
        """
        The primary key that `PrimaryKeyRelatedField` looks up for `data`, or None when `data` isn't one
        """
        if isinstance(data, str) and parse_id(data) is None:
            return None
        try:
            if self.pk_field is not None:
                data = typing.cast("serializers.Field", self.pk_field).to_internal_value(data)
            if isinstance(data, bool):
                return None
            pk_field = typing.cast("models.Field", self.get_queryset().model._meta.pk)
            return pk_field.get_prep_value(data)
        except (TypeError, ValueError, serializers.ValidationError):
            return None

    @typing.override
    def to_internal_value(self, data):
        if isinstance(data, str) and parse_id(data) is None:
            self.fail("incorrect_type", data_type=type(data).__name__)
        rows = self.context.get(BATCH_RELATED_ROWS, {}).get((type(self.parent), self.field_name))
        if rows is not None:
            pk = self.to_pk(data)
            if pk in rows:
                return rows[pk]
        return super().to_internal_value(data)


class BatchSerializerMixin(serializers.ModelSerializer):
    """
    A serializer that validates the items of a batch: its relation fields read the rows the batch loaded
    """

    serializer_related_field = BatchPrimaryKeyRelatedField


# FIXME: Use UserResourceSerializer later instead of TempClientIdMixin
class TimeEntrySerializer(TempClientIdMixin, serializers.ModelSerializer):
    # Used just for adding description
    duration = TimeDurationField(required=False, allow_null=True)
    description = CustomCharField(required=False, allow_blank=True, trim_whitespace=False)

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = TimeEntry
        fields = (
            "task",
            "date",
            "type",
            "description",
            "status",
            "duration",
            "start_time",
            "client_id",
        )

    def validate_start_time(self, start_time: datetime.time | None) -> datetime.time | None:
        """
        The column has no time zone and keeps the time as sent, so an offset is dropped
        """
        if start_time is None:
            return None
        return start_time.replace(tzinfo=None)

    # TODO: Lock changes per project
    @typing.override
    def create(self, validated_data):
        validated_data["user"] = self.context["request"].user
        return super().create(validated_data)


class TimeEntryBulkSerializer(TimeEntrySerializer):
    # Required by mutation
    id = IntegerIDField(required=False)

    class Meta(TimeEntrySerializer.Meta):
        fields = (
            "id",
            *TimeEntrySerializer.Meta.fields,
        )


class TimeEntryBatchCreateSerializer(BatchSerializerMixin, TimeEntrySerializer):
    """
    A time entry that a batch creates for any user. Only used to validate: the batch writes the entry.
    """

    user = BatchPrimaryKeyRelatedField(queryset=User.objects.all())
    client_id = StringIDField()
    duration_adjustment = TimeDurationField(required=False, allow_null=True)

    class Meta(TimeEntrySerializer.Meta):  # type: ignore[reportIncompatibleVariab]
        fields = (
            "user",
            *TimeEntrySerializer.Meta.fields,
            "duration_adjustment",
            "is_billable",
            "billed_contract",
        )

    def validate_client_id(self, client_id: str) -> str:
        validate_ulid(client_id)
        return client_id


class TimeEntryBatchRestoreSerializer(TimeEntryBatchCreateSerializer):
    """
    The values of a time entry that a batch restores. Entries that clients created before client ids were checked can
    hold client ids that aren't ULIDs
    """

    @typing.override
    def validate_client_id(self, client_id: str) -> str:
        return client_id


class TimeEntryBatchUpdateSerializer(BatchSerializerMixin, TimeEntrySerializer):
    """
    Changes a batch makes to an existing time entry. The owner and client id can't change.
    Only used to validate: the batch writes the entry.
    """

    id = IntegerIDField()
    duration_adjustment = TimeDurationField(required=False, allow_null=True)

    class Meta(TimeEntrySerializer.Meta):  # type: ignore[reportIncompatibleVariab]
        fields = (
            "id",
            "task",
            "date",
            "type",
            "description",
            "status",
            "duration",
            "start_time",
            "duration_adjustment",
            "is_billable",
            "billed_contract",
        )
        extra_kwargs = {
            "task": {"required": False},
            "date": {"required": False},
            "status": {"required": False},
        }


class TaskBatchCreateSerializer(BatchSerializerMixin):
    """
    A task that a batch creates. Only used to validate: the batch writes the task.
    """

    client_id = StringIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Task
        fields = (
            "name",
            "contract",
            "estimated_hours",
            "epic_code",
            "client_id",
        )
        extra_kwargs = {"estimated_hours": ESTIMATED_HOURS_KWARGS, "epic_code": EPIC_CODE_KWARGS}

    def validate_client_id(self, client_id: str) -> str:
        validate_ulid(client_id)
        return client_id


class TaskBatchRestoreSerializer(TaskBatchCreateSerializer):
    """
    The values of a task that a batch restores. A stored task can hold estimated hours out of the bounds, e.g. one
    saved in Django admin
    """

    class Meta(TaskBatchCreateSerializer.Meta):  # type: ignore[reportIncompatibleVariab]
        extra_kwargs = {}


class TaskBatchUpdateSerializer(BatchSerializerMixin):
    """
    Changes a batch makes to an existing task. The client id can't change.
    Only used to validate: the batch writes the task.
    """

    id = IntegerIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Task
        fields = (
            "id",
            "name",
            "contract",
            "estimated_hours",
            "epic_code",
        )
        extra_kwargs = {
            "name": {"required": False},
            "contract": {"required": False},
            "estimated_hours": ESTIMATED_HOURS_KWARGS,
            "epic_code": EPIC_CODE_KWARGS,
        }

    @typing.override
    def validate(self, attrs: dict) -> dict:
        """
        A task that moves to another project loses its repository, which belongs to the old one
        """
        task = typing.cast("Task | None", self.instance)
        repository = task.repository if task else None
        if repository and "contract" in attrs and attrs["contract"].project_id != repository.project_id:
            attrs["repository"] = None
        return attrs


# What a batch can set on a contract, on create and on update
CONTRACT_FIELDS = (
    "name",
    "project",
    "description",
    "total_estimated_hours",
    "actual_hours",
    "slug",
    "kind",
    "status",
    "start_date",
    "end_date",
    "is_catch_all",
    "scope",
    "out_of_scope",
    "definition_of_done",
    "client_expectations",
    "notes",
)


class ContractBatchCreateSerializer(BatchSerializerMixin):
    """
    A contract that a batch creates. Only used to validate: the batch writes the contract.
    """

    client_id = StringIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Contract
        fields = (*CONTRACT_FIELDS, "client_id")
        extra_kwargs = {
            "total_estimated_hours": ESTIMATED_HOURS_KWARGS,
            "actual_hours": ESTIMATED_HOURS_KWARGS,
            "slug": SLUG_KWARGS,
        }
        # The batch checks that the slug is unique, on plan and on apply
        validators = []

    def validate_client_id(self, client_id: str) -> str:
        validate_ulid(client_id)
        return client_id


class ContractBatchRestoreSerializer(ContractBatchCreateSerializer):
    """
    The values of a contract that a batch restores. A stored contract can hold hours out of the bounds, e.g. one
    saved in Django admin
    """

    class Meta(ContractBatchCreateSerializer.Meta):  # type: ignore[reportIncompatibleVariab]
        extra_kwargs = {}


class ContractBatchUpdateSerializer(BatchSerializerMixin):
    """
    Changes a batch makes to an existing contract. The client id can't change.
    Only used to validate: the batch writes the contract.
    """

    id = IntegerIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Contract
        fields = ("id", *CONTRACT_FIELDS)
        extra_kwargs = {
            "name": {"required": False},
            "project": {"required": False},
            "total_estimated_hours": ESTIMATED_HOURS_KWARGS,
            "actual_hours": ESTIMATED_HOURS_KWARGS,
            "slug": SLUG_KWARGS,
        }
        validators = []


class ProjectBatchUpdateSerializer(BatchSerializerMixin):
    """
    Changes a batch makes to an existing project. Only used to validate: the batch writes the project.
    """

    id = IntegerIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Project
        fields = (
            "id",
            "name",
            "short_name",
            "slug",
            "description",
            "project_client",
            "tech_lead",
            "project_manager",
            "slack_discussion_channel",
            "slack_deployment_channel",
            "stack",
            "docs_url",
            "conventions",
            "client_roles",
            "risks",
            "notes",
        )
        extra_kwargs = {
            "name": {"required": False},
            "short_name": {"required": False},
            "slug": SLUG_KWARGS,
            "project_client": {"required": False},
        }
        # The batch checks that the slug is unique, on plan and on apply
        validators = []


class DeadlineBatchCreateSerializer(BatchSerializerMixin):
    """
    A deadline that a batch creates. Only used to validate: the batch writes the deadline.
    """

    client_id = StringIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Deadline
        fields = (
            "name",
            "description",
            "project",
            "contract",
            "is_external",
            "start_date",
            "end_date",
            "client_id",
        )

    def validate_client_id(self, client_id: str) -> str:
        validate_ulid(client_id)
        return client_id


class DeadlineBatchUpdateSerializer(BatchSerializerMixin):
    """
    Changes a batch makes to an existing deadline. The client id can't change.
    Only used to validate: the batch writes the deadline.
    """

    id = IntegerIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Deadline
        fields = (
            "id",
            "name",
            "description",
            "project",
            "contract",
            "is_external",
            "start_date",
            "end_date",
        )
        extra_kwargs = {
            "name": {"required": False},
            "project": {"required": False},
            "start_date": {"required": False},
            "end_date": {"required": False},
        }


class EventBatchCreateSerializer(BatchSerializerMixin):
    """
    An event that a batch creates. Only used to validate: the batch writes the event.
    """

    client_id = StringIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Event
        fields = (
            "name",
            "description",
            "type",
            "start_date",
            "end_date",
            "client_id",
        )

    def validate_client_id(self, client_id: str) -> str:
        validate_ulid(client_id)
        return client_id


class EventBatchUpdateSerializer(BatchSerializerMixin):
    """
    Changes a batch makes to an existing event. The client id can't change.
    Only used to validate: the batch writes the event.
    """

    id = IntegerIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Event
        fields = (
            "id",
            "name",
            "description",
            "type",
            "start_date",
            "end_date",
        )
        extra_kwargs = {
            "name": {"required": False},
            "start_date": {"required": False},
            "end_date": {"required": False},
        }


class QuoteBatchCreateSerializer(BatchSerializerMixin):
    """
    A quote that a batch creates. Only used to validate: the batch writes the quote.
    """

    client_id = StringIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Quote
        fields = (
            "text",
            "author",
            "auto_select",
            "client_id",
        )

    def validate_client_id(self, client_id: str) -> str:
        validate_ulid(client_id)
        return client_id


class QuoteBatchUpdateSerializer(BatchSerializerMixin):
    """
    Changes a batch makes to an existing quote. The client id can't change.
    Only used to validate: the batch writes the quote.
    """

    id = IntegerIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Quote
        fields = (
            "id",
            "text",
            "author",
            "auto_select",
        )
        extra_kwargs = {
            "text": {"required": False},
            "author": {"required": False},
        }
