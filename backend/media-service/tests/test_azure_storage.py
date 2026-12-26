"""Block-blob assembly, cleanup and streaming against the in-memory container."""
import hashlib
import os
import tempfile

import pytest

from app.services import azure_storage_service
from app.services.azure_storage_service import AzureStorageService as Azure
from conftest import make_app
from fakes import FakeContainer


@pytest.fixture(autouse=True)
def context(tmp_path, monkeypatch):
    # A private temp dir: other processes also write to the shared one.
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    with make_app(True, tmp_path).app_context():
        yield


def fill(chunks, session_id="s1"):
    for i, data in enumerate(chunks):
        Azure.save_chunk("iv", "x.webm", i, data, session_id)


@pytest.mark.parametrize("copy_works", [True, False])
def test_merge_is_the_chunks_in_order_without_temp_files(container, copy_works):
    container.copy_from_url_works = copy_works
    chunks = [os.urandom(500 + i) for i in range(40)]
    chunks[7] = b""
    fill(chunks)

    merged = Azure.merge_chunks("iv", "name.webm", 40, "s1")

    expected = b"".join(chunks)
    assert container.blobs["videos/iv/name_merged.mp4"] == expected
    assert (merged.size, merged.checksum) == (len(expected), hashlib.sha256(expected).hexdigest())
    # The server uploads bytes itself only if Azure refuses to copy them.
    assert container.uploaded_blocks == (0 if copy_works else 39)
    assert os.listdir(tempfile.gettempdir()) == []
    # Chunks survive the merge until the caller has recorded the result.
    assert len(container.list_blobs("videos/iv/chunks/")) == 40
    Azure.delete_chunks(merged.sources)
    assert [b.name for b in container.list_blobs("videos/iv/")] == ["videos/iv/name_merged.mp4"]


def test_missing_chunk_commits_nothing(container):
    fill([b"a", b"b"])
    with pytest.raises(Exception, match="BlobNotFound"):
        Azure.merge_chunks("iv", "name.webm", 3, "s1")
    assert container.commits == 0


def test_delete_folder_batches(container):
    for i in range(600):
        container.blobs[f"videos/iv/chunks/chunk_{i:05d}.webm"] = b"x"
    container.blobs["videos/other/keep"] = b"x"
    Azure.delete_folder("videos/iv/")
    assert list(container.blobs) == ["videos/other/keep"]


def test_container_client_is_cached_per_url(monkeypatch):
    built = []
    monkeypatch.setattr(azure_storage_service, "_clients", {})
    monkeypatch.setattr(azure_storage_service.ContainerClient, "from_container_url",
                        classmethod(lambda cls, url, **_: built.append(url) or FakeContainer()))
    from flask import current_app
    assert azure_storage_service._container_client() is azure_storage_service._container_client()
    current_app.config["AZURE_BLOB_CONTAINER_URL"] = "http://127.0.0.1:1/rotated?sig=fake"
    azure_storage_service._container_client()
    assert len(built) == 2
