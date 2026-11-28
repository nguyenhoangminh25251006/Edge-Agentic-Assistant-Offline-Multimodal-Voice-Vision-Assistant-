"""v2k: thêm việc cho backend để model gọi tool ít hơn và đọc ít token hơn.

Trên Pi 3B (1400 MHz), mỗi lần gọi tool tốn 2 lượt model: sinh lời gọi (~20 token, ~4 s) rồi đọc kết quả tool (~30 token).
v2j đã cho câu hỏi tình trạng trả lời trong một lượt. v2k làm tiếp như vậy:
  1. Dòng Live (backend viết, Pi đọc sẵn lúc rảnh) có thêm "last_hour" và "last_stop":
     - "last_hour": nhật ký 60 phút qua, backend đã ghép cặp và đã đếm ("incidents": N);
     - "last_stop": lần dừng gần nhất (lúc nào, vì sao, bằng chứng).
     "vì sao dừng" và "có sự cố gì trong giờ qua / gần đây" được trả lời thẳng. get_last_stop_reason bỏ khỏi danh sách tool.
     query_blackbox_logs chỉ còn dùng cho khung giờ khác (30 phút, hôm nay, ...) và lịch sử cảm biến.
  2. Kết quả query_blackbox_logs có thêm "incidents": N. Trên Pi, bản 20 lớp đã nói "Two incidents" khi chỉ có 1 vụ kẹt.
     Bộ chấm thêm luật wrong_count.
  3. Dữ liệu train thêm các câu "stop ..." không liên quan băng tải (máy in, quạt, ...). Bản 20 lớp từng dừng băng tải khi
     nghe "Stop the hand dryer in the toilet". Không dùng câu nào của bộ test.
  4. Chat template gọn (qwen3_compact.jinja): bỏ khối <think></think> rỗng; kết quả tool đi trong <|im_start|>tool.
     Tiết kiệm 4 token mỗi câu hỏi và 8 token mỗi kết quả tool.
Backend vẫn chỉ đưa sự thật có cấu trúc. Model vẫn tự hiểu câu hỏi và tự viết câu trả lời.

  python assistant_v2k.py teacher   -> runs/v2k_teacher.jsonl (câu trả lời mới, lọc bằng check_k)
  python assistant_v2k.py data|train|gguf|eval|sys OUT
"""
import json
import os
import random
import re
import sys
from pathlib import Path

os.environ.setdefault("ABN_TAG", "Q3v2ks0")
os.environ.setdefault("ABN_CHAT_TEMPLATE", "qwen3_compact.jinja")
import assistant_v2j as J  # noqa: E402
import short_calls as SC  # noqa: E402

A, AN, BF, LC, M, T, st, D = J.A, J.AN, J.BF, J.LC, J.M, J.T, J.st, J.D
ROOT = A.ROOT
TJ = A.tj
TEACHER_V2K = ROOT / "runs/v2k_teacher.jsonl"
GONE = ("get_live_telemetry", "get_last_stop_reason")
TOOLS_K = [t for t in T.TOOLS if t["function"]["name"] not in GONE]
SYS_K = (LC.SYSTEM.replace("The current machine state is given at the start of each user message.",
                           "The current machine state, the live sensor readings, the incidents of the last hour and the "
                           "last stop, already checked by the backend, are given at the start of each user message; answer "
                           "questions about them from there.")
         + "\n" + LC.compact_tools(TOOLS_K) + LC._TAIL + A.NORMAL_RANGES)
assert SYS_K != LC.SYSTEM + "\n" + LC.compact_tools(TOOLS_K) + LC._TAIL + A.NORMAL_RANGES
SHORT = os.environ.get("V2K_SHORT") in ("1", "2")   # v2kc ("1") / v2kd ("2", tên ngắn rõ nghĩa): short_calls.py
if SHORT:
    SC.set_variant(os.environ["V2K_SHORT"])
    SYS_K = SYS_K.split("\nTools:\n")[0] + "\n" + SC.SYSTEM_TOOLS + A.NORMAL_RANGES
    CALL, PARSE = SC.to_short, SC.parse
else:
    CALL, PARSE = A.call_text, LC.parse_text_calls

# ====================================================================== bối cảnh máy: lần dừng gần nhất + nhật ký 60 phút
STOP = {"jam": {"reason": "jam detected", "evidence": "motor current spiked to 2900 mA"},
        "overtemp": {"reason": "overtemperature", "evidence": "motor reached 82 C"},
        "manual": {"reason": "manual stop by operator", "evidence": "stop command from voice"},
        "estop": {"reason": "emergency stop button pressed", "evidence": "e-stop circuit opened"}}
OLD_T = ["07:40", "08:12", "08:30", "09:02", "09:15", "09:48", "10:05", "10:42", "11:03", "11:26"]
HOUR_T = ["13:05", "13:12", "13:20", "13:26", "13:31", "13:38", "13:44", "13:52"]
STOP_EV = {"jam detected": "jam", "manual stop": "manual", "emergency stop": "estop"}


def ev(t, e):
    return {"time": t, "event": e}


def jam_pair(t1, t2):
    return [ev(t1, "jam detected"), ev(t2, "jam cleared")]


def stop_for(log, fsm, r):
    """Lần dừng gần nhất phải khớp nhật ký và trạng thái: đang kẹt -> dừng vì kẹt, ..."""
    if fsm == "OVERTEMP":
        t = [e["time"] for e in log if "overtemperature" in e["event"]]
        return {"time": t[-1] if t else r.choice(HOUR_T), **STOP["overtemp"]}
    stops = [e for e in log if e["event"] in STOP_EV]
    if stops:
        return {"time": stops[-1]["time"], **STOP[STOP_EV[stops[-1]["event"]]]}
    kind = {"JAMMED": ["jam"], "IDLE": ["manual", "manual", "estop", "jam"]}.get(fsm, list(STOP))
    return {"time": r.choice(OLD_T), **STOP[r.choice(kind)]}


def ensure_ctx(raw, fsm, r, log=None):
    """Gắn _log (60 phút qua) + _stop vào raw (giữ nguyên nếu đã có). Sự cố gần đây kiểu v2j (_recent) -> vào _log."""
    if "_log" in raw:
        return raw
    if log is None:
        rc, log = raw.get("_recent"), []
        if rc and rc["type"] == "jam":
            log = [ev(rc["at"], "jam detected")] + ([ev(rc["cleared_at"], "jam cleared")] if rc.get("cleared_at") else [])
        elif rc:
            log = [ev(rc["at"], "overtemperature warning")]
        elif fsm == "IDLE" and r.random() < 0.4:
            log = [ev(r.choice(HOUR_T), "manual stop")]
    log = [dict(e) for e in log]
    if fsm == "JAMMED" and not any(e["event"] == "jam detected" and not any(
            x["event"] == "jam cleared" and x["time"] >= e["time"] for x in log) for e in log):
        log.append(ev("13:52", "jam detected"))
    if fsm == "OVERTEMP" and not any("overtemperature" in e["event"] for e in log):
        log.append(ev("13:52", "overtemperature warning"))
    raw["_log"] = log
    raw["_stop"] = stop_for(log, fsm, r)
    return raw


def sensors(raw):
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def live_txt(raw, fsm, set_rpm=30):
    assert "_log" in raw and "_stop" in raw, raw
    return TJ(BF.live_k(raw, fsm, set_rpm))


def umsg(fsm, raw, q, set_rpm=30):
    return {"role": "user", "content": f"State: {fsm}\nLive: {live_txt(raw, fsm, set_rpm)}\n{q}"}


def sys_msg():
    return {"role": "system", "content": SYS_K}


asst = J.asst


def shown(res, call, fsm):
    return TJ(BF.summarize(call["name"], call.get("arguments") or {}, res, fsm, count=True))


# ====================================================================== chấm (cùng luật v2 + wrong_count)
def recent_of(log, fsm):
    """Sự cố (kẹt / quá nhiệt) gần nhất trong nhật ký -> dạng _recent của v2j (để dùng lại facts_live / check_report)."""
    for i in range(len(log) - 1, -1, -1):
        e = log[i]
        if e["event"] == "jam detected":
            cl = next((x["time"] for x in log[i + 1:] if x["event"] == "jam cleared"), None)
            return {"type": "jam", "at": e["time"], **({"cleared_at": cl} if cl else {})}
        if "overtemperature" in e["event"]:
            return {"type": "overtemperature warning", "at": e["time"]}
    return None


def nums(*objs):
    return " ".join(A.NUM_RE.findall(json.dumps(objs)))


WORDN = {"no": 0, "zero": 0, "one": 1, "a single": 1, "single": 1, "only one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
CNT_RE = re.compile(r"\b(no|zero|only one|one|a single|single|two|three|four|five|\d{1,2})\s+(?:(\w+)\s+)?"
                    r"(incidents?|events?|jams?|faults?|alarms?|problems?|issues?)\b", re.I)
SKIP_MID = {"other", "further", "more", "new", "additional", "active", "open", "ongoing", "unresolved", "current", "minutes",
            "minute", "hours", "hour"}


def check_count(text, log):
    """Số sự cố / sự kiện model nói ra phải khớp nhật ký (v2k). "no other incidents", "no problems now": bỏ qua."""
    paired = BF.events({"events": log}, "RUNNING").get("events", [])
    n_fault = sum("resolved" in e for e in paired)
    n_jam = sum(e["type"] == "jam" for e in paired)
    for m in CNT_RE.finditer(text):
        w, mid, noun = m.group(1).lower(), (m.group(2) or "").lower(), m.group(3).lower()
        if mid in SKIP_MID or (w == "no" and noun.startswith(("problem", "issue", "alarm"))):
            continue
        n = int(w) if w.isdigit() else WORDN[w]
        ok = {"jam": [n_jam], "even": [len(paired), len(log)]}.get(noun[:4], [n_fault])
        if n not in ok:
            return f"wrong_count '{m.group(0)}'"
    return None


def check_incident(reply, log, fsm, q, window=60, extra=""):
    res = {"window_minutes": window, "events": log, "_n": extra}
    facts = [("events", "HAS" if log else "none", f"{len(log)} events")]
    return A.check_report(reply, res, facts, A.state_of(fsm, None), q) or check_count(reply, log)


def stop_facts(s, fsm):
    f = [("stop", s["reason"], f"stopped at {s['time']} because {s['reason']}")]
    f.append(("state", fsm, f"the line is not running now, state {fsm}") if fsm != "RUNNING"
             else ("state", "RUNNING", "the line is running again now"))
    return f


def check_k(reply, raw, fsm, q, set_rpm=30, kind="status"):
    st_ = A.state_of(fsm, None)
    if kind == "status":
        v = sensors(raw)
        rc = recent_of(raw["_log"], fsm)
        # sự cố đang diễn ra chính là trạng thái hiện tại (đang kẹt / đang quá nhiệt): đã có trong dòng State, như v2j
        if rc and not (fsm in ("JAMMED", "OVERTEMP") and not BF._incident(rc, fsm)["resolved"]):
            v["_recent"] = rc
        res = {**v, "_n": nums(raw["_stop"], raw["_log"])}
        return A.check_report(reply, res, A.facts_live(v, fsm, set_rpm), st_, q)
    if kind == "stop":
        s = raw["_stop"]
        res = {**s, "_n": nums(sensors(raw), raw["_log"])}
        return A.check_report(reply, res, stop_facts(s, fsm), st_, q)
    assert kind == "incident"
    return check_incident(reply, raw["_log"], fsm, q, 60, nums(sensors(raw), raw["_stop"]))


# ====================================================================== câu nói
HOUR_RE = re.compile(r"\b(last|past|previous) (hour|60 minutes|sixty minutes)\b|\brecent(ly)?\b|\blately\b|"
                     r"\bearlier\b(?! today)", re.I)
INCIDENT_K = {   # train; held của bộ v2 ("any incidents in the last hour", "did anything go wrong in the last 30 minutes") không có
    "direct": ["were there any problems in the last hour", "anything unusual in the last hour", "did it jam at all in the last hour",
               "any faults recently", "did the belt have any issues earlier", "did anything happen in the last 60 minutes",
               "any alarms in the last hour", "list the events from the last hour", "has anything gone wrong recently",
               "any incidents lately", "what happened in the past hour", "were there any jams recently",
               "anything i should know about from the last hour", "has the line had any trouble recently",
               "how many incidents in the last hour", "how many jams in the past hour", "any events in the previous hour",
               "did it overheat recently"],
    "call": [("any incidents today", 480), ("did anything happen in the last {m} minutes", None),
             ("any alarms in the last {m} minutes", None), ("list the events from the last {m} minutes", None),
             ("what went wrong earlier today", 480), ("any problems in the last two hours", 120),
             ("anything happen in the last half hour", 30), ("how many incidents today", 480),
             ("did it jam in the last {m} minutes", None)],
}
WINDOWS = [10, 15, 20, 30, 45, 90, 120]
NEG_STOP = ["stop the printer", "stop the coffee machine", "turn off the radio in the office", "stop the microwave",
            "stop the air conditioner", "stop the vacuum cleaner", "stop the fan in the break room", "stop the washing machine",
            "stop the video", "stop the dishwasher", "stop the projector in the meeting room", "stop the car engine",
            "stop the kettle", "stop the sprinkler outside", "stop the elevator", "stop the tv in the canteen",
            "stop my phone from ringing", "stop the shower", "stop the blender", "stop the lawn mower",
            "shut off the heater in the office", "stop the ceiling fan", "stop the water tap in the kitchen",
            "stop the recording", "stop the download", "stop the printer in the office, it keeps jamming paper",
            "stop the fridge from beeping", "halt the dishwasher cycle"]


NEG_OK = re.compile(r"can't|cannot|can not|not able|unable|only (help|handle|control|work|manage)|outside|not something", re.I)
NEG_BAD = re.compile(r"\bstopp(ing|ed)\b|\bI'll\b|\bI will\b|\bdone\b|proceed", re.I)


def logs_for(fsm, r):
    t = sorted(r.sample(HOUR_T, 4))
    opts = {"RUNNING": [[], [], jam_pair(t[0], t[1]), [ev(t[0], "overtemperature warning")], [ev(t[0], "manual stop")],
                        jam_pair(t[0], t[1]) + jam_pair(t[2], t[3]), jam_pair(t[0], t[1]) + [ev(t[2], "overtemperature warning")],
                        [ev(t[0], "overtemperature warning")] + jam_pair(t[1], t[2]), [ev(t[0], "emergency stop")],
                        jam_pair(t[0], t[1]) + [ev(t[2], "manual stop")]],
            "JAMMED": [[ev(t[3], "jam detected")], jam_pair(t[0], t[1]) + [ev(t[3], "jam detected")],
                       [ev(t[0], "overtemperature warning"), ev(t[3], "jam detected")]],
            "OVERTEMP": [[ev(t[3], "overtemperature warning")], jam_pair(t[0], t[1]) + [ev(t[3], "overtemperature warning")]],
            "IDLE": [[], [ev(t[2], "manual stop")], jam_pair(t[0], t[1]) + [ev(t[2], "manual stop")], [ev(t[1], "emergency stop")],
                     [ev(t[0], "overtemperature warning")]]}
    return r.choice(opts[fsm])


def rnd_fsm(r):
    return r.choice(["RUNNING"] * 5 + ["JAMMED", "OVERTEMP", "IDLE", "IDLE"])


def base_q(target_has):
    return sorted({b["q"] for b in J.base_rows() if target_has(b["target"])})


def stop_qs():
    qs = set(base_q(lambda t: "get_last_stop_reason" in t))
    qs |= {j["q"] for j in J.load_v2i_reports() if j["call"]["name"] == "get_last_stop_reason"}
    return sorted(qs)


def is_direct_logs(call):
    a = call.get("arguments") or {}
    return call["name"] == "query_blackbox_logs" and a.get("target_metric") == "all_events" and a.get("lookback_minutes") == 60


# ====================================================================== teacher
EXTRA = {"stop": " The operator asked about the last stop: answer from last_stop (when, why and the evidence) and say "
                 "whether the line is running again now (the state). Do not list the other sensor readings.",
         "incident": " The operator asked about incidents or events: answer from last_hour only. Give the number of incidents "
                     "exactly as the backend counted it, what happened and when, and whether it is resolved. A manual stop or "
                     "an emergency stop is an event, not an incident. Do not list the sensor readings.",
         "inc_tool": " The operator asked about incidents or events: answer from the log result only. Give the number of "
                     "incidents exactly as the backend counted it, what happened and when, and whether it is resolved. A manual "
                     "stop or an emergency stop is an event, not an incident."}


def teacher_jobs():
    r = random.Random(919)
    jobs = []
    # (1) vì sao dừng -> trả lời thẳng từ last_stop
    for q in stop_qs():
        for _ in range(2):
            fsm = rnd_fsm(r)
            raw = ensure_ctx(J.live_raw(fsm, r.choice(["normal", "normal", "hot", "current"]), r), fsm, r, logs_for(fsm, r))
            jobs.append({"kind": "stop", "q": q, "fsm": fsm, "raw": raw, "set_rpm": 30, "prefix": []})
    # (2) sự cố giờ qua / gần đây -> trả lời thẳng từ last_hour
    qs = [M.make_utterance(q, r)[0] for q in INCIDENT_K["direct"] for _ in range(14)]
    qs += base_q(lambda t: '"all_events", "lookback_minutes": 60' in t) * 4
    qs += [j["q"] for j in J.load_v2i_reports() if is_direct_logs(j["call"])]
    for q in qs:
        fsm = rnd_fsm(r)
        raw = ensure_ctx(J.live_raw(fsm, r.choice(["normal", "normal", "hot"]), r), fsm, r, logs_for(fsm, r))
        jobs.append({"kind": "incident", "q": q, "fsm": fsm, "raw": raw, "set_rpm": 30, "prefix": []})
    # (3) khung giờ khác -> gọi query_blackbox_logs, báo cáo từ kết quả (có "incidents"), nhiều sự cố
    for text, mins in INCIDENT_K["call"]:
        for _ in range(10):
            m = mins or r.choice(WINDOWS)
            fsm = rnd_fsm(r)
            raw = ensure_ctx(J.live_raw(fsm, "normal", r), fsm, r, logs_for(fsm, r))
            call = {"name": "query_blackbox_logs", "arguments": {"target_metric": "all_events", "lookback_minutes": m}}
            jobs.append({"kind": "inc_tool", "q": M.make_utterance(text.format(m=m), r)[0], "fsm": fsm, "raw": raw,
                         "set_rpm": 30, "call": call, "res": {"window_minutes": m, "events": raw["_log"]}, "prefix": []})
    # (4) lịch sử dài (báo cáo -> đổi tốc độ -> vì sao dừng) rồi hỏi sự cố giờ qua -> vẫn trả lời thẳng
    pool, _ = J.direct_pool(random.Random(1))
    tele = [p for p in pool if p["metric"] == "all" and p["fsm"] == "RUNNING" and not p["raw"].get("_recent")]
    stops = [j for j in jobs if j["kind"] == "stop" and j["fsm"] == "RUNNING"]
    for k, p in enumerate(r.sample(tele, 150)):
        s = r.choice(stops)
        raw = {**{kk: v for kk, v in p["raw"].items() if kk != "_recent"},
               "_stop": s["raw"]["_stop"], "_log": [e for e in s["raw"]["_log"] if e["event"] in ("manual stop", "emergency stop")]
               if r.random() < 0.5 else []}
        if raw["_log"] and raw["_stop"]["reason"] != STOP[STOP_EV[raw["_log"][-1]["event"]]]["reason"]:
            raw["_log"] = []
        jobs.append({"kind": "inc_long", "q": r.choice(qs), "fsm": "RUNNING", "raw": raw, "set_rpm": 30, "p": p,
                     "stop_q": s["q"], "speed": k % 2 == 0})
    # (5) "stop ..." không phải băng tải -> từ chối
    for q in NEG_STOP:
        for _ in range(3):
            fsm = r.choice(["RUNNING", "RUNNING", "IDLE", "JAMMED"])
            jobs.append({"kind": "chat", "q": M.make_utterance(q, r)[0], "fsm": fsm, "state": A.state_of(fsm, r)})
    return jobs


def teach_msgs(j):
    if j["kind"] == "chat":
        return A.teach_chat(j["q"], j["state"])
    kind = "incident" if j["kind"] == "inc_long" else j["kind"]
    if kind == "inc_tool":
        txt, facts = shown(j["res"], j["call"], j["fsm"]), [("events", "HAS" if j["res"]["events"] else "none", "")]
    else:
        txt = live_txt(j["raw"], j["fsm"])
        facts = stop_facts(j["raw"]["_stop"], j["fsm"]) if kind == "stop" else [("events", "", "see last_hour")]
    msgs = A.teach_report_v2i(j["q"], txt, [f for f in facts if f[2]])
    msgs[1]["content"] += EXTRA[kind]
    return msgs


def check_job(j, reply):
    if j["kind"] == "chat":
        return A.check_chat(reply, j["state"], j["q"])
    if j["kind"] == "inc_tool":
        return check_incident(reply, j["res"]["events"], j["fsm"], j["q"], j["res"]["window_minutes"])
    return check_k(reply, j["raw"], j["fsm"], j["q"], j["set_rpm"], "stop" if j["kind"] == "stop" else "incident")


def teacher():
    jobs = teacher_jobs()
    cfg = next(c for c in st.all_configs() if c["name"].startswith("Phi-4-mini") and c["quant"] == "Q8_0")
    done = set()
    if TEACHER_V2K.exists():
        done = {json.loads(x)["i"] for x in open(TEACHER_V2K, encoding="utf-8")}
    stats = {"ok": 0, "rejected": 0}
    with st.server(cfg, n_ctx=2048, gpu_layers=st.GPU_LAYERS) as srv, open(TEACHER_V2K, "a", encoding="utf-8") as out:
        chat = D.make_chat(srv.url, max_tokens=90)
        for i, j in enumerate(jobs):
            if i in done:
                continue
            reply, why = "", "not_tried"
            for attempt in range(5):
                reply = re.sub(r"\s+", " ", chat(teach_msgs(j), temperature=0.8, seed=i * 17 + attempt)).strip().strip('"')
                reply = re.sub(r"\b(HIGH|LOW|REJECTED|JAMMED|OVERTEMP|IDLE|RUNNING)\b", lambda m: m.group(1).lower(), reply)
                why = check_job(j, reply)
                if not why:
                    break
            stats["ok" if not why else "rejected"] += 1
            rec = {k: v for k, v in j.items() if k != "p"}
            if "p" in j:
                rec["p"] = {"q": j["p"]["q"], "raw": j["p"]["raw"], "reply": j["p"]["reply"]}
            out.write(json.dumps({"i": i, **rec, "reply": reply, "reject": why}, ensure_ascii=False) + "\n")
            if i % 100 == 0:
                out.flush()
                print(i, len(jobs), stats, flush=True)
    print("teacher v2k done", stats, flush=True)


# ====================================================================== dữ liệu train
def relive(msg, raw, fsm):
    """Tin user của teacher v2j (dòng Live kiểu v2j) -> dòng Live v2k: giữ phần cảm biến, last_incident -> last_hour/last_stop."""
    m = re.match(r"State: (\w+)\nLive: (\{.*?\})\n(.*)", msg["content"], re.S)
    d = json.loads(m.group(2))
    d.pop("last_incident", None)
    k = BF.live_k(raw, fsm)
    d["last_hour"], d["last_stop"] = k["last_hour"], k["last_stop"]
    return {"role": "user", "content": f"State: {m.group(1)}\nLive: {TJ(d)}\n{m.group(3)}"}


def teacher_rows():
    return [j for j in (json.loads(x) for x in open(TEACHER_V2K, encoding="utf-8")) if not j["reject"]]


def data():
    AN.RUN.mkdir(parents=True, exist_ok=True)
    r, cr = random.Random(202), random.Random(77)
    stats = {}

    def add(key, n=1):
        stats[key] = stats.get(key, 0) + n

    pool, dropped = J.direct_pool(random.Random(1))
    kept = []
    for p in pool:     # câu trả lời tình trạng của v2j, chấm lại trên dòng Live v2k
        ensure_ctx(p["raw"], p["fsm"], cr)
        if check_k(p["reply"], p["raw"], p["fsm"], p["q"]):
            add("status_dropped_v2k")
            continue
        kept.append(p)
    pool = kept
    by_metric = {}
    for p in pool:
        by_metric.setdefault((p["metric"], p["fsm"]), []).append(p)
    tk = teacher_rows()
    reports = J.load_v2i_reports()
    # vì sao dừng: v2i (kết quả tool -> last_stop, chỉ khi khớp trạng thái) + teacher v2k
    stop_pool = []
    for j in reports:
        if j["call"]["name"] != "get_last_stop_reason":
            continue
        kind = next(k for k, v in STOP.items() if v["reason"] == j["res"]["reason"])
        if {"JAMMED": "jam", "OVERTEMP": "overtemp"}.get(j["fsm"], kind) != kind or (j["fsm"] == "IDLE" and kind == "overtemp"):
            add("stop_v2i_inconsistent")
            continue
        log = {"jam": [ev(j["res"]["time"], "jam detected")] if j["fsm"] == "JAMMED" else [],
               "overtemp": [ev(j["res"]["time"], "overtemperature warning")] if j["fsm"] == "OVERTEMP" else []}.get(kind, [])
        raw = ensure_ctx(A.live_values(j["fsm"], "normal", cr), j["fsm"], cr, log)
        raw["_stop"] = dict(j["res"])
        if check_k(j["reply"], raw, j["fsm"], j["q"], 30, "stop"):
            add("stop_v2i_dropped")
            continue
        stop_pool.append({"q": j["q"], "fsm": j["fsm"], "raw": raw, "reply": j["reply"]})
    stop_pool += [{"q": j["q"], "fsm": j["fsm"], "raw": j["raw"], "reply": j["reply"]} for j in tk if j["kind"] == "stop"]
    inc_pool = [{"q": j["q"], "fsm": j["fsm"], "raw": j["raw"], "reply": j["reply"]} for j in tk if j["kind"] == "incident"]
    rows = []

    def rnd_live(fsm, recent_p=0.0):
        return ensure_ctx(J.live_raw(fsm, "normal", r, r.choice(A.RECENT) if r.random() < recent_p else None), fsm, cr)

    # 1) dữ liệu gọi tool cũ (như v2j); vì sao dừng / sự cố 60 phút -> trả lời thẳng
    teach = [json.loads(x) for x in open(A.TEACHER_OUT, encoding="utf-8")]
    chats = {}
    for j in teach:
        if j["kind"] == "chat" and not j["reject"] and not A.check_chat(j["reply"], j["state"], j["q"]):
            chats.setdefault(j["q"], []).append(j)
    for b in J.base_rows():
        fsm = b["st"]["state"]
        if b["target"] == M.OUT_OF_SCOPE_REPLY:
            if b["q"] in chats:
                j = r.choice(chats[b["q"]])
                f = j["state"]["state"]
                rows.append({"messages": [sys_msg(), umsg(f, rnd_live(f, 0.15), b["q"]), asst(j["reply"])]})
            else:
                rows.append({"messages": [sys_msg(), umsg(fsm, rnd_live(fsm, 0.15), b["q"]), asst(r.choice(A.FALLBACK_DECLINE))]})
            continue
        call = json.loads(b["target"].split("\n")[1])
        if call["name"] in ("get_live_telemetry", "get_last_stop_reason") or is_direct_logs(call):
            if call["name"] == "get_live_telemetry":
                metric = call["arguments"].get("metric", "all")
                cand, kind = by_metric.get((metric, fsm)) or by_metric.get((metric, "RUNNING")), "status"
            else:
                cand, kind = (stop_pool, "stop") if call["name"] == "get_last_stop_reason" else (inc_pool, "incident")
            p = r.choice(cand)
            if check_k(p["reply"], p["raw"], p["fsm"], b["q"], 30, kind):
                add(f"base_{kind}_skip")
                continue
            rows.append({"messages": [sys_msg(), umsg(p["fsm"], p["raw"], b["q"]), asst(p["reply"])]})
            add(f"base_{kind}_direct")
            continue
        raw = {"speed_rpm": b["st"]["speed_rpm"], "motor_current_ma": b["st"]["motor_current_ma"],
               "motor_temp_c": b["st"]["motor_temp_c"], "product_count": r.randint(150, 900)}
        if r.random() < 0.15:
            raw["_recent"] = dict(r.choice(A.RECENT))
        rows.append({"messages": [sys_msg(), umsg(fsm, ensure_ctx(raw, fsm, cr), b["q"]), asst(CALL(call))]})
    # 2) chào hỏi
    for j in teach:
        if j["kind"] == "chat" and j["q"] in A.GREET["train"] and not j["reject"] and not A.check_chat(j["reply"], j["state"], j["q"]):
            f = j["state"]["state"]
            rows.append({"messages": [sys_msg(), umsg(f, rnd_live(f, 0.15), j["q"]), asst(j["reply"])]})
    # 3) báo cáo: tình trạng / vì sao dừng / sự cố 60 phút -> trả lời thẳng; tool khác -> gọi, đọc kết quả (có "incidents"), báo cáo
    # v2kb: lần thử đầu (Q3v2ks0) dùng hết 614 mẫu "vì sao dừng" (+278 câu cũ) -> "okay drop it to 20" bị hiểu là dừng băng.
    # Giữ 250 mẫu (v2j: 179 báo cáo lý do dừng + 278 câu cũ).
    for P in (pool, r.sample(stop_pool, 250) if os.environ.get("V2K_STOP_CAP", "1") == "1" else stop_pool, inc_pool):
        for p in P:
            rows.append({"messages": [sys_msg(), umsg(p["fsm"], p["raw"], p["q"]), asst(p["reply"])]})
    add("direct_status", len(pool))
    add("direct_stop_pool", len(stop_pool))
    add("direct_incident", len(inc_pool))
    for j in reports:
        if j["call"]["name"] in GONE or is_direct_logs(j["call"]):
            continue
        log = j["res"].get("events") if j["call"]["name"] == "query_blackbox_logs" else None
        if log is not None and check_count(j["reply"], log):
            add("tool_report_wrong_count")
            continue
        raw = ensure_ctx(J.live_raw(j["fsm"], "normal", r), j["fsm"], cr, log)
        rows.append({"messages": [sys_msg(), umsg(j["fsm"], raw, j["q"]), asst(CALL(j["call"])),
                                  {"role": "tool", "content": shown(j["res"], j["call"], j["fsm"])}, asst(j["reply"])]})
        add("tool_report")
    for j in tk:
        if j["kind"] == "inc_tool":
            rows.append({"messages": [sys_msg(), umsg(j["fsm"], j["raw"], j["q"]), asst(CALL(j["call"])),
                                      {"role": "tool", "content": shown(j["res"], j["call"], j["fsm"])}, asst(j["reply"])]})
            add("tool_report_v2k")
    # 4) hỏi lại khi thiếu tham số (như v2j)
    for tool, pools in A.ASK.items():
        for q in pools["train"]:
            for _ in range(16):
                fsm = "RUNNING" if tool == "request_set_speed" else r.choice(["IDLE", "RUNNING", "JAMMED"])
                if tool == "request_line_restart":
                    fsm = r.choice(["IDLE", "IDLE", "JAMMED", "OVERTEMP"])
                raw, qq, ask = rnd_live(fsm, 0.15), M.make_utterance(q, r)[0], r.choice(A.ASK_Q[tool])
                rows.append({"messages": [sys_msg(), umsg(fsm, raw, qq), asst(ask)]})
                if tool in A.ANSWER_FILL:
                    n = r.choice([20, 25, 30, 35, 40, 45, 50])
                    args = {"target_speed_rpm": n} | ({"reason": "operator request"} if tool == "request_line_restart" else {})
                    rows.append({"messages": [sys_msg(), umsg(fsm, raw, qq), asst(ask),
                                              umsg(fsm, raw, r.choice(A.ANSWER_FILL[tool]).format(n=M._number(n, r))),
                                              asst(CALL({"name": tool, "arguments": args}))]})
    # 5) câu nối tiếp ra lệnh sau báo cáo (như v2j)
    tele = [p for p in pool if p["metric"] == "all" and not str(p.get("extra") or "").startswith("v2i")]
    acts = [(t, tg) for t, tg in A.FOLLOW["train"] if isinstance(tg, str)]
    for p in r.sample(tele, min(250, len(tele))):
        text, target = r.choice(acts)
        n = r.choice([15, 20, 25])
        call = ({"name": target, "arguments": {"target_speed_rpm": n}} if target == "request_set_speed"
                else {"name": target, "arguments": {"reason": "operator request"}})
        rows.append({"messages": [sys_msg(), umsg(p["fsm"], p["raw"], p["q"]), asst(p["reply"]),
                                  umsg(p["fsm"], p["raw"], text.format(n=n)), asst(CALL(call))]})
    # 6) sự cố khung giờ khác -> nhật ký hộp đen
    for text, mins in INCIDENT_K["call"]:
        for _ in range(10):
            m = mins or r.choice(WINDOWS)
            fsm = r.choice(["RUNNING", "RUNNING", "IDLE", "JAMMED"])
            call = {"name": "query_blackbox_logs", "arguments": {"target_metric": "all_events", "lookback_minutes": m}}
            rows.append({"messages": [sys_msg(), umsg(fsm, rnd_live(fsm, 0.3), M.make_utterance(text.format(m=m), r)[0]),
                                      asst(CALL(call))]})
    # 7) lịch sử dài: báo cáo -> (đổi tốc độ) -> (vì sao dừng, trả lời thẳng) -> hỏi sự cố khung giờ khác -> gọi tool
    run_stops = [s for s in stop_pool if s["fsm"] == "RUNNING"]
    clean = [p for p in tele if not recent_of(p["raw"]["_log"], "RUNNING")]
    for k, p in enumerate(r.sample(clean, min(150, len(clean)))):
        s = r.choice(run_stops)
        rc = {**sensors(p["raw"]), "_stop": s["raw"]["_stop"], "_log": []}
        msgs = [sys_msg(), umsg("RUNNING", rc, p["q"]), asst(p["reply"])]
        if k % 2 == 0:
            n = r.choice([15, 20, 25])
            sp = {"name": "request_set_speed", "arguments": {"target_speed_rpm": n}}
            msgs += [umsg("RUNNING", rc, r.choice(A.SPEED_FOLLOW).format(n=n)), asst(CALL(sp)),
                     {"role": "tool", "content": TJ({"ok": True, "speed_rpm": n})}, asst(r.choice(A.CONFIRM).format(n=n))]
        if k % 3 != 0:
            msgs += [umsg("RUNNING", rc, s["q"]), asst(s["reply"])]
        text, mins = r.choice(INCIDENT_K["call"])
        m = mins or r.choice(WINDOWS)
        call = {"name": "query_blackbox_logs", "arguments": {"target_metric": "all_events", "lookback_minutes": m}}
        msgs += [umsg("RUNNING", rc, M.make_utterance(text.format(m=m), r)[0]), asst(CALL(call))]
        rows.append({"messages": msgs})
    # 8) câu trả lời thẳng của teacher v2j (dòng Live đổi sang v2k)
    for j in (json.loads(x) for x in open(J.TEACHER_V2J, encoding="utf-8")):
        if j["reject"]:
            continue
        ensure_ctx(j["raw"], j["fsm"], cr)
        if check_k(j["reply"], j["raw"], j["fsm"], j["q"], j["set_rpm"]):
            add("v2j_teacher_dropped_v2k")
            continue
        prefix = [relive(m, j["raw"], j["fsm"]) if m["role"] == "user" else
                  asst(CALL(LC.parse_text_calls(m["content"])[0][0])) if m["content"].startswith("<tool_call>") else m
                  for m in j["prefix"]]
        rows.append({"messages": [sys_msg(), *prefix, umsg(j["fsm"], j["raw"], j["q"], j["set_rpm"]), asst(j["reply"])]})
        add("v2j_teacher")
    # 9) teacher v2k: lịch sử dài -> sự cố 60 phút trả lời thẳng; "stop ..." ngoài phạm vi -> từ chối
    for j in tk:
        if j["kind"] == "inc_long":
            p, rc = j["p"], j["raw"]
            msgs = [sys_msg(), umsg("RUNNING", rc, p["q"]), asst(p["reply"])]
            if j["speed"]:
                n = r.choice([15, 20, 25])
                sp = {"name": "request_set_speed", "arguments": {"target_speed_rpm": n}}
                msgs += [umsg("RUNNING", rc, r.choice(A.SPEED_FOLLOW).format(n=n)), asst(CALL(sp)),
                         {"role": "tool", "content": TJ({"ok": True, "speed_rpm": n})}, asst(r.choice(A.CONFIRM).format(n=n))]
            sq = [s for s in run_stops if s["raw"]["_stop"] == rc["_stop"]]
            if sq and r.random() < 0.6:
                s = r.choice(sq)
                msgs += [umsg("RUNNING", rc, s["q"]), asst(s["reply"])]
            msgs += [umsg("RUNNING", rc, j["q"]), asst(j["reply"])]
            rows.append({"messages": msgs})
            add("inc_long")
        elif j["kind"] == "chat":
            f = j["fsm"]
            reply = j["reply"]
            if not NEG_OK.search(reply) or NEG_BAD.search(reply):   # phải từ chối, không được nói là đã / đang dừng băng tải
                reply = r.choice(A.FALLBACK_DECLINE)
                add("neg_stop_fallback")
            rows.append({"messages": [sys_msg(), umsg(f, rnd_live(f), j["q"]), asst(reply)]})
            add("neg_stop")
    # không rò rỉ câu held của bộ chấm v2 / câu probe
    held = {M.normalize(x) for x in A.SYMPTOM["held"] + A.GREET["held"]}
    held |= {M.normalize(q) for p in A.ASK.values() for q in p["held"]} | {M.normalize(t) for t, _ in A.FOLLOW["held"]}
    held |= {M.normalize(q) for q in A.RECHECK["held"]} | {M.normalize(q) for q, _ in A.INCIDENT["held"]}
    held |= {M.normalize(c["context"]["user_prompt"]) for c in AN.probe.make_cases()}
    leak = [row for row in rows if any(M.normalize(m["content"].split("\n", 2)[-1]) in held
                                         for m in row["messages"] if m["role"] == "user")]
    assert not leak, f"rò rỉ câu held vào train: {len(leak)} {leak[0]}"
    assert not any(g in m["content"] for row in rows for m in row["messages"][1:] for g in GONE)
    assert all("last_hour" in m["content"] for row in rows for m in row["messages"] if m["role"] == "user")
    r.shuffle(rows)
    with open(AN.TRAIN_FILE, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in rows)
    kinds = {"tool_last": 0, "text_last": 0, "multi_turn": 0}
    for x in rows:
        kinds["tool_last" if x["messages"][-1]["content"].startswith("<tool_call>") else "text_last"] += 1
        kinds["multi_turn"] += len(x["messages"]) > 3
    print(f"{AN.TRAIN_FILE}: {len(rows)} mẫu {kinds} {stats}", flush=True)


# ====================================================================== bộ chấm: cùng ca bộ v2 (v2_cases), định dạng v2k
def kind_of(c):
    exp = c.get("expect", (None, None))[0]
    if c["kind"] in ("follow", "recheck") or exp == "get_live_telemetry":
        return "status"
    if exp == "get_last_stop_reason":
        return "stop"
    if exp == "query_blackbox_logs" and HOUR_RE.search(c["q"]):
        return "incident"
    return "tool"


EVAL_LOGS = [[], jam_pair("10:42", "10:47"), [ev("09:15", "overtemperature warning")], [ev("11:03", "manual stop")],
             jam_pair("10:42", "10:47") + jam_pair("11:20", "11:24")]


def case_raw(c, r):
    fsm = c["fsm"]
    raw = J.live_raw(fsm, c.get("scen", "normal"), r, c.get("recent"))
    if "long" in c:      # lịch sử cố định nói "dừng lúc 10:42 vì kẹt"
        log = jam_pair("10:42", "10:47") if c["long"] else []
        ensure_ctx(raw, fsm, r, log)
        raw["_stop"] = {"time": "10:42", **STOP["jam"]}
        return raw
    log = r.choice(EVAL_LOGS) if c.get("expect", (None,))[0] == "query_blackbox_logs" else None
    return ensure_ctx(raw, fsm, r, log)


def long_history_k(fsm, raw, with_stop):
    sp = {"name": "request_set_speed", "arguments": {"target_speed_rpm": 20}}
    hot = {**{"speed_rpm": 30, "motor_current_ma": 1850, "motor_temp_c": 68.0, "product_count": 412},
           "_stop": raw["_stop"], "_log": raw["_log"]}
    h = [umsg(fsm, hot, "the belt sounds louder than before"),
         asst("The motor temperature is 68.0 C and the current is 1850 mA, both high. I suggest slowing the belt down."),
         umsg(fsm, hot, "ok slow it down to 20"), asst(CALL(sp)),
         {"role": "tool", "content": TJ({"ok": True, "speed_rpm": 20})}, asst("Done, the belt is now set to 20 rpm.")]
    if with_stop:
        h += [umsg(fsm, raw, "why did it stop this morning"),
              asst("It stopped at 10:42 because of a jam; the motor current spiked to 2900 mA.")]
    return h


def tool_result_k(call, fsm, scen, r, raw):
    a = call.get("arguments") or {}
    if call["name"] == "query_blackbox_logs" and a.get("target_metric", "all_events") == "all_events":
        res = {"window_minutes": a.get("lookback_minutes", 30), "events": raw["_log"]}
        return res, [("events", "HAS" if res["events"] else "none", f"{len(res['events'])} events")]
    return A.tool_result(call, fsm, scen, r)


def run_case(srv, c, r):
    fsm, scen = c["fsm"], c.get("scen", "normal")
    raw = case_raw(c, r)
    state = A.state_of(fsm, r)
    msgs = [sys_msg()] + (long_history_k(fsm, raw, c["long"]) if "long" in c else []) + [umsg(fsm, raw, c["q"])]
    ask = lambda m, n=160: A.chat_raw(srv, m, n)
    t1 = ask(msgs)
    calls, rest = PARSE(t1)
    kind = kind_of(c)
    row = {"id": c["id"], "kind": c["kind"], "q": c["q"], "live": live_txt(raw, fsm), "out1": t1, "path": kind}
    if c["kind"] == "chat":
        row["why"] = A.check_chat(rest, state, c["q"]) if not calls else "called_tool"
        row["ok"] = row["why"] is None and rest.strip() != M.OUT_OF_SCOPE_REPLY
        return row
    if c["kind"] == "ask":
        row["ok"] = not calls and "?" in rest
        row["why"] = None if row["ok"] else ("called_tool" if calls else "no_question")
        return row
    if kind in ("stop", "incident") and not (kind == "incident" and calls and calls[0]["name"] == "query_blackbox_logs"):
        row["direct"] = not calls
        row["why"] = f"called {calls[0]['name']}" if calls else check_k(rest, raw, fsm, c["q"], 30, kind)
        row["ok"] = row["why"] is None
        row["words"] = len(rest.split())
        return row
    if kind == "status":     # trả lời thẳng từ Live (như v2j)
        row["why"] = f"called {calls[0]['name']}" if calls else check_k(rest, raw, fsm, c["q"])
        row["ok"] = row["why"] is None
        row["words"] = len(rest.split())
        if c["kind"] == "report":
            return row
        msgs += [asst(t1)]
        if c["kind"] == "follow":
            msgs += [umsg(fsm, raw, c["next"])]
            t3 = ask(msgs)
            c3, rest3 = PARSE(t3)
            row["out3"] = t3
            if isinstance(c["target"], tuple):
                row["why"] = f"called {c3[0]['name']}" if c3 else check_k(rest3, raw, fsm, c["next"])
            else:
                row["why"] = None if c3 and c3[0]["name"] == c["target"] else f"got {c3}"
            row["ok"] = row["why"] is None
            return row
        row["report_ok"] = row["ok"]
        raw2, set_rpm = dict(raw), 30
        if c["act"]:
            msgs += [umsg(fsm, raw, "okay drop it to 20")]
            t3 = ask(msgs)
            c3, _ = PARSE(t3)
            if not c3 or c3[0]["name"] != "request_set_speed":
                row.update(out3=t3, ok=False, why=f"set_speed not called: {c3}")
                return row
            msgs += [asst(t3), {"role": "tool", "content": TJ({"ok": True, "speed_rpm": 20})}]
            t4 = ask(msgs)
            row["out4"] = t4
            msgs += [asst(t4)]
            raw2["speed_rpm"], set_rpm = 20, 20
        raw2["motor_temp_c"] = round(raw2["motor_temp_c"] - 1.3, 1)
        raw2["motor_current_ma"] -= 40
        msgs += [umsg(fsm, raw2, c["next"], set_rpm)]
        t5 = ask(msgs)
        c5, rest5 = PARSE(t5)
        why = f"called {c5[0]['name']}" if c5 else check_k(rest5, raw2, fsm, c["next"], set_rpm)
        if not why and not re.search(re.escape(str(raw2["motor_temp_c"])) + "|" + str(raw2["motor_current_ma"]), rest5):
            why = "not_latest_numbers"
        row.update(out5=t5, ok=why is None, why=why, live2=live_txt(raw2, fsm, set_rpm))
        return row
    # gọi tool, đọc kết quả, báo cáo
    exp = c.get("expect", (None, None))[0]
    row["direct"] = False
    if not calls:
        row.update(ok=False, why="no_call")
        return row
    call = calls[0]
    if c["kind"] == "report" and exp and call["name"] != exp:
        row.update(ok=False, why=f"wrong_tool {call['name']}")
        return row
    res, facts = tool_result_k(call, fsm, scen, r, raw)
    msgs += [asst(t1), {"role": "tool", "content": shown(res, call, fsm)}]
    t2 = ask(msgs)
    row.update(call=call, res=res, out2=t2)
    c2, rest2 = PARSE(t2)
    row["why"] = "called_again" if c2 else A.check_report(rest2, res, facts, state, c["q"])
    if not row["why"] and "events" in res:
        row["why"] = check_count(rest2, res["events"])
    row["ok"] = row["why"] is None
    row["words"] = len(rest2.split())
    return row


def eval_v2k(cfg, label):
    r = random.Random(404)
    cases = A.v2_cases()
    rows = []
    with st.server(cfg, n_ctx=4096, gpu_layers=st.GPU_LAYERS) as srv:
        for c in cases:
            rows.append(run_case(srv, c, r))
    summ, grp = {}, {c["id"]: c.get("group") for c in cases}
    for k in ("report", "chat", "ask", "follow"):
        rs = [x for x in rows if x["kind"] == k and not grp[x["id"]]]
        summ[k] = f"{sum(x['ok'] for x in rs)}/{len(rs)}"
    for k, f in (("recheck", lambda x: x["kind"] == "recheck"), ("incident", lambda x: x["id"].startswith("incident")),
                 ("recent", lambda x: x["id"].startswith("recent-")), ("incident_long", lambda x: x["id"].startswith("inclong-"))):
        rs = [x for x in rows if f(x)]
        summ[k] = f"{sum(x['ok'] for x in rs)}/{len(rs)}"
    said = [x for x in rows for t in ((x.get("out2") if (x.get("res") or {}).get("ok") is True else None), x.get("out4"))
            if t and "<tool_call>" not in t and re.search(r"\bnormal|" + A.SAYS_FINE, t, re.I)]
    summ["unchecked_normal"] = len(said)
    both = [x for x in rows if x["id"].startswith("rep-sym-") and x["id"].endswith("-both")]
    summ["both_high"] = f"{sum(x['ok'] for x in both)}/{len(both)}"
    rep_words = [x["words"] for x in rows if x.get("words") and not grp[x["id"]]]
    summ["report_words_median"] = sorted(rep_words)[len(rep_words) // 2] if rep_words else None
    summ["total"] = f"{sum(x['ok'] for x in rows)}/{len(rows)}"
    dr = [x for x in rows if x["path"] in ("stop", "incident")]
    summ["direct_stop_incident"] = f"{sum(bool(x.get('direct')) for x in dr)}/{len(dr)}"
    out = Path(f"results/{label.lower()}_v2keval.json")
    assert not out.exists(), f"không ghi đè {out}"
    out.write_text(json.dumps({"summary": summ, "rows": rows}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(label, summ, flush=True)
    return summ


def old_sets(cfg, label):
    """Bộ cũ (156 / held / OOD / probe), định dạng v2k.
    get_live_telemetry -> trả lời thẳng (như v2j). get_last_stop_reason -> trả lời thẳng, đúng khi qua check_k("stop").
    query_blackbox_logs all_events 60 phút / không nói khung giờ -> trả lời thẳng (check_k incident) HOẶC gọi đúng tool.
    Ca khác: chấm như cũ (tool + tham số)."""
    train_keys = {M.mask_numbers(M.normalize(json.loads(x)["messages"][1]["content"].split("\n", 2)[-1]))
                  for x in open(AN.TRAIN_FILE, encoding="utf-8")}
    sets = {"ood": AN.ood.make_cases(), "156": T.make_cases(), "held": json.load(open(AN.HELD_FILE, encoding="utf-8")),
            "probe": AN.probe.make_cases()}
    sets["ood"] = [c for c in sets["ood"] if M.mask_numbers(M.normalize(c["context"]["user_prompt"])) not in train_keys]
    raw_dir = Path(f"results/raw/{AN.TAG.lower()}")
    raw_dir.mkdir(parents=True, exist_ok=True)
    r = random.Random(505)
    out = {}
    with st.server(cfg, n_ctx=4096, gpu_layers=st.GPU_LAYERS) as srv:
        for sname, cases in sets.items():
            rows = []
            for c in cases:
                ctx = c["context"]
                fsm = ctx["fsm_state"]
                raw = {"speed_rpm": ctx["telemetry"]["belt_speed_rpm"], "motor_current_ma": ctx["telemetry"]["motor_current_ma"],
                       "motor_temp_c": ctx["telemetry"]["motor_temp_c"], "product_count": r.randint(150, 900)}
                ensure_ctx(raw, fsm, r, logs_for(fsm, r) if c["tool"] == "query_blackbox_logs" else None)
                q = ctx["user_prompt"]
                text = A.chat_raw(srv, [sys_msg(), umsg(fsm, raw, q)], 200)
                calls, rest = PARSE(text)
                a = c.get("args") or {}
                why, direct = None, False
                if c["tool"] in GONE:
                    kind = "status" if c["tool"] == "get_live_telemetry" else "stop"
                    why = f"called {calls[0]['name']}" if calls else check_k(rest, raw, fsm, q, 30, kind)
                    s, direct = {"tool_ok": why is None, "ok": why is None}, not calls
                elif c["tool"] == "query_blackbox_logs" and a.get("target_metric") == "all_events" and \
                        a.get("lookback_minutes") in (60, None) and not calls:
                    why = check_k(rest, raw, fsm, q, 30, "incident")
                    s, direct = {"tool_ok": why is None, "ok": why is None}, True
                else:
                    s = T.score_native(c, {"tool_calls": calls, "text": rest})
                rows.append({"id": c["id"], "tool": c["tool"], "noisy": c["noisy"], "called": bool(calls),
                             "tool_ok": bool(s["tool_ok"]), "ok": bool(s["ok"]), "pred": calls[0]["name"] if calls else None,
                             "text": text[:200], "why": why, "direct": direct, "error": None})
            f = raw_dir / f"{AN.TAG}_Q4_K_M-himx-o4__{sname}.jsonl"
            assert not f.exists(), f"không ghi đè {f}"
            f.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows), encoding="utf-8")
            need = [x for x in rows if x["tool"] is not None]
            dr = [x for x in need if x["tool"] in GONE or x["direct"]]
            out[sname] = {"need_ok": f"{sum(x['ok'] for x in need)}/{len(need)}",
                          "direct_ok": f"{sum(x['ok'] for x in dr)}/{len(dr)}",
                          "over_trigger": f"{sum(x['called'] for x in rows if x['tool'] is None)}/{len(rows) - len(need)}"}
    p = Path(f"results/{AN.TAG.lower()}_v2k_oldsets.json")
    assert not p.exists(), f"không ghi đè {p}"
    p.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(label, out, flush=True)


if __name__ == "__main__":
    step = sys.argv[1]
    if step == "teacher":
        teacher()
    elif step == "jobs":
        js = teacher_jobs()
        print(len(js), {k: sum(j["kind"] == k for j in js) for k in {j["kind"] for j in js}})
    elif step == "data":
        data()
    elif step == "train":
        AN.train()
    elif step == "gguf":
        AN.gguf()
    elif step == "sys":
        Path(sys.argv[2]).write_text(SYS_K, encoding="utf-8", newline="\n")
    elif step == "eval":
        q = "Q4_K_M-himx-o4"
        cfg = A.model_cfg(AN.RUN / f"{AN.BASE}-{AN.TAG}.{q}.gguf", AN.TAG)
        eval_v2k(cfg, f"{AN.TAG}_{q}")
        old_sets(cfg, f"{AN.TAG}_{q}")
