"""Video analysis with stand-in models: no weights, network or GPU needed."""
import asyncio
import importlib
import io
import json
import threading
import time
from types import SimpleNamespace

import cv2
import httpx
import numpy as np
import pytest
import torch

from app.config import settings
from app.helpers.state_metrics import TrackingState
from app.services import analysis_service
from app.services.video_analyzer import VideoAnalyzer

FPS = 30


class FakeModel:
    """Finds one box whose left edge is the frame's blue value, so results reveal their frame."""

    def __init__(self, kind="boxes", fail_batches=False):
        self.kind, self.fail_batches = kind, fail_batches
        self.batches, self.active, self.overlapped = [], 0, False

    def predict(self, source, **_):
        self.active += 1
        self.overlapped |= self.active > 1
        time.sleep(0.002)
        try:
            frames = source if isinstance(source, list) else [source]
            if self.fail_batches and len(frames) > 1:
                raise RuntimeError("out of memory")
            self.batches.append(len(frames))
            return [self._result(frame) for frame in frames]
        finally:
            self.active -= 1

    def _result(self, frame):
        x = float(frame[0, 0, 0])
        boxes = SimpleNamespace(
            conf=torch.tensor([0.9]), cls=torch.tensor([0.0]), xyxy=torch.tensor([[x, 20.0, x + 40, 80.0]])
        )
        if self.kind == "empty":
            boxes = SimpleNamespace(conf=torch.zeros(0), cls=torch.zeros(0), xyxy=torch.zeros((0, 4)))
        return SimpleNamespace(boxes=None if self.kind == "obb" else boxes, keypoints=None)


@pytest.fixture
def video(tmp_path):
    """90 frames at 30 fps; each frame's grey level is twice its index (lossless codec)."""
    path = str(tmp_path / "clip.avi")
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"FFV1"), FPS, (320, 240))
    assert writer.isOpened()
    for i in range(90):
        writer.write(np.full((240, 320, 3), 2 * i, np.uint8))
    writer.release()
    return path


def analyze(video, monkeypatch, draw=False, batch=8, **models):
    monkeypatch.setattr(settings, "DRAW_ANNOTATIONS", draw)
    monkeypatch.setattr(settings, "INFERENCE_BATCH", batch)
    monkeypatch.setattr(settings, "EMOTION_ENABLED", False)
    models = {"face_model": FakeModel(), "person_model": FakeModel(), **models}
    analyzer = VideoAnalyzer(state=TrackingState(), **models)
    result = analyzer.analyze(video, user_id="u")
    with open(result["report_path"]) as f:
        return result, json.load(f)


@pytest.mark.parametrize("draw", [False, True])
@pytest.mark.parametrize("batch", [1, 4, 8, 100])
def test_each_result_stays_with_its_own_frame(video, monkeypatch, draw, batch):
    result, report = analyze(video, monkeypatch, draw=draw, batch=batch)

    stride = FPS // int(settings.TARGET_FPS)
    assert [round(e["t"] * FPS) for e in report["events"]] == list(range(0, 90, stride))
    for event in report["events"]:
        assert event["faces"][0]["bbox"][0] == pytest.approx(2 * round(event["t"] * FPS), abs=1)
    assert report["num_frames"] == 90
    if draw:
        cap = cv2.VideoCapture(result["video_path"])
        assert int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) == 90


def test_frames_are_grouped(video, monkeypatch):
    face = FakeModel()
    analyze(video, monkeypatch, face_model=face)
    assert face.batches == [8, 7]


def test_failed_batch_falls_back_to_single_frames(video, monkeypatch):
    _, report = analyze(video, monkeypatch, face_model=FakeModel(fail_batches=True))
    assert all(event["faces"] for event in report["events"])


def test_video_with_no_face_gets_a_report(video, monkeypatch):
    result, _ = analyze(video, monkeypatch, face_model=FakeModel("empty"))
    assert result["summary"]["time_to_first_face_sec"] is None
    assert result["summary"]["performance"]["subscores"]["Presence"] == 0


def test_rotated_box_object_model_runs_once_then_stops(video, monkeypatch):
    objects = FakeModel("obb")
    _, report = analyze(video, monkeypatch, object_model=objects)
    assert objects.batches == [8]
    assert all(event["objects"] == [] for event in report["events"])


def test_two_analyses_at_once_do_not_mix(video, monkeypatch):
    face = FakeModel()
    monkeypatch.setattr(settings, "DRAW_ANNOTATIONS", False)
    monkeypatch.setattr(settings, "EMOTION_ENABLED", False)
    for name, model in {"_face_model": face, "_person_model": FakeModel()}.items():
        monkeypatch.setattr(analysis_service, name, model)
    results = []

    def run():
        summary = analysis_service.make_analyzer().analyze(video, user_id="u")["summary"]
        results.append({k: v for k, v in summary.items() if k != "timestamp"})

    threads = [threading.Thread(target=run) for _ in range(3)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert len(results) == 3 and results[0] == results[1] == results[2]
    assert not face.overlapped


def test_health_answers_during_an_upload(monkeypatch):
    app = importlib.import_module("app.video-service").app
    monkeypatch.setattr(analysis_service, "ensure_models", lambda: None)

    class Slow:
        def analyze(self, path, **_):
            with open(path, "rb") as f:
                assert f.read() == b"video bytes"
            time.sleep(0.6)
            return {"ok": True}

    monkeypatch.setattr(analysis_service, "make_analyzer", Slow)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            upload = asyncio.create_task(client.post(
                "/analyze-video", data={"user_id": "u"}, files={"file": ("a.MP4", io.BytesIO(b"video bytes"))}
            ))
            await asyncio.sleep(0.1)
            started = time.perf_counter()
            health = await client.get("/health")
            waited = time.perf_counter() - started
            return health.status_code, waited, (await upload).json()

    status, waited, uploaded = asyncio.run(scenario())
    assert status == 200 and waited < 0.3
    assert uploaded == {"ok": True}
