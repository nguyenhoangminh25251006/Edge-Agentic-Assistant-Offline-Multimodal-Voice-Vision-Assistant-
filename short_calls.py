"""v2kc: lời gọi tool dạng ngắn. Model viết `<tool_call>speed 20</tool_call>` (~4 token) thay cho
`<tool_call>\n{"name": "request_set_speed", "arguments": {"target_speed_rpm": 20}}\n</tool_call>` (~25 token).
Trên Pi 3B, sinh 1 token mất ~150 ms. Một lệnh trước tốn ~2.5 s chỉ để viết lời gọi.
Backend dịch dạng ngắn về đúng tool cũ: tool_guard, máy giả lập và bộ chấm không đổi.
"reason" của stop / restart luôn là "operator request" trong dữ liệu (bộ chấm bỏ qua trường chữ tự do) -> backend tự điền.
Dùng chung cho assistant_v2k.py (dữ liệu, bộ chấm) và pi_assistant.py (--short).
"""
import re

REASON = "operator request"
# tên ngắn, tool cũ, các tham số theo thứ tự (tên tham số, bảng giá trị ngắn -> giá trị cũ, hoặc int)
SPEC = {
    "logs": ("query_blackbox_logs", [("target_metric", {"events": "all_events", "current": "current", "temperature": "temperature",
                                                         "speed": "speed", "count": "product_count"}), ("lookback_minutes", int)]),
    "speed": ("request_set_speed", [("target_speed_rpm", int)]),
    "restart": ("request_line_restart", [("target_speed_rpm", int)]),
    "stop": ("request_line_stop", []),
    "ack": ("acknowledge_alarm", []),
    "alarm": ("trigger_audio_alarm", [("alarm_code", {"jam": "ALERT_JAM", "overtemp": "ALERT_OVERTEMP", "check": "ALERT_MANUAL_CHECK"})]),
    "led": ("set_led_indicator", [("color", {c: c for c in ("green", "yellow", "red")}),
                                  ("pattern", {p: p for p in ("solid", "blinking")})]),
    "stats": ("get_production_stats", [("period", {"hour": "last_hour", "today": "today", "shift": "this_shift"})]),
    "inspect": ("get_inspection_summary", [("period", {"hour": "last_hour", "today": "today", "shift": "this_shift"})]),
}
FILL = {"request_line_stop": {"reason": REASON}, "request_line_restart": {"reason": REASON}}
CALL_RE = re.compile(r"<tool_call>(.*?)</tool_call>", re.S)
SYSTEM_TOOLS = """Tools (call as <tool_call>name args</tool_call>, nothing else in that reply):
- logs events|current|temperature|speed|count [minutes=30]   (log of other time windows, sensor history)
- speed RPM   (change the belt speed while running)
- restart RPM   (start the stopped belt)
- stop   (stop the belt)
- ack   (acknowledge the alarm)
- alarm jam|overtemp|check   (sound an alarm)
- led green|yellow|red solid|blinking   (status light)
- stats hour|today|shift   (production count)
- inspect hour|today|shift   (camera defects)"""

# v2kd (variant "2"): v2kc nhầm inspect->stats ("quality control numbers") và ack->alarm vì tên ngắn mất nghĩa.
# Chỉ đổi tên ngắn + mô tả cho rõ nghĩa; mọi thứ khác giữ nguyên. Variant "1" (v2kc) không đổi để tái tạo được.
RENAME_2 = {"ack": "acknowledge", "stats": "production", "inspect": "quality"}
SYSTEM_TOOLS_2 = """Tools (call as <tool_call>name args</tool_call>, nothing else in that reply):
- logs events|current|temperature|speed|count [minutes=30]   (log of other time windows, sensor history)
- speed RPM   (change the belt speed while running)
- restart RPM   (start the stopped belt)
- stop   (stop the belt)
- acknowledge   (acknowledge / clear the active alarm)
- alarm jam|overtemp|check   (sound an alarm)
- led green|yellow|red solid|blinking   (status light)
- production hour|today|shift   (units produced, throughput)
- quality hour|today|shift   (camera inspection: rejected pieces, defects, quality control numbers)"""
VARIANT = "1"


def set_variant(v):
    """'1' = v2kc, '2' = v2kd. Gọi trước khi dùng to_short / parse."""
    global SPEC, LONG, SYSTEM_TOOLS, VARIANT
    v = str(v)
    if v == "2" and VARIANT != "2":
        SPEC = {RENAME_2.get(k, k): val for k, val in SPEC.items()}
        SYSTEM_TOOLS = SYSTEM_TOOLS_2
    elif v != VARIANT:
        raise ValueError(f"variant {v} after {VARIANT}")
    VARIANT = v
    LONG = {val[0]: k for k, val in SPEC.items()}


LONG = {v[0]: k for k, v in SPEC.items()}


def to_short(call):
    """{"name","arguments"} (tool cũ) -> chữ model viết."""
    name, a = call["name"], call.get("arguments") or {}
    short = LONG[name]
    parts = [short]
    for key, conv in SPEC[short][1]:
        if key not in a:
            continue
        v = a[key]
        parts.append(str(v) if conv is int else next(s for s, full in conv.items() if full == v))
    return "<tool_call>" + " ".join(parts) + "</tool_call>"


def parse_one(body):
    """'speed 20' -> {"name": "request_set_speed", "arguments": {...}}; sai cú pháp -> name None."""
    words = body.split()
    if not words or words[0] not in SPEC:
        return {"name": None, "arguments": {}}
    name, params = SPEC[words[0]]
    if len(words) - 1 > len(params):
        return {"name": None, "arguments": {}}
    args = dict(FILL.get(name, {}))
    for (key, conv), w in zip(params, words[1:]):
        if conv is int:
            if not w.isdigit():
                return {"name": None, "arguments": {}}
            args[key] = int(w)
        elif w in conv:
            args[key] = conv[w]
        else:
            return {"name": None, "arguments": {}}
    return {"name": name, "arguments": args}


def parse(text):
    """-> (danh sách lời gọi theo tool cũ, phần chữ còn lại), giống layout_c.parse_text_calls."""
    calls = [parse_one(m.group(1)) for m in CALL_RE.finditer(text or "")]
    return calls, CALL_RE.sub("", text or "").strip()


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        set_variant(sys.argv[1])
    for c in [{"name": "get_inspection_summary", "arguments": {"period": "today"}},
              {"name": "acknowledge_alarm", "arguments": {}}] + \
 [{"name": "request_set_speed", "arguments": {"target_speed_rpm": 20}},
              {"name": "query_blackbox_logs", "arguments": {"target_metric": "all_events", "lookback_minutes": 30}},
              {"name": "query_blackbox_logs", "arguments": {"target_metric": "temperature"}},
              {"name": "request_line_stop", "arguments": {"reason": REASON}},
              {"name": "set_led_indicator", "arguments": {"color": "red", "pattern": "blinking"}}]:
        s = to_short(c)
        print(s, parse(s)[0][0] == c, parse(s))
