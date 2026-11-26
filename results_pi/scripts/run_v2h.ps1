# v2h = v2g + báo cáo có kẹt/sự cố không được nói "everything looks normal" (bỏ câu đó trong 59 lời teacher; luật chấm says_normal_but_events)
# v2g = v2f nhưng lời gọi tool model viết ra GIỮ dấu cách (định dạng gốc Qwen3). v2f s0 nhầm tool tên gần nhau
# (drop it to 20 -> stop, set_speed -> restart, production -> inspection); dòng State + kết quả tool vẫn gọn.
#   + 8 cách nói đổi tốc độ nối tiếp mới ("lower it to N", "bring it down to N rpm"...; "drop" vẫn chỉ ở bộ test)
# v2f = v2e + bớt token mỗi lượt (V2_COMPACT=1) + sửa 2 lỗi còn lại:
#   - dòng State chỉ còn tên trạng thái ("State: RUNNING"), bỏ đuôi " /no_think" (enable_thinking=False đã chèn think rỗng):
#     câu hỏi ngắn 41 -> 8 token
#   - JSON lời gọi tool / kết quả tool không dấu cách: 22 -> 18 và 51 -> 41 token
#   - câu xác nhận sau lệnh không được nói "normal" khi chưa đo (bỏ câu đó trong lời teacher; luật chấm unchecked_normal)
#   - mẫu hỏi lại khi thiếu tham số x16 thay vì x10
# Cùng recipe, template qwen3_cachefix.jinja, teacher cũ (không chạy lại), 3 seed.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C"; $env:ABN_BASE = "Qwen3-0.6B"
$env:V2_SYS = "B"; $env:V2_ALERTS = "1"; $env:ABN_CHAT_TEMPLATE = "qwen3_cachefix.jinja"; $env:V2_EXTRA = "1"; $env:V2_COMPACT = "1"; $env:V2_CALL_SPACED = "1"; $env:V2_EVENTS_FIX = "1"
$flt = "pynvml|FutureWarning|Loading weights|Writing model|Warning"
foreach ($s in 0, 1, 2) {
    $env:ABN_TAG = "Q3v2hs$s"; $env:ABN_SEED = "$s"
    "=== Q3v2hs$s seed=$s start $(Get-Date -Format s)"
    foreach ($step in "data", "train", "gguf") {
        $env:SLM_SERVER_EXTRA = ""
        & $py assistant_v2.py $step 2>&1 | Where-Object { $_ -notmatch $flt }
    }
    $env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_cachefix.jinja"
    & $py assistant_v2.py eval 2>&1 | Where-Object { $_ -notmatch $flt }
    "=== Q3v2hs$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
