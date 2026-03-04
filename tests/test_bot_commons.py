"""
Comprehensive unit tests for bot_commons.py

Uses pytest + unittest.mock. File I/O tests use tmp_path fixture.
Time-dependent tests use monkeypatch for time.time().
"""

import asyncio
import json
import os
import sys
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# sys.path setup so we can import bot_commons from the parent directory
# ---------------------------------------------------------------------------
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_BRIDGE_DIR = os.path.dirname(_THIS_DIR)
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)


# ---------------------------------------------------------------------------
# Helper: run async functions in tests
# ---------------------------------------------------------------------------
def _run(coro):
    """Run an async coroutine synchronously for testing."""
    return asyncio.get_event_loop().run_until_complete(coro)


# ===================================================================
# 1. safe_timestamp
# ===================================================================
class TestSafeTimestamp:
    """Tests for safe_timestamp(val)."""

    def test_float_input(self):
        from bot_commons import safe_timestamp
        assert safe_timestamp(1709251011.5) == 1709251011.5

    def test_int_input(self):
        from bot_commons import safe_timestamp
        result = safe_timestamp(1709251011)
        assert isinstance(result, float)
        assert result == 1709251011.0

    def test_iso_string_T_separator(self):
        from bot_commons import safe_timestamp
        result = safe_timestamp("2026-02-24T22:56:51")
        assert isinstance(result, float)
        assert result > 0

    def test_iso_string_space_separator(self):
        from bot_commons import safe_timestamp
        result = safe_timestamp("2026-02-24 22:56:51")
        assert isinstance(result, float)
        assert result > 0

    def test_iso_string_with_microseconds(self):
        from bot_commons import safe_timestamp
        result = safe_timestamp("2026-02-24T22:56:51.123456")
        assert isinstance(result, float)
        assert result > 0

    def test_iso_T_and_space_produce_same_result(self):
        from bot_commons import safe_timestamp
        t1 = safe_timestamp("2026-02-24T22:56:51")
        t2 = safe_timestamp("2026-02-24 22:56:51")
        assert t1 == t2

    def test_none_returns_zero(self):
        from bot_commons import safe_timestamp
        assert safe_timestamp(None) == 0.0

    def test_random_string_returns_zero(self):
        from bot_commons import safe_timestamp
        assert safe_timestamp("not-a-timestamp") == 0.0

    def test_empty_string_returns_zero(self):
        from bot_commons import safe_timestamp
        assert safe_timestamp("") == 0.0

    def test_zero_int_returns_zero_float(self):
        from bot_commons import safe_timestamp
        result = safe_timestamp(0)
        assert result == 0.0
        assert isinstance(result, float)


# ===================================================================
# 2. _safe_read_json
# ===================================================================
class TestSafeReadJson:
    """Tests for _safe_read_json(filepath, default)."""

    def test_file_does_not_exist(self, tmp_path):
        from bot_commons import _safe_read_json
        result = _safe_read_json(str(tmp_path / "nonexistent.json"), default={"key": "val"})
        assert result == {"key": "val"}

    def test_file_with_valid_json(self, tmp_path):
        from bot_commons import _safe_read_json
        f = tmp_path / "valid.json"
        f.write_text(json.dumps({"hello": "world"}))
        result = _safe_read_json(str(f))
        assert result == {"hello": "world"}

    def test_file_with_empty_string(self, tmp_path):
        from bot_commons import _safe_read_json
        f = tmp_path / "empty.json"
        f.write_text("")
        result = _safe_read_json(str(f), default={"fallback": True})
        assert result == {"fallback": True}

    def test_file_with_whitespace_only(self, tmp_path):
        from bot_commons import _safe_read_json
        f = tmp_path / "whitespace.json"
        f.write_text("   \n  \t  ")
        result = _safe_read_json(str(f), default={"fallback": True})
        assert result == {"fallback": True}

    def test_corrupted_json_falls_back_to_backup(self, tmp_path):
        from bot_commons import _safe_read_json
        f = tmp_path / "data.json"
        f.write_text("{corrupted json!!!")
        bak = tmp_path / "data.json.bak"
        bak.write_text(json.dumps({"from": "backup"}))
        result = _safe_read_json(str(f), default={"default": True})
        assert result == {"from": "backup"}

    def test_corrupted_json_and_corrupted_backup_returns_default(self, tmp_path):
        from bot_commons import _safe_read_json
        f = tmp_path / "data.json"
        f.write_text("{corrupted!!!")
        bak = tmp_path / "data.json.bak"
        bak.write_text("{also corrupted!!!")
        result = _safe_read_json(str(f), default={"default": True})
        assert result == {"default": True}

    def test_corrupted_json_no_backup_returns_default(self, tmp_path):
        from bot_commons import _safe_read_json
        f = tmp_path / "data.json"
        f.write_text("{corrupted!!!")
        result = _safe_read_json(str(f), default={"default": True})
        assert result == {"default": True}

    def test_default_none_returns_empty_dict(self, tmp_path):
        from bot_commons import _safe_read_json
        result = _safe_read_json(str(tmp_path / "nonexistent.json"), default=None)
        assert result == {}

    def test_default_omitted_returns_empty_dict(self, tmp_path):
        from bot_commons import _safe_read_json
        result = _safe_read_json(str(tmp_path / "nonexistent.json"))
        assert result == {}


# ===================================================================
# 3. _atomic_write_json
# ===================================================================
class TestAtomicWriteJson:
    """Tests for _atomic_write_json(filepath, data)."""

    def test_writes_valid_json_readable_back(self, tmp_path):
        from bot_commons import _atomic_write_json, _safe_read_json
        f = str(tmp_path / "out.json")
        data = {"key": "value", "num": 42}
        _atomic_write_json(f, data)
        result = _safe_read_json(f)
        assert result == data

    def test_creates_parent_directories(self, tmp_path):
        from bot_commons import _atomic_write_json
        nested = str(tmp_path / "a" / "b" / "c" / "out.json")
        _atomic_write_json(nested, {"nested": True})
        with open(nested, "r") as fp:
            assert json.load(fp) == {"nested": True}

    def test_write_failure_cleans_up_temp_file(self, tmp_path):
        from bot_commons import _atomic_write_json
        f = str(tmp_path / "fail.json")
        # Pass a non-serializable object to cause json.dump to fail
        with pytest.raises(TypeError):
            _atomic_write_json(f, {"bad": object()})
        # Ensure no leftover .tmp files
        tmp_files = [p for p in tmp_path.iterdir() if p.suffix == ".tmp"]
        assert len(tmp_files) == 0

    def test_overwrites_existing_file(self, tmp_path):
        from bot_commons import _atomic_write_json, _safe_read_json
        f = str(tmp_path / "overwrite.json")
        _atomic_write_json(f, {"version": 1})
        _atomic_write_json(f, {"version": 2})
        result = _safe_read_json(f)
        assert result == {"version": 2}


# ===================================================================
# 4. read_history_safe
# ===================================================================
class TestReadHistorySafe:
    """Tests for read_history_safe()."""

    def test_returns_data_from_history_file(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "team_chat_history.json")
        data = {"history": [{"seq": 1, "msg": "hello"}]}
        with open(history_file, "w") as f:
            json.dump(data, f)
        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            result = bot_commons.read_history_safe()
        assert result == data

    def test_returns_default_on_missing_file(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "nonexistent.json")
        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            result = bot_commons.read_history_safe()
        assert result == {"history": []}


# ===================================================================
# 5. get_current_max_seq
# ===================================================================
class TestGetCurrentMaxSeq:
    """Tests for get_current_max_seq()."""

    def test_empty_history_returns_zero(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "history.json")
        with open(history_file, "w") as f:
            json.dump({"history": []}, f)
        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            assert bot_commons.get_current_max_seq() == 0

    def test_history_with_entries_returns_max_seq(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "history.json")
        data = {"history": [
            {"seq": 3, "msg": "a"},
            {"seq": 7, "msg": "b"},
            {"seq": 5, "msg": "c"},
        ]}
        with open(history_file, "w") as f:
            json.dump(data, f)
        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            assert bot_commons.get_current_max_seq() == 7

    def test_entries_without_seq_field_default_to_zero(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "history.json")
        data = {"history": [
            {"msg": "no seq field"},
            {"seq": 2, "msg": "has seq"},
        ]}
        with open(history_file, "w") as f:
            json.dump(data, f)
        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            assert bot_commons.get_current_max_seq() == 2

    def test_missing_file_returns_zero(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "nonexistent.json")
        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            assert bot_commons.get_current_max_seq() == 0


# ===================================================================
# 6. load_last_processed_seq / save_last_processed_seq
# ===================================================================
class TestLastProcessedSeq:
    """Tests for load_last_processed_seq and save_last_processed_seq."""

    def test_load_when_no_file_returns_zero(self, tmp_path):
        import bot_commons
        with patch.object(bot_commons, "STATE_DIR", str(tmp_path)):
            result = bot_commons.load_last_processed_seq("claude")
        assert result == 0

    def test_save_then_load_returns_saved_value(self, tmp_path):
        import bot_commons
        with patch.object(bot_commons, "STATE_DIR", str(tmp_path)):
            bot_commons.save_last_processed_seq("claude", 42)
            result = bot_commons.load_last_processed_seq("claude")
        assert result == 42

    def test_different_bot_names_are_independent(self, tmp_path):
        import bot_commons
        with patch.object(bot_commons, "STATE_DIR", str(tmp_path)):
            bot_commons.save_last_processed_seq("claude", 10)
            bot_commons.save_last_processed_seq("gemini", 20)
            assert bot_commons.load_last_processed_seq("claude") == 10
            assert bot_commons.load_last_processed_seq("gemini") == 20

    def test_save_creates_file_with_correct_name(self, tmp_path):
        import bot_commons
        with patch.object(bot_commons, "STATE_DIR", str(tmp_path)):
            bot_commons.save_last_processed_seq("testbot", 99)
        expected_file = tmp_path / "testbot_seq_state.json"
        assert expected_file.exists()
        data = json.loads(expected_file.read_text())
        assert data["last_processed_seq"] == 99
        assert "updated_at" in data


# ===================================================================
# 7. build_dedup_context
# ===================================================================
class TestBuildDedupContext:
    """Tests for build_dedup_context(bot_name, history, lookback)."""

    def test_empty_history_returns_empty_string(self):
        from bot_commons import build_dedup_context
        assert build_dedup_context("claude", [], lookback=10) == ""

    def test_no_matching_entries_returns_empty_string(self):
        from bot_commons import build_dedup_context
        history = [
            {"agent": "gemini", "timestamp": 1000, "message": "hi", "response": "hello"}
        ]
        assert build_dedup_context("claude", history, lookback=10) == ""

    def test_matching_entries_returns_formatted_string(self, monkeypatch):
        from bot_commons import build_dedup_context
        now = 1000000.0
        monkeypatch.setattr("time.time", lambda: now)
        history = [
            {
                "agent": "claude",
                "timestamp": now - 30,  # 30s ago
                "message": "test message",
            }
        ]
        result = build_dedup_context("claude", history, lookback=10)
        assert "RECENT CLAUDE RESPONSES" in result
        assert "30s tr\u01b0\u1edbc" in result
        assert "test message" in result

    def test_respects_lookback_limit(self, monkeypatch):
        from bot_commons import build_dedup_context
        now = 1000000.0
        monkeypatch.setattr("time.time", lambda: now)
        history = [
            {"agent": "claude", "timestamp": now - i, "message": f"msg{i}"}
            for i in range(20, 0, -1)
        ]
        result = build_dedup_context("claude", history, lookback=3)
        # Should only contain the last 3 entries
        assert result.count("trước") == 3

    def test_only_includes_matching_agent(self, monkeypatch):
        from bot_commons import build_dedup_context
        now = 1000000.0
        monkeypatch.setattr("time.time", lambda: now)
        history = [
            {"agent": "claude", "timestamp": now - 30, "message": "claude msg", "response": "claude resp"},
            {"agent": "gemini", "timestamp": now - 20, "message": "gemini msg", "response": "gemini resp"},
            {"agent": "claude", "timestamp": now - 10, "message": "claude msg2", "response": "claude resp2"},
        ]
        result = build_dedup_context("claude", history, lookback=10)
        assert "claude msg" in result
        assert "claude msg2" in result
        assert "gemini msg" not in result

    def test_time_format_seconds(self, monkeypatch):
        from bot_commons import build_dedup_context
        now = 1000000.0
        monkeypatch.setattr("time.time", lambda: now)
        history = [
            {"agent": "claude", "timestamp": now - 45, "message": "m", "response": "r"},
        ]
        result = build_dedup_context("claude", history)
        assert "45s tr\u01b0\u1edbc" in result

    def test_time_format_minutes(self, monkeypatch):
        from bot_commons import build_dedup_context
        now = 1000000.0
        monkeypatch.setattr("time.time", lambda: now)
        history = [
            {"agent": "claude", "timestamp": now - 300, "message": "m", "response": "r"},
        ]
        result = build_dedup_context("claude", history)
        assert "5m tr\u01b0\u1edbc" in result

    def test_time_format_hours(self, monkeypatch):
        from bot_commons import build_dedup_context
        now = 1000000.0
        monkeypatch.setattr("time.time", lambda: now)
        history = [
            {"agent": "claude", "timestamp": now - 7200, "message": "m", "response": "r"},
        ]
        result = build_dedup_context("claude", history)
        assert "2h tr\u01b0\u1edbc" in result

    def test_agent_name_case_insensitive(self, monkeypatch):
        from bot_commons import build_dedup_context
        now = 1000000.0
        monkeypatch.setattr("time.time", lambda: now)
        history = [
            {"agent": "Claude", "timestamp": now - 10, "message": "m"},
        ]
        result = build_dedup_context("claude", history)
        assert "trước" in result


# ===================================================================
# 8. hard_cap_check / hard_cap_record — REMOVED from bot_commons
# ===================================================================


# ===================================================================
# 9. is_message_processed / mark_message_processed
# ===================================================================
class TestMessageProcessed:
    """Tests for is_message_processed and mark_message_processed."""

    def test_unprocessed_message_returns_false(self, tmp_path):
        import bot_commons
        pm_file = str(tmp_path / "processed_msgs.json")
        with patch.object(bot_commons, "PROCESSED_MESSAGES_FILE", pm_file):
            assert bot_commons.is_message_processed(123, 456) is False

    def test_after_marking_returns_true(self, tmp_path):
        import bot_commons
        pm_file = str(tmp_path / "processed_msgs.json")
        with patch.object(bot_commons, "PROCESSED_MESSAGES_FILE", pm_file):
            bot_commons.mark_message_processed(123, 456)
            assert bot_commons.is_message_processed(123, 456) is True

    def test_different_chat_id_independent(self, tmp_path):
        import bot_commons
        pm_file = str(tmp_path / "processed_msgs.json")
        with patch.object(bot_commons, "PROCESSED_MESSAGES_FILE", pm_file):
            bot_commons.mark_message_processed(111, 1)
            assert bot_commons.is_message_processed(111, 1) is True
            assert bot_commons.is_message_processed(222, 1) is False

    def test_different_msg_id_independent(self, tmp_path):
        import bot_commons
        pm_file = str(tmp_path / "processed_msgs.json")
        with patch.object(bot_commons, "PROCESSED_MESSAGES_FILE", pm_file):
            bot_commons.mark_message_processed(111, 1)
            assert bot_commons.is_message_processed(111, 1) is True
            assert bot_commons.is_message_processed(111, 2) is False

    def test_pruning_removes_old_entries(self, tmp_path, monkeypatch):
        """Entries older than 24 hours should be pruned on save."""
        import bot_commons
        pm_file = str(tmp_path / "processed_msgs.json")
        now = 1000000.0
        monkeypatch.setattr("time.time", lambda: now)
        with patch.object(bot_commons, "PROCESSED_MESSAGES_FILE", pm_file):
            bot_commons.mark_message_processed(111, 1)

            # Advance time past 24 hours
            future = now + 86401
            monkeypatch.setattr("time.time", lambda: future)

            # Mark another message to trigger pruning
            bot_commons.mark_message_processed(222, 2)

            # Old entry should be pruned
            assert bot_commons.is_message_processed(111, 1) is False
            assert bot_commons.is_message_processed(222, 2) is True


# ===================================================================
# 10-12. log_passive_entry, log_team_chat, is_authorized — REMOVED from bot_commons
# ===================================================================


# ===================================================================
# 13. write_history_entry
# ===================================================================
class TestWriteHistoryEntry:
    """Tests for write_history_entry(entry, max_entries)."""

    def test_assigns_monotonic_seq(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "gemini" / "team_chat_history.json")
        os.makedirs(os.path.dirname(history_file), exist_ok=True)
        with open(history_file, "w") as f:
            json.dump({"history": [{"seq": 5, "msg": "old"}]}, f)

        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            bot_commons.write_history_entry({"msg": "new"})

        data = json.loads(open(history_file).read())
        new_entry = data["history"][-1]
        assert new_entry["seq"] == 6

    def test_caps_history_at_max_entries(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "gemini" / "team_chat_history.json")
        os.makedirs(os.path.dirname(history_file), exist_ok=True)
        existing = [{"seq": i, "msg": f"msg{i}"} for i in range(1, 11)]
        with open(history_file, "w") as f:
            json.dump({"history": existing}, f)

        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            bot_commons.write_history_entry({"msg": "new"}, max_entries=5)

        data = json.loads(open(history_file).read())
        assert len(data["history"]) == 5
        # The newest entry should be at the end
        assert data["history"][-1]["msg"] == "new"

    def test_creates_backup_file(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "gemini" / "team_chat_history.json")
        os.makedirs(os.path.dirname(history_file), exist_ok=True)
        with open(history_file, "w") as f:
            json.dump({"history": [{"seq": 1}]}, f)

        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            bot_commons.write_history_entry({"msg": "new"})

        backup_file = history_file + ".bak"
        assert os.path.exists(backup_file)
        # Backup should contain the OLD data (before the new write)
        backup_data = json.loads(open(backup_file).read())
        assert len(backup_data["history"]) >= 1

    def test_seq_is_monotonically_increasing(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "gemini" / "team_chat_history.json")
        os.makedirs(os.path.dirname(history_file), exist_ok=True)
        with open(history_file, "w") as f:
            json.dump({"history": []}, f)

        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            bot_commons.write_history_entry({"msg": "first"})
            bot_commons.write_history_entry({"msg": "second"})
            bot_commons.write_history_entry({"msg": "third"})

        data = json.loads(open(history_file).read())
        seqs = [e["seq"] for e in data["history"]]
        assert seqs == [1, 2, 3]

    def test_empty_history_starts_seq_at_one(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "gemini" / "team_chat_history.json")
        os.makedirs(os.path.dirname(history_file), exist_ok=True)
        with open(history_file, "w") as f:
            json.dump({"history": []}, f)

        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            bot_commons.write_history_entry({"msg": "first"})

        data = json.loads(open(history_file).read())
        assert data["history"][0]["seq"] == 1

    def test_creates_directory_if_missing(self, tmp_path):
        import bot_commons
        history_file = str(tmp_path / "deep" / "nested" / "team_chat_history.json")

        with patch.object(bot_commons, "TEAM_HISTORY_FILE", history_file):
            bot_commons.write_history_entry({"msg": "new"})

        assert os.path.exists(history_file)
