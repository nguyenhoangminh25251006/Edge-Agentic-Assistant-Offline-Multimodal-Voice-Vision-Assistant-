"""Belt + shield check. The belt runs; when a board's module reaches the middle of the view the belt STOPs, the
standing board is judged on 15 sharp frames (shield on / off, shield_check.py), the verdict is printed and the belt
runs on to the next board (continuous; --hold-on-fail keeps it stopped on FAIL instead). Ctrl+C (or q in the --show window) stops the belt;
--max-s limits the belt running time. Replay mode (--frames) judges a recorded run without stopping.

    python belt_inspect.py --onnx best_416.onnx --pi-dir <embedded branch>/embedded/pi --link COM6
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
    def __init__(self, onnx, votes=15, gap=10, threads=0):
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads  # 0 = ONNX Runtime default (all cores)
        self.sess = ort.InferenceSession(onnx, so, providers=["CPUExecutionProvider"])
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


def show(img, d, full, state, last, stop_y):
    """Camera window: module box, stop line, belt state, last verdict. Returns True when q is pressed."""
    h, w = img.shape[:2]
    cv2.line(img, (0, int(stop_y)), (w, int(stop_y)), (0, 200, 255), 1)
    if d is not None:
        col = (0, 200, 0) if full else (200, 200, 200)
        cv2.rectangle(img, (int(d[0]), int(d[1])), (int(d[2]), int(d[3])), col, 2)
    cv2.putText(img, state, (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
    if last:
        col = (0, 200, 0) if last.startswith("PASS") else (0, 0, 255)
        cv2.putText(img, last, (10, 55), cv2.FONT_HERSHEY_SIMPLEX, 0.8, col, 2)
    cv2.imshow("belt inspect (q = stop)", img)
    return cv2.waitKey(1) & 0xFF == ord("q")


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

    ins = Inspector(a.onnx, votes=a.votes, threads=a.threads)
    cam = int(a.camera) if str(a.camera).isdigit() else a.camera
    linux = sys.platform.startswith("linux")
    if linux:  # Raspberry Pi: V4L2, MJPG, and only 1 buffered frame (else the frames we judge are seconds old)
        cap = cv2.VideoCapture(cam, cv2.CAP_V4L2)
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    else:
        cap = cv2.VideoCapture(cam, cv2.CAP_MSMF)  # 30 fps on this webcam (CH-91)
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
        print("clear fault", cmd(lk, b03.CLEAR_FAULT, b03.p_cmd, 500))
    r = cmd(lk, b03.RUN, b03.p_run, 500, 0, a.speed)
    if not r or r[0] != 0:
        lk.running = False
        sys.exit(f"RUN refused: {r}")
    t0 = time.monotonic()
    run_s, run_since = 0.0, t0  # belt running time, for the safety limit
    out = Path(a.save_dir) if a.save_dir else None
    if out:
        out.mkdir(parents=True, exist_ok=True)
    n = 0
    state = "run"  # run -> settle -> judge -> (PASS) leave -> run   |   (FAIL) hold
    t_state, votes, gone = t0, [], 0
    prev_cy = 1e9  # at start, a board already under the camera counts as coming from below
    last = ""  # last verdict, shown in the window

    def frame():
        nonlocal n
        if linux:
            cap.grab()  # drop the frame that waited in the buffer while we were busy
        t_fail = time.monotonic()
        while True:
            ok, img = cap.read()
            if ok:
                break
            if time.monotonic() - t_fail > 2.0:  # camera unplugged / dead: never let the belt run blind
                print("camera lost, STOP", cmd(lk, b03.STOP, b03.p_stop, 500))
                raise SystemExit("camera lost")
            time.sleep(0.05)
        if out:
            cv2.imwrite(str(out / f"f_{n:04d}_{time.monotonic() - t0:06.2f}.jpg"), img)
            n += 1
        return img

    try:
        while True:
            now = time.monotonic()
            if a.max_s and state in ("run", "leave") and run_s + now - run_since > a.max_s:
                print(f"{now - t0:5.1f} s  belt time limit, STOP", cmd(lk, b03.STOP, b03.p_stop, 500))
                return
            img = frame()
            d = detect(ins.sess, img)
            full = d is not None and whole(d, img.shape[1], img.shape[0])
            cy = (d[1] + d[3]) / 2 if full else None
            crossed = state == "run" and cy is not None and prev_cy is not None and cy <= a.stop_y < prev_cy
            if state == "run" and d is not None:
                # any detection, also a module still cut by the bottom edge: its centre is then below the line, so
                # the first whole view of it counts as a crossing even when the stop line is low (slow Pi: 400)
                prev_cy = (d[1] + d[3]) / 2
            if crossed:
                # a new module (they come in at the bottom) has crossed the stop line: STOP, the ramp carries it a
                # few mm further. Crossing, not just "above the line": a judged board that is lost for a few frames
                # near the top edge and found again must not stop the belt a second time.
                cmd(lk, b03.STOP, b03.p_stop, 500)
                run_s += now - run_since
                print(f"{now - t0:5.1f} s  board in view, STOP")
                state, t_state = "settle", now
            elif state == "settle" and now - t_state > a.settle_s:
                state, votes = "judge", []
            elif state == "judge":
                if full:
                    votes.append(judge(img, d, ins.on, ins.off))
                if len(votes) == ins.n_votes or now - t_state > a.settle_s + 3:
                    if not votes:
                        print(f"{now - t0:5.1f} s  whole module not in view after the stop: cannot judge, belt held")
                        return
                    verdict = "PASS" if sum(votes) > len(votes) / 2 else "FAIL"
                    print(f"{now - t0:5.1f} s  {verdict} ({sum(votes)} of {len(votes)} frames shield on)")
                    last = f"{verdict} ({sum(votes)}/{len(votes)})"
                    if verdict == "FAIL" and a.hold_on_fail:
                        print("shield missing: belt held, board under the camera")
                        return
                    r = cmd(lk, b03.RUN, b03.p_run, 500, 0, a.speed)
                    if not r or r[0] != 0:
                        print("RUN refused:", r)
                        return
                    state, run_since, t_state, gone = "leave", time.monotonic(), time.monotonic(), 0
            elif state == "leave":
                gone = 0 if full else gone + 1
                if gone >= 5:  # this board's module is out of sight (two modules never fit in the view at once)
                    state, prev_cy = "run", None
            if a.show and show(img, d, full, state, last, a.stop_y):
                print("q pressed, STOP")
                return
    finally:
        if state in ("run", "leave"):
            cmd(lk, b03.STOP, b03.p_stop, 500)
        lk.running = False
        cap.release()
        if a.show:
            cv2.destroyAllWindows()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--onnx", required=True)
    ap.add_argument("--frames", help="replay a recorded run instead of driving the belt")
    ap.add_argument("--pi-dir", help="embedded/pi of the embedded branch (B-03 link code)")
    ap.add_argument("--link", default="COM6")
    ap.add_argument("--camera", default="0", help="index or device path (Pi: /dev/v4l/by-id/...-video-index0)")
    ap.add_argument("--speed", type=int, default=13, help="mm/s")
    ap.add_argument("--max-s", type=float, default=0, help="stop after this much belt running time (0 = run until Ctrl+C)")
    ap.add_argument("--hold-on-fail", action="store_true", help="keep the belt stopped on FAIL (default: log it and run on)")
    ap.add_argument("--stop-y", type=float, default=266, help="STOP when the module centre reaches this image row "
                    "(the belt moves towards -y; 240 = middle, +26 px for the stopping ramp at 13 mm/s)")
    ap.add_argument("--settle-s", type=float, default=1.0, help="wait after STOP before judging")
    ap.add_argument("--save-dir", help="also save every frame here")
    ap.add_argument("--threads", type=int, default=0, help="ONNX Runtime threads, 0 = all cores (Pi 3: use 3)")
    ap.add_argument("--votes", type=int, default=15, help="frames judged per board")
    ap.add_argument("--show", action="store_true", help="camera window with the module box and verdict (q stops)")
    a = ap.parse_args()
    replay(a) if a.frames else live(a)


if __name__ == "__main__":
    main()
