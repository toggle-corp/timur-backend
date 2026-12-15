import typing

import reversion
from admin_auto_filters.filters import AutocompleteFilterFactory
from django import forms
from django.contrib import admin, messages
from django.contrib.admin.widgets import AdminTextInputWidget
from django.db import models, transaction
from django.http import HttpRequest
from django.utils.html import format_html
from django.utils.translation import gettext, ngettext
from djangoql.admin import DjangoQLSearchMixin
from rangefilter.filters import DateRangeQuickSelectListFilterBuilder

from apps.common.admin import UserResourceAdmin, UserResourceTabularInline, VersionAdmin
from apps.slack_availability.admin import SuperuserOnlyAdminMixin
from utils.ulid import validate_ulid

from .models import ChangeBatch, ChangeBatchItem, Contract, Task, TimeEntry


class ClientIdWidget(AdminTextInputWidget):
    """
    Text input with a button that fills it with a new ULID
    """

    class Media:
        css = {"all": ("css/admin-client-id.css",)}
        js = ("js/admin-client-id.js",)

    @typing.override
    def render(self, name, value, attrs=None, renderer=None):
        html = super().render(name, value, attrs, renderer)
        return format_html(
            '<span class="client-id-widget">{}'
            '<button type="button" class="button" data-generate-ulid-for="{}">{}</button></span>',
            html,
            (attrs or {}).get("id", ""),
            gettext("Generate ULID"),
        )


class ClientIdAdminMixin:
    """
    Shows client_id with a button that generates a ULID, read only once the record exists
    """

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "client_id":
            kwargs["widget"] = ClientIdWidget
        return super().formfield_for_dbfield(db_field, request, **kwargs)  # type: ignore[reportAttributeAccessIssue]

    def get_readonly_fields(self, request: HttpRequest, obj=None) -> list[str]:
        readonly_fields = list(super().get_readonly_fields(request, obj))  # type: ignore[reportAttributeAccessIssue]
        if obj is None:
            return readonly_fields
        # Clients match their records by client id, so it stays fixed once the record exists
        return [*readonly_fields, "client_id"]


class ContractTaskInline(UserResourceTabularInline):
    model = Task
    ordering = ("pk",)
    can_delete = False
    # New tasks get a generated client id
    readonly_fields = ("client_id",)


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
    )
    autocomplete_fields = ("project",)
    list_display = ("name", "created_by", "get_project", "is_archived")
    inlines = [ContractTaskInline]

    @typing.override
    def get_queryset(self, request: HttpRequest) -> models.QuerySet[Contract]:
        return super().get_queryset(request).select_related("created_by", "project")

    @admin.display(ordering="project__name", description="Project")
    def get_project(self, obj):
        return obj.project.name


@admin.register(Task)
class TaskAdmin(ClientIdAdminMixin, VersionAdmin, UserResourceAdmin):
    search_fields = ("name",)
    list_filter = (
        AutocompleteFilterFactory("Project", "contract__project"),
        AutocompleteFilterFactory("Contract", "contract"),
        AutocompleteFilterFactory("Created By", "created_by"),
        "is_archived",
    )
    autocomplete_fields = ("contract",)
    list_display = ("name", "created_by", "get_project", "get_contract", "is_archived")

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


@admin.action(description="Mark time entries as non-billable")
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


@admin.action(description="Mark time entries as billable")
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
    )
    list_filter = (
        ("date", DateRangeQuickSelectListFilterBuilder()),
        "type",
        "status",
        "is_billable",
        AutocompleteFilterFactory("Project", "task__contract__project"),
        AutocompleteFilterFactory("Contract", "task__contract"),
        AutocompleteFilterFactory("Task", "task"),
        AutocompleteFilterFactory("User", "user"),
    )
    autocomplete_fields = (
        "user",
        "task",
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
class ChangeBatchItemInline(SuperuserOnlyAdminMixin, admin.TabularInline):
    model = ChangeBatchItem
    fields = ("index", "action", "target_id", "user", "before", "after")
    readonly_fields = fields
    ordering = ("index",)
    extra = 0


@admin.register(ChangeBatch)
class ChangeBatchAdmin(SuperuserOnlyAdminMixin, admin.ModelAdmin):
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
