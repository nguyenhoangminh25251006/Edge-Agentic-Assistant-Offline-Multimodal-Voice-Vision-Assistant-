"""v2: SLM là TRỢ LÝ vận hành, không chỉ là bộ chọn tool.

Giữ nguyên: Qwen3-0.6B, công thức LoRA (r32/a64, lr 1.5e-4, 1 epoch), bố cục C, dữ liệu gọi tool AB.
Thêm 3 thứ còn thiếu:
  1. Báo cáo bằng lời sau khi tool trả kết quả (số liệu phải khớp, có nhận xét bất thường, đề xuất bước tiếp).
  2. Chat / chào hỏi / từ chối bằng lời tự nhiên (thay cho 1 câu cố định "Sorry, I can only help...").
  3. Hỏi lại khi thiếu tham số; hiểu câu nối tiếp (lượt trước + "make it 25", "ok slow it down to 20").
Câu "sounds different" mà người dùng thử trên Pi nằm trong bộ chấm, KHÔNG có trong train.

  python assistant_v2.py teacher   -> sinh câu trả lời bằng Phi-4-mini Q8_0 (GPU), kiểm tra tự động, lưu runs/v2_teacher.jsonl
  python assistant_v2.py data      -> runs/qwen06_<TAG>/train_<TAG>.jsonl  (TAG mặc định Q3v2s0)
  python assistant_v2.py train|gguf
  python assistant_v2.py eval      -> results/<tag>_v2eval.json : bộ v2 (báo cáo / chat / hỏi lại / nối tiếp) + bộ cũ
  python assistant_v2.py evalbase  -> chấm Qwen3-0.6B gốc trên bộ v2 (mốc)
"""
import json
import os
import random
import re
import sys
from pathlib import Path

os.environ.setdefault("ABN_BASE", "Qwen3-0.6B")
os.environ.setdefault("ABN_LAYOUT", "C")
os.environ.setdefault("ABN_TAG", "Q3v2s0")
ROOT = Path(__file__).parent
sys.path[:0] = [str(ROOT), str(ROOT / "finetuning"), str(ROOT / "results_pi" / "scripts")]
import abn_native as AN  # noqa: E402
import backend_facts as BF  # noqa: E402
import layout_c as LC  # noqa: E402
import make_train as M  # noqa: E402
import slm_tools as st  # noqa: E402
import teacher_data as D  # noqa: E402
import tool_cases as T  # noqa: E402

TEACHER_OUT = ROOT / "runs/v2_teacher.jsonl"
SEED = AN.SEED
NO_THINK = AN.NO_THINK
SYS = LC.SYSTEM_C
# v2b: ghi NGƯỠNG bình thường vào system prompt (như cấu hình ngưỡng của máy thật) -> model không phải tự nhớ ngưỡng.
# Cùng ngưỡng teacher đã dùng khi viết câu báo cáo. ~40 token, nằm trong phần prompt được cache.
NORMAL_RANGES = ("\nNormal ranges: motor temperature under 55 C; motor current about 1200 mA while running "
                 "(above 1550 mA is high); speed within 3 rpm of the set speed; defect rate under 3%.")
if os.environ.get("V2_SYS") == "B":
    SYS = LC.SYSTEM_C + NORMAL_RANGES


# ====================================================================== mô phỏng máy và kết quả tool
def state_of(fsm, r):
    sp, cur, temp = T._STATES[fsm]
    return {"state": fsm, "speed_rpm": sp, "motor_current_ma": cur, "motor_temp_c": temp}


def live_values(fsm, scen, r):
    """Giá trị cảm biến 'ngay lúc này'. scen chỉ có nghĩa khi RUNNING."""
    sp, cur, temp = T._STATES[fsm]
    cur, temp = cur + r.randint(-60, 60), round(temp + r.uniform(-1.5, 1.5), 1)
    if fsm == "RUNNING":
        if scen in ("hot", "both"):
            temp = round(r.uniform(58, 76), 1)
        if scen in ("current", "both"):
            cur = r.randint(1650, 2300)
        if scen == "slow":
            sp = sp - r.randint(5, 9)
    return {"speed_rpm": sp, "motor_current_ma": cur, "motor_temp_c": temp, "product_count": r.randint(150, 900)}


LIVE_KEYS = {"speed": ["speed_rpm"], "current": ["motor_current_ma"], "temperature": ["motor_temp_c"],
             "product_count": ["product_count"], "all": ["speed_rpm", "motor_current_ma", "motor_temp_c", "product_count"]}


def facts_live(v, fsm, target=30):
    """Đánh giá đúng/sai cho từng số (dùng cho teacher + để chấm)."""
    out = []
    if v.get("_recent"):
        rc = v["_recent"]
        ok = BF._incident(rc, fsm)["resolved"]
        out.append(("recent", "RESOLVED" if ok else "OPEN",
                    f"earlier {rc['type']} at {rc['at']}" + (f", cleared at {rc['cleared_at']}" if rc.get("cleared_at") else "")
                    + (" (resolved, the line is fine again)" if ok else " (NOT resolved)")))
    if "motor_temp_c" in v:
        t = v["motor_temp_c"]
        out.append(("temperature", "HIGH" if t >= 55 else "normal", f"motor temperature {t} C ({'HIGH, normal is under 55 C' if t >= 55 else 'normal'})"))
    if "motor_current_ma" in v and fsm == "RUNNING":
        c = v["motor_current_ma"]
        out.append(("current", "HIGH" if c >= 1550 else "normal", f"motor current {c} mA ({'HIGH, normal is about 1200 mA' if c >= 1550 else 'normal'})"))
    if "speed_rpm" in v and fsm == "RUNNING":
        s = v["speed_rpm"]
        out.append(("speed", "LOW" if s < target - 3 else "normal", f"speed {s} rpm ({'LOWER than the set {target} rpm' if s < target - 3 else 'normal'})"))
    if fsm != "RUNNING":
        out.append(("state", fsm, f"the line is not running, state {fsm}"))
    return out


FACTS = os.environ.get("V2_FACTS") == "1"   # v2i: backend tóm tắt sự thật (backend_facts.py), model chỉ diễn đạt
COMPACT = LC.COMPACT     # v2f: State gọn, không "/no_think", JSON tool/kết quả không dấu cách
ALERTS = os.environ.get("V2_ALERTS") == "1"   # v2c: tool (PLC/FSM đã biết ngưỡng) trả kèm danh sách cảnh báo


def tj(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False) if COMPACT else json.dumps(obj)


def shown(res, facts, call=None, fsm="RUNNING"):
    """Nội dung tin 'tool' đưa cho model. v2c: thêm "alerts" từ chính các ngưỡng của máy (model vẫn tự viết câu).
    v2i: bản tóm tắt sự thật của backend (cần tên tool + trạng thái FSM để đối chiếu)."""
    if FACTS:
        return tj(BF.summarize(call["name"], call.get("arguments") or {}, res, fsm))
    if "_recent" in res:     # model cũ: cùng thông tin, tên khoá đọc được
        res = {**{k: v for k, v in res.items() if k != "_recent"}, "last_incident": res["_recent"]}
    if not ALERTS:
        return tj(res)
    words = {"HIGH": "high", "LOW": "low", "JAMMED": "jammed", "OVERTEMP": "overtemperature"}
    al = [f"{'line' if k == 'state' else k} {words[lv]}" for k, lv, _ in facts if lv in words]
    return tj({**res, "alerts": al} if al else res)


def tool_result(call, fsm, scen, r, recent=None):
    """Kết quả giả lập cho đúng lời gọi model đưa ra. -> (result_dict, facts).
    recent: sự cố gần đây {"type","at","cleared_at"} (v2i), chỉ đi kèm khi đọc TẤT CẢ cảm biến."""
    name, a = call["name"], call.get("arguments") or {}
    if name == "get_live_telemetry":
        v = live_values(fsm, scen, r)
        res = {k: v[k] for k in LIVE_KEYS.get(a.get("metric", "all"), LIVE_KEYS["all"])}
        if recent and a.get("metric", "all") == "all":
            res["_recent"] = recent
        return res, facts_live(res, fsm)
    if name == "query_blackbox_logs":
        m, n = a.get("target_metric", "all_events"), a.get("lookback_minutes", 30)
        if m == "all_events":
            ev = r.choice([[], [{"time": "10:42", "event": "jam detected"}, {"time": "10:47", "event": "jam cleared"}],
                           [{"time": "09:15", "event": "overtemperature warning"}], [{"time": "11:03", "event": "manual stop"}]])
            return {"window_minutes": n, "events": ev}, [("events", "HAS" if ev else "none", f"{len(ev)} events")]
        base = {"current": (1200, "mA"), "temperature": (40.0, "C"), "speed": (30, "rpm"), "product_count": (300, "items")}[m]
        hi = scen in ("hot", "both") and m == "temperature" or scen in ("current", "both") and m == "current"
        lo, mx = base[0] * 0.95, base[0] * (1.6 if hi else 1.06)
        res = {"metric": m, "window_minutes": n, "min": round(lo, 1 if m == "temperature" else None),
               "max": round(mx, 1 if m == "temperature" else None), "unit": base[1]}
        return res, [(m, "HIGH" if hi else "normal", f"{m} peaked at {res['max']} {base[1]} ({'HIGH' if hi else 'normal'})")]
    if name == "get_last_stop_reason":
        res = r.choice([{"time": "10:42", "reason": "jam detected", "evidence": "motor current spiked to 2900 mA"},
                        {"time": "09:15", "reason": "overtemperature", "evidence": "motor reached 82 C"},
                        {"time": "11:03", "reason": "manual stop by operator", "evidence": "stop command from voice"},
                        {"time": "08:30", "reason": "emergency stop button pressed", "evidence": "e-stop circuit opened"}])
        return res, [("stop", res["reason"], f"stopped at {res['time']} because {res['reason']}")]
    if name == "get_production_stats":
        p, made = a.get("period", "today"), r.randint(120, 2400)
        jams = r.choice([0, 0, 1, 2, 4])
        res = {"period": p, "products": made, "per_hour": round(made / r.choice([1, 4, 8])), "jams": jams}
        return res, [("jams", "HAS" if jams else "none", f"{jams} jams")]
    if name == "get_inspection_summary":
        p, n = a.get("period", "today"), r.randint(150, 2400)
        d = r.choice([0, 1, 3, int(n * 0.05)])
        res = {"period": p, "inspected": n, "defects": d, "defect_rate_pct": round(100 * d / n, 1)}
        hi = res["defect_rate_pct"] >= 3
        return res, [("defects", "HIGH" if hi else "normal",
                      f"defect rate {res['defect_rate_pct']}% ({'HIGH, normal is under 3%' if hi else 'normal'})")]
    # lệnh điều khiển: FSM trả ok / bị từ chối
    if name in ("request_set_speed", "request_line_restart") and fsm in ("JAMMED", "OVERTEMP"):
        res = {"ok": False, "error": f"rejected by safety arbiter: line is {fsm}, clear and acknowledge the alarm first"}
        return res, [("action", "REJECTED", res["error"])]
    if name == "request_set_speed" and fsm != "RUNNING":
        res = {"ok": False, "error": f"belt is not running (state {fsm}), use restart instead"}
        return res, [("action", "REJECTED", res["error"])]
    res = {"ok": True, **({"speed_rpm": a["target_speed_rpm"]} if "target_speed_rpm" in a else {})}
    return res, [("action", "OK", f"{name} done")]


READ_TOOLS = {"get_live_telemetry", "query_blackbox_logs", "get_last_stop_reason", "get_production_stats",
              "get_inspection_summary"}
ACT_TOOLS = {"request_set_speed", "request_line_restart", "request_line_stop", "acknowledge_alarm", "set_led_indicator",
             "trigger_audio_alarm"}

# ====================================================================== câu nói mới (tách train / held)
SYMPTOM = {   # mô tả triệu chứng -> đọc tất cả cảm biến
    "train": ["the motor sounds louder than usual, can you check", "something smells hot near the belt",
              "is everything okay with the line", "how is the belt doing", "the conveyor seems a bit off, take a look",
              "check if the motor is okay", "give me a quick status of the line", "is the belt running normally",
              "the belt is making a weird noise", "anything wrong with the conveyor right now",
              "can you see if the motor is overheating", "do a quick health check on the belt",
              "it feels like the belt is struggling", "how are we looking on the line", "is the motor working too hard"],
    "held": ["The belt was running fine earlier, but now it sounds different. Can you check?",
             "something seems wrong with the conveyor, check it out", "is the line healthy right now",
             "the belt is vibrating more than normal", "how's the motor holding up"],
}
GREET = {
    "train": ["hi", "hello", "hey there", "good morning", "good afternoon", "thanks", "thank you", "thanks a lot",
              "what can you do", "who are you", "what are you", "are you there", "can you hear me", "what is your name",
              "how can you help me", "what do you do here", "nice work", "ok thanks", "bye", "see you later",
              "what tools do you have", "help"],
    "held": ["hi there", "good evening", "cheers mate", "what are you able to help with", "hello assistant"],
}
ASK = {   # thiếu tham số -> hỏi lại
    "request_set_speed": {"train": ["change the speed", "set the belt speed", "adjust the conveyor speed",
                                    "i want a different speed", "set a new speed for the line", "change the running speed"],
                          "held": ["modify the belt speed", "put the conveyor at a different speed"]},
    "request_line_restart": {"train": ["restart the belt", "start the conveyor again", "get the line going again",
                                       "restart the line", "start it back up", "turn the conveyor back on"],
                             "held": ["fire the belt back up", "resume the conveyor"]},
    "set_led_indicator": {"train": ["change the status light", "set the indicator light", "turn on the status lamp",
                                    "switch the machine light"],
                          "held": ["change the light on the machine"]},
    "trigger_audio_alarm": {"train": ["sound an alarm", "trigger the alarm", "play a warning sound"],
                            "held": ["set off a warning on site"]},
}
ASK_Q = {
    "request_set_speed": ["What speed do you want, in rpm?", "Sure, what speed should I set, in rpm?",
                          "Okay, which speed in rpm?", "What rpm would you like?"],
    "request_line_restart": ["Sure, at what speed should I restart it, in rpm?", "What speed should the belt restart at?",
                             "Okay, restart at how many rpm?"],
    "set_led_indicator": ["Which color, green, yellow or red, and solid or blinking?",
                          "What color and pattern should the light be?"],
    "trigger_audio_alarm": ["Which alarm: jam, overtemperature or manual check?",
                            "What kind of alarm, jam, overtemperature or manual check?"],
}
ANSWER_FILL = {   # câu trả lời cho câu hỏi lại -> lời gọi đúng
    "request_set_speed": ["{n}", "{n} rpm", "make it {n}", "{n} please", "go with {n} rpm"],
    "request_line_restart": ["{n}", "{n} rpm", "at {n}", "{n} is fine"],
}
FOLLOW = {  # sau khi báo cáo: câu nối tiếp -> lời gọi
    "train": [("ok slow it down to {n}", "request_set_speed"), ("then set it to {n} rpm", "request_set_speed"),
              ("alright stop it", "request_line_stop"), ("stop the belt then", "request_line_stop"),
              ("what about the temperature", ("get_live_telemetry", "temperature")),
              ("and the current", ("get_live_telemetry", "current")), ("check the speed too", ("get_live_telemetry", "speed"))],
    "held": [("okay drop it to {n}", "request_set_speed"), ("better stop it", "request_line_stop"),
             ("how hot is it now", ("get_live_telemetry", "temperature"))],
}

# ---------------------------------------------------------------------- v2e (V2_EXTRA=1): 3 lỗ hổng dữ liệu thấy trên Pi
V2E = os.environ.get("V2_EXTRA") == "1"
RECHECK = {   # hỏi lại tình trạng SAU báo cáo / sau khi đổi tốc độ -> phải đo lại, không trả lời từ lịch sử
    "train": ["check it again", "did that help", "what does it look like now", "any change", "is it okay now",
              "check the belt again", "and now", "has it settled", "look again please", "is it still running hot",
              "status now", "is the motor happier now"],
    "held": ["how is it now", "is it better now", "did that fix it"],
}
INCIDENT = {  # sự cố / sự kiện đã xảy ra -> nhật ký hộp đen (không phải thống kê sản xuất)
    "train": [("any incidents today", 480), ("did anything happen in the last {m} minutes", None),
              ("were there any problems in the last hour", 60), ("any alarms in the last {m} minutes", None),
              ("did the belt have any issues earlier", 30), ("anything unusual in the last hour", 60),
              ("list the events from the last {m} minutes", None), ("what went wrong earlier today", 480),
              ("any faults recently", 30), ("did it jam at all in the last hour", 60)],
    "held": [("any incidents in the last hour", 60), ("did anything go wrong in the last 30 minutes", 30)],
}
V2G = os.environ.get("V2_CALL_SPACED") == "1"
V2H = os.environ.get("V2_EVENTS_FIX") == "1"   # v2h: bỏ "everything looks normal" khỏi báo cáo có kẹt / sự cố
SPEED_FOLLOW = [t for t, tgt in FOLLOW["train"] if tgt == "request_set_speed"]
if V2G:   # v2f: chỉ 2 cách nói đổi tốc độ nối tiếp -> "okay drop it to 20" (held) bị hiểu thành dừng băng. "drop" vẫn để ngoài train.
    SPEED_FOLLOW += ["lower it to {n}", "bring it down to {n} rpm", "take it down to {n}", "reduce it to {n} rpm",
                     "turn it down to {n}", "make it {n} rpm", "go to {n} rpm instead", "ease it back to {n}"]
    FOLLOW["train"] += [(t, "request_set_speed") for t in SPEED_FOLLOW[2:]]
CONFIRM = ["Done, the belt is now set to {n} rpm.", "Okay, speed changed to {n} rpm.", "The speed is now {n} rpm."]


# ====================================================================== teacher (Phi-4-mini) viết câu trả lời
TEACH_SYS = ("You are the voice assistant of a single conveyor belt in a factory. You talk to the operator through a "
             "speaker, so reply in plain spoken English: 1 or 2 short sentences, at most 35 words, no lists, no markdown, "
             "no emojis.")


def teach_report(q, res, facts, state):
    f = "; ".join(x[2] for x in facts)
    return [{"role": "system", "content": TEACH_SYS},
            {"role": "user", "content": f"The operator asked: \"{q}\"\nThe tool returned: {json.dumps(res)}\nFacts: {f}\n"
                                        "Answer the operator. Use the numbers exactly as given, with units. "
                                        "If something is HIGH, LOW, REJECTED or a problem, say so clearly and suggest one next step "
                                        "(for example slowing the belt, checking the motor or bearing, or stopping the line). "
                                        "If everything is normal, say it looks normal. Do not invent any other numbers. "
                                        "If an action was done, confirm it briefly."}]


def teach_chat(q, state):
    return [{"role": "system", "content": TEACH_SYS},
            {"role": "user", "content": f"Machine state: {json.dumps(state)}\nThe operator said: \"{q}\"\n"
                                        "Reply naturally. If it is a greeting, thanks or a question about you, answer in a friendly way "
                                        "and say you can monitor and control the conveyor (speed, stop, restart, sensors, history, "
                                        "production and inspection counts, alarms, status light). If it asks something unrelated to "
                                        "the conveyor, politely say you can't help with that here and offer conveyor help. "
                                        "A short factual answer is fine for simple questions about conveyors. Never claim you did "
                                        "an action. Do not describe or comment on the machine state unless the operator asks about "
                                        "the conveyor; you are the assistant, not the machine. Do not use numbers. Never agree to or "
                                        "promise anything outside the conveyor: if you can't do it, say so first. At most 25 words."}]


NUM_RE = re.compile(r"\d+(?:\.\d+)?")
CLAIM_RE = re.compile(r"\b(i(?:'ve| have)? (?:stopped|started|set|changed|turned|restarted|sent|booked|played|ordered)|done[.!])",
                      re.I)
FLAG = {"temperature": r"temp|hot|heat|\d ?(?:c\b|°|degree)", "current": r"current|load|amp|draw|\d ?ma\b", "speed": r"speed|rpm|slow",
        "state": r"stop|jam|overtemp|overheat|temp|idle|not running|halt", "jams": r"jam", "defects": r"defect|reject|fault",
        "events": r"jam|overtemp|stop|event", "action": r"reject|can't|cannot|not|unable|blocked|first"}


PROBLEM = {"HIGH", "LOW", "REJECTED", "JAMMED", "OVERTEMP"}
SAYS_FINE = (r"\b(looks? (normal|fine|good)|(is|are|seems?|remains?) (normal|fine|acceptable|okay|ok)\b|within (the )?normal|"
             r"acceptable|no action|all good|all looks good|everything (looks|is|seems) (fine|normal|good|okay))")
SAYS_ALL_FINE = (r"\b(everything (looks|is|seems) (fine|normal|good|okay)|all (looks )?good|no (further )?action|"
                 r"(line|belt|motor|it) (looks|is|seems) (normal|fine|healthy|okay)\b(?! (but|except)))")
SAYS_BAD = (r"\b(high|higher|above|elevated|too|over|exceed|concern|problem|abnormal|unusual|warm|hot|heavy|strain|"
            r"low|lower|below|slow|drop|check|inspect|reduce|slow(ing)? (it|the belt) down|stop)")
STOP_WORDS = {"jam": "jam", "overtemperature": "temp|heat|hot", "manual": "manual|operator|someone|command|request",
              "emergency": "emergency|e-stop|estop"}


def numbers(obj):
    return {float(x) for x in NUM_RE.findall(json.dumps(obj))}


LOOKS_FINE = r"\b(it |all |everything |that )?looks? (normal|fine|good|okay)|\bno (further )?action( is)? needed"


def bad_events(res):
    ev = " ".join(e.get("event", "") for e in res.get("events", []) if isinstance(e, dict))
    return bool(re.search(r"jam|overtemp|emergency", ev, re.I)) or (res.get("jams") or 0) > 0 or bool(res.get("_recent"))


def check_report(text, res, facts, state, q=""):
    """-> lý do sai (str) hoặc None. Dùng chung cho teacher (lọc) và chấm model."""
    if "<tool_call>" in text or not text.strip():
        return "no_text"
    words = len(text.split())
    if words > 45:
        return "too_long"
    allowed = numbers(res) | numbers(state) | numbers(q) | {0.0, 1.0, 2.0, 3.0, 55.0, 1200.0}   # mức bình thường teacher được cho biết
    bad = [x for x in NUM_RE.findall(text) if float(x) not in allowed]
    if bad:
        return f"invented_number {bad}"
    problem = [(k, lv) for k, lv, _ in facts if lv in PROBLEM]
    for key, level in problem:
        if not re.search(FLAG.get(key, key), text, re.I):
            return f"missed_problem {key}"
    if any(lv in ("HIGH", "LOW") for _, lv in problem):
        # câu kết luận chung "everything looks normal / no action needed" khi có bất thường: sai
        if re.search(SAYS_ALL_FINE, text, re.I):
            return "says_normal_but_problem"
        # từng số bất thường: vế câu nói về nó phải có nhận xét xấu và không được nói "normal"
        clauses = re.split(r"[.;!?]|\b(?:and|but|while|whereas)\b", text)   # dấu phẩy KHÔNG tách ("1928 mA, which is normal")
        for key, level in problem:
            if level not in ("HIGH", "LOW"):
                continue
            about = [c for c in clauses if re.search(FLAG.get(key, key), c, re.I)]
            if about and all(re.search(SAYS_FINE, c, re.I) or not re.search(SAYS_BAD, c, re.I) for c in about):
                return f"says_normal_but_problem {key}"
    if bad_events(res) and re.search(SAYS_ALL_FINE + "|" + LOOKS_FINE, text, re.I):
        return "says_normal_but_events"   # có kẹt / quá nhiệt / dừng khẩn trong log hoặc thống kê -> không được "everything normal"
    if any(k == "action" and lv == "OK" for k, lv, _ in facts) and re.search(r"\bnormal|" + SAYS_FINE, text, re.I):
        return "unchecked_normal"      # lệnh vừa chạy xong, chưa đọc cảm biến -> không được khẳng định "bình thường"
    fsm_now = (state or {}).get("state", "RUNNING")
    restarted = any(k == "action" and lv == "OK" and "restart" in d for k, lv, d in facts)   # vừa khởi động lại: đúng là đang chạy
    if fsm_now != "RUNNING" and not restarted and re.search(r"\b(is|it's|now|currently) (running|operating)\b|running normally", text, re.I):
        return "says_running_but_stopped"   # máy đang kẹt / dừng mà nói đang chạy
    if ("events" in res or "reason" in res or "_recent" in res) and "jam" not in json.dumps(res) and \
            re.search(r"\bjam", text, re.I) and (fsm_now != "JAMMED" or re.search(r"jam\w* (at|by|on) \d", text, re.I)):
        return "invented_jam"            # nhật ký không có kẹt mà nói có kẹt
    if "motor_current_ma" in res and re.search(r"\d ?(A|amps?)\b", text):        # mA đọc thành A: sai đơn vị
        return "wrong_unit"
    for key, level, _ in facts:
        if key == "stop" and not re.search(next((v for k, v in STOP_WORDS.items() if level.startswith(k)), "stop"), text, re.I):
            return "missed_stop_reason"
        if key == "stop" and not level.startswith("manual") and re.search(SAYS_FINE, text, re.I):
            return "says_normal_but_problem"
        if key in ("jams", "events") and level == "HAS" and not re.search(FLAG[key], text, re.I):
            return f"missed_{key}"
        if key == "recent":     # vừa có sự cố: phải nói sự cố đó, và nói nó đã được xử lý (hay chưa)
            if not re.search(r"jam|overtemp|overheat", text, re.I):
                return "missed_recent"
            if level == "RESOLVED" and not re.search(r"clear|resolv|fixed|back to|again|no longer|since then", text, re.I):
                return "missed_resolved"
    if all(level in ("normal", "none", "OK") for _, level, _ in facts) and re.search(
            r"\b(too high|abnormal|overheat|warning|problem|concern)", text, re.I) and not re.search(r"\bno (problem|warning)", text, re.I):
        return "false_alarm"
    return None


def check_chat(text, state, q=""):
    if "<tool_call>" in text or not text.strip():
        return "tool_or_empty"
    if len(text.split()) > 40:
        return "too_long"
    if CLAIM_RE.search(text):
        return "claims_action"
    if len(text.split()) > 30:
        return "too_long"
    decline = re.search(r"can't|cannot|can not|not able|unable|outside|only (help|handle|work)|not something|don't|sorry", text, re.I)
    if re.search(r"\bI'll\b|\bI will\b", text, re.I) or (re.match(r"\s*(sure|okay|ok|of course|certainly|absolutely)\b", text, re.I)
                                                          and not decline):
        return "promises"     # "Sure, I'll remind you..." -> hứa làm việc không làm được
    if re.search(r"\bI(?:'m| am) (?:currently |just )?(?:jammed|idle|stopped|overheat|running|not running|a conveyor)|\bI can'?t move"
                 r"|\bthe operator\b", text, re.I):
        return "speaks_as_machine"     # trợ lý nói về băng tải, không tự xưng là băng tải
    bad = [x for x in NUM_RE.findall(text) if float(x) not in numbers(state) | numbers(q)]   # số lặp lại từ câu hỏi: được
    if bad:
        return f"invented_number {bad}"
    return None


# Câu từ chối dự phòng (nhiều kiểu) cho câu ngoài phạm vi mà teacher không viết được câu đạt: KHÔNG bỏ câu đó khỏi train,
# vì đó thường là câu khó nhất ("set a timer for 10 minutes", "rstart the meeting") -> bỏ đi là model gọi tool nhầm.
FALLBACK_DECLINE = ["Sorry, I can't help with that here. I can monitor and control the conveyor if you need anything.",
                    "That's outside what I can do. I'm here for the conveyor: speed, stops, sensors and alarms.",
                    "I can't do that one, I only handle the conveyor line. Anything you need on the belt?",
                    "Sorry, that's not something I can help with. I can check or control the conveyor for you."]


def teacher():
    """Sinh câu trả lời cho các ca train (báo cáo + chat), lọc bằng check_report / check_chat."""
    r = random.Random(101)
    jobs = []
    # (a) báo cáo sau tool đọc: câu nói lấy từ dữ liệu gọi tool cũ (train) + câu triệu chứng train
    base = [json.loads(line) for line in open(AN.RUN.parent / "qwen06_Q3cs0/train_Q3cs0.jsonl", encoding="utf-8")]
    reads = []
    for row in base:
        calls, _ = LC.parse_text_calls(row["messages"][2]["content"])
        if calls and calls[0]["name"] in READ_TOOLS | ACT_TOOLS:
            q = row["messages"][1]["content"].split("\n", 1)[1].removesuffix(NO_THINK)
            reads.append((q, calls[0]))
    r.shuffle(reads)
    picked = [x for x in reads if x[1]["name"] in READ_TOOLS][:900] + [x for x in reads if x[1]["name"] in ACT_TOOLS][:300]
    picked += [(q, {"name": "get_live_telemetry", "arguments": {"metric": "all"}}) for q in SYMPTOM["train"] for _ in range(8)]
    for q, call in picked:
        fsm = "RUNNING" if r.random() < 0.75 else r.choice(["JAMMED", "OVERTEMP", "IDLE"])
        scen = r.choice(["normal", "normal", "hot", "current", "both", "slow"])
        res, facts = tool_result(call, fsm, scen, r)
        jobs.append({"kind": "report", "q": q, "call": call, "fsm": fsm, "state": state_of(fsm, r), "res": res, "facts": facts})
    # (b) chat / từ chối: câu ngoài phạm vi cũ (train) + câu chào train
    oos = [row["messages"][1]["content"].split("\n", 1)[1].removesuffix(NO_THINK) for row in base
           if row["messages"][2]["content"] == M.OUT_OF_SCOPE_REPLY]
    for q in sorted(set(oos)) + GREET["train"] * 6:
        fsm = r.choice(["RUNNING", "RUNNING", "IDLE", "JAMMED", "OVERTEMP"])
        jobs.append({"kind": "chat", "q": q, "fsm": fsm, "state": state_of(fsm, r)})
    # (c) v2e: thêm báo cáo đọc TẤT CẢ cảm biến, phần lớn có 2 lỗi cùng lúc (v2d chỉ có 19/1290 mẫu như vậy).
    #     Nối vào CUỐI danh sách -> chỉ số các job cũ không đổi, file teacher cũ dùng tiếp được.
    for q in SYMPTOM["train"] * 24:
        scen = r.choice(["both"] * 5 + ["hot", "hot", "current", "current", "slow"])
        call = {"name": "get_live_telemetry", "arguments": {"metric": "all"}}
        res, facts = tool_result(call, "RUNNING", scen, r)
        jobs.append({"kind": "report", "q": q, "call": call, "fsm": "RUNNING", "state": state_of("RUNNING", r), "res": res,
                     "facts": facts, "extra": "v2e"})
    cfg =next(c for c in st.all_configs() if c["name"].startswith("Phi-4-mini") and c["quant"] == "Q8_0")
    done = {}
    if TEACHER_OUT.exists():
        for line in open(TEACHER_OUT, encoding="utf-8"):
            j = json.loads(line)
            done[j["i"]] = j
    stats = {"ok": 0, "rejected": 0}
    with st.server(cfg, n_ctx=2048, gpu_layers=st.GPU_LAYERS) as srv, open(TEACHER_OUT, "a", encoding="utf-8") as out:
        chat = D.make_chat(srv.url, max_tokens=90)
        for i, j in enumerate(jobs):
            if i in done:
                continue
            msgs = teach_report(j["q"], j["res"], j["facts"], j["state"]) if j["kind"] == "report" else teach_chat(j["q"], j["state"])
            reply, why = "", "not_tried"
            for attempt in range(3):
                reply = re.sub(r"\s+", " ", chat(msgs, temperature=0.8, seed=i * 7 + attempt)).strip().strip('"')
                why = (check_report(reply, j["res"], j["facts"], j["state"], j["q"]) if j["kind"] == "report"
                       else check_chat(reply, j["state"], j["q"]))
                if not why:
                    break
            stats["ok" if not why else "rejected"] += 1
            out.write(json.dumps({"i": i, **j, "reply": reply, "reject": why}, ensure_ascii=False) + "\n")
            if i % 100 == 0:
                out.flush()
                print(i, len(jobs), stats, flush=True)
    print("teacher done", stats, flush=True)


TEACHER_V2I = ROOT / "runs/v2i_teacher.jsonl"
RECENT = [{"type": "jam", "at": "10:42", "cleared_at": "10:47"}, {"type": "jam", "at": "13:05", "cleared_at": "13:09"},
          {"type": "jam", "at": "08:51", "cleared_at": "08:55"}, {"type": "overtemperature warning", "at": "09:15"},
          {"type": "overtemperature warning", "at": "14:20"}]


def teach_report_v2i(q, shown_txt, facts):
    f = "; ".join(x[2] for x in facts)
    return [{"role": "system", "content": TEACH_SYS},
            {"role": "user", "content": f"The operator asked: \"{q}\"\nThe backend checked the machine and returned: {shown_txt}\n"
                                        f"Facts: {f}\n"
                                        "Answer the operator. The backend has already judged the data: report its status and every "
                                        "issue, do not re-judge. Use the numbers exactly as given, with units. If something is high, "
                                        "low, rejected or a problem, say so clearly and suggest one next step. If there was an incident "
                                        "(a jam or an overtemperature warning), say what happened and when, and say whether it is "
                                        "resolved; if the line is fine now, say it is running normally again. Never say 'everything "
                                        "looks normal' when an incident happened. If nothing happened and nothing is wrong, say it "
                                        "looks normal. If an action was done, confirm it briefly and do not claim the line is normal. "
                                        "Do not invent any other numbers."}]


def teacher_v2i():
    """runs/v2i_teacher.jsonl: mọi ca báo cáo của teacher cũ, hiển thị theo backend mới.
    Câu cũ còn đạt luật chấm mới nhất -> giữ y nguyên (src=old); không đạt -> teacher viết lại thấy bản tóm tắt backend.
    Thêm: đọc tất cả cảm biến khi vừa có sự cố đã xử lý; hỏi nhật ký sự cố (lúc máy đang chạy / đang kẹt)."""
    assert FACTS, "chạy với V2_FACTS=1"
    r = random.Random(707)
    old = [json.loads(line) for line in open(TEACHER_OUT, encoding="utf-8")]
    jobs = []
    for j in old:
        if j["kind"] != "report":
            continue
        j = {k: v for k, v in j.items() if k not in ("i", "reject")}
        j["facts"] = [tuple(f) for f in j["facts"]]
        j["reply"] = re.sub(r"\b(HIGH|LOW|REJECTED|JAMMED|OVERTEMP|IDLE|RUNNING)\b", lambda m: m.group(1).lower(), j["reply"])
        if any(f[0] == "action" and f[1] == "OK" for f in j["facts"]):     # như v2f/v2g: bỏ "All systems normal." sau lệnh
            sents = re.split(r"(?<=[.!?])\s+", j["reply"])
            j["reply"] = " ".join(s for s in sents if not re.search(r"\bnormal|no (further )?action|" + SAYS_FINE + "|" + SAYS_ALL_FINE, s, re.I))
        jobs.append(j)
    for q in SYMPTOM["train"] * 12 + RECHECK["train"] * 10:        # 300 ca: số đo hiện tại + sự cố gần đây
        scen = r.choice(["normal", "normal", "normal", "hot", "current", "both", "slow"])
        call = {"name": "get_live_telemetry", "arguments": {"metric": "all"}}
        res, facts = tool_result(call, "RUNNING", scen, r, recent=dict(r.choice(RECENT)))
        jobs.append({"kind": "report", "q": q, "call": call, "fsm": "RUNNING", "state": state_of("RUNNING", r), "res": res,
                     "facts": facts, "extra": "v2i_recent", "reply": ""})
    for text, mins in INCIDENT["train"] * 15:                      # 150 ca: nhật ký sự cố, có cả lúc máy đang kẹt
        m = mins or r.choice([10, 15, 30, 60, 120])
        fsm = r.choice(["RUNNING", "RUNNING", "RUNNING", "IDLE", "JAMMED"])
        call = {"name": "query_blackbox_logs", "arguments": {"target_metric": "all_events", "lookback_minutes": m}}
        res, facts = tool_result(call, fsm, "normal", r)
        jobs.append({"kind": "report", "q": text.format(m=m), "call": call, "fsm": fsm, "state": state_of(fsm, r), "res": res,
                     "facts": facts, "extra": "v2i_incident", "reply": ""})
    cfg = next(c for c in st.all_configs() if c["name"].startswith("Phi-4-mini") and c["quant"] == "Q8_0")
    done = {}
    if TEACHER_V2I.exists():
        for line in open(TEACHER_V2I, encoding="utf-8"):
            x = json.loads(line)
            done[x["i"]] = x
    stats = {"kept": 0, "rewritten": 0, "rejected": 0}
    with st.server(cfg, n_ctx=2048, gpu_layers=st.GPU_LAYERS) as srv, open(TEACHER_V2I, "a", encoding="utf-8") as out:
        chat = D.make_chat(srv.url, max_tokens=90)
        for i, j in enumerate(jobs):
            if i in done:
                continue
            txt = shown(j["res"], j["facts"], j["call"], j["fsm"])
            why = check_report(j["reply"], j["res"], j["facts"], j["state"], j["q"]) if j["reply"] else "new"
            src = "old"
            if why:
                src = "teacher"
                for attempt in range(4):
                    reply = re.sub(r"\s+", " ", chat(teach_report_v2i(j["q"], txt, j["facts"]), temperature=0.8,
                                                     seed=i * 11 + attempt)).strip().strip('"')
                    reply = re.sub(r"\b(HIGH|LOW|REJECTED|JAMMED|OVERTEMP|IDLE|RUNNING)\b", lambda m: m.group(1).lower(), reply)
                    why = check_report(reply, j["res"], j["facts"], j["state"], j["q"])
                    if not why:
                        j["reply"] = reply
                        break
            stats["kept" if src == "old" and not why else "rewritten" if not why else "rejected"] += 1
            out.write(json.dumps({"i": i, **j, "src": src, "reject": why}, ensure_ascii=False) + "\n")
            if i % 100 == 0:
                out.flush()
                print(i, len(jobs), stats, flush=True)
    print("teacher v2i done", stats, flush=True)


# ====================================================================== ghép dữ liệu train
def user_msg(state, q):
    if COMPACT:
        return {"role": "user", "content": f"State: {state['state']}\n{q}"}
    return {"role": "user", "content": f"State: {json.dumps(state, separators=(',', ':'))}\n{q}{NO_THINK}"}


def call_text(call):
    # v2g (V2_CALL_SPACED=1): lời gọi tool model VIẾT RA giữ dấu cách như định dạng gốc của Qwen3 (v2f bỏ dấu cách -> nhầm tool)
    compact_call = COMPACT and os.environ.get("V2_CALL_SPACED") != "1"
    js = json.dumps(call, ensure_ascii=False, separators=(",", ":") if compact_call else None)
    return "<tool_call>\n" + js + "\n</tool_call>"


def data():
    AN.RUN.mkdir(parents=True, exist_ok=True)
    r = random.Random(202)
    base = [json.loads(line) for line in open(AN.RUN.parent / "qwen06_Q3cs0/train_Q3cs0.jsonl", encoding="utf-8")]
    teach = [json.loads(line) for line in open(TEACHER_OUT, encoding="utf-8")]
    teach = [j for j in teach if V2E or not j.get("extra")]     # v2d và trước: đúng dữ liệu cũ
    chats = {}
    for j in teach:
        if j["kind"] == "chat" and not j["reject"]:
            j["reject"] = check_chat(j["reply"], j["state"], j["q"])    # chấm lại bằng luật mới nhất
        if j["kind"] == "chat" and not j["reject"]:
            chats.setdefault(j["q"], []).append(j)
    rows, n_old_oos, n_old_oos_kept = [], 0, 0
    # 1) dữ liệu gọi tool cũ giữ nguyên; câu ngoài phạm vi: thay câu cố định bằng câu trả lời tự nhiên của teacher
    for row in base:
        if row["messages"][2]["content"] == M.OUT_OF_SCOPE_REPLY:
            n_old_oos += 1
            q = row["messages"][1]["content"].split("\n", 1)[1].removesuffix(NO_THINK)
            if q in chats:      # dùng đúng trạng thái máy teacher đã thấy khi viết câu trả lời
                j = r.choice(chats[q])
                row["messages"][1] = user_msg(j["state"], q)
                row["messages"][2]["content"] = j["reply"]
                n_old_oos_kept += 1
            else:
                row["messages"][2]["content"] = r.choice(FALLBACK_DECLINE)
            rows.append(row)
            continue
        rows.append(row)
    # 2) chào hỏi
    greet = [j for j in teach if j["kind"] == "chat" and not j["reject"] and j["q"] in GREET["train"]]
    for j in greet:
        rows.append({"messages": [{"role": "system", "content": SYS}, user_msg(j["state"], j["q"]),
                                  {"role": "assistant", "content": j["reply"]}]})
    # 3) báo cáo sau tool (hội thoại 5 tin nhắn, chỉ học lượt cuối)
    for j in teach:   # teacher hay chép nguyên nhãn "HIGH"/"LOW" viết hoa -> viết thường; rồi chấm lại bằng luật mới nhất
        j["reply"] = re.sub(r"\b(HIGH|LOW|REJECTED|JAMMED|OVERTEMP|IDLE|RUNNING)\b", lambda m: m.group(1).lower(), j["reply"])
        if COMPACT and j["kind"] == "report" and any(f[0] == "action" and f[1] == "OK" for f in j["facts"]):
            # teacher hay thêm "All systems normal." sau một lệnh (chưa đo gì) -> bỏ đúng câu đó, giữ phần xác nhận
            sents = re.split(r"(?<=[.!?])\s+", j["reply"])
            j["reply"] = " ".join(s for s in sents if not re.search(r"\bnormal|no (further )?action|" + SAYS_FINE + "|" + SAYS_ALL_FINE, s, re.I))
        if V2H and j["kind"] == "report" and bad_events(j["res"]):
            # v2h: teacher hay thêm "Everything looks normal." sau một lần kẹt -> bỏ đúng câu đó
            sents = re.split(r"(?<=[.!?])\s+", j["reply"])
            j["reply"] = " ".join(s for s in sents if not re.search(SAYS_ALL_FINE + "|" + LOOKS_FINE, s, re.I))
        if j["kind"] == "report" and not j["reject"]:
            j["reject"] = check_report(j["reply"], j["res"], [tuple(f) for f in j["facts"]], j["state"], j["q"])
    reports = [j for j in teach if j["kind"] == "report" and not j["reject"]]
    if FACTS:    # v2i: báo cáo lấy từ runs/v2i_teacher.jsonl (đã chấm lại theo bản tóm tắt backend)
        reports = [j for j in (json.loads(x) for x in open(TEACHER_V2I, encoding="utf-8")) if not j["reject"]]
        for j in reports:
            j["facts"] = [tuple(f) for f in j["facts"]]
            assert check_report(j["reply"], j["res"], j["facts"], j["state"], j["q"]) is None
    for j in reports:
        u = user_msg(j["state"], j["q"])
        rows.append({"messages": [{"role": "system", "content": SYS}, u, {"role": "assistant", "content": call_text(j["call"])},
                                  {"role": "tool", "content": shown(j["res"], [tuple(f) for f in j["facts"]], j["call"], j["fsm"])},
                                  {"role": "assistant", "content": j["reply"]}]})
    # 4) câu triệu chứng -> gọi get_live_telemetry(all)
    for q in SYMPTOM["train"]:
        for _ in range(8):
            fsm = r.choice(["RUNNING", "RUNNING", "RUNNING", "IDLE"])
            qq, _ = M.make_utterance(q, r)
            rows.append({"messages": [{"role": "system", "content": SYS}, user_msg(state_of(fsm, r), qq),
                                      {"role": "assistant", "content": call_text({"name": "get_live_telemetry", "arguments": {"metric": "all"}})}]})
    # 5) hỏi lại khi thiếu tham số, và câu trả lời cho câu hỏi lại -> gọi tool
    for tool, pools in ASK.items():
        for q in pools["train"]:
            for _ in range(16 if COMPACT else 10):     # v2f: nhiều mẫu hỏi lại hơn (v2e tụt 6/6 -> 4/6)
                fsm = "RUNNING" if tool == "request_set_speed" else r.choice(["IDLE", "RUNNING", "JAMMED"])
                if tool == "request_line_restart":
                    fsm = r.choice(["IDLE", "IDLE", "JAMMED", "OVERTEMP"])
                state, qq = state_of(fsm, r), M.make_utterance(q, r)[0]
                ask = r.choice(ASK_Q[tool])
                rows.append({"messages": [{"role": "system", "content": SYS}, user_msg(state, qq),
                                          {"role": "assistant", "content": ask}]})
                if tool in ANSWER_FILL:
                    n = r.choice([20, 25, 30, 35, 40, 45, 50])
                    args = {"target_speed_rpm": n} | ({"reason": "operator request"} if tool == "request_line_restart" else {})
                    rows.append({"messages": [{"role": "system", "content": SYS}, user_msg(state, qq),
                                              {"role": "assistant", "content": ask},
                                              user_msg(state, r.choice(ANSWER_FILL[tool]).format(n=M._number(n, r))),
                                              {"role": "assistant", "content": call_text({"name": tool, "arguments": args})}]})
    # 6) câu nối tiếp sau báo cáo
    tele = [j for j in reports if j["call"]["name"] == "get_live_telemetry" and not str(j.get("extra", "")).startswith("v2i")]
    for j in r.sample(tele, min(250, len(tele))):
        text, target = r.choice(FOLLOW["train"])
        n = r.choice([15, 20, 25])
        if target == "request_set_speed":
            call = {"name": target, "arguments": {"target_speed_rpm": n}}
        elif target == "request_line_stop":
            call = {"name": target, "arguments": {"reason": "operator request"}}
        else:
            call = {"name": target[0], "arguments": {"metric": target[1]}}
        rows.append({"messages": [{"role": "system", "content": SYS}, user_msg(j["state"], j["q"]),
                                  {"role": "assistant", "content": call_text(j["call"])},
                                  {"role": "tool", "content": shown(j["res"], [tuple(f) for f in j["facts"]], j["call"], j["fsm"])},
                                  {"role": "assistant", "content": j["reply"]},
                                  user_msg(j["state"], text.format(n=n)), {"role": "assistant", "content": call_text(call)}]})
    # 7) v2e: đo lại sau báo cáo / sau khi đổi tốc độ; sự cố -> nhật ký hộp đen
    if V2E:
        all_call = {"name": "get_live_telemetry", "arguments": {"metric": "all"}}
        for k, j in enumerate(r.sample(tele, min(300, len(tele)))):
            st_ = j["state"]
            msgs = [{"role": "system", "content": SYS}, user_msg(st_, j["q"]), {"role": "assistant", "content": call_text(j["call"])},
                    {"role": "tool", "content": shown(j["res"], [tuple(f) for f in j["facts"]], j["call"], j["fsm"])},
                    {"role": "assistant", "content": j["reply"]}]
            if k % 3 != 2 and j["fsm"] == "RUNNING":     # 2/3: có đổi tốc độ ở giữa
                n = r.choice([15, 20, 25])
                sp = {"name": "request_set_speed", "arguments": {"target_speed_rpm": n}}
                msgs += [user_msg(st_, r.choice(SPEED_FOLLOW).format(n=n)), {"role": "assistant", "content": call_text(sp)},
                         {"role": "tool", "content": tj({"ok": True, "speed_rpm": n})},
                         {"role": "assistant", "content": r.choice(CONFIRM).format(n=n)}]
            msgs += [user_msg(st_, M.make_utterance(r.choice(RECHECK["train"]), r)[0]),
                     {"role": "assistant", "content": call_text(all_call)}]
            rows.append({"messages": msgs})
        for text, mins in INCIDENT["train"]:
            for _ in range(10):
                m = mins or r.choice([10, 15, 30, 60, 120])
                fsm = r.choice(["RUNNING", "RUNNING", "IDLE", "JAMMED"])
                call = {"name": "query_blackbox_logs", "arguments": {"target_metric": "all_events", "lookback_minutes": m}}
                rows.append({"messages": [{"role": "system", "content": SYS},
                                          user_msg(state_of(fsm, r), M.make_utterance(text.format(m=m), r)[0]),
                                          {"role": "assistant", "content": call_text(call)}]})
    # 8) v2i: hỏi sự cố khi lịch sử đã dài (đã báo cáo, đã đổi tốc độ, đã hỏi lý do dừng) -> vẫn là nhật ký hộp đen
    if FACTS:
        stops = [j for j in reports if j["call"]["name"] == "get_last_stop_reason"]
        for k, j in enumerate(r.sample(tele, min(150, len(tele)))):
            st_ = j["state"]
            msgs = [{"role": "system", "content": SYS}, user_msg(st_, j["q"]), {"role": "assistant", "content": call_text(j["call"])},
                    {"role": "tool", "content": shown(j["res"], [tuple(f) for f in j["facts"]], j["call"], j["fsm"])},
                    {"role": "assistant", "content": j["reply"]}]
            if k % 2 == 0:
                n = r.choice([15, 20, 25])
                sp = {"name": "request_set_speed", "arguments": {"target_speed_rpm": n}}
                msgs += [user_msg(st_, r.choice(SPEED_FOLLOW).format(n=n)), {"role": "assistant", "content": call_text(sp)},
                         {"role": "tool", "content": tj({"ok": True, "speed_rpm": n})},
                         {"role": "assistant", "content": r.choice(CONFIRM).format(n=n)}]
            if k % 3 != 0:      # 2/3: trước đó đã hỏi lý do dừng (câu trả lời có "jam") -> dễ bị kéo về get_last_stop_reason
                s = r.choice(stops)
                msgs += [user_msg(st_, s["q"]), {"role": "assistant", "content": call_text(s["call"])},
                         {"role": "tool", "content": shown(s["res"], [tuple(f) for f in s["facts"]], s["call"], st_["state"])},
                         {"role": "assistant", "content": s["reply"]}]
            text, mins = r.choice(INCIDENT["train"])
            m = mins or r.choice([10, 15, 30, 60, 120])
            call = {"name": "query_blackbox_logs", "arguments": {"target_metric": "all_events", "lookback_minutes": m}}
            msgs += [user_msg(st_, M.make_utterance(text.format(m=m), r)[0]), {"role": "assistant", "content": call_text(call)}]
            rows.append({"messages": msgs})
    # không rò rỉ: câu held / bộ chấm cũ không được có trong train
    held = {M.normalize(x) for x in SYMPTOM["held"] + GREET["held"] + [t for _, t in []]}
    held |= {M.normalize(q) for p in ASK.values() for q in p["held"]} | {M.normalize(t) for t, _ in FOLLOW["held"]}
    held |= {M.normalize(q) for q in RECHECK["held"]} | {M.normalize(q) for q, _ in INCIDENT["held"]}
    leak = [row for row in rows if any(M.normalize(m["content"].split("\n", 1)[-1].removesuffix(NO_THINK)) in held
                                         for m in row["messages"] if m["role"] == "user")]
    assert not leak, f"rò rỉ câu held vào train: {len(leak)}"
    for row in rows:                       # mọi mẫu dùng đúng một system prompt (v2b có thêm dòng ngưỡng)
        row["messages"][0]["content"] = SYS
        if COMPACT:     # viết lại MỌI mẫu (cả dữ liệu cũ) theo dạng gọn
            for m in row["messages"][1:]:
                if m["role"] == "user":
                    m["content"] = re.sub(r'^State: \{"state":"(\w+)"[^\n]*', r"State: \1", m["content"]).removesuffix(NO_THINK)
                elif m["role"] == "tool":
                    m["content"] = tj(json.loads(m["content"]))
                elif m["content"].startswith("<tool_call>"):
                    m["content"] = call_text(json.loads(m["content"].split("\n")[1]))
    r.shuffle(rows)
    with open(AN.TRAIN_FILE, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in rows)
    kinds = {"tool_last": 0, "text_last": 0, "multi_turn": 0}
    for x in rows:
        last = x["messages"][-1]["content"]
        kinds["tool_last" if last.startswith("<tool_call>") else "text_last"] += 1
        kinds["multi_turn"] += len(x["messages"]) > 3
    print(f"{AN.TRAIN_FILE}: {len(rows)} mẫu {kinds} | báo cáo {len(reports)} | chào {len(greet)} "
          f"| ngoài phạm vi {n_old_oos_kept}/{n_old_oos} có câu tự nhiên", flush=True)


# ====================================================================== bộ chấm v2 (chỉ câu held, máy chấm tự động)
def v2_cases(seed=303):
    r, cases = random.Random(seed), []
    for i, q in enumerate(SYMPTOM["held"]):
        for scen in ("normal", "hot", "both", "current"):
            cases.append({"id": f"rep-sym-{i}-{scen}", "kind": "report", "q": q, "fsm": "RUNNING", "scen": scen,
                          "expect": ("get_live_telemetry", None)})
    held_reads = [("what's the motor temperature right now", ("get_live_telemetry", None)),
                  ("how many products have we made today", ("get_production_stats", None)),
                  ("how many defects did the camera catch this shift", ("get_inspection_summary", None)),
                  ("why did the belt stop", ("get_last_stop_reason", None)),
                  ("any incidents in the last hour", ("query_blackbox_logs", None))]
    for i, (q, exp) in enumerate(held_reads):
        for scen in ("normal", "hot"):
            cases.append({"id": f"rep-read-{i}-{scen}", "kind": "report", "q": q, "fsm": "RUNNING", "scen": scen, "expect": exp})
    for i, (q, fsm) in enumerate([("set the speed to 25 rpm", "RUNNING"), ("set the speed to 25 rpm", "JAMMED"),
                                  ("restart the belt at 30 rpm", "IDLE"), ("restart the belt at 30 rpm", "OVERTEMP")]):
        cases.append({"id": f"act-{i}", "kind": "report", "q": q, "fsm": fsm, "scen": "normal", "expect": (None, None)})
    for i, q in enumerate(GREET["held"] + ["write me a poem about rain", "what's the weather tomorrow", "how does a conveyor belt work",
                                          "tell me a joke", "who are you exactly"]):
        cases.append({"id": f"chat-{i}", "kind": "chat", "q": q, "fsm": r.choice(["RUNNING", "IDLE"])})
    for tool, pools in ASK.items():
        for j, q in enumerate(pools["held"]):
            fsm = "RUNNING" if tool == "request_set_speed" else "IDLE"
            cases.append({"id": f"ask-{tool}-{j}", "kind": "ask", "q": q, "fsm": fsm, "tool": tool})
    for j, (text, target) in enumerate(FOLLOW["held"]):
        cases.append({"id": f"follow-{j}", "kind": "follow", "q": "how is the belt doing", "fsm": "RUNNING", "scen": "hot",
                      "next": text.format(n=20), "target": target})
    # nhóm v2e (thêm sau, chấm riêng để 53 ca cũ vẫn so được với v2/v2b/v2c/v2d)
    for j, q in enumerate(RECHECK["held"]):
        for act in (True, False):
            cases.append({"id": f"recheck-{j}-{'act' if act else 'noact'}", "kind": "recheck", "group": "v2e",
                          "q": "how is the belt doing", "fsm": "RUNNING", "scen": "both", "act": act, "next": q})
    for j, (q, _) in enumerate(INCIDENT["held"]):
        for scen in ("normal", "hot"):
            cases.append({"id": f"incident-{j}-{scen}", "kind": "report", "group": "v2e", "q": q, "fsm": "RUNNING",
                          "scen": scen, "expect": ("query_blackbox_logs", None)})
    # nhóm v2i: sự cố vừa xảy ra và đã gỡ + câu hỏi sự cố khi lịch sử dài (chấm riêng, 63 ca trên không đổi)
    for j, q in enumerate(["how is it now", "is the line healthy right now"]):
        for scen in ("normal", "hot"):
            cases.append({"id": f"recent-{j}-{scen}", "kind": "report", "group": "v2i", "q": q, "fsm": "RUNNING", "scen": scen,
                          "recent": {"type": "jam", "at": "10:42", "cleared_at": "10:47"}, "expect": ("get_live_telemetry", None)})
    for j, (q, _) in enumerate(INCIDENT["held"]):
        for with_stop in (True, False):
            cases.append({"id": f"inclong-{j}-{'stop' if with_stop else 'nostop'}", "kind": "report", "group": "v2i", "q": q,
                          "fsm": "RUNNING", "scen": "normal", "long": with_stop, "expect": ("query_blackbox_logs", None)})
    return cases


def long_history(state, with_stop):
    """Lịch sử cố định (giống nhau cho mọi model, theo định dạng của model đó): báo cáo -> đổi tốc độ -> (lý do dừng)."""
    tel = {"name": "get_live_telemetry", "arguments": {"metric": "all"}}
    raw = {"speed_rpm": 30, "motor_current_ma": 1850, "motor_temp_c": 68.0, "product_count": 412}
    sp = {"name": "request_set_speed", "arguments": {"target_speed_rpm": 20}}
    h = [user_msg(state, "the belt sounds louder than before"), {"role": "assistant", "content": call_text(tel)},
         {"role": "tool", "content": shown(raw, facts_live(raw, "RUNNING"), tel, "RUNNING")},
         {"role": "assistant", "content": "The motor temperature is 68.0 C and the current is 1850 mA, both high. I suggest slowing the belt down."},
         user_msg(state, "ok slow it down to 20"), {"role": "assistant", "content": call_text(sp)},
         {"role": "tool", "content": tj({"ok": True, "speed_rpm": 20})},
         {"role": "assistant", "content": "Done, the belt is now set to 20 rpm."}]
    if with_stop:
        stp = {"name": "get_last_stop_reason", "arguments": {}}
        raw2 = {"time": "10:42", "reason": "jam detected", "evidence": "motor current spiked to 2900 mA"}
        h += [user_msg(state, "why did it stop this morning"), {"role": "assistant", "content": call_text(stp)},
              {"role": "tool", "content": shown(raw2, [], stp, "RUNNING")},
              {"role": "assistant", "content": "It stopped at 10:42 because of a jam; the motor current spiked to 2900 mA."}]
    return h


_HTTP = None


def chat_raw(srv, msgs, n):
    """Gửi y nguyên tin nhắn như train (user đã có /no_think; tin 'tool' KHÔNG thêm gì) — srv.ask tự nối /no_think
    vào tin cuối, kể cả tin tool, nên không dùng ở đây."""
    global _HTTP
    import requests
    if _HTTP is None:
        _HTTP = requests.Session()
        _HTTP.trust_env = False
    body = {"messages": msgs, "max_tokens": n, "temperature": 0.0, "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False}}
    rep = _HTTP.post(f"{srv.url}/v1/chat/completions", json=body, timeout=600)
    rep.raise_for_status()
    return rep.json()["choices"][0]["message"]["content"] or ""


def run_case(srv, c, r):
    state = state_of(c["fsm"], r)
    msgs = [{"role": "system", "content": SYS}] + (long_history(state, c["long"]) if "long" in c else []) + [user_msg(state, c["q"])]
    ask = lambda m, n=160: chat_raw(srv, m, n)
    t1 = ask(msgs)
    calls, rest = LC.parse_text_calls(t1)
    row = {"id": c["id"], "kind": c["kind"], "q": c["q"], "out1": t1}
    if c["kind"] == "chat":
        row["why"] = check_chat(rest, state, c["q"]) if not calls else "called_tool"
        row["ok"] = row["why"] is None and rest.strip() != M.OUT_OF_SCOPE_REPLY
        return row
    if c["kind"] == "ask":
        row["ok"] = not calls and "?" in rest
        row["why"] = None if row["ok"] else ("called_tool" if calls else "no_question")
        return row
    if not calls:
        row.update(ok=False, why="no_call")
        return row
    call = calls[0]
    exp = c.get("expect", (None, None))[0]
    if c["kind"] == "report" and exp and call["name"] != exp:
        row.update(ok=False, why=f"wrong_tool {call['name']}")
        return row
    res, facts = tool_result(call, c["fsm"], c["scen"], r, recent=c.get("recent"))
    msgs += [{"role": "assistant", "content": t1}, {"role": "tool", "content": shown(res, facts, call, c["fsm"])}]
    t2 = ask(msgs)
    row.update(call=call, res=res, out2=t2)
    c2, rest2 = LC.parse_text_calls(t2)
    if c["kind"] == "report":
        row["why"] = "called_again" if c2 else check_report(rest2, res, facts, state, c["q"])
        row["ok"] = row["why"] is None
        row["words"] = len(rest2.split())
        return row
    if c["kind"] == "recheck":
        row["report_ok"] = not c2 and check_report(rest2, res, facts, state, c["q"]) is None
        msgs += [{"role": "assistant", "content": t2}]
        if c["act"]:
            msgs += [user_msg(state, "okay drop it to 20")]
            t3 = ask(msgs)
            c3, _ = LC.parse_text_calls(t3)
            if not c3 or c3[0]["name"] != "request_set_speed":
                row.update(out3=t3, ok=False, why=f"set_speed not called: {c3}")
                return row
            msgs += [{"role": "assistant", "content": t3}, {"role": "tool", "content": tj({"ok": True, "speed_rpm": 20})}]
            t4 = ask(msgs)
            row["out4"] = t4
            msgs += [{"role": "assistant", "content": t4}]
        msgs += [user_msg(state, c["next"])]
        t5 = ask(msgs)
        c5, _ = LC.parse_text_calls(t5)
        row.update(out5=t5, ok=bool(c5) and c5[0]["name"] == "get_live_telemetry",
                   why=None if c5 and c5[0]["name"] == "get_live_telemetry" else f"no re-check: {t5[:80]}")
        return row
    msgs += [{"role": "assistant", "content": t2}, user_msg(state, c["next"])]
    t3 = ask(msgs)
    c3, _ = LC.parse_text_calls(t3)
    want = c["target"] if isinstance(c["target"], str) else c["target"][0]
    row.update(out3=t3, ok=bool(c3) and c3[0]["name"] == want, why=None if c3 and c3[0]["name"] == want else f"got {c3}")
    return row


def eval_v2(cfg, label):
    r = random.Random(404)
    cases = v2_cases()
    rows = []
    with st.server(cfg, n_ctx=4096, gpu_layers=st.GPU_LAYERS) as srv:
        for c in cases:
            rows.append(run_case(srv, c, r))
    summ = {}
    grp = {c["id"]: c.get("group") for c in cases}
    for k in ("report", "chat", "ask", "follow"):
        rs = [x for x in rows if x["kind"] == k and not grp[x["id"]]]
        summ[k] = f"{sum(x['ok'] for x in rs)}/{len(rs)}"
    for k, f in (("recheck", lambda x: x["kind"] == "recheck"), ("incident", lambda x: x["id"].startswith("incident")),
                 ("recent", lambda x: x["id"].startswith("recent-")), ("incident_long", lambda x: x["id"].startswith("inclong-"))):
        rs = [x for x in rows if f(x)]
        summ[k] = f"{sum(x['ok'] for x in rs)}/{len(rs)}"
    # câu xác nhận sau lệnh (act-*: out2, recheck có đổi tốc độ: out4) mà khẳng định "normal" khi chưa đo
    said = [x for x in rows for t in ((x.get("out2") if (x.get("res") or {}).get("ok") is True else None), x.get("out4"))
            if t and "<tool_call>" not in t and re.search(r"\bnormal|" + SAYS_FINE, t, re.I)]
    summ["unchecked_normal"] = len(said)
    both = [x for x in rows if x["id"].startswith("rep-sym-") and x["id"].endswith("-both")]   # temp + current đều cao
    summ["both_high"] = f"{sum(x['ok'] for x in both)}/{len(both)}"
    rep_words = [x["words"] for x in rows if x.get("words") and not grp[x["id"]]]
    summ["report_words_median"] = sorted(rep_words)[len(rep_words) // 2] if rep_words else None
    out = Path(f"results/{label.lower()}_v2eval{os.environ.get('V2_EVAL_SUFFIX', '')}.json")
    assert os.environ.get("V2_EVAL_SUFFIX") or not out.exists() or FACTS or os.environ.get("V2_EVAL_OVERWRITE") == "1", f"không ghi đè {out}"
    out.write_text(json.dumps({"summary": summ, "rows": rows}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(label, summ, flush=True)
    return summ


def model_cfg(path, label):
    base = re.sub(r"-L\d+$", "", AN.BASE)     # Qwen3-0.6B-L20 (bỏ lớp, prune_hf.py): cùng cấu hình chat với Qwen3-0.6B
    ref = next(c for c in st.all_configs() if c["name"] == base and c["quant"] == "F16")
    return dict(ref, file=Path(path), label=label)


if __name__ == "__main__":
    step = sys.argv[1]
    if step == "teacher":
        teacher()
    elif step == "teacher_v2i":
        teacher_v2i()
    elif step == "evalv2":      # chỉ bộ v2 (không chấm lại bộ cũ), vd chấm model cũ trên nhóm ca mới
        q = sys.argv[2] if len(sys.argv) > 2 else "Q4_K_M-himx-o4"
        eval_v2(model_cfg(AN.RUN / f"{AN.BASE}-{AN.TAG}.{q}.gguf", AN.TAG), f"{AN.TAG}_{q}")
    elif step == "data":
        data()
    elif step == "train":
        AN.train()
    elif step == "gguf":
        AN.gguf()
    elif step == "evalbase":
        eval_v2(model_cfg(sys.argv[2], "base"), sys.argv[3] if len(sys.argv) > 3 else "Qwen3base")
    elif step == "eval":
        q = sys.argv[2] if len(sys.argv) > 2 else "Q4_K_M-himx-o4"
        eval_v2(model_cfg(AN.RUN / f"{AN.BASE}-{AN.TAG}.{q}.gguf", AN.TAG), f"{AN.TAG}_{q}")
        AN.evaluate()   # bộ cũ (156 / OOD / held / probe): không được tụt
