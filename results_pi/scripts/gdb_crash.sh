#!/bin/bash
# Bắt backtrace khi llama-server crash ở A_turn2. Chạy llama-server dưới gdb, gửi 2 request của repro2.py.
# Dùng: ./gdb_crash.sh <model> "<cờ thêm>" <nhãn>
M=$1; EXTRA=$2; TAG=$3
cd ~; pkill -x llama-server; sleep 1
OUT=gdb_$TAG.txt
gdb -q -batch -ex "set pagination off" -ex "handle SIGPIPE nostop noprint" -ex run \
  -ex "echo \n=== SIGNAL ===\n" -ex "info program" \
  -ex "echo \n=== PC ===\n" -ex "x/8i \$pc-16" \
  -ex "echo \n=== BT (thread lỗi) ===\n" -ex "bt 25" \
  -ex "echo \n=== REGS ===\n" -ex "info registers pc sp x0 x1 x2" \
  -ex "echo \n=== THREADS ===\n" -ex "info threads" \
  --args ~/llama/build/bin/llama-server -m ~/models/$M.gguf -t 4 -c 2048 $EXTRA --jinja --host 127.0.0.1 --port 8080 \
  > $OUT 2>&1 &
for _ in $(seq 180); do curl -sf http://127.0.0.1:8080/health >/dev/null && break; sleep 1; done
echo "[$TAG] $EXTRA" ; python3 repro2.py
sleep 5; pkill -INT -x gdb; sleep 2; pkill -9 -x llama-server; pkill -9 -x gdb
grep -A40 "=== SIGNAL" $OUT | head -70 || echo "no crash captured"
