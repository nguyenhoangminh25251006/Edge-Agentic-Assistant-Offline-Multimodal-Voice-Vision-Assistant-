# v2i = v2g + backend tóm tắt sự thật (V2_FACTS=1, backend_facts.py): "status"/"issues" do backend quyết theo ngưỡng,
# sự cố trong nhật ký được ghép cặp (phát hiện / đã gỡ) và đối chiếu với trạng thái hiện tại; model chỉ diễn đạt.
#   + dữ liệu: báo cáo đọc cảm biến khi vừa có sự cố đã xử lý (300), nhật ký sự cố (150), hỏi sự cố khi lịch sử dài (150)
#   + teacher: câu cũ còn đạt luật chấm giữ nguyên, câu không đạt được viết lại thấy bản tóm tắt backend (runs/v2i_teacher.jsonl)
# Cùng recipe (r32/a64, lr 1.5e-4, 1 epoch), template qwen3_cachefix.jinja, 3 seed. Trước đó: chấm v2g s1 trên nhóm ca mới.
$py = "C:\Users\HminhLab\AppData\Local\Programs\Python\Python313\python.exe"
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"; $env:ABN_LAYOUT = "C"; $env:ABN_BASE = "Qwen3-0.6B"
$env:V2_SYS = "B"; $env:V2_ALERTS = "1"; $env:ABN_CHAT_TEMPLATE = "qwen3_cachefix.jinja"; $env:V2_EXTRA = "1"; $env:V2_COMPACT = "1"; $env:V2_CALL_SPACED = "1"
$flt = "pynvml|FutureWarning|Loading weights|Writing model|Warning|symlink"
# mốc: v2g s1 (model đang dùng) trên bộ v2 có nhóm ca mới, định dạng của chính nó (không train lại)
$env:ABN_TAG = "Q3v2gs1"; $env:ABN_SEED = "1"; $env:V2_FACTS = ""; $env:V2_EVAL_SUFFIX = "_v2icases"
$env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_cachefix.jinja"
"=== baseline Q3v2gs1 on v2i cases start $(Get-Date -Format s)"
& $py assistant_v2.py evalv2 2>&1 | Where-Object { $_ -notmatch $flt }
$env:V2_FACTS = "1"; $env:V2_EVAL_SUFFIX = ""
foreach ($s in 0, 1, 2) {
    $env:ABN_TAG = "Q3v2is$s"; $env:ABN_SEED = "$s"
    "=== Q3v2is$s seed=$s start $(Get-Date -Format s)"
    foreach ($step in "data", "train", "gguf") {
        $env:SLM_SERVER_EXTRA = ""
        & $py assistant_v2.py $step 2>&1 | Where-Object { $_ -notmatch $flt }
    }
    $env:SLM_SERVER_EXTRA = "--chat-template-file qwen3_cachefix.jinja"
    & $py assistant_v2.py eval 2>&1 | Where-Object { $_ -notmatch $flt }
    "=== Q3v2is$s exit=$LASTEXITCODE end $(Get-Date -Format s)"
}
"=== ALL DONE $(Get-Date -Format s)"
