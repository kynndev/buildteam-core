#!/usr/bin/env bash
#
# start_team.sh — Launches the AI Bot Team in the background.
#
# Smart restart: Gemini/GPT/Observer restart immediately.
# Claude waits until idle (up to 5 min) before restarting.
#

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Read bot usernames from project.conf (if exists)
if [ -f project.conf ]; then
    CLAUDE_BOT=$(python3 -c "import configparser; c=configparser.ConfigParser(); c.read('project.conf'); print(c.get('bots','claude_username',''))" 2>/dev/null || echo "Claude")
    GEMINI_BOT=$(python3 -c "import configparser; c=configparser.ConfigParser(); c.read('project.conf'); print(c.get('bots','gemini_username',''))" 2>/dev/null || echo "Gemini")
    GPT_BOT=$(python3 -c "import configparser; c=configparser.ConfigParser(); c.read('project.conf'); u=c.get('bots','gpt_username',fallback='') or c.get('bots','antigravity_username',fallback=''); print(u)" 2>/dev/null || echo "GPT")
    PROJECT=$(python3 -c "import configparser; c=configparser.ConfigParser(); c.read('project.conf'); print(c.get('project','name',''))" 2>/dev/null || echo "Project")
else
    CLAUDE_BOT="Claude"
    GEMINI_BOT="Gemini"
    GPT_BOT="GPT"
    PROJECT="Project"
fi

MEMORY_DIR="$SCRIPT_DIR/../../memory"
CLAUDE_LOCK_FILE="$MEMORY_DIR/.claude_thinking.lock"
WAIT_INTERVAL=300   # 5 minutes between checks
MAX_WAIT=3600       # 1 hour max wait

# ---------------------------------------------------------------------------
# Phase 1: Start Puller (MUST be first — single-writer for team_chat_history)
# ---------------------------------------------------------------------------
echo "[$PROJECT] Phase 1: Starting Puller Service..."
nohup python3 puller_service.py > puller_service.log 2>&1 &
sleep 2  # Let puller initialize before bots start watching

# ---------------------------------------------------------------------------
# Phase 2: Restart Gemini, GPT, Observer (dedup handled by bot_commons)
# ---------------------------------------------------------------------------
echo "[$PROJECT] Phase 2: Starting Gemini, GPT, Observer..."

# Gemini bot: CLI subprocess mode (default) or SDK mode
GEMINI_MODE="${GEMINI_MODE:-cli}"
if [ -f project.conf ]; then
    _GM=$(python3 -c "import configparser; c=configparser.ConfigParser(); c.read('project.conf'); print(c.get('bots','gemini_mode',fallback='cli'))" 2>/dev/null || echo "cli")
    GEMINI_MODE="${GEMINI_MODE:-$_GM}"
fi

if [ "$GEMINI_MODE" = "cli" ]; then
    echo "Starting Gemini Bot ($GEMINI_BOT) [CLI mode]..."
    nohup python3 gemini_bot_cli.py > gemini_bot.log 2>&1 &
else
    echo "Starting Gemini Bot ($GEMINI_BOT) [SDK mode]..."
    nohup python3 gemini_bot.py > gemini_bot.log 2>&1 &
fi

echo "Starting GPT Bot ($GPT_BOT)..."
nohup python3 gpt_bot.py > gpt_bot.log 2>&1 &

# Launch extra project-specific bots (from project.conf extra_bot_files)
EXTRA_BOTS=""
if [ -f project.conf ]; then
    EXTRA_BOTS=$(python3 -c "import configparser; c=configparser.ConfigParser(); c.read('project.conf'); print(c.get('project','extra_bot_files',''))" 2>/dev/null || echo "")
fi
if [ -n "$EXTRA_BOTS" ]; then
    IFS=',' read -ra EXTRA_BOT_LIST <<< "$EXTRA_BOTS"
    for bot_file in "${EXTRA_BOT_LIST[@]}"; do
        bot_file=$(echo "$bot_file" | xargs)  # trim whitespace
        if [ -f "$bot_file" ]; then
            bot_log="${bot_file%.py}.log"
            echo "Starting extra bot: $bot_file..."
            nohup python3 "$bot_file" > "$bot_log" 2>&1 &
        else
            echo "WARNING: Extra bot file not found: $bot_file"
        fi
    done
fi

echo "Starting Observer Service..."
nohup python3 observer.py > observer.log 2>&1 &

echo "[$PROJECT] Gemini, GPT, extra bots, Observer are up."

# ---------------------------------------------------------------------------
# Phase 3: Wait for Claude to finish thinking, then restart
# Uses .claude_thinking.lock (same as restart_bot.sh --wait)
# ---------------------------------------------------------------------------
echo "[$PROJECT] Phase 3: Checking Claude thinking state..."

_claude_is_thinking() {
    if [ ! -f "$CLAUDE_LOCK_FILE" ]; then
        return 1  # No lock = not thinking
    fi
    local child_pid
    child_pid=$(python3 -c "import json; d=json.load(open('$CLAUDE_LOCK_FILE')); print(d.get('child_pid',''))" 2>/dev/null)
    if [ -n "$child_pid" ] && kill -0 "$child_pid" 2>/dev/null; then
        THINKING_SECONDS=$(python3 -c "import json,time; d=json.load(open('$CLAUDE_LOCK_FILE')); print(int(time.time()-d.get('started',0)))" 2>/dev/null)
        return 0  # Child alive → thinking
    fi
    # Lock exists but child dead → stale, clean up
    rm -f "$CLAUDE_LOCK_FILE"
    return 1
}

waited=0
while _claude_is_thinking && [ $waited -lt $MAX_WAIT ]; do
    echo "  Claude is thinking (${THINKING_SECONDS}s) — waiting ($waited/${MAX_WAIT}s, next check in ${WAIT_INTERVAL}s)..."
    sleep "$WAIT_INTERVAL"
    waited=$((waited + WAIT_INTERVAL))
done

if [ $waited -ge $MAX_WAIT ]; then
    echo "  WARNING: Claude still thinking after ${MAX_WAIT}s — force restarting."
else
    echo "  Claude is idle. Restarting now."
fi

echo "Starting Claude Bot ($CLAUDE_BOT)..."
nohup python3 claude_bot.py > claude_bot.log 2>&1 &

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------
echo "[$PROJECT] All bots are starting."
echo "Check logs: tail -f puller_service.log claude_bot.log gemini_bot.log gpt_bot.log observer.log"
sleep 2
ps aux | grep -v grep | grep -E "_bot\.py|observer\.py|puller_service\.py"
