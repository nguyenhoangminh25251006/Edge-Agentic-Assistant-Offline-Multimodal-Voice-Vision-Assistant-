# v2c = v2b + tool trả kèm "alerts" (ngưỡng do PLC/FSM tính). Cùng dữ liệu, cùng công thức, 3 seed.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C"; $env:ABN_BASE = "Qwen3-0.6B"; $env:V2_SYS = "B"; $env:V2_ALERTS = "1"
foreach ($s in 0, 1, 2) {
    $env:ABN_TAG = "Q3v2cs$s"; $env:ABN_SEED = "$s"
    "=== Q3v2cs$s seed=$s start $(Get-Date -Format s)"
    foreach ($step in "data", "train", "gguf", "eval") {
        & $py assistant_v2.py $step 2>&1 | Where-Object { $_ -notmatch "pynvml|FutureWarning|Loading weights|Writing model|Warning" }
    }
    "=== Q3v2cs$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
