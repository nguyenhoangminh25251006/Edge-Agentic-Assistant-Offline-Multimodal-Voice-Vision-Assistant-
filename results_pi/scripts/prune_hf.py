"""Drop N consecutive decoder layers from Qwen3-0.6B (HF) where they change the hidden state least.
  python results_pi/scripts/prune_hf.py N TRAIN_JSONL
Layer choice: angular distance between the input of layer l and the input of layer l+N, averaged over
all tokens of 200 training conversations (Gromov et al. 2024, "The Unreasonable Ineffectiveness of the
Deeper Layers"). Writes C:/model_cache/hf/Qwen3-0.6B-L{28-N} and results_pi/prune_L{28-N}.json.
"""
import json
import sys
from pathlib import Path

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

N, train = int(sys.argv[1]), sys.argv[2]
SRC = Path("C:/model_cache/hf/Qwen3-0.6B")
tok = AutoTokenizer.from_pretrained(SRC)
model = AutoModelForCausalLM.from_pretrained(SRC, torch_dtype=torch.bfloat16).cuda().eval()
L = model.config.num_hidden_layers
DST = Path(f"C:/model_cache/hf/Qwen3-0.6B-L{L - N}")
assert not DST.exists(), f"{DST} exists"
tmpl = Path("qwen3_cachefix.jinja").read_text(encoding="utf-8")
rows = [json.loads(x) for x in open(train, encoding="utf-8")][:200]
dist = torch.zeros(L - N + 1, dtype=torch.float64)
count = 0
with torch.no_grad():
    for row in rows:
        text = tok.apply_chat_template(row["messages"], tools=row.get("tools"), tokenize=False,
                                       chat_template=tmpl, enable_thinking=False)
        ids = tok(text, return_tensors="pt").input_ids.cuda()
        hs = model(ids, output_hidden_states=True).hidden_states   # L+1 tensors: input of layer 0..L-1, final
        h = [x[0].float() for x in hs]
        for l in range(L - N + 1):
            cos = torch.nn.functional.cosine_similarity(h[l], h[l + N], dim=-1).clamp(-1, 1)
            dist[l] += (torch.arccos(cos) / torch.pi).sum().item()
        count += ids.shape[1]
dist /= count
best = int(torch.argmin(dist[:L - N]))   # never drop the last layer (it feeds the final norm)
drop = list(range(best, best + N))
print("angular distance per start layer:", [round(x, 3) for x in dist.tolist()])
print("drop layers", drop)
keep = [i for i in range(L) if i not in drop]
model.model.layers = torch.nn.ModuleList([model.model.layers[i] for i in keep])
for new, layer in enumerate(model.model.layers):
    layer.self_attn.layer_idx = new
model.config.num_hidden_layers = len(keep)
if getattr(model.config, "layer_types", None):
    model.config.layer_types = [model.config.layer_types[i] for i in keep]
model.save_pretrained(DST)
tok.save_pretrained(DST)
Path(f"results_pi/prune_L{L - N}.json").write_text(json.dumps(
    {"N": N, "dist": dist.tolist(), "drop": drop, "keep": keep, "tokens": count}, indent=1), encoding="utf-8")
print("saved", DST)
