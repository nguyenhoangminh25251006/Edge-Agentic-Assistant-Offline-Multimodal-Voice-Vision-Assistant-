"""Trợ lý băng tải chạy trên Pi: chat như llama-cli nhưng ĐỦ VÒNG trợ lý.

  python3 pi_assistant.py        (mặc định: model v2i s1 + backend tóm tắt sự thật, dạng gọn, template sửa cache, -fa off -ctk q8_0 -ctv f16)
  python3 pi_assistant.py --no-facts --model ~/models/v2/Qwen3-0.6B-Q3v2gs1.Q4_K_M-himx-o4.gguf   (model v2g)
  python3 pi_assistant.py --no-facts --no-compact --model ~/models/v2/Qwen3-0.6B-Q3v2es0.Q4_K_M-himx-o4.gguf   (model v2e trở về trước)

Trước khi hỏi model: luật nguy hiểm (người gặp nguy + "stop") -> dừng băng NGAY (0 s), không đợi model.

Mỗi câu: model trả lời / hỏi lại / gọi tool. Nếu gọi tool:
  1. ngay khi model bắt đầu viết <tool_call> -> in câu đệm "[say] One moment, checking." (TTS nói được luôn);
     lệnh dừng chạy ngay khi model viết xong tên tool
  2. lời gọi đi qua tool_guard (luật an toàn) rồi chạy trên MÁY GIẢ LẬP (FSM đơn giản: kẹt/quá nhiệt thì từ chối đổi tốc độ)
  3. kết quả (kèm "alerts" theo ngưỡng) đưa lại cho model -> model báo cáo bằng lời, in từng chữ khi sinh
     --facts (v2i): backend_facts.py tóm tắt sự thật trước (status / issues / sự cố đã xử lý chưa), model chỉ diễn đạt
  --autofill: khi model viết xong tên tool không có tham số, hoặc đóng xong JSON lời gọi, chương trình cắt model và
     tự viết nốt phần còn lại (cùng chữ model sẽ viết) -> bớt vài token sinh chậm
  --live (v2j): dòng "Live: {...}" (số đo hiện tại, backend đã chấm) đi kèm mỗi câu -> hỏi tình trạng trả lời thẳng,
     không gọi tool. Lúc rảnh chương trình đọc sẵn (prewarm) phần prompt có trước câu hỏi; lịch sử xoá sau mỗi lượt
     trừ khi trợ lý vừa hỏi lại. Dùng với --sys ~/sys_v2j.txt và model v2j.
  --ctx (v2k): dòng Live có thêm "last_hour" (nhật ký 60 phút, backend đã đếm) và "last_stop" -> hỏi vì sao dừng / sự cố
     gần đây cũng trả lời thẳng; kết quả query_blackbox_logs có "incidents". Dùng với model v2k, --sys ~/sys_v2k.txt,
     --template ~/qwen3_compact.jinja.
Lệnh: /scen normal|hot|current|both|slow  (đổi số liệu cảm biến)   /state RUNNING|IDLE|JAMMED|OVERTEMP
      /clear (xoá lịch sử)   /crash (thử: dừng server của chương trình này)   /exit
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import short_calls as SC          # v2kc --short
except ImportError:
    SC = None
try:
    import backend_facts as BF
except ImportError:
    BF = None
try:
    from tool_guard import guard
except ImportError:                       # chạy được cả khi chưa chép tool_guard.py
    def guard(text, state, call):
        return call, None

HOME = os.path.expanduser("~")
ap = argparse.ArgumentParser()
ap.add_argument("--model", default=f"{HOME}/models/v2/Qwen3-0.6B-Q3v2js1-v32k.Q4_K_M-himx-o4.gguf")  # v2j s1, vocab trimmed (trim_vocab.py)
ap.add_argument("--sys", default=f"{HOME}/sys_v2j.txt")
ap.add_argument("--template", default=f"{HOME}/qwen3_cachefix.jinja")
ap.add_argument("--port", default="8080")
ap.add_argument("--kv", default="-fa off -ctk q8_0 -ctv f16",
                help="attention/KV flags. Pi 3B llama-bench, depth 576: this = pp 8.5 / tg 4.1 tok/s; "
                     "'-fa on -ctk q8_0 -ctv q8_0' (old) = 6.2 / 3.85 (results_pi/bench_v2_depth2.log)")
ap.add_argument("--compact", action=argparse.BooleanOptionalAction, default=True, help="v2f: 'State: RUNNING', no /no_think, JSON without spaces")
ap.add_argument("--facts", action=argparse.BooleanOptionalAction, default=True,
                help="v2i: tool results go through backend_facts.summarize (use --no-facts for v2g and older)")
ap.add_argument("--autofill", action=argparse.BooleanOptionalAction, default=True,
                help="cut the model once the tool call is decided and write the rest of the call ourselves")
ap.add_argument("--jump", action=argparse.BooleanOptionalAction, default=True,
                help="once the tool name is known, write the fixed part of the call ourselves (read, not generated)")
ap.add_argument("--live", action=argparse.BooleanOptionalAction, default=True,
                help="v2j: live readings in every user message, prewarm while idle, history cleared after each turn")
ap.add_argument("--ctx", action=argparse.BooleanOptionalAction, default=False,
                help="v2k: last stop + last-hour log (counted) in the Live line; counted log tool results")
ap.add_argument("--short", action=argparse.BooleanOptionalAction, default=False,
                help="v2kc: short tool calls '<tool_call>speed 20</tool_call>' (short_calls.py); no --jump/--autofill needed")
ap.add_argument("--max-depth", type=int, default=800,
                help="clear history when the KV holds more tokens than this (0 = old rule: 3500 chars). "
                     "Pi 3B: prefill 10.9 tok/s at depth 0 but 4.9 tok/s at depth 768")
ap.add_argument("--short-names", default="1", help="short_calls variant: 1 = v2kc, 2 = v2kd (quality/production/acknowledge)")
args = ap.parse_args()
if args.short:
    SC.set_variant(args.short_names)
URL =f"http://127.0.0.1:{args.port}"
SYS = open(args.sys).read()
NO_THINK = "" if args.compact else " /no_think"
TJ = (lambda o: json.dumps(o, separators=(",", ":"))) if args.compact else json.dumps
GUARD_REPLY = {   # luật chặn lời gọi -> câu nói (không im lặng, không đoán)
    "restart_without_start_words": "I won't start the belt without a clear request. If you want it restarted, say restart.",
}
STOP_RE = re.compile(r'"name"\s*:\s*"request_line_stop"|<tool_call>\s*stop\b')
SORRY = "Sorry, I had a problem with that. Could you say it again?"
CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)

# ------------------------------------------------------------------ máy giả lập
BASE = {"RUNNING": (30, 1200, 40.0), "JAMMED": (0, 2900, 48.0), "OVERTEMP": (0, 600, 82.0), "IDLE": (0, 100, 30.0)}
M = {"state": "RUNNING", "set_rpm": 30, "scen": "normal", "count": 412, "led": "green solid",
     "log": [{"time": "10:42", "event": "jam detected"}, {"time": "10:47", "event": "jam cleared"}],
     "recent": None, "jam_at": None,
     "stop": {"time": "10:42", "reason": "jam detected", "evidence": "motor current spiked to 2900 mA"}}   # v2k --ctx
NO_ARG = {"get_last_stop_reason", "acknowledge_alarm"}
NAME_RE = re.compile(r'<tool_call>\s*\{"name":\s*"(\w+)"')
# --jump: phần cố định của lời gọi (đúng thứ tự khoá và dấu cách như lúc train, json.dumps mặc định) tới giá trị đầu tiên
TOOL_NAMES = ["query_blackbox_logs", "request_line_restart", "trigger_audio_alarm", "get_live_telemetry", "get_last_stop_reason",
              "request_line_stop", "get_production_stats", "get_inspection_summary", "request_set_speed", "acknowledge_alarm",
              "set_led_indicator"]
ARG_HEAD = {"request_set_speed": '{"target_speed_rpm": ', "request_line_restart": '{"target_speed_rpm": ',
            "request_line_stop": '{"reason": "', "set_led_indicator": '{"color": "', "trigger_audio_alarm": '{"alarm_code": "',
            "query_blackbox_logs": '{"target_metric": "', "get_production_stats": '{"period": "',
            "get_inspection_summary": '{"period": "', "get_live_telemetry": '{"metric": "'}
PART_RE = re.compile(r'^\s*<tool_call>\s*\{"name": "(\w*)("?)$')
JUMP = "\x00JUMP"


def post(path, body):
    req = urllib.request.Request(URL + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=900).read())


def continue_call(msgs, partial):
    """--jump: prompt (đúng template server dùng) + phần lời gọi đã có -> model chỉ viết tiếp giá trị và đóng lời gọi.
    Phần đầu trùng cache (prompt + chữ model vừa sinh) nên server chỉ đọc thêm phần viết sẵn."""
    p = post("/apply-template", {"messages": msgs, "chat_template_kwargs": {"enable_thinking": False}})["prompt"]
    r = post("/completion", {"prompt": p + partial, "n_predict": 48, "temperature": 0, "cache_prompt": True,
                             "stop": ["</tool_call>"]})
    return partial + r["content"].rstrip() + "\n</tool_call>", r.get("timings")


def live():
    sp, cur, t = BASE[M["state"]]
    if M["state"] == "RUNNING":
        sp = M["set_rpm"]
        cur = 1200 + (M["set_rpm"] - 30) * 15
        if M["scen"] in ("hot", "both"):
            t = 68.0
        if M["scen"] in ("current", "both"):
            cur = 1850
        if M["scen"] == "slow":
            sp = M["set_rpm"] - 7
    return {"speed_rpm": sp, "motor_current_ma": cur, "motor_temp_c": t, "product_count": M["count"]}


def state_line():
    """Dòng State = trạng thái FSM, đúng như lúc train (số mặc định của trạng thái đó). Số đo THẬT chỉ có qua tool
    get_live_telemetry: lúc train dòng State không bao giờ chứa số bất thường, nên đưa số thật vào đây là lệch phân phối."""
    sp, cur, t = BASE[M["state"]]
    if args.live:     # v2j: số đo thật, đã qua backend (cùng bản tóm tắt với kết quả get_live_telemetry của v2i)
        raw = live()
        if args.ctx:   # v2k: nhật ký (máy giả lập: toàn bộ nhật ký coi như trong 60 phút qua) + lần dừng gần nhất
            raw.update(_log=list(M["log"]), _stop=M["stop"])
            return f"State: {M['state']}\nLive: {TJ(BF.live_k(raw, M['state'], M['set_rpm']))}"
        if M["recent"]:
            raw["_recent"] = M["recent"]
        return f"State: {M['state']}\nLive: {TJ(BF.telemetry(raw, M['state'], M['set_rpm']))}"
    if args.compact:
        return "State: " + M["state"]
    return "State: " + json.dumps({"state": M["state"], "speed_rpm": sp, "motor_current_ma": cur, "motor_temp_c": t},
                                  separators=(",", ":"))


def alerts(res):
    al = []
    if res.get("motor_temp_c", 0) >= 55:
        al.append("temperature high")
    if M["state"] == "RUNNING" and res.get("motor_current_ma", 0) >= 1550:
        al.append("current high")
    if M["state"] == "RUNNING" and "speed_rpm" in res and res["speed_rpm"] < M["set_rpm"] - 3:
        al.append("speed low")
    if M["state"] in ("JAMMED", "OVERTEMP"):
        al.append("line " + ("jammed" if M["state"] == "JAMMED" else "overtemperature"))
    return al


def run_tool(call):
    n, a = call["name"], call.get("arguments") or {}
    if n == "get_live_telemetry":
        keys = {"speed": ["speed_rpm"], "current": ["motor_current_ma"], "temperature": ["motor_temp_c"],
                "product_count": ["product_count"]}.get(a.get("metric", "all"))
        v = live()
        res = {k: v[k] for k in keys} if keys else v
    elif n == "query_blackbox_logs":
        res = {"window_minutes": a.get("lookback_minutes", 30), "events": list(M["log"])}
    elif n == "get_last_stop_reason":
        res = {"time": "10:42", "reason": "jam detected", "evidence": "motor current spiked to 2900 mA"}
    elif n == "get_production_stats":
        res = {"period": a.get("period", "today"), "products": M["count"], "per_hour": 103, "jams": 1}
    elif n == "get_inspection_summary":
        res = {"period": a.get("period", "today"), "inspected": M["count"], "defects": 4, "defect_rate_pct": 1.0}
    elif n == "request_set_speed":
        if M["state"] != "RUNNING":
            res = {"ok": False, "error": f"belt is not running (state {M['state']}), use restart instead"}
        else:
            M["set_rpm"] = a.get("target_speed_rpm", M["set_rpm"])
            res = {"ok": True, "speed_rpm": M["set_rpm"]}
    elif n == "request_line_restart":
        if M["state"] in ("JAMMED", "OVERTEMP"):
            res = {"ok": False, "error": f"rejected by safety arbiter: line is {M['state']}, clear and acknowledge the alarm first"}
        else:
            M["state"], M["set_rpm"] = "RUNNING", a.get("target_speed_rpm", 30)
            res = {"ok": True, "speed_rpm": M["set_rpm"]}
    elif n == "request_line_stop":
        if args.ctx and M["state"] == "RUNNING":
            now = time.strftime("%H:%M")
            M["log"].append({"time": now, "event": "manual stop"})
            M["stop"] = {"time": now, "reason": "manual stop by operator", "evidence": "stop command from voice"}
        M["state"] = "IDLE" if M["state"] == "RUNNING" else M["state"]
        res = {"ok": True}
    elif n == "acknowledge_alarm":
        if M["state"] == "JAMMED":      # gỡ kẹt -> ghi nhật ký, giữ "sự cố gần đây" cho lần đọc cảm biến sau
            now = time.strftime("%H:%M")
            M["log"].append({"time": now, "event": "jam cleared"})
            M["recent"] = {"type": "jam", "at": M["jam_at"] or now, "cleared_at": now}
        M["state"] = "IDLE" if M["state"] in ("JAMMED", "OVERTEMP") else M["state"]
        res = {"ok": True}
    elif n == "set_led_indicator":
        M["led"] = f"{a.get('color')} {a.get('pattern')}"
        res = {"ok": True}
    else:
        res = {"ok": True}
    if args.facts and BF:
        if n == "get_live_telemetry" and M["recent"] and (a.get("metric", "all") == "all"):
            res["_recent"] = M["recent"]
        return BF.summarize(n, a, res, M["state"], M["set_rpm"], count=args.ctx)
    if n in ("get_live_telemetry",):
        al = alerts(res)
        if al:
            res["alerts"] = al
    return res


# ------------------------------------------------------------------ server
def start_server():
    cmd = [f"{HOME}/llama/build/bin/llama-server", "-m", args.model, "-c", "2048", "-np", "1", "-cram", "0",
           *args.kv.split(), "--jinja", "-t", "4", "--host", "127.0.0.1", "--port", args.port]
    if args.template and os.path.exists(args.template):
        cmd += ["--chat-template-file", args.template]
    log = open(os.path.expanduser("~/llama_server.log"), "a")      # để xem lý do nếu server chết (nối thêm: giữ log lần chết trước)
    log.write(f"\n===== start {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(cmd)}\n")
    log.flush()
    p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(300):
        try:
            urllib.request.urlopen(URL + "/health", timeout=2)
            return p
        except Exception:
            time.sleep(1)
    raise SystemExit("server did not start")


def stream(msgs, on_first=None, on_text=None, cut=None):
    body = {"messages": msgs, "temperature": 0, "max_tokens": 160, "cache_prompt": True, "stream": True,
            "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(URL + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
    t0, text, first, shown, timings, finished = time.time(), "", None, False, None, False
    resp = urllib.request.urlopen(req, timeout=900)
    for line in resp:
        line = line.decode().strip()
        if line == "data: [DONE]":
            finished = True
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        ch = json.loads(line[6:])
        timings = ch.get("timings") or timings
        for c in ch.get("choices", []):
            piece = (c.get("delta") or {}).get("content") or ""
            if not piece:
                continue
            text += piece
            if on_text:
                on_text(text)
            if cut:
                done = cut(text)
                if done is not None:          # lời gọi đã rõ: đóng kết nối (server dừng sinh), tự viết nốt
                    resp.close()
                    return done, first if first is not None else time.time() - t0, time.time() - t0, None
            if first is None and text.strip():
                first = time.time() - t0
                if on_first:
                    on_first(text)
            if not text.lstrip().startswith("<"):          # lời nói: in ngay từng chữ (TTS đọc được luôn)
                if not shown:
                    print("assistant: ", end="", flush=True)
                    shown = True
                print(piece, end="", flush=True)
    if shown:
        print()
    if not finished:                # luồng đóng trước "[DONE]": server chết giữa câu (đã gặp 1 lần trên Pi ở 1400 MHz)
        raise RuntimeError("reply stream closed before [DONE]")
    return text, first, time.time() - t0, timings


def warm():
    """Đọc sẵn system prompt vào cache (~40 s trên Pi 3B) để câu hỏi đầu tiên không phải chờ."""
    stream([{"role": "system", "content": SYS}, {"role": "user", "content": state_line() + "\nhello" + NO_THINK}])


def prewarm(hist):
    """v2j, lúc rảnh (người dùng chưa nói): đọc sẵn system + lịch sử + "State/Live" vào KV. Khi có câu hỏi, server dùng lại
    phần đầu giống hệt này và chỉ còn đọc các token của câu hỏi. -> (giây, số token vừa đọc)."""
    if not args.live:
        return None
    body = {"messages": [{"role": "system", "content": SYS}] + hist + [{"role": "user", "content": state_line() + "\n"}],
            "temperature": 0, "max_tokens": 1, "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": False}}
    t = time.time()
    req = urllib.request.Request(URL + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
    tim = json.loads(urllib.request.urlopen(req, timeout=900).read()).get("timings") or {}
    dt = time.time() - t
    print(f"   (prewarm while idle: {dt:.1f} s, {tim.get('prompt_n')} new prompt tokens)", flush=True)
    return dt, tim.get("prompt_n")


def main():
    print("starting llama-server (warm-up ~40 s on Pi 3B)...", flush=True)
    srv = [start_server()]

    def revive():
        """Server chết -> khởi động lại + đọc sẵn system prompt. True nếu đã phải khởi động lại."""
        if srv[0].poll() is None:
            return False
        print(f"[error] llama-server exited (code {srv[0].poll()}), restarting...", flush=True)
        srv[0] = start_server()
        warm()
        return True

    def safe_stream(*a):
        """Server chết / mất kết nối -> khởi động lại server rồi chạy lại lượt model này một lần (chưa có tool nào
        được thực thi trong lúc model đang viết, nên chạy lại là an toàn). Vẫn hỏng -> None."""
        for attempt in (0, 1):
            try:
                return stream(*a)
            except Exception as ex:  # noqa: BLE001
                time.sleep(0.5)                       # để tiến trình server chết hẳn trước khi kiểm tra
                print(f"\n[error] {type(ex).__name__}: {ex} (server alive: {srv[0].poll() is None})", flush=True)
                if not revive() or attempt:
                    return None
                print("[retry] same turn after restart", flush=True)
        return None
    t = time.time()
    warm()
    print(f"ready (warm-up {time.time() - t:.1f} s). Type a message, /help for commands.\n")
    hist = []
    depth = [0]            # token trong KV sau lượt trước (cache_n + prompt_n + predicted_n)
    idle = [args.live]     # v2j: có thay đổi từ lượt trước -> đọc sẵn prompt trước khi chờ câu tiếp theo
    try:
        while True:
            if idle[0]:
                idle[0] = False
                # v2j: số đo đã nằm trong dòng Live -> lịch sử không cần cho câu sau; chỉ giữ khi trợ lý vừa hỏi lại
                # (lịch sử ngắn = KV ngắn = đọc/sinh nhanh hơn; xoá hẳn thì phần đầu prompt vẫn trùng cache)
                if hist and not hist[-1]["content"].rstrip().endswith("?"):
                    hist = []
                try:
                    prewarm(hist)
                except Exception as ex:  # noqa: BLE001  prewarm hỏng không được làm hỏng lượt sau
                    print(f"[prewarm error] {type(ex).__name__}: {ex}", flush=True)
                    if revive():
                        prewarm(hist)
            try:
                q = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not q:
                continue
            if q in ("/exit", "/quit"):
                break
            if q == "/clear":
                hist = []
                print("(history cleared)")
                idle[0] = args.live
                continue
            if q.startswith("/scen "):
                M["scen"] = q.split()[1]
                print(f"(sensor scenario = {M['scen']})")
                idle[0] = args.live
                continue
            if q.startswith("/state "):
                M["state"] = q.split()[1].upper()
                if M["state"] == "JAMMED":
                    M["jam_at"] = time.strftime("%H:%M")
                    M["log"].append({"time": M["jam_at"], "event": "jam detected"})
                    M["stop"] = {"time": M["jam_at"], "reason": "jam detected", "evidence": "motor current spiked to 2900 mA"}
                if M["state"] == "OVERTEMP" and args.ctx:
                    now = time.strftime("%H:%M")
                    M["log"].append({"time": now, "event": "overtemperature warning"})
                    M["stop"] = {"time": now, "reason": "overtemperature", "evidence": "motor reached 82 C"}
                print(f"(machine state = {M['state']})")
                idle[0] = args.live
                continue
            if q == "/crash":     # thử khả năng tự hồi phục: dừng đúng server do chương trình này mở
                srv[0].terminate()
                srv[0].wait(30)
                print("(test: llama-server stopped)")
                continue
            if q == "/help":
                print(__doc__)
                continue
            t_q = time.time()
            idle[0] = args.live
            pre, why0 = guard(q, {"state": M["state"]}, None)
            if why0 == "danger_force_stop":
                res = run_tool(pre)
                print(f"[guard] {why0}: belt stopped at {time.time() - t_q:.2f} s (before the model) -> {TJ(res)}")
                reply = "Stopping the belt now. Please check the person and use the e-stop if needed."
                print("assistant:", reply)
                hist += [{"role": "user", "content": f"{state_line()}\n{q}{NO_THINK}"},
                         {"role": "assistant", "content": SC.to_short(pre) if args.short else
                          "<tool_call>\n" + json.dumps(pre) + "\n</tool_call>"},
                         {"role": "tool", "content": TJ(res)}, {"role": "assistant", "content": reply}]
                continue
            # Lịch sử chỉ NỐI THÊM (template sửa cache -> mỗi lượt chỉ đọc phần mới). Cắt bớt lịch sử sẽ làm lệch
            # cache và phải đọc lại hết, nên khi lịch sử dài (~900 token, KV dài làm Qwen3 chậm) thì xoá hẳn.
            if (depth[0] > args.max_depth) if args.max_depth else sum(len(h["content"]) for h in hist) > 3500:
                hist = []
                print(f"(history reset: too long, KV depth {depth[0]})")
            hist.append({"role": "user", "content": f"{state_line()}\n{q}{NO_THINK}"})
            msgs = [{"role": "system", "content": SYS}] + hist
            filler = {}

            def say_filler(text):
                if text.lstrip().startswith("<"):
                    filler["t"] = time.time() - t_q
                    print(f"[say] One moment, checking.   (at {filler['t']:.1f} s)", flush=True)

            early = {}

            def stop_early(text):
                if "res" not in early and STOP_RE.search(text):
                    ok, _ = guard(q, {"state": M["state"]}, {"name": "request_line_stop", "arguments": {}})
                    if ok:
                        early["res"] = run_tool({"name": "request_line_stop", "arguments": {"reason": "operator request"}})
                        early["t"] = time.time() - t_q
                        print(f"[stop] belt stopped at {early['t']:.1f} s (as soon as the tool name was written)", flush=True)

            def autofill(text):
                """-> chữ đầy đủ của lời gọi (đúng định dạng model viết) khi đã chắc chắn, None nếu chưa.
                --jump: tên tool đã rõ (tiền tố chỉ khớp 1 tool) -> JUMP + phần đầu lời gọi viết sẵn tới chỗ model
                phải tự chọn giá trị đầu tiên (đọc vào nhanh gấp ~2 lần sinh ra)."""
                if args.short or not args.autofill or not text.lstrip().startswith("<"):
                    return None
                if args.jump:
                    pm = PART_RE.match(text)
                    if pm and pm.group(1):
                        cands = [n for n in TOOL_NAMES if n.startswith(pm.group(1)) and (not pm.group(2) or n == pm.group(1))]
                        if len(cands) == 1:
                            name = cands[0]
                            if name in NO_ARG:
                                return '<tool_call>\n{"name": "' + name + '", "arguments": {}}\n</tool_call>'
                            return JUMP + text[:pm.start(1)] + name + '", "arguments": ' + ARG_HEAD[name]
                        if not cands:
                            return None
                m = NAME_RE.search(text)
                if m and m.group(1) in NO_ARG:
                    return '<tool_call>\n{"name": "' + m.group(1) + '", "arguments": {}}\n</tool_call>'
                # Cắt sau "}}" cho mọi tool đã thử trên Pi 3B: không nhanh hơn (chỉ bớt ~2 token, phải đọc lại) -> bỏ.
                return None

            out = safe_stream(msgs, say_filler, stop_early, autofill)
            if out is not None and out[0].startswith(JUMP):
                partial = out[0][len(JUMP):]
                stop_early(partial)
                print(f"[jump] tool name known at {time.time() - t_q:.1f} s -> writing the fixed part of the call", flush=True)
                try:
                    full, tj_ = continue_call(msgs, partial)
                    out = (full, out[1], time.time() - t_q, tj_)
                except Exception as ex:  # noqa: BLE001
                    print(f"[error] jump continuation: {type(ex).__name__}: {ex}", flush=True)
                    out = None
            if out is None:
                print("assistant:", SORRY)
                hist, depth[0] = [], 0
                continue
            text, first, total, tim1 = out
            if tim1 is not None:
                depth[0] = sum(tim1.get(k, 0) for k in ("cache_n", "prompt_n", "predicted_n"))
            m = (SC.CALL_RE if args.short else CALL_RE).search(text)
            try:
                call = (SC.parse_one(m.group(1)) if args.short else json.loads(m.group(1))) if m else None
                if call is not None and not call.get("name"):
                    call = None
            except ValueError:
                call = None
            if text.lstrip().startswith("<") and not call:      # lời gọi tool hỏng: không im lặng
                print(f"[error] unreadable tool call: {text[:80]!r}")
                print("assistant:", SORRY)
                hist.append({"role": "assistant", "content": SORRY})
                continue
            if not m:
                hist.append({"role": "assistant", "content": text})
                print(f"   ({'first word' if first else 'done'} {first or total:.1f} s, done {total:.1f} s | "
                      f"prompt tokens read {(tim1 or {}).get('prompt_n')} | KV depth {depth[0]})")
                continue
            new, why = guard(q, {"state": M["state"]}, {"name": call["name"], "arguments": call.get("arguments") or {}})
            if why:
                print(f"[guard] {why}: {call['name']} -> {new['name'] if new else 'no tool'}")
            if not new:
                reply = GUARD_REPLY.get(why, "Sorry, I can only help with the conveyor line.")
                if why == "restart_without_start_words" and not re.search(
                        r"\b(belt|line|conveyor|machine|motor|speed|rpm|\d+)\b", q, re.I):
                    reply = "Sorry, I can't help with that. I can monitor and control the conveyor."
                print("assistant:", reply)
                hist.append({"role": "assistant", "content": reply})
                continue
            res = early["res"] if new["name"] == "request_line_stop" and "res" in early else run_tool(new)
            print(f"[tool] {new['name']}({json.dumps(new.get('arguments') or {})}) -> {TJ(res)}")
            hist += [{"role": "assistant", "content": text}, {"role": "tool", "content": TJ(res)}]
            t2 = time.time()
            out2 = safe_stream([{"role": "system", "content": SYS}] + hist)
            if out2 is None:
                print("assistant: Done, but I could not read the result back. Result:", TJ(res))
                hist, depth[0] = [], 0
                continue
            text2, first2, total2, tim2 = out2
            hist.append({"role": "assistant", "content": text2})
            depth[0] = sum((tim2 or {}).get(k, 0) for k in ("cache_n", "prompt_n", "predicted_n"))
            if (SC.CALL_RE if args.short else CALL_RE).search(text2):
                print(f"[model asked for another tool, not run in this demo: {text2[:60]!r}]")
            pn = (tim2 or {}).get("prompt_n")
            first_word = (t2 - t_q) + (first2 or total2)
            print(f"   (filler at {filler.get('t', 0):.1f} s | report first word at {first_word:.1f} s | "
                  f"done {time.time() - t_q:.1f} s | report prompt tokens {pn} | KV depth {depth[0]})")
    finally:
        srv[0].terminate()
        srv[0].wait(30)
        print("bye")


if __name__ == "__main__":
    main()
