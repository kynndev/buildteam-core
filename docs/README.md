# BuildTeam Core — Documentation

Hệ thống AI Bot Team framework, cho phép nhiều AI bots (Claude, Gemini, GPT) phối hợp tự động qua Telegram + GitHub Issues.

## Mục lục tài liệu

| File | Nội dung |
|------|----------|
| [architecture.md](architecture.md) | Kiến trúc tổng quan, data flow, event-driven system |
| [setup-guide.md](setup-guide.md) | Hướng dẫn cài đặt, cấu hình, deploy cho project mới |
| [bot-roles.md](bot-roles.md) | Vai trò, trách nhiệm, API của từng bot |
| [event-system.md](event-system.md) | Event Queue, 4 producers, dedup, retry, SharedEventLedger |
| [github-workflow.md](github-workflow.md) | 5-Step Planning, task lifecycle, sign-off chain |
| [operations.md](operations.md) | Vận hành: monitoring, restart, troubleshooting |

## Quick Start

```bash
# 1. Clone core
git clone <repo> buildteam-core

# 2. Tạo project mới
cd your-project/tools/
mkdir buildteam && cd buildteam
bash /path/to/buildteam-core/setup_project.sh

# 3. Khởi động
bash start_team.sh
```

## Thiết kế tổng quan

```
┌─────────────┐     ┌─────────────┐     ┌─────────────┐
│   Gemini     │     │   Claude    │     │    GPT      │
│  (Architect) │     │ (Developer) │     │ (Reviewer)  │
└──────┬───────┘     └──────┬──────┘     └──────┬──────┘
       │                    │                    │
       └────────────┬───────┴────────────────────┘
                    │
            ┌───────▼────────┐
            │  EventQueue    │  ← bot_commons.py
            │  + Ledger      │
            │  + RoleRouter  │
            └───────┬────────┘
                    │
       ┌────────────┼────────────┐
       │            │            │
  ┌────▼───┐  ┌────▼───┐  ┌────▼────┐
  │ P1: TG │  │P2: GH  │  │P3/P4:  │
  │ Poll   │  │Comment │  │Backlog │
  └────────┘  └────────┘  └────────┘
```

Xem [architecture.md](architecture.md) để hiểu chi tiết.
