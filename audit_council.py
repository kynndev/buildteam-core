"""
audit_council.py — Automated codebase health audit.

Runs at phase completion or on-demand. Checks:
1. Quality metrics trends (from quality_metrics.py)
2. Codebase health (dead code, large files, TODO density)
3. Gate compliance (any tasks that bypassed gates)

Results posted as GitHub issue in the project repo.
"""

import logging
import subprocess

from project_config import PROJECT_DIR

logger = logging.getLogger("AUDIT-COUNCIL")


def _run_cmd(cmd, timeout=30):
    """Run shell command in project dir, return stdout."""
    try:
        result = subprocess.run(
            cmd, shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=timeout,
        )
        return result.stdout.strip()
    except Exception as e:
        return f"(error: {e})"


def check_codebase_health():
    """Run automated codebase health checks.

    Returns dict with findings.
    """
    findings = []

    # 1. Large files (> 500 lines)
    large_files = []
    py_files = _run_cmd("find . -name '*.py' -not -path './.venv/*' -not -path './node_modules/*' -not -path './.vscode/*' -not -path './.antigravity/*' -not -path './.git/*' -maxdepth 3")
    for f in py_files.split("\n"):
        f = f.strip()
        if not f:
            continue
        wc = _run_cmd(f"wc -l < '{f}'")
        try:
            lines = int(wc.strip())
            if lines > 500:
                large_files.append({"file": f, "lines": lines})
        except ValueError:
            pass
    if large_files:
        large_files.sort(key=lambda x: x["lines"], reverse=True)
        findings.append({
            "check": "large_files",
            "severity": "warning",
            "detail": f"{len(large_files)} files > 500 lines",
            "items": large_files[:10],
        })

    # 2. TODO/FIXME/HACK density
    todo_count = _run_cmd("grep -rn 'TODO\\|FIXME\\|HACK\\|XXX' --include='*.py' --exclude-dir=.venv --exclude-dir=.vscode --exclude-dir=.antigravity --exclude-dir=node_modules . 2>/dev/null | wc -l")
    try:
        todos = int(todo_count.strip())
        if todos > 10:
            findings.append({
                "check": "todo_density",
                "severity": "warning",
                "detail": f"{todos} TODO/FIXME/HACK markers in codebase",
            })
    except ValueError:
        pass

    # 3. Unused imports (basic check via ruff if available)
    ruff_output = _run_cmd("ruff check --select F401 . 2>/dev/null | head -20")
    if ruff_output and "F401" in ruff_output:
        unused_count = ruff_output.count("F401")
        findings.append({
            "check": "unused_imports",
            "severity": "info",
            "detail": f"{unused_count} unused imports detected",
            "items": ruff_output[:500],
        })

    # 4. Hardcoded secrets scan (basic patterns)
    secret_patterns = [
        "api_key\\s*=\\s*['\"]",
        "password\\s*=\\s*['\"]",
        "secret\\s*=\\s*['\"]",
        "token\\s*=\\s*['\"][A-Za-z0-9]",
    ]
    for pattern in secret_patterns:
        hits = _run_cmd(f"grep -rnI '{pattern}' --include='*.py' . 2>/dev/null | grep -v 'os.getenv\\|os.environ\\|_env\\|# noqa' | head -5")
        if hits.strip():
            findings.append({
                "check": "hardcoded_secrets",
                "severity": "critical",
                "detail": f"Potential hardcoded secret matching: {pattern}",
                "items": hits[:300],
            })

    # 5. Git churn (files changed most in last 20 commits)
    churn = _run_cmd("git log --oneline -20 --name-only --pretty=format: | sort | uniq -c | sort -rn | head -10")
    if churn:
        findings.append({
            "check": "churn_hotspots",
            "severity": "info",
            "detail": "Most-changed files in last 20 commits",
            "items": churn,
        })

    return findings


def run_full_audit():
    """Run full audit: health checks + quality metrics.

    Returns structured audit report.
    """
    report = {
        "type": "full_audit",
        "health_findings": [],
        "metrics_summary": None,
        "gate_compliance": None,
    }

    # 1. Codebase health
    report["health_findings"] = check_codebase_health()

    # 2. Quality metrics summary
    try:
        from quality_metrics import format_summary, get_summary
        report["metrics_summary"] = get_summary(days=30)
        report["metrics_text"] = format_summary(days=30)
    except Exception as e:
        report["metrics_text"] = f"(metrics unavailable: {e})"

    # 3. Gate compliance (check for tasks that might have bypassed gates)
    try:
        import gh_ops
        flagged = gh_ops.audit_task_issues("open")
        if flagged:
            report["gate_compliance"] = {
                "issues_missing_criteria": len(flagged),
                "details": [{"number": t["number"], "issues": t["issues"]} for t in flagged[:10]],
            }
    except Exception as e:
        report["gate_compliance"] = {"error": str(e)}

    return report


def format_audit_report(report):
    """Format audit report as GitHub issue body."""
    lines = ["# Codebase Audit Report\n"]

    # Health findings
    lines.append("## Codebase Health\n")
    if not report["health_findings"]:
        lines.append("No issues found.\n")
    else:
        for f in report["health_findings"]:
            icon = {"critical": "🔴", "warning": "🟡", "info": "🔵"}.get(f["severity"], "⚪")
            lines.append(f"### {icon} {f['check']}: {f['detail']}\n")
            items = f.get("items")
            if items:
                if isinstance(items, list):
                    for item in items[:5]:
                        if isinstance(item, dict):
                            lines.append(f"- `{item.get('file', '')}`: {item.get('lines', '')} lines")
                        else:
                            lines.append(f"- {item}")
                elif isinstance(items, str):
                    lines.append(f"```\n{items[:500]}\n```")
                lines.append("")

    # Metrics
    lines.append("## Quality Metrics\n")
    lines.append(report.get("metrics_text", "(unavailable)"))
    lines.append("")

    # Gate compliance
    lines.append("## Gate Compliance\n")
    gc = report.get("gate_compliance")
    if gc is None:
        lines.append("All tasks compliant.\n")
    elif "error" in gc:
        lines.append(f"Error checking compliance: {gc['error']}\n")
    else:
        count = gc.get("issues_missing_criteria", 0)
        lines.append(f"**{count} task(s) missing acceptance criteria:**\n")
        for d in gc.get("details", []):
            lines.append(f"- #{d['number']}: {', '.join(d['issues'])}")
        lines.append("")

    lines.append("\n---\n_Auto-generated by audit_council.py_")
    return "\n".join(lines)
