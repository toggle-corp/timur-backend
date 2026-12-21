"""
Bulk changes to contracts, for users who can manage contracts.
"""

import typing

from django.db import models

from apps.api_token.scopes import ApiTokenScope
from apps.track.models import MANAGE_CONTRACTS_PERM, ChangeBatch, Contract, TimeEntry
from apps.track.permissions import CONTRACT_PERMISSION_MESSAGE
from apps.track.serializers import ContractBatchCreateSerializer, ContractBatchUpdateSerializer

from .archivable import ArchivableChangeHandler
from .base import register
from .dependents import Dependents, merge_dependents


class ContractChangeHandler(ArchivableChangeHandler):
    kind = ChangeBatch.Kind.CONTRACT
    model = Contract
    label = "contract"
    permission = MANAGE_CONTRACTS_PERM
    permission_message = CONTRACT_PERMISSION_MESSAGE
    write_scope = ApiTokenScope.CONTRACT_WRITE
    create_serializer_class = ContractBatchCreateSerializer
    update_serializer_class = ContractBatchUpdateSerializer
    input_fields = {
        "name": "name",
        "project": "project",
        "description": "description",
        "totalEstimatedHours": "total_estimated_hours",
        "clientId": "client_id",
    }
    # The serializer checks these, and the batch sets the users on apply
    clean_exclude = ("project", "client_id", "created_by", "modified_by")
    client_id_used_message = "A contract with this client id already exists."
    parent_field = "project"
    parent_label = "project"

    @typing.override
    def snapshot(self, instance: Contract) -> dict:
        return {
            "name": instance.name,
            "project": str(instance.project_id),
            "description": instance.description,
            "totalEstimatedHours": instance.total_estimated_hours,
            "isArchived": instance.is_archived,
            "clientId": instance.client_id,
        }

    @typing.override
    def dependents(self, target_ids: list[int]) -> dict[int, list[Dependents]]:
        """
        The referencing rows, and the time entries of the contract's tasks
        """
        time_entry_counts = (
            TimeEntry.objects.filter(task__contract__in=target_ids)
            .order_by()
            .values("task__contract")
            .annotate(count=models.Count("pk"))
            .values_list("task__contract", "count")
        )
        return merge_dependents(
            super().dependents(target_ids),
            {contract_id: [Dependents(TimeEntry, count)] for contract_id, count in time_entry_counts},
        )


contract_handler = register(ContractChangeHandler())
