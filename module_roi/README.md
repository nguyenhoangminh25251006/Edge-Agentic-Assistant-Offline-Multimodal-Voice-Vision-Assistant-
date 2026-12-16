# CV step 1: ESP32 module detector (CH-253)

Finds the ESP-WROOM-32 module footprint on the ESP32 DevKit test board, with or without its metal shield. The box is
the anchor for the board ROI: the module is soldered at a fixed place, so the other part slots follow from the slot map
(CH-90). A missing shield still gives a box; judging what is missing is the next step's job.

| File | What it does |
| --- | --- |
| `make_synth.py` | Builds a YOLO dataset from one real webcam frame per board: cuts the board out, pastes it on the real belt background at random position, rotation (0/90/180/270 ± 20°) and scale (0.9-1.1, the camera is fixed), with light (down to a dark room), blur, noise and shadow jitter. 10% empty-belt frames. |
| `train.py` | Trains YOLO11 nano (one class `esp32_module`) on the GPU and exports ONNX. |
| `eval_real.py` | Runs the ONNX model on real frames (ONNX Runtime, one CPU thread): detection rate, IoU against a known box or per-frame boxes (`--gt-json`), latency. |
| `belt_record.py` | Runs the belt for a fixed time over the B-03 link and saves every webcam frame (real test runs). |
| `shield_check.py` | PASS / FAIL: is the metal shield on? Compares the module box with a shield-on and a shield-off sample, majority over the frames of one board pass. No training. |
| `belt_inspect.py` | Runs the belt; when a module reaches the middle of the view the belt stops, the standing board is judged on 15 frames, PASS runs on, FAIL keeps the belt stopped. `--frames` replays a recorded run. |
| `live.py` | Live webcam view with the detected box; `s` saves raw frames for more real data. |

Camera: the USB "HD camera" over the belt, 640 x 480, opened with Media Foundation (`CAP_MSMF`, 30 fps; see CH-91).

## Run

```
python make_synth.py --frame data/A_static_030.jpg data/B_light_010.jpg --board A B --out data/synth_v4 --n-train 3000 --n-val 400 --seed 3
python train.py --data data/synth_v4/data.yaml --project runs --name module_v4
python belt_record.py --pi-dir <embedded branch>/embedded/pi --link COM6 --secs 9.5 --out data/real/belt_run3_light
python eval_real.py --onnx best_416.onnx --frames data/real/belt_run3_light --gt-json data/gt/belt_run3_light_gt.json --out runs/eval
python live.py --onnx best_416.onnx
```

Environment used: Python 3.12, PyTorch 2.14.1+cu126 (works on the GTX 1060, sm_61), Ultralytics, ONNX Runtime.

## Shield check: PASS / FAIL (4 Dec 2026)

The module box is cut out, turned to grey, resized to 64 x 64 and normalised, and compared (normalised
cross-correlation) with the shield-on sample (board A) and the shield-off sample (board B, desoldered). Only frames
with the whole module in view count; the board's verdict is the majority of its frames.

| Board pass | Light | Frames judged | Frames "shield on" | Verdict |
| --- | --- | --- | --- | --- |
| Board A (shield on), run 1 | off | 88 | 72 | PASS (right) |
| Board B (shield off), run 2 | off | 76 | 0 | FAIL (right) |
| Board B (shield off), run 3 | on | 80 | 0 | FAIL (right) |
| Board A (shield on), run 3 | on | 81 | 81 | PASS (right) |

Per frame, the only misses are board A in the dark (16 of 88), where the shield glares white. Only two boards and the
samples come from the same two boards, so this shows the method works on this rig, not that it generalises.

## On the Raspberry Pi 3 (16 Dec 2026)

Belt + CV run on the Pi itself (Pi 3 Model B, 4 x Cortex-A53 at 1.4 GHz, Debian 13 64-bit, ONNX Runtime 1.32,
OpenCV 4.10), webcam and Pico 2 on the Pi's USB. `pi_bench.py` measures the cost per frame (100 recorded frames):

| ONNX Runtime threads | detector ms/frame | fps | cores busy | CPU cycles/frame |
|---|---|---|---|---|
| 1 | 928 | 1.1 | 1.0 | 1.34 G |
| 2 | 542 | 1.8 | 2.0 | 1.55 G |
| 3 | 430 | 2.3 | 3.0 | 1.84 G |
| 4 | 412 | 2.4 | 4.0 | 2.31 G |

Shield check (NCC) 3 ms/frame; webcam alone 11 fps at 640x480; 32-53 C, no thermal throttling. Cycles = CPU time
x the measured clock (no `perf` on the Pi).

With the Pico 2 and the webcam powered from the Pi's USB, 2+ threads crash ONNX Runtime (segfault) and the Pi
rebooted once under load; the kernel logged an undervoltage when the Pico was plugged in. Without them, full load ran
fine. So the live run uses 1 thread until the Pi has a stronger supply (then `--threads 3`).

Live run, 1 thread (about 1 frame/s with the stale-frame drop), `--votes 5 --stop-y 400` (the slow loop sees the
module later, so the stop line is lower; the module still stops whole in view, centre at rows 190-260):
board B (shield off) FAIL 0/3, board A (shield on) PASS 3/3, one stop each. Module 145-160 px wide here.

```
python belt_inspect.py --onnx models/best_416.onnx --pi-dir ~/eaa/pi --link /dev/ttyACM1 \
    --camera /dev/v4l/by-id/usb-Generic_HD_camera-video-index0 --threads 1 --votes 5 --stop-y 400
```

If no frame arrives for 2 s (camera unplugged) the belt is stopped and the script exits.

## Live camera + CV bench on the Pi 3 (16 Dec 2026)

**Bottom line:** on the Raspberry Pi 3 the CV judges about 2 frames per second using 3 of the 4 CPU cores, and every
frame gave the right answer (shield present = PASS, 40 of 40 frames).

Setup: Pi 3 Model B, 4 CPU cores (Cortex-A53) at 1.4 GHz. Per frame: take a camera picture -> find the ESP32 module
(detector) -> check the shield. Belt off, board with shield under the camera, only the webcam on the Pi's USB. Each row
is the average of 40 frames; "threads" = how many CPU cores the detector may use.

Time per frame (lower is better):

| Detector threads | Get a fresh camera picture | Find the module | Check the shield | **Total per frame** | **Frames per second** |
|---|---|---|---|---|---|
| 1 | 0.10 s | 0.95 s | 0.003 s | **1.05 s** | **0.95** |
| 2 | 0.11 s | 0.56 s | 0.003 s | **0.67 s** | **1.5** |
| 3 | 0.07 s | 0.46 s | 0.003 s | **0.53 s** | **1.9** |
| 4 | 0.10 s | 0.42 s | 0.003 s | **0.53 s** | **1.9** |

How much CPU it takes:

| Detector threads | CPU cores busy (out of 4) | CPU work per frame (billion clock cycles) | Temperature at the end |
|---|---|---|---|
| 1 | 0.9 | 1.4 | 39 C |
| 2 | 1.9 | 1.8 | 44 C |
| 3 | 2.9 | 2.2 | 49 C |
| 4 | 3.8 | 2.8 | 54 C |

- Almost all the time goes to finding the module; the shield check costs about 3 ms.
- More threads = faster, but more CPU work per frame in total. From 3 to 4 threads it is no faster, so **use 3 threads**
  (one core stays free for the belt control).
- The camera alone gives 12.6 frames/s, so the detector is the bottleneck, not the camera.
- No crash and no slow-down from heat or power (`get_throttled=0x0`). The earlier crashes at 2+ threads only happened
  with the Pico also powered from the Pi's USB (supply too weak for both).
- CPU work per frame = CPU time used x clock speed measured during the run.

Frames judged per board on the belt: after a stop the belt waits 1 s, then judges frames until it has 15 (`--votes`)
**or** 3 s have passed; the verdict is the majority.

| Where it runs | Frames per second | Frames judged per board |
|---|---|---|
| Lab laptop | 15-20 | 15 (in under 1 s) |
| Pi 3, 1 thread (live run 16 Dec) | about 1 | 3 (FAIL 0 of 3, PASS 3 of 3) |
| Pi 3, 3 threads | 1.9 | about 5-6 |

On the Pi the 3 s limit comes first. All frames of one board agreed in the live run, so 5 are enough.

```
python pi_bench.py --onnx models/best_416.onnx --camera /dev/v4l/by-id/usb-Generic_HD_camera-video-index0 --n 40 --threads 1 2 3 4
```

## Results v4 on the moving belt (4 Dec 2026)

Model: `best_416.onnx` of `module_v4` (in git: `module_roi/models/best_416.onnx`; training run on the lab laptop `D:/cv/runs/module_v4/`). YOLO11n trained on 3000
synthetic images made from one real frame of board A (shield on) and one of board B (shield desoldered): half darkened
to the level of the room with the light off, boards hanging up to 85% out of view (about 1000 images show only part of
a board and no module, so they have no box). No belt frame was used for training.

`detect()` also drops a box smaller than 90 px across (the footprint is about 130 x 140 px with the camera fixed; a box
cut by the frame edge keeps its side along that edge). Without it v4 put a box on the USB-UART chip while only the top
of board A was in view.

Test: three belt runs at 13 mm/s, every frame (30 fps), recorded with `belt_record.py`. Ground truth in `data/gt/`:
the box at a frame where the board stood still, moved with the belt shift measured by phase correlation between
frames (boards also drift sideways, up to 33 px per run); a frame counts as "module in view" when at least 30% of the
footprint is visible.

| Run | Light (mean level) | Frames with module | v1 | v3 | v4 + size check | v4 false boxes | v4 mean IoU |
| --- | --- | --- | --- | --- | --- | --- | --- |
| belt_run1: board A leaves, B enters | off (18) | 204 / 303 | 7 (3%) | 184 (90%) | 195 (96%) | 0 | 0.83 |
| belt_run2: board B to the middle | off (18) | 107 / 107 | 0 | 107 (100%) | 107 (100%) | 0 | 0.95 |
| belt_run3_light: B leaves, A enters | on (121) | 226 / 348 | 117 (52%) | 221 (98%) | 221 (98%) | 3 | 0.94 |

v3 had 14 false boxes in run 3, v4 without the size check 25. The 3 left are on board A's module itself, just under the
30% line at the bottom edge. p95 latency 62-74 ms on one CPU thread at 416 (the laptop was busy; 48 ms when idle).

Still weak: in the dark, with board A in the upper half of the view, the box comes out about 10 px too small (IoU 0.76-0.84
there), and 9 dark frames are missed.

![v4 on belt frames: green = ground truth, red = model](images/module_detector_v4_belt.jpg)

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

v1 was trained before the belt was run and failed on the belt with the room light off (3% of frames). v4 is still
trained only on synthetic images from two boards; the test runs are two boards, one belt speed and one camera height.
