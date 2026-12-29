import threading
import typing
from datetime import datetime
from enum import Enum

from django.conf import settings
from django.db import connection, models, transaction
from django.test import Client, override_settings
from django.test import TestCase as BaseTestCase
from django.test import TransactionTestCase as BaseTransactionTestCase

TEST_CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": settings.TEST_DJANGO_CACHE_REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
        },
        "KEY_PREFIX": "test_dj_cache-",
    },
    "local-memory": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
    },
}

FILE_SYSTEM_TEST_STORAGES_CONFIGS = dict(
    DJANGO_USE_S3=False,
    STORAGES={
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    },
)

S3_TEST_STORAGES_CONFIGS = dict(
    DJANGO_USE_S3=True,
    AWS_S3_BUCKET_STATIC="qb-static",
    AWS_S3_BUCKET_MEDIA="qb-media",
    AWS_S3_ACCESS_KEY_ID="FAKE-ACCESS-KEY",
    AWS_S3_SECRET_ACCESS_KEY="FAKE-SECRET-KEY",
    AWS_S3_ENDPOINT_URL="https://fake.s3.endpoint",
    STORAGES={
        # Need to manually override here as this is auto selected on startup
        "default": {
            "BACKEND": "main.storages.S3MediaStorage",
        },
        "staticfiles": {
            "BACKEND": "main.storages.S3StaticStorage",
        },
    },
)


TEST_SETTINGS = dict(
    DEBUG=True,
    EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend",
    MEDIA_ROOT="rest-media-temp",
    STORAGES=FILE_SYSTEM_TEST_STORAGES_CONFIGS["STORAGES"],
    CACHES=TEST_CACHES,
    CELERY_TASK_ALWAYS_EAGER=True,
)


class TestCaseMixin:
    client: Client

    def setUp(self):
        from django.core.cache import cache

        # Clear all test cache
        cache.clear()
        super().setUp()  # type: ignore[reportAttributeAccessIssue]

    def force_login(self, user):
        self.client.force_login(user)

    def logout(self):
        self.client.logout()

    def query_check(
        self,
        query: str,
        assert_errors: bool = False,
        variables: dict | None = None,
        files: dict | None = None,
        **kwargs,
    ) -> dict:
        import json

        if files:
            # Request type: form data
            response = self.client.post(
                "/graphql/",
                data={
                    "operations": json.dumps(
                        {
                            "query": query,
                            "variables": variables,
                        },
                    ),
                    **files,
                    "map": json.dumps(kwargs.pop("map")),
                },
                **kwargs,
            )
        else:
            # Request type: json
            response = self.client.post(
                "/graphql/",
                data={
                    "query": query,
                    "variables": variables,
                },
                content_type="application/json",
                **kwargs,
            )
        if assert_errors:
            self.assertResponseHasErrors(response)
        else:
            self.assertResponseNoErrors(response)
        return response.json()

    def assertResponseNoErrors(self, resp, msg=None):
        """
        Assert that the call went through correctly. 200 means the syntax is ok,
        if there are no `errors`,
        the call was fine.
        :resp HttpResponse: Response
        """
        content = resp.json()
        assert resp.status_code == 200, msg or content
        assert "errors" not in content, msg or content

    def assertResponseHasErrors(self, resp, msg=None):
        """
        Assert that the call was failing. Take care: Even with errors,
        GraphQL returns status 200!
        :resp HttpResponse: Response
        """
        content = resp.json()
        assert "errors" in content, msg or content

    def genum(self, _enum: models.TextChoices | models.IntegerChoices | Enum) -> str | None:
        """
        Return appropriate enum value.
        """
        if _enum:
            return _enum.name
        return None

    def gdatetime(self, _datetime: datetime | None):
        if _datetime:
            return _datetime.isoformat()
        return None

    def gID(self, pk):
        if pk:
            return str(pk)
        return None

    def get_media_url(self, path):
        return f"http://testserver/media/{path}"

    def _dict_with_keys(
        self,
        data: dict,
        include_keys=None,
        ignore_keys=None,
    ):
        # TODO: Use self.assertDictEqual instead?
        if all([ignore_keys, include_keys]):
            raise Exception("Please use one of the options among include_keys, ignore_keys")
        return {
            key: value
            for key, value in data.items()
            if ((ignore_keys is not None and key not in ignore_keys) or (include_keys is not None and key in include_keys))
        }

    def assertListDictEqual(
        self,
        left,
        right,
        messages=None,
        ignore_keys: list[str] | None = None,
        include_keys: list[str] | None = None,
    ):
        _left = [self._dict_with_keys(item, ignore_keys=ignore_keys, include_keys=include_keys) for item in left]
        _right = [self._dict_with_keys(item, ignore_keys=ignore_keys, include_keys=include_keys) for item in right]
        if messages:
            assert _left == _right, messages
        else:
            assert _left == _right

    def no_op(*args, **_): ...


@override_settings(**TEST_SETTINGS)
class TestCase(TestCaseMixin, BaseTestCase):
    pass


@override_settings(**TEST_SETTINGS)
class TransactionTestCase(TestCaseMixin, BaseTransactionTestCase):
    """
    Each test commits its writes, so other threads and connections see them. The tables are emptied after each test
    """

    # Long enough for the request under test to read the row and reach its write while another thread holds the lock
    LOCK_HOLD_SECONDS = 1.5

    def hold_row_lock(self, instance: models.Model, change: typing.Callable[[typing.Any], typing.Any]):
        """
        In another thread and transaction: locks the row of `instance`, runs `change` on it and commits
        `LOCK_HOLD_SECONDS` later. Returns once `change` ran; the test waits for the thread at cleanup
        """
        locked = threading.Event()
        errors = []

        def run():
            try:
                with transaction.atomic():
                    row = type(instance)._base_manager.select_for_update().get(pk=instance.pk)
                    change(row)
                    locked.set()
                    threading.Event().wait(self.LOCK_HOLD_SECONDS)
            except Exception as e:
                errors.append(e)
                locked.set()
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 30)
        assert locked.wait(timeout=30)
        assert not errors, errors
        return thread


class FakeTest(TestCase):
    """
    This test is for running migrations only
    docker compose exec web ./manage.py test --keepdb -v 2 main.tests.FakeTest
    """

    def test_fake(self):
        pass
