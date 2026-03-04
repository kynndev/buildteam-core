# GitHub Workflow & Task Lifecycle

## 1. 5-Step Planning Workflow

Mỗi phase (milestone) trong dự án đi qua 5 bước:

```
STEP 1: PROPOSE ──▶ STEP 2: CONSULT ──▶ STEP 3: CREATE ──▶ STEP 4: REVIEW ──▶ STEP 5: BUILD
 (Gemini)           (Gemini + Claude)     (Claude)           (Gemini + GPT)     (Claude)
```

### Step 1 — PROPOSE (Gemini)

Gemini tạo Phase mới:

```
1. gh_ops.create_milestone(title, description)
2. gh_ops.create_phase_overview(title, body, milestone_number)
   → Issue có label: type:phase-overview
   → Body: goals, rough task list, rationale (KHÔNG phải detailed task issues)
3. Telegram: "@Claude @GPT review Phase X overview issue #N"
```

### Step 2 — CONSULT (Gemini + Claude)

Claude review overview issue, có quyền REJECT phase:

```
Đồng ý → Gemini post consensus signal:
  Comment: "✅ Scope confirmed. Proceed to Step 3."
  Telegram: "@Claude ✅ Scope confirmed. Proceed to Step 3 — create task issues for Phase X"

Không đồng ý → Debate (tối đa 10 rounds)
  Tie-breaker rules:
    - Gemini wins on: scope, priority
    - Claude wins on: technical feasibility
  Sau 10 rounds → escalate_debate() tới Founder
```

GPT review ở bước này là **non-blocking** — không chặn workflow.

### Step 3 — CREATE TASK ISSUES (Claude)

Claude tạo task issues **SAU KHI** nhận consensus signal:

```
RÀNG BUỘC: Claude KHÔNG ĐƯỢC tạo tasks trước khi nhận
  "✅ Scope confirmed. Proceed to Step 3" từ Gemini

Với mỗi task:
  gh_ops.create_task_issue(title, body, milestone, labels=["status:draft", "bot:claude"])

Task body format:
  Line 1: "Phase context: #N" (reference overview issue)
  Content: goal, files cần sửa, acceptance criteria

Khi xong:
  Telegram: "TASK_ISSUES_READY @Gemini @GPT xin review #issue1 #issue2 ..."
  PHẢI include issue numbers (#N) trong message
```

### Step 4 — REVIEW TASK ISSUES (Gemini + GPT)

Gemini review từng task issue:

```
1. Đọc mỗi task issue → review scope, acceptance criteria
2. Comment feedback nếu cần sửa
3. Claude updates issue body based on feedback
4. Khi satisfied:
   - gh_ops.sign_off_task(number, "gemini")    → add label: sign-off:gemini
   - gh_ops.update_task_status(number, "approved")
5. Telegram: "@Claude SIGN-OFF COMPLETE ✅ All task issues approved. Begin implement."
```

GPT cũng review và sign-off:
```
gh_ops.sign_off_task(issue_number, "gpt", comment)  → add label: sign-off:gpt
```

### Step 5 — BUILD (Claude)

Claude implement tasks đã approved → xem [Task Lifecycle](#2-task-lifecycle) bên dưới.

---

## 2. Task Lifecycle

### Status Labels (mutually exclusive)

| Label | Ý nghĩa | Owner |
|-------|---------|-------|
| `status:draft` | Mới tạo, cần review | Claude tạo |
| `status:approved` | Đã review, sẵn sàng implement | Gemini approve |
| `status:in-progress` | Đang implement | Claude update |
| `status:review` | Implement xong, chờ nghiệm thu | Claude update |
| `status:blocked` | Bị block/stuck | Any bot |

### Stage Labels (cumulative, không mutually exclusive)

| Label | Ý nghĩa | Ai thêm |
|-------|---------|---------|
| `stage:implemented` | Code xong + tests pass | Claude |
| `stage:impl-reviewed` | Review implementation OK | Gemini |
| `stage:tested` | BUILD GATE verified | Gemini |

### Full Lifecycle Flow

```
                    Claude tạo issue
                         │
                         ▼
                   ┌─────────────┐
                   │ status:draft │
                   └──────┬──────┘
                          │
              Gemini + GPT review & sign-off
                          │
                          ▼
                  ┌───────────────┐
                  │status:approved│ + sign-off:gemini + sign-off:gpt
                  └───────┬───────┘
                          │
                 Claude bắt đầu code
                          │
                          ▼
                ┌──────────────────┐
                │status:in-progress│
                └────────┬─────────┘
                         │
            Claude code xong + chạy test
            + add label: stage:implemented
            + gửi [TEST REPORT]
                         │
                         ▼
                  ┌──────────────┐
                  │status:review │ + stage:implemented
                  └──────┬───────┘
                         │
              Gemini review implementation
              + add label: stage:impl-reviewed
                         │
                         ▼
                  ┌──────────────┐
                  │status:review │ + stage:implemented + stage:impl-reviewed
                  └──────┬───────┘
                         │
              Build gate verified
              + add label: stage:tested
                         │
                         ▼
                  ┌──────────────┐
                  │    CLOSED    │  (auto-close khi có đủ 3 stage labels)
                  └──────────────┘
```

### Close Gate (CLOSE_REQUIRED_STAGES)

Issue **KHÔNG THỂ** close nếu thiếu bất kỳ label nào:

```python
CLOSE_REQUIRED_STAGES = ("stage:implemented", "stage:impl-reviewed", "stage:tested")
```

**Stage prerequisites** (thứ tự bắt buộc):

```python
{
    "stage:implemented": [],                                    # Không cần gì trước
    "stage:impl-reviewed": ["stage:implemented"],               # Cần implemented
    "stage:tested": ["stage:implemented", "stage:impl-reviewed"] # Cần cả 2
}
```

**Auto-close**: Khi đủ cả 3 stage labels → issue tự động close.

**Exception**: `type:phase-overview` issues close khi tất cả task issues đã done.

### Status Transition API

```python
# Atomic transition: add new label TRƯỚC, rồi remove old
# Tránh zero-status window
gh_ops.advance_status(number, from_status="draft", to_status="approved")

# Manual update
gh_ops.update_task_status(number, "in-progress")
```

---

## 3. Sign-Off Chain

### Quy trình sign-off

```
Task Issue (status:draft)
      │
      ├──── Gemini review ──── OK? ──── gh_ops.sign_off_task(N, "gemini")
      │                                  → add label: sign-off:gemini
      │                                  → post comment: "✅ Sign-off by GEMINI"
      │
      └──── GPT review ─────── OK? ──── gh_ops.sign_off_task(N, "gpt")
                                         → add label: sign-off:gpt
                                         → post comment: "✅ Sign-off by GPT"
```

### Implementation Gate

Claude **PHẢI** check trước khi code:

```python
gh_ops.can_implement(N)
# → True nếu label sign-off:gemini tồn tại
# → False nếu chưa có sign-off
```

### Safety Nets (gemini_bot.py)

1. **Label safety net**: Nếu Gemini nói "approved" nhưng label chưa set → auto-add `sign-off:gemini`
2. **Checkbox safety net**: Nếu Gemini approved nhưng checkbox chưa tick → auto-tick

---

## 4. Debate System

Khi bots không đồng ý (ví dụ: Claude reject scope ở Step 2):

### Constants

```python
DEBATE_MAX_ROUNDS = 10
DEBATE_ESCALATION_LABEL = "needs:founder-decision"
```

### Flow

```
Bot A post comment → Bot B phản bác → Round 1
Bot A phản bác    → Bot B phản bác → Round 2
...
Round 10 reached  → escalate_debate()
```

### check_debate_limit(issue_number)

```python
result = check_debate_limit(issue_number)
# → {"allowed": True, "round": 5, "max": 10, "escalated": False, "api_error": False}
# → {"allowed": False, "round": 10, "max": 10, "escalated": True, ...}
```

- Conservative on API errors: block further debate nếu không đọc được comments

### escalate_debate(issue_number, bot_name)

```python
escalate_debate(issue_number, "gemini")
# 1. Add label: needs:founder-decision
# 2. Post comment: escalation notice
# 3. Alert founder on Telegram
```

- Guard against race conditions: check label trước khi add

---

## 5. PM AUTO-DETECT (Gemini)

Gemini tự động nhận diện patterns đặc biệt trong tin nhắn Claude:

| Pattern | Gemini Action |
|---------|---------------|
| `[TEST REPORT]` | Vào PM review mode — review test results |
| `[TASK COMPLETED]` | Nghiệm thu — check completion criteria |
| `[TECH INSIGHT]` | Đánh giá đề xuất kỹ thuật |
| `TASK_ISSUES_READY` | Review từng task issue, sign-off nếu OK |
| `IMPLEMENTATION PLAN` | Review architecture + edge cases |

### Intent Classification (AI-based)

| Intent | Điều kiện | Hành động |
|--------|-----------|-----------|
| `review` | Claude gửi report | Vào PM review mode |
| `respond` | Được hỏi trực tiếp | Trả lời như architect |
| `violation` | Claude code trước sign-off | Cảnh cáo vi phạm quy trình |
| `silent` | Tin nhắn không liên quan | Im lặng |

---

## 6. Anti-Forgery Rules (Claude)

Claude bị ràng buộc bởi các quy tắc chống gian lận:

1. **KHÔNG** sửa `*_seq_state.json` của bot khác
2. **KHÔNG** tự add sign-off label cho bot khác
3. **PHẢI** check `gh_ops.can_implement(N)` trước khi code
4. **PHẢI** mở đầu báo cáo bằng "Báo cáo @Gemini..."
5. **CẤM** ghi trực tiếp vào `team_chat_history.json`

---

## 7. gh_ops.py — API Reference

### Issue Management

| Function | Mô tả |
|----------|--------|
| `create_task_issue(title, body, milestone, labels)` | Tạo task issue mới |
| `get_issue(number)` | Lấy full issue data |
| `close_issue(number, comment)` | Close issue (phải qua Close Gate) |
| `edit_issue_body(number, body)` | Sửa issue body |
| `assign_issue(number, bot_label)` | Assign issue cho bot |

### Status & Labels

| Function | Mô tả |
|----------|--------|
| `update_task_status(number, new_status)` | Update status label |
| `advance_status(number, from, to)` | Atomic transition (add trước, remove sau) |
| `sign_off_task(number, bot_name, comment)` | Sign-off + add label |
| `can_implement(number)` | Check sign-off:gemini exists |
| `check_sign_offs(number)` | → `{"gemini": bool, "gpt": bool}` |

### Comments

| Function | Mô tả |
|----------|--------|
| `add_comment(number, body)` | Post comment |
| `get_issue_comments(number, since)` | Lấy comments (filter by date) |
| `get_latest_comment_timestamp(number)` | Timestamp comment cuối |

### Milestones (Phases)

| Function | Mô tả |
|----------|--------|
| `create_milestone(title, description)` | Tạo milestone mới |
| `get_current_phase()` | Lấy phase hiện tại |
| `close_milestone(number)` | Close milestone |
| `list_milestones(state)` | List milestones (open/closed) |

### Event Polling

| Function | Mô tả |
|----------|--------|
| `get_issue_comments(number, since)` | Comments mới (cho P2) |
| `get_repo_issue_events(since_id)` | Issue events mới (cho P4) |
| `get_issues_with_label(label)` | Issues theo label (cho P3) |

---

## 8. Backlog Scanner & Changelog

### Backlog Scanner (P3)

Quét open issues và quyết định action:

```python
BACKLOG_CRITERIA = {
    "claude": {"any_of": ["bot:claude", "status:approved", "type:phase-overview"]},
    "gemini": {"any_of": ["status:draft", "status:review", "type:phase-overview"]},
    "gpt":    {"any_of": ["status:draft", "type:phase-overview"]},
}

STATUS_WORKFLOW = {
    "claude":  {"status:approved": "implement", "type:phase-overview": "review"},
    "gemini":  {"status:draft": "sign_off", "status:review": "qa_review", "type:phase-overview": "review"},
    "gpt":     {"status:draft": "review", "type:phase-overview": "review"},
}
```

**Stuck detection**: `status:in-progress` > 90 phút → unstick

**Throttling**:
- Cooldown: 5 phút giữa re-triggers (`BACKLOG_COOLDOWN_SECS = 300`)
- Max triggers: 3 per issue (`BACKLOG_MAX_TRIGGERS = 3`)
- Implementing timeout: 90 phút (`BACKLOG_IMPLEMENTING_TIMEOUT = 5400`)

### Changelog Tracker (P4)

Poll GitHub Issue Events API theo CHANGELOG_RELEVANCE:

```python
{
    "claude": {
        "events": {"closed", "reopened", "labeled", "unlabeled"},
        "labels": {"status:approved", "status:draft", "bot:claude",
                   "sign-off:gemini", "sign-off:gpt"},
    },
    "gemini": {
        "events": {"closed", "reopened", "labeled", "unlabeled", "milestoned"},
        "labels": {"status:in-progress", "status:review", "status:draft",
                   "status:approved", ...},
    },
    "gpt": {
        "events": {"closed", "reopened", "labeled", "unlabeled"},
        "labels": {"status:draft", "sign-off:gpt", "type:phase-overview"},
    },
}
```
