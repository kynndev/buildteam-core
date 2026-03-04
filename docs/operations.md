# Vận hành & Monitoring

## 1. Khởi động hệ thống

### start_team.sh

```bash
bash start_team.sh
```

**3 phases khởi động** (có thứ tự):

```
Phase 1: puller_service.py          ← PHẢI start trước (single-writer)
          │ chờ 2 giây
          ▼
Phase 2: gemini_bot.py              ← Start ngay
         gpt_bot.py
         observer.py
         extra_bot_files (từ project.conf)
          │
          ▼
Phase 3: claude_bot.py              ← Chờ nếu đang thinking
```

**Claude thinking check**:
- Đọc `.claude_thinking.lock` → kiểm tra child_pid còn sống
- Nếu đang thinking: chờ tối đa 1 giờ (check mỗi 5 phút)
- Nếu timeout: force restart với warning

**Config đọc từ `project.conf`**:
```ini
[bots]
claude_username = @ClaudeBot
gemini_username = @GeminiBot
gpt_username = @GptBot

[project]
extra_bot_files = custom_bot.py    # comma-separated, optional
```

### Log files

Mỗi service ghi log riêng:

| Service | Log file |
|---------|----------|
| Puller | `puller_service.log` |
| Claude | `claude_bot.log` |
| Gemini | `gemini_bot.log` |
| GPT | `gpt_bot.log` |
| Observer | `observer.log` |
| Bot Watcher | `bot_watcher.log` |

**Monitor realtime**:
```bash
tail -f puller_service.log claude_bot.log gemini_bot.log gpt_bot.log observer.log
```

---

## 2. Restart Bot

### restart_bot.sh

```bash
# Restart 1 bot
bash restart_bot.sh claude
bash restart_bot.sh gemini
bash restart_bot.sh gpt

# Restart tất cả
bash restart_bot.sh all

# Options
bash restart_bot.sh claude --force   # Kill ngay, không chờ
bash restart_bot.sh claude --wait    # Chờ thinking xong, tự restart
```

### Restart modes

| Mode | Flag | Hành vi |
|------|------|---------|
| Force | `--force`, `-f` | Kill ngay lập tức |
| Wait | `--wait`, `-w` | Claude: tạo restart flag, chờ tự exit; Others: chờ thinking xong |
| Default | (không có flag) | Interactive prompt (30s timeout) |

### Thinking lock check

Trước khi kill, script kiểm tra bot có đang thinking không:

```
1. Đọc {MEMORY_DIR}/.{bot}_thinking.lock
2. Parse JSON: {"child_pid": int, "started": timestamp}
3. kill -0 <child_pid> → process còn sống?
4. Tính thời gian thinking: time() - started
5. Nếu child chết nhưng lock tồn tại → stale lock, clean up
```

### Kill procedure

```
1. Tìm bot PID: pgrep -f + lsof verify working directory
2. Kill child processes: pgrep -P <bot_pid>
3. Claude-specific: kill orphaned claude CLI processes (TTY = "??")
4. Kill bot: kill -9 <bot_pid>
5. Chờ 2 giây
6. Clean thinking lock: rm -f .{bot}_thinking.lock
```

### Graceful restart (Claude only)

```
1. Tạo flag: {MEMORY_DIR}/.restart_claude
2. Claude phát hiện flag trong poll cycle → os._exit(0)
3. bot_watcher detect exit → auto-restart
4. Timeout: 1 giờ → fallback to manual restart
```

---

## 3. Process Supervision (bot_watcher.py)

### Tổng quan

```
bot_watcher.py (daemon)
       │
       │  mỗi 30 giây
       ▼
  ┌─────────────────────────┐
  │ Check .{bot}.pid files  │
  │                         │
  │ PID alive? → OK         │
  │ PID dead?  → RESTART    │
  │ No PID?    → SKIP       │
  └─────────────────────────┘
```

### Bots được monitor

```python
BOTS = {
    "claude":  "claude_bot.py",
    "gemini":  "gemini_bot.py",
    "gpt":     "gpt_bot.py",
    "puller":  "puller_service.py",
}
```

### Crash detection & auto-restart

1. Đọc PID từ `.{bot}.pid`
2. `kill -0 <pid>` → process alive? → skip
3. PID file tồn tại nhưng process dead → **CRASHED**
4. Clean stale thinking lock (nếu cả parent + child dead)
5. Restart: `subprocess.Popen([python3, bot_path], start_new_session=True)`

### Restart cooldown

- **60 giây** giữa các lần restart cho cùng 1 bot
- Ngăn restart loop khi bot có fatal startup bug
- Log: `"[{name}] Cooldown active ({elapsed}s < 60s)"`

### Pause awareness

- Nếu `.pause_bots` tồn tại → skip tất cả restart checks
- bot_watcher vẫn chạy, chỉ không restart

---

## 4. Health Monitoring (observer.py)

### 3 periodic tasks

| Task | Interval | Mô tả |
|------|----------|--------|
| Relay Health Monitor | 60s | Check relay status từ database |
| Health Snapshot | 24h | Generate full system snapshot |
| Git Auto-Sync | 10 phút | Commit + push changes |

### Relay Health Monitor

```
Query: SELECT * FROM relays
Check: status="online" nhưng health_status in ["offline", "degraded"]
       → Trigger alarm
```

Yêu cầu `DATABASE_URL` trong `.env`. Skip nếu không có.

### Health Snapshot

Output: `{MEMORY_DIR}/health_snapshot.json`

```json
{
  "timestamp": 1709234567.0,
  "datetime_iso": "2024-03-01T12:34:56Z",
  "relays": [
    {"id": 1, "name": "relay-1", "country": "US", "status": "online",
     "health": "healthy", "load": 45, "capacity": 100, "latency": 12}
  ],
  "system_stats": {
    "total_active_sessions": 150,
    "total_relays": 5,
    "online_relays": 4
  }
}
```

### Git Auto-Sync

- Gọi `git_ops.sync_all()` mỗi 10 phút
- Auto-commit với Conventional Commits format
- Auto-push với cooldown 60s giữa các lần push
- Author: `"AI Bot Team <bot-team@ssvid.net>"`

**Files bị ignore** (không commit):
```
.pause_bots, .log, .env, gemini_key, .pytest_cache,
_status.json, _sessions.json, team_chat_history,
.puller_offset.json, *_seq_state.json, .*.lock, .*.pid
```

### Alarm System

**Critical keywords** trigger alarm:
```
ERROR, CRITICAL, EXCEPTION, Traceback, failed,
UndefinedColumnError, ConnectionRefusedError
```

**Alarm structure**:
```json
{
  "timestamp": 1709234567.0,
  "source": "RELAY",
  "level": "ERROR",
  "message": "Relay relay-1 degraded",
  "resolved": false
}
```

Stored: `{MEMORY_DIR}/production_alarms.json` (circular buffer, giữ 20 alarms cuối)

---

## 5. Pause / Resume

### Pause tất cả bots

```bash
touch memory/.pause_bots
```

**Hành vi khi pause**:
- bot_watcher: skip tất cả restart checks
- Bots: check `PAUSE_FILE` trong main loop → không process event mới
- Bots vẫn chạy, chỉ không xử lý work mới

### Resume

```bash
rm memory/.pause_bots
```

Bots tự động resume trong cycle tiếp theo.

---

## 6. PID Files & Status Files

### PID Files

| Component | Path |
|-----------|------|
| Claude | `{MEMORY_DIR}/.claude.pid` |
| Gemini | `{MEMORY_DIR}/.gemini.pid` |
| GPT | `{MEMORY_DIR}/.gpt.pid` |
| Puller | `{MEMORY_DIR}/.puller.pid` |
| Bot Watcher | `{MEMORY_DIR}/.watcher.pid` |

- Format: plain text, single integer
- Atomic write: temp file → rename

### Status Files

| Bot | Path |
|-----|------|
| Claude | `{MEMORY_DIR}/claude_status.json` |
| Gemini | `{MEMORY_DIR}/gemini_status.json` |
| GPT | `{MEMORY_DIR}/gpt_status.json` |

Format:
```json
{"state": "thinking", "timestamp": 1709234567.0}
{"state": "idle", "timestamp": 1709234600.0}
```

### Thinking Lock Files

| Bot | Path |
|-----|------|
| Claude | `{MEMORY_DIR}/.claude_thinking.lock` |
| Gemini | `{MEMORY_DIR}/.gemini_thinking.lock` |
| GPT | `{MEMORY_DIR}/.gpt_thinking.lock` |

Format:
```json
{"bot": "claude", "started": 1709234567.0, "pid": 12345, "child_pid": 12346}
```

**Lifecycle**:
```
acquire_thinking_lock()         → Tạo lock file
update_thinking_lock_child(pid) → Cập nhật child process PID
is_thinking()                   → Check child_pid alive
release_thinking_lock()         → Xoá lock file
```

**Auto-cleanup**: Lock > 1 giờ tự động xoá (stale).

---

## 7. Graceful Shutdown

### Signal handling

Tất cả bots handle `SIGTERM`:

```python
# Set flag
shutting_down = True

# Main loop tự thoát
while not shutting_down:
    ...

# Cleanup
remove_pid_file()
release_thinking_lock()
```

### Claude đặc biệt

Claude chờ subprocess (Claude CLI) xong trước khi exit:
- Inactivity watchdog: kill subprocess nếu không output 10 phút
- Overall watchdog: timeout sau 1.5 giờ (5400s)
- Ghi PID + child_pid vào lock file để restart script biết

### kill_previous_instance()

Mỗi bot khi khởi động gọi function này:

```
1. Đọc .{bot}.pid
2. Nếu PID cũ còn sống:
   a. Nếu đang thinking → chờ thinking xong
   b. Send SIGTERM → chờ thoát
   c. Nếu không thoát → SIGKILL
3. Ghi PID mới
```

---

## 8. Troubleshooting

### Bot không phản hồi

```bash
# 1. Check PID
cat memory/.claude.pid
kill -0 <pid>  # Process alive?

# 2. Check status
cat memory/claude_status.json

# 3. Check thinking lock
cat memory/.claude_thinking.lock
kill -0 <child_pid>  # Child alive?

# 4. Check logs
tail -100 claude_bot.log

# 5. Restart nếu cần
bash restart_bot.sh claude
```

### Bot restart loop

```
Triệu chứng: Bot crash ngay sau start, watcher restart liên tục
Chẩn đoán: Check log cho startup errors
Fix:
  1. Pause: touch memory/.pause_bots
  2. Check logs: tail -50 {bot}_bot.log
  3. Fix vấn đề (thường là .env thiếu key, API quota, etc.)
  4. Resume: rm memory/.pause_bots
```

### Stale thinking lock

```
Triệu chứng: restart_bot.sh báo bot đang thinking nhưng thật ra không
Chẩn đoán:
  cat memory/.{bot}_thinking.lock
  kill -0 <child_pid>  # Nếu "No such process" → stale

Fix:
  rm memory/.{bot}_thinking.lock
```

### Event bị mất (không process)

```
Chẩn đoán:
  1. Check shared_event_ledger.json → event có registered?
  2. Check {bot}_gh_poll_state.json → watermark đã advance qua?
  3. Check processed_telegram_msgs.json → message đã dedup?

Fix:
  - GitHub events: Thường producer sẽ re-discover
  - Telegram events: Không thể re-discover (seq đã advance)
  - Manual: restart bot để trigger ledger recovery (pending < 30 phút)
```

### API rate limit

```
Gemini: Auto-switch sang fallback API key (3 keys)
GPT: Exponential backoff (4 retries)
Claude: Session clear + retry (3 retries per turn)
GitHub: gh CLI tự handle rate limit headers
```

### Event retry thất bại

```
Triệu chứng: Telegram notification "❌ ABANDONED sau 9 retry"
Timeline: 3 retries × 3 rounds ≈ 56 phút
Chẩn đoán:
  1. Check bot log cho error pattern
  2. Thường là API issue hoặc malformed event

Fix:
  - Nếu API issue: chờ API recover, event tự retry
  - Nếu event corrupt: event đã bị abandon, có thể trigger lại manually
```

---

## 9. Timing Reference

### Poll Intervals

| Producer | Interval | Startup Delay |
|----------|----------|---------------|
| P1: Telegram | 10s | 5s |
| P2: GitHub Comments | 30s | 15-25s |
| P3: Backlog Scanner | 2-3 min | 60-75s |
| P4: Changelog Tracker | 3 min | 45-50s |

### Supervision Timing

| Component | Check Interval | Cooldown |
|-----------|----------------|----------|
| bot_watcher | 30s | 60s restart cooldown |
| Observer relay check | 60s | — |
| Observer git sync | 10 min | 60s push cooldown |
| Observer health snapshot | 24h | — |

### Thinking & Timeout

| Parameter | Value |
|-----------|-------|
| Claude CLI overall timeout | 1.5 giờ (5400s) |
| Claude CLI inactivity timeout | 10 phút |
| Thinking lock max age | 1 giờ (3600s) |
| Restart max wait for thinking | 1 giờ |
| start_team.sh max wait for Claude | 1 giờ |

### Retry Timing (3×3)

| Parameter | Value |
|-----------|-------|
| Intra-round cooldown | 60s |
| Inter-round cooldown (R1→R2) | 20 phút |
| Inter-round cooldown (R2→R3) | 30 phút |
| Total retry time | ~56 phút |
| Total attempts | 9 (3 × 3) |

---

## 10. Environment Variables

### Bắt buộc (.env)

| Variable | Mô tả |
|----------|--------|
| `TELEGRAM_GROUP_ID` | Target Telegram group |
| `CLAUDE_BOT_TOKEN` | Claude Telegram bot token |
| `GEMINI_BOT_TOKEN` | Gemini Telegram bot token |
| `GPT_BOT_TOKEN` | GPT Telegram bot token |
| `PULLER_BOT_TOKEN` | Puller service bot token |
| `OPENAI_API_KEY` | OpenAI API key |
| `GEMINI_API_KEY` | Google Gemini API key |
| `GITHUB_REPO` | GitHub repo (owner/repo) |
| `PROJECT_DIR` | Project root path |

### Tuỳ chọn

| Variable | Mô tả | Fallback |
|----------|--------|----------|
| `DATABASE_URL` | Database connection | project.conf `[infrastructure]` |
| `TELEGRAM_USER_ID` | Restrict commands to user | — |
| `GEMINI_API_KEY_2` | Fallback Gemini key | — |
| `GEMINI_API_KEY_3` | Fallback Gemini key | — |
