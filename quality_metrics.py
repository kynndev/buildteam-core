"""
quality_metrics.py — Track quality gate metrics over time.

Logs metrics after each gate pass/fail to an append-only JSONL file.
Provides summary statistics for weekly review.

Storage: {PROJECT_DIR}/memory/.state/quality_metrics.jsonl
"""

import json
import logging
import os
from datetime import datetime, timedelta

from project_config import PROJECT_DIR

logger = logging.getLogger("QUALITY-METRICS")

METRICS_DIR = os.path.join(PROJECT_DIR, "memory", ".state")
METRICS_FILE = os.path.join(METRICS_DIR, "quality_metrics.jsonl")


def _ensure_dir():
    os.makedirs(METRICS_DIR, exist_ok=True)


def log_gate2_result(issue_number, passed, checks, lines_added, lines_removed, files_changed):
    """Log Gate 2 (automated check) result."""
    _ensure_dir()
    entry = {
        "type": "gate2",
        "issue": issue_number,
        "ts": datetime.utcnow().isoformat() + "Z",
        "passed": passed,
        "checks": {c["label"]: c["passed"] for c in checks},
        "lines_added": lines_added,
        "lines_removed": lines_removed,
        "files_changed": files_changed,
    }
    _append(entry)
    logger.info(f"Logged gate2 metric for #{issue_number}: passed={passed}")


def log_gate3_result(issue_number, verdict, issues_found, checklist):
    """Log Gate 3 (Gemini review) result."""
    _ensure_dir()
    entry = {
        "type": "gate3",
        "issue": issue_number,
        "ts": datetime.utcnow().isoformat() + "Z",
        "verdict": verdict,
        "issues_found": issues_found,
        "checklist": checklist,
    }
    _append(entry)
    logger.info(f"Logged gate3 metric for #{issue_number}: verdict={verdict}")


def log_gate6_result(milestone: int, discussion_url: str):
    """Log Gate 6 (post-ship metrics review) result."""
    _ensure_dir()
    _append({
        "type": "gate6_metrics_review",
        "milestone": milestone,
        "discussion": discussion_url,
        "ts": datetime.utcnow().isoformat() + "Z",
    })
    logger.info(f"Logged gate6 metric for milestone #{milestone}")


def log_gate7_result(milestone: int, retro_url: str, action_items: int):
    """Log Gate 7 (retrospective) result."""
    _ensure_dir()
    _append({
        "type": "gate7_retrospective",
        "milestone": milestone,
        "retro_url": retro_url,
        "action_items": action_items,
        "ts": datetime.utcnow().isoformat() + "Z",
    })
    logger.info(f"Logged gate7 metric for milestone #{milestone}")


def log_gate5_result(milestone: int, passed: bool, approver: str):
    """Log Gate 5 (ship checklist) result."""
    _ensure_dir()
    _append({
        "type": "gate5_ship_checklist",
        "milestone": milestone,
        "passed": passed,
        "approver": approver,
        "ts": datetime.utcnow().isoformat() + "Z",
    })
    logger.info(f"Logged gate5 metric for milestone #{milestone}: passed={passed}")


def log_gate4_result(issue_number, passed: bool, tester: str):
    """Log Gate 4 (human test) result."""
    _ensure_dir()
    _append({
        "type": "gate4_human_test",
        "issue": issue_number,
        "passed": passed,
        "tester": tester,
        "ts": datetime.utcnow().isoformat() + "Z",
    })
    logger.info(f"Logged gate4 metric for #{issue_number}: passed={passed}, tester={tester}")


def log_gate0_result(discussion_url: str, verdict: str, scores: dict):
    """Log Gate 0 (idea challenge) result."""
    _ensure_dir()
    _append({
        "type": "gate0_idea_challenge",
        "discussion": discussion_url,
        "verdict": verdict,
        "scores": scores,
        "ts": datetime.utcnow().isoformat() + "Z",
    })
    logger.info(f"Logged gate0 metric: verdict={verdict}")


def log_gate05_result(issue_number: int, passed: bool, missing_sections: list):
    """Log Gate 0.5 (RFC validation) result."""
    _ensure_dir()
    _append({
        "type": "gate05_rfc",
        "issue": issue_number,
        "passed": passed,
        "missing_sections": missing_sections,
        "ts": datetime.utcnow().isoformat() + "Z",
    })
    logger.info(f"Logged gate05 metric for #{issue_number}: passed={passed}")


def log_discovery_event(event_type, node_id, details=None):
    """Log discovery events for tracking and retrospective.

    event_type: tree_created | node_branched | node_decided |
                node_promoted | node_spawned | node_pruned | node_revisited
    """
    _ensure_dir()
    entry = {
        "type": "discovery",
        "event": event_type,
        "node_id": node_id,
        "ts": datetime.utcnow().isoformat() + "Z",
    }
    if details:
        entry["details"] = details
    _append(entry)
    logger.info(f"Logged discovery event: {event_type} node={node_id}")


def _append(entry):
    try:
        with open(METRICS_FILE, "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.error(f"Failed to write metrics: {e}")


def get_summary(days=7):
    """Compute summary stats for the last N days.

    Returns:
        {
            "period_days": int,
            "total_gate2": int,
            "gate2_first_pass_rate": float,  # 0.0–1.0
            "total_gate3": int,
            "gate3_approve_rate": float,
            "avg_lines_per_task": float,
            "total_issues": set of issue numbers,
        }
    """
    if not os.path.exists(METRICS_FILE):
        return {"period_days": days, "total_gate2": 0, "gate2_first_pass_rate": 0,
                "total_gate3": 0, "gate3_approve_rate": 0, "avg_lines_per_task": 0,
                "total_issues": set()}

    cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat() + "Z"
    gate2_entries = []
    gate3_entries = []

    try:
        with open(METRICS_FILE, "r") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("ts", "") < cutoff:
                    continue
                if entry["type"] == "gate2":
                    gate2_entries.append(entry)
                elif entry["type"] == "gate3":
                    gate3_entries.append(entry)
    except Exception as e:
        logger.error(f"Failed to read metrics: {e}")
        return {"period_days": days, "total_gate2": 0, "gate2_first_pass_rate": 0,
                "total_gate3": 0, "gate3_approve_rate": 0, "avg_lines_per_task": 0,
                "total_issues": set()}

    # Gate 2: first-pass rate (only count first attempt per issue)
    gate2_by_issue = {}
    for e in gate2_entries:
        issue = e["issue"]
        if issue not in gate2_by_issue:
            gate2_by_issue[issue] = e["passed"]

    gate2_first_pass = sum(1 for v in gate2_by_issue.values() if v)
    gate2_total = len(gate2_by_issue)

    # Gate 3: approve rate
    gate3_approves = sum(1 for e in gate3_entries if e.get("verdict") == "APPROVE")
    gate3_total = len(gate3_entries)

    # Avg lines per task
    total_lines = sum(e.get("lines_added", 0) + e.get("lines_removed", 0) for e in gate2_entries)
    avg_lines = total_lines / gate2_total if gate2_total else 0

    all_issues = set()
    for e in gate2_entries + gate3_entries:
        all_issues.add(e["issue"])

    return {
        "period_days": days,
        "total_gate2": gate2_total,
        "gate2_first_pass_rate": gate2_first_pass / gate2_total if gate2_total else 0,
        "total_gate3": gate3_total,
        "gate3_approve_rate": gate3_approves / gate3_total if gate3_total else 0,
        "avg_lines_per_task": round(avg_lines, 1),
        "total_issues": all_issues,
    }


def format_summary(days=7):
    """Format summary as human-readable text."""
    s = get_summary(days)
    return (
        f"## Quality Metrics — Last {s['period_days']} days\n\n"
        f"- **Tasks tracked**: {len(s['total_issues'])}\n"
        f"- **Gate 2 first-pass rate**: {s['gate2_first_pass_rate']:.0%} ({s['total_gate2']} tasks)\n"
        f"- **Gate 3 approve rate**: {s['gate3_approve_rate']:.0%} ({s['total_gate3']} reviews)\n"
        f"- **Avg lines changed/task**: {s['avg_lines_per_task']}\n"
    )


def generate_milestone_summary(milestone: int) -> str:
    """Aggregate quality metrics for issues in a milestone into markdown summary.

    Reads quality_metrics.jsonl, filters entries matching issue numbers
    from the given milestone, and produces a formatted summary.

    Args:
        milestone: Milestone number to summarize.

    Returns:
        Formatted markdown string, or empty string if no data.
    """
    # Get issue numbers for this milestone
    try:
        from gh_ops import list_milestone_issues
        issues = list_milestone_issues(milestone, state="all")
        issue_numbers = {i["number"] for i in issues}
    except Exception as e:
        logger.error(f"Failed to fetch milestone issues: {e}")
        return ""

    if not issue_numbers or not os.path.exists(METRICS_FILE):
        return ""

    # Read all metrics for these issues
    gate2_entries = []
    gate3_entries = []
    gate4_entries = []

    try:
        with open(METRICS_FILE, "r") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("issue") not in issue_numbers:
                    continue
                if entry["type"] == "gate2":
                    gate2_entries.append(entry)
                elif entry["type"] == "gate3":
                    gate3_entries.append(entry)
                elif entry["type"] == "gate4_human_test":
                    gate4_entries.append(entry)
    except Exception as e:
        logger.error(f"Failed to read metrics file: {e}")
        return ""

    if not gate2_entries and not gate3_entries and not gate4_entries:
        return ""

    # Gate 2: first-pass rate (only first attempt per issue)
    gate2_by_issue = {}
    for e in gate2_entries:
        issue = e["issue"]
        if issue not in gate2_by_issue:
            gate2_by_issue[issue] = e["passed"]
    gate2_first_pass = sum(1 for v in gate2_by_issue.values() if v)
    gate2_total = len(gate2_by_issue)

    # Gate 3: approve/reject counts
    gate3_approves = sum(1 for e in gate3_entries if e.get("verdict") == "APPROVE")
    gate3_rejects = sum(1 for e in gate3_entries if e.get("verdict") == "REJECT")
    gate3_total = len(gate3_entries)

    # Gate 4: human test results
    gate4_pass = sum(1 for e in gate4_entries if e.get("passed"))
    gate4_total = len(gate4_entries)

    # Lines changed
    total_added = sum(e.get("lines_added", 0) for e in gate2_entries)
    total_removed = sum(e.get("lines_removed", 0) for e in gate2_entries)

    # Build markdown
    lines = [f"## Quality Summary — Milestone #{milestone}\n"]
    lines.append(f"**Tasks**: {len(issue_numbers)} issues\n")

    if gate2_total:
        rate = gate2_first_pass / gate2_total
        lines.append(f"**Gate 2 (Auto Checks)**: {rate:.0%} first-pass rate ({gate2_first_pass}/{gate2_total})")

    if gate3_total:
        rate = gate3_approves / gate3_total
        lines.append(f"**Gate 3 (Diff Review)**: {rate:.0%} approve rate ({gate3_approves} approved, {gate3_rejects} rejected)")

    if gate4_total:
        rate = gate4_pass / gate4_total
        lines.append(f"**Gate 4 (Human Test)**: {rate:.0%} pass rate ({gate4_pass}/{gate4_total})")

    lines.append(f"**Lines changed**: +{total_added} / -{total_removed}")

    return "\n".join(lines) + "\n"


def _read_entries() -> list:
    """Read all entries from the metrics JSONL file."""
    if not os.path.exists(METRICS_FILE):
        return []
    entries = []
    try:
        with open(METRICS_FILE, "r") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        logger.error(f"Failed to read metrics: {e}")
    return entries


def _get_milestone_issues(milestone: int) -> set:
    """Get issue numbers for a milestone."""
    try:
        from gh_ops import list_milestone_issues
        issues = list_milestone_issues(milestone, state="all")
        return {i["number"] for i in issues}
    except Exception:
        return set()


def generate_retrospective_data(milestone: int) -> dict:
    """Aggregate all gate metrics for retrospective analysis.

    Returns dict with gate_summary, rejections, total_tasks, comparison.
    """
    entries = _read_entries()
    issue_numbers = _get_milestone_issues(milestone)

    # Filter entries relevant to this milestone
    milestone_entries = [
        e for e in entries
        if e.get("milestone") == milestone or e.get("issue") in issue_numbers
    ]

    # Check if retro already created
    retro_entries = [e for e in entries if e.get("type") == "gate7_retrospective" and e.get("milestone") == milestone]
    if retro_entries:
        return {"retro_already_created": True}

    # Gate summary
    gate_types = {
        "Gate 0": "gate0_idea_challenge",
        "Gate 0.5": "gate05_rfc",
        "Gate 2": "gate2",
        "Gate 3": "gate3",
        "Gate 4": "gate4_human_test",
        "Gate 5": "gate5_ship_checklist",
    }

    gate_summary = {}
    for gate_name, gate_type in gate_types.items():
        gate_entries = [e for e in milestone_entries if e.get("type") == gate_type]
        total = len(gate_entries)
        if total == 0:
            continue
        passed = sum(1 for e in gate_entries if e.get("passed") or e.get("verdict") in ("APPROVE", "PROCEED"))
        gate_summary[gate_name] = {
            "total": total,
            "passed": passed,
            "pass_rate": passed / total if total else 0,
        }

    # Rejections
    rejections = [
        e for e in milestone_entries
        if e.get("verdict") == "REJECT" or (e.get("passed") is False and e.get("type") in ("gate2", "gate3"))
    ]

    # Comparison with previous milestone
    comparison = _compare_with_previous(milestone, entries)

    return {
        "gate_summary": gate_summary,
        "rejections": rejections,
        "total_tasks": len(issue_numbers),
        "comparison": comparison,
        "action_item_count": 0,
        "retro_already_created": False,
    }


def _compare_with_previous(milestone: int, entries: list = None) -> dict:
    """Compare metrics with previous milestone."""
    if entries is None:
        entries = _read_entries()

    # Find previous milestone number
    try:
        from gh_ops import list_milestones
        all_ms = list_milestones(state="all")
        ms_numbers = sorted([m.get("number", 0) for m in all_ms])
        idx = ms_numbers.index(milestone) if milestone in ms_numbers else -1
        if idx <= 0:
            return {}
        prev_ms = ms_numbers[idx - 1]
    except Exception:
        return {}

    prev_issues = _get_milestone_issues(prev_ms)
    curr_issues = _get_milestone_issues(milestone)

    return {
        "previous_milestone": prev_ms,
        "task_delta": f"{len(curr_issues)} vs {len(prev_issues)} (prev)",
    }
