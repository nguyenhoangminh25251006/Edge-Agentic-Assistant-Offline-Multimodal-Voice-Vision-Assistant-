"""So v2g và v2i: bộ v2 (results/*_v2eval*.json) + bộ cũ chấm lại có guard (results/raw/<tag>/), cùng luật cho mọi model.
  python results_pi/scripts/v2i_compare.py  -> results/v2i_compare.json
"""
import glob
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "finetuning")]
os.chdir(ROOT)
import guard_eval as G  # noqa: E402

V2KEYS = ["report", "chat", "ask", "follow", "recheck", "incident", "recent", "incident_long", "both_high", "unchecked_normal"]
out = {}
for tag in ["Q3v2gs0", "Q3v2gs1", "Q3v2gs2", "Q3v2is0", "Q3v2is1", "Q3v2is2"]:
    row = {}
    v2 = sorted(glob.glob(f"results/{tag.lower()}_q4_k_m-himx-o4_v2eval*.json"), key=lambda p: ("v2icases_final" not in p, "v2icases" not in p))
    if v2:     # v2g: file chấm lại cùng lượt với v2i (_v2icases) nếu có
        row["v2_file"] = v2[0]
        s = json.load(open(v2[0], encoding="utf-8"))["summary"]
        row.update({k: s.get(k) for k in V2KEYS})
    for sname in ("156", "held", "ood", "probe"):
        f = f"results/raw/{tag.lower()}/{tag}_Q4_K_M-himx-o4__{sname}.jsonl"
        if Path(f).exists():
            g = G.rescore_saved(f)["after"]
            row[sname] = g["correct_need_tool"]
            row[sname + "_OT"] = g["over_trigger"]
            row[sname + "_real_stops_blocked"] = len(G.rescore_saved(f)["real_stops_blocked"])
    out[tag] = row
    print(tag, {k: v for k, v in row.items() if k != "v2_file"})
Path("results/v2i_compare.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
