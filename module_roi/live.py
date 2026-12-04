"""Live check on the webcam: draws the detected ESP32 module box and the fps. Press q to quit, s to save a frame.

    python live.py --onnx best.onnx [--save-dir ../data/real/live]
"""
import argparse
import time
from pathlib import Path

import cv2
import onnxruntime as ort

from eval_real import detect


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--onnx", required=True)
    ap.add_argument("--save-dir", default="live_frames")
    ap.add_argument("--camera", type=int, default=0)
    a = ap.parse_args()
    sess = ort.InferenceSession(a.onnx, providers=["CPUExecutionProvider"])
    cap = cv2.VideoCapture(a.camera, cv2.CAP_MSMF)  # MSMF gives 30 fps on this webcam, DirectShow only 12 (CH-91)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    save = Path(a.save_dir)
    n, t_last = 0, time.perf_counter()
    while True:
        ok, f = cap.read()
        if not ok:
            continue
        raw = f.copy()
        d = detect(sess, f)
        if d:
            cv2.rectangle(f, (int(d[0]), int(d[1])), (int(d[2]), int(d[3])), (0, 0, 255), 2)
            cv2.putText(f, "esp32_module %.2f" % d[4], (int(d[0]), max(15, int(d[1]) - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
        now = time.perf_counter()
        cv2.putText(f, "%.0f fps" % (1 / max(1e-6, now - t_last)), (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
        t_last = now
        cv2.imshow("esp32 module", f)
        k = cv2.waitKey(1) & 0xFF
        if k == ord("q"):
            break
        if k == ord("s"):
            save.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(save / f"live_{n:04d}.jpg"), raw)
            n += 1
    cap.release()
    cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
