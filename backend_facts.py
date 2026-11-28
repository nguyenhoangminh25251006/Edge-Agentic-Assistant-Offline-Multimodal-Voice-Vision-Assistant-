"""Backend xác định sự thật, LLM diễn đạt sự thật (v2i, V2_FACTS=1).

Dữ liệu thô của máy (cảm biến, nhật ký, FSM) -> bản tóm tắt NGỮ NGHĨA mà model đọc:
  - backend so với ngưỡng: "status" (normal / attention / stopped / idle) và "issues" (danh sách vấn đề)
  - backend đối chiếu lịch sử với trạng thái hiện tại: sự cố đã xử lý hay chưa ("cleared_at", "resolved", "line_now")
  - chỉ giữ số liệu liên quan; khoá ngắn
Model KHÔNG phải tự suy luận ngưỡng hay tự ghép "kẹt lúc 10:42" với "đã gỡ lúc 10:47"; nó vẫn tự chọn tool và tự nói.
Backend KHÔNG viết câu trả lời: chỉ trả sự thật có cấu trúc.

Dùng chung cho dữ liệu train / bộ chấm (assistant_v2.py) và chương trình trên Pi (pi_assistant.py).
"""
TEMP_MAX_C = 55          # cùng ngưỡng với system prompt (NORMAL_RANGES) và bộ chấm
CURRENT_HIGH_MA = 1550
SPEED_TOL_RPM = 3
DEFECT_MAX_PCT = 3

_LIVE = {"speed_rpm": "speed_rpm", "motor_current_ma": "current_ma", "motor_temp_c": "temp_c", "product_count": "products"}


def _incident(raw_recent, fsm):
    """Sự cố gần nhất (dict thô {"type","at","cleared_at"?}) -> sự thật: còn hay đã xử lý."""
    inc = {"type": raw_recent["type"], "at": raw_recent["at"]}
    if raw_recent.get("cleared_at"):
        inc["cleared_at"] = raw_recent["cleared_at"]
    now_bad = (raw_recent["type"] == "jam" and fsm == "JAMMED") or (raw_recent["type"].startswith("overtemp") and fsm == "OVERTEMP")
    inc["resolved"] = not now_bad
    return inc


def telemetry(raw, fsm, set_rpm=30):
    issues = []
    t, c, s = raw.get("motor_temp_c"), raw.get("motor_current_ma"), raw.get("speed_rpm")
    if t is not None and t >= TEMP_MAX_C:
        issues.append("temperature high")
    if fsm == "RUNNING" and c is not None and c >= CURRENT_HIGH_MA:
        issues.append("current high")
    if fsm == "RUNNING" and s is not None and s < set_rpm - SPEED_TOL_RPM:
        issues.append("speed low")
    if fsm == "JAMMED":
        issues.append("line jammed")
    if fsm == "OVERTEMP":
        issues.append("line overtemperature")
    status = ("attention" if issues else "normal") if fsm == "RUNNING" else ("idle" if fsm == "IDLE" and not issues else "stopped")
    out = {"status": status}
    if issues:
        out["issues"] = issues
    out.update({_LIVE[k]: v for k, v in raw.items() if k in _LIVE})
    if raw.get("_recent"):
        out["last_incident"] = _incident(raw["_recent"], fsm)
    return out


def events(raw, fsm, count=False):
    """Nhật ký thô [{"time","event"}] -> danh sách sự cố đã ghép cặp phát hiện / xử lý + kết luận.
    count (v2k): backend đếm luôn số sự cố (kẹt / quá nhiệt), model không phải tự đếm."""
    out_ev, open_ = [], 0
    evs = raw.get("events", [])
    for i, e in enumerate(evs):
        name = e["event"]
        if name.endswith("cleared"):
            continue
        if name == "jam detected":
            cl = next((x["time"] for x in evs[i + 1:] if x["event"] == "jam cleared"), None)
            inc = {"type": "jam", "at": e["time"], **({"cleared_at": cl} if cl else {}),
                   "resolved": cl is not None or fsm != "JAMMED"}
        elif "overtemperature" in name:
            inc = {"type": "overtemperature warning", "at": e["time"], "resolved": fsm != "OVERTEMP"}
        else:
            inc = {"type": name, "at": e["time"]}        # dừng tay: sự kiện, không phải sự cố
        open_ += inc.get("resolved") is False
        out_ev.append(inc)
    faults = [x for x in out_ev if "resolved" in x]
    if fsm in ("JAMMED", "OVERTEMP"):      # đối chiếu với trạng thái hiện tại: máy đang lỗi = còn vấn đề
        open_ += 1
    status = "open issue" if open_ else ("all resolved" if faults else "no incidents")
    out = {"window_min": raw.get("window_minutes"), "status": status}
    if count and out_ev:
        out["incidents"] = len(faults)
    if out_ev:
        out["events"] = out_ev
    if fsm != "RUNNING":                   # dòng State đã nói RUNNING; chỉ ghi khi máy KHÔNG chạy
        out["line_now"] = fsm.lower()
    return out


def live_k(raw, fsm, set_rpm=30):
    """v2k: dòng Live = cảm biến (như v2j) + lần dừng gần nhất + nhật ký 60 phút qua (đã ghép cặp, đã đếm).
    raw["_stop"] = {"time","reason","evidence"}, raw["_log"] = [{"time","event"}] trong 60 phút qua.
    Hỏi tình trạng / vì sao dừng / sự cố gần đây -> trả lời thẳng, không cần gọi tool."""
    out = telemetry({k: v for k, v in raw.items() if k in _LIVE}, fsm, set_rpm)
    log = events({"events": raw.get("_log", [])}, fsm, count=True)
    out["last_hour"] = {k: v for k, v in log.items() if k not in ("window_min", "line_now")}
    if raw.get("_stop"):
        s = raw["_stop"]
        out["last_stop"] = {"at": s["time"], "reason": s["reason"], "evidence": s["evidence"]}
    return out


def summarize(name, args, raw, fsm, set_rpm=30, count=False):
    """Kết quả thô của tool -> dict model đọc. Lệnh điều khiển: giữ nguyên ok / lỗi của FSM."""
    if name == "get_live_telemetry":
        return telemetry(raw, fsm, set_rpm)
    if name == "query_blackbox_logs":
        if "events" in raw:
            return events(raw, fsm, count)
        unit = raw.get("unit")
        lim = {"temperature": TEMP_MAX_C, "current": CURRENT_HIGH_MA}.get(raw.get("metric"))
        high = lim is not None and raw.get("max", 0) >= lim
        return {"metric": raw.get("metric"), "window_min": raw.get("window_minutes"), "min": raw.get("min"),
                "max": raw.get("max"), "unit": unit, "status": "high" if high else "normal"}
    if name == "get_last_stop_reason":
        out = {"stopped_at": raw["time"], "reason": raw["reason"], "evidence": raw["evidence"], "line_now": fsm.lower()}
        return out
    if name == "get_production_stats":
        return {**raw}
    if name == "get_inspection_summary":
        return {**raw, "status": "high" if raw.get("defect_rate_pct", 0) >= DEFECT_MAX_PCT else "normal"}
    return {**raw}
