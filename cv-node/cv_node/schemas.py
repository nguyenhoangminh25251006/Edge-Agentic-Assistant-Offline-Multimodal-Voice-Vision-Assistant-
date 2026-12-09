"""schemas.py — Normative ZeroMQ wire schemas for cv-node (§2-§7)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _WireBase(BaseModel):
    model_config = ConfigDict(extra="ignore")


class DetectionWire(_WireBase):
    label: str
    confidence: float = Field(ge=0.0, le=1.0)
    bbox: list[float] = Field(min_length=4, max_length=4)
    class_id: int = 0


class LatencyBreakdownWire(_WireBase):
    """End-to-end stop path latency decomposition (§5.1 / T40)."""

    trigger_inference_ms: float = 0.0
    pub_delivery_retry_ms: float = 0.0
    orchestrator_ms: float = 0.0
    uart_mcu_ms: float = 0.0
    physical_decel_ms: float = 0.0


class StopRequestWire(_WireBase):
    """Published on cv.pub topic ``cv.stop_request``."""

    kind: Literal["cv.stop_request"] = "cv.stop_request"
    event_id: str
    inspection_id: str
    session_id: str
    seq: int = Field(ge=1)
    replayed: bool = False
    belt_speed_mms: float
    lead_px: float
    trigger_center_y_px: float
    frame_height_px: int
    trigger_inference_ms: float
    captured_at: float
    detections: list[DetectionWire] = Field(default_factory=list)


class InspectionVerdictWire(_WireBase):
    """Published on cv.pub topic ``cv.inspection``."""

    kind: Literal["cv.inspection"] = "cv.inspection"
    event_id: str
    inspection_id: str
    session_id: str
    seq: int = Field(ge=1)
    replayed: bool = False
    verdict: Literal["PASS", "FAIL", "FAIL_REVIEW", "BOARD_NOT_ALIGNED"]
    reason: str | None = None
    counts: dict[str, int]
    valid_frames: int = Field(ge=0)
    on_ratio: float = Field(ge=0.0, le=1.0)
    off_ratio: float = Field(ge=0.0, le=1.0)
    confidence: float = Field(ge=0.0, le=1.0)
    model_id: str
    latency_ms: float = Field(ge=0.0)
    captured_at: float
    detections: list[DetectionWire] = Field(default_factory=list)
    evidence_path: str | None = None
    stop_error_px: float | None = None
    lead_px_updated: float | None = None


class HealthSnapshotWire(_WireBase):
    """Published at 1 Hz on cv.pub topic ``cv.health``."""

    kind: Literal["cv.health"] = "cv.health"
    session_id: str | None = None
    armed: bool = False
    running: bool = False
    last_seq: int = 0
    belt_speed_mms: float
    model_id: str
    capture_source: str
    fps: float = 0.0
    delivery_fault: bool = False
    uptime_s: float = 0.0
    ts: float


class RpcRequestWire(_WireBase):
    """Inbound REQ on cv.rpc."""

    cmd: Literal["HELLO", "ARM", "DISARM", "START", "STOP", "STATUS", "ACK_STOP", "REPLAY"]
    req_id: str
    session_id: str | None = None
    belt_speed_mms: float | None = None
    event_id: str | None = None
    inspection_id: str | None = None
    seq: int | None = None
    from_seq: int | None = None
    extra: dict[str, Any] = Field(default_factory=dict)
