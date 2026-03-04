"""
quality_gate.py — Automated quality checks before task completion (Gate 2).

Runs linter and test suite automatically. Results are machine-generated
and unfakeable — Claude cannot fabricate passing results.

Hooked into gh_ops.update_task_status("review") — blocks status change
if checks fail.

Config in project.conf:
    [quality]
    linter_cmd = ruff check .
    test_cmd = python3 -m pytest tests/ -v
"""

import logging
import os
import subprocess
import time

from project_config import (
    BUILD_MACOS_SCRIPT,
    BUILD_OUTPUT,
    BUILD_WINDOWS_SCRIPT,
    PROJECT_DIR,
    QUALITY_LINTER_CMD,
    QUALITY_TEST_CMD,
)

logger = logging.getLogger("QUALITY-GATE")

# Timeout for each check (seconds)
CHECK_TIMEOUT = 120


def _run_check(cmd: str, label: str) -> dict:
    """Run a single quality check command.

    Returns:
        {
            "label": str,
            "cmd": str,
            "passed": bool,
            "exit_code": int,
            "output": str,
            "duration_s": float,
        }
    """
    if not cmd:
        return {"label": label, "cmd": "", "passed": True,
                "exit_code": 0, "output": "(skipped — no command configured)", "duration_s": 0}
    start = time.time()
    try:
        result = subprocess.run(
            cmd, shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=CHECK_TIMEOUT,
        )
        output = (result.stdout + result.stderr).strip()
        # Truncate very long output
        if len(output) > 5000:
            output = output[:5000] + "\n\n... [TRUNCATED]"
        return {
            "label": label,
            "cmd": cmd,
            "passed": result.returncode == 0,
            "exit_code": result.returncode,
            "output": output,
            "duration_s": round(time.time() - start, 1),
        }
    except subprocess.TimeoutExpired:
        return {
            "label": label,
            "cmd": cmd,
            "passed": False,
            "exit_code": -1,
            "output": f"TIMEOUT after {CHECK_TIMEOUT}s",
            "duration_s": CHECK_TIMEOUT,
        }
    except Exception as e:
        return {
            "label": label,
            "cmd": cmd,
            "passed": False,
            "exit_code": -1,
            "output": f"ERROR: {e}",
            "duration_s": round(time.time() - start, 1),
        }


def _get_git_diff_stat() -> dict:
    """Get git diff stats for current changes."""
    try:
        result = subprocess.run(
            "git diff --stat HEAD", shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=10,
        )
        stat = result.stdout.strip()
        # Count lines changed
        numstat = subprocess.run(
            "git diff --numstat HEAD", shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=10,
        )
        added = 0
        removed = 0
        for line in numstat.stdout.strip().split("\n"):
            parts = line.split("\t")
            if len(parts) >= 2:
                try:
                    added += int(parts[0])
                    removed += int(parts[1])
                except ValueError:
                    pass
        return {
            "diff_stat": stat if stat else "(no changes)",
            "lines_added": added,
            "lines_removed": removed,
        }
    except Exception as e:
        return {"diff_stat": f"(error: {e})", "lines_added": 0, "lines_removed": 0}


def run_quality_checks() -> dict:
    """Run all quality checks for the current project.

    Returns:
        {
            "passed": bool,          # True only if ALL checks pass
            "checks": [check_dict],  # Results from each check
            "diff": dict,            # Git diff stats
            "summary": str,          # Human-readable summary
        }
    """
    checks = []

    # 1. Linter
    linter = _run_check(QUALITY_LINTER_CMD, "linter")
    checks.append(linter)

    # 2. Test suite
    tests = _run_check(QUALITY_TEST_CMD, "tests")
    checks.append(tests)

    # 3. Git diff stats
    diff = _get_git_diff_stat()

    # Overall pass/fail
    all_passed = all(c["passed"] for c in checks)

    # Build summary
    lines = ["## Quality Gate Results\n"]
    for c in checks:
        icon = "PASS" if c["passed"] else "FAIL"
        if not c["cmd"]:
            lines.append(f"- **{c['label']}**: ⏭ skipped (not configured)")
        else:
            lines.append(f"- **{c['label']}**: {icon} (exit {c['exit_code']}, {c['duration_s']}s)")
            if not c["passed"] and c["output"]:
                # Include failure output for debugging
                lines.append(f"  ```\n  {c['output'][:1000]}\n  ```")

    lines.append(f"\n**Changes**: +{diff['lines_added']} -{diff['lines_removed']} lines")
    if diff["diff_stat"] and diff["diff_stat"] != "(no changes)":
        lines.append(f"```\n{diff['diff_stat'][:500]}\n```")

    verdict = "PASSED" if all_passed else "BLOCKED"
    lines.insert(0, f"**Quality Gate: {verdict}**\n")

    summary = "\n".join(lines)

    result = {
        "passed": all_passed,
        "checks": checks,
        "diff": diff,
        "summary": summary,
    }

    if all_passed:
        logger.info(f"Quality gate PASSED — linter: {linter['passed']}, tests: {tests['passed']}")
    else:
        failed = [c["label"] for c in checks if not c["passed"]]
        logger.warning(f"Quality gate BLOCKED — failed: {', '.join(failed)}")

    return result


def format_for_issue_comment(result: dict, is_trivial: bool = False) -> str:
    """Format quality gate results as a GitHub issue comment."""
    trivial_note = "\n\n**[TRIVIAL]** Auto-approval eligible." if is_trivial else ""
    return (
        "## 🔒 Quality Gate Report (Auto-Generated)\n\n"
        f"{result['summary']}{trivial_note}\n\n"
        "_This report was generated automatically by the quality gate system. "
        "Results are machine-run and cannot be modified by the developer._"
    )


def run_build_scripts() -> dict:
    """Run build scripts from project.conf [build] section.

    Returns:
        {
            "passed": bool,
            "builds": [check_dict],
            "output_path": str,
            "summary": str,
        }
    """
    import platform
    builds = []

    sys_name = platform.system()
    if sys_name == "Darwin" and BUILD_MACOS_SCRIPT:
        builds.append(_run_check(BUILD_MACOS_SCRIPT, "build:macos"))
    elif sys_name == "Windows" and BUILD_WINDOWS_SCRIPT:
        builds.append(_run_check(BUILD_WINDOWS_SCRIPT, "build:windows"))
    elif BUILD_MACOS_SCRIPT:
        builds.append(_run_check(BUILD_MACOS_SCRIPT, "build:macos"))
    elif BUILD_WINDOWS_SCRIPT:
        builds.append(_run_check(BUILD_WINDOWS_SCRIPT, "build:windows"))

    if not builds:
        return {
            "passed": True,
            "builds": [],
            "output_path": BUILD_OUTPUT,
            "summary": "Build: skipped (no build scripts configured)",
        }

    all_passed = all(b["passed"] for b in builds)
    lines = []
    for b in builds:
        icon = "PASS" if b["passed"] else "FAIL"
        lines.append(f"- **{b['label']}**: {icon} (exit {b['exit_code']}, {b['duration_s']}s)")
        if not b["passed"] and b["output"]:
            lines.append(f"  ```\n  {b['output'][:2000]}\n  ```")

    summary = "## Build Results\n\n" + "\n".join(lines)
    if BUILD_OUTPUT:
        summary += f"\n\n**Build output**: `{BUILD_OUTPUT}`"

    return {
        "passed": all_passed,
        "builds": builds,
        "output_path": BUILD_OUTPUT,
        "summary": summary,
    }


# ============================================================
# Gate 5: Ship Checklist
# ============================================================


def _get_recent_changed_files() -> list:
    """Get list of changed files in recent commits (single git call)."""
    try:
        result = subprocess.run(
            "git diff --name-only HEAD~5..HEAD", shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return []
        return result.stdout.strip().split("\n") if result.stdout.strip() else []
    except Exception as e:
        logger.debug(f"Failed to get changed files: {e}")
        return []


def generate_ship_checklist(milestone: int) -> dict:
    """Analyze milestone changes, generate deployment checklist.

    Returns:
        {
            "items": [{"check": str, "auto_passed": bool, "detail": str}],
            "auto_pass_count": int,
            "manual_required": int,
        }
    """
    items = []

    # Single git call for all file-based checks
    changed_files = _get_recent_changed_files()

    # 1. Build artifacts ready
    build_ready = bool(BUILD_OUTPUT) and os.path.exists(
        os.path.join(PROJECT_DIR, BUILD_OUTPUT)
    ) if BUILD_OUTPUT else False
    items.append({
        "check": "Build artifacts ready",
        "auto_passed": build_ready,
        "detail": f"`{BUILD_OUTPUT}`" if BUILD_OUTPUT else "No build output configured",
    })

    # 2. Check config changes (.env, project.conf)
    config_files = [f for f in changed_files if f.endswith((".env", ".conf", ".ini", ".toml", ".yaml", ".yml"))]
    config_changed = len(config_files) > 0
    items.append({
        "check": "Config changes documented",
        "auto_passed": not config_changed,
        "detail": f"Changed: {', '.join(config_files)}" if config_changed else "No config files changed",
    })

    # 3. Migration scripts
    migration_files = [f for f in changed_files if "migration" in f.lower() or "alembic" in f.lower()]
    has_migrations = len(migration_files) > 0
    items.append({
        "check": "Migration scripts included (if needed)",
        "auto_passed": True,  # Informational
        "detail": f"Migrations: {', '.join(migration_files)}" if has_migrations else "No migration files detected",
    })

    # 4. CHANGELOG updated
    changelog_files = [f for f in changed_files if "changelog" in f.lower()]
    changelog_updated = len(changelog_files) > 0
    items.append({
        "check": "CHANGELOG updated",
        "auto_passed": changelog_updated,
        "detail": "CHANGELOG found in recent changes" if changelog_updated else "No CHANGELOG update detected",
    })

    # 5. Rollback plan
    items.append({
        "check": "Rollback plan documented",
        "auto_passed": False,  # Always manual
        "detail": "Verify rollback plan exists in phase overview or ship checklist",
    })

    auto_pass = sum(1 for i in items if i["auto_passed"])
    return {
        "items": items,
        "auto_pass_count": auto_pass,
        "manual_required": len(items) - auto_pass,
    }


# ============================================================
# Gate 3: Diff for review
# ============================================================

DIFF_MAX_LINES = 500


def get_diff_for_review():
    """Get git diff for Gemini code review, with smart truncation.

    Returns:
        {
            "diff_text": str,       # Actual diff (or truncated)
            "file_list": str,       # Changed files with status (M/A/D)
            "total_lines": int,     # Total diff lines before truncation
            "truncated": bool,
            "stat": dict,           # From _get_git_diff_stat()
        }
    """
    try:
        # Uncommitted changes (staged + unstaged)
        result = subprocess.run(
            "git diff HEAD", shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=30,
        )
        full_diff = result.stdout.strip()

        # If no uncommitted changes, show last commit diff
        if not full_diff:
            result = subprocess.run(
                "git diff HEAD~1..HEAD", shell=True, cwd=PROJECT_DIR,
                capture_output=True, text=True, timeout=30,
            )
            full_diff = result.stdout.strip()

        diff_lines = full_diff.split("\n") if full_diff else []
        total_lines = len(diff_lines)

        # File list (name + status)
        file_result = subprocess.run(
            "git diff --name-status HEAD", shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=10,
        )
        file_list = file_result.stdout.strip()
        if not file_list:
            file_result = subprocess.run(
                "git diff --name-status HEAD~1..HEAD", shell=True, cwd=PROJECT_DIR,
                capture_output=True, text=True, timeout=10,
            )
            file_list = file_result.stdout.strip()

        stat = _get_git_diff_stat()

        # Truncate if too large
        if total_lines <= DIFF_MAX_LINES:
            diff_text = full_diff
            truncated = False
        else:
            diff_text = "\n".join(diff_lines[:DIFF_MAX_LINES])
            diff_text += (
                f"\n\n... [TRUNCATED — showing {DIFF_MAX_LINES}/{total_lines} lines. "
                f"Full diff: {total_lines} lines across files listed above]"
            )
            truncated = True

        return {
            "diff_text": diff_text if diff_text else "(no changes detected)",
            "file_list": file_list if file_list else "(no files changed)",
            "total_lines": total_lines,
            "truncated": truncated,
            "stat": stat,
        }
    except Exception as e:
        logger.error(f"get_diff_for_review failed: {e}")
        return {
            "diff_text": f"(error getting diff: {e})",
            "file_list": "(error)",
            "total_lines": 0,
            "truncated": False,
            "stat": {"diff_stat": "(error)", "lines_added": 0, "lines_removed": 0},
        }
