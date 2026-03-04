#!/usr/bin/env python3
"""
bot_watcher.py — Supervisor that monitors bot processes and restarts crashed ones.

Checks every 30s if bots with PID files are still alive.
If a bot's PID file exists but the process is dead → restart it.
If no PID file → bot was never started or intentionally removed, skip.

Project-scoped: only manages bots in THIS project directory.
Respects PAUSE_FILE: won't restart bots while team is paused.
"""

import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

# --- Config ---
SCRIPT_DIR = Path(__file__).resolve().parent
MEMORY_DIR = SCRIPT_DIR.parent.parent / "memory"
STATE_DIR = MEMORY_DIR / ".state"
PAUSE_FILE = MEMORY_DIR / ".pause_bots"
WATCHER_PID_FILE = STATE_DIR / ".watcher.pid"

CHECK_INTERVAL = 30  # seconds between checks
RESTART_COOLDOWN = 60  # min seconds between restarts of same bot (prevent rapid loops)

BOTS = {
    "claude": "claude_bot.py",
    "gemini": "gemini_bot.py",
    "gpt": "gpt_bot.py",
    "puller": "puller_service.py",
}

# --- Logging ---
logger = logging.getLogger("bot_watcher")
logger.setLevel(logging.INFO)
logger.propagate = False
_fmt = logging.Formatter("%(asctime)s [WATCHER] [%(levelname)s] %(message)s")
_sh = logging.StreamHandler()
_sh.setFormatter(_fmt)
_fh = logging.FileHandler(SCRIPT_DIR / "bot_watcher.log", mode="a")
_fh.setFormatter(_fmt)
logger.addHandler(_sh)
logger.addHandler(_fh)

# --- State ---
_last_restart = {}  # bot_name -> timestamp of last restart
shutting_down = False


def _pid_file(name: str) -> Path:
    return STATE_DIR / f".{name}.pid"


def _read_pid(name: str) -> int:
    """Read PID from file. Returns 0 if not found."""
    pf = _pid_file(name)
    if not pf.exists():
        return 0
    try:
        return int(pf.read_text().strip())
    except (ValueError, OSError):
        return 0


def _is_alive(pid: int) -> bool:
    """Check if a process is alive."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but can't signal


def _restart_bot(name: str):
    """Restart a dead bot."""
    now = time.time()
    last = _last_restart.get(name, 0)
    if now - last < RESTART_COOLDOWN:
        logger.warning(f"[{name}] Cooldown active ({int(now - last)}s < {RESTART_COOLDOWN}s), skipping restart")
        return

    bot_file = BOTS[name]
    bot_path = SCRIPT_DIR / bot_file

    if not bot_path.exists():
        logger.error(f"[{name}] Bot file not found: {bot_path}")
        return

    # Clean stale thinking lock
    lock_file = STATE_DIR / f".{name}_thinking.lock"
    if lock_file.exists():
        try:
            lock_data = json.loads(lock_file.read_text())
            lock_pid = lock_data.get("pid", 0)
            child_pid = lock_data.get("child_pid", 0)
            # Only clean if both parent and child are dead
            parent_dead = not _is_alive(lock_pid)
            child_dead = not child_pid or not _is_alive(child_pid)
            if parent_dead and child_dead:
                lock_file.unlink()
                logger.info(f"[{name}] Cleaned stale thinking lock")
        except Exception as e:
            logger.debug(f"[{name}] Could not clean thinking lock: {e}")

    logger.info(f"[{name}] Restarting...")
    try:
        proc = subprocess.Popen(
            [sys.executable, str(bot_path)],
            cwd=str(SCRIPT_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,  # detach from watcher
        )
        _last_restart[name] = now
        logger.info(f"[{name}] Started (PID {proc.pid})")
    except Exception as e:
        logger.error(f"[{name}] Failed to start: {e}")


def _check_all():
    """Check all bots, restart dead ones."""
    if PAUSE_FILE.exists():
        return

    for name in BOTS:
        pid = _read_pid(name)
        if pid == 0:
            # No PID file → bot was never started or intentionally stopped
            continue
        if _is_alive(pid):
            continue

        # PID file exists but process dead → crashed
        logger.warning(f"[{name}] Process dead (PID {pid} from .pid file), will restart")
        _restart_bot(name)


def _kill_previous_watcher():
    """Kill any previous watcher instance."""
    if WATCHER_PID_FILE.exists():
        try:
            old_pid = int(WATCHER_PID_FILE.read_text().strip())
            if old_pid != os.getpid() and _is_alive(old_pid):
                logger.info(f"Killing previous watcher (PID {old_pid})")
                os.kill(old_pid, signal.SIGTERM)
                time.sleep(2)
                if _is_alive(old_pid):
                    os.kill(old_pid, signal.SIGKILL)
        except (ValueError, ProcessLookupError, PermissionError):
            pass

    WATCHER_PID_FILE.write_text(str(os.getpid()))


def main():
    _kill_previous_watcher()

    def handle_sigterm(*_):
        global shutting_down
        logger.info("SIGTERM received, shutting down...")
        shutting_down = True

    signal.signal(signal.SIGTERM, handle_sigterm)
    signal.signal(signal.SIGINT, handle_sigterm)

    logger.info(f"Bot Watcher started (PID {os.getpid()}, checking every {CHECK_INTERVAL}s)")
    logger.info(f"Monitoring: {', '.join(BOTS.keys())}")
    logger.info(f"Project: {SCRIPT_DIR}")

    while not shutting_down:
        try:
            _check_all()
        except Exception as e:
            logger.error(f"Check cycle error: {e}", exc_info=True)
        time.sleep(CHECK_INTERVAL)

    # Cleanup
    try:
        WATCHER_PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass
    logger.info("Bot Watcher stopped")


if __name__ == "__main__":
    main()
