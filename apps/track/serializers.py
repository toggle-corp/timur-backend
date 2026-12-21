import typing

from rest_framework import serializers

from apps.common.models import Event
from apps.common.serializers import TempClientIdMixin
from apps.project.models import Deadline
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


class BatchPrimaryKeyRelatedField(serializers.PrimaryKeyRelatedField):
    """
    Reads the related row from the rows the batch loaded for all its items, when the context holds them. A value that
    isn't loaded, e.g. an invalid id, is read as by `PrimaryKeyRelatedField`, with the same errors
    """

    def to_pk(self, data) -> typing.Any:
        """
        The primary key that `PrimaryKeyRelatedField` looks up for `data`, or None when `data` isn't one
        """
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

    class Meta(TimeEntrySerializer.Meta):  # type: ignore[reportIncompatibleVariab]
        fields = (
            "user",
            *TimeEntrySerializer.Meta.fields,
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
            "client_id",
        )

    def validate_client_id(self, client_id: str) -> str:
        validate_ulid(client_id)
        return client_id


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
        )
        extra_kwargs = {
            "name": {"required": False},
            "contract": {"required": False},
        }


class ContractBatchCreateSerializer(BatchSerializerMixin):
    """
    A contract that a batch creates. Only used to validate: the batch writes the contract.
    """

    client_id = StringIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Contract
        fields = (
            "name",
            "project",
            "description",
            "total_estimated_hours",
            "client_id",
        )

    def validate_client_id(self, client_id: str) -> str:
        validate_ulid(client_id)
        return client_id


class ContractBatchUpdateSerializer(BatchSerializerMixin):
    """
    Changes a batch makes to an existing contract. The client id can't change.
    Only used to validate: the batch writes the contract.
    """

    id = IntegerIDField()

    class Meta:  # type: ignore[reportIncompatibleVariab]
        model = Contract
        fields = (
            "id",
            "name",
            "project",
            "description",
            "total_estimated_hours",
        )
        extra_kwargs = {
            "name": {"required": False},
            "project": {"required": False},
        }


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
