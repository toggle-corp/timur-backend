import typing

import pytest
from django.contrib import admin
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.urls import reverse
from djangoql.admin import DjangoQLSearchMixin as BaseDjangoQLSearchMixin

from apps.api_token.factories import ApiTokenFactory
from apps.api_token.models import ApiToken
from apps.common.admin import AdminDjangoQLSchema
from apps.standup.factories import QuoteFactory
from apps.user.factories import UserFactory, group_member
from apps.user.groups import PROJECT_MANAGER, QUOTE_MANAGER
from apps.user.models import User
from main.tests import TestCase

DJANGOQL_ADMINS = [
    model_admin for model_admin in admin.site._registry.values() if isinstance(model_admin, BaseDjangoQLSearchMixin)
]

# Models no admin search reaches: they hold secrets, superuser-only data or copies of other models' data
HIDDEN_MODELS = {
    "api_token.apitoken",
    "socialaccount.socialaccount",
    "socialaccount.socialtoken",
    "socialaccount.socialapp",
    "account.emailaddress",
    "account.emailconfirmation",
    "admin.logentry",
    "reversion.revision",
    "reversion.version",
}


@pytest.mark.parametrize("model_admin", DJANGOQL_ADMINS, ids=lambda model_admin: type(model_admin).__name__)
def test_admin_search_schema_leaves_out_secrets(model_admin):
    schema = model_admin.djangoql_schema(model_admin.model)

    assert isinstance(schema, AdminDjangoQLSchema)
    reachable = set(schema.models)
    if model_admin.model is ApiToken:
        reachable.discard("api_token.apitoken")
        assert "hash" not in schema.models["api_token.apitoken"]
    assert not reachable & HIDDEN_MODELS
    if "user.user" in schema.models:
        assert not {"password", *User.PRIVATE_FIELDS} & schema.models["user.user"].keys()


class TestAdminSearchOfApiTokens(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.owner = UserFactory.create()
        cls.token = ApiTokenFactory.create(user=cls.owner)
        QuoteFactory.create(created_by=cls.owner, modified_by=cls.owner)

    def search(self, url_name: str, query: str) -> tuple[int, list[str]]:
        response = self.client.get(reverse(url_name), {"q": query, "q-l": "on"})
        assert response.status_code == 200
        return response.context["cl"].result_count, [str(message) for message in get_messages(response.wsgi_request)]

    def test_quote_manager_cannot_search_quotes_by_creator_token(self):
        self.client.force_login(group_member(QUOTE_MANAGER))

        count, messages = self.search("admin:standup_quote_changelist", f'created_by.api_tokens.hash = "{self.token.hash}"')

        assert count == 0
        assert any("Unknown field: api_tokens" in message for message in messages)

    def test_project_manager_cannot_search_users_by_token(self):
        self.client.force_login(group_member(PROJECT_MANAGER))

        count, messages = self.search("admin:user_user_changelist", f'api_tokens.prefix = "{self.token.prefix}"')

        assert count == 0
        assert any("Unknown field: api_tokens" in message for message in messages)

    def test_project_manager_cannot_search_users_by_admin_log(self):
        superuser = UserFactory.create(is_staff=True, is_superuser=True)
        LogEntry.objects.create(
            user=superuser,
            content_type=ContentType.objects.get_for_model(ApiToken),
            object_id=str(self.token.pk),
            object_repr=f"{self.token.name} ({self.token.prefix})",
            action_flag=ADDITION,
        )
        self.client.force_login(group_member(PROJECT_MANAGER))

        for field, query in (
            ("logentry", f'logentry.object_repr ~ "{self.token.prefix}"'),
            ("emailaddress", 'emailaddress.emailconfirmation.key ~ ""'),
        ):
            count, messages = self.search("admin:user_user_changelist", query)

            assert count == 0
            assert any(f"Unknown field: {field}" in message for message in messages), messages

    def test_superuser_cannot_search_tokens_by_hash(self):
        self.client.force_login(UserFactory.create(is_staff=True, is_superuser=True))

        count, messages = self.search("admin:api_token_apitoken_changelist", f'hash = "{self.token.hash}"')

        assert count == 0
        assert any("Unknown field: hash" in message for message in messages)
        count, _ = self.search("admin:api_token_apitoken_changelist", f'prefix = "{self.token.prefix}"')
        assert count == 1
