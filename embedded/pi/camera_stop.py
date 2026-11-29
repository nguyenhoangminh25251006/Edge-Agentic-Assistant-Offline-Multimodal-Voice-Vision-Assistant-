"""Stop the object on the belt under the inspection camera (bench version of the Pi's job).

The MCU has no position feedback yet (no encoder, E18 not fitted), so the camera closes the
loop: run the belt, watch the object's leading edge, send STOP early enough that the
controlled ramp ends with the object on the target line (~160 mm from the motor end, the
best camera view). Every run measures where the object really stopped and corrects the
lead for the next one.

    # 1. put the object where the camera view is best, then save that as the target
    python camera_stop.py --link COM6 --calibrate
    # 2. put the object at the motor end, run (repeat; the lead adapts after each run)
    python camera_stop.py --link COM6 --speed 13

Detection: anything that is not the green belt (largest non-green blob). The belt moves
towards -y in the image (object enters at the bottom), so the leading edge is the top of the
blob. Settings live in camera_stop.json next to this script.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import cv2  # pip install opencv-python
import numpy as np

import b03
from link_test import Link

CFG = Path(__file__).with_name("camera_stop.json")
DEFAULT = {"target_y": 27, "lead_px": {}, "px_per_mm": 7.7}  # 7.7 px/mm: 2.54 mm header pitch in view


def detect(frame: np.ndarray) -> dict | None:
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    obj = 255 - cv2.inRange(hsv, (40, 60, 40), (95, 255, 255))
    obj[:, :40] = 0  # glare strip on the left edge of this camera
    obj = cv2.morphologyEx(obj, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
    n, _, st, _ = cv2.connectedComponentsWithStats(obj)
    blobs = [i for i in range(1, n) if st[i][4] >= 3000]
    if not blobs:
        return None
    x, y, w, h, a = (int(v) for v in st[max(blobs, key=lambda i: st[i][4])])
    return {"y0": y, "y1": y + h, "x0": x, "x1": x + w, "area": a}


def open_camera(index: int) -> cv2.VideoCapture:
    cap = cv2.VideoCapture(index, cv2.CAP_DSHOW) if hasattr(cv2, "CAP_DSHOW") else cv2.VideoCapture(index)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    for _ in range(10):
        cap.read()
    return cap


def cmd(lk: Link, t: int, payload_fn, *args, timeout: float = 1.0):
    cid = lk.next_id()
    lk.acks.pop(cid, None)
    lk.send(t, payload_fn(cid, *args))
    end = time.monotonic() + timeout
    while cid not in lk.acks and time.monotonic() < end:
        time.sleep(0.005)
    return lk.acks.get(cid)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--link", required=True, help="B-03 port (benchpc firmware: the second Pico USB port)")
    ap.add_argument("--camera", type=int, default=0)
    ap.add_argument("--speed", type=int, default=13, help="mm/s setpoint (real belt speed since the PWM calibration)")
    ap.add_argument("--calibrate", action="store_true", help="save the object's current position as the target")
    ap.add_argument("--max-s", type=float, default=20.0, help="safety: stop after this long whatever happens")
    ap.add_argument("--save", default="", help="write the final frame here")
    a = ap.parse_args()
    cfg = {**DEFAULT, **(json.loads(CFG.read_text()) if CFG.exists() else {})}
    cap = open_camera(a.camera)

    if a.calibrate:
        d = detect(cap.read()[1])
        if d is None:
            print("no object in view")
            return 1
        cfg["target_y"] = d["y0"]
        CFG.write_text(json.dumps(cfg, indent=1))
        print(f"target leading edge y = {d['y0']} px saved to {CFG.name}")
        return 0

    lead = cfg["lead_px"].get(str(a.speed), 26)  # 26 px measured at ~13 mm/s
    trigger = cfg["target_y"] + lead
    lk = Link(a.link, show_telem=False)
    lk.verbose = False
    lk.start()
    end = time.monotonic() + 3
    while not lk.synced and time.monotonic() < end:
        time.sleep(0.02)
    if not lk.synced:
        print("no HELLO_ACK from the MCU")
        return 1
    time.sleep(0.2)
    if lk.telem.get("state") == 3:
        cmd(lk, b03.CLEAR_FAULT, b03.p_cmd, 500)
    r = cmd(lk, b03.RUN, b03.p_run, 500, 0, a.speed)
    if not r or r[0] != 0:
        print("RUN refused:", r)
        return 1

    t0 = time.monotonic()
    t_stop = None
    frame = None
    while True:
        ok, frame = cap.read()
        if not ok:
            continue
        now = time.monotonic() - t0
        d = detect(frame)
        if t_stop is None:
            hit = d is not None and d["y0"] <= trigger
            if hit or now > a.max_s:
                cmd(lk, b03.STOP, b03.p_stop, 500)
                t_stop = now
                print(f"STOP at {now:.2f} s ({'object at trigger' if hit else 'timeout'})")
                if not hit:
                    break
        elif now - t_stop > 1.5:  # ramp done, object settled
            break

    d = detect(frame)
    lk.running = False
    if a.save:
        cv2.imwrite(a.save, frame)
    if d is None or t_stop is None:
        print("object not seen")
        return 1
    err = d["y0"] - cfg["target_y"]  # < 0: overshoot (past the target)
    print(f"stopped at y={d['y0']} target {cfg['target_y']}: {err:+d} px = {err / cfg['px_per_mm']:+.1f} mm "
          f"({'past' if err < 0 else 'short of'} the target)")
    if t_stop > 1.0:  # a real approach (not an object that was already past the trigger)
        # overshoot -> send STOP earlier next time; half steps, because one frame is ~5 px of travel
        cfg["lead_px"][str(a.speed)] = max(0, round(lead - err / 2))
        CFG.write_text(json.dumps(cfg, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
