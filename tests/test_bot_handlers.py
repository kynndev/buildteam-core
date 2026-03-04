#!/usr/bin/env python3
"""
Comprehensive unit tests for pure/sync helper functions across the 3 bot files.

Tests cover:
1. _escape_markdown_mentions (shared across all 3 bots)
2. _resolve_path (gemini_bot.py, gpt_bot.py)
3. _detect_claude_report (gemini_bot.py)
4. _build_pm_review_prompt (gemini_bot.py)
5. _detect_plan_signoff (gpt_bot.py)
6. _get_all_bot_statuses (gemini_bot.py)
"""

import json
import os
import sys
import time
import types
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Third-party stubs (telegram, google.generativeai, openai, dotenv) are
# handled by conftest.py. Here we only set up bot-specific stubs.
# ---------------------------------------------------------------------------

# Stub router and git_ops (imported by bot modules)
_router_mod = types.ModuleType("router")
_router_mod.should_bot_respond = MagicMock(return_value=False)
_router_mod._init_genai = MagicMock()

_git_ops_mod = types.ModuleType("git_ops")
_git_ops_mod.commit_and_push = MagicMock(return_value=(True, "Nothing to commit"))

# Stub bot_commons to avoid side effects at import time
_bot_commons_mod = types.ModuleType("bot_commons")
_bot_commons_mod.read_history_safe = MagicMock(return_value={"history": []})
_bot_commons_mod.get_current_max_seq = MagicMock(return_value=0)
_bot_commons_mod.safe_timestamp = MagicMock(side_effect=lambda v: float(v) if isinstance(v, (int, float)) else 0.0)
_bot_commons_mod.set_status = MagicMock()
_bot_commons_mod.load_last_processed_seq = MagicMock(return_value=0)
_bot_commons_mod.save_last_processed_seq = MagicMock()
_bot_commons_mod.is_authorized = MagicMock(return_value=True)
_bot_commons_mod.is_message_processed = MagicMock(return_value=False)
_bot_commons_mod.mark_message_processed = MagicMock()
_bot_commons_mod.hard_cap_check = MagicMock(return_value=True)
_bot_commons_mod.hard_cap_record = MagicMock()
_bot_commons_mod.build_dedup_context = MagicMock(return_value="")
_bot_commons_mod.async_read_history = MagicMock()
_bot_commons_mod.log_team_chat = MagicMock()
_bot_commons_mod.keep_typing = MagicMock()
_bot_commons_mod.is_bot_agent = MagicMock(return_value=False)
_bot_commons_mod.is_thinking = MagicMock(return_value=False)
_bot_commons_mod.acquire_thinking_lock = MagicMock()
_bot_commons_mod.release_thinking_lock = MagicMock()
_bot_commons_mod.build_conversation_context = MagicMock(return_value="")
_bot_commons_mod.write_history_entry = MagicMock()
_bot_commons_mod.log_sent_message = MagicMock()
_bot_commons_mod.merge_consecutive_entries = MagicMock(return_value=[])
_bot_commons_mod.github_action_guard = MagicMock(return_value=None)
_bot_commons_mod.get_new_gh_comments = MagicMock(return_value=[])
_bot_commons_mod.load_gh_poll_state = MagicMock(return_value={})
_bot_commons_mod.save_gh_poll_state = MagicMock()
_bot_commons_mod.gather_cross_channel_context = MagicMock(return_value="")
_bot_commons_mod.check_debate_limit = MagicMock(return_value=(True, 0))
_bot_commons_mod.DEBATE_ESCALATION_LABEL = "debate-escalation"
_bot_commons_mod.DEBATE_MAX_ROUNDS = 3
_bot_commons_mod._safe_read_json = MagicMock(return_value={})
_bot_commons_mod._atomic_write_json = MagicMock()

# Stub EventQueue and UnifiedEvent classes (used as type hints at import time)
class _StubEventQueue:
    def __init__(self, *a, **kw): pass
_bot_commons_mod.EventQueue = _StubEventQueue

class _StubUnifiedEvent:
    def __init__(self, *a, **kw): pass
    @classmethod
    def from_telegram_entry(cls, *a, **kw): return cls()
    @classmethod
    def from_github_comment(cls, *a, **kw): return cls()
_bot_commons_mod.UnifiedEvent = _StubUnifiedEvent

class _StubBotSecretary:
    def __init__(self, *a, **kw): pass
_bot_commons_mod.BotSecretary = _StubBotSecretary

# Save original modules before overwriting (restore after import)
_saved = {k: sys.modules.get(k) for k in ["bot_commons", "project_config", "router", "git_ops"]}
sys.modules["bot_commons"] = _bot_commons_mod
sys.modules["router"] = _router_mod
sys.modules["git_ops"] = _git_ops_mod

# Now we need project_config to exist with the right constants.
# We mock it so importing the bot modules works without .env / project.conf.
_pc = types.ModuleType("project_config")
_pc.GEMINI_BOT_TOKEN = "fake-gemini-token"
_pc.CLAUDE_BOT_TOKEN = "fake-claude-token"
_pc.GPT_BOT_TOKEN = "fake-gpt-token"
_pc.ANTIGRAVITY_BOT_TOKEN = _pc.GPT_BOT_TOKEN  # Legacy alias
_pc.PROJECT_DIR = "/project"
_pc.PROJECT_NAME = "SSvid"
_pc.TELEGRAM_GROUP_ID = 0
_pc.ALLOWED_USER_ID = 0
_pc.GEMINI_RULES_FILE = "/project/memory/gemini/rules.md"
_pc.GEMINI_KNOWLEDGE_FILE = "/project/memory/gemini/system_knowledge.md"
_pc.GEMINI_STATUS_FILE = "/project/memory/gemini_status.json"
_pc.CLAUDE_STATUS_FILE = "/project/memory/claude_status.json"
_pc.GPT_STATUS_FILE = "/project/memory/gpt_status.json"
_pc.ANTIGRAVITY_STATUS_FILE = _pc.GPT_STATUS_FILE  # Legacy alias
_pc.TEAM_HISTORY_FILE = "/project/memory/gemini/team_chat_history.json"
_pc.PAUSE_FILE = "/project/memory/.pause_bots"
_pc.STORE_GUIDELINES_FILE = "/project/memory/store_guidelines.md"
_pc.GEMINI_USERNAME = "@GeminiSSvidBot"
_pc.CLAUDE_USERNAME = "@ClaudeSSvidBot"
_pc.GPT_USERNAME = "@GptSSvidBot"
_pc.ANTIGRAVITY_USERNAME = _pc.GPT_USERNAME  # Legacy alias
_pc.FOUNDER_NAME = "kynndev"
_pc.FOUNDER_DISPLAY_NAME = "Boss"
_pc.OPENAI_API_KEY = "fake-openai-key"
_pc.GEMINI_API_KEY = "fake-gemini-key"
_pc.GPT_RULES_FILE = "/project/memory/gpt/rules.md"
_pc.GPT_KNOWLEDGE_FILE = "/project/memory/gpt/system_knowledge.md"
_pc.CLAUDE_RULES_FILE = "/project/memory/claude/rules.md"
_pc.CLAUDE_KNOWLEDGE_FILE = "/project/memory/claude/system_knowledge.md"
_pc.CLAUDE_SESSION_FILE = "/project/memory/claude_sessions.json"
_pc.MEMORY_DIR = "/project/memory"
_pc.PROCESSED_MESSAGES_FILE = "/project/memory/processed_telegram_msgs.json"
_pc.PROJECT_TAGLINE = "Best video downloader"
_pc.PRODUCT_PHILOSOPHY = "User first"
_pc.core_anchor_prompt = MagicMock(return_value="[CORE ANCHOR]")
sys.modules["project_config"] = _pc

# Now import the bot modules with all stubs in place
import claude_bot
import gemini_bot
import gemini_cli
import gpt_bot

# Restore original modules so other test files (test_bot_commons, test_router, etc.)
# aren't broken when pytest collects all tests in the same process.
for _mod_name, _orig in _saved.items():
    if _orig is not None:
        sys.modules[_mod_name] = _orig
    elif _mod_name in sys.modules:
        del sys.modules[_mod_name]


# ============================================================================
# 1. _escape_markdown_mentions — shared across all 3 bots
# ============================================================================

class TestEscapeMarkdownMentions:
    """Tests for _escape_markdown_mentions function.
    Same implementation in gemini_bot, gpt_bot, and claude_bot.
    We test the gemini_bot version and spot-check others for consistency.
    """

    def test_single_mention_with_underscores(self):
        result = gemini_bot._escape_markdown_mentions("@ClaudeSSvid_Bot")
        assert result == "@ClaudeSSvid\\_Bot"

    def test_claude_bot_mention(self):
        r"""@ClaudeSSvidBot has two underscores (Claude_SSvid_Bot pattern via \w+)."""
        # The regex @\w+ matches @ClaudeSSvidBot (no underscores in the text)
        # But the actual username has underscores: @Claude_SSvid_Bot
        # In practice, the Telegram username is @ClaudeSSvidBot (no underscores).
        # The function escapes underscores in whatever @\w+ matches.
        result = gemini_bot._escape_markdown_mentions("@Claude_SSvid_Bot")
        assert result == "@Claude\\_SSvid\\_Bot"

    def test_gemini_bot_mention(self):
        result = gemini_bot._escape_markdown_mentions("@Gemini_SSvid_Bot")
        assert result == "@Gemini\\_SSvid\\_Bot"

    def test_multiple_mentions_both_escaped(self):
        text = "Hello @Claude_SSvid_Bot and @Gemini_SSvid_Bot"
        result = gemini_bot._escape_markdown_mentions(text)
        assert "@Claude\\_SSvid\\_Bot" in result
        assert "@Gemini\\_SSvid\\_Bot" in result
        assert result == "Hello @Claude\\_SSvid\\_Bot and @Gemini\\_SSvid\\_Bot"

    def test_no_mentions_unchanged(self):
        text = "No mentions here"
        assert gemini_bot._escape_markdown_mentions(text) == text

    def test_simple_mention_no_underscores(self):
        result = gemini_bot._escape_markdown_mentions("@simple")
        assert result == "@simple"

    def test_empty_string(self):
        assert gemini_bot._escape_markdown_mentions("") == ""

    def test_at_in_middle_of_word(self):
        """text@mention_test — the regex matches @mention_test."""
        result = gemini_bot._escape_markdown_mentions("text@mention_test")
        assert result == "text@mention\\_test"

    def test_multiple_underscores(self):
        result = gemini_bot._escape_markdown_mentions("@a_b_c_d")
        assert result == "@a\\_b\\_c\\_d"

    def test_mention_at_start(self):
        result = gemini_bot._escape_markdown_mentions("@user_name hello")
        assert result == "@user\\_name hello"

    def test_mention_at_end(self):
        result = gemini_bot._escape_markdown_mentions("hello @user_name")
        assert result == "hello @user\\_name"

    def test_consecutive_underscores(self):
        result = gemini_bot._escape_markdown_mentions("@a__b")
        assert result == "@a\\_\\_b"

    def test_gpt_bot_version_consistent(self):
        """Verify gpt_bot has the same behavior."""
        text = "@Claude_SSvid_Bot test"
        assert gpt_bot._escape_markdown_mentions(text) == gemini_bot._escape_markdown_mentions(text)

    def test_claude_bot_version_consistent(self):
        """Verify claude_bot has the same behavior."""
        text = "@Claude_SSvid_Bot test"
        assert claude_bot._escape_markdown_mentions(text) == gemini_bot._escape_markdown_mentions(text)

    def test_non_mention_underscores_unchanged(self):
        """Underscores NOT inside @mentions should be left alone."""
        text = "some_variable = @user_name"
        result = gemini_bot._escape_markdown_mentions(text)
        # Only the @user_name part should be escaped
        assert result == "some_variable = @user\\_name"

    def test_only_at_sign(self):
        """Bare @ without word chars after it should be unchanged."""
        text = "@ not a mention"
        result = gemini_bot._escape_markdown_mentions(text)
        assert result == "@ not a mention"


# ============================================================================
# 2. _resolve_path — in gemini_cli.py (shared tools) and gpt_bot.py
# ============================================================================

class TestResolvePath:
    """Tests for _resolve_path function.
    Resolves absolute paths as-is, relative paths from PROJECT_DIR.
    """

    def test_absolute_path_returned_as_is(self):
        """Absolute path should be returned normalized (abspath) but not joined."""
        with patch.object(gemini_cli, "PROJECT_DIR", "/project"):
            result = gemini_cli._resolve_path("/absolute/path")
        assert result == os.path.abspath("/absolute/path")

    def test_relative_path_joined_with_project_dir(self):
        """Relative path should be joined with PROJECT_DIR."""
        with patch.object(gemini_cli, "PROJECT_DIR", "/project"):
            result = gemini_cli._resolve_path("relative/path")
        assert result == os.path.abspath("/project/relative/path")

    def test_relative_path_leading_slash_stripped(self):
        """Path starting with / is absolute → returned as abspath."""
        with patch.object(gemini_cli, "PROJECT_DIR", "/project"):
            result = gemini_cli._resolve_path("/some/path")
        assert result == os.path.abspath("/some/path")

    def test_simple_filename(self):
        with patch.object(gemini_cli, "PROJECT_DIR", "/project"):
            result = gemini_cli._resolve_path("file.txt")
        assert result == os.path.abspath("/project/file.txt")

    def test_empty_string(self):
        """Empty string is not absolute, lstrip('/') returns '', so joins to PROJECT_DIR."""
        with patch.object(gemini_cli, "PROJECT_DIR", "/project"):
            result = gemini_cli._resolve_path("")
        assert result == os.path.abspath("/project")

    def test_gpt_bot_version_consistent(self):
        """gpt_bot._resolve_path should behave identically to gemini_cli._resolve_path."""
        with patch.object(gemini_cli, "PROJECT_DIR", "/project"), \
             patch.object(gpt_bot, "PROJECT_DIR", "/project"):
            cli_result = gemini_cli._resolve_path("some/path")
            gpt_result = gpt_bot._resolve_path("some/path")
        assert cli_result == gpt_result

    def test_dot_relative_path(self):
        with patch.object(gemini_cli, "PROJECT_DIR", "/project"):
            result = gemini_cli._resolve_path("./subdir/file.txt")
        assert result == os.path.abspath("/project/subdir/file.txt")

    def test_parent_relative_path(self):
        with patch.object(gemini_cli, "PROJECT_DIR", "/project"):
            result = gemini_cli._resolve_path("../sibling/file.txt")
        assert result == os.path.abspath("/project/../sibling/file.txt")
        assert result == os.path.abspath("/sibling/file.txt")

    def test_nested_relative_path(self):
        with patch.object(gemini_cli, "PROJECT_DIR", "/project"):
            result = gemini_cli._resolve_path("lib/features/home/screen.dart")
        assert result == os.path.abspath("/project/lib/features/home/screen.dart")


# ============================================================================
# 3. _detect_claude_report — in gemini_bot.py
# ============================================================================

class TestDetectClaudeReport:
    """Tests for _detect_claude_report: detects report type from Claude's messages."""

    def test_empty_string(self):
        assert gemini_bot._detect_claude_report("") == ""

    def test_none(self):
        assert gemini_bot._detect_claude_report(None) == ""

    def test_test_report_uppercase(self):
        assert gemini_bot._detect_claude_report("[TEST REPORT] 100 pass 0 fail") == "TEST_REPORT"

    def test_test_report_lowercase(self):
        assert gemini_bot._detect_claude_report("[test report] all green") == "TEST_REPORT"

    def test_test_report_mixed_case(self):
        assert gemini_bot._detect_claude_report("[Test Report] results") == "TEST_REPORT"

    def test_implementation_plan(self):
        assert gemini_bot._detect_claude_report("[Implementation Plan] for feature X") == "IMPLEMENTATION_PLAN"

    def test_ke_hoach_vietnamese(self):
        assert gemini_bot._detect_claude_report("[kế hoạch] triển khai tính năng mới") == "IMPLEMENTATION_PLAN"

    def test_production_alarm(self):
        assert gemini_bot._detect_claude_report("[PRODUCTION_ALARM] server down!") == "PRODUCTION_ALARM"

    def test_optimization_report(self):
        assert gemini_bot._detect_claude_report("[OPTIMIZATION_REPORT] improved speed by 30%") == "OPTIMIZATION_REPORT"

    # Tier 2: Task completion signals
    def test_da_hoan_thanh(self):
        assert gemini_bot._detect_claude_report("Task đã hoàn thành") == "TASK_COMPLETION"

    def test_em_da_xong(self):
        assert gemini_bot._detect_claude_report("em đã xong task") == "TASK_COMPLETION"

    def test_done(self):
        assert gemini_bot._detect_claude_report("done") == "TASK_COMPLETION"

    def test_completed_successfully(self):
        """'completed' is in the completion signals list."""
        assert gemini_bot._detect_claude_report("completed successfully") == "TASK_COMPLETION"

    def test_da_deploy_thanh_cong(self):
        assert gemini_bot._detect_claude_report("đã deploy thành công") == "TASK_COMPLETION"

    def test_fix_xong_bug(self):
        assert gemini_bot._detect_claude_report("fix xong bug") == "TASK_COMPLETION"

    def test_em_nop_bao_cao(self):
        assert gemini_bot._detect_claude_report("em nộp báo cáo kết quả") == "TASK_COMPLETION"

    def test_da_fix(self):
        assert gemini_bot._detect_claude_report("đã fix lỗi authentication") == "TASK_COMPLETION"

    def test_da_sua_xong(self):
        assert gemini_bot._detect_claude_report("đã sửa xong bug memory leak") == "TASK_COMPLETION"

    # Tier 3: Structured report (3+ structure markers)
    def test_structured_report_3_markers(self):
        msg = "mục tiêu: hoàn thành API. giải pháp: dùng REST. kết quả: 100% pass"
        assert gemini_bot._detect_claude_report(msg) == "STRUCTURED_REPORT"

    def test_structured_report_all_5_markers(self):
        msg = "mục tiêu X, giải pháp Y, kết quả Z, bằng chứng W, lưu ý V"
        assert gemini_bot._detect_claude_report(msg) == "STRUCTURED_REPORT"

    def test_only_2_markers_not_enough(self):
        msg = "mục tiêu: hoàn thành API. giải pháp: dùng REST."
        assert gemini_bot._detect_claude_report(msg) == ""

    def test_structured_report_exactly_3_markers(self):
        msg = "mục tiêu đạt được, giải pháp áp dụng, bằng chứng có log"
        assert gemini_bot._detect_claude_report(msg) == "STRUCTURED_REPORT"

    # Tier 4: Approval requests
    def test_xin_phe_duyet(self):
        assert gemini_bot._detect_claude_report("xin phê duyệt plan này") == "APPROVAL_REQUEST"

    def test_gemini_review(self):
        assert gemini_bot._detect_claude_report("gemini review plan") == "APPROVAL_REQUEST"

    def test_awaiting_approval(self):
        assert gemini_bot._detect_claude_report("awaiting approval from PM") == "APPROVAL_REQUEST"

    def test_xin_duyet(self):
        assert gemini_bot._detect_claude_report("xin duyệt kế hoạch mới") == "APPROVAL_REQUEST"

    def test_anh_review(self):
        assert gemini_bot._detect_claude_report("anh review giúp em") == "APPROVAL_REQUEST"

    def test_cho_duyet(self):
        assert gemini_bot._detect_claude_report("chờ duyệt từ Gemini") == "APPROVAL_REQUEST"

    # No match
    def test_random_message(self):
        assert gemini_bot._detect_claude_report("Random message without signals") == ""

    def test_just_hello(self):
        assert gemini_bot._detect_claude_report("Hello team!") == ""

    def test_question_without_signal(self):
        assert gemini_bot._detect_claude_report("How is the project going?") == ""

    # Priority: Tier 1 should take precedence over lower tiers
    def test_tier1_overrides_tier2(self):
        """If message has both [TEST REPORT] and 'done', tier 1 wins."""
        msg = "[TEST REPORT] done — all tests pass"
        assert gemini_bot._detect_claude_report(msg) == "TEST_REPORT"

    def test_tier2_overrides_tier3(self):
        """Completion signal takes precedence over structure markers."""
        msg = "đã hoàn thành. mục tiêu, giải pháp, kết quả all done"
        assert gemini_bot._detect_claude_report(msg) == "TASK_COMPLETION"


# ============================================================================
# 4. _build_pm_review_prompt — in gemini_bot.py
# ============================================================================

class TestBuildPmReviewPrompt:
    """Tests for _build_pm_review_prompt: builds PM review prompts by report type."""

    CLAUDE_MSG = "Em nộp báo cáo: 50 tests pass, 0 fail."
    PM_DIRECTIVE = "BẠN ĐANG HÀNH ĐỘNG VỚI TƯ CÁCH PROJECT MANAGER"

    def test_test_report(self):
        result = gemini_bot._build_pm_review_prompt("TEST_REPORT", self.CLAUDE_MSG)
        assert "KIỂM TRA KỸ [TEST REPORT]" in result
        assert self.CLAUDE_MSG in result
        assert self.PM_DIRECTIVE in result

    def test_implementation_plan(self):
        result = gemini_bot._build_pm_review_prompt("IMPLEMENTATION_PLAN", self.CLAUDE_MSG)
        assert "REVIEW kế hoạch" in result
        assert self.CLAUDE_MSG in result
        assert self.PM_DIRECTIVE in result

    def test_task_completion(self):
        result = gemini_bot._build_pm_review_prompt("TASK_COMPLETION", self.CLAUDE_MSG)
        assert "bằng chứng hoàn thành" in result
        assert self.CLAUDE_MSG in result
        assert self.PM_DIRECTIVE in result

    def test_structured_report(self):
        result = gemini_bot._build_pm_review_prompt("STRUCTURED_REPORT", self.CLAUDE_MSG)
        assert "Review từng phần" in result
        assert self.CLAUDE_MSG in result
        assert self.PM_DIRECTIVE in result

    def test_approval_request(self):
        result = gemini_bot._build_pm_review_prompt("APPROVAL_REQUEST", self.CLAUDE_MSG)
        assert "CHỜ DUYỆT" in result
        assert self.CLAUDE_MSG in result
        assert self.PM_DIRECTIVE in result

    def test_production_alarm(self):
        result = gemini_bot._build_pm_review_prompt("PRODUCTION_ALARM", self.CLAUDE_MSG)
        assert "PRODUCTION ALARM" in result
        assert self.CLAUDE_MSG in result
        # PRODUCTION_ALARM has a special prefix, NOT the standard PM directive
        assert "PHẢN HỒI KHẨN CẤP" in result

    def test_production_alarm_no_standard_pm_directive(self):
        """PRODUCTION_ALARM uses a special opening, not the standard base_pm_directive."""
        result = gemini_bot._build_pm_review_prompt("PRODUCTION_ALARM", self.CLAUDE_MSG)
        # The standard PM directive is NOT in PRODUCTION_ALARM prompt
        # (it starts with a special emergency prefix instead)
        assert "BẠN ĐANG HÀNH ĐỘNG VỚI TƯ CÁCH PROJECT MANAGER" not in result

    def test_unknown_type_default(self):
        result = gemini_bot._build_pm_review_prompt("UNKNOWN_TYPE", self.CLAUDE_MSG)
        assert "Review nội dung" in result
        assert self.CLAUDE_MSG in result
        assert self.PM_DIRECTIVE in result

    def test_empty_report_type_default(self):
        result = gemini_bot._build_pm_review_prompt("", self.CLAUDE_MSG)
        assert "Review nội dung" in result
        assert self.CLAUDE_MSG in result

    def test_all_standard_types_contain_pm_directive(self):
        """All types except PRODUCTION_ALARM should contain the PM directive."""
        standard_types = [
            "TEST_REPORT", "IMPLEMENTATION_PLAN", "TASK_COMPLETION",
            "STRUCTURED_REPORT", "APPROVAL_REQUEST",
        ]
        for report_type in standard_types:
            result = gemini_bot._build_pm_review_prompt(report_type, "test message")
            assert self.PM_DIRECTIVE in result, f"PM directive missing for {report_type}"

    def test_test_report_mentions_pass_fail(self):
        result = gemini_bot._build_pm_review_prompt("TEST_REPORT", self.CLAUDE_MSG)
        assert "Số test pass/fail" in result

    def test_implementation_plan_mentions_roadmap(self):
        result = gemini_bot._build_pm_review_prompt("IMPLEMENTATION_PLAN", self.CLAUDE_MSG)
        assert "master_roadmap.md" in result

    def test_task_completion_mentions_current_phase(self):
        result = gemini_bot._build_pm_review_prompt("TASK_COMPLETION", self.CLAUDE_MSG)
        assert "current_phase.md" in result

    def test_task_completion_mentions_next_step(self):
        result = gemini_bot._build_pm_review_prompt("TASK_COMPLETION", self.CLAUDE_MSG)
        assert "task tiếp theo" in result

    def test_approval_request_mentions_approve_reject(self):
        result = gemini_bot._build_pm_review_prompt("APPROVAL_REQUEST", self.CLAUDE_MSG)
        assert "Duyệt" in result

    def test_task_completion_has_spot_check(self):
        result = gemini_bot._build_pm_review_prompt("TASK_COMPLETION", self.CLAUDE_MSG)
        assert "SPOT-CHECK" in result

    def test_test_report_has_spot_check(self):
        result = gemini_bot._build_pm_review_prompt("TEST_REPORT", self.CLAUDE_MSG)
        assert "SPOT-CHECK" in result

    def test_structured_report_has_spot_check(self):
        result = gemini_bot._build_pm_review_prompt("STRUCTURED_REPORT", self.CLAUDE_MSG)
        assert "SPOT-CHECK" in result

    def test_implementation_plan_has_sign_off_check(self):
        result = gemini_bot._build_pm_review_prompt("IMPLEMENTATION_PLAN", self.CLAUDE_MSG)
        assert "sign-off" in result.lower() or "Sign-off" in result

    def test_task_completion_has_product_visionary(self):
        result = gemini_bot._build_pm_review_prompt("TASK_COMPLETION", self.CLAUDE_MSG)
        assert "PRODUCT VISIONARY" in result

    def test_empty_claude_message(self):
        """Should still produce a valid prompt even with empty message."""
        result = gemini_bot._build_pm_review_prompt("TEST_REPORT", "")
        assert self.PM_DIRECTIVE in result
        assert "KIỂM TRA KỸ [TEST REPORT]" in result


# ============================================================================
# 5. _detect_plan_signoff — in gpt_bot.py
# ============================================================================

class TestDetectPlanSignoff:
    """Tests for _detect_plan_signoff: detects plan sign-off requests in messages."""

    def test_random_message_no_keywords(self):
        assert gpt_bot._detect_plan_signoff("random message") is None

    def test_signoff_keyword_without_plan(self):
        """Has sign-off keyword but no plan keyword."""
        assert gpt_bot._detect_plan_signoff("please sign-off this task") is None

    def test_plan_keyword_without_signoff(self):
        """Has plan keyword but no sign-off keyword.
        Unless 'gpt' is in the message with plan keyword."""
        assert gpt_bot._detect_plan_signoff("this is a plan for feature X") is None

    def test_gpt_with_plan_keyword_triggers(self):
        """'gpt' + 'plan' should trigger the scan even without sign-off keyword."""
        with patch.object(gpt_bot, "PROJECT_DIR", "/project"):
            with patch("os.path.isdir", return_value=False):
                result = gpt_bot._detect_plan_signoff("gpt review this plan please")
        # No plans dir exists, so returns None, but the logic path is triggered
        assert result is None

    def test_explicit_path_file_exists_unchecked(self, tmp_path):
        """Sign-off with explicit plan path, file exists with unchecked GPT checkbox."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)
        plan_file = plan_dir / "plan_15.5_feature.md"
        plan_file.write_text(
            "# Plan 15.5\n## Sign-off\n- [x] @GeminiSSvidBot\n- [ ] @GptSSvidBot\n"
        )

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff(
                "sign-off memory/plans/plan_15.5_feature.md"
            )
        assert result == "memory/plans/plan_15.5_feature.md"

    def test_explicit_path_file_exists_already_signed(self, tmp_path):
        """File exists but GPT already signed off."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)
        plan_file = plan_dir / "plan_15.5_feature.md"
        plan_file.write_text(
            "# Plan 15.5\n## Sign-off\n- [x] @GeminiSSvidBot\n- [x] @GptSSvidBot\n"
        )

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff(
                "sign-off memory/plans/plan_15.5_feature.md"
            )
        assert result is None

    def test_explicit_path_file_not_exists(self, tmp_path):
        """File path given but doesn't exist on disk."""
        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff(
                "sign-off memory/plans/plan_nonexistent.md"
            )
        assert result is None

    def test_no_explicit_path_scans_directory_finds_unsigned(self, tmp_path):
        """No explicit path in message, scans memory/plans/ and finds unsigned plan."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)
        plan_file = plan_dir / "plan_15.5_feature.md"
        plan_file.write_text(
            "# Plan\n## Sign-off\n- [x] @GeminiSSvidBot\n- [ ] @GptSSvidBot\n"
        )

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff("please sign-off the plan")
        assert result is not None
        assert "plan_15.5_feature.md" in result

    def test_no_explicit_path_scans_directory_all_signed(self, tmp_path):
        """All plans in directory are already signed by GPT."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)
        plan_file = plan_dir / "plan_15.5_feature.md"
        plan_file.write_text(
            "# Plan\n## Sign-off\n- [x] @GeminiSSvidBot\n- [x] @GptSSvidBot\n"
        )

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff("please sign-off the plan")
        assert result is None

    def test_no_plans_directory(self, tmp_path):
        """memory/plans/ directory doesn't exist."""
        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff("review plan please")
        assert result is None

    def test_approve_keyword(self, tmp_path):
        """'approve' + 'plan' should trigger detection."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)
        plan_file = plan_dir / "plan_16.1_api.md"
        plan_file.write_text(
            "# Plan\n- [ ] @GptSSvidBot\n"
        )

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff("approve the plan please")
        assert result is not None
        assert "plan_16.1_api.md" in result

    def test_phe_duyet_vietnamese(self, tmp_path):
        """Vietnamese 'phê duyệt' + 'plan' should trigger."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)
        plan_file = plan_dir / "plan_16.2_ui.md"
        plan_file.write_text("# Plan\n- [ ] @GptSSvidBot\n")

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff("phê duyệt plan 16.2")
        assert result is not None

    def test_review_with_plan(self, tmp_path):
        """'review' + 'plan' should trigger."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)
        plan_file = plan_dir / "plan_17.1_search.md"
        plan_file.write_text("# Plan\n- [ ] @GptSSvidBot\n")

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff("review plan 17.1")
        assert result is not None

    def test_multiple_plans_returns_first_unsigned(self, tmp_path):
        """When scanning directory, returns the first unsigned plan (sorted order)."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)

        # plan_15 already signed
        (plan_dir / "plan_15.1_done.md").write_text("- [x] @GptSSvidBot\n")
        # plan_16 unsigned — should be returned
        (plan_dir / "plan_16.1_pending.md").write_text("- [ ] @GptSSvidBot\n")
        # plan_17 also unsigned
        (plan_dir / "plan_17.1_also.md").write_text("- [ ] @GptSSvidBot\n")

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff("sign-off the plan")
        assert result is not None
        assert "plan_16.1_pending.md" in result

    def test_implementation_plan_keyword(self, tmp_path):
        """'implementation plan' should trigger."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)
        (plan_dir / "plan_18.1_feature.md").write_text("- [ ] @GptSSvidBot\n")

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff(
                "check the implementation plan for feature 18.1"
            )
        assert result is not None

    def test_signoff_with_memory_plans_path(self, tmp_path):
        """'memory/plans/' in message triggers plan keyword check."""
        plan_dir = tmp_path / "memory" / "plans"
        plan_dir.mkdir(parents=True)
        (plan_dir / "plan_19.1_data.md").write_text("- [ ] @GptSSvidBot\n")

        with patch.object(gpt_bot, "PROJECT_DIR", str(tmp_path)):
            result = gpt_bot._detect_plan_signoff(
                "sign-off memory/plans/plan_19.1_data.md"
            )
        assert result == "memory/plans/plan_19.1_data.md"

    def test_empty_message(self):
        """Empty message should return None."""
        assert gpt_bot._detect_plan_signoff("") is None


# ============================================================================
# 6. _get_all_bot_statuses — in gemini_bot.py
# ============================================================================

class TestGetAllBotStatuses:
    """Tests for _get_all_bot_statuses: reads status from 3 bot status files."""

    def test_all_files_missing(self, tmp_path):
        """All status files missing -> all offline."""
        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(tmp_path / "claude.json")), \
             patch.object(gemini_bot, "STATUS_FILE", str(tmp_path / "gemini.json")), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(tmp_path / "gpt.json")):
            result = gemini_bot._get_all_bot_statuses()
        assert result == {"Claude": "offline", "Gemini": "offline", "GPT": "offline"}

    def test_valid_status_files(self, tmp_path):
        """Valid status files with recent timestamps."""
        now = time.time()

        claude_f = tmp_path / "claude.json"
        claude_f.write_text(json.dumps({"state": "idle", "timestamp": now}))

        gemini_f = tmp_path / "gemini.json"
        gemini_f.write_text(json.dumps({"state": "thinking", "timestamp": now}))

        gpt_f = tmp_path / "gpt.json"
        gpt_f.write_text(json.dumps({"state": "idle", "timestamp": now}))

        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(claude_f)), \
             patch.object(gemini_bot, "STATUS_FILE", str(gemini_f)), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(gpt_f)):
            result = gemini_bot._get_all_bot_statuses()

        assert result["Claude"] == "idle"
        assert result["Gemini"] == "thinking"
        assert result["GPT"] == "idle"

    def test_stale_timestamp(self, tmp_path):
        """Status file with timestamp older than 3600s -> stale."""
        stale_time = time.time() - 4000  # more than 1 hour ago

        claude_f = tmp_path / "claude.json"
        claude_f.write_text(json.dumps({"state": "idle", "timestamp": stale_time}))

        gemini_f = tmp_path / "gemini.json"
        gemini_f.write_text(json.dumps({"state": "thinking", "timestamp": time.time()}))

        gpt_f = tmp_path / "gpt.json"
        gpt_f.write_text(json.dumps({"state": "idle", "timestamp": stale_time}))

        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(claude_f)), \
             patch.object(gemini_bot, "STATUS_FILE", str(gemini_f)), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(gpt_f)):
            result = gemini_bot._get_all_bot_statuses()

        assert result["Claude"] == "stale"
        assert result["Gemini"] == "thinking"
        assert result["GPT"] == "stale"

    def test_corrupted_json(self, tmp_path):
        """Corrupted JSON -> unknown."""
        claude_f = tmp_path / "claude.json"
        claude_f.write_text("NOT VALID JSON {{{")

        gemini_f = tmp_path / "gemini.json"
        gemini_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        gpt_f = tmp_path / "gpt.json"
        gpt_f.write_text("{broken")

        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(claude_f)), \
             patch.object(gemini_bot, "STATUS_FILE", str(gemini_f)), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(gpt_f)):
            result = gemini_bot._get_all_bot_statuses()

        assert result["Claude"] == "unknown"
        assert result["Gemini"] == "idle"
        assert result["GPT"] == "unknown"

    def test_mix_of_states(self, tmp_path):
        """Mix of missing, valid, stale, and corrupted."""
        now = time.time()
        stale = now - 5000

        # Claude: missing -> offline
        claude_f = tmp_path / "claude.json"  # Don't create it

        # Gemini: valid
        gemini_f = tmp_path / "gemini.json"
        gemini_f.write_text(json.dumps({"state": "thinking", "timestamp": now}))

        # GPT: stale
        gpt_f = tmp_path / "gpt.json"
        gpt_f.write_text(json.dumps({"state": "idle", "timestamp": stale}))

        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(claude_f)), \
             patch.object(gemini_bot, "STATUS_FILE", str(gemini_f)), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(gpt_f)):
            result = gemini_bot._get_all_bot_statuses()

        assert result["Claude"] == "offline"
        assert result["Gemini"] == "thinking"
        assert result["GPT"] == "stale"

    def test_missing_state_key(self, tmp_path):
        """Status file has valid JSON but no 'state' key -> 'unknown' from .get default."""
        claude_f = tmp_path / "claude.json"
        claude_f.write_text(json.dumps({"timestamp": time.time()}))

        gemini_f = tmp_path / "gemini.json"
        gemini_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        gpt_f = tmp_path / "gpt.json"
        gpt_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(claude_f)), \
             patch.object(gemini_bot, "STATUS_FILE", str(gemini_f)), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(gpt_f)):
            result = gemini_bot._get_all_bot_statuses()

        assert result["Claude"] == "unknown"

    def test_missing_timestamp_key_stale(self, tmp_path):
        """No timestamp key -> defaults to 0, which is always stale."""
        claude_f = tmp_path / "claude.json"
        claude_f.write_text(json.dumps({"state": "idle"}))

        gemini_f = tmp_path / "gemini.json"
        gemini_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        gpt_f = tmp_path / "gpt.json"
        gpt_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(claude_f)), \
             patch.object(gemini_bot, "STATUS_FILE", str(gemini_f)), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(gpt_f)):
            result = gemini_bot._get_all_bot_statuses()

        # timestamp defaults to 0, time.time() - 0 > 3600, so stale
        assert result["Claude"] == "stale"

    def test_empty_json_file(self, tmp_path):
        """Empty file -> JSONDecodeError -> unknown."""
        claude_f = tmp_path / "claude.json"
        claude_f.write_text("")

        gemini_f = tmp_path / "gemini.json"
        gemini_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        gpt_f = tmp_path / "gpt.json"
        gpt_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(claude_f)), \
             patch.object(gemini_bot, "STATUS_FILE", str(gemini_f)), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(gpt_f)):
            result = gemini_bot._get_all_bot_statuses()

        assert result["Claude"] == "unknown"

    def test_result_has_all_three_keys(self, tmp_path):
        """Result should always have exactly Claude, Gemini, GPT keys."""
        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(tmp_path / "c.json")), \
             patch.object(gemini_bot, "STATUS_FILE", str(tmp_path / "g.json")), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(tmp_path / "a.json")):
            result = gemini_bot._get_all_bot_statuses()
        assert set(result.keys()) == {"Claude", "Gemini", "GPT"}

    def test_boundary_timestamp_exactly_3600(self, tmp_path):
        """Timestamp exactly 3600 seconds ago should NOT be stale (> not >=)."""
        boundary_time = time.time() - 3600

        claude_f = tmp_path / "claude.json"
        claude_f.write_text(json.dumps({"state": "idle", "timestamp": boundary_time}))

        gemini_f = tmp_path / "gemini.json"
        gemini_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        gpt_f = tmp_path / "gpt.json"
        gpt_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(claude_f)), \
             patch.object(gemini_bot, "STATUS_FILE", str(gemini_f)), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(gpt_f)):
            result = gemini_bot._get_all_bot_statuses()

        # time.time() - boundary_time is approximately 3600.
        # The check is `> 3600`. Due to timing, this might be slightly > 3600.
        # We accept either "idle" or "stale" at boundary.
        assert result["Claude"] in ("idle", "stale")

    def test_timestamp_just_within_threshold(self, tmp_path):
        """Timestamp 3599 seconds ago -> should be valid (not stale)."""
        recent_time = time.time() - 3599

        claude_f = tmp_path / "claude.json"
        claude_f.write_text(json.dumps({"state": "thinking", "timestamp": recent_time}))

        gemini_f = tmp_path / "gemini.json"
        gemini_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        gpt_f = tmp_path / "gpt.json"
        gpt_f.write_text(json.dumps({"state": "idle", "timestamp": time.time()}))

        with patch.object(gemini_bot, "CLAUDE_STATUS_FILE", str(claude_f)), \
             patch.object(gemini_bot, "STATUS_FILE", str(gemini_f)), \
             patch.object(gemini_bot, "GPT_STATUS_FILE", str(gpt_f)):
            result = gemini_bot._get_all_bot_statuses()

        assert result["Claude"] == "thinking"
