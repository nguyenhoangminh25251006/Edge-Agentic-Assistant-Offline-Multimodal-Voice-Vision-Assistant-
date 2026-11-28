#!/bin/bash
# Speed per model shape at real chat depths (128 = short system prompt, 448 = v2j today). Same flags as the assistant.
B=~/llama/build/bin/llama-bench
for M in ~/models/Qwen3-0.6B.Q4_K_M.gguf ~/models/speedprobe/Qwen3-L20.Q4_K_M.gguf ~/models/speedprobe/Qwen3-L14.Q4_K_M.gguf ~/models/Qwen2.5-0.5B-Instruct.Q4_K_M.gguf; do
  while [ $(vcgencmd measure_temp | grep -o "[0-9]*" | head -1) -gt 55 ]; do sleep 10; done
  echo "## $(basename $M) $(vcgencmd measure_clock arm) $(vcgencmd measure_temp)"
  $B -m $M -t 4 -p 32 -n 16 -d 0,128,448 -r 2 -fa 0 -ctk q8_0 -ctv f16 -o md 2>&1 | grep -E "pp|tg|error|failed"
done
echo "## end $(vcgencmd measure_clock arm) $(vcgencmd measure_temp) $(vcgencmd get_throttled)"
echo BENCH_DONE
