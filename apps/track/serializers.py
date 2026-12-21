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


class TimeEntryBatchCreateSerializer(TimeEntrySerializer):
    """
    A time entry that a batch creates for any user. Only used to validate: the batch writes the entry.
    """

    user = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    client_id = StringIDField()

    class Meta(TimeEntrySerializer.Meta):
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


class TimeEntryBatchUpdateSerializer(TimeEntrySerializer):
    """
    Changes a batch makes to an existing time entry. The owner and client id can't change.
    Only used to validate: the batch writes the entry.
    """

    id = IntegerIDField()

    class Meta(TimeEntrySerializer.Meta):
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


class TaskBatchCreateSerializer(serializers.ModelSerializer):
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


class TaskBatchUpdateSerializer(serializers.ModelSerializer):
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


class ContractBatchCreateSerializer(serializers.ModelSerializer):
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


class ContractBatchUpdateSerializer(serializers.ModelSerializer):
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


class DeadlineBatchCreateSerializer(serializers.ModelSerializer):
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


class DeadlineBatchUpdateSerializer(serializers.ModelSerializer):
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


class EventBatchCreateSerializer(serializers.ModelSerializer):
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


class EventBatchUpdateSerializer(serializers.ModelSerializer):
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


class QuoteBatchCreateSerializer(serializers.ModelSerializer):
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


class QuoteBatchUpdateSerializer(serializers.ModelSerializer):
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
