#!/bin/bash
# Tốc độ trên Pi của 10 bản quant x 2 model ĐÃ fine-tune (Qwen3 Q3ns0, Qwen2.5 ABn), ở điều kiện triển khai:
# KV cache đã có 1024 token (prompt cache của phần cố định ~1050 token), mỗi lệnh nhận ~48 token mới, sinh ~24 token.
#   pp48 @ d1024 / tg24 @ d1024 (và d0 để đối chiếu bảng cũ), -r 2 -t 4 -fa 1, KV f16 (như llama-server đang dùng)
# Công bằng: chờ throttle sạch + nghỉ 20 s trước mỗi lượt, xen kẽ 2 model theo từng bản quant, đảo thứ tự model mỗi bản,
# lấy mẫu xung nhịp trong lúc chạy (low_clock_samples phải = 0), thử lại tối đa 3 lần nếu crash/thiếu dòng.
# Đặt KV=q8_0 để đo với KV cache q8_0.
BIN=~/llama/build/bin/llama-bench
KV=${KV:-f16}
VARIANTS=(${VARIANTS:-Q4_K_M Q4_K_M-o4 Q4_K_M-himx Q4_K_M-himx-o4 IQ4_XS-himx IQ4_NL-himx Q4_0-std Q4_0-o4 Q4_0-imx Q4_0-imx-o4})
MAXHZ=$(( $(cat /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq) * 1000 ))
wait_clean() { for _ in $(seq 120); do th=$(vcgencmd get_throttled | cut -d= -f2); (( (th & 0x7) == 0 )) && break; sleep 1; done; sleep 20; }
date -Iseconds; echo "KV=$KV"
i=0
for v in "${VARIANTS[@]}"; do
  if (( i % 2 == 0 )); then ORDER="Qwen3-0.6B-Q3ns0 Qwen2.5-0.5B-Instruct-ABn"; else ORDER="Qwen2.5-0.5B-Instruct-ABn Qwen3-0.6B-Q3ns0"; fi
  i=$((i+1))
  for m in $ORDER; do
    f=~/models/ft/$m.$v.gguf
    [ -f "$f" ] || { echo "### $m.$v MISSING"; continue; }
    echo "### $m.$v $(md5sum "$f" | cut -c1-12)"
    for try in 1 2 3; do
      wait_clean
      out=$(mktemp)
      $BIN -m "$f" -t 4 -fa 1 -ctk $KV -ctv $KV -p 48 -n 24 -d 0,1024 -r 2 -o md > "$out" 2>/dev/null &
      pid=$!; n=0; low=0
      while kill -0 $pid 2>/dev/null; do
        c=$(vcgencmd measure_clock arm | cut -d= -f2); n=$((n+1)); (( c < MAXHZ - 1000000 )) && low=$((low+1)); sleep 1
      done
      wait $pid; rc=$?
      rows=$(grep -cE "^\| [a-z].*(pp|tg)" "$out")
      echo "try=$try rc=$rc rows=$rows samples=$n low_clock_samples=$low $(vcgencmd measure_temp) $(vcgencmd get_throttled)"
      grep -E "^\| [a-z].*(pp|tg)" "$out"; rm -f "$out"
      (( rc == 0 && rows == 4 )) && break
    done
  done
done
echo BENCH_DONE
