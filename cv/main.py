"""main.py — Main CV service runtime & CLI entry point."""

from __future__ import annotations

import faulthandler
import logging
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from config import CvNodeConfig
from cv_engine.manifest import load_detector_from_manifest
from evidence import EvidenceStore
from ingest.capture import CapturedFrame, UvcFrameSource, ZmqFrameSource
from schemas import (
    DetectionWire,
    DetectorBackend,
    FrameOutcome,
    HealthSnapshotWire,
    InferenceResult,
    InspectionVerdictWire,
    RpcRequestWire,
    StopRequestWire,
)
from state_event_extract.replay_ring import ReplayRingBuffer
from state_event_extract.stop_lead import AdaptiveStopLead, validate_belt_speed
from state_event_extract.voting import aggregate_votes
from zmq_client import CvTransport

LOGGER = logging.getLogger(__name__)
HEARTBEAT_INTERVAL_S = 10.0


@dataclass(slots=True)
class _OutstandingStop:
    event_id: str
    inspection_id: str
    session_id: str
    seq: int
    payload: dict[str, Any]
    created_mono: float
    last_sent_mono: float
    acknowledged: bool = False
    timed_out: bool = False


@dataclass(slots=True)
class _ActiveInspection:
    inspection_id: str
    session_id: str
    belt_speed_mms: float
    outcomes: list[FrameOutcome] = field(default_factory=list)
    last_center_y_px: float | None = None
    last_frame_height_px: int = 480
    last_detections: list[DetectionWire] = field(default_factory=list)
    last_jpeg: bytes | None = None
    started_mono: float = field(default_factory=time.monotonic)


class CvNodeService:
    """Self-contained CV pipeline service implementing the compiled v6.2 + P1 spec."""

    def __init__(
        self,
        config: CvNodeConfig,
        *,
        detector: DetectorBackend | None = None,
        transport: CvTransport | None = None,
    ) -> None:
        self._cfg = config
        self._detector = detector or load_detector_from_manifest(config.model_manifest_path)
        self._transport = transport or CvTransport(
            config.endpoints,
            preview_enabled=config.preview_enabled,
        )
        self._stop_lead = AdaptiveStopLead(
            lead_px_per_mms=config.lead_px_per_mms,
            lead_gain=config.lead_gain,
            lead_max_px=config.lead_max_px,
            buckets_path=config.lead_buckets_path,
        )
        self._replay = ReplayRingBuffer(capacity=config.replay_ring_capacity)
        self._evidence = EvidenceStore(
            evidence_dir=config.evidence_dir,
            audit_log_path=config.audit_log_path,
            save_jpegs=config.save_evidence_jpegs,
        )

        self._uvc: UvcFrameSource | None = None
        self._zmq_frames: ZmqFrameSource | None = None
        if config.capture_source == "uvc":
            self._uvc = UvcFrameSource(
                device=config.uvc_device,
                camera_id=config.camera_id,
                width=config.frame_width,
                height=config.frame_height,
                fps=config.target_fps,
                jpeg_quality=config.jpeg_quality,
            )
        else:
            self._zmq_frames = ZmqFrameSource(
                endpoint=config.endpoints.cv_frames,
                camera_id=config.camera_id,
            )

        self._session_id: str | None = uuid.uuid4().hex
        self._armed: bool = True
        self._running_inspection: bool = False
        self._belt_speed_mms: float = validate_belt_speed(
            config.default_belt_speed_mms,
            max_validated_mms=config.max_validated_speed_mms,
        )
        self._seq: int = 0
        self._delivery_fault: bool = False
        self._outstanding_stop: _OutstandingStop | None = None
        self._active_inspection: _ActiveInspection | None = None

        self._started_mono: float = time.monotonic()
        self._last_health_mono: float = 0.0
        self._last_heartbeat_mono: float = 0.0
        self._last_fps: float = 0.0
        self._last_frame_id: int | None = None
        self._last_frame_mono: float | None = None
        self._last_inference_ms: float | None = None
        self._last_detection_count: int = 0
        self._last_detection_summary = "none"
        self._last_detections: list[DetectionWire] = []
        self._loop_running: bool = False
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self, *, start_capture: bool = True) -> None:
        self._started_mono = time.monotonic()
        self._transport.start()
        if start_capture:
            if self._uvc is not None:
                self._uvc.start()
            if self._zmq_frames is not None:
                self._zmq_frames.start()
            LOGGER.info(
                "CV service started: model=%s capture_source=%s camera_id=%s "
                "inference_mode=passive cv_pub=%s cv_rpc=%s",
                self._detector.model_id,
                self._cfg.capture_source,
                self._cfg.camera_id,
                self._cfg.endpoints.cv_pub,
                self._cfg.endpoints.cv_rpc,
            )

    def request_stop(self) -> None:
        """Signal ``run_forever()`` to exit cleanly at the end of the current tick."""
        self._loop_running = False

    def stop(self) -> None:
        self._loop_running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._uvc is not None:
            self._uvc.stop()
        if self._zmq_frames is not None:
            self._zmq_frames.stop()
        self._transport.stop()

    def run_forever(self) -> None:
        self._loop_running = True
        try:
            while self._loop_running:
                self.step()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def step(self) -> None:
        """Execute one non-blocking tick: RPCs, frame capture/inference, retries, 1 Hz health."""
        now_mono = time.monotonic()

        # 1. Service inbound cv.rpc
        raw_rpc = self._transport.poll_rpc()
        if raw_rpc is not None:
            reply = self.handle_rpc(raw_rpc)
            self._transport.send_rpc_reply(reply)

        # 2. Poll latest frame & run inference (skip already-processed UVC frame)
        frame = self._poll_frame()
        if frame is not None and id(frame) != self._last_frame_id:
            self._last_frame_id = id(frame)
            self._last_frame_mono = now_mono
            self._last_fps = frame.fps
            self._transport.publish_preview(
                {
                    "ts": frame.captured_at,
                    "camera_id": frame.camera_id,
                    "width": frame.width,
                    "height": frame.height,
                    "fps": frame.fps,
                },
                frame.jpeg_bytes,
            )
            result = self.process_frame(frame)
            if result is not None:
                self._last_inference_ms = result.inference_ms
                self._last_detection_count = len(result.detections)
                labels = [
                    f"{d.label}:{d.confidence:.2f}" for d in result.detections[:3]
                ]
                self._last_detection_summary = ",".join(labels) or "none"
                self._last_detections = [
                    DetectionWire(
                        label=d.label,
                        confidence=d.confidence,
                        bbox=list(d.bbox),
                        class_id=d.class_id,
                    )
                    for d in result.detections[:20]
                ]

        # 3. Retransmit unacknowledged stop_request at configured interval (default 50 ms)
        self._tick_stop_retransmit(now_mono)

        # 4. 1 Hz cv.health snapshot
        if (now_mono - self._last_health_mono) >= 1.0:
            self._last_health_mono = now_mono
            self._publish_health(now_mono)
        if (now_mono - self._last_heartbeat_mono) >= HEARTBEAT_INTERVAL_S:
            self._last_heartbeat_mono = now_mono
            self._log_heartbeat(now_mono)

    def _log_heartbeat(self, now_mono: float) -> None:
        frame_age = (
            "never"
            if self._last_frame_mono is None
            else f"{max(0.0, now_mono - self._last_frame_mono):.1f}s"
        )
        last_inference = (
            "none"
            if self._last_inference_ms is None
            else (
                f"{self._last_inference_ms:.1f}ms/{self._last_detection_count} detections"
                f"[{self._last_detection_summary}]"
            )
        )
        LOGGER.info(
            "CV heartbeat: uptime=%.0fs model=%s capture_source=%s frame_age=%s fps=%.1f "
            "armed=%s inference_active=%s inspection=%s last_inference=%s delivery_fault=%s",
            max(0.0, now_mono - self._started_mono),
            self._detector.model_id,
            self._cfg.capture_source,
            frame_age,
            self._last_fps,
            self._armed,
            bool(self._session_id and self._armed),
            self._running_inspection,
            last_inference,
            self._delivery_fault,
        )

    # ------------------------------------------------------------------
    # RPC Handling
    # ------------------------------------------------------------------

    def handle_rpc(self, raw: dict[str, Any]) -> dict[str, Any]:
        req_id = str(raw.get("req_id") or "")
        try:
            req = RpcRequestWire.model_validate(raw)
        except Exception:
            return {"ok": False, "req_id": req_id, "error": "BAD_ARG"}

        cmd = req.cmd
        if cmd == "HELLO":
            new_sid = req.session_id or uuid.uuid4().hex
            if new_sid != self._session_id:
                self._session_id = new_sid
                self._seq = 0
                self._replay.clear()
                self._outstanding_stop = None
                self._active_inspection = None
                self._delivery_fault = False
            return {
                "ok": True,
                "req_id": req.req_id,
                "session_id": self._session_id,
                "model_id": self._detector.model_id,
                "capture_source": self._cfg.capture_source,
            }

        if cmd == "ARM":
            if not self._session_id:
                return {"ok": False, "req_id": req.req_id, "error": "BAD_STATE"}
            speed = req.belt_speed_mms if req.belt_speed_mms is not None else self._belt_speed_mms
            try:
                validated = validate_belt_speed(
                    speed, max_validated_mms=self._cfg.max_validated_speed_mms
                )
            except ValueError as exc:
                return {"ok": False, "req_id": req.req_id, "error": "BAD_ARG", "detail": str(exc)}
            self._belt_speed_mms = validated
            self._armed = True
            return {
                "ok": True,
                "req_id": req.req_id,
                "session_id": self._session_id,
                "armed": True,
                "belt_speed_mms": self._belt_speed_mms,
            }

        if cmd == "DISARM":
            self._armed = False
            self._running_inspection = False
            self._outstanding_stop = None
            self._active_inspection = None
            return {
                "ok": True,
                "req_id": req.req_id,
                "session_id": self._session_id,
                "armed": False,
            }

        if cmd == "START":
            if not self._session_id or not self._armed:
                return {"ok": False, "req_id": req.req_id, "error": "BAD_STATE"}
            if req.belt_speed_mms is not None:
                try:
                    self._belt_speed_mms = validate_belt_speed(
                        req.belt_speed_mms, max_validated_mms=self._cfg.max_validated_speed_mms
                    )
                except ValueError as exc:
                    return {"ok": False, "req_id": req.req_id, "error": "BAD_ARG", "detail": str(exc)}
            self._running_inspection = True
            return {
                "ok": True,
                "req_id": req.req_id,
                "session_id": self._session_id,
                "running": True,
                "belt_speed_mms": self._belt_speed_mms,
            }

        if cmd == "STOP":
            self._running_inspection = False
            self._outstanding_stop = None
            self._active_inspection = None
            return {
                "ok": True,
                "req_id": req.req_id,
                "session_id": self._session_id,
                "running": False,
            }

        if cmd == "STATUS":
            return {
                "ok": True,
                "req_id": req.req_id,
                "session_id": self._session_id,
                "armed": self._armed,
                "running": self._running_inspection,
                "last_seq": self._seq,
                "belt_speed_mms": self._belt_speed_mms,
                "model_id": self._detector.model_id,
                "delivery_fault": self._delivery_fault,
                "pending_stop": (
                    self._outstanding_stop is not None and not self._outstanding_stop.acknowledged
                ),
            }

        if cmd == "ACK_STOP":
            return self._handle_ack_stop(req)

        if cmd == "REPLAY":
            return self._handle_replay(req)

        return {"ok": False, "req_id": req.req_id, "error": "BAD_ARG"}

    def _handle_ack_stop(self, req: RpcRequestWire) -> dict[str, Any]:
        out = self._outstanding_stop
        if out is None:
            return {"ok": False, "req_id": req.req_id, "error": "BAD_STATE"}
        if (
            req.event_id != out.event_id
            or req.inspection_id != out.inspection_id
            or req.session_id != out.session_id
            or req.seq != out.seq
        ):
            LOGGER.warning(
                "ACK_STOP mismatch: got=(%s,%s,%s,%s) expected=(%s,%s,%s,%s)",
                req.event_id,
                req.inspection_id,
                req.session_id,
                req.seq,
                out.event_id,
                out.inspection_id,
                out.session_id,
                out.seq,
            )
            return {"ok": False, "req_id": req.req_id, "error": "BAD_ARG"}

        out.acknowledged = True
        self._delivery_fault = False
        return {
            "ok": True,
            "req_id": req.req_id,
            "acknowledged": True,
            "event_id": out.event_id,
            "inspection_id": out.inspection_id,
            "session_id": out.session_id,
            "seq": out.seq,
        }

    def _handle_replay(self, req: RpcRequestWire) -> dict[str, Any]:
        if not self._session_id or req.session_id != self._session_id:
            return {"ok": False, "req_id": req.req_id, "error": "BAD_STATE"}
        if req.from_seq is None or req.from_seq < 1:
            return {"ok": False, "req_id": req.req_id, "error": "BAD_ARG"}
        result = self._replay.query(req.from_seq)
        return {
            "ok": True,
            "req_id": req.req_id,
            "session_id": self._session_id,
            **result,
        }

    # ------------------------------------------------------------------
    # Frame Processing, Trigger & Voting
    # ------------------------------------------------------------------

    def _poll_frame(self) -> CapturedFrame | None:
        if self._uvc is not None:
            return self._uvc.latest()
        if self._zmq_frames is not None:
            return self._zmq_frames.poll_latest()
        return None

    def process_frame(self, frame: CapturedFrame) -> InferenceResult | None:
        if not (self._session_id and self._armed):
            return None

        result = self._detector.detect(frame.frame_bgr)
        det_wires = [
            DetectionWire(
                label=d.label,
                confidence=d.confidence,
                bbox=list(d.bbox),
                class_id=d.class_id,
            )
            for d in result.detections
        ]
        if not self._running_inspection:
            return result

        # If not currently in an inspection window, check stop-lead trigger
        if self._active_inspection is None:
            if result.target_center_y_px is not None:
                triggered, lead_px = self._stop_lead.should_trigger(
                    center_y_px=result.target_center_y_px,
                    frame_height_px=frame.height,
                    belt_speed_mms=self._belt_speed_mms,
                )
                if triggered:
                    self._emit_stop_request(
                        frame=frame,
                        result=result,
                        lead_px=lead_px,
                        det_wires=det_wires,
                    )
            return result

        # Inside active inspection window: collect tri-state votes
        insp = self._active_inspection
        insp.outcomes.append(result.outcome)
        if result.target_center_y_px is not None:
            insp.last_center_y_px = result.target_center_y_px
        insp.last_frame_height_px = frame.height
        insp.last_detections = det_wires
        insp.last_jpeg = frame.jpeg_bytes

        if len(insp.outcomes) >= self._cfg.inspection_window_frames:
            self._finalize_inspection(insp, captured_at=frame.captured_at, latency_ms=result.inference_ms)
        return result

    def _emit_stop_request(
        self,
        *,
        frame: CapturedFrame,
        result: InferenceResult,
        lead_px: float,
        det_wires: list[DetectionWire],
    ) -> None:
        assert self._session_id is not None
        self._seq += 1
        seq = self._seq
        event_id = uuid.uuid4().hex
        inspection_id = uuid.uuid4().hex
        wire = StopRequestWire(
            event_id=event_id,
            inspection_id=inspection_id,
            session_id=self._session_id,
            seq=seq,
            replayed=False,
            belt_speed_mms=self._belt_speed_mms,
            lead_px=round(lead_px, 4),
            trigger_center_y_px=round(float(result.target_center_y_px or 0.0), 4),
            frame_height_px=frame.height,
            trigger_inference_ms=round(result.inference_ms, 3),
            captured_at=frame.captured_at,
            detections=det_wires,
        )
        payload = wire.model_dump()
        now_mono = time.monotonic()

        self._replay.append(payload)
        self._evidence.append_audit(payload)
        self._transport.publish_event("cv.stop_request", payload)

        self._outstanding_stop = _OutstandingStop(
            event_id=event_id,
            inspection_id=inspection_id,
            session_id=self._session_id,
            seq=seq,
            payload=payload,
            created_mono=now_mono,
            last_sent_mono=now_mono,
        )
        self._active_inspection = _ActiveInspection(
            inspection_id=inspection_id,
            session_id=self._session_id,
            belt_speed_mms=self._belt_speed_mms,
            last_center_y_px=result.target_center_y_px,
            last_frame_height_px=frame.height,
            last_detections=det_wires,
            last_jpeg=frame.jpeg_bytes,
            started_mono=now_mono,
        )

    def _finalize_inspection(
        self,
        insp: _ActiveInspection,
        *,
        captured_at: float,
        latency_ms: float,
    ) -> None:
        assert self._session_id is not None
        vote = aggregate_votes(
            insp.outcomes,
            min_valid=self._cfg.min_valid_frames,
            pass_ratio=self._cfg.pass_ratio,
            fail_ratio=self._cfg.fail_ratio,
        )

        stop_error_px: float | None = None
        lead_updated: float | None = None
        if insp.last_center_y_px is not None:
            stop_error_px, lead_updated = self._stop_lead.record_stop_outcome(
                belt_speed_mms=insp.belt_speed_mms,
                frame_height_px=insp.last_frame_height_px,
                centre_y_final_px=insp.last_center_y_px,
            )

        evidence_path = self._evidence.save_snapshot(
            session_id=insp.session_id,
            inspection_id=insp.inspection_id,
            jpeg_bytes=insp.last_jpeg,
        )

        self._seq += 1
        event_id = uuid.uuid4().hex
        wire = InspectionVerdictWire(
            event_id=event_id,
            inspection_id=insp.inspection_id,
            session_id=insp.session_id,
            seq=self._seq,
            replayed=False,
            verdict=vote.verdict,  # type: ignore[arg-type]
            reason=vote.reason,
            counts=vote.counts,
            valid_frames=vote.valid_frames,
            on_ratio=vote.on_ratio,
            off_ratio=vote.off_ratio,
            confidence=vote.confidence,
            model_id=self._detector.model_id,
            latency_ms=round(latency_ms, 3),
            captured_at=captured_at,
            detections=insp.last_detections,
            evidence_path=evidence_path,
            stop_error_px=stop_error_px,
            lead_px_updated=lead_updated,
        )
        payload = wire.model_dump()
        self._replay.append(payload)
        self._evidence.append_audit(payload)
        self._transport.publish_event("cv.inspection", payload)
        self._active_inspection = None

    def _tick_stop_retransmit(self, now_mono: float) -> None:
        out = self._outstanding_stop
        if out is None or out.acknowledged or out.timed_out:
            return
        elapsed_ms = (now_mono - out.created_mono) * 1000.0
        if elapsed_ms >= self._cfg.stop_ack_timeout_ms:
            out.timed_out = True
            self._delivery_fault = True
            LOGGER.error(
                "ACK_STOP timeout after %.1f ms for event_id=%s seq=%d",
                elapsed_ms,
                out.event_id,
                out.seq,
            )
            return

        since_last_ms = (now_mono - out.last_sent_mono) * 1000.0
        if since_last_ms >= self._cfg.stop_retry_interval_ms:
            out.last_sent_mono = now_mono
            self._transport.publish_event("cv.stop_request", out.payload)

    def _publish_health(self, now_mono: float) -> None:
        health = HealthSnapshotWire(
            session_id=self._session_id,
            armed=self._armed,
            inference_active=bool(self._session_id and self._armed),
            running=self._running_inspection,
            inference_ms=self._last_inference_ms,
            detections=self._last_detections,
            last_seq=self._seq,
            belt_speed_mms=self._belt_speed_mms,
            model_id=self._detector.model_id,
            capture_source=self._cfg.capture_source,
            fps=self._last_fps,
            delivery_fault=self._delivery_fault,
            uptime_s=round(now_mono - self._started_mono, 2),
            ts=time.time(),
        )
        self._transport.publish_event("cv.health", health.model_dump())


def main() -> int:
    faulthandler.enable(file=sys.stderr, all_threads=True)
    cfg = CvNodeConfig.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    service = CvNodeService(cfg)

    def _handle_sig(*_: object) -> None:
        service.request_stop()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    service.start(start_capture=True)
    service.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
