#!/usr/bin/env python3
"""Claude Executor Bot — Forwards Telegram messages to Claude Code CLI."""

import asyncio
import fcntl
import json
import logging
import os
import signal
import time
import uuid
from typing import Optional

from telegram import Bot

import bot_commons
import router
from bot_commons import (
    get_current_max_seq,
    read_history_safe,
    safe_timestamp,
)
from project_config import (
    CLAUDE_BOT_TOKEN as BOT_TOKEN,
)
from project_config import (
    CLAUDE_CHAT_SESSION_FILE as CHAT_SESSION_FILE,
)
from project_config import (
    CLAUDE_LESSONS_FILE,
    CLAUDE_USERNAME,
    FOUNDER_NAME,
    GEMINI_USERNAME,
    PAUSE_FILE,
    PROJECT_DIR,
    PROJECT_NAME,
    TEAM_HISTORY_FILE,
    TELEGRAM_GROUP_ID,
)
from project_config import (
    CLAUDE_SESSION_FILE as SESSION_FILE,
)
from project_config import (
    CLAUDE_STATUS_FILE as STATUS_FILE,
)

MAX_TURNS = int(os.getenv("MAX_TURNS", "100"))
ALLOWED_TOOLS = os.getenv("ALLOWED_TOOLS", "")
CURRENT_MODEL = os.getenv("MODEL", "sonnet")

# Chat worker constants
CHAT_MAX_TURNS = 5
CHAT_ALLOWED_TOOLS = "Read,Grep,Glob,LS,WebSearch,WebFetch"
CHAT_INACTIVITY_TIMEOUT = 120   # 2 minutes (vs 10 minutes heavy)
CHAT_WATCHDOG_TIMEOUT = 300     # 5 minutes (vs 90 minutes heavy)

# Track active Claude CLI subprocesses for watchdog cleanup
_active_claude_proc = None
_active_chat_proc = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [CLAUDE] [%(levelname)s] %(message)s"
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Per-chat session state
# (Memory is now backed by file so it survives restarts)
processing = set()  # type: Set[int]
shutting_down = False

# --- Authentication & State Management ---

def _set_status(state: str):
    bot_commons.set_status(STATUS_FILE, state)

def _load_session(chat_id: int) -> Optional[str]:
    """Load the last known session_id from disk."""
    if not os.path.exists(SESSION_FILE):
        return None
    try:
        with open(SESSION_FILE, "r") as f:
            data = json.load(f)
            return data.get(str(chat_id))
    except Exception as e:
        logger.error(f"Error loading session file: {e}")
        return None

def _save_session(chat_id: int, session_id: str):
    """Save the new session_id to disk for crash persistence."""
    if not session_id:
        # Clear the session
        data = {}
        if os.path.exists(SESSION_FILE):
            try:
                with open(SESSION_FILE, "r") as f:
                    data = json.load(f)
            except Exception as e:
                logger.debug(f"Could not read session file: {e}")
        data.pop(str(chat_id), None)
        try:
            os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
            with open(SESSION_FILE, "w") as f:
                json.dump(data, f)
        except Exception as e:
            logger.error(f"Error clearing session file: {e}")
        return

    data = {}
    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r") as f:
                data = json.load(f)
        except Exception as e:
            logger.debug(f"Could not read session file: {e}")

    data[str(chat_id)] = session_id
    try:
        os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
        with open(SESSION_FILE, "w") as f:
            json.dump(data, f)
    except Exception as e:
        logger.error(f"Error saving session file: {e}")

def _load_chat_session(chat_id: int) -> Optional[str]:
    """Load the last known chat worker session_id from disk."""
    if not os.path.exists(CHAT_SESSION_FILE):
        return None
    try:
        with open(CHAT_SESSION_FILE, "r") as f:
            data = json.load(f)
            return data.get(str(chat_id))
    except Exception as e:
        logger.error(f"Error loading chat session file: {e}")
        return None

def _save_chat_session(chat_id: int, session_id: str):
    """Save the chat worker session_id to disk."""
    if not session_id:
        data = {}
        if os.path.exists(CHAT_SESSION_FILE):
            try:
                with open(CHAT_SESSION_FILE, "r") as f:
                    data = json.load(f)
            except Exception:
                pass
        data.pop(str(chat_id), None)
        try:
            os.makedirs(os.path.dirname(CHAT_SESSION_FILE), exist_ok=True)
            with open(CHAT_SESSION_FILE, "w") as f:
                json.dump(data, f)
        except Exception as e:
            logger.error(f"Error clearing chat session file: {e}")
        return

    data = {}
    if os.path.exists(CHAT_SESSION_FILE):
        try:
            with open(CHAT_SESSION_FILE, "r") as f:
                data = json.load(f)
        except Exception:
            pass

    data[str(chat_id)] = session_id
    try:
        os.makedirs(os.path.dirname(CHAT_SESSION_FILE), exist_ok=True)
        with open(CHAT_SESSION_FILE, "w") as f:
            json.dump(data, f)
    except Exception as e:
        logger.error(f"Error saving chat session file: {e}")

def _load_rules(include_process: bool = False) -> str:
    """Load Claude's behavioral rules (tiered: core per-request, process on-demand)."""
    return bot_commons.load_rules("claude", include_process=include_process)


# --- Command handlers removed: bots no longer poll Telegram. ---
# Messages arrive via puller_service.py → team_chat_history.json → watcher.



# --- handle_message removed: all messages now arrive via file watcher. ---



async def _run_claude(chat_id, message, _retry=False):
    cmd = [
        "claude",
        "-p", message,
        "--output-format", "stream-json",
        "--verbose",
        "--max-turns", str(MAX_TURNS),
        "--model", CURRENT_MODEL,
    ]
    session_id = _load_session(chat_id)
    if session_id:
        cmd.extend(["--resume", session_id])
    if ALLOWED_TOOLS:
        cmd.extend(["--allowedTools", ALLOWED_TOOLS])

    logger.info(f"Running Claude CLI (retry={_retry}): {message[:50]}")

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)

    global _active_claude_proc
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=PROJECT_DIR,
        env=env,
    )
    _active_claude_proc = proc

    # Record child PID in thinking lock so restart detection works
    bot_commons.update_thinking_lock_child("claude", proc.pid)

    shared_state = {"session_id": _load_session(chat_id), "final_message": "", "status": "success", "assistant_fragments": []}

    # Inactivity detection: kill proc if no output for 5 minutes
    INACTIVITY_TIMEOUT = 600  # 10 minutes

    async def _read_stream(stream):
        line_buf = bytearray()
        while True:
            try:
                chunk = await asyncio.wait_for(stream.read(512), timeout=INACTIVITY_TIMEOUT)
            except asyncio.TimeoutError:
                logger.error(f"INACTIVITY: No output from Claude CLI for {INACTIVITY_TIMEOUT}s — killing subprocess (pid={proc.pid})")
                proc.kill()
                break
            if not chunk:
                break

            _set_status("thinking")
            line_buf.extend(chunk)

            # Process lines
            while b'\n' in line_buf:
                line_end = line_buf.index(b'\n')
                line = line_buf[:line_end].decode('utf-8', errors='replace').strip()
                line_buf = line_buf[line_end+1:]

                if not line: continue
                try:
                    obj = json.loads(line)
                    # Capture session_id as soon as it appears
                    sid = obj.get("session_id")
                    if sid and sid != shared_state["session_id"]:
                        shared_state["session_id"] = sid
                        _save_session(chat_id, sid)
                        logger.info(f"Captured and saved session_id: {sid}")

                    if obj.get("type") == "result":
                        shared_state["final_message"] = obj.get("result", "")
                        shared_state["status"] = "success"
                    elif obj.get("type") == "error":
                        shared_state["final_message"] = obj.get("result", "")
                        shared_state["status"] = "error"
                        if obj.get("subtype") == "error_max_turns":
                            shared_state["status"] = "max_turns"
                    elif obj.get("type") == "assistant" and obj.get("message", {}).get("content"):
                        # Collect assistant text fragments as fallback
                        for block in obj["message"]["content"]:
                            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                                shared_state["assistant_fragments"].append(block["text"])
                except Exception as e:
                    logger.debug(f"Stream parse error: {e}")

        # After the while loop, process remaining buffer (final line may lack trailing newline)
        if line_buf:
            line = line_buf.decode('utf-8', errors='replace').strip()
            if line:
                try:
                    obj = json.loads(line)
                    sid = obj.get("session_id")
                    if sid and sid != shared_state["session_id"]:
                        shared_state["session_id"] = sid
                        _save_session(chat_id, sid)
                        logger.info(f"Captured and saved session_id: {sid}")
                    if obj.get("type") == "result":
                        shared_state["final_message"] = obj.get("result", "")
                        shared_state["status"] = "success"
                    elif obj.get("type") == "error":
                        shared_state["final_message"] = obj.get("result", "")
                        shared_state["status"] = "error"
                        if obj.get("subtype") == "error_max_turns":
                            shared_state["status"] = "max_turns"
                except Exception as e:
                    logger.debug(f"Final buffer parse error: {e}")


    async def _keep_alive():
        while proc.returncode is None:
            _set_status("thinking")
            await asyncio.sleep(60)

    keep_alive_task = asyncio.create_task(_keep_alive())

    try:
        # No total timeout here — INTERCOM_WATCHDOG_TIMEOUT handles it
        await _read_stream(proc.stdout)
    finally:
        keep_alive_task.cancel()

    await proc.wait()
    _active_claude_proc = None

    if not shared_state["final_message"]:
        # Fallback 1: Use collected assistant text fragments
        if shared_state["assistant_fragments"]:
            fallback_text = "\n".join(shared_state["assistant_fragments"])
            logger.info(f"No result object, using {len(shared_state['assistant_fragments'])} assistant fragments as fallback")
            return {"status": shared_state["status"], "message": fallback_text, "session_id": shared_state["session_id"]}

        # Fallback 2: Read stderr for diagnostic info
        stderr_data = b""
        try:
            stderr_data = await asyncio.wait_for(proc.stderr.read(), timeout=5)
        except Exception:
            pass
        stderr_text = stderr_data.decode("utf-8", errors="replace").strip() if stderr_data else ""
        if stderr_text:
            logger.warning(f"Claude empty result, stderr: {stderr_text[:500]}")

        # Fallback 3: Auto-retry once with fresh session (session may be corrupt/expired)
        if not _retry and session_id:
            logger.info(f"Empty response with session {session_id[:12]}..., clearing session and retrying")
            _save_session(chat_id, "")  # Clear corrupt session
            return await _run_claude(chat_id, message, _retry=True)

        # Final fallback: report with diagnostic context
        error_msg = "Claude xử lý xong nhưng không trả về kết quả."
        if stderr_text:
            if "session" in stderr_text.lower() or "context" in stderr_text.lower():
                error_msg += " (Session có thể đã hết context — sẽ tự động tạo session mới)"
                # Clear saved session so next run starts fresh
                _save_session(chat_id, "")
            else:
                # Extract useful error hints from stderr
                for line in stderr_text.split("\n"):
                    low = line.lower()
                    if any(kw in low for kw in ["error", "fail", "crash", "token", "limit", "expired", "auth"]):
                        error_msg += f" ({line.strip()[:200]})"
                        break
        error_msg += " Vui lòng thử lại."
        return {"status": "error", "message": error_msg, "session_id": shared_state["session_id"]}


    return {"status": shared_state["status"], "message": shared_state["final_message"], "session_id": shared_state["session_id"]}




async def _run_claude_chat(chat_id, message, _retry=False):
    """Lightweight Claude CLI runner for chat/Q&A — read-only tools, short timeouts."""
    cmd = [
        "claude",
        "-p", message,
        "--output-format", "stream-json",
        "--verbose",
        "--max-turns", str(CHAT_MAX_TURNS),
        "--model", CURRENT_MODEL,
        "--allowedTools", CHAT_ALLOWED_TOOLS,
    ]
    session_id = _load_chat_session(chat_id)
    if session_id:
        cmd.extend(["--resume", session_id])

    logger.info(f"Running Claude Chat CLI (retry={_retry}): {message[:50]}")

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)

    global _active_chat_proc
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=PROJECT_DIR,
        env=env,
    )
    _active_chat_proc = proc

    bot_commons.update_thinking_lock_child("claude_chat", proc.pid)

    shared_state = {"session_id": _load_chat_session(chat_id), "final_message": "", "status": "success", "assistant_fragments": []}

    async def _read_stream(stream):
        line_buf = bytearray()
        while True:
            try:
                chunk = await asyncio.wait_for(stream.read(512), timeout=CHAT_INACTIVITY_TIMEOUT)
            except asyncio.TimeoutError:
                logger.error(f"CHAT INACTIVITY: No output for {CHAT_INACTIVITY_TIMEOUT}s — killing subprocess (pid={proc.pid})")
                proc.kill()
                break
            if not chunk:
                break

            _set_status("thinking")
            line_buf.extend(chunk)

            while b'\n' in line_buf:
                line_end = line_buf.index(b'\n')
                line = line_buf[:line_end].decode('utf-8', errors='replace').strip()
                line_buf = line_buf[line_end+1:]

                if not line: continue
                try:
                    obj = json.loads(line)
                    sid = obj.get("session_id")
                    if sid and sid != shared_state["session_id"]:
                        shared_state["session_id"] = sid
                        _save_chat_session(chat_id, sid)
                        logger.info(f"Chat: captured session_id: {sid}")

                    if obj.get("type") == "result":
                        shared_state["final_message"] = obj.get("result", "")
                        shared_state["status"] = "success"
                    elif obj.get("type") == "error":
                        shared_state["final_message"] = obj.get("result", "")
                        shared_state["status"] = "error"
                    elif obj.get("type") == "assistant" and obj.get("message", {}).get("content"):
                        for block in obj["message"]["content"]:
                            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                                shared_state["assistant_fragments"].append(block["text"])
                except Exception as e:
                    logger.debug(f"Chat stream parse error: {e}")

        if line_buf:
            line = line_buf.decode('utf-8', errors='replace').strip()
            if line:
                try:
                    obj = json.loads(line)
                    sid = obj.get("session_id")
                    if sid and sid != shared_state["session_id"]:
                        shared_state["session_id"] = sid
                        _save_chat_session(chat_id, sid)
                    if obj.get("type") == "result":
                        shared_state["final_message"] = obj.get("result", "")
                        shared_state["status"] = "success"
                    elif obj.get("type") == "error":
                        shared_state["final_message"] = obj.get("result", "")
                        shared_state["status"] = "error"
                except Exception as e:
                    logger.debug(f"Chat final buffer parse error: {e}")

    async def _keep_alive():
        while proc.returncode is None:
            _set_status("thinking")
            await asyncio.sleep(60)

    keep_alive_task = asyncio.create_task(_keep_alive())

    try:
        await _read_stream(proc.stdout)
    finally:
        keep_alive_task.cancel()

    await proc.wait()
    _active_chat_proc = None

    if not shared_state["final_message"]:
        if shared_state["assistant_fragments"]:
            fallback_text = "\n".join(shared_state["assistant_fragments"])
            logger.info(f"Chat: no result object, using {len(shared_state['assistant_fragments'])} assistant fragments")
            return {"status": shared_state["status"], "message": fallback_text, "session_id": shared_state["session_id"]}

        stderr_data = b""
        try:
            stderr_data = await asyncio.wait_for(proc.stderr.read(), timeout=5)
        except Exception:
            pass
        stderr_text = stderr_data.decode("utf-8", errors="replace").strip() if stderr_data else ""
        if stderr_text:
            logger.warning(f"Chat empty result, stderr: {stderr_text[:500]}")

        if not _retry and session_id:
            logger.info("Chat: empty response with session, clearing and retrying")
            _save_chat_session(chat_id, "")
            return await _run_claude_chat(chat_id, message, _retry=True)

        return {"status": "error", "message": "Chat: không có kết quả. Vui lòng thử lại.", "session_id": shared_state["session_id"]}

    return {"status": shared_state["status"], "message": shared_state["final_message"], "session_id": shared_state["session_id"]}


# --- _log_team_chat removed: puller_service.py is the single writer to team_chat_history.json ---


def _format_history_entries(entries):
    return bot_commons.format_history_entries(entries)


async def _get_recent_history_context():
    """Build a text summary of recent team interactions with total character budget.
    GitHub Issues now hold task context — this is only for understanding the current chat."""
    def _read_locked():
        if not os.path.exists(TEAM_HISTORY_FILE):
            return {"history": []}
        try:
            with open(TEAM_HISTORY_FILE, "r") as f:
                try:
                    bot_commons._flock_with_timeout(f, fcntl.LOCK_SH, timeout=5.0)
                except TimeoutError:
                    logger.debug("History read: shared lock timeout, reading without lock")
                try:
                    return json.load(f)
                finally:
                    try:
                        fcntl.flock(f, fcntl.LOCK_UN)
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"History read error: {e}")
            return {"history": []}

    data = await asyncio.to_thread(_read_locked)
    return _format_history_entries(data.get("history", []))

def _escape_markdown_mentions(text):
    """Fix @mentions that Claude CLI may have backslash-escaped.
    e.g. @Gemini\\_x2vpn\\_bot -> @Gemini_x2vpn_bot so Telegram recognises the mention."""
    import re
    def _unescape_match(m):
        return m.group(0).replace("\\_", "_")
    return re.sub(r"@[\w\\]+", _unescape_match, text)



async def _send_long_message(bot, chat_id, text):
    """Wrapper around bot_commons.send_long_message_to_chat with Claude-specific params."""
    await bot_commons.send_long_message_to_chat(
        bot, chat_id, text,
        bot_username=CLAUDE_USERNAME, group_chat_id=TELEGRAM_GROUP_ID,
        escape_mentions_fn=_escape_markdown_mentions,
    )




# --- Intent Classification (Conversational Intelligence) ---

async def _ai_classify_intent(message: str, sender: str, dedup_context: str = "", gh_state_summary: str = "") -> str:
    """Use AI to classify whether Claude should act on this message.

    Returns:
        "execute"  — message assigns a task / asks Claude to DO something → run Claude CLI
        "respond"  — message asks Claude a question or needs a reply, but not heavy execution
        "silent"   — message only mentions Claude in passing, no action needed
    """
    if not message:
        return "silent"

    # Truncate to save tokens
    msg_trimmed = message[-3000:] if len(message) > 3000 else message

    dedup_section = f"\n{dedup_context}\n" if dedup_context else ""
    gh_state_section = f"\n{gh_state_summary}\n" if gh_state_summary else ""

    prompt = f"""Bạn là AI phân loại tin nhắn cho bot Claude trong team phát triển {PROJECT_NAME}.
Team gồm: Founder ({FOUNDER_NAME}), Gemini (PM/Architect), Claude (Lead Developer), GPT (Reviewer).
{gh_state_section}
{dedup_section}
Tin nhắn từ {sender}:
---
{msg_trimmed}
---

Phân loại tin nhắn này theo GÓC NHÌN CỦA CLAUDE (kiểm tra VERIFIED GITHUB STATE trước):

EXECUTE — Giao VIỆC MỚI (chưa xử lý): yêu cầu code, fix bug, deploy, tạo file, chạy test, bắt đầu task, tiếp tục task, implement feature. PHẢI có yêu cầu hành động RÕ RÀNG hướng về Claude. VÀ issue CHƯA closed/CHƯA in-review trên GitHub.
RESPOND — Hỏi Claude câu hỏi MỚI (chưa trả lời): hỏi ý kiến, hỏi tiến độ, yêu cầu giải thích, tranh luận kỹ thuật. PHẢI hỏi trực tiếp Claude.
SILENT — Claude trả lời sẽ tạo vòng lặp, spam, hoặc lặp lại nội dung đã nói. Cụ thể: không có hành động MỚI nào cần thực hiện mà Claude chưa làm.

⚠️ QUAN TRỌNG:
  - Phân biệt "nói VỀ Claude" vs "nói VỚI Claude"
  - Nếu có {CLAUDE_USERNAME} (tag trực tiếp) → gần như chắc chắn là EXECUTE hoặc RESPOND
  - Xem VERIFIED GITHUB STATE + recent responses trước khi phân loại

Chỉ trả lời DUY NHẤT một từ: EXECUTE hoặc RESPOND hoặc SILENT."""

    try:
        decision = await asyncio.to_thread(
            lambda: router._init_genai().generate_content(prompt).text.strip().upper()
        )
        if "EXECUTE" in decision:
            return "execute"
        elif "RESPOND" in decision:
            return "respond"
        else:
            return "silent"
    except Exception as e:
        logger.error(f"AI intent classification failed: {e}")
        # Fallback: if Claude is mentioned, default to respond (safer than silent)
        if "claude" in message.lower():
            return "respond"
        return "silent"


# --- Intercom Watcher State ---
_last_processed_seq = bot_commons.load_last_processed_seq("claude")
if _last_processed_seq == 0:  # First run — no persisted state
    _last_processed_seq = get_current_max_seq()
    bot_commons.save_last_processed_seq("claude", _last_processed_seq)
_last_processed_timestamp = 0.0  # Fallback for entries without seq field
_is_heavy_processing = False
_is_chat_processing = False
_recently_processed_issues = set()  # {"issue:purpose:bucket"} — issue-level dedup
_DEDUP_BUCKET_SECS = 300  # 5 min time bucket

async def _telegram_poll_producer(event_queue: bot_commons.EventQueue):
    """Producer: poll team_chat_history.json, enqueue relevant events."""
    global _last_processed_seq, _last_processed_timestamp

    if TELEGRAM_GROUP_ID == 0:
        return

    # Graceful restart: if flag exists, exit cleanly
    restart_flag = os.path.join(os.path.dirname(PAUSE_FILE), ".restart_claude")
    if os.path.exists(restart_flag):
        logger.info("Restart flag detected — exiting for graceful restart...")
        os.remove(restart_flag)
        os._exit(0)

    if shutting_down or os.path.exists(PAUSE_FILE):
        return

    if not os.path.exists(TEAM_HISTORY_FILE):
        return

    try:
        data = await asyncio.to_thread(read_history_safe)
        history = data.get("history", [])
        if not history:
            return

        new_entries = [e for e in history if e.get("seq", 0) > _last_processed_seq]
        if not new_entries:
            cutoff = _last_processed_timestamp if _last_processed_timestamp > 0 else time.time() - 120
            new_entries = [e for e in history if e.get("seq", 0) == 0 and safe_timestamp(e.get("timestamp", 0)) > cutoff]
            if not new_entries:
                return

        new_entries.sort(key=lambda e: e.get("seq", 0))
        merged_entries = bot_commons.merge_consecutive_entries(new_entries)

        for entry in merged_entries:
            entry_seq = entry.get("seq", 0)
            entry_ts = safe_timestamp(entry.get("timestamp", 0))
            _last_processed_seq = max(_last_processed_seq, entry_seq)
            _last_processed_timestamp = max(_last_processed_timestamp, entry_ts)

            agent = entry.get("agent", "unknown")

            msg_content = entry.get("message", "")
            if not msg_content or len(msg_content.strip()) < 3:
                continue

            # Skip bot messages unless they tag this bot directly
            if bot_commons.should_skip_telegram_message(agent, msg_content, CLAUDE_USERNAME):
                continue

            event = bot_commons.UnifiedEvent.from_telegram_entry(entry)
            await bot_commons.try_register_and_enqueue(event, "claude", event_queue)

        bot_commons.save_last_processed_seq("claude", _last_processed_seq)

    except Exception as e:
        logger.error(f"Telegram poll producer error: {e}", exc_info=True)


async def _intercom_execute(bot, agent, user, msg_content, status_msg, event=None, history_context=None, history_entries=None, intent="execute"):
    """Extracted intercom execution — called under watchdog timeout."""
    try:
                    if history_context is None:
                        history_context = await _get_recent_history_context()
                    # Tiered rules: full when executing tasks, core-only for Q&A
                    needs_process = (intent == "execute")
                    consciousness_rules = _load_rules(include_process=needs_process)

                    # Build context-aware label (metadata only — msg_content is in [USER_PROMPT])
                    gemini_raw = GEMINI_USERNAME.lstrip("@").lower()
                    if agent.lower() in [gemini_raw, "gemini"]:
                        task_label = "Gemini (Architect) responded"
                    else:
                        task_label = f"Task from {user}"

                    # Load lessons learned for context
                    lessons_context = ""
                    lessons_path = CLAUDE_LESSONS_FILE
                    if os.path.exists(lessons_path):
                        try:
                            with open(lessons_path, 'r') as lf:
                                lessons_context = f"\n\n[LESSONS LEARNED — Đọc để tránh lặp lại sai lầm]\n{lf.read()}\n[END LESSONS]\n"
                        except Exception as e:
                            logger.debug(f"Could not read lessons file: {e}")

                    contextual_message = (
                        f"{consciousness_rules}\n\n[TEAM ACTIVITY LOG]\n{history_context}\n[END LOG]\n\n"
                        f"{task_label}\n\n"
                        f"{lessons_context}"
                    )

                    # Safety: truncate contextual_message if too long
                    MAX_PROMPT_CHARS = 60000
                    if len(contextual_message) > MAX_PROMPT_CHARS:
                        logger.warning(f"Intercom contextual message too long ({len(contextual_message)} chars), truncating history")
                        if history_entries is not None:
                            history_context = _format_history_entries(history_entries)
                        else:
                            history_context = await _get_recent_history_context(max_total_chars=3000)
                        contextual_message = (
                            f"{consciousness_rules}\n\n[TEAM ACTIVITY LOG]\n{history_context}\n[END LOG]\n\n"
                            f"{task_label}"
                        )

                    _set_status("thinking")
                    total_response = ""
                    curr_session_id = _load_session(TELEGRAM_GROUP_ID)

                    for j in range(4):
                        _set_status("thinking")
                        prompt = f"{agent} says: {msg_content}"

                        # Retry wrapper for transient API errors
                        result_data = None
                        for retry_attempt in range(3):
                            result_data = await _run_claude(
                                TELEGRAM_GROUP_ID,
                                f"{contextual_message}\n\n[USER_PROMPT]\n{prompt}"
                            )
                            if isinstance(result_data, dict) and result_data.get("status") == "error":
                                err_msg = result_data.get("message", "").lower()
                                # Prompt too long → clear session and retry with fresh context
                                if "prompt is too long" in err_msg or "too long" in err_msg or "token" in err_msg:
                                    logger.warning(f"Prompt too long — clearing session and retrying (attempt {retry_attempt+1}/3)")
                                    _save_session(TELEGRAM_GROUP_ID, "")
                                    if retry_attempt < 2:
                                        continue
                                is_transient = any(kw in err_msg for kw in ["overloaded", "429", "rate limit", "temporarily", "try again", "capacity"])
                                if is_transient and retry_attempt < 2:
                                    wait = 15 * (retry_attempt + 1)
                                    logger.warning(f"Claude intercom transient error (attempt {retry_attempt+1}/3). Waiting {wait}s...")
                                    await asyncio.sleep(wait)
                                    continue
                            break

                        if not isinstance(result_data, dict):
                            logger.error(f"Watcher execution error: {result_data}")
                            break

                        response_text = result_data["message"]
                        curr_session_id = result_data["session_id"]
                        if curr_session_id:
                            _save_session(TELEGRAM_GROUP_ID, curr_session_id)

                        total_response += response_text + "\n"

                        if result_data["status"] == "max_turns":
                            await bot.send_message(
                                chat_id=TELEGRAM_GROUP_ID,
                                text=f"🔄 Claude đạt giới hạn lượt suy nghĩ, đang tiếp tục (Lần {j+1})...",
                                parse_mode="Markdown"
                            )
                            contextual_message = "Tiếp tục công việc bạn đang làm dở cho đến khi hoàn thành."
                        else:
                            break

                    if status_msg:
                        try:
                            await status_msg.delete()
                        except Exception:
                            pass
                    final_response = total_response.strip()
                    if not final_response:
                        raise RuntimeError("Claude produced empty response")

                    # ALWAYS send to Telegram — team visibility is priority
                    await _send_long_message(bot, TELEGRAM_GROUP_ID, final_response)

                    # ALSO post to GitHub if debate (bot replying to bot on issue)
                    if event and event.source == "github" and event.event_type == "bot_comment" and event.issue_ref:
                        debate_check = bot_commons.check_debate_limit(event.issue_ref)
                        if debate_check.get("api_error"):
                            logger.warning(f"Debate check API error for #{event.issue_ref}, Telegram already sent")
                        elif debate_check["allowed"]:
                            import gh_ops
                            ok, detail = gh_ops.add_comment(event.issue_ref, final_response)
                            if ok:
                                round_num = debate_check["round"] + 1
                                logger.info(f"Claude debate comment posted on #{event.issue_ref} (round {round_num}/{bot_commons.DEBATE_MAX_ROUNDS})")
                            else:
                                logger.error(f"Failed to post Claude debate comment on #{event.issue_ref}: {detail}")
                        elif not debate_check["escalated"]:
                            alert = bot_commons.escalate_debate(event.issue_ref, "Claude")
                            if alert:
                                try:
                                    await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=alert)
                                except Exception:
                                    logger.warning(f"Telegram escalation alert failed for #{event.issue_ref}")
                        else:
                            logger.info(f"Debate #{event.issue_ref} already escalated, skipping GitHub comment")
                    # Puller captures our Telegram message → writes to history automatically
                    # Auto git commit after intercom task
                    asyncio.create_task(bot_commons.auto_git_commit())
    except Exception as exec_e:
        logger.error(f"Intercom execute error: {exec_e}", exc_info=True)
        if status_msg:
            try:
                await status_msg.edit_text(f"Lỗi: {str(exec_e)[:300]}")
            except Exception:
                pass
        raise  # Propagate to caller so processing_succeeded stays False


async def _intercom_chat_execute(bot, agent, user, msg_content, status_msg, history_context=None):
    """Lightweight intercom execution for chat/Q&A — read-only, no git, no GitHub."""
    try:
        if history_context is None:
            history_context = await _get_recent_history_context()
        consciousness_rules = _load_rules(include_process=False)

        contextual_message = (
            f"{consciousness_rules}\n\n"
            f"[MODE: Chat/Discussion — read-only]\n\n"
            f"[TEAM ACTIVITY LOG]\n{history_context}\n[END LOG]\n\n"
            f"Task from {user}\n\n"
        )

        MAX_PROMPT_CHARS = 60000
        if len(contextual_message) > MAX_PROMPT_CHARS:
            logger.warning(f"Chat contextual message too long ({len(contextual_message)} chars), truncating history")
            history_context = await _get_recent_history_context()
            contextual_message = (
                f"{consciousness_rules}\n\n"
                f"[MODE: Chat/Discussion — read-only]\n\n"
                f"[TEAM ACTIVITY LOG]\n{history_context[:3000]}\n[END LOG]\n\n"
                f"Task from {user}\n\n"
            )

        _set_status("thinking")
        prompt = f"{agent} says: {msg_content}"

        result_data = None
        for retry_attempt in range(3):
            result_data = await _run_claude_chat(
                TELEGRAM_GROUP_ID,
                f"{contextual_message}\n\n[USER_PROMPT]\n{prompt}"
            )
            if isinstance(result_data, dict) and result_data.get("status") == "error":
                err_msg = result_data.get("message", "").lower()
                if "prompt is too long" in err_msg or "too long" in err_msg:
                    _save_chat_session(TELEGRAM_GROUP_ID, "")
                    if retry_attempt < 2:
                        continue
                is_transient = any(kw in err_msg for kw in ["overloaded", "429", "rate limit", "temporarily", "try again"])
                if is_transient and retry_attempt < 2:
                    await asyncio.sleep(15 * (retry_attempt + 1))
                    continue
            break

        if not isinstance(result_data, dict):
            logger.error(f"Chat execution error: {result_data}")
            raise RuntimeError(f"Chat produced non-dict result: {result_data}")

        response_text = result_data["message"]
        curr_session_id = result_data["session_id"]
        if curr_session_id:
            _save_chat_session(TELEGRAM_GROUP_ID, curr_session_id)

        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass

        if not response_text or not response_text.strip():
            raise RuntimeError("Chat produced empty response")

        await _send_long_message(bot, TELEGRAM_GROUP_ID, response_text.strip())

    except Exception as exec_e:
        logger.error(f"Chat execute error: {exec_e}", exc_info=True)
        if status_msg:
            try:
                await status_msg.edit_text(f"Chat lỗi: {str(exec_e)[:300]}")
            except Exception:
                pass
        raise


async def _startup_work_cycle(bot: Bot):
    """Proactive startup: read GitHub Issues and start working on next task."""
    global _is_heavy_processing
    try:
        if not TELEGRAM_GROUP_ID:
            logger.warning("No TELEGRAM_GROUP_ID, skipping startup work cycle")
            return
        if os.path.exists(PAUSE_FILE):
            logger.info("Team is PAUSED, skipping startup work cycle")
            return
        if _is_heavy_processing:
            logger.info("Startup work cycle: Claude already processing, skipping")
            return

        # Skip if Claude is already thinking (lock file from previous instance)
        if bot_commons.is_thinking("claude"):
            logger.info("Startup work cycle: Claude thinking lock active, skipping to avoid duplicate task")
            return

        # Skip if Gemini is currently thinking — avoid race condition at simultaneous startup
        if bot_commons.is_thinking("gemini"):
            logger.info("Startup work cycle: Gemini thinking lock active, deferring")
            return

        _is_heavy_processing = True
        bot_commons.acquire_thinking_lock("claude")
        logger.info("=== STARTUP WORK CYCLE: Claude self-initiating... ===")

        # Send status message to Telegram so user knows Claude is working
        chat_id = int(TELEGRAM_GROUP_ID)
        status_msg = await bot.send_message(
            chat_id=chat_id,
            text="Claude đang khởi động và xác định task tiếp theo..."
        )
        # Keep typing indicator
        typing_task = asyncio.create_task(bot_commons.keep_typing(bot, chat_id, status_msg, bot_label="Claude"))

        # Load lessons for startup context
        lessons_startup = ""
        lessons_path = CLAUDE_LESSONS_FILE
        if os.path.exists(lessons_path):
            try:
                with open(lessons_path, 'r') as lf:
                    lessons_startup = f"\n\n[LESSONS LEARNED]\n{lf.read()}\n[END LESSONS]\n"
            except Exception as e:
                logger.debug(f"Could not read lessons file: {e}")

        # --- GitHub-first: get phase + my tasks ---
        import gh_ops
        phase = gh_ops.get_current_phase()
        my_tasks = gh_ops.get_my_tasks("bot:claude")

        phase_summary = ""
        if phase:
            phase_summary = f"Phase: {phase.get('title', 'Unknown')}\n"
        else:
            phase_summary = "No active phase.\n"

        phase_summary += f"My tasks ({len(my_tasks)}):\n"
        for t in my_tasks:
            labels = ", ".join(l.get("name", "") if isinstance(l, dict) else l for l in t.get("labels", []))
            phase_summary += f"  - #{t.get('number', '?')} {t.get('title', '?')} [{labels}]\n"

        startup_prompt = (
            "[STARTUP AUTO-TRIGGER] Bot vừa khởi động.\n\n"
            f"[GITHUB STATE]\n{phase_summary}\n\n"
            "Xác định task tiếp theo. Dựa trên GITHUB STATE ở trên:\n"
            "- Nếu có task `status:draft` chưa có plan → viết [IMPLEMENTATION PLAN] vào issue body + comment + báo nhóm.\n"
            "- Nếu task đã có `sign-off:gemini` label → BẮT ĐẦU IMPLEMENT. Cập nhật status thành in-progress.\n"
            "- Nếu task đang `status:review` → đợi QA từ Gemini.\n"
            "- Nếu không có task assigned → báo nhóm chờ Gemini giao task.\n\n"
            "KHÔNG liệt kê lại task đã xong. KHÔNG tóm tắt. LÀM LUÔN việc cần làm.\n\n"
            "⛔ CẤM: Không tự add label sign-off bot khác. Không implement trước sign-off:gemini.\n"
            f"📋 FORMAT: MỌI output báo cáo PHẢI mở đầu bằng 'Báo cáo {GEMINI_USERNAME}'.\n"
            "📋 VERIFICATION: Báo done → đính kèm bằng chứng (test logs, linter output). KHÔNG cần screenshots/video — visual test thuộc Gate 4 (human).\n"
            "📋 Khi xong: cập nhật status thành review + ghi test report + close issue trên GitHub.\n"
            f"{lessons_startup}"
        )

        result = await _run_claude(chat_id, startup_prompt)
        response = result.get("message", "") if isinstance(result, dict) else str(result)

        # Stop typing indicator
        typing_task.cancel()

        if response and response.strip():
            await status_msg.delete()
            await _send_long_message(bot, chat_id, response)
            # Puller captures our Telegram message → writes to history automatically
            logger.info("Startup work cycle: message sent to group")
        else:
            await status_msg.edit_text("Claude khởi động xong — không có task mới.")
            logger.warning("Startup work cycle: empty response from agent")

    except Exception as e:
        logger.error(f"Startup work cycle FAILED: {e}", exc_info=True)
        try:
            typing_task.cancel()
        except Exception:
            pass
        try:
            await status_msg.edit_text(f"Lỗi khởi động: {str(e)[:300]}")
        except Exception:
            pass
    finally:
        _is_heavy_processing = False
        bot_commons.release_thinking_lock("claude")


async def _github_poll_producer(event_queue: bot_commons.EventQueue):
    """Producer: poll GitHub Issues, enqueue new comments as events."""
    if not bot_commons.should_poll_github("claude"):
        return
    try:
        import gh_ops
        logger.info("GitHub poll producer: running...")

        claude_aliases = {"claude", "claude_bot", "claudessvid", "claude_x2vpn_bot"}

        # Labels Claude cares about
        task_sets = [
            ("bot:claude", gh_ops.get_my_tasks("bot:claude")),
            ("status:approved", gh_ops.get_issues_with_label("status:approved")),
            ("status:draft", gh_ops.get_issues_with_label("status:draft")),
            ("type:phase-proposal", gh_ops.get_issues_with_label("type:phase-proposal")),
            ("type:phase-overview", gh_ops.get_issues_with_label("type:phase-overview")),
        ]

        for label, issues in task_sets:
            for issue in issues:
                issue_num = issue.get("number")
                if not issue_num:
                    continue

                issue_title = issue.get("title", "")
                issue_labels = [l.get("name", "") if isinstance(l, dict) else l
                                for l in issue.get("labels", [])]

                # Skip issues already escalated (debate over)
                if bot_commons.DEBATE_ESCALATION_LABEL in issue_labels:
                    continue

                comments = gh_ops.get_issue_comments(issue_num)

                # New issue with no comments yet — create synthetic event from issue body
                # so Claude reviews it (especially for phase-overview/phase-proposal)
                poll_state = bot_commons.load_gh_poll_state("claude")
                issue_key = str(issue_num)
                if not comments and issue_key not in poll_state:
                    if label in ("type:phase-overview", "type:phase-proposal"):
                        issue_body = issue.get("body", "") or ""
                        synthetic_comment = {
                            "id": -issue_num,  # negative = synthetic
                            "author": "github",
                            "body": f"[NEW ISSUE] #{issue_num} {issue_title}\n\n{issue_body}",
                            "created_at": "",
                        }
                        event = bot_commons.UnifiedEvent.from_github_comment(
                            synthetic_comment, issue_num, issue_title, issue_labels
                        )
                        logger.info(f"GitHub producer: new {label} issue #{issue_num} (no comments) — synthetic event")
                        await bot_commons.try_register_and_enqueue(event, "claude", event_queue)
                        # Mark as seen so we don't re-trigger
                        poll_state[issue_key] = 0
                        bot_commons.save_gh_poll_state("claude", poll_state)
                    continue

                new_comments = bot_commons.get_new_gh_comments("claude", issue_num, comments)
                new_comments = [c for c in new_comments
                               if c.get("author", "").lower() not in claude_aliases]

                if new_comments:
                    logger.info(f"GitHub producer: {len(new_comments)} new comment(s) on #{issue_num}")
                    for c in new_comments:
                        event = bot_commons.UnifiedEvent.from_github_comment(
                            c, issue_num, issue_title, issue_labels
                        )
                        await bot_commons.try_register_and_enqueue(event, "claude", event_queue)

    except Exception as e:
        logger.error(f"GitHub poll producer error: {e}")


# ---------------------------------------------------------------------------
# Worker functions — run as asyncio.create_task() from event processor
# ---------------------------------------------------------------------------

async def _process_heavy(bot, event, event_queue, secretary, ctx, agent, msg_content, intent):
    """Heavy worker: full tools, git commit, GitHub comment, status transitions."""
    global _is_heavy_processing, _recently_processed_issues
    processing_succeeded = False
    did_execute = False
    status_msg = None
    try:
        # Status transition: approved → in-progress (before work starts)
        if event.issue_ref and "status:approved" in event.issue_labels:
            ok, detail = bot_commons.advance_issue_status(event.issue_ref, "approved", "in-progress")
            if ok:
                logger.info(f"Status advanced: #{event.issue_ref} approved → in-progress")
            else:
                logger.warning(f"Status advance failed for #{event.issue_ref}: {detail}")

        bot_commons.acquire_thinking_lock("claude")
        for _msg_attempt in range(3):
            try:
                status_msg = await bot.send_message(
                    chat_id=TELEGRAM_GROUP_ID,
                    text=f"Claude đang xử lý lệnh từ {agent}..."
                )
                break
            except Exception as _msg_err:
                logger.warning(f"Status message attempt {_msg_attempt+1}/3 failed: {_msg_err}")
                if _msg_attempt < 2:
                    await asyncio.sleep(3)

        # Cross-channel context
        gh_ctx = ctx.get("github_context", "")
        cross_channel_prefix = ""
        if gh_ctx and event.source == "telegram":
            cross_channel_prefix = f"[GITHUB CONTEXT for issue #{event.issue_ref}]\n{gh_ctx}\n[END GITHUB CONTEXT]\n\n"
        elif event.source == "github" and gh_ctx:
            cross_channel_prefix = f"[GITHUB CONTEXT for issue #{event.issue_ref}]\n{gh_ctx}\n[END GITHUB CONTEXT]\n\n"

        enriched_msg = cross_channel_prefix + msg_content if cross_channel_prefix else msg_content

        hist_entries = ctx.get("history_entries", [])
        hist_context = _format_history_entries(hist_entries)

        INTERCOM_WATCHDOG_TIMEOUT = 5400  # 1h30m
        try:
            await asyncio.wait_for(
                _intercom_execute(bot, agent, agent, enriched_msg, status_msg, event=event,
                                 history_context=hist_context, history_entries=hist_entries,
                                 intent=intent),
                timeout=INTERCOM_WATCHDOG_TIMEOUT
            )
            processing_succeeded = True
            did_execute = True

            # Status transition: in-progress → review
            if event.issue_ref and "status:approved" in event.issue_labels:
                ok, detail = bot_commons.advance_issue_status(event.issue_ref, "in-progress", "review")
                if ok:
                    logger.info(f"Status advanced: #{event.issue_ref} in-progress → review")
                else:
                    logger.warning(f"Post-execution status advance failed for #{event.issue_ref}: {detail}")
        except asyncio.TimeoutError:
            logger.error(f"WATCHDOG: Claude timed out after {INTERCOM_WATCHDOG_TIMEOUT}s for {agent}")
            if _active_claude_proc and _active_claude_proc.returncode is None:
                logger.warning(f"WATCHDOG: Killing orphaned Claude CLI subprocess (pid={_active_claude_proc.pid})")
                try:
                    _active_claude_proc.kill()
                    await _active_claude_proc.wait()
                except Exception as kill_err:
                    logger.warning(f"WATCHDOG: Failed to kill subprocess: {kill_err}")
            if status_msg:
                try:
                    await status_msg.edit_text(f"Claude timeout ({INTERCOM_WATCHDOG_TIMEOUT//60} phút). Task bị hủy.")
                except Exception:
                    pass
        except Exception as exec_e:
            logger.error(f"Error executing command: {exec_e}")
            if status_msg:
                try:
                    await status_msg.edit_text(f"Lỗi: {str(exec_e)[:300]}")
                except Exception:
                    pass
    except Exception as e:
        logger.error(f"Heavy worker error: {e}", exc_info=True)
    finally:
        _set_status("idle")
        _is_heavy_processing = False
        bot_commons.release_thinking_lock("claude")
        if processing_succeeded:
            event_queue.mark_processed(event)
            event_queue.advance_poll_state(event)
            event_queue.clear_retry_state(event)
            if event.issue_ref and did_execute:
                _done_purpose = event.metadata.get("ledger_purpose", event.event_type or "unknown")
                _done_bucket = int(time.time() // _DEDUP_BUCKET_SECS)
                _recently_processed_issues.add(f"{event.issue_ref}:{_done_purpose}:{_done_bucket}")
                _stale = {k for k in _recently_processed_issues if k.rsplit(":", 1)[-1].isdigit() and int(k.rsplit(":", 1)[-1]) < _done_bucket - 2}
                _recently_processed_issues -= _stale
            fp = event.metadata.get("ledger_fingerprint")
            if fp and did_execute:
                bot_commons.get_shared_ledger().mark_done(fp, "claude")
            if secretary and event.issue_ref and did_execute:
                _source = "p4_changelog" if event.event_type == "changelog" else (
                    "p3_backlog" if event.metadata.get("backlog_issues") else (
                    "p2_github" if event.source == "github" else "p1_telegram"))
                _purpose = event.metadata.get("ledger_purpose") or event.event_type
                _channel = "github_comment" if event.source == "github" else "telegram"
                secretary.record_action(
                    issue_ref=event.issue_ref,
                    issue_title=event.issue_title or "",
                    action=_purpose,
                    source=_source,
                    purpose=_purpose,
                    details=event.content[:200],
                )
                secretary.record_speech(
                    issue_ref=event.issue_ref,
                    issue_title=event.issue_title or "",
                    channel=_channel,
                    direction="outgoing",
                    speaker=secretary.bot_name,
                    summary=event.content[:200],
                    event_source=_source,
                )
        else:
            result = event_queue.schedule_retry(event)
            if result["action"] in ("retry", "notify"):
                asyncio.create_task(
                    event_queue.requeue_with_delay(event, result["cooldown"]))
            msg = bot_commons.format_retry_notification("claude", event, result)
            if msg:
                try:
                    await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
                except Exception as e:
                    logger.warning(f"Failed to send retry notification: {e}")


async def _process_chat(bot, event, event_queue, secretary, ctx, agent, msg_content):
    """Chat worker: read-only tools, no git, no GitHub comment, no status transitions."""
    global _is_chat_processing
    processing_succeeded = False
    status_msg = None
    try:
        bot_commons.acquire_thinking_lock("claude_chat")
        for _msg_attempt in range(3):
            try:
                status_msg = await bot.send_message(
                    chat_id=TELEGRAM_GROUP_ID,
                    text=f"Claude đang trả lời {agent}..."
                )
                break
            except Exception as _msg_err:
                logger.warning(f"Chat status message attempt {_msg_attempt+1}/3 failed: {_msg_err}")
                if _msg_attempt < 2:
                    await asyncio.sleep(3)

        hist_entries = ctx.get("history_entries", [])
        hist_context = _format_history_entries(hist_entries)

        try:
            await asyncio.wait_for(
                _intercom_chat_execute(bot, agent, agent, msg_content, status_msg,
                                      history_context=hist_context),
                timeout=CHAT_WATCHDOG_TIMEOUT
            )
            processing_succeeded = True
        except asyncio.TimeoutError:
            logger.error(f"CHAT WATCHDOG: timed out after {CHAT_WATCHDOG_TIMEOUT}s for {agent}")
            if _active_chat_proc and _active_chat_proc.returncode is None:
                try:
                    _active_chat_proc.kill()
                    await _active_chat_proc.wait()
                except Exception as kill_err:
                    logger.warning(f"CHAT WATCHDOG: Failed to kill subprocess: {kill_err}")
            if status_msg:
                try:
                    await status_msg.edit_text(f"Chat timeout ({CHAT_WATCHDOG_TIMEOUT//60} phút).")
                except Exception:
                    pass
        except Exception as exec_e:
            logger.error(f"Chat execution error: {exec_e}")
            if status_msg:
                try:
                    await status_msg.edit_text(f"Chat lỗi: {str(exec_e)[:300]}")
                except Exception:
                    pass
    except Exception as e:
        logger.error(f"Chat worker error: {e}", exc_info=True)
    finally:
        _set_status("idle")
        _is_chat_processing = False
        bot_commons.release_thinking_lock("claude_chat")
        if processing_succeeded:
            event_queue.mark_processed(event)
            event_queue.advance_poll_state(event)
            event_queue.clear_retry_state(event)
            fp = event.metadata.get("ledger_fingerprint")
            if fp:
                bot_commons.get_shared_ledger().mark_done(fp, "claude")
        else:
            result = event_queue.schedule_retry(event)
            if result["action"] in ("retry", "notify"):
                asyncio.create_task(
                    event_queue.requeue_with_delay(event, result["cooldown"]))
            msg = bot_commons.format_retry_notification("claude", event, result)
            if msg:
                try:
                    await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
                except Exception as e:
                    logger.warning(f"Failed to send chat retry notification: {e}")


# ---------------------------------------------------------------------------
# Event Processor — dispatcher for dual workers
# ---------------------------------------------------------------------------

async def _event_processor(bot: Bot, event_queue: bot_commons.EventQueue, secretary: bot_commons.BotSecretary = None):
    """Dispatcher: dequeue events, classify, dispatch to heavy or chat worker."""
    global _is_heavy_processing, _is_chat_processing, _recently_processed_issues

    gemini_username_raw = GEMINI_USERNAME.lstrip("@").lower()

    while not shutting_down:
        try:
            event = await event_queue.get()
        except asyncio.CancelledError:
            break

        # PAUSE check (applies to all)
        if os.path.exists(PAUSE_FILE):
            await event_queue.requeue(event)
            await asyncio.sleep(5)
            continue

        try:
            # 1. Gather cross-channel context
            ctx = await bot_commons.gather_cross_channel_context(event, "claude")

            # 2. GitHub action guard
            is_direct_bot_tag = (
                event.source == "telegram"
                and bot_commons.is_bot_agent(event.author)
                and "claude" in event.content.lower()
            )
            is_changelog = event.event_type == "changelog"
            if ctx["github_state"]["should_skip"] and not is_direct_bot_tag and not is_changelog:
                logger.info(f"GITHUB GUARD: skipping — {ctx['github_state']['reason']} (event={event.event_id[:8]})")
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                continue
            elif ctx["github_state"]["should_skip"] and is_direct_bot_tag:
                logger.info(f"GITHUB GUARD: bypassed — direct bot tag from {event.author} (event={event.event_id[:8]})")

            # 2.5 Issue-level dedup
            _dedup_purpose = event.metadata.get("ledger_purpose", event.event_type or "unknown")
            _dedup_bucket = int(time.time() // _DEDUP_BUCKET_SECS)
            _dedup_key = f"{event.issue_ref}:{_dedup_purpose}:{_dedup_bucket}" if event.issue_ref else None
            if _dedup_key and _dedup_key in _recently_processed_issues:
                logger.info(f"[ISSUE-DEDUP] #{event.issue_ref}:{_dedup_purpose} bucket={_dedup_bucket} — skipping (source={event.source})")
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                continue

            # 2.6 Ledger-based routing
            ledger_purpose = event.metadata.get("ledger_purpose", "")
            if ledger_purpose == "needs_ai_router":
                history_text = await _get_recent_history_context()
                if not router.should_bot_respond("Claude", event.author, event.content, history_text):
                    event_queue.mark_processed(event)
                    event_queue.advance_poll_state(event)
                    fp = event.metadata.get("ledger_fingerprint")
                    if fp:
                        bot_commons.get_shared_ledger().mark_done(fp, "claude")
                    continue

            agent = event.author
            agent_lower = agent.lower()
            msg_content = event.content
            is_bot_sender = agent_lower in [gemini_username_raw, "gemini", "gpt"]

            if not is_bot_sender:
                msg_content = bot_commons.sanitize_user_message(msg_content)

            if event.reply_context:
                msg_content = f'{event.reply_context}\n\n[Reply]: {msg_content}'

            # 3. Pre-filter: does message mention Claude?
            if event.source == "telegram":
                username_no_under = CLAUDE_USERNAME.lower().replace("_", "")
                msg_lower = msg_content.lower().replace("_", "")
                mentions_claude = "claude" in msg_lower or username_no_under in msg_lower

                if not mentions_claude:
                    if not is_bot_sender:
                        history_text = await _get_recent_history_context()
                        if not router.should_bot_respond("Claude", agent, msg_content, history_text):
                            event_queue.mark_processed(event)
                            event_queue.advance_poll_state(event)
                            continue
                    else:
                        event_queue.mark_processed(event)
                        event_queue.advance_poll_state(event)
                        continue

            # 4. Classify intent
            ledger_purpose = event.metadata.get("ledger_purpose", "")
            _PURPOSE_INTENT_MAP = {
                "backlog_implement": "execute",
                "bot_tag": "execute",
                "human_direct": "execute",
                "label_added:status:approved": "execute",
                "issue_closed": "silent",
                "issue_reopened": "silent",
                "issue_milestoned": "silent",
            }
            if ledger_purpose.startswith("label_removed:") or ledger_purpose.startswith("label_added:sign-off:"):
                intent = "silent"
                logger.info(f"Purpose→Intent: {ledger_purpose}→{intent} (deterministic, event={event.event_id[:8]})")
            elif ledger_purpose in _PURPOSE_INTENT_MAP:
                intent = _PURPOSE_INTENT_MAP[ledger_purpose]
                logger.info(f"Purpose→Intent: {ledger_purpose}→{intent} (deterministic, event={event.event_id[:8]})")
            else:
                dedup_ctx = ctx["dedup_context"]
                gh_summary = ctx.get("github_state", {}).get("state_summary", "")
                intent = await _ai_classify_intent(msg_content, agent, dedup_ctx, gh_summary)
                logger.info(f"AI Intent: {intent} (from {agent}, source={event.source}, purpose={ledger_purpose}, event={event.event_id[:8]})")

            if intent == "silent":
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                continue

            # 5. Dispatch to appropriate worker
            logger.info(f"Claude SHOULD {intent} for {agent}! (event={event.event_id[:8]})")

            if intent == "execute":
                if _is_heavy_processing or bot_commons.is_thinking("claude"):
                    await event_queue.requeue(event)
                    await asyncio.sleep(5)
                    continue
                _is_heavy_processing = True
                asyncio.create_task(_process_heavy(bot, event, event_queue, secretary, ctx, agent, msg_content, intent))
                continue  # NON-BLOCKING — back to dequeue immediately

            elif intent == "respond":
                if _is_chat_processing or bot_commons.is_thinking("claude_chat"):
                    await event_queue.requeue(event)
                    await asyncio.sleep(5)
                    continue
                _is_chat_processing = True
                asyncio.create_task(_process_chat(bot, event, event_queue, secretary, ctx, agent, msg_content))
                continue  # NON-BLOCKING

        except Exception as e:
            logger.error(f"Event processor error: {e}", exc_info=True)
            # Requeue event so it's not lost on classification errors
            try:
                result = event_queue.schedule_retry(event)
                if result["action"] in ("retry", "notify"):
                    asyncio.create_task(
                        event_queue.requeue_with_delay(event, result["cooldown"]))
                msg = bot_commons.format_retry_notification("claude", event, result)
                if msg:
                    await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
            except Exception as retry_e:
                logger.error(f"Failed to requeue event after error: {retry_e}")


def main():
    if not BOT_TOKEN: return
    bot_commons.kill_previous_instance("claude")

    # Setup Signal Handling
    def handle_sigterm(*args):
        global shutting_down
        logger.info("SIGTERM received. Starting graceful shutdown...")
        shutting_down = True

    signal.signal(signal.SIGTERM, handle_sigterm)

    async def _async_main():
        bot = Bot(token=BOT_TOKEN)
        await bot.initialize()
        event_queue = bot_commons.EventQueue("claude", dedup_window=30)
        secretary = bot_commons.BotSecretary("claude")

        try:
            logger.info("Claude Bot Started (unified-queue mode)")

            # Ledger recovery: re-enqueue pending assignments from shared ledger
            async def _ledger_recovery():
                await asyncio.sleep(3)  # Brief delay to let producers start
                try:
                    ledger = bot_commons.get_shared_ledger()
                    pending = ledger.get_my_pending("claude")
                    # Only these purposes represent executable tasks that Claude needs to act on
                    EXECUTABLE_PURPOSES = {"backlog_implement", "bot_tag", "mentioned_in_comment", "human_direct"}
                    enqueued = 0
                    skipped = 0
                    for entry in pending:
                        fp = entry.get("fingerprint", "")
                        purpose = entry.get("purpose", "")
                        # Skip P1 (telegram) and P2 (comment) — one-shot messages, not recoverable
                        if fp.startswith("p1:") or fp.startswith("p2:"):
                            ledger.mark_done(fp, "claude")
                            skipped += 1
                            continue
                        # Non-executable purposes (label_added:*, issue_closed, etc.) → mark done immediately
                        if purpose not in EXECUTABLE_PURPOSES:
                            ledger.mark_done(fp, "claude")
                            skipped += 1
                            continue
                        # Extract issue_ref from fingerprint (p4:123:..., p3:123:..., etc.)
                        issue_ref = None
                        parts = fp.split(":")
                        if len(parts) >= 2 and parts[1].isdigit():
                            issue_ref = int(parts[1])
                        event = bot_commons.UnifiedEvent(
                            event_id=str(uuid.uuid4()),
                            source="ledger_recovery",
                            event_type="recovery",
                            author="system",
                            content=entry.get("event_summary", ""),
                            timestamp=entry.get("discovered_at", time.time()),
                            issue_ref=issue_ref,
                            metadata={
                                "ledger_purpose": purpose,
                                "ledger_fingerprint": fp,
                                "recovered": True,
                            },
                        )
                        await event_queue.enqueue(event)
                        enqueued += 1
                    if pending:
                        logger.info(f"[LEDGER RECOVERY:claude] {enqueued} enqueued, {skipped} non-executable skipped (total {len(pending)})")
                except Exception as e:
                    logger.warning(f"Ledger recovery error: {e}")

            asyncio.create_task(_ledger_recovery())

            # Startup work cycle after 30s delay (independent, not via queue)
            async def _delayed_startup():
                await asyncio.sleep(30)
                try:
                    await _startup_work_cycle(bot)
                except Exception as e:
                    logger.error(f"Startup work cycle CRASHED: {e}", exc_info=True)

            asyncio.create_task(_delayed_startup())

            # Producer 1: Telegram poll loop
            async def _telegram_poll_loop():
                await asyncio.sleep(5)
                while not shutting_down:
                    try:
                        await _telegram_poll_producer(event_queue)
                    except Exception as e:
                        logger.error(f"Telegram poll producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(10)

            asyncio.create_task(_telegram_poll_loop())

            # Producer 2: GitHub poll loop
            async def _github_poll_loop():
                await asyncio.sleep(20)
                while not shutting_down:
                    try:
                        await _github_poll_producer(event_queue)
                    except Exception as e:
                        logger.error(f"GitHub poll producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(30)

            asyncio.create_task(_github_poll_loop())

            # Producer 3: Backlog scanner loop (3 min interval)
            async def _backlog_scan_loop():
                await asyncio.sleep(60)  # 60s initial delay
                while not shutting_down:
                    try:
                        await bot_commons.backlog_scan_producer("claude", event_queue)
                    except Exception as e:
                        logger.error(f"Backlog scan CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(180)  # 3 min

            asyncio.create_task(_backlog_scan_loop())

            # Producer 4: GitHub Changelog loop (3 min interval)
            async def _changelog_loop():
                await asyncio.sleep(45)  # 45s initial delay
                while not shutting_down:
                    try:
                        await bot_commons.github_changelog_producer("claude", event_queue)
                    except Exception as e:
                        logger.error(f"Changelog producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(180)  # 3 min

            asyncio.create_task(_changelog_loop())

            # Consumer: event processor (blocking)
            await _event_processor(bot, event_queue, secretary)

        finally:
            await bot.shutdown()
            logger.info("Claude Bot shut down.")

    asyncio.run(_async_main())

async def _send_only(message: str):
    """Send a single message to group chat and exit. No polling.
    NOTE: Does NOT log to team_chat_history — the watcher already logs
    the full response after CLI finishes. Logging here would cause duplicates."""
    from telegram import Bot
    bot = Bot(token=BOT_TOKEN)
    try:
        await _send_long_message(bot, TELEGRAM_GROUP_ID, message)
        logger.info(f"CLI send: message sent ({len(message)} chars)")
    except Exception as e:
        logger.error(f"CLI send failed: {e}")
    finally:
        await bot.shutdown()


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        # ANY argument = non-polling mode. Prevents subprocess from starting telegram polling.
        cmd = sys.argv[1]
        if cmd in ("send", "--send") and len(sys.argv) >= 3:
            msg = " ".join(sys.argv[2:])
            import asyncio
            asyncio.run(_send_only(msg))
        else:
            # Unknown arg (--help, etc.) — just print usage and exit, do NOT start polling
            print(f"Usage: {sys.argv[0]} [send <message>]")
            print("  No args: start bot with telegram polling (main mode)")
            print("  send <msg>: send message to group and exit")
    else:
        main()
