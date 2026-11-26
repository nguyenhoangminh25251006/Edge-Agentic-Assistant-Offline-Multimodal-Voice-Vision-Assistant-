# v2i: backend tóm tắt sự thật (backend_facts.py). Teacher cũ giữ nguyên câu còn đạt; viết lại câu không đạt + ca mới.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C"; $env:ABN_BASE = "Qwen3-0.6B"
$env:V2_SYS = "B"; $env:V2_ALERTS = "1"; $env:ABN_CHAT_TEMPLATE = "qwen3_cachefix.jinja"; $env:V2_EXTRA = "1"; $env:V2_COMPACT = "1"; $env:V2_CALL_SPACED = "1"; $env:V2_FACTS = "1"
"=== teacher_v2i start $(Get-Date -Format s)"
& $py assistant_v2.py teacher_v2i 2>&1 | Where-Object { $_ -notmatch "pynvml|FutureWarning|Warning|symlink" }
"=== teacher_v2i exit=$LASTEXITCODE end $(Get-Date -Format s)"
