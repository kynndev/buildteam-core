"""
Comprehensive unit tests for router.py — the smart AI routing module.

Tests cover:
  1. _cache_key        — deterministic hashing, None handling, truncation
  2. _cleanup_cache    — TTL expiration, retention, empty cache
  3. _extract_json_block — code block extraction, edge cases
  4. should_bot_respond — cache hits, API YES/NO, retries, error fallback
  5. analyze_startup_context — JSON parsing, API error fallback
  6. _init_genai — GEMINI_API_KEY configuration
"""

import hashlib
import json
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# sys.path setup — handled by conftest.py
# Third-party stubs (google.generativeai, telegram, etc.) — handled by conftest.py
# ---------------------------------------------------------------------------

# Mock project_config for router import (save/restore to not break other tests)
_saved_pc = sys.modules.get("project_config")
sys.modules["project_config"] = MagicMock(
    PROJECT_DIR="/fake/project",
    GEMINI_API_KEY="fake-gemini-key",
    PROJECT_NAME="TestProject",
)

import router  # noqa: E402  (must come after mocks)

# Restore project_config so other test files get the real module
if _saved_pc is not None:
    sys.modules["project_config"] = _saved_pc
else:
    del sys.modules["project_config"]


# ===========================================================================
# Fixtures
# ===========================================================================

@pytest.fixture(autouse=True)
def _reset_cache():
    """Clear the module-level decision cache before every test."""
    router._decision_cache.clear()
    router._cache_cleanup_counter = 0
    yield
    router._decision_cache.clear()
    router._cache_cleanup_counter = 0


@pytest.fixture
def mock_model():
    """Return a MagicMock that behaves like genai.GenerativeModel."""
    model = MagicMock()
    return model


# ===========================================================================
# 1. _cache_key
# ===========================================================================

class TestCacheKey:
    """Tests for router._cache_key(bot_name, message)."""

    def test_same_inputs_produce_same_hash(self):
        key1 = router._cache_key("Claude", "hello world")
        key2 = router._cache_key("Claude", "hello world")
        assert key1 == key2

    def test_different_bot_names_produce_different_hashes(self):
        key1 = router._cache_key("Claude", "hello")
        key2 = router._cache_key("Gemini", "hello")
        assert key1 != key2

    def test_different_messages_produce_different_hashes(self):
        key1 = router._cache_key("Claude", "hello")
        key2 = router._cache_key("Claude", "goodbye")
        assert key1 != key2

    def test_none_message_uses_empty_string(self):
        """None message must not crash and must hash as empty string."""
        key_none = router._cache_key("Claude", None)
        # Manually compute expected hash: "Claude:" + ""[:500] = "Claude:"
        expected = hashlib.md5("Claude:".encode()).hexdigest()
        assert key_none == expected

    def test_empty_message(self):
        key = router._cache_key("Claude", "")
        expected = hashlib.md5("Claude:".encode()).hexdigest()
        assert key == expected

    def test_long_message_truncated_to_500_chars(self):
        long_msg = "A" * 1000
        key_long = router._cache_key("Claude", long_msg)
        # The hash should use only the first 500 chars of the message
        expected_content = f"Claude:{'A' * 500}"
        expected = hashlib.md5(expected_content.encode()).hexdigest()
        assert key_long == expected

    def test_long_message_truncation_boundary(self):
        """Messages of exactly 500 chars should NOT be truncated."""
        msg_500 = "B" * 500
        key = router._cache_key("Bot", msg_500)
        expected = hashlib.md5(f"Bot:{msg_500}".encode()).hexdigest()
        assert key == expected

    def test_returns_hex_string(self):
        key = router._cache_key("Bot", "msg")
        assert isinstance(key, str)
        # MD5 hex digest is exactly 32 hex characters
        assert len(key) == 32
        assert all(c in "0123456789abcdef" for c in key)


# ===========================================================================
# 2. _cleanup_cache
# ===========================================================================

class TestCleanupCache:
    """Tests for router._cleanup_cache()."""

    def test_removes_expired_entries(self):
        now = time.time()
        router._decision_cache["old"] = {"decision": True, "timestamp": now - 400}
        router._decision_cache["ancient"] = {"decision": False, "timestamp": now - 600}

        router._cleanup_cache()

        assert "old" not in router._decision_cache
        assert "ancient" not in router._decision_cache

    def test_keeps_fresh_entries(self):
        now = time.time()
        router._decision_cache["fresh"] = {"decision": True, "timestamp": now - 100}
        router._decision_cache["just_now"] = {"decision": False, "timestamp": now}

        router._cleanup_cache()

        assert "fresh" in router._decision_cache
        assert "just_now" in router._decision_cache

    def test_mixed_fresh_and_expired(self):
        now = time.time()
        router._decision_cache["expired"] = {"decision": True, "timestamp": now - 301}
        router._decision_cache["fresh"] = {"decision": False, "timestamp": now - 299}

        router._cleanup_cache()

        assert "expired" not in router._decision_cache
        assert "fresh" in router._decision_cache

    def test_empty_cache_no_error(self):
        """Cleanup on an empty cache should not raise."""
        router._decision_cache.clear()
        router._cleanup_cache()  # must not raise
        assert len(router._decision_cache) == 0

    @patch("router.time")
    def test_boundary_exactly_at_ttl(self, mock_time):
        """Entry exactly at TTL boundary (300s old) should NOT be removed
        because the condition is strictly greater-than."""
        frozen_now = 1000000.0
        mock_time.time.return_value = frozen_now

        router._decision_cache["boundary"] = {
            "decision": True,
            "timestamp": frozen_now - 300,
        }

        router._cleanup_cache()

        # now - timestamp == 300, condition is > 300, so it should be kept
        assert "boundary" in router._decision_cache


# ===========================================================================
# 3. _extract_json_block
# ===========================================================================

class TestExtractJsonBlock:
    """Tests for router._extract_json_block(text)."""

    def test_plain_json_no_code_block(self):
        raw = '{"key": "value"}'
        assert router._extract_json_block(raw) == raw

    def test_json_code_block(self):
        raw = '```json\n{"key": "value"}\n```'
        assert router._extract_json_block(raw) == '{"key": "value"}'

    def test_generic_code_block(self):
        raw = '```\n{"key": "value"}\n```'
        assert router._extract_json_block(raw) == '{"key": "value"}'

    def test_json_code_block_with_surrounding_text(self):
        raw = 'Here is the result:\n```json\n{"a": 1}\n```\nDone.'
        assert router._extract_json_block(raw) == '{"a": 1}'

    def test_no_closing_backticks(self):
        """When there is no closing ```, return everything after the opening."""
        raw = '```json\n{"key": "value"}'
        assert router._extract_json_block(raw) == '{"key": "value"}'

    def test_empty_string(self):
        assert router._extract_json_block("") == ""

    def test_json_prefix_preferred_over_generic(self):
        """```json should be matched before ``` when both could match."""
        raw = '```json\n{"first": true}\n```'
        result = router._extract_json_block(raw)
        assert result == '{"first": true}'

    def test_nested_code_blocks_uses_first_closing(self):
        """Only the first closing ``` after the opening is used."""
        raw = '```json\n{"a": 1}\n```\nsome text\n```\nmore\n```'
        result = router._extract_json_block(raw)
        assert result == '{"a": 1}'

    def test_whitespace_is_stripped(self):
        raw = '```json\n   {"key": "value"}   \n```'
        assert router._extract_json_block(raw) == '{"key": "value"}'

    def test_multiline_json_in_code_block(self):
        inner = '{\n  "summary": "test",\n  "next_speaker": "Claude"\n}'
        raw = f"```json\n{inner}\n```"
        result = router._extract_json_block(raw)
        assert json.loads(result) == {"summary": "test", "next_speaker": "Claude"}

    def test_plain_text_without_backticks(self):
        raw = "Just some plain text"
        assert router._extract_json_block(raw) == raw


# ===========================================================================
# 4. should_bot_respond
# ===========================================================================

class TestShouldBotRespond:
    """Tests for router.should_bot_respond(bot_name, username, message, history_text)."""

    @patch.object(router, "_init_genai")
    def test_cache_hit_returns_cached_value_no_api_call(self, mock_init):
        """When cache has a fresh entry, return it without calling the API."""
        cache_k = router._cache_key("Claude", "test message")
        router._decision_cache[cache_k] = {
            "decision": True,
            "timestamp": time.time(),
        }

        result = router.should_bot_respond("Claude", "user", "test message", "history")

        assert result is True
        mock_init.assert_not_called()

    @patch.object(router, "_init_genai")
    def test_cache_hit_false(self, mock_init):
        """Cached False is returned correctly."""
        cache_k = router._cache_key("Gemini", "hello")
        router._decision_cache[cache_k] = {
            "decision": False,
            "timestamp": time.time(),
        }

        result = router.should_bot_respond("Gemini", "user", "hello", "history")

        assert result is False
        mock_init.assert_not_called()

    @patch.object(router, "_init_genai")
    def test_expired_cache_triggers_api_call(self, mock_init):
        """When cache entry is expired, a fresh API call should be made."""
        cache_k = router._cache_key("Claude", "msg")
        router._decision_cache[cache_k] = {
            "decision": True,
            "timestamp": time.time() - 400,  # expired
        }

        mock_response = MagicMock()
        mock_response.text = "YES"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        result = router.should_bot_respond("Claude", "user", "msg", "history")

        assert result is True
        mock_model.generate_content.assert_called_once()

    @patch.object(router, "_init_genai")
    def test_api_returns_yes(self, mock_init):
        mock_response = MagicMock()
        mock_response.text = "YES"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        result = router.should_bot_respond("Claude", "user", "code this", "history")

        assert result is True
        # Verify it was cached
        cache_k = router._cache_key("Claude", "code this")
        assert cache_k in router._decision_cache
        assert router._decision_cache[cache_k]["decision"] is True

    @patch.object(router, "_init_genai")
    def test_api_returns_no(self, mock_init):
        mock_response = MagicMock()
        mock_response.text = "NO"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        result = router.should_bot_respond("Claude", "user", "fyi update", "history")

        assert result is False
        cache_k = router._cache_key("Claude", "fyi update")
        assert cache_k in router._decision_cache
        assert router._decision_cache[cache_k]["decision"] is False

    @patch.object(router, "_init_genai")
    def test_api_returns_yes_with_explanation(self, mock_init):
        """Response like 'YES - because the user asked directly' should still be True."""
        mock_response = MagicMock()
        mock_response.text = "YES - because the user asked directly"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        result = router.should_bot_respond("Claude", "user", "Claude do X", "history")

        assert result is True

    @patch.object(router, "_init_genai")
    def test_api_returns_lowercase_yes(self, mock_init):
        """Response is uppercased before checking, so 'yes' works."""
        mock_response = MagicMock()
        mock_response.text = "yes"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        result = router.should_bot_respond("Claude", "user", "msg", "history")

        assert result is True

    @patch("time.sleep")
    @patch.object(router, "_init_genai")
    def test_retries_on_429_error(self, mock_init, mock_sleep):
        """429 rate-limit errors should trigger retries with backoff."""
        mock_model = MagicMock()
        mock_response_ok = MagicMock()
        mock_response_ok.text = "YES"
        mock_model.generate_content.side_effect = [
            Exception("429 Resource exhausted"),
            mock_response_ok,
        ]
        mock_init.return_value = mock_model

        result = router.should_bot_respond("Claude", "user", "msg", "history")

        assert result is True
        assert mock_model.generate_content.call_count == 2
        mock_sleep.assert_called_once_with(10)  # 10 * attempt(1)

    @patch("time.sleep")
    @patch.object(router, "_init_genai")
    def test_retries_on_503_error(self, mock_init, mock_sleep):
        """503 errors should also trigger retries."""
        mock_model = MagicMock()
        mock_response_ok = MagicMock()
        mock_response_ok.text = "NO"
        mock_model.generate_content.side_effect = [
            Exception("503 Service Unavailable"),
            mock_response_ok,
        ]
        mock_init.return_value = mock_model

        result = router.should_bot_respond("Claude", "user", "msg", "history")

        assert result is False
        assert mock_model.generate_content.call_count == 2

    @patch("time.sleep")
    @patch.object(router, "_init_genai")
    def test_all_retries_fail_returns_false(self, mock_init, mock_sleep):
        """If all 3 attempts fail with retryable errors, return False."""
        mock_model = MagicMock()
        mock_model.generate_content.side_effect = Exception("429 Rate limited")
        mock_init.return_value = mock_model

        result = router.should_bot_respond("Claude", "user", "msg", "history")

        assert result is False
        assert mock_model.generate_content.call_count == 3

    @patch("time.sleep")
    @patch.object(router, "_init_genai")
    def test_non_retryable_error_fails_immediately(self, mock_init, mock_sleep):
        """Non-retryable errors (not 429/503) should not retry."""
        mock_model = MagicMock()
        mock_model.generate_content.side_effect = Exception("Invalid API key")
        mock_init.return_value = mock_model

        result = router.should_bot_respond("Claude", "user", "msg", "history")

        assert result is False
        assert mock_model.generate_content.call_count == 1
        mock_sleep.assert_not_called()

    @patch.object(router, "_init_genai")
    def test_model_init_fails_returns_false(self, mock_init):
        """If _init_genai returns None, should return False without API call."""
        mock_init.return_value = None

        result = router.should_bot_respond("Claude", "user", "msg", "history")

        assert result is False

    @patch.object(router, "_init_genai")
    def test_long_history_truncated(self, mock_init):
        """history_text longer than 6000 chars should be truncated to last 6000."""
        mock_response = MagicMock()
        mock_response.text = "NO"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        long_history = "x" * 10000
        router.should_bot_respond("Claude", "user", "msg", long_history)

        call_args = mock_model.generate_content.call_args[0][0]
        # The prompt should contain the last 6000 chars of history
        assert "x" * 6000 in call_args
        # But not the full 10000
        assert "x" * 10000 not in call_args

    @patch.object(router, "_init_genai")
    def test_long_message_truncated_to_4000(self, mock_init):
        """Messages longer than 4000 chars should be truncated to last 4000."""
        mock_response = MagicMock()
        mock_response.text = "YES"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        long_msg = "m" * 5000
        router.should_bot_respond("Claude", "user", long_msg, "history")

        call_args = mock_model.generate_content.call_args[0][0]
        # The prompt should contain the last 4000 chars of the message
        assert "m" * 4000 in call_args

    @patch.object(router, "_init_genai")
    def test_periodic_cache_cleanup_triggered(self, mock_init):
        """After 10 cache misses, _cleanup_cache should be invoked."""
        mock_response = MagicMock()
        mock_response.text = "NO"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        # Add an expired entry that should be cleaned up
        router._decision_cache["expired_entry"] = {
            "decision": True,
            "timestamp": time.time() - 400,
        }

        # Make 10 calls with unique messages to trigger cleanup
        for i in range(10):
            router.should_bot_respond("Claude", "user", f"unique_msg_{i}", "hist")

        # After 10 calls, the expired entry should have been cleaned
        assert "expired_entry" not in router._decision_cache


# ===========================================================================
# 5. analyze_startup_context
# ===========================================================================

class TestAnalyzeStartupContext:
    """Tests for router.analyze_startup_context(history_text, current_bot_name)."""

    @patch.object(router, "_init_genai")
    def test_returns_parsed_json(self, mock_init):
        response_json = {
            "summary": "Claude finished task 14.4",
            "next_speaker": "Gemini",
            "reason": "Needs QA review",
        }
        mock_response = MagicMock()
        mock_response.text = json.dumps(response_json)
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        result = router.analyze_startup_context("some history", "Claude")

        assert result == response_json
        assert result["next_speaker"] == "Gemini"

    @patch.object(router, "_init_genai")
    def test_json_in_code_block_extracted(self, mock_init):
        response_json = {
            "summary": "Waiting for founder",
            "next_speaker": "None",
            "reason": "Founder must decide",
        }
        mock_response = MagicMock()
        mock_response.text = f"```json\n{json.dumps(response_json)}\n```"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        result = router.analyze_startup_context("history", "Gemini")

        assert result == response_json

    @patch.object(router, "_init_genai")
    def test_api_error_returns_fallback(self, mock_init):
        mock_model = MagicMock()
        mock_model.generate_content.side_effect = Exception("API failure")
        mock_init.return_value = mock_model

        result = router.analyze_startup_context("history", "Claude")

        assert result["next_speaker"] == "None"
        assert "summary" in result
        assert "reason" in result

    @patch.object(router, "_init_genai")
    def test_model_init_fails_returns_fallback(self, mock_init):
        mock_init.return_value = None

        result = router.analyze_startup_context("history", "Claude")

        assert result == {"summary": "Lỗi API", "next_speaker": "None", "reason": ""}

    @patch.object(router, "_init_genai")
    def test_invalid_json_response_returns_error_fallback(self, mock_init):
        mock_response = MagicMock()
        mock_response.text = "This is not valid JSON at all"
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        result = router.analyze_startup_context("history", "Claude")

        assert result["next_speaker"] == "None"
        assert "reason" in result

    @patch.object(router, "_init_genai")
    def test_prompt_contains_bot_name_and_history(self, mock_init):
        mock_response = MagicMock()
        mock_response.text = '{"summary":"s","next_speaker":"None","reason":"r"}'
        mock_model = MagicMock()
        mock_model.generate_content.return_value = mock_response
        mock_init.return_value = mock_model

        router.analyze_startup_context("my chat history", "Claude")

        prompt = mock_model.generate_content.call_args[0][0]
        assert "Claude" in prompt
        assert "my chat history" in prompt




# ===========================================================================
# 7. _init_genai (bonus coverage)
# ===========================================================================

class TestInitGenai:
    """Tests for router._init_genai() — GEMINI_API_KEY configuration."""

    def test_successful_init(self):
        with patch.object(router, "GEMINI_API_KEY", "fake-api-key-123"), \
             patch.object(router.genai, "configure") as mock_configure, \
             patch.object(router.genai, "GenerativeModel") as mock_gm:
            mock_gm.return_value = MagicMock()

            model = router._init_genai()

            mock_configure.assert_called_once_with(api_key="fake-api-key-123")
            mock_gm.assert_called_once_with("gemini-2.5-flash")
            assert model is not None

    def test_empty_key_returns_none(self):
        with patch.object(router, "GEMINI_API_KEY", ""):
            model = router._init_genai()

            assert model is None

    def test_genai_configure_error_returns_none(self):
        with patch.object(router, "GEMINI_API_KEY", "some-key"), \
             patch.object(router.genai, "configure", side_effect=Exception("Bad config")):
            model = router._init_genai()

            assert model is None


