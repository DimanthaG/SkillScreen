"""Polling and interview flows against a repository that enforces the real signatures"""
import asyncio
from unittest.mock import MagicMock, create_autospec

import pytest

from repositories.audio_repository import AudioRepository
from services import interview_audio_processing_service, polling_service

MEDIA_FILE = {"id": "m1", "interview_id": "i1", "session_id": "s1", "file_type": "audio",
              "storage_uri": "http://example.invalid/a.wav", "metadata": None}
CHANGES = [{"timestamp": 12.5, "from_speaker": "SPEAKER_00", "to_speaker": "SPEAKER_01"}]
ANALYSIS = {"status": "success", "transcript": "hi",
            "cheating_detection": {"cheating_detected": True, "speaker_changes": CHANGES}}


@pytest.fixture
def repo(monkeypatch):
    repo = create_autospec(AudioRepository, instance=True)
    repo.get_pending_media_files_for_polling.return_value = [dict(MEDIA_FILE)]
    repo.get_media_file_by_id.return_value = dict(MEDIA_FILE)
    for module in (polling_service, interview_audio_processing_service):
        monkeypatch.setattr(module, "AudioRepository", lambda uow: repo)
    monkeypatch.setattr(polling_service, "UnitOfWork", MagicMock)
    return repo


def fake_processor(monkeypatch, result):
    processor = MagicMock()
    processor.return_value.process.return_value = result
    monkeypatch.setattr(polling_service, "AudioProcessingService", processor)


def test_polling_processes_pending_files(repo, monkeypatch):
    fake_processor(monkeypatch, ANALYSIS)

    processed = asyncio.run(polling_service.PollingService(batch_size=5).process_pending_files())

    assert processed == 1
    repo.get_pending_media_files_for_polling.assert_called_once_with(limit=5)
    repo.mark_processing_completed.assert_called_once_with("m1")
    repo.mark_processing_failed.assert_not_called()
    assert "SPEAKER_00→SPEAKER_01" in repo.save_evidence_clip.call_args[0][0]["label"]


@pytest.mark.parametrize("metadata,expected", [(None, 1), ({"retry_count": 2}, 3)])
def test_polling_failure_is_marked_and_counted(repo, monkeypatch, metadata, expected):
    repo.get_media_file_by_id.return_value = {**MEDIA_FILE, "metadata": metadata}
    fake_processor(monkeypatch, {"status": "failed", "error": "no audio"})

    asyncio.run(polling_service.PollingService().process_pending_files())

    media_file_id, message, retry_count = repo.mark_processing_failed.call_args[0]
    assert media_file_id == "m1" and "no audio" in message and retry_count == expected
    repo.mark_processing_completed.assert_not_called()


def test_interview_evidence_clips_surround_the_speaker_change(repo):
    service = interview_audio_processing_service.InterviewAudioProcessingService()

    service._save_results(repo, ANALYSIS, "i1", "s1", "m1")

    clip = repo.save_evidence_clip.call_args[0][0]
    assert (clip["start_ms"], clip["end_ms"]) == (10500, 15500)


def test_increment_retry_count_with_null_metadata():
    repo = AudioRepository(MagicMock())
    repo.get_media_file_by_id = lambda media_file_id: dict(MEDIA_FILE)
    repo.update_media_file_status = MagicMock()

    assert repo.increment_retry_count("m1") == 1
