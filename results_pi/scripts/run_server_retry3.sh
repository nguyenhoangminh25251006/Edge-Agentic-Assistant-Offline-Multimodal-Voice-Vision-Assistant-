#!/bin/bash
# Đo lại server cho 2 bản đã crash cả 4 lần ở run_server_latency.sh (Qwen2.5 Q4_K_M, Qwen3 Q4_K_M).
# Lần 3 (sau khi đổi nguồn, đã rút USB + HDMI): ghi vào server_latency_retry3.log, nhãn "-retry3", KHÔNG ghi đè log cũ.
cd ~
pkill -x llama-server; pkill -x llama-bench; pkill -x llama-cli
LOG=server_latency_retry3.log
echo "=== server retry $(date -Iseconds) $(vcgencmd measure_clock arm) $(vcgencmd get_throttled)" > $LOG
for m in Qwen2.5-0.5B-Instruct.Q4_K_M Qwen3-0.6B.Q4_K_M; do
  think=0; [[ $m == Qwen3* ]] && think=1
  echo "## $m $(md5sum ~/models/$m.gguf | cut -c1-32)" >> $LOG
  python3 server_latency.py ~/models/$m.gguf "$m-retry3" $think >> $LOG 2>&1
  echo "## $m end $(vcgencmd measure_temp) $(vcgencmd get_throttled) $(free -m | grep Swap)" >> $LOG
  sleep 30
done
echo ALLDONE >> $LOG
