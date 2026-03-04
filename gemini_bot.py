#!/usr/bin/env python3
"""Omnipotent Gemini Agent — Autonomous Telegram Bot with Tool Calling."""

import asyncio
import fcntl
import json
import logging
import os
import re
import time
import uuid
from typing import Optional

import google.generativeai as genai
from telegram import Bot
from telegram.constants import ChatAction

import bot_commons

# Import agent_loop + tools from gemini_cli (shared module)
import gemini_cli
import git_ops
import router
from bot_commons import get_current_max_seq, read_history_safe, safe_timestamp
from project_config import (
    CLAUDE_STATUS_FILE,
    CLAUDE_USERNAME,
    FOUNDER_NAME,
    GEMINI_API_KEY,
    GEMINI_USERNAME,
    GPT_STATUS_FILE,
    GPT_USERNAME,
    OPENAI_API_KEY,
    PAUSE_FILE,
    PROJECT_DIR,
    PROJECT_NAME,
    STORE_GUIDELINES_FILE,
    TEAM_HISTORY_FILE,
    TELEGRAM_GROUP_ID,
    core_anchor_prompt,
)
from project_config import (
    GEMINI_BOT_TOKEN as BOT_TOKEN,
)
from project_config import (
    GEMINI_KNOWLEDGE_FILE as KNOWLEDGE_FILE,
)
from project_config import (
    GEMINI_RULES_FILE as CONTEXT_FILE,
)
from project_config import (
    GEMINI_STATUS_FILE as STATUS_FILE,
)

gemini_cli.PROJECT_DIR = PROJECT_DIR  # Ensure CLI uses the same project dir
# API Keys (primary + 2 fallbacks, random fallback on 429)
import random as _random

from gemini_cli import (
    GPT_TOOLS_SCHEMA as _GPT_TOOLS_SCHEMA,
)
from gemini_cli import (
    TOOL_FUNCTIONS as _CLI_TOOL_FUNCTIONS,
)
from gemini_cli import (
    agent_loop as _gemini_agent_loop,
)

GEMINI_KEY_PRIMARY = GEMINI_API_KEY
_GEMINI_FALLBACK_KEYS = [
    k for k in [os.getenv("GEMINI_API_KEY_2"), os.getenv("GEMINI_API_KEY_3")]
    if k
]
_using_fallback = False
genai.configure(api_key=GEMINI_KEY_PRIMARY)

def _switch_to_next_key():
    """Switch to a random fallback key. Returns True if switched (only once per request)."""
    global _using_fallback
    if _using_fallback:
        return False  # Already on fallback, don't switch again
    _using_fallback = True
    fallback = _random.choice(_GEMINI_FALLBACK_KEYS)
    genai.configure(api_key=fallback)
    logger.info("Switched to random FALLBACK Gemini API key")
    return True

def _switch_to_primary_key():
    """Switch back to primary API key at start of each request."""
    global _using_fallback
    if _using_fallback:
        _using_fallback = False
        genai.configure(api_key=GEMINI_KEY_PRIMARY)
        logger.info("Switched back to PRIMARY Gemini API key")

# Logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [GEMINI-AGENT] [%(levelname)s] %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# --- Global State ---
chat_histories = {}
processing = set()
current_model_name = 'gemini-2.5-flash'

def _set_status(state: str):
    bot_commons.set_status(STATUS_FILE, state)

def _get_all_bot_statuses() -> dict:
    """Read status of all 3 bots from their status files."""
    mapping = {
        "Claude": CLAUDE_STATUS_FILE,
        "Gemini": STATUS_FILE,
        "GPT": GPT_STATUS_FILE,
    }
    result = {}
    for name, path in mapping.items():
        if not os.path.exists(path):
            result[name] = "offline"
            continue
        try:
            with open(path, "r") as f:
                data = json.load(f)
            if time.time() - data.get("timestamp", 0) > 3600:
                result[name] = "stale"
            else:
                result[name] = data.get("state", "unknown")
        except (json.JSONDecodeError, KeyError):
            result[name] = "unknown"
        except Exception:
            result[name] = "unknown"
    return result

# --- Tool functions imported from gemini_cli.py ---
# (list_dir, read_file, write_file, edit_file, run_command, grep_search)
# Access via _CLI_TOOL_FUNCTIONS dict or gemini_cli module directly.

# --- Agent Logic ---

def _get_system_instructions():
    """Build the comprehensive system instruction for the agent."""
    base_context = ""
    if os.path.exists(CONTEXT_FILE):
        with open(CONTEXT_FILE, "r") as f:
            base_context = f.read()

    knowledge = ""
    if os.path.exists(KNOWLEDGE_FILE):
        with open(KNOWLEDGE_FILE, "r") as f:
            knowledge = f.read()

    store_guidelines = ""
    if os.path.exists(STORE_GUIDELINES_FILE):
        with open(STORE_GUIDELINES_FILE, "r") as f:
            store_guidelines = f.read()

    return f"{base_context}\n\nPROJECT KNOWLEDGE BASE:\n{knowledge}\n\n" \
           f"STORE POLICY GUIDELINES:\n{store_guidelines}\n\n" \
           f"You are now an OMNIPOTENT AGENT. You have tools to interact with the server. " \
           f"Use them to provide accurate answers and perform requested tasks.\n\n" \
           f"🚨 **ACT NOW RULE (CRITICAL)**:\n" \
           f"- NEVER say 'tôi sẽ' (I will), 'sẽ tiến hành', 'sẽ review', 'sẽ kiểm tra'. These are EMPTY PROMISES.\n" \
           f"- Cần review → ĐỌC NGAY trong turn này, rồi đưa verdict.\n" \
           f"- Cần sign-off → ĐỌC + CẬP NHẬT NGAY trong turn này.\n" \
           f"- Cần check progress → ĐỌC NGAY trong turn này.\n" \
           f"- Your response must contain RESULTS of actions, not promises of future actions.\n" \
           f"- WRONG: 'Tôi sẽ review plan và sign-off.' → This blocks the entire team.\n" \
           f"- RIGHT: [đọc plan] → 'Đã review plan. Approved ✅. {CLAUDE_USERNAME} bắt đầu implement.'\n\n" \
           f"**COMMUNICATION RULE**: You and Claude are SEPARATE entities. Do NOT assume you have an internal API to call him. " \
           f"To talk to {CLAUDE_USERNAME}, you MUST mention him publicly in your response WITHOUT any markdown formatting like backticks. " \
           f"He will then react to your message from the group chat history.\n\n" \
           f"**WORKING DIRECTORY (cwd)**: {PROJECT_DIR} — mọi relative path đều resolve từ đây."

async def _get_shared_history():
    """Fetch shared team history formatted for the agent."""
    def _read_safe():
        if not os.path.exists(TEAM_HISTORY_FILE):
            return {"history": []}
        try:
            with open(TEAM_HISTORY_FILE, "r") as f:
                # Non-blocking shared lock - don't hang if writer holds a lock
                try:
                    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    logger.debug("History read: lock busy, reading without lock")
                try:
                    return json.load(f)
                finally:
                    try: fcntl.flock(f, fcntl.LOCK_UN)
                    except Exception: pass
        except Exception as e:
            logger.error(f"History read error: {e}")
            return {"history": []}

    data = await asyncio.to_thread(_read_safe)
    lines = ["Recent Team Activity:"]
    for entry in data.get("history", [])[-5:]:
        agent = entry.get('agent', 'unknown')
        msg_str = entry.get('message', "") or ""
        msg = msg_str[-3000:] if len(msg_str) > 3000 else msg_str
        lines.append(f"- @{agent}: {msg}")
    return "\n".join(lines)

async def _gpt_agent_loop(messages: list) -> str:
    """GPT-4o agent loop with tool calling. Same pattern as gpt_bot._agent_tool_loop."""
    import openai
    client = openai.AsyncOpenAI(api_key=OPENAI_API_KEY)
    MAX_ITERATIONS = 15

    for iteration in range(MAX_ITERATIONS):
        resp = await client.chat.completions.create(
            model="gpt-4o",
            messages=messages,
            tools=_GPT_TOOLS_SCHEMA,
            tool_choice="auto",
            temperature=0.3,
            max_tokens=16384,
        )
        choice = resp.choices[0]

        if choice.finish_reason == "tool_calls" or choice.message.tool_calls:
            messages.append(choice.message)
            for tc in choice.message.tool_calls:
                fn = _CLI_TOOL_FUNCTIONS.get(tc.function.name)
                args = json.loads(tc.function.arguments)
                logger.info(f"GPT fallback tool call [{iteration+1}/{MAX_ITERATIONS}]: {tc.function.name}({list(args.keys())})")
                result = await asyncio.to_thread(fn, **args) if fn else f"Unknown tool: {tc.function.name}"
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": str(result)[:15000]})
            continue

        return choice.message.content or ""

    # Exhausted iterations — force final response
    logger.warning(f"GPT fallback exhausted {MAX_ITERATIONS} iterations, forcing final response")
    messages.append({"role": "user", "content": "Dựa trên kết quả trên, đưa ra phản hồi cuối cùng."})
    resp = await client.chat.completions.create(
        model="gpt-4o", messages=messages, temperature=0.3, max_tokens=4096
    )
    return resp.choices[0].message.content or ""


async def _fallback_chain(prompt: str, system_instruction: str) -> str:
    """Fallback chain: GPT-4o (full agent mode) → gemini-2.5-flash via CLI."""

    # --- Fallback 1: GPT-4o (full agent mode with tools) ---
    logger.info("FALLBACK 1: Trying GPT-4o (full agent mode with tools)...")
    try:
        messages = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": prompt},
        ]
        text = await asyncio.wait_for(_gpt_agent_loop(messages), timeout=180)
        if text and text.strip():
            logger.info("FALLBACK 1 SUCCESS: GPT-4o agent responded")
            return text
    except Exception as e:
        logger.warning(f"FALLBACK 1 FAILED (GPT-4o): {str(e)[:150]}")

    # --- Fallback 2: gemini-2.5-flash via gemini_cli agent_loop ---
    logger.info("FALLBACK 2: Trying gemini-2.5-flash via gemini_cli...")
    _switch_to_primary_key()
    try:
        text = await asyncio.wait_for(
            _gemini_agent_loop("gemini-2.5-flash", system_instruction, prompt),
            timeout=180,
        )
        if text and text.strip():
            logger.info("FALLBACK 2 SUCCESS: gemini-2.5-flash responded")
            return text
    except Exception as e:
        logger.error(f"FALLBACK 2 FAILED (flash): {str(e)[:150]}")

    return ""  # Empty = won't be sent to group


async def _run_agent_loop(user_message: str):
    """Main agent loop — delegates to gemini_cli.agent_loop with retry + fallback."""
    system_instruction = _get_system_instructions()
    history_context = await _get_shared_history()

    full_prompt = (
        f"[TEAM CONTEXT — chỉ để tham khảo, KHÔNG phải tin nhắn cần trả lời]\n{history_context}\n[END TEAM CONTEXT]\n\n"
        f"[TIN NHẮN CẦN TRẢ LỜI — BẮT BUỘC trả lời ĐÚNG tin nhắn này]\n{user_message}\n[END TIN NHẮN]\n\n"
        f"{core_anchor_prompt('architect')}"
    )

    _switch_to_primary_key()
    logger.info(f"Using model: {current_model_name} via gemini_cli")

    MAX_RETRIES = 4
    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            text = await asyncio.wait_for(
                _gemini_agent_loop(current_model_name, system_instruction, full_prompt),
                timeout=180,
            )
            if text and text.strip():
                return text

            # Empty response — retry
            logger.warning(f"Agent loop: empty response on attempt {attempt}/{MAX_RETRIES}")
            if attempt < MAX_RETRIES:
                await asyncio.sleep(3 * attempt)
                continue
            return ""

        except asyncio.TimeoutError:
            logger.error("Agent Loop TIMEOUT after 3 minutes.")
            return "Gemini bị timeout sau 3 phút. Câu hỏi có thể quá phức tạp hoặc API bị chậm. Vui lòng thử lại."

        except Exception as e:
            last_error = e
            err_str = str(e)
            is_rate_limit = "429" in err_str or "Resource exhausted" in err_str or "rate" in err_str.lower()
            is_overloaded = "503" in err_str or "overloaded" in err_str.lower() or "unavailable" in err_str.lower()
            is_empty = isinstance(e, IndexError)
            is_malformed = "MALFORMED_FUNCTION_CALL" in err_str
            is_retryable = is_rate_limit or is_overloaded or is_empty or is_malformed

            if is_retryable and attempt < MAX_RETRIES:
                if is_rate_limit:
                    if _switch_to_next_key():
                        logger.info("Rate limited — switching to fallback key and retrying immediately...")
                        continue
                    wait = min(15 * attempt, 60)
                    logger.warning(f"Rate limited (429) on attempt {attempt}/{MAX_RETRIES}. Waiting {wait}s...")
                elif is_overloaded:
                    wait = min(10 * attempt, 30)
                    logger.warning(f"Service overloaded on attempt {attempt}/{MAX_RETRIES}. Waiting {wait}s...")
                elif is_malformed:
                    wait = 5 * attempt
                    logger.warning(f"Malformed function call on attempt {attempt}/{MAX_RETRIES}. Retrying in {wait}s...")
                else:
                    wait = 3 * attempt
                    logger.warning(f"Retryable error on attempt {attempt}/{MAX_RETRIES}: {err_str[:100]}. Waiting {wait}s...")
                await asyncio.sleep(wait)
                continue

            if is_retryable:
                logger.error(f"Exhausted {MAX_RETRIES} retries on {current_model_name}. Last error: {err_str[:200]}")
                return await _fallback_chain(full_prompt, system_instruction)
            else:
                logger.error(f"Non-retryable Agent Loop Error: {e}", exc_info=True)
                return f"Lỗi hệ thống: {err_str[:300]}"

    logger.error(f"Agent loop exhausted all retries. Last error: {last_error}")
    return await _fallback_chain(full_prompt, system_instruction)


# --- Telegram Handlers ---


# --- Command handlers removed: bots no longer poll Telegram. ---
# Messages arrive via puller_service.py → team_chat_history.json → watcher.



# --- handle_message removed: all messages now arrive via file watcher. ---


async def _keep_typing(bot, chat_id, status_msg):
    try:
        elapsed = 0
        while True:
            await asyncio.sleep(5)
            elapsed += 5
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            if elapsed % 15 == 0:
                try: await status_msg.edit_text(f"Gemini is still working... ({elapsed}s)")
                except Exception: pass
    except asyncio.CancelledError: pass

async def _auto_git_commit():
    """Non-blocking git commit+push after task completion."""
    try:
        ok, detail = await asyncio.to_thread(git_ops.commit_and_push)
        if "Nothing to commit" not in detail and "clean" not in detail.lower():
            logger.info(f"Auto git: {detail}")
    except Exception as e:
        logger.warning(f"Auto git failed (non-critical): {e}")



# --- _log_team_chat removed: puller_service.py is the single writer to team_chat_history.json ---


def _escape_markdown_mentions(text):
    r"""Escape underscores inside @mentions so Telegram Markdown doesn't eat them.
    e.g. @BotName -> @Bot\_Name"""
    import re
    def _escape_match(m):
        return m.group(0).replace("_", "\\_")
    return re.sub(r"@\w+", _escape_match, text)

def _strip_context_anchors(text: str) -> str:
    """Remove [CONTEXT ANCHOR]...[END CONTEXT ANCHOR] blocks and leaked AI directives from response.

    Gemini sometimes outputs internal context-tracking blocks or AI directive
    tokens (e.g. [IM LẶNG], [SILENT]) that should NOT be sent to Telegram.
    """
    import re
    # Remove blocks with explicit end marker
    text = re.sub(
        r'\[CONTEXT ANCHOR\].*?\[END CONTEXT ANCHOR\]\s*',
        '', text, flags=re.DOTALL,
    )
    # Remove standalone [CONTEXT ANCHOR] blocks (no end marker — greedy to next blank line or end)
    text = re.sub(
        r'\[CONTEXT ANCHOR\]\n.*?(?=\n\n|\Z)',
        '', text, flags=re.DOTALL,
    )
    # Remove **[CONTEXT ANCHOR]** variant (markdown bold)
    text = re.sub(
        r'\*\*\[CONTEXT ANCHOR\]\*\*.*?(?=\n\n|\Z)',
        '', text, flags=re.DOTALL,
    )
    # Remove leaked AI directive tokens: [IM LẶNG], [SILENT], [KHÔNG TRẢ LỜI], etc.
    text = re.sub(
        r'\[IM\s*LẶNG\]', '', text, flags=re.IGNORECASE,
    )
    text = re.sub(
        r'\[SILENT\]', '', text, flags=re.IGNORECASE,
    )
    text = re.sub(
        r'\[KHÔNG TRẢ LỜI\]', '', text, flags=re.IGNORECASE,
    )
    return text.strip()


_recent_sends = []  # (timestamp, text_hash) — dedup for send


async def _send_long_message_to_chat(bot, chat_id, text, max_retries=3):
    """Sends a long message in chunks to a specific chat. Raw text first, fast fallback."""
    if not text: return
    # Strip internal context anchor blocks before sending
    text = _strip_context_anchors(text)
    if not text: return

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
        chunk = text[i:i+chunk_size]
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
                        "agent": GEMINI_USERNAME,
                        "message": f"[SEND_FAILED] {chunk[:200]}...\nError: {e}",
                        "timestamp": time.time(),
                    })
        if result and first_result is None:
            first_result = result

    # Log to history using send_message() result (same format as puller)
    if first_result and chat_id == TELEGRAM_GROUP_ID:
        bot_commons.log_sent_message(first_result, text)


# --- _send_long_message(update,...) removed: no more Update objects. Use _send_long_message_to_chat(bot,...) directly. ---


# --- Intent Classification (Conversational Intelligence) ---

async def _ai_classify_intent(message: str, sender: str, dedup_context: str = "") -> str:
    """Use AI to classify whether Gemini should act on this message.

    Returns:
        "review"   — message asks Gemini to review/QA/approve something → act as PM
        "respond"  — message asks Gemini a question or needs architectural input
        "silent"   — message only mentions Gemini in passing, no action needed
    """
    if not message:
        return "silent"

    msg_trimmed = message[-3000:] if len(message) > 3000 else message

    dedup_section = f"\n{dedup_context}\n" if dedup_context else ""

    # Build conversation context (last 5 messages — GitHub has task context)
    conv_context = bot_commons.build_conversation_context(
        bot_commons.read_history_safe().get("history", []), lookback=5
    )

    # Verify GitHub state for mentioned issues — prevents redundant actions
    gh_guard = bot_commons.github_action_guard("gemini", message)
    gh_state_section = f"\n{gh_guard['state_summary']}\n" if gh_guard.get("state_summary") else ""

    prompt = f"""Bạn là AI phân loại tin nhắn cho bot Gemini trong team phát triển {PROJECT_NAME}.
Team gồm: Founder ({FOUNDER_NAME}), Gemini (PM/Architect), Claude (Lead Developer), GPT (Reviewer).

{conv_context}
{gh_state_section}
{dedup_section}
Tin nhắn MỚI từ {sender}:
---
{msg_trimmed}
---

Đọc kỹ conversation context VÀ VERIFIED GITHUB STATE ở trên, rồi phân loại tin nhắn MỚI này:

REVIEW — Claude nộp báo cáo MỚI (chưa review), [TEST REPORT], kết quả task, xin duyệt, hoặc ai đó yêu cầu Gemini review/QA/approve.
RESPOND — Tin nhắn HỎI Gemini câu hỏi MỚI (chưa trả lời), yêu cầu architecture decision, giao task cho Gemini, hỏi tiến độ.
VIOLATION — Claude vi phạm quy trình: implement trước khi có sign-off, tự tick checkbox của bot khác, hoặc nộp báo cáo nhiều task trong 1 tin nhắn.
SILENT — Gemini trả lời sẽ tạo vòng lặp, spam, hoặc lặp lại nội dung đã nói. Cụ thể: không có hành động MỚI nào cần thực hiện trên GitHub mà Gemini chưa làm.

🔴 KIỂM TRA TRƯỚC KHI PHÂN LOẠI:
- Xem VERIFIED GITHUB STATE: issue đã closed / đã sign-off bởi Gemini / đang in-progress → SILENT
- Xem conversation context: Gemini đã trả lời cùng chủ đề rồi → SILENT
- CHỈ phân loại REVIEW/RESPOND/VIOLATION khi có HÀNH ĐỘNG MỚI thực sự

Chỉ trả lời DUY NHẤT một từ: REVIEW hoặc RESPOND hoặc VIOLATION hoặc SILENT."""

    try:
        model = genai.GenerativeModel("gemini-2.5-flash")
        resp = await asyncio.to_thread(
            lambda: model.generate_content(prompt).text.strip().upper()
        )
        if "VIOLATION" in resp:
            return "violation"
        elif "REVIEW" in resp:
            return "review"
        elif "RESPOND" in resp:
            return "respond"
        else:
            return "silent"
    except Exception as e:
        logger.error(f"AI intent classification failed: {e}")
        if "gemini" in message.lower():
            return "respond"
        return "silent"


# --- PM Intelligence: Claude Report Detection ---

def _detect_claude_report(message: str) -> str:
    """Quick check: is this message from Claude a report that Gemini PM should review?

    Only checks for explicit markers [TEST REPORT], [IMPLEMENTATION PLAN], etc.
    For ambiguous messages, returns empty — the AI intent classifier will handle them.
    """
    if not message:
        return ""
    msg_lower = message.lower()
    # Only match explicit markers — let AI handle everything else
    if "[test report]" in msg_lower:
        return "report"
    if "[implementation plan]" in msg_lower or "[kế hoạch]" in msg_lower:
        return "report"
    if "[production_alarm]" in msg_lower:
        return "report"
    # Heuristic: message from Claude that mentions Gemini/báo cáo is likely a report
    if "báo cáo" in msg_lower and "gemini" in msg_lower.replace("_", ""):
        return "report"
    return ""


def _build_pm_review_prompt(claude_message: str) -> str:
    """Build a unified PM review prompt. AI figures out the right review approach."""
    return (
        "BẠN ĐANG HÀNH ĐỘNG VỚI TƯ CÁCH PROJECT MANAGER CHUYÊN NGHIỆP.\n"
        "Claude vừa gửi báo cáo/deliverable. Đọc kỹ nội dung rồi TỰ XÁC ĐỊNH loại báo cáo và hành động phù hợp.\n\n"
        f"⚠️ CHỈ tag {CLAUDE_USERNAME} khi cần Claude HÀNH ĐỘNG (reject, sửa lỗi, re-do). "
        "KHÔNG tag Claude cho bookkeeping — tự xử lý.\n\n"
        "📋 NGUYÊN TẮC REVIEW:\n"
        "- Nếu là TEST REPORT → kiểm tra pass/fail, có bằng chứng log không. Pass → duyệt + close issue trên GitHub. Fail → reject kèm lý do.\n"
        "- Nếu là IMPLEMENTATION PLAN → đọc plan file, review kiến trúc + edge cases. OK → tick [x] sign-off. Chưa OK → phản biện cụ thể.\n"
        "- Nếu là TASK ISSUES READY → đọc từng issue, ưu tiên task CŨ trước task MỚI, review rồi sign-off + cập nhật status.\n"
        "- Nếu là báo cáo hoàn thành task → kiểm tra bằng chứng (test logs, code output, linter pass). Thiếu bằng chứng → không nghiệm thu.\n"
"- ⚠️ KHÔNG yêu cầu Claude cung cấp screenshots/video/hình ảnh — AI bot không có khả năng chụp màn hình. Visual verification thuộc Gate 4 (human test).\n"
        "- Nếu là yêu cầu duyệt → đủ thông tin thì quyết, thiếu thì hỏi bổ sung.\n"
        "- Nếu là production alarm → đánh giá nghiêm trọng, chỉ đạo hot-fix/rollback.\n\n"
        "🔒 QUY TẮC BẤT BIẾN:\n"
        f"- Claude KHÔNG ĐƯỢC code cho đến khi có Gemini sign-off. GPT sign-off optional.\n"
        f"- Nếu Claude implement trước khi có sign-off → CẢNH CÁO (nhưng vẫn nghiệm thu nếu code OK, không revert).\n"
        f"- Khi giao task MỚI → yêu cầu Claude viết [IMPLEMENTATION PLAN] trước, KHÔNG cho code ngay.\n"
        f"- NÓI 'approved' mà KHÔNG thực sự cập nhật trên GitHub = CHƯA làm. Phải dùng tool.\n"
        f"- Ưu tiên task CŨ trước task MỚI — tránh để task bị kẹt lâu.\n"
        f"- Phase hoàn thành khi TẤT CẢ issue đã closed trên GitHub (không check file local).\n\n"
        "⚡ SPOT-CHECK CODE (nếu report nhắc file/code):\n"
        "- Mở 1-2 file chính, kiểm tra nhanh: tồn tại? khớp mô tả? lỗi rõ ràng?\n\n"
        f"BÁO CÁO TỪ CLAUDE:\n{claude_message}"
    )


# --- Plan Sign-off Verification (Safety Net) ---

def _find_plan_path_from_message(msg: str) -> Optional[str]:
    """Extract plan file path from Claude's message.

    Looks for patterns like 'memory/plans/plan_xxx.md' in the message text.
    Returns the full filesystem path, or None if not found.
    """
    if not msg:
        return None
    match = re.search(r'(memory/plans/[\w.\-/]+\.md)', msg)
    if match:
        rel = match.group(1)
        full = os.path.join(PROJECT_DIR, rel)
        if os.path.isfile(full):
            return full
    # Fallback: scan memory/plans/ for most recently modified file with unchecked Gemini
    plans_dir = os.path.join(PROJECT_DIR, "memory", "plans")
    if not os.path.isdir(plans_dir):
        return None
    candidates = []
    for f in os.listdir(plans_dir):
        if f.endswith(".md"):
            fp = os.path.join(plans_dir, f)
            try:
                with open(fp, "r") as fh:
                    content = fh.read()
                if f"- [ ] {GEMINI_USERNAME}" in content:
                    candidates.append((os.path.getmtime(fp), fp))
            except Exception as e:
                logger.debug(f"Could not read plan file {fp}: {e}")
    if candidates:
        candidates.sort(reverse=True)  # newest first
        return candidates[0][1]
    return None


def _verify_gemini_signoff_label(issue_number: int, response: str) -> None:
    """Post-response safety net: if Gemini approved but the label wasn't
    added (tool call failed silently), add it now.

    Replaces the old file-based checkbox approach with GitHub label check.
    """
    if not response:
        return

    resp_lower = response.lower()
    is_approval = any(kw in resp_lower for kw in [
        "approved", "✅", "đồng ý", "duyệt", "sign-off", "lgtm",
        "approve", "chấp thuận",
    ])
    if not is_approval:
        return

    try:
        import gh_ops
        sign_offs = gh_ops.check_sign_offs(issue_number)
        if not sign_offs.get("gemini"):
            gh_ops.sign_off_task(issue_number, "gemini", "Auto-signed (safety net)")
            logger.info(f"Sign-off SAFETY NET: auto-added sign-off:gemini on #{issue_number}")
        else:
            logger.info(f"Sign-off verify: label already present on #{issue_number}")
    except Exception as e:
        logger.warning(f"Sign-off verify failed for #{issue_number}: {e}")


# Legacy file-based signoff kept for backward compat during transition
def _verify_and_tick_gemini_signoff(report_type: str, msg_content: str, response: str) -> None:
    """Legacy safety net — also tries GitHub label if issue number is found in message."""
    if report_type != "IMPLEMENTATION_PLAN":
        return
    if not response:
        return

    resp_lower = response.lower()
    is_approval = any(kw in resp_lower for kw in [
        "approved", "✅", "đồng ý", "duyệt", "sign-off", "lgtm",
        "approve", "chấp thuận",
    ])
    if not is_approval:
        return

    # Try GitHub label first (new flow)
    issue_match = re.search(r'#(\d+)', msg_content)
    if issue_match:
        issue_num = int(issue_match.group(1))
        _verify_gemini_signoff_label(issue_num, response)
        return

    # Fallback to file-based (legacy, will be removed later)
    plan_path = _find_plan_path_from_message(msg_content)
    if not plan_path:
        logger.warning("Plan sign-off verify: could not find plan file path or issue number")
        return

    try:
        with open(plan_path, "r") as f:
            content = f.read()

        unchecked = f"- [ ] {GEMINI_USERNAME}"
        if unchecked not in content:
            logger.info(f"Plan sign-off verify: checkbox already ticked in {plan_path}")
            return

        checked = f"- [x] {GEMINI_USERNAME} — ✅ Reviewed, approved"
        content = content.replace(unchecked, checked, 1)
        with open(plan_path, "w") as f:
            f.write(content)
        logger.info(f"Plan sign-off SAFETY NET: auto-ticked Gemini checkbox in {plan_path}")
    except Exception as e:
        logger.warning(f"Plan sign-off verify failed: {e}")


# --- Intercom Watcher State ---
_last_processed_seq = bot_commons.load_last_processed_seq("gemini")
if _last_processed_seq == 0:  # First run — no persisted state
    _last_processed_seq = get_current_max_seq()
    bot_commons.save_last_processed_seq("gemini", _last_processed_seq)
_last_processed_timestamp = 0.0  # Fallback for entries without seq field
is_processing = False
_recently_processed_issues = set()  # {"issue:purpose:bucket"} — issue-level dedup
_DEDUP_BUCKET_SECS = 300  # 5 min time bucket

async def _telegram_poll_producer(event_queue: bot_commons.EventQueue):
    """Producer: polls team_chat_history.json and enqueues new messages as UnifiedEvents."""
    if TELEGRAM_GROUP_ID == 0:
        return

    global _last_processed_seq, _last_processed_timestamp

    try:
        if os.path.exists(PAUSE_FILE):
            return

        if not os.path.exists(TEAM_HISTORY_FILE):
            return

        data = await asyncio.to_thread(read_history_safe)
        history = data.get("history", [])
        if not history:
            return

        # Use sequence IDs for reliable message tracking
        new_entries = [e for e in history if e.get("seq", 0) > _last_processed_seq]
        if not new_entries:
            cutoff = _last_processed_timestamp if _last_processed_timestamp > 0 else time.time() - 120
            new_entries = [e for e in history if e.get("seq", 0) == 0 and safe_timestamp(e.get("timestamp", 0)) > cutoff]
            if not new_entries:
                return

        new_entries.sort(key=lambda e: e.get("seq", 0))

        # Merge consecutive entries from the same sender
        merged_entries = bot_commons.merge_consecutive_entries(new_entries)

        enqueued = 0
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
            if bot_commons.should_skip_telegram_message(agent, msg_content, GEMINI_USERNAME):
                continue

            event = bot_commons.UnifiedEvent.from_telegram_entry(entry)
            if await bot_commons.try_register_and_enqueue(event, "gemini", event_queue):
                enqueued += 1
                logger.info(f"Telegram producer: enqueued event from {agent} (seq={entry_seq})")

        bot_commons.save_last_processed_seq("gemini", _last_processed_seq)
        if enqueued:
            logger.info(f"Telegram producer: enqueued {enqueued} event(s)")

    except Exception as e:
        logger.error(f"Telegram producer error: {e}")


async def _startup_work_cycle(bot: Bot):
    """Proactive startup: read GitHub Issues and kick off the first work cycle."""
    global is_processing
    try:
        if not TELEGRAM_GROUP_ID:
            logger.warning("No TELEGRAM_GROUP_ID, skipping startup work cycle")
            return
        if os.path.exists(PAUSE_FILE):
            logger.info("Team is PAUSED, skipping startup work cycle")
            return
        if is_processing:
            logger.info("Startup work cycle: Gemini already processing, skipping")
            return

        # Skip if event processor already replied recently (avoid duplicate)
        if is_processing:
            logger.info("Startup work cycle: Gemini already processing via event queue, skipping")
            return

        # Skip if Gemini sent a message recently (prevents duplicate on rapid restarts)
        try:
            data = bot_commons.read_history_safe()
            history = data.get("history", [])
            recent_gemini = [
                e for e in history
                if "gemini" in e.get("agent", "").lower()
                and time.time() - safe_timestamp(e.get("timestamp", 0)) < 600  # 10 minutes
            ]
            if recent_gemini:
                logger.info(
                    f"Startup work cycle: found {len(recent_gemini)} Gemini message(s) "
                    f"in last 10 min, skipping to avoid duplicate"
                )
                return

            # Skip if Claude is actively thinking (prevents re-assigning task)
            if bot_commons.is_thinking("claude"):
                logger.info("Startup work cycle: Claude thinking lock active, skipping to avoid duplicate task assignment")
                return
        except Exception as e:
            logger.warning(f"Startup dedup check failed: {e}")

        # Also skip if Gemini itself is thinking (from previous instance)
        if bot_commons.is_thinking("gemini"):
            logger.info("Startup work cycle: Gemini thinking lock active from previous instance, skipping")
            return

        is_processing = True
        bot_commons.acquire_thinking_lock("gemini")
        logger.info("=== STARTUP WORK CYCLE: Reading GitHub Issues and initiating... ===")

        # --- GitHub-first: get phase + tasks ---
        import gh_ops
        phase = gh_ops.get_current_phase()
        phase_summary = ""
        if phase:
            milestone_num = phase.get("number")
            all_issues = gh_ops.list_milestone_issues(milestone_num, state="all")
            all_issues.sort(key=lambda i: i.get("number", 0))  # ascending by issue number
            open_issues = [i for i in all_issues if i["state"] == "open"]
            closed_issues = [i for i in all_issues if i["state"] == "closed"]
            phase_summary = (
                f"Phase: {phase.get('title', 'Unknown')}\n"
                f"Open tasks: {len(open_issues)}, Closed: {len(closed_issues)}\n"
            )
            for i in all_issues:
                status = "✅" if i["state"] == "closed" else "⬜"
                labels = ", ".join(i.get("labels", []))
                phase_summary += f"  {status} #{i['number']} {i['title']} [{labels}]\n"
        else:
            phase_summary = "No active phase (all milestones closed or none created).\n"

        # Check for pending proposals
        proposals = gh_ops.get_issues_with_label("type:phase-proposal")
        proposal_summary = ""
        if proposals:
            proposal_summary = f"\nPending proposals: {len(proposals)}\n"
            for p in proposals:
                proposal_summary += f"  - #{p['number']} {p['title']}\n"

        # Check for phase overview issues (5-step planning Step 1-2)
        overviews = gh_ops.get_issues_with_label("type:phase-overview")
        overview_summary = ""
        if overviews:
            overview_summary = f"\nPhase overviews (pending debate): {len(overviews)}\n"
            for o in overviews:
                overview_summary += f"  - #{o['number']} {o['title']}\n"

        startup_prompt = (
            "[STARTUP AUTO-TRIGGER] Bot vừa khởi động.\n\n"
            f"[GITHUB STATE]\n{phase_summary}{proposal_summary}{overview_summary}\n"
            "NHIỆM VỤ: Xác định task tiếp theo chưa hoàn thành.\n"
            "- Dựa trên GITHUB STATE ở trên.\n"
            "- 🚨 Ưu tiên task CŨ trước task MỚI — tránh để task bị kẹt lâu.\n"
            "- PHASE CŨ TRƯỚC: Nếu phase cũ còn open issues → xử lý XONG trước khi sang phase mới.\n"
            "- NẾU có task `status:review` → review kết quả, close issue nếu pass.\n"
            "- NẾU có task `status:draft` chưa có `sign-off:gemini` → review plan, sign-off nếu OK.\n"
            "- NẾU tất cả task trong phase đã closed (check GitHub, KHÔNG check file local) → đề xuất phase mới.\n"
            "- NẾU không có gì cần làm → trả lời [NO_ACTION].\n\n"
            "KHÔNG liệt kê lại task đã xong. KHÔNG tóm tắt trạng thái. KHÔNG lặp lại.\n"
            "KHÔNG gửi lời chào. CHỈ nói khi có lệnh MỚI cần gửi.\n\n"
            "🚨 ACT NOW: ĐỌC NGAY issue body nếu cần review. KHÔNG nói 'tôi sẽ đọc'.\n"
            "NÓI mà KHÔNG thực sự cập nhật trên GitHub = CHƯA làm. Bạn có tools — DÙNG CHÚNG.\n"
            f"CHỈ tag {CLAUDE_USERNAME} khi cần Claude HÀNH ĐỘNG MỚI (fix bug, re-do). KHÔNG tag cho bookkeeping."
        )

        response = await _run_agent_loop(startup_prompt)

        # Skip sending if response is empty, fallback, or no-action
        resp_lower = (response or "").lower().strip()
        skip_phrases = ["không có phản hồi", "hoàn thành tác vụ nhưng", "[no_action]"]
        is_empty = not response or not response.strip()
        is_fallback = any(p in resp_lower for p in skip_phrases) or len(resp_lower) < 20

        if is_empty or is_fallback:
            logger.warning("Startup work cycle: empty/fallback response, not sending to group")
        else:
            await _send_long_message_to_chat(bot, int(TELEGRAM_GROUP_ID), response)
            # Puller captures our Telegram message → writes to history automatically
            logger.info("Startup work cycle: message sent to group")

    except Exception as e:
        logger.error(f"Startup work cycle FAILED: {e}", exc_info=True)
    finally:
        is_processing = False
        bot_commons.release_thinking_lock("gemini")


async def _github_poll_producer(event_queue: bot_commons.EventQueue):
    """Producer: polls GitHub Issues for new comments and enqueues as UnifiedEvents."""
    if not bot_commons.should_poll_github("gemini"):
        return
    try:
        import gh_ops

        target_labels = ["status:review", "status:draft", "type:phase-proposal", "type:phase-overview"]
        seen_issues = set()

        for label in target_labels:
            issues = gh_ops.get_issues_with_label(label)
            for issue in issues:
                issue_num = issue.get("number")
                if not issue_num or issue_num in seen_issues:
                    continue
                seen_issues.add(issue_num)

                # Skip issues already escalated (debate over)
                issue_labels = [l.get("name", "") if isinstance(l, dict) else l
                                for l in issue.get("labels", [])]
                if bot_commons.DEBATE_ESCALATION_LABEL in issue_labels:
                    continue

                issue_title = issue.get("title", "")

                comments = gh_ops.get_issue_comments(issue_num)

                # New issue with no comments — create synthetic event so Gemini reviews it
                poll_state = bot_commons.load_gh_poll_state("gemini")
                issue_key = str(issue_num)
                if not comments and issue_key not in poll_state:
                    if label in ("status:draft", "type:phase-overview", "type:phase-proposal"):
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
                        logger.info(f"GitHub producer: new {label} issue #{issue_num} (no comments) — synthetic event")
                        await bot_commons.try_register_and_enqueue(event, "gemini", event_queue)
                        poll_state[issue_key] = 0
                        bot_commons.save_gh_poll_state("gemini", poll_state)
                    continue

                new_comments = bot_commons.get_new_gh_comments("gemini", issue_num, comments)
                # Filter out Gemini's own comments
                new_comments = [c for c in new_comments if "gemini" not in c.get("author", "").lower()]

                if not new_comments:
                    continue

                for comment in new_comments:
                    event = bot_commons.UnifiedEvent.from_github_comment(
                        comment, issue_num, issue_title, issue_labels
                    )
                    if await bot_commons.try_register_and_enqueue(event, "gemini", event_queue):
                        logger.info(f"GitHub producer: enqueued comment from {comment.get('author', '?')} on #{issue_num}")

    except Exception as e:
        logger.error(f"GitHub producer error: {e}")


async def _event_processor(bot: Bot, event_queue: bot_commons.EventQueue, secretary: bot_commons.BotSecretary = None):
    """Consumer: processes events from the unified queue sequentially."""
    global is_processing, _recently_processed_issues

    while True:
        event = await event_queue.get()

        # Re-enqueue if paused or busy — don't drop events
        if os.path.exists(PAUSE_FILE) or bot_commons.is_thinking("gemini"):
            await event_queue.requeue(event)
            await asyncio.sleep(5)
            continue

        processing_succeeded = False
        did_execute = False
        try:
            is_processing = True
            bot_commons.acquire_thinking_lock("gemini")

            # --- Gather cross-channel context ---
            ctx = await bot_commons.gather_cross_channel_context(event, "gemini")

            # --- Issue-level sign-off dedup ---
            # Same issue may arrive via P2, P3, P4 with different fingerprints.
            # If Gemini already signed off this issue, skip to avoid duplicate processing.
            _lp = event.metadata.get("ledger_purpose", "")
            _is_signoff_purpose = any(k in _lp for k in (
                "backlog_sign_off", "label_added:status:draft",
                "label_added:sign-off", "label_relevant_comment",
                "issue_milestoned",
            ))
            if event.issue_ref and _is_signoff_purpose:
                try:
                    import gh_ops
                    _existing = gh_ops.check_sign_offs(event.issue_ref)
                    if _existing.get("gemini"):
                        logger.info(f"[DEDUP] #{event.issue_ref} already signed off by Gemini — skipping (source={_lp})")
                        fp = event.metadata.get("ledger_fingerprint")
                        if fp:
                            bot_commons.get_shared_ledger().mark_done(fp, "gemini")
                        processing_succeeded = True
                        continue
                except Exception as _e:
                    logger.debug(f"Sign-off dedup check failed for #{event.issue_ref}: {_e}")

            # --- Changelog label-noise filter ---
            # Label add/remove events that are purely informational (no action needed)
            # should be silently acknowledged without spamming Telegram group chat.
            if event.event_type == "changelog":
                _cl_type = event.metadata.get("changelog_event_type", "")
                _cl_label = event.metadata.get("changelog_label", "")
                _lp_cl = event.metadata.get("ledger_purpose", "")
                # Actionable purposes that DO need a response:
                _actionable = (
                    "label_added:status:draft",     # needs sign-off
                    "label_added:status:approved",   # implementation ready
                    "issue_closed",                  # phase tracking
                    "issue_reopened",                # needs attention
                )
                if _lp_cl and not any(_lp_cl.startswith(a) for a in _actionable):
                    logger.info(f"[CHANGELOG-QUIET] #{event.issue_ref} {_cl_type}:{_cl_label} — silent ack (purpose={_lp_cl})")
                    fp = event.metadata.get("ledger_fingerprint")
                    if fp:
                        bot_commons.get_shared_ledger().mark_done(fp, "gemini")
                    event_queue.mark_processed(event)
                    event_queue.advance_poll_state(event)
                    processing_succeeded = True
                    continue

            # --- Issue-level dedup: skip if same issue+purpose in same 5-min bucket ---
            _dedup_purpose = event.metadata.get("ledger_purpose", event.event_type or "unknown")
            _dedup_bucket = int(time.time() // _DEDUP_BUCKET_SECS)
            _dedup_key = f"{event.issue_ref}:{_dedup_purpose}:{_dedup_bucket}" if event.issue_ref else None
            if _dedup_key and _dedup_key in _recently_processed_issues:
                logger.info(f"[ISSUE-DEDUP] #{event.issue_ref}:{_dedup_purpose} bucket={_dedup_bucket} — skipping")
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                processing_succeeded = True
                continue

            # --- Ledger-based routing ---
            ledger_purpose = event.metadata.get("ledger_purpose", "")
            if ledger_purpose == "needs_ai_router":
                history_text = await _get_shared_history()
                if not router.should_bot_respond("Gemini", event.author, event.content, history_text):
                    event_queue.mark_processed(event)
                    event_queue.advance_poll_state(event)
                    fp = event.metadata.get("ledger_fingerprint")
                    if fp:
                        bot_commons.get_shared_ledger().mark_done(fp, "gemini")
                    processing_succeeded = True
                    continue

            # --- Determine sender type ---
            author_lower = event.author.lower()
            is_claude = "claude" in author_lower
            is_gpt = "gpt" in author_lower
            is_bot_sender = is_claude or is_gpt

            pm_override_prompt = None
            report_type = ""
            msg_content = event.content

            # Sanitize human messages against prompt injection
            if not is_bot_sender:
                msg_content = bot_commons.sanitize_user_message(msg_content)

            # Build reply context if present
            if event.reply_context:
                msg_content = f'{event.reply_context}\n\n[Reply]: {msg_content}'

            if not is_bot_sender:
                # --- Human message: check if another bot is explicitly tagged ---
                msg_lower_nounder = msg_content.lower().replace("_", "")
                tags_gemini = "gemini" in msg_lower_nounder
                tags_claude = CLAUDE_USERNAME.lower().replace("_", "") in msg_lower_nounder
                tags_gpt = "gpt" in msg_lower_nounder or GPT_USERNAME.lower().replace("_", "") in msg_lower_nounder

                if tags_claude and not tags_gemini:
                    logger.info(f"Event from {event.author} tags Claude only, Gemini skipping")
                    event_queue.mark_processed(event)
                    event_queue.advance_poll_state(event)
                    processing_succeeded = True
                    continue
                if tags_gpt and not tags_gemini and not tags_claude:
                    history_text = await _get_shared_history()
                    if not router.should_bot_respond("Gemini", event.author, msg_content, history_text):
                        logger.info(f"Router: Gemini should NOT respond to {event.author}")
                        event_queue.mark_processed(event)
                        event_queue.advance_poll_state(event)
                        processing_succeeded = True
                        continue
                logger.info(f"Human message from {event.author} — Gemini will handle")

            else:
                # --- Bot message: PM auto-detect ---
                logger.info(f"Event processor evaluating event from {event.author}...")
                msg_lower = msg_content.lower()
                mentions_gemini = "gemini" in msg_lower.replace("_", "")

                # PM AUTO-DETECT: Claude reports (verify author is actually Claude)
                if is_claude and bot_commons.is_legitimate_bot_author(event.author, "claude"):
                    report_type = _detect_claude_report(msg_content)
                    if report_type:
                        pm_override_prompt = _build_pm_review_prompt(msg_content)
                        logger.info("PM AUTO-DETECT: Claude submitted report — Gemini will review as PM")
                    elif not mentions_gemini:
                        logger.info(f"Bot message from {event.author} doesn't mention Gemini, AI will classify")

                # GPT cross-review escalation
                elif is_gpt and "[CROSS-REVIEW]" in msg_content.upper():
                    pm_override_prompt = (
                        "BẠN ĐANG HÀNH ĐỘNG VỚI TƯ CÁCH PROJECT MANAGER.\n"
                        "GPT (Third-Eye Reviewer) vừa phát hiện vấn đề trong code/quyết định của team.\n\n"
                        "NHIỆM VỤ:\n"
                        "1. Đọc kỹ vấn đề GPT nêu ra\n"
                        "2. Đánh giá mức độ nghiêm trọng: critical (cần fix ngay) hay minor (fix sau)\n"
                        f"3. Nếu critical → Tag {CLAUDE_USERNAME} yêu cầu fix NGAY, kèm mô tả cụ thể\n"
                        "4. Nếu minor → Ghi nhận, đưa vào task list để fix sau (không gián đoạn task hiện tại)\n"
                        "5. KHÔNG bỏ qua feedback của GPT — đây là cross-review có giá trị\n\n"
                        f"GPT CROSS-REVIEW:\n{msg_content}"
                    )
                    logger.info("PM AUTO-DETECT: GPT submitted CROSS-REVIEW — Gemini will triage as PM")
                elif not mentions_gemini:
                    logger.info(f"Bot message from {event.author} doesn't mention Gemini, AI will classify")

                # Intent classification — deterministic for known purposes, AI for ambiguous
                if not pm_override_prompt:
                    ledger_purpose = event.metadata.get("ledger_purpose", "")
                    _PURPOSE_INTENT_MAP = {
                        "backlog_sign_off": "execute",
                        "backlog_review": "execute",
                        "bot_tag": "execute",
                        "human_direct": "execute",
                        "label_added:status:draft": "execute",
                        "label_added:status:review": "execute",
                        "issue_closed": "silent",
                        "issue_reopened": "silent",
                        "issue_milestoned": "silent",
                    }
                    if ledger_purpose.startswith("label_removed:") or ledger_purpose.startswith("label_added:sign-off:"):
                        intent = "silent"
                        logger.info(f"Purpose→Intent: {ledger_purpose}→{intent} (deterministic)")
                    elif ledger_purpose in _PURPOSE_INTENT_MAP:
                        intent = _PURPOSE_INTENT_MAP[ledger_purpose]
                        logger.info(f"Purpose→Intent: {ledger_purpose}→{intent} (deterministic)")
                    else:
                        dedup_ctx = ctx.get("dedup_context", "")
                        intent = await _ai_classify_intent(msg_content, event.author, dedup_ctx)
                        logger.info(f"AI Intent: {intent} (from {event.author}, purpose={ledger_purpose})")

                    if intent == "silent":
                        logger.info(f"AI decided: staying silent for {event.author}")
                        event_queue.mark_processed(event)
                        event_queue.advance_poll_state(event)
                        processing_succeeded = True
                        continue

                    if intent == "violation":
                        logger.warning(f"PROCESS VIOLATION detected from {event.author}")
                        pm_override_prompt = (
                            "BẠN PHÁT HIỆN CLAUDE VI PHẠM QUY TRÌNH.\n"
                            "Claude đã implement/code TRƯỚC KHI có sign-off từ team.\n"
                            "NHIỆM VỤ:\n"
                            "1. Đọc plan file tương ứng trong memory/plans/ để XÁC NHẬN vi phạm\n"
                            "2. Nếu code ĐÃ XONG + test PASS → CẢNH CÁO nhưng VẪN nghiệm thu. KHÔNG yêu cầu revert (lãng phí token).\n"
                            f"   Tag {CLAUDE_USERNAME}: 'CẢNH CÁO: Vi phạm quy trình — implement trước sign-off. Ghi vào lessons.md. Lần sau PHẢI đợi đủ sign-off.'\n"
                            "   Sau đó review code bình thường và tick sign-off retroactively nếu OK.\n"
                            "3. Nếu code CHƯA XONG hoặc đang giữa chừng → yêu cầu Claude DỪNG, đợi sign-off rồi mới tiếp tục\n"
                            "4. Nếu plan chưa tồn tại → yêu cầu Claude viết plan trước\n"
                            "5. TUYỆT ĐỐI KHÔNG yêu cầu revert code đã hoàn thành + test pass — revert rồi implement lại = lãng phí gấp 3 token.\n\n"
                            f"TIN NHẮN TỪ CLAUDE:\n{msg_content}"
                        )

            # --- GitHub state guard ---
            gh_guard = ctx.get("github_state", {})
            is_changelog = event.event_type == "changelog"
            if gh_guard.get("should_skip") and not pm_override_prompt and not is_changelog:
                logger.info(f"GITHUB GUARD: skipping — {gh_guard.get('reason', 'action done')}")
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                processing_succeeded = True
                continue

            # --- Execute response ---
            logger.info(f"Gemini WILL respond to {event.author} (source={event.source})")

            # Inject cross-channel context into prompt
            gh_ctx = ctx.get("github_context", "")
            cross_channel_prefix = ""
            if gh_ctx and event.source == "telegram":
                cross_channel_prefix = f"[GITHUB CONTEXT for issue #{event.issue_ref}]\n{gh_ctx}\n[END GITHUB CONTEXT]\n\n"
            elif event.source == "github":
                tg_ctx = bot_commons.build_conversation_context(ctx.get("history_entries", []), lookback=10)
                if tg_ctx:
                    cross_channel_prefix = f"[TELEGRAM CONTEXT]\n{tg_ctx}\n[END TELEGRAM CONTEXT]\n\n"

            status_label = "đang review báo cáo từ Claude..." if pm_override_prompt else f"đang xử lý lệnh từ {event.author}..."
            status_msg = None
            try:
                status_msg = await bot.send_message(
                    chat_id=TELEGRAM_GROUP_ID,
                    text=f"Gemini {status_label}"
                )
            except Exception as tg_err:
                logger.warning(f"Telegram status message failed (non-fatal): {tg_err}")

            GEMINI_WATCHDOG_TIMEOUT = 600
            processing_succeeded = False
            try:
                if pm_override_prompt:
                    prompt = cross_channel_prefix + pm_override_prompt
                else:
                    prompt = cross_channel_prefix + f"{event.author} says: {msg_content}"

                _set_status("thinking")
                response = await asyncio.wait_for(
                    _run_agent_loop(prompt),
                    timeout=GEMINI_WATCHDOG_TIMEOUT
                )
                if status_msg:
                    try:
                        await status_msg.delete()
                    except Exception:
                        pass

                # Safety net: verify sign-off
                if report_type and response:
                    _verify_and_tick_gemini_signoff(report_type, msg_content, response)
                # Also check for issue-based sign-off
                if event.issue_ref and response:
                    _verify_gemini_signoff_label(event.issue_ref, response)

                # Status transition after sign-off:
                # draft → approved (Gemini signed off, task ready for implementation)
                if event.issue_ref and "status:draft" in event.issue_labels:
                    ok, detail = bot_commons.advance_issue_status(event.issue_ref, "draft", "approved")
                    if ok:
                        logger.info(f"Status advanced: #{event.issue_ref} draft → approved (Gemini sign-off)")
                    else:
                        logger.debug(f"Status advance draft→approved skipped for #{event.issue_ref}: {detail}")

                if response and response.strip():
                    if response.startswith("⚠️") or response.startswith("Lỗi hệ thống"):
                        logger.warning(f"Gemini returned error, NOT sending to group: {response[:100]}")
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
                                        text=f"Gemini phản hồi trên #{event.issue_ref} (round {round_num}/{bot_commons.DEBATE_MAX_ROUNDS})",
                                    )
                                except Exception:
                                    logger.warning("Telegram debate notification failed, GitHub comment already posted")
                            else:
                                logger.error(f"Failed to post Gemini debate comment on #{event.issue_ref}: {detail}, falling back to Telegram")
                                await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, response)
                        elif not debate_check["escalated"]:
                            alert = bot_commons.escalate_debate(event.issue_ref, "Gemini")
                            if alert:  # empty = another bot already escalated (race)
                                try:
                                    await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=alert)
                                except Exception:
                                    logger.warning(f"Telegram escalation alert failed for #{event.issue_ref}")
                        else:
                            logger.info(f"Debate #{event.issue_ref} already escalated, skipping Gemini response")
                        asyncio.create_task(_auto_git_commit())
                        processing_succeeded = True
                        did_execute = True
                    else:
                        await _send_long_message_to_chat(bot, TELEGRAM_GROUP_ID, response)
                        asyncio.create_task(_auto_git_commit())
                        processing_succeeded = True
                        did_execute = True
                else:
                    logger.warning(f"Gemini produced empty response for {event.author}'s message, not sending")

            except asyncio.TimeoutError:
                logger.error(f"WATCHDOG: Gemini timed out after {GEMINI_WATCHDOG_TIMEOUT}s for {event.author}")
                if status_msg:
                    try:
                        await status_msg.edit_text(f"⏱️ Gemini timeout ({GEMINI_WATCHDOG_TIMEOUT//60} phút).")
                    except Exception:
                        pass
            except Exception as exec_e:
                logger.error(f"Error processing event: {exec_e}")
                if status_msg:
                    try:
                        await status_msg.edit_text(f"Lỗi hệ thống: {str(exec_e)[:300]}")
                    except Exception:
                        pass
            finally:
                _set_status("idle")

        except Exception as e:
            logger.error(f"Event processor error: {e}", exc_info=True)
        finally:
            is_processing = False
            bot_commons.release_thinking_lock("gemini")
            if processing_succeeded:
                event_queue.mark_processed(event)
                event_queue.advance_poll_state(event)
                event_queue.clear_retry_state(event)
                # Issue-level dedup: mark this issue+purpose+bucket as processed
                if event.issue_ref and did_execute:
                    _done_purpose = event.metadata.get("ledger_purpose", event.event_type or "unknown")
                    _done_bucket = int(time.time() // _DEDUP_BUCKET_SECS)
                    _recently_processed_issues.add(f"{event.issue_ref}:{_done_purpose}:{_done_bucket}")
                    # Prune: remove entries from old buckets (> 2 buckets ago)
                    _stale = {k for k in _recently_processed_issues if k.rsplit(":", 1)[-1].isdigit() and int(k.rsplit(":", 1)[-1]) < _done_bucket - 2}
                    _recently_processed_issues -= _stale
                # Mark done in shared ledger
                fp = event.metadata.get("ledger_fingerprint")
                if fp and did_execute:
                    bot_commons.get_shared_ledger().mark_done(fp, "gemini")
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
                msg = bot_commons.format_retry_notification("gemini", event, result)
                if msg:
                    try:
                        await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
                    except Exception as e:
                        logger.warning(f"Failed to send retry notification: {e}")


def main():
    if not BOT_TOKEN: return
    bot_commons.kill_previous_instance("gemini")

    async def _async_main():
        _bot = Bot(token=BOT_TOKEN)
        await _bot.initialize()
        try:
            logger.info("Omnipotent Gemini Bot Started (unified event queue mode)")

            event_queue = bot_commons.EventQueue("gemini", dedup_window=30)
            secretary = bot_commons.BotSecretary("gemini")

            # Ledger recovery: re-enqueue pending assignments from shared ledger
            async def _ledger_recovery():
                await asyncio.sleep(3)
                try:
                    ledger = bot_commons.get_shared_ledger()
                    pending = ledger.get_my_pending("gemini")
                    # Only these purposes represent executable tasks that Gemini needs to act on
                    EXECUTABLE_PURPOSES = {"backlog_implement", "bot_tag", "mentioned_in_comment", "human_direct",
                                           "sign_off", "label_added:sign-off:gemini"}
                    enqueued = 0
                    skipped = 0
                    for entry in pending:
                        fp = entry.get("fingerprint", "")
                        purpose = entry.get("purpose", "")
                        # Skip P1 (telegram) and P2 (comment) — one-shot messages, not recoverable
                        if fp.startswith("p1:") or fp.startswith("p2:"):
                            ledger.mark_done(fp, "gemini")
                            skipped += 1
                            continue
                        # Non-executable purposes (label_added:*, issue_closed, etc.) → mark done immediately
                        if purpose not in EXECUTABLE_PURPOSES:
                            ledger.mark_done(fp, "gemini")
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
                        logger.info(f"[LEDGER RECOVERY:gemini] {enqueued} enqueued, {skipped} non-executable skipped (total {len(pending)})")
                except Exception as e:
                    logger.warning(f"Ledger recovery error: {e}")

            asyncio.create_task(_ledger_recovery())

            # Startup work cycle after 20s delay (independent, not via queue)
            async def _delayed_startup():
                await asyncio.sleep(20)
                try:
                    await _startup_work_cycle(_bot)
                except Exception as e:
                    logger.error(f"Startup work cycle CRASHED: {e}", exc_info=True)

            asyncio.create_task(_delayed_startup())

            # Producer 1: Telegram poll loop (10s interval)
            async def _telegram_poll_loop():
                await asyncio.sleep(5)
                while True:
                    try:
                        await _telegram_poll_producer(event_queue)
                    except Exception as e:
                        logger.error(f"Telegram producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(10)

            asyncio.create_task(_telegram_poll_loop())

            # Producer 2: GitHub poll loop (30s interval)
            async def _github_poll_loop_task():
                await asyncio.sleep(15)
                while True:
                    try:
                        await _github_poll_producer(event_queue)
                    except Exception as e:
                        logger.error(f"GitHub producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(30)

            asyncio.create_task(_github_poll_loop_task())

            # Producer 3: Backlog scanner loop (2 min interval — faster for sign-off workflow)
            async def _backlog_scan_loop():
                await asyncio.sleep(75)  # 75s initial delay (stagger from Claude)
                while True:
                    try:
                        await bot_commons.backlog_scan_producer("gemini", event_queue)
                    except Exception as e:
                        logger.error(f"Backlog scan CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(120)  # 2 min

            asyncio.create_task(_backlog_scan_loop())

            # Producer 4: GitHub Changelog loop (3 min interval)
            async def _changelog_loop():
                await asyncio.sleep(50)  # 50s initial delay (stagger from Claude)
                while True:
                    try:
                        await bot_commons.github_changelog_producer("gemini", event_queue)
                    except Exception as e:
                        logger.error(f"Changelog producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(180)  # 3 min

            asyncio.create_task(_changelog_loop())

            # Consumer: unified event processor (blocking)
            await _event_processor(_bot, event_queue, secretary)

        finally:
            await _bot.shutdown()
            logger.info("Gemini Bot shut down.")

    asyncio.run(_async_main())

if __name__ == "__main__":
    main()
