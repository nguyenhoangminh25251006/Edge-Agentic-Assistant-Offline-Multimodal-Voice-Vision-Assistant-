# Wake word "Hey Edgie" — training toolkit

Full design, results and benchmark: [WAKEWORD_REPORT.md](WAKEWORD_REPORT.md).

| File | What it does |
|---|---|
| `fe.py` | Builds `pico2/firmware/src/voice/kws_frontend.c` as a host DLL (zig cc) and exposes it to Python, so training uses exactly the MCU's MFCC. `python fe.py` checks it against a numpy reference. |
| `make_dataset.py` | Synthesises positives with Piper TTS (904 LibriTTS-R speakers), negatives from Google Speech Commands v2 + TTS confusables + factory phrases, and noise (Speech Commands noise + motor hum). |
| `train.py` | Augmentation → features → DS-CNN (Keras) → int8 TFLite → evaluation → C arrays in `pico2/firmware/src/voice/model/`. |
| `gen_accent.py` | Asian-accent positives / confusables: F5-TTS clones L2-ARCTIC + speechocean762 speakers, Whisper keeps only clips it hears correctly (GPU, `.venv-tts`). |
| `eval_groups.py` | Miss / false-accept rate per accent group and for the INMP441 replays (`rr_*`). |
| `replay.py` | Real-mic tests with the board: `live` plays held-out clips on a PC speaker and counts the board's WAKE detections; `record` re-records clips through speaker → INMP441 → Pico (`rr_*`, used as a test set, not for training: §3.5.4). |
| `eval_stream.py` | Line-by-line Python copy of `kws_pipeline.c` (VAD gate, stride, smoothing, refractory) on long held-out streams: detection rate, false wakes per hour, VAD savings. |

```powershell
py -3.12 -m venv $HOME\kws\.venv; & $HOME\kws\.venv\Scripts\pip install "tensorflow==2.18.*" numpy scipy piper-tts
# Piper voices -> $HOME\kws\voices, Speech Commands v2 -> $HOME\kws\data\sc  (see WAKEWORD_REPORT.md §4)
python make_dataset.py --shards 3 --shard 0   # (run shards 0..2 in parallel)
python eval_stream.py --arch s
```

Training runs on the GPU (NVIDIA, e.g. the GTX 1060 6 GB on the dev PC), not on the CPU. TensorFlow 2.11+ has no
native-Windows GPU build, so training uses a separate TF 2.10 venv with the CUDA 11 / cuDNN 8 pip wheels;
`gpu_env.py` (imported by `train.py`) puts their DLLs on the search path.

```powershell
uv venv -p 3.10 $HOME\kws\.venv-gpu
uv pip install -p $HOME\kws\.venv-gpu\Scripts\python.exe "tensorflow==2.10.1" "numpy<2" scipy nvidia-cuda-runtime-cu11 nvidia-cublas-cu11 nvidia-cufft-cu11 nvidia-curand-cu11 nvidia-cusolver-cu11 nvidia-cusparse-cu11 "nvidia-cudnn-cu11==8.9.*"
& $HOME\kws\.venv-gpu\Scripts\python.exe train.py --arch s     # prints "TensorFlow 2.10.1 on GPU ..."
& $HOME\kws\.venv-gpu\Scripts\python.exe train.py --arch tcres8 --no-export   # trial: keeps the firmware models
# comparison set: --arch s | xs | ei | tiny | cnn | tcres8  (WAKEWORD_REPORT.md §3.4); --bench-clips refreshes the MCU bench data
```

Asian-accent data (GPU, third venv: PyTorch + F5-TTS + Whisper). `gen_accent.py` clones the voices of real
non-native speakers (L2-ARCTIC: Vietnamese, Korean, Mandarin, Hindi; speechocean762: ~250 Mandarin-L1 speakers,
both from HuggingFace) to say "Hey Edgie", keeps only clips Whisper hears correctly, and adds real accented
speech as negatives. `eval_groups.py` breaks the test results down per accent.

```powershell
uv venv -p 3.11 $HOME\kws\.venv-tts
uv pip install -p $HOME\kws\.venv-tts\Scripts\python.exe torch==2.5.1 torchaudio==2.5.1 --index-url https://download.pytorch.org/whl/cu121
uv pip install -p $HOME\kws\.venv-tts\Scripts\python.exe f5-tts openai-whisper pyarrow soundfile scipy "numpy<2.2"
# data: NathanRoll/l2-arctic-dataset + vuihocrnd/l2-arctic-cleaned (6 extra speakers) + mispeech/speechocean762 -> $HOME\kws\data\accent
& $HOME\kws\.venv-tts\Scripts\python.exe gen_accent.py          # ~4,800 generations, Whisper-filtered
& $HOME\kws\.venv-gpu\Scripts\python.exe eval_groups.py artifacts\kws_s.tflite --tag s
```
L2-ARCTIC (CC BY-NC 4.0) and the F5-TTS weights are for non-commercial use: fine for this project, to be replaced
before any commercial product.

Data and artifacts live in `%USERPROFILE%\kws` (not in git, ~3 GB).
