#!/bin/bash
# Chạy trên Pi: bench Q4_0 vs Q4_K_M, sau đó đo độ trễ llama-server (cache prompt, thinking).
cd ~
./pibench_q4.sh > pibench_q4.log 2>&1
echo "=== server tests $(date -Iseconds)" > server_latency.log
for m in Qwen2.5-0.5B-Instruct.Q4_K_M Qwen2.5-0.5B-Instruct.Q4_0-o4 Qwen3-0.6B.Q4_K_M Qwen3-0.6B.Q4_0-o4; do
  pkill -x llama-server; sleep 2
  think=0; [[ $m == Qwen3* ]] && think=1
  ~/llama/build/bin/llama-server -m ~/models/$m.gguf -t 4 -c 2048 -cram 64 -fa on --jinja \
    --host 127.0.0.1 --port 8080 > server_$m.log 2>&1 &
  for _ in $(seq 300); do curl -sf http://127.0.0.1:8080/health >/dev/null && break; sleep 1; done
  echo "## $m peak_rss_mib=$(( $(awk '/VmRSS/{print $2}' /proc/$(pgrep -x llama-server)/status) / 1024 ))" >> server_latency.log
  python3 server_latency.py "$m" $think >> server_latency.log 2>&1
  echo "## $m after: rss_mib=$(( $(awk '/VmRSS/{print $2}' /proc/$(pgrep -x llama-server)/status) / 1024 )) $(free -m | grep Swap) $(vcgencmd get_throttled)" >> server_latency.log
done
pkill -x llama-server
echo ALLDONE >> server_latency.log
