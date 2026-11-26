# Bố cục C (danh sách tool gọn, prompt cố định ~250 token thay ~1050): train lại CẢ HAI model, cùng dữ liệu ABn,
# cùng công thức LoRA, 3 seed mỗi model. Seed 0 của hai model chạy trước.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C"
$jobs = @(
    @("Qwen3-0.6B", "Q3cs0", "0"), @("Qwen2.5-0.5B-Instruct", "ABcs0", "0"),
    @("Qwen3-0.6B", "Q3cs1", "1"), @("Qwen2.5-0.5B-Instruct", "ABcs1", "1"),
    @("Qwen3-0.6B", "Q3cs2", "2"), @("Qwen2.5-0.5B-Instruct", "ABcs2", "2")
)
foreach ($j in $jobs) {
    $env:ABN_BASE = $j[0]; $env:ABN_TAG = $j[1]; $env:ABN_SEED = $j[2]
    "=== $($j[1]) base=$($j[0]) seed=$($j[2]) layout=C start $(Get-Date -Format s)"
    & $py abn_native.py all 2>&1 | Where-Object { $_ -notmatch "pynvml|FutureWarning|Loading weights|Writing model" }
    "=== $($j[1]) exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
