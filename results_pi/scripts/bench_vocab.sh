#!/bin/bash
# v2j s1 full vocab vs trimmed vocab (33 679), same flags as the assistant, real chat depths.
B=~/llama/build/bin/llama-bench
for M in ~/models/v2/Qwen3-0.6B-Q3v2js1.Q4_K_M-himx-o4.gguf ~/models/v2/Qwen3-0.6B-Q3v2js1-v32k.Q4_K_M-himx-o4.gguf; do
  while [ $(vcgencmd measure_temp | grep -o "[0-9]*" | head -1) -gt 55 ]; do sleep 10; done
  echo "## $(basename $M) $(vcgencmd measure_temp)"
  $B -m $M -t 4 -p 32 -n 16 -d 128,448 -r 3 -fa 0 -ctk q8_0 -ctv f16 -o md 2>&1 | grep -E "pp|tg|error|failed"
done
echo "## end $(vcgencmd measure_clock arm) $(vcgencmd measure_temp) $(vcgencmd get_throttled)"
