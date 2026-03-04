"""
gh_ops.py — GitHub Issues & Milestones operations for AI Bot Team task management.

Replaces file-based task tracking (current_phase.md) with GitHub Issues + Milestones.
Follows the same pattern as git_ops.py: subprocess calls, (success, output) returns.

Mapping:
  Phase  → Milestone
  Task   → Issue (with labels for status, sign-off, assignment)
  Plan   → Issue body
  Sign-off → Label (sign-off:gemini, sign-off:gpt) + Comment
"""

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime

from project_config import GITHUB_REPO, PROJECT_DIR, STATE_DIR

logger = logging.getLogger("GH-OPS")
_lock = threading.Lock()

def _run_quality_gate(issue_number: int):
    """Run Gate 2 quality checks and post results as issue comment.

    Returns quality gate result dict, or None if quality gate is not configured.
    """
    try:
        from quality_gate import format_for_issue_comment, run_quality_checks
    except ImportError:
        logger.debug("quality_gate module not available, skipping Gate 2")
        return None

    from project_config import QUALITY_LINTER_CMD, QUALITY_TEST_CMD
    if not QUALITY_LINTER_CMD and not QUALITY_TEST_CMD:
        logger.debug("No quality commands configured in project.conf [quality], skipping Gate 2")
        return None

    logger.info(f"[GATE2] Running quality checks for #{issue_number}...")
    result = run_quality_checks()

    # Check trivial status for comment marker
    is_trivial, _ = _is_trivial_change(result) if result["passed"] else (False, "")

    # Post results as issue comment (unfakeable evidence)
    comment = format_for_issue_comment(result, is_trivial=is_trivial)
    add_comment(issue_number, comment)

    # Log metrics
    try:
        from quality_metrics import log_gate2_result
        diff = result.get("diff", {})
        files_changed = len([l for l in diff.get("diff_stat", "").split("\n") if l.strip()]) if diff.get("diff_stat") else 0
        log_gate2_result(
            issue_number, result["passed"], result["checks"],
            diff.get("lines_added", 0), diff.get("lines_removed", 0), files_changed,
        )
    except Exception as e:
        logger.debug(f"Metrics logging failed (non-fatal): {e}")

    return result


# Status labels (mutually exclusive)
_STATUS_LABELS = [
    "status:draft",
    "status:approved",
    "status:in-progress",
    "status:review",
    "status:blocked",
    "status:human-test",   # Gate 4: chờ human test
]

# Trivial change thresholds — auto-skip Gate 3 (Gemini review)
TRIVIAL_MAX_LINES = 10      # lines_added + lines_removed
TRIVIAL_MAX_FILES = 2

# ---------------------------------------------------------------------------
# GitHub API rate limit tracking & circuit breaker
# ---------------------------------------------------------------------------
_RATE_LIMIT_FILE = os.path.join(STATE_DIR, "github_rate_limit.json")
_RATE_LIMIT_FLOOR = 500       # Stop polling when remaining drops below this
_CIRCUIT_BREAKER_THRESHOLD = 5  # Consecutive failures to open circuit
_CIRCUIT_BREAKER_COOLDOWN = 60  # Seconds to keep circuit open

_circuit_state = {"failures": 0, "open_until": 0.0}


def _read_rate_limit() -> dict:
    try:
        if os.path.exists(_RATE_LIMIT_FILE):
            with open(_RATE_LIMIT_FILE, "r") as f:
                return json.load(f)
    except Exception as e:
        logger.debug(f"Could not read rate limit cache: {e}")
    return {"remaining": 5000, "reset": 0, "updated_at": 0}


def _write_rate_limit(data: dict):
    try:
        os.makedirs(os.path.dirname(_RATE_LIMIT_FILE), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(_RATE_LIMIT_FILE), suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.rename(tmp, _RATE_LIMIT_FILE)
    except Exception as e:
        logger.warning(f"Could not write rate limit cache: {e}")


def _update_rate_limit_from_stderr(stderr: str):
    """Extract rate limit info from gh CLI stderr hints."""
    # gh api commands include rate limit info in response headers
    # We also detect rate limit errors from stderr
    rate_patterns = [
        r"rate limit",
        r"API rate limit exceeded",
        r"403.*rate",
        r"secondary rate limit",
    ]
    for pattern in rate_patterns:
        if re.search(pattern, stderr, re.IGNORECASE):
            data = _read_rate_limit()
            data["remaining"] = 0
            data["reset"] = time.time() + 60  # Assume 60s reset
            data["updated_at"] = time.time()
            _write_rate_limit(data)
            return


def _check_rate_budget() -> tuple:
    """Check if we have rate budget for an API call.
    Returns (allowed: bool, reason: str)."""
    now = time.time()

    # Circuit breaker check
    if now < _circuit_state["open_until"]:
        return False, "circuit breaker open"

    # Rate limit check
    data = _read_rate_limit()
    remaining = data.get("remaining", 5000)
    reset = data.get("reset", 0)

    if remaining < _RATE_LIMIT_FLOOR and now < reset:
        return False, f"rate limit low ({remaining} remaining, resets in {int(reset - now)}s)"

    return True, "ok"


def get_rate_limit_remaining() -> int:
    """Public: return current known remaining rate limit."""
    return _read_rate_limit().get("remaining", 5000)


def refresh_rate_limit():
    """Query GitHub API for current rate limit and update cache."""
    try:
        result = subprocess.run(
            ["gh", "api", "rate_limit", "--jq", ".rate | {remaining, reset}"],
            cwd=PROJECT_DIR, capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0 and result.stdout.strip():
            info = json.loads(result.stdout.strip())
            data = {
                "remaining": info.get("remaining", 5000),
                "reset": info.get("reset", 0),
                "updated_at": time.time(),
            }
            _write_rate_limit(data)
            return data["remaining"]
    except Exception as e:
        logger.debug(f"Could not refresh rate limit: {e}")
    return -1


def _run_gh(*args, json_output=False) -> tuple:
    """Run a gh CLI command and return (success, output).

    Includes rate limit tracking and circuit breaker protection.

    Args:
        *args: Arguments passed to `gh` command.
        json_output: If True, parse output as JSON and return dict/list.

    Returns:
        (success: bool, output: str | dict | list)
    """
    # Rate budget check
    allowed, reason = _check_rate_budget()
    if not allowed:
        logger.debug(f"gh call skipped: {reason}")
        return False, f"GitHub API throttled: {reason}"

    cmd = ["gh"] + list(args)
    try:
        result = subprocess.run(
            cmd,
            cwd=PROJECT_DIR,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = result.stdout.strip()
        stderr = result.stderr.strip()

        if result.returncode != 0:
            err = (stderr + " " + output).strip()

            # Detect rate limit errors
            _update_rate_limit_from_stderr(err)
            if re.search(r"rate limit|403.*rate|secondary rate", err, re.IGNORECASE):
                _circuit_state["failures"] += 1
                if _circuit_state["failures"] >= _CIRCUIT_BREAKER_THRESHOLD:
                    _circuit_state["open_until"] = time.time() + _CIRCUIT_BREAKER_COOLDOWN
                    logger.warning(f"GitHub circuit breaker OPEN for {_CIRCUIT_BREAKER_COOLDOWN}s after {_circuit_state['failures']} failures")
                return False, err

            # Track other failures for circuit breaker
            _circuit_state["failures"] += 1
            if _circuit_state["failures"] >= _CIRCUIT_BREAKER_THRESHOLD:
                _circuit_state["open_until"] = time.time() + _CIRCUIT_BREAKER_COOLDOWN
                logger.warning(f"GitHub circuit breaker OPEN for {_CIRCUIT_BREAKER_COOLDOWN}s after {_circuit_state['failures']} consecutive failures")
            return False, err

        # Success — reset circuit breaker
        _circuit_state["failures"] = 0

        if json_output and output:
            try:
                return True, json.loads(output)
            except json.JSONDecodeError:
                return True, output
        return True, output
    except subprocess.TimeoutExpired:
        _circuit_state["failures"] += 1
        return False, "gh command timed out"
    except FileNotFoundError:
        return False, "gh CLI not installed. Run: brew install gh && gh auth login"
    except Exception as e:
        _circuit_state["failures"] += 1
        return False, str(e)


# ============================================================
# Milestones (= Phases)
# ============================================================

def create_milestone(title: str, description: str = "") -> tuple:
    """Create a new milestone (= Phase).

    Args:
        title: e.g. "Phase 73: Browser Integration"
        description: Optional description.

    Returns:
        (success, milestone_number_or_error)
    """
    with _lock:
        args = [
            "api", f"repos/{GITHUB_REPO}/milestones",
            "-X", "POST",
            "-f", f"title={title}",
            "-f", "state=open",
        ]
        if description:
            args.extend(["-f", f"description={description}"])

        ok, data = _run_gh(*args, json_output=True)
        if ok and isinstance(data, dict):
            number = data.get("number", "?")
            logger.info(f"Created milestone #{number}: {title}")
            return True, number
        return False, data


def list_milestones(state: str = "open") -> list:
    """List milestones.

    Args:
        state: "open", "closed", or "all"

    Returns:
        List of milestone dicts with keys: number, title, state, open_issues, closed_issues
    """
    ok, data = _run_gh(
        "api", f"repos/{GITHUB_REPO}/milestones",
        "-X", "GET",
        "--jq", ".",
        "-f", f"state={state}",
        "-f", "sort=created",
        "-f", "direction=desc",
        json_output=True,
    )
    if ok and isinstance(data, list):
        return data
    return []


def get_current_phase() -> dict:
    """Get the current (highest-numbered open) milestone.

    Returns:
        Dict with milestone info or empty dict if none found.
    """
    milestones = list_milestones(state="open")
    if not milestones:
        return {}
    # Sort by number desc, take highest
    milestones.sort(key=lambda m: m.get("number", 0), reverse=True)
    m = milestones[0]
    return {
        "number": m.get("number"),
        "title": m.get("title", ""),
        "description": m.get("description", ""),
        "state": m.get("state", ""),
        "open_issues": m.get("open_issues", 0),
        "closed_issues": m.get("closed_issues", 0),
    }


def milestone_skips_human_test(phase: dict) -> bool:
    """Check if milestone description contains [skip:human-test] marker."""
    return "[skip:human-test]" in (phase.get("description") or "")


def close_milestone(number: int) -> tuple:
    """Close a milestone (= Phase complete).

    Args:
        number: Milestone number.

    Returns:
        (success, detail)
    """
    with _lock:
        ok, data = _run_gh(
            "api", f"repos/{GITHUB_REPO}/milestones/{number}",
            "-X", "PATCH",
            "-f", "state=closed",
            json_output=True,
        )
        if ok:
            logger.info(f"Closed milestone #{number}")
            return True, f"Milestone #{number} closed"
        return False, data


# ============================================================
# Issues (= Tasks)
# ============================================================

def _get_milestone_title(number: int) -> str:
    """Look up milestone title by number (gh issue create needs title, not number)."""
    ok, data = _run_gh(
        "api", f"repos/{GITHUB_REPO}/milestones/{number}",
        "-X", "GET",
        json_output=True,
    )
    if ok and isinstance(data, dict):
        return data.get("title", "")
    return ""


def validate_task_body(body: str) -> tuple:
    """Validate that a task issue body contains quality acceptance criteria.

    Checks:
    1. Body has an acceptance criteria / test scenarios section
    2. Section contains ≥ 3 numbered scenarios
    3. Scenarios are specific (contain → or -> indicating input/output mapping)

    Returns:
        (is_valid, list_of_issues)
    """
    if not body:
        return False, ["body is empty"]
    body_lower = body.lower()

    # --- Check 1: Has acceptance criteria section header ---
    section_keywords = [
        "acceptance criteria", "acceptance", "tiêu chí",
        "test scenario", "test case", "test:", "tests:",
    ]
    has_section = any(kw in body_lower for kw in section_keywords)
    if not has_section:
        return False, ["Thiếu section 'Acceptance Criteria' hoặc 'Test Scenarios'"]

    # --- Check 2: Has ≥ 3 numbered/bulleted scenarios ---
    # Match lines starting with: 1. / 2. / - / * after the acceptance section
    scenario_pattern = re.compile(r'^\s*(?:\d+[\.\)]\s+|[-*]\s+)\S', re.MULTILINE)
    # Find text after acceptance section header
    section_start = -1
    for kw in section_keywords:
        idx = body_lower.find(kw)
        if idx >= 0:
            section_start = idx
            break
    if section_start < 0:
        return False, ["Thiếu section 'Acceptance Criteria' hoặc 'Test Scenarios'"]

    section_text = body[section_start:]
    scenarios = scenario_pattern.findall(section_text)
    if len(scenarios) < 3:
        return False, [
            f"Chỉ có {len(scenarios)} scenario(s), cần ≥ 3. "
            "Mỗi scenario phải là 1 dòng bắt đầu bằng số (1. 2. 3.) hoặc bullet (- *)."
        ]

    # --- Check 3: Scenarios are specific (have input→output mapping) ---
    arrow_pattern = re.compile(r'(→|->|=>|raises?|return|kết quả|expect)', re.IGNORECASE)
    specific_count = len(arrow_pattern.findall(section_text))
    if specific_count < 2:
        return False, [
            "Scenarios quá mơ hồ. Cần ≥ 2 scenarios có input→output mapping "
            "(dùng →, ->, raises, return, expect)."
        ]

    return True, []


def create_task_issue(
    title: str,
    body: str = "",
    milestone: int = None,
    labels: list = None,
    skip_validation: bool = False,
) -> tuple:
    """Create a new issue (= Task).

    Args:
        title: e.g. "Task 73.1: Implement cookie import"
        body: Issue body (plan content).
        milestone: Milestone number to assign to.
        labels: List of label names.

    Returns:
        (success, issue_number_or_error)
    """
    # Skip validation for non-task issues or internal operations (migration)
    skip_types = {"type:phase-overview", "type:phase-proposal", "type:human-test"}
    if not skip_validation and (not labels or not (set(labels) & skip_types)):
        is_valid, missing = validate_task_body(body)
        if not is_valid:
            msg = f"Task body missing required sections: {', '.join(missing)}. Mỗi task PHẢI có acceptance criteria hoặc test scenarios."
            logger.warning(f"Task creation blocked: {msg}")
            return False, msg
    issue_num = None
    with _lock:
        args = ["issue", "create", "-R", GITHUB_REPO, "--title", title]
        if body:
            args.extend(["--body", body])
        if milestone:
            # gh issue create expects milestone TITLE, not number
            ms_title = _get_milestone_title(milestone)
            if ms_title:
                args.extend(["--milestone", ms_title])
            else:
                logger.warning(f"Milestone #{milestone} not found, skipping")
        if labels:
            for label in labels:
                args.extend(["--label", label])

        ok, output = _run_gh(*args)
        if not ok:
            return False, output
        # gh issue create returns the URL, extract issue number
        match = re.search(r"/issues/(\d+)", output)
        if match:
            issue_num = int(match.group(1))
            logger.info(f"Created issue #{issue_num}: {title}")
        else:
            return True, output

    # TDD: auto-generate tests OUTSIDE lock (prevents deadlock if test_writer calls gh_ops)
    _auto_generate_tests(issue_num, labels)
    return True, issue_num


def _auto_generate_tests(issue_num: int, labels: list = None):
    """Trigger GPT test generation for newly created task issues.

    Runs in best-effort mode — failure does not block task creation.
    Skips non-task issues (phase-overview, phase-proposal).
    """
    skip_labels = {"type:phase-overview", "type:phase-proposal", "type:human-test"}
    if labels and set(labels) & skip_labels:
        return
    try:
        from test_writer import generate_tests_for_task
        ok, result = generate_tests_for_task(issue_num)
        if ok:
            logger.info(f"[TDD] Tests auto-generated for #{issue_num}")
        else:
            logger.warning(f"[TDD] Test generation failed for #{issue_num}: {result}")
    except Exception as e:
        logger.warning(f"[TDD] Test generation error for #{issue_num}: {e}")


def list_milestone_issues(milestone: int, state: str = "open") -> list:
    """List all issues in a milestone.

    Args:
        milestone: Milestone number.
        state: "open", "closed", or "all"

    Returns:
        List of issue dicts.
    """
    ok, data = _run_gh(
        "api", f"repos/{GITHUB_REPO}/issues",
        "-X", "GET",
        "-f", f"milestone={milestone}",
        "-f", f"state={state}",
        "-f", "per_page=100",
        json_output=True,
    )
    if ok and isinstance(data, list):
        return [
            {
                "number": i.get("number"),
                "title": i.get("title", ""),
                "state": i.get("state", ""),
                "labels": [l.get("name", "") for l in i.get("labels", [])],
                "body": i.get("body", ""),
            }
            for i in data
            if "pull_request" not in i  # Exclude PRs
        ]
    return []


def get_my_tasks(bot_label: str, state: str = "open") -> list:
    """Get tasks assigned to a specific bot via label.

    Args:
        bot_label: e.g. "bot:claude"
        state: "open", "closed", or "all"

    Returns:
        List of issue dicts assigned to this bot.
    """
    ok, data = _run_gh(
        "issue", "list", "-R", GITHUB_REPO,
        "--label", bot_label,
        "--state", state,
        "--json", "number,title,state,labels,milestone,body",
        json_output=True,
    )
    if ok and isinstance(data, list):
        return data
    return []


def get_issue(number: int) -> dict:
    """Get a single issue by number.

    Args:
        number: Issue number.

    Returns:
        Issue dict or empty dict.
    """
    ok, data = _run_gh(
        "issue", "view", str(number), "-R", GITHUB_REPO,
        "--json", "number,title,state,labels,milestone,body,comments,createdAt",
        json_output=True,
    )
    if ok and isinstance(data, dict):
        return data
    return {}


def close_issue(number: int, comment: str = "") -> tuple:
    """Close an issue (= Task done).

    Args:
        number: Issue number.
        comment: Optional closing comment.

    Returns:
        (success, detail)
    """
    with _lock:
        if comment:
            add_comment(number, comment)

        ok, output = _run_gh(
            "issue", "close", str(number), "-R", GITHUB_REPO,
        )
        if ok:
            logger.info(f"Closed issue #{number}")
            return True, f"Issue #{number} closed"
        return False, output


def reopen_issue(number: int, comment: str = "") -> tuple:
    """Reopen a closed issue (e.g. after review REJECT)."""
    with _lock:
        if comment:
            add_comment(number, comment)
        ok, output = _run_gh(
            "issue", "reopen", str(number), "-R", GITHUB_REPO,
        )
        if ok:
            logger.info(f"Reopened issue #{number}")
            return True, f"Issue #{number} reopened"
        return False, output


# ============================================================
# Status & Assignment
# ============================================================


def _is_trivial_change(gate_result: dict) -> tuple:
    """Check if change is trivial enough to auto-approve (skip Gate 3).

    Returns:
        (is_trivial: bool, reason: str)
    """
    diff = gate_result.get("diff", {})
    lines = diff.get("lines_added", 0) + diff.get("lines_removed", 0)
    stat = diff.get("diff_stat", "")
    # Count file entries in diff_stat (exclude the summary line with "changed")
    files = len([l for l in stat.split("\n") if l.strip() and "changed" not in l])

    if lines <= TRIVIAL_MAX_LINES and files <= TRIVIAL_MAX_FILES:
        return True, f"{lines} lines, {files} files"
    return False, ""


def update_task_status(number: int, new_status: str) -> tuple:
    """Update task status by replacing status labels.

    Gate 2: When transitioning to "review", runs automated quality checks.
    Blocks the transition if linter or tests fail.

    Args:
        number: Issue number.
        new_status: One of "draft", "approved", "in-progress", "review", "blocked"

    Returns:
        (success, detail)
    """
    target_label = f"status:{new_status}"
    if target_label not in _STATUS_LABELS:
        return False, f"Invalid status: {new_status}. Must be one of: draft, approved, in-progress, review, blocked, human-test"

    # Gate 2: quality checks before allowing "review" status
    if new_status == "review":
        gate_result = _run_quality_gate(number)
        if gate_result and not gate_result["passed"]:
            failed = [c["label"] for c in gate_result["checks"] if not c["passed"]]
            msg = (
                f"Quality Gate BLOCKED status:review for #{number}. "
                f"Failed: {', '.join(failed)}. Fix issues and try again."
            )
            logger.warning(msg)
            return False, msg

        # Auto-approve trivial changes (skip Gate 3 — Gemini review)
        if gate_result and gate_result["passed"]:
            is_trivial, reason = _is_trivial_change(gate_result)
            if is_trivial:
                comment = f"[AUTO-APPROVED] Trivial change ({reason}) — Gate 2 passed, Gate 3 skipped."
                close_issue(number, comment)
                logger.info(f"[TRIVIAL] Issue #{number} auto-approved: {reason}")
                return True, f"Issue #{number} auto-approved (trivial: {reason})"

    with _lock:
        # Get current labels
        issue = get_issue(number)
        if not issue:
            return False, f"Issue #{number} not found"

        current_labels = [l.get("name", "") if isinstance(l, dict) else l for l in issue.get("labels", [])]

        # Remove old status labels
        for old_status in _STATUS_LABELS:
            if old_status in current_labels and old_status != target_label:
                _run_gh(
                    "issue", "edit", str(number), "-R", GITHUB_REPO,
                    "--remove-label", old_status,
                )

        # Add new status label
        if target_label not in current_labels:
            ok, output = _run_gh(
                "issue", "edit", str(number), "-R", GITHUB_REPO,
                "--add-label", target_label,
            )
            if not ok:
                return False, output

        logger.info(f"Issue #{number} status → {new_status}")
        return True, f"Issue #{number} status updated to {new_status}"


def advance_status(number: int, from_status: str, to_status: str) -> tuple:
    """Atomic status transition: add new label FIRST, then remove old.

    This ordering prevents a zero-status window where the issue has no
    status label (if remove happened first and add failed).

    Args:
        number: Issue number.
        from_status: Current status (without 'status:' prefix), e.g. "approved".
        to_status: Target status (without 'status:' prefix), e.g. "in-progress".

    Returns:
        (success: bool, detail: str)
    """
    from_label = f"status:{from_status}"
    to_label = f"status:{to_status}"

    if from_label not in _STATUS_LABELS:
        return False, f"Invalid from_status: {from_status}"
    if to_label not in _STATUS_LABELS:
        return False, f"Invalid to_status: {to_status}"
    if from_label == to_label:
        return True, f"Issue #{number} already at status:{to_status}"

    # Gate 2: quality checks before allowing "review" status
    if to_status == "review":
        gate_result = _run_quality_gate(number)
        if gate_result and not gate_result["passed"]:
            failed = [c["label"] for c in gate_result["checks"] if not c["passed"]]
            msg = (
                f"Quality Gate BLOCKED status:review for #{number}. "
                f"Failed: {', '.join(failed)}. Fix issues and try again."
            )
            logger.warning(msg)
            return False, msg

        # Auto-approve trivial changes (skip Gate 3 — Gemini review)
        if gate_result and gate_result["passed"]:
            is_trivial, reason = _is_trivial_change(gate_result)
            if is_trivial:
                comment = f"[AUTO-APPROVED] Trivial change ({reason}) — Gate 2 passed, Gate 3 skipped."
                close_issue(number, comment)
                logger.info(f"[TRIVIAL] Issue #{number} auto-approved: {reason}")
                return True, f"Issue #{number} auto-approved (trivial: {reason})"

    with _lock:
        # Verify issue exists and has the expected from_status
        issue = get_issue(number)
        if not issue:
            return False, f"Issue #{number} not found"

        current_labels = [
            l.get("name", "") if isinstance(l, dict) else l
            for l in issue.get("labels", [])
        ]

        if from_label not in current_labels:
            # Already transitioned (race condition) — idempotent success
            if to_label in current_labels:
                return True, f"Issue #{number} already at status:{to_status}"
            return False, f"Issue #{number} does not have {from_label} (has: {[l for l in current_labels if l.startswith('status:')]})"

        # Step 1: Add new status FIRST (no zero-status window)
        ok, output = _run_gh(
            "issue", "edit", str(number), "-R", GITHUB_REPO,
            "--add-label", to_label,
        )
        if not ok:
            return False, f"Failed to add {to_label}: {output}"

        # Step 2: Remove old status
        ok, output = _run_gh(
            "issue", "edit", str(number), "-R", GITHUB_REPO,
            "--remove-label", from_label,
        )
        if not ok:
            logger.warning(f"advance_status: added {to_label} but failed to remove {from_label} on #{number}: {output}")
            # Still consider success — the new status is set
            return True, f"Issue #{number} status:{from_status} → status:{to_status} (warning: old label removal failed)"

        logger.info(f"Issue #{number} status:{from_status} → status:{to_status}")
        return True, f"Issue #{number} status:{from_status} → status:{to_status}"


def assign_issue(number: int, bot_label: str) -> tuple:
    """Assign an issue to a bot via label.

    Args:
        number: Issue number.
        bot_label: e.g. "bot:claude"

    Returns:
        (success, detail)
    """
    with _lock:
        ok, output = _run_gh(
            "issue", "edit", str(number), "-R", GITHUB_REPO,
            "--add-label", bot_label,
        )
        if ok:
            logger.info(f"Issue #{number} assigned to {bot_label}")
            return True, f"Issue #{number} assigned to {bot_label}"
        return False, output


# ============================================================
# Sign-off
# ============================================================

def sign_off_task(number: int, bot_name: str, comment: str = "") -> tuple:
    """Sign off on a task (add sign-off label + comment).

    Args:
        number: Issue number.
        bot_name: "gemini" or "gpt"
        comment: Optional comment explaining the sign-off.

    Returns:
        (success, detail)
    """
    label = f"sign-off:{bot_name}"
    if label not in ("sign-off:gemini", "sign-off:gpt"):
        return False, f"Invalid bot_name: {bot_name}. Must be 'gemini' or 'gpt'"

    with _lock:
        # Add label
        ok, output = _run_gh(
            "issue", "edit", str(number), "-R", GITHUB_REPO,
            "--add-label", label,
        )
        if not ok:
            return False, output

        # Add comment
        sign_off_comment = f"✅ **Sign-off by {bot_name.upper()}**"
        if comment:
            sign_off_comment += f"\n\n{comment}"
        add_comment(number, sign_off_comment)

        logger.info(f"Issue #{number} signed off by {bot_name}")
        return True, f"Issue #{number} signed off by {bot_name}"


def check_sign_offs(number: int) -> dict:
    """Check which bots have signed off on a task.

    Args:
        number: Issue number.

    Returns:
        {"gemini": True/False, "gpt": True/False}
    """
    issue = get_issue(number)
    if not issue:
        return {"gemini": False, "gpt": False}

    labels = [l.get("name", "") if isinstance(l, dict) else l for l in issue.get("labels", [])]
    return {
        "gemini": "sign-off:gemini" in labels,
        "gpt": "sign-off:gpt" in labels,
    }


def can_implement(number: int) -> bool:
    """Check if a task can be implemented (Gemini signed off).

    Args:
        number: Issue number.

    Returns:
        True if sign-off:gemini label exists.
    """
    return check_sign_offs(number).get("gemini", False)


# ============================================================
# Comments
# ============================================================

def add_comment(number: int, body: str) -> tuple:
    """Add a comment to an issue.

    Args:
        number: Issue number.
        body: Comment body (markdown).

    Returns:
        (success, detail)
    """
    ok, output = _run_gh(
        "issue", "comment", str(number), "-R", GITHUB_REPO,
        "--body", body,
    )
    if ok:
        return True, f"Comment added to issue #{number}"
    return False, output


def add_label(number: int, label: str) -> tuple:
    """Add a label to an issue.

    Args:
        number: Issue number.
        label: Label name to add.

    Returns:
        (success, detail)
    """
    ok, output = _run_gh(
        "issue", "edit", str(number), "-R", GITHUB_REPO,
        "--add-label", label,
    )
    if ok:
        return True, f"Label '{label}' added to #{number}"
    return False, output


def add_test_report(number: int, report: str) -> tuple:
    """Add a test report comment to an issue.

    Args:
        number: Issue number.
        report: Test report content.

    Returns:
        (success, detail)
    """
    formatted = f"## [TEST REPORT]\n\n```\n{report}\n```"
    return add_comment(number, formatted)


# ============================================================
# Migration & Sync
# ============================================================

def sync_current_phase_md() -> str:
    """Generate current_phase.md content from the current milestone + issues.

    Returns the generated markdown string. Caller is responsible for writing to file.

    Returns:
        Markdown string representing the current phase.
    """
    phase = get_current_phase()
    if not phase:
        return "## No active phase\n"

    milestone_num = phase["number"]
    title = phase["title"]

    # Get all issues (open + closed)
    all_issues = list_milestone_issues(milestone_num, state="all")

    # Sort issues by title (Task X.Y ordering)
    def _task_sort_key(issue):
        match = re.search(r"Task\s+(\d+)\.(\d+)", issue.get("title", ""))
        if match:
            return (int(match.group(1)), int(match.group(2)))
        return (9999, 9999)

    all_issues.sort(key=_task_sort_key)

    # Build markdown
    lines = [f"## {title}\n"]
    lines.append(f"### Status: {'IN PROGRESS' if phase['open_issues'] > 0 else 'COMPLETE'}\n")
    lines.append("### Tasks:")

    for issue in all_issues:
        checkbox = "[x]" if issue["state"] == "closed" else "[ ]"
        lines.append(f"- {checkbox} {issue['title']}")

    return "\n".join(lines) + "\n"


def migrate_phase_from_md(md_content: str, phase_title: str = None) -> tuple:
    """Migrate a current_phase.md content to GitHub Milestone + Issues.

    Parses the markdown, creates a milestone, and creates issues for each task.

    Args:
        md_content: Content of current_phase.md
        phase_title: Override title (otherwise parsed from md)

    Returns:
        (success, detail_message)
    """
    # Parse phase title from first heading
    if not phase_title:
        match = re.search(r"^##\s*(.+)$", md_content, re.MULTILINE)
        if match:
            phase_title = match.group(1).strip()
        else:
            return False, "Could not parse phase title from markdown"

    # Create milestone
    ok, milestone_num = create_milestone(phase_title)
    if not ok:
        return False, f"Failed to create milestone: {milestone_num}"

    # Parse tasks: lines matching "- [x] Task ..." or "- [ ] Task ..."
    task_pattern = re.compile(r"^-\s+\[([ x])\]\s+(.+)$", re.MULTILINE)
    tasks = task_pattern.findall(md_content)

    created = 0
    for done_marker, task_title in tasks:
        is_done = done_marker == "x"
        labels = ["status:approved" if is_done else "status:draft"]

        ok, issue_num = create_task_issue(
            title=task_title.strip(),
            milestone=milestone_num,
            labels=labels,
            skip_validation=True,  # Migration tasks don't have acceptance criteria
        )
        if ok:
            created += 1
            if is_done and isinstance(issue_num, int):
                close_issue(issue_num, "Migrated as already completed.")

    detail = f"Migrated '{phase_title}' → Milestone #{milestone_num} with {created}/{len(tasks)} tasks"
    logger.info(detail)
    return True, detail


# ============================================================
# GitHub Polling & Discussion (Wave 3)
# ============================================================

def get_issue_comments(number: int, since: str = None) -> list:
    """Get comments on an issue, optionally since a timestamp.

    Args:
        number: Issue number.
        since: ISO timestamp string (e.g. "2026-02-28T00:00:00Z").
              Only return comments created after this time.

    Returns:
        List of {id, author, body, created_at} dicts.
    """
    args = [
        "api", f"repos/{GITHUB_REPO}/issues/{number}/comments",
        "-X", "GET",
        "-f", "per_page=100",
    ]
    if since:
        args.extend(["-f", f"since={since}"])

    ok, data = _run_gh(*args, json_output=True)
    if ok and isinstance(data, list):
        return [
            {
                "id": c.get("id"),
                "author": c.get("user", {}).get("login", "unknown"),
                "body": c.get("body", ""),
                "created_at": c.get("created_at", ""),
            }
            for c in data
        ]
    return []


def get_issues_with_label(label: str, state: str = "open") -> list:
    """Get all issues with a specific label.

    Args:
        label: Label name, e.g. "type:phase-proposal", "status:draft"
        state: "open", "closed", or "all"

    Returns:
        List of issue dicts with keys: number, title, state, labels, body
    """
    ok, data = _run_gh(
        "issue", "list", "-R", GITHUB_REPO,
        "--label", label,
        "--state", state,
        "--json", "number,title,state,labels,milestone,body",
        json_output=True,
    )
    if ok and isinstance(data, list):
        return data
    return []


def edit_issue_body(number: int, body: str) -> tuple:
    """Edit the body of an issue (e.g. Claude writes plan here).

    Args:
        number: Issue number.
        body: New body content (markdown).

    Returns:
        (success, detail)
    """
    with _lock:
        ok, output = _run_gh(
            "issue", "edit", str(number), "-R", GITHUB_REPO,
            "--body", body,
        )
        if ok:
            logger.info(f"Edited issue #{number} body ({len(body)} chars)")
            return True, f"Issue #{number} body updated"
        return False, output


def get_latest_comment_timestamp(number: int) -> str:
    """Get timestamp of most recent comment on an issue.

    Used for polling — only fetch comments newer than this.

    Args:
        number: Issue number.

    Returns:
        ISO timestamp string of the last comment, or empty string.
    """
    comments = get_issue_comments(number)
    if comments:
        # Comments from API are sorted oldest first; take last one
        return comments[-1].get("created_at", "")
    return ""


# ============================================================
# Phase Proposal (Wave 3)
# ============================================================

def create_phase_proposal(title: str, body: str) -> tuple:
    """Create a phase proposal issue with type:phase-proposal label.

    Args:
        title: e.g. "[PROPOSAL] Phase 73: Browser Integration"
        body: Proposal body with tasks, rationale, etc.

    Returns:
        (success, issue_number_or_error)
    """
    return create_task_issue(
        title=title,
        body=body,
        labels=["type:phase-proposal"],
    )


def create_phase_overview(title: str, body: str, milestone: int = None) -> tuple:
    """Create a phase overview issue for debate (Step 1 of 5-step planning).

    Validates RFC structure (Gate 0.5) unless milestone has [skip:rfc].

    Args:
        title: e.g. "Phase 73 Overview: Browser Integration"
        body: Goals, rough task list, rationale. NOT detailed task issues.
        milestone: Optional milestone number to attach to.

    Returns:
        (success, issue_number_or_error)
    """
    # Gate 0.5: RFC validation
    phase = {}
    if milestone:
        # Fetch specific milestone description for skip check
        for ms in list_milestones(state="all"):
            if ms.get("number") == milestone:
                phase = ms
                break
        if not phase:
            logger.warning(f"Milestone #{milestone} not found for RFC skip check, validating anyway")
    else:
        phase = get_current_phase() or {}
    if not milestone_skips_rfc(phase):
        is_valid, missing = validate_rfc_body(body)
        if not is_valid:
            logger.warning(f"[GATE05] RFC validation failed for overview: missing {missing}")
            return False, f"RFC validation failed. Missing: {', '.join(missing)}"

    ok, result = create_task_issue(
        title=title,
        body=body,
        milestone=milestone,
        labels=["type:phase-overview"],
    )

    # Log Gate 0.5 result
    if ok and not milestone_skips_rfc(phase):
        try:
            from quality_metrics import log_gate05_result
            log_gate05_result(result, True, [])
        except Exception:
            pass

    return ok, result


def get_repo_issue_events(since_id: int = 0, per_page: int = 50) -> list:
    """Get repository-level issue events (closed, labeled, reopened, etc.).

    Uses the Issues Events API: GET /repos/{owner}/{repo}/issues/events
    Each event has a monotonically increasing `id` — use as watermark.

    Args:
        since_id: Only return events with id > since_id (watermark).
        per_page: Number of events to fetch (max 100).

    Returns:
        List of event dicts sorted by id ascending, each with keys:
        id, event, issue_number, issue_title, issue_state, actor, label_name, created_at
    """
    ok, data = _run_gh(
        "api", f"repos/{GITHUB_REPO}/issues/events",
        "-X", "GET",
        "-f", f"per_page={min(per_page, 100)}",
        json_output=True,
    )
    if not ok or not isinstance(data, list):
        return []

    events = []
    for e in data:
        eid = e.get("id", 0)
        if eid <= since_id:
            continue
        issue = e.get("issue") or {}
        actor = e.get("actor") or {}
        label = e.get("label") or {}
        events.append({
            "id": eid,
            "event": e.get("event", ""),
            "issue_number": issue.get("number"),
            "issue_title": issue.get("title", ""),
            "issue_state": issue.get("state", ""),
            "actor": actor.get("login", "unknown"),
            "label_name": label.get("name", ""),
            "created_at": e.get("created_at", ""),
        })

    events.sort(key=lambda x: x["id"])
    return events


def get_phase_overview(milestone: int) -> dict:
    """Get the overview issue for a milestone (type:phase-overview label).

    Args:
        milestone: Milestone number.

    Returns:
        Issue dict if found, empty dict otherwise.
    """
    for issue in list_milestone_issues(milestone, state="all"):
        if "type:phase-overview" in issue.get("labels", []):
            return issue
    return {}


_SKIP_TYPES = {"type:phase-overview", "type:phase-proposal", "type:human-test", "type:ship-checklist", "type:metrics-review"}


def check_milestone_ready_for_human_test(milestone: int) -> tuple:
    """Check if all task issues in a milestone have status:human-test.

    Excludes special types: type:phase-overview, type:phase-proposal, type:human-test.

    Returns:
        (ready: bool, task_issues: list, human_test_issue: dict|None)
    """
    all_issues = list_milestone_issues(milestone, state="all")
    if not all_issues:
        return False, [], None

    task_issues = []
    human_test_issue = None
    for issue in all_issues:
        labels = set(issue.get("labels", []))
        if labels & _SKIP_TYPES:
            if "type:human-test" in labels:
                human_test_issue = issue
            continue
        task_issues.append(issue)

    if not task_issues:
        return False, [], human_test_issue

    all_ready = all(
        "status:human-test" in issue.get("labels", [])
        for issue in task_issues
    )
    return all_ready, task_issues, human_test_issue


def create_human_test_issue(title: str, body: str, milestone: int) -> tuple:
    """Create a consolidated human test issue for a milestone.

    Returns:
        (success, issue_number_or_error)
    """
    return create_task_issue(
        title=title, body=body, milestone=milestone,
        labels=["type:human-test"], skip_validation=True,
    )


def create_ship_checklist_issue(title: str, body: str, milestone: int) -> tuple:
    """Create a ship/deploy readiness checklist issue.

    Returns:
        (success, issue_number_or_error)
    """
    return create_task_issue(
        title=title, body=body, milestone=milestone,
        labels=["type:ship-checklist"], skip_validation=True,
    )


def create_metrics_review_issue(title: str, body: str, milestone: int) -> tuple:
    """Create a post-ship metrics review issue.

    Returns:
        (success, issue_number_or_error)
    """
    return create_task_issue(
        title=title, body=body, milestone=milestone,
        labels=["type:metrics-review"], skip_validation=True,
    )


def get_milestone_close_date(milestone_number: int):
    """Get the close date of a milestone.

    Returns:
        datetime or None if not closed.
    """
    ok, data = _run_gh(
        "api", f"repos/{GITHUB_REPO}/milestones/{milestone_number}",
        "-X", "GET",
        json_output=True,
    )
    if not ok or not isinstance(data, dict):
        return None
    closed_at = data.get("closed_at")
    if not closed_at:
        return None
    try:
        return datetime.fromisoformat(closed_at.replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, AttributeError):
        return None


def milestone_has_metrics_review(milestone_number: int) -> bool:
    """Check if a milestone already has a metrics review issue."""
    issues = list_milestone_issues(milestone_number, state="all")
    return any("type:metrics-review" in (i.get("labels") or []) for i in issues)


def milestone_has_ship_checklist(milestone_number: int) -> bool:
    """Check if a milestone already has a ship checklist issue."""
    issues = list_milestone_issues(milestone_number, state="all")
    return any("type:ship-checklist" in (i.get("labels") or []) for i in issues)


def close_milestone_tasks(milestone: int, comment: str = "") -> tuple:
    """Close all open issues in a milestone and close the milestone.

    Posts a quality metrics summary before closing.

    Returns:
        (success, detail)
    """
    # Post quality summary before closing
    try:
        from quality_metrics import generate_milestone_summary
        summary = generate_milestone_summary(milestone)
        if summary:
            # Find overview issue for this milestone to post summary on
            all_issues = list_milestone_issues(milestone, state="all")
            overview = next(
                (i for i in all_issues if "type:phase-overview" in i.get("labels", [])),
                None,
            )
            if overview:
                add_comment(overview["number"], summary)
                logger.info(f"Posted quality summary on overview #{overview['number']}")
            else:
                logger.debug("No overview issue found for quality summary")
    except Exception as e:
        logger.debug(f"Metrics summary failed (non-fatal): {e}")

    issues = list_milestone_issues(milestone, state="open")
    closed = 0
    for issue in issues:
        ok, _ = close_issue(issue["number"], comment)
        if ok:
            closed += 1

    ok_ms, detail = close_milestone(milestone)
    msg = f"Closed {closed}/{len(issues)} issues"
    if ok_ms:
        msg += f" + milestone #{milestone}"
    return True, msg


def close_proposal_and_create_phase(
    proposal_num: int,
    phase_title: str,
    tasks: list,
) -> tuple:
    """Close proposal issue, create milestone + task issues.

    Args:
        proposal_num: Issue number of the proposal to close.
        phase_title: Title for the new milestone/phase.
        tasks: List of dicts with keys: title, body, labels
               e.g. [{"title": "Task 73.1: ...", "body": "...", "labels": ["bot:claude"]}]

    Returns:
        (success, detail_message)
    """
    # 1. Create milestone
    ok, milestone_num = create_milestone(phase_title)
    if not ok:
        return False, f"Failed to create milestone: {milestone_num}"

    # 2. Create task issues
    created = 0
    for task in tasks:
        task_labels = task.get("labels", [])
        if "status:draft" not in task_labels:
            task_labels.append("status:draft")

        ok_t, issue_num = create_task_issue(
            title=task["title"],
            body=task.get("body", ""),
            milestone=milestone_num,
            labels=task_labels,
        )
        if ok_t:
            created += 1

    # 3. Close proposal
    close_issue(proposal_num, f"Proposal accepted. Created Phase '{phase_title}' with {created}/{len(tasks)} tasks.")

    detail = f"Phase '{phase_title}' created: Milestone #{milestone_num}, {created}/{len(tasks)} tasks. Proposal #{proposal_num} closed."
    logger.info(detail)
    return True, detail


# ============================================================
# Post-hoc Quality Audit (Gate 1 safety net)
# ============================================================

def audit_task_issues(state: str = "open") -> list:
    """Scan all task issues and flag those missing acceptance criteria.

    This is the SAFETY NET for Gate 1. Even if a bot bypasses
    gh_ops.create_task_issue() and creates issues directly via `gh` CLI,
    this function catches them.

    Returns:
        List of dicts: [{number, title, issues: [str]}] for non-compliant issues.
    """
    skip_labels = {"type:phase-overview", "type:phase-proposal", "type:human-test"}
    ok, data = _run_gh(
        "issue", "list", "-R", GITHUB_REPO,
        "--state", state,
        "--json", "number,title,body,labels",
        json_output=True,
    )
    if not ok or not isinstance(data, list):
        logger.error("audit_task_issues: failed to fetch issues")
        return []

    flagged = []
    for issue in data:
        labels = {
            l["name"] if isinstance(l, dict) else l
            for l in issue.get("labels", [])
        }
        if labels & skip_labels:
            continue
        body = issue.get("body", "") or ""
        is_valid, issues = validate_task_body(body)
        if not is_valid:
            flagged.append({
                "number": issue["number"],
                "title": issue["title"],
                "issues": issues,
            })
    if flagged:
        logger.warning(
            f"audit_task_issues: {len(flagged)} issue(s) missing acceptance criteria: "
            + ", ".join(f"#{i['number']}" for i in flagged)
        )
    return flagged


# ============================================================
# GitHub Discussions — Product Ideas
# ============================================================

_DISCUSSION_CATEGORY_CACHE = {}


def _get_discussion_category_id(category_name: str = "Ideas") -> str:
    """Get the GraphQL node ID for a discussion category (cached)."""
    if category_name in _DISCUSSION_CATEGORY_CACHE:
        return _DISCUSSION_CATEGORY_CACHE[category_name]

    owner, repo = GITHUB_REPO.split("/")
    query = (
        '{ repository(owner: "%s", name: "%s") '
        '{ id discussionCategories(first: 20) { nodes { id name } } } }'
        % (owner, repo)
    )
    ok, data = _run_gh("api", "graphql", "-f", f"query={query}", json_output=True)
    if not ok:
        return ""

    repo_data = data.get("data", {}).get("repository", {})
    for cat in repo_data.get("discussionCategories", {}).get("nodes", []):
        _DISCUSSION_CATEGORY_CACHE[cat["name"]] = cat["id"]

    return _DISCUSSION_CATEGORY_CACHE.get(category_name, "")


def create_product_idea(title: str, body: str) -> tuple:
    """Create a GitHub Discussion in the 'Ideas' category.

    Gate 0: Validates idea challenge sections before creation.

    Returns:
        (success, url_or_error)
    """
    # Gate 0: Idea Challenge validation
    is_valid, missing = validate_idea_challenge(body)
    if not is_valid:
        logger.warning(f"[GATE0] Idea challenge validation failed: missing {missing}")
        return False, f"Idea challenge validation failed. Missing: {', '.join(missing)}"

    owner, repo = GITHUB_REPO.split("/")

    # Get repo ID + category ID
    query = (
        '{ repository(owner: "%s", name: "%s") { id } }' % (owner, repo)
    )
    ok, data = _run_gh("api", "graphql", "-f", f"query={query}", json_output=True)
    if not ok:
        return False, f"Failed to get repo ID: {data}"
    repo_id = data.get("data", {}).get("repository", {}).get("id", "")

    cat_id = _get_discussion_category_id("Ideas")
    if not cat_id:
        return False, "Discussion category 'Ideas' not found"

    mutation = (
        'mutation { createDiscussion(input: {'
        'repositoryId: "%s", categoryId: "%s", '
        'title: "%s", body: "%s"'
        '}) { discussion { url } } }'
        % (repo_id, cat_id, title.replace('"', '\\"'), body.replace('"', '\\"').replace('\n', '\\n'))
    )
    ok, result = _run_gh("api", "graphql", "-f", f"query={mutation}", json_output=True)
    if not ok:
        return False, f"Failed to create discussion: {result}"

    url = result.get("data", {}).get("createDiscussion", {}).get("discussion", {}).get("url", "")
    logger.info(f"Created product idea discussion: {url}")

    # Log Gate 0 pass
    try:
        from quality_metrics import log_gate0_result
        log_gate0_result(url, "PROCEED", {s[0]: True for s in _IDEA_CHALLENGE_SECTIONS})
    except Exception:
        pass

    return True, url


def create_retrospective(title: str, body: str) -> tuple:
    """Create GitHub Discussion in 'Retrospectives' category.

    Falls back to 'General' category if 'Retrospectives' doesn't exist.

    Returns:
        (success, url_or_error)
    """
    owner, repo = GITHUB_REPO.split("/")

    # Get repo ID
    query = (
        '{ repository(owner: "%s", name: "%s") { id } }' % (owner, repo)
    )
    ok, data = _run_gh("api", "graphql", "-f", f"query={query}", json_output=True)
    if not ok:
        return False, f"Failed to get repo ID: {data}"
    repo_id = data.get("data", {}).get("repository", {}).get("id", "")

    # Try Retrospectives, fallback to General
    cat_id = _get_discussion_category_id("Retrospectives")
    if not cat_id:
        cat_id = _get_discussion_category_id("General")
        if cat_id:
            logger.info("Discussion category 'Retrospectives' not found, using 'General'")
    if not cat_id:
        return False, "No suitable discussion category found (tried 'Retrospectives', 'General')"

    mutation = (
        'mutation { createDiscussion(input: {'
        'repositoryId: "%s", categoryId: "%s", '
        'title: "%s", body: "%s"'
        '}) { discussion { url } } }'
        % (repo_id, cat_id, title.replace('"', '\\"'), body.replace('"', '\\"').replace('\n', '\\n'))
    )
    ok, result = _run_gh("api", "graphql", "-f", f"query={mutation}", json_output=True)
    if not ok:
        return False, f"Failed to create discussion: {result}"

    url = result.get("data", {}).get("createDiscussion", {}).get("discussion", {}).get("url", "")
    logger.info(f"Created retrospective discussion: {url}")
    return True, url


# ============================================================
# Gate 0: Idea Challenge validation
# ============================================================

_IDEA_CHALLENGE_SECTIONS = [
    ("problem", ["problem", "vấn đề", "pain point", "## problem"]),
    ("competitive", ["competitive", "đối thủ", "competitor", "cạnh tranh", "## competitive"]),
    ("effort_impact", ["effort/impact", "effort:", "impact:", "size:", "t-shirt", "## effort"]),
    ("north_star", ["north star", "vision", "alignment", "## north star"]),
    ("kill_criteria", ["kill criteria", "kill:", "abandon", "dừng", "## kill"]),
]


def validate_idea_challenge(body: str) -> tuple:
    """Validate idea discussion body has all challenge sections.

    Returns:
        (is_valid, missing_sections)
    """
    if not body:
        return False, [s[0] for s in _IDEA_CHALLENGE_SECTIONS]
    body_lower = body.lower()
    missing = []
    for section_name, keywords in _IDEA_CHALLENGE_SECTIONS:
        if not any(kw in body_lower for kw in keywords):
            missing.append(section_name)
    return (len(missing) == 0, missing)


# ============================================================
# Gate 0.5: RFC validation
# ============================================================

_RFC_SECTIONS = [
    ("context", ["## context", "## why", "## background", "bối cảnh", "lý do", "### context"]),
    ("approach", ["## approach", "## proposed", "## design", "giải pháp", "thiết kế", "### approach"]),
    ("alternatives", ["## alternative", "alternative", "## option", "phương án", "### alternative"]),
    ("risks", ["## risk", "risk", "## rollback", "rollback", "rủi ro", "### risk"]),
]


def validate_rfc_body(body: str) -> tuple:
    """Validate phase overview body has RFC-required sections.

    Returns:
        (is_valid, missing_sections)
    """
    if not body:
        return False, [s[0] for s in _RFC_SECTIONS]
    body_lower = body.lower()
    missing = []
    for section_name, keywords in _RFC_SECTIONS:
        if not any(kw in body_lower for kw in keywords):
            missing.append(section_name)
    return (len(missing) == 0, missing)


def update_wiki_page(title: str, content: str) -> tuple:
    """Create or update a GitHub Wiki page via git-based wiki clone.

    Args:
        title: Page title (used as filename, e.g. 'Discovery-Tree-pdf-editor')
        content: Markdown content for the page

    Returns:
        (success, message)
    """
    import subprocess as _sp
    import tempfile as _tf

    owner, repo = GITHUB_REPO.split("/")
    wiki_url = f"https://github.com/{GITHUB_REPO}.wiki.git"

    with _tf.TemporaryDirectory() as tmp_dir:
        # Clone wiki repo
        result = _sp.run(
            ["git", "clone", "--depth=1", wiki_url, tmp_dir],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            # Wiki may not be initialized
            logger.warning(f"Wiki clone failed: {result.stderr.strip()}")
            return False, f"Wiki clone failed: {result.stderr.strip()}"

        # Write page
        page_file = os.path.join(tmp_dir, f"{title}.md")
        with open(page_file, "w") as f:
            f.write(content)

        # Commit and push
        _sp.run(["git", "add", "."], cwd=tmp_dir, capture_output=True)
        _sp.run(
            ["git", "commit", "-m", f"Update {title}"],
            cwd=tmp_dir, capture_output=True, text=True,
        )
        push = _sp.run(
            ["git", "push"], cwd=tmp_dir,
            capture_output=True, text=True, timeout=30,
        )
        if push.returncode != 0:
            logger.warning(f"Wiki push failed: {push.stderr.strip()}")
            return False, f"Wiki push failed: {push.stderr.strip()}"

    logger.info(f"Wiki page updated: {title}")
    return True, f"https://github.com/{GITHUB_REPO}/wiki/{title}"


def milestone_skips_rfc(phase: dict) -> bool:
    """Check if milestone has [skip:rfc] marker."""
    return "[skip:rfc]" in (phase.get("description") or "")


def milestone_skips_ship_checklist(phase: dict) -> bool:
    """Check if milestone has [skip:ship-checklist] marker."""
    return "[skip:ship-checklist]" in (phase.get("description") or "")
