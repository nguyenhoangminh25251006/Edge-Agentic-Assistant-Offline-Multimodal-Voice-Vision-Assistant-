"""Build a synthetic YOLO dataset for one class, `esp32_module` (the metal shield of the ESP-WROOM-32).

The Pico was not connected, so the belt could not move the board. Instead the real board is cut out of a
real webcam frame and pasted onto the real belt background at random position, rotation and
scale, with light, blur and noise jitter. Real frames are kept for testing only.

    python make_synth.py --frame data/A_static_030.jpg data/B_light_010.jpg --board A B --out ../data/synth_v3
"""
import argparse
import json
import math
import random
from pathlib import Path

import cv2
import numpy as np

# Hand-checked on the real frames (640 x 480, 8.2 px/mm, 4 Dec 2026). The box is the module footprint, which is
# the ROI anchor: board A has its metal shield, board B had the shield desoldered (bare chip and pads), and both
# count as `esp32_module`; whether the shield is missing is for the later inspection step.
BOARDS = {
    "A": {"poly": [(197, 41), (275, 41), (275, 17), (355, 17), (355, 41), (428, 41), (428, 442), (197, 442)],
          "box": (235, 240, 363, 382), "belt_x": (110, 450)},
    "B": {"poly": [(230, 50), (300, 50), (300, 28), (380, 28), (380, 50), (452, 50), (452, 452), (230, 452)],
          "box": (265, 256, 403, 398), "belt_x": (110, 470)},
}
W, H = 640, 480


def cutout(frame, board):
    mask = np.zeros(frame.shape[:2], np.uint8)
    cv2.fillPoly(mask, [np.array(board["poly"], np.int32)], 255)
    # empty belt: per row, blend linearly between plain belt strips left and right of the board
    # (cv2.inpaint left a dark board-shaped ghost here)
    bg = frame.astype(np.float32).copy()
    xl, xr = board["belt_x"]  # plain belt, clear of the board and its shadow
    left = cv2.GaussianBlur(frame[:, xl - 10:xl], (1, 31), 0).astype(np.float32).mean(1)
    right = cv2.GaussianBlur(frame[:, xr:xr + 10], (1, 31), 0).astype(np.float32).mean(1)
    t = (np.arange(xl, xr) - xl) / (xr - xl)
    bg[:, xl:xr] = left[:, None, :] * (1 - t[None, :, None]) + right[:, None, :] * t[None, :, None]
    bg = bg.astype(np.uint8)
    x, y, w, h = cv2.boundingRect(mask)
    patch = frame[y:y + h, x:x + w].copy()
    pmask = mask[y:y + h, x:x + w].copy()
    sx0, sy0, sx1, sy1 = board["box"]
    corners = np.array([[sx0 - x, sy0 - y], [sx1 - x, sy0 - y], [sx1 - x, sy1 - y], [sx0 - x, sy1 - y]], np.float32)
    return bg, patch, pmask, corners


def jitter_bg(bg):
    b = bg.copy()
    if random.random() < 0.5:
        b = cv2.flip(b, 1)
    if random.random() < 0.5:
        b = cv2.flip(b, 0)
    return b


def place(bg, patch, pmask, corners):
    ang = random.choice([0, 90, 180, 270]) + random.uniform(-20, 20)
    scale = random.uniform(0.9, 1.1)  # the camera is fixed: only small size changes (board tilt, belt height)
    h, w = patch.shape[:2]
    M = cv2.getRotationMatrix2D((w / 2, h / 2), ang, scale)
    cos, sin = abs(M[0, 0]), abs(M[0, 1])
    nw, nh = int(h * sin + w * cos), int(h * cos + w * sin)
    M[0, 2] += nw / 2 - w / 2
    M[1, 2] += nh / 2 - h / 2
    rp = cv2.warpAffine(patch, M, (nw, nh), flags=cv2.INTER_LINEAR)
    rm = cv2.warpAffine(pmask, M, (nw, nh), flags=cv2.INTER_LINEAR)
    rc = cv2.transform(corners[None], M)[0]
    # top-left of the rotated patch in the frame; the board may hang far out of view, so that frames with only
    # the end of a board (USB connector and ICs, no module) are negatives (v3 put boxes on those, 4 Dec)
    ox = random.randint(-int(nw * 0.85), W - int(nw * 0.15))
    oy = random.randint(-int(nh * 0.85), H - int(nh * 0.15))
    out = bg.astype(np.float32)
    # soft shadow, like the lamp throws on the belt
    sdx, sdy = random.randint(-12, 12), random.randint(-12, 12)
    alpha = cv2.GaussianBlur(rm, (0, 0), 1.2).astype(np.float32) / 255
    shadow = cv2.GaussianBlur(rm, (0, 0), 8).astype(np.float32) / 255 * random.uniform(0.15, 0.45)
    for a, img, dx, dy, mode in [(shadow, None, sdx, sdy, "shadow"), (alpha, rp, 0, 0, "board")]:
        x0, y0 = ox + dx, oy + dy
        fx0, fy0, fx1, fy1 = max(0, x0), max(0, y0), min(W, x0 + nw), min(H, y0 + nh)
        if fx1 <= fx0 or fy1 <= fy0:
            continue
        px0, py0 = fx0 - x0, fy0 - y0
        aa = a[py0:py0 + fy1 - fy0, px0:px0 + fx1 - fx0, None]
        region = out[fy0:fy1, fx0:fx1]
        if mode == "shadow":
            out[fy0:fy1, fx0:fx1] = region * (1 - aa)
        else:
            out[fy0:fy1, fx0:fx1] = region * (1 - aa) + img[py0:py0 + fy1 - fy0, px0:px0 + fx1 - fx0] * aa
    c = rc + [ox, oy]
    full = cv2.contourArea(c.astype(np.float32))
    poly = np.array([[0, 0], [W, 0], [W, H], [0, H]], np.float32)
    inter, _ = cv2.intersectConvexConvex(c.astype(np.float32), poly)
    vis = inter / full if full > 0 else 0
    x0, y0 = np.clip(c.min(0), 0, [W, H])
    x1, y1 = np.clip(c.max(0), 0, [W, H])
    return out, vis, (x0, y0, x1, y1)


def photometric(img):
    img = img * random.uniform(0.75, 1.25) + random.uniform(-25, 25)  # contrast, brightness
    img = img * np.array([random.uniform(0.9, 1.1) for _ in range(3)])  # white balance drift
    dark = random.random() < 0.5
    if dark:
        # room light off: real belt frames on 4 Dec evening had mean 18 instead of 150 (bluish, noisy)
        img = img * random.uniform(0.06, 0.4) * np.array([random.uniform(1.0, 1.3), 1.0, random.uniform(0.7, 1.0)])
    img = np.clip(img, 0, 255).astype(np.uint8)
    r = random.random()
    if r < 0.4:
        k = random.choice([3, 5, 7, 9, 11])  # motion blur along the belt (image y)
        ker = np.zeros((k, k), np.float32)
        ker[:, k // 2] = 1 / k
        if random.random() < 0.5:
            ker = ker.T
        img = cv2.filter2D(img, -1, ker)
    elif r < 0.6:
        img = cv2.GaussianBlur(img, (0, 0), random.uniform(0.5, 1.5))
    sigma = random.uniform(1, 4) if dark else random.uniform(2, 6)
    img = np.clip(img + np.random.normal(0, sigma, img.shape), 0, 255).astype(np.uint8)
    q = random.randint(70, 95)
    return cv2.imdecode(cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q])[1], 1)


def make(split, n, sources, out):
    (out / "images" / split).mkdir(parents=True, exist_ok=True)
    (out / "labels" / split).mkdir(parents=True, exist_ok=True)
    k = 0
    while k < n:
        bg, patch, pmask, corners = random.choice(sources)
        b = jitter_bg(random.choice(sources)[0])
        if random.random() < 0.1:  # empty belt
            img, lines = b.astype(np.float32), []
        else:
            img, vis, (x0, y0, x1, y1) = place(b, patch, pmask, corners)
            if 0 < vis < 0.3:
                continue  # too little of the shield in view to call it either way
            lines = []
            if vis >= 0.3:
                lines = ["0 %.6f %.6f %.6f %.6f" % ((x0 + x1) / 2 / W, (y0 + y1) / 2 / H, (x1 - x0) / W, (y1 - y0) / H)]
        img = photometric(img)
        name = f"{split}_{k:05d}"
        cv2.imwrite(str(out / "images" / split / f"{name}.jpg"), img)
        (out / "labels" / split / f"{name}.txt").write_text("\n".join(lines))
        k += 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--frame", nargs="+", required=True, help="one real frame per board, e.g. A_static_030.jpg")
    ap.add_argument("--board", nargs="+", required=True, help="which board each frame shows: A or B")
    ap.add_argument("--out", required=True)
    ap.add_argument("--n-train", type=int, default=1500)
    ap.add_argument("--n-val", type=int, default=300)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    random.seed(a.seed)
    np.random.seed(a.seed)
    out = Path(a.out)
    sources = [cutout(cv2.imread(f), BOARDS[b]) for f, b in zip(a.frame, a.board)]
    make("train", a.n_train, sources, out)
    make("val", a.n_val, sources, out)
    (out / "data.yaml").write_text(f"path: {out.resolve().as_posix()}\ntrain: images/train\nval: images/val\nnames:\n  0: esp32_module\n")
    json.dump({"source_frames": a.frame, "boards": {b: BOARDS[b] for b in a.board}, "seed": a.seed},
              open(out / "synth_info.json", "w"), indent=1)
    print("done", out)


if __name__ == "__main__":
    main()
