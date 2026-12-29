import typing

import reversion
from admin_auto_filters.filters import AutocompleteFilterFactory
from django import forms
from django.contrib import admin, messages
from django.db import models, transaction
from django.http import HttpRequest
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from rangefilter.filters import DateRangeQuickSelectListFilterBuilder

from apps.common.admin import (
    ClientIdAdminMixin,
    DjangoQLSearchMixin,
    ReadOnlyAdminMixin,
    UserResourceAdmin,
    UserResourceTabularInline,
    VersionAdmin,
)
from utils.ulid import validate_ulid

from .change_batches import managed_kinds
from .dataloaders import load_adjusted_hours
from .models import ChangeBatch, ChangeBatchItem, Contract, ContractChange, Task, TimeEntry

if typing.TYPE_CHECKING:
    from apps.user.models import User


class ContractTaskInline(UserResourceTabularInline):
    model = Task
    ordering = ("pk",)
    autocomplete_fields = ("repository",)
    can_delete = False
    # New tasks get a generated client id
    readonly_fields = ("client_id",)


class HoursMovedInInline(UserResourceTabularInline):
    model = ContractChange
    fk_name = "to_contract"
    fields = ("from_contract", "date", "hours", "description")
    autocomplete_fields = ("from_contract",)
    verbose_name = "hours moved in"
    verbose_name_plural = "Hours moved in"
    extra = 0


class HoursMovedOutInline(UserResourceTabularInline):
    model = ContractChange
    fk_name = "from_contract"
    fields = ("to_contract", "date", "hours", "description")
    autocomplete_fields = ("to_contract",)
    verbose_name = "hours moved out"
    verbose_name_plural = "Hours moved out"
    extra = 0


@admin.register(Contract)
class ContractAdmin(ClientIdAdminMixin, VersionAdmin, UserResourceAdmin):
    search_fields = (
        "project__name",
        "name",
    )
    list_filter = (
        AutocompleteFilterFactory("Project", "project"),
        AutocompleteFilterFactory("Created By", "created_by"),
        "is_archived",
        "is_catch_all",
        "kind",
        "status",
    )
    autocomplete_fields = ("project",)
    list_display = ("name", "created_by", "get_project", "kind", "status", "start_date", "end_date", "is_archived")
    inlines = [HoursMovedInInline, HoursMovedOutInline, ContractTaskInline]
    readonly_fields = ("adjusted_hours",)

    @admin.display(description="Adjusted hours")
    def adjusted_hours(self, obj: Contract) -> float | None:
        return load_adjusted_hours([obj.pk])[0]

    @typing.override
    def get_readonly_fields(self, *args, **kwargs):
        return [*super().get_readonly_fields(*args, **kwargs), "get_scoping_folder"]  # type: ignore[reportAttributeAccessIssue]

    @admin.display(description="Scoping folder")
    def get_scoping_folder(self, obj):
        folder = obj.scoping_folder if obj.pk else None
        return folder or _("Needs a slug on the client, the project and the contract")

    @typing.override
    def get_queryset(self, request: HttpRequest) -> models.QuerySet[Contract]:
        return super().get_queryset(request).select_related("created_by", "project__project_client")

    @admin.display(ordering="project__name", description="Project")
    def get_project(self, obj):
        return obj.project.name


@admin.register(Task)
class TaskAdmin(ClientIdAdminMixin, VersionAdmin, UserResourceAdmin):
    search_fields = ("name", "epic_code")
    list_filter = (
        AutocompleteFilterFactory("Project", "contract__project"),
        AutocompleteFilterFactory("Contract", "contract"),
        AutocompleteFilterFactory("Created By", "created_by"),
        "is_archived",
    )
    autocomplete_fields = ("contract", "repository")
    list_display = ("name", "epic_code", "created_by", "get_project", "get_contract", "is_archived")

    @typing.override
    def get_queryset(self, request: HttpRequest) -> models.QuerySet[Contract]:
        return super().get_queryset(request).select_related("created_by", "contract", "contract__project")

    @admin.display(ordering="contract__project__name", description="Project")
    def get_project(self, obj):
        return obj.contract.project.name

    @admin.display(ordering="contract__name", description="Contract")
    def get_contract(self, obj):
        return obj.contract.name


# Time Entry ----------------------------------------------------
def set_billable(request, queryset, is_billable: bool) -> int:
    """
    Save each changed entry inside one revision, so the change shows in the entry's history
    """
    updated = 0
    with transaction.atomic(), reversion.create_revision():
        reversion.set_user(request.user)
        reversion.set_comment("Marked as billable" if is_billable else "Marked as non-billable")
        for time_entry in queryset.exclude(is_billable=is_billable):
            time_entry.is_billable = is_billable
            time_entry.save(update_fields=("is_billable",))
            updated += 1
    return updated


@admin.action(description="Mark time entries as non-billable", permissions=["change"])
def flag_as_non_billable(modeladmin, request, queryset):
    updated = set_billable(request, queryset, False)
    modeladmin.message_user(
        request,
        ngettext(
            "%d time entry was successfully marked as non-billable.",
            "%d time entries were successfully marked as non-billable.",
            updated,
        )
        % updated,
        messages.SUCCESS,
    )


@admin.action(description="Mark time entries as billable", permissions=["change"])
def flag_as_billable(modeladmin, request, queryset):
    updated = set_billable(request, queryset, True)
    modeladmin.message_user(
        request,
        ngettext(
            "%d time entry was successfully marked as billable.",
            "%d time entries were successfully marked as billable.",
            updated,
        )
        % updated,
        messages.SUCCESS,
    )


class TimeEntryAdminForm(forms.ModelForm):
    def clean_client_id(self) -> str:
        # Existing entries may hold client ids that aren't ULIDs, so the model field doesn't validate them
        client_id = self.cleaned_data["client_id"]
        validate_ulid(client_id)
        return client_id


@admin.register(TimeEntry)
class TimeEntryAdmin(ClientIdAdminMixin, DjangoQLSearchMixin, VersionAdmin):
    form = TimeEntryAdminForm
    fields = (
        "user",
        "task",
        "date",
        "type",
        "status",
        "client_id",
        "start_time",
        "description",
        "duration",
        "duration_adjustment",
        "is_billable",
        "billed_contract",
    )
    list_filter = (
        ("date", DateRangeQuickSelectListFilterBuilder()),
        "type",
        "status",
        "is_billable",
        AutocompleteFilterFactory("Project", "task__contract__project"),
        AutocompleteFilterFactory("Contract", "task__contract"),
        AutocompleteFilterFactory("Billed contract", "billed_contract"),
        AutocompleteFilterFactory("Task", "task"),
        AutocompleteFilterFactory("User", "user"),
    )
    autocomplete_fields = (
        "user",
        "task",
        "billed_contract",
    )
    list_display = (
        "get_contract",
        "get_project",
        "get_task",
        "get_user",
        "type",
        "date",
        "get_description_preview",
        "duration",
        "duration_adjustment",
        "is_billable",
        "status",
    )
    actions = [flag_as_non_billable, flag_as_billable]

    @typing.override
    def get_queryset(self, request: HttpRequest) -> models.QuerySet[Contract]:
        return super().get_queryset(request).select_related("user", "task", "task__contract", "task__contract__project")

    @admin.display(ordering="task__contract__project__name", description="Project")
    def get_project(self, obj):
        return obj.task.contract.project.name

    @admin.display(ordering="task__contract__name", description="Contract")
    def get_contract(self, obj):
        return obj.task.contract.name

    @admin.display(ordering="task__name", description="Task")
    def get_task(self, obj):
        return obj.task.name

    @admin.display(ordering="user__email", description="User")
    def get_user(self, obj):
        return obj.user

    @admin.display(description="Description")
    def get_description_preview(self, obj):
        text = obj.description
        if text is None or len(text) < 100:
            return text
        return text[:100] + "..."


# Change Batch --------------------------------------------------
class ManagedKindsAdminMixin:
    """
    Rows of the kinds the user can manage, as in the GraphQL audit queries. Superusers see every kind
    """

    def get_queryset(self, request: HttpRequest):
        queryset = super().get_queryset(request)  # type: ignore[reportAttributeAccessIssue]
        if getattr(request.user, "is_superuser", False):
            return queryset
        return queryset.filter(kind__in=managed_kinds(typing.cast("User", request.user)))


class ChangeBatchItemInline(ManagedKindsAdminMixin, ReadOnlyAdminMixin, admin.TabularInline):
    model = ChangeBatchItem
    fields = ("index", "kind", "action", "target_id", "user", "before", "after", "caused_by_item")
    readonly_fields = fields
    ordering = ("index",)
    extra = 0


@admin.register(ChangeBatch)
class ChangeBatchAdmin(ManagedKindsAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "id",
        "kind",
        "actor",
        "get_state",
        "auth_method",
        "api_token_name",
        "client_label",
        "get_item_count",
        "created_at",
        "applied_at",
    )
    list_filter = (
        ("created_at", DateRangeQuickSelectListFilterBuilder()),
        AutocompleteFilterFactory("Actor", "actor"),
        AutocompleteFilterFactory("Affected user", "items__user"),
        "kind",
        "state",
        "auth_method",
    )
    fields = (
        "kind",
        "actor",
        "auth_method",
        "api_token",
        "api_token_name",
        "ip_address",
        "reason",
        "client_label",
        "state",
        "failure",
        "created_at",
        "applied_at",
        "applied_auth_method",
        "applied_api_token",
        "applied_api_token_name",
        "applied_ip",
    )
    readonly_fields = fields
    inlines = (ChangeBatchItemInline,)

    @typing.override
    def get_queryset(self, request: HttpRequest) -> models.QuerySet[ChangeBatch]:
        return (
            super().get_queryset(request).select_related("actor").annotate(item_count=models.Count("items", distinct=True))
        )

    @admin.display(description="State", ordering="state")
    def get_state(self, obj: ChangeBatch):
        return obj.get_state().label

    @admin.display(description="Items", ordering="item_count")
    def get_item_count(self, obj):
        return obj.item_count
