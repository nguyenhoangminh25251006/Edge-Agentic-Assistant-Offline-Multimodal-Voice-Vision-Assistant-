# CV step 1: ESP32 module detector (CH-253)

Finds the ESP-WROOM-32 module footprint on the ESP32 DevKit test board, with or without its metal shield. The box is
the anchor for the board ROI: the module is soldered at a fixed place, so the other part slots follow from the slot map
(CH-90). A missing shield still gives a box; judging what is missing is the next step's job.

| File | What it does |
| --- | --- |
| `make_synth.py` | Builds a YOLO dataset from one real webcam frame per board: cuts the board out, pastes it on the real belt background at random position, rotation (0/90/180/270 ± 20°) and scale (0.75-1.5), with light (down to a dark room), blur, noise and shadow jitter. 10% empty-belt frames. |
| `train.py` | Trains YOLO11 nano (one class `esp32_module`) on the GPU and exports ONNX. |
| `eval_real.py` | Runs the ONNX model on real frames (ONNX Runtime, one CPU thread): detection rate, IoU against a known box or per-frame boxes (`--gt-json`), latency. |
| `belt_record.py` | Runs the belt for a fixed time over the B-03 link and saves every webcam frame (real test runs). |
| `live.py` | Live webcam view with the detected box; `s` saves raw frames for more real data. |

Camera: the USB "HD camera" over the belt, 640 x 480, opened with Media Foundation (`CAP_MSMF`, 30 fps; see CH-91).

## Run

```
python make_synth.py --frame data/A_static_030.jpg data/B_light_010.jpg --board A B --out data/synth_v3 --n-train 2400 --n-val 400 --seed 2
python train.py --data data/synth_v3/data.yaml --project runs --name module_v3
python belt_record.py --pi-dir <embedded branch>/embedded/pi --link COM6 --secs 9.5 --out data/real/belt_run3_light
python eval_real.py --onnx best_416.onnx --frames data/real/belt_run3_light --gt-json data/gt/belt_run3_light_gt.json --out runs/eval
python live.py --onnx best_416.onnx
```

Environment used: Python 3.12, PyTorch 2.14.1+cu126 (works on the GTX 1060, sm_61), Ultralytics, ONNX Runtime.

## Results v3 on the moving belt (4 Dec 2026)

Model: `best_416.onnx` of `module_v3` (on the lab laptop `D:/cv/runs/module_v3/weights/`). YOLO11n trained on 2400
synthetic images made from one real frame of board A (shield on) and one of board B (shield desoldered), half of them
darkened to the level of the room with the light off. No belt frame was used for training.

Test: three belt runs at 13 mm/s, every frame (30 fps), recorded with `belt_record.py`. Ground truth in `data/gt/`:
the box at a frame where the board stood still, moved with the belt shift measured by phase correlation between
frames; a frame counts as "module in view" when at least 30% of the footprint is visible.

| Run | Light (mean level) | Frames with module | v1 found | v3 found | v3 false boxes | v3 mean IoU |
| --- | --- | --- | --- | --- | --- | --- |
| belt_run1: board A leaves, B enters | off (18) | 204 / 303 | 7 (3%) | 184 (90%) | 0 | 0.82 |
| belt_run2: board B to the middle | off (18) | 107 / 107 | 0 | 107 (100%) | 0 | 0.93 |
| belt_run3_light: B leaves, A enters | on (121) | 226 / 348 | 117 (52%) | 221 (98%) | 14 | 0.91 |

p95 latency 57-58 ms on one CPU thread at 416. Where v3 is wrong:
- 10 frames in the dark run with board A fully in view (t 1.6-2.4 s): missed.
- 10 frames in the lit run where only the top of board A is in view at the bottom edge: a box on the ICs there. The
  synthetic boards never hang out of view by more than half, so this case was never in training.
- The rest are footprints right at the 30% visibility line at the top or bottom edge.

![v3 on belt frames: green = ground truth, red = model](images/module_detector_v3_belt.jpg)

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

## Limits

v1 was trained before the belt was run and failed on the belt with the room light off (3% of frames). v3 is still
trained only on synthetic images from two boards; the test runs are two boards, one belt speed and one camera height.
