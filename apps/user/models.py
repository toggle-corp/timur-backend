# from __future__ import annotations
import typing

from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from .managers import CustomUserManager


class User(AbstractUser):
    class Department(models.IntegerChoices):
        # Using 4 digit for future ordering support
        DATA_ANALYST = 1000, _("Data Analyst")
        DESIGN = 1100, _("Design")
        DEVELOPMENT = 1200, _("Development")
        MANAGEMENT = 2000, _("Management")
        PROJECT_MANAGER = 3000, _("Project Manager")
        QUALITY_ASSURANCE = 5000, _("QA")

    EMAIL_FIELD = USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []
    CONTEXT_FIELDS = ("focus_areas", "skills", "growing_into", "responsibilities", "notes")
    # Shown in the admin only to viewers who can see the person's context
    PRIVATE_FIELDS = (*CONTEXT_FIELDS, "birthday")

    username = None
    email = models.EmailField(unique=True)
    invalid_email = models.BooleanField(default=False, help_text=_("Is Bounced email?"))
    display_name = models.CharField(
        blank=True,
        max_length=255,
    )
    display_picture = models.URLField(null=True, blank=True)
    department = models.PositiveSmallIntegerField(choices=Department.choices, null=True, blank=True)
    joined_on = models.DateField(
        _("Joined at"),
        null=True,
        blank=True,
        help_text=_("First working day. The account's own date joined is when the account was made."),
    )
    left_on = models.DateField(
        _("Left at"),
        null=True,
        blank=True,
        help_text=_("Last working day of a person who left"),
    )
    birthday = models.DateField(
        null=True,
        blank=True,
        help_text=_("Only the day and month are shown outside the admin."),
    )

    # TODO: This is a hacky way to exclude useres from standup slides, for better integration implement
    # support for custom teams with members & projects
    exclude_from_slides = models.BooleanField(default=False)

    slack_user_id = models.CharField(max_length=20, null=True, blank=True)
    github_username = models.CharField(
        _("GitHub username"),
        max_length=39,
        null=True,
        blank=True,
        unique=True,
        validators=[RegexValidator(r"^[A-Za-z0-9]+(-[A-Za-z0-9]+)*\Z", _("Use the username only, without @ or a link."))],
        help_text=_("Matches the person to their pull requests and issues."),
    )
    assign_for_standup = models.BooleanField(default=True)

    # Context for managers and agents, visible to the person too
    focus_areas = models.TextField(blank=True, help_text=_("Projects and areas the person focuses on now."))
    skills = models.TextField(blank=True, help_text=_("Languages, tools and domains the person knows well."))
    growing_into = models.TextField(blank=True, help_text=_("Areas the person wants to grow into."))
    responsibilities = models.TextField(blank=True, help_text=_("Responsibilities beyond project work."))
    notes = models.TextField(blank=True)

    class Meta(AbstractUser.Meta):  # type: ignore [reportIncompatibleVariableOverride]
        permissions = [("view_user_context", "Can view the context fields of other users")]

    objects: CustomUserManager = CustomUserManager()  # type: ignore[reportAssignmentType]

    pk: int

    @typing.override
    def __str__(self):
        return self.email or str(self.pk)

    @staticmethod
    def normalize_github_username(value: str | None) -> str | None:
        """GitHub usernames are case-insensitive."""
        return value.lower() if value else None

    def context_visible_to(self, viewer) -> bool:
        """The person themself, and people with the permission to view other users' context."""
        return viewer.is_authenticated and (viewer.pk == self.pk or viewer.has_perm("user.view_user_context"))

    @typing.override
    def clean(self):
        super().clean()
        # Before the uniqueness check, which compares the stored lower case value
        self.github_username = self.normalize_github_username(self.github_username)
        if self.joined_on and self.left_on and self.left_on < self.joined_on:
            # Not tied to a field: a form that shows the dates read only can't put an error on them
            raise ValidationError(_("The leaving date can't be before the joining date."))

    @typing.override
    def save(self, *args, **kwargs):
        # Make sure email/username are same and lowercase
        self.email = self.email.lower()
        self.github_username = self.normalize_github_username(self.github_username)
        if self.pk is None:
            super().save(*args, **kwargs)
            # Remove force_insert since we have already inserted
            kwargs.pop("force_insert", None)
        self.display_name = self.get_display_name(self.pk, self.get_full_name())
        return super().save(*args, **kwargs)

    @classmethod
    def get_display_name(cls, pk: int, name: str | None) -> str:
        return name or f"User#{pk}"

    @classmethod
    def get_active_user_qs(cls) -> models.QuerySet[typing.Self]:
        return cls.objects.filter(is_active=True)

    @classmethod
    def get_standup_slide_user_qs(cls) -> models.QuerySet[typing.Self]:
        return cls.get_active_user_qs().filter(exclude_from_slides=False)

    @classmethod
    def get_users_with_slack_user_id(cls) -> models.QuerySet[typing.Self]:
        return cls.get_active_user_qs().exclude(
            models.Q(slack_user_id__isnull=True) | models.Q(slack_user_id=""),
        )

    @classmethod
    def get_users_without_slack_user_id(cls) -> models.QuerySet[typing.Self]:
        return cls.get_active_user_qs().filter(
            models.Q(slack_user_id__isnull=True) | models.Q(slack_user_id=""),
        )
