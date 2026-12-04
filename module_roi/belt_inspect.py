"""Belt + shield check: run the belt, judge every board that passes, STOP the belt when a board has no shield.

While the whole module is in view, each frame votes shield on / off (shield_check.py). After 15 votes (about 0.5 s)
the board gets its verdict from the majority. FAIL -> STOP over the B-03 link, so the bad board stops under the camera.
The next board is judged once the module has left the view (no whole module for 10 frames). --max-s stops the belt whatever happens (the belt only runs forward).

    python belt_inspect.py --onnx best_416.onnx --pi-dir <embedded branch>/embedded/pi --link COM6 --max-s 12
    python belt_inspect.py --onnx best_416.onnx --frames ../data/real/belt_run3_light     # replay, no belt
"""
import argparse
import glob
import sys
import time
from pathlib import Path

import cv2
import onnxruntime as ort

from eval_real import detect
from shield_check import judge, samples, whole


class Inspector:
    def __init__(self, onnx, votes=15, gap=10):
        self.sess = ort.InferenceSession(onnx, providers=["CPUExecutionProvider"])
        self.on, self.off = samples()
        self.n_votes, self.gap = votes, gap
        self.votes, self.missing, self.done = [], 0, False

    def update(self, img):
        """Returns (box, frame vote or None, board verdict 'PASS'/'FAIL' or None)."""
        d = detect(self.sess, img)
        vote = verdict = None
        if d and whole(d, img.shape[1], img.shape[0]):
            self.missing = 0
            if not self.done:
                vote = judge(img, d, self.on, self.off)
                self.votes.append(vote)
                if len(self.votes) == self.n_votes:
                    verdict = "PASS" if sum(self.votes) > len(self.votes) / 2 else "FAIL"
                    self.done = True
        else:
            self.missing += 1
            if self.missing >= self.gap:  # module gone: ready for the next board
                self.votes, self.done = [], False
        return d, vote, verdict


def replay(a):
    ins = Inspector(a.onnx)
    files = sorted(glob.glob(str(Path(a.frames) / "*.jpg")))
    for f in files:
        _, _, v = ins.update(cv2.imread(f))
        if v:
            print(Path(f).name, "->", v, "(%d of %d votes shield on)" % (sum(ins.votes), len(ins.votes)))


def live(a):
    sys.path.insert(0, a.pi_dir)
    import b03
    from link_test import Link

    def cmd(lk, t, fn, *args):
        cid = lk.next_id()
        lk.acks.pop(cid, None)
        lk.send(t, fn(cid, *args))
        end = time.monotonic() + 1.0
        while cid not in lk.acks and time.monotonic() < end:
            time.sleep(0.005)
        return lk.acks.get(cid)

    ins = Inspector(a.onnx)
    cap = cv2.VideoCapture(a.camera, cv2.CAP_MSMF)  # 30 fps on this webcam (CH-91)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    for _ in range(15):
        cap.read()
    lk = Link(a.link, show_telem=False)
    lk.verbose = False
    lk.start()
    end = time.monotonic() + 3
    while not lk.synced and time.monotonic() < end:
        time.sleep(0.02)
    if not lk.synced:
        sys.exit("no HELLO_ACK from the MCU")
    time.sleep(0.2)
    if lk.telem.get("state") == 3:
        cmd(lk, b03.CLEAR_FAULT, b03.p_cmd)
    r = cmd(lk, b03.RUN, b03.p_run, 500, 0, a.speed)
    if not r or r[0] != 0:
        lk.running = False
        sys.exit(f"RUN refused: {r}")
    t0 = time.monotonic()
    out = Path(a.save_dir) if a.save_dir else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    n = 0
    try:
        while time.monotonic() - t0 < a.max_s:
            ok, img = cap.read()
            if not ok:
                continue
            if out:
                cv2.imwrite(str(out / f"f_{n:04d}_{time.monotonic() - t0:06.2f}.jpg"), img)
                n += 1
            _, _, v = ins.update(img)
            if v:
                print(f"{time.monotonic() - t0:5.1f} s  board -> {v}")
                if v == "FAIL":
                    print("STOP: shield missing", cmd(lk, b03.STOP, b03.p_stop, 500))
                    return
        print("time limit, STOP", cmd(lk, b03.STOP, b03.p_stop, 500))
    finally:
        if lk.telem.get("state") == 2:
            cmd(lk, b03.STOP, b03.p_stop, 500)
        lk.running = False
        cap.release()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--onnx", required=True)
    ap.add_argument("--frames", help="replay a recorded run instead of driving the belt")
    ap.add_argument("--pi-dir", help="embedded/pi of the embedded branch (B-03 link code)")
    ap.add_argument("--link", default="COM6")
    ap.add_argument("--camera", type=int, default=0)
    ap.add_argument("--speed", type=int, default=13, help="mm/s")
    ap.add_argument("--max-s", type=float, default=25.0, help="safety: stop the belt after this long")
    ap.add_argument("--save-dir", help="also save every frame here")
    a = ap.parse_args()
    replay(a) if a.frames else live(a)


if __name__ == "__main__":
    main()
