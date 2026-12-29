import datetime
import typing

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.api_token.models import ApiToken
from apps.common.models import NotArchivedFilterIndex, UserResource, client_id_field, client_id_not_blank_constraint
from apps.project.models import Project, ProjectRepository, validate_slug
from apps.user.models import User

MANAGE_ALL_TIME_ENTRIES_PERM = "track.manage_all_time_entries"
VIEW_ALL_TIME_ENTRIES_PERM = "track.view_all_time_entries"
MANAGE_TASKS_PERM = "track.manage_tasks"
MANAGE_CONTRACTS_PERM = "track.manage_contracts"


# TODO: Move this to project?
class Contract(UserResource):
    class Kind(models.IntegerChoices):
        TIME_AND_MATERIALS = 1, _("Time and materials")
        FIXED_PRICE = 2, _("Fixed price")
        RETAINER = 3, _("Retainer")
        INTERNAL = 4, _("Internal")

    class Status(models.IntegerChoices):
        PROPOSED = 1, _("Proposed")
        ACTIVE = 2, _("Active")
        ON_HOLD = 3, _("On hold")
        DONE = 4, _("Done")
        # A proposal the client turned down
        LOST = 5, _("Lost")

    name = models.CharField(max_length=225)
    description = models.TextField(blank=True)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="contracts")
    total_estimated_hours = models.FloatField(null=True, blank=True)
    is_archived = models.BooleanField(default=False)
    client_id = client_id_field()
    kind = models.PositiveSmallIntegerField(choices=Kind.choices, null=True, blank=True)
    status = models.PositiveSmallIntegerField(choices=Status.choices, null=True, blank=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    actual_hours = models.FloatField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text=_("Hours in the signed contract. Hours moved later go in the hour changes, not here."),
    )
    is_catch_all = models.BooleanField(
        default=False,
        help_text=_("For time without a proper task, such as company routines. Not measured against an estimate."),
    )
    slug = models.CharField(
        max_length=17,
        null=True,
        blank=True,
        validators=[validate_slug],
        help_text=_("Last part of the scoping folder and the GitHub label: changing it means renaming both."),
    )

    # Context for people and agents working on the contract
    scope = models.TextField(blank=True, help_text=_("What the contract covers."))
    out_of_scope = models.TextField(blank=True, help_text=_("What the contract does not cover."))
    definition_of_done = models.TextField(blank=True, help_text=_("When the client considers the work done."))
    client_expectations = models.TextField(blank=True, help_text=_("What the client expects beyond the scope."))
    notes = models.TextField(blank=True)

    project_id: int
    tasks: models.QuerySet["Task"]

    class Meta:  # type: ignore [reportIncompatibleVariableOverride]
        indexes = [NotArchivedFilterIndex]
        constraints = [
            client_id_not_blank_constraint("track", "contract"),
            models.UniqueConstraint(fields=("project", "slug"), name="contract_project_unique_slug"),
        ]
        permissions = [
            ("manage_contracts", _("Can plan and apply bulk contract changes through the API")),
        ]

    @property
    def scoping_folder(self) -> str | None:
        """`<client>/<project>/<contract>` in the scoping repository; None until all three have a slug."""
        # NOTE: N+1, load_scoping_folder in ./dataloaders.py is the batched version
        slugs = (self.project.project_client.slug, self.project.slug, self.slug)
        return "/".join(slugs) if all(slugs) else None

    @typing.override
    def __str__(self):
        # NOTE: N+1
        return f"{self.project.name} -> {self.name} ({self.total_estimated_hours} hours)"

    @typing.override
    def clean(self):
        super().clean()
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValidationError({"end_date": _("The end date can't be before the start date.")})


SAME_CONTRACT_MESSAGE = _("Hours can't move from a contract to itself.")


class ContractChange(UserResource):
    """
    Hours moved from one contract to another. Without a `from_contract` the client added the hours, without a
    `to_contract` the client removed them.
    """

    from_contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="hours_moved_out",
        help_text=_("Empty when the client added the hours."),
    )
    to_contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="hours_moved_in",
        help_text=_("Empty when the client removed the hours."),
    )
    date = models.DateField()
    hours = models.FloatField()
    description = models.TextField()

    from_contract_id: int | None
    to_contract_id: int | None

    class Meta:  # type: ignore [reportIncompatibleVariableOverride]
        ordering = ("date", "id")
        constraints = [
            models.CheckConstraint(
                name="contract_change_has_a_contract",
                check=models.Q(from_contract__isnull=False) | models.Q(to_contract__isnull=False),
                violation_error_message=_("Set the contract the hours come from, the one they go to, or both."),
            ),
            models.CheckConstraint(
                name="contract_change_between_two_contracts",
                check=~models.Q(from_contract=models.F("to_contract")),
                violation_error_message=SAME_CONTRACT_MESSAGE,
            ),
            models.CheckConstraint(
                name="contract_change_positive_hours",
                check=models.Q(hours__gt=0),
                violation_error_message=_("Hours have to be more than 0. The contracts give the direction."),
            ),
        ]

    @typing.override
    def __str__(self):
        return f"{self.date}: {self.hours:g} h"

    @typing.override
    def clean(self):
        super().clean()
        # An admin inline leaves its own contract out of the check of the constraint
        if self.from_contract is not None and self.from_contract == self.to_contract:
            raise ValidationError(SAME_CONTRACT_MESSAGE)


# The file name of an epic in the scoping repository starts with this code, e.g. E05-average-household-size.md
validate_epic_code = RegexValidator(r"^E[0-9]{2,3}\Z", _("Use the code of the scoping epic, such as E05."))


# TODO: Move this to project?
class Task(UserResource):
    name = models.CharField(max_length=225)
    contract = models.ForeignKey(Contract, on_delete=models.PROTECT, related_name="tasks")
    estimated_hours = models.FloatField(null=True, blank=True)
    is_archived = models.BooleanField(default=False)
    epic_code = models.CharField(
        max_length=4,
        null=True,
        blank=True,
        validators=[validate_epic_code],
        help_text=_("Epic of the contract's scoping that the task belongs to, such as E05. Several tasks can share one."),
    )
    client_id = client_id_field()
    repository = models.ForeignKey(
        ProjectRepository,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tasks",
    )

    contract_id: int
    repository_id: int | None

    class Meta:  # type: ignore [reportIncompatibleVariableOverride]
        indexes = [NotArchivedFilterIndex]
        constraints = [client_id_not_blank_constraint("track", "task")]
        permissions = [
            ("manage_tasks", _("Can plan and apply bulk task changes through the API")),
        ]

    @typing.override
    def __str__(self):
        return self.name

    @typing.override
    def clean(self):
        super().clean()
        # A form without a contract is cleaned too, to report the missing contract
        if self.repository_id and self.contract_id and self.repository.project_id != self.contract.project_id:
            raise ValidationError({"repository": _("The repository belongs to another project.")})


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
    billed_contract = models.ForeignKey(
        Contract,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The contract the client is billed for. Empty when it is the contract of the task."),
    )

    user_id: int
    task_id: int
    billed_contract_id: int | None

    class Meta:  # type: ignore[reportIncompatibleVariab]
        verbose_name = _("time entry")
        verbose_name_plural = _("time entries")
        permissions = [
            ("manage_all_time_entries", _("Can read and change the time entries of all users through the API")),
            ("view_all_time_entries", _("Can read the leave and time totals of all users through the API")),
        ]
        indexes = [
            models.Index(fields=["date", "user"]),
        ]

    @typing.override
    def __str__(self):
        return f"{self.pk} {self.task_id=} {self.type=} {self.status}"

    @classmethod
    def get_logged_qs(cls) -> models.QuerySet["TimeEntry"]:
        """Entries that count as logged work. TODO entries are plans, not work done."""
        return cls.objects.filter(duration__gt=0).exclude(status=cls.Status.TODO)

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


class ChangeBatch(models.Model):
    """
    A set of changes to one kind of record, planned by a user who can manage that kind, applied in one transaction,
    with the follow-on changes to records of other kinds that these changes cause
    """

    MAX_ITEMS = 1000
    MAX_FOLLOW_ON_ITEMS = 5000
    CLIENT_LABEL_MAX_LENGTH = 255
    EXPIRES_AFTER = datetime.timedelta(hours=24)

    class Kind(models.IntegerChoices):
        TIME_ENTRY = 1, _("Time entry")
        TASK = 2, _("Task")
        CONTRACT = 3, _("Contract")
        DEADLINE = 4, _("Deadline")
        EVENT = 5, _("Event")
        QUOTE = 6, _("Quote")
        PROJECT = 7, _("Project")

    class State(models.IntegerChoices):
        PLANNED = 1, _("Planned")
        APPLIED = 2, _("Applied")
        DISCARDED = 3, _("Discarded")
        EXPIRED = 4, _("Expired")
        FAILED = 5, _("Failed")

    class AuthMethod(models.IntegerChoices):
        SESSION = 1, _("Session")
        API_TOKEN = 2, _("API token")

    kind = models.PositiveSmallIntegerField(choices=Kind.choices)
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
    items: models.QuerySet["ChangeBatchItem"]
    get_state_display: typing.Callable[..., str]

    class Meta:  # type: ignore[reportIncompatibleVariableOverride]
        ordering = ["-id"]
        verbose_name = _("change batch")
        verbose_name_plural = _("change batches")
        indexes = [
            models.Index(fields=["kind", "-id"]),
        ]

    @typing.override
    def __str__(self):
        return f"{self.pk} ({self.get_state_display()})"

    @property
    def expires_at(self) -> datetime.datetime:
        return self.created_at + self.EXPIRES_AFTER

    def is_expired(self, now: datetime.datetime | None = None) -> bool:
        return self.expires_at <= (now or timezone.now())

    def get_state(self, now: datetime.datetime | None = None) -> "ChangeBatch.State":
        """
        The stored state, with a planned batch past its expiry shown as expired
        """
        if self.state == self.State.PLANNED and self.is_expired(now):
            return self.State.EXPIRED
        return self.State(self.state)


class ChangeBatchItem(models.Model):
    """
    One change of a batch, with the target's values before and after the change. An item is of the batch's kind,
    except a follow-on item: a change to a record of another kind that another item of the batch causes, such as the
    deadlines of a contract that moves to another project
    """

    class Action(models.IntegerChoices):
        CREATE = 1, _("Create")
        UPDATE = 2, _("Update")
        DELETE = 3, _("Delete")
        ARCHIVE = 4, _("Archive")
        UNARCHIVE = 5, _("Unarchive")
        RESTORE = 6, _("Restore")

    batch = models.ForeignKey(ChangeBatch, on_delete=models.CASCADE, related_name="items")
    index = models.PositiveIntegerField(help_text=_("Position of the item in the planned batch"))
    kind = models.PositiveSmallIntegerField(
        choices=ChangeBatch.Kind.choices,
        help_text=_("Kind of the changed record. The batch's kind, except for follow-on items"),
    )
    action = models.PositiveSmallIntegerField(choices=Action.choices)
    target_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        help_text=_("Id of the changed record. Kept after the record is deleted. Set on apply for created records"),
    )
    user = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("Owner of the time entry. Empty for other kinds"),
    )
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    restores_item = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="restore_items",
        help_text=_("Delete item whose record a restore item re-creates. Empty for other actions"),
    )
    caused_by_item = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="follow_on_items",
        help_text=_("For a follow-on item: the item of the batch that causes the change"),
    )

    # Typing
    id: int
    pk: int
    batch_id: int
    user_id: int | None
    restores_item_id: int | None
    caused_by_item_id: int | None
    follow_on_items: models.QuerySet["ChangeBatchItem"]
    get_action_display: typing.Callable[..., str]

    class Meta:  # type: ignore[reportIncompatibleVariableOverride]
        ordering = ["batch", "index"]
        constraints = [
            models.UniqueConstraint(fields=["batch", "index"], name="track_change_batch_item_unique_index"),
        ]
        indexes = [
            models.Index(fields=["user", "batch"]),
            models.Index(fields=["target_id"]),
            models.Index(fields=["kind", "batch"]),
        ]

    @typing.override
    def __str__(self):
        return f"{self.batch_id}#{self.index} ({self.get_action_display()})"
