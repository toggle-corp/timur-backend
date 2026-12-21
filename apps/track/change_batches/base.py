"""
Bulk changes through change batches.

A batch is planned first: every item is validated, and the batch stores each target's values before and after the
change. Applying the batch validates again, checks that no target changed since planning, and writes every change
in one transaction. A batch holds changes to one kind of record, and a `ChangeHandler` holds the rules of each kind.
"""

import dataclasses
import logging
import typing

from django.core.exceptions import NON_FIELD_ERRORS
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, OperationalError, models, transaction
from django.http import HttpRequest
from django.utils import timezone
from rest_framework import serializers

from apps.api_token.auth import get_client_ip, get_request_api_token
from apps.api_token.models import ApiToken
from apps.api_token.scopes import ApiTokenScope
from apps.track.models import ChangeBatch, ChangeBatchItem
from apps.user.models import User
from utils.common import to_camel_case

from .dependents import Dependents, count_dependents

logger = logging.getLogger(__name__)

Action = ChangeBatchItem.Action
Kind = ChangeBatch.Kind

NON_FIELD = "nonFieldErrors"
CONCURRENT_APPLY_MESSAGE = "The batch could not be applied because of a concurrent change. Plan a new batch."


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


@dataclasses.dataclass
class BuiltItem:
    input: ItemInput
    instance: models.Model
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


def in_bulk_by_pk(queryset: models.QuerySet, ids: list[int]) -> dict[int, typing.Any]:
    """
    Like `in_bulk`, with the rows read in id order. With `select_for_update`, applies that lock some of the same rows
    lock them in the same order, so they wait for each other instead of deadlocking
    """
    return {instance.pk: instance for instance in queryset.filter(pk__in=ids).order_by("pk")}


def _parse_target_id(value) -> int | None:
    try:
        target_id = int(value)
    except (TypeError, ValueError):
        return None
    return target_id if target_id > 0 else None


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

    def has_permission(self, user: User) -> bool:
        return user.is_superuser or user.has_perm(self.permission)

    # Values
    def snapshot(self, instance) -> dict:
        """
        Values of a target as stored in the batch audit. Keys and enum names match the GraphQL API
        """
        raise NotImplementedError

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
        instance.save()

    def delete(self, instance):
        instance.delete()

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

    def validate(
        self,
        serializer: serializers.Serializer,
        index: int,
        instance,
    ) -> tuple[typing.Any, list[BatchError]]:
        """
        Run the serializer, then the model clean, and return the target with the changes set, unsaved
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

    def build_items(
        self,
        inputs: list[ItemInput],
        instances: dict[int, typing.Any],
        context: dict,
    ) -> tuple[list[BuiltItem], list[BatchError]]:
        """
        Validate every item. `instances` holds the targets of the items that change existing records, by id
        """
        errors: list[BatchError] = []
        built: list[BuiltItem] = []

        create_client_ids = {item.data.get("client_id") for item in inputs if item.action == Action.CREATE}
        used_client_ids = self.used_client_id_keys({client_id for client_id in create_client_ids if client_id})
        seen_target_ids: set[int] = set()
        dependents = self.dependents(
            [item.target_id for item in inputs if item.action == Action.DELETE and item.target_id in instances],
        )

        for item in inputs:
            if item.action == Action.CREATE:
                serializer = self.create_serializer_class(data=item.data, context=context)
                instance, item_errors = self.validate(serializer, item.index, None)
                if instance is not None:
                    key = self.client_id_key(instance)
                    if key in used_client_ids:
                        item_errors.append(BatchError(item.index, "clientId", [self.client_id_used_message]))
                    used_client_ids.add(key)
                    if not item_errors:
                        item_errors = self.check(item, instance, None)
                errors.extend(item_errors)
                if instance is not None and not item_errors:
                    built.append(BuiltItem(input=item, instance=instance, before=None, after=self.snapshot(instance)))
                continue

            assert item.target_id is not None
            instance = instances.get(item.target_id)
            if instance is None:
                errors.append(BatchError(item.index, "id", [self.not_found_message]))
                continue
            if item.target_id in seen_target_ids:
                errors.append(
                    BatchError(item.index, "id", [f"The {self.label} is already changed by another item of this batch."]),
                )
                continue
            seen_target_ids.add(item.target_id)
            before = self.snapshot(instance)

            if item.action == Action.DELETE:
                if item.target_id in dependents:
                    errors.append(
                        BatchError(item.index, "id", [self.delete_blocked_message(dependents[item.target_id])]),
                    )
                    continue
                built.append(BuiltItem(input=item, instance=instance, before=before, after=None))
                continue

            changed, item_errors = self.change(item, instance, before, context)
            errors.extend(item_errors)
            if changed is not None and not item_errors:
                built.append(BuiltItem(input=item, instance=changed, before=before, after=self.snapshot(changed)))
        return built, errors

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
            target_id = _parse_target_id(data.pop("id", None))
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
            changed = [key for key in self.input_fields if item.after[key] != item.before[key]]
            return ItemInput(
                index=item.index,
                action=item.action,
                target_id=item.target_id,
                data=self.snapshot_to_input(item.after, changed),
            )
        return ItemInput(index=item.index, action=item.action, target_id=item.target_id)

    def load_inputs(self, inputs: list[ItemInput], lock: bool = False) -> dict[int, typing.Any]:
        return self.load([item.target_id for item in inputs if item.target_id is not None], lock=lock)

    def write(self, built: list[BuiltItem], items: list[ChangeBatchItem], actor: User):
        """
        Save the changes. Raises BatchApplyFailedError when a create breaks a database constraint
        """
        items_by_index = {item.index: item for item in items}
        for built_item in built:
            action = built_item.input.action
            if action == Action.DELETE:
                self.delete(built_item.instance)
                continue
            if action == Action.CREATE and self.client_id_unique_in_db:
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

    def apply_items(self, batch: ChangeBatch, context: dict, actor: User):
        """
        Write the batch's changes. Raises BatchApplyFailedError when a target changed since planning or an item fails
        """
        items = list(batch.items.order_by("index"))
        inputs = [self.stored_input(item) for item in items]
        instances = self.load_inputs(inputs, lock=True)

        errors: list[BatchError] = []
        for item in items:
            if item.action == Action.CREATE:
                continue
            assert item.target_id is not None
            instance = instances.get(item.target_id)
            if instance is None:
                errors.append(BatchError(item.index, "id", [f"The {self.label} was deleted after the batch was planned."]))
            elif self.snapshot(instance) != item.before:
                errors.append(BatchError(item.index, "id", [f"The {self.label} changed after the batch was planned."]))
        if errors:
            raise BatchApplyFailedError(errors)

        built, errors = self.build_items(inputs, instances, context)
        if errors:
            raise BatchApplyFailedError(errors)
        self.write(built, items, actor)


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
    Validate the items and store a planned batch. Nothing is stored when any item fails
    """
    reason = reason.strip()
    client_label = (client_label or "").strip()
    errors: list[BatchError] = []
    if not reason:
        errors.append(BatchError(None, "reason", ["Reason is required."]))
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
        ChangeBatchItem.objects.bulk_create(
            [
                ChangeBatchItem(
                    batch=batch,
                    index=item.input.index,
                    action=item.input.action,
                    target_id=item.input.target_id,
                    user_id=handler.item_user_id(item.instance),
                    before=item.before,
                    after=item.after,
                )
                for item in built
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
        except BatchApplyFailedError as error:
            errors = error.errors
        except OperationalError:
            # A deadlock or a lock timeout with a concurrent transaction
            logger.warning("Change batch %s failed to apply", batch.pk, exc_info=True)
            errors = [BatchError(None, NON_FIELD, [CONCURRENT_APPLY_MESSAGE])]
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
