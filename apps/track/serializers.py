import typing

from django.utils.translation import gettext
from rest_framework import serializers
from ulid import ULID

from apps.common.serializers import TempClientIdMixin
from apps.user.models import User
from utils.strawberry.serializers import (
    CustomCharField,
    IntegerIDField,
    StringIDField,
    TimeDurationField,
)

from .models import TimeEntry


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
        try:
            ULID.from_str(client_id)
        except ValueError as error:
            raise serializers.ValidationError(gettext("Must be a ULID.")) from error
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
