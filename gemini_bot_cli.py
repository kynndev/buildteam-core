#!/usr/bin/env python3
"""Gemini CLI Bot — Forwards Telegram messages to Gemini CLI subprocess.

This is the CLI-subprocess version of gemini_bot.py. Instead of using the
google.generativeai SDK in-process, it delegates AI calls to the `gemini`
CLI binary, gaining session persistence (--resume), autonomous code exploration,
and GEMINI.md auto-loading.

Event processing, PM logic, and all producers are kept identical to gemini_bot.py.
Only the AI call layer (_run_agent_loop) is replaced.
"""

import asyncio
import fcntl
import json
import logging
import os

# API Keys (primary + fallbacks — used for _ai_classify_intent + SDK fallback)
import random as _random
import re
import time
import uuid
from typing import Optional

import google.generativeai as genai  # kept for _ai_classify_intent + fallback
from telegram import Bot

import bot_commons
import router
from bot_commons import get_current_max_seq, read_history_safe, safe_timestamp
from project_config import (
    CLAUDE_STATUS_FILE,
    CLAUDE_USERNAME,
    FOUNDER_NAME,
    GEMINI_API_KEY,
    GEMINI_LESSONS_FILE,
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
    GEMINI_SESSION_FILE as SESSION_FILE,
)
from project_config import (
    GEMINI_STATUS_FILE as STATUS_FILE,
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
        return False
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
logging.basicConfig(level=logging.INFO, format="%(asctime)s [GEMINI-CLI] [%(levelname)s] %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# --- Global State ---
chat_histories = {}
processing = set()
current_model_name = 'gemini-2.5-flash'

# Gemini CLI subprocess config
INACTIVITY_TIMEOUT = 600   # 10 min — kill if no output
GEMINI_CLI_MODEL = os.getenv("GEMINI_CLI_MODEL", "gemini-2.5-flash")
_active_gemini_proc = None  # Track for watchdog cleanup

# Gate 1 audit cache — avoid redundant GitHub API calls
_audit_cache = {"result": None, "ts": 0}
_AUDIT_CACHE_TTL = 300  # 5 minutes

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

# ===================================================================
# Session Management (cloned from claude_bot.py)
# ===================================================================

def _load_session(chat_id: int) -> Optional[str]:
    """Load last known Gemini CLI session_id from disk."""
    if not os.path.exists(SESSION_FILE):
        return None
    try:
        with open(SESSION_FILE, "r") as f:
            return json.load(f).get(str(chat_id))
    except Exception:
        return None

def _save_session(chat_id: int, session_id: str):
    """Save session_id to disk for crash persistence."""
    data = {}
    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r") as f:
                data = json.load(f)
        except Exception as e:
            logger.debug(f"Could not read session file: {e}")
    if session_id:
        data[str(chat_id)] = session_id
    else:
        data.pop(str(chat_id), None)
    os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
    with open(SESSION_FILE, "w") as f:
        json.dump(data, f)

# ===================================================================
# Gemini CLI Subprocess Runner
# ===================================================================

async def _run_gemini_cli(chat_id, message, _retry=False):
    """Run Gemini CLI as subprocess, return dict with status/message/session_id.

    Gemini CLI stream-json format:
      {"type":"init","session_id":"uuid","model":"..."}
      {"type":"message","role":"assistant","content":"chunk"}
      {"type":"tool_use","tool_name":"...","args":{}}
      {"type":"tool_result","tool_id":"...","output":"..."}
      {"type":"result","status":"success","stats":{}}
    """
    global _active_gemini_proc

    cmd = [
        "gemini",
        "-p", message,
        "--output-format", "stream-json",
        "-y",  # yolo mode — auto-approve all tools
        "-m", GEMINI_CLI_MODEL,
    ]

    session_id = _load_session(chat_id)
    if session_id:
        cmd.extend(["--resume", session_id])

    logger.info(f"Running Gemini CLI (retry={_retry}, session={'yes' if session_id else 'new'}): {message[:80]}")

    env = os.environ.copy()
    if GEMINI_KEY_PRIMARY and "GEMINI_API_KEY" not in env:
        env["GEMINI_API_KEY"] = GEMINI_KEY_PRIMARY

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=PROJECT_DIR,
        env=env,
    )
    _active_gemini_proc = proc
    bot_commons.update_thinking_lock_child("gemini", proc.pid)

    shared_state = {
        "session_id": session_id,
        "assistant_chunks": [],
        "status": "success",
        "error_message": "",
    }

    async def _read_stream(stream):
        line_buf = bytearray()
        while True:
            try:
                chunk = await asyncio.wait_for(stream.read(512), timeout=INACTIVITY_TIMEOUT)
            except asyncio.TimeoutError:
                logger.error(f"INACTIVITY: No output for {INACTIVITY_TIMEOUT}s — killing")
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
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    evt_type = obj.get("type", "")

                    # Capture session_id from init event
                    if evt_type == "init":
                        sid = obj.get("session_id")
                        if sid:
                            shared_state["session_id"] = sid
                            _save_session(chat_id, sid)
                            logger.info(f"Captured Gemini session_id: {sid}")

                    # Collect assistant text chunks
                    elif evt_type == "message" and obj.get("role") == "assistant":
                        content = obj.get("content", "")
                        if content:
                            shared_state["assistant_chunks"].append(content)

                    # Handle errors
                    elif evt_type == "error":
                        severity = obj.get("severity", "error")
                        msg = obj.get("message", "")
                        if severity == "error":
                            shared_state["status"] = "error"
                            shared_state["error_message"] = msg
                            logger.error(f"Gemini CLI error event: {msg[:200]}")

                    # Result = completion marker
                    elif evt_type == "result":
                        if obj.get("status") != "success":
                            shared_state["status"] = "error"

                except json.JSONDecodeError:
                    pass
                except Exception as e:
                    logger.debug(f"Stream parse error: {e}")

        # Process remaining buffer
        if line_buf:
            line = line_buf.decode('utf-8', errors='replace').strip()
            if line:
                try:
                    obj = json.loads(line)
                    evt_type = obj.get("type", "")
                    if evt_type == "init":
                        sid = obj.get("session_id")
                        if sid:
                            shared_state["session_id"] = sid
                            _save_session(chat_id, sid)
                    elif evt_type == "message" and obj.get("role") == "assistant":
                        content = obj.get("content", "")
                        if content:
                            shared_state["assistant_chunks"].append(content)
                except Exception as e:
                    logger.debug(f"Final buffer parse error: {e}")

    # Keep-alive task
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
    _active_gemini_proc = None

    # Build response from collected assistant chunks
    final_message = "".join(shared_state["assistant_chunks"])

    if not final_message:
        # Read stderr for diagnostics
        stderr_text = ""
        try:
            stderr_data = await asyncio.wait_for(proc.stderr.read(), timeout=5)
            stderr_text = stderr_data.decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        if stderr_text:
            logger.warning(f"Gemini CLI empty result, stderr: {stderr_text[:500]}")

        # Auto-retry with fresh session (once)
        if not _retry and session_id:
            logger.info("Empty response with session, clearing and retrying")
            _save_session(chat_id, "")
            return await _run_gemini_cli(chat_id, message, _retry=True)

        return {
            "status": "error",
            "message": f"Gemini CLI không trả về kết quả. {stderr_text[:300]}".strip(),
            "session_id": shared_state["session_id"],
        }

    return {
        "status": shared_state["status"],
        "message": final_message,
        "session_id": shared_state["session_id"],
    }

# ===================================================================
# System Instructions (kept for SDK fallback)
# ===================================================================

def _get_system_instructions():
    """Build the comprehensive system instruction for SDK fallback."""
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

# ===================================================================
# Shared History
# ===================================================================

def _format_history_entries(entries):
    return bot_commons.format_history_entries(entries)


async def _get_shared_history():
    """Fetch shared team history formatted for the agent."""
    def _read_safe():
        if not os.path.exists(TEAM_HISTORY_FILE):
            return {"history": []}
        try:
            with open(TEAM_HISTORY_FILE, "r") as f:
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
    return _format_history_entries(data.get("history", []))

# ===================================================================
# GPT Fallback (kept from gemini_bot.py)
# ===================================================================

async def _gpt_agent_loop(messages: list) -> str:
    """GPT-4o agent loop with tool calling."""
    import openai
    client = openai.AsyncOpenAI(api_key=OPENAI_API_KEY)

    # Import tool functions from gemini_cli for GPT fallback
    import gemini_cli
    gemini_cli.PROJECT_DIR = PROJECT_DIR
    from gemini_cli import GPT_TOOLS_SCHEMA as _GPT_TOOLS_SCHEMA
    from gemini_cli import TOOL_FUNCTIONS as _CLI_TOOL_FUNCTIONS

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

    logger.warning(f"GPT fallback exhausted {MAX_ITERATIONS} iterations, forcing final response")
    messages.append({"role": "user", "content": "Dựa trên kết quả trên, đưa ra phản hồi cuối cùng."})
    resp = await client.chat.completions.create(
        model="gpt-4o", messages=messages, temperature=0.3, max_tokens=4096
    )
    return resp.choices[0].message.content or ""

# ===================================================================
# Fallback Chain: SDK → GPT (reversed order from gemini_bot.py)
# ===================================================================

async def _fallback_chain(prompt: str, system_instruction: str) -> str:
    """Fallback chain: Gemini SDK → GPT-4o."""

    # Fallback 1: Gemini SDK (proven, existing code)
    _switch_to_primary_key()
    logger.info("FALLBACK 1: Trying Gemini SDK...")
    try:
        import gemini_cli
        gemini_cli.PROJECT_DIR = PROJECT_DIR
        from gemini_cli import agent_loop as _sdk_agent_loop
        text = await asyncio.wait_for(
            _sdk_agent_loop("gemini-2.5-flash", system_instruction, prompt),
            timeout=180,
        )
        if text and text.strip():
            logger.info("FALLBACK 1 SUCCESS: Gemini SDK responded")
            return text
    except Exception as e:
        logger.warning(f"FALLBACK 1 FAILED (Gemini SDK): {str(e)[:150]}")

    # Fallback 2: GPT-4o (full agent mode with tools)
    logger.info("FALLBACK 2: Trying GPT-4o...")
    try:
        messages = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": prompt},
        ]
        text = await asyncio.wait_for(_gpt_agent_loop(messages), timeout=180)
        if text and text.strip():
            logger.info("FALLBACK 2 SUCCESS: GPT-4o responded")
            return text
    except Exception as e:
        logger.error(f"FALLBACK 2 FAILED (GPT-4o): {str(e)[:150]}")

    return ""

# ===================================================================
# Main Agent Loop — Delegates to Gemini CLI subprocess
# ===================================================================

async def _run_agent_loop(user_message: str, history_context: str = None, intent: str = "execute") -> str:
    """Main agent loop — delegates to Gemini CLI subprocess."""
    if history_context is None:
        history_context = await _get_shared_history()

    # Tiered rules: full when executing/reviewing tasks, core-only for Q&A
    needs_process = intent in ("execute", "review")
    rules_context = bot_commons.load_rules("gemini", include_process=needs_process)

    # Load lessons learned (reinforced per request)
    lessons_context = ""
    if os.path.exists(GEMINI_LESSONS_FILE):
        try:
            with open(GEMINI_LESSONS_FILE, 'r') as lf:
                lessons_context = lf.read()
        except Exception as e:
            logger.debug(f"Could not read Gemini lessons file: {e}")

    # Note: core_anchor_prompt is NOT appended here — GEMINI.md already
    # contains it (auto-loaded by CLI). Appending would duplicate ~3,800 chars.
    rules_section = f"[RULES]\n{rules_context}\n[END RULES]\n\n" if rules_context else ""
    lessons_section = f"[LESSONS LEARNED — Đọc để tránh lặp lại sai lầm]\n{lessons_context}\n[END LESSONS]\n\n" if lessons_context else ""

    # Discovery Tree context injection
    tree_section = ""
    try:
        from discovery_tree import get_tree_summary, load_tree
        tree = load_tree()
        if tree:
            tree_section = f"[DISCOVERY TREE]\n{get_tree_summary(tree)}\n[END DISCOVERY TREE]\n\n"
    except Exception:
        pass

    full_prompt = (
        f"{rules_section}"
        f"{lessons_section}"
        f"{tree_section}"
        f"[TEAM CONTEXT — chỉ để tham khảo, KHÔNG phải tin nhắn cần trả lời]\n{history_context}\n[END TEAM CONTEXT]\n\n"
        f"[TIN NHẮN CẦN TRẢ LỜI — BẮT BUỘC trả lời ĐÚNG tin nhắn này]\n{user_message}\n[END TIN NHẮN]"
    )

    # Truncate if too large (GEMINI.md already has static instructions)
    MAX_PROMPT_CHARS = 60000
    if len(full_prompt) > MAX_PROMPT_CHARS:
        full_prompt = (
            f"{rules_section}"
            f"[TEAM CONTEXT]\n{history_context[-3000:]}\n[END TEAM CONTEXT]\n\n"
            f"[TIN NHẮN]\n{user_message}\n[END TIN NHẮN]"
        )

    logger.info(f"Using Gemini CLI model: {GEMINI_CLI_MODEL}")

    result_data = await _run_gemini_cli(TELEGRAM_GROUP_ID, full_prompt)

    if isinstance(result_data, dict):
        if result_data["status"] == "error":
            logger.warning("Gemini CLI failed, falling back to SDK/GPT")
            return await _fallback_chain(full_prompt, _get_system_instructions())
        return result_data.get("message", "")

    return ""

# ===================================================================
# Telegram Helpers (kept 100% from gemini_bot.py)
# ===================================================================




def _escape_markdown_mentions(text):
    """Escape underscores inside @mentions so Telegram Markdown doesn't eat them."""
    import re
    def _escape_match(m):
        return m.group(0).replace("_", "\\_")
    return re.sub(r"@\w+", _escape_match, text)



async def _send_long_message(bot, chat_id, text):
    """Wrapper around bot_commons.send_long_message_to_chat with Gemini-specific params."""
    await bot_commons.send_long_message_to_chat(
        bot, chat_id, text,
        bot_username=GEMINI_USERNAME, group_chat_id=TELEGRAM_GROUP_ID,
        escape_mentions_fn=_escape_markdown_mentions,
    )

# ===================================================================
# Intent Classification (kept 100% from gemini_bot.py — uses SDK)
# ===================================================================


async def _ai_classify_intent(message: str, sender: str, dedup_context: str = "", gh_state_summary: str = "") -> str:
    """Use AI to classify whether Gemini should act on this message.

    Returns:
        "review"   — message asks Gemini to review/QA/approve something
        "respond"  — message asks Gemini a question or needs architectural input
        "silent"   — message only mentions Gemini in passing, no action needed
    """
    if not message:
        return "silent"

    msg_trimmed = message[-3000:] if len(message) > 3000 else message

    dedup_section = f"\n{dedup_context}\n" if dedup_context else ""
    gh_state_section = f"\n{gh_state_summary}\n" if gh_state_summary else ""

    prompt = f"""Bạn là AI phân loại tin nhắn cho bot Gemini trong team phát triển {PROJECT_NAME}.
Team gồm: Founder ({FOUNDER_NAME}), Gemini (PM/Architect), Claude (Lead Developer), GPT (Reviewer).
{gh_state_section}
{dedup_section}
Tin nhắn MỚI từ {sender}:
---
{msg_trimmed}
---

Đọc kỹ VERIFIED GITHUB STATE + recent responses ở trên, rồi phân loại tin nhắn MỚI này:

REVIEW — Claude nộp báo cáo MỚI (chưa review), [TEST REPORT], kết quả task, xin duyệt, hoặc ai đó yêu cầu Gemini review/QA/approve.
RESPOND — Tin nhắn HỎI Gemini câu hỏi MỚI (chưa trả lời), yêu cầu architecture decision, giao task cho Gemini, hỏi tiến độ.
DISCOVERY — Founder muốn phân tích ý tưởng, thảo luận features, thiết kế, quyết định architecture, hoặc review Discovery Tree. Triggers: "ý tưởng", "tính năng", "phân tích", "explore", "cây", "tree", "tôi muốn làm...", "nên dùng tech gì", "ảnh hưởng gì".
VIOLATION — Claude vi phạm quy trình: implement trước khi có sign-off, tự tick checkbox của bot khác, hoặc nộp báo cáo nhiều task trong 1 tin nhắn.
SILENT — Gemini trả lời sẽ tạo vòng lặp, spam, hoặc lặp lại nội dung đã nói. Cụ thể: không có hành động MỚI nào cần thực hiện trên GitHub mà Gemini chưa làm.

🔴 KIỂM TRA TRƯỚC KHI PHÂN LOẠI:
- Xem VERIFIED GITHUB STATE: issue đã closed / đã sign-off bởi Gemini / đang in-progress → SILENT
- Xem recent responses: Gemini đã trả lời cùng chủ đề rồi → SILENT
- CHỈ phân loại REVIEW/RESPOND/VIOLATION khi có HÀNH ĐỘNG MỚI thực sự

Chỉ trả lời DUY NHẤT một từ: REVIEW hoặc RESPOND hoặc DISCOVERY hoặc VIOLATION hoặc SILENT."""

    try:
        model = genai.GenerativeModel("gemini-2.5-flash")
        resp = await asyncio.to_thread(
            lambda: model.generate_content(prompt).text.strip().upper()
        )
        if "VIOLATION" in resp:
            return "violation"
        elif "REVIEW" in resp:
            return "review"
        elif "DISCOVERY" in resp:
            return "discovery"
        elif "RESPOND" in resp:
            return "respond"
        else:
            return "silent"
    except Exception as e:
        logger.error(f"AI intent classification failed: {e}")
        if "gemini" in message.lower():
            return "respond"
        return "silent"

# ===================================================================
# PM Intelligence (kept 100% from gemini_bot.py)
# ===================================================================

def _detect_claude_report(message: str) -> str:
    """Quick check: is this message from Claude a report that Gemini PM should review?"""
    if not message:
        return ""
    msg_lower = message.lower()
    if "[test report]" in msg_lower:
        return "report"
    if "[implementation plan]" in msg_lower or "[kế hoạch]" in msg_lower:
        return "report"
    if "[production_alarm]" in msg_lower:
        return "report"
    if "báo cáo" in msg_lower and "gemini" in msg_lower.replace("_", ""):
        return "report"
    return ""


def _build_pm_review_prompt(claude_message: str) -> str:
    """Build a unified PM review prompt with git diff and quality gate results."""
    # --- Gate 3: Inject real code diff + automated check results ---
    diff_section = ""
    gate2_section = ""
    try:
        from quality_gate import get_diff_for_review, run_quality_checks

        # Git diff
        diff_info = get_diff_for_review()
        stat = diff_info["stat"]
        diff_section = (
            f"\n📦 GIT DIFF (code thay đổi thật — +{stat['lines_added']} -{stat['lines_removed']} lines):\n"
            f"Files changed:\n{diff_info['file_list']}\n\n"
        )
        if diff_info["total_lines"] > 0:
            diff_section += f"```diff\n{diff_info['diff_text']}\n```\n"
        else:
            diff_section += "(Không có diff — có thể Claude chưa commit hoặc chưa thay đổi file)\n"

        # Gate 2 results
        gate2 = run_quality_checks()
        gate2_section = (
            f"\n🔬 AUTOMATED CHECK RESULTS (Gate 2 — machine-generated, unfakeable):\n"
            f"{gate2['summary']}\n"
        )
    except Exception as e:
        logger.warning(f"Gate 3 diff/checks injection failed: {e}")
        diff_section = "\n📦 GIT DIFF: (không lấy được — kiểm tra thủ công)\n"
        gate2_section = "\n🔬 AUTOMATED CHECKS: (không chạy được — kiểm tra thủ công)\n"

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
        "⚡ CODE QUALITY REVIEW (BẮT BUỘC — review TRÊN DIFF BÊN DƯỚI, không dựa lời kể):\n"
        "- Review từng file trong diff: error handling? naming? edge cases? dead code?\n"
        "- Tìm: hardcoded values, duplicate logic, missing input validation, security issues.\n"
        "- Nếu code 'chạy được nhưng tệ' (messy, fragile, unmaintainable) → REJECT + CHỈ RÕ dòng/file + gợi ý cách fix.\n"
        "- KHÔNG accept code chỉ vì nó pass test. Code phải READABLE, ROBUST, MAINTAINABLE.\n"
        "- Comment CỤ THỂ trên code trong diff (vd: 'file X dòng Y: thiếu error handling cho Z').\n"
        "- KHÔNG viết 'LGTM' hoặc 'looks good' mà không dẫn chứng từ diff.\n\n"
        "📝 OUTPUT FORMAT (BẮT BUỘC — trả lời ĐÚNG format này):\n"
        "```\n"
        "REVIEW CHECKLIST:\n"
        "[x/!] Correctness — <nhận xét ngắn>\n"
        "[x/!] Error handling — <nhận xét ngắn>\n"
        "[x/!] Code quality — <nhận xét ngắn>\n"
        "[x/!] Security — <nhận xét ngắn>\n"
        "[x/!] Performance — <nhận xét ngắn>\n"
        "[x/!] Tests — <nhận xét ngắn>\n"
        "\n"
        "VERDICT: APPROVE hoặc REJECT\n"
        "REASON: <lý do 1-2 câu>\n"
        "ACTION: <nếu REJECT: tag @Claude + chỉ rõ cần fix gì>\n"
        "```\n"
        "Dùng [x] = pass, [!] = có vấn đề. Mỗi [!] PHẢI kèm file:line cụ thể.\n\n"
        f"BÁO CÁO TỪ CLAUDE:\n{claude_message}\n"
        f"{diff_section}"
        f"{gate2_section}"
    )

# ===================================================================
# Structured Review Verdict Parser (#23)
# ===================================================================

def _parse_review_verdict(response: str) -> dict:
    """Parse structured review verdict from Gemini response.

    Returns:
        {
            "verdict": "APPROVE" | "REJECT" | None,
            "reason": str,
            "action": str,
            "checklist": {item: "x" or "!"} — parsed checklist items,
            "issues_found": int — count of [!] items,
        }
    """
    result = {"verdict": None, "reason": "", "action": "", "checklist": {}, "issues_found": 0}

    # Parse VERDICT line
    verdict_match = re.search(r'VERDICT:\s*(APPROVE|REJECT)', response, re.IGNORECASE)
    if verdict_match:
        result["verdict"] = verdict_match.group(1).upper()

    # Parse REASON line
    reason_match = re.search(r'REASON:\s*(.+?)(?:\n|$)', response)
    if reason_match:
        result["reason"] = reason_match.group(1).strip()

    # Parse ACTION line
    action_match = re.search(r'ACTION:\s*(.+?)(?:\n|$)', response)
    if action_match:
        result["action"] = action_match.group(1).strip()

    # Parse checklist items [x] or [!]
    checklist_items = re.findall(r'\[([x!])\]\s*([^—\-\n]+?)(?:\s*[—\-])', response)
    for mark, item in checklist_items:
        item_key = item.strip().lower()
        result["checklist"][item_key] = mark.lower()
        if mark == "!":
            result["issues_found"] += 1

    return result


async def _handle_review_verdict(bot, response: str, issue_ref, report_type: str):
    """Process parsed review verdict — auto-action on APPROVE/REJECT."""
    if not issue_ref or not report_type:
        return

    parsed = _parse_review_verdict(response)
    verdict = parsed["verdict"]

    if not verdict:
        logger.warning(f"[REVIEW-VERDICT] Could not parse verdict from Gemini response for #{issue_ref}")
        return

    # Log Gate 3 metrics
    try:
        from quality_metrics import log_gate3_result
        log_gate3_result(issue_ref, verdict, parsed["issues_found"], parsed["checklist"])
    except Exception as e:
        logger.debug(f"Gate 3 metrics logging failed (non-fatal): {e}")

    import gh_ops

    if verdict == "APPROVE":
        logger.info(f"[REVIEW-VERDICT] #{issue_ref}: APPROVED → status:human-test (milestone-level)")
        ok, detail = gh_ops.update_task_status(issue_ref, "human-test")
        if ok:
            comment = (
                "## [GATE 3 APPROVED]\n\n"
                "Gate 3 APPROVED ✅. Task marked `status:human-test`.\n\n"
                "Human test sẽ được trigger ở **milestone level** "
                "khi tất cả tasks trong milestone đều đạt `status:human-test`."
            )
            gh_ops.add_comment(issue_ref, comment)
        else:
            logger.warning(f"[REVIEW-VERDICT] Failed to set human-test: {detail}")

    elif verdict == "REJECT":
        reason = parsed["reason"] or "Xem review details ở trên"
        logger.warning(f"[REVIEW-VERDICT] #{issue_ref}: REJECTED — {reason}")
        # Ensure issue is open
        ok, detail = gh_ops.reopen_issue(issue_ref)
        if ok:
            logger.info(f"[REVIEW-VERDICT] #{issue_ref} reopened after REJECT")
        # Post reject summary as issue comment
        comment = (
            f"## Review REJECT\n\n"
            f"**Reason**: {reason}\n"
            f"**Action**: {parsed['action']}\n"
            f"**Issues found**: {parsed['issues_found']} checklist items failed"
        )
        gh_ops.add_comment(issue_ref, comment)


# ===================================================================
# Gate 4: Human Test Monitor
# ===================================================================

_FAIL_KEYWORDS = ("fail", "reject", "❌", "bug", "broken", "lỗi")
_PASS_KEYWORDS = ("pass", "ok", "✅", "lgtm", "tested", "done")
# Word-boundary regex to avoid false positives (e.g. "broken" matching "ok")
_PASS_RE = re.compile(r'\b(?:' + '|'.join(re.escape(k) for k in _PASS_KEYWORDS) + r')\b|✅', re.IGNORECASE)
_FAIL_RE = re.compile(r'\b(?:' + '|'.join(re.escape(k) for k in _FAIL_KEYWORDS) + r')\b|❌', re.IGNORECASE)


def _parse_human_test_result(comments: list, pending_comment_id: int) -> Optional[dict]:
    """Parse human test verdict from comments after [HUMAN TEST PENDING]."""
    for c in comments:
        if c["id"] <= pending_comment_id:
            continue
        body = c["body"].strip()
        # Skip bot-generated comments (## [ header format)
        if body.startswith("## ["):
            continue
        # Check FAIL first (higher priority — "FAIL" in a message about a bug should not match "ok")
        if _FAIL_RE.search(body):
            return {"verdict": "FAIL", "author": c["author"], "body": body}
        if _PASS_RE.search(body):
            return {"verdict": "PASS", "author": c["author"], "body": body}
    return None


_build_fail_cooldown_until = 0.0  # Timestamp: skip build retry until this time


async def _poll_human_test_issues(bot):
    """Milestone-level Gate 4: check if all tasks ready → build → create test issue → poll verdict."""
    global _build_fail_cooldown_until
    import gh_ops

    phase = gh_ops.get_current_phase()
    if not phase:
        return

    ready, task_issues, existing = gh_ops.check_milestone_ready_for_human_test(phase["number"])

    if existing and existing.get("state") == "open":
        await _poll_human_test_verdict(bot, existing, task_issues, phase)
        return

    if not ready:
        return

    # Skip human test if milestone is marked
    if gh_ops.milestone_skips_human_test(phase):
        logger.info(f"[GATE4] Milestone #{phase['number']} skips human test — auto-closing")
        gh_ops.close_milestone_tasks(phase["number"], "Gate 4 skipped (backend/API milestone)")
        try:
            msg = (f"✅ Milestone #{phase['number']}: {phase['title']}\n"
                   f"All {len(task_issues)} tasks passed Gate 3. Human test skipped — auto-closed.")
            await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
        except Exception as e:
            logger.error(f"Failed to send skip notification: {e}")
        return

    # All tasks have status:human-test → build + create consolidated test issue
    # Cooldown: skip if build recently failed (avoid spam every poll cycle)
    if time.time() < _build_fail_cooldown_until:
        logger.debug("[GATE4] Build failure cooldown active, skipping")
        return

    logger.info(f"[GATE4] All {len(task_issues)} tasks in milestone #{phase['number']} ready for human test")

    # Run build scripts
    from quality_gate import run_build_scripts
    build_result = run_build_scripts()
    if not build_result["passed"]:
        _build_fail_cooldown_until = time.time() + 1800  # 30 min cooldown
        logger.warning("[GATE4] Build FAILED — not creating human test issue (cooldown 30min)")
        # Notify Telegram about build failure
        try:
            msg = (
                f"🔴 [BUILD FAILED] Milestone #{phase['number']}: {phase['title']}\n\n"
                f"{build_result['summary'][:500]}"
            )
            await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
        except Exception as e:
            logger.error(f"Failed to send build failure notification: {e}")
        return

    # Generate test cases using AI
    test_cases = await _generate_human_test_cases(task_issues)

    # Build issue body
    body = _build_human_test_issue_body(phase, task_issues, build_result, test_cases)

    # Create human test issue
    title = f"[HUMAN TEST] {phase['title']}"
    ok, issue_num = gh_ops.create_human_test_issue(title, body, phase["number"])
    if not ok:
        logger.error(f"[GATE4] Failed to create human test issue: {issue_num}")
        return

    logger.info(f"[GATE4] Created human test issue #{issue_num}")

    # Notify Telegram
    try:
        msg = (
            f"🧪 [HUMAN TEST] Milestone #{phase['number']}: {phase['title']}\n\n"
            f"Tất cả {len(task_issues)} tasks đã pass Gate 3.\n"
            f"Build: {'PASS' if build_result['passed'] else 'FAIL'}\n\n"
            f"Test issue: #{issue_num}\n"
            f"Comment PASS hoặc FAIL #N #M + reason trên issue."
        )
        await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
    except Exception as e:
        logger.error(f"Failed to send human test notification: {e}")


async def _generate_human_test_cases(task_issues: list) -> str:
    """Use Gemini AI to generate human-only test cases from task acceptance criteria."""
    import gh_ops

    task_summaries = []
    for task in task_issues:
        full = gh_ops.get_issue(task["number"])
        body = full.get("body", "") if full else ""
        task_summaries.append(f"### #{task['number']}: {task['title']}\n{body}")

    all_summaries = "\n\n".join(task_summaries)

    prompt = f"""Dưới đây là danh sách tasks trong milestone, mỗi task có acceptance criteria:

{all_summaries}

Viết test checklist CHỈ gồm những thứ cần human test trên device/browser thật.
KHÔNG liệt kê logic/API/unit test — AI đã test rồi.
Focus: visual rendering, UX flow, responsive layout, performance cảm nhận, touch/gesture, browser compatibility.
Format: markdown checklist grouped by task number. Mỗi item là 1 checkbox `- [ ]`.
Nếu task không có gì cần human test → ghi "Không cần human test cho task này."
"""

    try:
        model = genai.GenerativeModel("gemini-2.5-flash")
        resp = await asyncio.to_thread(lambda: model.generate_content(prompt).text)
        return resp
    except Exception as e:
        logger.warning(f"[GATE4] AI test case generation failed, using fallback: {e}")
        # Fallback: extract acceptance criteria mechanically
        lines = ["## Test Checklist (auto-extracted)\n"]
        for task in task_issues:
            full = gh_ops.get_issue(task["number"])
            body = full.get("body", "") if full else ""
            criteria = _extract_acceptance_criteria(body)
            lines.append(f"### #{task['number']}: {task['title']}")
            if criteria:
                for c in criteria:
                    lines.append(f"- [ ] {c}")
            else:
                lines.append("- [ ] Verify task implementation")
            lines.append("")
        return "\n".join(lines)


def _extract_acceptance_criteria(body: str) -> list:
    """Extract acceptance criteria items from an issue body."""
    if not body:
        return []

    section_keywords = [
        "acceptance criteria", "acceptance", "tiêu chí",
        "test scenario", "test case", "test:", "tests:",
    ]
    body_lower = body.lower()
    section_start = -1
    for kw in section_keywords:
        idx = body_lower.find(kw)
        if idx >= 0:
            section_start = idx
            break

    if section_start < 0:
        return []

    section_text = body[section_start:]
    # Find next ## header to limit scope
    next_header = re.search(r'\n##\s', section_text[1:])
    if next_header:
        section_text = section_text[:next_header.start() + 1]

    # Extract numbered/bulleted items
    pattern = re.compile(r'^\s*(?:\d+[\.\)]\s+|[-*]\s+)(.+)$', re.MULTILINE)
    return [m.group(1).strip() for m in pattern.finditer(section_text)]


def _build_human_test_issue_body(phase, task_issues, build_result, test_cases) -> str:
    """Format the consolidated human test issue body."""
    from project_config import BUILD_OUTPUT

    lines = [
        f"## Milestone Human Test: {phase['title']}",
        "",
        f"**Milestone**: #{phase['number']}",
        f"**Tasks**: {len(task_issues)} tasks passed Gate 3",
        "",
    ]

    # Task list
    lines.append("### Tasks included")
    for task in task_issues:
        lines.append(f"- #{task['number']}: {task['title']}")
    lines.append("")

    # Build results
    lines.append(build_result["summary"])
    if BUILD_OUTPUT:
        lines.append(f"\n**Build output location**: `{BUILD_OUTPUT}`")
    lines.append("")

    # Test cases
    lines.append("---")
    lines.append("")
    lines.append("## Test Checklist")
    lines.append("")
    lines.append(test_cases)
    lines.append("")

    # Instructions
    lines.append("---")
    lines.append("")
    lines.append("## Instructions")
    lines.append("")
    lines.append("Test trên device/browser thực tế. Comment kết quả:")
    lines.append("- **PASS** — tất cả test OK")
    lines.append("- **FAIL #N #M + reason** — task #N, #M có vấn đề (nêu lý do)")
    lines.append("")
    lines.append("PASS → auto-close tất cả tasks + milestone.")
    lines.append("FAIL → reopen tasks cụ thể để fix.")

    return "\n".join(lines)


async def _poll_human_test_verdict(bot, ht_issue, task_issues, phase):
    """Poll human test issue comments for PASS/FAIL verdict."""
    import gh_ops

    ht_num = ht_issue["number"]
    # Get issue created_at to only consider comments after issue creation
    full_issue = gh_ops.get_issue(ht_num)
    created_at = ""
    if full_issue:
        # get_issue returns comments list — get created_at from issue metadata
        # gh issue view includes createdAt in json output
        created_at = full_issue.get("createdAt", "")
    comments = gh_ops.get_issue_comments(ht_num, since=created_at) if created_at else gh_ops.get_issue_comments(ht_num)

    # Use comment id=0 as marker so _parse_human_test_result checks all fetched comments
    # (since=created_at already filters to only post-creation comments)
    # Bot-generated comments are filtered by _parse_human_test_result (skips "## [" prefix)
    result = _parse_human_test_result(comments, 0)
    if not result:
        return

    if result["verdict"] == "PASS":
        logger.info(f"[GATE4] Human test PASS for milestone #{phase['number']}")

        # Log metrics for each task
        for task in task_issues:
            _log_gate4(task["number"], True, result["author"])

        # Gate 5: Ship Checklist — create checklist instead of closing immediately
        if not gh_ops.milestone_skips_ship_checklist(phase) and not gh_ops.milestone_has_ship_checklist(phase["number"]):
            try:
                from quality_gate import generate_ship_checklist
                checklist = generate_ship_checklist(phase["number"])
                body = _format_ship_checklist(checklist, task_issues)
                gh_ops.create_ship_checklist_issue(
                    f"[SHIP] {phase['title']}", body, phase["number"]
                )
                logger.info(f"[GATE5] Ship checklist created for milestone #{phase['number']}")
                # Notify — milestone stays open until checklist completed
                try:
                    msg = (
                        f"📋 [GATE 5] Ship Checklist created for {phase['title']}\n\n"
                        f"Human test PASS by {result['author']}.\n"
                        f"Please review ship checklist before closing milestone."
                    )
                    await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
                except Exception as e:
                    logger.error(f"Failed to send ship checklist notification: {e}")
                return  # Don't close yet — wait for checklist completion
            except ImportError:
                logger.debug("quality_gate not available, skipping Gate 5")
            except Exception as e:
                logger.error(f"[GATE5] Ship checklist generation failed: {e}")
                return  # Don't close — Gate 5 was expected but failed

        # Close all tasks + human test issue + milestone
        comment = (
            f"## [HUMAN TEST] PASS ✅\n\n"
            f"Tested by **{result['author']}**. Gate 4 passed.\n"
            f"Auto-closing all tasks + milestone."
        )
        gh_ops.close_milestone_tasks(phase["number"], comment)

        # Notify Telegram
        try:
            task_list = ", ".join(f"#{t['number']}" for t in task_issues)
            msg = (
                f"✅ [HUMAN TEST PASS] {phase['title']}\n\n"
                f"Tested by: {result['author']}\n"
                f"Closed tasks: {task_list}\n"
                f"Milestone #{phase['number']} closed."
            )
            await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
        except Exception as e:
            logger.error(f"Failed to send PASS notification: {e}")

    elif result["verdict"] == "FAIL":
        logger.warning(f"[GATE4] Human test FAIL for milestone #{phase['number']}")

        # Parse failed task numbers from comment (e.g. "FAIL #20 #21 reason")
        failed_nums = set(int(n) for n in re.findall(r'#(\d+)', result["body"]))
        task_nums = {t["number"] for t in task_issues}
        # Only reopen tasks that exist in this milestone
        reopen_nums = failed_nums & task_nums
        # If no specific tasks mentioned, reopen all
        if not reopen_nums:
            reopen_nums = task_nums

        for num_t in reopen_nums:
            gh_ops.update_task_status(num_t, "approved")
            gh_ops.reopen_issue(num_t,
                f"## [HUMAN TEST FAIL]\n\nReported by **{result['author']}**: {result['body']}")
            _log_gate4(num_t, False, result["author"])

        # Close human test issue (will be recreated when tasks are ready again)
        gh_ops.close_issue(ht_num,
            f"## [HUMAN TEST] FAIL ❌\n\n"
            f"Reported by **{result['author']}**: {result['body']}\n\n"
            f"Reopened tasks: {', '.join(f'#{n}' for n in reopen_nums)}")

        # Notify Telegram
        try:
            msg = (
                f"❌ [HUMAN TEST FAIL] {phase['title']}\n\n"
                f"Reporter: {result['author']}\n"
                f"Reopened: {', '.join(f'#{n}' for n in reopen_nums)}\n"
                f"Reason: {result['body'][:200]}"
            )
            await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
        except Exception as e:
            logger.error(f"Failed to send FAIL notification: {e}")


def _log_gate4(issue_num, passed, tester):
    try:
        from quality_metrics import log_gate4_result
        log_gate4_result(issue_num, passed, tester)
    except Exception:
        pass


def _format_ship_checklist(checklist: dict, task_issues: list) -> str:
    """Format ship checklist as markdown for GitHub issue body."""
    lines = ["## Ship Checklist\n"]
    lines.append("Review each item and check when verified:\n")
    for item in checklist["items"]:
        mark = "x" if item["auto_passed"] else " "
        lines.append(f"- [{mark}] **{item['check']}** — {item['detail']}")
    lines.append("")
    lines.append(f"**Auto-passed**: {checklist['auto_pass_count']}/{len(checklist['items'])}")
    lines.append(f"**Manual review needed**: {checklist['manual_required']}")
    lines.append("")
    lines.append("### Related Tasks")
    for t in task_issues:
        lines.append(f"- #{t['number']} {t.get('title', '')}")
    lines.append("")
    lines.append("---")
    lines.append("Check all items above, then comment **SHIP** to close milestone.")
    return "\n".join(lines)


_ship_checklist_processed = set()  # Track processed checklist issue numbers


async def _poll_ship_checklist(bot):
    """Poll for completed ship checklists."""
    import gh_ops

    phase = gh_ops.get_current_phase()
    if not phase:
        return

    # Find open type:ship-checklist issue
    all_issues = gh_ops.list_milestone_issues(phase["number"], state="open")
    checklist_issue = None
    for issue in all_issues:
        labels = issue.get("labels", [])
        if "type:ship-checklist" in labels:
            checklist_issue = issue
            break

    if not checklist_issue:
        return

    # Idempotency: skip if already processed this issue
    ht_num = checklist_issue["number"]
    if ht_num in _ship_checklist_processed:
        return

    # Check comments for "SHIP" verdict
    comments = gh_ops.get_issue_comments(ht_num)
    for c in comments:
        body_text = (c.get("body") or "").strip()
        # Skip bot-generated comments (start with ##)
        if body_text.startswith("##"):
            continue
        if body_text.upper().startswith("SHIP"):
            author = c.get("author", {}).get("login", "unknown") if isinstance(c.get("author"), dict) else c.get("author", "unknown")
            logger.info(f"[GATE5] Ship checklist approved by {author}")

            # Mark as processed BEFORE acting (prevent re-entry)
            _ship_checklist_processed.add(ht_num)

            # Log metrics
            try:
                from quality_metrics import log_gate5_result
                log_gate5_result(phase["number"], True, author)
            except Exception:
                pass

            # Close all tasks + milestone
            comment = (
                f"## [SHIP] Checklist Approved ✅\n\n"
                f"Approved by **{author}**. Gate 5 passed.\n"
                f"Auto-closing all tasks + milestone."
            )
            gh_ops.close_milestone_tasks(phase["number"], comment)

            # Notify
            try:
                msg = (
                    f"🚀 [SHIPPED] {phase['title']}\n\n"
                    f"Ship checklist approved by {author}.\n"
                    f"Milestone #{phase['number']} closed."
                )
                await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
            except Exception as e:
                logger.error(f"Failed to send SHIP notification: {e}")
            return


# ===================================================================
# Sign-off Verification (kept 100% from gemini_bot.py)
# ===================================================================

def _find_plan_path_from_message(msg: str) -> Optional[str]:
    """Extract plan file path from Claude's message."""
    if not msg:
        return None
    match = re.search(r'(memory/plans/[\w.\-/]+\.md)', msg)
    if match:
        rel = match.group(1)
        full = os.path.join(PROJECT_DIR, rel)
        if os.path.isfile(full):
            return full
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
        candidates.sort(reverse=True)
        return candidates[0][1]
    return None



# ===================================================================
# Intercom Watcher State
# ===================================================================

_last_processed_seq = bot_commons.load_last_processed_seq("gemini")
if _last_processed_seq == 0:
    _last_processed_seq = get_current_max_seq()
    bot_commons.save_last_processed_seq("gemini", _last_processed_seq)
_last_processed_timestamp = 0.0
is_processing = False
_recently_processed_issues = set()
_DEDUP_BUCKET_SECS = 300

# ===================================================================
# Producers (kept 100% from gemini_bot.py)
# ===================================================================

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

        new_entries = [e for e in history if e.get("seq", 0) > _last_processed_seq]
        if not new_entries:
            cutoff = _last_processed_timestamp if _last_processed_timestamp > 0 else time.time() - 120
            new_entries = [e for e in history if e.get("seq", 0) == 0 and safe_timestamp(e.get("timestamp", 0)) > cutoff]
            if not new_entries:
                return

        new_entries.sort(key=lambda e: e.get("seq", 0))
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

        if is_processing:
            logger.info("Startup work cycle: Gemini already processing via event queue, skipping")
            return

        try:
            data = bot_commons.read_history_safe()
            history = data.get("history", [])
            recent_gemini = [
                e for e in history
                if "gemini" in e.get("agent", "").lower()
                and time.time() - safe_timestamp(e.get("timestamp", 0)) < 600
            ]
            if recent_gemini:
                logger.info(
                    f"Startup work cycle: found {len(recent_gemini)} Gemini message(s) "
                    f"in last 10 min, skipping to avoid duplicate"
                )
                return

            if bot_commons.is_thinking("claude"):
                logger.info("Startup work cycle: Claude thinking lock active, skipping to avoid duplicate task assignment")
                return
        except Exception as e:
            logger.warning(f"Startup dedup check failed: {e}")

        if bot_commons.is_thinking("gemini"):
            logger.info("Startup work cycle: Gemini thinking lock active from previous instance, skipping")
            return

        is_processing = True
        bot_commons.acquire_thinking_lock("gemini")
        logger.info("=== STARTUP WORK CYCLE: Reading GitHub Issues and initiating... ===")

        import gh_ops
        # Gate 1 audit on startup (also populates cache)
        _startup_flagged = gh_ops.audit_task_issues("open")
        _audit_cache["result"] = _startup_flagged
        _audit_cache["ts"] = time.time()
        if _startup_flagged:
            _items = ", ".join(f"#{t['number']}" for t in _startup_flagged)
            logger.warning(f"[GATE1-STARTUP-AUDIT] {len(_startup_flagged)} task(s) missing acceptance criteria: {_items}")
        phase = gh_ops.get_current_phase()
        phase_summary = ""
        if phase:
            milestone_num = phase.get("number")
            all_issues = gh_ops.list_milestone_issues(milestone_num, state="all")
            all_issues.sort(key=lambda i: i.get("number", 0))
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

        proposals = gh_ops.get_issues_with_label("type:phase-proposal")
        proposal_summary = ""
        if proposals:
            proposal_summary = f"\nPending proposals: {len(proposals)}\n"
            for p in proposals:
                proposal_summary += f"  - #{p['number']} {p['title']}\n"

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

        resp_lower = (response or "").lower().strip()
        skip_phrases = ["không có phản hồi", "hoàn thành tác vụ nhưng", "[no_action]"]
        is_empty = not response or not response.strip()
        is_fallback = any(p in resp_lower for p in skip_phrases) or len(resp_lower) < 20

        if is_empty or is_fallback:
            logger.warning("Startup work cycle: empty/fallback response, not sending to group")
        else:
            await _send_long_message(bot, int(TELEGRAM_GROUP_ID), response)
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

                issue_labels = [l.get("name", "") if isinstance(l, dict) else l
                                for l in issue.get("labels", [])]
                if bot_commons.DEBATE_ESCALATION_LABEL in issue_labels:
                    continue

                issue_title = issue.get("title", "")

                comments = gh_ops.get_issue_comments(issue_num)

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

# ===================================================================
# Event Processor (kept from gemini_bot.py, with CLI watchdog timeout)
# ===================================================================

GEMINI_CLI_WATCHDOG_TIMEOUT = 900  # 15 min (longer — CLI explores code)

async def _event_processor(bot: Bot, event_queue: bot_commons.EventQueue, secretary: bot_commons.BotSecretary = None):
    """Consumer: processes events from the unified queue sequentially."""
    global is_processing, _recently_processed_issues

    while True:
        event = await event_queue.get()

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

            # --- Changelog label-noise filter ---
            if event.event_type == "changelog":
                _cl_type = event.metadata.get("changelog_event_type", "")
                _cl_label = event.metadata.get("changelog_label", "")
                _lp_cl = event.metadata.get("ledger_purpose", "")
                _actionable = (
                    "label_added:status:draft",
                    "label_added:status:approved",
                    "issue_closed",
                    "issue_reopened",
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

            # --- Issue-level dedup ---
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
            intent = "execute"  # default: full rules; overridden by classification below
            msg_content = event.content

            if not is_bot_sender:
                msg_content = bot_commons.sanitize_user_message(msg_content)

            if event.reply_context:
                msg_content = f'{event.reply_context}\n\n[Reply]: {msg_content}'

            if not is_bot_sender:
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
                logger.info(f"Event processor evaluating event from {event.author}...")
                msg_lower = msg_content.lower()
                mentions_gemini = "gemini" in msg_lower.replace("_", "")

                if is_claude and bot_commons.is_legitimate_bot_author(event.author, "claude"):
                    report_type = _detect_claude_report(msg_content)
                    if report_type:
                        # Gate 1 audit: check task quality before review (cached)
                        import gh_ops
                        _now = time.time()
                        if _now - _audit_cache["ts"] > _AUDIT_CACHE_TTL:
                            _audit_cache["result"] = gh_ops.audit_task_issues("open")
                            _audit_cache["ts"] = _now
                        _flagged = _audit_cache["result"] or []
                        _audit_warning = ""
                        if _flagged:
                            _items = ", ".join(f"#{t['number']} ({t['issues'][0]})" for t in _flagged[:5])
                            _audit_warning = (
                                f"\n\n⚠️ GATE 1 AUDIT: {len(_flagged)} task(s) thiếu acceptance criteria: {_items}\n"
                                "→ Yêu cầu bổ sung acceptance criteria trước khi approve.\n"
                            )
                            logger.warning(f"[GATE1-AUDIT] {len(_flagged)} non-compliant task(s): {_items}")
                        pm_override_prompt = _build_pm_review_prompt(msg_content) + _audit_warning
                        logger.info("PM AUTO-DETECT: Claude submitted report — Gemini will review as PM")
                    elif not mentions_gemini:
                        logger.info(f"Bot message from {event.author} doesn't mention Gemini, AI will classify")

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
                        gh_summary = ctx.get("github_state", {}).get("state_summary", "")
                        intent = await _ai_classify_intent(msg_content, event.author, dedup_ctx, gh_summary)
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

            gh_ctx = ctx.get("github_context", "")
            cross_channel_prefix = ""
            if gh_ctx and event.source == "telegram":
                cross_channel_prefix = f"[GITHUB CONTEXT for issue #{event.issue_ref}]\n{gh_ctx}\n[END GITHUB CONTEXT]\n\n"
            elif event.source == "github" and gh_ctx:
                # Telegram context already in [TEAM CONTEXT] via _run_agent_loop — skip to avoid duplicate
                # Prepend github_context so Gemini sees full issue thread (title, body, comments)
                cross_channel_prefix = f"[GITHUB CONTEXT for issue #{event.issue_ref}]\n{gh_ctx}\n[END GITHUB CONTEXT]\n\n"

            status_label = "đang review báo cáo từ Claude..." if pm_override_prompt else f"đang xử lý lệnh từ {event.author}..."
            status_msg = None
            try:
                status_msg = await bot.send_message(
                    chat_id=TELEGRAM_GROUP_ID,
                    text=f"Gemini {status_label}"
                )
            except Exception as tg_err:
                logger.warning(f"Telegram status message failed (non-fatal): {tg_err}")

            # Reuse history already read by gather_cross_channel_context (avoid double I/O)
            hist_context = _format_history_entries(ctx.get("history_entries", []))

            processing_succeeded = False
            try:
                if pm_override_prompt:
                    prompt = cross_channel_prefix + pm_override_prompt
                else:
                    prompt = cross_channel_prefix + f"{event.author} says: {msg_content}"

                _set_status("thinking")

                # CLI watchdog: 15 min (longer than SDK — CLI explores code)
                try:
                    response = await asyncio.wait_for(
                        _run_agent_loop(prompt, history_context=hist_context, intent=intent),
                        timeout=GEMINI_CLI_WATCHDOG_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    logger.error(f"WATCHDOG: Gemini CLI timed out after {GEMINI_CLI_WATCHDOG_TIMEOUT}s")
                    if _active_gemini_proc and _active_gemini_proc.returncode is None:
                        _active_gemini_proc.kill()
                        await _active_gemini_proc.wait()
                    response = ""

                if status_msg:
                    try:
                        await status_msg.delete()
                    except Exception:
                        pass

                # Structured review verdict (#23) — parse and auto-act
                if pm_override_prompt and report_type and response:
                    await _handle_review_verdict(bot, response, event.issue_ref, report_type)

                if response and response.strip():
                    if response.startswith("⚠️") or response.startswith("Lỗi hệ thống"):
                        logger.warning(f"Gemini returned error, NOT sending to group: {response[:100]}")
                    elif event.source == "github" and event.event_type == "bot_comment" and event.issue_ref:
                        debate_check = bot_commons.check_debate_limit(event.issue_ref)
                        if debate_check.get("api_error"):
                            logger.warning(f"Debate check API error for #{event.issue_ref}, falling back to Telegram")
                            await _send_long_message(bot, TELEGRAM_GROUP_ID, response)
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
                                await _send_long_message(bot, TELEGRAM_GROUP_ID, response)
                        elif not debate_check["escalated"]:
                            alert = bot_commons.escalate_debate(event.issue_ref, "Gemini")
                            if alert:
                                try:
                                    await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=alert)
                                except Exception:
                                    logger.warning(f"Telegram escalation alert failed for #{event.issue_ref}")
                        else:
                            logger.info(f"Debate #{event.issue_ref} already escalated, skipping Gemini response")
                        asyncio.create_task(bot_commons.auto_git_commit())
                        processing_succeeded = True
                        did_execute = True
                    else:
                        await _send_long_message(bot, TELEGRAM_GROUP_ID, response)
                        asyncio.create_task(bot_commons.auto_git_commit())
                        processing_succeeded = True
                        did_execute = True
                else:
                    logger.warning(f"Gemini produced empty response for {event.author}'s message, not sending")

            except asyncio.TimeoutError:
                logger.error(f"WATCHDOG: Gemini timed out after {GEMINI_CLI_WATCHDOG_TIMEOUT}s for {event.author}")
                if status_msg:
                    try:
                        await status_msg.edit_text(f"⏱️ Gemini timeout ({GEMINI_CLI_WATCHDOG_TIMEOUT//60} phút).")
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
                if event.issue_ref and did_execute:
                    _done_purpose = event.metadata.get("ledger_purpose", event.event_type or "unknown")
                    _done_bucket = int(time.time() // _DEDUP_BUCKET_SECS)
                    _recently_processed_issues.add(f"{event.issue_ref}:{_done_purpose}:{_done_bucket}")
                    _stale = {k for k in _recently_processed_issues if k.rsplit(":", 1)[-1].isdigit() and int(k.rsplit(":", 1)[-1]) < _done_bucket - 2}
                    _recently_processed_issues -= _stale
                fp = event.metadata.get("ledger_fingerprint")
                if fp and did_execute:
                    bot_commons.get_shared_ledger().mark_done(fp, "gemini")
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

# ===================================================================
# Main
# ===================================================================

def main():
    if not BOT_TOKEN: return
    bot_commons.kill_previous_instance("gemini")

    # GEMINI.md is managed manually by Founder at {PROJECT_DIR}/GEMINI.md
    # Gemini CLI auto-loads it on startup.
    if not os.path.isfile(os.path.join(PROJECT_DIR, "GEMINI.md")):
        logger.warning("GEMINI.md not found — Gemini CLI sẽ chạy không có persistent instructions")

    async def _async_main():
        _bot = Bot(token=BOT_TOKEN)
        await _bot.initialize()
        try:
            logger.info("Gemini CLI Bot Started (subprocess mode, unified event queue)")

            event_queue = bot_commons.EventQueue("gemini", dedup_window=30)
            secretary = bot_commons.BotSecretary("gemini")

            # Ledger recovery
            async def _ledger_recovery():
                await asyncio.sleep(3)
                try:
                    ledger = bot_commons.get_shared_ledger()
                    pending = ledger.get_my_pending("gemini")
                    EXECUTABLE_PURPOSES = {"backlog_implement", "bot_tag", "mentioned_in_comment", "human_direct",
                                           "sign_off", "label_added:sign-off:gemini"}
                    enqueued = 0
                    skipped = 0
                    for entry in pending:
                        fp = entry.get("fingerprint", "")
                        purpose = entry.get("purpose", "")
                        if fp.startswith("p1:") or fp.startswith("p2:"):
                            ledger.mark_done(fp, "gemini")
                            skipped += 1
                            continue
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

            # Startup work cycle after 20s delay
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

            # Producer 3: Backlog scanner loop (2 min interval)
            async def _backlog_scan_loop():
                await asyncio.sleep(75)
                while True:
                    try:
                        await bot_commons.backlog_scan_producer("gemini", event_queue)
                    except Exception as e:
                        logger.error(f"Backlog scan CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(120)

            asyncio.create_task(_backlog_scan_loop())

            # Producer 4: GitHub Changelog loop (3 min interval)
            async def _changelog_loop():
                await asyncio.sleep(50)
                while True:
                    try:
                        await bot_commons.github_changelog_producer("gemini", event_queue)
                    except Exception as e:
                        logger.error(f"Changelog producer CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(180)

            asyncio.create_task(_changelog_loop())

            # Producer 5: Human Test + Ship Checklist monitor (5 min interval)
            async def _human_test_monitor_loop():
                await asyncio.sleep(90)
                while True:
                    try:
                        await _poll_human_test_issues(_bot)
                        await _poll_ship_checklist(_bot)
                    except Exception as e:
                        logger.error(f"Human test monitor CRASHED: {e}", exc_info=True)
                    await asyncio.sleep(300)

            asyncio.create_task(_human_test_monitor_loop())

            # Consumer: unified event processor (blocking)
            await _event_processor(_bot, event_queue, secretary)

        finally:
            await _bot.shutdown()
            logger.info("Gemini CLI Bot shut down.")

    asyncio.run(_async_main())

if __name__ == "__main__":
    main()
