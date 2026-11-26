# v2d = v2c (ngưỡng trong system prompt + "alerts" trong kết quả tool) + template Qwen3 sửa cache (qwen3_cachefix.jinja):
# lượt trả lời trước của model (sau câu hỏi cuối) được hiển thị lại ĐÚNG như lúc sinh ra (giữ <think></think> rỗng) ->
# prompt cache khớp, lượt báo cáo không phải đọc lại lời gọi tool. Train và server dùng cùng một template. 3 seed.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C"; $env:ABN_BASE = "Qwen3-0.6B"
$env:V2_SYS = "B"; $env:V2_ALERTS = "1"; $env:ABN_CHAT_TEMPLATE = "qwen3_cachefix.jinja"
foreach ($s in 0, 1, 2) {
    $env:ABN_TAG = "Q3v2ds$s"; $env:ABN_SEED = "$s"
    "=== Q3v2ds$s seed=$s start $(Get-Date -Format s)"
    foreach ($step in "data", "train", "gguf") {
        $env:SLM_SERVER_EXTRA = ""
        & $py assistant_v2.py $step 2>&1 | Where-Object { $_ -notmatch "pynvml|FutureWarning|Loading weights|Writing model|Warning" }
    }
    $env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_cachefix.jinja"
    & $py assistant_v2.py eval 2>&1 | Where-Object { $_ -notmatch "pynvml|FutureWarning|Loading weights|Writing model|Warning" }
    "=== Q3v2ds$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
