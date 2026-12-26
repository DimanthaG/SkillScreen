"""Test setup: heavy ML packages are replaced by fakes, storage settings by dummies"""
import os
import sys
import tempfile
import types

import pytest

SERVICE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [SERVICE_DIR, os.path.join(SERVICE_DIR, "..", "common-service")]

_tmp = tempfile.mkdtemp(prefix="audio-ai-tests-")
os.environ.update(
    TEMP_AUDIO_DIR=os.path.join(_tmp, "audio"),
    MODEL_CACHE_DIR=os.path.join(_tmp, "models"),
    HUGGINGFACE_TOKEN="test-token",
    AZURE_STORAGE_ACCOUNT_NAME="test",
    AZURE_STORAGE_CONTAINER_NAME="test",
    AZURE_STORAGE_SAS_TOKEN="test",
)


def _fake_module(name, **attributes):
    module = types.ModuleType(name)
    module.__dict__.update(attributes)
    sys.modules[name] = module


# torch and pyannote are never needed for real in these tests
_fake_module("torch", device=lambda name: name)
_fake_module("pyannote")
_fake_module("pyannote.audio", Pipeline=type("Pipeline", (), {}))
_fake_module("faster_whisper", WhisperModel=type("WhisperModel", (), {}))


@pytest.fixture(autouse=True)
def fresh_model_cache():
    try:
        from services import model_registry
    except ImportError:
        yield
        return
    model_registry.clear()
    yield
    model_registry.clear()
