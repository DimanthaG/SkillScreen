import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import DBFactory  # noqa: E402

POOL_VARS = ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_RECYCLE", "SQL_ECHO")


@pytest.fixture(autouse=True)
def fresh_factory(monkeypatch):
    for name in POOL_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(DBFactory, "_engine", None)
    monkeypatch.setattr(DBFactory, "_SessionFactory", None)
    yield
    if DBFactory._engine is not None:
        DBFactory._engine.dispose()
