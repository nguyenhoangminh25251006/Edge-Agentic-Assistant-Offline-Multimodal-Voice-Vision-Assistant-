#!/bin/bash
# Bắt backtrace crash (SIGSEGV/SIGILL) của Qwen3 bố cục C, KV f16 (run7: 6/6 lượt crash; KV q8_0 thì 0 crash).
# llama-server chạy dưới gdb với ĐÚNG cờ của ab_pi_latency.py, gửi lại 50 câu Q3c của payload v5 (2 lượt) cho tới khi crash.
cd ~
OUT=gdb_q3c_f16.txt
gdb -q -batch -ex "set pagination off" -ex "handle SIGPIPE nostop noprint" -ex run \
  -ex "echo \n=== SIGNAL ===\n" -ex "info program" \
  -ex "echo \n=== PC ===\n" -ex "x/8i \$pc-16" \
  -ex "echo \n=== BT ===\n" -ex "bt 25" \
  -ex "echo \n=== REGS ===\n" -ex "info registers pc sp x0 x1 x2" \
  --args ~/llama/build/bin/llama-server -m ~/models/Qwen3-0.6B-Q3cs0.Q4_0-imx-o4.gguf \
  -c 2048 -np 1 -cram 0 -fa on --jinja -t 4 --host 127.0.0.1 --port 8080 > $OUT 2>&1 &
GDB=$!
for _ in $(seq 300); do curl -sf http://127.0.0.1:8080/health >/dev/null && break; sleep 1; done
python3 - <<'EOF'
import json, urllib.request
pay = json.load(open("ab_pi_payloads_v5.json"))["Q3c"]
for rnd in range(2):
    for i, body in enumerate([pay["warm"]] + pay["questions"]):
        try:
            req = urllib.request.Request("http://127.0.0.1:8080/v1/chat/completions", json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=600).read()
        except Exception as ex:
            print(f"round {rnd} q{i}: {type(ex).__name__}", flush=True)
            raise SystemExit
print("no crash in 2 rounds", flush=True)
EOF
sleep 5
kill -INT $GDB 2>/dev/null; sleep 3; kill -9 $GDB 2>/dev/null
grep -A30 "=== SIGNAL" $OUT | head -45 || echo "no crash captured"
echo GDB_DONE
