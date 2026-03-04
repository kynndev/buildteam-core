# Kiến trúc hệ thống

## 1. Tổng quan

BuildTeam Core là framework cho phép nhiều AI bot phối hợp tự động trên 2 kênh:
- **Telegram** — giao tiếp realtime giữa bots và founder
- **GitHub Issues** — quản lý task, planning, code review

Mỗi project (ví dụ: x2vpn, SSvid) deploy một bản riêng bằng cách **symlink** các file core vào `tools/buildteam/`, chỉ giữ riêng `.env`, `project.conf`, và `memory/`.

## 2. Cấu trúc thư mục

```
buildteam-core/
├── bot_commons.py          # Shared: EventQueue, Ledger, RoleRouter, retry, dedup
├── project_config.py       # Config loader: .env + project.conf → constants
├── router.py               # AI router: should_bot_respond() quyết định YES/NO
│
├── gemini_bot.py           # Bot: Architect / Project Manager
├── claude_bot.py           # Bot: Lead Developer / Executor
├── gpt_bot.py              # Bot: Third-Eye Reviewer / Researcher
├── copilot_bot.py          # Bot: Code Implementer (optional)
│
├── gh_ops.py               # GitHub Issues API wrapper (milestone, issue, label, comment)
├── git_ops.py              # Git automation (commit, push, conventional commits)
│
├── puller_service.py       # Single-writer: poll Telegram → team_chat_history.json
├── bot_watcher.py          # Process supervisor: auto-restart crashed bots
├── observer.py             # Health monitoring, alarm detection, git auto-sync
│
├── start_team.sh           # Launcher: start tất cả services
├── restart_bot.sh          # Safe restart: chờ bot thinking xong
├── setup_project.sh        # Interactive setup wizard
├── link_core.sh            # Tạo symlinks từ project → core
│
├── templates/              # Template cho project.conf, .env, rules.md
├── tests/                  # Unit tests (pytest)
└── docs/                   # Tài liệu (bạn đang đọc)
```

### Project deployment (symlink pattern)

```
your-project/
├── tools/
│   └── buildteam/
│       ├── .env                    # Secrets (local)
│       ├── project.conf            # Identity (local)
│       ├── memory/                 # Runtime state (local)
│       ├── bot_commons.py → core/bot_commons.py     (symlink)
│       ├── gemini_bot.py  → core/gemini_bot.py      (symlink)
│       ├── claude_bot.py  → core/claude_bot.py      (symlink)
│       ├── gpt_bot.py     → core/gpt_bot.py        (symlink)
│       └── ...            → core/...               (symlinks)
```

## 3. Data Flow

### 3.1 Single-Writer Architecture

Chỉ **puller_service.py** được phép ghi vào `team_chat_history.json`:

```
Telegram API
     │
     ▼
puller_service.py ──write──▶ team_chat_history.json
                                     │
                    ┌────────────────┼────────────────┐
                    │ read           │ read            │ read
                    ▼                ▼                 ▼
               gemini_bot       claude_bot         gpt_bot
                    │                │                 │
                    └────────────────┼─────────────────┘
                                     │
                              Telegram API (send_message)
```

**Tại sao single-writer?** Tránh race condition khi nhiều bots ghi đồng thời. Puller dùng `fcntl.flock(LOCK_EX)` + atomic write (temp file → rename).

### 3.2 Event-Driven Processing

Mỗi bot có 1 event loop gồm **N producers** và **1 consumer**:

```
┌─────────────────────────────────────────────────┐
│                   Bot Process                    │
│                                                  │
│  ┌──────────┐  ┌──────────┐  ┌────────┐        │
│  │P1: TG    │  │P2: GH    │  │P3/P4:  │        │
│  │Poll 10s  │  │Poll 30s  │  │Scan 3m │        │
│  └────┬─────┘  └────┬─────┘  └───┬────┘        │
│       │              │            │              │
│       └──────────┬───┴────────────┘              │
│                  ▼                                │
│          ┌──────────────┐                        │
│          │  EventQueue  │  dedup + merge          │
│          └──────┬───────┘                        │
│                 ▼                                 │
│          ┌──────────────┐                        │
│          │  Consumer    │  sequential processing  │
│          │  (1 at a time)│                        │
│          └──────────────┘                        │
└──────────────────────────────────────────────────┘
```

**4 Producer priorities:**

| Priority | Source | Interval | Mô tả |
|----------|--------|----------|--------|
| P1 | Telegram | 10s | Poll `team_chat_history.json` cho tin nhắn mới |
| P2 | GitHub Comments | 30s | Poll GitHub Issues API cho comments mới |
| P3 | Backlog Scanner | 2-3 min | Scan tất cả open issues, tìm task cần xử lý |
| P4 | Changelog Tracker | 3 min | Poll GitHub Issue Events API (label changes, closed, etc.) |

### 3.3 Cross-Bot Coordination

```
                 SharedEventLedger
                 (shared_event_ledger.json)
                        │
         ┌──────────────┼──────────────┐
         │              │              │
    Gemini Bot     Claude Bot      GPT Bot
         │              │              │
         ▼              ▼              ▼
    fingerprint → try_register → RoleRouter.route()
         │              │              │
    "Assigned to me?"   │        "Assigned to me?"
         │         "Yes → enqueue"     │
         ▼              │              ▼
    enqueue event  ◄────┘         enqueue event
```

Khi 1 bot phát hiện event:
1. **Fingerprint**: Tạo ID duy nhất cho event (ví dụ: `p2:12345` cho GitHub comment #12345)
2. **Route**: RoleRouter quyết định bot nào xử lý (dựa trên mention, labels, event type)
3. **Register**: SharedEventLedger ghi atomic (fcntl lock) — nếu đã có thì skip
4. **Enqueue**: Chỉ bot được assign mới enqueue vào queue của mình

## 4. Config System

### project.conf (identity)

```ini
[project]
name = My App
slug = myapp
tagline = Best app ever
description = A great application
product_philosophy = User first

[founder]
name = john
display_name = John

[bots]
claude_username = @ClaudeMyAppBot
gemini_username = @GeminiMyAppBot
gpt_username = @GptMyAppBot

[infrastructure]
github_repo = owner/repo

[build]
macos_script = ./build_macos.sh

[memory]
knowledge_layout = per_bot
```

### .env (secrets)

```bash
PROJECT_DIR=/path/to/project
TELEGRAM_GROUP_ID=-1001234567890
TELEGRAM_USER_ID=123456789
CLAUDE_BOT_TOKEN=...
GEMINI_BOT_TOKEN=...
GPT_BOT_TOKEN=...
PULLER_BOT_TOKEN=...
GEMINI_API_KEY=...
OPENAI_API_KEY=...
GITHUB_REPO=owner/repo
```

### project_config.py (loader)

Load cả 2 file trên, export constants cho tất cả bots:
- `PROJECT_NAME`, `PROJECT_DIR`, `TELEGRAM_GROUP_ID`
- `CLAUDE_BOT_TOKEN`, `GEMINI_API_KEY`, `OPENAI_API_KEY`
- `MEMORY_DIR`, `TEAM_HISTORY_FILE`, `PAUSE_FILE`
- `core_anchor_prompt(role)` — dynamic system prompt per role

## 5. File State Runtime

Hệ thống dùng file-based state (không cần database):

| File | Writer | Mô tả |
|------|--------|--------|
| `team_chat_history.json` | puller_service | Lịch sử chat Telegram (monotonic seq) |
| `shared_event_ledger.json` | all bots | Cross-bot coordination (fcntl locked) |
| `{bot}_gh_poll_state.json` | per bot | Last seen comment ID per GitHub issue |
| `{bot}_gh_events_state.json` | per bot | Last seen GitHub event ID (watermark) |
| `{bot}_backlog.json` | per bot | Backlog scanner state per issue |
| `{bot}_seq_state.json` | per bot | Last processed Telegram seq |
| `{bot}_status.json` | per bot | Current status (idle/thinking) |
| `.{bot}_thinking.lock` | per bot | Thinking lock (PID, child_pid, timestamp) |
| `{bot}_action_ledger.json` | per bot | Audit: completed actions |
| `{bot}_speech_ledger.json` | per bot | Audit: communications |
| `claude_sessions.json` | claude_bot | Claude CLI session IDs |
| `.pause_bots` | founder | Pause marker (existence = paused) |
| `processed_telegram_msgs.json` | all bots | Message dedup (24h TTL) |

## 6. Process Model

```
start_team.sh
     │
     ├── puller_service.py      (Phase 1: start first)
     │
     ├── gemini_bot.py          (Phase 2: immediate)
     ├── gpt_bot.py
     ├── observer.py
     ├── copilot_bot.py         (if configured)
     │
     └── claude_bot.py          (Phase 3: wait if thinking)
```

Mỗi bot là 1 **process riêng** với PID file tại `memory/.{bot}.pid`.

**bot_watcher.py** giám sát mỗi 30s, auto-restart nếu crash (60s cooldown chống restart loop).

**Graceful shutdown**: SIGTERM → set `shutting_down = True` → loops thoát tự nhiên. Claude đặc biệt: chờ subprocess xong trước khi kill.
