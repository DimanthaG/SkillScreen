"""The code-running route must stay off unless it is switched on by name."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.code_execution_service import CodeExecutionService, local_execution_enabled


@pytest.mark.parametrize("value", [None, "", "false", "1", "yes"])
def test_refuses_without_running_anything(monkeypatch, tmp_path, value):
    monkeypatch.delenv("ENABLE_LOCAL_CODE_EXECUTION", raising=False)
    if value is not None:
        monkeypatch.setenv("ENABLE_LOCAL_CODE_EXECUTION", value)
    marker = tmp_path / "ran"

    result = asyncio.run(
        CodeExecutionService().execute_code(f"open({str(marker)!r}, 'w').close()", "python")
    )

    assert not local_execution_enabled()
    assert result["success"] is False
    assert not marker.exists()


def test_enabled_only_by_true(monkeypatch):
    monkeypatch.setenv("ENABLE_LOCAL_CODE_EXECUTION", "TRUE")
    assert local_execution_enabled()
