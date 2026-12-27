import socket
import time

import pytest
from django.conf import settings
from django.test import SimpleTestCase
from django_redis.cache import RedisCache
from redis.exceptions import TimeoutError as RedisTimeoutError


class TestCacheTimeouts(SimpleTestCase):
    def test_default_cache_has_socket_timeouts(self):
        options = settings.CACHES["default"]["OPTIONS"]
        assert 0 < options["SOCKET_CONNECT_TIMEOUT"] <= 5
        assert 0 < options["SOCKET_TIMEOUT"] <= 5

    def test_hanging_redis_fails_the_call_within_the_timeout(self):
        # A listening socket that never answers: the connection opens, every command waits for a reply
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        try:
            host, port = server.getsockname()
            params = {
                **settings.CACHES["default"],
                "OPTIONS": {**settings.CACHES["default"]["OPTIONS"], "SOCKET_TIMEOUT": 0.5},
            }
            cache = RedisCache(f"redis://{host}:{port}/0", params)
            started = time.monotonic()
            with pytest.raises(RedisTimeoutError):
                cache.get("key")
            assert time.monotonic() - started < 3
        finally:
            server.close()
