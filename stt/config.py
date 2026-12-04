"""Configuration settings and parameter thresholds for the voice pipeline."""
import os
import platform
from pathlib import Path

# Base directory for the pipeline package
PIPELINE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PIPELINE_DIR.parent
DEFAULT_VOSK_MODEL = str(PROJECT_ROOT / "volumes" / "model_weights" / "stt" / "vosk-model-small-en-us-0.15")

# Model configuration paths
VOSK_MODEL_PATH = os.getenv(
    "VOSK_MODEL_PATH",
    os.getenv("PROD_VOSK_MODEL_PATH", DEFAULT_VOSK_MODEL),
)


def get_vosk_model_path() -> str:
    """Return the active Vosk model path."""
    return VOSK_MODEL_PATH


# Audio capture specifications (16 kHz, 16-bit mono PCM)
SAMPLE_RATE = 16000
CHANNELS = 1
FRAME_MS = 20
BYTES_PER_FRAME = int(SAMPLE_RATE * (FRAME_MS / 1000.0) * 2)

# Speech-to-text & Adaptive VAD parameters (tuned for industrial conveyor floors)
SESSION_TIMEOUT_SECONDS = 5.0
MAX_SPEECH_SECONDS = 8.0
VAD_AGGRESSIVENESS = 3
VAD_HANGOVER_FRAMES = 30       # 30 * 20 ms = 600 ms (>= Kaldi 0.5s min-trailing-silence, avoids mid-phrase splits)
VAD_PRE_SPEECH_FRAMES = 25     # 25 * 20 ms = 500 ms (preserves soft initial fricatives and CMVN context)
VAD_ONSET_WINDOW = 5
VAD_ONSET_MIN_FRAMES = 4      # 3/5 voiced frames required before opening capture window
VAD_MIN_VOICED_FRAMES = 8      # >= 100 ms active speech required to suppress metallic clicks
VAD_MIN_RMS = 220.0             # Absolute floor (~ -52 dBFS) ignoring near-silent ambient hum
VAD_SNR_GATE_RATIO = 1.65      # Frame RMS must exceed 1.65x adaptive noise floor
STT_MIN_CONFIDENCE = 0.65      # Drop low-confidence transcripts from background chatter

# Vosk Kaldi decoder search parameters (widened from RPi defaults beam=10/max-active=3000/lattice-beam=2)
VOSK_BEAM = float(os.getenv("VOSK_BEAM", "13.0"))
VOSK_MAX_ACTIVE = int(os.getenv("VOSK_MAX_ACTIVE", "7000"))
VOSK_LATTICE_BEAM = float(os.getenv("VOSK_LATTICE_BEAM", "6.0"))

# Spectral noise enhancement (off by default to preserve unvoiced consonants; opt-in via STT_ENABLE_WIENER=1)
ENABLE_BANDPASS = True
ENABLE_WIENER = os.getenv("STT_ENABLE_WIENER", "0").strip().lower() in {"1", "true", "yes", "on"}
WIENER_SNR_ENGAGE_DB = 6.0
WIENER_ALPHA = 1.00
WIENER_FLOOR = 0.45

# Inter-process communication endpoint (aligned with orchestrator EAA_IPC_DIR)
if platform.system() == "Windows":
    ZMQ_ENDPOINT = os.getenv("ZMQ_ENDPOINT", "tcp://127.0.0.1:5555")
    ZMQ_TTS_STATUS_ENDPOINT = os.getenv(
        "ZMQ_TTS_STATUS_ENDPOINT", os.getenv("ZMQ_PUB_ENDPOINT", "tcp://127.0.0.1:5557")
    )
else:
    _IPC_DIR = Path(os.getenv("EAA_IPC_DIR", "/tmp/eaa")).expanduser()
    ZMQ_ENDPOINT = os.getenv("ZMQ_ENDPOINT", f"ipc://{_IPC_DIR / 'stt.pull'}")
    ZMQ_TTS_STATUS_ENDPOINT = os.getenv(
        "ZMQ_TTS_STATUS_ENDPOINT", os.getenv("ZMQ_PUB_ENDPOINT", f"ipc://{_IPC_DIR / 'tts_status.pub'}")
    )

# Half-duplex speaker-to-mic feedback gate (subscribes to tts_status.pub; disable via STT_TTS_MUTE_GATE=0 when hardware/OS AEC is present)
ENABLE_TTS_MUTE_GATE = os.getenv("STT_TTS_MUTE_GATE", "1").strip().lower() in {"1", "true", "yes", "on"}
TTS_MUTE_COOLDOWN_MS = float(os.getenv("STT_TTS_COOLDOWN_MS", "400.0"))
TTS_GATE_FAILSAFE_PAD_S = float(os.getenv("STT_TTS_FAILSAFE_PAD_S", "1.5"))
