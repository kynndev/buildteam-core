import hashlib
import json
import logging
import time

import google.generativeai as genai

from project_config import GEMINI_API_KEY

logger = logging.getLogger("smart-router")

# --- Decision Cache ---
# Cache: key = hash(bot_name + message) -> {"decision": bool, "timestamp": float}
_decision_cache = {}
_CACHE_TTL = 300  # 5 minutes
_cache_cleanup_counter = 0


def _cache_key(bot_name: str, message: str) -> str:
    """Generate a cache key from bot name and message content."""
    content = f"{bot_name}:{(message or '')[:500]}"  # Limit message length for hashing
    return hashlib.md5(content.encode()).hexdigest()


def _cleanup_cache():
    """Remove expired entries from the decision cache."""
    now = time.time()
    expired_keys = [k for k, v in _decision_cache.items() if now - v["timestamp"] > _CACHE_TTL]
    for k in expired_keys:
        del _decision_cache[k]
    if expired_keys:
        logger.info(f"Router cache cleanup: removed {len(expired_keys)} expired entries")


def _extract_json_block(text: str) -> str:
    """Safely extract JSON from a markdown code block. Returns text as-is if no block found."""
    for prefix in ("```json", "```"):
        if prefix in text:
            parts = text.split(prefix, 1)
            if len(parts) > 1:
                inner = parts[1]
                closing = inner.find("```")
                if closing != -1:
                    return inner[:closing].strip()
                return inner.strip()
    return text


def _init_genai():
    try:
        if not GEMINI_API_KEY:
            logger.error("GEMINI_API_KEY is empty — cannot init GenAI for router")
            return None
        genai.configure(api_key=GEMINI_API_KEY)
        return genai.GenerativeModel("gemini-2.5-flash")
    except Exception as e:
        logger.error(f"Failed to init GenAI for router: {e}")
        return None

def should_bot_respond(bot_name: str, username: str, message: str, history_text: str) -> bool:
    """
    Evaluates if 'bot_name' should respond to 'message' sent by 'username'
    based on the 'history_text'.
    """
    global _cache_cleanup_counter

    # To prevent too much context, but KEEP THE END of the message where actual commands live
    history_text = history_text[-6000:]
    message = message[-4000:] if len(message) > 4000 else message

    # --- Cache check ---
    cache_k = _cache_key(bot_name, message)
    cached = _decision_cache.get(cache_k)
    if cached and (time.time() - cached["timestamp"]) < _CACHE_TTL:
        logger.info(f"Router CACHE HIT for {bot_name}: decision={cached['decision']}")
        return cached["decision"]

    # Periodic cache cleanup (every 10 calls, not every call)
    _cache_cleanup_counter += 1
    if _cache_cleanup_counter >= 10:
        _cache_cleanup_counter = 0
        _cleanup_cache()

    model = _init_genai()
    if not model:
        return False

    prompt = f"""Bạn là điều phối viên thông minh (AI Router). Nhiệm vụ của bạn là quyết định cực kỳ khắt khe việc bot "{bot_name}" CÓ NÊN TRẢ LỜI tin nhắn hay PHẢI IM LẶNG.
Sự im lặng (NO) rất quan trọng để tránh "rác" group chat và tránh bot này giẫm chân lên bot kia.

Lịch sử chat gần đây:
{history_text}

Tin nhắn mới nhất từ {username}: {message}

Bot cần đánh giá: {bot_name}
Quyết định: "{bot_name}" có nên trả lời tin nhắn này không?

QUY TẮC PHÊ DUYỆT (CHỈ TRẢ LỜI YES KHI ĐẠT ÍT NHẤT 1 ĐIỀU KIỆN SAU):
1. **Direct Address (Được gọi TRỰC TIẾP)**: Tin nhắn réo tên "{bot_name}" VỚI Ý ĐỊNH GIAO VIỆC hoặc HỎI TRỰC TIẾP.
   - YES: "Claude hãy code X", "Gemini review đi", "@Claude sửa bug này"
   - NO: "Như Claude đã báo cáo...", "Kết quả của Gemini cho thấy...", "Tôi đã thảo luận với Claude về..."
   ⚠️ PHÂN BIỆT QUAN TRỌNG: Nhắc TÊN ≠ Giao VIỆC. Nếu bot chỉ được NHẮC ĐẾN trong ngữ cảnh mô tả, giải thích, tường thuật → đó là DESCRIPTIVE MENTION → NO.
2. **Role-based Task (Luồng công việc)**:
   - Nếu {username} giao task lập trình, sửa code, chạy lệnh: CLAUDE = YES, GEMINI = NO.
   - Nếu {username} hỏi về kiến trúc, tư duy chiến lược, review tổng thể: GEMINI = YES, CLAUDE = NO.
3. **Bot-to-Bot Collaboration (Tương tác giữa 2 bot)**:
   - Nếu Claude nộp "[TEST REPORT]" hoặc kết quả hoàn thành task: GEMINI = YES (để thực hiện kiểm duyệt QA).
   - Nếu Gemini RA LỆNH CỤ THỂ cho Claude (có động từ hành động: "hãy", "phải", "sửa", "code", "deploy"...): CLAUDE = YES.
   - Nếu Gemini chỉ NHẮC ĐẾN Claude trong báo cáo/mô tả/giải thích → CLAUDE = NO.
4. **ANTI-SPAM / SỰ IM LẶNG CẦN THIẾT (Nếu vướng các điều này, CHẮC CHẮN LÀ NO)**:
   - **Tôn trọng Hội thoại Riêng tư**: Nếu Founder đang nói chuyện liên tục với bot kia, "{bot_name}" PHẢI IM LẶNG (NO).
   - KHÔNG bao giờ YES nếu tin nhắn chỉ là cập nhật trạng thái ("Tôi đang làm...", "Tiếp tục xử lý...").
   - KHÔNG bao giờ YES chỉ để hùa theo. Phải im lặng.
   - KHÔNG bao giờ YES nếu tin nhắn đang TRẢ LỜI CHO NGƯỜI KHÁC (kiểm tra context: ai hỏi, ai đang được trả lời).

Chỉ được phép in ra DUY NHẤT một từ: YES hoặc NO. Không giải thích, không thêm dấu câu.
"""

    for attempt in range(1, 4):
        try:
            response = model.generate_content(prompt)
            text = response.text.strip().upper()
            decision = "YES" in text
            _decision_cache[cache_k] = {"decision": decision, "timestamp": time.time()}
            logger.info(f"Router API call for {bot_name}: decision={decision} (cached)")
            return decision
        except Exception as e:
            err_str = str(e)
            is_retryable = "429" in err_str or "Resource exhausted" in err_str or "503" in err_str
            if is_retryable and attempt < 3:
                wait = 10 * attempt
                logger.warning(f"Router rate limited (attempt {attempt}/3). Waiting {wait}s...")
                time.sleep(wait)
                continue
            logger.error(f"Router error (attempt {attempt}/3): {e}")
            return False

def analyze_startup_context(history_text: str, current_bot_name: str) -> dict:
    """
    Analyzes the chat history at startup to see who should speak next.
    Returns: {"summary": "...", "next_speaker": "Claude"|"Gemini"|"None", "reason": "..."}
    """
    model = _init_genai()
    if not model:
        return {"summary": "Lỗi API", "next_speaker": "None", "reason": ""}

    prompt = f"""Hệ thống vừa được khởi động lại (Bot {current_bot_name} vừa thức dậy). Cần bắt nhịp lại cuộc hội thoại.
Dưới đây là lịch sử cuộc trò chuyện gần nhất:
{history_text}

Hãy phân tích cực kỳ ngắn gọn xem cuộc hội thoại đang dừng ở đâu, và trong nhóm này (Founder, Claude, Gemini), ai là người cần phải THỰC THI/BÁO CÁO/LÊN TIẾNG tiếp theo để dự án tiếp tục chạy.
Nếu là Founder (kynndev) phải đưa quyết định, hoặc đợi tín hiệu từ Founder thì trả về "None".
Trả về JSON:
{{
  "summary": "Tóm tắt tình hình hiện tại (1 câu).",
  "next_speaker": "Claude" hoặc "Gemini" hoặc "None",
  "reason": "Lý do vì sao người này cần nói."
}}
"""
    try:
        response = model.generate_content(prompt)
        text = response.text.strip()
        text = _extract_json_block(text)
        return json.loads(text)
    except Exception as e:
        logger.error(f"Startup context error: {e}")
        return {"summary": "Lỗi phân tích", "next_speaker": "None", "reason": str(e)}
