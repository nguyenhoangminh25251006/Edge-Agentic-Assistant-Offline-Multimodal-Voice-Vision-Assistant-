# v2e = v2d + 3 lỗ hổng dữ liệu thấy trên Pi (V2_EXTRA=1):
#   1) hỏi lại tình trạng sau báo cáo / sau khi đổi tốc độ ("how is it now") -> phải gọi get_live_telemetry(all)
#   2) sự cố / sự kiện ("any incidents...") -> query_blackbox_logs
#   3) thêm 360 báo cáo get_live_telemetry(all), phần lớn có 2 lỗi cùng lúc (v2d chỉ có 19/1290)
# Cùng recipe, cùng template qwen3_cachefix.jinja, 3 seed. Bộ chấm v2 có thêm nhóm recheck/incident (chấm riêng).
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C"; $env:ABN_BASE = "Qwen3-0.6B"
$env:V2_SYS = "B"; $env:V2_ALERTS = "1"; $env:ABN_CHAT_TEMPLATE = "qwen3_cachefix.jinja"; $env:V2_EXTRA = "1"
$flt = "pynvml|FutureWarning|Loading weights|Writing model|Warning"
# mốc so sánh: bản Pi của v2d s0 trên bộ chấm mở rộng
$env:SLM_SERVER_EXTRA = "-fa on -ctk q8_0 -ctv q8_0 --chat-template-file qwen3_cachefix.jinja"
"=== baseline v2d s0 $(Get-Date -Format s)"
& $py assistant_v2.py evalbase runs/qwen06_Q3v2ds0/quants/Qwen3-0.6B-Q3v2ds0.Q4_K_M-himx-o4.gguf Q3v2ds0_Q4_K_M-himx-o4_kvq8_ext 2>&1 | Where-Object { $_ -notmatch $flt }
$env:SLM_SERVER_EXTRA = ""
"=== teacher $(Get-Date -Format s)"
& $py assistant_v2.py teacher 2>&1 | Where-Object { $_ -notmatch $flt }
foreach ($s in 0, 1, 2) {
    $env:ABN_TAG = "Q3v2es$s"; $env:ABN_SEED = "$s"
    "=== Q3v2es$s seed=$s start $(Get-Date -Format s)"
    foreach ($step in "data", "train", "gguf") {
        $env:SLM_SERVER_EXTRA = ""
        & $py assistant_v2.py $step 2>&1 | Where-Object { $_ -notmatch $flt }
    }
    $env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_cachefix.jinja"
    & $py assistant_v2.py eval 2>&1 | Where-Object { $_ -notmatch $flt }
    "=== Q3v2es$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
