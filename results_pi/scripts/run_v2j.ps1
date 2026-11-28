# v2j = v2i + backend ghi sẵn dòng "Live" (số đo hiện tại, đã chấm theo ngưỡng) vào tin nhắn người dùng:
# hỏi tình trạng -> trả lời thẳng (1 lượt model), get_live_telemetry bỏ khỏi danh sách tool. assistant_v2j.py.
# Cùng recipe (r32/a64, lr 1.5e-4, 1 epoch), template qwen3_cachefix.jinja, 3 seed, cùng ca chấm v2 + bộ cũ.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"
$flt = "pynvml|FutureWarning|Loading weights|Writing model|Warning|symlink"
"=== teacher v2j start $(Get-Date -Format s)"
$env:SLM_SERVER_EXTRA = ""
& $py assistant_v2j.py teacher 2>&1 | Where-Object { $_ -notmatch $flt }
"=== teacher v2j exit=$LASTEXITCODE end $(Get-Date -Format s)"
foreach ($s in 0, 1, 2) {
    $env:ABN_TAG = "Q3v2js$s"; $env:ABN_SEED = "$s"
    "=== Q3v2js$s seed=$s start $(Get-Date -Format s)"
    foreach ($step in "data", "train", "gguf") {
        $env:SLM_SERVER_EXTRA = ""
        & $py assistant_v2j.py $step 2>&1 | Where-Object { $_ -notmatch $flt }
    }
    $env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_cachefix.jinja"
    & $py assistant_v2j.py eval 2>&1 | Where-Object { $_ -notmatch $flt }
    "=== Q3v2js$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
