"""Grab raw mic audio from the Pico ('kws rec') and save it as a WAV, with a quick health check.

  python mic_rec.py COM7 out.wav [--ms 1500] [--n 4]
  python mic_rec.py COM7 --collect wake --count 20 --who p1      # real test set, one file per take

--collect: prompts "say it now", records 1.5 s per take, keeps only takes with speech in them, and saves
%USERPROFILE%/kws/data/clips/test/<label>/real_<who>_<n>.wav (label wake = "Hey Edgie", unknown = anything
else). eval_groups.py then reports these as the "real voices" group.

Prints per take: RMS / peak dBFS, DC offset, how many samples are stuck at one value, and
the share of energy in 100-4000 Hz (speech band). A healthy INMP441 in a quiet room:
RMS around -55..-40 dBFS, speech -35..-20, DC near 0, nothing stuck, most energy below 4 kHz.
"""
import argparse
import re
import time
import wave

import numpy as np
import serial


def grab(port, ms):
    s = serial.Serial(port, 115200, timeout=0.3)
    s.reset_input_buffer()
    s.write(f"\r\nkws rec {ms}\r\n".encode())
    buf, t_end = b"", time.time() + 20
    while b"REC END" not in buf and time.time() < t_end:
        buf += s.read(65536)
    s.close()
    txt = buf.decode(errors="replace")
    hexes = re.findall(r"^([0-9a-f]{4,256})\s*$", txt, re.M)
    x = np.array([int(h[i:i + 4], 16) for h in hexes for i in range(0, len(h), 4)], np.uint16)
    return x.view(np.int16)


def report(x):
    f = x.astype(np.float64) / 32768
    rms = 20 * np.log10(np.sqrt(np.mean((f - f.mean()) ** 2)) + 1e-12)
    peak = 20 * np.log10(np.abs(f).max() + 1e-12)
    vals, cnt = np.unique(x, return_counts=True)
    spec = np.abs(np.fft.rfft((f - f.mean()) * np.hanning(len(f)))) ** 2
    fr = np.fft.rfftfreq(len(f), 1 / 16000)
    band = spec[(fr > 100) & (fr < 4000)].sum() / (spec[fr > 20].sum() + 1e-20)
    return (f"{len(x)} samples  RMS {rms:6.1f} dBFS  peak {peak:6.1f} dBFS  DC {f.mean() * 32768:7.1f}"
            f"  most common value x{cnt.max()}  speech-band energy {100 * band:4.1f}%")


def collect(port, label, count, who, ms):
    from pathlib import Path
    out = Path.home() / "kws" / "data" / "clips" / "test" / label
    out.mkdir(parents=True, exist_ok=True)
    n = len(list(out.glob(f"real_{who}_*.wav")))
    k = 0
    while k < count:
        input(f"[{k + 1}/{count}] Enter, then say {'Hey Edgie' if label == 'wake' else 'something else'} ...")
        x = grab(port, ms)
        f = x.astype(np.float64) / 32768
        e = [20 * np.log10(np.sqrt(np.mean(f[i:i + 320] ** 2)) + 1e-12) for i in range(0, len(f) - 320, 320)]
        if max(e) - np.median(e) < 12:
            print("   no speech heard (level", round(max(e)), "dBFS), again")
            continue
        # keep the loudest 1 s
        c = int(np.argmax(np.convolve(f ** 2, np.ones(4000), "same")))
        o = min(max(0, c - 8000), len(x) - 16000)
        p = out / f"real_{who}_{n + k:03d}.wav"
        with wave.open(str(p), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(x[o:o + 16000].tobytes())
        print("   saved", p.name, report(x[o:o + 16000]))
        k += 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("port")
    ap.add_argument("out", nargs="?", default="mic.wav")
    ap.add_argument("--collect", choices=["wake", "unknown"])
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--who", default="me")
    ap.add_argument("--ms", type=int, default=1500)
    ap.add_argument("--n", type=int, default=1)
    a = ap.parse_args()
    if a.collect:
        collect(a.port, a.collect, a.count, a.who, a.ms)
        raise SystemExit
    allx = []
    for k in range(a.n):
        x = grab(a.port, a.ms)
        print(f"take {k + 1}: {report(x)}")
        allx.append(x)
    x = np.concatenate(allx)
    with wave.open(a.out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(x.tobytes())
    print("saved", a.out)
