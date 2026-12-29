"""
Bulk changes through change batches.

A batch is planned first: every item is validated, and the batch stores each target's values before and after the
change. Applying the batch validates again, checks that no target changed since planning, and writes every change
in one transaction. A batch holds changes to one kind of record, and a `ChangeHandler` holds the rules of each kind.
Besides these, a batch stores the follow-on items: changes to records of another kind that its items cause, such as
the deadlines that move with a contract.
"""

import collections
import dataclasses
import datetime
import functools
import logging
import typing

from django.core.exceptions import NON_FIELD_ERRORS
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import ProhibitNullCharactersValidator
from django.db import DatabaseError, IntegrityError, OperationalError, connection, models, transaction
from django.http import HttpRequest
from django.utils import timezone
from rest_framework import serializers
from rest_framework.validators import ProhibitSurrogateCharactersValidator

from apps.api_token.auth import get_client_ip, get_request_api_token
from apps.api_token.models import ApiToken
from apps.api_token.scopes import ApiTokenScope, with_implied_scopes
from apps.track.models import ChangeBatch, ChangeBatchItem
from apps.track.serializers import BATCH_RELATED_ROWS, BatchPrimaryKeyRelatedField, parse_id
from apps.user.models import User
from utils.common import to_camel_case
from utils.ulid import generate_ulid

from .dependents import Dependents, count_dependents

logger = logging.getLogger(__name__)

Action = ChangeBatchItem.Action
Kind = ChangeBatch.Kind

NON_FIELD = "nonFieldErrors"
CONCURRENT_APPLY_MESSAGE = "The batch could not be applied because of a concurrent change. Plan a new batch."
CONSTRAINT_FAILED_MESSAGE = (
    "The batch could not be applied because a concurrent change removed or changed a record it references. Plan a new batch."
)
UNEXPECTED_ERROR_MESSAGE = "The batch could not be applied because of an unexpected error. Plan a new batch."
# Errors of stored values that don't convert back to a record, e.g. a malformed snapshot of an older delete item
SNAPSHOT_ERRORS = (ValueError, TypeError, KeyError)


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


@dataclasses.dataclass
class ItemInput:
    index: int
    action: int
    target_id: int | None = None
    data: dict = dataclasses.field(default_factory=dict)
    """Serializer input of a create or an update. For a restore on apply, the values the plan stored"""
    restores_item_id: int | None = None
    """Delete item of a restore"""


@dataclasses.dataclass
class BuiltItem:
    input: ItemInput
    instance: models.Model
    before: dict | None
    after: dict | None


@dataclasses.dataclass
class FollowOnItem:
    """
    A change to a record of another kind that an item of the batch causes
    """

    caused_by_index: int
    kind: int
    action: int
    target_id: int
    before: dict
    after: dict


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


def in_bulk_by_pk(queryset: models.QuerySet, ids: list[int]) -> dict[int, typing.Any]:
    """
    Like `in_bulk`, with the rows read in id order. With `select_for_update`, applies that lock some of the same rows
    lock them in the same order, so they wait for each other instead of deadlocking
    """
    return {instance.pk: instance for instance in queryset.filter(pk__in=ids).order_by("pk")}


# Characters that a text column can't store, checked as the serializers' text fields check them
TEXT_VALIDATORS = (ProhibitNullCharactersValidator(), ProhibitSurrogateCharactersValidator())


def text_errors(value: str) -> list[str]:
    """
    Messages for the characters of `value` that a text column can't store: NUL and unpaired surrogates
    """
    messages: list[str] = []
    for validator in TEXT_VALIDATORS:
        try:
            validator(value)
        except DjangoValidationError as error:
            messages.extend(error.messages)
        except serializers.ValidationError as error:
            messages.extend(_messages(error.detail))
    return messages


def same_value(stored, current) -> bool:
    """
    Whether a value stored in a JSON column equals the current value. The column reads a number without a fraction
    back as an `int`, e.g. the float `1e23` as `100000000000000000000000`, so numbers compare as floats
    """
    numbers = (int, float)
    if (
        isinstance(stored, numbers)
        and isinstance(current, numbers)
        and not isinstance(stored, bool)
        and not isinstance(current, bool)
    ):
        return float(stored) == float(current)
    return stored == current


def ensure_sequence_past_rows(model: type[models.Model]):
    """
    Move the id sequence of the model's table past the highest id when it is behind, so rows inserted with an explicit
    id don't collide with later generated ids
    """
    table = model._meta.db_table
    column = typing.cast("models.Field", model._meta.pk).column
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT setval(seq, max_id) FROM (SELECT MAX({quote(column)}) AS max_id FROM {quote(table)}) AS rows,"  # noqa: S608
            " (SELECT pg_get_serial_sequence(%s, %s)::regclass AS seq) AS sequence"
            " WHERE seq IS NOT NULL AND max_id > COALESCE(pg_sequence_last_value(seq), 0)",
            [table, column],
        )


_MISSING = object()


@dataclasses.dataclass
class RestoreSources:
    """
    What the restore items of a batch need: their delete items, which of those an applied batch already restored,
    which of the deleted ids exist again, and which of the users who created the deleted rows still exist
    """

    items: dict[int, ChangeBatchItem]
    restored_item_ids: set[int]
    existing_target_ids: set[int]
    existing_user_ids: set[int]


class ChangeHandler:
    """
    Rules of one kind of batch: the items it accepts, how they are validated, stored and written
    """

    kind: typing.ClassVar[ChangeBatch.Kind]
    model: typing.ClassVar[type[models.Model]]
    label: typing.ClassVar[str]
    """Name of the target in messages, e.g. `time entry`"""
    permission: typing.ClassVar[str]
    permission_message: typing.ClassVar[str]
    write_scope: typing.ClassVar[ApiTokenScope]
    create_serializer_class: typing.ClassVar[type[serializers.Serializer]]
    update_serializer_class: typing.ClassVar[type[serializers.Serializer]]
    item_actions: typing.ClassVar[dict[str, int]]
    """Action of each key of a GraphQL item input"""
    input_fields: typing.ClassVar[dict[str, str]]
    """Fields an item can set: snapshot key -> serializer field"""
    clean_exclude: typing.ClassVar[tuple[str, ...]] = ()
    """Fields the model clean doesn't check again"""
    client_id_used_message: typing.ClassVar[str]
    client_id_unique_in_db: typing.ClassVar[bool] = False
    """A database constraint keeps client ids unique, so a create can fail on a concurrent write"""
    restore_serializer_class: typing.ClassVar[type[serializers.Serializer] | None] = None
    """Serializer that checks the values of a restore. The create serializer when not set"""
    context_keys: typing.ClassVar[frozenset[str]] = frozenset()
    """Snapshot keys that a token reads only with `context:read`"""
    save_kwargs: typing.ClassVar[dict[str, typing.Any]] = {}
    """Extra arguments of the model's `save()`"""

    def has_permission(self, user: User) -> bool:
        return user.is_superuser or user.has_perm(self.permission)

    def has_write_scope(self, request: HttpRequest) -> bool:
        """
        Whether the request's token has the write scope of the kind. Session requests have every scope
        """
        token = get_request_api_token(request)
        return token is None or self.write_scope.value in with_implied_scopes(token.scopes)

    # Values
    def snapshot(self, instance) -> dict:
        """
        Values of a target as stored in the batch audit. Keys and enum names match the GraphQL API
        """
        raise NotImplementedError

    def restore_snapshot(self, instance) -> dict:
        """
        Values a restore needs besides the snapshot. The `before` of a delete item and the `after` of a restore item
        store them with the snapshot
        """
        return {}

    def full_snapshot(self, instance) -> dict:
        return {**self.snapshot(instance), **self.restore_snapshot(instance)}

    def is_stale(self, instance, before: dict) -> bool:
        """
        Whether the target changed since `before` was stored. Only the snapshot keys count: the values that only a
        restore needs are system managed
        """
        return any(not same_value(before.get(key, _MISSING), value) for key, value in self.snapshot(instance).items())

    def snapshot_to_input(self, values: dict, keys: typing.Iterable[str]) -> dict:
        """
        Serializer input for the given snapshot keys
        """
        return {self.input_fields[key]: values[key] for key in keys}

    def item_user_id(self, instance) -> int | None:
        """
        User stored on the batch item
        """
        return None

    # Client ids
    def client_id_key(self, instance) -> typing.Hashable:
        return instance.client_id

    def used_client_id_keys(self, client_ids: set[str]) -> set:
        return set(self.model.objects.filter(client_id__in=client_ids).values_list("client_id", flat=True).order_by())

    # Loading and writing
    def load(self, target_ids: list[int], lock: bool = False) -> dict[int, typing.Any]:
        queryset = self.model.objects.all()
        if lock:
            queryset = queryset.select_for_update()
        return in_bulk_by_pk(queryset, target_ids)

    def lock_for_apply(self, batch: ChangeBatch):
        """
        Locks taken before the targets are loaded
        """

    def save(self, instance, action: int, actor: User):
        instance.save(force_insert=action == Action.RESTORE, **self.save_kwargs)

    def delete_rows(self, target_ids: list[int]):
        """
        Delete the rows with a queryset delete, which skips the model's `delete()`
        """
        self.model._base_manager.filter(pk__in=target_ids).delete()

    def save_restored(self, instance, actor: User):
        """
        Insert a restored row with its id. The insert sets `created_at` to now, so an update sets it back
        """
        created_at = getattr(instance, "created_at", None)
        self.save(instance, Action.RESTORE, actor)
        if created_at is not None:
            self.model._base_manager.filter(pk=instance.pk).update(created_at=created_at)
            instance.created_at = created_at

    # Validation
    @property
    def not_found_message(self) -> str:
        return f"{self.label.capitalize()} not found."

    def new_instance(self, validated_data: dict):
        return self.model(**validated_data)

    def delete_blocked_message(self, dependents: list[Dependents]) -> str:
        listed = ", ".join(str(item) for item in dependents)
        return f"The {self.label} can't be deleted while other records reference it: {listed}."

    def dependents(self, target_ids: list[int]) -> dict[int, list[Dependents]]:
        """
        Rows that reference the targets of delete items, by target id. Any of them blocks the delete
        """
        return count_dependents(self.model, target_ids)

    # Restore
    def restore_defaults(self, actor: User) -> dict:
        """
        Values of a restore that a delete item stored before its kind snapshotted them
        """
        return {"clientId": generate_ulid()}

    def restore_input(self, values: dict) -> dict:
        return self.snapshot_to_input(values, [key for key in self.input_fields if key in values])

    def restore_check(self, item: ItemInput, instance) -> list[BatchError]:
        """
        Rules of the kind that run after the values of a restore are valid, besides `check`
        """
        return []

    def prepare_restore(self, item: ItemInput, instance, values: dict, sources: "RestoreSources", actor: User):
        """
        Set what a restore keeps from the deleted row besides the fields an item can set
        """
        instance.pk = item.target_id
        if "createdAt" in values:
            instance.created_at = datetime.datetime.fromisoformat(values["createdAt"])

    def load_restore_sources(self, inputs: list[ItemInput], lock: bool = False) -> "RestoreSources":
        """
        The delete items of the restore items, locked on apply, so concurrent restores of one delete item wait for
        each other
        """
        item_ids = [item.restores_item_id for item in inputs if item.restores_item_id is not None]
        if not item_ids:
            return RestoreSources(items={}, restored_item_ids=set(), existing_target_ids=set(), existing_user_ids=set())
        # Follow-on items are of another kind than their batch, and they are never delete items
        queryset = ChangeBatchItem.objects.select_related("batch").filter(kind=self.kind, batch__kind=self.kind)
        if lock:
            queryset = queryset.select_for_update(of=("self",))
        items = in_bulk_by_pk(queryset, item_ids)
        target_ids = {item.target_id for item in items.values() if item.target_id is not None}
        user_ids = {int(item.before["createdBy"]) for item in items.values() if item.before and "createdBy" in item.before}
        return RestoreSources(
            items=items,
            restored_item_ids=set(
                ChangeBatchItem.objects.filter(restores_item__in=list(items), batch__state=ChangeBatch.State.APPLIED)
                .values_list("restores_item_id", flat=True)
                .order_by(),
            ),
            existing_target_ids=set(
                self.model._base_manager.filter(pk__in=target_ids).values_list("pk", flat=True).order_by(),
            ),
            existing_user_ids=set(User.objects.filter(pk__in=user_ids).values_list("pk", flat=True).order_by()),
        )

    def resolve_restore(
        self,
        item: ItemInput,
        sources: "RestoreSources",
        seen_item_ids: set[int],
        actor: User,
    ) -> tuple[dict | None, list[BatchError]]:
        """
        Values that re-create the row of a restore's delete item: the delete item's `before`, with defaults for the
        keys it lacks. On apply the defaults are the values the plan stored. Sets the item's target id
        """

        def error(message: str) -> tuple[None, list[BatchError]]:
            return None, [BatchError(item.index, "itemId", [message])]

        source = sources.items.get(typing.cast("int", item.restores_item_id))
        if source is None:
            return error("Delete item not found.")
        if source.action != Action.DELETE:
            return error("Only a delete item can be restored.")
        if source.batch.state != ChangeBatch.State.APPLIED:
            return error("The delete item's batch is not applied.")
        if source.pk in sources.restored_item_ids:
            return error("The delete item is already restored.")
        if source.pk in seen_item_ids:
            return error("The delete item is already restored by another item of this batch.")
        seen_item_ids.add(source.pk)
        item.target_id = source.target_id
        return {**(item.data or self.restore_defaults(actor)), **(source.before or {})}, []

    def validate(
        self,
        serializer: serializers.Serializer,
        index: int,
        instance,
        prepare: typing.Callable[[typing.Any], None] | None = None,
    ) -> tuple[typing.Any, list[BatchError]]:
        """
        Run the serializer, then the model clean, and return the target with the changes set, unsaved. `prepare` sets
        the values the serializer doesn't check, such as the kept values of a restore, before the model clean
        """
        if not serializer.is_valid():
            return None, _serializer_errors(index, serializer.errors)
        validated_data = dict(serializer.validated_data)
        validated_data.pop("id", None)
        if instance is None:
            instance = self.new_instance(validated_data)
        else:
            for attr, value in validated_data.items():
                setattr(instance, attr, value)
        if prepare is not None:
            prepare(instance)
        try:
            instance.full_clean(exclude=self.clean_exclude, validate_unique=False, validate_constraints=False)
        except DjangoValidationError as error:
            return None, _model_errors(index, error)
        return instance, []

    def check(self, item: ItemInput, instance, before: dict | None) -> list[BatchError]:
        """
        Rules of the kind that run after a create or an update is valid
        """
        return []

    def change(self, item: ItemInput, instance, before: dict, context: dict) -> tuple[typing.Any, list[BatchError]]:
        """
        Apply an item other than a create or a delete to a loaded target, unsaved
        """
        assert item.action == Action.UPDATE
        serializer = self.update_serializer_class(instance=instance, data=item.data, partial=True, context=context)
        instance, errors = self.validate(serializer, item.index, instance)
        if instance is not None and not errors:
            errors = self.check(item, instance, before)
        return instance, errors

    def load_related_rows(self, inputs: list[ItemInput], restore_values: dict[int, dict], context: dict) -> dict:
        """
        Rows that the relation fields of the item serializers read, with one query per field instead of one per item,
        by serializer class and field name
        """
        data_by_class: dict[type[serializers.Serializer], list[dict]] = collections.defaultdict(list)
        for item in inputs:
            if item.action == Action.CREATE:
                data_by_class[self.create_serializer_class].append(item.data)
            elif item.action == Action.UPDATE:
                data_by_class[self.update_serializer_class].append(item.data)
            elif item.action == Action.RESTORE and item.index in restore_values:
                try:
                    data = self.restore_input(restore_values[item.index])
                except SNAPSHOT_ERRORS:
                    # Validating the item raises the error again
                    continue
                data_by_class[self.restore_serializer_class or self.create_serializer_class].append(data)
        rows = {}
        for serializer_class, data_list in data_by_class.items():
            for name, field in serializer_class(context=context).fields.items():
                if not isinstance(field, BatchPrimaryKeyRelatedField):
                    continue
                pks = {pk for data in data_list if name in data and (pk := field.to_pk(data[name])) is not None}
                rows[(serializer_class, name)] = field.get_queryset().in_bulk(pks)
        return rows

    def build_items(
        self,
        inputs: list[ItemInput],
        instances: dict[int, typing.Any],
        context: dict,
        lock: bool = False,
    ) -> tuple[list[BuiltItem], list[BatchError]]:
        """
        Validate every item. `instances` holds the targets of the items that change existing records, by id. `lock`
        locks the delete items of restores
        """
        errors: list[BatchError] = []
        built: list[BuiltItem] = []
        actor = typing.cast("User", context["request"].user)

        sources = self.load_restore_sources(inputs, lock=lock)
        restore_values: dict[int, dict] = {}
        seen_item_ids: set[int] = set()
        for item in inputs:
            if item.action == Action.RESTORE:
                values, item_errors = self.resolve_restore(item, sources, seen_item_ids, actor)
                errors.extend(item_errors)
                if values is not None:
                    restore_values[item.index] = values
        context = {**context, BATCH_RELATED_ROWS: self.load_related_rows(inputs, restore_values, context)}

        create_client_ids = {item.data.get("client_id") for item in inputs if item.action == Action.CREATE}
        create_client_ids |= {values.get("clientId") for values in restore_values.values()}
        # The serializers report the client ids that a text column can't store
        used_client_ids = self.used_client_id_keys(
            {
                client_id
                for client_id in create_client_ids
                if client_id and isinstance(client_id, str) and not text_errors(client_id)
            },
        )
        seen_target_ids: set[int] = set()
        dependents = self.dependents(
            [item.target_id for item in inputs if item.action == Action.DELETE and item.target_id in instances],
        )

        for item in inputs:
            if item.action in (Action.CREATE, Action.RESTORE):
                values = None
                prepare = None
                if item.action == Action.CREATE:
                    serializer = self.create_serializer_class(data=item.data, context=context)
                else:
                    values = restore_values.get(item.index)
                    if values is None:
                        continue
                    assert item.target_id is not None
                    if item.target_id in seen_target_ids:
                        errors.append(self.already_changed_error(item.index))
                        continue
                    seen_target_ids.add(item.target_id)
                    if item.target_id in sources.existing_target_ids:
                        errors.append(
                            BatchError(
                                item.index,
                                "itemId",
                                [f"The {self.label} exists. Only a deleted {self.label} can be restored."],
                            ),
                        )
                        continue
                    serializer_class = self.restore_serializer_class or self.create_serializer_class
                    serializer = serializer_class(data=self.restore_input(values), context=context)
                    prepare = functools.partial(self.prepare_restore, item, values=values, sources=sources, actor=actor)
                instance, item_errors = self.validate(serializer, item.index, None, prepare)
                if instance is not None:
                    key = self.client_id_key(instance)
                    if key in used_client_ids:
                        item_errors.append(BatchError(item.index, "clientId", [self.client_id_used_message]))
                    used_client_ids.add(key)
                    if not item_errors:
                        item_errors = self.check(item, instance, None)
                    if not item_errors and values is not None:
                        item_errors = self.restore_check(item, instance)
                errors.extend(item_errors)
                if instance is None or item_errors:
                    continue
                if values is not None:
                    built.append(BuiltItem(input=item, instance=instance, before=None, after=self.full_snapshot(instance)))
                else:
                    built.append(BuiltItem(input=item, instance=instance, before=None, after=self.snapshot(instance)))
                continue

            assert item.target_id is not None
            instance = instances.get(item.target_id)
            if instance is None:
                errors.append(BatchError(item.index, "id", [self.not_found_message]))
                continue
            if item.target_id in seen_target_ids:
                errors.append(self.already_changed_error(item.index))
                continue
            seen_target_ids.add(item.target_id)

            if item.action == Action.DELETE:
                if item.target_id in dependents:
                    errors.append(
                        BatchError(item.index, "id", [self.delete_blocked_message(dependents[item.target_id])]),
                    )
                    continue
                built.append(BuiltItem(input=item, instance=instance, before=self.full_snapshot(instance), after=None))
                continue

            before = self.snapshot(instance)
            changed, item_errors = self.change(item, instance, before, context)
            errors.extend(item_errors)
            if changed is not None and not item_errors:
                built.append(BuiltItem(input=item, instance=changed, before=before, after=self.snapshot(changed)))
        errors.extend(self.check_built(built))
        return built, sorted(errors, key=lambda error: typing.cast("int", error.index))

    def check_built(self, built: list[BuiltItem]) -> list[BatchError]:
        """
        Rules of the kind that compare the valid items with each other, and with the database in one query
        """
        return []

    def already_changed_error(self, index: int) -> BatchError:
        return BatchError(index, "id", [f"The {self.label} is already changed by another item of this batch."])

    def parse_items(self, items: list[dict]) -> tuple[list[ItemInput], list[BatchError]]:
        """
        Item inputs from the GraphQL input: each item sets one of the keys of `item_actions`
        """
        inputs: list[ItemInput] = []
        errors: list[BatchError] = []
        for index, item in enumerate(items):
            key, action = next((key, action) for key, action in self.item_actions.items() if item.get(key))
            data = dict(item[key])
            if action == Action.CREATE:
                inputs.append(ItemInput(index=index, action=action, data=data))
                continue
            if action == Action.RESTORE:
                restores_item_id = parse_id(data.get("item_id"))
                if restores_item_id is None:
                    errors.append(BatchError(index, "itemId", ["Delete item not found."]))
                    continue
                inputs.append(ItemInput(index=index, action=action, restores_item_id=restores_item_id))
                continue
            target_id = parse_id(data.pop("id", None))
            if target_id is None:
                errors.append(BatchError(index, "id", [self.not_found_message]))
                continue
            inputs.append(ItemInput(index=index, action=action, target_id=target_id, data=data))
        return inputs, errors

    def stored_input(self, item: ChangeBatchItem) -> ItemInput:
        """
        Item input rebuilt from the stored values: all fields for a create, the changed fields for an update
        """
        if item.action == Action.CREATE:
            assert item.after is not None
            return ItemInput(
                index=item.index,
                action=item.action,
                data=self.snapshot_to_input(item.after, self.input_fields),
            )
        if item.action == Action.UPDATE:
            assert item.before is not None
            assert item.after is not None
            # A batch planned before a field existed lacks its key. `is_stale` reports it
            changed = [key for key in self.input_fields if item.after.get(key) != item.before.get(key)]
            return ItemInput(
                index=item.index,
                action=item.action,
                target_id=item.target_id,
                data=self.snapshot_to_input(item.after, changed),
            )
        if item.action == Action.RESTORE:
            return ItemInput(
                index=item.index,
                action=item.action,
                data=item.after or {},
                restores_item_id=item.restores_item_id,
            )
        return ItemInput(index=item.index, action=item.action, target_id=item.target_id)

    def plan_follow_ons(self, built: list[BuiltItem], request: HttpRequest) -> tuple[list[FollowOnItem], list[BatchError]]:
        """
        The changes to records of other kinds that the built items cause
        """
        return [], []

    def apply_follow_ons(self, built: list[BuiltItem], follow_on_items: list[ChangeBatchItem], actor: User):
        """
        Write the follow-on items, after the batch's own items. Raises BatchApplyFailedError when the changes that the
        built items cause differ from the follow-on items
        """
        assert not follow_on_items

    def load_inputs(self, inputs: list[ItemInput], lock: bool = False) -> dict[int, typing.Any]:
        return self.load([item.target_id for item in inputs if item.target_id is not None], lock=lock)

    def write(self, built: list[BuiltItem], items: list[ChangeBatchItem], actor: User):
        """
        Save the changes. Raises BatchApplyFailedError when a create or a restore breaks a database constraint
        """
        items_by_index = {item.index: item for item in items}
        delete_ids = []
        for built_item in built:
            if built_item.input.action != Action.DELETE:
                continue
            delete_ids.append(built_item.instance.pk)
            # Values that only a restore needs can change between plan and apply
            item = items_by_index[built_item.input.index]
            if item.before != built_item.before:
                item.before = built_item.before
                item.save(update_fields=("before",))
        if delete_ids:
            self.delete_rows(delete_ids)

        restored = False
        for built_item in built:
            action = built_item.input.action
            if action == Action.DELETE:
                continue
            if action == Action.RESTORE:
                try:
                    with transaction.atomic():
                        self.save_restored(built_item.instance, actor)
                except IntegrityError as error:
                    raise BatchApplyFailedError(
                        [
                            BatchError(
                                built_item.input.index,
                                "itemId",
                                [f"The {self.label} could not be restored: its id or client id is in use."],
                            ),
                        ],
                    ) from error
                restored = True
                # What a restore brings back can change between plan and apply
                item = items_by_index[built_item.input.index]
                if item.after != built_item.after:
                    item.after = built_item.after
                    item.save(update_fields=("after",))
            elif action == Action.CREATE and self.client_id_unique_in_db:
                try:
                    with transaction.atomic():
                        self.save(built_item.instance, action, actor)
                except IntegrityError as error:
                    raise BatchApplyFailedError(
                        [BatchError(built_item.input.index, "clientId", [self.client_id_used_message])],
                    ) from error
            else:
                self.save(built_item.instance, action, actor)
            if action == Action.CREATE:
                item = items_by_index[built_item.input.index]
                item.target_id = built_item.instance.pk
                item.save(update_fields=("target_id",))
        if restored:
            ensure_sequence_past_rows(self.model)

    def apply_items(self, batch: ChangeBatch, context: dict, actor: User):
        """
        Write the batch's changes. Raises BatchApplyFailedError when a target changed since planning or an item fails
        """
        items = list(batch.items.filter(caused_by_item__isnull=True).order_by("index"))
        follow_on_items = list(batch.items.filter(caused_by_item__isnull=False).order_by("index"))
        inputs = [self.stored_input(item) for item in items]
        instances = self.load_inputs(inputs, lock=True)

        errors: list[BatchError] = []
        for item in items:
            if item.action in (Action.CREATE, Action.RESTORE):
                continue
            assert item.target_id is not None
            assert item.before is not None
            instance = instances.get(item.target_id)
            if instance is None:
                errors.append(BatchError(item.index, "id", [f"The {self.label} was deleted after the batch was planned."]))
            elif self.is_stale(instance, item.before):
                errors.append(BatchError(item.index, "id", [f"The {self.label} changed after the batch was planned."]))
        if errors:
            raise BatchApplyFailedError(errors)

        built, errors = self.build_items(inputs, instances, context, lock=True)
        if errors:
            raise BatchApplyFailedError(errors)
        self.write(built, items, actor)
        self.apply_follow_ons(built, follow_on_items, actor)


HANDLERS: dict[int, ChangeHandler] = {}


_HandlerT = typing.TypeVar("_HandlerT", bound=ChangeHandler)


def register(handler: _HandlerT) -> _HandlerT:
    HANDLERS[handler.kind] = handler
    return handler


def get_handler(kind: int) -> ChangeHandler:
    return HANDLERS[kind]


def managed_kinds(user: User) -> list[int]:
    """
    Kinds of batches the user can plan, apply and read
    """
    return [kind for kind, handler in HANDLERS.items() if handler.has_permission(user)]


@dataclasses.dataclass
class RequestProvenance:
    auth_method: ChangeBatch.AuthMethod
    api_token: ApiToken | None
    ip: str | None


def get_request_provenance(request: HttpRequest) -> RequestProvenance:
    """
    How the request was authenticated and where it came from, as stored on a batch
    """
    token = get_request_api_token(request)
    return RequestProvenance(
        auth_method=ChangeBatch.AuthMethod.API_TOKEN if token else ChangeBatch.AuthMethod.SESSION,
        api_token=token,
        ip=get_client_ip(request),
    )


def plan_batch(
    handler: ChangeHandler,
    request: HttpRequest,
    context: dict,
    *,
    reason: str,
    client_label: str | None,
    items: list[dict],
) -> tuple[ChangeBatch | None, list[BatchError]]:
    """
    Validate the items and store a planned batch, with its follow-on items after its own items. Nothing is stored when
    any item fails
    """
    reason = reason.strip()
    client_label = (client_label or "").strip()
    errors: list[BatchError] = []
    if not reason:
        errors.append(BatchError(None, "reason", ["Reason is required."]))
    for field, value in (("reason", reason), ("clientLabel", client_label)):
        if messages := text_errors(value):
            errors.append(BatchError(None, field, messages))
    if len(client_label) > ChangeBatch.CLIENT_LABEL_MAX_LENGTH:
        errors.append(
            BatchError(
                None,
                "clientLabel",
                [f"Client label can be at most {ChangeBatch.CLIENT_LABEL_MAX_LENGTH} characters."],
            ),
        )
    if not items:
        errors.append(BatchError(None, "items", ["Add at least one item."]))
    if len(items) > ChangeBatch.MAX_ITEMS:
        errors.append(BatchError(None, "items", [f"A batch can have at most {ChangeBatch.MAX_ITEMS} items."]))
    if errors:
        return None, errors

    inputs, errors = handler.parse_items(items)
    built, build_errors = handler.build_items(inputs, handler.load_inputs(inputs), context)
    errors.extend(build_errors)
    follow_ons: list[FollowOnItem] = []
    if not errors:
        follow_ons, errors = handler.plan_follow_ons(built, request)
    if errors:
        return None, sorted(errors, key=lambda error: -1 if error.index is None else error.index)

    provenance = get_request_provenance(request)
    with transaction.atomic():
        batch = ChangeBatch.objects.create(
            kind=handler.kind,
            actor=request.user,
            auth_method=provenance.auth_method,
            api_token=provenance.api_token,
            api_token_name=provenance.api_token.name if provenance.api_token else "",
            ip_address=provenance.ip,
            reason=reason,
            client_label=client_label,
        )
        created = ChangeBatchItem.objects.bulk_create(
            [
                ChangeBatchItem(
                    batch=batch,
                    index=item.input.index,
                    kind=handler.kind,
                    action=item.input.action,
                    target_id=item.input.target_id,
                    user_id=handler.item_user_id(item.instance),
                    before=item.before,
                    after=item.after,
                    restores_item_id=item.input.restores_item_id,
                )
                for item in built
            ],
        )
        items_by_index = {item.index: item for item in created}
        ChangeBatchItem.objects.bulk_create(
            [
                ChangeBatchItem(
                    batch=batch,
                    index=len(items) + position,
                    kind=follow_on.kind,
                    action=follow_on.action,
                    target_id=follow_on.target_id,
                    before=follow_on.before,
                    after=follow_on.after,
                    caused_by_item=items_by_index[follow_on.caused_by_index],
                )
                for position, follow_on in enumerate(follow_ons)
            ],
        )
    return batch, []


def _get_own_batch(batch_id: int, user: User, past_verb: str) -> tuple[ChangeBatch | None, list[BatchError]]:
    """
    The batch, locked, when the user planned it and it is still planned. Another user's batch is not found. Marks a
    planned batch past its expiry as expired. Call inside a transaction
    """
    batch = ChangeBatch.objects.select_for_update().filter(pk=batch_id, actor_id=user.pk).first()
    if batch is None:
        return None, [BatchError(None, NON_FIELD, ["Batch not found."])]
    if batch.state == ChangeBatch.State.PLANNED and batch.is_expired():
        batch.state = ChangeBatch.State.EXPIRED
        batch.save(update_fields=("state",))
    if batch.state != ChangeBatch.State.PLANNED:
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
) -> tuple[ChangeBatch | None, list[BatchError]]:
    """
    Apply a planned batch. On any error nothing is written and the batch is marked failed.
    Applied and failed batches both store the provenance of the apply request
    """
    user = typing.cast("User", request.user)
    with transaction.atomic():
        batch, errors = _get_own_batch(batch_id, user, "applied")
        if errors or batch is None:
            return batch, errors
        handler = get_handler(batch.kind)
        provenance = get_request_provenance(request)
        batch.applied_auth_method = provenance.auth_method
        batch.applied_api_token = provenance.api_token
        batch.applied_api_token_name = provenance.api_token.name if provenance.api_token else ""
        batch.applied_ip = provenance.ip
        try:
            # Rolled back on failure, while the failed state below is kept
            with transaction.atomic():
                handler.lock_for_apply(batch)
                handler.apply_items(batch, context, user)
                # Foreign keys are deferred to the commit. Checking them here turns a row that a concurrent
                # transaction deleted into a failed batch instead of an error at commit
                connection.check_constraints()
        except BatchApplyFailedError as error:
            errors = error.errors
        except IntegrityError:
            logger.warning("Change batch %s failed a database constraint", batch.pk, exc_info=True)
            errors = [BatchError(None, NON_FIELD, [CONSTRAINT_FAILED_MESSAGE])]
        except OperationalError:
            # A deadlock or a lock timeout with a concurrent transaction
            logger.warning("Change batch %s failed to apply", batch.pk, exc_info=True)
            errors = [BatchError(None, NON_FIELD, [CONCURRENT_APPLY_MESSAGE])]
        except (DatabaseError, *SNAPSHOT_ERRORS):
            logger.exception("Change batch %s failed to apply because of an unexpected error", batch.pk)
            errors = [BatchError(None, NON_FIELD, [UNEXPECTED_ERROR_MESSAGE])]
        else:
            batch.state = ChangeBatch.State.APPLIED
            batch.applied_at = timezone.now()
            batch.save(update_fields=("state", "applied_at", *APPLY_PROVENANCE_FIELDS))
            return batch, []
        batch.state = ChangeBatch.State.FAILED
        batch.failure = [error.as_dict() for error in errors]
        batch.save(update_fields=("state", "failure", *APPLY_PROVENANCE_FIELDS))
        return batch, errors


def discard_batch(batch_id: int, user: User) -> tuple[ChangeBatch | None, list[BatchError]]:
    with transaction.atomic():
        batch, errors = _get_own_batch(batch_id, user, "discarded")
        if errors or batch is None:
            return batch, errors
        batch.state = ChangeBatch.State.DISCARDED
        batch.save(update_fields=("state",))
        return batch, []
