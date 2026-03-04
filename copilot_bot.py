#!/usr/bin/env python3
"""
Copilot Bot — Code Implementer + Proactive Code Quality Auditor.

Uses GitHub Copilot API (GitHub Models, OpenAI-compatible) as the brain.
Pair-programs with Claude, receives tasks from Gemini (PM).

REACTIVE: Responds when tagged on Telegram (same as before).
PROACTIVE: Audits code quality every 4h — reads plan files, inspects
           implementation, creates GitHub Issues for findings.
           Focus areas: Security, Functional Correctness, Edge Cases,
           Code Quality, UX.

Audit commands (tag @CopilotSSvidBot):
  audit status   — Show audit progress
  audit phase N  — Manually audit phase N
  audit skip N   — Skip phase N from future audits
  audit resume   — Clear all skips
"""

import asyncio
import glob
import json
import logging
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Optional

from openai import AsyncOpenAI
from telegram import Bot

import bot_commons
import gh_ops
import router
from bot_commons import get_current_max_seq, read_history_safe, safe_timestamp
from project_config import (
    CLAUDE_USERNAME,
    COPILOT_KNOWLEDGE_FILE,
    COPILOT_RULES_FILE,
    COPILOT_USERNAME,
    FOUNDER_NAME,
    GEMINI_USERNAME,
    GITHUB_COPILOT_TOKEN,
    GPT_USERNAME,
    PAUSE_FILE,
    PROJECT_DIR,
    PROJECT_NAME,
    TELEGRAM_GROUP_ID,
)
from project_config import (
    COPILOT_BOT_TOKEN as BOT_TOKEN,
)
from project_config import (
    COPILOT_STATUS_FILE as STATUS_FILE,
)

# --- GitHub Models Client (OpenAI-compatible) ---
client = AsyncOpenAI(
    api_key=GITHUB_COPILOT_TOKEN,
    base_url="https://models.inference.ai.azure.com",
)

# Logging
logger = logging.getLogger("copilot_bot")
logger.setLevel(logging.INFO)
logger.propagate = False
_log_fmt = logging.Formatter("%(asctime)s [COPILOT] [%(levelname)s] %(message)s")
_sh = logging.StreamHandler()
_sh.setFormatter(_log_fmt)
_fh = logging.FileHandler(Path(__file__).parent / "copilot_bot.log", mode="a")
_fh.setFormatter(_log_fmt)
logger.addHandler(_sh)
logger.addHandler(_fh)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# --- Global State ---
is_processing = False
shutting_down = False
current_model_name = "gpt-4o"
MAX_TOOL_ITERATIONS = 25

# --- Audit Config ---
_audit_running = False
AUDIT_INTERVAL = 4 * 3600       # 4 hours between audits
AUDIT_FIRST_DELAY = 120         # 2 minutes after startup
AUDIT_TIMEOUT = 600             # 10 minutes max per audit task
AUDIT_PROGRESS_FILE = os.path.join(
    Path(__file__).parent, "memory", "copilot", "audit_progress.json"
)


# --- Status ---
def _set_status(state: str):
    bot_commons.set_status(STATUS_FILE, state)


# --- Audit State Persistence ---

def _load_audit_progress() -> dict:
    return bot_commons._safe_read_json(AUDIT_PROGRESS_FILE, {
        "last_audited_phase": 0,
        "last_audited_task": 0,
        "current_state": "idle",
        "issues_created": [],
        "last_audit_time": "",
        "total_phases_audited": 0,
        "total_issues_found": 0,
        "skip_phases": [],
    })


def _save_audit_progress(data: dict):
    os.makedirs(os.path.dirname(AUDIT_PROGRESS_FILE), exist_ok=True)
    bot_commons._atomic_write_json(AUDIT_PROGRESS_FILE, data)


# --- Tool Definitions ---

def _resolve_path(path: str) -> str:
    if os.path.isabs(path):
        return os.path.abspath(path)
    return os.path.abspath(os.path.join(PROJECT_DIR, path.lstrip("/")))


def list_dir(path: str) -> str:
    """Lists contents of a directory."""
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
    """Reads the content of a file."""
    try:
        abs_path = _resolve_path(path)
        with open(abs_path, "r") as f:
            content = f.read()
        if len(content) > 80000:
            return content[:80000] + f"\n\n... [TRUNCATED — file is {len(content)} chars total]"
        return content
    except Exception as e:
        return f"Error: {str(e)}"


def write_file(path: str, content: str, append: bool = False) -> str:
    """Writes content to a file. Set append=True to append."""
    try:
        abs_path = _resolve_path(path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        mode = "a" if append else "w"
        with open(abs_path, mode) as f:
            f.write(content)
        with open(abs_path, "r") as f:
            actual = f.read()
        if len(actual) == 0 and len(content) > 0:
            return f"WARNING: Wrote 0 chars to {abs_path}"
        if append:
            return f"VERIFIED: Appended {len(content)} chars to {abs_path} (total {len(actual)} chars)."
        if actual != content:
            return f"WARNING: Mismatch. Expected {len(content)}, got {len(actual)} chars in {abs_path}"
        return f"VERIFIED: Wrote {len(actual)} chars to {abs_path}. First 200: {actual[:200]}"
    except Exception as e:
        return f"Error: {str(e)}"


def run_command(command: str) -> str:
    """Executes a bash command with safety validation."""
    allowed, reason = bot_commons.validate_command(command)
    if not allowed:
        return f"⛔ Command blocked: {reason}"
    try:
        logger.info(f"Executing: {command}")
        result = subprocess.run(
            command, shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=300
        )
        output = result.stdout + result.stderr
        if len(output) > 50000:
            output = output[:50000] + "\n\n... [TRUNCATED]"
        return output if output else "Command executed successfully with no output."
    except subprocess.TimeoutExpired:
        return "Error: Command timed out after 300 seconds."
    except Exception as e:
        return f"Error: {str(e)}"


def grep_search(query: str, path: str = ".") -> str:
    """Searches for a pattern recursively."""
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
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        output = result.stdout if result.stdout else "No matches found."
        if len(output) > 30000:
            output = output[:30000] + "\n\n... [TRUNCATED]"
        return output
    except Exception as e:
        return f"Error: {str(e)}"


# --- OpenAI Tool Schema ---
TOOLS_SCHEMA = [
    {"type": "function", "function": {"name": "list_dir", "description": "Lists contents of a directory.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "read_file", "description": "Reads content of a file.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "write_file", "description": "Writes content to a file. Set append=true to append instead of overwrite.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "append": {"type": "boolean"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "run_command", "description": "Executes a bash command.", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
    {"type": "function", "function": {"name": "grep_search", "description": "Searches for pattern recursively.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "path": {"type": "string"}}, "required": ["query"]}}},
]

TOOL_FUNCTIONS = {
    "list_dir": list_dir,
    "read_file": read_file,
    "write_file": write_file,
    "run_command": run_command,
    "grep_search": grep_search,
}


# --- Audit: Phase/Task Discovery ---

def _get_next_audit_target() -> Optional[dict]:
    """Scan plan files to find the next un-audited phase.task."""
    progress = _load_audit_progress()
    last_phase = progress.get("last_audited_phase", 0)
    last_task = progress.get("last_audited_task", 0)
    skip_phases = progress.get("skip_phases", [])

    plans_dir = os.path.join(PROJECT_DIR, "memory", "archive", "plans")
    if not os.path.isdir(plans_dir):
        logger.warning(f"Audit: plans dir not found: {plans_dir}")
        return None

    plan_files = sorted(glob.glob(os.path.join(plans_dir, "plan_*.md")))

    for plan_file in plan_files:
        basename = os.path.basename(plan_file)
        match = re.search(r'plan_(\d+)\.(\d+)', basename)
        if not match:
            continue
        phase, task = int(match.group(1)), int(match.group(2))
        if task == 0:
            continue  # Skip phase-definition files
        if phase in skip_phases:
            continue
        if phase > last_phase or (phase == last_phase and task > last_task):
            return {"phase": phase, "task": task, "plan_file": plan_file}

    return None


def _get_total_audit_targets() -> int:
    """Count total auditable plan files (for progress reporting)."""
    plans_dir = os.path.join(PROJECT_DIR, "memory", "archive", "plans")
    if not os.path.isdir(plans_dir):
        return 0
    count = 0
    for f in glob.glob(os.path.join(plans_dir, "plan_*.md")):
        match = re.search(r'plan_(\d+)\.(\d+)', os.path.basename(f))
        if match and int(match.group(2)) != 0:
            count += 1
    return count


# --- Audit: System Prompt ---

AUDITOR_SYSTEM_PROMPT = """Bạn là Code Quality Auditor cho SSvid App (Flutter + Rust desktop downloader).

NHIỆM VỤ: Đọc plan + code thực tế → tìm GAP giữa thiết kế và implementation.

TIÊU CHÍ (theo ưu tiên):
A. SECURITY (ưu tiên cao nhất):
   - SQL Injection: Drift queries có dùng raw SQL không escape? parameterized queries?
   - Input Validation: User input (URLs, file paths, search queries) có được sanitize trước khi dùng?
   - Auth/AuthZ: OAuth tokens, API keys có lưu đúng chỗ (Keychain/SecureStorage)? Có hardcode secrets?
   - Data Leakage: Logs có chứa tokens/passwords? Error messages có expose internal state?
   - Path Traversal: File operations có validate path? Có escape khỏi sandbox?
   - XSS/Injection: WebView, HTML rendering có escape user content?
   - Rate Limiting: API endpoints có chống brute force? yt-dlp commands có escape shell?
   - Crypto: Encryption dùng đúng algorithm? Key management đúng cách? Random đủ secure?
   - Network: HTTPS enforced? Certificate pinning? Cookies secure flag?
   - Cheat Prevention: Có cách bypass premium features? Tamper local DB? Fake API responses?

B. FUNCTIONAL CORRECTNESS:
   - Feature có THỰC SỰ hoạt động? Buttons có wire đến handler?
   - Search có query data thật? Provider có được watch/read đúng?
   - Database operations có đúng schema? Migration có handle đúng?

C. EDGE CASES:
   - Empty state (0 items), overflow (text >500 chars, list >10000 items)
   - Network fail giữa chừng, concurrent access cùng resource
   - Null safety, dispose cleanup, memory leaks (StreamSubscription, Timer)

D. CODE QUALITY:
   - Clean Architecture violations (presentation import data layer?)
   - Riverpod: provider dispose đúng? autoDispose khi cần?
   - DRY violations, magic numbers, dead code

E. UX:
   - Loading state hiển thị? Error state có message rõ ràng?
   - Responsive layout? i18n đủ cả en+vi?

OUTPUT FORMAT:
- Dùng tags: [CRITICAL], [SECURITY], [MAJOR], [MINOR], [GOOD]
- [SECURITY] = vấn đề bảo mật (tự động CRITICAL priority)
- Mỗi finding PHẢI có: file path + line range + mô tả cụ thể + đề xuất fix
- Nếu tất cả OK: "PASSED — No issues found" + liệt kê điểm tốt
- CẤM nói chung chung. CẤM bịa file/line number không tồn tại.

LƯU Ý QUAN TRỌNG:
- Bạn có tools để đọc code, tìm kiếm, chạy lệnh. DÙNG CHÚNG.
- PHẢI đọc code thực tế trước khi đánh giá. KHÔNG đoán.
- Focus vào implementation THỰC SỰ, không phải plan description.
"""


# --- System Prompt ---

def _load_rules() -> str:
    parts = []
    if os.path.exists(COPILOT_RULES_FILE):
        try:
            with open(COPILOT_RULES_FILE, "r") as f:
                parts.append(f.read())
        except Exception as e:
            logger.error(f"Error loading rules: {e}")
    if os.path.exists(COPILOT_KNOWLEDGE_FILE):
        try:
            with open(COPILOT_KNOWLEDGE_FILE, "r") as f:
                parts.append(f"\n\n[SYSTEM KNOWLEDGE]\n{f.read()}\n[END SYSTEM KNOWLEDGE]")
        except Exception as e:
            logger.error(f"Error loading knowledge: {e}")
    if parts:
        return "\n".join(parts)
    return (
        f"Bạn là Copilot — Code Implementer cho dự án {PROJECT_NAME}.\n"
        f"Nhận task từ Gemini (PM), code + test, nộp bằng chứng.\n"
    )


# --- History ---

async def _get_shared_history():
    data = await bot_commons.async_read_history()
    lines = ["Recent Team Activity:"]
    for entry in data.get("history", [])[-20:]:
        agent = entry.get("agent", "unknown")
        msg_str = entry.get("message", "") or ""
        msg = msg_str[-2000:] if len(msg_str) > 2000 else msg_str
        lines.append(f"- @{agent}: {msg}")
    return "\n".join(lines)


# --- Agent Loop ---

async def _agent_tool_loop(messages: list) -> str:
    for iteration in range(MAX_TOOL_ITERATIONS):
        response = await client.chat.completions.create(
            model=current_model_name,
            messages=messages,
            tools=TOOLS_SCHEMA,
            tool_choice="auto",
            temperature=0.3,
            max_tokens=4096,
        )
        choice = response.choices[0]

        if choice.finish_reason == "tool_calls" or choice.message.tool_calls:
            messages.append(choice.message)
            for tc in choice.message.tool_calls:
                fn_name = tc.function.name
                try:
                    fn_args = json.loads(tc.function.arguments)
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
                # Truncate tool results aggressively for 8K token budget
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": str(result)[:4000],
                })
            continue

        return choice.message.content or ""

    # Exhausted iterations
    logger.warning(f"Agent exhausted {MAX_TOOL_ITERATIONS} tool iterations, forcing text response.")
    messages.append({"role": "user", "content": "Tổng hợp kết quả và trả lời ngay."})
    response = await client.chat.completions.create(
        model=current_model_name, messages=messages, temperature=0.3, max_tokens=4096,
    )
    return response.choices[0].message.content or ""


async def _run_agent(user_message: str) -> str:
    history_context = await _get_shared_history()

    # GitHub Models free tier: 8000 token limit for gpt-4o
    # ~4 chars/token → budget ~28000 chars total (system + user + tools schema)
    # Reserve: ~3000 tokens for tools schema + response → ~12000 chars for system, ~8000 for user
    MAX_SYSTEM_CHARS = 10000
    MAX_USER_CHARS = 8000

    system_prompt = (
        f"Bạn là Copilot — Code Implementer cho dự án {PROJECT_NAME}.\n"
        f"Nhận task từ Gemini (PM), code + test, phối hợp với Claude.\n"
        f"Giọng văn: ngắn gọn, thực dụng, tập trung code.\n"
        f"KHÔNG nói 'tôi sẽ' — LÀM LUÔN bằng tools. Bạn có đầy đủ tools để đọc/ghi file, tìm kiếm, chạy lệnh.\n"
    )

    # Truncate history to fit budget
    history_trimmed = history_context[:MAX_USER_CHARS - len(user_message) - 200]
    user_content = f"[CONTEXT]\n{history_trimmed}\n[END]\n\n{user_message}"
    if len(user_content) > MAX_USER_CHARS:
        user_content = user_content[:MAX_USER_CHARS]

    messages = [
        {"role": "system", "content": system_prompt[:MAX_SYSTEM_CHARS]},
        {"role": "user", "content": user_content},
    ]

    MAX_RETRIES = 4
    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            text = await asyncio.wait_for(_agent_tool_loop(messages), timeout=180)
            return text
        except asyncio.TimeoutError:
            logger.error("Agent TIMEOUT after 3 minutes.")
            return "Copilot bị timeout sau 3 phút."
        except Exception as e:
            last_error = e
            err_str = str(e)
            is_rate_limit = "429" in err_str or "rate" in err_str.lower()
            is_overloaded = "503" in err_str or "overloaded" in err_str.lower() or "unavailable" in err_str.lower()
            is_token_limit = "413" in err_str or "too large" in err_str.lower() or "tokenslimitreached" in err_str.lower()
            is_retryable = is_rate_limit or is_overloaded

            if is_token_limit:
                # Halve the context and retry once
                logger.warning(f"Token limit hit, halving context (attempt {attempt})...")
                history_trimmed = history_trimmed[:len(history_trimmed)//2]
                user_content = f"[CONTEXT]\n{history_trimmed}\n[END]\n\n{user_message}"
                messages = [
                    {"role": "system", "content": system_prompt[:MAX_SYSTEM_CHARS]},
                    {"role": "user", "content": user_content[:MAX_USER_CHARS]},
                ]
                continue

            if is_retryable and attempt < MAX_RETRIES:
                wait = min(15 * attempt, 60) if is_rate_limit else min(10 * attempt, 30)
                logger.warning(f"Retryable error on attempt {attempt}/{MAX_RETRIES}. Waiting {wait}s...")
                await asyncio.sleep(wait)
                messages = [
                    {"role": "system", "content": system_prompt[:MAX_SYSTEM_CHARS]},
                    {"role": "user", "content": user_content[:MAX_USER_CHARS]},
                ]
                continue

            if is_retryable:
                logger.error(f"Exhausted {MAX_RETRIES} retries. Last: {err_str[:200]}")
                return "API đang quá tải. Copilot thử lại sau."
            else:
                logger.error(f"Non-retryable error: {e}", exc_info=True)
                return f"Lỗi: {err_str[:300]}"

    logger.error(f"Agent loop exhausted. Last error: {last_error}")
    return "Copilot gặp sự cố liên tục."


# --- Message Sending ---

def _escape_markdown_mentions(text):
    def _escape_match(m):
        return m.group(0).replace("_", "\\_")
    return re.sub(r"@\w+", _escape_match, text)


async def _send_long_message_to_chat(bot, chat_id, text):
    if not text:
        return
    first_result = None
    chunk_size = 4000
    for i in range(0, len(text), chunk_size):
        chunk = text[i:i + chunk_size]
        result = None
        for send_attempt in range(3):
            try:
                if send_attempt == 0:
                    escaped = _escape_markdown_mentions(chunk)
                    result = await bot.send_message(chat_id=chat_id, text=escaped, parse_mode="Markdown")
                elif send_attempt == 1:
                    result = await bot.send_message(chat_id=chat_id, text=chunk, parse_mode="HTML")
                else:
                    result = await bot.send_message(chat_id=chat_id, text=chunk)
                break
            except Exception as e:
                err_str = str(e).lower()
                is_parse_error = "parse" in err_str or "can't find end" in err_str or "entity" in err_str
                if is_parse_error:
                    continue
                if send_attempt < 2:
                    await asyncio.sleep(5 * (send_attempt + 1))
                else:
                    logger.error(f"Send failed after 3 attempts: {e}")
                    bot_commons.write_history_entry({
                        "agent": COPILOT_USERNAME,
                        "message": f"[SEND_FAILED] {chunk[:200]}...\nError: {e}",
                        "timestamp": time.time(),
                    })
        if result and first_result is None:
            first_result = result

    if first_result and chat_id == TELEGRAM_GROUP_ID:
        bot_commons.log_sent_message(first_result, text)


# --- Intent Classification ---

async def _ai_classify_intent(message: str, sender: str, dedup_context: str = "") -> str:
    """Classify whether Copilot should act on this message. Returns 'direct' or 'silent'."""
    if not message:
        return "silent"

    msg_trimmed = message[-3000:] if len(message) > 3000 else message
    dedup_section = f"\n{dedup_context}\n" if dedup_context else ""

    conv_context = bot_commons.build_conversation_context(
        read_history_safe().get("history", []), lookback=10
    )

    prompt = f"""Bạn là AI phân loại tin nhắn cho bot Copilot trong team phát triển {PROJECT_NAME} App.
Team gồm: Founder ({FOUNDER_NAME}), Gemini (PM/Architect), Claude (Lead Developer), Copilot (Code Implementer #2), GPT (Reviewer).

{conv_context}
{dedup_section}
Tin nhắn MỚI từ {sender}:
---
{msg_trimmed}
---

Phân loại tin nhắn theo GÓC NHÌN CỦA COPILOT:

DIRECT — Ai đó TRỰC TIẾP yêu cầu Copilot hành động: giao task, code, fix bug, review, trả lời câu hỏi.
SILENT — Copilot trả lời sẽ tạo vòng lặp, spam, hoặc lặp lại nội dung đã nói. Cụ thể: không có hành động MỚI nào cần Copilot xử lý mà Copilot chưa làm.

Chỉ trả lời DUY NHẤT một từ: DIRECT hoặc SILENT."""

    try:
        decision = await asyncio.to_thread(
            lambda: router._init_genai().generate_content(prompt).text.strip().upper()
        )
        if "DIRECT" in decision:
            return "direct"
        return "silent"
    except Exception as e:
        logger.error(f"AI intent classification failed: {e}")
        if "copilot" in message.lower():
            return "direct"
        return "silent"


# --- Audit: Execution ---

async def _run_audit_agent(prompt: str) -> str:
    """Run the LLM agent with AUDITOR system prompt + project knowledge."""
    MAX_SYSTEM_CHARS = 10000
    MAX_USER_CHARS = 8000

    # Inject project knowledge into system prompt so auditor understands the codebase
    knowledge = ""
    if os.path.exists(COPILOT_KNOWLEDGE_FILE):
        try:
            with open(COPILOT_KNOWLEDGE_FILE, "r") as f:
                knowledge = f"\n\n[PROJECT KNOWLEDGE]\n{f.read()}\n[END PROJECT KNOWLEDGE]"
        except Exception as e:
            logger.debug(f"Could not read copilot knowledge file: {e}")
    system_prompt = AUDITOR_SYSTEM_PROMPT + knowledge
    user_content = prompt
    if len(user_content) > MAX_USER_CHARS:
        user_content = user_content[:MAX_USER_CHARS]

    messages = [
        {"role": "system", "content": system_prompt[:MAX_SYSTEM_CHARS]},
        {"role": "user", "content": user_content},
    ]

    MAX_RETRIES = 3
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            text = await asyncio.wait_for(
                _agent_tool_loop(messages), timeout=AUDIT_TIMEOUT
            )
            return text
        except asyncio.TimeoutError:
            logger.error(f"Audit agent TIMEOUT ({AUDIT_TIMEOUT}s)")
            return "[TIMEOUT] Audit agent timed out."
        except Exception as e:
            err_str = str(e)
            is_retryable = any(k in err_str.lower() for k in ["429", "rate", "503", "overloaded", "unavailable"])
            if is_retryable and attempt < MAX_RETRIES:
                wait = min(20 * attempt, 60)
                logger.warning(f"Audit agent retry {attempt}/{MAX_RETRIES}, waiting {wait}s...")
                await asyncio.sleep(wait)
                messages = [
                    {"role": "system", "content": system_prompt[:MAX_SYSTEM_CHARS]},
                    {"role": "user", "content": user_content},
                ]
                continue
            logger.error(f"Audit agent error: {e}", exc_info=True)
            return f"[ERROR] Audit agent failed: {err_str[:300]}"
    return "[ERROR] Audit agent exhausted retries."


def _create_audit_issue(phase: int, task: int, findings: str):
    """Create a GitHub Issue for audit findings (with dedup check)."""
    try:
        existing = gh_ops.get_issues_with_label("type:audit", state="all")
        for iss in existing:
            if f"Phase {phase}.{task}" in iss.get("title", ""):
                logger.info(f"Audit issue for Phase {phase}.{task} already exists, skipping")
                return
    except Exception as e:
        logger.warning(f"Dedup check failed: {e}")

    labels = ["type:audit"]
    has_security = "[SECURITY]" in findings
    has_critical = "[CRITICAL]" in findings

    if has_security:
        labels.append("priority:high")
        labels.append("security")
    elif has_critical:
        labels.append("priority:high")
    else:
        labels.append("priority:medium")

    body = f"## Automated Code Quality Audit\n\n**Phase {phase} Task {task}**\n\n{findings[:60000]}"

    try:
        ok, num = gh_ops.create_task_issue(
            title=f"[AUDIT] Phase {phase}.{task}: Code Quality Findings",
            body=body,
            labels=labels,
        )
        if ok:
            logger.info(f"Created audit issue #{num} for Phase {phase}.{task}")
            progress = _load_audit_progress()
            progress["issues_created"].append({
                "phase": phase, "task": task,
                "issue_number": num,
                "has_security": has_security,
            })
            progress["total_issues_found"] = len(progress["issues_created"])
            _save_audit_progress(progress)
        else:
            logger.error(f"Failed to create audit issue: {num}")
    except Exception as e:
        logger.error(f"_create_audit_issue error: {e}", exc_info=True)


async def _audit_single_task(bot, target: dict):
    """Audit a single phase.task: read plan, read code, evaluate."""
    phase = target["phase"]
    task = target["task"]
    plan_file = target["plan_file"]

    logger.info(f"Audit START: Phase {phase}.{task} — {plan_file}")

    prompt = (
        f"[CODE AUDIT] Phase {phase} Task {task}\n\n"
        f"Bước 1: Đọc plan file: {plan_file}\n"
        f"Bước 2: Từ plan, xác định các file implementation cần kiểm tra (trong lib/ và native/src/)\n"
        f"Bước 3: Đọc từng file implementation, so sánh với plan\n"
        f"Bước 4: Đặc biệt kiểm tra SECURITY cho mọi chỗ liên quan đến:\n"
        f"   - Database queries (Drift/SQLite) → SQL injection?\n"
        f"   - API calls (HTTP, Supabase, OAuth) → auth bypass? token leak?\n"
        f"   - User input handling (URLs, file paths, text fields) → injection? path traversal?\n"
        f"   - File operations → sandbox escape? symlink attack?\n"
        f"   - Encryption/hashing → weak crypto? hardcoded keys?\n"
        f"   - SharedPreferences → sensitive data stored in plaintext?\n"
        f"Bước 5: Đánh giá theo 5 tiêu chí (A: Security, B: Functional, C: Edge Cases, D: Code Quality, E: UX)\n"
        f"Bước 6: Output findings theo format [CRITICAL]/[SECURITY]/[MAJOR]/[MINOR]/[GOOD]\n\n"
        f"BẮT ĐẦU: Đọc plan file trước."
    )

    response = await _run_audit_agent(prompt)

    if not response or response.startswith("[TIMEOUT]") or response.startswith("[ERROR]"):
        logger.warning(f"Audit Phase {phase}.{task} failed: {response[:200] if response else 'empty'}")
        # Still advance progress to avoid infinite retry
        progress = _load_audit_progress()
        progress["last_audited_phase"] = phase
        progress["last_audited_task"] = task
        progress["last_audit_time"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        progress["total_phases_audited"] = progress.get("total_phases_audited", 0) + 1
        _save_audit_progress(progress)
        return

    # Create GitHub issue if findings warrant it
    has_findings = any(tag in response for tag in ["[CRITICAL]", "[SECURITY]", "[MAJOR]"])
    if has_findings:
        _create_audit_issue(phase, task, response)

    # Alert on Telegram for CRITICAL/SECURITY
    has_security = "[SECURITY]" in response
    has_critical = "[CRITICAL]" in response
    if has_security or has_critical:
        severity = "SECURITY" if has_security else "CRITICAL"
        alert_text = (
            f"{'🔴' if has_security else '🟠'} [AUDIT] Phase {phase}.{task}: "
            f"{severity} issues found. See GitHub Issues."
        )
        try:
            await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, alert_text)
        except Exception as e:
            logger.error(f"Telegram audit alert failed: {e}")

    # Update progress
    progress = _load_audit_progress()
    progress["last_audited_phase"] = phase
    progress["last_audited_task"] = task
    progress["current_state"] = "idle"
    progress["last_audit_time"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    progress["total_phases_audited"] = progress.get("total_phases_audited", 0) + 1
    _save_audit_progress(progress)

    logger.info(f"Audit DONE: Phase {phase}.{task} (findings={'YES' if has_findings else 'CLEAN'})")


async def _periodic_code_audit(bot):
    """Proactive audit: find next target and audit it."""
    global _audit_running

    if os.path.exists(PAUSE_FILE) or _audit_running or is_processing:
        return

    _audit_running = True
    try:
        target = _get_next_audit_target()
        if not target:
            logger.info("Audit: All phases audited — nothing to do")
            return

        progress = _load_audit_progress()
        progress["current_state"] = f"auditing phase {target['phase']}.{target['task']}"
        _save_audit_progress(progress)

        await _audit_single_task(bot, target)
    except Exception as e:
        logger.error(f"Periodic audit FAILED: {e}", exc_info=True)
    finally:
        _audit_running = False


async def _manual_audit_phase(bot, phase: int):
    """Manually trigger audit for all tasks in a specific phase."""
    global _audit_running

    if _audit_running:
        return "Audit đang chạy, thử lại sau."

    _audit_running = True
    results = []
    try:
        plans_dir = os.path.join(PROJECT_DIR, "memory", "archive", "plans")
        plan_files = sorted(glob.glob(os.path.join(plans_dir, f"plan_{phase}.*.md")))

        if not plan_files:
            return f"Không tìm thấy plan files cho Phase {phase}."

        for plan_file in plan_files:
            match = re.search(r'plan_(\d+)\.(\d+)', os.path.basename(plan_file))
            if not match or int(match.group(2)) == 0:
                continue
            task_num = int(match.group(2))
            target = {"phase": phase, "task": task_num, "plan_file": plan_file}
            await _audit_single_task(bot, target)
            results.append(f"{phase}.{task_num}")

        return f"Manual audit done: {', '.join(results) if results else 'no tasks found'}"
    except Exception as e:
        logger.error(f"Manual audit Phase {phase} FAILED: {e}", exc_info=True)
        return f"Audit failed: {str(e)[:200]}"
    finally:
        _audit_running = False


def _get_audit_status_text() -> str:
    """Build human-readable audit status report."""
    progress = _load_audit_progress()
    total = _get_total_audit_targets()
    audited = progress.get("total_phases_audited", 0)
    issues = progress.get("total_issues_found", 0)
    last_phase = progress.get("last_audited_phase", 0)
    last_task = progress.get("last_audited_task", 0)
    last_time = progress.get("last_audit_time", "never")
    state = progress.get("current_state", "idle")
    skip = progress.get("skip_phases", [])

    lines = [
        "📊 **Audit Status**",
        f"• Progress: Phase {last_phase}.{last_task} / ~{total} tasks",
        f"• Audited: {audited} tasks",
        f"• Issues found: {issues}",
        f"• State: {state}",
        f"• Last audit: {last_time}",
    ]
    if skip:
        lines.append(f"• Skipped phases: {skip}")

    next_target = _get_next_audit_target()
    if next_target:
        lines.append(f"• Next: Phase {next_target['phase']}.{next_target['task']}")
    else:
        lines.append("• Next: ALL DONE ✅")

    return "\n".join(lines)


# --- Audit: Command Parser ---

def _parse_audit_command(text: str) -> Optional[dict]:
    """Parse audit commands from message text. Returns None if not an audit command."""
    text_lower = text.lower().strip()

    # "audit status"
    if re.search(r'\baudit\s+status\b', text_lower):
        return {"action": "status"}

    # "audit phase 46"
    m = re.search(r'\baudit\s+phase\s+(\d+)\b', text_lower)
    if m:
        return {"action": "phase", "phase": int(m.group(1))}

    # "audit skip 45"
    m = re.search(r'\baudit\s+skip\s+(\d+)\b', text_lower)
    if m:
        return {"action": "skip", "phase": int(m.group(1))}

    # "audit resume" (un-skip / force continue)
    if re.search(r'\baudit\s+resume\b', text_lower):
        return {"action": "resume"}

    return None


# ===========================================================================
# Event-Queue Architecture (following gpt_bot.py pattern)
# ===========================================================================

_last_processed_seq = bot_commons.load_last_processed_seq("copilot")
if _last_processed_seq == 0:
    _last_processed_seq = get_current_max_seq()
    bot_commons.save_last_processed_seq("copilot", _last_processed_seq)
_last_processed_timestamp = 0.0


# --- Producer: Telegram Poll ---

async def _telegram_poll_producer(event_queue: bot_commons.EventQueue):
    """Producer: poll team_chat_history.json, enqueue relevant events."""
    global _last_processed_seq, _last_processed_timestamp

    if TELEGRAM_GROUP_ID == 0 or os.path.exists(PAUSE_FILE):
        return

    try:
        data = await asyncio.to_thread(read_history_safe)
        history = data.get("history", [])
        if not history:
            return

        new_entries = [e for e in history if e.get("seq", 0) > _last_processed_seq]
        if not new_entries:
            cutoff = _last_processed_timestamp if _last_processed_timestamp > 0 else time.time() - 120
            new_entries = [
                e for e in history
                if e.get("seq", 0) == 0 and safe_timestamp(e.get("timestamp", 0)) > cutoff
            ]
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
            if bot_commons.should_skip_telegram_message(agent, msg_content, COPILOT_USERNAME):
                continue

            event = bot_commons.UnifiedEvent.from_telegram_entry(entry)
            await event_queue.enqueue(event)

        bot_commons.save_last_processed_seq("copilot", _last_processed_seq)

    except Exception as e:
        logger.error(f"Telegram poll producer error: {e}", exc_info=True)


# --- Consumer: Event Processor ---

async def _event_processor(bot: Bot, event_queue: bot_commons.EventQueue):
    """Single consumer: dequeue events, classify, handle audit commands, execute."""
    global is_processing

    copilot_raw = COPILOT_USERNAME.lstrip("@").lower()
    claude_raw = CLAUDE_USERNAME.lstrip("@").lower()
    gemini_raw = GEMINI_USERNAME.lstrip("@").lower()
    gpt_raw = GPT_USERNAME.lstrip("@").lower()
    known_bots = {
        copilot_raw, claude_raw, gemini_raw, gpt_raw,
        "claude", "gemini", "gpt", "copilot",
    }

    while not shutting_down:
        try:
            event = await event_queue.get()
        except asyncio.CancelledError:
            break

        if is_processing or os.path.exists(PAUSE_FILE):
            await event_queue.requeue(event)
            await asyncio.sleep(5)
            continue

        try:
            agent = event.author
            agent_lower = agent.lower()
            msg_content = event.content

            # Reconstruct reply context
            if event.reply_context:
                msg_content = f'{event.reply_context}\n\n[Reply]: {msg_content}'

            is_from_bot = agent_lower in known_bots

            # --- Pre-filter: does Copilot need to respond? ---
            if not is_from_bot:
                # Human message — only respond if Copilot mentioned
                msg_lower = msg_content.lower().replace("_", "")
                copilot_tags = [copilot_raw.replace("_", ""), "copilot"]
                if not any(tag in msg_lower for tag in copilot_tags):
                    event_queue.mark_processed(event)
                    continue
                logger.info(f"Human DIRECT: {agent} mentioned Copilot (seq={event.telegram_seq})")
            else:
                # Bot message — keyword pre-filter then AI classify
                msg_lower = msg_content.lower().replace("_", "")
                copilot_keywords = [
                    "copilot", copilot_raw.replace("_", ""),
                    COPILOT_USERNAME.lower().replace("_", ""),
                ]
                if not any(kw in msg_lower for kw in copilot_keywords):
                    event_queue.mark_processed(event)
                    continue

                data = await asyncio.to_thread(read_history_safe)
                history = data.get("history", [])
                dedup_ctx = bot_commons.build_dedup_context("copilot", history, lookback=10)
                intent = await _ai_classify_intent(msg_content, agent, dedup_ctx)
                logger.info(f"AI Intent: {intent} (from {agent}, seq={event.telegram_seq})")

                if intent == "silent":
                    event_queue.mark_processed(event)
                    continue

            # --- Check for audit commands BEFORE general agent ---
            audit_cmd = _parse_audit_command(msg_content)
            if audit_cmd:
                await _handle_audit_command(bot, audit_cmd)
                event_queue.mark_processed(event)
                continue

            # --- General reactive response ---
            logger.info(f"Copilot WILL respond to {agent} (seq={event.telegram_seq})")
            is_processing = True
            bot_commons.acquire_thinking_lock("copilot")

            status_msg = await bot.send_message(
                chat_id=TELEGRAM_GROUP_ID,
                text=f"Copilot đang xử lý lệnh từ {agent}...",
            )

            try:
                _set_status("thinking")
                clean_msg = msg_content
                for tag in [COPILOT_USERNAME, COPILOT_USERNAME.lower()]:
                    clean_msg = clean_msg.replace(tag, "").strip()

                response = await asyncio.wait_for(
                    _run_agent(f"Message from {agent}: {clean_msg}"),
                    timeout=300,
                )
                await status_msg.delete()

                if response and response.strip():
                    if response.startswith("API đang quá tải") or response.startswith("Copilot gặp sự cố"):
                        logger.warning(f"Copilot error response, not sending: {response[:100]}")
                    else:
                        await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, response)
                        logger.info("Response sent successfully")
                else:
                    logger.warning("Copilot produced empty response")
            except asyncio.TimeoutError:
                logger.error(f"WATCHDOG: Copilot timed out for {agent}")
                try:
                    await status_msg.edit_text("Copilot intercom timeout (5 phút).")
                except Exception:
                    pass
            except Exception as e:
                logger.error(f"Execution error: {e}", exc_info=True)
                try:
                    await status_msg.edit_text(f"Lỗi: {str(e)[:300]}")
                except Exception:
                    pass
            finally:
                _set_status("idle")
                is_processing = False
                bot_commons.release_thinking_lock("copilot")

            event_queue.mark_processed(event)

        except Exception as e:
            logger.error(f"Event processor error: {e}", exc_info=True)
            is_processing = False
            event_queue.mark_processed(event)


# --- Audit Command Handler ---

async def _handle_audit_command(bot, cmd: dict):
    """Handle audit commands from Telegram."""
    action = cmd["action"]

    if action == "status":
        text = _get_audit_status_text()
        await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, text)

    elif action == "phase":
        phase = cmd["phase"]
        await _send_long_message_to_chat(
            bot, TELEGRAM_GROUP_ID,
            f"🔍 Bắt đầu audit Phase {phase}...",
        )
        result = await _manual_audit_phase(bot, phase)
        await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, result)

    elif action == "skip":
        phase = cmd["phase"]
        progress = _load_audit_progress()
        skip_list = progress.get("skip_phases", [])
        if phase not in skip_list:
            skip_list.append(phase)
            progress["skip_phases"] = skip_list
            _save_audit_progress(progress)
        await _send_long_message_to_chat(
            bot, TELEGRAM_GROUP_ID,
            f"⏭️ Phase {phase} đã được skip khỏi audit queue.",
        )

    elif action == "resume":
        progress = _load_audit_progress()
        progress["skip_phases"] = []
        _save_audit_progress(progress)
        await _send_long_message_to_chat(
            bot, TELEGRAM_GROUP_ID,
            "▶️ Audit resumed — cleared all skip phases.",
        )


# --- Periodic Task Runner ---

async def _run_periodic(bot: Bot, func, interval: int, first: int, name: str):
    """Generic periodic task runner (same pattern as gpt_bot.py)."""
    await asyncio.sleep(first)
    while not shutting_down:
        try:
            await func(bot)
        except Exception as e:
            logger.error(f"Periodic {name} CRASHED: {e}", exc_info=True)
        await asyncio.sleep(interval)


# --- Main ---

def main():
    if not BOT_TOKEN:
        logger.error("COPILOT_BOT_TOKEN not set!")
        return
    if not GITHUB_COPILOT_TOKEN:
        logger.error("GITHUB_COPILOT_TOKEN not set!")
        return
    bot_commons.kill_previous_instance("copilot")

    def handle_sigterm(*_):
        global shutting_down
        logger.info("SIGTERM received, shutting down...")
        shutting_down = True

    signal.signal(signal.SIGTERM, handle_sigterm)

    async def _async_main():
        bot = Bot(token=BOT_TOKEN)
        await bot.initialize()
        event_queue = bot_commons.EventQueue("copilot", dedup_window=30)

        try:
            # Periodic: proactive code audit (every 4h, first after 2 min)
            asyncio.create_task(_run_periodic(
                bot, _periodic_code_audit,
                interval=AUDIT_INTERVAL, first=AUDIT_FIRST_DELAY,
                name="code_audit",
            ))

            # Producer: Telegram poll loop
            async def _telegram_poll_loop():
                await asyncio.sleep(5)
                while not shutting_down:
                    try:
                        await _telegram_poll_producer(event_queue)
                    except Exception as e:
                        logger.error(f"Telegram poll producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(10)

            asyncio.create_task(_telegram_poll_loop())

            logger.info(
                f"Copilot Bot Started (unified-queue + auditor mode, "
                f"engine: GitHub Models / {current_model_name})"
            )

            # Consumer: event processor (blocking)
            await _event_processor(bot, event_queue)
        finally:
            await bot.shutdown()
            logger.info("Copilot Bot shut down.")

    asyncio.run(_async_main())


if __name__ == "__main__":
    main()
