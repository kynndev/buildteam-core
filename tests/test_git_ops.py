"""
Comprehensive unit tests for git_ops.py.

Tests all public functions and key internal helpers using pytest + unittest.mock.
All subprocess calls are mocked via patching _run_git.
"""

import os
import sys
import time
from unittest.mock import call, patch

import pytest

# Ensure the buildteam directory is on sys.path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import git_ops

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def reset_module_state():
    """Reset module-level state before each test."""
    git_ops._pending_files.clear()
    git_ops._last_push_time = 0.0
    yield
    git_ops._pending_files.clear()
    git_ops._last_push_time = 0.0


# =====================================================================
# 1. _classify_file
# =====================================================================

class TestClassifyFile:
    """Tests for _classify_file(filepath) -> str."""

    # --- docs ---
    def test_rules_md(self):
        assert git_ops._classify_file("memory/rules.md") == "docs"

    def test_system_knowledge(self):
        assert git_ops._classify_file("memory/system_knowledge/x.md") == "docs"

    def test_current_phase(self):
        assert git_ops._classify_file("memory/current_phase.md") == "docs"

    def test_master_roadmap(self):
        assert git_ops._classify_file("memory/master_roadmap.md") == "docs"

    def test_store_guidelines(self):
        assert git_ops._classify_file("store_guidelines.md") == "docs"

    def test_payment(self):
        assert git_ops._classify_file("payment/pricing.md") == "docs"

    # --- chore (config-like) ---
    def test_conf_file(self):
        assert git_ops._classify_file("app.conf") == "chore"

    def test_env_file(self):
        assert git_ops._classify_file(".env.local") == "chore"

    def test_config_directory(self):
        assert git_ops._classify_file("config/settings.py") == "chore"

    # --- test ---
    def test_test_file(self):
        assert git_ops._classify_file("test_router.py") == "test"

    def test_tests_directory(self):
        assert git_ops._classify_file("tests/test_bot.py") == "test"

    # --- feat (bot files) ---
    def test_claude_bot(self):
        assert git_ops._classify_file("claude_bot.py") == "feat"

    def test_gemini_bot(self):
        assert git_ops._classify_file("gemini_bot.py") == "feat"

    def test_router(self):
        assert git_ops._classify_file("router.py") == "feat"

    def test_bot_commons(self):
        assert git_ops._classify_file("bot_commons.py") == "feat"

    # --- chore (infrastructure) ---
    def test_gitignore(self):
        assert git_ops._classify_file(".gitignore") == "chore"

    def test_setup_file(self):
        assert git_ops._classify_file("setup_team.sh") == "chore"

    def test_start_team(self):
        assert git_ops._classify_file("start_team.sh") == "chore"

    # --- feat (dart / rust) ---
    def test_dart_file(self):
        assert git_ops._classify_file("lib/main.dart") == "feat"

    def test_rust_file(self):
        assert git_ops._classify_file("native/src/lib.rs") == "feat"

    # --- default fallback ---
    def test_default_chore(self):
        assert git_ops._classify_file("random_file.txt") == "chore"

    # --- case insensitivity ---
    def test_case_insensitive_rules(self):
        assert git_ops._classify_file("MEMORY/RULES.MD") == "docs"

    def test_case_insensitive_dart(self):
        assert git_ops._classify_file("lib/MAIN.DART") == "feat"

    # --- priority / ordering tests ---
    def test_test_in_config_path(self):
        """'config' appears before 'test' in classification, so config wins."""
        assert git_ops._classify_file("config/test_helper.py") == "chore"

    def test_payment_takes_priority_over_test(self):
        """'payment' check comes before 'test' check."""
        assert git_ops._classify_file("payment/test_stripe.py") == "docs"


# =====================================================================
# 2. _generate_commit_message
# =====================================================================

class TestGenerateCommitMessage:
    """Tests for _generate_commit_message(files) -> str."""

    def test_empty_list(self):
        assert git_ops._generate_commit_message([]) == "chore: update project files"

    def test_single_memory_claude_file(self):
        msg = git_ops._generate_commit_message(["memory/claude/notes.md"])
        assert "claude" in msg
        assert "notes.md" in msg

    def test_single_bot_team_file(self):
        msg = git_ops._generate_commit_message(["tools/buildteam/claude_bot.py"])
        assert "bot-team" in msg
        assert "feat" in msg.split("(")[0]

    def test_app_scope_dart_files(self):
        msg = git_ops._generate_commit_message(["lib/main.dart", "lib/features/x.dart"])
        assert "app" in msg
        assert "feat" in msg.split("(")[0]

    def test_native_scope(self):
        msg = git_ops._generate_commit_message(["native/src/lib.rs"])
        assert "rust" in msg
        assert "feat" in msg.split("(")[0]

    def test_memory_root_file_scope(self):
        """A .md file directly under memory/ should get scope 'memory'."""
        msg = git_ops._generate_commit_message(["memory/notes.md"])
        assert "memory" in msg

    def test_memory_subdirectory_scope(self):
        """A file in memory/gemini/ should get scope 'gemini'."""
        msg = git_ops._generate_commit_message(["memory/gemini/plan.txt"])
        assert "gemini" in msg

    def test_dominant_type_wins(self):
        """When multiple types, the one with the most files wins."""
        files = [
            "lib/a.dart",
            "lib/b.dart",
            "lib/c.dart",
            "memory/rules.md",
        ]
        msg = git_ops._generate_commit_message(files)
        # feat has 3 files vs docs has 1 -> feat is dominant
        assert msg.startswith("feat")

    def test_more_than_3_files_per_type(self):
        """When a type has >3 files, show '+N more'."""
        files = [
            "lib/a.dart",
            "lib/b.dart",
            "lib/c.dart",
            "lib/d.dart",
            "lib/e.dart",
        ]
        msg = git_ops._generate_commit_message(files)
        assert "+2 more" in msg

    def test_exactly_3_files_no_more(self):
        """When a type has exactly 3 files, no '+N more' suffix."""
        files = [
            "lib/a.dart",
            "lib/b.dart",
            "lib/c.dart",
        ]
        msg = git_ops._generate_commit_message(files)
        assert "+0 more" not in msg
        assert "more" not in msg

    def test_max_2_scopes(self):
        """Only the first 2 (sorted) scopes appear in the message."""
        files = [
            "memory/claude/a.md",
            "memory/gemini/b.md",
            "tools/buildteam/c.py",
        ]
        msg = git_ops._generate_commit_message(files)
        # Scopes: claude, gemini, bot-team -> sorted -> bot-team, claude, gemini -> max 2
        scope_part = msg.split("(")[1].split(")")[0]
        scopes = scope_part.split(",")
        assert len(scopes) <= 2

    def test_max_2_description_parts(self):
        """Only up to 2 description segments (joined by ';')."""
        files = [
            "lib/a.dart",        # feat
            "memory/rules.md",   # docs
            "test_foo.py",       # test
            ".gitignore",        # chore
        ]
        msg = git_ops._generate_commit_message(files)
        # The description part is after ": "
        desc = msg.split(": ", 1)[1]
        parts = desc.split("; ")
        assert len(parts) <= 2

    def test_chore_type_uses_maintain(self):
        """Chore files use 'maintain' verb in description."""
        msg = git_ops._generate_commit_message([".gitignore"])
        assert "maintain" in msg

    def test_docs_type_uses_update(self):
        """Docs files use 'update' verb in description."""
        msg = git_ops._generate_commit_message(["memory/rules.md"])
        assert "update" in msg

    def test_feat_type_uses_update(self):
        """Feat files use 'update' verb in description."""
        msg = git_ops._generate_commit_message(["lib/main.dart"])
        assert "update" in msg

    def test_test_type_uses_update_tests(self):
        """Test files use 'update tests' verb in description."""
        msg = git_ops._generate_commit_message(["test_foo.py"])
        assert "update tests" in msg

    def test_no_scope_when_no_known_directory(self):
        """Files outside known directories produce no scope."""
        msg = git_ops._generate_commit_message(["random_file.txt"])
        # No parentheses in type prefix
        type_part = msg.split(":")[0]
        assert "(" not in type_part

    def test_mixed_types_dominant_determines_prefix(self):
        """With equal counts, max() picks one deterministically."""
        files = [
            "memory/rules.md",     # docs
            "claude_bot.py",       # feat
        ]
        msg = git_ops._generate_commit_message(files)
        # Both have 1 file; max picks whichever comes first in dict iteration
        # Just verify the message is well-formed
        assert ": " in msg


# =====================================================================
# 3. has_changes
# =====================================================================

class TestHasChanges:
    """Tests for has_changes() -> bool."""

    @patch("git_ops._run_git")
    def test_tracked_changes_returns_true(self, mock_run):
        mock_run.return_value = (True, " M file.txt\nA  new.txt")
        assert git_ops.has_changes() is True
        mock_run.assert_called_once_with("status", "--porcelain")

    @patch("git_ops._run_git")
    def test_only_untracked_returns_false(self, mock_run):
        mock_run.return_value = (True, "?? untracked.txt\n?? another.txt")
        assert git_ops.has_changes() is False

    @patch("git_ops._run_git")
    def test_mixed_tracked_and_untracked(self, mock_run):
        mock_run.return_value = (True, " M tracked.txt\n?? untracked.txt")
        assert git_ops.has_changes() is True

    @patch("git_ops._run_git")
    def test_git_fails_returns_false(self, mock_run):
        mock_run.return_value = (False, "fatal: not a git repository")
        assert git_ops.has_changes() is False

    @patch("git_ops._run_git")
    def test_empty_output_returns_false(self, mock_run):
        mock_run.return_value = (True, "")
        assert git_ops.has_changes() is False

    @patch("git_ops._run_git")
    def test_whitespace_only_output_returns_false(self, mock_run):
        mock_run.return_value = (True, "   \n   ")
        assert git_ops.has_changes() is False


# =====================================================================
# 4. get_changed_files
# =====================================================================

class TestGetChangedFiles:
    """Tests for get_changed_files() -> list."""

    @patch("git_ops._run_git")
    def test_parses_modified_files(self, mock_run):
        mock_run.return_value = (True, " M lib/main.dart\n M lib/app.dart")
        files = git_ops.get_changed_files()
        assert "lib/main.dart" in files
        assert "lib/app.dart" in files

    @patch("git_ops._run_git")
    def test_parses_added_files(self, mock_run):
        mock_run.return_value = (True, "A  lib/new.dart")
        files = git_ops.get_changed_files()
        assert "lib/new.dart" in files

    @patch("git_ops._run_git")
    def test_parses_renamed_files(self, mock_run):
        mock_run.return_value = (True, "R  old.dart -> new.dart")
        files = git_ops.get_changed_files()
        # The whole "old.dart -> new.dart" is filepath after status
        assert len(files) == 1

    @patch("git_ops._run_git")
    def test_skips_status_json(self, mock_run):
        mock_run.return_value = (True, " M memory/claude_status.json")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_sessions_json(self, mock_run):
        mock_run.return_value = (True, " M memory/claude_sessions.json")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_log_files(self, mock_run):
        mock_run.return_value = (True, " M bot.log")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_env_files(self, mock_run):
        mock_run.return_value = (True, " M .env")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_team_chat_history(self, mock_run):
        mock_run.return_value = (True, " M memory/gemini/team_chat_history.json")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_processed_telegram(self, mock_run):
        mock_run.return_value = (True, " M memory/processed_telegram_msgs.json")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_production_alarms(self, mock_run):
        mock_run.return_value = (True, " M memory/production_alarms.json")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_health_snapshot(self, mock_run):
        mock_run.return_value = (True, " M memory/health_snapshot.json")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_pause_bots(self, mock_run):
        mock_run.return_value = (True, " M memory/.pause_bots")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_gemini_key(self, mock_run):
        mock_run.return_value = (True, " M memory/gemini_key.txt")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_pytest_cache(self, mock_run):
        mock_run.return_value = (True, " M tools/.pytest_cache/data")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_pycache(self, mock_run):
        mock_run.return_value = (True, " M tools/__pycache__/foo.pyc")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_skips_launchd(self, mock_run):
        mock_run.return_value = (True, " M launchd_ssvid.plist")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_includes_untracked_memory_files(self, mock_run):
        mock_run.return_value = (True, "?? memory/claude/new_file.md")
        files = git_ops.get_changed_files()
        assert "memory/claude/new_file.md" in files

    @patch("git_ops._run_git")
    def test_includes_untracked_tools_files(self, mock_run):
        mock_run.return_value = (True, "?? tools/buildteam/new_script.py")
        files = git_ops.get_changed_files()
        assert "tools/buildteam/new_script.py" in files

    @patch("git_ops._run_git")
    def test_excludes_untracked_outside_memory_tools(self, mock_run):
        mock_run.return_value = (True, "?? random_dir/junk.txt")
        files = git_ops.get_changed_files()
        assert len(files) == 0

    @patch("git_ops._run_git")
    def test_includes_root_gitignore(self, mock_run):
        mock_run.return_value = (True, "?? .gitignore")
        files = git_ops.get_changed_files()
        assert ".gitignore" in files

    @patch("git_ops._run_git")
    def test_includes_root_claude_md(self, mock_run):
        mock_run.return_value = (True, "?? CLAUDE.md")
        files = git_ops.get_changed_files()
        assert "CLAUDE.md" in files

    @patch("git_ops._run_git")
    def test_includes_root_pubspec(self, mock_run):
        mock_run.return_value = (True, "?? pubspec.yaml")
        files = git_ops.get_changed_files()
        assert "pubspec.yaml" in files

    @patch("git_ops._run_git")
    def test_strips_quotes_from_paths(self, mock_run):
        mock_run.return_value = (True, ' M "path with spaces/file.txt"')
        files = git_ops.get_changed_files()
        assert "path with spaces/file.txt" in files

    @patch("git_ops._run_git")
    def test_git_fails_returns_empty(self, mock_run):
        mock_run.return_value = (False, "fatal: not a git repository")
        files = git_ops.get_changed_files()
        assert files == []

    @patch("git_ops._run_git")
    def test_empty_output_returns_empty(self, mock_run):
        mock_run.return_value = (True, "")
        files = git_ops.get_changed_files()
        assert files == []

    @patch("git_ops._run_git")
    def test_mixed_tracked_untracked_and_skipped(self, mock_run):
        output = "\n".join([
            " M lib/main.dart",
            " M memory/claude_status.json",
            "?? memory/claude/notes.md",
            "?? random/junk.py",
            "?? .gitignore",
        ])
        mock_run.return_value = (True, output)
        files = git_ops.get_changed_files()
        assert "lib/main.dart" in files
        assert "memory/claude/notes.md" in files
        assert ".gitignore" in files
        assert "memory/claude_status.json" not in files
        assert "random/junk.py" not in files

    @patch("git_ops._run_git")
    def test_calls_git_status_porcelain_u(self, mock_run):
        mock_run.return_value = (True, "")
        git_ops.get_changed_files()
        mock_run.assert_called_once_with("status", "--porcelain", "-u")

    @patch("git_ops._run_git")
    def test_skips_blank_lines(self, mock_run):
        mock_run.return_value = (True, "\n\n M lib/a.dart\n\n")
        files = git_ops.get_changed_files()
        assert files == ["lib/a.dart"]


# =====================================================================
# 5. commit
# =====================================================================

class TestCommit:
    """Tests for commit(message, files) -> (bool, str)."""

    @patch("git_ops.get_changed_files")
    @patch("git_ops._run_git")
    def test_no_changed_files(self, mock_run, mock_get):
        mock_get.return_value = []
        ok, detail = git_ops.commit()
        assert ok is True
        assert "Nothing to commit" in detail
        mock_run.assert_not_called()

    @patch("git_ops._run_git")
    def test_custom_message(self, mock_run):
        mock_run.return_value = (True, "1 file changed")
        ok, detail = git_ops.commit(message="feat: custom msg", files=["lib/a.dart"])
        assert ok is True
        assert "custom msg" in detail
        # Should have called add + commit
        calls = mock_run.call_args_list
        assert calls[0] == call("add", "lib/a.dart")
        assert calls[1] == call("commit", "-m", "feat: custom msg",
                                f"--author={git_ops._COMMIT_AUTHOR}")

    @patch("git_ops._run_git")
    def test_auto_generates_message_when_none(self, mock_run):
        mock_run.return_value = (True, "1 file changed")
        ok, detail = git_ops.commit(files=["lib/main.dart"])
        assert ok is True
        # Commit call should use generated message
        commit_call = mock_run.call_args_list[-1]
        msg_arg = commit_call[0][2]  # 3rd positional arg to _run_git is the message
        assert "feat" in msg_arg
        assert "main.dart" in msg_arg

    @patch("git_ops._run_git")
    def test_stages_each_file(self, mock_run):
        mock_run.return_value = (True, "ok")
        files = ["lib/a.dart", "lib/b.dart", "lib/c.dart"]
        git_ops.commit(message="test", files=files)
        add_calls = [c for c in mock_run.call_args_list if c[0][0] == "add"]
        assert len(add_calls) == 3
        assert add_calls[0] == call("add", "lib/a.dart")
        assert add_calls[1] == call("add", "lib/b.dart")
        assert add_calls[2] == call("add", "lib/c.dart")

    @patch("git_ops._run_git")
    def test_commit_succeeds(self, mock_run):
        mock_run.return_value = (True, "1 file changed, 1 insertion")
        ok, detail = git_ops.commit(message="feat: new", files=["a.dart"])
        assert ok is True
        assert "Committed: feat: new" in detail

    @patch("git_ops._run_git")
    def test_commit_fails(self, mock_run):
        def side_effect(*args, **kwargs):
            if args[0] == "add":
                return (True, "")
            return (False, "error: something went wrong")

        mock_run.side_effect = side_effect
        ok, detail = git_ops.commit(message="feat: fail", files=["a.dart"])
        assert ok is False
        assert "Commit failed:" in detail

    @patch("git_ops._run_git")
    def test_nothing_to_commit_in_output(self, mock_run):
        def side_effect(*args, **kwargs):
            if args[0] == "add":
                return (True, "")
            return (False, "nothing to commit, working tree clean")

        mock_run.side_effect = side_effect
        ok, detail = git_ops.commit(message="feat: x", files=["a.dart"])
        assert ok is True
        assert "Nothing to commit" in detail

    @patch("git_ops._run_git")
    def test_staging_failure_continues(self, mock_run):
        """If staging a file fails, commit should still proceed."""
        call_count = [0]

        def side_effect(*args, **kwargs):
            call_count[0] += 1
            if args[0] == "add":
                if args[1] == "bad_file.txt":
                    return (False, "pathspec error")
                return (True, "")
            return (True, "committed")

        mock_run.side_effect = side_effect
        ok, detail = git_ops.commit(
            message="test", files=["good.dart", "bad_file.txt"]
        )
        assert ok is True
        assert "Committed" in detail

    @patch("git_ops.get_changed_files")
    @patch("git_ops._run_git")
    def test_uses_get_changed_files_when_files_is_none(self, mock_run, mock_get):
        mock_get.return_value = ["lib/x.dart"]
        mock_run.return_value = (True, "ok")
        git_ops.commit()
        mock_get.assert_called_once()

    @patch("git_ops._run_git")
    def test_uses_provided_files_not_get_changed(self, mock_run):
        """When files are provided, get_changed_files should not be called."""
        mock_run.return_value = (True, "ok")
        with patch("git_ops.get_changed_files") as mock_get:
            git_ops.commit(files=["a.dart"])
            mock_get.assert_not_called()


# =====================================================================
# 6. push
# =====================================================================

class TestPush:
    """Tests for push(force) -> (bool, str)."""

    @patch("git_ops._run_git")
    def test_cooldown_active(self, mock_run):
        git_ops._last_push_time = time.time()  # just pushed
        ok, detail = git_ops.push()
        assert ok is True
        assert "cooldown" in detail.lower()
        mock_run.assert_not_called()

    @patch("git_ops._run_git")
    def test_force_bypasses_cooldown(self, mock_run):
        git_ops._last_push_time = time.time()
        mock_run.return_value = (True, "")  # nothing to push
        ok, detail = git_ops.push(force=True)
        # Should have called git log to check pending pushes
        assert mock_run.called

    @patch("git_ops._run_git")
    def test_nothing_to_push(self, mock_run):
        mock_run.return_value = (True, "")  # empty log output
        ok, detail = git_ops.push()
        assert ok is True
        assert "up to date" in detail.lower()

    @patch("git_ops._run_git")
    def test_push_succeeds(self, mock_run):
        def side_effect(*args, **kwargs):
            if args[0] == "log":
                return (True, "abc1234 some commit")
            if args[0] == "push":
                return (True, "Everything up-to-date")
            return (True, "")

        mock_run.side_effect = side_effect
        ok, detail = git_ops.push()
        assert ok is True
        assert "Pushed" in detail

    @patch("git_ops._run_git")
    def test_push_success_updates_last_push_time(self, mock_run):
        before = time.time()

        def side_effect(*args, **kwargs):
            if args[0] == "log":
                return (True, "abc1234 some commit")
            if args[0] == "push":
                return (True, "ok")
            return (True, "")

        mock_run.side_effect = side_effect
        git_ops.push()
        assert git_ops._last_push_time >= before

    @patch("git_ops._run_git")
    def test_push_fails_then_rebase_and_push_succeed(self, mock_run):
        call_sequence = []

        def side_effect(*args, **kwargs):
            call_sequence.append(args[0])
            if args[0] == "log":
                return (True, "abc commit")
            if args[0] == "push":
                if call_sequence.count("push") == 1:
                    return (False, "rejected: non-fast-forward")
                return (True, "pushed")
            if args[0] == "pull":
                return (True, "rebased")
            return (True, "")

        mock_run.side_effect = side_effect
        ok, detail = git_ops.push()
        assert ok is True
        assert "rebase" in detail.lower()

    @patch("git_ops._run_git")
    def test_push_fails_rebase_fails(self, mock_run):
        def side_effect(*args, **kwargs):
            if args[0] == "log":
                return (True, "abc commit")
            if args[0] == "push":
                return (False, "rejected")
            if args[0] == "pull":
                return (False, "rebase conflict")
            return (True, "")

        mock_run.side_effect = side_effect
        ok, detail = git_ops.push()
        assert ok is False
        assert "rebase also failed" in detail.lower()

    @patch("git_ops._run_git")
    def test_push_fails_rebase_ok_second_push_fails(self, mock_run):
        push_count = [0]

        def side_effect(*args, **kwargs):
            if args[0] == "log":
                return (True, "abc commit")
            if args[0] == "push":
                push_count[0] += 1
                if push_count[0] == 1:
                    return (False, "rejected")
                return (False, "still rejected")
            if args[0] == "pull":
                return (True, "rebased ok")
            return (True, "")

        mock_run.side_effect = side_effect
        ok, detail = git_ops.push()
        assert ok is False
        assert "failed after rebase" in detail.lower()

    @patch("git_ops._run_git")
    def test_cooldown_expired(self, mock_run):
        """After cooldown expires, push should proceed."""
        git_ops._last_push_time = time.time() - git_ops._PUSH_COOLDOWN - 1
        mock_run.return_value = (True, "")  # nothing to push
        ok, detail = git_ops.push()
        assert mock_run.called

    @patch("git_ops._run_git")
    def test_push_rebase_success_updates_last_push_time(self, mock_run):
        before = time.time()
        push_count = [0]

        def side_effect(*args, **kwargs):
            if args[0] == "log":
                return (True, "abc commit")
            if args[0] == "push":
                push_count[0] += 1
                if push_count[0] == 1:
                    return (False, "rejected")
                return (True, "pushed")
            if args[0] == "pull":
                return (True, "rebased")
            return (True, "")

        mock_run.side_effect = side_effect
        git_ops.push()
        assert git_ops._last_push_time >= before


# =====================================================================
# 7. commit_and_push
# =====================================================================

class TestCommitAndPush:
    """Tests for commit_and_push(message, files) -> (bool, str)."""

    @patch("git_ops.push")
    @patch("git_ops.commit")
    def test_commit_fails_no_push(self, mock_commit, mock_push):
        mock_commit.return_value = (False, "Commit failed: error")
        ok, detail = git_ops.commit_and_push(message="test", files=["a.dart"])
        assert ok is False
        assert "Commit failed" in detail
        mock_push.assert_not_called()

    @patch("git_ops.push")
    @patch("git_ops.commit")
    def test_nothing_to_commit_no_push(self, mock_commit, mock_push):
        mock_commit.return_value = (True, "Nothing to commit — working tree clean")
        ok, detail = git_ops.commit_and_push()
        assert ok is True
        assert "Nothing to commit" in detail
        mock_push.assert_not_called()

    @patch("git_ops.push")
    @patch("git_ops.commit")
    def test_commit_and_push_success(self, mock_commit, mock_push):
        mock_commit.return_value = (True, "Committed: feat: update")
        mock_push.return_value = (True, "Pushed to origin/main")
        ok, detail = git_ops.commit_and_push(message="feat: update", files=["a.dart"])
        assert ok is True
        assert "Committed" in detail
        assert "Pushed" in detail
        assert " | " in detail

    @patch("git_ops.push")
    @patch("git_ops.commit")
    def test_commit_ok_push_fails(self, mock_commit, mock_push):
        mock_commit.return_value = (True, "Committed: feat: update")
        mock_push.return_value = (False, "Push failed: network error")
        ok, detail = git_ops.commit_and_push(files=["a.dart"])
        assert ok is False
        assert "Committed" in detail
        assert "Push failed" in detail

    @patch("git_ops.push")
    @patch("git_ops.commit")
    def test_passes_message_and_files_to_commit(self, mock_commit, mock_push):
        mock_commit.return_value = (True, "Nothing to commit")
        git_ops.commit_and_push(message="my msg", files=["x.py"])
        mock_commit.assert_called_once_with("my msg", ["x.py"])


# =====================================================================
# 8. sync_memory
# =====================================================================

class TestSyncMemory:
    """Tests for sync_memory() -> (bool, str)."""

    @patch("git_ops.commit_and_push")
    @patch("git_ops.get_changed_files")
    def test_only_memory_files(self, mock_get, mock_cap):
        mock_get.return_value = [
            "memory/claude/notes.md",
            "memory/gemini/plan.md",
            "lib/main.dart",
            "tools/buildteam/bot.py",
        ]
        mock_cap.return_value = (True, "Committed and pushed")
        ok, detail = git_ops.sync_memory()
        assert ok is True
        # commit_and_push should only get memory files
        commit_files = mock_cap.call_args[1]["files"]
        assert "memory/claude/notes.md" in commit_files
        assert "memory/gemini/plan.md" in commit_files
        assert "lib/main.dart" not in commit_files
        assert "tools/buildteam/bot.py" not in commit_files

    @patch("git_ops.commit_and_push")
    @patch("git_ops.get_changed_files")
    def test_no_memory_files(self, mock_get, mock_cap):
        mock_get.return_value = ["lib/main.dart", "tools/buildteam/bot.py"]
        ok, detail = git_ops.sync_memory()
        assert ok is True
        assert "clean" in detail.lower()
        mock_cap.assert_not_called()

    @patch("git_ops.commit_and_push")
    @patch("git_ops.get_changed_files")
    def test_empty_changed_files(self, mock_get, mock_cap):
        mock_get.return_value = []
        ok, detail = git_ops.sync_memory()
        assert ok is True
        assert "clean" in detail.lower()
        mock_cap.assert_not_called()

    @patch("git_ops.commit_and_push")
    @patch("git_ops.get_changed_files")
    def test_commit_message_format(self, mock_get, mock_cap):
        mock_get.return_value = ["memory/claude/notes.md", "memory/gemini/plan.md"]
        mock_cap.return_value = (True, "ok")
        git_ops.sync_memory()
        msg = mock_cap.call_args[1]["message"]
        assert "docs(memory)" in msg
        assert "auto-sync" in msg
        assert "2 file(s)" in msg

    @patch("git_ops.commit_and_push")
    @patch("git_ops.get_changed_files")
    def test_single_memory_file_count(self, mock_get, mock_cap):
        mock_get.return_value = ["memory/rules.md"]
        mock_cap.return_value = (True, "ok")
        git_ops.sync_memory()
        msg = mock_cap.call_args[1]["message"]
        assert "1 file(s)" in msg


# =====================================================================
# 9. sync_all
# =====================================================================

class TestSyncAll:
    """Tests for sync_all() -> (bool, str)."""

    @patch("git_ops.commit_and_push")
    @patch("git_ops.get_changed_files")
    def test_no_changed_files(self, mock_get, mock_cap):
        mock_get.return_value = []
        ok, detail = git_ops.sync_all()
        assert ok is True
        assert "clean" in detail.lower()
        mock_cap.assert_not_called()

    @patch("git_ops.commit_and_push")
    @patch("git_ops.get_changed_files")
    def test_has_changes_commits_and_pushes(self, mock_get, mock_cap):
        mock_get.return_value = ["lib/main.dart", "memory/notes.md"]
        mock_cap.return_value = (True, "Committed and pushed")
        ok, detail = git_ops.sync_all()
        assert ok is True
        mock_cap.assert_called_once()
        files = mock_cap.call_args[1]["files"]
        assert "lib/main.dart" in files
        assert "memory/notes.md" in files

    @patch("git_ops.commit_and_push")
    @patch("git_ops.get_changed_files")
    def test_commit_and_push_failure_propagates(self, mock_get, mock_cap):
        mock_get.return_value = ["lib/a.dart"]
        mock_cap.return_value = (False, "Push failed: network")
        ok, detail = git_ops.sync_all()
        assert ok is False
        assert "Push failed" in detail

    @patch("git_ops.commit_and_push")
    @patch("git_ops.get_changed_files")
    def test_no_custom_message(self, mock_get, mock_cap):
        """sync_all does not pass a custom message, letting commit_and_push auto-generate."""
        mock_get.return_value = ["lib/a.dart"]
        mock_cap.return_value = (True, "ok")
        git_ops.sync_all()
        # message arg should not be provided (or be None)
        call_kwargs = mock_cap.call_args[1]
        assert "message" not in call_kwargs or call_kwargs.get("message") is None


# =====================================================================
# 10. _run_git (integration-level, not mocked)
# =====================================================================

class TestRunGit:
    """Tests for _run_git internals — mock subprocess.run directly."""

    @patch("git_ops.subprocess.run")
    def test_success(self, mock_subproc):
        mock_subproc.return_value.returncode = 0
        mock_subproc.return_value.stdout = "output"
        mock_subproc.return_value.stderr = ""
        ok, output = git_ops._run_git("status")
        assert ok is True
        assert output == "output"

    @patch("git_ops.subprocess.run")
    def test_failure(self, mock_subproc):
        mock_subproc.return_value.returncode = 1
        mock_subproc.return_value.stdout = ""
        mock_subproc.return_value.stderr = "error msg"
        ok, output = git_ops._run_git("push")
        assert ok is False
        assert "error msg" in output

    @patch("git_ops.subprocess.run")
    def test_timeout(self, mock_subproc):
        import subprocess as sp
        mock_subproc.side_effect = sp.TimeoutExpired(cmd="git", timeout=30)
        ok, output = git_ops._run_git("status")
        assert ok is False
        assert "timed out" in output.lower()

    @patch("git_ops.subprocess.run")
    def test_exception(self, mock_subproc):
        mock_subproc.side_effect = OSError("no such file")
        ok, output = git_ops._run_git("status")
        assert ok is False
        assert "no such file" in output

    @patch("git_ops.subprocess.run")
    def test_combines_stdout_stderr(self, mock_subproc):
        mock_subproc.return_value.returncode = 0
        mock_subproc.return_value.stdout = "out\n"
        mock_subproc.return_value.stderr = "warn\n"
        ok, output = git_ops._run_git("status")
        assert ok is True
        assert "out" in output
        assert "warn" in output

    @patch("git_ops.subprocess.run")
    def test_uses_project_dir_as_default_cwd(self, mock_subproc):
        mock_subproc.return_value.returncode = 0
        mock_subproc.return_value.stdout = ""
        mock_subproc.return_value.stderr = ""
        git_ops._run_git("status")
        call_kwargs = mock_subproc.call_args[1]
        assert call_kwargs["cwd"] == git_ops.PROJECT_DIR

    @patch("git_ops.subprocess.run")
    def test_custom_cwd(self, mock_subproc):
        mock_subproc.return_value.returncode = 0
        mock_subproc.return_value.stdout = ""
        mock_subproc.return_value.stderr = ""
        git_ops._run_git("status", cwd="/tmp")
        call_kwargs = mock_subproc.call_args[1]
        assert call_kwargs["cwd"] == "/tmp"

    @patch("git_ops.subprocess.run")
    def test_passes_correct_command(self, mock_subproc):
        mock_subproc.return_value.returncode = 0
        mock_subproc.return_value.stdout = ""
        mock_subproc.return_value.stderr = ""
        git_ops._run_git("commit", "-m", "test msg")
        call_args = mock_subproc.call_args[0][0]
        assert call_args == ["git", "commit", "-m", "test msg"]
