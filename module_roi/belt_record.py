"""Run the belt for a fixed time and save every webcam frame (MSMF, 640 x 480), for real test data.

The belt only runs forward (away from the motor end): keep --secs short enough that the board ahead does not
reach the far end. At 13 mm/s, 9.5 s brings a board from the motor end to the middle of the camera view.

    python belt_record.py --pi-dir ../../repo/embedded/pi --link COM6 --secs 9.5 --out ../data/real/belt_run3_light
(--pi-dir: embedded/pi of the embedded branch, for the B-03 link code)
"""
import argparse, sys, time
from pathlib import Path
import cv2

def cmd(lk, t, fn, *args, timeout=1.0):
    cid = lk.next_id(); lk.acks.pop(cid, None); lk.send(t, fn(cid, *args))
    end = time.monotonic() + timeout
    while cid not in lk.acks and time.monotonic() < end: time.sleep(0.005)
    return lk.acks.get(cid)

ap = argparse.ArgumentParser()
ap.add_argument("--link", default="COM6"); ap.add_argument("--speed", type=int, default=13)
ap.add_argument("--secs", type=float, default=8.0); ap.add_argument("--out", required=True)
ap.add_argument("--pi-dir", required=True)
a = ap.parse_args()
sys.path.insert(0, a.pi_dir)
import b03  # noqa: E402
from link_test import Link  # noqa: E402
out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
cap = cv2.VideoCapture(0, cv2.CAP_MSMF)
cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640); cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
for _ in range(15): cap.read()
lk = Link(a.link, show_telem=False); lk.verbose = False; lk.start()
end = time.monotonic() + 3
while not lk.synced and time.monotonic() < end: time.sleep(0.02)
if not lk.synced: sys.exit("no HELLO_ACK")
time.sleep(0.2)
if lk.telem.get("state") == 3: print("clear fault", cmd(lk, b03.CLEAR_FAULT, b03.p_cmd, 500))
r = cmd(lk, b03.RUN, b03.p_run, 500, 0, a.speed); print("RUN", r)
if not r or r[0] != 0: lk.running = False; sys.exit("RUN refused")
t0 = time.monotonic(); n = 0; stopped = None
try:
    while True:
        ok, f = cap.read()
        now = time.monotonic() - t0
        if ok: cv2.imwrite(str(out / f"f_{n:04d}_{now:06.2f}.jpg"), f); n += 1
        if stopped is None and now >= a.secs:
            print("STOP", cmd(lk, b03.STOP, b03.p_stop, 500)); stopped = now
        if stopped is not None and now - stopped > 2.0: break
finally:
    if stopped is None: cmd(lk, b03.STOP, b03.p_stop, 500)
    lk.running = False; cap.release()
print("frames", n, "state", lk.telem.get("state"))
