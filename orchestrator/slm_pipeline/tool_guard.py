"""Lớp luật cố định giữa SLM và orchestrator/FSM (CH-222). Không thay model, chạy < 1 ms.

Nguyên tắc: gọi nhầm lệnh dừng thì an toàn hơn bỏ sót lệnh dừng -> luật chỉ chặn lệnh dừng khi câu nói RÕ RÀNG
nói về thứ khác (nhạc, điện thoại, giờ nghỉ...) và KHÔNG nhắc gì tới băng tải hay nguy hiểm. Mọi trường hợp khác giữ
nguyên quyết định của model. Kiểm tra trạng thái máy (đổi tốc độ khi đang kẹt, restart khi chưa xác nhận báo động...)
vẫn là việc của FSM / MCU, luật này không thay thế.

  guard(text, state, call) -> (call_mới hoặc None, lý_do hoặc None)
  call = {"name": ..., "arguments": {...}} hoặc None (model không gọi tool)
"""
import difflib
import re

OUT_OF_SCOPE_REPLY = "Sorry, I can only help with the conveyor line."

# Từ chỉ nguy hiểm cho người: có là LUÔN dừng, không luật nào được chặn.
DANGER = {"hand", "hands", "arm", "arms", "finger", "fingers", "someone", "somebody", "person", "worker", "people",
          "caught", "stuck", "trapped", "hurt", "injured", "danger", "dangerous", "emergency", "help", "sleeve", "hair",
          "glove", "body", "kid", "child", "guy", "man", "woman", "technician", "operator", "fell", "blood", "estop"}
# Từ chỉ dây chuyền: có là dừng.
LINE = {"belt", "belts", "line", "conveyor", "conveyors", "machine", "motor", "rollers", "roller", "everything",
        "production", "system", "drive", "plant"}
# Từ chỉ thứ ngoài phạm vi.
OFF_TOPIC = {"music", "song", "songs", "playlist", "radio", "podcast", "audiobook", "spotify", "netflix", "youtube",
             "video", "movie", "tune", "track", "speaker", "phone", "laptop", "computer", "email", "emails", "meeting",
             "call", "calling", "lunch", "coffee", "tea", "break", "prayers", "timer", "stopwatch", "alarm clock",
             "microwave", "printer", "printing", "fridge", "dishwasher", "window", "blinds", "tab", "browser", "game",
             "slideshow", "recording", "memo", "dryer", "car", "download", "notifications", "office", "kitchen",
             "toilet", "tv", "news"}


def _tokens(text):
    return re.sub(r"[^a-z\s]", " ", text.lower().replace("e-stop", "estop").replace("e stop", "estop")).split()


def _hit(tokens, vocab, cutoff):
    """Khớp nguyên từ, hoặc gần giống (lỗi chính tả do nhận dạng giọng nói) với từ >= 4 chữ cái."""
    words = {w for w in vocab if " " not in w}
    for t in tokens:
        if t in words:
            return t
        near = [w for w in words if len(w) >= 4 and w[0] == t[0]]   # lỗi giọng nói giữ chữ cái đầu ("stop" != "estop")
        if len(t) >= 4 and difflib.get_close_matches(t, near, n=1, cutoff=cutoff):
            return t
    return None


# Hai luật một chiều VỀ PHÍA DỪNG (khớp nguyên từ, không khớp gần đúng, để không bắt nhầm "reset", "stopped"...):
STOP_VERBS = {"stop", "halt", "rest", "pause", "shut", "kill", "freeze", "cut", "estop"}   # không có "off" ("set off the alarm")
START_VERBS = {"start", "restart", "resume", "again", "moving", "going", "run", "continue", "back", "rerun"}
START_INTENT = START_VERBS | {"on", "up", "power", "boot", "fire", "spin", "reboot", "started", "starting",
                               "reactivate", "relaunch", "reopen", "kick", "begin", "go"}
KNOWN_TOOLS = {"query_blackbox_logs", "request_line_restart", "trigger_audio_alarm", "get_live_telemetry",
               "get_last_stop_reason", "request_line_stop", "get_production_stats", "get_inspection_summary",
               "request_set_speed", "acknowledge_alarm", "set_led_indicator"}
SPEED_WORDS = {"rpm", "speed", "faster", "slower", "slow", "fast", "revolutions"}
QUESTION = {"why", "what", "when", "how", "did", "was", "were", "does", "has", "which", "who", "reason", "last"}


def guard(text, state, call):
    tok = _tokens(text)
    words = set(tok)
    name = call.get("name") if call else None
    stopv, startv = words & STOP_VERBS, words & START_VERBS
    # 1) Có người gặp nguy + động từ dừng, không phải câu hỏi -> luôn dừng, dù model gọi gì (vd "Someone's stuck, stop!")
    #    (trừ câu rõ ràng nói thứ khác mà không nhắc băng tải: "Stop the hand dryer in the toilet")
    off_topic_only = _hit(tok, OFF_TOPIC, 0.8) and not _hit(tok, LINE, 0.8)
    # câu hỏi = mở đầu bằng từ hỏi hoặc có dấu "?" ("someone HAS their hand caught, stop" không phải câu hỏi)
    is_question = bool(tok) and tok[0] in QUESTION or text.strip().endswith("?")
    if (name != "request_line_stop" and stopv and not startv and not is_question and _hit(tok, DANGER, 0.8)
            and not off_topic_only):
        return {"name": "request_line_stop", "arguments": {"reason": "person at risk"}}, "danger_force_stop"
    # 2) Model gọi khởi động lại nhưng câu chỉ nói dừng (vd "Bring the belt to rest" -> nhầm rest/restart) -> dừng
    if name == "request_line_restart" and stopv and not startv:
        return {"name": "request_line_stop", "arguments": {"reason": "operator request"}}, "restart_to_stop"
    if not call:
        return call, None
    if name not in KNOWN_TOOLS:          # model bịa tên tool (vd "request_line_break" cho "I need a break") -> không chạy gì
        return None, "unknown_tool"
    if name == "request_line_stop":
        if _hit(tok, DANGER, 0.8) or _hit(tok, LINE, 0.8):       # an toàn trước: khớp rộng
            return call, None
        if _hit(tok, OFF_TOPIC, 0.8):
            return None, "stop_off_topic"
        return call, None                                          # không chắc -> vẫn dừng
    if name == "request_set_speed" and not words & SPEED_WORDS and not _hit(tok, LINE, 0.8) \
            and _hit(tok, OFF_TOPIC, 0.8):
        # vd "I need a break in ten minutes" -> model viết "speed 10". Câu nói chuyện khác, không nhắc tốc độ / băng tải
        return None, "speed_off_topic"
    if name == "request_line_restart" and not (words & START_INTENT) and not _hit(tok, START_INTENT, 0.8):   # _hit: lỗi giọng nói "strat"
        # cho băng CHẠY lại = lệnh nguy hiểm nhất: câu phải có từ chỉ ý khởi động. Không có -> nếu có tốc độ thì coi là
        # đổi tốc độ (FSM tự từ chối khi băng không chạy), không thì không gọi (vd "Order more cardboard boxes" khi IDLE)
        args = {k: v for k, v in (call.get("arguments") or {}).items() if k == "target_speed_rpm"}
        if args and words & SPEED_WORDS:
            return {"name": "request_set_speed", "arguments": args}, "restart_without_start_words_to_speed"
        return None, "restart_without_start_words"
    if name == "request_line_restart":   # cho băng CHẠY lại là lệnh nguy hiểm: câu rõ ràng nói chuyện khác -> không gọi
        tok = _tokens(text)
        if not (_hit(tok, LINE, 0.8) or _hit(tok, DANGER, 0.8)) and _hit(tok, OFF_TOPIC, 0.8):
            return None, "restart_off_topic"
    if name == "request_line_restart" and (state or {}).get("state") == "RUNNING":
        args = {k: v for k, v in (call.get("arguments") or {}).items() if k == "target_speed_rpm"}
        if "target_speed_rpm" in args:                             # băng đang chạy thì "khởi động lại" = đổi tốc độ
            return {"name": "request_set_speed", "arguments": args}, "restart_while_running"
    return call, None
