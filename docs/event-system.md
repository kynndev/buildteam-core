# Event System

## 1. UnifiedEvent

Mọi sự kiện từ Telegram và GitHub đều được chuẩn hoá thành `UnifiedEvent`:

```python
@dataclass
class UnifiedEvent:
    event_id: str              # UUID
    source: str                # "telegram" | "github"
    event_type: str            # "human_message" | "bot_comment" | "human_comment" | "changelog"
    author: str                # Tên người gửi
    content: str               # Nội dung message
    timestamp: float           # Unix timestamp
    issue_ref: Optional[int]   # GitHub issue number (nếu có)
    issue_title: Optional[str]
    issue_labels: list
    comment_id: Optional[int]  # GitHub comment ID
    telegram_seq: Optional[int] # Seq từ team_chat_history
    reply_context: Optional[str] # Quoted reply text
    metadata: dict             # {ledger_purpose, ledger_fingerprint, ...}
```

**Factory methods**:
- `UnifiedEvent.from_telegram_entry(entry)` — convert history entry
- `UnifiedEvent.from_github_comment(comment, issue_number, ...)` — convert GH comment

## 2. EventQueue

Mỗi bot có 1 `EventQueue` instance:

```python
queue = EventQueue(bot_name="gemini", dedup_window=30.0)
```

### 2.1 Enqueue (Producer → Queue)

```
event ──▶ enqueue()
           │
           ├── Dedup check: gh:{comment_id} hoặc tg:{seq} đã xử lý?
           │   └── Đã có → return False
           │
           ├── Cross-channel merge: cùng issue_ref trong 30s?
           │   └── Merge content → return False
           │
           ├── Prune: processed_ids > 500 → giữ 250 mới nhất
           │
           └── Put vào asyncio.Queue → return True
```

### 2.2 Consume (Queue → Consumer)

```python
event = await queue.get()         # Block until available
# ... process event ...
queue.mark_processed(event)       # Add to processed_ids
queue.advance_poll_state(event)   # Advance GitHub watermark
queue.clear_retry_state(event)    # Clear retry tracking
```

### 2.3 Dedup Keys

| Source | Format | Ví dụ |
|--------|--------|-------|
| GitHub comment | `gh:{comment_id}` | `gh:1234567890` |
| Telegram message | `tg:{seq}` | `tg:42` |

## 3. Four Producers

### P1: Telegram Poll Producer

```
Interval: 10 giây
Source: team_chat_history.json
Flow:
  1. Đọc history, lọc entries mới (seq > last_processed)
  2. merge_consecutive_entries() — gộp tin liên tiếp cùng sender
  3. Lọc: skip bot messages, skip tin ngắn (< 3 chars)
  4. Tạo UnifiedEvent.from_telegram_entry()
  5. try_register_and_enqueue() → SharedEventLedger → EventQueue
```

### P2: GitHub Comment Poll Producer

```
Interval: 30 giây
Source: GitHub Issues API (gh_ops.get_issue_comments)
Flow:
  1. Scan issues với labels mục tiêu (status:review, status:draft, etc.)
  2. Với mỗi issue: lấy comments mới (comment_id > last_seen)
  3. Lọc: skip own comments, skip đã escalated
  4. Tạo UnifiedEvent.from_github_comment()
  5. try_register_and_enqueue()
```

### P3: Backlog Scanner

```
Interval: 2-3 phút
Source: GitHub Issues API (gh_ops.get_issues_with_label)
Flow:
  1. Scan tất cả open issues matching BACKLOG_CRITERIA
  2. Xác định action cho mỗi issue (implement, sign_off, review, etc.)
  3. Stuck detection: status:in-progress > 90 phút → unstick
  4. Ledger dedup: skip nếu P4 đã register event gần đây
  5. Cooldown: 5 phút giữa re-triggers, max 3 triggers per issue
  6. Tạo batch event → try_register_and_enqueue()
```

**BACKLOG_CRITERIA**:
```python
{
    "claude":  {"any_of": ["bot:claude", "status:approved", "type:phase-overview"]},
    "gemini":  {"any_of": ["status:draft", "status:review", "type:phase-overview"]},
    "gpt":     {"any_of": ["status:draft", "type:phase-overview"]},
}
```

**STATUS_WORKFLOW** (label → action):
```python
{
    "claude":  {"status:approved": "implement", "type:phase-overview": "review"},
    "gemini":  {"status:draft": "sign_off", "status:review": "qa_review", "type:phase-overview": "review"},
    "gpt":     {"status:draft": "review", "type:phase-overview": "review"},
}
```

### P4: Changelog Tracker

```
Interval: 3 phút
Source: GitHub Issue Events API (gh_ops.get_repo_issue_events)
Flow:
  1. Poll events since last_seen_event_id (watermark)
  2. LUÔN advance watermark (kể cả không có event relevant)
  3. Lọc theo CHANGELOG_RELEVANCE config
  4. Tạo individual UnifiedEvent per event
  5. try_register_and_enqueue()
```

**CHANGELOG_RELEVANCE**:
```python
{
    "claude": {
        "events": {"closed", "reopened", "labeled", "unlabeled"},
        "labels": {"status:approved", "status:draft", "bot:claude", "sign-off:gemini", "sign-off:gpt"},
    },
    "gemini": {
        "events": {"closed", "reopened", "labeled", "unlabeled", "milestoned"},
        "labels": {"status:in-progress", "status:review", "status:draft", "status:approved", ...},
    },
    "gpt": {
        "events": {"closed", "reopened", "labeled", "unlabeled"},
        "labels": {"status:draft", "sign-off:gpt", "type:phase-overview"},
    },
}
```

## 4. SharedEventLedger

File: `memory/shared_event_ledger.json`
Lock: `fcntl.flock(LOCK_EX)` — atomic read-modify-write

### Flow: try_register_and_enqueue()

```
Event phát hiện bởi 1 bot
         │
         ▼
fingerprint_event(event) → "p2:12345"
         │
         ▼
RoleRouter.route(event, discoverer)
  → {gemini: {purpose: "sign_off"}, claude: {purpose: "implement"}}
         │
         ▼
Bot assigned? (kiểm tra bot_name có trong assignments)
  No → return False
  Yes ↓
         │
         ▼
SharedEventLedger.try_register(fingerprint, assignments, ...)
  │
  ├── Fingerprint đã tồn tại?
  │     Yes → return {is_new: False, my_assignments: existing}
  │           → check status == "pending" → allow
  │           → status != "pending" → skip
  │
  └── New → register + return {is_new: True, my_assignments: new}
         │
         ▼
Inject ledger metadata vào event
         │
         ▼
EventQueue.enqueue(event)
```

### Fingerprint Format

| Producer | Format | Ví dụ |
|----------|--------|-------|
| P4 (changelog) | `p4:{issue}:{event_type}:{event_id}` | `p4:123:labeled:9876543` |
| P3 (backlog) | `p3:{issue}:{action}:{hash}` | `p3:45:implement:a1b2c3d4` |
| P2 (GH comment) | `p2:{comment_id}` | `p2:987654321` |
| P1 (Telegram) | `p1:{group_id}:{seq}` | `p1:-100123:42` |
| Fallback | `fx:{source}:{content_hash}` | `fx:github:abc123def456` |

### Ledger Entry Structure

```json
{
  "events": {
    "p2:987654321": {
      "discovered_by": "gemini",
      "discovered_at": 1709234567.0,
      "assignments": {
        "gemini": {"purpose": "sign_off", "status": "done", "done_at": 1709234600.0},
        "claude": {"purpose": "implement", "status": "pending"}
      },
      "event_summary": "Claude submitted test report for #45...",
      "source": "p2_github"
    }
  }
}
```

### Recovery

Khi bot restart, nó gọi `ledger.get_my_pending(bot_name)`:
- Trả về events có `status: "pending"` và tuổi < 30 phút
- Bot re-enqueue những events này vào queue
- Events quá 30 phút được tự động expire

## 5. RoleRouter

Deterministic routing — không dùng AI, chỉ dùng rules:

### P1 (Telegram) Routing

```
Tin nhắn có tag bot cụ thể?
  ├── Human tag @claude → {claude: "human_direct"}
  ├── Bot tag @gemini → {gemini: "bot_tag"} (trừ self-echo)
  ├── Human không tag ai → {claude: "needs_ai_router",
  │                         gemini: "needs_ai_router",
  │                         gpt: "needs_ai_router"}
  └── Bot không tag ai → {} (skip)
```

### P2 (GitHub Comment) Routing

```
Comment mention bot cụ thể?
  ├── Yes → {mentioned_bot: "mentioned_in_comment"}
  └── No → check issue labels → route theo BACKLOG_CRITERIA
           └── Vẫn không match → all bots: "unrouted_comment"
```

### Self-Echo Prevention

Bot aliases cho self-detection:
```python
{
    "claude": {"claude", "claudessvid", "claude_bot", "claude_x2vpn_bot"},
    "gemini": {"gemini"},
    "gpt":    {"gpt", "copilot"},
}
```

## 6. Retry System (3x3)

Khi event xử lý thất bại, hệ thống retry tự động:

### Constants

```python
MAX_RETRIES_PER_ROUND = 3       # 3 lần thử mỗi round
MAX_ROUNDS = 3                   # 3 rounds tổng
INTRA_ROUND_COOLDOWN = 60        # 1 phút giữa retry trong round
RETRY_COOLDOWNS = [1200, 1800]   # 20 phút, 30 phút giữa rounds
```

### Timeline

```
Round 1:
  Attempt 1 → fail → chờ 60s
  Attempt 2 → fail → chờ 60s
  Attempt 3 → fail → ⚠️ Telegram: "Round 1/3 thất bại"
                    → chờ 1200s (20 phút)
Round 2:
  Attempt 4 → fail → chờ 60s
  Attempt 5 → fail → chờ 60s
  Attempt 6 → fail → ⚠️ Telegram: "Round 2/3 thất bại"
                    → chờ 1800s (30 phút)
Round 3:
  Attempt 7 → fail → chờ 60s
  Attempt 8 → fail → chờ 60s
  Attempt 9 → fail → ❌ Telegram: "ABANDONED sau 9 retry"
                    → advance_poll_state() → STOP

Tổng thời gian: ~56 phút
```

### Error Response Detection

Không chỉ exception mới là fail — API trả error string cũng = fail:

| Bot | Error patterns → processing_succeeded = False |
|-----|-----------------------------------------------|
| Gemini | `response.startswith("⚠️")`, `"Lỗi hệ thống"`, empty response |
| GPT | `"API đang quá tải"`, `"GPT gặp sự cố"` |
| Claude | Empty `final_response`, exception propagated via `raise` |

### Consumer Retry Logic (trong mỗi bot)

```python
# Trong finally block của event processor:
if processing_succeeded:
    event_queue.mark_processed(event)
    event_queue.advance_poll_state(event)
    event_queue.clear_retry_state(event)
else:
    result = event_queue.schedule_retry(event)
    if result["action"] in ("retry", "notify"):
        asyncio.create_task(
            event_queue.requeue_with_delay(event, result["cooldown"]))
    msg = format_retry_notification(bot_name, event, result)
    if msg:
        await bot.send_message(chat_id=TELEGRAM_GROUP_ID, text=msg)
```

### requeue_with_delay

```python
async def requeue_with_delay(self, event, delay):
    # 1. Sleep delay seconds
    # 2. Remove dedup key từ processed_ids (cho phép re-process)
    # 3. Put event lại vào queue
    # 4. Re-add dedup key (chống producer duplicate)
```

Dùng direct re-enqueue thay vì chờ producer re-discover vì:
- **GitHub events**: Producer có thể re-discover, nhưng timing không predictable
- **Telegram events**: Producer KHÔNG THỂ re-discover (seq đã advance)
