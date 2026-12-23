# Admin access

Two groups give staff users the Django admin pages and API permissions they need without superuser: Project Manager and Quote Manager. The groups and their permissions are defined in code, in `apps/user/groups.py`.

## Groups

### Project Manager

| Area | Permissions |
|---|---|
| `project.client`, `contractor`, `deadline`, `project` | add, change, delete, view |
| `track.contract`, `task`; `common.event` | add, change, delete, view |
| `track.timeentry` | add, change, view |
| Change batches through the API | `track.manage_all_time_entries`, `track.manage_tasks`, `track.manage_contracts`, `project.manage_deadlines`, `common.manage_events`, `standup.manage_quotes` |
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

## Change batches in admin

Track > Change batches is read only. Users with `track.view_changebatch` see the batches of the kinds they can manage (`managed_kinds`), and the items of those kinds inline. Superusers see every kind. The availability history of journals needs `journal.view_journalavailabilityhistory`.

The admin actions "Mark time entries as billable / non-billable" and "Sync with google calendar" (events and deadlines) need the change permission of the model.

## API token scopes and permissions

A token scope only works when the token's user has the matching permission. Superusers pass every check.

| Scope | GraphQL | Permission | Group |
|---|---|---|---|
| `time_entry:read` | `timeEntries`, `timeEntryAggregates` | `track.manage_all_time_entries` | Project Manager |
| `time_entry:write` | `planTimeEntryBatch`, apply and discard | `track.manage_all_time_entries` | Project Manager |
| `leave:read` | `userAvailabilities` | `track.manage_all_time_entries` | Project Manager |
| `task:write` | `planTaskBatch`, apply and discard | `track.manage_tasks` | Project Manager |
| `contract:write` | `planContractBatch`, apply and discard | `track.manage_contracts`, and `project.manage_deadlines` when deadlines move with the contract | Project Manager |
| `deadline:write` | `planDeadlineBatch`, apply and discard | `project.manage_deadlines` | Project Manager |
| `event:write` | `planEventBatch`, apply and discard | `common.manage_events` | Project Manager |
| `quote:write` | `planQuoteBatch`, apply and discard | `standup.manage_quotes` | Project Manager, Quote Manager |
| `change_audit:read` | `changeBatches`, `changeBatchItems` | any of the six `manage_*` permissions. Returns every user's batches of the kinds the user manages | Project Manager (every kind), Quote Manager (quotes) |

The other scopes (`my_time_entry:*`, `journal:*`, `project:read`, `user:read`, `event:read`, `quote:read`) cover the user's own data and lookups and need no permission. Without the permission a request fails with "Only users who can manage … can access this". See [api-tokens.md](api-tokens.md) and [bulk-changes.md](bulk-changes.md).

Batch checks look only at the `manage_*` permission of the kind, not at add, change or delete, so each `manage_*` permission allows create, update, delete and restore through the API.

## Add someone to a group

1. In Django admin, open Users and the user.
2. Make sure "Staff status" is checked, so the user can log in to the admin.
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
