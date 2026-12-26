"""HTTP-level upload, merge and serving behaviour, on both storage backends."""
import hashlib
import io
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.controllers import upload_controller
from app.services.storage_service import StorageService

CHUNKS = [os.urandom(3000 + 11 * i) for i in range(12)]


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Upload:
    def __init__(self, app, database):
        self.app = app
        self.interview_id = database.new_interview()
        self.session_id = str(uuid.uuid4())
        self.database = database

    def chunk(self, index, total=None, data=None):
        form = {"file": (io.BytesIO(CHUNKS[index] if data is None else data), "c.webm"),
                "interview_id": self.interview_id, "session_id": self.session_id,
                "chunk_index": str(index)}
        if total:
            form["total_chunks"] = str(total)
        r = self.app.test_client().post("/upload_chunk", data=form, content_type="multipart/form-data")
        return r.status_code, r.get_json()

    def post(self, path, **extra):
        body = {"interview_id": self.interview_id, "session_id": self.session_id, **extra}
        r = self.app.test_client().post(path, json=body)
        return r.status_code, r.get_json()

    def finalize(self, **extra):
        return self.post("/finalize_upload", **extra)

    def rows(self):
        return self.database.rows(self.interview_id)

    def video(self, record):
        name = record["storage_uri"].split("?")[0].replace("\\", "/").rsplit("/", 1)[1]
        return f"/video/{self.interview_id}/{name}"


@pytest.fixture
def upload(app, database):
    return Upload(app, database)


def assert_merged(upload, expected):
    [record] = upload.rows()
    assert record["status"] == "completed"
    assert (record["file_size"], record["checksum"]) == (len(expected), sha(expected))
    response = upload.app.test_client().get(upload.video(record))
    assert response.data == expected
    assert record["blob_name"].endswith("_merged.mp4")


def test_sequential_upload_with_total_finalizes_on_last_chunk(upload):
    for i in range(4):
        assert upload.chunk(i, total=5)[1]["status"] == "chunk saved"
    code, body = upload.chunk(4, total=5)
    assert (code, body["status"]) == (200, "completed")
    assert body["checksum"] == sha(b"".join(CHUNKS[:5]))
    assert_merged(upload, b"".join(CHUNKS[:5]))

    code, done = upload.finalize()
    assert (code, done["status"], done["checksum"]) == (200, "done", body["checksum"])
    assert done["file"].endswith("_merged.mp4")


def test_retried_chunk_is_recorded_once(upload):
    for i in (0, 1, 1, 0, 1):
        assert upload.chunk(i)[0] == 200
    [record] = upload.rows()
    assert sorted(record["received_indices"]) == [0, 1]
    assert record["status"] == "uploading"


def test_finalize_takes_total_and_reports_missing(upload):
    for i in (0, 1, 3):
        upload.chunk(i)
    assert upload.finalize(total_chunks=6) == (409, {"error": "Missing chunks", "missing": [2, 4, 5]})
    for i in (2, 4, 5):
        upload.chunk(i)
    code, body = upload.finalize(total_chunks=6)
    assert (code, body["status"]) == (200, "completed")
    assert_merged(upload, b"".join(CHUNKS[:6]))


def test_finalize_rejects_bad_total_and_empty_recording(upload):
    assert upload.finalize(total_chunks="x")[0] == 400
    upload.post("/reset_chunks")
    assert upload.finalize() == (409, {"error": "Missing chunks", "missing": [0]})


def test_concurrent_requests_merge_once(upload, monkeypatch):
    merges = []
    real = StorageService.merge_chunks

    def slow_merge(*args, **kwargs):
        merges.append(1)
        time.sleep(0.4)
        return real(*args, **kwargs)

    monkeypatch.setattr(StorageService, "merge_chunks", staticmethod(slow_merge))

    # The first chunks race to create the record; no total yet.
    with ThreadPoolExecutor(3) as pool:
        assert all(r[0] == 200 for r in pool.map(upload.chunk, range(3)))
    assert len(upload.rows()) == 1

    upload.chunk(3)
    # The last chunk is sent twice while two finalize calls race it.
    with ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(upload.chunk, 4, 5), pool.submit(upload.chunk, 4, 5),
                   pool.submit(upload.finalize, total_chunks=5), pool.submit(upload.finalize, total_chunks=5)]
        results = [f.result() for f in futures]

    assert len(merges) == 1
    # A finalize that arrives before the last chunk gets the usual 409.
    assert all(code in (200, 409) for code, _ in results), results
    assert_merged(upload, b"".join(CHUNKS[:5]))


def test_failed_merge_can_be_retried(upload, monkeypatch):
    real = StorageService.merge_chunks

    def boom(*args, **kwargs):
        raise RuntimeError("storage down")

    monkeypatch.setattr(StorageService, "merge_chunks", staticmethod(boom))
    upload.chunk(0, total=2)
    assert upload.chunk(1, total=2)[0] == 500
    assert upload.finalize()[0] == 500
    assert upload.rows()[0]["status"] == "uploading"

    monkeypatch.setattr(StorageService, "merge_chunks", staticmethod(real))
    assert upload.finalize()[1]["status"] == "completed"
    assert_merged(upload, CHUNKS[0] + CHUNKS[1])


def test_busy_upload_answers_without_error(upload, monkeypatch):
    monkeypatch.setattr(upload_controller, "LOCK_WAIT_SECONDS", 0.1)
    upload.chunk(0)
    with upload.app.app_context():
        with upload_controller._locked_upload(upload.interview_id, upload.session_id):
            assert upload.finalize()[0] == 202
            assert upload.chunk(1)[0] == 503  # not recorded, so the client must retry


def test_retry_after_completion_does_not_start_a_new_record(upload):
    upload.chunk(0, total=2)
    upload.chunk(1, total=2)
    code, body = upload.chunk(1, total=2)
    assert (code, body["status"]) == (200, "completed")
    assert len(upload.rows()) == 1
    # Different bytes are a new recording in the same session, not a retry.
    assert upload.chunk(0, data=b"new take")[1]["status"] == "chunk saved"
    assert [r["status"] for r in upload.rows()] == ["completed", "uploading"]


def test_sessions_of_one_interview_do_not_overwrite_each_other(app, database):
    first = Upload(app, database)
    second = Upload(app, database)
    second.interview_id = first.interview_id
    first.chunk(0, data=b"first-0 ")
    second.chunk(0, data=b"second-0 ")
    first.chunk(1, total=2, data=b"first-1")
    second.chunk(1, total=2, data=b"second-1")
    checksums = [r["checksum"] for r in first.rows()]
    assert checksums == [sha(b"first-0 first-1"), sha(b"second-0 second-1")]


def test_chunks_saved_before_session_folders_still_merge(upload):
    for i in range(2):
        upload.chunk(i)
    with upload.app.app_context():  # move them to where the previous code put them
        StorageService.reset_chunks(upload.interview_id, upload.session_id)
        for i in range(2):
            StorageService.save_chunk(upload.interview_id, "x.webm", i, CHUNKS[i])
    assert upload.finalize()[1]["checksum"] == sha(CHUNKS[0] + CHUNKS[1])


def test_video_range_requests(upload):
    upload.chunk(0, total=2)
    upload.chunk(1, total=2)
    data = CHUNKS[0] + CHUNKS[1]
    url = upload.video(upload.rows()[0])
    client = upload.app.test_client()

    full = client.get(url)
    assert (full.status_code, full.mimetype, full.headers["Content-Length"]) == (200, "video/mp4", str(len(data)))
    assert full.headers["Content-Disposition"].startswith("inline")
    assert full.data == data

    for header, expected, content_range in [
        ("bytes=10-4999", data[10:5000], f"bytes 10-4999/{len(data)}"),
        ("bytes=100-", data[100:], f"bytes 100-{len(data) - 1}/{len(data)}"),
        ("bytes=-7", data[-7:], f"bytes {len(data) - 7}-{len(data) - 1}/{len(data)}"),
    ]:
        partial = client.get(url, headers={"Range": header})
        assert (partial.status_code, partial.headers["Content-Range"]) == (206, content_range)
        assert partial.data == expected

    assert client.get(url, headers={"Range": "bytes=999999-"}).status_code == 416
    assert client.get(url, headers={"If-None-Match": full.headers["ETag"]}).status_code == 304
    stale = client.get(url, headers={"Range": "bytes=0-3", "If-Range": '"old"'})
    assert (stale.status_code, stale.data) == (200, data)
    assert client.head(url).headers["Content-Length"] == str(len(data))
    assert client.get(f"/video/{upload.interview_id}/nope.mp4").status_code == 404
    assert client.get(url.replace("/video/", "/file/")).data == data
