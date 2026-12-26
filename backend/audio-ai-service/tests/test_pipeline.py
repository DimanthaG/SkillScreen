"""Event loop, audio loading, pitch analysis and temp files"""
import asyncio
import glob
import os
import threading
import time
from unittest.mock import MagicMock

import librosa
import numpy as np
import pytest
import soundfile

from config import settings
from controllers import audio_controller, streaming_controller, test_controller
from schemas.audio_schemas import AudioProcessRequest
from services.audio_extractor import AudioExtractor
from services.audio_processing_service import AudioProcessingService
from services.media_downloader import MediaDownloader
from services.vocal_analytics_service import VocalAnalyticsService

REQUEST = AudioProcessRequest(media_url="http://example.invalid/a.wav")


def temp_files():
    return set(glob.glob(os.path.join(settings.TEMP_AUDIO_DIR, "*")))


@pytest.fixture
def wav(tmp_path):
    path = tmp_path / "speech.wav"
    t = np.arange(16000 * 3) / 16000
    soundfile.write(path, 0.4 * np.sin(2 * np.pi * 180 * t), 16000)
    return str(path)


def old_pitch_values(audio, sr):
    pitches, magnitudes = librosa.piptrack(y=audio, sr=sr)
    values = []
    for t in range(pitches.shape[1]):
        pitch = pitches[magnitudes[:, t].argmax(), t]
        if 80 <= pitch <= 400:
            values.append(pitch)
    return np.array(values)


def test_vectorized_pitch_matches_per_frame_loop():
    rng = np.random.default_rng(1)
    sr = 16000
    t = np.arange(sr * 10) / sr
    frequency = 60 + 40 * t  # sweeps across both ends of the voice range
    audio = (np.sin(2 * np.pi * np.cumsum(frequency) / sr) + 0.3 * rng.standard_normal(len(t))).astype(np.float32)
    audio[sr * 4:sr * 5] = 0

    expected = old_pitch_values(audio, sr)
    result = VocalAnalyticsService()._analyze_pitch(audio, sr)

    assert result == {
        "mean_hz": round(float(np.mean(expected)), 1),
        "std_hz": round(float(np.std(expected)), 1),
        "min_hz": round(float(np.min(expected)), 1),
        "max_hz": round(float(np.max(expected)), 1),
        "range_hz": round(float(np.max(expected)) - float(np.min(expected)), 1),
    }


def test_pitch_of_silence_is_zero():
    result = VocalAnalyticsService()._analyze_pitch(np.zeros(16000, dtype=np.float32), 16000)

    assert set(result.values()) == {0}


@pytest.fixture
def processor(monkeypatch):
    """Real filler detection and analytics; models and ffmpeg faked"""
    service = AudioProcessingService()
    words = [{"word": "um", "start": 0.0, "end": 0.5, "probability": 0.9},
             {"word": "yes", "start": 1.0, "end": 1.5, "probability": 0.9}]
    service.transcriber.transcribe = lambda path: {"text": "um yes", "language": "en", "words": words}
    service.extractor.get_audio_duration = lambda path: 3.0
    monkeypatch.setattr(settings, "ENABLE_DIARIZATION", False)
    return service


def test_process_decodes_audio_once(processor, wav, monkeypatch):
    real_load, loads = librosa.load, []
    monkeypatch.setattr(librosa, "load", lambda *a, **k: loads.append(1) or real_load(*a, **k))

    result = processor.process(wav, include_analytics=True)

    assert result["analytics_run"] is True
    assert len(loads) == 1
    assert "error" not in result["vocal_analytics"]


def test_unreadable_audio_keeps_previous_error_behaviour(processor, wav, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("bad audio")

    monkeypatch.setattr(librosa, "load", fail)

    result = processor.process(wav, include_analytics=True)

    assert result["status"] == "success"
    assert result["filler_analysis"]["acoustic_count"] == 0
    assert result["analytics_run"] is False


def test_local_file_is_not_copied_again(processor, wav, monkeypatch):
    monkeypatch.setattr(processor.downloader, "download", MagicMock(side_effect=AssertionError))

    result = processor.process(wav, is_local_file=True)

    assert result["status"] == "success"
    assert result["media_type"] == "audio"
    assert os.path.exists(wav)  # the caller owns the file


@pytest.mark.parametrize("name", ["a.wav", "a.mp4", "a.webm", "a.wma", "noext"])
def test_local_media_type_matches_download(tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"x")
    downloader = MediaDownloader()

    _, copied_type, _ = downloader.download(str(path))
    downloader.cleanup()

    assert downloader.local_media_type(str(path)) == copied_type


async def ticks_while(coroutine):
    """Run coroutine, counting how often the event loop gets to run meanwhile"""
    task = asyncio.ensure_future(coroutine)
    ticks = 0
    while not task.done():
        await asyncio.sleep(0.01)
        ticks += 1
    return await task, ticks


def slow_process(self, media_url, **kwargs):
    time.sleep(0.3)
    return {"status": "success", "message": "ok", "media_url": media_url,
            "processing_time_seconds": 0.3}


@pytest.mark.parametrize("endpoint", [audio_controller.process_interview, test_controller.process_audio])
def test_processing_does_not_block_event_loop(monkeypatch, endpoint):
    monkeypatch.setattr(AudioProcessingService, "process", slow_process)

    _, ticks = asyncio.run(ticks_while(endpoint(REQUEST)))

    assert ticks >= 10


def test_concurrent_jobs_are_bounded(monkeypatch):
    lock, active, peak = threading.Lock(), [0], [0]

    def process(self, media_url, **kwargs):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return {"status": "success"}

    monkeypatch.setattr(AudioProcessingService, "process", process)

    async def burst():
        await asyncio.gather(*[audio_controller.process_interview(REQUEST) for _ in range(6)])

    asyncio.run(burst())

    assert peak[0] == settings.AUDIO_MAX_CONCURRENT_JOBS


def test_timeout_still_applies_off_the_main_thread(monkeypatch):
    monkeypatch.setattr(AudioProcessingService, "process", slow_process)
    monkeypatch.setattr(settings, "PROCESSING_TIMEOUT_SECONDS", 0.05)

    result = asyncio.run(audio_controller.process_interview(REQUEST))

    assert result["status"] == "failed"
    assert result["message"] == "Processing failed at timeout step"


@pytest.mark.parametrize("endpoint", [audio_controller.transcribe_media, test_controller.test_filler_detection])
def test_download_crash_does_not_leave_media_type_unbound(monkeypatch, endpoint):
    def crash(self, *args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(MediaDownloader, "download", crash)

    result = asyncio.run(endpoint(REQUEST))

    assert result["status"] == "failed"


def test_partial_extraction_output_is_removed(tmp_path, monkeypatch):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")

    def fail_after_writing(stream, **kwargs):
        with open(stream, "wb") as out:
            out.write(b"partial")
        raise RuntimeError("ffmpeg died")

    monkeypatch.setattr("ffmpeg.input", lambda path: path)
    monkeypatch.setattr("ffmpeg.output", lambda stream, out, **kwargs: out)
    monkeypatch.setattr("ffmpeg.run", fail_after_writing)
    extractor = AudioExtractor()
    before = temp_files()

    _, error = extractor.extract(str(video))
    extractor.cleanup()

    assert error and temp_files() == before


def test_azure_blob_is_streamed_to_disk(tmp_path, monkeypatch):
    stream = MagicMock(spec=["readinto"])  # readall() would raise
    stream.readinto.side_effect = lambda f: f.write(b"data")
    client = MagicMock()
    client.download_blob.return_value = stream
    monkeypatch.setattr("services.media_downloader.BlobClient.from_blob_url", lambda url: client)
    target = tmp_path / "blob"

    ok = MediaDownloader()._download_from_azure_blob("https://x.invalid/a", str(target), "[t]")

    assert ok and target.read_bytes() == b"data"


def test_streaming_model_loads_off_the_event_loop(monkeypatch):
    threads = []

    class FakeTranscriber:
        def __init__(self, model_size):
            threads.append(threading.current_thread())

    class FakeSocket:
        send_json = MagicMock(side_effect=lambda message: asyncio.sleep(0))

    monkeypatch.setattr(streaming_controller, "StreamingTranscriber", FakeTranscriber)

    asyncio.run(streaming_controller._handle_start_message(FakeSocket(), {"session_id": "s"}))
    streaming_controller.active_sessions.clear()

    assert threads[0] is not threading.main_thread()
