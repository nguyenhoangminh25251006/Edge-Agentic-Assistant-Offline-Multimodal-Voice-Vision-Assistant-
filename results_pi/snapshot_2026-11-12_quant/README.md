# Bản chốt số liệu quant trên Pi — 2026-11-12

Bản lưu cố định, KHÔNG ghi đè khi đo lại. Pi 3B @ 1400 MHz, llama-bench `-t 4 -r 3`, pp128/tg64 chạy riêng.
Độ chính xác: `pi_quant_eval.py` trên GPU PC, 156 ca / 11 tool, Qwen3 tắt thinking.

| Bản | Nhận token (pp128) | Sinh token (tg64) | File | Intent | Gọi thừa | Chọn đúng tool |
|---|---|---|---|---|---|---|
| Qwen2.5 Q4_K_M (đối chứng) | 11.48 | 4.81 | 374 MiB | 58% | 42% | 43.2% |
| Qwen2.5 Q4_K_M-o4 | 11.50 (0%) | 5.66 (+18%) | 309 MiB | 58% | 25% | 37.9% |
| Qwen2.5 Q4_0-imx | 13.74 (+20%) | 5.50 (+14%) | 331 MiB | 63% | 21% | 34.8% |
| Qwen2.5 Q4_0-o4 (đợt 1) | 14.00 (+21%) | 7.01 (+40%) | 265 MiB | 53% | 8% | 24.2% ❌ |
| Qwen3 Q4_K_M (đối chứng) | 10.45 | 4.58 | 456 MiB | 63% | 0% | 46.2% |
| Qwen3 Q4_K_M-o4 ✅ | 10.47 (0%) | 5.05 (+10%) | 418 MiB | 71% | 0% | 54.5% |
| Qwen3 Q4_0-imx | 10.80 (+3%) | 4.73 (+3%) | 442 MiB | 63% | 0% | 45.5% |
| Qwen3 Q4_0-o4 (đợt 1) | 10.73 (+1%) | 5.52 (+18%) | 403 MiB | 19% | 0% | 4.5% ❌ |

Nguồn:
- Đợt 1 (Q4_0-std/o4, so với Q4_K_M đo cùng đợt 11.54/5.02 và 10.58/4.66): `pibench_q4.log`
- Đợt 2 (Q4_K_M-o4, Q4_0-imx, Q4_K_M đo lại): `pibench_q4b.log`
- Độ chính xác: `pi_quant_eval.json`, từng ca trong `pi_quant_raw/`

md5: pibench_q4.log 1bdc2ab597691b3df6c82e1a61b9f5d7 · pibench_q4b.log 66b8fe7a53d44aaeae4b9f981ede1930 ·
pi_quant_eval.json 854faced0167f9f138506b225231d09d
