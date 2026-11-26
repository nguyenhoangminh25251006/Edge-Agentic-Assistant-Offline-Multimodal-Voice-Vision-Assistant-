"""Đo trên Pi model trợ lý v2: hỏi dữ liệu (gọi tool -> kết quả -> báo cáo), chào, hỏi lại khi thiếu tham số.

  python3 assistant_latency.py <label> <model.gguf> <system_prompt.txt> <out.jsonl>
Cờ server giống run7 (Q3cq8): -c 2048 -np 1 -cram 0 -fa on -ctk q8_0 -ctv q8_0 --jinja -t 4.
Mọi lượt đều STREAM: ghi thời gian đến chữ đầu tiên (lúc TTS bắt đầu nói được) và tổng thời gian.
Trước mỗi câu gửi 1 câu khác để chỉ còn system prompt nằm trong cache (giống dùng thật, không ăn gian cache).
Kết quả tool giả lập theo đúng lời gọi model đưa ra (cùng cách giả lập với assistant_v2.tool_result, số cố định).
"""
import json
import re
import subprocess
import sys
import time
import urllib.request

LABEL, MODEL, SYSF, OUT = sys.argv[1:5]
ALERTS = len(sys.argv) > 5 and sys.argv[5] == "alerts"
SYS = open(SYSF).read()
STATE = 'State: {"state":"RUNNING","speed_rpm":30,"motor_current_ma":1200,"motor_temp_c":40.0}'
FILLER = "How many products did we make in the last hour?"
SCEN = {"A": {"speed_rpm": 30, "motor_current_ma": 1850, "motor_temp_c": 68.0, "product_count": 412},
        "N": {"speed_rpm": 30, "motor_current_ma": 1210, "motor_temp_c": 41.0, "product_count": 412}}
KEYS = {"speed": ["speed_rpm"], "current": ["motor_current_ma"], "temperature": ["motor_temp_c"], "product_count": ["product_count"]}
URL = "http://127.0.0.1:8080/v1/chat/completions"
BASE = {"temperature": 0, "cache_prompt": True, "stream": True, "chat_template_kwargs": {"enable_thinking": False}}
CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def user(q):
    return {"role": "user", "content": f"{STATE}\n{q} /no_think"}


def stream(msgs, n=160):
    req = urllib.request.Request(URL, json.dumps({**BASE, "max_tokens": n, "messages": msgs}).encode(),
                                 {"Content-Type": "application/json"})
    t0, first, parts, timings = time.time(), None, [], None
    for line in urllib.request.urlopen(req, timeout=900):
        line = line.decode().strip()
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        ch = json.loads(line[6:])
        timings = ch.get("timings") or timings
        for c in ch.get("choices", []):
            piece = (c.get("delta") or {}).get("content")
            if piece:
                if first is None and piece.strip():
                    first = time.time() - t0
                parts.append(piece)
    return "".join(parts), (round(first, 1) if first else None), round(time.time() - t0, 1), timings


def temp():
    return float(subprocess.run(["vcgencmd", "measure_temp"], capture_output=True, text=True).stdout.split("=")[1][:-3])


def flush_cache():
    while temp() > 65:
        time.sleep(10)
    stream([{"role": "system", "content": SYS}, user(FILLER)], 40)


srv = subprocess.Popen(["/home/hminh/llama/build/bin/llama-server", "-m", MODEL, "-c", "2048", "-np", "1", "-cram", "0",
                        "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "--jinja", "-t", "4",
                        "--host", "127.0.0.1", "--port", "8080"]
                       + (["--chat-template-file", sys.argv[6]] if len(sys.argv) > 6 else []),   # v2d: qwen3_cachefix.jinja
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
out = open(OUT, "a")
try:
    for _ in range(300):
        try:
            urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=2)
            break
        except Exception:
            time.sleep(1)
    t = time.time()
    stream([{"role": "system", "content": SYS}, user(FILLER)], 40)
    out.write(json.dumps({"label": LABEL, "kind": "warm", "s": round(time.time() - t, 1)}) + "\n"); out.flush()
    plan = [("report", "The belt was running fine earlier, but now it sounds different. Can you check?", s) for s in "AAAN"]
    plan += [("chat", "hi", None), ("chat", "write me a poem about rain", None), ("ask", "change the speed", None)]
    for rep, (kind, q, scen) in enumerate(plan):
        flush_cache()
        msgs = [{"role": "system", "content": SYS}, user(q)]
        text1, first1, total1, tim1 = stream(msgs)
        row = {"label": LABEL, "kind": kind, "rep": rep, "scen": scen, "q": q, "out1": text1, "t1_first": first1,
               "t1_total": total1, "t1_timings": tim1, "temp_c": temp()}
        m = CALL_RE.search(text1)
        if kind == "report" and m:
            call = json.loads(m.group(1))
            metric = (call.get("arguments") or {}).get("metric", "all")
            res = {k: SCEN[scen][k] for k in KEYS.get(metric, list(SCEN[scen]))}
            if ALERTS:   # v2c: cùng ngưỡng với assistant_v2 (nhiệt >= 55 C, dòng >= 1550 mA khi chạy)
                al = (["temperature high"] if res.get("motor_temp_c", 0) >= 55 else []) + \
                     (["current high"] if res.get("motor_current_ma", 0) >= 1550 else [])
                if al:
                    res["alerts"] = al
            msgs += [{"role": "assistant", "content": text1}, {"role": "tool", "content": json.dumps(res)}]
            text2, first2, total2, tim2 = stream(msgs)
            row.update(tool_result=res, out2=text2, t2_first=first2, t2_total=total2, t2_timings=tim2,
                       question_to_first_spoken_word_s=round(total1 + (first2 or total2), 1))
        out.write(json.dumps(row, ensure_ascii=False) + "\n"); out.flush()
        print(json.dumps({k: row.get(k) for k in ("kind", "scen", "t1_first", "t1_total", "t2_first", "t2_total",
                                                  "question_to_first_spoken_word_s", "out1", "out2")}, ensure_ascii=False),
              flush=True)
finally:
    srv.terminate()
    srv.wait(30)
