# Bố cục C2 = C + gợi ý "past history" / "right now" cho cặp query_blackbox_logs / get_live_telemetry
# (lỗi duy nhất của Qwen3 bố cục C trên bộ 156). Chỉ Qwen3 (Qwen2.5 hỏng định dạng ở bố cục C), 3 seed, cùng công thức.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C2"; $env:ABN_BASE = "Qwen3-0.6B"
foreach ($s in 0, 1, 2) {
    $env:ABN_TAG = "Q3ds$s"; $env:ABN_SEED = "$s"
    "=== Q3ds$s seed=$s layout=C2 start $(Get-Date -Format s)"
    & $py abn_native.py all 2>&1 | Where-Object { $_ -notmatch "pynvml|FutureWarning|Loading weights|Writing model" }
    "=== Q3ds$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
