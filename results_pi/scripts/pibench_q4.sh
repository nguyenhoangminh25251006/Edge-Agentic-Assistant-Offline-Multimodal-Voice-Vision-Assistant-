#!/bin/bash
# So sánh Q4_0 (std, o4) với Q4_K_M (đối chứng) cho 3 model giữ lại trên Pi.
# Cùng phương pháp với pibench_split.sh: pp128 và tg64 chạy riêng, -r 3 -t 4,
# chỉ nhận kết quả khi xung luôn max, rc=0, có dòng kết quả; tối đa 4 lần thử.
#   std = Q4_0 mặc định của llama-quantize (token_embd/output giữ q8_0 hoặc q6_K)
#   o4  = Q4_0 + --output-tensor-type q4_0 --token-embedding-type q4_0
BIN=~/llama/build/bin/llama-bench
MODELS=(
  SmolLM2-135M-Instruct.Q4_K_M
  SmolLM2-135M-Instruct.Q4_0-std
  SmolLM2-135M-Instruct.Q4_0-o4
  Qwen2.5-0.5B-Instruct.Q4_K_M
  Qwen2.5-0.5B-Instruct.Q4_0-std
  Qwen2.5-0.5B-Instruct.Q4_0-o4
  Qwen3-0.6B.Q4_K_M
  Qwen3-0.6B.Q4_0-std
  Qwen3-0.6B.Q4_0-o4
)
TESTS=("-p 128 -n 0" "-p 0 -n 64")
REST=30
TRIES=4
CRASH=0
MAXHZ=$(( $(cat /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq) * 1000 ))
clk() { vcgencmd measure_clock arm | cut -d= -f2; }
wait_full_clock() {
  local th
  for _ in $(seq 120); do
    th=$(vcgencmd get_throttled | cut -d= -f2)
    (( (th & 0x7) == 0 )) && return 0
    sleep 1
  done
}

date -Iseconds
for m in "${MODELS[@]}"; do
  f=~/models/$m.gguf
  [ -f "$f" ] || { echo "### $m MISSING"; continue; }
  echo "### $m $(md5sum "$f" | cut -c1-32)"
  for t in "${TESTS[@]}"; do
    echo "## test: $t"
    ok=0
    for try in $(seq $TRIES); do
      pkill -x llama-bench; pkill -x llama-server; pkill -x llama-cli
      while pgrep -x 'llama-(bench|server|cli)' >/dev/null; do sleep 1; done
      sync
      wait_full_clock
      out=$(mktemp)
      $BIN -m "$f" $t -r 3 -t 4 -o md > "$out" 2>/dev/null &
      pid=$!; sleep 0.3; peak=0; minclk=$MAXHZ; low=0; n=0
      while kill -0 "$pid" 2>/dev/null; do
        r=$(awk '/VmRSS/{print $2}' /proc/$pid/status 2>/dev/null); [ -n "$r" ] && (( r > peak )) && peak=$r
        c=$(clk); n=$((n+1))
        (( c < minclk )) && minclk=$c
        (( c < MAXHZ - 1000000 )) && low=$((low+1))
        sleep 0.5
      done
      wait $pid; rc=$?
      (( rc != 0 && n == 0 )) && { echo "ABORT: llama-bench exited immediately rc=$rc"; rm -f "$out"; exit 3; }
      rows=$(grep -E "^\| [a-z]" "$out" | grep -vc '^| model')
      echo "try=$try rc=$rc rows=$rows samples=$n low_clock_samples=$low min_clock_mhz=$((minclk/1000000)) peak_rss_mib=$((peak/1024)) $(vcgencmd measure_temp)"
      if (( rc >= 128 )); then
        CRASH=$((CRASH+1)); echo "CRASH rc=$rc total=$CRASH"
        (( CRASH >= 3 )) && { echo "ABORT: 3 crashes"; rm -f "$out"; exit 2; }
      fi
      if (( low == 0 && rc == 0 && rows >= 1 )); then
        grep -E '^\| [a-z]' "$out" | grep -v '^| model'
        echo "RESULT_OK"; ok=1
        rm -f "$out"; break
      fi
      echo "DISCARD"
      rm -f "$out"
      sleep $REST
    done
    (( ok )) || echo "FAILED $m $t"
    sleep $REST
  done
done
echo ALLDONE
