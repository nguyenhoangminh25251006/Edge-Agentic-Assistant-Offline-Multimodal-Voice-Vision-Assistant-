"""How heavy is the belt CV on a Raspberry Pi? Detector + shield check per frame, for 1, 2 and 4 ONNX Runtime threads.

Per setting it reports: wall time per frame (detector, shield check), CPU time per frame (all threads together,
from the process's rusage), cores in use (= CPU time / wall time), CPU cycles per frame (= CPU time x the clock the
cores actually ran at, read from cpufreq while running), and the SoC temperature / throttle flags.

    python pi_bench.py --onnx models/best_416.onnx --frames ~/eaa/frames/belt_run3_light
    python pi_bench.py --onnx models/best_416.onnx --camera 0     # also: camera fps on its own
"""
import argparse
import glob
import os
import resource
import subprocess
import threading
import time
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

from eval_real import detect
from shield_check import judge, samples, whole


def cpu_s():
    r = resource.getrusage(resource.RUSAGE_SELF)
    return r.ru_utime + r.ru_stime


def soc():
    try:
        t = subprocess.run(["vcgencmd", "measure_temp"], capture_output=True, text=True).stdout.strip()
        th = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True).stdout.strip()
        return f"{t} {th}"
    except FileNotFoundError:
        return "vcgencmd not found"


class FreqSampler(threading.Thread):
    """Mean clock of the 4 cores (MHz) while the benchmark runs."""

    def __init__(self):
        super().__init__(daemon=True)
        self.vals, self.stop = [], False

    def run(self):
        files = sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"))
        while not self.stop:
            self.vals.append(np.mean([int(open(f).read()) for f in files]) / 1000)
            time.sleep(0.1)


def bench(onnx, imgs, threads, on, off):
    so = ort.SessionOptions()
    so.intra_op_num_threads = threads
    so.inter_op_num_threads = 1
    sess = ort.InferenceSession(onnx, so, providers=["CPUExecutionProvider"])
    for img in imgs[:5]:  # warm-up
        detect(sess, img)
    fs = FreqSampler()
    fs.start()
    t_det, t_ncc, n_full = 0.0, 0.0, 0
    c0, w0 = cpu_s(), time.perf_counter()
    for img in imgs:
        t = time.perf_counter()
        d = detect(sess, img)
        t_det += time.perf_counter() - t
        if d and whole(d, img.shape[1], img.shape[0]):
            t = time.perf_counter()
            judge(img, d, on, off)
            t_ncc += time.perf_counter() - t
            n_full += 1
    wall, cpu = time.perf_counter() - w0, cpu_s() - c0
    fs.stop = True
    fs.join()
    mhz = float(np.mean(fs.vals)) if fs.vals else float("nan")
    n = len(imgs)
    print(f"threads {threads}: detector {1000 * t_det / n:6.1f} ms/frame -> {n / wall:4.1f} fps | "
          f"shield check {1000 * t_ncc / max(n_full, 1):4.1f} ms | CPU {1000 * cpu / n:6.1f} ms/frame = "
          f"{cpu / wall:3.2f} cores busy | {mhz:4.0f} MHz -> {cpu * mhz * 1e6 / n / 1e9:4.2f} G cycles/frame | {soc()}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--onnx", required=True)
    ap.add_argument("--frames", help="folder of recorded frames")
    ap.add_argument("--camera", type=int, help="grab frames from this camera instead (and time the camera alone)")
    ap.add_argument("--n", type=int, default=100, help="frames per setting")
    ap.add_argument("--threads", type=int, nargs="+", default=[1, 2, 4])
    a = ap.parse_args()
    print(f"{os.cpu_count()} CPUs, onnxruntime {ort.__version__}, opencv {cv2.__version__}, start {soc()}")
    if a.camera is not None:
        cap = cv2.VideoCapture(a.camera, cv2.CAP_V4L2)
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        for _ in range(10):
            cap.read()
        imgs, t = [], time.perf_counter()
        while len(imgs) < a.n:
            ok, img = cap.read()
            if ok:
                imgs.append(img)
        dt = time.perf_counter() - t
        print(f"camera alone: {len(imgs) / dt:4.1f} fps at {imgs[0].shape[1]}x{imgs[0].shape[0]}")
        cap.release()
    else:
        files = sorted(glob.glob(str(Path(a.frames).expanduser() / "*.jpg")))
        step = max(1, len(files) // a.n)
        imgs = [cv2.imread(f) for f in files[::step][: a.n]]
    on, off = samples()
    for th in a.threads:
        bench(a.onnx, imgs, th, on, off)


if __name__ == "__main__":
    main()
