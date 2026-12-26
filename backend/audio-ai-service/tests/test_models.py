"""Model loading, sharing and the transcription output shape"""
import gc
import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from config import settings
from services import diarization_service, streaming_transcriber, transcription_service


class FakeWhisper:
    loads = []
    calls = []

    def __init__(self, size, **kwargs):
        time.sleep(0.02)  # widen the window for a double load
        FakeWhisper.loads.append((size, kwargs))

    def transcribe(self, audio, **options):
        FakeWhisper.calls.append(options)

        def segment(start, text, words):
            return SimpleNamespace(
                seek=0, start=np.float64(start), end=np.float64(start + 1), text=text,
                tokens=[1, 2], temperature=0.0, avg_logprob=np.float32(-0.2),
                compression_ratio=1.1, no_speech_prob=0.01,
                words=[SimpleNamespace(word=w, start=np.float64(start), end=np.float64(start + 0.5),
                                       probability=np.float32(0.9)) for w in words])

        segments = (s for s in [segment(0, " Um, hello", [" Um,", " hello"]),
                                segment(1, " there.", [" there."])])
        return segments, SimpleNamespace(language="en")


@pytest.fixture(autouse=True)
def fake_whisper(monkeypatch):
    FakeWhisper.loads, FakeWhisper.calls = [], []
    monkeypatch.setattr(transcription_service, "WhisperModel", FakeWhisper, raising=False)
    monkeypatch.setattr(streaming_transcriber, "WhisperModel", FakeWhisper)


def run_threads(target, count=8):
    threads = [threading.Thread(target=target) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def test_transcription_output_shape():
    result = transcription_service.TranscriptionService().transcribe("a.wav")

    assert set(result) == {"text", "language", "segments", "words"}
    assert result["text"] == "Um, hello there."
    assert result["language"] == "en"
    assert [s["id"] for s in result["segments"]] == [0, 1]
    assert result["words"][0] == {"word": "Um,", "start": 0.0, "end": 0.5,
                                  "probability": pytest.approx(0.9)}
    assert len(result["words"]) == 3
    json.dumps(result)  # no numpy scalars


def test_transcription_decode_settings():
    transcription_service.TranscriptionService().transcribe("a.wav")

    options = FakeWhisper.calls[0]
    assert options["beam_size"] == 1 and options["best_of"] == 1
    assert options["vad_filter"] is False
    assert options["word_timestamps"] is True and options["language"] == "en"


@pytest.mark.parametrize("device,expected,compute,index", [
    ("cpu", "cpu", "int8", 0), ("cuda", "cuda", "float16", 0), ("cuda:1", "cuda", "float16", 1)])
def test_compute_type_follows_device(monkeypatch, device, expected, compute, index):
    monkeypatch.setattr(settings, "WHISPER_DEVICE", device)
    monkeypatch.setattr(settings, "WHISPER_CPU_THREADS", 3)

    transcription_service.TranscriptionService().load_model()

    kwargs = FakeWhisper.loads[0][1]
    assert (kwargs["device"], kwargs["compute_type"], kwargs["device_index"]) == (expected, compute, index)
    assert kwargs["cpu_threads"] == 3


def test_whisper_loaded_once_across_instances_and_threads():
    run_threads(lambda: transcription_service.TranscriptionService().load_model())

    assert len(FakeWhisper.loads) == 1


def test_failed_load_is_retried(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("no weights")

    monkeypatch.setattr(transcription_service, "WhisperModel", broken)
    with pytest.raises(RuntimeError):
        transcription_service.TranscriptionService().load_model()
    monkeypatch.setattr(transcription_service, "WhisperModel", FakeWhisper)
    transcription_service.TranscriptionService().load_model()

    assert len(FakeWhisper.loads) == 1


def test_streaming_sessions_share_a_model():
    first = streaming_transcriber.StreamingTranscriber("base")
    second = streaming_transcriber.StreamingTranscriber("base")

    assert first.model is second.model
    assert len(FakeWhisper.loads) == 1
    assert first.audio_buffer is not second.audio_buffer


def test_client_chosen_streaming_model_is_freed_after_use():
    first = streaming_transcriber.StreamingTranscriber("medium")
    second = streaming_transcriber.StreamingTranscriber("medium")
    assert first.model is second.model

    del first, second
    gc.collect()
    streaming_transcriber.StreamingTranscriber("medium")

    assert len(FakeWhisper.loads) == 2


def test_diarization_pipeline_loaded_once_and_used_one_at_a_time(monkeypatch):
    loads, active, peak = [], [0], [0]

    class FakePipeline:
        @classmethod
        def from_pretrained(cls, *args, **kwargs):
            time.sleep(0.02)
            loads.append(1)
            return cls()

        def to(self, device):
            pass

        def __call__(self, path):
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            time.sleep(0.01)
            active[0] -= 1
            return SimpleNamespace(itertracks=lambda yield_label: [])

    monkeypatch.setattr(diarization_service, "Pipeline", FakePipeline)

    run_threads(lambda: diarization_service.DiarizationService().diarize("a.wav"))

    assert len(loads) == 1
    assert peak[0] == 1
