# Time entry analytics

Users with the `track.view_all_time_entries` (HR) or `track.manage_all_time_entries` (project managers) permission can read grouped sums of every user's time entries (`timeEntryAggregates`) and every user's leave and work-from-home days (`userAvailabilities`) through the GraphQL API (`/graphql/`). Reports such as hours per person per month, utilization or a person x project matrix need these instead of every raw entry.

Code: `apps/track/aggregates.py` (`timeEntryAggregates`), `user_availabilities` in `apps/journal/queries.py`.

## Access

- Members of the HR group have `track.view_all_time_entries`, and members of the Project Manager group have `track.manage_all_time_entries` (see [admin-access.md](admin-access.md)). Superusers pass both checks. Either permission is enough for `timeEntryAggregates` and `userAvailabilities`. Single time entries (`timeEntries`) need `track.manage_all_time_entries`.
- Session requests work when the user has the permission.
- Token requests also need these scopes (see [api-tokens.md](api-tokens.md)):

  | Scope | Grants |
  |---|---|
  | `time_entry:read` | `timeEntryAggregates`. `time_entry:write` includes it |
  | `leave:read` | `userAvailabilities` |

- Group keys, filters and nested fields that expose other resources need their scopes too:

  | Needs | Fields and arguments |
  |---|---|
  | `user:read` | `groupBy: DEPARTMENT`, filter `departments`, row fields `department` and `user`, `userAvailabilities.user` |
  | `project:read` | `groupBy: PROJECT`, `CONTRACT` or `CLIENT`, filters `projects`, `contracts`, `tasks`, `project`, `contract`, `task` and `clients`, row fields `projectId`, `contractId`, `clientId`, `project`, `contract`, `task` and `client` |

  `userId`, `taskId` and grouping by `USER` or `TASK` need no extra scope, as on `timeEntries`.
- Without either permission both fields return the GraphQL error "Only users who can view or manage all time entries can access this". A missing scope returns `missing scope: <scope>`.
- A token for a reporting script: `time_entry:read`, `leave:read`, `project:read`, `user:read`, and `event:read` for holidays.

## Time entry aggregates

```graphql
query HoursPerUserPerMonth($filters: TimeEntryFilter) {
  private {
    timeEntryAggregates(
      dateGte: "2026-01-01"
      dateLte: "2026-06-30"
      groupBy: [USER, MONTH]
      filters: $filters
      order: [{field: KEYS}]
      pagination: {offset: 0, limit: 1000}
    ) {
      totalRows
      limit
      offset
      rows {
        userId
        month
        entryCount
        totalMinutes
        dayCount
      }
      totals {
        entryCount
        totalMinutes
        userCount
      }
    }
  }
}
```

```json
{"filters": {"statuses": ["DOING", "DONE"], "projects": ["3"]}}
```

### Arguments

| Argument | Value |
|---|---|
| `dateGte`, `dateLte` | Required. Inclusive date range of the entries, at most 731 days |
| `groupBy` | Up to 4 dimensions, no repeats. `[]` returns one row with the sums of every matching entry |
| `filters` | `TimeEntryFilter`, as on `timeEntries` (below). Combined with the date range |
| `having` | `totalMinutesGt`, `totalMinutesLt`, `entryCountGt`: leaves out groups that fail any |
| `order` | List of `{field, direction}`. `field`: `KEYS` (the group keys in `groupBy` order) or a metric (`ENTRY_COUNT`, `TOTAL_MINUTES`, `ADJUSTED_MINUTES`, `BILLABLE_MINUTES`, `USER_COUNT`, `PROJECT_COUNT`, `DAY_COUNT`). `direction`: `ASC` (default), `DESC`, or a `_NULLS_FIRST` / `_NULLS_LAST` variant |
| `pagination` | `{offset, limit}`. `limit` defaults to 1000 (also for `-1`) and is capped at 5000. `limit: 0` returns no rows, only `totalRows` and `totals`. `offset` and `limit` can't be negative |

Rows are always ordered by the group keys ascending after the requested order, so pages are stable. Read every page by raising `offset` until it reaches `totalRows`.

### Dimensions

| `groupBy` | Row field | Key |
|---|---|---|
| `USER` | `userId`, `user` | Owner of the entry |
| `DEPARTMENT` | `department` | Department of the owner. Empty for users without one |
| `PROJECT` | `projectId`, `project` | Project of the task's contract |
| `CONTRACT` | `contractId`, `contract` | Contract of the task |
| `BILLED_CONTRACT` | `billedContractId` | Contract the client is billed for: the entry's billed contract, else the contract of the task |
| `TASK` | `taskId`, `task` | Task |
| `CLIENT` | `clientId`, `client` | Client of the project |
| `DATE` | `date` | Date of the entry |
| `WEEK` | `week` | Monday of the ISO week |
| `MONTH` | `month` | First day of the month |
| `YEAR` | `year` | Year |
| `WEEKDAY` | `weekday` | ISO weekday: 1 (Monday) to 7 (Sunday) |
| `TYPE` | `type` | `TimeEntryTypeEnum`. Empty for entries without a type |
| `STATUS` | `status` | `TimeEntryStatusEnum` |
| `IS_BILLABLE` | `isBillable` | Billable flag, set by managers |

Key fields of dimensions not in `groupBy` are `null`. Object fields (`user`, `project`, `contract`, `task`, `client`) are loaded in one query per type for the whole page.

### Metrics

| Field | Value |
|---|---|
| `entryCount` | Entries in the group |
| `totalMinutes` | Sum of `duration`. Empty durations count as 0 |
| `adjustedMinutes` | Sum of `duration + durationAdjustment` |
| `billableMinutes` | `adjustedMinutes` of billable entries (the `hours` of the `time_entry_analysis_query` SQL view, in minutes) |
| `emptyDurationCount` | Entries with an empty or zero `duration` |
| `userCount`, `projectCount`, `dayCount` | Distinct users, projects and dates |
| `firstDate`, `lastDate` | Earliest and latest entry date |

- `totalRows` counts the groups after `having`, across all pages.
- `totals` holds the metrics of every entry that matches the date range and filters, before `having`. Its key fields are `null`.
- Every status counts, `TODO` included, as in `dailySummary`. The daily standup occupancy leaves out `TODO` entries; pass `statuses: [DOING, DONE]` to match it.
- One request runs three queries on the entries (totals, group count, page), whatever the number of groups.

### Examples

| Question | `groupBy` | Other arguments |
|---|---|---|
| Hours per month, project or user | `[MONTH]`, `[PROJECT]`, `[USER]` | Send them as aliases of one query |
| Utilization per user per month | `[USER, MONTH]` | Combine with `userAvailabilities` and holidays from `events` |
| Person x project matrix, bus factor | `[USER, PROJECT]` | |
| Days over 10 hours | `[USER, DATE]` | `having: {totalMinutesGt: 600}` |
| Weekend work | `[USER, DATE]` | `filters: {weekdays: [6, 7]}` |
| Work on holidays | `[USER, DATE]` | `filters: {date: {inList: [<holiday dates>]}}` |
| Hours per department | `[DEPARTMENT, MONTH]` | `userCount` gives the headcount |

### Errors

| Message | `extensions` | When |
|---|---|---|
| `Date range can be at most 731 days.` | `{"code": "limit_exceeded", "limit": "date_range"}` | `dateGte..dateLte` longer than 731 days |
| `groupBy can have at most 4 dimensions.` | `{"code": "limit_exceeded", "limit": "group_by"}` | More than 4 dimensions |
| `groupBy can't repeat a dimension.` | `{"code": "limit_exceeded", "limit": "group_by"}` | A dimension listed twice |
| `Pagination offset can't be negative.` | `{"code": "invalid_argument", "argument": "pagination.offset"}` | `offset` below 0 |
| `Pagination limit can't be negative.` | `{"code": "invalid_argument", "argument": "pagination.limit"}` | `limit` below -1 |

## Time entry filters

`TimeEntryFilter` is shared by `timeEntries` and `timeEntryAggregates`. All filters are optional and combined with AND.

| Filter | Value |
|---|---|
| `users` | User ids |
| `departments` | `UserDepartmentTypeEnum` values of the owners. Tokens need `user:read` |
| `projects`, `contracts`, `tasks` | Project, contract or task ids. Tokens need `project:read` |
| `project`, `contract`, `task` | One project, contract or task id (`task: {pk}`). Tokens need `project:read` |
| `clients` | Client ids of the projects. Tokens need `project:read` |
| `date` | `{exact}`, `{gte, lte}`, `{range: {start, end}}` (inclusive) or `{inList}` |
| `weekdays` | ISO weekdays of the dates: 1 (Monday) to 7 (Sunday) |
| `types`, `statuses` | `TimeEntryTypeEnum` / `TimeEntryStatusEnum` values |
| `isBillable` | `true` or `false` |
| `duration` | Minutes: `{isNull}`, `{exact}`, `{gt}`, `{gte}`, `{lt}`, `{lte}`, `{range}`, `{inList}` |
| `description` | `{exact}`, `{iContains}`, `{isNull}` and the other string lookups. `{exact: ""}` finds entries without a description |

## User availabilities

```graphql
query Leave($users: [ID!]) {
  private {
    userAvailabilities(dateGte: "2026-01-01", dateLte: "2026-06-30", users: $users, leaveOnly: false) {
      userId
      date
      leaveType
      wfhType
    }
  }
}
```

- One item per user and day that has leave or work from home in the user's journal, ordered by date, then user. Days without either are left out.
- `leaveType` and `wfhType` are `FULL`, `FIRST_HALF`, `SECOND_HALF` or `null`. A day can have half-day leave and half-day work from home.
- `users` limits the result to these user ids. `leaveOnly: true` leaves out days with work from home only.
- The journal text is never returned.
- `dateGte..dateLte` covers at most 366 days. A longer range returns `Date range can be at most 366 days.` with `extensions = {"code": "limit_exceeded", "limit": "date_range"}`.
- The list is not paginated. For capacity, count a full-day leave as 1 day and a half-day leave as 0.5.
