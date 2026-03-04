#!/usr/bin/env python3
"""
Gemini CLI — Interactive AI assistant powered by Google Gemini.
Works like Claude Code but uses Gemini with tool calling.

Usage:
  python3 gemini_cli.py              # Interactive REPL
  python3 gemini_cli.py "your prompt" # One-shot mode
  python3 gemini_cli.py --system-file /path/to/file.txt "prompt"
"""

import argparse
import asyncio
import json
import os
import readline
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

# Load .env from launch directory, fallback to script directory
_launch_dir = Path(os.getcwd())
_script_dir = Path(__file__).resolve().parent
if (_launch_dir / ".env").exists():
    load_dotenv(_launch_dir / ".env")
elif (_script_dir / ".env").exists():
    load_dotenv(_script_dir / ".env")

import google.generativeai as genai

# --- Config ---
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
PROJECT_DIR = os.getenv("PROJECT_DIR", "")
if not PROJECT_DIR:
    if (_launch_dir / "project.conf").exists():
        PROJECT_DIR = str(_launch_dir.parent.parent)
    else:
        PROJECT_DIR = str(_launch_dir)

DEFAULT_MODEL = "gemini-2.5-flash"
MAX_TOOL_ITERATIONS = 30

# --- Colors ---
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"


# =====================================================================
#  TOOL FUNCTIONS — shared by Gemini CLI, Gemini bot, and GPT fallback
# =====================================================================

def _resolve_path(path: str) -> str:
    """Resolve a path relative to PROJECT_DIR."""
    if os.path.isabs(path):
        return os.path.abspath(path)
    return os.path.abspath(os.path.join(PROJECT_DIR, path.lstrip("/")))


def list_dir(path: str) -> str:
    """Lists contents of a directory. Accepts absolute or project-relative paths."""
    try:
        abs_path = _resolve_path(path)
        items = os.listdir(abs_path)
        output = []
        for item in sorted(items):
            item_path = os.path.join(abs_path, item)
            suffix = "/" if os.path.isdir(item_path) else ""
            output.append(f"{item}{suffix}")
        return "\n".join(output) if output else "Directory is empty."
    except Exception as e:
        return f"Error: {e}"


def read_file(path: str, offset: int = 0, limit: int = 0) -> str:
    """Reads content of a file. offset=line offset (0-based), limit=max lines."""
    try:
        abs_path = _resolve_path(path)
        with open(abs_path, "r") as f:
            lines = f.readlines()
        if offset > 0:
            lines = lines[offset:]
        if limit > 0:
            lines = lines[:limit]
        content = "".join(lines)
        if len(content) > 100000:
            return content[:100000] + f"\n\n... [TRUNCATED — {len(content)} chars total]"
        return content
    except Exception as e:
        return f"Error: {e}"


def write_file(path: str, content: str, append: bool = False) -> str:
    """Writes content to a file. Creates parent directories if needed. Set append=True to append."""
    try:
        abs_path = _resolve_path(path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        mode = "a" if append else "w"
        with open(abs_path, mode) as f:
            f.write(content)
        return f"OK: {'Appended' if append else 'Wrote'} {len(content)} chars to {abs_path}"
    except Exception as e:
        return f"Error: {e}"


def edit_file(path: str, old_string: str, new_string: str) -> str:
    """Replace exact string in a file. old_string must be unique."""
    try:
        abs_path = _resolve_path(path)
        with open(abs_path, "r") as f:
            content = f.read()
        count = content.count(old_string)
        if count == 0:
            return f"Error: old_string not found in {abs_path}"
        if count > 1:
            return f"Error: old_string found {count} times — must be unique. Provide more context."
        new_content = content.replace(old_string, new_string, 1)
        with open(abs_path, "w") as f:
            f.write(new_content)
        return f"OK: Replaced in {abs_path} ({len(old_string)} chars -> {len(new_string)} chars)"
    except Exception as e:
        return f"Error: {e}"


def run_command(command: str) -> str:
    """Executes a bash command in the project directory."""
    try:
        from bot_commons import validate_command
        allowed, reason = validate_command(command)
        if not allowed:
            return f"⛔ Command blocked: {reason}"
    except ImportError:
        pass  # standalone mode — skip validation
    try:
        result = subprocess.run(
            command, shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=300
        )
        output = result.stdout + result.stderr
        if len(output) > 80000:
            output = output[:80000] + "\n\n... [TRUNCATED]"
        return output if output else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Command timed out after 300s."
    except Exception as e:
        return f"Error: {e}"


def grep_search(query: str, path: str = ".", include: str = "") -> str:
    """Searches for regex pattern recursively in files."""
    try:
        abs_path = _resolve_path(path)
        cmd = ["grep", "-r", "-n", "--color=never"]
        if include:
            for ext in include.split(","):
                cmd.extend(["--include", ext.strip()])
        else:
            for ext in ["*.py", "*.dart", "*.rs", "*.md", "*.yaml", "*.json",
                         "*.toml", "*.sh", "*.conf", "*.txt", "*.tsx", "*.ts", "*.js"]:
                cmd.extend(["--include", ext])
        cmd.extend(["--exclude-dir=.git", "--exclude-dir=build",
                     "--exclude-dir=.dart_tool", "--exclude-dir=node_modules"])
        cmd.extend([query, abs_path])
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        output = result.stdout if result.stdout else "No matches found."
        if len(output) > 50000:
            output = output[:50000] + "\n\n... [TRUNCATED]"
        return output
    except Exception as e:
        return f"Error: {e}"


# =====================================================================
#  GITHUB OPS TOOLS — wrappers around gh_ops.py for Gemini AI
# =====================================================================

def _lazy_gh_ops():
    """Lazy import gh_ops to avoid circular imports and allow standalone CLI usage."""
    try:
        import gh_ops
        return gh_ops
    except ImportError:
        return None


def gh_sign_off_task(number: int, comment: str = "") -> str:
    """Sign off on a GitHub issue as Gemini (adds sign-off:gemini label + comment).

    Args:
        number: Issue number.
        comment: Optional comment explaining the sign-off decision.
    """
    number = int(number)  # Gemini SDK passes float (144.0) from JSON
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    ok, detail = gh.sign_off_task(number, "gemini", comment)
    return f"OK: {detail}" if ok else f"Error: {detail}"


_CLOSE_REQUIRED_STAGES = ("stage:implemented", "stage:impl-reviewed", "stage:tested")


def gh_close_issue(number: int, comment: str = "") -> str:
    """Close a GitHub issue (marks task as done).

    WORKFLOW GATE: Issue MUST have ALL of these labels before closing:
      - stage:implemented   (code done)
      - stage:impl-reviewed (review/sign-off done)
      - stage:tested        (tests pass, BUILD GATE verified)

    Args:
        number: Issue number to close.
        comment: Optional closing comment.
    """
    number = int(number)
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"

    # Workflow gate: require all stage labels
    try:
        issue = gh.get_issue(number)
        if issue:
            labels = {l["name"] if isinstance(l, dict) else str(l) for l in issue.get("labels", [])}
            # Phase overview issues (type:phase-overview) are exempt — closed when all tasks done
            if "type:phase-overview" not in labels:
                missing = [s for s in _CLOSE_REQUIRED_STAGES if s not in labels]
                if missing:
                    return (
                        f"BLOCKED: Cannot close #{number} — missing required stage labels: {', '.join(missing)}. "
                        f"Workflow: draft → approved → in-progress → stage:implemented → stage:impl-reviewed → stage:tested → close. "
                        f"Current labels: {', '.join(sorted(labels))}"
                    )
    except Exception:
        pass  # If check fails, allow close (don't block on guard errors)

    ok, detail = gh.close_issue(number, comment)
    return f"OK: {detail}" if ok else f"Error: {detail}"


def gh_update_task_status(number: int, new_status: str) -> str:
    """Update the status label of a GitHub issue.

    Args:
        number: Issue number.
        new_status: One of: draft, approved, in-progress, review, blocked
    """
    number = int(number)
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    ok, detail = gh.update_task_status(number, new_status)
    return f"OK: {detail}" if ok else f"Error: {detail}"


_VALID_STAGES = {"stage:implemented", "stage:impl-reviewed", "stage:tested"}

# Ordered prerequisites: each stage requires all previous stages
_STAGE_PREREQUISITES = {
    "stage:implemented": [],
    "stage:impl-reviewed": ["stage:implemented"],
    "stage:tested": ["stage:implemented", "stage:impl-reviewed"],
}


def gh_add_stage_label(number: int, stage: str) -> str:
    """Add a workflow stage label to an issue. Enforces strict ordering:
      1. stage:implemented   → Claude finished coding + tests pass
      2. stage:impl-reviewed → Gemini reviewed the implementation (REQUIRES stage:implemented)
      3. stage:tested        → BUILD GATE verified (REQUIRES stage:implemented + stage:impl-reviewed)

    Args:
        number: Issue number.
        stage: One of: stage:implemented, stage:impl-reviewed, stage:tested
    """
    number = int(number)
    if stage not in _VALID_STAGES:
        return f"Error: invalid stage '{stage}'. Must be one of: {', '.join(sorted(_VALID_STAGES))}"
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"

    # Enforce ordering: check prerequisites
    try:
        issue = gh.get_issue(number)
        if issue:
            labels = {l["name"] if isinstance(l, dict) else str(l) for l in issue.get("labels", [])}
            missing = [p for p in _STAGE_PREREQUISITES.get(stage, []) if p not in labels]
            if missing:
                return (
                    f"BLOCKED: Cannot add {stage} to #{number} — missing prerequisites: {', '.join(missing)}. "
                    f"Order: stage:implemented → stage:impl-reviewed → stage:tested."
                )
    except Exception as e:
        print(f"[WARN] Could not check stage prerequisites for #{number}: {e}", file=sys.stderr)

    ok, detail = gh.add_label(number, stage)
    if not ok:
        return f"Error: {detail}"

    # Auto-close: if all 3 stages are now present, close the issue
    try:
        issue = gh.get_issue(number)
        if issue:
            labels = {l["name"] if isinstance(l, dict) else str(l) for l in issue.get("labels", [])}
            if all(s in labels for s in _CLOSE_REQUIRED_STAGES):
                if "type:phase-overview" not in labels:
                    close_ok, close_detail = gh.close_issue(number, "All stage labels verified. Auto-closing.")
                    if close_ok:
                        return f"OK: added {stage} to #{number}. All stages complete — issue auto-closed ✅"
    except Exception as e:
        print(f"[WARN] Could not check auto-close for #{number}: {e}", file=sys.stderr)

    return f"OK: added {stage} to #{number}"


def gh_add_comment(number: int, body: str) -> str:
    """Add a comment to a GitHub issue.

    Args:
        number: Issue number.
        body: Comment body (markdown).
    """
    number = int(number)
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    ok, detail = gh.add_comment(number, body)
    return f"OK: {detail}" if ok else f"Error: {detail}"


def gh_add_label(number: int, label: str) -> str:
    """Add any label to a GitHub issue.

    Args:
        number: Issue number.
        label: Label name to add (e.g. 'bot:claude', 'type:phase-overview').
    """
    number = int(number)
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    ok, detail = gh.add_label(number, label)
    return f"OK: {detail}" if ok else f"Error: {detail}"


def gh_get_issue(number: int) -> str:
    """Get details of a GitHub issue (title, labels, body, comments).

    Args:
        number: Issue number.
    """
    number = int(number)
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    issue = gh.get_issue(number)
    if not issue:
        return f"Error: Issue #{number} not found"
    return json.dumps(issue, indent=2, ensure_ascii=False, default=str)[:30000]


def gh_get_issue_comments(number: int, since: str = "") -> str:
    """Get comments on a GitHub issue, optionally since a timestamp.

    Args:
        number: Issue number.
        since: ISO timestamp (e.g. '2026-02-28T00:00:00Z'). Empty = all comments.
    """
    number = int(number)
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    comments = gh.get_issue_comments(number, since if since else None)
    return json.dumps(comments, indent=2, ensure_ascii=False, default=str)[:30000]


def gh_list_issues(label: str = "", state: str = "open") -> str:
    """List GitHub issues, optionally filtered by label.

    Args:
        label: Filter by label name (e.g. 'status:draft', 'bot:claude'). Empty = all.
        state: 'open', 'closed', or 'all'.
    """
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    if label:
        issues = gh.get_issues_with_label(label, state)
    else:
        issues = gh.get_my_tasks("", state) if not label else []
        # Fallback: list all open issues via gh CLI
        if not issues:
            ok, data = gh._run_gh(
                "issue", "list", "-R", gh.GITHUB_REPO,
                "--state", state,
                "--json", "number,title,state,labels",
                json_output=True,
            )
            issues = data if ok and isinstance(data, list) else []
    return json.dumps(issues, indent=2, ensure_ascii=False, default=str)[:30000]


def gh_create_milestone(title: str, description: str = "") -> str:
    """Create a new GitHub milestone (= Phase).

    Args:
        title: Milestone title, e.g. 'Phase 76: Advanced Download Management'
        description: Optional description for the milestone.
    """
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    ok, detail = gh.create_milestone(title, description)
    return f"OK: {detail}" if ok else f"Error: {detail}"


def gh_list_milestones(state: str = "open") -> str:
    """List GitHub milestones (Phases).

    Args:
        state: 'open', 'closed', or 'all'.
    """
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    milestones = gh.list_milestones(state)
    return json.dumps(milestones, indent=2, ensure_ascii=False, default=str)[:30000]


def gh_close_milestone(number: int) -> str:
    """Close a GitHub milestone (= Phase complete).

    Args:
        number: Milestone number.
    """
    number = int(number)
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    ok, detail = gh.close_milestone(number)
    return f"OK: {detail}" if ok else f"Error: {detail}"


def gh_create_task_issue(title: str, body: str = "", milestone: int = 0, labels: str = "") -> str:
    """Create a new GitHub issue (= Task).

    Args:
        title: Issue title, e.g. 'Task 76.1: Implement feature X'
        body: Issue body (plan content, markdown).
        milestone: Milestone number to assign to. 0 = no milestone.
        labels: Comma-separated label names, e.g. 'status:draft,bot:claude'.
    """
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    ms = int(milestone) if milestone else None
    label_list = [l.strip() for l in labels.split(",") if l.strip()] if labels else None
    ok, detail = gh.create_task_issue(title, body, ms, label_list)
    if ok:
        return f"OK: Created issue #{detail}: {title}"
    return f"Error: {detail}"


def gh_edit_issue_body(number: int, body: str) -> str:
    """Edit the body of a GitHub issue.

    Args:
        number: Issue number.
        body: New body content (markdown).
    """
    number = int(number)
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    ok, detail = gh.edit_issue_body(number, body)
    return f"OK: {detail}" if ok else f"Error: {detail}"


def gh_assign_issue(number: int, bot_label: str) -> str:
    """Assign a GitHub issue to a bot via label.

    Args:
        number: Issue number.
        bot_label: Bot label, e.g. 'bot:claude', 'bot:gemini', 'bot:gpt'.
    """
    number = int(number)
    gh = _lazy_gh_ops()
    if not gh:
        return "Error: gh_ops module not available"
    ok, detail = gh.assign_issue(number, bot_label)
    return f"OK: {detail}" if ok else f"Error: {detail}"


# =====================================================================
#  DISCOVERY TREE TOOLS
# =====================================================================

def _lazy_discovery_tree():
    """Lazy import discovery_tree module."""
    try:
        import discovery_tree
        return discovery_tree
    except ImportError:
        return None


def discovery_create_tree(product_name: str, product_slug: str = "") -> str:
    """Create a new Discovery Tree for a product idea."""
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    try:
        tree = dt.create_tree(product_name, product_slug)
        dt.save_tree(tree)
        return f"OK: Created Discovery Tree '{product_name}' (slug: {tree['product_slug']}, root: {tree['root_id']})"
    except Exception as e:
        return f"Error: {e}"


def discovery_view_tree(mode: str = "overview", node_id: str = "") -> str:
    """View the Discovery Tree.

    Args:
        mode: "overview" (bird's-eye) | "branch" (focused on node_id) | "full" (everything)
        node_id: Required when mode="branch". The node to focus on.
    """
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found. Create one with discovery_create_tree."
    try:
        if mode == "branch":
            if not node_id:
                return "Error: node_id required for branch view"
            if node_id not in tree["nodes"]:
                return f"Error: node {node_id} not found"
            return dt.get_branch_detail(tree, node_id)
        elif mode == "full":
            return dt.get_tree_summary(tree)
        else:
            return dt.get_tree_overview(tree)
    except Exception as e:
        return f"Error: {e}"


def discovery_branch(parent_id: str, children_json: str) -> str:
    """Create child branches under a parent node.

    Args:
        parent_id: The parent node ID.
        children_json: JSON array of children, e.g. [{"content":"Feature A","type":"feature"}]
    """
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found."
    try:
        children = json.loads(children_json)
        ids = dt.branch(tree, parent_id, children)
        dt.save_tree(tree)
        return f"OK: Created {len(ids)} branches: {', '.join(ids)}"
    except Exception as e:
        return f"Error: {e}"


def discovery_deepen(node_id: str, analysis: str) -> str:
    """Add research/analysis findings to a node."""
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found."
    try:
        if node_id not in tree["nodes"]:
            return f"Error: node {node_id} not found"
        dt.deepen(tree, node_id, analysis)
        dt.save_tree(tree)
        return f"OK: Added analysis to node {node_id}"
    except Exception as e:
        return f"Error: {e}"


def discovery_decide(node_id: str, decision: str, options_json: str = "") -> str:
    """Record a decision on a node with rationale and compared options.

    Args:
        node_id: The node to decide on.
        decision: The decision text with rationale.
        options_json: Optional JSON array of compared options, e.g. [{"name":"A","pros":"fast","cons":"risky"}]
    """
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found."
    try:
        if node_id not in tree["nodes"]:
            return f"Error: node {node_id} not found"
        options = json.loads(options_json) if options_json else None
        dt.decide(tree, node_id, decision, options)
        dt.save_tree(tree)
        return f"OK: Decision recorded on node {node_id}, status → decided"
    except Exception as e:
        return f"Error: {e}"


def discovery_insert(content: str, context: str = "") -> str:
    """Insert an ad-hoc idea into the tree.

    Creates the node and suggests best positions based on content analysis.
    Returns node_id + position suggestions for Founder to confirm.
    """
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found."
    try:
        node_id = dt.insert_idea(tree, content, context)
        suggestions = dt.suggest_position(tree, node_id)
        dt.save_tree(tree)
        result = f"OK: Inserted idea '{content}' as node {node_id} (under root)\n"
        if suggestions:
            result += "Position suggestions:\n"
            for s in suggestions:
                result += f"  - Under '{s['parent_content']}' ({s['parent_id']}): {s['reason']}\n"
            result += "Use discovery_move(node_id, new_parent_id) to reposition."
        return result
    except Exception as e:
        return f"Error: {e}"


def discovery_impact(node_id: str, impacted_node_id: str, description: str) -> str:
    """Link two nodes that affect each other. Creates bidirectional impact link."""
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found."
    try:
        for nid in [node_id, impacted_node_id]:
            if nid not in tree["nodes"]:
                return f"Error: node {nid} not found"
        dt.add_impact_link(tree, node_id, impacted_node_id, description)
        dt.save_tree(tree)
        return f"OK: Impact link created between {node_id} ↔ {impacted_node_id}: {description}"
    except Exception as e:
        return f"Error: {e}"


def discovery_prune(node_id: str, reason: str) -> str:
    """Prune a branch — mark as out-of-scope with reason."""
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found."
    try:
        if node_id not in tree["nodes"]:
            return f"Error: node {node_id} not found"
        dt.prune(tree, node_id, reason)
        dt.save_tree(tree)
        return f"OK: Pruned node {node_id}: {reason}"
    except Exception as e:
        return f"Error: {e}"


def discovery_promote(node_id: str) -> str:
    """Promote a node to Build pipeline. Validates criteria first."""
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found."
    try:
        if node_id not in tree["nodes"]:
            return f"Error: node {node_id} not found"
        ok, info = dt.promote(tree, node_id)
        dt.save_tree(tree)
        if ok:
            return f"OK: Node {node_id} promoted to build pipeline"
        else:
            return f"Not ready to promote. Missing: {', '.join(info)}"
    except Exception as e:
        return f"Error: {e}"


def discovery_spawn(from_node_id: str, content: str, insight: str = "") -> str:
    """Spawn a new idea discovered during research on another node."""
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found."
    try:
        if from_node_id not in tree["nodes"]:
            return f"Error: node {from_node_id} not found"
        new_id = dt.spawn(tree, from_node_id, content, insight)
        dt.save_tree(tree)
        return f"OK: Spawned idea '{content}' as node {new_id} from {from_node_id}"
    except Exception as e:
        return f"Error: {e}"


def discovery_import_pillars(pillars_json: str) -> str:
    """Import existing product features as decided nodes.

    Args:
        pillars_json: JSON array, e.g. [{"content":"Video Downloader","context":"Core since Phase 1"}]
    """
    dt = _lazy_discovery_tree()
    if not dt:
        return "Error: discovery_tree module not available"
    tree = dt.load_tree()
    if not tree:
        return "No Discovery Tree found."
    try:
        pillars = json.loads(pillars_json)
        ids = dt.import_existing_pillars(tree, pillars)
        dt.save_tree(tree)
        return f"OK: Imported {len(ids)} pillars as decided nodes: {', '.join(ids)}"
    except Exception as e:
        return f"Error: {e}"


# --- Tool Registries ---

TOOL_FUNCTIONS = {
    "list_dir": list_dir,
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "run_command": run_command,
    "grep_search": grep_search,
    "gh_sign_off_task": gh_sign_off_task,
    "gh_close_issue": gh_close_issue,
    "gh_update_task_status": gh_update_task_status,
    "gh_add_stage_label": gh_add_stage_label,
    "gh_add_comment": gh_add_comment,
    "gh_add_label": gh_add_label,
    "gh_get_issue": gh_get_issue,
    "gh_get_issue_comments": gh_get_issue_comments,
    "gh_list_issues": gh_list_issues,
    "gh_create_milestone": gh_create_milestone,
    "gh_list_milestones": gh_list_milestones,
    "gh_close_milestone": gh_close_milestone,
    "gh_create_task_issue": gh_create_task_issue,
    "gh_edit_issue_body": gh_edit_issue_body,
    "gh_assign_issue": gh_assign_issue,
    # Discovery Tree tools
    "discovery_create_tree": discovery_create_tree,
    "discovery_view_tree": discovery_view_tree,
    "discovery_branch": discovery_branch,
    "discovery_deepen": discovery_deepen,
    "discovery_decide": discovery_decide,
    "discovery_insert": discovery_insert,
    "discovery_impact": discovery_impact,
    "discovery_prune": discovery_prune,
    "discovery_promote": discovery_promote,
    "discovery_spawn": discovery_spawn,
    "discovery_import_pillars": discovery_import_pillars,
}

# Python functions as Gemini tools (SDK auto-extracts signatures)
GEMINI_TOOLS = [
    list_dir, read_file, write_file, edit_file, run_command, grep_search,
    gh_sign_off_task, gh_close_issue, gh_update_task_status, gh_add_stage_label,
    gh_add_comment, gh_add_label, gh_get_issue, gh_get_issue_comments, gh_list_issues,
    gh_create_milestone, gh_list_milestones, gh_close_milestone,
    gh_create_task_issue, gh_edit_issue_body, gh_assign_issue,
    # Discovery Tree tools
    discovery_create_tree, discovery_view_tree, discovery_branch,
    discovery_deepen, discovery_decide, discovery_insert, discovery_impact,
    discovery_prune, discovery_promote, discovery_spawn, discovery_import_pillars,
]

# OpenAI-compatible tool schema (for GPT fallback in gemini_bot.py)
GPT_TOOLS_SCHEMA = [
    {"type": "function", "function": {"name": "list_dir", "description": "Lists contents of a directory.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "Directory path (relative to project root or absolute)"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "read_file", "description": "Reads content of a file.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer", "description": "Line offset (0-based)"}, "limit": {"type": "integer", "description": "Max lines to read"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "write_file", "description": "Writes content to a file. Set append=true to append.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "append": {"type": "boolean"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "edit_file", "description": "Replace exact string in a file. old_string must be unique.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}}, "required": ["path", "old_string", "new_string"]}}},
    {"type": "function", "function": {"name": "run_command", "description": "Executes a bash command in the project directory.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
    {"type": "function", "function": {"name": "grep_search", "description": "Searches for regex pattern recursively in files.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "path": {"type": "string", "description": "Search root (default: project root)"}, "include": {"type": "string", "description": "Comma-separated globs, e.g. '*.dart,*.py'"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "gh_sign_off_task", "description": "Sign off on a GitHub issue as Gemini (adds sign-off:gemini label + comment).",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}, "comment": {"type": "string", "description": "Optional sign-off comment"}}, "required": ["number"]}}},
    {"type": "function", "function": {"name": "gh_close_issue", "description": "Close a GitHub issue. REQUIRES all 3 stage labels: stage:implemented, stage:impl-reviewed, stage:tested. Will be BLOCKED if any label is missing. Use gh_update_task_status to add labels first.",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}, "comment": {"type": "string", "description": "Optional closing comment"}}, "required": ["number"]}}},
    {"type": "function", "function": {"name": "gh_update_task_status", "description": "Update status label of a GitHub issue.",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}, "new_status": {"type": "string", "description": "One of: draft, approved, in-progress, review, blocked"}}, "required": ["number", "new_status"]}}},
    {"type": "function", "function": {"name": "gh_add_stage_label", "description": "Add a workflow stage label. Required before closing: stage:implemented (code done), stage:impl-reviewed (review done), stage:tested (BUILD GATE pass).",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}, "stage": {"type": "string", "description": "One of: stage:implemented, stage:impl-reviewed, stage:tested"}}, "required": ["number", "stage"]}}},
    {"type": "function", "function": {"name": "gh_add_comment", "description": "Add a comment to a GitHub issue.",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}, "body": {"type": "string", "description": "Comment body (markdown)"}}, "required": ["number", "body"]}}},
    {"type": "function", "function": {"name": "gh_get_issue", "description": "Get details of a GitHub issue (title, labels, body, comments).",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}}, "required": ["number"]}}},
    {"type": "function", "function": {"name": "gh_list_issues", "description": "List GitHub issues, optionally filtered by label.",
        "parameters": {"type": "object", "properties": {"label": {"type": "string", "description": "Filter by label (e.g. 'status:draft')"}, "state": {"type": "string", "description": "'open', 'closed', or 'all'"}}, "required": []}}},
    {"type": "function", "function": {"name": "gh_add_label", "description": "Add any label to a GitHub issue.",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}, "label": {"type": "string", "description": "Label name (e.g. 'bot:claude', 'type:phase-overview')"}}, "required": ["number", "label"]}}},
    {"type": "function", "function": {"name": "gh_get_issue_comments", "description": "Get comments on a GitHub issue, optionally since a timestamp.",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}, "since": {"type": "string", "description": "ISO timestamp (e.g. '2026-02-28T00:00:00Z'). Empty = all."}}, "required": ["number"]}}},
    {"type": "function", "function": {"name": "gh_create_milestone", "description": "Create a new GitHub milestone (= Phase). Returns milestone number.",
        "parameters": {"type": "object", "properties": {"title": {"type": "string", "description": "e.g. 'Phase 76: Advanced Download Management'"}, "description": {"type": "string", "description": "Optional description"}}, "required": ["title"]}}},
    {"type": "function", "function": {"name": "gh_list_milestones", "description": "List GitHub milestones (Phases).",
        "parameters": {"type": "object", "properties": {"state": {"type": "string", "description": "'open', 'closed', or 'all'"}}, "required": []}}},
    {"type": "function", "function": {"name": "gh_close_milestone", "description": "Close a GitHub milestone (= Phase complete).",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Milestone number"}}, "required": ["number"]}}},
    {"type": "function", "function": {"name": "gh_create_task_issue", "description": "Create a new GitHub issue (= Task). Assign to milestone and add labels.",
        "parameters": {"type": "object", "properties": {"title": {"type": "string", "description": "e.g. 'Task 76.1: Implement feature X'"}, "body": {"type": "string", "description": "Issue body (markdown)"}, "milestone": {"type": "integer", "description": "Milestone number (0 = none)"}, "labels": {"type": "string", "description": "Comma-separated labels, e.g. 'status:draft,bot:claude'"}}, "required": ["title"]}}},
    {"type": "function", "function": {"name": "gh_edit_issue_body", "description": "Edit the body of a GitHub issue.",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}, "body": {"type": "string", "description": "New body content (markdown)"}}, "required": ["number", "body"]}}},
    {"type": "function", "function": {"name": "gh_assign_issue", "description": "Assign a GitHub issue to a bot via label.",
        "parameters": {"type": "object", "properties": {"number": {"type": "integer", "description": "Issue number"}, "bot_label": {"type": "string", "description": "e.g. 'bot:claude', 'bot:gemini'"}}, "required": ["number", "bot_label"]}}},
]


# --- Display Helpers ---

def _format_tool_args(fn_name: str, args: dict) -> str:
    """Format tool args for concise display."""
    if fn_name == "read_file":
        return args.get("path", "")
    if fn_name == "list_dir":
        return args.get("path", "")
    if fn_name == "run_command":
        cmd = args.get("command", "")
        return cmd[:80] + ("..." if len(cmd) > 80 else "")
    if fn_name == "grep_search":
        q = args.get("query", "")
        p = args.get("path", ".")
        return f'"{q}" in {p}'
    if fn_name == "write_file":
        p = args.get("path", "")
        c = args.get("content", "")
        return f'{p} [{len(c)} chars]'
    if fn_name == "edit_file":
        return args.get("path", "")
    parts = [f"{k}={str(v)[:40]}" for k, v in args.items()]
    return ", ".join(parts)


def _log(msg: str):
    """Print to stderr (visible in terminal, not captured by subprocess)."""
    print(msg, file=sys.stderr)


# =====================================================================
#  AGENT LOOP — reusable by both CLI and gemini_bot.py (via import)
# =====================================================================

async def agent_loop(model_name: str, system_prompt: str, user_prompt: str,
                     timeout: int = 180) -> str:
    """Run Gemini agent with manual tool calling. Returns final text response.

    Assumes genai.configure() has already been called with a valid API key.
    Tool calls are logged to stderr.
    """
    model = genai.GenerativeModel(
        model_name=model_name,
        tools=GEMINI_TOOLS,
        system_instruction=system_prompt if system_prompt else None,
    )
    chat = model.start_chat()

    # Send initial prompt
    response = await asyncio.wait_for(
        asyncio.to_thread(chat.send_message, user_prompt),
        timeout=timeout,
    )

    for iteration in range(MAX_TOOL_ITERATIONS):
        # Extract function calls from response
        function_calls = []
        for part in response.parts:
            if part.function_call.name:
                function_calls.append(part.function_call)

        if not function_calls:
            # No tool calls — return text response
            try:
                return response.text
            except (ValueError, IndexError):
                return ""

        # Execute function calls and build response parts
        response_parts = []
        for fc in function_calls:
            fn_name = fc.name
            fn_args = dict(fc.args) if fc.args else {}

            # Display tool call on stderr
            args_display = _format_tool_args(fn_name, fn_args)
            _log(f"  {DIM}{CYAN}> {fn_name}{RESET}{DIM}({args_display}){RESET}")

            func = TOOL_FUNCTIONS.get(fn_name)
            if func:
                try:
                    result = await asyncio.to_thread(func, **fn_args)
                except Exception as e:
                    result = f"Error: {e}"
            else:
                result = f"Unknown tool: {fn_name}"

            # Show brief result on stderr
            result_str = str(result)
            result_preview = result_str[:150].replace("\n", " ")
            if len(result_str) > 150:
                result_preview += "..."
            _log(f"    {DIM}{result_preview}{RESET}")

            response_parts.append(
                genai.protos.Part(
                    function_response=genai.protos.FunctionResponse(
                        name=fn_name,
                        response={"result": result_str[:30000]},
                    )
                )
            )

        # Send function responses back to model
        response = await asyncio.wait_for(
            asyncio.to_thread(chat.send_message, response_parts),
            timeout=timeout,
        )

    # Exhausted iterations — ask for final summary
    _log(f"  {YELLOW}(max iterations reached, requesting summary){RESET}")
    response = await asyncio.wait_for(
        asyncio.to_thread(
            chat.send_message,
            "Dựa trên kết quả trên, đưa ra phản hồi cuối cùng.",
        ),
        timeout=60,
    )
    try:
        return response.text
    except (ValueError, IndexError):
        return ""


# =====================================================================
#  REPL + ONE-SHOT CLI
# =====================================================================

DEFAULT_SYSTEM_PROMPT = f"""You are Gemini — an AI coding assistant running in CLI mode.
You have full access to the project at: {PROJECT_DIR}

Your tools: list_dir, read_file, write_file, edit_file, run_command, grep_search.

Rules:
- Read files BEFORE modifying them. Understand existing code first.
- Use edit_file for precise edits (old_string must be unique in the file).
- Use write_file only for new files or full rewrites.
- Be concise. Show what you did, not what you plan to do.
- When debugging: trace -> read code -> fix precisely -> verify.
- Run tests/builds after making changes to verify correctness.
- Answer in the same language the user uses.
"""


def _print_banner(model_name: str):
    print(f"""
{BOLD}{BLUE}  Gemini CLI{RESET} {DIM}({model_name}){RESET}
{DIM}  Project: {PROJECT_DIR}
  Type your request. Commands: /clear, /model, /exit{RESET}
""")


async def main():
    parser = argparse.ArgumentParser(description="Gemini CLI — AI coding assistant")
    parser.add_argument("prompt", nargs="*", help="One-shot prompt (omit for REPL)")
    parser.add_argument("--system", type=str, default="", help="System prompt string")
    parser.add_argument("--system-file", type=str, default="", help="System prompt from file")
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL,
                        help=f"Model name (default: {DEFAULT_MODEL})")
    parser.add_argument("--timeout", type=int, default=180,
                        help="Timeout per turn in seconds (default: 180)")
    args = parser.parse_args()

    if not GEMINI_API_KEY:
        print(f"{RED}Error: GEMINI_API_KEY not set in .env{RESET}", file=sys.stderr)
        sys.exit(1)

    genai.configure(api_key=GEMINI_API_KEY)
    model_name = args.model

    # Load system prompt
    system_prompt = args.system
    if args.system_file:
        try:
            with open(args.system_file, "r") as f:
                system_prompt = f.read()
        except Exception as e:
            print(f"{RED}Error reading system file: {e}{RESET}", file=sys.stderr)
            sys.exit(1)
    if not system_prompt:
        system_prompt = DEFAULT_SYSTEM_PROMPT

    # --- One-shot mode ---
    if args.prompt:
        prompt = " ".join(args.prompt)
        try:
            response = await agent_loop(model_name, system_prompt, prompt,
                                        timeout=args.timeout)
            print(response)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        return

    # --- Interactive REPL ---
    _print_banner(model_name)

    # Gemini chat object maintains history across turns
    model = genai.GenerativeModel(
        model_name=model_name,
        tools=GEMINI_TOOLS,
        system_instruction=system_prompt,
    )
    chat = model.start_chat()

    # Enable readline history
    histfile = _script_dir / ".gemini_cli_history"
    try:
        readline.read_history_file(histfile)
    except FileNotFoundError:
        pass
    readline.set_history_length(500)

    while True:
        try:
            user_input = input(f"{BOLD}{GREEN}> {RESET}").strip()
        except (EOFError, KeyboardInterrupt):
            print(f"\n{DIM}Bye!{RESET}")
            break

        if not user_input:
            continue

        # Commands
        if user_input in ("/exit", "/quit"):
            print(f"{DIM}Bye!{RESET}")
            break
        if user_input == "/clear":
            chat = model.start_chat()
            print(f"{DIM}Conversation cleared.{RESET}")
            continue
        if user_input == "/model":
            print(f"{DIM}Current model: {model_name}{RESET}")
            new_model = input(f"{DIM}New model (enter to keep): {RESET}").strip()
            if new_model:
                model_name = new_model
                model = genai.GenerativeModel(
                    model_name=model_name,
                    tools=GEMINI_TOOLS,
                    system_instruction=system_prompt,
                )
                chat = model.start_chat()
                print(f"{DIM}Switched to {model_name} (conversation cleared){RESET}")
            continue
        if user_input == "/help":
            print(f"""{DIM}Commands:
  /clear  — Clear conversation history
  /model  — Switch model
  /exit   — Quit
  Ctrl+C  — Cancel / Quit{RESET}""")
            continue

        try:
            print()
            # Manual tool loop within the persistent chat session
            response = await asyncio.wait_for(
                asyncio.to_thread(chat.send_message, user_input),
                timeout=args.timeout,
            )

            for _iter in range(MAX_TOOL_ITERATIONS):
                function_calls = [p.function_call for p in response.parts
                                  if p.function_call.name]
                if not function_calls:
                    break

                response_parts = []
                for fc in function_calls:
                    fn_name = fc.name
                    fn_args = dict(fc.args) if fc.args else {}
                    args_display = _format_tool_args(fn_name, fn_args)
                    print(f"  {DIM}{CYAN}> {fn_name}{RESET}{DIM}({args_display}){RESET}")

                    func = TOOL_FUNCTIONS.get(fn_name)
                    if func:
                        try:
                            result = await asyncio.to_thread(func, **fn_args)
                        except Exception as e:
                            result = f"Error: {e}"
                    else:
                        result = f"Unknown tool: {fn_name}"

                    result_str = str(result)
                    result_preview = result_str[:150].replace("\n", " ")
                    if len(result_str) > 150:
                        result_preview += "..."
                    print(f"    {DIM}{result_preview}{RESET}")

                    response_parts.append(
                        genai.protos.Part(
                            function_response=genai.protos.FunctionResponse(
                                name=fn_name,
                                response={"result": result_str[:30000]},
                            )
                        )
                    )

                response = await asyncio.wait_for(
                    asyncio.to_thread(chat.send_message, response_parts),
                    timeout=args.timeout,
                )

            try:
                text = response.text
            except (ValueError, IndexError):
                text = "(no response)"
            print(f"\n{text}\n")

        except KeyboardInterrupt:
            print(f"\n{YELLOW}Cancelled.{RESET}\n")
        except Exception as e:
            print(f"\n{RED}Error: {e}{RESET}\n")

    # Save readline history
    try:
        readline.write_history_file(histfile)
    except Exception:
        pass


if __name__ == "__main__":
    asyncio.run(main())
