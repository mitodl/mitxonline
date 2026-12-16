"""Tests for hubspot_sync.rate_limiter"""

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.test import override_settings

from hubspot_sync.rate_limiter import (
    _RATE_LIMIT_LUA,
    HubSpotRateLimiter,
)


class TestHubSpotRateLimiter:
    def setup_method(self):
        self.rate_limiter = HubSpotRateLimiter()

    def _mock_redis(self, mocker, wait_ms_bytes=b"0.0"):
        mock_redis = mocker.Mock()
        mock_script = mocker.Mock(return_value=wait_ms_bytes)
        mock_redis.register_script.return_value = mock_script
        mocker.patch.object(self.rate_limiter, "_get_redis", return_value=mock_redis)
        return mock_redis, mock_script

    @override_settings(HUBSPOT_TASK_DELAY=100)
    def test_init_with_custom_delay(self):
        limiter = HubSpotRateLimiter()
        assert limiter.min_delay_ms == 100

    def test_init_sets_correct_defaults(self):
        assert self.rate_limiter.min_delay_ms == 60

    @patch("hubspot_sync.rate_limiter.time.sleep")
    def test_no_sleep_when_redis_returns_zero(self, mock_sleep, mocker):
        self._mock_redis(mocker, b"0.0")
        self.rate_limiter.wait_for_rate_limit()
        mock_sleep.assert_not_called()

    @patch("hubspot_sync.rate_limiter.time.sleep")
    def test_sleeps_when_redis_returns_wait_time(self, mock_sleep, mocker):
        self._mock_redis(mocker, b"500.0")
        self.rate_limiter.wait_for_rate_limit()
        mock_sleep.assert_called_once()
        assert abs(mock_sleep.call_args[0][0] - 0.5) < 0.1

    def test_uses_correct_lua_script(self, mocker):
        mock_redis, _ = self._mock_redis(mocker)
        self.rate_limiter.wait_for_rate_limit()
        mock_redis.register_script.assert_called_once_with(_RATE_LIMIT_LUA)

    def test_script_receives_correct_keys_and_args(self, mocker):
        _, mock_script = self._mock_redis(mocker)
        self.rate_limiter.wait_for_rate_limit()
        call_kwargs = mock_script.call_args[1]
        assert call_kwargs["keys"] == ["hubspot:rate_limit"]
        args = call_kwargs["args"]
        assert args[1] == "1.0"  # window_size_seconds
        assert args[2] == "19"  # max_requests_per_second

    @pytest.mark.parametrize("wait_ms_bytes", [b"0.0", b"100.0", b"999.9"])
    @patch("hubspot_sync.rate_limiter.time.sleep")
    def test_parses_bytes_return_value(self, mock_sleep, wait_ms_bytes, mocker):
        self._mock_redis(mocker, wait_ms_bytes)
        self.rate_limiter.wait_for_rate_limit()
        expected_wait_s = float(wait_ms_bytes) / 1000
        if expected_wait_s > 0:
            assert mock_sleep.called
            assert abs(mock_sleep.call_args[0][0] - expected_wait_s) < 0.1
        else:
            mock_sleep.assert_not_called()

    @patch("hubspot_sync.rate_limiter.log.debug")
    def test_logs_sleep_time_when_rate_limited(self, mock_log, mocker):
        self._mock_redis(mocker, b"200.0")
        self.rate_limiter.wait_for_rate_limit()
        mock_log.assert_called_once()
        assert "Rate limiting: sleeping for" in mock_log.call_args[0][0]

    def test_throttles_in_redis(self, mocker):
        """The Lua script spaces calls out, and caps how many fit in a window"""
        mock_time = mocker.patch("hubspot_sync.rate_limiter.time.time")
        mocker.patch("hubspot_sync.rate_limiter.random.uniform", return_value=0)
        mock_sleep = mocker.patch("hubspot_sync.rate_limiter.time.sleep")
        self.rate_limiter.min_delay_ms = 100
        self.rate_limiter._max_requests_per_second = 3  # noqa: SLF001
        self.rate_limiter._redis_key = f"test-rate-limit-{uuid4()}"  # noqa: SLF001

        def sleeps(now, calls):
            mock_time.return_value = now
            mock_sleep.reset_mock()
            for _ in range(calls):
                self.rate_limiter.wait_for_rate_limit()
            return [call.args[0] for call in mock_sleep.call_args_list]

        # The first call doesn't sleep. The last two are over the cap of three, and
        # are still spaced from each other.
        assert sleeps(1000.0, 5) == pytest.approx([0.1, 0.2, 1.0, 1.1])
        # Earlier calls stop counting once their window has passed.
        assert sleeps(1010.0, 4) == pytest.approx([0.1, 0.2, 1.0])
        # A call already far enough after the last one doesn't sleep, and the next
        # one is spaced from it.
        assert sleeps(1020.0, 1) == []
        assert sleeps(1020.5, 2) == pytest.approx([0.1])
