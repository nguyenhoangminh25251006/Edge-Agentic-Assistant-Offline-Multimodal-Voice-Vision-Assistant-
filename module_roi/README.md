# CV step 1: ESP32 module detector (CH-253)

Finds the metal shield of the ESP-WROOM-32 module on the ESP32 DevKit test board. The box is the anchor for the
board ROI: the module is soldered at a fixed place, so the other part slots follow from the slot map (CH-90).

| File | What it does |
| --- | --- |
| `make_synth.py` | Builds a YOLO dataset from one real webcam frame: cuts the board out, pastes it on the real belt background at random position, rotation (0/90/180/270 ± 20°) and scale (0.75-1.5), with light, blur, noise and shadow jitter. 10% empty-belt frames. |
| `train.py` | Trains YOLO11 nano (one class `esp32_module`) on the GPU and exports ONNX. |
| `eval_real.py` | Runs the ONNX model on real frames (ONNX Runtime, one CPU thread): detection rate, IoU against a known box, latency. |
| `live.py` | Live webcam view with the detected box; `s` saves raw frames for more real data. |

Camera: the USB "HD camera" over the belt, 640 x 480, opened with Media Foundation (`CAP_MSMF`, 30 fps; see CH-91).

## Run

```
python make_synth.py --frame A_static_030.jpg --out data/synth --n-train 1500 --n-val 300
python train.py --data data/synth/data.yaml --project runs --name module_v1
python eval_real.py --onnx best_416.onnx --frames data/real/boardA_static --gt 235 240 363 382 --out runs/eval_A
python live.py --onnx best_416.onnx
```

Environment used: Python 3.12, PyTorch 2.14.1+cu126 (works on the GTX 1060, sm_61), Ultralytics, ONNX Runtime.

## Results v1 (4 Dec 2026)

Model: `best_416.onnx`, YOLO11n trained at 640 on 1500 synthetic images for 60 epochs on the GTX 1060 (about
55 min), run at 416. Not in git because `models/` is gitignored; on the lab laptop it is at
`D:/cv/runs/module_v1/weights/best_416.onnx`, and `train.py` rebuilds it. Synthetic validation: mAP50 1.00, mAP50-95 0.999.

| Test set (real webcam frames unless noted) | Frames | Found | Mean IoU | p95 latency, 1 CPU thread |
| --- | --- | --- | --- | --- |
| Board A, as placed | 20 | 20 | 0.973 | 47.8 ms |
| Board A, image rotated 90° | 20 | 20 | 0.961 | 46.0 ms |
| Empty belt (synthetic, from the real belt) | 34 | 0 false detections | - | - |

Input size trade-off on the same frames: 640 -> p95 118 ms, 480 -> 62 ms, 416 -> 48 ms, 320 -> 28 ms, with the same
detection rate and IoU 0.96-0.98 at every size. 416 is the default (CH-85 asks for p95 at most 100 ms on the laptop).

![Detector on synthetic, real and rotated real frames](images/module_detector_v1.jpg)

## Limits of v1

The belt controller was not connected when this was trained, so all training images are synthetic, made from one
real frame of one board. Real test frames so far are that same board in one position. It still needs real frames
with the board moving on the belt and a second board before CH-253 can be closed.
