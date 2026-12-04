#!/usr/bin/env bash
set -euo pipefail

LLAMA_PID=""
ORCH_PID=""

cleanup() {
    if [[ -n "$ORCH_PID" ]] && kill -0 "$ORCH_PID" 2>/dev/null; then
        kill -TERM "$ORCH_PID" 2>/dev/null || true
        wait "$ORCH_PID" 2>/dev/null || true
    fi
    if [[ -n "$LLAMA_PID" ]] && kill -0 "$LLAMA_PID" 2>/dev/null; then
        kill -TERM "$LLAMA_PID" 2>/dev/null || true
        wait "$LLAMA_PID" 2>/dev/null || true
    fi
}
trap cleanup SIGTERM SIGINT

SLM_ENABLED="${EAA_SLM_ENABLED:-1}"
LLAMA_BIN="${EAA_LLAMA_BIN:-/opt/llama/llama-server}"
MODEL_PATH="${EAA_SLM_MODEL_PATH:-/app/volumes/model_weights/slm/Qwen3-0.6B-L20-Q3v2kdL20Fs1v32k.Q4_K_M-himx-o4.gguf}"
TEMPLATE_PATH="/app/orchestrator/slm_pipeline/resources/qwen3_compact.jinja"
CTX_SIZE="${EAA_SLM_CTX_SIZE:-2048}"
THREADS="${EAA_SLM_THREADS:-4}"

if [[ "${SLM_ENABLED,,}" != "0" && "${SLM_ENABLED,,}" != "false" ]]; then
    if [[ -x "$LLAMA_BIN" && -f "$MODEL_PATH" ]]; then
        LLAMA_DIR="$(dirname "$LLAMA_BIN")"
        export LD_LIBRARY_PATH="${LLAMA_DIR}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
        echo "[entrypoint] Starting llama-server ($MODEL_PATH, ctx=$CTX_SIZE, threads=$THREADS)..."
        "$LLAMA_BIN" \
            -m "$MODEL_PATH" \
            --device none \
            -np 1 \
            --jinja \
            --chat-template-file "$TEMPLATE_PATH" \
            -c "$CTX_SIZE" \
            -t "$THREADS" \
            --host 127.0.0.1 \
            --port 8080 &
        LLAMA_PID=$!

        echo "[entrypoint] Waiting for llama-server /health..."
        for _ in $(seq 1 60); do
            if curl -fsS http://127.0.0.1:8080/health >/dev/null 2>&1; then
                echo "[entrypoint] llama-server is healthy."
                break
            fi
            if ! kill -0 "$LLAMA_PID" 2>/dev/null; then
                echo "[entrypoint] WARNING: llama-server exited early; orchestrator will run in degraded SLM mode."
                break
            fi
            sleep 0.5
        done
    else
        echo "[entrypoint] WARNING: llama-server ($LLAMA_BIN) or model ($MODEL_PATH) not found; starting orchestrator without local llama-server."
    fi
fi

python -u /app/orchestrator/main.py "$@" &
ORCH_PID=$!
wait "$ORCH_PID"
STATUS=$?
cleanup
exit "$STATUS"
