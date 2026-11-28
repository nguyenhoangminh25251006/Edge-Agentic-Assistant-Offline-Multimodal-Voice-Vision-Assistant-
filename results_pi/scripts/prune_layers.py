"""Speed probe only: copy a GGUF keeping the first K-1 blocks + the last block (weights not healed).
  python results_pi/scripts/prune_layers.py IN.F16.gguf OUT.gguf K
The output is for llama-bench timing; its answers are meaningless until it is retrained.
"""
import re
import sys
from pathlib import Path

import gguf

src, dst, keep = sys.argv[1], Path(sys.argv[2]), int(sys.argv[3])
assert not dst.exists(), f"{dst} exists"
r = gguf.GGUFReader(src)
arch = r.fields["general.architecture"].contents()
n = r.fields[f"{arch}.block_count"].contents()
kept = list(range(keep - 1)) + [n - 1]
remap = {old: new for new, old in enumerate(kept)}

w = gguf.GGUFWriter(str(dst), arch)
for name, f in r.fields.items():
    if name.startswith("GGUF.") or name == "general.architecture":
        continue
    if name == f"{arch}.block_count":
        w.add_uint32(name, keep)
        continue
    vt = f.types[0]
    if vt == gguf.GGUFValueType.ARRAY:
        w.add_key_value(name, f.contents(), vt, sub_type=f.types[-1])
    else:
        w.add_key_value(name, f.contents(), vt)
for t in r.tensors:
    m = re.match(r"blk\.(\d+)\.(.*)", t.name)
    if m:
        old = int(m.group(1))
        if old not in remap:
            continue
        name = f"blk.{remap[old]}.{m.group(2)}"
    else:
        name = t.name
    w.add_tensor(name, t.data, raw_dtype=t.tensor_type)
w.write_header_to_file()
w.write_kv_data_to_file()
w.write_tensors_to_file()
w.close()
print(dst, "blocks", n, "->", keep)
