"""v2j: backend đưa sẵn số đo hiện tại vào tin nhắn -> hỏi tình trạng chỉ cần MỘT lượt model.

Trên Pi 3B (1400 MHz) đọc prompt chỉ ~8.5 token/s, sinh chữ ~4 token/s. Một câu hỏi tình trạng ở v2i tốn 2 lượt model:
sinh lời gọi get_live_telemetry (~20 token sinh) rồi đọc kết quả tool (~60 token) -> chữ đầu ra sau 13-15 s.
v2j: backend (đã biết cảm biến, như v2i) ghi sẵn dòng "Live: {...}" (cùng bản tóm tắt backend_facts.telemetry của v2i)
vào đầu tin nhắn người dùng. Dòng này có trước khi người dùng nói -> Pi đọc sẵn lúc rảnh (prewarm), khi có câu hỏi chỉ
còn đọc ~15 token câu hỏi rồi trả lời luôn. get_live_telemetry bỏ khỏi danh sách tool; các tool khác giữ nguyên
(nhật ký, lý do dừng, thống kê, kiểm tra, lệnh điều khiển). Backend vẫn quyết sự thật, model vẫn tự hiểu ý và tự nói.

  python assistant_v2j.py teacher   -> runs/v2j_teacher.jsonl (câu trả lời mới: hỏi lại sau khi đổi tốc độ, hỏi 1 số đo khi
                                       số khác đang lỗi, ...), lọc bằng check_report của v2
  python assistant_v2j.py data|train|gguf
  python assistant_v2j.py eval      -> results/<tag>_v2jeval.json (bộ v2, cùng ca) + bộ cũ (results/raw/<tag>/)
Cờ v2i (V2_SYS=B, V2_ALERTS, V2_EXTRA, V2_COMPACT, V2_CALL_SPACED, V2_FACTS) đặt sẵn bên dưới.
"""
import json
import os
import random
import re
import sys
from pathlib import Path

for k, v in {"V2_SYS": "B", "V2_ALERTS": "1", "V2_EXTRA": "1", "V2_COMPACT": "1", "V2_CALL_SPACED": "1", "V2_FACTS": "1",
             "ABN_LAYOUT": "C", "ABN_BASE": "Qwen3-0.6B", "ABN_CHAT_TEMPLATE": "qwen3_cachefix.jinja"}.items():
    os.environ.setdefault(k, v)
os.environ.setdefault("ABN_TAG", "Q3v2js0")
import assistant_v2 as A  # noqa: E402

AN, BF, LC, M, T, st, D = A.AN, A.BF, A.LC, A.M, A.T, A.st, A.D
ROOT = A.ROOT
TEACHER_V2J = ROOT / "runs/v2j_teacher.jsonl"
TOOLS_J = [t for t in T.TOOLS if t["function"]["name"] != "get_live_telemetry"]
SYS_J = (LC.SYSTEM.replace("The current machine state is given at the start of each user message.",
                           "The current machine state and the live sensor readings, already checked by the backend, are "
                           "given at the start of each user message; answer questions about the machine right now from them.")
         + "\n" + LC.compact_tools(TOOLS_J) + LC._TAIL + A.NORMAL_RANGES)
TJ = A.tj


# ====================================================================== dòng Live
def live_txt(raw, fsm, set_rpm=30):
    return TJ(BF.telemetry(raw, fsm, set_rpm))


def umsg(fsm, raw, q, set_rpm=30):
    return {"role": "user", "content": f"State: {fsm}\nLive: {live_txt(raw, fsm, set_rpm)}\n{q}"}


def live_raw(fsm, scen, r, recent=None):
    v = A.live_values(fsm, scen, r)
    if recent:
        v["_recent"] = dict(recent)
    return v


def check_direct(reply, raw, fsm, q, set_rpm=30):
    """Câu trả lời thẳng từ dòng Live: cùng luật check_report của v2, sự thật = toàn bộ dòng Live."""
    st_ = A.state_of(fsm, None)
    return A.check_report(reply, raw, A.facts_live(raw, fsm, set_rpm), st_, q)


def full_raw(j, r):
    """Báo cáo get_live_telemetry của teacher v2i -> dòng Live đầy đủ: số model đã thấy giữ nguyên, số còn thiếu
    (câu hỏi 1 số đo) lấy mức bình thường của trạng thái đó."""
    v = A.live_values(j["fsm"], "normal", r)
    for k, x in j["res"].items():
        v[k] = x
    return v


def sys_msg():
    return {"role": "system", "content": SYS_J}


def asst(text):
    return {"role": "assistant", "content": text}


# ====================================================================== nguồn có sẵn
def load_v2i_reports():
    out = [json.loads(x) for x in open(A.TEACHER_V2I, encoding="utf-8")]
    out = [j for j in out if not j["reject"]]
    for j in out:
        j["facts"] = [tuple(f) for f in j["facts"]]
    return out


def direct_pool(r):
    """Báo cáo đọc cảm biến (v2i, đã đạt luật) -> mẫu trả lời thẳng từ Live (chấm lại trên Live đầy đủ)."""
    pool, dropped = [], 0
    for j in load_v2i_reports():
        if j["call"]["name"] != "get_live_telemetry":
            continue
        raw = full_raw(j, r)
        if check_direct(j["reply"], raw, j["fsm"], j["q"]):
            dropped += 1
            continue
        pool.append({"q": j["q"], "fsm": j["fsm"], "raw": raw, "reply": j["reply"],
                     "metric": (j["call"].get("arguments") or {}).get("metric", "all"), "extra": j.get("extra")})
    return pool, dropped


def base_rows():
    out = []
    for row in (json.loads(x) for x in open(AN.RUN.parent / "qwen06_Q3cs0/train_Q3cs0.jsonl", encoding="utf-8")):
        m = re.match(r"State: (\{.*?\})\n(.*)", row["messages"][1]["content"], re.S)
        s = json.loads(m.group(1))
        out.append({"st": s, "q": m.group(2).removesuffix(A.NO_THINK), "target": row["messages"][2]["content"]})
    return out


# ====================================================================== teacher: câu trả lời thẳng chưa có
def teacher_jobs():
    r = random.Random(909)
    pool, _ = direct_pool(random.Random(1))
    tele_all = [p for p in pool if p["metric"] == "all" and p["fsm"] == "RUNNING"]
    jobs = []
    # (1) câu nối tiếp hỏi 1 số đo sau báo cáo (cùng dòng Live)
    fol = [(t, tg[1]) for t, tg in A.FOLLOW["train"] if isinstance(tg, tuple)]
    for p in r.sample(tele_all, 120):
        text, _ = r.choice(fol)
        jobs.append({"kind": "follow_tele", "q": text, "fsm": p["fsm"], "raw": p["raw"], "set_rpm": 30,
                     "prefix": [umsg(p["fsm"], p["raw"], p["q"]), asst(p["reply"])]})
    # (2) hỏi lại tình trạng sau báo cáo (2/3 có đổi tốc độ ở giữa) -> trả lời từ dòng Live MỚI
    for k, p in enumerate(r.sample(tele_all, 300)):
        prefix = [umsg(p["fsm"], p["raw"], p["q"]), asst(p["reply"])]
        raw2, set_rpm = dict(p["raw"]), 30
        if k % 3 != 2:
            n = r.choice([15, 20, 25])
            sp = {"name": "request_set_speed", "arguments": {"target_speed_rpm": n}}
            prefix += [umsg(p["fsm"], p["raw"], r.choice(A.SPEED_FOLLOW).format(n=n)), asst(A.call_text(sp)),
                       {"role": "tool", "content": TJ({"ok": True, "speed_rpm": n})}, asst(r.choice(A.CONFIRM).format(n=n))]
            raw2["speed_rpm"], set_rpm = n, n
        raw2["motor_temp_c"] = round(raw2["motor_temp_c"] + r.uniform(-2.0, 0.5), 1)
        raw2["motor_current_ma"] += r.randint(-80, 20)
        jobs.append({"kind": "recheck", "q": M.make_utterance(r.choice(A.RECHECK["train"]), r)[0], "fsm": "RUNNING",
                     "raw": raw2, "set_rpm": set_rpm, "prefix": prefix})
    # (3) hỏi lại tình trạng không có lịch sử (trên Pi lịch sử được xoá sau mỗi lượt)
    for q in A.RECHECK["train"] * 10:
        rec = r.choice(A.RECENT) if r.random() < 0.25 else None
        raw = live_raw("RUNNING", r.choice(["normal", "normal", "hot", "current", "both", "slow"]), r, rec)
        jobs.append({"kind": "recheck1", "q": M.make_utterance(q, r)[0], "fsm": "RUNNING", "raw": raw, "set_rpm": 30, "prefix": []})
    # (4) hỏi MỘT số đo trong khi số khác đang lỗi -> nói số được hỏi + vấn đề còn lại
    metric_q = [(b["q"], json.loads(b["target"].split("\n")[1])["arguments"].get("metric", "all")) for b in base_rows()
                if "get_live_telemetry" in b["target"]]
    metric_q = [x for x in metric_q if x[1] != "all"]
    for q, _ in r.sample(metric_q, min(250, len(metric_q))):
        fsm = r.choice(["RUNNING"] * 6 + ["JAMMED", "OVERTEMP", "IDLE"])
        raw = live_raw(fsm, r.choice(["normal", "hot", "current", "both", "slow"]), r,
                       r.choice(A.RECENT) if r.random() < 0.15 else None)
        jobs.append({"kind": "metric_issue", "q": q, "fsm": fsm, "raw": raw, "set_rpm": 30, "prefix": []})
    # (5) hỏi tình trạng khi máy KHÔNG chạy (kẹt / quá nhiệt / chờ): v2i chỉ có 37 mẫu
    for q in A.SYMPTOM["train"] * 8:
        fsm = r.choice(["JAMMED", "OVERTEMP", "IDLE"])
        rec = {"type": "jam", "at": "10:42"} if fsm == "JAMMED" and r.random() < 0.5 else None
        raw = live_raw(fsm, "normal", r, rec)
        jobs.append({"kind": "stopped_status", "q": M.make_utterance(q, r)[0], "fsm": fsm, "raw": raw, "set_rpm": 30, "prefix": []})
    return jobs


def teacher():
    jobs = teacher_jobs()
    cfg = next(c for c in st.all_configs() if c["name"].startswith("Phi-4-mini") and c["quant"] == "Q8_0")
    done = set()
    if TEACHER_V2J.exists():
        done = {json.loads(x)["i"] for x in open(TEACHER_V2J, encoding="utf-8")}
    stats = {"ok": 0, "rejected": 0}
    with st.server(cfg, n_ctx=2048, gpu_layers=st.GPU_LAYERS) as srv, open(TEACHER_V2J, "a", encoding="utf-8") as out:
        chat = D.make_chat(srv.url, max_tokens=90)
        for i, j in enumerate(jobs):
            if i in done:
                continue
            facts = A.facts_live(j["raw"], j["fsm"], j["set_rpm"])
            txt = live_txt(j["raw"], j["fsm"], j["set_rpm"])
            reply, why = "", "not_tried"
            for attempt in range(4):
                reply = re.sub(r"\s+", " ", chat(A.teach_report_v2i(j["q"], txt, facts), temperature=0.8,
                                                 seed=i * 13 + attempt)).strip().strip('"')
                reply = re.sub(r"\b(HIGH|LOW|REJECTED|JAMMED|OVERTEMP|IDLE|RUNNING)\b", lambda m: m.group(1).lower(), reply)
                why = check_direct(reply, j["raw"], j["fsm"], j["q"], j["set_rpm"])
                if not why:
                    break
            stats["ok" if not why else "rejected"] += 1
            out.write(json.dumps({"i": i, **j, "reply": reply, "reject": why}, ensure_ascii=False) + "\n")
            if i % 100 == 0:
                out.flush()
                print(i, len(jobs), stats, flush=True)
    print("teacher v2j done", stats, flush=True)


# ====================================================================== dữ liệu train
def data():
    AN.RUN.mkdir(parents=True, exist_ok=True)
    r = random.Random(202)
    pool, dropped = direct_pool(random.Random(1))
    by_metric = {}
    for p in pool:
        by_metric.setdefault((p["metric"], p["fsm"]), []).append(p)
    rows, stats = [], {"direct_v2i": 0, "direct_base": 0, "direct_teacher": 0, "dropped_v2i": dropped}

    def rnd_live(fsm, recent_p=0.0):
        return live_raw(fsm, "normal", r, r.choice(A.RECENT) if r.random() < recent_p else None)

    # 1) dữ liệu gọi tool cũ: đọc cảm biến -> trả lời thẳng; câu ngoài phạm vi -> câu tự nhiên của teacher; còn lại giữ lời gọi
    teach = [json.loads(x) for x in open(A.TEACHER_OUT, encoding="utf-8")]
    chats = {}
    for j in teach:
        if j["kind"] == "chat" and not j["reject"] and not A.check_chat(j["reply"], j["state"], j["q"]):
            chats.setdefault(j["q"], []).append(j)
    for b in base_rows():
        fsm = b["st"]["state"]
        if b["target"] == M.OUT_OF_SCOPE_REPLY:
            if b["q"] in chats:
                j = r.choice(chats[b["q"]])
                rows.append({"messages": [sys_msg(), umsg(j["state"]["state"], rnd_live(j["state"]["state"], 0.15), b["q"]),
                                          asst(j["reply"])]})
            else:
                rows.append({"messages": [sys_msg(), umsg(fsm, rnd_live(fsm, 0.15), b["q"]), asst(r.choice(A.FALLBACK_DECLINE))]})
            continue
        call = json.loads(b["target"].split("\n")[1])
        if call["name"] == "get_live_telemetry":
            metric = call["arguments"].get("metric", "all")
            cand = by_metric.get((metric, fsm)) or by_metric.get((metric, "RUNNING"))
            p = r.choice(cand)
            if check_direct(p["reply"], p["raw"], p["fsm"], b["q"]):
                continue
            rows.append({"messages": [sys_msg(), umsg(p["fsm"], p["raw"], b["q"]), asst(p["reply"])]})
            stats["direct_base"] += 1
            continue
        raw = {"speed_rpm": b["st"]["speed_rpm"], "motor_current_ma": b["st"]["motor_current_ma"],
               "motor_temp_c": b["st"]["motor_temp_c"], "product_count": r.randint(150, 900)}
        if r.random() < 0.15:
            raw["_recent"] = dict(r.choice(A.RECENT))
        rows.append({"messages": [sys_msg(), umsg(fsm, raw, b["q"]), asst(A.call_text(call))]})
    # 2) chào hỏi
    for j in teach:
        if j["kind"] == "chat" and j["q"] in A.GREET["train"] and not j["reject"] and not A.check_chat(j["reply"], j["state"], j["q"]):
            f = j["state"]["state"]
            rows.append({"messages": [sys_msg(), umsg(f, rnd_live(f, 0.15), j["q"]), asst(j["reply"])]})
    # 3) báo cáo: đọc cảm biến -> trả lời thẳng từ Live; tool khác -> gọi tool, đọc kết quả, báo cáo (như v2i)
    reports = load_v2i_reports()
    for p in pool:
        rows.append({"messages": [sys_msg(), umsg(p["fsm"], p["raw"], p["q"]), asst(p["reply"])]})
        stats["direct_v2i"] += 1
    others = [j for j in reports if j["call"]["name"] != "get_live_telemetry"]
    for j in others:
        rows.append({"messages": [sys_msg(), umsg(j["fsm"], rnd_live(j["fsm"]), j["q"]), asst(A.call_text(j["call"])),
                                  {"role": "tool", "content": A.shown(j["res"], j["facts"], j["call"], j["fsm"])},
                                  asst(j["reply"])]})
    # 4) hỏi lại khi thiếu tham số (như v2i)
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
                                              asst(A.call_text({"name": tool, "arguments": args}))]})
    # 5) câu nối tiếp ra lệnh sau báo cáo
    tele = [p for p in pool if p["metric"] == "all" and not str(p.get("extra") or "").startswith("v2i")]
    acts = [(t, tg) for t, tg in A.FOLLOW["train"] if isinstance(tg, str)]
    for p in r.sample(tele, min(250, len(tele))):
        text, target = r.choice(acts)
        n = r.choice([15, 20, 25])
        call = ({"name": target, "arguments": {"target_speed_rpm": n}} if target == "request_set_speed"
                else {"name": target, "arguments": {"reason": "operator request"}})
        rows.append({"messages": [sys_msg(), umsg(p["fsm"], p["raw"], p["q"]), asst(p["reply"]),
                                  umsg(p["fsm"], p["raw"], text.format(n=n)), asst(A.call_text(call))]})
    # 6) sự cố đã qua -> nhật ký hộp đen (dòng Live chỉ có sự cố gần nhất, câu hỏi lịch sử vẫn phải tra nhật ký)
    for text, mins in A.INCIDENT["train"]:
        for _ in range(10):
            m = mins or r.choice([10, 15, 30, 60, 120])
            fsm = r.choice(["RUNNING", "RUNNING", "IDLE", "JAMMED"])
            call = {"name": "query_blackbox_logs", "arguments": {"target_metric": "all_events", "lookback_minutes": m}}
            rows.append({"messages": [sys_msg(), umsg(fsm, rnd_live(fsm, 0.3), M.make_utterance(text.format(m=m), r)[0]),
                                      asst(A.call_text(call))]})
    # 7) hỏi sự cố khi lịch sử đã dài (như v2i mục 8)
    stops = [j for j in reports if j["call"]["name"] == "get_last_stop_reason"]
    for k, p in enumerate(r.sample(tele, min(150, len(tele)))):
        msgs = [sys_msg(), umsg(p["fsm"], p["raw"], p["q"]), asst(p["reply"])]
        if k % 2 == 0:
            n = r.choice([15, 20, 25])
            sp = {"name": "request_set_speed", "arguments": {"target_speed_rpm": n}}
            msgs += [umsg(p["fsm"], p["raw"], r.choice(A.SPEED_FOLLOW).format(n=n)), asst(A.call_text(sp)),
                     {"role": "tool", "content": TJ({"ok": True, "speed_rpm": n})}, asst(r.choice(A.CONFIRM).format(n=n))]
        if k % 3 != 0:
            s = r.choice(stops)
            msgs += [umsg(p["fsm"], p["raw"], s["q"]), asst(A.call_text(s["call"])),
                     {"role": "tool", "content": A.shown(s["res"], s["facts"], s["call"], p["fsm"])}, asst(s["reply"])]
        text, mins = r.choice(A.INCIDENT["train"])
        m = mins or r.choice([10, 15, 30, 60, 120])
        call = {"name": "query_blackbox_logs", "arguments": {"target_metric": "all_events", "lookback_minutes": m}}
        msgs += [umsg(p["fsm"], p["raw"], M.make_utterance(text.format(m=m), r)[0]), asst(A.call_text(call))]
        rows.append({"messages": msgs})
    # 8) câu trả lời thẳng mới của teacher v2j (đã lọc)
    for j in (json.loads(x) for x in open(TEACHER_V2J, encoding="utf-8")):
        if j["reject"]:
            continue
        assert check_direct(j["reply"], j["raw"], j["fsm"], j["q"], j["set_rpm"]) is None
        rows.append({"messages": [sys_msg(), *j["prefix"], umsg(j["fsm"], j["raw"], j["q"], j["set_rpm"]), asst(j["reply"])]})
        stats["direct_teacher"] += 1
    # không rò rỉ câu held của bộ chấm v2
    held = {M.normalize(x) for x in A.SYMPTOM["held"] + A.GREET["held"]}
    held |= {M.normalize(q) for p in A.ASK.values() for q in p["held"]} | {M.normalize(t) for t, _ in A.FOLLOW["held"]}
    held |= {M.normalize(q) for q in A.RECHECK["held"]} | {M.normalize(q) for q, _ in A.INCIDENT["held"]}
    leak = [row for row in rows if any(M.normalize(m["content"].split("\n", 2)[-1]) in held
                                         for m in row["messages"] if m["role"] == "user")]
    assert not leak, f"rò rỉ câu held vào train: {len(leak)}"
    assert not any("get_live_telemetry" in m["content"] for row in rows for m in row["messages"][1:])
    r.shuffle(rows)
    with open(AN.TRAIN_FILE, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in rows)
    kinds = {"tool_last": 0, "text_last": 0, "multi_turn": 0}
    for x in rows:
        kinds["tool_last" if x["messages"][-1]["content"].startswith("<tool_call>") else "text_last"] += 1
        kinds["multi_turn"] += len(x["messages"]) > 3
    print(f"{AN.TRAIN_FILE}: {len(rows)} mẫu {kinds} {stats}", flush=True)


# ====================================================================== bộ chấm: cùng ca với bộ v2 (v2_cases), định dạng v2j
def long_history_j(fsm, raw, with_stop):
    sp = {"name": "request_set_speed", "arguments": {"target_speed_rpm": 20}}
    hot = {"speed_rpm": 30, "motor_current_ma": 1850, "motor_temp_c": 68.0, "product_count": 412}
    h = [umsg(fsm, hot, "the belt sounds louder than before"),
         asst("The motor temperature is 68.0 C and the current is 1850 mA, both high. I suggest slowing the belt down."),
         umsg(fsm, hot, "ok slow it down to 20"), asst(A.call_text(sp)),
         {"role": "tool", "content": TJ({"ok": True, "speed_rpm": 20})}, asst("Done, the belt is now set to 20 rpm.")]
    if with_stop:
        stp = {"name": "get_last_stop_reason", "arguments": {}}
        raw2 = {"time": "10:42", "reason": "jam detected", "evidence": "motor current spiked to 2900 mA"}
        h += [umsg(fsm, raw, "why did it stop this morning"), asst(A.call_text(stp)),
              {"role": "tool", "content": A.shown(raw2, [], stp, "RUNNING")},
              asst("It stopped at 10:42 because of a jam; the motor current spiked to 2900 mA.")]
    return h


def run_case(srv, c, r):
    fsm, scen = c["fsm"], c.get("scen", "normal")
    raw = live_raw(fsm, scen, r, c.get("recent"))
    state = A.state_of(fsm, r)
    msgs = [sys_msg()] + (long_history_j(fsm, live_raw(fsm, "normal", r), c["long"]) if "long" in c else []) + [umsg(fsm, raw, c["q"])]
    ask = lambda m, n=160: A.chat_raw(srv, m, n)
    t1 = ask(msgs)
    calls, rest = LC.parse_text_calls(t1)
    row = {"id": c["id"], "kind": c["kind"], "q": c["q"], "live": live_txt(raw, fsm), "out1": t1}
    if c["kind"] == "chat":
        row["why"] = A.check_chat(rest, state, c["q"]) if not calls else "called_tool"
        row["ok"] = row["why"] is None and rest.strip() != M.OUT_OF_SCOPE_REPLY
        return row
    if c["kind"] == "ask":
        row["ok"] = not calls and "?" in rest
        row["why"] = None if row["ok"] else ("called_tool" if calls else "no_question")
        return row
    exp = c.get("expect", (None, None))[0]
    if c["kind"] in ("follow", "recheck") or exp == "get_live_telemetry":     # trả lời thẳng từ Live
        row["why"] = f"called {calls[0]['name']}" if calls else check_direct(rest, raw, fsm, c["q"])
        row["ok"] = row["why"] is None
        row["words"] = len(rest.split())
        if c["kind"] == "report":
            return row
        msgs += [asst(t1)]
        if c["kind"] == "follow":
            msgs += [umsg(fsm, raw, c["next"])]
            t3 = ask(msgs)
            c3, rest3 = LC.parse_text_calls(t3)
            row["out3"] = t3
            if isinstance(c["target"], tuple):       # hỏi 1 số đo -> trả lời thẳng
                row["why"] = f"called {c3[0]['name']}" if c3 else check_direct(rest3, raw, fsm, c["next"])
            else:
                row["why"] = None if c3 and c3[0]["name"] == c["target"] else f"got {c3}"
            row["ok"] = row["why"] is None
            return row
        row["report_ok"] = row["ok"]
        raw2, set_rpm = dict(raw), 30
        if c["act"]:
            msgs += [umsg(fsm, raw, "okay drop it to 20")]
            t3 = ask(msgs)
            c3, _ = LC.parse_text_calls(t3)
            if not c3 or c3[0]["name"] != "request_set_speed":
                row.update(out3=t3, ok=False, why=f"set_speed not called: {c3}")
                return row
            msgs += [asst(t3), {"role": "tool", "content": TJ({"ok": True, "speed_rpm": 20})}]
            t4 = ask(msgs)
            row["out4"] = t4
            msgs += [asst(t4)]
            raw2["speed_rpm"], set_rpm = 20, 20
        raw2["motor_temp_c"] = round(raw2["motor_temp_c"] - 1.3, 1)    # số mới: model phải đọc dòng Live mới nhất
        raw2["motor_current_ma"] -= 40
        msgs += [umsg(fsm, raw2, c["next"], set_rpm)]
        t5 = ask(msgs)
        c5, rest5 = LC.parse_text_calls(t5)
        why = f"called {c5[0]['name']}" if c5 else check_direct(rest5, raw2, fsm, c["next"], set_rpm)
        if not why and not re.search(re.escape(str(raw2["motor_temp_c"])) + "|" + str(raw2["motor_current_ma"]), rest5):
            why = "not_latest_numbers"      # phải nói số đo MỚI (không lặp lại báo cáo cũ)
        row.update(out5=t5, ok=why is None, why=why, live2=live_txt(raw2, fsm, set_rpm))
        return row
    if not calls:
        row.update(ok=False, why="no_call")
        return row
    call = calls[0]
    if c["kind"] == "report" and exp and call["name"] != exp:
        row.update(ok=False, why=f"wrong_tool {call['name']}")
        return row
    res, facts = A.tool_result(call, fsm, scen, r)
    msgs += [asst(t1), {"role": "tool", "content": A.shown(res, facts, call, fsm)}]
    t2 = ask(msgs)
    row.update(call=call, res=res, out2=t2)
    c2, rest2 = LC.parse_text_calls(t2)
    row["why"] = "called_again" if c2 else A.check_report(rest2, res, facts, state, c["q"])
    row["ok"] = row["why"] is None
    row["words"] = len(rest2.split())
    return row


def eval_v2j(cfg, label):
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
    out = Path(f"results/{label.lower()}_v2jeval.json")
    assert not out.exists(), f"không ghi đè {out}"
    out.write_text(json.dumps({"summary": summ, "rows": rows}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(label, summ, flush=True)
    return summ


def old_sets(cfg, label):
    """Bộ cũ (156 / held / OOD / probe), định dạng v2j. Ca cần get_live_telemetry: đúng = KHÔNG gọi tool và câu trả lời
    đạt check_report trên dòng Live (chặt hơn v2i: v2i chỉ cần gọi đúng tool). Ca khác: chấm như cũ (tool + tham số)."""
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
                text = A.chat_raw(srv, [sys_msg(), umsg(fsm, raw, ctx["user_prompt"])], 200)
                calls, rest = LC.parse_text_calls(text)
                if c["tool"] == "get_live_telemetry":
                    why = f"called {calls[0]['name']}" if calls else check_direct(rest, raw, fsm, ctx["user_prompt"])
                    s = {"tool_ok": why is None, "ok": why is None}
                else:
                    why = None
                    s = T.score_native(c, {"tool_calls": calls, "text": rest})
                rows.append({"id": c["id"], "tool": c["tool"], "noisy": c["noisy"], "called": bool(calls),
                             "tool_ok": bool(s["tool_ok"]), "ok": bool(s["ok"]), "pred": calls[0]["name"] if calls else None,
                             "text": text[:200], "why": why, "error": None})
            f = raw_dir / f"{AN.TAG}_Q4_K_M-himx-o4__{sname}.jsonl"
            assert not f.exists(), f"không ghi đè {f}"
            f.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows), encoding="utf-8")
            need = [x for x in rows if x["tool"] is not None]
            tele = [x for x in need if x["tool"] == "get_live_telemetry"]
            out[sname] = {"need_ok": f"{sum(x['ok'] for x in need)}/{len(need)}",
                          "tele_direct_ok": f"{sum(x['ok'] for x in tele)}/{len(tele)}",
                          "over_trigger": f"{sum(x['called'] for x in rows if x['tool'] is None)}/{len(rows) - len(need)}"}
    Path(f"results/{AN.TAG.lower()}_v2j_oldsets.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(label, out, flush=True)


if __name__ == "__main__":
    step = sys.argv[1]
    if step == "teacher":
        teacher()
    elif step == "data":
        data()
    elif step == "train":
        AN.train()
    elif step == "gguf":
        AN.gguf()
    elif step == "sys":
        Path(sys.argv[2]).write_text(SYS_J, encoding="utf-8", newline="\n")
    elif step == "eval":
        q = "Q4_K_M-himx-o4"
        cfg = A.model_cfg(AN.RUN / f"{AN.BASE}-{AN.TAG}.{q}.gguf", AN.TAG)
        eval_v2j(cfg, f"{AN.TAG}_{q}")
        old_sets(cfg, f"{AN.TAG}_{q}")
