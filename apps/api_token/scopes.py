"""
API token scopes and their enforcement on the GraphQL schema.

Every GraphQL object/interface type carries a type tag (`type_scope`) and fields can carry a field tag
(`field_scope`). For requests authenticated with an API token, `ApiTokenScopeExtension` checks each resolved
field against:
- the field tag, if any
- the type tag of the field's return type (lists and non-null wrappers are unwrapped)

Rules (token requests only, session requests are not checked):
- An untagged return type is denied (fail closed). For an interface or union return type, the interface and
  every possible concrete type must be tagged, and the token needs the scopes of all of them.
- `ScopeTag.SESSION_ONLY` on a field or type is denied.
- `ScopeTag.ROOT` types (Query, Mutation, public/private roots, `UserMeType`) require a tag on each of their fields,
  scalars included.
- `ScopeTag.NO_SCOPE` needs no scope: containers (pagination, mutation responses), value objects.
- Missing scopes raise a GraphQL error on that field: `missing scope: <scope>`.
"""

import enum
import functools
import typing

from django.db import models
from django.utils.translation import gettext_lazy as _
from graphql import (
    GraphQLError,
    GraphQLField,
    GraphQLInterfaceType,
    GraphQLNamedType,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLUnionType,
    get_named_type,
)
from strawberry.extensions import SchemaExtension
from strawberry.schema.schema_converter import GraphQLCoreConverter
from strawberry.types.base import StrawberryObjectDefinition

if typing.TYPE_CHECKING:
    from graphql import GraphQLResolveInfo

    from apps.user.models import User


class ApiTokenScope(models.TextChoices):
    """
    Per-resource scopes. A write scope also grants read access to the same resource. Other implied scopes are in
    `EXTRA_IMPLIED_SCOPES`.
    """

    MY_TIME_ENTRY_READ = "my_time_entry:read", _("Your time entries: read")
    MY_TIME_ENTRY_WRITE = "my_time_entry:write", _("Your time entries: write")
    JOURNAL_READ = "journal:read", _("Journal: read")
    JOURNAL_WRITE = "journal:write", _("Journal: write")
    PROJECT_READ = "project:read", _("Projects: read")
    PROJECT_WRITE = "project:write", _("Projects: write")
    TASK_WRITE = "task:write", _("Tasks: write")
    CONTRACT_WRITE = "contract:write", _("Contracts: write")
    DEADLINE_WRITE = "deadline:write", _("Deadlines: write")
    USER_READ = "user:read", _("Users: read")
    EVENT_READ = "event:read", _("Events: read")
    EVENT_WRITE = "event:write", _("Events: write")
    QUOTE_READ = "quote:read", _("Quotes: read")
    QUOTE_WRITE = "quote:write", _("Quotes: write")
    TIME_ENTRY_READ = "time_entry:read", _("All users' time entries: read")
    TIME_ENTRY_WRITE = "time_entry:write", _("All users' time entries: write")
    CHANGE_AUDIT_READ = "change_audit:read", _("Change audit: read")
    LEAVE_READ = "leave:read", _("All users' leave and work from home: read")
    CONTEXT_READ = "context:read", _("Project context: read")
    PEOPLE_CONTEXT_READ = "people_context:read", _("People context: read")

    # Extra fields of `enums { ApiTokenScopes }` items (main/graphql/enums.py)
    __enum_collection_fields__ = ("description", "resource", "action", "resource_label", "resource_description")
    __enum_collection_optional_fields__ = ("required_permission",)

    @property
    def description(self) -> str:
        return str(API_TOKEN_SCOPE_DESCRIPTIONS[self])

    @property
    def resource(self) -> str:
        return self.value.partition(":")[0]

    @property
    def action(self) -> str:
        """`read` or `write`"""
        return self.value.partition(":")[2]

    @property
    def resource_label(self) -> str:
        return str(API_TOKEN_RESOURCES[self.resource][0])

    @property
    def resource_description(self) -> str:
        return str(API_TOKEN_RESOURCES[self.resource][1])

    @property
    def required_permission(self) -> str | None:
        """
        What the token's user must be allowed to do for this scope to work, e.g. "Manage tasks". None when any
        user can use it.
        """
        permission = API_TOKEN_SCOPE_PERMISSIONS.get(self)
        return None if permission is None else str(permission[1])


API_TOKEN_SCOPE_DESCRIPTIONS = {
    ApiTokenScope.MY_TIME_ENTRY_READ: _("Read your time entries. Daily time summaries also need Journal: read."),
    ApiTokenScope.MY_TIME_ENTRY_WRITE: _("Create, update and delete your time entries."),
    ApiTokenScope.JOURNAL_READ: _(
        "Read your journal, leave and work-from-home entries. With Users: read, also today's leave and"
        " work-from-home status of every user.",
    ),
    ApiTokenScope.JOURNAL_WRITE: _("Update your journal text, leave and work-from-home entries."),
    ApiTokenScope.PROJECT_READ: _("Read all clients, contractors, projects, contracts, tasks and deadlines."),
    ApiTokenScope.PROJECT_WRITE: _(
        "Plan, apply and discard bulk changes to projects. Includes Projects: read and Project context: read. Only"
        " works for users with the permission to manage projects.",
    ),
    ApiTokenScope.TASK_WRITE: _(
        "Plan, apply and discard bulk changes to tasks. Includes Projects: read. Only works for users with the"
        " permission to manage tasks.",
    ),
    ApiTokenScope.CONTRACT_WRITE: _(
        "Plan, apply and discard bulk changes to contracts. Includes Projects: read and Project context: read. Only"
        " works for users with the permission to manage contracts.",
    ),
    ApiTokenScope.DEADLINE_WRITE: _(
        "Plan, apply and discard bulk changes to deadlines. Includes Projects: read. Only works for users with the"
        " permission to manage deadlines.",
    ),
    ApiTokenScope.USER_READ: _(
        "Read the profiles of all users, with their joining and leaving dates, the day and month of their birthday,"
        " Slack id and GitHub username.",
    ),
    ApiTokenScope.EVENT_READ: _("Read events and holidays."),
    ApiTokenScope.EVENT_WRITE: _(
        "Plan, apply and discard bulk changes to events and holidays. Includes Events: read. Only works for users"
        " with the permission to manage events.",
    ),
    ApiTokenScope.QUOTE_READ: _("Read the stand-up quotes."),
    ApiTokenScope.QUOTE_WRITE: _(
        "Plan, apply and discard bulk changes to stand-up quotes. Includes Quotes: read. Only works for users with the"
        " permission to manage quotes.",
    ),
    ApiTokenScope.TIME_ENTRY_READ: _(
        "Read the time entries of every user and their sums. Includes Your time entries: read. Sums work for users"
        " with the permission to view or to manage all time entries. Single time entries only work for users with the"
        " permission to manage all time entries.",
    ),
    ApiTokenScope.TIME_ENTRY_WRITE: _(
        "Plan, apply and discard bulk changes to the time entries of every user. Only works for users with the"
        " permission to manage all time entries.",
    ),
    ApiTokenScope.CHANGE_AUDIT_READ: _(
        "Read the record of bulk changes made by every user, for the kinds of records the token's user can manage"
        " (time entries, tasks, contracts, projects, deadlines, events, quotes). The context of projects and contracts"
        " also needs Project context: read.",
    ),
    ApiTokenScope.LEAVE_READ: _(
        "Read the leave and work-from-home days of every user, without journal text. Only works for users with the"
        " permission to view or to manage all time entries.",
    ),
    ApiTokenScope.CONTEXT_READ: _(
        "Read the context of projects and contracts: stack, conventions, client roles, risks, scope and notes.",
    ),
    ApiTokenScope.PEOPLE_CONTEXT_READ: _(
        "Read the context of people: focus areas, skills, growth and responsibilities. Your own always; other"
        " people's only with the permission to view them.",
    ),
}


# resource: (label, description)
API_TOKEN_RESOURCES = {
    "my_time_entry": (_("Your time entries"), _("Your time entries and daily time summaries (with Journal: read).")),
    "journal": (
        _("Journal (incl. leave & WFH)"),
        _("Your journal text, leave and work-from-home entries, and today's leave and work-from-home status of every user."),
    ),
    "project": (_("Projects"), _("All clients, contractors, projects, contracts, tasks and deadlines.")),
    "task": (_("Tasks"), _("Bulk changes to tasks. Only for users with the permission to manage tasks.")),
    "contract": (
        _("Contracts"),
        _("Bulk changes to contracts. Only for users with the permission to manage contracts."),
    ),
    "deadline": (
        _("Deadlines"),
        _("Bulk changes to deadlines. Only for users with the permission to manage deadlines."),
    ),
    "user": (_("Users"), _("Profiles of all users.")),
    "event": (
        _("Events"),
        _("Events and holidays, and bulk changes to them. Changes only for users with the permission to manage events."),
    ),
    "quote": (
        _("Quotes"),
        _("Stand-up quotes, and bulk changes to them. Changes only for users with the permission to manage quotes."),
    ),
    "time_entry": (
        _("All users' time entries"),
        _(
            "Time entries of every user, their sums, and bulk changes to them. Sums for users with the permission to"
            " view or to manage all time entries. Single time entries and changes only for users with the permission"
            " to manage all time entries.",
        ),
    ),
    "change_audit": (
        _("Change audit"),
        _("Record of bulk changes, for the kinds of records the token's user can manage."),
    ),
    "leave": (
        _("All users' leave & WFH"),
        _(
            "Leave and work-from-home days of every user. Only for users with the permission to view or to manage all"
            " time entries.",
        ),
    ),
    "context": (_("Project context"), _("Context of projects and contracts for people and agents.")),
    "people_context": (_("People context"), _("Context of people for managers and agents.")),
}


# Scopes that only work for users with a permission: (Django permissions, any one of which is enough; what they
# let the user do)
# NOTE: Permissions are written out rather than imported, as the models of these apps import this module
_MANAGE_ALL_TIME_ENTRIES = (("track.manage_all_time_entries",), _("Manage all time entries"))
# Same permissions as `time_entry_viewers_only` in apps/track/permissions.py
_VIEW_ALL_TIME_ENTRIES = (
    ("track.view_all_time_entries", "track.manage_all_time_entries"),
    _("View or manage all time entries"),
)
API_TOKEN_SCOPE_PERMISSIONS = {
    ApiTokenScope.TASK_WRITE: (("track.manage_tasks",), _("Manage tasks")),
    ApiTokenScope.CONTRACT_WRITE: (("track.manage_contracts",), _("Manage contracts")),
    ApiTokenScope.PROJECT_WRITE: (("project.manage_projects",), _("Manage projects")),
    ApiTokenScope.DEADLINE_WRITE: (("project.manage_deadlines",), _("Manage deadlines")),
    ApiTokenScope.EVENT_WRITE: (("common.manage_events",), _("Manage events")),
    ApiTokenScope.QUOTE_WRITE: (("standup.manage_quotes",), _("Manage quotes")),
    ApiTokenScope.TIME_ENTRY_READ: _VIEW_ALL_TIME_ENTRIES,
    ApiTokenScope.TIME_ENTRY_WRITE: _MANAGE_ALL_TIME_ENTRIES,
    ApiTokenScope.LEAVE_READ: _VIEW_ALL_TIME_ENTRIES,
    # Same permissions as `change_batch_managers_only` in apps/track/permissions.py
    ApiTokenScope.CHANGE_AUDIT_READ: (
        (
            "track.manage_all_time_entries",
            "track.manage_tasks",
            "track.manage_contracts",
            "project.manage_projects",
            "project.manage_deadlines",
            "common.manage_events",
            "standup.manage_quotes",
        ),
        _("Manage time entries, tasks, contracts, projects, deadlines, events or quotes"),
    ),
}


def get_usable_scopes(user: "User") -> list[ApiTokenScope]:
    """
    Scopes that work for the user: those without a required permission, and those with one of whose permissions
    the user has.
    """
    return [
        scope
        for scope in ApiTokenScope
        if scope not in API_TOKEN_SCOPE_PERMISSIONS
        or user.is_superuser
        or any(user.has_perm(permission) for permission in API_TOKEN_SCOPE_PERMISSIONS[scope][0])
    ]


# Scopes implied by a scope, besides `x:read` for every `x:write`
EXTRA_IMPLIED_SCOPES: dict[str, frozenset[str]] = {
    # `timeEntries` returns `TimeEntryType`, which is tagged `my_time_entry:read`
    ApiTokenScope.TIME_ENTRY_READ.value: frozenset({ApiTokenScope.MY_TIME_ENTRY_READ.value}),
    # Planning task, contract and deadline batches needs the ids of contracts and projects. The plans of contracts and
    # projects show their context
    ApiTokenScope.TASK_WRITE.value: frozenset({ApiTokenScope.PROJECT_READ.value}),
    ApiTokenScope.CONTRACT_WRITE.value: frozenset({ApiTokenScope.PROJECT_READ.value, ApiTokenScope.CONTEXT_READ.value}),
    ApiTokenScope.PROJECT_WRITE.value: frozenset({ApiTokenScope.CONTEXT_READ.value}),
    ApiTokenScope.DEADLINE_WRITE.value: frozenset({ApiTokenScope.PROJECT_READ.value}),
}


def _directly_implied_scopes(scope: str) -> set[str]:
    implied = set(EXTRA_IMPLIED_SCOPES.get(scope, ()))
    resource, _sep, action = scope.partition(":")
    if action == "write" and f"{resource}:read" in ApiTokenScope.values:
        implied.add(f"{resource}:read")
    return implied


def with_implied_scopes(scopes: typing.Iterable[str]) -> set[str]:
    """
    Add the implied scopes, transitively: `x:read` for every `x:write`, and `EXTRA_IMPLIED_SCOPES`.
    """
    result = {str(scope) for scope in scopes}
    pending = list(result)
    while pending:
        for implied in _directly_implied_scopes(pending.pop()):
            if implied not in result:
                result.add(implied)
                pending.append(implied)
    return result


class ScopeTag(enum.Enum):
    NO_SCOPE = "no_scope"
    """No scope needed. Access is controlled by the parent field (containers, value objects, public roots)."""

    SESSION_ONLY = "session_only"
    """Never available to API tokens."""

    ROOT = "root"
    """No scope needed for the type itself, but each of its fields (scalars included) must carry a field tag."""


Tag = ScopeTag | frozenset[ApiTokenScope]

TYPE_TAG_ATTR = "__api_token_scope__"
FIELD_TAG_KEY = "api_token_scope"

_TypeT = typing.TypeVar("_TypeT", bound=type)


def _make_tag(values: tuple[ApiTokenScope | ScopeTag, ...]) -> Tag:
    if len(values) == 1 and isinstance(values[0], ScopeTag):
        return values[0]
    if values and all(isinstance(value, ApiTokenScope) for value in values):
        return frozenset(typing.cast("tuple[ApiTokenScope, ...]", values))
    raise ValueError(f"Use one ScopeTag or one or more ApiTokenScope values, got {values!r}")


def type_scope(*values: ApiTokenScope | ScopeTag) -> typing.Callable[[_TypeT], _TypeT]:
    """
    Class decorator to tag a strawberry type. Tags are not inherited by subclasses.
    """
    tag = _make_tag(values)

    def decorator(cls: _TypeT) -> _TypeT:
        setattr(cls, TYPE_TAG_ATTR, tag)
        return cls

    return decorator


def field_scope(*values: ApiTokenScope | ScopeTag) -> dict[str, Tag]:
    """
    Field metadata to tag a strawberry field: `@strawberry.field(metadata=field_scope(...))`.
    """
    return {FIELD_TAG_KEY: _make_tag(values)}


def get_type_tag(graphql_type: GraphQLNamedType) -> Tag | None:
    definition = graphql_type.extensions.get(GraphQLCoreConverter.DEFINITION_BACKREF)
    if not isinstance(definition, StrawberryObjectDefinition):
        return None
    # Specialized generics (e.g. CountList[ProjectType]) use the tag of the generic type
    while definition.concrete_of is not None:
        definition = definition.concrete_of
    return definition.origin.__dict__.get(TYPE_TAG_ATTR)


def get_field_tag(graphql_field: GraphQLField) -> Tag | None:
    strawberry_field = graphql_field.extensions.get(GraphQLCoreConverter.DEFINITION_BACKREF)
    if strawberry_field is None:
        return None
    return (strawberry_field.metadata or {}).get(FIELD_TAG_KEY)


class Denied(typing.NamedTuple):
    reason: str


def get_return_type_tags(schema: GraphQLSchema, return_type: GraphQLNamedType) -> list[Tag | None] | None:
    """
    Tags that apply to a field returning `return_type`, or None for leaf types (scalars, enums).
    Abstract types use their own tag (interfaces) and the tags of every possible concrete type, since the
    concrete type is only known after the field resolves.
    """
    if isinstance(return_type, GraphQLObjectType):
        return [get_type_tag(return_type)]
    if isinstance(return_type, GraphQLInterfaceType):
        return [get_type_tag(return_type), *(get_type_tag(t) for t in schema.get_possible_types(return_type))]
    if isinstance(return_type, GraphQLUnionType):
        return [get_type_tag(t) for t in schema.get_possible_types(return_type)]
    return None


@functools.cache
def get_field_requirement(
    schema: GraphQLSchema,
    parent_type: GraphQLObjectType,
    field_name: str,
) -> frozenset[ApiTokenScope] | Denied:
    """
    Scopes a token needs to resolve `parent_type.field_name`, or Denied.
    """
    if field_name.startswith("__") or parent_type.name.startswith("__"):
        # Introspection
        return frozenset()
    graphql_field = parent_type.fields[field_name]
    denied = Denied(f"{parent_type.name}.{field_name} is not available to API tokens")
    required: set[ApiTokenScope] = set()

    field_tag = get_field_tag(graphql_field)
    if field_tag is None and get_type_tag(parent_type) is ScopeTag.ROOT:
        return denied
    if field_tag is ScopeTag.SESSION_ONLY:
        return denied
    if isinstance(field_tag, frozenset):
        required |= field_tag

    for type_tag in get_return_type_tags(schema, get_named_type(graphql_field.type)) or []:
        if type_tag is None or type_tag is ScopeTag.SESSION_ONLY:
            return denied
        if isinstance(type_tag, frozenset):
            required |= type_tag
    return frozenset(required)


SCOPE_DENIAL_CODES = frozenset({"token_not_allowed", "missing_scope"})


def is_scope_denial(error: GraphQLError) -> bool:
    return (error.extensions or {}).get("code") in SCOPE_DENIAL_CODES


def missing_scope_error(missing: list[str]) -> GraphQLError:
    return GraphQLError(
        f"missing scope: {', '.join(missing)}",
        extensions={"code": "missing_scope", "scopes": missing},
    )


def check_token_scopes(info, *scopes: ApiTokenScope) -> None:
    """
    Raise the missing scope error when a token request lacks one of `scopes`. Session requests pass.
    For arguments that expose another resource's data, which the field and type tags can't cover.
    """
    request = getattr(info.context, "request", None)
    token = getattr(request, "api_token", None)
    if token is None:
        return
    token_scopes = with_implied_scopes(token.scopes)
    missing = sorted({scope.value for scope in scopes if scope.value not in token_scopes})
    if missing:
        raise missing_scope_error(missing)


def has_token_scope(info, scope: ApiTokenScope) -> bool:
    """
    Whether a token request has the scope. Session requests have every scope.
    For values that a field leaves out without the scope, instead of failing.
    """
    token = getattr(getattr(info.context, "request", None), "api_token", None)
    return token is None or scope.value in with_implied_scopes(token.scopes)


def check_token_any_scope(info, *scopes: ApiTokenScope) -> None:
    """
    Raise the missing scope error when a token request has none of `scopes`. Session requests pass.
    For fields whose scope depends on the object they act on, checked again once the object is known.
    """
    request = getattr(info.context, "request", None)
    token = getattr(request, "api_token", None)
    if token is None:
        return
    token_scopes = with_implied_scopes(token.scopes)
    if any(scope.value in token_scopes for scope in scopes):
        return
    values = sorted(scope.value for scope in scopes)
    if len(values) == 1:
        raise missing_scope_error(values)
    raise GraphQLError(
        f"missing scope: one of {', '.join(values)}",
        extensions={"code": "missing_scope", "scopes": values},
    )


class ApiTokenScopeExtension(SchemaExtension):
    """
    Checks the scopes of API token requests for every resolved field. Session requests pass through.
    """

    @typing.override
    def resolve(self, _next, root, info: "GraphQLResolveInfo", *args, **kwargs):
        request = getattr(info.context, "request", None)
        token = getattr(request, "api_token", None)
        if token is None:
            return _next(root, info, *args, **kwargs)

        requirement = get_field_requirement(info.schema, info.parent_type, info.field_name)
        if isinstance(requirement, Denied):
            raise GraphQLError(requirement.reason, extensions={"code": "token_not_allowed"})
        token_scopes = with_implied_scopes(token.scopes)
        missing = sorted(scope.value for scope in requirement if scope.value not in token_scopes)
        if missing:
            raise missing_scope_error(missing)
        return _next(root, info, *args, **kwargs)
