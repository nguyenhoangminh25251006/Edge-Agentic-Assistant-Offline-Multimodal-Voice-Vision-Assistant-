"""Check the detector on real webcam frames: detection rate, IoU against a known box, CPU latency (ONNX Runtime).

    python eval_real.py --onnx best.onnx --frames ../data/real/boardA_static --gt 235 240 363 382 --out ../runs/eval_A
    (--gt is optional: leave it out for frames where the box is not known, or for empty-belt frames use --empty)
    python eval_real.py --onnx best.onnx --frames ../data/real/belt_run1 --gt-json belt_run1_gt.json --out ../runs/eval_belt
    (--gt-json: {frame name: [x0, y0, x1, y1] or null}, for belt runs where the box moves or the shield is missing)
"""
import argparse
import json
import time
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort


def letterbox(img, size=640):
    h, w = img.shape[:2]
    r = min(size / h, size / w)
    nh, nw = round(h * r), round(w * r)
    out = np.full((size, size, 3), 114, np.uint8)
    top, left = (size - nh) // 2, (size - nw) // 2
    out[top:top + nh, left:left + nw] = cv2.resize(img, (nw, nh))
    return out, r, left, top


def footprint_ok(box, img_w, img_h, min_side=90):
    """The camera is fixed, so the module footprint is about 130 x 140 px (8.2 px/mm); 90 px leaves room for the
    0.75x scale. A box cut by the frame edge keeps the side along that edge (the belt moves along y). This drops
    boxes on the USB-UART chip of a board whose module is still out of view (v4 belt run, 4 Dec)."""
    x0, y0, x1, y1 = box
    tb, lr = y0 < 3 or y1 > img_h - 3, x0 < 3 or x1 > img_w - 3
    if tb and lr:
        return True
    if tb:
        return x1 - x0 >= min_side
    if lr:
        return y1 - y0 >= min_side
    return min(x1 - x0, y1 - y0) >= min_side


def detect(sess, img, conf=0.5, min_side=90):
    size = sess.get_inputs()[0].shape[2]  # 640, or smaller if exported with a smaller imgsz
    x, r, left, top = letterbox(img, size if isinstance(size, int) else 640)
    t = x[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255
    out = sess.run(None, {sess.get_inputs()[0].name: t})[0][0]  # (5, N): cx, cy, w, h, score
    s = out[4]
    i = int(np.argmax(s))
    if s[i] < conf:
        return None
    cx, cy, w, h = out[:4, i]
    x0, y0 = (cx - w / 2 - left) / r, (cy - h / 2 - top) / r
    x1, y1 = (cx + w / 2 - left) / r, (cy + h / 2 - top) / r
    if min_side and not footprint_ok((x0, y0, x1, y1), img.shape[1], img.shape[0], min_side):
        return None
    return float(x0), float(y0), float(x1), float(y1), float(s[i])


def iou(a, b):
    ix0, iy0, ix1, iy1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--onnx", required=True)
    ap.add_argument("--frames", required=True)
    ap.add_argument("--gt", type=float, nargs=4)
    ap.add_argument("--empty", action="store_true", help="frames contain no board")
    ap.add_argument("--gt-json", help="per-frame boxes, null = no module in view")
    ap.add_argument("--min-side", type=int, default=90, help="footprint size check in px, 0 = off")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    so = ort.SessionOptions()
    so.intra_op_num_threads = 1  # CH-85 rule: measure on one laptop thread
    sess = ort.InferenceSession(a.onnx, so, providers=["CPUExecutionProvider"])
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    files = sorted(Path(a.frames).glob("*.jpg"))
    per = json.load(open(a.gt_json)) if a.gt_json else None
    found, ious, lat = 0, [], []
    tp = fp = fn = tn = 0
    for k, p in enumerate(files):
        img = cv2.imread(str(p))
        t0 = time.perf_counter()
        d = detect(sess, img, min_side=a.min_side)
        lat.append((time.perf_counter() - t0) * 1000)
        if d:
            found += 1
            if a.gt:
                ious.append(iou(d[:4], a.gt))
        if per is not None:
            g = per[p.name]
            if g is None:
                fp, tn = fp + bool(d), tn + (not d)
            elif d and iou(d[:4], g) >= 0.5:
                tp += 1
                ious.append(iou(d[:4], g))
            else:
                fn += 1
                fp += bool(d)
        if k < 3:
            g = img.copy()
            if a.gt:
                cv2.rectangle(g, (int(a.gt[0]), int(a.gt[1])), (int(a.gt[2]), int(a.gt[3])), (0, 255, 0), 2)
            if d:
                cv2.rectangle(g, (int(d[0]), int(d[1])), (int(d[2]), int(d[3])), (0, 0, 255), 2)
                cv2.putText(g, "esp32_module %.2f" % d[4], (int(d[0]), max(15, int(d[1]) - 6)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
            cv2.imwrite(str(out / p.name), g)
    lat = np.array(lat[3:])  # skip warm-up
    res = {
        "frames": len(files),
        "detections": found,
        "detection_rate": found / len(files),
        "mean_iou": float(np.mean(ious)) if ious else None,
        "min_iou": float(np.min(ious)) if ious else None,
        "latency_ms_p50": float(np.percentile(lat, 50)),
        "latency_ms_p95": float(np.percentile(lat, 95)),
        "empty_set": a.empty,
    }
    if per is not None:
        res.update(tp=tp, fn=fn, fp=fp, tn=tn, recall=tp / max(1, tp + fn))
    json.dump(res, open(out / "result.json", "w"), indent=1)
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
