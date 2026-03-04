#!/bin/bash
# Safe restart script — checks thinking state, kills bot + orphaned children, then restarts
# Usage: ./restart_bot.sh claude|gemini|gpt|copilot|all [--force|--wait]
#   --force: kill ngay, không hỏi
#   --wait:  claude: tạo restart flag, đợi bot tự restart; others: đợi thinking xong
#   (default): hỏi confirm nếu đang thinking

set -e
cd "$(dirname "$0")"

MODE="ask"  # ask | force | wait
if [ "$2" = "--force" ] || [ "$2" = "-f" ]; then
    MODE="force"
elif [ "$2" = "--wait" ] || [ "$2" = "-w" ]; then
    MODE="wait"
fi

SCRIPT_DIR="$(pwd)"
MEMORY_DIR="$(cd ../../memory 2>/dev/null && pwd || echo "$(pwd)/../../memory")"
WAIT_INTERVAL=300   # 5 phút
MAX_WAIT=3600       # 1 giờ

# Find PID of a bot running from THIS project directory (not other projects)
find_bot_pid() {
    local bot_file="$1"
    for p in $(pgrep -f "${bot_file}" 2>/dev/null); do
        local cwd=$(lsof -p "$p" 2>/dev/null | awk '/cwd/{print $NF}')
        if [ "$cwd" = "$SCRIPT_DIR" ]; then
            echo "$p"
            return
        fi
    done
}

# Returns: 0 = thinking, 1 = idle/stale
# Sets global: THINKING_SECONDS, THINKING_CHILD_PID
check_thinking() {
    local name="$1"
    local lock_file="${MEMORY_DIR}/.${name}_thinking.lock"
    THINKING_SECONDS=0
    THINKING_CHILD_PID=""

    if [ ! -f "$lock_file" ]; then
        return 1  # not thinking
    fi

    THINKING_CHILD_PID=$(python3 -c "import json; d=json.load(open('$lock_file')); print(d.get('child_pid',''))" 2>/dev/null)
    THINKING_SECONDS=$(python3 -c "import json,time; d=json.load(open('$lock_file')); print(int(time.time()-d.get('started',0)))" 2>/dev/null)

    # Check if child process is alive
    if [ -n "$THINKING_CHILD_PID" ] && kill -0 "$THINKING_CHILD_PID" 2>/dev/null; then
        return 0  # is thinking
    fi

    # Lock exists but process dead → stale
    rm -f "$lock_file"
    return 1  # not thinking (stale)
}

clean_lock() {
    local name="$1"
    rm -f "${MEMORY_DIR}/.${name}_thinking.lock" 2>/dev/null
}

do_kill() {
    local name="$1"
    local bot_file="${name}_bot.py"
    local bot_pid=$(find_bot_pid "${bot_file}")

    if [ -n "$bot_pid" ]; then
        # Kill child processes (claude CLI, gemini subprocess, etc.)
        local children=$(pgrep -P "$bot_pid" 2>/dev/null || true)
        if [ -n "$children" ]; then
            echo "  Killing child processes: $children"
            kill -9 $children 2>/dev/null || true
        fi

        # Claude-specific: kill orphaned claude CLI background processes
        if [ "$name" = "claude" ]; then
            local orphans=$(ps aux | grep -E "^\S+\s+\d+.*\?\?.*claude\s*$" | grep -v grep | awk '{print $2}' || true)
            if [ -n "$orphans" ]; then
                for pid in $orphans; do
                    local tty=$(ps -p "$pid" -o tty= 2>/dev/null || echo "??")
                    if [ "$tty" = "??" ]; then
                        echo "    kill orphan $pid"
                        kill -9 "$pid" 2>/dev/null || true
                    fi
                done
            fi
        fi

        echo "  Killing $bot_file (PID $bot_pid)"
        kill -9 "$bot_pid" 2>/dev/null || true
        sleep 2
    else
        echo "  $bot_file not running"
    fi

    clean_lock "$name"
}

do_start() {
    local name="$1"
    local bot_file="${name}_bot.py"

    echo "  Starting $bot_file..."
    nohup python3 "$bot_file" > "/tmp/${name}_bot.log" 2>&1 &
    sleep 2

    local new_pid=$(find_bot_pid "${bot_file}")
    if [ -n "$new_pid" ]; then
        echo "  ✓ $bot_file running (PID $new_pid)"
    else
        echo "  ✗ FAILED to start $bot_file!"
    fi
}

format_duration() {
    local s=$1
    if [ "$s" -lt 60 ]; then
        echo "${s}s"
    elif [ "$s" -lt 3600 ]; then
        echo "$((s/60))m$((s%60))s"
    else
        echo "$((s/3600))h$((s%3600/60))m"
    fi
}

# Graceful restart via flag — bot detects flag, exits, bot_watcher restarts
# Only works for claude (has flag check in intercom watcher)
flag_and_wait() {
    local name="$1"
    local flag_file="${MEMORY_DIR}/.restart_${name}"
    local bot_file="${name}_bot.py"
    local waited=0

    echo "  Tạo restart flag: $flag_file"
    touch "$flag_file"

    # Đợi bot tự exit (check mỗi 10s, timeout sau MAX_WAIT)
    while true; do
        local bot_pid=$(find_bot_pid "${bot_file}")
        if [ -z "$bot_pid" ]; then
            echo "  ✓ $name đã tự exit sau $(format_duration $waited)"
            # bot_watcher sẽ tự restart, nhưng nếu muốn nhanh thì start luôn
            sleep 5
            local new_pid=$(find_bot_pid "${bot_file}")
            if [ -n "$new_pid" ]; then
                echo "  ✓ bot_watcher đã restart $name (PID $new_pid)"
            else
                echo "  bot_watcher chưa restart, start thủ công..."
                do_start "$name"
            fi
            return
        fi

        if [ "$waited" -ge "$MAX_WAIT" ]; then
            echo "  ⏰ Đã đợi $(format_duration $waited) — force kill"
            rm -f "$flag_file" 2>/dev/null
            do_kill "$name"
            do_start "$name"
            return
        fi

        echo "  ⏳ Đợi $name tự exit... ($(format_duration $waited))"
        sleep 10
        waited=$((waited + 10))
    done
}

# Wait for bot to finish thinking, then restart (for non-claude bots)
# Force kill after MAX_WAIT (1 hour)
wait_and_restart() {
    local name="$1"
    local waited=0

    while true; do
        if check_thinking "$name"; then
            if [ "$THINKING_SECONDS" -ge "$MAX_WAIT" ]; then
                echo "  ⏰ $name đã thinking $(format_duration $THINKING_SECONDS) (>1h) → force kill"
                do_kill "$name"
                do_start "$name"
                return
            fi
            echo "  ⏳ $name đang thinking ($(format_duration $THINKING_SECONDS)) — đợi 5 phút..."
            sleep "$WAIT_INTERVAL"
            waited=$((waited + WAIT_INTERVAL))
        else
            echo "  $name idle → restart ngay"
            do_kill "$name"
            do_start "$name"
            return
        fi
    done
}

restart_one() {
    local name="$1"
    echo "=== Restarting $name bot ==="

    if check_thinking "$name"; then
        echo "  ⚠️  $name đang THINKING (child PID $THINKING_CHILD_PID, đã chạy $(format_duration $THINKING_SECONDS))"

        case "$MODE" in
            force)
                echo "  --force: killing ngay"
                do_kill "$name"
                do_start "$name"
                ;;
            wait)
                if [ "$name" = "claude" ]; then
                    echo "  --wait: tạo restart flag, đợi Claude tự restart..."
                    flag_and_wait "$name"
                elif [ "$THINKING_SECONDS" -ge "$MAX_WAIT" ]; then
                    echo "  Đã thinking >1h → force kill"
                    do_kill "$name"
                    do_start "$name"
                else
                    echo "  --wait: đợi bot xong (check mỗi 5 phút, force kill sau 1h)..."
                    wait_and_restart "$name"
                fi
                ;;
            ask)
                echo "  Bạn muốn: [w]ait / [f]orce kill / [s]kip? (w/f/s, default=s)"
                read -r -t 30 answer || answer="s"
                case "$answer" in
                    w|W)
                        if [ "$name" = "claude" ]; then
                            flag_and_wait "$name"
                        else
                            wait_and_restart "$name"
                        fi
                        ;;
                    f|F) do_kill "$name"; do_start "$name" ;;
                    *)   echo "  Bỏ qua $name"; echo ""; return ;;
                esac
                ;;
        esac
    else
        # Idle → restart ngay
        do_kill "$name"
        do_start "$name"
    fi
    echo ""
}

restart_all() {
    local idle_bots=()
    local thinking_bots=()

    # Phase 1: phân loại idle vs thinking
    for name in claude gemini gpt copilot; do
        if check_thinking "$name"; then
            thinking_bots+=("$name")
            echo "[$name] THINKING ($(format_duration $THINKING_SECONDS))"
        else
            idle_bots+=("$name")
            echo "[$name] idle"
        fi
    done
    echo ""

    # Phase 2: restart idle bots trước
    if [ ${#idle_bots[@]} -gt 0 ]; then
        echo "--- Restart idle bots trước ---"
        for name in "${idle_bots[@]}"; do
            echo "=== Restarting $name bot ==="
            do_kill "$name"
            do_start "$name"
            echo ""
        done
    fi

    # Phase 3: xử lý thinking bots
    if [ ${#thinking_bots[@]} -gt 0 ]; then
        echo "--- Xử lý thinking bots ---"
        for name in "${thinking_bots[@]}"; do
            echo "=== Restarting $name bot ==="
            check_thinking "$name"  # refresh thời gian
            echo "  ⚠️  $name đang THINKING ($(format_duration $THINKING_SECONDS))"

            case "$MODE" in
                force)
                    echo "  --force: killing ngay"
                    do_kill "$name"
                    do_start "$name"
                    ;;
                wait)
                    if [ "$name" = "claude" ]; then
                        echo "  --wait: tạo restart flag, đợi Claude tự restart..."
                        flag_and_wait "$name"
                    elif [ "$THINKING_SECONDS" -ge "$MAX_WAIT" ]; then
                        echo "  Đã thinking >1h → force kill"
                        do_kill "$name"
                        do_start "$name"
                    else
                        wait_and_restart "$name"
                    fi
                    ;;
                ask)
                    echo "  [w]ait / [f]orce kill / [s]kip? (w/f/s, default=s)"
                    read -r -t 30 answer || answer="s"
                    case "$answer" in
                        w|W)
                            if [ "$name" = "claude" ]; then
                                flag_and_wait "$name"
                            else
                                wait_and_restart "$name"
                            fi
                            ;;
                        f|F) do_kill "$name"; do_start "$name" ;;
                        *)   echo "  Bỏ qua $name" ;;
                    esac
                    ;;
            esac
            echo ""
        done
    fi
}

# Main
case "${1:-all}" in
    claude)  restart_one claude ;;
    gemini)  restart_one gemini ;;
    gpt)     restart_one gpt ;;
    copilot) restart_one copilot ;;
    all)     restart_all ;;
    *)
        echo "Usage: $0 {claude|gemini|gpt|copilot|all} [--force|--wait]"
        echo "  --force (-f): kill ngay, không hỏi"
        echo "  --wait  (-w): claude: tạo flag đợi tự restart; others: đợi thinking xong"
        echo "  (default):    hỏi confirm nếu đang thinking"
        exit 1
        ;;
esac

echo "=== Done ==="
ps aux | grep -E "(claude_bot|gemini_bot|gpt_bot|copilot_bot)\.py" | grep -v grep || true
