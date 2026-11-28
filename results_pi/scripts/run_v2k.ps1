# v2k: teacher (một lần) rồi data/train/gguf/eval cho từng seed. Chấm bằng chat template gọn (qwen3_compact.jinja).
#   -Layers 28 : LoRA trên Qwen3-0.6B (cùng recipe v2j), tag Q3v2ks$s
#   -Layers 20 : full fine-tune lr 3e-5, 2 epoch trên Qwen3-0.6B-L20 (cùng recipe v2jL20F), tag Q3v2kL20Fs$s
param([int[]]$Seeds = @(0), [int]$Layers = 28, [switch]$Teacher, [switch]$Short, [switch]$Short2)
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"
$flt = "pynvml|FutureWarning|Loading weights|Writing model|Warning|symlink"
if ($Teacher) {
    "=== teacher v2k start $(Get-Date -Format s)"
    $env:SLM_SERVER_EXTRA = ""
    & $py assistant_v2k.py teacher 2>&1 | Where-Object { $_ -notmatch $flt }
    "=== teacher v2k exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
if ($Layers -eq 20) { $env:ABN_BASE = "Qwen3-0.6B-L20"; $env:ABN_FULL = "3e-5,2"; $pre = "Q3v2kbL20Fs" }
else { $env:ABN_BASE = "Qwen3-0.6B"; Remove-Item Env:ABN_FULL -ErrorAction SilentlyContinue; $pre = "Q3v2kbs" }
if ($Short2) { $env:V2K_SHORT = "2"; $pre = $pre.Replace("Q3v2kb", "Q3v2kd") }  # v2kd: tên ngắn rõ nghĩa (quality / production / acknowledge)
elseif ($Short) { $env:V2K_SHORT = "1"; $pre = $pre.Replace("Q3v2kb", "Q3v2kc") }   # v2kc: lời gọi tool dạng ngắn (short_calls.py)
else { Remove-Item Env:V2K_SHORT -ErrorAction SilentlyContinue }
foreach ($s in $Seeds) {
    $env:ABN_TAG = "$pre$s"; $env:ABN_SEED = "$s"
    "=== $pre$s start $(Get-Date -Format s)"
    foreach ($step in "data", "train", "gguf") {
        $env:SLM_SERVER_EXTRA = ""
        & $py assistant_v2k.py $step 2>&1 | Where-Object { $_ -notmatch $flt }
    }
    $env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_compact.jinja"
    & $py assistant_v2k.py eval 2>&1 | Where-Object { $_ -notmatch $flt }
    "=== $pre$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
