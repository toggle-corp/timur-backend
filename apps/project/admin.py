import functools
import typing

from admin_auto_filters.filters import AutocompleteFilterFactory
from django.contrib import admin, messages
from django.db import transaction
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from apps.common.admin import ClientIdAdminMixin, UserResourceAdmin, UserResourceTabularInline, VersionAdmin
from apps.common.tasks import sync_rows_with_google_calendar

from .models import Client, Contractor, Deadline, Project, ProjectRepository, ProjectSlackChannel


@admin.register(Client)
class ClientAdmin(VersionAdmin, UserResourceAdmin):
    search_fields = ("name",)
    list_display = ("name", "slug", "is_internal")
    list_filter = ("is_internal",)


@admin.register(Contractor)
class ContractorAdmin(VersionAdmin, UserResourceAdmin):
    search_fields = ("name",)
    list_display = ("name",)


@admin.action(description="Sync with google calendar", permissions=["change"])
def sync_with_google_calendar(modeladmin, request, queryset):
    to_process_qs = queryset.exclude(google_calendar_sync_status=Deadline.GoogleCalendarSyncStatus.SUCCESS)
    pks = list(to_process_qs.values_list("pk", flat=True))
    transaction.on_commit(functools.partial(sync_rows_with_google_calendar, Deadline, pks))


@admin.register(Deadline)
class DeadlineAdmin(ClientIdAdminMixin, VersionAdmin, UserResourceAdmin):
    search_fields = ("name",)

    list_display = ("name", "start_date", "end_date")
    list_filter = (
        "is_archived",
        "google_calendar_sync_status",
        AutocompleteFilterFactory("Project", "project"),
        AutocompleteFilterFactory("Contract", "contract"),
    )
    autocomplete_fields = ("contract", "project")
    actions = [sync_with_google_calendar]
    exclude = ("google_calendar_html_link",)

    @typing.override
    def get_readonly_fields(self, *args, **kwargs):
        readonly_fields = super().get_readonly_fields(*args, **kwargs)  # type: ignore[reportAttributeAccessIssue]
        return [
            # To maintain order
            *dict.fromkeys(
                [
                    *readonly_fields,
                    "display_name",
                    "google_calendar_sync_status",
                    "google_calendar_event_id",
                    "google_calendar_html_link_anchor",
                ],
            ),
        ]

    @admin.display(description="Google calendar")
    def google_calendar_html_link_anchor(self, obj):
        if obj.google_calendar_html_link:
            return format_html(
                '<a href="{0}" target="_blank">{0}</a>',
                obj.google_calendar_html_link,
            )
        return "-"

    @typing.override
    def save_model(self, request, obj, form, change):
        obj.google_calendar_sync_status = Deadline.GoogleCalendarSyncStatus.PENDING
        super().save_model(request, obj, form, change)

        # FIXME(thenav56): Make this async with celery
        transaction.on_commit(functools.partial(sync_rows_with_google_calendar, Deadline, [obj.pk]))

        if obj.start_date > timezone.now().date():
            messages.warning(
                request,
                _(
                    "It appears that the start date is in the future. "
                    "This deadline will remain hidden until the start date is reached.",
                ),
            )


class ProjectRepositoryInline(UserResourceTabularInline):
    model = ProjectRepository
    ordering = ("pk",)
    extra = 0


class ProjectSlackChannelInline(UserResourceTabularInline):
    model = ProjectSlackChannel
    ordering = ("purpose",)
    extra = 0


@admin.register(ProjectRepository)
class ProjectRepositoryAdmin(VersionAdmin, UserResourceAdmin):
    search_fields = ("url", "project__name")
    list_display = ("url", "project", "purpose", "is_active")
    list_select_related = ("project",)
    list_filter = ("purpose", "is_active", AutocompleteFilterFactory("Project", "project"))
    autocomplete_fields = ("project",)


@admin.register(Project)
class ProjectAdmin(VersionAdmin, UserResourceAdmin):
    search_fields = ("name",)
    list_filter = (
        "is_archived",
        AutocompleteFilterFactory("Client", "project_client"),
        AutocompleteFilterFactory("Contractor", "contractor"),
    )
    autocomplete_fields = ("tech_lead", "project_manager")
    inlines = [ProjectRepositoryInline, ProjectSlackChannelInline]

    list_display = ("name", "slug", "slide_order", "tech_lead", "project_manager")
    list_select_related = ("tech_lead", "project_manager")
