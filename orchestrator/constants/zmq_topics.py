"""ZeroMQ topic names and default IPC endpoints.

The router is the subscriber/puller:
  * CV and sensor: router SUB **connects** to a producer PUB.
  * STT and UI:    router PULL **binds**, producers PUSH-connect to it.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

TOPIC_CV_FRAME = "cv.frame"
TOPIC_CV_STOP_REQUEST = "cv.stop_request"
TOPIC_CV_INSPECTION = "cv.inspection"
TOPIC_CV_HEALTH = "cv.health"
TOPIC_STT_INTENT = "stt.intent"
TOPIC_SENSOR_SNAPSHOT = "sensor.snapshot"
TOPIC_UI_COMMAND = "ui.command"

ALL_TOPICS = (
    TOPIC_CV_FRAME,
    TOPIC_STT_INTENT,
    TOPIC_SENSOR_SNAPSHOT,
    TOPIC_UI_COMMAND,
)

# SUB sockets only ask for the prefixes they understand.
CV_SUBSCRIPTION_PREFIX = "cv."
SENSOR_SUBSCRIPTION_PREFIX = "sensor."
HMI_TOPIC_PREFIX = "hmi."

# Outbound HMI PUB topics (orchestrator -> hmi-web)
TOPIC_HMI_TELEMETRY = "hmi.telemetry"
TOPIC_HMI_STATE = "hmi.state"
TOPIC_HMI_EVENT = "hmi.event"
TOPIC_HMI_INSPECTION = "hmi.inspection"
TOPIC_HMI_VOICE = "hmi.voice"
TOPIC_HMI_VOICE_STATUS = "hmi.voice_status"
TOPIC_HMI_DIAGNOSTICS = "hmi.diagnostics"
TOPIC_HMI_FRAME = "hmi.frame"
TOPIC_HMI_SNAPSHOT = "hmi.snapshot"
TOPIC_HMI_CV_DETECTION = "hmi.cv_detection"


def default_ipc_dir() -> Path:
    raw = os.environ.get("EAA_IPC_DIR")
    if raw:
        return Path(raw).expanduser()
    return Path(tempfile.gettempdir()) / "eaa"


def _endpoint(ipc_dir: Path, name: str) -> str:
    return f"ipc://{ipc_dir / name}"


@dataclass(frozen=True, slots=True)
class RouterEndpoints:
    cv_sub: str
    sensor_sub: str
    stt_pull: str
    ui_pull: str

    @classmethod
    def default(cls, ipc_dir: str | Path | None = None) -> RouterEndpoints:
        directory = Path(ipc_dir).expanduser() if ipc_dir is not None else default_ipc_dir()
        return cls(
            cv_sub=_endpoint(directory, "cv.pub"),
            sensor_sub=_endpoint(directory, "sensor.pub"),
            stt_pull=_endpoint(directory, "stt.pull"),
            ui_pull=_endpoint(directory, "ui.pull"),
        )

    @property
    def bind_endpoints(self) -> tuple[str, ...]:
        """Endpoints the router binds (PULL)."""
        return (self.stt_pull, self.ui_pull)

    @property
    def connect_endpoints(self) -> tuple[str, ...]:
        """Endpoints the router connects to (SUB)."""
        return (self.cv_sub, self.sensor_sub)


@dataclass(frozen=True, slots=True)
class TTSEndpoints:
    """ZeroMQ endpoints connecting orchestrator -> container-tts."""

    tts_pull: str
    tts_status_pub: str

    @classmethod
    def default(cls, ipc_dir: str | Path | None = None) -> TTSEndpoints:
        directory = Path(ipc_dir).expanduser() if ipc_dir is not None else default_ipc_dir()
        return cls(
            tts_pull=_endpoint(directory, "tts.pull"),
            tts_status_pub=_endpoint(directory, "tts_status.pub"),
        )


@dataclass(frozen=True, slots=True)
class HmiEndpoints:
    """ZeroMQ endpoints connecting orchestrator <-> hmi-web / cv camera feed."""

    hmi_pub: str
    cv_frame_pull: str = ""

    @classmethod
    def default(cls, ipc_dir: str | Path | None = None) -> HmiEndpoints:
        explicit = os.environ.get("EAA_HMI_PUB_ENDPOINT")
        explicit_cv = os.environ.get("EAA_CV_FRAME_PULL_ENDPOINT")
        if os.name == "nt":
            return cls(
                hmi_pub=(explicit if explicit and ipc_dir is None else "tcp://127.0.0.1:5560"),
                cv_frame_pull=(
                    explicit_cv if explicit_cv and ipc_dir is None else "tcp://127.0.0.1:5562"
                ),
            )
        directory = Path(ipc_dir).expanduser() if ipc_dir is not None else default_ipc_dir()
        return cls(
            hmi_pub=(explicit if explicit and ipc_dir is None else _endpoint(directory, "hmi.pub")),
            cv_frame_pull=(
                explicit_cv
                if explicit_cv and ipc_dir is None
                else _endpoint(directory, "cv_frame.pull")
            ),
        )


@dataclass(frozen=True, slots=True)
class CvEndpoints:
    """ZeroMQ endpoints connecting orchestrator <-> cv."""

    cv_pub: str
    cv_rpc: str

    @classmethod
    def default(cls, ipc_dir: str | Path | None = None) -> CvEndpoints:
        explicit_pub = os.environ.get("EAA_CV_PUB_ENDPOINT")
        explicit_rpc = os.environ.get("EAA_CV_RPC_ENDPOINT")
        if os.name == "nt":
            return cls(
                cv_pub=(explicit_pub if explicit_pub and ipc_dir is None else "tcp://127.0.0.1:5570"),
                cv_rpc=(explicit_rpc if explicit_rpc and ipc_dir is None else "tcp://127.0.0.1:5571"),
            )
        directory = Path(ipc_dir).expanduser() if ipc_dir is not None else default_ipc_dir()
        return cls(
            cv_pub=(explicit_pub if explicit_pub and ipc_dir is None else _endpoint(directory, "cv.pub")),
            cv_rpc=(explicit_rpc if explicit_rpc and ipc_dir is None else _endpoint(directory, "cv.rpc")),
        )


__all__ = [
    "ALL_TOPICS",
    "CV_SUBSCRIPTION_PREFIX",
    "CvEndpoints",
    "HMI_TOPIC_PREFIX",
    "HmiEndpoints",
    "RouterEndpoints",
    "SENSOR_SUBSCRIPTION_PREFIX",
    "TOPIC_CV_FRAME",
    "TOPIC_CV_HEALTH",
    "TOPIC_CV_INSPECTION",
    "TOPIC_CV_STOP_REQUEST",
    "TOPIC_HMI_DIAGNOSTICS",
    "TOPIC_HMI_EVENT",
    "TOPIC_HMI_FRAME",
    "TOPIC_HMI_CV_DETECTION",
    "TOPIC_HMI_INSPECTION",
    "TOPIC_HMI_SNAPSHOT",
    "TOPIC_HMI_STATE",
    "TOPIC_HMI_TELEMETRY",
    "TOPIC_HMI_VOICE",
    "TOPIC_HMI_VOICE_STATUS",
    "TOPIC_SENSOR_SNAPSHOT",
    "TOPIC_STT_INTENT",
    "TOPIC_UI_COMMAND",
    "TTSEndpoints",
    "default_ipc_dir",
]
