"""Bảng quant của model ĐÃ fine-tune (cùng 10 bản như bảng Pi-quant của model gốc), để chọn bản quant SAU fine-tune.

  ABN_BASE=Qwen3-0.6B ABN_TAG=Q3ns0 python ft_quant_matrix.py build     -> runs/<run>/quants/*.gguf
  ABN_BASE=Qwen3-0.6B ABN_TAG=Q3ns0 python ft_quant_matrix.py eval      -> results/ft_quant_<tag>.json (GPU, 4 bộ chấm)
  (Qwen2.5: ABN_TAG=ABn, base mặc định)

Định nghĩa giống bảng gốc (results_pi/scripts/pibench_q4*.sh, pi_quant_eval.py):
  std  = mặc định llama-quantize          o4  = --output-tensor-type q4_0 --token-embedding-type q4_0
  imx  = imatrix trên wiki.test.raw (100 chunk x 512)
  himx = imatrix "lai": wiki 100k ký tự + 160 mẫu train render đúng chat template (imatrix_<tag> có sẵn của abn_native)
"""
import json
import os
import re
import sys
from pathlib import Path

import abn_native as A   # đọc ABN_BASE / ABN_TAG từ môi trường

O4 = ["--output-tensor-type", "q4_0", "--token-embedding-type", "q4_0"]
WIKI_IMX = A.RUN / f"imatrix_wiki_{A.TAG}.gguf"
QDIR = A.RUN / "quants"
VARIANTS = {   # tên: (kiểu, imatrix, o4)
    "Q4_K_M": ("Q4_K_M", None, False), "Q4_K_M-o4": ("Q4_K_M", None, True),
    "Q4_K_M-himx": ("Q4_K_M", "himx", False), "Q4_K_M-himx-o4": ("Q4_K_M", "himx", True),
    "IQ4_XS-himx": ("IQ4_XS", "himx", False), "IQ4_NL-himx": ("IQ4_NL", "himx", False),
    "Q4_0-std": ("Q4_0", None, False), "Q4_0-o4": ("Q4_0", None, True),
    "Q4_0-imx": ("Q4_0", "imx", False), "Q4_0-imx-o4": ("Q4_0", "imx", True),
}


def path(v):
    return QDIR / f"{A.BASE}-{A.TAG}.{v}.gguf"


def build():
    QDIR.mkdir(parents=True, exist_ok=True)
    assert A.F16.exists() and A.IMATRIX.exists(), "chạy abn_native.py all trước"
    if not WIKI_IMX.exists():   # CPU (-ngl 0) để không giành GPU với lượt train đang chạy
        A.mc._run([A.mc.find_llama_bin("llama-imatrix", A.LLAMA_DIR), "-m", str(A.F16), "-f", "wiki.test.raw",
                   "-o", str(WIKI_IMX), "-c", "512", "--chunks", "100", "-ngl", "0"])
    for v, (qt, imx, o4) in VARIANTS.items():
        out = path(v)
        if not out.exists():
            args = (["--imatrix", str(A.IMATRIX if imx == "himx" else WIKI_IMX)] if imx else []) + (O4 if o4 else [])
            A.mc._run([A.mc.find_llama_bin("llama-quantize", A.LLAMA_DIR), *args, str(A.F16), str(out), qt])
        print(f"{v:16s} {out.stat().st_size / 2**20:7.1f} MiB", flush=True)


def evaluate():
    sets = {"ood": A.ood.make_cases(), "156": A.T.make_cases(), "held": json.load(open(A.HELD_FILE, encoding="utf-8")),
            "probe": A.probe.make_cases()}
    train_keys = set()
    for line in open(A.TRAIN_FILE, encoding="utf-8"):
        u = json.loads(line)["messages"][1]["content"].split("\n", 1)[-1].removesuffix(A.NO_THINK)
        train_keys.add(A.M.mask_numbers(A.M.normalize(u)))
    sets["ood"] = [c for c in sets["ood"] if A.M.mask_numbers(A.M.normalize(c["context"]["user_prompt"])) not in train_keys]
    ref = next(c for c in A.st.all_configs() if c["name"] == A.BASE and c["quant"] == "F16")
    raw = Path(f"results/raw/ft_quant/{A.TAG}"); raw.mkdir(parents=True, exist_ok=True)
    sfx = os.environ.get("FTQ_SUFFIX", "")          # vd "_kvq8" khi SLM_SERVER_EXTRA="-fa on -ctk q8_0 -ctv q8_0"
    raw = Path(f"results/raw/ft_quant/{A.TAG}{sfx}"); raw.mkdir(parents=True, exist_ok=True)
    outf = Path(f"results/ft_quant_{A.TAG.lower()}{sfx}.json")
    out = json.load(open(outf, encoding="utf-8")) if outf.exists() else {"ood_n": len(sets["ood"]), "table": {},
                                                                          "server_extra": os.environ.get("SLM_SERVER_EXTRA", "")}
    for v in os.environ.get("FTQ_VARIANTS", " ".join(VARIANTS)).split():
        if v in out["table"]:
            continue
        cfg = dict(ref, file=path(v), label=f"{A.TAG} {v}")
        res = {}
        with A.st.server(cfg, n_ctx=4096, gpu_layers=A.st.GPU_LAYERS) as srv:
            srv.ask(A.native_messages(sets["156"][0]), tools=A.TOOLS, max_tokens=8, cache_prompt=True)
            for sname, cases in sets.items():
                rows = [A.ask_native(srv, c) for c in cases]
                with open(raw / f"{re.sub(r'[^A-Za-z0-9.-]+', '_', v)}__{sname}.jsonl", "w", encoding="utf-8") as fh:
                    fh.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
                res[sname] = A.summarize(rows)
        res["file_mib"] = round(path(v).stat().st_size / 2**20, 1)
        out["table"][v] = res
        outf.write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")   # lưu sau mỗi bản
        print(v, json.dumps({k: (x["3_end2end"], x["1_over_trigger"]) for k, x in res.items() if isinstance(x, dict)}), flush=True)


if __name__ == "__main__":
    {"build": build, "eval": evaluate}[sys.argv[1]]()
