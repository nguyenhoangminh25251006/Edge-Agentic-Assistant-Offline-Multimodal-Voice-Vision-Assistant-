"""config.py — Environment and YAML configuration for the CV service."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MIN_BELT_SPEED_MMS = 12.0
MAX_BELT_SPEED_MMS = 60.0


def default_ipc_dir() -> Path:
    raw = os.environ.get("EAA_IPC_DIR")
    if raw:
        return Path(raw).expanduser()
    return Path(tempfile.gettempdir()) / "eaa"


def _endpoint(ipc_dir: Path, name: str, tcp_port: int) -> str:
    if os.name == "nt":
        return f"tcp://127.0.0.1:{tcp_port}"
    return f"ipc://{ipc_dir / name}"


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    return default if raw is None or raw == "" else int(raw)


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    return default if raw is None or raw == "" else float(raw)


def _env_bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class CvEndpoints:
    """ZeroMQ endpoints owned or connected by the CV service."""

    cv_pub: str
    cv_rpc: str
    cv_frames: str
    cv_frame_pull: str

    @classmethod
    def default(cls, ipc_dir: str | Path | None = None, env: Mapping[str, str] | None = None) -> CvEndpoints:
        values = os.environ if env is None else env
        directory = Path(ipc_dir).expanduser() if ipc_dir is not None else default_ipc_dir()
        return cls(
            cv_pub=values.get("EAA_CV_PUB_ENDPOINT") or _endpoint(directory, "cv.pub", 5570),
            cv_rpc=values.get("EAA_CV_RPC_ENDPOINT") or _endpoint(directory, "cv.rpc", 5571),
            cv_frames=values.get("EAA_CV_FRAMES_ENDPOINT") or _endpoint(directory, "cv.frames", 5572),
            cv_frame_pull=values.get("EAA_CV_FRAME_PULL_ENDPOINT") or _endpoint(directory, "cv_frame.pull", 5562),
        )


@dataclass(frozen=True, slots=True)
class CvNodeConfig:
    """Runtime configuration for the CV service."""

    # Endpoints
    endpoints: CvEndpoints

    # Capture source: "uvc" (default) or "zmq"
    capture_source: str = "uvc"
    uvc_device: str = "/dev/video0"
    camera_id: str = "cam0"
    frame_width: int = 640
    frame_height: int = 480
    target_fps: float = 15.0
    jpeg_quality: int = 80
    preview_enabled: bool = True

    # Model manifest (None -> StubDetector for model-free bring-up)
    model_manifest_path: Path | None = None
    nms_iou_threshold: float = 0.45

    # Stop-request delivery & replay
    stop_retry_interval_ms: int = 50
    stop_ack_timeout_ms: int = 1000
    replay_ring_capacity: int = 64

    # Adaptive stop lead & speed envelope (12-60 mm/s)
    default_belt_speed_mms: float = 13.0
    max_validated_speed_mms: float = 13.0
    lead_px_per_mms: float = 2.0
    lead_gain: float = 0.5
    lead_max_px: float = 160.0
    lead_buckets_path: Path = Path("volumes/data/cv_lead_buckets.json")

    # Tri-state voting
    min_valid_frames: int = 10
    pass_ratio: float = 0.80
    fail_ratio: float = 0.80
    inspection_window_frames: int = 15

    # Evidence & audit
    evidence_dir: Path = Path("volumes/data/cv_evidence")
    audit_log_path: Path = Path("volumes/data/cv_audit.jsonl")
    save_evidence_jpegs: bool = True

    # Logging
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if self.capture_source not in {"uvc", "zmq"}:
            raise ValueError(f"Unsupported capture_source: {self.capture_source!r}")
        if not (0.5 < self.pass_ratio <= 1.0):
            raise ValueError(f"pass_ratio must be in (0.5, 1.0], got {self.pass_ratio}")
        if not (0.5 < self.fail_ratio <= 1.0):
            raise ValueError(f"fail_ratio must be in (0.5, 1.0], got {self.fail_ratio}")
        if self.min_valid_frames < 1:
            raise ValueError("min_valid_frames must be >= 1")
        if self.replay_ring_capacity < 1:
            raise ValueError("replay_ring_capacity must be >= 1")
        if not (MIN_BELT_SPEED_MMS <= self.default_belt_speed_mms <= MAX_BELT_SPEED_MMS):
            raise ValueError(
                f"default_belt_speed_mms ({self.default_belt_speed_mms}) outside [{MIN_BELT_SPEED_MMS}, {MAX_BELT_SPEED_MMS}]"
            )
        if not (MIN_BELT_SPEED_MMS <= self.max_validated_speed_mms <= MAX_BELT_SPEED_MMS):
            raise ValueError(
                f"max_validated_speed_mms ({self.max_validated_speed_mms}) outside [{MIN_BELT_SPEED_MMS}, {MAX_BELT_SPEED_MMS}]"
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CvNodeConfig:
        values = os.environ if env is None else env
        ipc_raw = values.get("EAA_IPC_DIR")
        ipc_dir = Path(ipc_raw).expanduser() if ipc_raw else default_ipc_dir()
        manifest_raw = values.get("EAA_CV_MODEL_MANIFEST")
        default_manifest = Path("model_manifest.yaml")
        manifest_path = (
            Path(manifest_raw).expanduser()
            if manifest_raw
            else (default_manifest if default_manifest.exists() else None)
        )
        return cls(
            endpoints=CvEndpoints.default(ipc_dir=ipc_dir, env=values),
            capture_source=values.get("EAA_CV_CAPTURE_SOURCE", "uvc").strip().lower(),
            uvc_device=values.get("EAA_CV_UVC_DEVICE", "/dev/video0"),
            camera_id=values.get("EAA_CV_CAMERA_ID", "cam0"),
            frame_width=_env_int(values, "EAA_CV_FRAME_WIDTH", 640),
            frame_height=_env_int(values, "EAA_CV_FRAME_HEIGHT", 480),
            target_fps=_env_float(values, "EAA_CV_TARGET_FPS", 15.0),
            jpeg_quality=_env_int(values, "EAA_CV_JPEG_QUALITY", 80),
            preview_enabled=_env_bool(values, "EAA_CV_PREVIEW_ENABLED", True),
            model_manifest_path=manifest_path,
            nms_iou_threshold=_env_float(values, "EAA_CV_NMS_IOU_THRESHOLD", 0.45),
            stop_retry_interval_ms=_env_int(values, "EAA_CV_STOP_RETRY_MS", 50),
            stop_ack_timeout_ms=_env_int(values, "EAA_CV_STOP_ACK_TIMEOUT_MS", 1000),
            replay_ring_capacity=_env_int(values, "EAA_CV_REPLAY_CAPACITY", 64),
            default_belt_speed_mms=_env_float(values, "EAA_CV_DEFAULT_SPEED_MMS", 13.0),
            max_validated_speed_mms=_env_float(values, "EAA_CV_MAX_VALIDATED_SPEED_MMS", 13.0),
            lead_px_per_mms=_env_float(values, "EAA_CV_LEAD_PX_PER_MMS", 2.0),
            lead_gain=_env_float(values, "EAA_CV_LEAD_GAIN", 0.5),
            lead_max_px=_env_float(values, "EAA_CV_LEAD_MAX_PX", 160.0),
            lead_buckets_path=Path(values.get("EAA_CV_LEAD_BUCKETS_PATH", "volumes/data/cv_lead_buckets.json")),
            min_valid_frames=_env_int(values, "EAA_CV_MIN_VALID_FRAMES", 10),
            pass_ratio=_env_float(values, "EAA_CV_PASS_RATIO", 0.80),
            fail_ratio=_env_float(values, "EAA_CV_FAIL_RATIO", 0.80),
            inspection_window_frames=_env_int(values, "EAA_CV_WINDOW_FRAMES", 15),
            evidence_dir=Path(values.get("EAA_CV_EVIDENCE_DIR", "volumes/data/cv_evidence")),
            audit_log_path=Path(values.get("EAA_CV_AUDIT_LOG", "volumes/data/cv_audit.jsonl")),
            save_evidence_jpegs=_env_bool(values, "EAA_CV_SAVE_EVIDENCE", True),
            log_level=values.get("EAA_LOG_LEVEL", "INFO").upper(),
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CvNodeConfig:
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)
