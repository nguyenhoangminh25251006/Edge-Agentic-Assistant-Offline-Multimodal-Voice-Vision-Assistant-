# Chấm lại 3 seed v2g trên bộ v2 hiện tại (thêm nhóm ca v2i + luật chấm cuối cùng), để so cùng luật với v2i. Không train.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C"; $env:ABN_BASE = "Qwen3-0.6B"
$env:V2_SYS = "B"; $env:V2_ALERTS = "1"; $env:ABN_CHAT_TEMPLATE = "qwen3_cachefix.jinja"; $env:V2_EXTRA = "1"; $env:V2_COMPACT = "1"; $env:V2_CALL_SPACED = "1"
$env:V2_FACTS = ""; $env:V2_EVAL_SUFFIX = "_v2icases_final"; $env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_cachefix.jinja"
foreach ($s in 0, 1, 2) {
    $env:ABN_TAG = "Q3v2gs$s"; $env:ABN_SEED = "$s"
    & $py assistant_v2.py evalv2 2>&1 | Where-Object { $_ -notmatch "pynvml|FutureWarning|Warning|symlink" }
}
"=== RESCORE DONE $(Get-Date -Format s)"
