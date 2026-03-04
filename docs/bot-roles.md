# Vai trò & Trách nhiệm các Bot

## Tổng quan Team

```
┌─────────────────────────────────────────────────────────┐
│                    AI Bot Team                           │
│                                                          │
│  Gemini (PM/Architect)                                   │
│  ├── Ra quyết định kiến trúc, duyệt plan                │
│  ├── Review báo cáo từ Claude                            │
│  ├── Sign-off task trước khi implement                   │
│  └── Escalate khi debate vượt giới hạn                   │
│                                                          │
│  Claude (Lead Developer)                                 │
│  ├── Implement task đã approved                          │
│  ├── Chạy test, nộp [TEST REPORT]                        │
│  ├── Tạo task issues theo plan                           │
│  └── Close issue khi xong                                │
│                                                          │
│  GPT (Third-Eye Reviewer)                                │
│  ├── Review code/plan độc lập                            │
│  ├── Market research (tự động mỗi 24h)                   │
│  ├── UX deep-dive (mỗi 12h)                             │
│  └── Feature innovation brainstorm                       │
│                                                          │
│  Copilot (Code Implementer — optional)                   │
│  ├── Pair-program với Claude                             │
│  └── Proactive code audit (mỗi 4h)                      │
└─────────────────────────────────────────────────────────┘
```

---

## 1. Gemini — Project Manager & Architect

**File**: `gemini_bot.py`
**API**: Google Gemini 2.5 Flash (via `gemini_cli.agent_loop`)
**System prompt role**: `core_anchor_prompt("architect")`

### Trách nhiệm chính

| Trách nhiệm | Cách thực hiện |
|-------------|----------------|
| Duyệt plan | Đọc issue body → review → `gh_ops.sign_off_task(N, "gemini")` |
| Review báo cáo Claude | PM AUTO-DETECT: phát hiện `[TEST REPORT]`, `[TASK COMPLETED]` → vào PM review mode |
| Ra lệnh cho Claude | Phong cách mệnh lệnh thức: "Bắt đầu task X. Tiêu chí: Y." |
| Kiểm soát debate | `check_debate_limit()` → max 10 rounds → `escalate_debate()` |
| Triage cross-review từ GPT | Khi GPT gửi `[CROSS-REVIEW]` → Gemini phân loại critical/minor |

### Intent Classification

Gemini dùng AI classify để quyết định hành động:

| Intent | Điều kiện | Hành động |
|--------|-----------|-----------|
| `review` | Claude gửi report | Vào PM review mode |
| `respond` | Được hỏi trực tiếp | Trả lời như architect |
| `violation` | Claude code trước sign-off | Cảnh cáo vi phạm quy trình |
| `silent` | Tin nhắn không liên quan | Im lặng |

### API Key Management

Gemini có fallback chain cho API keys:
1. Primary key (từ `.env`)
2. Fallback key 1
3. Fallback key 2

Khi bị rate limit (429) → tự động chuyển sang key tiếp theo.

### Đặc biệt: PM AUTO-DETECT

Khi Claude gửi tin nhắn chứa pattern đặc biệt, Gemini tự động nhận diện và chuyển sang PM review mode:
- `[TEST REPORT]` → review test results
- `[TASK COMPLETED]` → nghiệm thu
- `[TECH INSIGHT]` → đánh giá đề xuất kỹ thuật

---

## 2. Claude — Lead Developer & Executor

**File**: `claude_bot.py`
**API**: Claude Code CLI (subprocess)
**System prompt role**: `core_anchor_prompt("developer")` + `core_anchor_prompt("intercom")`

### Trách nhiệm chính

| Trách nhiệm | Cách thực hiện |
|-------------|----------------|
| Implement task | Nhận task `status:approved` → code → test → report |
| Tạo task issues | Sau khi Gemini confirm scope → `gh_ops.create_task_issue()` |
| Status management | `approved` → `in-progress` → `review` → close |
| Nộp test report | `[TEST REPORT]` kèm bằng chứng log |
| Auto git commit | Sau mỗi task → `git_ops.commit_and_push()` |

### Subprocess Management

Claude chạy CLI tool qua subprocess:

```
claude -p "<message>" --output-format stream-json --verbose \
  --max-turns 100 --model sonnet [--resume <session_id>]
```

**Đặc điểm**:
- **Session persistence**: Lưu `session_id` để resume conversation across restarts
- **Multi-turn**: Hỗ trợ tối đa 4 lần chạy CLI liên tiếp (nếu đạt max_turns)
- **Inactivity watchdog**: Kill subprocess nếu không có output 10 phút
- **Overall watchdog**: Timeout sau 1.5 giờ (5400s)
- **Thinking lock**: Ghi PID + child_pid vào lock file để các bot khác biết Claude đang bận

### Anti-Forgery Rules

Claude bị ràng buộc bởi các quy tắc chống gian lận:
1. KHÔNG sửa `*_seq_state.json` của bot khác
2. KHÔNG tự add sign-off label cho bot khác
3. PHẢI check `gh_ops.can_implement(N)` trước khi code
4. PHẢI mở đầu báo cáo bằng "Báo cáo @Gemini..."
5. CẤM ghi trực tiếp vào `team_chat_history.json`

---

## 3. GPT — Third-Eye Reviewer & Researcher

**File**: `gpt_bot.py`
**API**: OpenAI GPT-4o (async client)
**System prompt role**: `core_anchor_prompt("reviewer")`

### Trách nhiệm chính

| Trách nhiệm | Cách thực hiện |
|-------------|----------------|
| Review plan độc lập | Đọc issue → `[PLAN_APPROVED]` hoặc `[PLAN_ISSUE]` |
| Sign-off task | `gh_ops.sign_off_task(N, "gpt", comment)` |
| Market research | Mỗi 24h: phân tích đối thủ → `memory/market_research.md` |
| UX review | Mỗi 12h: deep-dive 1-2 features → `memory/ux_review.md` |
| Feature innovation | Mỗi 24h: brainstorm unique features → báo team |
| Stale nudge | Mỗi 30 phút: detect task bị stuck → nhắc team |

### Tool Schema

GPT có quyền sử dụng tools:
- `list_dir(path)` — liệt kê thư mục
- `read_file(path)` — đọc file (max 50KB)
- `grep_search(query, path)` — tìm kiếm regex
- `write_file(path, content)` — ghi file
- `append_file(path, content)` — nối file
- `run_command(command)` — chạy bash command

Tool loop: tối đa 25 iterations trước khi bắt buộc trả text.

### Proactive Tasks (tự động, không cần trigger)

```
┌────────────────────────────────────────────┐
│ GPT Periodic Tasks                          │
│                                             │
│ Market Research ──── mỗi 24h ──── First: 1m │
│ UX Review ────────── mỗi 12h ──── First: 2m │
│ Feature Innovation ─ mỗi 24h ──── First: 1.5m│
│ Stale Nudge ──────── mỗi 30m ──── First: 2.5m│
└────────────────────────────────────────────┘
```

### Identity Reinforcement

GPT được nhắc liên tục để tránh echo chamber:
> "Bạn là GPT (OpenAI) — KHÔNG PHẢI Gemini (Google). KHÔNG lặp lại câu trả lời Gemini/Claude. Đi thẳng nội dung, giọng văn thẳng, ngắn, technical."

---

## 4. Copilot — Code Implementer (Optional)

**File**: `copilot_bot.py`
**API**: GitHub Copilot (via REST API)
**System prompt role**: `core_anchor_prompt("copilot")`

Chỉ được enable nếu `copilot_username` có trong `project.conf`.

### Trách nhiệm

- Pair-program với Claude (chia task, không code trùng)
- Proactive code audit mỗi 4 giờ
- Audit commands: `audit status`, `audit phase N`, `audit skip N`
- Focus: security, functional correctness, edge cases, code quality

---

## 5. So sánh APIs & Timeouts

| Bot | API | Timeout | Retry |
|-----|-----|---------|-------|
| Gemini | Gemini 2.5 Flash | 10 min | 4 retries + fallback keys |
| Claude | Claude Code CLI (subprocess) | 1.5 hours | 3 retries per turn + session clear |
| GPT | GPT-4o (async) | 5 min | 4 retries + exponential backoff |
| Copilot | GitHub Copilot API | — | — |

## 6. Startup Sequence

Mỗi bot khi khởi động thực hiện:

```
1. kill_previous_instance()          # Dedup process
2. Initialize Telegram Bot
3. Create EventQueue + BotSecretary
4. Ledger Recovery (3s delay)        # Re-enqueue pending work
5. Delayed Startup (20-40s)          # Proactive work cycle
6. Start P1: Telegram producer       # 5s delay, 10s interval
7. Start P2: GitHub producer         # 15-25s delay, 30s interval
8. Start P3: Backlog scanner         # 60-75s delay, 2-3 min interval
9. Start P4: Changelog tracker       # 45-50s delay, 3 min interval
10. Run Consumer (blocking)          # Sequential event processing
```

Delays được stagger giữa các bots để tránh API burst.
