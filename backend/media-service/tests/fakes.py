"""In-memory stand-ins for the Azure container client and the media repository."""
import datetime
import hashlib
import threading
import uuid

from azure.core.exceptions import ResourceNotFoundError


class _Download:
    def __init__(self, data):
        self._data = data

    def readall(self):
        return self._data

    def readinto(self, stream):
        stream.write(self._data)

    def chunks(self):
        for i in range(0, len(self._data), 1024):
            yield self._data[i:i + 1024]


class _Properties:
    def __init__(self, data):
        self.size = len(data)
        self.etag = '"%s"' % hashlib.md5(data).hexdigest()
        self.last_modified = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


class _Blob:
    def __init__(self, container, name):
        self.container, self.name = container, name
        self.url = f"http://fake/container/{name}?sig=fake"

    def _data(self):
        try:
            return self.container.blobs[self.name]
        except KeyError:
            raise ResourceNotFoundError("BlobNotFound")

    def upload_blob(self, data, **_):
        self.container.blobs[self.name] = data if isinstance(data, bytes) else data.read()

    def download_blob(self, offset=None, length=None, **_):
        data = self._data()
        if offset is not None:
            data = data[offset:offset + length]
        self.container.downloads.append((self.name, offset, length))
        return _Download(data)

    def get_blob_properties(self):
        return _Properties(self._data())

    def stage_block(self, block_id, data):
        assert data, "Azure rejects empty blocks"
        with self.container.lock:
            self.container.uploaded_blocks += 1
        self.container.blocks[(self.name, block_id)] = bytes(data)

    def stage_block_from_url(self, block_id, source_url, source_content_md5=None, **_):
        if not self.container.copy_from_url_works:
            raise RuntimeError("CannotVerifyCopySource")
        source = source_url.split("/container/")[1].split("?")[0]
        data = self.container.blobs[source]
        assert bytes(source_content_md5) == hashlib.md5(data).digest()
        self.container.blocks[(self.name, block_id)] = data

    def commit_block_list(self, block_list, **_):
        self.container.blobs[self.name] = b"".join(self.container.blocks[(self.name, b.id)] for b in block_list)
        self.container.commits += 1


class _Named:
    def __init__(self, name):
        self.name = name


class FakeContainer:
    def __init__(self):
        self.blobs, self.blocks, self.downloads = {}, {}, []
        self.copy_from_url_works = True
        self.uploaded_blocks = self.commits = 0
        self.lock = threading.Lock()

    def get_blob_client(self, name):
        return _Blob(self, name)

    def delete_blob(self, name):
        if self.blobs.pop(name, None) is None:
            raise ResourceNotFoundError("BlobNotFound")

    def delete_blobs(self, *names, **_):
        assert len(names) <= 256, "Azure batch limit"

        class Response:
            def __init__(self, status):
                self.status_code = status

        return iter([Response(202 if self.blobs.pop(n, None) is not None else 404) for n in names])

    def list_blobs(self, name_starts_with=""):
        return [_Named(n) for n in sorted(self.blobs) if n.startswith(name_starts_with)]


class FakeDatabase:
    def __init__(self):
        self.records = []
        self.locks = {}

    def new_interview(self):
        return str(uuid.uuid4())

    def rows(self, interview_id):
        return [r for r in self.records if r["interview_id"] == interview_id]

    def unit_of_work(self):
        database = self

        class UnitOfWork:
            def __init__(self):
                self.held = []
                self.session = self

            def __enter__(self):
                return self

            def __exit__(self, *_):
                for lock in self.held:
                    lock.release()

            def commit(self):
                pass

        return UnitOfWork()

    def repository(self, uow):
        return _Repository(self, uow)


class _Repository:
    def __init__(self, database, uow):
        self.db, self.uow = database, uow

    def try_lock_upload(self, key):
        lock = self.db.locks.setdefault(key, threading.Lock())
        if not lock.acquire(blocking=False):
            return False
        self.uow.held.append(lock)
        return True

    def create_recording_video(self, interview_id, session_id, expected_total=None):
        record = dict(id=str(uuid.uuid4()), interview_id=interview_id, session_id=session_id,
                      expected_total=expected_total, received_indices=[], status="uploading",
                      metadata={}, storage_uri=None, file_size=None, checksum=None, blob_name=None)
        self.db.records.append(record)
        return record["id"]

    def _latest(self, predicate):
        for record in reversed(self.db.records):
            if predicate(record):
                return dict(record, received_indices=list(record["received_indices"]))
        return None

    def get_latest_active_record(self, interview_id, session_id):
        return self._latest(lambda r: (r["interview_id"], r["session_id"], r["status"])
                            == (interview_id, session_id, "uploading"))

    def get_latest_upload(self, interview_id, session_id=None, include_unsessioned=False):
        return self._latest(lambda r: r["interview_id"] == interview_id
                            and (session_id is None or r["session_id"] == session_id))

    def get_upload_by_id(self, record_id):
        return self._latest(lambda r: r["id"] == record_id)

    def _by_id(self, record_id):
        return next(r for r in self.db.records if r["id"] == record_id)

    def mark_chunk_received_by_id(self, record_id, idx, expected_total=None, digest=None):
        record = self._by_id(record_id)
        if idx not in record["received_indices"]:
            record["received_indices"].append(idx)
        record["expected_total"] = expected_total or record["expected_total"]
        record["metadata"][f"chunk_md5_{idx}"] = digest

    def finalize_upload_by_id(self, record_id, storage_uri, file_size, checksum, blob_name, **_):
        self._by_id(record_id).update(status="completed", storage_uri=storage_uri, file_size=file_size,
                                      checksum=checksum, blob_name=blob_name)

    def abort_unfinished(self, interview_id, session_id):
        for r in self.db.records:
            if (r["interview_id"], r["session_id"]) == (interview_id, session_id) and r["status"] != "completed":
                r["status"] = "aborted"
