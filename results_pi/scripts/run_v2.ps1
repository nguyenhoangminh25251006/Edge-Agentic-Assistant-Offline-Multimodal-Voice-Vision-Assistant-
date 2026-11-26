# v2 (trợ lý): Qwen3-0.6B, bố cục C, CÙNG công thức LoRA, dữ liệu AB + báo cáo / chat / hỏi lại / nối tiếp.
# 3 seed. Mỗi seed: data -> train -> gguf (himx-o4) -> chấm bộ v2 + bộ cũ (156 / OOD / held / probe).
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C"; $env:ABN_BASE = "Qwen3-0.6B"
foreach ($s in 0, 1, 2) {
    $env:ABN_TAG = "Q3v2s$s"; $env:ABN_SEED = "$s"
    "=== Q3v2s$s seed=$s start $(Get-Date -Format s)"
    foreach ($step in "data", "train", "gguf", "eval") {
        & $py assistant_v2.py $step 2>&1 | Where-Object { $_ -notmatch "pynvml|FutureWarning|Loading weights|Writing model|Warning" }
    }
    "=== Q3v2s$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
