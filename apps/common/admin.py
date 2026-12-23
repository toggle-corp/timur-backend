import typing

from django.contrib import admin
from django.contrib.admin.widgets import AdminTextInputWidget
from django.db import models
from django.http import HttpRequest
from django.utils.html import format_html
from django.utils.translation import gettext
from djangoql.admin import DjangoQLSearchMixin
from reversion.admin import VersionAdmin as OgVersionAdmin

from .models import Event, UserResource
from .tasks import sync_event_with_google_calendar

DjangoModel = typing.TypeVar("DjangoModel", bound=models.Model)


# -- Abstracts
class VersionAdmin(OgVersionAdmin):
    history_latest_first = True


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


class ReadOnlyAdminMixin:
    """
    View permission only: nobody, superusers included, can add, change or delete
    """

    def has_add_permission(self, *_, **__):
        return False

    def has_change_permission(self, *_, **__):
        return False

    def has_delete_permission(self, *_, **__):
        return False


class PreventDeleteAdminMixin:
    def has_delete_permission(self, request, obj=None):
        return False


class UserResourceAdmin(DjangoQLSearchMixin, admin.ModelAdmin):
    @typing.override
    def get_list_display(self, request):
        list_display = super().get_list_display(request)
        for field in ["created_by", "modified_by"]:
            if field not in list_display:
                list_display = [
                    *list_display,
                    field,
                ]
        return list_display

    @typing.override
    def get_readonly_fields(self, *args, **kwargs):
        readonly_fields = super().get_readonly_fields(*args, **kwargs)  # type: ignore[reportAttributeAccessIssue]
        return [
            # To maintain order
            *dict.fromkeys(
                [
                    *readonly_fields,
                    "created_at",
                    "created_by",
                    "modified_at",
                    "modified_by",
                ],
            ),
        ]

    @typing.override
    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        obj.modified_by = request.user
        super().save_model(request, obj, form, change)  # type: ignore[reportAttributeAccessIssue]

    @typing.override
    def save_formset(self, request, form, formset, change) -> None:
        if not issubclass(formset.model, UserResource):
            return super().save_formset(request, form, formset, change)
        # https://docs.djangoproject.com/en/4.2/ref/contrib/admin/#django.contrib.admin.ModelAdmin.save_formset
        instances = formset.save(commit=False)
        for obj in formset.deleted_objects:
            obj.delete()
        for instance in instances:
            # UserResource changes
            if instance.pk is None:
                instance.created_by = request.user
            instance.modified_by = request.user
            instance.save()
        return None

    @typing.override
    def get_queryset(self, request: HttpRequest) -> models.QuerySet[DjangoModel]:
        return super().get_queryset(request).select_related("created_by", "modified_by")


class UserResourceTabularInline(admin.TabularInline):
    @typing.override
    def get_readonly_fields(self, *args, **kwargs):
        readonly_fields = super().get_readonly_fields(*args, **kwargs)  # type: ignore[reportAttributeAccessIssue]
        return [
            # To maintain order
            *dict.fromkeys(
                [
                    *readonly_fields,
                    "created_at",
                    "created_by",
                    "modified_at",
                    "modified_by",
                ],
            ),
        ]


# -- Common Models
@admin.action(description="Sync with google calendar", permissions=["change"])
def sync_with_google_calendar(modeladmin, request, queryset):
    to_process_qs = queryset.exclude(
        google_calendar_sync_status=Event.GoogleCalendarSyncStatus.SUCCESS,
    )
    for event in to_process_qs.iterator():
        sync_event_with_google_calendar(event)


@admin.register(Event)
class EventAdmin(ClientIdAdminMixin, VersionAdmin, UserResourceAdmin):
    search_fields = ("name",)
    list_display = ("name", "type", "start_date", "end_date")
    list_filter = ("type", "google_calendar_sync_status")
    ordering = ("start_date",)
    exclude = ("google_calendar_html_link",)
    actions = [sync_with_google_calendar]

    @typing.override
    def get_readonly_fields(self, *args, **kwargs):
        readonly_fields = super().get_readonly_fields(*args, **kwargs)  # type: ignore[reportAttributeAccessIssue]
        return [
            # To maintain order
            *dict.fromkeys(
                [
                    *readonly_fields,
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
        obj.google_calendar_sync_status = Event.GoogleCalendarSyncStatus.PENDING
        super().save_model(request, obj, form, change)
        # FIXME(thenav56): Make this async with celery
        sync_event_with_google_calendar(obj)
