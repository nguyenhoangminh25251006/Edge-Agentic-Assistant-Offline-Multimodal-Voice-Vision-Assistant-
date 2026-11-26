"""Đo độ trễ llama-server trên Pi theo cấu hình triển khai, CÔNG BẰNG giữa các model / số luồng.

Cấu hình triển khai: bố cục B (system + 11 tool cố định, trạng thái máy ở tin nhắn user),
KV của phần cố định được tính 1 lần rồi lưu file (--slot-save-path), mỗi lần bật server thì nạp lại.

Đảm bảo công bằng:
  - Mọi cấu hình dùng CÙNG cờ server (-c 2048 -np 1 -cram 0 -fa on --jinja), chỉ khác model và -t.
  - CÙNG prompt, cùng thứ tự, temperature 0, thinking tắt (Qwen3) cho các lượt đo chính.
  - Mỗi lượt đo: bật server mới -> nạp KV từ file -> chạy 3 lượt hỏi. Không lượt nào hưởng cache của lượt trước.
  - File KV tạo 1 lần cho mỗi model (KV không phụ thuộc số luồng), dùng chung cho -t 3 và -t 4.
  - 3 vòng; thứ tự các cấu hình XOAY VÒNG mỗi vòng để không cấu hình nào luôn chạy đầu/cuối.
  - Trước mỗi lượt: chờ cờ throttle sạch + nghỉ 20 s; ghi nhiệt độ, xung, throttle.
  - Lượt warm phải lấy được >= 900 token từ cache, nếu không thì đánh dấu cache_miss (không dùng để so sánh).
  - Crash KHÔNG bị bỏ qua: ghi lại và đếm theo cấu hình, rồi chạy lại lượt đó (tối đa 3 lần).

Chạy trên Pi: python3 server_fair.py <model1> [model2 ...]   (tên file trong ~/models, không có .gguf)
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.expanduser("~"))
import server_latency as sl  # noqa: E402  (TOOLS, STATES, QUESTIONS, msgs, ask)

HOME = os.path.expanduser("~")
BIN = f"{HOME}/llama/build/bin/llama-server"
SLOTS = f"{HOME}/kvslots"
BASE = "http://127.0.0.1:8080"
COMMON = ["-c", "2048", "-np", "1", "-cram", "0", "-fa", "on", "--jinja", "--slot-save-path", SLOTS,
          "--host", "127.0.0.1", "--port", "8080"]
THREADS = (3, 4)
ROUNDS = 3
TRIES = 3


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout.strip()


def env():
    return {"temp": sh("vcgencmd measure_temp").split("=")[-1], "clk_mhz": int(sh("vcgencmd measure_clock arm").split("=")[-1]) // 10**6,
            "throttled": sh("vcgencmd get_throttled").split("=")[-1]}


def wait_clean():
    for _ in range(120):
        if int(sh("vcgencmd get_throttled").split("=")[-1], 16) & 0x7 == 0:
            break
        time.sleep(1)
    time.sleep(20)


def post(path, body):
    req = urllib.request.Request(BASE + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=1800) as r:
        return json.loads(r.read())


def start(model, threads, label):
    subprocess.run(["pkill", "-x", "llama-server"])
    time.sleep(1)
    log = open(f"{HOME}/fair_{label}.log", "w")
    p = subprocess.Popen([BIN, "-m", f"{HOME}/models/{model}.gguf", "-t", str(threads), *COMMON],
                         stdout=log, stderr=subprocess.STDOUT)
    t0 = time.time()
    while time.time() - t0 < 300:
        try:
            urllib.request.urlopen(BASE + "/health", timeout=2)
            return p, round(time.time() - t0, 1)
        except OSError:
            if p.poll() is not None:
                raise RuntimeError(f"server exit {p.poll()} khi khởi động")
            time.sleep(0.5)
    raise RuntimeError("server khởi động quá 300 s")


def stop(p):
    p.kill()
    p.wait()


def out(**kw):
    print(json.dumps(kw, ensure_ascii=False), flush=True)


def think_arg(model, on=False):
    return on if model.startswith("Qwen3") else None


def prime(model):
    """Tính KV cho system + tool (lượt B đầu tiên) và lưu file. Thử lại nếu crash."""
    crashes = []
    for attempt in range(1, TRIES + 2):
        wait_clean()
        e = env()
        p, boot_s = start(model, 4, f"{model}_prime")
        try:
            r = sl.ask(sl.msgs("B", sl.STATES[0], sl.QUESTIONS[0]), think=think_arg(model))
            s = post("/slots/0?action=save", {"filename": f"{model}.bin"})
            stop(p)
            out(kind="prime", model=model, attempt=attempt, crashes=crashes, boot_s=boot_s, env=e,
                saved_tokens=s.get("n_saved"), save_ms=round(s.get("timings", {}).get("save_ms", 0)), **r)
            return True
        except Exception as ex:  # noqa: BLE001
            time.sleep(1)
            crashes.append(f"{type(ex).__name__} exit={p.poll()}")
            stop(p)
    out(kind="prime", model=model, FAILED=True, crashes=crashes)
    return False


def trial(model, threads, rnd):
    """Server mới -> nạp KV -> 3 lượt hỏi (bố cục B, thinking tắt)."""
    crashes = []
    for attempt in range(1, TRIES + 1):
        wait_clean()
        e = env()
        p, boot_s = start(model, threads, f"{model}_t{threads}")
        rows = []
        try:
            t0 = time.time()
            rs = post("/slots/0?action=restore", {"filename": f"{model}.bin"})
            restore_s = round(time.time() - t0, 2)
            for i in range(3):
                r = sl.ask(sl.msgs("B", sl.STATES[i], sl.QUESTIONS[i]), think=think_arg(model))
                r["cache_miss"] = (r["cache_n"] or 0) < 900
                rows.append({"turn": i + 1, **r})
            stop(p)
            for r in rows:
                out(kind="warm", model=model, threads=threads, round=rnd, attempt=attempt, crashes=crashes,
                    boot_s=boot_s, restore_s=restore_s, restored_tokens=rs.get("n_restored"), env=e, **r)
            return
        except Exception as ex:  # noqa: BLE001
            time.sleep(1)
            crashes.append(f"turn{len(rows) + 1}: {type(ex).__name__} exit={p.poll()}")
            stop(p)
    out(kind="warm", model=model, threads=threads, round=rnd, FAILED=True, crashes=crashes)


def thinking(model):
    """Qwen3: cùng câu hỏi, thinking tắt vs bật (-t 4, sau khi nạp KV). Bật thinking giới hạn 512 token."""
    for attempt in range(1, TRIES + 1):
        wait_clean()
        p, _ = start(model, 4, f"{model}_think")
        try:
            post("/slots/0?action=restore", {"filename": f"{model}.bin"})
            for q in (0, 1):
                m = sl.msgs("B", sl.STATES[q], sl.QUESTIONS[q])
                for on in (False, True):
                    r = sl.ask(m, think=on, max_tokens=512 if on else 128)
                    out(kind="think", model=model, q=q + 1, thinking=on, attempt=attempt, env=env(), **r)
            stop(p)
            return
        except Exception as ex:  # noqa: BLE001
            time.sleep(1)
            out(kind="think", model=model, attempt=attempt, crash=f"{type(ex).__name__} exit={p.poll()}")
            stop(p)


if __name__ == "__main__":
    models = sys.argv[1:]
    os.makedirs(SLOTS, exist_ok=True)
    out(kind="meta", models=models, threads=THREADS, rounds=ROUNDS, flags=COMMON, env=env(),
        date=sh("date -Iseconds"))
    ok = [m for m in models if prime(m)]
    configs = [(m, t) for m in ok for t in THREADS]
    for rnd in range(1, ROUNDS + 1):
        k = (rnd - 1) % len(configs)
        for m, t in configs[k:] + configs[:k]:      # xoay vòng thứ tự
            trial(m, t, rnd)
    for m in ok:
        if m.startswith("Qwen3"):
            thinking(m)
    out(kind="done")
