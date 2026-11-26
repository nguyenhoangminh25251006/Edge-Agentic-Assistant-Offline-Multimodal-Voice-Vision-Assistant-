"""Đo trên Pi: một vòng hỏi dữ liệu đầy đủ (gọi tool -> nhận kết quả -> model tự báo cáo bằng lời).

  python3 report_latency.py <label> <model.gguf> <out.jsonl>
Cờ server giống run7 (Q3cq8): -c 2048 -np 1 -cram 0 -fa on -ctk q8_0 -ctv q8_0 --jinja -t 4.
Mỗi lượt: gửi 1 câu khác trước (đẩy câu hỏi khỏi cache, chỉ còn system prompt được cache, giống dùng thật),
rồi lượt 1 (gọi tool, không stream) và lượt 2 (báo cáo, stream: đo thời gian đến chữ đầu tiên).
Kết quả tool giả lập theo đúng metric model hỏi.
"""
import json
import subprocess
import sys
import time
import urllib.request

LABEL, MODEL, OUT = sys.argv[1:4]
PAY = json.load(open("/home/hminh/ab_pi_payloads_v5.json"))["Q3c"]["warm"]
SYS = PAY["messages"][0]["content"]
STATE = PAY["messages"][1]["content"].split("\n")[0]
Q = "The belt was running fine earlier, but now it sounds different. Can you check?"
FILLER = "How many products did we make in the last hour?"
SCEN = {  # A: dòng điện + nhiệt độ cao bất thường so với State (1200 mA, 40 C); N: bình thường
    "A": {"speed_rpm": 30, "motor_current_ma": 1850, "motor_temp_c": 68.0, "product_count": 412},
    "N": {"speed_rpm": 30, "motor_current_ma": 1210, "motor_temp_c": 41.0, "product_count": 412},
}
KEYS = {"speed": ["speed_rpm"], "current": ["motor_current_ma"], "temperature": ["motor_temp_c"],
        "product_count": ["product_count"]}
URL = "http://127.0.0.1:8080/v1/chat/completions"
BASE = {"temperature": 0, "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": False}}


def post(body):
    req = urllib.request.Request(URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=900)


def user(q):
    return {"role": "user", "content": f"{STATE}\n{q} /no_think"}


def tool_result(text, scen):
    import re
    m = re.search(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text, re.S)
    if not m:
        return None, None
    call = json.loads(m.group(1))
    metric = (call.get("arguments") or {}).get("metric", "all")
    data = SCEN[scen]
    res = {k: data[k] for k in KEYS.get(metric, list(data))}
    return call, res


def temp():
    return float(subprocess.run(["vcgencmd", "measure_temp"], capture_output=True, text=True).stdout.split("=")[1][:-3])


srv = subprocess.Popen(["/home/hminh/llama/build/bin/llama-server", "-m", MODEL, "-c", "2048", "-np", "1", "-cram", "0",
                        "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "--jinja", "-t", "4",
                        "--host", "127.0.0.1", "--port", "8080"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
out = open(OUT, "a")
try:
    for _ in range(300):
        try:
            urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=2)
            break
        except Exception:
            time.sleep(1)
    t = time.time()
    post({**BASE, "max_tokens": 60, "messages": [{"role": "system", "content": SYS}, user(FILLER)]}).read()
    out.write(json.dumps({"label": LABEL, "kind": "warm", "s": round(time.time() - t, 1)}) + "\n"); out.flush()
    for rep, scen in enumerate(["A", "A", "A", "N"]):
        while temp() > 65:
            time.sleep(10)
        post({**BASE, "max_tokens": 60, "messages": [{"role": "system", "content": SYS}, user(FILLER)]}).read()
        msgs = [{"role": "system", "content": SYS}, user(Q)]
        t0 = time.time()
        d1 = json.loads(post({**BASE, "max_tokens": 200, "messages": msgs}).read())
        t1 = time.time() - t0
        text1 = d1["choices"][0]["message"]["content"] or ""
        call, res = tool_result(text1, scen)
        row = {"label": LABEL, "kind": "rep", "rep": rep, "scen": scen, "t_call_s": round(t1, 1),
               "call_timings": d1.get("timings"), "out1": text1, "tool_result": res, "temp_c": temp()}
        if call:
            msgs2 = msgs + [{"role": "assistant", "content": text1},
                            {"role": "tool", "content": json.dumps(res)}]
            t0 = time.time()
            first, parts, timings = None, [], None
            for line in post({**BASE, "max_tokens": 150, "stream": True, "messages": msgs2}):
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
            row.update({"t_first_word_s": round(first, 1) if first else None, "t_report_s": round(time.time() - t0, 1),
                        "report_timings": timings, "out2": "".join(parts)})
        out.write(json.dumps(row, ensure_ascii=False) + "\n"); out.flush()
        print(json.dumps({k: row.get(k) for k in ("rep", "scen", "t_call_s", "t_first_word_s", "t_report_s", "out1", "out2")},
                         ensure_ascii=False), flush=True)
finally:
    srv.terminate()
    srv.wait(30)
