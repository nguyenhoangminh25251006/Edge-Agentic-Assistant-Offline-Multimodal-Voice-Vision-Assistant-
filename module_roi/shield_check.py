"""Is the metal shield on the ESP32 module? PASS = shield on, FAIL = shield missing. No training.

For every frame where the whole module is in view, the module box (detector) is cut out, turned to grey, resized to
64 x 64 and normalised, then compared (normalised cross-correlation) with a shield-on sample (board A) and a
shield-off sample (board B). The board's verdict is the majority over its frames as it passes under the camera.

    python shield_check.py --onnx best_416.onnx --frames ../data/real/belt_run3_light
    python shield_check.py --onnx best_416.onnx --camera 0          # live: press q to quit
"""
import argparse
import glob
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

from eval_real import detect

HERE = Path(__file__).parent
SHIELD_ON = (HERE / "data/A_static_030.jpg", (235, 240, 363, 382))
SHIELD_OFF = (HERE / "data/B_light_010.jpg", (265, 256, 403, 398))


def patch(img, box):
    x0, y0, x1, y1 = [int(round(v)) for v in box[:4]]
    g = cv2.cvtColor(img[max(0, y0):y1, max(0, x0):x1], cv2.COLOR_BGR2GRAY)
    g = cv2.resize(g, (64, 64)).astype(np.float32)
    return (g - g.mean()) / (g.std() + 1e-6)


def samples():
    """Each sample in 4 rotations: a board can lie on the belt either way round (the shield print turns with it)."""
    out = []
    for f, b in (SHIELD_ON, SHIELD_OFF):
        p = patch(cv2.imread(str(f)), b)
        out.append([np.rot90(p, k) for k in range(4)])
    return out


def score(img, box, sample):
    p = patch(img, box)
    return max(float((p * r).mean()) for r in sample)


def judge(img, box, on, off):
    """True = shield on. Only call it when the whole module is in view."""
    return score(img, box, on) > score(img, box, off)


def whole(box, w, h):
    return box[0] >= 3 and box[1] >= 3 and box[2] <= w - 3 and box[3] <= h - 3


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--onnx", required=True)
    ap.add_argument("--frames", help="folder of frames from one board pass")
    ap.add_argument("--camera", type=int)
    a = ap.parse_args()
    sess = ort.InferenceSession(a.onnx, providers=["CPUExecutionProvider"])
    on, off = samples()
    if a.frames:
        votes = []
        for f in sorted(glob.glob(str(Path(a.frames) / "*.jpg"))):
            img = cv2.imread(f)
            d = detect(sess, img)
            if d and whole(d, img.shape[1], img.shape[0]):
                votes.append(judge(img, d, on, off))
        if not votes:
            print("no frame with the whole module in view")
            return
        n_on = sum(votes)
        print(f"{n_on}/{len(votes)} frames say shield on -> {'PASS' if n_on > len(votes) / 2 else 'FAIL'}")
        return
    cap = cv2.VideoCapture(a.camera, cv2.CAP_MSMF)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    while True:
        ok, img = cap.read()
        if not ok:
            continue
        d = detect(sess, img)
        if d:
            if whole(d, img.shape[1], img.shape[0]):
                good = judge(img, d, on, off)
                txt, col = ("PASS shield on", (0, 200, 0)) if good else ("FAIL shield missing", (0, 0, 255))
            else:
                txt, col = "module at edge", (200, 200, 200)
            cv2.rectangle(img, (int(d[0]), int(d[1])), (int(d[2]), int(d[3])), col, 2)
            cv2.putText(img, txt, (int(d[0]), max(15, int(d[1]) - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, col, 2)
        cv2.imshow("shield check", img)
        if cv2.waitKey(1) & 0xFF == ord("q"):
            break
    cap.release()
    cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
