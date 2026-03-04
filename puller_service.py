#!/usr/bin/env python3
"""
Puller Service — Single-writer Telegram→File bridge.

The ONLY process that polls Telegram and writes to team_chat_history.json.
All bot processes read from the file and send responses directly via send_message().

Architecture:
  Telegram Group ──getUpdates──▶ puller_service.py ──write──▶ team_chat_history.json
                                                                    │
  claude_bot.py ◀──read──────────────────────────────────────────────┤
  gemini_bot.py ◀──read──────────────────────────────────────────────┤
  gpt_bot.py    ◀──read──────────────────────────────────────────────┘
       │
       └──send_message()──▶ Telegram Group ──(next poll cycle)──▶ puller picks it up
"""

import json
import logging
import os
import signal
import time

import requests

import bot_commons
from project_config import (
    PULLER_BOT_TOKEN,
    STATE_DIR,
    TELEGRAM_GROUP_ID,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
POLL_INTERVAL = 10         # seconds between polls
API_BASE = f"https://api.telegram.org/bot{PULLER_BOT_TOKEN}"
OFFSET_FILE = os.path.join(STATE_DIR, ".puller_offset.json")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [PULLER] [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

shutting_down = False


# ---------------------------------------------------------------------------
# Offset persistence
# ---------------------------------------------------------------------------
def _load_offset() -> int:
    try:
        with open(OFFSET_FILE, "r") as f:
            return json.load(f).get("offset", 0)
    except Exception:
        return 0


def _save_offset(offset: int):
    bot_commons._atomic_write_json(OFFSET_FILE, {
        "offset": offset,
        "updated_at": time.time(),
    })


# ---------------------------------------------------------------------------
# Message dedup (by message_id)
# ---------------------------------------------------------------------------
_seen_message_ids: set = set()
_MAX_SEEN = 500


def _is_duplicate(message_id: int) -> bool:
    if message_id in _seen_message_ids:
        return True
    _seen_message_ids.add(message_id)
    if len(_seen_message_ids) > _MAX_SEEN:
        to_remove = sorted(_seen_message_ids)[:_MAX_SEEN // 2]
        _seen_message_ids.difference_update(to_remove)
    return False


# ---------------------------------------------------------------------------
# Core: poll Telegram → write to file
# ---------------------------------------------------------------------------
def _poll_and_write():
    """One poll cycle: fetch updates via HTTP, write new messages to history."""
    offset = _load_offset()

    try:
        resp = requests.get(
            f"{API_BASE}/getUpdates",
            params={"offset": offset, "timeout": 5, "allowed_updates": json.dumps(["message"])},
            timeout=15,
        )
        data = resp.json()
    except Exception as e:
        logger.error(f"getUpdates failed: {e}")
        return

    if not data.get("ok"):
        logger.error(f"getUpdates error: {data.get('description', 'unknown')}")
        return

    updates = data.get("result", [])
    if not updates:
        return

    logger.info(f"Got {len(updates)} update(s)")

    for update in updates:
        new_offset = update["update_id"] + 1

        msg = update.get("message")
        if not msg:
            logger.info(f"  update {update['update_id']}: no message field, keys={list(update.keys())}")
            _save_offset(new_offset)
            continue

        chat_id = msg.get("chat", {}).get("id")
        if chat_id != TELEGRAM_GROUP_ID:
            logger.info(f"  update {update['update_id']}: wrong chat {chat_id} (want {TELEGRAM_GROUP_ID})")
            _save_offset(new_offset)
            continue

        message_id = msg.get("message_id", 0)
        if _is_duplicate(message_id):
            _save_offset(new_offset)
            continue

        # Extract sender
        from_user = msg.get("from", {})
        sender = from_user.get("username") or from_user.get("first_name") or "unknown"

        # Extract text
        text = msg.get("text") or msg.get("caption") or ""
        if not text.strip():
            _save_offset(new_offset)
            continue

        # Build history entry
        entry = {
            "agent": sender,
            "message": text[:5000],
            "timestamp": msg.get("date", time.time()),
            "message_id": message_id,
        }

        # Capture reply context
        reply = msg.get("reply_to_message")
        if reply:
            reply_text = reply.get("text") or reply.get("caption") or ""
            reply_from_user = reply.get("from", {})
            reply_from = reply_from_user.get("username") or reply_from_user.get("first_name") or "unknown"
            if reply_text:
                entry["reply_text"] = reply_text[:2000]
                entry["reply_from"] = reply_from

        # Write to history (single writer — no contention)
        bot_commons.write_history_entry(entry)
        logger.info(f"seq={entry.get('seq','?')} from={sender}: {text[:80]}...")

        _save_offset(new_offset)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main():
    if not PULLER_BOT_TOKEN:
        logger.error("PULLER_BOT_TOKEN not set!")
        return

    bot_commons.kill_previous_instance("puller")

    def handle_sigterm(*_):
        global shutting_down
        logger.info("SIGTERM received, shutting down...")
        shutting_down = True

    signal.signal(signal.SIGTERM, handle_sigterm)

    logger.info(f"Puller service started (group={TELEGRAM_GROUP_ID})")

    while not shutting_down:
        try:
            _poll_and_write()
        except Exception as e:
            logger.error(f"Poll cycle error: {e}", exc_info=True)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
