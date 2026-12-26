import threading
import time
import traceback

import pytest
from sqlalchemy import text

import db
from db import DBFactory, UnitOfWork

SECRET = "test-hunter2-do-not-log"


@pytest.fixture
def sqlite_url(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'app.db'}")


def test_password_is_not_printed(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", f"postgresql://app:{SECRET}@db.example.test:5432/skills")
    DBFactory.init()
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err
    assert "db.example.test" in output.out


@pytest.mark.parametrize("url", [
    f"postgresql+nosuchdriver://app:{SECRET}@db.example.test/skills",
    f"not a url {SECRET}",
])
def test_password_is_not_in_init_errors(monkeypatch, capsys, url):
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(RuntimeError) as error:
        DBFactory.init()
    output = capsys.readouterr()
    rendered = "".join(traceback.format_exception(error.type, error.value, error.tb))
    # The traceback quotes this test's own source lines, not the secret's value
    assert SECRET not in rendered + output.out + output.err


def test_pool_defaults(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@localhost/skills")
    DBFactory.init()
    pool = DBFactory._engine.pool
    assert (pool.size(), pool._max_overflow, pool._recycle) == (3, 2, 300)
    assert pool._pre_ping is True
    assert DBFactory._engine.echo is False


def test_pool_is_configurable(monkeypatch, sqlite_url):
    monkeypatch.setenv("DB_POOL_SIZE", "7")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("DB_POOL_RECYCLE", "60")
    monkeypatch.setenv("SQL_ECHO", "true")
    DBFactory.init()
    pool = DBFactory._engine.pool
    assert (pool.size(), pool._max_overflow, pool._recycle) == (7, 0, 60)
    assert DBFactory._engine.echo is True


def test_in_memory_sqlite(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    with UnitOfWork() as uow:
        assert uow.session.execute(text("select 1")).scalar() == 1


def test_dead_pooled_connection_is_replaced(sqlite_url):
    with UnitOfWork() as uow:
        raw = uow.session.connection().connection.dbapi_connection
    raw.close()  # what a server-side disconnect leaves in the pool
    with UnitOfWork() as uow:
        assert uow.session.execute(text("select 1")).scalar() == 1


def test_concurrent_first_use_builds_one_engine(monkeypatch, sqlite_url):
    real_create_engine = db.create_engine
    built = []

    def slow_create_engine(*args, **kwargs):
        time.sleep(0.05)
        built.append(1)
        return real_create_engine(*args, **kwargs)

    monkeypatch.setattr(db, "create_engine", slow_create_engine)
    threads = [threading.Thread(target=lambda: DBFactory.get_session().close()) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(built) == 1
