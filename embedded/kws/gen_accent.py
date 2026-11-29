"""Asian-accent data for "Hey Edgie" (runs on the GPU, separate venv, see README).

Positives: zero-shot voice cloning with F5-TTS (~3 s per clip on a GTX 1060, ~70% pass Whisper). Each generated "Hey Edgie" copies the
voice (and, partly, the accent) of a real non-native English speaker:
  * L2-ARCTIC, the 16 Asian speakers (Vietnamese HQTV PNV THV TLV, Korean HJK YKWK HKK
    YDCK, Mandarin BWC LXC NCC TXHC, Hindi ASI RRBI TNI SVBI), HuggingFace mirrors
    NathanRoll/l2-arctic-dataset + vuihocrnd/l2-arctic-cleaned;
  * speechocean762 (mispeech/speechocean762): ~250 Mandarin-L1 speakers, adults and children.
Every generated clip is checked by Whisper: a positive is kept only if Whisper hears
"hey edg..", a confusable only if Whisper does NOT hear it. Bad or garbled clips are dropped.
Negatives also include real accented speech (1 s pieces of the reference recordings).

Split by speaker: one L2-ARCTIC speaker per language (TLV, YDCK, TXHC, SVBI) is test only;
speechocean762 speakers are hashed 80/10/10. Files: data/clips/{split}/{wake,unknown}/ac_*.wav,
named ac_<src>_<lang>_<speaker>_<n>.wav so results can be broken down per accent.
License: L2-ARCTIC is CC BY-NC 4.0 and the F5-TTS weights are non-commercial: research use only.
"""
import argparse
import io
import json
import re
import sys
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import soundfile as sf
from scipy.signal import resample_poly

sys.path.insert(0, str(Path(__file__).parent))
from make_dataset import (CONFUSABLE, FACTORY, OUT, DATA, SR, normalise, place,  # noqa: E402
                          split_of, trim, write_wav)

ACC = DATA / "accent"
REFS = ACC / "refs"
L1 = {0: "ar", 1: "hi", 2: "ko", 3: "zh", 4: "es", 5: "vi"}
EXTRA_L1 = {"THV": "vi", "TLV": "vi", "HKK": "ko", "YDCK": "ko", "TXHC": "zh", "SVBI": "hi"}
TEST_SPK = {"TLV", "YDCK", "TXHC", "SVBI"}
# F5-TTS guesses the output length from the text, which is far too short for a 2-word phrase:
# positives use a fixed duration (reference length + 0.55..0.95 s) instead.
WAKE_GEN = ["Hey Edgie.", "Hey, Edgie!", "Hey Edgy.", "Hey Edgy!"]
POS_RE = re.compile(r"^(hey|hay|hei|he)\s*,?\s*(ed|ej|eg|eh?dg|aj|adj)\w*$")


def to16k(x, sr):
    x = x.mean(1) if x.ndim > 1 else x
    if sr != SR:
        g = np.gcd(int(sr), SR)
        x = resample_poly(x, SR // g, int(sr) // g)
    return x.astype(np.float32)


def load_speakers():
    """speaker -> dict(lang, src, utts=[(audio16k float -1..1, text or None)])"""
    spk = {}
    for f in sorted(ACC.glob("l2a_train-*.parquet")):
        for r in pq.read_table(f, columns=["speaker", "l1", "transcript", "audio"]).to_pylist():
            lang = L1[r["l1"]]
            if lang in ("ar", "es"):
                continue
            x, sr = sf.read(io.BytesIO(r["audio"]["bytes"]), dtype="float32")
            spk.setdefault(r["speaker"], {"lang": lang, "src": "l2a", "utts": []})["utts"].append(
                (to16k(x, sr), r["transcript"]))
    for w in sorted((ACC / "l2a_extra").glob("*.wav")):
        s = w.stem.split("_")[0]
        x, sr = sf.read(w, dtype="float32")
        spk.setdefault(s, {"lang": EXTRA_L1[s], "src": "l2a", "utts": []})["utts"].append(
            (to16k(x, sr), None))
    for f in sorted(ACC.glob("so762_*.parquet")):
        for r in pq.read_table(f, columns=["speaker", "text", "audio", "age"]).to_pylist():
            x, sr = sf.read(io.BytesIO(r["audio"]["bytes"]), dtype="float32")
            spk.setdefault("so" + r["speaker"], {"lang": "zh", "src": "so", "utts": []})["utts"].append(
                (to16k(x, sr), r["text"].lower()))
    return spk


def split_for(name, info):
    if info["src"] == "l2a":
        return "test" if name in TEST_SPK else "train"
    return split_of(name)


def norm_text(t):
    return re.sub(r"[^a-z ]", "", t.lower().replace("-", " ")).strip()


class Whisper:
    def __init__(self, name):
        import whisper
        self.m = whisper.load_model(name, device="cuda")

    def __call__(self, x16):
        r = self.m.transcribe(x16.astype(np.float32), language="en", fp16=False,
                              condition_on_previous_text=False, temperature=0.0)
        return r["text"].strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pos-l2a", type=int, default=40, help="positives per L2-ARCTIC train speaker")
    ap.add_argument("--pos-l2a-test", type=int, default=30)
    ap.add_argument("--pos-so", type=int, default=4, help="positives per speechocean762 speaker")
    ap.add_argument("--neg-ratio", type=float, default=0.5, help="TTS confusables per positive")
    ap.add_argument("--real-l2a", type=int, default=60, help="real 1 s pieces per L2-ARCTIC speaker")
    ap.add_argument("--real-so", type=int, default=8)
    ap.add_argument("--nfe", type=int, default=16)
    ap.add_argument("--limit-speakers", type=int, default=0, help="debug: first N speakers")
    ap.add_argument("--seed", type=int, default=7, help="top-up pass: rerun with another seed,"
                    " only the clips that were rejected (missing files) are generated again")
    ap.add_argument("--only-src", choices=["l2a", "so"], default=None)
    a = ap.parse_args()
    rng = np.random.default_rng(a.seed)

    spk = load_speakers()
    names = sorted(spk)
    if a.only_src:
        names = [n for n in names if spk[n]["src"] == a.only_src]
    if a.limit_speakers:
        names = names[:a.limit_speakers] + [n for n in names if n in TEST_SPK][:1]
    print(f"{len(names)} speakers:", {k: sum(1 for n in names if spk[n]['lang'] == k)
                                     for k in ("vi", "ko", "zh", "hi")}, flush=True)

    asr_ref = Whisper("small.en")   # transcribes references without a transcript
    asr_chk = Whisper("base.en")    # checks generated clips
    from f5_tts.api import F5TTS
    tts = F5TTS(device="cuda")
    REFS.mkdir(parents=True, exist_ok=True)
    stats = {}

    for si, name in enumerate(names):
        info = spk[name]
        split = split_for(name, info)
        tag = f"ac_{info['src']}_{info['lang']}_{name}"
        st = stats.setdefault(info["lang"], {"pos_try": 0, "pos_ok": 0, "neg_try": 0, "neg_ok": 0,
                                             "real": 0})
        utts = info["utts"]

        # real accented speech -> negatives
        n_real = a.real_l2a if info["src"] == "l2a" else a.real_so
        for k in range(n_real):
            x = utts[k % len(utts)][0]
            if len(x) < 0.6 * SR:
                continue
            o = int(rng.integers(0, max(1, len(x) - SR)))
            p = OUT / split / "unknown" / f"{tag}_real{k:03d}.wav"
            if not p.exists():
                write_wav(p, normalise(np.pad(x[o:o + SR], (0, max(0, SR - len(x[o:o + SR]))))))
            st["real"] += 1

        # references: 3-9 s utterances
        cands = [u for u in utts if 3 * SR <= len(u[0]) <= 9 * SR] or sorted(
            utts, key=lambda u: -len(u[0]))[:3]
        refs = []
        for j, (x, text) in enumerate(cands[:4]):
            rp = REFS / f"{name}_{j}.wav"
            sf.write(rp, x, SR)
            refs.append((str(rp), text if text else asr_ref(x), len(x) / SR))

        n_pos = (a.pos_l2a_test if split == "test" else a.pos_l2a) if info["src"] == "l2a" else a.pos_so
        n_neg = int(round(n_pos * a.neg_ratio))
        jobs = [("wake", i) for i in range(n_pos)] + [("unknown", i) for i in range(n_neg)]
        for lab, i in jobs:
            p = OUT / split / lab / f"{tag}_{i:03d}.wav"
            if p.exists():
                continue
            ref, ref_text, ref_s = refs[i % len(refs)]
            fix = ref_s + float(rng.uniform(0.55, 0.95)) if lab == "wake" else None
            gen = WAKE_GEN[i % len(WAKE_GEN)] if lab == "wake" else str(
                rng.choice(CONFUSABLE * 3 + FACTORY)).capitalize() + "."
            try:
                wav, sr, _ = tts.infer(ref, ref_text, gen, nfe_step=a.nfe, fix_duration=fix,
                                       speed=float(rng.uniform(0.85, 1.15)),
                                       seed=int(rng.integers(1 << 30)), show_info=lambda *_: None,
                                       progress=None)
            except Exception as e:  # noqa: BLE001
                print("tts fail", name, e, flush=True)
                continue
            x = trim(to16k(np.asarray(wav, np.float32), sr) * 32767)
            heard = norm_text(asr_chk(x / 32767)) if len(x) else ""
            if lab == "wake":
                st["pos_try"] += 1
                ok = 0.25 * SR < len(x) <= SR and POS_RE.match(heard) is not None
                st["pos_ok"] += ok
            else:
                st["neg_try"] += 1
                ok = 0.1 * SR < len(x) and POS_RE.match(heard) is None and "edg" not in heard
                st["neg_ok"] += ok
                if ok and len(x) > SR:
                    o = int(rng.integers(0, len(x) - SR))
                    x = x[o:o + SR]
            if ok:
                write_wav(p, place(normalise(x), rng))
        print(f"[{si + 1}/{len(names)}] {name} {info['lang']} {split}: {json.dumps(st)}", flush=True)

    (ACC / "gen_stats.json").write_text(json.dumps(stats, indent=1))
    print("done", json.dumps(stats))


if __name__ == "__main__":
    main()
