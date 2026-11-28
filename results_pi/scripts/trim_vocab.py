"""Trim the vocabulary of a tied-embedding Qwen3 GGUF (same weights, smaller output layer).
  python results_pi/scripts/trim_vocab.py IN.F16.gguf OUT.F16.gguf K CORPUS_FILE...
Kept tokens = ids < K, every token the corpus tokenizes to, all added/special tokens (id >= 151643),
and the two parts of every kept merge (so BPE still reaches every kept token).
A merge is kept only if its result and both parts are kept; any text still tokenizes (byte tokens are < K).
"""
import json
import sys
from pathlib import Path

import gguf
import numpy as np
from transformers import AutoTokenizer

src, dst, K, corpus = sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4:]
assert not dst.exists(), f"{dst} exists"
r = gguf.GGUFReader(src)
F = r.fields
tokens = [bytes(F["tokenizer.ggml.tokens"].parts[i]).decode("utf-8") for i in F["tokenizer.ggml.tokens"].data]
ttype = [int(F["tokenizer.ggml.token_type"].parts[i][0]) for i in F["tokenizer.ggml.token_type"].data]
merges = [bytes(F["tokenizer.ggml.merges"].parts[i]).decode("utf-8") for i in F["tokenizer.ggml.merges"].data]
n = len(tokens)
tid = {t: i for i, t in enumerate(tokens)}
SPECIAL0 = 151643


def strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from strings(v)


tk = AutoTokenizer.from_pretrained("Qwen/Qwen3-0.6B")
used = set()
for path in corpus:
    text = Path(path).read_text(encoding="utf-8")
    texts = [text]
    for line in text.splitlines():
        try:
            texts.extend(strings(json.loads(line)))
        except Exception:
            pass
    for t in texts:
        used.update(tk(t, add_special_tokens=False).input_ids)
keep = set(range(min(K, SPECIAL0))) | used | set(range(SPECIAL0, n))
print("corpus tokens", len(used), "outside <K:", len([u for u in used if K <= u < SPECIAL0]))
changed = True
while changed:      # parts of kept merges must be kept
    changed = False
    for m in merges:
        a, b = m.split(" ")
        res = tid.get(a + b)
        if res in keep and (tid[a] not in keep or tid[b] not in keep):
            keep |= {tid[a], tid[b]}
            changed = True
order = sorted(keep)
new_id = {old: i for i, old in enumerate(order)}
kept_merges = [m for m in merges if all(tid.get(x) in keep for x in (*m.split(" "), m.replace(" ", "")))]
print("vocab", n, "->", len(order), "merges", len(merges), "->", len(kept_merges))

arch = F["general.architecture"].contents()
w = gguf.GGUFWriter(str(dst), arch)
for name, f in F.items():
    if name.startswith("GGUF.") or name == "general.architecture":
        continue
    if name == "tokenizer.ggml.tokens":
        w.add_token_list([tokens[i] for i in order])
    elif name == "tokenizer.ggml.token_type":
        w.add_token_types([ttype[i] for i in order])
    elif name == "tokenizer.ggml.merges":
        w.add_token_merges(kept_merges)
    elif name.endswith("_token_id"):
        w.add_uint32(name, new_id[int(f.contents())])
    elif f.types[0] == gguf.GGUFValueType.ARRAY:
        w.add_key_value(name, f.contents(), f.types[0], sub_type=f.types[-1])
    else:
        w.add_key_value(name, f.contents(), f.types[0])
idx = np.array(order)
for t in r.tensors:
    data = t.data
    if t.name in ("token_embd.weight", "output.weight"):
        assert data.shape[0] == n
        data = np.ascontiguousarray(data[idx])
    w.add_tensor(t.name, data, raw_dtype=t.tensor_type)
w.write_header_to_file()
w.write_kv_data_to_file()
w.write_tensors_to_file()
w.close()
print("wrote", dst)
