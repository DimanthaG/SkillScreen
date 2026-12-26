from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
import os
import threading


def _env_int(name, default):
    value = os.getenv(name)
    return int(value) if value else default


class DBFactory:
    _engine = None
    _SessionFactory = None
    _lock = threading.Lock()

    @classmethod
    def init(cls):
        with cls._lock:
            cls._init_locked()

    @classmethod
    def _init_locked(cls):
        db_url = os.getenv("DATABASE_URL")
        if not db_url:
            raise ValueError("DATABASE_URL is not set")
        try:
            url = make_url(db_url)
            options = {
                "echo": os.getenv("SQL_ECHO", "").lower() in ("1", "true", "yes", "on"),
                # Azure drops idle connections ("SSL SYSCALL error: EOF detected").
                "pool_pre_ping": True,
                "pool_recycle": _env_int("DB_POOL_RECYCLE", 300),
            }
            # In-memory SQLite uses a pool that rejects the sizing arguments.
            in_memory = url.get_backend_name() == "sqlite" and url.database in (None, "", ":memory:")
            if not in_memory:
                # Per process. The server's connection limit is shared by every service.
                options["pool_size"] = _env_int("DB_POOL_SIZE", 3)
                options["max_overflow"] = _env_int("DB_MAX_OVERFLOW", 2)
            engine = create_engine(url, **options)
        except Exception as e:
            # The original message can contain the URL, password included.
            raise RuntimeError(f"Failed to configure database engine: {type(e).__name__}") from None

        previous = cls._engine
        cls._engine = engine
        cls._SessionFactory = sessionmaker(bind=engine)
        if previous is not None:
            previous.dispose()
        print(f"Database engine configured: host={url.host} database={url.database}")

    @classmethod
    def get_session(cls):
        if cls._SessionFactory is None:
            with cls._lock:
                if cls._SessionFactory is None:
                    cls._init_locked()
        return cls._SessionFactory()

class UnitOfWork:
    def __init__(self):
        self.session = DBFactory.get_session()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type:
                self.session.rollback()
            else:
                self.session.commit()
        finally:
            self.session.close()
