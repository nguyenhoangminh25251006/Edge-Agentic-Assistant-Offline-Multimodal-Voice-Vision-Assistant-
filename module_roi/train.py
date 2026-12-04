"""Train the one-class ESP32 module detector (YOLO nano) on the GPU and export it to ONNX.

    python train.py --data ../data/synth/data.yaml --project ../runs --name module_v1
"""
import argparse
import os

# On this GTX 1060 / Windows setup the dataloader's pin-memory thread fails with
# "CUDA error: resource already mapped"; turn it off before Ultralytics reads the setting.
os.environ.setdefault("PIN_MEMORY", "False")

from ultralytics import YOLO  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--project", required=True)
    ap.add_argument("--name", default="module_v1")
    ap.add_argument("--model", default="yolo11n.pt")
    ap.add_argument("--epochs", type=int, default=60)
    ap.add_argument("--batch", type=int, default=16)
    # 0 = load in the main process; each worker loads its own copy of torch, which ran this
    # 16 GB laptop (small page file on a full C: drive) out of memory
    ap.add_argument("--workers", type=int, default=0)
    ap.add_argument("--export-imgsz", type=int, default=416)
    a = ap.parse_args()

    model = YOLO(a.model)
    model.train(
        data=a.data, project=a.project, name=a.name, exist_ok=True,
        imgsz=640, epochs=a.epochs, batch=a.batch, device=0, workers=a.workers, seed=0,
        fliplr=0.0, flipud=0.0, degrees=0.0,  # rotation and placement are done by make_synth.py; no mirrored boards
        patience=20, plots=True,
    )
    best = YOLO(f"{a.project}/{a.name}/weights/best.pt")
    # Trained at 640, run at 416: same accuracy on the real frames, p95 48 ms instead of 118 ms on one CPU thread
    print("onnx:", best.export(format="onnx", imgsz=a.export_imgsz, simplify=True, opset=17))


if __name__ == "__main__":
    main()
