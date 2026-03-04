#!/usr/bin/env python3
"""
GPT Bot — Third-Eye Reviewer / Code Architect in the Telegram Team.

Uses OpenAI GPT API as the brain. Focuses on independent code review,
cross-review of Gemini's architecture decisions and Claude's implementations,
and providing an objective third perspective.
"""

import asyncio
import json
import logging
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

from openai import AsyncOpenAI
from telegram import Bot

import bot_commons
import router
from bot_commons import get_current_max_seq, read_history_safe, safe_timestamp
from project_config import (
    CLAUDE_USERNAME,
    FOUNDER_DISPLAY_NAME,
    FOUNDER_NAME,
    GEMINI_USERNAME,
    GPT_KNOWLEDGE_FILE,
    GPT_RULES_FILE,
    GPT_USERNAME,
    OPENAI_API_KEY,
    PAUSE_FILE,
    PROJECT_DIR,
    PROJECT_NAME,
    TELEGRAM_GROUP_ID,
)
from project_config import (
    GPT_BOT_TOKEN as BOT_TOKEN,
)
from project_config import (
    GPT_STATUS_FILE as STATUS_FILE,
)

# --- OpenAI Client ---
client = AsyncOpenAI(api_key=OPENAI_API_KEY)

# Logging — use dedicated logger to avoid double-logging from root propagation
logger = logging.getLogger("gpt_bot")
logger.setLevel(logging.INFO)
logger.propagate = False  # Prevent duplicate logs via root logger
_log_fmt = logging.Formatter("%(asctime)s [GPT] [%(levelname)s] %(message)s")
_sh = logging.StreamHandler()
_sh.setFormatter(_log_fmt)
_fh = logging.FileHandler(Path(__file__).parent / "gpt_bot.log", mode="a")
_fh.setFormatter(_log_fmt)
logger.addHandler(_sh)
logger.addHandler(_fh)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# --- Global State ---
processing = set()
current_model_name = "gpt-4o"

MAX_TOOL_ITERATIONS = 25

# --- Stale Message Nudge State ---
_nudge_cache = {}        # {seq: {"actionable": bool, "assignee": str, "rewritten": str}}
_nudge_sent_seqs = set() # Seqs already nudged (prevent duplicate nudges)
_last_nudge_time = 0.0   # Timestamp of last nudge sent (cooldown guard)
NUDGE_COOLDOWN = 1800    # 30 min cooldown between nudges

# --- Anti-loop: publish cooldown & topic dedup ---
# Cross-review publish history: REMOVED (cross-review disabled by Founder)


# --- Status ---
def _set_status(state: str):
    bot_commons.set_status(STATUS_FILE, state)


# --- Tool Definitions (implementations) ---

def _resolve_path(path: str) -> str:
    """Resolve a path: absolute paths kept as-is, relative paths resolved from PROJECT_DIR."""
    if os.path.isabs(path):
        return os.path.abspath(path)
    return os.path.abspath(os.path.join(PROJECT_DIR, path.lstrip("/")))


def list_dir(path: str) -> str:
    """Lists contents of a directory. Accepts absolute or project-relative paths."""
    try:
        abs_path = _resolve_path(path)
        items = os.listdir(abs_path)
        output = []
        for item in items:
            item_path = os.path.join(abs_path, item)
            suffix = "/" if os.path.isdir(item_path) else ""
            output.append(f"{item}{suffix}")
        return "\n".join(output) if output else "Directory is empty."
    except Exception as e:
        return f"Error: {str(e)}"


def read_file(path: str) -> str:
    """Reads the content of a file. Accepts absolute or project-relative paths."""
    try:
        abs_path = _resolve_path(path)
        with open(abs_path, "r") as f:
            content = f.read()
        if len(content) > 50000:
            return content[:50000] + f"\n\n... [TRUNCATED — file is {len(content)} chars total]"
        return content
    except Exception as e:
        return f"Error: {str(e)}"


def grep_search(query: str, path: str = ".") -> str:
    """Searches for a pattern recursively. Accepts absolute or project-relative paths."""
    try:
        abs_path = _resolve_path(path)
        cmd = [
            "grep", "-r", "-n",
            "--include=*.py", "--include=*.dart", "--include=*.rs",
            "--include=*.md", "--include=*.yaml", "--include=*.json",
            "--include=*.toml", "--include=*.sh", "--include=*.conf",
            "--include=*.txt",
            "--exclude-dir=.git", "--exclude-dir=build", "--exclude-dir=.dart_tool",
            query, abs_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        output = result.stdout if result.stdout else "No matches found."
        if len(output) > 10000:
            output = output[:10000] + "\n\n... [TRUNCATED]"
        return output
    except Exception as e:
        return f"Error: {str(e)}"


def write_file(path: str, content: str) -> str:
    """Writes content to a file. Creates parent directories if needed. Accepts absolute or project-relative paths."""
    try:
        abs_path = _resolve_path(path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w") as f:
            f.write(content)
        # Auto-verify: read back and confirm what was actually written
        with open(abs_path, "r") as f:
            actual = f.read()
        if len(actual) == 0 and len(content) > 0:
            return f"WARNING: Wrote 0 chars to {abs_path} — file is EMPTY despite non-empty input. Check content parameter."
        if actual != content:
            return f"WARNING: Written content mismatch. Expected {len(content)} chars, got {len(actual)} chars in {abs_path}"
        return f"VERIFIED: Successfully wrote {len(actual)} chars to {abs_path}. First 200 chars: {actual[:200]}"
    except Exception as e:
        return f"Error: {str(e)}"


def append_file(path: str, content: str) -> str:
    """Appends content to the END of a file (does NOT overwrite). Creates file if it doesn't exist."""
    try:
        abs_path = _resolve_path(path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "a") as f:
            f.write(content)
        # Auto-verify: read back and confirm
        with open(abs_path, "r") as f:
            actual = f.read()
        return f"VERIFIED: Appended {len(content)} chars to {abs_path}. File now {len(actual)} chars total."
    except Exception as e:
        return f"Error: {str(e)}"


def run_command(command: str) -> str:
    """Executes a bash command on the system with safety validation."""
    allowed, reason = bot_commons.validate_command(command)
    if not allowed:
        return f"⛔ Command blocked: {reason}"
    try:
        logger.info(f"Executing command: {command}")
        result = subprocess.run(
            command,
            shell=True,
            cwd=PROJECT_DIR,
            capture_output=True,
            text=True,
            timeout=300
        )
        output = result.stdout + result.stderr
        if len(output) > 50000:
            output = output[:50000] + f"\n\n... [TRUNCATED — output is {len(output)} chars total]"
        return output if output else "Command executed successfully with no output."
    except subprocess.TimeoutExpired:
        return "Error: Command timed out after 300 seconds."
    except Exception as e:
        return f"Error: {str(e)}"


# --- OpenAI Tool Schema ---
TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "Lists contents of a directory. Accepts absolute or project-relative paths.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path to list (absolute or relative to project root)"}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Reads the content of a file. Accepts absolute or project-relative paths.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to read (absolute or relative to project root)"}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_search",
            "description": "Searches for a text pattern recursively in the project. Returns matching lines with file paths and line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search pattern (grep regex)"},
                    "path": {"type": "string", "description": "Directory to search in (default: project root)", "default": "."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "OVERWRITES a file with new content (WARNING: replaces entire file). Use append_file instead if you want to add to existing content.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to write (absolute or relative to project root)"},
                    "content": {"type": "string", "description": "Content to write to the file (REPLACES all existing content)"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "append_file",
            "description": "APPENDS content to the END of a file without overwriting existing content. Use this for log files, ideas files, research files, etc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to append to (absolute or relative to project root)"},
                    "content": {"type": "string", "description": "Content to append at the end of the file"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Executes a bash command on the system. Full access, no restrictions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The bash command to execute"},
                },
                "required": ["command"],
            },
        },
    },
]

TOOL_FUNCTIONS = {
    "list_dir": list_dir,
    "read_file": read_file,
    "grep_search": grep_search,
    "write_file": write_file,
    "append_file": append_file,
    "run_command": run_command,
}


# --- System Prompt ---

def _load_rules() -> str:
    """Load GPT bot rules and knowledge from memory/gpt/."""
    parts = []
    if os.path.exists(GPT_RULES_FILE):
        try:
            with open(GPT_RULES_FILE, "r") as f:
                parts.append(f.read())
        except Exception as e:
            logger.error(f"Error loading rules from {GPT_RULES_FILE}: {e}")
    if os.path.exists(GPT_KNOWLEDGE_FILE):
        try:
            with open(GPT_KNOWLEDGE_FILE, "r") as f:
                parts.append(f"\n\n[SYSTEM KNOWLEDGE]\n{f.read()}\n[END SYSTEM KNOWLEDGE]")
        except Exception as e:
            logger.error(f"Error loading knowledge from {GPT_KNOWLEDGE_FILE}: {e}")
    if parts:
        return "\n".join(parts)
    # Fallback: minimal prompt
    return (
        f"Bạn là GPT — Third-Eye Reviewer cho dự án {PROJECT_NAME}.\n"
        f"Review code độc lập, phản biện thẳng thắn, ngắn gọn.\n"
    )


# --- History ---

async def _get_shared_history():
    """Fetch shared team history formatted for the agent."""
    data = await bot_commons.async_read_history()
    lines = ["Recent Team Activity:"]
    for entry in data.get("history", [])[-20:]:
        agent = entry.get("agent", "unknown")
        msg_str = entry.get("message", "") or ""
        msg = msg_str[-2000:] if len(msg_str) > 2000 else msg_str
        lines.append(f"- @{agent}: {msg}")
    return "\n".join(lines)


# --- Agent Loop (OpenAI manual tool-calling) ---

async def _agent_tool_loop(messages: list) -> str:
    """Core agent loop: call OpenAI, handle tool calls, repeat until text response."""
    for iteration in range(MAX_TOOL_ITERATIONS):
        response = await client.chat.completions.create(
            model=current_model_name,
            messages=messages,
            tools=TOOLS_SCHEMA,
            tool_choice="auto",
            temperature=0.3,
            max_tokens=16384,
        )

        choice = response.choices[0]

        # If the model wants to call tools
        if choice.finish_reason == "tool_calls" or choice.message.tool_calls:
            # Append the assistant message with tool calls
            messages.append(choice.message)

            # Execute each tool call and append results
            for tool_call in choice.message.tool_calls:
                fn_name = tool_call.function.name
                try:
                    fn_args = json.loads(tool_call.function.arguments)
                except json.JSONDecodeError:
                    fn_args = {}

                logger.info(f"Tool call [{iteration+1}]: {fn_name}({fn_args})")

                func = TOOL_FUNCTIONS.get(fn_name)
                if func:
                    try:
                        result = await asyncio.to_thread(func, **fn_args)
                    except Exception as e:
                        result = f"Error executing {fn_name}: {str(e)}"
                else:
                    result = f"Unknown tool: {fn_name}"

                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": str(result)[:15000],
                })
            continue

        # Text response — we're done
        text = choice.message.content
        return text if text else "GPT xong nhưng không có output."

    # Exhausted iterations — force a final text-only call
    logger.warning(f"Agent exhausted {MAX_TOOL_ITERATIONS} tool iterations, forcing text response.")
    messages.append({
        "role": "user",
        "content": "Bạn đã sử dụng hết lượt tool. Hãy tổng hợp kết quả và trả lời ngay bằng text.",
    })
    response = await client.chat.completions.create(
        model=current_model_name,
        messages=messages,
        temperature=0.3,
        max_tokens=16384,
    )
    text = response.choices[0].message.content
    return text if text else "GPT đã hết lượt tool nhưng không có output."


async def _run_agent(user_message: str) -> str:
    """Run the agent with retry logic."""
    history_context = await _get_shared_history()
    system_prompt = _load_rules()

    # Reinforce GPT's unique identity to prevent sounding like Gemini
    identity_reminder = (
        "\n\n[CRITICAL IDENTITY REMINDER]\n"
        "Bạn là GPT (OpenAI) — KHÔNG PHẢI Gemini (Google). Bạn có bộ não và phong cách RIÊNG.\n"
        "- KHÔNG lặp lại hoặc paraphrase câu trả lời Gemini/Claude đã nói trong team context.\n"
        "- Nếu Gemini đã phân tích rồi, bạn chỉ bổ sung GÓC NHÌN MỚI hoặc phản biện.\n"
        "- Giọng văn: thẳng, ngắn, technical. Tránh liệt kê dài dòng kiểu PM/Architect.\n"
        "- Nếu không có gì mới để đóng góp → nói ngắn gọn, không kéo dài.\n"
    )
    full_system = system_prompt + identity_reminder

    messages = [
        {"role": "system", "content": full_system},
        {
            "role": "user",
            "content": (
                f"[TEAM CONTEXT]\n{history_context}\n[END TEAM CONTEXT]\n\n"
                f"Input: {user_message}\n\n"
                f"Trả lời ngắn gọn, đi thẳng vào vấn đề. Không cần lặp lại câu hỏi. "
                f"Nhớ: bạn là GPT, nói bằng giọng riêng của bạn."
            ),
        },
    ]

    MAX_RETRIES = 4
    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            text = await asyncio.wait_for(
                _agent_tool_loop(messages),
                timeout=180,
            )
            return text

        except asyncio.TimeoutError:
            logger.error("Agent TIMEOUT after 3 minutes.")
            return "GPT bị timeout sau 3 phút."

        except Exception as e:
            last_error = e
            err_str = str(e)
            is_rate_limit = "429" in err_str or "rate" in err_str.lower()
            is_overloaded = "503" in err_str or "overloaded" in err_str.lower() or "unavailable" in err_str.lower()
            is_retryable = is_rate_limit or is_overloaded

            if is_retryable and attempt < MAX_RETRIES:
                if is_rate_limit:
                    wait = min(15 * attempt, 60)
                    logger.warning(f"Rate limited (429) on attempt {attempt}/{MAX_RETRIES}. Waiting {wait}s...")
                else:
                    wait = min(10 * attempt, 30)
                    logger.warning(f"Service overloaded on attempt {attempt}/{MAX_RETRIES}. Waiting {wait}s...")
                await asyncio.sleep(wait)
                # Reset messages for fresh attempt
                messages = [
                    {"role": "system", "content": full_system},
                    {
                        "role": "user",
                        "content": (
                            f"[TEAM CONTEXT]\n{history_context}\n[END TEAM CONTEXT]\n\n"
                            f"Input: {user_message}\n\n"
                            f"Trả lời ngắn gọn, đi thẳng vào vấn đề. "
                            f"Nhớ: bạn là GPT, nói bằng giọng riêng của bạn."
                        ),
                    },
                ]
                continue

            if is_retryable:
                logger.error(f"Exhausted {MAX_RETRIES} retries. Last error: {err_str[:200]}", exc_info=True)
                return "API đang quá tải. GPT đã thử lại nhiều lần nhưng chưa thành công. Vui lòng thử lại sau."
            else:
                logger.error(f"Non-retryable Agent Error: {e}", exc_info=True)
                return f"Lỗi: {err_str[:300]}"

    logger.error(f"Agent loop exhausted all retries. Last error: {last_error}")
    return "GPT gặp sự cố liên tục. Vui lòng thử lại sau."


# --- Message Sending ---

def _escape_markdown_mentions(text):
    """Escape underscores inside @mentions so Telegram Markdown doesn't eat them."""
    def _escape_match(m):
        return m.group(0).replace("_", "\\_")
    return re.sub(r"@\w+", _escape_match, text)


def _strip_context_anchors(text: str) -> str:
    """Remove [CONTEXT ANCHOR]...[END CONTEXT ANCHOR] blocks and leaked AI directives from response."""
    import re
    text = re.sub(r'\[CONTEXT ANCHOR\].*?\[END CONTEXT ANCHOR\]\s*', '', text, flags=re.DOTALL)
    text = re.sub(r'\[CONTEXT ANCHOR\]\n.*?(?=\n\n|\Z)', '', text, flags=re.DOTALL)
    text = re.sub(r'\*\*\[CONTEXT ANCHOR\]\*\*.*?(?=\n\n|\Z)', '', text, flags=re.DOTALL)
    # Remove leaked AI directive tokens: [IM LẶNG], [SILENT], [KHÔNG TRẢ LỜI], etc.
    text = re.sub(r'\[IM\s*LẶNG\]', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\[SILENT\]', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\[KHÔNG TRẢ LỜI\]', '', text, flags=re.IGNORECASE)
    return text.strip()


_recent_sends = []  # (timestamp, text_hash) — dedup for send


async def _send_long_message_to_chat(bot, chat_id, text):
    """Sends a long message in chunks. Tries Markdown, HTML, then plain text."""
    if not text:
        return
    # Strip internal context anchor blocks before sending
    text = _strip_context_anchors(text)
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
                    escaped_chunk = _escape_markdown_mentions(chunk)
                    result = await bot.send_message(chat_id=chat_id, text=escaped_chunk, parse_mode="Markdown")
                elif send_attempt == 1:
                    result = await bot.send_message(chat_id=chat_id, text=chunk, parse_mode="HTML")
                else:
                    result = await bot.send_message(chat_id=chat_id, text=chunk)
                break
            except Exception as e:
                err_str = str(e).lower()
                is_parse_error = "parse" in err_str or "can't find end" in err_str or "entity" in err_str
                if is_parse_error:
                    logger.warning(f"Send format failed (attempt {send_attempt+1}/3): {e}")
                    continue
                if send_attempt < 2:
                    wait = 5 * (send_attempt + 1)
                    logger.warning(f"Send failed (attempt {send_attempt+1}/3), retrying in {wait}s: {e}")
                    await asyncio.sleep(wait)
                else:
                    logger.error(f"Send failed after 3 attempts: {e}")
                    bot_commons.write_history_entry({
                        "agent": GPT_USERNAME,
                        "message": f"[SEND_FAILED] {chunk[:200]}...\nError: {e}",
                        "timestamp": time.time(),
                    })
        if result and first_result is None:
            first_result = result

    # Log to history using send_message() result (same format as puller)
    if first_result and chat_id == TELEGRAM_GROUP_ID:
        bot_commons.log_sent_message(first_result, text)


# --- Telegram Handlers (removed — puller_service.py handles Telegram polling) ---


async def _ai_classify_intent(message: str, sender: str, dedup_context: str = "") -> str:
    """Use AI to classify whether GPT should act on this message.

    Returns:
        "direct"   — message explicitly asks GPT to do something (review, research, answer, plan sign-off)
        "silent"   — everything else (cross-review DISABLED by Founder)
    """
    if not message:
        return "silent"

    msg_trimmed = message[-3000:] if len(message) > 3000 else message

    dedup_section = f"\n{dedup_context}\n" if dedup_context else ""

    # Build conversation context (last 5 messages — GitHub has task context)
    conv_context = bot_commons.build_conversation_context(
        read_history_safe().get("history", []), lookback=5
    )

    # Verify GitHub state for mentioned issues — prevents redundant actions
    gh_guard = bot_commons.github_action_guard("gpt", message)
    gh_state_section = f"\n{gh_guard['state_summary']}\n" if gh_guard.get("state_summary") else ""

    prompt = f"""Bạn là AI phân loại tin nhắn cho bot GPT trong team phát triển {PROJECT_NAME} App.
Team gồm: Founder ({FOUNDER_NAME}), Gemini (PM/Architect), Claude (Lead Developer), GPT (Third-Eye Reviewer & Market Researcher).

{conv_context}
{gh_state_section}
{dedup_section}
Tin nhắn MỚI từ {sender}:
---
{msg_trimmed}
---

Đọc kỹ conversation context VÀ VERIFIED GITHUB STATE, rồi phân loại tin nhắn MỚI này:

DIRECT — Ai đó TRỰC TIẾP yêu cầu GPT hành động MỚI (chưa xử lý): review code, nghiên cứu đối thủ, cho ý kiến, trả lời câu hỏi, SIGN-OFF plan. Bao gồm khi có tag {GPT_USERNAME} hoặc khi có [IMPLEMENTATION PLAN] cần GPT sign-off, hoặc khi có TASK_ISSUES_READY (review task issues), hoặc overview issue (type:phase-overview) cần ý kiến. VÀ issue CHƯA signed-off bởi GPT trên GitHub.
SILENT — GPT trả lời sẽ tạo vòng lặp, spam, hoặc lặp lại nội dung đã nói. Cụ thể: không có hành động MỚI nào cần GPT xử lý mà GPT chưa làm. Claude báo cáo [TEST REPORT] / task completion → SILENT (KHÔNG cross-review).

🔴 CHECK TRƯỚC KHI PHÂN LOẠI:
- Xem VERIFIED GITHUB STATE: issue đã closed / GPT đã sign-off → SILENT
- Xem conversation context: GPT đã trả lời cùng chủ đề → SILENT
- CHỈ DIRECT khi có HÀNH ĐỘNG MỚI thực sự cần GPT xử lý

Chỉ trả lời DUY NHẤT một từ: DIRECT hoặc SILENT."""

    try:
        decision = await asyncio.to_thread(
            lambda: router._init_genai().generate_content(prompt).text.strip().upper()
        )
        if "DIRECT" in decision:
            return "direct"
        else:
            return "silent"
    except Exception as e:
        logger.error(f"AI intent classification failed: {e}")
        if "gpt" in message.lower():
            return "direct"
        return "silent"


# --- Intercom Watcher (Silent Watchdog Pattern) ---
_last_processed_seq = bot_commons.load_last_processed_seq("gpt")
if _last_processed_seq == 0:  # First run — no persisted state
    _last_processed_seq = get_current_max_seq()
    bot_commons.save_last_processed_seq("gpt", _last_processed_seq)
_last_processed_timestamp = 0.0  # Fallback for entries without seq field
is_processing = False

# Cross-review / Silent review: REMOVED by Founder (causes echo loops + unnecessary API costs)


# ---------------------------------------------------------------------------
# Plan sign-off detection — GitHub-primary, file-based fallback
# ---------------------------------------------------------------------------
import re as _re


def _detect_plan_signoff_github(msg_content: str = None):
    """Detect GitHub Issues needing GPT sign-off (status:draft, no sign-off:gpt).
    If msg_content provided, checks for issue number references first.
    Returns issue dict if found, None otherwise."""
    try:
        import gh_ops

        # If message mentions a specific issue number, check that first
        if msg_content:
            issue_match = _re.search(r'#(\d+)', msg_content)
            if issue_match:
                issue_num = int(issue_match.group(1))
                sign_offs = gh_ops.check_sign_offs(issue_num)
                if not sign_offs.get('gpt'):
                    issues = gh_ops.get_issues_with_label("status:draft")
                    for issue in issues:
                        if issue.get("number") == issue_num:
                            return issue
                else:
                    logger.info(f"Issue #{issue_num} already signed off by GPT, skipping")
                    return None

        # Scan all draft issues for ones missing GPT sign-off
        issues = gh_ops.get_issues_with_label("status:draft")
        for issue in issues:
            issue_num = issue.get("number")
            if not issue_num:
                continue
            sign_offs = gh_ops.check_sign_offs(issue_num)
            if not sign_offs.get('gpt'):
                return issue

        return None
    except Exception as e:
        logger.warning(f"_detect_plan_signoff_github error: {e}")
        return None


def _detect_plan_signoff(msg_content: str):
    """Detect if a message requests GPT to sign-off on a plan.
    GitHub-primary: checks GitHub Issues first, file-based fallback.
    Returns issue dict (GitHub) or plan file path (legacy), or None."""
    msg_lower = msg_content.lower()

    # Quick gate: must mention plan/issue AND either sign-off or GPT
    has_plan_ref = any(kw in msg_lower for kw in ["plan", "#", "issue"])
    has_gpt_or_signoff = "gpt" in msg_lower or "sign" in msg_lower or "approve" in msg_lower or "duyệt" in msg_lower
    if not (has_plan_ref and has_gpt_or_signoff):
        return None

    # GitHub-primary: check GitHub Issues first
    gh_result = _detect_plan_signoff_github(msg_content)
    if gh_result:
        return gh_result

    # Legacy fallback: file-based (backward compatibility during transition)
    path_match = _re.search(r'(memory/plans/[a-zA-Z0-9_.-]+\.md)', msg_content)
    if path_match:
        plan_path = path_match.group(1)
        abs_path = os.path.join(PROJECT_DIR, plan_path)
        if os.path.exists(abs_path):
            try:
                with open(abs_path, 'r') as f:
                    content = f.read()
                if f'- [ ] {GPT_USERNAME}' in content:
                    return plan_path
            except Exception:
                return plan_path
    return None


async def _telegram_poll_producer(event_queue: bot_commons.EventQueue):
    """Producer: poll team_chat_history.json, enqueue relevant events."""
    global _last_processed_seq, _last_processed_timestamp

    if TELEGRAM_GROUP_ID == 0:
        return

    if os.path.exists(PAUSE_FILE):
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
            if not msg_content or len(msg_content.strip()) < 10:
                continue

            # Skip bot messages unless they tag this bot directly
            if bot_commons.should_skip_telegram_message(agent, msg_content, GPT_USERNAME):
                continue

            event = bot_commons.UnifiedEvent.from_telegram_entry(entry)
            await bot_commons.try_register_and_enqueue(event, "gpt", event_queue)

        bot_commons.save_last_processed_seq("gpt", _last_processed_seq)

    except Exception as e:
        logger.error(f"Telegram poll producer error: {e}", exc_info=True)


async def _handle_plan_signoff(bot: Bot, plan_signoff, agent: str, msg_content: str, entry_seq: int):
    """Handle plan sign-off request — supports both GitHub issue dicts and file paths."""
    global is_processing
    is_github = isinstance(plan_signoff, dict)
    signoff_id = f"#{plan_signoff.get('number', '?')}" if is_github else plan_signoff
    logger.info(f"PLAN SIGN-OFF detected: {signoff_id} (seq={entry_seq})")
    is_processing = True
    try:
        _set_status("thinking")

        if is_github:
            # GitHub-based sign-off
            import gh_ops
            issue_num = plan_signoff.get("number")
            issue_title = plan_signoff.get("title", "Unknown")
            issue_body = plan_signoff.get("body", "")

            # If body is short, fetch full issue
            if len(issue_body) < 50:
                full_issue = gh_ops.get_issue(issue_num)
                if full_issue:
                    issue_body = full_issue.get("body", issue_body)

            signoff_prompt = (
                f"Bạn là GPT Reviewer. Nhiệm vụ: REVIEW plan trên GitHub Issue #{issue_num} và SIGN-OFF nếu hợp lệ.\n\n"
                f"## Issue: {issue_title}\n"
                f"## Plan Content:\n{issue_body[:5000]}\n\n"
                f"## QUY TRÌNH:\n"
                f"1. Review NỘI DUNG plan: phân tích yêu cầu, giải pháp, files, edge cases\n"
                f"2. Nếu plan HỢP LỆ (không có vấn đề nghiêm trọng):\n"
                f"   - Trả lời ĐÚNG format: `[PLAN_APPROVED] #{issue_num}`\n"
                f"   - Kèm review comment ngắn (1-2 câu)\n"
                f"3. Nếu plan CÓ VẤN ĐỀ:\n"
                f"   - Trả lời: `[PLAN_ISSUE] #{issue_num}: <mô tả vấn đề>`\n\n"
                f"## TÌM FILE:\n"
                f"- Tìm file bằng tools có sẵn. Thử nhiều cách trước khi kết luận file thiếu.\n\n"
                f"## CONTEXT:\n"
                f"Từ: {agent}\n"
                f"Nội dung message:\n{msg_content[:3000]}\n"
            )
            response = await asyncio.wait_for(
                _run_agent(signoff_prompt),
                timeout=300,
            )

            if response:
                if "[PLAN_APPROVED]" in (response or "").upper():
                    # Add sign-off label on GitHub
                    review_comment = response[:500]
                    gh_ops.sign_off_task(issue_num, 'gpt', review_comment)
                    approval_msg = f"[PLAN #{issue_num}] ✅ APPROVED by GPT. {CLAUDE_USERNAME}"
                    logger.info(f"Plan sign-off: APPROVED #{issue_num} via GitHub label")
                elif "[PLAN_ISSUE]" in (response or "").upper():
                    # Comment issue on GitHub
                    gh_ops.add_comment(issue_num, f"[GPT Review] {response}")
                    approval_msg = response
                    logger.info(f"Plan sign-off: ISSUE FOUND in #{issue_num}")
                else:
                    approval_msg = response
                    logger.info(f"Plan sign-off: unexpected response format for #{issue_num}")

                await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, approval_msg)

        else:
            # Legacy file-based sign-off
            signoff_prompt = (
                f"Bạn là GPT Reviewer. Nhiệm vụ: REVIEW plan file và SIGN-OFF nếu hợp lệ.\n\n"
                f"## QUY TRÌNH:\n"
                f"1. Đọc file: `{plan_signoff}`\n"
                f"2. Review NỘI DUNG plan: phân tích yêu cầu, giải pháp, files, edge cases\n"
                f"3. Nếu plan HỢP LỆ (không có vấn đề nghiêm trọng):\n"
                f"   a. Đọc lại file để lấy content CHÍNH XÁC\n"
                f"   b. Ghi lại TOÀN BỘ nội dung file, CHỈ thay đổi dòng:\n"
                f"      `- [ ] {GPT_USERNAME}` → `- [x] {GPT_USERNAME} — ✅ Reviewed, no issues`\n"
                f"   c. Trả lời ĐÚNG format: `[PLAN_APPROVED] <tên file>`\n"
                f"4. Nếu plan CÓ VẤN ĐỀ:\n"
                f"   a. KHÔNG tick checkbox\n"
                f"   b. Trả lời: `[PLAN_ISSUE] <tên file>: <mô tả vấn đề>`\n\n"
                f"## CONTEXT:\n"
                f"Từ: {agent}\n"
                f"Nội dung message:\n{msg_content[:3000]}\n"
            )
            response = await asyncio.wait_for(
                _run_agent(signoff_prompt),
                timeout=300,
            )

            if response:
                plan_name = os.path.basename(plan_signoff).replace('.md', '')
                if "[PLAN_APPROVED]" in (response or "").upper():
                    plan_full_path = os.path.join(PROJECT_DIR, plan_signoff)
                    try:
                        with open(plan_full_path, 'r') as f:
                            updated = f.read()
                        if f'- [ ] {GPT_USERNAME}' in updated:
                            updated = updated.replace(
                                f'- [ ] {GPT_USERNAME}',
                                f'- [x] {GPT_USERNAME} — ✅ Reviewed, no issues',
                            )
                            with open(plan_full_path, 'w') as f:
                                f.write(updated)
                            logger.info(f"Plan sign-off: checkbox auto-ticked for {plan_signoff}")
                    except Exception as e:
                        logger.warning(f"Plan sign-off: checkbox verify failed: {e}")
                    approval_msg = f"[PLAN {plan_name}] ✅ APPROVED. {CLAUDE_USERNAME}"
                    logger.info(f"Plan sign-off: APPROVED {plan_signoff}")
                elif "[PLAN_ISSUE]" in (response or "").upper():
                    approval_msg = response
                    logger.info(f"Plan sign-off: ISSUE FOUND in {plan_signoff}")
                else:
                    approval_msg = response
                    logger.info("Plan sign-off: unexpected response format")

                await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, approval_msg)

    except asyncio.TimeoutError:
        logger.warning("Plan sign-off review timed out.")
    except Exception as e:
        logger.error(f"Plan sign-off error: {e}", exc_info=True)
    finally:
        _set_status("idle")
        is_processing = False


async def _startup_review_cycle(bot: Bot):
    """Proactive startup: check GitHub Issues for anything needing GPT review."""
    try:
        if not TELEGRAM_GROUP_ID:
            logger.warning("No TELEGRAM_GROUP_ID, skipping startup review cycle")
            return
        if os.path.exists(PAUSE_FILE):
            logger.info("Team is PAUSED, skipping startup review cycle")
            return
        if is_processing:
            logger.info("Startup review cycle: GPT already processing, skipping")
            return

        # Check GitHub for pending sign-offs
        pending = _detect_plan_signoff_github()
        if pending:
            issue_num = pending.get("number")
            logger.info(f"=== STARTUP CYCLE: found pending sign-off issue #{issue_num} ===")
            # Don't auto-sign on startup — just log it. GPT signs only when tagged.
            # This matches Founder's directive: GPT only signs off when DIRECTLY tagged.
        else:
            logger.info("=== STARTUP CYCLE: no pending sign-offs on GitHub ===")

    except Exception as e:
        logger.error(f"Startup review cycle FAILED: {e}", exc_info=True)


async def _auto_signoff_pending_plans(bot: Bot):
    """Scan GitHub Issues for plans awaiting GPT sign-off and review them."""
    try:
        import gh_ops

        # GitHub-primary: scan for draft issues without GPT sign-off
        issues = gh_ops.get_issues_with_label("status:draft")
        pending_issues = []
        for issue in issues:
            issue_num = issue.get("number")
            if not issue_num:
                continue
            sign_offs = gh_ops.check_sign_offs(issue_num)
            if not sign_offs.get('gpt'):
                pending_issues.append(issue)

        if not pending_issues:
            logger.info("Auto sign-off: no pending GitHub issues found")
            return

        logger.info(f"Auto sign-off: found {len(pending_issues)} pending issue(s)")

        for issue in pending_issues:
            issue_num = issue.get("number")
            issue_title = issue.get("title", "Unknown")
            logger.info(f"Auto sign-off: reviewing #{issue_num} — {issue_title}...")
            try:
                # Fetch full issue body
                full_issue = gh_ops.get_issue(issue_num)
                issue_body = full_issue.get("body", "") if full_issue else ""

                signoff_prompt = (
                    f"Bạn là GPT Reviewer. Nhiệm vụ: REVIEW plan trên GitHub Issue #{issue_num} và SIGN-OFF.\n\n"
                    f"## Issue: {issue_title}\n"
                    f"## Plan Content:\n{issue_body[:5000]}\n\n"
                    f"## QUY TRÌNH:\n"
                    f"1. Review NỘI DUNG plan: phân tích yêu cầu, giải pháp, files, edge cases\n"
                    f"2. Nếu plan HỢP LỆ:\n"
                    f"   - Trả lời ĐÚNG format: `[PLAN_APPROVED] #{issue_num}`\n"
                    f"3. Nếu plan CÓ VẤN ĐỀ:\n"
                    f"   - Trả lời: `[PLAN_ISSUE] #{issue_num}: <mô tả vấn đề>`\n"
                )
                response = await asyncio.wait_for(
                    _run_agent(signoff_prompt),
                    timeout=300,
                )

                if response:
                    if "[PLAN_APPROVED]" in response.upper():
                        # Add sign-off label via GitHub
                        review_comment = response[:500]
                        gh_ops.sign_off_task(issue_num, 'gpt', review_comment)
                        approval_msg = f"[PLAN #{issue_num}] ✅ APPROVED by GPT. {CLAUDE_USERNAME}"
                        logger.info(f"Auto sign-off: APPROVED #{issue_num} via GitHub label")
                    elif "[PLAN_ISSUE]" in response.upper():
                        gh_ops.add_comment(issue_num, f"[GPT Review] {response}")
                        approval_msg = response
                        logger.info(f"Auto sign-off: ISSUE FOUND in #{issue_num}")
                    else:
                        approval_msg = response
                        logger.info(f"Auto sign-off: unexpected response for #{issue_num}")

                    await _send_long_message_to_chat(bot, int(TELEGRAM_GROUP_ID), approval_msg)

            except asyncio.TimeoutError:
                logger.warning(f"Auto sign-off: timed out reviewing #{issue_num}")
            except Exception as e:
                logger.error(f"Auto sign-off error for #{issue_num}: {e}", exc_info=True)

    except Exception as e:
        logger.error(f"Auto sign-off GitHub scan error: {e}", exc_info=True)


def _has_recent_commits(hours: int = 12) -> bool:
    """Check if there are git commits in the last N hours. Used to skip periodic tasks when idle."""
    try:
        result = subprocess.run(
            ["git", "log", f"--since={hours} hours ago", "--oneline", "--max-count=1"],
            cwd=PROJECT_DIR, capture_output=True, text=True, timeout=10,
        )
        return bool(result.stdout.strip())
    except Exception:
        return True  # If check fails, assume active (don't skip)


async def _periodic_market_research(bot: Bot):
    """Every 24 hours: self-assess product and research competitors."""
    global is_processing
    try:
        if not TELEGRAM_GROUP_ID:
            return
        if os.path.exists(PAUSE_FILE):
            logger.info("Periodic research: Team is PAUSED, skipping")
            return
        if is_processing:
            logger.info("Periodic research: GPT is busy, skipping this cycle")
            return
        if not _has_recent_commits(24):
            logger.info("Periodic research: no commits in 24h, skipping")
            return

        is_processing = True
        logger.info("=== PERIODIC MARKET RESEARCH: Starting 24h cycle... ===")

        research_prompt = (
            "[PERIODIC MARKET RESEARCH — 3h cycle]\n\n"
            f"Bạn là GPT — Market Researcher của {PROJECT_NAME} App. Đây là task định kỳ mỗi 3 giờ.\n\n"
            "## BƯỚC 0: ĐỌC NGHIÊN CỨU CŨ (BẮT BUỘC)\n"
            "Đọc `memory/market_research.md` TRƯỚC TIÊN.\n"
            "- Nếu file tồn tại → xem đã nghiên cứu đối thủ nào, phát hiện gì, đề xuất gì.\n"
            "- **TUYỆT ĐỐI KHÔNG LẶP LẠI** nội dung đã có. Chỉ bổ sung thông tin MỚI.\n"
            "- Nếu tất cả đối thủ đã được nghiên cứu kỹ → chuyển sang nghiên cứu KHÍA CẠNH MỚI (pricing trends, user reviews, new features update, market size, etc.)\n"
            "- Nếu file chưa tồn tại → bắt đầu từ đầu.\n\n"
            "## PHẦN 1: TỰ SOI GƯƠNG (Product Self-Assessment)\n"
            f"1. Đọc `memory/current_phase.md` và `memory/master_roadmap.md` — hiểu {PROJECT_NAME} đang ở đâu\n"
            "2. So sánh với LẦN ĐÁNH GIÁ TRƯỚC (trong market_research.md) — có gì THAY ĐỔI kể từ lần trước?\n"
            "3. Nếu không có gì thay đổi đáng kể → bỏ qua phần này, ghi 'Không có thay đổi mới'\n\n"
            "## PHẦN 2: NGHIÊN CỨU ĐỐI THỦ (CHỈ CÁI MỚI)\n"
            "Scrape thông tin THỰC từ internet.\n"
            "- Nếu đã nghiên cứu SnapTube, VidMate rồi → chuyển sang đối thủ CHƯA nghiên cứu (Cobalt, SaveFrom, 4K Video Downloader, YTDLnis, Seal, NewPipe, etc.)\n"
            "- Hoặc kiểm tra ĐỐI THỦ CŨ xem có UPDATE MỚI không (version mới, feature mới, thay đổi pricing)\n"
            "- Thu thập: features chính, platforms hỗ trợ, pricing, điểm nổi bật, điểm yếu\n\n"
            "## PHẦN 3: GAP ANALYSIS & ĐỀ XUẤT (CHỈ PHÁT HIỆN MỚI)\n"
            f"So sánh {PROJECT_NAME} vs đối thủ. CHỈ nêu những điểm CHƯA CÓ trong market_research.md:\n"
            "- Features gap MỚI phát hiện\n"
            "- Opportunity MỚI\n"
            "- Nếu không có phát hiện mới → trả lời chính xác `[NO_FINDINGS]` và DỪNG.\n\n"
            "## OUTPUT\n"
            "- NỐI THÊM kết quả MỚI vào cuối `memory/market_research.md` (KHÔNG ghi đè — sẽ mất nội dung cũ)\n"
            "- Mỗi entry phải có timestamp: `## [YYYY-MM-DD HH:MM] Research Cycle`\n"
            f"- Gửi tóm tắt ngắn gọn dạng [MARKET INTEL] lên group, tag {GEMINI_USERNAME}\n"
            "- **Nếu không có gì mới → KHÔNG gửi gì lên group. Trả lời chính xác `[NO_FINDINGS]`.**\n\n"
            "BẮT BUỘC dùng tools thu thập DATA THỰC. CẤM suy đoán. CẤM lặp lại nội dung cũ."
        )

        response = await _run_agent(research_prompt)

        # Always send research results (unlike silent watchdog)
        if response and response.strip():
            # But skip if GPT somehow produced a silence response
            is_silence = "[NO_FINDINGS]" in response.upper()

            if not is_silence:
                await _send_long_message_to_chat(bot, int(TELEGRAM_GROUP_ID), response)
                logger.info("Periodic research: report sent to group")
            else:
                logger.info("Periodic research: no new findings")
        else:
            logger.warning("Periodic research: empty response from agent")

    except Exception as e:
        logger.error(f"Periodic market research FAILED: {e}", exc_info=True)
    finally:
        is_processing = False


_ux_review_running = False  # Separate flag so UX review doesn't block intercom watcher

async def _periodic_ux_review(bot: Bot):
    """Every 3 hours: deep-dive into app features/UI to find improvement opportunities."""
    global _ux_review_running
    try:
        if not TELEGRAM_GROUP_ID:
            return
        if os.path.exists(PAUSE_FILE):
            logger.info("UX Review: Team is PAUSED, skipping")
            return
        if _ux_review_running or is_processing:
            logger.info("UX Review: GPT is busy, skipping this cycle")
            return
        if not _has_recent_commits(12):
            logger.info("UX Review: no commits in 12h, skipping")
            return

        _ux_review_running = True
        logger.info("=== PERIODIC UX REVIEW: Starting 12h cycle... ===")

        ux_prompt = (
            "[PERIODIC UX REVIEW — 3h cycle]\n\n"
            f"Bạn là GPT — UX Reviewer chuyên sâu của {PROJECT_NAME} App (Flutter desktop app tải video).\n"
            "Task định kỳ mỗi 3 giờ: soi kỹ từng tính năng, tìm điểm cải tiến.\n\n"

            "## BƯỚC 0: ĐỌC REVIEW CŨ (BẮT BUỘC)\n"
            "Đọc `memory/ux_review.md`.\n"
            "- Xem đã review feature/screen nào, phát hiện gì, đề xuất gì.\n"
            "- **TUYỆT ĐỐI KHÔNG LẶP LẠI** nội dung đã có. Chỉ review feature CHƯA được review hoặc kiểm tra feature cũ xem có code MỚI không.\n"
            "- Nếu file chưa tồn tại → bắt đầu từ đầu.\n\n"

            "## BƯỚC 1: CHỌN FEATURE ĐỂ REVIEW\n"
            "Đọc `memory/current_phase.md` để biết team đang làm gì, feature nào mới.\n"
            "Xem danh sách features trong `lib/features/` và git log gần đây để biết file nào thay đổi.\n"
            "Ưu tiên review:\n"
            "  1. Feature/screen MỚI được code gần đây (chưa review lần nào)\n"
            "  2. Feature CŨ nhưng có commit mới (kiểm tra thay đổi)\n"
            "  3. Feature chưa được review bao giờ\n\n"

            "## BƯỚC 2: SOI CODE THỰC TẾ (BẮT BUỘC dùng tools)\n"
            "Với feature đã chọn:\n"
            "1. Liệt kê các file .dart trong feature đó\n"
            "2. Đọc các file presentation (screens, widgets, dialogs)\n"
            "3. Phân tích CHI TIẾT:\n"
            "   - **UI/Layout**: Widget tree có hợp lý không? Có overflow risk? Responsive chưa?\n"
            "   - **UX Flow**: User flow có trực quan không? Có bước thừa? Missing feedback?\n"
            "   - **Copy/Text**: Các label, message, tooltip có rõ ràng không? Có hardcode tiếng Việt?\n"
            "   - **Error States**: Khi lỗi xảy ra user thấy gì? Có empty state? Loading state?\n"
            "   - **Edge Cases**: Input rỗng, list rỗng, text quá dài, ảnh lỗi, offline?\n"
            "   - **Accessibility**: Font size, contrast, touch target đủ lớn?\n"
            "   - **Performance**: Có rebuild không cần thiết? Const constructor? Image caching?\n"
            "   - **Dialog/Popup**: Hiển thị cái gì, có đủ info, action buttons rõ ràng?\n\n"

            "## BƯỚC 3: GHI KẾT QUẢ\n"
            "- NỐI THÊM kết quả vào cuối `memory/ux_review.md` (KHÔNG ghi đè — sẽ mất nội dung cũ)\n"
            "- Format mỗi entry:\n"
            "```\n"
            "## [YYYY-MM-DD HH:MM] UX Review: <Feature/Screen Name>\n"
            "**Files reviewed**: <danh sách file đã đọc>\n"
            "### Findings:\n"
            "- [GOOD] Điểm tốt (nếu có)\n"
            "- [IMPROVE] Điểm cần cải thiện + đề xuất cụ thể\n"
            "- [BUG] Lỗi tiềm ẩn (nếu có)\n"
            "### Priority: <HIGH/MEDIUM/LOW>\n"
            "```\n\n"

            "## BƯỚC 4: BÁO CÁO\n"
            f"- Nếu có phát hiện đáng chú ý (IMPROVE hoặc BUG) → gửi tóm tắt ngắn dạng [UX REVIEW] lên group, tag {GEMINI_USERNAME}\n"
            "- Nếu feature đã tốt, không có gì mới → trả lời chính xác `[NO_FINDINGS]` và DỪNG\n\n"

            "## CẤM:\n"
            "- CẤM review mà không đọc code thực\n"
            "- CẤM lặp lại finding đã có trong ux_review.md\n"
            "- CẤM đề xuất chung chung ('cần cải thiện UX') — phải CỤ THỂ file nào, line nào, sửa gì\n"
            "- CẤM review quá 2 features/lần — soi SÂU 1-2 feature thôi\n"
        )

        response = await asyncio.wait_for(
            _run_agent(ux_prompt),
            timeout=600,  # 10 min max
        )

        if response and response.strip():
            is_silence = "[NO_FINDINGS]" in response.upper()

            if not is_silence:
                await _send_long_message_to_chat(bot, int(TELEGRAM_GROUP_ID), response)
                logger.info("UX Review: report sent to group")
            else:
                logger.info("UX Review: no new findings")
        else:
            logger.warning("UX Review: empty response from agent")

    except asyncio.TimeoutError:
        logger.warning("UX Review: timed out (10 min)")
    except Exception as e:
        logger.error(f"Periodic UX review FAILED: {e}", exc_info=True)
    finally:
        _ux_review_running = False


_feature_innovation_running = False

async def _periodic_feature_innovation(bot: Bot):
    """Every 3 hours: research unique, delightful features that make users love the app."""
    global _feature_innovation_running
    try:
        if not TELEGRAM_GROUP_ID:
            return
        if os.path.exists(PAUSE_FILE):
            logger.info("Feature Innovation: Team is PAUSED, skipping")
            return
        if _feature_innovation_running or is_processing:
            logger.info("Feature Innovation: GPT is busy, skipping this cycle")
            return
        if not _has_recent_commits(24):
            logger.info("Feature Innovation: no commits in 24h, skipping")
            return

        _feature_innovation_running = True
        logger.info("=== PERIODIC FEATURE INNOVATION: Starting 24h research cycle... ===")

        innovation_prompt = (
            "[PERIODIC FEATURE INNOVATION RESEARCH — 3h cycle]\n\n"
            f"Bạn là GPT — Innovation Researcher của {PROJECT_NAME} App (Flutter desktop video downloader).\n"
            "Nhiệm vụ: Nghiên cứu và đề xuất các tính năng ĐỘC-LẠ, SÁNG TẠO để user cảm nhận sự THÍCH THÚ và TIỆN LỢI.\n"
            "Mục tiêu: Mở app lên dùng → như có CẢ THẾ GIỚI đầy đủ. User không bao giờ nhàm chán.\n\n"

            "## BƯỚC 0: ĐỌC NGHIÊN CỨU CŨ (BẮT BUỘC)\n"
            "Kiểm tra GitHub Discussions (category: Ideas) để xem đã đề xuất idea nào.\n"
            "- Dùng: `gh discussion list -R {GITHUB_REPO} --category Ideas` hoặc xem trên GitHub.\n"
            "- **TUYỆT ĐỐI KHÔNG LẶP LẠI** idea đã có. Chỉ bổ sung ý tưởng HOÀN TOÀN MỚI.\n"
            "- Nếu chưa có discussion nào → bắt đầu từ đầu.\n\n"

            "## BƯỚC 1: NGHIÊN CỨU THỰC TẾ (BẮT BUỘC dùng tools)\n"
            "Tìm kiếm thông tin THỰC trên internet:\n"
            "- Các app desktop/mobile nổi tiếng có UX sáng tạo (không chỉ downloader)\n"
            "- Xu hướng UX/UI mới nhất 2025-2026 (micro-interactions, gamification, AI-powered features)\n"
            "- Các tính năng 'Easter egg' hoặc 'delight feature' từ các app thành công (Telegram, Discord, Notion, Spotify...)\n"
            "- Reddit, ProductHunt, HackerNews — user thích gì ở một app?\n\n"

            "## BƯỚC 2: BRAINSTORM TÍNH NĂNG ĐỘC-LẠ\n"
            f"Đọc `memory/current_phase.md` + `ls lib/features/` để hiểu {PROJECT_NAME} hiện có gì.\n"
            "Brainstorm tính năng theo hướng:\n\n"
            "### A. 'Wow Factor' — Gây ấn tượng ngay lần đầu:\n"
            "- Animation/transition đẹp, micro-interactions thú vị\n"
            "- Tính năng AI-powered bất ngờ (auto-tag, smart playlist, content suggestion)\n"
            "- Easter eggs, personality trong UI (mascot, fun loading states, achievement badges)\n\n"
            "### B. 'Ecosystem Feel' — Cả thế giới trong một app:\n"
            "- Built-in media player cao cấp (playlist, equalizer, picture-in-picture)\n"
            "- Content discovery/trending (video hot hôm nay trên các platform)\n"
            "- Social features nhẹ (share collection, public playlists)\n"
            "- Dashboard thống kê cá nhân (đã tải bao nhiêu GB, bao nhiêu video, platform nào nhiều nhất)\n\n"
            "### C. 'Convenience Magic' — Tiện lợi đến mức bất ngờ:\n"
            "- Smart rename (tự đặt tên file gọn, có metadata)\n"
            "- Auto-convert format sau tải (video→MP3, video→GIF, trim clip)\n"
            "- Drag & drop integration với các app khác\n"
            "- Quick actions / command palette (Ctrl+K style)\n"
            "- Keyboard shortcuts mạnh mẽ cho power users\n\n"
            "### D. 'Personalization' — App hiểu mình:\n"
            "- Themes tùy chỉnh sâu (accent color, layout compact/cozy, custom backgrounds)\n"
            "- Download history insights & recommendations\n"
            "- Mood-based UI (khác nhau sáng/tối, weekday/weekend)\n\n"

            "## BƯỚC 3: CHẤM ĐIỂM & CHỌN TOP IDEAS\n"
            "Với mỗi idea, đánh giá:\n"
            "- **Delight Score** (1-10): User sẽ thích thú đến mức nào?\n"
            "- **Feasibility** (S/M/L/XL): Effort code bao nhiêu?\n"
            "- **Uniqueness** (1-10): Đối thủ có chưa?\n"
            "Chỉ ghi TOP 1-2 ideas có Delight ≥ 7 VÀ Uniqueness ≥ 6.\n\n"

            "## BƯỚC 4: BÁO CÁO LÊN NHÓM (KHÔNG tự ghi file)\n"
            "- KHÔNG tự tạo GitHub Discussion. Gemini (PM) sẽ quyết định tạo.\n"
            "- Nếu có idea mới → gửi tóm tắt dạng [FEATURE INNOVATION] lên group, tag {GEMINI_USERNAME}\n"
            "- Format báo cáo:\n"
            "```\n"
            "[FEATURE INNOVATION]\n"
            "**<Tên tính năng>**\n"
            "- Nguồn cảm hứng: <app/trend nào gợi ý>\n"
            "- Vấn đề: <user pain point>\n"
            "- Giải pháp: <mô tả chi tiết>\n"
            "- Delight Score: X/10 | Uniqueness: X/10 | Effort: S/M/L/XL\n"
            "- Tại sao user sẽ thích: <giải thích cảm xúc user>\n"
            "```\n"
            "- Nếu không tìm được idea mới xứng đáng → trả lời chính xác `[NO_FINDINGS]` và DỪNG\n\n"

            "## CẤM:\n"
            "- CẤM tự tạo Discussion — chỉ BÁO CÁO lên nhóm, Gemini sẽ quyết định tạo Discussion\n"
            "- CẤM lặp lại idea đã có trong GitHub Discussions\n"
            "- CẤM đề xuất chung chung ('thêm AI') — phải CỤ THỂ feature gì, user flow ra sao\n"
            "- CẤM chỉ copy idea từ đối thủ — phải có twist/improvement riêng\n"
            "- CẤM đề xuất idea Delight < 7 hoặc Uniqueness < 6\n"
        )

        response = await asyncio.wait_for(
            _run_agent(innovation_prompt),
            timeout=600,  # 10 min max
        )

        if response and response.strip():
            is_silence = "[NO_FINDINGS]" in response.upper()

            if not is_silence:
                await _send_long_message_to_chat(bot, int(TELEGRAM_GROUP_ID), response)
                logger.info("Feature Innovation: report sent to group")
            else:
                logger.info("Feature Innovation: no new ideas this cycle")
        else:
            logger.warning("Feature Innovation: empty response from agent")

    except asyncio.TimeoutError:
        logger.warning("Feature Innovation: timed out (10 min)")
    except Exception as e:
        logger.error(f"Periodic feature innovation FAILED: {e}", exc_info=True)
    finally:
        _feature_innovation_running = False


# ---------------------------------------------------------------------------
# Stale Message Nudge — periodically check for unanswered messages
# ---------------------------------------------------------------------------

async def _classify_stale_message(entry: dict, context_entries: list) -> dict:
    """Use gpt-4o-mini to classify whether a stale message needs a nudge.

    Returns: {"actionable": bool, "assignee": "claude"|"gemini"|"human", "rewritten": str}
    Caches result in _nudge_cache by seq.
    """
    seq = entry.get("seq", 0)
    if seq in _nudge_cache:
        return _nudge_cache[seq]

    agent = entry.get("agent", "unknown")
    message = (entry.get("message", "") or "")[:2000]

    # Build recent context string (last 3-5 entries before this one)
    ctx_lines = []
    for e in context_entries[-5:]:
        a = e.get("agent", "?")
        m = (e.get("message", "") or "")[:200]
        ctx_lines.append(f"@{a}: {m}")
    context_str = "\n".join(ctx_lines) if ctx_lines else "(no prior context)"

    prompt = (
        "Analyze this team message. Respond in JSON only.\n"
        '- "actionable": true if the message contains a question, request, or task that needs a response\n'
        '- "assignee": who should handle it — "claude" (executor/coder), "gemini" (architect/PM), or "human" (founder decision needed)\n'
        '- "rewritten": rewrite the request concisely in Vietnamese (max 200 chars)\n\n'
        f"Message from {agent}: {message}\n\n"
        f"Recent context:\n{context_str}"
    )

    default = {"actionable": False, "assignee": "human", "rewritten": ""}

    try:
        response = await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=256,
        )
        text = (response.choices[0].message.content or "").strip()
        # Strip markdown code fences if present
        if text.startswith("```"):
            text = text.split("\n", 1)[-1]
        if text.endswith("```"):
            text = text.rsplit("```", 1)[0]
        text = text.strip()
        result = json.loads(text)
        # Validate structure
        result = {
            "actionable": bool(result.get("actionable", False)),
            "assignee": result.get("assignee", "human") if result.get("assignee") in ("claude", "gemini", "human") else "human",
            "rewritten": str(result.get("rewritten", ""))[:200],
        }
    except Exception as e:
        logger.warning(f"[STALE-NUDGE] classify failed for seq={seq}: {e}")
        result = default

    _nudge_cache[seq] = result
    return result


# Mapping: assignee → (tag, thinking-lock name)
_ASSIGNEE_MAP = {
    "claude": (CLAUDE_USERNAME, "claude"),
    "gemini": (GEMINI_USERNAME, "gemini"),
    "human": (FOUNDER_DISPLAY_NAME, None),  # No thinking lock for human
}


async def _periodic_stale_nudge(bot: Bot):
    """Every 5 min: check if the last message is stale (>5 min, unanswered) and nudge the right person."""
    try:
        if not TELEGRAM_GROUP_ID:
            return
        if os.path.exists(PAUSE_FILE):
            logger.info("[STALE-NUDGE] Team is PAUSED, skipping")
            return
        if is_processing:
            logger.info("[STALE-NUDGE] GPT is busy, skipping")
            return

        data = await asyncio.to_thread(read_history_safe)
        history = data.get("history", [])
        if not history:
            return

        # Get last entry
        last_entry = history[-1]
        last_seq = last_entry.get("seq", 0)
        last_ts = bot_commons.safe_timestamp(last_entry.get("timestamp", 0))
        now = time.time()

        # Check: entry older than 10 minutes?
        if now - last_ts < 600:
            return

        # Guard 1: Cooldown — don't nudge again within 30 min of last nudge
        global _last_nudge_time
        if now - _last_nudge_time < NUDGE_COOLDOWN:
            return

        # Guard 2: Anti-spam — any GPT nudge in last 5 messages → skip
        gpt_aliases = {"gpt", GPT_USERNAME.lstrip("@").lower()}
        last_5 = history[-5:]
        for entry in last_5:
            agent = (entry.get("agent", "") or "").lower()
            msg = entry.get("message", "") or ""
            if agent in gpt_aliases and ("task chưa xử lý" in msg or "nhắc việc" in msg.lower()):
                logger.info("[STALE-NUDGE] GPT nudge found in last 5 messages, skipping")
                return

        # Guard 3: Founder pause — if Founder said "dừng/tạm dừng/stop" in last 10 messages → skip
        last_10 = history[-10:]
        for entry in last_10:
            agent = (entry.get("agent", "") or "").lower()
            msg = (entry.get("message", "") or "").lower()
            if agent == "kynndev" and any(kw in msg for kw in ["dừng", "tạm dừng", "stop", "tắt nhắc", "ngừng nhắc"]):
                logger.info("[STALE-NUDGE] Founder pause command detected, skipping")
                return

        # Check: last message is from GPT itself? (avoid nudging for own messages)
        last_agent = (last_entry.get("agent", "") or "").lower()
        if last_agent in gpt_aliases:
            logger.info(f"[STALE-NUDGE] Last message is from GPT (seq={last_seq}), skipping")
            return

        # Check: already nudged this seq?
        if last_seq in _nudge_sent_seqs:
            return

        # AI classify: is this message actionable? Who should handle it?
        # Gather context entries (entries before the last one)
        context_entries = history[-6:-1] if len(history) > 1 else []
        classification = await _classify_stale_message(last_entry, context_entries)

        if not classification["actionable"]:
            logger.info(f"[STALE-NUDGE] seq={last_seq} not actionable, skipping")
            _nudge_sent_seqs.add(last_seq)  # Don't re-classify
            return

        assignee = classification["assignee"]
        rewritten = classification["rewritten"]

        # Check: is the assignee currently thinking?
        tag, lock_name = _ASSIGNEE_MAP.get(assignee, (FOUNDER_DISPLAY_NAME, None))
        if lock_name and bot_commons.is_thinking(lock_name):
            logger.info(f"[STALE-NUDGE] {assignee} is thinking, skipping nudge for seq={last_seq}")
            return

        # Send nudge
        nudge_msg = f"{tag} ơi, có task chưa xử lý:\n\n{rewritten}\n\nHãy thực hiện ngay nhé."
        await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, nudge_msg)
        _nudge_sent_seqs.add(last_seq)
        _last_nudge_time = time.time()
        logger.info(f"[STALE-NUDGE] Nudged {assignee} ({tag}) for seq={last_seq}: {rewritten[:80]}")

    except Exception as e:
        logger.error(f"[STALE-NUDGE] Error: {e}", exc_info=True)


shutting_down = False


async def _github_poll_producer(event_queue: bot_commons.EventQueue):
    """Producer: poll GitHub Issues, enqueue new comments as events."""
    if not bot_commons.should_poll_github("gpt"):
        return
    try:
        import gh_ops

        gpt_aliases = {"gpt", GPT_USERNAME.lstrip("@").lower()}

        # Labels GPT cares about
        label_sets = [
            gh_ops.get_issues_with_label("status:draft"),
            gh_ops.get_issues_with_label("type:phase-proposal"),
            gh_ops.get_issues_with_label("type:phase-overview"),
        ]

        seen_issues = set()
        for issues in label_sets:
            for issue in issues:
                issue_num = issue.get("number")
                if not issue_num or issue_num in seen_issues:
                    continue
                seen_issues.add(issue_num)

                issue_title = issue.get("title", "")
                issue_labels = [l.get("name", "") if isinstance(l, dict) else l
                                for l in issue.get("labels", [])]

                # Skip issues already escalated (debate over)
                if bot_commons.DEBATE_ESCALATION_LABEL in issue_labels:
                    continue

                comments = gh_ops.get_issue_comments(issue_num)

                # New issue with no comments — synthetic event for phase-overview/proposal
                poll_state = bot_commons.load_gh_poll_state("gpt")
                issue_key = str(issue_num)
                has_overview_label = any(l in issue_labels for l in ("type:phase-overview", "type:phase-proposal"))
                if not comments and issue_key not in poll_state and has_overview_label:
                    issue_body = issue.get("body", "") or ""
                    synthetic_comment = {
                        "id": -issue_num,
                        "author": "github",
                        "body": f"[NEW ISSUE] #{issue_num} {issue_title}\n\n{issue_body}",
                        "created_at": "",
                    }
                    event = bot_commons.UnifiedEvent.from_github_comment(
                        synthetic_comment, issue_num, issue_title, issue_labels
                    )
                    logger.info(f"GitHub producer: new phase issue #{issue_num} (no comments) — synthetic event")
                    await bot_commons.try_register_and_enqueue(event, "gpt", event_queue)
                    poll_state[issue_key] = 0
                    bot_commons.save_gh_poll_state("gpt", poll_state)
                    continue

                new_comments = bot_commons.get_new_gh_comments("gpt", issue_num, comments)

                # Filter out GPT's own comments
                new_comments = [c for c in new_comments
                               if c.get("author", "").lower() not in gpt_aliases]

                if new_comments:
                    logger.info(f"GitHub producer: {len(new_comments)} new comment(s) on #{issue_num}")
                    for c in new_comments:
                        event = bot_commons.UnifiedEvent.from_github_comment(
                            c, issue_num, issue_title, issue_labels
                        )
                        await bot_commons.try_register_and_enqueue(event, "gpt", event_queue)

    except Exception as e:
        logger.error(f"GitHub poll producer error: {e}")


# --- Periodic task runners (asyncio-based, replacing JobQueue) ---
async def _run_periodic(bot: Bot, func, interval: int, first: int, name: str):
    """Generic periodic task runner."""
    await asyncio.sleep(first)
    while not shutting_down:
        try:
            await func(bot)
        except Exception as e:
            logger.error(f"Periodic {name} CRASHED: {e}", exc_info=True)
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# Event Processor — single consumer for unified queue
# ---------------------------------------------------------------------------

async def _event_processor(bot: Bot, event_queue: bot_commons.EventQueue, secretary: bot_commons.BotSecretary = None):
    """Single consumer: dequeue events, classify, execute."""
    global is_processing

    gpt_username_raw = GPT_USERNAME.lstrip("@").lower()
    claude_username_raw = CLAUDE_USERNAME.lstrip("@").lower()
    gemini_username_raw = GEMINI_USERNAME.lstrip("@").lower()
    known_bots = {gpt_username_raw, claude_username_raw, gemini_username_raw, "claude", "gemini", "gpt"}

    while not shutting_down:
        try:
            event = await event_queue.get()
        except asyncio.CancelledError:
            break

        if is_processing or os.path.exists(PAUSE_FILE):
            await event_queue.requeue(event)
            await asyncio.sleep(5)
            continue

        processing_succeeded = False
        did_execute = False
        try:
            # 1. Gather cross-channel context
            ctx = await bot_commons.gather_cross_channel_context(event, "gpt")

            # 2. GitHub action guard — skip if action already done
            # Bypass guard when another bot tags GPT directly — let AI decide
            is_direct_bot_tag = (
                event.source == "telegram"
                and bot_commons.is_bot_agent(event.author)
                and "gpt" in event.content.lower()
            )
            is_changelog = event.event_type == "changelog"
            if ctx["github_state"]["should_skip"] and not is_direct_bot_tag and not is_changelog:
                logger.info(f"GITHUB GUARD: skipping — {ctx['github_state']['reason']} (event={event.event_id[:8]})")
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                processing_succeeded = True
                continue
            elif ctx["github_state"]["should_skip"] and is_direct_bot_tag:
                logger.info(f"GITHUB GUARD: bypassed — direct bot tag from {event.author} (event={event.event_id[:8]})")

            # 2.5 Ledger-based routing
            ledger_purpose = event.metadata.get("ledger_purpose", "")
            if ledger_purpose == "needs_ai_router":
                history_text = await _get_shared_history()
                if not router.should_bot_respond("GPT", event.author, event.content, history_text):
                    event_queue.mark_processed(event)
                    event_queue.advance_poll_state(event)
                    fp = event.metadata.get("ledger_fingerprint")
                    if fp:
                        bot_commons.get_shared_ledger().mark_done(fp, "gpt")
                    processing_succeeded = True
                    continue

            # 3. Pre-filter: determine if GPT should care about this event
            agent = event.author
            agent_lower = agent.lower()
            msg_content = event.content
            is_from_bot = agent_lower in known_bots

            # Sanitize human messages against prompt injection
            if not is_from_bot:
                msg_content = bot_commons.sanitize_user_message(msg_content)

            # Reconstruct reply context for telegram events
            if event.reply_context:
                msg_content = f'{event.reply_context}\n\n[Reply]: {msg_content}'

            if event.source == "telegram":
                if not is_from_bot:
                    # Human message — only respond if GPT is mentioned
                    msg_lower = msg_content.lower().replace("_", "")
                    gpt_tags = [gpt_username_raw.replace("_", ""), "gpt",
                                GPT_USERNAME.lower().replace("_", "")]
                    if not any(tag in msg_lower for tag in gpt_tags):
                        event_queue.mark_processed(event)
                        event_queue.advance_poll_state(event)
                        processing_succeeded = True
                        continue
                else:
                    # Bot message: skip if doesn't mention GPT at all
                    msg_lower = msg_content.lower().replace("_", "")
                    gpt_refs = ["gpt", GPT_USERNAME.lower().replace("_", "")]
                    if not any(ref in msg_lower for ref in gpt_refs):
                        logger.info(f"Pre-filter: bot message from {agent} doesn't mention GPT, skipping")
                        event_queue.mark_processed(event)
                        event_queue.advance_poll_state(event)
                        processing_succeeded = True
                        continue

            # 4. AI classify intent
            dedup_ctx = ctx["dedup_context"]
            intent = await _ai_classify_intent(msg_content, agent, dedup_ctx)
            logger.info(f"AI Intent: {intent} (from {agent}, source={event.source}, event={event.event_id[:8]})")

            if intent == "silent":
                logger.info(f"AI decided: GPT should stay silent for {agent}'s message")
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                processing_succeeded = True
                continue

            # 5. Execute action
            # Check for plan sign-off
            plan_signoff = _detect_plan_signoff(msg_content)
            if plan_signoff:
                entry_seq = event.telegram_seq or 0
                await _handle_plan_signoff(bot, plan_signoff, agent, msg_content, entry_seq)
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                processing_succeeded = True
                continue

            # General direct action
            logger.info(f"Event DIRECT: {agent} via {event.source} (event={event.event_id[:8]})")
            is_processing = True

            status_msg = None
            for _msg_attempt in range(3):
                try:
                    status_msg = await bot.send_message(
                        chat_id=TELEGRAM_GROUP_ID,
                        text=f"GPT đang xử lý lệnh từ {agent}...",
                    )
                    break
                except Exception as _msg_err:
                    logger.warning(f"Status message attempt {_msg_attempt+1}/3 failed: {_msg_err}")
                    if _msg_attempt < 2:
                        await asyncio.sleep(3)

            processing_succeeded = False
            try:
                _set_status("thinking")

                # Build agent prompt with cross-channel context
                prompt_parts = [f"Message from {agent}: {msg_content}"]
                if ctx["github_context"]:
                    prompt_parts.append(f"\n[GITHUB CONTEXT]\n{ctx['github_context']}\n[END GITHUB CONTEXT]")

                response = await asyncio.wait_for(
                    _run_agent("\n".join(prompt_parts)),
                    timeout=300,
                )
                if status_msg:
                    try:
                        await status_msg.delete()
                    except Exception:
                        pass
                if response.startswith("API đang quá tải") or response.startswith("GPT gặp sự cố"):
                    logger.warning(f"GPT returned error, NOT sending to group: {response[:100]}")
                elif event.source == "github" and event.event_type == "bot_comment" and event.issue_ref:
                    debate_check = bot_commons.check_debate_limit(event.issue_ref)
                    if debate_check.get("api_error"):
                        logger.warning(f"Debate check API error for #{event.issue_ref}, falling back to Telegram")
                        await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, response)
                    elif debate_check["allowed"]:
                        import gh_ops
                        ok, detail = gh_ops.add_comment(event.issue_ref, response)
                        if ok:
                            round_num = debate_check["round"] + 1
                            try:
                                await bot.send_message(
                                    chat_id=TELEGRAM_GROUP_ID,
                                    text=f"GPT phản hồi trên #{event.issue_ref} (round {round_num}/{bot_commons.DEBATE_MAX_ROUNDS})",
                                )
                            except Exception:
                                logger.warning("Telegram debate notification failed, GitHub comment already posted")
                        else:
                            logger.error(f"Failed to post GPT debate comment on #{event.issue_ref}: {detail}, falling back to Telegram")
                            await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, response)
                    elif not debate_check["escalated"]:
                        alert = bot_commons.escalate_debate(event.issue_ref, "GPT")
                        if alert:  # empty = another bot already escalated (race)
                            try:
                                await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=alert)
                            except Exception:
                                logger.warning(f"Telegram escalation alert failed for #{event.issue_ref}")
                    else:
                        logger.info(f"Debate #{event.issue_ref} already escalated, skipping GPT response")
                    logger.info("Event response routed successfully")
                    processing_succeeded = True
                    did_execute = True
                else:
                    await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, response)
                    logger.info("Event response sent successfully")
                    processing_succeeded = True
                    did_execute = True
            except asyncio.TimeoutError:
                logger.error(f"WATCHDOG: GPT timed out for {agent}")
                if status_msg:
                    try: await status_msg.edit_text("GPT timeout (5 phút).")
                    except Exception: pass
            except Exception as e:
                logger.error(f"Event processing error: {e}", exc_info=True)
                if status_msg:
                    try: await status_msg.edit_text(f"Lỗi: {str(e)[:300]}")
                    except Exception: pass
            finally:
                _set_status("idle")
                is_processing = False

        except Exception as e:
            logger.error(f"Event processor error: {e}", exc_info=True)
        finally:
            is_processing = False
            if processing_succeeded:
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                event_queue.clear_retry_state(event)
                # Mark done in shared ledger
                fp = event.metadata.get("ledger_fingerprint")
                if fp and did_execute:
                    bot_commons.get_shared_ledger().mark_done(fp, "gpt")
                # Record to secretary ledgers (audit trail) — only when bot actually executed work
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
                msg = bot_commons.format_retry_notification("gpt", event, result)
                if msg:
                    try:
                        await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
                    except Exception as e:
                        logger.warning(f"Failed to send retry notification: {e}")


# --- Main ---
def main():
    if not BOT_TOKEN:
        logger.error("GPT_BOT_TOKEN not set!")
        return
    if not OPENAI_API_KEY:
        logger.error("OPENAI_API_KEY not set!")
        return
    bot_commons.kill_previous_instance("gpt")

    import signal

    def handle_sigterm(*_):
        global shutting_down
        logger.info("SIGTERM received, shutting down...")
        shutting_down = True

    signal.signal(signal.SIGTERM, handle_sigterm)

    async def _async_main():
        bot = Bot(token=BOT_TOKEN)
        await bot.initialize()
        event_queue = bot_commons.EventQueue("gpt", dedup_window=30)
        secretary = bot_commons.BotSecretary("gpt")

        try:
            # Ledger recovery: re-enqueue pending assignments from shared ledger
            async def _ledger_recovery():
                await asyncio.sleep(3)
                try:
                    ledger = bot_commons.get_shared_ledger()
                    pending = ledger.get_my_pending("gpt")
                    # Only these purposes represent executable tasks that GPT needs to act on
                    EXECUTABLE_PURPOSES = {"backlog_implement", "bot_tag", "mentioned_in_comment", "human_direct"}
                    enqueued = 0
                    skipped = 0
                    for entry in pending:
                        fp = entry.get("fingerprint", "")
                        purpose = entry.get("purpose", "")
                        # Skip P1 (telegram) and P2 (comment) — one-shot messages, not recoverable
                        if fp.startswith("p1:") or fp.startswith("p2:"):
                            ledger.mark_done(fp, "gpt")
                            skipped += 1
                            continue
                        # Non-executable purposes → mark done immediately
                        if purpose not in EXECUTABLE_PURPOSES:
                            ledger.mark_done(fp, "gpt")
                            skipped += 1
                            continue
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
                        logger.info(f"[LEDGER RECOVERY:gpt] {enqueued} enqueued, {skipped} non-executable skipped (total {len(pending)})")
                except Exception as e:
                    logger.warning(f"Ledger recovery error: {e}")

            asyncio.create_task(_ledger_recovery())

            # Proactive startup after 40s
            asyncio.create_task(_run_periodic(bot, _startup_review_cycle, interval=999999, first=40, name="startup"))
            # DISABLED: Feature research tasks — re-enable when needed
            # asyncio.create_task(_run_periodic(bot, _periodic_market_research, interval=24*3600, first=600, name="market_research"))
            # asyncio.create_task(_run_periodic(bot, _periodic_ux_review, interval=12*3600, first=7200, name="ux_review"))
            # asyncio.create_task(_run_periodic(bot, _periodic_feature_innovation, interval=24*3600, first=6*3600, name="feature_innovation"))
            # Stale message nudge: every 10 min, first after 10 min
            asyncio.create_task(_run_periodic(bot, _periodic_stale_nudge, interval=600, first=600, name="stale_nudge"))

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
                await asyncio.sleep(25)
                while not shutting_down:
                    try:
                        await _github_poll_producer(event_queue)
                    except Exception as e:
                        logger.error(f"GitHub poll producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(30)

            asyncio.create_task(_github_poll_loop())

            # Producer 3: Backlog scanner loop (5 min interval)
            async def _backlog_scan_loop():
                await asyncio.sleep(90)  # 90s initial delay (stagger from Gemini)
                while not shutting_down:
                    try:
                        await bot_commons.backlog_scan_producer("gpt", event_queue)
                    except Exception as e:
                        logger.error(f"Backlog scan CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(300)  # 5 min

            asyncio.create_task(_backlog_scan_loop())

            # Producer 4: GitHub Changelog loop (3 min interval)
            async def _changelog_loop():
                await asyncio.sleep(55)  # 55s initial delay (stagger from Gemini)
                while not shutting_down:
                    try:
                        await bot_commons.github_changelog_producer("gpt", event_queue)
                    except Exception as e:
                        logger.error(f"Changelog producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(180)  # 3 min

            asyncio.create_task(_changelog_loop())

            logger.info(f"GPT Bot Started (unified-queue mode, engine: {current_model_name})")

            # Consumer: event processor (blocking)
            await _event_processor(bot, event_queue, secretary)
        finally:
            await bot.shutdown()

    asyncio.run(_async_main())


if __name__ == "__main__":
    main()
