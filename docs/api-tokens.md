# API tokens

Personal API tokens let a user call the GraphQL API (`/graphql/`) from scripts. A token acts as the user who created it, limited to the scopes picked at creation.

Code: `apps/api_token/`.

## Token

- Format: `tc_timur_` followed by 40 random characters (`[A-Za-z0-9]`).
- Storage: only the SHA-256 hash of the full token and `prefix` (the first 8 random characters, after `tc_timur_`) are stored. The full token is returned once, in the `createApiToken` response, and can't be recovered.
- Fields: `user`, `name`, `prefix`, `hash`, `scopes`, `allowed_networks`, `created_at`, `expires_at`, `last_used_at`, `revoked_at`, `expiry_reminder_sent_at`, `expired_notice_sent_at`.
- Tokens can't be changed after creation (no rename, no scope change, no network change, no new expiry).
- Name: trimmed, not blank, at most 100 characters, printable characters only. Unique per user among active tokens (case-insensitive).
- Limit: 10 active tokens per user. Expired and revoked tokens don't count.
- The name and limit checks run while holding a lock on the user row, so parallel creates for one user can't exceed them.
- Expiry: `expiresAt` is a `DateTime`. The client sends the end of the chosen day in the user's local time, converted to UTC. It must be more than 1 hour and at most 367 days from now (the extra days let the end of the local day one year ahead fit in every timezone, with room for client clock skew). A value without an offset is read as UTC. It is stored as given, in UTC. There is no "never expires" option.
- Times: the API takes and returns datetimes in ISO 8601, and returns them in UTC.
- Revoke: sets `revoked_at` (soft delete). `revokeApiToken` on an expired token returns the error "Token has already expired". Superusers can still revoke expired tokens in Django admin.
- `myApiTokens` lists active tokens, plus expired and revoked tokens for 30 days after `expires_at` or `revoked_at`.
- Status: `REVOKED` if `revoked_at` is set, else `EXPIRED` if `expires_at` has passed, else `ACTIVE`.

## Authentication

Send the token in the `Authorization` header:

```
Authorization: Bearer tc_timur_...
```

- Only the GraphQL view reads this header (`CustomAsyncGraphQLView.dispatch`, `dispatch_with_api_token` in `apps/api_token/auth.py`). Other endpoints ignore it.
- When a request has an `Authorization` header, the token decides the request user and the session cookie is ignored, even if the token is invalid. Requests without an `Authorization` header use the session.
- The header must hold exactly one `Bearer <token>` value. The scheme is case-insensitive and may be followed by any whitespace. Anything else is rejected as `invalid_token`: another scheme (`Basic`, `Token`, ...), a missing token, extra parts, or several values (repeated `Authorization` headers arrive comma-joined).
- Every GraphQL response carries `Vary: Authorization`, so a cache never reuses a response without a token for a request with one. Responses to requests with an `Authorization` header (including 401s and 500 error pages) also carry `Cache-Control: private, no-store`. Both are set by `main.middlewares.GraphQLCacheHeadersMiddleware`, which also sees the responses Django builds for unhandled exceptions.
- If the token can't be used, the view returns HTTP 401 with `WWW-Authenticate: Bearer ...` (HTTP 403 without it for `network_not_allowed`) before running the query:

  ```json
  {"errors": [{"message": "API token has expired", "extensions": {"code": "token_expired"}}]}
  ```

  | Code | When |
  |---|---|
  | `invalid_token` | Empty, malformed (other scheme, no token, extra parts, several values) or unknown token |
  | `token_revoked` | `revoked_at` is set |
  | `token_expired` | `expires_at` has passed |
  | `user_inactive` | The user has `is_active=False`. The token is not revoked and works again if the user is reactivated |
  | `network_not_allowed` | HTTP 403. The token is valid, but the client IP is outside its allowed networks (see [Networks](#networks)). Checked after the codes above |

- `last_used_at` is written at most once every 60 seconds per token, and only for accepted requests (not on 401 or 403).
- Every request with an `Authorization` header writes one INFO log line `API token request` (logger `apps.api_token.auth`). Its context has the client IP, the HTTP `status` and a `result`:

  | `result` | When | Extra fields |
  |---|---|---|
  | `executed` | The operation ran (it may still have field errors, such as missing scopes) | `token_id`, `user_id`, `operation_name` |
  | `pre_execution_error` | Rejected before any resolver ran | same, plus `error` (category, below) and, for `limit_exceeded`, `limit` (`depth`, `aliases` or `tokens`) |
  | `http_error` | Rejected by the view (a body that isn't JSON, no query, a mutation over GET) or the view raised (`status` 500) | `token_id`, `user_id`, `operation_name` when known |
  | `unauthorized` | HTTP 401 | `code`; `token_id` and `user_id` when the token was found (revoked, expired, inactive user); `token_prefix` when the value looks like a token |
  | `forbidden` | HTTP 403: a valid token used from a network it isn't allowed on | `code` (`network_not_allowed`), `token_id`, `user_id`, `token_prefix` |

  `error` is one of `syntax_error`, `validation_error`, `variable_error`, `invalid_operation` (unknown `operationName`, or no operation in the document), `limit_exceeded` or `internal_error`. Error messages are never logged: they can quote the query or submitted variable values.

  `ApiTokenAuditExtension` records the operation name and outcome; `dispatch_with_api_token` writes the line. The client IP (`ip`) is `REMOTE_ADDR` unless that address is in `TRUSTED_PROXY_NETWORKS`; then the `X-Forwarded-For` entries are read from the right, skipping addresses in `TRUSTED_PROXY_NETWORKS`, and the first other entry is the client. Entries further left are set by the client and never read. When the IP can't be determined (a trusted peer with no `X-Forwarded-For`, an entry that isn't a bare IP, or only trusted entries), `ip` is null and `remote_addr` holds `REMOTE_ADDR`. `X-Real-IP` and `Forwarded` are ignored. The token itself is never logged, at most its 8-character prefix.
- No rate limiting.

Proxy and network settings:

| Env | Use |
|---|---|
| `TRUSTED_PROXY_NETWORKS` | Comma-separated IPs or CIDRs of every proxy hop in front of the app (the edge reverse proxy and the ingress pods). Empty by default: `X-Forwarded-For` is then never read and the client IP is `REMOTE_ADDR`. Update it whenever the proxy chain changes. An invalid value fails at startup |
| `API_TOKEN_OFFICE_NETWORKS` | Comma-separated IPs or CIDRs of the office network, the `office` alias (see [Networks](#networks)). Empty by default: `office` tokens then work from nowhere. An invalid value fails at startup |

## Networks

`allowed_networks` limits where a token can be used from, so a leaked token can't be used from the public internet.

- It holds network aliases, not addresses. The only alias is `office`: the networks in `API_TOKEN_OFFICE_NETWORKS`. Aliases are resolved from settings on every request, so changing the env applies to every token.
- An empty list means any network.
- `createApiToken` takes `allowedNetworks: [ApiTokenNetworkEnum!]`. Omitted, it is `[OFFICE]`; `[]` means any network. Duplicates are dropped and the list is stored sorted. It can't be changed after creation.
- Existing tokens are migrated to `office` (`api_token.0006_apitoken_allowed_networks`).
- `ApiTokenType.allowedNetworks` returns the list, and `enums { ApiTokenAllowedNetworks { key label } }` lists the aliases.
- The check runs after the token checks (invalid, revoked, expired, inactive user), so a 403 `network_not_allowed` always means a valid token.

A token with aliases is accepted only when all of these hold, and is rejected otherwise:

1. The client IP is known (see the client IP rules above; a trusted peer without `X-Forwarded-For` has none).
2. `TRUSTED_PROXY_NETWORKS` is set. Without it the app can't tell a proxy from a client.
3. The client IP is not in `TRUSTED_PROXY_NETWORKS`. A proxy address never counts as the office, even when it is inside `API_TOKEN_OFFICE_NETWORKS`.
4. The client IP is inside the networks of at least one alias. An alias whose setting is empty matches nothing.

Accepted risk: a client that reaches the app directly, without going through the proxies (for example from inside the cluster), can send its own `X-Forwarded-For` from an address in `TRUSTED_PROXY_NETWORKS` and claim an office IP. Such a client is already inside the network.

## Scopes

| Scope | Grants |
|---|---|
| `my_time_entry:read` | Your own time entries (`myTimeEntries`). `dailySummary` needs `my_time_entry:read` and `journal:read` |
| `my_time_entry:write` | `createTimeEntry`, `updateTimeEntry`, `bulkTimeEntry`, `cudTimeEntry` |
| `journal:read` | Your journal (text, leave, work from home). With `user:read`, also today's leave and work-from-home status of every user (`leaveToday`, `workFromHomeToday`) |
| `journal:write` | `updateJournal` |
| `project:read` | Clients, contractors, projects, contracts, tasks, deadlines |
| `task:write` | `planTaskBatch`, and `applyChangeBatch` / `discardChangeBatch` for task batches. Includes `project:read` |
| `contract:write` | `planContractBatch`, and `applyChangeBatch` / `discardChangeBatch` for contract batches. Includes `project:read` and `context:read` |
| `project:write` | `planProjectBatch`, and `applyChangeBatch` / `discardChangeBatch` for project batches. Includes `project:read` and `context:read` |
| `deadline:write` | `planDeadlineBatch`, and `applyChangeBatch` / `discardChangeBatch` for deadline batches. Includes `project:read` |
| `user:read` | Profiles of all users (`UserType`), with joining and leaving dates, day and month of the birthday, Slack id and GitHub username |
| `event:read` | Events and holidays |
| `event:write` | `planEventBatch`, and `applyChangeBatch` / `discardChangeBatch` for event batches. Includes `event:read` |
| `quote:read` | Stand-up quotes (`quotes`, `QuoteType`) |
| `quote:write` | `planQuoteBatch`, and `applyChangeBatch` / `discardChangeBatch` for quote batches. Includes `quote:read` |
| `time_entry:read` | Every user's time entries (`timeEntries`, paginated) and their grouped sums (`timeEntryAggregates`). Also the `billing` of time entries, for users who can manage all of them. Includes `my_time_entry:read`, the scope of `TimeEntryType` and `TimeEntryAggregateRowType`. With only `track.view_all_time_entries`, the user reads the sums and not `timeEntries` |
| `time_entry:write` | `planTimeEntryBatch`, and `applyChangeBatch` / `discardChangeBatch` for time entry batches. Includes `time_entry:read` |
| `change_audit:read` | The record of change batches (`changeBatches`, `changeBatchItems`), for the kinds the token's user can manage. The context of projects and contracts also needs `context:read` |
| `leave:read` | Every user's leave and work-from-home days (`userAvailabilities`), without journal text |
| `context:read` | Context text of projects and contracts: `ProjectType.stack`, `docsUrl`, `conventions`, `clientRoles`, `risks`, `notes`; `ContractType.scope`, `outOfScope`, `definitionOfDone`, `clientExpectations`, `notes`. Repositories, tech lead, project manager, Slack channels, contract kind, status, dates, hours and hour changes need only `project:read` |
| `people_context:read` | Context of people: `context { focusAreas skills growingInto responsibilities notes }` on `UserType` and `me`. Your own always; other people's only with the `user.view_user_context` permission, else `null` |

Some scopes only work when the token's user has a permission (superusers have them all). The Project Manager, Quote Manager and HR groups hold these permissions; [admin-access.md](admin-access.md) lists which group has which. The scopes can be picked at token creation by any user.

| Scope | Permission | Group | Error without it |
|---|---|---|---|
| `time_entry:read` (`timeEntryAggregates`), `leave:read` | `track.view_all_time_entries` or `track.manage_all_time_entries` | HR, Project Manager | "Only users who can view or manage all time entries can access this" |
| `time_entry:read` (`timeEntries`), `time_entry:write` | `track.manage_all_time_entries` | Project Manager | "Only users who can manage all time entries can access this" |
| `task:write` | `track.manage_tasks` | Project Manager | "Only users who can manage tasks can access this" |
| `contract:write` | `track.manage_contracts` | Project Manager | "Only users who can manage contracts can access this" |
| `project:write` | `project.manage_projects` | Project Manager | "Only users who can manage projects can access this" |
| `deadline:write` | `project.manage_deadlines` | Project Manager | "Only users who can manage deadlines can access this" |
| `event:write` | `common.manage_events` | Project Manager | "Only users who can manage events can access this" |
| `quote:write` | `standup.manage_quotes` | Project Manager, Quote Manager | "Only users who can manage quotes can access this" |
| `change_audit:read` | Any of the seven | Project Manager (every kind), Quote Manager (quotes) | "Only users who can manage all time entries, tasks, contracts, projects, deadlines, events or quotes can access this" |

`applyChangeBatch` and `discardChangeBatch` take the write scope of the batch's kind, checked once the batch is loaded. A token with none of the seven write scopes gets `missing scope: one of contract:write, deadline:write, event:write, project:write, quote:write, task:write, time_entry:write`. See [bulk-changes.md](bulk-changes.md) and [time-entry-analytics.md](time-entry-analytics.md).

`leave:read` is a separate scope: `journal:read` keeps covering only your own journal, so tokens created before `leave:read` existed can't read other users' leave.

- A write scope includes read, and `time_entry:read` includes `my_time_entry:read` (but not `my_time_entry:write`). `task:write`, `contract:write` and `deadline:write` include `project:read`, and `contract:write` and `project:write` include `context:read`. Implied scopes apply transitively, so `time_entry:write` also includes `my_time_entry:read`. On create, implied scopes are stored with the picked ones, so the token list shows them all. The scope check also grants implied scopes.
- Scopes are listed in `enums { ApiTokenScopes { key label description resource action resourceLabel resourceDescription } }`. `resource` is the part before `:` (e.g. `my_time_entry`) and `action` the part after (`read` or `write`), so clients can group read and write per resource.
- New scopes are never added to existing tokens.
- Existing tokens are migrated to `my_time_entry:*`: migration `api_token.0004_rename_time_entry_scopes` rewrites `time_entry:read` / `time_entry:write` on tokens created when those scopes meant your own time entries to `my_time_entry:read` / `my_time_entry:write`, and `all_time_entry:*` to `time_entry:*`.
- `enums` needs no scope. `public { me }` works for any token, except fields that read other resources (`leaveToday` and `workFromHomeToday` need `journal:read`, `myLastWorkingDate` needs `journal:read` and `event:read`, `context` needs `people_context:read`).
- Session only (token requests get an error):
  - token management: `myApiTokens`, `createApiToken`, `revokeApiToken`
  - session: `public.login`, `public.logout`, `me.loginExpire`
  - daily standup: `dailyStandup` and all standup types except `QuoteType`, which `quote:read` covers
- Session requests have no scope checks.

### Enforcement

`ApiTokenScopeExtension` (`apps/api_token/scopes.py`) is a Strawberry schema extension. For token requests it checks every resolved field, at any depth, against:

1. The field tag, if the field has one.
2. The type tag of the field's return type, after unwrapping lists and non-null. For an interface return type, the interface and every type that implements it. For a union, every member type. The concrete type is only known after the field resolves, so the token needs the scopes of all of them.

Fields that return scalars or enums are covered by their parent's type tag. Values computed from the holiday calendar (`dailySummary.isHoliday`/`targetMinutes`, `DeadlineType.totalDays`/`usedDays`/`remainingDays`) don't require `event:read`. A scalar field that exposes another resource's data needs its own field tag, e.g. `UserType.leaveToday` is tagged `journal:read`, and `TimeEntryAggregateRowType.projectId` is tagged `project:read`.

Arguments can expose another resource's data too: grouping `timeEntryAggregates` by `PROJECT` splits its rows by project even when `projectId` isn't selected. Such resolvers call `check_token_scopes(info, ...)` (`apps/api_token/scopes.py`), which raises the same `missing_scope` error. It covers the `groupBy` dimensions `DEPARTMENT` (`user:read`), `PROJECT`, `CONTRACT` and `CLIENT` (`project:read`), and the `TimeEntryFilter` filters `departments` (`user:read`), `clients`, `project`, `projects`, `contract`, `contracts`, `task` and `tasks` (`project:read`).

Some fields need a scope that depends on the object they act on. `applyChangeBatch` and `discardChangeBatch` carry the field tag `ScopeTag.NO_SCOPE`. Their resolver calls `check_token_any_scope(info, ...)` with the write scopes of every batch kind before it loads the batch, then `check_token_scopes(info, ...)` with the write scope of the batch's kind.

So `myTimeEntries { task { contract { project { id } } } user { id } }` needs `my_time_entry:read` (the root field and `TimeEntryType`), `project:read` (`TaskType`, `ContractType`, `ProjectType`) and `user:read` (`UserType`).

A missing scope is a GraphQL error on that field with message `missing scope: <scope>` and `extensions.code = "missing_scope"`. The field does not resolve, so a mutation without its write scope never runs. As usual in GraphQL, an error on a non-null field nulls its nearest nullable parent.

The rules fail closed. A token request is denied (`extensions.code = "token_not_allowed"`) when:

- the return type (or, for an interface or union, any possible type) has no type tag,
- the field or its return type is tagged `ScopeTag.SESSION_ONLY`,
- the field belongs to a `ScopeTag.ROOT` type (`Query`, `Mutation`, `PublicQuery`, `PrivateQuery`, `PublicMutation`, `PrivateMutation`, `UserMeType`) and has no field tag. This includes scalar fields, so a new field on `public` or `me` is closed to tokens until it is tagged.

A scope denial is logged at INFO (logger `strawberry.execution`, message `API token scope denial: ...`) without a traceback, so it doesn't reach Sentry.

### Tagging

Type tags (class decorator, placed above the Strawberry decorator):

```python
from apps.api_token.scopes import ApiTokenScope, ScopeTag, field_scope, type_scope


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Project)
class ProjectType: ...


@type_scope(ScopeTag.NO_SCOPE)  # containers and value objects
@strawberry.type
class CountList(Generic[T]): ...
```

Field tags (field metadata):

```python
@strawberry_django.field(metadata=field_scope(ApiTokenScope.MY_TIME_ENTRY_READ, ApiTokenScope.JOURNAL_READ))
async def daily_summary(...) -> list[DailySummaryType]: ...

@strawberry.mutation(metadata=field_scope(ApiTokenScope.MY_TIME_ENTRY_WRITE))
async def create_time_entry(...) -> MutationResponseType[TimeEntryType]: ...

projects: CountList[ProjectType] = pagination_field(..., metadata=field_scope(ApiTokenScope.PROJECT_READ))

# Field helpers take the same metadata
first_name = string_field(User.first_name, metadata=field_scope(ScopeTag.NO_SCOPE))
```

| Tag | Meaning |
|---|---|
| `ApiTokenScope...` (one or more) | Token needs all listed scopes |
| `ScopeTag.NO_SCOPE` | No scope needed. Use for containers (pagination, mutation responses, errors) and value objects |
| `ScopeTag.SESSION_ONLY` | Never available to tokens |
| `ScopeTag.ROOT` | Type needs no scope, but each of its fields, scalars included, must have a field tag |

Rules for new code:

- Every new object or interface type reachable from the schema needs a type tag. Tags are not inherited, so a subclass needs its own. Interfaces used as mixins can be `NO_SCOPE`, because a field returning the interface also needs the scopes of every implementing type.
- A scalar or enum field that derives its value from another resource needs a field tag with that resource's scope.
- Specialized generics (`CountList[ProjectType]`, `MutationResponseType[TimeEntryType]`) use the tag of the generic class.
- Every new field on a `ROOT` type (`PublicQuery`, `PrivateQuery`, `PublicMutation`, `PrivateMutation`, `UserMeType`) needs a field tag. Mutations take the write scope. `UserMeType` inherits the fields of `UserBaseType`, so those carry field tags too.
- A new scope goes in `ApiTokenScope` with a description in `API_TOKEN_SCOPE_DESCRIPTIONS`. A new resource also needs a label and description in `API_TOKEN_RESOURCES`.

`apps/api_token/tests/test_schema.py` walks every type reachable from `Query` and `Mutation` (field return types, implemented interfaces, interface implementations and union members) and fails on any untagged type or any untagged field (scalars included) of a `ROOT` type, so CI catches a missing tag. It can't detect a scalar field on a scoped type that leaks another resource's data; that needs review.

## Limits and errors

These apply to every request, session or token (`main/graphql/limits.py`, `main/graphql/errors.py`):

| Limit | Value | Error |
|---|---|---|
| Query depth (nested fields with a selection; introspection fields ignored) | 12 | `'<operation>' exceeds maximum operation depth of 12` |
| Aliases per operation | 15 | `16 aliases found. Allowed: 15` |
| Selections of each heavy field per operation: `timeEntries`, `timeEntryAggregates`, `userAvailabilities`, `changeBatchItems` (on `PrivateQuery`) and `occupancy` (on `DailyStandUpType`) | 1 | `'timeEntryAggregates' is selected more than once. Allowed: once per operation` |
| Introspection depth (`__schema` / `__type` selection, all fields counted) | 16 | `Maximum introspection depth exceeded` |
| Nested introspection lists (`fields`, `interfaces`, `possibleTypes`, `inputFields`) | 2 | `Maximum introspection depth exceeded` |
| Tokens per document | 500 | `Syntax Error: Document contains more than 500 tokens. Parsing aborted.` |
| `dailySummary` date range | 366 days | `Date range can be at most 366 days.` |
| `timeEntryAggregates` date range | 731 days | `Date range can be at most 731 days.` (`limit`: `date_range`) |
| `userAvailabilities` date range | 366 days | `Date range can be at most 366 days.` (`limit`: `date_range`) |
| `timeEntryAggregates` dimensions | 4 | `groupBy can have at most 4 dimensions.` (`limit`: `group_by`) |
| `timeEntryAggregates` page size | 5000 rows (1000 by default) | A larger `limit` returns 5000 rows; the response's `limit` is the page size used |
| `pagination` of every paginated field | `offset` 0 or more, `limit` -1 (default page size) or more | `Pagination offset can't be negative.` / `Pagination limit can't be negative.` (`code`: `invalid_argument`, `argument`: `pagination.offset` / `pagination.limit`) |

Depth and aliases are counted per operation with every fragment spread expanded (each fragment is measured once, so the check is linear in the document size). Heavy fields are counted the same way, by execution: each distinct response path counts once. Aliases, inline fragments and repeated parent fields under different response keys (`private { ... } p: private { ... }`) each add a selection; selections with the same response path (the same field spread twice, or `private` selected twice without an alias) merge into one execution and count once. A field of the same name on another type (the `occupancy` number of each day) isn't counted. Different heavy fields can share an operation. The page size and date range limits of each heavy field bound the cost of a request; fetch more pages or ranges with separate requests. Limit errors have `extensions = {"code": "limit_exceeded", "limit": "depth" | "aliases" | "heavy_fields" | "introspection_depth" | "tokens"}` and are returned before the operation runs. The `date_range` and `group_by` limit errors of `timeEntryAggregates` and `userAvailabilities` have the same `code`, but are field errors: the operation runs and that field is `null`. The `invalid_argument` pagination errors are field errors too.

The web app's largest operation has depth 6, no aliases and about 130 tokens. The standard introspection query (GraphiQL, codegen; graphql-js and graphql-core `getIntrospectionQuery` with all options) has about 210 tokens, introspection depth 14 and one introspection list level. The introspection list limit matches graphql-js `MaxIntrospectionDepthRule`: those lists branch, so each nested level multiplies the response size.

An unknown `operationName` (or a document without an operation) returns `extensions = {"code": "invalid_operation"}` before the operation runs, like the other request errors. Without `operationName`, the first operation in the document runs.

Errors raised before any field resolves (syntax, validation, limit, variable and operation errors) are client errors: they are logged at INFO (logger `strawberry.execution`, message `GraphQL request rejected: <category>`, or the limit message for limit errors) without a traceback or the error message. Field errors with `code` `limit_exceeded` or `invalid_argument` are client errors too: INFO, message `GraphQL argument rejected: <message>`, without a traceback.

An unexpected exception, raised while resolving a field or by a schema extension, returns the message "Something unexpected has occurred. Please contact an admin to fix this issue." (`extensions.code = "internal_error"` for the latter). The full exception is logged (logger `strawberry.execution`, ERROR, with the error message, path, operation name and exception type, never the query source) and reaches Sentry. These keep their message: `GraphQLError` (scope denials, permission errors, the limits above), Django `ValidationError`, `PermissionDenied` and `Http404`, DRF `APIException`, and syntax, validation and variable errors. Mutation input errors are returned in the `errors` field of the mutation response.

## Expiry emails

The `api_token_expiry_notify` management command runs as a CronJob every day at 09:00 Asia/Kathmandu (`helm/values.yaml`, Sentry monitor `api_token_expiry_notify` in `main/sentry.py`). It sends email directly, without Celery.

- Reminder: once per token, when the token expires within the next 7 days (`expiry_reminder_sent_at`).
- Expired notice: once per token, in the first 7 days after it expired (`expired_notice_sent_at`). Tokens that expired earlier never get it. A token that expires before its reminder was sent only gets the expired notice.
- Skipped: revoked tokens, users with `is_active=False`, users with `invalid_email=True`.
- Content: greeting with the user's name (email if the user has no name), token name, prefix, expiry (`Nov 20, 2026, 18:14 UTC`), last used date or "Never" with a note that it seems like it isn't used, and a link to `APP_FRONTEND_HOST/settings/api-tokens`.
- Dates in emails are in UTC and labelled "UTC", since the reader's timezone is unknown.
- Templates: `apps/api_token/templates/api_token/emails/` (plain text and HTML, inline styles).
- Each token is claimed before sending: a conditional update sets the sent marker only if it is still empty, so overlapping runs never send the same notice twice.
- A failed send clears the marker so the next run retries, and the command exits non-zero so the Sentry cron check-in fails.

Email settings:

| Env | Use |
|---|---|
| `EMAIL_BACKEND` | `SMTP` to send over SMTP (console otherwise) |
| `SMTP_EMAIL_HOST`, `SMTP_EMAIL_PORT`, `SMTP_EMAIL_USERNAME`, `SMTP_EMAIL_PASSWORD` | SMTP server and login |
| `EMAIL_USE_TLS` | `true` for STARTTLS (default `false`) |
| `EMAIL_TIMEOUT` | Seconds before a stalled SMTP connection fails (default `30`) |
| `EMAIL_FROM` | Sender, also used as `DEFAULT_FROM_EMAIL`, e.g. `Timur <timur@example.com>` |

## Admin

Only superusers can see tokens in Django admin. They can list and filter them (status, network, user, dates) and revoke them, including expired ones, with the "Revoke selected tokens" action. The admin never shows the hash or the token. Tokens can't be added or deleted there.
