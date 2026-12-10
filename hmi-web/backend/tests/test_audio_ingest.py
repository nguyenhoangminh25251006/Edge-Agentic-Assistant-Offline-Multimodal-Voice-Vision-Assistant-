import json

from app.ingest import OrchestratorIngest


class _AudioCapture:
    def __init__(self) -> None:
        self.frames: list[bytes] = []

    def broadcast_tts_audio(self, frame: bytes) -> None:
        self.frames.append(frame)


def test_tts_audio_is_framed_for_browser_websocket() -> None:
    ingest = object.__new__(OrchestratorIngest)
    ingest._state = _AudioCapture()
    metadata = json.dumps(
        {"request_id": "clip-1", "sample_rate": 16000, "preempt": False}
    ).encode()
    pcm = b"\x01\x00\x02\x00"

    ingest._dispatch_tts_audio([b"tts.audio", metadata, pcm])

    frame = ingest._state.frames[0]
    metadata_length = int.from_bytes(frame[:4], "big")
    assert json.loads(frame[4 : 4 + metadata_length]) == {
        "request_id": "clip-1",
        "sample_rate": 16000,
        "preempt": False,
    }
    assert frame[4 + metadata_length :] == pcm


def test_invalid_tts_audio_is_not_broadcast() -> None:
    ingest = object.__new__(OrchestratorIngest)
    ingest._state = _AudioCapture()

    ingest._dispatch_tts_audio([b"tts.audio", b"{}", b"\x01"])

    assert ingest._state.frames == []
