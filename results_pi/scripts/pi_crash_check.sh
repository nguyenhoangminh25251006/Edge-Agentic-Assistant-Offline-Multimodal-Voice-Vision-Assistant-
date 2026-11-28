#!/bin/sh
# v2k: server sập (SIGSEGV) 2 lần ở lần chạy đầu bản cắt từ vựng. Chạy lại kịch bản 15 lượt: bản cắt từ vựng 2 lần,
# bản chưa cắt (cùng trọng số) 2 lần, đếm số lần server chết. Log server nối thêm vào ~/llama_server.log.
cd ~
for run in 1 2; do
  for m in Qwen3-0.6B-L20-Q3v2kbL20Fs1v32k Qwen3-0.6B-L20-Q3v2kbL20Fs1; do
    out=~/crash_${m}_r$run.txt
    [ -e "$out" ] && { echo "exists $out"; exit 1; }
    { vcgencmd measure_clock arm; vcgencmd measure_temp
      python3 pi_assistant.py --ctx --model ~/models/v2/$m.Q4_K_M-himx-o4.gguf --sys ~/sys_v2k.txt --template ~/qwen3_compact.jinja < pi_script_15.txt 2>&1
      vcgencmd measure_temp; vcgencmd get_throttled; } > "$out"
    echo "$m r$run crashes: $(grep -c 'llama-server exited' $out)  temp: $(tail -2 $out | head -1)"
  done
done
