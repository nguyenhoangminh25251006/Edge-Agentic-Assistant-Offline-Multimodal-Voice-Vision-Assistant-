#!/bin/bash
# Chạy trên Pi: đo độ trễ llama-server (cache prompt bố cục A/B, Qwen3 thinking on/off), Q4_K_M vs Q4_0-o4.
# server_latency.py tự bật/bật lại llama-server khi crash.
cd ~
pkill -x llama-server; pkill -x llama-bench; pkill -x llama-cli
echo "=== server tests $(date -Iseconds) $(vcgencmd measure_clock arm) $(vcgencmd get_throttled)" > server_latency.log
for m in Qwen2.5-0.5B-Instruct.Q4_K_M Qwen2.5-0.5B-Instruct.Q4_0-o4 Qwen3-0.6B.Q4_K_M Qwen3-0.6B.Q4_0-o4; do
  think=0; [[ $m == Qwen3* ]] && think=1
  echo "## $m $(md5sum ~/models/$m.gguf | cut -c1-32)" >> server_latency.log
  python3 server_latency.py ~/models/$m.gguf "$m" $think >> server_latency.log 2>&1
  echo "## $m end $(vcgencmd measure_temp) $(vcgencmd get_throttled) $(free -m | grep Swap)" >> server_latency.log
  sleep 30
done
echo ALLDONE >> server_latency.log
