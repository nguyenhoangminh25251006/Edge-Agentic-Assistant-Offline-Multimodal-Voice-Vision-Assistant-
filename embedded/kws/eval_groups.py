"""Per-accent breakdown of an int8 model on the held-out test clips.

  python eval_groups.py artifacts/kws_s.tflite [--thr 0.95] [--tag old_s]

Groups come from the file names: ac_<src>_<lang>_* (gen_accent.py: vi / ko / zh / hi),
en_* / sapi_* (held-out western TTS voices), sc_* (Speech Commands, real people).
Each clip is scored clean and with 2 augmented copies (factory noise, reverb, gain, shift),
the same augmentation as train.py. Miss = wake clip below threshold; false accept =
non-wake clip at or above threshold (per clip, not per hour: see eval_stream.py for that).
"""
import argparse
import json
import re
from pathlib import Path

import numpy as np

from train import ART, LABELS, OUT, Aug, Int8Model, fe, read_wav

LANG = {"vi": "Vietnamese", "ko": "Korean", "zh": "Mandarin", "hi": "Hindi"}


def group_of(stem):
    if stem.startswith("rr_"):
        g = group_of(stem[3:])
        return "" if g == "other" else "INMP441 replay: " + g
    m = re.match(r"ac_(l2a|so)_([a-z]{2})_", stem)
    if m:
        return f"{LANG.get(m.group(2), m.group(2))} ({'L2-ARCTIC' if m.group(1) == 'l2a' else 'speechocean'})"
    if stem.startswith("real_"):
        return "REAL voices (mic_rec.py --collect)"
    if stem.startswith(("en_", "sapi_")):
        return "western TTS (held-out voices)"
    if stem.startswith("sc_"):
        return "Speech Commands (real)"
    return "other"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("model")
    ap.add_argument("--thr", type=float, default=0.95)
    ap.add_argument("--tag", default=None)
    ap.add_argument("--copies", type=int, default=2)
    a = ap.parse_args()
    m8 = Int8Model(Path(a.model).read_bytes())
    aug = Aug(np.random.default_rng(11))
    res = {}
    for lab in ["wake", "unknown"]:
        for f in sorted((OUT / "test" / lab).glob("*.wav")):
            g = group_of(f.stem)
            if g in ("other", ""):
                continue
            x = read_wav(f)
            r = res.setdefault(g, {"wake_n": 0, "miss": 0, "neg_n": 0, "fa": 0})
            for k in range(1 + a.copies):
                pcm = x.astype(np.int16) if k == 0 else aug(x)
                p = m8(fe.mfcc(pcm, fe.NFRAMES))[2]
                if lab == "wake":
                    r["wake_n"] += 1
                    r["miss"] += int(p < a.thr)
                else:
                    r["neg_n"] += 1
                    r["fa"] += int(p >= a.thr)
    out = {}
    print(f"{a.model}  thr {a.thr}")
    print(f"{'group':42s} {'wake':>5s} {'miss %':>7s} {'neg':>6s} {'FA %':>6s}")
    for g in sorted(res):
        r = res[g]
        miss = 100 * r["miss"] / r["wake_n"] if r["wake_n"] else None
        fa = 100 * r["fa"] / r["neg_n"] if r["neg_n"] else None
        out[g] = {**r, "miss_pct": miss, "fa_pct": fa}
        print(f"{g:42s} {r['wake_n']:5d} {miss if miss is not None else float('nan'):7.1f} "
              f"{r['neg_n']:6d} {fa if fa is not None else float('nan'):6.2f}")
    if a.tag:
        (ART / f"groups_{a.tag}.json").write_text(json.dumps({"model": a.model, "thr": a.thr,
                                                              "groups": out}, indent=1))


if __name__ == "__main__":
    main()
