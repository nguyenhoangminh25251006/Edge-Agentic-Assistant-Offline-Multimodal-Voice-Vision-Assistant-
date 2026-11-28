# v2j s1 với từ vựng cắt còn 33 679 token (trim_vocab.py), cùng trọng số, cùng bộ chấm v2j + bộ cũ.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"
$flt = "pynvml|FutureWarning|Loading weights|Writing model|Warning|symlink"
$env:ABN_TAG = "Q3v2js1v32k"; $env:ABN_SEED = "1"
$env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_cachefix.jinja"
"=== Q3v2js1v32k eval start $(Get-Date -Format s)"
& $py assistant_v2j.py eval 2>&1 | Where-Object { $_ -notmatch $flt }
"=== exit=$LASTEXITCODE end $(Get-Date -Format s)"
