# app/services/detectors.py
from __future__ import annotations
import threading
from typing import List, Dict, Any, Optional, Iterable
import numpy as np
from app.core.logging import get_logger
from app.config import settings

_LOG = get_logger("detectors")

def _extract(result):
    try:
        boxes = result.boxes
        conf = boxes.conf.detach().cpu().numpy()
        xyxy = boxes.xyxy.detach().cpu().numpy()
        cls = getattr(boxes, "cls", None)
        classes = cls.detach().cpu().numpy() if cls is not None else None
        return xyxy, conf, classes
    except Exception:
        return np.empty((0, 4)), np.empty((0,)), None

# Ultralytics models keep state between calls and are not thread-safe.
INFERENCE_LOCK = threading.Lock()

def _predict(model, frame):
    if model is None:
        return None
    try:
        with INFERENCE_LOCK:
            return model.predict(frame, stream=False, verbose=False)
    except Exception:
        return None

def predict_batch(model, frames: List[np.ndarray]) -> List[Any]:
    """One result per frame, None where inference failed. Frames share one size."""
    if model is None or not frames:
        return [None] * len(frames)
    if len(frames) > 1:
        res = _predict(model, frames)
        if res is not None and len(res) == len(frames):
            return list(res)
        _LOG.warning("Batch of %d frames failed; retrying one at a time", len(frames))
    out = []
    for frame in frames:
        res = _predict(model, frame)
        out.append(res[0] if res else None)
    return out

def _single(model, frame):
    res = _predict(model, frame)
    return res[0] if isinstance(res, (list, tuple)) and res else res

def parse_faces(r, max_faces: Optional[int] = None) -> List[Dict[str, Any]]:
    if r is None:
        _LOG.error("face inference failed")
        return []
    xyxy, conf, _ = _extract(r)
    if xyxy.size == 0:
        return []
    k = max_faces or settings.MAX_FACES
    order = np.argsort(-conf)[:k]
    return [{"bbox": [int(v) for v in xyxy[i][:4]], "conf": float(conf[i])} for i in order]

def parse_persons(r, max_people: int = 10) -> List[Dict[str, Any]]:
    if r is None:
        _LOG.error("person inference failed")
        return []
    xyxy, conf, classes = _extract(r)
    if xyxy.size == 0 or classes is None:
        return []
    # COCO "person" id is 0 on common YOLO weights
    mask = (classes == 0)
    xyxy, conf = xyxy[mask], conf[mask]
    order = np.argsort(-conf)[:max_people]
    return [{"bbox": [int(v) for v in xyxy[i][:4]], "conf": float(conf[i])} for i in order]

def parse_objects(r, class_ids: Iterable[int], topk: int = 20) -> List[Dict[str, Any]]:
    if r is None:
        _LOG.error("object inference failed")
        return []
    xyxy, conf, classes = _extract(r)
    if xyxy.size == 0 or classes is None:
        return []
    mask = np.isin(classes, list(class_ids))
    xyxy, conf, classes = xyxy[mask], conf[mask], classes[mask]
    order = np.argsort(-conf)[:topk]
    return [
        {"bbox": [int(v) for v in xyxy[i][:4]], "conf": float(conf[i]), "class_id": int(classes[i])}
        for i in order
    ]

def detect_faces(model, frame, max_faces: Optional[int] = None) -> List[Dict[str, Any]]:
    return parse_faces(_single(model, frame), max_faces)

def detect_persons(model, frame, max_people: int = 10) -> List[Dict[str, Any]]:
    return parse_persons(_single(model, frame), max_people)

def detect_objects(model, frame, class_ids: Iterable[int], topk: int = 20) -> List[Dict[str, Any]]:
    return parse_objects(_single(model, frame), class_ids, topk)
