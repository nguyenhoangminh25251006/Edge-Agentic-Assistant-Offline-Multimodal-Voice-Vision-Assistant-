"""Play clips on a PC speaker and capture them with the INMP441 on the Pico (real acoustic path).

  # end-to-end test on the board: play held-out clips, count WAKE detections of the live pipeline
  python replay.py live --port COM7 --dev 3 --label wake --n 60
  # re-record a dataset through speaker -> air -> INMP441 -> Pico I2S (train.py reads rr_* like any clip)
  python replay.py record --port COM7 --dev 3 --split train --label wake --n 1500

record: each source clip is played at a random level (far / near talker), captured with 'kws rec',
aligned to the source by cross-correlation, and saved next to it as rr_<source>.wav in the same
split, so no clip crosses from train to test. live: the board runs its normal pipeline (VAD, stride,
smoothing, threshold); only the 'kws stats' detection counter is read before and after.
"""
import argparse
import random
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np
import sounddevice as sd
from scipy.signal import resample_poly

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pi"))
import mic_rec  # noqa: E402
from make_dataset import OUT, read_wav, write_wav  # noqa: E402

PLAY_SR = 44100


def play_async(x16, dev, level, delay=0.12):
    y = resample_poly(x16.astype(np.float32) / 32768, 441, 160)
    y = (y / (np.abs(y).max() + 1e-9) * level).astype(np.float32)

    def go():
        sd.play(y, PLAY_SR, device=dev)
        sd.wait()
    t = threading.Timer(delay, go)
    t.start()
    return t


def align(src, rec):
    """Offset of src inside rec (envelope cross-correlation, robust to the speaker response)."""
    def env(v):
        v = np.abs(v.astype(np.float32))
        return np.convolve(v, np.ones(160) / 160, "same")
    a, b = env(src), env(rec)
    c = np.correlate(b - b.mean(), a - a.mean(), "valid")
    return int(np.argmax(c)), float(c.max() / (np.linalg.norm(a - a.mean()) * np.linalg.norm(b - b.mean()) + 1e-9))


def stats(port):
    o = "".join(mic_rec_run(port, ["kws stats"]))
    import re
    m = re.search(r"(\d+) detections", o)
    return int(m.group(1)) if m else -1, o


def mic_rec_run(port, cmds):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pi"))
    import pico_shell
    return pico_shell.run(port, cmds, wait=0.5, idle=0.5)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["live", "record"])
    ap.add_argument("--port", default="COM7")
    ap.add_argument("--dev", type=int, default=3, help="sounddevice output index (python -m sounddevice)")
    ap.add_argument("--split", default="test")
    ap.add_argument("--label", default="wake")
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--glob", default="*.wav")
    ap.add_argument("--level", type=float, nargs=2, default=[0.015, 0.06],
                    help="playback amplitude range (this speaker 10 cm from the mic: 0.06 = near-clipping)")
    ap.add_argument("--gap", type=float, default=2.0, help="live: seconds between clips")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    rnd = random.Random(a.seed)
    src_dir = OUT / a.split / a.label
    files = sorted(f for f in src_dir.glob(a.glob) if not f.name.startswith(("rr_", "real_")))
    rnd.shuffle(files)
    files = files[:a.n]

    if a.mode == "live":
        d0, _ = stats(a.port)
        groups = {}
        for i, f in enumerate(files):
            x = read_wav(f)
            before, _ = stats(a.port)
            play_async(x, a.dev, rnd.uniform(*a.level), delay=0).join()
            time.sleep(a.gap)
            after, o = stats(a.port)
            g = f.name.split("_")[0] if not f.name.startswith("ac_") else "_".join(f.name.split("_")[:3])
            r = groups.setdefault(g, [0, 0])
            r[0] += 1
            r[1] += int(after > before)
            print(f"{i + 1:3d}/{len(files)} {f.name[:40]:40s} {'WAKE' if after > before else '-'}", flush=True)
        d1, o = stats(a.port)
        print(f"\n{a.split}/{a.label}: {d1 - d0} detections for {len(files)} clips")
        for g, (n, k) in sorted(groups.items()):
            print(f"  {g:24s} {k}/{n}")
        print(o.strip().splitlines()[-3:] if o else "")
        return

    kept = 0
    for i, f in enumerate(files):
        out = src_dir / f"rr_{f.name}"
        if out.exists():
            continue
        x = read_wav(f).astype(np.int16)
        t = play_async(x, a.dev, rnd.uniform(*a.level))
        rec = mic_rec.grab(a.port, 2000)
        t.join()
        if len(rec) < 28000:  # a few hex lines can be lost to interleaved log output
            continue
        off, score = align(x, rec)
        seg = rec[off:off + 16000]
        if (np.abs(seg) > 32000).mean() > 0.001:
            print(f"{i + 1}/{len(files)} {f.name} skip (clipped)", flush=True)
            continue
        if a.label == "wake" and score < 0.3:  # speech not captured (port hiccup, clipped, ...)
            print(f"{i + 1}/{len(files)} {f.name} skip (corr {score:.2f})", flush=True)
            continue
        write_wav(out, seg.astype(np.int16))
        kept += 1
        if i % 50 == 0:
            print(f"{i + 1}/{len(files)} {f.name} off {off} corr {score:.2f} {mic_rec.report(rec)[:60]}",
                  flush=True)
    print("kept", kept)


if __name__ == "__main__":
    main()
