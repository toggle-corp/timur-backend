# Bulk changes

Managers can change time entries, tasks and contracts in bulk through the GraphQL API (`/graphql/`). Every change goes through a change batch: plan it, review the stored diff, then apply it. Every batch is kept as an audit record.

A batch holds one kind of record:

| Kind | Actions |
|---|---|
| `TIME_ENTRY` | `create`, `update`, `delete` the time entries of any user |
| `TASK` | `create`, `update`, `archive`, `unarchive` tasks |
| `CONTRACT` | `create`, `update`, `archive`, `unarchive` contracts |

Scripts call the API with the manager's personal API token (see [api-tokens.md](api-tokens.md)).

Code: `apps/track/change_batches/` (`base.py` holds the plan and apply flow, one handler module per kind), `apps/track/batch_mutations.py` (mutations), `ChangeBatch` and `ChangeBatchItem` in `apps/track/models.py`.

## Access

Each kind has its own permission and token scope:

| Kind | Permission | Scope | Plan mutation |
|---|---|---|---|
| `TIME_ENTRY` | `track.manage_all_time_entries` | `time_entry:write` | `planTimeEntryBatch` |
| `TASK` | `track.manage_tasks` | `task:write` | `planTaskBatch` |
| `CONTRACT` | `track.manage_contracts` | `contract:write` | `planContractBatch` |

- Grant the permissions through a group in Django admin. Superusers have all of them.
- The permissions cover every user and project. A time entry batch may include the manager's own entries.
- `applyChangeBatch` and `discardChangeBatch` are shared by every kind. They check the permission of the batch's kind and, for tokens, its write scope.
- `changeBatches` and `changeBatchItems` need at least one of the three permissions and, for tokens, `change_audit:read`. They return the batches of the kinds the user can manage. Superusers see every kind.
- Session requests work for every operation below when the user has the permission.
- Scopes:

  | Scope | Grants |
  |---|---|
  | `time_entry:read` | `timeEntries`. Includes `my_time_entry:read` |
  | `time_entry:write` | `planTimeEntryBatch`, and `applyChangeBatch` / `discardChangeBatch` for time entry batches. Includes `time_entry:read` and `my_time_entry:read` |
  | `task:write` | `planTaskBatch`, and `applyChangeBatch` / `discardChangeBatch` for task batches. Includes `project:read` |
  | `contract:write` | `planContractBatch`, and `applyChangeBatch` / `discardChangeBatch` for contract batches. Includes `project:read` |
  | `change_audit:read` | `changeBatches`, `changeBatchItems` |

- Nested fields need their own scopes, as everywhere else: `task { name }` needs `project:read`, `user { displayName }` and `actor { displayName }` need `user:read`.
- A token for a script that reads and changes time entries: `time_entry:write`, plus `project:read` / `user:read` if it reads task or user names. For tasks: `task:write`, which also reads tasks, contracts and projects.

Errors:

- A plan mutation without the permission returns the GraphQL error "Only users who can manage all time entries can access this" (or "... manage tasks ...", "... manage contracts ...").
- `applyChangeBatch` and `discardChangeBatch` return "Only users who can manage all time entries, tasks or contracts can access this" for a user with none of the permissions. On the user's own batch, they return the kind's message when the user no longer has the permission of the batch's kind, and `missing scope: <scope>` when the token lacks its write scope. Another user's batch returns `Batch not found.` before any of these checks, so a time entry manager can't apply a task batch, and a task manager can't apply a time entry batch.
- `changeBatches` and `changeBatchItems` return "Only users who can manage all time entries, tasks or contracts can access this" for a user with none of the permissions.
- A missing scope returns `missing scope: <scope>`. `applyChangeBatch` and `discardChangeBatch` with a token that has none of the write scopes return `missing scope: one of contract:write, task:write, time_entry:write`.

## Workflow

### 1. Read the records

Read the records before planning, so the batch changes their current values.

`timeEntries` returns every user's time entries, one page at a time:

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

`tasks` and `contracts` (scope `project:read`, included in `task:write` and `contract:write`) return tasks and contracts the same way, at most 100 per page:

```graphql
query Tasks($pagination: OffsetPaginationInput) {
  private {
    tasks(filters: {contractId: {exact: "7"}}, order: {id: ASC}, pagination: $pagination) {
      count
      items { id clientId name contractId estimatedHours isArchived }
    }
    contracts(filters: {projectId: {exact: "3"}}, order: {id: ASC}) {
      count
      items { id clientId name projectId description totalEstimatedHours isArchived }
    }
  }
}
```

`TaskFilter` has `id`, `contractId`, `project` and `isArchived`; `ContractFilter` has `id`, `projectId` and `isArchived`.

### 2. Plan a batch

Every plan mutation takes the same envelope:

- `reason` is required. `clientLabel` is optional free text (at most 255 characters) that names the script or tool.
- `items`: at most 1000. Each item sets exactly one action key. Items are numbered from 0 in the order sent (`index`).
- A record can appear in only one item of a batch, apart from creates.
- Send the items as variables, not inline in the query: documents over 500 tokens are rejected.

If any item fails, nothing is stored: `ok` is `false`, `result` is `null`, and `errors` lists every problem. If every item passes, a `PLANNED` batch is stored and returned. Planning writes no record.

The plan, apply and discard mutations return the batch with all its items (`ChangeBatchWithItemsType`, at most 1000 items), so a script can review the diff from the response:

```graphql
fragment BatchResult on ChangeBatchMutationResponseType {
  ok
  errors { index field messages }
  result {
    id
    kind
    state
    expiresAt
    items { index action targetId userId before after }
  }
}
```

#### Time entries

```graphql
mutation PlanTimeEntryBatch($data: TimeEntryBatchPlanInput!) {
  private {
    planTimeEntryBatch(data: $data) { ...BatchResult }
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

- `create`: `user`, `task`, `date`, `status` and `clientId` are required. `type`, `description`, `duration` (minutes) and `startTime` are optional.
- `update`: the entry `id` plus the fields to change. Fields left out keep their value. `null` clears `type`, `duration` or `startTime`, and sets `description` to an empty string. The owner (`user`) and `clientId` can't change. To move an entry to another user, delete it and create a new one.
- `delete`: the entry `id`.

Items are validated with the same rules as the owner's own edits: the task and user must exist, `status` is required on create, `duration` is between 0 and 32767 minutes, and `duration` can't be cleared while the entry has a duration adjustment.

A created entry's `clientId` must be unique for the entry's user: no existing entry of that user and no other create item for that user in the batch may use it. Different users may share one.

#### Tasks

```graphql
mutation PlanTaskBatch($data: TaskBatchPlanInput!) {
  private {
    planTaskBatch(data: $data) { ...BatchResult }
  }
}
```

```json
{
  "data": {
    "reason": "Split the 2027 support work into tasks",
    "clientLabel": "claude script: support-2027",
    "items": [
      {"create": {"name": "Bug triage", "contract": "7", "estimatedHours": 40, "clientId": "01JF2B8M5C7W3Q9K4T6V8X0Y1Z"}},
      {"update": {"id": "310", "name": "Release support", "contract": "8"}},
      {"update": {"id": "311", "estimatedHours": null}},
      {"archive": {"id": "290"}},
      {"unarchive": {"id": "254"}}
    ]
  }
}
```

- `create`: `name`, `contract` and `clientId` are required. `estimatedHours` is optional.
- `update`: the task `id` plus the fields to change: `name`, `contract` (moves the task to another contract) and `estimatedHours` (`null` clears it). `clientId` can't change.
- `archive` and `unarchive`: the task `id`.
- Task names don't have to be unique.

#### Contracts

```graphql
mutation PlanContractBatch($data: ContractBatchPlanInput!) {
  private {
    planContractBatch(data: $data) { ...BatchResult }
  }
}
```

```json
{
  "data": {
    "reason": "Open the 2027 support contract and close the 2026 one",
    "items": [
      {"create": {"name": "Support 2027", "project": "3", "description": "Yearly support", "totalEstimatedHours": 400, "clientId": "01JF2BA0QK8D5N3R7S2T4V6W8X"}},
      {"update": {"id": "7", "project": "4", "totalEstimatedHours": 120}},
      {"archive": {"id": "5"}}
    ]
  }
}
```

- `create`: `name`, `project` and `clientId` are required. `description` and `totalEstimatedHours` are optional.
- `update`: the contract `id` plus the fields to change: `name`, `project` (moves the contract to another project), `description` and `totalEstimatedHours` (`null` clears it). `clientId` can't change.
- `archive` and `unarchive`: the contract `id`.

#### Archive rules

- `archive` on an archived record and `unarchive` on an active one are errors.
- Archiving a contract doesn't archive its tasks. Archive them with a task batch.
- Creating a contract in an archived project, moving a contract to one, and unarchiving a contract whose project is archived are rejected.
- Creating a task in an archived contract, moving a task to one, and unarchiving a task whose contract is archived are rejected.
- A task in an archived contract can still be updated and archived.
- Time can still be logged to archived tasks.

#### Client ids

- Every time entry, task and contract has a `clientId`. Tasks and contracts expose it as `TaskType.clientId` and `ContractType.clientId`.
- A create item must send one, and it must be a ULID: 26 characters of uppercase Crockford base32 (`0-9`, `A-Z` without `I`, `L`, `O`, `U`). Lowercase is rejected. Generate one per record, for example with `python-ulid` (`str(ULID())`).
- Task and contract client ids are unique across all tasks and across all contracts: no existing record and no other create item in the batch may use it. A task and a contract may share one.
- Tasks and contracts created in Django admin or elsewhere get a generated ULID. Existing tasks and contracts got one in migration `track.0026_contract_task_client_id`.
- After apply, `createdTargets` maps each `clientId` to the new record's `id`.

### 3. Review the diff

Each item of the planned batch has `before` and `after`, the record's values before and after the change. `before` is `null` for a create and `after` is `null` for a delete. Ids are strings, and the keys and formats match the API.

Time entry:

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

`type` and `status` are enum names, `date` is `YYYY-MM-DD`, `startTime` is `HH:MM:SS` and `duration` is in minutes. `durationAdjustment` and `isBillable` are set in Django admin and can't be changed by a batch.

Task:

```json
{"name": "Bug triage", "contract": "7", "estimatedHours": 40.0, "isArchived": false, "clientId": "01JF2B8M5C7W3Q9K4T6V8X0Y1Z"}
```

Contract:

```json
{"name": "Support 2027", "project": "3", "description": "Yearly support", "totalEstimatedHours": 400.0, "isArchived": false, "clientId": "01JF2BA0QK8D5N3R7S2T4V6W8X"}
```

`archive` and `unarchive` items change only `isArchived`. `userId` is the owner of the time entry, and `null` for tasks and contracts.

Check the diff before applying. Discard the batch if it is wrong and plan a new one.

### 4. Apply

```graphql
mutation ApplyChangeBatch($id: ID!) {
  private {
    applyChangeBatch(id: $id) {
      ok
      errors { index field messages }
      result {
        id
        kind
        state
        appliedAt
        failure { index field messages }
        createdTargets { clientId id }
      }
    }
  }
}
```

- Only the user who planned the batch can apply it, within 24 hours of planning (`expiresAt`).
- Applying locks the changed records, and for task and contract batches the contracts or projects they are in or move to. It then compares each record with its stored `before` values and runs the validation again, archive rules included. All changes are written in one transaction. A contract or project archived during the apply waits for it to finish, so no task or contract lands in an archived parent.
- Tasks and contracts get `modifiedBy` set to the user who applies the batch, and created ones also get `createdBy`.
- On success the batch is `APPLIED` and `createdTargets` maps the `clientId` of each created record to its new `id`.
- On any mismatch or error, nothing is written, the batch is `FAILED`, and `errors` (also stored in `failure`) lists the reasons. A failed batch can't be applied again: read the records again and plan a new batch.
- Two batches that create a task or contract with the same `clientId` at the same moment can't both succeed: the database rejects the second one, which then fails with the client id error.
- When a concurrent transaction blocks the apply (a deadlock or a lock timeout), the batch is `FAILED` with an error of the batch itself.

### 5. Discard

```graphql
mutation DiscardChangeBatch($id: ID!) {
  private {
    discardChangeBatch(id: $id) {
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
| `FAILED` | Apply found a changed record or an invalid item, or a concurrent change blocked it, and wrote nothing |

Every batch is kept, in every state. A planned batch past its 24 hours is stored as `EXPIRED` when someone tries to apply or discard it. Until then, the API already shows it as `EXPIRED` (the `state` field and the `states` filter).

## Limits

| Limit | Value |
|---|---|
| Items per batch | 1000 |
| `clientLabel` | 255 characters |
| Time to apply after planning | 24 hours |
| `timeEntries` page | 1000 entries |
| `tasks`, `contracts`, `changeBatches`, `changeBatchItems` page | 100 |
| Tokens per GraphQL document | 500 (send items as variables) |

## Errors

Permission and scope errors are GraphQL errors in the top-level `errors` list (see [Access](#access)). Everything else is returned in the mutation response:

```json
{
  "ok": false,
  "errors": [
    {"index": 2, "field": "contract", "messages": ["The contract is archived."]},
    {"index": null, "field": "reason", "messages": ["Reason is required."]}
  ],
  "result": null
}
```

`index` is the item's position, or `null` for an error of the batch itself. `field` is the input field in camelCase, `id` for the target id, or `nonFieldErrors`.

| Message | When |
|---|---|
| `Reason is required.` | Blank `reason` |
| `Add at least one item.` | Empty `items` |
| `A batch can have at most 1000 items.` | More than 1000 items |
| `Must be a ULID.` | Invalid or lowercase `clientId` on create |
| `The user already has a time entry with this client id.` | Time entries: `clientId` used by the user, or twice for one user in the batch |
| `A task with this client id already exists.` (or `contract`) | `clientId` used by another task (contract), or twice in the batch |
| `Time entry not found.` (or `Task`, `Contract`) | Unknown id |
| `The time entry is already changed by another item of this batch.` (or `task`, `contract`) | The same record in two items |
| `The task is already archived.` (or `contract`) | `archive` on an archived record |
| `The task is not archived.` (or `contract`) | `unarchive` on an active record |
| `The contract is archived.` (field `contract`) | A task created in or moved to an archived contract |
| `The project is archived.` (field `project`) | A contract created in or moved to an archived project |
| `The task's contract is archived. Unarchive the contract first.` | `unarchive` on a task in an archived contract |
| `The contract's project is archived. Unarchive the project first.` | `unarchive` on a contract in an archived project |
| `The time entry changed after the batch was planned.` (or `task`, `contract`) | Apply: the record no longer matches `before` |
| `The time entry was deleted after the batch was planned.` (or `task`, `contract`) | Apply: the record is gone |
| `The batch is <state>. Only a planned batch can be applied.` (or `discarded`) | The batch is applied, discarded, expired or failed |
| `The batch could not be applied because of a concurrent change. Plan a new batch.` | Apply: a deadlock or lock timeout with a concurrent transaction |
| `Batch not found.` | Unknown batch id, or a batch planned by another user, superusers included. `result` is `null` |

Field validation messages (unknown task, blank name, invalid duration) come from the same serializers as the other API inputs.

## Audit

Each batch stores:

- Batch: kind, actor (the user who planned it), auth method (`SESSION` or `API_TOKEN`), token id and name, client IP, reason, client label, state, `createdAt`, `appliedAt` and the failure detail.
- Apply attempt: `appliedAuthMethod`, `appliedApiTokenId`, `appliedApiTokenName` and `appliedIp`, from the apply request. They are set for applied and failed batches, and empty for planned, discarded and expired ones.
- Item: action, target id, time entry owner (empty for tasks and contracts), `before` and `after`. The target id is a plain number, so it is kept after a time entry is deleted. For a create it is set when the batch is applied.

Batches are kept forever. Owners of changed time entries are not notified.

Read the batches with `changeBatches`:

```graphql
query ChangeBatches($filters: ChangeBatchFilter) {
  private {
    changeBatches(filters: $filters, pagination: {offset: 0, limit: 50}) {
      count
      items {
        id
        kind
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

```json
{"filters": {"kind": "TASK", "states": ["APPLIED"]}}
```

Filters: `kind`, `actors` and `affectedUsers` (user ids; owners of the changed time entries), `states`, `createdAt` (`{gte, lte}` or `{range: {start, end}}`, datetimes) and `id`. Newest first by default; `order: {createdAt: ASC}` changes it.

Read the items with `changeBatchItems`, one page at a time:

```graphql
query ChangeBatchItems($filters: ChangeBatchItemFilter, $pagination: OffsetPaginationInput) {
  private {
    changeBatchItems(filters: $filters, order: {id: ASC}, pagination: $pagination) {
      count
      items { id batchId index action targetId userId before after }
    }
  }
}
```

```json
{"filters": {"batch": "42"}, "pagination": {"offset": 0, "limit": 100}}
```

Filters (all optional, combined with AND): `batch` (batch id), `kind`, `user` (time entry owner), `action` (`CREATE`, `UPDATE`, `DELETE`, `ARCHIVE` or `UNARCHIVE`) and `targetId`. Newest first by default; `order: {id: ASC}` returns a batch's items in `index` order. Page through them the same way as `timeEntries`, raising `offset` until it reaches `count`.

To find the records an applied batch created, filter on `batch` and `action: CREATE`: `targetId` is the new record and `after.clientId` its client id. To find every batch that changed a record, filter on `kind` and `targetId`: ids of different kinds overlap.

Both queries return only the batches of the kinds the user can manage. Superusers see every kind.

Superusers can also see batches in Django admin (Track > Change batches): read only, with the items inline and filters for kind, actor, affected user, state and date.

Edits made in Django admin don't create batches. Time entries, tasks and contracts are versioned with django-reversion instead: every admin save adds a version to the record's history page, and so do the "Mark time entries as billable / non-billable" actions.

## Owner sync

The web app saves an owner's entries with `cudTimeEntry`, keyed by `clientId`. If the owner's device holds an older copy of an entry, its next sync can overwrite a manager's change. The batch record still shows what the manager changed. After a large time entry batch, tell the affected users to reload the app before they edit those days.

## Not supported

- Reverting a batch. Plan a new batch that sets the `before` values again.
- Bulk changes to projects.
- Deleting tasks or contracts.
- Limiting a manager to some projects.
- Blocking time logged to archived tasks.
- Recording who last changed a time entry on the entry itself.
