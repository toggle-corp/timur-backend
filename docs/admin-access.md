# Admin access

Three groups give users the Django admin pages and API permissions they need without superuser: Project Manager, Quote Manager and HR. The groups and their permissions are defined in code, in `apps/user/groups.py`.

## Groups

### Project Manager

| Area | Permissions |
|---|---|
| `project.client`, `contractor`, `deadline`, `project`, `projectrepository`, `projectslackchannel` | add, change, delete, view |
| `track.contract`, `contractchange` (hour changes), `task`; `common.event` | add, change, delete, view |
| `track.timeentry` | add, change, view |
| Change batches through the API | `track.manage_all_time_entries`, `track.manage_tasks`, `track.manage_contracts`, `project.manage_projects`, `project.manage_deadlines`, `common.manage_events`, `standup.manage_quotes` |
| `track.changebatch`, `changebatchitem` | view |
| `user.user` | view, change (limited fields, see below) |
| `journal.journal`, `journalavailabilityhistory` | view |
| `standup.quote`, `standupgatheraroundmedia`, `dailyuserstandup` | view |

### Quote Manager

| Area | Permissions |
|---|---|
| `standup.quote`, `standupgatheraroundmedia` | add, change, view |
| Change batches through the API | `standup.manage_quotes` |
| `track.changebatch`, `changebatchitem` | view (quote batches only) |

A Quote Manager can delete and restore quotes through quote batches, which the admin doesn't allow them.

### HR

| Area | Permissions |
|---|---|
| Leave and time entry sums of every user through the API | `track.view_all_time_entries` |

`track.view_all_time_entries` allows `userAvailabilities` and `timeEntryAggregates` and nothing else. HR can't query single time entries (`timeEntries`), plan, apply or discard change batches, or read the change audit. The group has no admin pages, so its members don't need "Staff status".

`timeEntryAggregates` accepts every time entry filter and grouping for HR too. Filters such as `id` and `description` narrow the sums to single entries, so HR can work out an entry's owner, date, task, status and minutes, and whether its description matches a text.

### Superuser only

- API tokens, the Slack availability admins, groups, and the allauth admins.
- On users: adding and deleting users, the password change page, and every field except the ones below.

## User fields a non-superuser can change

A staff user with `user.change_user` who is not a superuser can change only:

| Field | Rule |
|---|---|
| `first_name`, `last_name` | always |
| `department` | always |
| `assign_for_standup`, `exclude_from_slides` | always |
| `is_active` | not on themselves or a superuser. They can deactivate any other user, and reactivate an inactive user only when that user is not staff |

The other fields are read only for them, and the server ignores or rejects changes to them in a hand-built POST (`UserAdmin` in `apps/user/admin.py`). Superusers keep the stock Django user admin.

The context fields and the birthday of a person show only to the person and to users with `user.view_user_context`. The admin search can't filter by them.

## Change batches in admin

Track > Change batches is read only. Users with `track.view_changebatch` see the batches of the kinds they can manage (`managed_kinds`), and the items of those kinds inline. Superusers see every kind. The availability history of journals needs `journal.view_journalavailabilityhistory`.

The admin actions "Mark time entries as billable / non-billable" and "Sync with google calendar" (events and deadlines) need the change permission of the model.

## API token scopes and permissions

A token scope only works when the token's user has the matching permission. Superusers pass every check.

| Scope | GraphQL | Permission | Group |
|---|---|---|---|
| `time_entry:read` | `timeEntryAggregates` | `track.view_all_time_entries` or `track.manage_all_time_entries` | HR, Project Manager |
| `time_entry:read` | `timeEntries` | `track.manage_all_time_entries` | Project Manager |
| `time_entry:write` | `planTimeEntryBatch`, apply and discard | `track.manage_all_time_entries` | Project Manager |
| `leave:read` | `userAvailabilities` | `track.view_all_time_entries` or `track.manage_all_time_entries` | HR, Project Manager |
| `task:write` | `planTaskBatch`, apply and discard | `track.manage_tasks` | Project Manager |
| `contract:write` | `planContractBatch`, apply and discard | `track.manage_contracts`, and `project.manage_deadlines` when deadlines move with the contract | Project Manager |
| `project:write` | `planProjectBatch`, apply and discard | `project.manage_projects` | Project Manager |
| `deadline:write` | `planDeadlineBatch`, apply and discard | `project.manage_deadlines` | Project Manager |
| `event:write` | `planEventBatch`, apply and discard | `common.manage_events` | Project Manager |
| `quote:write` | `planQuoteBatch`, apply and discard | `standup.manage_quotes` | Project Manager, Quote Manager |
| `change_audit:read` | `changeBatches`, `changeBatchItems` | any of the seven `manage_*` permissions. Returns every user's batches of the kinds the user manages | Project Manager (every kind), Quote Manager (quotes) |

The other scopes (`my_time_entry:*`, `journal:*`, `project:read`, `user:read`, `event:read`, `quote:read`) cover the user's own data and lookups and need no permission. Without the permission a request fails with "Only users who can manage … can access this", or "Only users who can view or manage all time entries can access this" on `timeEntryAggregates` and `userAvailabilities`.

A token with `time_entry:read` whose user has only `track.view_all_time_entries` reads `timeEntryAggregates`, and `timeEntries` refuses it with "Only users who can manage all time entries can access this". See [api-tokens.md](api-tokens.md) and [bulk-changes.md](bulk-changes.md).

Batch checks look only at the `manage_*` permission of the kind, not at add, change or delete, so each `manage_*` permission allows create, update, delete and restore through the API.

## Add someone to a group

1. In Django admin, open Users and the user.
2. For Project Manager and Quote Manager, make sure "Staff status" is checked, so the user can log in to the admin. HR needs no staff status.
3. Add the group under "Groups" and save.

Only superusers can do this. Grant access through these groups, not through permissions on the user.

## `sync_groups`

The `sync_groups` management command makes the database match `GROUPS` in `apps/user/groups.py`: it creates missing groups, and adds and removes permissions on those groups only. It never changes which users are in a group, other groups, or user flags. Running it again changes nothing.

```sh
python manage.py sync_groups --dry-run
python manage.py sync_groups
```

- `--dry-run` prints the changes without making them.
- When `Project Manager` doesn't exist but `Project Managers` does, the old group is renamed, so its members stay in it.
- The command fails when a permission in the map doesn't exist.

`migrate` runs the sync too, from a `post_migrate` handler on the signal of the last app, after every app has created its permissions. When a permission of the map doesn't exist yet, as after a partial `migrate`, the handler logs a warning and skips the sync.

To change a group, edit `GROUPS` and deploy. The next `migrate` applies the change.
