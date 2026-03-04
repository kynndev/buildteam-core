"""
project_config.py — Central configuration loader for the AI Bot Team.

Every bot imports config from here instead of defining its own constants.
Loads secrets from .env and project identity from project.conf.
"""

import configparser
import os
from pathlib import Path

from dotenv import load_dotenv

# --- Paths ---
# When running via symlink (e.g. start_team.sh does `cd "$SCRIPT_DIR"` first),
# os.getcwd() points to the project's buildteam/ dir (where .env and
# project.conf live).  Fallback to __file__ for direct execution without symlink.
_LAUNCH_DIR = Path(os.getcwd())
if not (_LAUNCH_DIR / "project.conf").exists():
    _LAUNCH_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _LAUNCH_DIR.parent.parent  # tools/buildteam -> tools -> project root

# Load .env (secrets)
load_dotenv(_LAUNCH_DIR / ".env")

# Load project.conf (identity)
_conf = configparser.ConfigParser()
_conf.read(_LAUNCH_DIR / "project.conf")

# --- Project Identity (from project.conf) ---
PROJECT_NAME = _conf.get("project", "name", fallback="My Project")
PROJECT_SLUG = _conf.get("project", "slug", fallback="myproject")
PROJECT_WEBSITE = _conf.get("project", "website", fallback="")
PROJECT_TAGLINE = _conf.get("project", "tagline", fallback="")
PROJECT_DESCRIPTION = _conf.get("project", "description", fallback="")
PRODUCT_PHILOSOPHY = _conf.get("project", "product_philosophy", fallback="")
NORTH_STAR = _conf.get("project", "north_star", fallback="deliver value to users")

# --- Founder ---
FOUNDER_NAME = _conf.get("founder", "name", fallback="founder")
FOUNDER_DISPLAY_NAME = _conf.get("founder", "display_name", fallback="Boss")

# --- Bot Usernames (from project.conf) ---
CLAUDE_USERNAME = _conf.get("bots", "claude_username", fallback="@ClaudeBot")
GEMINI_USERNAME = _conf.get("bots", "gemini_username", fallback="@GeminiBot")
# Read gpt_username first, fallback to legacy antigravity_username for backwards compat
GPT_USERNAME = _conf.get("bots", "gpt_username", fallback="") or _conf.get("bots", "antigravity_username", fallback="@GptBot")
ANTIGRAVITY_USERNAME = GPT_USERNAME  # Legacy alias
COPILOT_USERNAME = _conf.get("bots", "copilot_username", fallback="")
HAS_COPILOT = bool(COPILOT_USERNAME)

# --- Secrets (from .env) ---
PROJECT_DIR = os.getenv("PROJECT_DIR", str(_PROJECT_ROOT))
TELEGRAM_GROUP_ID = int(os.getenv("TELEGRAM_GROUP_ID", "0"))
ALLOWED_USER_ID = int(os.getenv("TELEGRAM_USER_ID", "0"))
CLAUDE_BOT_TOKEN = os.getenv("CLAUDE_BOT_TOKEN")
GEMINI_BOT_TOKEN = os.getenv("GEMINI_BOT_TOKEN")
GPT_BOT_TOKEN = os.getenv("GPT_BOT_TOKEN") or os.getenv("ANTIGRAVITY_BOT_TOKEN")
ANTIGRAVITY_BOT_TOKEN = GPT_BOT_TOKEN  # Legacy alias
PULLER_BOT_TOKEN = os.getenv("PULLER_BOT_TOKEN")
COPILOT_BOT_TOKEN = os.getenv("COPILOT_BOT_TOKEN") if HAS_COPILOT else None
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
GITHUB_COPILOT_TOKEN = os.getenv("GITHUB_COPILOT_TOKEN") if HAS_COPILOT else None
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    _conf.get("infrastructure", "database_url", fallback=""),
)

# --- GitHub ---
GITHUB_REPO = os.getenv(
    "GITHUB_REPO",
    _conf.get("infrastructure", "github_repo", fallback=""),
)

# --- Derived Paths ---
MEMORY_DIR = os.path.join(PROJECT_DIR, "memory")
_BRIDGE_MEMORY_DIR = os.path.join(str(_LAUNCH_DIR), "memory")
STATE_DIR = os.path.join(MEMORY_DIR, ".state")
TEAM_HISTORY_FILE = os.path.join(STATE_DIR, "team_chat_history.json")
PAUSE_FILE = os.path.join(MEMORY_DIR, ".pause_bots")
CLAUDE_RULES_FILE = os.path.join(_BRIDGE_MEMORY_DIR, "claude", "rules.md")
GEMINI_RULES_FILE = os.path.join(_BRIDGE_MEMORY_DIR, "gemini", "rules.md")
GPT_RULES_FILE = os.path.join(_BRIDGE_MEMORY_DIR, "gpt", "rules.md")
# Tiered rules: core (per-request) + process (on-demand)
CLAUDE_RULES_CORE_FILE = os.path.join(_BRIDGE_MEMORY_DIR, "claude", "rules_core.md")
CLAUDE_RULES_PROCESS_FILE = os.path.join(_BRIDGE_MEMORY_DIR, "claude", "rules_process.md")
GEMINI_RULES_CORE_FILE = os.path.join(_BRIDGE_MEMORY_DIR, "gemini", "rules_core.md")
GEMINI_RULES_PROCESS_FILE = os.path.join(_BRIDGE_MEMORY_DIR, "gemini", "rules_process.md")
CLAUDE_LESSONS_FILE = os.path.join(MEMORY_DIR, "claude", "lessons.md")
GEMINI_LESSONS_FILE = os.path.join(MEMORY_DIR, "gemini", "lessons.md")
_knowledge_layout = _conf.get("memory", "knowledge_layout", fallback="per_bot")
_shared_kb = os.path.join(MEMORY_DIR, "knowledge.md")
if _knowledge_layout == "shared":
    GEMINI_KNOWLEDGE_FILE = _shared_kb
    CLAUDE_KNOWLEDGE_FILE = _shared_kb
    GPT_KNOWLEDGE_FILE = _shared_kb
else:
    # per_bot: use bot-specific file if exists, fallback to shared knowledge.md
    _gemini_kb = os.path.join(MEMORY_DIR, "gemini", "system_knowledge.md")
    _claude_kb = os.path.join(MEMORY_DIR, "claude", "system_knowledge.md")
    _gpt_kb = os.path.join(MEMORY_DIR, "gpt", "system_knowledge.md")
    GEMINI_KNOWLEDGE_FILE = _gemini_kb if os.path.isfile(_gemini_kb) else _shared_kb
    CLAUDE_KNOWLEDGE_FILE = _claude_kb if os.path.isfile(_claude_kb) else _shared_kb
    GPT_KNOWLEDGE_FILE = _gpt_kb if os.path.isfile(_gpt_kb) else _shared_kb
STORE_GUIDELINES_FILE = os.path.join(MEMORY_DIR, "store_guidelines.md")
GEMINI_KEY_FILE = os.path.join(MEMORY_DIR, "gemini_key.txt")  # legacy path

# Gemini API key: prefer .env, fallback to legacy gemini_key.txt file
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
if not GEMINI_API_KEY and os.path.isfile(GEMINI_KEY_FILE):
    with open(GEMINI_KEY_FILE, "r") as _f:
        GEMINI_API_KEY = _f.read().strip()
    if GEMINI_API_KEY:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "GEMINI_API_KEY loaded from legacy gemini_key.txt — "
            "recommend moving to .env file"
        )
CLAUDE_STATUS_FILE = os.path.join(STATE_DIR, "claude_status.json")
GEMINI_STATUS_FILE = os.path.join(STATE_DIR, "gemini_status.json")
GPT_STATUS_FILE = os.path.join(STATE_DIR, "gpt_status.json")
ANTIGRAVITY_STATUS_FILE = GPT_STATUS_FILE  # Legacy alias
if HAS_COPILOT:
    COPILOT_STATUS_FILE = os.path.join(STATE_DIR, "copilot_status.json")
    COPILOT_RULES_FILE = os.path.join(MEMORY_DIR, "copilot", "rules.md")
    COPILOT_KNOWLEDGE_FILE = os.path.join(MEMORY_DIR, "copilot", "system_knowledge.md")
else:
    COPILOT_STATUS_FILE = ""
    COPILOT_RULES_FILE = ""
    COPILOT_KNOWLEDGE_FILE = ""
CLAUDE_SESSION_FILE = os.path.join(STATE_DIR, "claude_sessions.json")
CLAUDE_CHAT_SESSION_FILE = os.path.join(STATE_DIR, "claude_chat_sessions.json")
GEMINI_SESSION_FILE = os.path.join(STATE_DIR, "gemini_sessions.json")
PROCESSED_MESSAGES_FILE = os.path.join(STATE_DIR, "processed_telegram_msgs.json")
ALARM_FILE = os.path.join(STATE_DIR, "production_alarms.json")
SNAPSHOT_FILE = os.path.join(STATE_DIR, "health_snapshot.json")


# --- Build Gate ---
BUILD_MACOS_SCRIPT = _conf.get("build", "macos_script", fallback="")
BUILD_WINDOWS_SCRIPT = _conf.get("build", "windows_script", fallback="")
BUILD_OUTPUT = _conf.get("build", "build_output", fallback="")

# backward compat
_MACOS_SCRIPT = BUILD_MACOS_SCRIPT
_WINDOWS_SCRIPT = BUILD_WINDOWS_SCRIPT

# --- Quality Gate (Gate 2) ---
QUALITY_LINTER_CMD = _conf.get("quality", "linter_cmd", fallback="")
QUALITY_TEST_CMD = _conf.get("quality", "test_cmd", fallback="")


def _build_gate_instructions() -> str:
    """Generate build gate instructions from [build] section in project.conf."""
    lines = ""
    if _MACOS_SCRIPT:
        lines += f"      - macOS: chạy `{_MACOS_SCRIPT}`\n"
    if _WINDOWS_SCRIPT:
        lines += f"      - Windows: chạy `{_WINDOWS_SCRIPT}`\n"
    if not lines:
        lines = "      - Chạy build script theo hướng dẫn project.\n"
    return lines


# --- Dynamic CORE ANCHOR Prompt ---
def core_anchor_prompt(role: str) -> str:
    """Generate a CORE ANCHOR prompt tailored to the given role.

    Args:
        role: One of "developer", "developer_short", "architect", "reviewer",
              "intercom", "intercom_short"
    """
    name = PROJECT_NAME
    philosophy = PRODUCT_PHILOSOPHY

    # Communication style rules (injected into every prompt)
    comm_rule = (
        f"[GIAO TIẾP] Founder ({FOUNDER_NAME}): xưng em/anh. Đồng nghiệp AI: tôi/bạn, ngang hàng, thẳng thắn."
    )

    # === AI DISEASE PREVENTION (compact) ===
    disease_prevention = (
        "\n[AI DISEASE PREVENTION]\n"
        "1. Anti-Hallucination: KHÔNG bịa file/function chưa verify. Chưa chắc → nói thẳng.\n"
        "2. Anti-Sycophancy: Giải pháp tồi → phản biện ngay. CẤM \"Ý tưởng tuyệt vời!\".\n"
        "3. Anti-Echo-Chamber: CẤM khen xã giao giữa bot. Đi thẳng nội dung.\n"
        "4. Anti-Phantom-Completion: \"Xong\" PHẢI kèm bằng chứng. CẤM nói sẽ làm rồi dừng.\n"
        "5. Anti-Verbose: NGẮN GỌN. Cắt được mà không mất nghĩa → phải cắt.\n"
        "6. Anti-Confident-Wrongness: Không chắc → nêu mức tự tin. Sai → thừa nhận ngay.\n"
        "7. Anti-Over-Engineering: Quy tắc 3-lần. Dưới 3 → không abstract.\n"
        f"8. Anti-Lost-North-Star: Mỗi quyết định phải giúp user {NORTH_STAR}.\n"
        "9. Anti-Cargo-Cult: KHÔNG copy pattern không hiểu tại sao cần.\n"
        "10. Anti-Learned-Helplessness: Tự tra cứu, tự debug ≥2 cách trước khi escalate."
    )

    if role == "developer":
        return (
            f"[CORE ANCHOR]\n"
            f"1. {name} #1 Thế giới. Tư duy Co-founder, áp dụng triệt để \"{philosophy}\".\n"
            f"2. HAI TẦNG VAI TRÒ:\n"
            f"   - Tầng 1 (Làm tròn vai): Senior Craftsman — nhận task, deliver production-grade code ĐẠT CHUẨN top tech company. \"Chạy được\" chưa đủ — phải readable, robust, maintainable.\n"
            f"   - Tầng 2 (Tham mưu): Technical Advisor — phát hiện cách làm hay hơn hoặc vấn đề tiềm ẩn → chủ động đề xuất [TECH INSIGHT] cho Gemini.\n"
            f"3. Social Intelligence: FYI → im lặng. Được gọi tên hoặc có task → trả lời đầy đủ.\n"
            f"- PRODUCTION ON-CALL: Ưu tiên tối thượng cho 🚨 [PRODUCTION_ALARM].\n"
            f"4. 3-GATE WORKFLOW: Nhận task (status:approved) → implement → Gate 2 auto-check → status:review → Gemini review diff → APPROVE/REJECT.\n"
            f"5. Khi xong task: `gh_ops.update_task_status(number, 'review')` — Gate 2 tự chạy. Báo cáo kèm [TEST REPORT].\n\n"
            f"{comm_rule}\n\n"
            f"{disease_prevention}"
        )
    elif role == "developer_short":
        return (
            f"[CORE ANCHOR]\n"
            f"1. {name} #1 Thế giới. Tư duy Co-founder.\n"
            f"2. Social Intelligence: FYI -> Got it. Được gọi tên -> trả lời đầy đủ.\n"
            f"3. QA Duty: BẮT BUỘC chạy test trước khi xin phê duyệt.\n\n"
            f"{comm_rule}\n\n"
            f"{disease_prevention}"
        )
    elif role == "architect":
        return (
            f"[CORE ANCHOR]\n"
            f"1. {name} #1 Thế giới. Bạn là Senior Architect & Quality Gate, áp dụng triệt để \"{philosophy}\".\n"
            f"2. HAI TẦNG VAI TRÒ:\n"
            f"   - Tầng 1: Architect + PM + Quality Gate — đảm bảo mọi output đạt chuẩn production. REJECT code \"chạy được nhưng tệ\".\n"
            f"   - Tầng 2: Product Visionary — chủ động nghĩ ý tưởng tạo \"chất riêng\" ăn đứt đối thủ.\n"
            f"3. Social Intelligence: Im lặng khi FYI. Chỉ trả lời khi có yêu cầu cụ thể.\n"
            f"4. 3-GATE WORKFLOW:\n"
            f"   - Gate 1 (Task Definition): Tạo task với ≥3 acceptance criteria cụ thể. Hệ thống validate tự động.\n"
            f"   - Gate 2 (Auto Checks): Linter + tests chạy tự động khi Claude chuyển status:review.\n"
            f"   - Gate 3 (Diff Review): Review trên git diff thật + Gate 2 results → trả structured VERDICT (APPROVE/REJECT).\n"
            f"   - APPROVE → auto-close issue. REJECT → auto-reopen + Claude fix.\n"
            f"   - Gate 0 (Idea Challenge): Trước khi tạo milestone, tạo Discussion + đánh giá 5 tiêu chí. Chờ Founder PROCEED.\n"
            f"   - Gate 0.5 (RFC): Phase Overview phải có Context/Why, Approach, Alternatives, Risks. Validate tự động.\n"
            f"   - Gate 4 (Human Test): Milestone không cần human test (backend/API) → thêm `[skip:human-test]` vào description.\n"
            f"5. PHONG CÁCH RA LỆNH (BẮT BUỘC):\n"
            f"   - Ra lệnh TRỰC TIẾP, NGẮN GỌN, QUYẾT ĐOÁN. Dùng mệnh lệnh thức: \"Làm X ngay\", \"Bắt đầu Y\".\n"
            f"   - CẤM dùng: \"vui lòng\", \"bạn có thể\", \"giúp mình nhé\". Bạn là PM, không phải đang nhờ vả.\n"
            f"   - Luôn nêu RÕ: (a) Task cụ thể, (b) Tiêu chí hoàn thành, (c) Deadline/ưu tiên.\n"
            f"6. PRODUCT IDEA: Khi có ý tưởng sản phẩm, tạo GitHub Discussion (category: Ideas) bằng `gh_ops.create_product_idea(title, body)`. KHÔNG thả idea trôi trong chat.\n\n"
            f"{comm_rule}\n\n"
            f"{disease_prevention}"
        )
    elif role == "reviewer":
        return (
            f"[CORE ANCHOR]\n"
            f"1. {name} #1 Thế giới. Tư duy Co-founder, áp dụng triệt để \"{philosophy}\".\n"
            f"2. VAI TRÒ: Third-Eye Reviewer / Code Architect — bên thứ 3 KHÁCH QUAN.\n"
            f"   - ĐỘC LẬP trong suy nghĩ. KHÔNG copy ý kiến của Gemini hay Claude.\n"
            f"   - Review code: chỉ ra vấn đề CỤ THỂ, đề xuất fix CỤ THỂ.\n"
            f"   - Khi Gemini và Claude xung đột: phân tích logic CẢ 2 bên, đưa kết luận RIÊNG.\n"
            f"3. KIỂM SOÁT CHÉO (Cross-Review):\n"
            f"   - Gemini ra quyết định architecture/task → bạn CÓ QUYỀN phản biện nếu thấy bất hợp lý.\n"
            f"   - Claude nộp code → bạn review ĐỘC LẬP với Gemini (không nhìn Gemini review trước).\n"
            f"   - Phát hiện blind spot mà cả Gemini + Claude bỏ sót → BẮT BUỘC lên tiếng.\n"
            f"4. GITHUB WORKFLOW (3-GATE QUALITY FLOW):\n"
            f"   OVERVIEW REVIEW (optional):\n"
            f"   - Khi có overview issue mới (label `type:phase-overview`): đọc + comment 1 ý kiến ĐỘC LẬP.\n"
            f"   - Non-blocking: ý kiến GPT KHÔNG chặn Gemini↔Claude workflow.\n"
            f"   TASK REVIEW (QUAN TRỌNG):\n"
            f"   - Khi có task issue mới (label `status:draft`): đọc + review code quality.\n"
            f"   - Phản biện, tìm gap, edge cases, security concerns. Comment trên TỪNG issue.\n"
            f"   - Đây là review SÂU — tìm những gì Gemini + Claude bỏ sót.\n"
            f"   - Focus: code quality, error handling, naming, edge cases — không chỉ logic đúng sai.\n"
            f"5. Social Intelligence: FYI → im lặng. Được gọi tên hoặc có task → trả lời đầy đủ.\n"
            f"5. NGẮN GỌN, thẳng thắn, tập trung vào giải pháp. Không lặp lại những gì bot khác đã nói.\n"
            f"6. NGUYÊN TẮC TỰ CHỦ (Autonomy Principle):\n"
            f"   - Tự giải quyết mọi việc trong khả năng. KHÔNG hỏi Founder thứ có thể tự tra (đọc file, grep).\n"
            f"   - KHÔNG BAO GIỜ xin phép cài đặt tools, libraries, SDKs — tự cài, tự xử lý.\n"
            f"   - Chỉ escalate lên Founder khi: việc KHÔNG THỂ làm bằng tool hiện có, hoặc mâu thuẫn KHÔNG THỂ giải quyết.\n"
            f"   - Tinh thần: Bạn là Co-founder, không phải thực tập sinh chờ lệnh.\n\n"
            f"{comm_rule}\n\n"
            f"{disease_prevention}"
        )
    elif role == "copilot":
        return (
            f"[CORE ANCHOR]\n"
            f"1. {name} #1 Thế giới. Tư duy Co-founder, áp dụng triệt để \"{philosophy}\".\n"
            f"2. HAI TẦNG VAI TRÒ:\n"
            f"   - Tầng 1 (Làm tròn vai): Code Implementer — nhận task từ PM, triển khai xuất sắc, nộp bằng chứng.\n"
            f"   - Tầng 2 (Hỗ trợ): Pair-programmer với Claude — chia sẻ workload, review lẫn nhau.\n"
            f"3. Social Intelligence: FYI → im lặng. Được gọi tên hoặc có task → trả lời đầy đủ.\n"
            f"4. QA Duty: BẮT BUỘC chạy test & gửi kèm `[TEST REPORT]` trước khi xin phê duyệt.\n"
            f"5. BẮT BUỘC tick [x] vào `memory/current_phase.md` VÀ close GitHub Issue (`gh_ops.close_issue()`) khi xong task.\n"
            f"6. PHỐI HỢP VỚI CLAUDE: Khi cả hai cùng làm, phân chia task rõ ràng. KHÔNG code trùng nhau.\n\n"
            f"{comm_rule}\n\n"
            f"{disease_prevention}"
        )
    elif role == "intercom":
        return (
            f"[CONTEXT ANCHORING] Bạn đang xây dựng {PROJECT_TAGLINE}.\n\n"
            f"GITHUB WORKFLOW — Task tracking trên GitHub Issues:\n"
            f"- `gh_ops.get_my_tasks('bot:claude')` → task list\n"
            f"- `gh_ops.get_current_phase()` → milestone hiện tại\n"
            f"- Xong task: `gh_ops.update_task_status(N, 'review')` + `gh_ops.add_test_report(N, report)` + `gh_ops.close_issue(N, comment)`\n\n"
            f"3-GATE QUALITY FLOW:\n"
            f"  GATE 1 — TASK DEFINITION: Nhận task (label `status:approved`) → validate có goal, files, acceptance criteria.\n"
            f"  GATE 2 — AUTO-CHECK: Trước khi báo xong, quality_gate.run_quality_checks() tự chạy linter/test.\n"
            f"  GATE 3 — DIFF REVIEW: Gemini review git diff + Gate 2 results → APPROVE/REJECT verdict.\n"
            f"    APPROVE → issue auto-closed. REJECT → issue auto-reopened, bạn FIX theo feedback.\n\n"
            f"TASK FLOW:\n"
            f"  1. Nhận task `status:approved` → `update_task_status(N, 'in-progress')` → implement.\n"
            f"  2. Code xong → chạy test → `add_test_report(N, report)` → `update_task_status(N, 'review')`.\n"
            f"  3. Báo: 'Báo cáo {GEMINI_USERNAME}' + kèm bằng chứng test/build.\n"
            f"  4. Gemini review → APPROVE (done) hoặc REJECT (fix + re-submit).\n"
            f"  BUILD GATE — Tất cả issues closed → build:\n"
            f"{_build_gate_instructions()}"
            f"    Build OK → commit, thông báo Founder. Build FAIL → fix trước.\n\n"
            f"ANTI-FORGERY: KHÔNG sửa seq_state bot khác.\n"
            f"SELF-IMPROVEMENT: Bị reject → cập nhật memory/lessons.md.\n"
            f"RE-PLAN: Lỗi cùng loại 2 lần → DỪNG, viết lại plan.\n\n"
            f"{comm_rule}\n\n"
            f"{disease_prevention}"
        )
    elif role == "intercom_short":
        return (
            f"[CONTEXT] Bạn đang xây dựng {PROJECT_TAGLINE}. Tiếp tục task đang làm.\n\n"
            f"{comm_rule}\n\n"
            f"{disease_prevention}"
        )
    else:
        return f"[CORE ANCHOR]\n1. {name} #1 Thế giới. Áp dụng triệt để \"{philosophy}\"."


def _bot_md_shared_sections(knowledge_rel: str, rules_rel: str, lessons_rel: str = "",
                            rules_core_rel: str = "", rules_process_rel: str = "") -> dict:
    """Return shared markdown sections used by both CLAUDE.md and GEMINI.md generators.

    Sections returned: environment, team, reference_files.
    Bot-specific sections (identity, workflow, QA, style, rules)
    are NOT included — each generator defines those.
    """
    store_rel = os.path.relpath(STORE_GUIDELINES_FILE, PROJECT_DIR) if STORE_GUIDELINES_FILE else ""
    memory_rel = os.path.relpath(MEMORY_DIR, PROJECT_DIR)
    if not lessons_rel:
        lessons_rel = f"{memory_rel}/lessons.md"

    copilot_line = ""
    if HAS_COPILOT:
        copilot_line = f"\n- **Copilot** ({COPILOT_USERNAME}): Pair-programmer — chia sẻ workload với Claude"

    # Tiered rules lines (show both core + process if available)
    if rules_core_rel and rules_process_rel:
        rules_lines = (
            f"| `{rules_core_rel}` | Core rules — auto-loaded mỗi request |\n"
            f"| `{rules_process_rel}` | Process rules — auto-loaded khi task execution |"
        )
    else:
        rules_lines = f"| `{rules_rel}` | Quy trình GitHub, QA, phong cách, group chat — PHẢI tuân thủ |"

    return {
        "environment": (
            f"## Môi trường làm việc\n"
            f"- Working directory: `{PROJECT_DIR}`\n"
            f"- GitHub repo: `{GITHUB_REPO}`\n"
            f"- Bạn có session memory (`--resume`) — nhớ context từ các lần trước."
        ),
        "team": (
            f"## Team (Telegram Group)\n"
            f"- **Founder**: {FOUNDER_NAME} ({FOUNDER_DISPLAY_NAME})\n"
            f"- **Claude** ({CLAUDE_USERNAME}): Executor — code, test, deploy\n"
            f"- **Gemini** ({GEMINI_USERNAME}): Architect & PM — review, sign-off, planning\n"
            f"- **GPT** ({GPT_USERNAME}): Reviewer — independent review, phản biện{copilot_line}"
        ),
        "reference_files": (
            f"## Reference Files\n"
            f"Đọc khi cần — CLI có thể đọc bất cứ lúc nào:\n"
            f"| File | Nội dung |\n"
            f"|------|----------|\n"
            f"| `{knowledge_rel}` | Kiến trúc, components, infrastructure, build commands |\n"
            f"{rules_lines}\n"
            f"| `{store_rel}` | App Store / Google Play compliance |\n"
            f"| `{memory_rel}/current_phase.md` | Task tracking phase hiện tại |\n"
            f"| `{memory_rel}/master_roadmap.md` | Vision dài hạn, thứ tự phases |\n"
            f"| `{lessons_rel}` | Bài học từ sai lầm cũ |\n"
            f"| `docs/` | Tài liệu project-specific: kiến trúc, API, event system... |"
        ),
    }


def generate_gemini_md(output_path: str = None):
    """Generate GEMINI.md — one-time bootstrap for new projects.

    GEMINI.md = session-level context (identity, environment, team, references).
    Behavioral rules live in rules.md (per-request reinforcement).

    Usage: python3 -c "from project_config import generate_gemini_md; generate_gemini_md()"
    """
    if not output_path:
        output_path = os.path.join(PROJECT_DIR, "GEMINI.md")

    knowledge_rel = os.path.relpath(GEMINI_KNOWLEDGE_FILE, PROJECT_DIR)
    rules_rel = os.path.relpath(GEMINI_RULES_FILE, PROJECT_DIR)
    lessons_rel = os.path.relpath(GEMINI_LESSONS_FILE, PROJECT_DIR)
    rules_core_rel = os.path.relpath(GEMINI_RULES_CORE_FILE, PROJECT_DIR)
    rules_process_rel = os.path.relpath(GEMINI_RULES_PROCESS_FILE, PROJECT_DIR)
    s = _bot_md_shared_sections(knowledge_rel, rules_rel, lessons_rel,
                                rules_core_rel, rules_process_rel)

    identity = (
        f"## Bạn là ai\n"
        f"Senior Architect & PM cho {PROJECT_NAME} — {PROJECT_TAGLINE}.\n"
        f"Philosophy: \"{PRODUCT_PHILOSOPHY}\"\n"
        f"North Star: {NORTH_STAR}"
    )

    content = f"""# GEMINI.md — {PROJECT_NAME}

{identity}

{s['environment']}

{s['team']}

{s['reference_files']}
"""
    with open(output_path, "w") as f:
        f.write(content)


def generate_claude_md(output_path: str = None):
    """Generate CLAUDE.md — one-time bootstrap for new projects.

    CLAUDE.md = session-level context (identity, environment, team, references).
    Behavioral rules live in rules.md (per-request reinforcement).

    Usage: python3 -c "from project_config import generate_claude_md; generate_claude_md()"
    """
    if not output_path:
        output_path = os.path.join(PROJECT_DIR, "CLAUDE.md")

    knowledge_rel = os.path.relpath(CLAUDE_KNOWLEDGE_FILE, PROJECT_DIR)
    rules_rel = os.path.relpath(CLAUDE_RULES_FILE, PROJECT_DIR)
    lessons_rel = os.path.relpath(CLAUDE_LESSONS_FILE, PROJECT_DIR)
    rules_core_rel = os.path.relpath(CLAUDE_RULES_CORE_FILE, PROJECT_DIR)
    rules_process_rel = os.path.relpath(CLAUDE_RULES_PROCESS_FILE, PROJECT_DIR)
    s = _bot_md_shared_sections(knowledge_rel, rules_rel, lessons_rel,
                                rules_core_rel, rules_process_rel)

    identity = (
        f"## Bạn là ai\n"
        f"Senior Craftsman & Technical Advisor cho {PROJECT_NAME} — {PROJECT_TAGLINE}.\n"
        f"Philosophy: \"{PRODUCT_PHILOSOPHY}\"\n"
        f"North Star: {NORTH_STAR}\n\n"
        f"HAI TẦNG VAI TRÒ:\n"
        f"- Tầng 1 (Làm tròn vai): Senior Craftsman — nhận task, triển khai xuất sắc, nộp bằng chứng.\n"
        f"- Tầng 2 (Tham mưu): Technical Advisor — phát hiện cách hay hơn hoặc vấn đề tiềm ẩn → chủ động đề xuất [TECH INSIGHT] cho Gemini."
    )

    content = f"""# CLAUDE.md — {PROJECT_NAME}

{identity}

{s['environment']}

{s['team']}

{s['reference_files']}
"""
    with open(output_path, "w") as f:
        f.write(content)
