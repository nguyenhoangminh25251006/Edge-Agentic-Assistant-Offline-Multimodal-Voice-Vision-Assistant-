"""nms.py — Bounding box normalization/clamping and Non-Maximum Suppression (IoU > 0.45)."""

from __future__ import annotations

from cv_node.contracts import Detection


def clamp_bbox_xywh(bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float] | None:
    """Validate and clamp normalized [x, y, w, h] into [0.0, 1.0].

    Returns ``None`` if the box has non-positive area after clamping.
    """
    x, y, w, h = (float(v) for v in bbox)
    x1 = max(0.0, min(1.0, x))
    y1 = max(0.0, min(1.0, y))
    x2 = max(0.0, min(1.0, x + w))
    y2 = max(0.0, min(1.0, y + h))
    cw = x2 - x1
    ch = y2 - y1
    if cw <= 0.0 or ch <= 0.0:
        return None
    return (round(x1, 6), round(y1, 6), round(cw, 6), round(ch, 6))


def compute_iou_xywh(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    """Compute Intersection-over-Union for two [x, y, w, h] boxes."""
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh

    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)

    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0.0 else 0.0


def apply_nms(detections: list[Detection], iou_threshold: float = 0.45) -> list[Detection]:
    """Clamp all bboxes to [0, 1] and suppress overlapping boxes with IoU > iou_threshold."""
    valid: list[Detection] = []
    for det in detections:
        clamped = clamp_bbox_xywh(det.bbox)
        if clamped is None:
            continue
        conf = max(0.0, min(1.0, float(det.confidence)))
        valid.append(
            Detection(
                label=det.label,
                confidence=conf,
                bbox=clamped,
                class_id=det.class_id,
                outcome_hint=det.outcome_hint,
                metadata=det.metadata,
            )
        )

    ordered = sorted(valid, key=lambda d: d.confidence, reverse=True)
    kept: list[Detection] = []
    for candidate in ordered:
        if any(compute_iou_xywh(candidate.bbox, k.bbox) > iou_threshold for k in kept):
            continue
        kept.append(candidate)
    return kept
