# Bulk changes

Managers can change time entries, tasks, contracts, projects, deadlines, events and quotes in bulk through the GraphQL API (`/graphql/`). Every change goes through a change batch: plan it, review the stored diff, then apply it. Every batch is kept as an audit record.

A batch holds one kind of record:

| Kind | Actions | Delete blocked while referenced by |
|---|---|---|
| `TIME_ENTRY` | `create`, `update`, `delete`, `restore` the time entries of any user | nothing |
| `TASK` | `create`, `update`, `delete`, `restore`, `archive`, `unarchive` | time entries |
| `CONTRACT` | `create`, `update`, `delete`, `restore`, `archive`, `unarchive` | tasks (archived ones included), deadlines, time entries, hour changes |
| `PROJECT` | `update` | |
| `DEADLINE` | `create`, `update`, `delete`, `restore`, `archive`, `unarchive` | nothing |
| `EVENT` | `create`, `update`, `delete`, `restore` events and holidays | nothing |
| `QUOTE` | `create`, `update`, `delete`, `restore` stand-up quotes | stand-ups that use the quote |

Delete a record that was created by mistake. Archive a record whose work is finished.

The one exception to one kind per batch: a contract batch that moves a contract to another project also moves the contract's deadlines, as follow-on items of kind `DEADLINE` (see [Contract moves carry their deadlines](#contract-moves-carry-their-deadlines)).

Scripts call the API with the manager's personal API token (see [api-tokens.md](api-tokens.md)).

Code: `apps/track/change_batches/` (`base.py` holds the plan and apply flow, one handler module per kind), `apps/track/batch_mutations.py` (mutations), `ChangeBatch` and `ChangeBatchItem` in `apps/track/models.py`.

## Access

Each kind has its own permission and token scope:

| Kind | Permission | Scope | Plan mutation |
|---|---|---|---|
| `TIME_ENTRY` | `track.manage_all_time_entries` | `time_entry:write` | `planTimeEntryBatch` |
| `TASK` | `track.manage_tasks` | `task:write` | `planTaskBatch` |
| `CONTRACT` | `track.manage_contracts` | `contract:write` | `planContractBatch` |
| `PROJECT` | `project.manage_projects` | `project:write` | `planProjectBatch` |
| `DEADLINE` | `project.manage_deadlines` | `deadline:write` | `planDeadlineBatch` |
| `EVENT` | `common.manage_events` | `event:write` | `planEventBatch` |
| `QUOTE` | `standup.manage_quotes` | `quote:write` | `planQuoteBatch` |

- The Project Manager group has all seven permissions and the Quote Manager group has `standup.manage_quotes` (see [admin-access.md](admin-access.md)). Superusers have all of them.
- The permissions cover every user and project. A time entry batch may include the manager's own entries.
- `applyChangeBatch` and `discardChangeBatch` are shared by every kind. They check the permission of the batch's kind and, for tokens, its write scope. `applyChangeBatch` checks the same for the kind of each follow-on item: applying a contract batch that moves deadlines also needs `project.manage_deadlines` and `deadline:write`.
- `changeBatches` and `changeBatchItems` need at least one of the seven permissions and, for tokens, `change_audit:read`. `changeBatches` returns the batches of the kinds the user can manage. `changeBatchItems` returns the items of the kinds the user can manage, by the item's own kind, so a contract manager who can't manage deadlines doesn't see the deadline items of a contract batch. Superusers see every kind.
- Session requests work for every operation below when the user has the permission.
- Scopes:

  | Scope | Grants |
  |---|---|
  | `time_entry:read` | `timeEntries`. Includes `my_time_entry:read` |
  | `time_entry:write` | `planTimeEntryBatch`, and `applyChangeBatch` / `discardChangeBatch` for time entry batches. Includes `time_entry:read` and `my_time_entry:read` |
  | `task:write` | `planTaskBatch`, and `applyChangeBatch` / `discardChangeBatch` for task batches. Includes `project:read` |
  | `contract:write` | `planContractBatch`, and `applyChangeBatch` / `discardChangeBatch` for contract batches. Includes `project:read` |
  | `project:write` | `planProjectBatch`, and `applyChangeBatch` / `discardChangeBatch` for project batches. Includes `project:read` |
  | `deadline:write` | `planDeadlineBatch`, and `applyChangeBatch` / `discardChangeBatch` for deadline batches. Includes `project:read` |
  | `event:write` | `planEventBatch`, and `applyChangeBatch` / `discardChangeBatch` for event batches. Includes `event:read` |
  | `quote:write` | `planQuoteBatch`, and `applyChangeBatch` / `discardChangeBatch` for quote batches. Includes `quote:read` |
  | `change_audit:read` | `changeBatches`, `changeBatchItems` |

- Nested fields need their own scopes, as everywhere else: `task { name }` needs `project:read`, `user { displayName }` and `actor { displayName }` need `user:read`.
- A token for a script that reads and changes time entries: `time_entry:write`, plus `project:read` / `user:read` if it reads task or user names. For tasks: `task:write`, which also reads tasks, contracts and projects. Restoring needs the same scope as deleting, plus `change_audit:read` to list the delete items.

Errors:

- A plan mutation without the permission returns the GraphQL error "Only users who can manage all time entries can access this" (or "... manage tasks ...", "... manage contracts ...", "... manage deadlines ...", "... manage events ...", "... manage quotes ...").
- `applyChangeBatch` and `discardChangeBatch` return "Only users who can manage all time entries, tasks, contracts, projects, deadlines, events or quotes can access this" for a user with none of the permissions. On the user's own batch, they return the kind's message when the user no longer has the permission of the batch's kind, and `missing scope: <scope>` when the token lacks its write scope. Another user's batch returns `Batch not found.` before any of these checks, so a time entry manager can't apply a task batch, and a task manager can't apply a time entry batch.
- `changeBatches` and `changeBatchItems` return "Only users who can manage all time entries, tasks, contracts, projects, deadlines, events or quotes can access this" for a user with none of the permissions.
- A missing scope returns `missing scope: <scope>`. `applyChangeBatch` and `discardChangeBatch` with a token that has none of the write scopes return `missing scope: one of contract:write, deadline:write, event:write, project:write, quote:write, task:write, time_entry:write`.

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
| `projects`, `contracts`, `tasks` | Project, contract or task ids. Tokens need `project:read` |
| `date` | `{exact}`, `{gte, lte}` or `{range: {start, end}}` (inclusive) |
| `types`, `statuses` | `TimeEntryTypeEnum` / `TimeEntryStatusEnum` values |

More filters (`departments`, `clients`, `weekdays`, `isBillable`, `duration`, `description`) are listed in [time-entry-analytics.md](time-entry-analytics.md#time-entry-filters). For sums (hours per user, project or month) use `timeEntryAggregates` from the same document instead of reading every entry.

A page holds at most 1000 entries (50 without `pagination` or with `limit: -1`); a larger `limit` returns 1000, and the response's `limit` is the page size used. `limit: 0` returns no items, only `count`. A negative `offset` or a `limit` below -1 returns the GraphQL error `Pagination offset can't be negative.` / `Pagination limit can't be negative.` (`extensions = {"code": "invalid_argument", "argument": "pagination.offset" | "pagination.limit"}`). `count` is the number of entries that match the filters, across all pages. Entries are newest first by default. Entries that tie in the given order (such as `order: {date: ASC}`) are ordered by id ascending, so pages neither skip nor repeat entries; `order: {id: ASC}` also keeps the pages stable while entries are added. Read every page by raising `offset` until it reaches `count`:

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
      items { id clientId name contractId estimatedHours epicCode isArchived }
    }
    contracts(filters: {projectId: {exact: "3"}}, order: {id: ASC}) {
      count
      items { id clientId name projectId description totalEstimatedHours isArchived }
    }
  }
}
```

`TaskFilter` has `id`, `contractId`, `project` and `isArchived`; `ContractFilter` has `id`, `projectId` and `isArchived`.

Deadlines (scope `project:read`), events (`event:read`) and quotes (`quote:read`):

```graphql
query CalendarAndQuotes {
  private {
    allDeadlines(filters: {isArchived: false}) {
      id clientId name description projectId contractId isExternal startDate endDate isArchived
    }
    events(order: {id: ASC}, pagination: {offset: 0, limit: 100}) {
      count
      items { id clientId name description type startDate endDate }
    }
    quotes(order: {id: ASC}, pagination: {offset: 0, limit: 100}) {
      count
      items { id clientId text author autoSelect lastViewed }
    }
  }
}
```

`allDeadlines` returns active deadlines unless the filter sets `isArchived`. `events` and `quotes` return at most 100 per page.

### 2. Plan a batch

Every plan mutation takes the same envelope:

- `reason` is required. `clientLabel` is optional free text (at most 255 characters) that names the script or tool.
- `items`: at most 1000. Each item sets exactly one action key. Items are numbered from 0 in the order sent (`index`). Follow-on items don't count toward the 1000 and are numbered after the items sent.
- A record can appear in only one item of a batch, apart from creates.
- Ids (`id`, `itemId` and related records such as `task` or `contract`) are ASCII digits only. With a sign, spaces, `_` or other Unicode digits, an `id` or `itemId` is not found, and a related record's id returns `Incorrect type. Expected pk value, received str.`
- Text (`reason`, `clientLabel`, `clientId`, names, descriptions) can't hold NUL characters or unpaired surrogates (`\u0000`, a lone `\ud83d`): the field returns an error.
- Send the items as variables, not inline in the query: documents over 500 tokens are rejected.

If any item fails, nothing is stored: `ok` is `false`, `result` is `null`, and `errors` lists every problem. If every item passes, a `PLANNED` batch is stored and returned. Planning writes no record.

The plan, apply and discard mutations return the batch with all its items, follow-on items included (`ChangeBatchWithItemsType`), so a script can review the diff from the response:

```graphql
fragment BatchResult on ChangeBatchMutationResponseType {
  ok
  errors { index field messages }
  result {
    id
    kind
    state
    expiresAt
    items { index kind action targetId userId before after causedByItemId }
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

- `create`: `user`, `task`, `date`, `status` and `clientId` are required. `type`, `description`, `duration` (minutes), `startTime`, `isBillable`, `durationAdjustment` and `billedContract` are optional. `startTime` is stored without a time zone: an offset (`10:00:00+05:45`) is dropped, and the item's `after` holds `10:00:00`.
- `update`: the entry `id` plus the fields to change. Fields left out keep their value. `null` clears `type`, `duration`, `startTime`, `durationAdjustment` or `billedContract`, and sets `description` to an empty string. The owner (`user`) and `clientId` can't change. To move an entry to another user, delete it and create a new one.
- `delete`: the entry `id`.
- `restore`: the `itemId` of a delete item (see [Restore](#restore)).
- `isBillable` is `true` unless the entry isn't billed. `durationAdjustment` is the number of minutes to add to the duration, or to remove when negative, in reports and bills.
- `billedContract` is the contract the client is billed for. Leave it out when that is the contract of the task. Read it with `billing { isBillable durationAdjustment billedContractId }` on a time entry: `billing` is `null` for users who can't manage all time entries.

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
      {"create": {"name": "Bug triage", "contract": "7", "estimatedHours": 40, "epicCode": "E05", "clientId": "01JF2B8M5C7W3Q9K4T6V8X0Y1Z"}},
      {"update": {"id": "310", "name": "Release support", "contract": "8"}},
      {"update": {"id": "311", "estimatedHours": null}},
      {"archive": {"id": "290"}},
      {"unarchive": {"id": "254"}}
    ]
  }
}
```

- `create`: `name`, `contract` and `clientId` are required. `estimatedHours` is optional, between 0 and 1000000. `epicCode` is optional: the epic of the contract's scoping, such as `E05`.
- `update`: the task `id` plus the fields to change: `name`, `contract` (moves the task to another contract), `estimatedHours` and `epicCode` (`null` clears them). `clientId` can't change.
- `delete`, `archive` and `unarchive`: the task `id`.
- `restore`: the `itemId` of a delete item.
- Task names don't have to be unique.
- Several tasks can have the same `epicCode`. Epic codes belong to a contract, and a move keeps the task's code: set or clear it in the same item.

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
      {"update": {"id": "7", "project": "4", "kind": "FIXED_PRICE", "status": "ACTIVE", "startDate": "2026-07-01", "endDate": "2026-12-31", "actualHours": 120}},
      {"archive": {"id": "5"}}
    ]
  }
}
```

- `create`: `name`, `project` and `clientId` are required. The other fields are optional.
- `update`: the contract `id` plus the fields to change: `name`, `project` (moves the contract to another project, with its deadlines) and the other fields. `clientId` can't change.
- Other fields: `description`, `totalEstimatedHours`, `actualHours`, `slug`, `kind`, `status`, `startDate`, `endDate`, `isCatchAll`, `scope`, `outOfScope`, `definitionOfDone`, `clientExpectations` and `notes`. `null` clears the hours, `slug`, `kind`, `status` and the dates. An empty string clears the texts.
- `actualHours` are the hours of the signed contract. Hours that move between contracts are hour changes, which are added in Django admin: `adjustedHours` is calculated from both and can't be set. Hours are between 0 and 1000000.
- `endDate` can't be before `startDate`. Two contracts of a project can't have the same `slug`, and changing it means renaming the scoping folder and the GitHub label. Items can't swap slugs, or take one that another item clears: use two batches. The slug of a contract that the batch deletes is free.
- A contract can't move to another project while its tasks have repositories of the old one. Clear the repositories on the contract's page in Django admin first.
- `delete`, `archive` and `unarchive`: the contract `id`.
- `restore`: the `itemId` of a delete item.

##### Contract moves carry their deadlines

An `update` that changes a contract's `project` also sets the new project on every deadline of the contract, archived ones included, in the same transaction.

- Plan finds the contract's deadlines and stores one follow-on item per deadline: kind `DEADLINE`, action `UPDATE`, `before` the deadline's values, `after` the same values with the new `project`, and `causedByItemId` the contract item. Follow-on items come after the items sent, in deadline id order.
- Moving deadlines needs `project.manage_deadlines` and, for tokens, `deadline:write`. Without them, the contract item fails with an error on `project`. A contract without deadlines moves with the contract permission alone.
- At most 5000 deadlines move with the contracts of one batch.
- Apply locks the deadlines after the contracts, then checks that the deadlines of each moved contract are still those of its follow-on items and match their `before`. A deadline added to the contract, removed from it, deleted or edited after planning fails the batch.
- Moved deadlines get `modifiedBy` set to the user who applies the batch and are synced with Google Calendar after the commit (see [Google Calendar](#google-calendar)).
- To keep a deadline in the old project, detach it from the contract first (`contract: null`) with a deadline batch.
- Restore isn't affected: a contract with deadlines can't be deleted, and a follow-on item is never a delete item.

#### Projects

```graphql
mutation PlanProjectBatch($data: ProjectBatchPlanInput!) {
  private {
    planProjectBatch(data: $data) { ...BatchResult }
  }
}
```

```json
{
  "data": {
    "reason": "Fill in who leads the projects",
    "items": [
      {"update": {"id": "3", "techLead": "12", "projectManager": "4", "slug": "booking"}}
    ]
  }
}
```

- `update` is the only action: the project `id` plus the fields to change. Projects are created, archived and deleted in Django admin, and so are their repositories and Slack channels.
- Fields: `name`, `shortName`, `slug`, `description`, `projectClient`, `techLead`, `projectManager`, `stack`, `docsUrl`, `conventions`, `clientRoles`, `risks` and `notes`.
- `null` clears `slug`, `techLead` and `projectManager`. An empty string clears the texts and `docsUrl`.
- Two projects of a client can't have the same `slug`. The scoping folder and the GitHub label of a project's contracts use the slugs of the project and its client: changing a `slug` or the `projectClient` means renaming both. Items can't swap slugs, or take one that another item clears: use two batches.
- A new `shortName` also syncs the project's open deadlines with Google Calendar, as it is in the title of their events.

#### Deadlines

```graphql
mutation PlanDeadlineBatch($data: DeadlineBatchPlanInput!) {
  private {
    planDeadlineBatch(data: $data) { ...BatchResult }
  }
}
```

```json
{
  "data": {
    "reason": "Add the 2027 release deadlines",
    "items": [
      {"create": {"name": "Beta", "project": "3", "contract": "7", "isExternal": false, "startDate": "2027-01-04", "endDate": "2027-01-29", "clientId": "01JFX2Q0R9T4V6W8Y1Z3A5C7E9"}},
      {"update": {"id": "88", "endDate": "2027-02-12"}},
      {"archive": {"id": "61"}},
      {"delete": {"id": "90"}}
    ]
  }
}
```

- `create`: `name`, `project`, `startDate`, `endDate` and `clientId` are required. `description`, `contract` and `isExternal` (default `true`) are optional.
- `update`: the deadline `id` plus the fields to change: `name`, `description`, `project`, `contract` (`null` clears it), `isExternal`, `startDate` and `endDate`. `clientId` can't change.
- `delete`, `archive` and `unarchive`: the deadline `id`.
- `restore`: the `itemId` of a delete item.
- `startDate` can't be after `endDate`.
- The contract must belong to the deadline's project. A create, a restore, and an update that changes the project or the contract check it.

#### Events

```graphql
mutation PlanEventBatch($data: EventBatchPlanInput!) {
  private {
    planEventBatch(data: $data) { ...BatchResult }
  }
}
```

```json
{
  "data": {
    "reason": "Add the 2027 holidays",
    "items": [
      {"create": {"name": "New Year", "type": "HOLIDAY", "startDate": "2027-01-01", "endDate": "2027-01-01", "clientId": "01JFX2S7B3D5F7H9K1M3P5R7T9"}},
      {"update": {"id": "140", "type": "MISC", "description": "Office open"}},
      {"delete": {"id": "141"}}
    ]
  }
}
```

- `create`: `name`, `startDate`, `endDate` and `clientId` are required. `description` and `type` (`HOLIDAY`, `RETREAT` or `MISC`, default `HOLIDAY`) are optional.
- `update`: the event `id` plus the fields to change: `name`, `description`, `type`, `startDate` and `endDate`. `clientId` can't change.
- `delete`: the event `id`. `restore`: the `itemId` of a delete item.
- `startDate` can't be after `endDate`.
- Holidays and retreats count as non-working days in target minutes, so a batch changes the targets of the days it covers.

#### Quotes

```graphql
mutation PlanQuoteBatch($data: QuoteBatchPlanInput!) {
  private {
    planQuoteBatch(data: $data) { ...BatchResult }
  }
}
```

```json
{
  "data": {
    "reason": "Add quotes for the stand-up",
    "items": [
      {"create": {"text": "Make it work, make it right, make it fast.", "author": "Kent Beck", "clientId": "01JFX2V4N6Q8S0U2W4Y6A8C0E2"}},
      {"update": {"id": "33", "autoSelect": false}},
      {"delete": {"id": "34"}}
    ]
  }
}
```

- `create`: `text`, `author` and `clientId` are required. `autoSelect` (default `true`) is optional. With `autoSelect: false` the stand-up only shows the quote when it is assigned to a day in Django admin.
- `update`: the quote `id` plus the fields to change: `text`, `author` and `autoSelect`. `clientId` can't change.
- `delete`: the quote `id`. `restore`: the `itemId` of a delete item.
- `lastViewed` is set by the stand-up and can't be changed by a batch.

#### Deletes

A record can't be deleted while another row references it, whatever the relation's `on_delete`. The check finds every relation to the record's table, so relations added later are covered without code changes. It runs at plan and again at apply, and the error lists the referencing rows with counts:

```json
{"index": 0, "field": "id", "messages": ["The contract can't be deleted while other records reference it: 1 deadline, 3 tasks, 12 time entries."]}
```

- A task is blocked by its time entries. A contract is blocked by its tasks, archived ones included, by its deadlines, and by the time entries of its tasks. A quote is blocked by the stand-up days it is assigned to.
- Delete the referencing records first, in their own batches, or archive the record instead.
- A deleted record has no children, so restoring it never needs other records restored.

#### Restore

A `restore` item re-creates a record that a delete item of an applied batch removed:

```json
{"restore": {"itemId": "9120"}}
```

- `itemId` is the id of the delete item, from `changeBatchItems`. The delete item must belong to an applied batch of the same kind. Restoring needs the same permission and scope as deleting.
- Only records deleted through a batch can be restored this way. Records deleted in Django admin are restored with the admin's "Recover deleted" page.
- Plan checks, all repeated at apply:
  - the record doesn't exist again (no row with the deleted id)
  - no applied batch has restored the delete item yet, and no other item of the batch restores it
  - the stored values are valid against today's fields, with the same rules as a create
  - the parent exists and isn't archived: the task of a time entry, the contract of a task, the project of a contract, the project and contract of a deadline
  - the `clientId` is free: across all records of the kind, or for time entries across the owner's entries
- Apply re-creates the record from the delete item's `before` values with its original `id`, `clientId`, `createdBy` and `createdAt`. `modifiedBy` is the user who applies the batch. Archived records come back archived.
- The restore item has `targetId` set to the restored id, `restoresItemId` set to the delete item, and `after` set to the restored values. The delete item then shows the restore item as `restoredByItemId`.
- A creator who no longer exists is replaced by the user who applies the batch.
- Deletes applied before restores existed stored fewer values. Restoring one of them sets `createdBy` to the user who plans the restore, `createdAt` to the planning time, and a new `clientId` when the delete item has none. The restore item's `after` shows these values, and apply uses them.
- A contract isn't restored while another contract of its project has the slug (error on `slug`). A task comes back without its repository when that was deleted, or is not of the contract's project.
- Events and deadlines come back without their Google Calendar event id: the sync inserts their event again, and gets the deleted event back when it had the row's own event id (see [Google Calendar](#google-calendar)).

To list the deletes that can still be restored:

```json
{"filters": {"kind": "TASK", "action": "DELETE", "restorable": true}}
```

#### Archive rules

- `archive` on an archived record and `unarchive` on an active one are errors.
- Archiving a contract doesn't archive its tasks. Archive them with a task batch.
- Creating a contract in an archived project, moving a contract to one, and unarchiving a contract whose project is archived are rejected.
- Creating a task in an archived contract, moving a task to one, and unarchiving a task whose contract is archived are rejected.
- A task in an archived contract can still be updated and archived.
- Deadlines follow the same rules for their project and for their contract: creating or restoring a deadline in an archived project or contract, moving it to one, and unarchiving a deadline whose project or contract is archived are rejected.
- Time can still be logged to archived tasks.

#### Client ids

- Every record of every kind has a `clientId`. The types expose it as `clientId` (`TaskType`, `ContractType`, `DeadlineType`, `EventType`, `QuoteType`).
- A create item must send one, and it must be a ULID: 26 characters of uppercase Crockford base32 (`0-9`, `A-Z` without `I`, `L`, `O`, `U`). Lowercase is rejected. Generate one per record, for example with `python-ulid` (`str(ULID())`).
- Client ids of tasks, contracts, deadlines, events and quotes are unique within each kind: no existing record and no other create or restore item in the batch may use it. Records of different kinds may share one.
- Records created in Django admin or elsewhere get a generated ULID. Existing records got one in migrations `track.0026_contract_task_client_id`, `common.0004_event_client_id`, `project.0015_deadline_client_id` and `standup.0006_quote_client_id`.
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
  "isBillable": true,
  "billedContract": null
}
```

`type` and `status` are enum names, `date` is `YYYY-MM-DD`, `startTime` is `HH:MM:SS` and `duration` is in minutes.

Task:

```json
{"name": "Bug triage", "contract": "7", "estimatedHours": 40.0, "epicCode": "E05", "repository": "9", "isArchived": false, "clientId": "01JF2B8M5C7W3Q9K4T6V8X0Y1Z"}
```

Contract:

```json
{"name": "Support 2027", "project": "3", "description": "Yearly support", "totalEstimatedHours": 400.0, "actualHours": 420.0, "slug": "support2027", "kind": "RETAINER", "status": "ACTIVE", "startDate": "2027-01-01", "endDate": "2027-12-31", "isCatchAll": false, "scope": "", "outOfScope": "", "definitionOfDone": "", "clientExpectations": "", "notes": "", "isArchived": false, "clientId": "01JF2BA0QK8D5N3R7S2T4V6W8X"}
```

Deadline:

```json
{"name": "Beta", "description": "", "project": "3", "contract": "7", "isExternal": false, "startDate": "2027-01-04", "endDate": "2027-01-29", "isArchived": false, "clientId": "01JFX2Q0R9T4V6W8Y1Z3A5C7E9"}
```

Event:

```json
{"name": "New Year", "description": "", "type": "HOLIDAY", "startDate": "2027-01-01", "endDate": "2027-01-01", "clientId": "01JFX2S7B3D5F7H9K1M3P5R7T9"}
```

Quote:

```json
{"text": "Make it work, make it right, make it fast.", "author": "Kent Beck", "autoSelect": true, "clientId": "01JFX2V4N6Q8S0U2W4Y6A8C0E2"}
```

Items can't set the `repository` of a task, but moving the task to a contract of another project clears it.

`before` and `after` of projects and contracts hold their context texts. A token without `context:read` gets the values without them. `project:write` and `contract:write` include `context:read`.

`archive` and `unarchive` items change only `isArchived`. `userId` is the owner of the time entry, and `null` for other kinds.

The `before` of a delete item, and the `after` of a restore item, also hold the values a restore needs: `createdAt` for every kind, `createdBy` for every kind but time entries, `googleCalendarEventId` for deadlines and events, `lastViewed` for quotes. Apply stores them as they are at apply time. The check for changes since planning ignores them all, so a Google Calendar sync between plan and apply doesn't fail the batch.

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
- Edits through the API (`updateTimeEntry`, `bulkTimeEntry`, `cudTimeEntry`, `updateJournal`) and admin change forms lock the row they save. An edit sent during an apply waits for it, then applies on top of the batch's changes: fields the edit doesn't send keep the batch's values, and fields it sends overwrite them. An edit of a row the batch deleted returns the not found error (the admin shows that the record doesn't exist) and doesn't create the row again.
- Records of every kind but time entries get `modifiedBy` set to the user who applies the batch, and created ones also get `createdBy`.
- Deletes remove the rows with a queryset delete, which skips the model's `delete()`.
- Applying a deadline batch also locks the contracts its deadlines are in or move to.
- Applying a contract batch that moves contracts to other projects also locks the deadlines of these contracts, after the contracts (see [Contract moves carry their deadlines](#contract-moves-carry-their-deadlines)).
- Applying a time entry batch also locks the tasks its entries are in or move to. A task deleted or archived during the apply waits for it to finish, and a task deleted before the lock fails the item with the unknown task error.
- On success the batch is `APPLIED` and `createdTargets` maps the `clientId` of each created record to its new `id`.
- On any mismatch or error, nothing is written, the batch is `FAILED`, and `errors` (also stored in `failure`) lists the reasons. A failed batch can't be applied again: read the records again and plan a new batch.
- Two batches that create a task or contract with the same `clientId` at the same moment can't both succeed: the database rejects the second one, which then fails with the client id error.
- When a concurrent transaction blocks the apply (a deadlock or a lock timeout), the batch is `FAILED` with an error of the batch itself.
- Apply checks the foreign keys of its writes before it finishes, instead of at commit. When a concurrent transaction deleted a record the batch references, the batch is `FAILED` with an error of the batch itself.
- Restores insert rows with their original ids. After that, apply moves the table's id sequence past the highest id if it is behind, so later inserts don't collide.

#### Google Calendar

Events and deadlines have an event in the shared Google Calendar. Apply calls no Google API:

- Apply marks every event or deadline it saves (create, update, archive, unarchive, restore, and deadlines that move with their contract) as `PENDING`. A restore also clears the Google Calendar event id and link.
- After the transaction commits, apply queues the Celery task `sync_change_batch_with_google_calendar` with the saved ids, and one `delete_google_calendar_events` task with every deleted row that has a Google Calendar event, whose id comes from the delete item's `before`. A failed apply queues nothing.
- Each task is queued by a commit callback of its own, in one attempt with a 3 second broker timeout, so a broker that is down or hangs doesn't hold the request. A failure to queue a task is logged (for the deletes: one line per row, with the batch id, kind, target id and Google Calendar event id) and doesn't stop the other callbacks. A sync that isn't queued leaves its rows `PENDING` for `sync-timur-data`.
- The sync task syncs each saved row that isn't `SUCCESS`: it creates the Google event when the row has none, and updates it otherwise. A Postgres advisory lock on the row keeps one worker per row, so two batches that save one row don't create two Google events. The task reads the row again once it holds the lock, so a row that an earlier task synced gets its event updated, and a deleted row is skipped.
- A saved event or deadline in Django admin, the admin action "Sync with google calendar" and `sync-timur-data` sync each row the same way, with the same lock: the admin after its transaction commits, the command row by row, reading each row again under the lock.
- The task stores the Google event id and link only when the row still has the event id it read, and only sets the sync status when that id and the row's `modified_at` are unchanged. A row that changed during the Google calls is set back to `PENDING`. That row, and a row that another worker is syncing, is synced again by a new task 30 seconds later, up to 5 tasks.
- A new Google event gets an id made from the environment and the row: `timur`, the first 8 characters of the lowercase base32hex SHA-256 of `APP_DOMAIN`, the kind (`event` or `deadline`) and the row id, e.g. `timur0123abcddeadline42`. Environments that share a calendar, even with the same ids, get different event ids. When Google already has that id (409), from an insert whose answer was lost or from a row restored with its id, the sync updates that event and sets it back to confirmed instead of creating another. Rows that already have an event keep its id.
- The sync and delete tasks are acknowledged once they end (`acks_late`, `reject_on_worker_lost`), so a task whose worker dies runs again. Other tasks are acknowledged when they start.
- A row whose sync fails stays unsynced: `PENDING` when the calendar can't be reached, `FAILURE` when Google rejects the call. `sync-timur-data` syncs every row that isn't `SUCCESS`, so it retries both.
- Only the delete item holds the event id of a deleted row, so `sync-timur-data` can't retry its delete. The delete task deletes each event on its own and queues the events whose delete failed (an error from Google, the network or a token refresh) in a new task, up to 5 times with exponential backoff, so one failed delete doesn't repeat or hold up the others. Google's 404 or 410 (the event is already gone) counts as deleted. Each delete holds the row's sync lock, and is tried again later while a sync of the row holds it. When the row was restored in the meantime and the event has the row's own id, the task leaves the event to the restored row. After the last retry, the task logs an error with the batch id, kind, target id and Google Calendar event id.
- A row deleted during its own sync: once its Google calls end, the sync reads the row again, and queues the same delete task for every event it created or updated, so an update that lands after the batch's delete doesn't leave the event in the calendar.

After an event batch commits, apply also reloads the cache of non-working dates (`Event.reload_cache()`), in a commit callback that runs before the Google Calendar callbacks. A failure to reload it is logged and doesn't stop them.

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
| `FAILED` | Apply found a changed record or an invalid item, a concurrent change blocked it or removed a record it references, or it hit an unexpected error, and wrote nothing |

Every batch is kept, in every state. A planned batch past its 24 hours is stored as `EXPIRED` when someone tries to apply or discard it. Until then, the API already shows it as `EXPIRED` (the `state` field and the `states` filter).

## Limits

| Limit | Value |
|---|---|
| Items per batch | 1000 |
| Deadlines that move with the contracts of a batch | 5000 |
| `clientLabel` | 255 characters |
| Time to apply after planning | 24 hours |
| `timeEntries` page | 1000 entries |
| `tasks`, `contracts`, `events`, `quotes`, `changeBatches`, `changeBatchItems` page | 100 |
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
| `The moved contracts have 5200 deadlines, which move with them. A batch can move at most 5000 deadlines with its contracts.` (field `items`) | The moved contracts have more than 5000 deadlines |
| `Moving the contract also moves its 2 deadlines. That needs the permission to manage deadlines.` (or `the deadline:write scope`; field `project`) | A contract move without the deadline permission or scope |
| `The deadline changed after the batch was planned.` / `The deadline was deleted after the batch was planned.` | Apply: a deadline of a moved contract no longer matches its follow-on item |
| `A deadline was added to the contract after the batch was planned.` | Apply: a moved contract has a deadline without a follow-on item |
| `Must be a ULID.` | Invalid or lowercase `clientId` on create |
| `The user already has a time entry with this client id.` | Time entries: `clientId` used by the user, or twice for one user in the batch |
| `A task with this client id already exists.` (or `contract`) | `clientId` used by another task (contract), or twice in the batch |
| `Time entry not found.` (or `Task`, `Contract`) | Unknown id, or an id that isn't ASCII digits |
| `Null characters are not allowed.` / `Surrogate characters are not allowed: U+D83D.` | Text with a NUL character or an unpaired surrogate (field `reason`, `clientLabel` or the item's field) |
| `Ensure this value is less than or equal to 1000000.` / `... greater than or equal to 0.` | `estimatedHours` or `totalEstimatedHours` out of range. A restore keeps the deleted record's value |
| `Another project of the client has this slug.` / `Another contract of the project has this slug.` | The `slug` is in use, also after a change of the client or project, or a restore, or twice in the batch |
| `2 tasks of the contract have a repository of another project. Clear these repositories on the contract's page in Django admin first.` (field `project`) | A contract move with tasks that have a repository |
| `The end date can't be before the start date.` | Contract dates |
| `Use the code of the scoping epic, such as E05.` | `epicCode` isn't `E` and two or three digits |
| `The time entry is already changed by another item of this batch.` (or `task`, `contract`) | The same record in two items |
| `The task is already archived.` (or `contract`) | `archive` on an archived record |
| `The task is not archived.` (or `contract`) | `unarchive` on an active record |
| `The contract is archived.` (field `contract`) | A task created in or moved to an archived contract |
| `The project is archived.` (field `project`) | A contract created in or moved to an archived project |
| `The task's contract is archived. Unarchive the contract first.` | `unarchive` on a task in an archived contract |
| `The contract's project is archived. Unarchive the project first.` (or `deadline`) | `unarchive` on a contract or deadline in an archived project |
| `The time entry changed after the batch was planned.` (or `task`, `contract`) | Apply: the record no longer matches `before` |
| `The time entry was deleted after the batch was planned.` (or `task`, `contract`) | Apply: the record is gone |
| `The contract can't be deleted while other records reference it: 3 tasks.` (or another kind) | `delete` of a referenced record |
| `The contract belongs to another project.` (field `contract`) | Deadlines: the contract is in another project |
| `The deadline's contract is archived. Unarchive the contract first.` | `unarchive` on a deadline in an archived contract |
| `Start date can't be greater then End date` | Deadlines and events: `startDate` after `endDate` |
| `Delete item not found.` (field `itemId`) | `restore` of an unknown item, or of an item of another kind |
| `Only a delete item can be restored.` | `restore` of an item that isn't a delete |
| `The delete item's batch is not applied.` | `restore` of a delete item in a batch that isn't applied |
| `The delete item is already restored.` | An applied batch restored the delete item |
| `The delete item is already restored by another item of this batch.` | Two restore items for one delete item |
| `The task exists. Only a deleted task can be restored.` (or another kind) | `restore` while a row with the deleted id exists |
| `The task is archived.` (field `task`) | Time entries: `restore` while the entry's task is archived |
| `The task could not be restored: its id or client id is in use.` (or another kind) | Apply: a concurrent write took the id or client id |
| `The batch is <state>. Only a planned batch can be applied.` (or `discarded`) | The batch is applied, discarded, expired or failed |
| `The batch could not be applied because of a concurrent change. Plan a new batch.` | Apply: a deadlock or lock timeout with a concurrent transaction |
| `The batch could not be applied because a concurrent change removed or changed a record it references. Plan a new batch.` | Apply: a concurrent transaction deleted a record the batch references |
| `The batch could not be applied because of an unexpected error. Plan a new batch.` | Apply: another database error, or stored values that don't convert back to a record (e.g. a malformed `before` of an old delete item). The server logs the error |
| `Batch not found.` | Unknown batch id, or a batch planned by another user, superusers included. `result` is `null` |

Field validation messages (unknown task, blank name, invalid duration) come from the same serializers as the other API inputs.

## Audit

Each batch stores:

- Batch: kind, actor (the user who planned it), auth method (`SESSION` or `API_TOKEN`), token id and name, client IP, reason, client label, state, `createdAt`, `appliedAt` and the failure detail.
- Apply attempt: `appliedAuthMethod`, `appliedApiTokenId`, `appliedApiTokenName` and `appliedIp`, from the apply request. They are set for applied and failed batches, and empty for planned, discarded and expired ones.
- Item: kind, action, target id, time entry owner (empty for other kinds), `before` and `after`, for a restore item the delete item it restores (`restoresItemId`), and for a follow-on item the item that caused it (`causedByItemId`). An item's kind is its batch's kind, except for follow-on items. The target id is a plain number, so it is kept after a time entry is deleted. For a create it is set when the batch is applied.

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
      items { id batchId index kind action targetId userId before after restoresItemId restoredByItemId causedByItemId }
    }
  }
}
```

```json
{"filters": {"batch": "42"}, "pagination": {"offset": 0, "limit": 100}}
```

Filters (all optional, combined with AND): `batch` (batch id), `kind` (the item's own kind), `user` (time entry owner), `action` (`CREATE`, `UPDATE`, `DELETE`, `ARCHIVE`, `UNARCHIVE` or `RESTORE`), `targetId`, and `restorable` (`true`: delete items of applied batches that no applied restore item re-created yet). Newest first by default; `order: {id: ASC}` returns a batch's items in `index` order. Page through them the same way as `timeEntries`, raising `offset` until it reaches `count`.

To find the records an applied batch created, filter on `batch` and `action: CREATE`: `targetId` is the new record and `after.clientId` its client id. To find every batch that changed a record, filter on `kind` and `targetId`: ids of different kinds overlap. A delete item's `restoredByItemId` is the restore item of an applied batch that re-created the record, or `null`.

Both queries return only the batches, or items, of the kinds the user can manage. Superusers see every kind.

Users with `track.view_changebatch` (both groups) can also see batches in Django admin (Track > Change batches): read only, with the items inline and filters for kind, actor, affected user, state and date. As in the API, they see the batches and items of the kinds they can manage. Superusers see every kind.

Edits made in Django admin don't create batches, and bulk applies create no django-reversion versions. Time entries, tasks, contracts, deadlines, events and quotes are versioned with django-reversion instead: every admin save adds a version to the record's history page, and so do the "Mark time entries as billable / non-billable" actions.

## Owner sync

The web app saves an owner's entries with `cudTimeEntry`, keyed by `clientId`. If the owner's device holds an older copy of an entry, its next sync can overwrite a manager's change. The batch record still shows what the manager changed. After a large time entry batch, tell the affected users to reload the app before they edit those days.

## Not supported

- Reverting a batch. Plan a new batch that sets the `before` values again, or restores its deletes.
- Creating, archiving or deleting projects.
- Restoring records deleted in Django admin through a batch.
- Archiving events.
- Limiting a manager to some projects.
- Blocking time logged to archived tasks.
- Recording who last changed a time entry on the entry itself.
