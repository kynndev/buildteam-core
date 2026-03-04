#!/usr/bin/env python3
"""SSvid App PM Telegram Bridge — Forwards Telegram messages to Claude Code CLI."""

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, MessageHandler, filters

load_dotenv(Path(__file__).parent / ".env")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ALLOWED_USER_ID = int(os.getenv("TELEGRAM_USER_ID", "0"))
PROJECT_DIR = os.getenv("PROJECT_DIR", "/Users/minhchow/projects/SSvid.com")
MAX_TURNS = int(os.getenv("MAX_TURNS", "15"))
TIMEOUT_SECONDS = int(os.getenv("TIMEOUT_SECONDS", "600"))
ALLOWED_TOOLS = os.getenv("ALLOWED_TOOLS", "")
MODEL = os.getenv("MODEL", "sonnet")
TELEGRAM_GROUP_ID = int(os.getenv("TELEGRAM_GROUP_ID", "0"))
GEMINI_CHAT_SH = os.path.join(PROJECT_DIR, "tools", "gemini_chat.sh")
TEAM_HISTORY_FILE = os.path.join(PROJECT_DIR, "memory", "gemini", "team_chat_history.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Per-chat session state
sessions = {}  # type: Dict[int, Optional[str]]
processing = set()  # type: Set[int]


async def cmd_start(update, context):
    user = update.effective_user
    if ALLOWED_USER_ID == 0:
        await update.message.reply_text(
            f"Bot chua config owner.\n"
            f"Telegram User ID cua ban: `{user.id}`\n\n"
            f"Set trong .env:\n`TELEGRAM_USER_ID={user.id}`\n"
            f"Roi restart bot.",
            parse_mode="Markdown",
        )
        return
    if not _is_authorized(update):
        return
    await update.message.reply_text(
        "PM tong quan SSvid App san sang!\n\n"
        "Gui tin nhan = gui lenh cho Claude Code.\n"
        "/new - bat dau conversation moi\n"
        "/session - xem session ID hien tai\n"
        "/help - xem huong dan",
    )


async def cmd_new(update, context):
    if not _is_authorized(update):
        return
    chat_id = update.effective_chat.id
    sessions[chat_id] = None
    await update.message.reply_text("Conversation moi. Session cu da reset.")


async def cmd_session(update, context):
    if not _is_authorized(update):
        return
    chat_id = update.effective_chat.id
    sid = sessions.get(chat_id)
    if sid:
        await update.message.reply_text(f"Session: `{sid}`", parse_mode="Markdown")
    else:
        await update.message.reply_text("Chua co session. Gui tin nhan de bat dau.")


async def cmd_help(update, context):
    if not _is_authorized(update):
        return
    await update.message.reply_text(
        "Cac lenh:\n"
        "/new - Reset conversation, bat dau moi\n"
        "/session - Xem session ID hien tai\n"
        "/help - Hien thi huong dan nay\n\n"
        "Gui bat ky tin nhan nao = gui lenh cho PM.\n"
        f"Model: {MODEL} | Max turns: {MAX_TURNS} | Timeout: {TIMEOUT_SECONDS}s",
    )


async def handle_message(update, context):
    if not _is_authorized(update):
        return

    chat_id = update.effective_chat.id
    if chat_id in processing:
        await update.message.reply_text("Dang xu ly lenh truoc. Doi chut...")
        return

    message = update.message.text
    if not message:
        return

    # Persona Detection
    target_agent = None  # claude, gemini, or None
    clean_message = message

    if "@Claude" in message:
        target_agent = "claude"
        clean_message = message.replace("@Claude", "").strip()
    elif "@Gemini" in message:
        target_agent = "gemini"
        clean_message = message.replace("@Gemini", "").strip()

    # In groups, we REQUIRE a mention
    is_group = update.effective_chat.type in ["group", "supergroup"]
    if is_group and not target_agent:
        # Ignore messages without mentions in groups to avoid noise
        return

    # In private chat, default to Claude if no mention
    if not target_agent:
        target_agent = "claude"

    if update.message.reply_to_message and update.message.reply_to_message.text:
        quoted_text = update.message.reply_to_message.text
        clean_message = f'[Quoted Message]: "{quoted_text}"\n\n[Reply]: {clean_message}'

    processing.add(chat_id)

    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    status_msg = await update.message.reply_text(f"{target_agent.capitalize()} dang xu ly...")

    typing_task = asyncio.create_task(_keep_typing(context.bot, chat_id, status_msg, target_agent))

    try:
        if target_agent == "claude":
            response, new_session_id = await _run_claude(chat_id, clean_message)
            if new_session_id:
                sessions[chat_id] = new_session_id
        else:
            response = await _run_gemini(chat_id, clean_message)

        await status_msg.delete()
        await _send_long_message(update, response)

        # Log to team history
        await _log_team_chat(update.effective_user.username or update.effective_user.first_name, clean_message, target_agent, response)

    except asyncio.TimeoutError:
        await status_msg.edit_text("Timeout. Task qua lon — thu chia nho.")
    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)
        await status_msg.edit_text(f"Loi: {str(e)[:300]}")
    finally:
        typing_task.cancel()
        processing.discard(chat_id)


async def _keep_typing(bot, chat_id, status_msg, agent_name="PM"):
    """Send typing indicator + update elapsed time."""
    try:
        elapsed = 0
        while True:
            await asyncio.sleep(5)
            elapsed += 5
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            if elapsed % 15 == 0:
                try:
                    await status_msg.edit_text(f"{agent_name.capitalize()} dang xu ly... ({elapsed}s)")
                except Exception:
                    pass
    except asyncio.CancelledError:
        pass


async def _run_gemini(chat_id, message):
    """Run gemini_chat.sh and return response."""
    if not os.path.exists(GEMINI_CHAT_SH):
        return "Loi: gemini_chat.sh khong ton tai."

    logger.info(f"Running: gemini_chat.sh '{message[:80]}'")

    # Load shared history into context for Gemini
    history_context = await _get_recent_history_context()
    contextual_message = f"{history_context}\n\nUser: {message}"

    proc = await asyncio.create_subprocess_exec(
        GEMINI_CHAT_SH,
        contextual_message,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    stdout, stderr = await asyncio.wait_for(
        proc.communicate(), timeout=TIMEOUT_SECONDS
    )

    raw_out = stdout.decode().strip()
    raw_err = stderr.decode().strip()

    if raw_err:
        logger.warning(f"Gemini stderr: {raw_err[:500]}")

    return raw_out or "Gemini khong co phan hoi."


async def _log_team_chat(username, message, target_agent, response):
    """Log the exchange to team history."""
    try:
        entry = {
            "timestamp": time.time(),
            "user": username,
            "message": message,
            "agent": target_agent,
            "response": response[:1000] + ("..." if len(response) > 1000 else "")
        }

        data = {"history": []}
        if os.path.exists(TEAM_HISTORY_FILE):
            with open(TEAM_HISTORY_FILE, "r") as f:
                data = json.load(f)

        data["history"].append(entry)
        # Keep last 20 exchanges
        data["history"] = data["history"][-20:]

        with open(TEAM_HISTORY_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        logger.error(f"Error logging team chat: {e}")


async def _get_recent_history_context():
    """Build a text summary of recent team interactions."""
    try:
        if not os.path.exists(TEAM_HISTORY_FILE):
            return ""

        with open(TEAM_HISTORY_FILE, "r") as f:
            data = json.load(f)

        lines = ["Recent Team Activity:"]
        for entry in data.get("history", []):
            lines.append(f"- {entry['user']} -> @{entry['agent'].capitalize()}: {entry['message'][:100]}")
            lines.append(f"  Response: {entry['response'][:100]}")

        return "\n".join(lines)
    except Exception:
        return ""


async def _run_claude(chat_id, message):
    """Run claude CLI and return (response, session_id)."""
    cmd = [
        "claude",
        "-p", message,
        "--output-format", "stream-json",
        "--verbose",
        "--max-turns", str(MAX_TURNS),
        "--model", MODEL,
    ]

    session_id = sessions.get(chat_id)
    if session_id:
        cmd.extend(["--resume", session_id])

    if ALLOWED_TOOLS:
        cmd.extend(["--allowedTools", ALLOWED_TOOLS])

    logger.info(f"Running: claude -p '{message[:80]}' (model={MODEL}, session={session_id})")

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=PROJECT_DIR,
        env=env,
    )

    stdout, stderr = await asyncio.wait_for(
        proc.communicate(), timeout=TIMEOUT_SECONDS
    )

    raw_out = stdout.decode().strip()
    raw_err = stderr.decode().strip()

    if raw_err:
        logger.info(f"Claude stderr: {raw_err[:500]}")

    if not raw_out:
        return (raw_err or "Khong co response."), None

    result_data = None
    for line in reversed(raw_out.split('\n')):
        line = line.strip()
        if not line: continue
        try:
            obj = json.loads(line)
            if obj.get("type") in ["result", "error"]:
                result_data = obj
                break
        except Exception as e:
            logger.debug(f"CLI output parse error: {e}")

    if not result_data:
        return raw_out, None

    response = result_data.get("result", raw_out)
    new_session_id = result_data.get("session_id")

    if result_data.get("is_error") or result_data.get("type") == "error":
        response = f"Claude error: {response}"

    return response, new_session_id


async def _send_long_message(update, text, elapsed=0):
    """Split and send messages respecting Telegram's 4096 char limit."""
    if not text:
        text = "(empty response)"

    chunks = _split_text(text, 4000)
    for chunk in chunks:
        # Try Markdown first, then HTML, then fallback to raw
        try:
            await update.message.reply_text(chunk, parse_mode="Markdown")
        except Exception as e:
            logger.warning(f"Markdown parse failed, trying HTML: {e}")
            try:
                await update.message.reply_text(chunk, parse_mode="HTML")
            except Exception as e2:
                logger.warning(f"HTML parse failed, falling back to raw: {e2}")
                await update.message.reply_text(chunk)


def _split_text(text, max_len):
    """Split text into chunks, preferring newline boundaries."""
    chunks = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        split_at = text.rfind("\n", 0, max_len)
        if split_at == -1:
            split_at = max_len
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")
    return chunks


def _is_authorized(update):
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    # Authorized if user is owner OR chat is whitelisted group
    if user_id == ALLOWED_USER_ID:
        return True
    if TELEGRAM_GROUP_ID != 0 and chat_id == TELEGRAM_GROUP_ID:
        return True

    return False


def main():
    if not BOT_TOKEN:
        print("TELEGRAM_BOT_TOKEN not set in .env")
        return

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("session", cmd_session))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info(f"Bot started | Model: {MODEL} | Project: {PROJECT_DIR}")
    logger.info(f"Owner: {ALLOWED_USER_ID or 'NOT SET'}")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
