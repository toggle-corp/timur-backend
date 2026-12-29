import typing

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.common.models import NotArchivedFilterIndex, UserResource, client_id_field, client_id_not_blank_constraint
from apps.user.models import User

MANAGE_DEADLINES_PERM = "project.manage_deadlines"
MANAGE_PROJECTS_PERM = "project.manage_projects"

# The scoping folder of a contract is <client>/<project>/<contract>, and its GitHub label joins the same slugs with
# hyphens: a hyphen inside a slug would make two folders share a label. The lengths keep the label
# `contract:<client>-<project>-<contract>` within GitHub's 50 characters.
validate_slug = RegexValidator(r"^[a-z0-9]+\Z", _("Use lower case letters and digits only."))
SLUG_HELP = _("Part of the scoping folder and the GitHub label of its contracts: changing it means renaming both.")


class Client(UserResource):
    name = models.CharField(max_length=225)
    slug = models.CharField(
        max_length=10,
        null=True,
        blank=True,
        unique=True,
        validators=[validate_slug],
        help_text=SLUG_HELP,
    )
    is_internal = models.BooleanField(
        default=False,
        help_text=_("The organisation itself; its projects are not billed to a client"),
    )

    @typing.override
    def __str__(self):
        return self.name


class Contractor(UserResource):
    name = models.CharField(max_length=225)

    @typing.override
    def __str__(self):
        return self.name


class Project(UserResource):
    name = models.CharField(max_length=225)
    short_name = models.CharField(max_length=10)
    slug = models.CharField(
        max_length=12,
        null=True,
        blank=True,
        validators=[validate_slug],
        help_text=SLUG_HELP,
    )
    description = models.TextField(blank=True)
    # TODO: Validate image size for optimal performance
    logo = models.ImageField(
        upload_to="project/logo/",
        help_text="Low quality logo.",
        max_length=255,
        blank=True,
        null=True,
    )
    logo_hd = models.ImageField(
        upload_to="project/logo-hd/",
        help_text="Hight quality logo",
        max_length=255,
        blank=True,
        null=True,
    )

    # NOTE: We use `client_id` for storing client context information temporary.
    # This may collide in future. So, using `project_client` instead of just `client`
    project_client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="projects")
    contractor = models.ForeignKey(Contractor, on_delete=models.PROTECT, related_name="projects")
    is_archived = models.BooleanField(default=False)
    slide_order = models.PositiveSmallIntegerField(
        default=0,
        help_text=_("Used to order projects in daily stand-up slides"),
    )
    tech_lead = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tech_lead_projects",
    )
    project_manager = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="managed_projects",
    )

    # Context for people and agents working on the project
    stack = models.TextField(blank=True, help_text=_("Languages, frameworks, services and infrastructure."))
    docs_url = models.URLField(blank=True, max_length=500, help_text=_("Where the project's documentation lives."))
    conventions = models.TextField(
        blank=True,
        help_text=_("How the team works on this project: branches, reviews, releases, environments."),
    )
    client_roles = models.TextField(
        blank=True,
        help_text=_("Roles on the client side and what each decides. Roles only, no personal details."),
    )
    risks = models.TextField(blank=True, help_text=_("Known risks and fragile areas."))
    notes = models.TextField(blank=True)

    project_client_id: int
    contractor_id: int
    tech_lead_id: int | None
    project_manager_id: int | None

    class Meta:  # type: ignore [reportIncompatibleVariableOverride]
        indexes = [NotArchivedFilterIndex]
        constraints = [
            models.UniqueConstraint(fields=("project_client", "slug"), name="project_client_unique_slug"),
        ]
        permissions = [
            ("manage_projects", _("Can plan and apply bulk project changes through the API")),
        ]

    @typing.override
    def __str__(self):
        return self.name


class ProjectRepository(UserResource):
    class Purpose(models.IntegerChoices):
        FRONTEND = 1, _("Frontend")
        BACKEND = 2, _("Backend")
        MOBILE = 3, _("Mobile")
        INFRA = 4, _("Infrastructure")
        DOCS = 5, _("Documentation")
        OTHER = 6, _("Other")

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="repositories")
    url = models.URLField(max_length=500)
    purpose = models.PositiveSmallIntegerField(choices=Purpose.choices, default=Purpose.OTHER)
    is_active = models.BooleanField(default=True)

    project_id: int

    class Meta:  # type: ignore [reportIncompatibleVariableOverride]
        constraints = [
            # Deferred, so one save can swap the values of two rows
            models.UniqueConstraint(  # type: ignore[reportCallIssue]
                fields=("project", "url"),
                name="project_repository_unique_url",
                deferrable=models.Deferrable.DEFERRED,  # type: ignore[reportArgumentType]
            ),
        ]

    @typing.override
    def __str__(self):
        return self.url


class ProjectSlackChannel(UserResource):
    class Purpose(models.IntegerChoices):
        DISCUSSION = 1, _("Discussion")
        DEPLOYMENT = 2, _("Deployment")

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="slack_channels")
    purpose = models.PositiveSmallIntegerField(choices=Purpose.choices)
    channel_id = models.CharField(
        _("Channel ID"),
        max_length=20,
        validators=[RegexValidator(r"^[CG][A-Z0-9]{8,}\Z", _("Use the channel ID, such as C0123456789, not its name."))],
        help_text=_("At the bottom of the channel's details in Slack. One channel can have both purposes."),
    )

    project_id: int

    class Meta:  # type: ignore [reportIncompatibleVariableOverride]
        constraints = [
            # Deferred, so one save can swap the values of two rows
            models.UniqueConstraint(  # type: ignore[reportCallIssue]
                fields=("project", "purpose"),
                name="project_slack_channel_unique_purpose",
                deferrable=models.Deferrable.DEFERRED,  # type: ignore[reportArgumentType]
            ),
        ]

    @typing.override
    def __str__(self):
        return self.channel_id


class Deadline(UserResource):
    class GoogleCalendarSyncStatus(models.IntegerChoices):
        PENDING = 1, "Pending"
        SUCCESS = 2, "Success"
        FAILURE = 3, "Failure"

    name = models.CharField(max_length=225)
    description = models.TextField(blank=True)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="deadlines")
    contract = models.ForeignKey(
        "track.Contract",
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
    )

    is_archived = models.BooleanField(default=False)
    is_external = models.BooleanField(default=True, help_text=_("This is the deadline for clients"))
    start_date = models.DateField(help_text=_("This will be the date from which we need to start working."))
    end_date = models.DateField(help_text=_("This will be the date on which we need to deliver the work."))

    # Google calendar
    google_calendar_sync_status = models.PositiveSmallIntegerField(
        choices=GoogleCalendarSyncStatus.choices,
        default=GoogleCalendarSyncStatus.PENDING,
    )
    google_calendar_event_id = models.CharField(null=True, blank=True)
    google_calendar_html_link = models.URLField(null=True, blank=True)
    client_id = client_id_field()

    # Type hints
    project_id: int
    contract_id: int | None
    get_google_calendar_sync_status_display: typing.Callable[..., str]

    class Meta:  # type: ignore [reportIncompatibleVariableOverride]
        indexes = [NotArchivedFilterIndex]
        constraints = [client_id_not_blank_constraint("project", "deadline")]
        permissions = [
            ("manage_deadlines", _("Can plan and apply bulk deadline changes through the API")),
        ]

    @typing.override
    def __str__(self):
        return self.name

    @typing.override
    def delete(self, *args, **kwargs):
        from apps.project.tasks import delete_deadline_from_google_calendar

        # TODO(thenav56): Make this async with celery
        delete_deadline_from_google_calendar(self)
        return super().delete(*args, **kwargs)

    @property
    def display_name(self):
        # NOTE: Also defined in ./dataloaders.py (load_deadline_display_name)
        return f"{self.project.short_name}: {self.name}"

    def dates_check(self):
        if self.start_date > self.end_date:
            raise ValidationError(_("Start date can't be greater then End date"))

    @typing.override
    def clean(self):
        super().clean()
        self.dates_check()
