"""
Bulk changes to contracts, for users who can manage contracts.
"""

import typing

from apps.api_token.scopes import ApiTokenScope
from apps.track.models import MANAGE_CONTRACTS_PERM, ChangeBatch, Contract
from apps.track.permissions import CONTRACT_PERMISSION_MESSAGE
from apps.track.serializers import ContractBatchCreateSerializer, ContractBatchUpdateSerializer

from .archivable import ArchivableChangeHandler
from .base import register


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
    # Archiving a contract leaves its tasks as they are, and moving a contract to an archived project is allowed
    reject_move_to_archived_parent = False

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


contract_handler = register(ContractChangeHandler())
