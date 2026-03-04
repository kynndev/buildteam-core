"""
git_ops.py — Professional Git automation for the AI Bot Team.

Provides atomic commits with Conventional Commit messages,
auto-push, and a periodic sync job for the Observer.
"""

import logging
import os
import subprocess
import threading
import time

from project_config import PROJECT_DIR

logger = logging.getLogger("GIT-OPS")

# --- Config ---
_COMMIT_AUTHOR = "AI Bot Team <bot-team@ssvid.net>"
_REMOTE = "origin"
_BRANCH = "main"  # fallback only


def _get_current_branch() -> str:
    """Detect actual current branch (fallback to _BRANCH constant)."""
    ok, output = _run_git("rev-parse", "--abbrev-ref", "HEAD")
    if ok and output.strip() and output.strip() != "HEAD":
        return output.strip()
    return _BRANCH
_lock = threading.Lock()

# Track files staged since last commit (for batching)
_pending_files: list = []
_last_push_time: float = 0.0
_PUSH_COOLDOWN = 60  # Minimum seconds between pushes


def _run_git(*args, cwd=None) -> tuple:
    """Run a git command and return (success, output)."""
    cmd = ["git"] + list(args)
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd or PROJECT_DIR,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = (result.stdout + result.stderr).rstrip()
        return result.returncode == 0, output
    except subprocess.TimeoutExpired:
        return False, "Git command timed out"
    except Exception as e:
        return False, str(e)


def _classify_file(filepath: str) -> str:
    """Classify a file path into a Conventional Commit type."""
    fp = filepath.lower()
    if "rules.md" in fp or "system_knowledge" in fp:
        return "docs"
    if "current_phase.md" in fp or "master_roadmap.md" in fp:
        return "docs"
    if "store_guidelines" in fp or "payment" in fp:
        return "docs"
    if ".conf" in fp or ".env" in fp or "config" in fp:
        return "chore"
    if "test" in fp:
        return "test"
    if "_bot.py" in fp or "router.py" in fp or "bot_commons.py" in fp:
        return "feat"
    if ".gitignore" in fp or "setup_" in fp or "start_team" in fp:
        return "chore"
    if ".dart" in fp or ".rs" in fp:
        return "feat"
    return "chore"


def _generate_commit_message(files: list) -> str:
    """Generate a professional Conventional Commit message from changed files."""
    if not files:
        return "chore: update project files"

    # Classify all files
    types = {}
    for f in files:
        t = _classify_file(f)
        types.setdefault(t, []).append(f)

    # Pick the dominant type
    dominant = max(types, key=lambda t: len(types[t]))

    # Build scope from common directory
    scopes = set()
    for f in files:
        parts = f.split(os.sep)
        if "memory" in parts:
            idx = parts.index("memory")
            if idx + 1 < len(parts) and not parts[idx + 1].endswith(".md"):
                scopes.add(parts[idx + 1])  # e.g., "claude", "gemini"
            else:
                scopes.add("memory")
        elif "buildteam" in f or "telegram-bridge" in f or "tools" in parts:
            scopes.add("bot-team")
        elif "lib" in parts:
            scopes.add("app")
        elif "native" in parts:
            scopes.add("rust")

    scope = ",".join(sorted(scopes)[:2]) if scopes else None
    scope_str = f"({scope})" if scope else ""

    # Build description based on file types
    descriptions = []
    for t, flist in sorted(types.items()):
        basenames = [os.path.basename(f) for f in flist[:3]]
        remaining = len(flist) - 3
        names = ", ".join(basenames)
        if remaining > 0:
            names += f" +{remaining} more"
        if t == "docs":
            descriptions.append(f"update {names}")
        elif t == "feat":
            descriptions.append(f"update {names}")
        elif t == "chore":
            descriptions.append(f"maintain {names}")
        elif t == "test":
            descriptions.append(f"update tests {names}")

    desc = "; ".join(descriptions[:2])
    if not desc:
        desc = "update project files"

    return f"{dominant}{scope_str}: {desc}"


def has_changes() -> bool:
    """Check if there are any uncommitted changes in tracked files."""
    ok, output = _run_git("status", "--porcelain")
    if not ok:
        return False
    # Filter out untracked files that are gitignored
    lines = [l for l in output.splitlines() if l.strip() and not l.startswith("??")]
    return len(lines) > 0


def get_changed_files() -> list:
    """Get list of modified/added files (tracked + new untracked in memory/ and tools/)."""
    files = []
    # Use -u to expand untracked directories into individual files
    ok, output = _run_git("status", "--porcelain", "-u")
    if not ok:
        return files

    skip_patterns = [
        "_status.json", "_sessions.json", "team_chat_history",
        "processed_telegram", "production_alarms", "health_snapshot",
        ".pause_bots", ".log", ".env", "gemini_key", ".pytest_cache",
        "launchd_", "__pycache__",
    ]

    for line in output.splitlines():
        if not line.strip():
            continue
        status = line[:2].strip()
        filepath = line[3:].strip()
        # Remove quotes from paths with special chars
        if filepath.startswith('"') and filepath.endswith('"'):
            filepath = filepath[1:-1]

        # Skip runtime/secret files
        if any(p in filepath for p in skip_patterns):
            continue

        # Include: modified, added, renamed tracked files
        if status != "??":
            files.append(filepath)
        # Include untracked files in memory/ and tools/ (project files, not junk)
        elif filepath.startswith("memory/") or filepath.startswith("tools/"):
            files.append(filepath)
        # Include root config files
        elif filepath in [".gitignore", "CLAUDE.md", "pubspec.yaml"]:
            files.append(filepath)

    return files


def commit(message: str = None, files: list = None) -> tuple:
    """Create a professional git commit.

    Args:
        message: Custom commit message. Auto-generated if None.
        files: Specific files to commit. All changed files if None.

    Returns:
        (success: bool, detail: str)
    """
    with _lock:
        changed = files or get_changed_files()
        if not changed:
            return True, "Nothing to commit — working tree clean"

        # Stage files
        for f in changed:
            ok, out = _run_git("add", f)
            if not ok:
                logger.warning(f"Failed to stage {f}: {out}")

        # Generate message
        if not message:
            message = _generate_commit_message(changed)

        # Commit
        ok, output = _run_git("commit", "-m", message, f"--author={_COMMIT_AUTHOR}")
        if ok:
            logger.info(f"Committed: {message} ({len(changed)} files)")
            return True, f"Committed: {message}"
        else:
            if "nothing to commit" in output:
                return True, "Nothing to commit"
            logger.error(f"Commit failed: {output}")
            return False, f"Commit failed: {output}"


def push(force=False) -> tuple:
    """Push to remote with cooldown protection.

    Returns:
        (success: bool, detail: str)
    """
    global _last_push_time
    branch = _get_current_branch()

    with _lock:
        # Cooldown
        elapsed = time.time() - _last_push_time
        if elapsed < _PUSH_COOLDOWN and not force:
            return True, f"Push skipped (cooldown, {_PUSH_COOLDOWN - elapsed:.0f}s remaining)"

        # Check if there's anything to push
        ok, output = _run_git("log", f"{_REMOTE}/{branch}..HEAD", "--oneline")
        if ok and not output.strip():
            return True, "Nothing to push — up to date with remote"

        # Push
        ok, output = _run_git("push", _REMOTE, branch)
        if ok:
            _last_push_time = time.time()
            logger.info(f"Pushed to {_REMOTE}/{branch}")
            return True, f"Pushed to {_REMOTE}/{branch}"
        else:
            logger.error(f"Push failed: {output}")
            # Try pull --rebase then push again
            ok2, out2 = _run_git("pull", "--rebase", _REMOTE, branch)
            if ok2:
                ok3, out3 = _run_git("push", _REMOTE, branch)
                if ok3:
                    _last_push_time = time.time()
                    logger.info("Push succeeded after rebase")
                    return True, "Pushed (after rebase)"
                return False, f"Push failed after rebase: {out3}"
            return False, f"Push failed, rebase also failed: {out2}"


def commit_and_push(message: str = None, files: list = None) -> tuple:
    """Commit and push in one operation.

    Returns:
        (success: bool, detail: str)
    """
    ok, detail = commit(message, files)
    if not ok:
        return ok, detail
    if "Nothing to commit" in detail:
        return True, detail

    ok_push, push_detail = push()
    return ok_push, f"{detail} | {push_detail}"


def sync_memory() -> tuple:
    """Commit and push all changes in memory/ directory.
    Designed to be called periodically by the Observer.

    Returns:
        (success: bool, detail: str)
    """
    changed = get_changed_files()
    memory_files = [f for f in changed if f.startswith("memory/")]

    if not memory_files:
        return True, "Memory directory clean — nothing to sync"

    return commit_and_push(
        message=f"docs(memory): auto-sync {len(memory_files)} file(s)",
        files=memory_files,
    )


def sync_all() -> tuple:
    """Commit and push ALL changes. Called periodically or on demand.

    Returns:
        (success: bool, detail: str)
    """
    changed = get_changed_files()
    if not changed:
        return True, "Working tree clean — nothing to sync"

    return commit_and_push(files=changed)
