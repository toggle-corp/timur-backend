import datetime
import typing

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.api_token.models import ApiToken
from apps.common.models import NotArchivedFilterIndex, UserResource
from apps.project.models import Project
from apps.user.models import User

MANAGE_ALL_TIME_ENTRIES_PERM = "track.manage_all_time_entries"


# TODO: Move this to project?
class Contract(UserResource):
    name = models.CharField(max_length=225)
    description = models.TextField(blank=True)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="contracts")
    total_estimated_hours = models.FloatField(null=True, blank=True)
    is_archived = models.BooleanField(default=False)

    project_id: int
    tasks: models.QuerySet["Task"]

    class Meta:  # type: ignore [reportIncompatibleVariableOverride]
        indexes = [NotArchivedFilterIndex]

    @typing.override
    def __str__(self):
        # NOTE: N+1
        return f"{self.project.name} -> {self.name} ({self.total_estimated_hours} hours)"


# TODO: Move this to project?
class Task(UserResource):
    name = models.CharField(max_length=225)
    contract = models.ForeignKey(Contract, on_delete=models.PROTECT, related_name="tasks")
    estimated_hours = models.FloatField(null=True, blank=True)
    is_archived = models.BooleanField(default=False)

    contract_id: int

    class Meta:  # type: ignore [reportIncompatibleVariableOverride]
        indexes = [NotArchivedFilterIndex]

    @typing.override
    def __str__(self):
        return self.name


class TimeEntry(models.Model):
    class Type(models.IntegerChoices):
        # XXX: Custom integer value is used to support sort by label

        # For MISC, user will leave it empty
        # Generic
        DOCUMENTATION = 6, _("Documentation")
        RESEARCH = 11, _("Research")
        REVIEW = 13, _("Review")
        DESIGN = 1, _("Design")
        OPERATION = 9, _("Operations")
        PROJECT_MANAGEMENT = 10, _("Project Management")
        TESTING = 12, _("Testing")

        # Development
        DEVELOPMENT = 3, _("Development")
        DEV_OPS = 2, _("DevOps")

        # Communication
        # - Discussion
        EXTERNAL_DISCUSSION = 4, _("Discussion External")
        INTERNAL_DISCUSSION = 5, _("Discussion Internal")
        # - Meeting
        EXTERNAL_MEETING = 7, _("Meeting External")
        INTERNAL_MEETING = 8, _("Meeting Internal")

        # Analysts
        ANNOTATION = 14, _("Annotation")

    class Status(models.IntegerChoices):
        DOING = 1, _("DOING")
        DONE = 2, _("DONE")
        TODO = 3, _("TODO")

    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    task = models.ForeignKey(Task, on_delete=models.PROTECT, related_name="+")
    date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)  # To track TODO tasks

    type = models.PositiveSmallIntegerField(choices=Type.choices, null=True, blank=True)
    status = models.PositiveSmallIntegerField(choices=Status.choices)
    # NOTE: client_id persisted as ULID, but no validation done on server-side
    #  Uniqueness is required at per-user per-day level
    #  Due to which uniqueness is not something we need to check at DB level
    client_id = models.CharField(max_length=26)

    start_time = models.TimeField(null=True, blank=True)
    description = models.TextField(blank=True)

    duration = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text=_("Minutes"),
    )

    # Operational metadata
    duration_adjustment = models.SmallIntegerField(
        null=True,
        blank=True,
        help_text=_(
            "Minutes. Used to keep track of reported minutes. This will be used as duration (+- duration_adjustment)",
        ),
    )
    is_billable = models.BooleanField(default=True)

    user_id: int
    task_id: int

    class Meta:  # type: ignore[reportIncompatibleVariab]
        verbose_name = _("time entry")
        verbose_name_plural = _("time entries")
        permissions = [
            ("manage_all_time_entries", _("Can read and change the time entries of all users through the API")),
        ]
        indexes = [
            models.Index(fields=["date", "user"]),
        ]

    @typing.override
    def __str__(self):
        return f"{self.pk} {self.task_id=} {self.type=} {self.status}"

    @typing.override
    def clean(self):
        super().clean()

        # Make sure duration is defined before having duration_adjustment
        if self.duration_adjustment is not None and self.duration is None:
            raise ValidationError(_("Duration needs to be defined before using Duration (Adjustment)"))

        # Make sure duration + duration_adjustment doesn't have negative value
        if (
            self.duration is not None
            and self.duration_adjustment is not None
            and self.duration_adjustment + self.duration < 0
        ):
            raise ValidationError(_("Duration adjustment shouldn't generate negative duration"))


class TimeEntryBatch(models.Model):
    """
    A set of time entry changes planned by a user who can manage all time entries, applied in one transaction
    """

    MAX_ITEMS = 1000
    CLIENT_LABEL_MAX_LENGTH = 255
    EXPIRES_AFTER = datetime.timedelta(hours=24)

    class State(models.IntegerChoices):
        PLANNED = 1, _("Planned")
        APPLIED = 2, _("Applied")
        DISCARDED = 3, _("Discarded")
        EXPIRED = 4, _("Expired")
        FAILED = 5, _("Failed")

    class AuthMethod(models.IntegerChoices):
        SESSION = 1, _("Session")
        API_TOKEN = 2, _("API token")

    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    auth_method = models.PositiveSmallIntegerField(choices=AuthMethod.choices)
    api_token = models.ForeignKey(
        ApiToken,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("Token used to plan the batch"),
    )
    api_token_name = models.CharField(
        max_length=100,
        blank=True,
        help_text=_("Name of the token when the batch was planned"),
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    reason = models.TextField()
    client_label = models.CharField(max_length=CLIENT_LABEL_MAX_LENGTH, blank=True)
    state = models.PositiveSmallIntegerField(choices=State.choices, default=State.PLANNED)
    failure = models.JSONField(
        null=True,
        blank=True,
        help_text=_("Errors that failed the apply: a list of {index, field, messages}"),
    )

    created_at = models.DateTimeField(auto_now_add=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    applied_auth_method = models.PositiveSmallIntegerField(
        choices=AuthMethod.choices,
        null=True,
        blank=True,
        help_text=_("Auth method of the apply attempt, set for applied and failed batches"),
    )
    applied_api_token = models.ForeignKey(
        ApiToken,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("Token used to apply the batch"),
    )
    applied_api_token_name = models.CharField(
        max_length=100,
        blank=True,
        help_text=_("Name of the token when the batch was applied"),
    )
    applied_ip = models.GenericIPAddressField(
        null=True,
        blank=True,
        help_text=_("Client IP of the apply attempt"),
    )

    # Typing
    id: int
    pk: int
    actor_id: int
    api_token_id: int | None
    applied_api_token_id: int | None
    items: models.QuerySet["TimeEntryBatchItem"]
    get_state_display: typing.Callable[..., str]

    class Meta:  # type: ignore[reportIncompatibleVariableOverride]
        ordering = ["-id"]
        verbose_name = _("time entry batch")
        verbose_name_plural = _("time entry batches")

    @typing.override
    def __str__(self):
        return f"{self.pk} ({self.get_state_display()})"

    @property
    def expires_at(self) -> datetime.datetime:
        return self.created_at + self.EXPIRES_AFTER

    def is_expired(self, now: datetime.datetime | None = None) -> bool:
        return self.expires_at <= (now or timezone.now())

    def get_state(self, now: datetime.datetime | None = None) -> "TimeEntryBatch.State":
        """
        The stored state, with a planned batch past its expiry shown as expired
        """
        if self.state == self.State.PLANNED and self.is_expired(now):
            return self.State.EXPIRED
        return self.State(self.state)


class TimeEntryBatchItem(models.Model):
    """
    One time entry change of a batch, with the entry's values before and after the change
    """

    class Action(models.IntegerChoices):
        CREATE = 1, _("Create")
        UPDATE = 2, _("Update")
        DELETE = 3, _("Delete")

    batch = models.ForeignKey(TimeEntryBatch, on_delete=models.CASCADE, related_name="items")
    index = models.PositiveIntegerField(help_text=_("Position of the item in the planned batch"))
    action = models.PositiveSmallIntegerField(choices=Action.choices)
    time_entry_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        help_text=_("Kept after the entry is deleted. Set on apply for created entries"),
    )
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+", help_text=_("Owner of the time entry"))
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)

    # Typing
    id: int
    pk: int
    batch_id: int
    user_id: int
    get_action_display: typing.Callable[..., str]

    class Meta:  # type: ignore[reportIncompatibleVariableOverride]
        ordering = ["batch", "index"]
        constraints = [
            models.UniqueConstraint(fields=["batch", "index"], name="track_time_entry_batch_item_unique_index"),
        ]
        indexes = [
            models.Index(fields=["user", "batch"]),
        ]

    @typing.override
    def __str__(self):
        return f"{self.batch_id}#{self.index} ({self.get_action_display()})"
