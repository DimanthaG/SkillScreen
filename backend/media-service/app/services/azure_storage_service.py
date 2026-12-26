import hashlib
import logging
import os
import threading
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator, Optional
from flask import current_app
from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import BlobBlock, ContainerClient, ContentSettings

from app.services.stored_files import MergedFile, StoredBlob

logger = logging.getLogger(__name__)

# Stays under the 10-connection pool of the SDK's default HTTP transport.
_WORKERS = 8
_TRANSFER_SIZE = 4 * 1024 * 1024
_BATCH_DELETE_LIMIT = 256

_clients: dict = {}
_clients_lock = threading.Lock()


def _container_client() -> ContainerClient:
    url = current_app.config.get("AZURE_BLOB_CONTAINER_URL") or os.getenv("AZURE_BLOB_CONTAINER_URL")
    if not url:
        raise RuntimeError("AZURE_BLOB_CONTAINER_URL not configured")
    with _clients_lock:
        client = _clients.get(url)
        if client is None:
            client = _clients[url] = ContainerClient.from_container_url(
                url,
                # Bounds how much of a blob the SDK buffers while streaming it.
                max_single_get_size=_TRANSFER_SIZE,
                max_chunk_get_size=_TRANSFER_SIZE,
            )
        return client


def _prefix_for_interview(interview_id: str) -> str:
    return f"videos/{interview_id}/"


def _chunk_blob(interview_id: str, session_id: Optional[str], index: int) -> str:
    folder = f"{session_id}/" if session_id else ""
    return f"{_prefix_for_interview(interview_id)}chunks/{folder}chunk_{index:05d}.webm"


def _stage_chunk(cc, final_bc, names: list, block_id: str, copy_by_url: threading.Event):
    """
    Add one chunk to the final blob's uncommitted blocks and return (name, bytes).
    The bytes are only needed for the sha256; the block itself is copied inside
    Azure. If that copy is refused, upload the bytes we already hold instead.
    """
    for name in names:
        source = cc.get_blob_client(name)
        try:
            data = source.download_blob().readall()
            break
        except ResourceNotFoundError:
            if name == names[-1]:
                raise

    if not data:  # Azure rejects empty blocks, and they add nothing anyway.
        return name, data

    if copy_by_url.is_set():
        try:
            # The MD5 makes Azure reject the copy if it is not what we hashed.
            final_bc.stage_block_from_url(
                block_id, source.url,
                source_content_md5=bytearray(hashlib.md5(data, usedforsecurity=False).digest()),
                retry_total=0,
            )
            return name, data
        except Exception as e:
            copy_by_url.clear()
            # The exception text can contain the source URL and its SAS token.
            logger.warning("Server-side block copy failed (%s); uploading blocks instead", type(e).__name__)

    final_bc.stage_block(block_id, data)
    return name, data


def _delete_blobs(cc, names: list) -> None:
    """Best-effort delete, in batches, falling back to parallel single deletes."""
    def delete_one(name):
        try:
            cc.delete_blob(name)
        except Exception:
            pass

    leftover = []
    for start in range(0, len(names), _BATCH_DELETE_LIMIT):
        batch = names[start:start + _BATCH_DELETE_LIMIT]
        try:
            responses = list(cc.delete_blobs(*batch, raise_on_any_failure=False))
            leftover += [n for n, r in zip(batch, responses) if r.status_code not in (202, 404)]
        except Exception:
            leftover += batch
    if leftover:
        with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
            list(pool.map(delete_one, leftover))


class AzureStorageService:
    """
    Simplified Azure service for new media_files flow.
    Stores chunks under videos/<interview_id>/chunks/<session_id>/
    and the final file under videos/<interview_id>/<filename>.
    """

    @staticmethod
    def interview_folder(interview_id: str) -> str:
        return _prefix_for_interview(interview_id)

    # ------------------------------------------------------------------
    # Save one chunk
    # ------------------------------------------------------------------
    @staticmethod
    def save_chunk(interview_id: str, blob_name: str, chunk_index: int, data: bytes,
                   session_id: Optional[str] = None) -> str:
        cc = _container_client()
        chunk_blob = _chunk_blob(interview_id, session_id, chunk_index)
        bc = cc.get_blob_client(chunk_blob)
        bc.upload_blob(data, overwrite=True,
                       content_settings=ContentSettings(content_type="video/webm"))
        return chunk_blob

    # ------------------------------------------------------------------
    # Merge all chunks into one blob
    # ------------------------------------------------------------------
    @staticmethod
    def merge_chunks(interview_id: str, blob_name: str, total_chunks: int,
                     session_id: Optional[str] = None) -> MergedFile:
        """
        Assembles videos/<interview_id>/<final_filename> from the chunks as a
        block blob, without a local copy. Chunks are left in place; the caller
        removes them with delete_chunks once the result is recorded.
        """
        cc = _container_client()
        final_name = os.path.basename(blob_name).replace(".webm", "_merged.mp4")
        final_bc = cc.get_blob_client(f"{_prefix_for_interview(interview_id)}{final_name}")

        attempt = uuid.uuid4().hex
        block_ids = [f"{attempt}-{i:06d}" for i in range(total_chunks)]
        copy_by_url = threading.Event()
        copy_by_url.set()
        digest = hashlib.sha256()
        size = 0
        sources, blocks = [], []

        with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
            pending = deque()

            def consume():
                nonlocal size
                block_id, future = pending.popleft()
                name, data = future.result()
                sources.append(name)
                if data:
                    blocks.append(BlobBlock(block_id=block_id))
                    digest.update(data)
                    size += len(data)

            try:
                for i, block_id in enumerate(block_ids):
                    names = [_chunk_blob(interview_id, session_id, i)]
                    if session_id:  # chunks uploaded before they were namespaced by session
                        names.append(_chunk_blob(interview_id, None, i))
                    pending.append((block_id, pool.submit(
                        _stage_chunk, cc, final_bc, names, block_id, copy_by_url)))
                    # Bounded window: hash in index order without piling up chunks in memory.
                    if len(pending) >= _WORKERS:
                        consume()
                while pending:
                    consume()
            except BaseException:
                for _, future in pending:
                    future.cancel()
                raise

        final_bc.commit_block_list(
            blocks, content_settings=ContentSettings(content_type="video/mp4"))
        return MergedFile(final_bc.url, size, digest.hexdigest(), sources)

    # ------------------------------------------------------------------
    # Delete helpers
    # ------------------------------------------------------------------
    @staticmethod
    def delete_chunks(names: list) -> None:
        _delete_blobs(_container_client(), names)

    @staticmethod
    def reset_chunks(interview_id: str, session_id: str) -> None:
        cc = _container_client()
        chunks = f"{_prefix_for_interview(interview_id)}chunks/"
        names = []
        for prefix in (f"{chunks}{session_id}/", f"{chunks}chunk_"):
            names += [b.name for b in cc.list_blobs(name_starts_with=prefix)]
        _delete_blobs(cc, names)

    @staticmethod
    def delete_folder(prefix: str) -> None:
        cc = _container_client()
        _delete_blobs(cc, [b.name for b in cc.list_blobs(name_starts_with=prefix)])

    @staticmethod
    def delete_file(interview_id: str, filename: str) -> bool:
        cc = _container_client()
        try:
            cc.delete_blob(f"{_prefix_for_interview(interview_id)}{filename}")
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Download / upload convenience
    # ------------------------------------------------------------------
    @staticmethod
    def open_file(interview_id: str, filename: str) -> StoredBlob:
        """Metadata plus a ranged reader; raises if the blob does not exist."""
        cc = _container_client()
        bc = cc.get_blob_client(f"{_prefix_for_interview(interview_id)}{filename}")
        props = bc.get_blob_properties()

        def read(start: int, length: int) -> Iterator[bytes]:
            if length:
                yield from bc.download_blob(
                    offset=start, length=length,
                    etag=props.etag, match_condition=MatchConditions.IfNotModified,
                ).chunks()

        return StoredBlob(props.size, props.etag.strip('"'), props.last_modified, read)

    @staticmethod
    def upload_from_path(interview_id: str, local_path: str, dest_filename: str, content_type: str) -> str:
        cc = _container_client()
        blob = f"{_prefix_for_interview(interview_id)}{dest_filename}"
        with open(local_path, "rb") as f:
            cc.get_blob_client(blob).upload_blob(
                f, overwrite=True,
                content_settings=ContentSettings(content_type=content_type)
            )
        return cc.get_blob_client(blob).url

    @staticmethod
    def list_files(interview_id: Optional[str] = None) -> list[str]:
        """List blobs from the Azure container. Optionally filter by interview_id prefix."""
        cc = _container_client()
        prefix = f"videos/{interview_id}/" if interview_id else "videos/"
        blobs = cc.list_blobs(name_starts_with=prefix)
        return [b.name for b in blobs]

    @staticmethod
    def list_all_files() -> list[str]:
        """List all video blobs in the Azure container."""
        cc = _container_client()
        blobs = cc.list_blobs(name_starts_with="videos/")
        return [b.name for b in blobs]