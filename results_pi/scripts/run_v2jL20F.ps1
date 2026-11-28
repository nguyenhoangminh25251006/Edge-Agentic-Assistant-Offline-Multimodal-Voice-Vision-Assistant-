# FULL fine-tune (lr 3e-5, 2 epoch, ABN_FULL) v2j trên Qwen3-0.6B bỏ 8 lớp (7-14, prune_hf.py -> C:/model_cache/hf/Qwen3-0.6B-L20). Cùng dữ liệu + recipe v2j, chấm y hệt.
param([int[]]$Seeds = @(0))
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"
$flt = "pynvml|FutureWarning|Loading weights|Writing model|Warning|symlink"
$env:ABN_BASE = "Qwen3-0.6B-L20"; $env:ABN_FULL = "3e-5,2"
foreach ($s in $Seeds) {
    $env:ABN_TAG = "Q3v2jL20Fs$s"; $env:ABN_SEED = "$s"
    "=== Q3v2jL20Fs$s start $(Get-Date -Format s)"
    foreach ($step in "data", "train", "gguf") {
        $env:SLM_SERVER_EXTRA = ""
        & $py assistant_v2j.py $step 2>&1 | Where-Object { $_ -notmatch $flt }
    }
    $env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_cachefix.jinja"
    & $py assistant_v2j.py eval 2>&1 | Where-Object { $_ -notmatch $flt }
    "=== Q3v2jL20Fs$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
