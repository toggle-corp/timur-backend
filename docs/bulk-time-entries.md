# Bulk time entry changes

Users with the `track.manage_all_time_entries` permission (project managers) can read every user's time entries and create, update and delete them in bulk through the GraphQL API (`/graphql/`). Changes go through a batch: plan it, review the stored diff, then apply it. Every batch is kept as an audit record.

Scripts call the API with the manager's personal API token (see [api-tokens.md](api-tokens.md)).

Code: `apps/track/batches.py` (plan and apply), `apps/track/batch_mutations.py` (mutations), `TimeEntryBatch` and `TimeEntryBatchItem` in `apps/track/models.py`.

## Access

- Grant `track.manage_all_time_entries` ("Can read and change the time entries of all users through the API") through a group in Django admin. Superusers have it.
- The permission covers every user and project. A batch may include the manager's own entries.
- Session requests work for every operation below when the user has the permission.
- Token requests also need these scopes:

  | Scope | Grants |
  |---|---|
  | `time_entry:read` | `timeEntries`. Includes `my_time_entry:read` |
  | `time_entry:write` | `planTimeEntryBatch`, `applyTimeEntryBatch`, `discardTimeEntryBatch`. Includes `time_entry:read` and `my_time_entry:read` |
  | `time_entry_audit:read` | `timeEntryBatches`, `timeEntryBatchItems` |

- Nested fields need their own scopes, as everywhere else: `task { name }` needs `project:read`, `user { displayName }` and `actor { displayName }` need `user:read`.
- A token for a script that reads and changes entries: `time_entry:write`, and `project:read` / `user:read` if it reads task or user names.
- Without the permission every field below returns the GraphQL error "Only users who can manage all time entries can access this". A missing scope returns `missing scope: <scope>`.

## Workflow

### 1. Read the entries

`timeEntries` returns every user's entries, one page at a time:

```graphql
query TimeEntries($filters: TimeEntryFilter, $pagination: OffsetPaginationInput) {
  private {
    timeEntries(filters: $filters, order: {id: ASC}, pagination: $pagination) {
      count
      items {
        id
        userId
        taskId
        date
        type
        status
        description
        duration
        startTime
        clientId
      }
    }
  }
}
```

```json
{
  "filters": {
    "users": ["12", "15"],
    "projects": ["3"],
    "date": {"range": {"start": "2026-11-01", "end": "2026-11-30"}}
  },
  "pagination": {"offset": 0, "limit": 1000}
}
```

Filters (all optional, combined with AND):

| Filter | Value |
|---|---|
| `users` | User ids |
| `projects`, `contracts`, `tasks` | Project, contract or task ids |
| `date` | `{exact}`, `{gte, lte}` or `{range: {start, end}}` (inclusive) |
| `types`, `statuses` | `TimeEntryTypeEnum` / `TimeEntryStatusEnum` values |

More filters (`departments`, `clients`, `weekdays`, `isBillable`, `duration`, `description`) are listed in [time-entry-analytics.md](time-entry-analytics.md#time-entry-filters). For sums (hours per user, project or month) use `timeEntryAggregates` from the same document instead of reading every entry.

A page holds at most 1000 entries (50 without `pagination`); a larger `limit` returns 1000, and the response's `limit` is the page size used. `count` is the number of entries that match the filters, across all pages. Entries are newest first by default; `order: {id: ASC}` keeps the pages stable while entries are added. Read every page by raising `offset` until it reaches `count`:

```python
def read_all(post, filters: dict) -> list[dict]:
    entries, offset = [], 0
    while True:
        page = post(TIME_ENTRIES, {"filters": filters, "pagination": {"offset": offset, "limit": 1000}})
        page = page["data"]["private"]["timeEntries"]
        entries.extend(page["items"])
        offset += 1000
        if offset >= page["count"]:
            return entries
```

`post(query, variables)` sends the request with the token and returns the JSON response.

### 2. Plan a batch

```graphql
mutation PlanTimeEntryBatch($data: TimeEntryBatchPlanInput!) {
  private {
    planTimeEntryBatch(data: $data) {
      ok
      errors { index field messages }
      result {
        id
        state
        expiresAt
        items { index action timeEntryId userId before after }
      }
    }
  }
}
```

```json
{
  "data": {
    "reason": "Move November design hours to the new contract",
    "clientLabel": "claude script: nov-reallocation",
    "items": [
      {"create": {"user": "12", "task": "40", "date": "2026-11-05", "status": "DONE", "type": "DESIGN", "duration": 90, "description": "Wireframes", "clientId": "01JDZ3NDEKTSV4RRFFQ69G5FAV"}},
      {"update": {"id": "5521", "task": "40"}},
      {"update": {"id": "5522", "duration": 45, "description": "Review"}},
      {"delete": {"id": "5530"}}
    ]
  }
}
```

- `reason` is required. `clientLabel` is optional free text (at most 255 characters) that names the script or tool.
- Each item sets exactly one of `create`, `update` or `delete`. Items are numbered from 0 in the order sent (`index`).
- `create`: `user`, `task`, `date`, `status` and `clientId` are required. `type`, `description`, `duration` (minutes) and `startTime` are optional.
- `update`: the entry `id` plus the fields to change. Fields left out keep their value. `null` clears `type`, `duration` or `startTime`, and sets `description` to an empty string. The owner (`user`) and `clientId` can't change. To move an entry to another user, delete it and create a new one.
- `delete`: the entry `id`.
- An entry can appear in only one update or delete item of a batch.
- Send the items as variables, not inline in the query: documents over 500 tokens are rejected.

Planning validates every item with the same rules as the owner's own edits: the task and user must exist, `status` is required on create, `duration` is between 0 and 32767 minutes, and `duration` can't be cleared while the entry has a duration adjustment.

`clientId` rules for created entries:

- It must be a ULID: 26 characters of uppercase Crockford base32 (`0-9`, `A-Z` without `I`, `L`, `O`, `U`). Generate one per entry, for example with `python-ulid` (`str(ULID())`).
- It must be unique for the entry's user: no existing entry of that user and no other create item for that user in the batch may use it. Different users may share one.

If any item fails, nothing is stored: `ok` is `false`, `result` is `null`, and `errors` lists every problem. If every item passes, a `PLANNED` batch is stored and returned. Planning writes no time entry.

The plan, apply and discard mutations return the batch with all its items (`TimeEntryBatchWithItemsType`, at most 1000 items), so a script can review the diff from the response.

### 3. Review the diff

Each item of the planned batch has `before` and `after`, the entry's values before and after the change. `before` is `null` for a create and `after` is `null` for a delete. Both use the same keys and formats as the API:

```json
{
  "user": "12",
  "task": "40",
  "date": "2026-11-05",
  "type": "DESIGN",
  "status": "DONE",
  "description": "Wireframes",
  "duration": 90,
  "startTime": null,
  "clientId": "01JDZ3NDEKTSV4RRFFQ69G5FAV",
  "durationAdjustment": null,
  "isBillable": true
}
```

Ids are strings, `type` and `status` are enum names, `date` is `YYYY-MM-DD`, `startTime` is `HH:MM:SS` and `duration` is in minutes. `durationAdjustment` and `isBillable` are set in Django admin and can't be changed by a batch.

Check the diff before applying. Discard the batch if it is wrong and plan a new one.

### 4. Apply

```graphql
mutation ApplyTimeEntryBatch($id: ID!) {
  private {
    applyTimeEntryBatch(id: $id) {
      ok
      errors { index field messages }
      result {
        id
        state
        appliedAt
        failure { index field messages }
        createdEntries { clientId id }
      }
    }
  }
}
```

- Only the user who planned the batch can apply it, within 24 hours of planning (`expiresAt`).
- Applying locks the affected entries, compares each one with its stored `before` values and runs the validation again. All changes are then written in one transaction.
- On success the batch is `APPLIED` and `createdEntries` maps the `clientId` of each created entry to its new `id`.
- On any mismatch or error, nothing is written, the batch is `FAILED`, and `errors` (also stored in `failure`) lists the reasons. A failed batch can't be applied again: read the entries again and plan a new batch.

### 5. Discard

```graphql
mutation DiscardTimeEntryBatch($id: ID!) {
  private {
    discardTimeEntryBatch(id: $id) {
      ok
      errors { index field messages }
      result { id state }
    }
  }
}
```

Only the user who planned the batch can discard it, and only while it is `PLANNED`.

## States

| State | Meaning |
|---|---|
| `PLANNED` | Validated and stored, waiting to be applied or discarded |
| `APPLIED` | All changes written |
| `DISCARDED` | Discarded by its planner |
| `EXPIRED` | Not applied within 24 hours of planning |
| `FAILED` | Apply found a changed entry or an invalid item, and wrote nothing |

Every batch is kept, in every state. A planned batch past its 24 hours is stored as `EXPIRED` when someone tries to apply or discard it. Until then, the API already shows it as `EXPIRED` (the `state` field and the `states` filter).

## Errors

Permission and scope errors are GraphQL errors in the top-level `errors` list. Everything else is returned in the mutation response:

```json
{
  "ok": false,
  "errors": [
    {"index": 2, "field": "duration", "messages": ["Ensure this value is greater than or equal to 0."]},
    {"index": null, "field": "reason", "messages": ["Reason is required."]}
  ],
  "result": null
}
```

`index` is the item's position, or `null` for an error of the batch itself. `field` is the input field in camelCase, `id` for the entry id, or `nonFieldErrors`.

| Message | When |
|---|---|
| `Reason is required.` | Blank `reason` |
| `Add at least one item.` | Empty `items` |
| `A batch can have at most 1000 items.` | More than 1000 items |
| `Must be a ULID.` | Invalid `clientId` on create |
| `The user already has a time entry with this client id.` | `clientId` used by the user, or twice for one user in the batch |
| `Time entry not found.` | Unknown entry id on update or delete |
| `The time entry is already changed by another item of this batch.` | The same entry in two items |
| `The time entry changed after the batch was planned.` | Apply: the entry no longer matches `before` |
| `The time entry was deleted after the batch was planned.` | Apply: the entry is gone |
| `Only the user who planned this batch can apply it.` (or `discard`) | Another user, superusers included. `result` is `null` |
| `The batch is <state>. Only a planned batch can be applied.` (or `discarded`) | The batch is applied, discarded, expired or failed |
| `Batch not found.` | Unknown batch id |

Field validation messages (unknown task, invalid duration) are the same as for the owner's own edits.

## Audit

Each batch stores:

- Batch: actor (the user who planned it), auth method (`SESSION` or `API_TOKEN`), token id and name, client IP, reason, client label, state, `createdAt`, `appliedAt` and the failure detail.
- Apply attempt: `appliedAuthMethod`, `appliedApiTokenId`, `appliedApiTokenName` and `appliedIp`, from the apply request. They are set for applied and failed batches, and empty for planned, discarded and expired ones.
- Item: action, entry id, entry owner, `before` and `after`. The entry id is a plain number, so it is kept after the entry is deleted. For a create it is set when the batch is applied.

Batches are kept forever. Owners of the changed entries are not notified.

Read the batches with `timeEntryBatches` (superusers and permission holders see every batch):

```graphql
query TimeEntryBatches($filters: TimeEntryBatchFilter) {
  private {
    timeEntryBatches(filters: $filters, pagination: {offset: 0, limit: 50}) {
      count
      items {
        id
        actorId
        state
        reason
        clientLabel
        authMethod
        apiTokenName
        ipAddress
        createdAt
        appliedAt
        appliedAuthMethod
        appliedApiTokenName
        appliedIp
        itemCount
      }
    }
  }
}
```

Filters: `actors` and `affectedUsers` (user ids), `states`, `createdAt` (`{gte, lte}` or `{range: {start, end}}`, datetimes) and `id`. Pages hold at most 100 batches. Newest first by default; `order: {createdAt: ASC}` changes it.

Read the items with `timeEntryBatchItems`, one page at a time:

```graphql
query TimeEntryBatchItems($filters: TimeEntryBatchItemFilter, $pagination: OffsetPaginationInput) {
  private {
    timeEntryBatchItems(filters: $filters, order: {id: ASC}, pagination: $pagination) {
      count
      items { id batchId index action timeEntryId userId before after }
    }
  }
}
```

```json
{"filters": {"batch": "42"}, "pagination": {"offset": 0, "limit": 100}}
```

Filters (all optional, combined with AND): `batch` (batch id), `user` (entry owner), `action` (`CREATE`, `UPDATE` or `DELETE`) and `entryId` (time entry id). Pages hold at most 100 items. Newest first by default; `order: {id: ASC}` returns a batch's items in `index` order. Page through them the same way as `timeEntries`, raising `offset` until it reaches `count`.

To find the entries an applied batch created, filter on `batch` and `action: CREATE`: `timeEntryId` is the new entry and `after.clientId` its client id. To find every batch that changed an entry, filter on `entryId`.

Superusers can also see batches in Django admin (Track > Time entry batches): read only, with the items inline and filters for actor, affected user, state and date.

Edits made in Django admin don't create batches. Time entries are versioned with django-reversion instead: every admin save and the "Mark time entries as billable / non-billable" actions add a version to the entry's history page.

## Owner sync

The web app saves an owner's entries with `cudTimeEntry`, keyed by `clientId`. If the owner's device holds an older copy of an entry, its next sync can overwrite a manager's change. The batch record still shows what the manager changed. After a large batch, tell the affected users to reload the app before they edit those days.

## Not supported

- Reverting a batch. Plan a new batch that sets the `before` values again.
- Limiting a manager to some projects.
- Recording who last changed an entry on the entry itself.
