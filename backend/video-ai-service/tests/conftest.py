import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="video-ai-tests-")
os.environ.update(UPLOAD_FOLDER=f"{_tmp}/uploads", PROCESSED_FOLDER=f"{_tmp}/processed")
