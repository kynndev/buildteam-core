"""
Tests for 7-Gate Pipeline functions in gh_ops.py and quality_gate.py.

Covers: Gate 0 (Idea Challenge), Gate 0.5 (RFC), Gate 5 (Ship Checklist),
        skip markers, milestone helper functions.
"""

import os
import sys
from unittest.mock import MagicMock, patch

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_BRIDGE_DIR = os.path.dirname(_THIS_DIR)
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)


# ===================================================================
# Gate 0: validate_idea_challenge
# ===================================================================
class TestValidateIdeaChallenge:
    """Tests for gh_ops.validate_idea_challenge()."""

    def test_none_body_returns_all_missing(self):
        from gh_ops import validate_idea_challenge
        valid, missing = validate_idea_challenge(None)
        assert valid is False
        assert len(missing) == 5

    def test_empty_body_returns_all_missing(self):
        from gh_ops import validate_idea_challenge
        valid, missing = validate_idea_challenge("")
        assert valid is False
        assert len(missing) == 5

    def test_all_sections_present(self):
        from gh_ops import validate_idea_challenge
        body = """
## Problem
Users cannot connect to VPN.

## Competitive Check
No competitor solves this.

## Effort/Impact
Size: M, Impact: High

## North Star
Aligns with faster connection.

## Kill Criteria
Abandon if <100 users affected.
"""
        valid, missing = validate_idea_challenge(body)
        assert valid is True
        assert missing == []

    def test_missing_one_section(self):
        from gh_ops import validate_idea_challenge
        body = """
## Problem
Something

## Competitive
Check done

## Effort/Impact
M/High

## North Star
Aligned
"""
        valid, missing = validate_idea_challenge(body)
        assert valid is False
        assert "kill_criteria" in missing

    def test_vietnamese_keywords_work(self):
        from gh_ops import validate_idea_challenge
        body = """
Vấn đề: users can't connect
Đối thủ: none
Effort/Impact: S/High
North Star: aligned
Kill criteria: if < 50 users
"""
        valid, missing = validate_idea_challenge(body)
        assert valid is True

    def test_case_insensitive(self):
        from gh_ops import validate_idea_challenge
        body = "PROBLEM competitive EFFORT/IMPACT NORTH STAR KILL CRITERIA"
        valid, missing = validate_idea_challenge(body)
        assert valid is True


# ===================================================================
# Gate 0.5: validate_rfc_body
# ===================================================================
class TestValidateRfcBody:
    """Tests for gh_ops.validate_rfc_body()."""

    def test_none_body_returns_all_missing(self):
        from gh_ops import validate_rfc_body
        valid, missing = validate_rfc_body(None)
        assert valid is False
        assert len(missing) == 4

    def test_empty_body_returns_all_missing(self):
        from gh_ops import validate_rfc_body
        valid, missing = validate_rfc_body("")
        assert valid is False
        assert len(missing) == 4

    def test_all_sections_present(self):
        from gh_ops import validate_rfc_body
        body = """
## Context
Why we need this.

## Approach
Use WebSockets.

## Alternatives
Could use SSE instead.

## Risks
May not work on mobile.
"""
        valid, missing = validate_rfc_body(body)
        assert valid is True
        assert missing == []

    def test_missing_risks(self):
        from gh_ops import validate_rfc_body
        body = """
## Context
Why

## Approach
How

## Alternatives
Other way
"""
        valid, missing = validate_rfc_body(body)
        assert valid is False
        assert "risks" in missing

    def test_vietnamese_keywords(self):
        from gh_ops import validate_rfc_body
        body = """
Bối cảnh: need this feature
Giải pháp: use new API
Phương án: could use old API
Rủi ro: might break
"""
        valid, missing = validate_rfc_body(body)
        assert valid is True

    def test_rollback_keyword_matches_risks(self):
        from gh_ops import validate_rfc_body
        body = """
## Context
Why

## Approach
How

## Alternative
Other

## Rollback Plan
Steps to rollback
"""
        valid, missing = validate_rfc_body(body)
        assert valid is True


# ===================================================================
# Skip markers
# ===================================================================
class TestSkipMarkers:
    """Tests for milestone skip marker functions."""

    def test_milestone_skips_rfc_true(self):
        from gh_ops import milestone_skips_rfc
        assert milestone_skips_rfc({"description": "Quick fix [skip:rfc]"}) is True

    def test_milestone_skips_rfc_false(self):
        from gh_ops import milestone_skips_rfc
        assert milestone_skips_rfc({"description": "Normal milestone"}) is False

    def test_milestone_skips_rfc_none_description(self):
        from gh_ops import milestone_skips_rfc
        assert milestone_skips_rfc({}) is False
        assert milestone_skips_rfc({"description": None}) is False

    def test_milestone_skips_ship_checklist_true(self):
        from gh_ops import milestone_skips_ship_checklist
        assert milestone_skips_ship_checklist({"description": "Internal [skip:ship-checklist]"}) is True

    def test_milestone_skips_ship_checklist_false(self):
        from gh_ops import milestone_skips_ship_checklist
        assert milestone_skips_ship_checklist({"description": "Production release"}) is False

    def test_milestone_skips_ship_checklist_none(self):
        from gh_ops import milestone_skips_ship_checklist
        assert milestone_skips_ship_checklist({}) is False


# ===================================================================
# _has_label_in_issues helper
# ===================================================================
class TestHasLabelInIssues:
    """Tests for observer._has_label_in_issues()."""

    def test_label_found(self):
        from observer import _has_label_in_issues
        issues = [
            {"number": 1, "labels": ["type:task"]},
            {"number": 2, "labels": ["type:ship-checklist"]},
        ]
        assert _has_label_in_issues(issues, "type:ship-checklist") is True

    def test_label_not_found(self):
        from observer import _has_label_in_issues
        issues = [
            {"number": 1, "labels": ["type:task"]},
        ]
        assert _has_label_in_issues(issues, "type:metrics-review") is False

    def test_empty_issues(self):
        from observer import _has_label_in_issues
        assert _has_label_in_issues([], "type:task") is False

    def test_missing_labels_field(self):
        from observer import _has_label_in_issues
        issues = [{"number": 1}]
        assert _has_label_in_issues(issues, "type:task") is False


# ===================================================================
# Gate 5: generate_ship_checklist (quality_gate.py)
# ===================================================================
class TestGenerateShipChecklist:
    """Tests for quality_gate.generate_ship_checklist()."""

    @patch("quality_gate._get_recent_changed_files")
    def test_returns_dict_with_required_keys(self, mock_files):
        from quality_gate import generate_ship_checklist
        mock_files.return_value = []
        result = generate_ship_checklist(1)
        assert isinstance(result, dict)
        assert "items" in result
        assert "auto_pass_count" in result
        assert "manual_required" in result

    @patch("quality_gate._get_recent_changed_files")
    def test_has_five_checklist_items(self, mock_files):
        from quality_gate import generate_ship_checklist
        mock_files.return_value = []
        result = generate_ship_checklist(1)
        assert len(result["items"]) == 5

    @patch("quality_gate._get_recent_changed_files")
    def test_config_change_detected(self, mock_files):
        from quality_gate import generate_ship_checklist
        mock_files.return_value = ["app.py", "config.yaml", "main.py"]
        result = generate_ship_checklist(1)
        config_item = next(i for i in result["items"] if "Config" in i["check"])
        assert config_item["auto_passed"] is False
        assert "config.yaml" in config_item["detail"]

    @patch("quality_gate._get_recent_changed_files")
    def test_changelog_detected(self, mock_files):
        from quality_gate import generate_ship_checklist
        mock_files.return_value = ["app.py", "CHANGELOG.md"]
        result = generate_ship_checklist(1)
        changelog_item = next(i for i in result["items"] if "CHANGELOG" in i["check"])
        assert changelog_item["auto_passed"] is True

    @patch("quality_gate._get_recent_changed_files")
    def test_no_changelog_not_passed(self, mock_files):
        from quality_gate import generate_ship_checklist
        mock_files.return_value = ["app.py", "main.py"]
        result = generate_ship_checklist(1)
        changelog_item = next(i for i in result["items"] if "CHANGELOG" in i["check"])
        assert changelog_item["auto_passed"] is False

    @patch("quality_gate._get_recent_changed_files")
    def test_rollback_always_manual(self, mock_files):
        from quality_gate import generate_ship_checklist
        mock_files.return_value = []
        result = generate_ship_checklist(1)
        rollback_item = next(i for i in result["items"] if "Rollback" in i["check"])
        assert rollback_item["auto_passed"] is False

    @patch("quality_gate._get_recent_changed_files")
    def test_migration_detected(self, mock_files):
        from quality_gate import generate_ship_checklist
        mock_files.return_value = ["app.py", "migrations/001_add_users.py"]
        result = generate_ship_checklist(1)
        migration_item = next(i for i in result["items"] if "Migration" in i["check"])
        assert "migrations/001_add_users.py" in migration_item["detail"]


# ===================================================================
# _get_recent_changed_files
# ===================================================================
class TestGetRecentChangedFiles:
    """Tests for quality_gate._get_recent_changed_files()."""

    @patch("subprocess.run")
    def test_returns_file_list(self, mock_run):
        from quality_gate import _get_recent_changed_files
        mock_run.return_value = MagicMock(
            returncode=0, stdout="file1.py\nfile2.py\n"
        )
        result = _get_recent_changed_files()
        assert result == ["file1.py", "file2.py"]

    @patch("subprocess.run")
    def test_git_failure_returns_empty(self, mock_run):
        from quality_gate import _get_recent_changed_files
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        result = _get_recent_changed_files()
        assert result == []

    @patch("subprocess.run")
    def test_exception_returns_empty(self, mock_run):
        from quality_gate import _get_recent_changed_files
        mock_run.side_effect = Exception("git not found")
        result = _get_recent_changed_files()
        assert result == []

    @patch("subprocess.run")
    def test_empty_output_returns_empty(self, mock_run):
        from quality_gate import _get_recent_changed_files
        mock_run.return_value = MagicMock(returncode=0, stdout="")
        result = _get_recent_changed_files()
        assert result == []
