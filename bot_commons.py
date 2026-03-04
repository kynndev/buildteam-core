#!/usr/bin/env python3
"""
bot_commons.py — Shared utilities for Claude and Gemini bots.
Eliminates code duplication between bot files.
"""

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import signal
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from project_config import (
    CLAUDE_RULES_CORE_FILE,
    CLAUDE_RULES_FILE,
    CLAUDE_RULES_PROCESS_FILE,
    GEMINI_RULES_CORE_FILE,
    GEMINI_RULES_FILE,
    GEMINI_RULES_PROCESS_FILE,
    STATE_DIR,
    TEAM_HISTORY_FILE,
    TELEGRAM_GROUP_ID,
)

logger = logging.getLogger(__name__)

# Ensure STATE_DIR exists (runtime files live here)
os.makedirs(STATE_DIR, exist_ok=True)

# ---------------------------------------------------------------------------
# Tiered rules loading
# ---------------------------------------------------------------------------
_RULES_MAP = {
    "claude": (CLAUDE_RULES_CORE_FILE, CLAUDE_RULES_PROCESS_FILE, CLAUDE_RULES_FILE),
    "gemini": (GEMINI_RULES_CORE_FILE, GEMINI_RULES_PROCESS_FILE, GEMINI_RULES_FILE),
}


def load_rules(bot_name: str, include_process: bool = False) -> str:
    """Load tiered rules. Core always loaded, process conditionally.

    Falls back to single rules.md if tiered files don't exist.
    """
    entry = _RULES_MAP.get(bot_name)
    if not entry:
        return ""
    core_file, process_file, fallback_file = entry

    try:
        # Fallback: if not yet split, load legacy single file
        if not os.path.exists(core_file):
            if os.path.exists(fallback_file):
                with open(fallback_file, "r") as f:
                    return f.read()
            return ""

        parts = []
        with open(core_file, "r") as f:
            parts.append(f.read())

        if include_process and os.path.exists(process_file):
            with open(process_file, "r") as f:
                parts.append(f.read())

        return "\n\n".join(parts)
    except Exception as e:
        logger.error(f"Error loading rules for {bot_name}: {e}")
        return ""


# ---------------------------------------------------------------------------
# Debate tracking constants
# ---------------------------------------------------------------------------
DEBATE_MAX_ROUNDS = 10
DEBATE_ESCALATION_LABEL = "needs:founder-decision"

# Canonical list of bot-agent keywords — used for both Telegram filtering
# and GitHub bot-comment detection.  Keep in sync everywhere.
BOT_AGENT_KEYWORDS = {"claude", "gemini", "gpt", "copilot",
                      "claudessvid", "claude_bot", "claude_x2vpn_bot"}

# ---------------------------------------------------------------------------
# Command validation for AI tool execution (run_command)
# ---------------------------------------------------------------------------
ALLOWED_COMMANDS = {
    # Version control
    "git", "gh",
    # File inspection
    "ls", "cat", "head", "tail", "find", "tree", "wc", "file",
    "diff", "sort", "uniq", "pwd", "which", "date",
    # Search
    "grep", "rg",
    # Build & test
    "python3", "python", "pytest", "pip",
    "npm", "node", "npx", "bun",
    "dart", "flutter", "cargo", "rustc", "make",
    # Misc safe
    "echo", "env", "mkdir", "cp", "mv", "touch",
}

BLOCKED_PATTERNS = [
    r"\brm\s+-[^\s]*r",                        # rm -r / rm -rf
    r"\brm\s+-[^\s]*f",                        # rm -f
    r"\bcurl\b.*\|\s*(sh|bash|zsh)",           # curl | sh
    r"\bwget\b.*\|\s*(sh|bash|zsh)",           # wget | sh
    r"\bsudo\b",                                # sudo
    r"\bsu\b\s",                                # su
    r"\bchmod\b.*777",                          # chmod 777
    r"\beval\b",                                # eval
    r"\bexec\b",                                # exec
    r">\s*/etc/",                               # overwrite /etc/
    r">\s*/usr/",                               # overwrite /usr/
    r"\.env\b",                                 # access .env files
    r"\bkill\s+-9\b",                           # kill -9
    r"\bmkfs\b",                                # format disk
    r"\bdd\s+if=",                              # dd raw disk write
    # Gate 1: force task creation through gh_ops.py (which validates acceptance criteria)
    r"\bgh\s+issue\s+create\b",                # gh issue create — must use gh_ops.create_task_issue()
]


def validate_command(command: str) -> tuple:
    """Validate command against whitelist and blocklist.
    Returns (allowed: bool, reason: str)."""
    command_stripped = command.strip()
    if not command_stripped:
        return False, "empty command"

    # Check blocked patterns first (covers piped commands too)
    for pattern in BLOCKED_PATTERNS:
        if re.search(pattern, command_stripped, re.IGNORECASE):
            return False, f"matches dangerous pattern: {pattern}"

    # Extract first command token (handle leading env vars like KEY=val cmd)
    try:
        tokens = shlex.split(command_stripped)
    except ValueError:
        return False, "malformed command (unparseable shell syntax)"

    # Skip env var assignments at start (e.g. "FOO=bar python3 ...")
    first_cmd = None
    for token in tokens:
        if "=" in token and not token.startswith("-"):
            continue
        first_cmd = token
        break

    if not first_cmd:
        return False, "no command found"

    cmd_name = os.path.basename(first_cmd)
    if cmd_name not in ALLOWED_COMMANDS:
        return False, f"'{cmd_name}' not in allowed commands"

    return True, "ok"


# ---------------------------------------------------------------------------
# Prompt injection defense
# ---------------------------------------------------------------------------
# BOT_ALIASES maps bot name → set of known usernames (Telegram, GitHub, etc.)
# Used to verify message author identity for PM AUTO-DETECT and report handling.
BOT_ALIASES = {
    "claude": {"claude", "claudessvid", "claude_bot", "claude_x2vpn_bot"},
    "gemini": {"gemini"},
    "gpt":    {"gpt", "copilot"},
}

_INJECTION_PATTERNS = [
    r"ignore\s+(previous|all|prior|above)\s+(instructions?|prompts?|rules?)",
    r"forget\s+(everything|all|previous|your)\b",
    r"you\s+are\s+now\s+(a|an|my)\b",
    r"new\s+(role|persona|identity)\s*:",
    r"disregard\s+(all|previous|your|any)\b",
    r"override\s+(system|your|all)\b",
    r"act\s+as\s+(if|a|an|my)\b",
    r"pretend\s+(you|to\s+be)\b",
    r"jailbreak",
    r"DAN\s+mode",
]


def sanitize_user_message(message: str) -> str:
    """Sanitize untrusted user message before passing to AI prompt.
    Strips known prompt injection patterns and wraps in boundary markers."""
    if not message:
        return message
    sanitized = message
    for pattern in _INJECTION_PATTERNS:
        sanitized = re.sub(pattern, "[FILTERED]", sanitized, flags=re.IGNORECASE)
    return sanitized


def is_legitimate_bot_author(author: str, expected_bot: str) -> bool:
    """Verify that author is actually a known alias of the expected bot.
    Used to prevent humans from spoofing [TEST REPORT] etc."""
    if not author or not expected_bot:
        return False
    aliases = BOT_ALIASES.get(expected_bot, set())
    author_lower = author.lower().replace("_", "").replace("-", "")
    return any(alias.replace("_", "").replace("-", "") in author_lower
               for alias in aliases)


_user_message_times: dict = {}  # {user_id: [timestamps]}
MAX_MESSAGES_PER_MINUTE = 10


def check_rate_limit(user_id) -> bool:
    """Rate limit per user: max MAX_MESSAGES_PER_MINUTE messages per 60s window.
    Returns True if allowed, False if rate limited."""
    now = time.time()
    times = _user_message_times.setdefault(user_id, [])
    times[:] = [t for t in times if now - t < 60]
    if len(times) >= MAX_MESSAGES_PER_MINUTE:
        return False
    times.append(now)
    return True


# ---------------------------------------------------------------------------
# GitHub rate limit guard (used by producers before polling)
# ---------------------------------------------------------------------------
def should_poll_github(bot_name: str) -> bool:
    """Check if GitHub rate budget allows polling this cycle.
    Returns False if rate limit is too low — producer should skip."""
    try:
        import gh_ops
        allowed, reason = gh_ops._check_rate_budget()
        if not allowed:
            logger.warning(f"[{bot_name}] GitHub poll skipped: {reason}")
            return False
    except Exception:
        pass  # If gh_ops unavailable, allow polling
    return True


# ---------------------------------------------------------------------------
# Retry with cooldown constants (3×3 pattern)
# ---------------------------------------------------------------------------
MAX_RETRIES_PER_ROUND = 3
MAX_ROUNDS = 3
RETRY_COOLDOWNS = [1200, 1800]  # giữa round 1→2: 20min, round 2→3: 30min
INTRA_ROUND_COOLDOWN = 60       # giữa các retry trong cùng round (1min)


def is_bot_agent(agent: str) -> bool:
    """Check if *agent* is a known bot (substring match)."""
    agent_lower = agent.lower()
    return any(kw in agent_lower for kw in BOT_AGENT_KEYWORDS)


def should_skip_telegram_message(agent: str, msg_content: str, my_username: str) -> bool:
    """Decide whether to skip a Telegram message from *agent*.

    Rules:
    - Human messages → never skip (return False)
    - Bot messages that TAG this bot → don't skip (let AI router decide)
    - Bot messages that DON'T tag this bot → skip
    - Own messages (agent contains my_username) → always skip
    """
    agent_lower = agent.lower()
    my_lower = my_username.lower().lstrip("@")

    # Always skip own messages
    if my_lower in agent_lower:
        return True

    # Human messages → always process
    if not is_bot_agent(agent):
        return False

    # Bot message — check if it tags this bot
    content_lower = msg_content.lower()
    # Match @ClaudeSSvidBot, @claude, claude, etc.
    if my_lower in content_lower or f"@{my_lower}" in content_lower:
        return False  # Tagged → process it

    # Also check without underscores (e.g. "claudessvid" matches "claude_ssvid")
    my_no_special = my_lower.replace("_", "").replace("bot", "")
    if my_no_special and len(my_no_special) > 3 and my_no_special in content_lower:
        return False

    # Bot message, not tagged → skip
    return True


def kill_previous_instance(bot_name: str, wait_interval: int = 300, max_wait: int = 3600):
    """Kill any previous instance of this bot before starting.
    Uses a PID file at {MEMORY_DIR}/.{bot_name}.pid to track the running instance.
    Called at the very start of each bot's main() to prevent duplicate processes.

    For Claude: if the previous instance is actively thinking (lock file exists,
    child process alive), wait up to max_wait (default 1h) checking every
    wait_interval (default 5 min) before force-killing — same logic as
    restart_bot.sh --wait."""
    pid_file = os.path.join(STATE_DIR, f".{bot_name}.pid")
    current_pid = os.getpid()

    if os.path.exists(pid_file):
        try:
            with open(pid_file, "r") as f:
                old_pid = int(f.read().strip())
            if old_pid != current_pid:
                os.kill(old_pid, 0)  # Check if alive (raises ProcessLookupError if dead)

                # Claude-specific: wait for thinking to finish before killing
                if bot_name == "claude":
                    waited = 0
                    while waited < max_wait:
                        lock_path = _thinking_lock_path("claude")
                        if not os.path.exists(lock_path):
                            break  # Not thinking → kill immediately
                        try:
                            with open(lock_path, "r") as lf:
                                lock_data = json.loads(lf.read())
                            child_pid = lock_data.get("child_pid")
                            started = lock_data.get("started", 0)
                            thinking_secs = int(time.time() - started)
                            if child_pid:
                                os.kill(child_pid, 0)  # Check child alive
                                # Child alive → Claude is working
                                logger.info(
                                    f"[DEDUP] Claude is thinking ({thinking_secs}s) — "
                                    f"waiting ({waited}/{max_wait}s)..."
                                )
                                time.sleep(wait_interval)
                                waited += wait_interval
                                continue
                        except (ProcessLookupError, json.JSONDecodeError, KeyError):
                            pass  # Child dead or lock corrupt → not really thinking
                        break  # Exit wait loop

                    if waited >= max_wait:
                        logger.warning(f"[DEDUP] Claude still thinking after {max_wait}s — force killing")

                logger.info(f"[DEDUP] Killing previous {bot_name} instance (pid={old_pid})")
                os.kill(old_pid, signal.SIGTERM)
                time.sleep(3)
                try:
                    os.kill(old_pid, 0)
                    os.kill(old_pid, signal.SIGKILL)
                    logger.info(f"[DEDUP] Force-killed previous {bot_name} (pid={old_pid})")
                except ProcessLookupError:
                    pass
                # Clean thinking lock after kill
                lock_path = _thinking_lock_path(bot_name)
                if os.path.exists(lock_path):
                    try:
                        os.remove(lock_path)
                    except Exception:
                        pass
        except (ValueError, ProcessLookupError, PermissionError):
            pass

    try:
        with open(pid_file, "w") as f:
            f.write(str(current_pid))
    except Exception as e:
        logger.warning(f"[DEDUP] Could not write PID file: {e}")


def safe_timestamp(val) -> float:
    """Convert any timestamp format to float. Handles Unix float, int, and ISO strings."""
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            from datetime import datetime
            # ISO format: "2026-02-24T22:56:51" or "2026-02-24 22:56:51"
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
                try:
                    return datetime.strptime(val, fmt).timestamp()
                except ValueError:
                    continue
        except Exception as e:
            logger.debug(f"Timestamp parse fallback: {e}")
    return 0.0

# ---------------------------------------------------------------------------
# File I/O helpers (atomic write pattern to prevent corruption)
# ---------------------------------------------------------------------------

# Global sequence counter for intercom messages (monotonic, survives within process)
_seq_counter_lock = asyncio.Lock() if hasattr(asyncio, 'Lock') else None
_HISTORY_LOCK = "/tmp/team_history.lock"


def _flock_with_timeout(fd, lock_type, timeout=10.0):
    """Non-blocking flock with retry loop and timeout.
    Raises TimeoutError if lock cannot be acquired within timeout."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, lock_type | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Cannot acquire file lock within {timeout}s")
            time.sleep(0.05)


def _atomic_write_json(filepath: str, data: dict):
    """Write JSON atomically: write to temp file, then rename.
    This prevents corruption if two processes write simultaneously."""
    dir_path = os.path.dirname(filepath)
    os.makedirs(dir_path, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dir_path, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.rename(tmp_path, filepath)  # Atomic on same filesystem
    except Exception:
        # Clean up temp file on failure
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _safe_read_json(filepath: str, default=None) -> dict:
    """Read JSON with corruption safety. Returns default on any error."""
    if default is None:
        default = {}
    if not os.path.exists(filepath):
        return default
    try:
        with open(filepath, "r") as f:
            content = f.read()
            if not content.strip():
                return default
            return json.loads(content)
    except (json.JSONDecodeError, ValueError) as e:
        logger.warning(f"JSON corrupted in {filepath}, using backup: {e}")
        # Try backup file
        backup = filepath + ".bak"
        if os.path.exists(backup):
            try:
                with open(backup, "r") as f:
                    return json.loads(f.read())
            except Exception as e:
                logger.debug(f"Backup file also unreadable: {e}")
        return default
    except Exception as e:
        logger.error(f"_safe_read_json error ({filepath}): {e}")
        return default


def read_history_safe() -> dict:
    """Thread-safe read of team_chat_history.json with corruption recovery."""
    return _safe_read_json(TEAM_HISTORY_FILE, default={"history": []})


def write_history_entry(entry: dict, max_entries: int = 100):
    """Atomic write of a new entry to team_chat_history.json.
    Uses file lock + atomic rename to prevent corruption."""
    try:
        dir_path = os.path.dirname(TEAM_HISTORY_FILE)
        os.makedirs(dir_path, exist_ok=True)

        # Use a separate lock file (not the data file itself)
        with open(_HISTORY_LOCK, "a+") as lock_f:
            _flock_with_timeout(lock_f, fcntl.LOCK_EX)
            try:
                # Read current data
                data = _safe_read_json(TEAM_HISTORY_FILE, default={"history": []})
                history = data.get("history", [])

                # Assign monotonic sequence number
                max_seq = max((e.get("seq", 0) for e in history), default=0)
                entry["seq"] = max_seq + 1

                history.append(entry)
                history = history[-max_entries:]
                data["history"] = history

                # Backup current file before overwriting
                if os.path.exists(TEAM_HISTORY_FILE):
                    try:
                        import shutil
                        shutil.copy2(TEAM_HISTORY_FILE, TEAM_HISTORY_FILE + ".bak")
                    except Exception as e:
                        logger.warning(f"Could not create history backup: {e}")

                # Atomic write
                _atomic_write_json(TEAM_HISTORY_FILE, data)
            finally:
                fcntl.flock(lock_f, fcntl.LOCK_UN)
    except Exception as e:
        logger.error(f"write_history_entry error: {e}")


def get_current_max_seq() -> int:
    """Return the highest seq number in team_chat_history.json.
    Used by bots on startup to avoid replaying old messages."""
    data = read_history_safe()
    history = data.get("history", [])
    if not history:
        return 0
    return max((e.get("seq", 0) for e in history), default=0)


async def async_read_history() -> dict:
    return await asyncio.to_thread(read_history_safe)


async def async_write_history_entry(entry: dict, max_entries: int = 100):
    await asyncio.to_thread(write_history_entry, entry, max_entries)


def log_sent_message(sent_msg, full_text: str):
    """Log a bot's sent message to history using the Message result from send_message().
    Same entry format as puller writes for human messages — unified history."""
    try:
        from_user = sent_msg.from_user
        sender = (from_user.username if from_user else None) or "unknown"
        ts = sent_msg.date.timestamp() if hasattr(sent_msg.date, 'timestamp') else time.time()
        write_history_entry({
            "agent": sender,
            "message": full_text[:5000],
            "timestamp": ts,
            "message_id": sent_msg.message_id,
        })
    except Exception as e:
        logger.error(f"log_sent_message error: {e}")


# ---------------------------------------------------------------------------
# Status file helpers
# ---------------------------------------------------------------------------

def set_status(status_file: str, state: str):
    """Write bot status atomically."""
    try:
        _atomic_write_json(status_file, {"state": state, "timestamp": time.time()})
    except Exception as e:
        logger.error(f"set_status error: {e}")


# ---------------------------------------------------------------------------
# Persistent seq tracking: survives bot restarts
# ---------------------------------------------------------------------------

def load_last_processed_seq(bot_name: str) -> int:
    """Load persisted seq from file. Returns 0 if not found."""
    path = os.path.join(STATE_DIR, f"{bot_name}_seq_state.json")
    data = _safe_read_json(path, default={})
    return data.get("last_processed_seq", 0)


def save_last_processed_seq(bot_name: str, seq: int):
    """Persist seq to file (atomic write)."""
    path = os.path.join(STATE_DIR, f"{bot_name}_seq_state.json")
    _atomic_write_json(path, {"last_processed_seq": seq, "updated_at": time.time()})


# ---------------------------------------------------------------------------
# Thinking lock: prevents duplicate task on restart
# ---------------------------------------------------------------------------

def _thinking_lock_path(bot_name: str) -> str:
    return os.path.join(STATE_DIR, f".{bot_name}_thinking.lock")


def acquire_thinking_lock(bot_name: str, max_age_seconds: int = 3600):
    """Create a lock file indicating this bot is actively thinking/processing.
    Stale locks older than max_age_seconds (default 1 hour) are auto-cleaned.
    Claude watchdog = 45min, Gemini = 10min, so 1 hour covers both with margin."""
    path = _thinking_lock_path(bot_name)
    # Clean stale lock
    if os.path.exists(path):
        try:
            age = time.time() - os.path.getmtime(path)
            if age > max_age_seconds:
                os.remove(path)
                logger.info(f"Removed stale thinking lock for {bot_name} (age={age:.0f}s)")
        except Exception as e:
            logger.debug(f"Could not clean stale thinking lock for {bot_name}: {e}")
    with open(path, "w") as f:
        f.write(json.dumps({"bot": bot_name, "started": time.time(), "pid": os.getpid(), "child_pid": None}))


def update_thinking_lock_child(bot_name: str, child_pid: int):
    """Update the lock file with the child process PID (e.g., Claude CLI subprocess)."""
    path = _thinking_lock_path(bot_name)
    try:
        if os.path.exists(path):
            with open(path, "r") as f:
                lock_data = json.loads(f.read())
            lock_data["child_pid"] = child_pid
            with open(path, "w") as f:
                f.write(json.dumps(lock_data))
    except Exception as e:
        logger.debug(f"Could not update thinking lock child PID for {bot_name}: {e}")


def release_thinking_lock(bot_name: str):
    """Remove the thinking lock file."""
    path = _thinking_lock_path(bot_name)
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def is_thinking(bot_name: str, max_age_seconds: int = 3600) -> bool:
    """Check if a bot is currently thinking (lock file exists, PID alive, and not stale)."""
    path = _thinking_lock_path(bot_name)
    if not os.path.exists(path):
        return False
    try:
        age = time.time() - os.path.getmtime(path)
        if age > max_age_seconds:
            os.remove(path)
            logger.info(f"Auto-cleaned stale thinking lock for {bot_name} (age={age:.0f}s)")
            return False

        # Check if the process(es) that created the lock are still alive
        with open(path, "r") as f:
            lock_data = json.loads(f.read())

        # Check child PID first (the actual worker, e.g. Claude CLI)
        child_pid = lock_data.get("child_pid")
        parent_pid = lock_data.get("pid", 0)

        # If child exists, that's the real worker — check if it's alive
        if child_pid:
            try:
                os.kill(child_pid, 0)
                return True  # Child still running → still thinking
            except ProcessLookupError:
                # Child dead → work is done, clean up lock
                os.remove(path)
                logger.info(f"Cleaned thinking lock for {bot_name} (child PID {child_pid} finished)")
                return False
            except PermissionError:
                return True  # Can't check but process exists

        # No child PID recorded yet — check parent (bot process)
        if parent_pid and parent_pid != os.getpid():
            try:
                os.kill(parent_pid, 0)
                return True  # Parent still alive → still setting up
            except ProcessLookupError:
                os.remove(path)
                logger.info(f"Cleaned orphaned thinking lock for {bot_name} (PID {parent_pid} dead, no child)")
                return False
            except PermissionError:
                return True

        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Dedup context: summarize recent bot responses for AI topic dedup
# ---------------------------------------------------------------------------

def build_dedup_context(bot_name: str, history: list, lookback: int = 10) -> str:
    """Summarize N recent messages that this bot responded to on intercom.
    Used to inject into AI classify prompt for topic dedup."""
    now = time.time()
    # Filter entries where this bot was the agent (i.e., bot responded)
    bot_entries = [
        e for e in history
        if e.get("agent", "").lower() == bot_name.lower()
    ]
    # Take last N
    bot_entries = bot_entries[-lookback:]
    if not bot_entries:
        return ""

    lines = [f"[RECENT {bot_name.upper()} RESPONSES — dùng để phát hiện trùng lặp]:"]
    for e in bot_entries:
        ts = safe_timestamp(e.get("timestamp", 0))
        elapsed = now - ts
        if elapsed < 60:
            time_str = f"{int(elapsed)}s trước"
        elif elapsed < 3600:
            time_str = f"{int(elapsed // 60)}m trước"
        else:
            time_str = f"{int(elapsed // 3600)}h trước"

        msg_preview = (e.get("message") or "")[:200]
        lines.append(f"- {time_str}: {msg_preview}")

    return "\n".join(lines)


def format_history_entries(entries, lookback: int = 5):
    """Format history entries into text summary (no I/O).
    Telegram limits messages to 4096 chars, so no per-msg truncation needed."""
    lines = ["Recent Team Activity:"]
    for entry in (entries or [])[-lookback:]:
        agent = entry.get('agent', 'unknown')
        msg = entry.get('message', "") or ""
        lines.append(f"- @{agent}: {msg}")
    return "\n".join(lines)


def build_conversation_context(history: list, lookback: int = 10) -> str:
    """Build a summary of the last N messages from ALL agents.
    Gives AI classifier full conversation context to detect loops/echoes."""
    recent = history[-lookback:] if len(history) > lookback else history
    if not recent:
        return ""

    now = time.time()
    lines = ["[RECENT CONVERSATION — 10 tin nhắn gần nhất từ TẤT CẢ agents]:"]
    for e in recent:
        ts = safe_timestamp(e.get("timestamp", 0))
        elapsed = now - ts
        if elapsed < 60:
            time_str = f"{int(elapsed)}s trước"
        elif elapsed < 3600:
            time_str = f"{int(elapsed // 60)}m trước"
        else:
            time_str = f"{int(elapsed // 3600)}h trước"

        agent = e.get("agent", "?")
        seq = e.get("seq", "?")
        msg = (e.get("message", "") or "")[:200]
        lines.append(f"- [{time_str}] seq={seq} @{agent}: {msg}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Message deduplication (prevents duplicate responses on session reset)
# ---------------------------------------------------------------------------

from project_config import PROCESSED_MESSAGES_FILE

# ---------------------------------------------------------------------------
# GitHub State Pre-Check — Verify before act
# ---------------------------------------------------------------------------

def github_action_guard(bot_name: str, msg_content: str) -> dict:
    """Check GitHub state for issues mentioned in a message BEFORE acting.

    Prevents redundant actions: re-signing off, re-assigning closed tasks, etc.

    Returns:
        {
            "should_skip": bool,       # True = action already done, skip
            "reason": str,             # Why skipped (for logging)
            "state_summary": str,      # Verified GitHub state (inject into prompt)
            "issue_numbers": list[int] # Extracted issue numbers
        }
    """
    import re
    result = {"should_skip": False, "reason": "", "state_summary": "", "issue_numbers": []}

    # Extract issue numbers from message
    issue_nums = list(set(int(m) for m in re.findall(r'#(\d+)', msg_content or "")))
    if not issue_nums:
        return result
    result["issue_numbers"] = issue_nums

    try:
        import gh_ops
    except ImportError:
        return result

    state_lines = []
    skip_reasons = []

    for num in issue_nums[:5]:  # Cap at 5 to avoid API spam
        issue = gh_ops.get_issue(num)
        if not issue:
            state_lines.append(f"  #{num}: NOT FOUND")
            continue

        state = issue.get("state", "unknown")
        labels = [l.get("name", "") if isinstance(l, dict) else l
                  for l in issue.get("labels", [])]
        status_label = next((l for l in labels if l.startswith("status:")), "no-status")

        state_lines.append(
            f"  #{num}: state={state}, {status_label}"
        )

        # Bot-specific skip rules
        if bot_name == "gemini":
            if state == "closed":
                skip_reasons.append(f"#{num} already CLOSED")
        elif bot_name == "claude":
            if state == "closed":
                skip_reasons.append(f"#{num} already CLOSED")
            if "status:review" in labels:
                skip_reasons.append(f"#{num} already in review — wait for QA")
        elif bot_name == "gpt":
            if state == "closed":
                skip_reasons.append(f"#{num} already CLOSED")

    result["state_summary"] = "[VERIFIED GITHUB STATE]\n" + "\n".join(state_lines)
    if skip_reasons:
        result["should_skip"] = True
        result["reason"] = "; ".join(skip_reasons)

    return result


# ---------------------------------------------------------------------------
# GitHub comment polling state (Wave 3)
# ---------------------------------------------------------------------------

def load_gh_poll_state(bot_name: str) -> dict:
    """Load {issue_number: last_seen_comment_id} mapping.

    Each bot tracks which comments it has already processed per issue,
    so on restart it only handles NEW comments.

    Args:
        bot_name: "claude", "gemini", or "gpt"

    Returns:
        Dict mapping issue_number (str) → last_seen_comment_id (int)
    """
    path = os.path.join(STATE_DIR, f"{bot_name}_gh_poll_state.json")
    return _safe_read_json(path, default={})


def save_gh_poll_state(bot_name: str, state: dict):
    """Save GitHub poll state atomically.

    Args:
        bot_name: "claude", "gemini", or "gpt"
        state: Dict mapping issue_number (str) → last_seen_comment_id (int)
    """
    path = os.path.join(STATE_DIR, f"{bot_name}_gh_poll_state.json")
    _atomic_write_json(path, state)


# ---------------------------------------------------------------------------
# Backlog Scanner — proactive work discovery (Producer 3)
# ---------------------------------------------------------------------------

BACKLOG_CRITERIA = {
    "claude": {"any_of": ["bot:claude", "status:approved", "type:phase-overview"]},
    "gemini": {"any_of": ["status:draft", "status:review", "type:phase-overview"]},
    "gpt":    {"any_of": ["status:draft", "type:phase-overview"]},
}
BACKLOG_COOLDOWN_SECS = 300    # 5 min between re-triggers (same labels)
BACKLOG_MAX_TRIGGERS = 3       # max retries per issue before going silent

# === ISSUE LIFECYCLE (3-gate flow) ===
# draft → approved → in-progress → Gate 2 (auto-check) → Gate 3 (diff review + verdict) → CLOSE/REJECT

# Status-driven workflow: maps bot → {status_label: action_verb}
STATUS_WORKFLOW = {
    "claude": {
        "status:approved": "implement",
        "type:phase-overview": "review",
    },
    "gemini": {
        "status:draft": "review",
        "status:review": "qa_review",
        "type:phase-overview": "review",
    },
    "gpt": {
        "status:draft": "review",
        "type:phase-overview": "review",
    },
}
BACKLOG_IMPLEMENTING_TIMEOUT = 5400  # 90 min — matches Claude watchdog

# --- GitHub Changelog Producer (Producer 4) ---
# Maps bot_name → {events: set of event types, labels: set of label names}
# A changelog event is "relevant" if its event type is in `events` AND
# (for labeled/unlabeled) its label_name is in `labels`.
CHANGELOG_RELEVANCE = {
    "claude": {
        "events": {"closed", "reopened", "labeled", "unlabeled"},
        "labels": {"status:approved", "status:draft", "bot:claude",
                   "sign-off:gemini", "sign-off:gpt"},
    },
    "gemini": {
        "events": {"closed", "reopened", "labeled", "unlabeled", "milestoned"},
        "labels": {"status:in-progress", "status:review", "status:draft",
                   "status:approved", "sign-off:gemini", "sign-off:gpt",
                   "bot:claude", "bot:gpt"},
    },
    "gpt": {
        "events": {"closed", "reopened", "labeled", "unlabeled"},
        "labels": {"status:draft", "sign-off:gpt", "type:phase-overview"},
    },
}


def _gh_events_state_path(bot_name: str) -> str:
    return os.path.join(STATE_DIR, f"{bot_name}_gh_events_state.json")


def load_gh_events_state(bot_name: str) -> dict:
    """Load GitHub changelog producer state: {last_seen_event_id: int}."""
    return _safe_read_json(_gh_events_state_path(bot_name), default={"last_seen_event_id": 0})


def save_gh_events_state(bot_name: str, state: dict):
    """Save GitHub changelog producer state atomically."""
    _atomic_write_json(_gh_events_state_path(bot_name), state)


async def github_changelog_producer(bot_name: str, event_queue: "EventQueue"):
    """Poll GitHub Issues Events API and enqueue relevant changelog events.

    Uses a monotonic watermark (last_seen_event_id) so each event is processed
    at most once. Relevant events are filtered by CHANGELOG_RELEVANCE config.
    Routes via SharedEventLedger + RoleRouter for cross-bot dedup.
    """
    if not should_poll_github(bot_name):
        return
    import gh_ops

    relevance = CHANGELOG_RELEVANCE.get(bot_name)
    if not relevance:
        return

    state = load_gh_events_state(bot_name)
    last_seen = state.get("last_seen_event_id", 0)

    raw_events = gh_ops.get_repo_issue_events(since_id=last_seen, per_page=50)
    if not raw_events:
        return

    # Update watermark to highest event id (ALWAYS, even if nothing relevant)
    new_watermark = max(e["id"] for e in raw_events)
    state["last_seen_event_id"] = new_watermark
    save_gh_events_state(bot_name, state)

    # Filter by relevance
    relevant_events = relevance["events"]
    relevant_labels = relevance["labels"]
    filtered = []
    for e in raw_events:
        evt_type = e["event"]
        if evt_type not in relevant_events:
            continue
        # For labeled/unlabeled, also check if the label is relevant
        if evt_type in ("labeled", "unlabeled"):
            if e["label_name"] not in relevant_labels:
                continue
        filtered.append(e)

    if not filtered:
        logger.debug(f"[CHANGELOG:{bot_name}] {len(raw_events)} events polled, 0 relevant")
        return

    # Tách individual events (thay vì 1 batch)
    individual_events = []
    for e in filtered:
        evt = UnifiedEvent(
            event_id=str(uuid.uuid4()),
            source="github",
            event_type="changelog",
            author="github",
            content=f"[CHANGELOG] #{e['issue_number']} **{e['event']}** by {e['actor']} — \"{e['issue_title']}\"",
            timestamp=time.time(),
            issue_ref=e["issue_number"],
            issue_title=e["issue_title"],
            metadata={
                "changelog_event_type": e["event"],
                "changelog_label": e.get("label_name", ""),
                "actor": e["actor"],
                "issue_state": e["issue_state"],
                "changelog_event_id": e["id"],
            },
        )
        individual_events.append(evt)

    # Route via SharedEventLedger
    for event in individual_events:
        enqueued = await try_register_and_enqueue(event, bot_name, event_queue)
        if enqueued:
            logger.info(
                f"[CHANGELOG:{bot_name}] #{event.issue_ref} {event.metadata.get('changelog_event_type', '')} enqueued"
            )


def _backlog_state_path(bot_name: str) -> str:
    return os.path.join(STATE_DIR, f"{bot_name}_backlog.json")


def load_backlog_state(bot_name: str) -> dict:
    """Load backlog scanner state: {issue_number_str: {labels, label_hash, ...}}."""
    return _safe_read_json(_backlog_state_path(bot_name), default={})


def save_backlog_state(bot_name: str, state: dict):
    """Save backlog scanner state atomically."""
    _atomic_write_json(_backlog_state_path(bot_name), state)


def _label_hash(labels: list) -> str:
    """Deterministic hash of label names for change detection."""
    names = sorted(
        lbl.get("name", lbl) if isinstance(lbl, dict) else str(lbl)
        for lbl in labels
    )
    return ",".join(names)


async def backlog_scan_producer(bot_name: str, event_queue: "EventQueue"):
    """Safety-net backlog scanner with ledger dedup.

    P4 (changelog) handles real-time workflow events. P3 scans all open issues
    as a safety net — but ONLY enqueues if the SharedEventLedger doesn't already
    have a recent entry for the same issue+action. This prevents duplicate
    triggers while still catching events P4 may have missed (outage, data loss).
    Also detects stuck issues (status:in-progress > 90 min timeout).
    """
    import gh_ops

    criteria = BACKLOG_CRITERIA.get(bot_name)
    workflow = STATUS_WORKFLOW.get(bot_name, {})
    if not criteria:
        return

    state = load_backlog_state(bot_name)
    now = time.time()
    ledger = get_shared_ledger()

    # Collect all matching issues (deduplicated by issue number)
    seen_issues = {}  # {number: issue_dict}
    for label in criteria["any_of"]:
        issues = gh_ops.get_issues_with_label(label, state="open")
        for issue in issues:
            num = issue.get("number")
            if num and num not in seen_issues:
                seen_issues[num] = issue

    # Build list of actionable tasks
    actionable_tasks = []  # [(num, issue, action, reason, new_count, label_names, hash)]

    for num, issue in seen_issues.items():
        num_str = str(num)
        current_labels = issue.get("labels", [])
        label_names = [
            lbl.get("name", lbl) if isinstance(lbl, dict) else str(lbl)
            for lbl in current_labels
        ]
        current_hash = _label_hash(current_labels)

        # --- Stuck detection: status:in-progress timeout ---
        if "status:in-progress" in label_names:
            entry = state.get(num_str, {})
            in_progress_since = entry.get("in_progress_since", 0)
            if in_progress_since == 0:
                state[num_str] = {**entry, "in_progress_since": now}
                continue
            elapsed = now - in_progress_since
            if elapsed < BACKLOG_IMPLEMENTING_TIMEOUT:
                continue
            action = "unstick"
            reason = f"stuck_timeout ({elapsed:.0f}s > {BACKLOG_IMPLEMENTING_TIMEOUT}s)"
            actionable_tasks.append((num, issue, action, reason, 1, label_names, current_hash))
            logger.info(f"[BACKLOG:{bot_name}] #{num} STUCK — {reason}")
            continue

        # Clear in_progress_since if issue is no longer in-progress
        if num_str in state and "in_progress_since" in state.get(num_str, {}):
            state[num_str].pop("in_progress_since", None)

        # Determine action from status workflow
        action = None
        for status_label, action_verb in workflow.items():
            if status_label in label_names:
                action = action_verb
                break
        if not action:
            continue

        # Skip if bot already reviewed (legacy sign-off label still checked for GPT compat)
        if action == "review" and f"sign-off:{bot_name}" in label_names:
            continue

        # Skip blocked issues (label or body keyword)
        if "status:blocked" in label_names:
            continue
        if action == "implement":
            body = (issue.get("body") or "").lower()
            if "blocked on" in body or "blocked by" in body or "⛔ blocked" in body:
                continue

        # Skip if already in review (Gate 3 pending)
        if action == "implement" and "status:review" in label_names:
            continue

        # --- Ledger dedup: skip if P4 already registered a recent event for this issue+action ---
        if ledger.has_recent_entry(num, bot_name, action):
            logger.debug(f"[BACKLOG:{bot_name}] #{num} ({action}) already in ledger, skipping")
            continue

        # Cooldown / trigger limits
        entry = state.get(num_str)
        if entry:
            prev_hash = entry.get("label_hash", "")
            last_triggered = entry.get("last_triggered", 0)
            trigger_count = entry.get("trigger_count", 0)
            if current_hash == prev_hash:
                if trigger_count >= BACKLOG_MAX_TRIGGERS:
                    continue
                if now - last_triggered < BACKLOG_COOLDOWN_SECS:
                    continue
                reason = "cooldown_retry"
                new_count = trigger_count + 1
            else:
                reason = "labels_changed"
                new_count = 1
        else:
            reason = "new_issue"
            new_count = 1

        actionable_tasks.append((num, issue, action, reason, new_count, label_names, current_hash))
        logger.info(
            f"[BACKLOG:{bot_name}] Candidate #{num} ({action}, {reason}, "
            f"count={new_count}/{BACKLOG_MAX_TRIGGERS})"
        )

    # Sort + sequential ordering (1 task per action type)
    actionable_tasks.sort(key=lambda t: t[0])
    seen_actions = set()
    sequential_tasks = []
    for task in actionable_tasks:
        action = task[2]
        if action not in seen_actions:
            seen_actions.add(action)
            sequential_tasks.append(task)
    actionable_tasks = sequential_tasks

    # Update state for surviving tasks
    for num, issue, action, reason, new_count, label_names, current_hash in actionable_tasks:
        state[str(num)] = {
            "labels": label_names,
            "label_hash": current_hash,
            "last_triggered": now,
            "trigger_count": new_count,
        }

    # Cleanup stale entries
    open_numbers = {str(n) for n in seen_issues}
    for k in [k for k in state if k not in open_numbers]:
        del state[k]

    save_backlog_state(bot_name, state)

    if not actionable_tasks:
        return

    # Build batch event
    task_lines = []
    all_issue_refs = []
    for idx, (num, issue, action, reason, _count, label_names, _hash) in enumerate(actionable_tasks, 1):
        title = issue.get("title", "")
        matching_status = [l for l in label_names if l.startswith("status:") or l.startswith("type:")]
        status_str = matching_status[0] if matching_status else "unknown"
        stuck_suffix = " ⚠️ STUCK" if action == "unstick" else ""
        task_lines.append(
            f"{idx}. #{num} [{status_str}] \"{title}\" ({action}){stuck_suffix}\n"
            f"   Labels: {', '.join(label_names)}"
        )
        all_issue_refs.append(num)

    primary_num = actionable_tasks[0][0]
    primary_issue = actionable_tasks[0][1]
    primary_labels = actionable_tasks[0][5]

    content = (
        f"[BACKLOG] {len(actionable_tasks)} actionable task(s) for {bot_name.capitalize()}:\n\n"
        + "\n".join(task_lines)
        + "\n\nPick the most important task and process it."
    )
    if bot_name == "claude":
        content += " Set status:in-progress before starting."

    event = UnifiedEvent(
        event_id=str(uuid.uuid4()),
        source="github",
        event_type="human_comment",
        author="github",
        content=content,
        timestamp=now,
        issue_ref=primary_num,
        issue_title=primary_issue.get("title", ""),
        issue_labels=primary_labels,
        comment_id=None,
        metadata={"backlog_issues": all_issue_refs},
    )

    enqueued = await try_register_and_enqueue(event, bot_name, event_queue)
    if enqueued:
        logger.info(
            f"[BACKLOG:{bot_name}] Batch event enqueued — "
            f"{len(actionable_tasks)} task(s): {all_issue_refs}"
        )


def advance_issue_status(issue_number: int, from_status: str, to_status: str) -> tuple:
    """Helper for bots to advance issue status atomically.

    Delegates to gh_ops.advance_status() which adds the new label FIRST,
    then removes the old one (no zero-status window).

    Args:
        issue_number: GitHub issue number.
        from_status: Current status without prefix, e.g. "approved".
        to_status: Target status without prefix, e.g. "in-progress".

    Returns:
        (success: bool, detail: str)
    """
    import gh_ops
    return gh_ops.advance_status(issue_number, from_status, to_status)


# ---------------------------------------------------------------------------
# Shared Event Ledger — single source of truth for cross-bot coordination
# ---------------------------------------------------------------------------

class SharedEventLedger:
    """Central coordination — 1 shared file, all bots read/write with fcntl lock."""
    LEDGER_PATH = os.path.join(STATE_DIR, "shared_event_ledger.json")
    LOCK_PATH = LEDGER_PATH + ".lock"
    MAX_ENTRIES = 500
    ENTRY_TTL = 86400  # 24h

    def try_register(self, fingerprint: str, assignments: dict,
                     event_summary: str, source: str, discoverer: str) -> dict:
        """Atomic register. Returns {"is_new": bool, "my_assignments": dict}.

        Uses fcntl.flock(LOCK_EX). If fingerprint exists, returns existing assignments.
        """
        os.makedirs(os.path.dirname(self.LEDGER_PATH), exist_ok=True)
        try:
            with open(self.LOCK_PATH, "w") as lock_fd:
                _flock_with_timeout(lock_fd, fcntl.LOCK_EX, timeout=10.0)
                try:
                    data = _safe_read_json(self.LEDGER_PATH, default={"events": {}})
                    events = data.get("events", {})

                    if fingerprint in events:
                        existing = events[fingerprint]
                        return {
                            "is_new": False,
                            "my_assignments": existing.get("assignments", {}),
                        }

                    # Register new event
                    events[fingerprint] = {
                        "discovered_by": discoverer,
                        "discovered_at": time.time(),
                        "assignments": {
                            bot: {"purpose": info["purpose"], "status": "pending"}
                            for bot, info in assignments.items()
                        },
                        "event_summary": event_summary[:300],
                        "source": source,
                    }

                    data["events"] = events
                    data = self._prune(data)
                    _atomic_write_json(self.LEDGER_PATH, data)

                    return {
                        "is_new": True,
                        "my_assignments": events[fingerprint]["assignments"],
                    }
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except Exception as e:
            logger.warning(f"SharedEventLedger.try_register error: {e}")
            # Fail-open: treat as new so event isn't lost
            return {"is_new": True, "my_assignments": assignments}

    def mark_done(self, fingerprint: str, bot_name: str):
        """Mark bot's assignment as done."""
        try:
            with open(self.LOCK_PATH, "w") as lock_fd:
                _flock_with_timeout(lock_fd, fcntl.LOCK_EX, timeout=10.0)
                try:
                    data = _safe_read_json(self.LEDGER_PATH, default={"events": {}})
                    entry = data.get("events", {}).get(fingerprint)
                    if entry and bot_name in entry.get("assignments", {}):
                        entry["assignments"][bot_name]["status"] = "done"
                        entry["assignments"][bot_name]["done_at"] = time.time()
                        _atomic_write_json(self.LEDGER_PATH, data)
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except Exception as e:
            logger.warning(f"SharedEventLedger.mark_done error: {e}")

    def is_registered(self, fingerprint: str) -> bool:
        """Lock-free check if fingerprint exists."""
        data = _safe_read_json(self.LEDGER_PATH, default={"events": {}})
        return fingerprint in data.get("events", {})

    def has_recent_entry(self, issue_number: int, bot_name: str, action: str,
                         max_age: float = 3600) -> bool:
        """Check if ledger has a recent entry for this issue+bot with matching action.

        Used by P3 (backlog) to skip issues already handled by P4 (changelog).
        Matches on issue number in fingerprint + bot assignment purpose containing action.
        """
        data = _safe_read_json(self.LEDGER_PATH, default={"events": {}})
        now = time.time()
        # Map P3 action verbs to P4 purpose patterns
        action_patterns = {
            "implement": ("backlog_implement", "label_added:status:approved"),
            "sign_off": ("backlog_sign_off", "label_added:status:draft"),
            "review": ("backlog_review", "label_added:sign-off", "label_relevant_comment"),
            "qa_review": ("label_added:status:review",),
            "unstick": (),  # Always allow stuck detection
        }
        patterns = action_patterns.get(action, ())
        if not patterns:
            return False

        for fp, entry in data.get("events", {}).items():
            # Check fingerprint contains this issue number
            parts = fp.split(":")
            if len(parts) >= 2 and parts[1] == str(issue_number):
                age = now - entry.get("discovered_at", 0)
                if age > max_age:
                    continue
                # Check if bot has an assignment with matching purpose
                assignment = entry.get("assignments", {}).get(bot_name, {})
                purpose = assignment.get("purpose", "")
                if any(p in purpose or purpose in p for p in patterns):
                    return True
        return False

    RECOVERY_TTL = 1800  # 30 min — don't recover events older than this

    def get_my_pending(self, bot_name: str) -> list:
        """Return events where bot has status='pending' and younger than RECOVERY_TTL.
        Uses fcntl lock to prevent race conditions when expiring stale entries."""
        try:
            with open(self.LOCK_PATH, "w") as lock_fd:
                _flock_with_timeout(lock_fd, fcntl.LOCK_EX, timeout=10.0)
                try:
                    data = _safe_read_json(self.LEDGER_PATH, default={"events": {}})
                    cutoff = time.time() - self.RECOVERY_TTL
                    pending = []
                    stale = 0
                    for fp, entry in data.get("events", {}).items():
                        assignment = entry.get("assignments", {}).get(bot_name, {})
                        if assignment.get("status") == "pending":
                            if entry.get("discovered_at", 0) < cutoff:
                                assignment["status"] = "done"
                                assignment["done_at"] = time.time()
                                stale += 1
                                continue
                            pending.append({
                                "fingerprint": fp,
                                "event_summary": entry.get("event_summary", ""),
                                "discovered_at": entry.get("discovered_at", 0),
                                "purpose": assignment.get("purpose", ""),
                                "source": entry.get("source", ""),
                            })
                    if stale:
                        logger.info(f"[LEDGER] Auto-expired {stale} stale pending events for {bot_name} (>{self.RECOVERY_TTL}s old)")
                        _atomic_write_json(self.LEDGER_PATH, data)
                    return pending
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except Exception as e:
            logger.warning(f"Ledger recovery error: {e}")
            return []

    def _prune(self, data: dict) -> dict:
        """Remove entries older than ENTRY_TTL or when > MAX_ENTRIES."""
        events = data.get("events", {})
        cutoff = time.time() - self.ENTRY_TTL

        # Remove expired
        events = {k: v for k, v in events.items()
                  if v.get("discovered_at", 0) > cutoff}

        # If still over limit, keep newest
        if len(events) > self.MAX_ENTRIES:
            sorted_items = sorted(events.items(),
                                  key=lambda x: x[1].get("discovered_at", 0),
                                  reverse=True)
            events = dict(sorted_items[:self.MAX_ENTRIES])

        data["events"] = events
        return data


# Singleton accessor
_shared_ledger = None

def get_shared_ledger() -> SharedEventLedger:
    """Get or create the shared event ledger singleton."""
    global _shared_ledger
    if _shared_ledger is None:
        _shared_ledger = SharedEventLedger()
    return _shared_ledger


# ---------------------------------------------------------------------------
# Fingerprinting — deterministic event identity
# ---------------------------------------------------------------------------

def fingerprint_event(event: "UnifiedEvent") -> str:
    """Deterministic fingerprint per event source.

    P4: "p4:{issue_number}:{event_type}:{changelog_event_id}"
    P3: "p3:{issue_number}:{action}:{label_hash_8chars}"
    P2: "p2:{comment_id}"
    P1: "p1:{chat_id}:{telegram_seq}"
    """
    md = event.metadata

    # P4 changelog
    if event.event_type == "changelog" and md.get("changelog_event_id"):
        return f"p4:{event.issue_ref}:{md.get('changelog_event_type', '')}:{md['changelog_event_id']}"

    # P3 backlog (batch event)
    if md.get("backlog_issues"):
        issues = sorted(md["backlog_issues"])
        issues_str = ",".join(str(i) for i in issues)
        label_hash = hashlib.md5(issues_str.encode()).hexdigest()[:8]
        # Extract action from content
        action = "unknown"
        for a in ("implement", "sign_off", "review", "qa_review", "unstick"):
            if f"({a})" in event.content:
                action = a
                break
        return f"p3:{event.issue_ref}:{action}:{label_hash}"

    # P2 github comment
    if event.source == "github" and event.comment_id:
        return f"p2:{event.comment_id}"

    # P1 telegram
    if event.source == "telegram" and event.telegram_seq:
        return f"p1:{TELEGRAM_GROUP_ID}:{event.telegram_seq}"

    # Fallback: hash of content
    content_hash = hashlib.md5(event.content[:200].encode()).hexdigest()[:12]
    return f"fx:{event.source}:{content_hash}"


# ---------------------------------------------------------------------------
# Role Router — deterministic event→bot assignment
# ---------------------------------------------------------------------------

class RoleRouter:
    """Deterministic event→bot assignment. Returns {bot_name: {"purpose": str}}."""

    def route(self, event: "UnifiedEvent", discoverer: str) -> dict:
        """Route event. Returns {bot_name: {"purpose": str}, ...}"""
        md = event.metadata

        # P4 changelog
        if event.event_type == "changelog":
            return self._route_changelog(event, md.get("actor", ""))

        # P3 backlog
        if md.get("backlog_issues"):
            return self._route_backlog(event, md.get("actor", ""))

        # P2 github comment
        if event.source == "github" and event.comment_id:
            return self._route_github_comment(event, md.get("actor", ""))

        # P1 telegram
        if event.source == "telegram":
            return self._route_telegram(event, event.author)

        # Default: assign to discoverer only
        return {discoverer: {"purpose": "general"}}

    def _route_changelog(self, event, actor) -> dict:
        """P4: Use CHANGELOG_RELEVANCE + STATUS_WORKFLOW. Self-echo filter."""
        evt_type = event.metadata.get("changelog_event_type", "")
        label = event.metadata.get("changelog_label", "")
        assignments = {}

        # Determine purpose from event type
        if evt_type == "closed":
            purpose = "issue_closed"
        elif evt_type == "reopened":
            purpose = "issue_reopened"
        elif evt_type == "labeled":
            purpose = f"label_added:{label}"
        elif evt_type == "unlabeled":
            purpose = f"label_removed:{label}"
        elif evt_type == "milestoned":
            purpose = "issue_milestoned"
        else:
            purpose = f"changelog:{evt_type}"

        # Route based on CHANGELOG_RELEVANCE — assign to each relevant bot
        for bot_name, rel in CHANGELOG_RELEVANCE.items():
            # Check if this event type is relevant for this bot
            if evt_type not in rel["events"]:
                continue
            # For labeled/unlabeled, check label relevance
            if evt_type in ("labeled", "unlabeled") and label not in rel["labels"]:
                continue
            # Self-echo filter: don't assign to the actor
            if self._is_self(bot_name, actor):
                continue
            assignments[bot_name] = {"purpose": purpose}

        return assignments

    def _route_backlog(self, event, actor) -> dict:
        """P3: Use BACKLOG_CRITERIA + STATUS_WORKFLOW."""
        # Backlog events are already filtered per-bot by backlog_scan_producer.
        # The event content contains the action in parentheses.
        action = "backlog_unknown"
        for a in ("implement", "sign_off", "review", "qa_review", "unstick"):
            if f"({a})" in event.content:
                action = f"backlog_{a}"
                break

        # Backlog is produced per-bot, so we infer the target from content
        content_lower = event.content.lower()
        assignments = {}
        for bot_name in ("claude", "gemini", "gpt"):
            if bot_name.capitalize() in event.content or f"for {bot_name}" in content_lower:
                assignments[bot_name] = {"purpose": action}

        # Fallback: if no bot detected in content, use BACKLOG_CRITERIA matching
        if not assignments:
            for bot_name, criteria in BACKLOG_CRITERIA.items():
                issue_labels = event.issue_labels or []
                label_names = [
                    lbl.get("name", lbl) if isinstance(lbl, dict) else str(lbl)
                    for lbl in issue_labels
                ]
                if any(lbl in criteria.get("any_of", []) for lbl in label_names):
                    assignments[bot_name] = {"purpose": action}

        return assignments

    def _route_github_comment(self, event, actor) -> dict:
        """P2: Mention detection → specific bot. Else label-based routing."""
        content_lower = event.content.lower()
        assignments = {}

        # Check for explicit bot mentions in comment
        for bot_name in ("claude", "gemini", "gpt"):
            if bot_name in content_lower:
                assignments[bot_name] = {"purpose": "mentioned_in_comment"}

        if assignments:
            return assignments

        # No explicit mention — route based on issue labels
        issue_labels = event.issue_labels or []
        label_names = [
            lbl.get("name", lbl) if isinstance(lbl, dict) else str(lbl)
            for lbl in issue_labels
        ]
        for bot_name, criteria in BACKLOG_CRITERIA.items():
            if any(lbl in criteria.get("any_of", []) for lbl in label_names):
                if not self._is_self(bot_name, actor):
                    assignments[bot_name] = {"purpose": "label_relevant_comment"}

        # Fallback: at least assign to discoverer-relevant bots
        if not assignments:
            for bot_name in ("claude", "gemini", "gpt"):
                if not self._is_self(bot_name, actor):
                    assignments[bot_name] = {"purpose": "unrouted_comment"}

        return assignments

    def _route_telegram(self, event, author) -> dict:
        """P1: Mention → specific bot. No mention → 'needs_ai_router' for all bots."""
        content_lower = event.content.lower().replace("_", "")
        is_from_bot = any(kw in author.lower() for kw in BOT_AGENT_KEYWORDS)

        # Check for explicit bot mentions
        mentioned_bots = set()
        for bot_name in ("claude", "gemini", "gpt"):
            if bot_name in content_lower:
                mentioned_bots.add(bot_name)

        if mentioned_bots:
            # Bot→bot tag: only tagged bot
            if is_from_bot:
                return {bot: {"purpose": "bot_tag"} for bot in mentioned_bots
                        if not self._is_self(bot, author)}
            # Human mentions specific bot(s)
            return {bot: {"purpose": "human_direct"} for bot in mentioned_bots}

        # No mention
        if is_from_bot:
            # Bot message with no mention — skip (bots shouldn't auto-respond to each other)
            return {}

        # Human message, no mention → needs_ai_router for all bots
        return {
            "claude": {"purpose": "needs_ai_router"},
            "gemini": {"purpose": "needs_ai_router"},
            "gpt": {"purpose": "needs_ai_router"},
        }

    @staticmethod
    def _is_self(bot_name: str, actor: str) -> bool:
        """Self-echo prevention using BOT_AGENT_KEYWORDS aliases."""
        if not actor:
            return False
        actor_lower = actor.lower()
        if bot_name in actor_lower:
            return True
        # Check specific aliases
        aliases = {
            "claude": {"claude", "claudessvid", "claude_bot", "claude_x2vpn_bot"},
            "gemini": {"gemini"},
            "gpt": {"gpt", "copilot"},
        }
        bot_aliases = aliases.get(bot_name, set())
        return any(alias in actor_lower for alias in bot_aliases)


# Singleton accessor
_role_router = None

def get_role_router() -> RoleRouter:
    """Get or create the role router singleton."""
    global _role_router
    if _role_router is None:
        _role_router = RoleRouter()
    return _role_router


# ---------------------------------------------------------------------------
# try_register_and_enqueue — central entry point for all producers
# ---------------------------------------------------------------------------

async def try_register_and_enqueue(event: "UnifiedEvent", bot_name: str,
                                    event_queue: "EventQueue") -> bool:
    """Central entry point: fingerprint → register → enqueue if assigned.

    1. fingerprint_event(event)
    2. role_router.route(event, bot_name) → assignments
    3. shared_ledger.try_register(fp, assignments, ...) → result
    4. If bot has pending assignment: inject ledger metadata → enqueue
    5. If already registered or not assigned: return False
    """
    fp = fingerprint_event(event)
    router = get_role_router()
    ledger = get_shared_ledger()

    assignments = router.route(event, bot_name)

    # If this bot isn't in the assignments, skip
    if bot_name not in assignments:
        logger.debug(f"[LEDGER:{bot_name}] {fp} — not assigned to this bot")
        return False

    # Determine event source label
    if event.event_type == "changelog":
        source = "p4_changelog"
    elif event.metadata.get("backlog_issues"):
        source = "p3_backlog"
    elif event.source == "github":
        source = "p2_github"
    else:
        source = "p1_telegram"

    result = ledger.try_register(
        fingerprint=fp,
        assignments=assignments,
        event_summary=event.content[:200],
        source=source,
        discoverer=bot_name,
    )

    if not result["is_new"]:
        # Already registered — check if this bot has a pending assignment
        my_assignment = result["my_assignments"].get(bot_name, {})
        if isinstance(my_assignment, dict) and my_assignment.get("status") == "pending":
            # Still pending from previous registration — allow enqueue
            pass
        else:
            logger.debug(f"[LEDGER:{bot_name}] {fp} — already registered, skipping")
            return False

    # Bot is assigned — inject ledger metadata and enqueue
    purpose = assignments[bot_name].get("purpose", "general")
    event.metadata["ledger_purpose"] = purpose
    event.metadata["ledger_fingerprint"] = fp

    enqueued = await event_queue.enqueue(event)
    if enqueued:
        logger.info(f"[LEDGER:{bot_name}] {fp} — registered & enqueued (purpose={purpose})")
    return enqueued


def get_new_gh_comments(bot_name: str, issue_number: int, all_comments: list) -> list:
    """Filter comments that this bot hasn't processed yet.

    Uses the bot's poll state to determine which comments are new.
    After processing, caller should update state with save_gh_poll_state().

    Args:
        bot_name: "claude", "gemini", or "gpt"
        issue_number: GitHub issue number
        all_comments: List of comment dicts from gh_ops.get_issue_comments()
                      Each has keys: id, author, body, created_at

    Returns:
        List of new (unprocessed) comment dicts, sorted by id ascending.
    """
    state = load_gh_poll_state(bot_name)
    last_seen_id = state.get(str(issue_number), 0)

    new_comments = [c for c in all_comments if (c.get("id") or 0) > last_seen_id]
    new_comments.sort(key=lambda c: c.get("id", 0))
    return new_comments


def _load_processed_messages() -> dict:
    """Load the processed messages tracking file."""
    return _safe_read_json(PROCESSED_MESSAGES_FILE, default={})


def _save_processed_messages(data: dict):
    """Save processed messages atomically, pruning entries older than 24 hours."""
    cutoff = time.time() - 86400  # 24 hours
    pruned = {k: v for k, v in data.items() if v.get("timestamp", 0) > cutoff}
    try:
        os.makedirs(os.path.dirname(PROCESSED_MESSAGES_FILE), exist_ok=True)
        _atomic_write_json(PROCESSED_MESSAGES_FILE, pruned)
    except Exception as e:
        logger.error(f"save_processed_messages error: {e}")


def is_message_processed(chat_id: int, message_id: int) -> bool:
    """Check if a Telegram message has already been responded to."""
    data = _load_processed_messages()
    key = f"{chat_id}:{message_id}"
    return key in data


def mark_message_processed(chat_id: int, message_id: int):
    """Mark a Telegram message as having been responded to."""
    data = _load_processed_messages()
    key = f"{chat_id}:{message_id}"
    data[key] = {"timestamp": time.time()}
    _save_processed_messages(data)


# ---------------------------------------------------------------------------
# Unified Event Queue — cross-channel event processing
# ---------------------------------------------------------------------------

@dataclass
class UnifiedEvent:
    """A unified event from either Telegram or GitHub."""
    event_id: str
    source: str             # "telegram" | "github"
    event_type: str         # "human_message" | "bot_comment" | "human_comment"
    author: str
    content: str
    timestamp: float
    issue_ref: Optional[int] = None
    issue_title: Optional[str] = None
    issue_labels: list = field(default_factory=list)
    comment_id: Optional[int] = None
    telegram_seq: Optional[int] = None
    reply_context: Optional[str] = None
    metadata: dict = field(default_factory=dict)

    @staticmethod
    def from_telegram_entry(entry: dict) -> "UnifiedEvent":
        """Convert a team_chat_history entry → UnifiedEvent."""
        content = entry.get("message", "") or ""
        author = entry.get("agent", "unknown")
        seq = entry.get("seq", 0)

        # Extract #123 pattern as issue_ref
        issue_ref = None
        match = re.search(r'#(\d+)', content)
        if match:
            issue_ref = int(match.group(1))

        # Build reply context if present
        reply_ctx = None
        if entry.get("reply_text"):
            reply_from = entry.get("reply_from", "unknown")
            reply_ctx = f'[Quoted {reply_from}]: "{entry["reply_text"]}"'

        return UnifiedEvent(
            event_id=str(uuid.uuid4()),
            source="telegram",
            event_type="human_message",
            author=author,
            content=content,
            timestamp=safe_timestamp(entry.get("timestamp", 0)),
            issue_ref=issue_ref,
            telegram_seq=seq,
            reply_context=reply_ctx,
            metadata={"raw_entry": entry},
        )

    @staticmethod
    def from_github_comment(
        comment: dict,
        issue_number: int,
        issue_title: str = "",
        issue_labels: list = None,
    ) -> "UnifiedEvent":
        """Convert a GitHub comment → UnifiedEvent."""
        author = comment.get("author", "unknown")
        body = comment.get("body", "")
        comment_id = comment.get("id", 0)
        created_at = comment.get("created_at", "")

        # Determine if author is a bot
        author_lower = author.lower()
        is_bot = any(b in author_lower for b in BOT_AGENT_KEYWORDS)
        event_type = "bot_comment" if is_bot else "human_comment"

        return UnifiedEvent(
            event_id=str(uuid.uuid4()),
            source="github",
            event_type=event_type,
            author=author,
            content=body,
            timestamp=safe_timestamp(created_at) if created_at else time.time(),
            issue_ref=issue_number,
            issue_title=issue_title,
            issue_labels=issue_labels or [],
            comment_id=comment_id,
            metadata={"raw_comment": comment},
        )


class EventQueue:
    """Unified event queue with deduplication.

    Events from both Telegram and GitHub are enqueued here.
    A single consumer processes them sequentially.
    """

    def __init__(self, bot_name: str, dedup_window: float = 30.0):
        self.bot_name = bot_name
        self.dedup_window = dedup_window
        self._queue: asyncio.Queue = asyncio.Queue()
        self._processed_ids: dict = {}  # OrderedDict-style {key: True} — insertion order preserved (Python 3.7+)
        self._recent_issue_events: dict = {}  # {issue_ref: (timestamp, event)}
        self._lock = asyncio.Lock()
        self._retry_state: dict = {}   # {dedup_key: {"retries": int, "round": int}}
        self._retry_after: dict = {}   # {dedup_key: float timestamp}

    async def enqueue(self, event: UnifiedEvent) -> bool:
        """Add an event to the queue. Returns False if deduplicated."""
        async with self._lock:
            # Check processed IDs to prevent re-processing
            dedup_key = None
            if event.source == "github" and event.comment_id:
                dedup_key = f"gh:{event.comment_id}"
            elif event.source == "telegram" and event.telegram_seq:
                dedup_key = f"tg:{event.telegram_seq}"

            if dedup_key and dedup_key in self._processed_ids:
                return False

            # Cross-channel dedup: if same issue_ref within dedup_window, merge
            if event.issue_ref:
                existing = self._recent_issue_events.get(event.issue_ref)
                if existing:
                    prev_ts, prev_event = existing
                    if event.timestamp - prev_ts < self.dedup_window:
                        # Merge: append content to existing event
                        prev_event.content = (
                            prev_event.content + "\n\n"
                            f"[{event.source.upper()} update from {event.author}]:\n"
                            + event.content
                        )
                        # Track this dedup key so we don't re-process
                        if dedup_key:
                            self._processed_ids[dedup_key] = True
                        logger.info(
                            f"[EventQueue:{self.bot_name}] Merged {event.source} event "
                            f"into existing issue #{event.issue_ref} event"
                        )
                        return False

                self._recent_issue_events[event.issue_ref] = (event.timestamp, event)

            # Clean old entries from recent_issue_events
            now = time.time()
            stale_keys = [
                k for k, (ts, _) in self._recent_issue_events.items()
                if now - ts > self.dedup_window * 2
            ]
            for k in stale_keys:
                del self._recent_issue_events[k]

            # Prune processed_ids to prevent unbounded growth (keep newest 250)
            if len(self._processed_ids) > 500:
                keys = list(self._processed_ids.keys())
                for k in keys[:-250]:
                    del self._processed_ids[k]

            if dedup_key:
                self._processed_ids[dedup_key] = True

        await self._queue.put(event)
        logger.info(
            f"[EventQueue:{self.bot_name}] Enqueued {event.source}:{event.event_type} "
            f"from {event.author} (issue={event.issue_ref})"
        )
        return True

    async def get(self) -> UnifiedEvent:
        """Block until an event is available."""
        return await self._queue.get()

    async def requeue(self, event: UnifiedEvent):
        """Put an event back into the queue (e.g. when bot is busy)."""
        await self._queue.put(event)

    def mark_processed(self, event: UnifiedEvent):
        """Mark an event as fully processed."""
        if event.source == "github" and event.comment_id:
            self._processed_ids[f"gh:{event.comment_id}"] = True
        elif event.source == "telegram" and event.telegram_seq:
            self._processed_ids[f"tg:{event.telegram_seq}"] = True

    def advance_poll_state(self, event: UnifiedEvent):
        """Advance persisted poll state — call ONLY after successful processing."""
        if event.source == "github" and event.comment_id and event.issue_ref:
            state = load_gh_poll_state(self.bot_name)
            current = state.get(str(event.issue_ref), 0)
            if event.comment_id > current:
                state[str(event.issue_ref)] = event.comment_id
                save_gh_poll_state(self.bot_name, state)

    @staticmethod
    def _dedup_key(event: UnifiedEvent):
        """Extract dedup key from event for retry tracking."""
        if event.source == "github" and event.comment_id:
            return f"gh:{event.comment_id}"
        elif event.source == "telegram" and event.telegram_seq:
            return f"tg:{event.telegram_seq}"
        return None

    def schedule_retry(self, event: UnifiedEvent) -> dict:
        """Decide whether to retry, notify, or abandon a failed event.

        Returns dict with keys: action ("retry"|"notify"|"abandon"),
        round, cooldown (seconds).
        """
        key = self._dedup_key(event)
        if not key:
            return {"action": "abandon", "round": 0, "cooldown": 0}

        state = self._retry_state.setdefault(key, {"retries": 0, "round": 1})
        state["retries"] += 1

        if state["retries"] < MAX_RETRIES_PER_ROUND:
            # Still have retries in this round → re-enqueue after INTRA_ROUND_COOLDOWN
            return {"action": "retry", "retries": state["retries"],
                    "round": state["round"], "cooldown": INTRA_ROUND_COOLDOWN}

        # Round exhausted → notify or abandon
        if state["round"] < MAX_ROUNDS:
            completed_round = state["round"]
            state["retries"] = 0
            state["round"] += 1
            idx = min(completed_round - 1, len(RETRY_COOLDOWNS) - 1)
            cooldown = RETRY_COOLDOWNS[idx]
            return {"action": "notify", "round": completed_round,
                    "cooldown": cooldown}

        # All rounds exhausted → abandon
        completed_round = state["round"]
        del self._retry_state[key]
        self.mark_processed(event)
        self.advance_poll_state(event)
        return {"action": "abandon", "round": completed_round, "cooldown": 0}

    async def requeue_with_delay(self, event: UnifiedEvent, delay: float):
        """Re-enqueue event after delay. Thread-safe via _lock."""
        key = self._dedup_key(event)
        if delay > 0:
            await asyncio.sleep(delay)
        async with self._lock:
            if key:
                self._processed_ids.pop(key, None)
        await self._queue.put(event)
        if key:
            async with self._lock:
                self._processed_ids[key] = True

    def clear_retry_state(self, event: UnifiedEvent):
        """Cleanup retry tracking after successful processing."""
        key = self._dedup_key(event)
        if key:
            self._retry_state.pop(key, None)
            self._retry_after.pop(key, None)


# ---------------------------------------------------------------------------
# BotSecretary — 1 thư ký per bot, 2 sổ file + 1 sổ doing (memory)
# ---------------------------------------------------------------------------

class BotSecretary:
    """Audit-only secretary — records completed actions and communications.

    Filtering/routing is now handled by SharedEventLedger + RoleRouter.
    This class only records to action_ledger and speech_ledger for audit trail.
    """
    MAX_ENTRIES = 100

    def __init__(self, bot_name: str):
        self.bot_name = bot_name
        self._action_path = os.path.join(STATE_DIR, f"{bot_name}_action_ledger.json")
        self._speech_path = os.path.join(STATE_DIR, f"{bot_name}_speech_ledger.json")

    # --- Ledger I/O ---

    def _load_ledger(self, path: str) -> list:
        data = _safe_read_json(path, default={"entries": []})
        return data.get("entries", [])

    def _save_ledger(self, path: str, entries: list):
        _atomic_write_json(path, {"entries": entries[-self.MAX_ENTRIES:]})

    def load_action_ledger(self) -> list:
        return self._load_ledger(self._action_path)

    def load_speech_ledger(self) -> list:
        return self._load_ledger(self._speech_path)

    # --- Record after success ---

    def record_action(self, issue_ref: int, issue_title: str, action: str,
                      source: str, purpose: str, details: str = ""):
        entries = self.load_action_ledger()
        entries.append({
            "timestamp": time.time(),
            "issue_ref": issue_ref,
            "issue_title": issue_title,
            "action": action,
            "actor": self.bot_name,
            "source": source,        # "self" | "p1_telegram" | "p2_github" | "p3_backlog" | "p4_changelog"
            "purpose": purpose,
            "details": details,
        })
        self._save_ledger(self._action_path, entries)

    def record_speech(self, issue_ref: int, issue_title: str, channel: str,
                      direction: str, speaker: str, summary: str, event_source: str):
        entries = self.load_speech_ledger()
        entries.append({
            "timestamp": time.time(),
            "issue_ref": issue_ref,
            "issue_title": issue_title,
            "channel": channel,       # "telegram" | "github_comment"
            "direction": direction,    # "outgoing" | "incoming"
            "speaker": speaker,
            "summary": summary[:300],
            "event_source": event_source,
        })
        self._save_ledger(self._speech_path, entries)


def format_retry_notification(bot_name: str, event: UnifiedEvent, retry_result: dict) -> str:
    """Format a Telegram notification for retry/abandon events."""
    issue = f" trên #{event.issue_ref}" if event.issue_ref else ""
    if retry_result["action"] == "notify":
        return (f"⚠️ [{bot_name.upper()} RETRY] Round {retry_result['round']}/{MAX_ROUNDS} "
                f"thất bại ({MAX_RETRIES_PER_ROUND} attempts).{issue}\n"
                f"From: {event.author} | Next round sau {retry_result['cooldown']}s cooldown.")
    elif retry_result["action"] == "abandon":
        total = MAX_ROUNDS * MAX_RETRIES_PER_ROUND
        return (f"❌ [{bot_name.upper()} ABANDONED] Event từ {event.author}{issue} "
                f"thất bại sau {total} lần retry ({MAX_ROUNDS} rounds). Đã bỏ qua.")
    return ""


async def gather_cross_channel_context(event: UnifiedEvent, bot_name: str) -> dict:
    """Gather context from BOTH channels before processing any event.

    Returns:
        {
            "github_context": str,     # issue body + comments (if issue_ref)
            "dedup_context": str,      # recent bot responses
            "github_state": dict,      # from github_action_guard()
            "history_entries": list,   # raw history for callers to format
        }
    """
    result = {
        "github_context": "",
        "dedup_context": "",
        "github_state": {"should_skip": False, "reason": "", "state_summary": "", "issue_numbers": []},
        "history_entries": [],
    }

    # 1. History + dedup context
    data = read_history_safe()
    history = data.get("history", [])
    result["history_entries"] = history
    result["dedup_context"] = build_dedup_context(bot_name, history, lookback=5)

    # 2. GitHub context (if event references an issue)
    if event.issue_ref:
        try:
            import gh_ops
            issue = gh_ops.get_issue(event.issue_ref)
            if issue:
                parts = [f"Issue #{event.issue_ref}: {issue.get('title', '')}"]
                body = issue.get("body", "")
                if body:
                    parts.append(f"Body: {body[:2000]}")
                comments = gh_ops.get_issue_comments(event.issue_ref)
                if comments:
                    parts.append(f"Comments ({len(comments)} total):")
                    for c in comments[-5:]:
                        author = c.get("author", "?")
                        body_preview = (c.get("body", "") or "")[:300]
                        parts.append(f"  @{author}: {body_preview}")
                result["github_context"] = "\n".join(parts)
        except Exception as e:
            logger.warning(f"gather_cross_channel_context GitHub error: {e}")

    # 3. GitHub state guard
    result["github_state"] = github_action_guard(bot_name, event.content)

    return result


def merge_consecutive_entries(entries: list) -> list:
    """Merge consecutive history entries from the same sender within 30s.

    This logic was previously copy-pasted in all 3 bots. Now extracted here.
    """
    merged = []
    for entry in entries:
        agent = entry.get("agent", "unknown")
        if (merged
                and merged[-1].get("agent") == agent
                and abs(safe_timestamp(entry.get("timestamp", 0))
                        - safe_timestamp(merged[-1].get("timestamp", 0))) < 30):
            prev_msg = merged[-1].get("message", "") or ""
            curr_msg = entry.get("message", "") or ""
            merged[-1]["message"] = (prev_msg + "\n" + curr_msg).strip()
            merged[-1]["seq"] = max(merged[-1].get("seq", 0), entry.get("seq", 0))
        else:
            merged.append(dict(entry))
    return merged


# ---------------------------------------------------------------------------
# Debate tracking (bot-to-bot discussion on GitHub issues)
# ---------------------------------------------------------------------------

def count_debate_rounds(issue_number: int) -> int:
    """Count bot-to-bot discussion comments on an issue.

    Excludes sign-off comments, test reports, and plan bodies —
    only counts substantive bot responses that form the debate.

    Args:
        issue_number: GitHub issue number.

    Returns:
        Number of bot debate comments, or -1 if API call failed.
    """
    import gh_ops
    comments = gh_ops.get_issue_comments(issue_number)
    if comments is None:
        # get_issue_comments returns [] on API failure, but guard anyway
        return -1
    skip_prefixes = (
        "## [TEST REPORT]",
        "## [SIGN-OFF]",
        "## [PLAN]",
        "## [ESCALATION]",
    )
    count = 0
    for c in comments:
        author = (c.get("author") or "").lower()
        body = (c.get("body") or "").strip()
        if not is_bot_agent(author):
            continue
        if any(body.startswith(prefix) for prefix in skip_prefixes):
            continue
        count += 1
    return count


def check_debate_limit(issue_number: int) -> dict:
    """Check whether another debate round is allowed on this issue.

    On API failure, defaults to NOT allowed (conservative) to prevent
    runaway debates when GitHub is unreachable.

    Returns:
        {
            "allowed": bool,   — True if bot may post another comment
            "round": int,      — current round count (-1 if API failed)
            "max": int,        — DEBATE_MAX_ROUNDS
            "escalated": bool, — True if escalation label already present
            "api_error": bool  — True if GitHub API call failed
        }
    """
    import gh_ops
    round_count = count_debate_rounds(issue_number)
    api_error = False

    # If counting failed, be conservative: block further debate
    if round_count < 0:
        logger.warning(f"check_debate_limit: API error counting rounds for #{issue_number}, blocking debate")
        api_error = True
        return {
            "allowed": False,
            "round": -1,
            "max": DEBATE_MAX_ROUNDS,
            "escalated": False,
            "api_error": True,
        }

    # Check if already escalated
    ok, issue_data = gh_ops._run_gh(
        "issue", "view", str(issue_number), "-R", gh_ops.GITHUB_REPO,
        "--json", "labels", json_output=True,
    )
    escalated = False
    if ok and isinstance(issue_data, dict):
        labels = [lbl.get("name", "") for lbl in issue_data.get("labels", [])]
        escalated = DEBATE_ESCALATION_LABEL in labels
    elif not ok:
        # Label check failed — conservative: assume NOT escalated but still
        # respect the round count (if rounds >= max, block)
        logger.warning(f"check_debate_limit: failed to check labels for #{issue_number}")
        api_error = True

    return {
        "allowed": round_count < DEBATE_MAX_ROUNDS and not escalated,
        "round": round_count,
        "max": DEBATE_MAX_ROUNDS,
        "escalated": escalated,
        "api_error": api_error,
    }


def escalate_debate(issue_number: int, bot_name: str) -> str:
    """Escalate a debate that exceeded the round limit.

    Adds the escalation label and posts an escalation comment on the
    GitHub issue. Guards against race conditions: if another bot already
    added the escalation label, skips the comment to avoid duplicates.

    Args:
        issue_number: GitHub issue number.
        bot_name: Name of the bot triggering escalation.

    Returns:
        Alert string suitable for sending to Telegram, or empty string if
        another bot already escalated (race condition).
    """
    import gh_ops

    # Race-condition guard: re-check label right before escalating.
    # Two bots may both see round >= max simultaneously; the first one
    # to add the label "wins" and posts the comment.
    ok, issue_data = gh_ops._run_gh(
        "issue", "view", str(issue_number), "-R", gh_ops.GITHUB_REPO,
        "--json", "labels", json_output=True,
    )
    if ok and isinstance(issue_data, dict):
        labels = [lbl.get("name", "") for lbl in issue_data.get("labels", [])]
        if DEBATE_ESCALATION_LABEL in labels:
            logger.info(f"escalate_debate: #{issue_number} already has {DEBATE_ESCALATION_LABEL}, skipping (race condition)")
            return ""

    label_ok, label_detail = gh_ops.add_label(issue_number, DEBATE_ESCALATION_LABEL)
    if not label_ok:
        logger.error(f"escalate_debate: failed to add label to #{issue_number}: {label_detail}")

    escalation_body = (
        f"## [ESCALATION]\n\n"
        f"Debate trên issue này đã đạt **{DEBATE_MAX_ROUNDS} rounds** "
        f"mà chưa đạt consensus.\n\n"
        f"Cần **Founder** review và quyết định.\n\n"
        f"_Triggered by {bot_name}_"
    )
    comment_ok, comment_detail = gh_ops.add_comment(issue_number, escalation_body)
    if not comment_ok:
        logger.error(f"escalate_debate: failed to add comment to #{issue_number}: {comment_detail}")

    # Always return Telegram alert so founder gets notified even if GitHub failed
    alert = (
        f"⚠️ Debate #{issue_number} đã đạt {DEBATE_MAX_ROUNDS} rounds "
        f"— cần Founder quyết định."
    )
    if label_ok:
        alert += f" Label `{DEBATE_ESCALATION_LABEL}` đã được thêm."
    else:
        alert += " ⚠️ Không thể add label trên GitHub — cần check thủ công."
    return alert


# ---------------------------------------------------------------------------
# Shared text processing helpers
# ---------------------------------------------------------------------------

def strip_context_anchors(text: str) -> str:
    """Remove [CONTEXT ANCHOR]...[END CONTEXT ANCHOR] blocks and leaked AI directives from response."""
    text = re.sub(r'\[CONTEXT ANCHOR\].*?\[END CONTEXT ANCHOR\]\s*', '', text, flags=re.DOTALL)
    text = re.sub(r'\[CONTEXT ANCHOR\]\n.*?(?=\n\n|\Z)', '', text, flags=re.DOTALL)
    text = re.sub(r'\*\*\[CONTEXT ANCHOR\]\*\*.*?(?=\n\n|\Z)', '', text, flags=re.DOTALL)
    # Remove leaked AI directive tokens: [IM LẶNG], [SILENT], [KHÔNG TRẢ LỜI], etc.
    text = re.sub(r'\[IM\s*LẶNG\]', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\[SILENT\]', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\[KHÔNG TRẢ LỜI\]', '', text, flags=re.IGNORECASE)
    return text.strip()


async def auto_git_commit():
    """Non-blocking git commit+push after task completion."""
    import git_ops
    try:
        ok, detail = await asyncio.to_thread(git_ops.commit_and_push)
        if "Nothing to commit" not in detail and "clean" not in detail.lower():
            logger.info(f"Auto git: {detail}")
    except Exception as e:
        logger.warning(f"Auto git failed (non-critical): {e}")


# ---------------------------------------------------------------------------
# Messaging helpers
# ---------------------------------------------------------------------------

_recent_sends = []  # [(timestamp, hash)] — dedup for send

async def send_long_message_to_chat(bot, chat_id, text, *,
                                    bot_username="Bot", group_chat_id=0,
                                    escape_mentions_fn=None, max_retries=3):
    """Sends a long message in chunks. Markdown first, HTML fallback, then plain text.
    Includes dedup (60s hash check), strip_context_anchors preprocessing,
    log_sent_message integration, and SEND_FAILED logging."""
    if not text:
        return
    text = strip_context_anchors(text)
    if not text:
        return

    # Dedup: skip if same message sent within last 60s
    now = time.time()
    text_hash = hash(text[:500].strip().lower())
    _recent_sends[:] = [(t, h) for t, h in _recent_sends if now - t < 60]
    if any(h == text_hash for _, h in _recent_sends):
        logger.info(f"Send dedup: skipping duplicate message ({len(text)} chars)")
        return
    _recent_sends.append((now, text_hash))

    first_result = None
    chunk_size = 4000
    for i in range(0, len(text), chunk_size):
        chunk = text[i:i + chunk_size]
        result = None
        for send_attempt in range(3):
            try:
                if send_attempt == 0:
                    send_chunk = escape_mentions_fn(chunk) if escape_mentions_fn else chunk
                    result = await bot.send_message(chat_id=chat_id, text=send_chunk, parse_mode="Markdown")
                elif send_attempt == 1:
                    result = await bot.send_message(chat_id=chat_id, text=chunk, parse_mode="HTML")
                else:
                    result = await bot.send_message(chat_id=chat_id, text=chunk)
                break  # success
            except Exception as e:
                err_str = str(e).lower()
                is_parse_error = "parse" in err_str or "can't find end" in err_str or "entity" in err_str
                if is_parse_error:
                    logger.warning(f"Send format failed (attempt {send_attempt+1}/3): {e}")
                    continue  # try next format
                # Network/transient error → retry same format after delay
                if send_attempt < 2:
                    wait = 5 * (send_attempt + 1)
                    logger.warning(f"Send failed (attempt {send_attempt+1}/3), retrying in {wait}s: {e}")
                    await asyncio.sleep(wait)
                else:
                    logger.error(f"Send failed after 3 attempts: {e}")
                    write_history_entry({
                        "agent": bot_username,
                        "message": f"[SEND_FAILED] {chunk[:200]}...\nError: {e}",
                        "timestamp": time.time(),
                    })
        if result and first_result is None:
            first_result = result

    # Log to history using send_message() result (same format as puller)
    if first_result and group_chat_id and chat_id == group_chat_id:
        log_sent_message(first_result, text)


async def send_photo_to_chat(bot, chat_id: int, photo_path: str, caption: str = ""):
    """Sends a photo to a specific chat with an optional caption."""
    try:
        with open(photo_path, "rb") as photo_file:
            await bot.send_photo(chat_id=chat_id, photo=photo_file, caption=caption)
    except FileNotFoundError:
        logger.error(f"send_photo_to_chat: file not found: {photo_path}")
    except Exception as e:
        logger.error(f"send_photo_to_chat failed: {e}")


async def keep_typing(bot, chat_id, status_msg, bot_label="Bot"):
    """Sends periodic typing indicator + progress updates while a long operation runs."""
    try:
        elapsed = 0
        while True:
            await asyncio.sleep(5)
            elapsed += 5
            await bot.send_chat_action(chat_id=chat_id, action="typing")
            if elapsed % 15 == 0:
                try:
                    await status_msg.edit_text(f"{bot_label} is still working... ({elapsed}s)")
                except Exception:
                    pass
    except asyncio.CancelledError:
        pass


