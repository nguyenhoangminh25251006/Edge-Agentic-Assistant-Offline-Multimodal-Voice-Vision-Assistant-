"""Speech-to-text engine adapters for offline audio transcription."""
from abc import ABC, abstractmethod
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import TypedDict

import numpy as np

try:
    from audio_stream.preprocessor import enhance_noisy_utterance
    from config import ENABLE_WIENER, SAMPLE_RATE, VOSK_BEAM, VOSK_LATTICE_BEAM, VOSK_MAX_ACTIVE
    from intent_parser import IntentParser
except ImportError:
    from ..audio_stream.preprocessor import enhance_noisy_utterance
    from ..config import ENABLE_WIENER, SAMPLE_RATE, VOSK_BEAM, VOSK_LATTICE_BEAM, VOSK_MAX_ACTIVE
    from ..intent_parser import IntentParser

_TRAILING_SILENCE_BYTES = b"\x00" * int(SAMPLE_RATE * 0.25 * 2)  # 250 ms flush for Kaldi endpointing


def _prepare_tuned_vosk_dir(model_path: str) -> str:
    """Create a zero-copy symlink overlay overriding narrow RPi beam limits in conf/model.conf."""
    src = Path(model_path).resolve()
    model_conf = src / "conf" / "model.conf"
    if not model_conf.is_file():
        return model_path

    key = f"{src}:{VOSK_BEAM}:{VOSK_MAX_ACTIVE}:{VOSK_LATTICE_BEAM}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    overlay = Path(tempfile.gettempdir()) / f"eaa_vosk_tuned_{digest}"

    try:
        (overlay / "conf").mkdir(parents=True, exist_ok=True)
        for entry in src.iterdir():
            if entry.name == "conf":
                continue
            dst = overlay / entry.name
            if not dst.exists() and not dst.is_symlink():
                dst.symlink_to(entry, target_is_directory=entry.is_dir())

        for conf_entry in (src / "conf").iterdir():
            if conf_entry.name == "model.conf":
                continue
            dst = overlay / "conf" / conf_entry.name
            if not dst.exists() and not dst.is_symlink():
                dst.symlink_to(conf_entry)

        lines: list[str] = []
        for raw_line in model_conf.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("--beam="):
                lines.append(f"--beam={VOSK_BEAM}")
            elif stripped.startswith("--max-active="):
                lines.append(f"--max-active={VOSK_MAX_ACTIVE}")
            elif stripped.startswith("--lattice-beam="):
                lines.append(f"--lattice-beam={VOSK_LATTICE_BEAM}")
            else:
                lines.append(raw_line)
        (overlay / "conf" / "model.conf").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(overlay)
    except OSError:
        return model_path


def _normalize_quiet_pcm(pcm_bytes: bytes) -> bytes:
    """Gently normalize low-gain microphone captures (e.g. WSL RDPSource) without clipping."""
    if len(pcm_bytes) < 2:
        return pcm_bytes
    samples = np.frombuffer(pcm_bytes, dtype=np.int16)
    peak = int(np.max(np.abs(samples)))
    if peak < 200 or peak >= 12000:
        return pcm_bytes
    gain = min(5.0, 16000.0 / float(peak))
    scaled = np.clip(samples.astype(np.float32) * gain, -32768.0, 32767.0).astype(np.int16)
    return scaled.tobytes()


class TranscriptResult(TypedDict):
    text: str
    confidence: float


class BaseSTTEngine(ABC):
    """Abstract base class for speech-to-text engines."""

    @abstractmethod
    def transcribe(self, pcm_bytes: bytes) -> TranscriptResult:
        """Transcribe raw 16 kHz 16-bit mono PCM bytes into text and confidence."""


class VoskSTTEngine(BaseSTTEngine):
    """Vosk speech recognition engine with constrained grammar + [unk] OOV sink (or open grammar)."""

    def __init__(
        self,
        model_path: str,
        grammar: list[str] | None = None,
        enable_wiener: bool = ENABLE_WIENER,
    ) -> None:
        try:
            import vosk  # type: ignore
        except ImportError as exc:
            raise ImportError(
                "Vosk is not installed. Install with: pip install vosk"
            ) from exc

        if not model_path or not os.path.isdir(model_path):
            raise FileNotFoundError(
                f"Vosk model directory not found: '{model_path}'."
            )

        self._enable_wiener = enable_wiener
        effective_model_path = _prepare_tuned_vosk_dir(model_path)
        self._model = vosk.Model(effective_model_path)

        self._cmd_recognizer = None
        if grammar:
            # Include explicit [unk] token so OOV chatter is absorbed rather than forced into commands
            dedup_grammar = list(dict.fromkeys(grammar))
            if "[unk]" not in dedup_grammar:
                dedup_grammar.append("[unk]")

            grammar_json = json.dumps(dedup_grammar)
            self._recognizer = vosk.KaldiRecognizer(self._model, 16000, grammar_json)
            mode_note = f"grammar={len(dedup_grammar)} entries"
        else:
            # Open-vocabulary mode with shared-model safety-command recognizer for short commands
            self._recognizer = vosk.KaldiRecognizer(self._model, 16000)
            cmd_phrases = list(dict.fromkeys(IntentParser.all_grammar_phrases() + ["[unk]"]))
            self._cmd_recognizer = vosk.KaldiRecognizer(self._model, 16000, json.dumps(cmd_phrases))
            self._cmd_recognizer.SetWords(True)
            mode_note = "grammar=open+cmd_fusion"

        self._recognizer.SetWords(True)
        print(f"[stt_adapter] Loaded Vosk model from '{model_path}' ({mode_note})")

    def transcribe(self, pcm_bytes: bytes) -> TranscriptResult:
        """Transcribe PCM bytes and return recognized command text and word confidence."""
        if not pcm_bytes:
            return TranscriptResult(text="", confidence=0.0)

        payload = enhance_noisy_utterance(pcm_bytes) if self._enable_wiener else pcm_bytes
        payload = _normalize_quiet_pcm(payload)
        self._recognizer.AcceptWaveform(payload)
        self._recognizer.AcceptWaveform(_TRAILING_SILENCE_BYTES)
        result = json.loads(self._recognizer.FinalResult())

        tokens = [tok for tok in result.get("text", "").split() if tok != "[unk]"]
        text = " ".join(tokens).strip()

        confidence: float = 0.0
        words = [w for w in result.get("result", []) if w.get("word") != "[unk]"]
        if text:
            if words:
                confidence = sum(w.get("conf", 0.95) for w in words) / len(words)
            else:
                confidence = 0.90

        # If open-vocab missed a canonical fast-path command (e.g. "stop" -> "tough" or
        # "start conveyor" -> "sort conveyor" under noise), check the shared-model command
        # recognizer strictly when word count and speech span match (preventing "do not start"
        # from ever collapsing to "start").
        if self._cmd_recognizer is not None:
            open_intent, _ = IntentParser.parse(text) if text else ("UNKNOWN_INTENT", {})
            self._cmd_recognizer.AcceptWaveform(payload)
            self._cmd_recognizer.AcceptWaveform(_TRAILING_SILENCE_BYTES)
            cmd_res = json.loads(self._cmd_recognizer.FinalResult())
            raw_cmd_tokens = cmd_res.get("text", "").split()
            cmd_words = cmd_res.get("result", [])
            same_len = (len(raw_cmd_tokens) == len(tokens)) or (not tokens and len(raw_cmd_tokens) == 1)
            span_ok = True
            if words and cmd_words:
                open_span = float(words[-1].get("end", 0.0)) - float(words[0].get("start", 0.0))
                cmd_span = float(cmd_words[-1].get("end", 0.0)) - float(cmd_words[0].get("start", 0.0))
                span_ok = abs(open_span - cmd_span) <= 0.30
            if (
                open_intent == "UNKNOWN_INTENT"
                and same_len
                and span_ok
                and raw_cmd_tokens
                and "[unk]" not in raw_cmd_tokens
                and cmd_words
                and all(w.get("word") != "[unk]" and w.get("conf", 0.0) >= 0.85 for w in cmd_words)
            ):
                cmd_conf = sum(w.get("conf", 0.0) for w in cmd_words) / len(cmd_words)
                cmd_text = " ".join(raw_cmd_tokens).strip()
                matched_intent, _ = IntentParser.parse(cmd_text)
                if matched_intent != "UNKNOWN_INTENT" and cmd_conf >= max(0.88, confidence):
                    return TranscriptResult(text=cmd_text, confidence=cmd_conf)

        return TranscriptResult(text=text, confidence=confidence)
