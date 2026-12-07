"""
Bulk time entry changes for users who can manage all time entries.

A batch is planned first: every item is validated with the same rules as an owner's edit, and the batch stores
each entry's values before and after the change. Applying the batch validates again, checks that no entry changed
since planning, and writes every change in one transaction.
"""

import dataclasses
import typing

from django.core.exceptions import NON_FIELD_ERRORS
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from rest_framework import serializers

from apps.api_token.auth import get_client_ip, get_request_api_token
from apps.api_token.models import ApiToken
from apps.user.models import User
from utils.common import to_camel_case

from .models import TimeEntry, TimeEntryBatch, TimeEntryBatchItem
from .serializers import TimeEntryBatchCreateSerializer, TimeEntryBatchUpdateSerializer

Action = TimeEntryBatchItem.Action

NON_FIELD = "nonFieldErrors"

# Fields an item can set, by snapshot key
INPUT_FIELDS = {
    "user": "user",
    "task": "task",
    "date": "date",
    "type": "type",
    "description": "description",
    "status": "status",
    "duration": "duration",
    "startTime": "start_time",
    "clientId": "client_id",
}

# Fields a model clean doesn't need to check again: the serializer checks them, and existing entries may hold
# client ids that aren't ULIDs
CLEAN_EXCLUDE = ("user", "task", "client_id")


@dataclasses.dataclass
class BatchError:
    index: int | None
    """Position of the item in the batch, None for errors of the batch itself"""
    field: str
    messages: list[str]

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


class BatchApplyFailedError(Exception):
    def __init__(self, errors: list[BatchError]):
        self.errors = errors
        super().__init__("Batch apply failed")


def snapshot(entry: TimeEntry) -> dict:
    """
    Values of a time entry as stored in the batch audit. Keys and enum names match the GraphQL API
    """
    return {
        "user": str(entry.user_id),
        "task": str(entry.task_id),
        "date": entry.date.isoformat(),
        "type": TimeEntry.Type(entry.type).name if entry.type is not None else None,
        "status": TimeEntry.Status(entry.status).name,
        "description": entry.description,
        "duration": entry.duration,
        "startTime": entry.start_time.isoformat() if entry.start_time is not None else None,
        "clientId": entry.client_id,
        "durationAdjustment": entry.duration_adjustment,
        "isBillable": entry.is_billable,
    }


def snapshot_to_input(values: dict, keys: typing.Iterable[str]) -> dict:
    """
    Serializer input for the given snapshot keys
    """
    data = {}
    for key in keys:
        value = values[key]
        if key == "type" and value is not None:
            value = TimeEntry.Type[value].value
        elif key == "status":
            value = TimeEntry.Status[value].value
        data[INPUT_FIELDS[key]] = value
    return data


@dataclasses.dataclass
class ItemInput:
    index: int
    action: int
    time_entry_id: int | None = None
    data: dict = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class BuiltItem:
    input: ItemInput
    entry: TimeEntry
    before: dict | None
    after: dict | None


def _messages(value) -> list[str]:
    if isinstance(value, list | tuple):
        return [str(message) for message in value]
    return [str(value)]


def _serializer_errors(index: int, errors: dict) -> list[BatchError]:
    return [
        BatchError(index, NON_FIELD if field == "non_field_errors" else to_camel_case(field), _messages(messages))
        for field, messages in errors.items()
    ]


def _model_errors(index: int, error: DjangoValidationError) -> list[BatchError]:
    if not hasattr(error, "error_dict"):
        return [BatchError(index, NON_FIELD, list(error.messages))]
    return [
        BatchError(index, NON_FIELD if field == NON_FIELD_ERRORS else to_camel_case(field), messages)
        for field, messages in error.message_dict.items()
    ]


def _validate(
    serializer: serializers.Serializer,
    index: int,
    entry: TimeEntry | None,
) -> tuple[TimeEntry | None, list[BatchError]]:
    """
    Run the owner rules (serializer, then model clean) and return the entry with the changes set, unsaved
    """
    if not serializer.is_valid():
        return None, _serializer_errors(index, serializer.errors)
    validated_data = dict(serializer.validated_data)
    validated_data.pop("id", None)
    if entry is None:
        entry = TimeEntry(**validated_data)
    else:
        for attr, value in validated_data.items():
            setattr(entry, attr, value)
    try:
        entry.full_clean(exclude=CLEAN_EXCLUDE, validate_unique=False, validate_constraints=False)
    except DjangoValidationError as error:
        return None, _model_errors(index, error)
    return entry, []


def build_items(
    inputs: list[ItemInput],
    entries: dict[int, TimeEntry],
    context: dict,
) -> tuple[list[BuiltItem], list[BatchError]]:
    """
    Validate every item. `entries` holds the entries the items update or delete, by id
    """
    errors: list[BatchError] = []
    built: list[BuiltItem] = []

    # Client ids already used by the users of created entries
    create_client_ids = {item.data.get("client_id") for item in inputs if item.action == Action.CREATE}
    used_client_ids = set(
        TimeEntry.objects.filter(client_id__in=create_client_ids - {None}).values_list("user_id", "client_id").order_by(),
    )
    seen_entry_ids: set[int] = set()

    for item in inputs:
        if item.action == Action.CREATE:
            serializer = TimeEntryBatchCreateSerializer(data=item.data, context=context)
            entry, item_errors = _validate(serializer, item.index, None)
            if entry is not None:
                key = (entry.user_id, entry.client_id)
                if key in used_client_ids:
                    item_errors.append(
                        BatchError(item.index, "clientId", ["The user already has a time entry with this client id."]),
                    )
                used_client_ids.add(key)
            errors.extend(item_errors)
            if entry is not None and not item_errors:
                built.append(BuiltItem(input=item, entry=entry, before=None, after=snapshot(entry)))
            continue

        assert item.time_entry_id is not None
        entry = entries.get(item.time_entry_id)
        if entry is None:
            errors.append(BatchError(item.index, "id", ["Time entry not found."]))
            continue
        if item.time_entry_id in seen_entry_ids:
            errors.append(BatchError(item.index, "id", ["The time entry is already changed by another item of this batch."]))
            continue
        seen_entry_ids.add(item.time_entry_id)
        before = snapshot(entry)

        if item.action == Action.DELETE:
            built.append(BuiltItem(input=item, entry=entry, before=before, after=None))
            continue

        serializer = TimeEntryBatchUpdateSerializer(instance=entry, data=item.data, partial=True, context=context)
        updated_entry, item_errors = _validate(serializer, item.index, entry)
        errors.extend(item_errors)
        if updated_entry is not None and not item_errors:
            built.append(BuiltItem(input=item, entry=updated_entry, before=before, after=snapshot(updated_entry)))
    return built, errors


def _parse_entry_id(value) -> int | None:
    try:
        entry_id = int(value)
    except (TypeError, ValueError):
        return None
    return entry_id if entry_id > 0 else None


def parse_items(items: list[dict]) -> tuple[list[ItemInput], list[BatchError]]:
    """
    Item inputs from the GraphQL input: each item has one of `create`, `update` or `delete`
    """
    inputs: list[ItemInput] = []
    errors: list[BatchError] = []
    for index, item in enumerate(items):
        if create := item.get("create"):
            inputs.append(ItemInput(index=index, action=Action.CREATE, data=dict(create)))
            continue
        action, data = (Action.UPDATE, dict(item["update"])) if item.get("update") else (Action.DELETE, dict(item["delete"]))
        entry_id = _parse_entry_id(data.pop("id", None))
        if entry_id is None:
            errors.append(BatchError(index, "id", ["Time entry not found."]))
            continue
        inputs.append(ItemInput(index=index, action=action, time_entry_id=entry_id, data=data))
    return inputs, errors


@dataclasses.dataclass
class RequestProvenance:
    auth_method: TimeEntryBatch.AuthMethod
    api_token: ApiToken | None
    ip: str | None


def get_request_provenance(request: HttpRequest) -> RequestProvenance:
    """
    How the request was authenticated and where it came from, as stored on a batch
    """
    token = get_request_api_token(request)
    return RequestProvenance(
        auth_method=TimeEntryBatch.AuthMethod.API_TOKEN if token else TimeEntryBatch.AuthMethod.SESSION,
        api_token=token,
        ip=get_client_ip(request),
    )


def _load_entries(inputs: list[ItemInput], lock: bool = False) -> dict[int, TimeEntry]:
    entry_ids = [item.time_entry_id for item in inputs if item.time_entry_id is not None]
    queryset = TimeEntry.objects.all()
    if lock:
        queryset = queryset.select_for_update()
    return queryset.in_bulk(entry_ids)


def plan_batch(
    request: HttpRequest,
    context: dict,
    *,
    reason: str,
    client_label: str | None,
    items: list[dict],
) -> tuple[TimeEntryBatch | None, list[BatchError]]:
    """
    Validate the items and store a planned batch. Nothing is stored when any item fails
    """
    reason = reason.strip()
    client_label = (client_label or "").strip()
    errors: list[BatchError] = []
    if not reason:
        errors.append(BatchError(None, "reason", ["Reason is required."]))
    if len(client_label) > TimeEntryBatch.CLIENT_LABEL_MAX_LENGTH:
        errors.append(
            BatchError(
                None,
                "clientLabel",
                [f"Client label can be at most {TimeEntryBatch.CLIENT_LABEL_MAX_LENGTH} characters."],
            ),
        )
    if not items:
        errors.append(BatchError(None, "items", ["Add at least one item."]))
    if len(items) > TimeEntryBatch.MAX_ITEMS:
        errors.append(BatchError(None, "items", [f"A batch can have at most {TimeEntryBatch.MAX_ITEMS} items."]))
    if errors:
        return None, errors

    inputs, errors = parse_items(items)
    built, build_errors = build_items(inputs, _load_entries(inputs), context)
    errors.extend(build_errors)
    if errors:
        return None, sorted(errors, key=lambda error: -1 if error.index is None else error.index)

    provenance = get_request_provenance(request)
    with transaction.atomic():
        batch = TimeEntryBatch.objects.create(
            actor=request.user,
            auth_method=provenance.auth_method,
            api_token=provenance.api_token,
            api_token_name=provenance.api_token.name if provenance.api_token else "",
            ip_address=provenance.ip,
            reason=reason,
            client_label=client_label,
        )
        TimeEntryBatchItem.objects.bulk_create(
            [
                TimeEntryBatchItem(
                    batch=batch,
                    index=item.input.index,
                    action=item.input.action,
                    time_entry_id=item.input.time_entry_id,
                    user_id=item.entry.user_id,
                    before=item.before,
                    after=item.after,
                )
                for item in built
            ],
        )
    return batch, []


def _stored_input(item: TimeEntryBatchItem) -> ItemInput:
    """
    Item input rebuilt from the stored values: all fields for a create, the changed fields for an update
    """
    if item.action == Action.CREATE:
        assert item.after is not None
        return ItemInput(index=item.index, action=item.action, data=snapshot_to_input(item.after, INPUT_FIELDS))
    if item.action == Action.UPDATE:
        assert item.before is not None
        assert item.after is not None
        changed = [key for key in INPUT_FIELDS if item.after[key] != item.before[key]]
        return ItemInput(
            index=item.index,
            action=item.action,
            time_entry_id=item.time_entry_id,
            data=snapshot_to_input(item.after, changed),
        )
    return ItemInput(index=item.index, action=item.action, time_entry_id=item.time_entry_id)


def _apply_items(batch: TimeEntryBatch, context: dict):
    """
    Write the batch's changes. Raises BatchApplyFailedError when an entry changed since planning or an item fails
    """
    items = list(batch.items.order_by("index"))
    inputs = [_stored_input(item) for item in items]
    entries = _load_entries(inputs, lock=True)

    errors: list[BatchError] = []
    for item in items:
        if item.action == Action.CREATE:
            continue
        assert item.time_entry_id is not None
        entry = entries.get(item.time_entry_id)
        if entry is None:
            errors.append(BatchError(item.index, "id", ["The time entry was deleted after the batch was planned."]))
        elif snapshot(entry) != item.before:
            errors.append(BatchError(item.index, "id", ["The time entry changed after the batch was planned."]))
    if errors:
        raise BatchApplyFailedError(errors)

    built, errors = build_items(inputs, entries, context)
    if errors:
        raise BatchApplyFailedError(errors)

    items_by_index = {item.index: item for item in items}
    for built_item in built:
        if built_item.input.action == Action.DELETE:
            built_item.entry.delete()
            continue
        built_item.entry.save()
        if built_item.input.action == Action.CREATE:
            item = items_by_index[built_item.input.index]
            item.time_entry_id = built_item.entry.pk
            item.save(update_fields=("time_entry_id",))


def _lock_create_users(batch: TimeEntryBatch):
    """
    Lock the users the batch creates entries for, in id order. A concurrent apply that creates entries for one of
    these users waits for this transaction, so its client id check sees the entries written here
    """
    user_ids = batch.items.filter(action=Action.CREATE).values("user_id")
    list(User.objects.select_for_update().filter(pk__in=user_ids).order_by("pk").values_list("pk", flat=True))


def _get_own_batch(
    batch_id: int,
    user: User,
    verb: str,
    past_verb: str,
) -> tuple[TimeEntryBatch | None, list[BatchError]]:
    """
    The batch, locked, when the user planned it and it is still planned. Marks a planned batch past its expiry
    as expired. Call inside a transaction
    """
    batch = TimeEntryBatch.objects.select_for_update().filter(pk=batch_id).first()
    if batch is None:
        return None, [BatchError(None, NON_FIELD, ["Batch not found."])]
    if batch.actor_id != user.pk:
        return None, [BatchError(None, NON_FIELD, [f"Only the user who planned this batch can {verb} it."])]
    if batch.state == TimeEntryBatch.State.PLANNED and batch.is_expired():
        batch.state = TimeEntryBatch.State.EXPIRED
        batch.save(update_fields=("state",))
    if batch.state != TimeEntryBatch.State.PLANNED:
        return batch, [
            BatchError(
                None,
                NON_FIELD,
                [f"The batch is {batch.get_state_display().lower()}. Only a planned batch can be {past_verb}."],
            ),
        ]
    return batch, []


APPLY_PROVENANCE_FIELDS = ("applied_auth_method", "applied_api_token", "applied_api_token_name", "applied_ip")


def apply_batch(
    request: HttpRequest,
    batch_id: int,
    context: dict,
) -> tuple[TimeEntryBatch | None, list[BatchError]]:
    """
    Apply a planned batch. On any error no entry is written and the batch is marked failed.
    Applied and failed batches both store the provenance of the apply request
    """
    user = typing.cast("User", request.user)
    with transaction.atomic():
        batch, errors = _get_own_batch(batch_id, user, "apply", "applied")
        if errors or batch is None:
            return batch, errors
        provenance = get_request_provenance(request)
        batch.applied_auth_method = provenance.auth_method
        batch.applied_api_token = provenance.api_token
        batch.applied_api_token_name = provenance.api_token.name if provenance.api_token else ""
        batch.applied_ip = provenance.ip
        _lock_create_users(batch)
        try:
            # Rolled back on failure, while the failed state below is kept
            with transaction.atomic():
                _apply_items(batch, context)
        except BatchApplyFailedError as error:
            batch.state = TimeEntryBatch.State.FAILED
            batch.failure = [error_.as_dict() for error_ in error.errors]
            batch.save(update_fields=("state", "failure", *APPLY_PROVENANCE_FIELDS))
            return batch, error.errors
        batch.state = TimeEntryBatch.State.APPLIED
        batch.applied_at = timezone.now()
        batch.save(update_fields=("state", "applied_at", *APPLY_PROVENANCE_FIELDS))
        return batch, []


def discard_batch(batch_id: int, user: User) -> tuple[TimeEntryBatch | None, list[BatchError]]:
    with transaction.atomic():
        batch, errors = _get_own_batch(batch_id, user, "discard", "discarded")
        if errors or batch is None:
            return batch, errors
        batch.state = TimeEntryBatch.State.DISCARDED
        batch.save(update_fields=("state",))
        return batch, []
