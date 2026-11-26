# So công bằng Qwen3-0.6B vs Qwen2.5-0.5B: cùng dữ liệu ABn, cùng công thức LoRA, 3 seed mỗi model.
# ABn (Qwen2.5 seed 0) đã có sẵn -> chỉ train thêm Qwen2.5 seed 1, 2.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"
$jobs = @(
    @("Qwen3-0.6B", "Q3ns0", "0"), @("Qwen3-0.6B", "Q3ns1", "1"), @("Qwen3-0.6B", "Q3ns2", "2"),
    @("Qwen2.5-0.5B-Instruct", "ABns1", "1"), @("Qwen2.5-0.5B-Instruct", "ABns2", "2")
)
foreach ($j in $jobs) {
    $env:ABN_BASE = $j[0]; $env:ABN_TAG = $j[1]; $env:ABN_SEED = $j[2]
    "=== $($j[1]) base=$($j[0]) seed=$($j[2]) start $(Get-Date -Format s)"
    & $py abn_native.py all 2>&1 | Where-Object { $_ -notmatch "pynvml|FutureWarning" }
    "=== $($j[1]) exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
